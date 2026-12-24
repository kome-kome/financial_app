/* morning.js — 朝の推奨ページ（Issue #423 子3）
 *
 * 学習・再計算はしない。GET /api/morning が返す「永続化済みスコア＋鮮度ブロック」を
 * そのまま描画する。鮮度は必須表示で、赤（alert）でも一覧は隠さない
 * ——隠すと別経路で古い値を見に行くだけなので、出した上で発注非推奨を明示する。
 *
 * CSP 対応のためインラインイベントハンドラは使わず data-* ＋イベント委譲で結線する。
 */
function apiBase() { return ''; }

const LEVEL_LABEL = { fresh: '最新', warn: '注意', alert: '古い', empty: 'データなし', unknown: '判定不能' };
// 判定は 2 行（ADR-0091）。1 行目は実際の売買を見直す時期か、2 行目は今日の売買候補の元データが新しいか。
// **新しいことは「買ってよい」ではない**ので、そうは書かない。赤は候補の全体が使えないとき（夜間バッチ・株価・
// M-6 の予測）だけで、一部の一覧にしか効かない遅れは黄どまり（routers/morning.py `_GATES_RED`）。
const VERDICT_TEXT = {
  fresh: { cls: 'verdict-fresh', icon: '✓', head: '候補の元データは新しいです' },
  warn:  { cls: 'verdict-warn',  icon: '!', head: '一部のデータが古くなっています。理由を読んでから候補を見てください' },
  alert: { cls: 'verdict-alert', icon: '×', head: '元データが古いか欠けています。この候補で発注しないでください' },
};

function levelClass(level) {
  return level === 'fresh' ? '' : (level === 'warn' ? 'warn' : 'alert');
}

function fmt(v, digits = 2) {
  return (v === null || v === undefined) ? '—' : Number(v).toFixed(digits);
}

// 乖離率。`gap_ratio` は保存時点で既に %（plugins/sector_ols.py `gap_ratio_pct`）なので
// **×100 しない**——掛けていた間は分析画面で 37.1% の銘柄がここで 3713.0% になっていた。
// 符号と色は分析画面（analysis.js の fmtPct）に揃える。正＝理論値より安い。
function fmtGap(v) {
  if (v === null || v === undefined) return '—';
  const n = Number(v);
  return `<span class="${n >= 0 ? 'gap-positive' : 'gap-negative'}">${n >= 0 ? '+' : ''}${n.toFixed(1)}%</span>`;
}

// 'YYYY-MM-DD' → '2 月 26 日（金）'。new Date('YYYY-MM-DD') は UTC の 0 時と読むので、年月日に分けて渡す。
function fmtMonthDay(iso) {
  const [y, m, d] = iso.split('-').map(Number);
  return `${m} 月 ${d} 日（${'日月火水木金土'[new Date(y, m - 1, d).getDay()]}）`;
}

function renderVerdict(f, review) {
  const v = VERDICT_TEXT[f.overall_verdict] || VERDICT_TEXT.alert;
  const box = document.getElementById('verdict');
  // 緑の面は「見直しの時期で、データも新しい」日だけ。毎日緑だと、文を変えても「買ってよい」に見える。
  box.className = 'verdict ' + (f.overall_verdict === 'fresh' && !review.open ? 'verdict-idle' : v.cls);
  document.getElementById('verdict-review').textContent = review.open
    ? `売買の見直しの時期です（${fmtMonthDay(review.end)}まで）`
    : `次の見直しは ${fmtMonthDay(review.start)}からです。今日の候補は参考です`;
  document.getElementById('verdict-head').textContent = `${v.icon} ${v.head}`;
  // 判定から除外したマクロ系列は止まったままなので、「遅れていない」に含めない（中身は macroSub がカードに出す）
  const nOut = ((f.macro || {}).excluded_used || []).length;
  document.getElementById('verdict-reasons').innerHTML =
    (f.reasons || []).map(r => `<li>${esc(r)}</li>`).join('') ||
    '<li>夜間バッチ・株価・予測（M-6・M-2・売り専用）・マクロ・乖離率のいずれも、更新が遅れていません'
    + (nOut ? `（判定から除外したマクロ ${nOut} 系列を除く）` : '') + '</li>';
  const link = document.getElementById('verdict-link');
  // #503 以降、次に見るのはワークフローの実行履歴ではなくローカル運用の手順書（#561）
  link.href = f.runbook_url || '#';
  // 復旧手順は直すものがあるときだけ出す（緑の朝に並ぶと、読むべき導線が埋もれる）。
  // 閲覧専用の環境（Render の断面）はサーバーが runbook_url を外す——そこから直せるものは無く、
  // 理由の先頭に「写しだから古い」が入る（#733）。URL が無いのに '#' のリンクを出さない。
  link.hidden = f.overall_verdict === 'fresh' || !f.runbook_url;
}

function freshCard(label, level, value, sub, url) {
  return `<div class="fresh-card ${levelClass(level)}">
    <div class="fresh-card-label">${esc(label)}</div>
    <div class="fresh-card-value">${esc(value)}</div>
    <div class="fresh-card-sub">${sub}</div>
    ${url && level !== 'fresh' ? `<a href="${esc(url)}" target="_blank" rel="noopener">復旧手順を見る →</a>` : ''}
  </div>`;
}

// マクロ系列のカードの下の文。不良があればその系列、無ければ「健全」。更新が止まって判定から除外した系列でも、
// モデルは最後の値を読み続けるので、「すべて健全」とは書かずに系列と最終日を出す。
function macroSub(m) {
  const list = xs => xs.map(x => `${x.code}(${x.last || '欠測'})`).join('・');
  if ((m.worst || []).length) return esc(list(m.worst));
  const used = m.excluded_used || [];
  if (used.length) return esc(`更新が止まり、判定から除外した系列: ${list(used)}。既定モデルが使うほかの系列は健全`);
  return m.level === 'unknown' ? '判定できませんでした' : '既定モデルが使う系列はすべて健全';
}

// 畳んだときに見える1行。記号は色だけに頼らない（✓ / ! / ×）。
const LEVEL_MARK = { fresh: ['✓', 'lv-fresh'], warn: ['!', 'lv-warn'] };
function freshChip(label, level) {
  const [mark, cls] = LEVEL_MARK[level] || ['×', 'lv-alert'];
  return `<span class="${cls}">${esc(label)} ${mark}</span>`;
}

/* 「昨夜そもそもバッチが走ったのか」（#561）。
 *
 * スコアが古いことと、バッチが起動していないことは原因が違う（前者は producer の失敗、
 * 後者は起動の失敗）のに、これが無い間は画面上で同じ顔をしていた。**健全なのに
 * 「止まっているのでは」と疑われる**のを防ぐのがこのカードの役目なので、
 * 正常時も「いつ走ったか」を必ず出す（異常時だけ出すと沈黙が読めない）。
 *
 * verdict へ効くのは夜間バッチだけ。月次と watchdog は同じカードの中に併記する
 * （カードを3枚に割ると主役の株価鮮度が埋もれる）。
 */
function batchCard(b) {
  const rows = b.rows || [];
  const night = rows.find(r => r.gates_verdict) || {};
  const others = rows.filter(r => !r.gates_verdict);
  if (b.level === 'unknown') {
    return freshCard('夜間バッチ', 'unknown', '判定不能',
      '足跡（app_settings）を読めませんでした', b.url);
  }
  const age = (night.age_h === null || night.age_h === undefined)
    ? '—' : `${fmtHours(night.age_h)}前`;
  // 日時は途中（「2026-」「11-02」）で折らない。狭いカードでは日時ごと次の行へ送る
  const when = s => `<span class="nowrap">${esc(s)}</span>`;
  const sub = [
    `${LEVEL_LABEL[night.level] || '—'}・${age}（閾値 ${fmtHours(night.stale_h || 0)}）`,
    `最終成功 ${when(night.last_success || '—')}`,
    ...others.map(r => `${esc(r.label)}: ${when(r.last_run || '未実行')}`
      + (r.level === 'fresh' ? '' : `（${LEVEL_LABEL[r.level] || '要確認'}）`)),
    b.command ? `手動実行 <code>${esc(b.command)}</code>` : '',
    '<a href="/batches">全バッチの状態（バッチ画面）→</a>',
  ].filter(Boolean).join('<br>');
  return freshCard('夜間バッチ', b.level, night.last_run || '未実行', sub, b.url);
}

// 予測のカードの補足。「まだ無い」と「日付の記録が無い」は直す場所が違うので、文を分ける（#781）。
function predictionSub(b, detail) {
  if (b.level === 'empty') return 'まだありません';
  if (b.level === 'unknown') return '予測はあるが、日付の記録が無い';
  return `${LEVEL_LABEL[b.level] || '—'}・${detail}`;
}

// 並びは API の理由と同じ: 原因（バッチ・株価）→ 買い候補 → 売り候補 → 予測の材料 → 参考のランキング
function renderFreshness(f) {
  const p = f.price || {};
  const g = f.gap_ratio || {};
  const m = f.mu || {};
  const m2 = f.mu_gbdt || {};
  const sk = f.sell_key || {};
  const mac = f.macro || {};
  document.getElementById('fresh-chips').innerHTML = [
    freshChip('夜間バッチ', (f.batch || {}).level),
    freshChip('株価', p.level),
    freshChip('M-6', m.level),
    freshChip('M-2', m2.level),
    freshChip('売り専用', sk.level),
    freshChip('マクロ', mac.level),
    freshChip('乖離率', g.level),
  ].join('');
  document.getElementById('fresh-grid').innerHTML = [
    // **バッチを先頭に置く。** 下流（株価・スコア）の古さはバッチが走らなかった結果でしかない
    batchCard(f.batch || {}),
    freshCard('株価 as-of（中央値）', p.level,
      p.price_asof_p50 || '—',
      `${LEVEL_LABEL[p.level] || '—'}・${p.stale_bdays ?? '—'}営業日前<br>${p.n_stale_over_5d ?? 0}銘柄が5営業日超の遅れ`,
      null),
    freshCard('M-6 の予測（買い候補）', m.level,
      m.snapshot_date || '—',
      predictionSub(m, `${m.age_bdays}営業日前・毎晩更新<br>最古 ${m.snapshot_date_min || '—'}／古い銘柄 ${m.n_stale ?? 0}`),
      m.url),
    freshCard('M-2 の予測（買い候補）', m2.level,
      m2.snapshot_date || '—',
      predictionSub(m2, `${m2.age_days}日前・約 1 か月ごとに更新<br>${m2.stale_days}日を過ぎると遅れ`),
      m2.url),
    freshCard('売り専用の予測（売り候補）', sk.level,
      sk.snapshot_date || '—',
      sk.fallback ? esc(sk.fallback) : '最新・M-6 と同じ夜に計算',
      sk.url),
    freshCard('マクロ系列', mac.level,
      mac.n_critical_bad === null || mac.n_critical_bad === undefined
        ? '—' : (mac.n_critical_bad === 0 ? '正常' : `${mac.n_critical_bad}系列 不良`),
      macroSub(mac),
      mac.url),
    freshCard('乖離率（参考のランキング）', g.level,
      g.age_days === null || g.age_days === undefined ? '—' : `${g.age_days}日前`,
      `${g.computed_at || '未生成'}<br>${g.n_rows ?? 0}社ぶん`,
      g.url),
  ].join('');
}

// 鮮度の詳細の開閉は、幅ではなく判定で決める（#1214）。問題なしの朝は畳んで1行の要約だけにし
// （主役の売買候補を1画面目に入れる）、注意・警告のときだけ開く。
// **判定が前回と同じなら触らない**——プリセットや件数を選び直すたびに、人が開いた詳細を勝手に閉じない。
let lastVerdict = null;
function syncFreshFold(verdict) {
  if (verdict === lastVerdict) return;
  lastVerdict = verdict;
  document.getElementById('fresh-details').open = verdict !== 'fresh';
}

function renderRanking(rec, priceLevel) {
  const rows = (rec && rec.results) || [];
  const body = document.getElementById('rank-body');
  if (!rows.length) {
    body.innerHTML = '<tr><td colspan="10" class="muted rank-empty" style="padding:18px">'
      + '該当銘柄がありません（データ未収集か、指標カバレッジ不足）</td></tr>';
    return;
  }
  // data-label は狭い幅のカード表示で見出しになる（morning.html の 480px メディアクエリ）。
  // col-opt はカードでは隠す列。
  body.innerHTML = rows.map(r => `<tr>
    <td class="rank-num">${r.rank}</td>
    <td class="rank-code">${esc(r.sec_code || '—')}</td>
    <td class="rank-name"><a href="/company/${esc(r.edinet_code)}" target="_blank" rel="noopener">${esc(r.company_name || '—')}</a></td>
    <td class="col-opt">${esc(r.industry || '—')}</td>
    <td class="num rank-score rank-metric" data-label="スコア">${fmt(r.score, 3)}</td>
    <td class="num col-opt">${fmt(r.per, 1)}</td>
    <td class="num col-opt">${fmt(r.pbr, 2)}</td>
    <td class="num col-opt">${fmt(r.roe, 1)}</td>
    <td class="num rank-metric" data-label="乖離率">${fmtGap(r.gap_ratio)}</td>
    <td class="rank-metric ${priceLevel === 'fresh' ? '' : 'stale-asof'}" data-label="株価 as-of">${esc(r.price_asof || '—')}</td>
  </tr>`).join('');
}

// 応答は 3〜4.5 秒かかる。その間に選び直されたら、先に出した要求の応答は捨てる
// （後から届いた古い応答が、新しいプリセットの並びを上書きしないように）。
let loadSeq = 0;

function setRankLoading(on) {
  const wrap = document.querySelector('.rank-wrap');
  wrap.classList.toggle('is-loading', on);
  wrap.setAttribute('aria-busy', on ? 'true' : 'false');
}

async function loadMorning() {
  const seq = ++loadSeq;
  const preset = document.getElementById('mor-preset').value;
  const topN   = document.getElementById('mor-topn').value;
  const dot    = document.getElementById('api-dot');
  const label  = document.getElementById('api-label');
  setRankLoading(true);
  document.getElementById('mor-generated').textContent = '読み込み中…';
  try {
    const d = await apiFetch(`/api/morning?preset=${encodeURIComponent(preset)}&top_n=${topN}`);
    if (seq !== loadSeq) return;
    setRankLoading(false);
    if (!d) return;
    renderVerdict(d.freshness, d.review);
    renderFreshness(d.freshness);
    syncFreshFold(d.freshness.overall_verdict);
    markMuAsof('enet', (d.freshness.mu || {}).level);
    markMuAsof('gbdt', (d.freshness.mu_gbdt || {}).level);
    renderRanking(d.recommend, (d.freshness.price || {}).level);
    document.getElementById('mor-generated').textContent = `集計時刻: ${d.generated_at}`;
    const lv = d.freshness.overall_verdict;
    dot.className = 'dot ' + (lv === 'fresh' ? 'dot-green' : lv === 'warn' ? 'dot-amber' : 'dot-red');
    label.textContent = lv === 'fresh' ? '最新データ' : (lv === 'warn' ? '一部が古い' : '古い/欠測あり');
  } catch (e) {
    if (seq !== loadSeq) return;
    setRankLoading(false);
    document.getElementById('mor-generated').textContent = '';
    // 前の並び（または「読み込み中…」）を残すと、取れなかったことに気づかず古い並びを読む
    document.getElementById('rank-body').innerHTML =
      '<tr><td colspan="10" class="muted rank-empty" style="padding:18px">'
      + 'ランキングを取得できませんでした（上の判定の理由を確認してください）</td></tr>';
    dot.className = 'dot dot-red';
    label.textContent = '取得失敗';
    // 判定を出せなかった＝発注の根拠が無いので赤にする（読み込み中の中立色のまま残さない）
    document.getElementById('verdict').className = 'verdict verdict-alert';
    document.getElementById('verdict-review').textContent = '';
    document.getElementById('verdict-head').textContent = '× 朝の集計を取得できませんでした';
    document.getElementById('verdict-reasons').innerHTML = `<li>${esc(e.message)}</li>`;
  }
}

// ── 今日の売買候補（#1228）──────────────────────────────────────────────────
// 実際の売買は「M-6 と M-2 の上位を買い、保有の下位 1/5 を売る」（ADR-0070）。売りの並びのキーは売り専用の
// 予測 S2（下側 20% 点・ADR-0076）で、S2 が使えない回はサーバーが M-6 の μ̂ へ倒して理由を返す。下位 1/5 でも今の
// 買い候補（下の 2 枚と同じ上位 10 社）なら、サーバーが「保有継続」にして `kept_by` を返す（ADR-0088）。その一覧を、財務指標の
// 点数のランキングの上に**並べて見せるだけ**——μ̂ を点数へ混ぜない（混ぜるなら昇格ゲートが要る・ADR-0030）。
// 読むのは保存済みの値だけで、プリセットや件数を選び直しても読み直さない（別の並びなので変わらない）。
const CAND_TOP_K = 10;   // 運用の単位（1 モデルの上位 10 社）
const CAND_MODELS = [
  { name: 'macro_enet', key: 'enet', cycle: '毎晩更新' },
  { name: 'macro_gbdt', key: 'gbdt', cycle: '約 1 か月ごとに更新' },
];
const CAND_ACTION = {
  'SELL': ['cand-tag-sell', '売却'],
  'HOLD': ['cand-tag-hold', '保有継続'],
  'データ不足': ['cand-tag-hold', 'データ不足'],
};

// 期待リターン（μ̂）と下振れの見込み（S2 の下側 20% 点）を % で出す。どちらも 52 週の対数リターンで、色は乖離率と同じ（正が良い）。
function fmtMu(v) {
  if (v === null || v === undefined) return '—';
  const n = Number(v) * 100;
  return `<span class="${n >= 0 ? 'gap-positive' : 'gap-negative'}">${n >= 0 ? '+' : ''}${n.toFixed(1)}%</span>`;
}

function candEmptyRow(cols, text) {
  return `<tr><td colspan="${cols}" class="cand-empty">${esc(text)}</td></tr>`;
}

function candCompany(r, tags) {
  const name = esc(r.company_name || '—');
  const link = r.edinet_code
    ? `<a href="/company/${esc(r.edinet_code)}" target="_blank" rel="noopener">${name}</a>` : name;
  return link + tags;
}

// 下位 1/5 に入ったが、今の買い候補なので「売却」にしなかった保有の印（ADR-0088）。
function keptTag(r) {
  const by = r.kept_by || [];
  return by.length
    ? `<span class="cand-tag cand-tag-both" title="下から 1/5 に入っていますが、${esc(by.join('・'))} の買い候補なので売却にしていません">買い候補</span>` : '';
}

// 予測が古いときは、上の鮮度の判定と同じ色で基準日を知らせる（`/api/morning` の応答が後から届く）。
function markMuAsof(key, level) {
  document.getElementById(`cand-${key}-asof`).classList.toggle('stale-asof', !!level && level !== 'fresh');
}

// 更新の間隔を基準日に添える。M-2 の基準日は 1 か月近く前でも正常で、添えないと止まって見える。
function renderBuyCandidates({ key, cycle }, res, inBoth) {
  const asof = document.getElementById(`cand-${key}-asof`);
  const body = document.getElementById(`cand-${key}-body`);
  if (res.status !== 'fulfilled' || !res.value) {
    asof.textContent = '取得できませんでした';
    body.innerHTML = candEmptyRow(4, (res.reason && res.reason.message) || '応答がありません');
    return;
  }
  const d = res.value;
  if (!d.saved || !(d.rows || []).length) {
    asof.textContent = '保存済みの結果がありません';
    body.innerHTML = candEmptyRow(4, 'バッチがまだ結果を保存していません（分析画面のこのモデルのタブで確かめられます）');
    return;
  }
  const a = d.asof || {};
  asof.textContent = a.snapshot_date
    ? `基準日 ${a.snapshot_date}（${cycle}）／今買える ${Number(d.n_total).toLocaleString()} 社のうち上位 ${d.rows.length} 社`
    : '基準日 不明（スコアはあるが日付の記録が無い）';
  body.innerHTML = d.rows.map(r => {
    const tags = (inBoth.has(r.edinet_code) ? '<span class="cand-tag cand-tag-both">両方</span>' : '')
      + `<span data-held="${esc(r.sec_code)}"></span><span data-check="${esc(r.edinet_code)}"></span>`;
    return `<tr>
      <td class="rank-num">${Number(r.rank)}</td>
      <td class="cand-code">${esc(r.sec_code || '—')}</td>
      <td class="cand-name">${candCompany(r, tags)}</td>
      <td class="num">${fmtMu(r.mu)}</td>
    </tr>`;
  }).join('');
}

// 買う前の確認 3 点の印（buy_checks.py・#1540）。判定も文もサーバーが作り、ここは印を差し込むだけ。
// 表に出した社のコードを渡すので、印の付く社と表の社は必ず同じ。表より後から届き、失敗しても表は残す。
const NO_CHECK = { tags: [{ level: 'check', label: '未確認', note: '通期の決算が無いため、確かめていません' }] };

async function markBuyChecks(codes) {
  const note = document.getElementById('cand-check-note');
  if (!codes.length) return;
  note.textContent = '買う前の確認の印を読み込んでいます…';
  try {
    const d = await apiFetch(`/api/buy-checks?codes=${codes.join(',')}`);
    document.querySelectorAll('[data-check]').forEach(el => {
      el.innerHTML = (d.checks[el.dataset.check] || NO_CHECK).tags.map(t =>
        `<span class="cand-tag cand-tag-${t.level === 'stop' ? 'stop' : 'check'}" title="${esc(t.note)}">${esc(t.label)}</span>`).join('');
    });
    note.textContent = d.note;
  } catch (e) {
    note.classList.add('stale-asof');
    note.textContent = `買う前の確認の印を読めませんでした（${e.message}）。印が無くても、確認済みという意味ではありません。`;
  }
}

// 「保有中」の印。保有は売りの判定が終わるまで分からないので、買い候補の表に置いた場所へ後から差し込む。
function markHeld(codes) {
  document.querySelectorAll('[data-held]').forEach(el => {
    if (codes.has(el.dataset.held)) el.innerHTML = '<span class="cand-tag cand-tag-held">保有中</span>';
  });
}

// どちらの保有で判定したか（#1553）。pasted は分析画面に貼った保有の控え（common.js）で、売買の記録の保有なら null。
// 貼った保有は、売買した後に貼り直していないと気づけるよう、入力した日を必ず添える。
function sellSource(pasted, count = '') {
  if (!pasted) return `売買の記録の保有${count}`;
  const day = pasted.day ? `${pasted.day} に入力` : '入力した日は分かりません';
  return `分析画面に貼った保有${count}（${day}・売買したら貼り直してください）`;
}

function renderSellCandidates(res, pasted) {
  const note = document.getElementById('cand-sell-note');
  const body = document.getElementById('cand-sell-body');
  note.classList.remove('stale-asof');
  // 判定できない日は「保有中」の印も付かない。黙っていると「どれも持っていない」と読める
  const failed = (head, why) => {
    note.textContent = head;
    body.innerHTML = candEmptyRow(5, `${why}（買い候補の「保有中」の印も付いていません）`);
  };
  if (res.status !== 'fulfilled' || !res.value) {
    failed(pasted ? `${sellSource(pasted)}を判定できませんでした` : '売買の記録の売り判定を取得できませんでした',
      (res.reason && res.reason.message) || '応答がありません');
    return;
  }
  const d = res.value;
  if (!d.n_holdings) {
    if (pasted) {
      failed(`${sellSource(pasted)}を判定できませんでした`, '貼った内容から証券コードを読み取れませんでした');
      return;
    }
    note.textContent = '保有がまだ入っていません';
    // 記録は任意（ADR-0085）。「記録すると出ます」とだけ書くと、記録しないと判定できないように読める
    body.innerHTML = candEmptyRow(5, '売買の記録が無くても、分析画面の「売り候補ランキング」に保有を貼れば、次に開いたときから、ここにも判定が出ます。貼った内容は、このブラウザの中にだけ残ります');
    return;
  }
  const count = ` ${Number(d.n_holdings)} 銘柄`;
  const rk = d.ranking;
  if (!rk) {
    failed(`${sellSource(pasted, count)}を判定できませんでした`, d.reason || '売り判定を作れませんでした');
    return;
  }
  // 並びに使った値を出す（ADR-0076）。S2 が使えずサーバーが M-6 の μ̂ へ倒した回は、見出しと色でそれを知らせる。
  const byS2 = rk.sell_key_source === 'sell_quantile';
  document.getElementById('cand-sell-key-th').textContent = byS2 ? '下振れの見込み' : '期待リターン';
  note.classList.toggle('stale-asof', !!rk.sell_key_fallback);
  // SBI の CSV なら口座が分かるので、分析画面と同じ「方針後」も出す。札だけだと、持ち続ける方針の株にも、
  // 朝の画面だけが「売却」と出る
  const bySbi = rk.input_format === 'sbi';
  const parts = [sellSource(pasted, count),
    `売却 ${Number(rk.n_sell)}・保有継続 ${Number(rk.n_hold)}`
    + (rk.n_no_data ? `・データ不足 ${Number(rk.n_no_data)}` : '')
    + (bySbi ? `・方針後の売却候補 ${Number(rk.n_policy_sell)}（NISA の株と、特定口座の優待株は保有）` : '')];
  if (rk.n_kept_buy) parts.push(`下から 1/5 のうち ${Number(rk.n_kept_buy)} 銘柄は今の買い候補なので、売却にしていません`);
  if ((rk.buy_sources_missing || []).length)
    parts.push(`${rk.buy_sources_missing.join('・')} の買い候補が読めないため、それを除いて判定しました`);
  if (rk.sell_key_fallback) parts.push('売り専用の予測が使えないため、M-6 の期待リターンの低い順で判定しました');
  if ((rk.n_sell || 0) + (rk.n_hold || 0) < 5) parts.push('5 銘柄未満のため「売却」は付きません（並び順だけ参考にしてください）');
  if (rk.mu_asof && rk.mu_asof.snapshot_date) parts.push(`基準日 ${rk.mu_asof.snapshot_date}`);
  const skipped = [...(rk.not_found || []), ...(rk.invalid || []).map(s => String(s).split(',')[0])];
  if (skipped.length) parts.push(`判定できない保有: ${skipped.join('・')}`);
  note.textContent = parts.join('／');
  body.innerHTML = (rk.results || []).map(r => {
    const [cls, label] = CAND_ACTION[r.action] || ['cand-tag-hold', r.action];
    const pnl = r.pnl_pct === null || r.pnl_pct === undefined ? '—'
      : `<span class="${r.pnl_pct >= 0 ? 'gap-positive' : 'gap-negative'}">${r.pnl_pct >= 0 ? '+' : ''}${Number(r.pnl_pct).toFixed(1)}%</span>`;
    const policy = bySbi && r.action === 'SELL' ? `<div class="cand-asof">方針後: ${esc(r.policy_action)}</div>` : '';
    return `<tr>
      <td><span class="cand-tag ${cls}">${esc(label)}</span></td>
      <td class="cand-code">${esc(r.sec_code || '—')}</td>
      <td class="cand-name">${candCompany(r, keptTag(r))}${policy}</td>
      <td class="num">${fmtMu(byS2 ? r.q20 : r.mu)}</td>
      <td class="num cand-opt">${pnl}</td>
    </tr>`;
  }).join('') || candEmptyRow(5, '判定できる保有がありません');
}

// 参考：単純な基準線（割安の 3 指標の順位の平均）の上位（#1436・ADR-0087）。買い候補ではないので CAND_MODELS へ足さない。
// 点は順位の平均（0〜1）で期待リターンではない。月に 1 回写した順位なので、写した日を必ず出す。
function renderBaseline(res, lists) {
  const asof = document.getElementById('cand-baseline-asof');
  const overlap = document.getElementById('cand-baseline-overlap');
  const body = document.getElementById('cand-baseline-body');
  overlap.textContent = '';
  if (res.status !== 'fulfilled' || !res.value) {
    asof.textContent = '取得できませんでした';
    body.innerHTML = candEmptyRow(4, (res.reason && res.reason.message) || '応答がありません');
    return;
  }
  const d = res.value;
  if (!d.saved || !(d.rows || []).length) {
    asof.textContent = 'まだ写しがありません';
    body.innerHTML = candEmptyRow(4, '夜間バッチが月に 1 回、この並びを写します。写した後に、ここへ出ます');
    return;
  }
  asof.textContent = `${d.snapshot_date} に写した順位（月に 1 回だけ更新）／今買える ${Number(d.n_total).toLocaleString()} 社のうち上位 ${d.rows.length} 社`;
  // 一覧を読めなかったモデルは「重なり 0 社」と書かない（違う会社を選んだように読める）。
  overlap.textContent = lists.map(m => m.codes.size
    ? `${m.label} の上位 ${m.codes.size} 社と重なるのは ${d.rows.filter(r => m.codes.has(r.edinet_code)).length} 社`
    : `${m.label} の一覧が読めないため、重なりは分かりません`).join('／');
  body.innerHTML = d.rows.map(r => {
    const tags = lists.filter(m => m.codes.has(r.edinet_code))
      .map(m => `<span class="cand-tag cand-tag-both">${esc(m.label)} にも</span>`).join('');
    return `<tr>
      <td class="rank-num">${Number(r.rank)}</td>
      <td class="cand-code">${esc(r.sec_code || '—')}</td>
      <td class="cand-name">${candCompany(r, tags)}</td>
      <td class="num">${fmt(r.score, 3)}</td>
    </tr>`;
  }).join('');
}

// 保有の売り判定。売買の記録に保有があればそれで、無ければ分析画面に貼った保有の控えで判定する（#1553）。
// 返すのは「保有中」の印を付ける証券コード（判定できなければ空）。
async function loadSellCandidates() {
  let pasted = null;
  let [sell] = await Promise.allSettled([apiFetch('/api/portfolio/sell-candidates')]);
  // 記録を読めなかったときは、控えで代わりに判定しない（記録があるのか無いのかが分からない）
  if (sell.status === 'fulfilled' && sell.value && !sell.value.n_holdings) {
    const saved = savedSellHoldings();
    if (saved.text.trim()) {
      pasted = saved;
      document.getElementById('cand-sell-note').textContent = `${sellSource(pasted)}を判定しています…`;
      // 分析画面の「売り候補を判定」と同じ受け口。保有は本文で送る（URL はサーバーのアクセスログに残る）。
      // 銘柄数は証券コードとして読めたものだけを数える（読めない行だけの控えを「2 銘柄」と言わない）
      [sell] = await Promise.allSettled([apiFetch('/api/plugins/sell_ranking/run', {
        method: 'POST', body: JSON.stringify({ holdings: saved.text }),
      }).then(rk => rk && { ranking: rk, n_holdings: rk.count + rk.not_found.length })]);
    }
  }
  renderSellCandidates(sell, pasted);
  const rk = sell.status === 'fulfilled' && sell.value ? sell.value.ranking : null;
  return new Set(rk ? [...(rk.results || []).map(r => r.sec_code), ...(rk.not_found || [])] : []);
}

// 買い候補の 2 本は互いに独立なので、1 本が失敗しても他は出す（allSettled）。売りの判定（数秒かかる）と参考の基準線は
// 同時に始めるが、遅れても失敗しても買い候補の表示を待たせないよう、別に待つ。
async function loadCandidates() {
  const baseline = Promise.allSettled([apiFetch('/api/morning/baseline')]);
  const buying = Promise.allSettled(CAND_MODELS.map(m => apiFetch(`/api/plugins/${m.name}/saved?limit=${CAND_TOP_K}`)));
  const selling = loadSellCandidates();
  const [enet, gbdt] = await buying;
  const codes = res => new Set(res.status === 'fulfilled' && res.value && res.value.rows
    ? res.value.rows.map(r => r.edinet_code) : []);
  const a = codes(enet), b = codes(gbdt);
  const inBoth = new Set([...a].filter(ec => b.has(ec)));
  renderBuyCandidates(CAND_MODELS[0], enet, inBoth);
  renderBuyCandidates(CAND_MODELS[1], gbdt, inBoth);
  markBuyChecks([...new Set([...a, ...b])]);
  selling.then(markHeld);
  renderBaseline((await baseline)[0], [{ label: 'M-6', codes: a }, { label: 'M-2', codes: b }]);
}

// data-change 属性を持つコントロールの変更で再読込（インラインハンドラを使わない）
document.addEventListener('change', (ev) => {
  if (!(ev.target instanceof HTMLElement) || ev.target.dataset.change !== 'reload') return;
  // 選び直したプリセットと件数を URL に残す（再読込・共有・ブックマークで同じ並びを開く・#1213）
  urlStateSet({
    preset: document.getElementById('mor-preset').value,
    n: document.getElementById('mor-topn').value,
  });
  loadMorning();
});

// URL の ?preset=&n= を選択へ戻す。選択肢に無い値は無視して既定で開く（common.js）。戻せたときだけ、選んだ並びが
// 見えるように参考のランキングを開いて始める（ふだんはたたむ・#1539）。
const restored = [urlStateApplySelect('mor-preset', 'preset'), urlStateApplySelect('mor-topn', 'n')];
document.getElementById('rank-details').open = restored.some(Boolean);

loadMorning();
loadCandidates();
