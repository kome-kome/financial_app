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
// 戻り値は表の一覧（リレーション図が行数を見出しに出すのに使う）。失敗したら null
async function loadTables(){
  try{
    const d = await apiFetch('/api/db/tables');
    if(!d) return null;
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
    return d.tables;
  }catch(e){
    document.getElementById('tables-grid').innerHTML = `<div class="error">読み込み失敗: ${esc(e.message)}</div>`;
    return null;
  }
}

// ── リレーション図（ER 図・IE 記法）─────────────────────────────────
// 材料は `/api/db/relations`（正本は `schema_relations.py`）。表を箱、関係を線で描く。
// 線: 外部キー＝実線、論理参照＝破線、合成と VIEW の材料＝点線。線の端の記号は多重度（IE 記法）。
// 色はすべて db.html の CSS クラスで当てる（テーマを切り替えても描き直さない）。

// 図の寸法（px）
const ER_BOX_W = 250;          // 箱の幅
const ER_HEAD_H = 28;          // 箱の見出しの高さ
const ER_ROW_H = 18;           // 列 1 行の高さ
const ER_FOOT_H = 18;          // 「＋他 N 列」「一意: …」の行の高さ
const ER_BOX_GAP = 18;         // 縦に並ぶ箱の間
const ER_COL_GAP = 90;         // 列（グループ）の間。線が曲がる余白
const ER_LANE_TITLE_H = 30;    // グループ名の行
const ER_MARGIN = 20;          // 図の外周
const ER_MAX_PER_COLUMN = 7;   // これを超えるグループは列を折り返す
const ER_STUB = 22;            // 箱から線の曲がり始めまで（多重度の記号を置く直線部分）
const ER_NAME_MAX = 26;        // これより長い列名は省略して title に全体を出す
// グループの並び（左から）。VIEW は材料の多い「マスタ・財務」の隣に置く
const ER_LANE_ORDER = ['VIEW', 'マスタ・財務', '補正・上場断面', '株価・マクロ', '分析結果', '運用記録'];
const ER_KIND_LABEL = {fk: '外部キー', ref: '論理参照', derived: '合成', view: 'VIEW の材料'};
const ER_CARD_LABEL = {'1': 'ちょうど1', '0..1': '0か1', '0..N': '0以上', '1..N': '1以上'};

const erState = {data: null, rowCounts: {}, allColumns: false, focused: null};

async function loadRelations(tablesReady){
  const box = document.getElementById('relations-box');
  try{
    const [d, tables] = await Promise.all([apiFetch('/api/db/relations'), tablesReady]);
    if(!d) return;
    erState.data = d;
    erState.rowCounts = Object.fromEntries((tables || []).map(t => [t.name, t.row_count]));
    box.innerHTML = renderErShell(d);
    renderErDiagram();
  }catch(e){
    box.innerHTML = `<div class="error">読み込み失敗: ${esc(e.message)}</div>`;
  }
}

// 図の外側（操作・凡例・図の入れ物・文字の一覧・実 DB との照合）
function renderErShell(d){
  const edges = erEdges(d);
  const names = list => list.map(n => `<code>${esc(n)}</code>`).join('、');
  const cols = r => r.length > 1 ? `(${r.map(esc).join(', ')})` : esc(r[0] || '');
  const lineSample = kind => `<svg class="er-legend-svg" width="40" height="12" aria-hidden="true"><g class="er-edge er-edge--${kind}"><path class="er-line" d="M2 6 H38"/></g></svg>`;
  const symSample = card => `<svg class="er-legend-svg" width="40" height="16" aria-hidden="true"><g class="er-edge"><path class="er-line" d="M2 8 H38"/>${erSymbol(card, 38, 8, -1)}</g></svg>`;
  return `
    <div class="er-toolbar">
      <label class="er-toggle"><input type="checkbox" id="er-all-columns"> 全列を表示</label>
      <span>箱にマウスを載せるかフォーカスすると、その表の線と相手の表だけが濃くなります。表の箱をクリック（Enter）すると下に詳細が開きます。</span>
    </div>
    <div class="er-legend">
      <span class="er-legend-item">${lineSample('fk')}外部キー（DB の制約あり）</span>
      <span class="er-legend-item">${lineSample('ref')}論理参照（制約は無いがキーで指す）</span>
      <span class="er-legend-item">${lineSample('view')}合成・VIEW の材料</span>
      ${['1', '0..1', '0..N', '1..N'].map(c => `<span class="er-legend-item">${symSample(c)}${ER_CARD_LABEL[c]}</span>`).join('')}
      ${[['pk', 'PK', '主キー'], ['uk', 'UK', '一意キー'], ['fk', 'FK', '外部キー'], ['ref', 'REF', '論理参照に使う列']]
        .map(([cls, mark, text]) => `<span class="er-legend-item"><span class="er-legend-mark er-mark-${cls}">${mark}</span>${text}</span>`).join('')}
      <span class="er-legend-item">型の後の <code>!</code> は NULL 不可</span>
    </div>
    <div class="er-scroll" id="er-scroll"></div>
    <div class="er-relations-list">
      ${d.catalog.db_only.length ? `<div class="er-note">接続中の DB にだけある表（ORM に定義が無く、この画面では中身を見られない）: ${names(d.catalog.db_only)}</div>` : ''}
      ${d.catalog.missing.length ? `<div class="er-note is-error">ORM にあるのに接続中の DB に無い表・VIEW: ${names(d.catalog.missing)}</div>` : ''}
      <details class="er-details">
        <summary>関係の一覧（文字・${edges.length} 本）</summary>
        ${edges.map(e => `
          <div class="er-relation-row">
            ${esc(e.from)}.${cols(e.fromCols)} → ${esc(e.to)}.${cols(e.toCols)}
            <span class="er-relation-meta">[${ER_KIND_LABEL[e.kind]}${e.cardFrom ? `・${esc(e.to)} 1 行に ${esc(e.from)} が${ER_CARD_LABEL[e.cardFrom]}` : ''}] ${esc(e.label || '')}</span>
          </div>
        `).join('')}
      </details>
    </div>
  `;
}

// 線の一覧（外部キー・論理参照と合成・VIEW の材料をひとつの形にそろえる）
function erEdges(d){
  const rel = r => ({from: r.from_table, fromCols: r.from_columns, to: r.to_table, toCols: r.to_columns,
                     kind: r.kind, label: r.label, cardFrom: r.card_from, cardTo: r.card_to});
  const views = d.view_sources.flatMap(v => v.tables.map(t => ({
    from: v.view, fromCols: [], to: t, toCols: [], kind: 'view', label: 'VIEW の材料', cardFrom: null, cardTo: null,
  })));
  return [...d.relations.map(rel), ...d.logical_relations.map(rel), ...views];
}

// 箱に出す列（既定はキー列だけ。「全列を表示」で全部）
function erShownColumns(t){
  return erState.allColumns ? t.columns_detail : t.columns_detail.filter(c => c.key);
}

// 箱の寸法と位置を決める（DOM を測らず、行数から高さを計算する）
function erLayout(tables){
  const byGroup = new Map();
  tables.forEach(t => {
    if(!byGroup.has(t.group)) byGroup.set(t.group, []);
    byGroup.get(t.group).push(t);
  });
  const groups = [...ER_LANE_ORDER.filter(g => byGroup.has(g)), ...[...byGroup.keys()].filter(g => !ER_LANE_ORDER.includes(g))];
  const pos = {};
  const lanes = [];
  let x = ER_MARGIN;
  let height = 0;
  groups.forEach(g => {
    const list = byGroup.get(g);
    const nCols = Math.ceil(list.length / ER_MAX_PER_COLUMN);
    const perCol = Math.ceil(list.length / nCols);
    lanes.push({title: `${g}（${list.length}）`, x});
    for(let c = 0; c < nCols; c++){
      let y = ER_MARGIN + ER_LANE_TITLE_H;
      list.slice(c * perCol, (c + 1) * perCol).forEach(t => {
        const shown = erShownColumns(t);
        const hidden = t.columns_detail.length - shown.length;
        const footer = (hidden > 0 ? 1 : 0) + (erState.allColumns ? 0 : t.composite_unique.length);
        const h = ER_HEAD_H + shown.length * ER_ROW_H + footer * ER_FOOT_H + 8;
        pos[t.name] = {x, y, w: ER_BOX_W, h, shown, hidden};
        y += h + ER_BOX_GAP;
      });
      height = Math.max(height, y);
      x += ER_BOX_W + ER_COL_GAP;
    }
  });
  return {pos, lanes, width: x - ER_COL_GAP + ER_MARGIN, height: height - ER_BOX_GAP + ER_MARGIN};
}

// 線の端の y（関係に使う列の行。列が無い VIEW の材料は見出しの高さ）
function erAnchorY(p, cols){
  const i = cols.length ? p.shown.findIndex(c => c.name === cols[0]) : -1;
  return i >= 0 ? p.y + ER_HEAD_H + i * ER_ROW_H + ER_ROW_H / 2 + 2 : p.y + ER_HEAD_H / 2;
}

// 多重度の記号（IE 記法）。(x, y) は箱の縁、dir は箱から外へ向かう向き（+1 右 / -1 左）
function erSymbol(card, x, y, dir){
  if(!card) return '';
  const at = d => x + dir * d;
  const bar = d => `<path d="M${at(d)} ${y - 6} V${y + 6}"/>`;
  const ring = d => `<circle class="er-sym-ring" cx="${at(d + 4)}" cy="${y}" r="4"/>`;
  const crow = `<path d="M${at(12)} ${y} L${x} ${y - 6} M${at(12)} ${y} L${x} ${y + 6}"/>`;
  if(card === '1') return bar(8) + bar(13);
  if(card === '0..1') return bar(8) + ring(12);
  if(card === '0..N') return crow + ring(14);
  if(card === '1..N') return crow + bar(16);
  return '';
}

function renderErDiagram(){
  const d = erState.data;
  const scroll = document.getElementById('er-scroll');
  if(!d || !scroll) return;
  const {pos, lanes, width, height} = erLayout(d.tables);
  const edges = erEdges(d).filter(e => pos[e.from] && pos[e.to]);

  const edgeSvg = edges.map(e => {
    const a = pos[e.from], b = pos[e.to];
    const y1 = erAnchorY(a, e.fromCols), y2 = erAnchorY(b, e.toCols);
    let x1, x2, d1, d2;
    if(a.x === b.x){
      // 同じ列の箱どうしは右側へ張り出して結ぶ
      x1 = a.x + a.w; x2 = b.x + b.w; d1 = d2 = 1;
    }else if(a.x < b.x){
      x1 = a.x + a.w; x2 = b.x; d1 = 1; d2 = -1;
    }else{
      x1 = a.x; x2 = b.x + b.w; d1 = -1; d2 = 1;
    }
    const s1 = x1 + d1 * ER_STUB, s2 = x2 + d2 * ER_STUB;
    const bend = a.x === b.x ? Math.min(90, 30 + Math.abs(y2 - y1) / 6) : Math.max(30, Math.abs(s2 - s1) / 2);
    const path = `M${x1} ${y1} H${s1} C${s1 + d1 * bend} ${y1} ${s2 + d2 * bend} ${y2} ${s2} ${y2} H${x2}`;
    const title = `${e.from} → ${e.to}（${ER_KIND_LABEL[e.kind]}）${e.label ? '：' + e.label : ''}`;
    return `<g class="er-edge er-edge--${e.kind}" data-from="${esc(e.from)}" data-to="${esc(e.to)}">
      <title>${esc(title)}</title>
      <path class="er-line" d="${path}"/>
      ${erSymbol(e.cardFrom, x1, y1, d1)}${erSymbol(e.cardTo, x2, y2, d2)}
    </g>`;
  }).join('');

  const markOf = c => c.pk ? 'pk' : c.fk ? 'fk' : c.uk ? 'uk' : c.ref ? 'ref' : '';
  const boxSvg = d.tables.map(t => {
    const p = pos[t.name];
    const isView = t.kind === 'view';
    const count = erState.rowCounts[t.name];
    const rows = p.shown.map((c, i) => {
      const y = ER_HEAD_H + i * ER_ROW_H + 14;
      const mark = markOf(c);
      const long = c.name.length > ER_NAME_MAX;
      const name = long ? c.name.slice(0, ER_NAME_MAX - 1) + '…' : c.name;
      return `<text class="er-col-mark er-mark-${mark}" x="10" y="${y}">${mark.toUpperCase()}</text>`
        + `<text class="er-col${c.nullable ? '' : ' is-required'}" x="42" y="${y}">${long ? `<title>${esc(c.name)}</title>` : ''}${esc(name)}</text>`
        + `<text class="er-col-type" x="${p.w - 10}" y="${y}" text-anchor="end">${esc(c.type)}${c.nullable ? '' : ' !'}</text>`;
    }).join('');
    let fy = ER_HEAD_H + p.shown.length * ER_ROW_H + 14;
    const footer = [];
    if(!erState.allColumns){
      t.composite_unique.forEach(k => {
        footer.push(`<text class="er-box-foot" x="10" y="${fy}">一意: (${esc(k.join(', '))})</text>`);
        fy += ER_FOOT_H;
      });
    }
    if(p.hidden > 0){
      footer.push(`<text class="er-box-foot" x="10" y="${fy}">＋他 ${p.hidden} 列</text>`);
    }
    const label = isView
      ? `VIEW ${t.name}（${t.columns.length} 列）`
      : `表 ${t.name}（${count != null ? count.toLocaleString() + ' 行・' : ''}${t.columns.length} 列）。Enter で詳細を開く`;
    const attrs = isView ? 'role="img"' : 'role="button" tabindex="0"';
    return `<g class="er-box er-box--${t.kind}" data-table="${esc(t.name)}" data-kind="${t.kind}" ${attrs} aria-label="${esc(label)}" transform="translate(${p.x} ${p.y})">
      <rect class="er-box-bg" width="${p.w}" height="${p.h}" rx="8"/>
      <path class="er-box-sep" d="M0 ${ER_HEAD_H} H${p.w}"/>
      <text class="er-box-title" x="10" y="19">${esc(t.name)}</text>
      <text class="er-box-count" x="${p.w - 10}" y="19" text-anchor="end">${isView ? 'VIEW' : (count != null ? count.toLocaleString() + ' 行' : '')}</text>
      ${rows}${footer.join('')}
    </g>`;
  }).join('');

  const laneSvg = lanes.map(l => `<text class="er-lane-title" x="${l.x}" y="${ER_MARGIN + 14}">${esc(l.title)}</text>`).join('');
  scroll.innerHTML = `<svg class="er-svg" id="er-svg" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" role="group" aria-label="テーブル間リレーション図（表 ${d.tables.length - d.view_sources.length}・VIEW ${d.view_sources.length}・線 ${edges.length} 本）">
    ${laneSvg}<g class="er-edges">${edgeSvg}</g><g class="er-boxes">${boxSvg}</g>
  </svg>`;
}

// 1 つの表に関係する線と相手の表だけを濃くする（name が null なら解除）
function erFocus(name){
  erState.focused = name;
  const svg = document.getElementById('er-svg');
  if(!svg) return;
  svg.classList.toggle('is-focus', !!name);
  const related = new Set(name ? [name] : []);
  svg.querySelectorAll('.er-edge').forEach(g => {
    const hl = !!name && (g.dataset.from === name || g.dataset.to === name);
    g.classList.toggle('is-hl', hl);
    if(hl){ related.add(g.dataset.from); related.add(g.dataset.to); }
  });
  svg.querySelectorAll('.er-box').forEach(g => g.classList.toggle('is-hl', related.has(g.dataset.table)));
}

function erOpen(target){
  const g = target.closest('.er-box');
  if(g && g.dataset.kind === 'table') selectTable(g.dataset.table);
}

// 図の操作はイベント委譲で受ける（図は描き直すたびに中身が入れ替わる）
const relationsBox = document.getElementById('relations-box');
relationsBox.addEventListener('mouseover', e => {
  const g = e.target.closest('.er-box');
  const name = g ? g.dataset.table : null;
  if(name !== erState.focused) erFocus(name);
});
relationsBox.addEventListener('mouseleave', () => erFocus(null));
relationsBox.addEventListener('focusin', e => {
  const g = e.target.closest('.er-box');
  if(g) erFocus(g.dataset.table);
});
relationsBox.addEventListener('focusout', () => erFocus(null));
relationsBox.addEventListener('click', e => erOpen(e.target));
relationsBox.addEventListener('keydown', e => {
  if((e.key === 'Enter' || e.key === ' ') && e.target.closest('.er-box')){
    e.preventDefault();
    erOpen(e.target);
  }
});
relationsBox.addEventListener('change', e => {
  if(e.target.id === 'er-all-columns'){
    erState.allColumns = e.target.checked;
    renderErDiagram();
  }
});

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
  loadRelations(loadTables());
})();

// テーマ切替時、cssVar() で色を焼き込み済みの動的DOM（スキーマ・統計）を再描画する。
// リレーション図は色を CSS クラスで当てているので描き直さない。
window.onThemeChange = function(){
  if(state.selectedTable){
    loadSchema(state.selectedTable);
    loadStats(state.selectedTable);
  }
};
