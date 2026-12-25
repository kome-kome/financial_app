"""モメンタム特徴量（`use_momentum`）を既定 ON にすべきかの OOF 実測（昇格ゲート）。

`use_momentum` は 2026-06-20 に既定 OFF で導入された。理由は2つある:

  (a) **データ制約**: 52週先リターン（未来が必要）と 12ヶ月モメンタム（過去が必要）を同時に
      要求すると、週次株価が約2年分しかない環境では両条件を満たす月が約1ヶ月の薄帯へ収縮し、
      walk-forward CV が 0 fold になった（MODELS.md §9.8-4）。
  (b) **保守ゲート**: `px_*` / `monotone` / `sector` と同じく「既定 OFF で入れ、OOF の ON/OFF
      実測で有効性を示してから既定化」する慣行（ADR-0019）。

(a) は #198 の Yahoo バックフィルで解けている（2026-08-31 実測: `stock_price_weekly` は
2019-07-29〜・1,306,610 行・4,024 社。104週以上の履歴を持つ社が 3,686＝92%）。一方 (b) は
**未消化**で、ON/OFF の実測は一度も取られていない——ADR-0021（M-6 昇格）も ADR-0022（既定
mu_source を M-6 へ）も、実測条件はすべて `use_momentum=False` だった。本スクリプトはその
欠けている実測を埋める。

判定対象は「特徴量セットにモメンタムを**足すか否か**」であってモデルの優劣ではない。よって
同一モデル・同一 fold・同一パネル入力のまま `build_snapshots` へ渡す `use_momentum` だけを
差し替えた2条件を比較する（`scripts/macro_feature_bakeoff.py` と同型。あちらが差し替えるのは
`macro_names`）。

    off … use_momentum=False（現行既定・M-2/M-6 の本番構成）
    on  … use_momentum=True, momentum_window=12（12-1 モメンタム・Jegadeesh-Titman 1993）

**母集団が動く点が macro_feature_bakeoff との決定的な違い**（本スクリプト固有の設計）:
マクロ系列の追加は M-2/M-6 が `macro_nan_ok=True` なので母集団を動かさないが、モメンタムは
`macro_snapshots._build_snapshots_impl` の `if mom is None: continue` が**行ごと落とす**ため、
ON では履歴不足の社・月が母集団から消える。さらに `min_coverage` の充足率が `c/n → (c+1)/(n+1)`
へ変わって ON 側がわずかに緩くなるので、**厳密な部分集合ですらない**。母集団差を交絡させたまま
測ると「モメンタムの効果」と「母集団が変わった効果」が分離できない（#454 の列順交絡と同型）。
そこで:

  1. 両条件のパネル規模（月数 / サンプル数 / 社数 / 特徴量数）を必ず出す
  2. **主判定は共通 (ym, ec) 域へ制限した OOF**（ADR-0015 の base-on-common と同じ発想）
  3. 生母集団のままの値も併記する（本番の運用形に対応するため）

測る手続きは書き直さない（ADR-0041 の教訓＝書き直すと本番と別物を測る）。walk-forward →
`oof_backtest` は `scripts/candidate_bakeoff.run_one`、有意差は `model_stats.
paired_ic_significance`（ADR-0018 の定常ブートストラップ）、(ym,ec) 突合は
`plugins.macro_ensemble._align` をそのまま使う。

昇格ゲート（#372 / ADR-0023 と同じ作法）:
  検定数 = 2モデル（M-2 / M-6） × 2指標（買い側 rank-IC / 売り側 short_side_spread）= 4
  → Bonferroni 補正 α = 0.05 / 4 = 0.0125。共通域の判定でどれか1つでも補正後 α を下回る
  **改善**があれば既定 ON、なければ選択肢のまま（棄却を ADR へ記録する）。
  買い側だけで決めない理由は ADR-0022 の確定知見（買い側 rank-IC の順位と売り側 spread の
  順位は一致しない）。

データは `scripts/_cache.py` 経由のローカル pickle を使う。**モメンタムは過去履歴を読む特徴量
なので、週次株価キャッシュが旧世代だと ON 条件だけが不当に不利になり判定そのものが壊れる**
（#456 と同型。mtime は当てにならない）。起点日・行数・社数を実行時に必ず印字する。

実行例（`-m` 必須・[[feedback_scripts_dir_needs_module_invocation]]）:
    python -m scripts.momentum_gate --smoke                    # 5社に1社へ間引いた経路確認
    python -m scripts.momentum_gate                            # フル実測
    python -m scripts.momentum_gate --models elasticnet        # M-6 だけ
    python -m scripts.momentum_gate --json scripts/.cache/momentum_gate.json

## 窓モード（`--windows`・#592）

上の昇格ゲートは **ON/OFF の2条件**で、窓は 12 に固定している（同時に振ると「窓を選んだこと」
自体が過剰適合になるため）。ところが**その窓選びは `tuning_search_space` の探索へ丸投げされ、
そちらには共通域制限が無い**。実際 M-1 の leaderboard は

    mw=18 → 13 fold → 0.3003 ／ mw=12 → 15 fold → 0.2846 ／ mw=6 → 17 fold → 0.2817
    ／ モメンタム無し → 19 fold → 0.2605

と、**窓が長い＝母集団が縮む＝スコアが高い**が完全に単調で、窓の効果と母集団が縮む効果が
分離できていない（`n_oof_samples` と `n_periods` の Spearman が完全一致）。`--windows` は
その分離を**この昇格ゲートと同じ手続き**（共通月 → 共通 (ym,ec) 域）で行うためのモードである:

    python -m scripts.momentum_gate --models risk_return --windows 3,6,12,18,24 --smoke
    python -m scripts.momentum_gate --models risk_return,xgb_m2 --windows 6,12,18

窓モードは既定の判定に一切影響しない（`--windows` 未指定なら条件も alpha も従来どおり）。
alpha は検定数から導出するので、窓を5本振れば 1/5 に締まる。

**`--smoke` の共通域の数値は読んではいけない**（経路確認専用）。`_thin` は各月の先頭から
stride 刻みで**並び順**に選ぶため、母集団が条件ごとに1社ずれるだけで選ばれる銘柄が総入れ替えに
なる。実測（2026-09-04・M-1）では各条件が互いに 97% 重なっているのに 6条件の交差が **483件**
＝7% しか残らなかった（97% を5回掛ければ 86% のはずで桁が合わない）。stride=1 では
**32,438件＝97.4%** が残り、期待どおりになる。**間引きは条件間の突合と両立しない。**

## マクロ軸モード（`--macro`・#604）

窓モードと同じ懸念が `use_macro` にもあった。M-1 は `build_snapshots` を
`macro_nan_ok=False`（strict）で呼ぶので、構造上は**マクロ特徴量を持つ条件のほうが母集団が
縮みうる**——`macro_risk_return.execute` の `macro_names = list(macro_features) if use_macro
else []` により、OFF ではマクロ特徴量が0個になり「1つでも欠損したら断面を破棄」の条件が
成立しない。**ただし実測では2回とも1行も動かなかった**（実データのマクロ系列は全期間
揃っていて破棄が一度も発火しない・ADR-0050）。構造から母集団効果を推論せず測る、の実例。

    python -m scripts.momentum_gate --macro                       # M-1 のマクロ ON/OFF
    python -m scripts.momentum_gate --macro --models risk_return  # 同上（明示）

**既定で測るのは M-1 だけ**（`MACRO_MODELS`）。M-2/M-6 は `macro_nan_ok=True` で欠損を nan として
保持するため母集団はほとんど動かない見込みで、`tuning_search_space()` でも `use_macro` を
探索していない（既定固定）。**だが母集団が動かないことは成績を測らない理由にならない**（#809）。
M-6 は下の「M-6 を測るとき」の形で別に回す。M-1 の `use_macro` も **#615 で探索軸から外れ、`base_params` で
False に固定された**（効果を測り終えたため）。**つまりこの軸の ON/OFF を決めるのは、もはや
探索ではなくこのゲートである。** `macro_names_for` が本番の `use_macro` の既定を読まないのは
そのため——読むと既定 OFF の日に ON 側まで空になり、両側が同じものになる。

**M-1 の基準は「マクロ無し」側**（`MACRO_BASE_COND`）。窓モードで基準をモメンタム無しに置いたのと
同じ理由で、母集団が広い側を分母にする。縮む側を分母にすると母集団効果が「改善」として
符号ごと出る。#615 で M-1 の本番も「マクロ無し」になったので、分母は本番の構成とも一致する。

### M-6 を測るとき（#809）

    python -m scripts.momentum_gate --macro --models elasticnet

M-6 は交互作用を持たないので、マクロ値（同じ月なら全社で同じ値）は予測に「全社に同じ値を足す
定数」として入るだけで、月内の順位を直接は動かせない——M-1 で #615 が確かめた機構と同じ。
ところが ADR-0021 の昇格も CONTEXT.md の勝因の記述も、マクロ込みの構成でしか測っていない。

**分母は各モデルの本番の構成**（`macro_base_cond`・画面プラグインの `use_macro` 既定から導出）。
M-1 は `nomacro`（上と同じ）、M-6 は **`macro`**。分母が違うモデルは同時に指定すると止まるので、
M-6 は `--models elasticnet` で単独で回す。対比較のブートストラップは向きについて対称なので、
p は分母の選び方に依存しない（変わるのは差の符号と判定文だけ）。出力先は
`momentum_gate_macro_elasticnet.json`（M-1 の結果を上書きしない）。

**M-6 のパネルは M-2 の設定（`macro_gbdt`）で作る**（`MODEL_SPECS`）。系列の顔ぶれ・財務列・
充足率下限・px_* が M-6 自身の既定とずれたら黙って別物を測るので、`panel_config_mismatches` が
読み込みの前に止める。母集団が動かないとは構造から推論せず、共通域の段で条件ごとに落ちた行数を出す。

**`--windows` と `--macro` は同時に指定できない。** 母集団を動かす軸を2つ同時に振ると、
共通域へ制限してもどちらの効果かが分離できない——それは #592/#604 が指摘している当のもので、
測る側で再現しては意味がない。

**このモードは「マクロを外せ」と言うためのものではない。** M-1 はマクロ×リスク-リターンで、
マクロを外したらモデルの前提そのものが消える（モメンタム2軸のように探索空間から落とす
選択肢が無い）。出すのは母集団を揃えても差が残るかどうかだけである。

## 交互作用モードと列数モード（`--interactions`・`--max-features`・#615）

どちらも、測る意味があるのは **M-1 だけ**（交差項を作るのも、BIC で列を選ぶのも M-1 だけ。既定のモデルも
M-1）。マクロ列を入れると、M-1 ではマクロそのものの列と「財務 × マクロ」の交差項が同時に増え、BIC が選ぶ
列数の上限にも当たる。マクロを入れて悪化したとき、どれが原因かを分けるためのモード。モメンタムは OFF、
マクロは ON に固定する（マクロを切ると交差項も消える）。

    python -m scripts.momentum_gate --interactions
    python -m scripts.momentum_gate --max-features 5,10,20,30,40

`--interactions` は、交差項を作らない `nointer`（分母）と作る `inter` を比べる。`--max-features` は、交差項を
作ったまま、選ぶ列数の上限だけを振る（条件名は `mf20` など）。分母は本番の上限で、振った値の中に本番の上限が
無ければ、いちばん小さい値になる（`base_of`）。

## 行の基準モード（`--fin-rows`・#424 子3）

最新業績を「直近12か月（TTM）」の行として学習パネルへ入れるか（`plugins.macro_snapshots.
use_fin_rows`）の昇格ゲート。ADR-0051 決定9 の形そのもので、切替の両側を共通 (ym, ec) 域で比べる:

    annual   … 通期の行だけ（`financial_metrics`・本番の既定）＝基準
    with_ttm … 通期＋TTM 行（`financial_metrics_with_ttm`）

    python -m scripts.momentum_gate --fin-rows                    # M-2 / M-6（4検定・alpha 0.0125）
    python -m scripts.momentum_gate --fin-rows --models risk_return  # M-1 の参考値（別に回す）

**対象は M-2 / M-6**（`FIN_ROWS_MODELS`）。M-1 は strict でパネルを共有できないので、決定9 は
「別に参考値」としている。混ぜると検定数が変わり、昇格の alpha が決定9 と食い違う。

**基準は `annual`**（本番の構成）。**TTM は母集団を動かす**（2026-09-18 実測・M-2 パネル
stride=1: 通期のみ 95,254 → 通期＋TTM 85,533・共通 85,012・うち特徴量が変わる行 23,410）。
TTM 行は成長率などの欠けが通期より多く（前年の TTM が無い年は成長率を作らない）、M-2/M-6 は
財務列が1つでも欠けた行を**通期の行へ戻さず行ごと落とす**（`_build_snapshots_impl`）。だから
主判定は共通域で読み、raw の水準は「縮む側は有利に見える」（ADR-0045）に当たる前提で読む。

**このモードでは財務をキャッシュせずに読む。** `_load_financials` の pickle はキーが形状だけで
世代を持たないので、片方だけが古い世代だと差に「データの鮮度の差」が混ざる。同じ実行で両方を
読めば構造的に揃う（ローカルの正本からなので数秒で読める）。

**黙って同じものを比べる形を2段で止める。** どちらもエラーの出ない壊れ方で、放っておくと
「差なし」という結論だけが残る:

  1. TTM 行が0件（夜間の再構築の失敗など）→ `ttm_row_count` が 0 以下で停止
  2. TTM 行はあるのに断面へ1行も届かない（as-of の選び方の変化など）→ `count_changed_rows` が 0 で停止

判定文は他の軸と同じく中立（`FIN ROWS AXIS`）。**既定を切り替えるかは実測を見て人が決め、
ADR-0051 に記録する**（決定9「既定を切り替えるのはゲートを通ってから」）。

## 空欄のある TTM 行を通期の行へ戻すモード（`--fin-rows-fallback`・#1530）

`--fin-rows` の TTM 側は、TTM 行に空欄がある月にその社を行ごと落とすので、学習の行が約 10% 減る（2026-12-16・
ADR-0051）。このモードは空欄のある TTM 行をパネルを組む前に除き、その月は直前の通期の行を使う:

    annual       … 通期の行だけ（本番の既定）＝基準
    ttm_fallback … 通期＋財務特徴量が全部そろった TTM 行だけ

    python -m scripts.momentum_gate --fin-rows-fallback --prereg docs/prereg/ttm-fallback.md --prereg-sha <凍結値>

**行を選ぶ関数（`_find_applicable_fin`）は変えない。** 候補から除けば、同じ関数がそのまま直前の通期の行を返す。
M-6 の規模の中立化の時価総額も同じ関数で行を選ぶが、読むのは埋める前の財務（`fins`）なので、**除く行は1回だけ決めて
（`incomplete_ttm_keys`）特徴量の財務と時価総額の財務の両方から除く**——片方だけだと、同じ社の同じ月で特徴量は通期・
時価総額は TTM の決算になり、例外は出ない。空欄の判定は 0 埋め・E/P への差し替えの後で行う（前に見ると、埋まるはずの
行まで除く）。通期の行は1行も除かないので、`ttm_fallback` のパネルは `annual` の行を必ず全部含む。欠けていたら止める
（`lost_base_rows`・間引いた回は照合しない）。止まる条件（TTM 行が0行・特徴量が1行も変わらない）は `--fin-rows` と同じ。
M-2 と M-6 は必ず両方測る。**採否は事前登録の規則（`ttm_fallback_decision`・EWC・ADR-0084）で読み**、下の検定の表と
verdict の行は他のモードと同じ形の参考。日中キューの名前は `gate:ttm-fallback`（2026-12-23 に測り、据え置き・#1531）。

## 目的変数の月平均除去モード（`--demean-target`・#615）

M-1 の目的変数は市場平均を引かない素の52週先対数リターンで、BIC（二乗誤差）は全銘柄に共通する
時系列の変動（相場全体の上げ下げ）を説明するマクロ列を選ぶ。一方で評価は月内の順位である。
**学習で最適化しているものと評価しているものがずれている**という見立て（ADR-0050 の 2026-09-18
追記・未実測）を、目的変数だけを差し替えた2条件で測る:

    raw    … 素の目的変数（本番の構成）＝基準
    demean … 各月の全銘柄の算術平均を引いた目的変数

    python -m scripts.momentum_gate --demean-target               # M-1（2検定・alpha 0.025）

**変換は `_thin` の後・BIC 選択の前に掛ける**（`_build`）。選択と学習の両方に効かせないと、
「選ばれる列が変わるか」を測れない。算術平均にするのは、二乗誤差を「月の間」と「月の中」の成分に
分けたとき前者をちょうど消すのが算術平均だから（見立てそのものを測る形）。

**評価側の y は素へ戻さない。** 判定の3指標（rank-IC＝月ごとの Spearman・long_short＝top−bottom・
short_side＝期内全体平均−bottom）はどれも月の中で完結するので、y を月ごとに一定値ずらしても
値は変わらない（`test_momentum_gate_axes.py` が縛る）。変わるのは `bottom_q_return` /
`quantile_returns` の水準だけで、demean 側では「月平均からの超過」になる。

**この軸は行を1行も落とさない**（母集団は同一）。基準は本番の構成（`raw`）。**変換が断面に
届いたかを CV の前に確かめる**——raw 側の月平均が全部0（変換しても何も変わらない）か、
demean 側の月平均が0になっていなければ停止する。どちらも「差なし」だけが残る壊れ方である。

**このモードも既定を動かさない。** 本番の M-1 は素の目的変数のままで、採るなら ADR-0050 の
2026-09-19 追記に並べた変更（パラメータ契約・CV キャッシュのキー・画面の μ の意味）が要る。

## リスク軸モード（`--risk-axis`・#709）

ここまでの6モードは**すべて μ̂ の順位だけを測ってきた**。ところが M-1 が画面へ出すのは
`U = μ − λR` の並びで、R は測定の外にあった。#615 でマクロ特徴量は「どの入れ方をしても月内の
順位を改善しない」と確定したが、その機構（マクロ系列は月末の週の値なので同じ月の全銘柄でほぼ
同一＝月内の順位を直接は動かせない）は**リスク軸には当たらない**——`r_macro = √(βᵀΣ_macroβ)`
の β は per-stock で、同じ月でも銘柄ごとに値が変わる。マクロが効く余地は μ 側ではなく R 側に
残っている、というのがこのモードの問い。

    python -m scripts.momentum_gate --risk-axis --risk-scale raw          # M-1 の3条件（日中枠 gate:risk-axis）
    python -m scripts.momentum_gate --risk-axis --risk-scale raw --smoke  # 経路確認（数値は読まない）

    mu_only … リスクを引かない（ここまでの6モードが測ってきたもの）
    r2      … U = μ − λ·R2（実現ボラ）。**M-1 の画面の既定＝比較の分母**
    r_macro … U = μ − λ·R_macro（√(βᵀΣ_macroβ)）

**R はパネルの構築に入らない。** 学習には一切関わらず、CV が出した μ̂ の順位を作り直すときに
だけ使う。よって3条件は `Cond` が同一で、パネルと CV を1回に畳む（`built` / `ran` / `cran`）
——**μ̂ をビット単位で一致させるため**で、速さは副産物。別々に回すと一致する保証が無い。

**パネルの `use_macro` は画面の既定から取る**（`production_use_macro`・#815）。M-1 は #615 で
OFF になったが、9/21〜10/07 は `Cond` の既定（ON）のままで、画面とは別のマクロ込みの M-1
（BIC が選ぶ列は画面の3列に対し20列）を測っていた（ADR-0050 の 2026-10-07 追記）。

**R の尺度は `--risk-scale` で選ぶ。** 既定の `z` は R を月内で z-score 標準化してから λ を掛ける
（9/21 の決定3）。`r2`（年率ボラ）と `r_macro`（√(βᵀΣβ)）はスケールが違うので、同じ強さで引いたときの
軸の質を比べるにはこちらが要る。ただし z の λ=1.0 は画面の λ≈1/sd(R)（M-1 の今買える社で R2 4.6・
R_macro 7.9）に当たり、**画面の並びを測らない**。日中枠のリスク軸ジョブは M-1 も含めて全て `raw`
（#815・ADR-0050 の 2026-10-07 追記）——画面と同じ生の R に λ を掛け、結果をスライダーの値へそのまま
結び付ける。`--lambdas` を付けなければ λ は画面の既定から導出され、条件名は上の3つのまま。raw の
`r_macro` 対 `r2` は「同じ強さで引いた軸の質の差」ではなく「画面の横軸を切り替えたときの並びの差」になる。

**`r_macro` は時点再現できない（既知の限界）。** `macro_beta_loadings` に時点列が無く、run は
2026-07 以降の数本しかないので、評価する全ての月に「その月より後のデータで推定した β」を
当てることになる。#709 はこれを**未来情報を与えた場合の上限**として測ると決めた——ここで
負ければ「採用しない」と結論でき、勝っても既定を変える根拠にはならない。副作用として
`r_macro` は銘柄ごとの定数になるため、この軸は「マクロか実現ボラか」と「静的か動的か」を
同時に動かす。分離には4つ目の条件（`r2` を銘柄ごとの定数に固定したもの）が要る。

**R が全軸で取れる行へ揃えるのは共通域を取る段**（`risk_common_keys`）。変換の後で落とすと
`r_macro` を持たない銘柄がその条件からだけ消え、母集団が条件間でずれる（ADR-0045）。

素のリターンとの順位相関だけでは**リスクを下げた効果が罰として出る**ので、U の分位ごとの
月次リターンの平均・ボラ・シャープを併記する（`quantile_risk_profile`）。**判定の主指標は
他モードと同じ `rank_ic`** で、リスク調整後は参考値。

### M-6 を測るとき（#808）

    python -m scripts.momentum_gate --risk-axis --models elasticnet --lambdas 0.1,0.3,1.0 --risk-scale raw

    mu_only     … μ̂ だけの並び。**M-6 の本番（λ=0）＝分母**
    r2@0.1 …    … U = μ̂ − λ·R2（生の実現ボラ）。λ は画面のスライダーと同じ値
    r_macro@0.1 … U = μ̂ − λ·R_macro

**λ と分母は画面プラグインの既定から取る**（`RISK_LAMBDA_PLUGIN`）。`MODEL_SPECS` の設定元から
取っていた間は、M-6 を M-2 の既定 λ=1.0 で黙って測る形だった。M-6 の既定 λ は 0 なので
`--lambdas` 無しでは止まる（λ=0 の並びは `mu_only` と同一で、差が構造的にゼロになる）。
分母は M-1 が `r2`・M-6 が `mu_only` と違うので、**両方を同時に指定すると止まる**。

**`--risk-scale raw` は画面と同じ生の R に λ を掛ける。** z-score の λ=1.0 は画面の λ≈1/sd(R)
（M-6 の R2 で約 4.7）に当たり、結果をスライダーの既定に結び付けられない。代わりに r2 と
r_macro を同じ λ で比べる意味は無くなる（どちらも分母と比べるだけ）。M-1 の事前登録（9/21 の
z-score）も、本番の解像度で走る前に #815 で raw へ置き換えた（条件・分母・検定数はそのまま）。

### M-2 を測るとき（#814）

    python -m scripts.momentum_gate --risk-axis --models xgb_m2 --lambdas 0.1,0.3,1.0 --risk-scale raw

M-2 の画面の既定は λ=1.0 × R_macro なので、`risk_base_cond` が分母を **`r_macro@1.0`** と導出する
（M-1 の `r2`・M-6 の `mu_only` のどちらとも違う＝単独で回す）。μ̂ は M-6 と同じく fold ごとの
OOF 予測で、画面の `mu_raw`（全データで学び直した最終モデル）とは単位が同じで散らばりの保証は無い
（ADR-0050 の 2026-10-05・その2 追記）。

### 分母を上書きするとき（#816）

    python -m scripts.momentum_gate --risk-axis --models xgb_m2 --lambdas 1.0 --risk-scale raw --risk-base mu_only

分母は既定では画面の既定の並びだが、「既定に勝った候補が μ̂ だけの並びに負けないか」のように
**既定ではない並びを基準に測りたい**ときは `--risk-base <条件名>` で上書きする（`resolve_risk_base`）。
条件に無い名前は止まる。判定行は「production」ではなく「base ordering」と書き、画面の既定の並びを
併記する。出力先には `_base-<分母>` が付き、既定を分母にした run の JSON を上書きしない。

## 財務の空欄モード（`--fin-nan`・#938/#916）

M-2 / M-6 で、財務特徴量が空欄の行を捨てずに NaN で学習へ通すか（`build_snapshots(fin_nan_ok=)`）を測る。
本番は、既定の財務特徴量（`plugins.macro_snapshots.M2_M6_DEFAULT_FIN_FEATURES`）のどれかが空欄の行を丸ごと外す。
既定が `FIN_BASE_OPTIONS` の 25 列すべてだった 2026-10-13（#1145 で 6 列を外す前）の実測で通期の 65% がそうで、
主因は #900 の IFRS・US-GAAP の営業利益ではなく JGAAP の `rd_intensity` の空欄だった:

    drop … 財務が1つでも空欄の行を捨てる（本番の構成）＝基準
    nan  … 空欄を NaN で通す（M-2 は XGBoost が分岐で扱い、M-6 は fold 内の列平均で補完する）

    python -m scripts.momentum_gate --fin-nan                     # M-2 / M-6（4検定・alpha 0.0125）
    python -m scripts.momentum_gate --fin-nan --models xgb_m2     # M-2 だけ（2検定・alpha 0.025）

**共通域で測れるものが限られる。** `drop` 側で残る行は `nan` 側でも同じ値で残るので、`drop` 側の
パネルは `nan` 側に含まれ、共通域はほぼ `drop` 側の域になる。ここで読めるのは「空欄のある行を学習に
足すと、財務が揃った社の予測がどう変わるか」だけで、**空欄のある社にも予測が出る、という本来の狙いは
共通域の外の水準（raw）と、会計基準ごとの rank-IC でしか読めない**。判定行の見出しにもこれを書く。

そのため最後に**群ごとの内訳**を出す（#916・`blank_group_breakdown`）。各条件の OOF（自分の母集団）を
「どの列が空欄か」（`FIN_BLANK_GROUPS`）と会計基準で群に分け、群の中の rank-IC と、全体の順位の中で群を
実際より上に置いているか（placement bias）を並べる。**群は検定しない**（条件をまたいだ検定はできず、
採否は人が水準を読んで決める）。会計基準は `financial_records` から (edinet_code, period_end) で引く。

内訳は群ごとの平均しか残さないので、**行ごとの OOF を JSON の隣の `<出力名>_oof.csv` に残す**（#951・
既定は `momentum_gate_fin_nan_oof.csv`）。列は `cond, model, ym, edinet_code, yhat, y, standard,
blank_groups`（`OOF_CSV_COLUMNS`）で、`standard` は会計基準、`blank_groups` は内訳の群のラベルを `;` で
つないだもの。内訳と同じ OOF（各条件の自分の母集団）で、共通月で走らせ直した判定用の OOF ではない。
この CSV だけから内訳を計算し直せるので、規模や業種を揃えた読み直しは DB との突き合わせで済む。

**M-1 には効かせない**（交差項の OLS に NaN が入ると壊れる）。M-2 と M-6 は同じ gbdt のパネルを
共有するので、本番で「M-2 だけ」に効かせると共有が壊れる（`macro_ensemble._BUILD_KEYS`）——採るなら
共有の扱いも #916 で決める。CV の前に `nan` 側のサンプル数が `drop` 側より多いことを確かめ、
増えていなければ止める（`fin_nan_reach_problems`）。日中キューの名前は `gate:fin-nan`。

## D/E の業種除外モード（`--de-exclude`・#940/#927）

証券業・その他金融業（リース・信販など）は借入が事業の資金そのもので、#926 で D/E の分子を有利子負債へ
広げると D/E が大きく出る。この 2 業種を M-2 / M-6 の D/E の比較から外すかを測る:

    keep    … 2業種の D/E を残す（本番の構成）＝基準
    exclude … 2業種の D/E を空欄にする（業種名の正本は `database.DE_RATIO_EXCLUSION_CANDIDATES`）

    python -m scripts.momentum_gate --de-exclude                  # M-2 / M-6（4検定・alpha 0.0125）

**VIEW は変えず、読み込んだ財務の行だけを差し替える**（`null_de_ratio`）。M-2 / M-6 は生の `de_ratio` だけを
使い、他の会社の値に波及しないので、本番の VIEW の業種の条件を広げたときと同じになる。factor premia は
`z_de_ratio` を年度ごとに標準化し直す必要があるので、別の道具（#941）で測る。

**母集団が縮む。** M-2 / M-6 の既定の財務特徴量は `de_ratio` を含むので、空欄にすると財務の空欄の行を落とす
本番の規則でその社が丸ごと外れる。主判定は共通域で読み、raw は「縮む側は有利に見える」（ADR-0045）に当たる
前提で読む。#916 で財務の空欄を NaN で通す（`fin_nan_ok`）と決めた後は、社は落ちず NaN として残る＝結果が
変わるので、どちらの規則の下で測ったかを記録に残す。CV の前に、空欄にした行が0より多く、`exclude` 側の
サンプル数が `keep` 側より少ないことを確かめる（`de_exclude_reach_problems`）。日中キューの名前は
`gate:de-exclude`。**#926 のマージ後に測る**（新しい定義の D/E でないと測る意味がない）。

## 空欄を 0 で埋めるモード（`--fin-fill`・#950）

財務の空欄のうち、書類の実物で「無い」と確かめたものだけを 0 で埋める（`fill`）か、空欄の行を捨てる（`drop`）
かを比べる。**#983 で本番の M-2 / M-6 が埋める側になった**ので、分母は `fill`（`plugins.macro_snapshots.FIN_FILL`
から取る）で、差は「埋めるのをやめたら」の向きに読む。無配の社は 1 株配当を「−」で載せ、R&D の無い社は
「研究開発活動 該当事項はありません」と書く（2026-10-15 に 8 社ずつ確認・#950 のコメント）。埋めるのは
`rd_intensity`（`pl_rd_expenses` が空欄で売上 > 0）と `div_yield`（`dps` が空欄か 0 で株価 > 0）だけで、**株価が
空欄の行は埋めない**（赤字・無配と関係の無い欠けで、0 にすると別の意味になる）。差し替えは読み込んだ財務の行の
写しだけで、VIEW は変えない（`fill_fin_blanks`・判定の生の値は `load_fill_sources` が引く。どちらも
本番の `plugins.macro_snapshots` から import する）。`drop` 側は `fill` 側に含まれるので、共通域で測れるのは
「埋めた行を学習に足すと財務が揃った社の予測がどう変わるか」で、広がった社の効果は raw で読む（`--fin-nan` と
同じ形）。埋めた行が0、または `fill` 側のサンプルが `drop` 側より多くないときは CV の前に止める
（`fin_fill_reach_problems`）。日中キューの名前は `gate:fin-fill`。PER → 益利回りの置き換えは別のモード
（`--earnings-yield`・下）。

## PER → 益利回りのモード（`--earnings-yield`・#1082・親 #950）

特徴量の `per` の列を、`financial_metrics.earnings_yield`（`(pl_eps ÷ stock_price) ÷ F`・per と同じ分割補正係数 F・
赤字の行にも値が入る）に差し替えた `ep`（#950 で本番になった＝分母・`plugins.macro_snapshots.FIN_EARNINGS_YIELD`
から取る）と、差し替えない `per` を比べる。列の名前は `per` のままで、値の向きは逆（大きいほど割安）。E/P の無い行は
`per` も空欄にする（2 つの量を混ぜない・`swap_per_for_earnings_yield`）。読み込みは本番の
`plugins.macro_snapshots.load_earnings_yields`（`_FinRow` に列を足さない）。`per` 側は `ep` 側に
ほぼ含まれるので、共通域で測れるのは「赤字の行を学習に足すと、per のある社の予測がどう変わるか」で、広がった
赤字の社は raw で読む。M-1 には渡さない（`fin_source_key`）。差し替えても per の空欄が1行も埋まらなければ CV の前に
止まる。日中キューの名前は `gate:earnings-yield`。

## 株式移転の前身モード（`--fin-succession`・#1465）

単独の株式移転で新しい EDINET コードになった社は、新会社の最初の通期で VIEW の前年比（`rev_growth`・`eps_growth`・
`delta_roe`）が空欄になり、M-2 / M-6 から 1〜2 年外れる。台帳（`succession_ledger.SUCCESSIONS`）の新会社だけ、その
空欄を前身の最後の通期と比べた値で埋め、準備会社の通期（`SHELL_ROWS`）を外す `linked`（#1465 で本番になった＝分母・
`plugins.macro_snapshots.FIN_SUCCESSION` から取る）と、空欄のまま捨てる `split` を比べる。埋める純関数
（`link_successions`）と材料の読み込み（`load_succession_sources`）は本番から import する。`split` 側のパネルは
`linked` 側にほぼ含まれるので、共通域で測れるのは「埋めた行を学習に足すと、ほかの社の予測がどう変わるか」で、
戻った新会社の効果は raw で読む。台帳は数社なので差は小さいはずで、主に見るのは「悪化しないか」。前年比を1つも
埋められなければ CV の前に止まる。M-1 には渡さない（`fin_source_key`）。日中キューの名前は `gate:fin-succession`。

## 構造的な空欄モード（`--fin-structural`・#1466）

銀行・保険は売上・D/E・ネットキャッシュが業種として存在せず、売上の無い創薬ベンチャーは売上系の列が空欄で、M-2 / M-6
から丸ごと外れる。その空欄だけを「期末から遡る 12 か月の、ほかの社の値の中央値」で埋める `median` と、今の本番の `blank`
（空欄の行を捨てる・分母・`plugins.macro_snapshots.FIN_STRUCTURAL` から取る）を比べる。埋める純関数（`fill_structural_blanks`）は本番から
import する（材料は財務の行そのもので、別の読み込みは無い）。`blank` 側のパネルは `median` 側に含まれるので、共通域で
測れるのは「埋めた行を学習に足すと、ほかの社の予測がどう変わるか」で、広がった社の効果は raw と**群ごとの内訳**
（`structural:bank` / `structural:pharma_no_revenue` / `structural:none`・会社の単位・検定しない）で読む。#916 の教訓
（埋めた値そのものが群を表す特徴量になりうる）は、内訳の placement bias に出る。埋めた行が 0 なら CV の前に止まる。
M-1 には渡さない（`fin_source_key`）。日中キューの名前は `gate:fin-structural`。

## 12 か月でない決算の扱いモード（`--fin-period`・#1478）

決算期を変えた年の短い（長い）決算は、VIEW で 1 年分として計算されている。`as_is`（今の VIEW のまま・分母）と
`adjusted`（`rev_growth`・`eps_growth` を年換算どうしの比に直し、12 か月でない行の ROE 系（`z_roe`・`z_roe_sec`・
`delta_roe`）を空欄にする＝その行は M-2 / M-6 から外れる。前期が 12 か月でない行の `delta_roe` も空欄）を比べる。
採用するときの本番の変更は VIEW の SQL なので、直す関数（`adjust_period_rows`）は本番に置かずここに置く。VIEW で
母集団から外したときのほかの社の Zスコアのわずかな動きは再現しない。月数は `database.annual_period_months`
（#1473・#1483 と同じ判定）。`adjusted` 側のパネルは `as_is` 側に含まれ、成長率が直った行は共通域の中で値が変わる。
内訳は会社の単位（`period:odd` / `period:none`・検定しない）。直した行が 0 なら CV の前に止まる。M-1 には渡さない
（`fin_source_key`）。日中キューの名前は `gate:fin-period`。

## 財務特徴量の列を外すモード（`--fin-drop`・#1145）

測った時点の本番の M-2 / M-6 は、財務特徴量 25 列（`FIN_BASE_OPTIONS`）が1つでも空欄の行を外していた。営業利益を開示
しない IFRS の社（日立・ソフトバンクG）と減価償却費の取れない社は、そのせいで予測が出なかった。空欄の多い列を
**特徴量から外した**条件を、25 列（`keep`・分母）と比べる:

    keep        … 25 列すべて（測った時点の本番）＝基準
    drop_da     … `da_intensity` を外す
    drop_op_da  … `da_intensity` と営業利益系 5 列（`op_margin`・`op_growth`・`z_op_margin`・`delta_op_margin`・
                  `z_op_margin_sec`）を外す

    python -m scripts.momentum_gate --fin-drop                    # M-2 / M-6（8検定・alpha 0.00625）

外した列は空欄の判定にも使わないので、外す側のパネルは広がる（`keep` 側 ⊂ 外す側）。共通域で測れるのは「列を
減らしたうえで行を足すと、25 列が揃った社の予測がどう変わるか」で、広がった社の効果は raw の水準と社数で読む
（`--fin-nan` と同じ形）。**条件は事前登録したこの3つに固定する**（足すと検定数と α が変わる）。外す列が
`FIN_BASE_OPTIONS` に無ければ組み立てで止まり、外す側のサンプルが `keep` 側より多くなければ CV の前に止まる
（`fin_drop_reach_problems`）。M-1 には効かせない（M-1 は BIC が列を選ぶ）。日中キューの名前は `gate:fin-drop`。

**2026-11-09 の結果で `drop_op_da` を採用し、M-2 / M-6 の既定から 6 列を外した**（#1145・
`macro_snapshots.M2_M6_DROPPED_FIN_FEATURES`）。分母の `keep` は本番の既定なので、いまこのモードを回すと
3 条件が同じ列になる。外す列が本番の既定に無ければ組み立てで止まる（測り直すなら `keep` を 25 列にする改修が先）。

**他のモードの M-2 / M-6 も埋めた財務で回る**（`Cond.fin_fill` の既定が本番の値・#983）。M-1 のパネルには
埋めた財務を渡さない（`fin_source_key`）。#983 より前の結果とは raw の水準を比べられない。

## M-6 の内側 CV の区切り方（`Cond.inner_cv`・#971）

M-6 は α・l1_ratio を学習 fold の中の時系列分割 CV で選ぶ。他のモードで M-6 を回すときの区切り方（`Cond.inner_cv`
の既定）は M-6 本体の `macro_enet._INNER_CV`（#968 で `months_purged`）から取る（書き写すと、本番を切り替えたときに
全ゲートの M-6 が黙って旧い区切り方を測る）。opts を省くかどうかは本番の値ではなく候補の既定（`_EN_INNER_CV_DEFAULT`）
と比べる（`cv_opts`）。行で区切る `rows` と月の境界で区切る `months` を比べた `--inner-cv`（#971・#964 で `months` を
採った）は、#968 で本番が `months_purged` になり両側とも本番でなくなったので退役した（2026-10-18）。

## M-2 の early stopping の検証集合の取り方を比べるモード（`--valid-split`・#976）

M-2 は学習行の末尾 2 割を early stopping の検証集合にし、各 fold の best_iteration の中央値を最終モデルの
木の本数に使う。`valid_rows` は行の番号で取るので区切りが月の途中に落ち、その月のどの社が
fit 側・検証側に入るかが月内の並びで決まる（#969）。`valid_months` は末尾の月を丸ごと取る
（`macro_gbdt._tail_month_valid_rows`）。#987 で本番（分母）を `valid_months` へ切り替えた（2026-10-18・`subsample`
と合わせて）。`--inner-cv-purge` と同じ形で、**パネルは2条件で同一**（`panel_cond`）、
差し替えるのは M-2 の CV へ渡す候補の opts だけ（`cv_opts`）。測るのは M-2 だけ（種 5 個の平均・#955）で、
1モデル × 2指標 ＝2検定・α 0.025。CV の後、各条件の診断値の `valid_split` が指定どおりかを確かめ、違えば止める
（`valid_split_reach_problems`）。日中キューの名前は `gate:valid-split`（**積むのは人**）。分母と `Cond.valid_split`
の既定は M-2 本体の `macro_gbdt._VALID_SPLIT` から取り、opts を省くかどうかは関数の既定
（`_VALID_SPLIT_DEFAULT`）と比べる（#964 の教訓）。**条件名に接頭辞 `valid_` を付けるのは、分母を名前で引く
`base_of` が他のモードの条件名と取り違えないため**（足した当時は `--inner-cv` の `rows` / `months` と衝突した・#968 で退役）。

## M-6 の内側 CV に空白を入れるかを比べるモード（`--inner-cv-purge`・#979）

目的変数は 52 週先リターンなので、内側 CV で学習の最後の月と検証の最初の月が隣り合うと、両者のラベル期間が
ほぼ丸ごと重なる（外側の walk-forward は `embargo_months` で外している・#968）。間に `LABEL_HORIZON_MONTHS` か月を
上限とする空白を空ける `gap`（`months_purged`・`model_candidates.purged_month_plan`・本番・分母）と、空けない
`nogap`（`months`）を比べる。#968 の判定（2026-10-17・分母は当時の本番 `nogap`）で `gap` を採り、分母を `gap` へ
付け替えた（2026-10-18）＝今は「空白を外すと悪くなるか」を問う。**パネルは2条件で同一**で、パネルの鍵から
この軸を外して1枚を共有する（`panel_cond`）＝母集団は動かず、共通域は全行になる。差し替えるのは M-6 の CV へ渡す
候補の opts だけ（`cv_opts`）。測るのは M-6 だけで（M-2・M-1 にこの軸は無い）、1モデル × 2指標 ＝2検定・α 0.025。
CV の後、各条件の診断値の `inner_cv` が指定どおりかを `inner_cv_reach_problems` で確かめ、違えば止める（届かない
まま走ると両条件が同じ CV になり「差なし」だけが残る）。`gap` 側が実際に空けた月数（fold の平均）は
`diag.inner_cv_gap` に出る。日中キューの名前は `gate:inner-cv-purge`（**積むのは人**）。**分母は本番から取り、
本番が `months_purged` でなくなったら止める**（`build_conditions`）——黙って旧い分母を使うと、本番と比べている
つもりで別物を比べる。条件名を区切り方そのものにせず `nogap` / `gap` にするのは、分母を名前で引く `base_of` が
他のモードの条件名と取り違えないため（`--valid-split` の接頭辞と同じ理由）。

## M-6 の内側 CV で α・l1_ratio を選ぶ基準を比べるモード（`--inner-cv-score`・#1116）

M-6 は α・l1_ratio を内側 CV の**二乗誤差**で選ぶ（`ElasticNetCV`）が、評価と探索の基準は rank-IC。内側の検証月ごとの
Spearman の平均が最大の組を選ぶ `rank_ic`（`model_candidates.fit_elasticnet`）と、今の `mse`（本番・分母）を比べる
（ADR-0070 決定 7）。試す α の並び・内側の区切り方（本番の `months_purged`）は両側で同じで、違うのは選ぶ基準だけ。
`--inner-cv-purge` と同じ形で、**パネルは2条件で同一**（`panel_cond`）、差し替えるのは M-6 の CV へ渡す候補の
opts だけ（`cv_opts`）。測るのは M-6 だけで、1モデル × 2指標 ＝2検定・α 0.025。CV の後、各条件の診断値の
`inner_score` が指定どおりかを `inner_score_reach_problems` で確かめ、違えば止める。**判定の規則は測る前に
`docs/prereg/m6-inner-score.md` へ凍結した**ので、`--prereg` と `--prereg-sha` が要り、本文の sha256 が
一致しなければ exit 2 で止まる（`scripts/prereg.py`）。出力には凍結値と、参考の上位10社超過の差（検定しない・ADR-0069）を
足す。日中キューの名前は `gate:inner-cv-score`（**積むのは人**＝親 #1112）。**分母は本番から取り、本番が `mse` で
なくなったら止める**。条件名は基準そのもの（`mse` / `rank_ic`）で、他のモードの条件名と衝突しない。

## 割安の指標を各月末の株価で作り直すモード（`--value-asof`・#1420）

過去の行の `per`（中身は E/P）・`pbr`・`div_yield`・`nc_ratio` は決算期末の株価で計算した値で、今日の予想だけが最新の株価で
計算した値を使っていた。学習パネルの 4 列を、その行の月末の終値で作り直した `asof` と、元の値の `fixed`（分母）を比べる。
**2026-12-15 の結果は採用で、本番は `asof` になった**（`plugins.macro_snapshots.VALUE_ASOF`・ADR-0089）＝他のモードの
M-2 / M-6 は既定で作り直した値を使い、このモードの分母 `fixed` だけが昔の本番:

    python -m scripts.momentum_gate --value-asof --prereg docs/prereg/value-asof.md --prereg-sha <凍結値>

作り直しは本番と同じ `build_snapshots(value_sources=)` が行う。**行も並びも目的変数も変わらない**＝母集団は動かず、
共通域は全行になる。値は保存済みの株価との比ではなく、1株利益などの材料から計算し直す（後の株価が残った行や、材料だけ
直って古いまま残った指標を引き継がない）。作り直せない値（無配の配当利回り等）は元のまま残す。
M-6 の規模の中立化に使う時価総額は両側とも今のまま（差を 4 列に絞る）。M-1 は測らない（交差項は作り直さない）。
特徴量が 1 行も変わらなければ CV の前に止まる（`count_changed_rows`）。**採否は事前登録の規則
（`value_asof_decision`・EWC・ADR-0084）で読み**、下の検定の表と verdict の行（定常ブートストラップ）は他のモードと
同じ形の参考。日中キューの `gate:value-asof` は、測り終えて本番を切り替えたので退役した（#1420）。

## M-6 のマクロ列を、答えの月平均を引くことで置き換えるモード（`--macro-demean`・#1421）

M-6 は交差項の無い線形なので、同じ月の全社でほぼ同じ値を取るマクロ列は社の順位を直接は動かさない。それでも外すと
rank-IC が落ちた（2026-10-06・`gate:macro-m6`・ADR-0050）。マクロ列が月ごとの相場の上げ下げを吸収して、財務の係数の
推定を楽にしているだけなら、目的変数から月平均を引けば（列 0）同じ効果が得られるはず。3 条件を比べる:

    python -m scripts.momentum_gate --macro-demean --prereg docs/prereg/macro-demean.md --prereg-sha <凍結値>

`macro_raw`（財務＋マクロ・素の目的変数＝本番・分母）／`fin_raw`（財務だけ・素の目的変数＝成績が落ちると分かっている
対照）／`fin_demean`（財務だけ・月平均を引いた目的変数＝候補）。`--macro`・`--demean-target`（M-1 の軸）の組み合わせでは
測れないので別のモードにした。測るのは M-6 だけ（M-2 は木なのでマクロ列が順位に効く）。**CV の前に止まる条件**: 本番の M-6 が
マクロを使っていない／列が想定と違う（`macro_demean_reach_problems`）／月平均が 0 になっていない（`demean_reach_problems`）。
rank-IC・売り側spread・上位10社超過は月内で完結するので、月平均を引いても定義は変わらない。**採否は事前登録の規則
（`macro_demean_decision`・EWC・ADR-0084）で読み**、下の検定の表と verdict の行は他のモードと同じ形の参考。
**予測が全社で同じ期**（財務の係数がすべて 0 になった fold）は順位が付かず、下の表では対の比較から黙って外れる。判定では
その条件のその期の値を 0（でたらめに並べたときの平均）として数える（`flat_prediction_periods`）——外すと、順位を
付けられなかった側の失敗が消えて有利に見える（ADR-0045 と同じ形）。
財務の列からは月平均を引かない。引かない影響の大きさは、列の分散のうち月平均の動きが占める割合
（`between_month_share`）を出して読む。日中キューの名前は `gate:macro-demean`（2026-12-16 に測り、
判定は `keep`＝マクロ列を残す・#1421）。

## 棄却したマクロ列を M-2 / M-6 の入力から外すモード（`--macro-drop`・#1573）

昇格ゲートで棄却した 7 列（`plugins.macro_snapshots._GATE_REJECTED_FEATURES`）は、M-1 の既定からだけ外れ、本番の
M-2・M-6 は読み続けていた。**2026-12-25 に測って判定は `drop`、本番の既定から 7 列とも外した**ので、このモードは
`build_conditions` が止める（同じ列どうしの比較になるため）。鉱工業指数 2 列は配信が止まっているので計測の結果によらず外すと
先に決めてあり（2026-12-24 のユーザー判断）、ニュース・閲覧数の 5 列を外すかを、3 条件で比べて決めた:

    python -m scripts.momentum_gate --macro-drop --prereg docs/prereg/macro-drop.md --prereg-sha <凍結値>

`macro_all`（53 列＝測った時点の本番・表の分母）／`drop_iip`（鉱工業指数を外す・51 列）／`drop_iip_attn`（7 列とも外す・46 列）。
**採否は `drop_iip_attn` − `drop_iip` を事前登録の規則（`macro_drop_decision`・EWC・ADR-0084）で読む**——鉱工業指数は必ず
外すので、外した後どうしを比べないと 2 列分の影響が混ざる。`macro_all` との差と、下の検定の表・verdict の行は参考。
予測が全社で同じ期は 0 として数える（`flat_prediction_periods`・#1421 と同じ）。M-2 と M-6 は必ず両方測る（採否をそろえる）。
マクロ列の空欄は行を落とさない（`macro_nan_ok=True`）ので、**3 条件の行はちょうど同じ**になるはず。違う・列が想定と違う・
外す列が分母で空か 1 つの値しか取らないときは、CV の前に止まる（`macro_drop_reach_problems`）。

## 規模で中立化した順位を比べるモード（`--size-neutral`・#970）

M-2 / M-6 は毎期、小型株を実際より高く・大型株を低く置く（#957）。予測そのまま（`raw`・分母）と、
月ごとの断面で予測を log(時価総額) へ OLS で回帰した残差（`size_neutral`）を比べる。**本番は M-2 が `raw`、
M-6 が `size_neutral`**（2026-10-18 の判定で M-6 だけ採った・#995）。分母は両モデルとも `raw` のままなので、
M-6 では差の符号を反転して「中立化を外すと悪くなるか」と読む。**予測の後処理で条件を
作る**のでリスク軸と同じく `Cond` は2条件で同一で、パネルも CV も1回（M-2 の種ごとの幅は `rescore_seeds` で
条件の変換を当てて測り直す）。時価総額は `financial_metrics` VIEW（分割補正済み）の通期の行から引き、その月の
断面が使う行と同じ選び方（`_find_applicable_fin` を月末で）で当てる＝先を読まない（`log_market_cap_by_ym`）。
**時価総額の無い行は変換の前に両条件から落とし**、落とした行数を出す（`size_common_keys`）。対象は M-2 / M-6・
4検定・α 0.0125。規模の十分位ごとの placement bias（#947 と同じ定義）を両条件で並べて出す（検定はしない）。
時価総額が1行も取れなければ CV の前に止める。日中キューの名前は `gate:size-neutral`（**積むのは人**・採否は #957）。

## M-6 は本番の規模の中立化を当てて測る（#995）

M-6 の本番（`macro_enet._SIZE_NEUTRAL`）は、予測から断面ごとに log(時価総額) の線形の効果を除いた μ̂ を使う。
`--size-neutral` 以外で M-6 を測る軸は、CV の後（全月の段と共通月の段の2か所）で M-6 の残差へ本番と同じ後処理
（`macro_snapshots.neutralize_size_by_ym`・時価総額の無い行は補正せず落とさない）を当ててから、共通域・検定・内訳へ
進む（`m6_production_post`）。当てないと、M-6 を本番と違う予測で測る（#815 の「ゲートの本番構成が本番に追随しない」と
同型）。条件ごとの時価総額の取れたパネルの行数を `[size] M-6 is scored after ...` の行と JSON に出し、取れない条件が
あれば止める。

## M-2 の行の抽出の割合を比べるモード（`--subsample`・#989）

M-2 の XGBoost は木ごとに学習行の `subsample` 割を抽出する。どの行が選ばれるかは行の並びで決まり、社の順を変えると
種を変えたのと同じだけ学習が変わる（#987）。抽出を止める 1.0（#987 で本番＝`macro_gbdt._SUBSAMPLE`・分母）と、#987 の前の本番 0.8 を比べる。
**条件は事前登録した `subsample_0.8` / `subsample_1.0` の2つに固定する**（ADR-0050）。`--valid-split` と同じ形で、
**パネルは2条件で同一**（`panel_cond`）、差し替えるのは M-2 の CV へ渡す候補の opts だけ（`cv_opts`）。測るのは
M-2 だけ（種 5 個の平均・#955）で、1モデル × 2指標 ＝2検定・α 0.025。CV の後、各条件の診断値の `subsample` が
指定どおりかを確かめ、違えば止める（`subsample_reach_problems`）。分母と `Cond.subsample` の既定は M-2 本体の
`macro_gbdt._SUBSAMPLE` から取り、本番が2条件のどちらでもなければ止める。opts を省くかどうかは候補の既定
（`_SUBSAMPLE_DEFAULT`）と比べる（#964 の教訓）。日中キューの名前は `gate:subsample`（**積むのは人**）。#987 の判定
（2026-10-18・分母は当時の本番 0.8）で 1.0 を採り、分母が `subsample_1.0` へ移った（今は「抽出を戻すと良くなるか」を問う）。

## M-2 は種を変えて平均する（`--seeds`・#955）

M-2（XGBoost）は `random_state` を固定していても、種が違えば subsample の抜き方が変わり、同じ
パネルで rank-IC が ±0.005〜0.01 動く。これは M-2 で比べてきた条件どうしの差（0.01〜0.03）と同じ
大きさで、`gate:fin-nan` の M-2 の short_side_spread は 10/14 に有意（p=0.002）、10/15 に有意でなく
（p=0.233）なった（行の並びの違い・#954）。そこで **M-2 は既定で 5 個の種（42〜46）で回し、行ごとに
予測を平均してから**指標と検定を出す（`candidate_bakeoff.run_seeds`）。下流（共通月・共通 (ym,ec)
域・ペアの検定）は無改修。測るのは「5 個の平均のモデル」で、本番の 1 個のモデルより少し安定した
成績になる。種ごとの rank-IC と short_side_spread は `[seeds]` の行と JSON の `seeds` に残す。
`--seeds 1` で従来（種 42 の 1 回）と同じになる。M-6・M-1 は種で結果が変わらないので 1 回のまま。

## 学習 fold だけから指数群×ラベル窓の重なりを落とすモード（`--train-exclude-index`・#1068）

2022 前例（TOPIX の段階的ウエイト低減・G22）の社は、ラベル窓（月末の翌日から 364 日）に圧力日 P_m が入る月の
52 週先リターンに、指数の売り圧力が乗っている。その行を**学習 fold からだけ**落とすと予測がどう変わるかを測る
（#1010 の (e)・#1001 の手当ての候補）:

    keep_index    … 本番の構成（学習も評価も全行）＝基準
    exclude_index … 学習側だけ、G22 × ラベル窓に圧力日が入る (ym, 社) を落とす。評価域（test 月の行）は同じ

    python -m scripts.momentum_gate --train-exclude-index         # M-2 / M-6（4検定・alpha 0.0125）

G22 は台帳の最初の指定どおり（ITT・`index_events.members(L, "topix-2022-10", "transition")`。2023-10 に解除された
社も含む）。重なりの判定は E_t と同じ（`index_event_study.label_window_exposure` の E_t > 0・暦は
`pressure_calendar(STEPS_2022)`）で、書き写さない。**パネルは2条件で同一**（`panel_cond`）で、落とすのは
`walk_forward_cv_monthly(train_exclude=)` の学習側の連結だけ（`train_groups` も落とした後の行数で数える）。
台帳が読めなければ止まる。CV の前にパネルの中の除外行を数えて 0 なら止め、CV の後（全月・共通月の両段）に
`train_exclude_reach_problems` で、除外の記録が CV から返ったこと・合計が 0 より大きいこと・最後の fold（学習
期間が最も長い）で 0 より大きいことを確かめる。**最初のほうの fold は学習期間が G22 の重なる月（2021-10 以降）
より前で終わるので、除外 0 が正しい**（fold ごとの 0 では止めない）。G26 の扱い・事前登録の照合・実走と採否は
#1010 に残す。日中キューには積んでいない（**積むのは人**）。

## M-1 を測るときの注意

M-1 は `macro_nan_ok=False`（strict）で**母集団自体が M-2/M-6 と別物**なので、パネルを共有
できない（`MODEL_SPECS` のパネル種別で分ける）。CV の設定（min_train=6 / step=3 / embargo=12）
は M-2 と同値なので `run_one` をそのまま使えるが、**BIC 特徴量選択を挟む点だけが違う**。

出力は ASCII のみ（Windows cp932 リダイレクト対策・[[feedback_windows_cp932_stdout_symbols]]）。
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import NamedTuple

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from database import (  # noqa: E402
    DE_RATIO_EXCLUSION_CANDIDATES,
    FinancialRecord,
    SessionLocal,
)
import index_event_study as S  # noqa: E402
import index_events as IE  # noqa: E402
from model_stats import paired_ewc_significance, paired_ic_significance  # noqa: E402
from plugins import get_plugin  # noqa: E402
from plugins.macro_ensemble import _align  # noqa: E402
from plugins.macro_snapshots import (  # noqa: E402
    FIN_BASE_OPTIONS,
    FIN_ROW_SOURCES,
    _avg_ranks,
    _find_applicable_fin,
    _month_end_bound,
    _spearman,
    apply_risk_axis,
    build_snapshots,
    display_ordering_defaults,
    fill_fin_blanks,
    get_producer_scores,
    load_fill_sources,
    load_market_caps,
    load_value_sources,
    log_market_cap_by_ym,
    neutralize_size_by_ym,
    oof_backtest,
    preload_macro,
    quantile_period_ok,
    risk_by_ym,
    size_slope,
    use_fin_rows,
)
from plugins.macro_snapshots import FIN_FILL as _M2M6_FIN_FILL  # noqa: E402
from plugins.macro_snapshots import OPERATIONAL_TOP_K  # noqa: E402
from plugins.macro_snapshots import FIN_EARNINGS_YIELD as _M2M6_EARNINGS_YIELD  # noqa: E402
from plugins.macro_snapshots import VALUE_ASOF as _M2M6_VALUE_ASOF  # noqa: E402
from plugins.macro_snapshots import FIN_SUCCESSION as _M2M6_FIN_SUCCESSION  # noqa: E402
from plugins.macro_snapshots import SUCCESSION_COLUMNS, link_successions, load_succession_sources  # noqa: E402
from plugins.macro_snapshots import FIN_STRUCTURAL as _M2M6_FIN_STRUCTURAL  # noqa: E402
from database import annual_month_pairs, annual_period_months, annualized_growth_pct, is_short_period  # noqa: E402

# 12 か月でない決算を直しているか（#1478）。本番は VIEW が持ち、今は直していない
_PROD_FIN_PERIOD = False
from plugins.macro_snapshots import (FIN_STRUCTURAL_BANK_INDUSTRIES,  # noqa: E402
                                     FIN_STRUCTURAL_NO_REVENUE_INDUSTRIES, fill_structural_blanks)
from plugins.macro_snapshots import load_earnings_yields, swap_per_for_earnings_yield, to_date_str  # noqa: E402,F401
from plugins.macro_enet import _INNER_CV as _M6_INNER_CV  # noqa: E402
from plugins.macro_enet import _INNER_SCORE as _M6_INNER_SCORE  # noqa: E402
from plugins.macro_enet import _SIZE_NEUTRAL as _M6_SIZE_NEUTRAL  # noqa: E402
from plugins.macro_gbdt import _VALID_SPLIT as _M2_VALID_SPLIT  # noqa: E402
from plugins.macro_gbdt import _VALID_SPLIT_CHOICES, _VALID_SPLIT_DEFAULT  # noqa: E402
from plugins.macro_gbdt import _SUBSAMPLE as _M2_SUBSAMPLE  # noqa: E402
from plugins.macro_gbdt import _SUBSAMPLE_DEFAULT  # noqa: E402
from plugins.model_candidates import (  # noqa: E402
    _EN_INNER_CV_DEFAULT,
    _EN_INNER_CV_PURGED,
    _EN_INNER_SCORE_DEFAULT,
    _EN_INNER_SCORE_RANK_IC,
    _purge_gap_months,
)
from plugins.utils import coerce_params, winsorize  # noqa: E402
from scripts._cache import cached, set_refresh  # noqa: E402
from scripts.candidate_bakeoff import (  # noqa: E402
    _load_financials,
    _load_prices,
    _thin,
    run_seeds,
)

_OUT_DIR = Path(__file__).resolve().parent / ".cache"
# M-2 を回す種の数の既定（#955）。予測を平均してから測る。1 で従来どおり種 42 の 1 回。
SEEDS_DEFAULT = 5

# 12-1 モメンタムの標準形（Jegadeesh-Titman 1993）。窓の最適化は**既定のゲートでは**対象外＝
# まず「入れるか否か」を clean に判定する（窓も同時に振ると検定数が5倍になり、
# 「窓を選んだこと」自体が過剰適合になりうる）。`--windows` はその過剰適合を
# **わざと再現して測る**ためのモードで、既定の判定には一切影響しない（#592）。
MOM_WINDOW = 12


class Cond(NamedTuple):
    """1条件ぶんの構築パラメータ。

    **タプルではなく名前付きにするのは、軸が3つになったから**（#604 で `use_macro` を足した）。
    位置引数のタプルのままだと `(False, 12)` と `(False, 12, True)` が混在し、
    どちらが何の軸かを読み手が数えることになる。既定 `use_macro=True` は本番構成
    （M-1・M-2 とも `params_schema()` の既定が True）で、モメンタムの判定は
    従来どおりマクロ ON の下で行われる＝ADR-0045 の実測条件が動かない。
    **ただし M-1 の本番は #615（2026-09-20）で OFF になった**——この既定値を「今の本番」と
    読まない。今の本番の構成で測るモード（リスク軸）は、画面プラグインの既定から導出する
    （`production_use_macro`・#815。9/21〜10/07 はこの既定のまま M-1 をマクロ込みで測っていた）。

    #615 で軸が5つになった。`build_interactions` / `max_features` の既定も本番構成
    （M-1 は交互作用あり・列数はプラグインの `params_schema()` 既定）で、
    **既存3モードの測定条件は1ビットも動かない**。`max_features=None` は
    「プラグインの既定に従う」の意味で、数値を書き写さないための表現。

    `fin_rows`（#424 子3）は学習パネルが読む行の基準（`use_fin_rows`）。既定 `annual` は
    本番の構成なので、既存モードの測定条件はやはり動かない。

    `demean_target`（#615）は目的変数から月ごとの全銘柄平均を引くか。既定 False は本番の
    構成（素の52週先リターン）で、既存モードの測定条件はやはり動かない。

    `fin_nan_ok`（#938・#916）は財務特徴量の空欄で行を捨てずに NaN で通すか。既定 False は本番の
    構成（全モデルが空欄の行を捨てる）で、既存モードの測定条件はやはり動かない。M-1 には効かない
    （交差項の OLS に NaN が入ると壊れる・`_build`）。

    `de_null_industries`（#940・#927）は D/E を空欄にする業種。既定 `()` は本番の構成（銀行業・保険業は
    VIEW が既に空欄にしている）で、既存モードの測定条件はやはり動かない。差し替えは読み込んだ財務の行
    だけで行い、VIEW は変えない（`null_de_ratio`）。

    `fin_fill`（#950）は「無い」と確かめた空欄（無配の配当利回り・R&D の無い社の R&D 集約度）を 0 で
    埋めるか。既定は本番の構成（`plugins.macro_snapshots.FIN_FILL`・#983 で True）から取る＝どのモードでも
    M-2 / M-6 は本番の財務で回る。**M-1 のパネルには効かせない**（M-1 の本番は埋めない・`fin_source_key`）。
    差し替えは読み込んだ財務の行だけで行い、VIEW は変えない（`fill_fin_blanks`）。#983 より前の
    ゲートの結果（M-2 / M-6 の 1,820 社のパネル）とは水準を比べられない。

    `inner_cv`（#971）は M-6 の α・l1_ratio を選ぶ内側 CV の区切り方。既定は本番の構成
    （`macro_enet._INNER_CV`・#968 で `months_purged`）から取る＝どのモードでも M-6 は本番の区切り方で回る。
    **この欄はパネルを動かさない**——パネルの鍵からは外し（`panel_cond`）、M-6 の CV へ渡す opts に
    だけ効く（`cv_opts`）。`--inner-cv-purge`（#979）の空白付き `months_purged` もこの欄で渡す。

    `inner_score`（#1116）は M-6 の α・l1_ratio を選ぶ基準。既定は本番の構成（`macro_enet._INNER_SCORE`・`mse`）から
    取る。`inner_cv` と同じく**パネルを動かさず**、M-6 の CV へ渡す opts にだけ効く。

    `valid_split`（#976）は M-2 の early stopping の検証集合の取り方。既定は本番の構成
    （`macro_gbdt._VALID_SPLIT`・#987 で `months`）から取る。`inner_cv` と同じく**パネルを動かさず**、M-2 の CV へ
    渡す opts にだけ効く。

    `subsample`（#989）は M-2 の XGBoost が木ごとに抽出する学習行の割合。既定は本番の構成
    （`macro_gbdt._SUBSAMPLE`・#987 で 1.0）から取る。`valid_split` と同じく**パネルを動かさず**、M-2 の CV へ渡す
    opts にだけ効く。

    `train_exclude_index`（#1068）は学習 fold からだけ G22 × ラベル窓の重なりを落とすか。既定 False は本番の構成。
    **パネルを動かさず**（`panel_cond` で鍵から外す）、CV の学習側の連結にだけ効く（`train_exclude_of`）。
    """
    use_momentum: bool
    momentum_window: int
    use_macro: bool = True
    build_interactions: bool = True
    max_features: int | None = None
    fin_rows: str = "annual"
    demean_target: bool = False
    fin_nan_ok: bool = False
    de_null_industries: tuple[str, ...] = ()
    fin_fill: bool = _M2M6_FIN_FILL
    inner_cv: str = _M6_INNER_CV
    inner_score: str = _M6_INNER_SCORE
    valid_split: str = _M2_VALID_SPLIT
    subsample: float = _M2_SUBSAMPLE
    train_exclude_index: bool = False
    # PER の列を益利回り E/P（`financial_metrics.earnings_yield`）に差し替えるか（#1082）。既定は本番の構成
    # （`plugins.macro_snapshots.FIN_EARNINGS_YIELD`・#950 で True）＝どのモードでも M-2 / M-6 は本番の財務で回る
    earnings_yield: bool = _M2M6_EARNINGS_YIELD
    # 財務特徴量から外す列（#1145）。本番は `()`。M-2 / M-6 のパネルにだけ効く（`_build`）
    fin_drop: tuple[str, ...] = ()
    # 本番のマクロ特徴量から、さらに外す列（#1573）。本番は `()`。M-2 / M-6 のパネルにだけ効く（`_build`）
    macro_drop: tuple[str, ...] = ()
    # 割安の 4 列を各月末の株価で計算するか（#1420）。既定は本番の構成（`plugins.macro_snapshots.VALUE_ASOF`・ADR-0089 で
    # True）＝どのモードでも M-2 / M-6 は本番の財務で回る。M-2 / M-6 のパネルにだけ効く（`_build`）
    value_asof: bool = _M2M6_VALUE_ASOF
    # 株式移転の新会社の最初の通期の前年比を前身から埋めるか（#1465）。既定は本番の構成
    # （`plugins.macro_snapshots.FIN_SUCCESSION`）。M-2 / M-6 のパネルにだけ効く（`fin_source_key`）
    fin_succession: bool = _M2M6_FIN_SUCCESSION
    # 銀行・保険・売上の無い医薬品の構造的な空欄を、遡る 12 か月のほかの社の中央値で埋めるか（#1466）。既定は本番の構成
    # （`plugins.macro_snapshots.FIN_STRUCTURAL`）。M-2 / M-6 のパネルにだけ効く（`fin_source_key`）
    fin_structural: bool = _M2M6_FIN_STRUCTURAL
    # 12 か月でない決算の成長率を年換算し、ROE 系の Zスコアを空欄にするか（#1478）。本番（VIEW）は直していない＝False。
    # M-2 / M-6 のパネルにだけ効く（`fin_source_key`）
    fin_period: bool = _PROD_FIN_PERIOD
    # 空欄のある TTM 行を除き、その月は通期の行を使うか（#1530）。`fin_rows="with_ttm"` のときだけ意味を持つ。除くのは
    # `main`（`fall_back_to_annual`）で、`fin_source_key` には入らない＝同じ `fin_rows` の条件を2つ並べない
    ttm_fallback: bool = False


CONDS: dict[str, bool] = {"off": False, "on": True}

# マクロ軸モード（`--macro`・#604）。**基準は「マクロ無し」側**——M-1 は
# `macro_nan_ok=False`（strict）なので、マクロ特徴量を持つ条件のほうが母集団が縮む。
# モメンタムの窓モードで基準を「モメンタム無し」に置いたのと同じ理由で、広い側を分母にする。
MACRO_CONDS: dict[str, bool] = {"nomacro": False, "macro": True}
MACRO_BASE_COND = "nomacro"
# 既定で測るのは M-1 だけ。M-2/M-6 は `macro_nan_ok=True` で欠損を nan として保持するため
# `use_macro` は母集団をほとんど動かさない見込みだが、**母集団の話であって成績を測らない理由
# ではない**（#809）。M-6 の本番は `macro` で、分母（`macro_base_cond`）が M-1（`nomacro`）と
# 違う＝同じ run に入れられないので、既定へ足すと `--models` を渡さない `gate:macro` が止まる。
# M-6 は `--models elasticnet` で別に回す（日中枠 `gate:macro-m6`）。
MACRO_MODELS = ["risk_return"]
# 判定文で使う、マクロ軸の各条件名（`MACRO_CONDS` のキーと一致することをテストが縛る）。
MACRO_ON_COND = "macro"
# パネルを借りるモデルが、自分の既定とずれていないか照合するパネル設定の項目（#809）。
# `_build` が設定元（`MODEL_SPECS`）から読む項目のうち、`Cond` が上書きしないものだけ。
PANEL_CONFIG_KEYS = ("fin_features", "macro_features", "min_coverage", "price_features")

# 交互作用モード（`--interactions`・#615）。**基準は「交互作用なし」側**——M-1 は strict
# なので、列が増えるほど「1つでも欠損したら断面を破棄」に当たりやすく母集団が縮みうる。
# 広い側を分母にする原則は窓モード・マクロ軸モードと同じ。
#
# なぜこの軸を測るのか: #604 の実測でマクロ特徴量は共通域で rank-IC を **−0.0920**
# 下げているが、`use_macro` は主効果と交差項を**同時に**動かす。M-1 は
# `build_interactions=True` で財務 × マクロの交差項を作るため列数が一気に増える
# （実測: nomacro 4列 に対し macro は max_features=20 の上限いっぱい）。
# 悪化しているのが「マクロ主効果」なのか「交差項が上限を食い尽くしたこと」なのかは、
# この軸を分けないと決まらない。
INTERACTION_CONDS: dict[str, bool] = {"nointer": False, "inter": True}
INTERACTION_BASE_COND = "nointer"
# 交互作用も列数上限も M-1 にしか無い（M-2/M-6 は `build_interactions=False` が本番構成で、
# BIC 選択も持たない）。測る意味があるのは M-1 だけ。
INTERACTION_MODELS = ["risk_return"]

# 列数モード（`--max-features`・#615）。**基準は本番値**（`params_schema()` の既定）。
# 他モードの「母集団が広い側を分母に」という原則がここでは使えない——`max_features` は
# 列を選ぶだけで**母集団を動かさない**ことが ADR-0050 の実測で確定しているため。
# 代わりに「本番から動かすとどうなるか」を見る形にする。
MAXFEAT_MODELS = ["risk_return"]
MAXFEAT_BASE_PREFIX = "mf"

# 行の基準モード（`--fin-rows`・#424 子3・ADR-0051 決定9）。条件名は切替の値そのもの
# （`FIN_ROW_SOURCES` から作り、書き写さない）。**基準は本番の構成（通期のみ）**。
# 対象は M-2 / M-6——決定9 が「M-1 は strict でパネルを共有できないので別に参考値」としている。
FIN_ROWS_CONDS: tuple[str, ...] = FIN_ROW_SOURCES
FIN_ROWS_BASE_COND = "annual"
FIN_ROWS_MODELS = ["xgb_m2", "elasticnet"]

# 空欄のある TTM 行を通期の行へ戻すモード（`--fin-rows-fallback`・#1530）。条件名は {名前: 戻すか}。基準は `--fin-rows` と
# 同じ本番の構成（`annual`）。検定の数と alpha は決定9 を引き継ぎ、検定の方法だけを EWC（ADR-0084）に替える。
# **値を変えるなら事前登録（docs/prereg/ttm-fallback.md）を凍結し直す。**
TTM_FALLBACK_COND = "ttm_fallback"
TTM_FALLBACK_CONDS: dict[str, bool] = {FIN_ROWS_BASE_COND: False, TTM_FALLBACK_COND: True}
TTM_FALLBACK_MODELS = ["xgb_m2", "elasticnet"]
TTM_FALLBACK_PREREG = "docs/prereg/ttm-fallback.md"
TTM_FALLBACK_ALPHA = 0.0125
# TTM 行を足す側を持つモード。財務をキャッシュせずに読み、TTM 行が断面まで届いたかを確かめる
TTM_MODES = ("fin_rows", "fin_rows_fallback")

# 目的変数の月平均除去モード（`--demean-target`・#615）。**基準は本番の構成（素の目的変数）**。
# この軸は行を1行も落とさない（母集団は同一）ので、`--max-features` / `--fin-rows` と同じく
# 「本番から動かすとどうなるか」を見る。対象は M-1——見立て（BIC が相場全体の変動を説明する
# マクロ列を選ぶ）は BIC 選択を持つ M-1 のものだから。変換そのものは種別を問わず掛かる。
DEMEAN_CONDS: dict[str, bool] = {"raw": False, "demean": True}
DEMEAN_BASE_COND = "raw"
DEMEAN_MODELS = ["risk_return"]

# 財務の空欄モード（`--fin-nan`・#938/#916）。**基準は本番の構成（空欄の行を捨てる `drop`）**。
# 対象は M-2 / M-6——同じ gbdt のパネルを共有するので、パネルに効く軸は両方を測る（M-2 は XGBoost が
# NaN を分岐で扱い、M-6 は fold 内の列平均で補完する）。**`drop` 側のパネルは `nan` 側に含まれる**ので、
# 共通域で測れるのは「空欄のある行を学習に足すと、財務が揃った社の予測がどう変わるか」だけ。
# 空欄のある社にも予測が出る、という本来の狙いは共通域の外の水準（raw）で読む。
FIN_NAN_CONDS: dict[str, bool] = {"drop": False, "nan": True}
FIN_NAN_BASE_COND = "drop"
FIN_NAN_MODELS = ["xgb_m2", "elasticnet"]

# D/E の業種除外モード（`--de-exclude`・#940/#927）。**基準は本番の構成（2業種の D/E を残す `keep`）**。
# 対象は M-2 / M-6——既定の財務特徴量が `de_ratio` を含むので、空欄にすると財務の空欄の行を落とす本番の
# 規則でその社が丸ごと外れる（母集団が縮む＝共通域で比べる）。業種名の正本は database 側に1か所。
DE_EXCLUDE_CONDS: dict[str, tuple[str, ...]] = {"keep": (), "exclude": DE_RATIO_EXCLUSION_CANDIDATES}
DE_EXCLUDE_BASE_COND = "keep"
DE_EXCLUDE_MODELS = ["xgb_m2", "elasticnet"]

# 空欄を 0 で埋めるモード（`--fin-fill`・#950）。**基準は本番の構成**で、#983 で本番が埋める側（`fill`）に
# なった（`plugins.macro_snapshots.FIN_FILL` から取る＝書き写さない）。
# 埋めるのは書類の実物で「無い」と確かめた空欄だけ（#950 のコメント・2026-10-15）: 無配の社は 1 株配当を
# 「−」で載せ、R&D の無い社は「研究開発活動 該当事項はありません」と書く。**株価が空欄の行は埋めない**
# （赤字・無配とは関係のない欠けで、0 にすると別の意味になる）。`drop` 側のパネルは `fill` 側に含まれる
# ので、共通域で測れるのは「埋めた行を学習に足すと、財務が揃った社の予測がどう変わるか」。広がった社の
# 予測が当たるかは raw の水準で読む（`--fin-nan` と同じ形）。分母が `fill` のときは、差は「埋めるのを
# やめたら」の向きになる。
FIN_FILL_CONDS: dict[str, bool] = {"drop": False, "fill": True}
FIN_FILL_BASE_COND = next(name for name, flag in FIN_FILL_CONDS.items() if flag == _M2M6_FIN_FILL)
FIN_FILL_MODELS = ["xgb_m2", "elasticnet"]

# PER → 益利回り E/P のモード（`--earnings-yield`・#1082・親 #950）。**基準は本番の構成**（#950 で `ep`）。`ep` は
# 特徴量の `per` の列を `financial_metrics.earnings_yield`（`(pl_eps ÷ stock_price) ÷ F`・per と同じ F）に
# 差し替える。赤字の行（per が入らない）にも値が入るので `ep` 側のパネルは広がる＝共通域で読み、広がった社は raw の
# 水準で読む（`--fin-fill` と同じ形）。列の名前は `per` のままで、値の向きは逆（大きいほど割安）。
EARNINGS_YIELD_CONDS: dict[str, bool] = {"per": False, "ep": True}
# 分母は本番の構成（#950 で `ep`）。`FIN_FILL_BASE_COND` と同じく本番の値から引く（書き写さない）。
EARNINGS_YIELD_BASE_COND = next(name for name, flag in EARNINGS_YIELD_CONDS.items() if flag == _M2M6_EARNINGS_YIELD)
EARNINGS_YIELD_MODELS = ["xgb_m2", "elasticnet"]

# 株式移転の前身から前年比を埋めるモード（`--fin-succession`・#1465）。**基準は本番の構成**
# （`plugins.macro_snapshots.FIN_SUCCESSION` から取る＝書き写さない）。`linked` は台帳（`succession_ledger`）の新会社の
# 最初の通期の空欄の前年比を前身の最後の通期から埋め、準備会社の通期を外す。`split` 側のパネルは `linked` 側にほぼ含まれる
# （準備会社の行の分だけ逆）ので、共通域で測れるのは「埋めた行を学習に足すと、ほかの社の予測がどう変わるか」で、
# 戻った新会社の効果は raw で読む（`--fin-fill` と同じ形）。
FIN_SUCCESSION_CONDS: dict[str, bool] = {"split": False, "linked": True}
FIN_SUCCESSION_BASE_COND = next(name for name, flag in FIN_SUCCESSION_CONDS.items() if flag == _M2M6_FIN_SUCCESSION)
FIN_SUCCESSION_MODELS = ["xgb_m2", "elasticnet"]

# 構造的な空欄を中央値で埋めるモード（`--fin-structural`・#1466）。**基準は本番の構成**
# （`plugins.macro_snapshots.FIN_STRUCTURAL` から取る＝書き写さない）。`blank` 側のパネルは `median` 側に含まれるので、
# 共通域で測れるのは「埋めた行を学習に足すと、ほかの社の予測がどう変わるか」で、広がった社は raw と群ごとの内訳で読む。
# 条件の名前は他のモードと重ねない——`base_of` は分母の候補を順に探すので、`--fin-fill` の `fill` / `drop` と同じ名前だと
# そちらの分母を拾う（#1466）。
FIN_STRUCTURAL_CONDS: dict[str, bool] = {"blank": False, "median": True}
FIN_STRUCTURAL_BASE_COND = next(name for name, flag in FIN_STRUCTURAL_CONDS.items() if flag == _M2M6_FIN_STRUCTURAL)
FIN_STRUCTURAL_MODELS = ["xgb_m2", "elasticnet"]

# 12 か月でない決算の扱いのモード（`--fin-period`・#1478）。**基準は本番の構成**＝今の VIEW のまま（`as_is`）。採用の
# 本番の変更は VIEW の SQL なので、本番の値は下の `_PROD_FIN_PERIOD`（今の VIEW＝直していない）で、採用の PR で VIEW と一緒に消す。
# 条件の名前は他のモードと重ねない（`base_of` が別のモードの分母を拾う・#1466）。
FIN_PERIOD_CONDS: dict[str, bool] = {"as_is": False, "adjusted": True}
FIN_PERIOD_BASE_COND = next(name for name, flag in FIN_PERIOD_CONDS.items() if flag == _PROD_FIN_PERIOD)
FIN_PERIOD_MODELS = ["xgb_m2", "elasticnet"]
# 年換算する成長率と、12 か月でない行で空欄にする ROE 系の列（`cf_ratio` は営業CF÷売上で月数が打ち消すので含めない）
FIN_PERIOD_GROWTH_COLUMNS = ("rev_growth", "eps_growth")
FIN_PERIOD_BLANK_COLUMNS = ("z_roe", "z_roe_sec", "delta_roe")

# 財務特徴量の列を外すモード（`--fin-drop`・#1145）。条件名は {名前: 外す列}。**基準は測った時点の本番**
# （`keep`・25 列）で、#1145 で `drop_op_da` を採ったあとの今は `build_conditions` が組み立てで止める。
# 外す側は空欄の判定に使う列も減るので母集団が広がる＝共通域で読み、広がった社は raw の水準と社数で読む。
# **条件は事前登録したこの3つに固定する**（列の組を足すと検定数と α が変わる）。営業利益系 5 列は IFRS で営業利益を
# 開示しない社（#905）で、`da_intensity` は減価償却費のタグを持たない社（#1146 の後も残る分）で空欄になる。
FIN_DROP_OP_COLS: tuple[str, ...] = ("op_margin", "op_growth", "z_op_margin", "delta_op_margin", "z_op_margin_sec")
FIN_DROP_CONDS: dict[str, tuple[str, ...]] = {
    "keep": (),
    "drop_da": ("da_intensity",),
    "drop_op_da": FIN_DROP_OP_COLS + ("da_intensity",),
}
FIN_DROP_BASE_COND = "keep"
FIN_DROP_MODELS = ["xgb_m2", "elasticnet"]

# M-6 の内側 CV に空白を入れるかを比べるモード（`--inner-cv-purge`・#979）。条件名は {名前: 区切り方}。
# `gap` は `months_purged`（#968 で本番＝分母）、`nogap` は空白を入れない `months`（#968 の前の本番）。
# **条件は事前登録したこの2つに固定する**（ADR-0050 の 2026-10-17 追記・選択肢の一覧から作ると、区切り方を
# 足した時点で黙って条件が増え、検定数と α が変わる）。名前を区切り方そのものにしないのは、分母を名前で引く
# `base_of` が他のモードの条件名と取り違えないため。本番が分母の区切り方でなくなったら `build_conditions` が
# 止める（分母が本番でなくなる）。2条件のパネルは同一で、M-6 の CV へ渡す候補の opts だけを差し替える。
# M-2・M-1 にこの軸は無いので測らない（同じ CV を2回回すだけになる）。
# 行で区切る `rows` と `months` を比べた `--inner-cv`（#971）は、#968 で両側とも本番でなくなったので退役した。
INNER_CV_PURGE_CONDS: dict[str, str] = {"nogap": "months", "gap": _EN_INNER_CV_PURGED}
INNER_CV_PURGE_BASE_COND = "gap"
INNER_CV_PURGE_MODELS = ["elasticnet"]

# M-6 の内側 CV で α・l1_ratio を選ぶ基準を比べるモード（`--inner-cv-score`・#1116）。条件名は {名前: 基準}。
# `mse` は今の `ElasticNetCV`（本番＝分母）、`rank_ic` は内側の検証月ごとの Spearman の平均が最大の組。**条件は事前登録
# （`docs/prereg/m6-inner-score.md`）したこの2つに固定する**（選択肢の一覧から作らない＝基準を足した時点で黙って条件が
# 増え、検定数と α が変わる）。本番が分母でなくなったら `build_conditions` が止める。2条件のパネルは同一で、M-6 の CV へ
# 渡す候補の opts だけを差し替える。M-2・M-1 にこの軸は無い。
INNER_CV_SCORE_CONDS: dict[str, str] = {"mse": _EN_INNER_SCORE_DEFAULT, "rank_ic": _EN_INNER_SCORE_RANK_IC}
INNER_CV_SCORE_BASE_COND = "mse"
INNER_CV_SCORE_MODELS = ["elasticnet"]
# 事前登録の文書（リポジトリの根からの相対パス）。日中キューの argv と CLI の照合が同じ文書を指す。
INNER_CV_SCORE_PREREG = "docs/prereg/m6-inner-score.md"

# 割安の指標を各月末の株価で作り直すモード（`--value-asof`・#1420）。基準は決算期末の株価で計算した値 `fixed`＝
# **測った時点の本番**。結果は採用で、本番は `asof` になった（ADR-0089）。**条件は事前登録（`docs/prereg/value-asof.md`）したこの2つに固定する**。行は増減しない。
VALUE_ASOF_CONDS: dict[str, bool] = {"fixed": False, "asof": True}
VALUE_ASOF_BASE_COND = "fixed"
VALUE_ASOF_MODELS = ["xgb_m2", "elasticnet"]
VALUE_ASOF_PREREG = "docs/prereg/value-asof.md"
# 採否の規則の数（事前登録 §4 の写し）。rank-IC の差の平均がこれを下回ったら、有意でなくても採らない。
VALUE_ASOF_MIN_IC_DIFF = -0.01
VALUE_ASOF_ALPHA = 0.05

# M-6 のマクロ列を、目的変数の月平均を引くことで置き換えられるかのモード（`--macro-demean`・#1421）。
# {条件名: (use_macro, demean_target)}。**基準は本番の構成**（財務＋マクロ・素の目的変数）。**条件は事前登録
# （`docs/prereg/macro-demean.md`）したこの3つに固定する**。名前は `--macro` の `nomacro` / `macro`・`--demean-target` の
# `raw` / `demean` と別にする（分母を名前で引く `base_of` が取り違えない）。M-1・M-2 は測らない（M-1 の本番はマクロ無し、
# M-2 は木なのでマクロ列が順位に直接効く）。
MACRO_DEMEAN_CONDS: dict[str, tuple[bool, bool]] = {"macro_raw": (True, False),
                                                    "fin_raw": (False, False),
                                                    "fin_demean": (False, True)}
MACRO_DEMEAN_BASE_COND = "macro_raw"
MACRO_DEMEAN_CONTROL_COND = "fin_raw"        # マクロを外すだけの対照（成績が落ちることを先に確かめる）
MACRO_DEMEAN_CANDIDATE_COND = "fin_demean"
MACRO_DEMEAN_MODELS = ["elasticnet"]
MACRO_DEMEAN_PREREG = "docs/prereg/macro-demean.md"
# 判定の規則の数（事前登録 §4 の写し）。対照が落ちたと見なす幅と、候補に許す低下の幅は同じ値。
MACRO_DEMEAN_MIN_IC_DIFF = -0.01
MACRO_DEMEAN_ALPHA = 0.05

# 棄却したマクロ列を M-2 / M-6 の入力から外すモード（`--macro-drop`・#1573）。条件名は {名前: 外す列}。**表の分母は測った時点の
# 本番**（`macro_all`・53 列）だが、**採否は `drop_iip_attn` − `drop_iip` で決める**（鉱工業指数 2 列は配信が止まっていて、結果に
# よらず外すため）。**条件は事前登録（`docs/prereg/macro-drop.md`）したこの3つに固定する**。2 つの組を合わせると
# `_GATE_REJECTED_FEATURES` にちょうど一致する（テストが照合）。本番の既定から外した（2026-12-25）ので、今は
# `build_conditions` が止める。
MACRO_DROP_IIP_COLS: tuple[str, ...] = ("macro_jp_iip_yoy", "macro_jp_iip_inventory_yoy")
MACRO_DROP_ATTN_COLS: tuple[str, ...] = ("macro_jp_news_tone_zscore", "macro_jp_news_econ_tone_zscore",
                                         "macro_jp_news_econ_vol_zscore", "macro_jp_wiki_market_attn_zscore",
                                         "macro_jp_wiki_macro_attn_zscore")
MACRO_DROP_BASE_COND = "macro_all"
MACRO_DROP_REFERENCE_COND = "drop_iip"         # 採否の比べる元（鉱工業指数を外した後）
MACRO_DROP_CANDIDATE_COND = "drop_iip_attn"
MACRO_DROP_CONDS: dict[str, tuple[str, ...]] = {
    MACRO_DROP_BASE_COND: (),
    MACRO_DROP_REFERENCE_COND: MACRO_DROP_IIP_COLS,
    MACRO_DROP_CANDIDATE_COND: MACRO_DROP_IIP_COLS + MACRO_DROP_ATTN_COLS,
}
MACRO_DROP_MODELS = ["xgb_m2", "elasticnet"]
MACRO_DROP_PREREG = "docs/prereg/macro-drop.md"
# 採否の規則の数（事前登録 §4 の写し）。幅は #1420・#1421 と同じ。
MACRO_DROP_MIN_IC_DIFF = -0.01
MACRO_DROP_ALPHA = 0.05

# M-2 の early stopping の検証集合の取り方を比べるモード（`--valid-split`・#976）。**基準は本番の構成**（M-2 本体の
# `macro_gbdt._VALID_SPLIT`・#987 で `months`）で、書き写さずにそこから取る。条件名は {名前: 取り方}。取り方は関数の
# 選択肢そのもので、名前には接頭辞 `valid_` を付ける——分母を名前で引く `base_of` が他のモードの条件名と取り違えない
# ため（足した当時は `--inner-cv` の `rows` / `months` と衝突した・#968 で退役）。M-6・M-1 にこの軸は無いので測らない。
VALID_SPLIT_CONDS: dict[str, str] = {f"valid_{s}": s for s in _VALID_SPLIT_CHOICES}
VALID_SPLIT_BASE_COND = f"valid_{_M2_VALID_SPLIT}"
VALID_SPLIT_MODELS = ["xgb_m2"]

# M-2 の行の抽出の割合を比べるモード（`--subsample`・#989）。**基準は本番の構成**（M-2 本体の
# `macro_gbdt._SUBSAMPLE`）で、書き写さずにそこから取る。条件名は {名前: 割合}。**条件は事前登録した 0.8 / 1.0 の
# 2つに固定する**（#987 の 10/18 のコメント・ADR-0050）。本番が2つのどちらでもなくなったら `build_conditions` が
# 止める（分母が本番でなくなる）。名前に接頭辞 `subsample_` を付けるのは、分母を名前で引く `base_of` が他のモードの
# 条件名と取り違えないため。M-6・M-1 にこの軸は無いので測らない。
SUBSAMPLE_CONDS: dict[str, float] = {"subsample_0.8": 0.8, "subsample_1.0": 1.0}
SUBSAMPLE_BASE_COND = f"subsample_{float(_M2_SUBSAMPLE)}"
SUBSAMPLE_MODELS = ["xgb_m2"]

# 学習 fold だけから指数群×ラベル窓の重なりを落とすモード（`--train-exclude-index`・#1068）。**基準は本番の構成**
# （全行で学習する `keep_index`）。名前に `_index` を付けるのは、分母を名前で引く `base_of` が `--de-exclude` の
# `keep` / `exclude` と取り違えないため。パネルは2条件で同一で、違うのは CV の学習側の連結だけ。
TRAIN_EXCLUDE_INDEX_CONDS: dict[str, bool] = {"keep_index": False, "exclude_index": True}
TRAIN_EXCLUDE_INDEX_BASE_COND = "keep_index"
TRAIN_EXCLUDE_INDEX_MODELS = ["xgb_m2", "elasticnet"]
# 落とす群（台帳の公表・群の種類）。2022 前例の最初の指定どおり（ITT）。
TRAIN_EXCLUDE_INDEX_GROUP = ("topix-2022-10", "transition")

# 規模で中立化した順位を比べるモード（`--size-neutral`・#970）。**基準は予測そのまま（`raw`）**＝M-2 の本番。
# M-6 の本番は 2026-10-18 から `size_neutral`（#995）で、M-6 では差の符号を反転して読む。
# 予測の後処理で条件を作る（リスク軸と同じ形）＝2条件は同じ `Cond` を共有し、CV は1回。`size_neutral` は
# 月ごとの断面で予測を log(時価総額) へ OLS で回帰した残差を予測として使う（#957 の 10/16 の試算の形）。
# 対象は M-2 / M-6（#957 の偏りはこの2つ）。M-1 はパネルが別物（strict）なので測らない。
SIZE_NEUTRAL_CONDS: tuple[str, ...] = ("raw", "size_neutral")
SIZE_NEUTRAL_BASE_COND = "raw"
SIZE_NEUTRAL_MODELS = ["xgb_m2", "elasticnet"]
# 規模の偏りを並べる分位（#947・#951 の「時価総額の十分位」と同じ数）。
SIZE_DECILES = 10
# 予測の後処理で条件を作るモード。CV は `Cond` ごとに1回で、種ごとの成績（変換前の μ̂ のもの）を
# 条件の変換で測り直す（#962）ので、種ごとの残差を受け取る。
SEED_RESCORED_MODES = ("risk_axis", "size_neutral")
# 月平均除去が届いたかの許容（`demean_reach_problems`）。素の側は「全部0」だけを弾き、除去した
# 側は浮動小数の丸めを十分に上回る幅で 0 とみなす（どちらの値も実行時に出力と JSON へ出る）。
DEMEAN_RAW_MIN = 1e-12
DEMEAN_TOL = 1e-9

# リスク軸モード（`--risk-axis`・#709）。**基準は本番の既定（`r2`）**——この軸は母集団も
# μ̂ も動かさない（R は学習に一切入らず、最後に `U = μ − λR` の順位を作るときだけ使う）ので、
# 「本番から動かすとどうなるか」を見る形にする（`--max-features` / `--demean-target` と同じ）。
#
# なぜこの軸を測るのか: #615 でマクロ特徴量は**どの入れ方をしても月内の順位を改善しない**と
# 確定した。機構は「マクロ系列は月末の週の値なので同じ月の全銘柄でほぼ同一＝月内の順位を
# 直接は動かせない」であり、**これはリスク軸には当たらない**（`r_macro` の β は per-stock で
# 同じ月でも銘柄ごとに値が変わる）。マクロが効く余地は μ 側ではなく R 側に残っている。
#
# `mu_only`（リスクを引かない）を分母ではなく条件として置くのは、**「そもそもリスクを引く
# ことが効いているのか」が一度も測られていない**から——既存6モードの rank-IC はすべて μ̂
# だけの順位で、本番が出している `U` の並びは測定の外にあった。同じパネル・同じ CV で測れる
# ので追加費用はほぼゼロ。
RISK_CONDS: dict[str, str | None] = {"mu_only": None, "r2": "r2", "r_macro": "r_macro"}
RISK_NO_AXIS = "mu_only"
# M-1 の事前登録（ADR-0050 の 2026-09-21 追記・#815 で尺度だけ raw へ）の分母（当時の本番の並び λ=1.0・r2）。
# **分母そのものは `risk_base_cond` が画面プラグインの既定から導出する**。#1040（2026-10-29）で M-1 の既定 λ が 0 に
# なったので、いまの M-1 の分母は M-6 と同じ `mu_only` で、`--lambdas` を明示して回す（`gate:risk-axis`）。
# この定数は判定行の既定の分母名（`verdict_text`）と記録のために残す。
RISK_BASE_COND = "r2"
# 既定のモデルは M-1 だけ。#807 で M-6 も画面に U = μ̂ − λR の並びを持ったが、**本番の λ が 0**
# なので本番の並びは `mu_only` であり、#1040 より前の M-1（λ=1.0・r2）と分母が違った。分母が違うモデルは
# 同時に測れない（`risk_base_cond` が止める）ので、M-6 を既定へ足すと `--models` を渡さない
# `gate:risk-axis` が止まる。M-6 は `--models elasticnet --lambdas … --risk-scale raw` で別に回す（#808）。
# M-2 も分母が `r_macro@1.0`（当時の画面の既定 λ=1.0 × R_macro）で、`--models xgb_m2` で別に回す（#814）。
# #1112（2026-11-06）で M-2 の既定 λ も 0 になり、いまは M-1・M-2・M-6 の分母がすべて `mu_only`。
RISK_MODELS = ["risk_return"]
# U を画面へ出すプラグイン（λ と横軸の既定の唯一の源）。**`MODEL_SPECS` の設定元とは別物**——
# M-6 のパネル設定は M-2（`macro_gbdt`）から借りているので、そちらから λ を取ると M-6 を
# M-2 の既定 λ=1.0 で黙って測る（#808 で見つけた。数値はもっともらしく出るので失敗として現れない）。
RISK_LAMBDA_PLUGIN: dict[str, str] = {
    "risk_return": "macro_risk_return",
    "xgb_m2":      "macro_gbdt",
    "elasticnet":  "macro_enet",
}
# λ を明示したとき（`--lambdas`）の条件名の区切り。`r2@0.3` のように軸と λ を並べる。
RISK_LAMBDA_SEP = "@"
# R の尺度（`--risk-scale`）。`z` は月内 z-score（ADR-0050 決定3）、`raw` は画面と同じ生の R
# （`static/js/analysis.js` の `_u: r.mu_raw - lambda * r[axis]`）。**日中枠のジョブは M-1 も含めて
# 全て `raw` を明示する**（#815 で M-1 の 9/21 の形を走る前に置き換えた）。`z` は軸の質を同じ強さで
# 比べたいとき用に残し、既定を変えないのは `--risk-axis` 単体の意味を黙って変えないため。
RISK_SCALES = ("z", "raw")
RISK_SCALE_DEFAULT = "z"
# リスク調整後の指標を出す分位数。`oof_backtest` の既定と揃える（別の数にすると
# 素のリターン側の分位と読み比べられない）。
RISK_QUANTILES = 5

MODELS =["xgb_m2", "elasticnet"]
MODEL_LABELS = {"xgb_m2": "M-2(XGBoost)", "elasticnet": "M-6(ElasticNet)",
                "risk_return": "M-1(RiskReturn)"}
METRICS = (("rank_ic", "rank_ic_by_period"),
           ("short_side_spread", "short_side_spread_by_period"))
# 昇格ゲート: 2モデル × 2指標 = 4 検定を Bonferroni 補正。
N_TESTS = 4

# ── モデル → (config を持つプラグイン, run_one へ渡す推定器, パネル種別) ────────────
#
# **パネル種別が同じモデルだけがパネルを共有できる。** M-2/M-6 は `macro_enet.py:20` が
# 「`walk_forward_cv_monthly(min_train_months=6, step_months=3, embargo_months=12)` は M-2 と同値」
# と宣言しているので1枚を共有してよい。M-1 は `macro_nan_ok=False`（strict）で**母集団自体が
# 別物**なうえ `build_interactions=True`・BIC 特徴量選択が入るため、共有すると本番と違うものを
# 測る。推定器が "ols" なのは M-1 の CV が `fit_predict` を渡さない素の OLS だからで、
# `run_one` の MIN_TRAIN_MONTHS=6 / STEP_MONTHS=3 / embargo=LABEL_HORIZON_MONTHS は
# `macro_risk_return.py` の CV 呼び出しと完全に一致する（手続きを書き写していない）。
MODEL_SPECS: dict[str, tuple[str, str, str]] = {
    "xgb_m2":      ("macro_gbdt",        "xgb_m2",     "gbdt"),
    "elasticnet":  ("macro_gbdt",        "elasticnet", "gbdt"),
    "risk_return": ("macro_risk_return", "ols",        "m1"),
}
BASE_COND = "off"    # 比較の分母。窓モードでも「モメンタム無し」が基準


def _gbdt_default_fin_features() -> list[str]:
    """M-2 の本番の既定の財務特徴量（`params_schema()` から取り、書き写さない）。"""
    return coerce_params(get_plugin("macro_gbdt").params_schema(), {})["fin_features"]


def maxfeat_cond_name(n: int) -> str:
    """列数モードの条件名（`mf20` 等）。名前の作り方を1箇所に閉じる。"""
    return f"{MAXFEAT_BASE_PREFIX}{n}"


def build_conditions(windows: list[int] | None = None,
                    macro: bool = False,
                    interactions: bool = False,
                    max_features: list[int] | None = None,
                    fin_rows: bool = False,
                    demean_target: bool = False,
                    risk_axis: bool = False,
                    lambdas: list[float] | None = None,
                    models: list[str] | None = None,
                    fin_nan: bool = False,
                    de_exclude: bool = False,
                    fin_fill: bool = False,
                    size_neutral: bool = False,
                    valid_split: bool = False,
                    inner_cv_purge: bool = False,
                    subsample: bool = False,
                    train_exclude_index: bool = False,
                    earnings_yield: bool = False,
                    inner_cv_score: bool = False,
                    fin_drop: bool = False,
                    value_asof: bool = False,
                    macro_demean: bool = False,
                    fin_succession: bool = False,
                    fin_structural: bool = False,
                    fin_period: bool = False,
                    fin_rows_fallback: bool = False,
                    macro_drop: bool = False) -> dict[str, Cond]:
    """条件集合 {名前: Cond} を作る。

    26のモードがある。**同時に使えるのは1つだけ**（下記）:

      既定           … ADR-0045 の昇格ゲートと完全に同じ2条件（`off` / `on`・マクロは ON のまま）
      `windows`      … モメンタム無し ＋ 各窓（#592・ADR-0050）
      `macro`        … マクロ無し ＋ マクロ有り（#604）。モメンタムは既定 OFF に固定
      `interactions` … 交互作用なし ＋ あり（#615）。モメンタム OFF・マクロ ON に固定
      `max_features` … BIC の列数上限を振る（#615）。他の軸は本番構成に固定
      `fin_rows`     … 通期のみ ＋ 通期＋TTM（#424 子3）。他の軸は本番構成に固定
      `demean_target` … 素の目的変数 ＋ 月平均を引いた目的変数（#615）。他の軸は本番構成に固定
      `risk_axis`    … U = μ − λR の R を振る（#709）。**パネルは全条件とも本番構成で同一**
      `fin_nan`      … 財務の空欄の行を捨てる ＋ NaN で通す（#938・#916）。他の軸は本番構成に固定
      `de_exclude`   … 2業種の D/E を残す ＋ 空欄にする（#940・#927）。他の軸は本番構成に固定
      `fin_fill`     … 財務の空欄の行を捨てる ＋ 「無い」空欄を 0 で埋める（#950）。他の軸は本番構成に固定
      `size_neutral` … 予測そのまま ＋ 月ごとに log 時価総額の効果を除いた予測（#970）。`Cond` は2条件で同一
      `valid_split`  … M-2 の early stopping の検証集合を行で取る ＋ 月の塊で取る（#976）。**パネルは2条件で同一**・M-2 だけ
      `inner_cv_purge` … M-6 の内側 CV を月の塊で区切る ＋ 学習と検証の間に空白を空ける（#979）。**パネルは2条件で同一**・M-6 だけ
      `subsample`    … M-2 の行の抽出の割合 0.8 ＋ 1.0（#989）。**パネルは2条件で同一**・M-2 だけ
      `train_exclude_index` … 全行で学習 ＋ 学習 fold だけから G22 × ラベル窓の重なりを落とす（#1068）。**パネルは2条件で同一**
      `earnings_yield` … PER の列を使う ＋ 益利回り E/P へ差し替える（#1082）。他の軸は本番構成に固定
      `inner_cv_score` … M-6 の α・l1_ratio を内側 CV の二乗誤差で選ぶ ＋ rank-IC で選ぶ（#1116）。**パネルは2条件で同一**・M-6 だけ
      `fin_drop`     … 財務特徴量 25 列 ＋ 減価償却を外す ＋ 営業利益系と減価償却を外す（#1145）。他の軸は本番構成に固定
      `value_asof`   … 割安の 4 列を決算期末の株価で計算した値 ＋ 各月末の株価で作り直した値（#1420）。**行は2条件で同一**
      `macro_demean` … 財務＋マクロ ＋ 財務だけ ＋ 財務だけで目的変数から月平均を引く（#1421）。M-6 だけ・本番がマクロ有りのときだけ
      `fin_succession` … 株式移転の新会社の前年比を空欄のまま ＋ 前身から埋める（#1465）。他の軸は本番構成に固定
      `fin_structural` … 銀行・保険・売上の無い医薬品の空欄の行を捨てる ＋ 中央値で埋める（#1466）。他の軸は本番構成に固定
      `fin_period`  … 12 か月でない決算を今の VIEW のまま ＋ 年換算・ROE 系の Zスコアを空欄（#1478）。他の軸は本番構成に固定
      `fin_rows_fallback` … 通期のみ ＋ 通期＋空欄の無い TTM 行（#1530）。他の軸は本番構成に固定・M-2 と M-6 の両方が要る
      `macro_drop`  … マクロ 53 列 ＋ 鉱工業指数を外す ＋ 棄却した 7 列を外す（#1573）。**行は3条件で同一**・M-2 と M-6 の両方が要る

    `inner_cv_purge` / `inner_cv_score` / `valid_split` / `subsample` の `Cond` は2条件で違うが、違うのは CV へ渡す opts だけで、
    パネルの鍵からは外す（`panel_cond`）。`models` を渡したときはその軸を持つモデルだけであることを確かめる。
    `inner_cv_purge` は本番（`macro_enet._INNER_CV`）が分母の `months_purged` でなければ止める。`inner_cv_score` も
    本番（`macro_enet._INNER_SCORE`）が分母の `mse` でなければ止める。

    `size_neutral` も `risk_axis` と同じく `Cond` を動かさない（予測の後処理で条件を作る）。`models` を
    渡したときは M-2 / M-6 だけであることを確かめる（M-1 はパネルが別物）。

    **`risk_axis` だけは `Cond` を動かさない。** R はモデルの学習に一切入らず、CV が出した
    μ̂ の順位を作り直すときだけ使うので、パネル構築のパラメータではない。3条件とも同じ
    `Cond` を返すのは意図どおりで、呼び出し側はこれを見て**パネルと CV を1回に畳む**
    ——別々に回すと μ̂ が完全一致する保証が無く、軸の差と混ざる（#697 と同型）。
    `lambdas` を渡すと条件は `mu_only` ＋ 軸 × λ になる（`risk_specs`・#808）。これも全て同一の `Cond`。
    リスク軸では **`models` が必須**で、パネルの `use_macro` は各モデルの画面の既定から取る
    （`production_use_macro`・#815）。画面の並びを測るモードなので、μ̂ を作るパネルも画面と同じ構成にする。

    **2つ以上を同時に指定できない。** 母集団を動かしうる軸を2つ同時に振ると、どちらの
    効果かが分離できない——それは共通域制限をかけても解けない（共通域は「全条件で測れる
    銘柄」に揃えるだけで、条件間の差が2軸ぶん混ざっている事実は残る）。この分離不能こそ
    #592/#604 が指摘している当のもので、測る側で再現しては意味がない。

    `max_features` は ADR-0050 の実測で「母集団を動かさない」と確定しているが、**それでも
    他モードと併用させない**——動かさないのは M-1 の現行パネルでの実測であって、
    データが伸びれば変わりうる。併用を許す形にすると、変わった日に静かに交絡する。

    窓・列数はいずれも昇順に並べ、重複は落とす（同じ値を2回測っても検定数だけが増えて
    alpha が不当に厳しくなる）。
    """
    modes = [("--windows", bool(windows)), ("--macro", macro),
             ("--interactions", interactions), ("--max-features", bool(max_features)),
             ("--fin-rows", fin_rows), ("--demean-target", demean_target),
             ("--risk-axis", risk_axis), ("--fin-nan", fin_nan), ("--de-exclude", de_exclude),
             ("--fin-fill", fin_fill),
             ("--size-neutral", size_neutral), ("--valid-split", valid_split),
             ("--inner-cv-purge", inner_cv_purge), ("--subsample", subsample),
             ("--train-exclude-index", train_exclude_index), ("--earnings-yield", earnings_yield),
             ("--inner-cv-score", inner_cv_score), ("--fin-drop", fin_drop),
             ("--value-asof", value_asof), ("--macro-demean", macro_demean),
             ("--fin-succession", fin_succession), ("--fin-structural", fin_structural),
             ("--fin-period", fin_period), ("--fin-rows-fallback", fin_rows_fallback),
             ("--macro-drop", macro_drop)]
    picked = [name for name, on in modes if on]
    if len(picked) > 1:
        raise ValueError(
            f"{' と '.join(picked)} は同時に指定できません（母集団を動かしうる軸を2つ同時に"
            "振ると、共通域へ制限してもどちらの効果か分離できない）")
    if lambdas and not risk_axis:
        raise ValueError("--lambdas は --risk-axis と一緒にしか使えません（λ はリスク軸の係数）")
    if risk_axis:
        # **全条件が本番構成の同一 `Cond`**（上の docstring を参照）。軸と λ は
        # `risk_specs` が持ち、パネルには現れない。`use_macro` は画面の既定から取る（#815）——
        # `Cond` の既定 True のままだった間は、M-1（本番は OFF）をマクロ込みのパネルで黙って測った。
        # モデルを渡さない呼び出しは止める。M-1 の既定へ倒すと、今度は M-2/M-6（本番は ON）を
        # マクロ無しで黙って測る形になる。
        if not models:
            raise ValueError("--risk-axis のパネルはモデルの画面の use_macro 既定で作る。"
                             "build_conditions に models を渡してください（#815）")
        use_macro = production_use_macro(models)
        return {name: Cond(False, MOM_WINDOW, use_macro) for name in risk_specs(lambdas)}
    if macro:
        return {name: Cond(False, MOM_WINDOW, use_macro)
                for name, use_macro in MACRO_CONDS.items()}
    if interactions:
        # モメンタムは OFF・マクロは ON に固定する。マクロを切ると交互作用の相手が
        # 消えて軸そのものが無くなる（`build_interactions=True` でも交差項が作られない）。
        return {name: Cond(False, MOM_WINDOW, True, build_inter)
                for name, build_inter in INTERACTION_CONDS.items()}
    if max_features:
        ns = sorted({int(n) for n in max_features})
        if any(n < 1 for n in ns):
            raise ValueError(f"列数上限は1以上の整数で指定してください: {ns}")
        return {maxfeat_cond_name(n): Cond(False, MOM_WINDOW, True, True, n) for n in ns}
    if fin_rows:
        # 行の基準だけを差し替える。他の軸はすべて本番構成（モメンタム OFF・マクロ ON・
        # 交互作用と列数はプラグインの既定）＝決定9 は「本番の断面に TTM を足すか」を問う。
        return {src: Cond(False, MOM_WINDOW, fin_rows=src) for src in FIN_ROWS_CONDS}
    if fin_rows_fallback:
        # `fin_rows` の TTM 側から、空欄のある TTM 行を除くだけ（#1530）。他の軸はすべて本番構成。
        if models and set(models) != set(TTM_FALLBACK_MODELS):
            raise ValueError(f"--fin-rows-fallback は M-2 と M-6（{', '.join(TTM_FALLBACK_MODELS)}）を必ず両方測る。採否は"
                             "両方の結果で決め、M-1 はパネルが別物（#1530・docs/prereg/ttm-fallback.md）")
        return {name: Cond(False, MOM_WINDOW, fin_rows="with_ttm" if fallback else "annual", ttm_fallback=fallback)
                for name, fallback in TTM_FALLBACK_CONDS.items()}
    if demean_target:
        # 目的変数だけを差し替える。他の軸はすべて本番構成（モメンタム OFF・マクロ ON・
        # 交互作用と列数はプラグインの既定・通期のみ）＝「本番の M-1 の学習目標を変えたら」を問う。
        return {name: Cond(False, MOM_WINDOW, demean_target=flag)
                for name, flag in DEMEAN_CONDS.items()}
    if fin_nan:
        # 財務の空欄の扱いだけを差し替える。他の軸はすべて本番構成（モメンタム OFF・マクロ ON・
        # 通期のみ・素の目的変数）＝「本番の M-2/M-6 で空欄の社を外さずに通したら」を問う。
        return {name: Cond(False, MOM_WINDOW, fin_nan_ok=flag)
                for name, flag in FIN_NAN_CONDS.items()}
    if de_exclude:
        # D/E を空欄にする業種だけを差し替える。他の軸はすべて本番構成＝「本番の M-2/M-6 で
        # 証券業・その他金融業の D/E を比較から外したら」を問う。
        return {name: Cond(False, MOM_WINDOW, de_null_industries=inds)
                for name, inds in DE_EXCLUDE_CONDS.items()}
    if fin_fill:
        # 「無い」空欄を 0 で埋めるかだけを差し替える。他の軸はすべて本番構成＝「本番の M-2/M-6 で
        # 無配・R&D の無い社を外さずに 0 として通したら」を問う。
        return {name: Cond(False, MOM_WINDOW, fin_fill=flag)
                for name, flag in FIN_FILL_CONDS.items()}
    if fin_succession:
        # 前身から前年比を埋めるかだけを差し替える。他の軸はすべて本番構成（#1465）。
        return {name: Cond(False, MOM_WINDOW, fin_succession=flag)
                for name, flag in FIN_SUCCESSION_CONDS.items()}
    if fin_structural:
        # 構造的な空欄を中央値で埋めるかだけを差し替える。他の軸はすべて本番構成（#1466）。
        return {name: Cond(False, MOM_WINDOW, fin_structural=flag)
                for name, flag in FIN_STRUCTURAL_CONDS.items()}
    if fin_period:
        # 12 か月でない決算の扱いだけを差し替える。他の軸はすべて本番構成（#1478）。
        return {name: Cond(False, MOM_WINDOW, fin_period=flag)
                for name, flag in FIN_PERIOD_CONDS.items()}
    if fin_drop:
        # 財務特徴量から外す列だけを差し替える。他の軸はすべて本番構成（#1145）。外す列が特徴量に無いと、
        # 何も外さずに「差なし」だけが残るので止める。
        names = {o["value"] for o in FIN_BASE_OPTIONS}
        unknown = sorted({col for cols in FIN_DROP_CONDS.values() for col in cols} - names)
        if unknown:
            raise ValueError(f"--fin-drop の外す列 {unknown} が財務特徴量（FIN_BASE_OPTIONS）に無い")
        # 分母の keep は本番の既定（M-2 の params_schema）。#1145 で 6 列を既定から外したので、そのままでは
        # 3 条件が同じ列で回って「差なし」だけが残る。測り直すなら keep を 25 列にする改修を先にする。
        already = sorted({col for cols in FIN_DROP_CONDS.values() for col in cols}
                         - set(_gbdt_default_fin_features()))
        if already:
            raise ValueError(f"--fin-drop の外す列 {already} は本番の既定の財務特徴量に無い（#1145 で外し済み）。"
                             "keep が既に外した側なので比べても差は出ない")
        others = [m for m in (models or []) if m not in FIN_DROP_MODELS]
        if others:
            raise ValueError(f"--fin-drop は M-2 / M-6（{', '.join(FIN_DROP_MODELS)}）だけを測る。"
                             f"{', '.join(others)} は BIC が列を選ぶ（#1145）")
        return {name: Cond(False, MOM_WINDOW, fin_drop=cols) for name, cols in FIN_DROP_CONDS.items()}
    if earnings_yield:
        # PER の列を E/P に差し替えるかだけ。他の軸はすべて本番構成（#1082）。**割安の指標だけは両側とも決算期末の株価の
        # 値に固定する**——各月末の株価で計算すると `per` の列は必ず E/P になり、2条件が同じ値になる（#1420）。
        return {name: Cond(False, MOM_WINDOW, earnings_yield=flag, value_asof=False)
                for name, flag in EARNINGS_YIELD_CONDS.items()}
    if value_asof:
        # 割安の 4 列を各月末の株価で作り直すかだけ。他の軸はすべて本番構成（#1420）。
        if models and set(models) != set(VALUE_ASOF_MODELS):
            raise ValueError(f"--value-asof は M-2 と M-6（{', '.join(VALUE_ASOF_MODELS)}）を必ず両方測る。採否は両方の結果で"
                             "決め、M-1 は交差項を持つので作り直した列と食い違う（#1420・docs/prereg/value-asof.md）")
        return {name: Cond(False, MOM_WINDOW, value_asof=flag) for name, flag in VALUE_ASOF_CONDS.items()}
    if macro_demean:
        # `use_macro` と `demean_target` を組で振る（#1421）。2軸だが、分母と候補の差は「マクロ列を月平均の差し引きで
        # 置き換える」の1つで、対照 `fin_raw` が片方だけ動かした条件になる。
        others = [m for m in (models or []) if m not in MACRO_DEMEAN_MODELS]
        if others:
            raise ValueError(f"--macro-demean は M-6（{', '.join(MACRO_DEMEAN_MODELS)}）だけを測る。{', '.join(others)} は"
                             "対象外（M-1 の本番はマクロ無し、M-2 は木なのでマクロ列が順位に直接効く・#1421）")
        if not production_use_macro(MACRO_DEMEAN_MODELS):
            raise ValueError("M-6 の本番がマクロ無しです。--macro-demean の分母 macro_raw が本番でなくなるので測れない（#1421）")
        return {name: Cond(False, MOM_WINDOW, use_macro, demean_target=demean)
                for name, (use_macro, demean) in MACRO_DEMEAN_CONDS.items()}
    if macro_drop:
        # マクロ特徴量から外す列だけを差し替える。他の軸はすべて本番構成（#1573）。
        if models and set(models) != set(MACRO_DROP_MODELS):
            raise ValueError(f"--macro-drop は M-2 と M-6（{', '.join(MACRO_DROP_MODELS)}）を必ず両方測る。採否は両方の結果で"
                             "決め、M-1 の既定からは外し済み（#1573・docs/prereg/macro-drop.md）")
        if not production_use_macro(MACRO_DROP_MODELS):
            raise ValueError("M-2・M-6 の本番がマクロ無しです。--macro-drop の分母 macro_all が本番でなくなるので測れない（#1573）")
        # 分母は本番の既定（M-2 の params_schema）。外した後に回すと、3 条件が同じ列になって「差なし」だけが残る。
        gone = [c for c in MACRO_DROP_CONDS[MACRO_DROP_CANDIDATE_COND] if c not in macro_names_for("gbdt")]
        if gone:
            raise ValueError(f"--macro-drop の外す列 {gone} は本番の既定のマクロ特徴量に無い（#1573 で外し済み）。"
                             "macro_all が既に外した側なので比べても差は出ない")
        return {name: Cond(False, MOM_WINDOW, macro_drop=cols) for name, cols in MACRO_DROP_CONDS.items()}
    if valid_split:
        # M-2 の early stopping の検証集合の取り方だけを差し替える。他の軸はすべて本番構成。パネルは2条件で同一
        # （`panel_cond`）。M-6・M-1 にこの軸は無い（#976）。
        others = [m for m in (models or []) if m not in VALID_SPLIT_MODELS]
        if others:
            raise ValueError(
                f"--valid-split は M-2（{', '.join(VALID_SPLIT_MODELS)}）だけを測る。{', '.join(others)} に"
                "この軸は無く、同じ CV を2回回すだけになる（#976）")
        return {name: Cond(False, MOM_WINDOW, valid_split=split)
                for name, split in VALID_SPLIT_CONDS.items()}
    if subsample:
        # M-2 の行の抽出の割合だけを差し替える。他の軸はすべて本番構成（検証集合も本番の取り方）。パネルは2条件で
        # 同一（`panel_cond`）。M-6・M-1 にこの軸は無い（#989）。
        others = [m for m in (models or []) if m not in SUBSAMPLE_MODELS]
        if others:
            raise ValueError(
                f"--subsample は M-2（{', '.join(SUBSAMPLE_MODELS)}）だけを測る。{', '.join(others)} に"
                "この軸は無く、同じ CV を2回回すだけになる（#989）")
        if SUBSAMPLE_BASE_COND not in SUBSAMPLE_CONDS:
            raise ValueError(
                f"--subsample の分母は本番の M-2 の割合のはずだが、本番（macro_gbdt._SUBSAMPLE）は {_M2_SUBSAMPLE} で、"
                f"事前登録した条件（{', '.join(f'{v}' for v in SUBSAMPLE_CONDS.values())}）に無い。本番と比べているつもりで"
                "別物を比べるので止める（#989）")
        return {name: Cond(False, MOM_WINDOW, subsample=rate)
                for name, rate in SUBSAMPLE_CONDS.items()}
    if train_exclude_index:
        # 学習 fold の行を落とすかだけを差し替える。他の軸はすべて本番構成。パネルは2条件で同一（`panel_cond`）。
        # M-1 はパネルが別物（strict）なので測らない（#1068）。
        others = [m for m in (models or []) if m not in TRAIN_EXCLUDE_INDEX_MODELS]
        if others:
            raise ValueError(
                f"--train-exclude-index は M-2 / M-6（{', '.join(TRAIN_EXCLUDE_INDEX_MODELS)}）だけを測る。"
                f"{', '.join(others)} はパネルが別物（#1068）")
        return {name: Cond(False, MOM_WINDOW, train_exclude_index=flag)
                for name, flag in TRAIN_EXCLUDE_INDEX_CONDS.items()}
    if inner_cv_purge:
        # M-6 の内側 CV に空白を入れるかだけを差し替える。他の軸はすべて本番構成。パネルは2条件で同一
        # （`panel_cond`）。M-2・M-1 にこの軸は無い（#979）。
        others = [m for m in (models or []) if m not in INNER_CV_PURGE_MODELS]
        if others:
            raise ValueError(
                f"--inner-cv-purge は M-6（{', '.join(INNER_CV_PURGE_MODELS)}）だけを測る。{', '.join(others)} に"
                "この軸は無く、同じ CV を2回回すだけになる（#979）")
        base_split = INNER_CV_PURGE_CONDS[INNER_CV_PURGE_BASE_COND]
        if _M6_INNER_CV != base_split:
            raise ValueError(
                f"--inner-cv-purge の分母は本番の M-6 の区切り方のはずだが、本番（macro_enet._INNER_CV）は "
                f"{_M6_INNER_CV}、分母は {base_split}。本番と比べているつもりで別物を比べるので止める（#979・#968）")
        return {name: Cond(False, MOM_WINDOW, inner_cv=split)
                for name, split in INNER_CV_PURGE_CONDS.items()}
    if inner_cv_score:
        # M-6 の α・l1_ratio を選ぶ基準だけを差し替える。他の軸（内側 CV の区切り方を含む）はすべて本番構成。
        # パネルは2条件で同一（`panel_cond`）。M-2・M-1 にこの軸は無い（#1116）。
        others = [m for m in (models or []) if m not in INNER_CV_SCORE_MODELS]
        if others:
            raise ValueError(
                f"--inner-cv-score は M-6（{', '.join(INNER_CV_SCORE_MODELS)}）だけを測る。{', '.join(others)} に"
                "この軸は無く、同じ CV を2回回すだけになる（#1116）")
        base_score = INNER_CV_SCORE_CONDS[INNER_CV_SCORE_BASE_COND]
        if _M6_INNER_SCORE != base_score:
            raise ValueError(
                f"--inner-cv-score の分母は本番の M-6 の選ぶ基準のはずだが、本番（macro_enet._INNER_SCORE）は "
                f"{_M6_INNER_SCORE}、分母は {base_score}。本番と比べているつもりで別物を比べるので止める（#1116）")
        return {name: Cond(False, MOM_WINDOW, inner_score=score)
                for name, score in INNER_CV_SCORE_CONDS.items()}
    if size_neutral:
        # 2条件とも本番構成の同一 `Cond`（パネルも CV も1回）。差は CV の後の予測の変換だけ。
        others = [m for m in (models or []) if m not in SIZE_NEUTRAL_MODELS]
        if others:
            raise ValueError(
                f"--size-neutral は M-2 / M-6（{', '.join(SIZE_NEUTRAL_MODELS)}）だけを測る。"
                f"{', '.join(others)} はパネルが別物（#970）")
        return {name: Cond(False, MOM_WINDOW) for name in SIZE_NEUTRAL_CONDS}
    if not windows:
        return {name: Cond(use_mom, MOM_WINDOW) for name, use_mom in CONDS.items()}
    ws = sorted({int(w) for w in windows})
    if any(w < 1 for w in ws):
        raise ValueError(f"モメンタム窓は1以上の整数で指定してください: {ws}")
    return {BASE_COND: Cond(False, MOM_WINDOW), **{f"mw{w}": Cond(True, w) for w in ws}}


def base_of(conds: dict[str, Cond], default_max_features: int | None = None) -> str:
    """比較の分母になる条件名を返す。

    **多くのモードでは「母集団が最も広い条件」が分母**になる（モメンタム無し／マクロ無し／
    交互作用無し）。縮む側を分母に置くと、母集団効果が「改善」として符号ごと出てしまう。

    **列数モードだけは原則が使えない**——`max_features` は列を選ぶだけで母集団を動かさない
    （ADR-0050 の実測）。そこで分母は**本番値**（プラグインの `params_schema()` 既定）に置き、
    「本番から動かすとどうなるか」を見る形にする。本番値が条件集合に無いときは最小値へ倒す
    （比較の向きが読み手に伝わればよく、どれを選んでも母集団は同じ）。

    行の基準モードの分母も**本番の構成**（`annual`）。TTM を足したときに本番から何が変わるかを見る。
    空欄のある TTM 行を通期へ戻すモード（#1530）の分母も同じ `annual`。
    目的変数モードの分母も**本番の構成**（`raw`）。この軸も母集団を動かさない。
    財務の空欄モードの分母も**本番の構成**（`drop`）。こちらは母集団を広げる側が本番ではないが、
    `drop` 側は `nan` 側に含まれる＝分母に置いた側が「母集団の狭い側」になる点に注意（共通域で揃える）。
    D/E の業種除外モードの分母も**本番の構成**（`keep`）。こちらは本番が母集団の広い側。
    空欄を 0 で埋めるモードの分母も**本番の構成**（#983 で `fill`・`plugins.macro_snapshots.FIN_FILL` から取る）。
    分母は母集団の広い側になった。条件名 `drop` は `--fin-nan` の分母と同じ名前なので、`FIN_FILL_BASE_COND` を
    `FIN_NAN_BASE_COND` より先に引く（後に置くと、`--fin-fill` の分母が黙って `drop` になる）。
    検証集合のモードの分母も**本番の構成**（`valid_` ＋ `macro_gbdt._VALID_SPLIT`）。この軸はパネルを動かさない。
    内側 CV の空白のモードの分母も**本番の構成**（`gap`＝`months_purged`・#968）。この軸もパネルを動かさない。
    内側 CV の選ぶ基準のモードの分母も**本番の構成**（`mse`・#1116）。この軸もパネルを動かさない。
    行の抽出の割合のモードの分母も**本番の構成**（`subsample_` ＋ `macro_gbdt._SUBSAMPLE`・#989）。この軸もパネルを動かさない。
    学習 fold の除外のモードの分母も**本番の構成**（全行で学習する `keep_index`・#1068）。この軸もパネルを動かさない。
    割安の指標の作り直しのモードの分母は**測った時点の本番**（決算期末の株価のまま `fixed`・#1420）。今の本番は `asof`
    （ADR-0089）。この軸は行を動かさない。
    マクロ列の置き換えのモードの分母も**本番の構成**（財務＋マクロ・素の目的変数 `macro_raw`・#1421）。
    マクロ列を外すモードの表の分母は**測った時点の本番**（53 列の `macro_all`・#1573）。採否だけは `drop_iip` と比べる
    （`macro_drop_decision`）。この軸は行を動かさない。
    規模の中立化のモードの分母も**本番の構成**（予測そのまま `raw`）。この軸もパネルを動かさない。
    リスク軸モードの分母も**本番の構成**だが、モデルごとに違う（M-1 は `r2`・M-6 は `mu_only`）ので
    ここでは決めない。`main` はリスク軸モードでは `risk_base_cond` を使う（#808）。
    """
    for cand in (BASE_COND, MACRO_BASE_COND, INTERACTION_BASE_COND, FIN_ROWS_BASE_COND,
                 DEMEAN_BASE_COND, RISK_BASE_COND, FIN_FILL_BASE_COND, FIN_NAN_BASE_COND,
                 DE_EXCLUDE_BASE_COND, SIZE_NEUTRAL_BASE_COND,
                 VALID_SPLIT_BASE_COND, INNER_CV_PURGE_BASE_COND, SUBSAMPLE_BASE_COND,
                 TRAIN_EXCLUDE_INDEX_BASE_COND, EARNINGS_YIELD_BASE_COND, INNER_CV_SCORE_BASE_COND,
                 FIN_DROP_BASE_COND, VALUE_ASOF_BASE_COND, MACRO_DEMEAN_BASE_COND, MACRO_DROP_BASE_COND,
                 FIN_SUCCESSION_BASE_COND, FIN_STRUCTURAL_BASE_COND, FIN_PERIOD_BASE_COND):
        if cand in conds:
            return cand
    prod = maxfeat_cond_name(default_max_features) if default_max_features else None
    if prod and prod in conds:
        return prod
    return sorted(conds, key=lambda k: int(k[len(MAXFEAT_BASE_PREFIX):]))[0]


def bonferroni_alpha(n_models: int, n_conds: int) -> float:
    """検定数から補正後 alpha を導出する（**定数を書き写さない**）。

    検定数 = モデル数 × 指標数 × 基準以外の条件数。既定（2モデル・2条件）では
    2×2×1 = 4 となり `ALPHA` と一致する。窓を5本振れば 2×2×5 = 20 検定になり
    alpha は 1/5 に締まる——**窓を同時に振ると「窓を選んだこと」自体が過剰適合になる**
    という docstring 冒頭の懸念を、判定側でも数として現す。
    """
    n_tests = max(n_models, 1) * len(METRICS) * max(n_conds - 1, 1)
    return 0.05 / n_tests
ALPHA = 0.05 / N_TESTS


# 既定の出力先の接尾辞。同じファイルへ上書きすると、あとから JSON を見たときに
# 「どの軸を測った結果か」が中身を読むまで分からない。窓モードは既定と同じファイルを使う
# （#592 以来の挙動で、ここで変えると過去の結果の置き場所が変わる）。
MODE_SUFFIX: dict[str, str] = {"default": "", "windows": "", "macro": "_macro",
                               "interactions": "_interactions", "max_features": "_maxfeat",
                               "fin_rows": "_fin_rows", "demean_target": "_demean",
                               "risk_axis": "_risk_axis", "fin_nan": "_fin_nan",
                               "de_exclude": "_de_exclude", "fin_fill": "_fin_fill",
                               "size_neutral": "_size_neutral",
                               "valid_split": "_valid_split", "inner_cv_purge": "_inner_cv_purge",
                               "subsample": "_subsample",
                               "train_exclude_index": "_train_exclude_index",
                               "earnings_yield": "_earnings_yield",
                               "inner_cv_score": "_inner_cv_score",
                               "fin_drop": "_fin_drop",
                               "value_asof": "_value_asof",
                               "macro_demean": "_macro_demean",
                               "fin_succession": "_fin_succession",
                               "fin_structural": "_fin_structural",
                               "fin_period": "_fin_period",
                               "fin_rows_fallback": "_fin_rows_fallback",
                               "macro_drop": "_macro_drop"}


def mode_of(windows: list[int] | None = None, macro: bool = False,
            interactions: bool = False, max_features: list[int] | None = None,
            fin_rows: bool = False, demean_target: bool = False,
            risk_axis: bool = False, fin_nan: bool = False, de_exclude: bool = False,
            fin_fill: bool = False, size_neutral: bool = False,
            valid_split: bool = False, inner_cv_purge: bool = False,
            subsample: bool = False, train_exclude_index: bool = False,
            earnings_yield: bool = False, inner_cv_score: bool = False,
            fin_drop: bool = False, value_asof: bool = False, macro_demean: bool = False,
            fin_succession: bool = False, fin_structural: bool = False,
            fin_period: bool = False, fin_rows_fallback: bool = False,
            macro_drop: bool = False) -> str:
    """測定モードの名前を返す（`build_conditions` と同じ引数から1箇所で導出する）。

    **#615 で足した2モードは、ここを持たないまま別モードの名前で出力されていた**——
    2026-09-15 の `--interactions` 本測定は JSON の `mode` が `"default"`、判定行が
    `REJECT (keep default use_momentum=False)` だった。測ったのは交互作用なのに、
    モメンタムの昇格ゲートの結果に見える。併用の検査は `build_conditions` が持つので、
    ここでは優先順を決めるだけでよい。
    """
    if macro:
        return "macro"
    if interactions:
        return "interactions"
    if max_features:
        return "max_features"
    if fin_rows:
        return "fin_rows"
    if fin_rows_fallback:
        return "fin_rows_fallback"
    if demean_target:
        return "demean_target"
    if risk_axis:
        return "risk_axis"
    if fin_nan:
        return "fin_nan"
    if de_exclude:
        return "de_exclude"
    if fin_fill:
        return "fin_fill"
    if fin_succession:
        return "fin_succession"
    if fin_structural:
        return "fin_structural"
    if fin_period:
        return "fin_period"
    if earnings_yield:
        return "earnings_yield"
    if fin_drop:
        return "fin_drop"
    if value_asof:
        return "value_asof"
    if macro_demean:
        return "macro_demean"
    if macro_drop:
        return "macro_drop"
    if size_neutral:
        return "size_neutral"
    if valid_split:
        return "valid_split"
    if inner_cv_purge:
        return "inner_cv_purge"
    if inner_cv_score:
        return "inner_cv_score"
    if subsample:
        return "subsample"
    if train_exclude_index:
        return "train_exclude_index"
    return "windows" if windows else "default"


# 多条件・軸モードの判定文（見出し, 何も基準を上回らなかったときの文）。
# **どれも「既定をこう変えよ」とは言わない**——ここで出すのは母集団を揃えても差が残るかだけで、
# 既定を動かすかは実測を見てから決める。窓モードは「どの窓を既定にするか」を決める場ではなく
# （それを共通域抜きでやっていたのが #592 の指摘そのもの）、マクロ軸は「マクロを外せ」と言う場
# ではない（M-1 はマクロ×リスク-リターンで、外したらモデルの前提が消える・#604）。
_AXIS_VERDICTS: dict[str, tuple[str, str]] = {
    "macro": ("MACRO AXIS",
              "use_macro did not beat the no-macro baseline"),
    "interactions": ("INTERACTIONS AXIS",
                     "build_interactions did not beat the no-interaction baseline"),
    "max_features": ("MAX_FEATURES SCAN",
                     "no limit beat the baseline limit"),
    "windows": ("WINDOW SCAN",
                "no window beat the no-momentum baseline"),
    "fin_rows": ("FIN ROWS AXIS",
                 "with_ttm did not beat the annual-only baseline"),
    # 共通域は通期側の行の全部（annual 側 ⊂ ttm_fallback 側）。採否は事前登録の規則で読む——この行は差が残ったかだけを言う（#1530）。
    "fin_rows_fallback": ("FIN ROWS FALLBACK AXIS [incomplete TTM rows fall back to annual; judged by docs/prereg/ttm-fallback.md]",
                          "adding only the complete TTM rows did not beat the annual-only baseline"),
    "demean_target": ("DEMEAN TARGET AXIS",
                      "the month-demeaned target did not beat the raw target"),
    # 共通域は財務が揃った行だけ（drop 側 ⊂ nan 側）。空欄の社に予測が出る効果は raw の水準で読む（#938）。
    "fin_nan": ("FIN NAN AXIS [common domain = complete-financials rows only; read raw for blank rows]",
                "passing blank financials as NaN did not beat dropping them"),
    # 本番は D/E を残す側（母集団が広い側）。外した側の改善は母集団の縮みと混ざるので共通域で読む（#940）。
    "de_exclude": ("DE EXCLUDE AXIS",
                   "blanking D/E for the candidate industries did not beat keeping it"),
    # 共通域は埋める前から財務が揃っていた行だけ（drop 側 ⊂ fill 側）。広がった社の効果は raw で読む（#950）。
    # 分母は本番（#983 で `fill`）。分母が入れ替わったので、`subsample` と同じくどちらの向きでも読める形にした。
    # 共通域は差し替える前から per が入っていた行だけ（per 側 ⊂ ep 側）。広がった赤字の社の効果は raw で読む（#1082）。
    # 分母は本番（#950 で `ep`）。分母が入れ替わったので、`fin_fill` と同じくどちらの向きでも読める形にした。
    "earnings_yield": ("EARNINGS YIELD AXIS [common domain = rows with per; read raw for loss-making rows]",
                       "the other handling of per (raw per vs the split-adjusted earnings yield) "
                       "did not beat the production one"),
    # 共通域は 25 列が揃った行だけ（keep 側 ⊂ 外す側）。広がった社の効果は raw の水準と社数で読む（#1145）。
    "fin_drop": ("FIN DROP AXIS [common domain = rows complete on all 25 columns; read raw and companies for added rows]",
                 "dropping the op / da feature columns did not beat keeping all 25"),
    # 行は2条件で同一で、差は割安の 4 列の値だけ。採否は事前登録の規則で読む——この行は差が残ったかだけを言う（#1420）。
    "value_asof": ("VALUE ASOF AXIS [same rows on both sides; judged by docs/prereg/value-asof.md]",
                   "valuation features rebuilt at each month-end price did not beat the period-end-price ones"),
    # 分母は本番（財務＋マクロ・素の目的変数）。採否は事前登録の規則で読む——この行は差が残ったかだけを言う（#1421）。
    "macro_demean": ("MACRO DEMEAN AXIS [M-6 only; judged by docs/prereg/macro-demean.md]",
                     "dropping macro features (with or without the month-demeaned target) did not beat the "
                     "production configuration (macro features, raw target)"),
    # 行は3条件で同一。表の分母は測った時点の本番で、採否は `drop_iip` との差を事前登録の規則で読む（#1573）。
    "macro_drop": ("MACRO DROP AXIS [same rows on all sides; judged by docs/prereg/macro-drop.md]",
                   "dropping the gate-rejected macro features did not beat the production 53 columns"),
    # 共通域は埋める前から財務が揃っていた行（split 側 ⊂ linked 側・準備会社の行を除く）。戻った新会社は raw で読む（#1465）。
    "fin_succession": ("FIN SUCCESSION AXIS [common domain = rows complete without the predecessor link; read raw for linked successors]",
                       "the other handling of first-year growth after a stock transfer (blank vs linked to the predecessor) did not beat the production one"),
    # 共通域は埋める前から財務が揃っていた行（blank 側 ⊂ median 側）。広がった社は raw と群ごとの内訳で読む（#1466）。
    "fin_structural": ("FIN STRUCTURAL AXIS [common domain = rows complete before filling; read raw and the group breakdown for filled firms]",
                       "the other handling of structural blanks of banks / insurers / no-revenue pharma (drop the rows vs "
                       "fill with the trailing 12-month median) did not beat the production one"),
    # 共通域は 12 か月でない行を外した側（adjusted 側 ⊂ as_is 側）。成長率が直った翌年の行は共通域の中で値が変わる（#1478）。
    "fin_period": ("FIN PERIOD AXIS [common domain = rows without a non-12-month ROE; growth after a short period is annualized]",
                   "the other handling of non-12-month fiscal periods (as the VIEW computes them vs annualized growth "
                   "and blank ROE z-scores) did not beat the production one"),
    "fin_fill": ("FIN FILL AXIS [common domain = rows complete before filling; read raw for filled rows]",
                 "the other handling of no-dividend / no-R&D blanks (fill with 0 vs drop the rows) "
                 "did not beat the production one"),
    # 分母は本番（#987 で `valid_months`）。パネルは2条件で同一で、差は M-2 の early stopping の検証集合だけ
    # （#976）。分母が入れ替わったので、`subsample` と同じくどちらの向きでも読める形にした。
    "valid_split": ("VALID SPLIT AXIS [M-2 only; same panel on both sides]",
                    "the other early-stopping validation set did not beat the production one"),
    # 分母は本番（`macro_gbdt._SUBSAMPLE`・#987 で 1.0）。パネルは2条件で同一で、差は M-2 の行の抽出の割合だけ（#989）。
    # 本番を切り替えても読めるよう、向きを決めない言い方にした（#964 の `inner_cv` と同じ）。
    "subsample": ("SUBSAMPLE AXIS [M-2 only; same panel on both sides]",
                  "the other row-subsampling rate did not beat the production rate"),
    # 分母は本番（#968 で `gap`＝`months_purged`）。パネルは2条件で同一で、差は M-6 の内側 CV の空白だけ（#979）。
    # #968 の前は分母が `nogap` で「空白を空けても月の塊を上回らない」と書いていたが、分母が入れ替わったので
    # 「空白を外しても上回らない」の向きにした。
    "inner_cv_purge": ("INNER CV PURGE AXIS [M-6 only; same panel on both sides]",
                       "removing the label-horizon gap between the inner training and validation months "
                       "did not beat the production purged month blocks"),
    # 分母は本番（`macro_enet._INNER_SCORE`・`mse`）。パネルは2条件で同一で、差は M-6 の α・l1_ratio を選ぶ基準だけ（#1116）。
    # 採否は事前登録（docs/prereg/m6-inner-score.md）の規則で読む——この行は差が残ったかだけを言う。
    "inner_cv_score": ("INNER CV SCORE AXIS [M-6 only; same panel on both sides; judged by docs/prereg/m6-inner-score.md]",
                       "the other inner-CV selection criterion for alpha / l1_ratio did not beat the production one"),
    # CV は1回で、差は予測の変換だけ。共通域は時価総額のある行（無い行は両条件から落とす・#970）。
    "size_neutral": ("SIZE NEUTRAL AXIS [same CV; rows without market cap dropped from both sides]",
                     "removing the log market cap effect per month did not beat the raw prediction"),
    # パネルと評価域は2条件で同一で、差は学習 fold から落とす行だけ（#1068）。
    "train_exclude_index": ("TRAIN EXCLUDE INDEX AXIS [same panel and test rows; G22 label-window rows "
                            "dropped from training folds only]",
                            "dropping the G22 label-window rows from training did not beat training on all rows"),
    # 分母はモデルで違う（M-1 は r2・M-6 は mu_only・#808）ので名前を差し込む。
    "risk_axis": ("RISK AXIS",
                  "no risk condition beat the production ordering ({base})"),
}
# `--risk-base` で分母を上書きした run の文（#816）。「production」と書くと画面の既定と取り違える。
_RISK_OVERRIDE_NONE = "no risk condition beat the base ordering ({base})"
# マクロ軸で分母が「マクロ有り」（M-6 の本番）の run の文（#809）。M-1 の文（no-macro baseline）の
# ままだと、外した側（nomacro）を基準にしたように読める。
_MACRO_ON_BASE_NONE = "removing macro (nomacro) did not beat the production configuration (macro)"


def verdict_text(mode: str, n_conds: int, passed: list[str], regressed: list[str],
                 base: str | None = None, production: str | None = None,
                 overridden: bool = False) -> str:
    """判定行の文言を組み立てる（出力の読み違いをテストで縛るために純関数にしてある）。

    窓モードは**窓が2本以上のときだけ** WINDOW SCAN になる（`--windows 12` は2条件で、
    既定ゲートと同じ PROMOTE/REJECT の文言になる）。これは切り出す前からの挙動で変えない。
    `base` はリスク軸モードの分母名（省略時は M-1 の `RISK_BASE_COND`）と、マクロ軸モードの分母名
    （`macro` のときだけ文が変わる・#809）。他モードでは使わない。
    `overridden` は分母を `--risk-base` で上書きした run で、判定行に分母と画面の既定の並び
    （`production`・条件に無ければ None）の両方を出す（#816）。
    """
    # 軸モードは判定文の表（`_AXIS_VERDICTS`）に載っているかで決める。名前を別に並べると、足したモードを
    # 書き漏らしたときにモメンタムの PROMOTE/REJECT の文言で出力され、例外は出ない（#976 で実際に踏んだ）。
    if ((mode in _AXIS_VERDICTS and mode != "windows")
            or (mode == "windows" and n_conds > 2)):
        head, none = _AXIS_VERDICTS[mode]
        if mode == "macro" and base == MACRO_ON_COND:
            none = _MACRO_ON_BASE_NONE
        if mode == "risk_axis":
            b = base or RISK_BASE_COND
            if overridden:
                head = f"{head} [base {b} overridden; screen default {production or '-'}]"
                none = _RISK_OVERRIDE_NONE
            none = none.format(base=b)
        verdict = (f"{head}: effects that survive the common-domain restriction: "
                   + ", ".join(passed)) if passed else (
                   f"{head}: {none} on the common (ym,ec) domain at the corrected alpha")
        if regressed:
            verdict += " | significantly WORSE: " + ", ".join(regressed)
        return verdict
    if passed:
        return "PROMOTE (default use_momentum=True): " + ", ".join(passed)
    if regressed:
        return ("REJECT (keep default use_momentum=False): no improvement passed "
                "corrected alpha; significantly WORSE on " + ", ".join(regressed))
    return "REJECT (keep default use_momentum=False): no metric passed corrected alpha"


def _num(v, nd: int = 4) -> str:
    """None 安全な数値整形（欠測は '-'）。cp932 で落ちる記号は使わない。"""
    if v is None:
        return "-"
    return f"{v:+.{nd}f}" if isinstance(v, float) else str(v)


def seed_spread_line(seeds: dict) -> str:
    """種ごとの rank-IC と short_side_spread の幅を 1 行にする（#955）。

    平均する前の 1 回ごとの揺れの大きさで、条件の差（diff）と見比べるための目安。
    """
    def span(vals: list) -> str:
        v = [x for x in vals if x is not None]
        if not v:
            return "-"
        return f"min={_num(min(v))} max={_num(max(v))} range={_num(max(v) - min(v))}"

    scored_on = f" (scored on {seeds['scored_on']} per seed)" if seeds.get("scored_on") else ""
    return (f"[seeds] n={seeds['n']} rank-IC by seed: {span(seeds['rank_ic_by_seed'])}"
            f" | short_side: {span(seeds['short_side_spread_by_seed'])}{scored_on}")


def risk_axis_seeds(seeds: dict, seed_parts: list, rmap: dict, lam: float,
                    standardize: bool) -> dict:
    """リスク軸の条件ごとに、種ごとの U の並びの rank-IC / short_side_spread を作り直す（#962）。

    リスク軸は μ̂ の CV を `Cond` ごとに 1 回だけ回し、条件ごとに U = μ̂ − λR へ変換する。
    `run_seeds` の `seeds` は**変換前の μ̂** の種ごとの成績なので、そのままだと全条件で同じ幅が
    出る（10/16 の `gate:risk-axis-m2` で 7 条件すべて同じ値）。種ごとの残差（`_seed_parts`）に
    同じ変換と `oof_backtest` を当て、条件の成績と同じ物差しで測り直す。`rmap` が空（`mu_only`）
    なら変換は恒等で、μ̂ の種ごとの成績をこの物差しで測ったものになる。
    """
    return rescore_seeds(
        seeds, seed_parts,
        lambda resid, meta: apply_risk_axis(resid, meta, rmap, lam, standardize=standardize)[:2],
        "U")


def rescore_seeds(seeds: dict, seed_parts: list, transform, scored_on: str) -> dict:
    """種ごとの残差に条件の変換を当て、rank-IC / short_side_spread を測り直す（#962・#970）。

    `transform(resid, meta) -> (resid, meta)` は条件の予測の後処理（リスク軸の U・規模の中立化）。
    予測の後処理で条件を作るモードは CV を `Cond` ごとに1回しか回さないので、`run_seeds` の `seeds`
    （変換前の μ̂ の種ごとの成績）のままだと全条件で同じ幅が出る。渡した dict は書き換えない。
    """
    ics, sss = [], []
    for resid, meta in seed_parts:
        rr, mm = transform(resid, meta)
        o = oof_backtest(rr, n_quantiles=RISK_QUANTILES, meta_by_ym=mm, rebalance_per_year=4)
        ics.append(o["rank_ic"]["mean"])
        sss.append(o.get("short_side_spread"))
    return {**seeds, "rank_ic_by_seed": ics, "short_side_spread_by_seed": sss,
            "scored_on": scored_on}


def _restrict_months(panel: tuple, yms: set) -> tuple:
    """パネル（samples / meta / ids / feats）を指定した月集合へ制限する。

    2条件で fold の位相を揃えるために使う（`walk_forward_cv_monthly` の test 月は月リストの
    先頭からの相対位置で決まるため、開始月が違うと 3ヶ月周期の別位相になる）。
    """
    s, m, i, feats = panel
    return ({ym: v for ym, v in s.items() if ym in yms},
            {ym: v for ym, v in m.items() if ym in yms},
            {ym: v for ym, v in i.items() if ym in yms},
            feats)


# 標準出力へ出す特徴量名の件数（#615）。JSON には全件残すので、ここは「1行に収まる範囲で
# 中身の見当がつく」ことだけを狙う。M-1 の本番は max_features=20 で、全部出すと折り返す。
_FEATURE_PREVIEW = 6


def _panel_stats(samples_by_ym: dict, ids_by_ym: dict, feats: list) -> dict:
    cos = {ec for ids in ids_by_ym.values() for ec in ids}
    return {
        "months": len(samples_by_ym),
        "samples": sum(len(v) for v in samples_by_ym.values()),
        "companies": len(cos),
        "n_features": len(feats),
        "first_ym": min(samples_by_ym) if samples_by_ym else None,
        "last_ym": max(samples_by_ym) if samples_by_ym else None,
    }


def _restrict(resid_by_ym: dict, oof_meta: dict, ids_by_ym: dict, keys: set) -> tuple:
    """residuals / meta を共通 (ym, ec) 集合へ制限して同順で組み直す。

    `build_snapshots(return_stock_ids=True)` と `walk_forward_cv_monthly(return_residuals=True)`
    は samples_by_ym[ym] のサンプル順を保存する（`_align` / `build_oof_meta` が依拠する既存
    契約）ため index で 1:1 突合できる。keys は `_align` が作った集合で NaN 行を含まないので、
    NaN は自動的に落ちる。
    """
    r2: dict[str, list] = {}
    m2: dict[str, list] = {}
    for ym, pairs in resid_by_ym.items():
        ids = ids_by_ym.get(ym, [])
        metas = oof_meta.get(ym, [])
        rr, mm = [], []
        for j, (yh, y) in enumerate(pairs):
            if j >= len(ids) or (ym, ids[j]) not in keys:
                continue
            rr.append((yh, y))
            mm.append(metas[j] if j < len(metas) else (ids[j], None))
        if rr:
            r2[ym] = rr
            m2[ym] = mm
    return r2, m2


def ttm_row_count(fins: dict[str, dict]) -> int | None:
    """「通期＋TTM」側が通期側より何行多いか（＝読めた TTM 行の数）。

    `fins` は {行の基準: fin_by_co}。両方が揃っていなければ None（比べていない）。
    **0 以下は「TTM 行が1件も読めていない」**——夜間の再構築が失敗して表が空でも、VIEW の通期側は
    `financial_metrics` と同じ行を返すので、比較は例外なく走って「差なし」になる（#424 子3）。
    """
    if not all(src in fins for src in FIN_ROWS_CONDS):
        return None
    n = {src: sum(len(rows) for rows in fins[src].values()) for src in FIN_ROWS_CONDS}
    return n["with_ttm"] - n["annual"]


def complete_ttm_rows(annual: dict, with_ttm: dict, features: list[str]) -> tuple[int, int]:
    """「通期＋TTM」側にだけある行（＝TTM 行）の数と、そのうち財務特徴量が全部そろった行の数（#1444）。

    財務特徴量が1つでも空欄の行は断面から落ちる。`per` を E/P に差し替える材料を通期からだけ読んでいた間は、
    TTM 行の E/P が1行も引けず、**TTM 行が1行も断面へ入らないまま例外なく走った**。渡すのは差し替え・0 埋めの
    後の財務（`build_fin_sources` の出力）。
    """
    have = {(ec, _iso(r.period_end)) for ec, rows in annual.items() for r in rows}
    ttm = [r for ec, rows in with_ttm.items() for r in rows if (ec, _iso(r.period_end)) not in have]
    return len(ttm), sum(1 for r in ttm if all(getattr(r, f, None) is not None for f in features))


def incomplete_ttm_keys(annual: dict, with_ttm: dict, features: list[str]) -> set[tuple[str, str]]:
    """財務特徴量が1つでも空欄の TTM 行の (社, 期末) の集合（#1530）。

    TTM 行は「通期＋TTM」側にだけある行（`complete_ttm_rows` と同じ見分け方）。**通期の行は空欄があっても入らない**——
    通期の行まで除くと、その社はさらに1年前の決算で測られる。渡すのは 0 埋め・差し替えの後の財務（`build_fin_sources`
    の出力）。月末の株価で計算する材料（`value_sources`）が無いことは見ない: 材料の無い行は落ちず、元の値のまま残る。
    """
    have = {(ec, _iso(r.period_end)) for ec, rows in annual.items() for r in rows}
    return {(ec, _iso(r.period_end)) for ec, rows in with_ttm.items() for r in rows
            if (ec, _iso(r.period_end)) not in have and any(getattr(r, f, None) is None for f in features)}


def fall_back_to_annual(annual: dict, with_ttm: dict, raw_with_ttm: dict, features: list[str]) -> tuple[dict, dict, int]:
    """空欄のある TTM 行を「通期＋TTM」の財務から除き、その月は直前の通期の行が選ばれるようにする（#1530）。

    戻り値は (特徴量の財務, 時価総額の行選びが読む埋める前の財務, 除いた行数)。候補から除けば、断面の行選び
    （`_find_applicable_fin`＝期末＋45 日で最新の行）がそのまま直前の通期の行を返す。**必ず両方から同じ行を除く**——片方
    だけだと、同じ社の同じ月で特徴量は通期・時価総額は TTM の決算になり、例外は出ない。並びは保ち、元は書き換えない。
    """
    dropped = incomplete_ttm_keys(annual, with_ttm, features)
    kept, raw_kept = ({ec: [r for r in rows if (ec, _iso(r.period_end)) not in dropped] for ec, rows in fins.items()}
                      for fins in (with_ttm, raw_with_ttm))
    return kept, raw_kept, len(dropped)


def lost_base_rows(panel_base: tuple, panel_cond: tuple) -> int:
    """基準のパネルにあって、条件のパネルに無い (ym, ec) の数（#1530）。パネルは `_build` の返り値。

    空欄のある TTM 行を通期へ戻す条件では必ず 0 になる: 通期の行は1行も除かず、残す TTM 行は財務特徴量が全部そろって
    いるので、どちらが選ばれても行は落ちない。**0 でなければ、空欄のある TTM 行がまだ選ばれている**（`--fin-rows` と
    同じものを測ることになる）。行数の合計では、TTM 行で新しく入る社の分と相殺して見えない。
    """
    ids_base, ids_cond = panel_base[2], panel_cond[2]
    return sum(len(set(ecs) - set(ids_cond.get(ym, []))) for ym, ecs in ids_base.items())


def _same_value(a, b) -> bool:
    """特徴量の値が同じか（nan 同士・None 同士は同じとみなす）。"""
    if a is None or b is None:
        return a is None and b is None
    if a == b:
        return True
    return isinstance(a, float) and isinstance(b, float) and a != a and b != b


def count_changed_rows(panel_a: tuple, panel_b: tuple) -> int:
    """両パネルに共通する (ym, ec) のうち、特徴量の値が1つでも違う行の数。

    パネルは `_build` の返り値 `(samples_by_ym, meta_by_ym, ids_by_ym, feats)`。特徴量は
    **列名で**突き合わせる（M-1 のように条件ごとに選ばれる列が違っても比べられる）。目的変数は
    行の基準では変わらないので見ない。

    **0 は「切替が断面に1行も届いていない」**——TTM 行が表にあっても、as-of の選び方などで
    1行も選ばれなければ両条件は同じパネルになり、「差なし」という結論だけが残る（#424 子3）。
    """
    sa, _ma, ia, fa = panel_a
    sb, _mb, ib, fb = panel_b
    changed = 0
    for ym, pairs_a in sa.items():
        pairs_b = sb.get(ym)
        if not pairs_b:
            continue
        rows_b = {ec: row for ec, (row, _tgt) in zip(ib.get(ym, []), pairs_b)}
        for ec, (row_a, _tgt) in zip(ia.get(ym, []), pairs_a):
            row_b = rows_b.get(ec)
            if row_b is None:
                continue
            va, vb = dict(zip(fa, row_a)), dict(zip(fb, row_b))
            if va.keys() != vb.keys() or not all(_same_value(va[k], vb[k]) for k in va):
                changed += 1
    return changed


def _row(o: dict) -> dict:
    q = o.get("quantile_returns") or []
    return {
        "rank_ic":           o["rank_ic"]["mean"],
        "rank_ic_std":       o["rank_ic"].get("std"),
        "rank_ic_neutral":   o.get("rank_ic_industry_neutral"),
        "short_side_spread": o.get("short_side_spread"),
        "short_side_hit":    o.get("short_side_hit_rate"),
        "bottom_q_return":   q[0] if q else None,
        "long_short_spread": o.get("long_short_spread"),
        "turnover":          o.get("effective_turnover"),
        "breakeven_bps":     o.get("breakeven_cost_bps"),
        "n_periods":         o.get("n_periods"),
    }


def _fmt_sig(sig: dict | None, alpha: float = ALPHA) -> str:
    """有意差の1行表示。**alpha は呼び出し側から渡す**（窓モードで検定数が変わるため）。"""
    if not sig:
        return "n/a (common test periods < 2)"
    p = sig.get("p_value")
    star = "SIG" if (p is not None and p < alpha) else "ns"
    return (f"diff={sig['mean']:+.4f} 95%CI[{sig['ci_lo']:+.4f},{sig['ci_hi']:+.4f}] "
            f"p={p if p is not None else float('nan'):.3f} n={sig['n_common']} "
            f"{star}(alpha={alpha:.5f})")


def macro_names_for(kind: str) -> list:
    """パネル種別が `use_macro=True` のときに使うマクロ系列名。

    **本番の `use_macro` の既定は見ない**（#615）。見ると、既定が OFF になった瞬間に
    `--macro` ゲートの `macro` 側まで空になり、**両側が同一条件になって「差なし」だけが
    残る**（ADR-0050 が繰り返し警告している「黙って同じものを比べる形」）。しかも数値は
    もっともらしく出るので、失敗として現れない。

    ON / OFF の切り分けを持つのは呼び出し側の `use_macro` 引数**だけ**である。この関数が
    本番から取るのは**系列の顔ぶれ**（`macro_features`）で、そこは既定が唯一の源のまま
    ——書き写すと本番が系列を増減したときに黙って別物を測る。
    """
    plugin_name = "macro_risk_return" if kind == "m1" else "macro_gbdt"
    params = coerce_params(get_plugin(plugin_name).params_schema(), {})
    return list(params["macro_features"])


def macro_base_cond(models: list[str]) -> str:
    """マクロ軸モードの分母＝**各モデルの本番の構成**の側の条件名（#809）。

    M-1 は #615 で `use_macro=False` になったので `nomacro`（母集団が広い側＝`MACRO_BASE_COND` とも
    一致し、9/6・9/20 の形は変わらない）。M-6 の本番は `macro`。**本番の構成はモデル自身の画面
    プラグイン（`RISK_LAMBDA_PLUGIN`）から取る**——`MODEL_SPECS` の設定元は M-6 で M-2 を指すので、
    そちらから取ると M-6 の既定を M-2 の既定で黙って代用する（#808 の λ と同じ罠）。

    **分母が違うモデルは同時に測れない**（判定の向きが1本の表で混ざる）ので止める。
    """
    wanted: dict[str, str] = {}
    for model in models:
        if model not in RISK_LAMBDA_PLUGIN:
            raise ValueError(f"{model} の画面プラグインが登録されていません（RISK_LAMBDA_PLUGIN）")
        params = coerce_params(get_plugin(RISK_LAMBDA_PLUGIN[model]).params_schema(), {})
        wanted[model] = MACRO_ON_COND if params["use_macro"] else MACRO_BASE_COND
    names = set(wanted.values())
    if len(names) > 1:
        raise ValueError(
            f"分母（本番の use_macro）がモデルで違います {wanted}。--models で1つずつ別々に回してください")
    return names.pop()


def production_use_macro(models: list[str]) -> bool:
    """リスク軸モードのパネルの `use_macro`＝各モデルの画面プラグインの既定（#815）。

    リスク軸は画面が出す並びを測るので、μ̂ を作るパネルも画面と同じ構成でなければならない。
    M-1 は #615 で OFF、M-2・M-6 は ON。導出は `macro_base_cond` と同じ（`RISK_LAMBDA_PLUGIN` の
    既定）で、書き写さない。既定がモデルで違えば1枚の `Cond` に畳めないので止まる。
    """
    return MACRO_CONDS[macro_base_cond(models)]


def panel_config_mismatches(models: list[str]) -> list[str]:
    """パネルを借りるモデルの設定が、自分の画面プラグインの既定とずれている項目を列挙する（#809）。

    `_build` は種別ごとに1枚のパネルを作り、設定は `MODEL_SPECS` の設定元から読む——M-6 は
    M-2（`macro_gbdt`）の設定で作られる。ここがずれると **M-6 を M-6 ではない構成で測り、数値は
    もっともらしく出る**。空リストなら健全（今は一致している）。比べるのは `Cond` が上書きしない
    項目だけ（`PANEL_CONFIG_KEYS`）。
    """
    problems = []
    for model in models:
        source = MODEL_SPECS[model][0]
        own = RISK_LAMBDA_PLUGIN.get(model, source)
        if own == source:
            continue
        a = coerce_params(get_plugin(source).params_schema(), {})
        b = coerce_params(get_plugin(own).params_schema(), {})
        for key in PANEL_CONFIG_KEYS:
            if a.get(key) != b.get(key):
                problems.append(f"{model}: {key} が {own} の既定と {source}（パネルの設定元）で違う")
    return problems


def _build(kind: str, args, prices_by_co, fin_by_co, companies, macro_cache,
           use_momentum: bool, mom_window: int, use_macro: bool = True,
           build_interactions: bool = True, max_features: int | None = None,
           demean_target: bool = False, fin_nan_ok: bool = False,
           fin_drop: tuple[str, ...] = (), value_sources: dict | None = None,
           macro_drop: tuple[str, ...] = ()) -> tuple:
    """種別の本番 config のまま、条件の軸だけ差し替えて構築する。

    `use_macro=False` はマクロ系列名を空にする（#604）——`macro_risk_return.execute` の
    `macro_names = list(macro_features) if use_macro else []` と同じ形。#615 で**本番の
    既定も OFF になった**ので、条件 `nomacro` のほうが本番構成と一致する。

    構造上は strict（`macro_nan_ok=False`）でこの軸が母集団を動かしうる（マクロ特徴量が
    0個なら「1つでも欠損したら断面を破棄」の条件が成立しない）。**だが実測では2回とも
    1行も動かなかった**——実データのマクロ系列は全期間揃っていて破棄が一度も発火しない
    （ADR-0050）。構造から推論せず測るための軸として、共通域で扱い続ける。

    `build_interactions=False` / `max_features` は #615 の切り分け用の軸。**どちらも M-1
    にしか効かない**——M-2/M-6 は交互作用を持たないのが本番構成で、BIC 選択も無い。
    引数が渡っても `kind != "m1"` なら無視する（種別の本番構成のほうが優先される）。

    **config は各プラグインの `params_schema()` から取り、ここへ書き写さない**（書き写すと
    本番が変わったときに黙って別物を測る）。種別ごとの差は本番コードの差そのもの:

      gbdt … `macro_nan_ok=True` / 交互作用なし（M-2・M-6 が共有）
      m1   … `macro_nan_ok=False`（strict）/ 交互作用あり / BIC 特徴量選択あり。
             `price_features` は渡さない（M-1 に px_* は無い・#446）

    M-1 の BIC 選択は**間引いた後のパネル**に対して行う。CV も同じパネルで回るので、
    「選んだ特徴量」と「評価に使う特徴量」が一致する（本番の順序と同じ）。

    `demean_target`（#615）は**間引いた後・BIC 選択の前**に掛ける。選択と学習の両方に
    効かせないと「目的変数を変えたら選ばれる列が変わるか」を測れない。月平均は学習が
    見る行（間引いた後）で取る。変換は種別を問わず掛かる（M-2/M-6 の目的変数も同じ素の
    リターン）が、既定で測るのは M-1 だけ（`DEMEAN_MODELS`）。

    `fin_nan_ok`（#938）は財務の空欄を NaN で通すか。**M-1 には効かせない**——M-1 は交差項を作り
    OLS で学習するので、NaN が入ると壊れる（`build_snapshots` の注意書き）。

    `fin_drop`（#1145）は財務特徴量から外す列。外した列は空欄の判定にも使わないので母集団が広がる。
    **M-1 には効かせない**（M-1 は BIC が列を選び、`--fin-drop` は M-2 / M-6 だけを測る）。

    `macro_drop`（#1573）はマクロ特徴量から外す列（残りの並びは変えない＝M-2 は列順に依存する・#457）。
    **M-1 には効かせない**（`--macro-drop` は M-2 / M-6 だけを測る）。

    `value_sources`（#1420）は割安の 4 列を各月末の株価で計算する材料（`load_value_sources`）。None なら元の値のまま。
    **M-1 には効かせない**（本番の M-1 は元の値を使う）。
    """
    plugin_name = "macro_risk_return" if kind == "m1" else "macro_gbdt"
    params = coerce_params(get_plugin(plugin_name).params_schema(), {})
    macro_names = [n for n in macro_names_for(kind) if kind == "m1" or n not in macro_drop] if use_macro else []
    extra = {} if kind == "m1" else {
        "price_features": list(params.get("price_features") or [])}
    samples_by_ym, meta_by_ym, _current, feats, ids_by_ym = build_snapshots(
        prices_by_co, fin_by_co, companies, macro_cache,
        [f for f in params["fin_features"] if kind == "m1" or f not in fin_drop], macro_names,
        use_momentum, mom_window, params["min_coverage"],
        # M-2/M-6 は交互作用を持たないのが本番構成なので、条件が True でも入れない。
        build_interactions=(kind == "m1" and build_interactions),
        macro_nan_ok=(kind != "m1"),
        fin_nan_ok=(kind != "m1" and fin_nan_ok),
        return_stock_ids=True,
        value_sources=None if kind == "m1" else value_sources,
        **extra,
    )
    s, m, i = _thin(samples_by_ym, meta_by_ym, ids_by_ym, args.stride)
    if demean_target:
        s = demean_target_by_month(s)
    if kind == "m1":
        # 列数上限は条件が指定したものを優先し、無ければプラグインの既定（本番値）。
        s, feats = _select_bic(s, feats, max_features or params["max_features"])
    return s, m, i, feats


def _select_bic(samples_by_ym: dict, feat_names: list, max_features: int) -> tuple:
    """M-1 の LassoLarsIC(BIC) 選択をかけ、選ばれた列だけのパネルへ絞る。

    選択そのものは `macro_risk_return._select_macro_features` を呼ぶ（`macro_snapshots.
    select_features_bic` への薄いラッパ）。**ここで BIC を書き直さない**——書き直すと
    本番の M-1 とは別のモデルを測ることになる（ADR-0041 の教訓）。

    サンプル順は保存する。`_restrict` / `_align` / `build_oof_meta` が
    `samples_by_ym[ym]` と `ids_by_ym[ym]` の index 1:1 対応に依拠しているため、
    ここで順序を崩すと共通 (ym,ec) 域の突合が静かに壊れる。
    """
    selected = get_plugin("macro_risk_return")._select_macro_features(
        samples_by_ym, feat_names, max_features=max_features)
    if not selected:
        raise SystemExit("BIC 選択で特徴量が1つも選ばれませんでした（パネルを確認）")
    idx = [feat_names.index(n) for n in selected]
    sel = {ym: [([row[i] for i in idx], tgt) for row, tgt in pairs]
           for ym, pairs in samples_by_ym.items()}
    return sel, selected


def demean_target_by_month(samples_by_ym: dict) -> dict:
    """各月の目的変数から、その月の全サンプルの算術平均を引いた**新しい**パネルを返す（#615）。

    全銘柄に共通する時系列の変動（相場全体の上げ下げ）を目的変数から消す。二乗誤差を
    「月の間」と「月の中」の成分に分けたとき、前者をちょうど消すのが算術平均である。

    **入力は書き換えない**（呼び出し側が raw の条件と同じオブジェクトを持っていても壊さない）。
    **月内の並び順と特徴量の行はそのまま保つ**——`_restrict` / `_align` / `build_oof_meta` が
    `samples_by_ym[ym]` と `ids_by_ym[ym]` の index 1:1 対応に依拠しているため。空の月は空のまま。
    """
    out: dict = {}
    for ym, pairs in samples_by_ym.items():
        if not pairs:
            out[ym] = []
            continue
        mean = sum(tgt for _row, tgt in pairs) / len(pairs)
        out[ym] = [(row, tgt - mean) for row, tgt in pairs]
    return out


def max_abs_month_mean(samples_by_ym: dict) -> float:
    """月ごとの目的変数の平均の絶対値の最大（空の月は数えない・全部空なら 0.0）。

    `--demean-target` が断面に届いたかを CV の前に確かめるための値。raw 側で 0 なら変換しても
    何も変わらず、demean 側で 0 でなければ変換が掛かっていない——どちらも「差なし」だけが残る。
    """
    means = [abs(sum(tgt for _row, tgt in pairs) / len(pairs))
             for pairs in samples_by_ym.values() if pairs]
    return max(means, default=0.0)


def demean_reach_problems(panel_means: dict[str, float], conds: dict[str, Cond]) -> list[str]:
    """`{"条件|種別": max_abs_month_mean}` から、変換が届いていないパネルを列挙する（#615）。

    空リストなら健全。**両方向を見る**——除去した側の月平均が0でなければ変換が掛かっておらず、
    素の側の月平均が全部0なら変換しても何も変わらない。どちらも両条件が同じパネルになり、
    エラーを出さずに「差なし」だけが残る（`count_changed_rows` は目的変数を見ないので拾えない）。
    """
    problems = []
    for key, v in panel_means.items():
        cond = key.split("|", 1)[0]
        if conds[cond].demean_target:
            if v > DEMEAN_TOL:
                problems.append(f"{key}: 月平均が0になっていない（max|mean|={v:.3e}）")
        elif v <= DEMEAN_RAW_MIN:
            problems.append(f"{key}: 素の目的変数の月平均が全部0（変換しても何も変わらない）")
    return problems


def macro_demean_reach_problems(feats_by_cond: dict[str, list[str]], macro_names: list[str]) -> list[str]:
    """`{条件: 列名}` から、マクロ列の出し入れがパネルに届いていない理由を列挙する（#1421）。空リストなら健全。

    分母はマクロ列を全部持ち、対照と候補は「分母からマクロ列だけを除いた列」をちょうど持つはず。ずれたまま走ると、
    マクロを外していない条件や財務の列まで違う条件を比べ、数値はもっともらしく出る。
    """
    if not macro_names:
        return ["マクロ系列の一覧が空"]
    macro = set(macro_names)
    base = feats_by_cond[MACRO_DEMEAN_BASE_COND]
    problems = []
    missing = [n for n in macro_names if n not in base]
    if missing:
        problems.append(f"{MACRO_DEMEAN_BASE_COND}: マクロ列が {len(missing)} 本無い（{', '.join(missing[:3])} …）")
    want = [f for f in base if f not in macro]
    if not want:
        problems.append(f"{MACRO_DEMEAN_BASE_COND}: 財務の列が無い")
    for cond, feats in feats_by_cond.items():
        if cond != MACRO_DEMEAN_BASE_COND and list(feats) != want:
            problems.append(f"{cond}: 列が「{MACRO_DEMEAN_BASE_COND} からマクロ列を除いたもの」と違う"
                            f"（{len(feats)} 本・想定 {len(want)} 本）")
    return problems


def macro_drop_reach_problems(panels: dict[str, tuple]) -> list[str]:
    """`{条件: (samples_by_ym, ids_by_ym, 列名)}` から、マクロ列を外す切り替えが届いていない理由を列挙する（#1573）。

    空リストなら健全。見るのは3つ:

      1. 各条件の列が「分母から、外す列だけを除いたもの」と並びまで一致する（外れていない列・巻き添えで消えた列）
      2. 月と社の並びが分母とちょうど同じ（マクロ列の空欄は行を落とさないので、行が動いたら別の理由が混ざっている）
      3. 外す列が、分母で 2 つ以上の値を取る（空か一定の列は、外しても学習が変わらず「差なし」だけが残る）
    """
    base_s, base_ids, base_feats = panels[MACRO_DROP_BASE_COND]
    problems = []
    for cond, (_s, ids, feats) in panels.items():
        want = [f for f in base_feats if f not in MACRO_DROP_CONDS[cond]]
        if list(feats) != want or len(base_feats) - len(want) != len(MACRO_DROP_CONDS[cond]):
            problems.append(f"{cond}: 列が「{MACRO_DROP_BASE_COND} から {len(MACRO_DROP_CONDS[cond])} 本を除いたもの」と違う"
                            f"（{len(feats)} 本・分母 {len(base_feats)} 本）")
        if ids != base_ids:
            problems.append(f"{cond}: 月と社の並びが {MACRO_DROP_BASE_COND} と違う")
    for name in MACRO_DROP_CONDS[MACRO_DROP_CANDIDATE_COND]:
        if name not in base_feats:
            continue                                    # 1 で挙げている
        j = list(base_feats).index(name)
        values = {row[j] for pairs in base_s.values() for row, _tgt in pairs
                  if row[j] is not None and math.isfinite(row[j])}
        if len(values) < 2:
            problems.append(f"{name}: {MACRO_DROP_BASE_COND} で {len(values)} 種類の値しか無い（外しても何も変わらない）")
    return problems


def between_month_share(samples_by_ym: dict, feats: list[str]) -> dict[str, float | None]:
    """列ごとに、全体の分散のうち「月平均の動き」が占める割合を返す（0〜1・#1421）。値が無い・動かない列は None。

    目的変数からだけ月平均を引いて財務の列はそのままにすると、係数は「月内の分散 ÷ 全体の分散」の分だけ縮む
    （1列のとき。マクロ列や月のダミーで吸収した場合との差はここから来る）。割合が小さければ、その差は無視できる。
    学習と同じく p1-p99 で外れ値を丸めてから測る（丸めないと、少数の外れ値が全体の分散を膨らませて割合が小さく出る）。
    """
    months = [ym for ym, pairs in samples_by_ym.items() if pairs]
    out: dict[str, float | None] = {}
    if not months:
        return {f: None for f in feats}
    x = np.array([row for ym in months for row, _tgt in samples_by_ym[ym]], dtype=float)
    month = np.repeat(np.arange(len(months)), [len(samples_by_ym[ym]) for ym in months])
    for j, name in enumerate(feats):
        ok = np.isfinite(x[:, j])
        if ok.sum() < 2:
            out[name] = None
            continue
        v = np.asarray(winsorize(x[ok, j].tolist())[0], dtype=float)
        mi = month[ok]
        total = float(((v - v.mean()) ** 2).sum())
        if total <= 0.0:
            out[name] = None
            continue
        n = np.bincount(mi, minlength=len(months))
        sums = np.bincount(mi, weights=v, minlength=len(months))
        has = n > 0
        between = float((n[has] * (sums[has] / n[has] - v.mean()) ** 2).sum())
        out[name] = round(between / total, 6)
    return out


def fin_nan_reach_problems(samples: dict[str, int], kinds: list[str]) -> list[str]:
    """`{"条件|種別": サンプル数}` から、財務の空欄の切り替えが届いていない種別を列挙する（#938）。

    空リストなら健全。`nan` 側は `drop` 側の行をすべて含むので、**サンプル数が増えていなければ
    切り替えが断面に届いていない**（空欄の財務を持つ行が1つも無い、または引数が渡っていない）。
    そのまま走ると両条件が同じパネルになり、エラーを出さずに「差なし」だけが残る。減っていたら
    包含関係そのものが崩れている（drop 側に無い行が nan 側にしか無い、の逆）。
    """
    problems = []
    for kind in kinds:
        n_drop = samples.get(f"{FIN_NAN_BASE_COND}|{kind}", 0)
        for cond in FIN_NAN_CONDS:
            if cond == FIN_NAN_BASE_COND:
                continue
            n_nan = samples.get(f"{cond}|{kind}", 0)
            if n_nan <= n_drop:
                problems.append(f"{cond}|{kind}: サンプル数 {n_nan} が {FIN_NAN_BASE_COND} 側の "
                                f"{n_drop} より多くない（空欄を通しても行が増えていない）")
    return problems


def fin_drop_reach_problems(samples: dict[str, int], features: dict[str, list],
                            kinds: list[str]) -> list[str]:
    """列を外す切り替えが断面に届いていない理由を列挙する（#1145）。空リストなら健全。

    外す側は `keep` 側の行をすべて含むので、**サンプル数が増えていなければ**外した列で空欄だった行が
    1つも無いか、列が外れていない。外したはずの列が特徴量に残っていても同じく「差なし」だけが残る。
    """
    problems = []
    for kind in kinds:
        n_keep = samples.get(f"{FIN_DROP_BASE_COND}|{kind}", 0)
        for cond, cols in FIN_DROP_CONDS.items():
            if cond == FIN_DROP_BASE_COND:
                continue
            key = f"{cond}|{kind}"
            left = sorted(set(cols) & set(features.get(key, [])))
            if left:
                problems.append(f"{key}: 外したはずの列 {left} が特徴量に残っている")
            n = samples.get(key, 0)
            if n <= n_keep:
                problems.append(f"{key}: サンプル数 {n} が {FIN_DROP_BASE_COND} 側の {n_keep} より"
                                "多くない（列を外しても行が増えていない）")
    return problems


# ── 財務の空欄の内訳（`--fin-nan`・#916）────────────────────────────────────────
#
# 共通域は財務が揃った行だけになる（drop 側は nan 側に含まれる）ので、空欄の社の予測の質は共通域の検定では
# 読めない。各条件の OOF を「どの列が空欄か」と会計基準で群に分けて読む。
#
# 列の群は 2026-10-13 の実測（`financial_metrics` 通期・2018 年度以降 30,553 行・読み取りのみ）で決めた。
# 25 列のどれかが空欄の行は 19,958 で、最多は rd_intensity（14,055 行・うち 6,713 行はそれだけが空欄）、
# 次いで div_yield 7,792・per 6,766・成長率系 4,459〜5,751（前期の行が無い）・op_margin 1,512。
FIN_BLANK_GROUPS: dict[str, tuple[str, ...]] = {
    "rd_intensity": ("rd_intensity",),
    "div_yield": ("div_yield",),
    "per": ("per",),
    "growth": ("eps_growth", "op_growth", "rev_growth", "delta_roe", "delta_op_margin"),
    "op_margin": ("op_margin",),
}
# 会計基準が引けなかった行のラベル（`accounting_standard` が空欄、または断面が使う行が無い）
STANDARD_UNKNOWN = "unknown"


def _iso(d) -> str | None:
    """period_end を ISO 文字列へ（date でもキャッシュ由来の文字列でも同じ形にする）。"""
    if not d:
        return None
    return d.isoformat() if hasattr(d, "isoformat") else str(d)[:10]


def fin_blank_labels(samples_by_ym: dict, ids_by_ym: dict, feats: list,
                     fin_names: list[str]) -> dict[tuple[str, str], list[str]]:
    """パネルの各 (ym, ec) に、財務の空欄の群のラベルを付ける（#916）。

    `complete` … 財務の列に空欄なし / `any_blank` … 1 つ以上空欄
    `blank:<群>` … その群の列のどれかが空欄（他の列の空欄は問わない）
    `only:<群>` … 空欄がその群の列だけ（本番で外れる理由がその群だけ）

    空欄は NaN で判定する（`build_snapshots(fin_nan_ok=True)` が空欄を NaN で入れる）。drop 側のパネルは
    全行が `complete` になる。`fin_names` に無い列（マクロ・交差項）は見ない。
    """
    idx = {n: feats.index(n) for n in fin_names if n in feats}
    out: dict[tuple[str, str], list[str]] = {}
    for ym, rows in samples_by_ym.items():
        ids = ids_by_ym.get(ym, [])
        for j, (x, _y) in enumerate(rows):
            if j >= len(ids):
                break
            blank = {n for n, k in idx.items() if x[k] != x[k]}
            labels = ["any_blank" if blank else "complete"]
            for g, cols in FIN_BLANK_GROUPS.items():
                if blank & set(cols):
                    labels.append(f"blank:{g}")
                    if blank <= set(cols):
                        labels.append(f"only:{g}")
            out[(ym, ids[j])] = labels
    return out


def load_standards(db) -> dict[tuple[str, str], str]:
    """通期の行の会計基準を {(edinet_code, period_end の ISO): 基準} で返す（#916・読み取りのみ）。

    `financial_metrics`（パネルの財務の出どころ）は `financial_records` の通期の行なので、同じ
    (edinet_code, period_end) で突き合わせられる。`_FinRow` に列を足さないのは、本番の読み込み
    （`FIN_LOAD_FIELDS`）とキャッシュの形を計測のために変えないため。
    """
    rows = (db.query(FinancialRecord.edinet_code, FinancialRecord.period_end,
                     FinancialRecord.accounting_standard)
            .filter(FinancialRecord.period_type == "annual").all())
    return {(ec, _iso(pe)): std for ec, pe, std in rows if std and pe}


def standard_labels(ids_by_ym: dict, fin_by_co: dict,
                    std_by_pe: dict[tuple[str, str], str]) -> dict[tuple[str, str], str]:
    """各 (ym, ec) に、その月の断面が使う財務の行の会計基準を `std:<基準>` で付ける（#916）。

    行の選び方は `build_snapshots` と同じ `_find_applicable_fin`。断面日は月末の上限
    （`_month_end_bound`）で近似する——実際の断面日はその月の最終取引日なので、決算日＋45日が
    その間に落ちる行だけ 1 期ずれうる（群のラベルにしか使わない）。
    """
    out: dict[tuple[str, str], str] = {}
    for ym, ids in ids_by_ym.items():
        snap = _month_end_bound(ym)
        for ec in ids:
            rec = _find_applicable_fin(fin_by_co.get(ec, []), snap)
            std = std_by_pe.get((ec, _iso(rec.period_end))) if rec is not None else None
            out[(ym, ec)] = f"std:{std or STANDARD_UNKNOWN}"
    return out


def blank_group_breakdown(aligned: dict, labels: dict) -> dict[str, dict]:
    """群ごとの rank-IC と placement bias を返す（#916）。**検定はしない**。

    `aligned` は `_align` の {(ym, ec): (yhat, y)}、`labels` は {(ym, ec): [群, ...]}。

    - `rank_ic`: 期ごとに群の中だけで Spearman(yhat, y) を取った期平均。群の中で順位を当てられているか
    - `placement_bias`: 期ごとに、全体の中での予測の順位分位 − 実現の順位分位を群で平均し、その期平均。
      **正なら群を実際より上（買い側）に置いている**。空欄そのものが効いて群ごと持ち上げる・沈める形は
      群の中の rank-IC には出ず、ここに出る。`placement_bias_t` は期をまたいだ平均 ÷ 標準誤差（参考値）
    - `bias_by_period` / `ic_by_period`: 上の 2 つの期ごとの値 `{ym: 値}`（#1009）。M 族の検定は期ごとの
      群の差を回帰するので、平均だけでは足りない

    全体が 3 社未満の期は読まない。群の中が 3 社未満の期は rank-IC から外す（`oof_backtest` と同じ下限）。
    """
    by_ym: dict[str, list] = defaultdict(list)
    for (ym, ec), (yh, y) in aligned.items():
        by_ym[ym].append((ec, yh, y))
    ics: dict[str, list] = defaultdict(list)
    bias: dict[str, list] = defaultdict(list)
    bias_by_ym: dict[str, dict] = defaultdict(dict)
    ic_by_ym: dict[str, dict] = defaultdict(dict)
    n_samples: dict[str, int] = defaultdict(int)
    for ym in sorted(by_ym):
        rows = by_ym[ym]
        n = len(rows)
        if n < 3:
            continue
        r_pred = _avg_ranks([r[1] for r in rows])
        r_real = _avg_ranks([r[2] for r in rows])
        members: dict[str, list] = defaultdict(list)
        for j, (ec, _yh, _y) in enumerate(rows):
            for g in labels.get((ym, ec), ()):
                members[g].append(j)
        for g, js in members.items():
            n_samples[g] += len(js)
            bias[g].append(sum(r_pred[j] - r_real[j] for j in js) / (len(js) * n))
            bias_by_ym[g][ym] = bias[g][-1]
            ic = _spearman([rows[j][1] for j in js], [rows[j][2] for j in js])
            if ic is not None:
                ics[g].append(ic)
                ic_by_ym[g][ym] = ic
    out: dict[str, dict] = {}
    for g in sorted(n_samples):
        b, ic = bias[g], ics[g]
        b_mean = statistics.mean(b) if b else None
        se = statistics.stdev(b) / math.sqrt(len(b)) if len(b) > 1 else None
        out[g] = {
            "samples": n_samples[g],
            "rank_ic": statistics.mean(ic) if ic else None,
            "rank_ic_std": statistics.pstdev(ic) if len(ic) > 1 else None,
            "ic_periods": len(ic),
            "placement_bias": b_mean,
            "placement_bias_t": (b_mean / se) if se else None,
            "bias_periods": len(b),
            "bias_by_period": dict(bias_by_ym[g]),
            "ic_by_period": dict(ic_by_ym[g]),
        }
    return out


# 行ごとの OOF の CSV の列（#951）。`blank_group_breakdown` へ渡す `aligned` と `labels` を
# そのまま行にしたもので、この CSV だけから群の集計を計算し直せる。
OOF_CSV_COLUMNS = ("cond", "model", "ym", "edinet_code", "yhat", "y", "standard", "blank_groups")


def structural_groups(fin_by_co: dict) -> dict[str, str]:
    """会社ごとの構造的な空欄の群（#1466）。`--fin-structural` の内訳のラベルに使う。

    銀行業・保険業の社は `structural:bank`、医薬品で売上の無い行（`net_margin` が空欄）を 1 つでも持つ社は
    `structural:pharma_no_revenue`。ほかは返さない（`structural_group_labels` が `structural:none` にする）。
    群は会社の単位で、本番の埋める条件（`plugins.macro_snapshots._structural_targets`）と同じ業種の名前を使う。
    """
    out: dict[str, str] = {}
    for ec, recs in fin_by_co.items():
        for rec in recs:
            if rec.industry in FIN_STRUCTURAL_BANK_INDUSTRIES:
                out[ec] = "structural:bank"
                break
            if rec.industry in FIN_STRUCTURAL_NO_REVENUE_INDUSTRIES and rec.net_margin is None:
                out[ec] = "structural:pharma_no_revenue"
                break
    return out


def structural_group_labels(ids_by_ym: dict, groups: dict[str, str]) -> dict[tuple[str, str], list[str]]:
    """パネルの各 (ym, ec) に構造的な空欄の群のラベルを 1 つ付ける（#1466・`blank_group_breakdown` の入力）。"""
    return {(ym, ec): [groups.get(ec, "structural:none")]
            for ym, ids in ids_by_ym.items() for ec in ids}


def _pe_str(pe) -> str:
    return pe.isoformat() if hasattr(pe, "isoformat") else str(pe)[:10]


def period_month_sources(months_by_pe: dict) -> dict[tuple[str, str], tuple[int | None, int | None]]:
    """`database.annual_period_months` の戻りを `{(ec, 期末日の文字列): (今期の月数, 前期の月数)}` にする（#1478）。

    前期は期末日の順で 1 つ前の通期（`annual_period_months` と同じ並び）。最初の通期の前期は None。
    """
    return annual_month_pairs({(ec, _pe_str(pe)): m for (ec, pe), m in months_by_pe.items()})


def adjust_period_rows(fin_by_co: dict, months: dict) -> tuple[dict, dict[str, int]]:
    """12 か月でない決算を直した財務の写しと、列ごとの直した行数を返す（#1478・元は書き換えない）。

    - `rev_growth`・`eps_growth`: 今期か前期が 12 か月でなければ（判定できない期は 12 か月、0 か月の期は割れないので触らない）、
      年換算どうしの比 `(1 + g/100) × 前期の月数 ÷ 今期の月数 − 1` に直す（VIEW の値 g から計算でき、元の額は要らない）
    - `z_roe`・`z_roe_sec`・`delta_roe`: 今期が 12 か月でない行は空欄。`delta_roe` は前期が 12 か月でない行も空欄
      （短い期の ROE との差になるため）
    月数が判定できない（None）期は 12 か月として扱う（`database.is_short_period`）。
    """
    out: dict = {}
    counts = {c: 0 for c in FIN_PERIOD_GROWTH_COLUMNS + FIN_PERIOD_BLANK_COLUMNS}
    for ec, recs in fin_by_co.items():
        new_recs = []
        for rec in recs:
            m, pm = months.get((ec, _pe_str(rec.period_end)), (None, None))
            odd, prev_odd = is_short_period(m), is_short_period(pm)
            upd: dict = {}
            if odd or prev_odd:
                for col in FIN_PERIOD_GROWTH_COLUMNS:
                    g = annualized_growth_pct(getattr(rec, col, None), m, pm)
                    if g is not None:
                        upd[col] = g
            for col in FIN_PERIOD_BLANK_COLUMNS:
                if col in rec._fields and getattr(rec, col) is not None and (odd or (col == "delta_roe" and prev_odd)):
                    upd[col] = None
            for col in upd:
                counts[col] += 1
            new_recs.append(rec._replace(**upd) if upd else rec)
        out[ec] = new_recs
    return out, counts


def period_groups(months: dict) -> dict[str, str]:
    """12 か月でない通期を 1 つでも持つ社を `period:odd` にする（#1478・`--fin-period` の内訳のラベル）。"""
    return {ec: "period:odd" for (ec, _pe), (m, _pm) in months.items() if is_short_period(m)}


def period_group_labels(ids_by_ym: dict, groups: dict[str, str]) -> dict[tuple[str, str], list[str]]:
    """パネルの各 (ym, ec) に `period:odd` / `period:none` を付ける（#1478・`blank_group_breakdown` の入力）。"""
    return {(ym, ec): [groups.get(ec, "period:none")]
            for ym, ids in ids_by_ym.items() for ec in ids}


def oof_rows(aligned: dict, labels: dict) -> list[tuple]:
    """群の内訳と同じ入力を、行ごとの OOF にして返す（#951）。

    1 行は `(ym, ec, yhat, y, standard, blank_groups)` で、`(ym, ec)` の順に並べる。
    `standard` は `std:<基準>` のラベルから接頭辞を外した値（無ければ `STANDARD_UNKNOWN`）、
    `blank_groups` は残りのラベル（`complete` / `any_blank` / `blank:<群>` / `only:<群>`）を
    `;` でつないだもの。群の集計（`fin_blank_breakdown`）は群ごとの平均しか残さないので、
    規模や業種を揃えて読み直すにはこの行が要る。
    """
    rows: list[tuple] = []
    for (ym, ec) in sorted(aligned):
        yh, y = aligned[(ym, ec)]
        tags = labels.get((ym, ec), ())
        std = next((t[len("std:"):] for t in tags if t.startswith("std:")), STANDARD_UNKNOWN)
        groups = ";".join(t for t in tags if not t.startswith("std:"))
        rows.append((ym, ec, yh, y, std, groups))
    return rows


def write_oof_csv(path: Path, rows_by_run: dict[str, list[tuple]],
                  columns: tuple = OOF_CSV_COLUMNS) -> int:
    """`{"条件|モデル": oof_rows の戻り値}` を CSV へ書き、書いた行数を返す（#951）。

    浮動小数は `repr` で書く——丸めると順位が同点に化け、CSV から群の集計が再現しなくなる。
    行の 5 列目以降は、浮動小数なら `repr`・None なら空欄・それ以外はそのまま書く（`columns` は
    規模の中立化モードが `SIZE_OOF_CSV_COLUMNS` を渡す・#1009）。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(columns)
        for run, rows in rows_by_run.items():
            cond, model = run.split("|", 1)
            for ym, ec, yh, y, *rest in rows:
                w.writerow((cond, model, ym, ec, repr(float(yh)), repr(float(y)),
                            *(repr(v) if isinstance(v, float) else ("" if v is None else v)
                              for v in rest)))
                n += 1
    return n


# 規模の中立化モードの行ごとの OOF の CSV の列（#1009）。十分位の内訳（`size_neutral.deciles`）と同じ
# 共通域の行・同じ予測（size_neutral は中立化した後）で、この CSV だけから内訳を計算し直せる。
# M 族の検定（`scripts.measure_index_event m-family`）が読む。
SIZE_OOF_CSV_COLUMNS = ("cond", "model", "ym", "edinet_code", "yhat", "y", "logcap", "size_decile")


def size_oof_rows(aligned: dict, labels: dict, logcap: dict) -> list[tuple]:
    """十分位の内訳と同じ入力を、行ごとの OOF `(ym, ec, yhat, y, logcap, size_decile)` にして返す。"""
    rows: list[tuple] = []
    for (ym, ec) in sorted(aligned):
        yh, y = aligned[(ym, ec)]
        rows.append((ym, ec, yh, y, logcap.get((ym, ec)), next(iter(labels.get((ym, ec), ())), "")))
    return rows


def null_de_ratio(fin_by_co: dict, industries: tuple[str, ...]) -> tuple[dict, int]:
    """指定業種の財務の行の `de_ratio` を空欄にした写しと、空欄にした行数を返す（#940）。

    **元の dict と行は書き換えない**（他の条件が同じ財務を読むため）。M-2/M-6 は生の `de_ratio` だけを
    使い、他の会社の値に波及しないので、本番の VIEW の業種の条件を広げたときと同じになる。
    Zスコア（`z_de_ratio`）は年度ごとに標準化し直す必要があるのでここでは触らない（factor premia は #941）。
    既に空欄の行は数えない（届いたかの検査に使うため、実際に値を消した行だけを数える）。
    """
    inds = set(industries)
    out: dict = {}
    n = 0
    for ec, recs in fin_by_co.items():
        new_recs = []
        for rec in recs:
            if rec.industry in inds and rec.de_ratio is not None:
                rec = rec._replace(de_ratio=None)
                n += 1
            new_recs.append(rec)
        out[ec] = new_recs
    return out, n


def de_exclude_reach_problems(nulled_rows: int, samples: dict[str, int],
                              kinds: list[str]) -> list[str]:
    """D/E の業種除外の切り替えが断面に届いていない理由を列挙する（#940）。空リストなら健全。

    空欄にした行が0なら（業種名の表記ずれ・該当業種の D/E が元から空欄）、両条件は同じ財務で組まれる。
    `exclude` 側のサンプル数が `keep` 側より少なくなければ、空欄が行の除外まで届いていない
    （M-2/M-6 の既定の特徴量に `de_ratio` が無い、など）。どちらもエラーを出さずに「差なし」だけが残る。
    """
    problems = []
    if nulled_rows <= 0:
        problems.append("D/E を空欄にした財務の行が0（業種名の表記ずれ、または該当業種の D/E が元から空欄）")
    for kind in kinds:
        n_keep = samples.get(f"{DE_EXCLUDE_BASE_COND}|{kind}", 0)
        for cond in DE_EXCLUDE_CONDS:
            if cond == DE_EXCLUDE_BASE_COND:
                continue
            n_ex = samples.get(f"{cond}|{kind}", 0)
            if n_ex >= n_keep:
                problems.append(f"{cond}|{kind}: サンプル数 {n_ex} が {DE_EXCLUDE_BASE_COND} 側の "
                                f"{n_keep} より少なくない（空欄が行の除外まで届いていない）")
    return problems


# 「無い」空欄を 0 で埋める純関数（`fill_fin_blanks`）と判定の生の値の読み込み（`load_fill_sources`）は、
# #983 で本番（`plugins.macro_snapshots`）へ移した。ここは import して使う（書き写さない）。


def fin_fill_reach_problems(filled: dict[str, int], samples: dict[str, int],
                            kinds: list[str]) -> list[str]:
    """空欄を 0 で埋める切り替えが断面に届いていない理由を列挙する（#950）。空リストなら健全。

    埋めた行が0なら両条件は同じ財務で組まれる。埋める側（`FIN_FILL_CONDS` が True の条件）のサンプル数が
    埋めない側より多くなければ、埋めた行が断面に入っていない（他の列も空欄の行だけを埋めた、など）。
    どちらもエラーを出さずに「差なし」だけが残る。分母（本番）がどちらの側でも同じ向きで確かめる（#983 で
    本番が埋める側になった）。
    """
    problems = []
    if sum(filled.values()) <= 0:
        problems.append("0 で埋めた財務の行が0（突き合わせる生の値が読めていない可能性）")
    fill_conds = [c for c, flag in FIN_FILL_CONDS.items() if flag]
    drop_conds = [c for c, flag in FIN_FILL_CONDS.items() if not flag]
    for kind in kinds:
        for fc in fill_conds:
            n_fill = samples.get(f"{fc}|{kind}", 0)
            for dc in drop_conds:
                n_drop = samples.get(f"{dc}|{kind}", 0)
                if n_fill <= n_drop:
                    problems.append(f"{fc}|{kind}: サンプル数 {n_fill} が {dc} 側の "
                                    f"{n_drop} より多くない（埋めた行が断面に入っていない）")
    return problems


def fin_source_key(c: Cond, kind: str) -> tuple:
    """パネルへ渡す財務の写しの鍵 `(行の基準, D/E を空欄にする業種, 0 で埋めるか)`（#983）。

    **0 で埋めるのは M-2 / M-6 の種別だけ**（`kind != "m1"`）。M-1 の本番は埋めない（`macro_risk_return` は
    `apply_fin_fill` を通らない）ので、`Cond.fin_fill` の既定（本番の M-2 / M-6 の値）をそのまま M-1 へ効かせると、
    M-1 を本番と別の財務で測る。D/E の空欄化と 0 埋めは別々の列に効くので、掛ける順で結果は変わらない。
    """
    return (c.fin_rows, c.de_null_industries, c.fin_fill and kind != "m1", c.earnings_yield and kind != "m1",
            c.fin_succession and kind != "m1", c.fin_structural and kind != "m1",
            c.fin_period and kind != "m1")


# `swap_per_for_earnings_yield` は本番と共有するので `plugins.macro_snapshots` に置く（#950）。


def build_fin_sources(conds: dict[str, Cond], kinds: list[str], fins: dict[str, dict],
                      fill_sources: dict, ey_sources: dict | None = None,
                      succession_sources: dict | None = None,
                      period_sources: dict | None = None
                      ) -> tuple[dict[tuple, dict], int, dict[str, dict[str, int]]]:
    """パネルへ渡す財務の写しを `fin_source_key` ごとに1回だけ作る（#940・#950・#983）。

    戻り値は ({鍵: 財務}, D/E を空欄にした行数, {行の基準: {列: 0 で埋めた行数}})。元の `fins` は書き換えない
    （他の条件が同じ財務を読む）。

    - D/E の業種除外（#940）: 条件が指定した業種の `de_ratio` だけを空欄にする（(行の基準, 業種) ごとに1回）
    - 空欄を 0 で埋める（#950・#983）: M-2 / M-6 の種別だけ。#983 で本番になったので、ほぼ全モードで掛かる。

    **行の基準と D/E の空欄化を保ったまま重ねる。** #983 の前は、埋めた写し（`annual` の財務から作る）が両方を
    上書きしていた——`--fin-fill` の中だけで使う間は表に出なかったが、既定を本番の値（埋める）にすると、
    `--fin-rows` の TTM 側と `--de-exclude` の空欄化が黙って消え、両条件が同じ財務で組まれる。
    埋めた行数は行の基準ごとに1つ（D/E の空欄化は埋める列に触れない）。
    """
    srcs: dict[tuple, dict] = {}
    de_nulled: dict[tuple, dict] = {}
    de_nulled_rows = 0
    filled_by_rows: dict[str, dict[str, int]] = {}
    for c in conds.values():
        for kind in kinds:
            key = fin_source_key(c, kind)
            if key in srcs:
                continue
            rows_src, inds, fill, ep, succ, struct, period = key
            src = fins[rows_src]
            if period:
                # VIEW の段の直し（#1478）なので、埋める段より先に掛ける
                src, n_period = adjust_period_rows(src, period_sources or {})
                print(f"[fin_period] rows={rows_src} non-12-month adjustments: {n_period}", flush=True)
                if sum(n_period.values()) == 0:
                    raise SystemExit("中止: 12 か月でない決算の行を1つも直せない（月数か財務の列を読めていない）")
            if inds:
                if (rows_src, inds) not in de_nulled:
                    de_nulled[(rows_src, inds)], n_null = null_de_ratio(src, inds)
                    de_nulled_rows += n_null
                    print(f"[de_exclude] financial rows whose de_ratio was blanked: {n_null}", flush=True)
                src = de_nulled[(rows_src, inds)]
            if succ:
                src, n_succ = link_successions(src, succession_sources or {})
                print(f"[fin_succession] rows={rows_src} first-year growth linked to the predecessor: {n_succ}", flush=True)
                if sum(n_succ[col] for col in SUCCESSION_COLUMNS) == 0:
                    raise SystemExit("中止: 前身から前年比を1つも埋められない（台帳か材料を読めていない）")
            if fill:
                src, n_fill = fill_fin_blanks(src, fill_sources)
                if rows_src not in filled_by_rows:
                    filled_by_rows[rows_src] = n_fill
                    print(f"[fin_fill] rows={rows_src} financial rows filled with 0: {n_fill}", flush=True)
            if struct:
                # 0 埋めの後に掛ける＝本番の `apply_fin_fill` と同じ順（#1466）。中央値の材料は埋めない社の行
                src, n_struct = fill_structural_blanks(src)
                print(f"[fin_structural] rows={rows_src} structural blanks filled with the median: {n_struct}", flush=True)
                if sum(n_struct.values()) == 0:
                    raise SystemExit("中止: 構造的な空欄を1つも埋められない（業種か財務の列を読めていない）")
            if ep:
                src, n_swap, n_new = swap_per_for_earnings_yield(src, ey_sources)
                print(f"[earnings_yield] rows={rows_src} per replaced by E/P: {n_swap} (newly present: {n_new})",
                      flush=True)
                if n_new == 0:
                    raise SystemExit("中止: E/P に差し替えても per の空欄の行が1行も埋まらない（earnings_yield を読めていない）")
            srcs[key] = src
    return srcs, de_nulled_rows, filled_by_rows


# ── CV だけに効く欄（M-6 の内側 CV・#971／M-2 の検証集合・#976）───────────────────

def panel_cond(c: Cond) -> Cond:
    """パネルを作る鍵（#971・#976・#989・#1068・#1116）。CV だけに効く欄（`inner_cv`・`inner_score`・`valid_split`・
    `subsample`・`train_exclude_index`）を本番の値へ戻す。

    `inner_cv_purge` / `inner_cv_score` / `valid_split` / `subsample` の2条件は同じパネルを1枚だけ作って共有する——別々に
    作ると、構築の揺れが区切り方の差に混ざる（`--risk-axis` が同じ `Cond` を共有して μ̂ を揃えるのと同じ理由）。他の
    モードではどれも既定のままなので、鍵は `c` そのものと等しく、挙動は変わらない。
    """
    return c._replace(inner_cv=_M6_INNER_CV, inner_score=_M6_INNER_SCORE, valid_split=_M2_VALID_SPLIT,
                      subsample=_M2_SUBSAMPLE, train_exclude_index=False)


def cv_opts(c: Cond, model: str) -> dict | None:
    """条件が CV へ渡す候補の opts（M-6 の内側 CV・#971／M-2 の検証集合・#976／M-2 の行の抽出・#989）。
    候補の既定で回る条件なら None。

    **省けるかは本番の値（`macro_enet._INNER_CV`）ではなく候補の既定（`_EN_INNER_CV_DEFAULT`）で決める**
    （#964）。本番が `months_purged` のとき本番と比べて省くと、候補は `rows` で回り、本番の構成のつもりで
    旧い区切り方を測る——エラーは出ない。M-2 の `valid_split` / `subsample` も同じ規則で候補の既定
    （`_VALID_SPLIT_DEFAULT` / `_SUBSAMPLE_DEFAULT`）と比べ、両方が既定から外れれば両方を渡す。M-6 の `inner_score`
    （#1116）も候補の既定（`_EN_INNER_SCORE_DEFAULT`）と比べ、`inner_cv` と合わせて渡す（`rank_ic` は月で区切る
    `inner_cv` が要るので、片方だけ渡すと候補が止める）。
    """
    kind = MODEL_SPECS[model][1]
    if kind == "elasticnet":
        opts = {}
        if c.inner_cv != _EN_INNER_CV_DEFAULT:
            opts["inner_cv"] = c.inner_cv
        if c.inner_score != _EN_INNER_SCORE_DEFAULT:
            opts["inner_score"] = c.inner_score
        return opts or None
    if kind == "xgb_m2":
        opts = {}
        if c.valid_split != _VALID_SPLIT_DEFAULT:
            opts["valid_split"] = c.valid_split
        if c.subsample != _SUBSAMPLE_DEFAULT:
            opts["subsample"] = c.subsample
        return opts or None
    return None


def inner_cv_reach_problems(diags: dict[str, dict], conds: dict[str, Cond]) -> list[str]:
    """内側 CV の切り替えが CV まで届いていない理由を列挙する（#971）。空リストなら健全。

    `diags` は {"条件|モデル": run の `diag`}。候補は既定（`rows`）以外のときだけ診断値に `inner_cv` を積む
    （`make_elasticnet_fit_predict`）ので、積まれていなければ候補の既定で回ったことになる（本番の値では
    ない・#964）。opts が候補まで届かないと両条件が同じ CV になり、エラーを出さずに「差なし」だけが残る。
    """
    problems = []
    for key, diag in diags.items():
        cond = key.split("|", 1)[0]
        want = conds[cond].inner_cv
        got = (diag or {}).get("inner_cv", _EN_INNER_CV_DEFAULT)
        if got != want:
            problems.append(f"{key}: 内側 CV が {got} で回った（指定は {want}）")
    return problems


def inner_score_reach_problems(diags: dict[str, dict], conds: dict[str, Cond]) -> list[str]:
    """M-6 の選ぶ基準の切り替えが CV まで届いていない理由を列挙する（#1116）。空リストなら健全。

    候補は既定（`mse`）以外のときだけ診断値に `inner_score` を積む（`make_elasticnet_fit_predict`）ので、積まれて
    いなければ既定で回ったことになる。`walk_forward_cv_monthly` は fold の例外を握って捨てるので、届かないまま
    走ると両条件が同じ CV になり、エラーを出さずに「差なし」だけが残る。
    """
    problems = []
    for key, diag in diags.items():
        cond = key.split("|", 1)[0]
        want = conds[cond].inner_score
        got = (diag or {}).get("inner_score", _EN_INNER_SCORE_DEFAULT)
        if got != want:
            problems.append(f"{key}: 選ぶ基準が {got} で回った（指定は {want}）")
    return problems


def inner_cv_score_decision(sigs: dict, alpha: float, model: str = "elasticnet",
                            cond: str = "rank_ic") -> dict:
    """事前登録（`docs/prereg/m6-inner-score.md` §4）の判定を、主判定の検定から機械的に出す（#1116）。

    採用（`adopt`）は「買いの rank-IC の差（`rank_ic` − `mse`）が正で p < alpha」かつ「売り側spread の差が
    負で p < alpha ではない」ときだけ。それ以外は据え置き（`keep`）。検定が出ない（共通の期が 2 未満）指標は
    有意でないものとして扱う＝rank-IC が出なければ据え置き、売り側が出なければ拒否権は発動しない。
    **規則を変えるなら文書を凍結し直す**（この関数は文書の §4 を写したもの）。
    """
    def _sig(metric):
        s = sigs.get(f"common|{cond}|{model}|{metric}")
        p = s.get("p_value") if s else None
        return s, bool(s and p is not None and p < alpha)

    ic, ic_hit = _sig("rank_ic")
    short, short_hit = _sig("short_side_spread")
    ic_better = ic_hit and ic["mean"] > 0
    short_worse = short_hit and short["mean"] < 0
    return {"decision": "adopt" if (ic_better and not short_worse) else "keep",
            "rank_ic_better": ic_better, "short_side_spread_worse": short_worse, "alpha": alpha}


def require_earnings_yield_for_value_asof(conds: dict, models: list[str]) -> None:
    """M-2 / M-6 に、割安の 4 列を月末の株価で計算する（`value_asof`）のに per を E/P へ差し替えない
    （`earnings_yield=False`）条件があれば止める（#1460）。

    月末の株価で計算する per の列は E/P。差し替えない条件では、計算できた行は E/P・できなかった行は PER のまま
    1 つの列に混ざる。本番は `value_sources_for` が同じ組み合わせで ValueError を出すが、ここは材料を
    `load_value_sources` で直接読むのでその守りを通らない。M-1 はどちらの軸も使わないので対象外。
    """
    if not any(MODEL_SPECS[m][2] != "m1" for m in models):
        return
    bad = sorted(name for name, c in conds.items() if c.value_asof and not c.earnings_yield)
    if bad:
        raise SystemExit(f"中止: 条件 {', '.join(bad)} は value_asof=True で earnings_yield=False。月末の株価で計算する "
                         "per は E/P なので、PER と E/P が 1 つの列に混ざります（本番の value_sources_for と同じ守り・#1460）")


def value_asof_decision(common_results: dict, models: list[str] = VALUE_ASOF_MODELS,
                        cond: str = "asof", base: str = VALUE_ASOF_BASE_COND) -> dict:
    """事前登録（`docs/prereg/value-asof.md` §4）の判定を、共通域の期別系列から機械的に出す（#1420）。

    `common_results` は {"条件|モデル": `oof_backtest` の返り値}。モデルごとに rank-IC と売り側spread の差（`asof` −
    `fixed`）を EWC で検定する（ADR-0084・両側・**検定の数で補正しない**——補正すると悪化を見つけにくくなり、採る側に
    甘くなる）。規則（「悪くならなければ採る」・2026-12-12 のユーザー判断）:

      1. どれか 1 つでも悪化の条件（rank-IC の差の平均が `VALUE_ASOF_MIN_IC_DIFF` 未満・rank-IC か売り側spread の差が
         有意に負）に当たれば `keep`
      2. 検定が出ない組（共通の期が 15 未満）があれば `undecidable`（差なしとは書かない）
      3. それ以外は `adopt`

    **規則を変えるなら文書を凍結し直す**（この関数は文書の §4 を写したもの）。
    """
    tests: dict[str, dict | None] = {}
    worse: list[str] = []
    missing: list[str] = []
    for model in models:
        a, b = common_results[f"{cond}|{model}"], common_results[f"{base}|{model}"]
        for metric, key in METRICS:
            sig = paired_ewc_significance(a.get(key) or {}, b.get(key) or {}, alpha=VALUE_ASOF_ALPHA)
            tests[f"{model}|{metric}"] = sig
            if sig is None:
                missing.append(f"{model}|{metric}")
                continue
            if sig["significant"] and sig["mean"] < 0:
                worse.append(f"{model}|{metric}: significantly negative")
            elif metric == "rank_ic" and sig["mean"] < VALUE_ASOF_MIN_IC_DIFF:
                worse.append(f"{model}|{metric}: mean below {VALUE_ASOF_MIN_IC_DIFF}")
    decision = "keep" if worse else "undecidable" if missing else "adopt"
    return {"decision": decision, "worse": worse, "undecidable_tests": missing, "tests": tests,
            "alpha": VALUE_ASOF_ALPHA, "min_rank_ic_diff": VALUE_ASOF_MIN_IC_DIFF}


def flat_prediction_periods(resid_by_ym: dict) -> list[str]:
    """予測が全社で同じ値の期を返す（#1421）。`resid_by_ym` は {ym: [(予測, 実現), …]}。行の無い期は数えない。

    M-6 は学習 fold で係数がすべて 0 になると全社に切片だけの同じ値を出す。rank-IC も分位も定義できないので
    `oof_backtest` の期別系列からその期が抜ける。**規模の中立化の前の予測を渡す**（中立化の後だと、丸めの差で
    同じ値でなくなることがある・`macro_enet` の S2 と同じ判定の場所）。
    """
    return sorted(ym for ym, pairs in resid_by_ym.items()
                  if pairs and min(p for p, _y in pairs) == max(p for p, _y in pairs))


def ttm_fallback_decision(common_results: dict, flat_periods: dict[str, list[str]],
                          models: list[str] = TTM_FALLBACK_MODELS) -> dict:
    """事前登録（`docs/prereg/ttm-fallback.md` §4）の判定を、共通域の期別系列から機械的に出す（#1530）。

    モデルごとに rank-IC と売り側spread の差（`ttm_fallback` − `annual`）を EWC で検定する（ADR-0084・両側・
    `TTM_FALLBACK_ALPHA`＝ADR-0051 決定9 の4検定の補正）。`flat_periods` は {"条件|モデル": 予測が全社で同じ期}
    （`flat_prediction_periods`）で、その期の値は 0 として数える（`macro_demean_decision` と同じ・#1421）。規則:

      1. どれか1つでも有意に負なら `keep`（据え置き）
      2. 検定が出ない組（共通の期が 15 未満）があれば `undecidable`（差なしとは書かない）
      3. 1つ以上が有意に正なら `candidate`（本番に入れる候補。切り替えるかは人が決める）
      4. それ以外は `keep`

    **規則を変えるなら文書を凍結し直す**（この関数は文書の §4 を写したもの）。
    """
    def _series(cond, model, key):
        name = f"{cond}|{model}"
        return {**(common_results[name].get(key) or {}), **{ym: 0.0 for ym in flat_periods[name]}}

    tests = {f"{model}|{metric}": paired_ewc_significance(_series(TTM_FALLBACK_COND, model, key),
                                                          _series(FIN_ROWS_BASE_COND, model, key),
                                                          alpha=TTM_FALLBACK_ALPHA)
             for model in models for metric, key in METRICS}
    missing = [k for k, sig in tests.items() if sig is None]
    worse = [k for k, sig in tests.items() if sig and sig["significant"] and sig["mean"] < 0]
    better = [k for k, sig in tests.items() if sig and sig["significant"] and sig["mean"] > 0]
    decision = "keep" if worse else "undecidable" if missing else "candidate" if better else "keep"
    return {"decision": decision, "worse": worse, "better": better, "undecidable_tests": missing, "tests": tests,
            "flat_periods": {f"{c}|{m}": flat_periods[f"{c}|{m}"] for c in TTM_FALLBACK_CONDS for m in models},
            "alpha": TTM_FALLBACK_ALPHA}


def macro_demean_decision(common_results: dict, flat_periods: dict[str, list[str]],
                          model: str = MACRO_DEMEAN_MODELS[0]) -> dict:
    """事前登録（`docs/prereg/macro-demean.md` §4）の判定を、共通域の期別系列から機械的に出す（#1421）。

    分母（`macro_raw`）に対する対照 `fin_raw` と候補 `fin_demean` の差を EWC で検定する（ADR-0084・両側・**検定の数で
    補正しない**——補正すると悪化を見つけにくくなり、候補に甘くなる）。`flat_periods` は {"条件|モデル": 予測が全社で
    同じ期}（`flat_prediction_periods`）で、**その期の値は 0 として数える**（外すと、順位を付けられなかった失敗が消える）。
    規則（幅 0.01 と 0 として数えることは 2026-12-13 のユーザー判断）:

      1. 判定に使う検定が出ない（共通の期が 15 未満）なら `undecidable`
      2. 対照の rank-IC の差の平均が `MACRO_DEMEAN_MIN_IC_DIFF` を下回らなければ `undecidable`——マクロ列の効き自体が
         再現していないので、置き換えられたかを問えない
      3. 候補の rank-IC の差の平均が `MACRO_DEMEAN_MIN_IC_DIFF` を下回る、または rank-IC・売り側spread の差が有意に負なら `keep`
      4. それ以外は `candidate`（本番を替える候補。切り替えは別の PR で決める）

    `recovery`（候補 − 対照）は参考で、判定に使わない。**規則を変えるなら文書を凍結し直す**。
    """
    def _series(cond, key):
        name = f"{cond}|{model}"
        return {**(common_results[name].get(key) or {}), **{ym: 0.0 for ym in flat_periods[name]}}

    def _diff(cond, other, key):
        return paired_ewc_significance(_series(cond, key), _series(other, key), alpha=MACRO_DEMEAN_ALPHA)

    tests = {f"{cond}|{metric}": _diff(cond, MACRO_DEMEAN_BASE_COND, key)
             for cond in (MACRO_DEMEAN_CONTROL_COND, MACRO_DEMEAN_CANDIDATE_COND) for metric, key in METRICS}
    recovery = {metric: _diff(MACRO_DEMEAN_CANDIDATE_COND, MACRO_DEMEAN_CONTROL_COND, key) for metric, key in METRICS}
    control_key = f"{MACRO_DEMEAN_CONTROL_COND}|rank_ic"
    judged = [f"{MACRO_DEMEAN_CANDIDATE_COND}|{metric}" for metric, _key in METRICS]
    missing = [k for k in (control_key, *judged) if tests[k] is None]
    control_dropped = None if tests[control_key] is None else tests[control_key]["mean"] < MACRO_DEMEAN_MIN_IC_DIFF
    worse: list[str] = []
    for key in judged:
        sig = tests[key]
        if sig is None:
            continue
        if sig["significant"] and sig["mean"] < 0:
            worse.append(f"{key}: significantly negative")
        elif key.endswith("|rank_ic") and sig["mean"] < MACRO_DEMEAN_MIN_IC_DIFF:
            worse.append(f"{key}: mean below {MACRO_DEMEAN_MIN_IC_DIFF}")
    decision = ("undecidable" if missing or not control_dropped else "keep" if worse else "candidate")
    return {"decision": decision, "control_dropped": control_dropped, "worse": worse, "undecidable_tests": missing,
            "tests": tests, "recovery": recovery,
            "flat_periods": {c: flat_periods[f"{c}|{model}"] for c in MACRO_DEMEAN_CONDS},
            "alpha": MACRO_DEMEAN_ALPHA, "min_rank_ic_diff": MACRO_DEMEAN_MIN_IC_DIFF}


def macro_drop_decision(common_results: dict, flat_periods: dict[str, list[str]],
                        models: list[str] = MACRO_DROP_MODELS) -> dict:
    """事前登録（`docs/prereg/macro-drop.md` §4）の判定を、共通域の期別系列から機械的に出す（#1573）。

    問うのは「鉱工業指数 2 列を外した後で、ニュース・閲覧数の 5 列も外してよいか」。モデルごとに rank-IC と売り側spread の差
    （`drop_iip_attn` − `drop_iip`）を EWC で検定する（ADR-0084・両側・**検定の数で補正しない**——補正すると悪化を見つけにくく
    なり、外す側に甘くなる）。`flat_periods` は {"条件|モデル": 予測が全社で同じ期}（`flat_prediction_periods`）で、その期の
    値は 0 として数える（`macro_demean_decision` と同じ・#1421）。規則:

      1. どれか1つでも悪化の条件（rank-IC の差の平均が `MACRO_DROP_MIN_IC_DIFF` 未満・rank-IC か売り側spread の差が
         有意に負）に当たれば `keep`（5 列は残す）
      2. 検定が出ない組（共通の期が 15 未満）があれば `undecidable`（差なしとは書かない・5 列は残す）
      3. それ以外は `drop`（5 列も外す）

    `reference`（各条件 − 測った時点の本番 `macro_all`）は参考で、判定に使わない。**規則を変えるなら文書を凍結し直す**。
    """
    def _series(cond, model, key):
        name = f"{cond}|{model}"
        return {**(common_results[name].get(key) or {}), **{ym: 0.0 for ym in flat_periods[name]}}

    def _diff(cond, other, model, key):
        return paired_ewc_significance(_series(cond, model, key), _series(other, model, key), alpha=MACRO_DROP_ALPHA)

    tests = {f"{model}|{metric}": _diff(MACRO_DROP_CANDIDATE_COND, MACRO_DROP_REFERENCE_COND, model, key)
             for model in models for metric, key in METRICS}
    reference = {f"{cond}|{model}|{metric}": _diff(cond, MACRO_DROP_BASE_COND, model, key)
                 for cond in (MACRO_DROP_REFERENCE_COND, MACRO_DROP_CANDIDATE_COND)
                 for model in models for metric, key in METRICS}
    missing = [k for k, sig in tests.items() if sig is None]
    worse: list[str] = []
    for k, sig in tests.items():
        if sig is None:
            continue
        if sig["significant"] and sig["mean"] < 0:
            worse.append(f"{k}: significantly negative")
        elif k.endswith("|rank_ic") and sig["mean"] < MACRO_DROP_MIN_IC_DIFF:
            worse.append(f"{k}: mean below {MACRO_DROP_MIN_IC_DIFF}")
    decision = "keep" if worse else "undecidable" if missing else "drop"
    return {"decision": decision, "worse": worse, "undecidable_tests": missing, "tests": tests, "reference": reference,
            "flat_periods": {f"{c}|{m}": flat_periods[f"{c}|{m}"] for c in MACRO_DROP_CONDS for m in models},
            "alpha": MACRO_DROP_ALPHA, "min_rank_ic_diff": MACRO_DROP_MIN_IC_DIFF}


def print_prereg_tests(doc: str, alpha: float, tests: dict[str, dict | None]) -> None:
    """事前登録の判定が読む EWC の検定を1本1行で出す（#1420・#1421）。"""
    print(f"\n=== preregistered tests ({doc}; EWC, two-sided alpha={alpha}) ===", flush=True)
    for key, sig in tests.items():
        print(f"  {key:<32} " + ("cannot judge (common periods below the minimum)" if sig is None else
              f"diff={_num(sig['mean'])} CI=[{_num(sig['ci_lo'])}, {_num(sig['ci_hi'])}] "
              f"p={sig['p_value']} n={sig['n_common']}"), flush=True)


# 事前登録が要るモード {CLI のフラグ: (args の属性, 文書)}。ここに無いモードは --prereg を受け取らない。
PREREG_MODES: dict[str, tuple[str, str]] = {
    "--inner-cv-score": ("inner_cv_score", INNER_CV_SCORE_PREREG),
    "--value-asof": ("value_asof", VALUE_ASOF_PREREG),
    "--macro-demean": ("macro_demean", MACRO_DEMEAN_PREREG),
    "--fin-rows-fallback": ("fin_rows_fallback", TTM_FALLBACK_PREREG),
    "--macro-drop": ("macro_drop", MACRO_DROP_PREREG),
}


def prereg_stamp_for(args) -> dict | None:
    """事前登録の照合（#1116・#1420）。`PREREG_MODES` のモードだけ `--prereg` と `--prereg-sha` を必須にし、文書がその
    モードのもので、本文の sha256 が凍結値と一致するときだけ印を返す。外れたら exit 2 で重い計算の前に止まる
    （`scripts.prereg`）。他のモードでは渡されても使わないので止める（測ったつもりの取り違え）。
    """
    from scripts import prereg

    picked = [(flag, doc) for flag, (attr, doc) in PREREG_MODES.items() if getattr(args, attr)]
    if not picked:
        if args.prereg or args.prereg_sha:
            raise SystemExit(f"--prereg / --prereg-sha は {' / '.join(PREREG_MODES)} と一緒にしか使えません")
        return None
    flag, doc = picked[0]          # 2つ同時の指定は `build_conditions` が止める
    if not args.prereg or not args.prereg_sha:
        print(f"[prereg] NG: {flag} には --prereg {doc} と --prereg-sha が要る", file=sys.stderr)
        raise SystemExit(prereg.EXIT_MISMATCH)
    stamp = prereg.stamp_from_args(args)
    if stamp["prereg_path"] != doc:
        print(f"[prereg] NG: {flag} の事前登録は {doc}（指定: {stamp['prereg_path']}）", file=sys.stderr)
        raise SystemExit(prereg.EXIT_MISMATCH)
    print(f"[prereg] OK: {stamp['prereg_path']} sha256={stamp['prereg_sha256']}", flush=True)
    return stamp


def top_k_paired_reference(a: dict, b: dict, k: int) -> dict:
    """上位 K 社超過の差（a − b）を両側に共通する期だけで平均する（参考・検定しない・ADR-0069）。"""
    sa = (a.get("top_k_excess_return_by_period") or {}).get(str(k)) or {}
    sb = (b.get("top_k_excess_return_by_period") or {}).get(str(k)) or {}
    common = sorted(p for p in sa if p in sb and sa[p] is not None and sb[p] is not None)
    diffs = [sa[p] - sb[p] for p in common]
    return {"k": k, "n_common": len(common),
            "mean_diff": round(sum(diffs) / len(diffs), 6) if diffs else None}


def valid_split_reach_problems(diags: dict[str, dict], conds: dict[str, Cond]) -> list[str]:
    """M-2 の検証集合の切り替えが CV まで届いていない理由を列挙する（#976）。空リストなら健全。

    候補 `xgb_m2` は関数の既定（`rows`）以外のときだけ診断値に `valid_split` を積む（`_b_xgb_baseline`）ので、
    積まれていなければ関数の既定で回ったことになる。`walk_forward_cv_monthly` は fit_predict の例外を握って
    fold を捨てる（`train_groups` の渡し忘れも失敗として現れない）ので、ここで確かめる。
    """
    problems = []
    for key, diag in diags.items():
        cond = key.split("|", 1)[0]
        want = conds[cond].valid_split
        got = (diag or {}).get("valid_split", _VALID_SPLIT_DEFAULT)
        if got != want:
            problems.append(f"{key}: 検証集合が {got} で取られた（指定は {want}）")
    return problems


def subsample_reach_problems(diags: dict[str, dict], conds: dict[str, Cond]) -> list[str]:
    """M-2 の行の抽出の割合の切り替えが CV まで届いていない理由を列挙する（#989）。空リストなら健全。

    候補 `xgb_m2` は候補の既定（`_SUBSAMPLE_DEFAULT`）以外のときだけ、回り切った fold ごとに診断値 `subsample` へ
    値を積む（`_b_xgb_baseline`）ので、積まれていなければ候補の既定で回ったことになる。opts が候補まで届かないと
    両条件が同じ CV になり、エラーを出さずに「差なし」だけが残る。
    """
    problems = []
    for key, diag in diags.items():
        cond = key.split("|", 1)[0]
        want = float(conds[cond].subsample)
        got = (diag or {}).get("subsample", _SUBSAMPLE_DEFAULT)
        if got is None or not math.isclose(float(got), want, abs_tol=1e-9):
            problems.append(f"{key}: 行の抽出が {got} で回った（指定は {want}）")
    return problems


# ── 学習 fold だけから指数群×ラベル窓の重なりを落とす（`--train-exclude-index`・#1068）──────────────

def index_exclusion_rows(ids_by_ym: dict, members, calendar) -> dict[str, set[int]]:
    """{ym: {行番号}}。ラベル窓に圧力日が入る月（E_t > 0）の、群 `members` の社の行（`ids_by_ym[ym]` の位置）。

    重なりの判定は `index_event_study.label_window_exposure` をそのまま使う（窓の定義を書き写さない）。
    該当行の無い月は載せない。
    """
    out: dict[str, set[int]] = {}
    for ym, ids in ids_by_ym.items():
        if S.label_window_exposure(ym, calendar)[0] <= 0:
            continue
        rows = {j for j, ec in enumerate(ids) if ec in members}
        if rows:
            out[ym] = rows
    return out


def train_exclude_of(c: Cond, ids_by_ym: dict, members, calendar) -> dict[str, set[int]] | None:
    """条件が CV へ渡す学習側の除外（`walk_forward_cv_monthly(train_exclude=)`）。除外しない条件は None。"""
    if not c.train_exclude_index:
        return None
    return index_exclusion_rows(ids_by_ym, members, calendar)


def train_exclude_reach_problems(runs: dict[str, dict], conds: dict[str, Cond]) -> list[str]:
    """学習側の除外が CV まで届いていない理由を列挙する（#1068）。空リストなら健全。

    `runs` は {"条件|モデル": run の結果}。除外を渡した run は fold ごとの除外行数を `train_excluded` に持つ
    （`candidate_bakeoff.run_one`）。届かないと両条件が同じ CV になり、エラーを出さずに「差なし」だけが残る。
    **fold ごとの 0 では止めない**——最初のほうの fold は学習期間が G22 の重なる月より前で終わる。最後の fold は
    学習期間が最も長いので、そこで 0 なら届いていない。基準側で除外が記録されたら取り違えなので止める。
    """
    problems = []
    for key, out in runs.items():
        cond = key.split("|", 1)[0]
        got = out.get("train_excluded")
        if not conds[cond].train_exclude_index:
            if got and sum(got):
                problems.append(f"{key}: 基準側なのに学習から {sum(got)} 行を落とした")
            continue
        if got is None:
            problems.append(f"{key}: 除外の記録が CV から返らない（train_exclude が届いていない）")
        elif not got or sum(got) == 0:
            problems.append(f"{key}: 学習から落とした行が 0（fold {len(got)} 個）")
        elif got[-1] == 0:
            problems.append(f"{key}: 最後の fold で学習から落とした行が 0（fold ごと {got}）")
    return problems


# ── 規模で中立化した順位（`--size-neutral`・#970）──────────────────────────────
# 時価総額の読み込み（`load_market_caps`）と各 (ym, ec) への当て方（`log_market_cap_by_ym`）、回帰の核
# （`size_slope`）は M-6 の本番と共有するので `plugins.macro_snapshots` に置く（#995）。ここでは import し直して
# 使う（テストと他のスクリプトは従来どおりこのモジュールから引ける）。

def m6_production_post(model: str, mode: str | None) -> bool:
    """M-6 の OOF に本番の規模の中立化（`macro_enet._SIZE_NEUTRAL`・#995）を当てるか。

    M-6 の本番は規模を中立化した予測なので、M-6 を測るどの軸でも本番と同じ後処理を当てる（ゲートの「本番の
    構成」を書き写さない・#983 / #968 と同じ）。**`--size-neutral` 軸だけは当てない**——raw / size_neutral を
    両モデルで自前で作る軸で、raw 側まで中立化すると両条件が同じ予測になる。行は落とさない（本番と同じ）。
    """
    return bool(_M6_SIZE_NEUTRAL) and model == "elasticnet" and mode != "size_neutral"


def size_common_keys(keys: set, logcap: dict) -> set:
    """時価総額の取れる (ym, ec) だけへ絞る（#970）。**両条件に同じ集合を当てる**＝落ちる行は同じ。

    落とすのは共通域を取る段で、変換の前（`risk_common_keys` と同じ理由）。変換の後で落とすと
    `size_neutral` の条件からだけ社が消え、条件間の母集団がずれる（ADR-0045）。
    """
    return {k for k in keys if k in logcap}


def size_neutralize(resid_by_ym: dict, meta_by_ym: dict, logcap: dict) -> tuple[dict, dict, int]:
    """`yhat` を、月ごとの断面で `yhat` を [定数, log 時価総額] へ OLS で回帰した残差へ置き換える（#970）。

    戻り値は `(resid, meta, 落とした行数)`。時価総額の無い行は落とす。OLS の残差は回帰した列と
    直交するので、変換後の予測と log 時価総額の月内の相関は（数値誤差を除いて）0 になる。社が3社未満か
    log 時価総額が月内で全社同じ月は傾きを推定できないので、平均を引くだけにする（順位は変わらない）。
    残差の月平均は 0 になるが、判定の指標は月の中で完結する（月ごとの平行移動で変わらない）。
    M-6 の本番（`macro_snapshots.neutralize_size`）は同じ傾きで月平均を足し戻した形で、月内の順位は同一（#995）。
    """
    out_r: dict[str, list] = {}
    out_m: dict[str, list] = {}
    dropped = 0
    for ym, pairs in resid_by_ym.items():
        metas = meta_by_ym.get(ym, [])
        rows = []
        for j, (yh, y) in enumerate(pairs):
            meta = metas[j] if j < len(metas) else (None, None)
            x = logcap.get((ym, meta[0]))
            if x is None:
                dropped += 1
                continue
            rows.append((yh, y, meta, x))
        if not rows:
            continue
        slope, mx, my = size_slope([r[0] for r in rows], [r[3] for r in rows])
        out_r[ym] = [(yh - my - slope * (x - mx), y) for yh, y, _m, x in rows]
        out_m[ym] = [m for _yh, _y, m, _x in rows]
    return out_r, out_m, dropped


def size_decile_labels(logcap: dict, keys: set, n_bins: int = SIZE_DECILES) -> dict:
    """共通域の各 (ym, ec) に、その月の断面での log 時価総額の分位 `size_d<k>`（d0 が最小）を付ける（#970）。

    `blank_group_breakdown` へ渡して、規模の分位ごとの placement bias（#947 と同じ定義）を出すのに使う。
    同じ値の並びは社のコードで決める（実行ごとに分位が入れ替わらない）。
    """
    by_ym: dict[str, list] = defaultdict(list)
    for ym, ec in keys:
        if (ym, ec) in logcap:
            by_ym[ym].append((logcap[(ym, ec)], ec))
    out: dict[tuple[str, str], list] = {}
    for ym, rows in by_ym.items():
        rows.sort()
        m = len(rows)
        for j, (_x, ec) in enumerate(rows):
            out[(ym, ec)] = [f"size_d{j * n_bins // m}"]
    return out


def aligned_from(resid_by_ym: dict, meta_by_ym: dict) -> dict:
    """残差とメタ（同順）を {(ym, ec): (yhat, y)} へ組み直す（#970・`blank_group_breakdown` の入力）。"""
    out: dict = {}
    for ym, pairs in resid_by_ym.items():
        metas = meta_by_ym.get(ym, [])
        for j, (yh, y) in enumerate(pairs):
            if j < len(metas):
                out[(ym, metas[j][0])] = (yh, y)
    return out


# ── リスク軸（`--risk-axis`・#709）─────────────────────────────────────────────

# `_month_end_bound`（月の ISO 文字列の上限）は規模の中立化と共有するので `plugins.macro_snapshots` に置く（#995）。


def normalize_lambdas(lambdas: list[float]) -> list[float]:
    """測る λ を昇順・重複なしにする。**0 以下と非有限は止める**（#808）。

    λ=0 の条件は U = μ̂ − 0·R ＝ `mu_only` と同一で、比べても差が**構造的にゼロ**になる。
    数値はもっともらしく出るので失敗として現れない（ADR-0050 の「黙って同じものを比べる形」）。
    重複を落とすのは、同じ λ を2回測っても検定数だけが増えて α が不当に締まるから（窓と同じ）。
    """
    vals = sorted({float(v) for v in lambdas})
    bad = [v for v in vals if not math.isfinite(v) or v <= 0]
    if bad:
        raise ValueError(
            f"λ は正の有限値で指定してください: {bad}（λ=0 は {RISK_NO_AXIS} と同一で、"
            "比べても差が構造的にゼロになる）")
    if not vals:
        raise ValueError("--lambdas に λ が1つもありません")
    return vals


def risk_cond_name(axis: str, lam: float) -> str:
    """λ を明示したときの条件名（`r2@0.3`）。`repr` で書くので異なる λ が同じ名前に潰れない。"""
    return f"{axis}{RISK_LAMBDA_SEP}{lam!r}"


def risk_specs(lambdas: list[float] | None = None,
               default_lam: float = 0.0) -> dict[str, tuple[str | None, float]]:
    """条件名 → `(R の軸, λ)`。**リスク軸の条件名を作るのはここだけ**（#808）。

    - `lambdas` 無し: M-1 の事前登録の形（`mu_only` / `r2` / `r_macro`）。λ は `default_lam`
      （呼び出し側が画面プラグインの既定から解決した値）で、全軸に共通。
    - `lambdas` あり: `mu_only` ＋ 軸 × λ（`r2@0.1` …）。λ は画面と同じ値を明示して測る。

    `mu_only` の λ は 0（軸が無いので変換しない）。R の算出・変換・JSON はこの表だけを読む
    ——条件名から軸を引き直すと、λ 付きの名前で `RISK_CONDS` の直読みが壊れる。
    """
    if not lambdas:
        return {name: (axis, 0.0 if axis is None else float(default_lam))
                for name, axis in RISK_CONDS.items()}
    out: dict[str, tuple[str | None, float]] = {RISK_NO_AXIS: (None, 0.0)}
    for axis in [a for a in RISK_CONDS.values() if a]:
        for lam in normalize_lambdas(lambdas):
            out[risk_cond_name(axis, lam)] = (axis, lam)
    return out


def production_risk(model: str) -> tuple[float, str]:
    """モデルの画面が既定で出す並びの `(λ, 横軸)`。**`RISK_LAMBDA_PLUGIN` からだけ取る**。

    読み方はプラグインの画面の並びの採点（#1042）と同じ `display_ordering_defaults` を通す。
    """
    if model not in RISK_LAMBDA_PLUGIN:
        raise ValueError(f"{model} は U を画面に出すプラグインが登録されていません（RISK_LAMBDA_PLUGIN）")
    return display_ordering_defaults(get_plugin(RISK_LAMBDA_PLUGIN[model]).params_schema())


def resolve_risk_lambda(models: list[str]) -> float:
    """`--lambdas` 無しのときの λ（全モデルの画面の既定）。0 に解決されたら止める（#808）。

    以前は `models[0]` の設定元（`MODEL_SPECS`）から取っていたので、M-6 は M-2 の λ で、
    M-1 と並べた M-6 は M-1 の λ で黙って測られていた。
    """
    lams = {m: production_risk(m)[0] for m in models}
    vals = set(lams.values())
    if len(vals) > 1:
        raise ValueError(f"λ の既定がモデルで違います {lams}。--lambdas で測る λ を明示してください")
    lam = vals.pop()
    if not lam > 0:
        raise ValueError(
            f"λ が {lam} に解決されました {lams}。λ=0 の並びは {RISK_NO_AXIS} と同一で、比べても"
            "差が構造的にゼロになる。--lambdas で測る λ を明示してください（例: --lambdas 0.1,0.3,1.0）")
    return lam


def risk_base_cond(models: list[str], specs: dict[str, tuple[str | None, float]]) -> str:
    """リスク軸モードの分母＝**各モデルの画面が既定で出している並び**の条件名（#808）。

    M-1 は λ=1.0・r2 なので `r2`（`--lambdas` ありなら `r2@1.0`）、M-6 は λ=0 なので `mu_only`。
    **分母が違うモデルは同時に測れない**（判定の向きが1本の表で混ざる）ので止める。本番の並びが
    条件集合に無い（M-1 に `--lambdas 0.3` だけを渡した等）ときも止める——分母の無い比較になる。
    """
    wanted: dict[str, str] = {}
    for model in models:
        lam, axis = production_risk(model)
        if lam <= 0:
            wanted[model] = RISK_NO_AXIS
            continue
        hit = [name for name, (a, l) in specs.items() if a == axis and l == lam]
        if not hit:
            raise ValueError(
                f"{model} の本番の並び（{axis}・λ={lam}）が条件に無い。--lambdas に {lam} を含めてください")
        wanted[model] = hit[0]
    names = set(wanted.values())
    if len(names) > 1:
        raise ValueError(
            f"分母（本番の並び）がモデルで違います {wanted}。--models で1つずつ別々に回してください")
    return names.pop()


def resolve_risk_base(models: list[str], specs: dict[str, tuple[str | None, float]],
                      override: str | None = None) -> tuple[str, str | None]:
    """リスク軸モードの `(分母, 画面の既定の並び)`。`override` は `--risk-base`（#816）。

    上書きが無ければ分母は画面の既定の並び（`risk_base_cond`・#808）。上書きは「既に既定に勝った
    候補が μ̂ だけの並びに負けないか」のように、**既定ではない並びを基準に測りたい**ときに使う。
    上書き名が条件に無いと分母の無い比較になるので止める。画面の既定の並びが条件に無いのは
    上書き時に限って許す（その run は既定を測らない）——判定行に出すために None で返す。
    """
    if override is None:
        base = risk_base_cond(models, specs)
        return base, base
    if override not in specs:
        raise ValueError(f"--risk-base {override} は条件に無い（{', '.join(specs)}）")
    try:
        production = risk_base_cond(models, specs)
    except ValueError:
        production = None
    return override, production


# `risk_by_ym`（R の表）と `apply_risk_axis`（yhat → U）は、プラグインの画面の並びの採点（#1042）と
# 共有するので `plugins.macro_snapshots` に置く（本番コードから scripts を import しない）。


def risk_common_keys(risk_maps: dict[str, dict], keys: set) -> set:
    """全ての軸で R が取れる `(ym, ec)` だけへ絞る（軸なしの条件は制約を課さない）。

    **落とすのは共通域を取る段**——変換の後で落とすと、`r_macro` を持たない銘柄が
    その条件だけから消えて条件間の母集団がずれる（ADR-0045 の「縮む側が有利に見える」
    そのもの）。`macro_beta` は全社に付くとは限らないので、これは実際に起きる。
    """
    out = set(keys)
    for rmap in risk_maps.values():
        if not rmap:
            continue        # 軸なし（`mu_only`）は誰も落とさない
        out &= set(rmap)
    return out


def quantile_risk_profile(resid_by_ym: dict, n_quantiles: int = RISK_QUANTILES) -> list[dict]:
    """U の分位ごとの「月次リターンの平均・ボラ・シャープ」を返す（index 0 = 最低 U）。

    **素のリターンとの順位相関（rank_ic）だけでは、リスクを下げた効果が罰として出る。**
    高リスク銘柄を避ければ平均リターンは下がりうるが、ばらつきも下がる。U の並びが
    「リスク調整後に」良いかは、分位ごとに月次の系列を作って初めて読める（#709）。

    `oof_backtest` の内部には触らない（あちらは素のリターン側の正本のまま）。期内サンプルが
    `n_quantiles * 2` 未満の月と U が全社同じ月は分位を作らない——`oof_backtest` と同じ除外規則
    （`quantile_period_ok` を共有する・#977）。
    """
    series: list[list[float]] = [[] for _ in range(n_quantiles)]
    for pairs in resid_by_ym.values():
        if not quantile_period_ok(pairs, n_quantiles):
            continue
        ordered = sorted(pairs, key=lambda p: p[0])
        size = len(ordered) / n_quantiles
        for q in range(n_quantiles):
            lo, hi = int(round(q * size)), int(round((q + 1) * size))
            bucket = ordered[lo:hi]
            if bucket:
                series[q].append(sum(y for _yh, y in bucket) / len(bucket))
    out = []
    for q, vals in enumerate(series):
        mean = sum(vals) / len(vals) if vals else None
        vol = statistics.stdev(vals) if len(vals) > 1 else None
        out.append({
            "quantile": q,
            "mean_return": mean,
            "vol": vol,
            "sharpe": (mean / vol) if (mean is not None and vol) else None,
            "n_periods": len(vals),
        })
    return out


def main() -> None:
    # Windows cp932 では非ASCII記号でクラッシュするため UTF-8 に固定
    # （[[feedback_windows_cp932_stdout_symbols]]）。
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    ap = argparse.ArgumentParser(
        description="モメンタム特徴量（use_momentum）の既定 ON/OFF 昇格ゲート実測")
    ap.add_argument("--models",
                    help=f"測るモデルをカンマ区切りで指定（既定: {','.join(MODELS)}／"
                         f"選べるのは {','.join(MODEL_SPECS)}）")
    ap.add_argument("--windows",
                    help="モメンタム窓をカンマ区切りで指定すると多条件モードになる"
                         "（例: 3,6,12,18,24）。既定は ON/OFF の2条件のまま")
    ap.add_argument("--macro", action="store_true",
                    help="マクロ軸モード（use_macro の ON/OFF を共通域で測る・#604）。"
                         f"モデル既定は {','.join(MACRO_MODELS)}。分母は各モデルの本番の構成で、"
                         "M-6 は --models elasticnet で別に回す（#809）。--windows とは併用不可")
    ap.add_argument("--interactions", action="store_true",
                    help="交互作用モード（build_interactions の ON/OFF を共通域で測る・#615）。"
                         "マクロの悪化が「主効果」なのか「交差項が列数上限を食い尽くしたこと」"
                         f"なのかを分ける。モデル既定は {','.join(INTERACTION_MODELS)}。他モードと併用不可")
    ap.add_argument("--max-features", dest="max_features",
                    help="列数モード（BIC の max_features をカンマ区切りで振る・#615。"
                         "例: 5,10,20,30,40）。分母は本番値。他モードと併用不可")
    ap.add_argument("--fin-rows", dest="fin_rows", action="store_true",
                    help="行の基準モード（通期のみ と 通期＋TTM を共通域で比べる・#424 子3・"
                         f"ADR-0051 決定9）。モデル既定は {','.join(FIN_ROWS_MODELS)}。"
                         "財務はキャッシュせずに読む。他モードと併用不可")
    ap.add_argument("--fin-rows-fallback", dest="fin_rows_fallback", action="store_true",
                    help="空欄のある TTM 行を通期の行へ戻すモード（通期のみの annual＝本番と、空欄の無い TTM 行だけを足した "
                         f"ttm_fallback を共通域で比べる・#1530）。モデルは {','.join(TTM_FALLBACK_MODELS)} の両方。財務は"
                         f"キャッシュせずに読む。--prereg {TTM_FALLBACK_PREREG} と --prereg-sha が必須。他モードと併用不可")
    ap.add_argument("--risk-axis", dest="risk_axis", action="store_true",
                    help="U = μ − λR の R を振る（#709）。mu_only / r2 / r_macro の3条件を"
                         "同一パネル・同一 CV で比べる。分母は各モデルの画面の既定の並び"
                         "（M-1 は r2・M-6 は mu_only）")
    ap.add_argument("--lambdas",
                    help="--risk-axis で測る λ をカンマ区切りで明示する（例: 0.1,0.3,1.0・#808）。"
                         "条件は mu_only ＋ 軸 × λ。0 以下は止まる。省略時は画面プラグインの既定 λ"
                         "（0 に解決されたら止まる）")
    ap.add_argument("--risk-scale", dest="risk_scale", choices=RISK_SCALES,
                    help=f"--risk-axis の R の尺度（既定 {RISK_SCALE_DEFAULT}）。z=月内 z-score"
                         "（ADR-0050 決定3）／raw=画面と同じ生の R（λ がスライダーと同じ意味・#808）")
    ap.add_argument("--risk-base", dest="risk_base",
                    help="--risk-axis の分母を条件名で上書きする（例: mu_only・#816）。省略時は"
                         "画面の既定の並び。条件に無い名前は止まる。出力先に _base-<分母> が付く")
    ap.add_argument("--demean-target", dest="demean_target", action="store_true",
                    help="目的変数モード（素の目的変数 と 月ごとの全銘柄平均を引いた目的変数を"
                         "共通域で比べる・#615）。変換は BIC 選択の前に掛かる。"
                         f"モデル既定は {','.join(DEMEAN_MODELS)}。他モードと併用不可")
    ap.add_argument("--fin-nan", dest="fin_nan", action="store_true",
                    help="財務の空欄モード（空欄の行を捨てる drop と NaN で通す nan を共通域で比べる・"
                         f"#938/#916）。モデル既定は {','.join(FIN_NAN_MODELS)}。共通域は財務が揃った行"
                         "だけになるので、空欄の社に予測が出る効果は raw で読む。他モードと併用不可")
    ap.add_argument("--de-exclude", dest="de_exclude", action="store_true",
                    help="D/E の業種除外モード（証券業・その他金融業の D/E を残す keep と空欄にする "
                         f"exclude を共通域で比べる・#940/#927）。モデル既定は {','.join(DE_EXCLUDE_MODELS)}。"
                         "VIEW は変えず、読み込んだ財務の行だけを差し替える。他モードと併用不可")
    ap.add_argument("--fin-fill", dest="fin_fill", action="store_true",
                    help="空欄を 0 で埋めるモード（無配の配当利回りと R&D の無い社の R&D 集約度を 0 にする "
                         f"fill と、空欄の行を捨てる drop を共通域で比べる・#950。分母は本番の {FIN_FILL_BASE_COND}・#983）。"
                         f"モデル既定は {','.join(FIN_FILL_MODELS)}。"
                         "株価が空欄の行は埋めない。VIEW は変えず、読み込んだ財務の行だけを差し替える。他モードと併用不可")
    ap.add_argument("--fin-succession", dest="fin_succession", action="store_true",
                    help="株式移転の前身モード（台帳 succession_ledger の新会社の最初の通期の前年比を前身から埋める "
                         f"linked と、空欄のまま捨てる split を共通域で比べる・#1465。分母は本番の {FIN_SUCCESSION_BASE_COND}）。"
                         f"モデル既定は {','.join(FIN_SUCCESSION_MODELS)}。"
                         "VIEW は変えず、読み込んだ財務の行だけを差し替える。他モードと併用不可")
    ap.add_argument("--fin-period", dest="fin_period", action="store_true",
                    help="12 か月でない決算の成長率を年換算し ROE 系の Zスコアを空欄にする adjusted と、今の VIEW のまま "
                         f"as_is を共通域で比べる・#1478。分母は本番の {FIN_PERIOD_BASE_COND}。"
                         f"モデル既定は {','.join(FIN_PERIOD_MODELS)}。")
    ap.add_argument("--fin-structural", dest="fin_structural", action="store_true",
                    help="構造的な空欄モード（銀行・保険・売上の無い医薬品の空欄を遡る 12 か月のほかの社の中央値で埋める "
                         f"median と、空欄の行を捨てる blank を共通域で比べる・#1466。分母は本番の {FIN_STRUCTURAL_BASE_COND}）。"
                         f"モデル既定は {','.join(FIN_STRUCTURAL_MODELS)}。"
                         "VIEW は変えず、読み込んだ財務の行だけを差し替える。他モードと併用不可")
    ap.add_argument("--earnings-yield", dest="earnings_yield", action="store_true",
                    help="PER → 益利回りのモード（特徴量の per を financial_metrics.earnings_yield＝per と同じ F の E/P に"
                         f"差し替える ep と、差し替えない per を共通域で比べる・#1082。分母は本番の {EARNINGS_YIELD_BASE_COND}）。"
                         f"モデル既定は {','.join(EARNINGS_YIELD_MODELS)}。"
                         "VIEW は変えず、読み込んだ財務の行だけを差し替える。他モードと併用不可")
    ap.add_argument("--fin-drop", dest="fin_drop", action="store_true",
                    help="財務特徴量の列を外すモード（25 列の keep と、da_intensity を外す drop_da と、営業利益系 5 列と "
                         f"da_intensity を外す drop_op_da を共通域で比べる・#1145）。モデル既定は {','.join(FIN_DROP_MODELS)}。"
                         "外す側は空欄の判定に使う列も減るので母集団が広がる。他モードと併用不可")
    ap.add_argument("--value-asof", dest="value_asof", action="store_true",
                    help="割安の指標のモード（per（E/P）・pbr・div_yield・nc_ratio を決算期末の株価で計算した fixed＝測った時点の本番と、"
                         f"各月末の株価で作り直した asof を比べる・#1420）。行は2条件で同一。モデル既定は {','.join(VALUE_ASOF_MODELS)}。"
                         f"--prereg {VALUE_ASOF_PREREG} と --prereg-sha が必須。他モードと併用不可")
    ap.add_argument("--macro-demean", dest="macro_demean", action="store_true",
                    help="M-6 のマクロ列の置き換えのモード（財務＋マクロの macro_raw＝本番と、財務だけの fin_raw＝対照と、財務だけで"
                         "目的変数から月ごとの全社平均を引いた fin_demean＝候補を共通域で比べる・#1421）。"
                         f"モデルは {','.join(MACRO_DEMEAN_MODELS)} だけ。--prereg {MACRO_DEMEAN_PREREG} と --prereg-sha が必須。"
                         "他モードと併用不可")
    ap.add_argument("--macro-drop", dest="macro_drop", action="store_true",
                    help="棄却したマクロ列を外すモード（測った時点の本番の macro_all と、鉱工業指数 2 列を外した drop_iip と、棄却した 7 列を"
                         f"外した drop_iip_attn を比べる・#1573）。行は3条件で同一。モデルは {','.join(MACRO_DROP_MODELS)} の両方。"
                         f"--prereg {MACRO_DROP_PREREG} と --prereg-sha が必須。他モードと併用不可")
    ap.add_argument("--valid-split", dest="valid_split", action="store_true",
                    help="M-2 の early stopping の検証集合のモード（末尾の月を丸ごと取る valid_months＝本番（#987）と、"
                         "末尾の行で取る valid_rows を共通域で比べる・#976）。パネルは2条件で同一。"
                         f"モデルは {','.join(VALID_SPLIT_MODELS)} だけ。他モードと併用不可")
    ap.add_argument("--inner-cv-purge", dest="inner_cv_purge", action="store_true",
                    help="M-6 の内側 CV の空白のモード（学習の最後の月と検証の最初の月の間に 52 週先ラベルの重なりを"
                         "外す空白を空ける gap＝本番の months_purged（#968）と、空けずに月の塊で区切る nogap＝months を"
                         f"共通域で比べる・#979）。パネルは2条件で同一。モデルは {','.join(INNER_CV_PURGE_MODELS)} だけ。"
                         "他モードと併用不可")
    ap.add_argument("--inner-cv-score", dest="inner_cv_score", action="store_true",
                    help="M-6 の内側 CV で α・l1_ratio を選ぶ基準のモード（二乗誤差の mse＝本番と、内側の検証月の rank-IC "
                         "の平均で選ぶ rank_ic を共通域で比べる・#1116）。パネルは2条件で同一。モデルは "
                         f"{','.join(INNER_CV_SCORE_MODELS)} だけ。--prereg {INNER_CV_SCORE_PREREG} と --prereg-sha が必須。"
                         "他モードと併用不可")
    ap.add_argument("--prereg", help="事前登録文書のパス（"
                    + "・".join(f"{flag} は {doc}" for flag, (_a, doc) in PREREG_MODES.items()) + "）")
    ap.add_argument("--prereg-sha", help="事前登録の凍結値（本文の sha256・追記節に記録したもの）")
    ap.add_argument("--subsample", dest="subsample", action="store_true",
                    help="M-2 の行の抽出の割合のモード（木ごとに学習行の一部を抽出する本番の割合と、抽出を止める割合を"
                         f"共通域で比べる・#989・#987。条件は {' / '.join(SUBSAMPLE_CONDS)}・分母は {SUBSAMPLE_BASE_COND}）。パネルは2条件で同一。"
                         f"モデルは {','.join(SUBSAMPLE_MODELS)} だけ。他モードと併用不可")
    ap.add_argument("--train-exclude-index", dest="train_exclude_index", action="store_true",
                    help="学習 fold の除外のモード（全行で学習する keep_index＝本番と、学習 fold からだけ G22 × ラベル窓に"
                         "圧力日が入る行を落とす exclude_index を共通域で比べる・#1068・#1010 の (e)）。パネルと評価域は"
                         f"2条件で同一。モデル既定は {','.join(TRAIN_EXCLUDE_INDEX_MODELS)}。台帳が要る。他モードと併用不可")
    ap.add_argument("--size-neutral", dest="size_neutral", action="store_true",
                    help="規模の中立化のモード（予測そのまま raw＝M-2 の本番と、月ごとに予測を log 時価総額へ OLS で"
                         "回帰した残差 size_neutral＝M-6 の本番を共通域で比べる・#970）。CV は1回。時価総額の無い行は両条件から落とす。"
                         f"モデル既定は {','.join(SIZE_NEUTRAL_MODELS)}。他モードと併用不可")
    ap.add_argument("--smoke", action="store_true", help="サンプルを間引いた短時間確認")
    ap.add_argument("--stride", type=int, default=1, help="各月のサンプル間引き幅")
    ap.add_argument("--seeds", type=int, default=SEEDS_DEFAULT,
                    help=f"M-2 を回す種の数。予測を平均してから測る（既定 {SEEDS_DEFAULT}・"
                         "1 で従来どおり 1 回・#955）")
    ap.add_argument("--allow-full-pull", action="store_true",
                    help="週次株価キャッシュが無い場合に DB からのフルロードを許可する")
    ap.add_argument("--refresh-cache", action="store_true", help="キャッシュを無視して再取得")
    ap.add_argument("--json", dest="json_path", help="結果 JSON の出力先")
    args = ap.parse_args()
    if args.seeds < 1:
        raise SystemExit(f"--seeds は 1 以上（指定: {args.seeds}）")
    if args.smoke and args.stride <= 1:
        args.stride = 5
    set_refresh(args.refresh_cache)
    prereg_stamp = prereg_stamp_for(args)

    # M-1 専用モードの既定モデルは M-1 だけ。M-2/M-6 は交互作用も BIC の列数上限も持たない
    # （本番構成が `build_interactions=False`）＝測る動機が無い。マクロ軸は M-6 も測るが、
    # 分母が M-1 と違うので `--models elasticnet` で別に回す（#809・`macro_base_cond`）。
    if args.macro:
        default_models = MACRO_MODELS
    elif args.interactions:
        default_models = INTERACTION_MODELS
    elif args.max_features:
        default_models = MAXFEAT_MODELS
    elif args.fin_rows:
        default_models = FIN_ROWS_MODELS
    elif args.fin_rows_fallback:
        default_models = TTM_FALLBACK_MODELS
    elif args.demean_target:
        default_models = DEMEAN_MODELS
    elif args.risk_axis:
        default_models = RISK_MODELS
    elif args.fin_nan:
        default_models = FIN_NAN_MODELS
    elif args.de_exclude:
        default_models = DE_EXCLUDE_MODELS
    elif args.fin_fill:
        default_models = FIN_FILL_MODELS
    elif args.fin_succession:
        default_models = FIN_SUCCESSION_MODELS
    elif args.fin_structural:
        default_models = FIN_STRUCTURAL_MODELS
    elif args.fin_period:
        default_models = FIN_PERIOD_MODELS
    elif args.earnings_yield:
        default_models = EARNINGS_YIELD_MODELS
    elif args.fin_drop:
        default_models = FIN_DROP_MODELS
    elif args.value_asof:
        default_models = VALUE_ASOF_MODELS
    elif args.macro_demean:
        default_models = MACRO_DEMEAN_MODELS
    elif args.macro_drop:
        default_models = MACRO_DROP_MODELS
    elif args.valid_split:
        default_models = VALID_SPLIT_MODELS
    elif args.inner_cv_purge:
        default_models = INNER_CV_PURGE_MODELS
    elif args.inner_cv_score:
        default_models = INNER_CV_SCORE_MODELS
    elif args.subsample:
        default_models = SUBSAMPLE_MODELS
    elif args.train_exclude_index:
        default_models = TRAIN_EXCLUDE_INDEX_MODELS
    elif args.size_neutral:
        default_models = SIZE_NEUTRAL_MODELS
    else:
        default_models = MODELS
    models = ([m.strip() for m in args.models.split(",") if m.strip()]
              if args.models else list(default_models))
    unknown = [m for m in models if m not in MODEL_SPECS]
    if unknown:
        raise SystemExit(
            f"未知のモデル: {', '.join(unknown)}（{', '.join(MODEL_SPECS)} のみ）")
    windows = ([int(w) for w in args.windows.replace(" ", "").split(",") if w]
               if args.windows else None)
    max_features = ([int(n) for n in args.max_features.replace(" ", "").split(",") if n]
                    if args.max_features else None)
    if args.lambdas is not None:
        lambdas = [float(x) for x in args.lambdas.replace(" ", "").split(",") if x]
        if not lambdas:
            raise SystemExit("--lambdas に λ が1つもありません")
    else:
        lambdas = None
    if args.risk_scale is not None and not args.risk_axis:
        raise SystemExit("--risk-scale は --risk-axis と一緒にしか使えません")
    if args.risk_base is not None and not args.risk_axis:
        raise SystemExit("--risk-base は --risk-axis と一緒にしか使えません")
    risk_scale = args.risk_scale or RISK_SCALE_DEFAULT
    try:
        conds = build_conditions(windows, macro=args.macro, interactions=args.interactions,
                                 max_features=max_features, fin_rows=args.fin_rows,
                                 demean_target=args.demean_target,
                                 risk_axis=args.risk_axis, lambdas=lambdas, models=models,
                                 fin_nan=args.fin_nan, de_exclude=args.de_exclude,
                                 fin_fill=args.fin_fill,
                                 valid_split=args.valid_split,
                                 inner_cv_purge=args.inner_cv_purge, subsample=args.subsample,
                                 size_neutral=args.size_neutral,
                                 train_exclude_index=args.train_exclude_index,
                                 earnings_yield=args.earnings_yield,
                                 inner_cv_score=args.inner_cv_score,
                                 fin_drop=args.fin_drop, value_asof=args.value_asof,
                                 macro_demean=args.macro_demean,
                                 fin_succession=args.fin_succession,
                                 fin_structural=args.fin_structural,
                                 fin_period=args.fin_period,
                                 fin_rows_fallback=args.fin_rows_fallback,
                                 macro_drop=args.macro_drop)
    except ValueError as e:
        raise SystemExit(str(e))
    require_earnings_yield_for_value_asof(conds, models)
    # 列数モードの分母は本番値（プラグイン既定）。**ここで数値を書き写さない**。
    prod_max_features = coerce_params(
        get_plugin(MODEL_SPECS[models[0]][0]).params_schema(), {}).get("max_features")
    # リスク軸の λ と分母は**画面プラグインの既定から取る**（`RISK_LAMBDA_PLUGIN`・#808）。
    # 書き写すと本番が変えたときに黙って別物を測り、`MODEL_SPECS` の設定元から取ると M-6 を
    # M-2 の λ で測る。`--lambdas` 無しで λ が 0 に解決されたら止める（差が構造的にゼロ）。
    default_lam: float | None = None
    specs: dict[str, tuple[str | None, float]] = {}
    production_base: str | None = None
    try:
        if args.risk_axis:
            if lambdas is None:
                default_lam = resolve_risk_lambda(models)
            specs = risk_specs(lambdas, default_lam or 0.0)
            base, production_base = resolve_risk_base(models, specs, args.risk_base)
        elif args.macro:
            # マクロ軸の分母は各モデルの本番の構成（#809）。M-1 は `nomacro`・M-6 は `macro`。
            base = macro_base_cond(models)
        else:
            base = base_of(conds, prod_max_features)
    except ValueError as e:
        raise SystemExit(f"中止: {e}")
    # パネルを借りるモデル（M-6 は M-2 の設定で作る）が自分の既定とずれていたら、読み込む前に止める
    # （#809）。ずれたまま走ると別物を測り、数値はもっともらしく出る。
    mismatches = panel_config_mismatches(models)
    if mismatches:
        raise SystemExit("中止: パネルの設定がモデル自身の既定と違います: " + " / ".join(mismatches))
    if args.risk_base is not None:
        print(f"[risk] base={base}（--risk-base で上書き）/ 画面の既定の並び="
              f"{production_base or '条件に無い'}", flush=True)
    if args.risk_axis and len(set(conds.values())) != 1:
        # μ̂ をビット単位で一致させる前提（パネルと CV を1回に畳む）が崩れている。
        raise SystemExit("中止: リスク軸の条件が同一の Cond を共有していません（μ̂ が条件間でずれる）")
    if args.size_neutral and len(set(conds.values())) != 1:
        # 規模の中立化も同じ前提（#970）。CV が2回に割れると、変換の差に CV の揺れが混ざる。
        raise SystemExit("中止: 規模の中立化の条件が同一の Cond を共有していません（μ̂ が条件間でずれる）")
    # **alpha は検定数から導出する**（定数 ALPHA を窓モードへ流用すると、条件を増やした
    # ぶんの多重比較が補正されないまま「有意」が出る）。
    alpha = bonferroni_alpha(len(models), len(conds))
    n_tests = len(models) * len(METRICS) * max(len(conds) - 1, 1)
    if n_tests != N_TESTS:
        print(f"[warn] 検定数が {n_tests} です（既定のゲートは {N_TESTS}）。"
              f"alpha は {alpha:.5f} へ導出し直しました。ADR-0045 の昇格判定と"
              f"直接は比較できません。", flush=True)
    # 既定の出力先はモードで分ける（`MODE_SUFFIX`）。`mode` フィールドはあるが、
    # ファイル名で取り違えたまま比較するほうが起きやすい。
    mode = mode_of(windows, macro=args.macro, interactions=args.interactions,
                   max_features=max_features, fin_rows=args.fin_rows,
                   demean_target=args.demean_target, risk_axis=args.risk_axis,
                   fin_nan=args.fin_nan, de_exclude=args.de_exclude, fin_fill=args.fin_fill,
                   size_neutral=args.size_neutral,
                   valid_split=args.valid_split, inner_cv_purge=args.inner_cv_purge,
                   subsample=args.subsample, train_exclude_index=args.train_exclude_index,
                   earnings_yield=args.earnings_yield, inner_cv_score=args.inner_cv_score,
                   fin_drop=args.fin_drop, value_asof=args.value_asof,
                   macro_demean=args.macro_demean, fin_succession=args.fin_succession,
                   fin_structural=args.fin_structural,
                   fin_period=args.fin_period, fin_rows_fallback=args.fin_rows_fallback,
                   macro_drop=args.macro_drop)
    default_out = f"momentum_gate{MODE_SUFFIX[mode]}.json"
    if mode == "risk_axis" and models != RISK_MODELS:
        # M-1 と M-6 は分母が違い別々に回す（#808）。同じファイルへ書くと後の run が前の結果を消す。
        default_out = f"momentum_gate{MODE_SUFFIX[mode]}_{'_'.join(models)}.json"
    if mode == "macro" and models != MACRO_MODELS:
        # M-6 は分母が M-1 と違い別に回す（#809）。同じファイルへ書くと M-1 の結果を消す。
        default_out = f"momentum_gate{MODE_SUFFIX[mode]}_{'_'.join(models)}.json"
    if args.risk_base is not None:
        # 分母を上書きした run は、画面の既定を分母にした run（#814 等）と別物。同じ名前へ
        # 書くと前の結果を消す（#816）。
        default_out = default_out[:-len(".json")] + f"_base-{base}.json"
    out_path = Path(args.json_path) if args.json_path else _OUT_DIR / default_out

    # 学習 fold の除外のモード（#1068）の群と圧力日の暦。他モードでは空のまま。
    index_members: frozenset = frozenset()
    index_calendar: tuple = ()
    train_exclude_rows: dict[str, int] = {}
    db = SessionLocal()
    try:
        prices_by_co = _load_prices(args.allow_full_pull)
        # モメンタムは過去履歴を読む。キャッシュが旧世代だと ON 側だけが不当に不利になり
        # 判定が壊れるため（#456 と同型）、起点・終端・規模をここで必ず現す。
        first = min((r.trade_date for rows in prices_by_co.values() for r in rows[:1]),
                    default=None)
        last = max((rows[-1].trade_date for rows in prices_by_co.values() if rows),
                   default=None)
        n_rows = sum(len(r) for r in prices_by_co.values())
        print(f"weekly px cache: cos={len(prices_by_co)} rows={n_rows} "
              f"range={first}..{last}", flush=True)

        # 財務は**条件が使う行の基準ごと**に読む（#424 子3）。基準は `use_fin_rows` の内側で
        # 決まり、`_load_financials` はそれに従う。行の基準モードでは両方をキャッシュせずに
        # 同じ実行の中で読む（片方の pickle だけが古い世代だと、差に鮮度の差が混ざる）。
        fins: dict[str, dict] = {}
        companies: dict = {}
        for src in [x for x in FIN_ROW_SOURCES if any(c.fin_rows == x for c in conds.values())]:
            with use_fin_rows(src):
                fins[src], companies = _load_financials(db, use_cache=(mode not in TTM_MODES))
            n_rows = sum(len(rows) for rows in fins[src].values())
            print(f"panel src[{src}]: fin_cos={len(fins[src])} fin_rows={n_rows} "
                  f"companies={len(companies)}", flush=True)
        ttm_rows = ttm_row_count(fins)
        # 財務の空欄の内訳（#916）の会計基準。CPU 計算の前に読み、読取トランザクションを残さない
        std_by_pe = load_standards(db) if mode == "fin_nan" else {}
        # 規模の中立化（#970）の時価総額。M-6 を本番の後処理（#995）で測る軸でも要る。同じく CPU 計算の前に読む
        m6_post = any(m6_production_post(m, mode) for m in models)
        # **以下の4つは断面の行へ後から突き合わせる材料なので、断面と同じ行の基準で読む**（#1444）。TTM 側がある
        # ときは「通期＋TTM」から読む——通期の行は両方の VIEW で同じ値なので、通期側の条件も同じ材料で足りる。
        with use_fin_rows("with_ttm" if "with_ttm" in fins else "annual"):
            market_caps = load_market_caps(db) if (mode == "size_neutral" or m6_post) else {}
            # 「無い」空欄を 0 で埋める判定の生の値（#950・#983）。M-2 / M-6 を埋める条件があるときだけ読む
            fill_sources = (load_fill_sources(db)
                            if any(fin_source_key(c, MODEL_SPECS[m][2])[2]
                                   for c in conds.values() for m in models) else {})
            # PER → E/P（#1082）。差し替える条件があるときだけ読む
            ey_sources = (load_earnings_yields(db)
                          if any(fin_source_key(c, MODEL_SPECS[m][2])[3]
                                 for c in conds.values() for m in models) else {})
            # 株式移転の前身から前年比を埋める材料（#1465）。埋める条件があるときだけ読む（通期の VIEW から・台帳の社だけ）
            succession_sources = (load_succession_sources(db)
                                  if any(fin_source_key(c, MODEL_SPECS[m][2])[4]
                                         for c in conds.values() for m in models) else {})
            # 12 か月でない決算の月数（#1478）。直す条件があるときだけ読む（通期の期末日だけ）
            period_sources = (period_month_sources(annual_period_months(db))
                              if any(fin_source_key(c, MODEL_SPECS[m][2])[6]
                                     for c in conds.values() for m in models) else {})
            # 割安の指標を各月末の株価で計算する材料（#1420）。M-2 / M-6 で使う条件があるときだけ読む
            value_sources = (load_value_sources(db)
                             if any(c.value_asof for c in conds.values())
                             and any(MODEL_SPECS[m][2] != "m1" for m in models) else None)
        if value_sources is not None and not value_sources:
            raise SystemExit("中止: 割安の指標の材料を1行も読めませんでした（financial_metrics）。"
                             "本番と違う値のまま測ることになる")
        if mode == "train_exclude_index":
            # 台帳は CPU 計算の前に読む。読めなければ止める（空の群で回ると「差なし」だけが残る）。
            try:
                index_members = IE.members(IE.load_ledger(db), *TRAIN_EXCLUDE_INDEX_GROUP)
            except IE.IndexLedgerError as e:
                raise SystemExit(f"中止: 指数イベント台帳が使えません: {e}")
            if not index_members:
                raise SystemExit(f"中止: 台帳に {TRAIN_EXCLUDE_INDEX_GROUP} の社が1社もいません")
            index_calendar = S.pressure_calendar(IE.STEPS_2022)
            print(f"[train_exclude_index] {TRAIN_EXCLUDE_INDEX_GROUP}: members={len(index_members)} "
                  f"pressure days={len(index_calendar)}", flush=True)
        if mode in TTM_MODES:
            if not ttm_rows or ttm_rows <= 0:
                raise SystemExit(
                    f"中止: 通期＋TTM 側に TTM 行が読めていません（差 {ttm_rows} 行）。"
                    "このまま比べると両側が同じデータになり「差なし」だけが残る。"
                    "ttm_financial_records（夜間の rebuild_ttm_financial_records）を確認してください")
            print(f"ttm rows: {ttm_rows}", flush=True)

        # マクロは**必要な種別の和集合**を1度だけ読む（M-1 の44系列は M-2 の53系列の
        # 部分集合だが、それに寄りかからず和集合を取る＝将来どちらかが増えても壊れない）。
        kinds = sorted({MODEL_SPECS[m][2] for m in models})
        macro_names = sorted({n for k in kinds for n in macro_names_for(k)})
        mkey = hashlib.md5(",".join(macro_names).encode()).hexdigest()[:10]
        macro_cache = (cached(f"bakeoff_macro_{mkey}",
                              lambda: preload_macro(db, prices_by_co, macro_names))
                       if macro_names else {})
        db.commit()   # 以降の CPU 計算中に読取トランザクションを残さない（#411）

        # ── 1. 各条件 × 各パネル種別を構築し、母集団の差をそのまま現す ────────────
        #
        # **パネルは (条件, 種別) で持つ。** M-2/M-6 は同じ種別なので1枚を共有し（従来どおり）、
        # M-1 は strict のため別の1枚になる。ここを共有すると M-1 を M-2 の母集団で測る。
        panels: dict[tuple, tuple] = {}
        stats: dict[str, dict] = {}
        # **同じ `Cond` なら同じパネルを使い回す**（#709）。リスク軸モードは3条件とも本番構成の
        # 同一 `Cond` なので、畳まないと同じ構築を3回払ううえ、**μ̂ が3条件で完全一致する保証が
        # 無くなる**——わずかでもずれると軸の差と混ざる（#697 と同型）。他モードは条件ごとに
        # `Cond` が違うので、この畳み込みは1件も当たらず挙動が変わらない。
        # パネルへ渡す財務の写しを `fin_source_key`（行の基準, D/E を空欄にする業種, 0 で埋めるか）ごとに1回だけ
        # 作る（`build_fin_sources`）。元の `fins` は書き換えない（他の条件が同じ財務を読む）。
        fin_srcs, de_nulled_rows, fin_filled_by_rows = build_fin_sources(conds, kinds, fins, fill_sources,
                                                                          ey_sources, succession_sources,
                                                                          period_sources)
        ttm_fallback_info: dict = {}     # 空欄のある TTM 行を通期へ戻すモード（#1530）だけが使う
        if mode in TTM_MODES:
            ttm_cond = next(c for c in conds.values() if c.fin_rows == "with_ttm")
            for kind in kinds:
                features = coerce_params(get_plugin("macro_risk_return" if kind == "m1" else "macro_gbdt")
                                         .params_schema(), {})["fin_features"]
                annual_src = fin_srcs[fin_source_key(conds[FIN_ROWS_BASE_COND], kind)]
                ttm_key = fin_source_key(ttm_cond, kind)
                n_ttm, n_complete = complete_ttm_rows(annual_src, fin_srcs[ttm_key], features)
                print(f"[{mode}/{kind}] ttm rows with every financial feature present: {n_complete} / {n_ttm}",
                      flush=True)
                if not n_complete:
                    raise SystemExit(f"中止: 財務特徴量がそろった TTM 行が1行もありません（{kind}・TTM 行 {n_ttm}）。"
                                     "TTM 行が断面へ1行も入らないまま比べることになる（#1444）")
                if ttm_cond.ttm_fallback:
                    # 時価総額の行選びは埋める前の財務（`fins`）を読むので、両方を差し替える（#1530）
                    fin_srcs[ttm_key], fins[ttm_cond.fin_rows], n_dropped = fall_back_to_annual(
                        annual_src, fin_srcs[ttm_key], fins[ttm_cond.fin_rows], features)
                    ttm_fallback_info[kind] = {"dropped_rows": n_dropped, "kept_rows": n_complete}
                    print(f"[{mode}/{kind}] incomplete ttm rows removed (those months use the annual row): "
                          f"{n_dropped}", flush=True)
        built: dict[tuple, tuple] = {}
        for cond, c in conds.items():
            # 鍵は CV だけに効く欄を外した `Cond`（#971）。内側 CV のモードは2条件で1枚を共有する。
            pc = panel_cond(c)
            for kind in kinds:
                if (pc, kind) not in built:
                    fin_src = fin_srcs[fin_source_key(c, kind)]
                    built[(pc, kind)] = _build(
                        kind, args, prices_by_co, fin_src, companies,
                        macro_cache, c.use_momentum, c.momentum_window,
                        c.use_macro, c.build_interactions, c.max_features,
                        c.demean_target, fin_nan_ok=c.fin_nan_ok, fin_drop=c.fin_drop,
                        value_sources=value_sources if c.value_asof else None, macro_drop=c.macro_drop)
                s, m, i, feats = built[(pc, kind)]
                panels[(cond, kind)] = (s, m, i, feats)
                st = _panel_stats(s, i, feats)
                # **選ばれた列名を残す**（#615）。M-1 は BIC が列を選ぶので、数だけでは
                # 「マクロ無しの4列が何か」「交差項が上限を食い尽くしているか」が分からない。
                # 標準出力は先頭だけ・JSON には全件（判断は生値で行う）。
                st["features"] = list(feats)
                stats[f"{cond}|{kind}"] = st
                head = ", ".join(feats[:_FEATURE_PREVIEW])
                more = f", +{len(feats) - _FEATURE_PREVIEW}" if len(feats) > _FEATURE_PREVIEW else ""
                print(f"[{cond}/{kind}] mw={c.momentum_window if c.use_momentum else '-'} "
                      f"rows={c.fin_rows}{'(complete only)' if c.ttm_fallback else ''} "
                      f"macro={'on' if c.use_macro else 'off'} "
                      f"inter={'on' if c.build_interactions else 'off'} "
                      f"maxfeat={c.max_features or '-'} "
                      f"target={'demean' if c.demean_target else 'raw'} "
                      f"fin_blank={'nan' if c.fin_nan_ok else 'drop'} "
                      f"de_null_inds={len(c.de_null_industries)} "
                      f"fin_fill={'on' if c.fin_fill else 'off'} "
                      f"value={'asof' if c.value_asof else 'fixed'} "
                      f"inner_cv={c.inner_cv} "
                      f"valid_split={c.valid_split} "
                      f"subsample={c.subsample} "
                      f"train_exclude_index={'on' if c.train_exclude_index else 'off'} "
                      f"months={st['months']} ({st['first_ym']}..{st['last_ym']}) "
                      f"samples={st['samples']} companies={st['companies']} "
                      f"features={st['n_features']} [{head}{more}]", flush=True)

        # 学習 fold の除外のモード（#1068）では、落とす行がパネルにあるかを CV の前に数える。0 行のまま走ると
        # 両条件が同じ CV になり「差なし」だけが残る（台帳の社コードとパネルの社コードの食い違い等）。
        if mode == "train_exclude_index":
            for kind in kinds:
                rows = index_exclusion_rows(panels[(base, kind)][2], index_members, index_calendar)
                train_exclude_rows[kind] = sum(len(v) for v in rows.values())
                print(f"[train_exclude_index/{kind}] rows to drop from training: {train_exclude_rows[kind]} "
                      f"over {len(rows)} months ({min(rows, default='-')}..{max(rows, default='-')})",
                      flush=True)
            if not all(train_exclude_rows.values()):
                raise SystemExit(f"中止: 学習から落とす行がパネルに1行もありません {train_exclude_rows}")

        # 行の基準モードでは、切替が**断面まで届いたか**を確かめてから CV に入る。TTM 行が
        # 表にあっても1行も選ばれなければ両条件は同じパネルで、「差なし」だけが残る。
        changed_rows: dict[str, int] = {}
        if mode in TTM_MODES:
            for cond in conds:
                if cond == base:
                    continue
                for kind in kinds:
                    n = count_changed_rows(panels[(base, kind)], panels[(cond, kind)])
                    changed_rows[f"{cond}|{kind}"] = n
                    print(f"[{cond}/{kind}] rows whose features differ from {base}: {n}",
                          flush=True)
            if not all(changed_rows.values()):
                raise SystemExit(
                    f"中止: 行の基準を切り替えても特徴量が1行も変わっていません {changed_rows}。"
                    "TTM 行が as-of の選択で1行も選ばれていない可能性がある")
        # 空欄のある TTM 行を戻すモードでは、通期側の行が1行も失われていないことも確かめる（#1530）。間引いた回
        # （--smoke・--stride）は月の中の並びで社を間引くので、2条件で残る社がずれる＝照合しない。
        if mode == "fin_rows_fallback":
            for kind in kinds:
                n_base, n_cond = (stats[f"{c}|{kind}"]["samples"] for c in (base, TTM_FALLBACK_COND))
                lost = lost_base_rows(panels[(base, kind)], panels[(TTM_FALLBACK_COND, kind)]) if args.stride == 1 else None
                ttm_fallback_info[kind].update(samples={base: n_base, TTM_FALLBACK_COND: n_cond}, lost_base_rows=lost)
                print(f"[{mode}/{kind}] samples {base}={n_base} {TTM_FALLBACK_COND}={n_cond} "
                      f"{base} rows missing from {TTM_FALLBACK_COND}: {'not checked (thinned)' if lost is None else lost}",
                      flush=True)
                if lost:
                    raise SystemExit(f"中止: 空欄のある TTM 行が通期の行へ戻っていません（{kind}: {base} の {lost} 行が "
                                     f"{TTM_FALLBACK_COND} に無い）")

        # 割安の指標のモードも同じ（#1420）。作り直した値が1行も違わなければ「差なし」だけが残る。
        if mode == "value_asof":
            for kind in kinds:
                n = count_changed_rows(panels[(base, kind)], panels[("asof", kind)])
                changed_rows[f"asof|{kind}"] = n
                print(f"[asof/{kind}] rows whose features differ from {base}: {n} "
                      f"/ {stats[f'{base}|{kind}']['samples']}", flush=True)
            if not all(changed_rows.values()):
                raise SystemExit(f"中止: 割安の指標を作り直しても特徴量が1行も変わっていません {changed_rows}")
            print("[note] both sides have the same rows and targets; the only difference is the price date "
                  "behind per (E/P) / pbr / div_yield / nc_ratio", flush=True)

        # マクロ列の置き換えのモード（#1421）では、列の出し入れが想定どおりかを先に確かめる。月平均の確認は次の段で兼ねる。
        macro_demean_info: dict = {}
        if mode == "macro_demean":
            feats_by_cond = {cond: panels[(cond, "gbdt")][3] for cond in conds}
            problems = macro_demean_reach_problems(feats_by_cond, macro_names_for("gbdt"))
            if problems:
                raise SystemExit("中止: マクロ列の出し入れが断面に届いていません: " + " / ".join(problems))
            share = between_month_share(panels[(MACRO_DEMEAN_CONTROL_COND, "gbdt")][0],
                                        feats_by_cond[MACRO_DEMEAN_CONTROL_COND])
            macro_demean_info = {"n_features": {c: len(f) for c, f in feats_by_cond.items()},
                                 "between_month_share": share}
            print("[macro_demean] features: "
                  + " ".join(f"{c}={n}" for c, n in macro_demean_info["n_features"].items()), flush=True)
            print("[macro_demean] share of each feature's variance that is month-to-month (p1-p99 clipped): "
                  + " ".join(f"{f}={_num(v)}" for f, v in share.items()), flush=True)

        # 棄却したマクロ列を外すモード（#1573）では、列だけが動き、行が動いていないことを CV の前に確かめる。
        macro_drop_info: dict = {}
        if mode == "macro_drop":
            drop_panels = {cond: (panels[(cond, "gbdt")][0], panels[(cond, "gbdt")][2], panels[(cond, "gbdt")][3])
                           for cond in conds}
            problems = macro_drop_reach_problems(drop_panels)
            if problems:
                raise SystemExit("中止: マクロ列を外す切り替えが断面に届いていません: " + " / ".join(problems))
            macro_drop_info = {"n_features": {c: len(p[2]) for c, p in drop_panels.items()},
                               "dropped": {c: list(cols) for c, cols in MACRO_DROP_CONDS.items()}}
            print("[macro_drop] features: "
                  + " ".join(f"{c}={n}" for c, n in macro_drop_info["n_features"].items())
                  + " (same rows on all sides)", flush=True)

        # 目的変数モードでも、変換が**断面まで届いたか**を CV の前に確かめる（#615）。
        # 両条件が同じパネルのまま走ると、fin_rows と同じく「差なし」だけが残る。
        target_month_mean: dict[str, float] = {}
        if mode in ("demean_target", "macro_demean"):
            for (cond, kind), (s, _m, _i, _f) in panels.items():
                target_month_mean[f"{cond}|{kind}"] = max_abs_month_mean(s)
                print(f"[{cond}/{kind}] max |monthly mean of target| = "
                      f"{target_month_mean[f'{cond}|{kind}']:.3e}", flush=True)
            problems = demean_reach_problems(target_month_mean, conds)
            if problems:
                raise SystemExit("中止: 目的変数の月平均除去が断面に届いていません: "
                                 + " / ".join(problems))
            print("[note] bottom_q_return / quantile_returns are excess over the monthly "
                  "mean on the demean side; rank_ic / long_short / short_side are "
                  "within-month and unaffected by the shift", flush=True)

        # 財務の空欄モードでも、切り替えが**断面まで届いたか**を CV の前に確かめる（#938）。
        # nan 側は drop 側を含むので、サンプル数が増えていなければ同じパネルを比べることになる。
        fin_nan_samples: dict[str, int] = {}
        if mode == "fin_nan":
            fin_nan_samples = {key: st["samples"] for key, st in stats.items()}
            for key, n in fin_nan_samples.items():
                print(f"[{key}] samples={n}", flush=True)
            problems = fin_nan_reach_problems(fin_nan_samples, kinds)
            if problems:
                raise SystemExit("中止: 財務の空欄の切り替えが断面に届いていません: "
                                 + " / ".join(problems))
            print("[note] the common domain is the drop side (complete financials); the effect "
                  "of predicting companies with blank financials shows only in raw levels",
                  flush=True)

        # 列を外すモードでも、切り替えが**断面まで届いたか**を CV の前に確かめる（#1145）。
        fin_drop_samples: dict[str, int] = {}
        if mode == "fin_drop":
            fin_drop_samples = {key: st["samples"] for key, st in stats.items()}
            for key, st in stats.items():
                print(f"[{key}] samples={st['samples']} companies={st['companies']} "
                      f"features={st['n_features']}", flush=True)
            problems = fin_drop_reach_problems(fin_drop_samples,
                                               {key: st["features"] for key, st in stats.items()}, kinds)
            if problems:
                raise SystemExit("中止: 列を外す切り替えが断面に届いていません: " + " / ".join(problems))
            print("[note] the common domain is the keep side (all 25 columns complete); the effect of "
                  "predicting the added companies shows only in raw levels and the company counts",
                  flush=True)

        # D/E の業種除外モードでも、切り替えが**断面まで届いたか**を CV の前に確かめる（#940）。
        de_exclude_samples: dict[str, int] = {}
        if mode == "de_exclude":
            de_exclude_samples = {key: st["samples"] for key, st in stats.items()}
            for key, n in de_exclude_samples.items():
                print(f"[{key}] samples={n}", flush=True)
            problems = de_exclude_reach_problems(de_nulled_rows, de_exclude_samples, kinds)
            if problems:
                raise SystemExit("中止: D/E の業種除外が断面に届いていません: " + " / ".join(problems))

        # 空欄を 0 で埋めるモードでも、切り替えが**断面まで届いたか**を CV の前に確かめる（#950）。
        fin_fill_samples: dict[str, int] = {}
        if mode == "fin_fill":
            fin_fill_samples = {key: st["samples"] for key, st in stats.items()}
            for key, n in fin_fill_samples.items():
                print(f"[{key}] samples={n}", flush=True)
            # `--fin-fill` の条件はどちらも通期のみ（`build_conditions`）
            problems = fin_fill_reach_problems(fin_filled_by_rows.get(FIN_ROWS_BASE_COND, {}),
                                               fin_fill_samples, kinds)
            if problems:
                raise SystemExit("中止: 空欄の 0 埋めが断面に届いていません: " + " / ".join(problems))

        # リスク軸モードの R は CV の前に作る（軸ごとに `(ym, ec) → R`）。パネルは全条件で
        # 同一なので `base` のものを使う。**R は軸ごとに1回だけ作り**、λ 違いの条件で同じ表を
        # 共有する（条件ごとに取ると、同じ中身を λ の数だけ計算するだけ）。
        risk_maps: dict[str, dict] = {}
        if mode == "risk_axis":
            producer = get_producer_scores(db)
            ids0 = panels[(base, MODEL_SPECS[models[0]][2])][2]
            axis_maps = {axis: risk_by_ym(axis, prices_by_co, ids0, producer)
                         for axis in {a for a, _l in specs.values()}}
            risk_maps = {cond: axis_maps[specs[cond][0]] for cond in conds}
            print(f"[risk] scale={risk_scale} base={base} conds=" + ", ".join(
                f"{c}:{specs[c][0] or '-'}@{specs[c][1]:g}({len(risk_maps[c])} rows)"
                for c in conds), flush=True)
            print(f"[risk] r_macro producer companies={len(producer)} "
                  "（**時点不変**: beta と Sigma_macro は単一 run のスナップショット＝"
                  "過去の月にも 2026年推定の値を当てている。未来情報を含む上限として読む）",
                  flush=True)
            if not producer:
                raise SystemExit(
                    "中止: macro_beta の producer が空です（r_macro が全社で作れない）。"
                    "macro_beta_loadings / macro_beta_meta に live の run があるか確認してください")

        # 規模の中立化モードの log 時価総額も CV の前に作る（#970）。パネルは2条件で同一なので
        # `base` のものを使い、行の選び方は断面と同じ（`log_market_cap_by_ym`）。
        logcap: dict[tuple[str, str], float] = {}
        if mode == "size_neutral":
            ids0 = panels[(base, MODEL_SPECS[models[0]][2])][2]
            logcap = log_market_cap_by_ym(ids0, fins[conds[base].fin_rows], market_caps)
            n_ids = sum(len(v) for v in ids0.values())
            print(f"[size] panel rows with market cap: {len(logcap)} / {n_ids} "
                  f"(without: {n_ids - len(logcap)}; dropped from BOTH sides)", flush=True)
            if not logcap:
                raise SystemExit(
                    "中止: 時価総額が1行も取れません（両条件が同じ予測になる）。"
                    "financial_metrics の market_cap と、断面が使う通期の行を確認してください")
        # M-6 の本番の後処理（規模の中立化・#995）に使う log 時価総額。条件ごとにパネルと財務の行の基準が
        # 違いうるので条件ごとに作る。時価総額の無い行は本番と同じく補正しない（落とさない）。
        prod_logcap: dict[str, dict] = {}
        if m6_post:
            kind6 = MODEL_SPECS["elasticnet"][2]
            for cond in conds:
                prod_logcap[cond] = log_market_cap_by_ym(
                    panels[(cond, kind6)][2], fins[conds[cond].fin_rows], market_caps)
            print("[size] M-6 is scored after the production size neutralization (#995): "
                  "panel rows with market cap "
                  + " ".join(f"{c}={len(v)}/{sum(len(x) for x in panels[(c, kind6)][2].values())}"
                             for c, v in prod_logcap.items()), flush=True)
            if not all(prod_logcap.values()):
                raise SystemExit(
                    "中止: M-6 の本番の後処理（規模の中立化・#995）に使う時価総額が1行も取れない条件があります。"
                    "このまま測ると M-6 を本番と違う予測（無補正）で測る。financial_metrics の market_cap を"
                    "確認してください")

        # ── 2. 各条件 × 各モデルを走らせる（残差も受け取る）────────────────────
        results: dict[str, dict] = {}
        # パネルと同じ理由で CV も `Cond` 単位に畳む（#709）。**μ̂ をビット単位で同一にする**
        # のが目的で、速さは副産物。`_parts` は pop で消えるので memo 側に取り分けておく。
        # （この段の残差は raw 水準の表示にしか使わない。主判定が読むのは共通月で走らせ
        #  直した `cparts` のほう。）
        ran: dict[tuple, tuple] = {}
        # 全月の段の残差（M-6 は本番の後処理の後・#995）。後段の内訳と OOF の CSV はここから読む
        # （memo の `ran` は後処理の前の残差なので、直接読むと M-6 を本番と違う予測で数える）。
        full_parts: dict[str, tuple] = {}
        for cond in conds:
            for model in models:
                estimator, kind = MODEL_SPECS[model][1], MODEL_SPECS[model][2]
                memo = (conds[cond], kind, model)
                if memo not in ran:
                    s, m, i, feats = panels[(cond, kind)]
                    # 種ごとの残差は予測の後処理で条件を作るモードでだけ持つ（条件ごとの種の幅を
                    # 作り直すため・#962・#970）。
                    fresh = run_seeds(estimator, s, m, i, feats, pca=0, seeds=args.seeds,
                                      return_parts=True,
                                      return_seed_parts=(mode in SEED_RESCORED_MODES),
                                      opts=cv_opts(conds[cond], model),
                                      train_exclude=train_exclude_of(conds[cond], i, index_members,
                                                                     index_calendar))
                    ran[memo] = (fresh, fresh.pop("_parts"), fresh.pop("_seed_parts", None))
                out, part, seed_parts = ran[memo]
                if m6_production_post(model, mode):
                    # M-6 の本番は規模を中立化した予測（#995）。同じ CV の残差へ本番の後処理を当て、oof を
                    # 作り直す。`out` は下のリスク軸と同じ理由で複製し、memo の `part` は書き換えない。後段の
                    # 変換（リスク軸の U）も中立化した予測に掛かる（画面の U = μ − λR と同じ）。
                    part = (neutralize_size_by_ym(part[0], part[1], prod_logcap[cond])[0], part[1])
                    out = {**out, "oof": oof_backtest(part[0], n_quantiles=RISK_QUANTILES,
                                                      meta_by_ym=part[1], rebalance_per_year=4)}
                full_parts[f"{cond}|{model}"] = part
                if mode == "risk_axis":
                    # 同じ CV の残差へ条件ごとの U 変換を当て、oof を作り直す。**`out` を
                    # 複製する**——memo は3条件で共有しているので、その場で書き換えると
                    # 他の条件の水準まで書き換わる。
                    rr, mm, _drop = apply_risk_axis(part[0], part[1], risk_maps[cond],
                                                    specs[cond][1],
                                                    standardize=(risk_scale == "z"))
                    out = {**out, "oof": oof_backtest(rr, n_quantiles=RISK_QUANTILES,
                                                      meta_by_ym=mm, rebalance_per_year=4)}
                    # `seeds` は変換前の μ̂ の幅なので、条件の U で測り直す（#962）。
                    if out.get("seeds") and seed_parts:
                        out["seeds"] = risk_axis_seeds(out["seeds"], seed_parts, risk_maps[cond],
                                                       specs[cond][1],
                                                       standardize=(risk_scale == "z"))
                if mode == "size_neutral" and cond != base:
                    # 同じ CV の残差へ規模の中立化を当て、oof を作り直す（#970）。`out` はリスク軸と
                    # 同じ理由で複製する。この段は raw の水準の表示用で、時価総額の無い行はここで落ちる。
                    rr, mm, _drop = size_neutralize(part[0], part[1], logcap)
                    out = {**out, "oof": oof_backtest(rr, n_quantiles=RISK_QUANTILES,
                                                      meta_by_ym=mm, rebalance_per_year=4)}
                    if out.get("seeds") and seed_parts:
                        out["seeds"] = rescore_seeds(
                            out["seeds"], seed_parts,
                            lambda r, mt: size_neutralize(r, mt, logcap)[:2], "size_neutral")
                if out.get("error"):
                    print(f"  {model}: ERROR {out['error']}", flush=True)
                results[f"{cond}|{model}"] = out
                o = out["oof"]
                print(f"  [{cond}] {MODEL_LABELS[model]:<18} "
                      f"rank-IC={_num(o['rank_ic']['mean'])} "
                      f"(std={_num(o['rank_ic'].get('std'))}) "
                      f"short_side={_num(o.get('short_side_spread'))} "
                      f"folds={out['n_folds']} ({out['elapsed_sec']}s)", flush=True)
                if out.get("seeds"):
                    print("    " + seed_spread_line(out["seeds"]), flush=True)

        # 内側 CV の空白のモード（#979）では、区切り方の切り替えが**CV まで届いたか**を確かめる（#971 と同じ確かめ方・
        # 候補は `rows` 以外の区切り方を診断値に積む）。パネルは同一なので、届かないと両条件が同じ CV になり
        # 「差なし」だけが残る。
        if mode == "inner_cv_purge":
            problems = inner_cv_reach_problems(
                {key: out.get("diag") for key, out in results.items()}, conds)
            if problems:
                raise SystemExit("中止: 内側 CV の切り替えが CV に届いていません: " + " / ".join(problems))
            print("[note] both sides share one panel; the only difference is how M-6 picks "
                  "alpha / l1_ratio inside each training fold", flush=True)
        # 選ぶ基準のモード（#1116）も同じ。届かないと両条件が同じ CV になる。
        if mode == "inner_cv_score":
            problems = inner_score_reach_problems(
                {key: out.get("diag") for key, out in results.items()}, conds)
            if problems:
                raise SystemExit("中止: 選ぶ基準の切り替えが CV に届いていません: " + " / ".join(problems))
            print("[note] both sides share one panel and the same inner CV splits; the only difference is "
                  "whether M-6 picks alpha / l1_ratio by squared error or by inner rank-IC", flush=True)
        if mode == "inner_cv_purge":
            # 学習月の少ない fold では空白が縮む（`purged_month_plan`）。fold の平均を出して、どれだけ入ったかを読む。
            for key, out in results.items():
                gap = (out.get("diag") or {}).get("inner_cv_gap")
                if gap is not None:
                    print(f"[note] {key}: mean inner CV gap = {gap} months "
                          f"(cap {_purge_gap_months()})", flush=True)
        # 検証集合のモードも同じ（#976）。fit_predict の例外は fold ごと捨てられるので、届かないと
        # 片方の条件の fold が黙って欠けるか、両条件が同じ取り方になる。
        if mode == "valid_split":
            problems = valid_split_reach_problems(
                {key: out.get("diag") for key, out in results.items()}, conds)
            if problems:
                raise SystemExit("中止: 検証集合の切り替えが CV に届いていません: " + " / ".join(problems))
            print("[note] both sides share one panel; the only difference is how M-2 takes "
                  "the early-stopping validation set inside each training fold", flush=True)
        # 行の抽出の割合のモード（#989）も同じ確かめ方（候補は既定以外の割合を診断値に積む）。
        if mode == "subsample":
            problems = subsample_reach_problems(
                {key: out.get("diag") for key, out in results.items()}, conds)
            if problems:
                raise SystemExit("中止: 行の抽出の割合の切り替えが CV に届いていません: " + " / ".join(problems))
            print("[note] both sides share one panel; the only difference is the share of training rows "
                  "each M-2 tree samples (subsample)", flush=True)
        # 学習 fold の除外のモード（#1068）も、除外が CV まで届いたかを確かめる。評価域は2条件で同じ。
        if mode == "train_exclude_index":
            problems = train_exclude_reach_problems(results, conds)
            if problems:
                raise SystemExit("中止: 学習 fold の除外が CV に届いていません: " + " / ".join(problems))
            for key, out in results.items():
                if out.get("train_excluded") is not None:
                    print(f"[train_exclude_index] {key}: rows dropped from training per fold = "
                          f"{out['train_excluded']}", flush=True)
            print("[note] both sides share one panel and the same test rows; the only difference is "
                  "which rows each training fold sees", flush=True)
    finally:
        db.close()

    # ── 3. 共通月で走らせ直し、さらに共通 (ym,ec) 域へ制限する（主判定）────────
    #
    # **月を揃えないと fold の位相がずれて共通域が空になる**（初回実測で実際に踏んだ）。
    # `walk_forward_cv_monthly` は月リストの先頭から min_train_months+embargo_months を空けて
    # step_months=3 刻みで test 月を選ぶため、パネルの開始月が1ヶ月でも違うと test 月が
    # 3ヶ月周期の別位相になり **一度も一致しない**（実測: off=2019-12 起点/69ヶ月 と
    # on=2020-07 起点/62ヶ月 で共通 (ym,ec) が 0 件）。よって共通月へ制限したパネルで
    # 走らせ直す。ここまでが「fold を揃える」段で、そのあと同一 fold の中で銘柄集合を
    # 揃えるのが (ym,ec) 制限の段になる。
    # 共通月は**パネル種別ごと**に取る。M-1（strict）と M-2 の月を交差させると、
    # どちらの比較にも要らない月まで落ちて両方が不当に狭くなる（比較したいのは
    # 「同じモデルの条件間」であって「モデル間」ではない）。
    common_yms = {kind: set.intersection(*[set(panels[(c, kind)][0]) for c in conds])
                  for kind in kinds}
    for kind in kinds:
        ys = common_yms[kind]
        print(f"\n=== common months [{kind}]: {len(ys)} "
              f"({min(ys, default='-')}..{max(ys, default='-')}) ===", flush=True)
    cpanels = {(cond, kind): _restrict_months(panels[(cond, kind)], common_yms[kind])
               for cond in conds for kind in kinds}
    cparts: dict[str, tuple] = {}
    cruns: dict[str, dict] = {}
    flat_periods: dict[str, list[str]] = {}     # 使うのは `macro_demean`（#1421）・`fin_rows_fallback`（#1530）・`macro_drop`（#1573）
    cran: dict[tuple, tuple] = {}       # 共通月パネルでも `Cond` 単位に畳む（上と同じ理由）
    for cond in conds:
        for kind in kinds:
            cs, _cm, ci, cfeats = cpanels[(cond, kind)]
            st = _panel_stats(cs, ci, cfeats)
            print(f"[{cond}/{kind}/common-months] months={st['months']} "
                  f"samples={st['samples']} companies={st['companies']} "
                  f"features={st['n_features']}", flush=True)
        for model in models:
            estimator, kind = MODEL_SPECS[model][1], MODEL_SPECS[model][2]
            memo = (conds[cond], kind, model)
            if memo not in cran:
                s, m, i, feats = cpanels[(cond, kind)]
                fresh = run_seeds(estimator, s, m, i, feats, pca=0, seeds=args.seeds,
                                  return_parts=True, opts=cv_opts(conds[cond], model),
                                  train_exclude=train_exclude_of(conds[cond], i, index_members,
                                                                 index_calendar))
                cran[memo] = (fresh, fresh.pop("_parts"))
            out, part = cran[memo]
            if mode in ("macro_demean", "fin_rows_fallback", "macro_drop"):
                # 判定が 0 として数える期。規模の中立化の前の予測で見る（#1421）。
                flat_periods[f"{cond}|{model}"] = flat_prediction_periods(part[0])
            if m6_production_post(model, mode):
                # 主判定が読む共通月の run にも本番の後処理を当てる（#995・上と同じ）。共通域・検定・内訳・
                # OOF の CSV はすべて `cparts` から読むので、ここで当てれば下流は M-6 の本番の予測を測る。
                part = (neutralize_size_by_ym(part[0], part[1], prod_logcap[cond])[0], part[1])
                out = {**out, "oof": oof_backtest(part[0], n_quantiles=RISK_QUANTILES,
                                                  meta_by_ym=part[1], rebalance_per_year=4)}
            cparts[f"{cond}|{model}"] = part
            cruns[f"{cond}|{model}"] = out
            if out.get("error"):
                print(f"  {model}: ERROR {out['error']}", flush=True)
    # 主判定が読む共通月の run でも、内側 CV の切り替えが届いたかを確かめる（#971・上と同じ）。
    if mode == "inner_cv_purge":
        problems = inner_cv_reach_problems(
            {key: out.get("diag") for key, out in cruns.items()}, conds)
        if problems:
            raise SystemExit("中止: 内側 CV の切り替えが CV に届いていません（共通月）: "
                             + " / ".join(problems))
    if mode == "inner_cv_score":
        problems = inner_score_reach_problems(
            {key: out.get("diag") for key, out in cruns.items()}, conds)
        if problems:
            raise SystemExit("中止: 選ぶ基準の切り替えが CV に届いていません（共通月）: "
                             + " / ".join(problems))
    if mode == "valid_split":
        problems = valid_split_reach_problems(
            {key: out.get("diag") for key, out in cruns.items()}, conds)
        if problems:
            raise SystemExit("中止: 検証集合の切り替えが CV に届いていません（共通月）: "
                             + " / ".join(problems))
    if mode == "subsample":
        problems = subsample_reach_problems(
            {key: out.get("diag") for key, out in cruns.items()}, conds)
        if problems:
            raise SystemExit("中止: 行の抽出の割合の切り替えが CV に届いていません（共通月）: "
                             + " / ".join(problems))
    if mode == "train_exclude_index":
        problems = train_exclude_reach_problems(cruns, conds)
        if problems:
            raise SystemExit("中止: 学習 fold の除外が CV に届いていません（共通月）: " + " / ".join(problems))

    print("\n=== common (ym,ec) restriction ===", flush=True)
    common_results: dict[str, dict] = {}
    common_info: dict[str, dict] = {}
    # リスク軸モードの健全性（#709）。R が全軸で揃わず落とした行数と、U の分位ごとの
    # リスク調整後の姿。他モードでは空のまま。
    risk_dropped: dict[str, int] = {}
    risk_profiles: dict[str, list] = {}
    # 規模の中立化モード（#970）。時価総額が無くて両条件から落とした行数と、規模の十分位ごとの
    # placement bias（#947 と同じ定義）。他モードでは空のまま。
    size_dropped: dict[str, int] = {}
    size_deciles: dict[str, dict] = {}
    # 十分位の内訳と同じ行の OOF（#1009）。ループの後で JSON の隣の CSV へ書く。
    size_oof: dict[str, list[tuple]] = {}
    for model in models:
        kind = MODEL_SPECS[model][2]
        aligned = {cond: _align(cparts[f"{cond}|{model}"][0], cpanels[(cond, kind)][2])
                   for cond in conds}
        # **全条件の交差**を取る。2条件のときは従来と同じ off ∩ on。
        keys = set.intersection(*[set(aligned[c]) for c in conds])
        # **R が全軸で取れる行だけへ揃えるのは、変換の前（＝この段）**。変換の後で落とすと
        # `r_macro` を持たない銘柄がその条件からだけ消え、母集団が条件間でずれる（ADR-0045）。
        if mode == "risk_axis":
            before = len(keys)
            keys = risk_common_keys(risk_maps, keys)
            risk_dropped[model] = before - len(keys)
            print(f"  [risk] R が全軸で揃わない行を除外: {before - len(keys)} "
                  f"（{before} -> {len(keys)}）", flush=True)
            if not keys:
                raise SystemExit(
                    "中止: R が全軸で揃う (ym,ec) が 0 件です。r_macro の producer が"
                    "評価パネルの銘柄を1社も覆っていない可能性があります")
        # 時価総額の無い行も同じく変換の前に、**両条件から同じ集合で**落とす（#970）。
        if mode == "size_neutral":
            before = len(keys)
            keys = size_common_keys(keys, logcap)
            size_dropped[model] = before - len(keys)
            print(f"  [size] 時価総額の無い行を両条件から除外: {before - len(keys)} "
                  f"（{before} -> {len(keys)}）", flush=True)
            if not keys:
                raise SystemExit("中止: 時価総額のある (ym,ec) が共通域に 0 件です")
        folds = {c: cruns[f"{c}|{model}"]["n_folds"] for c in conds}
        # 共通域へ揃えるために条件ごとに落とした行数（#809）。母集団が動かないとは構造から
        # 推論せず、ここで数えて出す（`use_macro` が strict でも1行も落とさなかった #604 の逆向き）。
        dropped = {c: len(aligned[c]) - len(keys) for c in conds}
        common_info[model] = {
            "n_common": len(keys),
            "n_by_cond": {c: len(aligned[c]) for c in conds},
            "dropped_by_cond": dropped,
            "n_folds": folds,
        }
        per_cond = " ".join(f"{c}={len(aligned[c])}" for c in conds)
        print(f"  {MODEL_LABELS[model]:<18} common={len(keys)} "
              f"({per_cond}) folds={folds}", flush=True)
        print("    dropped to reach the common domain: "
              + " ".join(f"{c}={n}" for c, n in dropped.items()), flush=True)
        if len(set(folds.values())) > 1:
            print("    [warn] fold 数が一致していません（位相が揃っていない可能性）", flush=True)
        # 規模の十分位は共通域で1回だけ作り、両条件に同じラベルを当てる（#970）
        size_labels = size_decile_labels(logcap, keys) if mode == "size_neutral" else {}
        for cond in conds:
            resid, meta = cparts[f"{cond}|{model}"]
            r2, m2 = _restrict(resid, meta, cpanels[(cond, kind)][2], keys)
            if mode == "risk_axis":
                r2, m2, _d = apply_risk_axis(r2, m2, risk_maps[cond], specs[cond][1],
                                             standardize=(risk_scale == "z"))
                risk_profiles[f"{cond}|{model}"] = quantile_risk_profile(r2)
            if mode == "size_neutral":
                if cond != base:
                    r2, m2, _d = size_neutralize(r2, m2, logcap)
                aligned_sn = aligned_from(r2, m2)
                size_deciles.setdefault(model, {})[cond] = blank_group_breakdown(aligned_sn, size_labels)
                size_oof[f"{cond}|{model}"] = size_oof_rows(aligned_sn, size_labels, logcap)
            bt = oof_backtest(r2, n_quantiles=5, meta_by_ym=m2, rebalance_per_year=4)
            common_results[f"{cond}|{model}"] = bt
            print(f"    [{cond}] rank-IC={_num(bt['rank_ic']['mean'])} "
                  f"(std={_num(bt['rank_ic'].get('std'))}) "
                  f"short_side={_num(bt.get('short_side_spread'))} "
                  f"periods={bt.get('n_periods')}", flush=True)
        if mode == "size_neutral":
            # 規模の十分位ごとに、断面全体での予測の順位百分位 − 実現の順位百分位（#947 と同じ定義）。
            # 正なら実際より上（買い側）に置いている。検定はしない（並べて読む・#957）。
            print(f"    size decile placement bias (d0 = smallest; {' / '.join(conds)}):",
                  flush=True)
            for g in sorted(size_deciles[model][base]):
                cells = " ".join(
                    f"{c}={_num((size_deciles[model][c].get(g) or {}).get('placement_bias'))}"
                    for c in conds)
                print(f"      {g:<8} {cells}", flush=True)

    # 規模の中立化モードの行ごとの OOF（#1009）。JSON の隣に置く（`--json` で出力先を変えても対になる）。
    size_oof_path: Path | None = None
    size_oof_n = 0
    if mode == "size_neutral":
        size_oof_path = out_path.with_name(out_path.stem + "_oof.csv")
        size_oof_n = write_oof_csv(size_oof_path, size_oof, columns=SIZE_OOF_CSV_COLUMNS)
        print(f"wrote {size_oof_path} ({size_oof_n} rows)", flush=True)

    # ── 4. 昇格ゲート判定 ──────────────────────────────────────────────────
    # 検定は common スコープだけで行う。**raw では差を検定できない**——条件ごとに
    # パネルの開始月が違うと `walk_forward_cv_monthly` の test 月が3ヶ月周期の別位相になり、
    # `paired_ic_significance` がペアリングできる共通 test 期が 0 になる（実測で 4検定すべて
    # "common test periods < 2"）。raw は各条件の**水準**としてだけ意味を持つので併記する。
    sigs: dict[str, dict] = {}
    passed: list[str] = []
    regressed: list[str] = []
    test_conds = [c for c in conds if c != base]
    cw = max(6, *(len(c) for c in conds))    # 条件名の列幅（`r_macro@0.3` は6字に収まらない）
    print(f"\n=== cond - {base} / common [PRIMARY] "
          f"(Bonferroni alpha={alpha:.5f}, {n_tests} tests) ===", flush=True)
    for model in models:
        b = common_results[f"{base}|{model}"]
        for cond in test_conds:
            a = common_results[f"{cond}|{model}"]
            for metric, key in METRICS:
                sig = paired_ic_significance(a.get(key) or {}, b.get(key) or {})
                sigs[f"common|{cond}|{model}|{metric}"] = sig
                p = sig.get("p_value") if sig else None
                hit = bool(sig and p is not None and p < alpha)
                label = f"{MODEL_LABELS[model]}/{cond}/{metric}"
                if hit and sig["mean"] > 0:
                    passed.append(label)
                elif hit:
                    regressed.append(label)
                print(f"  {MODEL_LABELS[model]:<18} {cond:<{cw}} {metric:<18} "
                      f"{_fmt_sig(sig, alpha)}", flush=True)

    # 選ぶ基準のモード（#1116）: 事前登録の判定と、参考の上位10社超過（検定しない・ADR-0069）。
    prereg_decision: dict | None = None
    top_k_reference: dict | None = None
    if mode == "value_asof":
        # 事前登録の判定（EWC・上の表とは検定が違う）と、参考の上位10社超過（検定しない・ADR-0069）。
        prereg_decision = value_asof_decision(common_results, models)
        print_prereg_tests(VALUE_ASOF_PREREG, VALUE_ASOF_ALPHA, prereg_decision["tests"])
        top_k_reference = {m: top_k_paired_reference(common_results[f"asof|{m}"], common_results[f"{base}|{m}"],
                                                     OPERATIONAL_TOP_K) for m in models}
        print(f"=== reference (not tested): top-{OPERATIONAL_TOP_K} excess return asof - {base} "
              + " ".join(f"{m}={_num(r['mean_diff'])}(n={r['n_common']})" for m, r in top_k_reference.items())
              + " ===", flush=True)
        print(f"=== preregistered decision ({VALUE_ASOF_PREREG}) === {prereg_decision['decision']} "
              f"(worse: {', '.join(prereg_decision['worse']) or '-'} / "
              f"cannot judge: {', '.join(prereg_decision['undecidable_tests']) or '-'})", flush=True)
    if mode == "fin_rows_fallback":
        # 事前登録の判定（EWC・上の表とは検定が違う）と、参考の上位10社超過（検定しない・ADR-0069・#1530）。
        prereg_decision = ttm_fallback_decision(common_results, flat_periods, models)
        print("\n=== periods where every company gets the same prediction (counted as 0 below) === "
              + " ".join(f"{name}={len(yms)}" for name, yms in prereg_decision["flat_periods"].items()), flush=True)
        print_prereg_tests(TTM_FALLBACK_PREREG, TTM_FALLBACK_ALPHA, prereg_decision["tests"])
        top_k_reference = {m: top_k_paired_reference(common_results[f"{TTM_FALLBACK_COND}|{m}"],
                                                     common_results[f"{base}|{m}"], OPERATIONAL_TOP_K) for m in models}
        print(f"=== reference (not tested): top-{OPERATIONAL_TOP_K} excess return {TTM_FALLBACK_COND} - {base} "
              + " ".join(f"{m}={_num(r['mean_diff'])}(n={r['n_common']})" for m, r in top_k_reference.items())
              + " ===", flush=True)
        print(f"=== preregistered decision ({TTM_FALLBACK_PREREG}) === {prereg_decision['decision']} "
              f"(better: {', '.join(prereg_decision['better']) or '-'} / "
              f"worse: {', '.join(prereg_decision['worse']) or '-'} / "
              f"cannot judge: {', '.join(prereg_decision['undecidable_tests']) or '-'})", flush=True)
    if mode == "macro_demean":
        # 事前登録の判定（EWC）と、参考（判定に使わない）の「月平均を引いて取り戻した分」と上位10社超過（#1421）。
        prereg_decision = macro_demean_decision(common_results, flat_periods)
        print("\n=== periods where every company gets the same prediction (counted as 0 below) ===", flush=True)
        for cond, yms in prereg_decision["flat_periods"].items():
            print(f"  {cond:<{cw}} {len(yms)}/{common_results[f'{cond}|elasticnet']['n_periods']} "
                  f"{' '.join(yms) or '-'}", flush=True)
        print_prereg_tests(MACRO_DEMEAN_PREREG, MACRO_DEMEAN_ALPHA, prereg_decision["tests"])
        print(f"=== reference (not used for the decision): {MACRO_DEMEAN_CANDIDATE_COND} - {MACRO_DEMEAN_CONTROL_COND} "
              + " ".join(f"{k}={'-' if s is None else _num(s['mean'])}" for k, s in prereg_decision["recovery"].items())
              + " ===", flush=True)
        top_k_reference = {c: top_k_paired_reference(common_results[f"{c}|elasticnet"],
                                                     common_results[f"{base}|elasticnet"], OPERATIONAL_TOP_K)
                           for c in test_conds}
        print(f"=== reference (not tested): top-{OPERATIONAL_TOP_K} excess return minus {base} "
              + " ".join(f"{c}={_num(r['mean_diff'])}(n={r['n_common']})" for c, r in top_k_reference.items())
              + " ===", flush=True)
        print(f"=== preregistered decision ({MACRO_DEMEAN_PREREG}) === {prereg_decision['decision']} "
              f"(control dropped: {prereg_decision['control_dropped']} / "
              f"worse: {', '.join(prereg_decision['worse']) or '-'} / "
              f"cannot judge: {', '.join(prereg_decision['undecidable_tests']) or '-'})", flush=True)
    if mode == "macro_drop":
        # 事前登録の判定（EWC・比べる元は `drop_iip`）と、参考（判定に使わない）の `macro_all` との差・上位10社超過（#1573）。
        prereg_decision = macro_drop_decision(common_results, flat_periods, models)
        print("\n=== periods where every company gets the same prediction (counted as 0 below) === "
              + " ".join(f"{name}={len(yms)}" for name, yms in prereg_decision["flat_periods"].items()), flush=True)
        print_prereg_tests(f"{MACRO_DROP_PREREG}; {MACRO_DROP_CANDIDATE_COND} - {MACRO_DROP_REFERENCE_COND}",
                           MACRO_DROP_ALPHA, prereg_decision["tests"])
        print_prereg_tests(f"REFERENCE ONLY, not used for the decision; minus {base}",
                           MACRO_DROP_ALPHA, prereg_decision["reference"])
        pairs = [(MACRO_DROP_CANDIDATE_COND, MACRO_DROP_REFERENCE_COND), *((c, base) for c in test_conds)]
        top_k_reference = {f"{a}-{b}|{m}": top_k_paired_reference(common_results[f"{a}|{m}"], common_results[f"{b}|{m}"],
                                                                  OPERATIONAL_TOP_K)
                           for a, b in pairs for m in models}
        print(f"=== reference (not tested): top-{OPERATIONAL_TOP_K} excess return "
              + " ".join(f"{k}={_num(r['mean_diff'])}(n={r['n_common']})" for k, r in top_k_reference.items())
              + " ===", flush=True)
        print(f"=== preregistered decision ({MACRO_DROP_PREREG}) === {prereg_decision['decision']} "
              f"(worse: {', '.join(prereg_decision['worse']) or '-'} / "
              f"cannot judge: {', '.join(prereg_decision['undecidable_tests']) or '-'})", flush=True)
    if mode == "inner_cv_score":
        prereg_decision = inner_cv_score_decision(sigs, alpha)
        top_k_reference = top_k_paired_reference(common_results["rank_ic|elasticnet"],
                                                 common_results[f"{base}|elasticnet"], OPERATIONAL_TOP_K)
        print(f"\n=== reference (not tested): top-{OPERATIONAL_TOP_K} excess return rank_ic - {base} "
              f"= {_num(top_k_reference['mean_diff'])} (n={top_k_reference['n_common']}) ===", flush=True)
        print(f"=== preregistered decision ({INNER_CV_SCORE_PREREG}) === {prereg_decision['decision']} "
              f"(rank-IC better: {prereg_decision['rank_ic_better']} / "
              f"short-side spread worse: {prereg_decision['short_side_spread_worse']})", flush=True)

    print("\n=== raw levels (each condition's own population; NOT testable across "
          "conditions: fold phases differ) ===", flush=True)
    print(f"  {'cond':<{cw}} {'model':<18} {'rank-IC':>9} {'IC std':>9} {'short':>9} "
          f"{'LS spread':>10} {'folds':>6} {'samples':>9}", flush=True)
    for cond in conds:
        for model in models:
            r = results[f"{cond}|{model}"]
            o = r["oof"]
            st = stats[f"{cond}|{MODEL_SPECS[model][2]}"]
            print(f"  {cond:<{cw}} {MODEL_LABELS[model]:<18} {_num(o['rank_ic']['mean']):>9} "
                  f"{_num(o['rank_ic'].get('std')):>9} "
                  f"{_num(o.get('short_side_spread')):>9} "
                  f"{_num(o.get('long_short_spread')):>10} {r['n_folds']:>6} "
                  f"{st['samples']:>9}", flush=True)

    # 財務の空欄の内訳（#916）。共通域の外＝空欄の社の予測の質は、各条件の OOF を群に分けて読む。
    fin_blank_breakdown: dict[str, dict] = {}
    # 行ごとの OOF（#951）。内訳と同じ `aligned` と `labels` から作り、JSON の隣の CSV へ残す。
    fin_oof: dict[str, list[tuple]] = {}
    fin_oof_path: Path | None = None
    fin_oof_rows = 0
    if mode == "fin_nan":
        fin_names = [o["value"] for o in FIN_BASE_OPTIONS]
        print("\n=== blank-financials breakdown (each condition's own OOF; groups are NOT "
              "tested) ===", flush=True)
        print("[note] rank-IC is within the group. bias = mean(pred rank pct - realized rank pct) "
              "of the group in the whole cross-section (+ = placed higher than realized).",
              flush=True)
        # 会計基準の群の bias は規模の交絡だった（#951・ADR-0050 の 2026-10-16 追記）。同じ数字が毎回出るので隣に書く。
        print("[note] group bias is NOT adjusted for size or sector. On the drop side the std:IFRS "
              "bias vanished within market-cap deciles: IFRS firms cluster in the largest decile, "
              "which the models under-rank (#951, #957).", flush=True)
        group_labels: dict[tuple, dict] = {}
        for cond in conds:
            for model in models:
                kind = MODEL_SPECS[model][2]
                s, _m, ids, feats = panels[(cond, kind)]
                if (cond, kind) not in group_labels:
                    labels = fin_blank_labels(s, ids, feats, fin_names)
                    for key, std in standard_labels(ids, fins[conds[cond].fin_rows],
                                                    std_by_pe).items():
                        labels.setdefault(key, []).append(std)
                    group_labels[(cond, kind)] = labels
                part = full_parts[f"{cond}|{model}"]
                aligned_run = _align(part[0], ids)
                bd = blank_group_breakdown(aligned_run, group_labels[(cond, kind)])
                fin_blank_breakdown[f"{cond}|{model}"] = bd
                fin_oof[f"{cond}|{model}"] = oof_rows(aligned_run, group_labels[(cond, kind)])
                print(f"  [{cond}] {MODEL_LABELS[model]}", flush=True)
                print(f"    {'group':<20} {'samples':>8} {'rank-IC':>9} {'IC std':>9} "
                      f"{'periods':>8} {'bias':>9} {'bias t':>8}", flush=True)
                for g, row in bd.items():
                    print(f"    {g:<20} {row['samples']:>8} {_num(row['rank_ic']):>9} "
                          f"{_num(row['rank_ic_std']):>9} {row['ic_periods']:>8} "
                          f"{_num(row['placement_bias']):>9} "
                          f"{_num(row['placement_bias_t'], 2):>8}", flush=True)
        # JSON の隣に置く（`--json` で出力先を変えても対になる）。
        fin_oof_path = out_path.with_name(out_path.stem + "_oof.csv")
        fin_oof_rows = write_oof_csv(fin_oof_path, fin_oof)
        print(f"wrote {fin_oof_path} ({fin_oof_rows} rows)", flush=True)
    if mode == "fin_structural":
        # 埋めた社の予測の質は共通域の外にあるので、各条件の OOF（自分の母集団）を群に分けて読む（#1466・検定しない）。
        print("\n=== structural-blank breakdown (each condition's own OOF; groups are NOT tested) ===", flush=True)
        print("[note] rank-IC is within the group. bias = mean(pred rank pct - realized rank pct) "
              "of the group in the whole cross-section (+ = placed higher than realized).", flush=True)
        groups = structural_groups(fins[next(iter(conds.values())).fin_rows])
        for cond in conds:
            for model in models:
                kind = MODEL_SPECS[model][2]
                _s, _m, ids, _feats = panels[(cond, kind)]
                part = full_parts[f"{cond}|{model}"]
                bd = blank_group_breakdown(_align(part[0], ids), structural_group_labels(ids, groups))
                fin_blank_breakdown[f"{cond}|{model}"] = bd
                print(f"  [{cond}] {MODEL_LABELS[model]}", flush=True)
                print(f"    {'group':<30} {'samples':>8} {'rank-IC':>9} {'periods':>8} {'bias':>9} {'bias t':>8}",
                      flush=True)
                for g, row in bd.items():
                    print(f"    {g:<30} {row['samples']:>8} {_num(row['rank_ic']):>9} {row['ic_periods']:>8} "
                          f"{_num(row['placement_bias']):>9} {_num(row['placement_bias_t'], 2):>8}", flush=True)

    if mode == "fin_period":
        # 12 か月でない決算を持つ社の予測の質は共通域の外にあるので、各条件の OOF を群に分けて読む（#1478・検定しない）。
        print("\n=== non-12-month period breakdown (each condition's own OOF; groups are NOT tested) ===", flush=True)
        groups = period_groups(period_sources)
        for cond in conds:
            for model in models:
                kind = MODEL_SPECS[model][2]
                _s, _m, ids, _feats = panels[(cond, kind)]
                part = full_parts[f"{cond}|{model}"]
                bd = blank_group_breakdown(_align(part[0], ids), period_group_labels(ids, groups))
                fin_blank_breakdown[f"{cond}|{model}"] = bd
                print(f"  [{cond}] {MODEL_LABELS[model]}", flush=True)
                for g, row in bd.items():
                    print(f"    {g:<30} {row['samples']:>8} {_num(row['rank_ic']):>9} {row['ic_periods']:>8} "
                          f"{_num(row['placement_bias']):>9} {_num(row['placement_bias_t'], 2):>8}", flush=True)

    if mode == "risk_axis":
        # **素のリターンだけでは、リスクを下げた効果が罰として出る**（#709）。判定の主指標は
        # 上の rank_ic のままで、ここは読み手が符号を解釈するための参考値。
        print("\n=== risk-adjusted profile of the U ordering "
              "(quantile 0 = lowest U, monthly series) ===", flush=True)
        print(f"  {'cond':<{max(cw, 8)}} {'q':<3} {'mean ret':>10} {'vol':>10} {'sharpe':>10} "
              f"{'periods':>8}", flush=True)
        for cond in conds:
            for model in models:
                for row in risk_profiles.get(f"{cond}|{model}", []):
                    print(f"  {cond:<{max(cw, 8)}} {row['quantile']:<3} "
                          f"{_num(row['mean_return']):>10} {_num(row['vol']):>10} "
                          f"{_num(row['sharpe']):>10} {row['n_periods']:>8}", flush=True)
        print("[note] r_macro is TIME-INVARIANT per company (beta and Sigma_macro come from a "
              "single 2026 snapshot), so this axis moves 'macro vs realized vol' and "
              "'static vs dynamic' at the same time. A win here is an UPPER BOUND that "
              "includes look-ahead and is NOT grounds for changing the default (#709).",
              flush=True)

    verdict = verdict_text(mode, len(conds), passed, regressed, base=base,
                           production=production_base, overridden=args.risk_base is not None)
    print(f"\n=== verdict === {verdict}", flush=True)
    print("判定は common スコープで読む（同一 fold・同一 (ym,ec) 域）。raw は水準のみ。",
          flush=True)

    payload = {
        "momentum_window": MOM_WINDOW,
        # 全軸を出す。#615 の2軸が無いと、列数モードの5条件が同じ中身に見える。
        "conditions": {name: {"use_momentum": c.use_momentum,
                              "window": c.momentum_window,
                              "use_macro": c.use_macro,
                              "build_interactions": c.build_interactions,
                              "max_features": c.max_features,
                              "fin_rows": c.fin_rows,
                              "demean_target": c.demean_target,
                              "fin_nan_ok": c.fin_nan_ok,
                              "de_null_industries": list(c.de_null_industries),
                              "fin_fill": c.fin_fill,
                              "inner_cv": c.inner_cv,
                              "inner_score": c.inner_score,
                              "valid_split": c.valid_split,
                              "subsample": c.subsample,
                              "train_exclude_index": c.train_exclude_index,
                              "earnings_yield": c.earnings_yield,
                              "fin_drop": list(c.fin_drop),
                              "macro_drop": list(c.macro_drop),
                              "value_asof": c.value_asof,
                              "fin_succession": c.fin_succession,
                              "fin_structural": c.fin_structural,
                              "fin_period": c.fin_period,
                              "ttm_fallback": c.ttm_fallback}
                       for name, c in conds.items()},
        "mode": mode,
        "base_cond": base,
        # 分母を `--risk-base` で上書きしたか（#816）と、そのときの画面の既定の並び（条件に無ければ None）。
        "risk_base_override": args.risk_base is not None,
        "production_base": production_base,
        "windows": windows,
        "max_features": max_features,
        # 行の基準モードの健全性（#424 子3）。他モードでは None / 空。
        "ttm_rows": ttm_rows,
        "changed_rows": changed_rows,
        # 空欄のある TTM 行を通期へ戻すモード（#1530）。{種別: {dropped_rows, kept_rows, samples, lost_base_rows}}。他モードでは空。
        "ttm_fallback": ttm_fallback_info,
        "fin_nan_samples": fin_nan_samples,
        # 財務の空欄の内訳（#916）。{"条件|モデル": {群: 指標}}。他モードでは空。
        "fin_blank_groups": FIN_BLANK_GROUPS if mode == "fin_nan" else {},
        "fin_blank_breakdown": fin_blank_breakdown,
        # 行ごとの OOF の CSV（#951・列は `OOF_CSV_COLUMNS`）。他モードでは None / 0。
        "fin_oof_path": str(fin_oof_path) if fin_oof_path else None,
        "fin_oof_rows": fin_oof_rows,
        "de_exclude": {"nulled_rows": de_nulled_rows, "samples": de_exclude_samples},
        # 学習 fold の除外のモード（#1068）。群・群の社数・パネルの中の除外行数（種別ごと）・共通月の run の
        # fold ごとの除外行数。他モードでは空 / 0。
        "train_exclude_index": {"group": list(TRAIN_EXCLUDE_INDEX_GROUP) if mode == "train_exclude_index" else None,
                                "members": len(index_members),
                                "panel_rows": train_exclude_rows,
                                "by_run": {k: v.get("train_excluded") for k, v in cruns.items()
                                           if v.get("train_excluded") is not None}},
        # 規模の中立化モード（#970）。時価総額の取れたパネルの行数・共通域で両条件から落とした行数・
        # 規模の十分位ごとの {モデル: {条件: {size_d<k>: 指標}}}。他モードでは 0 / 空。
        # 行ごとの OOF の CSV（#1009・列は `SIZE_OOF_CSV_COLUMNS`）。他モードでは None / 0。
        "size_neutral": {"panel_rows_with_cap": len(logcap), "dropped_rows": size_dropped,
                         "deciles": size_deciles,
                         "oof_path": str(size_oof_path) if size_oof_path else None,
                         "oof_rows": size_oof_n},
        # M-6 を本番の後処理（規模の中立化・#995）で測ったか、と条件ごとの時価総額の取れたパネルの行数。
        # `--size-neutral` 軸と M-6 を測らない軸では false / 空。
        "m6_production_size_neutral": {"applied": m6_post,
                                       "panel_rows_with_cap": {c: len(v) for c, v in prod_logcap.items()}},
        # 0 で埋めた財務の行数は {行の基準: {列: 行数}}（#983 で本番になり、ほぼ全モードで埋める）。
        "fin_fill": {"filled_rows": fin_filled_by_rows, "samples": fin_fill_samples},
        # 目的変数モード（#615）とマクロ列の置き換えのモード（#1421）の健全性。{"条件|種別": 月平均の絶対値の最大}。
        "target_month_mean": target_month_mean,
        # マクロ列の置き換えのモード（#1421）の条件ごとの列数と、財務の列の分散のうち月平均の動きが占める割合。他モードでは空。
        "macro_demean": macro_demean_info,
        # 棄却したマクロ列を外すモード（#1573）の条件ごとの列数と外した列。他モードでは空。
        "macro_drop": macro_drop_info,
        # リスク軸モード（#709）。他モードでは None / 空。
        "risk_axes": {name: specs[name][0] for name in conds} if mode == "risk_axis" else {},
        # `--lambdas` 無しのときの共通 λ（画面プラグインの既定）。明示したときは None で、
        # 条件ごとの λ は `risk_specs` が持つ（#808）。
        "lambda_risk": default_lam,
        "risk_specs": ({name: {"axis": a, "lambda": lam} for name, (a, lam) in specs.items()}
                       if mode == "risk_axis" else {}),
        "risk_scale": risk_scale if mode == "risk_axis" else None,
        "risk_dropped_rows": risk_dropped,
        "risk_profiles": risk_profiles,
        # **勝っても既定を変える根拠にならない**ことを JSON 側にも残す（標準出力は流れる）。
        "risk_axis_caveat": (
            "r_macro is time-invariant per company (beta and Sigma_macro come from a single "
            "2026 snapshot; macro_beta_loadings has no as-of column). Every evaluated month "
            "uses beta estimated from later data, so this is an upper bound that includes "
            "look-ahead, and the axis moves 'macro vs realized vol' and 'static vs dynamic' "
            "together." if mode == "risk_axis" else None),
        "alpha": alpha,
        "n_tests": n_tests,
        "models": models,
        "stride": args.stride,
        "seeds": args.seeds,
        "seeds_by_run": {k: v["seeds"] for k, v in results.items() if v.get("seeds")},
        "panel": stats,
        "common_months": {kind: {"n": len(ys),
                                 "first": min(ys, default=None),
                                 "last": max(ys, default=None)}
                          for kind, ys in common_yms.items()},
        "common_info": common_info,
        "raw": {k: _row(v["oof"]) for k, v in results.items()},
        "common": {k: _row(v) for k, v in common_results.items()},
        "n_folds": {k: v["n_folds"] for k, v in results.items()},
        "n_folds_common_months": {k: v["n_folds"] for k, v in cruns.items()},
        "significance": sigs,
        "passed": passed,
        "regressed": regressed,
        "verdict": verdict,
    }
    if prereg_stamp is not None:
        # 凍結値と判定（#1116・#1420）。読む人が「どの規則で測った結果か」を中身だけで確かめられるようにする。
        payload.update(prereg_stamp or {})
        payload["prereg_decision"] = prereg_decision
        payload["top_k_reference"] = top_k_reference
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"wrote {out_path}", flush=True)


if __name__ == "__main__":
    main()
