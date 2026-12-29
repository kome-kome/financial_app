# 潮流調査の台帳

外（論文・運用会社・市場制度）から見つけた改善案が、どうなったかの記録。`/trend-scan`
（[手順](../.claude/skills/trend-scan/SKILL.md)）が最初に読み、最後に書く。
ルールは [ADR-0093](adr/0093-outside-ideas-are-capped-and-pass-probation.md)。

**落とした案も残す**（次の調査で同じ案を検討し直さないため）。ここに置かないもの:

- 作業の中身と進み具合 → GitHub Issues（ここにはリンクだけ）
- モデルになった後の状態（現職・見習い・比較用・退役） → [MODEL_REENTRY.md](MODEL_REENTRY.md)
- 2026-12-27 より前に測った手法 → [ADR の索引](adr/README.md)・[MODELS.md](MODELS.md)（書き写さず、検索で照合する）

`tests/test_docs_sync.py::TestTrendLedger` が書式と、測った本数の上限を照合する。

## 欄の書き方

| 欄 | 書くこと |
|---|---|
| 過去の成績 | `見る`＝過去の期の実現リターンで良し悪しを比べて採否を決める案（枠を 1 本使う）／`見ない`＝それ以外 |
| 状態 | `起票`＝Issue にした（結果待ち）／`採用`／`不採用`＝測って落ちた／`見送り`＝測らずに落とした／`保留`＝条件待ち |
| 出典 | 論文・公式資料の URL。開いて読めなかったものは「検索の要約のみ・本文は未読」と書く |
| 理由と条件 | なぜその状態か。`保留` は、何がどうなったら動かすか |
| 測った日 | 結果を開いた日（`YYYY-MM-DD`）。途中で止めた計測も、結果を見たなら書く。未測定は `—` |

## 案の一覧

| 案 | 領域 | 出典 | 今との違い | 過去の成績 | 状態 | 理由と条件 | 測った日 | Issue・ADR |
|---|---|---|---|---|---|---|---|---|
| 売買を 3 つに分けて毎月 1 つずつ見直す（tranching） | 組み方 | https://www.thinknewfound.com/rebalance-timing-luck ・ https://quantpedia.com/the-tranching-dilemma/ | 成績は始める月をずらした 3 本の平均で測るが、実際の売買は 1 本だけ | 見ない | 保留 | 利用者が見送りと決めた（2026-12-29）。始める月だけで年率の超過が約 12 ポイント動く（ADR-0078）が、分けても平均の成績は上がらず、根拠も米国株だけ。持つ社数は平均 16 → 29 社、売買は年 26 → 78 件に増える。成否は、始める月をずらした 3 本の平均で既に測っている。代わりに、実際の見直しに近いのがどの本かを仮想運用の画面に書いた。最初の 12 か月の判定が出る 2028 年 1 月に、3 本の差を見てもう一度考える | — | [#1612](https://github.com/kome-kome/financial_app/issues/1612) |
| M-2 の本番の予測を乱数の種 5 個の平均にする（seed averaging） | 予測 | https://academic.oup.com/rfs/article/33/5/2223/5758276 | 設定は種 5 個の平均で選ぶが、本番の予測は種 1 個（42） | 見ない | 起票 | 同じ設定でも種だけで rank-IC が 0.178〜0.186 と動く（#984）。出典はニューラルネットの話で、木のモデルの論文は見つからなかった | — | [#1613](https://github.com/kome-kome/financial_app/issues/1613) |
| 設定の違う予測を、1 つ選ばずに平均する（design-choice ensemble） | 予測 | https://robeco.com/en-us/insights/2024/12/better-by-design-why-human-choices-matter-for-return-predictions-via-machine-learning | 今は探索の候補から 1 つを選ぶ | 見る | 保留 | 読み直すと、良いと書いてあるのは手法どうしの平均で、設定の平均ではなかった。上位の候補の差は約 20 期では見分けにくい。#1613 で種の平均が採用になったら見直す | — | — |
| 市場の動きの影響（β）を除いたリターンを当てる | 予測 | https://robeco.com/en-us/insights/2024/12/better-by-design-why-human-choices-matter-for-return-predictions-via-machine-learning | 今は 52 週先のリターンをそのまま当てる | 見る | 見送り | 市場リスクを調整した成績が目的なら良いという話。ここの成功指標は TOPIX との差で、今の弱点のどれに効くかがはっきりしない | — | — |
| 有価証券報告書の文章を大規模言語モデルで数値にする | 予測 | https://peerj.com/articles/cs-3349 （検索の要約のみ・本文は未読） | 今は数字だけを使い、文章は使っていない | 見る | 保留 | 弱点には一番直接効く。ただしモデルが過去の結果を学んでいるので、過去の期で測ると有利に出る。学習の締切より後の期だけで約 20 期たまるか、締切の古い無料のモデルで足りると分かったら見直す | — | — |
| 多くの国のデータで学んだ係数へ寄せる（転移学習） | 予測 | https://research.cbs.dk/en/publications/how-global-is-predictability-the-power-of-financial-transfer-lear/ （検索の要約のみ・本文は未読） | 今は日本株だけで学習する | 見る | 見送り | 多くの国の財務と株価は有料のデータが要る（無料枠の制約に合わない） | — | — |
| 研究開発費と販管費の一部を資産とみなした割安の指標（intangible-adjusted value） | 予測 | https://www.nber.org/papers/w28056 （検索の要約のみ・本文は未読） | 今の PBR は会計の簿価のまま。材料の列（pl_rd_expenses・pl_sga）は既にある | 見る | 保留 | 出典を開けず（403）、日本株での検証も見つからなかった。日本株での検証が見つかるか、論文の公開版を読めたら見直す | — | — |
| 売る線を買う線より緩くして入れ替えを減らす（buy/hold spread） | 組み方 | https://econpapers.repec.org/RePEc:oup:rfinst:v:29:y:2016:i:1:p:104-147. | 今も 1 回に売るのは保有の下位だけ（10 社のうち 2 社） | 見る | 見送り | 同じ役割の仕組みが既にある。減らせる費用も年率 0.20〜0.27 ポイントと小さい（ADR-0069） | — | — |
| 試した数で割り引いて成績を読む（deflated Sharpe・PBO） | 組み方 | https://papers.ssrn.com/abstract=2460551 （検索の要約のみ・本文は未読） | 今は事前登録・Bonferroni・EWC 検定で抑えている | 見ない | 見送り | 過剰適合の見積もりが 1 つ増えるだけで、見分ける力は増えない。設定選びの有利さは #1155 で測ってある | — | — |
| 粗利 ÷ 総資産・F-Score で割安な社をふるう | 組み方 | https://orca.cardiff.ac.uk/id/eprint/189413/1/thesis-1616442.pdf （検索の要約のみ・本文は未読） | ROE・ROA・アクルーアルは既にある。粗利 ÷ 総資産と F-Score は無い | 見る | 見送り | 2000 年以降は効果が消えたという報告がある。粗利は銀行と一部の IFRS の社で空欄で、対象の社が減る（ADR-0066） | — | — |
| 値動きの大きさに合わせて投資額を変える（volatility targeting） | 組み方 | https://econpapers.repec.org/RePEc:eee:jfinec:v:138:y:2020:i:1:p:95-117 | 今は等金額で、投資額は変えない | 見る | 見送り | 103 の戦略で調べ、一貫した改善は無かったという報告。今の弱点にも当たらない | — | — |
| 収益性と割安さの組み合わせを特徴量にする | 市場 | https://sharonyross.com/SharonRoss_CreditDistortionsJapaneseMomentum.pdf （検索の要約のみ・本文は未読） | M-2 は木のモデルなので、ROE と PBR の組み合わせを自分で拾える | 見る | 見送り | M-2 の仕組みと重なる。日本株の上位 10 社・売買コスト込みでの検証も見つからなかった | — | — |
| 自社株買い・総還元の利回りを特徴量にする | 市場 | https://ideas.repec.org/a/eee/pacfin/v10y2002i3p287-305.html （検索の要約のみ・本文は未読） | 今は配当利回りだけ | 見る | 見送り | 日本では発表の後の長い期間で、上回る成績が確かめられないという報告 | — | — |
| 東証の「資本コストや株価を意識した経営」の開示の有無を記録する | 市場 | https://www.jpx.co.jp/equities/follow-up/02.html （検索の要約のみ・本文は未読） | 買う前の確認（3 点）には無い | 見ない | 保留 | 株価への効果は、一時的だったという報告もあり食い違う。一覧の列と、過去の月の版が残っているかを人が画面で確かめたら見直す（残らないなら、毎月保存しないと後から使えない） | — | — |
| 政策保有株の減り方を特徴量にする | 市場 | https://www.saa.or.jp/dc/sale/apps/journal/JournalShowDetail.do?goDownload=&itmNo=41511 （検索の要約のみ・本文は未読） | 今は使っていない | 見る | 見送り | J-Quants の政策保有のデータは無料プランで使えない。有価証券報告書から社名をそろえる手間も大きい | — | — |

## 調査の記録

| 日付 | 領域 | 候補 | 既出・見送り・保留 | 起票 |
|---|---|---|---|---|
| 2026-12-27 | 予測・組み方・市場 | 15 | 見送り 9・保留 4 | 2（[#1612](https://github.com/kome-kome/financial_app/issues/1612)・[#1613](https://github.com/kome-kome/financial_app/issues/1613)） |
