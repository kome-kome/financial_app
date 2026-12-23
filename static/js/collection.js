let API = '';
let dbPage = 0, dbLimit = 50;
let screenResults = [];
let normData = {};
let searchTimer = null;
let normSearchTimer = null;
let _writesBlocked = false;  // 閲覧専用の環境か（initLightMode が立てる・#733）

// ── API ────────────────────────────────────────────────────────────
// 接続先は常に同じオリジン（CSP の connect-src 'self' で別ホストへは届かない・#851 で入力欄を撤去）
function apiBase(){ return '' }


async function checkApi(){
  try{
    const d = await apiFetch('/api/stats');
    document.getElementById('s-api').textContent='接続OK';
    document.getElementById('s-api').style.color='var(--status-good)';
    document.getElementById('s-companies').textContent=d.companies.toLocaleString();
    document.getElementById('s-records').textContent=d.records.toLocaleString();
    document.getElementById('s-year').textContent=d.latest_year||'-';
    renderPriceStaleGuide(d);
    renderSchedule(d.batch, { readOnly: !!d.read_only_note });  // 「自動収集」の表（common.js・ホームと共有・#1212）
    applyCollectState(d.records);
    log('API接続成功: '+d.companies+'社 / '+d.records+'レコード','success');
    loadIndustries();
    initWizardState();
  }catch(e){
    document.getElementById('s-api').textContent='接続失敗';
    document.getElementById('s-api').style.color='var(--status-bad)';
    renderSchedule(null);          // 「読み込み中…」のまま残さない（足跡を読めなかったと出す）
    log('API接続失敗: '+e.message,'error');
  }
}

// 1 画面目の主ボタンを 1 つにし、スマート収集を畳む（#1212）。
// 財務データがある普段は「今すぐ実行」（差分）が主で、スマート収集（初回の全社収集向け）は
// 畳んで副ボタン。DB が空のときは逆（最初に押すのはスマート収集）。
// 開くのは「空のとき」だけで、閉じる方向へは動かさない（人が開いた囲みや、実行中の進捗を隠さない）。
function applyCollectState(records){
  const empty = !records;
  const setPrimary = (id, on) => {
    const b = document.getElementById(id);
    b.classList.toggle('btn-primary', on);
    b.classList.toggle('btn-secondary', !on);
  };
  setPrimary('btn-run-now', !empty);
  setPrimary('btn-smart', empty);
  if(empty) document.getElementById('smart-details').open = true;
}

async function runNow(){
  await startIncremental();
}

// 株価が古いときだけ、本当の回復手順（夜間バッチ）を出す。「データが古い」と感じてこの画面へ
// 来た人が財務の差分収集を押しても、株価もスコアも変わらず朝の推奨は赤のまま——という
// 行き止まりを作らないため。判定は /api/stats の price_freshness（朝の推奨と同じ p50 基準）。
function renderPriceStaleGuide(d){
  const box = document.getElementById('price-stale-guide');
  const stale = d.price_freshness === 'warn' || d.price_freshness === 'alert' || d.price_freshness === 'empty';
  box.classList.toggle('hidden', !stale);
  if(!stale) return;
  document.getElementById('price-stale-head').textContent = d.price_freshness === 'empty'
    ? '株価データがありません'
    : `株価が ${d.price_stale_bdays ?? '?'} 営業日前（中央値 ${d.price_asof_p50 || '—'}）で止まっています`;
}

// ── EDINETカバレッジ ────────────────────────────────────────────────
async function loadEdinetCoverage(){
  const el = document.getElementById('edinet-coverage-body');
  el.innerHTML = '<p class="text-sm" style="text-align:center;padding:10px">読み込み中...</p>';
  try{
    const d = await apiFetch('/api/collect/edinet-coverage');
    const pct = d.coverage_pct;
    const barColor = pct >= 80 ? 'var(--status-good)' : pct >= 50 ? 'var(--status-warn)' : 'var(--status-bad)';
    let html = `
      <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:12px">
        <div style="background:var(--bg-sunken);border-radius:6px;padding:10px;text-align:center">
          <div class="text-sm">登録企業数</div>
          <div style="font-size:18px;font-weight:700;color:var(--accent-text)">${d.total_companies.toLocaleString()}</div>
        </div>
        <div style="background:var(--bg-sunken);border-radius:6px;padding:10px;text-align:center">
          <div class="text-sm">財務データあり</div>
          <div style="font-size:18px;font-weight:700;color:var(--status-good)">${d.with_records.toLocaleString()}</div>
        </div>
        <div style="background:var(--bg-sunken);border-radius:6px;padding:10px;text-align:center">
          <div class="text-sm">財務データなし</div>
          <div style="font-size:18px;font-weight:700;color:var(--status-bad)">${d.without_records.toLocaleString()}</div>
        </div>
      </div>
      <div style="margin-bottom:12px">
        <div style="display:flex;justify-content:space-between;font-size:11px;color:var(--text-muted);margin-bottom:3px">
          <span>収録率</span><span>${pct}%</span>
        </div>
        <div class="progress-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100"><div class="progress-fill" style="width:${pct}%;background:${barColor}"></div></div>
      </div>`;
    if(d.year_coverage && d.year_coverage.length){
      html += `<div style="font-size:11px;color:var(--text-muted);margin-bottom:4px">年度別収録社数（2019年以降）</div>`;
      html += '<div style="overflow-x:auto"><table style="width:100%"><thead><tr><th>年度</th><th>収録社数</th></tr></thead><tbody>';
      d.year_coverage.forEach(r=>{
        html += `<tr><td>${Number(r.year)}年度</td><td>${Number(r.count).toLocaleString()}社</td></tr>`;
      });
      html += '</tbody></table></div>';
    }
    el.innerHTML = html;
  }catch(e){ el.innerHTML = `<p class="text-sm" style="color:var(--status-bad);text-align:center;padding:10px">取得失敗: ${esc(e.message)}</p>`; }
}

// ── 株価カバレッジ ──────────────────────────────────────────────────
async function loadMarketCoverage(){
  const el = document.getElementById('market-coverage-body');
  el.innerHTML = '<p class="text-sm" style="text-align:center;padding:10px">読み込み中...</p>';
  try{
    const d = await apiFetch('/api/collect/market-coverage');
    const pct = d.coverage_pct;
    const barColor = pct >= 80 ? 'var(--status-good)' : pct >= 50 ? 'var(--status-warn)' : 'var(--status-bad)';
    el.innerHTML = `
      <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:12px">
        <div style="background:var(--bg-sunken);border-radius:6px;padding:10px;text-align:center">
          <div class="text-sm">証券コードあり</div>
          <div style="font-size:18px;font-weight:700;color:var(--accent-text)">${d.total_with_sec.toLocaleString()}</div>
        </div>
        <div style="background:var(--bg-sunken);border-radius:6px;padding:10px;text-align:center">
          <div class="text-sm">株価データあり</div>
          <div style="font-size:18px;font-weight:700;color:var(--status-good)">${d.with_market_data.toLocaleString()}</div>
        </div>
        <div style="background:var(--bg-sunken);border-radius:6px;padding:10px;text-align:center">
          <div class="text-sm">株価データなし</div>
          <div style="font-size:18px;font-weight:700;color:var(--status-bad)">${d.without_market_data.toLocaleString()}</div>
        </div>
      </div>
      <div style="margin-bottom:10px">
        <div style="display:flex;justify-content:space-between;font-size:11px;color:var(--text-muted);margin-bottom:3px">
          <span>取得率</span><span>${pct}%</span>
        </div>
        <div class="progress-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100"><div class="progress-fill" style="width:${pct}%;background:${barColor}"></div></div>
      </div>
      <div class="text-sm">最終更新: ${esc(d.latest_update || '未取得')}</div>`;
  }catch(e){ el.innerHTML = `<p class="text-sm" style="color:var(--status-bad);text-align:center;padding:10px">取得失敗: ${esc(e.message)}</p>`; }
}

// ── データ品質 ───────────────────────────────────────────────────────
async function loadQualityReport(){
  const el = document.getElementById('quality-body');
  el.innerHTML = '<p class="text-sm" style="text-align:center;padding:40px 0"><span class="spinner"></span> チェック中...</p>';
  try{
    const d = await apiFetch('/api/collect/data-quality');
    let html = `<div class="text-sm" style="color:var(--text-muted);margin-bottom:12px">チェック日時: ${esc(d.checked_at)}</div>`;

    // NULL率
    html += `<div class="card" style="margin-bottom:12px">
      <div class="section-title">必須フィールドのNULL率</div>
      <div style="overflow-x:auto"><table><thead><tr><th>フィールド</th><th>NULLレコード数</th><th>NULL率</th></tr></thead><tbody>`;
    d.null_fields.forEach(r=>{
      const color = r.null_pct < 10 ? 'var(--status-good)' : r.null_pct < 30 ? 'var(--status-warn)' : 'var(--status-bad)';
      html += `<tr><td>${esc(r.label)}</td><td>${Number(r.null_count).toLocaleString()}</td>
        <td style="color:${color};font-weight:600">${Number(r.null_pct)}%</td></tr>`;
    });
    html += '</tbody></table></div></div>';

    // 外れ値
    html += `<div class="card" style="margin-bottom:12px">
      <div class="section-title">外れ値チェック</div>`;
    if(d.outliers.length === 0){
      html += `<p class="text-sm" style="color:var(--status-good)">外れ値は検出されませんでした ✓</p>`;
    } else {
      html += '<div style="overflow-x:auto"><table><thead><tr><th>条件</th><th>件数</th></tr></thead><tbody>';
      d.outliers.forEach(r=>{
        html += `<tr><td>${esc(r.label)}</td><td style="color:var(--status-warn);font-weight:600">${Number(r.count).toLocaleString()}</td></tr>`;
      });
      html += '</tbody></table></div>';
    }
    html += '</div>';

    // 年度サマリー
    const ys = d.year_summary;
    html += `<div class="card">
      <div class="section-title">収録状況サマリー</div>
      <div style="display:grid;grid-template-columns:repeat(2,1fr);gap:8px">
        <div style="background:var(--bg-sunken);border-radius:6px;padding:10px">
          <div class="text-sm">収録企業数</div>
          <div style="font-size:18px;font-weight:700;color:var(--accent-text)">${Number(ys.total_companies).toLocaleString()}</div>
        </div>
        <div style="background:var(--bg-sunken);border-radius:6px;padding:10px">
          <div class="text-sm">3年以上データあり</div>
          <div style="font-size:18px;font-weight:700;color:var(--status-good)">${Number(ys.three_or_more_years).toLocaleString()}</div>
        </div>
        <div style="background:var(--bg-sunken);border-radius:6px;padding:10px">
          <div class="text-sm">1年分のみ</div>
          <div style="font-size:18px;font-weight:700;color:var(--status-warn)">${Number(ys.single_year_only).toLocaleString()}</div>
        </div>
        <div style="background:var(--bg-sunken);border-radius:6px;padding:10px">
          <div class="text-sm">株価データなし</div>
          <div style="font-size:18px;font-weight:700;color:var(--status-bad)">${Number(ys.no_market_data).toLocaleString()}</div>
        </div>
      </div>
    </div>`;

    // 会計基準別の NULL率・外れ値率（JGAAP / IFRS / US-GAAP の差を可視化）
    if(d.accounting_standard && d.accounting_standard.length){
      html += `<div class="card" style="margin-top:12px">
        <div class="section-title">会計基準別の品質サマリー</div>
        <p class="text-sm" style="color:var(--text-muted);margin-bottom:8px">IFRS と JGAAP では純資産・営業利益・1株指標の定義に差があるため、両者を混在して回帰すると係数が歪む可能性があります。</p>`;
      d.accounting_standard.forEach(grp=>{
        html += `<div style="background:var(--bg-sunken);border-radius:6px;padding:10px;margin-bottom:8px">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
            <span style="font-weight:600;color:var(--accent-text)">${esc(grp.standard)}</span>
            <span class="text-sm" style="color:var(--text-muted)">${Number(grp.total).toLocaleString()} 件（全体の ${grp.share_pct}%）</span>
          </div>
          <div style="overflow-x:auto"><table><thead><tr>
            <th>フィールド</th><th>NULL 率</th><th>外れ値 率</th>
          </tr></thead><tbody>`;
        grp.fields.forEach(f=>{
          const nullColor = f.null_pct < 10 ? 'var(--status-good)' : f.null_pct < 30 ? 'var(--status-warn)' : 'var(--status-bad)';
          const hasOutlier = (f.outlier_pct !== undefined);
          const outColor = hasOutlier ? (f.outlier_pct < 1 ? 'var(--status-good)' : f.outlier_pct < 5 ? 'var(--status-warn)' : 'var(--status-bad)') : 'var(--text-muted)';
          const outCell = hasOutlier
            ? `<span style="color:${outColor}">${Number(f.outlier_pct).toFixed(2)}% (${Number(f.outlier_count).toLocaleString()})</span>`
            : `<span style="color:var(--text-muted)">—</span>`;
          html += `<tr>
            <td>${esc(f.label)}</td>
            <td><span style="color:${nullColor}">${Number(f.null_pct)}% (${Number(f.null_count).toLocaleString()})</span></td>
            <td>${outCell}</td>
          </tr>`;
        });
        html += '</tbody></table></div></div>';
      });
      html += '</div>';
    }

    el.innerHTML = html;
  }catch(e){ el.innerHTML = `<p class="text-sm" style="color:var(--status-bad);text-align:center;padding:20px">チェック失敗: ${esc(e.message)}</p>`; }
}

// ── スマート収集 ─────────────────────────────────────────────────────
async function startSmartCollection(force=false){
  const years = parseInt(document.getElementById('smart-years-back').value);
  try{
    await apiFetch('/api/collect/smart-start',{
      method:'POST', body: JSON.stringify({years_back: years, force: force})
    });
    log(force ? 'スマート収集ジョブを強制再開しました' : 'スマート収集ジョブを開始しました','success');
    document.getElementById('smart-details').open = true;   // 進捗と停止は囲みの中（畳んだままだと見えない）
    document.getElementById('smart-progress').classList.remove('hidden');
    const badge = document.getElementById('smart-mode-badge');
    badge.style.display   = 'block';
    badge.textContent     = '判定中...';
    badge.style.color     = 'var(--text-secondary)';
    document.getElementById('btn-smart').disabled        = true;
    document.getElementById('btn-smart-stop').style.display = '';
    _startSmartSSE();
  }catch(e){
    if(!force && /既に実行中/.test(e.message)){
      // 画面内の確認（#1199・common.js の confirmDialog）。既定のフォーカスは「やめる」
      const ok = await confirmDialog({
        title: '実行中の収集ジョブがあります',
        lines: ['強制的に上書きして再開します。',
                {text: '裏で動いているジョブのデータは不完全になる可能性があります。', strong: true}],
        question: '上書きして再開しますか？',
        okLabel: '上書きして再開する',
      });
      if(ok){
        return startSmartCollection(true);
      }
    }
    log('スマート収集開始失敗: '+e.message,'error');
  }
}

// ── スタックジョブの強制リセット ───────────────────────────────────
async function resetStuckJobs(){
  const ok = await confirmDialog({
    title: '実行中状態（running）の収集ジョブを強制的に error 扱いに戻します',
    lines: [{text: '本当に裏で動いているジョブがある場合、データが不完全になる可能性があります。', strong: true}],
    question: '続行しますか？',
    okLabel: 'error に戻す',
  });
  if(!ok) return;
  try{
    const d = await apiFetch('/api/collect/reset-stuck',{method:'POST'});
    log(d.message,'success');
    checkJobStatus();
  }catch(e){
    log('強制リセット失敗: '+e.message,'error');
  }
}

let _smartSSE = null;
function _startSmartSSE(){
  if(_smartSSE){ _smartSSE.close(); }
  _smartSSE = new EventSource(apiBase()+'/api/collect/stream');
  _smartSSE.onmessage = function(e){
    const d = JSON.parse(e.data);
    if(d.total > 0){
      const pct = Math.round(d.progress / d.total * 100);
      document.getElementById('smart-progress-fill').style.width = pct+'%';
    }
    if(d.new_logs && d.new_logs.length > 0){
      document.getElementById('smart-progress-label').textContent = d.new_logs[d.new_logs.length-1];
      const modeLog = d.new_logs.find(m => m.includes('[スマート判定]'));
      if(modeLog){
        const badge = document.getElementById('smart-mode-badge');
        if(modeLog.includes('差分収集モード')){
          badge.textContent = '差分モード（全社収集済み）';
          badge.style.color = 'var(--status-good)';
        } else if(modeLog.includes('初回チャンク')){
          badge.textContent = 'チャンク 1 / 25（初回収集）';
          badge.style.color = 'var(--accent-text)';
        } else {
          const m = modeLog.match(/チャンク(\d+)（先着(\d+)社/);
          if(m){ badge.textContent = `チャンク ${m[1]} / 25（先着${m[2]}社）`; badge.style.color = 'var(--status-warn)'; }
        }
      }
      d.new_logs.forEach(msg => log(msg,'info'));
    }
    if(!d.running && d.progress > 0){ _smartSSE.close(); _onSmartComplete(); }
  };
  _smartSSE.onerror = function(){ _smartSSE.close(); _onSmartComplete(); };
}

function _onSmartComplete(){
  document.getElementById('smart-progress').classList.add('hidden');
  document.getElementById('btn-smart').disabled        = false;
  document.getElementById('btn-smart-stop').style.display = 'none';
  log('スマート収集完了','success');
  checkApi(); initWizardState();
}

// ── 収集 ───────────────────────────────────────────────────────────
async function startIncremental(){
  try{
    await apiFetch('/api/collect/start',{
      method:'POST',
      body: JSON.stringify({years_back:1, skip_existing:true})
    });
    log('財務データの差分収集を開始しました（株価・マクロは更新しません）','success');
    document.getElementById('collect-progress').classList.remove('hidden');
    document.getElementById('btn-incremental').disabled = true;
    document.getElementById('btn-run-now').disabled = true;
    document.getElementById('btn-stop').style.display = '';
    startSSEProgress();
  }catch(e){ log('収集開始失敗: '+e.message,'error') }
}

async function startFullCollection(){
  const years = parseInt(document.getElementById('years-back').value);
  const ok = await confirmDialog({
    title: '全上場企業（約3,900社）の収集を開始します',
    lines: [`遡及年数: ${years}年`, {text: '完了まで数時間かかります。', strong: true}],
    question: 'よろしいですか？',
    okLabel: '収集を開始する',
  });
  if(!ok) return;
  try{
    await apiFetch('/api/collect/start',{
      method:'POST',
      body: JSON.stringify({years_back:years, max_companies:null, skip_existing:false})
    });
    log('全件収集ジョブを開始しました','success');
    document.getElementById('collect-progress').classList.remove('hidden');
    document.getElementById('btn-collect').disabled = true;
    document.getElementById('btn-run-now').disabled = true;
    document.getElementById('btn-stop').style.display = '';
    startSSEProgress();
  }catch(e){ log('収集開始失敗: '+e.message,'error') }
}

async function stopCollection(){
  try{
    await apiFetch('/api/collect/stop',{method:'POST'});
    log('停止リクエストを送信しました。処理中の書類完了後に停止します。','info');
    document.getElementById('btn-stop').disabled = true;
    document.getElementById('btn-stop').textContent = '停止中...';
  }catch(e){ log('停止失敗: '+e.message,'error') }
}

function _onCollectionComplete(){
  document.getElementById('collect-progress').classList.add('hidden');
  document.getElementById('btn-incremental').disabled = false;
  document.getElementById('btn-collect').disabled = false;
  document.getElementById('btn-run-now').disabled = false;
  document.getElementById('btn-stop').style.display = 'none';
  document.getElementById('btn-stop').disabled = false;
  document.getElementById('btn-stop').innerHTML = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="18" height="18" rx="2"/></svg> 停止';
  document.getElementById('btn-smart').disabled        = false;
  document.getElementById('btn-smart-stop').style.display = 'none';
  log('収集ジョブ完了','success');
  checkApi();
  initWizardState();
}

let _collectSSE = null;
let _pollCount = 0;
function startSSEProgress(){
  if(_collectSSE){ _collectSSE.close(); }
  _collectSSE = new EventSource(apiBase()+'/api/collect/stream');
  _collectSSE.onmessage = function(e){
    const d = JSON.parse(e.data);
    if(d.total > 0){
      const pct = Math.round(d.progress / d.total * 100);
      document.getElementById('progress-fill').style.width = pct+'%';
    }
    if(d.new_logs && d.new_logs.length > 0){
      const last = d.new_logs[d.new_logs.length - 1];
      document.getElementById('progress-label').textContent = last;
      d.new_logs.forEach(msg => log(msg,'info'));
    }
    if(!d.running && d.progress > 0){
      _collectSSE.close();
      _onCollectionComplete();
    }
  };
  _collectSSE.onerror = function(){
    _collectSSE.close();
    _pollCount = 0;
    pollJobStatus(); // SSE失敗時はポーリングにフォールバック
  };
}

async function checkJobStatus(){
  try{
    const d = await apiFetch('/api/collect/status');
    d.recent_jobs.forEach(j=>{
      const lvl = j.status==='done'||j.status==='resolved' ? 'success' : j.status==='error' ? 'error' : 'info';
      log(`ジョブ#${j.id}: ${j.status} | ${j.companies}社 | ${j.records}件`, lvl);
    });
  }catch(e){ log('ステータス取得失敗: '+e.message,'error') }
}

async function pollJobStatus(){
  if(++_pollCount > 120){
    log('収集ジョブのポーリングがタイムアウトしました（10分経過）','error');
    document.getElementById('collect-progress').classList.add('hidden');
    _pollCount = 0;
    return;
  }
  try{
    const d = await apiFetch('/api/collect/status');
    if(d.running){
      document.getElementById('progress-label').textContent='収集中...（バックグラウンド実行）';
      document.getElementById('progress-fill').style.width='50%';
      setTimeout(pollJobStatus, 5000);
    } else {
      _pollCount = 0;
      _onCollectionComplete();
    }
  }catch(e){ setTimeout(pollJobStatus, 10000) }
}

async function refreshSingle(){
  const code = document.getElementById('refresh-code').value.trim();
  if(!code){ log('EDINETコードを入力してください', 'error'); return; }
  try{
    await apiFetch(`/api/collect/refresh/${code}`,{method:'POST'});
    log(`${code} の再取得を開始しました`,'info');
  }catch(e){ log('再取得失敗: '+e.message,'error') }
}

// ── DBブラウザ ─────────────────────────────────────────────────────
function debounceSearch(){ clearTimeout(searchTimer); searchTimer=setTimeout(loadDB,400) }

async function loadDB(){
  const q = document.getElementById('db-search').value;
  const ind = document.getElementById('db-industry').value;
  try{
    const d = await apiFetch(`/api/companies?q=${encodeURIComponent(q)}&industry=${encodeURIComponent(ind)}&limit=${dbLimit}&offset=${dbPage*dbLimit}&include_latest=true`);
    const tbody = document.getElementById('db-tbody');
    tbody.innerHTML = '';
    for(const c of d.items){
      const latest = c.latest || null;
      const tr = document.createElement('tr');
      tr.innerHTML = `
        <td><span class="tag tag-blue">${esc(c.sec_code)||'-'}</span></td>
        <td>${c.edinet_code ? `<a href="/company/${esc(c.edinet_code)}" class="co-link" target="_blank" rel="noopener" style="font-weight:500">${esc(c.name)}</a>` : esc(c.name)}</td>
        <td><span class="tag tag-amber" style="font-size:11px">${esc(c.industry)||'-'}</span></td>
        <td>${latest?.year!=null?Number(latest.year):'-'}</td>
        <td>${fmt0(toOku(latest?.pl.revenue))}</td>
        <td class="${latest?.pl.op_margin>0?'text-green':''}">${latest?.pl.op_margin!=null?Number(latest.pl.op_margin)+'%':'-'}</td>
        <td>${latest?.val.roe!=null?Number(latest.val.roe)+'%':'-'}</td>
        <td>${latest?.val.pbr!=null?Number(latest.val.pbr):'-'}</td>
        <td>${latest?.bs.equity_ratio!=null?Number(latest.bs.equity_ratio)+'%':'-'}</td>
        <td>${fmt0(mnToOku(latest?.val.market_cap))}</td>
      `;
      tbody.appendChild(tr);
    }
    document.getElementById('db-count').textContent = `${d.total}社中 ${d.items.length}社表示`;
    updatePager(d.total, dbPage, dbLimit);
  }catch(e){ log('DB取得失敗: '+e.message,'error') }
}

function updatePager(total, page, limit) {
  const pager = document.getElementById('db-pager');
  pager.innerHTML = '';
  const totalPages = Math.ceil(total / limit);
  if (totalPages <= 1) return;
  const prev = document.createElement('button');
  prev.className = 'btn btn-secondary btn-sm';
  prev.textContent = '← 前へ';
  prev.disabled = page === 0;
  prev.onclick = () => { dbPage--; loadDB(); };
  const info = document.createElement('span');
  info.className = 'text-sm';
  info.textContent = `${page + 1} / ${totalPages}ページ`;
  info.style.cssText = `align-self:center;color:var(--text-secondary)`;
  const next = document.createElement('button');
  next.className = 'btn btn-secondary btn-sm';
  next.textContent = '次へ →';
  next.disabled = (page + 1) >= totalPages;
  next.onclick = () => { dbPage++; loadDB(); };
  pager.append(prev, info, next);
}

async function updateIndustryData(){
  const btn = document.getElementById('btn-update-industry');
  btn.disabled = true; btn.textContent = '更新中...';
  try{
    const d = await apiFetch('/api/collect/industry', {method:'POST'});
    log(`業種更新完了: 企業 ${d.updated_companies}件, 財務レコード ${d.updated_records}件`
        + ` / EDINET で空欄補完: 企業 ${d.edinet_filled_companies}件, 財務レコード ${d.edinet_filled_records}件`, 'success');
    await loadIndustries();
    await loadDB();
  }catch(e){
    log('業種更新失敗: '+e.message, 'error');
  }finally{
    btn.disabled = false; btn.textContent = '業種を更新';
  }
}

// 業種は専用 API から取る（#803）。全社を取って集めると /api/companies の上限 500 に掛かり、
// 毎回 400 になっていた。失敗は黙って捨てずログ欄へ出す。
async function loadIndustries(){
  try{
    const d = await apiFetch('/api/industries');
    if(!d) return;
    ['db-industry','sc-industry'].forEach(id=>{
      const sel = document.getElementById(id);
      // 選んである値は作り直しの後へ持ち越す（この関数は起動時に 2 か所から呼ばれうる。
      // 後から届いた方が、URL から戻した業種を「全業種」へ戻さないように・#1213）
      const cur = sel.value;
      sel.innerHTML='<option value="">全業種</option>';
      d.items.forEach(i=>{ const o=document.createElement('option'); o.value=i; o.textContent=i; sel.appendChild(o); });
      if(cur && d.items.includes(cur)) sel.value = cur;
    });
  }catch(e){ log('業種一覧の取得失敗: '+e.message,'error') }
}

// 正規化ビューの企業は検索で絞る（#803）。全社のプルダウンは上限 500 を超えるため作らない。
function debounceNormSearch(){ clearTimeout(normSearchTimer); normSearchTimer=setTimeout(searchNormCompanies,250) }

async function searchNormCompanies(){
  const q = document.getElementById('norm-search').value.trim();
  const sel = document.getElementById('norm-company');
  if(!q){ sel.innerHTML='<option value="">企業を検索してください</option>'; return; }
  try{
    const d = await apiFetch(`/api/companies?limit=50&q=${encodeURIComponent(q)}`);
    if(!d) return;
    const head = d.total > d.items.length ? `${d.total}社該当（先頭${d.items.length}社）` : `${d.total}社該当`;
    sel.innerHTML = `<option value="">${head}</option>`;
    d.items.forEach(c=>{
      const o=document.createElement('option'); o.value=c.edinet_code;
      o.textContent=`${c.sec_code||''} ${c.name}`; sel.appendChild(o);
    });
  }catch(e){
    // 「該当なし」と区別できるよう、候補の欄そのものにも失敗を出す。
    sel.innerHTML='<option value="">検索に失敗しました（もう一度入力してください）</option>';
    log('企業検索失敗: '+e.message,'error');
  }
}

// ── 株価履歴収集 ────────────────────────────────────────────────────
async function loadHistoryCoverage(){
  const el = document.getElementById('history-coverage-body');
  el.innerHTML = '<p class="text-sm" style="text-align:center;padding:10px">読み込み中...</p>';
  try{
    const d = await apiFetch('/api/collect/history/coverage');
    el.innerHTML = `
      <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:8px">
        <div style="background:var(--bg-sunken);border-radius:6px;padding:10px;text-align:center">
          <div class="text-sm">収録企業数</div>
          <div style="font-size:18px;font-weight:700;color:var(--accent-text)">${Number(d.companies).toLocaleString()}</div>
        </div>
        <div style="background:var(--bg-sunken);border-radius:6px;padding:10px;text-align:center">
          <div class="text-sm">総レコード数</div>
          <div style="font-size:18px;font-weight:700;color:var(--status-info)">${Number(d.records).toLocaleString()}</div>
        </div>
        <div style="background:var(--bg-sunken);border-radius:6px;padding:10px;text-align:center">
          <div class="text-sm">最古データ日</div>
          <div style="font-size:14px;font-weight:600;color:var(--text-secondary)">${esc(d.oldest_date||'未収集')}</div>
        </div>
        <div style="background:var(--bg-sunken);border-radius:6px;padding:10px;text-align:center">
          <div class="text-sm">最新データ日</div>
          <div style="font-size:14px;font-weight:600;color:var(--status-good)">${esc(d.newest_date||'未収集')}</div>
        </div>
      </div>`;
  }catch(e){ el.innerHTML = `<p class="text-sm" style="color:var(--status-bad);text-align:center;padding:10px">取得失敗: ${esc(e.message)}</p>`; }
}

// ── J-Quants 収集 ───────────────────────────────────────────────────
let _jqSSE = null;
async function startJQuantsCollection(force = false){
  const days = parseInt(document.getElementById('jq-days').value);
  try{
    await apiFetch('/api/collect/jquants/start',{
      method:'POST',
      body: JSON.stringify({days_back: days, force})
    });
    _jqLog(`J-Quants収集を開始しました（${days}日分）`,'success');
    document.getElementById('jq-progress').classList.remove('hidden');
    document.getElementById('btn-jq-start').disabled = true;
    document.getElementById('btn-jq-force').style.display = 'none';
    document.getElementById('btn-jq-stop').style.display = '';
    _startJQuantsSSE();
  }catch(e){
    const msg = e.message;
    if(msg.includes('既に実行中')){
      _jqLog('既に実行中です。「強制再開」で上書き起動できます','error');
      document.getElementById('btn-jq-force').style.display = '';
    } else if(msg.includes('設定エラー') || msg.includes('JQUANTS')){
      _jqLog('APIキーが未設定です。.env に JQUANTS_API_KEY を設定してください（J-Quants ダッシュボード → API Keys）','error');
    } else {
      _jqLog('収集開始失敗: '+msg,'error');
    }
  }
}

function _startJQuantsSSE(){
  if(_jqSSE){ _jqSSE.close(); }
  _jqSSE = new EventSource(apiBase()+'/api/collect/jquants/stream');
  _jqSSE.onmessage = function(e){
    const d = JSON.parse(e.data);
    if(d.total > 0){
      const pct = Math.round(d.progress / d.total * 100);
      document.getElementById('jq-progress-fill').style.width = pct+'%';
    }
    if(d.new_logs && d.new_logs.length > 0){
      const last = d.new_logs[d.new_logs.length-1];
      document.getElementById('jq-progress-label').textContent = last;
      d.new_logs.forEach(msg => _jqLog(msg,'info'));
    }
    if(!d.running && d.progress > 0){
      _jqSSE.close();
      _onJQuantsComplete();
    }
  };
  _jqSSE.onerror = function(){ _jqSSE.close(); _onJQuantsComplete(); };
}

function _onJQuantsComplete(){
  document.getElementById('jq-progress').classList.add('hidden');
  document.getElementById('btn-jq-start').disabled = false;
  document.getElementById('btn-jq-stop').style.display = 'none';
  document.getElementById('btn-jq-stop').disabled = false;
  _jqLog('J-Quants収集完了','success');
  loadHistoryCoverage();
}

async function stopJQuantsCollection(){
  try{
    await apiFetch('/api/collect/jquants/stop',{method:'POST'});
    _jqLog('停止リクエストを送信しました','info');
    document.getElementById('btn-jq-stop').disabled = true;
    document.getElementById('btn-jq-stop').textContent = '停止中...';
  }catch(e){ _jqLog('停止失敗: '+e.message,'error'); }
}

function _jqLog(msg,type='info'){
  const box = document.getElementById('jq-log');
  const ts = new Date().toTimeString().slice(0,8);
  const el = document.createElement('div'); el.className='log-entry '+type;
  el.textContent = `[${ts}] ${msg}`; box.appendChild(el); box.scrollTop=box.scrollHeight;
}

// ── マクロデータ収集（為替・金利・指数・コモディティ）───────────────
let _macroSSE = null;

async function loadMacroCoverage(){
  try{
    const d = await apiFetch('/api/macro/series');
    if(!d) return;
    const tbody = document.getElementById('macro-coverage-tbody');
    const catLabel = {fx:'FX', rate:'金利', equity:'株価指数', commodity:'コモディティ'};
    const catColor = {fx:'tag-blue', rate:'tag-amber', equity:'tag-purple', commodity:'tag-amber'};
    tbody.innerHTML = d.series.map(s => `
      <tr>
        <td><strong>${esc(s.name)}</strong><br><span style="font-size:11px;color:var(--text-muted)">${esc(s.code)} / ${esc(s.ticker)}</span></td>
        <td><span class="tag ${catColor[s.category]||'tag-gray'}" style="font-size:11px">${catLabel[s.category]||s.category}</span></td>
        <td>${s.rows.toLocaleString()}</td>
        <td>${s.oldest||`<span style="color:var(--text-muted)">—</span>`}</td>
        <td>${s.newest||`<span style="color:var(--text-muted)">—</span>`}</td>
      </tr>
    `).join('');
  }catch(e){ /* ignore */ }
}

async function startMacroCollection(){
  const years = parseInt(document.getElementById('macro-years').value);
  try{
    await apiFetch('/api/collect/macro/start', {
      method:'POST',
      body: JSON.stringify({years_back: years})
    });
    _macroLog(`マクロ収集を開始しました（${years}年分）`,'success');
    document.getElementById('macro-progress').classList.remove('hidden');
    document.getElementById('btn-macro-start').disabled = true;
    document.getElementById('btn-macro-stop').style.display = '';
    _startMacroSSE();
  }catch(e){
    _macroLog('収集開始失敗: '+e.message,'error');
  }
}

function _startMacroSSE(){
  if(_macroSSE){ _macroSSE.close(); }
  _macroSSE = new EventSource(apiBase()+'/api/collect/macro/stream');
  _macroSSE.onmessage = function(e){
    const d = JSON.parse(e.data);
    if(d.total > 0){
      const pct = Math.round(d.progress / d.total * 100);
      document.getElementById('macro-progress-fill').style.width = pct+'%';
    }
    if(d.new_logs && d.new_logs.length > 0){
      const last = d.new_logs[d.new_logs.length-1];
      document.getElementById('macro-progress-label').textContent = last;
      d.new_logs.forEach(msg => _macroLog(msg,'info'));
    }
    if(!d.running && d.progress > 0){
      _macroSSE.close();
      _onMacroComplete();
    }
  };
  _macroSSE.onerror = function(){ _macroSSE.close(); _onMacroComplete(); };
}

function _onMacroComplete(){
  document.getElementById('macro-progress').classList.add('hidden');
  document.getElementById('btn-macro-start').disabled = false;
  document.getElementById('btn-macro-stop').style.display = 'none';
  document.getElementById('btn-macro-stop').disabled = false;
  _macroLog('マクロ収集完了','success');
  loadMacroCoverage();
}

async function stopMacroCollection(){
  try{
    await apiFetch('/api/collect/macro/stop',{method:'POST'});
    _macroLog('停止リクエストを送信しました','info');
    document.getElementById('btn-macro-stop').disabled = true;
  }catch(e){ _macroLog('停止失敗: '+e.message,'error'); }
}

function _macroLog(msg,type='info'){
  const box = document.getElementById('macro-log');
  const ts = new Date().toTimeString().slice(0,8);
  const el = document.createElement('div'); el.className='log-entry '+type;
  el.textContent = `[${ts}] ${msg}`; box.appendChild(el); box.scrollTop=box.scrollHeight;
}

// ── XBRL 再解析 ─────────────────────────────────────────────────────
let _reparseSSE = null;

async function startReparse(){
  const year   = document.getElementById('reparse-year').value.trim();
  const edinet = document.getElementById('reparse-edinet').value.trim();
  const body   = {};
  if(year)   body.year        = parseInt(year);
  if(edinet) body.edinet_code = edinet;
  try{
    await apiFetch('/api/collect/reparse/start', {method:'POST', body: JSON.stringify(body)});
    _reparseLog('再解析ジョブを開始しました', 'success');
    document.getElementById('btn-reparse-start').disabled = true;
    document.getElementById('btn-reparse-stop').style.display = '';
    _startReparseSSE();
  }catch(e){
    _reparseLog('開始失敗: '+e.message, 'error');
  }
}

function _startReparseSSE(){
  if(_reparseSSE){ _reparseSSE.close(); }
  _reparseSSE = new EventSource(apiBase()+'/api/collect/reparse/stream');
  _reparseSSE.onmessage = function(e){
    const d = JSON.parse(e.data);
    if(d.new_logs && d.new_logs.length > 0){
      d.new_logs.forEach(msg => _reparseLog(msg, 'info'));
    }
    if(!d.running && d.progress > 0){
      _reparseSSE.close();
      _onReparseComplete();
    }
  };
  _reparseSSE.onerror = function(){ _reparseSSE.close(); _onReparseComplete(); };
}

function _onReparseComplete(){
  document.getElementById('btn-reparse-start').disabled = false;
  document.getElementById('btn-reparse-stop').style.display = 'none';
  _reparseLog('再解析完了', 'success');
}

async function stopReparse(){
  try{
    await apiFetch('/api/collect/reparse/cancel', {method:'POST'});
    _reparseLog('停止リクエストを送信しました', 'info');
    document.getElementById('btn-reparse-stop').disabled = true;
  }catch(e){ _reparseLog('停止失敗: '+e.message, 'error'); }
}

function _reparseLog(msg, type='info'){
  const box = document.getElementById('reparse-log');
  const ts  = new Date().toTimeString().slice(0,8);
  const el  = document.createElement('div'); el.className = 'log-entry '+type;
  el.textContent = `[${ts}] ${msg}`; box.appendChild(el); box.scrollTop = box.scrollHeight;
}

// ── スクリーニング ──────────────────────────────────────────────────
// 条件を URL に載せる（#1213）。「実行」を押した時点の条件だけを書く（打ちかけの値で URL を動かさない）。
// URL から開いたときは条件を欄へ戻して 1 回だけ実行する——結果そのものは URL に載せず、開くたびに引き直す。
// [欄の id, URL のキー]。数値の欄は数として読める値だけ戻す（URL は人が書き換えられる）。
const SCREEN_NUM_FIELDS = [
  ['sc-rev-growth','rev_growth'], ['sc-op-margin','op_margin'], ['sc-net-margin','net_margin'],
  ['sc-roe','roe'], ['sc-equity-ratio','equity_ratio'], ['sc-de','de'],
  ['sc-per','per'], ['sc-pbr','pbr'], ['sc-div','div'], ['sc-cf','cf'],
];
// 表に描く行数の上限。サーバーは該当する全社を返し、並べ替えと CSV は全社に効く（#1542）
const SCREEN_ROWS_MAX = 500;
// 並べ替えられる列。asc は、見出しを最初に押したときの向き（true＝低い順）
const SCREEN_SORTS = {
  per:          {name:'PER', asc:true},
  pbr:          {name:'PBR', asc:true},
  roe:          {name:'ROE', asc:false},
  op_margin:    {name:'営業利益率', asc:false},
  equity_ratio: {name:'自己資本比率', asc:false},
  div_yield:    {name:'配当利回り', asc:false},
  score:        {name:'スコア', asc:false},
};
let _scSort = null;   // {col, asc}。null は並べ替えなし（受け取った順＝時価総額の大きい順）
function writeScreenUrl(){
  const pairs = {};
  SCREEN_NUM_FIELDS.forEach(([id,key])=>{ pairs[key] = document.getElementById(id).value.trim(); });
  pairs.industry = document.getElementById('sc-industry').value;
  pairs.market   = document.getElementById('sc-market').value;
  pairs.delisted = document.getElementById('sc-include-delisted').checked ? '1' : '';
  pairs.pro      = document.getElementById('sc-include-pro-market').checked ? '1' : '';
  urlStateSet(pairs);
}
async function restoreScreenFromUrl(){
  let any = false;
  SCREEN_NUM_FIELDS.forEach(([id,key])=>{
    const v = urlStateGet(key);
    if(v === null || v.trim() === '' || !Number.isFinite(Number(v))) return;
    document.getElementById(id).value = v; any = true;
  });
  if(urlStateApplySelect('sc-market','market')) any = true;
  if(urlStateGet('delisted') === '1'){ document.getElementById('sc-include-delisted').checked = true; any = true; }
  if(urlStateGet('pro') === '1'){ document.getElementById('sc-include-pro-market').checked = true; any = true; }
  // 並べ替えは一覧にある列だけ。向きが読めなければ、その列の最初の向き
  const col = urlStateGet('sort');
  if(Object.keys(SCREEN_SORTS).includes(col)){
    const dir = urlStateGet('dir');
    _scSort = {col, asc: dir === 'asc' || (dir !== 'desc' && SCREEN_SORTS[col].asc)};
    any = true;
  }
  // 業種の選択肢は API から届く。届いてから戻す（届く前に入れても選択肢に無く、空へ落ちる）
  if(urlStateGet('industry') !== null){
    await loadIndustries();
    if(urlStateApplySelect('sc-industry','industry')) any = true;
  }
  // 引き直すのはスクリーニングのタブで開いたときだけ（ほかのタブでは結果が見えず、問い合わせが無駄になる）
  if(any && urlStateGet('tab') === 'screen') runScreen();
}

async function runScreen(){
  const body = {
    min_rev_growth:  numOrNull('sc-rev-growth'),
    min_op_margin:   numOrNull('sc-op-margin'),
    min_net_margin:  numOrNull('sc-net-margin'),
    min_roe:         numOrNull('sc-roe'),
    min_equity_ratio:numOrNull('sc-equity-ratio'),
    max_de_ratio:    numOrNull('sc-de'),
    max_per:         numOrNull('sc-per'),
    max_pbr:         numOrNull('sc-pbr'),
    min_div_yield:   numOrNull('sc-div'),
    min_cf_ratio:    numOrNull('sc-cf'),
    industry: document.getElementById('sc-industry').value||null,
    market:   document.getElementById('sc-market').value||null,
    include_delisted: document.getElementById('sc-include-delisted').checked,
    include_pro_market: document.getElementById('sc-include-pro-market').checked
  };
  const btn = document.getElementById('btn-screen-run');
  writeScreenUrl();
  clearTabError();
  btn.disabled = true;     // 待っている間に 2 回目を送らない（ボタンが使えない間は Enter も効かない）
  screenResults = [];      // 前の条件の結果を、今の条件の結果と読ませない
  renderScreen('問い合わせ中です…');
  try{
    const d = await apiFetch('/api/screen',{method:'POST',body:JSON.stringify(body)});
    if(!d) return;
    screenResults = d.results;
    renderScreen();
    log(`スクリーニング完了: ${d.count}社ヒット`,'success');
  }catch(e){
    renderScreen(`取得できませんでした（${_errDetail(e)}）。もう一度「実行」を押してください`);
    log('スクリーニング失敗: '+e.message+'。条件を確かめて、もう一度実行してください','error');
  }finally{
    btn.disabled = false;
  }
}

// 件数の文・表・CSV のボタン・見出しの矢印を、ここ 1 か所でそろえて変える（別々に変えると「まだ実行していない」と
// 「合う会社が無い」の見分けが崩れる）。message を渡すのは、結果が無いとき（問い合わせ中・取得失敗）だけ。
function renderScreen(message){
  const rows = message ? [] : sortScreenRows(screenResults, _scSort);
  document.getElementById('screen-status').textContent = message || screenSummary(rows.length, _scSort);
  document.getElementById('screen-table').classList.toggle('hidden', !rows.length);
  document.getElementById('btn-screen-csv').disabled = !rows.length;
  document.querySelectorAll('#screen-table .th-sort').forEach(b=>{
    const on = _scSort !== null && _scSort.col === b.dataset.arg;
    b.querySelector('span').textContent = !on ? '↕' : _scSort.asc ? '▲' : '▼';
    if(on) b.parentElement.setAttribute('aria-sort', _scSort.asc ? 'ascending' : 'descending');
    else   b.parentElement.removeAttribute('aria-sort');
  });
  const num = v => v != null ? Number(v) : '-';
  document.getElementById('screen-tbody').innerHTML = rows.slice(0, SCREEN_ROWS_MAX).map(r=>{
    const score = calcScore(r);
    return `<tr>
      <td><span class="tag tag-blue">${esc(r.sec_code||r.edinet_code)}</span></td>
      <td>${r.edinet_code ? `<a href="/company/${esc(r.edinet_code)}" class="co-link" target="_blank" rel="noopener" style="font-weight:500">${esc(r.company_name)}</a>` : esc(r.company_name)}${r.is_active === false ? ' <span class="tag tag-red" style="font-size:11px">廃止</span>' : ''}</td>
      <td style="white-space:nowrap"><span class="tag tag-amber" style="font-size:11px">${esc(r.industry)||'-'}</span></td>
      <td>${num(r.per)}</td>
      <td>${num(r.pbr)}</td>
      <td class="${(r.roe||0)>10?'text-green':'text-amber'}">${num(r.roe)}</td>
      <td class="${(r.op_margin||0)>10?'text-green':'text-amber'}">${num(r.op_margin)}</td>
      <td>${num(r.equity_ratio)}</td>
      <td>${num(r.div_yield)}</td>
      <td>
        <div class="score-bar">
          <div class="score-track"><div class="score-fill" style="width:${score}%;background:${score>70?'var(--status-good)':score>40?'var(--status-warn)':'var(--status-bad)'}"></div></div>
          <span style="font-size:11px">${score}</span>
        </div>
      </td>
    </tr>`;
  }).join('');
}

// 件数と並び順の文。全社を描かないときは、描いた数と「CSV には全社」を添える
function screenSummary(total, sort){
  if(!total) return '条件に合う会社はありません。条件をゆるめて、もう一度実行してください';
  const n = v => v.toLocaleString('ja-JP');
  const order = sort ? `${SCREEN_SORTS[sort.col].name}の${sort.asc ? '低い' : '高い'}順` : '時価総額の大きい順';
  return total > SCREEN_ROWS_MAX
    ? `該当 ${n(total)} 社（${order}に ${n(SCREEN_ROWS_MAX)} 社を表示。CSV には全社が入ります）`
    : `該当 ${n(total)} 社（${order}）`;
}

// 並べ替えた写しを返す（受け取った順は壊さない）。値の無い社はどちらの向きでも末尾、同じ値どうしは受け取った順のまま
function sortScreenRows(rows, sort){
  if(!sort) return rows;
  const value = r => sort.col === 'score' ? calcScore(r) : r[sort.col];
  const sign = sort.asc ? 1 : -1;
  return rows.map(r => [value(r), r])
    .sort(([a],[b]) => a == null || b == null ? (a == null) - (b == null) : sign * (a - b))
    .map(([,r]) => r);
}

// 見出しを押すたびに、最初の向き → 逆の向き → 並べ替えなし。表に時価総額の列が無いので、戻す手段はここだけ
function nextScreenSort(cur, col){
  const first = SCREEN_SORTS[col].asc;
  if(!cur || cur.col !== col) return {col, asc:first};
  return cur.asc === first ? {col, asc:!first} : null;
}
function sortScreen(col){
  _scSort = nextScreenSort(_scSort, col);
  urlStateSet({sort: _scSort && _scSort.col, dir: _scSort && (_scSort.asc ? 'asc' : 'desc')});
  renderScreen();
}

function calcScore(r){
  let s=0;
  if((r.roe||0)>10) s+=20;
  if((r.op_margin||0)>10) s+=20;
  if((r.equity_ratio||0)>50) s+=15;
  if((r.per||99)<20) s+=20;
  if((r.pbr||99)<2) s+=15;
  if((r.cf_ratio||0)>8) s+=10;
  return s;
}


// ── 正規化ビュー ────────────────────────────────────────────────────
async function loadNormYears(){
  const code = document.getElementById('norm-company').value;
  if(!code){ document.getElementById('norm-content').innerHTML='<p class="text-sm" style="text-align:center;padding:40px 0">企業を選択してください</p>'; return; }
  try{
    const fin = await apiFetch(`/api/financials/${code}`);
    normData[code] = fin.records;
    const sel = document.getElementById('norm-year');
    // 決算期を変えた年は同じ年度に通期が 2 行ある。年度で選ぶと後の期を開けないので、行の番号で選ぶ
    sel.innerHTML = fin.records.map((r,i)=>`<option value="${i}">${Number(r.year)}年度${normMonthsText(r)}</option>`).reverse().join('');
    renderNorm();
  }catch(e){ log('データ取得失敗: '+e.message,'error') }
}

// 12 か月でない決算だけ月数を添える（不明は null＝12 か月扱い・0 は 1 か月未満。企業詳細と同じ読み方）
function normMonthsText(r){
  const m = r.period_months;
  if(m == null || m === 12) return '';
  return Number(m) === 0 ? '（1か月未満）' : `（${Number(m)}か月）`;
}

function renderNorm(){
  const code = document.getElementById('norm-company').value;
  const recs = normData[code];
  if(!recs) return;
  const r = recs[parseInt(document.getElementById('norm-year').value)] || recs[recs.length-1];
  if(!r) return;
  document.getElementById('norm-content').innerHTML = `
    <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:16px">
      <div>
        <div style="color:var(--accent-text);font-weight:500;margin-bottom:8px;font-size:12px">▌ BS 再分類</div>
        ${bsRow('流動資産', toOku(r.bs.current_assets))} ${bsRow('固定資産', toOku(r.bs.noncurrent_assets))}
        ${bsRow('現金・預金', toOku(r.bs.cash))} ${bsRow('総資産', toOku(r.bs.total_assets), true)}
        ${bsRow('流動負債', toOku(r.bs.current_liabilities))} ${bsRow('固定負債', toOku(r.bs.noncurrent_liabilities))}
        ${bsRow('純資産', toOku(r.bs.total_equity))} ${bsRow('自己資本比率', null,false,fmtPct(r.bs.equity_ratio))}
        ${bsRow('BPS', null,false,fmtYen(r.bs.bps))}
      </div>
      <div>
        <div style="color:var(--status-good);font-weight:500;margin-bottom:8px;font-size:12px">▌ PL 再分類</div>
        ${bsRow('売上高', toOku(r.pl.revenue))} ${bsRow('売上総利益', toOku(r.pl.gross_profit))}
        ${bsRow('営業利益', toOku(r.pl.operating_profit))} ${bsRow('経常利益', toOku(r.pl.ordinary_profit))}
        ${bsRow('当期純利益', toOku(r.pl.net_income))}
        ${bsRow('営業利益率', null,false,fmtPct(r.pl.op_margin))}
        ${bsRow('純利益率', null,false,fmtPct(r.pl.net_margin))}
        ${bsRow('売上成長率' + (r.pl.rev_growth_note ? `（${esc(r.pl.rev_growth_note)}）` : ''), null,false,fmtPct(r.pl.rev_growth_display))}
        ${bsRow('EPS', null,false,fmtYen(r.pl.eps))}
      </div>
      <div>
        <div style="color:var(--status-warn);font-weight:500;margin-bottom:8px;font-size:12px">▌ CF 再分類</div>
        ${bsRow('営業CF', toOku(r.cf.operating_cf))} ${bsRow('投資CF', toOku(r.cf.investing_cf))}
        ${bsRow('財務CF', toOku(r.cf.financing_cf))} ${bsRow('フリーCF', toOku(r.cf.free_cf))}
        ${bsRow('設備投資', toOku(r.cf.capex))} ${bsRow('CF/売上比', null,false,fmtPct(r.cf.cf_ratio))}
        <div style="margin-top:12px"></div>
        <div style="color:var(--status-info);font-weight:500;margin-bottom:8px;font-size:12px">▌ バリュエーション</div>
        ${bsRow('時価総額', mnToOku(r.val.market_cap))}
        ${bsRow('PER', null,false,fmtX(r.val.per))}
        ${bsRow('PBR', null,false,fmtX(r.val.pbr))}
        ${bsRow('ROE', null,false,fmtPct(r.val.roe))}
        ${bsRow('配当利回', null,false,fmtPct(r.val.div_yield))}
      </div>
    </div>
    <div style="margin-top:12px;font-size:11px;color:var(--text-muted)">Zスコア: 売上 ${r.zscore?.z_revenue?.toFixed(2)||'-'} / 営業利益率 ${r.zscore?.z_op_margin?.toFixed(2)||'-'} / ROE ${r.zscore?.z_roe?.toFixed(2)||'-'}</div>
  `;
}

// 金額の行は億の値（toOku / mnToOku を通したもの）を受け取る。どの単位から換算したかを
// 呼び出し側で見えるようにする（#911）。
function bsRow(label, oku, bold=false, rawStr=null){
  const v = rawStr !== null ? rawStr : fmtOku(oku);
  const col = rawStr===null && oku!=null && oku<0 ? `color:var(--status-bad)` : '';
  return `<div style="display:flex;justify-content:space-between;padding:3px 0;border-bottom:1px solid var(--border-subtle);font-size:12px">
    <span style="color:var(--text-secondary)">${label}</span>
    <span style="font-weight:${bold?600:400};${col}">${v}</span></div>`;
}

// ── CSV出力 ─────────────────────────────────────────────────────────
async function exportCSV(){
  window.open(apiBase()+'/api/export/csv','_blank');
}
// 画面と同じ順で、該当する全社を出す。結果が無い間はボタンを押せない（renderScreen）
function exportScreenCSV(){
  const h='証券コード,企業名,業種,PER,PBR,ROE%,営業利益率%,自己資本比率%,配当利回%\n';
  const b=sortScreenRows(screenResults, _scSort).map(r=>[r.sec_code,r.company_name,r.industry,r.per,r.pbr,r.roe,r.op_margin,r.equity_ratio,r.div_yield].join(',')).join('\n');
  dl('\uFEFF'+h+b,'screening.csv');
}
function dl(content, name){
  const a=document.createElement('a'); a.href=URL.createObjectURL(new Blob([content],{type:'text/csv'})); a.download=name; a.click();
}

// ── ユーティリティ ────────────────────────────────────────────────
function numOrNull(id){ const v=document.getElementById(id).value; return v===''?null:parseFloat(v); }
function fmt0(n){ return n==null?'-':Math.round(n).toLocaleString(); }
// 比率の % 表示。空欄（null）を文字列連結すると「null%」、`||'-'` で逃がすと 0 まで「-%」になる（#906）。
// 桁は VIEW の丸め（小数第 2 位）に合わせる。
function fmtPct(v){ return (v==null || isNaN(v)) ? '—' : Number(v).toFixed(2) + '%'; }
// 億・円・倍の表示も同じ形にする（#911）。空欄は「—」、値があるときだけ単位を付ける。
// `||'-'` で逃がすと 0 も空欄扱い（「-円」「-倍」）になり、空欄でも単位だけが残る。
// 億は toOku / mnToOku（common.js）で換算した値を受け取る。桁は企業詳細ページと同じ小数第 1 位
// （整数に丸めると、億に満たない金額が「0億」になり空欄と 0 の区別とぶつかる）。
function fmtOku(v){ return (v==null || isNaN(v)) ? '—' : (v<0?'▲':'') + Math.abs(v).toLocaleString('ja-JP',{maximumFractionDigits:1}) + '億'; }
function fmtYen(v){ return (v==null || isNaN(v)) ? '—' : Number(v).toLocaleString('ja-JP',{maximumFractionDigits:2}) + '円'; }
function fmtX(v){ return (v==null || isNaN(v)) ? '—' : Number(v).toFixed(2) + '倍'; }
const _TABS = ['collect','stockmarket','dataview','screen'];
// initial=true は起動時の表示（URL に書かない。既定のタブで開いただけの URL に ?tab=collect を足さない）
function showTab(t, initial){
  clearTabError();
  _TABS.forEach(x=>document.getElementById('tab-'+x).classList.toggle('hidden',x!==t));
  document.querySelectorAll('.nav-btn[data-tab]').forEach(b=>b.classList.toggle('active',b.dataset.tab===t));
  // 帯が横に流れる幅（スマホ）では、今いるタブを帯の中央へ寄せる。動かすのは帯の中だけで、ページは動かさない
  const on = document.querySelector('.nav-btn.active'), nav = on.parentElement;
  nav.scrollLeft = on.offsetLeft - nav.offsetLeft - (nav.clientWidth - on.offsetWidth) / 2;
  // 開いているタブを URL に残す（再読込・戻る・共有で同じタブへ戻る・#1213）。履歴は積まない
  if(initial !== true) urlStateSet({tab: t});
  if(t==='dataview') loadDB();
  if(t==='stockmarket') loadMacroCoverage();
}

// ── 市場データ更新 ────────────────────────────────────────────────────
let marketSSE = null;

async function startMarketUpdate(force = false) {
  // 株価テーブル由来の一括反映（#428）。件数指定は無い（DB 側で全社を1クエリ更新）。
  try {
    await apiFetch('/api/collect/market-data', {
      method: 'POST',
      body: JSON.stringify({ force })
    });
    mktLog('市場データ更新ジョブを開始しました', 'success');
    document.getElementById('market-progress').classList.remove('hidden');
    document.getElementById('btn-market').disabled = true;
    document.getElementById('btn-market-force').style.display = 'none';
    document.getElementById('btn-market-stop').style.display = '';
    startMarketSSE();
  } catch(e) {
    const msg = e.message;
    if (msg.includes('既に実行中')) {
      mktLog('既に実行中です。「強制再開」ボタンで上書き起動できます', 'error');
      document.getElementById('btn-market-force').style.display = '';
    } else {
      mktLog('開始失敗: ' + msg, 'error');
    }
  }
}

async function stopMarketUpdate() {
  try {
    await apiFetch('/api/collect/market-stop', { method: 'POST' });
    mktLog('停止リクエストを送信しました', 'info');
    document.getElementById('btn-market-stop').disabled = true;
    document.getElementById('btn-market-stop').textContent = '停止中...';
  } catch(e) { mktLog('停止失敗: ' + e.message, 'error'); }
}

function startMarketSSE() {
  if (marketSSE) { marketSSE.close(); }
  marketSSE = new EventSource(apiBase() + '/api/collect/market-stream');
  marketSSE.onmessage = function(e) {
    const d = JSON.parse(e.data);
    if (d.total > 0) {
      const pct = Math.round(d.progress / d.total * 100);
      document.getElementById('market-progress-fill').style.width = pct + '%';
      document.getElementById('market-progress-label').textContent = `更新中... ${d.progress}/${d.total}社 (${pct}%)`;
    }
    (d.new_logs || []).forEach(msg => mktLog(msg, 'info'));
    if (!d.running && d.progress > 0) {
      marketSSE.close();
      document.getElementById('market-progress').classList.add('hidden');
      document.getElementById('btn-market').disabled = false;
      const stopBtn = document.getElementById('btn-market-stop');
      stopBtn.style.display = 'none';
      stopBtn.disabled = false;
      stopBtn.innerHTML = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="18" height="18" rx="2"/></svg> 停止';
      mktLog('市場データ更新完了', 'success');
    }
  };
  marketSSE.onerror = function() {
    marketSSE.close();
    document.getElementById('btn-market').disabled = false;
    document.getElementById('btn-market-stop').style.display = 'none';
    checkMarketStatus();
  };
}

async function checkMarketStatus() {
  try {
    const d = await apiFetch('/api/collect/market-data/status');
    mktLog(`ステータス: ${d.running ? '実行中' : '完了'} | ${d.progress}/${d.total}社`, 'info');
    if (d.running) {
      document.getElementById('market-progress').classList.remove('hidden');
      startMarketSSE();
    }
  } catch(e) { mktLog('ステータス取得失敗: ' + e.message, 'error'); }
}

function clearMarketLog() { document.getElementById('market-log-box').innerHTML = ''; }

function mktLog(msg, type='info') {
  const box = document.getElementById('market-log-box');
  const ts = new Date().toTimeString().slice(0,8);
  const el = document.createElement('div');
  el.className = 'log-entry ' + type;
  el.textContent = `[${ts}] ${msg}`;
  box.appendChild(el);
  box.scrollTop = box.scrollHeight;
}

// ── ウィザード状態管理 ──────────────────────────────────────────────────
async function initWizardState() {
  try {
    const d = await apiFetch('/api/stats');
    const noFin = d.records === 0;
    ['btn-market', 'btn-jq-start'].forEach(id => {
      const el = document.getElementById(id);
      if (!el) return;
      // initLightMode と非同期で競うので、閲覧専用なら有効へ戻さない（#733）
      el.disabled = noFin || _writesBlocked;
      if (!_writesBlocked) el.title = noFin ? '先に財務データを収集してください' : '';
    });
    document.getElementById('stockmarket-prereq-banner').classList.toggle('hidden', !noFin);
  } catch(e) {}
}
function log(msg,type='info'){
  const box=document.getElementById('log-box');
  const ts=new Date().toTimeString().slice(0,8);
  const el=document.createElement('div'); el.className='log-entry '+type;
  el.textContent=`[${ts}] ${msg}`; box.appendChild(el); box.scrollTop=box.scrollHeight;
  // ログの箱は「財務データ収集」タブの中にある。他のタブを開いている間の失敗は見えず、
  // スクリーニングの失敗が「0社」に見えていた。失敗だけは、どのタブからも見える欄へも出す。
  if(type==='error' && document.getElementById('tab-collect').classList.contains('hidden')) showTabError(msg);
}
function showTabError(msg){
  const el=document.getElementById('tab-error');
  el.textContent=msg+'（詳しい経過は「財務データ収集」タブのジョブ実行ログにあります）';
  el.classList.remove('hidden');
}
function clearTabError(){
  const el=document.getElementById('tab-error');
  el.textContent=''; el.classList.add('hidden');
}
function clearLog(){ document.getElementById('log-box').innerHTML=''; }

// ── 閲覧専用モード初期化（#733）──────────────────────────────────────────
// 収集ルーターの書き込み系はサーバ側で一律 403。ここは押せないことを見せる補助で、
// 書き込み API を叩くボタンに data-writes を付けておけば一括で無効化される。
async function initLightMode(){
  try{
    const r = await fetch('/api/system/info');
    const d = await r.json();
    if(!d.writes_blocked) return;
    _writesBlocked = true;
    document.getElementById('light-mode-banner').style.display = '';
    document.querySelectorAll('[data-writes]').forEach(btn => {
      btn.disabled = true;
      btn.title = '閲覧専用の環境です。ローカルPCから実行してください';
      btn.style.opacity = '0.4';
    });
  }catch(e){ /* 取得失敗は無視 */ }
}

// 初期化
initAuth();
initLightMode();
// URL の ?tab= で開く。一覧に無い値は無視して既定（財務データ収集）で開く（#1213）
{
  const urlTab = urlStateGet('tab');
  showTab(_TABS.includes(urlTab) ? urlTab : 'collect', true);
}
checkApi();
// 「実行」と、条件の欄での Enter を同じ入口で受ける
document.getElementById('screen-form').addEventListener('submit', e => { e.preventDefault(); runScreen(); });
restoreScreenFromUrl();

// 画面離脱時にタイマー・SSE・debounce タイマーをまとめてクリーンアップ
// （SPA 的なタブ切替はしていないので beforeunload のみで十分）
window.addEventListener('beforeunload', () => {
  if (searchTimer) clearTimeout(searchTimer);
  for (const sse of [_smartSSE, _collectSSE, _jqSSE, marketSSE]) {
    if (sse) { try { sse.close(); } catch(_) {} }
  }
});

// data 属性ハンドラ用ヘルパ（this=対象要素）
function clearById(){ const el=document.getElementById(this.dataset.target); if(el) el.innerHTML=''; }
function toggleDisplay(){ const el=document.getElementById(this.dataset.target); if(el) el.style.display = this.checked ? '' : 'none'; }


// ===== CSP: インラインハンドラ撤廃のためのイベント委譲ディスパッチャ =====
// 要素の data-click / data-change / data-input / data-keydown = 呼び出す関数名、
// data-arg / data-arg2 = 引数（'true'/'false' は真偽値に変換）。委譲のため動的生成要素にも有効。
// fn.apply(el, args) により this=要素 を保存する（インラインハンドラ互換）。
function _coerceArg(v){ if(v===undefined) return undefined; if(v==='true') return true; if(v==='false') return false; return v; }
function _wireDelegate(eventType, key){
  document.addEventListener(eventType, function(e){
    const el = e.target.closest('[data-'+key+']');
    if(!el) return;
    const fn = window[el.dataset[key]];
    if(typeof fn !== 'function') return;
    const args=[];
    if('arg' in el.dataset)  args.push(_coerceArg(el.dataset.arg));
    if('arg2' in el.dataset) args.push(_coerceArg(el.dataset.arg2));
    fn.apply(el, args);
  });
}
['click','change','input','keydown'].forEach(function(ev){ _wireDelegate(ev, ev); });
