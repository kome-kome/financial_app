"""平日日中の枠で、重い計算を**キューから窓に収まるだけ**進める（Issue #618・#707）。

## なぜ日中の枠が要るのか

2026-09-07 に `macro_beta` を手動で回したところ、発散が 0 → 344 回に増え、収束ゲートに
落ちて隔離された（`mb_20260907T015257Z`）。9/6 の run（n_divergences=0）との差として目に付いたのが
「その7時間の裏で重いテストを並走させたこと」で、当時は並走が答えを変えたと読んでこの枠を作った。

**今の経路では、その読みは再現しなかった（#1388・2026-12-11）。** 同じ合成パネル（250 銘柄）・同じ seed で
並走の有無だけを変えると、WSL の `macro_beta` は歩幅・発散の数・ESS・r_hat の要約まで完全に一致し、
違ったのは所要（1.56 倍）だけだった。9/7 は Windows・本番規模の 1 組だけの比較で、原因は確定していない。

それでも**「重い計算の裏で作業をしない」という条件は残す**。所要が延びれば窓と予算を外れ、所要で
採否を決める計測が汚れる。並走で答えが変わらないと測れたのは WSL・250 銘柄の `macro_beta` だけで、
本番規模や M-2・M-3 などは測っていない。画面から同じ正本 DB を書き換えれば、計算の入力そのものが変わる（docs/GOTCHAS.md の
#1388 の項）。人が会社に居て PC を触らない平日 8:00〜16:00 は、その条件が構造的に満たされる
唯一の時間帯で、そこを専用の枠にする。

## なぜキューにするのか

曜日固定の献立表にすると「今週はこれを先にやりたい」が効かない。都度手動で登録する形は
**積み忘れても何も起きず、忘れたことに気づけない**。キューなら順番をあとから積み直せて、
残数はログと watchdog のレポートに出る。

**失敗しても先頭は取り除く。** 残すと同じ計算を毎日繰り返して先へ進まなくなる（それが
このバッチを作る動機そのもの）。失敗は Issue で起票されるので、再試行したいときは積み直す。

ただし**結論を出して失敗した**のと**結論を出す前にプロセスごと消された**のは別物で、
後者は Issue にも足跡にも現れない（#639）。in-flight マーカーがこの2つを見分け、消された
仕事だけを**1回だけ**キュー先頭へ戻す。2回目は戻さず起票して捨てる。

## 平日以外に消化したいとき（`run_daytime.ps1 -Now`）

休暇などで平日昼に PC を触れる日は、枠を1回ぶん前倒しできると消化が進む。ただし
`run_daytime.ps1` を対話ターミナルで直に叩くと、プロセスが端末の子孫になって画面を
閉じた瞬間に死ぬ（#515 と同型）。`-Now` は**登録済みタスクを `Start-ScheduledTask` で
叩く**形にしてあり、セッション0・実行上限8時間・二重起動防止（`MultipleInstances
IgnoreNew`）がそのまま効く。

**`parallel_sensitive=True` の仕事は `-Force` 無しでは起動しない。** 手動キックは人が
PC を触っている時間帯に叩かれるのが前提で、それはこのバッチが避けるために作られた条件
そのものだから。収集系（`interim` / `disclosures`）は所要が延びるだけなので素通しする。

## 窓に入らない仕事は積ませない

窓は 8時間（480分・1日ぶんの予算 445分）。実測は macro_beta 380〜419分・M-3 探索
306〜369分・M-2 探索 176〜179分でいずれも収まる。`JOBS` に無い名前と、予算が窓を超える仕事は
`enqueue` の時点で弾く（M-1 探索は約1分で月次本体が回すので、`JOBS` に置いていない・#1514）。

## 1回の実走で何件取り出すか（#707・ADR-0060）

**1日1件ではなく、窓に収まるだけ取り出して順に回す。** 守りたいのは「重い計算の裏で別の
作業を並走させない」ことであって、件数ではない——同じ窓の中で**順番に**回すのは並走ではない。

1日1件だった頃、先頭が `gate:macro`(7分) / `gate:ttm`(30分) / `gate:demean`(7分) と並んだ
2026-09-20 のキューは、合計44分の仕事のために 445分の窓を3日ぶん食い潰していた。しかも
この3つは**同じデータ世代で並べてから判断する**設計（#615・#424）なので、別々の日に出ても
揃うまで判断できない。

件数の決め方は `select_jobs` を参照。要点は2つ:

- **予算は窓から導く**（`JOB_BUDGET_MIN / 件数` の等分）。`measured_min` は**どれだけ取り出すかの
  計画にだけ**使い、打ち切りの閾値にはしない——パネルは毎晩伸びるので、所要から逆算した予算は
  必ず陳腐化する
- **先頭の1件は無条件**。これが無いと `bench:rhat-scale`（実測440分）が自分で自分を弾く。
  先頭が窓に入ることは `enqueue` の検査（`measured_min <= JOB_BUDGET_MIN`）が保証している

件数の上限定数は置かない。窓からも約束からも導けない恣意的な数になるため（上限の役は
`JOB_HEADROOM` と等分が果たす）。

## 暦（#681・ADR-0056）

キューは「積み忘れても何も起きない」を解くために作ったが、**積むのが人である限り、同じ穴は
キューの手前に残る**。H1（半期）と会社予想の収集は手で積んだときにしか走らず、次の提出の波を
逃しても失敗として現れなかった。日付で決まる仕事は暦（`SCHEDULE`）が積む。

- **毎月 `day` 日以降の最初の実走で、キューの先頭へ1回だけ積む。** 先頭なので待ちに上限があり、
  watchdog の閾値（`batch_freshness.PRODUCERS`）を約束から導ける。末尾だと待ちに上限が無い
- **今月ぶんが既に入っていれば積まない**（手で回した月に二重に回さない）。判定は成果物の
  `created_at` で行い、watchdog と同じ読み手（`Scheduled.produced`）を使う
- **月次系のバッチと時間が重なる日は、並走に敏感な仕事を取り出さない。** 月次（1日）・
  マクロ・ベータ（2日）は 01:00 起動・16時間の窓で、8:00 からの日中枠と
  重なる。並走は所要ではなく結論を変える（#618）。重なる日は `run_monthly*.TRIGGER_*` と
  `WINDOW_MIN` から導く（書き写さない）。その日は敏感でない仕事（収集）だけを探して回す
- **祝日と年末年始も、並走に敏感な仕事を取り出さない**（#684）。トリガは月〜金の固定で
  祝日を知らず、「人が会社に居て PC を触らない」という前提がその日だけ崩れる。
  祝日は表（`HOLIDAYS`）で持ち、表が今日の年を持たなければ見送らずにそう出す。
  `-Now -Force`（叩いたら触らないという約束）だけが、当日限りの解除印で祝日の見送りを外せる。
  月次の重なりは人の有無と関係が無いので外せない

## 窓の残りで回す探索の周回（#1114・ADR-0070 決定 4・5）

キューの仕事が終わった残り時間は、M-2 の固定の候補集合（月次の探索と同じ 150 件）を数日に分けて回し切るのに
使う。キューの仕事の**後ろ**に 1 本だけ足すステップ（`CYCLE_STEP`）で、予算は窓の等分ではなく**窓の終わりまで**
（`Step.deadline_at`）——キューの仕事の予算は今までどおりで、早く終われば残りを全部使い、窓を使い切った日は
起動しない。足すかは周回の状態（`tuning_cycle`）が決め、月次と重なる日・祝日・今月の周回が済んだ日は足さない。
キューの仕事ではないので、積まない・取り除かない・in-flight に載せない（中断しても周回の状態が冪等に続きを持つ）。

実行:
    python -m scripts.run_daytime                       # キュー先頭から窓に収まるだけ
    python -m scripts.run_daytime --dry-run             # 実行計画だけ
    python -m scripts.run_daytime --queue               # キューの中身を見る
    python -m scripts.run_daytime --peek                # 次の1件を JSON で（キューは減らさない）
    python -m scripts.run_daytime --enqueue beta        # 末尾へ積む
    python -m scripts.run_daytime --enqueue beta,tune:macro_gbdt
    python -m scripts.run_daytime --clear-queue         # 空にする
    python -m scripts.run_daytime --allow-holiday       # 今日だけ祝日の見送りを外す（-Now -Force が使う）

出力は ASCII 記号のみ（Windows cp932 リダイレクト対策）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional, Sequence

import tuning_cycle
from scripts import batch_common as bc
from scripts import batch_gate
from scripts import run_monthly, run_monthly_beta
from scripts.batch_common import LOG_DIR, ROOT, Runner, Step  # noqa: F401 （既存 import 互換）

KEY_LAST_RUN = "daytime_last_run"
KEY_LAST_SUCCESS = "daytime_last_success"
KEY_QUEUE = "daytime_queue"

# 取り出したが結論を出していない仕事の印（#639）。値は
# `{"job": ..., "started_at": ..., "requeued": 0}`。詳細は `reclaim_inflight` を参照。
KEY_INFLIGHT = "daytime_inflight"

# 中断で消えた仕事をキューへ戻す回数の上限。**1回だけ**——2回続けて消えるのは環境側の
# 問題で、戻し続けると `pop_queue` の docstring が警告している「毎日同じ計算を繰り返して
# 先へ進まない」状態そのものになる。
MAX_REQUEUE = 1

ISSUE_LABELS = bc.ISSUE_LABELS

# タスクスケジューラの窓（`install_daytime_task.ps1` の既定 `-Hours 8`）。
# 8:00 起動で 16:00 まで。**この値と下の予算はセットでしか意味を持たない**ので
# `tests/test_run_daytime.py` が ps1 側の既定と突き合わせる。
#
# 17:20 の夜間バッチまで 80分空ける。窓を 9時間に広げると余裕が 20分になり、日中枠が
# 長引いた日に夜間とメモリを取り合い、両方の所要が延びて窓と予算を外れうるので、広げない
# （2026-09-07 の発散 0 → 344 は並走のせいと読んだが、今の WSL の経路では #1388 で再現しなかった。
# 250 銘柄の macro_beta で並走が変えたのは所要だけ）。
WINDOW_MIN = 8 * 60

# 門の前で待ってよい長さ（分・ADR-0090）。起動（08:00）＋待ち＋窓（8 時間）が夜間バッチ（17:20）に届かない長さ＝1 時間。
# 待ちきれなければその日は見送る（キューはそのまま・起票しない）。
# タスクスケジューラの上限（`install_*_task.ps1` の `-Hours`）は **窓＋待ち** で、
# `tests/test_run_daytime.py` が照合する。
WAIT_MAX_MIN = 60

# 起動時刻（`install_daytime_task.ps1` の既定 `-Time 08:00`）。月次と重なる日の導出に使う
# （#681）。`tests/test_run_daytime.py` が ps1 側の既定と突き合わせる。
TRIGGER_TIME = "08:00"
# 起動する曜日（`install_daytime_task.ps1` の既定 `-DaysOfWeek`）。祝日も起動はする（取り出す仕事を絞るだけ）。
TRIGGER_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")

# 平日トリガの正常な最長間隔（金 -> 月の 72時間）。`batch_freshness.WATCHED` と暦の
# producer（`SCHEDULE_CADENCE_H`）が共有する。
CADENCE_H = 72.0

# 暦と「今日」は JST で数える（トリガが JST の 8:00 なので）。tzdata に依存しない固定オフセット。
JST = timezone(timedelta(hours=9))

# 窓からマージンと deps_smoke を引いた、**1回の実走ぶん**の上限（ADR-0040）。
# **実測から逆算した値ではない**——パネルは毎晩伸びるので所要は据え置かず伸びる。
# 複数件を取り出す日は、この値を件数で等分して各件の予算にする（#707・`budget_share`）。
DEPS_SMOKE_MIN = 5
MARGIN_MIN = 30
JOB_BUDGET_MIN = WINDOW_MIN - DEPS_SMOKE_MIN - MARGIN_MIN   # = 445
# WSL2 で回す仕事（`Job.runner`・#1316）の依存の確認。Windows 側の `deps_smoke` では Linux 側の venv を
# 確かめられない（しかも Windows では jax が SAC に止められている）ので別のステップにする。両方が並ぶ日は
# `DEPS_SMOKE_MIN` を等分する＝窓から引いた枠を増やさない。
DEPS_SMOKE_WSL = "deps_smoke_wsl"
# WSL の venv の版を照合する固定値（`check_heavy_imports --pins`・#1324）。唯一の源は `batch_common.WSL_PINS`
# （月次の macro_beta も同じ値を使う・#1323）。Windows の deps_smoke には付けない。
WSL_PINS = bc.WSL_PINS
# Windows の `deps_smoke` が確かめる範囲（`check_heavy_imports --profile`・#1371）。Windows で回す仕事の大半は
# M-2 / M-4 / M-6 の候補を回し、xgboost と sklearn の子モジュールを読む。jax の仕事は全部 WSL（ADR-0080）なので、
# Windows では inference（jax・pymc）を見ない——見ると、使わない jaxlib の遮断で失敗扱いになる（#789 の誤報）。
NATIVE_SMOKE_PROFILE = "gbdt"

# 2件目以降を足すかを判断するときの余裕（#707・ADR-0060）。「**所要が倍に伸びても
# 打ち切られない**」という約束であって、実測から逆算した値ではない。
#
# ここだけが `measured_min` を読む——読むのは「何件取り出すか」の計画のためで、
# 予算（打ち切りの閾値）は常に窓の等分から導く。所要比で按分すると、伸びた仕事ほど
# 予算も勝手に増える＝「実測から逆算しない」という ADR-0040 の方針が崩れる。
JOB_HEADROOM = 2.0


@dataclass(frozen=True)
class Job:
    """日中枠で回せる仕事1つ。`argv` は `{python}` を実行中の実行ファイルで置換する。"""
    name: str
    argv: tuple[str, ...]
    why: str
    measured_min: float          # 直近の実測所要（分）。窓に入るかの判断材料

    # **裏で作業されると困る仕事か。** 困り方は 2 つある: 所要が延びる（窓と予算を外れる・所要で
    # 採否を決める計測が汚れる）と、並走で答えが変わらないとまだ測っていない（M-2・M-3 など）。
    # macro_beta（WSL・合成 250 銘柄）は並走しても答えが変わらず、所要だけが 1.56 倍に延びた（#1388）。
    # #618 の「発散 0 → 344」は Windows・本番規模の 1 組の比較で、今の経路では再現していない。
    # 平日8時の自動枠はどちらでも同じだが、`-Now` の手動キックはここで分岐する——
    # 人が PC を触っている時間帯に叩かれるのが手動キックの前提だから。
    #
    # **既定値を置かない。** 置くと新しい仕事を足したときに黙って非敏感側へ倒れ、
    # 忘れたことが失敗として現れない（CLAUDE.md「増やしたら登録表へ1行足す」と同型）。
    parallel_sensitive: bool

    # 依存の確認（`deps_smoke` / `deps_smoke_wsl`）は**既定で付く**（#1371）。外すのは `DEPS_SMOKE_EXEMPT` に
    # 理由を書いた仕事だけ——ここに旗を持たせると、新しい M-2 の仕事で付け忘れたときに黙って確認を失う。

    # どこで起動するか（#1316・ADR-0080）。`bc.RUNNER_WSL` は WSL2 の中の venv で起動する＝Smart App Control に
    # jaxlib を止められても回る。WSL の仕事の `argv` は `{python}` で始め、他に `{python}` を置かない（`steps_for_many`
    # が先頭を Linux 側の python へ差し替える）。Windows と Linux では数値の結果がわずかに変わりうるので、過去の
    # 結果と比べる仕事は本来は差を測ってから移す。macro_beta（`beta`・`bench:rhat-scale`）は Windows で jax が
    # 戻らず測れないまま、ユーザー判断で 2026-12 から移した（#1323）。差は後から合成パネルの `bench:wsl-parity` で
    # 測り、6 セル中 1 セルがゲートを越えたが WSL2 を続けると決めた（ユーザー判断 2026-12-08・ADR-0080 の追記）。
    runner: str = bc.RUNNER_NATIVE


# 合成パネルの格子（`scripts.grid_macro_beta`）の旗のうち、`bench:rhat-scale`（#664）と `bench:wsl-parity`（#1323）が
# 共有するもの。**書き分けない**——後者は、Windows で回した前者の記録（`.logs/bench_664_scale.jsonl`）と比べるための
# 仕事なので、片方の設定だけ動くと「同じ条件」でなくなり、しかも例外は出ない。
# **業種の層の置き方だけは本番の `beta` と違う**（#1501・ADR-0002 決定16）: 本番は 2027-01 から centered、ここは過去の
# 記録と同じ non-centered のまま。格子の結果を今の本番の余裕として読まない。
# `--us-per-step` は合成 250銘柄・md 8,10 の実測（`.logs/bench_609_gate.jsonl`・draws 400 で 233.2秒 /
# 1,226,400歩）。見積りは並べ替えと締切判定にだけ使い、実測で較正される。
RHAT_GRID_ARGV: tuple[str, ...] = (
    "{python}", "-m", "scripts.grid_macro_beta", "--mode", "synth",
    "--seed", "0", "1", "2", "--panel-seed", "0",
    "--chains", "2", "--tune", "800", "--draws", "800",
    "--depths", "8,10", "--target-accepts", "0.95",
    "--nuts-sampler", "numpyro", "--init", "adapt_diag",
    "--us-per-step", "190.2",
    "--resume", "--view", "scale",
)


def grid_argv(overrides: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    """`RHAT_GRID_ARGV` の**値だけ**を差し替えた argv（#1355・#1389）。

    格子の旗は複数値を取れ、後ろに同じ旗を足すと argparse は後勝ちで読む——動くが、argv に同じ旗が
    2 回並び、どちらが効いたかを読む人が取り違える。差し替えにしておけば、変えた旗以外が
    `RHAT_GRID_ARGV` と同じことをテストが値で縛れる。**無い旗を渡したら ValueError**（黙って足さない）。
    """
    argv = list(RHAT_GRID_ARGV)
    for flag, values in overrides.items():
        if flag not in argv:
            raise ValueError("RHAT_GRID_ARGV に無い旗は差し替えられない: " + flag)
        at = argv.index(flag)
        end = next((i for i in range(at + 1, len(argv)) if argv[i].startswith("--")), len(argv))
        argv[at + 1:end] = list(values)
    return tuple(argv)

# 下の「**積むのは人**」は「暦（SCHEDULE）が自動では積まない」の意味。計画の承認を得た
# `/next-issue` のセッションが `--enqueue` してよい（前提が整うまで積まない・積む前に `--queue` を見る。
# docs/FUTURE_TASKS.md「人の作業が要る Issue の扱い」）。
JOBS: dict[str, Job] = {
    "beta": Job(
        name="macro_beta",
        argv=("{python}", "macro_beta_inference.py",
              "--draws", "800", "--tune", "800", "--target-accept", "0.95",
              "--chains", "2", "--r-hat-threshold", "1.05",
              "--nuts-sampler", "numpyro", "--init", "adapt_diag",
              "--max-tree-depth", "8,10", "--sector-centered"),
        why="M-1 の入力 macro_beta_loadings（PyMC/NUTS 階層マクロ・ベータ）。"
            "**引数は scripts/run_monthly_beta.py と同一**（片方だけ動かすと、"
            "同じ名前の別物を測ることになる）。`--force` は渡さない＝通常のゲート判定。",
        # 2026-12-02 の月次（WSL2 の初回の本番・3,849銘柄・ゲート通過・発散 0）の END。日中枠ではまだ WSL で回していない。
        # Windows の実測は 379.7分（2026-09-11 日中枠・並走なし）。9/7 は並走ありで 419.2分・隔離。
        measured_min=400.9,
        parallel_sensitive=True,  # 窓いっぱいに走るので、所要が延びると予算を外れる。本番規模で答えが変わらないかは未測定（#1388）
        # 月次（run_monthly_beta）と同じく WSL2 で回す（ユーザー判断 2026-11-30・#1323・ADR-0080）。Windows では
        # jaxlib が SAC に止められ続けた（2026-11-23〜）。12 月から比較の土台が変わる（12 月が新しい基準）。Windows との
        # 数値の差は合成パネルの `bench:wsl-parity` で測った（ADR-0080 の 2026-12-08 の追記）。
        runner=bc.RUNNER_WSL,
    ),
    "tune:macro_gbdt": Job(
        name="tune:macro_gbdt",
        argv=("{python}", "hyperparameter_search.py", "--model", "macro_gbdt",
              "--strategy", "random", "--n-iter", "150", "--confirm-top", "5", "--confirm-seeds", "5",
              "--objective", "rank_ic", "--persist", "--persist-scores", "--seed", "0"),
        why="M-2 の探索。9/1 の月次では 176.3分で150件を完走したが品質ゲートで persist を"
            "スキップした（#590）。**2026-09-08 の日中枠で 179.4分・151件を完走し persist まで"
            "到達した**——ADR-0047 の同一パネル比較で champion 0.1442 に対し新 0.2268。"
            "`plugin_tuned_params` が50日固着していた穴（#504 の producer 監視が捉えた分）は"
            "これで埋まった。**固定の候補集合（random・150 件・確かめ直す段）の唯一の源はこの argv**"
            "（#1118 で月次から M-2 を外した。探索の周回の `CYCLE_ARGV` もここから作る）。",
        # 2026-11-04 の日中枠の実測（並走なし・#1112）。150/150 件と確かめ直す段（5 候補 × 種 5 個）を回し切った
        # （本体約 305分＝1 件約 2.0分・締切には張り付いていない）。#1118 で 273.8（2026-11-01 の月次・締切に張り付いた値）
        # から差し替えた。2件目が付くか（`JOB_HEADROOM`）はどちらの値でも同じ。
        measured_min=341.5,
        # 探索は CV を回して rank-IC の大小で候補を選ぶ。数値のわずかな揺れが順位を
        # 入れ替えれば、**永続化される重みが変わる**（所要ではなく結論が変わる）。
        parallel_sensitive=True,
    ),
    # ── 昇格ゲートの実測（#615）────────────────────────────────────────────
    # M-1 のマクロ特徴量は共通域で rank-IC を −0.0920 下げている（#604 の実測）。
    # `use_macro` は主効果と交差項を**同時に**動かすので、どちらが効いているのかを
    # 分ける軸を #615 で足した。**この実測は対話セッション中に回してはいけない**——
    # 並走すると所要が延びて窓を外れうるうえ、この探索が並走で答えを変えないかは測っていない
    # （測れたのは小規模の macro_beta だけ・#1388）。
    #
    # **入力は毎回ローカル DB から作り直す（#674）。** 9/7 に積んだ時点では週次株価の
    # キャッシュがあったが、待っている間の 9/8 に #620 の修復で `_stale_pre620/` へ退避され、
    # 9/14 に順番が来たジョブは `--allow-full-pull` が無く 0.1分で exit=1 になった（1日ぶんの
    # 枠が消え、キューにも戻らない）。`--refresh-cache` も要る——キャッシュは世代の印を
    # 持たず、財務（8/31）とマクロ（9/3）が #655 の分割補正より前のまま黙って返る。
    # 「97万行の pull はストールしやすい」は Supabase 時代の理由で、正本がローカルに
    # 移った（#503）いまは当てはまらない。
    "gate:interactions": Job(
        name="gate_interactions",
        argv=("{python}", "-m", "scripts.momentum_gate", "--interactions", "--stride", "1",
              "--allow-full-pull", "--refresh-cache"),
        why="交互作用（財務 × マクロの交差項）の有無を共通 (ym,ec) 域で測る（#615）。"
            "スモーク（stride=5）では nointer +0.2603 に対し inter +0.0989 で "
            "diff=-0.1615（95%CI[-0.2719,-0.0467]）と出たが、**--smoke の共通域は "
            "間引きで壊れるので判定には使わない**（ADR-0050）。これは stride=1 の本測定。",
        # 2026-09-15 日中枠の実測（並走なし・`--refresh-cache` のキャッシュ再取得込み）。
        # 見積りの 300分は「サンプル5倍でパネル構築も CV も伸びる」と置いた値だったが、
        # 実際の CV は1条件あたり約45秒（ログの `rank-IC=... (43.5s)` / `(44.6s)`）で済んだ。
        measured_min=6.9,
        # 昇格ゲートの実測。差が −0.1615 か −0.16 かではなく「符号と CI が 0 をまたぐか」で
        # 採否が決まるので、並走で揺れた値を根拠に採否を決めると判断ごと誤る。
        parallel_sensitive=True,
    ),
    # 上の本測定（2026-09-15）で交差項の差は有意でなかった（rank-IC diff=-0.0696
    # 95%CI[-0.1556,+0.0137]）。代わりに**選ばれた列**が仮説の前提を崩した——交差項なしでも
    # 20列中19列がマクロ主効果で、財務は pbr の1列だけ（#604 のマクロなしは財務4列）。
    # 「交差項が上限を食い尽くした」より「マクロ主効果が上限20を占めて財務列を締め出した」が
    # 有力なので、#615 のコメントで決めた次の手順どおり列数上限を振る（ADR-0050 の 9/15 追記）。
    "gate:max-features": Job(
        name="gate_max_features",
        argv=("{python}", "-m", "scripts.momentum_gate", "--max-features", "5,10,20,30,40",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="BIC の列数上限（max_features）を 5/10/20/30/40 で振り、本番値 20 との差を共通域で"
            "測る（#615）。交互作用の本測定では差が有意でなく、選ばれた列はマクロ主効果が"
            "20列中19列を占めていた。**上限を上げると財務の列が戻り rank-IC が回復するか**を見る。"
            "値は ADR-0050 の 2026-09-07 追記に書いたもの。",
        # 実測 20.1分（2026-09-18・`--refresh-cache` 込み・並走なし）。見積りは 30分だった。
        # 前半約10分はキャッシュの取り直しとパネル構築、CV は1条件 15〜86秒（列数に比例）。
        measured_min=20.1,
        parallel_sensitive=True,   # gate:interactions と同じ理由（採否が CI の符号で決まる）
    ),
    # #604（2026-09-06）の `use_macro` の測定は**分割補正（#655・#656）より前のデータ**だった。
    # 補正が消したリーク（ADR-0055 決定7）は per/pbr＝財務列を通って入っていたので、財務だけの
    # `nomacro`（+0.2254）の優位は目減りしている可能性がある。`gate:max-features` と同じ
    # データ世代で並べてから #615 の既定を決める（#684）。
    "gate:macro": Job(
        name="gate_macro",
        argv=("{python}", "-m", "scripts.momentum_gate", "--macro",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="マクロ特徴量の有無（use_macro）を共通 (ym,ec) 域で測り直す（#615・#604 の再測定）。"
            "9/6 の本測定は分割補正（#655/#656）より前のデータで、補正が消したリークは財務列を"
            "通っていた。**列数上限の本測定と同じデータ世代で並べる**ために今のデータで測る。",
        # 2026-09-20 の実測（日曜に前倒しで消化・並走なし）。見積り 7.0 から差し替えた。
        measured_min=5.4,
        parallel_sensitive=True,   # gate:interactions と同じ理由（採否が CI の符号で決まる）
    ),
    # TTM 行（#424 子2）を学習パネルへ入れるかの昇格ゲート（子3・ADR-0051 決定9）。既定は
    # 通期のみのままで、切り替えるのはこのゲートを通ってから。
    "gate:ttm": Job(
        name="gate_ttm",
        argv=("{python}", "-m", "scripts.momentum_gate", "--fin-rows",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="学習パネルの行の基準（通期のみ / 通期＋TTM）を共通 (ym,ec) 域で比べる"
            "（#424 子3・ADR-0051 決定9）。対象は M-2 / M-6・4検定・alpha 0.0125。"
            "TTM 行が0件、または断面の特徴量が1行も変わらないときは非0で止まる"
            "（黙って同じものを比べると「差なし」だけが残る）。",
        # 2026-10-17 の実測（土曜に -Now -Force で消化・並走なし・M-2 は 5 個の種）。#955 の後の見積り 21.0 から
        # 差し替えた（9/20 の種1個の実測は CV 5.5分）。`financial_metrics_with_ttm` の取り直しは 84.6MB。
        # 同じ日に 2 回測った（15:27 は修正前の TTM 行で 30.8分・18:06 は夜間の作り直しの後で 31.7分）。後者を採った。
        # 2026-12-16 の日中枠の実測（並走なし・PC 行のほかの処理 3%）で差し替えた。#1455 で TTM 行が断面へ
        # 13,198 行入るようになり、`financial_metrics_with_ttm` の取り直しも 107.9MB へ増えた（#1444）。
        measured_min=47.5,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # 空欄のある TTM 行を通期の行へ戻す形（#1530）。2026-12-23 に測り、判定は keep（#1531）。**何も変えずに積み直さない**
    # （再び測る条件は ADR-0051 の 2026-12-23 の追記）。
    "gate:ttm-fallback": Job(
        name="gate_ttm_fallback",
        argv=("{python}", "-m", "scripts.momentum_gate", "--fin-rows-fallback",
              "--stride", "1", "--allow-full-pull", "--refresh-cache",
              "--prereg", "docs/prereg/ttm-fallback.md",
              "--prereg-sha", "1c0c8d090a9f2089ec3a1ec5fbc208572957849ddb432568a9bf1be488e1ec3a"),
        why="M-2 / M-6 の学習パネルで、通期の行だけ（annual＝本番）と、財務特徴量が全部そろった TTM 行だけを足して空欄のある"
            "月は通期の行を使う形（ttm_fallback）を共通域で比べる（#1530・ADR-0051）。判定は事前登録の規則（EWC・4検定・"
            "alpha 0.0125）。TTM 行が届かない・通期側の行が失われたときは非0で止まり、凍結値が合わなければ exit 2。",
        # 2026-12-23 の日中枠の実測（並走なし・PC 行のほかの処理 4%）。`gate:ttm` から借りた見積り 47.5 から差し替えた。
        # 分母は今の本番（通期の行だけ）のままなので退役させない。
        measured_min=53.4,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # #900 の後、IFRS の約3割と US-GAAP の全社で営業利益などが空欄になり、M-2/M-6 から丸ごと外れる。
    # 空欄を NaN で通すか（#916）を測る道具（#938）。**積むのは人**（#918 の取り直しの完了後）。
    "gate:fin-nan": Job(
        name="gate_fin_nan",
        argv=("{python}", "-m", "scripts.momentum_gate", "--fin-nan",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="財務の空欄の行を捨てる（本番）か NaN で通すかを共通 (ym,ec) 域で比べる（#916・#938）。"
            "対象は M-2 / M-6・4検定・alpha 0.0125。共通域は財務が揃った行だけになるので、"
            "空欄の社に予測が出る効果は raw で読む。空欄を通しても行が増えないときは非0で止まる。",
        # 2026-10-13 の日中枠の実測（並走なし）。見積り 20.0 から差し替えた。nan 側のパネルが
        # drop 側の 2.6 倍（252,176 行）で、M-6 の CV が 5 分かかる。#916 の群の内訳（会計基準の
        # 読み込みと群ごとの集計）はこの後に足したもので、この分数に入っていない。
        # #955 で M-2 を 5 個の種で回すようにした後の実測（2026-10-17 朝・土曜に -Now -Force で消化・並走なし）。
        # 見積り 47.0 から差し替えた。nan 側の M-2 の CV が 698秒（5 個の種）で最も長い。
        measured_min=50.6,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # 「無い」と確かめた空欄（無配・R&D の無い社）を 0 で埋めて M-2/M-6 の対象を広げるか（#950）を測る道具。
    # **積むのは人**（#955 の読み直しの後。M-2 は 5 個の種で平均して測る）。
    "gate:fin-fill": Job(
        name="gate_fin_fill",
        argv=("{python}", "-m", "scripts.momentum_gate", "--fin-fill",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="無配の配当利回りと R&D の無い社の R&D 集約度を 0 で埋める（本番・fill・#983）か、空欄の行を捨てる"
            "（drop）かを共通 (ym,ec) 域で比べる（#950）。対象は M-2 / M-6・4検定・alpha 0.0125。"
            "株価が空欄の行は埋めない。埋めた行が0、または fill 側のサンプルが増えないときは非0で止まる。",
        # 2026-10-17 朝の実測（土曜に -Now -Force で消化・並走なし・M-2 は 5 個の種）。見積り 40.0 から差し替えた。
        # fill 側の M-2 の CV が 440.9秒（171,997 行）。
        measured_min=36.5,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # M-6 の内側 CV を行で区切るか月の境界で区切るかを測った `gate:inner-cv`（#971・#964）は、#968 で本番が
    # `months_purged` になり両側とも本番でなくなったので退役した（2026-10-18）。
    # M-2 の early stopping の検証集合を末尾の月の塊で取るか（#969）を測る道具（#976）。
    # **積むのは人**。2026-10-17 の結果（#969）と行の抽出の結果（#987）を合わせて、2026-10-18 に本番
    # （`macro_gbdt._VALID_SPLIT`）を `months` へ切り替えた（#987）。
    # PER → 益利回り E/P（#1082・親 #950）。#950 で本番は E/P になった。`gate:fin-fill` と同じ形（M-2 は種の平均・共通域）。
    "gate:earnings-yield": Job(
        name="gate_earnings_yield",
        argv=("{python}", "-m", "scripts.momentum_gate", "--earnings-yield",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="M-2 / M-6 の特徴量の per を、赤字の行にも値が入る益利回り E/P（financial_metrics.earnings_yield・"
            "per と同じ F）へ差し替える（本番・ep・#950）か、差し替えない（per）かを共通域で比べる（#1082）。"
            "広がった赤字の社は raw で読む。",
        # 2026-10-30 日中枠の実測（並走なし・exit=0・#950）。見積りは `gate:fin-fill` の実測 36.5 分を借りていた
        # （E/P 側の学習行が約 17% 多い）。
        measured_min=46.6,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # 株式移転の新会社の最初の通期の前年比を前身から埋めるか（#1465）。2026-12-18 から本番は埋める（linked）。
    # `gate:fin-fill` と同じ形。
    "gate:fin-succession": Job(
        name="gate_fin_succession",
        argv=("{python}", "-m", "scripts.momentum_gate", "--fin-succession",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="M-2 / M-6 の入力で、株式移転の台帳（succession_ledger）の新会社の最初の通期の空欄の前年比を前身の最後の"
            "通期から埋める（本番・linked・#1465）か、空欄のまま捨てる（split）かを共通域で比べる。戻った新会社は raw で読む。"
            "前年比を1つも埋められないときは非0で止まる。4検定・alpha 0.0125。",
        # 見積り。2 条件で今の本番のパネルを組む形が同じ `gate:value-asof` の実測（2026-12-15・52.3 分）を借りた。
        measured_min=52.3,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # 12 か月でない決算の扱い（#1478）。採用なら VIEW の SQL を直す PR へ進む。
    "gate:fin-period": Job(
        name="gate_fin_period",
        argv=("{python}", "-m", "scripts.momentum_gate", "--fin-period",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="M-2 / M-6 の入力で、12 か月でない決算の成長率を年換算し ROE 系の Zスコアを空欄にする（adjusted）と、"
            "今の VIEW のまま（as_is）を共通域で比べる（#1478）。12 か月でない決算を持つ社は raw と群ごとの内訳で読む。"
            "1行も直せないときは非0で止まる。4検定・alpha 0.0125。",
        # 2026-12-21 の実測（exit=0・PC の重なりなし・#1478）。見積りの 78.9 は `gate:fin-succession` の
        # PC と重なった回（2026-12-18・WARN 付き）から借りていて、重なりの無い実走は約 2/3 だった。
        measured_min=51.2,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # 銀行・保険・売上の無い医薬品の構造的な空欄を、遡る 12 か月のほかの社の中央値で埋めるか（#1466）。本番は埋めない（blank）。
    # `gate:fin-succession` と同じ形。
    "gate:fin-structural": Job(
        name="gate_fin_structural",
        argv=("{python}", "-m", "scripts.momentum_gate", "--fin-structural",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="M-2 / M-6 の入力で、銀行・保険・売上の無い医薬品の構造的な空欄を遡る 12 か月のほかの社の中央値で埋める（median）と、"
            "今の本番（blank）を共通域で比べる（#1466）。広がった社は raw と群ごとの内訳で読む。"
            "1つも埋められないときは非0で止まる。4検定・alpha 0.0125。",
        # 2026-12-21 の実測（exit=0・PC の重なりなし・#1466）。見積りの 78.9 の出どころは `gate:fin-period` と同じ。
        measured_min=52.6,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # 財務特徴量の列を外すか（#1145）。2026-11-09 に測り、営業利益系 5 列と da_intensity を本番の既定から外した。
    # 外す列が既定に無いので、いま積んでも組み立てで止まる（測り直すなら keep を 25 列に戻す改修が先）。
    "gate:fin-drop": Job(
        name="gate_fin_drop",
        argv=("{python}", "-m", "scripts.momentum_gate", "--fin-drop",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="M-2 / M-6 の財務特徴量 25 列から da_intensity を外す（drop_da）・営業利益系 5 列と da_intensity を外す"
            "（drop_op_da）と、測った時点の本番の 25 列（keep）を共通域で比べる（#1145）。外す側は空欄の判定に使う列も"
            "減るので母集団が広がり、広がった社（営業利益を開示しない IFRS の社など）は raw の水準と社数で読む。8検定・alpha 0.00625。",
        # 2026-11-09 日中枠の実測（exit=0・#1145）。見積り 70.0（`gate:earnings-yield` の実測 46.6 分 × 3/2）から
        # 差し替えた。3 条件とも約 21 万行（keep 206,241・drop_op_da 209,358）で、CV 1 回あたりは 10/29 の E/P 側
        # より 15〜20% 遅い（開始時の物理メモリの空きが 926MB・10/29 は 2,404MB）。
        measured_min=80.4,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # 割安の指標を各月末の株価で作り直すかを測った `gate:value-asof`（#1420・2026-12-15・52.3 分）は、採用になって本番を
    # 切り替えた（ADR-0089）ので退役した。分母の `fixed` はもう本番ではない。
    # M-6 のマクロ 53 列を、学習の答えから月平均を引くだけで置き換えられるか（#1421）。判定の規則は事前登録
    # （docs/prereg/macro-demean.md）に凍結した。積む条件（同 §5・過去の行の書き戻し〔#1429〕と割安の指標の採否〔#1420〕が
    # 決まった後）はどちらも済み、2026-12-16 に測り終えた。
    "gate:macro-demean": Job(
        name="gate_macro_demean",
        argv=("{python}", "-m", "scripts.momentum_gate", "--macro-demean",
              "--stride", "1", "--allow-full-pull", "--refresh-cache",
              "--prereg", "docs/prereg/macro-demean.md",
              "--prereg-sha", "adccd67f0901b02b86234c8e03881685de00fda72467d85878f783346edbd827"),
        why="M-6 の本番（財務＋マクロ・素の答え＝macro_raw）と、財務だけ（fin_raw＝対照）と、財務だけで学習の答えから月ごとの"
            "全社平均を引いた形（fin_demean＝候補）を共通域で比べる（#1421）。判定は事前登録の規則（EWC・対照が落ちることを"
            "確かめてから、候補の低下が 0.01 以内で有意な悪化が無いかを見る。予測が全社で同じ期は 0 として数える）。凍結値が合わなければ exit 2。",
        # 2026-12-16 の日中枠の実測（並走なし・PC 行のほかの処理 3%）。見積りの 20.0 から差し替えた。判定は keep で、
        # 分母は本番の M-6 のままなので退役させない（ADR-0050 の 2026-12-16 の追記）。
        measured_min=16.1,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # 昇格ゲートで棄却したマクロ 7 列のうち、ニュース・閲覧数の 5 列を M-2 / M-6 の既定から外すか（#1573）。判定の規則は事前登録
    # （docs/prereg/macro-drop.md）に凍結した。配信の止まった鉱工業指数 2 列は結果によらず外す。本番の既定を切り替えたら、
    # 分母 `macro_all` が本番でなくなり組み立てで止まるので退役させる。
    "gate:macro-drop": Job(
        name="gate_macro_drop",
        argv=("{python}", "-m", "scripts.momentum_gate", "--macro-drop",
              "--stride", "1", "--allow-full-pull", "--refresh-cache",
              "--prereg", "docs/prereg/macro-drop.md",
              "--prereg-sha", "d09907e887c5c16c63c8429e4d54e477f0670eccfec6a32bdf96a8c990c309c5"),
        why="M-2 / M-6 のマクロ 53 列（macro_all＝今の本番）と、配信の止まった鉱工業指数 2 列を外した形（drop_iip）と、棄却した"
            "7 列を外した形（drop_iip_attn）を比べる（#1573）。判定は事前登録の規則（EWC・drop_iip_attn − drop_iip で、rank-IC の"
            "低下が 0.01 以内かつ有意な悪化が無ければ 5 列も外す。予測が全社で同じ期は 0 として数える）。行が3条件で違うときと"
            "列が外れていないときは非0で止まり、凍結値が合わなければ exit 2。",
        # 見積り。同じ 3 条件 × 2 モデルの `gate:fin-drop` の実測（2026-11-09・80.4 分）を借りた。
        measured_min=80.4,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    "gate:valid-split": Job(
        name="gate_valid_split",
        argv=("{python}", "-m", "scripts.momentum_gate", "--valid-split",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="M-2 の early stopping の検証集合を末尾の月を丸ごと取る（本番・valid_months）か、末尾の行で取る"
            "（valid_rows）かを共通 (ym,ec) 域で比べる（#976・#969）。パネルは2条件で同一で、母集団は動かない。"
            "対象は M-2 だけ（種 5 個の平均）・2検定・alpha 0.025。切り替えが CV に届いていなければ非0で止まる。",
        # 2026-10-17 の実測（土曜に -Now -Force で消化・並走なし）。見積り 16.0 から差し替えた。
        measured_min=15.0,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # M-2 の XGBoost の行の抽出（subsample）を止めるか（#987）を測る道具（#989）。
    # **積むのは人**。#987 は 2026-10-18 の結果で本番（`macro_gbdt._SUBSAMPLE`）を 1.0 へ切り替えた。
    "gate:subsample": Job(
        name="gate_subsample",
        argv=("{python}", "-m", "scripts.momentum_gate", "--subsample",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="M-2 の XGBoost の行の抽出を止める（本番・subsample_1.0）か、木ごとに学習行の 0.8 を抽出する（subsample_0.8）"
            "かを共通 (ym,ec) 域で比べる（#989・#987）。パネルは2条件で同一で、母集団は動かない。"
            "対象は M-2 だけ（種 5 個の平均）・2検定・alpha 0.025。切り替えが CV に届いていなければ非0で止まる。",
        # 2026-10-18 の実測（日曜の早朝に手動で起動・PR #990 のブランチ・並走なし）。見積り 18.0 から差し替えた。
        # 全月の CV は subsample_0.8 238.7秒・subsample_1.0 223.5秒（種 5 個込み）。
        measured_min=16.7,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # M-6 の内側 CV に 52 週先ラベルの重なりを外す空白を入れるか（#968）を測る道具（#979）。
    # **積むのは人**。#968 は 2026-10-17 の結果で本番（`macro_enet._INNER_CV`）を `months_purged` へ切り替え、
    # 分母を `gap` へ付け替えた（今は「空白を外すと悪くなるか」を問う）。
    "gate:inner-cv-purge": Job(
        name="gate_inner_cv_purge",
        argv=("{python}", "-m", "scripts.momentum_gate", "--inner-cv-purge",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="M-6 の内側 CV で学習の最後の月と検証の最初の月の間に LABEL_HORIZON_MONTHS か月を上限とする空白を"
            "空ける（本番・gap＝months_purged）か、空けずに月の塊で区切る（nogap＝months）かを共通 (ym,ec) 域で"
            "比べる（#979・#968）。パネルは2条件で同一で、母集団は動かない。対象は M-6 だけ・2検定・alpha 0.025。"
            "切り替えが CV に届いていなければ非0で止まる。",
        # 2026-10-17 の実測（土曜に -Now -Force で消化・並走なし）。見積り 15.0 から差し替えた。CV は全月の段で
        # nogap 234.0秒・gap 147.9秒（gap は内側の学習月が空白の分だけ短い）。
        measured_min=13.6,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # M-6 の α・l1_ratio を内側 CV の二乗誤差で選ぶか rank-IC で選ぶか（#1116・親 #1112・ADR-0070 決定 7）を測る道具。
    # **積むのは人**（親 #1112）。判定の規則は事前登録（docs/prereg/m6-inner-score.md）に凍結した。凍結値は追記節の値
    # （テストが照合する）。
    "gate:inner-cv-score": Job(
        name="gate_inner_cv_score",
        argv=("{python}", "-m", "scripts.momentum_gate", "--inner-cv-score",
              "--stride", "1", "--allow-full-pull", "--refresh-cache",
              "--prereg", "docs/prereg/m6-inner-score.md",
              "--prereg-sha", "11266083b9ac5bd7f4ac3443f6823766171ca84e4a4573cdb6e3a4656595e876"),
        why="M-6 の α・l1_ratio を内側 CV の二乗誤差で選ぶ（本番・mse）か、内側の検証月の rank-IC の平均で選ぶ"
            "（rank_ic）かを共通 (ym,ec) 域で比べる（#1116）。パネルと内側の区切り方は2条件で同一で、違うのは選ぶ"
            "基準だけ。対象は M-6 だけ・2検定・alpha 0.025。判定は事前登録の規則（rank-IC が有意に正で、売り側"
            "spread が有意に負でなければ採用）。凍結値が合わなければ exit 2、切り替えが CV に届かなければ非0で止まる。",
        # 2026-11-05 の日中枠の実測（並走なし・判定 keep・#1112）。見積り 20.0 から差し替えた。
        measured_min=15.8,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # M-2 / M-6 が小型株を高く置く偏り（#957）を、予測から log 時価総額の効果を月ごとに除いた順位で
    # 測る道具（#970）。**積むのは人**。#957 は 2026-10-18 の結果で M-6 だけ本番（`macro_enet._SIZE_NEUTRAL`）へ
    # 入れた（#995）＝本番は M-2 が raw、M-6 が size_neutral。
    "gate:size-neutral": Job(
        name="gate_size_neutral",
        argv=("{python}", "-m", "scripts.momentum_gate", "--size-neutral",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="予測そのまま（raw・分母・M-2 の本番）と、月ごとに予測を log 時価総額へ OLS で回帰した残差"
            "（size_neutral・M-6 の本番）を共通 (ym,ec) 域で比べる（#970・#957・#995）。対象は M-2 / M-6・4検定・"
            "alpha 0.0125。CV は1回。時価総額の無い行は両条件から落とし、規模の十分位ごとの bias を並べて出す。",
        # 2026-10-18 の実測（日曜に -Now -Force で消化・並走なし）。#983 の後の 0 で埋めたパネル（3,338 社・
        # 171,997 行）で、全月の CV は M-2 445.6秒（種 5 個込み）・M-6 204.6秒。見積り 16.3（埋める前の
        # 1,820 社のパネルでの 10/17 の実測）から差し替えた。2026-10-30 の日中枠の実測 22.4 分（並走なし・exit=0・
        # M族の前提として回し直した回・#1001）へ差し替えた。
        measured_min=22.4,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # 証券業・その他金融業の D/E を比較から外すか（#927）を M-2 / M-6 で測る道具（#940）。
    # **積むのは人**（#926 のマージ後。新しい定義の D/E でないと測る意味がない）。
    "gate:de-exclude": Job(
        name="gate_de_exclude",
        argv=("{python}", "-m", "scripts.momentum_gate", "--de-exclude",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="証券業・その他金融業の D/E を残す（本番）か空欄にするかを共通 (ym,ec) 域で比べる"
            "（#927・#940）。対象は M-2 / M-6・4検定・alpha 0.0125。空欄にした行が0、または"
            "行の除外まで届かないときは非0で止まる。",
        # 2026-10-13 の日中枠の実測（並走なし）。見積り 15.0 から差し替えた。
        # #955 で M-2 を 5 個の種で回すようにした後の実測（2026-10-17 朝・並走なし）。見積り 28.0 から差し替えた。
        measured_min=29.2,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # 同じ問い（#927）を factor premia で測る道具（#941）。`z_de_ratio` は年度ごとに標準化されるので、
    # トランザクションの中だけ VIEW を差し替えて本番の関数で測り、必ず取り消す。**積むのは人**（#926 の後）。
    "measure:de-exclusion": Job(
        name="measure_de_exclusion",
        argv=("{python}", "-m", "scripts.measure_de_exclusion"),
        why="証券業・その他金融業の D/E を空欄にした VIEW で factor premia の z_de_ratio の係数と、"
            "推定した重みの合成スコアの rank-IC（共通域・in-sample の記録）を測る（#927・#941）。"
            "VIEW の差し替えはトランザクションの中だけで、実行後に定義と行数が戻らなければ非0で止まる。",
        # 2026-10-13 の日中枠の実測（並走なし）。見積り 15.0 から差し替えた。週次株価は差分ロードの
        # キャッシュに当たり（2回とも HIT）、パネル構築2条件で 3.6 分だった。
        measured_min=3.6,
        # 結果は閉形式で決まるが、計測中は financial_metrics に ACCESS EXCLUSIVE が掛かり、並走する
        # 読み手（夜間・API）を待たせる。手動キックで PC を触っている時間帯に走らせない。
        parallel_sensitive=True,
    ),
    # 事前登録 docs/prereg/index-event-2026.md の stage A（盲検）。凍結値は追記節の値と同じ
    # （tests/test_measure_index_event.py が照合する。凍結し直したらここも直す）。
    "measure:index-event-a": Job(
        name="measure_index_event_a",
        argv=("{python}", "-m", "scripts.measure_index_event", "stage-a",
              "--prereg", "docs/prereg/index-event-2026.md",
              "--prereg-sha", "72c57412ea4663fab8806032ad09e0b90ab8dc6a4260b15721c158e8a75cb300"),
        why="2022 前例（TOPIX の段階的ウエイト低減 493 社）の stage A＝処置群の事象窓のリターンを"
            "見ない下調べ（#1031・親 #1008・#1001）。暦・マッチング・バランス・first stage・MDE・"
            "placebo の誤検出率・R0 を出し、結果は事前登録の追記節へ書き足す。stage B（開封）はその後。",
        # 見積り（週次株価の差分ロードと通期行の全年度読み込みが大半）。実走ログで差し替える。
        measured_min=10.0,
        # 事前登録 L8「日中キューで単独に回す」。placebo は固定 seed だが、並走で読み込みの途中に
        # 夜間の書き込みが入ると、同じ入力から違うマッチ対が出る。
        parallel_sensitive=True,
    ),
    # 事前登録の M 族（§6.2・#1009）。凍結値は stage A と同じく追記節の値（テストが照合する）。
    "measure:index-event-m": Job(
        name="measure_index_event_m",
        argv=("{python}", "-m", "scripts.measure_index_event", "m-family",
              "--prereg", "docs/prereg/index-event-2026.md",
              "--prereg-sha", "72c57412ea4663fab8806032ad09e0b90ab8dc6a4260b15721c158e8a75cb300"),
        why="M 族＝本番の OOF（M-2 raw・M-6 size_neutral）が 2022 前例の処置群を対照より上や下へ置いて"
            "いたかを、層別の擬似処置群の順列（1,000 回）で検定する（#1009・#1001）。**前提が 2 つある**: "
            "stage A の実走（`measure:index-event-a` がマッチ対を書く）と `gate:size-neutral` の実走"
            "（OOF の CSV を書く）。確証の検定なので、事前登録の方針（#1033）が決まる前に積まない。",
        # 2026-10-30 日中枠の実測（並走なし・exit=0・#1001）。見積りは 5 分だった。
        measured_min=0.6,
        # 順列は固定 seed だが、層を決める変数の読み込みの途中に夜間の書き込みが入ると擬似群が変わる。
        parallel_sensitive=True,
    ),
    # 事前登録の stage B（開封・#1032）。凍結値は stage A と同じく追記節の値（テストが照合する）。
    "measure:index-event-b": Job(
        name="measure_index_event_b",
        argv=("{python}", "-m", "scripts.measure_index_event", "stage-b",
              "--prereg", "docs/prereg/index-event-2026.md",
              "--prereg-sha", "72c57412ea4663fab8806032ad09e0b90ab8dc6a4260b15721c158e8a75cb300"),
        why="2022 前例の開封＝事象窓の CAR・I・R・κ・δ̂・CAR_post・ρ と E族の確証（E1・E2・E4・Holm）・"
            "Lee bounds・記述の量（#1032・#1001）。**事前登録の追記節に stage A の結果を書き足した後にだけ"
            "動く**（未記入なら終了コード 2）。前提は stage A の実走（マッチ対）。",
        # 見積り（全社の週次株価の読み込みと、gap_ratio の月ごとの業種別回帰 28 か月が大半）。実走ログで差し替える。
        measured_min=15.0,
        # ブートストラップは固定 seed だが、読み込みの途中に夜間の書き込みが入ると同じ入力にならない。
        parallel_sensitive=True,
    ),
    # 事前登録の前向き監視（§6.3・#1061・親 #1011）。凍結値は stage A と同じく追記節の値（テストが照合する）。
    # **積むのは人**: 各回の w_m + 3 の週に入ってから（初回は 2026-11-16 の週。それより前は全回「未到来」）。
    "measure:index-event-monitor": Job(
        name="measure_index_event_monitor",
        argv=("{python}", "-m", "scripts.measure_index_event", "monitor",
              "--prereg", "docs/prereg/index-event-2026.md",
              "--prereg-sha", "72c57412ea4663fab8806032ad09e0b90ab8dc6a4260b15721c158e8a75cb300",
              "--cohort", "topix-2026-10"),
        why="2026 群（TOPIX の移行措置 683 社・8 回の低減）の前向き監視（#1061・#1011）。w_m + 2 の週の終値が"
            "そろった回だけ、圧力窓 CAR の累積 Z_k を O'Brien-Fleming の境界と比べる（未到来の回は検定に入れない）。"
            "初回の実行でマッチ対を .index_lists/derived/ へ凍結し、2 回目以降は読み直す。",
        # 実測（2026-11-17 の初回・マッチ対の凍結を含む・exit 0）。
        measured_min=0.4,
        # 初回はマッチ対を凍結する。読み込みの途中に夜間の書き込みが入ると、同じ入力から違う対が出る。
        parallel_sensitive=True,
    ),
    # 同じ監視の新規採用 35 社（記述だけ・事前登録 R9）。初回に対を凍結するので同じく単独で回す。
    # **積まない**: 2026-11-17 の初回で主の仕様（C1・2026-03-31）のマッチが 0 社＝記述不能（事前登録の追記節
    # 「前向き監視の結果（m = 1）」）。0 社の対が凍結されたので、積み直しても同じ理由で exit 2 になる。
    # measured_min は exit 0 の実測が無いので見積りのまま。
    "measure:index-event-monitor-add": Job(
        name="measure_index_event_monitor_add",
        argv=("{python}", "-m", "scripts.measure_index_event", "monitor",
              "--prereg", "docs/prereg/index-event-2026.md",
              "--prereg-sha", "72c57412ea4663fab8806032ad09e0b90ab8dc6a4260b15721c158e8a75cb300",
              "--cohort", "topix-2026-10-add"),
        why="2026 の TOPIX 新規採用 35 社の記述（#1061・事前登録 R9）。先回りの窓（選定基準日 2026-08-31 から）と"
            "圧力窓の CAR を出す。検定はしない。",
        # 見積り（移行措置の監視と同じ読み込み）。実走ログで差し替える。
        measured_min=10.0,
        parallel_sensitive=True,
    ),
    # 拒否権に使う K の事前登録（#1044・親 #1040・ADR-0069）。凍結値は追記節の値（テストが照合する）。
    "measure:top-k-veto": Job(
        name="measure_top_k_veto",
        argv=("{python}", "-m", "scripts.measure_top_k_veto",
              "--prereg", "docs/prereg/top-k-veto.md",
              "--prereg-sha", "11c1576c6fee85b0857bbb1ca47398a70b59ff2555b4f6552e14ee3f6fdd2ca4"),
        why="拒否権に使う K（上位何社で測るか）を事前登録の規則で決める（#1044・#1040）。M-1・M-2・M-6 の"
            "上位K社超過リターンの期別系列（M-1 / M-2 は画面の並びの採点）のぶれだけから MDE を出し、全モデルで "
            "MDE ≤ 0.5×|平均| を満たす最小の K。結果は事前登録の追記節へ書き写す。λ の参考（M-1 / M-2 の画面の"
            "並び U − 予想 μ̂ の上位K社の差・#1040）も同じ実行で出す。",
        # 2026-11-06 日中枠の実測（並走なし・exit=0・#1115 で λ の参考に足した M-2 の本番の設定の行込み）。
        # 10-28 は 7.5 分、最初の見積りは 40分だった。
        measured_min=8.3,
        # 事前登録 §5「日中キューで単独に回す」。ブートストラップは固定 seed だが、読み込みの途中に夜間の
        # 書き込みが入ると同じ入力にならず、K の判定そのものが変わりうる（他の計測ゲートと同じ扱い）。
        parallel_sensitive=True,
    ),
    # 同じ規則を上位K社の実現順位の平均で測り直す（#1156）。凍結値は追記節の値（テストが照合する）。
    "measure:top-k-veto-pct-rank": Job(
        name="measure_top_k_veto_pct_rank",
        argv=("{python}", "-m", "scripts.measure_top_k_veto", "--series", "pct_rank",
              "--prereg", "docs/prereg/top-k-veto-pct-rank.md",
              "--prereg-sha", "c0ead344e90ead92bd9d9ac6bf9e00ca033ec99fab65d88668a9c8703c7d01a2"),
        why="拒否権に使う K を、外れ値に引っ張られない上位K社の実現順位の平均（期内 0〜1 の順位の平均・"
            "でたらめなら 0.5）の期別系列で測り直す（#1156）。規則は #1044 と同じ形で、全モデル（M-1・M-2・M-6）で "
            "MDE ≤ 0.5×|平均 − 0.5| を満たす最小の K。凍結値か Issue が合わなければ exit 2。結果は "
            "scripts/.cache/top_k_veto_pct_rank.json で、事前登録の追記節へ書き写す。",
        # 2026-11-11 日中枠の実測（並走なし・exit=0・K は該当なし）。見積りは 10 分だった。
        measured_min=8.5,
        parallel_sensitive=True,   # `measure:top-k-veto` と同じ理由（読み込みの途中に夜間の書き込みが入ると入力が変わる）
    ),
    # 上位層の売り側spread（#1043・親 #1040・ADR-0069 の決定 4）。売りにも拒否権を置くかの材料（参考）。
    "measure:in-layer-sell": Job(
        name="sell_in_layer",
        argv=("{python}", "-m", "scripts.sell_mu_source_bakeoff", "--in-layer",
              "--allow-full-pull", "--refresh-cache"),
        why="1 つ前の期に買いの並び（M-1 / M-2 は画面の U・M-6 は μ̂）で上位 20% だった社の中で、売りの並び"
            "（M-6・M-2・M-1 の μ̂ と −R_macro 込みの上限版）の下位 20% が層の平均を下回ったかを M-4 の共通域で"
            "測る（#1043・#1040）。同じ売りの条件で全社の売り側spread も出す（#1073）。結果は "
            "scripts/.cache/sell_in_layer.json。",
        # 2026-10-30 日中枠の実測（並走なし・exit=0・#1058 でそろえた基底と全社の比較込み）。10-28 は 8.3 分、見積りは 45分だった。
        measured_min=11.8,
        # 読み込みの途中に夜間の書き込みが入ると同じ入力にならず、層の顔ぶれそのものが変わる。
        parallel_sensitive=True,
    ),
    # 売り専用の候補 S1（下位に入る確率）を売りの μ̂（M-6）と比べる（#1152）。判定は事前登録の規則。
    "measure:sell-dedicated": Job(
        name="sell_dedicated",
        argv=("{python}", "-m", "scripts.sell_mu_source_bakeoff", "--sell-candidates",
              "--allow-full-pull", "--refresh-cache",
              "--prereg", "docs/prereg/sell-dedicated-model.md",
              "--prereg-sha", "64c424f8d44d87af2de3f003ea0cafd3be8a9e718c2ed2c5b0a87826410db21a"),
        why="当てる答えを「その月の下位 1/5 に入るか」に替えたロジスティック回帰（S1）を、M-4 の中の M-6 と同じ"
            "パネル・fold・規模の中立化で回し、M-6 の買いの並びの上位層の売り側spread と全社の売り側spread で M-6 の"
            "μ̂ と比べる（#1152）。1 候補 × 2 指標・alpha 0.025。凍結値が合わなければ exit 2。結果は "
            "scripts/.cache/sell_dedicated.json。",
        # 2026-11-10 日中枠の実測（並走なし・exit=0・判定 keep）。内訳は M-4 1 回 778 秒＋ S1 の 19 fold 13,921.8 秒。
        # 見積りは 200 分だった（--smoke の 336 秒を行数 約 29 倍で伸ばした値。実際は S1 が約 41 倍かかった）。
        measured_min=245.5,
        parallel_sensitive=True,   # 他の計測と同じ理由（読み込みの途中に夜間の書き込みが入ると入力が変わる）
    ),
    # 売り専用の候補 S2（下側 20% 点の分位回帰）を売りの μ̂（M-6）と比べる（#1158）。判定は事前登録の規則。
    "measure:sell-quantile": Job(
        name="sell_quantile",
        argv=("{python}", "-m", "scripts.sell_mu_source_bakeoff", "--sell-candidates", "--sell-set", "s2",
              "--allow-full-pull", "--refresh-cache",
              "--prereg", "docs/prereg/sell-quantile-model.md",
              "--prereg-sha", "91d540f1ca5ab31859049fe0fc52bb42c0bb7bd44e092fdf7ab4ad172b688ee7"),
        why="当てる答えを「52 週先リターンの下側 20% 点」に替えた L1+L2 の分位回帰（S2・丸めたピンボール損失を FISTA で"
            "解く）を、M-4 の中の M-6 と同じパネル・fold・規模の中立化で回し、M-6 の買いの並びの上位層の売り側spread と"
            "全社の売り側spread で M-6 のμ̂ と比べる（#1158）。1 候補 × 2 指標・alpha 0.025。凍結値が合わなければ exit 2。"
            "結果は scripts/.cache/sell_dedicated_s2.json。",
        # 2026-11-12 日中枠の実測（並走なし・exit=0・判定 adopt）。内訳は M-4 1 回 797.2 秒＋ S2 の 19 fold 995.4 秒。
        # 見積りは 160 分だった（全 α が反復の上限に当たる最悪 約 305 分の半分に置き、他のジョブと同じ日に組まれない値に
        # していた）。実際は上限に当たった α が 32.7 個/fold で、1 fold 52.4 秒は合成データの 52.9 秒とほぼ同じ。
        measured_min=30.5,
        parallel_sensitive=True,   # 他の計測と同じ理由（読み込みの途中に夜間の書き込みが入ると入力が変わる）
    ),
    # 採点の物差しの点検（#1154）。答えが配当を含まない影響と、52 週以内の上場廃止で答えが消える影響を測る。
    "measure:label-audit": Job(
        name="label_audit",
        argv=("{python}", "-m", "scripts.measure_label_audit",
              "--allow-full-pull", "--refresh-cache",
              "--prereg", "docs/prereg/label-audit.md",
              "--prereg-sha", "df41686fa8ee1b2e7abd503358a36cb5ffad917060878091b9db4b55164757ac"),
        why="M-4 の共通域の M-1・M-2・M-6（参考に本番の設定の M-2）の OOF 予測を変えずに、答えだけを配当込み"
            "（52 週先の終値＋年間配当）へ差し替えて採点し直し、M-6 − M-2 の判定が入れ替わるかを見る。あわせて、"
            "特徴量はそろうのに 52 週先の株価が無いので消えた行の割合（閾値 1%）と理由を数える（#1154）。"
            "凍結値が合わなければ exit 2、答えの照合が合わなければ exit 3。結果は scripts/.cache/label_audit.json。",
        # 2026-11-11 日中枠の実測（並走なし・exit=0・判定は配当 propose_switch／上場廃止 keep）。内訳は M-4 1 回 899.6 秒
        # ＋本番の設定の M-2・配当の読み込み・採点し直し。見積りは 20 分だった。
        measured_min=18.6,
        parallel_sensitive=True,   # 他の計測と同じ理由（読み込みの途中に夜間の書き込みが入ると入力が変わる）
    ),
    # 52 週以内に上場廃止した行を採点に足すと M-6 − M-2 の判定が変わるか（#1197・親 #1195・ADR-0074）。
    "measure:delisting-redesign": Job(
        name="delisting_redesign",
        argv=("{python}", "-m", "scripts.measure_delisting_redesign",
              "--allow-full-pull", "--refresh-cache",
              "--prereg", "docs/prereg/delisting-redesign.md",
              "--prereg-sha", "2cf58db2288a59038cf8d6edbc2c6e3873842ed313811bcf2987ebe66aaebc41"),
        why="M-4 の共通域の M-2・M-6 の OOF に、途中で上場廃止した行（特徴量はそろうのに 52 週先の株価が無い行）を"
            "各 fold の学習済みモデルで予測して足し、最後の終値で手仕舞った答えで採点し直して、M-6 − M-2 の判定が"
            "入れ替わるかを見る（#1197）。学習は変えない。凍結値が合わなければ exit 2、照合が合わなければ exit 3。"
            "結果は scripts/.cache/delisting_redesign.json。",
        # 実測: 2026-12-04 の 13.3 分（日中枠の外から同じ引数で直に回した・並走なし・M-4 1 回 764.1 秒を含む・exit=0・#1225）。
        # 11/13 の 11.6 分・11/17 の 12.4 分から、パネルが伸びた分だけ延びている。
        measured_min=13.3,
        parallel_sensitive=True,   # 他の計測と同じ理由（読み込みの途中に夜間の書き込みが入ると入力が変わる）
    ),
    # M-6 と本番の設定の M-2 を上位10社で公平に比べる（#1155）。12 月の探索の周回の反映後に単独で積む。
    "measure:selection-optimism": Job(
        name="selection_optimism",
        argv=("{python}", "-m", "scripts.measure_selection_optimism",
              "--allow-full-pull", "--refresh-cache",
              "--prereg", "docs/prereg/selection-optimism.md",
              "--prereg-sha", "edf170dbde03ad5e2a3bdc501651c2ca4e80cb3a5647f89da2bd151f1f582603"),
        why="本番の探索と同じ 150 候補を 1 つのパネルで回し、各 test 期で 12 か月前までに答えが出そろった期の成績だけで"
            "本番と同じ規則（決勝候補 5 件×5 種・2 段の選び方）で設定を選び直した M-2 と、本番の設定の M-2（楽観込み）を、"
            "M-6 と上位10社超過の対比較で比べる（#1155）。2 本・alpha 0.025。凍結値が合わなければ exit 2、150 件を"
            "回し切れない・本番の設定が出せなければ exit 3。結果は scripts/.cache/selection_optimism.json。",
        # 実測: 2026-12-07 の日中枠で 415.3 分（exit 0・150 件は 1 件平均約 2.3 分・和集合 13 件の種 4 巡は畳まずに完走）。
        # 見積りの 420 分から差し替えた。窓を 1 件で使い切るので 2 件目は付かない。
        measured_min=415.3,
        parallel_sensitive=True,   # 他の計測と同じ理由（読み込みの途中に夜間の書き込みが入ると入力が変わる）
    ),
    # 合算（M-6 と M-2 の上位 10 社の和集合）と M-2 単独を、時間順に選んだ M-2 の運用再現で比べる（#1380）。
    "measure:buy-lead-m2": Job(
        name="buy_lead_m2",
        argv=("{python}", "-m", "scripts.measure_buy_lead_m2",
              "--allow-full-pull", "--refresh-cache",
              "--prereg", "docs/prereg/buy-lead-m2.md",
              "--prereg-sha", "d40eade0486ea4ffa13825385d274f26d321f9211e14f62bb3fe1b02dbd87012"),
        why="12/7 の measure:selection-optimism（#1155）が各 test 期に選んだ M-2 の設定だけを回し直して時間順に選んだ M-2 を"
            "作り、合算（C）と M-2 単独（B）を開始月をずらした 3 経路の OOF 運用再現（売りは S2）で比べる（#1380）。"
            "経路 +0 か月で 12/7 の期別の上位10社超過と照合する。凍結値・12/7 の記録が合わない・照合が通らなければ exit 2、"
            "経路を回せなければ exit 3。結果は scripts/.cache/buy_lead_m2.json。",
        # 実測: 2026-12-09 の日中枠で 119.3 分（exit 2・照合が通らず判定しなかった・M-4 3 経路 各約 12.7 分を含む・
        # #1380・ADR-0082）。見積りの 130 分から差し替えた。
        measured_min=119.3,
        parallel_sensitive=True,   # 他の計測と同じ理由（読み込みの途中に夜間の書き込みが入ると入力が変わる）
    ),
    # M-6・M-2 が、割安の 3 指標の順位を足すだけの並べ方（単純な基準線）を上回るかを測る（#1417・ADR-0083）。
    "measure:simple-baseline": Job(
        name="simple_baseline",
        argv=("{python}", "-m", "scripts.simple_baseline_gate",
              "--allow-full-pull", "--refresh-cache",
              "--prereg", "docs/prereg/simple-baseline.md",
              "--prereg-sha", "e90e1c174dc6315264bc673ea210f471d97bbf61717ff656453f18e6f8fcf5a4"),
        why="配当利回り・PBR・益利回りの順位の平均だけで並べた単純な基準線と、M-6・時間順に選んだ M-2（12/7 の "
            "measure:selection-optimism が選んだ設定を回し直す）を、同じ社・同じ期の rank-IC（EWC 検定・片側 0.10・"
            "ADR-0084）と上位10社超過で比べる（#1417）。参考に 3 経路の運用再現も出す。本番の買い方は変えない。凍結値・"
            "12/7 の記録が合わない・照合が通らなければ exit 2、経路や設定を回せなければ exit 3。"
            "結果は scripts/.cache/simple_baseline.json。",
        # 実測: 2026-12-13 の夜に 120.0 分（exit 0・判定 none_confirmed・#1417・ADR-0087）。見積りも 120 分だった。
        measured_min=120.0,
        parallel_sensitive=True,   # 他の計測と同じ理由（読み込みの途中に夜間の書き込みが入ると入力が変わる）
    ),
    # 「今も買い候補の社は売らない」2 案を、今の売りの規則（保有全体の S2 の下位 1/5）と運用再現で比べる（#1419）。
    "measure:sell-rule": Job(
        name="sell_rule",
        argv=("{python}", "-m", "scripts.sell_rule_gate",
              "--allow-full-pull", "--refresh-cache",
              "--prereg", "docs/prereg/sell-scale.md",
              "--prereg-sha", "5052cbefdcb80eafb22ea0c1db40208f87b04d9e7fbab53ac965b3467a7c8d09"),
        why="買いの上位 10 社ずつと売りの S2 の物差しの食い違い（買い候補の社に売却の札が付く）を、どちらかのモデルの上位 10・"
            "20 社を売らない案で減らせるか、成績を落とさずに済むかを、時間順に選んだ M-2（12/7 の measure:selection-optimism "
            "が選んだ設定を回し直す）の 3 経路の運用再現で測る（#1419）。画面も仮想運用も変えない。凍結値・12/7 の記録が"
            "合わない・照合が通らなければ exit 2、経路や設定を回せなければ exit 3。結果は scripts/.cache/sell_rule_gate.json。",
        # 実測: 2026-12-14 の未明に 116.9 分（exit 0・判定 U10・#1419）。見積りの 120 分から差し替えた。
        measured_min=116.9,
        parallel_sensitive=True,   # 他の計測と同じ理由（読み込みの途中に夜間の書き込みが入ると入力が変わる）
    ),
    # 本番予測の月次の写しを写した後の答えで採点する（#1157）。13 週の中間点検は 2027-01-25 以降、52 週は毎年 10 月下旬。
    "measure:live-oos": Job(
        name="live_oos",
        argv=("{python}", "-m", "scripts.measure_live_oos",
              "--prereg", "docs/prereg/live-oos.md",
              "--prereg-sha", "ef83a01bdb8d72110a82f3d5d20e13c52a8ba909cbf2f8690217728ed1d1ba9c"),
        why="prediction_snapshots の写しを、写した日以前の最後の週次足を起点にした 52 週（13 週）先の答えで採点し、"
            "M-6 と M-2（写した時点の本番の設定）の上位10社超過を対にして比べる（#1157）。判定は写した日が 2027-01-01 以降の"
            "共通の成熟した写しの最初の 36 本だけ（#1360）・alpha 0.05・EWC 検定（成分 2・ADR-0084）。DB へは書かない。凍結値が合わなければ exit 2、写しか"
            "週次株価が空なら exit 3。結果は scripts/.cache/live_oos.json。",
        # 見積り: 写しの読み込み（月約 1.6 万行）と週次株価（キャッシュ経由）＋採点 4 版。学習は無い。
        # **次の実走で差し替える。**
        measured_min=5.0,
        parallel_sensitive=True,   # 他の計測と同じ理由（読み込みの途中に夜間の書き込みが入ると入力が変わる）
    ),
    # 買いの 2 本（M-6・M-2）を単純な基準線と年 1 回比べる点検（#1430・ADR-0086）。積むのは毎年 12 月（最初は 2028-12）。
    "measure:incumbent-check": Job(
        name="incumbent_check",
        argv=("{python}", "-m", "scripts.incumbent_check",
              "--prereg", "docs/prereg/incumbent-check.md",
              "--prereg-sha", "45285db7c30b4929304cda30ec81c22ccfa9fc9ecd93b27a4c68352a5fca4a3f"),
        why="prediction_snapshots の写しを 52 週先の答えで採点し、M-6・M-2 が単純な基準線（写しの源 simple_baseline）を"
            "2 年続けて下回っていないかを点検する（#1430・ADR-0086）。12 月の写しの答えが出そろった年だけを判定し、"
            "点検の記録へ足す行を出す。DB へも文書へも書かない。凍結値が合わなければ exit 2、写しか週次株価が空なら "
            "exit 3。結果は scripts/.cache/incumbent_check.json。",
        # 見積り: measure:live-oos と同じ読み込み（写しの全行と週次株価）で、採点は 1 版だけ。**次の実走で差し替える。**
        measured_min=5.0,
        parallel_sensitive=True,   # 他の計測と同じ理由（読み込みの途中に夜間の書き込みが入ると入力が変わる）
    ),
    # OOF 運用再現（#1045・親 #1040・ADR-0069 の参考）。判定には使わない。
    "measure:oof-replay": Job(
        name="oof_portfolio_replay",
        argv=("{python}", "-m", "scripts.oof_portfolio_replay", "--allow-full-pull", "--refresh-cache"),
        why="画面の上位 K 社を買い、保有の中の下位 k 社を売って入れ替える運用を OOF 予測だけで再現し、年率・"
            "最大下落・入替率・コスト後・全社平均と TOPIX に対する超過を出す（#1045・#1040・#1224）。過去の経路は"
            " 1 本しかないので参考。結果は scripts/.cache/oof_portfolio_replay.json。",
        # 2026-11-16 日中枠の実測（並走なし・exit=0・#1224 の TOPIX に対する超過を足した後）。M-4 は 709.9 秒。
        # 2026-10-28 は 8.2 分・2026-11-06 は 14.1 分（#1123 で M-2 の本番の設定の行を足した後）。
        measured_min=14.8,
        # 読み込みの途中に夜間の書き込みが入ると同じ入力にならず、保有の顔ぶれそのものが変わる。
        parallel_sensitive=True,
    ),
    # 同じ運用再現を開始月を 0・1・2 か月ずらした 3 本の経路で回す（#1167・親 #1156・参考）。
    "measure:oof-replay-paths": Job(
        name="oof_portfolio_replay_paths",
        argv=("{python}", "-m", "scripts.oof_portfolio_replay", "--allow-full-pull", "--refresh-cache",
              "--start-shifts", "0,1,2", "--out", "scripts/.cache/oof_portfolio_replay_paths.json"),
        why="OOF 運用再現を、M-4 の基底の最初の学習期間を 0・1・2 か月延ばして test 月の格子をずらした 3 本の経路で回し、"
            "経路の間の年率の超過のばらつき（開始月の運の大きさ）・区間の超過と入替の利得の 95%CI を出す（#1167・#1156）。"
            "同じ歴史の別の切り方で独立な標本ではない＝参考。結果は scripts/.cache/oof_portfolio_replay_paths.json。",
        # 2026-11-11 日中枠の実測（並走なし・exit=0）。M-4 は経路ごとに 706.7・773.2・784.5 秒。見積りは 45 分だった。
        measured_min=45.4,
        parallel_sensitive=True,   # `measure:oof-replay` と同じ理由
    ),
    # 3 経路の運用再現で、買いのスコアの同点（全社同じ値の期・上位 K 社の境目をまたぐ同点）を数える（#1259・参考）。
    # 2026-11-17 に、同点を社の順で割るため予測が全社同じ値の期はコードの小さい社をそのまま買うと分かった。
    # どのモデル・経路・期で起きるかを洗い出す（11/18 の結果で規則を ADR-0077 のハッシュの順に決めた）。売りは既定（M-6 の μ̂）で S2 は回さない。
    "measure:oof-replay-ties": Job(
        name="oof_portfolio_replay_ties",
        argv=("{python}", "-m", "scripts.oof_portfolio_replay", "--allow-full-pull", "--refresh-cache",
              "--start-shifts", "0,1,2", "--tie-report", "--out", "scripts/.cache/oof_portfolio_replay_ties.json"),
        why="OOF 運用再現を 3 経路で回し、買いのスコアが全社同じ値の期と、上位 K 社の境目をまたぐ同点がある期を、モデル・"
            "経路ごとに数える（#1259・参考）。同点は (期, 社) のハッシュの順で割る（ADR-0077）。結果は"
            " scripts/.cache/oof_portfolio_replay_ties.json。",
        # 実測: 2026-11-18 の日中枠で 42.9 分（exit=0）。
        measured_min=42.9,
        parallel_sensitive=True,   # `measure:oof-replay` と同じ理由
    ),
    # 同じ運用再現を売買代金の帯ごとのコスト付きで 1 回回す（#1224・参考）。2026-11-11 の「回さない」（ADR-0069）を
    # ユーザー判断で覆した（2026-11-14）。目的はコスト後の年率より、保有が売買代金の小さい帯へ寄っているかの内訳。
    "measure:oof-replay-bands": Job(
        name="oof_portfolio_replay_bands",
        argv=("{python}", "-m", "scripts.oof_portfolio_replay", "--allow-full-pull", "--refresh-cache",
              "--cost-bands-bps", "30,15,8", "--out", "scripts/.cache/oof_portfolio_replay_bands.json"),
        why="OOF 運用再現を、各期の直近 52 週の売買代金の三分位ごとの片道コスト（小さい帯から 30・15・8bp＝想定で実測では"
            "ない）付きで回し、保有の延べ数が各帯に何割入っていたかと、帯ごとの「区間リターン − 全社平均」の平均を出す"
            "（#1224）。超過が売買の薄い社に寄っているかを見る参考で、判定には使わない（ADR-0069 の決定 5）。帯の引数は"
            "既定のキーを変えないので、`measure:oof-replay` の結果と共通のキーが一致する。結果は"
            " scripts/.cache/oof_portfolio_replay_bands.json。",
        # 2026-11-16 日中枠の実測（並走なし・exit=0・`measure:oof-replay` の直後）。M-4 は 699.9 秒。見積りは 16.0 分だった。
        measured_min=14.5,
        parallel_sensitive=True,   # `measure:oof-replay` と同じ理由
    ),
    # 買い方の規則の計測（#1227・事前登録 docs/prereg/portfolio-construction.md・道具は #1223・#1238）。**積むのは #1227**。
    # 凍結値は文書の追記節と同じ（tests が照合する）。合わなければ道具が重い計算の前に exit 2。
    "measure:oof-replay-portfolio": Job(
        name="oof_portfolio_replay_portfolio",
        argv=("{python}", "-m", "scripts.oof_portfolio_replay", "--allow-full-pull", "--refresh-cache",
              "--portfolio", "--start-shifts", "0,1,2", "--sell-source", "s2_quantile_low",
              "--prereg", "docs/prereg/portfolio-construction.md",
              "--prereg-sha", "e21ab3584f12be989c75d9cead9e7919b162deb76dd4da9b1c01b010bdd48000",
              "--out", "scripts/.cache/oof_portfolio_replay_portfolio.json"),
        why="事前登録した 7 つの保有の組み方（M-6 と M-2* の上位 10 社ずつの合算・業種の上限 4／3 社・単独）を、売りの並びを"
            "本番と同じ S2 にした OOF 運用再現で 3 経路回し、事前登録 §4 の判定（業種の上限・M-6 単独を採るか、今のままか）を"
            "機械的に出す（#1227）。参考で、決めるのは保有の組み方だけ（ADR-0069）。結果は"
            " scripts/.cache/oof_portfolio_replay_portfolio.json。",
        # 実測: 2026-11-19 の日中枠 95.5 分（3 経路の M-4 と M-2*・S2 の 19 fold × 3・exit 0）。11/17 の 96.6 分から差し替えた。
        measured_min=95.5,
        parallel_sensitive=True,   # `measure:oof-replay` と同じ理由
    ),
    # **積むのは人**（親 #1333）。控えの CSV は #1331 の取り直しの前に書き出した 1 本だけで作り直せない——無ければ
    # DB を読む前に exit 3（重い計算の前に `--inputs-only` で確かめられる）。
    "measure:stale-macro-impact": Job(
        name="measure_stale_macro_impact",
        argv=("{python}", "-m", "scripts.measure_stale_macro_impact",
              "--before", "scripts/.cache/macro_fred_before_1331_20261129.csv",
              "--months", "2026-08,2026-09,2026-10,2026-11"),
        why="FRED が 2026-07 末で止まっていた入力（控えの CSV）と今の入力で、各月末の M-6 の上位10社がどれだけ"
            "入れ替わっていたかを測る（#1334・親 #1333・発端 #1331）。M-6 は線形でマクロが全社共通の定数として"
            "入るので順位はほぼ動かない見込み（動くのは過去の値の改定による係数と、最終週の日付が違う社）。"
            "本番の表へは書かない。結果は scripts/.cache/stale_macro_impact_macro_enet_<日付>.json。",
        # 実測: 2026-12-04 の日中枠 73.1 分（4 か月 × 2 条件＋対照 1 回＝ 9 回・exit 0）。見積りの 45 分から差し替えた。
        measured_min=73.1,
        # 他の計測と同じ理由: 読み込みの途中に夜間の書き込みが入ると、2 つの条件が同じ入力にならない
        parallel_sensitive=True,
    ),
    # M-2 の版（#1338・積むのは親 #1333）。本番の設定（探索の 1 位・plugin_tuned_params）で回し、無ければ既定へ
    # 倒れずに exit 3。M-6 と別の仕事にする＝所要を別々に差し替えられ、片方の失敗がもう片方を巻き込まない。
    "measure:stale-macro-impact-m2": Job(
        name="measure_stale_macro_impact_m2",
        argv=("{python}", "-m", "scripts.measure_stale_macro_impact", "--model", "macro_gbdt",
              "--before", "scripts/.cache/macro_fred_before_1331_20261129.csv",
              "--months", "2026-08,2026-09,2026-10,2026-11"),
        why="`measure:stale-macro-impact` の M-2 版（#1338・親 #1333）。本番で実際に買っているのは M-2 で、木のモデル"
            "なのでマクロと財務の組み合わせで枝が分かれ、古いマクロで順位が動きうる。本番の設定（探索の 1 位）で回し、"
            "無ければ止める。本番の表へは書かない。結果は scripts/.cache/stale_macro_impact_macro_gbdt_<日付>.json。",
        # 実測: 2026-12-04 の日中枠 48.7 分（9 回・本番の設定 tuned_at=2026-11-05・exit 0）。見積りの 60 分から差し替えた。
        measured_min=48.7,
        parallel_sensitive=True,   # `measure:stale-macro-impact` と同じ理由
    ),
    # 9/18 の列数上限の本測定で「上限が財務の列を締め出している」は否定された（上限 40 でも財務は
    # 2列）。残った見立ては「M-1 の目的変数は素の52週先リターンなので、BIC（二乗誤差）は相場全体の
    # 変動を説明するマクロ列を選ぶ。評価は月内の順位」＝学習と評価のずれ（ADR-0050 の 9/18 追記）。
    # 当初は `gate:macro` の結果を見てから足すとしていたが、どちらの結果でも意味を持つ測定なので
    # 前倒しした（ADR-0050 の 9/19 追記）。
    "gate:demean": Job(
        name="gate_demean",
        argv=("{python}", "-m", "scripts.momentum_gate", "--demean-target",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="M-1 の目的変数から月ごとの全銘柄平均を引いた条件（demean）と素の条件（raw・本番）を"
            "共通 (ym,ec) 域で比べる（#615）。**選ばれた列の構成がマクロ主効果から離れ、rank-IC が"
            "上がるか**を見る。変換は BIC 選択の前に掛かり、届かなければ非0で止まる。",
        # 2026-09-20 の実測（日曜に前倒しで消化・並走なし）。見積り 7.0 から差し替えた。
        measured_min=8.1,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),

    # ── リスク軸（#709・ADR-0050 の 2026-09-21 追記）─────────────────────────
    # ここまでの gate は**すべて μ̂ の順位だけ**を測ってきたが、M-1 が画面へ出すのは
    # `U = μ − λR` の並びで、R は測定の外にあった。#615 でマクロは μ 側では月内の順位を
    # 動かせないと確定した——その機構（月末の週の値は同じ月の全銘柄でほぼ同一）は
    # **リスク軸には当たらない**（`r_macro` の β は per-stock）。
    #
    # 3条件（mu_only / r2 / r_macro）は `Cond` が同一なので、パネルと CV は1回しか回らない
    # ＝所要は `gate:demean` の2条件ぶんとほぼ同じで、増えるのは R の算出と変換だけ。
    #
    # **R は画面と同じ生の値に掛ける**（`--risk-scale raw`・#815・ADR-0050 の 2026-10-07 追記）。
    # 9/21 の形（z-score）は走る前に置き換えた——z の λ=1.0 は画面の λ≈4.6（R2）〜7.9（R_macro）に
    # 当たり、画面の既定の並びを測らない。`--lambdas` は付けない＝λ は画面プラグインの既定から導出し、
    # 書き写さない（既定を変えたら黙って古い λ を測る形を作らない）。パネルも画面と同じ構成で作る
    # （`use_macro` は画面の既定から導出＝M-1 は OFF。10/07 の1回目はマクロ込みで測っていた・#815）。
    "gate:risk-axis": Job(
        name="gate_risk_axis",
        # #1040（2026-10-29）で M-1 の既定 λ が 0 になり、λ を既定から導くと 0 に解決されて止まる（`mu_only` と
        # 同一の並びになる）。M-6 のジョブと同じく λ=1.0 を明示し、分母は画面の既定の並び（`mu_only`）になる。
        argv=("{python}", "-m", "scripts.momentum_gate", "--risk-axis", "--lambdas", "1.0", "--risk-scale", "raw",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="M-1 の U = μ − λR の並び（λ=1.0 × R2・R_macro）を、画面の既定の並び（μ̂ だけ＝mu_only・#1040 で"
            "既定を λ=0 にした）と同一パネル・同一 CV で比べる（#709・#815）。R は画面と同じ"
            "生の値・3条件・4検定・α 0.0125。**r_macro は時点不変の 2026年スナップショット＝"
            "未来情報を含む上限**なので、負ければ採用しないと結論でき、勝っても既定を変える根拠にはならない。",
        # 2026-10-07 の実測（早朝に -Now -Force で消化・並走なし）。見積り 15.0 から差し替えた。
        # 画面と同じマクロ無しのパネル（BIC 選択3列）で CV は 10.2秒。1回目のマクロ込み（20列）は 5.1分だった。
        measured_min=1.9,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # M-6 の U の並び（#808）。M-6 の本番 λ は 0（#807）なので分母は `mu_only` で、M-1（r2）と
    # 分母が違う＝同じ run に入れられない。λ は画面のスライダーと同じ値を明示し、R は画面と同じ
    # 生の値に掛ける（`--risk-scale raw`）。7条件・12検定でも `Cond` は1つなので CV は1回。
    "gate:risk-axis-m6": Job(
        name="gate_risk_axis_m6",
        argv=("{python}", "-m", "scripts.momentum_gate", "--risk-axis",
              "--models", "elasticnet", "--lambdas", "0.1,0.3,1.0", "--risk-scale", "raw",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="M-6 の U = μ̂ − λR の並び（画面の λ>0）が μ̂ だけの並び（mu_only・本番＝分母）に"
            "劣後しないかを測る（#808）。λ=0.1/0.3/1.0 × r2/r_macro の6条件・12検定。"
            "**r_macro は時点不変の 2026年スナップショット＝未来情報を含む上限**。",
        # 2026-10-05 の実測（日曜深夜に -Now -Force で消化・並走なし）。見積り 15.0 から差し替えた。
        # CV は `Cond` が1つなので1回（158.8秒）で、7条件ぶんの R と変換はほぼ時間を食わない。
        measured_min=6.6,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # M-2 の画面の既定の並び（#814）。当時の M-2 の本番は λ=1.0 × R_macro で、M-6 が上で有意に
    # 劣後した形そのもの。分母は `risk_base_cond` が M-2 の既定から導出する＝M-1（r2）とも
    # M-6（mu_only）とも違うので単独で回す（ADR-0050 の 2026-10-05・その2 追記）。
    # **分母は既定に追随する**: #814 の run は `r_macro@1.0` だったが、#816 で横軸の既定を R2 へ
    # 変えたので、#1112 より前は分母が `r2@1.0` だった。#1112（2026-11-06）で M-2 の既定 λ を 0 にしたので、
    # いま回すと分母は M-6 と同じ `mu_only` になる（λ は明示済み＝0 に解決されて止まることはない）。
    "gate:risk-axis-m2": Job(
        name="gate_risk_axis_m2",
        argv=("{python}", "-m", "scripts.momentum_gate", "--risk-axis",
              "--models", "xgb_m2", "--lambdas", "0.1,0.3,1.0", "--risk-scale", "raw",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="M-2 の画面の既定の並び（分母・U = μ̂ − λR）を、μ̂ だけの並び（mu_only）と"
            "他の λ・横軸と比べる（#814）。λ=0.1/0.3/1.0 × r2/r_macro の7条件・12検定。"
            "**r_macro は時点不変の 2026年スナップショット＝未来情報を含む上限**。",
        # 2026-10-06 の実測（平日の日中枠 8:00・並走なし）。見積り 7.0 から差し替えた。
        # XGBoost の CV は ElasticNet より速く、`--refresh-cache` 込みでも M-6 の半分以下で済んだ。
        # #955 で M-2 を 5 個の種で回すようにした後の実測（2026-10-16 の日中枠・並走なし）。見積り 8.3 から差し替えた。
        measured_min=8.0,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # M-2 の既定の横軸を決める（#816）。上の run で R2@1.0 は既定（R_macro@1.0）に有意に勝ったが、
    # μ̂ だけの並びとは比べていない。分母を `--risk-base mu_only` で上書きして、候補 r2@1.0 が
    # μ̂ だけに有意に負けないかを測る（ADR-0050 の 2026-10-06 追記）。λ=1.0 だけ＝3条件・4検定。
    "gate:risk-axis-m2-mu": Job(
        name="gate_risk_axis_m2_mu",
        argv=("{python}", "-m", "scripts.momentum_gate", "--risk-axis",
              "--models", "xgb_m2", "--lambdas", "1.0", "--risk-scale", "raw",
              "--risk-base", "mu_only",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="M-2 の既定の横軸の候補 r2@1.0 が、μ̂ だけの並び（mu_only・分母に上書き）に有意に"
            "劣後しないかを測る（#816）。mu_only / r2@1.0 / r_macro@1.0 の3条件・4検定・α 0.0125。",
        # 2026-10-06 の実測（夜に -Now -Force で消化・並走なし）。見積り 2.7 から差し替えた。
        # #955 で M-2 を 5 個の種で回すようにした後の実測（2026-10-16 の日中枠・並走なし）。見積り 8.2 から差し替えた。
        measured_min=7.9,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),
    # M-6 のマクロ特徴量の有無（#809・ADR-0050 の 2026-10-06・その2 追記）。M-6 は交互作用を持たず、
    # マクロ値（同じ月なら全社で同じ値）は月内の順位を直接は動かせない——M-1 で #615 が確かめた機構。
    # ADR-0021 の昇格はマクロ込みの構成でしか測っていない。分母は M-6 の本番の構成（`macro`）で、
    # M-1（`nomacro`）と違う＝`gate:macro` と同じ run に入れられないので単独で回す。
    "gate:macro-m6": Job(
        name="gate_macro_m6",
        argv=("{python}", "-m", "scripts.momentum_gate", "--macro", "--models", "elasticnet",
              "--stride", "1", "--allow-full-pull", "--refresh-cache"),
        why="M-6 のマクロ特徴量を外した条件（nomacro）を本番（macro＝分母）と共通 (ym,ec) 域で"
            "比べる（#809）。1モデル × 2指標 ＝ 2検定・α 0.025。ns なら既定は据え置き、nomacro が"
            "有意に上回れば外す候補（既定の変更は別 Issue で ADR-0021 の昇格ゲートへ）。",
        # 2026-10-06 の実測（夜に -Now -Force で消化・並走なし）。見積り 15.0 から差し替えた。
        # CV は nomacro（25列）35.0秒・macro（78列）157.4秒で、見積りは全部を macro の速さで数えていた。
        measured_min=7.8,
        parallel_sensitive=True,   # 他の gate と同じ理由（採否が CI の符号で決まる）
    ),

    # ── 最新業績の供給（#424 の子タスク1・ADR-0051）────────────────────────
    # #503 で GHA cron を止めて以降、H1 と会社予想は**どこからも収集されていない**
    # （呼び出し元が `collect-interim.yml` / `collect-disclosures.yml` の手動トリガだけ）。
    # 実測 2026-09-07: H1 は period_end MAX 2025-09-30（11.2ヶ月）・会社予想は
    # disc_date MAX 2026-04-17（4.7ヶ月）。**月次本体の空きは 67分しかなく入らない**
    # （GHA 実測 2h31m）ので、日中枠（予算445分）で回す。
    #
    # **2026-09-08 の初実走（ローカル 62.0分）は新規0件だった**——候補 9657件の内訳が
    # 既収集 5736 + Q2以外 3905 + ZIP 失敗 16 で、収穫が1件も無い。当時は「3月期の H1 は
    # 11月提出なので、それより前に積んでも取るものが無い」と読んだが**誤りだった**。真因は
    # #647 で、新様式の半期報告書は DEI の当期種別を `HY` と名乗るのに `Q2` だけを H1 と
    # みなし、3905件を捨てていた。修正後の 2026-09-16 の実走は saved=3967・failed=0 で、
    # H1 の `year=2026` は 298 → 3875行、`max(period_end)` は 2026-07-31 まで進んだ。
    # **積むのは暦（`SCHEDULE`・毎月16日以降）で、手では積まない**（#681）。
    #
    # ZIP 失敗 16件は #630 で決着した。**CSV 形式を持たない書類**（`csvFlag='0'`＝外国会社等の
    # HTML のみ提出）で、EDINET は `type=5` に HTTP 200 + JSON を返すため `BadZipFile` に化けていた。
    # 待っても現れない恒久的失敗なので候補選別の手前で外す（9/16 の実走で `CSV 無しで除外 17件`）。
    "interim": Job(
        name="collect_interim",
        argv=("{python}", "collector.py", "--interim", "--years", "2"),
        why="半期(H1)財務の差分収集（EDINET 半期報告書・旧四半期Q2）。`skip_existing=True` で"
            "収集済み doc_id は再取得しない＝冪等。`--years 2` は 2025-10 以降の欠落を埋める幅で、"
            "GHA の既定 6 年は初回バックフィル用の値。",
        # 2026-09-16 ローカル実測（#647 修正後の初実走・3971件を取得して 3967件を保存）。
        # 9/8 の 62.0分は同じ件数を取得して捨てていた回で、所要はほぼ変わらない。
        measured_min=64.6,
        # 収集は EDINET の応答待ちが所要の大半で、CPU の取り合いは所要を延ばすだけ。
        # 取得した XBRL の中身は裏で何が動いていても同じ＝結論は変わらない。
        parallel_sensitive=False,
    ),
    "disclosures": Job(
        name="collect_disclosures",
        argv=("{python}", "collector.py", "--disclosures"),
        why="会社予想（決算短信サマリー）の差分収集（J-Quants /fins/summary）。"
            "`statement_disclosure` の最終 disc_date から今日までを日付単位で埋める。"
            "ADR-0051 の案C（サプライズ特徴量）を将来採るなら入力になる。",
        # 2026-09-07 の見積り: 最終 disc_date 2026-04-17 から 143暦日 ×
        # `JQUANTS_RATE_SLEEP`(20秒) = 47.7分が**上限**（非営業日は HTTP 400 で即返り
        # sleep も払わないので実際は短い）。60 は余裕込み。**実走で差し替える。**
        # 2026-09-08 実測 14.1分（43日・4052件）。上の見積りは最終 disc_date が
        # 4.7ヶ月前だった初回ぶんで、以後は毎回この程度に収まる。
        measured_min=14.1,
        # 積むのは暦（`SCHEDULE`・毎月16日以降）。買う前の確認（`buy_checks.py`・#1540）が画面に出す。
        # 無料プランは2年より古い日を返さないので、止めた期間はあとから埋められない（#681）。
        parallel_sensitive=False,   # interim と同じ理由（J-Quants の応答待ちが所要の大半）
    ),
    "tune:macro_dlm": Job(
        name="tune:macro_dlm",
        argv=("{python}", "hyperparameter_search.py", "--model", "macro_dlm",
              "--strategy", "grid",
              "--objective", "rank_ic", "--persist", "--persist-scores", "--seed", "0"),
        why="M-3 の探索。実測 1.04〜1.26分/件 × 294件 ＝ 306〜369分。9/1 の月次では"
            "250分の予算で 199/294 まで進んで打ち切られ、当時は完走しないと何も残らなかった"
            "（#638・ADR-0054 で締切の手前から畳んで永続化するようになった）。",
        # 2026-12-10 の日中枠（単独・294/294 完走・打ち切りなし）の END 341.9分。2026-12-01 の月次
        # （`run_monthly.py` の同じ引数のステップ）では 398.4分。
        # 分割の補正（#1357）の前の表で作った 12 月分を回し直すために積んだ（#1361・ユーザー判断 2026-12-08）。
        measured_min=341.9,
        parallel_sensitive=True,   # tune:macro_gbdt と同じ理由（順位が入れ替わると重みが変わる）
    ),

    # ── 分割補正の第2経路が学習へ与える影響の実測（#656・ADR-0055 決定7）──────
    # 係数表を bps_path=False / True で往復させ、同じ手続きで OOF rank-IC を2回測る。
    # **1プロセスで前後を回すのは、補正前の断面がもう DB に残っていないから**——補正は
    # VIEW が係数表を LEFT JOIN して当てているので、見るには作り直すしかない。
    #
    # **#659 で既定が True へ倒れたのでキューへ積んだ**（2026-09-12）。倍率を `bs_bps` の
    # 年次比ではなく翌年の `issued_shares` 比から取るようにして、公式 `AdjFactor` との
    # 一致率が 0.367 -> 0.962 になった（`corporate_actions.DEFAULT_BPS_PATH`）。
    # それまで積まなかったのは、**本番に入っていない設定の rank-IC** を 3 時間かけて
    # 測ることになるからである。
    "oof:split-bias": Job(
        name="oof_split_bias",
        argv=("{python}", "-m", "scripts.measure_split_bias_oof",
              "--models", "macro_gbdt,macro_enet"),
        why="第2経路（#656）を入れる前後の OOF rank-IC。M-1 は strict（macro_nan_ok=False）で"
            "パネルを M-2/M-6 と共有できず同一共通域の比較が成立しないため対象外"
            "（ADR-0045/ADR-0050 と同じ制約）。**差の符号は採否の条件にしない**"
            "（ADR-0055 決定7。歪みは未来情報のリークでありうるので補正で下がるのが正しい）。",
        # 2026-09-17 日中枠の実測（並走なし）。見積りの 180分は「上流の walk-forward 学習を
        # 2回払う」と置いた値だったが、モデル比較は1回あたり約4分（`[before] モデル比較 完了
        # (256.7秒)` / `[after] ... (245.9秒)`）、係数表の全置換は各4秒前後で済んだ。
        measured_min=8.6,
        # 測った rank-IC そのものが成果物。この経路が並走で揺れないかは測っていないので
        # （答えが変わらないと確かめたのは小規模の macro_beta だけ・#1388）、並走させた値を根拠に読まない。
        parallel_sensitive=True,
    ),
    # 最新の通期より後の分割（#1357）の前後の OOF（#1361）。`oof:split-bias` と同じ道具の別の軸。
    "oof:split-post-period": Job(
        name="oof_split_post_period",
        argv=("{python}", "-m", "scripts.measure_split_bias_oof",
              "--axis", "post-period", "--models", "macro_gbdt,macro_enet"),
        why="#1357（最新の通期より後の分割を F に入れた）の前後で、M-6・既定の M-2・本番の設定の M-2 の OOF"
            "（rank-IC・上位10社超過）を同じ期で並べ、前と後のそれぞれで M-6 − M-2 の対比較の判定が入れ替わるかを"
            "見る（#1361・ADR-0069/0070 の判断の材料が補正前の表だった）。「後」は今の係数表のまま、「前」は"
            "post_period=False の台帳で作り直し、終わったら開始時の表へ戻して 1 行ずつ照合する（違えば exit 3）。"
            "対照が動いていなければ exit 2。結果は scripts/.cache/measure_split_post_period_oof.json。",
        # 2026-12-08 の日中枠の END（16.4分・モデル比較は「後」482.1秒・「前」492.4秒）。見積りは 20 分だった。
        measured_min=16.4,
        # 測った値そのものが成果物（並走で揺れると判断ごと誤る・#618）。読み込みの途中に夜間の書き込みが
        # 入ると入力が変わるのも、他の計測と同じ。
        parallel_sensitive=True,
    ),

    # ── 収束ゲートの余裕の規模依存（#664・ADR-0002 #612 節）────────────────────
    # #609 の3案（alpha だけ別閾値／MCSE／p95）は「銘柄数が増えると p99 の余裕が縮む」を
    # 前提にしているが、健全な run は同一規模（3,837銘柄）の2点しかなく一度も測られていない。
    # 合成パネル（DB を触らない）で銘柄数 × sampler seed を振る。**サンプリング設定は `beta` と
    # 同一**（`tests/test_run_daytime.py` が照合する）——違えば本番のゲートの話にならない。業種の層の置き方だけは
    # 2027-01 の本番と違う（`RHAT_GRID_ARGV` の注記）。
    # 1セル1プロセスで JSONL へ追記し、締切の手前で畳み、`--resume` で済んだセルを飛ばすので、
    # **終わらなければ積み直せば続きから回る**（全セル済みなら即 exit 0）。
    "bench:rhat-scale": Job(
        name="bench_rhat_scale",
        argv=RHAT_GRID_ARGV + ("--n-stock", "250", "500", "1000", "2000",
                               "--out", ".logs/bench_664_scale.jsonl"),
        why="収束ゲート（変数別 r_hat p99）の余裕が銘柄数とともに縮むかを測る（#664）。"
            "合成パネルで 250/500/1000/2000 銘柄 × seed 3つ。#609 の3案を選ぶ前提の実測。"
            "表は `python -m scripts.bench_macro_beta_report --view scale "
            "--inputs .logs/bench_664_scale.jsonl`。",
        # **実走で裏づけた＝差し替えない**（#664・ADR-0002 の #664 節・決定5）。2026-09-21 の
        # 初回は 257.7分・9/12セルで終わったが、これは締切の手前で畳んだ値＝**窓とセル境界の
        # 位置を測った値**であって仕事の所要ではない（残り3セルで約600分ある）。440 は「1回で
        # 窓を使い切る」意図の表現で、実走は 257.7分使って次のセル（約203分）が入らず停止した
        # ＝意図どおり。**締切で畳む仕事の END 時刻は所要を名乗っていない**——値はセル境界が
        # どこに落ちたかで毎回動くので、CLAUDE.md の「`measured_min` は実測へ差し替える」をここへ
        # 当てると値が仕事と無関係に彷徨い、`--peek` が窓の使用量を過小に見せる。222.5分
        # （= `JOB_BUDGET_MIN / 2`）を下回った回で差し替えると、窓を使い切る仕事に2件目が付く。
        measured_min=440.0,
        # 所要（`elapsed_sec`）も成果物の計測。並走は所要を延ばす（250 銘柄では答えは変わらなかった・#1388）。
        parallel_sensitive=True,
        runner=bc.RUNNER_WSL,      # beta と同じ理由（#1323・ADR-0080）。`.logs/bench_664_scale.jsonl` の続きも WSL で足す
    ),

    # ── macro_beta の Windows と WSL2 の差（#1323・ADR-0080 の 2026-12-02 の追記）──
    # 上の `bench:rhat-scale` を 2026-09-21 に **Windows で**回した記録のうち、合格した 250・500 銘柄 × seed 3つの
    # 6 セルを、同じ設定で WSL2 で回す。入力は合成パネル（DB を触らない）なので OS をまたいで同じ配列になる。
    # **出力先は分ける**（`--resume` の照合に OS は入らない＝同じファイルだと「済み」と見なして 1 セルも回らない）。
    # 1000・2000 銘柄は Windows でも不合格で、環境の差を読めない。判定の条件は測る前に ADR-0080 へ固定した。
    "bench:wsl-parity": Job(
        name="bench_wsl_parity",
        argv=RHAT_GRID_ARGV + ("--n-stock", "250", "500",
                               "--out", ".logs/bench_1323_wsl.jsonl"),
        why="macro_beta を WSL2 で回すと収束が悪くならないかを、Windows の記録（#664）と同じ合成パネルで測る（#1323）。"
            "表は `python -m scripts.bench_macro_beta_report --view scale --inputs <JSONL>` を Windows の "
            "`.logs/bench_664_scale.jsonl` と WSL2 の `.logs/bench_1323_wsl.jsonl` で1枚ずつ出す"
            "（**1回の --inputs に両方を渡さない**＝表は OS を区別せず混ぜる）。",
        # 2026-12-08 の WSL2 の END（71.8分）。1 セル目（250 銘柄・seed 0）は利用者の PC の操作と重なって 606.9 秒
        # （同じ歩数の他の 250 銘柄 2 セルは 391〜404 秒）＝約 3.5 分ぶん長い。Windows の同じ 6 セルは 54.0 分
        # （`.logs/daytime_20260921.log`）。済んだセルは `--resume` が飛ばすので、回し直すなら `--out` を変える。
        measured_min=71.8,
        parallel_sensitive=True,   # 所要も比べる計測。並走は所要を延ばす（#1388）
        runner=bc.RUNNER_WSL,
    ),

    # ── 同じ seed で同じ値が出るか（#1389・親 #1388）──────────────────────────────
    # `bench:wsl-parity` の 1 セル目（250 銘柄・seed 0）は利用者の PC の操作と重なった。PC の操作が MCMC の結果
    # そのものを変えるか（#618 の仮説）を、同じ設定・同じ seed を静かな枠で回し直して確かめる。seed 1 は
    # 操作の後に走ったセルで、対照（操作と重ならなかったのに値が変わるなら、原因は PC の操作ではない）。
    # **出力先は分ける**（照合キーが `bench:wsl-parity` と同じ＝同じファイルだと 1 セルも回らず成功で終わる）。
    "bench:determinism": Job(
        name="bench_determinism",
        argv=grid_argv({"--seed": ("0", "1")}) + ("--n-stock", "250",
                                                  "--out", ".logs/bench_determinism_wsl.jsonl"),
        why="同じ設定・同じ seed の合成パネルを静かな枠で回し直し、`.logs/bench_1323_wsl.jsonl` の同じ 2 セルと"
            "値が一致するかを見る（#1389・#1388。PC の操作が MCMC の結果を変えるか）。",
        # 見積り。2026-12-08 の 250 銘柄の 2 セル（seed 1・2・操作と重ならなかった回）の 6.8・7.0 分。初回の END で差し替える。
        measured_min=14.0,
        parallel_sensitive=True,   # 並走の有無そのものを確かめる仕事
        runner=bc.RUNNER_WSL,
    ),

    # ── mu_universe の混ざり（#1355・ADR-0002 の #1355 節）──────────────────────────
    # 収束ゲートで閾値に最も近いのは `alpha` ではなく `mu_universe`（12 個）。#609 の 3 案は `alpha` 向けで効かない
    # ので、計算の量を増やす 2 案を `bench:wsl-parity` と同じ 6 セルで測る。**変えるのは 1 つの旗だけ**（どちらが
    # 効いたかを分けるため）。比べる元は `.logs/bench_1323_wsl.jsonl`（回し直さない）。判定の規則は測る前に
    # ADR-0002 の #1355 節へ固定した。本番の `beta` と月次の引数は、規則を通った案が週末の本番規模の試し実行
    # も通るまで変えない。
    "bench:mix-chains4": Job(
        name="bench_mix_chains4",
        argv=grid_argv({"--chains": ("4",)}) + ("--n-stock", "250", "500",
                                                "--out", ".logs/bench_1355_chains4.jsonl"),
        why="鎖を 2 本から 4 本にすると `mu_universe` の r_hat の p99 が下がるかを、合成パネルの 6 セルで測る（#1355）。"
            "表は `python -m scripts.bench_macro_beta_report --view scale --inputs .logs/bench_1355_chains4.jsonl`。",
        # 2026-12-14 の END（並走なし）。比べる元の 6 セルは 71.8 分。6 コアを鎖 4 本で分けるので、500 銘柄の 1 セルが
        # 約 15 分から約 45 分へ延びた。判定は不合格（発散 76・ADR-0002 の #1355 節）。
        measured_min=170.2,
        parallel_sensitive=True,
        runner=bc.RUNNER_WSL,
    ),
    "bench:mix-draws1600": Job(
        name="bench_mix_draws1600",
        argv=grid_argv({"--draws": ("1600",)}) + ("--n-stock", "250", "500",
                                                  "--out", ".logs/bench_1355_draws1600.jsonl"),
        why="抽出を 800 回から 1,600 回にすると `mu_universe` の r_hat の p99 が下がるかを、合成パネルの 6 セルで測る"
            "（#1355）。表は `python -m scripts.bench_macro_beta_report --view scale "
            "--inputs .logs/bench_1355_draws1600.jsonl`。",
        # 2026-12-14 の END（日中枠・並走なし）。比べる元の 6 セルは 71.8 分。判定は合格（ADR-0002 の #1355 節）。
        measured_min=117.0,
        parallel_sensitive=True,
        runner=bc.RUNNER_WSL,
    ),

    # ── 静的プリセットの重みの walk-forward 推定（#625・#546 の前提1・ADR-0059）──
    # 推定は大小順（プリセットの性格）を保ったまま rank-IC を直接高め、embargo 12か月を
    # 空けた OOF の rank-IC を同じ月の静的重みと対にして検定する。`PRESETS` は変えない
    # （反映は #546 が補正後 α を通ったものだけ行う）。パネルは毎晩伸びるので、#546 の判断の
    # 直前に回し直す用に置く。
    "wf:preset-weights": Job(
        name="preset_weight_walkforward",
        argv=("{python}", "-m", "scripts.preset_weight_walkforward", "--json", "--weights-out"),
        why="静的4プリセットの重みを walk-forward で推定し、OOF で静的と比べる（#625・ADR-0059）。"
            "昇格の根拠は OOF の対比較だけで、最終重みを preset_ic_gate で測るのは in-sample。",
        # 2026-09-19 ローカル実測（夜間バッチ終了後・並走なし・時点再現の gap 込みのパネル構築）。
        measured_min=1.9,
        # 閉形式のモーメント・SLSQP・seed 固定のブートストラップ＝同じ入力から同じ答えが出る。
        # 裏で何が動いていても所要が延びるだけで、結論は変わらない。
        parallel_sensitive=False,
    ),

    # ── 誤った値の入った過去の財務行を書類の取り直しで上書きする（#870・#858）──────
    # #852 の parse 修正は既存の行を直さない（NULL 補完の経路は既存値を上書きしない）。対象は
    # doc_id を持つ全行（年度行＋H1 行・数万件）で、1件1〜2秒なら十数〜20時間＝1回の窓に入らない。
    # 締切の手前で畳み、app_settings の進捗から翌日に続きを回す＝**終わるまで日数ぶん積む**。
    # **積むのは人**（試運転の差分を読んでから。全件の 1 回目は 2026-10-10 に終わった・#858）。
    "refetch:financials": Job(
        name="refetch_financials",
        argv=("{python}", "-m", "scripts.refetch_financials", "--apply"),
        why="誤った値の入った過去の financial_records を、doc_id から書類を取り直して上書きする"
            "（#870・#858）。既定の試運転ではなく --apply で書く。進捗は app_settings に残り、"
            "次の実行は続きから始まる。",
        # 見積り（未実測）。**窓を使い切る仕事なので END の分数で差し替えない**——締切で畳む回の
        # END は「締切がどこに来たか」を測るだけで、仕事の所要を名乗っていない（bench:rhat-scale と
        # 同じ扱い・ADR-0002 の #664 節）。全件に要る日数は、実走ログの「処理 N 行・残り M 行」から
        # 見積り直す。440 は 2件目を付けない値（`JOB_BUDGET_MIN / 2` を超える）でもある。
        measured_min=440.0,
        # 書く値は EDINET の書類だけで決まる＝裏で何が動いていても同じ。所要の大半は応答待ち。
        parallel_sensitive=False,
    ),

    # ── M-7 時系列 Transformer（比較用・#1317・ADR-0079）──────────────────────────
    # **定期の作り直しは月次バッチ**（`run_monthly.M7_STEP`・毎月1日・WSL2・#1342）。ここは人が手で作り直すときに
    # 積む経路で、暦（`SCHEDULE`）には置かない（並走に敏感な仕事は暦に置かない・ADR-0056）。月次の予算は
    # 下の `measured_min` との余裕を `tests/test_run_monthly.py` が照合し、引数の一致は `tests/test_run_daytime.py` が縛る。
    "model:macro_transformer": Job(
        name="model_macro_transformer",
        argv=("{python}", "-m", "scripts.refresh_producer", "--model", "macro_transformer"),
        why="M-7 を既定の設定で回し、分析画面の保存済み μ̂（macro_transformer_scores）を作り直す（#1317）。"
            "比較用で、朝の推奨・売り判定には使わない。保存は nightly_scores.VERIFIERS で確かめる。",
        # 実測: 2026-12-04 の 18.3 分（-Now -Force で日中枠の外から起動・WSL2・並走なし・exit 0）。見積りの 240 分から差し替えた。
        measured_min=18.3,
        # 学習は数値のわずかな揺れで μ̂ の順位が入れ替わりうる（所要ではなく保存する値が変わる）
        parallel_sensitive=True,
        # Windows では jaxlib が SAC に止められ続けた（2026-11-23〜）ので WSL2 で回す（#1316・ADR-0080）。
        # 実データの結果がまだ無い＝Linux へ移しても比べる相手が変わらない。
        runner=bc.RUNNER_WSL,
    ),
    # M-1〜M-7 の成績表（#1581・ADR-0092）。**#1573 の決着の後に、1 回だけ、単独で積む**（docs/prereg/model-scoreboard.md §5）。
    "measure:model-scoreboard": Job(
        name="model_scoreboard",
        argv=("{python}", "-m", "scripts.model_scoreboard",
              "--allow-full-pull", "--refresh-cache",
              "--prereg", "docs/prereg/model-scoreboard.md",
              "--prereg-sha", "a8e86993e9207f8dac00f90d2b68d6c84f758ff7b4a6cbbd45cc24e4435b4f32"),
        why="M-1・M-4・M-5（学習の止め方を直した版）・M-7 を、単純な基準線・M-6 と同じ社・同じ期の rank-IC と上位10社超過で"
            "並べ、復帰の審査へ進めてよいモデルがあるかを見る（#1581・ADR-0092）。モデルの状態も買い方も変えない。凍結値が"
            "合わなければ exit 2、モデルの失敗・期や行の欠けは exit 3（判定しない）。結果は scripts/.cache/model_scoreboard.json。",
        # 見積り（未実走）: M-4 が約 12 分・M-7 が約 15 分（2026-11-30 の実測）、M-2 2 本と M-5 2 本は未測定。余裕を見て 90 分。
        measured_min=90.0,
        parallel_sensitive=True,   # 他の計測と同じ理由（数値の揺れが判定そのものを変える）
        runner=bc.RUNNER_WSL,      # M-7 が jax を使う（#1316・ADR-0080）
    ),
    # 事前登録の計測（#1316）。**単独で積む**。凍結値は docs/prereg/m7-transformer.md の追記節と同じ（テストが照合）。
    "measure:m7-transformer": Job(
        name="m7_transformer",
        argv=("{python}", "-m", "scripts.measure_transformer",
              "--prereg", "docs/prereg/m7-transformer.md",
              "--prereg-sha", "66585b6dbaf653242995e0c79b19fb136d4b8ae981cb49538eca2b3ce831a421"),
        why="M-7 を M-6・M-2（スキーマ既定）と同じパネル・同じ fold で比べ（run_comparison の significance_matrix・"
            "3 組 Bonferroni）、系列なしの M-7 との差で値動きの系列の上乗せを測る（#1316）。凍結値が合わなければ exit 2、"
            "モデルの失敗や期数・行数の食い違いは exit 3（判定しない）。結果は scripts/.cache/m7_transformer.json。",
        # 実測 55.3 分（2026-11-30・WSL2・`END m7_transformer: exit=0 (55.3分)`）。内訳は比較 21.4 分・
        # 系列なし 1.9 分・種 43 の M-7 14.9 分・種 44 の M-7 16.8 分（m7_transformer.json の timings）。
        # 見積りは 330 分だった（M-7 1 回を 35〜100 分と置いていた）。
        measured_min=55.3,
        parallel_sensitive=True,   # 他の計測と同じ理由（数値の揺れが判定そのものを変える）
        runner=bc.RUNNER_WSL,      # model:macro_transformer と同じ理由（#1316・ADR-0080）
    ),
    # WSL の経路そのものの確認（#1316・ADR-0080）。日中枠はセッション0（S4U）で走るので、対話の画面から WSL が
    # 動いても、タスクから動くとは限らない。WSL や venv を作り直した後に、これだけを積んで `-Now` で叩く。
    "check:wsl": Job(
        name="check_wsl",
        argv=("{python}", "-m", "scripts.check_heavy_imports", "--pins", WSL_PINS),
        why="WSL2 の venv で重い依存（jax / numpyro 等）が読めるか・版が固定値どおりかを、日中枠のタスク（セッション0）から確かめる"
            "（#1316）。WSL・venv を作り直した後に単独で積み、`run_daytime.ps1 -Now` で叩く。",
        # 2026-11-27 対話セッションの実測 0.2 分（deps_smoke_wsl と同じ中身）。
        measured_min=0.5,
        # import できるかを見るだけ＝裏で何が動いていても答えは変わらない（-Now を -Force なしで叩ける）。
        parallel_sensitive=False,
        runner=bc.RUNNER_WSL,
    ),
}

# 依存の確認を付けない仕事 → 理由（`exempt:` で始める・空理由は不可・#1371）。**載っていない仕事には付く**
# （Windows は `--profile gbdt`、WSL は inference ＋版の照合）。旗を仕事ごとに立てる形だと、新しい M-2 の仕事で
# 立て忘れたときに黙って確認を失う。逆に、ここへの載せ忘れで起きるのは「xgboost が止められた日に、使わない
# 仕事の日でも確認が失敗する」だけで、計算は変わらない。迷う仕事は載せない（確かめる側に倒す）。
_XGB_FREE = "exempt: M-2 / M-4 / M-6 の候補を回さない（xgboost も sklearn の候補の部品も読まない）"
DEPS_SMOKE_EXEMPT: dict[str, str] = {
    "check:wsl": "exempt: 中身が WSL の依存の確認そのもの（deps_smoke_wsl と同じ）",
    "interim": _XGB_FREE + "。半期の財務の収集（collector.py）",
    "disclosures": _XGB_FREE + "。会社予想の収集（collector.py）",
    "refetch:financials": _XGB_FREE + "。財務の取り直し（EDINET）",
    "tune:macro_dlm": _XGB_FREE + "。M-3（状態空間）の探索",
    "wf:preset-weights": _XGB_FREE + "。プリセットの重みの walk-forward（scipy.optimize）",
    "measure:de-exclusion": _XGB_FREE + "。プリセットの重みの元（factor_premia）を測る",
    "measure:index-event-a": _XGB_FREE + "。保存済みの株価と指数イベントの台帳を読むだけ",
    "measure:index-event-m": _XGB_FREE + "。momentum_gate が書いた OOF の CSV を読むだけ",
    "measure:index-event-b": _XGB_FREE + "。保存済みの株価と指数イベントの台帳を読むだけ",
    "measure:index-event-monitor": _XGB_FREE + "。保存済みの株価と指数イベントの台帳を読むだけ",
    "measure:index-event-monitor-add": _XGB_FREE + "。保存済みの株価と指数イベントの台帳を読むだけ",
}

# ── 窓の残りで回す探索の周回（#1114・ADR-0070 決定 4・5）────────────────────────
# キューの仕事の後ろに置く**最低優先の埋め草**。キューの仕事ではない（積まない・取り除かない・in-flight に
# 載せない）——今日測るものがあるかは周回の状態（`tuning_cycle`）が決める。固定の候補集合は
# キューの `tune:macro_gbdt` と同じ集合で、argv はそこから作る（`--n-iter` や種を書き写さない）。
# **#1118 以後、M-2 の本番の設定を自動で書く経路はここだけ**（月次の `TUNE_MATRIX` から外した・ADR-0070 決定 5）。
# 並走で結果が変わる（探索は rank-IC の大小で候補を選ぶ）ので、月次と重なる日・祝日は足さず、`--peek` の
# `sensitive` にも含める（`-Force` の無い手動キックで走らせない）。
CYCLE_MODEL = "macro_gbdt"
CYCLE_STEP = "tune_cycle:macro_gbdt"
CYCLE_ARGV = JOBS["tune:macro_gbdt"].argv + ("--cycle",)
CYCLE_WHY = ("M-2 の探索の周回（#1114・ADR-0070）。キューの仕事が終わった窓の残りで、固定の候補 150 件を"
             "「決勝候補＋次の束」ずつその日のデータで測る。回し切ったら確かめ直して本番へ 1 回だけ反映する。"
             "状態は app_settings の tuning_cycle:macro_gbdt")

SPEC = bc.BatchSpec(
    name="日中バッチ",
    log_prefix="daytime",
    key_run=KEY_LAST_RUN,
    key_success=KEY_LAST_SUCCESS,
    job_label="daytime-local",
    issue_title="[ops] ローカル日中バッチ失敗: {failed}",
    headline="ローカル日中バッチ（`scripts/run_daytime.py`）でステップが失敗した。",
    window_min=WINDOW_MIN,
    wait_max_min=WAIT_MAX_MIN,
)


# ── キュー（app_settings に JSON 配列で持つ）──────────────────────────────────

def _session():
    from database import SessionLocal
    return SessionLocal()


def read_queue(db=None) -> list[str]:
    """キューの中身。壊れた値は空として扱う（**例外にしない**＝バッチが起動不能になる）。"""
    from database import get_setting

    own = db is None
    db = db or _session()
    try:
        raw = get_setting(db, KEY_QUEUE)
    finally:
        if own:
            db.close()
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return [str(x) for x in items if isinstance(x, str)] if isinstance(items, list) else []


def write_queue(items: Sequence[str], db=None) -> None:
    from database import upsert_setting

    own = db is None
    db = db or _session()
    try:
        upsert_setting(db, KEY_QUEUE, json.dumps(list(items), ensure_ascii=False))
    finally:
        if own:
            db.close()


def enqueue(names: Sequence[str], db=None) -> list[str]:
    """末尾へ積む。**未知の名前と窓に入らない仕事はここで弾く**（走ってから気づかない）。"""
    for n in names:
        job = JOBS.get(n)
        if job is None:
            raise SystemExit(
                f"未知の仕事 {n!r}。積めるのは {sorted(JOBS)} のいずれか")
        if job.measured_min > JOB_BUDGET_MIN:
            raise SystemExit(
                f"{n!r} は実測 {job.measured_min:.0f}分で日中枠の予算 {JOB_BUDGET_MIN}分に入らない。"
                "専用タスク（夜間の窓16時間）で回すこと")
    items = read_queue(db) + list(names)
    write_queue(items, db)
    return items


def pop_queue(db=None) -> Optional[str]:
    """先頭を取り出して**取り除いてから**返す。

    **失敗しても戻さない。** 戻すと同じ計算を毎日繰り返して先へ進まなくなる——この
    バッチを作った動機がまさにそれで、失敗は Issue に残るので再試行は積み直しで行う。

    戻すのは `reclaim_inflight` が扱う**中断**（結論を出す前にプロセスごと消えた場合）だけで、
    それも1回に限る。ここでの「失敗」＝ exit≠0・品質ゲート・予算打ち切りは対象外。
    """
    items = read_queue(db)
    if not items:
        return None
    head, rest = items[0], items[1:]
    write_queue(rest, db)
    return head


# ── in-flight マーカー（#639）────────────────────────────────────────────────
#
# `pop_queue` は「失敗しても戻さない」。この判断は正しいが、**結論を出して失敗した**のと
# **結論を出す前にプロセスごと消された**のを同一視していた。前者は Issue に残るので人が
# 判断できる。後者は何も残らない——2026-09-09 に Windows Update の再起動が
# `tune:macro_dlm` を 285分（255/294件）で殺し、285分の計算とキューの1件が同時に消えた。
# `daytime_last_run` は閾値の内側だったので watchdog も起票しなかった。
#
# 2つを見分ける印がこのマーカー。pop の直後に書き、**Python が生きていれば finally で必ず
# 消える**。OS ごと消されたときだけ残るので、残っていること自体が「中断された」証拠になる。
#
# マーカーが取り戻すのは**キューの1件だけ**。285分の計算そのものは #638・ADR-0054 の
# 逐次永続化が拾う（暫定ベストのパラメータは残る。producer スコアは残らない）。

_STATE_RUNNING = "running"    # pop して実行中。残っていたら中断された
_STATE_QUEUED = "queued"      # 中断されてキューへ戻した。次に pop されるのを待っている


def read_inflight(db=None) -> Optional[dict]:
    """マーカーの中身。**壊れた値は無いものとして扱う**（`read_queue` と同じ方針）。

    ここで例外にすると、値が1つ壊れただけでバッチが起動不能になる——「走らなかったことを
    検知する」ための仕組みが、それ自体を起こしてしまう。
    """
    from database import get_setting

    own = db is None
    db = db or _session()
    try:
        raw = get_setting(db, KEY_INFLIGHT)
    finally:
        if own:
            db.close()
    if not raw:
        return None
    try:
        mark = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return mark if isinstance(mark, dict) else None


def inflight_jobs(mark: Optional[dict]) -> list[str]:
    """マーカーが持つ**まだ結論を出していない**仕事の並び（#707）。

    `jobs` が無い古い形式（`{"job": "..."}`）は1件として読む——マーカーは DB に残りうるので、
    複数件へ広げた回のデプロイで前夜の中断を取り落とさない。壊れた値は無いものとして扱う。
    """
    if not mark:
        return []
    jobs = mark.get("jobs")
    if isinstance(jobs, list):
        return [j for j in jobs if isinstance(j, str)]
    job = mark.get("job")
    return [job] if isinstance(job, str) and job else []


def write_inflight(jobs: Sequence[str], state: str, requeued: int, db=None) -> None:
    from database import upsert_setting

    jobs = list(jobs)
    payload = {
        "jobs": jobs,
        # 古い読み手（`--queue` の表示・起票の文面）のために先頭も残す。
        "job": jobs[0] if jobs else "",
        "state": state,
        "requeued": int(requeued),
        "at": bc.utc_now_iso(),
        # 印を立てたプロセス。`--queue` などの見込みが「実行中」と「消えた」を分けるのに使う
        # （`inflight_alive`）。実走の回収はこれを見ない。
        "pid": os.getpid(),
    }
    own = db is None
    db = db or _session()
    try:
        upsert_setting(db, KEY_INFLIGHT, json.dumps(payload, ensure_ascii=False))
    finally:
        if own:
            db.close()


def clear_inflight(db=None) -> None:
    from database import upsert_setting

    own = db is None
    db = db or _session()
    try:
        upsert_setting(db, KEY_INFLIGHT, "")
    finally:
        if own:
            db.close()


def notify_interrupted(jobs: Sequence[str], mark: dict, run=subprocess.run) -> Optional[str]:
    """戻す上限に達した仕事を起票する。**gh が無くても落とさない**（`bc.notify` と同じ）。"""
    jobs = list(jobs)
    job = jobs[0] if jobs else "不明"
    shown = ", ".join(f"`{j}`" for j in jobs) or "`不明`"
    body = "\n".join([
        f"日中バッチが {shown} を **{MAX_REQUEUE + 1} 回続けて、結論を出す前に**失っている。",
        "",
        "| 項目 | 値 |",
        "|---|---|",
        f"| 仕事 | {shown} |",
        f"| 最後に取り出した時刻 | {mark.get('at', '不明')} |",
        f"| キューへ戻した回数 | {mark.get('requeued', 0)} |",
        "",
        "1回目の中断はキュー先頭へ自動で戻すが、2回目は戻さず捨てる（#639）。"
        "戻し続けると毎日同じ計算を繰り返して先へ進まなくなるため。",
        "",
        "### 確認すること",
        "",
        "1. `.logs/daytime_*.log` の末尾に `END` 行があるか"
        "（無ければプロセスごと消えている＝バッチの失敗ではない）",
        "2. System イベントログの Kernel-Power 109 / Windows Update の再起動",
        "3. Windows Update のアクティブ時間"
        "（`HKLM\\SOFTWARE\\Microsoft\\WindowsUpdate\\UX\\Settings`）が窓を覆っているか",
        "4. 原因が解消したら `run_daytime.ps1 -Enqueue " + ",".join(jobs) + "` で積み直す",
        "",
        "---",
        "この Issue は `scripts/run_daytime.py` による自動起票（#639）。",
    ])
    argv = ["gh", "issue", "create",
            "--title", f"[ops] 日中バッチが {job} を繰り返し失っている",
            "--body", body]
    for label in ISSUE_LABELS:
        argv += ["--label", label]
    try:
        proc = run(argv, cwd=str(bc.ROOT), capture_output=True, text=True,
                   encoding="utf-8", errors="replace")
    except OSError as e:
        return f"gh を起動できない: {e}"
    if proc.returncode != 0:
        return f"gh issue create が失敗: {(proc.stderr or '').strip()[:200]}"
    return None


@dataclass(frozen=True)
class ReclaimPlan:
    """中断の回収で**これから起きること**（#742）。`plan_reclaim` が作り、書き込まない。

    実走は `reclaim_inflight` がこれを DB へ書き、`--peek`・`--queue`・ドライランは `queue` を
    見込みとして暦へ渡すだけ——回収を見ない読み手がいると、`-Now` は敏感な仕事の回収を
    知らずに実走を起動し、人の作業中にそれを走らせる。
    """
    queue: list[str]                 # 回収を当てたあとのキュー
    changed: bool                    # キューを書き直すか
    inflight: Optional[tuple]        # None=触らない / ("clear",) / ("queued", jobs, requeued)
    notify: Optional[list[str]]      # 起票する仕事（上限到達のときだけ）
    lines: list[str]                 # ログへ書く行


def plan_reclaim(mark: Optional[dict], queue: Sequence[str]) -> ReclaimPlan:
    """前回の中断を回収したらどうなるか。**書き込まない**（#742）。

    `state` が `running` のまま残っているマーカーだけが「中断された」を意味する。
    `queued`（＝すでに戻してある）はまだ pop されていないだけなので触らない。
    """
    queue = list(queue)
    if not mark or mark.get("state") != _STATE_RUNNING:
        return ReclaimPlan(queue, False, None, None, [])

    jobs = inflight_jobs(mark)
    requeued = mark.get("requeued", 0)
    requeued = requeued if isinstance(requeued, int) else 0
    at = mark.get("at", "不明")

    # 出力に cp932 で表現できない記号を混ぜない（em dash など）。`Runner.write` は
    # print を先に呼ぶので、ここで落ちると回収そのものが走らなくなる。
    lines: list[str] = []
    gone = [j for j in jobs if j not in JOBS]
    known = [j for j in jobs if j in JOBS]
    if gone:
        lines.append(f"[inflight] 前回取り出した {', '.join(repr(g) for g in gone)} が"
                     f" JOBS に無い（定義が消えたか typo）。戻さず捨てる")
    if not known:
        return ReclaimPlan(queue, False, ("clear",), None, lines)

    label = ", ".join(known)
    if requeued >= MAX_REQUEUE:
        lines.append(f"[inflight] {label} は {MAX_REQUEUE + 1} 回続けて結論を出す前に消えた"
                     f"（最後の取り出し {at}）。戻さず捨てる。"
                     f"戻し続けると毎日同じ計算を繰り返して先へ進まないため")
        return ReclaimPlan(queue, False, ("clear",), known, lines)

    # **重複を作らない**（マーカーとキューが食い違っていたときに同じ仕事を2回走らせない）。
    # ただし取り除くのは**戻す1件につき1つまで**——`bench:rhat-scale` のように同じ名前を
    # わざと複数積む運用があり、全部消すと残りの回まで黙って消える。
    rest = list(queue)
    dropped: list[str] = []
    for j in known:
        if j in rest:
            rest.remove(j)
            dropped.append(j)
    lines.append(f"[inflight] 前回 {label} が結論を出す前に消えた（最後の取り出し {at}）。"
                 f"キュー先頭へ戻した（{requeued + 1}/{MAX_REQUEUE} 回目）")
    if dropped:
        # 黙って減らさない。同じ名前を複数積んでいた回は、ここで1つ相殺されている。
        lines.append(f"[inflight] {', '.join(dropped)} はキューにも残っていたので"
                     f"1つ相殺した（二重に走らせないため。足すなら -Enqueue）")
    return ReclaimPlan(known + rest, True, (_STATE_QUEUED, known, requeued + 1), None, lines)


def reclaim_inflight(db=None, run=subprocess.run) -> list[str]:
    """前回の中断を回収する。戻り値はログへ書く行（何も起きなければ空）。

    判断は `plan_reclaim`（`--peek`・`--queue` と共有）で、ここは書き込むだけ。
    """
    mark = read_inflight(db)
    if not mark or mark.get("state") != _STATE_RUNNING:
        return []
    plan = plan_reclaim(mark, read_queue(db))
    if plan.changed:
        write_queue(plan.queue, db)
    if plan.inflight is not None:
        if plan.inflight[0] == "clear":
            clear_inflight(db)
        else:
            _, jobs, n = plan.inflight
            write_inflight(jobs, _STATE_QUEUED, n, db)
    lines = list(plan.lines)
    if plan.notify:
        note = notify_interrupted(plan.notify, mark, run=run)
        lines.append(f"[warn] 通知できなかった: {note}" if note
                     else "[inflight] 起票した")
    return lines


def inflight_alive(mark: Optional[dict], alive: Optional[Callable[[int], Optional[bool]]] = None
                   ) -> Optional[bool]:
    """`running` の印を立てたプロセスが**今も生きているか**。見込みの表示専用。

    True=実行中 / False=消えた / None=見分けられない（`running` でない・pid の無い古い印・
    プロセス一覧が取れない）。以前は `running` の印を一律に「消えた」と読んでいたので、
    日中枠の最中に `--queue` を見ると、走っている仕事を「結論を出す前に消えている」と出した。

    **実走の回収（`reclaim_inflight`）には使わない。** pid は再利用されるので、生きていると
    誤って答えると本当に消えた仕事を戻し損ねる。実走はタスクの二重起動防止
    （`MultipleInstances IgnoreNew`）で前の回と重ならないので、印が `running` なら消えたと決めてよい。
    """
    if not mark or mark.get("state") != _STATE_RUNNING:
        return None
    pid = mark.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    if alive is None:
        import sysmem
        alive = sysmem.process_alive
    return alive(pid)


def preview_queue(db=None) -> list[str]:
    """次の実走が回収を当てたあとのキュー（**書き込まない**・#742）。

    `--peek`・`--queue`・ドライランはこれを暦へ渡す＝見せる並びと実走の並びがずれない。
    **印を立てた回がまだ走っていれば回収を当てない**——その回は終われば印ごと消すので、
    次の実走は戻さない。当てると、走っている仕事を今日もう一度取り出すように見せる。
    """
    mark = read_inflight(db)
    queue = read_queue(db)
    if inflight_alive(mark):
        return queue
    return plan_reclaim(mark, queue).queue


def carried_requeue(job: str, db=None) -> int:
    """`job` がキューへ戻された仕事なら、その回数。無関係なら 0。

    回数を引き継がないと `MAX_REQUEUE` が数えられず、戻すたびに 0 から数え直して
    無限に戻り続ける。複数件を戻した回は**先頭が一致するか**で見る——戻した並びは
    そのままキュー先頭へ入るので、次の実走でも先頭に来る。
    """
    mark = read_inflight(db)
    if not mark or mark.get("state") != _STATE_QUEUED:
        return 0
    if inflight_jobs(mark)[:1] != [job]:
        return 0
    n = mark.get("requeued", 0)
    return n if isinstance(n, int) else 0


# ── 暦（#681・ADR-0056）──────────────────────────────────────────────────────
#
# 日付で決まる仕事を積む側と、月次系バッチと重なる日に重い計算を出さない側の2つ。
# どちらも「今日」を引数に取る純関数を芯にして、実走・ドライラン・`--peek`・`--queue` が
# 同じ判断を共有する（見せる計画と実際に走る1件がずれない）。

KEY_SCHEDULE = "daytime_schedule"   # {job: "YYYY-MM"}＝その月の暦を処理済みか

# 月をまたいだ間隔の上限（31日）に足す余裕。**先頭へ積んでも当日に走るとは限らない**:
#   - 平日トリガなので、day 日が土曜なら月曜まで待つ（CADENCE_H）
#   - 暦の仕事が同じ日に2つ期限を迎えると、2つめは翌営業日（+24時間）
# `batch_freshness.PRODUCERS` の閾値はこれに窓を足して導く（実測から逆算しない・ADR-0042）。
SCHEDULE_CADENCE_H = 31 * 24.0 + CADENCE_H + 24.0

MONTHLY_BATCHES = (run_monthly, run_monthly_beta)


def _utc(value: Optional[datetime]) -> Optional[datetime]:
    """DB の naive datetime を UTC とみなす（接続の TimeZone は UTC 固定・ADR-0043）。"""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _cp932(text: str) -> str:
    """ログ行を cp932 で書ける文字だけにする（`Runner.write` は print を先に呼ぶ）。"""
    return text.encode("cp932", "replace").decode("cp932")


def h1_created_at(db) -> Optional[datetime]:
    """半期（H1）の行が最後に**新しく**入った時刻。

    `updated_at` は使わない——株価の補完など既存行の更新でも進むので、収集が前進した証拠に
    ならない（JPX 業種マスタで `companies.industry` を見ないのと同じ理由・#632）。
    `'H1'` は `collector_interim.INTERIM_PERIOD_TYPE` と同じ値。あちらは import 時に `.env` を
    読むのでここからは import せず、一致はテストが照合する。
    """
    from sqlalchemy import func, select
    from database import FinancialRecord
    return _utc(db.execute(
        select(func.max(FinancialRecord.created_at))
        .where(FinancialRecord.period_type == "H1")).scalar())


def disclosure_created_at(db) -> Optional[datetime]:
    """会社予想（`statement_disclosure`）の行が最後に新しく入った時刻。

    upsert は `created_at` を上書きしない（`upsert_statement_disclosures`）ので、同じ日を
    取り直しても進まない。
    """
    from sqlalchemy import func, select
    from database import StatementDisclosure
    return _utc(db.execute(select(func.max(StatementDisclosure.created_at))).scalar())


@dataclass(frozen=True)
class Scheduled:
    """日付で決まる仕事1つ。**毎月 `day` 日以降の最初の実走で、キュー先頭へ1回だけ積む。**"""
    job: str                                            # JOBS のキー
    day: int                                            # 1〜28（2月にも必ず来る日）
    produced: Callable[[object], Optional[datetime]]    # 今月ぶんが入ったか（watchdog と共有）
    source: str                                         # produced が読む場所（起票の本文へ出す）
    why: str


SCHEDULE: tuple[Scheduled, ...] = (
    Scheduled(
        job="disclosures",
        day=16,
        produced=disclosure_created_at,
        source="max(statement_disclosure.created_at)",
        why="決算短信は期末+45日までに出て、J-Quants 無料プランは84日遅れで届く＝売買を見直す"
            "2・5・8・11月の6〜9日にそろう。その後に集めて、月末からの見直しに間に合わせる。"
            "`interim` と同じ日に置くのは、重い計算が翌日へ回る平日を増やさないため（#1548）",
    ),
    Scheduled(
        job="interim",
        day=16,
        produced=h1_created_at,
        source="max(financial_records.created_at) WHERE period_type='H1'",
        why="半期報告書の提出期限は期末+45日で、月末が期末なら各月14〜15日に集中する"
            "（3月期の H1 は 11/14）。その直後に取り込む",
    ),
)


def read_schedule_marks(db=None) -> dict[str, str]:
    """暦の処理済み印。**壊れた値は空として扱う**（`read_queue` と同じ方針）。

    空に倒すと今月ぶんをもう一度判定するだけで、成果物が入っていれば積まない。
    """
    from database import get_setting

    own = db is None
    db = db or _session()
    try:
        raw = get_setting(db, KEY_SCHEDULE)
    finally:
        if own:
            db.close()
    try:
        marks = json.loads(raw) if raw else {}
    except (ValueError, TypeError):
        return {}
    if not isinstance(marks, dict):
        return {}
    return {str(k): v for k, v in marks.items() if isinstance(v, str)}


def write_schedule_marks(marks: dict[str, str], db=None) -> None:
    from database import upsert_setting

    own = db is None
    db = db or _session()
    try:
        upsert_setting(db, KEY_SCHEDULE, json.dumps(marks, ensure_ascii=False, sort_keys=True))
    finally:
        if own:
            db.close()


def plan_schedule(queue: Sequence[str], marks: dict[str, str], today: date,
                  produced_at: Callable[[Scheduled], Optional[datetime]],
                  ) -> tuple[list[str], dict[str, str], list[str]]:
    """暦を当てたあとの (キュー, 印, ログ行)。**書き込まない**。

    `produced_at` が例外を出したら「測れない」とみなし、**積む側へ倒す**——収集は冪等なので
    余計に1回走るだけだが、積まない側へ倒すと次に気づくのは watchdog の閾値（1か月超）になる。
    """
    month = today.strftime("%Y-%m")
    marks = dict(marks)
    due: list[str] = []
    notes: list[str] = []
    for s in SCHEDULE:
        if today.day < s.day or marks.get(s.job) == month:
            continue
        marks[s.job] = month
        anchor = datetime(today.year, today.month, s.day, tzinfo=JST)
        try:
            last = produced_at(s)
        except Exception as e:      # noqa: BLE001 — 測れないことで暦ごと止めない
            last = None
            notes.append(_cp932(f"[schedule] {s.job}: 今月ぶんが入ったか測れない"
                                f"（{str(e)[:120]}）。積む側へ倒す"))
        if last is not None and last >= anchor:
            notes.append(f"[schedule] {s.job}: 今月ぶんは {last.astimezone(JST):%Y-%m-%d %H:%M} JST"
                         f" に入っている。積まない")
            continue
        due.append(s.job)
        prev = "無し" if last is None else f"{last.astimezone(JST):%Y-%m-%d} JST"
        notes.append(f"[schedule] {s.job}: 毎月{s.day}日以降の定期投入。キュー先頭へ積む（前回 {prev}）")
    items = due + [x for x in queue if x not in due] if due else list(queue)
    return items, marks, notes


def apply_schedule(today: date, db=None, write: bool = True,
                   preview_reclaim: bool = False) -> tuple[list[str], list[str]]:
    """暦を当てる。戻り値は (当てたあとのキュー, ログ行)。`write=False` は読むだけ。

    `preview_reclaim=True` は、次の実走が中断を回収したあとのキューへ暦を当てる（#742）。
    書かない読み手（`--peek`・`--queue`・ドライラン）専用——実走は回収を先に書いてから呼ぶ。
    """
    if preview_reclaim and write:
        raise ValueError("preview_reclaim は write=False と組み合わせる（見込みを書き込まない）")
    own = db is None
    db = db or _session()

    def produced_at(s: Scheduled) -> Optional[datetime]:
        try:
            return s.produced(db)
        except Exception:
            # 失敗した文の後始末をしないと、この後のキュー書き込みまで巻き込まれる。
            rollback = getattr(db, "rollback", None)
            if rollback is not None:
                rollback()
            raise

    try:
        queue = preview_queue(db) if preview_reclaim else read_queue(db)
        items, marks, notes = plan_schedule(queue, read_schedule_marks(db),
                                            today, produced_at)
        if write and notes:
            write_queue(items, db)
            write_schedule_marks(marks, db)
    finally:
        if own:
            db.close()
    return items, notes


def _minutes(hhmm: str) -> int:
    hour, minute = hhmm.split(":")
    return int(hour) * 60 + int(minute)


def monthly_overlap_days() -> frozenset[int]:
    """日中枠と時間が重なりうる月次系バッチの起動日（月の何日か）。

    **約束（起動時刻＋窓）から導き、実測の所要では判定しない。** マクロ・ベータは実測 380分で
    8:00 前に終わる月が多いが、窓は16時間あり、延びた月には重なる。
    """
    start = _minutes(TRIGGER_TIME)
    end = start + WINDOW_MIN
    days: set[int] = set()
    for mod in MONTHLY_BATCHES:
        s = _minutes(mod.TRIGGER_TIME)
        e = s + mod.WINDOW_MIN
        if s < end and start < e:
            days.add(mod.TRIGGER_DAY)
        if e > 24 * 60 and start < e - 24 * 60:     # 窓が日をまたぐ
            days.add(mod.TRIGGER_DAY + 1)
    return frozenset(days)


# ── 祝日（#684）──────────────────────────────────────────────────────────────
#
# タスクのトリガは月〜金の固定で、祝日を知らない。日中枠の前提「人が会社に居て PC を
# 触らない」はその日だけ崩れるので、月次の重なりと同じ形で並走に敏感な仕事を見送る。
#
# 国民の祝日・振替休日・国民の休日は内閣府「国民の祝日について」
# （https://www8.cao.go.jp/chosei/shukujitsu/gaiyou.html）と 2026-09-17 に照合した。
# **計算で導かない**——春分・秋分は前年2月の官報で決まり、祝日そのものも法改正で動く
# （2020・2021 年の移動）。内閣府は翌年分を毎年2月に公表するので、
# `tests/test_run_daytime.py` はその年の10月以降に翌年ぶんが無ければ落ちる（足し忘れを失敗にする）。
HOLIDAYS: dict[int, tuple[date, ...]] = {
    2026: (
        date(2026, 1, 1), date(2026, 1, 12), date(2026, 2, 11), date(2026, 2, 23),
        date(2026, 3, 20), date(2026, 4, 29), date(2026, 5, 3), date(2026, 5, 4),
        date(2026, 5, 5), date(2026, 5, 6), date(2026, 7, 20), date(2026, 8, 11),
        date(2026, 9, 21), date(2026, 9, 22), date(2026, 9, 23), date(2026, 10, 12),
        date(2026, 11, 3), date(2026, 11, 23),
    ),
    2027: (
        date(2027, 1, 1), date(2027, 1, 11), date(2027, 2, 11), date(2027, 2, 23),
        date(2027, 3, 21), date(2027, 3, 22), date(2027, 4, 29), date(2027, 5, 3),
        date(2027, 5, 4), date(2027, 5, 5), date(2027, 7, 19), date(2027, 8, 11),
        date(2027, 9, 20), date(2027, 9, 23), date(2027, 10, 11), date(2027, 11, 3),
        date(2027, 11, 23),
    ),
}

# 年末年始（祝日ではないが、人が家に居る前提は同じ）。見送る側への誤りは数日の遅れで済み、
# 見送らない側への誤りは結論を変える（#618）ので、休みの会社が多い範囲を安全側に取る。
YEAR_END_DAYS: tuple[tuple[int, int], ...] = (
    (12, 29), (12, 30), (12, 31), (1, 1), (1, 2), (1, 3))

# `-Now -Force` が書く当日限りの解除印。値は JST の日付（`YYYY-MM-DD`）。
# **効く範囲を日付で閉じる**——消し忘れても翌日には効かない。
KEY_HOLIDAY_OVERRIDE = "daytime_holiday_override"


def is_holiday(today: date) -> Optional[bool]:
    """祝日・年末年始なら True。**表が今日の年を持っていなければ None**（分からない）。"""
    table = HOLIDAYS.get(today.year)
    if table is None:
        return None
    return today in table or (today.month, today.day) in YEAR_END_DAYS


def holiday_table_note(today: date) -> Optional[str]:
    """表が今日の年を持たないときのログ行。**見送らない側へ倒す**ので、黙らせない。"""
    if is_holiday(today) is not None:
        return None
    return (f"[calendar] 祝日表（run_daytime.HOLIDAYS）が {today.year} 年を持っていない。"
            f"祝日の見送りが効かない（内閣府の一覧から足すこと）")


def read_holiday_override(today: date, db=None) -> bool:
    """今日の解除印があるか。壊れた値・別の日の値は「無い」とみなす。"""
    from database import get_setting

    own = db is None
    db = db or _session()
    try:
        raw = get_setting(db, KEY_HOLIDAY_OVERRIDE)
    finally:
        if own:
            db.close()
    return raw == today.isoformat()


def write_holiday_override(today: date, db=None) -> None:
    from database import upsert_setting

    own = db is None
    db = db or _session()
    try:
        upsert_setting(db, KEY_HOLIDAY_OVERRIDE, today.isoformat())
    finally:
        if own:
            db.close()


def blocked_by(today: date, holiday_override: bool = False) -> Optional[str]:
    """並走に敏感な仕事を今日取り出さない理由の種類（`monthly` / `holiday`）。無ければ None。

    **月次を先に見る。** 月次の重なりは人の有無と関係が無いので、解除印では外れない。
    """
    if today.day in monthly_overlap_days():
        return "monthly"
    if not holiday_override and is_holiday(today):
        return "holiday"
    return None


def _block_reason(kind: str, today: date) -> tuple[str, str]:
    """(理由, 残りをいつに回すか)。ログ行の組み立てにだけ使う。"""
    if kind == "monthly":
        return f"{today.day}日は月次系のバッチと時間が重なる", "重ならない日"
    return f"{today:%m/%d} は祝日・年末年始で人が PC を触りうる", "次の平日"


def budget_share(n: int) -> float:
    """`n` 件を1回の実走で回すときの、1件あたりの予算（分）。

    **窓の等分であって所要の按分ではない**（#707）。`Σ 予算 + deps_smoke + マージン = 窓` が
    件数によらず成り立つので、`batch_common.window_problem` の検査は今までどおり通る。

    予算は「割り当て」ではなく**打ち切りの閾値**なので、7分で終わる仕事に 148分 を渡しても
    残りが無駄になるわけではない（次の仕事はすぐ始まる）。
    """
    return JOB_BUDGET_MIN / max(n, 1)


def _eligible(key: str, blocked: bool) -> bool:
    """月次と重なる日・祝日に取り出してよい仕事か。

    未知の名前は判断材料が無いので敏感側に倒す（`--peek` と同じ方針）。
    """
    job = JOBS.get(key)
    return job is not None and not job.parallel_sensitive if blocked else True


def select_jobs(queue: Sequence[str], today: date, holiday_override: bool = False,
                ) -> tuple[list[str], Optional[str]]:
    """今日取り出す仕事の並びと、先頭以外を選んだ／何も選ばなかった理由（ログ行）。

    **先頭の1件は無条件**（`enqueue` が `measured_min <= JOB_BUDGET_MIN` を検査済み）。
    2件目以降は、足したときの等分予算に**全員が余裕込みで収まる**なら足し、収まらなければ
    そこで打ち切る（順番を飛ばして先を漁らない）。

        share(N) = JOB_BUDGET_MIN / N
        足せる条件: すべての j について  measured_min(j) * JOB_HEADROOM <= share(N)

    月次と重なる日・祝日は、**並走に敏感な仕事だけを読み飛ばして**敏感でない仕事を同じ規則で
    集める（#681・#684 の挙動を複数件へ広げたもの。残りの順番は崩さない）。

    同じ名前は1日に2回選ばない——ステップ名は `results` 辞書のキーなので、重複すると結果が
    片方に潰れる。未知の名前は**単独で**選び、`steps_for` が声を上げて失敗する形へ渡す。
    """
    if not queue:
        return [], None
    kind = blocked_by(today, holiday_override)
    blocked = kind is not None

    head: Optional[str] = next((k for k in queue if _eligible(k, blocked)), None)
    if head is None:
        reason, later = _block_reason(kind, today)      # type: ignore[arg-type]
        return [], (f"[calendar] {reason}ので、"
                    f"並走に敏感な仕事は取り出さない（キューの {len(queue)}件は{later}に回す）")

    why: Optional[str] = None
    if head != queue[0]:
        reason, _ = _block_reason(kind, today)          # type: ignore[arg-type]
        why = (f"[calendar] {reason}ので、"
               f"並走に敏感な仕事を飛ばして {head} を取り出す")

    selected = [head]
    if JOBS.get(head) is None:
        return selected, why        # 定義を失った仕事は単独で走らせて失敗させる
    for key in queue[queue.index(head) + 1:]:
        if not _eligible(key, blocked):
            continue                # 敏感な仕事だけを読み飛ばす（先頭を選んだときと同じ規則）
        job = JOBS.get(key)
        if job is None or key in selected:
            break
        trial = selected + [key]
        share = budget_share(len(trial))
        if all(JOBS[j].measured_min * JOB_HEADROOM <= share for j in trial):
            selected = trial
        else:
            break
    return selected, why


def select_job(queue: Sequence[str], today: date, holiday_override: bool = False,
               ) -> tuple[Optional[str], Optional[str]]:
    """`select_jobs` の先頭1件（既存の読み手のための薄い包み）。"""
    keys, why = select_jobs(queue, today, holiday_override)
    return (keys[0] if keys else None), why


def take(key: str, db=None) -> None:
    """`key` の最初の1件をキューから取り除く（月次と重なる日は先頭とは限らない）。

    `pop_queue` と同じく**取り除いてから走らせる**——失敗しても戻さない。
    """
    items = read_queue(db)
    if key in items:
        items.remove(key)
    write_queue(items, db)


def _today() -> date:
    """JST の今日。テストが差し替える継ぎ目。"""
    return datetime.now(JST).date()


# ── ステップ組み立て ─────────────────────────────────────────────────────────

def steps_for_many(python: str, job_keys: Sequence[str], cycle: bool = False,
                   ) -> tuple[tuple[Step, ...], dict[str, str]]:
    """今日取り出した仕事ぶんのステップ列と、`{ステップ名: 仕事のキー}` の対応（#707）。

    対応表が要るのは in-flight マーカーを縮めるため——終わったステップがどの仕事だったかを
    名前から引けないと、中断の回収が完了済みの仕事まで巻き戻す。

    `deps_smoke` は**必要な仕事が1つでもあれば先頭に1本だけ**置く（件数ぶん並べない）。
    予算は `JOB_BUDGET_MIN` の等分で、`DEPS_SMOKE_MIN` は走るかによらず窓から引いてある。
    WSL で回す仕事（`Job.runner`・#1316）が要るときは `DEPS_SMOKE_WSL` を置き、Windows の仕事と並ぶ日は
    `DEPS_SMOKE_MIN` を2本で等分する（窓から引いた枠を増やさない）。

    確認は `DEPS_SMOKE_EXEMPT` に無い仕事に**既定で付く**（#1371）。`cycle=True`（キューの後ろに探索の周回＝M-2 を
    足す日・`main` が `cycle_step` を後ろへ足す）は、キューの仕事が除外だけでも Windows の確認を置く。
    周回のステップそのものはここでは作らない（締切が起動時刻から決まるので `cycle_step` が作る）。
    """
    if not job_keys and not cycle:
        return (), {}

    share = budget_share(len(job_keys))
    steps: list[Step] = []
    owner: dict[str, str] = {}
    smoke_on = {JOBS[k].runner for k in job_keys if k in JOBS and k not in DEPS_SMOKE_EXEMPT}
    if cycle:
        smoke_on.add(bc.RUNNER_NATIVE)      # 探索の周回は M-2（Windows・xgboost）
    smoke_min = DEPS_SMOKE_MIN / len(smoke_on) if smoke_on else 0.0
    if bc.RUNNER_NATIVE in smoke_on:
        steps.append(Step(
            "deps_smoke", (python, "-m", "scripts.check_heavy_imports", "--profile", NATIVE_SMOKE_PROFILE),
            why="M-2 / M-4 / M-6 の候補が読む部品（xgboost と sklearn の子モジュール）が実際に import できるかを、"
                "学習の前に確かめる（#1371）。未評価 DLL の初回ロードをここが引き受け、Smart App Control が止めた"
                "部品はここで名指しされる（2026-12-05 に numba が止められ、M-2 の仕事が途中で落ちた）",
            budget_min=smoke_min))
    if bc.RUNNER_WSL in smoke_on:
        steps.append(Step(
            DEPS_SMOKE_WSL, bc.wsl_argv(("-m", "scripts.check_heavy_imports", "--pins", WSL_PINS)),
            why="WSL2 の venv で重い依存（jax / numpyro 等）が import できるか（#1316）と、版が固定値どおりか"
                "（#1324）を確かめる。WSL・Ubuntu・venv のどれかが無い、版がずれている・壊れていれば、学習の前にここで落ちる",
            budget_min=smoke_min, runner=bc.RUNNER_WSL))
    for key in job_keys:
        job = JOBS.get(key)
        if job is None:
            # キューに積んだ後で JOBS から消えた場合。**黙って何もしないのではなく失敗にする**。
            step = Step(f"unknown:{key}", (python, "-c", "raise SystemExit(2)"),
                        why=f"キューにある {key!r} が JOBS に無い（定義が消えたか typo）",
                        budget_min=1)
        elif job.runner == bc.RUNNER_WSL:
            # 先頭の `{python}` を Linux 側の venv の python へ差し替える（`Job.runner` の約束）。
            step = Step(job.name, bc.wsl_argv(job.argv[1:]), why=job.why, budget_min=share,
                        runner=bc.RUNNER_WSL)
        else:
            argv = tuple(python if a == "{python}" else a for a in job.argv)
            step = Step(job.name, argv, why=job.why, budget_min=share)
        steps.append(step)
        owner[step.name] = key
    return tuple(steps), owner


def read_cycle_state(db=None) -> Optional[dict]:
    """探索の周回の状態（`tuning_cycle`）。無い・壊れているときは None。"""
    from database import get_setting

    own = db is None
    db = db or _session()
    try:
        raw = get_setting(db, tuning_cycle.state_key(CYCLE_MODEL))
    finally:
        if own:
            db.close()
    return tuning_cycle.load(raw)


def cycle_planned(today: date, holiday_override: bool = False, db=None) -> tuple[bool, Optional[str]]:
    """今日、キューの仕事の後ろに探索の周回のステップを足すかと、その理由（ログ行）（#1114）。

    月次と重なる日・祝日は足さない（並走に敏感な仕事と同じ規則・`blocked_by`）。今月の周回が済んでいれば足さない
    ——済んだ日に毎日ステップを起動して「何もしない」を返すと、ログが毎日同じ行で埋まる。候補集合の定義が変わった
    ときのやり直しは子が判定する（ここは探索空間を組み立てない）。
    """
    kind = blocked_by(today, holiday_override)
    if kind is not None:
        reason, _ = _block_reason(kind, today)
        return False, f"[cycle] {reason}ので、探索の周回は回さない"
    action, why = tuning_cycle.decide(read_cycle_state(db), today)
    if action == "idle":
        return False, f"[cycle] {why}"
    return True, f"[cycle] キューの仕事の後、窓の残りで探索の周回を回す（{why}）"


def cycle_step(python: str, started: datetime) -> Step:
    """探索の周回のステップ（#1114）。

    締切は**窓の終わり**（起動時刻 + 窓 − マージン）で、キューの仕事の予算（窓の等分）とは別に数える
    （`Step.deadline_at`）。キューの仕事が早く終われば残りを全部使い、窓を使い切った日は起動しない。
    """
    argv = tuple(python if a == "{python}" else a for a in CYCLE_ARGV)
    return Step(CYCLE_STEP, argv, why=CYCLE_WHY,
                deadline_at=started + timedelta(minutes=WINDOW_MIN - MARGIN_MIN))


def steps_for(python: str, job_key: Optional[str]) -> tuple[Step, ...]:
    """キューから取った1件ぶんのステップ列。`job_key` が None（キューが空）なら空タプル。"""
    steps, _ = steps_for_many(python, [] if job_key is None else [job_key])
    return steps


def heavy_models() -> tuple[str, ...]:
    """このバッチが回しうる heavy プラグイン名（`HEAVY_AUTOMATION` の照合先）。

    キューの中身は実行時にしか決まらないので、**JOBS 全体**から抜き出す（列挙を二重に持たない）。
    """
    out: list[str] = []
    for key in JOBS:
        for m in bc.models_from_steps(steps_for(sys.executable, key)):
            if m not in out:
                out.append(m)
    return tuple(out)


def log_path(now=None) -> Path:
    return bc.log_path(SPEC.log_prefix, now)


def record_footprint(results: dict[str, int]) -> Optional[str]:
    return bc.record_footprint(results, SPEC.key_run, SPEC.key_success)


def issue_body(results: dict[str, int], log: Path) -> str:
    return bc.issue_body(results, log, SPEC.headline)


def notify(results: dict[str, int], log: Path, run=subprocess.run) -> Optional[str]:
    return bc.notify(results, log, SPEC.issue_title, issue_body(results, log), run=run)


def build_parser():
    """共通パーサ（`--steps` / `--dry-run` / `--no-issue`）にキュー操作を足したもの（#692）。

    **キューに触る前に解析し終える**ために、全部の引数をここへ載せる。以前は `"--x" in args`
    の手書き判定のあと、実走経路の最後（`bc.run_batch` の中）で初めて解析していたため、
    `--help` や打ち間違いの引数が `take` の後で `SystemExit` になり、キュー先頭の仕事が
    黙って消えた（exit 0 でヘルプが出るだけで、in-flight マーカーも `finally` で消える）。

    `--steps` のヘルプに並べる名前は JOBS 全体から作る。検証は今日取り出す件数が決まってから、
    `take` の前に実際のステップ列に対して行う（`main` 参照）。
    """
    names = ["deps_smoke", DEPS_SMOKE_WSL] + [j.name for j in JOBS.values()] + [CYCLE_STEP]
    ap = bc.build_parser(SPEC, list(dict.fromkeys(names)))
    # 2つ渡したときに片方が黙って勝たないよう、互いに排他にする。
    ops = ap.add_mutually_exclusive_group()
    ops.add_argument("--queue", action="store_true",
                     help="キューの中身・暦の予定・今日の見送りを表示する（書き込まない）")
    ops.add_argument("--peek", action="store_true",
                     help="今日取り出す仕事を JSON で出す（キューは減らさない。"
                          "run_daytime.ps1 -Now が使う）")
    ops.add_argument("--allow-holiday", action="store_true",
                     help="今日だけ祝日の見送りを外す（run_daytime.ps1 -Now -Force が使う）")
    ops.add_argument("--clear-queue", action="store_true",
                     help="キューと in-flight マーカーを空にする")
    ops.add_argument("--enqueue", metavar="NAMES",
                     help="末尾へ積む（カンマ区切りで複数可）。積める名前: " + ", ".join(sorted(JOBS)))
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    # **DB に触る前に解析する**（#692）。`--help` と未知の引数はここで終わる。
    ns = build_parser().parse_args(args)

    # キュー操作はバッチを起動しない。
    if ns.queue:
        items = read_queue()
        print(f"日中枠のキュー: {len(items)}件")
        for i, name in enumerate(items, 1):
            job = JOBS.get(name)
            note = f"実測 {job.measured_min:.0f}分" if job else "**未知の仕事**"
            print(f"  {i}. {name}  ({note})")
        if not items:
            print("  （空）積むには --enqueue <名前>。積める名前: " + ", ".join(sorted(JOBS)))
        # **中断はここに出す**（セッション開始時に必ず見る画面・#639）。マーカーが
        # running のまま残っていて、立てたプロセスがもういなければ「前回プロセスごと消えた」。
        # **まだいれば実行中**（日中枠の最中に見ると必ずこちら）。
        mark = read_inflight()
        running = False
        if mark:
            state = mark.get("state")
            held = ", ".join(inflight_jobs(mark)) or "不明"
            at = mark.get("at", "不明")
            if state == _STATE_RUNNING:
                alive = inflight_alive(mark)
                running = alive is True
                if running:
                    print(f"  [inflight] {held} を実行中（取り出し {at}・pid {mark.get('pid')}）。"
                          "終われば印ごと消える（進捗は .logs/daytime_YYYYMMDD.log）")
                else:
                    back = plan_reclaim(mark, items).changed
                    head = (f"前回 {held} が結論を出す前に消えている" if alive is False
                            else f"{held} の印が実行中のまま残っている（pid の無い古い印か、"
                                 "プロセス一覧が取れない＝実行中かは見分けられない）。"
                                 "走っていなければ結論を出す前に消えている")
                    print(f"  [inflight] {head}（最後の取り出し {at}）。"
                          + ("次の実走でキュー先頭へ戻す" if back
                             else "次の実走は戻さず捨てる（上限到達か JOBS に無い）"))
            elif state == _STATE_QUEUED:
                print(f"  [inflight] {held} は中断から戻した仕事"
                      f"（{mark.get('requeued', 0)}/{MAX_REQUEUE} 回目）")
        # **暦と月次の重なりもここに出す**（#681）。次の実走で何が積まれ、何が見送られるかを
        # セッション開始時に読めるようにする。読むだけで書かない。
        today = _today()
        print("  [schedule] 暦: " + " / ".join(f"{s.job}=毎月{s.day}日以降" for s in SCHEDULE))
        # 回収の見込みも当てる（#742）＝ここで見せる「今日取り出す」が実走と同じ並びになる。
        planned, notes = apply_schedule(today, write=False, preview_reclaim=True)
        for line in notes:
            print("  " + line)
        override = read_holiday_override(today)
        picked, why = select_jobs(planned, today, override)
        kind = blocked_by(today, override)
        if running:
            # 走っている最中に新しい実走は起動しない（タスクの二重起動防止）。キューの残りを
            # 「今日取り出す」と出すと、いま走っている回に加えて今日もう1回走るように読める。
            print("  [today] 今日の分は取り出して実行中。キューの残りは、この回が終わったあとの次の実走で取り出す")
        elif picked:
            # **今日どこまで進むかをここで読めるようにする**（#707）。セッション開始時に
            # 必ず見る画面なので、件数と予算が分からないと消化の見込みが立たない。
            total = sum(JOBS[k].measured_min for k in picked if k in JOBS)
            print(f"  [today] 今日取り出す: {', '.join(picked)}"
                  f"（{len(picked)}件・Σ実測 {total:.0f}分・予算 各{budget_share(len(picked)):.0f}分）")
        if why:
            print("  " + why)
        elif kind == "monthly":
            print(f"  [calendar] 今日（{today.day}日）は月次系のバッチと時間が重なる日。"
                  "並走に敏感な仕事は取り出さない")
        elif kind == "holiday":
            print(f"  [calendar] 今日（{today:%m/%d}）は祝日・年末年始。"
                  "並走に敏感な仕事は取り出さない（-Now -Force で今日だけ外せる）")
        if override and is_holiday(today):
            print("  [calendar] 今日は祝日の見送りを解除してある（-Now -Force の解除印）")
        note = holiday_table_note(today)
        if note:
            print("  " + note)
        # 探索の周回（#1114）。キューの外で窓の残りを使うので、キューの行とは別に出す。
        cycle_state = read_cycle_state()
        if cycle_state:
            print("  [cycle] " + tuning_cycle.describe(cycle_state))
        _, cycle_note = cycle_planned(today, override)
        if cycle_note:
            print("  " + cycle_note)
        return 0
    if ns.peek:
        # `run_daytime.ps1 -Now` が「今すぐ叩いてよいか」を判断するための機械可読口。
        # **キューは減らさない**（判断だけして走らせないことがある）。暦と月次の重なりは
        # 実走と同じ関数で当てる＝見せた並びと実際に走る並びがずれない（#681・#707）。
        today = _today()
        # **中断の回収も見込む**（#742）。見ないと、前回消えた敏感な仕事を実走が先頭へ戻して
        # 走らせるのに、ここでは `sensitive=false` と答えて `-Now` が人の作業中に起動する。
        items, _ = apply_schedule(today, write=False, preview_reclaim=True)
        override = read_holiday_override(today)
        keys, _ = select_jobs(items, today, override)
        key = keys[0] if keys else None
        kind = blocked_by(today, override)
        job = JOBS.get(key) if key is not None else None
        cycle, _ = cycle_planned(today, override)
        print(json.dumps({
            "key": key,
            "name": job.name if job else None,
            "known": job is not None,
            # **未知の仕事は敏感側に倒す。** 判断材料が無いときに黙って走らせない。
            # 複数件を取り出す日（#707）は**1件でも敏感なら敏感**（安全側）。
            # 探索の周回（#1114）がキューの後ろに付く日も敏感——付けば窓の残りを全部使う探索が走る。
            "sensitive": cycle or any(
                JOBS[k].parallel_sensitive if k in JOBS else True for k in keys),
            "cycle": cycle,
            "measured_min": job.measured_min if job else None,
            # 今日取り出す全件と、その合計（#707）。既存の `key` / `measured_min` は
            # 先頭1件のまま＝古い読み手を壊さない。
            "keys": keys,
            "total_measured_min": round(
                sum(JOBS[k].measured_min for k in keys if k in JOBS), 1),
            "remaining": len(items),
            # キューに仕事があるのに今日は何も取り出さない（月次系のバッチと重なる日・祝日）。
            "blocked": key is None and bool(items),
            "blocked_by": kind if (key is None and items) else None,
            # 祝日の見送りが効いている（`-Now -Force` は解除印を書いてから叩く・#684）。
            "holiday_skip": kind == "holiday",
        }))
        return 0
    if ns.allow_holiday:
        # `run_daytime.ps1 -Now -Force` が叩く。**今日（JST）だけ**祝日の見送りを外す。
        # 月次の重なりは外れない（`blocked_by` が月次を先に見る）。
        today = _today()
        write_holiday_override(today)
        state = {True: "祝日", False: "祝日ではない", None: "祝日表の範囲外"}[is_holiday(today)]
        print(f"今日（{today.isoformat()}・{state}）の祝日の見送りを解除した（翌日には効かない）")
        return 0
    if ns.clear_queue:
        write_queue([])
        # **マーカーも消す。** 残すと、消したはずの仕事を次の実走が黙って積み直す。
        clear_inflight()
        print("日中枠のキューを空にした")
        return 0
    if ns.enqueue is not None:
        names = [x for x in ns.enqueue.split(",") if x]
        if not names:
            raise SystemExit("--enqueue には仕事の名前が要る（カンマ区切りで複数可）")
        items = enqueue(names)
        print(f"積んだ: {', '.join(names)} / キューは {len(items)}件")
        return 0

    if ns.dry_run:
        # ドライランは門を取らない（`run_batch` が門の見込みを 1 行で出す）。
        return _run_today(ns, args, dry=True)
    # 門（`scripts/batch_gate.py`・ADR-0090）。**回収とキューの take より前に取る**——後で取ると、
    # 待ちきれずに見送った回に、取り出した仕事がキューから消えたまま走らない。見送った日は
    # キューにも in-flight の印にも触れず、足跡だけ残して終える（月次と重なる日など、見送りが
    # 正常な日があるので起票しない）。後ろの `run_batch` は同じプロセスの再入で素通りする。
    gate = _take_gate()
    if gate.gave_up:
        record_footprint({})
        return 0
    try:
        return _run_today(ns, args, dry=False)
    finally:
        gate.release()


def _take_gate() -> batch_gate.Gate:
    with bc.Runner(log_path()) as runner:
        return batch_gate.acquire(SPEC.log_prefix, SPEC.name, window_min=SPEC.window_min,
                                  wait_max_min=SPEC.wait_max_min, log=runner.write)


def _run_today(ns, args: list, dry: bool) -> int:
    """実走（とドライラン）の本体。門を取った後に呼ぶ（`main`）。"""
    today = _today()
    # 窓の始まり。探索の周回の締切（窓の終わり）はここから数える（#1114）。門で待った分は
    # 窓に数えない（門を取った後に測る）。
    started = datetime.now(timezone.utc)

    # **キューを読む前に回収する**（#639）。戻した仕事がそのまま今日の1件になる。
    # ドライランは「何も実行していない」を守るので書かず、回収の見込みだけ当てる（#742）。
    notes = [] if dry else reclaim_inflight()
    # 暦は回収の後に当てる（#681）。期限を迎えた収集は回収した仕事よりも前に並ぶ——
    # 収集は短く、先頭で待たせないことが watchdog の閾値の前提になっている。
    items, sched_notes = apply_schedule(today, write=not dry, preview_reclaim=dry)
    override = read_holiday_override(today)
    job_keys, why = select_jobs(items, today, override)
    cycle, cycle_note = cycle_planned(today, override)
    table_note = holiday_table_note(today)
    notes += (sched_notes + ([why] if why else []) + ([table_note] if table_note else [])
              + ([cycle_note] if cycle_note else []))
    if notes:
        if dry:
            for line in notes:
                print(line)
        else:
            # ログは追記モードなので、この後の run_batch の出力の前に並ぶ。
            with bc.Runner(log_path()) as runner:
                for line in notes:
                    runner.write(line)

    if not job_keys and not cycle:
        # **空を失敗にしない**（平日毎日走るので、積んでいない日に毎回起票すると煩い）。
        # 空だったこと・見送ったことは watchdog のレポートと足跡に出る。
        if items:
            print("今日は取り出せる仕事が無い（月次系のバッチと重なる日か祝日）。キューはそのまま")
        else:
            print("日中枠のキューが空。今日は何もしない（積むには --enqueue <名前>）")
        if not dry:
            record_footprint({})
        return 0
    # `--steps` の打ち間違いも **取り除く前に** 弾く（#692）。後だと `select_steps` の
    # SystemExit で仕事が戻らない。
    steps, owner = steps_for_many(sys.executable, job_keys, cycle=cycle)
    if cycle:
        # キューの仕事の**後ろ**＝最低優先（#1114）。owner に載せない＝取り除く仕事でも in-flight でもない。
        steps = (*steps, cycle_step(sys.executable, started))
    selected = bc.select_steps(steps, ns.steps)
    # `--steps` で絞られたら、**生き残ったステップの仕事だけ**を取り除く（#707）。
    # 全部取り除くと、走らせていない仕事がキューから黙って消える。
    taken = [k for k in job_keys if k in {owner.get(s.name) for s in selected}]
    if not dry:
        for key in taken:
            take(key)

    # 実走経路に届く引数は `--steps` / `--dry-run` / `--no-issue` だけ（キュー操作は上で
    # return 済み）で、`run_batch` 側の共通パーサが受け付ける集合と同じ＝二度目の解析は必ず通る。
    if dry:
        hooks = bc.Hooks(log_path=log_path, record_footprint=record_footprint, notify=notify)
        return bc.run_batch(SPEC, steps, hooks, args)

    # マーカーは take の直後に立て、**戻り値によらず finally で消す**。Python が生きていれば
    # 必ず消えるので、残っていること自体が「OS ごと消された」証拠になる（#639）。
    # **1件終わるごとに縮める**（#707）＝3件目で消えた回に、完了済みの1・2件目まで
    # 巻き戻さない。縮めるのは終わった仕事だけで、成否は問わない（結論を出した失敗は
    # 戻さないという `pop_queue` の判断をそのまま保つ）。
    remaining = list(taken)
    carried = carried_requeue(remaining[0]) if remaining else 0
    write_inflight(remaining, _STATE_RUNNING, carried)

    def _done(step: Step, code: int) -> None:
        key = owner.get(step.name)
        if key in remaining:
            remaining.remove(key)
            # 回数は引き継ぐ。落とすと `MAX_REQUEUE` が数えられず無限に戻り続ける。
            write_inflight(remaining, _STATE_RUNNING, carried)

    hooks = bc.Hooks(log_path=log_path, record_footprint=record_footprint, notify=notify,
                     on_step_done=_done)
    try:
        return bc.run_batch(SPEC, steps, hooks, args)
    finally:
        clear_inflight()


if __name__ == "__main__":
    raise SystemExit(main())
