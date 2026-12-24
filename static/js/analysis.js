// Chart.js 用コンテナ: responsive+maintainAspectRatio:false は固定高さ+relative の親が必須。
// 親が auto 高さだと ResizeObserver がフィードバックループを起こし無限再描画になる。
function makeChartContainer(id, height) {
  return `<div style="position:relative;height:${height}px;margin-bottom:16px"><canvas id="${id}"></canvas></div>`;
}

let gapResults  = [];
let _gapScatter = null, _gapHist = null;

// バリュエーション分析の利用可否（業種別OLS の実行に依存）
let _gapDataExists    = false;  // /api/stats: 過去にOLSを実行しDBに予測値が残っている
let _olsRanThisSession = false; // このセッションで業種別OLSを実行した
let _modelStatus = null;         // /api/model/status キャッシュ（鮮度バー用）
// URL ?tab= で起動タブを指定（/company からの相互リンク等: /analysis?tab=gap など）
const _urlTab = new URLSearchParams(window.location.search).get('tab');

// 鮮度バーと gap-ready の表示を更新する。
// 利用可能条件: DBに予測値あり（過去実行）または このセッションでOLS実行済み。
function refreshGapAvailability() {
  const available = _gapDataExists || _olsRanThisSession;
  const ready = document.getElementById('gap-ready');
  if (ready) ready.style.display = available ? 'block' : 'none';
  _updateFreshnessBar(available);
  _updateGapHint(available);
}

// おすすめタブの「先に業種別OLS」の注意は、回帰結果が無いときだけ出す（夜間が毎晩作るので、
// 常に出すと誤った案内になる・#1177）。
function _updateGapHint(available) {
  const el = document.getElementById('rec-gap-hint');
  if (el) el.classList.toggle('hidden', !!available);
}

// /api/model/status を取得してキャッシュし、鮮度バーを再描画する。
async function fetchModelStatus() {
  try {
    _modelStatus = await apiFetch('/api/model/status');
    refreshGapAvailability();
  } catch(e) { /* 取得失敗は無視（バーは現状維持） */ }
}

// モデル鮮度バーの内容を DOM に反映する。
function _updateFreshnessBar(available) {
  const content = document.getElementById('freshness-content');
  if (!content) return;
  if (!available) {
    content.innerHTML =
      `<span class="freshness-badge freshness-none">モデル未計算</span>` +
      ` 業種別OLSの結果がまだありません（夜間バッチが毎晩作ります）。今すぐ作るときは` +
      ` <button class="btn btn-primary btn-sm" style="margin:0 6px" data-click="showTab" data-arg="sector_ols">業種別OLSのタブへ</button>` +
      ` 移って実行してください。`;
    return;
  }
  const s = _modelStatus;
  if (!s || !s.computed_at) {
    content.innerHTML = '<span class="freshness-badge freshness-none">モデル情報取得中…</span>';
    return;
  }
  const dtStr = s.computed_at.endsWith('Z') ? s.computed_at : s.computed_at + 'Z';
  const dt = new Date(dtStr);
  const dateStr = `${dt.getMonth() + 1}/${dt.getDate()}`;
  const daysAgo = s.staleness_days != null ? s.staleness_days : '?';
  const badgeCls = s.is_stale ? 'freshness-stale' : 'freshness-fresh';
  const badgeText = s.is_stale
    ? `最終計算: ${dateStr}（${daysAgo}日前・要更新）`
    : `最終計算: ${dateStr}（${daysAgo}日前）`;
  let extra = s.is_stale
    ? ' <span class="text-amber">⚠ 財務データが更新されています</span>' : '';
  if (_renderLightMode)
    extra += ' <span style="font-size:11px;color:var(--text-muted)">| 本番は再計算不可・ローカルで更新してください</span>';
  content.innerHTML =
    `<span class="freshness-badge ${badgeCls}">${esc(badgeText)}</span>` +
    ` ${Number(s.n_results).toLocaleString()}社の予測値${extra}`;
}
// ── 株価 as-of バー（Issue #416）─────────────────────────────────────────────
// 判定軸は p50（中央値）。max は「最新の 1〜2 銘柄」で新しく見えるため単独では出さない
// （実測 2026-08-02: max=07-31 は 2 銘柄・3,677 銘柄は 07-13）。
let _priceFresh = null;

const PRICE_FRESH_BADGE = {
  fresh: 'freshness-fresh', warn: 'freshness-stale',
  alert: 'freshness-alert', empty: 'freshness-none',
};

function _updatePriceFreshnessBar(d) {
  const content = document.getElementById('price-freshness-content');
  if (!content) return;
  _priceFresh = d && d.price_asof_p50 ? {
    p50: d.price_asof_p50, p05: d.price_asof_p05, max: d.price_asof_max,
    bdays: d.price_stale_bdays, level: d.price_freshness,
    nStale: d.price_n_stale_over_5d, nCodes: d.price_asof_codes,
  } : null;
  if (!_priceFresh) {
    content.innerHTML = '<span class="freshness-badge freshness-none">株価 as-of 不明（株価未収集）</span>';
    return;
  }
  const f = _priceFresh;
  const badge = `株価 as-of ${f.p50}（${f.bdays}営業日前・中央値）`;
  let extra = ` 最古 ${f.p05} / 5営業日超の遅れ ${Number(f.nStale).toLocaleString()}社` +
              ` / ${Number(f.nCodes).toLocaleString()}社中`;
  if (f.level === 'alert')
    extra += ' <strong class="text-red">⚠ この結果で発注しないでください</strong>';
  else if (f.level === 'warn')
    extra += ' <span class="text-amber">⚠ 株価が更新されていません</span>';
  content.innerHTML =
    `<span class="freshness-badge ${PRICE_FRESH_BADGE[f.level] || 'freshness-none'}"` +
    ` title="マクロ指標は週次株価の最終日でクリップされるため、株価が止まるとマクロも同じだけ止まります。マクロ単体の as-of が新しくても意味がありません。">` +
    `${esc(badge)}</span>${extra}`;
}

if (window.Chart){
  Chart.defaults.color = cssVar('--text-secondary');
  Chart.defaults.borderColor = cssVar('--border-subtle');
  Chart.defaults.font.family = "'Segoe UI', sans-serif";
}
// テーマを切り替えたら描き直すグラフ（#1396）。登録の仕組み（_keepRepaint・_repaintCharts）は common.js にある。
// 分析画面の描く関数はどれも前のグラフを destroy() してから作るので、呼び直しても重ならない（tests/test_templates_a11y.py が照合）。

window.onThemeChange = function(){
  if (window.Chart){
    Chart.defaults.color = cssVar('--text-secondary');
    Chart.defaults.borderColor = cssVar('--border-subtle');
  }
  _repaintCharts();
};

// 期待リターンの列名（#1262・CONTEXT.md「画面の表記」）。保存済みの表と実行後の表が同じ名前を読む。
// M-1/M-2/M-6 は 52 週先リターンの予測、M-3 は週次の潜在アルファの最新推定を 52 倍した値で、
// 算出方式が違う（大小を比べられない）ので M-3 だけ記号ごと別の名前にする。
// サイドバーが本文の上に積まれる幅（templates/analysis.html の `@media (max-width: 768px)` と同じ値）。
// この幅でタブを押したら本文の先頭へ移す。移さないと押した結果が画面の外に出る（#1265）。
const NARROW_LAYOUT_MQ = '(max-width: 768px)';

const MU_HEAD = {
  forecast: {label: 'μ̂（1年先）',
             tip: '1年先（52週）の期待リターンの予測（年率の対数リターン・無次元）。10.00% は年率 +10% を意味する。'},
  dlm:      {label: '年率化アルファ（α×52）',
             tip: '週次の潜在アルファ（その銘柄だけの上乗せ分）の最新推定値を 52 倍して年率に直した値（無次元）。'
                  + '1年先の予測ではなく、M-1/M-2/M-6 の μ̂ とは算出方式が違うので大小を比べない。'},
};
const MU_HEAD_BY_PLUGIN = {macro_dlm: MU_HEAD.dlm};
const muHead = name => MU_HEAD_BY_PLUGIN[name] || MU_HEAD.forecast;
const muHeadCell = (h, extraTip = '') =>
  `<span class="gloss" tabindex="0" data-tip="${esc(h.tip + extraTip)}">${esc(h.label)}</span>`;

// プラグインシステム
const PLUGIN_TAB_MAP = {
  'gap_analysis':       'gap',
  'recommend':          'recommend',
  'sell_ranking':       'sell_ranking',
  'net_cash_analysis':  'net_cash',
  'backtest':           'backtest',   // 特例エントリ。既存の静的タブ #tab-backtest を使用
  'model_comparison':   'model_comparison',   // 特例エントリ。静的タブ #tab-model_comparison を使用
  'virtual_portfolio':  'virtual_portfolio',  // 特例エントリ。静的タブ #tab-virtual_portfolio を使用
  'macro_risk_return':  'macro_risk_return',
  'macro_gbdt':         'macro_gbdt',
  'macro_dlm':          'macro_dlm',
};
// サイドバー項目の先頭につける目印（視認性のため。強調は active 状態で表現）
let _allTabs   = [];        // タブを持つ分析の tabId 一覧（initPlugins が構築）
let _pluginMeta = {};
// 閲覧専用の環境（writes_blocked・#733）。true なら heavy はローカル実行に限定（UIで無効化＋案内）
let _renderLightMode = false;

async function initLightMode(){
  try {
    const r = await fetch('/api/system/info');
    const d = await r.json();
    _renderLightMode = !!d.writes_blocked;  // サーバの heavy ガードと同じ判定（#733）
  } catch(e){ /* 取得失敗は通常モード扱い */ }
}


// 接続先は常に同じオリジン（CSP の connect-src 'self' で別ホストへは届かない・#851 で入力欄を撤去）
function apiBase() { return ''; }


let _preflight = { records: 0, stock_price_records: 0 };

async function preflight() {
  try {
    const d = await apiFetch('/api/stats');
    _preflight = d;
    const finOk = d.records > 0;
    const prOk  = (d.stock_price_records ?? 0) > 0;
    // 過去の業種別OLS実行でDBに予測値が残っていればバリュエーション分析を解放
    _gapDataExists = (d.records_with_prediction ?? 0) > 0;
    refreshGapAvailability();   // 即時: gap-ready 表示を反映
    _updatePriceFreshnessBar(d); // 株価 as-of バー（Issue #416）
    fetchModelStatus();          // 非同期: 鮮度バーの詳細を更新
    document.getElementById('status-fin-dot').style.background  = finOk ? 'var(--status-good)' : 'var(--status-bad)';
    document.getElementById('status-fin-text').textContent       = `${d.companies.toLocaleString()}社 / ${d.records.toLocaleString()}件`;
    document.getElementById('status-fin-text').style.color       = finOk ? 'var(--status-good)' : 'var(--status-bad)';
    document.getElementById('status-price-dot').style.background = prOk  ? 'var(--status-good)' : 'var(--status-bad)';
    document.getElementById('status-price-text').textContent     = `${(d.stock_price_records ?? 0).toLocaleString()}件`;
    document.getElementById('status-price-text').style.color     = prOk  ? 'var(--status-good)' : 'var(--status-bad)';
    [['btn-gap-analysis', !finOk], ['btn-recommend', !finOk],
     ['btn-backtest', !prOk],
     ['btn-bt-multi', !prOk], ['btn-mrr', !finOk || !prOk]].forEach(([id, disabled]) => {
      const el = document.getElementById(id);
      if (!el) return;
      el.disabled = disabled;
      el.title = disabled
        ? (!finOk ? '財務データを収集してください（収集ページ）'
                  : '株価履歴を収集してください（収集ページ）')
        : '';
    });
  } catch(e) {
    document.getElementById('status-fin-dot').style.background = 'var(--status-bad)';
    document.getElementById('status-fin-text').textContent     = 'API に接続できません';
    document.getElementById('status-fin-text').style.color     = 'var(--status-bad)';
  }
}

// ── バリュエーション分析 ─────────────────────────────────────────────────────────
async function runGapAnalysis() {
  const params = _collectParamValues('gap_analysis', _pluginMeta['gap_analysis']?.params_schema ?? {});
  // 入力のある条件は全部送る（以前は year だけで、最低配当利回りが黙って無視されていた）
  const qs = new URLSearchParams();
  for (const k of ['year', 'sort', 'min_div_yield']) {
    if (params[k] != null && params[k] !== '' && !Number.isNaN(params[k])) qs.set(k, params[k]);
  }
  const url = '/api/gap-analysis' + (qs.toString() ? `?${qs}` : '');
  // 実行中はボタンを止めて見せる（反応が見えず二重に押しやすかった・#1175）
  const btn = document.getElementById('btn-gap-analysis');
  const label = btn ? btn.innerHTML : '';
  if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spinner"></span> 分析中...'; }
  try {
    const d = await apiFetch(url);
    gapResults = d.results;
    document.getElementById('gap-count').textContent = d.count + '社';
    document.getElementById('gap-results-card').style.display = 'block';
    renderGap(gapResults);
    renderGapCharts(gapResults);
  } catch(e) {
    // 理由はサーバの文に任せる。404 は業種別OLS が未実行のときも入力の検証エラーのときもあり、
    // 前者の文は既に「先に「業種別OLS」を実行してください」を含む（plugins.ensure_dependencies）。
    // 画面で案内を足すと、検証エラーや 500 でも原因と違う案内が付いていた。
    showNotif('バリュエーション分析に失敗しました: ' + _errDetail(e));
  } finally {
    if (btn) { btn.disabled = false; btn.innerHTML = label; }
  }
}

function renderGap(rows) {
  const sortEl = document.getElementById('param-gap_analysis-sort');
  const sort = sortEl ? sortEl.value : 'desc';
  let sorted = [...rows];
  if (sort === 'total_return')
    sorted.sort((a,b) => (b.expected_total_return_pct??0) - (a.expected_total_return_pct??0));
  else if (sort === 'desc') sorted.sort((a,b) => (b.gap_ratio??0) - (a.gap_ratio??0));
  else                      sorted.sort((a,b) => (a.gap_ratio??0) - (b.gap_ratio??0));

  const tbody = document.getElementById('gap-tbody');
  tbody.innerHTML = sorted.map(r => {
    const gap = r.gap_ratio ?? 0;
    const gapCls = gap > 0 ? 'gap-positive' : 'gap-negative';
    const tr = r.expected_total_return_pct ?? 0;
    const trColor = tr > 0 ? 'var(--val-up)' : 'var(--val-down)';
    return `<tr>
      <td><span class="tag tag-blue">${esc(r.sec_code||r.edinet_code)}</span></td>
      <td>${r.edinet_code ? `<a href="/company/${esc(r.edinet_code)}" class="co-link" target="_blank" rel="noopener" style="font-weight:500">${esc(r.company_name)}</a>` : esc(r.company_name)}</td>
      <td><span class="tag tag-amber" style="font-size:11px">${esc(r.industry||'-')}</span></td>
      <td style="text-align:right;font-family:monospace;color:var(--text-secondary)">${r.year != null ? Number(r.year) : '-'}</td>
      <td style="text-align:right;font-family:monospace">${fmt0((r.actual_market_cap||0)/100)}</td>
      <td style="text-align:right;font-family:monospace">${fmt0((r.predicted_market_cap||0)/100)}</td>
      <td class="${gapCls}" style="text-align:right;font-family:monospace">${gap>0?'+':''}${gap}%</td>
      <td style="text-align:right;font-family:monospace;font-weight:600;color:${trColor}">${tr>0?'+':''}${tr}%</td>
      <td style="text-align:right;font-family:monospace;color:var(--status-warn)">${Number(r.div_yield_pct??0)}%</td>
      <td style="text-align:right;font-family:monospace;color:var(--text-muted)">${r.implied_per!=null?Number(r.implied_per):'-'}</td>
      <td style="text-align:right;font-family:monospace;color:var(--text-secondary)">${Number(r.expected_gap_6m)}%</td>
      <td style="text-align:right;font-family:monospace;color:var(--text-secondary)">${Number(r.expected_gap_12m)}%</td>
      <td style="text-align:right">
        <span class="tag ${r.conv_score_12m>60?'tag-green':r.conv_score_12m>40?'tag-amber':'tag-red'}" title="ヒューリスティック参考値">${Number(r.conv_score_12m)}</span>
      </td>
    </tr>`;
  }).join('');
}

// ソート順は手元で並べ直すだけなので、変えたらその場で描き直す（押し直しを要らなくする）
document.addEventListener('change', (e) => {
  if (e.target && e.target.id === 'param-gap_analysis-sort' && gapResults.length) renderGap(gapResults);
});

// 横断分布: 理論 vs 実際 の散布図 ＋ 乖離率ヒストグラム
function renderGapCharts(rows) {
  _keepRepaint('gap', () => renderGapCharts(rows));
  const card = document.getElementById('gap-charts-card');
  if (!window.Chart) { return; }   // CDN 未読込時は静かにスキップ

  // 散布図（対数軸・億円）。market_cap は百万円 → /100 で億円
  const pts = rows.filter(r => (r.actual_market_cap||0) > 0 && (r.predicted_market_cap||0) > 0);
  const scatterData = pts.map(r => ({ x: r.actual_market_cap/100, y: r.predicted_market_cap/100 }));
  const ptColors = pts.map(r => (r.predicted_market_cap >= r.actual_market_cap) ? cssVarAlpha('--status-good', .6) : cssVarAlpha('--val-down', .6));
  let mn = Infinity, mx = -Infinity;
  scatterData.forEach(p => { mn = Math.min(mn, p.x, p.y); mx = Math.max(mx, p.x, p.y); });
  if (!isFinite(mn) || !isFinite(mx) || mn <= 0) { mn = 1; mx = 10; }
  if (_gapScatter) _gapScatter.destroy();
  _gapScatter = new Chart(document.getElementById('chart-gap-scatter'), {
    type:'scatter',
    data:{ datasets:[
      { label:'企業', data:scatterData, pointBackgroundColor:ptColors, pointRadius:3, pointHoverRadius:5 },
      { label:'理論＝実際（基準線）', type:'line', data:[{x:mn,y:mn},{x:mx,y:mx}], showLine:true,
        borderColor:cssVar('--text-muted'), borderDash:[5,4], pointRadius:0, fill:false },
    ]},
    options:{ responsive:true, maintainAspectRatio:false,
      plugins:{ legend:{labels:{color:cssVar('--text-body')}},
        tooltip:{ callbacks:{ label:(c)=>`実際 ${fmt0(c.parsed.x)} / 理論 ${fmt0(c.parsed.y)} 億円` } } },
      scales:{
        x:{ type:'logarithmic', title:{display:true, text:'実際時価総額（億円）', color:cssVar('--text-muted')}, ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
        y:{ type:'logarithmic', title:{display:true, text:'理論時価総額（億円）', color:cssVar('--text-muted')}, ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
      }}
  });

  // 乖離率ヒストグラム
  const BINS = [
    {lo:-Infinity, hi:-50, label:'< -50%'},
    {lo:-50, hi:-30, label:'-50〜-30'},
    {lo:-30, hi:-10, label:'-30〜-10'},
    {lo:-10, hi:0,   label:'-10〜0'},
    {lo:0,   hi:10,  label:'0〜10'},
    {lo:10,  hi:30,  label:'10〜30'},
    {lo:30,  hi:50,  label:'30〜50'},
    {lo:50,  hi:Infinity, label:'> 50%'},
  ];
  const counts = BINS.map(b => rows.filter(r => { const g = r.gap_ratio; return g != null && g >= b.lo && g < b.hi; }).length);
  const histColors = BINS.map(b => b.lo >= 0 ? cssVar('--val-up') : cssVar('--val-down'));
  if (_gapHist) _gapHist.destroy();
  _gapHist = new Chart(document.getElementById('chart-gap-hist'), {
    type:'bar',
    data:{ labels:BINS.map(b=>b.label), datasets:[{ label:'社数', data:counts, backgroundColor:histColors, borderRadius:3 }] },
    options:{ responsive:true, maintainAspectRatio:false,
      plugins:{ legend:{display:false} },
      scales:{ x:{ ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
               y:{ title:{display:true, text:'社数', color:cssVar('--text-muted')}, ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')}, beginAtZero:true } }}
  });

  card.style.display = 'block';
}

function exportGapCSV() {
  if (!gapResults.length) return;
  const h = '証券コード,企業名,業種,年度,実際時価総額,予測時価総額,乖離率%,期待総リターン%,配当利回り%,implied PER,implied PBR,予測株価,実際株価,期待乖離6M%,期待乖離12M%,収束スコア12M(参考)\n';
  const b = gapResults.map(r=>[r.sec_code,r.company_name,r.industry,r.year??'',r.actual_market_cap,r.predicted_market_cap,r.gap_ratio,r.expected_total_return_pct,r.div_yield_pct,r.implied_per??'',r.implied_pbr??'',r.pred_price??'',r.actual_price??'',r.expected_gap_6m,r.expected_gap_12m,r.conv_score_12m].join(',')).join('\n');
  dl('﻿'+h+b, 'valuation_analysis.csv');
}

// ── おすすめ銘柄 ────────────────────────────────────────────────────
// 初期値は plugins/recommend.py の PRESETS["バランス型"]（無い指標は 0）。実行ボタンは 0 でない値だけを
// 送るので、ずれるとプリセットを押さずに実行した並びが昇格ゲートの測ったバランス型と別物になる（#1046）。
// tests/test_recommend.py が照合する。
const WEIGHT_LABELS = {
  'z_roe':          ['ROE（収益性）',        1.0],
  'z_op_margin':    ['営業利益率（効率性）',  1.0],
  'z_revenue':      ['売上規模',              0.8],
  'z_cf_ratio':     ['CF余力',               0.8],
  'z_equity_ratio': ['財務安全性',            0.5],
  'z_eps':          ['EPS（1株利益）',        0.0],
  'gap_ratio':      ['乖離率（業種別OLS）',  0.5],
  'z_de_ratio':     ['D/Eレシオ低さ',         0.0],
  'z_momentum':     ['価格モメンタム（12-1ヶ月）', 0.5],
  // μ̂ は既定 0（＝使わない）。重みを付けるときは下のフィルター欄で「μ̂ の出所」を選ぶ
  // （未選択のまま重みだけ付けると API が 400 で理由を返す・Issue #423 子4）。
  'mu':             ['期待リターン μ̂（要モデル選択）', 0.0],
};

let recResults = [];
let recPresets = {};

async function initRecommend() {
  try {
    const d = await apiFetch('/api/recommend/presets');
    recPresets = d.presets;
    renderWeightGrid();
  } catch(e) { console.error('プリセット取得失敗:', e); }
}

function renderWeightGrid() {
  const grid = document.getElementById('weight-grid');
  if (!grid) return;
  grid.innerHTML = '';
  for (const [key, [label, def]] of Object.entries(WEIGHT_LABELS)) {
    grid.innerHTML += `
      <div style="background:var(--bg-sunken);border-radius:8px;padding:10px">
        <label for="range-${key}" style="display:block;font-size:11px;color:var(--text-muted);margin-bottom:6px">${label}</label>
        <div style="display:flex;align-items:center;gap:8px">
          <input type="range" min="-2" max="3" step="0.1" value="${def}"
            style="flex:1;accent-color:var(--accent);cursor:pointer"
            data-input="syncWVal" data-target="w-val-${key}"
            id="range-${key}">
          <span id="w-val-${key}" style="font-size:14px;font-weight:600;color:var(--accent-text);min-width:32px;text-align:right">${def.toFixed(1)}</span>
        </div>
      </div>`;
  }
}

function applyPreset(name) {
  const weights = recPresets[name];
  if (!weights) return;
  for (const key of Object.keys(WEIGHT_LABELS)) {
    const range = document.getElementById(`range-${key}`);
    const label = document.getElementById(`w-val-${key}`);
    if (!range) continue;
    const val = weights[key] ?? 0;
    range.value = val;
    label.textContent = val.toFixed(1);
  }
}

async function runRecommend() {
  // 株価が古いときは実行をブロックせず確認だけ挟む（z_momentum を外した分析など
  // 正当な用途を殺さない・無意識のクリックだけ止める・Issue #416）。
  if (_priceFresh && _priceFresh.level === 'alert') {
    const ok = await confirmDialog({
      title: `株価が ${_priceFresh.p50} 時点で止まっています（${_priceFresh.bdays}営業日前・中央値）`,
      lines: ['PER・PBR・モメンタムを含むスコアはこの日付時点の値です。',
              {text: 'この結果で発注しないでください。', strong: true}],
      question: '分析だけ続けますか？',
      okLabel: '分析を続ける',
    });
    if (!ok) return;
  }
  const btn = document.getElementById('btn-recommend');
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner"></span> 分析中...';

  const weights = {};
  for (const key of Object.keys(WEIGHT_LABELS)) {
    const val = parseFloat(document.getElementById(`range-${key}`)?.value ?? 0);
    if (val !== 0) weights[key] = val;
  }
  const recMeta = _pluginMeta['recommend'];
  const filterSchema = recMeta ? Object.fromEntries(
    Object.entries(recMeta.params_schema).filter(([k, v]) => v.type !== 'weights' && k !== 'preset')
  ) : {};
  const filterParams = _collectParamValues('recommend', filterSchema);

  try {
    const d = await apiFetch('/api/recommend', {
      method: 'POST',
      body: JSON.stringify({ weights, ...filterParams })
    });
    recResults = d.results;
    document.getElementById('rec-result-title').textContent =
      `分析結果：上位${d.count}社（候補${d.total_candidates}社中）`;
    // TOPIX 移行措置・新規採用の件数と母集団比率、台帳が無いときのバナー（#1013）
    document.getElementById('rec-notes').innerHTML = indexEventsNote(d.index_events);
    // μ̂ に重みを付けたのに producer 未実行で落ちたケースを明示する（黙って
    // カバレッジだけ下がると「効いていない」ことが画面から分からない・Issue #423 子4）。
    if (weights.mu && d.mu_available === false) {
      showNotif(`μ̂（${d.mu_source}）のスコアが未蓄積のため、この結果は μ̂ 抜きで計算されています`);
    }
    // レスポンス同梱の鮮度でバーを更新（/api/stats 取得後に株価が進んだ場合の追随）
    const pf = d.price_freshness;
    if (pf) _updatePriceFreshnessBar({
      price_asof_p50: pf.price_asof_p50, price_asof_p05: pf.price_asof_p05,
      price_asof_max: pf.price_asof_max, price_stale_bdays: pf.stale_bdays,
      price_freshness: pf.level, price_n_stale_over_5d: pf.n_stale_over_5d,
      price_asof_codes: pf.n_codes,
    });
    const staleFrom = pf && pf.price_asof_p50;

    const tbody = document.getElementById('rec-tbody');
    tbody.innerHTML = '';
    for (const r of d.results) {
      const rankColor = r.rank === 1 ? 'var(--status-warn)' : r.rank <= 3 ? 'var(--status-warn-text)' : 'var(--text)';
      const scoreColor = r.score > 2 ? 'var(--val-up)' : r.score > 0 ? 'var(--accent-text)' : 'var(--text-secondary)';
      const fmtPct = (v, good='positive') => v == null ? '-'
        : `<span class="gap-${v >= 0 ? good : (good==='positive'?'negative':'positive')}">${v >= 0 ? '+' : ''}${v.toFixed(1)}%</span>`;
      const fmtCap = v => v == null ? '-' : Math.round(v / 100).toLocaleString() + '億円';
      tbody.innerHTML += `
        <tr>
          <td style="font-weight:700;color:${rankColor};font-size:15px">${Number(r.rank)}</td>
          <td style="color:var(--status-info);font-weight:600">${esc(r.sec_code || '-')}</td>
          <td>${r.edinet_code ? `<a href="/company/${esc(r.edinet_code)}" class="co-link" target="_blank" rel="noopener" style="font-weight:600">${esc(r.company_name)}</a>` : esc(r.company_name)}${indexEventBadge(r.index_event)}</td>
          <td style="color:var(--text-secondary);font-size:11px">${esc(r.industry || '-')}</td>
          <td style="font-weight:700;color:${scoreColor}">${r.score.toFixed(2)}</td>
          <td>${r.roe != null ? r.roe.toFixed(1) + '%' : '-'}</td>
          <td>${r.op_margin != null ? r.op_margin.toFixed(1) + '%' : '-'}</td>
          <td>${fmtPct(r.rev_growth_display)}${r.rev_growth_note ? `<div class="cell-note">${esc(r.rev_growth_note)}</div>` : ''}</td>
          <td>${fmtPct(r.gap_ratio)}</td>
          <td style="color:var(--text-secondary);font-size:12px">${fmtCap(r.market_cap)}</td>
          <td style="font-size:11px;color:${staleFrom && r.price_asof && r.price_asof < staleFrom ? 'var(--status-bad)' : 'var(--text-muted)'}">${esc(r.price_asof || '-')}</td>
        </tr>`;
    }
    document.getElementById('rec-result-card').style.display = 'block';
  } catch(e) {
    showNotif('おすすめ銘柄の分析に失敗しました: ' + _errDetail(e));
  } finally {
    btn.disabled = false;
    btn.innerHTML = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg> おすすめ銘柄を分析';
  }
}

function exportRecommendCSV() {
  if (!recResults.length) return;
  const header = '順位,証券コード,企業名,業種,スコア,ROE%,営業利益率%,売上成長率%,乖離率%,時価総額(百万円),株価日,売上成長率の注記';
  const rows = recResults.map(r =>
    [r.rank, r.sec_code, r.company_name, r.industry, r.score,
     r.roe, r.op_margin, r.rev_growth_display, r.gap_ratio, r.market_cap,
     r.price_asof || '', r.rev_growth_note || ''].join(','));
  dl([header, ...rows].join('\n'), 'recommend.csv');
}

// ── 売り候補ランキング（保有の中で、売り専用の予測 S2 が低い下位 1/5 を売る・ADR-0071・ADR-0076）──────────
// 手法は 1 つだけ。プリセット・ウェイト・閾値・トレンド補正・予測の出所は持たない（送るのは保有だけ）。
// S2 が使えない回はサーバーが M-6 の μ̂ で並べ、理由を sell_key_fallback に入れて返す（画面は理由を出すだけ）。
const SELL_KEY_S2 = 'sell_quantile';   // 応答の sell_key_source（plugins/sell_ranking.py の SELL_KEY_S2）
let sellResults = [];

// 売り判定タブの初期化: 貼った保有の控え（common.js）を入力欄へ戻し、入力のたびに控えを書き直す。
function initSellRanking() {
  const ta = document.getElementById('param-sell_ranking-holdings');
  if (ta) {
    const saved = savedSellHoldings().text;
    if (saved) ta.value = saved;
    ta.addEventListener('input', () => saveSellHoldings(ta.value));
  }
}

async function runSellRanking() {
  const ta = document.getElementById('param-sell_ranking-holdings');
  const holdings = ta ? ta.value : '';
  if (!holdings.trim()) { showNotif('保有銘柄を入力してください'); return; }

  const btn = document.getElementById('btn-sell-ranking');
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner"></span> 判定中...';
  try {
    const d = await apiFetch('/api/plugins/sell_ranking/run', {method:'POST', body:JSON.stringify({holdings})});
    renderSellRanking(d);
  } catch(e) {
    showNotif('売り判定に失敗しました: ' + _errDetail(e));
  } finally {
    btn.disabled = false;
    btn.innerHTML = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="2 12 6 12 9 3 15 21 18 12 22 12"/></svg> 売り候補を判定';
  }
}

// ── 売買の記録と運用成績（#1222）──────────────────────────────────────────────
// 計算はすべてサーバー（portfolio_ledger.py）。画面は入力を送り、返ってきた値を並べるだけ。
// 記録は追記のみで、取消は行を消さずに取消の行を足す（消えたように見せず「取消済み」と出す）。
const LEDGER_SIDE_LABEL = {buy: '買い', sell: '売り', split: '分割・併合', void: '取消'};
let pfSummary = null;
let _pfLoaded = false;

function _pfPct(x, digits = 1) {
  if (x == null) return '-';
  const v = x * 100;
  return `<span class="${v >= 0 ? 'gap-positive' : 'gap-negative'}">${v >= 0 ? '+' : ''}${v.toFixed(digits)}%</span>`;
}
function _pfYen(x, signed) {
  if (x == null) return '-';
  const s = `${signed && x > 0 ? '+' : ''}${Math.round(x).toLocaleString()}円`;
  return signed ? `<span class="${x >= 0 ? 'gap-positive' : 'gap-negative'}">${s}</span>` : s;
}
const _pfNum = (x, digits = 2) =>
  x == null ? '-' : Number(x).toLocaleString('ja-JP', {maximumFractionDigits: digits});

// 売買の別で、要る欄だけを出す（分割は比率だけ・買いと売りは単価と株数と手数料）。
function onLedgerSideChange() {
  const split = document.getElementById('ledger-side').value === 'split';
  document.querySelectorAll('.ledger-trade-field').forEach(el => el.classList.toggle('hidden', split));
  document.querySelectorAll('.ledger-split-field').forEach(el => el.classList.toggle('hidden', !split));
  document.getElementById('ledger-date-label').textContent = split ? '効力が生じた日' : '約定日';
}

// タブを開いたときに 1 回だけ読む（記録・取消のたびに読み直す）。
function loadPortfolioOnce() {
  if (_pfLoaded) return;
  _pfLoaded = true;
  const d = document.getElementById('ledger-date');
  if (d && !d.value) d.value = localDateStr();
  loadPortfolio();
}

async function loadPortfolio() {
  try {
    const [ledger, summary] = await Promise.all([
      apiFetch('/api/portfolio/ledger'), apiFetch('/api/portfolio/summary')]);
    renderLedger(ledger.entries || []);
    renderPortfolio(summary);
  } catch (e) {
    _pfLoaded = false;   // 次にタブを開いたときに読み直す
    showNotif('売買の記録を読めませんでした: ' + _errDetail(e));
  }
}

function renderLedger(entries) {
  const live = entries.filter(e => e.side !== 'void' && !e.voided).length;
  document.getElementById('ledger-list-summary').textContent =
    `記録の一覧（${live}件${entries.length > live ? `・取消を含めて ${entries.length}件` : ''}）`;
  const muted = 'color:var(--text-muted)';
  document.getElementById('ledger-tbody').innerHTML = entries.map(e => {
    const dead = e.voided || e.side === 'void';
    const style = dead ? ` style="${muted}"` : '';
    const detail = e.side === 'split'
      ? `<td colspan="3"${style}>1 株 → ${_pfNum(e.split_ratio, 4)} 株</td>`
      : e.side === 'void'
        ? `<td colspan="3"${style}>${Number(e.voids_id)} 番の行を取消</td>`
        : `<td style="text-align:right${dead ? ';' + muted : ''}">${_pfNum(e.price)}</td>`
          + `<td style="text-align:right${dead ? ';' + muted : ''}">${_pfNum(e.quantity, 4)}</td>`
          + `<td style="text-align:right${dead ? ';' + muted : ''}">${e.fee ? _pfNum(e.fee, 0) : '-'}</td>`;
    const action = e.side === 'void' ? ''
      : e.voided ? '<span class="tag tag-amber">取消済み</span>'
      : `<button type="button" class="btn btn-secondary btn-sm" data-click="voidLedgerEntry" data-arg="${Number(e.id)}"`
        + ` aria-label="${Number(e.id)} 番の行を取消">取消</button>`;
    return `<tr>
      <td${style}>${esc(e.trade_date || '-')}</td>
      <td${style}>${esc(LEDGER_SIDE_LABEL[e.side] || e.side)}</td>
      <td${style}>${esc(e.sec_code || '-')}</td>
      ${detail}
      <td${style}>${esc(e.memo || '')}</td>
      <td>${action}</td>
    </tr>`;
  }).join('') || `<tr><td colspan="8" style="${muted}">記録はまだありません</td></tr>`;
}

function renderPortfolio(s) {
  pfSummary = s;
  const has = (s.n_entries || 0) > 0;
  document.getElementById('pf-empty').classList.toggle('hidden', has);
  document.getElementById('pf-body').classList.toggle('hidden', !has);
  document.getElementById('btn-ledger-fill').classList.toggle('hidden', !(s.holdings || []).length);
  if (!has) return;

  const notes = [];
  (s.warnings || []).forEach(w => notes.push(`<span class="text-amber">⚠ ${esc(w)}</span>`));
  (s.problems || []).forEach(p => notes.push(`<span class="text-amber">⚠ ${esc(p)}</span>`));
  const p = s.performance || {};
  if (p.bench_missing_weeks)
    notes.push(`<span class="text-amber">⚠ TOPIX の値が無い週が ${Number(p.bench_missing_weeks)} 週あります`
      + '（その週の TOPIX は 0% として数えています。マクロ収集が止まっていないか確かめてください）</span>');
  document.getElementById('pf-notes').innerHTML = notes.join('<br>');

  document.getElementById('pf-total').innerHTML = _pfPct(p.total_return);
  document.getElementById('pf-bench').innerHTML = _pfPct(p.bench_return);
  document.getElementById('pf-excess').innerHTML = p.excess == null ? '-'
    : `${_pfPct(p.excess)}<span style="font-size:11px;color:var(--text-muted)"> ポイント</span>`;
  document.getElementById('pf-dd').innerHTML = p.max_drawdown == null ? '-'
    : `${(p.max_drawdown * 100).toFixed(1)}%<span style="font-size:12px;color:var(--text-muted)">`
      + `（${(p.bench_max_drawdown * 100).toFixed(1)}%）</span>`;
  document.getElementById('pf-pnl').innerHTML =
    `実現損益 ${_pfYen(s.realized_pnl, true)} ／ 評価損益 ${_pfYen(s.unrealized_pnl, true)}`
    + (p.n_weeks ? ` ／ 測った期間 ${Number(p.n_weeks)} 週` : '');

  const muted = 'color:var(--text-muted)';
  document.getElementById('pf-tbody').innerHTML = (s.holdings || []).map(h => `<tr>
      <td style="color:var(--status-info);font-weight:600">${esc(h.sec_code)}</td>
      <td>${esc(h.name || '（企業の表に無い銘柄）')}</td>
      <td style="text-align:right">${_pfNum(h.quantity, 4)}</td>
      <td style="text-align:right">${_pfNum(h.avg_cost)}</td>
      <td style="text-align:right">${h.last_close == null ? '-'
        : `${_pfNum(h.last_close)}<span style="font-size:11px;${muted}"> ${esc(h.last_close_date || '')}</span>`}</td>
      <td style="text-align:right">${_pfYen(h.market_value)}</td>
      <td style="text-align:right">${_pfYen(h.unrealized_pnl, true)}</td>
      <td style="text-align:right">${h.unrealized_pct == null ? '-' : _pfPct(h.unrealized_pct / 100)}</td>
    </tr>`).join('') || `<tr><td colspan="8" style="${muted}">今持っている銘柄はありません</td></tr>`;

  document.getElementById('pf-months').innerHTML = (p.months || []).slice().reverse().map(m => `<tr>
      <td>${esc(m.month)}</td>
      <td style="text-align:right">${_pfPct(m.ret)}</td>
      <td style="text-align:right">${_pfPct(m.bench_ret)}</td>
      <td style="text-align:right">${_pfPct(m.excess)}</td>
    </tr>`).join('') || `<tr><td colspan="4" style="${muted}">まだ 1 週も測れていません</td></tr>`;
}

async function addLedgerEntry() {
  const val = id => document.getElementById(id).value.trim();
  const num = id => (val(id) === '' ? null : Number(val(id)));
  const side = val('ledger-side');
  const body = {side, sec_code: val('ledger-code'), trade_date: val('ledger-date'), memo: val('ledger-memo') || null};
  if (side === 'split') body.split_ratio = num('ledger-ratio');
  else Object.assign(body, {price: num('ledger-price'), quantity: num('ledger-qty'), fee: num('ledger-fee')});

  const btn = document.getElementById('btn-ledger-add');
  btn.disabled = true;
  try {
    await apiFetch('/api/portfolio/ledger', {method: 'POST', body: JSON.stringify(body)});
    showNotif(`${LEDGER_SIDE_LABEL[side]}を記録しました（${body.sec_code}）`, 'success');
    // 続けて入れやすいよう、売買の別と日付は残して銘柄ごとの欄だけ空にする
    ['ledger-code', 'ledger-price', 'ledger-qty', 'ledger-fee', 'ledger-ratio', 'ledger-memo']
      .forEach(id => { document.getElementById(id).value = ''; });
    document.getElementById('ledger-list').open = true;
    await loadPortfolio();
    document.getElementById('ledger-code').focus();
  } catch (e) {
    showNotif('記録できませんでした: ' + _errDetail(e));
  } finally {
    btn.disabled = false;
  }
}

async function voidLedgerEntry(id) {
  const ok = await confirmDialog({
    title: `${id} 番の行を取り消します`,
    lines: ['行は消えず「取消済み」として残ります',
            {text: '取消は元に戻せません。間違えて取り消したら、同じ内容を入れ直してください', strong: true}],
    okLabel: '取り消す',
  });
  if (!ok) return;
  try {
    await apiFetch(`/api/portfolio/ledger/${encodeURIComponent(id)}/void`, {method: 'POST'});
    showNotif(`${id} 番の行を取り消しました`, 'success');
    await loadPortfolio();
  } catch (e) {
    showNotif('取り消せませんでした: ' + _errDetail(e));
  }
}

// 記録の保有を、売り候補の入力欄の書式（証券コード, @取得単価, 持ち始めた日）へ写す。
// 入力欄に別の内容があるときは、上書きする前に確かめる。
async function fillHoldingsFromLedger() {
  const holdings = (pfSummary && pfSummary.holdings) || [];
  if (!holdings.length) { showNotif('記録に保有がありません'); return; }
  const text = holdings.map(h =>
    `${h.sec_code}, @${Number(h.avg_cost.toFixed(2))}${h.buy_date ? ', ' + h.buy_date : ''}`).join('\n');
  const ta = document.getElementById('param-sell_ranking-holdings');
  if (ta.value.trim() && ta.value.trim() !== text) {
    const ok = await confirmDialog({
      title: '入力欄の内容を、記録の保有で置き換えます',
      lines: [`記録の保有: ${holdings.length} 銘柄`, {text: '今の入力欄の内容は消えます', strong: true}],
      okLabel: '置き換える',
    });
    if (!ok) return;
  }
  ta.value = text;
  saveSellHoldings(text);
  showNotif(`記録の保有 ${holdings.length} 銘柄を入れました`, 'success');
}

// SBI 証券の「保有証券一覧」CSV をファイルから入力欄へ入れる。読み取り・照合はサーバー（sbi_holdings.py）。
// 書き出しは Shift_JIS。UTF-8 で保存し直したファイルも読めるよう、UTF-8 として壊れていなければそちらを使う。
function pickHoldingsCsv() {
  const f = document.getElementById('sell-csv-file');
  f.value = '';   // 同じファイルを選び直しても change を起こす
  f.click();
}

function _decodeCsv(buf) {
  try { return new TextDecoder('utf-8', {fatal: true}).decode(buf); }
  catch (e) { return new TextDecoder('shift_jis').decode(buf); }
}

async function loadHoldingsCsv() {
  const file = this.files && this.files[0];
  if (!file) return;
  let text;
  try { text = _decodeCsv(await file.arrayBuffer()); }
  catch (e) { showNotif('CSV を読めませんでした: ' + _errDetail(e)); return; }
  const ta = document.getElementById('param-sell_ranking-holdings');
  if (ta.value.trim() && ta.value.trim() !== text.trim()) {
    const ok = await confirmDialog({
      title: '入力欄の内容を、CSV の中身で置き換えます',
      lines: [`ファイル: ${file.name}`, {text: '今の入力欄の内容は消えます', strong: true}],
      okLabel: '置き換える',
    });
    if (!ok) return;
  }
  ta.value = text;
  saveSellHoldings(text);
  showNotif(`${file.name} を入れました。「売り候補を判定」を押してください`, 'success');
}

// 方針後の色（並び・札は変えない表示の層。plugins/sell_ranking.py の POLICY_*）
const SELL_POLICY_STYLE = {sell: '--val-down', keep: '--status-info', none: '--text-muted'};
// 口座の短い名前（plugins/sell_ranking.py の accounts[].account・sbi_holdings.ACCOUNT_*）
const SELL_ACCOUNT_SHORT = {
  taxable: '特定', general: '一般', nisa_growth: '成長', nisa_tsumitate: 'つみたて', old_nisa: '旧NISA',
};
const _sellAccounts = r => (r.accounts || []).map(a =>
  `${SELL_ACCOUNT_SHORT[a.account] || a.account} ${Number(a.quantity).toLocaleString()}`).join(' / ');

// トークン名だけを保持し、使用時に var(--…) にする（テーマを切り替えるとブラウザが塗り替える・#1394）。
const SELL_ACTION_STYLE = {
  'SELL':    ['--val-down', '売却'],
  'HOLD':    ['--text-muted', '保有継続'],
  'データ不足': ['--text-muted', 'データ不足'],
};
const SELL_TREND_STYLE = {
  '下落': '--val-down-text', '上昇': '--val-up-text', '横ばい': '--text-secondary', '不明': '--text-muted',
};

// 下位 1/5 に入ったが、今の買い候補なので「売却」にしなかった保有の印（ADR-0088）
const _sellKeptTag = r => (r.kept_by || []).length
  ? ` <span class="tag tag-blue" style="white-space:nowrap" title="下から 1/5 に入っていますが、${esc(r.kept_by.join('・'))} の買い候補なので売却にしていません">買い候補</span>` : '';

function renderSellRanking(d) {
  sellResults = d.results || [];
  const noData = d.n_no_data ? ` / データ不足 ${d.n_no_data}` : '';
  const bySbi = d.input_format === 'sbi';
  const policySell = bySbi ? `・方針後の売却候補 ${d.n_policy_sell || 0}` : '';
  document.getElementById('sell-result-title').textContent =
    `判定結果：${d.count}社（売却 ${d.n_sell} / 保有継続 ${d.n_hold}${noData}${policySell}）`;

  const notes = [];
  // 方針後の列（SBI の CSV のとき）: 札は変えず、NISA と優待株を保有に倒した結果を横に出す
  if (bySbi)
    notes.push('<span style="color:var(--text-muted)">※ 方針後: NISA の株は保有、特定口座の優待株は保有、特定口座の優待なしだけを売却候補にしています（判定と並びは変えていません）。'
      + `優待の出どころ: ${esc(d.yutai_source || '不明')}</span>`);
  if (d.skipped_funds && d.skipped_funds.length)
    notes.push(`<span style="color:var(--text-muted)">※ 投資信託は証券コードが無いため並べていません（${d.skipped_funds.length} 本）</span>`);
  // 並びに使った予測（ADR-0076）。M-6 へ倒した回は理由を注意の色で出す（並びの根拠を黙って変えない）。
  const byS2 = d.sell_key_source === SELL_KEY_S2;
  if (d.sell_key_fallback)
    notes.push('<span class="text-amber">⚠ 売り専用の予測が使えないため、今回は M-6 の期待リターン（μ̂）の低い順に並べました'
      + `（理由: ${esc(d.sell_key_fallback)}）</span>`);
  else if (byS2)
    notes.push('<span style="color:var(--text-muted)">※ 並びのキー: 売り専用の予測（下振れの見込み＝下側 20% 点）。期待リターン μ̂ は参考表示です。</span>');
  // 今も買い候補の社には売却を付けない（ADR-0088）。外した数と、上位を読めなかったモデルを出す
  if (d.n_kept_buy)
    notes.push(`<span style="color:var(--text-muted)">※ 下から 1/5 に入った銘柄のうち ${Number(d.n_kept_buy)} 銘柄は、今の買い候補（M-6 か M-2 の上位 10 社）なので「売却」にしていません（「買い候補」の印）。</span>`);
  if (d.buy_sources_missing && d.buy_sources_missing.length)
    notes.push(`<span class="text-amber">⚠ ${esc(d.buy_sources_missing.join('・'))} の保存済みの予測が無いため、そのモデルの買い候補は考えに入れずに判定しました</span>`);
  // TOPIX 移行措置・新規採用の件数と母集団比率、台帳が無いときのバナー（#1013）
  const idxNote = indexEventsNote(d.index_events);
  if (idxNote) notes.push(idxNote);
  if (d.not_found && d.not_found.length)
    notes.push(`<span class="text-amber">⚠ DBに無い銘柄（未収録/ETF/外国株等）: ${esc(d.not_found.join('、'))}</span>`);
  if (d.invalid && d.invalid.length)
    notes.push(`<span class="text-amber">⚠ 解釈できなかった入力: ${esc(d.invalid.join(' / '))}</span>`);
  const nRanked = (d.n_sell || 0) + (d.n_hold || 0);
  if (nRanked > 0 && nRanked < 5)
    notes.push('<span style="color:var(--text-muted)">※ 予測がそろった保有が 5 銘柄未満のため「売却」は付いていません。並び順だけを参考にしてください。</span>');
  // 予測の as-of（M-6 の実行の代表値=中央値・#417）。S2 は同じ実行で作り、日付が違えばサーバーが M-6 へ倒す。
  // 1銘柄でも新しければ全体が新しく見える max 表示を避け、最古と「代表値より古い銘柄数」を併記する。
  if (d.mu_asof && d.mu_asof.snapshot_date) {
    const a = d.mu_asof;
    const nStale = a.n_stale ? `／代表より古い銘柄 ${Number(a.n_stale).toLocaleString()}社` : '';
    notes.push(`<span style="color:var(--text-muted)">※ 予測（M-6 の実行）の as-of: ${esc(a.snapshot_date)}（中央値）`
      + `／最古 ${esc(a.snapshot_date_min || '不明')}${nStale}</span>`);
  } else if (d.mu_asof) {
    // スコアはあるが日付の記録が無い。行ごと消すと「いつのデータか」を確かめられないまま
    // 使うことになるので、不明と明示する。
    notes.push('<span style="color:var(--text-muted)">※ 予測（M-6 の実行）の as-of: 不明（スコアはあるが日付の記録が無い）</span>');
  }
  document.getElementById('sell-notes').innerHTML = notes.join('<br>');

  const fmtPct = (v, goodIsPos) => {
    if (v == null) return '-';
    const cls = (v >= 0) === goodIsPos ? 'gap-positive' : 'gap-negative';
    return `<span class="${cls}">${v >= 0 ? '+' : ''}${Number(v).toFixed(1)}%</span>`;
  };
  const tbody = document.getElementById('sell-tbody');
  tbody.innerHTML = sellResults.map(r => {
    const [aColorTok, aLabel] = SELL_ACTION_STYLE[r.action] || ['--text-muted', r.action];
    const aColor = `var(${aColorTok})`;
    const tColor = `var(${SELL_TREND_STYLE[r.trend] || '--text-muted'})`;
    // 損益: 取得単価が無ければ '-'
    const pnl = r.pnl_pct == null ? '<span style="color:var(--text-muted)">-</span>'
      : `<span class="${r.pnl_pct >= 0 ? 'gap-positive' : 'gap-negative'}">${r.pnl_pct >= 0 ? '+' : ''}${Number(r.pnl_pct).toFixed(1)}%</span>`;
    const pColor = `var(${SELL_POLICY_STYLE[r.policy_kind] || '--text-muted'})`;
    const policy = r.policy_kind === 'sell'
      ? `<span class="tag" style="background:color-mix(in srgb, ${pColor} 13%, transparent);color:${pColor};font-weight:700;white-space:nowrap">${esc(r.policy_action)}</span>`
      : `<span style="color:${pColor};white-space:nowrap">${esc(r.policy_action || '-')}</span>`;
    return `<tr>
      <td style="font-weight:700;color:var(--text)">${Number(r.rank)}</td>
      <td><span class="tag" style="background:color-mix(in srgb, ${aColor} 13%, transparent);color:${aColor};font-weight:700;white-space:nowrap">${esc(aLabel)}</span>${_sellKeptTag(r)}</td>
      <td>${policy}</td>
      <td style="color:var(--text-secondary);font-size:11px;white-space:nowrap">${esc(_sellAccounts(r) || '-')}${r.yutai === 'あり' ? ' <span class="tag tag-amber" title="優待あり">優待</span>' : ''}</td>
      <td style="color:var(--status-info);font-weight:600">${esc(r.sec_code || '-')}</td>
      <td>${r.edinet_code ? `<a href="/company/${esc(r.edinet_code)}" class="co-link" target="_blank" rel="noopener" style="font-weight:600">${esc(r.company_name)}</a>` : esc(r.company_name)}${indexEventBadge(r.index_event)}</td>
      <td style="color:var(--text-secondary);font-size:11px">${esc(r.industry || '-')}</td>
      <td style="text-align:right${byS2 ? ';font-weight:700' : ''}">${r.q20 == null ? '-' : fmtPct(r.q20 * 100, true)}</td>
      <td style="text-align:right${byS2 ? '' : ';font-weight:700'}">${r.mu == null ? '-' : fmtPct(r.mu * 100, true)}</td>
      <td style="color:${tColor};font-weight:600">${esc(r.trend)}</td>
      <td style="text-align:right">${fmtPct(r.ret_13w, true)}</td>
      <td style="text-align:right">${r.drawdown_52w == null ? '-' : `<span class="gap-negative">${Number(r.drawdown_52w).toFixed(1)}%</span>`}</td>
      <td style="text-align:right">${pnl}</td>
    </tr>`;
  }).join('');
  document.getElementById('sell-result-card').style.display = 'block';
}

function exportSellRankingCSV() {
  if (!sellResults.length) return;
  const h = '順位,判定,方針後,口座,優待,証券コード,企業名,業種,下振れの見込み(下側20%点・S2),期待リターンμ̂(M-6),トレンド,13週リターン%,52週高値からの下落%,取得単価,現値,損益%,売却にしなかった理由\n';
  const b = sellResults.map(r => [
    r.rank, r.action, r.policy_action ?? '', _sellAccounts(r), r.yutai ?? '', r.sec_code, r.company_name, r.industry,
    r.q20 ?? '', r.mu ?? '', r.trend, r.ret_13w ?? '', r.drawdown_52w ?? '',
    r.avg_cost ?? '', r.last_close ?? '', r.pnl_pct ?? '',
    (r.kept_by || []).length ? `${r.kept_by.join('・')} の買い候補` : ''
  ].join(',')).join('\n');
  dl('﻿' + h + b, 'sell_ranking.csv');
}

// ── ネットキャッシュ分析（清原達郎） ────────────────────────────────────
let ncResults = [];

async function runNetCash() {
  const params = _collectParamValues('net_cash_analysis', _pluginMeta['net_cash_analysis']?.params_schema ?? {});
  const btn = document.getElementById('btn-net-cash');
  btn.disabled = true;
  btn.textContent = '実行中...';
  try {
    const d = await apiFetch('/api/plugins/net_cash_analysis/run', {
      method:'POST', body:JSON.stringify(params)
    });
    ncResults = d.results || [];

    document.getElementById('nc-stat-very-cheap').textContent = (d.n_very_cheap ?? 0) + '社';
    document.getElementById('nc-stat-cheap').textContent      = (d.n_cheap      ?? 0) + '社';
    document.getElementById('nc-stat-netnet').textContent     = (d.n_graham_netnet ?? 0) + '社';
    document.getElementById('nc-stat-inv-sec').textContent    = (d.n_inv_securities ?? 0) + '社 / ' + (d.count ?? 0) + '社';

    const exParts = [];
    if (d.n_excluded_sanity) exParts.push(`データ品質ガードで ${d.n_excluded_sanity} 社を除外（推計時価総額の崩れによる異常比率）`);
    if (d.n_excluded_trap)   exParts.push(`バリュートラップ除外で ${d.n_excluded_trap} 社を除外（営業CF/純利益マイナス）`);
    document.getElementById('nc-excluded-note').textContent = exParts.length ? '⚠ ' + exParts.join(' / ') : '';

    const indSummary = (d.industry_summary || []).slice(0, 8)
      .map(s => `${esc(s.industry)} (${s.n})`).join('  /  ');
    document.getElementById('nc-industry-summary').textContent =
      indSummary ? '業種分布（上位8業種）: ' + indSummary : '';

    document.getElementById('nc-summary-card').classList.remove('hidden');
    document.getElementById('nc-results-card').classList.remove('hidden');
    document.getElementById('nc-count').textContent = (d.count ?? 0) + '社 / 候補 ' + (d.n_total_candidates ?? 0) + '社';
    renderNetCash();
  } catch(e) {
    showNotif('ネットキャッシュ分析に失敗しました: ' + _errDetail(e));
  } finally {
    btn.disabled = false;
    btn.innerHTML = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 2v20M17 5H9.5a3.5 3.5 0 0 0 0 7h5a3.5 3.5 0 0 1 0 7H6"/></svg> ネットキャッシュ分析を実行';
  }
}

function renderNetCash() {
  const tbody = document.getElementById('nc-tbody');
  const fmt = v => (v === null || v === undefined) ? '-' : Number(v).toLocaleString();
  tbody.innerHTML = ncResults.map(r => {
    const ratioColor = r.nc_ratio >= 1.0 ? 'var(--status-warn-text)'
                     : r.nc_ratio >= 0.5 ? 'var(--val-up-text)'
                     : r.nc_ratio >= 0   ? 'var(--text-secondary)'
                                          : 'var(--val-down-text)';
    const ncColor = r.net_cash_oku >= 0 ? 'var(--val-up-text)' : 'var(--val-down-text)';
    const ncavRatioColor = (r.ncav_ratio === null || r.ncav_ratio === undefined) ? 'var(--text-muted)'
                         : r.ncav_ratio >= 1.5 ? 'var(--status-info-text)'
                         : r.ncav_ratio >= 1.0 ? 'var(--val-up-text)'
                         : r.ncav_ratio >= 0   ? 'var(--text-secondary)'
                                                : 'var(--val-down-text)';
    const ocfColor = (r.operating_cf_oku === null || r.operating_cf_oku === undefined) ? 'var(--text-muted)'
                   : r.operating_cf_oku >= 0 ? 'var(--text-secondary)' : 'var(--val-down-text)';
    const invNote = r.has_investment_sec ? '' : '<span style="color:var(--text-muted)" title="投資有価証券データ未取得（古いレコード）"> *</span>';
    const netnetBadge = r.is_graham_netnet ? `<span title="グレアムのネットネット（時価総額 < NCAV×2/3）" style="color:var(--status-info-text)"> ★</span>` : '';
    return `<tr>
      <td>${r.rank}</td>
      <td><code style="color:var(--status-info-text)">${esc(r.sec_code || '')}</code></td>
      <td>${r.edinet_code ? `<a href="/company/${esc(r.edinet_code)}" class="co-link" target="_blank" rel="noopener">${esc(r.company_name || '')}</a>` : esc(r.company_name || '')}</td>
      <td style="color:var(--text-secondary)">${esc(r.industry || '')}</td>
      <td>${r.year ?? '-'}</td>
      <td style="text-align:right;color:${ncColor};font-weight:600">${fmt(r.net_cash_oku)}</td>
      <td style="text-align:right;color:${ratioColor};font-weight:600">${Number(r.nc_ratio).toFixed(3)}</td>
      <td style="text-align:right;color:var(--text-body)">${fmt(r.ncav_oku)}</td>
      <td style="text-align:right;color:${ncavRatioColor};font-weight:600">${(r.ncav_ratio === null || r.ncav_ratio === undefined) ? '-' : Number(r.ncav_ratio).toFixed(3)}${netnetBadge}</td>
      <td style="text-align:right">${fmt(r.market_cap_oku)}</td>
      <td style="text-align:right;color:var(--text-secondary)">${fmt(r.current_assets_oku)}</td>
      <td style="text-align:right;color:var(--text-secondary)">${fmt(r.investment_sec_oku)}${invNote}</td>
      <td style="text-align:right;color:var(--text-secondary)">${fmt(r.total_liabilities_oku)}</td>
      <td style="text-align:right;color:${ocfColor}">${fmt(r.operating_cf_oku)}</td>
      <td style="text-align:right">${r.per ?? '-'}</td>
      <td style="text-align:right">${r.pbr ?? '-'}</td>
      <td style="text-align:right">${r.div_yield ?? '-'}</td>
      <td style="text-align:right">${r.roe ?? '-'}</td>
    </tr>`;
  }).join('');
}

function exportNetCashCSV() {
  if (!ncResults.length) return;
  const h = '順位,証券コード,企業名,業種,年度,ネットキャッシュ(億円),NC比率,NCAV(億円),NCAV比率,グレアムネットネット,時価総額(億),流動資産(億),投資有価証券(億),総負債(億),営業CF(億),純利益(億),PER,PBR,配当利回り%,ROE%\n';
  const b = ncResults.map(r => [
    r.rank, r.sec_code, r.company_name, r.industry, r.year,
    r.net_cash_oku, r.nc_ratio, r.ncav_oku ?? '', r.ncav_ratio ?? '', r.is_graham_netnet ? '★' : '',
    r.market_cap_oku, r.current_assets_oku,
    r.investment_sec_oku, r.total_liabilities_oku, r.operating_cf_oku ?? '', r.net_income_oku ?? '',
    r.per ?? '', r.pbr ?? '', r.div_yield ?? '', r.roe ?? ''
  ].join(',')).join('\n');
  dl('﻿' + h + b, 'net_cash_ranking.csv');
}

// ── バックテスト ─────────────────────────────────────────────────────
let btResults = [];
let btSortAsc = null;   // リターンの並べ替え: false=高い順・true=低い順・null=順位のまま

async function runBacktest() {
  const preset   = document.getElementById('bt-preset').value;
  const months   = document.getElementById('bt-months').value;
  const topn     = document.getElementById('bt-topn').value;
  const industry = document.getElementById('bt-industry').value.trim();
  const source   = document.getElementById('bt-source').value;
  const costBps  = document.getElementById('bt-cost-bps').value || '0';
  const btn = document.getElementById('btn-backtest');
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner"></span> 計算中...';
  try {
    let url = `/api/backtest?preset=${encodeURIComponent(preset)}&months_ago=${months}&top_n=${topn}&source=${encodeURIComponent(source)}&cost_bps=${encodeURIComponent(costBps)}`;
    if (industry) url += `&industry=${encodeURIComponent(industry)}`;
    const d = await apiFetch(url);
    btResults = d.results;
    btSortAsc = null;     // 前の結果で選んだ並びを、新しい結果に引き継がない
    // 順位付けに使った財務の境目（#1226）。基準日の時点で未公表の決算を読まないよう、サーバーが決算日で絞っている
    const finNote = d.financial_cutoff
      ? `　財務: 決算日が ${d.financial_cutoff} 以前の数字（基準日の ${Number(d.financial_lag_days)} 日前まで＝公表済みとみなせるもの）`
      : '';
    // 基準日の時点で株価が無かった（買えなかった）社は候補から外している（#1242）。黙って消さず数を出す
    const nUntradable = Number(d.n_untradable_at_start || 0);
    const untradNote = nUntradable ? `　除外: 基準日の時点で株価が無かった ${nUntradable}社` : '';
    document.getElementById('bt-period-label').textContent =
      `基準日: ${d.start_date}（${d.holding_months}ヶ月前）→ ${d.end_date}　対象候補: ${d.total_candidates}社${finNote}${untradNote}`;
    _renderBtSummary(d.summary);
    _renderBtBenchmark(d.summary);
    _renderBtHistogram(btResults);
    _renderBtTable();
    document.getElementById('bt-results-card').classList.remove('hidden');
    showNotif(`バックテスト完了（${d.results.length}社）`, 'success');
  } catch(e) {
    showNotif('バックテストに失敗しました: ' + _errDetail(e));
  } finally {
    btn.disabled = false;
    btn.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg> バックテストを実行';
  }
}

function _renderBtSummary(s) {
  const grid = document.getElementById('bt-summary-grid');
  const pctEl = document.getElementById('bt-percentile');
  if (!s) {
    grid.innerHTML = '<div class="text-sm" style="color:var(--text-muted);padding:12px">株価データが不足しているため、リターンを計算できませんでした。株価履歴を収集してから実行してください。</div>';
    if (pctEl) pctEl.innerHTML = '';
    return;
  }
  const fmtR = v => v == null ? '-' : `<span class="${v >= 0 ? 'gap-positive' : 'gap-negative'}">${v >= 0 ? '+' : ''}${v}%</span>`;
  const hasCost = s.cost_bps > 0;
  grid.innerHTML = `
    <div class="stat-card">
      <div class="stat-label">平均リターン</div>
      <div class="stat-value" style="font-size:18px">${fmtR(s.avg_return_pct)}</div>
      <div class="card-sub">σ = ${s.std_dev_pct != null ? s.std_dev_pct + '%' : '-'}${hasCost ? ` ／ コスト後 ${fmtR(s.avg_return_net_pct)}` : ''}</div>
    </div>
    <div class="stat-card">
      <div class="stat-label">中央値リターン</div>
      <div class="stat-value" style="font-size:18px">${fmtR(s.median_return_pct)}</div>
    </div>
    <div class="stat-card">
      <div class="stat-label">勝率（プラスリターン）</div>
      <div class="stat-value" style="font-size:18px;color:${s.win_rate_pct >= 50 ? 'var(--val-up)' : 'var(--val-down)'}">${s.win_rate_pct}%</div>
      <div class="card-sub">${s.n_with_data}社中${hasCost ? ` ／ コスト後 ${s.win_rate_net_pct}%` : ''}</div>
    </div>
    <div class="stat-card">
      <div class="stat-label">超過収益（対ベンチマーク）</div>
      <div class="stat-value" style="font-size:18px">${fmtR(s.excess_return_pct)}</div>
      <div class="card-sub">${hasCost ? `コスト後（往復${s.cost_bps}bp） ${fmtR(s.excess_return_net_pct)}` : '※手数料等未控除'}</div>
    </div>`;

  if (!pctEl) return;
  const p5 = s.p5_pct ?? -20, p95 = s.p95_pct ?? 20;
  const span = (p95 - p5) || 1;
  const toX = v => Math.max(1, Math.min(99, ((v - p5) / span) * 98 + 1));
  const p25x = toX(s.p25_pct ?? 0), p75x = toX(s.p75_pct ?? 0);
  const medx = toX(s.median_return_pct ?? 0), avgx = toX(s.avg_return_pct ?? 0);
  pctEl.innerHTML = `
    <div style="font-size:11px;color:var(--text-muted);margin-bottom:8px">
      パーセンタイル &nbsp;
      <span style="color:var(--text-secondary)">p5 = ${fmtR(s.p5_pct)}</span> &nbsp;
      <span style="color:var(--accent-soft-text)">p25 = ${fmtR(s.p25_pct)}</span> &nbsp;
      <span style="color:var(--accent-text);font-weight:600">中央値 = ${fmtR(s.median_return_pct)}</span> &nbsp;
      <span style="color:var(--accent-soft-text)">p75 = ${fmtR(s.p75_pct)}</span> &nbsp;
      <span style="color:var(--text-secondary)">p95 = ${fmtR(s.p95_pct)}</span>
    </div>
    <div style="position:relative;height:28px">
      <div style="position:absolute;left:1%;right:1%;top:50%;height:1px;background:var(--border-muted)"></div>
      <div style="position:absolute;left:${p25x}%;width:${p75x - p25x}%;top:5px;height:18px;background:var(--accent-soft-bg);border:1px solid var(--accent-hover);border-radius:3px"></div>
      <div style="position:absolute;left:${medx}%;top:3px;width:2px;height:22px;background:var(--accent-text);transform:translateX(-50%)"></div>
      <div style="position:absolute;left:${avgx}%;top:50%;transform:translate(-50%,-50%);width:8px;height:8px;border-radius:50%;background:var(--status-warn)"></div>
      <div style="position:absolute;left:1%;top:6px;width:2px;height:16px;background:var(--text-muted)"></div>
      <div style="position:absolute;right:1%;top:6px;width:2px;height:16px;background:var(--text-muted)"></div>
    </div>
    <div style="font-size:11px;color:var(--text-muted);margin-top:4px">
      <span style="color:var(--text-muted)">| p5〜p95の全範囲</span> &nbsp;
      <span style="color:var(--accent-hover)">■ IQR（p25〜p75）</span> &nbsp;
      <span style="color:var(--accent-text)">| 中央値</span> &nbsp;
      <span style="color:var(--status-warn)">● 平均</span>
    </div>`;
}

function _renderBtBenchmark(s) {
  const box = document.getElementById('bt-benchmark-box');
  if (!s || s.benchmark_avg_pct == null) {
    box.innerHTML = 'ベンチマーク: 株価データなし — 株価履歴を収集後に再実行してください';
    return;
  }
  const b = s.benchmark_avg_pct;
  const e = s.excess_return_pct;
  const costNote = s.cost_bps > 0
    ? `&nbsp;|&nbsp; コスト後超過収益（往復${s.cost_bps}bp控除）: <strong style="color:${(s.excess_return_net_pct ?? 0) >= 0 ? 'var(--val-up)' : 'var(--val-down)'}">${(s.excess_return_net_pct ?? 0) >= 0 ? '+' : ''}${s.excess_return_net_pct ?? '-'}%</strong>`
    : '';
  box.innerHTML = `ベンチマーク平均リターン（スコアリング対象 ${s.n_benchmark}社）:
    <strong style="color:${b >= 0 ? 'var(--val-up)' : 'var(--val-down)'}">${b >= 0 ? '+' : ''}${b}%</strong>
    &nbsp;|&nbsp; 超過収益:
    <strong style="color:${(e ?? 0) >= 0 ? 'var(--val-up)' : 'var(--val-down)'}">${(e ?? 0) >= 0 ? '+' : ''}${e ?? '-'}%</strong>
    ${costNote}
    <span style="color:var(--text-muted);font-size:11px;margin-left:8px">（ベンチマーク = 同期間のスコアリング対象全社の平均。上記はいずれも売買コスト控除前）</span>
    <br>${_btIndexLine(s)}`;
}

// TOPIX に対する超過（#1234）。運用の成否を比べる相手は TOPIX（docs/VISION.md）。値が無ければ「-」と理由を出す
function _btIndexLine(s) {
  const pct = v => v == null ? '-'
    : `<strong style="color:${v >= 0 ? 'var(--val-up)' : 'var(--val-down)'}">${v >= 0 ? '+' : ''}${v}%</strong>`;
  if (s.index_return_pct == null) {
    return 'TOPIX: - <span style="color:var(--text-muted);font-size:11px">（同じ期間の TOPIX の値がそろっていないため出していません。マクロ収集で TOPIX を集めると出ます）</span>';
  }
  const net = s.cost_bps > 0 ? `&nbsp;|&nbsp; コスト後の対 TOPIX: ${pct(s.excess_vs_index_net_pct)}` : '';
  return `TOPIX（${esc(s.index_start_date)}〜${esc(s.index_end_date)}）: ${pct(s.index_return_pct)}`
    + `&nbsp;|&nbsp; 対 TOPIX: ${pct(s.excess_vs_index_pct)}${net}`
    + '<span style="color:var(--text-muted);font-size:11px;margin-left:8px">（TOPIX は連動 ETF の値動きで配当を含みません。保有側の株価も配当を含みません）</span>';
}

// 表と見出しの矢印を一緒に変える（別々に変えると、矢印と並びが食い違う）
function _renderBtTable() {
  const btn = document.getElementById('bt-sort');
  btn.querySelector('span').textContent = btSortAsc === null ? '↕' : btSortAsc ? '▲' : '▼';
  if (btSortAsc === null) btn.parentElement.removeAttribute('aria-sort');
  else btn.parentElement.setAttribute('aria-sort', btSortAsc ? 'ascending' : 'descending');
  document.getElementById('bt-tbody').innerHTML = sortBtRows(btResults, btSortAsc).map(r => {
    const ret = r.return_pct;
    const cls = ret == null ? '' : ret >= 0 ? 'gap-positive' : 'gap-negative';
    const txt = ret == null ? '-' : `${ret >= 0 ? '+' : ''}${ret}%`;
    return `<tr>
      <td>${r.rank}</td>
      <td><span class="tag tag-blue">${esc(r.sec_code||r.edinet_code)}</span></td>
      <td>${r.edinet_code ? `<a href="/company/${esc(r.edinet_code)}" class="co-link" target="_blank" rel="noopener" style="font-weight:500">${esc(r.company_name)}</a>` : esc(r.company_name)}</td>
      <td><span class="tag tag-amber" style="font-size:11px">${esc(r.industry||'-')}</span></td>
      <td style="font-family:monospace;color:var(--accent-text)">${r.score}</td>
      <td style="text-align:right;font-family:monospace">${r.start_price != null ? '&yen;' + Math.round(r.start_price).toLocaleString() : '-'}</td>
      <td style="text-align:right;font-family:monospace">${r.end_price != null ? '&yen;' + Math.round(r.end_price).toLocaleString() : '-'}</td>
      <td class="${cls}" style="text-align:right;font-family:monospace;font-weight:600">${txt}</td>
      <td style="color:var(--text-muted);font-size:11px">${r.start_date||'-'}</td>
    </tr>`;
  }).join('');
}

// 並べ替えた写しを返す（順位の並びは壊さない）。値の無い社はどちらの向きでも末尾——低い順の先頭に来ると、
// 最も下がった社に見える
function sortBtRows(rows, asc) {
  if (asc === null) return rows;
  const sign = asc ? 1 : -1;
  return [...rows].sort((a, b) => {
    const va = a.return_pct, vb = b.return_pct;
    return va == null || vb == null ? (va == null) - (vb == null) : sign * (va - vb);
  });
}

// 押すたびに 高い順 → 低い順 → 元の順位（収集画面のスクリーニングと同じ動き）
function btSort() {
  btSortAsc = btSortAsc === null ? false : btSortAsc ? null : true;
  _renderBtTable();
}

function exportBtCSV() {
  if (!btResults.length) return;
  const h = '順位,証券コード,企業名,業種,スコア,財務年度,始値,終値,リターン%,始値日,終値日\n';
  const b = btResults.map(r => [
    r.rank, r.sec_code, r.company_name, r.industry, r.score, r.year,
    r.start_price ?? '', r.end_price ?? '', r.return_pct ?? '', r.start_date ?? '', r.end_date ?? ''
  ].join(',')).join('\n');
  dl('﻿' + h + b, 'backtest.csv');
}

// リターン分布ヒストグラム。描く前に枠の幅を測り、viewBox を実寸（座標 1 = 1px）にそろえる（#1395）。
// viewBox を固定して width:100% で伸縮させると、文字も図の幅に比例して縮む（図の幅 340px で
// font-size 11 が 7.2px になった）。幅が変わったら ResizeObserver で描き直す。SVG の高さは固定なので
// 描き直しで枠の大きさは変わらず、通知は連鎖しない（冒頭の注意書きの無限再描画は起きない）。
const BT_HIST_H = 130;
const BT_HIST_MIN_W = 200;
// 1 区間がこれより狭いと、境目の目盛り（11px で 1 個 約 26px）を -20%・0%・20% の 3 個に間引く。
const BT_HIST_ALL_TICKS_MIN_BIN = 34;
const BT_HIST_SPARSE_TICKS = new Set([-20, 0, 20]);
let _btHist = null;           // { bins, maxN, width }: 最後に数えた区間と、描いた幅
let _btHistObserver = null;

function _renderBtHistogram(rows) {
  const el = document.getElementById('bt-histogram');
  if (!el) return;
  const vals = rows.map(r => r.return_pct).filter(v => v != null);
  if (!vals.length) { _btHist = null; el.innerHTML = ''; return; }

  const BINS = [
    { lo: -Infinity, hi: -20, label: '-20% 未満' },
    { lo: -20, hi: -10, label: '-20〜-10%' },
    { lo: -10, hi: -5,  label: '-10〜-5%' },
    { lo: -5,  hi: 0,   label: '-5〜0%' },
    { lo:  0,  hi: 5,   label: '0〜5%' },
    { lo:  5,  hi: 10,  label: '5〜10%' },
    { lo: 10,  hi: 20,  label: '10〜20%' },
    { lo: 20,  hi: Infinity, label: '20% 以上' },
  ];
  BINS.forEach(b => { b.n = vals.filter(v => v >= b.lo && v < b.hi).length; });
  _btHist = { bins: BINS, maxN: Math.max(...BINS.map(b => b.n), 1), width: 0 };
  if (!_btHistObserver && 'ResizeObserver' in window) {
    _btHistObserver = new ResizeObserver(() => _paintBtHistogram());
    _btHistObserver.observe(el);
  }
  _paintBtHistogram();
}

function _paintBtHistogram() {
  const el = document.getElementById('bt-histogram');
  if (!el || !_btHist) return;
  const cs = getComputedStyle(el);
  const inner = el.clientWidth - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight);
  if (!(inner > 0)) return;  // 隠れたタブでは幅 0。見えたときの通知で描く
  const W = Math.max(Math.floor(inner), BT_HIST_MIN_W);
  if (W === _btHist.width) return;  // 高さだけの変化など、幅が同じ通知では描き直さない
  _btHist.width = W;

  const { bins: BINS, maxN } = _btHist;
  const H = BT_HIST_H, PL = 28, PB = 20, PT = 14, PR = 8;
  const cW = W - PL - PR, cH = H - PB - PT;
  const bW = cW / BINS.length;
  const allTicks = bW >= BT_HIST_ALL_TICKS_MIN_BIN;

  const bars = BINS.map((b, i) => {
    const bH = Math.max(Math.round((b.n / maxN) * cH), b.n > 0 ? 2 : 0);
    const x = PL + i * bW + 2, y = PT + (cH - bH);
    const col = b.lo >= 0 ? 'var(--val-up)' : b.hi <= 0 ? 'var(--val-down)' : 'var(--val-neutral)';
    return [
      `<rect x="${x}" y="${y}" width="${bW - 4}" height="${bH}" style="fill:${col}" opacity="0.85" rx="2"><title>${b.label}: ${b.n} 銘柄</title></rect>`,
      b.n > 0 ? `<text x="${x+(bW-4)/2}" y="${y-4}" text-anchor="middle" style="fill:var(--text)" font-size="11">${b.n}</text>` : '',
    ].join('');
  }).join('');

  // 横軸は区間の境目に目盛りを置く（区間ラベルは 11px で 1 個 約 53px あり、狭い幅で重なる）。
  const ticks = BINS.slice(1).map((b, i) => {
    if (!allTicks && !BT_HIST_SPARSE_TICKS.has(b.lo)) return '';
    const x = PL + (i + 1) * bW;
    return `<line x1="${x}" y1="${PT+cH}" x2="${x}" y2="${PT+cH+4}" style="stroke:var(--border-muted)" stroke-width="1"/>
            <text x="${x}" y="${PT+cH+15}" text-anchor="middle" style="fill:var(--text-muted)" font-size="11">${b.lo}%</text>`;
  }).join('');

  const yLines = [...new Set([0, Math.ceil(maxN/2), maxN])].map(v => {
    const y = PT + cH - Math.round((v/maxN)*cH);
    return `<line x1="${PL}" y1="${y}" x2="${PL+cW}" y2="${y}" style="stroke:var(--border-subtle)" stroke-width="1"/>
            <text x="${PL-4}" y="${y+3}" text-anchor="end" style="fill:var(--text-muted)" font-size="11">${v}</text>`;
  }).join('');

  el.innerHTML = `
    <div style="font-size:11px;color:var(--text-muted);margin-bottom:6px">リターン分布ヒストグラム（銘柄数・左端の棒は -20% 未満、右端は 20% 以上）</div>
    <svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" style="display:block;overflow:visible">
      <rect x="${PL}" y="${PT}" width="${cW}" height="${cH}" style="fill:var(--bg-sunken)" rx="2"/>
      ${yLines}
      ${bars}
      ${ticks}
      <line x1="${PL}" y1="${PT}" x2="${PL}" y2="${PT+cH}" style="stroke:var(--border-muted)" stroke-width="1"/>
      <line x1="${PL}" y1="${PT+cH}" x2="${PL+cW}" y2="${PT+cH}" style="stroke:var(--border-muted)" stroke-width="1"/>
    </svg>`;
}

async function runBtMulti() {
  const preset   = document.getElementById('bt-preset').value;
  const topn     = document.getElementById('bt-topn').value;
  const industry = document.getElementById('bt-industry').value.trim();
  const source   = document.getElementById('bt-source').value;
  const costBps  = document.getElementById('bt-cost-bps').value || '0';
  const btn = document.getElementById('btn-bt-multi');
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner"></span> 集計中（5期間）...';
  try {
    let url = `/api/backtest/multi?preset=${encodeURIComponent(preset)}&top_n=${topn}&source=${encodeURIComponent(source)}&cost_bps=${encodeURIComponent(costBps)}`;
    if (industry) url += `&industry=${encodeURIComponent(industry)}`;
    const d = await apiFetch(url);
    _renderBtMulti(d);
    document.getElementById('bt-multi-card').classList.remove('hidden');
  } catch(e) {
    showNotif('マルチピリオド比較に失敗しました: ' + _errDetail(e));
  } finally {
    btn.disabled = false;
    btn.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="7" height="7"/><rect x="14" y="3" width="7" height="7"/><rect x="3" y="14" width="7" height="7"/><rect x="14" y="14" width="7" height="7"/></svg> マルチピリオド比較（3〜24ヶ月）';
  }
}

function _renderBtMulti(data) {
  const fmtR = v => v == null ? '<span style="color:var(--text-muted)">-</span>' :
    `<span class="${v >= 0 ? 'gap-positive' : 'gap-negative'}">${v >= 0 ? '+' : ''}${v}%</span>`;
  document.getElementById('bt-multi-tbody').innerHTML = data.periods.map(p => {
    const s = p.summary;
    const wr = s?.win_rate_pct;
    return `<tr>
      <td style="font-weight:600;color:var(--text-secondary)">${p.holding_months}ヶ月</td>
      <td style="color:var(--text-muted);font-size:11px">${p.start_date || '-'}</td>
      <td style="text-align:right">${s ? fmtR(s.avg_return_pct) : '-'}</td>
      <td style="text-align:right">${s ? fmtR(s.median_return_pct) : '-'}</td>
      <td style="text-align:right;font-family:monospace;color:var(--text-secondary)">${s?.std_dev_pct != null ? '±'+s.std_dev_pct+'%' : '-'}</td>
      <td style="text-align:right;color:${(wr??0)>=50?'var(--val-up)':'var(--val-down)'}">${wr != null ? wr+'%' : '-'}</td>
      <td style="text-align:right">${s ? fmtR(s.excess_return_pct) : '-'}</td>
      <td style="text-align:right;font-family:monospace;font-size:11px;color:var(--text-muted)">${s ? fmtR(s.p5_pct)+'&nbsp;/&nbsp;'+fmtR(s.p95_pct) : '-'}</td>
      <td style="text-align:right;color:var(--text-muted)">${s?.n_with_data ?? 0}社</td>
    </tr>`;
  }).join('');
}

// ── 仮想運用（#1424・ADR-0085）────────────────────────────────────────────────
// 計算はすべてサーバー（virtual_portfolio.py）。画面は返ってきた値を並べるだけで、規則の数字も書き写さない。
let _vpLoaded = false;

function loadVirtualPortfolioOnce() {
  if (_vpLoaded) return;
  _vpLoaded = true;
  loadVirtualPortfolio();
}

async function loadVirtualPortfolio() {
  try {
    renderVirtualPortfolio(await apiFetch('/api/portfolio/virtual'));
  } catch (e) {
    _vpLoaded = false;   // 次にタブを開いたときに読み直す
    document.getElementById('vp-empty').textContent = '仮想運用の成績を読めませんでした: ' + _errDetail(e);
  }
}

const _vpMonth = ym => `${ym.slice(0, 4)}年${Number(ym.slice(5))}月`;

function _vpJudgeText(judge, years, rule) {
  const stop = Math.round(rule.stop_drawdown * 100);
  const out = [];
  if (judge.stop) out.push(`<span class="text-amber">⚠ 高値から ${stop}% を超えて下落しました。決めてある線なので、新規の買いを止めて見直してください。</span>`);
  if (judge.review) out.push(`<span class="text-amber">⚠ 12 か月の成績が ${Number(rule.review_years)} 回続けて TOPIX を下回りました。運用の方法を見直す条件に当たります。</span>`);
  if (judge.beating == null) {
    const now = years[years.length - 1];
    out.push(`始めてから 12 か月たっていないので、成功かどうかはまだ判定しません${now ? `（今のところ TOPIX との差は ${_pfPct(now.excess)}）` : ''}。`);
  } else {
    const last = years.filter(y => y.complete).pop();
    out.push(`直近の 12 か月（${esc(last.from)} 〜 ${esc(last.to)}）は TOPIX を<b>${judge.beating ? '上回りました' : '下回りました'}</b>（差 ${_pfPct(last.excess)}）。`);
  }
  return out.join('<br>');
}

function renderVirtualPortfolio(d) {
  const empty = document.getElementById('vp-empty');
  if (!d.available) { empty.textContent = d.reason; return; }
  const r = d.rule;
  const first = _vpMonth(d.start_month);
  document.getElementById('vp-rule').textContent =
    `規則: M-6 と M-2 の予測の上位 ${r.top_k} 社ずつを等しい金額で買い、${r.rebalance_months} か月ごとに各 ${r.sell_k} 社を入れ替えます。`
    + `売買のコストは片道 ${(r.cost_bps / 100).toFixed(1)}%。始める月の運の影響を減らすため、1 か月ずつずらした ${r.n_paths} 本の平均を出します。`;
  document.getElementById('vp-notes').innerHTML =
    (d.problems || []).map(p => `<span class="text-amber">⚠ ${esc(p)}</span>`).join('<br>');

  const by = Object.fromEntries(d.groups.map(g => [g.key, g]));
  const total = by.combined;
  const bought = total.paths.some(p => p.n_holdings);
  empty.classList.toggle('hidden', d.started);
  empty.textContent = d.started ? '' : bought
    ? `${first}の予測を写しました。写した後の最初の週末の終値で買ったことにするので、成績はその翌週から出ます。`
    : `まだ始まっていません。${first}の初めに写す予測から始めます。それより前の写しは、株式分割の扱いの誤りで歪んでいるため使いません。`;
  document.getElementById('vp-body').classList.toggle('hidden', !d.started);
  document.getElementById('vp-detail-card').classList.toggle('hidden', !bought);

  const td = html => `<td style="text-align:right">${html}</td>`;
  const dd = x => (x == null ? '-' : `${(x * 100).toFixed(1)}%`);
  const muted = 'color:var(--text-muted)';
  if (d.started) {
    const s = total.summary;
    document.getElementById('vp-judge').innerHTML =
      `測った期間: ${esc(s.start)} 〜 ${esc(s.asof)}（${Number(s.n_weeks)} 週）<br>` + _vpJudgeText(total.judge, total.years, r);
    document.getElementById('vp-groups').innerHTML = d.groups.map(g => `<tr>
        <td style="font-weight:${g.key === 'combined' ? 600 : 400}">${esc(g.label)}</td>
        ${td(_pfPct(g.summary.total_return))}${td(_pfPct(g.summary.bench_return))}${td(_pfPct(g.summary.excess))}
        ${td(dd(g.summary.max_drawdown))}${td(dd(g.summary.bench_max_drawdown))}
      </tr>`).join('');
  }
  document.getElementById('vp-paths').innerHTML = total.paths.map((p, i) => `<tr>
      <td>${esc(_vpMonth(p.first_month))}</td>${td(Number(p.n_rebalances))}
      ${d.groups.map(g => td(_pfPct(g.paths[i].excess))).join('')}
    </tr>`).join('');
  document.getElementById('vp-months').innerHTML = total.months.slice().reverse().map(m => `<tr>
      <td>${esc(m.month)}</td>${td(_pfPct(m.ret))}${td(_pfPct(m.bench_ret))}${td(_pfPct(m.excess))}
    </tr>`).join('') || `<tr><td colspan="4" style="${muted}">まだ 1 週も測れていません</td></tr>`;
  document.getElementById('vp-holdings').innerHTML = total.paths.filter(p => p.n_holdings).map(p => `
      <div style="margin-bottom:12px">
        <div class="text-sm" style="margin-bottom:6px"><b>${esc(_vpMonth(p.first_month))}に始めた分</b>（${Number(p.n_holdings)} 社・${esc(p.last_decided)} の予測で決定${p.pending ? '・次の週末に売買' : ''}）</div>
        <div style="overflow-x:auto"><table>
          <thead><tr><th>証券コード</th><th>企業名</th><th>選んだモデル</th></tr></thead>
          <tbody>${p.holdings.map(h => `<tr>
            <td>${esc(h.sec_code || '-')}</td>
            <td><a href="/company/${esc(h.edinet_code)}" class="co-link" target="_blank" rel="noopener">${esc(h.name || h.edinet_code)}</a></td>
            <td>${esc(h.legs.join('・'))}</td></tr>`).join('')}</tbody>
        </table></div>
      </div>`).join('');
}

// ── モデル比較（OOF・model_comparison.COMPARISON_MODELS の横並び）─────────────
// 各モデルの oof_backtest（無リーク walk-forward）を1列カードで並べる。指標・分位バーの
// 視覚言語は _mrrOofHTML（M-1/M-2/M-3 の各パネル）と揃える。
async function runModelComparison() {
  if (!(await _confirmHeavyRun('model_comparison'))) return;
  const btn = document.getElementById('btn-model-comparison');
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner"></span> 全モデル実行中（計算が重いため時間がかかります）...';
  // 進捗 SSE（#593）。内部で heavy を順に回すので実行が最も長く、進捗が最も要るのがここ。
  // タブ id は静的タブ名 'model_comparison' で、SSE の名前も同じ（特例エントリは
  // routers/analysis.py::SPECIAL_ANALYSES 側が heavy として持つ）。
  const stopProgress = _startPluginProgress('model_comparison', 'model_comparison');
  try {
    const d = await apiFetch('/api/backtest/model-comparison', {method:'POST', body:'{}'});
    _renderModelComparison(d);
    document.getElementById('mc-results-card').classList.remove('hidden');
  } catch(e) {
    _notifyRunFailure('モデル比較に失敗: ', e);
  } finally {
    if (stopProgress) stopProgress();
    btn.disabled = false;
    btn.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/></svg> 全モデルを実行して比較';
  }
}

// 未実行理由コード → 表示メッセージ。
const MC_REASON_LABEL = {
  heavy_render:   'このモデルは計算が重いため Render では実行されません（ローカルで実行してください）',
  dependency:     '依存モデルが未実行です',
  value_error:    'データ不足のため実行できませんでした',
  not_registered: 'モデルが登録されていません',
  error:          '実行エラー',
  no_production_config: '本番の設定（探索の結果）がまだ保存されていません',
};

// 本番の設定の行（#1115・ADR-0070 決定 6）。探索の 1 位を採点と同じ期で測った値なので実力より良く出る
// （選択の楽観）。サーバーは ▲▼ の組に入れない（model_comparison.is_production）ので、画面も印で分ける。
function _mcProductionHTML(m) {
  if (m.variant !== 'production' || !m.available) return '';
  const when = m.tuned_at ? new Date(m.tuned_at).toLocaleDateString('ja-JP') : '-';
  const panel = m.panel_changed === true
    ? `<div style="font-size:11px;color:var(--status-warn-text)">探索した日（${esc(when)}）からパネルが変わっている（いまのデータで測り直した値）</div>`
    : m.panel_changed == null
      ? '<div style="font-size:11px;color:var(--text-muted)">探索した日のパネルと同じかは確かめられない</div>'
      : '';
  const stale = (m.stale_params || []).length
    ? `<div style="font-size:11px;color:var(--text-muted)">探索空間から外れて既定へ戻した設定: ${esc(m.stale_params.join(', '))}</div>`
    : '';
  return `<div style="margin-bottom:8px;padding:6px 8px;border:1px dashed var(--status-warn-text);border-radius:6px" title="本番は探索で選んだ設定で動いている。その設定は採点と同じ期で選ばれているので、成績は実力より良く出る（選択の楽観）。昇格・退役・▲▼の判定はスキーマ既定の行で行う。">
    <div style="font-size:11px;font-weight:700;color:var(--status-warn-text)">本番の設定（${esc(when)} の探索）・選択の楽観を含む</div>
    <div style="font-size:11px;color:var(--text-muted)">採点と同じ期で選んだ設定なので実力より良く出る。判定（▲▼）には入れない</div>
    ${panel}${stale}
  </div>`;
}

function _mcModelCard(m) {
  const head = `<div style="font-size:13px;font-weight:700;color:var(--accent-text)">${esc(m.short)}</div>
    <div style="font-size:11px;color:var(--text-muted);margin-bottom:8px">${esc(m.label || m.name)}</div>
    ${_mcProductionHTML(m)}`;
  if (!m.available) {
    const msg = MC_REASON_LABEL[m.reason] || '実行できませんでした';
    const detail = m.error ? `<div style="font-size:11px;color:var(--text-muted);margin-top:6px">${esc(m.error)}</div>` : '';
    return `<div style="padding:12px 14px;background:var(--bg-sunken);border-radius:8px;border:1px solid var(--border-muted)">
      ${head}
      <div style="font-size:11px;color:var(--status-warn-text)">${esc(msg)}</div>${detail}
    </div>`;
  }
  const oof = m.oof_backtest || {};
  const qr  = oof.quantile_returns || [];
  const ic  = oof.rank_ic || {};
  const inIc = oof.rank_ic_industry_neutral || {};   // 業種中立rank-IC（#368）
  const mono = oof.monotonicity || {};
  const hasOof = qr.length > 0;
  const be = oof.breakeven_cost_bps;                  // ブレークイーブンbps（#368）
  const to = oof.effective_turnover;                  // 実効ターンオーバー（#368）
  const ss = oof.short_side_spread;                   // 売り側spread（#402）
  const ssHit = oof.short_side_hit_rate;              // 売り側 勝率（#402）
  // 単調性（Issue #369）: 分位平均が μ̂ 昇順で単調増か。中間分位が U 字/ノイズだと
  // spread が開いても spearman_mean/隣接正順率が下がる（過学習・不安定シグナルの検知）。
  const monoSp = mono.spearman_mean;
  const monoRate = mono.adjacent_increasing_rate;
  const monoP = mono.p_value;
  const monoSig = monoP != null && monoP < 0.05;
  const metrics = `
    <div style="display:grid;grid-template-columns:1fr;gap:6px;margin-bottom:10px">
      <div style="padding:6px 8px;background:var(--bg-panel,var(--bg-sunken));border-radius:6px" title="生rank-IC＝業種ベット（例:素材>ハイテクをWTIで一括に並べる）を含む。業種中立rank-ICは各期・業種内で順位デミーンしてからSpearman＝業種内の真の銘柄選択力。">
        <div style="font-size:11px;color:var(--text-muted)">rank-IC（生 ／ 業種中立）</div>
        <div style="font-size:15px;font-weight:700;color:${(ic.mean||0)>0?'var(--val-up-text)':'var(--val-down-text)'}">${ic.mean!=null?ic.mean.toFixed(3):'-'}<span style="font-size:11px;color:var(--text-muted)"> ±${ic.std!=null?ic.std.toFixed(3):'-'}</span> <span style="font-size:12px;color:${(inIc.mean||0)>0?'var(--val-up-text)':'var(--val-down-text)'}">／ ${inIc.mean!=null?inIc.mean.toFixed(3):'-'}</span></div>
        <div style="font-size:11px;color:var(--text-muted)">${ic.n||0} fold${inIc.mean!=null?` ／ 中立 ${inIc.n||0}期`:''}</div>
      </div>
      <div style="padding:6px 8px;background:var(--bg-panel,var(--bg-sunken));border-radius:6px">
        <div style="font-size:11px;color:var(--text-muted)">ロングショート spread（top−bottom）</div>
        <div style="font-size:15px;font-weight:700;color:${(oof.long_short_spread||0)>0?'var(--val-up-text)':'var(--val-down-text)'}">${oof.long_short_spread!=null?(oof.long_short_spread*100).toFixed(2)+'%':'-'}</div>
      </div>
      <div style="padding:6px 8px;background:var(--bg-panel,var(--bg-sunken));border-radius:6px" title="売り側spread＝期内全体平均−最低μ̂分位平均。売り候補ランキング(sell_ranking)は予測の下位を売るため、top側の強さに引っ張られるロングショートspreadでは売り判定の質を測れない。大きいほど売り候補が市場平均を下回った＝売りシグナルとして有効。勝率はそれが成立した期の割合。">
        <div style="font-size:11px;color:var(--text-muted)">売り側 spread（全体平均−最低分位）</div>
        <div style="font-size:15px;font-weight:700;color:${(ss||0)>0?'var(--val-up-text)':'var(--val-down-text)'}">${ss!=null?(ss*100).toFixed(2)+'%':'-'}<span style="font-size:11px;color:var(--text-muted)"> ／ 勝率 ${ssHit!=null?(ssHit*100).toFixed(0)+'%':'-'}</span></div>
      </div>
      <div style="padding:6px 8px;background:var(--bg-panel,var(--bg-sunken));border-radius:6px" title="実効ターンオーバー＝隣接期の上位/下位分位メンバー(銘柄)の入替割合(0=据置,1=総入替)。ブレークイーブンbps＝片道コスト何bpでロングショートspreadが消えるか(gross·50/turnover)。頻度依存が比で相殺され、低回転な安定モデルほど高い＝コスト耐性が強い(Grinold & Kahn)。">
        <div style="font-size:11px;color:var(--text-muted)">ブレークイーブンbps ／ 実効ターンオーバー</div>
        <div style="font-size:15px;font-weight:700;color:${be!=null?'var(--val-up-text)':'var(--text-muted)'}">${be!=null?be.toFixed(0)+'bp':'-'}<span style="font-size:11px;color:var(--text-muted)"> ／ 回転 ${to!=null?(to*100).toFixed(0)+'%':'-'}</span></div>
      </div>
      <div style="padding:6px 8px;background:var(--bg-panel,var(--bg-sunken));border-radius:6px">
        <div style="font-size:11px;color:var(--text-muted)">hit-rate（top&gt;bottom の期）</div>
        <div style="font-size:15px;font-weight:700;color:var(--accent-text)">${oof.hit_rate!=null?(oof.hit_rate*100).toFixed(0)+'%':'-'}<span style="font-size:11px;color:var(--text-muted)"> / ${oof.n_periods_quantile||0}期</span></div>
      </div>
      <div style="padding:6px 8px;background:var(--bg-panel,var(--bg-sunken));border-radius:6px" title="分位idxと分位平均リターンの期毎Spearman。+1=完全単調増。p値は「単調増が偶然でない」片側ブートストラップ検定（<0.05で有意）。">
        <div style="font-size:11px;color:var(--text-muted)">分位単調性（Spearman・隣接正順率）</div>
        <div style="font-size:15px;font-weight:700;color:${(monoSp||0)>0?'var(--val-up-text)':'var(--val-down-text)'}">${monoSp!=null?monoSp.toFixed(2):'-'}<span style="font-size:11px;color:var(--text-muted)"> ／ 隣接 ${monoRate!=null?(monoRate*100).toFixed(0)+'%':'-'}</span></div>
        <div style="font-size:11px;color:${monoSig?'var(--val-up-text)':'var(--text-muted)'}">p=${monoP!=null?monoP.toFixed(3):'-'}${monoSig?' ✓有意':''}</div>
      </div>
      <div style="padding:6px 8px;background:var(--bg-panel,var(--bg-sunken));border-radius:6px" title="コンフォーマル予測区間の被覆率。過去の期の残差で決めた幅に、その期の実際の値が収まった割合。名目τ(既定90%)に近いほど、幅の見積もりが正しい。52週先を予測するモデル（M-3以外）では、幅を決めるのに使う直前3回分は、その時点ではまだ答えが出ていない。">
        <div style="font-size:11px;color:var(--text-muted)">区間被覆率（実測 ／ 名目τ）</div>
        <div style="font-size:15px;font-weight:700;color:${(() => { const c=oof.interval_coverage, t=oof.interval_tau; if(c==null||t==null) return 'var(--text-muted)'; return Math.abs(c-t)<=0.05?'var(--val-up-text)':'var(--val-down-text)'; })()}">${oof.interval_coverage!=null?(oof.interval_coverage*100).toFixed(0)+'%':'-'}<span style="font-size:11px;color:var(--text-muted)"> ／ ${oof.interval_tau!=null?(oof.interval_tau*100).toFixed(0)+'%':'-'}</span></div>
        <div style="font-size:11px;color:var(--text-muted)">${oof.n_interval_calib||0} 標本較正</div>
      </div>
    </div>`;
  const bars = hasOof ? `
    <div style="font-size:11px;color:var(--text-secondary);margin-bottom:4px">分位別 平均実現リターン（左=最低 μ̂ → 右=最高）</div>
    <div style="display:flex;align-items:flex-end;gap:4px;height:72px">
      ${(() => {
        const mx = Math.max(...qr.map(Math.abs), 1e-9);
        return qr.map((v, i) => {
          const h = Math.round(Math.abs(v) / mx * 54) + 2;
          const col = v >= 0 ? 'var(--val-up-text)' : 'var(--val-down-text)';
          return `<div style="flex:1;display:flex;flex-direction:column;align-items:center;justify-content:flex-end;height:100%">
            <div style="font-size:11px;color:${col}">${(v*100).toFixed(1)}</div>
            <div style="width:100%;height:${h}px;background:${col};border-radius:3px 3px 0 0"></div>
            <div style="font-size:11px;color:var(--text-muted);margin-top:2px">Q${i+1}</div>
          </div>`;
        }).join('');
      })()}
    </div>`
    : `<div style="font-size:11px;color:var(--text-muted)">OOF サンプルが期内 ${(oof.n_quantiles||5)*2} 銘柄未満のため分位を表示できません。rank-IC は ${ic.n||0} fold で算出。</div>`;
  return `<div style="padding:12px 14px;background:var(--bg-sunken);border-radius:8px;border:1px solid var(--border-muted)">
    ${head}${metrics}${bars}${_oofTopKHTML(oof, '上位K社の参考指標（μ̂ の順）')}${_mcDisplayOrderingHTML(m.oof_backtest_display)}
  </div>`;
}

// 上位K社の参考指標（#1041・#1049・ADR-0069）。oof_backtest の top_k（K ごとの期間平均）と
// top_decile_rank_ic を小さな表で並べる。**参考で、判定（▲▼・色分け）には使わない**。K は返ってきた
// top_k のキーから並べる（plugins/macro_snapshots.py の TOP_K_REFERENCE を書き写さない）。
// キー名は tests/test_oof_top_k.py が oof_backtest の戻りと照合する。古い応答（top_k が無い）は出さない。
function _oofTopKHTML(oof, title) {
  const tk = (oof || {}).top_k;
  if (!tk || typeof tk !== 'object') return '';
  const ks = Object.keys(tk).sort((a, b) => Number(a) - Number(b));
  if (!ks.length) return '';
  const pct = (v, d) => v != null ? (v * 100).toFixed(d) + '%' : '-';
  const num = (v) => v != null ? v.toFixed(3) : '-';
  const ratio = (v) => v != null ? v.toFixed(2) + '倍' : '-';
  const rows = ks.map(k => {
    const r = tk[k] || {};
    if (!r.n_periods) {
      return `<tr><td style="padding:2px 6px">上位${esc(k)}社</td><td colspan="6" style="padding:2px 6px;color:var(--text-muted)">—（期内の社数が ${Number(k) * 2} 社未満）</td></tr>`;
    }
    return `<tr><td style="padding:2px 6px">上位${esc(k)}社</td>
      <td style="padding:2px 6px;text-align:right">${pct(r.excess_return, 2)}</td>
      <td style="padding:2px 6px;text-align:right">${pct(r.mean_pct_rank, 0)}</td>
      <td style="padding:2px 6px;text-align:right">${pct(r.precision, 0)}</td>
      <td style="padding:2px 6px;text-align:right">${ratio(r.lift)}</td>
      <td style="padding:2px 6px;text-align:right">${num(r.ndcg)}</td>
      <td style="padding:2px 6px;text-align:right;color:var(--text-muted)">${r.n_periods}期</td></tr>`;
  }).join('');
  const dic = (oof || {}).top_decile_rank_ic || {};
  return `<div style="margin-top:10px" title="上位K社超過リターン＝上位K社の実現リターン平均 − 期内全社平均。実現順位＝上位K社が全社の中で何%の位置に着地したかの平均（50% がでたらめ・外れ値に引っ張られない）。precision@K＝そのうち期内平均を上回った社の割合。lift＝precision ÷ 全社で平均を上回った社の割合（1倍がでたらめ）。NDCG@K＝上位ほど重く採点し理想の並びで割った値（1 が満点）。判定には使わない。">
    <div style="font-size:11px;color:var(--text-muted);margin-bottom:4px">${esc(title)}（参考・判定には使わない）</div>
    <div style="overflow-x:auto">
    <table style="width:100%;font-size:11px;border-collapse:collapse">
      <thead><tr style="color:var(--text-muted)"><th style="padding:2px 6px;text-align:left;font-weight:400"></th>
        <th style="padding:2px 6px;text-align:right;font-weight:400">超過リターン</th>
        <th style="padding:2px 6px;text-align:right;font-weight:400">実現順位</th>
        <th style="padding:2px 6px;text-align:right;font-weight:400">precision</th>
        <th style="padding:2px 6px;text-align:right;font-weight:400">lift</th>
        <th style="padding:2px 6px;text-align:right;font-weight:400">NDCG</th>
        <th style="padding:2px 6px;text-align:right;font-weight:400">期数</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>
    </div>
    <div style="font-size:11px;color:var(--text-muted);margin-top:2px">上位10%内の rank-IC ${num(dic.mean)}（${dic.n || 0}期）</div>
  </div>`;
}

// 画面の並びの採点（#1042・ADR-0069）。同じ OOF を画面の既定の λ・横軸の U = μ̂ − λR の順で
// 採点し直した参考値。▲▼（有意差の判定）は上の予想の採点（μ̂ の順）のまま。λ=0 のモデルと
// 順位スコアのモデルはサーバーが null を返すので何も出さない。上位K社は U の順（#1049）。
function _mcDisplayOrderingHTML(d) {
  if (!d || !d.ordering) return '';
  const o = d.ordering;
  const ic = d.rank_ic || {};
  const ss = d.short_side_spread;
  const axis = o.risk_axis === 'r_macro' ? 'R_macro' : 'R2';
  const lam = Number(o.lambda);
  const upper = o.time_reproducible === false
    ? '<div style="font-size:11px;color:var(--status-warn-text)">未来情報込みの上限（R_macro は最新の β を過去の全ての月に当てている）</div>'
    : '';
  return `<div style="margin-top:10px;padding:6px 8px;border:1px dashed var(--border-muted);border-radius:6px" title="画面が既定で出す並び（U = μ̂ − λR・R は画面と同じ生の値）で同じ OOF を採点し直した値。利用者が上から買う並びの成績で、判定には使わない。">
    <div style="font-size:11px;color:var(--text-muted)">画面の並びの採点（参考・U = μ̂ − ${Number.isFinite(lam) ? lam.toFixed(1) : '-'}×${axis}）</div>
    <div style="font-size:13px;font-weight:700">rank-IC ${ic.mean!=null?ic.mean.toFixed(3):'-'} ／ 売り側 spread ${ss!=null?(ss*100).toFixed(2)+'%':'-'}</div>
    <div style="font-size:11px;color:var(--text-muted)">${ic.n||0} fold ／ R が取れず除外 ${o.n_dropped_rows||0} 行</div>
    ${upper}
    ${_oofTopKHTML(d, '上位K社の参考指標（U の順）')}
  </div>`;
}

// CI の水準を表示用の文字列にする（0.05 → '95%'、0.05/15 → '99.67%'）。
// CI は判定と同じ α で作るので、補正後は 95% ではない（model_stats.ci_level_label と同じ規則）。
function _ciLevelLabel(alpha) {
  return `${+(100 * (1 - alpha)).toFixed(2)}%`;
}

// rank-IC 差の有意性マトリクス（Issue #369）。共通 test 期でペアリングした IC 差を
// 定常ブートストラップ検定した結果を上三角行列で表示。セル = 行モデル基準の差符号。
// 有意は「p が補正後 α を下回る」（全ペアで Bonferroni・#741・ADR-0063）。
function _mcMatrixHTML(sm) {
  if (!sm || !sm.models || sm.models.length < 2) return '';
  const keys = sm.models;
  const alpha = (typeof sm.alpha === 'number') ? sm.alpha : 0.05;
  const lvl = _ciLevelLabel(alpha);
  const cell = (a, b) => {
    if (a === b) return '<td style="background:var(--bg-sunken);color:var(--text-muted);text-align:center;padding:4px 8px">—</td>';
    // 上三角のみ格納。行 a・列 b で a のインデックスが小さければそのまま、大きければ符号反転。
    const ia = keys.indexOf(a), ib = keys.indexOf(b);
    const fwd = ia < ib;
    const p = sm.pairs[fwd ? `${a}|${b}` : `${b}|${a}`];
    if (!p || p.n_common < 2) return '<td style="text-align:center;color:var(--text-muted);padding:4px 8px" title="共通test期が不足">n/a</td>';
    // CI も行基準へ向きを揃える（下三角で Δ だけ反転すると「Δ>0 なのに CI が負側」と読める）。
    const ci = fwd ? `[${p.ci_lo}, ${p.ci_hi}]` : `[${-p.ci_hi}, ${-p.ci_lo}]`;
    if (!p.significant) {
      return `<td style="text-align:center;color:var(--text-muted);padding:4px 8px" title="p=${p.p_value}・${lvl}CI${ci}・共通${p.n_common}期">n.s.</td>`;
    }
    // 有意: 行モデル a が優位なら上三角(緑)、劣位なら下三角(赤)。
    const aBetter = p.better === a;
    const col = aBetter ? 'var(--val-up-text)' : 'var(--val-down-text)';
    const sym = aBetter ? '▲' : '▼';
    const diff = fwd ? p.mean_diff : -p.mean_diff;   // 行基準の差
    return `<td style="text-align:center;color:${col};font-weight:700;padding:4px 8px" title="Δ(rank-IC)=${diff>=0?'+':''}${diff.toFixed(3)}・p=${p.p_value}・${lvl}CI${ci}・共通${p.n_common}期">${sym} ${Math.abs(diff).toFixed(3)}</td>`;
  };
  // 補正の中身を画面に出す（何組で割った α で判定したか）。
  const rule = sm.correction === 'bonferroni'
    ? `多重比較を補正する（Bonferroni：α = ${sm.family_alpha} ÷ ${sm.n_tests} 組 = ${alpha.toFixed(4)}）`
    : `多重比較の補正なし（α = ${alpha.toFixed(4)}）`;
  const floorNote = sm.alpha_below_p_floor
    ? `<div style="font-size:11px;margin-bottom:8px"><span class="text-amber">⚠ 補正後 α（${alpha.toFixed(4)}）が p の下限（${sm.p_floor}）以下のため、どの組も有意になりえません（組を減らすか n_boot を増やす必要があります）</span></div>`
    : '';
  const rows = keys.map(a =>
    `<tr><th style="text-align:left;padding:4px 8px;color:var(--accent-text);white-space:nowrap">${esc(a)}</th>${keys.map(b => cell(a, b)).join('')}</tr>`
  ).join('');
  const header = `<tr><th></th>${keys.map(b => `<th style="padding:4px 8px;color:var(--text-secondary)">${esc(b)}</th>`).join('')}</tr>`;
  return `
    <h3 class="section-title" style="font-size:13px;margin-bottom:4px">rank-IC 差の有意性マトリクス</h3>
    <div style="font-size:11px;color:var(--text-muted);margin-bottom:8px">
      共通 test 期でペアリングした per-fold rank-IC 差を、系列相関を保存する定常ブートストラップ
      （Politis-Romano 1994・n_boot=2000）で検定し、${rule}。<b>▲</b>=行モデルが有意に優位
      （p が補正後 α を下回る。このとき ${lvl}CI は 0 を跨がない）、<b>▼</b>=行モデルが有意に劣位、
      <b>n.s.</b>=有意差なし。数値は行基準の Δrank-IC。ホバーで p 値（補正前の値）・${lvl}CI（行基準）・共通期数。
    </div>
    ${floorNote}
    <div style="overflow-x:auto">
      <table style="border-collapse:collapse;font-size:12px">
        <thead>${header}</thead><tbody>${rows}</tbody>
      </table>
    </div>`;
}

function _renderModelComparison(data) {
  const models = data.models || [];
  const ca = data.computed_at ? new Date(data.computed_at).toLocaleString('ja-JP') : '-';
  document.getElementById('mc-computed-at').textContent =
    `実行時刻: ${ca}　｜　rank-IC・ロングショート spread が高いほど μ̂ の予測力が高い（無リーク OOF）`;
  document.getElementById('mc-grid').innerHTML = models.map(_mcModelCard).join('');
  // 本番の設定の行は ▲▼ の組に入っていない（#1115）。表だけ見て「本番の M-2 の判定」と読まれないよう添える
  const prod = models.some(m => m.variant === 'production' && m.available)
    ? '<div style="font-size:11px;color:var(--text-muted);margin-top:6px">本番の設定の行（選択の楽観を含む）はこの表に入れていない。判定はスキーマ既定の行どうしで行う。</div>'
    : '';
  document.getElementById('mc-matrix').innerHTML = _mcMatrixHTML(data.significance_matrix) + prod;
}

// ── ユーティリティ ───────────────────────────────────────────────────
function fmt0(n) { return n == null ? '-' : Math.round(n).toLocaleString(); }

// initial: URL で開いたときの最初の表示（initPlugins）。そのときは画面を動かさない。
function showTab(t, initial) {
  _allTabs.forEach(x => {
    const el = document.getElementById('tab-' + x);
    if (el) el.classList.toggle('hidden', x !== t);
  });
  // 現在地は色だけでなく aria-current でも示す（読み上げに伝わらない・#1176）
  document.querySelectorAll('.sidebar-item').forEach(b => {
    const on = b.dataset.tab === t;
    b.classList.toggle('active', on);
    if (on) b.setAttribute('aria-current', 'true');
    else b.removeAttribute('aria-current');
  });
  // 開いているタブを URL に残す（再読込・戻る・共有で同じタブへ戻れるように）。入口の読み取りは
  // `_urlTab`。pushState にしない＝タブ切替で履歴を積むと「戻る」が画面を出られなくなる。
  if (_allTabs.includes(t)) {
    const q = new URLSearchParams(window.location.search);
    if (q.get('tab') !== t) {
      q.set('tab', t);
      history.replaceState(null, '', `${window.location.pathname}?${q}${window.location.hash}`);
    }
  }
  _loadSaved(t);
  if (t === 'sell_ranking') loadPortfolioOnce();
  if (t === 'virtual_portfolio') loadVirtualPortfolioOnce();
  if (initial !== true && window.matchMedia(NARROW_LAYOUT_MQ).matches) {
    const main = document.getElementById('analysis-main');
    if (main) main.scrollIntoView({block: 'start'});
  }
}

// ── 保存済みの結果（heavy のタブを開いたら最初に見せる・ADR-0072）──────────────────
// 画面の既定は「読む場所」。夜間などのバッチが保存した結果があるのに空のフォームから始めると、
// 見るだけで数分の再計算が要る。再計算のフォームは「設定を変えて再計算」の折りたたみへ移し、
// 保存済みがあれば閉じ、無ければ開いておく。
const _tabPlugin = {};     // tabId → プラグイン名（initPlugins が埋める）
const _savedLoaded = {};

function _fmtSavedAt(iso) {
  if (!iso) return '-';
  const d = new Date(/[zZ]$|[+-]\d\d:?\d\d$/.test(iso) ? iso : iso + 'Z');   // サーバは UTC の naive を返す
  return d.toLocaleString('ja-JP', {month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit'});
}

function _wrapRerun(tabId, d) {
  const tab = document.getElementById('tab-' + tabId);
  if (!tab) return null;
  const done = tab.querySelector(':scope > details.rerun');
  if (done) return done;
  // 折りたたむのは設定フォームを含むブロック＝タブ直下の .grid2（M-1 は設定と CV の詳細を
  // 2 段組にしている）か、非表示でない .card（保存済みカード以外）のうち最初の 1 つ。
  // 非表示の結果カード（M-1 の #mrr-chart-card）を包むと、開いても中身が空になる。
  // 照合: tests/test_analysis_meta.py::TestRerunWrapsTheForm
  const formCard = tab.querySelector(':scope > .grid2, :scope > .card:not([id^="saved-"]):not(.hidden)');
  if (!formCard) return null;
  const det = document.createElement('details');
  det.className = 'rerun';
  const mins = d.last_run_min == null ? '数分かかります'
    : d.last_run_min < 1 ? '1分未満' : `約 ${Math.round(d.last_run_min)} 分`;
  const save = d.kind === 'none' ? '保存はしません' : '既定は保存しません';
  det.innerHTML = `<summary>設定を変えて再計算（${mins}・${save}）</summary>`;
  formCard.before(det);
  det.appendChild(formCard);
  return det;
}

// 保存済みの結果に添える夜間の検証の要約（#1178）。そのモデルが信用できるかを、数分の再計算なしに見せる。
// 値はサーバが夜間の診断値（nightly_model_diagnostics の最新1行）から縮めたもの（routers/analysis._diag_summary）。
// 夜間が診断値を積むのは業種別OLS と M-6 だけで、それ以外の分析では何も出さない。
const _SAVED_DIAG_MODELS = new Set(['sector_ols', 'macro_enet']);

function _savedDiagHTML(name, g) {
  if (!_SAVED_DIAG_MODELS.has(name)) return '';
  const head = '<h3 class="section-title" style="font-size:13px;margin:14px 0 4px">夜間の検証</h3>';
  if (!g) {
    return head + '<div class="text-sm">夜間の検証の数字はまだありません（夜間バッチが記録すると、ここに出ます）。</div>';
  }
  const when = `<div class="saved-meta">記録 ${esc(_fmtSavedAt(g.recorded_at))} ・ データ基準日 ${esc(g.snapshot_date || '不明')}</div>`;
  const signed = (v, digits) => v == null ? '-' : (v > 0 ? '+' : '') + v.toFixed(digits);
  if (name === 'macro_enet') {
    const pct = v => v == null ? '-' : (v > 0 ? '+' : '') + (v * 100).toFixed(2) + '%';
    const hit = g.short_side_hit_rate == null ? '' : `（当たった期 ${(g.short_side_hit_rate * 100).toFixed(0)}%）`;
    return head + when
      + `<div class="text-sm" title="学習に使っていない期間（OOF）で、予想の順位と実際の52週先リターンの順位がどれだけ合ったか（rank-IC）と、予想の下位を売ったときに全社平均をどれだけ下回ったか（売り側spread）。">`
      + `学習に使っていない ${g.n_periods == null ? '-' : Number(g.n_periods)} 期の成績: `
      + `rank-IC ${signed(g.rank_ic, 3)}（業種内 ${signed(g.rank_ic_industry_neutral, 3)}）・`
      + `売り側spread ${pct(g.short_side_spread)}${hit}</div>`
      + _oofTopKHTML({top_k: g.top_k, top_decile_rank_ic: g.top_decile_rank_ic}, '上位K社の成績');
  }
  const edge = e => e ? `${esc(e.industry || '-')} ${e.r2.toFixed(2)}（${e.n == null ? '-' : Number(e.n)}社）` : '-';
  return head + when
    + `<div class="text-sm" title="業種ごとの回帰が、各社の時価総額をどれだけ説明できたか（R²・1 に近いほど当てはまりが良い）。乖離率は当てはまりの悪い業種ほど割り引いて読む。">`
    + `業種別 R²（${g.n_with_r2 == null ? '-' : Number(g.n_with_r2)}業種・${g.n_total == null ? '-' : Number(g.n_total).toLocaleString()}社）: `
    + `中央値 ${g.r2_median == null ? '-' : g.r2_median.toFixed(2)} ・ 最も低い ${edge(g.r2_min)} ・ 最も高い ${edge(g.r2_max)}</div>`;
}

function _savedHTML(d, tabId) {
  const title = d.kind === 'none'
    ? `<h2 class="section-title">${esc(d.label)}（結果は保存しません）</h2>`
    : `<h2 class="section-title">${esc(d.label)} — 保存済みの結果</h2>`;
  const by = d.updated_by ? `${esc(d.updated_by)}が更新します` : '';
  if (d.kind === 'none') {
    return title + `<div class="info-box">この分析は結果を保存しません（画面に表示するだけ）。`
      + '見るには下の「設定を変えて再計算」から実行してください。</div>';
  }
  const diag = _savedDiagHTML(d.name, d.diagnostics);
  if (!d.saved) {
    return title + `<div class="info-box">まだ保存された結果がありません。${by ? by + '。' : ''}`
      + '下の「設定を変えて再計算」で計算した結果を見ることもできます。</div>' + diag;
  }
  if (d.kind === 'gap') {
    return title + `<div class="saved-meta">保存 ${esc(_fmtSavedAt(d.computed_at))} ・ `
      + `${esc((d.models || []).join(' / ') || '-')} ・ ${Number(d.n_companies).toLocaleString()}社`
      + `${by ? ' ・ ' + by : ''}</div>`
      + '<div class="text-sm" style="margin-bottom:10px">各社の乖離率の一覧は、この結果を読むバリュエーション分析タブで見られます。</div>'
      + '<button class="btn btn-primary btn-sm" data-click="showTab" data-arg="gap">→ バリュエーション分析で一覧を見る</button>'
      + diag;
  }
  const asof = d.asof && d.asof.snapshot_date ? d.asof.snapshot_date : '不明';
  const head = muHead(d.name);
  // M-3 の値は尺度がほかのモデルと違う（#1262）。既定で見える表なので、ツールチップに頼らず表の上に出す。
  const scaleNote = head === MU_HEAD.dlm
    ? '<div class="info-box">この値は週次の潜在アルファを 52 倍して年率に直したもので、1年先の予測ではありません。'
      + 'ほかのモデル（M-2・M-6）の μ̂（1年先）とは算出方式が違うので、大小を比べないでください。</div>'
    : '';
  const rows = (d.rows || []).map(r => {
    const mu = r.mu * 100;
    return `<tr>
      <td style="text-align:right;color:var(--text-muted)">${Number(r.rank)}</td>
      <td><span class="tag tag-blue">${esc(r.sec_code || r.edinet_code)}</span></td>
      <td><a href="/company/${esc(r.edinet_code)}" class="co-link" target="_blank" rel="noopener">${esc(r.company_name || r.edinet_code)}</a></td>
      <td><span class="tag tag-amber">${esc(r.industry || '-')}</span></td>
      <td class="${mu > 0 ? 'gap-positive' : 'gap-negative'}" style="text-align:right;font-family:monospace">${mu > 0 ? '+' : ''}${mu.toFixed(2)}%</td>
    </tr>`;
  }).join('');
  return title + `<div class="saved-meta">保存 ${esc(_fmtSavedAt(d.saved_at))} ・ データ基準日 ${esc(asof)} ・ `
    + `今買える ${Number(d.n_total).toLocaleString()}社のうち ${esc(head.label)} の上位 ${(d.rows || []).length}社${by ? ' ・ ' + by : ''}</div>`
    + scaleNote
    + `<div style="overflow-x:auto"><table>
        <thead><tr><th style="text-align:right">順位</th><th>証券コード</th><th>企業名</th><th>業種</th>
          <th style="text-align:right">${muHeadCell(head, '夜間などのバッチが保存した値。')}</th></tr></thead>
        <tbody>${rows}</tbody></table></div>` + diag;
}

async function _loadSaved(tabId, force = false) {
  const name = _tabPlugin[tabId];
  if (!name || !(_pluginMeta[name] || {}).heavy) return;
  if (_savedLoaded[tabId] && !force) return;
  _savedLoaded[tabId] = true;
  let d;
  try { d = await apiFetch(`/api/plugins/${encodeURIComponent(name)}/saved`); }
  catch (e) { _savedLoaded[tabId] = false; return; }    // 読めなくても再計算の道は残す
  if (!d) return;
  const det = _wrapRerun(tabId, d);
  if (det && !force) det.open = !d.saved;
  const tab = document.getElementById('tab-' + tabId);
  if (!tab) return;
  let card = document.getElementById('saved-' + tabId);
  if (!card) {
    card = document.createElement('div');
    card.id = 'saved-' + tabId;
    card.className = 'card';
    tab.prepend(card);
  }
  card.innerHTML = _savedHTML(d, tabId);
}

// ── 自動調整済みハイパーパラメータ（Issue #264・読取専用・重い再計算はしない）───
const _tunedParamsCache = {};

async function _loadTunedBadge(pluginName) {
  const host = document.getElementById(`tuned-badge-${pluginName}`);
  if (!host) return;
  let tuned;
  try {
    tuned = await apiFetch(`/api/plugins/${pluginName}/tuned`);
  } catch (e) {
    host.innerHTML = '';   // 未調整（404）または取得失敗時はバッジ非表示
    return;
  }
  _tunedParamsCache[pluginName] = tuned;
  const dt = tuned.tuned_at ? new Date(tuned.tuned_at).toLocaleString('ja-JP') : '-';
  const val = tuned.objective_value != null ? tuned.objective_value.toFixed(4) : '-';
  // 探索空間から外れた軸は API 側で既定へ射影される（#604）。黙って値を変えると
  // 「調整済みと言いながら別の値」という逆の混乱になるので、変わったキーを必ず出す。
  const stale = Array.isArray(tuned.stale_params) ? tuned.stale_params : [];
  const staleNote = stale.length
    ? `<span title="保存時から探索対象が変わったため、これらは既定値で表示しています">⚠ 探索対象外: ${esc(stale.join(', '))}</span>`
    : '';
  // 測ったパネルが現在と同じだと**積極的に言えた**ときだけ自動適用する（#711・ADR-0047）。
  // 射影（stale_params）は探索空間の形しか見ないので、いま探索中の軸に残った古い値は
  // 素通りする——M-1 の max_features=5 が実際にそうだった。パネルは毎晩伸びるので
  // この条件は探索当日しか成立しない＝自動適用はほぼ止まるが、消えるのは「黙って推す」
  // ことだけで、下の「調整済みの値に戻す」ボタンから手動で適用できる。
  const autoApply = tuned.panel_changed === false;
  const panelNote = autoApply ? '' : (tuned.panel_changed === true
    ? '<span title="保存された値は別のデータ断面で測ったものです。「調整済みの値に戻す」で手動適用できます">⚠ 測ったデータが現在と違うため自動適用していません</span>'
    : '<span title="現在のデータ断面を確認できませんでした。「調整済みの値に戻す」で手動適用できます">⚠ 測ったデータを確認できないため自動適用していません</span>');
  const lead = autoApply ? '🔧 自動調整済み' : '🔧 前回の探索結果';
  host.innerHTML = `<div style="display:inline-flex;align-items:center;gap:8px;padding:4px 10px;background:var(--bg-sunken);border-radius:12px;font-size:12px;color:var(--text-secondary);flex-wrap:wrap">
    <span>${lead}: ${esc(tuned.objective_name)}=${esc(val)}（${esc(dt)}）</span>
    ${panelNote}
    ${staleNote}
    <button type="button" class="btn btn-secondary btn-sm" data-click="applyTunedParams" data-arg="${esc(pluginName)}">調整済みの値に戻す</button>
    <button type="button" class="btn btn-secondary btn-sm" data-click="applyDefaultParams" data-arg="${esc(pluginName)}">既定値に戻す</button>
  </div>`;
  // 調整済みパラメータをページ読込時点でフォームへ自動反映する（Issue #294）。ただし
  // 上記のとおりパネルが一致したときだけ（#711）。
  if (autoApply) applyTunedParams(pluginName);
}

// フォームへ値を書き込む共通処理（再計算はしない。「実行」ボタンはユーザーが別途押す）。
function _writeParamsToForm(pluginName, params) {
  const meta = _pluginMeta[pluginName];
  if (!meta) return;
  const schema = meta.params_schema || {};
  for (const [key, value] of Object.entries(params || {})) {
    const field = schema[key];
    const el = document.getElementById(`param-${pluginName}-${key}`);
    if (!field || !el) continue;
    if (field.type === 'multiselect') {
      const vals = Array.isArray(value) ? value : [];
      [...el.options].forEach(o => { o.selected = vals.includes(o.value); });
    } else if (field.type === 'checkbox') {
      el.checked = !!value;
    } else if (field.type === 'slider') {
      el.value = value;
      const label = document.getElementById(`val-${pluginName}-${key}`);
      if (label) label.textContent = value;
    } else {
      el.value = value;
    }
  }
}

// 調整済みの値をフォームへ書く。_loadTunedBadge からページ読込時に自動呼び出しされるほか、
// 「調整済みの値に戻す」ボタンからも手動で呼べる（Issue #294）。
//
// **ボタンのラベルはかつて「初期値にリセット」だった**（#604 で改名）。押すとチューナの
// 選んだ値へ戻るのに「初期値」と読めるため、探索が選んだ設定が製品の既定だと誤解される。
// 実際 M-1 のモメンタムは params_schema の既定が OFF なのに、探索が選んだ ON が
// 「初期値」として表示・復元されていた。
function applyTunedParams(pluginName) {
  const tuned = _tunedParamsCache[pluginName];
  if (!tuned) return;
  _writeParamsToForm(pluginName, tuned.params);
}

// params_schema が定める既定値へ戻す（#604）。調整済みの値と既定を行き来できるようにして、
// 「いま画面に出ている値がどちらなのか」を確かめられるようにする。
function applyDefaultParams(pluginName) {
  const meta = _pluginMeta[pluginName];
  if (!meta) return;
  const schema = meta.params_schema || {};
  const defaults = {};
  for (const [key, field] of Object.entries(schema)) {
    if (field && Object.prototype.hasOwnProperty.call(field, 'default')) {
      defaults[key] = field.default;
    }
  }
  _writeParamsToForm(pluginName, defaults);
}

// ── プラグイン動的読み込み（メタ駆動サイドバー）─────────────────────────
async function initPlugins() {
  let plugins;
  try {
    const d = await apiFetch('/api/plugins');
    plugins = d.plugins;
  } catch(e) {
    console.error('プラグイン一覧取得失敗:', e);
    plugins = _fallbackPlugins();
  }
  _allTabs = [];
  for (const plugin of plugins) {
    _pluginMeta[plugin.name] = plugin;
    if (plugin.href) continue;   // 外部リンク（例: スクリーニング→/collection）はタブを持たない
    const tabId = PLUGIN_TAB_MAP[plugin.name] || plugin.name;
    _tabPlugin[tabId] = plugin.name;
    if (!_allTabs.includes(tabId)) _allTabs.push(tabId);
    // 既存タブにマッピングがないプラグイン（sector_ols 等）はタブを動的生成
    if (!PLUGIN_TAB_MAP[plugin.name]) _createDynamicTab(plugin, tabId);
  }
  buildSidebar(plugins);
  // URL ?tab= 指定があれば優先、なければ ui_order 最小（サイドバー先頭＝本番の M-6）を表示
  const startTab = (_urlTab && _allTabs.includes(_urlTab)) ? _urlTab : _allTabs[0];
  if (startTab) showTab(startTab, true);
  // バリュエーション分析タブのロック状態を反映（preflight と initPlugins の競合に備え両方で呼ぶ）
  refreshGapAvailability();

  // 静的タブのフォームをメタ駆動で注入（params_schema → _renderParamsForm）
  const _inject = (containerId, pluginName, schemaFilter) => {
    const el = document.getElementById(containerId);
    const meta = _pluginMeta[pluginName];
    if (!el || !meta) return;
    const schema = schemaFilter ? Object.fromEntries(
      Object.entries(meta.params_schema).filter(schemaFilter)
    ) : meta.params_schema;
    el.innerHTML = _renderParamsForm(schema, pluginName);
  };
  _inject('params-form-gap',              'gap_analysis',      null);
  _inject('params-form-net-cash',         'net_cash_analysis', null);
  _inject('params-form-macro_risk_return','macro_risk_return',  null);
  _inject('params-form-macro_gbdt',       'macro_gbdt',         null);
  _inject('params-form-macro_dlm',        'macro_dlm',          null);
  // recommend: weights/preset は静的 HTML に温存、フィルター項目のみ注入
  _inject('params-form-recommend',    'recommend',
    ([k, v]) => v.type !== 'weights' && k !== 'preset');
  // 静的タブ（M-1〜M-3）と動的タブ（業種別OLS・M-6 等）の実行ボタンが揃ってから差し込む
  _injectPersistToggles();

  // 自動調整済みバッジ（M-1/M-2/M-3・Issue #264。未調整なら404で非表示のまま）
  ['macro_risk_return', 'macro_gbdt', 'macro_dlm'].forEach(_loadTunedBadge);
}

// /api/plugins のメタを category でグルーピングし、ui_order 昇順でサイドバーを生成する。
// href を持つエントリ（スクリーニング等）は別ページへのリンクとして描画する。
// 名前に記号を足さない（★ ¥ ◆ ↗ は意味なく一部にだけ付いていた）。実際の売買に使うモデル
// （サーバーの PRODUCTION_MODELS → meta.production）にだけ「本番」の札を付ける。
function buildSidebar(plugins) {
  const side = document.getElementById('analysis-sidebar');
  if (!side) return;
  const sorted = [...plugins].sort((a, b) => (a.ui_order ?? 999) - (b.ui_order ?? 999));
  const order = [];          // カテゴリの出現順（ui_order 昇順で確定）
  const byCat = {};
  for (const p of sorted) {
    const cat = p.category || 'その他';
    if (!byCat[cat]) { byCat[cat] = []; order.push(cat); }
    byCat[cat].push(p);
  }
  let html = '';
  for (const cat of order) {
    html += `<div class="sidebar-cat">${esc(cat)}</div>`;
    for (const p of byCat[cat]) {
      if (p.href) {
        html += `<a class="sidebar-item" href="${esc(p.href)}">${esc(p.label)}</a>`;
      } else {
        const tabId = PLUGIN_TAB_MAP[p.name] || p.name;
        const badge = p.production ? ' <span class="tag tag-blue">本番</span>' : '';
        html += `<button type="button" class="sidebar-item" data-tab="${esc(tabId)}" data-click="showTab" data-arg="${esc(tabId)}">${esc(p.label)}${badge}</button>`;
      }
    }
  }
  side.innerHTML = html;
}

// /api/plugins 取得失敗時のフォールバック（静的タブを持つ分析のみ・カテゴリ付き）
function _fallbackPlugins() {
  return [
    {name:'recommend',         label:'おすすめ銘柄',       category:'銘柄を探す',   ui_order:310, depends_on:[],            params_schema:{}},
    {name:'net_cash_analysis', label:'ネットキャッシュ分析', category:'銘柄を探す',   ui_order:320, depends_on:[],            params_schema:{}},
    {name:'gap_analysis',      label:'バリュエーション分析', category:'割安度を測る', ui_order:410, depends_on:['sector_ols'], params_schema:{}},
    {name:'backtest',          label:'バックテスト',        category:'戦略を検証',   ui_order:620, depends_on:[],            params_schema:{}},
  ];
}

function _createDynamicTab(plugin, tabId) {
  // 重い回帰は Render 軽量モードでは実行不可（ローカルで実行→正本のローカル DB に保存。Render の写しへは毎晩の同期で届く・ADR-0081）
  const blocked = plugin.heavy && _renderLightMode;
  const div = document.createElement('div');
  div.id = 'tab-' + tabId;
  div.className = 'hidden';
  div.innerHTML = `
    <div class="card">
      <h2 class="section-title">${esc(plugin.label)}<a class="co-link" href="/guide#${esc(plugin.name)}" target="_blank" rel="noopener" style="float:right;font-size:12px;font-weight:400">❓ やさしい解説</a></h2>
      ${plugin.description ? `<div class="info-box" style="margin-bottom:14px">${esc(plugin.description)}</div>` : ''}
      ${plugin.depends_on.length ? `<div class="info-box" style="border-color:var(--status-warn);margin-bottom:14px">⚠ 事前実行が必要: ${esc(plugin.depends_on.join('、'))}</div>` : ''}
      ${blocked ? `<div class="info-box" style="border-color:var(--status-bad);margin-bottom:14px">⚠ この分析は計算が重いため、Render 環境では実行できません。ローカルPCで実行してください（結果はローカルの正本 DB に保存されます。Render は閲覧専用で、ここには反映されません）。</div>` : ''}
      <div id="form-${esc(tabId)}">${_renderParamsForm(plugin.params_schema, tabId)}</div>
      <button class="btn btn-primary" style="margin-top:16px${blocked ? ';opacity:0.4' : ''}" data-click="runDynamicPlugin" data-arg="${esc(plugin.name)}" data-arg2="${esc(tabId)}"${blocked ? ' disabled title="Render環境ではローカルPCから実行してください"' : ''}>
        ${esc(plugin.label)}を実行
      </button>
      ${plugin.heavy ? `
      <div id="dynprogress-${esc(tabId)}" class="hidden progress-wrap">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
          <span class="text-sm" id="dynprogress-label-${esc(tabId)}">実行中...</span>
          <span class="text-sm" id="dynprogress-count-${esc(tabId)}"></span>
        </div>
        <div class="progress-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100"><div class="progress-fill" id="dynprogress-fill-${esc(tabId)}" style="width:0%"></div></div>
        <div class="log-box" id="dynprogress-log-${esc(tabId)}" style="margin-top:10px" role="log" aria-live="polite" aria-label="分析の実行ログ"></div>
      </div>` : ''}
    </div>
    <div class="card hidden" id="dynresult-${tabId}">
      <h2 class="section-title">結果</h2>
      <div id="dynresult-content-${tabId}"></div>
    </div>`;
  document.querySelector('.container').appendChild(div);
}

function _renderParamsForm(schema, tabId) {
  let html = '';
  for (const [key, field] of Object.entries(schema)) {
    // label の for と入力欄の id を結ぶ（無いと読み上げで「textbox」としか読まれない・#1176）。
    // 説明文は aria-describedby で同じ欄へ結ぶ。
    const fid = esc(`param-${tabId}-${key}`);
    const desc = field.description ? ` aria-describedby="${fid}-desc"` : '';
    html += `<div class="form-group"><label for="${fid}">${esc(field.label)}${field.optional ? '（任意）' : ''}</label>`;
    if (field.type === 'select') {
      html += `<select id="${fid}"${desc}>`;
      (field.options || []).forEach(opt => {
        html += `<option value="${esc(opt.value)}"${opt.value == field.default ? ' selected' : ''}>${esc(opt.label)}</option>`;
      });
      html += '</select>';
    } else if (field.type === 'multiselect') {
      html += `<select id="${fid}"${desc} multiple style="height:110px;width:100%">`;
      (field.options || []).forEach(opt => {
        const sel = (field.default || []).includes(opt.value) ? ' selected' : '';
        html += `<option value="${esc(opt.value)}"${sel}>${esc(opt.label)}</option>`;
      });
      html += '</select><div class="text-sm" style="color:var(--text-muted);margin-top:2px">Ctrl+クリックで複数選択</div>';
    } else if (field.type === 'slider') {
      // step は schema が源。未指定なら dtype から安全側に導出する（int→1 / float→'any'）。
      // これにより int スライダーが端数値を吐いて coerce_params に弾かれることはない。
      const step = field.step ?? (field.dtype === 'int' ? 1 : 'any');
      html += `<div style="display:flex;align-items:center;gap:8px">
        <input type="range" id="${fid}"${desc} min="${field.min}" max="${field.max}" step="${step}" value="${field.default}"
          data-input="syncVal" data-target="val-${tabId}-${key}" style="flex:1;accent-color:var(--accent)">
        <span id="val-${tabId}-${key}" style="color:var(--accent-text);font-weight:600;min-width:36px">${field.default}</span>
      </div>`;
    } else if (field.type === 'checkbox') {
      html += `<input type="checkbox" id="${fid}"${desc}${field.default ? ' checked' : ''} style="width:auto;accent-color:var(--accent)">`;
    } else {
      html += `<input type="${field.type === 'number' ? 'number' : 'text'}" id="${fid}"${desc} value="${field.default ?? ''}" placeholder="${field.default ?? ''}">`;
    }
    if (field.description) html += `<div class="text-sm" id="${fid}-desc" style="margin-top:4px">${field.description}</div>`;
    html += '</div>';
  }
  return html;
}

function _collectParamValues(tabId, schema) {
  const params = {};
  for (const [key, field] of Object.entries(schema)) {
    const el = document.getElementById(`param-${tabId}-${key}`);
    if (!el) continue;
    if (field.type === 'multiselect') {
      const sel = [...el.selectedOptions].map(o => o.value);
      params[key] = sel.length > 0 ? sel : null;
    } else if (field.type === 'checkbox') {
      params[key] = el.checked;
    } else if (field.type === 'slider' || field.type === 'number') {
      const val = el.value;
      // dtype=int は整数へ丸める（スライダーの端数・手入力の小数点を coerce 前に正規化）。
      params[key] = (val === '' ? null
        : field.dtype === 'int' ? Math.round(parseFloat(val))
        : parseFloat(val));
    } else {
      params[key] = el.value || null;
    }
  }
  return params;
}

// ── 重い分析の安全柵（バッチとの並走を防ぎ、押す前に何が置き換わるかを見せる）──────────────
// heavy を画面から回すと、夜間・日中・月次のバッチと同じ正本 DB を同時に読み書きし（書き換えの
// 途中を読めば計算の入力そのものが変わる）、保存済みの結果を黙って置き換える。守りはサーバ側の 409
// （routers/analysis.py::_refuse_heavy_while_unsafe）で、ここは押す前に理由を見せる側。
let _batchBlockReason = null;

function _heavyRunButtons() {
  const out = [...document.querySelectorAll('[data-click="runDynamicPlugin"]')]
    .filter(b => (_pluginMeta[b.dataset.arg] || {}).heavy);
  const mc = document.getElementById('btn-model-comparison');
  if (mc) out.push(mc);
  return out;
}

async function refreshBatchActivity() {
  let d;
  try { d = await apiFetch('/api/batch/activity'); } catch (e) { return; }   // 読めなくても画面は殺さない
  if (!d) return;
  _batchBlockReason = d.message || null;
  const banner = document.getElementById('batch-activity-banner');
  banner.textContent = _batchBlockReason ? `⏳ ${_batchBlockReason}` : '';
  banner.classList.toggle('hidden', !_batchBlockReason);
  if (_renderLightMode) return;            // 閲覧専用の環境は initLightMode / 動的タブ側が止めている
  _heavyRunButtons().forEach(btn => {
    btn.disabled = !!_batchBlockReason;
    btn.title = _batchBlockReason ? '重い分析はローカルバッチの実行中は動かせません' : '';
  });
}

// 「結果を保存する」のチェック（既定オフ・ADR-0072）。保存先（writes）を持つ heavy の実行ボタンの
// 直前へ差し込む。画面の既定値は本番の設定と一致しないので、押しただけで夜間などのバッチが書いた
// 結果を置き換えないよう、保存は利用者が影響先を読んで選んだときだけにする。
function _injectPersistToggles() {
  document.querySelectorAll('[data-click="runDynamicPlugin"]').forEach(btn => {
    const name = btn.dataset.arg;
    const meta = _pluginMeta[name] || {};
    if (!meta.heavy || !(meta.writes || []).length) return;
    if (document.getElementById(`persist-${name}`)) return;
    const impact = meta.writes_impact || meta.writes.join('、');
    btn.insertAdjacentHTML('beforebegin', `
      <label class="persist-toggle">
        <input type="checkbox" id="persist-${esc(name)}">
        <span>結果を保存する<span class="persist-impact">（${esc(impact)}）</span></span>
      </label>`);
  });
}

function _persistChecked(name) {
  const el = document.getElementById(`persist-${name}`);
  return !!(el && el.checked);
}

// 押す直前の確認。始められない理由があれば知らせて false、なければ「保存するか・何が置き換わるか」と
// 「前回の所要」を見せて確認の結果を返す。保存の行は強調する（ADR-0072 の要点を他の文に埋もれさせない）。
async function _confirmHeavyRun(name, persist = false) {
  let d;
  try { d = await apiFetch(`/api/plugins/${encodeURIComponent(name)}/preflight`); }
  catch (e) { showNotif(`実行前の確認に失敗しました: ${_errDetail(e)}`); return false; }
  if (!d) return false;
  if (d.blocked_reason) { showNotif(d.blocked_reason); refreshBatchActivity(); return false; }
  const hasWrites = (d.writes || []).length > 0;
  const writes = !hasWrites
    ? '保存: なし（画面に表示するだけで、保存済みの結果は変わりません）'
    : persist
      ? `保存します: ${d.writes_impact || d.writes.join('、')}`
      : '保存しません（画面に表示するだけで、保存済みの結果は変わりません。保存するには「結果を保存する」にチェック）';
  const last = d.last_run_min == null ? '前回の所要: 記録なし'
    : d.last_run_min < 1 ? '前回の所要: 1分未満'
    : `前回の所要: 約 ${Math.round(d.last_run_min)} 分`;
  return confirmDialog({
    title: `「${d.label}」を実行します`,
    lines: [{text: writes, strong: true}, last,
            '実行中は夜間・日中のバッチを手で起動しないでください（並行すると計算結果が変わります）'],
    question: '実行しますか？',
    okLabel: '実行する',
  });
}

async function runDynamicPlugin(pluginName, tabId) {
  const plugin = _pluginMeta[pluginName];
  if (!plugin) return;
  if (plugin.heavy && _renderLightMode) {
    showNotif(`「${plugin.label}」は計算が重いためローカルPCで実行してください（Render環境では無効）`);
    return;
  }
  const btn = this instanceof HTMLElement ? this : null;
  const persist = plugin.heavy && _persistChecked(pluginName);
  if (plugin.heavy && !(await _confirmHeavyRun(pluginName, persist))) return;
  const origHTML = btn ? btn.innerHTML : null;
  if (btn) { btn.disabled = true; btn.textContent = '実行中...'; }
  const params = _collectParamValues(tabId, plugin.params_schema);
  // 進捗 SSE は POST の応答を待たずに開く（POST は完了まで返らないため・#545）。
  const stopProgress = plugin.heavy ? _startPluginProgress(pluginName, tabId) : null;
  try {
    const d = await apiFetch(`/api/plugins/${pluginName}/run${persist ? '?persist=1' : ''}`,
                             {method:'POST', body:JSON.stringify(params)});
    const card = document.getElementById(`dynresult-${tabId}`);
    const content = document.getElementById(`dynresult-content-${tabId}`);
    content.innerHTML = (RESULT_RENDERERS[pluginName] || _renderGenericResult)(d);
    _showUntradableNote(tabId, d);
    _showPersistError(tabId, d);
    card.classList.remove('hidden');
    if (persist) _loadSaved(tabId, true);   // 保存したら上の「保存済みの結果」も読み直す
    // 業種別OLS: バリュエーション分析タブは保存済みの regression_results を読むので、保存した
    // ときだけそちらへ導く。保存しなかったときに導くと、前回の結果を今回の結果と取り違える
    if (pluginName === 'sector_ols' && !persist) {
      content.insertAdjacentHTML('afterbegin',
        `<div class="info-box" style="margin-bottom:14px">
          ✓ 業種別OLSが完了しました（保存していません）。下の結果はこの設定で計算した値です。
          バリュエーション分析タブと朝の推奨は、前回保存した結果のままです。
        </div>`);
    } else if (pluginName === 'sector_ols') {
      _olsRanThisSession = true;
      refreshGapAvailability();   // 即時: gap-ready を表示
      fetchModelStatus();          // 非同期: 鮮度バーを新しい計算結果で更新
      content.insertAdjacentHTML('afterbegin',
        `<div class="info-box" style="border-color:var(--status-good);margin-bottom:14px">
          ✓ 業種別OLSが完了しました。各銘柄の理論株価と乖離率を計算しDBに保存しました。
          <button class="btn btn-primary btn-sm" style="margin-left:12px" data-click="showTab" data-arg="gap">→ バリュエーション分析を見る</button>
        </div>`);
      showNotif('バリュエーション分析が利用可能になりました', 'success');
    }
  } catch(e) { _notifyRunFailure('実行失敗: ', e); }
  finally {
    if (stopProgress) stopProgress();
    if (btn) { btn.disabled = false; btn.innerHTML = origHTML; }
  }
}

// 結果本体（dynresult-content-*）の直前に置く注記の枠。無ければ作る。**本体の中に置かない**——M-1/M-2/M-3 は
// λ・リスク軸の変更で本体の innerHTML を描き直すので、中に置くと消える。
function _resultNote(tabId, kind) {
  const content = document.getElementById(`dynresult-content-${tabId}`);
  if (!content) return null;
  let note = document.getElementById(`dynresult-${kind}-${tabId}`);
  if (!note) {
    note = document.createElement('div');
    note.id = `dynresult-${kind}-${tabId}`;
    note.className = 'info-box hidden';
    note.style.marginBottom = '12px';
    content.before(note);
  }
  return note;
}

// 「結果を保存する」で走らせたのに、保存できなかったとき（応答の persist_error）。計算した結果は出すが、保存済みの
// 結果は前回のままなので、保存できたと取り違えないように理由と一緒に出す。M-6 は売り専用の予測（S2）も一緒に
// 保存するので、そちらだけ失敗することがある。
function _showPersistError(tabId, d) {
  const note = _resultNote(tabId, 'persist');
  if (!note) return;
  const main = d && d.persist_error;
  const why = main || (d && d.sell_quantile && d.sell_quantile.persist_error);
  const what = main ? '結果' : '売り専用の予測（S2）';
  note.classList.toggle('hidden', !why);
  note.style.borderLeftColor = why ? 'var(--status-bad)' : '';
  note.textContent = why
    ? `${what}を保存できませんでした。下は今回計算した結果で、保存済みの${what}は前回のままです。理由: ${why}` : '';
  if (why) showNotif(`${what}を保存できませんでした`);
}

// M 系が結果から外した「今買えない社」（上場廃止・価格停止）を1行で出す（#806）。
// 黙って消すと「予測できる社が減った」と区別がつかない。
function _showUntradableNote(tabId, d) {
  const note = _resultNote(tabId, 'note');
  if (!note) return;
  const ex = d && d.untradable_excluded;
  const n = ex ? (ex.delisted || 0) + (ex.stale || 0) + (ex.illiquid || 0) + (ex.pro_market || 0) : 0;
  // 財務が外貨建ての社（#1507）は買える社なので、「今買えない」とは分けて数える
  const nForeign = ex ? (ex.foreign_currency || 0) : 0;
  if (!ex || (!n && !nForeign && !ex.fallback)) { note.classList.add('hidden'); note.textContent = ''; return; }
  if (ex.fallback) {
    note.style.borderLeftColor = 'var(--status-warn)';
    note.textContent = `今買える社が1社も残らないため、上場廃止・価格停止・値付きなし・TOKYO PRO Market・財務が外貨建ての社（${n + nForeign} 社）も含めて全社を表示しています。`
      + '価格収集が止まっていないか確認してください。';
  } else {
    note.style.borderLeftColor = '';
    const gone = n ? `今買えない ${n} 社（上場廃止 ${ex.delisted || 0} 社・価格停止 ${ex.stale || 0} 社・値付きなし ${ex.illiquid || 0} 社・TOKYO PRO Market ${ex.pro_market || 0} 社）を結果から外しました。`
      + '株価が止まった日の予測は、今の社と順位を比べられないためです（予測値の保存と他の画面には影響しません）。' : '';
    const foreign = nForeign ? `財務を外貨で報告する ${nForeign} 社を結果から外しました。円の株価と単位が合わず、予測が正しくないためです。` : '';
    note.textContent = gone + foreign;
  }
  note.classList.remove('hidden');
}

// heavy プラグインの進捗 SSE を開き、閉じるための関数を返す（Issue #545）。
// heavy は分〜十数分かかるため、完了まで沈黙すると「走っている」と「死んだ」を
// 利用者が区別できない。**経過時間ではなくステップ名と処理済み件数**を出す
// （heartbeat は生存を示すが進行を示さない・#504 の実測）。
function _startPluginProgress(pluginName, tabId) {
  const wrap = document.getElementById(`dynprogress-${tabId}`);
  if (!wrap) return null;
  const label  = document.getElementById(`dynprogress-label-${tabId}`);
  const count  = document.getElementById(`dynprogress-count-${tabId}`);
  const fill   = document.getElementById(`dynprogress-fill-${tabId}`);
  const logBox = document.getElementById(`dynprogress-log-${tabId}`);
  wrap.classList.remove('hidden');
  logBox.innerHTML = '';
  label.textContent = '実行中...';
  count.textContent = '';
  fill.style.width = '0%';
  const cancelBtn = _cancelButtonFor(wrap, pluginName, tabId);
  const hideCancel = () => cancelBtn.classList.add('hidden');

  const es = new EventSource(apiBase() + `/api/plugins/${encodeURIComponent(pluginName)}/progress`);
  es.onmessage = (ev) => {
    let d;
    try { d = JSON.parse(ev.data); } catch(_) { return; }
    if (d.total > 0) {
      fill.style.width = Math.min(100, Math.round(d.progress / d.total * 100)) + '%';
      count.textContent = `${d.progress} / ${d.total}`;
    }
    for (const msg of (d.new_logs || [])) {
      const line = document.createElement('div');
      line.className = 'log-entry' + (msg.startsWith('[エラー]') ? ' error' : '');
      line.textContent = msg;
      logBox.appendChild(line);
      label.textContent = msg;
    }
    logBox.scrollTop = logBox.scrollHeight;
    // サーバは running=false を終端として1件配ってから閉じる。閉じられたままにすると
    // EventSource が自動再接続を繰り返すので、こちらから明示的に切る。
    if (!d.running) { es.close(); hideCancel(); }
  };
  es.onerror = () => es.close();
  // POST が返った瞬間に閉じると、サーバが最後に積んだ1行（「取消しました」「[エラー] …」）が
  // 次の配信（1秒間隔）に乗る前に切れる。終端（running=false）を受けたら上で閉じるので、
  // ここは受け損ねたときの上限だけ置く。
  return () => { hideCancel(); setTimeout(() => es.close(), 2000); };
}

// 進捗の見出し行に取消ボタンを置く（#849）。静的タブの進捗ボックスは analysis.html に
// 手書きで複数あるので、ボタンは各所へ書かずここで1回だけ作る。
function _cancelButtonFor(wrap, pluginName, tabId) {
  let btn = document.getElementById(`dynprogress-cancel-${tabId}`);
  if (!btn) {
    btn = document.createElement('button');
    btn.type = 'button';
    btn.id = `dynprogress-cancel-${tabId}`;
    btn.className = 'btn btn-secondary btn-sm';
    btn.dataset.click = 'cancelHeavyRun';
    btn.title = '保存を始める前なら止められます。保存済みの結果は前回のまま残ります';
    wrap.firstElementChild.appendChild(btn);
  }
  btn.dataset.arg = pluginName;
  btn.textContent = '取消';
  btn.disabled = false;
  btn.classList.remove('hidden');
  return btn;
}

// 取消を求める（協調型・#849）。止まるのは計算が次に進捗を送ったときで、すぐではない。
// 保存を始めた後は受け付けられない（業種ごとに保存する sector_ols は途中で止めると新旧が混ざる）。
async function cancelHeavyRun(pluginName) {
  const btn = this instanceof HTMLElement ? this : null;
  if (btn) { btn.disabled = true; btn.textContent = '取消を送信中...'; }
  let d;
  try {
    d = await apiFetch(`/api/plugins/${encodeURIComponent(pluginName)}/cancel`, {method:'POST', body:'{}'});
  } catch (e) {
    showNotif(`取消を送れませんでした: ${_errDetail(e)}`);
    if (btn) { btn.disabled = false; btn.textContent = '取消'; }
    return;
  }
  if (!d) return;
  if (d.accepted) { if (btn) btn.textContent = '取消待ち（次の区切りで止まります）'; return; }
  showNotif(d.message, 'info');
  if (btn) btn.textContent = d.saving ? '保存中（取消できません）' : '取消';
}

// 実行の 409 が「取消した」なのか（routers/analysis.py::CANCELLED_MESSAGE）。取消は失敗では
// ないので、赤いエラーではなく情報として出す。
function _isCancelled(msg) { return typeof msg === 'string' && msg.startsWith('取消しました'); }
function _notifyRunFailure(prefix, e) {
  const msg = _errDetail(e);
  if (_isCancelled(msg)) showNotif(msg, 'info');
  else showNotif(prefix + msg);
}

// 結果レンダラ登録制: 動的タブ（プラグイン runner）の結果描画を plugin名 → 描画関数で対応付ける。
// 未登録のプラグインは _renderGenericResult（results 表 or JSON）にフォールバック。
const RESULT_RENDERERS = {
  'sector_ols':        renderSectorOls,
  'macro_risk_return': renderMacroRiskReturn,
  'macro_gbdt':        renderMacroGbdt,
  'macro_enet':        renderMacroEnet,
  'macro_transformer': renderMacroTransformer,
  'macro_dlm':         renderMacroDlm,
  // M-4 は退役（hidden=True・ADR-0044）でサイドバーにタブが生えないため、現状このレンダラは
  // 使われない。復帰時に書き直さずに済むよう残す（退役は削除ではない）。
  'macro_ensemble':    renderMacroEnsemble,
};

// M-4 専用レンダラ: 統合重み + 同一共通域での M-4 vs 基底の判定サマリ + 上位N件の結果表。
// 汎用 _renderGenericResult だと全社(数千行)のDOMを吐き判定サマリも出ないため専用化(#378)。
function renderMacroEnsemble(d) {
  const oof = d.oof_backtest || {};
  const base = d.base_oof_backtest || {};
  const num = (v, digits=4) => (v == null ? '-' : Number(v).toFixed(digits));
  const ric = o => num(o && o.rank_ic ? o.rank_ic.mean : null);
  const ls  = o => num(o ? o.long_short_spread : null);
  const w = d.weights || {};
  // 基底は d.base_models（サーバの BASE_MODELS）に従う。基底が増えても表が追従するよう動的生成。
  const BASE_LABELS = { macro_risk_return: 'M-1', macro_gbdt: 'M-2', macro_dlm: 'M-3', macro_enet: 'M-6' };
  const bases = d.base_models || Object.keys(w);
  const bLabel = k => BASE_LABELS[k] || k;
  let html = `<div class="info-box" style="margin-bottom:14px">
    統合重み: ${bases.map(k => `${bLabel(k)}=${num(w[k], 3)}`).join(' / ')}（${esc(d.weight_method || '')}）
    ・共通OOFペア ${d.n_common_pairs ?? '-'} 件</div>`;
  html += `<div style="overflow-x:auto;margin-bottom:14px"><table>
    <thead><tr><th>同一共通域での比較（無リークOOF）</th><th>rank-IC</th><th>long-short</th><th>期間数</th></tr></thead><tbody>
    <tr><td><strong>M-4（統合μ̂）</strong></td><td><strong>${ric(oof)}</strong></td><td>${ls(oof)}</td><td>${oof.n_periods ?? '-'}</td></tr>
    ${bases.map(k => `<tr><td>${bLabel(k)} を共通域に制限</td><td>${ric(base[k])}</td><td>${ls(base[k])}</td><td>${(base[k] || {}).n_periods ?? '-'}</td></tr>`).join('')}
    </tbody></table></div>`;
  if ((d.dropped_macro_features_m1 || []).length)
    html += `<div class="info-box" style="border-color:var(--status-warn);margin-bottom:14px">
      ⚠ M-1 レグから全期間欠損のマクロ特徴を自動除外: ${esc(d.dropped_macro_features_m1.join('、'))}</div>`;
  const topN = d.top_n || 30;
  html += `<div class="text-sm" style="color:var(--text-muted);margin-bottom:6px">統合μ̂ 上位 ${topN} 件（全 ${d.n_companies ?? '-'} 社）</div>`;
  html += _renderGenericResult({ ...d, results: (d.results || []).slice(0, topN) });
  return html;
}

// 業種別OLS 専用レンダラ: 自動ドロップ警告 + 業種別R²サマリ + ランキング表（汎用部を再利用）
function renderSectorOls(data) {
  let html = '';
  // 欠損が多く自動ドロップした説明変数の警告
  if (Array.isArray(data.dropped_features) && data.dropped_features.length) {
    html += `<div style="margin-bottom:12px;padding:8px 12px;border-radius:8px;background:color-mix(in srgb, var(--status-warn) 8%, transparent);font-size:12px;color:var(--status-warn-text)">
      欠損が多いため自動除外した説明変数（${data.dropped_features.length}件）:
      ${data.dropped_features.map(f => `${esc(f.label)}（NULL ${Number(f.missing_rate)}% / ${Number(f.missing)}社）`).join('、')}
    </div>`;
  }
  // 採用列の空欄で回帰から外した会社（補完しない・#905）。連結の値が無い列（US-GAAP の営業利益・
  // IFRS の売上総利益など）が典型。前回までの乖離率は消したので、画面にも推奨にも出ない
  if (Number(data.n_excluded_missing) > 0) {
    const byCol = (data.excluded_by_feature || [])
      .map(f => `${esc(f.label)} ${Number(f.missing)}社`).join('・');
    html += `<div style="margin-bottom:12px;padding:8px 12px;border-radius:8px;background:color-mix(in srgb, var(--status-warn) 8%, transparent);font-size:12px;color:var(--status-warn-text)">
      説明変数が空欄のため回帰から外した会社: ${Number(data.n_excluded_missing)}社（${byCol}）。
      推測で埋めずに外しています。前回までの乖離率 ${Number(data.n_removed_stale || 0)}件を消しました。
    </div>`;
  }
  // 業種内欠損で外した説明変数の要約（業種ごとに採用列が違うことを明示・#434）
  if (Number(data.n_sectors_with_dropped_features) > 0) {
    html += `<div class="info-box" style="margin-bottom:12px">
      業種内の欠損が多く、その業種の回帰からのみ外した説明変数（${Number(data.n_sectors_with_dropped_features)}業種）。
      業種ごとに別の β を推定するモデルのため、採用列も業種別になります（例: 銀行業に売上総利益は存在しない）。
    </div>`;
  }
  // sector_stats サマリーを先に描画
  if (Array.isArray(data.sector_stats) && data.sector_stats.length) {
    html += `<div style="margin-bottom:16px">
      <div style="font-size:12px;color:var(--accent-text);font-weight:600;margin-bottom:6px">
        業種別 R² サマリー（${Number(data.n_sectors||0)}業種 / ${Number(data.n_total||0)}社 / スキップ ${Number(data.n_skipped_sectors||0)}業種）
      </div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>業種</th><th>社数</th><th>R²</th><th>調整済みR²</th><th>業種内で除外した説明変数</th></tr></thead>
        <tbody>${data.sector_stats.map(s => `<tr>
          <td>${esc(s.industry)}</td><td>${Number(s.n)}</td>
          <td class="${s.r2 > 0.3 ? 'text-green' : s.r2 >= 0 ? '' : 'text-red'}">${Number(s.r2)}</td>
          <td>${Number(s.adj_r2)}</td>
          <td style="font-size:11px;color:var(--text-muted)">${
            (s.dropped_features || []).length
              ? esc(s.dropped_features.map(d => `${d.label}（${Number(d.missing_rate)}%）`).join('、'))
              : '—'
          }</td>
        </tr>`).join('')}</tbody>
      </table></div>
    </div>`;
  }
  return html + _renderGenericResult(data);
}

// 線形回帰（M-1）専用レンダラ: CV指標 + バブルチャート + ランキング表
// M-1 リスク-リターン可視化。サーバーは全社の raw 値（mu_raw/r1/r2/r3）を返し、
// 効用 U・パレート・並べ替え・top_n は λ／リスク軸に依存する後処理として
// クライアント側で算出する（軸切替・λ調整は再計算なしで即時反映）。
const MRR_AXIS_LABELS = {
  r2:      'R2 実現ボラティリティ',
  r_macro: 'R_macro マクロ起因リスク',
  r1:      'R1 予測不確実性',   // 軸選択肢から除外（応答に載るだけで、画面では使わない）
  r3:      'R3 モデル信頼性',   // 軸選択肢から除外（足切りゲートに降格）
};
// 係数バー用: 特徴量コード → 表示ラベル（既知のものだけ。未知はコードのまま表示）。
const MRR_FEAT_LABELS = {
  per: 'PER', pbr: 'PBR', div_yield: '配当利回り', roe: 'ROE', roa: 'ROA',
  op_margin: '営業利益率', net_margin: '純利益率', asset_turnover: '総資産回転率',
  equity_ratio: '自己資本比率', de_ratio: 'D/E', nc_ratio: 'ネットキャッシュ比率',
  cf_ratio: '営業CF/売上', eps_growth: 'EPS成長率', op_growth: '営業利益成長率', rev_growth: '売上成長率',
  rd_intensity: 'R&D集約度', da_intensity: 'D&A集約度',
  z_op_margin: '営業利益率Z', z_roe: 'ROE Z', z_cf_ratio: 'CF比率Z',
  macro_usdjpy_yoy: 'USD/JPY(YoY)', macro_eurjpy_yoy: 'EUR/JPY(YoY)', macro_dxy_yoy: 'ドル指数(YoY)',
  macro_sp500_yoy: 'S&P500(YoY)', macro_us5y_zscore: '米5年金利(Z)', macro_us10y_zscore: '米10年金利(Z)',
  macro_us30y_zscore: '米30年金利(Z)', macro_nikkei225_yoy: '日経225(YoY)', macro_vix_zscore: 'VIX(Z)',
  macro_wti_yoy: 'WTI原油(YoY)', macro_gold_yoy: '金(YoY)',
  momentum_12m1: 'モメンタム(12-1)',
};
// 種別 → 色（財務/マクロ/交差項/テクニカル）。
const MRR_COEF_COLOR_TOKENS = { fin: '--status-info', macro: '--status-warn-text', cross: '--accent-text', tech: '--status-good' };
const MRR_COEF_COLORS = new Proxy({}, { get: (_, t) => { const v = MRR_COEF_COLOR_TOKENS[t]; return v && v.startsWith('--') ? `var(${v})` : v; } });
const MRR_COEF_TYPE_LABELS = { fin: '財務', macro: 'マクロ', cross: '交差項', tech: 'テクニカル' };
let _mrrChart = null;
let _mrrData  = null;
let _mrrPaintTimer = null;

// #273: r_macro（macro_beta 推論バッチ／DLM自前計算）が全社 null で使えない場合の
// 共通メッセージ。「結果がありません」だけでは理由不明になるため軸別に理由を明示する。
function _riskAxisEmptyMessage(axis) {
  return axis === 'r_macro'
    ? 'R_macro（マクロ起因リスク）データが利用できません。macro_beta推論バッチが未実行か、算出に十分なデータが蓄積されていない可能性があります。実現ボラ「R2」でご確認ください。'
    : '結果がありません（選択リスク軸の値が揃う銘柄がありません）';
}
// risk_axis セレクトの「R_macro」選択肢を availability に応じて無効化する（M-1/M-2 共用）。
// 無効化時に現在の選択が r_macro なら r2 へ戻す（後続の recompute が正しい軸を読めるよう
// この関数は recompute より前に呼ぶこと）。
function _updateRiskAxisOption(tabId, available) {
  const sel = document.getElementById(`param-${tabId}-risk_axis`);
  if (!sel) return;
  const opt = [...sel.options].find(o => o.value === 'r_macro');
  if (!opt) return;
  opt.disabled = !available;
  opt.title = available ? '' : 'macro_beta推論バッチ未実行のため選択できません';
  if (!available && sel.value === 'r_macro') sel.value = 'r2';
}
// キャンバスの親コンテナに「データなし」メッセージ用の兄弟要素を用意し表示/非表示を切替える
// （canvas 要素自体は破棄しない＝データ復活時に再度 Chart.js から参照できるようにする）。
function _toggleChartEmpty(canvas, axis) {
  if (!canvas) return;
  const host = canvas.parentElement;
  if (!host) return;
  let msg = host.querySelector('.chart-empty-msg');
  if (!msg) {
    msg = document.createElement('div');
    msg.className = 'chart-empty-msg text-sm';
    msg.style.cssText = 'padding:20px;text-align:center;color:var(--text-secondary)';
    host.appendChild(msg);
  }
  msg.textContent = _riskAxisEmptyMessage(axis);
  msg.classList.remove('hidden');
  canvas.classList.add('hidden');
  const note = host.querySelector('.chart-clip-note');
  if (note) note.textContent = '';
}
function _hideChartEmpty(canvas) {
  if (!canvas) return;
  const host = canvas.parentElement;
  const msg = host && host.querySelector('.chart-empty-msg');
  if (msg) msg.classList.add('hidden');
  canvas.classList.remove('hidden');
}

function renderMacroRiskReturn(data) {
  _mrrData = data;
  _updateRiskAxisOption('macro_risk_return', data.r_macro_available !== false);
  _mrrPaintCv(data);                          // CV 指標（リスク軸に非依存・1回）
  const v = _mrrRecompute();
  setTimeout(() => _mrrPaintChart(v), 0);     // チャートは content 注入後に描画
  return _mrrTableHTML(v);
}

// フォームの λ／リスク軸／表示件数／R3 ゲートを読む（未設定はサーバー echo をシード）。
const _MRR_VALID_AXES = ['r2', 'r_macro'];
function _mrrReadParams() {
  const g = (id) => document.getElementById('param-macro_risk_return-' + id);
  const d = _mrrData || {};
  const lamEl = g('lambda_risk'), axEl = g('risk_axis'), tnEl = g('top_n'), gEl = g('r3_gate');
  const lambda = (lamEl && lamEl.value !== '') ? parseFloat(lamEl.value) : (d.lambda_risk ?? 0.0);
  const axis = _MRR_VALID_AXES.includes(axEl && axEl.value)
    ? axEl.value
    : (_MRR_VALID_AXES.includes(d.risk_axis) ? d.risk_axis : 'r2');
  const topN = (tnEl && tnEl.value !== '') ? Math.max(1, Math.round(parseFloat(tnEl.value))) : (d.top_n ?? 30);
  const r3Gate = (gEl && gEl.value !== '') ? parseFloat(gEl.value) : (d.r3_gate ?? 0.0);
  return { lambda, axis, topN, r3Gate };
}

// 効率的フロンティア（最小リスク x・最大リターン y）の非劣解集合を O(n log n) で算出。
function _mrrParetoSet(items, axisKey) {
  const arr = items.map(it => ({ c: it.edinet_code, x: it[axisKey], y: it.mu_raw }))
    .sort((a, b) => (a.x === b.x ? b.y - a.y : a.x - b.x));
  const set = new Set();
  let bestY = -Infinity;
  for (const p of arr) { if (p.y > bestY) { set.add(p.c); bestY = p.y; } }
  return set;
}

// 非効率的フロンティア（最大リスク x・最小リターン y）の反Pareto集合を O(n log n) で算出。
// B が A を支配 ⟺ x_B ≥ x_A かつ y_B ≤ y_A。x 降順に走査し y 新最小点を集合に追加。
function _mrrAntiParetoSet(items, axisKey) {
  const arr = items.map(it => ({ c: it.edinet_code, x: it[axisKey], y: it.mu_raw }))
    .sort((a, b) => (a.x === b.x ? a.y - b.y : a.x - b.x));
  const set = new Set();
  let worstY = Infinity;
  for (let i = arr.length - 1; i >= 0; i--) {
    const p = arr[i];
    if (p.y < worstY) { set.add(p.c); worstY = p.y; }
  }
  return set;
}

// 全社 raw 値から、選択 λ／軸・R3 ゲートで U・D・パレートを算出し U 降順に並べた view を返す。
function _mrrRecompute() {
  const { lambda, axis, topN, r3Gate } = _mrrReadParams();
  const items = (_mrrData && _mrrData.results ? _mrrData.results : [])
    .filter(r => r[axis] != null && r.mu_raw != null)
    .filter(r => r3Gate <= 0 || r.r3 == null || r.r3 <= r3Gate)
    .map(r => ({ ...r, _u: r.mu_raw - lambda * r[axis], _d: lambda * r[axis] - r.mu_raw }));
  const paretoSet = _mrrParetoSet(items, axis);
  const antiParetoSet = _mrrAntiParetoSet(items, axis);
  items.forEach(it => {
    it._pareto = paretoSet.has(it.edinet_code);
    it._anti_pareto = antiParetoSet.has(it.edinet_code);
  });
  items.sort((a, b) => b._u - a._u);
  return { axis, lambda, topN, r3Gate, all: items, top: items.slice(0, topN) };
}

// 配列の分位点（0..1）。空なら null。少数点でも端に丸めず線形補間で安定させる。
function _mrrPctl(vals, q) {
  const xs = vals.filter(v => v != null).sort((a, b) => a - b);
  if (!xs.length) return null;
  const pos = (xs.length - 1) * q;
  const lo = Math.floor(pos), hi = Math.ceil(pos);
  return lo === hi ? xs[lo] : xs[lo] + (xs[hi] - xs[lo]) * (pos - lo);
}

// 描画用の軸範囲 [p1, p99]（＋わずかな余白）。データ過少銘柄の外れ値（過大ボラ・
// 過大μ）で軸が引き伸ばされ全点が隅へ潰れるのを防ぐ。範囲外の<2%は端へクランプし、
// 三角マーカーで「軸外れ値の境界表示」だと視覚区別する（_mrrGeom）。
function _mrrAxisRange(pts, key) {
  const vals = pts.map(p => p[key]).filter(v => v != null);
  if (vals.length < 5) return {};
  const lo = _mrrPctl(vals, 0.01), hi = _mrrPctl(vals, 0.99);
  if (lo == null || hi == null || hi <= lo) return {};
  const pad = (hi - lo) * 0.05;
  return { min: lo - pad, max: hi + pad };
}

// ── 散布図の軸外れ値表示ヘルパー（M-1/M-2/M-3 バブルチャート共用） ──────────────

// 対数X軸用の範囲: 下限=正値の p0.5（log(0) 回避＋極小外れ値での引き伸ばし防止）、
// 上限=真の最大値×1.05。対数圧縮により上側はクランプ不要＝全点を範囲内へ収められる。
// 正値が5点未満なら {} を返し、呼び出し側は線形軸へフォールバックする。
function _mrrLogAxisRange(pts, key) {
  const vals = pts.map(p => p[key]).filter(v => v != null && v > 0);
  if (vals.length < 5) return {};
  const lo = _mrrPctl(vals, 0.005);
  const hi = Math.max(...vals);
  return (lo == null || lo <= 0 || hi <= lo) ? {} : { min: lo, max: hi * 1.05 };
}

// 散布点の描画座標＋クランプ方向を算出する。線形時は x,y とも軸範囲へクランプ
//（外れ値は端に境界表示）、対数X時は x は下限フロアのみ（上側は全域が範囲内）。
// クランプ点は三角マーカーにし、はみ出た方向へ回転させて軸外れ値だと視覚区別する。
// yKey は縦軸の値（既定 mu_raw。M-6 は相対 μ̂ の mu_rel・#807）。
function _mrrGeom(pts, xKey, xRange, yRange, logX, yKey = 'mu_raw') {
  const clamp = (val, R) => (R.min == null || val == null) ? val : Math.min(R.max, Math.max(R.min, val));
  let outCount = 0;
  const geo = pts.map(p => {
    const rx = p[xKey], ry = p[yKey];
    let x, cx = 0;
    if (logX) {
      x = (xRange.min != null && rx < xRange.min) ? ((cx = -1), xRange.min) : rx;
    } else {
      x = clamp(rx, xRange);
      cx = x > rx ? -1 : x < rx ? 1 : 0;      // -1=下限クランプ / +1=上限クランプ
    }
    const y = clamp(ry, yRange);
    const cy = y > ry ? -1 : y < ry ? 1 : 0;
    const clip = cx !== 0 || cy !== 0;
    if (clip) outCount++;
    return { x, y, cx, cy, clip };
  });
  return {
    geo, outCount,
    styles: geo.map(g => (g.clip ? 'triangle' : 'circle')),
    // Chart.js の rotation は時計回り度数（三角は 0°で上向き）。atan2(cx, cy) で
    // 右=90°/下=180°/左=-90°/斜め=45°等、クランプされた方向を指す。
    rots: geo.map(g => (g.clip ? Math.atan2(g.cx, g.cy) * 180 / Math.PI : 0)),
  };
}

// フロンティア線用の座標: クランプしない実値（クランプすると端で線が垂直に立つ偽形状に
// なるため）。軸範囲外へ出る区間はデータセットの clip:0 で chartArea 端において切断され、
// 実際の方向へ「抜けて消える」表現になる。対数X時のみ log(0) 回避の下限フロアを掛ける。
function _mrrLineXY(p, xKey, xRange, logX, yKey = 'mu_raw') {
  const x = (logX && xRange.min != null) ? Math.max(p[xKey], xRange.min) : p[xKey];
  return { x, y: p[yKey] };
}

// チャート右上に「軸外れ N点」の注記をオーバーレイ表示（0点なら消す）。
function _mrrClipNote(canvas, outCount) {
  const host = canvas.parentElement;
  if (!host) return;
  let el = host.querySelector('.chart-clip-note');
  if (!el) {
    el = document.createElement('div');
    el.className = 'chart-clip-note';
    el.style.cssText = 'position:absolute;top:2px;right:8px;font-size:11px;color:var(--text-muted);pointer-events:none;text-align:right';
    host.appendChild(el);
  }
  el.textContent = outCount > 0 ? `▲ ${outCount}点 = 軸範囲外（端に境界表示・実値はツールチップ参照）` : '';
}

// 対数X軸トグルの状態と切替 UI。表示のみの切替（効用計算・モデル実行に不関与）で、
// id は param-* 形式でないためサーバーへ送られない。M-2/M-6/M-3 は結果 HTML ごとチェック
// ボックスを再注入するため、状態を保持して checked を復元する（M-2/M-6 は共通ビューが持つ）。
let _mrrLogX = false, _dlmLogX = false;
function _logToggleHTML(id, checked) {
  return `<div style="display:flex;justify-content:flex-end;margin-bottom:2px">
    <label style="font-size:11px;color:var(--text-secondary);display:inline-flex;align-items:center;gap:5px;cursor:pointer">
      <input type="checkbox" id="${id}"${checked ? ' checked' : ''}>対数X軸（裾の外れ値を圧縮表示）
    </label></div>`;
}
document.addEventListener('change', (e) => {
  const id = e.target && e.target.id;
  if (id === 'mrr-log-x')      { _mrrLogX = e.target.checked; if (_mrrData) _mrrPaintChart(_mrrRecompute()); }
  else if (id === 'dlm-log-x') { _dlmLogX = e.target.checked; if (_dlmData) _dlmPaintBubbleChart(_dlmRecompute()); }
  else {
    const view = Object.values(_RR_VIEWS).find(w => id === `${w.cfg.prefix}-log-x`);
    if (view) { view.logX = e.target.checked; if (view.data) _rrPaintChart(view, _rrRecompute(view)); }
  }
});

// 効用 U → 色（スレート→紫の濃淡）。高 U ほど紫が濃い。
function _mrrUColor(u, uMin, uMax, alpha) {
  const t = uMax > uMin ? (u - uMin) / (uMax - uMin) : 0.5;
  const r = Math.round(100 + (167 - 100) * t);
  const g = Math.round(116 + (139 - 116) * t);
  const b = Math.round(139 + (250 - 139) * t);
  return `rgba(${r},${g},${b},${alpha})`;
}

// 負の効用 D → 色（オレンジ→赤の濃淡）。高 D（売り信号強）ほど赤が濃い。
function _mrrDColor(d, dMin, dMax, alpha) {
  const t = dMax > dMin ? Math.min(1, Math.max(0, (d - dMin) / (dMax - dMin))) : 0.5;
  const r = Math.round(251 + (239 - 251) * t);  // 251 → 239
  const g = Math.round(146 + (68  - 146) * t);  // 146 → 68
  const b = Math.round(60  + (68  - 60 ) * t);  // 60  → 68
  return `rgba(${r},${g},${b},${alpha})`;
}

// アウトオブサンプル検証（OOF）: μ̂ が将来リターンを順序付けるか（無リーク・再学習なし・#272）。
// M-1・M-2・M-6 が共有し、M-3 の _dlmOofHTML と同じ描画（同一指標でモデル横並び比較可能）。
function _mrrOofHTML(data) {
  const oof = data.oof_backtest || {};
  const qr  = oof.quantile_returns || [];
  const ic  = oof.rank_ic || {};
  const hasOof = qr.length > 0;
  return `
  <div style="padding:12px 16px;background:var(--bg-sunken);border-radius:8px;border:1px solid var(--border-muted)">
    <div style="font-size:12px;color:var(--accent-text);font-weight:600;margin-bottom:4px">
      アウトオブサンプル検証（OOF）— μ̂ が将来リターンを順序付けるか（無リーク walk-forward 予測）
    </div>
    <div style="font-size:11px;color:var(--text-muted);margin-bottom:10px">
      既存「バックテスト」(/api/backtest) とは別物。再学習なし・各期で μ̂ を横断${oof.n_quantiles||5}分位し実現52週リターンを集計。
    </div>
    ${hasOof ? `
    <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:12px">
      <div style="padding:8px;background:var(--bg-sunken);border-radius:6px">
        <div style="font-size:11px;color:var(--text-muted)">rank-IC（Spearman 平均±std）</div>
        <div style="font-size:15px;font-weight:700;color:${(ic.mean||0)>0?'var(--val-up-text)':'var(--val-down-text)'}">${ic.mean!=null?ic.mean.toFixed(3):'-'}<span style="font-size:11px;color:var(--text-muted)"> ±${ic.std!=null?ic.std.toFixed(3):'-'}</span></div>
        <div style="font-size:11px;color:var(--text-muted)">${ic.n||0} fold</div>
      </div>
      <div style="padding:8px;background:var(--bg-sunken);border-radius:6px">
        <div style="font-size:11px;color:var(--text-muted)">ロングショート spread（top−bottom）</div>
        <div style="font-size:15px;font-weight:700;color:${(oof.long_short_spread||0)>0?'var(--val-up-text)':'var(--val-down-text)'}">${oof.long_short_spread!=null?(oof.long_short_spread*100).toFixed(2)+'%':'-'}</div>
      </div>
      <div style="padding:8px;background:var(--bg-sunken);border-radius:6px">
        <div style="font-size:11px;color:var(--text-muted)">hit-rate（top&gt;bottom の期）</div>
        <div style="font-size:15px;font-weight:700;color:var(--accent-text)">${oof.hit_rate!=null?(oof.hit_rate*100).toFixed(0)+'%':'-'}</div>
        <div style="font-size:11px;color:var(--text-muted)">${oof.n_periods_quantile||0} 期</div>
      </div>
    </div>
    <div style="font-size:11px;color:var(--text-secondary);margin-bottom:6px">分位別 平均実現リターン（左=最低 μ̂ → 右=最高 μ̂・52週先・期間平均）</div>
    <div style="display:flex;align-items:flex-end;gap:6px;height:92px">
      ${(() => {
        const mx = Math.max(...qr.map(Math.abs), 1e-9);
        return qr.map((v, i) => {
          const h = Math.round(Math.abs(v) / mx * 70) + 2;
          const col = v >= 0 ? 'var(--val-up-text)' : 'var(--val-down-text)';
          return `<div style="flex:1;display:flex;flex-direction:column;align-items:center;justify-content:flex-end;height:100%">
            <div style="font-size:11px;color:${col}">${(v*100).toFixed(1)}%</div>
            <div style="width:100%;height:${h}px;background:${col};border-radius:3px 3px 0 0"></div>
            <div style="font-size:11px;color:var(--text-muted);margin-top:2px">Q${i+1}</div>
          </div>`;
        }).join('');
      })()}
    </div>` : `<div style="font-size:11px;color:var(--text-muted)">OOF サンプルが期内 ${(oof.n_quantiles||5)*2} 銘柄未満のため分位を表示できません（データ蓄積後に再実行）。rank-IC は ${ic.n||0} fold で算出。</div>`}
    ${_oofTopKHTML(oof, '上位K社の参考指標（μ̂ の順）')}${_mcDisplayOrderingHTML(data.oof_backtest_display)}
  </div>`;
}

// CV 指標パネル（リスク軸に非依存）。
function _mrrPaintCv(data) {
  const cv = data.cv_metrics || {};
  const waiting = document.getElementById('mrr-cv-waiting');
  const cvContent = document.getElementById('mrr-cv-content');
  if (waiting) waiting.classList.add('hidden');
  if (!cvContent) return;
  cvContent.classList.remove('hidden');
  const el = (id) => document.getElementById(id);
  el('mrr-mean-r2').textContent    = cv.mean_r2  != null ? cv.mean_r2.toFixed(3)  : '-';
  el('mrr-mean-rmse').textContent   = cv.mean_rmse != null ? cv.mean_rmse.toFixed(4) : '-';
  el('mrr-n-features').textContent  = (data.selected_features || []).length;
  el('mrr-features-list').textContent = (data.selected_features || []).join('、') || '（なし）';
  _mrrPaintCoefBars(data.feature_coefs || {});
  const folds = cv.folds || [];
  el('mrr-fold-tbody').innerHTML = folds.length
    ? folds.map((f, i) =>
        `<tr><td>${i+1}</td><td>${f.n_train||'-'}</td><td>${f.n_test||'-'}</td>
         <td class="${f.r2>0.3?'text-green':''}">${f.r2!=null?f.r2.toFixed(3):'-'}</td>
         <td>${f.rmse!=null?f.rmse.toFixed(4):'-'}</td></tr>`).join('')
    : '<tr><td colspan="5" style="color:var(--text-muted)">CVフォルドなし（学習月数が不足。株価週次履歴の蓄積を待つ必要があります）</td></tr>';
  const oofEl = el('mrr-oof-content');
  if (oofEl) oofEl.innerHTML = _mrrOofHTML(data);
}

// 特徴量コードを種別分類（交差項 > マクロ > テクニカル > 財務）。
function _mrrCoefType(name) {
  if (name.includes('_x_')) return 'cross';
  if (name.startsWith('macro_')) return 'macro';
  if (name.startsWith('momentum')) return 'tech';
  return 'fin';
}
// 特徴量コードを表示ラベル化。交差項は '_x_' で分割し各要素をラベル化して ' × ' で連結。
function _mrrCoefLabel(name) {
  if (name.includes('_x_')) {
    return name.split('_x_').map(part => MRR_FEAT_LABELS[part] || part).join(' × ');
  }
  return MRR_FEAT_LABELS[name] || name;
}
// 標準化係数の横バー（ゼロ中心・正右/負左）。種別で色分け、|係数| 降順に並べる。
// hostId/legendId を省略すると既定の 'mrr-coef-bars'/'mrr-coef-legend' を使用（M-1 後方互換）。
function _mrrPaintCoefBars(coefs, hostId, legendId) {
  const host = document.getElementById(hostId || 'mrr-coef-bars');
  const legend = document.getElementById(legendId || 'mrr-coef-legend');
  if (!host) return;
  const entries = Object.entries(coefs).sort((a, b) => Math.abs(b[1]) - Math.abs(a[1]));
  if (!entries.length) { host.innerHTML = '<span style="color:var(--text-muted);font-size:12px">（係数なし）</span>'; if (legend) legend.innerHTML = ''; return; }
  const maxAbs = Math.max(...entries.map(([, v]) => Math.abs(v))) || 1;
  // 凡例（出現した種別のみ）
  if (legend) {
    const used = [...new Set(entries.map(([n]) => _mrrCoefType(n)))];
    legend.innerHTML = used.map(t =>
      `<span style="display:inline-flex;align-items:center;gap:4px"><span style="width:10px;height:10px;border-radius:3px;background:${MRR_COEF_COLORS[t]};display:inline-block"></span>${MRR_COEF_TYPE_LABELS[t]}</span>`
    ).join('');
  }
  host.innerHTML = entries.map(([name, v]) => {
    const t = _mrrCoefType(name);
    const color = MRR_COEF_COLORS[t];
    const w = (Math.abs(v) / maxAbs) * 50;           // 片側 0–50%
    const pos = v >= 0;
    const bar = pos
      ? `<div style="position:absolute;left:50%;width:${w}%;height:14px;background:${color};border-radius:0 3px 3px 0"></div>`
      : `<div style="position:absolute;right:50%;width:${w}%;height:14px;background:${color};border-radius:3px 0 0 3px"></div>`;
    return `<div style="display:flex;align-items:center;gap:8px;margin-bottom:3px">
        <div style="width:190px;flex:none;font-size:11px;color:var(--text-body);text-align:right;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${name}">${_mrrCoefLabel(name)}</div>
        <div style="position:relative;flex:1;height:14px;background:var(--border-subtle);border-radius:3px">
          <div style="position:absolute;left:50%;top:-2px;bottom:-2px;width:1px;background:var(--text-muted)"></div>${bar}
        </div>
        <div style="width:54px;flex:none;font-size:11px;color:${pos?'var(--val-up-text)':'var(--val-down-text)'};text-align:left">${pos?'+':''}${v.toFixed(3)}</div>
      </div>`;
  }).join('');
}

// バブルチャート: x=選択リスク軸 / y=μ_raw / 色=効用U / 枠線・線=パレート。
// 散布図は全社（リスク-リターンの全体像）を描き、効用上位 top_n を少し大きく濃く強調する。
// 「Uで絞った上位N」だけを描くとリスク方向に潰れるため、母集団を描いてフロンティアを見せる。
// 径は固定（R1 はほぼ一定で径エンコードが無意味なため）。
function _mrrPaintChart(v) {
  _keepRepaint('mrr', () => _mrrPaintChart(v));
  const chartCard = document.getElementById('mrr-chart-card');
  const canvas = document.getElementById('chart-mrr-bubble');
  if (!chartCard || !canvas || !window.Chart) return;
  if (_mrrChart) { _mrrChart.destroy(); _mrrChart = null; }
  const pts = v.all;
  if (!pts.length) { chartCard.classList.add('hidden'); return; }
  chartCard.classList.remove('hidden');
  const axisKey = v.axis;
  const topSet = new Set(v.top.map(p => p.edinet_code));
  const us = pts.map(p => p._u);
  const uMin = Math.min(...us), uMax = Math.max(...us);
  // 軸範囲: 線形時は [p1,p99] 固定（外れ値で潰れない）。対数X時は下限フロアのみで全域表示。
  const logRange = _mrrLogX ? _mrrLogAxisRange(pts, axisKey) : {};
  const useLogX = logRange.min != null;
  const xRange = useLogX ? logRange : _mrrAxisRange(pts, axisKey);
  const yRange = _mrrAxisRange(pts, 'mu_raw');
  // 散布点は範囲へクランプして端に境界表示し、三角マーカーで軸外れ値だと視覚区別する。
  const G = _mrrGeom(pts, axisKey, xRange, yRange, useLogX);
  // D 範囲（反Pareto点のみで算出・着色用）。
  const dsVals = pts.filter(p => p._anti_pareto).map(p => p._d);
  const dMin = dsVals.length ? Math.min(...dsVals) : 0;
  const dMax = dsVals.length && Math.max(...dsVals) > dMin ? Math.max(...dsVals) : dMin + 1;
  // サイズは固定（R1 はほぼ一定で径エンコードが退化するため）。全社の雲が見えるよう
  // 背景点も視認可能な大きさ・不透明度にし、上位 top_n とパレートを少し大きく強調する。
  const bubble = pts.map((p, i) => ({
    x: G.geo[i].x, y: G.geo[i].y,
    r: (p._pareto || p._anti_pareto) ? 6 : (topSet.has(p.edinet_code) ? 5 : 3),
    _p: p, _top: topSet.has(p.edinet_code), _clip: G.geo[i].clip,
  }));
  // 反Pareto点はオレンジ→赤グラデーション（D 値）、それ以外は紫（U 値）。
  const bg = pts.map(p =>
    p._anti_pareto
      ? _mrrDColor(p._d, dMin, dMax, topSet.has(p.edinet_code) ? 0.85 : 0.6)
      : _mrrUColor(p._u, uMin, uMax, topSet.has(p.edinet_code) ? 0.9 : 0.55)
  );
  const bc = pts.map(p =>
    p._pareto      ? cssVar('--val-up-text') :
    p._anti_pareto ? cssVar('--val-down-text') :
    topSet.has(p.edinet_code) ? cssVarAlpha('--text', 0.9) : cssVarAlpha('--text-secondary', 0.4)
  );
  const bw = pts.map(p => (p._pareto || p._anti_pareto) ? 2.5 : (topSet.has(p.edinet_code) ? 1.2 : 0.5));
  const front = pts.filter(p => p._pareto)
    .map(p => _mrrLineXY(p, axisKey, xRange, useLogX))
    .sort((a, b) => a.x - b.x);
  const antifront = pts.filter(p => p._anti_pareto)
    .map(p => _mrrLineXY(p, axisKey, xRange, useLogX))
    .sort((a, b) => a.x - b.x);
  _mrrChart = new Chart(canvas, {
    data: { datasets: [
      { type: 'line', label: '効率的フロンティア（買い）', data: front, clip: 0,
        borderColor: cssVar('--val-up-text'), borderWidth: 2, pointRadius: 0, fill: false, tension: 0, order: 0 },
      { type: 'line', label: '非効率的フロンティア（売り）', data: antifront, clip: 0,
        borderColor: cssVar('--val-down-text'), borderWidth: 2, borderDash: [6, 3], pointRadius: 0, fill: false, tension: 0, order: 0 },
      { type: 'bubble', label: `銘柄（全${pts.length}社・上位${v.top.length}を強調）`, data: bubble,
        backgroundColor: bg, borderColor: bc, borderWidth: bw, order: 1,
        pointStyle: G.styles, rotation: G.rots },
    ]},
    options: {
      responsive: true, maintainAspectRatio: false,
      plugins: {
        legend: { position: 'top' },
        tooltip: { filter: (ctx) => !ctx.raw || ctx.raw._top !== false || ctx.datasetIndex === 0,
          callbacks: { label: (ctx) => {
          const p = ctx.raw && ctx.raw._p;
          if (!p) return '';
          return [
            p.company_name || p.edinet_code,
            `${MU_HEAD.forecast.label}: ${((p.mu_raw ?? 0) * 100).toFixed(2)}%`,
            `${MRR_AXIS_LABELS[axisKey] || axisKey}: ${(p[axisKey] ?? 0).toFixed(4)}`,
            axisKey !== 'r2' && p.r2 != null ? `R2 ボラ: ${(p.r2 * 100).toFixed(2)}%` : null,
            axisKey !== 'r_macro' && p.r_macro != null ? `R_macro: ${(p.r_macro * 100).toFixed(2)}%` : null,
            `R3 信頼性: ${p.r3 != null ? p.r3.toFixed(4) : '-'}`,
            `U（効用）: ${p._u != null ? p._u.toFixed(4) : '-'}`,
            `D（負効用）: ${p._d != null ? p._d.toFixed(4) : '-'}`,
            ctx.raw._clip ? '▲ 軸範囲外（チャート端に境界表示）' : '',
            p._pareto ? '★ 効率的フロンティア（買い）' : '',
            p._anti_pareto ? '▼ 非効率的フロンティア（売り）' : '',
          ].filter(Boolean);
        }}},
      },
      scales: {
        // 数値スケールを明示。frontier の line データセットがあると Chart.js は x 軸を
        // 既定で category スケールにし、数値 min/max を無視して点を等間隔配置するため
        // （= x がクランプされず外れ値で潰れる主因）。linear / logarithmic を強制する。
        x: { type: useLogX ? 'logarithmic' : 'linear',
             title: { display: true, text: `リスク（${MRR_AXIS_LABELS[axisKey]}）` },
             min: xRange.min, max: xRange.max },
        y: { type: 'linear', title: { display: true, text: `期待リターン（${MU_HEAD.forecast.label}）` },
             min: yRange.min, max: yRange.max },
      },
    },
  });
  _mrrClipNote(canvas, G.outCount);
}

// ランキング表（クライアント算出の U・パレートで描画）。
// 画面の並び（U = μ − λR）を測った結果（#815・ADR-0050 の 2026-10-07 追記）。測ったのは当時の既定の
// λ=1.0 だけ（R は画面と同じ生の値・分母は当時の既定の並び R2・λ=1.0）。R2 の並びは μ だけの並び（λ=0）と
// 有意差なし、R_macro の並びは R2 より rank-IC・売り側スプレッドとも有意に劣後した。
const _MRR_RISK_MEASURED_LAMBDA = 1.0;

function _mrrLambdaNoteHTML(v) {
  if (!(v.lambda > 0)) return '';
  const warn = 'margin-bottom:8px;padding:8px 12px;border-radius:6px;font-size:11px;background:var(--status-warn-bg);color:var(--status-warn-text)';
  if (v.axis === 'r_macro') {
    return `<div style="${warn}">R_macro で並べると、λ=1.0 では順位とその後のリターンの相関（rank-IC）がほぼ 0（+0.015）まで落ち、R2 の並び（当時の既定）より rank-IC・売り側の成績とも有意に劣りました。過去の月にも 2026年に推定した β を当てた、未来情報を含む上限での結果です。</div>`;
  }
  if (v.lambda !== _MRR_RISK_MEASURED_LAMBDA) {
    return `<div style="${warn}">λ=${v.lambda} の並び（U = μ − λR の順）は成績を測っていません（測ったのは λ=${_MRR_RISK_MEASURED_LAMBDA.toFixed(1)} だけ）。既定は λ=0（μ の順）です。</div>`;
  }
  return `<div style="${warn}">R2・λ=1.0 の並びは、全体の順位では μ だけの並び（λ=0・既定）と有意な差がありませんでしたが、上位10社の超過リターンは μ の順より有意に悪くなりました（−21.6%）。リスクを引くぶん上位は低ボラ寄りになります。</div>`;
}

function _mrrTableHTML(v) {
  if (!v.top.length) {
    return `<div class="text-sm" style="padding:20px;text-align:center;color:var(--text-secondary)">${esc(_riskAxisEmptyMessage(v.axis))}</div>`;
  }
  const total = (_mrrData && _mrrData.results ? _mrrData.results.length : v.top.length);
  const header = `<tr><th>順位</th><th>証券コード</th><th>企業名</th><th>業種</th>
    <th>${muHeadCell(MU_HEAD.forecast, '線形回帰の素の予測値（業種平均への収縮なし）。')}</th><th>R2 ボラ</th><th>R_macro</th><th>R3 信頼性</th><th>効用 U</th><th>D（負効用）</th><th>F</th></tr>`;
  const rows = v.top.map((r, i) => {
    const mu = r.mu_raw ?? 0;
    const muClass = mu > 0 ? 'text-green' : 'text-red';
    const frontierTag = r._pareto
      ? `<span style="color:var(--val-up-text);font-weight:700" title="効率的フロンティア（買い）">★</span>`
      : r._anti_pareto
        ? `<span style="color:var(--val-down-text);font-weight:700" title="非効率的フロンティア（売り）">▼</span>`
        : '';
    const r3Warn = v.r3Gate > 0 && r.r3 != null && r.r3 > v.r3Gate * 0.8
      ? ` style="color:var(--status-warn-text)"` : '';
    return `<tr>
      <td>${i+1}</td>
      <td>${esc(r.sec_code||'-')}</td>
      <td><a href="/company/${esc(r.edinet_code||'')}" class="co-link" target="_blank" rel="noopener">${esc(r.company_name||'-')}</a></td>
      <td style="font-size:11px">${esc(r.industry||'-')}</td>
      <td class="${muClass}">${(mu*100).toFixed(2)}%</td>
      <td>${r.r2!=null?(r.r2*100).toFixed(2)+'%':'-'}</td>
      <td style="font-size:11px;color:var(--text-secondary)">${r.r_macro!=null?(r.r_macro*100).toFixed(2)+'%':'-'}</td>
      <td style="font-size:11px;color:var(--text-secondary)"${r3Warn}>${r.r3!=null?r.r3.toFixed(4):'-'}</td>
      <td class="text-green">${r._u!=null?r._u.toFixed(4):'-'}</td>
      <td style="color:var(--val-down-text)">${r._d!=null?r._d.toFixed(4):'-'}</td>
      <td style="text-align:center">${frontierTag}</td>
    </tr>`;
  }).join('');

  return `
    <div class="flex-between" style="flex-wrap:wrap;gap:8px;margin-bottom:10px">
      <h2 class="section-title" style="margin-bottom:0">
        リスク-リターンランキング
        <span class="tag tag-purple" style="margin-left:6px">上位${v.top.length} / 全${total}社</span>
        <span class="tag" style="margin-left:6px">横軸: ${MRR_AXIS_LABELS[v.axis]}</span>
        <span class="tag" style="margin-left:6px">λ=${v.lambda}</span>
      </h2>
      <div class="text-sm" style="color:var(--text-muted)">λ・リスク軸・表示件数は即時反映（再計算不要）</div>
    </div>
    ${_mrrLambdaNoteHTML(v)}
    <div class="text-sm" style="color:var(--text-muted);margin-bottom:6px;font-size:11px">
      ※ μ̂ は52週（1年）先の年率対数リターン予測（例: 表示10.00% = 年率+10%）。モデルの素の銘柄別推定（収縮なし）。検証 R² は低く推定にはノイズを含むため、
      順位は目安。
    </div>
    <div style="overflow-x:auto">
      <table><thead>${header}</thead><tbody>${rows}</tbody></table>
    </div>`;
}

// λ／リスク軸／表示件数の変更でクライアント再描画（モデル再学習なし）。
function _mrrRepaint() {
  if (!_mrrData) return;
  const v = _mrrRecompute();
  _mrrPaintChart(v);
  const content = document.getElementById('dynresult-content-macro_risk_return');
  if (content) content.innerHTML = _mrrTableHTML(v);
}
function _mrrScheduleRepaint() {
  if (!_mrrData) return;
  clearTimeout(_mrrPaintTimer);
  _mrrPaintTimer = setTimeout(_mrrRepaint, 80);  // スライダー連続入力をデバウンス
}
// λ/軸/件数/R3ゲートだけを即時クライアント反映（特徴量・マクロ等の変更は「実行」ボタンが必要）。
const _MRR_CLIENT_PARAMS = ['lambda_risk', 'risk_axis', 'top_n', 'r3_gate'];
function _mrrIsClientParam(id) {
  const prefix = 'param-macro_risk_return-';
  return id.startsWith(prefix) && _MRR_CLIENT_PARAMS.includes(id.slice(prefix.length));
}
document.addEventListener('input',  (e) => { if (e.target && e.target.id && _mrrIsClientParam(e.target.id)) _mrrScheduleRepaint(); });
document.addEventListener('change', (e) => { if (e.target && e.target.id && _mrrIsClientParam(e.target.id)) _mrrScheduleRepaint(); });

// ── リスク-リターン散布図の共通ビュー（M-2・M-6・#807）────────────────────────
// サーバーは今買える社の全件の μ̂ とリスク軸を返し、λ・横軸・R3 ゲート・件数はここで
// 再実行なしに描き直す。M-2 の `_mg*` をタブごとの設定（cfg）で動くようにしたもの。
// M-1（_mrr*）と M-3（_dlm*）は未移行（同じ形のコピーが残っている）。
//   cfg.tabId          プラグイン名＝タブ id（param-<tabId>-* と dynresult-<tabId> を引く）
//   cfg.prefix         この画面だけの DOM id の接頭辞（<prefix>-cv-wrap / chart-<prefix>-bubble 等）
//   cfg.yKey / yLabel  縦軸の値と見出し（M-2 は mu_raw。M-6 は相対 μ̂ の mu_rel）
//   cfg.defaultLambda  フォームにも応答にも λ が無いときの λ
//   cfg.headerHTML(data) / afterHeader(data)   散布図の上のパネル（CV・OOF・係数）とその後の描画
//   cfg.tableNote(v, data) / headCells(v) / rowCells(r, i, v)   表
//   cfg.tooltipLines(p, axisKey)   散布点のツールチップ（銘柄名の次の行から）
//   cfg.detailHTML(item, data)     行クリックで開くパネルの中身（null なら開かない）
// U とパレート集合は実際の μ̂（mu_raw）で取る。相対 μ̂ は全社を同じ量だけ平行移動した値
// なので、縦軸を mu_rel にしても並びと集合は変わらない。
const _RR_CLIENT_PARAMS = ['lambda_risk', 'risk_axis', 'top_n', 'r3_gate'];
const _RR_VALID_AXES = ['r2', 'r_macro'];
const _RR_AXIS_LABELS = { r2: '実現ボラ（R2）', r_macro: 'マクロ起因リスク（R_macro）' };
const _RR_VIEWS = {};

function _riskReturnView(cfg) {
  const view = { cfg, data: null, chart: null, timer: null, logX: false };
  _RR_VIEWS[cfg.tabId] = view;
  return view;
}

const _rrPct = (x, signed) => x == null ? '-' : `${signed && x > 0 ? '+' : ''}${(x * 100).toFixed(2)}%`;

function _rrRender(view, data) {
  view.data = data;
  _updateRiskAxisOption(view.cfg.tabId, data.r_macro_available !== false);
  _rrInjectHeader(view, data);
  const v = _rrRecompute(view);
  setTimeout(() => _rrPaintChart(view, v), 0);
  return _rrTableHTML(view, v);
}

// ヘッダーと散布図は結果カードの直前に置く。結果カードの中身は λ 等を動かすたびに描き直す
// ので、その外に置く（動的タブでも dynresult-<tabId> は静的タブと同じ形で存在する）。
function _rrInjectHeader(view, data) {
  const c = view.cfg;
  const dynResult = document.getElementById(`dynresult-${c.tabId}`);
  if (!dynResult) return;
  let wrap = document.getElementById(`${c.prefix}-cv-wrap`);
  if (!wrap) {
    wrap = document.createElement('div');
    wrap.id = `${c.prefix}-cv-wrap`;
    dynResult.insertAdjacentElement('beforebegin', wrap);
  }
  wrap.innerHTML = `${c.headerHTML(data)}
  ${_logToggleHTML(`${c.prefix}-log-x`, view.logX)}
  ${makeChartContainer(`chart-${c.prefix}-bubble`, 360)}`;
  if (c.afterHeader) setTimeout(() => c.afterHeader(data), 0);
}

function _rrReadParams(view) {
  const g = id => document.getElementById(`param-${view.cfg.tabId}-${id}`);
  const d = view.data || {};
  const lamEl = g('lambda_risk'), axEl = g('risk_axis'), tnEl = g('top_n'), gEl = g('r3_gate');
  const lambda = (lamEl && lamEl.value !== '') ? parseFloat(lamEl.value) : (d.lambda_risk ?? view.cfg.defaultLambda);
  const axis = _RR_VALID_AXES.includes(axEl && axEl.value)
    ? axEl.value
    : (_RR_VALID_AXES.includes(d.risk_axis) ? d.risk_axis : 'r2');
  const topN = (tnEl && tnEl.value !== '') ? Math.max(1, Math.round(parseFloat(tnEl.value))) : (d.top_n ?? 30);
  const r3Gate = (gEl && gEl.value !== '') ? parseFloat(gEl.value) : (d.r3_gate ?? 0.0);
  return { lambda, axis, topN, r3Gate };
}

function _rrRecompute(view) {
  const { lambda, axis, topN, r3Gate } = _rrReadParams(view);
  const items = (view.data && view.data.results ? view.data.results : [])
    .filter(r => r[axis] != null && r.mu_raw != null)
    .filter(r => r3Gate <= 0 || r.r3 == null || r.r3 <= r3Gate)
    .map(r => ({ ...r, _u: r.mu_raw - lambda * r[axis], _d: lambda * r[axis] - r.mu_raw }));
  const paretoSet = _mrrParetoSet(items, axis);
  const antiParetoSet = _mrrAntiParetoSet(items, axis);
  items.forEach(it => {
    it._pareto = paretoSet.has(it.edinet_code);
    it._anti_pareto = antiParetoSet.has(it.edinet_code);
  });
  items.sort((a, b) => b._u - a._u);
  return { axis, lambda, topN, r3Gate, all: items, top: items.slice(0, topN) };
}

function _rrPaintChart(view, v) {
  _keepRepaint('rr:' + view.cfg.prefix, () => _rrPaintChart(view, v));
  const c = view.cfg;
  const canvas = document.getElementById(`chart-${c.prefix}-bubble`);
  if (!canvas || !window.Chart) return;
  if (view.chart) { view.chart.destroy(); view.chart = null; }
  const pts = v.all;
  if (!pts.length) { _toggleChartEmpty(canvas, v.axis); return; }
  _hideChartEmpty(canvas);
  const axisKey = v.axis, yKey = c.yKey;
  const topSet = new Set(v.top.map(p => p.edinet_code));
  const us = pts.map(p => p._u);
  const uMin = Math.min(...us), uMax = Math.max(...us);
  const dMax = Math.max(...pts.filter(q => q._anti_pareto).map(q => q._d));
  const logRange = view.logX ? _mrrLogAxisRange(pts, axisKey) : {};
  const useLogX = logRange.min != null;
  const xRange = useLogX ? logRange : _mrrAxisRange(pts, axisKey);
  const yRange = _mrrAxisRange(pts, yKey);
  const G = _mrrGeom(pts, axisKey, xRange, yRange, useLogX, yKey);
  const bubble = pts.map((p, i) => ({
    x: G.geo[i].x, y: G.geo[i].y,
    r: (p._pareto || p._anti_pareto) ? 6 : (topSet.has(p.edinet_code) ? 5 : 3),
    _p: p, _clip: G.geo[i].clip,
  }));
  const bg = pts.map(p =>
    p._anti_pareto
      ? _mrrDColor(p._d, 0, dMax, 0.75)
      : _mrrUColor(p._u, uMin, uMax, topSet.has(p.edinet_code) ? 0.9 : 0.55)
  );
  const front = pts.filter(p => p._pareto).map(p => _mrrLineXY(p, axisKey, xRange, useLogX, yKey));
  const antiFront = pts.filter(p => p._anti_pareto).map(p => _mrrLineXY(p, axisKey, xRange, useLogX, yKey));
  view.chart = new Chart(canvas, {
    type: 'bubble',
    data: {
      datasets: [
        { label: '全銘柄', data: bubble, backgroundColor: bg, pointStyle: G.styles, rotation: G.rots, borderColor: pts.map(p => p._pareto?cssVar('--val-up-text'):p._anti_pareto?cssVar('--val-down-text'):topSet.has(p.edinet_code)?cssVarAlpha('--text', 0.9):cssVarAlpha('--text-secondary', 0.3)), borderWidth: pts.map(p=>(p._pareto||p._anti_pareto)?2.5:topSet.has(p.edinet_code)?1.2:0.4) },
        { label: '効率的フロンティア', data: front.sort((a,b)=>a.x-b.x), type:'line', clip: 0, borderColor:cssVar('--val-up-text'), borderWidth:1.5, pointRadius:0, fill:false, tension:0.3, order:0 },
        { label: '非効率的フロンティア', data: antiFront.sort((a,b)=>a.x-b.x), type:'line', clip: 0, borderColor:cssVar('--val-down-text'), borderWidth:1.5, pointRadius:0, fill:false, tension:0.3, order:0 },
      ]
    },
    options: {
      responsive:true, maintainAspectRatio:false,
      animation:{duration:0},
      plugins:{
        legend:{display:false},
        tooltip:{callbacks:{label:ctx=>{const p=ctx.raw._p;if(!p)return'';return[`${esc(p.company_name||p.edinet_code)} (${esc(p.sec_code||'')})`,...c.tooltipLines(p,axisKey),ctx.raw._clip?'▲ 軸範囲外（チャート端に境界表示）':'',p._pareto?'★ 効率的フロンティア':p._anti_pareto?'▼ 非効率的フロンティア':''].filter(Boolean)}}}
      },
      scales:{
        x:{type:useLogX?'logarithmic':'linear',title:{display:true,text:_RR_AXIS_LABELS[axisKey]||axisKey,color:cssVar('--text-secondary'),font:{size:11}},grid:{color:cssVar('--border-subtle')},ticks:{color:cssVar('--text-muted')},...(xRange.min!=null?{min:xRange.min,max:xRange.max}:{})},
        y:{title:{display:true,text:c.yLabel,color:cssVar('--text-secondary'),font:{size:11}},grid:{color:cssVar('--border-subtle')},ticks:{color:cssVar('--text-muted')},...(yRange.min!=null?{min:yRange.min,max:yRange.max}:{})},
      }
    }
  });
  _mrrClipNote(canvas, G.outCount);
}

// 表の共通の列（先頭4列と末尾4列）。間の μ 列だけモデルごとに違う。
function _rrLeadHead() { return '<th>#</th><th>コード</th><th>銘柄名</th><th>業種</th>'; }
function _rrTailHead(axis) { return `<th>${axis==='r2'?'R2 ボラ':'R_macro'}</th><th>U=μ−λR</th><th>R3</th><th>F</th>`; }
// 行の詳細を開く入口（#1176）。行のクリックはマウス専用なので、Tab で届くボタンを順位の欄に置く。
// 見える文字は順位のまま（読み上げの名前はその文字で始める＝声で押せる）、銘柄名を後ろに足す。
function _rowDetailBtn(rank, name, attrs) {
  return `<button type="button" class="row-detail" ${attrs}>${rank}<span class="sr-only"> 位・${esc(name)}の詳細</span></button>`;
}
// 銘柄名を企業詳細へのリンクにする（M-1 の表と同じ・新しいタブ）。行の data-click は起こさない（_wireDelegate）。
function _companyLink(edinetCode, name) {
  return edinetCode
    ? `<a href="/company/${esc(edinetCode)}" class="co-link" target="_blank" rel="noopener">${esc(name)}</a>`
    : esc(name);
}
function _rrLeadCells(r, i, c) {
  const name = r.company_name || r.edinet_code;
  const btn = _rowDetailBtn(i + 1, name,
    `data-click="_rrSelectRow" data-arg="${esc(c.tabId)}" data-arg2="${esc(r.edinet_code)}" aria-controls="${esc(c.prefix)}-detail-panel"`);
  return `<td>${btn}</td>
      <td>${esc(r.sec_code||'-')}</td>
      <td style="max-width:200px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${_companyLink(r.edinet_code, name)}</td>
      <td>${esc(r.industry||'-')}</td>`;
}
function _rrTailCells(r, axis) {
  const frontier = r._pareto ? '★' : r._anti_pareto ? '▼' : '';
  return `<td>${r[axis]!=null?r[axis].toFixed(3):'-'}</td>
      <td>${r._u!=null?r._u.toFixed(3):'-'}</td>
      <td>${r.r3!=null?r.r3.toFixed(3):'-'}</td>
      <td style="color:${r._pareto?'var(--val-up-text)':r._anti_pareto?'var(--val-down-text)':'var(--text-muted)'}">${frontier}</td>`;
}

function _rrTableHTML(view, v) {
  const c = view.cfg;
  if (!v.top.length) {
    return `<div class="text-sm" style="padding:20px;text-align:center;color:var(--text-secondary)">${esc(_riskAxisEmptyMessage(v.axis))}</div>`;
  }
  // 行クリックは data-click＋委譲（インラインの onclick は CSP の script-src-attr で遮断される・#807）
  const rows = v.top.map((r, i) =>
    `<tr style="cursor:pointer" data-click="_rrSelectRow" data-arg="${esc(c.tabId)}" data-arg2="${esc(r.edinet_code)}">${c.rowCells(r, i, v, c)}</tr>`
  ).join('');
  return `${c.tableNote(v, view.data || {})}
    <div id="${c.prefix}-detail-panel" class="hidden" role="region" aria-label="選んだ銘柄の詳細" style="margin-bottom:16px;padding:12px 16px;background:var(--bg-sunken);border-radius:8px;border:1px solid var(--border-muted)"></div>
    <div style="overflow-x:auto">
      <table>
        <thead><tr>${c.headCells(v)}</tr></thead>
        <tbody>${rows}</tbody>
      </table>
    </div>`;
}

// 行クリック（_wireDelegate から呼ばれる）。パネルの中身は各モデルの cfg.detailHTML。
function _rrSelectRow(tabId, edinetCode) {
  const view = _RR_VIEWS[tabId];
  if (!view || !view.data) return;
  const item = (view.data.results || []).find(r => r.edinet_code === edinetCode);
  const panel = document.getElementById(`${view.cfg.prefix}-detail-panel`);
  const html = item ? view.cfg.detailHTML(item, view.data) : null;
  if (!panel || !html) return;
  panel.innerHTML = html;
  panel.classList.remove('hidden');
  panel.scrollIntoView({ block: 'nearest' });
}

// 符号付きの横棒（ゼロ中心・正右/負左）。entries = [[表示名, 値]]・fmt = 値の表示形式。
function _rrSignedBarsHTML(entries, fmt) {
  const maxAbs = Math.max(...entries.map(([, v]) => Math.abs(v))) || 1;
  return entries.map(([label, v]) => {
    const w = (Math.abs(v) / maxAbs) * 50;
    const pos = v >= 0;
    const bar = pos
      ? `<div style="position:absolute;left:50%;width:${w}%;height:14px;background:var(--accent-text);border-radius:0 3px 3px 0"></div>`
      : `<div style="position:absolute;right:50%;width:${w}%;height:14px;background:var(--status-info);border-radius:3px 0 0 3px"></div>`;
    return `<div style="display:flex;align-items:center;gap:8px;margin-bottom:3px">
      <div style="width:160px;flex:none;font-size:11px;color:var(--text-body);text-align:right;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(label)}">${esc(label)}</div>
      <div style="position:relative;flex:1;height:14px;background:var(--border-subtle);border-radius:3px">
        <div style="position:absolute;left:50%;top:-2px;bottom:-2px;width:1px;background:var(--text-muted)"></div>${bar}
      </div>
      <div style="width:64px;flex:none;font-size:11px;color:${pos?'var(--val-up-text)':'var(--val-down-text)'};text-align:left">${fmt(v)}</div>
    </div>`;
  }).join('');
}

function _rrRepaint(view) {
  if (!view.data) return;
  const v = _rrRecompute(view);
  _rrPaintChart(view, v);
  const content = document.getElementById(`dynresult-content-${view.cfg.tabId}`);
  if (content) content.innerHTML = _rrTableHTML(view, v);
}
function _rrScheduleRepaint(view) {
  if (!view.data) return;
  clearTimeout(view.timer);
  view.timer = setTimeout(() => _rrRepaint(view), 80);
}
// フォームの param-<tabId>-{lambda_risk,risk_axis,top_n,r3_gate} が動いたら、再実行せず描き直す。
function _rrViewForParam(id) {
  for (const view of Object.values(_RR_VIEWS)) {
    const prefix = `param-${view.cfg.tabId}-`;
    if (id.startsWith(prefix) && _RR_CLIENT_PARAMS.includes(id.slice(prefix.length))) return view;
  }
  return null;
}
document.addEventListener('input',  (e) => { const w = e.target && e.target.id && _rrViewForParam(e.target.id); if (w) _rrScheduleRepaint(w); });
document.addEventListener('change', (e) => { const w = e.target && e.target.id && _rrViewForParam(e.target.id); if (w) _rrScheduleRepaint(w); });

// ── 勾配ブースティング（M-2）レンダラ ─────────────────────────────────────
// λ の既定は 0（#1112 で 1.0 から変更・ADR-0069 の 2026-11-06）・横軸の既定は R2（#816 で R_macro から変更・ADR-0050 の 2026-10-06 追記）。
// #814 で λ=0.1/0.3/1.0 × R2/R_macro と μ̂ だけの並びを旧既定（R_macro・λ=1.0）を分母に測り、
// 旧既定は7条件で rank-IC が最も低く（−0.048）、R2 の λ=0.3/1.0 は旧既定より両指標で有意に良かった。
// #816 で R2@1.0 を μ̂ だけの並びと比べ、有意差なし（rank-IC 差 −0.010・p=0.83）だったので既定を R2 へ。
// #1112 で本番の設定の上位10社超過リターンを比べ、R2@1.0 は μ̂ の順より有意に悪かった（−20.9%・p=0.001）ので既定の λ を 0 へ。

// 測った λ の上限（#814・#816）。これを超える λ は測っていない。
const _MG_RISK_MEASURED_MAX = 1.0;

function _mgLambdaNoteHTML(v) {
  if (!(v.lambda > 0)) return '';
  const warn = 'margin-bottom:8px;padding:8px 12px;border-radius:6px;font-size:11px;background:var(--status-warn-bg);color:var(--status-warn-text)';
  if (v.lambda > _MG_RISK_MEASURED_MAX) {
    return `<div style="${warn}">λ=${v.lambda} の並び（U = μ − λR の順）は成績を測っていません（測ったのは λ≤${_MG_RISK_MEASURED_MAX.toFixed(1)}）。</div>`;
  }
  if (v.axis === 'r_macro') {
    return `<div style="${warn}">R_macro で並べると、測った範囲（λ=0.1 / 0.3 / 1.0）では λ を上げるほど成績が下がり、λ=1.0 では順位とその後のリターンの相関（rank-IC）が負で、μ だけの並びより売り側の成績が有意に劣りました。このため既定の横軸は R2 にしています。</div>`;
  }
  return `<div style="${warn}">R2・λ=1.0 の並びは、全体の順位では μ だけの並び（λ=0・既定）と有意な差がありませんでしたが、本番の設定の上位10社の超過リターンは μ の順より有意に悪くなりました（−20.9%）。リスクを引くぶん上位は低ボラ寄りになります。</div>`;
}

const _mgView = _riskReturnView({
  tabId: 'macro_gbdt', prefix: 'mg', yKey: 'mu_raw', defaultLambda: 0.0,
  yLabel: '期待リターン μ（52週先対数リターン・年率）',
  headerHTML: _mgHeaderHTML,
  // SHAP バー（署名付き重要度＝棒長は重要度・左右は学習方向・#371）
  afterHeader: data => {
    _mrrPaintCoefBars(data.feature_coefs_signed || data.feature_coefs || {}, 'mg-coef-bars', 'mg-coef-legend');
    _mgPaintInteractions(data.feature_interactions || []);
  },
  tableNote: v => `
    ${_mgLambdaNoteHTML(v)}
    <div style="font-size:11px;color:var(--text-muted);margin-bottom:4px">※ μ は52週（1年）先の年率対数リターン予測（例: 表示10.00% = 年率+10%）。M-1と同一ターゲットをXGBoostで学習。</div>
    <div style="font-size:11px;color:var(--text-muted);margin-bottom:8px">順位のボタンか行をクリックすると SHAP 寄与を表示します。銘柄名は企業詳細を新しいタブで開きます</div>`,
  headCells: v => `${_rrLeadHead()}<th>${muHeadCell(MU_HEAD.forecast, '勾配ブースティングの予測値。')}</th>${_rrTailHead(v.axis)}`,
  rowCells: (r, i, v, c) => `${_rrLeadCells(r, i, c)}
      <td class="${r.mu_raw>0?'text-green':''}">${r.mu_raw!=null?(r.mu_raw*100).toFixed(2)+'%':'-'}</td>
      ${_rrTailCells(r, v.axis)}`,
  tooltipLines: (p, axisKey) => [`μ=${p.mu_raw!=null?(p.mu_raw*100).toFixed(2)+'%':'-'}  R=${p[axisKey]!=null?p[axisKey].toFixed(3):'-'}  U=${p._u!=null?p._u.toFixed(3):'-'}`],
  detailHTML: _mgShapHTML,
});

function renderMacroGbdt(data) {
  return _rrRender(_mgView, data);
}

// CV 比較（XGB vs OLS ベースライン）＋ SHAP ＋ OOF
function _mgHeaderHTML(data) {
  const cv = data.cv_metrics || {};
  const xgb = cv.xgb || {};
  const ols = cv.ols_baseline || {};
  return `
  <div style="margin-bottom:16px;padding:12px 16px;background:var(--bg-sunken);border-radius:8px;border:1px solid var(--border-muted)">
    <div style="font-size:12px;color:var(--accent-text);font-weight:600;margin-bottom:10px">
      Walk-Forward CV（M-2 XGBoost vs 同一特徴量 OLS ベースライン）
    </div>
    <table style="width:100%;font-size:12px;border-collapse:collapse">
      <thead><tr>
        <th style="text-align:left;padding:4px 8px;color:var(--text-muted)">モデル</th>
        <th style="text-align:right;padding:4px 8px;color:var(--text-muted)">Mean R²</th>
        <th style="text-align:right;padding:4px 8px;color:var(--text-muted)">Mean RMSE</th>
        <th style="text-align:right;padding:4px 8px;color:var(--text-muted)">フォールド数</th>
      </tr></thead>
      <tbody>
        <tr>
          <td style="padding:4px 8px;color:var(--accent-text);font-weight:600">XGBoost（M-2）</td>
          <td style="padding:4px 8px;text-align:right;color:${(xgb.mean_r2||0)>0?'var(--val-up-text)':'var(--val-down-text)'}">${xgb.mean_r2!=null?xgb.mean_r2.toFixed(3):'-'}</td>
          <td style="padding:4px 8px;text-align:right;color:var(--text-secondary)">${xgb.mean_rmse!=null?xgb.mean_rmse.toFixed(4):'-'}</td>
          <td style="padding:4px 8px;text-align:right;color:var(--text-secondary)">${xgb.n_folds||0}</td>
        </tr>
        <tr>
          <td style="padding:4px 8px;color:var(--status-info)">OLS ベースライン</td>
          <td style="padding:4px 8px;text-align:right;color:${(ols.mean_r2||0)>0?'var(--val-up-text)':'var(--val-down-text)'}">${ols.mean_r2!=null?ols.mean_r2.toFixed(3):'-'}</td>
          <td style="padding:4px 8px;text-align:right;color:var(--text-secondary)">${ols.mean_rmse!=null?ols.mean_rmse.toFixed(4):'-'}</td>
          <td style="padding:4px 8px;text-align:right;color:var(--text-secondary)">${ols.n_folds||0}</td>
        </tr>
      </tbody>
    </table>
    <div style="margin-top:10px;font-size:11px;color:var(--text-muted)">
      best_iteration: ${data.best_iteration||'-'} 木 ／ 学習サンプル: ${(data.n_train_samples||0).toLocaleString()}件 ／ 特徴量: ${(data.selected_features||[]).length}個
    </div>
    <div style="margin-top:8px">
      <div style="font-size:11px;color:var(--text-secondary);margin-bottom:4px">グローバル特徴量寄与 signed SHAP（棒長=mean|SHAP| 重要度 ／ 左右=学習された方向）</div>
      <div id="mg-coef-bars" style="margin-top:4px"></div>
      <div style="font-size:11px;color:var(--text-muted);margin-top:4px">右（＋）=特徴量↑で予測リターン↑方向に効く ／ 左（−）=↓方向。方向は木が学習した corr(特徴量, SHAP) の符号。</div>
    </div>
    <div id="mg-interact-wrap" style="margin-top:12px">
      <div style="font-size:11px;color:var(--text-secondary);margin-bottom:4px">特徴量ペアの交互作用強度（SHAP interaction・M-2 が自動学習する非線形構造）</div>
      <div id="mg-interact-bars" style="margin-top:4px"></div>
    </div>
  </div>
  <div style="margin-bottom:16px">${_mrrOofHTML(data)}</div>`;
}

// SHAP 交互作用の上位ペア（#371）。棒長=交互作用強度・種別色は左特徴量で分類。
function _mgPaintInteractions(pairs) {
  const host = document.getElementById('mg-interact-bars');
  if (!host) return;
  if (!pairs.length) {
    host.innerHTML = '<span style="color:var(--text-muted);font-size:11px">（交互作用なし。特徴量が1個、または算出 OFF）</span>';
    return;
  }
  const maxS = Math.max(...pairs.map(p => p.strength)) || 1;
  host.innerHTML = pairs.map(p => {
    const w = (p.strength / maxS) * 100;
    const color = MRR_COEF_COLORS[_mrrCoefType(p.a)] || 'var(--status-info)';
    const label = `${_mrrCoefLabel(p.a)} × ${_mrrCoefLabel(p.b)}`;
    return `<div style="display:flex;align-items:center;gap:8px;margin-bottom:3px">
        <div style="width:240px;flex:none;font-size:11px;color:var(--text-body);text-align:right;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(p.a)} × ${esc(p.b)}">${esc(label)}</div>
        <div style="position:relative;flex:1;height:14px;background:var(--border-subtle);border-radius:3px">
          <div style="position:absolute;left:0;width:${w}%;height:14px;background:${color};border-radius:3px"></div>
        </div>
        <div style="width:64px;flex:none;font-size:11px;color:var(--text-muted);text-align:left">${p.strength.toFixed(4)}</div>
      </div>`;
  }).join('');
}

// per-stock SHAP パネル（行クリックで展開）
function _mgShapHTML(item) {
  if (!item.shap) return null;
  const entries = Object.entries(item.shap)
    .sort((a, b) => Math.abs(b[1]) - Math.abs(a[1]))
    .map(([name, v]) => [MRR_FEAT_LABELS[name] || name, v]);
  return `
    <div style="font-size:12px;color:var(--accent-text);font-weight:600;margin-bottom:8px">
      SHAP 寄与内訳: ${esc(item.company_name||item.edinet_code)}（${esc(item.sec_code||'')}）
    </div>
    <div style="font-size:11px;color:var(--text-muted);margin-bottom:6px">正（紫）= 予測リターン↑方向　負（青）= 予測リターン↓方向</div>
    ${_rrSignedBarsHTML(entries, v => `${v >= 0 ? '+' : ''}${v.toFixed(3)}`)}`;
}

// ── 正則化線形（M-6・ElasticNet）レンダラ（#807）─────────────────────────
// 縦軸は相対 μ̂（今買える社の μ̂ 中央値との差・CONTEXT.md）。M-6 は順位だけが OOF で検証済みで、
// μ̂ の水準は検証の外にある（今買える社の平均 −0.225・M-2 は +0.040）。λ の既定は 0
// （表は μ̂ の順）。λ>0 の並びは #808 で λ=0.1/0.3/1.0 を測った（ADR-0050 の 2026-10-05 追記）:
// R2 は μ̂ の順と有意差なし、R_macro は λ を上げるほど悪化し λ=1.0 で売り側が有意に劣後。

// 測った λ の上限（#808）。これを超える λ は測っていない。
const _ENET_RISK_MEASURED_MAX = 1.0;

function _enetLambdaNoteHTML(v) {
  if (!(v.lambda > 0)) return '';
  const warn = 'margin-bottom:8px;padding:8px 12px;border-radius:6px;font-size:11px;background:var(--status-warn-bg);color:var(--status-warn-text)';
  const back = 'λ=0 なら μ̂ の順（OOF で検証済み）です。';
  if (v.lambda > _ENET_RISK_MEASURED_MAX) {
    return `<div style="${warn}">λ=${v.lambda} の並び（U = μ̂ − λR の順）は成績を測っていません（測ったのは λ≤${_ENET_RISK_MEASURED_MAX.toFixed(1)}）。${back}</div>`;
  }
  if (v.axis === 'r_macro') {
    return `<div style="${warn}">R_macro で λ>0 の並びは、測った範囲（λ=0.1 / 0.3 / 1.0）では λ を上げるほど μ̂ だけの並びより成績が悪く、λ=1.0 では売り側の成績が有意に劣後しました。${back}</div>`;
  }
  return `<div style="font-size:11px;color:var(--text-muted);margin-bottom:8px">R2 で λ>0 の並びは、測った範囲（λ≤${_ENET_RISK_MEASURED_MAX.toFixed(1)}）で μ̂ だけの並びと有意な差がありませんでした（劣後も優位も検出されず）。</div>`;
}

const _enetView = _riskReturnView({
  tabId: 'macro_enet', prefix: 'enet', yKey: 'mu_rel', defaultLambda: 0.0,
  yLabel: '相対 μ̂（今買える社の μ̂ 中央値との差・52週先対数リターン）',
  headerHTML: _enetHeaderHTML,
  afterHeader: data => _mrrPaintCoefBars(data.feature_coefs || {}, 'enet-coef-bars', 'enet-coef-legend'),
  tableNote: (v, data) => `
    ${_enetLambdaNoteHTML(v)}
    <div style="font-size:11px;color:var(--text-muted);margin-bottom:4px">※ μ̂ は52週（1年）先の年率対数リターン予測。相対 μ̂ = μ̂ − 今買える社の μ̂ 中央値（${_rrPct(data.mu_rel_center)}）。水準は未検証・順位は OOF で検証済み。</div>
    <div style="font-size:11px;color:var(--text-muted);margin-bottom:8px">順位のボタンか行をクリックすると予測の内訳を表示します。銘柄名は企業詳細を新しいタブで開きます</div>`,
  headCells: v => `${_rrLeadHead()}<th><span class="gloss" tabindex="0" data-tip="今買える社の μ̂ 中央値との差。全社を同じ量だけずらした値なので、順位は μ̂ と同じ。">相対μ̂</span></th><th>${muHeadCell(MU_HEAD.forecast, '正則化線形の予測値。順位は OOF で検証済みだが、水準は検証していない。')}</th>${_rrTailHead(v.axis)}`,
  rowCells: (r, i, v, c) => `${_rrLeadCells(r, i, c)}
      <td class="${r.mu_rel>0?'text-green':''}">${_rrPct(r.mu_rel, true)}</td>
      <td>${_rrPct(r.mu_raw)}</td>
      ${_rrTailCells(r, v.axis)}`,
  tooltipLines: (p, axisKey) => [
    `相対μ̂=${_rrPct(p.mu_rel, true)}  μ̂=${_rrPct(p.mu_raw)}`,
    `R=${p[axisKey]!=null?p[axisKey].toFixed(3):'-'}  U=${p._u!=null?p._u.toFixed(3):'-'}`,
  ],
  detailHTML: _enetBreakdownHTML,
});

function renderMacroEnet(data) {
  return _rrRender(_enetView, data);
}

// ── M-7 時系列 Transformer（比較用・#1317・ADR-0079）──────────────────────────
// 縦軸は M-6 と同じ相対 μ̂。M-7 も順位だけを OOF で答え合わせし、水準は検証の外。
// 予測の内訳は出さない（注意機構の重みは寄与の和にならない）＝行クリックのパネルは開かない。
const _tfView = _riskReturnView({
  tabId: 'macro_transformer', prefix: 'tf', yKey: 'mu_rel', defaultLambda: 0.0,
  yLabel: '相対 μ̂（今買える社の μ̂ 中央値との差・52週先対数リターン）',
  headerHTML: _tfHeaderHTML,
  tableNote: (v, data) => `
    <div style="font-size:11px;color:var(--text-muted);margin-bottom:4px">※ μ̂ は52週（1年）先の年率対数リターン予測。相対 μ̂ = μ̂ − 今買える社の μ̂ 中央値（${_rrPct(data.mu_rel_center)}）。水準は未検証・順位は OOF で答え合わせ。</div>
    <div style="font-size:11px;color:var(--text-muted);margin-bottom:8px">比較用のモデルです。朝の買い候補・売り候補ランキングには使いません。銘柄名は企業詳細を新しいタブで開きます</div>`,
  headCells: v => `${_rrLeadHead()}<th><span class="gloss" tabindex="0" data-tip="今買える社の μ̂ 中央値との差。全社を同じ量だけずらした値なので、順位は μ̂ と同じ。">相対μ̂</span></th><th>${muHeadCell(MU_HEAD.forecast, '時系列 Transformer の予測値。順位は OOF で答え合わせするが、水準は検証していない。')}</th>${_rrTailHead(v.axis)}`,
  rowCells: (r, i, v, c) => `${_rrLeadCells(r, i, c)}
      <td class="${r.mu_rel>0?'text-green':''}">${_rrPct(r.mu_rel, true)}</td>
      <td>${_rrPct(r.mu_raw)}</td>
      ${_rrTailCells(r, v.axis)}`,
  tooltipLines: (p, axisKey) => [
    `相対μ̂=${_rrPct(p.mu_rel, true)}  μ̂=${_rrPct(p.mu_raw)}`,
    `R=${p[axisKey]!=null?p[axisKey].toFixed(3):'-'}  U=${p._u!=null?p._u.toFixed(3):'-'}`,
  ],
  detailHTML: () => null,
});

function renderMacroTransformer(data) {
  return _rrRender(_tfView, data);
}

// CV（fold 数・各 fold の学習回数）・最終モデル・系列の観測・OOF
function _tfHeaderHTML(data) {
  const cv = (data.cv_metrics || {}).transformer || {};
  const dg = data.cv_diagnostics || {};
  const fm = data.final_model || {};
  const sq = data.sequence || {};
  const epochs = Array.isArray(dg.epochs) ? dg.epochs.join(' / ') : '-';
  const seqLine = sq.used
    ? `値動きの系列: ${sq.n_weeks ?? '-'} 週分を整列 ／ 1 行あたり観測のあるパッチ 平均 ${sq.mean_observed_patches ?? '-'}/13 ／ 観測の無い行 ${(sq.rows_without_observation ?? 0).toLocaleString()} 件`
    : '値動きの系列: 使っていません（「値動きの系列を使う」が OFF＝財務の列だけの対照）';
  return `
  <div style="margin-bottom:16px;padding:12px 16px;background:var(--bg-sunken);border-radius:8px;border:1px solid var(--border-muted)">
    <div style="font-size:12px;color:var(--accent-text);font-weight:600;margin-bottom:10px">Walk-Forward CV（M-7 時系列 Transformer）</div>
    <table style="width:100%;font-size:12px;border-collapse:collapse">
      <thead><tr>
        <th style="text-align:left;padding:4px 8px;color:var(--text-muted)">モデル</th>
        <th style="text-align:right;padding:4px 8px;color:var(--text-muted)">Mean R²</th>
        <th style="text-align:right;padding:4px 8px;color:var(--text-muted)">Mean RMSE</th>
        <th style="text-align:right;padding:4px 8px;color:var(--text-muted)">フォールド数</th>
      </tr></thead>
      <tbody><tr>
        <td style="padding:4px 8px;color:var(--accent-text);font-weight:600">Transformer（M-7）</td>
        <td style="padding:4px 8px;text-align:right;color:${(cv.mean_r2||0)>0?'var(--val-up-text)':'var(--val-down-text)'}">${cv.mean_r2!=null?cv.mean_r2.toFixed(3):'-'}</td>
        <td style="padding:4px 8px;text-align:right;color:var(--text-secondary)">${cv.mean_rmse!=null?cv.mean_rmse.toFixed(4):'-'}</td>
        <td style="padding:4px 8px;text-align:right;color:var(--text-secondary)">${cv.n_folds||0}</td>
      </tr></tbody>
    </table>
    <div style="margin-top:10px;font-size:11px;color:var(--text-muted)">
      fold ごとの学習回数（early stopping）: ${esc(epochs)} ／ 最終モデル: ${fm.epochs ?? '-'} 回・d_model ${fm.d_model ?? '-'}・${fm.n_layers ?? '-'} 層 ／ 学習サンプル: ${(data.n_train_samples||0).toLocaleString()}件
    </div>
    <div style="margin-top:4px;font-size:11px;color:var(--text-muted)">${esc(seqLine)}</div>
  </div>
  <div style="margin-bottom:16px">${_mrrOofHTML(data)}</div>
  <div style="margin-bottom:8px;padding:8px 12px;border-radius:6px;font-size:11px;background:var(--status-warn-bg);color:var(--status-warn-text)">
    M-7 が M-6・M-2 より当たるかは、事前に決めた物差しで測るまで分かりません。それまでは比較用として見てください。
  </div>`;
}

// CV・最終モデル・符号付き係数・OOF・相対 μ̂ の注記
function _enetHeaderHTML(data) {
  const cv = (data.cv_metrics || {}).enet || {};
  const fm = data.final_model || {};
  return `
  <div style="margin-bottom:16px;padding:12px 16px;background:var(--bg-sunken);border-radius:8px;border:1px solid var(--border-muted)">
    <div style="font-size:12px;color:var(--accent-text);font-weight:600;margin-bottom:10px">Walk-Forward CV（M-6 ElasticNet）</div>
    <table style="width:100%;font-size:12px;border-collapse:collapse">
      <thead><tr>
        <th style="text-align:left;padding:4px 8px;color:var(--text-muted)">モデル</th>
        <th style="text-align:right;padding:4px 8px;color:var(--text-muted)">Mean R²</th>
        <th style="text-align:right;padding:4px 8px;color:var(--text-muted)">Mean RMSE</th>
        <th style="text-align:right;padding:4px 8px;color:var(--text-muted)">フォールド数</th>
      </tr></thead>
      <tbody><tr>
        <td style="padding:4px 8px;color:var(--accent-text);font-weight:600">ElasticNet（M-6）</td>
        <td style="padding:4px 8px;text-align:right;color:${(cv.mean_r2||0)>0?'var(--val-up-text)':'var(--val-down-text)'}">${cv.mean_r2!=null?cv.mean_r2.toFixed(3):'-'}</td>
        <td style="padding:4px 8px;text-align:right;color:var(--text-secondary)">${cv.mean_rmse!=null?cv.mean_rmse.toFixed(4):'-'}</td>
        <td style="padding:4px 8px;text-align:right;color:var(--text-secondary)">${cv.n_folds||0}</td>
      </tr></tbody>
    </table>
    <div style="margin-top:10px;font-size:11px;color:var(--text-muted)">
      最終モデル: α=${fm.alpha!=null?fm.alpha:'-'} ／ l1_ratio=${fm.l1_ratio!=null?fm.l1_ratio:'-'} ／ 非ゼロ係数 ${fm.n_nonzero!=null?fm.n_nonzero:'-'}/${fm.n_features!=null?fm.n_features:'-'} ／ 学習サンプル: ${(data.n_train_samples||0).toLocaleString()}件
    </div>
    <div style="margin-top:8px">
      <div style="font-size:11px;color:var(--text-secondary);margin-bottom:4px">符号付き係数（標準化した特徴量1単位あたり・右＝予測リターン↑）</div>
      <div id="enet-coef-bars" style="margin-top:4px"></div>
      <div id="enet-coef-legend"></div>
      <div style="font-size:11px;color:var(--text-muted);margin-top:4px">係数 0 は L1 で使われなかった列。マクロ列は同じ日付の全社で同じ値なので、同じ月の銘柄の順位は動かさない。</div>
    </div>
  </div>
  <div style="margin-bottom:16px">${_mrrOofHTML(data)}</div>
  <div style="margin-bottom:8px;padding:8px 12px;border-radius:6px;font-size:11px;background:var(--bg-sunken);border:1px solid var(--border-muted);color:var(--text-secondary)">
    縦軸は<b>相対 μ̂</b>＝今買える社の μ̂ 中央値（${_rrPct(data.mu_rel_center)}）を 0 とした差です。全社を同じ量だけずらしただけなので、順位・フロンティア・U の並びは μ̂ と同じです。
    M-6 の μ̂ は<b>順位だけが OOF で検証済み</b>で、水準（何%上がるか）は検証していません。実際の μ̂ は表とツールチップに出します。
  </div>`;
}

// 予測の内訳（行クリックで展開）。線形なので 基準 + マクロ環境 + Σ銘柄ごとの寄与 + 規模の中立化 = μ̂（近似なし）。
// 規模の中立化（#995）は予測の後処理で、log(時価総額) の効果を除いた補正量（大型株は＋・小型株は−になりやすい）。
function _enetBreakdownHTML(item, data) {
  if (!item.contrib) return null;
  const base = data.breakdown_base ?? 0;
  const macro = item.contrib_macro ?? 0;
  const size = item.contrib_size ?? 0;
  const hasSize = data.size_neutral != null;
  const entries = Object.entries(item.contrib)
    .sort((a, b) => Math.abs(b[1]) - Math.abs(a[1]))
    .map(([name, v]) => [MRR_FEAT_LABELS[name] || name, v]);
  const own = entries.reduce((s, [, v]) => s + v, 0);
  const row = (label, val, bold) =>
    `<div style="color:var(--text-secondary)${bold ? ';font-weight:600' : ''}">${label}</div><div style="text-align:right${bold ? ';font-weight:600' : ''}">${val}</div>`;
  return `
    <div style="font-size:12px;color:var(--accent-text);font-weight:600;margin-bottom:8px">
      予測の内訳: ${esc(item.company_name||item.edinet_code)}（${esc(item.sec_code||'')}）
    </div>
    <div style="font-size:11px;color:var(--text-muted);margin-bottom:8px">
      μ̂ = 基準 ＋ マクロ環境 ＋ 銘柄ごとの寄与${hasSize ? ' ＋ 規模の中立化' : ''}（線形モデルなので近似なしで足し上がる）。基準とマクロ環境は同じ日付の社では全社同じ値で、順位を決めているのは銘柄ごとの寄与${hasSize ? 'と規模の中立化' : ''}です。${hasSize ? '規模の中立化は、μ̂ が時価総額の大小に沿って傾いている分を断面ごとに取り除く補正です（検証では大型株を実際より低く置く偏りが縮んだ・時価総額の無い社は 0）。' : ''}
    </div>
    <div style="display:grid;grid-template-columns:auto auto;gap:2px 16px;font-size:12px;margin-bottom:10px;width:max-content">
      ${row('基準（全社共通）', _rrPct(base, true))}
      ${row('マクロ環境（全社共通）', _rrPct(macro, true))}
      ${row('銘柄ごとの寄与の合計', _rrPct(own, true))}
      ${hasSize ? row('規模の中立化', _rrPct(size, true)) : ''}
      ${row('合計 = μ̂', `${_rrPct(base + macro + own + size)}（相対 μ̂ ${_rrPct(item.mu_rel, true)}）`, true)}
    </div>
    <div style="font-size:11px;color:var(--text-muted);margin-bottom:6px">銘柄ごとの寄与（正＝予測リターン↑・負＝↓・係数 0 の列は省略）</div>
    ${entries.length
      ? _rrSignedBarsHTML(entries, v => _rrPct(v, true))
      : '<span style="color:var(--text-muted);font-size:11px">（寄与する列なし）</span>'}`;
}

// ── ベイズ状態空間（M-3・DLM）専用レンダラ ─────────────────────────────
// サーバーは μ̂ 上位 N 銘柄の最新 α/β・信用区間・α/β 経路・1期先診断を返す。
// 行クリックで銘柄を選択し、α または各 β の時系列（信用区間バンド）を Chart.js で描く。
// λ スライダー操作で効用 U=μ̂−λR_macro・Pareto 判定をクライアント側で即時再計算。
let _dlmData = null, _dlmChart = null, _dlmBubbleChart = null;
let _dlmSel = null, _dlmSeries = 'alpha', _dlmPaintTimer = null;

// bubble wrap を dynresult-macro_dlm の直前に一度だけ注入する。
function _dlmInjectBubble() {
  let wrap = document.getElementById('dlm-bubble-wrap');
  if (!wrap) {
    wrap = document.createElement('div');
    wrap.id = 'dlm-bubble-wrap';
    const target = document.getElementById('dynresult-macro_dlm');
    if (target) target.insertAdjacentElement('beforebegin', wrap);
  }
  wrap.innerHTML = _logToggleHTML('dlm-log-x', _dlmLogX) + makeChartContainer('chart-dlm-bubble', 360);
}

// λ・topN をパラメータフォームから読む（フォールバック: サーバー返却値）。
function _dlmReadUtilityParams() {
  const g = id => document.getElementById('param-macro_dlm-' + id);
  const d = _dlmData || {};
  const lamEl = g('lambda_risk'), tnEl = g('top_n');
  const lambda = lamEl && lamEl.value !== '' ? parseFloat(lamEl.value) : (d.lambda_risk ?? 1.0);
  const topN   = tnEl  && tnEl.value  !== '' ? Math.max(1, parseInt(tnEl.value)) : ((d.params && d.params.top_n) ?? 50);
  return { lambda, topN };
}

// U = μ̂ − λ × R_macro を全銘柄について計算し、Pareto 判定して U 降順に返す。
// _mrrParetoSet / _mrrAntiParetoSet は mu_raw を y 軸に使うため、mu_raw エイリアスを追加。
function _dlmRecompute() {
  const { lambda, topN } = _dlmReadUtilityParams();
  const items = (_dlmData && _dlmData.results ? _dlmData.results : [])
    .filter(r => r.r_macro != null && r.mu != null)
    .map(r => ({ ...r, mu_raw: r.mu, _u: r.mu - lambda * r.r_macro, _d: lambda * r.r_macro - r.mu }));
  const paretoSet = _mrrParetoSet(items, 'r_macro');
  const antiParetoSet = _mrrAntiParetoSet(items, 'r_macro');
  items.forEach(it => {
    it._pareto = paretoSet.has(it.edinet_code);
    it._anti_pareto = antiParetoSet.has(it.edinet_code);
  });
  items.sort((a, b) => b._u - a._u);
  return { lambda, topN, all: items, top: items.slice(0, topN) };
}

// μ̂ × R_macro バブルチャート（効率的フロンティア付き）。
function _dlmPaintBubbleChart(v) {
  _keepRepaint('dlm-bubble', () => _dlmPaintBubbleChart(v));
  const canvas = document.getElementById('chart-dlm-bubble');
  if (!canvas || !window.Chart) return;
  if (_dlmBubbleChart) { _dlmBubbleChart.destroy(); _dlmBubbleChart = null; }
  const pts = v.all;
  if (!pts.length) { _toggleChartEmpty(canvas, 'r_macro'); return; }
  _hideChartEmpty(canvas);
  const topSet = new Set(v.top.map(p => p.edinet_code));
  const us = pts.map(p => p._u);
  const uMin = Math.min(...us), uMax = Math.max(...us);
  const logRange = _dlmLogX ? _mrrLogAxisRange(pts, 'r_macro') : {};
  const useLogX = logRange.min != null;
  const xRange = useLogX ? logRange : _mrrAxisRange(pts, 'r_macro');
  const yRange = _mrrAxisRange(pts, 'mu_raw');
  const G = _mrrGeom(pts, 'r_macro', xRange, yRange, useLogX);
  const bubble = pts.map((p, i) => ({
    x: G.geo[i].x, y: G.geo[i].y,
    r: (p._pareto || p._anti_pareto) ? 6 : (topSet.has(p.edinet_code) ? 5 : 3),
    _p: p, _clip: G.geo[i].clip,
  }));
  const antiDs = pts.filter(q => q._anti_pareto).map(q => q._d);
  const dMax = antiDs.length ? Math.max(...antiDs) : 1;
  const bg = pts.map(p =>
    p._anti_pareto
      ? _mrrDColor(p._d, 0, dMax, 0.75)
      : _mrrUColor(p._u, uMin, uMax, topSet.has(p.edinet_code) ? 0.9 : 0.55)
  );
  const border = pts.map(p => p._pareto ? cssVar('--val-up-text') : p._anti_pareto ? cssVar('--val-down-text') : topSet.has(p.edinet_code) ? cssVarAlpha('--text', 0.9) : cssVarAlpha('--text-secondary', 0.3));
  const bw = pts.map(p => (p._pareto || p._anti_pareto) ? 2.5 : topSet.has(p.edinet_code) ? 1.2 : 0.4);
  const front     = pts.filter(p => p._pareto).sort((a, b) => a.r_macro - b.r_macro).map(p => _mrrLineXY(p, 'r_macro', xRange, useLogX));
  const antiFront = pts.filter(p => p._anti_pareto).sort((a, b) => a.r_macro - b.r_macro).map(p => _mrrLineXY(p, 'r_macro', xRange, useLogX));
  _dlmBubbleChart = new Chart(canvas, {
    type: 'bubble',
    data: {
      datasets: [
        { label: '全銘柄', data: bubble, backgroundColor: bg, borderColor: border, borderWidth: bw, pointStyle: G.styles, rotation: G.rots },
        { label: '効率的フロンティア（買い）', data: front, type: 'line', clip: 0, borderColor: cssVar('--val-up-text'), borderWidth: 1.5, pointRadius: 0, fill: false, tension: 0.3, order: 0 },
        { label: '非効率的フロンティア（売り）', data: antiFront, type: 'line', clip: 0, borderColor: cssVar('--val-down-text'), borderWidth: 1.5, pointRadius: 0, fill: false, tension: 0.3, order: 0 },
      ]
    },
    options: {
      responsive: true, maintainAspectRatio: false, animation: { duration: 0 },
      plugins: {
        legend: { display: false },
        tooltip: { callbacks: { label: ctx => {
          const p = ctx.raw._p;
          if (!p) return '';
          return [
            `${esc(p.company_name || p.edinet_code)} (${esc(p.sec_code || '')})`,
            `μ̂=${(p.mu * 100).toFixed(1)}%  R_macro=${p.r_macro != null ? (p.r_macro * 100).toFixed(2) + '%' : '-'}  U=${p._u != null ? p._u.toFixed(3) : '-'}`,
            ctx.raw._clip ? '▲ 軸範囲外（チャート端に境界表示）' : '',
            p._pareto ? '★ 効率的フロンティア（買い）' : p._anti_pareto ? '▼ 非効率的フロンティア（売り）' : '',
          ].filter(Boolean);
        }}}
      },
      scales: {
        x: { type: useLogX ? 'logarithmic' : 'linear', title: { display: true, text: 'R_macro マクロ起因リスク（年率化）', color: cssVar('--text-secondary'), font: { size: 11 } }, grid: { color: cssVar('--border-subtle') }, ticks: { color: cssVar('--text-muted') }, ...(xRange.min != null ? { min: xRange.min, max: xRange.max } : {}) },
        y: { title: { display: true, text: 'μ̂ 期待リターン（年率化アルファ）', color: cssVar('--text-secondary'), font: { size: 11 } }, grid: { color: cssVar('--border-subtle') }, ticks: { color: cssVar('--text-muted') }, ...(yRange.min != null ? { min: yRange.min, max: yRange.max } : {}) },
      }
    }
  });
  _mrrClipNote(canvas, G.outCount);
}

function renderMacroDlm(data) {
  _dlmData = data;
  const rows = data.results || [];
  _dlmSel = rows.length ? rows[0].edinet_code : null;
  _dlmSeries = 'alpha';
  _dlmInjectBubble();
  const v = _dlmRecompute();
  setTimeout(() => { _dlmPaintBubbleChart(v); _dlmPaintChart(); }, 0);
  return _dlmTableHTML(data, v);
}

function _dlmDiagHTML(data) {
  const d = data.diagnostics || {};
  const p = data.params || {};
  return `<div style="margin-bottom:16px;padding:12px 16px;background:var(--bg-sunken);border-radius:8px;border:1px solid var(--border-muted)">
    <div style="font-size:12px;color:var(--accent-text);font-weight:600;margin-bottom:8px">
      1期先予測診断（バーンイン除外・全 ${data.n_companies || 0} 銘柄平均）
    </div>
    <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:8px">
      <div style="padding:8px;background:var(--bg-sunken);border-radius:6px"><div style="font-size:11px;color:var(--text-muted)">校正（標準化誤差² 平均・1 が理想）</div><div style="font-size:15px;font-weight:700;color:var(--accent-text)">${d.calibration != null ? d.calibration.toFixed(3) : '-'}</div></div>
      <div style="padding:8px;background:var(--bg-sunken);border-radius:6px"><div style="font-size:11px;color:var(--text-muted)">予測 RMSE（週次リターン）</div><div style="font-size:15px;font-weight:700;color:var(--text-secondary)">${d.pred_rmse != null ? d.pred_rmse.toFixed(4) : '-'}</div></div>
      <div style="padding:8px;background:var(--bg-sunken);border-radius:6px"><div style="font-size:11px;color:var(--text-muted)">95% 信用区間カバレッジ</div><div style="font-size:15px;font-weight:700;color:${(d.coverage95 || 0) >= 0.9 ? 'var(--val-up-text)' : 'var(--status-warn-text)'}">${d.coverage95 != null ? (d.coverage95 * 100).toFixed(1) + '%' : '-'}</div></div>
    </div>
    <div style="margin-top:8px;font-size:11px;color:var(--text-muted)">δ=${p.state_discount ?? '-'} ／ β_v=${p.var_discount ?? '-'} ／ 最低 ${p.min_weeks ?? '-'} 週 ／ バーンイン ${p.burn_in_weeks ?? '-'} 週</div>
    ${(() => {
      const dropped = d.dropped_factors || [];
      if (!dropped.length) return '';
      const items = dropped.map(x => `${esc(x.label || x.feature)}（被覆 ${x.coverage != null ? (x.coverage * 100).toFixed(0) + '%' : '-'}）`).join('、');
      return `<div style="margin-top:8px;font-size:11px;color:var(--status-warn-text)">⚠ データ蓄積不足のためモデルから自動除外した factor: ${items}<span style="color:var(--text-muted)">（企業母集団は維持されます）</span></div>`;
    })()}
  </div>`;
}

function _dlmOofHTML(data) {
  const oof = data.oof_backtest || {};
  const qr  = oof.quantile_returns || [];
  const ic  = oof.rank_ic || {};
  const hasOof = qr.length > 0;
  return `
  <div style="margin-bottom:16px;padding:12px 16px;background:var(--bg-sunken);border-radius:8px;border:1px solid var(--border-muted)">
    <div style="font-size:12px;color:var(--accent-text);font-weight:600;margin-bottom:4px">
      アウトオブサンプル検証（OOF）— α_{t-1} が翌週リターンを横断順序付けするか（無リーク・1期先）
    </div>
    <div style="font-size:11px;color:var(--text-muted);margin-bottom:10px">
      DLM フィルタの1期先予測 α を月次クロスセクションで集計。M-1/M-2 の年率OOFと同枠で比較可能。
    </div>
    ${hasOof ? `
    <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:12px">
      <div style="padding:8px;background:var(--bg-sunken);border-radius:6px">
        <div style="font-size:11px;color:var(--text-muted)">rank-IC（Spearman 平均±std）</div>
        <div style="font-size:15px;font-weight:700;color:${(ic.mean||0)>0?'var(--val-up-text)':'var(--val-down-text)'}">${ic.mean!=null?ic.mean.toFixed(3):'-'}<span style="font-size:11px;color:var(--text-muted)"> ±${ic.std!=null?ic.std.toFixed(3):'-'}</span></div>
        <div style="font-size:11px;color:var(--text-muted)">${ic.n||0} fold</div>
      </div>
      <div style="padding:8px;background:var(--bg-sunken);border-radius:6px">
        <div style="font-size:11px;color:var(--text-muted)">ロングショート spread（top−bottom）</div>
        <div style="font-size:15px;font-weight:700;color:${(oof.long_short_spread||0)>0?'var(--val-up-text)':'var(--val-down-text)'}">${oof.long_short_spread!=null?(oof.long_short_spread*100).toFixed(2)+'%':'-'}</div>
      </div>
      <div style="padding:8px;background:var(--bg-sunken);border-radius:6px">
        <div style="font-size:11px;color:var(--text-muted)">hit-rate（top&gt;bottom の期）</div>
        <div style="font-size:15px;font-weight:700;color:var(--accent-text)">${oof.hit_rate!=null?(oof.hit_rate*100).toFixed(0)+'%':'-'}</div>
        <div style="font-size:11px;color:var(--text-muted)">${oof.n_periods_quantile||0} 期</div>
      </div>
    </div>
    <div style="font-size:11px;color:var(--text-secondary);margin-bottom:6px">分位別 平均実現リターン（左=最低 α → 右=最高 α・週次・期間平均）</div>
    <div style="display:flex;align-items:flex-end;gap:6px;height:92px">
      ${(() => {
        const mx = Math.max(...qr.map(Math.abs), 1e-9);
        return qr.map((v, i) => {
          const h = Math.round(Math.abs(v) / mx * 70) + 2;
          const col = v >= 0 ? 'var(--val-up-text)' : 'var(--val-down-text)';
          return `<div style="flex:1;display:flex;flex-direction:column;align-items:center;justify-content:flex-end;height:100%">
            <div style="font-size:11px;color:${col}">${(v*100).toFixed(2)}%</div>
            <div style="width:100%;height:${h}px;background:${col};border-radius:3px 3px 0 0"></div>
            <div style="font-size:11px;color:var(--text-muted);margin-top:2px">Q${i+1}</div>
          </div>`;
        }).join('');
      })()}
    </div>` : `<div style="font-size:11px;color:var(--text-muted)">OOF サンプルが期内 ${(oof.n_quantiles||5)*2} 銘柄未満のため分位を表示できません。rank-IC は ${ic.n||0} fold で算出。</div>`}
    ${_oofTopKHTML(oof, '上位K社の参考指標（α の順）')}${_mcDisplayOrderingHTML(data.oof_backtest_display)}
  </div>`;
}

// v: _dlmRecompute() の戻り値（null 可）。U / Pareto 列の注釈用。
function _dlmTableHTML(data, v) {
  const rows = data.results || [];
  const factors = data.macro_features || [];
  const labels = data.factor_labels || {};
  const seriesOpts = ['<option value="alpha">α（潜在アルファ）</option>']
    .concat(factors.map(f => `<option value="${esc(f)}">β: ${esc(labels[f] || f)}</option>`)).join('');
  const betaHead = factors.map(f => `<th>β:${esc(labels[f] || f)}</th>`).join('');
  const betaCells = r => factors.map(f => {
    const b = (r.beta_latest || {})[f] || {};
    return `<td style="text-align:right;font-family:monospace">${b.mean != null ? b.mean.toFixed(3) : '-'}</td>`;
  }).join('');
  // U / Pareto の参照マップ（r_macro 未計算銘柄は null）。
  const utilMap = {};
  if (v) v.all.forEach(it => { utilMap[it.edinet_code] = it; });
  const lambda = v ? v.lambda : null;
  const trs = rows.map((r, i) => {
    const seld = r.edinet_code === _dlmSel;
    const mu = r.mu;
    const ui = utilMap[r.edinet_code];
    const u = ui ? ui._u : null;
    const frontier = ui && ui._pareto ? '★' : ui && ui._anti_pareto ? '▼' : '';
    const frontColor = ui && ui._pareto ? 'var(--val-up-text)' : ui && ui._anti_pareto ? 'var(--val-down-text)' : 'var(--text-muted)';
    // 行クリックは data-click＋委譲（インラインの onclick は CSP の script-src-attr で遮断される・#811）
    const name = r.company_name || r.edinet_code;
    const btn = _rowDetailBtn(i + 1, name,
      `data-click="_dlmSelectRow" data-arg="${esc(r.edinet_code)}" aria-controls="chart-dlm" aria-pressed="${seld}"`);
    return `<tr style="cursor:pointer;${seld ? 'background:color-mix(in srgb, var(--accent) 14%, transparent)' : ''}" data-click="_dlmSelectRow" data-arg="${esc(r.edinet_code)}">
      <td>${btn}</td>
      <td>${esc(r.sec_code || '-')}</td>
      <td style="max-width:180px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${_companyLink(r.edinet_code, name)}</td>
      <td>${esc(r.industry || '-')}</td>
      <td class="${mu > 0 ? 'text-green' : 'text-red'}" style="text-align:right;font-family:monospace">${mu != null ? (mu * 100).toFixed(1) + '%' : '-'}</td>
      <td style="text-align:right;font-family:monospace;color:var(--accent-text)">${r.r_macro != null ? (r.r_macro * 100).toFixed(2) + '%' : '-'}</td>
      <td style="text-align:right;font-family:monospace;color:${u != null && u > 0 ? 'var(--val-up-text)' : 'var(--val-down-text)'}">${u != null ? u.toFixed(3) : '-'}</td>
      <td style="text-align:center;color:${frontColor};font-weight:600">${frontier}</td>
      ${betaCells(r)}
      <td style="text-align:right;font-family:monospace">${r.pred_rmse != null ? r.pred_rmse.toFixed(4) : '-'}</td>
      <td style="text-align:right;font-family:monospace">${r.coverage95 != null ? (r.coverage95 * 100).toFixed(0) + '%' : '-'}</td>
    </tr>`;
  }).join('');
  const lambdaTag = lambda != null ? `<span class="tag" style="margin-left:6px">λ=${lambda}</span>` : '';
  return _dlmDiagHTML(data) + _dlmOofHTML(data) + `
    <div style="display:flex;align-items:center;gap:10px;margin-bottom:8px;flex-wrap:wrap">
      <div style="font-size:11px;color:var(--text-muted)">順位のボタンか行をクリックすると、下に α/β の時系列（信用区間バンド）を表示します。銘柄名は企業詳細を新しいタブで開きます${lambdaTag}</div>
      <span style="flex:1"></span>
      <label style="font-size:11px;color:var(--text-secondary)">表示系列
        <select id="dlm-series" style="margin-left:6px;background:var(--bg-sunken);color:var(--text);border:1px solid var(--border-subtle);border-radius:6px;padding:4px 6px;font-size:12px">${seriesOpts}</select>
      </label>
    </div>
    ${makeChartContainer('chart-dlm', 320)}
    <div style="overflow-x:auto"><table>
      <thead><tr><th>#</th><th>コード</th><th>銘柄名</th><th>業種</th><th>${muHeadCell(MU_HEAD.dlm, 'カルマンフィルタによる最新推定値。')}</th><th>R_macro</th><th>U=μ̂−λR</th><th>F</th>${betaHead}<th>RMSE</th><th>被覆</th></tr></thead>
      <tbody>${trs}</tbody>
    </table></div>`;
}

function _dlmPaintChart() {
  _keepRepaint('dlm', _dlmPaintChart);
  const canvas = document.getElementById('chart-dlm');
  if (!canvas || !window.Chart || !_dlmData) return;
  if (_dlmChart) { _dlmChart.destroy(); _dlmChart = null; }
  const row = (_dlmData.results || []).find(r => r.edinet_code === _dlmSel);
  if (!row || !row.path) return;
  const path = row.path;
  const ser = _dlmSeries === 'alpha' ? path.alpha : (path.beta || {})[_dlmSeries];
  if (!ser) return;
  const isAlpha = _dlmSeries === 'alpha';
  const title = isAlpha ? 'α（週次・潜在アルファ）' : ('β: ' + ((_dlmData.factor_labels || {})[_dlmSeries] || _dlmSeries));
  const band = cssVarAlpha('--accent', 0.16);
  _dlmChart = new Chart(canvas, {
    type: 'line',
    data: {
      labels: path.dates,
      datasets: [
        { label: '上限', data: ser.hi, borderColor: 'transparent', backgroundColor: band, pointRadius: 0, fill: '+1', tension: 0.2 },
        { label: '下限', data: ser.lo, borderColor: 'transparent', backgroundColor: band, pointRadius: 0, fill: false, tension: 0.2 },
        { label: title, data: ser.mean, borderColor: cssVar('--accent-text'), borderWidth: 1.6, pointRadius: 0, fill: false, tension: 0.2 },
      ]
    },
    options: {
      responsive: true, maintainAspectRatio: false, animation: { duration: 0 },
      plugins: {
        legend: { display: true, labels: { filter: it => it.text !== '上限' && it.text !== '下限' } },
        title: { display: true, text: `${esc(row.company_name || row.edinet_code)}（${esc(row.sec_code || '')}） — ${title}`, color: cssVar('--text-body'), font: { size: 12 } },
        tooltip: { mode: 'index', intersect: false },
      },
      scales: {
        x: { type: 'category', grid: { color: cssVar('--border-subtle') }, ticks: { color: cssVar('--text-muted'), maxTicksLimit: 8 } },
        y: { grid: { color: cssVar('--border-subtle') }, ticks: { color: cssVar('--text-muted') } },
      }
    }
  });
}

function _dlmRepaint() {
  if (!_dlmData) return;
  const v = _dlmRecompute();
  _dlmPaintBubbleChart(v);
  const content = document.getElementById('dynresult-content-macro_dlm');
  if (content) content.innerHTML = _dlmTableHTML(_dlmData, v);
  const sel = document.getElementById('dlm-series');
  if (sel) sel.value = _dlmSeries;          // 行クリック再描画で系列選択を保持
  setTimeout(() => _dlmPaintChart(), 0);
}
// 行クリック（_wireDelegate から呼ばれる）。選択銘柄の α/β 経路を描き直す。
function _dlmSelectRow(edinetCode) {
  // 表を描き直すとボタンが入れ替わってフォーカスが消える。キーボードで押したときは同じ銘柄のボタンへ戻す
  const refocus = document.activeElement && document.activeElement.classList.contains('row-detail');
  _dlmSel = edinetCode;
  _dlmRepaint();
  if (refocus) {
    const b = [...document.querySelectorAll('.row-detail[data-click="_dlmSelectRow"]')]
      .find(x => x.dataset.arg === edinetCode);
    if (b) b.focus();
  }
}
function _dlmScheduleRepaint() {
  if (!_dlmData) return;
  clearTimeout(_dlmPaintTimer);
  _dlmPaintTimer = setTimeout(_dlmRepaint, 80);   // λ スライダーのデバウンス
}
const _DLM_CLIENT_PARAMS = ['lambda_risk', 'top_n'];
function _dlmIsClientParam(id) {
  const prefix = 'param-macro_dlm-';
  return id.startsWith(prefix) && _DLM_CLIENT_PARAMS.includes(id.slice(prefix.length));
}
document.addEventListener('change', e => {
  if (e.target && e.target.id === 'dlm-series') { _dlmSeries = e.target.value; _dlmPaintChart(); }
  if (e.target && e.target.id && _dlmIsClientParam(e.target.id)) _dlmScheduleRepaint();
});
document.addEventListener('input', e => { if (e.target && e.target.id && _dlmIsClientParam(e.target.id)) _dlmScheduleRepaint(); });

// 汎用結果レンダラ（フォールバック）: results 配列を表に、無ければ JSON を整形表示する。
function _renderGenericResult(data) {
  if (Array.isArray(data.results) && data.results.length) {
    const cols = Object.keys(data.results[0]);
    const header = cols.map(c => `<th>${esc(c)}</th>`).join('');
    const rows = data.results.map(r =>
      `<tr>${cols.map(c => `<td>${esc(String(r[c] ?? '-'))}</td>`).join('')}</tr>`).join('');
    return `<div style="overflow-x:auto"><table><thead><tr>${header}</tr></thead><tbody>${rows}</tbody></table></div>`;
  }
  return `<pre style="color:var(--text-secondary);font-size:12px;white-space:pre-wrap">${esc(JSON.stringify(data, null, 2))}</pre>`;
}

function dl(content, name) {
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([content], {type:'text/csv'}));
  a.download = name;
  a.click();
}

// CSV出力統一: タブごとにバラバラだった export*/dl* を単一の exportCSV(name) へ集約。
// 各ビルダは対応する結果キャッシュ（gapResults 等）を読んで dl() でダウンロードする。
const CSV_EXPORTERS = {
  'gap_analysis':      exportGapCSV,
  'recommend':         exportRecommendCSV,
  'sell_ranking':      exportSellRankingCSV,
  'net_cash_analysis': exportNetCashCSV,
  'backtest':          exportBtCSV,
};
function exportCSV(name) {
  const fn = CSV_EXPORTERS[name];
  if (fn) fn();
}

// 初期化
initAuth();
initRecommend();  // おすすめ銘柄タブのプリセット取得（既存タブ用）
initSellRanking();  // 売り候補タブ: 保有入力の localStorage 復元
// 軽量モード判定を先に解決してから動的タブを生成（重い回帰の無効化に必要）
initLightMode().then(() => initPlugins()).then(refreshBatchActivity);
preflight();

// data 属性ハンドラ用ヘルパ（this=対象要素）
function syncVal(){ const el=document.getElementById(this.dataset.target); if(el) el.textContent = this.value; }
function syncWVal(){ const el=document.getElementById(this.dataset.target); if(el) el.textContent = parseFloat(this.value).toFixed(1); }


// ===== CSP: インラインハンドラ撤廃のためのイベント委譲ディスパッチャ =====
// 要素の data-click / data-change / data-input / data-keydown = 呼び出す関数名、
// data-arg / data-arg2 = 引数（'true'/'false' は真偽値に変換）。委譲のため動的生成要素にも有効。
// fn.apply(el, args) により this=要素 を保存する（インラインハンドラ互換）。
function _coerceArg(v){ if(v===undefined) return undefined; if(v==='true') return true; if(v==='false') return false; return v; }
function _wireDelegate(eventType, key){
  document.addEventListener(eventType, function(e){
    const el = e.target.closest('[data-'+key+']');
    if(!el) return;
    // 行の中のリンク（銘柄名→企業詳細）はリンクとしてだけ働かせ、行の data-click を起こさない（#1176）
    const link = e.target.closest('a[href]');
    if(link && link !== el && el.contains(link)) return;
    const fn = window[el.dataset[key]];
    if(typeof fn !== 'function') return;
    const args=[];
    if('arg' in el.dataset)  args.push(_coerceArg(el.dataset.arg));
    if('arg2' in el.dataset) args.push(_coerceArg(el.dataset.arg2));
    fn.apply(el, args);
  });
}
['click','change','input','keydown'].forEach(function(ev){ _wireDelegate(ev, ev); });
