# モデルの状態と再登場の台帳

マクロ指数を使うモデル群（M-系）が、いま売買の判断に使われているか、外れた理由は何か、何が変わったら
測り直してよいかの正本。ルールは [ADR-0083](adr/0083-retired-models-return-through-a-ledger-and-two-gates.md)、
モデルの中身は [MODELS.md](MODELS.md)。

**書くとき**: モデルを退役・降格・見習い・現職にする PR で、同じ PR の中でこの表を直す。`再挑戦の条件` は空にしない。
成績の数字は世代が変わると比べられなくなるので、ここには写さず、根拠の ADR へのリンクに留める。
状態は `現職` / `見習い` / `比較用` / `退役` のどれか（現職の経過措置は理由の欄に書く）。
`tests/test_docs_sync.py::TestModelReentryLedger` がコードと照合する。

## いまの状態

| モデル | 識別子 | 状態 | 理由と根拠 | 再挑戦の条件 |
|---|---|---|---|---|
| M-6 正則化線形 | `macro_enet` | 現職 | 買い候補の 1 本で、売りの鍵 S2 もこのモデルに相乗りする（[ADR-0021](adr/0021-sibling-model-candidate-menu.md)・[0070](adr/0070-search-selects-in-two-stages-for-top-k-buying.md)・[0076](adr/0076-sell-ranking-orders-by-the-sell-quantile-model.md)）。過去の期では、単純な基準線への上積みは未確認（[ADR-0087](adr/0087-models-have-no-confirmed-edge-over-the-simple-baseline.md)） | 降格したら、新しい 4 期がたまった後 |
| M-2 勾配ブースティング | `macro_gbdt` | 現職 | 買い候補の 1 本。**経過措置**——売りの供給者から降ろした（[ADR-0052](adr/0052-m2-stays-for-interpretation-not-supply.md)）後、復帰の手続きを経ずに買いへ使われている（[ADR-0083](adr/0083-retired-models-return-through-a-ledger-and-two-gates.md) 決定 7）。過去の期では、単純な基準線への上積みは未確認（[ADR-0087](adr/0087-models-have-no-confirmed-edge-over-the-simple-baseline.md)） | 降格したら、新しい 4 期がたまった後 |
| M-1 線形回帰 | `macro_risk_return` | 比較用 | 買っていない（[ADR-0070](adr/0070-search-selects-in-two-stages-for-top-k-buying.md)）。売りの出所としても M-6 を上回らなかった（[0071](adr/0071-sell-ranking-keeps-only-the-measured-best.md)） | 説明変数か前処理の既定を変えたとき（`PREPROCESS_VERSION` が上がる、マクロ・交差項の既定が変わるなど） |
| M-3 ベイズ状態空間 | `macro_dlm` | 比較用 | 順位の当たり方が弱く、探索を続けるかも検討中（[#1374](https://github.com/kome-kome/financial_app/issues/1374)） | 月次の探索で選ばれた設定の上位 10 社超過が、4 か月続けて正になったとき |
| M-7 時系列 Transformer | `macro_transformer` | 比較用 | 現職 2 本と差が無く、値動きの系列の上乗せも無かった（[ADR-0079](adr/0079-transformer-sequence-model-joins-as-comparison.md)） | 答えの出た OOF の期が 2026-11-30 の計測から 4 期増えたとき |
| M-4 スタッキング | `macro_ensemble` | 退役 | 統合しても M-6 単体を上回らず、計算は基底 3 本分かかる（[ADR-0015](adr/0015-m4-ensemble-stacking.md)・[0044](adr/0044-retire-underperforming-models-by-hiding.md)） | 基底の構成が変わったとき（現職との順位相関が 0.7 未満の見習い・現職が加わるなど） |
| M-5 ランク学習 | `macro_gbdt_rank` | 退役 | M-2 に劣後した（[ADR-0017](adr/0017-m5-learning-to-rank.md)・[0044](adr/0044-retire-underperforming-models-by-hiding.md)） | early_stopping の非対称（[MODELS.md](MODELS.md) §14.4）を直した後。2026-12-25 に直せるようにした（[#1582](https://github.com/kome-kome/financial_app/issues/1582)）ので、[#1581](https://github.com/kome-kome/financial_app/issues/1581) の成績表で 1 回だけ測り、その結果でこの欄を書き直す |

売り専用の予測 S2（`sell_quantile_scores`）は M-6 と同じ学習の中で作る売りの鍵で、モデルの席には数えない。
入れ替えるときは ADR-0076 の手続きに従う。

**現職の点検**: 毎月写した予測を使い、年 1 回、現職の 1 本ずつを単純な基準線と比べる（最初は 2028 年 12 月・規則は
[`prereg/incumbent-check.md`](prereg/incumbent-check.md)・[ADR-0086](adr/0086-incumbents-are-checked-yearly-against-the-simple-baseline.md)）。
2 年続けて下回ったら、比較用へ戻すかを決める Issue を立てる。M-2 の「経過措置」の注記は、最初に上回った年に外す。

**評価の物差しが変わったとき**: 関門に使う指標・越える相手・検定が変わったら、全モデルを 1 回だけ、同じ社・同じ期で並べ直す
（成績表・[ADR-0092](adr/0092-a-new-yardstick-reopens-every-model-once.md)）。状態は変えず、線を越えたモデルの「再挑戦の条件」に
「再挑戦してよい」と書く。挑戦の回数には数えない。最初の 1 回は [`prereg/model-scoreboard.md`](prereg/model-scoreboard.md)
（#1581・2026-12-25 時点で未計測）。

## 探索枠で落ちた候補

プラグインになっていない候補（`plugins/model_candidates.py`）。状態はすべて退役と同じ扱いで、戻すときは
関門 1 から始める。2026-07-26 の実測（[ADR-0021](adr/0021-sibling-model-candidate-menu.md)）が根拠。

| 候補 | 落ちた理由 | 再挑戦の条件 |
|---|---|---|
| `fama_macbeth_ridge` | 多重比較の補正で不通過 | 今の世代のパネルで新しい 4 期がたまっている（満たしている。年 2 本の枠を使うかは人が決める） |
| `extratrees` | 有意差なし | 同上 |
| `regime_linear` | 有意差なし。計算も突出して重い | 局面の分け方を VIX 中央値以外へ変える根拠ができたとき |
| `lightgbm` / `catboost` | 補正で不通過。M-2 との実装差は誤差の範囲 | M-2 が降格して、木モデルの席を見直すとき |
| `fama_macbeth` | 有意に劣位（第 1 段階の断面 OLS が壊れる） | 再挑戦しない（`fama_macbeth_ridge` が直した版） |

## 挑戦の履歴

負けた挑戦・途中で止めた挑戦も残す（ADR-0083 決定 3）。

| 日付 | モデル | きっかけ | 関門 | 事前登録 | 結果 |
|---|---|---|---|---|---|
| — | — | — | — | — | まだ無い（ルールの発効は 2026-12-12） |
