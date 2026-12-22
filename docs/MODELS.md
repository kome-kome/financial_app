# 分析モデル解説

> アプリ内の全分析モデルについて、数式・実装・仮定・限界・参考文献をまとめたドキュメントです。
> 参照元論文のURLは「参考文献」欄に記載しています。
> どのモデルが今の売買に使われていて、外れたモデルが何の条件で戻れるかは [MODEL_REENTRY.md](MODEL_REENTRY.md)（台帳）にあります。
> **初心者向けの噛み砕いた解説（アプリの使い方・画面の読み方・用語集を含む）は `/guide`（`templates/guide.html`）** にあります。本ドキュメント（および `models.html`）は数式・論文中心の技術版です。

---

## 目次

1. [総合リターン予測 → バリュエーション分析へ統合（§3参照）](#1-総合リターン予測--バリュエーション分析へ統合3参照)
2. [業種別OLS回帰](#2-業種別ols回帰)
3. [バリュエーション分析（割安度＋平均回帰＋期待総リターン）](#3-バリュエーション分析割安度平均回帰期待総リターン)
4. [株価リターン予測 → 削除（M-1 §9 へ集約）](#4-株価リターン予測--削除m-1-9-へ集約)
5. [横断的Zスコア正規化](#5-横断的zスコア正規化)
6. [Zスコア重み付けスコアリング（おすすめ銘柄）](#6-zスコア重み付けスコアリングおすすめ銘柄)
7. [バックテスト](#7-バックテスト)
8. [ネットキャッシュ分析（清原達郎式）](#8-ネットキャッシュ分析清原達郎式)
9. [マクロ×リスク-リターン推奨](#9-マクロリスク-リターン推奨)
10. [売り候補ランキング（保有銘柄の売り時）](#10-売り候補ランキング保有銘柄の売り時)
11. [M-2 マクロ×財務 勾配ブースティング（macro_gbdt）](#11-m-2-マクロ財務-勾配ブースティングmacro_gbdt)
12. [M-3 ベイズ状態空間モデル（時変マクロβ DLM・macro_dlm）](#12-m-3-ベイズ状態空間モデル時変マクロβ-dlmmacro_dlm)
13. [M-4 兄弟μ̂スタッキング・アンサンブル（macro_ensemble）](#13-m-4-兄弟μ̂スタッキングアンサンブルmacro_ensemble) **（退役・ADR-0044）**
14. [M-5 マクロ×財務 ランク学習（learning-to-rank・macro_gbdt_rank）](#14-m-5-マクロ財務-ランク学習learning-to-rankmacro_gbdt_rank) **（退役・ADR-0044）**
15. [兄弟モデル候補メニュー（探索枠・model_candidates）](#15-兄弟モデル候補メニュー探索枠model_candidates)
16. [M-6 マクロ×財務 正則化線形（ElasticNet・macro_enet）](#16-m-6-マクロ財務-正則化線形elasticnetmacro_enet)
17. [M-7 時系列 Transformer（値動きの系列＋財務・macro_transformer）](#17-m-7-時系列-transformer値動きの系列財務macro_transformer) **（比較用）**

---

## 共通事項

### 外れ値処理（全モデル必須）

```
winsorize(X, lo=p1, hi=p99)
  → X を [第1百分位, 第99百分位] の範囲にクリップ
```

日本株データは BPS・EPS に p99 の数百倍の外れ値が存在し、無処理では OLS の行列反転が数値的に破綻する（R² が −10³² になる等）。

実装: `plugins/utils.py` の `winsorize()`

### 次元整合性の原則

OLS 係数が経済的に解釈できるためには、説明変数と被説明変数の次元が一致していなければならない。

| ✅ 正しい例 | ❌ 誤った例 |
|---|---|
| EPS/BPS [円/株] → 株価 [円/株] | ROE [%] → 時価総額 [百万円] |
| ログリターン [無次元] → ログリターン [無次元] | 自己資本比率 [%] → 株価 [円] |

詳細: `CLAUDE.md` の「分析モデルの次元整合性（必須）」参照

### OLS実装

正規方程式による解法:

```
β = (X'X)⁻¹ X'y
```

実装: `plugins/utils.py` の `ols()`。`numpy.linalg.lstsq`（SVD ベース）による
最小二乗解を採用しており、Gauss-Jordan 消去法より条件数の悪い行列で数値的に
安定。返り値に `rank` と `condition_number` を含む。

#### 詳細診断版（`ols_with_diagnostics()`）

`statsmodels.OLS` を利用した詳細統計診断付き OLS。標準の `ols()` に加えて:

- **Durbin-Watson 統計量**: 残差自己相関の検定（1.5〜2.5 で問題なし）
- **Jarque-Bera 検定**: 残差正規性（歪度・尖度を含む）
- **F 統計量・p 値**: モデル全体の有意性検定
- **HC3 ロバスト標準誤差**: 不均一分散に対応した SE（`cov_type="HC3"`）

業種別 OLS の結果に `diagnostics` フィールドとして含まれる（→ モデル2「診断出力」節参照）。

#### 係数の有意性（標準誤差・t統計量・p値）

各係数 β_i に対し以下を返す:

```
σ²       = SSE / (n - p)                ← 残差分散
Var(β_i) = σ² × [(X'X)⁻¹]_{ii}          ← 係数の分散
SE(β_i)  = √Var(β_i)                    ← 標準誤差
t_i      = β_i / SE(β_i)                ← t統計量
p_i      = 2 × (1 − Φ(|t_i|))           ← 両側p値（df ≥ 30）
```

ここで df = n − p。p 値の計算には `scipy.stats.t.sf` を使用しており、
df < 30 の小サンプル領域でも正確（旧 Pure Python 実装の正規近似 + Cornish-Fisher
補正からの置換済み）。

慣例的に p < 0.05 を「有意」とみなす。業種別OLSの結果には
`n_significant_features`（p < 0.05 の説明変数数）が併記される。

#### 多重共線性チェック（VIF・Pearson相関）

実装: `plugins/utils.py` の `check_collinearity()`

```
VIF_i = 1 / (1 - R²_i)
  ここで R²_i は特徴量 i を残りの特徴量で回帰したときの決定係数
```

慣例的に **VIF > 10** または **|Pearson r| > 0.9** で多重共線性ありと判断
（Kutner et al. 2005, *Applied Linear Regression Models*）。

業種別OLS結果に `collinearity_warnings.high_corr_pairs` /
`high_vif` が含まれる。閾値超過があれば変数の削減・正則化（Ridge 等）を検討する。

#### Ridge 回帰（L2 正則化）

実装: `plugins/utils.py` の `ridge_regression()`（`sklearn.linear_model.RidgeCV` 経由）

```
β_ridge = arg min ‖Xβ - y‖² + α‖β‖²
```

最適 α は一個抜き交差検証（LOO・`RidgeCV(cv=None)`）で、`1e-3`〜`1e3` を1桁10点に刻んだ対数格子61点（`plugins.utils.RIDGE_ALPHAS`）から選択。
1桁刻みの7点だった間は、多くの業種で LOO 誤差の谷が平坦なため桁違いの候補がほぼ同点になり、数社の入力変化で α が10倍・100倍へ跳んで
業種全体の gap_ratio が一晩で動いた（#761・[ADR-0064](adr/0064-ridge-alpha-candidates-are-a-fine-log-grid.md)）。細分は旧7点を含むので LOO 誤差は悪化しない。
LOO は行の並び順に依存しない（以前のシャッフルなし KFold は fold が並びで決まり、同じデータでも業種ごと
α と gap_ratio が夜ごとに変わった・#697・[ADR-0058](adr/0058-ridge-alpha-is-chosen-by-loo.md)）。
業種別 OLS の `regularization="ridge"` パラメータで切替可能。多重共線性が顕著な業種
（VIF > 10 や |相関| > 0.9）では予測安定性が向上する反面、係数の統計推論
（SE / t / p 値）は伝統的に定義されないため NaN を返す。

---

## 1. 総合リターン予測 → バリュエーション分析へ統合（§3参照）

**旧実装ファイル**: `plugins/total_return.py`（廃止）

旧「総合リターン予測」は独自のプール OLS（全市場一括＋業種ダミー）で理論株価を推定し、
上昇余地＋配当利回りを総合リターンとしてランキングしていた。この OLS エンジンは
**業種別OLS（§2）**と二重化していたため統合し、本モデルは廃止した（ADR-0001）。

- 理論株価の推定は **業種別OLS（§2）1本**に集約（業種内回帰でプール回帰より精緻）。
- 「期待総リターン＝乖離率＋配当利回り」というランキングは **バリュエーション分析（§3）**へ吸収し、
  `gap_ratio` seam ＋ 配当利回りから算出する（独自 OLS 不要）。
- implied P/E・P/B は **予測株価 ÷ EPS・BPS** で銘柄ごとに復元する（プール回帰の β 係数解釈は失うが、業種別係数で代替）。

理論的背景（Ohlson 残余利益モデル）は §2・§3 の per-share 回帰に引き継がれている。

### 参考文献

- **Ohlson, J.A. (1995)**. "Earnings, Book Values, and Dividends in Equity Valuation." *Contemporary Accounting Research*, 11(2), 661–687.
  → https://doi.org/10.1111/j.1911-3846.1995.tb00461.x
- **Feltham, G.A. & Ohlson, J.A. (1995)**. "Valuation and Clean Surplus Accounting for Operating and Financial Activities." *Contemporary Accounting Research*, 11(2), 689–731.
  → https://doi.org/10.1111/j.1911-3846.1995.tb00462.x

---

## 2. 業種別OLS回帰

**実装ファイル**: `plugins/sector_ols.py`

### 概要

業種ごとに独立して OLS 回帰を実行し、Ohlson モデル拡張型で**株価（円/株）を推定**する。全業種一括ではなく業種内でモデルを構築することで、業種間の P/E・P/B 構造差の影響を排除する。

**次元整合性の構造的強制（CLAUDE.md 制約）**: 目的変数は `stock_price [円/株]` 単一に固定、説明変数は per-share [円/株] のみ。UI/API レベルで他の組み合わせを選べないようにすることで、係数 β を「implied 倍率」として経済的に解釈可能な状態に保つ。

### モデル定式化

業種 s 内で独立に実行（Ohlson 拡張型）:

```
ŷₛ_norm = β₀ + Σⱼ βⱼ · Xₛⱼ_norm        y = stock_price [円/株]
                                         Xⱼ = per-share 財務金額 [円/株]
```

各変数は業種内で個別に winsorize & z-score 正規化:

```
Xₛⱼ_norm = (Xₛⱼ_winsorized − μₛⱼ) / σₛⱼ
```

**乖離率の定義**:

```
gap_ratio = (ŷ_raw − y_actual) / y_actual × 100  [%]

gap_ratio > 0: 予測 > 実際 → 割安（市場が過小評価）
gap_ratio < 0: 予測 < 実際 → 割高（市場が過大評価）
```

### 説明変数（全項目 [円/株] per-share）

説明変数のキーは 2 系統:

- **DB永続 per-share**（公式開示値・株数除算不要）: `pl_eps`, `bs_bps`, `dps`
- **派生 per-share（`ps_*` プレフィックス）**: 絶対額カラム ÷ 発行株数 を実行時計算

**発行株数の推計式**:

```
shares = bs_total_equity / bs_bps     （plugins/utils.py の shares_outstanding）
ps_<feat> = <絶対額カラム> / shares     [円/株]
```

`bs_bps` または `bs_total_equity` が NULL/0 の銘柄は株数推計不能のため、業種別 OLS の集計対象から自動的に除外される。

**デフォルト10項目**（PL/BS/CF を網羅）:

| カテゴリ | キー | 元カラム / 説明 |
|---|---|---|
| PL（公式） | `pl_eps` | EPS 公式値 |
| BS（公式） | `bs_bps` | BPS 公式値 — Ohlson モデル中核 |
| 還元（公式） | `dps` | 1株配当 公式値 |
| PL（派生） | `ps_revenue` | `pl_revenue / shares` 売上トップライン |
| PL（派生） | `ps_gross_profit` | `pl_gross_profit / shares` 粗利 |
| PL（派生） | `ps_operating_profit` | `pl_operating_profit / shares` 本業収益 |
| BS（派生） | `ps_total_assets` | `bs_total_assets / shares` 企業規模 |
| BS（派生） | `ps_total_liabilities` | `bs_total_liabilities / shares` 負債規模 |
| CF（派生） | `ps_operating_cf` | `cf_operating_cf / shares` 実キャッシュ創出力 |
| CF（派生） | `ps_free_cf` | `cf_free_cf / shares` 株主還元原資 |

**派生 per-share の全選択肢**（PL/BS/CF の絶対額カラムを網羅、`ps_*` プレフィックス）:

- PL: `ps_revenue`, `ps_cost_of_sales`, `ps_gross_profit`, `ps_sga`, `ps_rd_expenses`†, `ps_operating_profit`, `ps_depreciation`†, `ps_nonoperating_income`, `ps_ordinary_profit`, `ps_extraordinary_income`†, `ps_extraordinary_loss`†, `ps_pretax_profit`, `ps_net_income`
- BS資産: `ps_total_assets`, `ps_current_assets`, `ps_receivables`, `ps_inventory`, `ps_cash`, `ps_noncurrent_assets`, `ps_buildings`, `ps_machinery`, `ps_ppe_total`†, `ps_intangible_assets`, `ps_investments_other_assets`†, `ps_investment_securities`
- BS負債: `ps_total_liabilities`, `ps_current_liabilities`, `ps_payables`, `ps_noncurrent_liabilities`, `ps_short_term_debt`, `ps_long_term_debt`, `ps_bonds_payable`
- BS純資産: `ps_total_equity`, `ps_paid_in_capital`, `ps_retained_earnings`
- CF: `ps_operating_cf`, `ps_investing_cf`, `ps_financing_cf`, `ps_free_cf`, `ps_net_change_cash`, `ps_capex`

**† C2 収集列の結線**（研究開発費 `pl_rd_expenses` / 減価償却費 `pl_depreciation` / 有形固定資産合計 `bs_ppe_total` / 投資その他の資産合計 `bs_investments_other_assets` / 特別損益 `pl_extraordinary_income`・`pl_extraordinary_loss`）を per-share 派生として選択可能にした。**デフォルト10項目には含めない**（選択肢としてのみ提供）。理由は次の2点:
- **欠損による標本縮小**: sector_ols は選択した全特徴量が non-null の銘柄のみを集計するため、欠損が広い列（特別損益は JGAAP 専用で IFRS/US-GAAP 連結は概ね null、研究開発費は非研究開発企業で null）をデフォルトに入れると業種ごとの標本が激減する。
- **多重共線性**: per-share 11 項目以上で VIF>10 が頻発するため、C2 列は「研究開発集約度・資本集約度を見たい業種で明示選択し、必要に応じ Ridge 併用」という運用を推奨。

### 予測値の DB 書き込み

OLS で予測した株価 `ŷ_pred [円/株]` を、互換性のため `predicted_market_cap [百万円]` へ換算保存:

```
predicted_market_cap = ŷ_pred / stock_price × market_cap     [百万円]
```

`stock_price` または `market_cap` が欠損している銘柄は `predicted_market_cap` を上書きしない（DB に NULL のまま、または旧値保持）。`gap_ratio` は `ŷ_pred` と実 `stock_price` の比較で常に算出される。

### 実行条件

- 業種内のサンプル数 ≥ `min_samples`（デフォルト: 5社）でなければスキップ
- 各銘柄に発行株数が必要。`issued_shares`（XBRL 直接値・fill率100%）を優先し、欠損時のみ `bs_total_equity ÷ bs_bps` で推計する（`plugins/utils.shares_outstanding`）。どちらでも株数を求められない銘柄のみ対象外（`bs_bps` 欠損だけでは除外されない）
- **期末後分割の年の行は基準の遅れを当ててから使う**（#758・ADR-0055 決定4-12）: その行は株価と `pl_eps` / `bs_bps` が分割後の基準なのに、期末の `issued_shares` と（多くの社で）`dps` が分割前のまま残る。`ps_*` の分母（XBRL の期末株数）に株数の遅れ（`split_adjustment_factors.shares_lag`）を掛け、`dps` を配当の遅れ（`dps_lag`）で割って、1行の中の基準を揃える
- **説明変数の自動ドロップ**: 説明変数は「選択列が1つでも NULL の銘柄を AND 除外」する仕様のため、欠損列を重ねると全銘柄が除外され 0 業種に潰れる。これを2段階で防ぐ:
  1. **全業種一括**（`_select_features`）: 母集団での欠損率が `MAX_FEATURE_MISSING_RATE`（50%）超の列を全業種から除外。結果の `dropped_features` で返し、画面に警告表示する
  2. **業種単位**（`_sector_feature_sets`・パラメータ `sector_missing_rate`・既定 30%）: 業種内欠損率が閾値超の列を**その業種の回帰からのみ**除外する。なお `min_samples` に届かない業種は、欠損の多い列から1つずつ貪欲に除外して届くか試す。結果は業種ごとの `sector_stats[].features` / `sector_stats[].dropped_features` と要約 `sector_dropped_features` で返す
- **無配の 0 埋め**（`ZERO_FILL_FEATURES` = `{dps}`・パラメータ `zero_fill_no_dividend`・既定 ON）: XBRL は配当が無い場合そもそもタグを出さないため、**無配（真の0）と未収集が同じ NULL に潰れる**。`dps` の NULL は 0 [円/株] として回帰へ入れる

> **なぜ業種単位の除外が要るか（Issue #434・ADR-0027）**: 銀行業は「売上高 / 売上総利益 / 営業利益」が業種内 100% 欠損（会計上そもそも概念が無い）だが、母集団全体では欠損率 3.8% / 7.7% / 1.4% に過ぎず、全業種一括の 50% 閾値では救えない。結果として AND フィルタが銀行・証券・保険・陸運・電気ガス等を**業種ごと**分析対象外にしていた。業種別に別の β を推定する本モデルでは、採用列も業種別で構造的に整合する（業種横断で同じ列である必要はない）。
>
> 同様に `dps` の NULL は**無配企業＝再投資型／赤字企業に偏る系統的バイアス**だった。本番実測（2026-08-03・`dps` NULL 662社）を同一年度の FY 開示 `statement_disclosure.div_ann` と突合したところ「実績配当 > 0 なのに `dps` が NULL」は 1社（0.2%）のみで、残りは真の無配。2案の併用でカバレッジは 2,882 → 3,619社（+25.6%・母集団 3,874社に対し 74.4% → 93.4%）。実測手順は `scripts/measure_sector_coverage.py`

### 仮定・限界

- 業種分類はJPX上場会社一覧（TSE 33業種）による。分類の粒度が粗いため、同業種内でもビジネスモデルの差異が大きい場合がある
- 株数は `issued_shares`（XBRL 直接値）を優先し、推計（`bs_total_equity ÷ bs_bps`）は欠損時のフォールバックだけ。推計は IFRS/JGAAP 定義差、期中増資、優先株・転換社債存在時に誤差が生じる
- 業種内ドロップにより**業種ごとに説明変数の集合が異なりうる**。同じ `gap_ratio` でも業種によって「何を織り込んだ理論株価との乖離か」が変わるため、業種横断のランキングでは採用列の差を意識する（画面の業種別 R² サマリーに除外列を表示）
- per-share 10項目以上選択時は PL同士・BS同士の比例関係から VIF>10 が頻発する。`check_collinearity` の警告が出た業種では Ridge への切替を強く推奨
- `gap_ratio` の収束予測には統計的根拠がない（→ [バリュエーション分析](#3-バリュエーション分析割安度平均回帰期待総リターン) を参照）
- 乖離分析（gap_analysis）は本プラグインの実行後でなければ利用不可

### 参考文献

- **Fama, E.F. & French, K.R. (1992)**. "The Cross-Section of Expected Stock Returns." *Journal of Finance*, 47(2), 427–465.
  → https://doi.org/10.1111/j.1540-6261.1992.tb04398.x
- **Greene, W.H. (2018)**. *Econometric Analysis* (8th ed.). Pearson Education.

---

## 3. バリュエーション分析（割安度＋平均回帰＋期待総リターン）

**実装ファイル**: `plugins/gap_analysis.py`（内部 slug・`/api/gap-analysis` は後方互換で維持。表示ラベルは「バリュエーション分析」）

### 概要

業種別OLS（§2）が推定した理論値と実際値の乖離率（割安度）を起点に、バリュエーション系の
出力を一括で出すハブ。3 つの出力を持つ:

1. **割安度**: `gap_ratio`（業種内 OLS 理論株価との乖離率 [%]）
2. **平均回帰タイミング**: OU 過程の離散時間版 **AR(1) を MLE 推定**して半減期を計算（履歴不足はヒューリスティックにフォールバック）
3. **期待総リターン**: `gap_ratio + 配当利回り`（旧「総合リターン予測」§1 を吸収）

旧 total_return の独自 OLS は廃止し、理論株価は業種別OLS の seam から得る（OLSエンジン1本化・ADR-0001）。

### 乖離率（業種別OLSで計算済み）

```
gap = gap_ratio  [%]  （sector_ols.py が regression_results.gap_ratio に保存。読取は financial_metrics VIEW 経由）
```

### 期待総リターンと implied 倍率（旧 total_return 吸収）

`gap_ratio`[%] と配当利回り[%] は同次元なので加算できる。理論株価は `gap_ratio` から復元する:

```
予測株価   = 実株価 × (1 + gap_ratio / 100)            [円/株]
期待総リターン = gap_ratio + 配当利回り                  [%]   （sort=total_return でこの順に表示）
implied PER = 予測株価 ÷ EPS,   implied PBR = 予測株価 ÷ BPS
```

- 配当利回りは VIEW 由来。異常値ガードとして 30% 超は 0 とみなす。
- `min_div_yield`（%）で最低配当利回りフィルタ（0=フィルタなし）。
- プール回帰の β 係数（市場全体の implied 倍率）は失うが、業種別係数（§2）で代替する。

### 半減期推定: AR(1) MLE（推奨パス）

各銘柄の年次 `gap_ratio` 履歴（≥ 8 観測）に対し statsmodels の ARIMA(1, 0, 0) を fit:

```
x_t = c + φ x_{t-1} + ε_t,   ε_t ~ N(0, σ²)
平均回帰条件: 0 < φ < 1
half_life = -ln(2) / ln(φ)  [年]
```

実装は `_estimate_ar1_half_life_years()`。推定値の妥当性チェック:
- `0 < φ < 1`（平均回帰条件）
- `0.25 年 ≤ half_life ≤ 20 年`（極端な推定値を除外）

満たさない場合は **None を返し、ヒューリスティックにフォールバック**。

### フォールバック: ヒューリスティック（履歴不足時）

履歴 < 8 観測または AR(1) 推定が失敗した銘柄に対する旧式の計算:

```
half_life = max(6, min(24, |gap| / 2))  [ヶ月]
```

n ヶ月後の期待乖離率（両ケース共通、指数減衰）:

```
gap_t = gap₀ × exp(−ln(2) / half_life × t)
```

収束スコア（参考値）:

```
conv_score₁₂ₘ = max(5, min(95, 50 + gap₀ × 0.8))  [0–100スケール]
```

### 出力フィールド

各レコードに `method`（"ar1" / "heuristic"）、`ar1_phi`、`n_history`、`half_life_months` を併記。
レスポンス全体に `n_ar1_estimated` / `n_heuristic_fallback` のサマリを返す。

### OU過程との対応

連続時間 OU 過程:

```
dX_t = κ(θ − X_t) dt + σ dW_t,   half_life = ln(2) / κ
```

離散時間 AR(1) との対応: `φ = exp(-κ Δt)` で、Δt = 1 年とすると `κ = -ln(φ)`。

### 参考文献

- **Ornstein, L.S. & Uhlenbeck, G.E. (1930)**. "On the Theory of the Brownian Motion." *Physical Review*, 36(5), 823–841.
  → https://doi.org/10.1103/PhysRev.36.823
- **Elliott, R.J., van der Hoek, J., & Malcolm, W.P. (2005)**. "Pairs trading." *Quantitative Finance*, 5(3), 271–276.
  → https://doi.org/10.1080/14697680500149370
- **Vasicek, O. (1977)**. "An equilibrium characterization of the term structure." *Journal of Financial Economics*, 5(2), 177–188.
  → https://doi.org/10.1016/0304-405X(77)90016-2

---

## 4. 株価リターン予測 → 削除（M-1 §9 へ集約）

**旧実装ファイル**: `plugins/price_predictor.py`（削除）

旧「株価リターン予測」は価格テクニカル特徴量（MA乖離・ボラティリティ・RSI・ATR）＋財務比率を OLS で N 日先（5/20/60日）リターンへ回帰する最古の予測器だった。中核（線形 OLS によるファンダ由来のリターン予測）は **M-1 マクロ×リスク-リターン推奨（§9）** が上位互換で吸収しており、固有のテクニカル特徴量・短期ホライズンはプロジェクトの目的（ファンダメンタル＋マクロ）から外れた「おまけ」であったため、役割が重複する劣化版として削除した（ADR-0005）。リターン予測そのものは比較ファミリー M-1（線形）／M-2（非線形）／M-3（時変）が 52 週ホライズンで担う。

---

## 5. 横断的Zスコア正規化

**実装ファイル**: [sql/financial_metrics_view.sql](../sql/financial_metrics_view.sql)（`financial_metrics` VIEW の窓関数 `PARTITION BY year`。列に保存せず読むたびに計算する）

### 概要

財務指標を年度別に横断的な Zスコアに変換する。これにより異なる企業間で指標の相対的な優劣を比較可能にする。

**注意**: ここでの「Zスコア」は標準化スコア（standard score）であり、倒産予測のための **Altman の Z スコア（1968）とは無関係**。

### 数式

年度 y の企業 i に対して:

```
z_field_i = (field_i − μ_y) / σ_y

μ_y = mean({ field_j : field_j ≠ NULL, year(j) = y })
σ_y = stdev({ field_j : field_j ≠ NULL, year(j) = y })
```

式の外に、VIEW が持つ条件が 2 つある（正本は [sql/financial_metrics_view.sql](../sql/financial_metrics_view.sql) の `z_*`）。

- 年度 y で値のある社が 2 社未満なら、`z_field_i` は NULL（1 社だけの年度では Zスコアを出さない）
- σ_y は標本標準偏差（`STDDEV_SAMP`）。σ_y = 0（年度内の値がすべて同じ）なら 1.0 で割る。このとき偏差もすべて 0 なので `z_field_i` は 0 になり、0 除算にはならない

業種内Zスコア（`z_roe_sec` / `z_op_margin_sec`）は同じ式を年度×業種（`PARTITION BY year, industry`）の中で計算し、上の 2 つの条件も同じ。業種が NULL の行は 1 つの群にまとめて計算される。

### 正規化対象フィールド

| 元フィールド | Zスコアフィールド | 内容 |
|---|---|---|
| `pl_revenue` | `z_revenue` | 売上高 |
| `op_margin` | `z_op_margin` | 営業利益率 |
| `roe` | `z_roe` | ROE |
| `equity_ratio` | `z_equity_ratio` | 自己資本比率 |
| `cf_ratio` | `z_cf_ratio` | 営業CF/売上比 |
| `pl_eps` | `z_eps` | EPS |
| `de_ratio` | `z_de_ratio` | D/Eレシオ＝有利子負債 ÷ 純資産。有利子負債は借入金と社債の和でリース債務を含まない（構成要素は [`interest_bearing_debt`](../sql/financial_metrics_view.sql)・#926）。銀行業・保険業は空欄 |
| `nc_ratio` | `z_nc_ratio` | ネットキャッシュ比率（清原式、モデル 8 参照）|

### 年度別計算の理由

異なるマクロ環境（金融緩和期・引き締め期等）の年度を混在させると、比較が無意味になる。例えば低金利期は全体的に PER が高いため、同じ企業でも年度をまたいで比較するとバイアスが生じる。

### 仮定・限界

- 全上場銘柄を同一母集団として正規化する（業種固定効果なし）。業種間で指標の分布が大きく異なる場合、業種内での相対評価が歪む可能性がある
- 正規化後のZスコアは異なる年度間でも比較可能だが、年度ごとに計算しているため分布の形状は年度によって異なる

### 参考文献

（標準スコアは統計学の基礎知識であり、特定の論文を参照するものではない）

- **Altman, E.I. (1968)** の Zスコアとは別概念であることに注意:
  Altman, E.I. (1968). "Financial Ratios, Discriminant Analysis and the Prediction of Corporate Bankruptcy." *Journal of Finance*, 23(4), 589–609.
  → https://doi.org/10.1111/j.1540-6261.1968.tb00843.x

---

## 6. Zスコア重み付けスコアリング（おすすめ銘柄）

**実装ファイル**: `plugins/recommend.py`

### 概要

各指標の Zスコアを重み付け線形結合してスコアを計算し、企業をランキングする。事前定義された 4 プリセットまたはカスタムウェイトを使用できる。

### スコア計算式（スケール整合）

VIEW の `z_*`（年度窓の Z）と `gap_ratio`（単位は％で Z ですらない）が混在し、**そのまま線形
結合すると「重み 1.0」の実効的な影響力が列間で最大 73倍違う**（#469 の実測）。CLAUDE.md
「次元整合性」に従い、**その断面の候補集団全体で winsorize（p1–p99）→ z 標準化**してから
合成する（#509・`fit_view_metric_stats` → `standardize_metric`。ADR-0071 まで §10 の売り候補ランキングも
同じ方式だった）。

```
score_i = Σⱼ∈present (weight_j × z_metric_j_i) / Σⱼ∈present |weight_j|

z_metric_j_i : 企業 i の指標 j の候補集団標準化値（±5 クリップ）
weight_j      : 指標 j の重み（ユーザー設定）
present       : 企業 i において値が NULL でない指標の集合
```

**weighted mean** で計算するため、指標カバレッジが異なる銘柄を公平に比較できる
（旧実装の単純和では値が揃った銘柄が有利だった）。

**標準化の対象は「VIEW 列かどうか」ではなく「同じスコア合成へ入るかどうか」**。`gap_ratio` も
対象に含める一方、`z_momentum` / `mu` は算出側（`compute_momentum_z` / `compute_mu_z`）が
既に期内標準化しているので**通さない**（二重標準化しない）。境界は `VIEW_METRICS`
（`METRICS` − `RUNTIME_METRICS`）が一元的に持つ。**画面に出る指標値（`results[].detail`）は
生値のまま**で、変わったのはスコアの合成単位だけ。

母集団は `latest_year_subq` が返す各社の最新年度で、**会計年度が混ざる**（実測 2025年度 33.5% /
2026年度 66.5%）。これは決算期の違い（12月期・9月期 vs 3月期）であって鮮度の差ではなく、
**年度別に標準化し直さない**（#520 で実測して決着・[ADR-0008](adr/0008-recommend-factor-premia-fama-macbeth.md) の 2026-08-25 追記）。

### カバレッジフィルタ

```
coverage_i = Σⱼ∈present |weight_j| / Σⱼ |weight_j|
```

`min_coverage`（デフォルト 0.5）未満の企業はランキングから除外する。
`min_coverage = 1.0` を指定すれば全指標が揃った企業のみが対象になる。

### デフォルトプリセット

| プリセット | z_roe | z_op_margin | z_revenue | z_cf_ratio | z_equity_ratio | z_eps | gap_ratio | z_de_ratio | z_momentum |
|---|---|---|---|---|---|---|---|---|---|
| バランス型 | 1.0 | 1.0 | 0.8 | 0.8 | 0.5 | — | 0.5 | — | 0.5 |
| 成長重視 | 0.5 | 0.5 | 2.8 | 0.5 | — | — | 0.5 | — | — |
| 割安重視 | 1.0 | 1.0 | — | — | 0.5 | — | 2.0 | — | — |
| 高収益重視 | 2.0 | 2.0 | — | 1.0 | 0.5 | — | — | — | — |

`gap_ratio` は業種別OLS乖離率であり、「割安度」の指標として機能する（正値 = 割安）。

プリセットは**どれも `mu`（μ̂）重みを持たない**（下記「μ̂ の opt-in 結線」）。

この4プリセットは**性能最適ではない**——位置づけと rank-IC の実測値は本節末尾の
「仮定・限界」（本節末尾）を参照（#513）。**成長重視だけは walk-forward で推定した重みを反映済み**
（#546・[ADR-0059](adr/0059-preset-weights-are-re-estimated-walk-forward-keeping-their-order.md) 追記。
推定の比 2.504 : 0.449 を分析画面スライダーの 0.1 刻みに乗せて 2.8 : 0.5）。

`z_momentum` は他指標と異なり `financial_metrics` VIEW の列ではなく、`plugins/recommend.py::
compute_momentum_z()` が実行時に計算する（sell_ranking の `_resolve_metric` と同じ方式）。
12-1モメンタム（直近1ヶ月を除く12ヶ月の log リターン、`plugins/utils.py::
get_momentum_return()`）を候補集団横断で winsorize → Zスコア化する。価格データは週次更新
（`StockPriceWeekly`）で他指標の年度カデンスと異なるため、VIEW の年度別 WINDOW 関数には
乗せず都度計算する。[バックテスト](#7-バックテスト) の as-of 検証では `start_date` 以前の
価格のみを参照するためリークしない。

### μ̂（期待リターン）の opt-in 結線（Issue #423 子4・ADR-0030）

`mu` は M-1〜M-6 が推定する期待リターン μ̂ を買い推奨へ入れるための指標で、`z_momentum` と同じく
VIEW 外の実行時計算（`plugins/recommend.py::compute_mu_z()`）。読み出しは sell_ranking と同じ
producer 契約（ADR-0004 の `read_producer_scores`）を流用する。

- **既定は OFF**。`mu_source` の既定は `None`、上表の4プリセットは `mu` 重みを持たない
  ＝既定経路の結果は従来と同一で、producer への問い合わせも起きない。
- **`mu` に重みを付けるときは `mu_source`（M-1/M-3/M-6）を必ず指定する**。未指定なら
  400 で reject する（黙って欠測扱いにすると「重みを付けたのに効いていない」ことが画面から
  分からないため）。producer 未実行のときは μ̂ を外して継続し、`mu_available=false` で明示する。
- μ̂ は週次リターン[小数]で `z_*` と2桁スケールが違うため、**候補集団内で winsorize→Zスコア化**
  してから加重する（母集団は `z_momentum` と同じ「フィルタ適用後の候補集団」）。
- **[バックテスト](#7-バックテスト) は `mu` を含む重みを reject する**。producer スコアは最新
  スナップショット1断面しか持たず `months_ago` 時点の μ̂ を復元できないため。μ̂ 自体の時系列
  評価は [M-1〜M-6 の OOF バックテスト](#9-マクロリスク-リターン推奨) が担う。

買い側 rank-IC は M-6 > M-2 > M-1 の順（2026-07 の 43ヶ月パネル・#447 の先読み是正と #411 の学習窓延伸より前の実測。値は ADR-0022）だが、これは **μ̂ 単体の
順位相関**であって合成スコアにおける最適重みではない。既定へ入れるには [ADR-0028](adr/0028-freshness-limits-from-measured-release-lag.md)
の昇格ゲート（増減どちらの向きも補正後 α を通る実測）が要る（**既定 OFF にした決定そのものは
[ADR-0030](adr/0030-buy-side-mu-wiring-default-off.md)**。ゲートの規則が 0028・現在の状態が
0030 で、この文は両方に依存する）。

### 統計的最適化プリセット（Fama-MacBeth 断面回帰）

4プリセットは直感的なヒューリスティックだが、「統計的最適化」プリセットのみ
Fama & MacBeth (1973) の断面回帰でデータ駆動に推定した重みを使う（`recommend_factor_
premia.py`・ローカル専用CLI・Issue #271）。手順:

1. 月末スナップショットごとに横断面 OLS を実行する:
   `return_i,t+52w = Σ_k b_k,t・z_k,i,t + e_i,t`
   （目的変数・母集団・fold は [M-1/M-2/M-3](#9-マクロリスク-リターン推奨) と共有。
   `plugins/macro_snapshots.py::build_snapshots()` を無改修で再利用）。
2. 各因子の時系列平均 `b_k = mean(b_k,t)` をプリセット重みとする。
3. 52週先リターンを毎月ずらして観測するオーバーラップに起因する自己相関を
   Newey-West（HAC）標準誤差で補正し、t統計量とあわせて記録する。

`plugins/utils.py::walk_forward_cv_monthly`（M-1が使う pooled panel OLS＝複数月をプールして
単一の OLS を学習）とは異なり、期間ごとに別々の断面 OLS を行う点が Fama-MacBeth の本質
（設計判断の詳細は ADR-0008）。永続化は `macro_beta_inference.py` と同じ producer/consumer
分離（バッチ→`recommend_factor_premia`テーブル→`plugins.recommend.resolve_weights()`が読む）。
バッチは **ローカル月次バッチ `scripts/run_monthly.py` の `factor_premia` ステップ**
（毎月1日 JST 01:00・タスクスケジューラ・#504）で自動更新する。GHA の cron は #503 の正本反転で
停止した。Fama-MacBeth の推定は月末スナップショットの積み上げなので、1ヶ月で増える新情報は
「期間が1つ増える」ことだけ＝月次で過不足ない。**未算出（テーブル空）ならバランス型へ
graceful degrade** する。

**単位の陳腐化は構造的に止まる（#517・ADR-0039）**。永続化行は推定に使った断面前処理の世代
`preprocess_version` を持ち、`get_dynamic_preset` は `plugins/utils.py::PREPROCESS_VERSION` と
一致しない行を**採らずバランス型へ倒す**。是正前は世代印が無く、#509 のコミット（2026-08-21
15:21 JST）から本日までの間、**旧・生スケールの重み × 新・標準化済みの特徴量**という昇格ゲートが
一度も測っていない組み合わせが本番に出ていた（61期の実測で rank-IC **−0.0881**。再走後は
**+0.0959**、フォールバック先のバランス型でも **+0.0211** で、どちらも壊れた状態より有意に良い）。

**止まるのは「単位」だけで「鮮度」ではない**。世代が同じまま何ヶ月も古いランは、これまでどおり
静かに使われる。データ鮮度は月次バッチが担保し、走らなかったことの検知は `app_settings` の足跡
（`monthly_last_run` / `monthly_last_success`）が担う。2026-08-08 の実測（**#509 の是正前**）で有効期間 61・
有意な因子は `z_revenue`（t=+4.87）のみ、`z_eps` は b=−3.28（t=−1.07）と有意でない係数が最大の
重みを持っていた。この係数爆発は多重共線性そのものではなく**前処理（winsorize）の欠落**が
主因で、是正後の重みは下記のとおり単位が変わる（経緯は ADR-0008 の 2026-08-21 追記）。

**是正前のこのプリセットは rank-IC が負だった**（61期・−0.0807）。`z_eps` の −3.3367 が支配して
いたためで、#509 の是正後は同じ推定手続きで +0.0175 へ落ち着き、rank-IC は **+0.0960** へ反転する
（in-sample・共通期ペアリングの定常ブートストラップ・詳細は ADR-0008）。**手動4プリセットのうち
rank-IC が正なのは成長重視とバランス型だけ**（値は下記「仮定・限界」）で、割安重視・高収益重視は是正の前後を
問わず負（いずれも #546 で成長重視の重みを推定値へ差し替える前の値）。手動プリセットの重みが是正後のスケールに
合っていない件は #546 で扱い、OOF で補正後 α を通った成長重視だけを反映した（ADR-0059 追記）。

**これらの値は `python -m scripts.preset_ic_gate` で再現できる**（#529・ADR-0041）。#509 / #517 の
実測はどちらもアドホックなスクリプトで行われていたが、実体を置いて全記録値を差 ≤0.0003 で再現
済み。読むときの注意が2つある: **並ぶ p=0.001 はブートストラップの下限**（`2/(n_boot+1)`）で
それ以上小さい p を意味しない、**割安重視の rank-IC は重みの一部を測っていない**（何割か・なぜかは
下記「仮定・限界」）。実体側はこの測れていない重みの比率を表に出し、既定では 20% 超の行を判定から外す。

**第1段階は期内 winsorize→標準化してから解く（Issue #509）**。`plugins/utils.py::
fit_feature_columns`（p1-p99 クリップ＋zscore・切片列付き）を通すので、**係数の単位は
「1sd あたり」**。是正前は VIEW の `z_*` を生スケールのまま解いており、共通分母 `pl_revenue`
がゼロ近傍の1社に支配された列が巨大な係数を生んでいた（`z_eps` = −3.34・p=0.29 が唯一有意な
`z_revenue` の 239倍）。#469 の実測では **winsorize+標準化した素の OLS が Ridge とほぼ同じ答え**
を出す（`z_eps` −3.3367 → +0.0175）＝効いていたのは L2 ではなく前処理だった。

**縮小推定との比較手段（Issue #469）**: `python recommend_factor_premia.py --estimator ridge`
で第1段階だけを RidgeCV（L2）へ差し替えた推定を表示できる（第2段階の Newey-West 平均は
共有）。前処理は両者共通なので**係数はそのまま並べて比較できる**（差は L2 の有無だけ）。
ridge は `--persist` と併用できず（DB 接続前に終了する）、既定を入れ替えるには ADR-0028 の
昇格ゲートが要る。CLI は共線性診断として期別の設計行列条件数（median / max）も出す。

**`gap_ratio` は回帰対象から除外**する。`gap_ratio`（sector_ols依存）の非NULL率は本番DBで
2020〜2024年度=0%・2025年度以降=67%超と極端に偏っており、含めると有効期間が直近2ヶ月分
しか残らず統計的に無意味になるため（実データ検証で判明・ADR-0008）。「統計的最適化」
プリセットは残り7指標＋z_momentumの重みのみを持つ（月次の `--persist` はこの既定のパネル）。評価用には、月末ごとの**時点再現**で作った gap_ratio を足したパネル（`build_period_panel(with_gap_ratio=True)`・`regression_results` の過去年度は先読みがあるので使わない・[ADR-0057](adr/0057-past-gap-ratio-is-reconstructed-as-of-each-month.md)）がある。**`mu` も回帰対象から除外**する
（断面回帰の説明変数は財務・株価由来 factor のみで μ̂ の premium は存在しない。混ざると
`mu_source` 未指定の実行が reject され、プリセットを選んだだけで 400 になる・ADR-0030）。

### 仮定・限界

- **4プリセットは「意味の分かる配分」であって性能最適ではない**（#513）。バランス型・割安重視・
  高収益重視のウェイトは直感的で、rank-IC を目的に推定した値ではない（「統計的最適化」プリセットは
  Fama-MacBeth 断面回帰によるデータ駆動）。**成長重視だけは #546 で walk-forward 推定の重みへ差し替えた**
  （大小順を保って rank-IC を直接高める推定・OOF で補正後 α を通過。下記）。
  61期パネルの実測（#509・[ADR-0008](adr/0008-recommend-factor-premia-fama-macbeth.md)・成長重視の差し替え前）では
  **rank-IC が正なのは成長重視（+0.0605）とバランス型（+0.0210）だけ**で、割安重視
  （−0.0108）・高収益重視（−0.0108）は負だった。**予測力を求めるなら「統計的最適化」**
  （同じパネルの rank-IC は上の本文の是正後の値）を選ぶこと。手動プリセットが担うのは「なぜこの順位になるか」を
  重みから説明できることで、そこに価値がある。
  ただし**割安重視の rank-IC は重みの 44.4% を測っていない**（`gap_ratio` 2.0 が
  Fama-MacBeth のパネルに無い・Decision 1）ので、この数値だけで「割安重視は効かない」と
  結論しないこと。時点再現の gap_ratio を足したパネル（`python -m scripts.preset_ic_gate --with-gap-ratio`・
  ADR-0057・2026-09-19 の62期）では**割安重視 +0.0526**（gap なしパネルでは −0.0075・n/a）、
  gap_ratio 単独は +0.1012（62か月すべて正）で、同じ母集団で gap の重みを 0 にした比較でも
  3プリセットとも寄与が有意だった。**検証に `/api/backtest` は使えない**（3/6/12/18/24ヶ月は終端が今日で共通
  ＝独立でなく検定力が無い・ADR-0028）。測るなら `python -m scripts.preset_ic_gate`
  （期別 rank-IC ＋ Bonferroni 補正・[ADR-0041](adr/0041-preset-weight-gate-has-an-implementation.md)）。
  重みの再設計そのものは #546 で扱う。**推定し直す道具は `python -m scripts.preset_weight_walkforward`**
  （#625・[ADR-0059](adr/0059-preset-weights-are-re-estimated-walk-forward-keeping-their-order.md)）で、
  学習期間の rank-IC を直接高める重みを**静的重みの大小順（プリセットの性格）を保ったまま**月ごとに推定し、
  embargo 12か月を空けた OOF の rank-IC を同じ月の静的重みと対にして検定する。**`PRESETS` はこの比較で
  補正後 α を通ったものだけ変える**（最終重みを `preset_ic_gate` で測る比較は in-sample なので根拠にしない）。
  2026-09-19 の62期（OOF 32か月・α=0.0125）で通ったのは**成長重視だけ**（推定 +0.1470 対 旧静的 +0.1113・
  32/32か月で上回る）で、#546 で反映した。性格は「売上が主軸・残り4指標は同格」に変わった（32 fold すべてで
  下位4指標が同じ重みに張り付いた）。バランス型（p=0.198）・割安重視（p=0.047）・高収益重視（p=0.168）は ns で静的のまま。
  反映値は画面のスライダー刻みに乗せる（乗らない値は分析画面経由だけ黙って丸められる・`tests/test_recommend.py` が照合）。
- 各 Zスコアは年度内の相対評価であり、絶対的な財務水準は反映しない（z_momentum のみ
  価格取得日時点の候補集団内相対評価）
- **VIEW 由来の `z_*` は winsorize を通していない**ため、値そのものは大半が 0 近傍へ潰れている
  （2026-08-21・#469 実測）。`financial_metrics` VIEW は `(x - AVG) / STDDEV_SAMP` を年度窓で
  計算するが、`op_margin` と `cf_ratio` は分母が共に `pl_revenue` で、それがゼロ近傍の会社が
  両列で同じ極端値を取り（実測 `op=-61.6109` / `cf=-61.6108`）`STDDEV_SAMP` を支配する。
  61期・中央値 3,253社のパネルで `z_op_margin` は **99.4%** の会社が \|z\|<0.2
  （正規分布なら 15.9%）・尖度 1562。
  **#509 で消費側を是正済み**——`recommend.execute` / `backtest.score_record` / 昇格ゲート
  （`scripts/preset_ic_gate.py`）は `fit_view_metric_stats` が断面ごとに作り直した (mean, sd) で
  標準化してから加重する（合成の式は3経路とも `weighted_score`・#745）。
  **画面に出る指標値（`results[].detail`）は生値のまま**で、変わったのはスコアの合成単位だけ。
  `z_momentum` / `mu` は算出側で期内標準化済みなので対象外。
- **断面統計を共有させた副作用として、非有限値は入口で落とす**（#516・2026-08-23）。
  `fit_zscore_stats` に NaN / ±inf が1件混ざると `np.percentile` が nan を返し、
  `np.clip(arr, nan, nan)` で全要素 nan → mean も nan → `sd = var ** 0.5 or 1.0` は
  **nan が truthy** なのでフォールバックが働かない。結果 `standardize_metric` が全レコードで
  nan を返し、**1社の破損が断面の全社スコアへ無言で伝播**する（例外もログも出ないまま順位が
  でたらめになる）。是正前は1社の値が壊れてもその1社が nan になるだけだった＝**#509 の是正が
  同時に新しい失敗モードを作っていた**。除外は共有ヘルパ1箇所で行い（呼び出し側5箇所へ散らすと
  次に足した経路が漏れる）、除外件数はログへ出す。
- **momentum を推定側で二重に標準化しない**（#519・2026-08-23）。`build_period_panel` は
  momentum 列だけを先に winsorize→Z 化していたが、#509 で ols 経路も `fit_feature_columns` を
  通すようになったため p1-p99 が二重に掛かり、**この1因子だけ推定時と適用時
  （`compute_momentum_z`）で単位が食い違って**いた。panel 側の個別標準化を外し、8因子とも
  期内前処理へ一様に委ねる。
- **是正の効果は「揃った」であって「正規分布になった」ではない**（2026-08-21 実測）。
  `z_op_margin` は |z|<0.2 が 98.8% → **39.0%**・尖度 2402 → **14.0** で、重み 1.0 の実効影響力
  （IQR比）のばらつきは **100倍 → 7.5倍**へ縮んだが、正規分布の参照値（15.9% / 3.0）には遠い。
  winsorize は **sd を頑健にするだけで変換する値は生値のまま**（クリップ済みの値を Z にすると
  両端が同点になり順位が潰れる）ため、財務比率の重い裾は p1-p99 では落ちない。
  **重みを比較可能にすることが目的で、分布を正規化することが目的ではない。**
- モデルの有効性は [バックテスト](#7-バックテスト) で検証すること

### 参考文献

- ファクター投資の学術的基礎:
  **Fama, E.F. & French, K.R. (1993)**. "Common risk factors in the returns on stocks and bonds." *Journal of Financial Economics*, 33(1), 3–56.
  → https://doi.org/10.1016/0304-405X(93)90023-5
- スマートベータ・ファクタースコアリングの実務:
  **Asness, C., Frazzini, A., Israel, R., & Moskowitz, T. (2015)**. "Fact, Fiction, and Value Investing." *Journal of Portfolio Management*, 42(1), 34–52.
  → https://doi.org/10.3905/jpm.2015.42.1.034
- 12-1モメンタムファクターの学術的基礎:
  **Jegadeesh, N., & Titman, S. (1993)**. "Returns to Buying Winners and Selling Losers: Implications for Stock Market Efficiency." *Journal of Finance*, 48(1), 65–91.
  → https://doi.org/10.1111/j.1540-6261.1993.tb04702.x
- 「統計的最適化」プリセットの断面回帰手法:
  **Fama, E.F., & MacBeth, J.D. (1973)**. "Risk, Return, and Equilibrium: Empirical Tests." *Journal of Political Economy*, 81(3), 607–636.
  → https://doi.org/10.1086/260061
- Newey-West（HAC）標準誤差:
  **Newey, W.K., & West, K.D. (1987)**. "A Simple, Positive Semi-Definite, Heteroskedasticity and Autocorrelation Consistent Covariance Matrix." *Econometrica*, 55(3), 703–708.
  → https://doi.org/10.2307/1913610

---

## 7. バックテスト

**実装ファイル**: `backtest.py`（ロジック）＋ `routers/analysis.py` の `/api/backtest`・`/api/backtest/multi` エンドポイント

### 概要

過去 N ヶ月前の時点で公表済みとみなせる財務データ（決算日から公表までの遅れを見込んだもの）を使いスコアリングし、その後の実際の株価リターンを計算する。モデルの有効性を事後的に検証するために使用する。マルチピリオド比較（3/6/12/18/24 ヶ月）により保有期間と有効性の関係も分析できる。

**メタ層の一般化（scoring source）**: 検証対象のスコアリング手法を `source` パラメータで切り替える（`SCORING_SOURCES`）。ランキングを出す一次分析なら同一土俵（as-of スコア→上位N社→実現リターン→ベンチマーク超過）で比較できる。

| source | スコア（高いほど上位 N 社へ） | 有効性の判定 | 前提 |
|---|---|---|---|
| `recommend`（既定） | 本番の買い推奨と同じ合成スコア（値がある指標の重み付き平均・被覆率 0.5 未満は除外） | 超過収益 > 0 | — |
| `valuation` | 期待総リターン ＝ `gap_ratio` ＋ 配当利回り [%] | 超過収益 > 0 | sector_ols 実行済み年度のみ（gap_ratio 必須） |
| `net_cash` | 清原式ネットキャッシュ比率 ＝ (流動資産＋投資有価証券×0.7−総負債) / 時価総額 | 超過収益 > 0 | — |

**recommend の採点は本番の買い推奨と同じ関数**（`plugins.recommend.weighted_score`・#745）で、被覆率の下限は画面の既定（`DEFAULT_MIN_COVERAGE`＝0.5）。以前は Σw·ẑ のまま（欠けた指標が実質 0）で被覆率でも除外せず、欠けの多い銘柄を系統的に中央へ寄せる＝本番とは別のランキングを測っていた。

ML 系（macro）は WF-CV を内蔵するため対象外（→ §9）。`preset` は `recommend` のときのみ意味を持つ。**`mu`（μ̂）を含む重みは 400 で reject する**（producer スコアは最新スナップショット1断面のみで as-of 再現できず、黙って欠測にすると「μ̂ 込みで検証した」と誤読されるため・ADR-0030）。以前あった `sell`（recommend の合成スコアの符号反転）は外した（ADR-0071）。売り候補ランキングの手法（売り専用の予測 S2 の下位・ADR-0076）とは別物で、売りとして画面に出す手法を 1 つに絞るため。売りの評価は §11.7.2 の売り側spread で行う。

### 計算ロジック

```
start_date = today − months_ago × 30日
cutoff     = start_date − FINANCIAL_LAG_DAYS   # 決算日から公表までの遅れ（M 系と同じ定数・plugins/macro_snapshots.py）

1. period_end ≤ cutoff のレコードで（開始日の時点で未公表の決算を読まない・#1226）
   各社の最新年度のデータを取得

2. source のスコア関数（score_record）で全社をランキング
   （recommend=本番と同じ合成スコア・被覆率 0.5 未満は除外 / valuation=gap+配当 / net_cash=NC比率）

3. 上位 top_n 社について:
   始値 = start_date 以降の最初の終値
   終値 = 最新の終値

4. 実績リターン ri = (終値i − 始値i) / 始値i × 100  [%]
```

**ベンチマーク**: スコアリング対象企業全体（最大 500 社）の平均リターン

```
超過収益 = 上位N社平均リターン − ベンチマーク平均リターン
対 TOPIX = 上位N社平均リターン − 同じ期間の TOPIX のリターン（開始日以降の最初の終値 → 直近の終値）
```

**TOPIX に対する超過**（#1234）: ベンチマークは同じスコアで選んだ上位 500 社の平均なので、市場に勝ったかを表さない。運用の成否を比べる相手は TOPIX（[VISION.md](VISION.md)「運用の成功指標」）なので、`macro_data` の TOPIX の系列（`portfolio_ledger.BENCHMARK_SERIES`・連動 ETF の終値・配当なし。保有側の株価も配当を含まない）の両端 2 行からリターンを出し、`summary` の `index_return_pct`・`excess_vs_index_pct`・`excess_vs_index_net_pct` に並べる（既存のキーは変えない）。コスト後の対 TOPIX は保有側だけからコストを引く（ETF 1 本で買えて売買のコストはほぼ無い）。TOPIX の値がそろわなければ None（0 にしない）

### サマリー統計

| 統計量 | 計算式 |
|---|---|
| 平均リターン | μ = Σri / n |
| 標準偏差 | σ = √(Σ(ri−μ)² / n) |
| 中央値 | p50（線形補間） |
| 勝率 | #{ri > 0} / n × 100% |
| パーセンタイル | p5, p25, p75, p95（線形補間） |

パーセンタイルは現状 Pure Python 実装（`_bt_percentile(sorted_arr, p)`）。numpy/scipy への置換は VISION.md の採用基準を満たすため許可されている（将来の高速化候補）。

### 注意事項

- 時点整合性: 開始日の時点で公表済みとみなせる決算だけを使う（`period_end <= start_date − FINANCIAL_LAG_DAYS`・#1226。M 系のスナップショットと同じ規則）。以前は `period_end <= start_date` だけで絞っていて、まだ出ていない決算で順位を付けていた＝成績が実際より良く見えていた。会社ごとの実際の公表日は VIEW に無いので一律の日数で近似している（発表がそれより遅い会社では先読みが残りうる）。使った境目は応答の `financial_cutoff`・`financial_lag_days` に出る。`months_ago` を短く設定すると前の決算データしか使えないことに注意
- 候補と生存バイアス: 候補は開始日の時点で買えた社に限る（開始日の `ASOF_PRICE_WINDOW_DAYS` 日前〜開始日に週次の終値がある社・`backtest.tradable_at_start`・#1242。M 系の断面も、その月に株価がある社だけで作る）。**今の上場状態では絞らない**ので、開始日より後に上場廃止した社も候補に残る（今の上場社だけで測ると成績が良く見える＝生存バイアス・#315）。以前は財務の古さに上限が無く、何年も前に決算が止まって廃止した社の最後の決算が候補に混ざり、上位を埋めて「株価なし」になっていた（既定の条件で 20 社中 20 社）。外した社の数は応答の `n_untradable_at_start` に出る。DB に収録されていない社は含まれないので、その分の生存バイアスは残る
- ベンチマークは全上場銘柄ではなく、DBに収録されスコアリングが可能な企業の部分集合

### 参考文献

- **López de Prado, M. (2018)**. *Advances in Financial Machine Learning*. Wiley.
  → https://www.wiley.com/en-us/Advances+in+Financial+Machine+Learning-p-9781119482086
  （第 11 章: バックテストの統計的有意性、生存バイアス・ルックアヘッドバイアスの解説）
- **Bailey, D.H. & López de Prado, M. (2012)**. "The Sharpe Ratio Efficient Frontier." *Journal of Risk*, 15(2), 3–44.
  → https://doi.org/10.21314/JOR.2012.255

---

## 8. ネットキャッシュ分析（清原達郎式）

**実装ファイル**: `plugins/net_cash_analysis.py`

### 概要

清原達郎『わが投資術』（2024）で提唱された **ネットキャッシュ** および **ネットキャッシュ比率** で割安株をスクリーニングする。OLS・回帰モデルを介さず会計値からの直接計算であるため、推定誤差が混入せず堅牢である点が特徴。あわせて、より保守的な **グレアムの NCAV（純流動資産価値）** と **NCAV比率** を併設し、2 系統で割安銘柄を相互検証できる。

### 数式

```
ネットキャッシュ NC  = 流動資産 + 投資有価証券 × 0.7 − 総負債      [円]   ← 清原式
ネットキャッシュ比率 = NC / 時価総額                              [無次元]

NCAV               = 流動資産 − 総負債                            [円]   ← Graham 1934（0.7補正なし）
NCAV比率           = NCAV / 時価総額                              [無次元]
```

実装では `market_cap` が百万円単位のため、`比率 = 金額 / (market_cap × 1_000_000)` で単位を整える。投資有価証券は常に NC ≥ NCAV となる（NC − NCAV = 投資有価証券 × 0.7 ≥ 0）。

**流動資産か総負債のどちらかが空欄の行と、両方 0 の行は NC も NCAV も計算しない**（片方を 0 とすると過大・過小に出る。流動資産の区分を持たない銀行・保険はここで外れる・#915。両方 0 は BS を読めていない行で、計算すると投資有価証券×0.7 だけが残る・#923）。投資有価証券の空欄は 0 として扱う（持たない社が多い）。

### 投資有価証券に 0.7 を乗じる理由

清原氏の経験則。投資有価証券は

1. 時価評価のブレで簿価との乖離が大きい
2. 売却時に含み益課税（法人実効税率 ≈ 30%）が発生する

ため、保守的に簿価の 70% でカウントする。`INVESTMENT_DISCOUNT = 0.7` は
`plugins/net_cash_analysis.py` の定数として外出ししている。

### 銘柄選別基準（清原氏）

| 比率 | 意味 |
|---|---|
| `nc_ratio ≥ 1.0` | 時価総額より多くのネットキャッシュを保有。理屈上は **現金で会社を買える**水準 |
| `nc_ratio ≥ 0.5` | 半額バーゲン。時価総額の半分以上をネットキャッシュで保有 |
| `nc_ratio ≤ 0` | ネットキャッシュがマイナス（実質負債超過）|
| `ncav_ratio ≥ 1.5` | **グレアムのネットネット**。時価総額 < NCAV × 2/3（Graham の 2/3 ルール。`NCAV_BARGAIN_RATIO = 1.5`）|

### フィルタ設計（データ品質ガード・バリュートラップ除外）

割安株スクリーニングは「分母（時価総額）の崩れ」と「万年割安の罠」という 2 つのノイズに弱い。本モデルはこれらを次の方針で扱う。

**1. データ品質ガード（NC比率の上限・既定 ON）**

`market_cap` は実測値ではなく推計株数（`総資産÷BPS` ≒ `bs_total_equity / bs_bps`）ベースの概算であり、推計が壊れた銘柄では時価総額がほぼ 0 になり `nc_ratio` が異常値（数十〜数万倍）に発散する。比率降順ランキングの上位がこの推計崩れデータで埋まるのを防ぐため、`nc_ratio > SANITY_MAX_NC_RATIO`（既定 `5.0`、空/0 で無効）の行を除外する。

これは **割安基準ではなく純粋なデータ品質ガード**である。かつて使っていた一律の時価総額下限（例: 50 億円）は、データ誤差わずか数社を除くために正当な小型バーゲン数百社まで巻き込んで除外する「鈍器」だった（清原氏の主戦場はむしろ小型株）。サニティ上限はこの副作用なく異常値だけをピンポイントで除ける。最低時価総額は **任意フィルタ**に降格し、既定では無効。

**2. バリュートラップ除外（任意・既定 OFF）**

割安でも現金を毀損し続ける企業は「万年割安」の罠になりやすい。`require_positive_ocf`（営業CF>0）・`require_positive_ni`（当期純利益>0）を任意で要求できる。データ欠損（`NULL`）は判定不能として通す（除外しない）。

### 計算フロー

ネットキャッシュとその比率は **列に保存せず、読むたびに計算する**。計算する場所は次の 2 つで、空欄と 0 の扱い（流動資産か総負債が空欄、または両方 0 なら計算しない）はどちらも同じ（#915・#923）。分母の `market_cap` もどちらも VIEW の分割補正後の値を使う（[ADR-0055](adr/0055-valuation-basis-mismatch-is-corrected-in-the-view.md)）。

1. **`financial_metrics` VIEW**（[sql/financial_metrics_view.sql](../sql/financial_metrics_view.sql)）が `financial_records` の BS 列から `net_cash` → `nc_ratio` → `z_nc_ratio`（年度内 Zスコア・モデル 5）を都度計算する。収集時の `calc_derived()`（`collector_financials.py`）も `net_cash` を作るが、`derived` に入るので `upsert_financial` が破棄する。
2. **プラグイン**（画面のネットキャッシュ分析 [plugins/net_cash_analysis.py](../plugins/net_cash_analysis.py)・`plugins/sell_ranking.py`・`backtest.py`）は VIEW の `net_cash` / `nc_ratio` を読まない。VIEW から BS の 3 列（`bs_current_assets` / `bs_investment_securities` / `bs_total_liabilities`）と `market_cap` を読み、`compute_net_cash()` / `compute_nc_ratio()`（NCAV は `compute_ncav()` / `compute_ncav_ratio()`）で計算する。

### 投資有価証券の取得対応

| 会計基準 | XBRL 要素（`XBRL_MAP` に登録） |
|---|---|
| JGAAP | `InvestmentSecurities` / `InvestmentsInSecurities` / `ShortTermInvestmentSecurities` |
| IFRS | `OtherFinancialAssetsNonCurrentIFRS`（近似値）|

IFRS には完全に対応する科目がないため、「非流動その他金融資産」で近似する。
収集前の古いレコードは `bs_investment_securities = NULL` となり、内部計算では **0 として扱う** ことで簡易 NCAV (Net Current Asset Value, Graham 1934) 相当の値を返す。

### 仮定・限界

- **投資有価証券の評価**: 簿価 × 0.7 は単純化された経験則。個別銘柄の含み益・含み損や、政策保有株のように売却制約のある銘柄は実態を反映しない。
- **特別損失リスク**: 流動資産に含まれる売掛金・棚卸資産は将来貸倒れ・評価減の可能性がある。NC が正でも実際に資産が現金化できる保証はない。
- **IFRS 採用企業**: 「投資有価証券」に厳密に対応する科目がないため、`OtherFinancialAssetsNonCurrentIFRS` で近似する。区分が異なる場合は値が過大・過少になる。
- **古いレコード**: 2026 年 5 月の本機能リリース前のデータは投資有価証券が未収集（NULL）。プラグインは内部的に 0 として扱い、NCAV 相当の値を返すため過小評価方向のバイアスがかかる。再収集することで清原式精度に到達する。
- **会計のクセ**: 商社・金融・REIT 等は BS 構造が特殊で、本指標がうまく機能しない業種がある。業種フィルタで除外することを推奨。
- **株価のタイミング**: `market_cap` は最新の `stock_price` × 推計発行株式数。決算日と現在株価の時点ズレがある。
- **時価総額の推計誤差（重要）**: 発行株式数は `bs_total_equity / bs_bps` で近似するため、IFRS/JGAAP 混在や端株で推計が崩れると `market_cap` が過小（極端な場合ほぼ 0）になり、`nc_ratio` を上振れさせる。上振れは系統的に起きるため、本モデルはサニティ上限で異常値を除外する一方、上限以下でも比率はやや楽観方向のバイアスを含むと解釈すべき。NCAV比率も同じ分母を使うため同様。

### 参考文献

- **清原達郎 (2024)**. 『わが投資術 — 市場は誰に微笑むか』. 講談社.
  → https://bookclub.kodansha.co.jp/product?item=0000392773
  （ネットキャッシュ比率と投資有価証券 0.7 倍ルールの一次出典）
- **Graham, B. (1934)**. *Security Analysis*. McGraw-Hill.
  → https://www.mheducation.com/highered/product/security-analysis-graham-dodd/M9780071592536.html
  （Net Current Asset Value (NCAV) = 流動資産 − 総負債 の原典。投資有価証券補正のない基本形）
- **Oppenheimer, H.R. (1986)**. "Ben Graham's Net Current Asset Values: A Performance Update." *Financial Analysts Journal*, 42(6), 40–47.
  → https://doi.org/10.2469/faj.v42.n6.40
  （NCAV 戦略の超過収益の学術的検証）

---

## 9. マクロ×リスク-リターン推奨

**プラグイン**: `plugins/macro_risk_return.py` / `MacroRiskReturnPlugin`  
**カテゴリ**: 比較用のモデル（`heavy=True`）  
**副読本**: 予備知識ゼロ向けの噛み砕いた解説は [`M1_MACRO_MODEL_GUIDE.md`](M1_MACRO_MODEL_GUIDE.md)（本節はその正式・技術版）

### 9.1 概要

企業固有の財務指標の OLS で1年先リターン μ を推定し、各銘柄をリスク-リターン平面に配置して**効率的フロンティア**（Pareto 最優解）を提示するモデル。マクロ要因（為替・金利・株式市況）とその交差項は `use_macro` で足せるが、**既定は OFF**（#615・ADR-0050 の 2026-09-20 追記＝共通 (ym,ec) 域の実測で rank-IC を有意に下げたため）。**モデルからマクロが消えたわけではない**——マクロ起因リスク R_macro（§9.5）は `risk_axis` で選べるまま残り、`macro_beta` の producer 経路で別に入る。

### 9.2 説明変数

| 種別 | 特徴量（選択肢） | 既定 | 変換 |
|---|---|---|---|
| 財務（価格由来＝バリュー） | per, pbr, **div_yield** | per, pbr | 無次元（FinancialMetric VIEW） |
| 財務（価格フリー） | roe, **roa**, **op_margin**, **net_margin**, **asset_turnover**, equity_ratio, **de_ratio**, **nc_ratio**, **cf_ratio**, **eps_growth**, **op_growth**, **rev_growth**, rd_intensity, da_intensity, z_op_margin, z_roe, z_cf_ratio | roe, **roa**, equity_ratio, **eps_growth** | 無次元（FinancialMetric VIEW 既存列。**asset_turnover は本改修で VIEW 追加**） |
| 財務（質・トレンド・業種内相対・**#373**） | **accruals**（(純利益−営業CF)/総資産・Sloan 質因子）, **delta_roe**, **delta_op_margin**（前年差 [%pt]）, **z_roe_sec**, **z_op_margin_sec**（業種内Zスコア） | （既定外・任意採用） | 無次元（`financial_metrics` VIEW 追加列・追加収集ゼロ。成長/バリューと直交） |
| モメンタム | 12-1ヶ月ログリターン | （use_momentum 時・**既定 OFF**＝ON/OFF の OOF 実測で棄却・ADR-0045） | log(P_short / P_long) |
| マクロ | 市場系: USDJPY/EURJPY/**DXY**/SP500/NIKKEI225/**TOPIX** = YoY、米5/10/30年金利・VIX・FREDクレジット/インフレ = Zスコア。**コモディティ（ADR-0013・#358）: WTI・金・ブルームバーグ商品指数(BCOM)・銅・天然ガス・銀・小麦・トウモロコシ・大豆・プラチナ = YoY**（商品価格は常に正の水準系。変換の正本はコード `_MACRO_MAP`）。**日本実体経済（#250）: 実質GDP = YoY、失業率・貿易収支 = Zスコア**（鉱工業生産/在庫 = YoY は #451 で既定から棄却＝選択肢のみ。e-Stat 側が2026年3月分で配信停止し、昇格ゲート4検定すべて非有意）。**ESRI GDP 需要項目（#373・追加収集ゼロ）: 民間消費・住宅投資・設備投資・公共投資 = YoY（総需要の内訳分解で業種別露出を捉える）**。**日銀/e-Stat（#251）: コアCPI = YoY、短観製造業大企業DI = Zスコア、M2 = YoY**。**OECD先行指標（#283・ADR-0009）: CLI（景気先行指数）= Zスコア**。**IMF WEO見通し（#284・ADR-0011）: 実質GDP成長率・インフレ率の翌年予測 = Zスコア（唯一のforward-lookingチャネル）** | 全選択肢（**`use_macro=ON` にしたときの候補**。#358 でコモディティ含む全系列を候補へ。BIC が過剰選択を抑制）。**`use_macro` 自体の既定は OFF**（#615） | YoY = Δ/前年 / Z = (現在−5年平均)/5年SD |
| 交差項 | 選択財務 × 選択マクロ | （use_macro 時・**既定 OFF**・#615） | 積（無次元×無次元） |

被説明変数は **1年先（52週先）週次ログリターン（年率・無次元）**。全特徴量は学習前に `winsorize(p1–p99)`→z-score 標準化を適用。

> **PER/PBR は「循環参照」ではない（重要）**: 目的変数は株価水準ではなく**将来リターン**であるため、現在の PER/PBR で将来リターンを予測するのは正統な**バリュー・ファクター**（Fama-French HML ≒ book-to-market = 1/PBR）。`per×eps=price` の恒等式が問題になるのは「現在株価水準」を当てる場合だけで、本モデルには当てはまらない（**他のプラグイン sector_ols（業種別OLS）の per-share→株価 Ohlson 型（§2）とは目的変数が異なる**）。ただし PER/PBR は分子に同じ株価 P_t を共有し「割安」と「価格の平均回帰」を分離しきれないため、価格を含まないファンダ（roa/eps_growth 等）を既定に併置して補強する。**収益性の質を分解するデュポン因子（net_margin × asset_turnover ≈ roa）・成長（rev_growth）・財務健全性（nc_ratio）も価格フリーの選択肢として提供**する（既定外・任意採用）。div_yield は配当という株価由来のバリュー因子で per/pbr と同枠（循環ではない）。

> **特徴量・マクロの選択 UI**: 財務特徴量（`fin_features` multiselect）とマクロ特徴量（`macro_features` multiselect）は `/analysis` の M-1 タブで選べる。`use_macro`（マスタ ON/OFF）の**既定は OFF**（#615）で、OFF のときはマクロ・交差項を生成しない。**以下の系列一覧は ON にしたときの選択肢である**（M-2/M-6 では既定 ON のまま）。**モメンタムは `use_macro` から独立した `use_momentum`（既定 OFF）で制御する**（§9.4・§9.8：マクロを使いつつモメンタムの過去履歴要件を外して walk-forward CV を成立させるため）。選択肢の**起点**は #218 フェーズ1 の FX・株式・米金利/期間・コモディティ・ボラの5チャネル（USD/JPY・EUR/JPY・ドル指数(DXY)・S&P500・米5/10/30年金利・日経225・VIX・WTI・金）で、以降は本段落が述べるとおり増えている。**現在の顔ぶれと本数の正本はコード**（`plugins/macro_snapshots.py` の `_MACRO_MAP`、画面の選択肢は `MACRO_FEATURE_OPTIONS`、M-1 の既定は `DEFAULT_MACRO_FEATURES`）——本数をここへ書き写すと黙って陳腐化するため置かない。既定選択は **#358（ADR-0013）で全選択肢に変更**（従来は USD/JPY・S&P500・米10年金利の3本のみ）。コモディティ含む全マクロ系列を既定 ON にし M-2/M-3 と揃えた。多重共線（VIX↔SP500・米金利↔DXY 等）や無関係系列は pooled BIC（LassoLarsIC）が自動的に剪定するため、既定を広げても最終モデルは絞り込まれる。VIX/DXY/US5Y/US30Y は `collect-macro.yml` の Actions 実行で macro_data への蓄積（各1255〜1257件/5年）を実証してから公開した。**TOPIX は指数 ^TPX 配信停止のため収集を ETF 1306.T（NEXT FUNDS TOPIX・指数とほぼ同追従）へ切替え、YoY 特徴量として公開（#250）。日次の日本10年金利は ^JGB 上場廃止で取得不能のため引き続き未公開**。さらに **#250 で日本の実体経済指標を FRED 経由で追加**：実質GDP(JPNRGDPEXP)=YoY、失業率(LRUNTTTTJPM156S)・貿易収支(XTNTVA01JPQ664S)=Zスコア（米国偏重の是正）。鉱工業生産(JPNPROINDMISMEI)は 2024-04-30 で FRED 凍結が確認されたため **#253 で除外中**（e-Stat コネクタ実装後に再公開予定）。これらは公表ラグが大きいため、収集時に `lag_days`（四半期135日・月次60日）分 `trade_date` を後ろへシフトして先読みバイアス（look-ahead）を防ぐ（[GOTCHAS.md](GOTCHAS.md) 参照）。米クレジット/インフレ系（HY_OAS・IG_OAS・BREAKEVEN10Y・T10Y2Y・JP10Y_FRED）は #221 で FRED から追加済み。**#381 で非ICE代替の信用スプレッド BAA_SPREAD（BAA10Y=Moody's Baa−10Y・日次・非truncated）を追加し、既定の信用ファクターをこちらへ移行（HY_OAS/IG_OAS は FRED の ICE BofA 3年窓制限で 2023-06 以降しか取得できず strict の学習窓を律速するため既定から除外・選択肢としては残置。ADR-0016）**。**#404 で政策不確実性チャネル（EPU）を追加**：`macro_us_epu_zscore`（`USEPUINDXD`＝Baker-Bloom-Davis の米 Economic Policy Uncertainty Index 日次版）・`macro_us_equity_epu_zscore`（`WLEMUINDXD`＝株式市場関連の経済不確実性）。VIX が「市場が織り込む変動」を測るのに対し EPU は「政策・制度側の不確実性」を新聞記事から測る別チャネルで、いずれも常に正の水準指数のため既存の指数系（VIX/CLI/短観DI）と同じ **Zスコア**規約。日次・1985 年開始のため低頻度系列の変換窓（#379/#382）にも strict 律速（#381）にも触れない。日本版（`JPNEPUINDXM`）は FRED 側で 2016-04 に凍結済のため採らない（#253 の `JP_IP` と同型）。**既定採用は実測ゲート通過後**（`scripts/macro_feature_bakeoff.py --preset epu`・3,979社・43ヶ月・57,955サンプル・9 fold）：M-6 の売り側 spread が +0.0652→+0.0684（diff +0.0032・p=0.001・Bonferroni α=0.0125 通過）で有意に改善したため `DEFAULT_MACRO_FEATURES` へ昇格した。**寄与は買い側ではなく売り側に出る**（rank-IC は M-6 +0.0003・M-2 −0.0037 でいずれも補正後非有意）。ADR-0023。**コモディティ・チャネルは #358（ADR-0013）で WTI・金の2本から10本へ拡張**：ブルームバーグ商品指数(BCOM)・銅(HG=F)・天然ガス(NG=F)・銀(SI=F)・小麦(ZW=F)・トウモロコシ(ZC=F)・大豆(ZS=F)・プラチナ(PL=F) を Yahoo v8 から追加（全て YoY）。**BCOM の収集元は指数 `^BCOM` → 連動 ETN `DJP` へ差し替え済み**（#438・2026-07-17 で指数の配信停止。TOPIX の 1306.T 代理と同型で `series_code`／特徴量名は不変）。日本株の業種別コモディティ感応度（銅=非鉄/電線/機械・天然ガス=電力ガス/化学・貴金属=商社/触媒・穀物=食品/飼料）を捕捉する狙い。**同 #358 で M-1 の既定選択も従来の米国寄り3本から全選択肢へ変更**し、コモディティを含む全マクロ系列を既定 ON にした（M-2/M-3 と統一。過剰選択は pooled BIC が剪定）。 **#406（ADR-0024）でニューストーン／関心度チャネルを追加**：`macro_jp_news_tone_zscore`／`macro_jp_news_econ_tone_zscore`（GDELT DOC 2.0 の日本ニュース平均トーン・全体／株式市場テーマ）・`macro_jp_news_econ_vol_zscore`（同テーマの報道量＝全記事比%）・`macro_jp_wiki_market_attn_zscore`／`macro_jp_wiki_macro_attn_zscore`（ja.wikipedia 記事バスケットの日次閲覧数合算）。EPU が記事の**量**で政策不確実性を測るのに対し、トーンは記事の**極性**、報道量・閲覧数は**注目度**を測る別軸。トーンは正負を跨ぐため yoy が使えず、報道量・閲覧数も「平時比でどれだけ注目されているか」がレジーム情報のため、5系列とも **Zスコア**規約。**銘柄別ではなくマクロ集約**（銘柄別日次は 4,000社×250営業日 ≈ 370MB/年で Supabase 無料枠に入らない）。**昇格ゲートは不通過**（`python -m scripts.macro_feature_bakeoff --preset attention`・3,979社・43ヶ月・57,955サンプル・9 fold）：4検定すべて非有意（M-2 rank-IC −0.0060 p=0.140／M-2 売り側 −0.0021 p=0.495／M-6 rank-IC +0.0010 p=0.214／M-6 売り側 −0.0002 p=0.623）。よって**選択肢のみで既定には入れない**（`_GATE_REJECTED_FEATURES`＝実測済み・棄却。未実測の `_PENDING_EVAL_FEATURES` とは別枠）。確定知見＝**未構造のニューストーン／関心度は既存のマクロ系列の上に情報を足さない**（構造化された EPU が売り側で効いたのと対照的）。当時の母集団つきの記録は[ADR-0024](adr/0024-news-tone-attention-macro-channel.md) の「実測」節にある。

### 9.3 特徴量選択（LASSO-LARS / BIC）

`sklearn.linear_model.LassoLarsIC(criterion="bic")` で **LARS パスを1パス計算し、BIC 最小点**を選ぶ（全候補を winsorize→zscore 標準化してから fit）。L1 正則化が共線性をネイティブに処理するため、旧実装の VIF 門番（`check_collinearity` を各候補×各ステップで呼ぶ貪欲前進選択）は不要となり廃止した。BIC 最小解が `max_features` を超える場合は **|係数| 降順の上位 `max_features`** に切り詰める（パラメータ「BIC 最大採用特徴量数」に忠実）。**選択は LASSO だが最終係数は選択済み特徴量で OLS 再フィット**して不偏化する（LASSO は選択専用）。

> **設計判断（2026-06-19）**: 旧「貪欲前進BIC＋VIF」は 36,000 行規模で OLS を約1.2万回呼び、`use_macro=true`（当時の既定）で分単位を要した。LassoLarsIC への置換で特徴量選択は秒未満に短縮（実測：選択フェーズ 0.7s）。非劣位チェック（`use_macro=false` 構成）で旧/新の walk-forward CV mean R² は同値（0.0122）を確認済み。詳細は §9.10。

**ハイパーパラメータ探索（共有の探索基盤は §11.4.3）**: M-1 の探索空間は**軸なしの1候補**になった。#604 でモメンタム2軸
（`use_momentum` / `momentum_window`）を外して 72 → 12通り（BIC が `momentum_12m1` を一度も選ばないため**モデルは
1ミリも変わらない**・[ADR-0050](adr/0050-hyperparameter-search-must-align-populations.md)。共通 (ym,ec) 域で測り直すと
+0.0039・p=0.757）、#615 で `use_macro` を外して 6、#791 で最後の `max_features` も外した——固定条件では候補列が
財務6列だけで上限に届かず、6値すべてが同値だった（ADR-0049 の 2026-10-03 追記）。正本は `plugins/macro_risk_return.py` の
`tuning_search_space`。

### 9.4 Walk-forward CV

既存の `walk_forward_cv_monthly`（`plugins/utils.py`）で月次ロールウィンドウ CV を実施。時系列順を厳守（通常の k-fold はルックアヘッドバイアスが生じるため不可）。各フォールドの RMSE・MAE・R² を記録。**学習サンプルが要求する履歴長は特徴量構成で決まる**：52週先リターン（未来）は常に必要だが、**12ヶ月モメンタムは `use_momentum=ON` のときだけ過去履歴を要求する**。`use_momentum=OFF`（既定）なら `use_macro=ON` にしても過去履歴要件が外れ、週次株価が浅くてもフォールドが確保できる（§9.8）。**現在は週次が7年分あるので ON でも fold は立つ**（実測 15 fold）。既定が OFF のままなのは履歴不足ではなく、ON/OFF の OOF 実測で効果が無かったため（§9.8-4・ADR-0045）。

> **purge/embargo（#363・ADR-0014）**: 目的変数が 52週先リターンのため、テスト月のラベル窓 `[t, t+52週]` は直近約12ヶ月分の学習サンプルのラベル窓と時間重複しリークする（López de Prado 2018 Ch.7 の purge 未実装）。`walk_forward_cv_monthly(embargo_months=LABEL_HORIZON_MONTHS=12)` で直近12ヶ月を学習集合から除外し（学習開始を `min_train_months + embargo_months` へ後ろ倒し）、この重複を遮断する。**M-1 と M-2 に対称適用**（比較の公平性・#272 非対称防止）。M-3（§11・週次 1週先ラベル）はラベル窓が 1週で構造的に重複が生じないため月次 purge は非適用。embargo 導入後の OOF rank-IC は過去値（M-2≈0.33 / M-1≈0.23）と非連続の honest 値になる。

### 9.5 リスク指標

| 指標 | 定義 | 役割 | 解像度 |
|---|---|---|---|
| **R2** 実現ボラティリティ | 直前52週の週次ログリターン SD × √52 | 価格変動リスク（Sharpe 分母）。**効用軸（既定）** | 個社 |
| **R_macro** マクロ起因リスク | $\sqrt{\beta^\top \Sigma_{\text{macro}} \beta}$（$\beta$=per-stock 事後ローディング、$\Sigma_{\text{macro}}$=選択因子の共分散） | マクロ要因が銘柄に与えるリターン単位のリスク。**効用軸（R2 と選択制）** | 個社（macro_beta 推論要） |
| **R1** 予測不確実性 | OLS 予測分散 $s^2(1 + x^\top (X^\top X)^{-1} x)$ の平方根（`se_obs`） | イン・サンプルのレバレッジ。縮小駆動に降格（効用軸からは除外） | 個社 |
| **R3** モデル信頼性 | セクター×サイズ三分位バケットごとの walk-forward CV 残差 RMSE | アウト・オブ・サンプルのグループ誤差。**表示/足切りゲート**に降格（低信頼銘柄を上位表示から除外） | バケット |

**効用軸（`risk_axis`）** は R2（実現ボラ）と R_macro（マクロ起因リスク）の選択制。両者ともリターン単位のため λ の次元整合 $U = \mu - \lambda R$ が保たれる。R1 は縮小駆動専用・R3 は足切りゲート（`r3_gate` スライダー）に降格し、効用軸の選択肢から除外されている。λ は 0〜5（既定 1.0）。

**R3 の算出**: 9.4 の walk-forward CV のテスト残差を、各サンプルの (セクター, サイズ三分位) で層別し、バケットごとに $\text{RMSE}=\sqrt{\overline{e^2}}$ を計算する。サイズ代理は**総資産**（`bs_total_assets`。本番で確実に充足するコア BS 項目。`issued_shares` は C2 新列で本番 NULL のため不可）で、分位点は単調変換に不変なので生値の三分位を用いる。閾値は残差を持つサンプルの母集団から決め、現企業へも同閾値を適用。バケットの残差数が下限（5件）未満なら **セクター → 全体** の順にフォールバックする。

**R_macro の算出**: `plugins/utils.py::macro_risk_exposure(beta, cov)` が担う（`√(βᵀΣβ)`）。$\beta$ は `macro_beta` テーブルに蓄積された per-stock 事後ローディング（#214 推論バッチ）、$\Sigma_{\text{macro}}$ はメタに記録された選択因子の共分散行列。macro_beta 未蓄積なら None を返し、クライアントは `r_macro` 軸選択時に null 銘柄をフィルタして graceful degrade する。**M-1/M-2 は `execute` レスポンスに `r_macro_available`（全社 r_macro が None かどうか）を明示的に返し**、UI は risk_axis セレクトの「R_macro」選択肢を無効化＋理由メッセージ表示で対応する（#273：全社 null 時にグラフ・表が理由不明のまま空表示になっていた問題への対応）。M-3（`macro_dlm`）は per-stock β の共分散から自前で r_macro を計算するため macro_beta バッチに依存しないが、共分散推定が失敗した場合は同様に `r_macro_available=False` を返しリスク-リターン散布図に理由メッセージを表示する。

### 9.6 James-Stein 縮小

予測リターン μ_raw をセクター平均 μ_sector へ縮小（Black-Litterman 型）:

$$\mu_{\text{shrunk}} = (1 - w) \cdot \mu_{\text{raw}} + w \cdot \mu_{\text{sector}}, \quad w = R1 / R1_{\max}$$

R1 が大きい（信頼度が低い）ほど強くセクター平均に引き寄せる。

**低シグナル時の縮退（重要）**: R1 = √(s²(1+leverage)) の leverage は全社ほぼ同値（centroid 近傍）のため、現状の本番データでは R1 がほぼ定数となり **w = R1/R1_max ≈ 1（全社）** になる。結果、μ_shrunk は事実上**全社がセクター平均へ潰れ**、銘柄差が消える。これは縮小式の欠陥ではなく、**モデルの説明力が低い（CV R² ≈ 0.01〜・§9.8 の被覆制約に起因）ことの正直な反映**である。仮に縮小式を正規の Black-Litterman（$w = se^2/(se^2+\tau^2)$）へ直しても、予測誤差 se が銘柄間シグナル分散 τ を桁違いに上回るため w≈1 のままで、縮小では分散を取り戻せない。**根本回復には週次株価バックフィル（§9.8）が必要**。このためバブルチャート／効用 U の期待リターン基準には μ_shrunk ではなく **μ_raw を用いる**（§9.7）。μ_shrunk はランキング表の参考列に残す。

### 9.7 Pareto フロンティア と 効用関数（クライアント側後処理）

$$U = \mu_{\text{raw}} - \lambda \cdot R_{\text{axis}}$$

λ はリスク回避度（スライダー、0〜5、既定 1.0）。$R_{\text{axis}}$ は `risk_axis` で選んだリスク（R2 既定 / R_macro）。期待リターンは **μ_raw**（OLS の生予測値。セクター収縮は低シグナル時に銘柄差を消すため廃止）。

**R3 足切りゲート（`r3_gate`）**: CV-RMSE がスライダー値を超える銘柄を上位表示から除外（0=ゲートなし）。低信頼銘柄（モデルがその企業タイプを苦手とするバケット）を推奨集合から取り除くための信頼度 machinery。#217 SELL ランキングにも R3 ゲートを action-label 段で実装（低信頼保有を SELL から除外）。売り推奨側のゲートが読む確実性軸 `r1_prime` は M-1=OLS 予測SE／**M-2=コンフォーマル区間半幅（§11.7.1・#365）**で、M-2 選択時もゲートが機能する。

**効用 U・Pareto 判定・並べ替え・`top_n` 抽出・R3 ゲートは λ／リスク軸にのみ依存する後処理であり、モデル再学習に一切関与しない**。そのためサーバー（`_score_companies`）は**全社の raw 値**（`mu_raw / r1 / r2 / r3 / r_macro`）を返し、これら後処理は**クライアント側（`static/js/analysis.js`）で算出**する。結果として λ 調整・リスク軸切替・表示件数変更・R3 ゲート変更は**再計算なし（再API なし）で即時反映**される（重い計算が走るのは特徴量・マクロ・`max_features` 等モデル本体のパラメータを変えた時のみ）。Pareto 判定軸は表示中の `risk_axis` に追従する。

**選択特徴量の係数可視化（解釈性）**: `execute` は最終 OLS の**標準化係数**を `feature_coefs`（`selected_name → β`）で返す（X・y とも z-score 正規化済のため特徴量間で大小比較可能）。UI（CV パネル）は係数を **|β| 降順の横バー**で表示し、**財務／マクロ／交差項／テクニカルを色分け**、ゼロ中心で符号（正＝株高方向 / 負＝株安方向）を示す。これにより「どの因子・交差項がどの向きに効いたか」を提示する。**CV R² は低い（§9.6・§9.8）ため、係数は符号と相対的大小の目安であり、寄与度の過大解釈は避ける**旨を UI に明記。

**可視化マッピング**（バブルチャート）: **散布図は全社を描画し、効用上位 `top_n` 社を大きく濃く強調**する（残りは小さく淡く）。**y=μ_raw / x=選択リスク軸（R2/R_macro・クライアント即時切替） / 色の濃淡=効用 U / 枠線強調＋フロンティア線=Pareto 優位**。Pareto は（R3 ゲート後の）全社で算出する。**「効用で絞った上位 N だけを描くとリスク方向に潰れて効率的フロンティアが見えない**（λ>0 では低リスク銘柄ばかり選ばれるため）ので、母集団を描く設計とする。**両軸は描画対象の [p1, p99] に固定**し、データ過少銘柄の過大ボラ（例: R2≈19）・過大μ の外れ値で軸が引き伸ばされ全点が隅へ潰れるのを防ぐ（範囲外の <2% は非描画）。

**画面の並び（U = μ − λR）の測定（#815）**: `lambda_risk` と `risk_axis` は**表示だけのパラメータ**で、§9.11 の
OOF の rank-IC は μ̂ だけの順位を測ったもの。画面が既定で出す並びは測定の外にあったので、画面と同じ構成の
パネル・同一 CV で、画面と同じ生の R に λ=1.0（測定時の既定）を掛けて測った（[ADR-0050](adr/0050-hyperparameter-search-must-align-populations.md)
の 2026-10-07 追記・4検定）。**既定の並び（R2）は μ̂ だけの並びと有意な差が無く**（rank-IC は既定が 0.013 低く
p=0.74、売り側スプレッドは既定が 0.013 高く p=0.53）、**横軸を R_macro に替えた並びは R2 より rank-IC・売り側
スプレッドとも有意に劣後した**（rank-IC +0.015＝ほぼ 0）。R_macro の β は 2026年の単一スナップショットを過去の
全ての月に当てている＝未来情報を含む上限での負け。既定は据え置き。λ≠1.0 は測っていない。
**2026-10-29（#1040・ADR-0069）: 既定を λ=0（μ̂ の順）に変えた。** 上位K社の指標（#1041・#1042）で画面の並び U（λ=1.0・R2）と μ̂ の順の上位10社超過リターンを比べると、U が −21.6%（95%CI [−37.2%, −7.7%]・p=0.004・19 期・K=5 / 30 も同じ向きで有意）で、事前に固定した規則（#1040）で λ=0 を提案しユーザーが承認した。全体の順位（rank-IC）で差が出なかったのは、上の測定が並び全体の相関を見ていたため。画面は `analysis.js` の
`_mrrLambdaNoteHTML` が軸と λ ごとに結果を出す。入口は `python -m scripts.momentum_gate --risk-axis --risk-scale raw`
（日中枠 `gate:risk-axis`）。

### 9.8 制約・前提

1. 週次株価履歴（`stock_price_weekly.close_last`）が少なくとも1年分（≥52週）必要
2. マクロデータ（`macro_data`）の YoY 用に約400日、Z スコア用に5年分の蓄積が必要（未蓄積は None でスキップ）
3. 学習サンプル数（企業数 × 月数）が 20 件未満の場合はプラグインが空結果を返す
3-a. **M-1 は strict（`macro_nan_ok=False`）＝選択中のマクロ特徴が1つでも None のスナップショット行を落とす**。これは M-2（NaN 許容・§11.3.1）との構造的な違いで、**`use_macro=ON` にして全マクロを選ぶと1系列の欠損が全学習データを消す**（#358 当時はこれが既定だった。#615 で既定が OFF になったので、**この罠は ON にしたときだけ再燃する**）。実際 #379 では低頻度3系列（`JP_REAL_GDP` yoy / IMF WEO 2系列 zscore）の変換が全期間 None になり、**M-1 の既定実行が学習0件（UI 空表示・例外なし）** になっていた（fix は [GOTCHAS.md](GOTCHAS.md)「マクロ指標」節）。派生として、strict の学習可能期間は**最も収集開始が新しいマクロ系列**に律速される。2026-07-23 時点で `HY_OAS`/`IG_OAS` の 2023-06 開始により 24ヶ月＝`min_train_months=6`+embargo=12 で fold 2 期しか立たなかったが、これは **FRED が 2026-04 以降 ICE BofA 系列をローリング3年窓に制限し 2023 以前を配信しない**ため（再収集でも遡れない）。#381 で**既定の信用ファクターを非ICE代替 `BAA_SPREAD`（`BAA10Y`=Baa−10Y・日次・非truncated）へ移し、`HY_OAS`/`IG_OAS` を既定から除外（選択肢としては残置）**。これで fold は実用水準へ回復した（[ADR-0016](adr/0016-ice-bofa-truncation-baa-credit-proxy.md)・[GOTCHAS.md](GOTCHAS.md)「マクロ指標」節）。**その後 2026-08-01 の実測（`python -m scripts.measure_strict_binding`・Issue #411）で、strict はもはや学習窓を律速していないと確定した**：除外後の既定マクロ46本は全て 2021-01（週次株価の開始月）から非 None で、strict / nan_ok / マクロ無しの3条件が同一母集団（47ヶ月・2021-08〜2025-06・111,210サンプル）になる。現在の窓を決めているのは `stock_price_weekly`（2021-01-04〜・52週先ラベルで上限53ヶ月）と `financial_records`（先頭6ヶ月を削る）というデータ履歴長で、**マクロ既定の増減では伸びない**。
4. **被覆制約はモメンタム由来（`use_momentum=true` のとき）**: 「52週先リターン（未来必要）」かつ「12ヶ月モメンタム（過去必要）」を同時に要求すると、週次株価が約2年分しかない環境では両条件を満たす月が**約1ヶ月の薄い帯**に収縮し、walk-forward CV が 0 フォルド（`mean_r2=None`）になる（**2026-06-20 当時＝週次が 2024-05〜 だった頃の制約。現在は解消済み・下記参照**）。**本改修でモメンタムを `use_macro` から切り離し `use_momentum`（既定 OFF）化**したため、**当時の既定構成（`use_macro=ON` / `use_momentum=OFF`）でもマクロ・交差項を使ったまま CV が複数フォルドで成立した**（#615 以降の既定は `use_macro=OFF`）（モメンタムの過去履歴要件が外れるため）。**この薄帯制約は #198 のバックフィルで解消済み**（2026-08-31 実測: `stock_price_weekly` は 2019-07-29〜2026-08-24・1,306,610 行・4,024 社で、104週以上の履歴を持つ社が 3,686＝92%。`use_momentum=ON` でも 62ヶ月・91,740 サンプル・**15 fold** 立つ）。**したがって現在の既定 OFF はデータ制約ではなく実測の結果である**——ON/OFF の honest OOF 比較（`python -m scripts.momentum_gate`）で4検定すべてが Bonferroni 補正後 α=0.0125 を通らず、点推定の符号も全て負だった（M-6 rank-IC −0.0104 p=0.100 / M-2 −0.0056 p=0.528 / 売り側も両モデル負）。**raw の母集団のままでは ON が全指標で改善して見える**（M-6 rank-IC 0.1866→0.2068）が、それはモメンタムが計算できない行＝履歴の浅い当てにくい銘柄が落ちた効果で、共通 (ym,ec) 域へ揃えると消える（[ADR-0045](adr/0045-momentum-gains-vanish-when-the-population-is-aligned.md)）。**M-1 自身は ADR-0045 では測っていなかった**（strict 母集団のため M-2/M-6 の結果が転用できない）が、2026-09-04 に窓 [3,6,12,18,24] 込みで実測して同じ結論になった——共通域 32,438件・11 fold で10検定すべて非有意、標準の12-1モメンタムは **−0.0792（p=0.093）と負**、探索が選ぶ窓18 は raw の +0.0435 が共通域では **+0.0039（p=0.757）＝改善の 91% が母集団効果**（[ADR-0050](adr/0050-hyperparameter-search-must-align-populations.md)・#583）。バックフィルは `backfill_weekly_history_yahoo`（`collector_prices.py`）を実装済み＝`python _pipeline_gh.py --backfill-weekly --backfill-weekly-years 5`、または GitHub Actions の「[一回性] 週次株価バックフィル」ワークフローで本番実行する（要本番収集権限）。週次の最古日が `today-years` より新しい社だけを Yahoo から過去方向に取得し、`record_prices_batch` 経由で daily→weekly 再集約する（1社ごとに daily を trim するため Supabase 500MB を超えない）。実行後の検証: `SELECT min(trade_date) FROM stock_price_weekly` が `today-years` 近傍まで遡り、`use_momentum=true` で `cv_metrics.n_folds >= 2`。

### 9.9 参考文献

- **Markowitz, H. (1952)**. "Portfolio Selection." *Journal of Finance*, 7(1), 77–91. → https://doi.org/10.2307/2975974
- **Efron, B., Hastie, T., Johnstone, I., & Tibshirani, R. (2004)**. "Least Angle Regression." *Annals of Statistics*, 32(2), 407–499. → https://doi.org/10.1214/009053604000000067
- **Zou, H., Hastie, T., & Tibshirani, R. (2007)**. "On the 'degrees of freedom' of the lasso." *Annals of Statistics*, 35(5), 2173–2192. → https://doi.org/10.1214/009053607000000127
- **Fama, E.F. & French, K.R. (1993)**. "Common risk factors in the returns on stocks and bonds." *Journal of Financial Economics*, 33(1), 3–56. → https://doi.org/10.1016/0304-405X(93)90023-5
- **Chen, N., Roll, R., & Ross, S.A. (1986)**. "Economic Forces and the Stock Market." *Journal of Business*, 59(3), 383–403. → https://doi.org/10.1086/296344
- **Black, F. & Litterman, R. (1992)**. "Global Portfolio Optimization." *Financial Analysts Journal*, 48(5), 28–43. → https://doi.org/10.2469/faj.v48.n5.28
- **Frazzini, A. & Pedersen, L.H. (2014)**. "Betting Against Beta." *Journal of Financial Economics*, 111(1), 1–23. → https://doi.org/10.1016/j.jfineco.2013.10.005
- **Jegadeesh, N. & Titman, S. (1993)**. "Returns to Buying Winners and Selling Losers: Implications for Stock Market Efficiency." *Journal of Finance*, 48(1), 65–91. → https://doi.org/10.1111/j.1540-6261.1993.tb04702.x

### 9.10 性能（2026-06-19 改修）

| 構成 | 旧 | 新 | 備考 |
|---|---|---|---|
| `use_macro=true`（**当時の**既定・fin4・max20） | 約219s | **約29s** | 主因は特徴量選択ではなく `_build_snapshots` のマクロ計算（企業×月の全日付再走査）。マクロ特徴量は snap_date のみに依存するため**日付メモ化**で 207.9s→12.7s。 |
| 特徴量選択フェーズ単体 | 約1.2万回 OLS | **0.7s** | LassoLarsIC の1パス LARS（§9.3）。 |
| `use_macro=false`（非劣位検証・**#615 以降の既定**） | mean R²=0.0122 | mean R²=0.0122 | 旧/新で同値。選択法置換による CV 品質劣化なし。 |

### 9.11 アウトオブサンプル検証（OOF）（#272・ADR-0004）

M-1 の `execute()` も M-2/M-3 と同じ共有ヘルパ `plugins/macro_snapshots.py::oof_backtest` を
walk-forward CV の無リーク残差（`cv_residuals_by_ym`）に適用し、`oof_backtest`
（分位リターン・rank-IC・ロングショート spread・hit-rate）を返す（§11.7 と同一指標・同一定義
＝3モデルを横並びで比較可能）。**既存「バックテスト」（§7）とは別概念**で「予測 μ̂ が将来
リターンを順序付けるか」を測る。M-1 は producer スコアテーブルを持たない（`macro_beta` は
別バッチ `macro_beta_inference.py` が担う）ため、M-2 の §11.7 後半にある producer 永続化は
該当しない。**この無リーク残差は §9.4 の purge/embargo（`embargo_months=12`・#363・ADR-0014）を
経た honest な OOF であり、M-2 と対称**（M-3 は週次で構造的に非該当）。

分位で測る指標（分位リターン・long_short_spread・hit_rate・単調性・short_side_spread・実効ターンオーバー）は、
期内サンプルが `n_quantiles×2` 未満の期と、**予測 μ̂ が全社同じ期**を外して期間平均する（判定は
`macro_snapshots.quantile_period_ok`）。後者は同点が入力の順（＝社の順）のまま分位へ切られ、値が社の順で
決まるため（#977。M-6 の walk-forward の最初の fold で係数がすべて 0 になる期が実例）。rank-IC も無分散の期を
外すので、両者の期の集合が揃う。

> **purge の実測影響（#375・2026-07-23・本番データ・`scripts/measure_embargo_impact.py`）**: embargo=0→12 で **M-2 の OOF rank-IC は 0.348→0.141（−59%）**、M-1（財務のみ OLS）は 0.237→0.195（−18%）。embargo=0 が過去記録値（M-2≈0.33）を再現した上での低下＝**旧 M-2≈0.33 は大半が 52週先ラベルの前方リーク由来で honest 値は約0.14**。柔軟な XGBoost ほどリークを吸っていた。3兄弟比較や `mu_source` 選択は honest 値（embargo 済み）で判断する。

### 9.12 モデル比較の統計的厳密化（#369・全モデル横断）

`oof_backtest` の mean 値を目視で並べるだけでは「あるモデルが他より**本当に**有効か」は言えない。
walk-forward の各 fold は学習窓が重複するため per-fold の rank-IC 系列は iid ではなく、素朴な
paired-t は系列相関を無視して分散を過小評価し、有意差を過大に主張する。#369 では**純後処理**
（追加学習・価格取得・Egress ゼロ・stdlib のみ）で2点を補強する。実装は `model_stats.py`
（`oof_backtest` と `model_comparison.run_comparison` が共用）。

- **rank-IC 差の有意性マトリクス**: 各モデルの per-fold IC 系列（`oof_backtest.rank_ic_by_period`
  ＝`{test_ym: ic}`）を**共通 test 期でペアリング**し、差 IC_A−IC_B の平均を **定常ブートストラップ**
  （Politis & Romano 1994・リサンプル単位を幾何長ブロックにして fold 間相関を標本内に保存）で検定する。
  **全ペアを同時に検定するので多重比較を補正する**（Bonferroni：α = 0.05 ÷ 実際に検定した組数。
  6モデル＝15組なら 0.0033）。差の p 値が補正後 α を下回れば有意で、CI も同じ α の区間で出す
  （p の規則のほうが厳しいので、有意なら CI は 0 を跨がない・[ADR-0063](adr/0063-significance-is-p-below-corrected-alpha.md)）。
  `run_comparison` は全モデルペアの上三角を `significance_matrix` として返し、`/analysis` の比較ビューが
  ▲（行モデル優位）/▼（劣位）/n.s.（有意差なし）で表示する。補正前（#741 まで）は alpha が判定に届かず、
  15組を「95% CI が 0 を跨がない」で判定していた。p は各裾を `(count+1)/(n_boot+1)` で数え、平均がちょうど 0 の
  リサンプルは両裾に数える（差が全期 0 なら p=1・差の向きを入れ替えても p は同じ・#802）。
- **分位単調性**: top−bottom spread へ畳むと中間分位の U 字/非単調（過学習・不安定シグナル）が隠れる。
  `oof_backtest.monotonicity` は期毎の Spearman(分位idx, 分位平均リターン) の mean/std、隣接分位の
  正順率（`adjacent_increasing_rate`）、および「単調増が偶然でない」片側ブートストラップ p 値を返す。

> **なぜ Nadeau-Bengio ではなく定常ブートストラップか**: Nadeau & Bengio (2003) の補正 t は
> train/test の重複比を要するが、`oof_backtest` は per-fold の train/test サイズを保持しない。
> 定常ブートストラップは分布仮定もサイズ情報も不要で、系列相関を保存したまま平均の分布を得られる。
> ADR-0004 が確立した OOF-first 哲学を「差の有意性」まで押し進める補強であり非矛盾。
> 参考: Politis & Romano (1994) DOI:10.1080/01621459.1994.10476870 / Nadeau & Bengio (2003) DOI:10.1023/A:1024068626366。

**この検定の限界（[ADR-0084](adr/0084-overlapping-oof-differences-are-tested-with-ewc.md)）**: 3 か月おきの期に 52 週先の答えを
使うので、隣り合う約 4 期の答えが重なる。期が 8〜20 しか無いと定常ブートストラップはこの重なりを吸収しきれず、差が無くても
名目 5% の数倍の割合で「有意」を出す。比較画面の ▲▼ と過去の p は**目安**として読み、新しい事前登録では
`model_stats.paired_ewc_significance`（余弦の成分からばらつきを見積もり、自由度の小さい t 分布で読む）を使う。

**本番の設定の行（#1115・[ADR-0070](adr/0070-search-selects-in-two-stages-for-top-k-buying.md) 決定 6）**: 比較はどのモデルも
スキーマ既定の設定で回すが、M-2 は本番で探索の 1 位の設定が動いていて、既定の行は実際に買っている M-2 ではない。
そこで比較の画面と `measure_top_k_veto` の λ の参考に、`plugin_tuned_params` を画面と同じ射影
（`plugins.tuning.project_tuned_params`）で写した設定の行「M-2（本番）」を既定の行の直後に足す
（`run_comparison(include_production=True)`・行は `variant="production"`）。本番の設定は採点と同じ期で選ばれているので
成績は実力より良く出る（**選択の楽観**）——行に `selection_optimism` を付け、**▲▼ にも Bonferroni の組数にも入れない**
（判定は既定の行どうしのまま）。データが探索した日から変わっていても行は出し、`panel_changed` で注記する（指紋は毎晩の
収集で変わるので、変わったら出さないと探索した当日しか出ない）。本番の設定が無いときは理由だけの行になる。偏りの無い
比較は `prediction_snapshots`（#1005）が 52 週たまってから本当の OOS で行う。OOF 運用再現にも本番の行を足した（#1123・§11.7.5）。

### 9.13 OOF の現実性強化：業種中立rank-IC＋ネットターンオーバーコスト（#368・ADR-0018）

生 rank-IC と 100%回転固定のネット spread だけでは、**業種ベットと真の銘柄選択力**／**低回転な安定モデルと高回転モデル**を区別できない。#368 は `oof_backtest` に `meta_by_ym`（残差と同順の `{ym:[(stock_id, industry)]}`・`build_oof_meta` が build_snapshots 出力から組む）を渡したときのみ算出する2指標を**純後処理・追加学習/Egress ゼロ・numpy 不要**で足す（無印キーは不変＝後方互換）。

- **業種中立 rank-IC**（`rank_ic_industry_neutral`）: 各期・業種内で yhat/y_true をそれぞれ平均順位化→業種平均順位を引く（順位デミーン）→全業種プールして Spearman → サンプル数加重平均。「素材>ハイテクを WTI で一括に並べる」ようなセクター傾斜で稼いだ IC を除去し、**業種内の真の銘柄選択力**だけを測る（`industry=None` の行・単独業種は除外）。
- **実効ターンオーバー＋ブレークイーブンbps**（`effective_turnover` / `breakeven_cost_bps`）: 隣接期の top/bottom 分位メンバー（stock_id）の Jaccard 非重複（入替割合 0..1）を平均＝実効ターンオーバー。ブレークイーブンbps＝ロングショート spread が消える片道コスト水準 `gross·50/turnover`（既存 `cost_bps`（#316）と同一規約：net = gross − (cost_bps/100)·2·turnover=0 の解）。gross・turnover はともにリバランス頻度に比例するため **breakeven は比で頻度不変＝モデル横断で直接比較できる単一スカラー**。低回転な安定モデルほど大きい（コスト耐性が強い）。`long_short_spread_net_turnover` は実効回転で控除したネット、`annual_turnover`（＝回転×`rebalance_per_year`）は参考値。

`model_comparison` へ透過し `/analysis` の比較ビューが「生IC ／ 業種中立IC」「ブレークイーブンbps ／ 実効ターンオーバー」を並置する。M-3（週次残差を月へ束ねるため1銘柄が同月複数行）は分位メンバーを stock_id 集合で dedup するため Jaccard は近似的だが頑健。参考: Grinold & Kahn "Active Portfolio Management"（turnover-adjusted・業種中立）。

---

## 10. 売り候補ランキング（保有銘柄の売り時）

`plugins/sell_ranking.py`

### 10.1 概要

買い系モデル（§1 総合リターン・§2/§3 割安スクリーニング・§6 おすすめ銘柄・M 系）が**全銘柄ユニバースから「買い」を探す**のに対し、本モデルは**ユーザーが入力した保有銘柄リスト**の中から売る銘柄を選ぶ。**手法は 1 つだけ**で、パラメータは保有の入力（`holdings`）だけ（[ADR-0071](adr/0071-sell-ranking-keeps-only-the-measured-best.md)）。並びのキーは売り専用の予測 S2（[ADR-0076](adr/0076-sell-ranking-orders-by-the-sell-quantile-model.md)）。

保有銘柄はサーバに保存しない（都度入力＋ブラウザ localStorage 記憶）。購入単価は損益（PnL）表示のみ。

### 10.2 判定

$$
\text{並び} = \hat{q}_i \text{ の昇順}, \qquad \text{SELL} = \text{先頭 } \lfloor m / 5 \rfloor \text{ 社} \setminus \text{今の買い候補}
$$

$\hat{q}_i$ は S2 の現在の予測（52 週先リターンの下側 20% 点・`sell_quantile_scores.q20`）、$m$ は予測がそろった保有の数。残りは `HOLD`、予測が無い保有は「データ不足」で末尾（同値は証券コード順）。下位の切り方は上位層の売り側spread（§11.7.2）の計測（`in_layer_short_side`・昇順の先頭 m // 5 社）と同じ。**m < 5 なら SELL は付かない**——少ない保有に合わせて 1 社へ切り上げる規則は測っていないので足さない。

**今の買い候補**は、M-6 と M-2 それぞれの μ̂ の上位 10 社（今買える社の中・画面の買い候補と同じ一覧）。下位 1/5 に入っていても `HOLD` にし、外した分を次に低い社で埋めない（[ADR-0088](adr/0088-sell-ranking-spares-current-buy-candidates.md)・#1419）。買いと売りで違う予測を使うため、これが無いと、M-2 だけが選んだ社が買った当日に `SELL` になりうる（過去の期の運用再現で、買った社の 25.8%）。測る前に規則を固定して比べ（[`prereg/sell-scale.md`](prereg/sell-scale.md)）、外しても成績が目に見えて悪くならないことを確かめた。**成績が良くなったという意味ではない。**

S2 は、M-6（`macro_enet`・§16）と同じパネル・前処理・内側 CV で、当てる答えだけを下側 20% 点に替えた L1+L2 の分位回帰（§15 の候補の表）。M-6 の実行が同じ夜に解いて保存する。

**S2 が使えない回**——表が空（未保存・予測が全社同じ値の回）か、S2 の断面の日付が M-6 と違う——は、保有**全体**を M-6 の現在μ̂（52週先リターン・`read_producer_scores`）の昇順で並べ、理由を応答の `sell_key_fallback` と画面に出す（`choose_sell_keys`）。保有ごとに S2 と μ̂ を混ぜない（下側の分位と平均は尺度が違い、混ぜると順位が壊れる）。実際に使った出どころは応答の `sell_key_source`。

### 10.3 この手法だけを残した根拠

1. **μ̂ の出所**: 全社の売り側spread（§11.7.2・ADR-0022）で M-6 が最良（2026-10-30・#1058: M-6 +0.1097 > M-1 +0.0968（p=0.10）> M-2 +0.0841（p=0.001 で有意に劣後））。M-3 は M-4 の共通域に入らず売り側で測られていない
2. **保有に近い母集団でも効く**: 1 つ前の期に買いの並びで上位 20% だった社の中で、μ̂ の下位 20% は層の平均を下回る社を選べていた（期平均 +1.5〜+6.1%・正の期 71〜94%・17 期・ADR-0069）
3. **−R_macro を足すと悪化**: 未来情報込みの上限でも全社 −2.74%（p=0.002）・層の中も同じ向き（#1073）
4. **外したもの**（売りとして一度も測られていない）: 財務指標のプリセット（バランス型・割高警戒型・業績悪化重視）と観点ウェイト、売りスコアの絶対閾値と `REDUCE`、価格トレンドによる札の補正、R3 足切り
5. **売り専用の候補 S1 は上回らなかった**: 当てる答えを「その月の下位 1/5 に入るか」に替えたロジスティック回帰（S1）を、M-6 と同じパネル・fold・規模の中立化で測った（#1152・事前登録 [`prereg/sell-dedicated-model.md`](prereg/sell-dedicated-model.md)）。上位層の売り側spread の差 +0.0029（p=0.588）・全社 −0.0001（p=0.902）で判定は据え置き（2026-11-10）
6. **売り専用の候補 S2 は上回り、並びのキーにした**: 当てる答えを 52 週先リターンの下側 20% 点に替えた L1+L2 の分位回帰（S2）を同じ条件で測った（#1158・事前登録 [`prereg/sell-quantile-model.md`](prereg/sell-quantile-model.md)）。上位層の売り側spread の差 +0.0161（p=0.007・16 期）・全社 +0.0071（p=0.035）で判定は採用（2026-11-12）。19 期のうち 2 期は S2 の予測が全社で同じ値になり測れなかった。夜間の所要と保存を 3 晩確かめたうえで、本番の並びのキーを S2 へ切り替えた（2026-11-15・#1201・[ADR-0076](adr/0076-sell-ranking-orders-by-the-sell-quantile-model.md)）。1〜3 の実測は、S2 が使えない回の倒れる先を M-6 の μ̂ にしている根拠として残る

旧式の売りスコア $\sum_i w_i(-z_i)/\sum_i w_i$ は上位層の売り側spread の上限版の計測だけに残る（`scripts/sell_mu_source_bakeoff.py::sell_score`）。

### 10.4 参考表示（判定に使わない）

`stock_price_weekly.close_last` から各保有銘柄について算出して表に並べる：

- **13週リターン** $= P_t / P_{t-13} - 1$（週次データ < 8 週なら算出せず `不明`）
- **52週高値からの下落** $= P_t / \max(P_{t-51..t}) - 1$
- **トレンド分類**: 13週リターン ≤ −10% → `下落`、≥ +10% → `上昇`、その間 → `横ばい`

### 10.5 制約・前提

1. M-6 の μ̂（`macro_enet_scores`）が永続化されていること（`depends_on=["macro_enet"]`）。未実行なら runner が 400。μ̂ と S2 の予測は夜間バッチ（`nightly_scores.NIGHTLY_MODELS`）の M-6 の実行が毎晩更新する
2. 保有コードは証券コード4桁。DB 未収録（ETF・外国株・未上場）は `not_found` に集約し判定対象外
3. 売りの成績は OOF の検証期（3 か月おき・17〜19 期）の平均で、将来を保証しない。投資助言ではなく保有整理の参考
4. S2（§10.3 の 6）の予測は、M-6 の実行が同じパネルで解いて `sell_quantile_scores` へ毎晩保存する（#1202）。予測が全社同じ値の回は保存しない（表が空になり、§10.2 の規則で M-6 の μ̂ へ倒れる）。学習・保存が失敗した晩は表が前の晩のまま残り、日付の食い違いで同じく倒れる。その晩の夜間バッチは非ゼロ終了（理由 `macro_enet:sell_quantile`）になり、バッチの失敗として起票される（#1237）。全社同値の晩は失敗にしない
5. Render でもローカルと同じ規則で並ぶ（S2 の予測 `sell_quantile_scores` も毎晩 Render 用の写しへ送る・ADR-0081）。使うのは最後に同期した時点の予測
6. OOF 運用再現（§11.7.5）の売りの並びの既定は M-6 の μ̂ のまま（過去の計測と比べられるように）。S2 で並べるときは `--sell-source s2_quantile_low`（#1238）で、M-6 と同じパネル・fold で作った S2 の OOF を使い、全社同値の期はその期だけ M-6 の μ̂ で並べる

### 10.6 参考文献

- **Jegadeesh, N. & Titman, S. (1993)**. "Returns to Buying Winners and Selling Losers: Implications for Stock Market Efficiency." *Journal of Finance*, 48(1), 65–91. → https://doi.org/10.1111/j.1540-6261.1993.tb04702.x
- **Ohlson, J.A. (1995)**. "Earnings, Book Values, and Dividends in Equity Valuation." *Contemporary Accounting Research*, 11(2), 661–687. → https://doi.org/10.1111/j.1911-3846.1995.tb00461.x

---

## 11. M-2 マクロ×財務 勾配ブースティング（macro_gbdt）

`plugins/macro_gbdt.py` / `MacroGbdtPlugin`  
**カテゴリ**: 将来リターンを予測（`heavy=True`）  
**副読本**: 統計・機械学習が初めての人向けの噛み砕いた解説は [`M2_MACRO_GBDT_GUIDE.md`](M2_MACRO_GBDT_GUIDE.md)（本節はその正式・技術版）

### 11.1 概要

M-1（§9）の**非線形兄弟**。同一の目的変数（52週先対数リターン）・同一スナップショット母集団・同一のリスク-リターン幾何（μ／R2／R3／[[系統的マクロリスク曝露]]／効率的フロンティア）を共有しつつ、勾配ブースティング決定木（XGBoost）が `fin×macro` の交互作用を**自動学習**する。M-1 が手動生成した交差項は持たない。

**M-2 の価値は「M-1（OLS 線形）と M-2（XGBoost 非線形）を同一データで並置・比較し、どちらが有効かをユーザー自身が判断・改善し続けられること」**にある（VISION.md の核心）。

### 11.2 設計決定（ADR-0003）

| 決定 | 内容 |
|---|---|
| 実行アーキ | 同期 in-execute・`heavy=True`（Render では 403・ローカル限定）。モデル非永続・毎回学習 |
| データ構築 | `macro_snapshots.py` の共有ビルダー（`build_interactions=False`・`macro_nan_ok=True`）。M-1 と**同一母集団を構造保証**しつつ、マクロ欠損は NaN として保持（§11.3.1） |
| walk-forward CV | `walk_forward_cv_monthly` に `fit_predict` コールバックを注入。同一 fold・同一 r2/rmse 式を共有 |
| 内蔵比較 | 同一特徴量・同一 fold の**素 OLS ベースライン**（交差項/BIC なし）を side-by-side で出力 |
| SHAP | グローバル mean\|SHAP\|（`feature_coefs`）＋**signed SHAP**（`feature_coefs_signed`＝重要度×学習方向）＋**学習方向 corr**（`feature_shap_dir`）＋**交互作用**（`feature_interactions`＝特徴量ペア強度）＋per-stock SHAP 全社添付（#371・§11.5） |
| R1 | 出さない（OLS 固有の予測 SE。効用軸でないため欠落しても幾何は壊れない） |
| R_macro | 既存 `macro_beta` producer から流用（M-1 と軸パリティを維持） |
| 正則化 | 強正則化デフォルト（`max_depth=4`・`min_child_weight=5`・`colsample_bytree=0.8`・`reg_lambda=1.0`・`lr=0.05`）。日本株 52週リターンは低 S/N のため過学習を抑制。行の抽出は止める（`subsample=1.0`・`macro_gbdt._SUBSAMPLE`・#987）——1.0 未満では木ごとに抽出する行が行の並び（社の順）で決まり、社が 1 つ増減するだけで種を変えたのと同じだけ学習が変わる |

### 11.3 特徴量

M-1 から**交差項（`fin×macro`）を除いた**同一セット。BIC/LASSO の事前選択なし（木の暗黙選択に委ねる）。

- 財務ベース（`fin_features` multiselect）: M-1 と同一選択肢。**既定は営業利益系 5 列と `da_intensity` を除いた全選択肢**（§11.3.4・#1145。M-6 も同じ）
- マクロ（`macro_features` multiselect）: M-1 と同一選択肢（`use_macro=True/False` で制御）。**既定は M-2 が ON・M-1 が OFF**（#615。選択肢の顔ぶれは同じで、既定だけ割れている）
- モメンタム（`use_momentum`、既定 OFF）: M-1 と同一。**M-2/M-6 で ON/OFF を honest OOF 実測した結果、共通 (ym,ec) 域では4検定すべて補正後 α を通らず符号も負のため既定 OFF を維持**（`python -m scripts.momentum_gate`・ADR-0045）。**窓（`momentum_window`）も 2026-09-04 に [3,6,12,18,24] を実測して棄却**——M-2 は共通域で全窓が基準以下、窓24 は **−0.0264（p=0.001）で有意に悪化**した（[ADR-0050](adr/0050-hyperparameter-search-must-align-populations.md)）
- **価格行動系（`price_features` multiselect、既定 OFF・Issue #364）**: M-3（§13）と**共有**する銘柄固有の遅行特徴量（週次実現ボラ `px_rvol`・出来高z-score `px_volz`・52週高値乖離 `px_high52dev`・4週リバーサル `px_rev4w`）。定義の正本は `macro_snapshots.build_price_features`（M-2/M-3 共有）。実現ボラ・出来高z・リバーサルは**非線形/閾値効果が強く GBDT の得意領域**。各スナップショット `snap_idx` 時点の既知値（未来を覗かない・`px_high52dev` の52週 warmup 分は nan → XGBoost がネイティブ処理）を momentum の直後に追加する。**追加収集ゼロ・追加 Egress ゼロ**（`volume_sum` は `StockPriceWeekly` 由来で取得済）。px_* は全て無次元→木で単調不変・次元整合 OK。`use_momentum` と同様に**M-2 側でゲート**し M-1 の OLS 特徴を汚さない。**既定 OFF は保守設定**で、OOF 前後比較（rank-IC / long-short spread / hit-rate）と個別 ablation で有効性を確認してから DEFAULT_PRICE_FEATURES を既定化する（「検証→全選択化」パターン）。参考: Jegadeesh & Titman 1993。

#### 11.3.1 マクロ欠損の扱い（NaN 許容・M-2 専用）

マクロ特徴量は**日付単位**（全企業共通）だが、各企業の現在スナップショット日付（最終週次株価日）はバラバラ。カバレッジの薄いマクロ系列（最近追加・凍結・年次のみ等）を選ぶと、その系列が欠損する日付の企業が一斉に脱落する。M-1（OLS）は欠損で当該スナップショットを破棄するしかないが、**M-2 は XGBoost が NaN をネイティブ処理できる**ため、`build_snapshots(macro_nan_ok=True)` で**マクロ欠損を `float('nan')` として保持し企業を残す**。

- **表示企業母集団は財務特徴量＋株価履歴で決まる**（マクロ選択に依存しない）。薄いマクロ系列を足しても企業数が激減しない。
- 表示可否は `min_coverage`（特徴量充足率下限・既定 0.5）が graceful に制御。マクロが欠損だらけ（>50%）の企業のみ除外。
- 財務特徴量の欠損は従来どおり厳格除外（企業固有・コア指標）。NaN 許容は**マクロのみ**。ただし書類で「無い」と確かめた空欄だけは、判定の前に 0 で埋める（§11.3.2）。
- 内蔵 OLS ベースライン（§11.2）は NaN を扱えないため、`fit_feature_columns`/`transform_feature_row`（`plugins/utils.py`）が**学習フォールドの列平均で補完**（学習統計のみ使用＝リークなし・正規化後ほぼ 0 の中立値）。XGBoost 経路は補完せず NaN のまま学習・予測・SHAP する。

#### 11.3.2 財務の空欄のうち「無い」と確かめたもの（0 で埋める・M-2/M-6 共有・#950/#983）

財務特徴量が 1 つでも空欄の行は捨てる（上の厳格除外）。そのため、無配の会社と研究開発をしていない会社は、配当利回り・R&D 集約度が空欄になるだけで学習と予測から丸ごと外れていた。空欄のうち**書類の実物で「無い」と確かめたもの**だけを、`build_snapshots` へ渡す前に 0 で埋める（`macro_snapshots.apply_fin_fill`。本番の切り替えは定数 `FIN_FILL` の 1 つで、M-2 と M-6 が共有する）。

- `div_yield`: `dps` が空欄か 0 で、株価がある行を 0 にする。無配の会社は有価証券報告書の 1 株配当を 0 ではなく「−」で載せるので、数値として読めず空欄になる（2026-10-15 に 8 社を書類で確認・タグの取りこぼしではない）。
- `rd_intensity`: `pl_rd_expenses` が空欄で、売上 > 0 の行を 0 にする。研究開発をしていない会社は「研究開発活動 該当事項はありません」と書き、研究開発費の数値要素を持たない（同じく 8 社で確認）。
- **株価が空欄の行・売上が空欄か 0 の行は埋めない**。赤字や無配と関係の無い欠けで、0 にすると別の意味になる。
- 判定に使う生の値（`dps`・株価・研究開発費・売上）は、断面と同じ行の基準の VIEW から引く（VIEW はこの 4 列を補正せずに出す）。
- `financial_metrics` VIEW は変えない＝factor premia・sector_ols など他の読み手には効かない（`PREPROCESS_VERSION` は上げない）。M-1 は埋めない（交差項と BIC 選択を持ち、母集団が別物）。
- **根拠**（2026-10-17・`momentum_gate --fin-fill`・共通 (ym,ec) 域・18 期・M-2 は種 5 個の平均）: 学習パネルは 95,807 行・1,820 社から 171,997 行・3,338 社に広がった。もとから財務が揃っていた行での差は 4 検定とも正で、補正後 α（0.0125）で有意なものは無く、95%CI が丸ごと 0 より下のものも無かった（数値は #950）。
- **所要**: 学習行が約 1.8 倍になるので、同じゲートで M-2 の CV は 210 秒から 441 秒、M-6 は 195 秒から 230 秒に伸びた。
- PER を益利回り（E/P）へ置き換えて赤字の会社も入れる案は、F を揃えた列を VIEW に足してから測り、採った（§11.3.3）。

#### 11.3.3 PER を益利回り（E/P）へ置き換える（M-2/M-6 共有・#950）

`per` は赤字の行で空欄になるので、上の厳格除外で赤字の会社が学習と予測から丸ごと外れていた。M-2 と M-6 は、`build_snapshots` へ渡す前に特徴量の `per` の列を `financial_metrics.earnings_yield`（`(pl_eps ÷ stock_price) ÷ F`。per と同じ分割補正係数 F・赤字の行にも負の値が入る）へ差し替える（`macro_snapshots.apply_fin_fill` の中で 0 埋めの後に掛ける。本番の切り替えは定数 `FIN_EARNINGS_YIELD`）。

- **列の名前は `per` のまま**で、値の向きは逆（大きいほど割安）。M-2 の SHAP・M-6 の係数に出る `per` は E/P のことで、符号の読み方が per と逆になる。
- E/P の無い行は `per` も空欄にする（per と E/P を 1 つの列に混ぜない）。E/P を 1 行も読めなければ止まる（全行の per が空欄になるのを防ぐ）。
- **単調性の制約（§11.4.1）の `per` の向きは +1 に反転する**（`_build_monotone_constraints`）。−1 のままだと「割安ほど将来リターンが低い」を木に強制する。根拠の計測（下）の M-2 は制約なしの候補で回したので、制約ありの本番の組み合わせは次の探索の周回で測り直される。
- M-1 には掛けない。`financial_metrics` VIEW の `per` は変えない＝他の読み手には効かない（`PREPROCESS_VERSION` は上げない）。
- **根拠**（2026-10-30・`momentum_gate --earnings-yield`・共通 (ym,ec) 域 51,156 行・19 期・Bonferroni α 0.0125・M-2 は種 5 個の平均）: 学習パネルは 174,900 行・3,346 社から 204,216 行・3,442 社に広がった。M-2 は rank-IC が +0.0133（95%CI [+0.0064, +0.0208]・p=0.003）で有意に改善、M-6 は rank-IC −0.0037（p=0.30）・short_side_spread +0.0002（p=0.93）で差なし（悪化の証拠なし）。両モデルとも採った（ユーザー判断・2026-10-31・数値は #950）。

#### 11.3.4 営業利益系と減価償却の列を既定から外す（M-2/M-6 共有・#1145）

財務特徴量が 1 つでも空欄の行は捨てる（上の厳格除外）ので、営業利益を開示しない会社（IFRS の一部・#905）と減価償却費のタグを持たない会社が、その列のせいで学習と予測から外れていた。M-2 と M-6 の `fin_features` の既定から、営業利益系 5 列（`op_margin`・`op_growth`・`z_op_margin`・`delta_op_margin`・`z_op_margin_sec`）と `da_intensity` を外した（正本は `macro_snapshots.M2_M6_DROPPED_FIN_FEATURES`）。

- 外した列は空欄の判定にも使わないので、母集団が広がる。選択肢には残るので、画面で選べば従来どおり使える。
- M-1 の既定（`DEFAULT_FIN_FEATURES`）は変えない。VIEW も変えない（`PREPROCESS_VERSION` は上げない）。
- **根拠**（2026-11-09・`momentum_gate --fin-drop`・共通 (ym,ec) 域 60,214 行・19 期・8検定 Bonferroni α 0.00625・M-2 は種 5 個の平均）: 学習パネルは 206,241 行・3,477 社から 209,358 行・3,514 社に広がった。8 検定とも補正後 α を通らず、有意な悪化は無かった（M-2 rank-IC +0.0083・p=0.008／M-6 short_side_spread −0.0032・p=0.009 は 95%CI が負側に収まる悪化の傾向）。事前に置いた目安（どちらの指標も有意に悪化しない条件のうち社数が最も多いもの）で `drop_op_da` を採った（ユーザー判断・2026-11-09・数値は #1145）。

#### 11.3.5 割安の指標は各月末の株価で計算する（M-2/M-6 共有・#1420）

`financial_metrics` の `per`（中身は E/P）・`pbr`・`div_yield`・`nc_ratio` は、過去の行では決算期末の株価、最新の行だけ今の株価で計算した値。そのまま学習に使うと、学習の行は約 1.5〜15 か月古い株価、今日の予想は最新の株価となり、同じ名前の特徴量の作り方がそろわない。M-2 と M-6 は、断面の 1 行ごとに、その行の月末の週次終値で 4 列を計算し直す（`build_snapshots(value_sources=)`。学習の行も今日の断面も同じ 1 か所を通る。本番の切り替えは定数 `macro_snapshots.VALUE_ASOF`）。

- 材料は、その月末に使える決算の 1 株利益・1 株純資産・配当・株数・ネットキャッシュと、VIEW と同じ分割補正（`value_features_at`）。保存済みの株価は読まないので、後の株価が過去の行に残っていても学習へ混じらない。
- **行は増減しない**。元が空欄の行の扱いは §11.3.2 のまま。計算できない値（無配の配当利回りなど）は元の値を残す。材料を 1 行も読めなければ止まる。
- M-1・推薦の重み・業種別の回帰・画面の値には掛けない。`financial_metrics` VIEW は変えない（`PREPROCESS_VERSION` は上げない）。
- **根拠**（2026-12-15・事前登録 `docs/prereg/value-asof.md`・20 期・EWC 両側 5%）: 買いの rank-IC の差は M-2 +0.0059・M-6 +0.0058、売り側spread の差は +0.0079・+0.0041 で、どれも有意ではない。悪化が見られなかったので採った。**予測が良くなったとは言えない**（[ADR-0089](adr/0089-valuation-features-use-each-month-end-price.md)）。

#### 11.3.6 株式移転の新会社の最初の通期の前年比を前身から埋める（M-2/M-6 共有・#1465・2026-12-18 採用）

単独の株式移転（前身 1 社が新しく作った持株会社の完全子会社になる）で新しい EDINET コードになった会社は、新会社の最初の通期で VIEW の前年比（`rev_growth`・`eps_growth`・`delta_roe`）が空欄になる。上の厳格除外で、通期が 2 期そろうまでの 1〜2 年、学習と予測（と売り専用の予測 S2）から外れる。株価は新会社のコードに前身の履歴ごと入っているので、途切れているのは財務だけ。

- 台帳（`succession_ledger.SUCCESSIONS`）に載せた新会社だけ、最初の通期の空欄の前年比を、期末が 300〜430 日前の前身の通期と比べた値で埋める（VIEW と同じ式・同じ丸め。EPS は前身の値 ÷ 株式移転の比率）。VIEW が値を出している列と、2 期目以降の行は変えない（`macro_snapshots.link_successions`）。
- 台帳に載せるのは前身 1 社の単独の株式移転で、新会社の最初の通期が前身の通期と同じ規模で続く会社だけ。共同株式移転・経営統合・変則決算で EPS が半期分の会社は理由を付けて外す（`succession_ledger.EXCLUDED`）。
- 経営統合の前の準備会社の通期（株式 1 株・資産 0 など）は入力から外し、その次の通期の前年比も空欄にする（`SHELL_ROWS`）。
- M-1 には掛けない。`financial_metrics` VIEW は変えない＝画面の成長率は空欄のまま（`PREPROCESS_VERSION` は上げない）。本番の切り替えは定数 `macro_snapshots.FIN_SUCCESSION` で、`momentum_gate --fin-succession`（共通域）で悪化しないことを測ってから決める。2026-12-18 の計測は M-2 / M-6 とも差なし（4 検定とも ns・学習期間で戻った行は 7 行）で、本番を True にした（#1465）。成績のためではなく、組み替えた新会社を今の予測と売りの判断に入れるため。

#### 11.3.7 銀行・保険・売上の無い医薬品の構造的な空欄を中央値で埋める（M-2/M-6 共有・#1466・**本番は未採用**）

銀行・保険は売上・D/E・ネットキャッシュが業種として存在せず（VIEW の `de_ratio` は 2 業種を外す・売上系は空欄）、売上の無い創薬ベンチャーは売上を分母にする列が空欄になる。上の厳格除外で、この約 110 社は学習と予測（と S2）から丸ごと外れる。

- 埋めるのは次の列の**空欄だけ**: 銀行業・保険業の行は売上系の 5 列（`net_margin`・`cf_ratio`・`rev_growth`・`z_cf_ratio`・`rd_intensity`）と `de_ratio`・`nc_ratio`。医薬品で売上の無い行（`net_margin` が空欄＝売上が空欄か 0）は売上系の 5 列。ほかの業種で売上が空欄の社は取り込み漏れのことがあるので埋めない（`macro_snapshots.fill_structural_blanks`）。
- 値は、その行の期末から遡る 12 か月（期末が (期末 − 365 日, 期末]）にある、埋める対象でない社の値の中央値。その期末より後の値は使わない。0 で埋めないのは、利益率 0%・D/E 0 が銀行として不自然な値だから。創薬ベンチャーの本当の R&D 集約度は非常に大きいので、中央値は「平均的」に見せる。
- M-1 には掛けない。VIEW は変えない（`PREPROCESS_VERSION` は上げない）。本番の切り替えは定数 `macro_snapshots.FIN_STRUCTURAL`（既定 False）で、`momentum_gate --fin-structural`（共通域・群ごとの内訳つき）で測ってから決める。2026-12-19 の手元の財務では、財務特徴量がすべて揃う社が 3,816 → 3,929 社（銀行 84・医薬品 15・保険 14）に増える。

### 11.4 walk-forward CV と early_stopping

各フォールド（train 月 < test 月・`min_train_months=6`・`step_months=3`）で:

1. y を p1-p99 winsorize（X は winsorize しない。木は単調不変）
2. train の時系列末尾の**月を丸ごと**、行数が 20% に最も近くなるだけ `eval_set` にする（リーク安全・実運用設定を模す）。
   行の番号で末尾 20% を取ると区切りが月の途中に落ち、同じ月のどの社が fit 側・検証側に入るかが社の並びで
   決まるので、月の塊で取る（`macro_gbdt._VALID_SPLIT`・#969。共通域の対比較で劣後しないことを確かめ、
   行の抽出を止める `subsample=1.0` と合わせて 2026-10-18 に切り替えた・数値は #969・#987。2 つを合わせると、
   社の順を 4 通り変えても最終モデルの木の本数の揺れは幅 1 で、行で取るままだと幅 53 残る）
3. `early_stopping_rounds`（既定 40）で過学習を検知して学習停止
4. `best_iteration` を記録

**最終モデル**: CV フォールドの `best_iteration` の中央値を `n_estimators` として全データで refit。直近月を捨てず予測に活用。

#### 11.4.1 経済符号の単調性制約（monotone_constraints・#366）

BIC/LASSO の事前選択を持たない M-2 は全特徴量を木に丸投げするため、低 S/N な日本株 52週先リターンでは**符号が経済理論と逆の過学習分岐**が生じうる。`use_monotone_constraints`（checkbox・**既定 OFF**）を ON にすると、符号が経済理論から明確な財務比率のみ XGBoost の [`monotone_constraints`](https://xgboost.readthedocs.io/en/stable/tutorials/monotonic.html) で「特徴量↑→予測 μ̂ ↑（+1）/↓（−1）」を木の分岐に強制する（Chen & Guestrin 2016 KDD）。

- **符号表**（`plugins/macro_gbdt.py::_MONOTONE_SIGN`・唯一の源）: `pbr`/`per`/`de_ratio`→**−1**（割高・高レバレッジ→将来リターン低）、`roe`/`roa`/`op_margin`/`div_yield`→**+1**（クオリティ・インカム→将来リターン高）。
- **収載しない = 0（制約なし）**: マクロ系（符号がレジーム依存）・業種内Zスコア（`z_*`）・曖昧な成長/流動性指標（`equity_ratio`/`sales_growth`/`profit_growth`/`current_ratio`）・モメンタム・`px_*`・交差項。`_build_monotone_constraints(all_feat_names)` が列位置に整合したタプルを組み（numpy 入力は列名を持たないため位置整合が必須）、`xgb_params` 経由で **CV の `fit_predict` と最終モデル双方**へ自動注入する。
- 本制約は符号の**事前知識**の唯一の注入点。signed SHAP（§11.5・`feature_shap_dir`・#371）は学習後に木が実際に付けた方向の**事後**診断であり、本制約の事前符号とのクロスチェックに使える（符号表の妥当性検証が M-2 内で完結）。符号がモデル構造として保証され解釈性も上がる。
- **検証方針**: ON/OFF を OOF rank-IC（§11.7）で直接比較し、特に **fold 間 std の低下（頑健化）** を確認してから既定化を判断する（`use_momentum`/`px_*` と同じ保守ゲート）。native XGBoost 機能（新パッケージ不要・次元不変）で ADR-0002（M-1 の交差項却下）とは別軸・非抵触。M-5（§14・XGBRanker）も `execute` を継承し、ランカーも `monotone_constraints` を受理するため同一符号表がそのまま効く。詳細は ADR-0019。

#### 11.4.2 セクター/サイズのカテゴリ特徴量（#370）

XGBoost は業種別の分岐や**セクター×マクロ交互作用**（素材×WTI・ハイテク×DXY 等）を木で暗黙学習できるが、業種情報がモデル入力に無ければ学習しようがない。M-1 は交差項を ADR-0002 で却下しているため、これは**木ならではの拡張**（3兄弟の差別化に寄与）。`use_sector_features`（checkbox・**既定 OFF**）を ON にすると、`build_snapshots` が既に算出済の `(industry, size=bs_total_assets)` メタから 2 列を **M-2 `execute` 内で後付け連結**する（`build_snapshots` は無改変＝M-1 の OLS 特徴を汚さない）。

- **`log_size`**: `log(bs_total_assets)`。木は単調不変ゆえ log/raw で分岐は不変だが解釈性で log を採る。欠損（None/非正）は `float('nan')`（XGBoost がネイティブ処理・「不明」相当・fold 非依存でリークなし）。
- **`sector_te`**（業種の**リークフリー target encoding**）: 業種を「その業種の平均リターン」で数値化する。**リークが最大リスク**（#375 で旧 IC 0.33 が 52週先ラベルの前方リーク由来と判明した反省）のため、**必ず学習 fold 内の業種平均のみ**で fit する — CV は `_wrap_sector_target_encoding` が各 fold で学習集合だけから業種→平均リターン写像を作り test にも同一写像を適用（test 自身のラベルは使わない）、最終モデル/現在断面のスコアリングは全学習データで fit（current にラベルは無く無リーク）。未知/欠損業種（「不明」含む）は学習集合の全体平均へフォールバック。
- **列構成**: `model_feat_names = all_feat_names + [log_size, sector_te]`（末尾 2 列）。`monotone_constraints`（§11.4.1）は両列を 0（符号が業種・レジーム依存）とする。SHAP・per-stock SHAP・`selected_features` も `model_feat_names` で揃う。**OLS ベースライン CV は sector-free の base 特徴のまま**回す（XGB と OLS の差＝非線形性の効果を切り分ける・M-1 の交差項却下と同型）。
- **方式選択**: (A) native categorical（`enable_categorical`＋pandas category）は `np.array(float)` パイプラインを DataFrame へ変える改修が要る（effort M）ため本 Issue では見送り、追加収集ゼロ・VIEW 列追加ゼロで実装できる (B) リークフリー target encoding を採用。`tuning_search_space` の `use_sector_features` 軸で OFF/ON を自動比較できる。
- **検証方針**: OOF rank-IC（§11.7）の ON/OFF 前後比較＋ SHAP でセクター/サイズ特徴の寄与を確認してから既定化を判断する（`use_momentum`/`px_*`/`monotone` と同じ保守ゲート）。M-5（§14・XGBRanker）も `execute` を継承し、ラッパーは 3 引数呼び出し（`pass_train_groups`）を素通しするため同一の sector 特徴がランク学習にもそのまま効く。参考: XGBoost 公式 Categorical Data docs; ADR-0003（M-2 GBDT）。

#### 11.4.3 ハイパーパラメータ探索（探索空間と選び直し）

walk-forward OOF rank-IC を目的関数とする共有の探索基盤（`plugins/tuning.py` + `hyperparameter_search.py`・
#264〜#267・ADR-0007）で M-1 / M-2 / M-3 の既定を探す。月次の回し方は `scripts/run_monthly.py` の `TUNE_MATRIX`
（M-1 と M-3）。**M-2 は月次に居ない**: 日中枠の残りで固定の候補集合を回し切る探索の周回
（`scripts/run_daytime.py` の `tune_cycle:macro_gbdt`・#1114）が月 1 回反映する（#1118・ADR-0070 決定 5）。

- **劣化防止は保存値との比較ではなく、候補プールへの champion（本番の params）投入で担う**（#590・ADR-0047）。
  永続化済みの `objective_value` は「そのとき存在したパネルでの値」で、パネルは毎晩伸びるので月をまたいだ比較が
  成立しない（実測: 0.5068=10 fold / 0.2614=11 fold / 0.0221=55 fold＝**fold が少ない候補ほど高く出る**・
  ADR-0045 と同型）。本番 params を投入すれば `best >= champion` が構造的に成立するので persist は常に成功し
  （exit 0）、水準の移動は WARNING と `plugin_tuned_params` の `prev_objective_value` /
  `champion_objective_value` / `n_periods` / `n_oof_samples` に残る。
- **M-2 の探索空間の正本はコード**（`plugins/macro_gbdt.py` の `MacroGbdtPlugin.tuning_search_space`。軸と候補の
  値はここへ書き写さない）。軸は木構造・正則化の XGBoost パラメータ、符号事前知識（`use_monotone_constraints`・
  §11.4.1）、セクター/サイズ特徴（`use_sector_features`・§11.4.2）。探索は random（件数は `run_daytime.JOBS["tune:macro_gbdt"]`）。
- **固定して探索しないもの**（`base_params`。`params_schema()` からは消さないので画面では手動で動かせ、保存済みの
  調整値に残る値は `project_tuned_params()` が固定値で上書きして画面へ出す）:
  - **モメンタム2軸（`use_momentum` / `momentum_window`）は OFF**（#604・[ADR-0050](adr/0050-hyperparameter-search-must-align-populations.md)）。
    窓を伸ばすほど warmup で行が落ち、当てにくい銘柄が消えてスコアが上がる＝母集団を動かす軸で、
    `hyperparameter_search` は各候補をその候補自身の母集団で評価するため、探索は毎月 `momentum_window=18` を
    選び続けていた。共通 (ym,ec) 域で測り直すと M-2 の窓18 は −0.0072（符号反転）、窓24 は −0.0264（p=0.001）で
    有意に悪化（`python -m scripts.momentum_gate --models risk_return,xgb_m2 --windows 3,6,12,18,24`）。木モデルは
    列がそのまま入るので外すと **μ̂ は変わる**（向きは実測では改善側）
  - **行の抽出の割合 `subsample` は本番の 1.0**（#987・2026-10-18）。1.0 未満は社の順への依存を持ち込み、探索に
    残すと選ばれうる（2026-10-01 の 1 位は 0.4）
- **選び直しの段**（#984・2026-10-18・ADR-0047 の追記）: 探索の後に上位 5 候補（＋本番の候補）を種 5 個で回し
  直し、種の平均で選び直す（`run_daytime.JOBS["tune:macro_gbdt"]` の `--confirm-top` / `--confirm-seeds`）。M-2 は種だけで OOF rank-IC が
  0.009〜0.019 動き、1 回の種で選ぶと上位どうしの差が種の揺れに埋もれる。
- **段の中は 2 段で選ぶ**（#1113・2026-11-02・[ADR-0070](adr/0070-search-selects-in-two-stages-for-top-k-buying.md)）:
  運用は 1 モデルの画面から上位 10 社を買う（運用の K）。段の候補を共通期・種平均の系列でそろえ、①rank-IC の 1 位より
  有意に悪い候補（片側・補正前 α=0.05）を外し、②残り（同点の集合）の中で上位10社超過（μ̂ の順）の平均が最大の候補を
  採る。2026-11-01 の上位 5 候補は rank-IC で区別できないのに上位10社超過は対比較で有意に違い、1 位の候補は最初の期を
  欠いた 18 期で測られていた（期をそろえると 2 位が上）。上位10社超過そのものを目的関数にしないのは、151 件から最大を
  拾うと偶然当たった候補を選ぶため。保存する `objective_value` は選んだ候補の種平均 rank-IC のままで、champion の
  再測定値を下回ることがある（同点の集合の中なら許す・ADR-0047 の 2026-11-02 の追記）。期別系列が取れなければ種平均の
  rank-IC の最大へ倒す。
- M-5 は M-2 を継承するので同じ探索空間になる（#570 で退役済み）。**M-6 はモメンタム2軸を探索空間に持ったまま**
  （`plugins/macro_enet.py` の `tuning_search_space`）——#604 の窓スキャンで測っておらず外す根拠が無い。実害も無い
  （`TUNE_MATRIX` に入っておらず探索が一度も走っていない）。M-1 の探索の経緯は §9.3。

### 11.5 SHAP による解釈（signed SHAP＋交互作用・#371）

SHAP（SHapley Additive exPlanations）は個々の特徴量がモデルの予測値にどれだけ貢献するかを分解する手法。M-2 は以下 5 系統を返す:

- **グローバル重要度 mean|SHAP|**（`feature_coefs`）: 全銘柄にわたる絶対値平均（非負・後方互換）
- **signed SHAP**（`feature_coefs_signed`・#371）: `mean|SHAP| × 学習方向符号`。棒長で重要度、左右で方向を同時に読める（M-1 の標準化係数バーと同じ見え方に整合）。UI の M-2 グローバルバーはこれを表示
- **学習方向 corr**（`feature_shap_dir`・#371）: 各特徴量の値とその SHAP 寄与の相関 corr∈[-1,1]。木が実際に付けた単調方向の**事後**診断で、`monotone_constraints`（§11.4.1）の事前符号とのクロスチェックに使える（例: `roe` の事前 +1 に対し corr が負なら要調査）
- **SHAP 交互作用**（`feature_interactions`・#371）: TreeSHAP の交互作用値（`pred_interactions`・(n,F,F)）の off-diagonal 断面平均で特徴量ペアの交互作用強度を測り、上位ペアを返す。**M-2 が交差項なしで自動学習する `fin×macro` 非線形構造の中身**を可視化する。計算コスト O(n·F²) のため断面を最大 `_INTERACT_MAX_ROWS`（既定 800 社）へ等間隔サブサンプル。`shap_interactions` パラメータ（既定 ON）で OFF 可
- **per-stock SHAP**: 各銘柄の特徴量寄与内訳。`results[i].shap` に丸め値を添付。UI の行クリックで展開

計算は XGBoost 組み込みの TreeSHAP（`Booster.predict(pred_contribs=True)` / `pred_interactions=True`・木の経路に沿った
tree_path_dependent）で行う（#1372）。shap パッケージは読まない——shap は numba（JIT）を必須依存として読み、Windows の
Smart App Control が numba を止めた日に M-2 の予測そのものが出せなくなった。2026-12-05 に `shap.TreeExplainer`（背景データ
なし）と比べ、寄与・交互作用とも差は 0 だった（shap 0.52.0・xgboost 3.3.0）。

### 11.6 出力契約

M-1（§9）と同一形式で散布図・効用・フロンティアの client 機械を共用できる:

```json
{
  "cv_metrics": {
    "xgb":          {"mean_r2": ..., "mean_rmse": ..., "n_folds": ..., "folds": [...]},
    "ols_baseline": {"mean_r2": ..., "mean_rmse": ..., "n_folds": ..., "folds": [...]}
  },
  "selected_features": ["per", "pbr", ...],
  "feature_coefs":        {"per": 0.042, ...},   // mean|SHAP|（非負・後方互換）
  "feature_coefs_signed": {"per": -0.042, ...},  // 署名付き重要度（#371）
  "feature_shap_dir":     {"per": -0.71, ...},   // 学習方向 corr∈[-1,1]（#371）
  "feature_interactions": [                       // 上位交互作用ペア（#371）
    {"a": "per", "b": "macro_ust10y", "strength": 0.0031}, ...
  ],
  "shap_interactions_available": true,
  "results": [
    {"edinet_code": "...", "mu_raw": ..., "r1": null, "r2": ..., "r3": ..., "r_macro": ...,
     "shap": {"per": 0.012, "pbr": -0.008, ...}, ...}
  ],
  "model_type": "xgboost",
  "best_iteration": 120,
  "oof_backtest": {                       // アウトオブサンプル検証（OOF・ADR-0004）
    "n_quantiles": 5, "n_periods": 24, "n_periods_quantile": 22, "n_oof_samples": 4123,
    "quantile_returns": [...],            // 期内横断分位→期間平均（左=最低μ̂→右=最高μ̂）
    "rank_ic": {"mean": 0.03, "std": 0.11, "n": 24},   // Spearman(μ̂, y) を fold 毎
    "rank_ic_industry_neutral": {"mean": 0.02, "n": 22},  // 業種内順位デミーン後（#368・§9.13）
    "long_short_spread": 0.018, "hit_rate": 0.58,
    "short_side_spread": 0.012, "short_side_hit_rate": 0.73,  // 売り側識別力（#402・§11.7.2）
    "short_side_spread_by_period": {"2024-01": 0.014, ...},   // per-fold 系列（差の有意性検定用）
    "effective_turnover": 0.31, "breakeven_cost_bps": 290.0,  // 実効回転・ブレークイーブン片道bp（#368）
    "long_short_spread_net_turnover": 0.018, "annual_turnover": 1.24   // cost_bps=0 なら net=gross
  }
}
```

### 11.7 アウトオブサンプル検証（OOF）と売り推奨連携（ADR-0004）

M-2 の `execute()` は walk-forward CV の**無リーク OOF 予測**（`{test_ym:[(yhat,y_true),…]}`）から、**再学習・追加価格取得なしで** `oof_backtest` を返す。指標は ① **分位リターン**（各期で μ̂ を横断ランク→分位→分位平均実現リターン→期間平均＝per-period cross-sectional・μ̂ 水準の時系列ドリフトに頑健）、② **rank-IC**（Spearman(μ̂, y) を fold 毎→平均±std）、③ **ロングショート spread**（top−bottom 分位）、④ **hit-rate**（top>bottom だった期の割合）、⑤ **区間被覆率**（`interval_coverage`＝コンフォーマル区間の honest walk-forward 実測被覆率・§11.7.1）、⑥ **売り側 spread**（`short_side_spread`＝期内全体平均−最低 μ̂ 分位平均・§11.7.2）、⑦ **上位K社の参考指標**（`top_k`・`top_decile_rank_ic`＝判定には使わない・§11.7.4）。**既存「バックテスト」（§7・preset/as-of のポートフォリオ模擬）とは別概念**で「予測 μ̂ が将来リターンを順序付けるか」を測る（用語は CONTEXT.md「[[アウトオブサンプル検証]]」）。共有ヘルパ `plugins/macro_snapshots.py::oof_backtest`。

あわせて per-stock μ̂ と `r1_prime` を `macro_gbdt_scores` テーブルへ**全置換で永続化**する（`sector_ols`→`regression_results` と同型・producer.execute 直書き）。かつては**売り候補ランキング（§10）が `mu_source` トグル**で M-2 を選べたが、**2026-09-07 に供給者から降ろした**（#572・ADR-0052）＝トグルの選択肢は M-1／M-3／M-6 のみになった。永続化自体は続く（M-4 が基底として読むため）。M-2 の `read_producer_scores` は M-1 と同一形 `{mu, r_macro, r1_prime}` を返す（`r_macro` は共有 `macro_beta`）。**`r1_prime` は §11.7.1 のコンフォーマル区間半幅**で埋め、**R3 足切りゲートは M-2 選択時も機能する**（#365・ADR-0020。列未 migration / 旧スナップショットの `r1_prime=None` はゲート素通り）。

#### 11.7.1 コンフォーマル予測区間（確実性軸 r1_prime・#365・ADR-0020）

XGBoost は OLS のような閉形式の予測 SE を持たない。代わりに**無リーク OOF 残差 |resid| の τ 分位（既定 τ=0.9）を区間半幅**とする**分割コンフォーマル**（Lei et al. 2018）で確実性軸 `r1_prime` を与える。marginal 版（全銘柄一定半幅）は sell_ranking の R3 足切りゲートを全通過/全遮断の二択に退化させるため、**既存 R3 バケット（業種×サイズ三分位）条件付き**で per-stock 化する（`_compute_r3_buckets`／`_r3_for` と同一の bucket→sector→global フォールバック規約・標本数 <`CONFORMAL_MIN_BUCKET`=20 は下位粒度へ）。R3（=√平均二乗残差＝リスク軸）と同一残差から出るが役割は別（`r1_prime`=|resid| の τ分位＝**確実性軸**）。共有ヘルパ `conformal_bucket_halfwidths` / `conformal_halfwidth_for`（`macro_snapshots.py`・M-1/M-2 family-wide）。

被覆診断は `oof_backtest` に `interval_coverage`（honest walk-forward: 各 test 期をそれより過去の全 |resid| で較正した半幅で被覆判定→標本加重平均）を追加し、`model_comparison`（`/api/backtest/model-comparison`）へ**全モデル横並びで表示**（理想は ≈`interval_tau`）。追加学習・Egress ゼロの純後処理。

#### 11.7.2 売り側（ショート側）識別力（#402・ADR-0022・全モデル横断）

下流の売り候補ランキング（§10）は μ̂ の**下位**を売る。ところが `long_short_spread`（top−bottom）は **top 分位の強さに引っ張られる**ため、「買い候補としては強いが売り候補の見分けは弱い」モデルでも大きく出る。μ 出所（`mu_source`）を売り判定基準で選ぶには売り側専用の指標が必要になる。

$$
\text{売り側 spread} = \frac{1}{T}\sum_{t=1}^{T}\Big(\overline{y}_t - \overline{y}_t^{\,(q_1)}\Big)
$$

$\overline{y}_t$ は期 $t$ の**全サンプル平均**実現リターン（分位サイズが端数で不均一になるため分位平均の単純平均は使わない）、$\overline{y}_t^{(q_1)}$ は最低 μ̂ 分位の平均。ロングオンリーの保有者にとっての売りの価値＝「市場平均を下回る銘柄をどれだけ回避できたか」を測る（**大きいほど有効**）。あわせて `short_side_hit_rate`（成立期の割合）と per-fold 系列 `short_side_spread_by_period`（`model_stats.paired_ic_significance` で候補間の差を検定する入力）を返す。追加学習・Egress ゼロの純後処理で、`oof_backtest` を呼ぶ**全モデルへ自動的に波及**する（モデル比較 UI にも表示）。

実測（2026-10-30・#1058。M-4 の基底を本番の M-2 / M-6 の設定にそろえた版・日中枠 `measure:in-layer-sell`・共通域 51,156 行・19 期）:

| モデル | 売り側 spread | 売り勝率 | 最低分位リターン | rank-IC（参考） |
|---|---|---|---|---|
| **M-6（ElasticNet・既定）** | **+0.1097** | 100% | **−0.0496** | +0.2070 |
| M-4（3基底統合） | +0.1084 | 94.4% | −0.0483 | +0.2049 |
| M-1（OLS） | +0.0968 | 94.7% | −0.0356 | +0.1719 |
| M-2（XGBoost・旧既定） | +0.0841 | 94.7% | −0.0229 | +0.1467 |

M-6−M-2 は +0.0224（95%CI [+0.0091, +0.0368]・p=0.001・有意）、M-6−M-1 は p=0.10、M-4−M-6 は p=0.29 で、ADR-0022 の結論（既定は M-6）は変わらない。切替時（2026-07・43ヶ月パネル・3,979社・9 fold）の表は [ADR-0022](adr/0022-short-side-oof-metric-and-default-mu-source.md) にあり、基底が変わったので今のコードでは再現できない。そのときは **M-2 が rank-IC で M-1 を上回るのに売り側では下回り**（順位が逆転）、売り既定の選定に買い側指標を流用してはいけないことの実証になった（今回の版では逆転していない）。再現は `python -m scripts.sell_mu_source_bakeoff`（ローカル pickle キャッシュ利用・本番 Egress ゼロ）。

**上位層の売り側spread（#1043・ADR-0069 の決定 4・参考）**: 上の売り側 spread の母集団は全社だが、実運用の売りは**保有の中の下位**から選ぶ。保有はもともと買いの並びの上位から買った社なので、全社の最低分位にはほとんど入らない。そこで 1 つ前の期の買いの並びで上位層だった社だけを母集団にした版も測る:

$$
\text{上位層の売り側 spread} = \frac{1}{T}\sum_{t}\Big(\overline{y}_t^{\,(L_t)} - \overline{y}_t^{\,(L_t,\,s_1)}\Big)
$$

$L_t$ は 1 つ前の test 期 $t-1$ に買いの並び（画面の並びの採点と同じ U・λ=0 のモデルは μ̂）で上位 1/5 だった社のうち $t$ にも予測がある社、$\overline{y}_t^{(L_t, s_1)}$ は $L_t$ の中で売りの並び（μ̂ の昇順）の下位 1/5 の平均。**$L_t$ は $t$ の値を見ずに決まる**。比べる売りの条件（μ̂ の出所・−R_macro 込みの版）は全て同じ共通域・同じ層で測る。−R_macro 込みの版は #1073 まで `sell_ranking` の既定だったプリセットの式（μ + 0.5×−R_macro・`sell_score`）で作るが、R_macro は今の推定値しかないので**未来情報込みの上限**。売りに拒否権は置かない（#1040）。この版は全社でも μ̂ だけより有意に悪く、既定から −R_macro を外した（#1073・ADR-0069）。計測は `python -m scripts.sell_mu_source_bakeoff --in-layer`（日中枠 `measure:in-layer-sell`）で、本体は `plugins/macro_snapshots.py::in_layer_short_side`。M-4 の基底は #1058 で本番の M-2 / M-6 の設定（財務の空欄埋め・M-6 の内側の交差検証と規模の中立化）にそろえてあり、上の表と同じ基底を測っている。

平均の差だけでは「売った社のうち何割が当たったか」「外したときにいくら損したか」が見えないので、参考（判定に使わない・#1156）に、売った社（$L_t$ の中の下位 1/5）ごとに数えた 2 つを並べる。**売りの precision**（`precision`）は、売った社のうち $y$ が層の平均 $\overline{y}_t^{(L_t)}$ を下回った割合の期の平均。**誤売りの損**（`mis_sell_loss`）は、売ったのに $y$ が層の平均を上回った社の $y - \overline{y}_t^{(L_t)}$ の平均（外したときの大きさ・正の値）で、外した社がいた期だけで平均する（その期数が `n_mis_sell_periods`）。期別の系列（`precision_by_period`・`mis_sell_loss_by_period`）も同じ `by_condition` に入る。

#### 11.7.3 画面の並び（U = μ − λR）の測定と既定（#814・#816）

`lambda_risk`（既定 **0**・#1112 で 1.0 から変更）と `risk_axis`（既定 **`r2`**・#816 で `r_macro` から変更）は**表示だけの
パラメータ**で、サーバーは受け取って返すだけ（画面が全社を U = μ − λR の順に並べ替えてから上位を切る。
探索空間にも売り推奨にも入らない＝保存済みの調整値に巻き戻されない）。上の OOF の rank-IC は μ̂ だけの
順位なので、**画面が既定で出す並びは測定の外にあった**。2段階で測った（いずれも同一パネル・同一 CV・
画面と同じ生の R に λ を掛ける・ADR-0050 の 2026-10-05・その2 と 2026-10-06 の追記）:

1. **#814**: 旧既定の並び（`r_macro`・λ=1.0）を分母に、μ̂ だけの並びと λ=0.1/0.3/1.0 × R2/R_macro を比べた
   （12検定）。**旧既定は7つの並びで rank-IC が最も低く**（−0.048・μ̂ だけは +0.104）、**R2 の λ=0.3 / 1.0
   は旧既定より rank-IC・売り側スプレッドとも有意に良い**。μ̂ だけの並びとの差は補正後の水準に届かなかった
2. **#816**: 候補 R2@1.0 を、μ̂ だけの並びを分母にして比べた（4検定）。**両指標とも有意差なし**
   （rank-IC 差 −0.010・p=0.83）。旧既定に有意に勝った候補が μ̂ だけの並びにも有意に負けなかったので、
   **横軸の既定を R2 へ変えた**（λ=1.0 は据え置き）。参考の旧既定 R_macro@1.0 は μ̂ だけの並びに売り側で
   有意に劣後した（p=0.011）

R2 は月末までの52週だけで計算する＝時点再現できている。R_macro は λ を上げるほど悪化し、λ=1.0 では分位の
並びが逆転した（M-6 と同じ現象・§16.3）。R_macro の β は 2026年の単一スナップショットを過去の全ての月に
当てている＝未来情報を含む上限での負け。λ>1.0 は測っていない。画面は `analysis.js` の
`_mgLambdaNoteHTML` が軸と λ ごとに測った結果を出す。

**2026-11-06（#1112・ADR-0069）: 既定を λ=0（μ̂ の順）に変えた。** 上の 2 段階は並び全体の rank-IC で測っていた。上位K社の指標で、本番の設定（探索の 1 位）の M-2 の画面の並び U（λ=1.0・R2）と μ̂ の順の上位10社超過リターンを比べると、U が −20.9%（95%CI [−32.5%, −9.6%]・p=0.001・18 期・K=5 / 30 も同じ向きで有意）で、M-1 と同じ事前の規則（#1040）に当たった。既定の設定の M-2 では −7.0%（p=0.28）で、10/29 はこちらを見て据え置いていた。本番の設定は採点と同じ期間で選んでいる＝選択の楽観を含む。

入口は `python -m scripts.momentum_gate --risk-axis --models xgb_m2 --lambdas 0.1,0.3,1.0 --risk-scale raw`
（日中枠 `gate:risk-axis-m2`・分母は画面の既定に追随する）と、分母を上書きする
`--lambdas 1.0 --risk-base mu_only`（日中枠 `gate:risk-axis-m2-mu`）。

**画面の並びの採点（#1042・ADR-0069）**: 上の2段階はゲート専用の手続きで、毎回の OOF には出なかった。
いまは M-1 / M-2 / M-3 の `execute()` が、`oof_backtest`（**予想の採点**＝μ̂ の順・値も判定も不変）に加えて
`oof_backtest_display`（**画面の並びの採点**＝同じ OOF 予測を U の順で採点し直したもの）を返す。中身は
`oof_backtest` と同じ形（#1041 の上位K社の参考指標も U の順で入る）に `ordering`
（`lambda`・`risk_axis`・`time_reproducible`・`n_dropped_rows`）を足したもの。**参考で、昇格・退役・探索・
モデル比較の ▲▼ には使わない**。

- λ と横軸は各プラグインの `params_schema` の既定（`plugins/macro_snapshots.py::display_ordering_defaults`。
  `momentum_gate.production_risk` も同じ関数を通る）。利用者が画面で動かした λ ではない
- R は画面と同じ生の値（`standardize=False`・#815）。R が取れない行は落とし、その数を `n_dropped_rows` に返す
- λ=0 のモデル（M-6）は出さない（予想の採点と同じになる）。予測がリターンの単位を持たない M-5（順位スコア・
  ADR-0017）も出さない。M-4 は λ を持たない
- **M-3 の R_macro は時点再現できない**（最終週の β を全期間に当てた社ごとの定数）ので、
  `time_reproducible=false`＝未来情報込みの上限として扱う（#709 と同じ）。M-1 / M-2 の R2 は月末までの
  52週だけで計算する＝時点再現できる
- 探索（`tuning_objective_only()`）の中では計算しない。モデル比較だけが `database.display_scoring()` で
  出させ、比較のカードに参考の欄として並べる。R2 は社ごとに一度だけ下ごしらえして月末ごとに直近の行だけを
  `_realized_vol` へ渡す（値は同じ。全期間を毎回走査するより約2倍速いが、`statistics.stdev` の分は残るので
  M-1 / M-2 の実行は OOF の社×月の数に比例して重くなる）
- 部品（`risk_by_ym`・`apply_risk_axis`）の正本は `plugins/macro_snapshots.py`。`momentum_gate` はそこから
  import する（本番コードから `scripts/` を import しない）

#### 11.7.4 上位K社の参考指標（#1041・ADR-0069）

上の指標はどれも全断面（1 か月約 1,350 社・5 分位なら 1 分位約 270 社）が単位で、**上位数社の成績を測る指標が
無かった**。実運用は画面の上位数社を買うので、端だけが壊れても rank-IC は全体の平均に薄める（#806 では M-6 の
画面の上位 30 社中 23 社が廃止・価格停止の社だった）。そこで `oof_backtest` に**参考**の指標を足した
（[ADR-0069](adr/0069-evaluation-metrics-have-roles.md) の「指標の役割」・**判定には使わない**）。昇格・退役・探索・
モデル比較の ▲▼ は rank-IC のまま。K の値の正本はコード（`plugins/macro_snapshots.py` の `TOP_K_REFERENCE`）で、
各期で μ̂ の上位 K 社を取り、期ごとに計算して期間平均する。

| キー | 定義 |
|---|---|
| `top_k[K].excess_return` | 上位 K 社の実現リターンの平均 − 期内全体平均（CONTEXT.md「[[上位K社超過リターン]]」）。期別系列は `top_k_excess_return_by_period[K]`（拒否権の対比較・#1044 が読む） |
| `top_k[K].precision` | 上位 K 社のうち、実現リターンが期内平均を上回った社の割合（外れ値に強い） |
| `top_k[K].mean_pct_rank` | 上位 K 社の実現リターンの期内順位（gain・0〜1）の平均（#1156）。でたらめな並びで約 0.5、完全に当てて $1-\frac{K-1}{2(m-1)}$。1 社の大勝ちに引っ張られないので、超過リターンよりぶれが小さい。期別系列は `top_k_pct_rank_by_period[K]`（#1044 の K の規則をこの系列でやり直す計測の入力） |
| `top_k[K].lift` | precision ÷ 期内の基準率（実現リターンが期内平均を上回った社の割合）を期ごとに出した平均（#1156）。値動きは右に裾が長く、基準率は 0.5 より小さく期ごとに違うので、その違いをならす。でたらめな並びで約 1。基準率が 0 の期（全社同じ値）は lift だけから外す |
| `top_k[K].ndcg` | NDCG@K（下の式）。上位ほど重く採点する |
| `top_decile_rank_ic` | μ̂ の上位 1/`TOP_DECILE_DIVISOR` の社だけで取った Spearman（端の中での並びの質） |

$$
\mathrm{NDCG@K}_t = \frac{\sum_{p=1}^{K} g_{t,(p)} \,/\, \log_2(p+1)}{\sum_{p=1}^{K} g^{*}_{t,(p)} \,/\, \log_2(p+1)}
$$

$g_{t,(p)}$ は μ̂ の順で $p$ 位の社の gain＝実現リターンの期内順位を 0〜1 に正規化した値（最下位 0・最上位 1）、
$g^{*}_{t,(p)}$ は gain を降順に並べた理想の並びの $p$ 位（Järvelin & Kekäläinen 2002）。

- **同順位**: μ̂ が同じ社のかたまりが K 位の境目をまたぐときは、そのかたまりが占める順位の枠を均等に分ける
  （同点を無作為に並べたときの期待値と一致する・McSherry & Najork 2008）。そうしないと境目の社が入力の順＝社の順で
  決まる（#977 と同じ理由）。上位 1/10 は切り上げた社数（整数で割る）で、境目の同点は全部入れる
- **期の選別**: 期内サンプルが 2K 未満の期と μ̂ が全社同じ期はその K から外す（`quantile_period_ok(pairs, K)`＝
  分位系と同じ判定）。上位 1/10 が 3 社未満の期は上位10%内 rank-IC から外す
- **夜間の診断値**（ADR-0061）には K ごとの期間平均と `top_decile_rank_ic` だけを残し、期別系列は残さない
- 追加学習・Egress ゼロの純後処理で、`oof_backtest` を呼ぶ全モデルへ自動的に波及する。画面への表示は #1049。
  画面の並び（U = μ̂ − λR）での採点は #1042、拒否権に使う K は #1044 の事前登録した規則で決める
  （[`prereg/top-k-veto.md`](prereg/top-k-veto.md)・各モデル自身の系列のぶれだけから MDE を出し、全モデルで
  MDE ≤ 0.5×|平均| を満たす最小の K。計測は `scripts/measure_top_k_veto.py`・日中枠 `measure:top-k-veto`）。
  2026-10-28 の実走は「該当なし」で、超過リターンのぶれが大きすぎた。外れ値に引っ張られない実現順位の平均で同じ規則を
  測り直す事前登録が [`prereg/top-k-veto-pct-rank.md`](prereg/top-k-veto-pct-rank.md)（#1156・合否は
  MDE ≤ 0.5×|平均 − 0.5|・`--series pct_rank`・日中枠 `measure:top-k-veto-pct-rank`）。K が決まっても、拒否権・同点決めへ
  使うかは ADR-0069 への追記で別に決める

参考文献:

- **Järvelin, K. & Kekäläinen, J. (2002)**. "Cumulated gain-based evaluation of IR techniques." *ACM Transactions on Information Systems*, 20(4), 422–446.
  → https://doi.org/10.1145/582415.582418
- **McSherry, F. & Najork, M. (2008)**. "Computing Information Retrieval Performance Measures Efficiently in the Presence of Tied Scores." *ECIR 2008*, LNCS 4956, 414–421.
  → https://doi.org/10.1007/978-3-540-78646-7_38

#### 11.7.5 OOF 運用再現（#1045・ADR-0069・参考）

実運用（画面の上位 K 社を買い、保有の中の下位 k 社を売って入れ替える）を、無リークの OOF 予測だけで時系列に
繰り返したことにした成績（年率・最大下落・入替率・コスト控除後・全社平均と TOPIX に対する超過）。**過去の経路は 1 本しか
なく、運とモデルの良さを区別できないので、判定・ゲートには使わない**。`/api/backtest`（as-of の模擬売買）とは別物。

- 買いの並びは各モデルの画面の既定（U = μ̂ − λR・λ=0 のモデルは μ̂）、売りの並びは既定で M-6 の μ̂ の低い順
  （`sell_ranking.MU_SOURCE`）。本番の売りの並びのキー S2（ADR-0076）で並べるときは `--sell-source s2_quantile_low`
  （#1238）＝M-4 の M-6 のレグと同じパネル・fold で S2 の OOF を作り（計測 #1158 と同じ学習関数）、予測が全社同じ値の
  期はその期だけ M-6 の μ̂ で並べる（倒した期は JSON の `sell`）。−R_macro は過去の時点で作り直せないので使わない。
  予測は §11.7.2 の上位層の売り側spread と同じく M-4 の共通域から取る
- test 期（3 か月おき）ごとに、予測が無くなった保有を外し、残りの中で売りの並びの下位 k 社を売り、買いの並びの
  上位から K 社まで補充する（その期に売った社は買い戻さない）。保有は毎期等金額にそろえる前提
- 期間のリターンは **52 週先のラベル y を繋げず**（四半期で繋ぐと重複する）、各社の月末の週の終値（学習ラベルの
  基準週と同じ `month_end_indices`）の比を test 期の間で取る。株価が途切れた社はその月末以前の最後の終値で
  手仕舞ったとみなす（最後の取引より後の損失は捉えない＝楽観側）
- コストは片道 `cost_bps` ×（売った社数 ＋ 買った社数）÷ K を入れ替えのたびに引く。年率は実際の経過月数で割る
  幾何平均、超過は年率（コスト後）− 全社平均（各区間の始めに予測がある全社の等金額）の年率
- M-2 の行の直後に **M-2\*（本番の設定）** を並べる（#1123・ADR-0070 決定 6）。上の M-2 は M-4 の基底（既定の設定）
  なので、実際に買っている探索の 1 位の設定の M-2 を単体の手続きのまま回して足す。単体の M-2 は M-1 より早く
  始まり 3 か月おきの test 月の位置が共通域とずれるので、最初の学習期間だけを延ばして test 月を共通域にそろえる。
  設定は採点と同じ期間のデータで選んでいる＝**選択の楽観を含む**
- 計測は `python -m scripts.oof_portfolio_replay`（既定 K=10・k=2・片道 10bp、日中枠 `measure:oof-replay`）
- 参考の追加（#1167）: 経路が 1 本では開始月の運と予測の良さを区別できないので、M-4 の基底の最初の学習期間だけを
  1・2 か月延ばして 3 か月おきの test 月の格子をずらした経路を並べる（`--start-shifts 0,1,2`・日中枠
  `measure:oof-replay-paths`）。同じ歴史の別の切り方で独立な標本ではなく、経路の間のばらつきは開始月の運の目安。
  あわせて区間の「純リターン − 全社平均」の平均と年率の超過の 95%CI（定常ブートストラップ）、入替の利得（2 回目以降の
  「買った社 − 売った社」のその区間のリターンの差）、売買代金の三分位ごとの片道コストで引いた年率（`--cost-bands-bps`・
  想定であって実測ではない）を出す。どれも判定には使わない（ADR-0069 の決定 5）
- 参考の追加（#1224）: 全社平均（等金額）は小型株の比重が大きく、実際には買えない基準なので、**TOPIX に対する超過**
  （年率（コスト後）− TOPIX の年率）を並べる。TOPIX は `macro_data` の系列（連動 ETF の終値・配当なし。保有側の株価も
  配当を含まない）で、保有側と同じ月末の週の終値の比を取る。運用の成否を比べる相手を TOPIX と決めたこと
  （[VISION.md](VISION.md)「運用の成功指標」）に合わせたもので、この値も参考のまま（成功指標の判定は、
  写した後の株価だけで測る仮想運用で行う・[ADR-0085](adr/0085-success-is-measured-by-a-virtual-portfolio-not-actual-trades.md)）。`--cost-bands-bps` を付けた回は、保有の延べ数（区間 × 保有の社）が売買代金の三分位のどの帯に
  何割入っていたかと、帯ごとの「区間リターン − 全社平均」の平均も出す（日中枠 `measure:oof-replay-bands`）。超過が
  売買の薄い社に寄っているかを見る記述で、検定しない
- 買い方の規則（#1227・これから測る）: 今の運用（M-6 と本番の設定の M-2 の上位 10 社ずつの合算）に業種の上限を
  入れるか、M-6 単独へ寄せるかは、比べる構成と規則を変える条件を測る前に固定してから測る（事前登録
  [`prereg/portfolio-construction.md`](prereg/portfolio-construction.md)。合算と業種の上限は `--portfolio`（#1223）、売りの
  並びは本番と同じ S2 に固定（#1238）。日中枠 `measure:oof-replay-portfolio`）。合算は各モデルの運用を別々に進めた保有の和集合で、業種の上限は買うときだけ当てる。判定は道具が
  事前登録の規則で機械的に出す。運用再現は参考のままで、この計測が決めるのは保有の組み方だけ

### 11.8 将来エンハンス

いま残っている項目は無い。初心者向けの副読本は [`M2_MACRO_GBDT_GUIDE.md`](M2_MACRO_GBDT_GUIDE.md) に書いた（#1129）。

対応済みの項目（M-1 への OOF 結線 #272・分割コンフォーマル区間 #365・SHAP 交互作用 #371・共有の探索基盤 #264〜#267）は
[archive/MODELS_HISTORY.md](archive/MODELS_HISTORY.md) へ、現行のハイパーパラメータ探索の仕様は §11.4.3（M-1 の経緯は §9.3）へ
移した（#1020）。

### 11.9 参考文献

- **Chen, T. & Guestrin, C. (2016)**. "XGBoost: A Scalable Tree Boosting System." *Proceedings of the 22nd ACM SIGKDD*, pp. 785–794. → https://doi.org/10.1145/2939672.2939785
- **Lundberg, S.M. & Lee, S.-I. (2017)**. "A Unified Approach to Interpreting Model Predictions." *Advances in Neural Information Processing Systems*, 30. → https://arxiv.org/abs/1705.07874
- **Lei, J., G'Sell, M., Rinaldo, A., Tibshirani, R.J. & Wasserman, L. (2018)**. "Distribution-Free Predictive Inference for Regression." *Journal of the American Statistical Association*, 113(523), 1094–1111. → https://doi.org/10.1080/01621459.2017.1307116（§11.7.1 分割コンフォーマル区間）
- **Koenker, R. & Bassett, G. (1978)**. "Regression Quantiles." *Econometrica*, 46(1), 33–50. → https://doi.org/10.2307/1913643（§11.7.1 分位のノンパラ近似）

---

## 12. M-3 ベイズ状態空間モデル（時変マクロβ DLM・macro_dlm）

`plugins/macro_dlm.py` / `MacroDlmPlugin`  
**カテゴリ**: 比較用のモデル（`heavy=True`）  
**副読本**: 統計・機械学習が初めての人向けの噛み砕いた解説は [`M3_STATE_SPACE_GUIDE.md`](M3_STATE_SPACE_GUIDE.md)（本節はその正式・技術版）

### 12.1 概要

M-1（§9・OLS 線形）・M-2（§11・XGBoost 非線形）の**第3の兄弟**。両者が「ある時点でクロスセクションに係数を1つ推定する（**静的係数**）」のに対し、M-3 は**係数そのものが時間とともに変動する**ベイズ動的線形モデル（DLM）を、**銘柄ごとに独立**なカルマン型逐次ベイズ更新で推定する。係数の時間変化そのものを捉え、マクロ感応度 β の推移と期待リターン α の現在水準を、**信用区間つき**で提示する。

M-1/M-2 と同じ「リターン予測ファミリ」に属し、最新の潜在アルファ α_T を年率化したものを期待リターン µ̂ としてランキングに用いる。

### 12.2 設計決定

| 決定 | 内容 |
|---|---|
| 構造 | **銘柄別 TVP 時系列**（per-stock）。各銘柄を独立に推定し、銘柄固有の時変マクロ感応度を得る |
| 観測 | **週次リターン × マクロ週次変化**（同時点ファクタ応答 / APT 型）。指数/FX/商品/閲覧数は対数リターン、金利・ニューストーンは週次差分（正負を跨ぐ系列は対数比が定義できないため） |
| ファクター | **マクロ + 市場ファクター**（既定は全選択肢）。市場（日経225）を含めると α は市場・マクロ調整後の**固有アルファ**。#250 で **TOPIX（広範市場・1306.T 連動・`dlm_topix`）を選択肢に追加**。**#358（ADR-0013）でコモディティ8系列（`dlm_bcom`/`dlm_copper`/`dlm_natgas`/`dlm_silver`/`dlm_wheat`/`dlm_corn`/`dlm_soybean`/`dlm_platinum`・全て週次対数リターン）を追加**し、銘柄別の時変βで「銘柄×特定コモディティ」の感応度を直接推定する（状態次元 +8）。日次先物のため ADR-0012 の週次高頻度要件に適合。日次の日本10年金利は **財務省「国債金利情報」CSV（`JP10Y_MOF`・日次・1986年〜・PDL1.0）へ差し替え済み**（#458・ADR-0029）。長らく Yahoo `^JGB` 廃止を理由に月次 FRED を据え置いており、**週次差分の 76.89% がゼロ**だった（#456 実測・日次の `dlm_us10y` は 0.40%）が、日次化でゼロ率は **0.91%** になり ADR-0012 の唯一の例外が消えた。**ただし `dlm_jp10y` は既定から外した**——日次化した状態の leave-out で 2 検定とも負方向、売り側 spread が補正後 α を通ったため（rank-IC −0.0005・p=0.076 ns ／売り側 −0.0001・**p=0.023 < α=0.025**・3,982社67期964,466 OOF）。月次版のとき（#456）は 2 検定とも完全に非有意（p=0.695 / 0.206）だったのは、ほぼ何もしない列だったからで、**日次化して初めて実質的に効くようになった結果その効きが負だった**。選択肢としては残る。**#409 でニューストーン／関心度5系列（`dlm_news_tone`/`dlm_news_econ_tone`＝週次差分、`dlm_news_econ_vol`/`dlm_wiki_market_attn`/`dlm_wiki_macro_attn`＝週次対数リターン）を選択肢に追加したが、昇格ゲート実測が2検定とも非有意のため既定には入れない**（`_GATE_REJECTED_FEATURES`・ADR-0024 の追記節。**#456 の 67 期パネルでも棄却維持**＝rank-IC diff +0.0004・p=0.165／売り側 −0.0000・p=0.599） |
| 推定エンジン | **自前 割引係数 DLM（West & Harrison 型・numpy）**。割引 δ で状態ノイズを与え銘柄ごとの数値最適化が不要（1パス高速）。観測分散は Normal-Gamma 共役で学習し予測分布は Student-t |
| α のダイナミクス | **ランダムウォーク（ローカルレベル）** α_t = α_{t-1} + ω |
| ユニバース | 全適格銘柄（最低週数を満たすもの）・`heavy=True`（Render では 403・ローカル限定）。モデル非永続・毎回学習 |
| 出力統合 | 初版は API/UI のみ（µ̂ ランキング・β 経路・診断）。producer 化（`macro_dlm_scores`）と売り推奨連携（§10）は将来 Issue |
| 価格行動系特徴量（既定全選択・Issue #317） | `price_features` で選択する銘柄固有の**遅行特徴量**（週次実現ボラ `px_rvol`・出来高z-score `px_volz`・52週高値乖離 `px_high52dev`・4週リバーサル `px_rev4w`）。マクロ列（同時点変化＝ファクター・エクスポージャー）とは意味が異なり、week (t-1) までの情報のみで計算した既知値を y_t の説明変数に追加する。本番データのOOF比較（rank_ic mean +35%・std半減・long_short_spread負→正・hit_rate 0.45→0.59）で一貫した改善を確認しユーザー承認の上で既定全選択化。r_macro（マクロリスク）の共分散計算からはこの列を除外する。**定義は #364 で `macro_snapshots.build_price_features` へ抽出し M-2（§11.3）と共有化**（M-3 は `PRICE_FEATURE_OPTIONS`/`build_price_features` を re-export・従来シンボル互換維持） |

### 12.3 モデル定式化

各銘柄 i を独立に、週 t で（添字 i 省略）:

**観測方程式**: y_t = F_t' θ_t + ν_t,　ν_t ～ N(0, V_t)  
　F_t = [1, Δm_{1,t}, …, Δm_{k,t}]'　（定数項=α 用の 1 ＋ マクロ週次変化）  
　θ_t = [α_t, β_{1,t}, …, β_{k,t}]'　（状態 = 時変アルファ + 時変マクロβ）

**システム方程式**（ローカルレベル＝ランダムウォーク）: θ_t = θ_{t-1} + ω_t,　ω_t ～ N(0, W_t)

- y_t = 週次対数リターン `log(close_last_t / close_last_{t-1})`
- Δm_{j,t} = マクロ因子 j の週次変化（指数/FX/商品＝対数リターン、金利＝差分）
- 価格行動系特徴量を選択した場合、F_t = [1, Δm_{1,t}, …, Δm_{k,t}, p_{1,t-1}, …, p_{m,t-1}]' へ拡張される
  （p_{l,t-1} = 特徴量 l の week (t-1) 時点の値。マクロ列と異なり同時点でなく1期ラグの既知値）。
  θ の対応成分も同様に増える。r_macro は macro 部分（先頭 k 列）のみで計算し、価格行動系の
  係数は `beta_latest` とは別枠の `price_beta_latest`/`path.price_beta` に報告する。

### 12.4 推定（割引フィルタ＋分散学習）

割引係数 δ により W_t を陽に与えず **R_t = C_{t-1}/δ**（事前共分散の割引膨張）として状態ノイズを表現する（West & Harrison）。観測分散 V_t は分散割引 β_v による Normal-Gamma 共役更新でオンライン学習する。1銘柄1フォワードパス:

```
事前:   a_t = m_{t-1},            R_t = C_{t-1}/δ
予測:   f_t = F_t' a_t,           Q_t = F_t' R_t F_t + S_{t-1}   ← 1期先予測（観測前）
更新:   e_t = y_t − f_t,          A_t = R_t F_t / Q_t
        n_t = β_v n_{t-1} + 1,    S_t = S_{t-1}(β_v n_{t-1} + e_t²/Q_t)/n_t
        m_t = a_t + A_t e_t,       C_t = (S_t/S_{t-1})(R_t − A_t A_t' Q_t)
```

予測分布は自由度 n_{t-1} の Student-t（位置 f_t・尺度 Q_t）。状態 θ_t の事後 (m_t, C_t) から α・β の信用区間が解析的に得られる。

### 12.5 出力契約

```json
{
  "model_type": "bayesian_dlm",
  "macro_features": ["dlm_usdjpy", "dlm_us10y", "dlm_nikkei225", "dlm_wti"],
  "factor_labels": {"dlm_usdjpy": "USD/JPY 週次変化", ...},
  "price_features": ["px_rev4w"],
  "price_feature_labels": {"px_rev4w": "4週リバーサル（過去4週リターン）"},
  "params": {"state_discount": 0.98, "var_discount": 0.98, "min_weeks": 104, "burn_in_weeks": 26, "top_n": 50},
  "n_companies": 1234,
  "diagnostics": {"calibration": 1.05, "pred_rmse": 0.021, "coverage95": 0.94, "n_companies_scored": 1234,
                  "dropped_factors": [{"feature": "dlm_jp10y", "label": "日10年金利（財務省・日次）週次差分", "coverage": 0.31}],
                  "factor_coverage": {"dlm_usdjpy": 1.0, "dlm_us10y": 1.0, ...}},
  "results": [
    {"edinet_code": "...", "sec_code": "...", "company_name": "...", "industry": "...",
     "mu": 0.18, "mu_ci": [0.02, 0.34], "alpha_weekly": 0.0035, "n_weeks": 210,
     "pred_rmse": 0.020, "coverage95": 0.95, "r_macro": 0.11,
     "beta_latest": {"dlm_usdjpy": {"mean": 0.42, "lo": 0.10, "hi": 0.74}, ...},
     "price_beta_latest": {"px_rev4w": {"mean": 0.05, "lo": -0.02, "hi": 0.12}},
     "path": {"dates": [...], "alpha": {"mean": [...], "lo": [...], "hi": [...]},
              "beta": {"dlm_usdjpy": {"mean": [...], "lo": [...], "hi": [...]}, ...},
              "price_beta": {"px_rev4w": {"mean": [...], "lo": [...], "hi": [...]}}}}
  ]
}
```

µ̂ = 年率化した最新フィルタ α_T（= α_T × 52）。経路（`path`）は payload 抑制のため µ̂ 上位 `top_n` 銘柄のみ・最大 120 点に間引いて添付する。

### 12.6 検証（1期先予測診断）

DLM のフォワードパスは各週 y_t を**観測前**に予測する。標準化予測誤差 e_t/√Q_t（バーンイン除外）から、① **校正**（標準化誤差²の平均・1 が理想＝予測分散が妥当）、② **予測 RMSE**（週次リターン単位）、③ **95% 信用区間カバレッジ**を全銘柄平均で集計する。M-1/M-2 の walk-forward CV とは別枠の、状態空間モデルに固有の自己診断。

### 12.7 制約・限界

- **同時点回帰**: β はマクロ「ショックへの感応度」であり予測子ではない。µ̂ は潜在 α（マクロで説明されない持続的ドリフト）に由来する。将来のマクロ変化は未知のため µ̂ ≈ α_T として扱う。
- **週次・最低履歴**: 既定 104 週（約2年）未満の銘柄は対象外。状態次元 = 1+k に対し週次データ点数が要る。
- **重なりなしの逐次観測**: 欠損週（マクロ整列不能・株価 0）はスキップし、残りを連続観測として扱う（暦上の小さなギャップは無視）。
- **薄い factor の自動除外**: factor を増やすと「全 factor が揃う週」の積集合が狭まり、歴史の浅い／未収集系列を選ぶと多くの週が欠損→企業が一斉脱落する。DLM は観測ベクトルが完全である必要があり M-2 のような NaN 許容は使えないため、**週次日付グリッドでのカバレッジが `_MIN_FACTOR_COVERAGE`（既定 0.5）未満の factor をモデルから自動除外**し企業母集団を factor 選択から切り離す。除外内容は `diagnostics.dropped_factors`、全選択 factor のカバレッジは `diagnostics.factor_coverage` に出力（UI の診断ボックスに警告表示）。全 factor が閾値未満なら factor 名入りの明確なエラー。
- **割引係数は実行内で固定**: δ・β_v はスライダー指定（既定値は OOF rank-IC チューニングの適用値。`hyperparameter_search.py --persist` → `/api/plugins/macro_dlm/tuned` で UI へ注入）。周辺尤度最大化による in-UI 自動選択（旧 `auto_hyperparams`）は実装後、①既定値が既に OOF 最適で上書きが劣化リスク ②目的関数不一致（in-sample 周辺尤度 ≠ OOF rank-IC）を理由に撤去（ADR-0007 改訂）。
- 既存マクロ特徴量（M-1/M-2 の水準 YoY/Zスコア）とは別物の**週次変化**を使う（`_DLM_MACRO_MAP`）。
- **週次高頻度ファクター専用（by-design・ADR-0012・Issue #310）**: M-1/M-2 が持つ月次以下のマクロ系列（JP 実体経済・物価・マネー・サーベイ・OECD CLI・IMF WEO 等）は M-3 に組み込まない。観測が「週次変化」のため、forward-fill で月内定数になる低頻度系列は週次変化が大半ゼロ＝情報量が乏しく、`_MIN_FACTOR_COVERAGE` の自動除外も効かない（ffill 後カバレッジ ≈ 1.0）。月次以下のマクロは M-1/M-2 のスナップショット方式が担当する。**例外はもう無い**——唯一の例外だった `dlm_jp10y`（月次 FRED）は財務省の日次 CSV へ差し替え、既定 21 ファクターは全て日次ソースになった（#458・ADR-0029 が ADR-0012 Decision 2 を supersede）。
- **価格行動系特徴量は既定全選択（Issue #317・2026-07-12 本番データで検証済み）**: `px_high52dev`（52週窓）等は窓の立ち上がり分だけ銘柄あたりの使用可能週数が減る（対象企業数は実測 3,641→3,546社・約2.6%減）というコストと引き換えに、OOF全指標（rank_ic mean/std・long_short_spread・hit_rate）が一貫して改善することを確認した上での採用。今後 individual ablation（4特徴量のどれが寄与しているか）は未検証で、悪化が疑われる場合は `price_features` を個別に絞って再検証すること。

### 12.8 将来エンハンス

- walk-forward CV による M-1/M-2 との µ̂ ランキング横並び比較（OOF・§11.7 と同枠）
- 系統的マクロリスク R_macro,i(t) を効用 U = µ − λR の軸へ正式組込み（現状は表示のみ）

### 12.9 参考文献

- **West, M. & Harrison, J. (1997)**. *Bayesian Forecasting and Dynamic Models*, 2nd ed. Springer. → https://doi.org/10.1007/b98971
- **Kalman, R. E. (1960)**. "A New Approach to Linear Filtering and Prediction Problems." *Journal of Basic Engineering*, 82(1), 35–45. → https://doi.org/10.1115/1.3662552
- **Ross, S. A. (1976)**. "The Arbitrage Theory of Capital Asset Pricing." *Journal of Economic Theory*, 13(3), 341–360. → https://doi.org/10.1016/0022-0531(76)90046-6

---

## 13. M-4 兄弟μ̂スタッキング・アンサンブル（macro_ensemble）

カテゴリ: 比較用のモデル（`heavy=True`・ローカル実行専用）。Issue #367・ADR-0015。

> **退役（2026-08-30・#570・[ADR-0044](adr/0044-retire-underperforming-models-by-hiding.md)）**:
> `hidden=True` によりサイドバーと `mu_source` の選択肢から外した。統合が **M-6 単体を
> 上回らない**（rank-IC +0.0006・p=0.810／売り側 spread p=0.655）ことが本節 §13.4 の
> 「上回らなければ単体で十分」判定にそのまま該当する一方、実行コストは基底
> M-1+M-2+M-6 の合算のままだったため。**プラグイン本体・テスト・`model_comparison` の
> 比較行（M-4）は残してある**ので、`POST /api/plugins/macro_ensemble/run` と
> `python -m scripts.model_comparison_run --models macro_ensemble,macro_enet` で
> いつでも測り直せる。基底構成を変えたら再評価すること（ADR-0015 追記）。

### 13.1 概要

M-1（線形 OLS+BIC）・M-2（非線形 XGBoost）・M-6（正則化線形 ElasticNet・#397 で追加）の **OOF 予測 μ̂ を統合するメタモデル**（Wolpert 1992 / Breiman 1996 のスタッキング）。予測誤差が低相関な基底を、制約付き（非負・和1）の加重で相殺でき単体を超えうる。重みは NNLS で学習するため**効かない基底は自動的に重み ~0 へ落ちる**＝基底追加の下振れリスクが構造的に小さい。**M-3 は除外**（週次専用・ADR-0012 で目的頻度と母集団が異なる＝論証された非適用）、**M-5 も除外**（順位スコアで水準を持たない・ADR-0017）。

前提（#375・ADR-0014）: purge/embargo 後の honest 評価で M-2 rank-IC は 0.33→0.14 となり M-1 と拮抗。統合判定の基準も **honest 値で max(M-1, M-2) を上回るか**。

### 13.2 アルゴリズム（二段ウォークフォワード）

1. **基底 OOF の自前再現**: 各基底の `execute()` は per-(ym,銘柄) OOF を露出しないため、M-4 が各モデルの既定 config で `build_snapshots(return_stock_ids=True)` → M-1 は BIC+OLS・M-2 は `_make_xgb_fit_predict`・M-6 は `make_elasticnet_fit_predict` を注入して `walk_forward_cv_monthly(return_residuals=True, embargo_months=12)` を回す。`stock_ids_by_ym[ym][k] ↔ residuals_by_ym[ym][k]` の順序保証で (ym, edinet_code, yhat, y) を突合。レグの組み立ては `BASE_MODELS` 駆動で、**M-2/M-6 は build 契約が同じ**（交差項なし・macro_nan_ok）ため config 同値ならスナップショットを共有する（`_same_build_config`・既定では常に同値＝二重構築なし）。
2. **母集団**: M-1（strict）∩ M-2（nan_ok）∩ M-6 の **(ym, edinet_code) intersection**（全基底が予測できる銘柄）。
3. **二段目（無リーク）**: 月 t の統合重みは t より前の月の共通 OOF ペアだけで学習（expanding・`_stack_walk_forward`）。学習前は等重み。基底 μ̂ が embargo=12 済み OOF のため二段目もリークしない。
4. **重み**: 既定 `rank_ic_grid`（期内平均 Spearman 最大化・**n 次元シンプレックス格子** `_simplex_grid` を走査。格子点数 C(steps+n−1, n−1) が上限を超えると刻みを自動で粗くする）。代替 `nnls`（`scipy.optimize.nnls`→和1正規化・和0は等重み）/ `equal`。**既定が rank-IC 最大化なのは二段目の学習目的を評価指標へ揃えるため**——#397 の本番実測で、MSE 最小化の NNLS は縮小推定で予測分散の小さい M-6 を重み 0 で捨て、OOF の改善が現在μ̂（producer）へ反映されない非整合が出た（ADR-0007「周辺尤度 ≠ OOF rank-IC」と同型。OOF 性能自体は両者誤差レベル・p=0.326）。
5. **評価**: 統合残差 `{t:[(ŷ_stack, y)]}` → 共有 `oof_backtest`（§9.11/§11.7 と同一指標・同一 honest 前提）→ `model_comparison` に M-4 として並ぶ。
6. **現在μ̂（producer）**: M-1 `_fit_final`+`_score_companies`・M-2 全データ最終 XGB・M-6 `_fit_final_and_score` の現在μ̂を intersection し、全共通 OOF で学習した最終重み `w_final` を適用（`w_final` は現在μ̂専用・OOF に使い回さない）。結果行には基底ごとの内訳 `mu_m1`/`mu_m2`/`mu_m6` を併記する。`macro_ensemble_scores` へ全置換永続化し、売り候補ランキング（§10）の `mu_source="macro_ensemble"` で利用可能。

### 13.3 パラメータ

`weight_method`（rank_ic_grid/nnls/equal・**既定 rank_ic_grid**・#397）・`min_meta_months`（重み学習開始の最小過去OOF月数・既定2）・`grid_step`（rank_ic_grid の刻み・既定0.05）・`n_quantiles`（既定5）・`top_n`。統合対象 `BASE_MODELS` は定数（UI 非露出）。`tuning_search_space` は持たない（サブモデルは既定固定）。

### 13.4 仮定・限界

- 実行コスト ≈ M-1+M-2+M-6 の合算（snapshot キャッシュキーが `return_stock_ids` で分岐し CV は再計算。M-2/M-6 は build を共有するため増分は ElasticNet の CV のみ）。
- intersection でレグ母集団の狭い側に律速される。`n_common_pairs` を出力し監視。**2026-08-01 実測（`python -m scripts.measure_strict_binding`・Issue #411 / ADR-0025）では狭い側は M-1（strict）ではなく M-2 契約**: 履歴延伸後で M-1 build 71ヶ月/173,836 サンプルに対し M-2 build は 67ヶ月/91,482（価格特徴 `px_high52dev` の52週 warmup 等。延伸前は 47ヶ月/111,210 対 43ヶ月/57,955 で同じ非対称）。「M-1 strict が共通域を狭める」は誤り。基底を増やすと共通域はさらに狭まりうるため、**優劣判定は必ず `base_oof_backtest`（同一共通域に制限した各基底の OOF）と比較する**（ADR-0015 の base-on-common）。
- 統合が単体最良を上回るかは実データ次第（上回らなければ「単体で十分」が確定知見・ADR-0015 に実測を記録）。基底の増減は `BASE_MODELS` 定数の変更だけで済み、`scripts/ensemble_base_bakeoff.py` が同一 honest 前提で構成間の OOF を横並び実測する（#397）。

### 13.5 参考文献

- **Wolpert, D. H. (1992)**. "Stacked Generalization." *Neural Networks*, 5(2), 241–259. → https://doi.org/10.1016/S0893-6080(05)80023-1
- **Breiman, L. (1996)**. "Stacked Regressions." *Machine Learning*, 24, 49–64. → https://doi.org/10.1007/BF00117832

---

## 14. M-5 マクロ×財務 ランク学習（learning-to-rank・macro_gbdt_rank）

カテゴリ: 比較用のモデル（`heavy=True`・ローカル実行専用）。Issue #362・ADR-0017。

> **退役（2026-08-30・#570・[ADR-0044](adr/0044-retire-underperforming-models-by-hiding.md)）**:
> ADR-0017 が約束したまま未実施だった実測をようやく取り、**M-2(MSE) に有意に劣後**した
> （値は §14.4「実測の結論」）。ADR-0017 の「上回らなければ MSE で十分を確定」に該当するため
> `hidden=True` でサイドバーから外した。producer を持たないため下流の切断は不要。
> **プラグイン・テスト・`model_comparison` の比較行（M-5）は残す**——再挑戦する価値が
> あるとすれば、まず early_stopping の非対称（§14.4）を潰してから測り直すこと。

### 14.1 概要

M-2（macro_gbdt）の **rank-IC 整合版**。M-2 が **MSE 最小化**（`reg:squarederror`）で学習する一方、評価・ハイパラ探索・VISION 比較はすべて **期内クロスセクション Spearman rank-IC**。この「学習目的 ≠ 評価指標」不一致（ADR-0007 が `auto_hyperparams` を撤去した理由「周辺尤度 ≠ OOF rank-IC」と同型）を、M-2 自身が学習側に抱えていた。MSE 最小化は期内クロスセクション順位の最適化を保証せず、外れリターンに MSE が引きずられて順位が歪む。M-5 は XGBoost の **learning-to-rank 目的**（`rank:pairwise` 既定）で **各 test 月を1クエリグループ**として期内順位を直接最適化する（Burges 2010）。

M-2 を無改変のベースラインとして残すため **新兄弟モデル（M-5）** として追加した。`execute()` 本体は `MacroGbdtPlugin` から丸ごと継承し、4フック（`_objective` / `_make_cv_callback` / `_fit_final_model` / `_persist_producer`）＋ `_model_type` / `params_schema` のみ override する（DRY・同一 fold／同一特徴量で M-2 と純比較）。

### 14.2 アルゴリズム

1. **月クエリグループの復元**: `walk_forward_cv_monthly` は学習月を月横断で flat 化し月境界を落とす。`pass_train_groups=True`（`utils.py`・#362 の後方互換な最小拡張）で各学習月のサンプル数配列を fit_predict へ渡し、`XGBRanker.fit(group=...)` の **各月=1クエリグループ**を復元する（既定 False では従来の2引数呼び出しで M-1/M-2/M-3 は不変）。
2. **ラベル**: `rank:pairwise` は順序のみ使うため生の 52 週先対数リターンをそのまま渡す（負値可）。`rank:ndcg` は非負の段階的関連度を要求し 2^rel ゲインが発散するため、各クエリグループ内で `_NDCG_GRADES`（=16）段の分位グレード（0..K-1）へ変換する（順序は保存）。
3. **学習**: early_stopping は使わず固定 `n_estimators` で学習する（ランカーの eval_set は group 付き検証が必要で walk-forward の1テスト月では成立しにくいため・初版は単純化）。
4. **評価**: 予測は**順位スコア**（リターン単位でない）。共有 `oof_backtest`（§9.11／§11.7 と同一指標・同一 honest 前提）に投入し、Spearman rank-IC・分位リターン・ロングショート spread・hit-rate を算出。`model_comparison` に M-5 として並び、M-2(MSE) と同一 fold・同一特徴量で純比較する。
5. **producer なし**: 順位スコアはリターン単位でないため producer を持たない（`produced_output=False` / `read_producer_scores={}` / `_persist_producer` は no-op）。初版は **OOF 比較専用**とし、下流 `sell_ranking`（`mu_source`）統合は「順位→分位期待リターン写像」を別途定義するまで見送る。

### 14.3 パラメータ

M-2 のスキーマを継承（リスク-リターン幾何・財務/マクロ/モメンタム特徴量・XGB ハイパラ）＋ `objective`（select・`rank:pairwise` 既定 / `rank:ndcg`）。`coerce_params` の membership 検証で `reg:squarederror` 等は reject。`tuning_search_space` は M-2 から継承（XGB 7軸＋モメンタム2軸）。

### 14.4 仮定・限界

- 実行コスト ≈ M-2 と同等（同一 CV 骨格・SHAP は XGBRanker でも算出可）。
- 予測は順位のみで**水準を持たない**ため、期待リターン水準が要る用途（分位期待値・効用計算）には未対応（producer 見送りの理由）。
- **実測の結論（2026-08-30・ADR-0017 の実測節）**: rank-IC は **0.0808** で M-2(MSE) の
  **0.1578** を有意に下回った（差 −0.0771・95%CI [−0.0995, −0.0558]・p=0.001・17期／
  OOF 25,738ペア）。**「MSE で十分」が確定知見**。効かなかった箇所は分位の下側に最も強く出て
  おり、最下位分位リターンが 0.0145（M-2）→ 0.0520（M-5）と持ち上がる＝負ける銘柄を下に
  置けていない（売り側 spread も 0.0676→0.0302 と半減）。`sell_ranking` へ統合しなかった
  判断は結果的に正しかったことになる。
- **比較に残る非対称（再挑戦するなら最初に潰すべき点）**: M-5 は early_stopping を使わず固定
  `n_estimators` で学習する（ランカーの eval_set が group 付き検証を要するため・§14.2 の 3）。
  M-2 は early_stopping で実効木数が絞られるので、「同一 fold・同一特徴量」ではあっても
  **「同一の正則化」ではない**。上の差がこの非対称だけで説明できる可能性は排除できていない
  ＝「learning-to-rank が日本株で無効」ではなく「**この実装では**下回った」と読む。

### 14.5 参考文献

- **Burges, C. J. C. (2010)**. "From RankNet to LambdaRank to LambdaMART: An Overview." *Microsoft Research Technical Report* MSR-TR-2010-82. → https://www.microsoft.com/en-us/research/publication/from-ranknet-to-lambdarank-to-lambdamart-an-overview/
- **XGBoost Learning-to-Rank docs** → https://xgboost.readthedocs.io/en/stable/tutorials/learning_to_rank.html

---

## 15. 兄弟モデル候補メニュー（探索枠・model_candidates）

カテゴリ: 分析モデルではなく**モデル選択のための実験装置**（API・UI 非公開・ローカル実行専用）。
Issue #372・ADR-0021。

### 15.1 概要

`walk_forward_cv_monthly(fit_predict=…)` の注入点は**同一 fold・同一特徴量・同一指標**で任意の学習器を
評価できる共有ハーネスである。ここへ差し込むだけの「候補」を `plugins/model_candidates.py` に集約し、
正式兄弟（`plugins/` に登録される M 系のプラグイン）へ昇格させる前に OOF rank-IC で実証比較する。候補はプラグインではないため
（`plugin` 属性なし＝レジストリ非登録）、API・UI・`model_comparison`・本番 requirements に一切現れない。

実行は `python -m scripts.candidate_bakeoff`。M-2 既定 config（`params_schema` を `coerce_params({})`）で
スナップショットを**1回だけ**構築し、全候補が同じ `samples_by_ym` を共有する。fold は M-2 と完全一致
（`min_train_months=6` / `step_months=3` / `embargo_months=12`＝ADR-0014 の purge 済み honest 前提）。

### 15.2 候補一覧

| 候補 | 位置づけ | 要点 |
|---|---|---|
| `elasticnet` | 正則化線形（L1+L2） | M-1(OLS) と M-2(非線形) の中間。金利カーブ・信用スプレッドのグループ共線性に L2 で頑健な符号付き係数。α・l1_ratio は学習 fold 内 `TimeSeriesSplit` で選択 |
| `extratrees` | バギング非線形＋予測区間 | 葉モーメントの全分散分解 Var ≈ E_t[Var_leaf]+Var_t[mean_leaf]（QRF 相当の軽量版）と木予測の経験分位の**2種**を出力し被覆率を実測 |
| `fama_macbeth` / `fama_macbeth_ridge` | 期別断面回帰の予測ヘッド | 各月の断面回帰 λ_t → NW 補正付き時系列平均 λ̄ で ŷ=Σβ·λ̄（ADR-0008 の資産を予測側へ転用）。**マクロ列は断面定数（＝切片と共線）のため自動除外**され、実質は characteristics モデルになる |
| `regime_linear` | 離散状態×符号解釈 | VIX（無ければ信用スプレッド）の学習 fold 内中央値でストレス/平穏に分割し regime 別 Ridge。標本不足・NaN は pooled へフォールバック |
| `lightgbm` / `catboost` | 代替 GBDT | M-2 と同一ハイパラへ揃え**実装差だけ**を比較（leaf-wise / ordered boosting）。**任意依存**（`requirements-optional.txt`・未導入なら自動スキップ） |
| `xgb_m2` / `ols` | 基準線 | M-2 既定と同一の XGBoost、および素 OLS（正則化なし・BIC 選択なし） |
| 売り専用の候補 S1（#1152） | 当てる答えだけを替える | その月の下位 1/5 に入るかを当てる L1+L2 のロジスティック回帰（`make_logistic_bottom_fit_predict`）。予測は −P(下位)。前処理・内側 CV の区切り方は M-6 と同じ。回帰の候補メニューには載せず、`sell_mu_source_bakeoff --sell-candidates` が売りの μ̂（M-6）と比べる（事前登録 `docs/prereg/sell-dedicated-model.md`） |
| 売り専用の候補 S2（#1158） | 当てる答えだけを替える | 52 週先リターンの下側 20% 点を当てる L1+L2 の分位回帰（`make_quantile_enet_fit_predict`）。ピンボール損失を幅 0.1 で丸めて FISTA で解き、α 1 点あたりの反復に上限を置く。前処理・内側 CV・l1_ratio は M-6 と同じ。回帰の候補メニューには載せず、`sell_mu_source_bakeoff --sell-candidates --sell-set s2` が売りの μ̂（M-6）と比べる（事前登録 `docs/prereg/sell-quantile-model.md`・判定は採用。本番の売りの並びのキーにした・§10・ADR-0076） |
| `wrap_macro_pca` | 合成可能ラッパー | マクロ列だけを **fold 内 PCA** で直交少数因子へ畳む（`--pca K`）。非マクロ列は無変換で温存。任意の候補に被せられる |

### 15.3 リーク防止の契約

前処理パラメータ（NaN 補完平均・winsorize 境界・正規化統計・PCA 主成分・レジーム閾値・λ̄・α）は
**すべて学習 fold 内で fit** し、テストは同一パラメータで transform するだけ。テストラベルは評価に
しか使わない。`tests/test_model_candidates.py` は「**テストラベルだけ差し替えて予測がビット一致するか**」で
これを直接検証する（受領証ではなく独立検証で確かめる方針）。

例外は Fama-MacBeth のテスト期断面標準化のみ。自期の断面統計（説明変数だけ）を使うが、同時点の
他銘柄の特徴量は運用時にも既知であり、ラベルは一切参照しないため look-ahead ではない。

### 15.4 昇格ゲート

点推定の rank-IC が M-2 を上回るだけでは昇格させない。`model_stats.paired_ic_significance`
（ADR-0018・定常ブートストラップ）で **差が有意**（95% CI が 0 を跨がない）であり、かつ**同時に検定した
候補数で多重比較補正**（Bonferroni・α/候補数）を通ることを条件とする。walk-forward の per-fold IC は
学習窓が重なり系列相関を持ち、fold 数も 10 前後しかないため、点推定の大小はノイズで容易に入れ替わる。
2つの条件は現在 `model_stats` の1つの規則（p < 補正後 α かつ同じ α の CI が 0 を跨がない）にまとまり、
`candidate_bakeoff` も候補数で補正した判定を出す（#741・[ADR-0063](adr/0063-significance-is-p-below-corrected-alpha.md)。
ADR-0021 のときは補正なしの「有意」を出し、α/8 は人が手で当てていた）。

**既定を減らす向きにも同じ基準を課す（#454・ADR-0028）**。昇格ゲートは「候補を足すか否か」の
検定で帰無仮説は「base のまま」に置かれる。既定入りの特徴量へ同じ検定を当てると帰無が反転し
「残す根拠」を要求する形になるため、`scripts/macro_feature_bakeoff.py` が出す
`keep as option only` を既定からの除外と読み替えてはならない。**除外にも補正後 α を通る実測を
要する**（#358 の「全選択肢を既定 ON・過剰選択は BIC/正則化が抑える」方針を、検出力の低い
非有意結果で崩さないため）。同様に、**棄却の理由は「符号が負」ではなく「補正後 α を通らない
こと」に置く**——データ世代が変われば符号構成は入れ替わる（#451 の鉱工業指数が実例）。

**世代をまたぐ絶対値比較の注意**: #447 の `lag_days` 是正（月次7系列の先読み除去）で、既定
マクロを固定したまま **M-2 の rank-IC が +0.1332→+0.1285（−0.0047）・売り側 spread が
+0.0522→+0.0481（−0.0041）** へ動いた（M-6 は rank-IC +0.1725→+0.1742 とほぼ不変。どれも同一パネルでの是正前後の値で、パネルは ADR-0028）。
**先読みは非線形の M-2 の成績を約 0.005 ぶん良く見せていた**。是正前に測った rank-IC の絶対値を
是正後の数値と横並びで比較しないこと（下の §15.5 の表を含む）。

### 15.5 実測サマリ（2026-07-26・詳細は ADR-0021）

> **注**: 本表は `lag_days` 是正前（#447 以前）・かつ学習窓延伸前（#411 以前）の 43ヶ月パネルでの
> 実測。モデル間の**相対順位**の記録として読み、絶対値を是正後の数値と直接比較しない（§15.4 末尾）。

当時（2026-07-26）の本番パネル（43ヶ月 / 57,955 サンプル / 71 特徴量 / 9 fold）の honest OOF rank-IC:

| 候補 | rank-IC | vs M-2 の差（95%CI・p） | 判定 |
|---|---|---|---|
| **elasticnet** | **0.1713** | +0.0294 [+0.0116, +0.0469]・p=0.002 | **M-6 へ昇格** |
| fama_macbeth_ridge | 0.1653 | +0.0232・p=0.042 | 多重比較補正で不通過 |
| extratrees | 0.1649 | +0.0230・p=0.080 | 非有意 |
| regime_linear | 0.1627 | +0.0208・p=0.058 | 非有意 |
| ols（基準線） | 0.1554 | +0.0134・p=0.104 | 非有意 |
| catboost | 0.1523 | +0.0103・p=0.032 | 補正で不通過（効果量も僅少） |
| lightgbm | 0.1474 | +0.0055・p=0.043 | 同上 |
| xgb_m2（M-2 基準線） | 0.1419 | — | — |
| fama_macbeth（断面OLS） | −0.0131 | −0.1550・p=0.001 | **有意に劣位** |

確定した知見（ADR-0021 に詳述）:

1. **木の非線形性より、グループ共線性への縮小推定のほうが効く**。GBDT 族（XGBoost/LightGBM/
   CatBoost）はいずれも線形族（ElasticNet/素 OLS）を上回らなかった。
2. **代替 GBDT は XGBoost をわずかに上回るが実務的には誤差**（+0.006〜+0.010）。XGBoost 採用を
   変える理由はない＝Issue #372 の「代替GBDT を試す」は決着。任意依存のまま据え置く。
3. **Fama-MacBeth は第1段階の正則化が必須**。素の断面 OLS は相関の強い財務特徴群で係数が発散し
   rank-IC が負（−0.013・分位が逆順）になる。Ridge に替えるだけで 0.165 へ跳ね上がる。
4. **マクロ fold 内 PCA は効果なし**（5 主成分で分散 90.9% を説明しても IC 不変・木では悪化）。
5. **regime-switch 閾値線形は pooled 線形を超えない**（標本半減の不利を上回る改善が出ない）。
6. **木予測の経験分布による区間は予測区間として使えない**（名目 80% に対し実測被覆 40.6%）。
   分割コンフォーマル（ADR-0020）が τ=0.9 に対し 87〜89% で一貫しており、R1' はそちらが正解。

---

## 16. M-6 マクロ×財務 正則化線形（ElasticNet・macro_enet）

カテゴリ: 将来リターンを予測（`heavy=True`・ローカル実行専用）。Issue #372・ADR-0021。

### 16.1 概要

M-2（macro_gbdt・XGBoost）の**線形兄弟**。§15 の候補メニューで実測した結果、M-2 を **honest OOF
rank-IC で有意に上回った**ため正式兄弟へ昇格した（8 候補中で唯一、多重比較補正 α/8 を通過）。

| 指標 | M-6 ElasticNet | M-2 XGBoost |
|---|---|---|
| rank-IC（mean / std） | **0.1713** / 0.1171 | 0.1419 / 0.1117 |
| 業種中立 rank-IC | 0.1398 | 0.1208 |
| ロングショート spread | 0.1359 | 0.1117 |
| 実効ターンオーバー | 0.296 | 0.520 |
| ブレークイーブンコスト | 22.9bp | 10.7bp |
| 差の検定（vs M-2） | **+0.0294・95%CI [+0.0116, +0.0469]・p=0.002** | — |

（§15.5 と同じ 2026-07-26 の bake-off・embargo=12。#447 の先読み是正と #411 の学習窓延伸より前の
43ヶ月パネルの値で、現行の規模・性能ではない。詳細は ADR-0021）

**知見**: 低 S/N な日本株リターン予測では、木の非線形性より**グループ共線性に対する縮小推定**
（金利カーブ us5y/10y/30y・信用スプレッド・株価指数・コモディティが各々ブロックを成す）のほうが効く。
素の OLS（正則化も特徴選択もなし）との差（§15.5 の表）が、正則化の寄与にあたる。

**マクロ特徴量の寄与（#809・ADR-0050 の 2026-10-06・その2 追記）**: 上の比較はマクロ込みの構成どうしの
ものなので、マクロの有無を `momentum_gate --macro --models elasticnet` で別に測った。同一母集団
（落ちた行 0）の共通 (ym,ec) 域 27,320 行・18 fold で、マクロを外すと rank-IC 0.1507→0.1124
（差 −0.0383・95%CI [−0.0619, −0.0156]）、売り側 spread 0.0720→0.0511（差 −0.0209・95%CI
[−0.0331, −0.0098]）と**どちらも有意に悪化**した（補正後 α 0.025）。既定 `use_macro=True` は据え置く。
M-6 は交互作用を持たないので、マクロの寄与は同じ月なら全社で同じ値で、月内の順位を直接は動かさない。
効く経路は「マクロ列が時点ごとの水準を吸収し、財務の係数を月内の差で推定できるようにする」間接経路と
読める（間接経路だけを切り出した測定はしていない）。M-1 ではマクロを外した方が有意に良かった（#615・§9）が、
M-1 はマクロ込みだと BIC が財務列をほとんど選ばない点が M-6 と違う。

### 16.2 アルゴリズム

1. **スナップショット**: M-2 と同一（`build_snapshots(build_interactions=False, macro_nan_ok=True)`）。
   書類で「無い」と確かめた財務の空欄（無配の配当利回り・R&D の無い会社の R&D 集約度）を先に 0 で埋めるのも、
   `per` を益利回り E/P へ置き換えるのも、営業利益系と `da_intensity` を既定の特徴量から外すのも、割安の 4 列を
   各月末の株価で計算するのも M-2 と同じ値を共有する
   （§11.3.2・§11.3.3・§11.3.4・§11.3.5・#983・#950・#1145・#1420）。
2. **前処理**（学習 fold 内でのみ fit）: 列平均で NaN 補完 → p1-p99 winsorize → zscore
   （`fit_feature_columns`）。y も winsorize→zscore し、予測は元スケールへ逆変換する。
3. **学習**: `ElasticNetCV`。α と l1_ratio は**学習 fold 内の `TimeSeriesSplit`**（過去→直近の向き）で
   選択する。ランダム K-fold は期間をシャッフルして楽観バイアスを生むため使わない。
   区切りは**月の境界にだけ置く**（月の番号の列に `TimeSeriesSplit` を当てる・`macro_enet._INNER_CV`）。
   行の番号で区切ると区切りが月の途中に落ち、同じ月のどの社が学習側・検証側に入るかが社の並びで決まって、
   最終モデルの α が並びだけで 165 倍動いた（#964）。さらに学習の最後の月と検証の最初の月の間を
   `LABEL_HORIZON_MONTHS`（12）か月を上限に空ける（`months_purged`・#968）。目的変数は 52 週先リターンなので、
   隣り合う月のラベル期間はほぼ丸ごと重なり、空けないと検証誤差が楽観的になる（外側の walk-forward の
   embargo と同じ理由・ADR-0014）。学習月の少ない早い fold では、検証の塊の大きさ → 分割数 → 空白 の順に
   縮める（空白は最小 0 で、そのとき空白なしの月の塊と同じ）。どちらも共通域の対比較で劣後しないことを
   確かめて切り替えた（2026-10-17・数値は #964・#968）。CV と最終モデルは同じ区切り方を使う。
   選ぶ基準は内側の検証の**二乗誤差**（`ElasticNetCV`・`macro_enet._INNER_SCORE`）。評価の基準は rank-IC なので、
   内側の検証月の rank-IC の平均で選ぶ版を事前登録の規則で比べている（#1116・ADR-0070 決定 7・本番は二乗誤差のまま）。
   探索設定（l1_ratios 0.1/0.5/0.9・α パス 20 点・CV 3 分割・`max_iter=50000`）は
   `model_candidates._EN_*` が**単一ソース**で、M-6 の CV・最終学習と M-4 が同じ値を共有する。
   `max_iter` は #452 で 5000 → 50000 へ較正した。5000 では α パス末端が収束せず
   `ConvergenceWarning` が出る（#452・2026-08-04 の時点の本番パネル 91,482 サンプル・67ヶ月・78特徴量の実測で
   walk-forward 17 fold 中 10 件 + 最終学習 1 件）。50000 では**警告 0 件のまま指標も所要も不変**
   ——rank-IC 0.1663 / `short_side_spread` 0.070221 / ターンオーバー 0.340073 が完全一致
   （per-fold rank-IC の最大差 9.7e-5）、最終学習の μ̂・係数はビット一致、所要は
   CV 288.5→286.7 秒・最終学習 36.2→36.9 秒。未収束が起きるのは **CV が選ばない極小 α** だけで、
   そこは係数がほぼ飽和しているため追加反復が安い。α パス下限（`eps`）を切り上げれば警告は
   同様に消えるが、選択される α・l1_ratio 自体が変わりモデルが別物になるため採らない。
4. **CV**: `walk_forward_cv_monthly(min_train_months=6, step_months=3, embargo_months=12)`＝M-2 と同値。
   注入する fit_predict は候補実装（`model_candidates.make_elasticnet_fit_predict`）**そのもの**で、
   ADR-0021 の実測値と本プラグインの OOF が同一コードパスであることを保証する。
5. **解釈**: 最終モデルの符号付き係数を `feature_coefs`（M-2 の mean|SHAP| と同じスロット）へ載せる。
   L1 でゼロになった特徴量は係数 0＝「使われなかった」がそのまま読める。
6. **予測の内訳**（#807）: 線形なので、銘柄ごとの μ̂ を近似なしで分解できる。
   μ̂ = (Σ coefᵢ·xᵢ + 切片)·σ_y + μ_y（xᵢ は学習統計で変換した特徴量）なので、
   寄与ᵢ = coefᵢ·xᵢ·σ_y・基準 = 切片·σ_y + μ_y と置くと **基準 + Σ寄与ᵢ = μ̂** が成り立つ。
   マクロ列は同じ日付なら全社同一の値＝同じ月の銘柄の順位を動かさないので、「マクロ環境（全社共通）」
   の1行へ合算する。M-2 の per-stock SHAP パネルに当たる。下の 7. の補正量も「規模の中立化」の1行として
   足すので、**基準 + Σ寄与ᵢ + 規模の中立化 = μ̂** が成り立つ。
7. **規模の中立化**（予測の後処理・#957・#995・`macro_enet._SIZE_NEUTRAL`）: 断面ごとに μ̂ を
   [定数, log(時価総額)] へ OLS で回帰した傾き b を取り、**μ̂' = μ̂ − b·(x − x̄)**（x = log 時価総額、
   x̄ はその断面の平均）とする（`macro_snapshots.neutralize_size`）。M-6 は大型株を実際より低く・小型株を
   高く置く偏りを持っていた（規模の最大の十分位の placement bias −0.069）。
   - **水準を保つ**: x のある社の μ̂ の平均は変わらない＝52 週先対数リターンの単位のまま。同じ断面の
     順位は「回帰の残差」と同一で、相対 μ̂・画面の % 表示・λR との足し算の意味は変わらない。
   - 時価総額は `financial_metrics` VIEW（分割補正済み）の通期の行から、その社の μ̂ が使った行
     （`_find_applicable_fin`・決算日 + 45 日 ≦ 断面日）で取る＝先を読まない。**時価総額の無い社は補正しない**
     （x = x̄ とみなすのと同値・社は落とさない）。
   - **CV の OOF（月ごと）と現断面（永続化する全社を1つの断面）の両方に掛ける**。OOF の評価・R3・コンフォーマル
     区間（`r1_prime`）も中立化した予測から作るので、評価した予測と画面・`macro_enet_scores` の μ̂ が割れない。
   - 採否（ADR-0050 の 2026-10-18 の追記）: #983 の後の本番パネル（3,338 社・共通域 51,156 行・19 期間）の
     `momentum_gate --size-neutral` で、測る前に固定した3条件（rank-IC の差が補正後 α 0.0125 で有意に正・
     売り側 spread の差の 95%CI が丸ごと負でない・規模の十分位の |d9−d0| が縮む）をすべて満たした
     （rank-IC +0.0041・95%CI [+0.0020, +0.0065]・p=0.001／|d9−d0| 0.047 → 0.011）。M-2 は rank-IC の差が
     有意でなかった（+0.0029・p=0.048）ので入れていない。

### 16.3 パラメータ

財務/マクロ/モメンタム/px_* 特徴量・`min_coverage`・`top_n` は M-2 と同一契約。加えて:

- `l1_ratio`（select・既定 `auto`）: 探索範囲を 0.1/0.5/0.9 の自動選択（既定）／Ridge 寄り固定／
  均等固定／Lasso 寄り固定から選ぶ。α は常に学習 fold 内 CV が決めるため露出しない。
- **表示だけのパラメータ**（#807・M-2 と同じくサーバーは受け取って返すだけで、画面が全社から描き直す）:
  - `lambda_risk`（既定 **0**）: 表を U = μ̂ − λR で並べ替える。既定 0 は「表は μ̂ の順」＝OOF で
    検証済みの並びのまま。**λ>0 の並びは λ=0.1/0.3/1.0 で μ̂ だけの並びと比べた**（#808・
    ADR-0050 の 2026-10-05 追記・画面と同じ生の R）: R2 はどの λ でも有意差なし（劣後も優位も
    検出されず）、R_macro は λ を上げるほど悪化し λ=1.0 で売り側スプレッドが有意に劣後した
    （−0.087・p=0.002 < 補正後 α 0.0042）。λ>1.0 は測っていない。M-6 の μ̂ は銘柄間の
    ばらつき（今買える社で標準偏差 0.057）がリスク軸（R2 0.214・R_macro 0.126）より小さいため、
    M-2 の既定 λ=1.0 をそのまま移すと表がほぼ「低リスク銘柄の並び」になる（μ̂ 上位30との重なりは
    R2 で 5社・R_macro で 13社・2026-10-04 実測）。
  - `risk_axis`（既定 **`r2`**）: 散布図の横軸。R2 は `macro_beta` の蓄積に依存しないため既定にした。
  - `r3_gate`（既定 0）: CV-RMSE がこの値を超える銘柄を表と図から外す（M-2 と同じ）。

**マクロ fold 内 PCA（§15 の改善案④）は載せていない**。同じ bake-off で実測したが、5 主成分で
マクロ分散の 90.9% を説明しても rank-IC は 0.1713→0.1714 と不変、ターンオーバー（0.296→0.289）・
ブレークイーブン（22.9→23.2bp）も横ばいで、木モデルではむしろ悪化した（LightGBM 0.1474→0.1379）。
昇格ゲートを通らなかったため本番モデルには入れず、ラッパー自体は探索枠に残している。

### 16.4 仮定・限界

- **producer あり**（#396 で追加）。予測は M-1/M-2 と同じ 52 週先対数リターン単位のため、
  `macro_enet_scores`（`macro_gbdt_scores` と同型・`r1_prime` 付き）へ全置換永続化し、
  `sell_ranking` の `mu_source="macro_enet"` へ供給する。**#402（ADR-0022）で既定 `mu_source`
  は M-2 → M-6 へ切替済み**（売り側 OOF 指標 `short_side_spread` で +0.0145・p=0.001 の有意優位・
  §10.3 の根拠を参照）。順位スコアで水準を持たない M-5 と異なり、M-6 は水準を持つため統合できる。
  **売りの並びのキーは 2026-11-15 から S2**（M-6 の実行が同じパネルで解く下側 20% 点・§10・ADR-0076）で、
  M-6 の μ̂ は売りの画面の参考表示と、S2 が使えない回の並びに使う。
- **μ̂ は夜間バッチが日次更新する**（#443）。M-6 は月次のハイパーパラメータ探索
  （M-1/M-2/M-3）に入っておらず `--persist-scores` の副作用も受けないため、#443 以前は
  ローカル手動実行だけが `macro_enet_scores` の更新経路だった。現在は
  `nightly_scores.py` の `NIGHTLY_MODELS` に載っており、夜間バッチ
  （`run_nightly.ps1`・JST 17:20）が **params_schema の既定構成のまま**（本節の実測と同一）
  自動で回す。tuned params は持たない。
- 線形モデルのため、M-2 が捉える fin×macro の高次交互作用は表現できない。両者は**補完関係**とみて
  M-4（兄弟μ̂スタッキング）へ M-6 を加えたが（#397）、統合は M-6 単体を rank-IC でも
  売り側 spread でも上回らなかった（値は §13 冒頭の退役の注記。ADR-0015 の「単体で十分」判定に該当）。
- **買いに使っている M-6 と M-2 は、年 1 回、単純な基準線（割安の指標の順位の平均）と比べて点検する**（#1422・ADR-0086）。
  毎月写した予測だけで測り、2 年続けて下回ったら、買いから外すかを決める Issue を立てる（規則は
  [`prereg/incumbent-check.md`](prereg/incumbent-check.md)・最初の判定は 2028 年 12 月）。直近 8 期で M-6 と M-2 の差を見る
  前の見張り（[`prereg/buy-lead-watch.md`](prereg/buy-lead-watch.md)）は、差が無くても当たりが続きやすいので止めた。
  どちらが上かは、写した予測の答え合わせ（[`prereg/live-oos.md`](prereg/live-oos.md)）で決める。
- **画面の縦軸は相対 μ̂**（#807）。`results` は今買える社（#806）を全件返し、各行に
  `mu_rel = mu_raw − 中央値(今買える社の mu_raw)` を付ける（引いた中央値は `mu_rel_center`）。
  rank-IC が検証するのは月内の順位だけで、**μ̂ の水準は検証の外**にある（今買える社の平均 −0.225・
  M-2 は +0.040）。全社を同じ量だけ平行移動するので、順位・フロンティア・U の並びは μ̂ と同じで、
  変わるのは目盛りだけ。実際の μ̂ は表とツールチップに併記する。保存する μ̂（`macro_enet_scores`）は
  全社の `mu_raw` のまま。内訳は各行の `contrib`（係数 0 でない財務・モメンタム・px_* 列の寄与）と
  `contrib_macro`（マクロ列の合算）、応答の `breakdown_base`（基準）で、合計が `mu_raw` に一致する。

### 16.5 参考文献

- **Zou, H. & Hastie, T. (2005)**. "Regularization and variable selection via the elastic net."
  *JRSS-B* 67(2), 301-320. DOI:10.1111/j.1467-9868.2005.00503.x
- **Politis, D. N. & Romano, J. P. (1994)**. "The Stationary Bootstrap." *JASA* 89(428), 1303-1313.
  DOI:10.1080/01621459.1994.10476870（昇格判定に使った有意差検定）

---

## 17. M-7 時系列 Transformer（値動きの系列＋財務・macro_transformer）

> 実装: [`plugins/macro_transformer.py`](../plugins/macro_transformer.py)（プラグイン）・[`plugins/seq_transformer.py`](../plugins/seq_transformer.py)（JAX の Transformer・AdamW・学習）・[`plugins/weekly_sequences.py`](../plugins/weekly_sequences.py)（系列の組み立て）。決定は [ADR-0079](adr/0079-transformer-sequence-model-joins-as-comparison.md)、処遇の判定は事前登録 [`docs/prereg/m7-transformer.md`](prereg/m7-transformer.md)。**比較用のモデル**で、朝の買い候補・売り判定・おすすめ銘柄の μ̂ の出所には使わない。既定値・定数はコードが正本（ここへ書き写さない）。

### 17.1 目的と位置づけ

M-2/M-6 は「1 社×1 月末」の断面を 1 行として学習し、各社の過去の値動きの**並び**を読まない（時間の情報は yoy・zscore・delta 系の特徴量の窓だけ）。銘柄ごとの時系列を読むのは M-3 だけで、M-3 は週次の 1 期先を当てるので M-2/M-6 と同じ物差しでは比べにくい。M-7 は**同じ答え（52 週先の対数リターン）・同じパネル・同じ fold** のまま、入力に直近の値動きと出来高の系列を足し、系列が月内の順位の予想に上乗せするかを測る。

前例からの見立ては「差なし」が最有力で、事前登録の判定で処遇を決める（§17.5）:

- 12-1 モメンタムは、母集団をそろえると M-2/M-6 の成績を良くしなかった（ADR-0045）
- 木の M-2 も線形の M-6 を超えなかった（§15・§16）
- 柔軟なモデルほど未来の情報の混入を吸う（M-2 は purge で rank-IC 0.348 → 0.141・ADR-0014）

### 17.2 入力

**系列**（`weekly_sequences`）: 各サンプル（社, 月末）について、月末の週を末尾とする直近の週を並べる。月末の位置は `month_end_indices`（`build_snapshots` と同じ関数）で決めるので、パネルの行と系列は同じ週を指す。週ごとのチャネルは次の 3 つ。

| チャネル | 中身 |
|---|---|
| `ret_z` | 週次対数リターン（前週も観測されているときだけ）を、**同じ週の全社の中で** p1-p99 winsorize → z → 上下限で切る。市場全体の上げ下げはここで消える（M-7 が当てるのは月内の順位だけ） |
| `vol_z` | `log1p(週の出来高)` から**自社の直前の週**の平均を引いた外れを、同じ週の全社で winsorize → z |
| `obs` | その週の `ret_z` が観測されていれば 1（Transformer の mask の元） |

数週ずつを 1 トークン（パッチ）にまとめ、先頭に要約用のトークン（CLS）を置く（PatchTST 型・Nie et al. 2023）。上場して間もない社や系列の先頭より前は 0 埋めにして観測なしの印を付け、**行は落とさない**——M-2/M-6 と比べる母集団を同じにするため（行を落とす側は必ず有利に見える・ADR-0045）。

出来高は `load_weekly_prices_chunked(with_volume=True)` で別に読む（パネルは M-6 と同じ `with_volume=False` で作り、キャッシュと母集団を共有する）。2 回の読み込みで社ごとの日付列が一致しなければ止める。

**財務**: M-2/M-6 と同じ既定の財務列（`M2_M6_DEFAULT_FIN_FEATURES`）を、系列とは別の枝から入れる。パネルの引数（マクロ・充足率など）は M-6 のスキーマ既定から読み、モデルに渡すのは先頭の財務列だけ（マクロ列は同じ月の全社で同じ値なので、月内の順位を直接は動かさない）。前処理は学習 fold の中で fit する（`fit_feature_columns` / `transform_feature_row`）。

### 17.3 構造と学習

- **系列の枝**: パッチを Linear で埋め込み、学習する位置埋め込みを足し、pre-LN の encoder（多頭の自己注意＋GELU の FFN・Vaswani et al. 2017）を重ねて CLS の出力を取る。観測の無いパッチは注意の対象から外す。CLS は常に見えるので、全部欠けても注意の対象は空にならない
- **財務の枝**: Linear → GELU。両方を結合して Linear → GELU → Linear(1)
- **小さく作る**: 浅い NN が最良だった Gu, Kelly & Xiu (2020) にならい、パラメータは数万に留める
- **答え**: fold の中で p1-p99 winsorize → 学習月ごとに平均を引く → z。M-7 はマクロを入れず系列も市場中立なので、月に共通の成分は説明できない雑音になる。予想の水準は飾りで、順位だけを OOF で検証する（M-6 と同じく「水準は検証の外」）
- **損失**: 二乗誤差（順位で学習した M-5 が二乗誤差の M-2 に負けた・ADR-0017）
- **最適化**: AdamW（Loshchilov & Hutter 2019）を手で書き、global norm で clip する
- **学習回数**: 学習期間の末尾の月を塊で検証に回し、学習との間に最大 `LABEL_HORIZON_MONTHS` の空白を置いた early stopping で決める。決めた回数で**学習期間の全体を学習し直してから**予想する（空白と検証の分だけ古いモデルで予想しないため）。最終モデルの回数は fold ごとの回数の中央値
- **再現性**: 種は `tuning.seeded` の既定。fold の種は test 月から作る（落ちた fold があっても同じ月は同じ種）。shape を固定して再コンパイルを避ける。同じプロセスで 2 回回すとビット一致することをテストで縛る。別のプロセスで一致するかは、結果の `env`（jax の版・devices・`XLA_FLAGS`）で切り分ける
- **系列なしの対照**（`use_sequence=False`）: 系列の枝を外し、同じ手順・同じ行で財務の枝だけを学習する

### 17.4 評価とリーク対策

- walk-forward は M-2/M-6 と同値（最低学習・刻み・embargo `LABEL_HORIZON_MONTHS`）→ `oof_backtest`。`model_comparison` に `M-7` として並ぶ
- 週の横断統計は**その週の値だけ**で作る。出来高の基準は過去の週だけ（累積和の差）。窓は月末の週より後を読まない。過去のサンプルの 52 週先の答えは入力にしない（時間で重なってリークする）
- **既知の小さな漏れ**: 同じ暦週で、ある社の週の最終足が木曜（金曜に売買停止）でも、他社の金曜の終値がその週の横断の正規化にだけ混ざる（1 日分）
- `walk_forward_cv_monthly` は fit_predict の例外を黙って捨てるので、M-7 は例外を記録して CV の後に送出し、fold の数も期待と照合する（黙って縮んだ OOF では比べない）
- 検証: テストラベルだけ差し替えても予測がビット一致・月末より後の株価を全社書き換えても予測がビット一致・合成データ（系列に信号）で OOF の rank-IC が出て系列なしの対照を上回る（`tests/test_seq_transformer.py`・`tests/test_weekly_sequences.py`）

### 17.5 運用と判定

- **実行**: 月次バッチ（`scripts/run_monthly.py`・毎月1日）が既定の設定のまま作り直す（ステップ `model_macro_transformer`・#1342）。保存が前進しているかは watchdog が見張る（`batch_freshness.PRODUCERS`）。人が手で作り直すときは日中キューの `model:macro_transformer`（`scripts/refresh_producer.py`）を積む（暦の `SCHEDULE` には置かない・ADR-0056）。どちらも WSL2 の venv で回し、jax が読めるかを先に WSL 側で確かめる（`deps_smoke_wsl`）——Windows では Smart App Control が jaxlib の部品を止め続けた（ADR-0080・docs/GOTCHAS.md）
- **保存**: `macro_transformer_scores`（`macro_enet_scores` と同型）へ全置換。読むのは分析画面の保存済み一覧だけで、予測の写し（`prediction_snapshots`）には入れない
- **判定**: 事前登録の計測（`measure:m7-transformer`・`scripts/measure_transformer.py`）が、M-6・M-2（スキーマ既定）との rank-IC の対比較（`run_comparison` の `significance_matrix`）と、系列なしとの差を出し、§4 の規則で「昇格を検討／比較用で据え置き／退役（`hidden=True`・ADR-0044）」を機械的に決める。**2026-11-30 の計測で比較用のまま据え置き**: rank-IC の差は M-6 − M-7 = +0.021（p=0.167）・M-2 − M-7 = −0.023（p=0.367）でどちらも有意でなく（α = 0.0167）、系列なしとの差も −0.006（p=0.646）で値動きの系列は上乗せしなかった（20 期・値の全体は [`prereg/m7-transformer.md`](prereg/m7-transformer.md) の追記節・#1316）
- 規模の中立化（M-6 の `_SIZE_NEUTRAL`）はしない（M-6 で測って採ったもので、M-7 では測っていない）。探索空間も持たない

### 17.6 参考文献

- **Vaswani, A. et al. (2017)**. "Attention Is All You Need." *NeurIPS 30*. https://arxiv.org/abs/1706.03762
- **Nie, Y. et al. (2023)**. "A Time Series is Worth 64 Words: Long-term Forecasting with Transformers." *ICLR 2023*. https://arxiv.org/abs/2211.14730
- **Loshchilov, I. & Hutter, F. (2019)**. "Decoupled Weight Decay Regularization." *ICLR 2019*. https://arxiv.org/abs/1711.05101
- **Gu, S., Kelly, B. & Xiu, D. (2020)**. "Empirical Asset Pricing via Machine Learning." *RFS* 33(5), 2223-2273. DOI:10.1093/rfs/hhaa009

---

## 改訂履歴

変更の記録は git log（`git log --follow docs/MODELS.md`）と [ADR](adr/README.md) が正本で、この節に行を足さない。2026-10-07 までの改訂履歴の表は [archive/MODELS_HISTORY.md](archive/MODELS_HISTORY.md) へ移した（#844）。
