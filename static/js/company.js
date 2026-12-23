function apiBase(){return '';}


// ── 数値フォーマット ──────────────────────────────────────────
// 億への換算（toOku / mnToOku）は common.js にある。
function fmtNum(v, digits=1){ return (v==null || isNaN(v)) ? '—' : Number(v).toLocaleString('ja-JP',{maximumFractionDigits:digits}); }
function fmtPct(v){ return (v==null || isNaN(v)) ? '—' : Number(v).toFixed(1) + '%'; }
function fmtX(v){ return (v==null || isNaN(v)) ? '—' : Number(v).toFixed(2) + '倍'; }

// ── TOPIX 移行措置・新規採用の事実と日程（#1013）──────────────────────────────
// 注記の文言と日付の欄（確定していない回は「公式資料で確認中」）はサーバが作る。ここは並べるだけ。
// 台帳が読めなければバナー、対象の社でなければ何も出さない。
function indexEventDetail(ev, meta){
  if (!ev) return indexEventsNote(meta);
  const steps = (ev.schedule || []).map(s =>
    `<span class="tag">第${Number(s.m)}回 ${esc(s.date_text)} 係数 ${Number(s.coefficient).toFixed(3)}</span>`).join('');
  return `<div class="chart-note warn">${esc(ev.note)}</div>`
    + (steps ? `<div class="co-meta" style="margin-top:6px">${steps}</div>` : '');
}

// 売買の成立状況の警告（#1471）。値付きなし・売買が少ない社だけ API が返す（他は null）
function liquidityNote(liq){
  if (!liq) return '';
  const last = liq.last_traded_date
    ? `最後に売買が成立した日: ${esc(liq.last_traded_date)}。`
    : '取得済みの株価には、売買が成立した日がありません。';
  const head = liq.status === 'none'
    ? 'この株価は長期間売買がなく、割安指標は参考になりません。'
    : `直近${Number(liq.window_bdays)}営業日のうち売買が成立したのは ${Number(liq.n_traded)} 日だけです。株価と割安指標は実際に取引できる値と離れている可能性があります。`;
  return `<div class="chart-note warn">${head}${last}</div>`;
}

// 買う前の確認 3 点（buy_checks.py・#1540）。判定も文もサーバーが作る（朝の買い候補の印と同じ関数）。ここは表示だけ
const CHECK_CLASS = {stop: ' tag-amber', check: '', ok: ' tag-none'};
function buyChecks(c){
  if (!c) return '';
  const rows = c.items.map(i => `<li><span class="tag${CHECK_CLASS[i.level] || ''}">${esc(i.label)}</span>`
    + `<b>${esc(i.title)}</b><span>${esc(i.text)}</span></li>`).join('');
  return '<section class="chart-card buy-checks" aria-labelledby="buy-checks-title">'
    + `<h2 class="chart-title" id="buy-checks-title">買う前の確認</h2><ul>${rows}</ul><p class="chart-note">${esc(c.note)}</p></section>`;
}

// 財務を外貨で報告する社の注記（#1507）。該当する社だけ API が通貨コードを返す（他は null）
const CURRENCY_NAMES = {USD: '米ドル'};
function foreignCurrencyNote(code){
  if (!code) return '';
  const name = esc(CURRENCY_NAMES[code] || code);
  return `<div class="chart-note warn">財務を${name}で報告している会社です。${name}で報告した年度は、その数字をそのまま円として表示しているので、金額と、PER・PBR など株価と比べる指標、理論値と乖離率は正しくありません。`
    + 'ランキング・推奨・スクリーニングからは外しています。</div>';
}

// 12か月でない決算（決算期変更・#1473）。月数は API が前の通期の期末日との差から出す（不明は null＝12か月扱い）
function isShortPeriod(r){ return r.period_months != null && r.period_months !== 12; }
// 0 は 1 か月未満（書類どおりの数日の決算・#1483）。月数で割れないので 12 か月換算は出さない
function monthsText(m){ return Number(m) === 0 ? '1か月未満' : `${m}か月`; }
function yearLabel(r){ return isShortPeriod(r) ? `${r.year}（${monthsText(r.period_months)}）` : String(r.year); }
function shortPeriodNote(r){
  if (!isShortPeriod(r)) return '';
  const m = Number(r.period_months);
  const ann = v => (m <= 0 || v == null || isNaN(v)) ? null : fmtNum(toOku(v * 12 / m), 2);
  const rev = ann(r.pl.revenue), op = ann(r.pl.operating_profit);
  const parts = [rev && `売上高 約${rev}億円`, op && `営業利益 約${op}億円`].filter(Boolean);
  return `<div class="chart-note warn">${esc(String(r.year))}年の決算は${m === 0 ? '1か月に満たない期間' : `${m}か月分`}です（決算期の変更）。`
    + (parts.length ? `12か月に換算すると${parts.join('・')}です。` : '')
    + '前年との比較や業種内の比較は参考になりません。純利益・1株利益は換算していません。理論値と乖離率は出していません。</div>';
}

// ── Chart.js ダークテーマ既定 ────────────────────────────────
if (window.Chart){
  Chart.defaults.color = cssVar('--text-secondary');
  Chart.defaults.borderColor = cssVar('--border-subtle');
  Chart.defaults.font.family = "'Segoe UI', sans-serif";
  Chart.defaults.font.size = 11;
}
const charts = {};
function destroyCharts(){ for (const k in charts){ if (charts[k]){ charts[k].destroy(); delete charts[k]; } } }
let curCompany = {code:null, industry:null, sec_code:null, name:null, latest:null};
let peersLoaded = false;

const baseOpts = (extra={}) => ({
  responsive:true, maintainAspectRatio:false,
  interaction:{mode:'index', intersect:false},
  plugins:{ legend:{labels:{color:cssVar('--text-body'), boxWidth:12, padding:14}},
            tooltip:{backgroundColor:cssVar('--bg-sunken'), borderColor:cssVar('--border'), borderWidth:1, padding:10} },
  scales:{ x:{ ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
           y:{ ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} } },
  ...extra
});

// ── 企業コードを URL から取得 ────────────────────────────────
function currentCode(){
  // /company/{edinet_code} の {edinet_code} を抽出。
  // EDINET コードは E+数字（実データは E+5桁、例: E02167）。桁数を固定せずパスセグメントをそのまま取得する。
  const m = location.pathname.match(/^\/company\/([^\/?#]+)/);
  return m ? decodeURIComponent(m[1]) : null;
}

// ── 検索（combobox: フォーカスは入力欄に置いたまま、↑↓で候補を選び Enter で開く） ──
let searchTimer = null;
let shownQuery = null;   // 一覧に出ている結果がどの語に対するものか（Enter が古い語の結果を開かないため）
let activeIdx = -1;
const searchInput = document.getElementById('search-input');
const searchResults = document.getElementById('search-results');

function searchOptions(){ return [...searchResults.querySelectorAll('.search-item[data-code]')]; }
function openCompany(el){ location.href = '/company/' + el.dataset.code; }
function setActiveOption(i){
  const opts = searchOptions();
  activeIdx = i;
  opts.forEach((el, k) => el.setAttribute('aria-selected', k === i ? 'true' : 'false'));
  if (i >= 0 && opts[i]){
    searchInput.setAttribute('aria-activedescendant', opts[i].id);
    opts[i].scrollIntoView({block:'nearest'});
  } else {
    searchInput.removeAttribute('aria-activedescendant');
  }
}
function openResults(){ searchResults.classList.add('show'); searchInput.setAttribute('aria-expanded', 'true'); }
function closeResults(){
  searchResults.classList.remove('show');
  searchInput.setAttribute('aria-expanded', 'false');
  setActiveOption(-1);
}

searchInput.addEventListener('input', () => {
  clearTimeout(searchTimer);
  const q = searchInput.value.trim();
  if (q.length < 1){ closeResults(); searchResults.innerHTML=''; shownQuery = null; return; }
  searchTimer = setTimeout(() => runSearch(q), 250);
});
searchInput.addEventListener('keydown', (e) => {
  const opts = searchOptions();
  if (e.key === 'ArrowDown' || e.key === 'ArrowUp'){
    if (!opts.length) return;
    e.preventDefault();
    const step = e.key === 'ArrowDown' ? 1 : -1;
    if (!searchResults.classList.contains('show')) openResults();
    setActiveOption(activeIdx < 0 ? (step > 0 ? 0 : opts.length - 1)
                                  : (activeIdx + step + opts.length) % opts.length);
  } else if (e.key === 'Enter'){
    const q = searchInput.value.trim();
    if (!q) return;
    e.preventDefault();
    if (activeIdx >= 0 && opts[activeIdx]){ openCompany(opts[activeIdx]); return; }
    if (shownQuery === q && opts.length){ openCompany(opts[0]); return; }
    // 今の語の結果がまだ出ていない。待たずに引くが、開くかは結果を見た人が決める
    clearTimeout(searchTimer);
    runSearch(q);
  } else if (e.key === 'Escape' || e.key === 'Tab'){
    closeResults();
  }
});
document.addEventListener('click', (e) => {
  if (!e.target.closest('.search-wrap')) closeResults();
});

async function runSearch(q){
  try{
    const d = await apiFetch('/api/companies?limit=20&q=' + encodeURIComponent(q));
    if (!d) return;
    if (q !== searchInput.value.trim()) return;   // 遅れて届いた古い語の結果は捨てる
    shownQuery = q;
    if (!d.items || d.items.length === 0){
      searchResults.innerHTML = '<div class="search-item" style="color:var(--text-muted);cursor:default">該当する企業がありません</div>';
      setActiveOption(-1);
      openResults();
      return;
    }
    searchResults.innerHTML = d.items.map((c, i) => `
      <div class="search-item" role="option" id="search-opt-${i}" aria-selected="false" data-code="${esc(c.edinet_code)}">
        <span class="code">${esc(c.sec_code || '----')}</span>
        <span>${esc(c.name)}</span>
        <span class="ind">${esc(c.industry || '')}</span>
      </div>`).join('');
    searchResults.querySelectorAll('.search-item[data-code]').forEach(el => {
      el.addEventListener('click', () => openCompany(el));
    });
    setActiveOption(-1);
    openResults();
  }catch(e){ showNotif('検索に失敗しました: ' + e.message); }
}

// ── タブ（role=tab。Tab キーは選択中のタブにだけ止まり、列の中は ←→/Home/End で動く） ──
const tabs = [...document.querySelectorAll('.tab')];
function selectTab(t, focus){
  tabs.forEach(x => {
    const on = x === t;
    x.classList.toggle('active', on);
    x.setAttribute('aria-selected', on ? 'true' : 'false');
    x.tabIndex = on ? 0 : -1;
  });
  document.querySelectorAll('.panel').forEach(x => x.classList.remove('active'));
  document.getElementById('panel-' + t.dataset.tab).classList.add('active');
  if (focus) t.focus();
  // 開いているタブを URL に残す（再読込・共有で同じタブへ戻る・#1213）。履歴は積まない
  urlStateSet({ tab: t.dataset.tab });
  // 同業比較は企業（業種）が分かってから引く。URL から戻した直後はまだ読み込み前なので、
  // そのときは loadCompany の終わりが引く（ここで引くと「業種データが無い」と誤って出る）
  if (t.dataset.tab === 'peer' && !peersLoaded && curCompany.code) loadPeers();
}
tabs.forEach((t, i) => {
  t.addEventListener('click', () => selectTab(t, false));
  t.addEventListener('keydown', (e) => {
    const n = tabs.length;
    const j = e.key === 'ArrowRight' ? (i + 1) % n
            : e.key === 'ArrowLeft'  ? (i - 1 + n) % n
            : e.key === 'Home'       ? 0
            : e.key === 'End'        ? n - 1
            : -1;
    if (j < 0) return;
    e.preventDefault();
    selectTab(tabs[j], true);
  });
});
// URL の ?tab= を戻す。一覧に無い値は無視して既定（業績）で開く
{
  const urlTab = urlStateGet('tab');
  const t = tabs.find(x => x.dataset.tab === urlTab);
  if (t) selectTab(t, false);
}

// ── 粒度セレクタ（粗 / 中 / 細）共通配線。BS・PL・CF で再利用 ──────────
function wireGran(sel, onPick){
  const btns = document.querySelectorAll(sel + ' .seg-btn');
  btns.forEach(btn => {
    btn.addEventListener('click', () => {
      if (btn.classList.contains('active')) return;
      btns.forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      onPick(btn.dataset.gran);
    });
  });
}
wireGran('#bs-gran', g => { bsGran = g; drawBS(); });
wireGran('#pl-gran', g => { plGran = g; drawPL(); });
wireGran('#cf-gran', g => { cfGran = g; drawCF(); });

// 株価の解像度トグル（data-res）。seg-btn の active 切替は wireGran と同様。
(function wirePriceRes(){
  const btns = document.querySelectorAll('#price-res .seg-btn');
  btns.forEach(btn => {
    btn.addEventListener('click', () => {
      if (btn.classList.contains('active')) return;
      btns.forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      priceRes = btn.dataset.res;
      if (priceCode) loadPriceHistory(priceCode, priceRes);
    });
  });
})();

// ── URL の会社を開く ─────────────────────────────────────────
// 証券コードは 4 桁で、英字が入る会社もある（130A の形）
const SEC_CODE_RE = /^[0-9][0-9A-Z]{3}$/;
function showEmpty(title, text){
  const empty = document.getElementById('empty-state');
  empty.style.display = 'block';
  empty.querySelector('.big').textContent = title;
  empty.querySelector('div:last-child').textContent = text;
}
function showNoCompany(code){
  showEmpty('会社が見つかりません',
    `「${code}」に当たる会社がありません。上の検索欄に、社名か証券コード（4 桁）を入れて探してください。`);
}
// /company/<証券コード>（手で打った URL など）なら、その会社の画面へ移る（#1544）。履歴は置き換える——
// 積むと、戻るを押すたびに証券コードの URL へ戻り、またここへ移ってくる
async function openFromUrl(code){
  const sec = code.trim().toUpperCase();
  if (!SEC_CODE_RE.test(sec)) return loadCompany(sec);
  showEmpty('会社を探しています…', sec);
  try{
    const d = await apiFetch('/api/companies?limit=20&q=' + encodeURIComponent(sec));
    if (!d) return;             // 401 はログインへ移る
    const hit = d.items.find(c => c.sec_code === sec);
    if (hit) location.replace('/company/' + encodeURIComponent(hit.edinet_code) + location.search);
    else showNoCompany(sec);
  }catch(e){ showEmpty('読み込みに失敗しました', e.message); }
}

// ── 企業データ読み込み・描画 ─────────────────────────────────
async function loadCompany(code){
  const empty = document.getElementById('empty-state');
  const view  = document.getElementById('company-view');
  empty.style.display = 'block';
  empty.querySelector('.big').innerHTML = '<span class="spinner"></span> 読み込み中…';
  empty.querySelector('div:last-child').textContent = code;
  view.style.display = 'none';

  let d;
  try{
    d = await apiFetch('/api/financials/' + encodeURIComponent(code));
  }catch(e){
    if (e.status === 404) showEmpty('財務データが見つかりません', `企業コード ${code} の財務レコードがありません。`);
    else if (e.status === 400) showNoCompany(code);   // コードの形ではない（証券コードは openFromUrl が先に受け持つ）
    else showEmpty('読み込みに失敗しました', e.message);
    return;
  }
  if (!d || !d.records || d.records.length === 0){
    empty.querySelector('.big').textContent = '財務データが見つかりません';
    return;
  }

  const recs = d.records;                 // year 昇順（API 側でソート済み）
  const latest = recs[recs.length - 1];
  const labels = recs.map(yearLabel);
  curCompany = { code: code, industry: latest.industry, sec_code: latest.sec_code, name: latest.company_name, latest: latest };
  // URL から「同業比較」で開いたときは、企業が分かったここで初めて引く（selectTab の注記）
  if (document.querySelector('.tab.active')?.dataset.tab === 'peer' && !peersLoaded) loadPeers();

  // ヘッダ
  document.getElementById('co-name').textContent = latest.company_name || code;
  document.title = (latest.company_name || code) + ' | 企業詳細';
  document.getElementById('co-meta').innerHTML = [
    latest.sec_code ? `<span class="tag code">${esc(latest.sec_code)}</span>` : '',
    `<span class="tag code">${esc(code)}</span>`,
    latest.industry ? `<span class="tag">${esc(latest.industry)}</span>` : '',
    d.market ? `<span class="tag">${esc(d.market === 'PRO Market' ? 'TOKYO PRO Market' : d.market)}</span>` : '',
    indexEventBadge(d.index_event).trim(),
  ].join('');
  document.getElementById('co-index-event').innerHTML = indexEventDetail(d.index_event, d.index_events);
  document.getElementById('co-liquidity').innerHTML = liquidityNote(d.liquidity)
    + (d.market === 'PRO Market'
       ? '<div class="chart-note warn">TOKYO PRO Market の銘柄です。一般の個人投資家は買い注文を出せません。</div>'
       : '')
    + foreignCurrencyNote(d.reporting_currency)
    + shortPeriodNote(latest);

  document.getElementById('co-buy-checks').innerHTML = buyChecks(d.buy_checks);

  // サマリーカード（最新年度）
  const _emp = latest.nonfin?.employees;
  const _sh  = latest.nonfin?.issued_shares;
  const cards = [
    {label:`売上高 (${latest.year}${isShortPeriod(latest) ? `・${monthsText(latest.period_months)}` : ''})`, value: fmtNum(toOku(latest.pl.revenue)), sub:'億円'},
    {label:'営業利益', value: fmtNum(toOku(latest.pl.operating_profit)), sub:'億円'},
    {label:'営業利益率', value: fmtPct(latest.pl.op_margin), sub:''},
    {label:'純利益', value: fmtNum(toOku(latest.pl.net_income)), sub:'億円'},
    {label:'ROE', value: fmtPct(latest.val.roe), sub:''},
    {label:'自己資本比率', value: fmtPct(latest.bs.equity_ratio), sub:''},
    {label:'PER', value: fmtX(latest.val.per), sub:''},
    {label:'PBR', value: fmtX(latest.val.pbr), sub:''},
    {label:'従業員数', value: (_emp!=null ? fmtNum(_emp, 0) : '—'), sub:'人'},
    {label:'発行済株式数', value: (_sh!=null ? fmtNum(_sh/1e6, 0) : '—'), sub:'百万株'},
  ];
  document.getElementById('summary-cards').innerHTML = cards.map(c => `
    <div class="stat-card">
      <div class="stat-label">${esc(c.label)}</div>
      <div class="stat-value">${esc(c.value)}</div>
      ${c.sub ? `<div class="stat-sub">${esc(c.sub)}</div>` : ''}
    </div>`).join('');

  destroyCharts();
  renderPerf(labels, recs);
  renderMargin(labels, recs);
  renderBS(labels, recs);
  renderCF(labels, recs);
  renderPsh(labels, recs);
  renderDiv(labels, recs);
  renderValRatio(labels, recs);
  renderMcap(labels, recs);
  renderZscore(latest);
  renderNC(labels, recs);
  renderPPE(labels, recs);
  renderProfitStages(labels, recs);
  renderRdDep(labels, recs);

  empty.style.display = 'none';
  view.style.display = 'block';

  // 株価（別ソース・取得失敗してもページは表示する）。初期は日次(6M)。
  priceCode = code;
  loadPriceHistory(code, priceRes);
}

// ── 株価チャート: 解像度トグル（6M日次 / 全期間週次）────────────────────
let priceCode = null;
let priceRes  = 'daily';

async function loadPriceHistory(code, res){
  // daily は直近約6か月（窓内全件）、weekly は全履歴。days は上限側に広く取る。
  const days = res === 'weekly' ? 520 : 400;
  try {
    const hist = await apiFetch('/api/stock/history/' + encodeURIComponent(code)
                                + '?days=' + days + '&resolution=' + res);
    renderPrice(hist || []);
  } catch(e) {
    renderPrice([]);
  }
}

// ── PL：売上高を費用・利益に分解した積み上げ棒（BS と同じ手法）──
//  信頼できる revenue / operating_profit / net_income / cost_of_sales / sga を軸に分解。
//  stored gross_profit は IFRS で不正値があるため使わない。どの粒度でも棒の合計＝売上高。
let plState = { labels:null, recs:null };
let plGran  = 'medium';

function plDatasets(recs, level){
  const num = v => { const x = toOku(v); return (x==null || isNaN(x)) ? 0 : x; };
  const rev = r => num(r.pl.revenue);
  const cos = r => num(r.pl.cost_of_sales);
  const sga = r => num(r.pl.sga);
  const op  = r => num(r.pl.operating_profit);
  const profit = r => Math.max(0, num(r.pl.net_income));   // 純利益（損失は0クランプ）
  // 残差は非負クランプ。profit を基準に各段を算出し、合計が売上高になるよう補正。
  const costTotal = r => Math.max(0, rev(r) - profit(r));                       // 粗: 総費用
  const otherToNi = r => Math.max(0, rev(r) - cos(r) - sga(r) - profit(r));     // 中: その他費用・税金等
  const otherOpEx = r => Math.max(0, rev(r) - cos(r) - sga(r) - op(r));         // 細: その他営業費用
  const nonOpTax  = r => Math.max(0, op(r) - profit(r));                        // 細: 営業外・特別・税金等

  const C = { cos:cssVar('--chart-slate'), sga:cssVar('--chart-amber'), other:cssVar('--text-secondary'), nonop:cssVar('--chart-orange'), profit:cssVar('--chart-green'), cost:cssVar('--text-muted') };
  const bar = (label, color, fn) =>
    ({ label, backgroundColor:color, stack:'pl', borderRadius:2, data:recs.map(fn) });

  // 下→上の順。費用を底に積み、純利益を最上部に置く。
  if (level === 'coarse'){
    return [ bar('総費用', C.cost, costTotal), bar('純利益', C.profit, profit) ];
  }
  if (level === 'fine'){
    return [
      bar('売上原価',             C.cos,    cos),
      bar('販管費',               C.sga,    sga),
      bar('その他営業費用',       C.other,  otherOpEx),
      bar('営業外・特別・税金等', C.nonop,  nonOpTax),
      bar('純利益',               C.profit, profit),
    ];
  }
  // medium
  return [
    bar('売上原価',         C.cos,    cos),
    bar('販管費',           C.sga,    sga),
    bar('その他費用・税金等', C.other,  otherToNi),
    bar('純利益',           C.profit, profit),
  ];
}

// 棒の合計が売上高を上回る年の理由（#897）。描画から切り離した純関数。
// 残差は 0 で切って積むので、純利益が営業利益を上回る年（営業外・特別の利益が大きい）や、内訳が
// 空欄（0 として積む）の年も棒が売上高を超える。それを「データの基準の食い違い」と出さない。
// 判定の順: 内訳が無い → 基準の食い違い（営業利益 > 売上高 − 売上原価。1つの基準の行ではありえない。
// #852 型の「単体の売上と連結の費用」は純利益 > 営業利益や原価 > 売上にも当たるので先に見る）→
// 純利益 > 営業利益 → 売上総利益の赤字 → どれでもなければ基準の食い違い。
const PL_OVER_REASONS = [
  ['missing',   '内訳が無い（売上原価・販管費・営業利益のどれかが未収集）'],
  ['netOverOp', '純利益が営業利益を上回る（営業外・特別の利益が大きい）'],
  ['grossLoss', '売上総利益の赤字（売上原価が売上高を上回る）'],
  ['basis',     'データの基準の食い違い（単体の売上と連結の費用など）'],
];
// 粒度ごとに積み方が使う内訳（粗は総費用＝売上高−純利益だけで内訳を使わない）
const PL_PARTS_BY_LEVEL = {
  coarse: [],
  medium: ['cost_of_sales', 'sga'],
  fine:   ['cost_of_sales', 'sga', 'operating_profit'],
};

function plOverReason(rec, level){
  const val = k => toOku(rec.pl[k]);   // 空欄は null（0 に丸める前の値で見る）
  if ((PL_PARTS_BY_LEVEL[level] || []).some(k => val(k) == null)) return 'missing';
  const rev = val('revenue'), cos = val('cost_of_sales');
  const op = val('operating_profit'), ni = val('net_income');
  if (rev != null && cos != null && op != null && op > rev - cos) return 'basis';
  if (op != null && ni != null && ni > op) return 'netOverOp';
  if (cos != null && rev != null && cos > rev) return 'grossLoss';
  return 'basis';
}

// 注記の文。理由ごとに年をまとめ、理由は PL_OVER_REASONS の順に並べる。`over` は [年, 理由] の並び。
function plOverNote(over){
  if (!over.length) return '';
  const parts = PL_OVER_REASONS
    .map(([key, text]) => [over.filter(([, r]) => r === key).map(([y]) => y), text])
    .filter(([years]) => years.length)
    .map(([years, text]) => `${years.join('・')}年: ${text}`);
  return `※ 棒の高さが売上高と一致しない年があります（費用と利益の合計が売上高を上回るため）。${parts.join('／')}`;
}

function renderPerf(labels, recs){
  plState = { labels, recs };
  drawPL();
}

function drawPL(){
  _keepRepaint('perf', drawPL);
  const { labels, recs } = plState;
  if (!recs) return;
  if (charts.perf){ charts.perf.destroy(); }
  const datasets = plDatasets(recs, plGran);
  // 棒の合計が売上高を上回る年を、理由（plOverReason）付きで注記する。残差は非負に丸めるので、
  // 内訳の空欄・純利益 > 営業利益・売上総利益の赤字・データの基準の食い違い（単体の売上と連結の
  // 費用・#852）があると、黙って「棒＝売上高」が崩れる。
  const over = [];
  labels.forEach((y, i) => {
    const rev = toOku(recs[i].pl.revenue);
    if (rev == null || isNaN(rev) || rev <= 0) return;
    const total = datasets.reduce((s, ds) => s + (ds.data[i] || 0), 0);
    if (total > rev * 1.001) over.push([y, plOverReason(recs[i], plGran)]);
  });
  const warn = document.getElementById('pl-mismatch');
  if (warn){
    warn.hidden = over.length === 0;
    warn.textContent = plOverNote(over);
  }
  datasets.push({ label:'営業利益率(%)', type:'line', data:recs.map(r=>r.pl.op_margin), yAxisID:'y1',
    borderColor:cssVar('--chart-amber'), backgroundColor:cssVar('--chart-amber'), tension:.3, pointRadius:3, order:0 });

  charts.perf = new Chart(document.getElementById('chart-perf'), {
    type:'bar',
    data:{ labels, datasets },
    options: baseOpts({
      plugins:{
        legend:{ labels:{ color:cssVar('--text-body'), boxWidth:12, padding:10 } },
        tooltip:{ backgroundColor:cssVar('--bg-sunken'), borderColor:cssVar('--border'), borderWidth:1, padding:10,
          callbacks:{ label:(ctx)=>{
            const ds = ctx.dataset, v = ctx.parsed.y;
            if (ds.yAxisID === 'y1') return ` ${ds.label}: ${fmtNum(v)}%`;
            const rev = toOku(plState.recs[ctx.dataIndex].pl.revenue) || 0;
            const pct = rev > 0 ? (v / rev * 100) : null;
            return ` ${ds.label}: ${fmtNum(v)} 億円` + (pct!=null ? `（${fmtNum(pct)}%）` : '');
          }}}
      },
      scales:{
        x:{ stacked:true, ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
        y:{ stacked:true, title:{display:true, text:'億円', color:cssVar('--text-muted')}, ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
        y1:{ position:'right', title:{display:true, text:'%', color:cssVar('--text-muted')}, ticks:{color:cssVar('--chart-amber')}, grid:{drawOnChartArea:false} },
      }
    })
  });
}

function renderMargin(labels, recs){
  _keepRepaint('margin', () => renderMargin(labels, recs));
  const ctx = document.getElementById('chart-margin');
  charts.margin = new Chart(ctx, {
    type:'line',
    data:{ labels, datasets:[
      {label:'営業利益率(%)', data:recs.map(r=>r.pl.op_margin), borderColor:cssVar('--chart-amber'), backgroundColor:cssVar('--chart-amber'), tension:.3, pointRadius:3},
      {label:'純利益率(%)', data:recs.map(r=>r.pl.net_margin), borderColor:cssVar('--chart-green'), backgroundColor:cssVar('--chart-green'), tension:.3, pointRadius:3},
    ]},
    options: baseOpts()
  });
}

// ── BS：借方（資産）／貸方（負債・純資産）を並べた2本の積み上げ棒 ──
//  粒度（粗/中/細）で内訳の細かさを切り替える。バフェットコード型の対比表示。
//  どの粒度でも 資産バー = 負債純資産バー = 総資産 になるよう各セグメントを補正。
let bsState = { labels:null, recs:null };
let bsGran  = 'medium';   // 'coarse' | 'medium' | 'fine'

function bsDatasets(recs, level){
  // 各アクセサは「億円」を返す（NULL は 0 扱い）
  const num = v => { const x = toOku(v); return (x==null || isNaN(x)) ? 0 : x; };
  const ta   = r => num(r.bs.total_assets);
  const ca   = r => num(r.bs.current_assets);
  const cash = r => Math.min(num(r.bs.cash), ca(r));     // 現金は流動資産に収める
  const te   = r => num(r.bs.total_equity);
  // 有利子負債は API が返す合計と短期側の小計を読む（構成要素をここで足さない＝D/E の分子と同じ値・#926）
  const ibd  = r => num(r.bs.interest_bearing_debt);
  const ibdC = r => Math.min(num(r.bs.interest_bearing_debt_current), ibd(r));
  // 資産側（合計＝総資産になるよう各内訳をクランプ＋残差で帳尻）
  const fixed   = r => Math.max(0, ta(r) - ca(r));      // 固定資産
  const otherCa = r => Math.max(0, ca(r) - cash(r));    // その他流動資産（粗/中）
  // 流動内訳（細）: 現金→売上債権→棚卸→その他。合計は ca に収める。
  const recvC   = r => Math.min(num(r.bs.receivables), Math.max(0, ca(r) - cash(r)));
  const invyC   = r => Math.min(num(r.bs.inventory),   Math.max(0, ca(r) - cash(r) - recvC(r)));
  const otherCaF= r => Math.max(0, ca(r) - cash(r) - recvC(r) - invyC(r));
  // 固定内訳: 有形→無形→投資その他→その他固定。合計は fixed に収める。
  const ppeC    = r => Math.min(num(r.bs.ppe_total), fixed(r));
  const intgC   = r => Math.min(num(r.bs.intangible_assets), Math.max(0, fixed(r) - ppeC(r)));
  const invoC   = r => Math.min(num(r.bs.investments_other_assets), Math.max(0, fixed(r) - ppeC(r) - intgC(r)));
  const otherFx = r => Math.max(0, fixed(r) - ppeC(r) - intgC(r) - invoC(r));
  const fxOtherM= r => Math.max(0, fixed(r) - ppeC(r));   // 中: 有形以外の固定資産
  // 負債側（合計＝総資産−純資産＝負債合計）
  const liab    = r => Math.max(0, ta(r) - te(r));      // 負債合計
  const mInt    = r => Math.min(ibd(r), liab(r));                 // 有利子負債（中）
  const mOth    = r => Math.max(0, liab(r) - mInt(r));            // その他負債（中）
  const fStd    = r => Math.min(ibdC(r), liab(r));                // 短期有利子負債（細）
  const fLtd    = r => Math.min(ibd(r) - ibdC(r), Math.max(0, liab(r) - fStd(r))); // 長期有利子負債（細）
  const fOth    = r => Math.max(0, liab(r) - fStd(r) - fLtd(r));  // その他負債（細）

  const C = {
    // 固定＝藍～紫（投資その他は桃で無形の紫と分ける）
    fixed:cssVar('--chart-indigo'), ppe:cssVar('--chart-indigo'), intang:cssVar('--chart-violet'),
    invOther:cssVar('--chart-pink'), otherFx:cssVar('--chart-slate'),
    // 流動＝青～シアン（細かい内訳の 4 項目が別の色になるよう棚卸は青緑）
    otherCa:cssVar('--chart-blue'), cash:cssVar('--chart-cyan'), recv:cssVar('--chart-sky'),
    invy:cssVar('--chart-teal'), ca:cssVar('--chart-blue'),
    // 負債純資産
    equity:cssVar('--chart-green'), otherLi:cssVar('--text-muted'), intDebt:cssVar('--chart-red'),
    stDebt:cssVar('--chart-red'), ltDebt:cssVar('--chart-orange'),
  };
  const bar = (label, color, stack, fn) =>
    ({ label, backgroundColor:color, stack, borderRadius:2, data:recs.map(fn) });

  // データセットは「下→上」の順。資産バーは固定資産を底に、負債純資産バーは純資産を底に置く。
  if (level === 'coarse'){
    return [
      bar('固定資産', C.fixed,  'asset', fixed),
      bar('流動資産', C.ca,     'asset', ca),
      bar('純資産',   C.equity, 'le',    te),
      bar('負債',     C.otherLi,'le',    liab),
    ];
  }
  if (level === 'fine'){
    return [
      bar('その他固定資産',   C.otherFx,  'asset', otherFx),
      bar('投資その他の資産', C.invOther, 'asset', invoC),
      bar('無形固定資産',     C.intang,   'asset', intgC),
      bar('有形固定資産',     C.ppe,      'asset', ppeC),
      bar('その他流動資産',   C.otherCa,  'asset', otherCaF),
      bar('棚卸資産',         C.invy,     'asset', invyC),
      bar('売上債権',         C.recv,     'asset', recvC),
      bar('現金及び預金',     C.cash,     'asset', cash),
      bar('純資産',         C.equity,  'le',    te),
      bar('その他負債',     C.otherLi, 'le',    fOth),
      bar('長期有利子負債', C.ltDebt,  'le',    fLtd),
      bar('短期有利子負債', C.stDebt,  'le',    fStd),
    ];
  }
  // medium
  return [
    bar('その他固定資産', C.otherFx,  'asset', fxOtherM),
    bar('有形固定資産',   C.ppe,      'asset', ppeC),
    bar('その他流動資産', C.otherCa,  'asset', otherCa),
    bar('現金及び預金',   C.cash,     'asset', cash),
    bar('純資産',         C.equity,  'le',    te),
    bar('その他負債',     C.otherLi, 'le',    mOth),
    bar('有利子負債',     C.intDebt, 'le',    mInt),
  ];
}

function renderBS(labels, recs){
  bsState = { labels, recs };
  drawBS();
}

function drawBS(){
  _keepRepaint('bs', drawBS);
  const { labels, recs } = bsState;
  if (!recs) return;
  if (charts.bs){ charts.bs.destroy(); }
  const datasets = bsDatasets(recs, bsGran);
  datasets.push({ label:'自己資本比率(%)', type:'line', data:recs.map(r=>r.bs.equity_ratio),
    yAxisID:'y1', borderColor:cssVar('--chart-violet'), backgroundColor:cssVar('--chart-violet'), tension:.3, pointRadius:3, order:0 });

  charts.bs = new Chart(document.getElementById('chart-bs'), {
    type:'bar',
    data:{ labels, datasets },
    options: baseOpts({
      plugins:{
        legend:{ labels:{ color:cssVar('--text-body'), boxWidth:12, padding:10 } },
        tooltip:{ backgroundColor:cssVar('--bg-sunken'), borderColor:cssVar('--border'), borderWidth:1, padding:10,
          callbacks:{ label:(ctx)=>{
            const ds = ctx.dataset, v = ctx.parsed.y;
            if (ds.yAxisID === 'y1') return ` ${ds.label}: ${fmtNum(v)}%`;
            const ta = toOku(bsState.recs[ctx.dataIndex].bs.total_assets) || 0;
            const pct = ta > 0 ? (v / ta * 100) : null;
            return ` ${ds.label}: ${fmtNum(v)} 億円` + (pct!=null ? `（${fmtNum(pct)}%）` : '');
          }}}
      },
      scales:{
        x:{ stacked:true, ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
        y:{ stacked:true, title:{display:true, text:'億円', color:cssVar('--text-muted')}, ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
        y1:{ position:'right', title:{display:true, text:'%', color:cssVar('--text-muted')}, min:0, max:100, ticks:{color:cssVar('--chart-violet')}, grid:{drawOnChartArea:false} },
      }
    })
  });
}

// ── 有形固定資産の内訳（建物/機械/その他有形）。純額是正の成果が見える ──
function renderPPE(labels, recs){
  _keepRepaint('ppe', () => renderPPE(labels, recs));
  const canvas = document.getElementById('chart-ppe');
  if (!canvas) return;
  const card = canvas.closest('.chart-card');
  const num = v => { const x = toOku(v); return (x==null||isNaN(x)) ? 0 : x; };
  const ppe = r => num(r.bs.ppe_total);
  const hasData = recs.some(r => r.bs.ppe_total != null);
  if (card) card.style.display = hasData ? '' : 'none';
  if (!hasData) return;
  const bld = r => Math.min(num(r.bs.buildings), ppe(r));
  const mac = r => Math.min(num(r.bs.machinery), Math.max(0, ppe(r) - bld(r)));
  const oth = r => Math.max(0, ppe(r) - bld(r) - mac(r));
  const bar = (label, color, fn) => ({ label, backgroundColor:color, stack:'ppe', borderRadius:2, data:recs.map(fn) });
  charts.ppe = new Chart(canvas, {
    type:'bar',
    data:{ labels, datasets:[
      bar('建物及び構築物', cssVar('--chart-indigo'), bld),
      bar('機械装置',       cssVar('--chart-cyan'), mac),
      bar('その他有形固定資産', cssVar('--chart-slate'), oth),
    ]},
    options: baseOpts({ scales:{
      x:{ stacked:true, ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
      y:{ stacked:true, title:{display:true, text:'億円', color:cssVar('--text-muted')}, ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
    }})
  });
}

// ── 利益の段階（営業利益・経常利益・純利益＝折れ線／特別利益・特別損失＝棒）──
//  経常利益・特別損益は JGAAP 固有のため、いずれも開示が無い企業はカード退避。
//  税引前利益は収集カバレッジが低いため使わず、特別損益は収集済みの実額を直接描く。
function renderProfitStages(labels, recs){
  _keepRepaint('profitStages', () => renderProfitStages(labels, recs));
  const canvas = document.getElementById('chart-profit-stages');
  if (!canvas) return;
  const card = canvas.closest('.chart-card');
  const hasData = recs.some(r => r.pl.ordinary_profit != null
    || r.pl.extraordinary_income != null || r.pl.extraordinary_loss != null);
  if (card) card.style.display = hasData ? '' : 'none';
  if (!hasData) return;
  const ok  = v => { const x = toOku(v); return (x==null||isNaN(x)) ? null : x; };
  const neg = v => { const x = toOku(v); return (x==null||isNaN(x)) ? null : -Math.abs(x); }; // 特別損失は減算方向
  const line = (label, color, fn) => ({ type:'line', label, data:recs.map(fn), borderColor:color, backgroundColor:color, tension:.3, pointRadius:3, spanGaps:true });
  const bar  = (label, color, fn) => ({ type:'bar',  label, data:recs.map(fn), backgroundColor:color, borderRadius:2 });
  charts.profitStages = new Chart(canvas, {
    type:'bar',
    data:{ labels, datasets:[
      bar('特別利益',  cssVar('--val-up'), r=>ok(r.pl.extraordinary_income)),
      bar('特別損失',  cssVar('--val-down'), r=>neg(r.pl.extraordinary_loss)),
      line('営業利益', cssVar('--chart-sky'), r=>ok(r.pl.operating_profit)),
      line('経常利益', cssVar('--chart-amber'), r=>ok(r.pl.ordinary_profit)),
      line('純利益',   cssVar('--chart-green'), r=>ok(r.pl.net_income)),
    ]},
    options: baseOpts({ scales:{
      x:{ ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
      y:{ title:{display:true, text:'億円', color:cssVar('--text-muted')}, ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
    }})
  });
}

// ── 研究開発費・減価償却費・EBITDA（全 null の企業はカード退避）──
function renderRdDep(labels, recs){
  _keepRepaint('rdDep', () => renderRdDep(labels, recs));
  const canvas = document.getElementById('chart-rd-dep');
  if (!canvas) return;
  const card = canvas.closest('.chart-card');
  const hasData = recs.some(r => r.pl.rd_expenses!=null || r.pl.depreciation!=null || r.pl.ebitda!=null);
  if (card) card.style.display = hasData ? '' : 'none';
  if (!hasData) return;
  const ok = v => { const x = toOku(v); return (x==null||isNaN(x)) ? null : x; };
  charts.rdDep = new Chart(canvas, {
    type:'bar',
    data:{ labels, datasets:[
      { label:'研究開発費', backgroundColor:cssVar('--chart-pink'), borderRadius:3, data:recs.map(r=>ok(r.pl.rd_expenses)) },
      { label:'減価償却費', backgroundColor:cssVar('--text-secondary'), borderRadius:3, data:recs.map(r=>ok(r.pl.depreciation)) },
      { label:'EBITDA', type:'line', data:recs.map(r=>ok(r.pl.ebitda)), borderColor:cssVar('--chart-green'), backgroundColor:cssVar('--chart-green'), tension:.3, pointRadius:3, spanGaps:true },
    ]},
    options: baseOpts({ scales:{
      x:{ ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
      y:{ title:{display:true, text:'億円', color:cssVar('--text-muted')}, ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
    }})
  });
}

// ── CF：営業／投資／財務CF を粒度別に表示。データ未収集時はメッセージ表示 ──
//  粗: フリーCF+財務CF ／ 中: 営業/投資/財務 ／ 細: 営業/設備投資/その他投資/財務
//  フリーCF は 営業CF+投資CF を実値から再計算（投資CF が無ければ null＝非表示）。
let cfState = { labels:null, recs:null };
let cfGran  = 'medium';

function renderCF(labels, recs){
  cfState = { labels, recs };
  drawCF();
}

function drawCF(){
  _keepRepaint('cf', drawCF);
  const { labels, recs } = cfState;
  if (!recs) return;
  if (charts.cf){ charts.cf.destroy(); charts.cf = null; }
  const canvas = document.getElementById('chart-cf');
  const box = canvas.parentElement;
  const note = document.getElementById('cf-note');
  let emptyEl = box.querySelector('.cf-empty');
  if (emptyEl) emptyEl.remove();

  // 営業/投資/財務のいずれかが非null ならデータあり
  const hasAny = recs.some(r => r.cf.operating_cf!=null || r.cf.investing_cf!=null || r.cf.financing_cf!=null);
  if (!hasAny){
    canvas.style.display = 'none';
    const d = document.createElement('div');
    d.className = 'cf-empty';
    d.style.cssText = 'display:flex;align-items:center;justify-content:center;height:100%;color:var(--text-muted);font-size:13px;text-align:center;padding:20px';
    d.textContent = 'この企業のキャッシュフローデータは未収集です（再収集で取得できます）。';
    box.appendChild(d);
    note.textContent = '棒＝CF区分（億円）／折れ線＝フリーCF（営業CF＋投資CF）。';
    return;
  }
  canvas.style.display = '';

  const numN = v => { const x = toOku(v); return (x==null || isNaN(x)) ? null : x; };
  const op  = r => numN(r.cf.operating_cf);
  const inv = r => numN(r.cf.investing_cf);
  const fin = r => numN(r.cf.financing_cf);
  const free = r => { const o = op(r), i = inv(r); return (o!=null && i!=null) ? o + i : null; };
  // 設備投資（支出＝負で統一）とその他投資CF（合計＝投資CF）
  const capexOut = r => { const c = toOku(r.cf.capex); return (c==null || isNaN(c)) ? null : -Math.abs(c); };
  const otherInv = r => { const i = inv(r); if (i==null) return null; const c = capexOut(r); return (c==null) ? i : (i - c); };

  const bar = (label, color, fn) => ({ label, backgroundColor:color, borderRadius:3, data:recs.map(fn) });
  let datasets;
  if (cfGran === 'coarse'){
    datasets = [ bar('フリーCF（営業+投資）', cssVar('--chart-green'), free), bar('財務CF', cssVar('--chart-blue'), fin) ];
  } else if (cfGran === 'fine'){
    datasets = [ bar('営業CF', cssVar('--chart-green'), op), bar('設備投資', cssVar('--chart-red'), capexOut),
                 bar('その他投資CF', cssVar('--chart-yellow'), otherInv), bar('財務CF', cssVar('--chart-blue'), fin) ];
  } else {
    datasets = [ bar('営業CF', cssVar('--chart-green'), op), bar('投資CF', cssVar('--chart-red'), inv), bar('財務CF', cssVar('--chart-blue'), fin) ];
  }
  if (cfGran !== 'coarse'){
    datasets.push({ label:'フリーCF', type:'line', data:recs.map(free), spanGaps:true,
      borderColor:cssVar('--chart-violet'), backgroundColor:cssVar('--chart-violet'), tension:.3, pointRadius:3 });
  }

  // データ品質の注記（投資CF・設備投資が未収集なら明示）
  const invMissing   = !recs.some(r => r.cf.investing_cf != null);
  const capexMissing = !recs.some(r => r.cf.capex != null);
  let warn = '';
  if (invMissing) warn = ' <b style="color:var(--status-warn)">※投資CFが未収集のため、フリーCFを表示できません（再収集が必要です）。</b>';
  else if (cfGran === 'fine' && capexMissing) warn = ' <b style="color:var(--status-warn)">※設備投資が未収集のため「その他投資CF」に投資CF全額を表示しています。</b>';
  note.innerHTML = '棒＝CF区分（億円）／折れ線＝フリーCF（営業CF＋投資CF）。粒度で内訳の細かさが変わります。' + warn;

  charts.cf = new Chart(canvas, {
    type:'bar',
    data:{ labels, datasets },
    options: baseOpts({ scales:{
      x:{ ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
      y:{ title:{display:true, text:'億円', color:cssVar('--text-muted')}, ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
    }})
  });
}

function renderPsh(labels, recs){
  _keepRepaint('psh', () => renderPsh(labels, recs));
  charts.psh = new Chart(document.getElementById('chart-psh'), {
    type:'bar',
    data:{ labels, datasets:[
      {label:'EPS(円)', data:recs.map(r=>r.pl.eps), backgroundColor:cssVar('--chart-green'), borderRadius:3},
      {label:'DPS(円)', data:recs.map(r=>r.val.dps), backgroundColor:cssVar('--chart-amber'), borderRadius:3},
      {label:'BPS(円)', type:'line', data:recs.map(r=>r.bs.bps), yAxisID:'y1',
       borderColor:cssVar('--chart-blue'), backgroundColor:cssVar('--chart-blue'), tension:.3, pointRadius:3},
    ]},
    options: baseOpts({ scales:{
      x:{ ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
      y:{ title:{display:true, text:'EPS・DPS（円）', color:cssVar('--text-muted')}, ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
      y1:{ position:'right', title:{display:true, text:'BPS（円）', color:cssVar('--text-muted')}, ticks:{color:cssVar('--chart-blue')}, grid:{drawOnChartArea:false} },
    }})
  });
}

function renderDiv(labels, recs){
  _keepRepaint('div', () => renderDiv(labels, recs));
  charts.div = new Chart(document.getElementById('chart-div'), {
    type:'line',
    data:{ labels, datasets:[
      {label:'配当利回り(%)', data:recs.map(r=>r.val.div_yield), borderColor:cssVar('--chart-amber'), backgroundColor:cssVar('--chart-amber'), tension:.3, pointRadius:3},
      {label:'配当性向(%)', data:recs.map(r=>(r.val.dps!=null && r.pl.eps && r.pl.eps>0) ? r.val.dps/r.pl.eps*100 : null),
       borderColor:cssVar('--chart-violet'), backgroundColor:cssVar('--chart-violet'), tension:.3, pointRadius:3},
    ]},
    options: baseOpts()
  });
}

function renderValRatio(labels, recs){
  _keepRepaint('valratio', () => renderValRatio(labels, recs));
  charts.valratio = new Chart(document.getElementById('chart-valratio'), {
    type:'line',
    data:{ labels, datasets:[
      {label:'PER(倍)', data:recs.map(r=>r.val.per), borderColor:cssVar('--chart-blue'), backgroundColor:cssVar('--chart-blue'), tension:.3, pointRadius:3},
      {label:'PBR(倍)', data:recs.map(r=>r.val.pbr), borderColor:cssVar('--chart-green'), backgroundColor:cssVar('--chart-green'), tension:.3, pointRadius:3},
    ]},
    options: baseOpts()
  });
}

function renderMcap(labels, recs){
  _keepRepaint('mcap', () => renderMcap(labels, recs));
  charts.mcap = new Chart(document.getElementById('chart-mcap'), {
    type:'bar',
    data:{ labels, datasets:[
      {label:'実績時価総額', data:recs.map(r=>mnToOku(r.val.market_cap)), backgroundColor:cssVar('--chart-blue'), borderRadius:3},
      {label:'理論時価総額', data:recs.map(r=>mnToOku(r.predicted_market_cap)), backgroundColor:cssVar('--chart-violet'), borderRadius:3},
      {label:'乖離率(%)', type:'line', data:recs.map(r=>r.gap_ratio), yAxisID:'y1',
       borderColor:cssVar('--chart-amber'), backgroundColor:cssVar('--chart-amber'), tension:.3, pointRadius:3},
    ]},
    options: baseOpts({ scales:{
      x:{ ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
      y:{ title:{display:true, text:'億円', color:cssVar('--text-muted')}, ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
      y1:{ position:'right', title:{display:true, text:'乖離率 %', color:cssVar('--text-muted')}, ticks:{color:cssVar('--chart-amber')}, grid:{drawOnChartArea:false} },
    }})
  });
}

function renderPrice(hist){
  _keepRepaint('price', () => renderPrice(hist));
  const box = document.getElementById('price-empty');
  if (charts.price){ charts.price.destroy(); delete charts.price; }
  if (!hist || hist.length === 0){ if (box) box.style.display = 'block'; return; }
  if (box) box.style.display = 'none';
  charts.price = new Chart(document.getElementById('chart-price'), {
    type:'line',
    data:{ labels:hist.map(h=>h.trade_date), datasets:[
      {label:'終値(円)', data:hist.map(h=>h.close), borderColor:cssVar('--chart-sky'), backgroundColor:cssVarAlpha('--chart-sky', .12),
       fill:true, pointRadius:0, borderWidth:1.5, tension:.1},
    ]},
    options: baseOpts({ scales:{
      x:{ ticks:{color:cssVar('--text-secondary'), maxTicksLimit:12, autoSkip:true, maxRotation:0}, grid:{color:cssVar('--border-subtle')} },
      y:{ title:{display:true, text:'円', color:cssVar('--text-muted')}, ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
    }})
  });
}

function renderZscore(latest){
  _keepRepaint('zscore', () => renderZscore(latest));
  const z = latest.zscore || {};
  const keys = ['z_revenue','z_op_margin','z_roe','z_equity_ratio','z_cf_ratio','z_eps','z_de_ratio','z_nc_ratio'];
  const vals = keys.map(k => (z[k]==null || isNaN(z[k])) ? 0 : z[k]);
  charts.zscore = new Chart(document.getElementById('chart-zscore'), {
    type:'radar',
    data:{ labels:['売上','営業利益率','ROE','自己資本比率','CF比率','EPS','D/Eレシオ','ネットキャッシュ'],
      datasets:[{ label:`業種内Zスコア (${latest.year})`, data:vals,
        borderColor:cssVar('--chart-violet'), backgroundColor:cssVarAlpha('--chart-violet', .2), pointBackgroundColor:cssVar('--chart-violet'), borderWidth:2 }] },
    options:{ responsive:true, maintainAspectRatio:false,
      plugins:{ legend:{labels:{color:cssVar('--text-body')}}, tooltip:{backgroundColor:cssVar('--bg-sunken'), borderColor:cssVar('--border'), borderWidth:1} },
      scales:{ r:{ min:-2.5, max:2.5, ticks:{stepSize:1, color:cssVar('--text-muted'), backdropColor:'transparent'},
        grid:{color:cssVar('--border')}, angleLines:{color:cssVar('--border')}, pointLabels:{color:cssVar('--text-body'), font:{size:11}} } } }
  });
}

function renderNC(labels, recs){
  _keepRepaint('nc', () => renderNC(labels, recs));
  charts.nc = new Chart(document.getElementById('chart-nc'), {
    type:'bar',
    data:{ labels, datasets:[
      {label:'ネットキャッシュ(億円)', data:recs.map(r=>toOku(r.nc.net_cash)), backgroundColor:cssVar('--chart-green'), borderRadius:3},
      {label:'NC比率(倍)', type:'line', data:recs.map(r=>r.nc.nc_ratio), yAxisID:'y1',
       borderColor:cssVar('--chart-amber'), backgroundColor:cssVar('--chart-amber'), tension:.3, pointRadius:3},
    ]},
    options: baseOpts({ scales:{
      x:{ ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
      y:{ title:{display:true, text:'億円', color:cssVar('--text-muted')}, ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
      y1:{ position:'right', title:{display:true, text:'NC比率（倍）', color:cssVar('--text-muted')}, ticks:{color:cssVar('--chart-amber')}, grid:{drawOnChartArea:false} },
    }})
  });
}

// ── 同業比較（遅延ロード） ───────────────────────────────────
async function loadPeers(){
  peersLoaded = true;
  const note = document.getElementById('peer-note');
  const wrap = document.getElementById('peer-table-wrap');
  if (!curCompany.industry){
    note.textContent = '業種データが無いため同業比較を表示できません。';
    wrap.innerHTML = '';
    return;
  }
  let d;
  try{
    // 並べ替え・順位・母数はサーバーが業種の全件で決める（#801）。上場中の社だけ（#797）、
    // 返るのは時価総額の上位15社と、その外に居る場合の表示中の企業
    d = await apiFetch('/api/peers?industry=' + encodeURIComponent(curCompany.industry) + '&code=' + encodeURIComponent(curCompany.code));
  }catch(e){
    peersLoaded = false;
    note.textContent = '同業データの取得に失敗しました: ' + e.message;
    return;
  }
  if (!d) return;
  if (!d.total){
    note.textContent = `業種「${curCompany.industry}」に財務データを持つ上場中の企業が見つかりません。`;
    wrap.innerHTML = '';
    return;
  }
  const top = (d.items || []).filter(it => it.latest);
  // 表示中の企業が母集団に居ない（廃止社など）ときは、順位を付けずに保持データで並べる
  if (!top.some(p => p.edinet_code === curCompany.code) && curCompany.latest){
    top.push({ edinet_code: curCompany.code, sec_code: curCompany.sec_code, name: curCompany.name, latest: curCompany.latest, rank: null });
  }

  const delisted = curCompany.latest && curCompany.latest.is_active === false;
  const rankText = d.rank ? `（業種内 第${d.rank}位 / ${d.total}社）`
                 : delisted ? '（上場廃止のため順位は出しません）' : '';
  note.textContent = `業種「${curCompany.industry}」の上場中の上位${Math.min(15, d.total)}社を比較${rankText}（時価総額順・最新年度）。色付きが表示中の企業。`;

  const rows = top.map(p => {
    const L = p.latest, isMe = p.edinet_code === curCompany.code;
    const rank = p.rank || '-';
    return `<tr class="${isMe ? 'me' : ''}">
      <td class="num" style="color:var(--text-muted)">${rank}</td>
      <td>${esc(p.sec_code || '-')}</td>
      <td><a href="/company/${esc(p.edinet_code)}" target="_blank" rel="noopener">${esc(p.name)}</a></td>
      <td class="num">${fmtNum(toOku(L.pl.revenue))}</td>
      <td class="num">${fmtPct(L.pl.op_margin)}</td>
      <td class="num">${fmtPct(L.val.roe)}</td>
      <td class="num">${fmtPct(L.bs.equity_ratio)}</td>
      <td class="num">${fmtX(L.val.per)}</td>
      <td class="num">${fmtX(L.val.pbr)}</td>
      <td class="num">${fmtNum(mnToOku(L.val.market_cap))}</td>
    </tr>`;
  }).join('');
  wrap.innerHTML = `<table class="cmp">
    <thead><tr><th>順位</th><th>コード</th><th>企業名</th><th>売上(億)</th><th>営業益率</th><th>ROE</th><th>自己資本比率</th><th>PER</th><th>PBR</th><th>時価総額(億)</th></tr></thead>
    <tbody>${rows}</tbody></table>`;

  const names = top.map(p => p.name.length > 8 ? p.name.slice(0, 8) + '…' : p.name);
  const mine = top.map(p => p.edinet_code === curCompany.code);
  peerBar('chart-peer-opm', names, top.map(p => p.latest.pl.op_margin), mine, '営業利益率(%)');
  peerBar('chart-peer-roe', names, top.map(p => p.latest.val.roe), mine, 'ROE(%)');
}

// mine: 各棒が表示中の企業か。色は描くときに決める（前もって cssVar で決めた色を渡すと、
// テーマを切り替えて描き直しても前のテーマの色のまま残る・#1401）。
function peerBar(canvasId, names, data, mine, label){
  _keepRepaint(canvasId, () => peerBar(canvasId, names, data, mine, label));
  const colors = mine.map(m => cssVar(m ? '--accent-text' : '--text-muted'));
  if (charts[canvasId]){ charts[canvasId].destroy(); }
  charts[canvasId] = new Chart(document.getElementById(canvasId), {
    type:'bar',
    data:{ labels:names, datasets:[{ label, data, backgroundColor:colors, borderRadius:3 }] },
    options: baseOpts({ indexAxis:'y', plugins:{ legend:{display:false} }, scales:{
      x:{ title:{display:true, text:'%', color:cssVar('--text-muted')}, ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
      y:{ ticks:{color:cssVar('--text-secondary')}, grid:{color:cssVar('--border-subtle')} },
    }})
  });
}

async function init(){
  try{
    const r = await fetch(apiBase() + '/api/auth/status');
    const d = await r.json();
    if (d.auth_required && !_getCookie('csrf_token')){
      location.href = '/login?next=' + encodeURIComponent(location.pathname + location.search); return;
    }
  }catch(e){ /* API 未起動時はスキップ */ }

  const code = currentCode();
  if (code) openFromUrl(code);
}
init();

// テーマを切り替えたら、今のグラフを全部消してから、登録した手順で描き直す（#1401）。財務・株価・同業は
// 取り直さない（取り直すと画面が「読み込み中…」に置き換わり、同業比較は描き直されずに前の色で残っていた）。
// 描く関数の中には前のグラフを消さないものがあるので、先に destroyCharts() で全部消す。
window.onThemeChange = function(){
  if (window.Chart){
    Chart.defaults.color = cssVar('--text-secondary');
    Chart.defaults.borderColor = cssVar('--border-subtle');
  }
  destroyCharts();
  _repaintCharts();
};
