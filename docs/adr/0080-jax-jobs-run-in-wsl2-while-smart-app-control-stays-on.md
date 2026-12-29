# jax を使う M-7 の仕事は WSL2 で回し、Smart App Control はオンのままにする

## Status

**accepted（2026-11-27）**。#1316（M-7 の計測と判定）。利用者の選択（2026-11-27・代案 1〜3 から 1）。

## Context

ローカルの Windows では Smart App Control（SAC：署名や評判の無いプログラム部品の読み込みを止める保護機能）が、
pip で入れた未署名の部品（jaxlib・lightgbm・psycopg2 の `.pyd`）をクラウドの評判で止めることがある。止まる部品は
毎回変わり、数時間で戻ることもある（9/1 から記録・詳細は [GOTCHAS.md「ローカルバッチの実行環境」](../GOTCHAS.md#ローカルバッチの実行環境windowsタスクスケジューラ)）。

2026-11-23 の午前から jaxlib が止まったまま戻らず、M-7（[ADR-0079](0079-transformer-sequence-model-joins-as-comparison.md)）の
事前登録の計測 `measure:m7-transformer` を積めない状態が 5 日続いた（11/27 07:44〜07:46 も `jaxlib\mlir\_mlir_libs\_sdyMpmd.pyd`）。

- SAC には個別の例外（特定のファイルだけ許可）が無い。Microsoft の FAQ にも「個別アプリのバイパス手段は無い」とある
- 2026-11-22 に「SAC をオフ／WSL2／App Control for Business を自前で組む／現状維持」を比べ、現状維持を選んでいた
- 新しい Windows（Insider 26220.7070 以降）では SAC をクリーンインストール無しでオンへ戻せると公表されたが、段階配信で確実ではない

## Considered Options

1. **jax を使う仕事だけ WSL2（Ubuntu 24.04）の venv で回す（採用）**: SAC は Windows の部品を見る仕組みで、Linux の中の
   部品は止めない（2026-11-27 に WSL では `check_heavy_imports` が exit 0）。DB は Windows 側のまま、mirrored の
   ネットワークで `127.0.0.1` から読む。SAC はオンのまま
2. 必要な期間だけ SAC をオフにする: 即日で済むが、その間は署名の無いプログラムも動く。オンへ戻せない版なら恒久的なオフになる
3. 期限を決めて待つ: 12/2 の月次 macro_beta（jax を使う）も落ちうる。12 月は日中枠が混む
4. M-7 を PyTorch 等で書き直す: PyTorch も pip の未署名部品で、同じ遮断を受けない保証が無い。事前登録の凍結し直しも要る
5. GitHub Actions で回す: 正本の DB はローカルにしか無く、計算のデータをリポジトリの外へ出すことになる
6. jax の版を変える: 評判はファイルごとに付くので、新しい版は評判ゼロから始まる

## Decision

- `run_daytime.Job` に `runner`（`native` 既定・`wsl`）を足し、`measure:m7-transformer` と `model:macro_transformer` を `wsl` にする
- WSL の仕事は `batch_common.wsl_argv` で `wsl.exe -d Ubuntu-24.04 --cd <リポジトリの /mnt/c パス> --exec sh -c 'exec "$HOME/finapp-venv/bin/python" "$@"'` として起動する。
  **コードは元のフォルダ（main）をそのまま読み**、venv だけ Linux のホーム（`~/finapp-venv`）に置く。ユーザー名はリポジトリへ書かない
- 依存の確認は Linux 側の `deps_smoke_wsl` で行う。Windows の仕事と並ぶ日は `DEPS_SMOKE_MIN` を 2 本で等分する（窓から引いた枠を増やさない）
- 日中枠はセッション0（S4U）で走るので、対話の画面で WSL が動いてもタスクから動くとは限らない。経路そのものを確かめる
  軽い仕事 `check:wsl` を置き、WSL・venv を作り直したら単独で積んで `-Now` で叩く
- 子へ `TZ=Asia/Tokyo` を足し、`FINAPP_*`・`PYTHONUNBUFFERED`・`PYTHONIOENCODING`・`TZ` を `WSLENV` で渡す（締切が届かないと子が自分で畳めない・ADR-0054）
- 予算超過の打ち切りでは `kill_tree` の後に `wsl --terminate Ubuntu-24.04` を呼ぶ（`wsl.exe` を落としても Linux 側の計算は残りうる）
- Python は render.yaml・CI と同じ 3.13.7 を python.org のソース（署名を照合）からビルドし、`requirements-inference.txt` の固定版を入れる

## Consequences

- 良くなること: SAC の評判の揺れに左右されずに M-7 を回せる。SAC はオンのまま
- 環境が 2 つになる。依存の版を上げたら WSL の venv も入れ直す必要がある（ずれを止める照合は別 Issue）
- Windows と Linux で数値の結果がわずかに変わりうる。M-7 は実データの結果がまだ無いので比べる相手が変わらないが、
  過去の結果と比べる macro_beta 等は**差を測ってから**移す（別 Issue）。それまで 12/2 の月次 macro_beta は Windows のまま
- `wsl --terminate` は Linux 側の全プロセスを止める＝打ち切りの日は人が開いた WSL の画面も閉じる
- heartbeat のメモリ表示は WSL の仕事では出さない（Windows 側のツリーには中継しか見えない）。Linux 側の上限は
  `%USERPROFILE%\.wslconfig` の `memory=5GB`（PC は 7.9GB）
- WSL・Ubuntu・venv のどれかが壊れると `deps_smoke_wsl` が先頭で落ち、日中枠の失敗の起票に乗る

## 追記（2026-11-30・#1323）: macro_beta も 2026-12 から WSL2 で回す（Windows との差は未測定）

上の Consequences は「macro_beta は差を測ってから移す。それまで 12/2 の月次は Windows のまま」としていた。
**ユーザー判断で、差を測らずに 12/2 の月次から移した。**

- 理由: 2026-11-29 夜の時点でも Windows の jax は SAC に止められていた（`check_heavy_imports` が jax を名指し）。
  比較の計測（同じ入力・同じ seed で Windows と WSL を 1 回ずつ）は 12/2 より前に回せない（11/30 の日中枠は M-7 の計測、
  12/1〜3 は月次系の起動日で並走に敏感な仕事を出さない）。Windows のままだと 12/2 は `deps_smoke` で落ち、
  `macro_beta_loadings` が 1 か月固着する
- 移した範囲: 月次 `run_monthly_beta.py` の `deps_smoke`・`macro_beta`、日中枠の `beta`・`bench:rhat-scale`
  （`runner=RUNNER_WSL`。確認は日中枠の WSL の仕事と同じ `check_heavy_imports --pins`。照合の固定値の唯一の源は
  `batch_common.WSL_PINS`）。jax を使う仕事は全部 WSL になった（`tests/test_run_daytime.py` が縛る）
- **月をまたぐ比較の土台が 12 月から変わる**: Windows と Linux では MCMC の数値（発散の数・r_hat・事後平均）が
  わずかに変わりうる。11 月以前（Windows）と 12 月以降（WSL）の `macro_beta_loadings` を比べるときはこの境目を考える。
  差は Windows で jax が読める日に測る（#1323 で続ける）
- メモリ: Windows でのピークは 570MB（2026-11-02 の月次・プロセスのツリー）で、WSL の上限 `memory=5GB` に収まる。
  WSL 側には g++ があるが、**pytensor の C コンパイルは使わない**（`batch_common.wsl_env` が `PYTENSOR_FLAGS=cxx=` を
  渡す＝Windows と同じ C 無しの条件）。11/30 の「pytensor は g++ を使う」は `pytensor.config.cxx` を見ただけで compile は
  通っておらず、12/2 の月次は C 拡張のリンクで落ちた（WSL の Python に共有の libpython が無い・#1352・
  GOTCHAS.md「ローカルバッチの実行環境」）
- 戻し方: `run_monthly_beta.steps_for` と `run_daytime.JOBS` の `runner` を `RUNNER_NATIVE` へ戻す（argv は `bc.python_args` が
  起動の仕方によらず同じ形で取り出せる）

## 追記（2026-12-02・#1323）: Windows との差は、合成パネルの記録と比べて測る（判定の条件を先に固定する）

**ユーザー判断で、上の追記の「差は Windows で jax が読める日に測る」をやめた。** その日が来る見込みが立たない
（12/2 19:14 も jaxlib の `_mlir` が SAC に止められている）うえ、実データで両方を回すと 1 回 6〜7 時間で、日中枠を
2 日使う。夜ごとに DB が動くので、2 日に分けると「同じ入力」にもならない。

代わりに、2026-09-21 に **Windows で**回した合成パネルの記録（`.logs/bench_664_scale.jsonl`・#664）を使う。Python・
jax・pymc・pytensor の版と「C コンパイル無し」の条件が record に残っていて、今の WSL2 と同じ。同じ設定・同じ seed の
6 セル（250・500 銘柄 × seed 0・1・2）を WSL2 で回す（日中枠 `bench:wsl-parity`・見積り 54分）。

**合格の条件（測る前に固定）**。値は変数別の `r_hat` の p99:

| # | 条件 | Windows の値 |
|---|---|---|
| 0 | 前提: Python・jax・pymc・pytensor の版、`pytensor_cxx` が空、`jax_enable_x64`、デバイス数 2、`n_obs` が Windows の record と全部同じ | — |
| 1 | 6 セルすべてで `n_divergences = 0` | 6/6 |
| 2 | 6 セルすべてで `gate_verdict` が PASS | 6/6 |
| 3 | 3 変数 × 2 規模の 6 組のうち、WSL2 の 3 seed が Windows の 3 seed より全部悪い（大きい）組が 1 組以下 | — |

- 条件 3: 差が無くても 1 組が偶然そうなる確率は 1/20（3 対 3 の並び）。6 組のうち 2 組以上は、独立とみて約 3%
- 0 が外れたら結果を読まず、原因を直して測り直す。0〜3 をすべて満たせば #1323 を閉じる。1〜3 のどれかが外れたら人が決める
- 1000・2000 銘柄は使わない（Windows でも不合格で、環境の差を読めない）。#664 の「この合成パネルは規模の話に答えられない」
  とは食い違わない——ここで見るのは規模ではなく環境の差で、Windows で合格した規模だけを使う
- **測れないこと**: 3,849 銘柄の実データでの差と、推定値そのものの差（9 月の record に推定値が無い）。分かるのは
  「WSL2 にすると計算が壊れる・悪くなる」という大きな差だけ

12/2 の月次は、1 回目が C 拡張のリンクで落ち（#1352）、回し直しが通った（400.9分・3,849 銘柄・発散 0・
`mb_20261202T053729Z` が `live`）。r_hat の p99 は `alpha` 1.0174・`beta` 1.0098 が 9 月からの健全な 5 回で最も良く、
`mu_universe` 1.0459 が最も悪い（余裕 0.0041）。月ごとに入力も選ばれる因子も変わるので、これだけでは環境の差と読めない。
月をまたいだ感応度の変化の表（参考）は #1323 の 2026-12-02 のコメントにある。

## 追記（2026-12-05・#1372）: M-2 の説明値は XGBoost 組み込みで出し、numba を本番の依存から外す

2026-12-05 07:44 に SAC が numba の `_dynfunc.cp313-win_amd64.pyd` を止め、M-2 の予測そのものが出せなくなった
（M-2 は説明値のために shap を読み、shap は numba を必須依存として読む・#1371）。M-2 の仕事は Windows で回すので、
WSL2 へ移す手（この ADR の決定）は当てはまらない。そこで**止められる部品への依存を減らす**:

- M-2 が shap で計算していたのは、背景データなしの `TreeExplainer`＝木の経路に沿った TreeSHAP だけで、XGBoost は同じ
  計算を組み込みで持つ（`Booster.predict(pred_contribs=True)` / `pred_interactions=True`）。2026-12-05 に WSL で
  `shap.TreeExplainer` と比べ、寄与・交互作用・グローバル重要度とも差は 0 だった（shap 0.52.0・xgboost 3.3.0・3,000 行・
  特徴量 20 個・単調性制約と欠損あり）。μ̂ は変わらない
- shap と slicer を `requirements.txt` から外し、numba・llvmlite・cloudpickle・tqdm は pymc / pytensor / numpyro の
  推移的依存として同じ版のまま `requirements-inference.txt` へ移した。Render のビルドからも numba・llvmlite が抜ける
- 照合は `tests/test_macro_gbdt.py::TestTreeShapNative`（shap を使わず、木の表から部分集合を総当たりして Shapley 値を
  出す独立した基準）と、shap が import できない状態で `execute` が完走することのテストが持つ

退けた案: SAC をオフにする（この ADR の決定どおり。2026-04 以降は戻せるが、オフの間は全部のソフトで評判の判定が外れる）／
M-2 も WSL2 で回す（日中枠の探索の周回・`tune:macro_gbdt`・M-2 / M-4 を使う計測を全部 WSL へ移す手間に対して、shap を
外せば足りる。夜間の `scores` は M-2 を回さない＝`nightly_scores.NIGHTLY_MODELS` は sector_ols と macro_enet だけ・
2026-12-09 に訂正・#1371）。

## 追記（2026-12-09・#1371）: 日中枠の Windows の仕事は xgboost まで確かめる

上の追記で M-2 が読む native 部品は xgboost（未署名の `xgboost.dll`）だけになったが、日中枠の Windows の仕事には依存の確認が
1 つも付いていなかった（`deps_smoke` を要る仕事は全部 WSL の jax の仕事だった）。そこで `check_heavy_imports` に
`--profile gbdt`（base ＋ xgboost ＋ M-2 / M-6 の候補が読む sklearn の子モジュール）を足し、日中枠の Windows の仕事の前に
置く。確認は既定で付き、外すのは `run_daytime.DEPS_SMOKE_EXEMPT` に理由を書いた仕事だけ。月次（M-1・月次本体）は M-2 を
回さないので base のまま（使わない部品の遮断で失敗扱いにしない・#789）。この ADR の決定（SAC はオンのまま）は変えない。

## 追記（2026-12-07・#1342）: 月次本体にも WSL のステップが入った

M-7 の保存済みの予測を毎月作り直すため（[ADR-0079](0079-transformer-sequence-model-joins-as-comparison.md) の追記）、
月次本体 `scripts/run_monthly.py` に `deps_smoke_wsl` と `model_macro_transformer` を `runner=RUNNER_WSL` で足した。
起動・確認の形は月次 beta・日中枠の WSL の仕事と同じ（`batch_common.wsl_argv`・`check_heavy_imports --pins`）。
月次本体の Windows 側の `deps_smoke` は基礎の部品だけを確かめる（Windows で jax を使うステップはもう無い）。

## 追記（2026-12-08・#1323）: 合成パネルの比較は条件 2 だけが外れ、WSL2 を続けて 12 月を新しい基準にした

2026-12-08 の日中枠で `bench:wsl-parity` を回した（71.8分・6 セル）。2026-12-02 の追記で固定した条件での判定:

| # | 条件 | 結果 |
|---|---|---|
| 0 | 前提が Windows の record と同じ | 満たす（版・`pytensor_cxx=''`・x64・デバイス 2・`n_obs`） |
| 1 | 6 セルすべてで発散 0 | 満たす（6/6） |
| 2 | 6 セルすべてでゲート PASS | **外れ（5/6）**: 250 銘柄・seed 1 の `mu_universe` が 1.0616 |
| 3 | WSL2 の 3 seed が Windows より全部悪い組が 1 組以下 | 満たす（0 組） |

`mu_universe` の p99（Windows → WSL2）は、250 銘柄が seed 0・1・2 で 1.0158→1.0143・1.0134→**1.0616**・1.0124→1.0100、
500 銘柄が 1.0294→1.0285・1.0432→1.0433・1.0204→1.0184。`alpha`・`beta` は全セルで 1.013 以下。

**ユーザー判断で、WSL2 を続け、2026-12 を新しい基準にする**（2026-12-02 の追記の「人が決める」の結論。代案 B
「Windows へ戻す」・C「抽出を増やす」は採らない）。11 月以前（Windows）と 12 月以降（WSL2）の `macro_beta_loadings` を
比べるときは、この境目を考える（2026-11-30 の追記のとおり）。

- 外れた 1 セルの読み: seed 1 は両方の OS で最も難しい（各規模で `ess_bulk_min` が最小。Windows の 500 銘柄も
  1.0432 で閾値に近い）。Windows と WSL2 は同じ seed でも浮動小数の細部が違って鎖の道筋が別物になるので、1 回ずつの
  比較で難しい seed の 1 セルが閾値を越えるのは、環境の差が無くても起こりうる。残りの 5 セルは Windows とほぼ同じ値
- B を採らない理由: SAC が jaxlib を止めている間は Windows で回せない（この ADR の Context）
- C を採らない理由: `mu_universe` の混ざりが悪いのは両方の OS に共通で、環境の差ではない。抽出の回数・ゲートの
  見方は #1355 で扱う
- 1 セル目（250 銘柄・seed 0）は利用者の PC の操作と重なった（同じ歩数で 606.9 秒・他の 250 銘柄 2 セルは
  391〜404 秒）が PASS で、外れた seed 1 は操作が終わった後に別プロセスで走った（391.4 秒・混み合った形跡なし）。
  seed 0 の値がどう動いても条件 2・3 の判定は変わらない。PC の操作が MCMC の結果そのものを変えるか（#618 の仮説）は、
  この判定とは別に確かめる。**追記（2026-12-11）**: #1388 で確かめた。静かな日中枠で seed 0 を回し直すと 389.1 秒で、
  所要とメモリ以外の値は 12/8 と完全に一致した＝PC の操作が変えたのは所要だけ

## 追記（2026-12-27）: `psycopg2` が止められた日は、GUI のサーバーも WSL2 で起動する

2026-12-27 01:10 から `psycopg2` 同梱の `libpq` が SAC に止められ、GUI（`launch.py`）のサーバーが起動直後に落ちて
画面が開かなくなった。ファイルは導入時のハッシュと全部一致していた（改変ではない）。

**ユーザー判断で、遮断されたときだけ WSL2 で起動し直す**。SAC をオンのままにする方針は変えない。

- 使うのは M-7 と同じ WSL2 の venv。`requirements.txt` の 37 個が同じ版で入っている
- **常に WSL2 で起動する案は採らない**: 起動が 9〜31 秒かかり、遮断の無い日まで遅くなる
- **別の接続部品（psycopg 3 ＋ EDB の署名済み libpq）へ移す案は、この判断には含めない**: バッチまで根本から直る見込みは
  あるが、DB を読み書きする全部のコードの確認と速度の実測が要る。バッチの扱いと合わせて別の Issue で決める
- 待受は WSL2 でも `127.0.0.1` だけ

## 追記（2026-12-27・#1602）: 部品を止められた日は、落ちた段だけを WSL2 で回し直す

GUI と同じ 12/27 の遮断で、`import database` が落ちる夜間・Render 用の写し・週次バックアップ・月次も止まる状態だった。
`statsmodels` の部品（`linbin`）も同時に止まっていた。

**ユーザー判断で、止められた日だけ WSL2 で回す**。親は Windows のまま、**落ちた段のログに遮断の文言があるときだけ**、
同じ引数を WSL2 で 1 回だけ回し直す（`Step.wsl_fallback`）。足跡も同じ条件で WSL2 から書く。

- **始める前の点検ではなく、落ちてから回し直す**: 止まる部品は日によって違い、点検の一覧に無い部品を見逃す
  （12/27 の時点で `check_heavy_imports` は `psycopg2` を見ていなかった）。対象の段は途中からやり直しても同じ結果になる
- **バッチ全体を WSL2 へ移さない**: 夜間・写し・バックアップ・月次の親が DB に触れるのは足跡と状態 md だけ。門のロック・
  実行中の目印・`gh` は Windows のまま使える
- **日中枠と watchdog は対象外**（#1605。扱いは 2026-12-29 の追記で決めた）: 親が DB を直接読む。日中枠には Windows で計測した値と比べる仕事もあり、
  黙って環境を替えられない
- **バックアップは Windows の `pg_dump.exe` を呼ぶ**: WSL2 に PostgreSQL 18 のクライアントを足すと、版を上げる場所が 2 つになる

**スコアが環境で変わらないことを、先に測った**（合格の線は測る前に固定）。12/26 の夜間に Windows で計算して保存した値と、
同じ DB から WSL2 で計算し直した値の比較:

| 対象 | 合格の線 | 結果 |
|---|---|---|
| `sector_ols` の割安度 | 差の最大が 0.01 ポイント以下 | 差 0（3,484 社） |
| M-6 の予測（`macro_enet_scores.mu`） | 上位 10 社の顔ぶれと順が同じ・差の最大が 0.001 以下 | 上位 10 社も 30 社も同じ・差 0（3,705 社） |

jax を使う MCMC と違い（2026-12-08 の追記）、この 2 つは乱数の鎖を持たない。学習の行数（215,384）も同じ。
売り時の分位（`sell_quantile_scores.q20`）も差 0（3,705 社）。どれも DB に保存した桁での比較

**退けた案: psycopg 3 ＋ EDB の署名済み libpq へ移す**。DB を読み書きする全部のコードの確認と速度の実測が要るうえ、
`statsmodels` のような別の部品が止まる日は直らない。**見直す条件**は、WSL2 での回し直しが続けて失敗するか、
遮断が月の半分を超えたとき（`.logs` を「WSL2 で回し直した」で数える）。

## 追記（2026-12-29・#1605）: watchdog は DB の読み書きだけを WSL2 に頼み、日中枠はその日を見送る

上の追記で対象外にした 2 つを決めた。それまでの記録では、watchdog は 125 晩のうち 2 晩（11/10・12/27）で遮断され、
日中枠は 11/2〜12/29 の平日 42 日で 0 日。12/27 の watchdog は「DB を読めない」としか言えず、足跡も書けなかったので、
翌晩に「watchdog 自身が走っていなかった」（#1617）と誤って起票した。

**ユーザー判断で、watchdog は「DB の読み書きだけ WSL2」、日中枠は「見送って理由を残す」にする**。

- **watchdog**: DB を開く所の失敗が遮断の文言に当たるときだけ、WSL2 で自分の `--read-db` を 1 回呼ぶ。受け取るのは
  生の値だけで、判定・起票・ログは Windows の側で普段どおり行う。遮断以外の失敗では WSL2 を起こさない
  （同じ DB を読むので結果は変わらず、起票が遅れるだけになる）
- **日中枠**: キューに触る前に確かめ、ログへ理由を 1 行残して exit 1。キュー・実行中の印・足跡は変えない。
  足跡を進めないので、見送りが続けば watchdog が起票する（最後の実行から 81 時間）

**退けた案**

- **watchdog をまるごと WSL2 で回す**: `gh` の認証と起票の経路まで Linux 側に持つことになり、版と認証を直す場所が 2 つになる
- **判定の結果を JSON で受け取る**: 判定の部品を変換して戻す処理が要り、2 つの環境で結論がずれる場所が増える
- **日中枠で WSL2 用の仕事だけを進める**: キューの読み書きまで WSL2 へ回す作りが要る。平日の遮断は 0 日で、見送っても
  仕事はキューに残る
- **日中枠の見送りでも足跡を進める**: 長く続く遮断を watchdog が見つけられなくなる
