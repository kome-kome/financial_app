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

仕事の一覧は `scripts/daytime_jobs.py`（`JOBS`）。窓は 8時間（480分・1日ぶんの予算 445分）。実測は macro_beta 380〜419分・M-3 探索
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
- **先頭の1件は無条件**。これが無いと `beta`（実測 401 分）が自分で自分を弾く。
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
# 仕事の一覧の実体は daytime_jobs.py。ここの名前（`run_daytime.JOBS` など）は計測の道具とテストが読む。
from scripts.daytime_jobs import (  # noqa: F401 （再エクスポート）
    DEPS_SMOKE_EXEMPT, JOBS, KEEP_DAYS, RHAT_GRID_ARGV, WSL_PINS, Job, grid_argv, keep_until, past_keep,
)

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
                f"未知の仕事 {n!r}。積めるのは {sorted(JOBS)} のいずれか"
                "（測り終えて外した仕事は docs/SCRIPTS_REFERENCE.md「一覧から外す基準」の表にある）")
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
    # ただし取り除くのは**戻す1件につき1つまで**——続きから回る仕事は、同じ名前を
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
        # 測り終えた仕事が一覧に溜まるのを止める（#1600）。CI では落とさず、毎回見るここに出す。
        past = past_keep(today, JOBS)
        if past:
            print(f"  [keep] 一覧に残す期限を過ぎた仕事: {', '.join(past)}。"
                  "外し方は docs/SCRIPTS_REFERENCE.md「一覧から外す基準」")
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
        if blocked := _blocked_note():
            print(blocked)
            return 1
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
        if blocked := _blocked_note():
            with bc.Runner(log_path()) as runner:
                runner.write(blocked)
            return 1
        return _run_today(ns, args, dry=False)
    finally:
        gate.release()


def _blocked_note() -> Optional[str]:
    """Windows に DB の部品を止められていれば、今日を見送る理由の 1 行（#1605・ADR-0080）。使えれば None。

    **キュー・中断の印・足跡のどれにも触る前に確かめる。** どれも DB の中にあり、読めないまま進むと理由が
    ログに残らずに落ちる。見送った日は**足跡を進めない**——進めると、遮断が何日続いても watchdog が
    「走っていない」と言えない。仕事はキューに残り、次の平日に続きから進む。遮断以外の失敗は隠さない。
    """
    try:
        import database     # noqa: F401 — 読み込めるかだけを見る
    except ImportError as e:
        if not bc.blocked_by_windows(e):
            raise
        return (f"[{bc.utc_now_iso()}] [blocked] Windows に部品を止められて DB を読めないので、今日は何も"
                f"取り出さない（キューはそのまま・足跡は進めない・#1605）: {e}")
    return None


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
