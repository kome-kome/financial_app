// 桁区切りを付けない整数の列（年・ID・月）。付けると年が「2,026」のように出る
const PLAIN_INT_COLUMNS = new Set(['id', 'year', 'fiscal_month']);

function fmt(v, col){
  if(v===null||v===undefined) return '<span class="null-cell">NULL</span>';
  if(typeof v==='number'){
    if(Number.isInteger(v)) return PLAIN_INT_COLUMNS.has(col) ? String(v) : v.toLocaleString();
    return v.toLocaleString(undefined,{maximumFractionDigits:4});
  }
  return esc(v);
}
function apiBase(){ return ''; }

// CSV 書き出しの上限（`routers/market.py` の `/api/db/export` の limit 上限と同じ値）
const CSV_LIMIT = 10000;
// プレビューの絞り込みに出す列（主キー・外部キーに加えて、表を横断して使う列）
const FILTER_COLUMNS = [
  'edinet_code', 'sec_code', 'year', 'period_type', 'status', 'job_type', 'trade_date',
  'industry', 'market', 'series_code', 'snapshot_date', 'source', 'run_id', 'plugin_name', 'as_of_date',
];


// ── 状態 ─────────────────────────────────────────────────────────────
const state = {
  selectedTable: null,
  limit:  50,
  offset: 0,
  sort:   null,
  order:  'desc',
  filterCol: null,
  filterVal: null,
  total: 0,
};

// ── テーブル一覧 ─────────────────────────────────────────────────────
async function loadTables(){
  try{
    const d = await apiFetch('/api/db/tables');
    if(!d) return;
    const grid = document.getElementById('tables-grid');
    // 見出し（group）ごとに、API が返した並びのまま描く
    const groups = new Map();
    d.tables.forEach(t => {
      if(!groups.has(t.group)) groups.set(t.group, []);
      groups.get(t.group).push(t);
    });
    grid.innerHTML = [...groups].map(([group, tables]) => `
      <div class="tbl-group">
        <h3 class="tbl-group-title">${esc(group)}（${tables.length}）</h3>
        <div class="tables-grid">
          ${tables.map(t => `
            <button type="button" class="tbl-card" data-name="${esc(t.name)}">
              <span class="tbl-card-name">${esc(t.name)}</span>
              <span class="tbl-card-rows">${t.row_count.toLocaleString()}</span>
              <span class="tbl-card-meta">
                <span>${t.column_count} カラム</span>
                <span title="${t.last_updated_col ? '最終更新の列: ' + esc(t.last_updated_col) : ''}">${t.last_updated ? esc(t.last_updated.substring(0, 16)) : '—'}</span>
              </span>
            </button>
          `).join('')}
        </div>
      </div>
    `).join('');
    grid.querySelectorAll('.tbl-card').forEach(card => {
      card.onclick = () => selectTable(card.dataset.name);
    });
  }catch(e){
    document.getElementById('tables-grid').innerHTML = `<div class="error">読み込み失敗: ${esc(e.message)}</div>`;
  }
}

// ── リレーション図 ───────────────────────────────────────────────────
async function loadRelations(){
  try{
    const d = await apiFetch('/api/db/relations');
    if(!d) return;
    const box = document.getElementById('relations-box');

    // FK の参照先（companies）を中央に、FK を持つ表を左右に並べる。配置は API の relations から導く
    // （以前は 5 表の固定配置で、表を足しても図に出なかった）
    const tablesByName = Object.fromEntries(d.tables.map(t => [t.name, t]));
    const parents  = [...new Set(d.relations.map(r => r.to_table))];
    const children = [...new Set(d.relations.map(r => r.from_table))].filter(n => !parents.includes(n));
    const inGraph  = new Set([...parents, ...children]);
    const others   = d.tables.filter(t => !inGraph.has(t.name));
    const joinable = others.filter(t => t.columns.includes('edinet_code')).map(t => t.name);
    const isolated = others.filter(t => !t.columns.includes('edinet_code')).map(t => t.name);
    const half = Math.ceil(children.length / 2);
    const names = list => list.map(n => `<code>${esc(n)}</code>`).join('、');

    const layout = `
      <div class="er-canvas">
        ${children.slice(0, half).map(n => renderEntity(tablesByName[n])).join('')}
        ${parents.map(n => renderEntity(tablesByName[n], true)).join('')}
        ${children.slice(half).map(n => renderEntity(tablesByName[n])).join('')}
      </div>
      <div class="er-relations-list">
        ${d.relations.map(r => `
          <div class="er-relation-row">
            <strong style="color:${cssVar('--status-good-text')}">${esc(r.from_table)}.${esc(r.from_column)}</strong>
            → <strong style="color:${cssVar('--status-warn-text')}">${esc(r.to_table)}.${esc(r.to_column)}</strong>
            <span style="color:${cssVar('--text-muted')};margin-left:8px">[${esc(r.label)}]</span>
          </div>
        `).join('')}
        ${joinable.length ? `<div class="er-note">FK 制約は無いが、<code>edinet_code</code> で companies と突き合わせる表（${joinable.length}）: ${names(joinable)}</div>` : ''}
        ${isolated.length ? `<div class="er-note">企業と結ばない独立した表（${isolated.length}）: ${names(isolated)}</div>` : ''}
      </div>
    `;
    box.innerHTML = layout;
  }catch(e){
    document.getElementById('relations-box').innerHTML = `<div class="error">読み込み失敗: ${esc(e.message)}</div>`;
  }
}

function renderEntity(t, highlight){
  if(!t) return '';
  const shownCols = t.columns.slice(0, 8);
  const more = t.columns.length - shownCols.length;
  const pkSet = new Set(t.pk);
  return `
    <div class="er-entity" style="${highlight?`border-color:${cssVar('--accent-text')};background:${cssVar('--accent-soft-bg')}`:''}">
      <div class="er-entity-name">${esc(t.name)}</div>
      ${shownCols.map(c => `
        <div class="er-entity-col ${pkSet.has(c)?'pk':(c==='edinet_code'?'fk':'')}">
          ${pkSet.has(c)?'🔑 ':''}${c==='edinet_code'&&!pkSet.has(c)?'🔗 ':''}${esc(c)}
        </div>
      `).join('')}
      ${more > 0 ? `<div class="er-entity-col" style="color:${cssVar('--text-muted')}">... 他 ${more} カラム</div>` : ''}
    </div>
  `;
}

// ── テーブル選択 ─────────────────────────────────────────────────────
// filter を渡すと、その列・値で絞り込んだプレビューを開く（企業別ドリルダウンの「この企業の行がある表」から）
function selectTable(name, filter){
  state.selectedTable = name;
  state.offset = 0;
  state.sort = null;
  state.filterCol = filter ? filter.col : null;
  state.filterVal = filter ? filter.val : null;
  document.querySelectorAll('.tbl-card').forEach(el => {
    el.classList.toggle('active', el.dataset.name === name);
  });
  const section = document.getElementById('detail-section');
  section.style.display = 'block';
  document.getElementById('detail-title').textContent = name;
  document.getElementById('filter-val').value = state.filterVal || '';
  activateTab('preview');
  loadSchema(name).then(() => {
    // 絞り込みの列の候補はスキーマを読んでから決まるので、選択はその後で戻す
    document.getElementById('filter-col').value = state.filterCol || '';
    loadPreview();
  });
  loadStats(name);
  // 詳細はリレーション図の下にあり、一覧やドリルダウンからは画面の外になるので、そこまで送る
  section.scrollIntoView({block: 'start'});
}

function activateTab(name){
  document.querySelectorAll('.tab-btn').forEach(b => b.classList.toggle('active', b.dataset.tab === name));
  document.querySelectorAll('.tab-content').forEach(c => c.classList.toggle('active', c.id === 'tab-' + name));
}

// ── スキーマ ────────────────────────────────────────────────────────
async function loadSchema(name){
  const el = document.getElementById('schema-content');
  el.innerHTML = '<div class="loading">読み込み中...</div>';
  try{
    const d = await apiFetch(`/api/db/schema/${name}`);
    if(!d) return;
    // フィルタカラム候補を更新（PK・FK・FILTER_COLUMNS に絞る）
    const fc = document.getElementById('filter-col');
    fc.innerHTML = '<option value="">（なし）</option>';
    d.columns.forEach(c => {
      if(c.pk || c.fk || FILTER_COLUMNS.includes(c.name)){
        fc.innerHTML += `<option value="${esc(c.name)}">${esc(c.name)}</option>`;
      }
    });

    el.innerHTML = `
      <div style="margin-bottom:10px;font-size:12px;color:${cssVar('--text-muted')}">
        全 ${d.row_count.toLocaleString()} 行 / ${d.columns.length} カラム
      </div>
      <div style="overflow-x:auto">
      <table class="schema-table">
        <thead>
          <tr>
            <th>カラム名</th>
            <th>型</th>
            <th>制約</th>
            <th style="text-align:right">NULL率</th>
          </tr>
        </thead>
        <tbody>
          ${d.columns.map(c => `
            <tr>
              <td class="col-name">${esc(c.name)}</td>
              <td class="col-type">${esc(c.type)}</td>
              <td>
                ${c.pk ? '<span class="tag tag-pk">PK</span> ' : ''}
                ${c.fk ? `<span class="tag tag-fk">FK→${esc(c.fk)}</span> ` : ''}
                ${c.nullable ? '<span class="tag tag-null">NULLABLE</span>' : '<span class="tag tag-pk">NOT NULL</span>'}
              </td>
              <td style="text-align:right">
                ${c.null_rate === null ? '—' : `
                  <span class="null-bar"><span class="null-bar-fill" style="width:${c.null_rate}%"></span></span>
                  ${c.null_rate.toFixed(1)}%
                `}
              </td>
            </tr>
          `).join('')}
        </tbody>
      </table>
      </div>
    `;
  }catch(e){
    el.innerHTML = `<div class="error">読み込み失敗: ${esc(e.message)}</div>`;
  }
}

// ── プレビュー ──────────────────────────────────────────────────────
async function loadPreview(){
  const wrap = document.getElementById('preview-wrap');
  if(!state.selectedTable){ wrap.innerHTML = '<div class="loading">テーブルを選択してください</div>'; return; }
  wrap.innerHTML = '<div class="loading">読み込み中...</div>';
  try{
    const qs = new URLSearchParams({
      limit:  state.limit,
      offset: state.offset,
      order:  state.order,
    });
    if(state.sort) qs.set('sort', state.sort);
    if(state.filterCol && state.filterVal){
      qs.set('filter_col', state.filterCol);
      qs.set('filter_val', state.filterVal);
    }
    const d = await apiFetch(`/api/db/preview/${state.selectedTable}?${qs}`);
    if(!d) return;
    state.total = d.total;
    document.getElementById('page-info').textContent = d.total === 0 ? '0 行' :
      `${state.offset+1}-${Math.min(state.offset+state.limit, d.total)} / ${d.total.toLocaleString()} 行`;
    // CSV は上限で切れる。切れることを書き出す前に示す（以前は黙って切れていた）
    const note = document.getElementById('csv-note');
    note.classList.remove('is-error');
    note.textContent = d.total > CSV_LIMIT ? `CSV は先頭 ${CSV_LIMIT.toLocaleString()} 行のみ` : '';
    document.getElementById('prev-page').disabled = state.offset === 0;
    document.getElementById('next-page').disabled = state.offset + state.limit >= d.total;

    if(d.rows.length === 0){
      wrap.innerHTML = '<div class="empty-msg">該当データなし</div>';
      return;
    }
    wrap.innerHTML = `
      <table class="data-table">
        <thead>
          <tr>${d.columns.map(c => {
            const cls = state.sort === c ? (state.order==='desc'?'sort-desc':'sort-asc') : '';
            return `<th class="${cls}" data-col="${esc(c)}">${esc(c)}</th>`;
          }).join('')}</tr>
        </thead>
        <tbody>
          ${d.rows.map(r => `
            <tr>${d.columns.map(c => {
              const v = r[c];
              const isNull = v===null || v===undefined;
              return `<td class="${isNull?'null-cell':''}" title="${esc(v)}">${fmt(v, c)}</td>`;
            }).join('')}</tr>
          `).join('')}
        </tbody>
      </table>
    `;
    // ソート操作
    wrap.querySelectorAll('th').forEach(th => {
      th.onclick = () => {
        const col = th.dataset.col;
        if(state.sort === col){
          state.order = state.order === 'desc' ? 'asc' : 'desc';
        }else{
          state.sort  = col;
          state.order = 'desc';
        }
        state.offset = 0;
        loadPreview();
      };
    });
  }catch(e){
    wrap.innerHTML = `<div class="error">読み込み失敗: ${esc(e.message)}</div>`;
  }
}

// ── 統計サマリー ─────────────────────────────────────────────────────
async function loadStats(name){
  const el = document.getElementById('stats-content');
  el.innerHTML = '<div class="loading">読み込み中...</div>';
  try{
    const d = await apiFetch(`/api/db/stats/${name}`);
    if(!d) return;
    el.innerHTML = `
      <div style="margin-bottom:10px;font-size:12px;color:${cssVar('--text-muted')}">
        全 ${d.row_count.toLocaleString()} 行を対象に集計
      </div>
      <div style="overflow-x:auto">
      <table class="stats-table">
        <thead>
          <tr>
            <th style="text-align:left">カラム</th>
            <th style="text-align:left">型</th>
            <th>件数 / 異なり値</th>
            <th>MIN</th>
            <th>AVG</th>
            <th>P50</th>
            <th>P99</th>
            <th>MAX</th>
          </tr>
        </thead>
        <tbody>
          ${d.stats.map(s => {
            if(!s.numeric){
              return `
                <tr>
                  <td class="col-name-cell">${esc(s.name)}</td>
                  <td style="text-align:left;color:${cssVar('--status-info-text')}">${esc(s.type)}</td>
                  <td>${s.distinct!==undefined && s.distinct!==null ? s.distinct.toLocaleString()+' uniq' : '—'}</td>
                  <td class="text-type" colspan="5">（非数値カラム）</td>
                </tr>
              `;
            }
            return `
              <tr>
                <td class="col-name-cell">${esc(s.name)}</td>
                <td style="text-align:left;color:${cssVar('--status-info-text')}">${esc(s.type)}</td>
                <td>${s.count!==undefined ? s.count.toLocaleString() : '—'}</td>
                <td>${s.min!==undefined && s.min!==null ? fmt(s.min, s.name) : '—'}</td>
                <td>${s.avg!==undefined && s.avg!==null ? fmt(s.avg) : '—'}</td>
                <td>${s.p50!==undefined && s.p50!==null ? fmt(s.p50) : '—'}</td>
                <td>${s.p99!==undefined && s.p99!==null ? fmt(s.p99) : '—'}</td>
                <td>${s.max!==undefined && s.max!==null ? fmt(s.max, s.name) : '—'}</td>
              </tr>
            `;
          }).join('')}
        </tbody>
      </table>
      </div>
    `;
  }catch(e){
    el.innerHTML = `<div class="error">読み込み失敗: ${esc(e.message)}</div>`;
  }
}

// ── 企業ドリルダウン ─────────────────────────────────────────────────
async function runDrilldown(){
  const code = document.getElementById('drill-code').value.trim();
  const res  = document.getElementById('drill-result');
  if(!/^E\d{5,6}$/.test(code)){
    res.innerHTML = '<div class="error">EDINETコードは E と数字 5〜6 桁（例: E02167）の形式で入力してください</div>';
    return;
  }
  res.innerHTML = '<div class="loading">読み込み中...</div>';
  try{
    const d = await apiFetch(`/api/db/company/${code}`);
    if(!d) return;
    const co = d.company;
    // 財務表の列はサーバーの一覧（financial_columns）で描く。画面に列名を直書きすると、
    // 存在しない列（以前の roe）が黙って常に NULL になる
    const finCols = d.financial_columns;
    res.innerHTML = `
      <div class="drill-link-row">
        <a href="/company/${esc(code)}" class="co-link" target="_blank" rel="noopener">→ この企業の詳細ページ（グラフ表示）を開く</a>
      </div>
      <div class="drilldown-section">
        <h3>📋 companies</h3>
        <div class="kv-grid">
          ${Object.keys(co)
            .map(k => `<div class="kv-row"><span class="kv-key">${esc(k)}</span><span class="kv-val">${fmt(co[k], k)}</span></div>`)
            .join('')}
        </div>
      </div>
      <div class="drilldown-section">
        <h3>🗂 この企業の行がある表</h3>
        <p class="drill-note">表名を押すと、その表を edinet_code = ${esc(code)} で絞り込んだプレビューを開きます。</p>
        <div class="drill-tables">
          ${d.table_counts.map(c => `
            <button type="button" class="drill-table-btn${c.count === 0 ? ' is-empty' : ''}" data-table="${esc(c.table)}">
              ${esc(c.table)} <span class="drill-table-count">${c.count.toLocaleString()}</span>
            </button>
          `).join('')}
        </div>
      </div>
      <div class="drilldown-section">
        <h3>📊 financial_records (${d.financial_records.length} 件)</h3>
        <p class="drill-note">per・pbr・market_cap は収集時の生値（分割補正前）です。分析画面の値は補正後（financial_metrics）なので、分割があった社では一致しません。</p>
        ${d.financial_records.length === 0 ? '<div class="empty-msg">財務レコードなし</div>' : `
          <div class="table-wrap drill-fin-wrap">
            <table class="data-table">
              <thead><tr>${finCols.map(c => `<th>${esc(c)}</th>`).join('')}</tr></thead>
              <tbody>
                ${d.financial_records.map(r => `
                  <tr>${finCols.map(c => `<td>${fmt(r[c], c)}</td>`).join('')}</tr>
                `).join('')}
              </tbody>
            </table>
          </div>
        `}
      </div>
      <div class="drilldown-section">
        <h3>📈 株価（全期間=週次 / 直近プレビュー=日次） (${d.stock_price_history.total.toLocaleString()} 週 / ${d.stock_price_history.oldest_date ?? '—'} 〜 ${d.stock_price_history.newest_date ?? '—'})</h3>
        ${d.stock_price_history.recent.length === 0 ? '<div class="empty-msg">株価データなし</div>' : `
          <div class="table-wrap" style="max-height:240px">
            <table class="data-table">
              <thead><tr><th>trade_date</th><th>close</th><th>volume</th></tr></thead>
              <tbody>
                ${d.stock_price_history.recent.map(r => `
                  <tr>
                    <td>${fmt(r.trade_date)}</td>
                    <td>${fmt(r.close)}</td><td>${fmt(r.volume)}</td>
                  </tr>
                `).join('')}
              </tbody>
            </table>
          </div>
        `}
      </div>
    `;
    res.querySelectorAll('.drill-table-btn').forEach(btn => {
      btn.onclick = () => selectTable(btn.dataset.table, {col: 'edinet_code', val: code});
    });
  }catch(e){
    res.innerHTML = `<div class="error">${esc(e.message) || '取得失敗'}</div>`;
  }
}

// ── イベントバインド ────────────────────────────────────────────────
document.querySelectorAll('.tab-btn').forEach(btn => {
  btn.onclick = () => activateTab(btn.dataset.tab);
});

document.getElementById('prev-page').onclick = () => {
  state.offset = Math.max(0, state.offset - state.limit);
  loadPreview();
};
document.getElementById('next-page').onclick = () => {
  state.offset += state.limit;
  loadPreview();
};
document.getElementById('apply-filter').onclick = () => {
  state.filterCol = document.getElementById('filter-col').value || null;
  state.filterVal = document.getElementById('filter-val').value.trim() || null;
  state.offset = 0;
  loadPreview();
};
document.getElementById('clear-filter').onclick = () => {
  document.getElementById('filter-col').value = '';
  document.getElementById('filter-val').value = '';
  state.filterCol = null;
  state.filterVal = null;
  state.offset = 0;
  loadPreview();
};
document.getElementById('download-csv').onclick = async () => {
  if(!state.selectedTable) return;
  const qs = new URLSearchParams({limit: CSV_LIMIT});
  if(state.filterCol && state.filterVal){
    qs.set('filter_col', state.filterCol);
    qs.set('filter_val', state.filterVal);
  }
  const note = document.getElementById('csv-note');
  const fail = msg => { note.textContent = msg; note.classList.add('is-error'); };
  try{
    // Cookie 認証のため Authorization 不要。GET なので CSRF も不要（cookie 自動送信）
    const r = await fetch(`/api/db/export/${state.selectedTable}?${qs}`, {credentials: 'same-origin'});
    // 失敗の応答（429 の回数制限など）を .csv として保存しない
    if(!r.ok){
      let detail = '';
      try{
        const body = await r.json();
        if(typeof body.detail === 'string') detail = body.detail;
      }catch(_){ /* 本文が JSON でない */ }
      fail(`CSV の取得に失敗しました（HTTP ${r.status}${detail ? '：' + detail : ''}）`);
      return;
    }
    const blob = await r.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url; a.download = `${state.selectedTable}.csv`;
    a.click();
    URL.revokeObjectURL(url);
  }catch(e){
    fail(`CSV の取得に失敗しました（${e.message}）`);
  }
};
document.getElementById('drill-btn').onclick = runDrilldown;
document.getElementById('drill-code').addEventListener('keypress', e => {
  if(e.key === 'Enter') runDrilldown();
});

(async () => {
  await initAuth();
  loadTables();
  loadRelations();
})();

// テーマ切替時、cssVar() で色を焼き込み済みの動的DOM（リレーション図・スキーマ・統計）を再描画する。
window.onThemeChange = function(){
  loadRelations();
  if(state.selectedTable){
    loadSchema(state.selectedTable);
    loadStats(state.selectedTable);
  }
};
