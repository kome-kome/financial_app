# SCRIPTS_REFERENCE.md — スクリプト実装リファレンス

> **位置づけ**: [ARCHITECTURE.md](ARCHITECTURE.md) §10「ファイル役割一覧」から `scripts/` 配下とリポジトリ直下の起動用 `*.ps1` の詳細説明を分離した実装リファレンス（#843。1セルが 1,000〜3,000 字まで育ち、ファイル一覧としての索引性を失っていた。`plugins/` を [PLUGIN_REFERENCE.md](PLUGIN_REFERENCE.md) へ分けたのと同じ形）。
>
> | 知りたいこと | 参照先 |
> |---|---|
> | ファイル一覧としての索引・処理フロー・ER図 | [ARCHITECTURE.md](ARCHITECTURE.md) §10 |
> | 各スクリプトの役割・内部仕様・実測値 | **本書** |
> | バッチの起動日・時刻・窓・所要（暦） | [DEPLOYMENT.md](DEPLOYMENT.md) |
> | 叩くコマンド | [batch-ops スキル](../.claude/skills/batch-ops/SKILL.md) |
> | 再現条件と回避手順 | [GOTCHAS.md](GOTCHAS.md) |
> | 設計判断の経緯（ADR） | [adr/README.md](adr/README.md) |

**スクリプトを足したら、ここへ節を1つ、ARCHITECTURE.md §10 へ1行（リンク付き）を足す。** 本文は移設時（2026-10-08）の §10 のセルをそのまま移したもので、GOTCHAS・ADR と重なる経緯が残っている（整理は #856）。

---

## 索引

| ファイル | 種別 |
|---|---|
| [`scripts/setup_local_db.py`](#scriptssetup_local_dbpy) | ユーティリティ |
| [`scripts/mirror_common.py`](#scriptsmirror_commonpy) | ユーティリティ |
| [`scripts/mirror_pull.py`](#scriptsmirror_pullpy) | ユーティリティ |
| [`scripts/mirror_sync.py`](#scriptsmirror_syncpy) | ユーティリティ |
| [`scripts/mirror_verify.py`](#scriptsmirror_verifypy) | ユーティリティ |
| [`scripts/mirror_rehearse.py`](#scriptsmirror_rehearsepy) | ユーティリティ |
| [`scripts/egress_report.py`](#scriptsegress_reportpy) | ユーティリティ |
| [`scripts/_cache.py`](#scripts_cachepy) | ユーティリティ |
| [`scripts/import_index_list.py`](#scriptsimport_index_listpy) | ユーティリティ |
| [`scripts/holdings_report.py`](#scriptsholdings_reportpy) | ユーティリティ |
| [`scripts/prereg.py`](#scriptspreregpy) | ユーティリティ |
| [`scripts/measure_embargo_impact.py`](#scriptsmeasure_embargo_impactpy) | 検証（実験） |
| [`scripts/measure_strict_binding.py`](#scriptsmeasure_strict_bindingpy) | 検証（実験） |
| [`scripts/measure_sector_coverage.py`](#scriptsmeasure_sector_coveragepy) | 検証（実験） |
| [`scripts/measure_ridge_alpha_stability.py`](#scriptsmeasure_ridge_alpha_stabilitypy) | 検証（実験） |
| [`scripts/measure_split_valuation_bias.py`](#scriptsmeasure_split_valuation_biaspy) | 検証（実験） |
| [`scripts/measure_split_bias_oof.py`](#scriptsmeasure_split_bias_oofpy) | 検証（実験） |
| [`scripts/measure_split_leak.py`](#scriptsmeasure_split_leakpy) | 検証（実験） |
| [`scripts/measure_industry_fill_impact.py`](#scriptsmeasure_industry_fill_impactpy) | 検証（実験） |
| [`scripts/measure_de_exclusion.py`](#scriptsmeasure_de_exclusionpy) | 検証（実験） |
| [`scripts/candidate_bakeoff.py`](#scriptscandidate_bakeoffpy) | 検証（実験） |
| [`scripts/ensemble_base_bakeoff.py`](#scriptsensemble_base_bakeoffpy) | 検証（実験） |
| [`scripts/macro_feature_bakeoff.py`](#scriptsmacro_feature_bakeoffpy) | 検証（実験） |
| [`scripts/momentum_gate.py`](#scriptsmomentum_gatepy) | 検証（実験） |
| [`scripts/model_comparison_run.py`](#scriptsmodel_comparison_runpy) | 検証 |
| [`scripts/macro_dlm_feature_bakeoff.py`](#scriptsmacro_dlm_feature_bakeoffpy) | 検証（実験） |
| [`scripts/preset_ic_gate.py`](#scriptspreset_ic_gatepy) | 検証（実験） |
| [`scripts/preset_weight_walkforward.py`](#scriptspreset_weight_walkforwardpy) | 検証（実験） |
| [`scripts/sell_mu_source_bakeoff.py`](#scriptssell_mu_source_bakeoffpy) | 検証（実験） |
| [`scripts/oof_portfolio_replay.py`](#scriptsoof_portfolio_replaypy) | 検証（計測） |
| [`scripts/measure_label_audit.py`](#scriptsmeasure_label_auditpy) | 検証（計測） |
| [`scripts/measure_delisting_redesign.py`](#scriptsmeasure_delisting_redesignpy) | 検証（計測） |
| [`scripts/measure_selection_optimism.py`](#scriptsmeasure_selection_optimismpy) | 検証（計測） |
| [`scripts/measure_buy_lead_m2.py`](#scriptsmeasure_buy_lead_m2py) | 検証（計測） |
| [`scripts/simple_baseline_gate.py`](#scriptssimple_baseline_gatepy) | 検証（計測） |
| [`scripts/sell_rule_gate.py`](#scriptssell_rule_gatepy) | 検証（計測） |
| [`scripts/measure_live_oos.py`](#scriptsmeasure_live_oospy) | 検証（計測） |
| [`scripts/incumbent_check.py`](#scriptsincumbent_checkpy) | 検証（計測） |
| [`scripts/model_scoreboard.py`](#scriptsmodel_scoreboardpy) | 検証（計測） |
| [`scripts/measure_transformer.py`](#scriptsmeasure_transformerpy) | 検証（計測） |
| [`scripts/measure_stale_macro_impact.py`](#scriptsmeasure_stale_macro_impactpy) | 検証（計測） |
| [`scripts/refresh_producer.py`](#scriptsrefresh_producerpy) | ユーティリティ |
| [`scripts/experiment_pooled_rhat.py`](#scriptsexperiment_pooled_rhatpy) | 検証（実験） |
| [`scripts/bench_macro_beta.py`](#scriptsbench_macro_betapy) | 検証（計測） |
| [`scripts/bench_macro_beta_report.py`](#scriptsbench_macro_beta_reportpy) | 検証（計測） |
| [`scripts/grid_macro_beta.py`](#scriptsgrid_macro_betapy) | 検証（計測） |
| [`scripts/macro_beta_gate_history.py`](#scriptsmacro_beta_gate_historypy) | 検証（計測） |
| [`scripts/index_exposure.py`](#scriptsindex_exposurepy) | 検証（計測） |
| [`scripts/measure_index_event.py`](#scriptsmeasure_index_eventpy) | 検証（計測） |
| [`scripts/measure_top_k_veto.py`](#scriptsmeasure_top_k_vetopy) | 検証（計測） |
| [`scripts/nightly_diag_report.py`](#scriptsnightly_diag_reportpy) | 検証（計測） |
| [`run_local.ps1`](#run_localps1) | ユーティリティ |
| [`scripts/run_nightly.py`](#scriptsrun_nightlypy) | ユーティリティ |
| [`run_nightly.ps1`](#run_nightlyps1) | ユーティリティ |
| [`scripts/install_nightly_task.ps1`](#scriptsinstall_nightly_taskps1) | ユーティリティ |
| [`scripts/check_batch_freshness.py`](#scriptscheck_batch_freshnesspy) | ユーティリティ |
| [`scripts/resolve_price_suffix.py`](#scriptsresolve_price_suffixpy) | ユーティリティ |
| [`scripts/fix_naive_jst_timestamps.py`](#scriptsfix_naive_jst_timestampspy) | ユーティリティ |
| [`scripts/backfill_adj_factor_events.py`](#scriptsbackfill_adj_factor_eventspy) | ユーティリティ |
| [`scripts/repair_splits_from_jquants.py`](#scriptsrepair_splits_from_jquantspy) | ユーティリティ |
| [`scripts/repair_consolidation_prices.py`](#scriptsrepair_consolidation_pricespy) | ユーティリティ |
| [`scripts/repair_registered_splits.py`](#scriptsrepair_registered_splitspy) | ユーティリティ |
| [`scripts/refetch_financials.py`](#scriptsrefetch_financialspy) | ユーティリティ |
| [`scripts/check_nightly_collect.py`](#scriptscheck_nightly_collectpy) | ユーティリティ |
| [`scripts/_textwidth.py`](#scripts_textwidthpy) | ユーティリティ |
| [`scripts/_ic_report.py`](#scripts_ic_reportpy) | ユーティリティ |
| [`run_watchdog.ps1`](#run_watchdogps1) | ユーティリティ |
| [`scripts/install_watchdog_task.ps1`](#scriptsinstall_watchdog_taskps1) | ユーティリティ |
| [`scripts/batch_common.py`](#scriptsbatch_commonpy) | ユーティリティ |
| [`scripts/check_heavy_imports.py`](#scriptscheck_heavy_importspy) | ユーティリティ |
| [`scripts/run_monthly.py`](#scriptsrun_monthlypy) | ユーティリティ |
| [`scripts/run_monthly_beta.py`](#scriptsrun_monthly_betapy) | バッチ |
| [`run_monthly.ps1`](#run_monthlyps1) | ユーティリティ |
| [`scripts/install_monthly_task.ps1`](#scriptsinstall_monthly_taskps1) | ユーティリティ |
| [`run_monthly_beta.ps1`](#run_monthly_betaps1) | ユーティリティ |
| [`scripts/install_monthly_beta_task.ps1`](#scriptsinstall_monthly_beta_taskps1) | ユーティリティ |
| [`scripts/run_backup.py`](#scriptsrun_backuppy) | バッチ |
| [`run_backup.ps1` / `scripts/install_backup_task.ps1`](#run_backupps1--scriptsinstall_backup_taskps1) | ユーティリティ |
| [`scripts/render_sync.py`](#scriptsrender_syncpy) | ユーティリティ |
| [`scripts/run_render_sync.py`](#scriptsrun_render_syncpy) | バッチ |
| [`run_render_sync.ps1` / `scripts/install_render_sync_task.ps1`](#run_render_syncps1--scriptsinstall_render_sync_taskps1) | ユーティリティ |
| [`scripts/run_daytime.py`](#scriptsrun_daytimepy) | バッチ |
| [`scripts/daytime_jobs.py`](#scriptsdaytime_jobspy) | バッチ |
| [`run_daytime.ps1` / `scripts/install_daytime_task.ps1`](#run_daytimeps1--scriptsinstall_daytime_taskps1) | ユーティリティ |
| [`scripts/backup_push.py`](#scriptsbackup_pushpy) | ユーティリティ |
| [`scripts/backup_restore.py`](#scriptsbackup_restorepy) | ユーティリティ |
| [`scripts/check_macro_health.py`](#scriptscheck_macro_healthpy) | ユーティリティ |
| [`scripts/check_egress_health.py`](#scriptscheck_egress_healthpy) | GitHub Actions / ユーティリティ |

---

## `scripts/setup_local_db.py`

ローカル PostgreSQL を本アプリのスキーマで初期化する（Issue #481 B-0・**Supabase へは接続しない**）。`database._is_local` で接続先を検証してから `init_db()` を呼び、全テーブル＋VIEW 3本の生成・`security_invoker` の適用可否・温存した旧日次 OHLCV の行数を検証レポートで出す。既定はドライラン（`--apply` で実行）。旧スキーマの掃除は「素の `stock_price_history` が在る かつ `stock_price_weekly` が無い」をマーカーに**1回だけ**走るので、ミラー投入後に誤実行しても中身を消さない

種別: ユーティリティ ／ 依存先: database.py

## `scripts/mirror_common.py`

ミラー3本の共有基盤（**source/dest を引数で受けるので、両方ローカルなら Supabase 不要で予行できる**・Issue #481 B-2〜B-4・[ADR-0035](adr/0035-mirror-endpoints-are-parameterized.md)）。ミラー範囲（`Base.metadata.sorted_tables` の全表から `MIRROR_EXCLUDED`＝`xbrl_raw_documents` と `ttm_financial_records`（派生・毎晩全置換なので引く必要が無く、TTM を作らない側から全置換で引くとローカルの TTM が全消えする）を除く。`stock_price_daily` は #503 で範囲へ入れた。表の数は表を足すたびに変わるので書かない）を**FK 依存順で導出**、テーブル別の同期方針 `SYNC_PLAN`、`pg_dump`/`pg_restore` の argv 組み立て（純関数・`--strict-names` / `--compress=0` / 表ごと restore）、エンドポイント解決（`database.resolve_database_url()` へ委譲）、**dest ローカル限定ガード**、サーバ側の件数/バイト数/順序非依存チェックサム、`decode_pg_output`（utf-8 → cp932 フォールバック）

種別: ユーティリティ ／ 依存先: database.py, db_egress.py

## `scripts/mirror_pull.py`

正本 → ミラーの一括取り込み（B-2）。列差分プリフライト → `octet_length` 見積り → `egress_budget()` 内で `pg_dump --compress=0` → TRUNCATE（明示列挙・CASCADE 不使用）→ **FK 依存順に1表ずつ `pg_restore`** → シーケンス再同期 → `ANALYZE` → 突合。既定ドライラン、`--apply` ＋ 見積り超過時は `--allow-full-pull` が要る

種別: ユーティリティ ／ 依存先: scripts/mirror_common.py, scripts/mirror_verify.py

## `scripts/mirror_sync.py`

正本 → ミラーの増分同期（B-3）。dest の高水位から `SYNC_PLAN` のオーバーラップぶん遡って取り直し、PK で upsert（`FULL` 指定表は全置換）。週次は `DAILY_WINDOW_DAYS` 由来の27週窓

種別: ユーティリティ ／ 依存先: scripts/mirror_common.py, scripts/mirror_verify.py

## `scripts/mirror_verify.py`

ミラーと正本の突合（B-4）。`--level schema`（`information_schema.columns` の列差分＝pull の事前確認）/ `counts`（既定・`count(*)` と最新キー）/ `checksum`（値レベル）。終了コード 0=一致 / 1=乖離 / 2=接続不可。エンドポイント引数の定義元でもある

種別: ユーティリティ ／ 依存先: scripts/mirror_common.py

## `scripts/mirror_rehearse.py`

ミラー3本のローカル予行演習（**Supabase へ接続しない**）。専用の2 DB を作り合成シードを入れて pull → 突合一致 → 遡及訂正を注入 → 乖離検出 → sync → 再び一致 を回し、`--drop` で DB ごと捨てる（実 `financial_db` に触れない）。CREATEDB 権限が無ければコマンドを表示して停止

種別: ユーティリティ ／ 依存先: scripts/mirror_*.py, scripts/setup_local_db.py

## `scripts/egress_report.py`

`db_egress` の台帳ロールアップ（Issue #478）。JSONL 台帳（既定 `.egress/ledger.jsonl`）と `gh run view --log` を保存したテキストの `[egress] summary` 行を読み、**ジョブ別・テーブル別**に月次で積み上げる。DB へ繋がないので集計自体は Egress を使わない

種別: ユーティリティ ／ 依存先: —

## `scripts/_cache.py`

`scripts/` 検証系の共通 pickle キャッシュ（Issue #355）。本番 Supabase へのフルロード反復が Egress を枯渇させた実例への恒久対策で、同一キーを各スクリプトが共有し `--refresh-cache` で明示無効化する

種別: ユーティリティ ／ 依存先: —

## `scripts/import_index_list.py`

指数イベント台帳（`index_events.py`・用語は CONTEXT.md「指数イベント台帳」・#1003・ADR-0068）の一覧を取り込む。`python -I scripts/import_index_list.py --all`（またはキーを並べる。`--root` で一覧の置き場・`--pdftotext` で実行ファイルを指定）で、`.index_lists/raw/` の JPX の一覧 PDF を `pdftotext -enc UTF-8 -table` で取り出し、`sec_code,kind` の正規化 CSV（`.index_lists/<公表>.csv`）を書く。新しい公表は、資料を置いて登録表（`index_events.REVIEWS`）へ 1 項目足し、出た sha256 を書き込んでから取り込み直す。守ること: **元資料の sha256 を先に照合する**（どの資料かを固定する）／**節ごとの通し番号の連続・件数・新規追加の市場区分を登録表と照合する**（取り出しの崩れを止める）／**正規化 CSV の sha256 が登録表と違えば書かない**（既存の CSV を壊さない）／**資料のフォルダの中から実行しない**（cwd が `--root` の中なら終了コード 2）／**一覧も CSV もコミットしない**（無断転載不可・`.gitignore`）。`python -I` でも `index_events` を読めるよう、先頭で自分のリポジトリを `sys.path` に足す。poppler 版の `pdftotext` は `-table` を持たないので失敗として止まる。実測（2026-10-21）: 3 本で 2,387 / 493 / 482 行が公表値と完全一致、所要は数秒。**TOPIX 以外の指数の一覧**（交絡の記述用・`index_events.CONFOUNDER_LISTS`・#1065）も同じ CLI で取り込む（`--all` は両方の登録表）。左右 2 列の表（グロース 250 の定期選定の追加・除外）は sections を `{"left": 種別, "right": 種別}` にすると、見出し行の 2 つ目の `コード` の位置で列を分けて読む（通し番号が無いので件数と重複だけを照合・`*` の直後がコードでない注記行で読み終える）。実測（2026-10-29）: 31 / 52 が公表値と一致。**通し番号の無い 1 枚の表**（定期入替によらない追加の公表・#1280）は sections を `{"table": 種別}` にすると、見出し行（`コード 銘柄名 …`）の次から注記（`(注）`）の手前までを読む。欠けに気づける通し番号が無いので、**その間に読めない行があれば止める**。実測（2026-12-24）: 3 件が公表値と一致

種別: ユーティリティ ／ 依存先: index_events.py、pdftotext（Git for Windows 同梱・Xpdf 4.00）

## `scripts/holdings_report.py`

**証券会社の「保有証券一覧」CSV（cp932）を口座の種類ごとに分析し、1 枚の HTML レポートを書く**。CSV と優待一覧の読み取りは [`sbi_holdings.py`](MODULE_REFERENCE.md#sbi_holdingspy) が持ち、売り候補ランキングの入力欄と共有する。**引数と照合の一覧は、スクリプト冒頭の説明が正本**。

`python -I scripts/holdings_report.py --csv .portfolio/raw/<書き出し>.csv` で、`.portfolio/reports/` に書く。見方は 4 つ:

1. **特定口座**: 含み益にかかる税の見込み・含み損・配当の税・優待に要る株数。`--realized` で今年の譲渡損益の明細を渡すと、損益通算の見込みも出す（計算は `realized_netting`）
2. **新NISA**: 優待のある銘柄と未確認の銘柄の印・含み損・非課税で浮く税・生涯枠の使用。今年売った分の枠は翌年まで戻らないので、今年使える額は証券会社の画面を見るよう書く（#1313）
3. **旧NISA**: 買付年の表（`.portfolio/old_nisa_years.csv`）から、非課税の期間が終わる日と残りの日数を出す。買付年はどの書き出しにも入らないので、表は手で書く
4. **口座横断**: 同じ銘柄の合算・資産の種類と業種の比率・上位の集中度

守ること:

- **売買の助言を出さない**。出すのは数字と、利用者の方針に合っているかの印だけ
- **照合に合わなければ終了コード 2**（`EXIT_NG`）。知らない区分・取引・列を黙って捨てない。去年の書き出しや一部だけの書き出しを、今年の数字にしない（`TestParse`・`TestRealized`）
- **DB へ書かない**。読めなければ終了コード 1（`EXIT_DB`）で止め、黙って「未取得」にしない。DB を読まずに進むのは `--no-db` を付けたときだけ
- **資料のフォルダの中から実行しない**。`.portfolio/` か、CSV・明細のあるフォルダの中なら終了コード 2
- **CSV・明細・優待一覧・買付年の表・レポートをコミットしない**（実際の保有・`.gitignore`）。テストの値はすべて作り物
- **標準出力は ASCII の要約だけ**。銘柄名は HTML にだけ書く
- **売買の記録（`trade_ledger`）と突き合わせない**。記録には口座の区分が無い

税率・枠・出典の URL はファイル冒頭の定数、手で書く CSV の列は `sbi_holdings.YUTAI_COLUMNS`（優待一覧）と `OLD_NISA_YEARS_COLUMNS`（買付年の表）が正本。テストは `tests/test_holdings_report.py`。税の計算の細かい説明は [SCRIPTS_REFERENCE_HISTORY.md](archive/SCRIPTS_REFERENCE_HISTORY.md#scriptsholdings_reportpy) へ移した。

種別: ユーティリティ ／ 依存先: portfolio_ledger.py（`normalize_sec_code`）、database.py（遅延 import・読むだけ）

## `scripts/prereg.py`

事前登録文書（`docs/prereg/*.md`・用語は CONTEXT.md「事前登録」）の凍結と照合（#1007・親 #1001）。`python -m scripts.prereg <文書>` で本文（マーカー行より上）の sha256 を出し、`--check <sha256>` で照合する（不一致・追記節の凍結値との食い違いは終了コード 2）。計測道具は `add_arguments(parser)` で `--prereg` / `--prereg-sha` を必須にし、`stamp_from_args(args)` が返す印（本文の sha256・HEAD SHA・事前登録の Issue の URL）を出力 JSON へそのまま入れる。守ること: **sha256 は改行を LF にそろえ BOM を外してから取る**（`core.autocrlf=true` で `.gitattributes` が無いので、そろえないと手元の CRLF と CI の LF で指紋が食い違う）／**マーカー行は 1 行だけ**（0・2 行以上は失敗）／**HEAD SHA は `nightly_scores._code_version` を使い書き写さない**／**本文を変えたら追記節の凍結値も同じ PR で更新する**（`tests/test_prereg.py` の凍結ガードが落ちる。開封＝stage B の後は変えない）。前向き監視の境界表は `model_stats.ld_obf_boundaries` の出力で、文書の表との一致も同じテストが照合する

種別: ユーティリティ ／ 依存先: nightly_scores.py（`_code_version`）

## `scripts/measure_embargo_impact.py`

purge/embargo 導入の IC への影響実測（Issue #363/#375・ADR-0014。旧 IC 0.33 が 52週先ラベルの前方リーク由来と判明した根拠スクリプト）。M-1・M-2・M-4 の `execute()` を本番の読み込みと既定の設定のまま回し、差し替えるのは空ける月数（0／12）だけ。守ること: **`shared_snapshot_cache` は空ける月数ごとに開き直す**（M-1 が使い回す CV の結果の鍵に月数が入っておらず、またいで使うと差 0 に見えることがある）／**1 条件でも失敗したら exit 1**。本番書込なし・手動実行

種別: 検証（実験） ／ 依存先: plugins/macro_snapshots.py, plugins/macro_risk_return.py, plugins/macro_gbdt.py, plugins/macro_ensemble.py, database.py

## `scripts/measure_strict_binding.py`

M-1 strict（`macro_nan_ok=False`）が学習窓を律速しているかの実測診断（ADR-0016 追試・Issue #411）。①既定マクロ各特徴が最初に非 None になる月 ②strict / nan_ok / マクロ無しの3条件でスナップショット母集団（月数・サンプル数）が変わるか ③変わらない場合に窓を決めているのは週次株価か財務か、を出し `VERDICT` 1行にまとめる。`strict IS binding` なら latest-start 特徴を律速候補として列挙し ADR-0016 の手順（既定から外す＋非truncate代替）へ誘導する。`--features` で任意のマクロ集合も診断可。データは `scripts/_cache.py` 経由（Egress ゼロ）・本番書込なし・手動実行M-2 の構成の条件（`M-2 actual contract`）だけは本番と同じ財務の前処理（`macro_snapshots.production_fin_inputs`）を通して数え、M-1 の構成は元の値のまま（#1460）。

種別: 検証（実験） ／ 依存先: plugins/macro_snapshots.py, scripts/candidate_bakeoff.py, scripts/_cache.py

## `scripts/measure_sector_coverage.py`

`sector_ols` のカバレッジと説明力を設定別に実測する（Issue #434 の昇格ゲート）。`_classify_by_sector` の AND フィルタが「無配で `dps` が NULL」「銀行業に売上総利益が無い」といった**構造的欠損**で企業・業種を丸ごと落としていた（実測 76.0%）ため、案1 `zero_fill_no_dividend`／案2 `sector_missing_rate` の ON/OFF を総当たりし、**対象社数と業種別 R² を並べて出す**（カバレッジが上がっても説明力が落ちるなら採らない、を実測で決めるための道具）。実測値の正本は [MODELS.md](MODELS.md)

種別: 検証（実験） ／ 依存先: plugins/sector_ols.py, plugins/__init__.py (execute_plugin), database.py

## `scripts/measure_ridge_alpha_stability.py`

`sector_ols` の ridge α の候補を、旧7点（1桁刻み）と現行の `RIDGE_ALPHAS`（1桁10点の61点）で**同じ入力（夜間の `NIGHTLY_PARAMS`）に当てて比べる**（#761・[ADR-0064](adr/0064-ridge-alpha-candidates-are-a-fine-log-grid.md)）。谷の平坦さ・LOO 誤差の変化・切替の一度きりの gap の移動・各業種から社を抜いたときの α の跳びと gap の動きを出す。DB に触れない `_prepare_fit`→`_fit_sector` だけを通り書き込まない。旧格子は `plugins.utils.RIDGE_ALPHAS` の一時差し替えで当てる。候補を変えるときはこれで測り直す（ADR-0064 の実測値の正本）

種別: 検証（実験） ／ 依存先: plugins/sector_ols.py, plugins/utils.py, nightly_scores.py

## `scripts/measure_split_valuation_bias.py`

**検出器そのものは企業イベント台帳（`corporate_actions.py`）が唯一の源で、ここはそれを import して測る CLI**（#746）。過去断面の `per`/`pbr`/`div_yield`/`market_cap`/`nc_ratio` が「遡及調整済み株価 ÷ 当時の1株指標」で歪んでいる量を実測する（Issue #653）。分割比は **DB 内在の列だけ**で全期間を復元し、J-Quants 契約窓（2年）に縛られない。検出経路は2本あり、どちらも「候補ゲート1つ ＋ 独立な書き手による交差検証1つ」の形をする——第1経路（`source="shares"`）は `issued_shares` の年次比 × `bs_bps` の逆比、第2経路（`source="bps"`・#656・`--bps-path`）は `bs_bps` の年次比 × `pl_eps` の比。**第2経路の倍率は翌年の `issued_shares` 比から取り、既定 ON**（公式 `AdjFactor` との一致率 0.962・ADR-0055 決定4-3。bps 比を倍率にしていた頃は 0.367）。**第1経路には純資産総額のチェックがある**（`--equity-tol`・既定 1.0＝株数と同じ向きに純資産が2倍を超えて動いたら増資と読んで採らない・#657・決定4-4。`bs_bps ≈ 純資産÷株数` の社では bps の交差検証と同じものを見るので、落とせるのは両者が食い違う社だけ）。`detect` が該当社数・歪み倍率 F のバンド別行数・断面パーセンタイル順位の移動量・株価基準（adjusted/raw）と、`--sweep` で閾値と純資産比の感度を出す。`verify-sample` が公式 `AdjFactor` と陰性対照つきで突合し（公式の日次バーがイベント窓を覆っていない社は `no_official_bars` として分母から外す・#668）、`--census` なら契約窓内の全イベントを突合して偽陽性率（経路・種別ごと）と、純資産比チェックが許容値ごとに消すイベントの突合ステータス（`equity_gate_crosstab`）を出す。`verify-sources` は整合度照合（#751・決定4-10）で増えるイベントを、DB に取り込んだ公式 `AdjFactor` と Yahoo の分割履歴（`v8/finance/chart` の `events=split`）に照らして事前登録した基準1〜3を判定し、照合を切った台帳との差分（既存のイベントが動いていないこと）も出す。整合度照合で認めたイベント（期末後分割）だけは照合窓の右端を期末+90日まで広げ（`--post-period-end-days`・#755・本番の窓は変えない）、1 つの分割を同じ社の 2 つのイベントが一致に数えない。期中の分割を分けた組（決定4-13）は、期中のイベントを整合度照合の追加に数え、期末後のイベントを組の積で照らす（#898）。**読み取り専用・本番書込なし**・手動実行

種別: 検証（実験） ／ 依存先: corporate_actions.py, database.py (financial_records / financial_metrics / stock_price_weekly), scripts/repair_splits_from_jquants.py (extract_events / collect_official), collector_prices.py (_learn_jquants_coverage)

## `scripts/measure_split_bias_oof.py`

分割補正の第2経路（#656）を入れる前後で OOF rank-IC を測り比べる（ADR-0055 決定7）。係数表を `bps_path=False` / `True` で往復させ、そのたびに `model_comparison.run_comparison` を呼ぶだけで**測る手続きを持たない**（ADR-0041）。**1プロセスで前後を回すのは、補正前の断面がもう DB に残っていないから**（VIEW が係数表を LEFT JOIN して当てている）。係数表は必ず True の状態で終える。`run_daytime.py` の `JOBS` へ登録し、**#659 で第2経路の既定が ON になったのでキューへ積んだ**（2026-09-12。それまで積まなかったのは、既定 OFF の間は本番に無い設定の rank-IC を測ることになるため）。2026-09-17 の実走（8.6分）は M-6 −0.0190・M-2 −0.0215 で、同じ期どうしでは 17 期中 16 / 15 期で下がった。期別の対応差と符号検定も出し、`--summarize <json>` で保存済みの結果を測り直さずに集計し直せる

**`--axis post-period`（#1361）**: 最新の通期より後の分割（#1357）の前後を比べる（日中枠 `oof:split-post-period`）。「後」は**今の係数表のまま**測り（夜間の作り方と食い違わないよう作り直さない）、「前」は `compute_ledger(**load_ledger_inputs(db), post_period=False)` の台帳で作り直して測り、**`finally` で開始時の表へ戻して 1 行ずつ照合する**（違えば exit 3。プロセスごと死んだら 17:20 の夜間が作り直す）。本番の設定の M-2 の行（`include_production=True`）も並べ、行のキーは本番の設定の行に `*` を付けて分ける（同じ名前で既定の行を上書きしないため）。rank-IC と上位10社超過（`top_k_excess_return_by_period["10"]`）の前後と期別の対応差に加え、前と後のそれぞれで M-6 − M-2・M-6 − M-2\* の対比較の判定（`model_stats.paired_ic_significance`・両側 α 0.05・+ / 0 / -）を出し、**判定が入れ替わった組**を `flips` に書く。対照が動いていなければ exit 2（開始時に post_period の行が無い・「前」に残った・どのモデルの期別の値も前後で同じ）。結果は `scripts/.cache/measure_split_post_period_oof.json`

種別: 検証（実験） ／ 依存先: corporate_actions.rebuild_split_adjustment_factors, model_comparison.run_comparison

## `scripts/measure_split_leak.py`

ADR-0055 決定7 の直接証拠（#685）。係数表と**同じ入力・同じ関数**（`corporate_actions.build_ledger`）でイベントと F を作り、表との突合が一致しなければ exit 2。層と標本の F は登録表のスピンオフを除いて作る（`split_events_and_factors`・#740＝分割の読みの対象ではない）。学習パネルと同じ定義（形成月＝月末の週・`_find_applicable_fin`・52週先 log リターン）のサンプルを「財務行より後で最も近いイベントまでの年数」で層別し、月内平均を引いた超過リターンを社単位ブートストラップの CI 付きで出す。判定（1年>2年>3年>4年以上 かつ 1年の CI 下限>0）は測る前に #685 へ固定した。2026-09-17 の実走は**単調でなく「読みを捨てる」**（2年 +0.158 が頂点・1年 +0.028）。**この判定は #687 で退役した**——年 Y の行が効く形成日の範囲 `[期末_Y+45日, 期末_{Y+1}+45日)` は年 Y+1 のイベント窓 `(期末_Y−45日, 期末_{Y+1}+45日]` に常に含まれるので、1年層は 100% が「分割が形成月より前か後か分からない」サンプル＝原理的に通らない層を判定に入れていた（`is_separable`・層の表の `separable` 列）。`verdict()` の計算と出力は #685 のまま残し（当時の記録の再現が退役の説明の裏付け）、`retired` を返して毎回 `RETIRED` と理由を出す。実行のたびに再測定の着手条件（公式 `AdjFactor` の日付で「形成月より後」と言い切れる社数 / 100）を数えて出す（`count_datable_future_companies`・事前登録は #690）。**数えるのは `split_1` の層だけ**——公式の日付が新しい情報を足すのはそこだけで、混ぜると閾値を即座に満たしたように見える（実測 全層 177 社 / 11,057 件 vs 1年層 177 社 / 947 件）。2026-09-18 実測で既に **READY**（177 社・形成月 25（2023-08〜2025-08）・月をまたぐ相関を社単位 CI が拾えないのが弱点）。READY のときだけ、数えたのと**同じ述語**（`datable_future_points`＝カウンタと共有）のサンプルを月内平均を引いた後に `split_1_dated` として抜き出し、#687 で測る前に登録した判定（`retry_verdict`: CI 下限>0 かつ平均>`none`）を出す（`measure_retry`・READY でなければ平均を計算しない）。**2026-09-19 の再測定（#690）は KEEP**——947 件 / 177 社で +0.1035・95%CI [+0.0611, +0.1497]（`none` −0.0116）・達成 CI 半幅 0.0443（設計の最小検出効果 0.05 以内）。同じ形成月に限った `none` は参考値で判定に使わない

種別: 検証（実験） ／ 依存先: —

## `scripts/measure_industry_fill_impact.py`

業種の空欄補完（#797）を入れる前と後で、過去年度の分析がどれだけ動くかを**書き込みなしで**測る（[ADR-0065](adr/0065-empty-industry-is-filled-regardless-of-listing.md)）。1つのセッション・1つのトランザクションの中で「補完前を測る → 本番と同じ `_plan_industry_fill` / `_apply_industry_fill` / `_propagate_company_industry` で補完を流す → 補完後を測る → ROLLBACK」とし、正本へは何も書かない。模擬の間（`simulated`）は `db.commit` を flush に、`db.rollback` を「数えて例外」に差し替え、差し替えを迂回する commit は `before_commit` で止める——`run_comparison` は失敗したモデルで rollback するので、**黙って補完が消えると「補完後」が補完前を測る**（例外は握られうるので回数で中断する）。測るのは当日 gap（夜間と同じ設定・完全一致を要求）・業種内Z（前から業種があった社／埋めた社／空のまま残る社の3群）・時点再現の gap パネル（`build_period_panel(with_gap_ratio=True)` の母集団減少率と、中の `build_asof_gaps` の戻りを写し取った行ごとの gap）・M-1/M-2/M-6 の OOF（`model_comparison.run_comparison` そのもの）で、測る手続きは持たない（ADR-0041）。**OOF の rank-IC の符号は採否に使わない**（空の業種は後の廃止の印＝未来情報）。止める条件（当日 gap の変化・母集団の縮小・業種名の種類の変化・模擬の破綻）に当たれば exit 1。`--skip-oof` / `--skip-panel` / `--summarize <json>`

種別: 検証（実験） ／ 依存先: collector_master, model_comparison.run_comparison, recommend_factor_premia.build_period_panel, sector_gap_asof

## `scripts/measure_de_exclusion.py`

証券業・その他金融業の D/E を比較から外すか（#927）を **factor premia** について測る（#941）。`z_de_ratio` は VIEW が年度ごとに全社で標準化するので、Python 側で空欄にするだけでは他社の Z が標準化し直されない。そこで `measure_industry_fill_impact.simulated` の中で `financial_metrics` を **main の SQL から**作り直し（条件 `keep`＝そのまま／`exclude`＝`de_ratio` の除外業種に `database.DE_RATIO_EXCLUSION_CANDIDATES` を足す。差し替えは1か所だけで、該当が1か所でなければ止まる）、本番の `compute_factor_premia` と `build_period_panel(stock_ids_out=)` を同じセッションで回して必ず取り消す。出すのは `z_de_ratio` の係数（mean_b / t / p）・母集団と外れた社数・各条件で推定した重みの合成スコアの rank-IC（`preset_ic_gate.ic_series`・自分の母集団と共通 (ym, ec) 域・共通域は `paired_ic_significance` で対比較）。**rank-IC は in-sample の記録で採否の根拠にしない**。単一因子の rank-IC は共通域で差が出ない（Spearman は一次変換で不変）ので測らない。実行前後で `pg_get_viewdef` と行数が違えば exit 1。計測中は VIEW に ACCESS EXCLUSIVE が掛かるので、夜間バッチや API と重ねずに回す。M-2 / M-6 の同じ問いは `momentum_gate --de-exclude`（#940）。`--json`

種別: 検証（実験） ／ 依存先: recommend_factor_premia, scripts/measure_industry_fill_impact.py, scripts/preset_ic_gate.py, model_stats.py

## `scripts/candidate_bakeoff.py`

兄弟モデル候補の OOF 横並び実測（#372・ADR-0021）。M-2 既定 config（`params_schema` を `coerce_params({})`＝`model_comparison` と同一）でスナップショットを**1回だけ**構築し、`plugins/model_candidates.py` の全候補＋基準線（XGBoost/素OLS）を同一 fold・同一特徴量で `walk_forward_cv_monthly(embargo_months=12)`→`oof_backtest` に通す。`model_stats.paired_ic_significance`（ADR-0018）で各候補と M-2 の rank-IC 差を定常ブートストラップ検定し昇格可否を判定。価格は本番と同じ読み込み（`load_weekly_prices_chunked`・日付は週の最後の営業日・#1586）を `weekly_prices_close_v2` にキャッシュし、financial_metrics/companies/macro も軽量 namedtuple で `scripts/.cache` へ保存（2回目以降 Egress ゼロ）。`--smoke`/`--stride`/`--pca`/`--json`。本番書込なし・手動実行パネルは本番の M-2 / M-6 と同じ財務の前処理（本番のモデルと同じ関数 `macro_snapshots.production_fin_inputs`・空欄の 0 埋め・per → E/P・割安の 4 列を各月末の株価で計算）を通して作る（#1460。通さないと本番では測っていないパネルで採否を決める）。

種別: 検証（実験） ／ 依存先: plugins/model_candidates.py, plugins/macro_snapshots.py, model_stats.py, scripts/_cache.py

## `scripts/ensemble_base_bakeoff.py`

M-4 の**基底構成**（M-1+M-2 vs M-1+M-2+M-6）の OOF 横並び実測（#397）。`macro_ensemble.BASE_MODELS` を差し替えて M-4 を2回実行し、同一 honest 前提（embargo=12）で rank-IC を比較する。主判定は ADR-0015 の base-on-common（3基底 M-4 vs 同一共通域に制限した各基底）、参考として 2基底 vs 3基底（母集団差を含む）も出す。有意差は `model_stats.paired_ic_significance`（ADR-0018）。データは `scripts/_cache.py` 経由（Egress ゼロ）、`tuning_dry_run()`＋`tuning_objective_only()` で本番 producer 非汚染。`--smoke`/`--refresh-cache`。手動実行

種別: 検証（実験） ／ 依存先: plugins/macro_ensemble.py, scripts/candidate_bakeoff.py, model_stats.py, scripts/_cache.py

## `scripts/macro_feature_bakeoff.py`

新規マクロ系列をモデルの既定のマクロ特徴量へ昇格すべきかの OOF 実測（昇格ゲート・ADR-0023 で定式化・#404 の EPU 専用スクリプトを #406 で一般化）。同一モデル・同一 fold のまま `build_snapshots` の `macro_names` だけを差し替えた2条件（base / with_cand）をM-2・M-6 × 買い側 rank-IC・売り側 short_side_spread の4検定で比較し Bonferroni α=0.0125 で判定する。strict（`macro_nan_ok=False`）母集団が縮むかも実測（#381 の律速チェック）。**base の列は測るモデルの本番の既定**: 4 検定は `M2_M6_DEFAULT_MACRO_FEATURES`、strict は M-1 の `DEFAULT_MACRO_FEATURES`（#1587。使った既定の名前は結果の JSON の `base_defaults` に残る。それより前の判定は、どちらも M-1 の既定が基準）。候補は `--preset`（`PRESETS`＝`epu` / `attention`）か `--features`。データは `scripts/_cache.py` 経由（Egress ゼロ）・本番書込なし・手動実行パネルは `macro_snapshots.production_fin_inputs` で本番の M-2 / M-6 と同じ財務の前処理を通す（#1460）。

種別: 検証（実験） ／ 依存先: plugins/macro_snapshots.py, scripts/candidate_bakeoff.py, model_stats.py, scripts/_cache.py

## `scripts/momentum_gate.py`

**母集団（学習と評価に使う行）を動かしうる探索軸を足す前に、共通域で測る昇格ゲート**（[ADR-0045](adr/0045-momentum-gains-vanish-when-the-population-is-aligned.md)・[ADR-0050](adr/0050-hyperparameter-search-must-align-populations.md)）。同じモデル・同じ fold のまま軸だけを変えた条件どうしを、どちらの条件にもある (年月, 社) の行へ揃えて比べる。

実行は `python -m scripts.momentum_gate --<モード>`。**モードごとの条件・止まる場面・実行例は、スクリプト冒頭の説明が正本**（ここへ写さない）。日中キューの鍵は `run_daytime.JOBS` の `gate:` で始まるもので、積むのは人。

守ること:

- **モードを足すときは `MODES` に 1 行足す**（出力名・既定のモデル・分母・条件・測れるモデルの制限・事前登録の文書）。`MODE_SUFFIX`・`PREREG_MODES`・`main` の既定モデル・`base_of` はこの表から作る。ほかに要るのは、`main` の引数、判定文（`_AXIS_VERDICTS`）、冒頭の説明、`tests/test_momentum_gate_modes.py` の期待値 1 行（足し忘れはテストが落ちる）
- **モードは 1 回に 1 つ**（排他の正本は `build_conditions`・`TestModesAreMutuallyExclusive` が縛る）。2 つの軸を同時に動かすと、共通域へ揃えてもどちらの効果か分けられない
- **判定は共通域で読む**。条件ごとの生の値（raw）は、対象の社が減る側が有利に見える。条件を変えて新しく測れるようになった社の効果だけは、raw の水準と社数で読む
- **`--smoke` の共通域は読まない**。並び順で間引くので、条件ごとに別の社が残り、共通域が 7% まで縮んだことがある
- **どちらが本番かを文章に書き写さない**。本番に切り替えの定数がある軸は、比べる基準（`*_BASE_COND`）を定数から取るか、本番が基準の形でなくなったら `build_conditions` で止める（例: `--inner-cv-score`・`--fin-drop`・`--macro-drop`）。その回に比べない軸の設定（`Cond` の既定）も、定数から取る
- **上の例外は 2 つで、採用した後も、測った時点の形を基準に残してある**（`--value-asof` と、M-6 の `--size-neutral`）。今の本番は定数を見る（`macro_snapshots.VALUE_ASOF`・`macro_enet._SIZE_NEUTRAL`）
- **財務を埋める・読む処理は、本番の `plugins.macro_snapshots` から import する**（写すと、採用した後に別物を測る）。ゲートの中に置いてよいのは、採用したときの本番の変更が VIEW の SQL になるものだけ（`null_de_ratio`・`adjust_period_rows`）
- **M-1 には、M-2 / M-6 のために埋めた財務を渡さない**（`fin_source_key`）。財務の写しは、行の基準と D/E の空欄化を保ったまま重ねる（`build_fin_sources`・#983）
- **変えた設定が届いたかを確かめ、届いていなければ止める**（`*_reach_problems`。パネルは CV の前、CV へ渡す設定は CV の後の診断値で見る）。止めないと、両方が同じ条件になって「差なし」だけが残る
- **条件の名前の組を、ほかのモードと同じにしない**。`base_of` は名前の組でモードを見分けるので、同じだと別のモードの基準を拾う（#1466・`tests/test_momentum_gate_modes.py` が縛る）
- **M-2 は 5 個の種で回し、行ごとの予測の平均で測る**（`--seeds`・`candidate_bakeoff.run_seeds`・#955）。種を変えるだけで rank-IC が ±0.005〜0.01 動き、条件の差と同じ大きさになるため。種ごとの幅は `[seeds]` の行と JSON の `seeds_by_run` に出る
- **M-6 は、本番の規模の中立化を当ててから測る**（`m6_production_post`・#995。`--size-neutral` だけは当てない）。2026-10-18 より前の M-6 の結果とは、raw の水準を比べない
- **事前登録のあるモード（`PREREG_MODES`）は `--prereg` と `--prereg-sha` が必須**で、文書が凍結値と合わなければ終了コード 2 で止まる。判定は JSON の `prereg_decision` に出る。**検定の表の基準と、判定の比べる元が違うモードがある**（`--macro-drop` の表は測った時点の本番が基準で、判定は `drop_iip` との差・#1573）。上位 10 社の差（`top_k_reference`）は参考で、採否に使わない
- **群ごとの内訳の偏り（bias）は、規模も業種も揃えていない**。会計基準の群で見えた偏りは、規模の違いが混ざったものだった（#951）

`--fin-nan` と `--size-neutral` は、行ごとの予測を JSON の隣の `<出力名>_oof.csv` に残す（列は `OOF_CSV_COLUMNS`・`SIZE_OOF_CSV_COLUMNS`）。`--size-neutral` の分は、M 族の検定（`measure_index_event m-family`・#1009）が読む。

テストは `tests/test_momentum_gate*.py`（おおむねモードごとに 1 ファイル）と、`tests/test_value_asof.py`・`tests/test_fin_structural.py`・`tests/test_fin_period_gate.py`・`tests/test_succession_ledger.py`。手引きにあったモードごとの説明と、退役したモードの経緯は [SCRIPTS_REFERENCE_HISTORY.md](archive/SCRIPTS_REFERENCE_HISTORY.md#scriptsmomentum_gatepy) へ移した。

種別: 検証（実験） ／ 依存先: plugins/macro_snapshots, model_stats, scripts/candidate_bakeoff

## `scripts/model_comparison_run.py`

**モデル比較（OOF）の CLI 入口**（`python -m scripts.model_comparison_run`）。UI の「モデル比較」と同一手続きで `model_comparison.run_comparison()` を呼ぶだけで、測る手続きを持たない（再実装すると本番と別物を測る・ADR-0041 と同型）。`--models` で部分集合、`--json` で保存。`tuning_objective_only()` と `tuning_dry_run()` の中で回すので本番の `macro_*_scores` を上書きしない

種別: 検証 ／ 依存先: model_comparison, model_stats

## `scripts/macro_dlm_feature_bakeoff.py`

`scripts/macro_feature_bakeoff.py` の **M-3（週次 DLM）版**昇格ゲート（#409）。月次スナップショット判定では日次系列のスパイクが落ちるため、同じ作法（ADR-0023）を週次の M-3 へ適用する。`plugins/macro_dlm.py` の `DEFAULT_MACRO_FEATURES` から候補を除いた base と base+候補で `execute` を2回走らせ（`tuning_objective_only()`＋`tuning_dry_run()` で全社スコアリング省略・producer 非汚染）、買い側 rank-IC・売り側 short_side_spread の2検定を Bonferroni α=0.025 で判定。M-3 に strict 母集団の概念は無いため、代わりに OOF サンプル数（非正水準ガードによる週落ち）と実行時間（状態次元 +N のコスト）を base/with_cand で比較する。週次株価は volume 込みキャッシュ `weekly_prices_full_v1`（`weekly_prices_close_v2` とは別キー・px_volz が volume を要求するため）。本番書込なし・手動実行

種別: 検証（実験） ／ 依存先: plugins/macro_dlm.py, plugins/macro_snapshots.py, model_stats.py, scripts/_cache.py

## `scripts/preset_ic_gate.py`

**プリセット/重みの昇格ゲート**（#529・[ADR-0041](adr/0041-preset-weight-gate-has-an-implementation.md)）。ADR-0028 のゲートは #509 と #517 で2回適用されたが**どちらもアドホックで実体が残らなかった**ため、重み dict の集合を入力に取る CLI として実体化した。重みの出所は問わない（`PRESETS` の静的4本／`recommend_factor_premia` の run_id 指定／手書き JSON）。**標準化も合成も消費側の関数をそのまま import する**（標準化は `fit_view_metric_stats` → `standardize_metric`、合成は `weighted_score`＝`RecommendPlugin.execute` と同じ分母・同じ被覆率の除外・#745）。パネルに無い列の重みは被覆率の分母へ入れない（どの社にも無い列は行ごとの欠けではない・測れない重みは下記の比率で別に出す）。パネルは `recommend_factor_premia.build_period_panel` を共有し、`gap_ratio` を持たない（ADR-0008 Decision 1）ぶんは**「測れなかった重み比率」として必ず表に出す**（割安重視 44.4%・既定 20% 超は判定から外す）。パネルの `z_momentum` は生 log return なので本番の `compute_momentum_z` と同じ2関数で揃える（揃えないとバランス型が +0.0210→+0.0238 と動く）。Bonferroni の α と検定数は実際の検定回数から出し、p の下限 `2/(n_boot+1)` に達した行へ `[p at floor]` を付ける。パネルは毎晩伸びるので過去の実測と比べるときは `--until`。`--with-gap-ratio` は時点再現の gap_ratio（`sector_gap_asof`・ADR-0057）を足したパネルで測り、gap の無い社が落ちたぶんの**母集団の減少率と、測る前に固定した載せる基準（有効期間 > 60・減少率の中央値 ≤ 5%）の成否を必ず印字する**（キャッシュキーは gap の有無で分ける）。`--compare-standardization` は同じ重みを是正後/前の両方で測り共通期でペア検定する（#509 型）。キャッシュは `--cache-panel` の opt-in・DB 非書込・手動実行

種別: 検証（実験） ／ 依存先: plugins/recommend.py, recommend_factor_premia.py, model_stats.py, plugins/macro_snapshots.py, scripts/_cache.py

## `scripts/preset_weight_walkforward.py`

**静的プリセットの重みを walk-forward で推定し直す**（#625・#546 の前提1・[ADR-0059](adr/0059-preset-weights-are-re-estimated-walk-forward-keeping-their-order.md)）。`preset_ic_gate` は与えられた重みを測る評価器で推定はしないため、#546 には実行すべきコマンドが無かった。**尺度は rank-IC を直接高める**＝学習期間の月平均 Pearson(スコア, 順位化した52週先リターン) を、月ごとに前計算した列の共分散から `w'c/√(w'Sw)` の閉形式で出し SLSQP で最大化する（学習を二乗誤差にすると評価の順位とずれる＝#615 と同型）。**性格は静的重みの大小順で残す**（使う指標・非負・重い指標は軽い指標以上・同値同士は自由・合計は静的と同じ）。無制約だと4つが同じ重みへ寄る。**標準化は消費側の関数を通す**（`_panel_rows`→`build_view_stats`→`standardize_metric`。列の統計は他の列の重みに依存しないので `score_period` のスコアと一致し、テストが縛る）。**embargo は `LABEL_HORIZON_MONTHS`（12）固定で CLI から変えられない**（下げると先読み）。学習月は暦で切る。パネルは時点再現の gap あり（ADR-0057 の基準を満たさなければ exit 2）。**評価は `preset_ic_gate.ic_series` へ1期だけのパネルとして渡す**（評価を書き直さない）。推定重みと静的重みの OOF rank-IC を同じ月で対にし、`paired_ic_significance`＋Bonferroni（プリセット数）で判定する。**昇格の根拠はこの OOF 比較だけ**——`--weights-out` の最終重みを `preset_ic_gate --weights-json` で測るのは in-sample。未収束の月は静的で埋めず外して数える（埋めると差が 0 に寄って ns 側へ倒れる）。スクリプト自身は `PRESETS` を書き換えない（反映は人が行い、#546 で OOF を通った成長重視だけを反映した・ADR-0059 追記）。DB へは書かず、書き出しは完走後。日中枠の `wf:preset-weights` は測り終えて一覧から外した（#1600）

種別: 検証（実験） ／ 依存先: scripts/preset_ic_gate.py, recommend_factor_premia.build_period_panel, model_stats

## `scripts/sell_mu_source_bakeoff.py`

`sell_ranking` の既定 μ 出所（`mu_source`）を M-2 / M-6 / M-4 から選ぶ実測（#402・ADR-0022）。**`/api/backtest` では測れない**——`source="sell"` は recommend プリセット加重和の符号反転で μ 観点を持たず、producer スコア表は現在時点のスナップショットしか持たないため as-of 再現が look-ahead になる。よって `oof_backtest` の**売り側指標**（`short_side_spread`）で比較する。**買い側 rank-IC とは順位が逆転する**ことの実証でもある。実測値の正本は [MODELS.md](MODELS.md)

`--in-layer`（#1043・ADR-0069 の決定 4）は同じ M-4 の共通域で**上位層の売り側spread**も出す: 1 つ前の test 期に買いの並び（M-1 / M-2 は画面の既定の U＝`display_risk_map`＋`display_scores`、λ=0 の M-6 は μ̂）で上位 20% だった社の中で、売りの並び（M-6・M-2・M-1 の μ̂ と、`sell_ranking` の既定プリセットの式 `sell_score` に今の R_macro を入れた**未来情報込みの上限**）の下位 20% が層の平均を下回った幅（`plugins.macro_snapshots.in_layer_short_side`）。社ごとの予測は `ensemble_base_bakeoff._run_config(keep_common=True)` が M-4 の `_stack_walk_forward` へ渡る引数を `wraps` で横取りして取る（M-4 の戻り値は変えない）。守ること: **比べる条件は全て同じ共通域・同じ層で測る**（共通域は全ての売りの条件と y がそろう社）／**参考で判定に使わない**（売りに拒否権を置くかは #1040）／**M-4 の基底は本番と設定が違う**（M-2・M-6 は fin_fill なし、M-6 の `_m6_cv` はさらに内側の交差検証が `rows` で規模の中立化なし）ことを出力と JSON に残す。結果は `scripts/.cache/sell_in_layer.json`。並走に敏感なので単独に回す。表の右の 2 列（precision・誤売りの損）は `in_layer_short_side` の参考キー `precision`・`mis_sell_loss`（#1156・判定に使わない・定義は MODELS.md §11.7.2）で、`--sell-candidates` の表にも出る

同じ実行で**全社の売り側spread**（#1073）も同じ売りの条件（上限版を含む）で出し、JSON の `whole_universe` に書く。計算は `oof_backtest` をそのまま使い、再計算した M-6 の値が M-4 の `base_oof_backtest` と一致しなければ止める（同じ共通域を測れていることの照合）。既定プリセットの −R_macro を残すかの判定の規則は #1073 のコメントで計測の前に固定した

`--sell-candidates`（#1152）は、売り専用に学習した候補 S1（その月の下位 1/5 に入る確率・L1+L2 のロジスティック回帰・`model_candidates.make_logistic_bottom_fit_predict`）を、本番の売りの μ̂（M-6）と比べる。候補は M-4 の中の M-6 のレグ（`MacroEnsemblePlugin._m6_cv`）が受け取ったパネル・月をそのまま捕まえ、学習関数だけを差し替えて回す（fold・embargo・内側 CV の区切り方・規模の中立化は本番の M-6 と同じ）。共通域の行が候補に無い・実現リターンが食い違うときは止める。主審は M-6 の買いの並びの上位層の売り側spread と全社の売り側spread（1 候補 × 2 指標・α 0.025）で、判定は事前登録 `docs/prereg/sell-dedicated-model.md` の規則を `sell_dedicated_decision` が `prereg_decision` に出す。`--prereg` と `--prereg-sha` が必須（不一致は重い計算の前に exit 2・他のモードで渡すと止まる）。結果は `scripts/.cache/sell_dedicated.json`、日中枠 `measure:sell-dedicated`。2026-11-10 の実走（245.5 分）の判定は keep（据え置き）で、数値は事前登録の追記節「結果」にある。

`--sell-set s2`（#1158）は候補を S2（52 週先リターンの下側 20% 点の L1+L2 分位回帰・`model_candidates.make_quantile_enet_fit_predict`）に替え、事前登録 `docs/prereg/sell-quantile-model.md`・結果 `scripts/.cache/sell_dedicated_s2.json`で測る（既定の `s1` は上の S1 の組のまま）。sklearn の `QuantileRegressor`（線形計画）は行数の 2 乗に近く伸びて日中枠に収まらないので、ピンボール損失を幅 0.1 で丸めて FISTA で解く。守ること: **α 1 点あたりの反復に上限を置く**（所要が「反復回数 × 行列計算」で決まり、実データの収束の遅さに左右されない。S1 は saga の収束待ちで `--smoke` からの見積りの約 41 倍かかった）／**上限に当たった α の数は診断値 `n_iter_capped` に出す**（判定は変えない）。見積り: 合成 20.4 万行 × 72 列で 1 fold 52.9 秒、全 α が上限に当たる最悪で 1 fold 約 15 分。`--smoke`（120 社）では上限に当たった α が 1 fold 平均 52.7 個出た（実データのマクロ列の共線性で収束が遅い）。共線性の強い合成データ（6 因子から 72 列）で上限 300 回と 5,000 回の解を比べると、目的関数の差は 2e-5 以下・予測の相関は 0.9995 以上で、上限に当たるのは収束の判定（更新 ≤ 1e-5）が厳しいためで解が遠いわけではない（2026-11-10）。実走（2026-11-12・30.5 分）は 1 fold 52.4 秒・上限に当たった α 32.7 個/fold で、判定は採用（上位層の差 +0.0161・p=0.007）。本番の切り替えは #1201・#1202。

種別: 検証（実験） ／ 依存先: scripts/ensemble_base_bakeoff.py, model_stats.py, scripts/_cache.py, plugins/macro_snapshots.py, plugins/sell_ranking.py, plugins/macro_ensemble.py, plugins/model_candidates.py, scripts/prereg.py ／ テスト: tests/test_sell_mu_source_bakeoff.py, tests/test_in_layer_short_side.py, tests/test_sell_dedicated.py, tests/test_sell_quantile.py

## `scripts/oof_portfolio_replay.py`

**OOF 運用再現**（#1045・親 #1040・ADR-0069 の参考）: `python -m scripts.oof_portfolio_replay [--models ...] [--sell-source macro_enet] [--top-k 10] [--sell-k 2] [--cost-bps 10] [--smoke] [--allow-full-pull] [--refresh-cache] [--out <json>]`。画面の上位 K 社を買い、保有の中の下位 k 社を売って入れ替える運用を、`sell_mu_source_bakeoff --in-layer` と同じ M-4 の共通域の OOF（`_run_config(keep_common=True)`・`common_to_dicts`・買いの並び `buy_scores`）で test 期ごとに繰り返し、年率（コスト前・後）・最大下落・入替率・全社平均の年率・超過を出す。守ること: **出力と JSON に「過去の経路は 1 本しかなく、運とモデルの良さを区別できない。判定・ゲートには使わない」を残す**／**期間のリターンは 52 週先のラベル y を繋げず**、各社の月末の週の終値（`month_end_indices`）の比を test 期の間で取る（株価が途切れた社はその月末以前の最後の終値で手仕舞い＝楽観側・件数を出す）／名前は「OOF 運用再現」で `/api/backtest`・「模擬売買」と書かない。M-4 の基底が本番と設定が違うこと（#1058）も注意書きに出す。**M-2 の行の直後に本番の設定の行 `macro_gbdt:production`（表示 `M-2*`）を足す**（#1123・ADR-0070 決定 6）: 設定は `model_comparison._production_config`（比較画面と同じ射影）、単体の M-2 を本番の手続きのまま `tuning_dry_run`・`tuning_objective_only` の内側で回し、`oof_backtest` へ渡る予測と `meta_by_ym` を横取りする。**M-4 の基底に設定を渡す形にしない**（単調制約を読まず、早期打ち切りの検証も `rows`＝本番の M-2 にならない）。単体の M-2 は 3 か月おきの test 月の位置が共通域とずれる（M-1 の始まりが遅い）ので、**最初の学習期間だけを延ばして共通域の最初の test 月にそろえる**（`aligned_min_train`）。共通域の外の予測は落として `coverage` に数え、そろった期が 0・本番の設定が無い・回せないときは行を出さず理由を JSON の `production` に出す。行は `selection_optimism`（採点と同じ期間のデータで選んだ設定）。結果は既定 `scripts/.cache/oof_portfolio_replay.json`。日中枠（`measure:oof-replay`・並走に敏感）で単独に回す

参考の追加（#1167・親 #1156・どれも判定に使わない）: **`--start-shifts 0,1,2`**（既定 `0`＝今までの 1 本）は、M-4 の基底の walk-forward の最初の学習期間だけを +s か月して回し直し（`shifted_min_train` が `plugins.macro_ensemble.walk_forward_cv_monthly` を計測の中でだけ包む＝本番のコードは変えない。キーワードの `min_train_months` が無い呼び出しは止める）、3 か月おきの test 月の格子をずらした経路を並べる。**経路どうしの test 月が重なれば止める**（`check_paths_disjoint`・ずらし損ねると経路の間のばらつきが黙って小さく見える）。`results` は先頭の経路のままで、2 本以上なら `paths` と `path_summary`（経路間の年率の超過の平均・最小・最大）を足す（同じ歴史の別の切り方で独立な標本ではない・`PATH_NOTE`）。要約には区間の「純リターン − 全社平均」の `excess_ci`（`model_stats.bootstrap_mean_ci`）、年率の超過の `annual_excess_ci`（区間を定常ブートストラップで抜き直して年率に畳む）、入替の利得 `swap_gain`（2 回目以降の「買った社 − 売った社」のその区間のリターンの差・予測が切れて外した社は入れない）の平均と CI が入る。**`--cost-bands-bps 低,中,高`**（既定は無効）は、各期の月末以前の直近 52 週の売買代金の平均（13 週未満は帯なし＝一律のコスト）の三分位ごとの片道コストで引いた `net_banded`・`annual_net_banded` を足す。売買代金は `measure_index_event.load_turnover` で絞って読み、週次ローダへ列を足さない。既定の引数では既存のキーの値は変わらない（足すのは新しいキーだけ）。3 経路は日中枠 `measure:oof-replay-paths`（結果は `scripts/.cache/oof_portfolio_replay_paths.json`）。2026-11-11 の実走（45.4 分）の経路ごとの年率の超過は ADR-0069 の「2026-11-11 の実測」にある（帯ごとのコストは、そのときは回していない）

参考の追加（#1224・どちらも判定に使わない）: **TOPIX に対する超過**を引数なしで常に出す。全社平均（等金額）は小型株の比重が大きく実際には買えない基準で、運用の成否を比べる相手は TOPIX と決めた（[VISION.md](VISION.md)「運用の成功指標」）ため。`macro_data` の TOPIX の系列（連動 ETF の終値・配当なし。保有側の株価も配当を含まない）を `load_index_daily` で 1 回読み、`index_weekly_bars` で週次足にして、保有側と同じ `PriceBook` で月末の週の終値を引く。区間に `index`、要約に `annual_index`・`annual_excess_index`・`annual_excess_index_ci`・`n_index_missing`、JSON の先頭に使った週次足の範囲 `index` が入る。守ること: **系列名は `portfolio_ledger.BENCHMARK_SERIES` を借りる（書き写さない）**／**週次足は `database.aggregate_weeks` で作る**（足の日付＝週の最後の営業日。`portfolio_ledger.load_benchmark` は週の月曜を日付にするので、月をまたぐ週で月末の週が保有側と 1 週ずれる）／**指数の値が 1 区間でも取れなければ年率を None にして数える**（0 として繋がない）／`replay`・`run_replays` へ足した引数（`index_ret`・`index_bars`・`bands`）は省略でき、渡さない呼び出し（`measure_selection_optimism.py` など）の行と要約のキーは変わらない。**`--cost-bands-bps` を付けたときだけ**、行に保有の帯の内訳 `bands`（`band_breakdown`）を足す: 保有の延べ数（区間 × 保有の社）が売買代金の三分位（`0`＝小さい・`none`＝13 週未満で帯なし）に入っていた割合 `share`、帯ごとの「区間リターン − 全社平均」の平均 `mean_excess`、全ての帯で足すと延べ数あたりの平均超過になる `contribution`。帯は保有を組んだ期のもので、売買代金がそろう全社の三等分なので偏りが無ければ割合は約 1/3。記述だけで検定しない。帯付きの 1 本は日中枠 `measure:oof-replay-bands`（小さい帯から 30・15・8bp＝想定。結果は `scripts/.cache/oof_portfolio_replay_bands.json`）。2026-11-11 に「回さない」とした帯ごとのコストを 1 回回すと決めた経緯は ADR-0069 の「2026-11-14 の決定」

買い方の規則の計測（#1223・親 #1227・事前登録 `docs/prereg/portfolio-construction.md`）: **`--portfolio --prereg docs/prereg/portfolio-construction.md --prereg-sha <凍結値>`** で、事前登録の 7 構成（`PORTFOLIO_LABELS`: C＝M-6 と M-2\* の上位 10 社ずつの合算・D4／D3＝C に業種の上限 4 社／3 社・A／B＝M-6／M-2\* 単独 10 社・A20／B20＝単独 20 社）を経路ごとに回し（`run_portfolio`）、事前登録 §4 の判定（`portfolio_decision`: 全経路で最大下落が C より小さく、TOPIX に対する年率の超過の低下が経路の平均で `PORTFOLIO_MAX_EXCESS_DROP` 以内なら採る・優先は D4→D3→A・どれも満たさなければ C）を JSON の `portfolio.decision` に出す。合算は `replay_combined`＝各モデルの運用を単独と同じ手続きで別々に進めた保有の**和集合**（両方が持つ社は 1 社・片方が売っても他方が持つ社は売買に数えない・コストと入替率の分母はその期の和集合の保有数）。業種の上限は買うときだけ当て、その時点の和集合で業種が上限なら飛ばして次の順位へ（すでに和集合にある社は買える・業種が空の社は数えない・M-6 の運用が先に買う）。守ること: **`--portfolio` は凍結値の照合が必須で、K・k・コストは事前登録の値のまま**（外れたら重い計算の前に終了コード 2）／**どの構成も、M-6 と M-2\* の両方がそろう同じ test 月で回す**／経路が 3 本そろわない・TOPIX が欠ける構成があるときは判定しない／引数なしの呼び出しの出力は変えない。業種は `companies.industry` の今の値。**売りの並びは本番と同じ S2 に固定**（`--sell-source s2_quantile_low` でなければ終了コード 2・#1238）。日中枠 `measure:oof-replay-portfolio`（3 経路・積むのは親 #1227）

同点の割り方（ADR-0077）: `replay`・`replay_combined` は買い・売りの同点を `tie_order(期, 社)`（`sha256("期|社")`）の順で割る。以前は社の順（EDINET コードの小さい順）で、予測が全社同じ値の期はコードの小さい社をそのまま買っていた（2026-11-17 に M-2\* の 2021-02 と M-6 の経路 +2 か月の 2021-04 で見つかった）。同点の数え上げ（#1259・参考）:**`--tie-report`** を付けたときだけ、各行に期ごとの買いのスコアの同点 `buy_ties`（`buy_ties`: 社の数・一意な値の数・全社同じ値か・上位 K 社と 2K 社の境目の同点のかたまりの大きさと、境目をまたぐか）を足し、全社同じ値の期と境目をまたぐ同点の期を表示する。予測は作り直さず、作った買いのスコアを数えるだけ。境目は全社の順位で数える（2 期目以降の補充は保有を除いた順位なので目安）。付けなければ行・要約・`params` のキーは変わらない。日中枠 `measure:oof-replay-ties`（3 経路・売りは既定の M-6 の μ̂・結果は `scripts/.cache/oof_portfolio_replay_ties.json`）

売りの並びの S2（#1238・参考）: **`--sell-source s2_quantile_low`** で、売りの並びを本番のキー S2（ADR-0076）にする（既定は M-6 の μ̂ のまま）。`capture_m6_args` が M-4 の M-6 のレグ（`MacroEnsemblePlugin._m6_cv`）の入力を捕まえ、`s2_predictions` が同じパネル・fold で計測道具の学習関数（`sell_mu_source_bakeoff.sell_candidate_fit_predict`）を回して `candidate_on_common` で共通域にそろえる（行が欠ける・実現リターンが食い違えば止まる）。経路をずらした回は `shifted_min_train` の内側で回す＝M-6 と同じ区切り。予測が全社同じ値の期は、その期だけ M-6 の μ̂ で並べる（`s2_sell_keys`・期の中で混ぜない・倒した期と学習の要約は JSON の `sell`）。S2 の 19 fold は 1 経路あたり約 17 分（#1158 の実測）

売り方の指定（#1419・事前登録 `docs/prereg/sell-scale.md`）: `replay_combined` の `sell_scope` は売る社を選ぶ範囲で、`"leg"`（既定）は運用ごとに下位 k 社、`"union"` は画面と同じく保有全体（和集合）の下位 1/5（切り方は `plugins/sell_ranking.py::n_to_sell` を借りる）。`"union"` で売った社は、どの運用もその期に買い戻さない。`keep_top` を渡すと、売りに当たった社のうちモデルの上位 `keep_top` 社に入っている社を外し、次に低い社で埋めない。既定のままなら行は変わらない（`virtual_portfolio.py` のテストが既定の動きと照合している）。測るのは `scripts/sell_rule_gate.py`。

種別: 検証（計測） ／ 依存先: scripts/sell_mu_source_bakeoff.py、scripts/ensemble_base_bakeoff.py、plugins/macro_snapshots.py（`month_end_indices`）、model_comparison.py（`_production_config`）、model_stats.py、plugins/macro_ensemble.py（`walk_forward_cv_monthly` を包む）、scripts/measure_index_event.py（`load_turnover`・帯ありのときだけ）、portfolio_ledger.py（`BENCHMARK_SERIES`）、database.py（`aggregate_weeks`）、scripts/prereg.py（`--portfolio` のときだけ） ／ テスト: tests/test_oof_portfolio_replay.py

## `scripts/measure_label_audit.py`

**採点の物差しの点検**（#1154・事前登録 `docs/prereg/label-audit.md`）: `python -m scripts.measure_label_audit --prereg docs/prereg/label-audit.md --prereg-sha <凍結値> [--smoke] [--allow-full-pull] [--refresh-cache] [--out <json>]`。答え（52 週先の対数リターン）が配当を含まない影響と、52 週以内の上場廃止で答えが消える影響を測る。予測は `oof_portfolio_replay` と同じく M-4 の共通域の OOF（`_run_config(keep_common=True)`）と本番の設定の M-2（`production_predictions`・共通域の行だけ）で、**予測は変えず答えだけを差し替えて採点する**（`oof_backtest`・`in_layer_short_side`）。守ること: **答えは週次終値からパネルと同じ規則（`month_end_indices`・`HORIZON_WEEKS`）で引き直し、パネルの答えと 1 行でも食い違えば終了コード 3**／値上がりだけの採点の rank-IC と全社の売り側spread が M-4 の `base_oof` と食い違っても終了コード 3／配当込みの答えは `log((c_fut + D) / c_snap)` で、D は「スナップ日より後に期末を迎える最初の通期」の `dps ÷ (split_factor × split_dps_lag)`（VIEW の `div_yield` と同じ補正・期末日を基準日とみなす近似。行が無ければ見えていた通期で代用し件数を出す）／**消えた行は `build_snapshots(return_no_future=True)` で取り、特徴量の条件を書き写さない**（M-4 の M-2 / M-6 のレグの構築にだけ足す）。株価の日付で直近（数えない）・途中で終わった・週の欠けに分け、途中で終わった行を終値の形で TOB/MBO の疑い・倒産の疑い・不明に分ける（参考）。判定は事前登録の規則を `dividend_decision`・`delisting_decision` が機械的に `prereg_decision` へ出す（M-6 − M-2 の主審 2 本の判定か上位10社超過の差の符号が入れ替われば切り替えの Issue、途中で終わった行の割合が 1% を超えれば答えの作り直しの Issue）。`--prereg-sha` が合わなければ終了コード 2。結果は既定 `scripts/.cache/label_audit.json`。並走に敏感なので単独に回す。2026-11-11 の実走（18.6 分）の判定は配当 propose_switch（切り替えるかは #1187）・上場廃止 keep（初期の年に廃止社が居ない下限なので #1188 で見直す）で、数値は事前登録の追記節「結果」にある

種別: 検証（計測） ／ 依存先: scripts/oof_portfolio_replay.py、scripts/sell_mu_source_bakeoff.py、scripts/ensemble_base_bakeoff.py、plugins/macro_snapshots.py（`build_snapshots(return_no_future=True)`）、scripts/prereg.py ／ テスト: tests/test_label_audit.py

## `scripts/measure_delisting_redesign.py`

**上場廃止した行を採点に足すと比較の判定が変わるか**（#1197・親 #1195・ADR-0074・事前登録 `docs/prereg/delisting-redesign.md`）: `python -m scripts.measure_delisting_redesign --prereg docs/prereg/delisting-redesign.md --prereg-sha <凍結値> [--smoke] [--allow-full-pull] [--refresh-cache] [--out <json>]`。M-4 を 1 回回して共通域の OOF を取り（`measure_label_audit` と同じ域・**学習は変えない**）、途中で上場廃止した行（特徴量はそろうのに 52 週先の株価が無く、`classify_no_future` が `ended` と分けた行）にも M-2・M-6 の予想を出して、最後の終値で手仕舞った答え `log(last / c_snap)` で採点し直す。M-6 − M-2 の主審 2 本（rank-IC・全社の売り側spread）の判定か上位10社超過の差の符号が入れ替われば `propose_include`、どちらも起きなければ `keep`（`include_decision`）。守ること: **消えた行の特徴量は `build_snapshots(return_no_future=True, return_no_future_rows=True)` で取り、特徴量の条件を書き写さない**／消えた行の予想は `ExtraPredictor` が M-2（`macro_ensemble._make_xgb_fit_predict`）と M-6（`model_candidates.make_elasticnet_fit_predict`）の fit_predict を包み、各 fold の test に連結して同じ学習済みモデルで出す（学習データには入れない・どちらの学習関数も予想する行を学習側の統計だけで変換するので、答えのある行の予想はビット一致する＝テストで照合）／**`walk_forward_cv_monthly` は fit_predict の例外を握るので、包む側で失敗・件数の食い違い・test 月を特定できない fold を記録し、走り終えてから終了コード 3**／M-6 の消えた行には同じ月の答えのある行の傾き b と x̄ で規模の中立化を掛け、答えのある行を補正し直して共通域の M-6 の予想と一致しなければ終了コード 3。M-1 は対象外（fit_predict の差し替え口が無い）。参考に、倒産の疑いを −99% にした版と 2024 年以降の test 月だけの判定も出す。`--prereg-sha` が合わなければ終了コード 2。結果は既定 `scripts/.cache/delisting_redesign.json`。並走に敏感なので単独に回す。結果の `series`（答えのある行だけ＝`scores.base` と同じ採点の、M-6 と M-2 の期ごとの rank-IC と上位10社超過・`period_series`）は、期ごとの記録として出す（#1225 の見張りが読んでいたが、ADR-0086 で止めた）。既に計算している値を出すだけで、他の項目は変えない

種別: 検証（計測） ／ 依存先: scripts/measure_label_audit.py、scripts/ensemble_base_bakeoff.py、scripts/sell_mu_source_bakeoff.py、plugins/macro_snapshots.py（`build_snapshots(return_no_future_rows=True)`）、plugins/macro_ensemble.py、plugins/model_candidates.py、scripts/prereg.py ／ テスト: tests/test_delisting_redesign.py

## `scripts/measure_selection_optimism.py`

**M-6 と本番の設定の M-2 を上位10社で公平に比べる**（#1155・事前登録 `docs/prereg/selection-optimism.md`・ADR-0070 の選択肢 9 の却下理由に答える）: `python -m scripts.measure_selection_optimism --prereg docs/prereg/selection-optimism.md --prereg-sha <凍結値> [--smoke] [--smoke-candidates 3] [--allow-full-pull] [--refresh-cache] [--budget-min <分>] [--out <json>]`。本番の探索と同じ固定の候補集合（`candidate_pool`）を同じパネルで 1 回ずつ、test 月を M-4 の共通域にそろえて単体の M-2 で回し（`oof_portfolio_replay.predictions_with_params`・`shared_snapshot_cache` の内側）、各 test 期 t で**答えが t の 12 か月前までに出そろった期の成績だけ**を使って本番と同じ規則（種 42 の rank-IC 上位 5 件＋前の期の選択を 5 種で測り直し、`plugins.tuning._two_stage_select`）で設定を選び直す（時間順に選んだ M-2）。主審は M-6 − 本番の設定の M-2（楽観込み）と M-6 − 時間順に選んだ M-2 の上位10社超過の対比較 2 本（Bonferroni α 0.025）。守ること: **候補集合と確かめ直す段の引数は `run_daytime.JOBS["tune:macro_gbdt"]` の argv から読む（書き写さない）**／使える期が 2 期に満たない期は比較から外す（既定の設定で埋めない）／種の巡は締切（`FINAPP_STEP_DEADLINE_UTC`・`hyperparameter_search.resolve_deadline`）の手前 15 分で畳み、回し切った種だけで平均する（本番と同じ）。150 件を回し切れない・本番の設定の M-2 が出せない・選べた期が無いときは終了コード 3、凍結値が合わなければ 2。全候補の期別系列を JSON に残す（上位 20 件に限らない）。どの実行も `tuning_dry_run`・`tuning_objective_only` の内側＝本番の探索の結果・周回の状態・μ̂ を変えない。12 月の探索の周回の反映後に日中枠（`measure:selection-optimism`・並走に敏感・窓を 1 件で使う）で単独に回す。結果は既定 `scripts/.cache/selection_optimism.json`

種別: 検証（計測） ／ 依存先: scripts/oof_portfolio_replay.py（`predictions_with_params`・`run_replays(extra_m2=…)`）、plugins/tuning.py、scripts/ensemble_base_bakeoff.py、scripts/run_daytime.py、tuning_cycle.py、scripts/prereg.py ／ テスト: tests/test_selection_optimism.py

## `scripts/measure_buy_lead_m2.py`

**買いを合算（M-6 と M-2 の上位 10 社の和集合・ADR-0078 の C）から M-2 単独へ変えるかを決める**（#1380・事前登録 `docs/prereg/buy-lead-m2.md`・#1155 の `consider_m2` の続き）: `python -m scripts.measure_buy_lead_m2 --prereg docs/prereg/buy-lead-m2.md --prereg-sha <凍結値> [--source <selection_optimism.json>] [--smoke] [--allow-full-pull] [--refresh-cache] [--out <json>]`。日中枠 `measure:buy-lead-m2`（並走に敏感・単独で積む）。結果は `scripts/.cache/buy_lead_m2.json`。

- 150 候補を回し直さない。12/7 の `measure_selection_optimism` の出力が各 test 期 t に選んだ設定（`choices[t].params`＋`search.base_params`）だけを回し、各経路の test 月 m には `t <= m` の最も新しい選択の設定の予測を当てる（`assign_choices`・`splice_by_month`）。入力の JSON は事前登録 §2 の前提（凍結値は `run_daytime.JOBS["measure:selection-optimism"]` の argv から読む・head・日付・smoke・truncated）を満たさなければ終了コード 2（`check_source`）
- 運用再現は `oof_portfolio_replay.run_portfolio` に時間順に選んだ M-2 を渡す（3 経路・売りは S2・K=10・k=2・10bp）。M-2* を渡した行は同じ test 月の参考
- **照合**: 経路 +0 か月で作り直した M-2 の期別の上位10社超過を `measure_selection_optimism.compare`（12/7 と同じ行）で出し、記録と期ごとに突き合わせる（`reproduction_check`・許容 0.01）。通らなければ判定せず終了コード 2
- 判定（`decide`）: 3 経路すべてで B の最大下落が C 以下、かつ B − C の TOPIX に対する年率の超過の 3 経路平均が 0 以上なら `B`、それ以外は `C`。本番は変えない

種別: 検証（計測） ／ 依存先: scripts/oof_portfolio_replay.py（`run_portfolio`・`predictions_with_params`・`production_predictions`・`shifted_min_train`・S2）、scripts/measure_selection_optimism.py（`compare`・結果の JSON）、scripts/ensemble_base_bakeoff.py、scripts/run_daytime.py、scripts/prereg.py ／ テスト: tests/test_measure_buy_lead_m2.py

## `scripts/simple_baseline_gate.py`

**M-6・M-2 が「割安の指標の順位を足すだけ」の並べ方を上回るかを測る**（#1417・事前登録 `docs/prereg/simple-baseline.md`）: `python -m scripts.simple_baseline_gate --prereg docs/prereg/simple-baseline.md --prereg-sha <凍結値> [--source <selection_optimism.json>] [--smoke] [--allow-full-pull] [--refresh-cache] [--out <json>]`。日中枠 `measure:simple-baseline`（並走に敏感・単独で積む）。結果は `scripts/.cache/simple_baseline.json`。

- **単純な基準線の定義の唯一の源は `baseline_scores`**（配当利回り・PBR の低さ・益利回りの期内の順位の平均）。ADR-0083 の関門・降格が言う「単純な基準線」もこれを指すので、別の式を書かない。3 指標の値は M-6 のレグが受け取った入力から読む（`capture_m6_args`）。列 `per` の中身は益利回りで、`FIN_EARNINGS_YIELD` が外れていれば向きが逆になるので止まる
- 時間順に選んだ M-2 は `measure_buy_lead_m2` と同じ作り方（12/7 の記録が選んだ設定だけを回し直す）。照合は rank-IC の**期平均**で取る（許容 0.01）。期ごとの上位 10 社超過で取ると、夜間の更新で 1 期の社が入れ替わるだけで外れる（ADR-0082）
- 判定（`decide`）: モデルごとに、rank-IC の差が EWC 検定（成分 3・ADR-0084）の片側 p < 0.10、かつ上位 10 社超過の差の平均が正なら「上積みを確認」。共通 15 期未満は判定しない。**どの結果でも本番の買い方は変えない**
- 参考: 指標 1 つずつの並べ方、モデルとの順位相関と上位 10 社の重なり、3 経路の運用再現と売買代金の帯の内訳

種別: 検証（計測） ／ 依存先: scripts/oof_portfolio_replay.py（`run_portfolio`・`replay`・`capture_m6_args`・`band_breakdown`）、scripts/measure_buy_lead_m2.py、scripts/measure_selection_optimism.py（`compare`・結果の JSON）、scripts/ensemble_base_bakeoff.py、model_stats.py、scripts/run_daytime.py、scripts/prereg.py ／ テスト: tests/test_simple_baseline_gate.py

## `scripts/sell_rule_gate.py`

**「今も買い候補の社は売らない」を、今の売りの規則と比べる**（#1419・事前登録 `docs/prereg/sell-scale.md`）: `python -m scripts.sell_rule_gate --prereg docs/prereg/sell-scale.md --prereg-sha <凍結値> [--source <selection_optimism.json>] [--smoke] [--allow-full-pull] [--refresh-cache] [--out <json>]`。日中枠 `measure:sell-rule`（並走に敏感・単独で積む）。結果は `scripts/.cache/sell_rule_gate.json`。

- 行は 6 つ（`RULES`）。U0＝画面と同じ「保有全体の S2 の下位 1/5」（基準）、U10・U20＝そこから、どちらかのモデルの上位 10・20 社に入っている社を外す（候補）。L0・L10・L20 は運用ごとに 2 社を売る形（ADR-0078 の計測・仮想運用と同じ）で参考。売り方は `oof_portfolio_replay.replay_combined` の `sell_scope`・`keep_top` で変え、再現の仕組みは書き直さない
- **判定は時間順に選んだ M-2 で行う**。本番の設定の M-2 は採点と同じ期間の答えで選んでいるので、「M-2 が高く並べる社を売らない」案に有利に働く（参考の行 `reference_m2_star` に出す）
- 食い違いの量（`conflict_stats`）: 買った当日に同じ規則で「売却」になる社の割合（判定に使う）と、売った社のうちその日も買い候補だった割合・次の入れ替えで売った割合（参考）
- 照合: L0 が `run_portfolio` の合算の行と保有・リターンまで一致すること（`wiring_check`・同じ実行の中）と、rank-IC の期平均が 12/7 の記録と 0.01 以内であること（`simple_baseline_gate.reproduction_check`）。どちらかが外れれば判定しない（終了コード 2）
- 判定（`decide`）: 食い違いが減り、対 TOPIX の年率の超過の低下（3 経路の平均）と最悪の下落の悪化がどちらも 2 ポイント以内なら採る候補。両方なら U10。**どの結果でも画面・仮想運用は変えない**

種別: 検証（計測） ／ 依存先: scripts/oof_portfolio_replay.py（`replay_combined`・`sell_picks`・`top_names`・`run_portfolio`）、scripts/measure_buy_lead_m2.py、scripts/measure_selection_optimism.py（`compare`・結果の JSON）、scripts/simple_baseline_gate.py、plugins/sell_ranking.py（`n_to_sell`）、model_stats.py、scripts/run_daytime.py、scripts/prereg.py ／ テスト: tests/test_sell_rule_gate.py・tests/test_oof_portfolio_replay.py

## `scripts/measure_live_oos.py`

**本番予測の月次の写しを、写した後に出た答えで採点する**（#1157・事前登録 `docs/prereg/live-oos.md`）: `python -m scripts.measure_live_oos --prereg docs/prereg/live-oos.md --prereg-sha <凍結値> [--today YYYY-MM-DD] [--out <json>]`。`prediction_snapshots` の全行（値は `prediction_snapshots.value_column`）を、社ごとの週次足の**写した日以前の最後の足**を起点にした 52 本先（13 本先）の終値との対数リターン（値上がりだけ・ADR-0073）で採点する。成熟（写した日 + 週数が計測した日と全社の最新の足の両方以前）していない写しは数えない。途中で上場廃止した社（`ended`）は最後の正の終値で手仕舞った答えで足す（#1195・[ADR-0075](adr/0075-delisted-rows-are-scored-only-in-the-live-check.md)。OOF の比較と学習は足さない）。主審は M-6 − M-2（写した時点の本番の設定）の上位10社超過の写し別系列の対比較で、**写した日が 2027-01-01 以降**（`JUDGE_FROM`・それより前の 3 本は分割で歪んだ表から作ったので判定に使わない・#1360）で両方に値がある写しを日付順に並べた**最初の 36 本だけ**を `model_stats.paired_ewc_significance`（成分 2＝52 週の答えが隣の 11 か月と重なるため・α 0.05・[ADR-0084](adr/0084-overlapping-oof-differences-are-tested-with-ewc.md)）に掛ける。36 本未満は `accumulating`（2030-12 ごろまで）。参考は各源自身の母集団の指標・上位層の売り側spread（`in_layer_short_side`・源ごとに単独）・上場廃止した社を外した版（`delisted_excluded`）・起点を `data_asof` にした版（μ̂ の源だけ）・13 週の版（この 2 つも上場廃止した社を足す）。守ること: **起点は写した日にそろえる**（同じ写しの同じ社はどの源でも同じ答え。`data_asof` は月次のモデルほど古く、源ごとに窓がずれる）／**値が全部空の源の写し（μ̂ 無しで写された源）はその源だけ外す**（過去の写しは書き換えない）／**判定に使う写しは最初の 36 本に固定する**（後から何度回しても同じ判定）／**DB へは書かない**（書く関数を呼ばない。週次株価は `.weekly_cache/` を通る）。凍結値が合わなければ終了コード 2、写しか週次株価が空なら 3。成熟した写しが 0 本でも 0 で終わり、その実走は事前登録の「回した」に数えない。日中枠 `measure:live-oos`（並走に敏感・数分・積むのは #1157 を再開したセッション。13 週の中間点検は 2027-01-25 以降、52 週は毎年 10 月下旬）。結果は既定 `scripts/.cache/live_oos.json`

種別: 検証（計測） ／ 依存先: prediction_snapshots.py、plugins/macro_snapshots.py（`oof_backtest`・`in_layer_short_side`・`load_weekly_prices_chunked`）、model_stats.py、scripts/measure_label_audit.py（`ENDED_MARGIN_DAYS`）、scripts/index_exposure.py（`MODEL_SOURCES`）、scripts/prereg.py ／ テスト: tests/test_live_oos.py

## `scripts/incumbent_check.py`

**買いに使っているモデル（現職）を単純な基準線と年 1 回比べる**（#1430・事前登録 `docs/prereg/incumbent-check.md`・[ADR-0086](adr/0086-incumbents-are-checked-yearly-against-the-simple-baseline.md)）: `python -m scripts.incumbent_check --prereg docs/prereg/incumbent-check.md --prereg-sha <凍結値> [--today YYYY-MM-DD] [--out <json>]`。`prediction_snapshots` の M-6・M-2 と `simple_baseline` の写しを `measure_live_oos` と同じ答え（52 週・写した日が起点）で採点し、写しごと・モデルごとに共通の社で rank-IC と上位10社超過の差を出して、年で平均する。

- 判定（`verdict`）: 写しが 10 本未満＝判定できない／両方負＝下回った年／両方正＝上回った年／それ以外＝割れた年。2 年続けて下回ったら、現職から外すかを決める Issue を起票する合図を出す（自動では何も変えない）
- 守ること: **12 月の写しの答えが出そろうまで、その年の差の数字は出さない**（`year_closed`・本数だけ出す）／**「点検の記録」の表にある年は計算し直さない**（株価の訂正で過ぎた判定を動かさない）／DB へも文書へも書かない（表へ足す行を出力し、PR で足す）／現職が入れ替わったら `INCUMBENTS` へ数え始めの年を書く（`PRODUCTION_MODELS` との一致をテストが照合）
- 終了コード: 判定する年が無くても 0、凍結値が合わなければ 2、写しか週次株価が空なら 3。日中枠 `measure:incumbent-check`（並走に敏感・見積り 5 分・積むのは毎年 12 月で最初は 2028-12＝#1383）。結果は既定 `scripts/.cache/incumbent_check.json`

種別: 検証（計測） ／ 依存先: scripts/measure_live_oos.py、prediction_snapshots.py、plugins/macro_snapshots.py（`oof_backtest`）、scripts/prereg.py ／ テスト: tests/test_incumbent_check.py

## `scripts/model_scoreboard.py`

**M-1〜M-7（M-3 を除く）と単純な基準線を、同じ社・同じ期・同じ指標で 1 回だけ並べる**（#1581・#1583・事前登録 `docs/prereg/model-scoreboard.md`・[ADR-0092](adr/0092-a-new-yardstick-reopens-every-model-once.md)）: `python -m scripts.model_scoreboard --prereg docs/prereg/model-scoreboard.md --prereg-sha <凍結値> [--smoke] [--smoke-companies N] [--out <json>]`。日中枠 `measure:model-scoreboard`（並走に敏感・単独で積む・M-7 が jax を使うので WSL2）。結果は `scripts/.cache/model_scoreboard.json`。

- **パネルは本番と同じ読み込み**（`load_panel` → `macro_snapshots.load_data`・日付は週の最後の営業日）。中間のキャッシュ（`scripts/.cache`）は通さない。2026-12 までの計測は日付が週の月曜のパネルで測ったので、値が一致しない（#1586・[GOTCHAS.md](GOTCHAS.md)「分析・計算の実装メモ」）
- 共通域・M-1・M-6・M-4 の統合予測は M-4 の 1 回の実行から取る（`stacked_predictions` は同じ関数で作り直し、その回の M-4 自身の rank-IC と一致しなければ止まる）。M-2・M-5・M-7 は単体の手続きのまま回して test 月だけをそろえる（`oof_portfolio_replay.oof_rows_with_params`）。**M-4 の中で回る M-2 は使わない**——検証の取り方と単調制約が本番の M-2 と違い、M-5 と公平に比べられない
- 判定（`decide`）: rank-IC と上位10社超過の**両方**の期平均で、単純な基準線と M-6 の**両方**を上回れば「再挑戦してよい」。検定はしない（強さは ADR-0083 の関門で見る）。EWC の p は参考
- 予測が全社で同じ期は 0 と数える（#1421）。M-6 は規模の中立化の前の予測で見る（`capture_flat_m6`）
- 守ること: **モデルの失敗・期の欠け・共通域の行の 1% を超える減少・実現リターンの食い違いは、判定せず終了コード 3**（`check_inputs`）。**`--smoke` は成績を画面にも JSON にも出さない**（`smoke_payload`・出力は `model_scoreboard_smoke.json`）——測る前に成績を見ると、事前登録の意味が無くなる
- 週次株価を 2 回読む（全モデル共通のパネルと、M-7 の出来高つきの系列）ので、読み取りが 300 万行を超える。日中枠は `run_daytime.ps1` が `FINAPP_EGRESS_ENFORCE=0` を立てるので通るが、**手で起動すると `EgressBudgetExceeded` で M-7 が止まる**（終了コード 3）。手で回すなら同じ環境変数を立てる（接続先はローカルに限る）

種別: 検証（計測） ／ 依存先: scripts/ensemble_base_bakeoff.py（`_run_config`）、scripts/oof_portfolio_replay.py（`oof_rows_with_params`・`production_predictions`・`capture_m6_args`）、scripts/simple_baseline_gate.py（`baseline_scores`）、scripts/measure_selection_optimism.py（`compare`）、scripts/momentum_gate.py（`flat_prediction_periods`）、model_stats.py、scripts/prereg.py ／ テスト: tests/test_model_scoreboard.py

## `scripts/measure_transformer.py`

事前登録 `docs/prereg/m7-transformer.md` の計測（#1316）。M-7 を M-6・M-2（スキーマ既定）と比べ、値動きの系列の上乗せを測る。日中枠 `measure:m7-transformer`（単独で積む・WSL2 で起動し `deps_smoke_wsl` つき・ADR-0080）。結果は `scripts/.cache/m7_transformer.json`。2026-11-30 の実走（55.3 分）の判定は keep_as_comparison（据え置き）で、数値は事前登録の追記節「結果」にある。この回の出力の `head_sha` は未コミットの変更が無いのに `+dirty` だった（WSL の git が Git for Windows のシステム設定の `core.autocrlf=true` を読まず、改行の違いを変更と数えた。#1343 で `wsl_env()` が設定を渡すように直した）。

- 主審は `model_comparison.run_comparison(only_models=[macro_gbdt, macro_enet, macro_transformer])` の `significance_matrix` を**そのまま読む**（3 組の Bonferroni・再計算しない＝ADR-0041）。対照は系列なしの M-7（`use_sequence=False`）との rank-IC の差（`paired_ic_significance`・α 0.05）。参考は上位10社超過の差（検定しない）・各モデルの要約・種 43／44 の M-7 の rank-IC
- 比較の外の採点（系列なし・別の種）は `model_comparison.score_once`（比較の行と同じ objective_only・dry_run・display_scoring）で行い、1 つの `shared_snapshot_cache` で共有する（`run_comparison` は自分のキャッシュを持つので、パネルは合わせて 2 回作る）
- 判定は `prereg_decision`（§4 を機械的に・M-7 が M-6 に有意に勝ち M-2 に有意に負けない＝昇格を検討／両方に有意に負ける＝退役／それ以外＝据え置き）。昇格でも系列の上乗せが有意でなければ `note` を付ける
- 守ること: 凍結値の不一致は重い計算の前に終了コード 2（`prereg.stamp_from_args`）。採点できない行や、OOF の期数・行数が 4 行（M-2・M-6・M-7・系列なし）でそろわなければ終了コード 3 で判定しない（`check_alignment`）。日中キューの `--prereg-sha` は追記節の凍結値と一致する（テストが照合）

種別: 検証（計測） ／ 依存先: model_comparison.py（`run_comparison`・`score_once`）、model_stats.py（`paired_ic_significance`）、plugins/macro_transformer.py、plugins/tuning.py（`seed_override`）、scripts/prereg.py ／ テスト: tests/test_measure_transformer.py

## `scripts/measure_stale_macro_impact.py`

**FRED が止まっていた入力と今の入力で、各月末の M-6 / M-2 の上位10社がどれだけ入れ替わっていたかを測る**（#1334・#1338・親 #1333・発端 #1331）: `python -m scripts.measure_stale_macro_impact [--model macro_enet|macro_gbdt] [--before <控えの CSV>] [--months 2026-08,...] [--top-k 10] [--inputs-only]`。各月末について、株価を月末までで切った入力でモデルを 2 回回す。now は今の DB、stale はマクロの読み込み結果のうち FRED の系列（`collector_macro.FRED_SERIES`）だけを控えの CSV（#1331 の取り直しの前の `macro_data`）の値に置き換えたもの。出すのは上位の入れ替わり数・上位の和集合と全社の順位相関（Spearman）・全社に共通の期待リターンのずれ（中央値）・入れ替わった社の順位と μ̂。

- **設定は本番と同じ**: M-6（`macro_enet`・既定）は `params_schema()` の既定（本番も既定）。M-2（`macro_gbdt`）は探索の 1 位（`plugin_tuned_params`）を `model_comparison._production_config` で読む（射影込み・書き写さない）。**M-2 の本番の設定が無ければ既定へ倒れずに終了コード 3**（既定の M-2 は本番の M-2 ではない）。表は最新の 1 行だけなので、過去の月末にも今の本番の設定を使い、`tuned_at`・`panel_changed` を結果に残す。どちらを本番の設定で回すかは `model_comparison.PRODUCTION_VARIANTS` に従う
- **M-6 では順位がほぼ動かない見込み**: 線形で、マクロは同じ日付なら全社に同じ定数として足される。動くのは過去の値の改定による係数と、最終週の日付が違う社だけ。M-2（木のモデル・本番で実際に買っている側）はマクロと財務の組み合わせで枝が分かれるので、順位が動きうる
- 守ること: **差し替えは `load_data` / `preload_macro` だけ**（モデルの本体に手を入れない・回すたびに元へ戻す）／**各回を `tuning_dry_run()` の内側で回し、`shared_snapshot_cache()` は使わない**（その内側では条件を変えても前の読み込み結果が返りうる）／**最初の月だけ now を 2 回回す対照**を置き、動けば終了コード 2（結論を読めない）／控えの CSV が無い・FRED の行が無い・月の指定が違うときは DB を読む前に終了コード 3（控えは作り直せない 1 本だけ）
- 財務・時価総額（規模の中立化）・「今買えるか」は今の DB を両条件で共有する（月末へ戻せないが、条件の差にはほぼ効かない）。マクロの公表の遅れは収集の時点で `trade_date` を公表日へずらしてある
- `--inputs-only` はモデルを回さず、本番の設定が読めるか（`tuned_at`）と、FRED の各系列の控えと今の DB の最終日、各月末までで値が食い違う点の数を出す（読み取りだけ・1〜2 分）。重い計算の前に入力を確かめる
- 日中枠 `measure:stale-macro-impact`（M-6・実測 73.1 分）と `measure:stale-macro-impact-m2`（M-2・実測 48.7 分・いずれも 2026-12-04）。どちらも並走に敏感・4 か月 × 2 条件＋対照・積むのは親 #1333。結果は `scripts/.cache/stale_macro_impact_<モデル>_<YYYYMMDD>.json`（控えの sha256・モデルの設定を含む）

種別: 検証（計測） ／ 依存先: plugins/macro_enet.py、plugins/macro_gbdt.py、model_comparison.py（`_production_config`・`PRODUCTION_VARIANTS`）、plugins/macro_snapshots.py（`load_data`・`preload_macro`・`_macro_from_cache`）、plugins/__init__.py（`execute_plugin`）、collector_macro.py（`FRED_SERIES`）、database.py（`tuning_dry_run`） ／ テスト: tests/test_measure_stale_macro_impact.py

## `scripts/refresh_producer.py`

夜間に回さない producer を 1 つ既定パラメータで回し、今回の保存を確かめる CLI（#1317）。日中枠 `model:macro_transformer` が呼ぶ。

- `nightly_scores.run_models` を共有する（`shared_snapshot_cache`・`VERIFIERS`・`failed_labels` を書き写さない）。**予測の写し（`snapshot_predictions`）はしない**——写しは暦を持つ本番の源だけのもの
- 回せるのは `VERIFIERS` があり `NIGHTLY_MODELS` に無いモデルだけ（夜間のモデルは写しを飛ばすので拒む・終了コード 2）。失敗は終了コード 1
- 名前を `run_` で始めないのは、`scripts/run_*.py` が定期バッチとして `batch_freshness.WATCHED` の照合対象になるため（これは暦を持たない）

種別: ユーティリティ ／ 依存先: nightly_scores.py、database.py ／ テスト: tests/test_refresh_producer.py

## `scripts/experiment_pooled_rhat.py`

r_hat プール仮説の read-only 実験（Issue #341）。`experiment-pooled-rhat.yml` から workflow_dispatch 起動・本番DB非書込

種別: 検証（実験） ／ 依存先: macro_beta_inference.py

## `scripts/bench_macro_beta.py`

`macro_beta` の所要を段階別に測る計測ハーネス（Issue #512「ローカルが GHA の6.4倍以上遅い」の切り分け）。`--mode synth` は**決定的な合成パネル**（seed 固定）で DB を一切触らず、ローカルと GHA で同一データ・同一事後幾何になる＝A/B の比が規模やデータ世代で汚れない。`--mode real` は本番パネルを間引いて本番幾何の steps/draw を測りフル規模へ外挿する。`draws` を2点振って**固定費（コンパイル＋warmup）と 1 draw の限界費**を分離し、`sample_stats` から leapfrog 歩数・max treedepth 到達率・発散を取る。**計測前に probe を1本流す**のが要点＝JAX はコンパイル済みカーネルを使い回すため、probe 無しだと2点目が速くなり傾きが負に出る（実測）。環境指紋（jax 版・デバイス数・x64・`pytensor.cxx`・`XLA_FLAGS`）を JSONL へ残す。**#540 で統計効率も測る**: `--max-tree-depth`（`8` / `8,10`＝warmup だけ切る）で軌道長を振り、`beta` の ESS_bulk（min/p10/median）と r_hat を**生値**で取る（`beta` は #541 で posterior に載らないため自由 RV から再構成＝本番ゲートと同じ量）。主指標は **ESS/leapfrog 歩**＝時間を含まないのでローカルの時間帯ドリフト（2.4倍）に汚されない。`--panel-stamp` で real パネルの世代を固定できる（日を跨ぐ格子で全セルへ同一パネルを見せる）。**#600 で極値の位置も出す**: `ess_bulk_argmin` / `r_hat_argmax` が「その値を出している母数」（変数名・銘柄・因子・EDINET コード）を持つ——`alpha` か `beta` かで対策が変わるのに、値だけでは分からず本番を6.7時間回し直す羽目になっていた。位置の解決は `macro_beta_inference.locate_extreme` を本番と共有する。**#664 で `--panel-seed` を分けた**: 合成パネルの生成・real の間引きに使う seed で、未指定なら `--seed` と同じ（既存の使い方は不変）。本番の run 間差は「同じデータで chain の乱数だけが違う」2回の差なので、それに対応する反復（パネル固定・sampler seed だけ振る）を作るために要る

種別: 検証（計測） ／ 依存先: macro_beta_inference.py, scripts/experiment_pooled_rhat.py, scripts/_cache.py

## `scripts/bench_macro_beta_report.py`

`bench_macro_beta.py` が吐いた JSONL（ローカル実行と GHA アーティファクトの両方）を1枚の表へ畳む。ビューは2つ: `--view cost`（既定・#512）は**総 leapfrog 歩数に対する回帰**で 1歩の実費を出し観測1件あたりへ正規化する＝銘柄数・tune・チェーン数が違う run を横に並べられる（`--draws` 2点以上が要る）。`--view ess`（#540）は軌道長の格子を統計効率で並べる（`ESS/1e6step` が主指標・`ESS/sec` が従指標）。`--view scale`（#664）は収束ゲートの量（変数別 `r_hat` p99）を銘柄数に対して並べ、銘柄数ごとの seed 間の幅（本番の run 間差 0.0146 と並べる）と `p99 ~ ln(n_stock)` の傾き・95%CI を出す。**判定規則は事前固定**（CI が 0 をまたげば NOT DETECTED・下端が正なら INCREASING）で、発散した run は傾きから外して印を付ける（`macro_beta_gate_history` と同じ扱い）。`mu_universe` は規模に依らず12個なので対照になる（そこに傾きが出れば順序統計ではなく事後幾何の変化）。条件（tune・draws・軌道長等）の違う record は別の節にして1本の傾きへ混ぜない。合否は `mb.gate_verdict` を import（書き写さない）。**表の実装はここ1箇所**＝`grid_macro_beta.py --report-only` もここへ委譲する

種別: 検証（計測） ／ 依存先: scripts/bench_macro_beta.py

## `scripts/grid_macro_beta.py`

NUTS 軌道長（`max_tree_depth`）× `target_accept` の格子ドライバ（Issue #540）。**1セル1プロセス**で `bench_macro_beta` を subprocess 起動し、**安い順**に回して JSONL へ追記する（途中で kill されてもそこまでが残る／JAX 状態がセル間で混ざらない／窓が切れたとき失うのは高いセルだけ）。全セルへ**同一の `--panel-stamp`** を配り、`--probe-draws 0`（1点測定に probe は不要で warmup 1本ぶんの純損）。`--dry-run` でセル一覧と所要見積り、`--report-only` で生値の表。**測定をアドホックなスクリプトで終わらせない**ための実体（ADR-0041 と同じ作法）。**#664 で銘柄数 × seed の軸を足した**: `--n-stock` / `--seed` は複数値を取り（ラベルには振った軸だけを付ける＝1値なら従来ラベルのまま）、`--panel-seed` で全セルのパネルを固定する。**締切の手前で畳む**＝日中枠が渡す `FINAPP_STEP_DEADLINE_UTC`（`hyperparameter_search.resolve_deadline` を再利用）に、見積り ×1.25 ＋2分が入らないセルは始めない（bench は完走して初めて JSONL を書くので、殺されたセルは何も残らない）。1セルも回せずに残りがある回は exit 3（毎日何も進まないのに成功、にしない）。**`--resume` は JSONL の record の条件で照合する**（ラベルではない・ESS の無い record は済みにしない）ので、積み直せば続きから回り、全セル済みなら即 exit 0。所要見積りは同じ銘柄数の実測があればその最大値、無ければ `(n/250)^1.6` の見積りに実測で較正した倍率を掛ける。`--view scale` で規模の表。日中枠の `bench:wsl-parity` がこの形で回す

種別: 検証（計測） ／ 依存先: scripts/bench_macro_beta.py, scripts/bench_macro_beta_report.py, hyperparameter_search.py

## `scripts/macro_beta_gate_history.py`

収束ゲートの余裕を **run 横断**で読む読み取り専用 CLI（Issue #612）。`macro_beta_meta.hyperparams.diagnostics.by_param` を古い順に並べ、変数別の `r_hat` p99・閾値までの余裕・`gate_verdict` の合否・`n_stock`・`n_divergences` を表へ出す。**判定は `macro_beta_inference` の `gate_values` / `gate_verdict` / `MONTHLY_RHAT_THRESHOLD` / `PERSIST_MARGIN_WARN` を import して共有**し、p99 の比較を書き写さない（本番と別基準の表を見ても設定を選べない＝#613 と同じ作法）。**`n_divergences > 0` の run と `by_param` を持たない旧 run には印を付ける**——前者を余裕の推移へ混ぜると「規模とともに縮んでいる」と誤読し（2026-09-07 の並走回は発散344回で `alpha` の p99 が 1.1843 まで悪化したが、並走を止めたら 0 に戻った）、後者は `r_hat_max` が#356 の丸め値なので生値と並べられない。集計は純関数 `summarize_runs` に切り出してテスト可能にし、出力は **ASCII の区切りだけ**（cp932 の標準出力でリダイレクト時に落ちないため）。**余裕の推移を溜める手段が無かったため、#612 では健全な2点を比べるだけで毎回 DB を手で引き直していた**

種別: 検証（計測） ／ 依存先: macro_beta_inference.py, database.py (macro_beta_meta), scripts/_textwidth.py

## `scripts/index_exposure.py`

露出τ（#1006・親 #1001）: 本番予測の上位・下位に TOPIX 移行措置・新規採用の銘柄がどれだけ並ぶかを、モデル（M-1 / M-2 / M-3 / M-6 / gap / 推奨プリセット）ごとに母集団比率と比べる読み取り専用 CLI。`python -m scripts.index_exposure [--asof YYYY-MM-DD] [--snapshot-date YYYY-MM-DD] [--out <json>] [--lists-dir <.index_lists>]`。群は指数イベント台帳の `group_labels`（transition / new_add / other / unknown）、モデルの予測は `prediction_snapshots.read_source`（`--snapshot-date` なら積んだ写しの表）、プリセットは `plugins.recommend.score_candidates`（画面と同じ候補の条件と採点・全社）。出すのは群の件数・上位／下位 5 分位の占有率と対比（lift）・平均順位分位（1 に近いほど上位）。守ること: **最初に重なりの件数を出し、移行措置がどの母集団にも入らなければ終了コード 2**（黙って空の表を出さない）／**台帳が使えなければ終了コード 2**／**群の日は `on` と `known_at` に同じ日を使う**（先読みしない）／**DB へは書かない**（バックアップを一時スキーマへ復元する経路は作らず、過去の予測は `prediction_snapshots` から読む）／**夜間には入れない**（ADR-0061 決定1・手で回す）。事前登録では記述（§6.3）で、採否の根拠にしない。実測（2026-10-21・現行値）: 移行措置 681 社のうち M-2 / M-6 の母集団に 623 社。M-6 は上位 5 分位の 27.2% が移行措置（母集団比 19.7%）、所要は数十秒

種別: 検証（計測） ／ 依存先: index_events.py、prediction_snapshots.py、plugins/recommend.py（`score_candidates`）、database.py（`tradable_filters`）

## `scripts/measure_index_event.py`

指数イベントのイベントスタディ（2022 前例＝TOPIX の段階的ウエイト低減 493 社・#1031・親 #1008 → #1001）を、事前登録 `docs/prereg/index-event-2026.md`（#1007）どおりに測る CLI。段は事前登録の開封の順序で分ける: `python -m scripts.measure_index_event stage-a --prereg docs/prereg/index-event-2026.md --prereg-sha <凍結値> [--out <json>] [--pairs-out <json>] [--lists-dir <.index_lists>]`。`stage-b`（開封・#1032）は、事象窓の CAR と I・R・κ・δ̂・CAR_post・ρ、E族の確証（E1・E2・E4・Holm）、I・δ̂・κ・ρ の 90% CI（I は 2026 群の予測帯の材料・#1062。窓の種類ごとの平均と残差に分けた残差の定常ブートストラップ・2,000 回）、生存バイアス（検定の窓の群別の残存率・差が 5pt 超なら Lee bounds）、記述の量（公表・回間ドリフト・除外後の他の窓・2023-10 に解除された社・ラベル水準の DiD・時点再現の gap_ratio）を出す。**事前登録の追記節「stage A（盲検）の結果」が未記入なら終了コード 2**（`prereg.section_recorded`・開封の順序）。stage A の placebo が名目を外れたら E1 は経験 pへ切り替え、E4 は確証から外す。`m-family`（M 族・§6.2・#1009）は、`momentum_gate --size-neutral` の OOF の CSV（M-2 は raw・M-6 は size_neutral）と stage A のマッチ対から、期ごとの処置群と対照の placement bias の差 d_t を E_t（ラベル窓に入る低減の回数 ÷ 4）と P_t（窓のうち除外より後の割合）へ回帰し、規模十分位 × 流動性三分位 × 17 業種で層別に引いて全期で固定した擬似処置群の順列（1,000 回・seed 0）で b・c の p を出す（Bonferroni 各 0.0125・Newey-West lag 3 の p は併記だけ・2021 年の期は記述だけ）。マッチ対の凍結値が `--prereg-sha` と違えば終了コード 2。確証の検定なので事前登録の方針（#1033）が決まる前に回さない。部品は `index_event_study.py`（純関数）で、stage A は暦（D_m・P_m・w_m）・対照（C1＝data_j の規模区分 '-'・内国株式・台帳外／C2＝2026-10 の継続銘柄から 2022 の群を除いたもの）・マッチング（マッチ日 2022-03-31 / 2022-09-30・17 業種の完全一致・caliper 0.25SD・Mahalanobis の k=5 最近傍・復元あり）・SMD・first stage（圧力週の異常売買代金の t ≥ 3）・σ / SE(δ̂) / MDE・placebo の誤検出率・R0 を出す。守ること: **処置群の事象窓のリターンを読まない**（`stage_a` が入口で公表週以降の終値を落とす・テストは「書き換えても出力が変わらない」で固定）／**`--prereg-sha` が本文の sha256 と違えば終了コード 2**／**要約の JSON（既定 `scripts/.cache/index_event_stage_a.json`）に銘柄コードを入れない**——マッチ対は公開しない `.index_lists/derived/index_event_2022_pairs.json` へ別に書き、stage B と #1009 が読む（data_j の断面は毎月増えるので計算し直すと同じ対にならない）／**終値は学習ラベルと同じ `load_weekly_prices_chunked`、売買代金だけ対象の社と週に絞って読む**（週次ローダの SELECT へ列を足さない）／**R0 が不成立なら JSON を書いてから終了コード 3**。並走に敏感なので単独に回す。**事前期間（σ・SE(δ̂)・MDE と placebo の Ω）は 2019-07-29〜2021-02-21**——週次株価の最古の週から、主のマッチ日の 52 週リターンの窓（基準の足は最大 56 週前）より前まで。placebo は同じ期間の月末の週（最大 18 個）。事前登録を #1033 で改訂した（2014〜2018 年の週次株価が無い・E3 は記述へ・E族の確証は E1・E2・E4 の 3 本）

**`monitor`（2026 群の前向き監視・§6.3・#1061・親 #1011）**: `python -m scripts.measure_index_event monitor --cohort topix-2026-10 --prereg docs/prereg/index-event-2026.md --prereg-sha <凍結値> [--pairs <json>] [--out <json>]`。移行措置 683 社の低減ごとに、w_m + 2 の週の終値がそろった回（週次の表に w_m + 3 の週の足が入った回）だけ、Z_k = Σ_{j≤k} CAR_j[w_j − 1, w_j] ÷ Newey-West の SE を O'Brien-Fleming の境界（`model_stats.ld_obf_boundaries(8, 0.05)`・t_k = k/8 固定）と比べ、Z_k ≤ −z_k なら棄却する。未到来の回は検定に入れない。k 回目の Ω は [A* − 26 週, w_k + 2 週] から取る（遅れて回しても過去の回の Z が動かない）。`--cohort topix-2026-10-add`（新規採用 35 社）は先回りの窓（2026-08-31 の週から）と圧力窓の CAR の記述だけ。マッチングは stage A と同じ `index_event_study.match_specs` を 2026 のマッチ日（2026-03-31 / 2026-09-30）へ当て、**初回の実行で対を `.index_lists/derived/index_event_<群>_pairs.json` へ凍結し、2 回目以降は読み直す**（凍結値か群の違う対が残っていれば黙って作り直さず終了コード 2）。市場区分別の圧力窓 CAR（到来した回だけ）と露出 τ（`scripts/index_exposure.py` の 5 モデル・プリセットは入れない）を記述として併記する。結果は `scripts/.cache/index_event_monitor_<群>.json`（銘柄コードを含めない）。棄却しても終了コード 0。R0 とは独立（§6.3）なので追記節の記入を待たない。日中枠 `measure:index-event-monitor` / `measure:index-event-monitor-add`（並走に敏感・積むのは人・各回の w_m + 3 の週に入ってから。初回は 2026-11-16 の週）。**1 回目（解析期間 32 週）は、平均を引かない Ω が事象週の値そのものを含むので、雑音の無い極限でも |Z_1| = 2√(32/5.6) ≈ 4.78 で境界 5.421 に届かない**（事前登録どおり。α の消費もほぼ 0）

**予測帯・売り圧力（#1062・記述）**: `monitor` は stage B の JSON（`--stage-b`・既定 `scripts/.cache/index_event_stage_b.json`）の `ci.I`（2022 の I の 90% CI）に s を掛けた帯を 3 本出す（主 `step` = 12.5/10・`sqrt_step`・`pressure` = 売り圧力の中央値の比 2026 ÷ 2022）。stage B が無い・凍結値が違うときは帯だけ unavailable で、監視は止めない。主の帯の外（上下両側）が検定済みの回で 2 回続いたら（unavailable は数えず連続も切らない）、#1001 へ人が貼る起票文を `descriptive.issue_draft` に書く（ADR-0061・自動では起票しない）。売り圧力は時価総額 × 係数の刻み ÷ 売買代金（`turnover_sum`）の中央値で、主のマッチ日（2022-03-31 / 2026-03-31）とその前 26 週から 2022・2026 を同じ式で作る（パッシブ残高と浮動株の差は無視・ユーザー判断）。2026 の三分位はマッチ対のファイルの `pressure` に凍結し、2022 の分母は `--pairs-2022` のマッチ対から毎回作る

**グロース 250 の交絡（#1065・記述）**: `monitor` は `index_events.confounder_members("growth250-2026-10")` でグロース 250 の定期選定に当たった処置社を追加・除外に分けて数え、除いた圧力窓 CAR（`ex_all`＝両方を除く / `ex_remove`＝除外だけ除く・全体と市場区分別）を `descriptive.confound_growth250` に書く。確証の Z_k は変えない。一覧（`.index_lists/growth250-2026-10.csv`）が無ければ None で、監視は止めない

種別: 検証（計測） ／ 依存先: index_event_study.py、index_events.py、sector_gap_asof.py（`load_inputs` / `asof_records`）、plugins/macro_snapshots.py（`load_weekly_prices_chunked`）、scripts/prereg.py

## `scripts/measure_top_k_veto.py`

拒否権に使う K（上位何社で測るか）を、事前登録 `docs/prereg/top-k-veto.md`（#1044・親 #1040・ADR-0069）の規則で決める CLI: `python -m scripts.measure_top_k_veto --prereg docs/prereg/top-k-veto.md --prereg-sha <凍結値> [--from-json <model_comparison_run の --json>] [--out <json>]`。M-1・M-2・M-6 の上位K社超過リターンの期別系列（`top_k_excess_return_by_period`・#1041）ごとに平均・SE（`model_stats.bootstrap_mean_se`）・MDE＝(z₀.₉₅＋z₀.₈₀)×√2×SE を出し、**全モデルで MDE ≤ 0.5×|平均| を満たす最小の K** を返す（無ければ「該当なし」＝拒否権は導入しない）。系列は `model_comparison.run_comparison` を対象の 3 本で回して取り、**画面の並びの採点（`oof_backtest_display`・#1042）があればそれ、無ければ予想の採点**（λ>0 の M-1 / M-2 は前者、λ=0 の M-6 は後者。モデルごとの指定を書き写さない）。守ること: **規則の入力は各モデル自身の系列のぶれだけ**（モデル間の差を見ない）／**`--prereg-sha` が本文の sha256 と違えば終了コード 2**／**1 モデルでも系列がそろわなければ K を決めずに終了コード 3**（#1041 より前の結果も止める）。結果は既定 `scripts/.cache/top_k_veto.json`。並走に敏感なので単独に回し、表と K を事前登録の追記節「結果」へ書き写す。**λ の参考（`lambda_reference`・#1040）には M-2 の本番の設定の行を `macro_gbdt:production` のキーで並べる**（#1115・`run_comparison(include_production=True)`・JSON の `selection_optimism` に列挙・表示は `M-2*`）。**規則（K の選び方）は既定の行だけで判定する**（`build_table` が本番の行を先に外す＝同じ名前で既定の行を上書きしない）ので、事前登録の本文と凍結の sha は変わらない

`--series pct_rank`（#1156）は同じ規則を**上位K社の実現順位の平均**（`top_k_pct_rank_by_period`・#1159・期内 0〜1 の順位の平均で、でたらめなら 0.5）の期別系列に当てる。合否は MDE ≤ 0.5×|平均 − 0.5|（中心だけが違う）、事前登録は `docs/prereg/top-k-veto-pct-rank.md`、結果は既定 `scripts/.cache/top_k_veto_pct_rank.json`、日中枠 `measure:top-k-veto-pct-rank`。系列ごとの「読むキー・中心・事前登録の Issue・出力先」は `SERIES` の 1 か所にあり、**系列と文書の「事前登録の Issue」が食い違えば終了コード 2**（古い文書の凍結値で別の系列を測る事故を止める）。λ の参考は #1040 の規則どおり系列によらず超過リターンで出す（2026-11-06 以降は 3 モデルとも λ=0 で空）。既定の `--series excess` の動きは変わらない。2026-11-11 の実走（8.5 分）も K は該当なしで、表は事前登録の追記節「結果」にある

種別: 検証（計測） ／ 依存先: model_comparison.py、model_stats.py、scripts/prereg.py ／ テスト: tests/test_measure_top_k_veto.py

## `scripts/nightly_diag_report.py`

夜間 producer の診断値を**夜をまたいで**読む読み取り専用 CLI（#726・[ADR-0061](adr/0061-nightly-keeps-the-diagnostics-it-already-computes.md)）。`--view timeline`（既定）は追っている値（sector_ols: 業種別 α・端の業種数／macro_enet: α・l1_ratio・非ゼロ係数数・OOF rank-IC など）が**前の夜から動いた夜だけ**を出し、同時に何が変わっていたか（`code` / `code?`＝unknown か dirty / `preprocess` / `data`＝断面日か件数 / `data?`＝断面日を記録しないモデル（sector_ols）で件数が同じ夜。毎晩の株価で入力は変わるので「変わっていない」と言わない・#728）を添える。**どれも変わらずに動いた夜は `no-context-change`**＝#697 型の並び依存の候補（入力ハッシュは持たないので断定ではない）。`--view edges` は α が候補の端に張り付いた夜（下端＝罰なし同等・上端＝特徴量が効いていない、の読み方つき）、`--view sectors` は業種ごとの ridge α の推移。集計は純関数に切り出し、出力は ASCII の区切りだけ（cp932）。接続文字列は出さない

種別: 検証（計測） ／ 依存先: database.py (nightly_model_diagnostics), scripts/_textwidth.py

## `run_local.ps1`

`launch.py` を**正本（ローカル PostgreSQL）**で起動する PowerShell ショートカット。#503 で既定そのものが local になったため `FINAPP_DB_TARGET=local` の明示は冗長だが、親シェルが prod を持っていても引きずらないことを保証する。起動前にローカルDBへ疎通＋`companies` 件数と週次株価の最新週を表示し、繋がらなければランチャーを起こす前に落とす。Windows に部品を止められて繋がらないときは、DB の障害と区別して `launch.py`（自動で WSL2 へ切り替わる）を案内する（#1602）。`FINAPP_EGRESS_ENFORCE=0` / `FINAPP_EGRESS_LEDGER=0` も併せて立てる（ローカル読取は Egress を消費しないため）。`-Console` でランチャー無しの uvicorn 直起動。本番・CI からは未参照

種別: ユーティリティ ／ 依存先: launch.py, uvicorn

## `scripts/run_nightly.py`

**ローカル夜間バッチの実体**（#503 Phase 2・ADR-0038。骨格は `scripts/batch_common.py` と共有）。`_pipeline_incremental.py`（XBRL 差分＋マクロ＋市場データ）→ `scripts/check_macro_health.py --require-keys`（マクロ鮮度ゲート・API キーの抜けも不良に数える・#876/#1331）→ `nightly_scores.py` の順に回す。**ステップ間で止めない**（収集が落ちてもスコア更新は走り、両方の結果がログに残る。鮮度切れの夜も同じ）。実行のたび `app_settings` の `nightly_last_run` / `nightly_last_success` へ足跡を書き、失敗は `gh issue create` で起票する（同じタイトルの open Issue があれば追記・#885。**通知・記録の失敗はバッチを落とさない**）。鮮度切れの夜は `nightly_last_success` が進まないが、watchdog と `/api/morning` の判定は `nightly_last_run` だけを見るので「走っていない」とは出ない（ADR-0042 の決定2）。収集の入口が `collector.py --incremental` ではないのが要点＝あちらは株価を1バイトも更新しない。`WINDOW_MIN`(360分) と `BUDGET_MIN`（pipeline 240 / macro_health 10 / scores 60）を持つ（#530・ADR-0040）

種別: ユーティリティ ／ 依存先: _pipeline_incremental.py, scripts/check_macro_health.py, nightly_scores.py, database

## `run_nightly.ps1`

`scripts/run_nightly.py` の薄い起動口（Windows タスクスケジューラから呼ばれる）。実体を Python に置いているのは、PowerShell の「BOM 無しは cp932 扱い」「`python -c` のダブルクォートが native exe 引数で剥がれる」という実行するまで出ない罠を避けるため。`-DryRun` / `-Steps` / `-NoIssue`

種別: ユーティリティ ／ 依存先: scripts/run_nightly.py

## `scripts/install_nightly_task.ps1`

夜間バッチをタスクスケジューラへ登録する（毎日 JST 17:20・`StartWhenAvailable` で停止していた日は次回起動時に追いつく・窓6時間・上限は窓＋門の待ち1時間＝7時間（`-Hours`）・ADR-0090）。手順を人の記憶に置かないための再現用。`-Unregister` で削除。**`LogonType S4U`**（#515）＝既定の InteractiveToken は対話コンソールの CTRL_C 相当に巻き込まれ `0xC000013A` で即死しうる。登録には昇格が要り、登録後は `Export-ScheduledTask` で実物を読み戻して検証する（cmdlet は失敗しても非終了エラーで返す＝確認しないと「登録しました」と嘘をつく）

種別: ユーティリティ ／ 依存先: run_nightly.ps1

## `scripts/check_batch_freshness.py`

**バッチ鮮度 watchdog**（`python -m scripts.check_batch_freshness`・#515 手順3・[ADR-0042](adr/0042-batch-footprints-need-a-reader.md)）。判定ロジック（`Watched` / `WATCHED` / `collect`）は `batch_freshness.py` にあり `/api/morning` と共有する（#561）。ここが持つのは起票・CLI・ログ。exit 0/2/3（3＝検出したが起票できなかった、または復旧を伝えられなかった＝最も静かな故障）。

- **起票は事実ごとに別の Issue にする**: 「走っていない」（`app_settings` の `*_last_run`）／「走ったが値が書けていない」（`collect_producers()` を `problems()` へ合流・#504）／「走ったが中身がおかしい」（夜間ログの警告・#767）／「TOPIX の見直しが指数イベント台帳に未登録のまま期限を過ぎた・未確認のまま反映日を迎えた」（`batch_freshness.collect_index_reviews`・#1014）。
- **指数の見直しの期限は台帳から導く**（#1014）: `index_events.EXPECTED_REVIEWS` の公表見込み日 + `INDEX_REVIEW_GRACE_DAYS`（7日）を JST で判定し、月を定数で持たない（2027-10 は再評価だけ・2028-10 から毎年の定期入替）。登録すると `EXPECTED_REVIEWS` から消えるので、`REVIEWS` の見直しも登録の検査は ok と言い、開いた起票を閉じる。DB は読まない（DB が落ちていても言える）。登録の手順は Issue テンプレート `topix-annual-review`。原因も対処も違うので混ぜない。同一タイトルの open があればコメント追記（毎日走っても積み上がらない）。
- **閾値は `cadence + 窓` から導出する**（`run_nightly.WINDOW_MIN` / `run_monthly.WINDOW_MIN` から引く）。窓を広げれば閾値も広がり、「実行中は鳴らない」が構造的に成立する。
- **判定は `*_last_run` のみ**（`monthly_last_success` は使わない・理由は ADR-0042）。自分も監視対象に含め、**読んでから書く**（次回に自分の沈黙期間を検出できる）。
- **通知経路（`shutil.which("gh")` ＋ `gh auth status`）は健全な回にも確かめ**、レポートへ `通知経路: gh 到達可` を出す（異常時にしか `gh` を叩かないと、通知の死は一番届いてほしい回に判明する。S4U のセッション0では PATH と `hosts.yml` の解決が対話セッションと変わりうる）。**`gh auth status` の打ち切り（20秒）に当たったときだけ、120秒おいて1回だけ打ち直す**（#1136・間は #1376 で 10秒から延ばした。10秒の 30 晩で打ち直しが通った晩は 0 だった。打ち切った3晩は python の起動自体が29秒〜5分遅れていた＝PC 全体が一時的に重かった。認証失敗・PATH 不在は待っても直らないので打ち直さない）。再試行で通った晩はレポートに `gh 到達可（1回目は20秒で返らず、再試行で通った）` と残す（その晩を数えるため）。到達不能なら起票を試さず exit 3 とログにだけ痕跡を残す。
- **通知経路まで使えた晩（起票・追記・自動クローズのどれも失敗しなかった晩）だけ、成功の足跡 `watchdog_last_success` を最後に書く**（#1376・`record_success()`）。exit 3 の晩・DB を読めない晩・`--dry-run` / `--no-footprint` は書かない。翌晩の判定では watchdog の行が `unconfirmed`（`batch_freshness.status_of`）に見え、**起票はしない**（ユーザー判断 2026-12-05: 朝の画面だけに出す）。この行の題「watchdog 自身が走っていなかった」で起票すると、走っていたのに誤った題になる。`recoveries()` では「走った」と数え、その起票を閉じてよい。レポートの行には `<- 最後の実行は通知経路が使えなかった` を付ける
- **`ok` へ戻った対象の open な起票は、復旧の根拠（読んだ場所・値・判定時刻）付きで閉じる**（#635・`recoveries()` / `close_recovered()`）。1回の ok で閉じる（連続回数の状態は持たない）。候補は ok を積極的に言えた対象だけで、`problems()` の補集合にはしない（DB を読めない回は行が空なので、補集合だと全部閉じる）。
- **人の手が入った Issue は閉じない**。起票も人のコメントも同じ gh アカウントから出るので、watchdog が本文に埋めた HTML コメントの目印（`WATCHDOG_MARKER`）の有無で見分ける。目印の無い本文・コメントがあれば閉じずに復旧コメント（`RECOVERY_MARKER`）を1回だけ残す。**数えるのは自分のアカウントのコメント（`viewerDidAuthor`）だけ**（`own_comments()`）。リポジトリは PUBLIC なので、第三者のコメント1件で自動クローズを止めさせず、目印・署名の偽造で追記も抑止させない。起票の突き合わせ（`batch_common.list_open_issues`）も `--author @me` に絞る（他人が同じタイトルで先に立てた Issue を自分の起票として扱わない）。`--now` の回は閉じない（過去時刻だと stale の対象が ok に見える）／`--dry-run` は候補の列挙のみ／閉じ損ねも exit 3。
- **夜間ログの警告**（#767）: 最新の夜間ログ1本を `check_nightly_collect.warning_items()`（判定の唯一の源）で読み、`WARNING_KINDS` の**種類ごとに別タイトル**（`[ops] 夜間収集の警告: <種類>`）で起票・自動クローズする（新しい種類は新規起票として届き、長く続く種類に埋もれない）。
  - **終了行（`夜間バッチ終了`）の無いログは判定しない**（夜間がまだ走っていると偽警告になる・実測の最遅終了は 19:23 JST）
  - **閉じるのは元の値を読めた種類だけ**（行が無い＝不明を ok と読まない）
  - **警告文が前回と同じ晩は追記しない**。比べる相手は Issue 上で watchdog が最後に書いた署名（`NIGHTLY_SIGNATURE`）で、ローカルに状態は持たない（実測「解決済みなのに空」は15晩連続）
  - 夜間ログはファイルなので、DB を読めない回も判定する
- **部品を止められた晩は、DB の読み書きだけを WSL2 に頼む**（#1605・[ADR-0080](adr/0080-jax-jobs-run-in-wsl2-while-smart-app-control-stays-on.md) の 2026-12-29 の追記）。DB を開く所の失敗が `bc.blocked_by_windows()` に当たるときだけ、自分を `--read-db` で1回呼ぶ（`bc.run_in_wsl`）
  - **受け取るのは生の値だけ**（足跡の文字列・成果物の最終更新・接続先の表示名・JSON 1 行）。判定は `collect(get=…)` / `collect_producers(read=…)` の差し替え口へ渡して Windows の側で行う＝判定の式を2か所に持たない
  - 自分の足跡は WSL2 の側が**読んだ後に**書く。成功の足跡は `bc.record_footprint`。`--dry-run` / `--no-footprint` では `--no-footprint` を渡して書かせない
  - ログに `[warn] … WSL2 で回し直した` が残る（遮断の日数を数える文字列と同じ）。WSL2 でも読めなければ、両方の理由を書いて「DB を読めない」を起票する
  - 遮断以外の失敗（DB の停止など）では WSL2 を起こさない。最悪の待ち（WSL2 2回＋ gh の打ち直し＝約13分）が窓の 15 分に収まることをテストが照合する

経緯: 足跡を書く仕組みはあったが読む側が無く、2026-08-21 の欠落を丸1日誰も知らなかった（ADR-0042）。閉じるのを人に任せていた間、#634 は起票の16分後に解消したのに翌日まで open のまま残った（#635）。#765 の比率倍の株価は4か月、毎晩ログに出ながら exit 0 で誰にも届かなかった（#767）。

種別: ユーティリティ ／ 依存先: database, scripts/batch_common.py, scripts/run_nightly.py, scripts/run_monthly.py, scripts/check_nightly_collect.py

## `scripts/resolve_price_suffix.py`

**地方取引所の単独上場を Yahoo から取れるようにする一度きりの解決スクリプト**（`python -m scripts.resolve_price_suffix`・#555）。株価を1件も持たない社を `.S`（札証）/`.F`（福証）でプローブし、採用できたサフィックスを `companies.yahoo_suffix` へ永続化する。**毎晩 `.S`/`.F` も叩く方式にはしない**——取れない社 × 2サフィックス ≒ 5〜6分/晩の新しい無駄になり #475 で削った 4.2分/晩 を上回るため。採用は `exchangeName ∈ {SAP, FKA}` **かつ** `currency=JPY` **かつ出来高>0 のバーが1本以上**の AND のみ（`.F` は Frankfurt と衝突し、`377A.F`/`6461.F` は HTTP200 で254バー返すが `exchangeName=FRA`＝別会社。**件数だけ見ていると別会社の株価を書き込む**）。**バー数の下限は設けない**（低流動銘柄を落とさないため）が、**約定の証拠は要る**（2024 年に廃止済みの `1734.S` が `SAP`/`JPY`/実名＋出来高0の1本を返して誤採用され、幽霊株価が財務行へ入った・#769）。棄却は `reject_bucket` が `mismatch > empty > not_found` の優先順で畳み分ける＝「銘柄は実在するがバーが0本」（`231A.F` は `exchangeName=FKA` を返しつつ1年窓で0バー）を「Yahoo が知らない」と混ぜない。既定はドライラン・`--apply` で書込・`--backfill-weekly` で採用社だけ5年遡及（解決しただけでは daily 保持窓183日＝約26週しか付かず `z_momentum` の52週に届かない）。再開は `yahoo_suffix IS NULL` 条件だけで成立し状態ファイルを持たない。**`--reprobe` は株価を持つ解決済みの社も対象にし、確定した棄却では接尾辞を外す**（株価ゼロ限定だと解決済みの社に永久に届かず、夜間の「解決済みなのに空」が鳴り続けた。株価を持つ未解決の社は入れない＝重複上場が `.F` へ切り替わる。429・5xx 等の一時失敗の社は判定不能として触らない・#769）。**棄却理由は `companies.yahoo_probe_bucket` へ永続化する（#560）**——分類は #555 からあったが printf されて消えており「取引所は分かっているのに絞り込めない」状態だった。`--bucket` で対象をバケットへ絞れる。月次バッチ（`price_suffix` ステップ）は #560 では `--bucket empty` の数社（予算3分）だけを回していたが、#841 で窓に余裕ができたので絞らずに未解決の全バケット（2026-10-08 時点 419社・予算20分）を回す——夜間の7日に1回の再取得は `.T` しか叩かないので、Yahoo が後から札証/福証で載せ始めた社を拾えるのはここだけ。採用時はバケットを NULL へ戻す（解決済みに棄却理由が残らない）

種別: ユーティリティ ／ 依存先: collector_prices, collector_yahoo, collector_utils, database

## `scripts/fix_naive_jst_timestamps.py`

**naive `timestamp` 列に混入した JST 値を UTC へ引き直す一度きりのスクリプト**（`python -m scripts.fix_naive_jst_timestamps`・#565・[ADR-0043](adr/0043-session-settings-travel-with-the-connection.md)）。再発は `database.SESSION_FIXES`（接続時に `SET TimeZone = 'UTC'`）が止め、**ここは既存行の引き直しだけを担う**。**対象列は `Base.metadata` から導出する**（`DateTime` かつ `timezone=False`）＝一覧を書き写すと「表を足したのに直っていない」が静かに起きる（ADR-0031 と同型）。`information_schema` も引いて **metadata に無い naive 列を警告として列挙**する。**境界は仮定でなく検査**——cutoff の直前24時間に1行でも居たら `--apply` でも書かず `exit 2`（実測の空白は pre-flip 最終行 `2026-08-18 21:10:23` と post-flip 初行 `2026-08-20 19:43:32` の間の約46時間）。**更新は生 SQL**（ORM だと `financial_records.updated_at` の `onupdate` が発火して全対象行を現在時刻で潰す）。式は `(col AT TIME ZONE 'Asia/Tokyo') AT TIME ZONE 'UTC'`（セッション TZ 非依存）。冪等スタンプ `app_settings.tz_jst_backfill_applied` が2度掛け（18時間ずれる）を止め、接続先が local でなければ `SystemExit`。既定はドライラン

種別: ユーティリティ ／ 依存先: database

## `scripts/backfill_adj_factor_events.py`

**公式 `AdjFactor` のイベントを契約窓の過去2年ぶん `jquants_adj_factor_events` へ取り込む**（`python -m scripts.backfill_adj_factor_events [--dry-run] [--only ...]`・#661・ADR-0055 決定4-5）。夜間 catchup が残すのは `today-90〜today-80` の日付だけなので、それより前に窓を通り過ぎたイベントを一回きりで埋める。対象は検出器の出力から選ぶ社だけ（倍率待ちの第2経路ペアを持つ社＋翌年株数と公式を突き合わせる社＋契約窓に窓が完全に収まる第1経路の社・`choose_targets`・`--reasons awaiting,crosscheck,absence` で絞れる・`--consistency-crosscheck` で整合度照合（#751）を有効にした検出結果から選ぶ）で、1社1リクエスト＋20秒・1社ずつ書く。**イベントと一緒に、受け取った日次バーの区間を `jquants_adj_factor_coverage` へ同じ commit で追記する**（#668・決定4-8。区間は要求した期間ではなく返ったバーで決め、10 日を超える空白で切る。0 本の社は書かず報告に並べる）。**夜間バッチ（JST 17:20〜）と重ねない**（レート制限を取り合う）。ローカル正本専用。upsert なので回し直せば取りこぼしが埋まる

種別: ユーティリティ ／ 依存先: —

## `scripts/repair_splits_from_jquants.py`

**Yahoo が遡及反映しない分割で残る週次段差を、JPX 公式の裏付けを取ってから直す**（`python -m scripts.repair_splits_from_jquants`・#466）。Yahoo は `0.909091`（1:1.1）等の**無償割当を splits として持たず**価格も調整しないので、`repair_price_scale_breaks`（Yahoo 全履歴取り直し）はこの銘柄群に無効。**公式値で置き換えるだけでも駄目**——J-Quants 契約窓は2年で、対象銘柄の週次 370週のうち **253週（68%）が窓の外**にあり、窓内だけ置換すると窓境界に新しい段差ができる。したがって**窓内で実測した `AdjC / close_last` を補正比とし、窓外へ延長して掛ける**。**補正してよいかの判定だけを公式 `AdjFactor` が担う**＝比の段差はすべて公式イベント日で説明できなければならない（説明できない段差を直すのは分割の無い銘柄にニセの分割を作る行為で、M-1/M-2/M-6 へ誤った企業イベントを伝播させる）。**逆向き（イベントがあるのに段差が無い）は正常**——Yahoo が既に知っている分割は DB 側で調整済みなので比が動かない（要求すると正しい銘柄を弾く）。銘柄単位の取得は `collector_prices._jquants_fetch_code`（v2 の `code=`。**#466 本文の「日付単位の窓全走査 174分が唯一の経路」は v1 時点の記述で誤り**＝1社1リクエスト）。`volume_sum` / `turnover_sum` は触らない（`px_volz` 経由で macro 系5本の特徴量が動き昇格ゲートの再測定が要る）。更新は生 SQL で `record_prices_batch` を通さず、週次キャッシュの世代印を進める（ADR-0036）。確定の後、実際に書き換えた社だけを `update_market_data_from_history(point_in_time=True, only=…)` へ通して `financial_records` へ反映する（`finalize_apply`・#1413）。冪等スタンプ `app_settings.splits_repaired_from_jquants`（2度掛けは係数の二乗）は**社ごと**で、`--apply` は印に載る社だけを拒み、書くときは他社の記録を残して足す。Yahoo 経路（`--repair-price-breaks --persist`）が印に載る社を取り直すと公式の補正は消えるので、その経路が「公式補正消失」と報告して印から外す（#1279・印の関数は `collector_prices`）。既定はドライラン。**「直せない」を1つの箱に入れない**——`post_window_adjustment` が `AdjC / C != 1.0`（公式は窓内を遡及調整済みで返すのに `AdjFactor` の行が無い）で**エンバーゴ群**（分割が直近12週の中で起きており、普通の分割なので Yahoo 経路の担当）を分離する。実測 2026-08-29 は 17社検出 → 補正9社 / エンバーゴ6社 / 真に説明できない2社（E32779・E02086）で、**混ぜると打ち手を取り違える**（前者は12週待てば直り、後者は EDINET 等の第3のソースが要る）。**うち E02086 は後に第3のソースで株式分配型スピンオフと判明した**（#568）——公式 `AdjFactor` が持たず Yahoo だけが調整するので DB 側が正しい。`measured_ratios` は公式値を `corporate_actions.SPINOFF_ADJUSTMENTS` で DB のスケールへ換算してから比べ、同社は「乖離なし」になる（DB を公式へ寄せる向きには直さない）。**逆向き（公式だけが調整し DB が正しい）の企業イベントは直さない**（#652）——E34165 の新株予約権無償割当は公式 `AdjC` だけが理論係数 2/3 を掛け、契約窓に入ると `validate` を綺麗に通る。`corporate_actions.WITHHELD_OFFICIAL_ADJUSTMENTS` に「社＋日付の窓」で登録すると、窓の中に公式イベントがある社は `judge_company`（1社ぶんの群分けの純関数）が `validate` より前に `withheld` 群へ分け、`--apply` でも書かない（換算にしないのは日程が動くイベントで日付を誤ると誤った係数を書くため・ADR-0053 追記）。エンバーゴ群も分割とは限らないので、Yahoo 経路へ回す前に DB と Yahoo の一致を見る

種別: ユーティリティ ／ 依存先: collector_prices, database, weekly_price_cache

## `scripts/repair_consolidation_prices.py`

**Yahoo が株式併合を split として返した比率倍の株価を戻す一回性の修復**（`python -m scripts.repair_consolidation_prices [--apply]`・#765）。直す行は Issue #765 の表 D を1行ずつ書いた台帳 `FIXES`（日次18・週次4。うち日次2件は 2026-09-30 の Yahoo が返していた廃止後の幽霊バーで、DB に無ければ処理済みとして読む）に限る——取引の無い日（上場廃止日の幽霊バー）を戻すか消すかは外部の事実で決まり、値の形からは決められないため。観測した異常値は実値と比率から `float32` でビット単位まで再現できることをテストが縛る。**状態は値の完全一致ではなく単位で読む**（夜間が同じ単位のまま違う値で書き直すため）。**ドライランと適用は同じ手順**＝1トランザクションで日次を直す→触れた週を`_recompute_weeks_from_daily` で作り直す→日次が空になった保持窓内の週は週次も消す→E03530 の週次を直接直す→**確定の前に株価表を走査し直し、段差が残れば巻き戻して拒否**（exit 2）。ドライランは必ず巻き戻す。適用後に世代印（確定の後）と6社限定の point-in-time（`update_market_data_from_history(only=...)`）を回す。接続先が local でなければ `SystemExit`

種別: ユーティリティ ／ 依存先: collector_prices, database, weekly_price_cache

## `scripts/repair_registered_splits.py`

**J-Quants が行を返さない社の、登録した分割より前の株価を分割後の単位へ直す**（`python -m scripts.repair_registered_splits [--apply]`・#1254・ADR-0055 決定4-15）。直す社・日付・比は `corporate_actions.REGISTERED_SPLITS` だけから取る（段差の形から見つけない）。権利落ち日より前の日次は終値 × 係数・出来高 ÷ 係数、週次も同じ（売買代金は不変）。権利落ち日をまたぐ週は終値が既に分割後なので、日次から集計し直す（日次がそろわなければそのまま残して表示する）。**2 回掛けない**: 前後の週次の比が 1 に近ければ「処理済み」（台帳が F を入れてよいかの判定 `registered_split_price_state` と同じ関数）、権利落ち日より前の途中にも同じ大きさの段差があれば単位が混ざっているので「拒否」（exit 2）。**株価の段差が権利落ち日より前にずれている社**（Yahoo が権利落ち日の直前の数日だけを調整して返した・実例 4250）は、段差の日を `corporate_actions.REGISTERED_SPLIT_PRICE_STEPS` へ登録し、権利落ち日の代わりにその日を境目にする（判定も換算も・F と TTM の日付は権利落ち日のまま）。登録が無いまま境目の前 `PRICE_STEP_LOOKBACK_WEEKS` 週に同じ大きさの段差があれば `step_off_ex_date` で「拒否」し、台帳も F を入れない（#1451）。1:2 の分割は「単位が混ざっている」の境目が 1.41 倍と低く小型株の 1 週の急騰に掛かるので、跳ねて戻った週と確かめたものだけを `corporate_actions.REGISTERED_SPLIT_ACCEPTED_MOVES` に分割ごとに登録して判定から外す（4250 の 2024-02-02 の週）。ドライランと適用は同じ手順で、直した後に判定し直してから巻き戻す／確定する。`--apply` は確定の前に変更前の行を `.logs/registered_splits_<日時>.json` へ控え、確定の後に世代印とその社限定の point-in-time を回す。**F はここでは入れない**——株価が直ったことを台帳が見て次の夜間で入るので、17:20 より前・バッチの無い時間に回す。接続先が local でなければ `SystemExit`

種別: ユーティリティ ／ 依存先: corporate_actions, collector_prices, database, weekly_price_cache

## `scripts/refetch_financials.py`

**誤った値の入った過去の財務行を、`doc_id` から書類を取り直して上書きする**（`python -m scripts.refetch_financials`・#870）。通常の補完（`collector.py --refill-pl-bs` など）は空欄の列だけを埋めるので、「値は入っているが違う」誤りは直らない。**書き込みの規則・再開と締切・失敗の数え方は、スクリプト冒頭の説明が正本**。

1. **試運転する**（既定）。何も書かず、変わる行数・列ごとの件数・代表例（旧値 → 新値）を出す。`--edinet-code`・`--doc-id`・`--year-from`・`--year-to`・`--period-type` で絞れる
2. **人が差分を読む**
3. **`--apply` を日中キュー `refetch:financials` へ積む**（積むのは人）。全件は 1 回の窓に入らないので、`app_settings` に残した進捗から次の回が続ける。`--restart` で最初から。`measured_min=440` は所要の実測ではなく、窓を使い切る印

守ること:

- **共通骨格 `_refill_records_from_xbrl` へ乗せない**。空欄を目印に対象を選び、全件をメモリへ読む作りで、試運転・進捗・締切・列ごとの差分を持たない。足すと、既存の 4 経路すべてに触る
- **書き込みに `upsert_financial` を使わない**。会社名や業種まで書き、同じ値でも `updated_at` を進める。列の対応だけ `database.financial_columns()` を共有する
- **書類から読めて、値が違う列だけを書く**（`TestOverwriteRules`）。読めなかった列は消さない。空欄へ戻すのは、単体の値を掃除する `--clear-nonconsolidated` を付けたときだけ（`cleared_columns`・#896・`TestClearNonConsolidated`）
- **書類が名乗る期末が、行の `period_end` と違えば書かない**。別の期の書類で上書きする事故を止める
- **`cf_free_cf` は、営業CFと投資CFが両方読めたときだけ書く**。`calc_derived` は、欠けた入力を 0 とみなして必ず作る
- **会社の属性と市場データには触らない**。PER・PBR・時価総額は計算し直さず、材料が変わった社を一覧に出す。通期の行は次の夜間の収集が直す（#1429）。半期の行は直らない
- **全件が失敗したら終了コード 1**。`EDINET_MAX_CONSECUTIVE_FAILURES` 件続けて失敗しても、止めて 1 を返す（`TestFailures`）
- **ローカルの正本専用**（[ADR-0038](adr/0038-local-postgres-is-the-primary.md)）。接続先がローカルでなければ止まる

テストは `tests/test_refetch_financials.py`。会計基準の列を埋めた経緯（#859）と、2026-10-09 の試運転の実測は [SCRIPTS_REFERENCE_HISTORY.md](archive/SCRIPTS_REFERENCE_HISTORY.md#scriptsrefetch_financialspy) へ移した。

種別: ユーティリティ ／ 依存先: collector_financials, collector_interim, database

## `scripts/check_nightly_collect.py`

**夜間バッチの収集ログを晩ごとに並べて読む**（`python -m scripts.check_nightly_collect`・#556 / #620）。`.logs/nightly_*.log` だけを読み、**DB にもネットワークにも触らない**——見たい値（対象社数・`new_rows`・gap-fill 所要・Yahoo 並行度と HTTP 429/5xx・catchup の `スケール不一致で不採用`・株価鮮度 p50/p05）は全部そこに出ており、DB を引くと「今の値」しか分からず**その晩に何が起きたか**が残らない。設計上の要点は3つ。①**既定で3晩ぶん並べ、社数や所要の増減は警告にしない**——同じ逐次実装のまま夜ごとに 0.646 → 0.936 s/社と +45% 振れた前例があり（#556）、1回の実測を基準線にすると分散をロールアウトの効果と読み違える。曜日も併記する（平日 4078社に対し土曜 442社＝母数が桁で違う）。②**「0」と「不明」を混ぜない**。`スケール不一致で不採用 N行` は 0 件の晩も書き手が出す（#775）ので、**記載の無い晩は `None`（不明）**とし、表では `-` と出す（0 と読むと、選別の無い #620 以前のログまで「0件で健全」に見える）。③警告は「収集が終わっていない」「429 が非ゼロ」（5xx は数えて表に出すが単独では警告しない＝失敗した社は翌晩に社ごとの最終日から取り直され、取り直せない遅れは株価鮮度が拾う・#1121）「404 以外の 4xx が非ゼロ」「解決済みなのに空」「鮮度 level≠fresh」「Yahoo の値を新たに不採用にした社（#765・同じ基準日のまま弾き続けている既知の社だけの晩は鳴らさない）」「株価表に100倍以上の段差が残っている」「その走査の失敗」など（種類の表は `WARNING_KINDS`）。404 は上場廃止社が毎晩一定数（実測 約320件）返すので、内訳 `（うち404=N）` を引いた残りだけを拒否（401/403 等）の疑いとして警告する。内訳の無い旧書式の晩は判定しない（#556）。④**watchdog が毎晩これを呼ぶ**（#767）——以前は手で叩いたときにしか動かず、警告は誰にも届かなかった。警告は `warning_items()` が `(種類, 文)` で返し、種類の表 `WARNING_KINDS`（Issue タイトルのラベルと「ok と言うのに必要な元の値」）もここが持つ。`parse_nightly_log()` は `completed`（最後の `夜間バッチ開始` の後に `夜間バッチ終了` がある）を返し、書きかけのログを watchdog が判定しないための根拠になる。exit 0/2 **株価以外の種類も2つ持つ**: `reporting_currency`＝決算書類の通貨が登録表 `database.FOREIGN_CURRENCY_REPORTERS` と違う社（#1528・日中枠で集めた半期の分も、DB の記録を通して夜間の行に出る）／`ridge_high_edge`＝sector_ols の ridge α が上端（1000）に張り付いた業種（`nightly_scores.ridge_high_edge_log_line` が上端の無い夜も「なし」を出す・#728・ADR-0061 追記）

種別: ユーティリティ ／ 依存先: collector_utils.py, scripts/_textwidth.py

## `scripts/_textwidth.py`

端末の表示幅（`f"{s:<14}"` は文字数で数えるので全角混じりだと列が崩れる）。**East Asian Width の Ambiguous は端末依存**（cp932 コンソールで2幅・UTF-8 の Windows Terminal で1幅）なので、`display_width(s, ambiguous=1|2)` として**呼び出し側が決める**。寄せる前は `check_batch_freshness`（`"FWA"`）と `preset_ic_gate`（`"WF"`）が同じ2行を各自で持ち、**Ambiguous の扱いだけが割れていた**——列がわずかにずれるだけなので失敗としては現れない（#623 と同型）

種別: ユーティリティ ／ 依存先: —

## `scripts/_ic_report.py`

計測の道具（`*_bakeoff.py`・`*_gate.py`・`measure_*.py`）が共有する、結果の表示の部品。`fmt_sig` は対比較の検定 1 本を 1 行にし、`sign_verdict` は判定を `+` / `-` / `0` で返し、`months_between` は年月の差を返す。守ること: **区間の水準の文字は、計算に使った `sig["alpha"]` から作る**（`95%CI` と直書きしない。判定に使う α とは別の値になりうる。`tests/test_ic_report.py` が直書きを止める）／**`alpha` の無い結果は 95% とみなさず落とす**／**道具ごとに規則が違う判定の関数（`decide` など）はここへまとめない**。1 本にする前は写しが 6 本あり、`sell_mu_source_bakeoff` だけが 97.5% の区間を「95%CI」と出し、その表が事前登録の結果と ADR-0076 へ写っていた

種別: ユーティリティ ／ 依存先: model_stats.py

## `run_watchdog.ps1`

`scripts/check_batch_freshness.py` の薄い起動口（タスクスケジューラから呼ばれる）。`-WarnOnly` / `-DryRun` / `-Now`

種別: ユーティリティ ／ 依存先: scripts/check_batch_freshness.py

## `scripts/install_watchdog_task.ps1`

watchdog をタスクスケジューラへ登録する（毎日 JST 20:00・上限15分・`LogonType S4U`）。**時刻は判定に影響しない**（閾値が観測時刻に依存しない導出）ので、選ぶ基準は「その時刻に PC が点いている確率」だけ＝走らない監視は監視ではない。上限15分は 24h より十分小さいことが要点（`MultipleInstances IgnoreNew` の下では固まった1本が翌日ぶんを抑止する）。`-Unregister` で削除

種別: ユーティリティ ／ 依存先: run_watchdog.ps1

## `scripts/batch_common.py`

**ローカル駆動バッチの共通骨格**（#504）。`Step` / `Runner` / `BatchSpec` / `run_batch()` と、足跡（`app_settings`）・通知（`gh issue create`。同じタイトルの open Issue があれば `gh issue comment` で追記する・#885）・ログ綴じを持つ。open Issue の突き合わせ（`run_gh` / `list_open_issues` / `find_open_issue`）もここが唯一の源で、watchdog（`check_batch_freshness.py`）が import して使う（逆向きに import しない＝あちらは import 時に接続先を書き換える）。各バッチは cadence も中身も違うが「走らなかったことを検知する」骨格は同じなので、ここが唯一の源（コピーすると片方だけ直す事故が起きる）。`models_from_steps()` は argv から `--model` を抜き、`HEAVY_AUTOMATION` の照合に使う（列挙を二重に持たない）。

- **子の出力はログファイルへ直結する**（`stdout=fh` / `stderr=STDOUT` ＋ 子へ `PYTHONUNBUFFERED` / `PYTHONIOENCODING`・#504）。途中で kill されてもそこまでの出力がディスクに残る。`capture_output=True` で溜めていた頃は、親ごと落ちると START 行だけが残り、「順調に長い」と「死んだ」がログ上で区別できなかった。
- **待ち合わせは `Popen` ＋ `wait(timeout=HEARTBEAT_SEC)` の heartbeat 付きで、全ステップが自動で対象**（#522・スクリプト側の opt-in にしない）。刻むのは待っている親自身なので「親が生きていて子がまだ終わっていない」の証拠になるが、**heartbeat は生存を示すが進行を示さない**（進行の裏取りは CPU 時間）。
- END 行の要約はログ末尾 `TAIL_BYTES`(8KB) だけを読み、heartbeat 行は選ばない（#521。以前は全量を str へ読み直しており、直結にした意味が END 行の瞬間に消えていた）。
- `with` の外で `run` を呼んだら**走らせずに 126 を返す**（DEVNULL へ流すと出力が丸ごと消える）。閉じたハンドルの `ValueError` は `write` も `Popen` も握って exit code へ翻訳する（漏らすとステップループごと落ち、足跡も起票も走らない）。
- **ログの先頭に実行環境を刻む**（`env_lines()`・#550）: python パス（venv か否か）・cwd・DB 接続先の**表示名**・Windows のセッション ID（S4U はセッション0）・`FINAPP_*` の一覧。`--dry-run` でも出すので叩く前に接続先を確認できる。理由（接続先の食い違いは沈黙する）は [GOTCHAS.md](GOTCHAS.md)。
  - **生の接続文字列は出さない**（`db_target_info()` の表示名だけ使う。`.logs` は Issue 本文へ貼られうる）。値に機微が入りうる変数名（KEY/TOKEN/SECRET/PASSWORD/CRED）は `***` に伏せる
  - `database` の import で落ちても行を「解決できない」に替えるだけでバッチは始める（診断行のために本業を壊さない）
- **窓はステップ予算へ分割する**（#530・[ADR-0040](adr/0040-batch-window-is-split-into-step-budgets.md)）: `Step.budget_min` を超えたら `kill_tree()` がツリーごと落として `TIMEOUT_EXIT`(124) を返す（Windows は `taskkill /F /T` が必須）。窓の終わりの打ち切りは failure として現れないので、見える失敗に変えるため。`window_problem()` が Σ予算+マージン ≤ 窓 と予算漏れを検証し、CI が呼ぶ（`install_*_task.ps1` が登録する窓とも突き合わせる）。
- **heartbeat と `env_lines()` は `sysmem.format_line()` で子ツリーの常駐メモリと空き物理メモリを刻む**。メモリによる自動打ち切りは入れない（`macro_beta` の NUTS はサンプリング中に進捗行を出さず、正常な長さを誤殺する）。
- **PC の利用との重なりを各段に残す**（`OverlapMeter`・2026-12-15）: 段の開始・heartbeat・終了で `sysmem.cpu_table()` を読み、**ほかの処理が使った CPU** を区間ごとに積む。END 行の**直後**に `PC` 行（ほかの処理の平均・最大のコア数・自分・DB・WSL・空きメモリの最小）を書き、`OVERLAP_MIN_INTERVAL_SEC`(60秒) 以上の区間のどれかか段全体の平均で `OVERLAP_CORES`(1 コア) を超えたら `WARN` 行（その区間の上位の処理名）と終わりの一覧の印 `OVERLAP_MARK` を付ける。heartbeat 行にも直近の区間の「ほか」を載せる。
  - **キーボード・マウスの操作では判定しない**: バッチは S4U のセッション0で走り、操作が見えない（[GOTCHAS.md](GOTCHAS.md)）。結果と所要を変えるのは資源の取り合いなので、それを直接測る
  - 区間で見るのは、8 時間の段の平均に 10 分の重い作業が埋もれるから。60 秒未満の区間は最大の判定に使わない（数秒の揺れを拡大しない）
  - 「自分」はバッチの親とその子孫。`DB_PROCESS_NAMES`（postgres）は「ほか」から外して `DB` と出す。`WSL_VM_PROCESS_NAMES`（`vmmemWSL`）は **WSL で走る段だけ** `WSL` として外す（Windows の段にとっては、人が開いた WSL の計算もほかの処理）。WSL の段で VM が見えなければそう書く
  - **測れなくても例外を投げず、段の成否を変えない**（`_UnmeasuredMeter` が「測れない」と 1 行残す）。END 行の前に書かない（`_tail_since` が要約に拾う）
  - 印は失敗ではなく注記。**印の付いた回の所要を `measured_min` に使わない**。夜間は PC を使う時間帯なので印が付きやすい（並走に敏感な仕事ではない）
- **収束ゲートに落ちて隔離された段は、終わりの一覧に印 `QUARANTINE_MARK` を付ける**（「計算は終わったが収束の検査で不採用」・#1632）: 重なりの印だけが付くと、PC の利用が原因で落ちたと読まれる（2027-01-02）。落ちた段のログに `batch_history.QUARANTINE_LINE` があるかで決める。**exit・足跡・起票は変えない**（隔離は失敗のまま・#609）
- **予算の締切は環境変数 `FINAPP_STEP_DEADLINE_UTC` で子へ渡す**（#638・[ADR-0054](adr/0054-searches-fold-before-the-budget-instead-of-losing-everything.md)）。打ち切りは猶予ゼロなので、途中経過を残せるのは子が自分で畳んだときだけ。
  - 渡すのは**時刻であって分数ではない**（子が自分の起動時刻から数え直すと、起動の遅れぶん判定が甘くなる）
  - **予算の無いステップでは明示的に消す**（継承した古い値が残ると、無期限のはずのステップが勝手に畳み、失敗として現れない）
  - 読む側は `hyperparameter_search.resolve_deadline()`。定数名が root 側と2箇所に分かれる（root から `scripts/` を import しない）ので `tests/test_hyperparameter_search.py` が照合する
- **絶対時刻の締切 `Step.deadline_at`**（#1114）: 「前のステップが早く終わった残り」を使うステップのためのもの（分数の予算は残りの長さを表せない）。`budget_min` と併せれば早い方で切り、子へ渡す締切も同じ。**始まる時点で残りが `DEADLINE_MIN_START_MIN`(5分) 未満なら走らせずに 0 を返す**（`SKIP` 行を残す。残りを使うステップは「残りが無ければやらない」が正常で、起動して即打ち切ると失敗として起票されるため）。`window_problem()` は締切だけのステップを Σ予算に数えないので、**締切を窓の終わりより後へ置かないのは呼び出し側の責任**（日中枠は `tests/test_run_daytime.py::TestTuningCycleStep` が照合）

- **WSL2 で起動するステップ `Step.runner="wsl"`**（#1316・[ADR-0080](adr/0080-jax-jobs-run-in-wsl2-while-smart-app-control-stays-on.md)）: Smart App Control が Windows の jaxlib を止め続けたので、jax を使う仕事は WSL2（`WSL_DISTRO`）の venv（`$HOME/WSL_VENV`）で回す。`argv` は `wsl_argv()` が組む（リポジトリ直下を cwd にし、`sh -c 'exec "$HOME/.../python" "$@"'` で引数をそのまま渡す＝**Linux のユーザー名をリポジトリへ書かない**）
  - **子の環境変数は `wsl_env()`**: `TZ=Asia/Tokyo` と git の設定 `WSL_GIT_CONFIG`（`core.autocrlf=true` を `GIT_CONFIG_COUNT` / `GIT_CONFIG_KEY_n` / `GIT_CONFIG_VALUE_n` で・既存の番号の後ろへ続ける）と `PYTENSOR_FLAGS=cxx=`（PyTensor の C コンパイルを使わない＝Windows と同じ条件。WSL の Python には共有の libpython が無く C 拡張がリンクで落ちる・#1352。人が渡した値は消さない）を足し、`FINAPP_*`・`GIT_CONFIG_*`・`PYTHONUNBUFFERED`・`PYTHONIOENCODING`・`TZ`・`PYTENSOR_FLAGS` を `WSLENV` に並べる。**`WSLENV` に無い変数は Linux 側へ届かない**（締切が届かないと子が畳めない）。締切を決めた後に組む。git の設定が無いと、WSL の git は CRLF の作業ツリーを全ファイル変更と数え、`code_version` が常に `+dirty` になる（#1343）
  - **打ち切りは `kill_tree` の後に `terminate_wsl()`**（`wsl --terminate`）。`wsl.exe` を落としても Linux 側の計算は残りうる。Linux 側の全プロセス（人が開いた WSL の画面を含む）を止める
  - heartbeat のメモリは WSL のステップでは出さない（Windows 側のツリーには中継しか見えず、黙って誤る）
  - 純関数と Runner の経路は `tests/test_batch_common_wsl.py`（`wsl.exe` は差し替え）。本物の WSL での確認手順は GOTCHAS.md「ローカルバッチの実行環境」
- **部品を止められて落ちた段は WSL2 で1回だけ回し直す `Step.wsl_fallback`**（#1602・[ADR-0080](adr/0080-jax-jobs-run-in-wsl2-while-smart-app-control-stays-on.md) の 2026-12-27 の追記）: Windows の段が 0 以外で終わり、**その段が書いた範囲のログ**に遮断の文言（`jax_import_guard.block_message()`＝OS から取る）があるときだけ、同じ引数を `wsl_argv()` で組み直して回す。部品の名前では見分けない。夜間・写し・バックアップ・月次の Windows の段の全部に付く（付け忘れは `tests/test_batch_common_wsl.py` が落とす）。既定は False で、日中枠には付けない（過去の Windows の計測と比べる仕事がある）
  - 別の理由の失敗と予算切れ（124）は回し直さない。渡す予算は**残りの分だけ**で、`deadline_at` も残りの分数へ畳む（そのまま渡すと、残りが少ないとき SKIP の 0 が返り、失敗が成功に化ける）
  - **黙って成功にしない**: 1回目の END 行（exit≠0）・`[warn]` の行・終わりの一覧の印 `WSL_RERUN_MARK`（「WSL2 で回し直した」）が残る。何日 WSL2 で回ったかは、この文字列でログを数える
  - 足跡（`record_footprint`）も、`database` の import が遮断で落ちたときは WSL2 の中の同じ関数で書く（`python -m scripts.batch_common <ok|failed> <key_run> <key_success>`）。WSL2 の python を1回呼んで標準出力を受け取る `run_in_wsl()` は watchdog と共有する（#1605）。門・実行中の目印・起票（`gh`）は DB を使わないので Windows のまま。状態 md（`BATCH_STATUS.md`）だけは、その日は書き直せず `[warn]` が残る
  - 回し直した段が予算を超えると `terminate_wsl()` が走り、**WSL2 で動いている GUI（`launch.py`）も一緒に止まる**

種別: ユーティリティ ／ 依存先: database, sysmem

## `scripts/batch_gate.py`

**バッチ同士の待ち合わせの門**（[ADR-0090](adr/0090-batches-wait-at-one-gate.md)・2026-12-20）。起動時刻での振り分けに代えて、先に走っているバッチがあれば後のバッチは待ち、終わった直後に始まる。`run_batch()` が開始の前に `acquire()` を呼び、`run_daytime` はキューの `take` の前に呼ぶ（取った門は `run_batch` が再入で使い回す）。

- **排他は OS のファイルロック**（`batch_activity.LOG_DIR/batch.gate.lock`・Windows は `msvcrt.locking`、POSIX は `fcntl.flock`）。持ち主のプロセスが死ねば OS が外すので残骸にならない。ハンドルは子へ継承しない（PEP 446）。置き場所は呼ぶたびに `LOG_DIR` から解決する（テストの autouse fixture が一時フォルダへ向ける）
- **待っている間は待ち印 `.logs/<prefix>.waiting.json`** を書く（`batch_activity.WaitingMarker`・heartbeat 付き）。実行中マーカーとは別ファイルで、**`read_activity()["running"]` に数えない**（数えると `render_sync` の中止判定と譲り合って止まる）
- **順番は `PRIORITY`**（夜間 1 → 同期 2 → バックアップ 3 → 日中 4 → 月次 5・β 6・M-1 7）。自分より優先の高い待ち手がいる間はロックを取りに行かない。同時に起きたバッチが互いの待ち印を見られるよう、最初の試行の前に `SETTLE_SEC`（15秒）置く
- **夜間を守る規則**: 夜間（`PROTECTED`）以外は「今＋自分の窓 ≦ 次の `run_nightly.TRIGGER_TIME`」のときだけ始める（`eligible()`）。判定は実測ではなく窓（約束）。17:20 から `PROTECT_GRACE_MIN`（10分）は夜間以外を始めない——17:20 ちょうどに「次の夜間」が翌日へ替わり、起動して import 中の夜間（まだ待ち印が無い）を月次が追い越しうるため
- **遅れて来る夜間を待つ**（#1516）: 直近の 17:20 より後に夜間が動き出した跡（`nightly_YYYYMMDD.log` の更新時刻・`protected_seen()`）が無ければ、夜間以外は自分が門に着いてから `PROTECT_ARRIVAL_MIN`（15分）まで始めない（`arrival_hold_until()`）。17:20 に電源が落ちていて、追いつき起動がばらばらに始まる日のため。来なければそのまま始め、フォルダを読めないときは「来た」とみなす。**`run_batch` が門より先にログを開くことが前提**（`tests/test_batch_gate.py::TestLateNightly` が確かめる）
- **待ち上限は各 `run_*.py` の `WAIT_MAX_MIN`**（`BatchSpec.wait_max_min`）。超えたら見送り（`Gate.gave_up`）。`run_batch` は擬似ステップ `gate_wait`（exit 75）の失敗として足跡と起票の経路に乗せる。日中は見送りが正常な日があるので `record_footprint({})` だけで終わり、キューに触れない
- **タスクスケジューラの上限は窓＋待ち上限**。`install_*_task.ps1` の既定 `-Hours` がそれで、`tests/test_run_*.py` が照合する。watchdog の閾値も `cadence + 窓 + 待ち`（`batch_freshness.Watched.wait_min`）
- **ロックを開けないときは開けて通す（fail-open）**: 警告1行を出して待ち合わせずに走る。止めて足跡も残らないより、門の無かった頃と同じ動きの方がましだから。この回も `_HELD` に残し、離すまで取り直さない（取り直して見送ると、日中バッチが取り出した仕事を落とす・#1518）
- ログには `待機開始（<名前>）: <理由>`・`待機終了（<名前>）: N分待った`・`見送り（<名前>）: …` を書き、`batch_history` がそれを読んで画面 `/batches` に待った区間を描く。書式を変えるときは `tests/test_batch_gate.py::TestLogLinesRoundTrip` を通す
- `--dry-run` は待たずに `describe()` の判定（空き／〇〇の終了待ち／夜間に間に合わないので後で）だけを出す
- **バッチを足したら `PRIORITY` へ1行**（`tests/test_batch_gate.py::TestPriorityRegistry` が `BatchSpec` と照合する）

種別: ユーティリティ ／ 依存先: batch_activity, scripts.run_nightly（遅延 import）, batch_status（遅延 import）

## `scripts/check_heavy_imports.py`

**重い依存が実際に import できるかの smoke**（`python -m scripts.check_heavy_imports`・月次の `deps_smoke` ステップ）。numpy/scipy/pandas/sklearn/statsmodels/psycopg2 と pymc/pytensor/arviz/jax/numpyro を**1つずつ**読み、`jax.devices()` まで踏み込む。**未導入（`ModuleNotFoundError`）は skip、導入済みで import 失敗は error**——同一視すると Smart App Control のブロックが「入っていないだけ」に見えて黙って通る（`ModuleNotFoundError` は `ImportError` のサブクラスなので捕捉順が効く）。2026-09-01 の初実走で SAC が 8/21 の jaxlib 更新で入った未評価の `_ifrt_proxy.pyd` を初回ロードでブロックし `macro_beta` が exit=1／1か月ぶんの `macro_beta_loadings` が固着した。**未評価 DLL の初回ロードをここが引き受ける**ので本番ステップは通り、それでも落ちるなら数百分の予算を待たず起票される。SAC は OFF にしない（OFF の間は全部のソフトで評判の判定が外れる。2026-04 以降は ON へ戻せるので「不可逆」は理由にしない・#1371・ADR-0080）。**本番の推論と同じ条件で測るため冒頭で `jax_import_guard.install()` を呼び、拡張を代替したら `[warn ]` 行で残す（失敗に数えない・#782）**——判定の反転は CodeIntegrity ログ（約4時間で上書き）に残らず、このログが唯一の時系列になる。**`--profile base` は基盤5つと M-1・月次本体が読む子モジュールだけ（jax 系を import しないバッチ）、既定の `inference` は推論系＋`jax.devices()` まで（月次 beta・日中枠の beta / bench）**——M-1 が使わない `jaxlib/cpu/_sparse.pyd` の遮断で M-1 が失敗扱いになった（#789）。**子モジュールまで読む（#1350）**: 最上位パッケージは拡張部品をほとんど読まない（statsmodels は 1 つも読まない）ので、最上位だけでは本番が初めて読む子モジュールの部品が素通りする。**本番が import する scipy / sklearn / statsmodels の子モジュールは `BASE_IMPORTS` か `NOT_IN_BASE`（`exempt:` 理由付き＝M-1・月次が通らない部品・#789 の誤報を避ける）のどちらかに必ず載る**（`tests/test_check_heavy_imports.py::TestSubmodulesAreProbed`）。子モジュールの行の版は親パッケージの `__version__`。`BASE_IMPORTS` の statsmodels の行は、本番コードが statsmodels から import してよい許可表の唯一の源も兼ねる（`tests/test_statsmodels_imports.py`・#1348）。**`inference` は `pytensor.function` まで compile する（#1352）**: C のコンパイル（lazylinker）は import では起きず関数の compile で初めて起きるので、import だけでは 2026-12-02 の月次（WSL で C 拡張のリンクが落ちた）を素通りした。pymc が初期点に使う `FAST_COMPILE` で小さな関数を compile・実行し、行に `cxx` の値を出す（失敗の詳細は `ld` の末尾の行を1行に畳む）

- **`--profile gbdt` は日中枠の Windows の仕事の確認**（#1371）: base ＋ M-2 / M-4 / M-6 の候補が読む部品（`xgboost`・`sklearn.ensemble` / `decomposition` / `model_selection`）。2026-12-05 に SAC が numba（当時 M-2 が shap 経由で読んでいた）を止めたとき、この確認は M-2 の部品を一つも見ておらず jax 以外を全部 ok と出していた。M-2 を回すのは日中枠だけなので base（月次）には足さない（#789 の型）。`plugins/macro_gbdt.py`・`macro_ensemble.py`・`model_candidates.py` が直接 import する外部の部品は `GBDT_IMPORTS` か `NOT_IN_GBDT`（`exempt:` 理由付き）のどちらかに必ず載る（`tests/test_check_heavy_imports.py::TestGbdtCoversTheM2Files`）
- **`--pins <requirements>` で版も照合する**（#1324）: 入っている版（`importlib.metadata`）を `==` の固定値と突き合わせ、ずれ・未導入を失敗にする。`-r` の入れ子をたどり、名前は PEP 503 で正規化、版は文字列の完全一致。固定値が 1 件も取れないファイルも失敗（取り違えを「ずれ 0 件」で通さない）。**WSL の venv は Windows とは別に入れてあり、版を上げても import は通る**ので、日中枠の `deps_smoke_wsl` と `check:wsl` だけが `--pins requirements-inference.txt` を付ける（Windows の `deps_smoke`・月次には付けない）

種別: ユーティリティ ／ 依存先: jax_import_guard

## `scripts/run_monthly.py`

**ローカル月次バッチの実体**（毎月1日 JST 01:00・#504・親 #503）。次の順に1本ずつ回す:

1. `_pipeline_vacuum.py`（#290）
2. `scripts/check_heavy_imports`（#584）と、WSL2 の venv での同じ確認（`deps_smoke_wsl`・#1342）
3. `scripts/resolve_price_suffix`（全バケット・#841）
4. `recommend_factor_premia.py`
5. `scripts/refresh_producer --model macro_transformer`（**M-7 の保存済み予測の作り直し**・WSL2・`M7_STEP`・#1342）
6. `hyperparameter_search.py`（**M-1 → M-3**）

守ること:

- **vacuum は先頭固定**（ACCESS EXCLUSIVE ロックを取る）。**残りは軽い順**＝途中で打ち切られても、先に終わったものは当月分が揃う
- **ここで回さないもの**: M-2 の探索は日中枠の周回 `tune_cycle:macro_gbdt` が唯一の更新経路（#1118・ADR-0070 決定 5）。`macro_beta_loadings` の推論は `scripts/run_monthly_beta.py`（2日・#579）で、M-1 の探索はこの表を読まないので前後は問わない
- **M-1 の探索をここに置けるのは候補が 1 つの間だけ**（#1514・[ADR-0046](adr/0046-steps-that-cannot-finish-get-their-own-task.md) の追記。`tests/test_run_monthly.py` が縛る）
- **`--persist-scores` を渡すのは M-3 だけ**（M-1 の `execute` は何も保存しない・#1179）
- **探索の規模を変える引数は動かさない**（#291 の品質ゲートが別条件の値と比べることになる）
- **M-7 の名前と引数は日中枠の `model:macro_transformer` の写し**（`run_daytime` がこのモジュールを import するので逆向きに import できない）。一致は `tests/test_run_daytime.py`、予算と実測の余裕は `tests/test_run_monthly.py` が縛る。`heavy_models()` は M-7 も返す（`HEAVY_AUTOMATION` の照合先）ので、探索の引数を確かめるテストは `TUNE_MATRIX` を見る
- **予算は名前引きの表 `BUDGET_MIN` から与える**（`Step` へ直書きすると付け忘れを検出できない）。Σ が `WINDOW_MIN`（960分）に収まるかは `window_problem` が見る（#530・ADR-0040）
- **探索の予算は実測 × 1.25 以上**（#633・`TestTuneBudgetsMatchTheMeasurement`）。Σ が窓に収まるかだけでは、1本の余裕の薄さが見えない。実測の源は日中枠の `Job.measured_min` で、日中枠に居ない M-1 だけ同じテストの `MEASURED_WITHOUT_A_JOB`。締切の手前で畳む仕組み（ADR-0054）は予算を薄くしてよい理由にならない（畳んだ回は探索空間の一部しか見ていない）。パネルは毎晩伸びるので、余裕も据え置きでは足りない
- **足跡は `monthly_last_run` / `monthly_last_success`**（日次と別キー＝月次の停止が日次の成功で隠れない）

M-2 を月次で回していた頃の予算の経緯と、2026-09-01 の打ち切りの詳細は [SCRIPTS_REFERENCE_HISTORY.md](archive/SCRIPTS_REFERENCE_HISTORY.md#scriptsrun_monthlypy) へ移した。

種別: ユーティリティ ／ 依存先: scripts/batch_common.py, recommend_factor_premia, scripts/refresh_producer.py, hyperparameter_search

## `scripts/run_monthly_beta.py`

**M-1 の入力 `macro_beta_loadings` を作る専用バッチ**（毎月2日 JST 01:00・窓16h・#579）。本番規模の実測 **360分**で月次本体の予算180分に収まらず、本体の窓にも空きが無かったため切り出した。所要が縮む見込みは #600 で否定済み（軌道長のレバーは存在しなかった）。M-1 の探索（月次本体・1日）との前後は問わない（探索はこの表を読まない・#1179・#1514）。収束ゲートに落ちた run は `status=quarantined` で保全され exit は非0。`--force` は人手で精査したときだけの経路。**2026-12 から `deps_smoke`・`macro_beta` とも WSL2 で回す**（`runner=RUNNER_WSL`・確認は版の照合 `--pins bc.WSL_PINS` 付き・ユーザー判断 2026-11-30・#1323・[ADR-0080](adr/0080-jax-jobs-run-in-wsl2-while-smart-app-control-stays-on.md)）。Windows との MCMC の数値の差は**未測定のまま**移した＝11 月以前と 12 月以降で比較の土台が変わる。Windows のピークのメモリは 570MB（2026-11-02）で、WSL の上限 `memory=5GB` に収まる。**`--trial` は本番の全銘柄でモデルの案を試す経路**（#1355 / #1501・ADR-0002 の #1355 節）: 計算は `scripts.bench_macro_beta --mode real` で、引数は本番のステップから組み立てて `TRIAL_FLAGS` だけを足す（今は案が無く空＝本番と同じ設定・決定17・結果は `TRIAL_OUT`）。**予測の表・足跡・起票には触らない**（足跡を残すと「今月は済んだ」に化ける）。**門（`batch_gate`・ADR-0090）を本番と同じ窓 16h で通る**: ほかのバッチが動いていれば終わるまで待ち（最大 24h）、窓が次の夜間（毎日 17:20・土日も）までに収まらない間も待つ＝**夜間の後に始めるなら翌 01:20 までに起動する**（それより後だと翌日の夜間の後まで待ち、PC を触れない時間がまる1日ずれる・2026-12-21）。ログと実行中マーカーは本番と同じ名前を使う。抽出 1,600 回の試し実行（2026-12-20・725.9分）はゲート不合格で、本番へは入れていない（ADR-0002 の #1355 節・決定8）。業種の層を centered にする案（2026-12-22・392.2分）は合格したが、最初の本番（2027-01-02・423.1分）で `alpha` の r_hat の p99 が 1.0701 になり隔離されたので、**`--sector-centered` を外して元の置き方へ戻した**（同 決定14〜20・日中枠の `beta` も同じ引数）

種別: バッチ ／ 依存先: scripts/batch_common.py, macro_beta_inference.py

## `run_monthly.ps1`

`scripts/run_monthly.py` の薄い起動口（タスクスケジューラから呼ばれる）。`-DryRun` / `-Steps` / `-NoIssue`

種別: ユーティリティ ／ 依存先: scripts/run_monthly.py

## `scripts/install_monthly_task.ps1`

月次バッチをタスクスケジューラへ登録する（毎月1日 JST 01:00・窓16時間＝日次 17:20 までの幅・上限は窓＋門の待ち24時間＝40時間・ADR-0090）。**タスク定義 XML を直接渡す**——`New-ScheduledTaskTrigger` に `-Monthly` は無く、CIM の `MSFT_TaskMonthlyTrigger` も `schtasks` 産のトリガの渡し直しも `Register`/`Set-ScheduledTask` が "The parameter is incorrect" で弾く（実測）。しかも**非終了エラーで「登録しました」と嘘が出る**ため、登録後に `Export-ScheduledTask` で日・上限・`StartWhenAvailable` を読み直して検証する。**上限は文字列でなく時間の長さで照合する**——Windows は 24 時間以上を日を含めた形（40 時間なら `P1DT16H`）で保存し直すので、`"PT40H"` と文字列で比べると正しい登録を弾く（2026-12-21 に3本とも exit 1 になった）。**既定 `-Hours 40` は `run_monthly.WINDOW_MIN + WAIT_MAX_MIN` と CI で照合される**（#530・窓と予算はセットでしか意味を持たず、片方だけ動かしても失敗として現れない）。`-Unregister` で削除

種別: ユーティリティ ／ 依存先: run_monthly.ps1

## `run_monthly_beta.ps1`

`scripts/run_monthly_beta.py` の薄い起動口（タスクスケジューラから呼ばれる・毎月2日）。`-DryRun` / `-Steps` / `-NoIssue` / `-Force`（収束ゲートを無視して live で persist）/ `-Trial`（本番の全銘柄でモデルの案を試す・予測の表へ書かない・#1355 / #1501）。**`-Trial` はタスク経由ではなく利用者が直に起動する**ので、スタートメニューの PowerShell から叩く（アプリや IDE のターミナルの子にすると、閉じたときに一緒に止まる・#515）

種別: ユーティリティ ／ 依存先: scripts/run_monthly_beta.py

## `scripts/install_monthly_beta_task.ps1`

macro_beta 専用タスクの登録（既定 毎月2日 JST 01:00・窓16時間・上限40時間）。登録ロジックは `install_monthly_task.ps1` へ委譲し、既定値だけを持つ。**登録後に1回手動実行して足跡を入れる**（足跡が無いと watchdog が起票する）

種別: ユーティリティ ／ 依存先: scripts/install_monthly_task.ps1

## `scripts/run_backup.py`

**週次バックアップの実体**（毎週日曜 JST 17:30・夜間と同期の後に門で始まる・窓2h・#606・ADR-0090。骨格は `scripts/batch_common.py` と共有）。`scripts/backup_push.py --apply --dest storage` を子プロセスで1本回すだけだが、バッチの骨格へ乗せているのは**「走らなかったこと」を検知できる形にするため**——手で叩く CLI のままだと取り忘れも失敗も同じ「何も起きない」に見え、実効 RPO が「最後に人が思い出した日」になる（#503 で復元経路は通したのに取る側が止まっていた）。`--apply` と `--dest storage` は**両方必須**で、どちらが欠けても exit 0 で返る（ドライラン／ローカルだけ＝正本と同じディスクで一緒に失われる）ため、`tests/test_run_backup.py` が argv を固定する。`WINDOW_MIN`(120分) と `BUDGET_MIN`（push 90）は窓から導出（ADR-0040）

種別: バッチ ／ 依存先: scripts/batch_common.py, scripts/backup_push.py

## `run_backup.ps1` / `scripts/install_backup_task.ps1`

薄い起動口と、タスクスケジューラへの登録（毎週日曜 17:30・上限は窓2時間＋門の待ち8時間＝10時間・ADR-0090）。**登録ロジックを `install_monthly_task.ps1` へ委譲できない**——あちらは月次専用のタスク XML を組み立て `-Day` を 1..28 に制限しているため。週次は cmdlet で表現できる（`-Weekly -DaysOfWeek`）ので `install_nightly_task.ps1` の形を写した。nightly 側をパラメータ化して共有しないのは、あちらがトリガ種別も実行時間上限も引数に持たず、共有化が毎晩動いている本番経路の書き換えになるため。代わりに**登録後の検証4項目が nightly と同じであること**を `tests/test_run_backup.py` が照合する

種別: ユーティリティ ／ 依存先: scripts/run_backup.py

## `scripts/render_sync.py`

**Render 用の写し（Supabase の Postgres）を、ローカル正本から丸ごと入れ替える**（#1329・[ADR-0081](adr/0081-render-replica-is-replaced-nightly-from-local.md)）。**本番の Postgres へ書くのはこの1本だけ**。`python -m scripts.render_sync` はドライラン（計画と容量の見込み。Supabase はカタログだけ読む）、`--apply` で入れ替える。範囲は `REPLICA_PLAN`（ORM の全表を1行ずつ・送らない表にも理由・`tests/test_render_sync.py` が照合）で、mode は `family`（`companies` と FK で参照する4表を1文の TRUNCATE で空にしてから親→子の順に COPY）／`swap`（表ごとに TRUNCATE＋COPY を1トランザクション）／`settings`（`app_settings` の足跡のキーだけ upsert・`APP_PASSWORD` などの Render 側の行には触らない）／`skip`。

- 守ること: 書き先は `.env` の `RENDER_SYNC_DATABASE_URL` だけで、本番の `DATABASE_URL` と同じホスト・ポート・DB かつ `finapp_sync`（URL と接続後の `current_user`）でなければ止める／入れ替え後の見込みが 500MB の 90% を超える・Supabase に無い列がある・他のバッチが実行中なら1行も書かない／TRUNCATE のロック待ちは 30 秒（既定 `lock_timeout=0` のままだと Render の読み取りの後ろに無限に並ぶ）／書き出しはローカルの REPEATABLE READ の1スナップショットで全部終えてから Supabase に触る／**全表の行数とチェックサムが合ったときだけ** Supabase の `app_settings.replica_synced_at` を書く（画面の「最終同期」）／**同期自身の足跡（`render_sync_last_*`）はローカルから写さず、`replica_synced_at` と同じ時刻で直接書く**（batch_common がローカルへ書くのは同期の後なので、写すと Render には常に1回前の時刻が載り、朝の推奨に「未実行／古い」と出続ける・2026-11-29 の初回で発覚）
- **`where` で、少ない種類（源など）ごとの最新を行ごとに引き直さない**（先に1回まとめてから突き合わせる）。1種類の行が多いと行数の2乗で遅くなり、遅いだけで失敗しないので気づきにくい（会社ごとに引く `statement_disclosure` は1社の行が少なく軽い）。`prediction_snapshots`（6万行）は1回91秒かかり、照合と書き出しで2回使っていた。直して0.1秒、23表の書き出し全体で11.7秒（2026-12-27・#1606）
- 終了コード: 0 成功 / 1 入れ替えか照合の失敗 / 2 事前の確認で止めた / 3 他のバッチが実行中
- 実測（2026-11-29・使い捨てクラスタ・RLS 有効・`finapp_sync`）: 書き出し 96.5 秒（COPY の text 145.7 MiB）・流し込み 58.6 秒・照合 4.8 秒。入れ替え後 348.5 MiB、2 回目 348.8 MiB（繰り返しても膨らまない）

種別: ユーティリティ ／ 依存先: scripts/mirror_common.py, scripts/check_egress_health.py, database.py

## `scripts/run_render_sync.py`

**Render 用の写しの同期の実体**（毎日 JST 17:25・夜間の後に門で始まる・窓1h・#1329・ADR-0090。骨格は `scripts/batch_common.py` と共有）。`scripts/render_sync.py --apply` を1本回す。夜間バッチの最後のステップにしないのは、Supabase 側の失敗でローカルの `nightly_last_success` が進まなくなるから（`run_backup` を独立タスクにしたのと同じ理由）。`--apply` が無いとドライランで exit 0＝写しが更新されないことが失敗として現れないので、`tests/test_run_render_sync.py` が argv を固定する。`WINDOW_MIN`(60分) と `BUDGET_MIN`（sync 30）は窓から導出（ADR-0040）。**`render_sync` を import しない**（`batch_freshness` が API からこのモジュールを読むので、同期の本体まで本番の画面に読み込ませない・`LOG_PREFIX` はこちらが持つ）

種別: バッチ ／ 依存先: scripts/batch_common.py, scripts/render_sync.py

## `run_render_sync.ps1` / `scripts/install_render_sync_task.ps1`

薄い起動口と、タスクスケジューラへの登録（毎日 17:25・上限は窓1時間＋門の待ち8時間＝9時間・`-Daily`）。形は `install_backup_task.ps1` を写してトリガだけ差し替えた。登録後の検証4項目が nightly と同じであることは `tests/test_run_render_sync.py` が照合する。**登録は初回の手動同期で Supabase の Usage の Egress が増えないと確かめてから**（#1329）。止めるときは `-Unregister`（Supabase には最後に同期した中身が残る）

種別: ユーティリティ ／ 依存先: scripts/run_render_sync.py

## `scripts/run_daytime.py`

**平日日中の枠で重い計算をキューから窓に収まるだけ進める**（#707・[ADR-0060](adr/0060-the-daytime-window-takes-as-many-jobs-as-it-fits.md)）。平日 JST 08:00・窓8h（#618）。骨格は `scripts/batch_common.py` と共有。

**なぜ日中なのか**: 重い計算の裏で別の作業を並走させると、所要が延びて窓と予算を外れ、所要で採否を決める計測が汚れる。並走で答えが変わらない（決定的）と測れたのは WSL・合成 250 銘柄の `macro_beta` だけで、本番規模や M-2・M-3 などは測っていない（#1388）。当初は「並走で `macro_beta` の発散が 0 → 344回」を根拠にしたが、それは Windows の経路（今は使っていない）・本番規模の 1 組だけの比較で、今の経路では再現していない（[GOTCHAS](GOTCHAS.md#ローカルバッチの実行環境windowsタスクスケジューラ)・[ADR-0002](adr/0002-m1-per-stock-hierarchical-macro-beta.md)）。**キュー方式**（`app_settings.daytime_queue` に JSON 配列）にしたのは、曜日固定だと「今週はこれを先に」が効かず、都度の手動登録は積み忘れても気づけないため。

**守ること**

- **失敗しても先頭は取り除く**（戻すと同じ計算を毎日繰り返して先へ進まない）。
- **ただし、結論を出す前にプロセスごと消えた中断だけは戻す**（#639・[ADR-0054](adr/0054-searches-fold-before-the-budget-instead-of-losing-everything.md)）。見分けるのが in-flight マーカー（`app_settings.daytime_inflight`）:
  - pop の直後に `state=running` で立て、**戻り値によらず `finally` で消す**。`running` のまま残っていれば OS ごと消された証拠
  - 次の実走の冒頭で `reclaim_inflight()` が回収し、**キュー先頭へ**戻す（末尾だと数日進まない）
  - 戻すのは **1回だけ**（`MAX_REQUEUE=1`）。回数は `state=queued` のマーカーで引き継ぎ、2回目は戻さず起票して捨てる
  - **未完了の仕事を全部持つ**（`{"jobs": [...], "job": <先頭>, ...}`。`jobs` の無い古い値は `[job]` として読む＝`inflight_jobs()`）。`batch_common.Hooks.on_step_done` で1件終わるごとに縮める（成否は問わない）。回収時の重複除去は「戻す1件につき1つまで」（同名を複数積んだ回に残りまで消さない）
  - `--clear-queue` はマーカーも消す。壊れた値は無いものとして読む。マーカーは日中キュー固有なので `batch_common.py` には置かない
  - **立てたプロセスの `pid` も持つ**。`inflight_alive()` が `sysmem.process_alive`（プロセス一覧で探す＝対話セッションからセッション0のバッチも見える・名前が python か照らす）で確かめ、**まだいれば `--queue` は「実行中」と出し、見込み（`preview_queue`）は回収を当てない**。以前は日中枠の最中に見ると、走っている仕事を「結論を出す前に消えている」と出し、`[today]` にもう一度並べた（2026-12-07）。**実走の `reclaim_inflight` は生死を見ない**（pid の再利用で「生きている」と誤ると、本当に消えた仕事を戻し損ねる。実走はタスクの `IgnoreNew` で前の回と重ならない）。pid の無い古い印は「見分けられない」と出す
- **`--peek`・`--queue`・ドライランは中断の回収を見込んだ計画を出す**（#742）。回収の判断は純関数 `plan_reclaim` に置き、実走の `reclaim_inflight` はその結果を書くだけ。読み手は `apply_schedule(write=False, preview_reclaim=True)` で同じ並びを見る（以前は `--peek` が回収予定の敏感な仕事を見落とし、`-Now` が人の作業中に実走を起動した）。
- **キューが空の日は exit 0**（平日毎日走るので、起票すると鳴りっぱなしになる）。
- **Windows に `psycopg2` を止められた日は、キューに触る前に見送る**（#1605・`_blocked_note`）。ログへ `[blocked]` の行を残して exit 1。キュー・in-flight の印・暦の印は変えず、**足跡も進めない**（進めると、遮断が何日続いても watchdog が「走っていない」と言えない）。その場では起票しない（仕事はキューに残り、次の平日に続きから進む）。WSL2 では回さない（Windows で計測した値と比べる仕事があり、黙って環境を替えられない・ADR-0080）
- **引数はキューに触る前に全部解析する**（#692・`build_parser` は共通パーサにキュー操作を足した上位集合）。以前は `"--x" in args` の手書き判定のあと `bc.run_batch` の中で初めて解析していたため、`--help` や打ち間違いが `take` の後で `SystemExit` になり、先頭の仕事が exit 0 のまま黙って消えた（in-flight マーカーも `finally` で消えるので回収にも掛からない）。`--steps` の検証も `take` の前。**キュー操作は互いに排他**（2つ渡すと exit 2）。`--steps` で絞った日は生き残ったステップの仕事だけを `take` する。
- **`Job.parallel_sensitive` は「裏で作業されると困るか」**を表す——所要が延びて窓・予算や所要の計測を外す、または並走で答えが変わらないかを測っていない（WSL・250 銘柄の `macro_beta` では変わらなかった・#1388）。`beta` / `tune:*` / `gate:*` / `measure:*` / `bench:*` は True、`interim` / `disclosures` / `refetch:financials` は False。**既定値を持たせない必須フィールド**（足し忘れを `TypeError` で落とす）。分岐するのは `-Now` の手動キックだけ。
- **`JOBS` に無い名前と予算超過の仕事は `enqueue` の時点で弾く**（M-1 の探索は月次本体が回すので `JOBS` に無い・#1514）。引数は `run_monthly*.py` と同一であることをテストが照合する。
- **仕事は手で作ったキャッシュに依存させない**（#674）。`--refresh-cache` を渡し、入力を毎回ローカル DB から作り直す。書き忘れは `tests/test_run_daytime.py::TestJobsBuildTheirOwnInputs` が落とす（経緯は [GOTCHAS.md](GOTCHAS.md)）。
- **暦**（#681・[ADR-0056](adr/0056-the-daytime-queue-follows-a-calendar.md)）: 日付で決まる仕事は `SCHEDULE` が積む（`disclosures` と `interim` を、毎月16日以降の最初の実走で**キュー先頭へ1回だけ**。会社予想の日は、決算短信が届く見直しの月の 6〜9 日より後に置く＝1 日へ戻さない・#1548。判定した月は `app_settings.daytime_schedule`）。今月ぶんが入っているかは成果物の `created_at`（`h1_created_at` / `disclosure_created_at`＝`batch_freshness.PRODUCERS` と同じ読み手）で判定し、`updated_at` は使わない。測れなければ積む側へ倒す。
  - **月次系のバッチ（`MONTHLY_BATCHES`）と時間が重なる日は並走に敏感な仕事を取り出さない**（`monthly_overlap_days()` が `run_monthly*.TRIGGER_DAY/TRIGGER_TIME/WINDOW_MIN` から導出・実測の所要では判定しない）。その日は敏感でない仕事を先頭から探し、無ければ足跡だけ残す。`-Now -Force` でも見送る
  - **祝日・年末年始（`HOLIDAYS` 表・毎年足す）も敏感な仕事を見送る**（#684）。こちらは `-Now -Force` だけが当日限りの解除印で外せる
  - 判断は純関数 `plan_schedule` / `select_jobs` に置き、実走・ドライラン・`--peek`・`--queue` が共有する（見せた並びと走る並びをずらさない）
- **何件取り出すか**（#707・ADR-0060）: 守っているのは「重い計算の裏で並走させない」ことであって件数ではない（同じ窓の中で順番に回すのは並走ではない）。
  - `select_jobs` は分け前 `share(N) = JOB_BUDGET_MIN / N` に `measured_min × JOB_HEADROOM(2.0)` が全員収まる間だけ件数を伸ばす。**先頭1件は無条件**（先頭が窓に入ることは `enqueue` が保証済み）
  - **予算は窓の等分で、所要の按分ではない**（`measured_min` は件数の計画にだけ使う。按分すると ADR-0040 の「実測から逆算しない」が崩れる）。N=1 の日は窓を丸ごと渡す。件数の上限定数は置かない
  - 同じ名前は1日に2回取らない（続きから回る仕事は、わざと複数積むことがある）。`--peek` は `keys` / `total_measured_min` を足し、`sensitive` は1件でも敏感なら true
- **窓の残りで回す探索の周回**（#1114・[ADR-0070](adr/0070-search-selects-in-two-stages-for-top-k-buying.md) 決定 4・5）: キューの仕事の**後ろ**に `tune_cycle:macro_gbdt`（`hyperparameter_search.py --cycle`・argv は `JOBS["tune:macro_gbdt"]` に `--cycle` を足したもの＝固定の候補集合が月次と同じ）を 1 本だけ足す。
  - 予算は窓の等分ではなく**窓の終わり（起動時刻 + `WINDOW_MIN` − `MARGIN_MIN`）まで**（`Step.deadline_at`）。キューの仕事の予算は変わらず、早く終われば残りを全部使い、窓を使い切った日は起動しない
  - 足すかは `cycle_planned()`: 月次と重なる日・祝日は足さない（`blocked_by` と同じ規則）、今月の周回が済んでいれば足さない（`tuning_cycle.decide`）。候補集合の定義が変わったときのやり直しは子が判定する
  - **キューの仕事ではない**（積まない・取り除かない・in-flight に載せない）。中断されても周回の状態（`app_settings.tuning_cycle:macro_gbdt`）が束の続きを持ち、次の日に同じ束をその日のデータで測り直す
  - 周回が付く日は `--peek` の `sensitive` が true（`cycle` も出す）＝`-Force` の無い `-Now` では起動しない。`--queue` は周回の段と進み具合を出す
  - 測り方（勝ち抜き戦・決勝候補・周回の終わりに 1 回だけ反映）は `tuning_cycle.py` と `hyperparameter_search.run_cycle` の docstring

- **`Job.runner`**（#1316・[ADR-0080](adr/0080-jax-jobs-run-in-wsl2-while-smart-app-control-stays-on.md)）: `bc.RUNNER_WSL` の仕事は WSL2 の venv で起動する（jax を使う仕事の全部＝`measure:m7-transformer`・`model:macro_transformer`・`beta`・`bench:*` と、`check:wsl`）。`argv` は `{python}` で始め、他に `{python}` を置かない（`steps_for_many` が先頭を `bc.wsl_argv` へ差し替える）。依存の確認は `DEPS_SMOKE_WSL`（Linux 側の `check_heavy_imports`）で、Windows の仕事と並ぶ日は `DEPS_SMOKE_MIN` を 2 本で等分する（窓から引いた枠を増やさない）。**依存の確認は既定で付き、外すのは `DEPS_SMOKE_EXEMPT` に `exempt:` 理由を書いた仕事だけ**（#1371）: Windows は `deps_smoke`（`--profile gbdt`＝xgboost まで）、WSL は `deps_smoke_wsl`。探索の周回（M-2）を足す日は、キューの仕事が除外だけでも Windows の確認を置く（`steps_for_many(..., cycle=True)`）。旗を仕事ごとに立てる形（旧 `Job.needs_deps_smoke`）だと、新しい M-2 の仕事で立て忘れても失敗として現れない。除外は収集・M-3 の探索・保存済みの結果を読むだけの計測と `check:wsl`。確認が失敗しても後の仕事は走る（`run_batch` は失敗したステップの後も進む）＝止めるためではなく、原因を先頭で名指しし、未評価 DLL の初回ロードを引き受けるため。**過去の Windows の結果と比べる仕事（`beta`・`bench:*`）は本来は差を測ってから移す**が、Windows で jax が戻らず測れないまま、ユーザー判断で 2026-12 から移した（#1323・月次の macro_beta も同じ）。差は合成パネルの **`bench:wsl-parity`** で測った（Windows の記録 `.logs/bench_664_scale.jsonl` と同じ 6 セルを WSL2 で回し、`.logs/bench_1323_wsl.jsonl` へ書く。判定の条件は測る前に [ADR-0080](adr/0080-jax-jobs-run-in-wsl2-while-smart-app-control-stays-on.md) の 2026-12-02 の追記へ固定した。表は OS を区別しないので、`--inputs` には片方ずつ渡す）。2026-12-08 の結果は 6 セル中 1 セル（250 銘柄・seed 1 の `mu_universe` 1.0616）がゲートを越えたが、ユーザー判断で WSL2 を続け、12 月を新しい基準にした（ADR-0080 の 2026-12-08 の追記）。済んだセルは `--resume` が飛ばすので、回し直すなら `--out` を変える。`check:wsl` は WSL の経路そのものの確認（日中枠はセッション0・S4U で走るので、対話の画面で動いてもタスクから動くとは限らない）で、WSL・venv を作り直した後に単独で積んで `-Now` で叩く

**経緯と実測（ADR に無いもの）**

- 2026-09-09: Windows Update の再起動（12:45〜12:51 に Kernel-Power 109 が3連発・月例パッチ KB5124008 と .NET KB5126052）が `tune:macro_dlm` を 285分・255/294件で殺し、キューからも消えた（#638）。ログ末尾に `END` 行が無く、タスクの `LastTaskResult` は `0x41306`（強制終了）。`daytime_last_run` は閾値内で watchdog は起票せず、producer 監視が M-3 の成果物の60.5日固着を見ていただけだった（#639 の動機）
- 2026-09-08（初の実走）: `disclosures` 14.1分・4052件、`interim` 62.0分・新規0件（真因は #647）。`tune:macro_gbdt` は 179.4分・151候補を完走して `objective_value=0.2268`（同一パネルの champion 0.1442 から改善。`prev_objective_value=0.5068` はパネル世代が違うので比べない・[ADR-0047](adr/0047-tuning-gate-compares-on-one-panel.md)）
- 2026-09-16: `interim` 64.6分・saved=3967・failed=0（H1 の `year=2026` が 298 → 3875行）。ZIP 失敗は成功した doc_id しか `skip_existing` に残らないので回すたび繰り返し、exit=0 なので失敗として現れない（#630）

種別: バッチ ／ 依存先: scripts/batch_common.py, scripts/daytime_jobs.py, macro_beta_inference.py, hyperparameter_search.py

## `scripts/daytime_jobs.py`

**日中枠で回せる仕事の一覧**（`run_daytime.JOBS` の実体）。キュー・暦・窓・起動の仕組み（`scripts/run_daytime.py`）と分けてある（2026-12-27）。一覧は計測を足すたびに伸び、仕組みは滅多に変わらないため。

**守ること**

- **仕事を足す・消す・`measured_min` を直すのはこのファイルだけ**。読む側は今までどおり `run_daytime.JOBS` を使う（計測の道具・`batch_status.py`・テスト）
- **`run_daytime.py` を import しない**（向こうがここを読むので循環する）
- **`keep`（なぜ一覧に残すか）は既定値の無い必須欄**（#1600）。書き方は下の「一覧から外す基準」

**一覧から外す基準**（#1600）

計測を足すたびに一覧が伸び（2026-09-15 の 8 件 → 12-27 の 69 件）、結論の出た計測が残っていた。残すのは次のどれかに当てはまる仕事だけで、`Job.keep` にその理由を書く。

| `keep` の書き方 | 意味 | 外すとき |
|---|---|---|
| `regular: 理由` | 定期的に回す・壊れたときに使う | 使わなくなったとき |
| `planned: #番号 理由`（または `planned: docs/….md 理由`） | もう一度回す予定が決まっている | その Issue・予定が終わったとき（測り終えたら `until:` へ書き換える） |
| `until: 期限の日（最後に回した日 に測った・#番号か ADR）` | 測り終えた。期限は最後に回した日から `KEEP_DAYS`（30 日） | 期限を過ぎたとき |

- 30 日の根拠: 計測を回し直した間隔は、`gate:ttm`（27 日・60 日）を除いて全部 12 日以内だった（2026-09-08〜12-25 の日中枠のログ）
- 期限を過ぎた仕事は `./run_daytime.ps1 -Queue` の `[keep]` の行に出る。**CI では落とさない**（日付が変わっただけで、無関係の PR が落ちるため）。見つけたら `/tidy` か別の PR で外す
- 外すのは**一覧の行だけ**。計測の道具（`scripts/`）と記録（ADR・事前登録・Issue）は残す。外したら下の表へ 1 行足す（`TestKeepReasons` が、表の仕事が一覧に残っていないことを照合する）
- 戻し方: 外す前の `scripts/daytime_jobs.py` から該当の行を戻し、`keep` を書く（2026-12-27 に外した 33 件は `git show 2d97b01:scripts/daytime_jobs.py`）。1 回だけなら、道具を手で叩いても同じものを測れる

外した仕事（所要は最後の実測。`bench:rhat-scale` の 440 だけは「1 回で窓を使い切る」意図の値）:

| 仕事 | 最後に回した日 | 所要（分） | Issue |
|---|---|---|---|
| `bench:rhat-scale` | 2026-09-23 | 440 | #664 |
| `gate:de-exclude` | 2026-10-17 | 29.2 | #927 |
| `gate:demean` | 2026-09-20 | 8.1 | #615 |
| `gate:earnings-yield` | 2026-10-30 | 46.6 | #1082 |
| `gate:fin-drop` | 2026-11-09 | 80.4 | #1145 |
| `gate:fin-fill` | 2026-10-17 | 36.5 | #950 |
| `gate:fin-nan` | 2026-10-17 | 50.6 | #916 |
| `gate:inner-cv-purge` | 2026-10-17 | 13.6 | #968 |
| `gate:inner-cv-score` | 2026-11-05 | 15.8 | #1116 |
| `gate:interactions` | 2026-09-15 | 6.9 | #615 |
| `gate:macro` | 2026-09-20 | 5.4 | #615 |
| `gate:macro-m6` | 2026-10-06 | 7.8 | #809 |
| `gate:max-features` | 2026-09-18 | 20.1 | #615 |
| `gate:risk-axis` | 2026-10-07 | 1.9 | #815 |
| `gate:risk-axis-m2` | 2026-10-16 | 8 | #814 |
| `gate:risk-axis-m2-mu` | 2026-10-16 | 7.9 | #816 |
| `gate:risk-axis-m6` | 2026-10-05 | 6.6 | #808 |
| `gate:subsample` | 2026-10-18（手で） | 16.7 | #987 |
| `gate:valid-split` | 2026-10-17 | 15 | #969 |
| `measure:de-exclusion` | 2026-10-13 | 3.6 | #941 |
| `measure:delisting-redesign` | 2026-11-17 | 13.3 | #1197 |
| `measure:in-layer-sell` | 2026-10-30 | 11.8 | #1043 |
| `measure:index-event-a` | 2026-10-23 | 10 | #1031 |
| `measure:index-event-b` | 2026-10-29 | 15 | #1032 |
| `measure:index-event-m` | 2026-10-30 | 0.6 | #1009 |
| `measure:label-audit` | 2026-11-11 | 18.6 | #1154 |
| `measure:oof-replay-ties` | 2026-11-18 | 42.9 | #1259 |
| `measure:sell-dedicated` | 2026-11-10 | 245.5 | #1152 |
| `measure:sell-quantile` | 2026-11-12 | 30.5 | #1158 |
| `measure:top-k-veto` | 2026-11-06 | 8.3 | #1044 |
| `measure:top-k-veto-pct-rank` | 2026-11-11 | 8.5 | #1156 |
| `oof:split-bias` | 2026-09-17 | 8.6 | #656 |
| `wf:preset-weights` | 2026-09-19（手で） | 1.9 | #625 |
| `gate:inner-cv` | — | — | #971（2026-10-18 に退役） |
| `gate:value-asof` | — | 52.3 | #1420（2026-12-15 に退役・ADR-0089） |
| `gate:macro-drop` | — | 75.7 | #1573（2026-12-25 に退役・ADR-0028 の追記） |

テストは `tests/test_run_daytime.py`。

種別: バッチ ／ 依存先: scripts/batch_common.py

## `run_daytime.ps1` / `scripts/install_daytime_task.ps1`

薄い起動口と、タスクスケジューラへの登録（平日 08:00・上限は窓8時間＋門の待ち1時間＝9時間・`-Weekly -DaysOfWeek Monday..Friday`）。窓を9時間に広げないのは、夜間バッチ（17:20）まで20分しか残らず**日中枠が長引いた日にメモリを取り合う**ため——それは上記の発散を招いた条件そのもの。上限の9時間は窓ではなく門の待ちの分で、門は「今＋窓 ≦ 17:20」のときだけ始めるので、待って始まりが遅れても終わりは 17:20 より前（ADR-0090）。`StartWhenAvailable` は諸刃で、PC が落ちていた日の回が夜に走ると「触らない時間帯」の前提が崩れるが、外出が流れた日に丸1日進まない方が痛いので付けている（夜に走ったことはログの開始時刻で分かる）。**`-Now` は平日8時の枠を待たずに次の回ぶん（窓に収まるだけ・#707）を消化する**（休暇などで平日昼に PC を触れる日用）——実体は `Start-ScheduledTask` で**登録済みタスクを叩く**形で、`run_daytime.ps1` を対話ターミナルで直に走らせない。直だとプロセスがその端末の子孫になり、ターミナルや IDE を閉じた瞬間に死ぬ（#515 と同型）。タスク経由ならセッション0・`ExecutionTimeLimit` 8時間・`MultipleInstances IgnoreNew` がそのまま効く。**次に取り出す仕事に `parallel_sensitive=True` が1件でもあれば `-Force` 無しでは起動しない**（複数件を取り出す日は安全側へ倒す・#707。キューの後ろに探索の周回が付く日も同じ・#1114）——手動キックは人が PC を触っている時間帯に叩かれるのが前提で、それはこのバッチが避けるために作られた条件そのもの。判定は `--peek`（キューを減らさない機械可読口）が返す JSON で行い、**JOBS に定義が無い名前は敏感側へ倒す**（判断材料が無いときに黙って走らせない）。走行中に叩いた場合は起動せず開始時刻を出して終わる（IgnoreNew は無視したことを戻り値に出さない）。起動後は State が `Running` になったことを確かめてから成功を出す（`Start-ScheduledTask` は起動しなくても例外を投げない）

種別: ユーティリティ ／ 依存先: scripts/run_daytime.py

## `scripts/backup_push.py`

正本を表ごとに `pg_dump --compress=9` して Supabase Storage へ置く（#503 Phase 3）。**バックアップ元は正本（ローカル）限定**（`guard_source_is_primary`）。ダンプ順は FK 依存の**逆順**（子が先・親が後）＝表ごとに別プロセスでスナップショット時点が揃わないため。保持は直近4世代＋各月の最初を6か月で、**`--dest storage` のときもローカル世代へ同じ保持ポリシーを適用する**（`prune_local` を dest 分岐の外で呼ぶ。storage 経路もいったんローカルへダンプしてから上げるため、掃除を storage 側だけにかけると週次自動実行で年 1.9GB が正本と同じディスクへ積み上がった・#606）。`.backups/_from_storage/` は直下に manifest を持たないので世代として数えず、掃除で消えない。Free プランの 50MB/ファイル・1GB に対し実測 38.1MB/世代。`--dest local` なら認証情報なしで検証できる

種別: ユーティリティ ／ 依存先: scripts/mirror_common.py, httpx

## `scripts/backup_restore.py`

バックアップ世代からローカルへ復元する（#503 Phase 3）。**FK 依存順に1表ずつ**（`pg_restore --disable-triggers` は非 superuser では使えない）。復元順はマニフェストの並びを信用せず毎回 `mirror_tables()` から取り直す。復元後にマニフェストの行数と突合し、食い違えば exit 1。書込先は `guard_dest_local` でローカル限定。取得元は `--source local`（既定・`.backups/`）と `--source storage`（Storage から `.backups/_from_storage/<stamp>/` へ落としてから合流。落とした直後にマニフェストの `bytes` と突合＝転送の欠けを復元より手前で落とす。**ローカル世代と場所を分ける**のは `backup_push` の保持ポリシーが `.backups/` 直下を数えるため）

種別: ユーティリティ ／ 依存先: scripts/backup_push.py, scripts/mirror_common.py

## `scripts/check_macro_health.py`

`macro_health.py` の判定 CLI（`python -m scripts.check_macro_health`）。critical 系列が不健全なら exit 2 → 夜間バッチの失敗通知が Issue 起票。**起動元はローカル夜間バッチの `macro_health` ステップ**（`scripts/run_nightly.py`・`pipeline` の直後・#876）。GHA の起動元は #503 で親ごと発火しなくなり、#876 で削除した。**収集パイプライン本体からは意図的に分離**（収集は1系列が取れなくても exit 0 で通る。鮮度切れを収集の終了コードへ混ぜると、起票で「収集が落ちた」と見分けられない）。`--warn-only` は常に exit 0（誤検知の調査用・夜間の argv には付けない）。**夜間の argv には `--require-keys` を付ける**（#1331）: API キー（FRED / e-Stat）が無いグループは既定では点検から外れる（`macro_health.KEY_GATED_GROUPS`・キーの無い CI や手で調べるときに毎回落とさないため）が、正本でキーが抜けると欠測ごと消えて「すべて健全」と出る——#1331 では FRED の 9 系列が 4 か月止まっていたのに毎晩 exit 0 だった。`--require-keys` ではその中の既定モデルが使う系列を不良に数えて exit 2。付けなくても外れた系列は `[未点検] <キー> 未設定` の行で必ずレポートに出す。正本かどうかを接続先（`FINAPP_DB_TARGET`）で推測しないのは、CI も `local` で走るため。除外は `macro_health.EXCLUDED_SERIES`（理由必須。直った系列は必ず除外から外す・ADR-0013）

種別: ユーティリティ ／ 依存先: macro_health.py, database.py

## `scripts/check_egress_health.py`

Supabase 枠消費の判定 CLI（`python -m scripts.check_egress_health`・#478/#483・[ADR-0037](adr/0037-egress-cycle-budget-is-a-second-axis.md)）。`app_settings` の Egress サイクル累計（warn 80%）と Database Size（warn 85%・**Egress より厳しい**＝超過は read-only で収集が止まるため。**Usage 画面と同じ割合**＝`pg_database_size` ＋ 差 `DB_USAGE_GAP_BYTES` を 10 進の上限 500 MB で割る・#1109）を突き合わせ、超過なら exit 2 → `notify-failure.yml` が Issue 起票。**印が現サイクルでなければ累計は 0 として読む**（前サイクルを繰り越すとリセット直後に必ず誤警報が出る）。Management API の PAT は不要＝判定材料は DB の中にあるので #483 のブロッカーを迂回する。`--warn-only` で常に exit 0

種別: GitHub Actions / ユーティリティ ／ 依存先: db_egress.py, database.py
