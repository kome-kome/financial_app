/* batches.js — バッチ画面（/batches）
 *
 * GET /api/batch/overview（batch_status.build_overview）を描くだけ。実行中か・結果・足跡の鮮度は
 * サーバ側で決まっていて、ここで決め直さない（状態 md `.logs/BATCH_STATUS.md` と語彙を分けないため）。
 *
 * - タイムラインは SVG。幅を測って viewBox を実寸にそろえ、幅が変われば描き直す
 *   （固定の viewBox を幅 100% で伸ばすと文字が 11px の床を割る・DESIGN.md・#1395）
 * - 色は CSS のクラス（var(--…)）で付ける。テーマを切り替えてもブラウザが塗り直すので取り直さない（#1397）
 * - 開いている間だけ 1 分ごとに読み直す（隠れている間は読まない）
 * - CSP 対応のためインラインイベントハンドラは使わず、data-* ＋イベント委譲で結線する
 */

const REFRESH_MS = 60 * 1000;
const FUTURE_MS = 24 * 3600e3;          // タイムラインに描く先の幅（1 日）
const RANGES = ['3', '7'];              // 過去の幅（日）。API は過去 7 日ぶんを返す
const JST_MS = 9 * 3600e3;              // 日本は夏時間が無いので固定のずれで足りる
const DAY_MS = 864e5;
const WD = ['日', '月', '火', '水', '木', '金', '土'];
// タイムラインの寸法（px）。レーンは上にバッチ名、下に帯（名前を左の列に置くと狭い幅で帯が潰れる）
const TL = { top: 32, lane: 40, barY: 17, bar: 16, padL: 12, padR: 12, bottom: 18 };

const OUTCOME = {
  running: ['実行中', 'st-running'],
  ok: ['成功', 'st-ok'],
  failed: ['失敗', 'st-bad'],
  quarantined: ['不採用', 'st-bad'],      // 計算は終わったが結果を採用しなかった。失敗の一種なので赤（#1632）
  timeout: ['打ち切り', 'st-warn'],
  interrupted: ['途中で消えた', 'st-warn'],
  empty: ['空振り', 'st-idle'],
  gave_up: ['見送り（門）', 'st-warn'],
};
// 見るログの名前を添える結果（#1544）
const STOPPED = ['failed', 'quarantined', 'timeout', 'interrupted', 'gave_up'];
const STATE = {
  running: ['実行中', 'st-running'],
  waiting: ['待機中', 'st-wait'],
  stale: ['残骸（異常終了）', 'st-bad'],
  idle: ['停止中', 'st-idle'],
};
const LEVEL = {
  fresh: ['新しい', 'st-ok'], warn: ['注意', 'st-warn'], alert: ['古い', 'st-bad'], unknown: ['不明', 'st-idle'],
};

let overview = null;
let range = RANGES.includes(urlStateGet('range')) ? urlStateGet('range') : '3';
let lastLoad = 0;
let loading = false;

const ms = iso => (iso ? Date.parse(iso) : NaN);
const tag = pair => `<span class="st ${pair[1]}">${esc(pair[0])}</span>`;

function jstParts(t) {
  const d = new Date(t + JST_MS);
  return { mo: d.getUTCMonth() + 1, day: d.getUTCDate(), wd: WD[d.getUTCDay()], h: d.getUTCHours(), mi: d.getUTCMinutes() };
}

function fmtJst(t, withDate = true) {
  if (!Number.isFinite(t)) return '—';
  const p = jstParts(t);
  const hm = `${String(p.h).padStart(2, '0')}:${String(p.mi).padStart(2, '0')}`;
  return withDate ? `${p.mo}/${p.day}(${p.wd}) ${hm}` : hm;
}

const jstDay = t => Math.floor((t + JST_MS) / DAY_MS);

function fmtSpan(a, b) {
  if (!Number.isFinite(b)) return `${fmtJst(a)} → …`;
  return `${fmtJst(a)} → ${fmtJst(b, jstDay(a) !== jstDay(b))}`;
}

function fmtDur(min) {
  if (!Number.isFinite(min)) return '—';
  const m = Math.max(0, Math.round(min));
  if (m < 60) return `${m}分`;
  const h = Math.floor(m / 60), r = m % 60;
  return r ? `${h}時間${r}分` : `${h}時間`;
}

// 終わりの行が無い実行（実行中・途中で消えた）の右端。途中で消えたものは最後に分かっている時刻まで
function runEnd(r, nowT) {
  const e = ms(r.end);
  if (Number.isFinite(e)) return e;
  if (r.outcome === 'running') return nowT;
  const times = (r.steps || []).flatMap(s => [ms(s.end), ms(s.start)]).filter(Number.isFinite);
  return Math.max(ms(r.start) + 60e3, ...times);
}

// 途中で止まった段。不採用の段（s.quarantine）は最後まで計算したので並べない（理由は r.reason の文で出す）
function failedSteps(r) {
  return (r.steps || []).filter(s => !s.skipped && !s.quarantine && s.exit !== null && s.exit !== undefined && s.exit !== 0);
}

function stepLine(s) {
  if (s.skipped) return `${s.name}: 見送り`;
  if (s.exit === null || s.exit === undefined) return `${s.name}: 実行中または記録なし`;
  if (s.quarantine) return `${s.name}: 最後まで計算したが不採用（${fmtDur(s.minutes)}）`;
  return `${s.name}: exit ${s.exit}（${fmtDur(s.minutes)}）`;
}

// ── いま ─────────────────────────────────────────────────────────────

function nowCard(b, nowT, runbookUrl) {
  const fp = b.footprint || {};
  const lines = [];
  let cls = '';
  if (b.state === 'running') {
    cls = 'is-running';
    const start = ms(b.started_at);
    lines.push(`<div class="now-line">ステップ <strong>${esc(b.step || '—')}</strong>・経過 ${fmtDur((nowT - start) / 6e4)}</div>`);
    lines.push(`<div class="now-sub">開始 <span class="nowrap">${fmtJst(start)}</span></div>`);
    if (b.wait) lines.push('<div class="now-sub">同じバッチがもう 1 本、門の前で待っています（この回が終われば始まる）</div>');
  } else if (b.state === 'waiting' && b.wait) {
    // 門の前で待っている（ADR-0090）。先に走っているバッチが終われば始まる
    cls = 'is-wait';
    lines.push(`<div class="now-line">門の前で待機中・${fmtDur((b.wait.wait_sec || 0) / 60)}</div>`);
    lines.push(`<div class="now-sub">${esc(b.wait.reason || '')}</div>`);
    lines.push(`<div class="now-sub">待ちきれなければ <span class="nowrap">${fmtJst(ms(b.wait.give_up_at))}</span> に見送り</div>`);
  } else if (b.state === 'stale') {
    cls = 'is-bad';
    lines.push(`<div class="now-line">実行中の印が残ったまま更新が止まっています（最後のステップ ${esc(b.step || '—')}）。プロセスが途中で落ちた跡です。</div>`);
  }
  // 実行中なら、その1本前の終わった実行を「前回」に出す
  const prev = b.state === 'running'
    ? [...(b.runs || [])].reverse().find(r => r.outcome !== 'running')
    : b.last;
  if (prev) {
    const s = ms(prev.start), e = ms(prev.end);
    const dur = Number.isFinite(e) ? `（${fmtDur((e - s) / 6e4)}）` : '';
    lines.push(`<div class="now-line">前回 <span class="nowrap">${fmtSpan(s, e)}</span>${dur} `
      + `${tag(OUTCOME[prev.outcome] || OUTCOME.empty)}${prev.trial ? ' <span class="st st-idle">試し実行</span>' : ''}</div>`);
    if (prev.reason) lines.push(`<div class="now-line">${esc(prev.reason)}</div>`);
    const bad = failedSteps(prev);
    if (bad.length) lines.push(`<div class="now-sub">止まったステップ: ${esc(bad.map(stepLine).join('・'))}</div>`);
    if (prev.file && (b.state === 'stale' || STOPPED.includes(prev.outcome))) {
      lines.push(`<div class="now-sub">見るログ: <code>.logs/${esc(prev.file)}</code></div>`);
    }
    if (!cls && !prev.trial && ['failed', 'quarantined'].includes(prev.outcome)) cls = 'is-bad';
    if (!cls && !prev.trial && ['timeout', 'interrupted', 'gave_up'].includes(prev.outcome)) cls = 'is-warn';
  } else if (fp.last_run && b.state !== 'running') {
    // ログに実行の区切りを書かないもの（watchdog）と、ログの無い環境（Render の写し）
    lines.push(`<div class="now-line">前回（足跡） <span class="nowrap">${fmtJst(ms(fp.last_run))}</span></div>`);
  } else if (b.state !== 'running') {
    lines.push('<div class="now-line">前回 —</div>');
  }
  if (fp.level && fp.level !== 'fresh') {
    if (!cls) cls = fp.level === 'warn' ? 'is-warn' : 'is-bad';
    lines.push(`<div class="now-sub">足跡 ${tag(LEVEL[fp.level] || LEVEL.unknown)} 最後に成功 <span class="nowrap">${fmtJst(ms(fp.last_success))}</span></div>`);
  }
  // 止まった事実だけで終わらせない（#1544）。閲覧専用の環境はサーバーが URL を外すので、リンクも出ない（#733）
  if (['is-bad', 'is-warn'].includes(cls) && /^https?:\/\//.test(runbookUrl || '')) {
    lines.push(`<a class="now-fix" href="${esc(runbookUrl)}" target="_blank" rel="noopener">復旧手順を見る</a>`);
  }
  lines.push(`<div class="now-sub">次 <span class="nowrap">${fmtJst(ms(b.next_at))}</span>（${esc(b.schedule || '—')}・窓 ${fmtDur(b.window_min)}）</div>`);
  return `<div class="now-card ${cls}">
    <div class="now-head"><span class="now-name">${esc(b.label)}</span>${tag(STATE[b.state] || STATE.idle)}</div>
    ${lines.join('')}
  </div>`;
}

function renderNow(ov) {
  const nowT = ms(ov.now);
  document.getElementById('now-grid').innerHTML = ov.batches.map(b => nowCard(b, nowT, ov.runbook_url)).join('');
}

// ── タイムライン ─────────────────────────────────────────────────────────

function drawTimeline() {
  const box = document.getElementById('tl');
  if (!overview || !overview.local) { box.innerHTML = ''; return; }
  const W = Math.max(320, Math.floor(box.clientWidth));
  const nowT = ms(overview.now);
  const t0 = nowT - Number(range) * DAY_MS;
  const t1 = nowT + FUTURE_MS;
  const x0 = TL.padL, x1 = W - TL.padR;
  const X = t => x0 + (Math.min(Math.max(t, t0), t1) - t0) / (t1 - t0) * (x1 - x0);
  const lanes = overview.batches;
  const lanesBottom = TL.top + lanes.length * TL.lane;
  const H = lanesBottom + TL.bottom;
  const out = [];
  // 門の前で待った区間の斜線（色は CSS の .tl-hatch-*・ADR-0090）
  out.push('<defs>'
    + ['wait', 'gaveup'].map(k => `<pattern id="tl-hatch-${k}" width="5" height="5" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">`
      + `<line class="tl-hatch-${k}" x1="0" y1="0" x2="0" y2="5"/></pattern>`).join('')
    + '</defs>');

  // 日の境目（JST 0 時）・時刻の目盛り・毎日の夜間バッチの起動時刻
  const pxPerHour = (x1 - x0) / ((t1 - t0) / 3600e3);
  const tick = [3, 6, 12].find(h => h * pxPerHour >= 40);     // 詰まるなら目盛りの文字は出さない
  const [nh, nm] = String(overview.nightly_trigger || '17:20').split(':').map(Number);
  const firstDay = (jstDay(t0) * DAY_MS) - JST_MS;
  for (let d = firstDay; d <= t1; d += DAY_MS) {
    if (tick) {
      for (let h = tick; h < 24; h += tick) {
        const t = d + h * 3600e3;
        if (t <= t0 || t >= t1) continue;
        const x = X(t).toFixed(1);
        out.push(`<line class="tl-hour" x1="${x}" y1="${TL.top - 4}" x2="${x}" y2="${lanesBottom}"/>`);
        out.push(`<text class="tl-axis" x="${x}" y="${TL.top - 8}" text-anchor="middle">${h}時</text>`);
      }
    }
    if (d > t0) {
      const x = X(d).toFixed(1);
      out.push(`<line class="tl-day" x1="${x}" y1="2" x2="${x}" y2="${lanesBottom}"/>`);
    }
    const lx = X(Math.max(d, t0)) + 4;
    const p = jstParts(d + 1);
    if (X(Math.min(d + DAY_MS, t1)) - lx > 60) {
      out.push(`<text class="tl-axis" x="${lx.toFixed(1)}" y="12">${p.mo}/${p.day}(${p.wd})</text>`);
    }
    const g = d + (nh * 60 + nm) * 60e3;
    if (g > t0 && g < t1) {
      const x = X(g).toFixed(1);
      out.push(`<line class="tl-guide" x1="${x}" y1="${TL.top}" x2="${x}" y2="${lanesBottom}"><title>毎日 ${esc(overview.nightly_trigger)}（夜間バッチの起動）</title></line>`);
    }
  }

  lanes.forEach((b, i) => {
    const y = TL.top + i * TL.lane;
    const by = y + TL.barY;
    const fp = b.footprint || {};
    let drawn = 0;
    out.push(`<text class="tl-label" x="${x0}" y="${y + 12}">${esc(b.label)}</text>`);
    out.push(`<rect class="tl-lane" x="${x0}" y="${by - 2}" width="${x1 - x0}" height="${TL.bar + 4}" rx="3"/>`);
    for (const p of b.planned || []) {
      const s = ms(p), e = s + (b.window_min || 0) * 60e3;
      if (!(s < t1)) continue;
      drawn++;
      const xa = X(s), xb = Math.max(X(e), xa + 2);
      out.push(`<rect class="tl-plan" x="${xa.toFixed(1)}" y="${by}" width="${(xb - xa).toFixed(1)}" height="${TL.bar}" rx="3">`
        + `<title>${esc(`${b.label}：予定 ${fmtJst(s)}（${b.schedule || '—'}・窓 ${fmtDur(b.window_min)}）`)}</title></rect>`);
    }
    // 門の前で待った区間（終わった待ち・いまの待ち）。見送りの回は下の帯そのものが待った区間
    const waits = (b.runs || []).filter(r => r.waited_from && r.outcome !== 'gave_up')
      .map(r => [ms(r.waited_from), ms(r.start)]);
    if (b.wait && b.wait.since) waits.push([ms(b.wait.since), nowT]);
    for (const [ws, we] of waits) {
      if (!(we >= t0 && ws <= t1)) continue;
      drawn++;
      const xa = X(ws), xb = Math.max(X(we), xa + 2);
      out.push(`<rect class="tl-wait" x="${xa.toFixed(1)}" y="${by}" width="${(xb - xa).toFixed(1)}" height="${TL.bar}" rx="3">`
        + `<title>${esc(`${b.label}：門の前で待機 ${fmtSpan(ws, we === nowT ? NaN : we)}（${fmtDur((we - ws) / 6e4)}）`)}</title></rect>`);
    }
    for (const r of b.runs || []) {
      const s = ms(r.start), e = runEnd(r, nowT);
      if (e < t0 || s > t1) continue;
      drawn++;
      const xa = X(s), xb = Math.max(X(e), xa + 2);
      const end = Number.isFinite(ms(r.end)) ? ms(r.end) : NaN;
      const tip = [
        `${b.label}${r.trial ? '（試し実行）' : ''}：${(OUTCOME[r.outcome] || OUTCOME.empty)[0]}`,
        `${fmtSpan(s, end)}${Number.isFinite(end) ? `（${fmtDur((end - s) / 6e4)}）` : ''}`,
        ...(r.steps || []).map(stepLine),
        ...(r.reason ? [r.reason] : []),
      ].join('\n');
      const seps = (r.steps || []).slice(1).map(st => X(ms(st.start)))
        .filter(x => Number.isFinite(x) && x > xa + 1 && x < xb - 1)
        .map(x => `<line class="tl-sep" x1="${x.toFixed(1)}" y1="${by}" x2="${x.toFixed(1)}" y2="${by + TL.bar}"/>`);
      out.push(`<g><title>${esc(tip)}</title>`
        + `<rect class="tl-${esc(r.outcome)}${r.trial ? ' tl-trial' : ''}" x="${xa.toFixed(1)}" y="${by}" width="${(xb - xa).toFixed(1)}" height="${TL.bar}" rx="3"/>`
        + seps.join('') + '</g>');
    }
    // ログに実行の区切りを書かないもの（watchdog）は足跡の時刻に印だけ置く
    const fpT = ms(fp.last_run);
    if (!(b.runs || []).length && fpT >= t0 && fpT <= t1) {
      drawn++;
      out.push(`<circle class="tl-mark" cx="${X(fpT).toFixed(1)}" cy="${by + TL.bar / 2}" r="5">`
        + `<title>${esc(`${b.label}：足跡 ${fmtJst(fpT)}（ログに実行の区切りを書かないので、最後に走った時刻だけ）`)}</title></circle>`);
    }
    if (!drawn) out.push(`<text class="tl-empty-note" x="${x0 + 8}" y="${by + 12}">この期間の実行・予定なし</text>`);
  });

  const xn = X(nowT);
  out.push(`<line class="tl-now" x1="${xn.toFixed(1)}" y1="2" x2="${xn.toFixed(1)}" y2="${lanesBottom}"/>`);
  out.push(`<text class="tl-now-label" x="${xn.toFixed(1)}" y="${H - 4}" text-anchor="middle">いま ${fmtJst(nowT, false)}</text>`);

  box.innerHTML = `<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" role="img" `
    + `aria-label="バッチの実行のタイムライン（過去 ${range} 日〜先 1 日）。同じ内容は「いま」のカードと下の表にもあります">`
    + out.join('') + '</svg>';
}

// ── 日中キュー・足跡 ─────────────────────────────────────────────────────

function renderQueue(q) {
  const box = document.getElementById('queue-box');
  if (!q) {
    box.innerHTML = '<p class="muted">日中キューを読めませんでした（上の注意を見てください）。</p>';
    return;
  }
  const parts = [];
  if (q.inflight) {
    const f = q.inflight;
    parts.push(`<p class="now-line" style="margin-bottom:10px">取り出し済み：${esc((f.jobs || []).join('・') || '—')}`
      + `（${esc(f.state || '—')}・${fmtJst(ms(f.at))}）`
      + `${f.alive ? '' : ' <span class="st st-warn">持ち主のプロセスが居ない（次の起動で先頭へ戻す）</span>'}</p>`);
  }
  if (!q.items.length) {
    parts.push('<p class="muted">キューは空です。</p>');
  } else {
    const rows = q.items.map((it, i) => `<tr>
      <td class="num">${i + 1}</td>
      <td><code>${esc(it.key)}</code>${it.known ? '' : ' <span class="st st-warn">未知の仕事</span>'}</td>
      <td class="num">${it.measured_min === null || it.measured_min === undefined ? '—' : fmtDur(it.measured_min)}</td>
      <td>${it.sensitive ? 'はい' : 'いいえ'}</td>
      <td>${it.next_take ? '<span class="st st-running">次に取り出す</span>' : ''}</td>
    </tr>`).join('');
    parts.push(`<div class="tbl-wrap"><table class="tbl">
      <thead><tr><th class="num">順</th><th>仕事</th><th class="num">実測の所要</th><th>並走に敏感</th><th>次の実走</th></tr></thead>
      <tbody>${rows}</tbody></table></div>`);
  }
  const notes = [...(q.notes || [])];
  if (q.budget_each_min) notes.push(`次の実走の 1 件あたりの予算：${fmtDur(q.budget_each_min)}`);
  if (notes.length) parts.push(`<ul class="q-notes">${notes.map(n => `<li>${esc(n)}</li>`).join('')}</ul>`);
  box.innerHTML = parts.join('');
}

function renderFootprints(ov) {
  const rows = ov.batches.map(b => {
    const fp = b.footprint;
    if (!fp) return `<tr><td>${esc(b.label)}</td><td><code>${esc(b.task_name || '—')}</code></td><td colspan="5" class="muted">足跡を読めない</td></tr>`;
    return `<tr>
      <td>${esc(b.label)}</td>
      <td><code>${esc(b.task_name || '—')}</code></td>
      <td>${fmtJst(ms(fp.last_run))}</td>
      <td>${fmtJst(ms(fp.last_success))}</td>
      <td class="num">${fmtHours(fp.age_h)}</td>
      <td class="num">${fmtHours(fp.stale_h)}</td>
      <td>${tag(LEVEL[fp.level] || LEVEL.unknown)}</td>
    </tr>`;
  }).join('');
  document.getElementById('fp-body').innerHTML = rows;
}

// ── 読み込み ─────────────────────────────────────────────────────────────

function setStatus(ok, text) {
  document.getElementById('api-dot').className = `dot ${ok ? 'dot-green' : 'dot-red'}`;
  document.getElementById('api-label').textContent = text;
}

async function load() {
  if (loading) return;
  loading = true;
  try {
    const ov = await apiFetch('/api/batch/overview');
    if (!ov) return;            // 401 はログインへ移る
    overview = ov;
    lastLoad = Date.now();
    document.getElementById('remote-note').hidden = !!ov.local;
    document.getElementById('tl-section').hidden = !ov.local;
    document.getElementById('queue-section').hidden = !ov.local;
    const err = document.getElementById('error-note');
    err.hidden = !(ov.errors || []).length;
    err.innerHTML = (ov.errors || []).length
      ? `一部を読めませんでした（読めた部分だけで表示しています）：<ul>${ov.errors.map(e => `<li>${esc(e)}</li>`).join('')}</ul>`
      : '';
    renderNow(ov);
    drawTimeline();
    if (ov.local) renderQueue(ov.queue);
    renderFootprints(ov);
    setStatus(true, `${fmtJst(ms(ov.now))} 時点`);
  } catch (e) {
    setStatus(false, `読み込めません：${_errDetail(e)}`);
  } finally {
    loading = false;
  }
}

function setRange(r) {
  range = r;
  document.querySelectorAll('[data-range]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.range === r)));
  urlStateSet({ range: r === '3' ? null : r });
  drawTimeline();
}

document.addEventListener('click', e => {
  const btn = e.target.closest('[data-range]');
  if (btn && RANGES.includes(btn.dataset.range)) setRange(btn.dataset.range);
});

document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible' && Date.now() - lastLoad >= REFRESH_MS) load();
});

setInterval(() => {
  if (document.visibilityState === 'visible') load();
}, REFRESH_MS);

let lastWidth = 0;
new ResizeObserver(entries => {
  const w = Math.floor(entries[0].contentRect.width);
  if (w !== lastWidth) { lastWidth = w; drawTimeline(); }
}).observe(document.getElementById('tl'));

setRange(range);
load();
