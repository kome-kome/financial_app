"""月次バッチのローカル駆動（Issue #504・親 #503・ADR-0038）。

## なぜ必要か

#503 で正本がローカル PostgreSQL へ移り、GHA の cron を全て止めた。日次
（`run_nightly.py`）はローカルへ移したが、**月次3本は止まったままだった**:

| 止まっていたもの | 影響 |
|---|---|
| `tune-hyperparameters.yml` | M-1 / M-2 / M-3 の唯一の自動更新経路。μ̂ の鮮度が止まる |
| `macro-beta-inference.yml` | `macro_beta_loadings`（M-1 の入力）が固着する |
| `recommend-factor-premia.yml` | #423 子5 で「実行履歴ゼロのまま37期の重みで固着」を直した cron |

いずれも**止めても failure は出ない**（無実行は成功でも失敗でもない）ので、
notify-failure でも macro-health でも拾えない。ADR-0031 が防ごうとした穴と同型で、
今回は自分たちの都合で開けた穴である。ここがそれを塞ぐ。

## ステップの並び

    vacuum → deps_smoke → deps_smoke_wsl → price_suffix → factor_premia
      → model_macro_transformer（M-7・WSL2）→ tune:macro_risk_return（M-1）→ tune:macro_dlm（M-3）

**M-2（macro_gbdt）の探索はここに無い**（#1118・ADR-0070 決定 5）。日中枠の残りで固定の候補集合を
回し切る「探索の周回」（`scripts/run_daytime.py` の `tune_cycle:macro_gbdt`・#1114）が唯一の更新経路。
月次は締切で 150 件中 73 件ほどしか測れずに本番の設定を書いていた。

**M-1（macro_risk_return）の探索は #1514 でここへ戻した**。288 候補・約752分だった頃は窓に入らず専用タスクへ
出していたが（#584）、効かない軸を外して候補が 1 つになり、実測は 1.1分（2026-12-03）。軸を足して候補が
増えたら、この前提（`tests/test_run_monthly.py` が縛る）から見直す（ADR-0046 の追記）。

`deps_smoke` は**重い依存を import できるかだけを確かめる軽いステップ**。2026-09-01 の初実走で
Smart App Control が未評価の jaxlib DLL を初回ロードで弾き、`macro_beta` が exit=1 で落ちた
（`scripts/check_heavy_imports.py`）。ここで消化すれば本番ステップは通り、消化できなければ
180分の予算を待たずに失敗として現れる。**tune 系より前**でありさえすれば役目は果たすので、
位置は下の「軽い順」に従う。`macro_beta` が #579 で出ていったあとは Windows 側に jax / numpyro / pymc を
使うステップが無いので、確かめるのは基盤だけ（`--profile base`・#789）。

**M-7（macro_transformer・比較用）は WSL2 の中で回す**（#1342・ADR-0079・ADR-0080）。Windows では Smart App
Control が jaxlib の部品を止め続けたため。WSL の venv で jax が読めるか・版が固定値どおりかは `deps_smoke_wsl`
（`run_monthly_beta.py`・日中枠の `deps_smoke_wsl` と同じ中身）が先に確かめる。暦（`run_daytime.SCHEDULE`）に
置かないのは、暦が仕事をキューの先頭へ割り込ませるもので「並走に敏感でない収集」に限る決まりだから
（ADR-0056）。M-7 の学習は並走で保存する順位が変わりうる。月次は人のいない夜中に1本ずつ回る。

残りは**軽い順**: 途中で打ち切られても先に終わったものは当月分が揃う（`nightly_scores.py`
の `NIGHTLY_MODELS` と同じ思想）。実測 factor_premia は約2分、M-1 の探索は約1分、M-3 の探索は300分台。
探索（`TUNE_MATRIX`）は軽い M-1 も含めて M-7 の後ろにまとめて置く。
`macro_beta` の推論（毎月2日）との前後は問わない——M-1 の探索は `macro_beta_loadings` を読まない
（読んでいたのは `--persist-scores` の最終 execute だけで、#1179 で渡すのをやめた）。

`vacuum` を先頭に置くのは、**ACCESS EXCLUSIVE ロックを取るから**である。後ろに置くと
tune が長引いたぶんだけ実行機会が減り、上限（既定16時間）で打ち切られると一度も走らない。
先頭なら必ず走り、他ステップとロックを奪い合うこともない。

週次ではなく月次で足りると判断した理由: `_pipeline_vacuum.py` が前段で per-table の
`autovacuum_vacuum_scale_factor` を 0.02 へ較正するので、dead tuple は 2% 溜まった時点で
通常 VACUUM が回収し続ける（テーブル内再利用）。月次で要るのは**物理サイズの頭打ち**だけで、
ローカルには Supabase の 500MB 枠のような崖が無い。Supabase 時代に週次だったのは、
枠を超えた瞬間に read-only になる崖があったから。

## GHA と同じ引数を使う

探索空間・`--n-iter`・`--r-hat-threshold` は **GHA の yml に書いてあった値をそのまま**
持ってくる。ローカルには6時間のジョブ上限が無いので `--n-iter` を増やす余地はあるが、
増やすと `plugin_tuned_params` の `objective_value` 比較（#291 の品質ゲート）が
別条件の値と比較されることになる。**探索規模を動かすのは、動かした影響を測る回**で
やるべきで、移設のついでにやらない。`--chains 2` と `--r-hat-threshold 1.05` も同じ理由で
据え置く（chains を増やすと r_hat の水準が変わり、閾値の意味も変わる。生値での再実測に
基づいて判断する宿題が #356 にある）。

## 「走らなかった」ことを検知できるようにする

日次と同じく `app_settings` へ足跡を残す。月次は**1か月に1度しか走らない**ぶん、
気づかず止まっているとその期間がまるごと固着する:

- `monthly_last_run`      … 最後に走った時刻（成否によらず）
- `monthly_last_success`  … 最後に全ステップ成功した時刻

実行:
    python -m scripts.run_monthly                        # 全ステップ
    python -m scripts.run_monthly --dry-run              # 実行計画だけ出す
    python -m scripts.run_monthly --steps factor_premia  # 一部だけ
    python -m scripts.run_monthly --no-issue             # 失敗しても Issue を起票しない

出力は ASCII 記号のみ（Windows cp932 リダイレクト対策）。
"""
from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Optional, Sequence

from scripts import batch_common as bc
from scripts.batch_common import LOG_DIR, ROOT, Runner, Step  # noqa: F401 （既存 import 互換）

KEY_LAST_RUN = "monthly_last_run"
KEY_LAST_SUCCESS = "monthly_last_success"

ISSUE_LABELS = bc.ISSUE_LABELS

# tune の matrix（GHA の tune-hyperparameters.yml から移設）。
# (モデル名, 探索戦略, 何を保存するか) — 並びがそのまま実行順になる。
TUNE_MATRIX: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    # M-1 は軸なし・1 候補（#1514 で専用タスクから戻した）。**`--persist-scores` は渡さない**——M-1 の execute は
    # 何も保存せず（`writes = ()`）、μ̂ と as-of は macro_beta 推論バッチ（run_monthly_beta.py）が作る（#1179）。
    ("macro_risk_return", "grid", ("--persist",)),
    ("macro_dlm", "grid", ("--persist", "--persist-scores")),
    # **M-2（macro_gbdt）は #1118 で外した**。日中枠の探索の周回（`run_daytime.CYCLE_ARGV`）が唯一の更新経路で、
    # 固定の候補集合（random・150 件・確かめ直す段）の唯一の源は `run_daytime.JOBS["tune:macro_gbdt"]`。
    # ここへ戻すと、締切で途中まで測った結果と周回の結果が同じ `plugin_tuned_params` を書き合う。
)

# M-7（比較用・#1342）を WSL2 で作り直すステップ。名前は日中枠と同じにする＝ログの
# `END   model_macro_transformer: exit=0 (N.N分)` をどちらのバッチでも同じ形で引ける。
# `run_daytime` はこのモジュールを import するので逆向きに import できない＝名前と引数を写し、
# `tests/test_run_daytime.py` が日中枠の `JOBS["model:macro_transformer"]` と照合する。
M7_MODEL = "macro_transformer"
M7_STEP = "model_macro_transformer"
M7_ARGS: tuple[str, ...] = ("-m", "scripts.refresh_producer", "--model", M7_MODEL)
DEPS_SMOKE_WSL = "deps_smoke_wsl"

# タスクスケジューラの窓（`install_monthly_task.ps1` の既定 `-Hours 16`）。**この値と
# 下の予算はセットでしか意味を持たない**ので、`tests/test_run_monthly.py` が ps1 側の
# 既定と突き合わせる（#530）。窓を動かすときは予算も動かすこと。
WINDOW_MIN = 16 * 60

# 門の前で待ってよい長さ（分・ADR-0090）。01:20 を過ぎると窓が 17:20 までに収まらず、夜間バッチの後まで待つ。夜間の窓（6 時間）が
# いっぱいまで延びた日も待ちきれる長さ。
# タスクスケジューラの上限（`install_*_task.ps1` の `-Hours`）は **窓＋待ち** で、
# `tests/test_run_monthly.py` が照合する。
WAIT_MAX_MIN = 24 * 60

# 起動日時（`install_monthly_task.ps1` の既定 `-Day 1` / `-Time 01:00`）。日中枠が
# 「月次と時間が重なる日」を導くのに使う（#681）。`tests/test_run_daytime.py` が ps1 と照合する。
TRIGGER_DAY = 1
TRIGGER_TIME = "01:00"

# ステップごとの時間予算（分・#530）。**Σ + マージン ≤ WINDOW_MIN**。
#
# なぜ要るか: 予算が無いと1ステップが窓を食い尽くし、後続は起動すらしない。しかも窓の
# 終わりの打ち切りは failure として現れない（タスクスケジューラがプロセスを止めるだけで
# 足跡も起票も走らない）＝**tune×3 が静かに餓死する**。2026-09-01 にそうなる直前だった。
#
# 値は GHA 時代の実績から取った（推定ではなく実測）。GHA は実質2コアなので、ローカルが
# これを超えるならローカル固有の問題を疑う根拠になる:
#   macro_beta 116分（run 30698937879）/ tune は run 29118260702 のジョブ別で
#   macro_risk_return 178分・macro_dlm 175分・macro_gbdt 82分 / factor_premia はローカル実測 1.3〜2.6分
#
# macro_beta の 180分は「GHA 実績 116分 ＋ 余裕」であって、ローカルの実測ではない
# （ローカルは741.5分でも未完走・#512）。**#512 が解けるまで毎月ここで落ちる**のは想定内で、
# 静かに tune が餓死するより起票される失敗の方が良い、という判断（#530）。
#
# **`macro_beta` は 2026-09-06 にここから出た**（#579）。本番規模の実測 360分に対し本体の
# 予算は 180分で、増やす空きも窓に無かった（Σ863 + マージン30）。所要が縮む見込みが無いことは
# #600 で確定している（`target_accept` を下げる案も `max_tree_depth` を上げる案も実測で棄却・
# そもそも「1023 への張り付き」は上限ではなく深さ10の U ターンだった）。
# 実体は `scripts/run_monthly_beta.py`（毎月2日 01:00）。
BUDGET_MIN: dict[str, float] = {
    # 実測 0.3分（2026-09-01 の初実走・DB 839→831MB）／0.25分（2026-08-25 の手動 1回目）。
    # ADR-0040 は「予算値は実測が出たら見直す。特に vacuum はローカルでの実測を持っていない」
    # と留保していた枠で、その実測が出たので 45 → 15 へ引く。**実測へ寄せるのではなく桁の
    # 余裕を残す**（50倍）——VACUUM FULL はテーブルサイズに比例し、週次株価は増え続ける。
    # ここで空けた30分が deps_smoke の枠と窓の余裕になる。
    "vacuum": 15,
    # 重い依存を import するだけ（実測 20秒級）。**本番ステップの手前で未評価 DLL の初回
    # ロードを消化するのが役目**なので、ここが遅いこと自体は起きない。5分は起動と
    # jax.devices() の初期化を含めた余裕。
    "deps_smoke": 5,
    # WSL2 の venv の import 確認（月次 beta の 2026-12-02 の実走 0.3分・日中枠の check:wsl 0.6分）。
    # 5分は WSL の VM の起動を含めた余裕（`run_monthly_beta.BUDGET_MIN["deps_smoke"]` と同じ考え）。
    DEPS_SMOKE_WSL: 5,
    # 株価ゼロ・未解決の全社（2026-10-08 実測 419社）を `.S`/`.F` で測る。#560 当時の全数 454社が
    # 約8分（≒1.06秒/社）だったので約7.4分、HTTP の待ちを重く見ても約10.5分。20分はその約2倍の
    # **見積り**（実走ログ `END price_suffix: exit=0 (N.N分)` で実測へ差し替える）。
    # #560 で `--bucket empty`（数社・約5秒）へ絞ったのは、当時 Σ925 + マージン30 = 955 に対し
    # 窓 960 で余裕5分しか無かったため。macro_beta（#579）と M-1（#584）が出ていって Σ が下がり、
    # 全数でも窓に収まるので戻した（#841）。夜間の7日に1回の再取得は `.T` しか叩かないので、
    # Yahoo が後から札証/福証で載せ始めた社を拾えるのはこのステップだけ。
    "price_suffix": 20,
    "factor_premia": 20,
    # M-7 の作り直し（#1342）。実測 18.3分（2026-12-04・日中枠の外から `-Now -Force`・WSL2・並走なし）。
    # 60分は約 3.3 倍——月初の夜は週次株価のキャッシュの差分が 1 か月ぶん溜まっていて、初回の実走より
    # 読み込みが重くなりうる。実測の唯一の源は `run_daytime.JOBS["model:macro_transformer"].measured_min`
    # （書き写さない）で、`tests/test_run_monthly.py` がこの予算との余裕を照合する。
    M7_STEP: 60,
    # 実測 1.1分（2026-12-03・候補 1 つ）、候補が 6 つだった 2026-10-03 でも 5.0分。探索は締切の 15分前
    # （`hyperparameter_search.FINAL_RESERVE_MIN`）に畳むので、30分のうち探索が使えるのは 15分。
    "tune:macro_risk_return": 30,
    # 実測 1.04分/件（クリーンな状態・12候補）〜1.26分/件（9/1 実走・M-1 と同居でメモリ枯渇下）。
    # 294件で 306〜369分。**9/1 の打ち切り（exit=124・199/294 まで）は当時の予算 250分での
    # 話**で、400分での結果ではない——その後 #584 で M-1 が出ていったぶんを 400 へ振ってある。
    # それでも 369分に対する余裕は 8.4% しかなく、当時の macro_gbdt に「余裕2%では次回落ちる」
    # として約34%を積んだ基準を、**こちらにだけ適用していなかった**（#633）。同じ基準で
    # 500分＝約36%の余裕。パネルは毎晩伸びるので所要は据え置かず伸びる。
    # 当時は完走してからしか永続化せず、薄い予算は「遅れる」ではなく**その月ぶんが丸ごと
    # 消える**を意味した（7/10 の μ̂ が 59.5日 固着した実体がこれ）。#638・ADR-0054 で
    # 畳んで残すようにしたが、**予算を薄くしてよい理由にはならない**——畳んだ回は探索空間の
    # 一部しか見ていない。
    # マージンは `tests/test_run_monthly.py` が `run_daytime.JOBS[...].measured_min` と照合する。
    "tune:macro_dlm": 500,
    # **`tune:macro_gbdt`（340分）は #1118 で外した**（M-2 は日中枠の探索の周回へ・ADR-0070 決定 5）。返った 340分は
    # どのステップにも回さず窓の余白に残す（M-3 の 500分は実測に約 36% の余裕があり、増やす根拠の実測が無い）。
    # M-7 と WSL の import 確認（#1342）で 65分、M-1 の探索（#1514）で 30分足した。Σ 655 ＋ マージン 30 ＝ 685 ≤ 窓 960。
}

SPEC = bc.BatchSpec(
    name="月次バッチ",
    log_prefix="monthly",
    key_run=KEY_LAST_RUN,
    key_success=KEY_LAST_SUCCESS,
    job_label="monthly-local",
    issue_title="[ops] ローカル月次バッチ失敗: {failed}",
    headline="ローカル月次バッチ（`scripts/run_monthly.py`）でステップが失敗した。",
    window_min=WINDOW_MIN,
    wait_max_min=WAIT_MAX_MIN,
)


def steps_for(python: str) -> tuple[Step, ...]:
    """実行するステップ列。**順序に意味がある**（軽い順・モジュール docstring 参照）。"""
    steps: list[Step] = [
        Step("vacuum", (python, "_pipeline_vacuum.py"),
             why="stock_price_daily / stock_price_weekly の index bloat 回収と "
                 "per-table autovacuum の較正（#290）。正本がローカルへ移ってから"
                 "メンテ経路が無かった"),
        Step("deps_smoke", (python, "-m", "scripts.check_heavy_imports", "--profile", "base"),
             why="重い依存（numpy / scipy / sklearn / statsmodels 等）が実際に import できるかを確かめる。"
                 "2026-09-01 の初実走では Smart App Control が 8/21 の jaxlib 更新で入った"
                 "未評価の `_ifrt_proxy.pyd` を**初回ロードでブロック**し、`macro_beta` が "
                 "exit=1 で落ちて 1か月ぶんの `macro_beta_loadings` が固着した"
                 "（CodeIntegrity 3118/3077/3033・以後は同じ DLL が通る一過性の挙動）。"
                 "**未評価 DLL の初回ロードをここが引き受ける**ので本番ステップの手前で消化でき、"
                 "それでも落ちるなら数百分の予算を待たず起票される。"
                 "位置は「軽い順」の原則に従う（vacuum を除く先頭は最軽量のこのステップ。"
                 "#841 で price_suffix の予算を広げてからこの並び）——"
                 "重い依存を実際に使う最初のステップより前でありさえすれば役目は果たす。"
                 "**`macro_beta` は #579 で `run_monthly_beta.py` へ出た**ので、Windows 側で jax / numpyro / "
                 "pymc を使うステップはもう無い（factor_premia・tune 系は基盤だけ。M-7 は WSL2）。"
                 "基盤（`--profile base`）だけを確かめる——使わない jaxlib の部品の遮断で "
                 "失敗扱いにしない（#789）"),
        Step(DEPS_SMOKE_WSL,
             bc.wsl_argv(("-m", "scripts.check_heavy_imports", "--pins", bc.WSL_PINS)),
             why="WSL2 の venv で重い依存（jax / numpyro 等）が import できるか（PyTensor は compile まで・#1352）と、"
                 "版が固定値どおりか（#1324）を確かめる。M-7 を WSL で回すため（#1342）。WSL・Ubuntu・venv のどれかが"
                 "無い、版がずれている・壊れていれば、M-7 の予算を待たずにここで落ちる"
                 "（月次 beta・日中枠の deps_smoke_wsl と同じ中身）",
             runner=bc.RUNNER_WSL),
        Step("price_suffix",
             (python, "-m", "scripts.resolve_price_suffix", "--apply", "--backfill-weekly"),
             why="株価ゼロ・未解決の社を、札証/福証（`.S`/`.F`）で再プローブする（#560・#841）。"
                 "夜間の7日に1回の再取得は `.T` しか叩かないので、Yahoo が後から地方取引所で"
                 "載せ始めた社を拾えるのはここだけ。#560 では `--bucket empty`（数社・約5秒）へ"
                 "絞っていたが、窓に余裕ができたので全バケット（2026-10-08 時点 419社・見積り"
                 "約7〜11分）へ戻した。`--reprobe`（解決済みも測り直して棄却なら外す）は使わない——"
                 "夜間の警告を見た人が手で回す手順（#769）。"
                 "**`--backfill-weekly` は採用できた社にだけ走る**——解決しただけでは "
                 "daily 保持窓183日＝約26週しか付かず z_momentum の52週に届かない（#555）。"
                 "週次株価を足すので factor_premia より前に置く"),
        Step("factor_premia",
             (python, "recommend_factor_premia.py",
              "--min-companies-per-period", "30", "--maxlags", "11", "--persist"),
             why="recommend「統計的最適化」プリセットの Fama-MacBeth 重み"
                 "（止めると #423 子5 で直した 37期固着へ戻る）"),
        Step(M7_STEP, bc.wsl_argv(M7_ARGS),
             why="M-7（時系列 Transformer・比較用）を既定の設定で回し、分析画面の保存済み μ̂"
                 "（macro_transformer_scores）を作り直す（#1342・ADR-0079）。朝の推奨・売り判定には使わない。"
                 "保存は nightly_scores.VERIFIERS で確かめる。Windows では Smart App Control が jaxlib を"
                 "止め続けたので WSL2 で回す（ADR-0080）。M-3 の探索（数百分）より軽いので前に置く",
             runner=bc.RUNNER_WSL),
    ]
    for model, strategy, persist in TUNE_MATRIX:
        steps.append(Step(
            f"tune:{model}",
            (python, "hyperparameter_search.py", "--model", model,
             "--strategy", strategy,
             "--objective", "rank_ic", *persist, "--seed", "0"),
            why=(f"{model} の best params 探索（--persist）と mu-hat の永続化（--persist-scores）"
                 if "--persist-scores" in persist else
                 f"{model} の base params と rank-IC を plugin_tuned_params へ書く（--persist）。"
                 "watchdog の足跡と分析画面の初期値になる")))
    # 予算は**名前で引く**（Step の定義に直書きしない）。ステップを足して `BUDGET_MIN` へ
    # 入れ忘れると `budget_min=None` のまま残り、`window_problem` が CI で落とす（#530）。
    # 直書きだと「予算を付け忘れた」ことを機械的に検出できない。
    # 部品を止められて落ちた段は WSL2 で1回回し直す（#1602・ADR-0080）。
    return tuple(replace(s, budget_min=BUDGET_MIN.get(s.name),
                         wsl_fallback=s.runner == bc.RUNNER_NATIVE) for s in steps)


def heavy_models() -> tuple[str, ...]:
    """このバッチが実際に回す heavy プラグイン名（`HEAVY_AUTOMATION` の照合先）。

    ステップの argv から `--model` を抜き出す＝**列挙を二重に持たない**。
    `TUNE_MATRIX` を書き換えれば自動的にここへ反映される。
    """
    return bc.models_from_steps(steps_for(sys.executable))


def log_path(now=None) -> Path:
    return bc.log_path(SPEC.log_prefix, now)


def record_footprint(results: dict[str, int]) -> Optional[str]:
    return bc.record_footprint(results, SPEC.key_run, SPEC.key_success)


def issue_body(results: dict[str, int], log: Path) -> str:
    return bc.issue_body(results, log, SPEC.headline)


def notify(results: dict[str, int], log: Path, run=subprocess.run) -> Optional[str]:
    return bc.notify(results, log, SPEC.issue_title, issue_body(results, log), run=run)


def main(argv: Optional[Sequence[str]] = None) -> int:
    # フックは**ここでモジュール属性として解決する**——テストが差し替えたときに効くように。
    hooks = bc.Hooks(log_path=log_path, record_footprint=record_footprint, notify=notify)
    return bc.run_batch(SPEC, steps_for(sys.executable), hooks, argv)


if __name__ == "__main__":
    raise SystemExit(main())
