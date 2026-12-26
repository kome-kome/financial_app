# PLUGIN_REFERENCE.md — 分析プラグイン実装リファレンス

> **位置づけ**: [ARCHITECTURE.md](ARCHITECTURE.md) §10「ファイル役割一覧」から `plugins/` 配下の詳細説明を分離した実装リファレンス（1セルが 500〜600 字まで肥大し、役割表としての索引性を失っていたため）。
>
> | 知りたいこと | 参照先 |
> |---|---|
> | モデルの理論・数式・参考文献 | [MODELS.md](MODELS.md)（**正本**） |
> | 実装の内部仕様・契約・実測値 | **本書** |
> | ファイル一覧としての索引・処理フロー・ER図 | [ARCHITECTURE.md](ARCHITECTURE.md) |
> | 設計判断の経緯（ADR） | [adr/README.md](adr/README.md) |
> | 用語定義（パラメータ契約・分析の階層等） | [../CONTEXT.md](../CONTEXT.md) |

プラグインの共通契約（`params_schema()` のパラメータ契約・`execute` は同期実装・`plugins.execute_plugin` が単一入口・`depends_on` の強制）は [../CLAUDE.md](../CLAUDE.md)「設計制約」を参照。

---

## 索引

| ファイル | モデル | heavy | producer（永続化先） |
|---|---|---|---|
| [`plugins/base.py`](#pluginsbasepy) | — | — | — |
| [`plugins/__init__.py`](#plugins__init__py) | — | — | — |
| [`plugins/utils.py`](#pluginsutilspy) | — | — | — |
| [`plugins/progress.py`](#pluginsprogresspy) | — | — | — |
| [`plugins/recommend.py`](#pluginsrecommendpy) | — | | — |
| [`plugins/net_cash_analysis.py`](#pluginsnet_cash_analysispy) | — | | — |
| [`plugins/sector_ols.py`](#pluginssector_olspy) | — | ✅ | `regression_results` |
| [`plugins/gap_analysis.py`](#pluginsgap_analysispy) | — | | — |
| [`plugins/macro_risk_return.py`](#pluginsmacro_risk_returnpy) | M-1 | ✅ | `macro_beta`（共有） |
| [`plugins/macro_gbdt.py`](#pluginsmacro_gbdtpy) | M-2 | ✅ | `macro_gbdt_scores` |
| [`plugins/macro_dlm.py`](#pluginsmacro_dlmpy) | M-3 | ✅ | `macro_dlm_scores` |
| [`plugins/macro_ensemble.py`](#pluginsmacro_ensemblepy) | M-4 **（退役）** | ✅ | `macro_ensemble_scores` |
| [`plugins/macro_gbdt_rank.py`](#pluginsmacro_gbdt_rankpy) | M-5 **（退役）** | ✅ | **なし**（OOF 比較専用） |
| [`plugins/macro_enet.py`](#pluginsmacro_enetpy) | M-6 | ✅ | `macro_enet_scores`・`sell_quantile_scores`（S2・#1202） |
| [`plugins/macro_transformer.py`](#pluginsmacro_transformerpy) | M-7（比較用） | ✅ | `macro_transformer_scores` |
| [`plugins/seq_transformer.py`](#pluginsseq_transformerpy) | M-7 の学習 | — | — |
| [`plugins/weekly_sequences.py`](#pluginsweekly_sequencespy) | M-7 の入力 | — | — |
| [`plugins/sell_ranking.py`](#pluginssell_rankingpy) | — | | — |
| [`plugins/macro_snapshots.py`](#pluginsmacro_snapshotspy) | 共有基盤 | — | — |
| [`plugins/tuning.py`](#pluginstuningpy) | 共有基盤 | — | — |
| [`plugins/model_candidates.py`](#pluginsmodel_candidatespy) | 探索枠 | — | — |

サイドバーでの位置（`category`・`ui_order`）は各プラグインのクラス属性、「本番」の札は `routers/analysis.PRODUCTION_MODELS` が正本（ここへは書き写さない）。

`heavy=True` は Render 軽量モードで 403（ローカル / GitHub Actions 実行に限定）。**heavy を追加したら `nightly_scores.HEAVY_AUTOMATION` への自動実行登録が必須**（ADR-0031・未登録は CI が落とす）。

**（退役）** は `hidden=True`（#570・[ADR-0044](adr/0044-retire-underperforming-models-by-hiding.md)）＝`/api/plugins` から除外されサイドバーに出ない。**削除ではない**ので `get_plugin` / `POST /api/plugins/{name}/run` / `model_comparison.COMPARISON_MODELS` / テストは従来どおり生きており、`python -m scripts.model_comparison_run --models <a>,<b>` で測り直せる。`hidden` は「選択肢として勧めない」＝評価の結論で、`heavy`（実行環境の制約）とは別軸。

---

## `plugins/base.py`

分析プラグインの抽象基底クラス。`heavy`（既定 False・True なら Render 軽量モードでブロックしローカル実行を促す）・`hidden`（既定 False・True なら `/api/plugins` から除外＝サイドバーに出ない**退役**・ADR-0044）・`ui_order`（既定 999）・`produced_output(db)`・`writes`（既定 None・画面から実行したときに置き換わる保存済みの表。**heavy は宣言必須**で、書かないなら `()`。実行前の確認ダイアログに出す）等の共通契約を定義する。`heavy` は実行環境の制約、`hidden` は評価の結論で**別軸**（hidden にしてもレジストリ・`execute_plugin`・`model_comparison` には残る）。

依存先: —

## `plugins/__init__.py`

プラグインを自動スキャン・レジストリ管理。`execute_plugin(plugin, raw, db)` が起動の単一入口（内部で `coerce_params`→`ensure_dependencies`→`execute`）。

依存先: `plugins/*.py`

## `plugins/utils.py`

`coerce_params()`・`ols()`・`normalize()`・`winsorize()`・`walk_forward_cv()`・`walk_forward_cv_monthly(fit_predict=None, pass_train_groups=False)`（fit_predict コールバックで OLS/XGBoost を切替可・ADR-0003 §3。`pass_train_groups=True` で各学習月のサンプル数配列を3引数コールバックへ渡し XGBRanker の月クエリグループを復元・M-5・#362。既定 False で M-1/M-2/M-3 は不変）・`get_macro_features()`・`get_momentum_return()`・`fit_feature_columns()`・`transform_feature_row()`・`fit_zscore_stats()`（断面の生値から winsorize 済み (mean, sd) を返す。消費側の期内標準化の前段で、4件未満は `None`＝生値フォールバック・#509。**非有限値（NaN / ±inf）は入口で落とす**——1件混ざると winsorize の `np.percentile` 経由で全要素が nan になり、`sd = var ** 0.5 or 1.0` は nan が truthy なので守れず、断面の全社スコアが無言で nan 化する・#516）。**`fit_feature_columns()` は行ゼロの入力を fail-fast で落とす**（`min() on empty`）。中立な `win_params=(0.0, 0.0)` を返して救うと `transform_feature_row` がどんな入力も 0.0 へ潰し、切片だけの予測が例外もログも無く出るため（#518・#509 のガードは撤回）。空断面を飛ばしたい呼び出し側が自分で弾く。

`winsorize`/`normalize`/`fit_feature_columns` は numpy ベクトル化済み（Issue #304）。要素ごとの変換（ソート・比較・クリップ・log・減算・除算）は numpy でベクトル化しつつ、平均・標準偏差の集計（`statistics.mean`/`stdev`・`sum()/len()`）は Pure Python のまま維持し、**旧実装とビット単位で同一の数値を返す**（np.mean/np.sum は総和順序が異なり丸め誤差が生じ得るため）。

依存先: `plugins/macro_snapshots.py`（`_macro_feature_map` の中で `_MACRO_MAP` を読む）

---

## `plugins/progress.py`

heavy プラグイン実行の進捗を画面へ流す唯一の経路（#545）。`emit(step, current, total, every=)` / `progress_sink(fn, cancel=)` / `active()` / `persisting()` / `Cancellation` / `AnalysisCancelled` ＋ カバレッジ表 `PROGRESS_COVERAGE`。

sink は **ContextVar**。`execute` のシグネチャは `(params, db)` に固定されていて引数を増やせず、`execute_plugin` は execute を `asyncio.to_thread` へ逃がす（#357）が、**to_thread はコンテキストを複製するので ContextVar は素通しで伝播する**（`tuning_dry_run` / `shared_snapshot_cache` と同じ手）＝ `execute_plugin` は無改造。包むのは `routers/analysis.py::_execute_with_progress`（heavy のときだけ）で、**sink 未設定なら emit は完全な no-op**——月次バッチ（`scripts/run_monthly*.py`）や `/api/recommend`・`/api/gap-analysis` 経路は進捗機構に一切触られない。

発生源は共通骨格に置く（M-1/M-2/M-3/M-6 系は全部 `load_data → preload_macro → build_snapshots` を通るため、ここに入れれば一括で進捗を持つ）: `load_weekly_prices_chunked`（500社チャンク）・`_preload_macro_impl`・`_build_snapshots_impl`（全社ループ・`EVERY_COMPANIES=100` で間引き）。`sector_ols`（業種ループ）と `macro_dlm`（銘柄ループ）は自前で足す。**キャッシュヒット時は `_cached_or_computed` が「キャッシュから復元」を出す**——黙って飛ばすと件数ゼロのまま完了し「0件で終わった」と区別できない。

間引きは **最初（current=0）と最後（current=total）を必ず通す**。終端を落とすと「4300/4400 のまま完了」に見え、止まったのか終わったのか分からなくなる。

**取消（#849）は協調型**。スレッドは外から止められないので、`_run_with_progress` が実行ごとに `Cancellation` を作って `progress_sink(fn, cancel=)` で渡し、`emit` が**送った後に**取消の有無を見て `AnalysisCancelled` を投げる（止まれるのは間引き後に sink まで届いた点だけ・止まった場所がログの最後に残る）。画面の取消ボタンは `POST /api/plugins/{name}/cancel`、実行の応答は 409（`CANCELLED_MESSAGE`）。**保存は `persisting()` で包み、入る直前を最後の取消点にする**——中では取消を受け付けない（sector_ols は業種ごとに commit するので、途中で止めると `regression_results` に新旧が混ざる）。受付（`request`）と保存の開始は同じロックで判定する＝「受け付けた直後に保存が始まり、保存の後で止まる」すり抜けが無い。`AnalysisCancelled` は `Exception` なので、**emit を含む処理を `except Exception` で握る箇所は取消だけ先に送出し直す**（`model_comparison` のモデル単位の except）。`writes` を持つ heavy が `progress.persisting(` を通ることは `tests/test_analysis_cancel.py` が照合する。取消状態の無い経路（バッチ・`/api/recommend`）では emit も persisting も素通り。

`PROGRESS_COVERAGE` は heavy 名 → `common`（共通骨格を通る）/ `own`（自前 emit）/ `exempt: <理由>`。**「heavy を足したが進捗が無い」は画面が沈黙するだけで例外もログも出ない**ため、`tests/test_plugin_progress.py::TestProgressCoverageRegistry` が表と実体（MRO を辿ったモジュールソース）を CI で照合する（ADR-0031 の `HEAVY_AUTOMATION` と同型）。**表の対象は `AnalysisPlugin` だけでなく `SPECIAL_ANALYSES` の heavy 特例エントリ（`model_comparison`）も含む**（#593）。テストは両方を実体と照合し、`own` の名乗りは `progress.emit(` の実在まで確かめる。進捗は必ず「ステップ名」を持ち、数えられる場面では「処理済み/全体」も持つ（**heartbeat は生存を示すが進行を示さない**・#504）。

依存先: —

---

## `plugins/recommend.py`

複合スコアによる銘柄推薦（z_roe 等 `financial_metrics` VIEW 8指標＝`VIEW_METRICS`＋`RUNTIME_METRICS`＝z_momentum/mu）。

- **候補集めと全社の採点は `score_candidates` が持つ**（#1006）— 各社の最新年度・`tradable_filters`・年度／業種／時価総額の絞り込み・モメンタムと μ̂ の付与・`weighted_score` までを行い、点数の高い順の全社を返す。`execute` はこれを上位 `top_n` に切って画面用に整えるだけ。露出τの道具（`scripts/index_exposure.py`）も同じ関数で全社を採点する＝候補の条件を道具の側で書き写さない

- **VIEW 由来指標は加重前に断面で winsorize→標準化する**（`fit_view_metric_stats(records, weights)` → `standardize_metric`・Issue #509）。VIEW の `z_*` は年度窓の `(x-AVG)/STDDEV_SAMP` で **winsorize を通らない**ため、`op_margin` と `cf_ratio`（分母が共に `pl_revenue`）でゼロ近傍の1社が sd を支配し、実測で `z_op_margin` の 99.4% が \|z\|<0.2 まで潰れていた＝**同じ重み 1.0 の実効影響力が列間で最大 73倍違う**（#469 で決着）。`gap_ratio`（％単位で Z ですらない）も同じスコア合成へ入る以上は対象。`RUNTIME_METRICS` は `compute_momentum_z`／`compute_mu_z` が既に期内標準化しているので**除外**（二重標準化しない）。有効サンプル4件未満の列は生値へフォールバック。`results[].detail` は**生値のまま**（画面の表示値とスコアの合成単位は別物・`sell_ranking` と同じ扱い）。`backtest.py` も `run()` が同じ stats を作って `score_record` へ渡す＝as-of 再現が同じ土俵になる。
- **合成スコアは `weighted_score` が唯一の実体**（#745）— `execute`・`backtest.score_record`・`scripts/preset_ic_gate.score_period` が呼ぶ。分母は値がある指標の |w| 和、被覆率が `min_coverage` 未満なら採点しない（backtest と昇格ゲートは画面の既定 `DEFAULT_MIN_COVERAGE`＝0.5）。`min_coverage` は既定値を持たない必須引数（書き忘れた呼び出し側が黙って別の規則で採点しないように）。RUNTIME_METRICS は `runtime={metric: {edinet_code: 値}}` で渡し、渡さない指標は行の属性から読む（昇格ゲートのパネルは z_momentum を列で持つ）。以前は3か所に書き写されていて、backtest は分母を（Σw·ẑ のまま＝欠けた指標が実質 0）、昇格ゲートは被覆率の除外を欠いていた。
- **`mu`（μ̂）は opt-in・既定 OFF**（Issue #423 子4・ADR-0030）— `mu_source`（M-1/M-3/M-6・既定 None）で producer を選び、`compute_mu_z` が producer 契約（ADR-0004 の `read_producer_scores`）で読んで候補集団内 winsorize→Z化する。**mu に重みがあるのに mu_source 未指定は ValueError→400**（黙って欠測にしない）、producer 未実行は graceful-degrade＋`mu_available=false`／`mu_asof` をレスポンスへ明示。4プリセットは mu 重みを持たず（`test_no_preset_carries_mu` が強制）、mu 重み 0 なら producer を読まない＝**既定経路のコストは 0**。
- `z_momentum` も VIEW 外の実行時計算（`compute_momentum_z`）で、候補集団の `StockPriceWeekly` を **as_of − 400日の下限付き・500社チャンク**で取得し（Issue #418・下限は PK 第2列の `week_start` へ掛けて範囲スキャン化）`get_momentum_return`（12-1モメンタム）を winsorize+z標準化。`backtest.py` も同関数を as-of 日付付きで再利用（as-of検証のリークセーフ）。
- `resolve_weights()`（Issue #271）はプリセット名から重みを解決し、静的4プリセットに加え「統計的最適化」（`recommend_factor_premia.py` が永続化した Fama-MacBeth ファクタープレミアム・`get_dynamic_preset` 経由・未算出時はバランス型へフォールバック）を `backtest.py` と共用で提供。**`get_dynamic_preset` は永続化行の `preprocess_version` が `plugins/utils.py::PREPROCESS_VERSION` と一致しない限り採らない**（#517・ADR-0039）——`mean_b` の単位は推定時の断面前処理に依存し（#509 で「生スケール1単位あたり」→「1sd あたり」へ変わった）、世代印が無かったため**旧単位の重み × 新単位の特徴量**という昇格ゲート未測定の組み合わせが実際に本番へ出た（実測 rank-IC −0.0881）。不一致時は古い一致ランを探さずバランス型へ倒す（実測でフォールバック先の方が有意に良い）。
- **レスポンスに株価 as-of を同梱**（`price_freshness`＝p50/p05/max・stale_bdays・level、各行に `price_asof`＝その銘柄の最終株価日・#416）＝件数だけでは「19日古いランキング」を見分けられないため。判定軸は p50（max は少数銘柄で新しく見える）。
- **転送は `SELECT_COLS` に絞る**（Issue #441）— `financial_metrics` VIEW 97列のうち表示・フィルタ用の固定列＋`METRICS`（`RUNTIME_METRICS`＝z_momentum/mu は VIEW 外なので除く）だけを `db.query(*cols)` で引き、戻りは ORM ではなく Row タプル。列集合は METRICS から導出するので指標追加に自動追従する。株価 as-of も同様に、分位・鮮度レベルは DB 側集約（`price_freshness(db)`）、行ごとの as-of は上位 `top_n` 社だけ（`price_asof_by_code(db, codes)`）。weights のキーは `coerce_params` が METRICS へ制限し（範囲外は 400）、動的プリセットも `get_dynamic_preset` が METRICS 外の factor を落とす＝絞った列に無いキーが黙って None にならない。
- ローカル実測（2026-08-04・バランス型・top_n=30）は warm 中央値 5.93s → 4.34s／初回 38.70s → 14.88s で、候補4,249件・上位の顔ぶれは前後で一致。

依存先: `plugins/utils.py`, `database.py`

## `plugins/net_cash_analysis.py`

ネットキャッシュ分析（清原達郎『わが投資術』式）＋グレアム NCAV。NC = 流動資産 + 投資有価証券×0.7 − 総負債、NCAV = 流動資産 − 総負債。推計時価総額の崩れによる異常比率はサニティ上限で自動除外し、任意で営業CF>0等のバリュートラップ除外も可能。

依存先: `database.py`

## `plugins/sector_ols.py`

業種別OLS回帰分析（次元整合・winsorize+z-score前処理）。`heavy=True`（Render 軽量モードで 403・業種ごとの行列回帰で Render Free では OOM するためローカル実行に限定）。予測値は `regression_results` へ保存。

- **転送列は `sector_load_fields(features)` が選択 features から導出する**（#482）。`financial_records` は69列あるが、既定10項目なら20列で足りる（メタ11列＋features 由来の絶対額列）。未知キーは `ValueError` で fail-fast——列を落としたまま進むと `_resolve_per_share_value` の `getattr(..., None)` が欠測へ倒し、`_classify_by_sector` の AND フィルタが全社を除外して「業種0件」に化ける（#459 と同型で failure としては現れない）。
- **`shares_outstanding` の J-Quants マスタ経路（#462）は SQL 側の `COALESCE` で温存する**。列指定 Row にリレーションは無いので `record.company.issued_shares` は黙って None になる。`_load_records` が `COALESCE(FinancialRecord.issued_shares, Company.issued_shares)` を `issued_shares` として返すことで、`plugins/utils.py` 側は無改修のまま優先順位（XBRL期末値 → マスタ → 純資産÷BPS）が保たれる。副産物として N+1 遅延ロードが JOIN 1本になる。
- **期末後分割の年の行は、読込で係数表の基準の遅れを当てる**（#758・ADR-0055 決定4-12）。`_load_records` は `split_adjustment_factors` を `(edinet_code, year)` で LEFT JOIN し、`issued_shares` を `COALESCE(FinancialRecord.issued_shares × COALESCE(shares_lag, 1.0), Company.issued_shares)`、`dps` を `FinancialRecord.dps ÷ COALESCE(dps_lag, 1.0)` として返す（列の数と名前は変えない＝上の転送列の契約のまま）。遅れは XBRL の期末値にだけ掛ける（マスタ値は最新の株数、純資産÷BPS は BPS と同じ基準）。**`market_cap` に `shares_lag` は掛けない**——VIEW が `predicted_market_cap`（予測株価 ÷ 株価 × market_cap）へ `shares_lag` を掛けるので、読込で直すと二重になる。**F は当日回帰（既定と `year` 指定）でだけ当て、1 株指標と株数を今の株価の単位へ揃える**（`pl_eps`・`bs_bps`・`dps` ÷ F、`issued_shares`・`market_cap` × F。株価は動かさない・#1357・決定4-14）。時点再現（`all_years`・`period_end_until`）は目的変数へ F を掛けるので当てない。向きは `corporate_actions.BASIS_LAG_COLUMN` / `COLUMN_DIRECTION` と `tests/test_sector_ols.py::TestBasisLagAtLoad` が照合する。
- **計算と保存は分かれている**（#626）。`_prepare_fit`（母集団・採用列・プール予測）→ `_fit_sector`（1業種の当てはめ・縮約）が計算の実体で、`execute` はその結果を `_persist_and_rank` で保存し、`predict_gaps(records, params)` は**保存せずに** `{(edinet_code, year, period_end): gap_ratio}` を返す。後者は学習パネルの時点再現（`sector_gap_asof.py`・ADR-0057）が月末ごとに呼ぶ。乖離率の式は `gap_ratio_pct` の1か所。`_load_records(..., all_years=True)` は全年度の通期行を返す（どの行を使うかは呼び出し側が選ぶ）。
- **結果は入力行の並び順に依存しない**（#697・ADR-0058）。`_load_records` は ORDER BY を持たず、DB の返す順は夜ごとに変わりうる。ridge の α は `RidgeCV(cv=None)`（LOO）で選ぶ——以前はシャッフルなしの KFold で、fold が並びで決まり業種ごと gap が跳ねていた。縮約用の `global_pred_map` のキーは `_row_key`＝`(edinet_code, year, period_end)`（決算期変更で同じ年度に期末違いの2行を持つ社がある）。`tests/test_sector_ols.py::test_gaps_ignore_row_order` が並べ替えで縛る。時点再現の edinet_code 順の固定は、浮動小数の加算順まで揃えるために残している。
- **当日回帰（既定・`year` 指定）は今買える社だけを読む**（#780）。`_load_records` が `tradable_filters(db, is_active=Company.is_active, edinet_code=FinancialRecord.edinet_code)` を掛ける（推奨系の表示母集団と同じ判定・唯一の源）。**`all_years=True`（時点再現）には掛けない**——過去の月末に生きていた社を今日の上場状態で落とすと生存者バイアス（#315）。companies に行の無い社は外部結合で `is_active` が NULL になり残る。`tests/test_sector_ols.py::TestTradablePopulation` と `tests/test_tradable_universe.py` の AST テストが縛る。
- **読んだのに回帰に入らなかった行は `regression_results` から消す**（#905・ADR-0066）。`execute` は当てはめた業種のサンプルのキーを集め、全業種の保存の後に `_prune_unwritten(db, records, fitted_keys)` で「今回読んだ行 − 回帰に入った行」を `database.delete_regression_results` へ渡す。upsert だけだと、採用列の空欄（#900 の後の US-GAAP の営業利益・IFRS の売上総利益など。補完はしない）や業種の `min_samples` 割れで外れた社に前回の gap が残り、VIEW 経由で乖離分析と推奨に出続ける。過去の年度の行と、読まなかった廃止社の行（上の #780）は残す。1業種も当てはめられなかった回は消さない。**`_persist_and_rank` を差し替えて書き込みを止める計測は `_prune_unwritten` も差し替える**（判定は戻り値ではなく回帰に入った行で行うので、保存を止めても削除は走る。`scripts/measure_sector_coverage.py` と `tests/test_sector_ols.py::TestMeasureSectorCoverageScript` が縛る）。結果には `n_excluded_missing`（採用列の空欄で外した社数・`_prepare_fit` が `present` から数えるので `predict_gaps` と同じ定義）・`excluded_by_feature`（列ごとの社数）・`n_removed_stale`（消した行数）が入り、画面の警告と夜間の診断値に出る。
- **12 か月でない最新決算（決算期変更）は当日回帰の学習から外す**（#1473）。`execute` が `_drop_short_periods` で `database.annual_period_months`（1 つ前の通期の期末日との日数から出した月数）を引き、12 か月でない行を `_prepare_fit` へ渡さない。`records` には残すので、前回までの乖離率は上の `_prune_unwritten` が消す（画面では「—」・ランキングに乗らない）。説明変数に `pl_eps` があり、5 か月分の利益を 1 年分の株価に当てると業種の係数ごとずれるため。月数が判定できない行（前の通期が無い・18 か月超＝途中の年の欠け）は 12 か月扱いで残す。1 か月未満は月数 0 の短い決算として外す（#1483）。結果には `n_excluded_short_period` と `excluded_short_period`（社・年・月数）が入る。時点再現（`sector_gap_asof`）には掛けていない。`tests/test_short_period.py` が縛る。
- **理論株価が 0 以下の社は、乖離率と理論時価総額を空欄で保存する**（#1480）。株価の水準を当てる線形回帰なので、低位株・無配の社は業種平均から下へ引く寄与（無配の `dps`・総資産が最大）が積み上がって 0 を割る（2026-12-18 実測 74 社・機械 30/198 など。元データの異常ではない）。`_persist_and_rank` だけで空欄にし、業種内順位は末尾に置く。学習には入れたまま。`gap_ratio_pct` と `predict_gaps`（時点再現）は −100% 未満の値を返し続ける——M-2 等の学習パネルの特徴量を変えないため、揃えるなら測り直しが要る。`tests/test_sector_ols.py::TestNonPositivePrediction` が縛る。

依存先: `plugins/utils.py`

## `plugins/gap_analysis.py`

バリュエーション分析（割安度＋AR(1)半減期＋期待総リターン）。`gap_ratio` は `financial_metrics` VIEW（`regression_results` を JOIN）から読む。期待総リターン＝gap_ratio＋配当利回り、implied PER/PBR＝予測株価÷EPS/BPS（旧 total_return を吸収）。内部 slug・`/api/gap-analysis` は後方互換で維持・表示ラベルは「バリュエーション分析」。

依存先: `plugins/utils.py`

## `plugins/sell_ranking.py`

売り候補ランキング。**手法は 1 つだけ**（ADR-0071）: 保有を売り専用の予測 S2（`sell_quantile_scores.q20`＝52 週先リターンの下側 20% 点・ADR-0076）の昇順に並べ、予測がそろった m 社の先頭 `m // SELL_QUANTILES`（=5）社に `SELL`、残りに `HOLD`、予測無しは「データ不足」で末尾（`assign_actions`）。パラメータは `holdings` だけ。

- 下位の切り方は `macro_snapshots.in_layer_short_side` と同じ（昇順の先頭 m // 5）。m < 5 は売りなし（切り上げ規則は未測定なので足さない）。
- **今も買い候補の社は `HOLD` にする**（ADR-0088・#1419）: `buy_candidates` が `BUY_SOURCES`（M-6・M-2）それぞれの上位 `KEEP_TOP`（10）社を `macro_snapshots.saved_mu_ranking` から取り、`assign_actions` が下位 1/5 から外す。**外した分を次に低い社で埋めない**（計測した規則 `sell_rule_gate.RULES["U10"]` と同じ）。外した行は `kept_by`（上位に入れているモデル名）、件数は `n_kept_buy`、予測が保存されていないモデルは `buy_sources_missing` に出す。モデルと社数が朝の画面・計測の道具と同じことは `tests/test_sell_ranking.py::TestBuyCandidatesAreNotSold` が照合する。
- `depends_on=["macro_enet"]`（S2 は M-6 の実行が同じ夜に作り、倒れる先も M-6 の μ̂）。μ̂ が永続化されていなければ runner が 400。as-of は `get_producer_asof`（M-6 の代表値。S2 の日付がこれと違えば下の規則で倒れる）。
- **M-6 の μ̂ は `database.get_producer_saved` で読む**（#1563）。使うのは μ̂ だけ（S2 で並べた回は参考表示、S2 が使えない回は並びのキー）。`read_producer_scores` は R_macro のための `macro_beta_loadings` と、M-1 だけが要るマクロ値まで読み、判定 1 回の読み取り 4.71 MB のうち約 3.6 MB を占めていた（25 社・2026-12-23 実測。今は 1.00 MB）。朝の画面は開くたびに判定することがあり、Render ではそのまま Egress になる。縛るのは `tests/test_sell_ranking.py::TestReadsOnlyWhatItUses`。
- **並びのキーの出どころ `SELL_KEY_SOURCE`**: 既定は `SELL_KEY_S2`（`"sell_quantile"`・ADR-0076・#1201）で、`database.get_sell_quantile_scores` の S2 の予測（`q20`）で並べる（`choose_sell_keys`）。`MU_SOURCE`（`"macro_enet"`）へ戻すと M-6 の μ̂ で並べ、S2 の表を読まない（ADR-0071 の形。戻すときも ADR を添える）。**画面のパラメータにはしない**（ADR-0071 決定 4）。S2 の表が空（未保存・全社同値の回・Render の断面）か、S2 の `snapshot_date` が M-6 の代表値と違えば**保有全体**を μ̂ で並べ、理由を応答の `sell_key_fallback` に出す（保有ごとに混ぜない＝下側の分位と平均は尺度が違う）。実際に使った出どころは `sell_key_source`。S2 で並べた回も表示する `mu` は M-6 のままで、行に `q20` を足す。画面（`analysis.js`・`morning.js`）は並びに使った値の列と、倒した理由を出す。
- **保有の証券コードは売買の記録と同じ `portfolio_ledger.normalize_sec_code` で読む**（#1306）。英字入りのコード（2024 年以降の上場）も通し、大文字へそろえて 3 桁は 0 を補う。規則を書き写すと、記録が受け付けた保有が売り判定の「解釈できなかった入力」へ回る（#1306 の前はそうなっていた）。
- **入力欄は SBI 証券の「保有証券一覧」CSV も受け付ける**（`read_holdings_input`）。`sbi_holdings.looks_like_sbi_holdings` で見分け、CSV なら `parse_sbi_holdings` が証券コードごとに口座（`accounts`）をまとめ、取得単価は取得金額の合計÷株数の合計。投資信託は `skipped_funds` へ外す。CSV と見えたのに照合に合わなければ ValueError（→400）で、**1 行形式へ黙って倒さない**。**「方針後」の列（`policy_action`）は表示の層**: NISA の株は期間を見ず保有、特定・一般口座の優待株は保有、優待なし（不明を含む・印を付ける）だけを売却候補。**並び・札・`n_sell`・下位 1/5 の母集団は変えない**（方針で母集団を絞る形は未測定）。優待は `YUTAI_PATH`（`.portfolio/yutai.csv`）を毎回読み、無ければ全銘柄「不明」で理由を `yutai_source` に出す（Render は常にこれ）
- **保有の中身はサーバーに残さない**（#1553）。DB へ保存しないだけでなく、ログにも書かない——読めない CSV の理由には銘柄名と金額が入るので、`routers/analysis.run_plugin` は貼り付け欄（`textarea`）を持つ分析の失敗では例外の種類（想定外の例外なら止まった場所も）だけを残し、理由は画面へ返す。
- **転送列は `SELL_SELECT_COLS`（表示と損益フォールバックの 8 列）**（#482）。指標は読まない。
- **週次は `week_start >= today − 400日`＋500社チャンク＋3列**（#482）。トレンド（13週リターン・52週高値からの下落）と損益は**参考表示のみ**で並びにも札にも使わない。
  - `recommend.compute_momentum_z` の `row_number() OVER` と `macro_snapshots.load_weekly_prices_chunked` は流用できない（系列そのものが要る・対象が全社固定）。
- 外したもの: 財務指標のプリセットと観点ウェイト（`PRESETS`/`SELL_METRICS`）、`mu_source`（M-1/M-3）、絶対閾値と `REDUCE`、タイミング補正、R3 足切り。採点式 `sell_score` は上限版の計測のため `scripts/sell_mu_source_bakeoff.py` へ移した。

依存先: `database.py`, `plugins/macro_snapshots.py`（`saved_mu_ranking`）, `portfolio_ledger.py`, `sbi_holdings.py`, `index_event_notes.py`

## `plugins/macro_snapshots.py`

予測モデル（M-1〜M-7）の共通部（ADR-0003 決定 3・プラグインではない）。前半が読み込みと学習パネルの構築、後半（アウトオブサンプル検証の節から）が採点と信頼度。

- **`_MACRO_MAP` 正本**（**#373 で ESRI 既収集の GDP 需要4項目＝民間消費/住宅投資/設備投資/公共投資を yoy で登録**＝追加収集ゼロ。四半期→月次 ffill のため週次変化が疎で M-3=DLM には不適・ADR-0012）。
- **`FIN_BASE_OPTIONS`**（**#373 で accruals / delta_roe / delta_op_margin / z_roe_sec / z_op_margin_sec を追加＝1行追加で、財務を使う予測モデル（M-3 以外）の選択肢へ自動反映**）。
- **`build_snapshots`**（`build_interactions`／`macro_nan_ok`＝マクロ欠損を NaN のまま残し、企業を落とさない。M-2 と M-4〜M-7 が渡し（M-4 は M-1 の分だけ渡さない）、M-1 と macro_beta・factor premia の推定は渡さない＝**直すと本番の M-2 と M-6 の両方に届く**／`return_stock_ids`＝観測ごとの edinet_code を追加返却（M-3 以外のモデルの採点と、macro_beta・factor premia の推定）／`price_features`＝価格行動系 px_*（#364・M-2・M-6・M-7 が渡せる・既定は空）。momentum の直後に snap_idx 時点の既知値を追加）。**各月の行は edinet_code の昇順で、`prices_by_co` の挿入順に依らない**（#954・M-2 は行の並びで木が変わる。経緯は [GOTCHAS.md](GOTCHAS.md)）。
- **`production_fin_inputs`**（#1460・#1572）: 本番の M-2 / M-6 と同じパネルを作る所が、`build_snapshots` の前に必ず通す財務の前処理。`apply_fin_fill`（空欄の 0 埋め・per → E/P ほか）と `value_sources_for`（割安の 4 列の材料）をまとめ、`(前処理した財務, 0 で埋めた行数, build_snapshots へ ** で渡す引数)` を返す。M-2・M-6・M-7・M-4 の M-2 / M-6 のレグと計測 3 本が呼ぶ。**前処理を足すときはここへ足す**（呼び手を直さずに全部へ届く）。通す所と通さない理由の一覧は `tests/test_build_snapshots_callers.py` が照合し、一覧に無い呼び出し元が増えたら落とす。
- **`build_price_features`**（px_rvol/px_volz/px_high52dev/px_rev4w の週インデックス整列事前計算。Issue #317 で M-3 に実装→#364 で M-2/M-3 共有化。M-3＝`macro_dlm.py` が re-export）。
- **`load_data`**（`with_volume` で週次 `volume_sum` の要否を切替＝`px_volz` 選択時のみ引く・Egress 削減 #446。未ロードは番兵 `_VOLUME_NOT_LOADED` で、読むと即 ValueError／**財務は `FIN_LOAD_FIELDS`（36列）だけを引き軽量 namedtuple `_FinRow` で返す**＝VIEW 全97列 22.5MB/回の削減・#459。範囲外の列を `fin_features` に渡すと `build_snapshots` が ValueError＝欠測に化けて全社が静かに消えるのを防ぐ。消費側との対応は `tests/test_macro_snapshots_loaders.py` のメタテストが CI で照合）・**`preload_macro`**（3列のみ取得）・`_realized_vol`。
- **`load_weekly_prices_chunked`**（500社チャンク）は **`weekly_price_cache` 経由の差分ロード**（#480・[ADR-0036](adr/0036-weekly-prices-incremental-load.md)）。SQL の所有権はここに残し、差分条件 `week_start >= :since` は既存の500社チャンクの**中**に足す。
- **`select_features_bic`**（pooled BIC 選択の共有実体。`macro_risk_return._select_macro_features` と `macro_beta_inference.select_shared_factors` が共用）・`producer_scores`/`get_producer_scores`。
- **`saved_mu_ranking`**（ADR-0088）: 保存済みの μ̂ を今買える社に絞って高い順に並べる＝画面の買い候補の並び。`/api/plugins/{name}/saved` と `sell_ranking.buy_candidates` が共有する（書き写すと、画面の買い候補と、売却から外す社がずれる）。
- **`tradable_results`**（#806）: M 系（M-1〜M-7。M-5 は M-2 の `execute` を継承）の `execute` が返す `results` を今買える社だけへ絞り、内訳 `untradable_excluded`（`delisted` / `stale` / `illiquid` / `pro_market` / `foreign_currency` / `fallback`）を返す。**永続化の後に掛ける**＝保存する μ̂ は全社のまま。判定は `database.non_tradable_breakdown`（`non_tradable_codes` に理由の札を付けるだけ）。全社が落ちたら全社を返して警告。画面は `analysis.js::_showUntradableNote` が結果本体の外に1行出す（本体は λ 変更で描き直されるため）。`tests/test_tradable_universe.py` の AST テストが呼び出しを縛り、モデルを足したときの一覧への書き忘れも落とす（#1571）。
- **`save_scores`**: 予測の表（`*_scores`）を全置換する共通の入口。M-2/M-3/M-4/M-6/M-7 と、M-6 が一緒に書く S2 が使う。保存に失敗しても例外は出さず、rollback して理由を返す（計算し終えた結果を捨てないため）。モデルは応答の `persist_error` に載せ、画面は `analysis.js::_showPersistError` が結果本体の外に理由を出し、バッチ（`nightly_scores`・`hyperparameter_search`）は失敗にする。保存するモデルを足したら `tests/test_save_scores.py` の `RUNS` と `TABLES` にも足す。
- **予測の保存と読み出しの本体は 1 本ずつ**（モデルごとに書き写さない）。書く側は `database._replace_scores`（表ごとの `replace_*_scores` は、どの表かを渡すだけ）と `save_raw_items`（M-2・M-6・M-7）、読む側は `database._producer_score_map` と `with_r_macro`（`read_producer_scores` の形へそろえる・ADR-0004）。M-1 と M-5 は形が違うので対象外
- **`cv_summary`**: fold ごとの当てはまりを応答の `cv_metrics` の形にまとめる（M-2・M-6・M-7）
- **`oof_backtest`**（アウトオブサンプル検証ヘルパ・ADR-0004。`cost_bps` 往復コスト控除オプション＝Issue #316 で `long_short_spread_net` を併記、全モデル共通のため1関数で波及）。
- **`r3_buckets` / `r3_for`**（R3）と **`conformal_bucket_halfwidths` / `conformal_halfwidth_for`**（`r1_prime`・ADR-0020）: どちらも OOF 残差を業種×サイズ三分位で集計し、バケット→業種→全体の順に使える粒度を採る。**サイズ三分位の境目を決める月が違う**（R3 は残差のある月だけ・`r1_prime` は全部の月。そろえないと決めた理由は ADR-0020 の 2026-12-25 の追記）。

予測モデルは M-1 を import しない（共有する計算はここに置く・ADR-0003 の「M-2→M-1 結合ゼロ」。`tests/test_conformal.py` が照合する）。

**`shared_snapshot_cache()`**（`database.tuning_dry_run()` と対の `contextvars.ContextVar` パターン・ADR-0007 Update・Issue #298）: このコンテキスト内では `load_data`/`preload_macro`/`build_snapshots` の結果を小さい LRU（`_BoundedCache`・maxsize=8）でプロセス内キャッシュし、ハイパーパラメータに依存しない重複計算（DB全件ロード・スナップショット構築）を使い回す。コンテキスト未設定時（通常の `/api/plugins/{name}/run`）は常にフル計算。**利用者は2つ**——ハイパーパラメータ探索（候補間・#298/#304）と夜間スコア更新バッチ（モデル間・`nightly_scores.py`・#443。包まないとモデルを増やすたびに Supabase Egress が線形に増える）。#443 で `tuning_snapshot_cache` から改称（探索専用ではなくなったため）。

**`shared_cache_get_or_compute(namespace, key, compute)`**（Issue #304）: 同じキャッシュ機構を他モジュールから使う汎用ヘルパー。M-3（`macro_dlm.py`）の `load_prices`/`load_macro_levels` と M-1（`macro_risk_return.py`）の BIC 選択結果（`selected_names`）に紐づく Walk-Forward CV 結果（`cv_by_selected_features`）がこの名前空間を利用。

依存先: `plugins/utils.py`, `plugins/net_cash_analysis.py`, `weekly_price_cache.py`, `model_stats.py`, `corporate_actions.py`, `succession_ledger.py`, `collector_prices.py`

## `plugins/tuning.py`

M-1/M-2/M-3 共有ハイパーパラメータ自動探索エンジン（ADR-0007・Issue #264/#298/#299）。

`SearchDim`（探索軸・`only_if` で条件付き軸を values[0] へ縮退）から grid/random で候補を生成し、各候補を `execute_plugin` でフル実行して `oof_backtest` から目的関数（`rank_ic`/`ic_ir`/`long_short`）スコアを抽出する `search()`。M-2/M-3 の producer 永続化は `database.tuning_dry_run()` で候補評価中のみ抑止。

探索ループ全体を `macro_snapshots.shared_snapshot_cache()` で包み、構造パラメータが同一の候補間で `load_data`/`preload_macro`/`build_snapshots` を使い回す（Issue #298・各プラグインの `execute()` は無改修）。**同時に `database.tuning_objective_only()` でも包む（Issue #299）**: `search()` が読むのは `oof_backtest` のみのため、このコンテキスト内では各プラグインの `execute()` が `oof_backtest` 算出直後に全社スコアリング（M-1: `_fit_final`/`_score_companies`、M-2: raw_items 構築+SHAP 計算、M-3: β経路整形+R_macro 計算）を省略して早期 return する（3プラグイン側に分岐追加・`oof_backtest` の値には影響しない）。

**`champion_params`（#590・ADR-0047）**: 本番稼働中の params を候補プールの**先頭へ投入**し、今回のパネル上で測り直した値を `champion_score` として返す。これが要るのは、永続化済みの `objective_value` が「そのとき存在したパネルでの値」であり、パネルは毎晩伸びるので月をまたいだ単純比較が成立しないため（実測: `macro_gbdt` の 0.5068 は 10 fold・`macro_dlm` の 0.0221 は 55 fold＝**fold が少ない候補ほど高く出る**）。`_project_champion()` は**まず `coerce_params` を通してから** `dims` の軸名へ投影する＝後から足された軸は schema の default で補う（実測: `macro_gbdt` の 2026-07-19 の行には `use_monotone_constraints` / `use_sector_features` が無い。本番の `execute_plugin` も同じく default を補うので、補完後の姿が「いま本番で動いている設定」）。一方**値が `d.values` から外れていれば投入しない**（`dims` を狭めるのは退役の手段でもあり、投入すると退役させた設定が毎月復活する）。`only_if` の縮退規則は `_grid_combos` と揃える。既に combos にあれば重複投入しない＝grid ではコストゼロ。戻り値の追加キーは `best_oof` / `champion_injected` / `champion_score`。

**上位の候補を種で確かめ直す段（`confirm_top` / `confirm_seeds`・#984）**: 探索の後で、既定の種の score の上位 N 候補（＋本番の候補が居なければ必ず足す）を種を変えて回し直し、**種の平均**で選び直す（`_confirm_by_seeds`）。M-2 は種だけで OOF rank-IC が 0.009〜0.019 動き、2026-10-01 の 1 位と 2 位の差 0.0003 は種の揺れに埋もれていた（#984 の実測では種 42 だけなら候補 0、種の平均なら候補 1）。種は `seed_override` の間だけ有効な上書き（contextvar）で渡し、プラグインは execute の中で `seeded(既定の種)` を読む（`tuning_seed_base` を持つプラグインだけが対象・持たなければ ValueError）。回し方は**種の順**（全候補を種 base+1、次に base+2 …）で、各巡の前に候補ごとの所要（探索での所要とそれまでの巡の最大）の合計が締切に入るかを見て、入らなければそこで止める＝どの候補も同じ数の種で比べる（1 巡も回れなければ探索の選択と同じ）。ある種で落ちた候補は比べる対象から外す。段を有効にすると探索の本体は `CONFIRM_RESERVE_MIN`（60分）早く畳む。`best_score` と `champion_score` は**種の平均**になり、候補の leaderboard の行に `seed_scores` / `seed_mean`、`config.confirm` に段の要約（回った種・入れ替わり・種 base だけの 1 位）が残る。leaderboard の並びは既定の種の score のままなので、**先頭が選ばれた候補とは限らない**。

**段の中の 2 段の選び方（`_two_stage_select`・#1113・ADR-0070）**: 種ごとの OOF から `rank_ic_by_period` と `top_k_excess_return_by_period[str(OPERATIONAL_TOP_K)]`（運用の K=10・`plugins/macro_snapshots.py`）を取り、候補ごとに「全種にある期」で種平均して、比べる候補全体の共通期へそろえる。1 段目で共通期の rank-IC 平均が最大の候補（rank-IC の 1 位）に対し `model_stats.paired_ic_significance(alpha=TIE_SET_ALPHA_TWO_SIDED=0.10)` が有意かつ差が正の候補（片側 0.05 で有意に悪い）を外し、2 段目で残り（同点の集合）の中から上位K社超過の平均が最大の候補を採る（同値は rank-IC の 1 位）。系列が無い候補がある・共通期が 2 未満なら、種平均の rank-IC の最大へ倒して `config.confirm.selection="rank_ic_only"` と理由を残す。`best_score` は選んだ候補の種平均 rank-IC のまま（物差しは変えない）。2 段で選べた回は段の候補の行に `common_rank_ic_mean` / `top_k_mean` / `in_tie_set`、`config.confirm` に `rank_ic_leader_params`・`tie_set_size`・`chosen_top_k_mean`・`leader_top_k_mean`・`changed_by_stage2`・`split_half`（選んだ候補 − rank-IC の 1 位の上位K社超過を共通期の前半と後半で・ADR-0070 の戻す規則の材料）が残る。期別系列は行に入れない（`leaderboard_json` を肥大させない）。

呼び出し元は CLI（`hyperparameter_search.py`）のみ（Issue #293 で GUI からの手動トリガーを廃止）。定期実行はこの CLI をローカルの月次バッチ（`scripts/run_monthly.py`）と日中枠（`scripts/run_daytime.py` の `tune:*`）が叩く（GitHub Actions の月次実行（#292）は #503 で止まり、#504 でワークフロー自体を削除）。M-3 の `load_prices`/`load_macro_levels` キャッシュと M-1 の BIC 選択結果紐づき CV キャッシュ（いずれも Issue #304）も同じ `shared_snapshot_cache()` の名前空間拡張で自動的に有効化される（`search()` 自体の `with` 文は #298 のまま変更なし）。

**候補リストの口（`candidates`・`candidate_pool`・#1114）**: `candidate_pool(dims, strategy, n_iter, seed)` は `search()` が測る候補の並び（champion を足す前）で、データに依存しない。探索の周回（`hyperparameter_search.run_cycle`・規則は `tuning_cycle.py`）はこれを固定の候補集合として、`search(candidates=...)` で「決勝候補＋次の束」だけを測る（同じ候補は 1 回・champion を先頭へ置く規則は同じ）。戻り値の `evaluated` は**失敗した候補を含む**評価済みの params（`leaderboard` は有効なスコアの行だけ）で、途中経過の通知にも同じ形で入る——周回が「どこまで測ったか」を数えるのに使い、契約違反で落ちる候補で周回が止まらない。`_combo_key` の規則の実体は `tuning_cycle.combo_key`（日をまたいで同じキーで数える）

依存先: `plugins/utils.py`, `plugins/__init__.py`, `plugins/macro_snapshots.py`, `database.py`, `model_stats.py`, `tuning_cycle.py`

---

## `plugins/macro_risk_return.py`

**M-1 マクロ×リスク-リターン推奨**（財務 OLS+`LassoLarsIC(BIC)`選択+OLS再フィット+Walk-forward CV。マクロ特徴量と交差項は `use_macro` で足せるが**既定 OFF**・#615。マクロ起因リスク `r_macro` は横軸として残る）。**全社 raw を返却し JS 後処理**。`heavy=True`。

共有ロジックは `macro_snapshots.py` に移管（ADR-0003）。**`oof_backtest` 結線済み（#272）**・`tuning_search_space()`（**軸なし・1件**。#265 で 72件 → #604 でモメンタム2軸を外して 12件 → #615 で `use_macro` を外して 6件 → #791 で `max_features` を外して 1件。`use_momentum` と `use_macro` は `base_params` で False、`max_features` は本番既定 20 に固定する。探索は `plugin_tuned_params`（watchdog の足跡・分析画面の初期値）を毎月書くために1候補で残る・ADR-0049 の 2026-10-03 追記。**M-1 の μ̂ はここでは作らない**——execute は何も保存せず（`writes = ()`）、μ̂ は macro_beta 推論バッチの結果から復元するので、月次の M-1 は `--persist-scores` を渡さない・#1179）。**`min_coverage` は軸にしない**（#596・ADR-0049）——到達行の充足率は常に 1.0（`use_macro=ON` なら `macro_nan_ok=False` でマクロ欠損の断面が充足率チェックの手前で破棄され、既定の OFF ではそもそも NaN 源が無い・#615）（実測: 0.0〜1.0 のどの値でもサンプル総数 181,862 で不変／2026-09-02 の完走ログ288件でも72群すべて群内不変）。軸を足しても失敗として現れないので、**288件のうち216件が同一結果の再計算だった**。`params_schema()` には残す（M-2 では実際に効く）。探索中（`shared_snapshot_cache()`）は異なる `max_features` 候補で BIC 選択結果（`selected_names`）が偶然一致した場合、後続の `walk_forward_cv_monthly()` を再実行せず使い回す（`cv_by_selected_features`・Issue #304。真の重複排除＝近似ではない）。

producer は共有 `macro_beta`（`read_producer_scores` は `macro_snapshots.get_producer_scores` の thin wrapper）。

依存先: `plugins/utils.py`, `macro_snapshots.py`

## `plugins/macro_gbdt.py`

**M-2 マクロ×財務 勾配ブースティング**（ADR-0003 / ADR-0004 / #234）。XGBoost が交互作用を自動学習。同一 fold で OLS ベースライン比較・SHAP グローバル+per-stock 全社添付。`heavy=True`。

- **書類で「無い」と確かめた財務の空欄を 0 で埋めてから `build_snapshots` へ渡す**（`macro_snapshots.apply_fin_fill`・#983・入口は M-6 と共有する `production_fin_inputs`）。無配の `div_yield` と R&D の無い社の `rd_intensity` だけで、株価・売上の空欄の行は埋めない。本番の切り替えは定数 `macro_snapshots.FIN_FILL`。共有キャッシュの中では同じ写しを返す（`build_snapshots` の id の鍵を外さない）。埋めた行数は結果の `fin_filled_rows`。理論と根拠は [MODELS.md](MODELS.md) §11.3.2。
- **特徴量の `per` を益利回り E/P へ差し替えてから `build_snapshots` へ渡す**（同じ `apply_fin_fill` の中で 0 埋めの後・定数 `macro_snapshots.FIN_EARNINGS_YIELD`・#950・M-6 と共有）。値は `load_earnings_yields`（`financial_metrics.earnings_yield`）、差し替えは `swap_per_for_earnings_yield`（`scripts/momentum_gate` と共有）。列の名前は `per` のままで向きは逆。E/P の無い行は per も空欄、E/P を 1 行も読めなければ `ValueError`。テストは conftest の `fin_earnings_yield_off` が既定で OFF にし、`tests/test_fin_fill_production.py` だけが ON にして確かめる。理論と根拠は [MODELS.md](MODELS.md) §11.3.3。
- **銀行・保険・売上の無い医薬品の構造的な空欄を中央値で埋める段がある（本番は未採用・既定 False）**（同じ `apply_fin_fill` の中で 0 埋めの後・定数 `macro_snapshots.FIN_STRUCTURAL`・#1466・M-6 と共有）。埋める処理は `fill_structural_blanks`（`scripts/momentum_gate --fin-structural` と共有）で、材料は財務の行そのもの（DB を別に読まない）。テストは conftest の `fin_structural_off` が既定で OFF にし、`tests/test_fin_structural.py` だけが ON にして確かめる。理論は [MODELS.md](MODELS.md) §11.3.7。
- **割安の 4 列（`per`＝E/P・`pbr`・`div_yield`・`nc_ratio`）は、学習の行も今日の断面も、その行の月末の週次終値で計算する**（定数 `macro_snapshots.VALUE_ASOF`・#1420・ADR-0089・M-6 / M-7 / M-4 の M-2・M-6 のレグと共有）。`production_fin_inputs` が材料 `value_sources_for(db)` を読み、`build_snapshots(value_sources=)` へ渡る。行を作る 1 か所で `value_features_at`（収集と同じ `_compute_market_values` × 台帳の `view_basis`）に置き換える。行は増減せず、計算できない値は元のまま。材料が 0 行なら `ValueError`、`FIN_EARNINGS_YIELD` だけを外した構成も `ValueError`（PER と E/P が 1 列に混ざる）。共有キャッシュの中では同じ材料を返し、`build_snapshots` の鍵には材料の id を入れる。テストは conftest の `value_asof_off` が既定で OFF にし、`tests/test_value_asof.py` だけが ON にして確かめる。理論と根拠は [MODELS.md](MODELS.md) §11.3.5。
- **価格行動系特徴量 `price_features`（px_*・M-3 と共有・既定 OFF・#364）を `use_momentum` と同型でゲート**（`build_snapshots(price_features=...)` 経由）。
- **セクター/サイズのカテゴリ特徴量 `use_sector_features`（既定 OFF・#370）**: 業種のリークフリー target encoding（各 fold 内の業種平均リターン・`_wrap_sector_target_encoding` が per-fold fit＝リーク厳禁）＋`log_size`（log 総資産・欠損 NaN）を `execute` 内で後付け連結（`build_snapshots` 無改変＝M-1 の OLS 特徴不干渉／OLS ベースラインは sector-free）。native categorical(A) は np.array→pandas category 改修が要るため見送り target encoding(B) を採用。
- **`oof_backtest`（アウトオブサンプル検証＝無リーク OOF 予測の分位/rank-IC/LS/hit-rate＋コンフォーマル区間被覆率 `interval_coverage`・ADR-0020）を返却**し、**per-stock μ̂ と確実性軸 `r1_prime`（コンフォーマル区間半幅・#365）を `macro_gbdt_scores` へ全置換で永続化**（producer）。`read_producer_scores` は M-1 と同一形。**μ̂ の上位は朝の買い候補になり**（ADR-0070）、売り候補ランキングも「買い候補の社に売却を付けない」ための確認に読む（ADR-0088）。売りの並びと、おすすめ銘柄の `mu_source` の選択肢には使わない（#572・ADR-0052）。どの画面がどの μ̂ を読むかの一覧は `database.py` の 5f-2 節（#1550）。
- `tuning_search_space()`（XGBoost 6軸＋符号事前知識・セクター特徴の 8 軸・ランダムサーチ既定・#266）。`use_momentum` は OFF（#604）、`subsample` は本番の `_SUBSAMPLE` で `base_params` に固定（#987）。
- **学習行の並びに依らない学習（#987）**: early stopping の検証集合は末尾の月を丸ごと取り（`_VALID_SPLIT = "months"`・`walk_forward_cv_monthly(pass_train_groups=True)`）、XGBoost の行の抽出は止める（`_SUBSAMPLE = 1.0`）。どちらも 1 つ欠けると社の順で最終モデルの木の本数が動く（並び確認の幅: 両方 1・検証集合を行で取ると 53・抽出 0.8 だと 91）。列の抽出（`colsample_bytree`）は種で動くので、種への依存は残る。候補 `xgb_m2` の既定（`_VALID_SPLIT_DEFAULT` `rows`・`_SUBSAMPLE_DEFAULT` 0.8）は追随しない。
- **`lambda_risk`（既定 0・#1112 で 1.0 から変更）・`risk_axis`（既定 `r2`・#816 で `r_macro` から変更）・`r3_gate` は表示だけのパラメータ**で、受け取って返すだけ（画面 `_riskReturnView` が全社を U = μ − λR で並べ替える・探索空間にも売り推奨にも入らない＝保存済みの調整値に巻き戻されない）。**2段階で測った**: #814 で旧既定（`r_macro@1.0`）を分母に測り（ADR-0050 の 2026-10-05・その2 追記・入口 `momentum_gate --risk-axis --models xgb_m2 --lambdas 0.1,0.3,1.0 --risk-scale raw`・日中枠 `gate:risk-axis-m2`）、旧既定は7条件で rank-IC 最低（−0.048）・`r2@0.3` / `r2@1.0` は旧既定より両指標で有意に良い。#816 で候補 `r2@1.0` を `mu_only` を分母に測り（2026-10-06 追記・`--lambdas 1.0 --risk-base mu_only`・日中枠 `gate:risk-axis-m2-mu`）、両指標とも有意差なし＝横軸の既定を R2 へ。`gate:risk-axis-m2` の分母は既定に追随するので、#1112 で λ の既定を 0 にした後は `mu_only`。#1112 は本番の設定の上位10社超過リターンで U（R2・λ=1.0）が μ̂ の順より有意に悪かった（−20.9%・p=0.001・ADR-0069 の 2026-11-06）。画面の注記は `analysis.js::_mgLambdaNoteHTML`。

依存先: `plugins/utils.py`, `macro_snapshots.py`, xgboost（説明値の TreeSHAP も XGBoost 組み込み・shap パッケージは読まない・#1372）

## `plugins/macro_dlm.py`

**M-3 ベイズ状態空間モデル（時変マクロβ DLM）**。`heavy=True`。

銘柄ごとに週次リターンを主要マクロの週次変化へ回帰し、係数（α/β）が時間変動する動的線形モデルを自前の割引係数 DLM（West & Harrison 型・numpy）で逐次ベイズ推定。観測分散は Normal-Gamma 共役で学習し α/β の信用区間を解析的に出力。最新フィルタ α_T を年率化して µ̂ ランキング、β 経路＋1期先予測診断（校正/RMSE/カバレッジ）を返す。

- 週次変化マクロ（`_DLM_MACRO_MAP`）は M-1/M-2 の水準 YoY/Z とは別系。`load_prices`/`load_macro_levels` で価格+マクロのみロード（財務不使用）。ハイパーパラメータ探索中（`shared_snapshot_cache()`）はこの2関数も `macro_snapshots.shared_cache_get_or_compute()` 経由でキャッシュされ、候補ごとの DB 全件ロードを避ける（Issue #304。#298 は M-1/M-2 専用の `load_data`/`preload_macro`/`build_snapshots` のみが対象で M-3 はスコープ外だった）。
- カバレッジ `_MIN_FACTOR_COVERAGE`（既定0.5）未満の薄い factor は自動除外し企業母集団を factor 選択から切り離す（`diagnostics.dropped_factors`/`factor_coverage`）。
- `tuning_search_space()`（δ/β_v は既存 `_AUTO_DELTA_GRID`/`_AUTO_BV_GRID` を再利用・alpha_phi は alpha_ar1=True 時のみ有効・#267。旧 in-UI 周辺尤度 `auto_hyperparams` チェックボックスは tuned 既定値の UI 注入で役目を終え撤去・ADR-0007 改訂）。
- **producer 化済み**: µ̂ を `macro_dlm_scores` へ永続化（`replace_macro_dlm_scores`）し、`produced_output`/`read_producer_scores` は M-1 と同一形 `{edinet_code: {mu, r_macro, r1_prime}}`（mu は永続化済み `macro_dlm_scores`、r_macro は共有 `macro_beta` producer から）。おすすめ銘柄の `mu_source=macro_dlm` で選択可（売り候補ランキングは使わない）。`r1_prime` は持たない（常に None）。

依存先: `plugins/macro_snapshots.py`, `plugins/utils.py`, numpy, scipy

## `plugins/macro_ensemble.py`

**M-4 兄弟μ̂スタッキング・アンサンブル**（#367・ADR-0015、#397 で M-6 を基底追加）。`heavy=True`・`hidden=True`（**退役**・#570/ADR-0044）。

- **退役の根拠**: 統合は M-6 単体を rank-IC でも売り側 spread でも上回らない（数値は [ADR-0044](adr/0044-retire-underperforming-models-by-hiding.md)・元の測定は ADR-0015）のに、実行コストは基底 M-1+M-2+M-6 の合算。ADR-0015 本文の「上回らなければ単体で十分」判定に該当する。サイドバーと `mu_source`（`sell_ranking` / `recommend` / `templates/analysis.html` の静的 select）から外したが、**プラグイン・テスト・`COMPARISON_MODELS` の M-4 行は残す**。基底構成を変えたら `scripts/ensemble_base_bakeoff.py` か `python -m scripts.model_comparison_run` で測り直す。

- **基底は `BASE_MODELS` 定数駆動（M-1+M-2+M-6）**——レグの build/CV/現在μ̂ を名前でディスパッチするため、基底の増減は定数変更だけで済む（`scripts/ensemble_base_bakeoff.py` が構成間 OOF を同一 honest 前提で横並び実測）。重みは非負・和1（NNLS／`rank_ic_grid` は n 次元シンプレックス格子 `_simplex_grid`）ゆえ効かない基底は重み ~0 へ落ちる。M-2/M-6 は build 契約が同じで config 同値ならスナップショットを共有（`_same_build_config`）。
- M-1（BIC+OLS）と M-2（`_make_xgb_fit_predict`）と M-6（`make_elasticnet_fit_predict`）の per-(ym,銘柄) OOF を `build_snapshots(return_stock_ids=True)`＋`walk_forward_cv_monthly(return_residuals=True, embargo_months=12)` で自前再現し、(ym, edinet_code) の intersection を母集団に**二段ウォークフォワード**（月 t の統合重みは t 未満の共通 OOF だけで NNLS 学習＝無リーク・`_stack_walk_forward`）で統合。統合残差を共有 `oof_backtest` に通し model_comparison に M-4 として並ぶ。
- 現在μ̂は M-1 `_fit_final`/`_score_companies`＋M-2 全データ最終 XGB＋M-6 `_fit_final_and_score` を最終重みで合成し（結果行に内訳 `mu_m1`/`mu_m2`/`mu_m6` を併記）`macro_ensemble_scores` へ全置換永続化（producer・`tuning_dry_run` no-op）。`read_producer_scores` は M-2 と同一形だが、退役したので買い候補・売り候補・おすすめ銘柄のどれにも使わない（ADR-0044）。
- M-3 は週次専用（ADR-0012）・M-5 は順位スコアで水準なし（ADR-0017）ゆえ基底から除外。`SCORING_SOURCES`（as-of VIEW スコア用）は対象外＝メタ検証は `oof_backtest`＋`COMPARISON_MODELS` で充足。

依存先: `plugins/macro_snapshots.py`, `plugins/macro_gbdt.py`, `plugins/macro_enet.py`, `plugins/macro_risk_return.py`（`get_plugin` 経由）, `plugins/model_candidates.py`, `plugins/utils.py`, scipy, xgboost

## `plugins/macro_gbdt_rank.py`

**M-5 マクロ×財務 ランク学習**（learning-to-rank・#362・ADR-0017）。M-2 の rank-IC 整合版。`heavy=True`・`hidden=True`（**退役**・#570/ADR-0044）。

- **退役の根拠（2026-08-30 実測・ADR-0017 の実測節）**: rank-IC で M-2(MSE) に有意に劣後し（数値は [ADR-0017](adr/0017-m5-learning-to-rank.md) の実測節）、ADR-0017 の「上回らなければ MSE で十分」に該当。弱いのは下位分位（最下位分位リターンと売り側 spread）。**ただし early_stopping 不使用の固定木数で正則化が M-2 と非対称**なので「learning-to-rank が無効」ではなく「この実装では下回った」と読む。非対称は `early_stopping_split="months"` で潰せるようにした（#1582・既定は `none`＝退役の計測と同じ。測り直しは #1581）。producer が無いため下流の切断は不要で、サイドバーから外しただけ。

学習目的を MSE→XGBoost の learning-to-rank（`rank:pairwise` 既定・`rank:ndcg` 選択可）へ差し替え、各 test 月を1クエリグループとして期内順位を直接最適化。M-2 を無改変ベースラインとして残すため `MacroGbdtPlugin` を継承し `execute()` 本体を共有、4フック（`_objective`/`_make_cv_callback`/`_fit_final_model`/`_persist_producer`）＋`_model_type`/`params_schema` のみ override。`walk_forward_cv_monthly(pass_train_groups=True)` で月クエリグループ境界を `XGBRanker.fit(group=…)` へ受け渡す。ラベルは pairwise＝生リターン素通し／ndcg＝期内分位グレード（`_prep_rank_labels`・2^rel 発散回避）。

**学習の止め方**（`early_stopping_split`・#1582）: `months` は末尾の月を丸ごと検証に回す（行数は M-2 の `_tail_month_valid_rows`、月ごとの分け方は `_split_tail_months`）。止める指標は `_RANK_EVAL_METRIC`（`ndcg@32`）。**`rank:pairwise` との組み合わせは学習関数を作る時点で `ValueError`**——XGBoost は負のラベルで検証の指標を計算できず、fit_predict の中で例外にすると `walk_forward_cv_monthly` がその fold を捨てて期が黙って減る。設定は M-2 の `execute` が `_make_cv_callback` の第3引数 `params` で渡す（M-5 は `execute` を上書きしない）。

予測は順位スコア（リターン単位でない）ため **producer なし**（`produced_output=False`/`read_producer_scores={}`/永続化 no-op）・**OOF 比較専用**（買い候補にも売り候補にも使わない）。model_comparison に M-5 として並び M-2(MSE) と純比較。

依存先: `plugins/macro_gbdt.py`, `plugins/utils.py`, xgboost

## `plugins/macro_enet.py`

**M-6 マクロ×財務 正則化線形（ElasticNet・#372・ADR-0021）**。`heavy=True`。

候補メニューの bake-off で M-2(XGBoost) を **honest OOF rank-IC で有意に上回った**（8候補中で唯一 Bonferroni α/8 を通過・数値は [ADR-0021](adr/0021-sibling-model-candidate-menu.md)）ため正式兄弟へ昇格。

- **財務の空欄の 0 埋めと per → E/P の差し替え、割安の 4 列を各月末の株価で計算することは M-2 と共有**（`macro_snapshots.production_fin_inputs`・定数 `FIN_FILL`・`FIN_EARNINGS_YIELD`・`VALUE_ASOF`・#983・#950・#1420）。売り専用の予測 S2 も同じパネルで学習する。書類で「無い」と確かめた空欄（無配の `div_yield`・R&D の無い社の `rd_intensity`）だけを `build_snapshots` の前に埋める。埋めた行数は結果の `fin_filled_rows`。割安の 4 列を月末の株価へ置き換えた行数と、保存値（決算期末の株価）のまま残った行数（終値なし・材料なし・計算不能・空欄）は、断面を作るたびに列ごとにログへ 1 行出す（`format_value_asof_counts`・パネルに入った行だけを数える・#1459）。
- **規模の中立化（予測の後処理・M-6 だけ・#957・#995）**: 断面ごとに μ̂ を log 時価総額へ切片ありの OLS で回し、`μ̂' = μ̂ − b·(x − x̄)`（`macro_snapshots.neutralize_size`・x のある社の平均は保つ・時価総額の無い社は補正しない）。本番の切り替えは定数 `_SIZE_NEUTRAL`。**CV の OOF（`neutralize_size_by_ym`・月ごと・行は落とさない）と現断面（永続化する全社を1つの断面）の両方に掛け**、`oof_backtest`・R3・conformal（`r1_prime`）も中立化した予測から作る。時価総額は `load_market_caps`（`financial_metrics` VIEW の通期の行）を CPU 計算の前に読み、OOF は `log_market_cap_by_ym`（月末の上限）・現断面は `log_market_caps_current`（社ごとの `snap_date`）で、断面と同じ `_find_applicable_fin` の行から当てる。補正量は各行の `contrib_size`、傾き・時価総額の無い社の数・OOF で無かった行数は応答の `size_neutral`（夜間の診断にも載る）。`_fit_final_and_score` の中には入れない（M-4 へ波及させない）。`momentum_gate` は M-6 を測る軸でこの定数を読み、本番と同じ後処理を当てる（`m6_production_post`）。根拠は ADR-0050 の 2026-10-18・その10 追記。
- CV の fit_predict は候補実装 `model_candidates.make_elasticnet_fit_predict` を**そのまま注入**し、ADR-0021 の実測と同一コードパスであることを保証する（本番データで ADR-0021 の rank-IC の再現を確認済み）。スナップショット・fold（`min_train_months=6`/`step=3`/`embargo=12`）は M-2 と同値。α・l1_ratio は**学習 fold 内 `TimeSeriesSplit`** で選択（ランダム K-fold の楽観バイアス回避）。区切り方は `_INNER_CV`（既定 `months_purged`＝月の境界でだけ区切り、学習の最後の月と検証の最初の月の間を `LABEL_HORIZON_MONTHS` か月を上限に空ける・`model_candidates.elasticnet_inner_cv` / `purged_month_plan`）で、CV と最終モデルの両方へこの1つを渡す。行の番号で区切る `rows` は月内の社の並びで α が動くので、#964 が `momentum_gate --inner-cv` の結果で `months` へ切り替え（#971）、#968 が `momentum_gate --inner-cv-purge` の結果で 52 週先ラベルの重なりを外す `months_purged` へ切り替えた（どちらも 2026-10-17 の計測・#979・ADR-0050）。`momentum_gate` の分母と M-6 の既定の条件はこの値から取る。夜間の診断値（`nightly_model_diagnostics`）には `inner_cv` と、実際に空けた月数の fold 平均 `inner_cv_gap` が載る。α・l1_ratio を**選ぶ基準**は `_INNER_SCORE`（既定 `mse`＝`ElasticNetCV` の二乗誤差）で、これも CV と最終モデルの両方へ渡す（選ぶ処理は `model_candidates.fit_elasticnet` が共有）。`rank_ic` は内側の検証月の rank-IC の平均で選ぶ版で、事前登録 `docs/prereg/m6-inner-score.md` の計測（`momentum_gate --inner-cv-score`・#1116）の後でしか本番へ入れない。`rank_ic` のときだけ診断値とメタに `inner_score`・`inner_rank_ic` が載る。`feature_coefs` に符号付き係数（L1 でゼロ＝未使用がそのまま読める）。
- **per-stock μ̂ と確実性軸 `r1_prime`（コンフォーマル区間半幅）を `macro_enet_scores` へ全置換で永続化**（producer・#396・`tuning_dry_run` no-op）。`produced_output`/`read_producer_scores` は M-2 と同一形。μ̂ の上位は朝の買い候補になり（ADR-0070）、売り候補ランキングは参考の表示と、S2 が使えない回の並びに使う（#402/ADR-0022 で M-2 から切替＝売り側 OOF 指標 `short_side_spread` で有意優位）。
- **売り専用の候補 S2 の相乗り（#1202）**: 最終学習と同じ学習行・現断面・規模の中立化で、52 週先リターンの下側 20% 点の分位回帰（`model_candidates.make_quantile_enet_fit_predict`・#1158 の事前登録で採用）を 1 回解き、`sell_quantile_scores`（列 `q20`）へ全置換で保存する（`_fit_sell_quantile` → `_persist_sell_quantile`）。l1_ratio・内側 CV・分割数は M-6 の値を渡す（計測の `sell_candidate_fit_predict` と同じ・書き写さない）。守ること: **保存の段階の前に解く**（取消が効く範囲・進捗のステップ名「売り専用の候補 S2 を学習」）／**全社同値の回は空で全置換**（判定は中立化の前の予測の min == max）／**S2 の失敗で M-6 を止めない**が握りつぶさず、応答の `sell_quantile.error`・`persist_error` と警告のログに残す（学習失敗の回は表を前回のまま）／**M-6 の μ̂ を保存できなかった回は S2 も保存しない**（売りの並びは同じ断面の組で使う）／探索の早期 return より後＝探索中は解かない。応答の `sell_quantile` は夜間の診断値（`DIAG_EXTRACTORS` の M-6 の行）にも載る。**売りの並びの既定のキーはこの表**（`sell_ranking.SELL_KEY_SOURCE`・ADR-0076・#1201）。失敗した晩は売りの並びが M-6 の μ̂ へ倒れる。プラグインは止まらないが、夜間バッチは `nightly_scores.SIDE_OUTPUT_CHECKS` が応答と表を点検し、失敗・結果の欠落・M-6 の表との行数や基準日の食い違いを非ゼロ終了の理由 `macro_enet:sell_quantile` にする（μ̂ は巻き戻さない・全社同値の晩は失敗にしない・#1237）
- `results` は**今買える社を全件**返す（`tradable_results`・#806 で絞った後。`top_n` では切らない＝表の件数・λ・横軸は画面が切る・#807）——株価が止まった社は止まった日のマクロ値で μ̂ が押し上がり、絞る前は上位30のうち23社が廃止社だった。マクロ fold 内 PCA は実測で無効果のため**非搭載**。
- **散布図の入力（#807）**: 各行に `mu_rel`（今買える社の `mu_raw` 中央値との差＝相対 μ̂・引いた値は応答の `mu_rel_center`）と予測の内訳 `contrib`（係数 0 でない財務・モメンタム・px_* 列の寄与）・`contrib_macro`（マクロ列の合算）を付け、応答に基準 `breakdown_base` を置く。`breakdown_base + contrib_macro + Σcontrib + contrib_size = mu_raw`（丸め誤差の範囲・`contrib_size` は規模の中立化の補正量）。内訳は `_fit_final_and_score(..., return_breakdown=True)` の4つ目の戻り値（寄与ᵢ = coefᵢ·xᵢ·σ_y・基準 = 切片·σ_y + μ_y）で、**M-4 は3つ組で呼ぶので既定は3つ組のまま**。`lambda_risk`（既定 **0**＝表は μ̂ の順。λ>0 の並びは #808 で λ=0.1/0.3/1.0 を測った＝R2 は μ̂ の順と有意差なし・R_macro は λ を上げるほど悪化し λ=1.0 で売り側が有意に劣後・λ>1.0 は未測定。入口は `momentum_gate --risk-axis --models elasticnet --lambdas … --risk-scale raw`・日中枠 `gate:risk-axis-m6`）・`risk_axis`（既定 `r2`）・`r3_gate` は表示だけのパラメータで、受け取って返すだけ（M-2 と同じ）。画面は `analysis.js` の共通ビュー `_riskReturnView`（M-2 と共有）で縦軸を `mu_rel` にする。
- **`use_momentum` は既定 OFF＝実測で棄却**（ADR-0045・測定入口 `python -m scripts.momentum_gate`）。M-2/M-6 の ON/OFF を共通 (ym,ec) 域で比較して4検定すべて非有意かつ符号が負。**raw の母集団のままだと ON が改善して見える**（モメンタム不可の行＝履歴の浅い銘柄が落ちる効果）ため、この軸を測り直すときは共通月＋共通 (ym,ec) の2段の制限を外さないこと。
- **`momentum_window` も実測で棄却**（ADR-0050・#592/#583）。窓 [3,6,12,18,24] を M-1（strict 母集団）と M-2 で測り、**20検定のうち基準を上回って補正後 α=0.00500 を通ったものは 0件**。探索が毎月選ぶ窓18 は共通域で M-1 +0.0039（p=0.757）／M-2 −0.0072（**符号反転**）で、M-2 窓24 は **−0.0264（p=0.001）で有意に悪化**。`hyperparameter_search` は各候補を**その候補自身の母集団**で評価するため、warmup で行を削る軸はスコアと母集団が交絡したまま最大化される（`n_periods` と `n_oof_samples` の Spearman が完全一致＝分離不能）。**行を落とす軸を探索へ足すときは、先に `momentum_gate --windows` で共通域を測ること**（列を選ぶだけの `max_features` 等は行が落ちないのでこの制約は掛からない）。`--smoke` の共通域は間引きで壊れるので読まない（実測 483件＝7% vs stride=1 の 32,438件＝97.4%）。
- **`use_macro` は既定 ON＝実測で維持**（#809・ADR-0050 の 2026-10-06・その2 追記・測定入口 `python -m scripts.momentum_gate --macro --models elasticnet`＝日中枠 `gate:macro-m6`）。分母は M-6 の本番（`macro`）で、`macro_base_cond` が画面プラグインの既定から導く（M-1 の分母は `nomacro` のまま）。同一母集団（落ちた行 0）の共通域で、外すと rank-IC・売り側 spread とも**有意に悪化**（値は [MODELS.md](MODELS.md) §16.1）。M-6 のパネルは M-2 の設定で作るので、`panel_config_mismatches` が系列・財務列・充足率下限・px_* のずれを読み込み前に止める。
- **M-1 の `risk_axis`（`r2` 既定 / `r_macro`）と `lambda_risk`（当時の既定 1.0）の並びは 2026-10-07 に測った＝当時の既定の並び（R2・λ=1.0）は μ̂ だけの並びと有意差なし（rank-IC p=0.74・売り側 p=0.53）、R_macro の並びは R2 より両指標で有意に劣後（rank-IC +0.015＝ほぼ 0）。既定は据え置き・λ≠1.0 は未測定**。**その後 2026-10-29 に既定を λ=0（表は μ̂ の順）へ変えた**（#1040・上位10社では U が μ̂ の順より −21.6%・p=0.004。`gate:risk-axis` は λ=1.0 を `--lambdas` で明示して回す）（#709・#815・ADR-0050 の 2026-09-21 / 2026-10-07 追記・画面の注記は `analysis.js::_mrrLambdaNoteHTML`）。測れていなかったのは**ここまでの測定がすべて μ̂ の順位しか見ていなかった**から——`oof_backtest` は `{ym: [(yhat, y_true)]}` から rank-IC を作り、`yhat` は μ̂ そのものなので `risk_axis` を変えても差が構造的にゼロになる。入口は `python -m scripts.momentum_gate --risk-axis --risk-scale raw`（日中枠 `gate:risk-axis`）で、3条件 `mu_only` / `r2`（分母＝画面の既定の並び） / `r_macro` を**同一パネル・同一 CV**（`Cond` が同一なので memo で1回に畳む＝μ̂ をビット単位で一致させる）で比べ、**画面と同じ生の R** に画面の既定の λ（`--lambdas` 無し＝`macro_risk_return` の既定から導出）を掛けて `U = μ − λR` を作る（4検定・α 0.0125）。**パネルも画面と同じ構成**で作る（`use_macro` は画面の既定から導出＝M-1 は OFF・`production_use_macro`。9/21〜10/07 は `Cond` の既定 ON のままで、10/07 の1回目の実走はマクロ込みの M-1 を測った）。9/21 の形（R を月内 z-score 標準化してから λ を掛ける）は、z の λ=1.0 が画面の λ≈4.6（R2）〜7.9（R_macro）に当たり画面の並びを測らないので、走る前に置き換えた（#815）。今買える社では、画面の既定（λ=1.0・R2）の上位30社が μ̂ だけの上位30社と1社も重ならない（リスク項の標準偏差が μ̂ の約3.9倍）。**`r_macro` は時点再現できない**（`macro_beta_loadings` に時点列が無く run は 2026-07 以降の数本＝評価する全ての月に後のデータで推定した β を当てる）ので、結果は**未来情報を含む上限**として読む——負ければ棄却、勝っても既定を変える根拠にはならない。副作用で `r_macro` は銘柄ごとの定数になり、この軸は「マクロか実現ボラか」と「静的か動的か」を同時に動かす。
- **M-1 では BIC が `momentum_12m1` を一度も選ばない**（ADR-0050 §1-b・全6条件で `max_features=20` の上限まで選んだうえで落選）。つまり M-1 の `use_momentum` が動かしているのは**母集団だけ**で、特徴量としては働いていない——窓3の選択結果は OFF と完全一致し、窓18 では代わりに `macro_us5y_zscore` / `macro_us30y_zscore` が入る、という形で「他の特徴量の選択が変わる」効果だけが出る。**この軸を外しても M-1 のモデルは変わらない**（#604）。
- **M-1・M-2 とも2軸を `tuning_search_space()` から外した**（#604・`base_params` で `use_momentum=False` を明示固定）。M-1 は 72 → **12通り**（その後 #615 で `use_macro` を外して 6、#791 で `max_features` も外して**軸なしの1候補**＝`base_params` で本番既定 20 を固定。固定条件の候補列は財務6列だけで上限に届かず6値すべて同値だった。外せる前提「候補列の数 ≤ 固定した上限」は `test_macro_risk_return.py` が縛る・ADR-0049 の 2026-10-03 追記）、M-2 は 1,728,000 → **288,000通り**（ただし random 150件固定なので所要は変わらず、同じ件数で良い候補に当たりやすくなる）。**M-2 は木モデルなので μ̂ が変わる**（M-1 は BIC が選ばないので変わらない）。M-2 では副次効果として `build_snapshots` のキャッシュが momentum 構成6種（off＋窓5種）から**1種**へ減り、`_CACHE_MAXSIZE=8` の圧迫が解ける——**軸を戻すとここも元に戻る**ので、戻すなら `_CACHE_MAXSIZE` との関係を測り直すこと（#298・#588）。**M-5 は M-2 を継承するので波及する**（#570 で退役済みだが穴は同じ）。**M-6 は2軸を残している**（窓を測っていない＝外す根拠が無い。`TUNE_MATRIX` に無く探索が走っていないので実害も無い）。
- **保存済みの調整値は `project_tuned_params()` が現在の探索空間へ射影してから画面へ出す**（#604）。`plugin_tuned_params` は「そのとき探索した空間」の記録なので、軸を外すと古い値が「🔧 自動調整済み」としてプリフィルされ続ける。射影は `base_params` のキーをその値で上書き・dims の軸は保存値のまま・どちらにも無いキーは落として既定へ倒す。**黙って変えない**（生値 `params_as_tuned`・変更キー `stale_params` を返し画面が注記）。**DB は書き換えない**（保存値は実際の探索結果の記録＝監査用）。
- **射影は探索空間の形しか見ないので、パネルの世代は `panel_changed` が別に見る**（#711・ADR-0047）。`current_panel_fingerprint()`（規則の唯一の源は `hyperparameter_search._data_fingerprint()`・TTL 60秒キャッシュ）と保存時の `data_fingerprint` を比べ、`True`=違う / `False`=同じ / `None`=判定不能を返す。画面は **`False` と積極的に言えたときだけ**自動プリフィルし、それ以外はバッジの文言を「前回の探索結果」に落として理由を注記する（ボタンからの手動適用は残す）。**パネルは毎晩伸びるので自動適用は事実上探索当日しか働かない**——これが無いと、いま探索中の軸に残った古い値が素通りする（M-1 の `max_features=5` が実際にそうで、rank-IC +0.0052・fold 間 std 0＝予測値が月内で全銘柄同じだった）。

依存先: `plugins/model_candidates.py`, `plugins/macro_snapshots.py`, `plugins/utils.py`, scikit-learn

## `plugins/macro_transformer.py`

**M-7 時系列 Transformer（比較用・#1317・[ADR-0079](adr/0079-transformer-sequence-model-joins-as-comparison.md)）**。`heavy=True`・category「比較用のモデル」。理論と既定の考え方は [MODELS.md](MODELS.md) §17。

- **パネルは M-6 のスキーマ既定から読む**（`_m6_panel_args`・書き写さない）。`build_snapshots` の引数が M-6 と同じになり、`shared_snapshot_cache` の構築物と母集団を共有する。モデルに渡すのは先頭の財務列だけで、`all_feat_names[:n_fin] == fin_features` を確かめる。M-6 の既定を変えれば M-7 も追随する（`tests/test_macro_transformer.py::TestPanelArgs`）
- **jax を先に確かめる**: `execute` の冒頭で `_jax_env()`（`seq_transformer.require_jax`）を呼び、読めなければ `load_data` より前に `JaxUnavailable` で止まる（Smart App Control の遮断で重い読み込みを無駄にしない）。応答の `env` に jax の版・devices・`XLA_FLAGS` を残す
- **系列**: `use_sequence` が真のときだけ `load_weekly_prices_chunked(with_volume=True)` を読み、`weekly_sequences.check_same_dates` でパネル用の読み込みと日付列が一致することを確かめてから窓を作る（偽なら出来高を読まない）。CV のサンプルは `(財務列, 答え, 行番号)` で、行番号から `SampleBank` の系列を引く
- **失敗を隠さない**: `walk_forward_cv_monthly` は fit_predict の例外を握るので、`seq_transformer.raise_fold_errors` で CV の後に送出し、fold 数を `_expected_folds` と照合する（違えば RuntimeError）
- **保存**: `macro_transformer_scores` へ全置換（`_persist_producer`・`tuning_dry_run` 中は no-op）。`produced_output`／`read_producer_scores` は M-6 と同形。`objective_only` なら OOF の後に早期 return（モデル比較・計測）。表示は M-6 と同じ相対 μ̂（`mu_rel`）で、λ・横軸・R3 ゲート・件数は表示だけのパラメータ
- **しないこと**: 規模の中立化（M-6 で測って採ったもので M-7 では未測定）・探索空間（`tuning_search_space` 無し）・`prediction_snapshots` への写し（`NOT_SNAPSHOT_PRODUCERS`）・`MU_SOURCE_OPTIONS`
- **自動実行**: 月次バッチ（`scripts/run_monthly.py` の `M7_STEP`・毎月1日・WSL2・#1342）が `scripts.refresh_producer --model macro_transformer` で作り直す（`HEAVY_AUTOMATION` は `local:scripts/run_monthly.py`・`PRODUCER_COVERAGE` は watched・鮮度は `max(macro_transformer_scores.created_at)`）。日中キューの `model:macro_transformer` は人が手で作り直すときの経路で、引数は月次と同じ（`tests/test_run_daytime.py` が照合）。事前登録の計測（#1316・2026-11-30）の判定は「比較用で据え置き」で、写し（`prediction_snapshots`）へは昇格するまで入れない
- **所要（実測・2026-11-30・WSL2）**: M-7 の OOF 1 回は 14.9〜16.8 分（`measure:m7-transformer` の種 43・44）。画面のモデル比較は M-7 の分だけ約 15〜17 分伸びる見込み（画面では未計測）。`model:macro_transformer` の所要は `run_daytime.JOBS` の `measured_min` が唯一の源（2026-12-04 に実走から入れた）。月次の予算 `run_monthly.BUDGET_MIN[M7_STEP]` はこれとの余裕を `tests/test_run_monthly.py` が照合する

依存先: `plugins/seq_transformer.py`, `plugins/weekly_sequences.py`, `plugins/macro_snapshots.py`, `plugins/macro_enet.py`（パネルの既定）

## `plugins/seq_transformer.py`

**M-7 の JAX 実装**。plugin 属性を持たない部品（前例は `model_candidates.py`）。

- **jax はモジュールの import 時に読まない**（`plugins` の自動検出は Render でも走る）。`require_jax()` が `jax_import_guard.install()` の後に読み、失敗は `JaxUnavailable`（`RuntimeError`）に包む。`import plugins` で jax が `sys.modules` に入らないことを subprocess のテストで縛る
- `TFConfig`（frozen＝hash 可能）ごとに `_program` を 1 回だけ作る（`lru_cache`・`jax.jit`）。batch の shape を固定し、末尾の不足分は 0 番の行で埋めて重み 0 を付ける（再コンパイルしない）。float32 を明示する（x64 の設定に依存しない）
- 構造・学習の定数（head 数・batch・weight decay・clip・検証の割合・空白の上限・固定回数）はファイル冒頭。**変えるなら事前登録をやり直す**（`docs/prereg/m7-transformer.md` §2 に凍結してある）
- `fit_model`: 財務列の fold 内前処理（`fit_static`／`transform_static`＝`fit_feature_columns`／`transform_feature_row`）→ 答えの前処理（`prepare_target`＝winsorize → 学習月ごとに平均を引く → z）→ `es_month_split` で early stopping の回数を決める → **その回数で全行を学習し直す**。`epochs` を渡すとその回数だけ回す（最終モデル）
- `make_fit_predict`: `walk_forward_cv_monthly(pass_train_groups=True)` へ渡す。例外は `errors` へ積んでから送出する。fold の種は `fold_seed(seed, test 月)`
- テスト: `tests/test_seq_transformer.py`（jax が要るものは CI で必ず走らせる＝jax が無ければ fail・DLL の遮断も fail・#792 の skip 化を繰り返さない）

依存先: jax, `jax_import_guard.py`, `plugins/utils.py`, `plugins/weekly_sequences.py`, `plugins/macro_snapshots.py`（`LABEL_HORIZON_MONTHS`）

## `plugins/weekly_sequences.py`

**M-7 の入力系列**（numpy だけ・jax 不要）。

- `build_weekly_store`: 週次株価（`_WeeklyPX`・出来高つき）を暦の週（月曜＝`week_key`）へ整列し、`ret_z`（週内横断 z）・`vol_z`（自社の過去の週に対する外れの週内横断 z）・`obs` の密配列を作る。先頭に窓の長さ − 1 週の 0 を足しておき、`gather_windows` は添字の計算だけで窓を取る。出来高を読まずに作った行（`_VOLUME_NOT_LOADED`）は ValueError
- **リークしない**: 週の横断統計はその週の値だけ、出来高の基準は累積和の差で過去だけ。月末より後の値（全社・他社とも）を書き換えても窓はビット一致する（`tests/test_weekly_sequences.py::TestNoLeak`）
- `snap_dates_by_ym`: `build_snapshots(return_stock_ids=True)` の行の並びどおりに月末の日付を返す（`month_end_indices` を共有＝build_snapshots を変えない）。ラベルの終値の位置で一致を確かめるテストがある
- `to_patches`: 窓をパッチと観測の mask へ。`check_same_dates`: 2 回の読み込みの日付列の一致

依存先: `plugins/macro_snapshots.py`（`month_end_indices`・`_VOLUME_NOT_LOADED`）, `plugins/utils.py`（`winsorize`）

## `plugins/model_candidates.py`

**兄弟モデル候補メニュー（#372・ADR-0021・探索枠）**。`walk_forward_cv_monthly(fit_predict=…)` 注入点へ差し込む候補の `fit_predict` ファクトリ集約。

- ElasticNet（`ElasticNetCV`＋fold内 `TimeSeriesSplit`）
- ExtraTrees（葉モーメントの全分散分解＋木予測分位の2種予測区間を診断出力）
- Fama-MacBeth 予測ヘッド（`pass_train_groups=True` で月境界を受け、断面定数のマクロ列を自動除外→`recommend_factor_premia.fama_macbeth_regression`／Ridge 版は `average_premia` を共有）
- regime-switch 閾値線形（学習 fold 中央値で VIX 分割・regime 別 Ridge・pooled フォールバック）
- LightGBM・CatBoost（**任意依存**・`requirements-optional.txt`・未導入なら `candidate_available()` が False）
- XGBoost(M-2) 基準線
- 売り専用の候補（候補メニュー `_CANDIDATES` には載せない・使い手は `scripts/sell_mu_source_bakeoff --sell-candidates`）: S1 `make_logistic_bottom_fit_predict`（その月の下位 1/5 に入る確率・#1152）、S2 `make_quantile_enet_fit_predict`（52 週先リターンの下側 20% 点の L1+L2 分位回帰・ピンボール損失を丸めて FISTA で解く・α 1 点あたりの反復に上限・#1158）。どちらも前処理・内側 CV・l1_ratio は M-6 と同じで、違うのは当てる答えだけ

`wrap_macro_pca` はマクロ列だけを **fold 内 PCA** で直交少数因子へ畳む合成可能ラッパー（任意候補に被せられる／`*rest` 素通しで3引数候補にも対応）。前処理は全て学習 fold 内 fit（`fit_feature_columns`/`transform_feature_row` 流用）。

**プラグインではない**（`plugin` 属性を持たないためレジストリ非登録・API 非公開）。

依存先: `plugins/utils.py`, `plugins/macro_snapshots.py`, `plugins/macro_gbdt.py`, `recommend_factor_premia.py`, scikit-learn, (lightgbm/catboost 任意)
