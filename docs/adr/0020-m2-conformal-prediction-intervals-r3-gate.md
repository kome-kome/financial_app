# M-2 に分割コンフォーマル予測区間を付与し R3 足切りゲートを再有効化

## Status

accepted（2026-07-25）。Issue #365 の設計決定。ADR-0003（M-2 設計）／ADR-0004（M-2 下流の売り推奨・OOF）の追補。

**一部 superseded（2026-11-05・[ADR-0071](0071-sell-ranking-keeps-only-the-measured-best.md)）**: 売り候補ランキングの R3 足切り（決定 3 の `sell_ranking` の項と決定 4）は、売りとして測られていなかったので外した。`r1_prime` の計算と保存（決定 1・3）・被覆診断（決定 2）はそのまま生きている。

## Context

M-2（`macro_gbdt`）は予測 μ̂ のみを出し、**確実性軸 `r1_prime` を持たなかった**（`read_producer_scores` が常に `None`）。このため `sell_ranking` の **R3 足切りゲート**（`r1_prime > r3_gate` の SELL 銘柄を REDUCE へ格下げ＝過信抑止）は `mu_source=macro_gbdt` 選択時に **no-op**（実地確認済み・除外集合 `("macro_gbdt","macro_dlm","macro_ensemble")` にハードコード）。

これは比較ファミリー内の**評価手段の非対称**である。M-1（§9.11）は OLS の閉形式予測 SE を `r1_prime` に持ちゲートに使う。M-3 は標準化誤差²の自己診断を持つ。M-2 だけ確実性軸を欠き、CLAUDE.md の「比較ファミリー内で1モデルだけ評価手段が欠けていないか確認する」メタ検証網羅性ルールに抵触（#272 の M-1 だけ OOF 未対応の再来リスク）。また §11.8 に quantile regression が将来案として prose 記載されるのみで Issue 未起票だった（残タスク正本ルール違反状態）。

XGBoost は OLS のような閉形式の予測 SE を持たない。素朴な quantile regression（`reg:quantileerror`・複数 α）は最終学習後に**追加 fit を要し M-2 単独にしか効かない**。

## Decision

**無リーク OOF 残差ベースの分割コンフォーマル予測区間（Lei et al. 2018）で `r1_prime` を埋め、R3 足切りゲートを M-2 でも機能させる。** quantile regression（再学習要）ではなくコンフォーマル（再学習不要・family-wide・収まる割合を実測で確かめられる）を採用する。

1. **per-stock 半幅＝バケット条件付きコンフォーマル**（`macro_snapshots.conformal_bucket_halfwidths` / `conformal_halfwidth_for`）:
   - walk-forward CV の OOF 残差 `|resid|` を **(業種×サイズ三分位)/業種/global** の3粒度で集計し、各粒度の **τ 分位（既定 τ=0.9）を区間半幅**とする。
   - 解決は `_compute_r3_buckets`／`_r3_for` と**同一の bucket→sector→global フォールバック規約**（標本数 <`CONFORMAL_MIN_BUCKET`=20 は下位粒度へ）。
   - **marginal（全銘柄一定半幅）版を採らない理由**: R3 ゲートが「全通過 or 全遮断」の二択に退化し per-stock 確実性軸にならないため。バケット条件付きで低信頼バケット（モデルが苦手とする業種×サイズ）の銘柄が選択的にゲートされる。
   - ADR-0003 の階層（`macro_snapshots` が基盤・M-1/M-2 がその上）を保つため、三分位ロジックは `macro_risk_return` へ上向き依存せず本モジュール内に複製（M-1 の `_size_bucket` と同一挙動）。
2. **被覆診断を `oof_backtest` に追加**（family-wide）: `interval_coverage` = honest walk-forward split-conformal 被覆率（各 test 期を**それより過去の全** `|resid|` で較正した marginal 半幅で被覆判定→標本加重平均・Lei et al. 2018 の妥当性検査）。`interval_tau` / `interval_halfwidth` / `n_interval_calib` を併記。**全モデル（M-1/M-2/M-4/M-5）が共有 `oof_backtest` を通るため自動で family-wide**、`model_comparison` に横並び表示（理想は ≈`interval_tau`）。追加学習・Egress ゼロの純後処理。
3. **永続化・下流連携**:
   - `macro_gbdt_scores` に **`r1_prime` 列を加算的マイグレーション**（`ALTER TABLE ... ADD COLUMN IF NOT EXISTS`・非破壊・冪等）。`init_db` 無条件実行で本番へ反映されるため**列追加はユーザー確認済み**（memory「init_db 無条件実行の罠」）。
   - `replace_macro_gbdt_scores` を `(mu, r1_prime)` 保存へ拡張。`get_macro_gbdt_scores` は後方互換で `{ec: mu}` を維持し、`get_macro_gbdt_producer`（新）が `{ec: {mu, r1_prime}}` を返す。
   - `read_producer_scores` が `r1_prime` を埋める。`sell_ranking` の除外集合から `macro_gbdt` を外す（`macro_dlm`/`macro_ensemble` は依然 `None` のため残置）。
4. **graceful degrade**: `r1_prime=None`（列未 migration・旧スナップショット・フォールバック不能）はゲート素通り（従来挙動＝安全側）。

## Consequences

- **過信抑止**: M-2 選択時も R3 ゲートが機能し、低信頼バケットの SELL が REDUCE へ格下げされる。M-1 と対称な確実性軸を獲得しメタ検証網羅性ルールを満たす。
- **R3 と r1_prime の関係**: どちらも同一 OOF 残差から出るが役割は別。R3=√平均二乗残差（リスク軸・EV 減点）／`r1_prime`=`|resid|` の τ 分位（確実性軸・ゲート）。M-2 では両者はバケット水準で単調関係だが、`r1_prime` はコンフォーマルの**被覆較正**を伴う点が異なる。
- **family-wide 被覆診断**: `interval_coverage` が全モデルで揃い、区間の較正良否（実測被覆 vs 名目 τ）をモデル横断で比較できる。
- **限界**: バケット条件付きコンフォーマルが狙うのは各バケットの**周辺被覆**（平均して τ が収まること）で、標本が多いときの近似にとどまる（2026-12-25 の追記）。条件付き被覆（個別銘柄水準）は狙っていない。honest coverage は marginal 版で報告する（バケット別 honest 被覆は将来拡張）。τ=0.9 固定（パラメータ化は将来）。

## References

- Lei, J., G'Sell, M., Rinaldo, A., Tibshirani, R.J. & Wasserman, L. (2018). "Distribution-Free Predictive Inference for Regression." *JASA*, 113(523), 1094–1111. https://doi.org/10.1080/01621459.2017.1307116
- Koenker, R. & Bassett, G. (1978). "Regression Quantiles." *Econometrica*, 46(1), 33–50. https://doi.org/10.2307/1913643

## 追記（2026-12-24）: 三分位の計算は複製をやめ、R3 ごと共通部へ移した

決定 1 の最後の項（三分位のロジックを `macro_snapshots` の中に複製する）を、次の形に替えた。

- R3 の計算（`_compute_r3_buckets`・`_r3_for`・`_size_bucket`）を M-1 のクラスから `macro_snapshots.py` の関数（`r3_buckets`・`r3_for`・`_size_bucket`）へ移した。M-1・M-2・M-4・M-6・M-7 と `r1_prime` の計算が同じ関数を使う。
- **理由**: 複製は M-1 への上向きの依存を避けるためだったが、R3 の本体は M-1 に残っていたので、本番の M-2・M-6 と比較用の M-7 が R3 のために M-1 を import していた（ADR-0003 決定 3 の「M-2→M-1 結合ゼロ」と逆）。M-1 を直す・外すと本番が一緒に壊れうる形だった。
- **複製は「同一挙動」ではなかった**: サイズ三分位の境目を決める月が、R3 は残差のある月だけ、`r1_prime` は全部の月だった。値を変えないため、この違いは引数として残し、`tests/test_conformal.py` で値を固定した。そろえるかどうかは #1574 で決める（→ そろえないと決めた・2026-12-25 の追記。R3 を動かせば分析画面の値と足切りが、`r1_prime` を動かせば保存値と月ごとの写しが変わる。どちらも買い候補・売り候補の並びには使わない）。
- **値は変わらない**: 旧実装と新実装に同じ乱数の検体 500 組を渡し、R3 と `r1_prime` の 104,320 個（値なし 20,320 個を含む）がすべて一致した。

## 追記（2026-12-25・#1574）: 計算は変えず、「保証」と「無リーク」の説明を直した

ユーザー判断で、`r1_prime` の計算と保存値は変えず、計算より強く言い切っていた説明を直すと決めた。`r1_prime` は並びにも足切りにも画面にも使っておらず、読むのは月ごとの写しだけである。

**1. 標本数の補正は入れない。「保証する」を「標本が多いときの近似」に直した。**

分割コンフォーマルで「平均して τ 以上が収まる」と言うには、標本 n 件の外れ幅を小さい順に並べ、⌈(n+1)τ⌉ 番目を半幅に使う。今の計算は標本の τ 分位（`np.quantile`）をそのまま使うので、少し狭い。合成データ（正規分布・各 4 万回）で次の 1 件が収まった割合:

| 標本の数 | 今の計算 | 補正した場合 | 補正で広がる幅 |
|---|---|---|---|
| 20（使う下限） | 86.1% | 90.4% | 約 14% |
| 50 | 88.4% | 90.2% | 約 5% |
| 100 | 89.4% | 90.3% | 約 3% |
| 500 | 89.9% | 90.1% | 約 0.5% |

補正しない理由:

- **補正しても「保証」とは書けない**。保証には、標本どうしが互いに入れ替えても同じ性質を持つこと（交換可能性）が要る。ここの標本は同じ月・同じ会社の外れ幅がまとまって入るので、条件を満たさない。
- 標本が 100 件以下のバケットに入るのは、全社の約 1%（46 社）の見積もり（2026-12-24・M-6 の会社数 × テスト月の数）。
- 保存値を途中で変えると、変えた日の前後で比べられなくなる。月ごとの写しにも残る値である。

**2. サイズ三分位の境目を決める月は、R3 とそろえない。** `r1_prime` をそろえれば上と同じ理由で保存値の前後が比べられなくなり、R3 をそろえれば分析画面の値と足切りが変わる。違いは `tests/test_conformal.py` が値で固定している。

**3. `interval_coverage`（決定 2）を「無リーク」と呼ばない。** 較正に使うのは過去の期の残差だけだが、52 週先を予測するモデル（M-3 以外）のテスト月は 3 か月おきなので、直前 3 回分の残差は、そのテスト月の時点ではまだ答えが出ていない。模擬計算では、割合への影響は 0〜0.4 ポイントだった。**予測そのもの（OOF の μ̂）が無リークであることは変わらない**——学習には 12 か月の空白がある（ADR-0014）。
