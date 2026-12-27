# CLAUDE.md

日本株財務分析ツール。Claude Code への動作指示ファイル。詳細な参照情報は下記ドキュメントへ分離している（毎セッションのトークン節約のため、CLAUDE.md は **索引＋必須ルール** に限定）。

## ドキュメント索引

| 文書 | 内容 | 読むタイミング |
|---|---|---|
| [VISION.md](docs/VISION.md) | プロジェクト目的・ロードマップ・ライブラリ採用基準 | 方針・採用判断時 |
| [ARCHITECTURE.md](docs/ARCHITECTURE.md) | 全体構成・ER図・各種フロー図・APIエンドポイント・ファイル役割 | 設計詳細が必要なとき |
| [GOTCHAS.md](docs/GOTCHAS.md) | 既知のハマりどころ（XBRL / CF / capex / 時刻 / 業種 / 認証実装メモ / 進捗仕様 / **ローカルバッチの実行環境**） | 収集・分析の実装時 |
| [DEPLOYMENT.md](docs/DEPLOYMENT.md) | 運用ガイド：データ収集とバッチの暦＋ローカルと Render の役割分担＋外部サービス制約（Supabase / J-Quants ほか） | デプロイ・収集・インフラ設計時 |
| [MODELS.md](docs/MODELS.md) | 分析モデル解説＋モデル固有の制約 | 分析モデル変更時 |
| [PLUGIN_REFERENCE.md](docs/PLUGIN_REFERENCE.md) | `plugins/` 各ファイルの実装リファレンス（内部契約・producer・heavy・実測値）。理論は MODELS.md が正本 | プラグイン実装を触るとき |
| [SCRIPTS_REFERENCE.md](docs/SCRIPTS_REFERENCE.md) | `scripts/` と起動用 `*.ps1` の実装リファレンス（役割・守ること・実測値） | バッチ・スクリプトを触るとき |
| [MODULE_REFERENCE.md](docs/MODULE_REFERENCE.md) | 直下のモジュール・画面・workflow の実装リファレンス（§10 の長い行の詳細） | それらを触るとき |
| [M-1](docs/M1_MACRO_MODEL_GUIDE.md)・[M-2](docs/M2_MACRO_GBDT_GUIDE.md)・[M-3](docs/M3_STATE_SPACE_GUIDE.md) の副読本 | M-1・M-2・M-3 の初心者向け副読本。予備知識ゼロから設計思想を解説。正式版は MODELS.md §9・§11・§12 | 各モデルの考え方を噛み砕いて把握したいとき |
| [SKILLS_AND_AGENTS.md](docs/SKILLS_AND_AGENTS.md) | スキル／エージェントの索引マニュアル | スラッシュコマンドや調査エージェントを使うとき |
| [FUTURE_TASKS.md](docs/FUTURE_TASKS.md) | **Issue 運用ガイド＋設計制約**（残タスクの正本は GitHub Issues。本書はタスク実体を持たない）。完了項目は `docs/archive/IMPROVEMENTS.md` へ集約 | リファクタ着手・改善項目の参照時 |
| [adr/README.md](docs/adr/README.md)・[archive/](docs/archive/README.md) | 設計判断（ADR）の索引／完了済みの記録と過去のレビュー（現行参照に使わない） | 決定の経緯を知りたいとき |
| [TREND_LEDGER.md](docs/TREND_LEDGER.md) | 外から見つけた改善案の採否（`/trend-scan`・ADR-0093）。**測るのは12か月に4本まで・結果は必ずここへ** | 新しい手法を提案・計測するとき |
| [CONTEXT.md](CONTEXT.md) | ドメイン用語集（再分類項目・分析特徴量・表示項目・パラメータ契約・分析の階層等の用語定義） | 用語の定義・整合性を確認したいとき |
| [DESIGN.md](DESIGN.md) | 画面の見た目の約束（色トークンの役割・書体・共通部品・禁止事項）と変更時に合わせるテスト | 画面・テンプレートを触るとき |
| [batch-ops](.claude/skills/batch-ops/SKILL.md) | 起動・収集・各バッチ・株価修復の全コマンド | バッチ／収集／修復を実行するとき |

> **設計の前に [DEPLOYMENT.md](docs/DEPLOYMENT.md) の「外部サービス制約」節を必ず参照**：無料プラン制約（stooq ブロック・Supabase 500MB・J-Quants レート制限等）に違反しない方式を選ぶこと。

---

## 動作設定

- **日本語応答**。
- **ツール実行前（許可ダイアログが出る場合のみ）**: 次形式の前置きを出力する（allow リスト登録済みで自動実行されるものは不要）:
  ```
  🔧 実行: [操作名] / 目的: [なぜ必要か]
  ↓ 次の許可ダイアログで「許可」を選択してください
  ```
- **ツール実行後**: 結果の要点を日本語で表示。

### サブエージェント運用方針（トークン節約）

- **広範な多ファイル調査・大きいドキュメント（ARCHITECTURE.md / MODELS.md 等）の全文精読は、サブエージェント（`Explore` または `financial-app-explorer`）へ逃がし、結論だけ受け取る**。メインコンテキストに全文を載せないことでトークンを節約する。
- **単純な編集・既知ファイルのピンポイント変更ではエージェントを起動しない**。コールドスタートで再探索が走り、かえって高コストになる。
- 起動するのは「調査範囲が不確実」「複数箇所を横断」「全文読込が必要」なときに限る。

---

## 起動・実行コマンド

起動・収集・各バッチ・株価修復の全コマンドは [.claude/skills/batch-ops/SKILL.md](.claude/skills/batch-ops/SKILL.md)（スキル `batch-ops`）にある。
バッチを叩く／収集を回す／株価を修復する場面ではこのスキルを読むこと。テストは `pytest`（`pytest.ini` で `testpaths=tests` 固定）。

---

## ファイル構成（主要のみ）

| ファイル | 役割 |
|---|---|
| `database.py` | テーブル定義・upsert・派生指標（成長率・Zスコア等）を都度算出する `financial_metrics` VIEW の定義 |
| `db_egress.py` | Egress 台帳＋サーキットブレーカ（ADR-0034/0037）。**歯止めはプロセス予算と請求サイクル累計の2軸**（片方へ戻さない）。集計は `python -m scripts.egress_report`。詳細は [MODULE_REFERENCE.md](docs/MODULE_REFERENCE.md#db_egresspy) |
| `scripts/batch_common.py` | ローカル駆動バッチの共通骨格＝**「走らなかったことを検知する」仕組みの唯一の源**。**子の出力はログへ直結する／生の接続文字列は出さない／Σ予算＋マージン ≤ 窓／予算は締切（`FINAPP_STEP_DEADLINE_UTC`）として子へ渡し、予算の無いステップでは消す**（ADR-0054）。詳細は [SCRIPTS_REFERENCE.md](docs/SCRIPTS_REFERENCE.md#scriptsbatch_commonpy) |
| `batch_freshness.py` | 足跡（`*_last_run`）と成果物の前進（`PRODUCERS`）を**測る**層。watchdog と `/api/morning` が共有する。**producer は watchdog の起票にだけ出す**（`collect()` / `summarize()` を触らない）。`macro_beta` は **live の行だけ**数える。**API から `scripts/check_batch_freshness.py` を import しない**（import 時に接続先を書き換える）。詳細は [MODULE_REFERENCE.md](docs/MODULE_REFERENCE.md#batch_freshnesspy) |
| `scripts/check_batch_freshness.py` | **バッチ鮮度 watchdog**（ADR-0042）。**閾値は `cadence` と `run_*.WINDOW_MIN` から導出し、実測から逆算しない・書き写さない／バッチの判定は `*_last_run` のみ／成果物の固着は `PRODUCERS` で別に起票する／通知経路（`gh`）は健全な回にも確かめる／ok へ戻った起票は自動で閉じる（コメントを付けると止まる）**。exit 0/2/3。詳細は [SCRIPTS_REFERENCE.md](docs/SCRIPTS_REFERENCE.md#scriptscheck_batch_freshnesspy) |
| `scripts/mirror_*.py` | ミラーの pull / sync / verify（共有基盤 `mirror_common.py`）。**pull / sync は定常運転では使わない**（`verify` はバックアップ復元先の突合用）。規則は設計制約、詳細は [SCRIPTS_REFERENCE.md](docs/SCRIPTS_REFERENCE.md#scriptsmirror_commonpy) |
| `weekly_price_cache.py` | 週次株価の run 間差分ロードキャッシュ（規則は設計制約）。緊急停止は `FINAPP_WEEKLY_CACHE=0`。詳細は [MODULE_REFERENCE.md](docs/MODULE_REFERENCE.md#weekly_price_cachepy) |
| `corporate_actions.py` | 企業イベント台帳（F の検出器・登録表・TTM の分割窓・ADR-0062）。**一晩1回作り F の表と TTM へ同じものを渡す／本番から `scripts/` を import しない** |
| `index_events.py` | 指数イベント台帳（TOPIX の移行措置・新規採用を公表日 as-of で時点再現・ADR-0068）。**F・TTM・`tradable_filters` へ流さない／一覧はリポジトリへ入れない（`.index_lists/`）** |
| `ttm_composite.py` | TTM 行（直近12か月）の合成（ADR-0051）。夜間に `ttm_financial_records` を全置換し、`financial_metrics_with_ttm` VIEW が通期と並べる（規則は設計制約）。**純関数ブロックは database・scripts を import しない**。詳細は [MODULE_REFERENCE.md](docs/MODULE_REFERENCE.md#ttm_compositepy) |
| `sector_gap_asof.py` | **時点再現の gap_ratio**（ADR-0057）。学習パネル（`build_period_panel`）とバックテストの開始日（`gaps_on`・#1248）が使う。**`regression_results` へ書かない／株価は `financial_records.stock_price` を読まず月末の週次終値×F／回帰の設定は `NIGHTLY_PARAMS` を借りる／ridge の α は LOO で選ぶ（KFold へ戻さない・ADR-0058）**。詳細は [MODULE_REFERENCE.md](docs/MODULE_REFERENCE.md#sector_gap_asofpy) |
| `sysmem.py` | 常駐メモリ／物理メモリ／CPU 実測の**唯一の源**。**ctypes を書き写さない／psutil は入れない／測るのはプロセスツリーの合計**（単体 pid は静かに誤る）。詳細は [MODULE_REFERENCE.md](docs/MODULE_REFERENCE.md#sysmempy) |
| `collector.py` | オーケストレータ＋後方互換の再エクスポート層＋CLI（実体は下記8分割） |
| `collector_utils.py` | 収集系共通の設定定数・ロガー。**`EDINET_BASE` は `api.edinet-fsa.go.jp`**（旧 `disclosure.` へ戻さない）。**例外文字列は `redact_secrets()` で API キーを消す**／**「走ったが全部失敗した」を失敗として現す**。詳細は [GOTCHAS.md](docs/GOTCHAS.md) |
| `collector_master.py` | 企業/業種マスタ収集（EDINET コードリスト・JPX 業種）。**JPX の Excel URL は一覧ページから解決する**（定数へ書き戻さない）／**xlsx 経路は数値コードを `int` で返す**（`float` だけ見ない）。詳細は [GOTCHAS.md](docs/GOTCHAS.md) |
| `collector_financials.py` | XBRL 財務収集・パース・CF/PL-BS 補完・全件収集 |
| `collector_prices.py` | 株価（Yahoo/J-Quants）・市場データ更新・段差の検出と修復 |
| `collector_macro.py` / `collector_yahoo.py` | マクロ系列の定義と収集 / Yahoo の取得（株価とマクロが共有） |
| `collector_interim.py` | 半期(H1)財務収集（period_type='H1'）。**H1 判定は DEI `Q2`/`HY` の両方**（新式は `HY` を名乗る）。詳細は [GOTCHAS.md](docs/GOTCHAS.md) |
| `collector_disclosures.py` | 会社予想（ガイダンス）開示収集（J-Quants `/fins/summary`→`statement_disclosure`）。**予想の中身は順位や点数に使わないが収集は止めない**（買う前の確認 `buy_checks.py` の表示・株数の J-Quants 経路・TTM の会計基準判定が読む）。詳細は [MODULE_REFERENCE.md](docs/MODULE_REFERENCE.md#collector_disclosurespy) |
| `api.py` | FastAPI アプリ本体（HTMLページ配信・認証/CORSミドルウェア・`/api/system/info`・`/heartbeat`）。REST ルート実体は `routers/` へ委譲（`/health` も `routers/auth.py`） |
| `routers/` | REST ルーター6本（`auth` / `collect` / `market` / `analysis` / `morning` / `portfolio`）。エンドポイント定義の実体 |
| `portfolio_ledger.py` | 売買の記録（`trade_ledger`）から保有・損益・対 TOPIX の期間リターンを導出（#1222）。**記録は追記のみ（訂正は取消の行）／実際の売買をコード・テスト・文書へ書き写さない（public）／分割は記録の行で直し、公式の係数で自動補正しない** |
| `virtual_portfolio.py` | 仮想運用＝**運用の成功指標を測る唯一の層**（写した予測どおりに売買したと仮定・対 TOPIX・ADR-0085）。**実際の売買で成否を測らない／`START_MONTH` を過去へ動かさない／結果を DB へ保存しない／M-6 と M-2 の優劣をここで決めない** |
| `plugins/` | 分析モデル（自動検出方式）。理論は [MODELS.md](docs/MODELS.md)、実装詳細は [PLUGIN_REFERENCE.md](docs/PLUGIN_REFERENCE.md) |
| `templates/*.html` | 画面テンプレート。JS は CSP 対応で `static/js/<page>.js` へ外部化。**ダッシュボードとログイン以外の全画面はグローバルナビ `.gnav` を持つ**（`tests/test_templates_nav.py` が照合）。画面一覧は [ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| `_pipeline_gh.py` / `_pipeline_incremental.py` | 全件収集（GitHub Actions `full-pipeline.yml`・手動のみ）/ 差分収集（**ローカル夜間バッチの収集入口**・GHA の cron は #503 で停止） |

完全なファイル役割一覧・処理フロー・ER図は [ARCHITECTURE.md](docs/ARCHITECTURE.md) を参照。

---

## GitHub ワークフロー（Issue の自動解決）

Issue は `/next-issue` が優先度順に回す（人は計画承認と人の担当分だけ。PR→CI→squash 自動マージ→次の Issue。手動マージ廃止）。main マージ＝Render 自動デプロイ。

- **main へ直接 push しない**。Issue 外の依頼も PR→CI 通過後に `gh pr merge --squash --match-head-commit`。
- **元のフォルダは main から動かさない**（バッチがここのコードを読む）。ブランチは `.claude/worktrees/` に切る。
- **バッチ実行中はローカル pytest と元フォルダの pull を見送り、検証を CI に委ねる**（判定と理由は [FUTURE_TASKS.md](docs/FUTURE_TASKS.md)）。

### タスク管理（残タスクの正本＝GitHub Issues）

タスク実体をメモリや docs に二重記載しない（過去はこの二重記載が乖離源になった）。

- **起票**: `gh issue create`（`priority:high|medium|low`、コード変更なしは `ops`）。粒度は「該当／問題／改善案／検証」。`ops`・`help wanted` は全自動では拾わない（通常は人の作業を手順で渡して進める）。
- **完了の同期**: PR 本文に `Closes #N`。**main マージで自動クローズ**。

**セッション開始時**: `./run_daytime.ps1 -Queue` と `.logs/daytime_*.log` の最新を見る。実測待ちの Issue は日中枠（#618）が平日に窓へ収まるだけ進めており（#707）、**前回セッション以降に結果が出ている**ことがある。見ないまま同じ実測を手で回すと、並走で結果を汚したうえに丸1日ぶんの計算を捨てる。見積りで置いた `measured_min` は実走ログの `END <step>: exit=0 (N.N分)` から**実測へ差し替える**（直後の `WARN` で PC の利用と重なった回は使わない）。

**セッション終了時**: 変更は（`.env`・機密を除外して）PR にしてマージまで運ぶ（止まったら PR・worktree を残して理由を報告）。**残タスクが生じたら Issue 化**してから終了する。

---

## 設計制約（変えてはいけないこと）

- **`upsert_financial` の入力**: `{bs,pl,cf,derived,val,nonfin}`。bs/pl/cf は `bs_` 等プレフィックス付きで DB カラムにマップ、derived は破棄（VIEW で算出）、val/nonfin はプレフィックス無しの直接列へ。**未知キーは silent-drop せず raise**（fail fast）。
  - **補足（`calc_derived` の永続化列との関係）**: 破棄されるのは入力の `derived` キーのみ。`calc_derived`（collector_financials.py）は free_cf / ebitda / nonoperating_income 等を **`cf`/`pl` セクションに入れて返す**ため、これらは `cf_free_cf` / `pl_ebitda` 等の**実列へ永続化される**（VIEW 算出ではない）。「軽い派生（成長率・Zスコア等）は VIEW で都度算出・非永続」と「収集時に確定する派生額は実列へ保存」を区別すること。
- **再分類項目の追加は1箇所**: `FinancialRecord`（database.py）の列に `info={"xbrl": [...]}` で生タグを併記するだけ。`XBRL_MAP`（collector_financials.py）は `build_xbrl_map()` が列 info から逆引き生成するため手書きしない（列定義が唯一の源）。接頭辞なし列（val/nonfin）は `info["section"]` を明示。parse 側の例外ロジック（連結優先度・capex ラベル照合・OperatingRevenue1 フィルタ）は collector_financials.py に残す。
- **`run_full_collection` の `df_master` は常に全件**（`max_companies` で絞らない）。`max_companies` は書類収集件数の上限のみ。`collect_doc_ids_for_period` の `max_companies` は全期間スキャン後に先着N社へ絞る（早期終了禁止）。
- **認証ミドルウェアは `/api/auth/` プレフィックスを常に通過**させる（ログインAPI自体を守ると詰まる）。
- **`/api/gap-analysis` は業種別OLS（sector_ols）実行後でないと404**。`depends_on` を `plugins.ensure_dependencies` が runner（`/api/plugins/{name}/run`→400）と専用エンドポイント（`/api/gap-analysis`→404）で強制する（producer の `produced_output` で判定）。`/api/regression` という実エンドポイントは無く、回帰は `/api/plugins/sector_ols/run` 経由。
- **プラグイン起動は `plugins.execute_plugin(plugin, raw, db)` が単一入口**（runner / `/api/recommend` / `/api/gap-analysis` / テストが共用）。内部で `coerce_params`→`ensure_dependencies`→`execute`。例外（`ValueError`/`DependencyError`）は握らず送出し、各 endpoint が HTTP へマップ（gap-analysis→404・runner→400 の差を保つ）。**`execute` は同期（`def`）で実装する（`async def` 禁止）**——`asyncio.to_thread` へオフロードされるので、`async def` だと未 await のコルーチンが返って壊れる（理由は [GOTCHAS.md](docs/GOTCHAS.md)・#357）。
- **`params_schema()` はパラメータ契約**（CONTEXT.md「パラメータ契約」）。`type`（ウィジェット）と `dtype`（データ型: int/float/str/list[str]/bool/dict）の2軸を持ち、dtype は `number`/`slider` にのみ明示必須（他は type から推論）。型変換・default 補完・bounds(min/max)/membership(options) 検証は `coerce_params`（`plugins/utils.py`）が一手に担い、**違反は reject（ValueError）**。`execute` は coerce 済み typed params を受け取り、意味的 validation（features 非空・weights 合計≠0 等）だけ持つ。bool ウィジェットは `checkbox` に統一（`boolean`/`bool` 禁止）。
- **CORS は `ALLOWED_ORIGIN` 環境変数で制御**（デフォルト `http://localhost:8000`）。
- **正本はローカル PostgreSQL**（ADR-0038）。Supabase は Render 用の写し＋ Storage のバックアップ置き場で、**Postgres へ書くのは `render_sync` だけ**（毎晩全置換・`finapp_sync`・ADR-0081）。**重い計算は日中キュー（`scripts/run_daytime.py`）へ積み、走っている間は何も並走させない**（所要が延びる・答えが変わらないと測れたのは小規模の macro_beta だけ・#1388）。**バッチ同士は `scripts/batch_gate.py` の門で待つ（時刻の割り振りへ戻さない・待ち印を実行中に数えない・ADR-0090）**。**H1・会社予想の収集は日中枠の暦が積む（手で積まない）／月次系の起動日と祝日・年末年始は並走に敏感な仕事を取り出さない（`run_daytime.HOLIDAYS` は毎年足す）**。**日中キューは結論を出した失敗を戻さず、プロセスごと消えた中断だけ1回先頭へ戻す**。**M-1 探索を月次本体に置けるのは候補が1つの間だけ**（ADR-0046）。**収束ゲートは変数ごとの `r_hat` の p99**（全パラメータの max ではない）。**落ちた run は `status=quarantined` で保全し exit は非0**。**「走らなかったこと」の検知は `scripts/check_batch_freshness.py`**（GHA はローカル DB を見られない）。**収集の入口は `_pipeline_incremental.py`**（`collector.py --incremental` は株価を更新せず、エラーも出ない）。**バックアップは `scripts/run_backup.py` が回す**（手動へ戻さない）／**`backup_push --dest storage` でもローカル世代の掃除は走らせる**。暦・窓・所要の実測は [DEPLOYMENT.md](docs/DEPLOYMENT.md)、仕組みと経緯は [ARCHITECTURE.md](docs/ARCHITECTURE.md)。
- **ミラー（`scripts/mirror_*.py`）の書き込み先はローカル限定**（ADR-0035）。`guard_dest_local()` がリモート dest を弾く＝**ミラーは本番へ書かない**。接続先の解決は `database.resolve_database_url()` へ委譲し**二重実装しない**。**restore は FK 依存順に1表ずつ**（ダンプの TOC 順に頼らない）。**表を足したら `SYNC_PLAN` と `render_sync.REPLICA_PLAN` へ1行ずつ**（テストが照合）。範囲・再取得窓・経緯は [DEPLOYMENT.md](docs/DEPLOYMENT.md)・[GOTCHAS.md](docs/GOTCHAS.md)。
- **週次株価の差分ロード（`weekly_price_cache.py`）は速さだけを担う**（ADR-0036）。正しさは指紋・DB 側の世代印・行数照合が持ち、**どれかが外れたら必ずフルロードへ倒す**（不一致のまま続行する分岐を作らない）。不変条件: **差分条件 `week_start >= :since` は既存の500社チャンクの中に足す／SELECT の列を増やさない／キャッシュのワイヤ形式は素タプル**。**過去週を遡って書き換える処理を足したら世代印を進める**。`27週` の唯一の源は `database.WEEKLY_OVERLAP_DAYS`（ミラー同期と共有）。理由は [GOTCHAS.md](docs/GOTCHAS.md)。
- **接続先は `FINAPP_DB_TARGET`（`local` 既定 / `prod`）で切り替える**（`database.resolve_database_url()`・#503）。**`.env` に `DATABASE_URL` があるだけでは Supabase へ行かない**。`prod` を明示するのは `render.yaml` の1箇所だけで、**未設定でも `RENDER` 環境変数があれば prod へ倒す**（無いと Render が空の DB に繋がって0件に化ける）。明示指定が常に最優先。**`local` の解決先がリモートなら import 時に `RuntimeError`**／`prod` で `DATABASE_URL` 未設定は警告どまり／未知の値は `ValueError`。`launch.py` の既定値の写しは `tests/test_db_target.py` が照合する。詳細は [DEPLOYMENT.md](docs/DEPLOYMENT.md)「接続先の切り替え」。
- **セッション設定の唯一の源は `database.SESSION_FIXES`**（ADR-0043）。`engine` の `connect` フックで適用し、ミラーはこれを再利用する（固有の `extra_float_digits` だけ足す）。**書き写して二重定義に戻さない**（片側だけ `TimeZone=UTC` だと naive な DateTime が JST で保存され、書き込みは成功するので沈黙する・#565）。**ロール既定や `postgresql.conf` は変えない**。実 PG での再発検知は `tests/test_tz_postgres.py`（`FINAPP_TEST_PG_URL` 必須・CI では skip）。経緯は [GOTCHAS.md](docs/GOTCHAS.md)。
- **J-Quants catchup は `AdjC != C` の行を書かない**（ADR-0053）。**登録済みスピンオフ（`SPINOFF_ADJUSTMENTS`）の権利落ち前の日付も書かない——係数を掛けて書く経路を作らない**。**判定は返ってきた行の中で完結させる**（DB の既存値を参照しない）／**丸め許容は `collector_utils.rounding_tolerance` を修復側と共有する**／`C` 欠落は `scale_unknown` として別に数える。**仕組みを直す前にデータだけ直さない**。**J-Quants の株価を書く経路は `collect_stock_price_history_jquants` の1本だけ**（別の経路は選別を素通りし、混ざっても気づく検知は無い・#775）。理由と症状は [GOTCHAS.md](docs/GOTCHAS.md)「株価のスケール（1）」
- **バリュエーション基準の不一致は `financial_metrics` VIEW で補正し、`financial_records` の生値は書き換えない**（ADR-0055）。**F は焼き付けない**。向き（`COLUMN_DIRECTION`）・検出器・登録表は台帳 `corporate_actions.py` が唯一の源で写さない／**検出0件なら既存の表に触らず失敗する**（登録表の行は数えない）／**`stock_price` は補正しない**／**最新行でも F≠1 がありうる**（決定4-14）／**測定器は回帰テストにならない**／**`PREPROCESS_VERSION` は上げない**。倍率: **第2経路は `bs_bps` 比ではなく翌年の `issued_shares` 比から取り、第3信号が無い年は採らない**／**公式 `AdjFactor`（`jquants_adj_factor_events`）は翌年の行が無い年の倍率と、数字が合う分割の裏付けに使う（決定4-16）——rebuild から J-Quants を叩かない・表に無ければ採らない・CLI の突合には公式を渡さない**／**第1経路を公式の不在で外す・公式の倍率へ替えるのは `jquants_adj_factor_coverage` がイベント窓を覆うときだけ**。**`DEFAULT_EQUITY_TOL` は `verify-sample --census` と窓外の Yahoo split 照合をやり直さずに動かさない**。理由と症状は [GOTCHAS.md](docs/GOTCHAS.md)「per / pbr の分割補正」
- **TTM 行は `financial_metrics` へ混ぜない。読むのは `plugins.macro_snapshots.use_fin_rows("with_ttm")` の内側だけで、そこでは本番の表へ書かない**（ADR-0051・既定は通期のみ・昇格ゲートは不合格）。切替の内側は `tuning_dry_run` を強制し `recommend_factor_premia.persist` を拒否する（`PREPROCESS_VERSION` では検出できない）。**`shared_snapshot_cache()` の内側で基準を変えない**（前の基準の結果が返りうる）。**材料（前期通期・前期H1・今期H1）の間に分割がある社・年度は合成しない**。**弾いた理由と引き継いだ列は毎晩数えて出す**。詳細は [GOTCHAS.md](docs/GOTCHAS.md)・ADR-0051
- **「買える社」の判定は `tradable_filters` だけ**（#1471・#1472）。**`include_pro_market` は表示の経路だけが渡す／12か月でない決算は OLS の学習だけから外す（#1473）**
- **分析モデルの次元整合性（必須）**: 説明変数と被説明変数は同一次元（per-share財務金額[円/株]→株価[円/株]の Ohlson 型）。OLS学習前に各特徴量を `winsorize`（p1-p99、`plugins/utils.py`）。詳細・根拠は [MODELS.md](docs/MODELS.md)。
- **科学計算ライブラリ**（numpy/scipy/statsmodels/scikit-learn）は利用可。採用基準は [VISION.md](docs/VISION.md)。

---

## パッケージ管理（pip install 前に必須）

1. **セキュリティ評価**: WebSearch で「パッケージ名 + CVE / security vulnerability」を検索
2. **評価提示**: バージョン・既知CVE・DL数・総合判定（✅低 / ⚠️注意 / ❌高リスク）
3. **ユーザーの明示承認を得てから実行**

`requirements.txt` は完全 pin（`==`）。アップグレードは単独 PR + `pytest` + 主要画面確認をセットで。

**導入後の脆弱性は `dependency-audit.yml` が週次で照合し、検出は notify-failure が起票する**（#723）。修正版へ上げる／外すなら `ignores` 配列に理由と Issue 番号を同じ行へ（黙って外さない）。

**ローカル探索専用の依存は `requirements-optional.txt` へ**（本番 `requirements.txt` に入れない＝Render 無料プランのビルド footprint を増やさない）。導入は `pip install -r requirements-optional.txt`。未導入でもアプリは無影響で動くこと（lazy import ＋ 機能側で自動スキップ）が条件。正式採用（本番コードパスで必須化）に昇格した時点で `requirements.txt` へ移す。

---

## ドキュメント更新ルール（コード変更と同じ作業内で必須）

- **どこに書くかの判定**: 「これを読まないと Claude は**別の行動をとるか**？」——とるなら CLAUDE.md（**行動を変える命令**だけ・1項目 120字目安）、とらないなら [ARCHITECTURE.md](docs/ARCHITECTURE.md)（仕組み・経緯・実測値）か [GOTCHAS.md](docs/GOTCHAS.md)（再現条件と回避手順）へ。**教訓は捨てず、命令形の1行だけ残して「なぜ」を移す**。CLAUDE.md は冒頭で宣言したとおり**索引＋必須ルール**に限る（#576）。
- **ARCHITECTURE.md**: DBテーブル / 処理フロー / APIエンドポイント / 画面 / プラグインを追加・変更したら対応セクションを更新。
- **MODELS.md** と `templates/models.html`: 分析モデル追加・変更時に更新。参考文献は原著論文の DOI / 公式 URL（Wikipedia不可）。**章と節の対応・`#mN` リンクの解決は CI が照合する**（`アンカー番号 = MODELS.md の章番号`・#712）が、**本文の主張が古いことは拾えない**ので、仕様を変えたら両方の本文を読み直すこと。**系列の本数・既定値をドキュメントへ書き写さず正本（コード）へのリンクに留める**（書き写すと黙って陳腐化する）。
- **MODELS.md §9・§11・§12（M-1・M-2・M-3）の章立てを変えたら初心者向け副読本 `docs/M{1,2,3}_*_GUIDE.md` も見直す**（Issue #472・#1129）: 副読本は**設計思想・章立てのみ追随**し、マクロ系列の全リスト・既定値・実測値は正本へのリンクに留める（書き写すと黙って陳腐化する）。見直し後、副読本冒頭の `models-sync` マーカーを更新すること。`tests/test_docs_sync.py` が CI で照合し、**乖離は失敗として現れないので通知では拾えない**（ADR-0031 と同型）。
- **「増やしたら登録表へ1行足す」ルール（共通形）**: いずれも**忘れても失敗として現れない**ので、CI が実体と表を照合する。理由を書いた `exempt:` は可・空理由は不可。

  | 増やしたもの | 登録先 | 照合するテスト |
  |---|---|---|
  | `heavy=True` のプラグイン | `nightly_scores.HEAVY_AUTOMATION`（回す経路 or `exempt:`） | `test_nightly_scores.py::TestHeavyAutomationRegistry` |
  | heavy な分析（プラグイン **および `SPECIAL_ANALYSES` の特例エントリ**・#593） | `plugins/progress.py::PROGRESS_COVERAGE`（`common` / `own` / `exempt:`） | `test_plugin_progress.py::TestProgressCoverageRegistry` |
  | 夜間で回す producer（`NIGHTLY_MODELS`） | `nightly_scores.DIAG_EXTRACTORS`（診断値の allowlist・丸ごと保存しない・ADR-0061） | `test_nightly_scores.py::TestDiagnosticsRegistry` |
  | ローカル駆動バッチ（`BatchSpec`） | `batch_freshness.py::WATCHED`（閾値は書かず `cadence` と `WINDOW_MIN` を渡す）＋ `batch_gate.PRIORITY` | `test_check_batch_freshness.py::TestEveryLocalBatchIsWatched`・`test_batch_gate.py` |
  | 月次が更新する producer（heavy プラグイン・`macro_beta` / `factor_premia`） | `batch_freshness.py::PRODUCER_COVERAGE`（`watched` / `exempt:`）＋ `PRODUCERS` | `test_check_batch_freshness.py::TestEveryHeavyProducerIsCovered` |
  | 日中枠の暦（`run_daytime.SCHEDULE`） | `batch_freshness.PRODUCERS`（読み手は `Scheduled.produced` を共有） | `test_check_batch_freshness.py::TestScheduledCollectionIsWatched` |
  | 月次系のバッチ（`run_monthly*.py`） | `run_daytime.MONTHLY_BATCHES`（＋ `TRIGGER_DAY` / `TRIGGER_TIME`） | `test_run_daytime.py::TestMonthlyOverlap` |
  | 収集ルーター外の GET 以外のルート（書くなら `routers/collect.py` へ置く） | `api.WRITE_ROUTE_EXEMPTIONS`（`exempt:` 理由＝断面へ書かない根拠・#733） | `test_api_collect.py::TestWriteRouteRegistry` |
  | ORM の表（`database.Base`） | `routers/market._DB_VIEWER_GROUPS`（DB ビューアに出す）か `_DB_VIEWER_EXCLUDED`（`exempt:` 理由） | `test_api_db_viewer.py::TestViewerRegistry` |
  | `edinet_code` を持つ表・制約の無い表どうしの参照 | `schema_relations.LOGICAL_RELATIONS`（図の線）＋ `python -m schema_relations` を ARCHITECTURE §3 へ貼る | `test_schema_relations.py` |
  | スキル／エージェント | `docs/SKILLS_AND_AGENTS.md` へ1行（#575） | `test_docs_sync.py`（**`~/.claude/` は CI の checkout に無くローカル pytest でのみ照合**・クラウドのセッションも skip） |
  | 分析プラグイン・「この画面の見方」を持つ画面 | `templates/guide.html` の節（退役は「退役したモデル」の下）／`test_guide_links.HELP_LINKS` | `test_guide_links.py` |
  | `docs/MODELS.md` のモデル章 | `templates/models.html` の `#mN` 節（載せないなら `test_docs_sync.CHAPTERS_WITHOUT_A_SECTION` へ `exempt:` 理由） | `test_docs_sync.py::TestModelsPageTracksModelsDoc` |
  | M-系モデルの退役・降格・復帰（`hidden` / `PRODUCTION_MODELS`） | `docs/MODEL_REENTRY.md`（理由と再挑戦の条件・戻し方は ADR-0083） | `test_docs_sync.py::TestModelReentryLedger` |

  進捗は必ず**ステップ名**を持たせる（経過時間だけでは固まっていても健全に見える）。経緯は各 ADR と [ARCHITECTURE.md](docs/ARCHITECTURE.md)。
- **断面の前処理を変えたら `plugins/utils.py::PREPROCESS_VERSION` を上げる**（ADR-0039）: 永続化済みの重み（`mean_b`）の意味が変わるため。上げれば `get_dynamic_preset` が旧世代の行を採らずバランス型へ倒す。**上げ忘れは CI で拾えない**（#509 で実害あり）。
- **プリセット/重みの rank-IC は `scripts/preset_ic_gate.py` で測る（書き直さない）**（ADR-0041）: 標準化経路の選び方で、測るものが本番と別物になる。**過去の実測と比べるときは `--until <ym>` で期を揃える**。**p=0.001 はブートストラップの下限であって強さではない**。**重みの推定は `scripts/preset_weight_walkforward.py`**（ADR-0059）で、昇格の根拠は OOF の対比較（最終重みを本 CLI で測るのは in-sample なので根拠にしない）。
- **新しい事前登録で期別の差を検定するときは `model_stats.paired_ewc_significance`**（ADR-0084）: 3 か月おきの期は 52 週の答えが重なり、`paired_ic_significance` は差が無くても約 3 割を有意と出す。共通 15 期未満は「判定できない」。過去の採否は覆さない。
- **探索軸は `momentum_gate` で共通域を測ってから足す**（ADR-0050）: `hyperparameter_search` は各候補をその候補自身の母集団で評価するので、母集団を動かす軸では必ず「縮む側」が選ばれる。軸ごとのモード（一覧と意味は `scripts/momentum_gate.py` の docstring）は**同時指定しない**。**検証スクリプトの財務は `use_fin_rows` に従う**。**母集団を動かすかは構造から推論せず測る**。**`--smoke` の共通域は読まない**（間引きで壊れる）。
- **分析プラグイン追加・変更時のメタ検証網羅性**: 独自のランキング/スコアを出すプラグインは、`/api/backtest` の `SCORING_SOURCES`（backtest.py）へ追加するか、`plugins/macro_snapshots.py::oof_backtest` による OOF 評価を実装するかをその場で判断する。対象外にする場合は理由をコード内コメントまたは ADR に明記する（「後で対応」と ADR の prose に書くだけで終わらせない＝ Issue #272 のように M-1 だけ OOF 未対応のまま放置された実例あり）。比較ファミリー（M-1/M-2/M-3 等）内で1モデルだけ評価手段が欠けていないか確認する。
- **HTML 構成**: CSS はインライン1ファイル維持（分割禁止）。JS は CSP 対応で `static/js/<page>.js` に外部化（インラインイベントハンドラは `data-*`＋イベント委譲）。
- ファイル名・URL は機能名で命名（フェーズ番号禁止）。定数はファイル冒頭に集約。
- **軽量化の継続**: 機能追加・リファクタ後は `/tidy` を叩いてデッドファイル・壊れリンク・doc⇔code 乖離を点検すること。

---

## テスト方針

実装後は必ず Claude 自身が Python でテストを実行し、動作確認してから報告する（バッチ実行中は CI に委ねる）。`tests/` は `pytest.ini` で `testpaths=tests` 固定。プラグイン追加時は `tests/test_<plugin>.py` を作成。
