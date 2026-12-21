"""M-1 の入力 `macro_beta_loadings` を専用タスクで作る（Issue #579・親 #532 / #504）。

## なぜ月次本体から切り出すか

`macro_beta`（PyMC/NUTS 階層マクロ・ベータ）の本番規模の実測は **360分**（2026-09-05・
3,837銘柄・n_obs 95,010・draws=800・`.logs/bench_600_argmin.jsonl`）。月次本体の
`BUDGET_MIN["macro_beta"]` は 180分で、**予算を増やそうにも本体の窓（960分）に空きが無い**
（Σ863 + マージン30）。#584 が M-1 探索を切り出したのと同じ形で、ここへ出す。

**所要が縮む見込みは無い**ことは #600 で確定した:

- `target_accept` を下げる案は実測で棄却（飽和は解けるが `ess_bulk_min` 155.2 → 73.59）
- `max_tree_depth` を上げる案も実測で棄却。そもそも **「`steps/draw` が 1023 に張り付いて
  いる」という前提自体が誤り**で、上限を倍にしても歩数も ESS もビット単位で同一だった
  （深さ10の自然な U ターン）＝**軌道長のレバーは最初から存在しなかった**

## 起動日と依存順

| タスク | 日 | 中身 |
|---|---|---|
| `financial_app-monthly` | 1日 | 収集・vacuum・factor_premia・M-2/M-3 探索 |
| **`financial_app-monthly-beta`（これ）** | **2日** | `macro_beta` |
| `financial_app-monthly-m1` | **3日** | M-1 探索（`tune:macro_risk_return`） |

**M-1 探索より前でなければならない**——`macro_beta_loadings` は `tune:macro_risk_return` の
入力なので、後ろに置くと探索は常に1か月前の loadings を見ることになる（#584 が2日に置いた
M-1 探索を3日へずらしたのはこのため）。

## 落ちても結果を捨てない（#609）

収束ゲート（**変数ごとの `r_hat` の p99 <= 1.05**・#609）に落ちた run は
**`status=quarantined` で persist** され、
producer からは見えないまま保全される。2026-09-03 は 6時間かけて完走した run が reject で
丸ごと消え、測り直しになった。ただし **exit は非0のまま**にしてある——隔離は「M-1 が
更新されていない」という運用上の失敗であり、静かに固着させない（それが #579 の元の症状）。

`--force` を付けると収束ゲートを無視して `live` として書く。**タスク登録側では渡さない**
（毎月の自動実行は通常判定）。人手で結果を精査したときの1回きりの経路で、初回の足跡入れも
これで兼ねる。

## 試し実行（`--trial`・#1355 / #1501）

本番の全銘柄で、モデルの案を 1 回試すための経路。#1355 で抽出 1,600 回を試して不合格（ADR-0002 決定 8）、
#1501 で「業種の層を centered にする」案を試して合格し、本番へ入れた（同 決定 14〜17）。**予測の表へ何も
書かず、足跡も残さず、起票もしない**——足跡を残すと「今月の `macro_beta` は済んだ」に化け、月次が走らなくても
watchdog が気づけない。計算は `scripts.bench_macro_beta --mode real`（本番と同じパネル・同じ因子の選び方・同じ
モデル・同じ合否の関数）で、引数は本番のステップから組み立てる＝違うのは `TRIAL_FLAGS` だけ。**今は試す案が無く空**なので、
本番と同じ設定を予測の表へ書かずに回す。結果は `TRIAL_OUT` の 1 行と、このバッチのログに残る。**起動は利用者が行い、終わるまで PC を触らない。**

## 走らなかったことの検知

月次本体と同じく `app_settings` へ足跡を残し、`batch_freshness.WATCHED` が読む。
**監視表への追加を忘れると「走らなかったのに誰も気づかない」形でしか現れない**ので、
`tests/test_check_batch_freshness.py::TestEveryLocalBatchIsWatched` が `scripts/run_*.py` の
集合と監視表を CI で照合する。

実行:
    python -m scripts.run_monthly_beta                # 通常（ゲート判定あり）
    python -m scripts.run_monthly_beta --dry-run      # 実行計画だけ出す
    python -m scripts.run_monthly_beta --force        # ゲートを無視して live で persist
    python -m scripts.run_monthly_beta --trial        # 本番の全銘柄で試す（予測の表へ書かない・#1355）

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

KEY_LAST_RUN = "monthly_beta_last_run"
KEY_LAST_SUCCESS = "monthly_beta_last_success"

ISSUE_LABELS = bc.ISSUE_LABELS

# タスクスケジューラの窓（`install_monthly_beta_task.ps1` の既定 `-Hours 16`）。月次本体と
# 同じ幅で起動日だけずらす。**この値と下の予算はセットでしか意味を持たない**ので
# `tests/test_run_monthly_beta.py` が ps1 側の既定と突き合わせる。
WINDOW_MIN = 16 * 60

# 門の前で待ってよい長さ（分・ADR-0090）。月次バッチと同じ（`run_monthly.WAIT_MAX_MIN` の理由を参照）。
# タスクスケジューラの上限（`install_*_task.ps1` の `-Hours`）は **窓＋待ち** で、
# `tests/test_run_monthly_beta.py` が照合する。
WAIT_MAX_MIN = 24 * 60

# 起動日時（`install_monthly_beta_task.ps1` の既定 `-Day 2` / `-Time 01:00`）。日中枠が
# 「月次と時間が重なる日」を導くのに使う（#681）。`tests/test_run_daytime.py` が ps1 と照合する。
TRIGGER_DAY = 2
TRIGGER_TIME = "01:00"

# ステップごとの時間予算（分・#530・ADR-0040）。**Σ + マージン ≤ WINDOW_MIN**。
#
# 900分は窓から導出した値（960 − マージン30 − deps_smoke 5 ＝ 925 が上限）であって、
# 実測 360分から逆算したものではない（ADR-0040）。パネルは毎晩伸びるので所要は据え置かず
# 伸びる——**実測へ寄せると、伸びた月に予算切れで全損になる**（探索と違い macro_beta は
# 打ち切られると persist に到達しない）。
BUDGET_MIN: dict[str, float] = {
    "deps_smoke": 5,
    "macro_beta": 900,
}

SPEC = bc.BatchSpec(
    name="月次バッチ（macro_beta）",
    log_prefix="monthly_beta",
    key_run=KEY_LAST_RUN,
    key_success=KEY_LAST_SUCCESS,
    job_label="monthly-beta-local",
    issue_title="[ops] ローカル月次バッチ（macro_beta）失敗: {failed}",
    headline="ローカル月次バッチ（`scripts/run_monthly_beta.py`）でステップが失敗した。",
    window_min=WINDOW_MIN,
    wait_max_min=WAIT_MAX_MIN,
)


# 試し実行（`--trial`・#1355 / #1501）。実行中マーカーとログは本番と同じ `log_prefix` を使う＝画面の「バッチ実行中」の
# 判定（`batch_freshness.WATCHED`）がそのまま効く。足跡と起票は `main` がフックごと外す。
TRIAL_SPEC = replace(SPEC, name="試し実行（macro_beta・予測の表へ書かない）")
TRIAL_STEP = "macro_beta_trial"
# 本番の引数へ足す旗。**1 回に 1 案だけ**入れ、本番へ採ったら空へ戻す（ADR-0002 決定10・決定17）。案を入れるときは
# `TRIAL_LABEL` と `TRIAL_OUT` も案の名前にする（前の案の結果のファイルへ混ぜない）。
TRIAL_FLAGS: tuple[str, ...] = ()
TRIAL_LABEL = "trial-production"
TRIAL_OUT = ".logs/bench_macro_beta_trial.jsonl"


def steps_for(python: str, force: bool = False) -> tuple[Step, ...]:
    """実行するステップ列。

    `deps_smoke` を先に置くのは月次本体と同じ理由——重い依存を import できないなら以降は
    全部同じ理由で落ちるので、900分の予算を待たずに失敗として現れる方がよい。2026-09-01 は
    Smart App Control が未評価の jaxlib DLL を弾いて `macro_beta` が 1.4分で落ちた。

    **2026-12 から両ステップとも WSL2 の venv で回す**（ユーザー判断 2026-11-30・#1323・ADR-0080）。
    Windows では jaxlib が SAC に止められ続け（2026-11-23〜）、このままだと 12/2 は `deps_smoke` で落ちて
    `macro_beta_loadings` が 1 か月固着する。Windows と Linux では MCMC の数値（発散の数・r_hat・事後平均）が
    わずかに変わりうるが、その差は **未測定のまま移した**。後から合成パネルの `bench:wsl-parity`（日中枠）を Windows の
    同じ条件の記録と比べ、6 セル中 1 セルがゲートを越えたが、WSL2 を続けて 12 月を新しい基準にすると決めた
    （ユーザー判断 2026-12-08・#1323・ADR-0080 の 2026-12-08 の追記）。`python`（Windows 側の実行ファイル）はこのバッチでは使わない（呼び口の形は
    月次本体・M-1 と揃えておく）。依存の確認は日中枠の WSL の仕事と同じ中身（版の照合 `--pins` 付き）。
    """
    beta_args = [
        "macro_beta_inference.py",
        "--draws", "800", "--tune", "800", "--target-accept", "0.95",
        "--chains", "2", "--r-hat-threshold", "1.05",
        "--nuts-sampler", "numpyro", "--init", "adapt_diag",
        # warmup だけ軌道長を 2**8-1 歩へ切る（#540・ADR-0002）。**draws 側は既定 10 のまま**。
        # 一律キャップ（`--max-tree-depth 8` 等）は ESS/歩 では最良に見えるのに
        # ess_bulk_min が 3.55 まで落ち r_hat が 1.63 になる＝**採ってはいけない**。
        "--max-tree-depth", "8,10",
        # 業種の層を centered で置く（#1501・ADR-0002 決定14）。本番規模の試し実行（2026-12-22）で `mu_universe` の
        # r_hat の p99 が 1.0459 → 1.0135 になった。**戻すときはここと `run_daytime.JOBS["beta"]` の両方から外す**。
        "--sector-centered",
    ]
    if force:
        beta_args.append("--force")

    steps: list[Step] = [
        Step("deps_smoke",
             bc.wsl_argv(("-m", "scripts.check_heavy_imports", "--pins", bc.WSL_PINS)),
             why="WSL2 の venv で重い依存（pymc / jax / numpyro 等）が import できるか（PyTensor は compile まで・"
                 "#1352）と、版が固定値どおりかを確かめる（#1316・#1324）。WSL・Ubuntu・venv のどれかが無い、"
                 "版がずれている・壊れていれば、"
                 "900分の予算を待たずにここで落ちる。2026-09-01 の月次は Windows で SAC が未評価の jaxlib DLL を"
                 "弾いて `macro_beta` が exit=1 で落ち、1か月ぶんの `macro_beta_loadings` が固着した",
             runner=bc.RUNNER_WSL),
        Step("macro_beta", bc.wsl_argv(tuple(beta_args)),
             why="M-1 の入力 macro_beta_loadings（PyMC/NUTS 階層マクロ・ベータ）。"
                 "本番規模の実測 360分で月次本体の窓に入らないためここへ切り出した（#579）。"
                 "収束ゲートに落ちた run は status=quarantined で保全され、"
                 "exit は非0になる（#609）。2026-12 から WSL2 で回す（#1323・ADR-0080）",
             runner=bc.RUNNER_WSL),
    ]
    # 予算は**名前で引く**（Step へ直書きしない）。付け忘れを `window_problem` が CI で落とす。
    return tuple(replace(s, budget_min=BUDGET_MIN.get(s.name)) for s in steps)


def trial_steps(python: str) -> tuple[Step, ...]:
    """試し実行のステップ列（#1355 / #1501）。依存の確認は本番と同じもの、計算は `bench_macro_beta --mode real`。

    **引数は本番のステップから組み立てる**（書き写さない）。足すのは `TRIAL_FLAGS` だけ。写しにすると本番の引数を
    動かしたときに「本番で試した」が嘘になる。`--r-hat-threshold` は外す——計測の道具は同じ値を
    `macro_beta_inference.MONTHLY_RHAT_THRESHOLD` から読む。`--n-stock 0` は間引かない（全銘柄）。
    """
    smoke, beta = steps_for(python)
    _, *args = bc.python_args(beta)
    at = args.index("--r-hat-threshold")
    del args[at:at + 2]
    trial = replace(
        beta, name=TRIAL_STEP,
        argv=bc.wsl_argv(("-m", "scripts.bench_macro_beta", "--mode", "real", "--n-stock", "0", *args,
                          *TRIAL_FLAGS, "--probe-draws", "0", "--label", TRIAL_LABEL, "--out", TRIAL_OUT)),
        why=f"本番の引数（足した旗: {' '.join(TRIAL_FLAGS) or 'なし'}）で、全銘柄を 1 回試す（ADR-0002 の #1355 節）。"
            f"予測の表へは書かない。結果は {TRIAL_OUT}。表は `python -m scripts.bench_macro_beta_report "
            f"--view scale --inputs {TRIAL_OUT}`")
    return smoke, trial


def heavy_models() -> tuple[str, ...]:
    """このバッチが回す heavy プラグイン名（`HEAVY_AUTOMATION` の照合先）。

    `macro_beta` は分析プラグインではなく推論バッチなので `--model` を持たず、ここは空になる。
    ステップの argv から抜き出す形は月次本体・M-1 探索と揃える（列挙を二重に持たない）。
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
    # `--force` は共通パーサ（`batch_common.build_parser`）が知らないので、ここで先に外す。
    # 共通側へ足さないのは、**force を持ってよいバッチはここだけ**だから（収集や探索に
    # 「ゲートを無視する」概念は無く、増やすと意味が曖昧になる）。
    args = list(sys.argv[1:] if argv is None else argv)
    force, trial = "--force" in args, "--trial" in args
    args = [a for a in args if a not in ("--force", "--trial")]
    if trial:
        if force:
            raise SystemExit("--trial と --force は同時に使えない（試し実行は何も保存しない）")
        return run_trial(args)

    # フックは**ここでモジュール属性として解決する**——テストが差し替えたときに効くように。
    hooks = bc.Hooks(log_path=log_path, record_footprint=record_footprint, notify=notify)
    return bc.run_batch(SPEC, steps_for(sys.executable, force=force), hooks, args)


def run_trial(args: Sequence[str]) -> int:
    """試し実行（#1355 / #1501）。**足跡も起票も残さない**（理由は冒頭の「試し実行」）。

    ほかのローカルバッチと並走させない（所要を延ばし、予算（900分）に収まるかという判定を汚す）。
    以前はここで「動いていたら中止」していたが、今は `run_batch` の門（ADR-0090）が終わるまで待つ。
    待ちきれずに見送っても、フックが空なので足跡も起票も残らない（ログに「見送り」の行が残る）。
    """
    hooks = bc.Hooks(log_path=log_path, record_footprint=lambda results: None,
                     notify=lambda results, log: None)
    return bc.run_batch(TRIAL_SPEC, trial_steps(sys.executable), hooks, args)


if __name__ == "__main__":
    raise SystemExit(main())
