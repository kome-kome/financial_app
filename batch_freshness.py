"""ローカル駆動バッチの足跡（`app_settings` の `*_last_run`）を**測る**層（#515・ADR-0042 / #561）。

判定に必要なものだけをここに置き、**起票・CLI・ログ**は `scripts/check_batch_freshness.py`
（watchdog）が持つ。読み手は2人:

- `scripts/check_batch_freshness.py` … 毎日 JST 20:00、止まっていれば Issue を起票する
- `routers/morning.py` … `/api/morning` の鮮度ブロックへ「昨夜のバッチは走ったか」を出す（#561）

## なぜ watchdog から切り出したのか

`scripts/check_batch_freshness.py` は **import した瞬間に** `load_dotenv()` と
`os.environ["FINAPP_DB_TARGET"] = "local"` を実行する（S4U のセッション0で `.env` を
取り落とすと別 DB を読むため、そこでは正しい）。だが **API プロセスから import すると
Render（prod）の接続先設定を書き換えかねない**——接続先の食い違いは #508 と同型で
静かに壊れる（別の DB を読んで「古い」と表示し、誰も気づかない）。

副作用を持たないこちらを共有し、watchdog は re-export で受ける。**判定を2箇所に書かない**
——閾値の写し間違いは「永久に警告が出ない」形で現れる。

## 閾値は約束から導出する（実測から逆算しない）

各バッチは「cadence ごとに1回、窓の中のどこかで足跡を書く」と約束している。健全な世界で
経過が取りうる上限はそのまま **`cadence + 窓`**。両項ともリポジトリに定数として在るので、
**窓を広げれば閾値も自動で広がる**。副産物として「実行中は鳴らない」が構造的に成立し、
判定が観測時刻に依存しない（実起動は名目 17:20 から +31分〜+1h41m ずれる・#551）。
門（`scripts/batch_gate.py`・ADR-0090）で待つバッチは、約束が「起動から待ち上限までに始め、
そこから窓の中で足跡を書く」に広がるので、上限は **`cadence + 窓 + 待ち`**（`wait_min`）。

## 測るのは2軸ある: 「走ったか」と「値が前進したか」

`WATCHED` / `collect()` が見るのは**足跡**で、答えるのは「バッチが起動したか」だけ。
`PRODUCERS` / `collect_producers()` が見るのは**成果物の最終更新**で、答えるのは
「走った結果として値が前進したか」。2026-09-01 の月次は前者が ok・後者が固着という状態を
作り、`plugin_tuned_params` が 50〜59日 古いまま誰にも気づかれなかった（#504）。
producer 側は watchdog の起票だけに出す（`/api/morning` のレスポンス構造は変えない）。

## 見るのは `*_last_run` であって `*_last_success` ではない

`monthly_last_success` は #512 が解けるまで**設計上ずっと古い**（`macro_beta` が毎月
`exit=124` で落ちる想定）。成功で判定すると初日から常時 failure になり、通知そのものが
信用されなくなる。成功側は**報告には必ず載せる**（「走っていない」と「走ったが通っていない」を
読む人が1秒で切り分けられる）が、判定には使わない。
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:                      # `python -m scripts.*` からの import 用
    sys.path.insert(0, str(ROOT))

import tuning_cycle  # noqa: E402 — 純関数（database も plugins も import しない）

# **import 時に副作用を持つモジュールをここから呼ばない。** 参照するのは定数だけで、
# `scripts/run_*.py` と `scripts/batch_common.py` はトップレベルが定数定義に限られている
# （`SPEC` は純 dataclass）。この前提が崩れると API プロセスが巻き込まれる。
from scripts import (run_backup, run_daytime, run_monthly,  # noqa: E402
                     run_monthly_beta, run_monthly_m1, run_nightly, run_render_sync)

# watchdog 自身の足跡。監視対象と同じ表に置く（見る場所を分けない）。
KEY_LAST_RUN = "watchdog_last_run"
# 通知経路（`gh`）まで使えて、起票・追記・自動クローズがどれも失敗しなかった晩だけ書く（#1376）。
# `watchdog_last_run` より古ければ、最後の晩は「走ったが目をつぶっていた」（exit 3）＝朝の画面に出す。
KEY_LAST_SUCCESS = "watchdog_last_success"

# watchdog の ExecutionTimeLimit（分）。`install_watchdog_task.ps1` と CI が照合し、同時に
# 自己監視の閾値（24h + これ）の源にもなる。**24h より十分小さいこと**が要点で、
# MultipleInstances IgnoreNew の下ではハングした1本が翌日を抑止するため。
SELF_WINDOW_MIN = 15

# watchdog の起動時刻（JST・`install_watchdog_task.ps1` の既定 `-Time`）。`tests/test_batch_schedule.py` が照合する。
SELF_TRIGGER_TIME = "20:00"

# 暦（タスクスケジューラのトリガ）を数える時刻帯。トリガは JST の壁時計で登録してある。
JST = timezone(timedelta(hours=9))

_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_WEEKDAY_JA = {"Monday": "月", "Tuesday": "火", "Wednesday": "水", "Thursday": "木",
               "Friday": "金", "Saturday": "土", "Sunday": "日"}


@dataclass(frozen=True)
class Trigger:
    """タスクスケジューラのトリガ1本（JST）。**値は各 `run_*.py` の定数から受け取り、書き写さない。**

    `kind` は `daily` / `weekly`（`days` は英語の曜日名）/ `monthly`（`days` は日付）。
    読み手は暦の文言・次の予定（画面と状態 md）と暦の図（`batch_status --calendar`）。
    ps1 の既定と食い違わないことは `tests/test_batch_schedule.py` が照合する。
    """
    kind: str
    time: str                      # "HH:MM"
    days: tuple = ()

    def __post_init__(self):
        assert self.kind in ("daily", "weekly", "monthly"), self.kind
        if self.kind == "weekly":
            assert self.days and all(d in _WEEKDAYS for d in self.days), self.days

    @property
    def minutes(self) -> int:
        h, m = self.time.split(":")
        return int(h) * 60 + int(m)

    def text(self) -> str:
        """「毎日 17:20」「平日 08:00」「毎週日曜 17:30」「毎月1日 01:00」。"""
        if self.kind == "daily":
            return f"毎日 {self.time}"
        if self.kind == "monthly":
            return f"毎月{'・'.join(str(d) for d in self.days)}日 {self.time}"
        if tuple(self.days) == _WEEKDAYS[:5]:
            return f"平日 {self.time}"
        return f"毎週{'・'.join(_WEEKDAY_JA[d] for d in self.days)}曜 {self.time}"

    def fires_on(self, day) -> bool:
        """JST の日付 `day` にこのトリガが起きるか（祝日は区別しない＝タスクは起動する）。"""
        if self.kind == "daily":
            return True
        if self.kind == "weekly":
            return _WEEKDAYS[day.weekday()] in self.days
        return day.day in self.days

    def fires_between(self, start: datetime, end: datetime) -> list[datetime]:
        """`start` 以上 `end` 未満の起動時刻（UTC）。暦の帯を描くのに使う。"""
        out = []
        day = start.astimezone(JST).date() - timedelta(days=1)
        last = end.astimezone(JST).date()
        h, m = divmod(self.minutes, 60)
        while day <= last:
            if self.fires_on(day):
                at = datetime(day.year, day.month, day.day, h, m, tzinfo=JST).astimezone(timezone.utc)
                if start <= at < end:
                    out.append(at)
            day += timedelta(days=1)
        return out

    def next_after(self, now: datetime) -> Optional[datetime]:
        """`now` より後の最初の起動時刻（UTC）。月次でも 62 日先まで探せば必ず見つかる。"""
        hits = self.fires_between(now + timedelta(seconds=1), now + timedelta(days=62))
        return hits[0] if hits else None


@dataclass(frozen=True)
class Watched:
    """監視対象1本。閾値は `cadence + 窓` の導出であって、直接置く定数ではない。"""
    label: str
    key_run: str
    key_success: Optional[str]
    cadence_h: float
    window_min: float
    issue_title: str
    task_name: str
    log_prefix: str
    missing_is_problem: bool = True
    # 最後の実行が成功の足跡を残したかまで見るか（#1376・watchdog 自身だけ）。**ほかの行へ広げない**——
    # 夜間・月次は「走ったか」（`*_last_run`）だけを見る約束で（`scripts/check_batch_freshness.py` の冒頭）、
    # `monthly_last_success` は設計上ずっと古い。watchdog は自分の失敗（通知経路が死んだ晩）を起票できない
    # ので、成功の足跡で翌朝の画面に出すしか観測点が無い。
    success_follows_run: bool = False
    # 起動の暦（`Trigger`）。次の予定・暦の図に使う。判定（閾値）には使わない——閾値は観測時刻に
    # 依存しない `cadence + 窓` の導出のまま（ADR-0042）。
    trigger: Optional[Trigger] = None
    # 門の前で待ってよい長さ（分・`run_*.WAIT_MAX_MIN`・ADR-0090）。待った分だけ足跡は遅れて書かれる
    # ので、閾値は `cadence + 窓 + 待ち`。足さないと、門で待った正常な回を「走っていない」と誤って鳴らす。
    wait_min: float = 0.0

    @property
    def stale_h(self) -> float:
        return self.cadence_h + (self.window_min + self.wait_min) / 60.0


# cadence の根拠:
#   nightly … daily トリガ（install_nightly_task.ps1）＝24時間
#   monthly … 同一日付の最長間隔。12/28->01/28 も 31日で、インストーラが -Day 1..28 に
#             制限しているのでこの上限は -Day を動かしても成立する
#   backup  … weekly トリガ（install_backup_task.ps1）＝7日
#   自分     … daily トリガ。**初回は missing になるが、それは正常**（自分の行を書くのは
#             自分だけで、第三者の書き手が居ない＝missing は「まだ1回目」を意味する）
#
# キー名と窓は run_nightly / run_monthly から import する。書き写した瞬間、typo が
# 「永久に警告が出ない」形で現れる——この watchdog がまさに検知したい失敗モードを自分で踏む。
WATCHED: tuple[Watched, ...] = (
    Watched(
        label="夜間バッチ",
        key_run=run_nightly.KEY_LAST_RUN,
        key_success=run_nightly.KEY_LAST_SUCCESS,
        cadence_h=24.0,
        window_min=run_nightly.WINDOW_MIN,
        wait_min=run_nightly.WAIT_MAX_MIN,
        issue_title="[ops] ローカル夜間バッチが走っていない",
        task_name="financial_app-nightly",
        log_prefix="nightly",
        trigger=Trigger("daily", run_nightly.TRIGGER_TIME),
    ),
    Watched(
        label="月次バッチ",
        key_run=run_monthly.KEY_LAST_RUN,
        key_success=run_monthly.KEY_LAST_SUCCESS,
        cadence_h=31 * 24.0,
        window_min=run_monthly.WINDOW_MIN,
        wait_min=run_monthly.WAIT_MAX_MIN,
        issue_title="[ops] ローカル月次バッチが走っていない",
        task_name="financial_app-monthly",
        log_prefix="monthly",
        trigger=Trigger("monthly", run_monthly.TRIGGER_TIME, (run_monthly.TRIGGER_DAY,)),
    ),
    Watched(
        label="月次バッチ（マクロ・ベータ）",
        key_run=run_monthly_beta.KEY_LAST_RUN,
        key_success=run_monthly_beta.KEY_LAST_SUCCESS,
        cadence_h=31 * 24.0,
        window_min=run_monthly_beta.WINDOW_MIN,
        wait_min=run_monthly_beta.WAIT_MAX_MIN,
        # 走らないと M-1 の入力（`macro_beta_loadings`）が固着する——それが #579 の症状
        # そのもので、2026-08-01 から5週間気づけなかった。
        issue_title="[ops] ローカルのマクロ・ベータ推論バッチが走っていない",
        task_name="financial_app-monthly-beta",
        log_prefix="monthly_beta",
        trigger=Trigger("monthly", run_monthly_beta.TRIGGER_TIME, (run_monthly_beta.TRIGGER_DAY,)),
    ),
    Watched(
        label="月次バッチ（M-1 探索）",
        key_run=run_monthly_m1.KEY_LAST_RUN,
        key_success=run_monthly_m1.KEY_LAST_SUCCESS,
        cadence_h=31 * 24.0,
        window_min=run_monthly_m1.WINDOW_MIN,
        wait_min=run_monthly_m1.WAIT_MAX_MIN,
        # **タイトルに数字を入れない**（`tests/...::test_title_has_no_date_or_count`）。
        # 「M-1」と書きたくなるが、固定値か日付かをテストは区別できないので一律で禁じてある。
        issue_title="[ops] ローカルのマクロ×リスク-リターン探索バッチが走っていない",
        task_name="financial_app-monthly-m1",
        log_prefix="monthly_m1",
        trigger=Trigger("monthly", run_monthly_m1.TRIGGER_TIME, (run_monthly_m1.TRIGGER_DAY,)),
    ),
    Watched(
        label="週次バックアップ",
        key_run=run_backup.KEY_LAST_RUN,
        key_success=run_backup.KEY_LAST_SUCCESS,
        cadence_h=7 * 24.0,
        window_min=run_backup.WINDOW_MIN,
        wait_min=run_backup.WAIT_MAX_MIN,
        # 走らないと、#503 で通した復元経路があっても**戻せるのは最後に人が手で叩いた日まで**
        # になる。取り忘れは失敗として現れないので、ここに載せる以外に現す手段が無い（#606）。
        issue_title="[ops] ローカルのバックアップバッチが走っていない",
        task_name="financial_app-backup",
        log_prefix="backup",
        trigger=Trigger("weekly", run_backup.TRIGGER_TIME, (run_backup.TRIGGER_WEEKDAY,)),
    ),
    Watched(
        label="日中バッチ",
        key_run=run_daytime.KEY_LAST_RUN,
        key_success=run_daytime.KEY_LAST_SUCCESS,
        # 平日 `run_daytime.TRIGGER_TIME` のトリガ（`install_daytime_task.ps1` の既定）。**24 ではなく 72**——金曜に
        # 走ると次は月曜なので、土日を挟む間隔が正常な最長になる。24 にすると毎週土曜に
        # 「走っていない」と鳴り、鳴りっぱなしの警告は読まれなくなる。
        cadence_h=run_daytime.CADENCE_H,
        window_min=run_daytime.WINDOW_MIN,
        wait_min=run_daytime.WAIT_MAX_MIN,
        # 走らないと、重い計算を進める場所そのものが消える。キューが空の日も足跡は残るので、
        # ここが鳴るのは「タスクが起動しなかった」ときだけ（空振りとは区別できる）。
        issue_title="[ops] ローカル日中バッチが走っていない",
        task_name="financial_app-daytime",
        log_prefix="daytime",
        trigger=Trigger("weekly", run_daytime.TRIGGER_TIME, run_daytime.TRIGGER_WEEKDAYS),
    ),
    Watched(
        label="Render 用の写しの同期",
        key_run=run_render_sync.KEY_LAST_RUN,
        key_success=run_render_sync.KEY_LAST_SUCCESS,
        cadence_h=24.0,
        window_min=run_render_sync.WINDOW_MIN,
        wait_min=run_render_sync.WAIT_MAX_MIN,
        # 走らないと Render の画面が黙って古くなる（#1329 は 112 日前のままだった）。Render 側の
        # 「最終同期」の表示は見に行った人にしか見えないので、止まったことはここで現す。
        issue_title="[ops] ローカルの Render 用の写しの同期バッチが走っていない",
        task_name="financial_app-render-sync",
        log_prefix=run_render_sync.LOG_PREFIX,
        trigger=Trigger("daily", run_render_sync.TRIGGER_TIME),
    ),
    Watched(
        label="watchdog 自身",
        key_run=KEY_LAST_RUN,
        key_success=KEY_LAST_SUCCESS,
        success_follows_run=True,
        cadence_h=24.0,
        window_min=SELF_WINDOW_MIN,
        issue_title="[ops] watchdog 自身が走っていなかった",
        task_name="financial_app-watchdog",
        log_prefix="watchdog",
        trigger=Trigger("daily", SELF_TRIGGER_TIME),
        missing_is_problem=False,
    ),
)


def _parse(raw: Optional[str]) -> Optional[datetime]:
    """足跡の文字列を datetime へ。読めなければ None（呼び出し側が raw と突き合わせる）。"""
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except (ValueError, TypeError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _age_hours(then: Optional[datetime], now: datetime) -> Optional[float]:
    return None if then is None else (now - then).total_seconds() / 3600.0


def status_of(row: dict) -> str:
    """ok / missing / unreadable / stale / unconfirmed のどれか。

    **「まだ一度も走っていない」と「止まった」を同じ顔にしない**（`check_egress_health.py`
    の「消費ゼロと計測停止は台帳の上で同じ顔をする」と同型）。どちらも異常だが原因が違う
    ——前者はタスク登録を疑い、後者は実行環境の破損を疑う。

    `unconfirmed`（#1376）は `success_follows_run` の行（watchdog 自身）だけ: 最後の実行は間に合って
    いるが、成功の足跡がそれより古い（または無い・読めない）＝**走ったが通知経路が使えず、その晩の起票が
    止まっていた**。成功の足跡が一度も無い（入れた直後）も `unconfirmed` に倒す——無いのを ok と読むと、
    初回から通知経路が死んでいる watchdog が永久に正常に見える。
    """
    if row["run_raw"] is None:
        return "missing"
    if row["run_age_h"] is None:
        return "unreadable"
    if row["run_age_h"] > row["watched"].stale_h:
        return "stale"
    if row["watched"].success_follows_run:
        success_age = row.get("success_age_h")
        if success_age is None or success_age > row["run_age_h"]:
            return "unconfirmed"
    return "ok"


def _get_setting(db, key: str) -> Optional[str]:
    """DB アクセスの継ぎ目。ここに閉じておくとテストが DB 環境なしで import できる。"""
    from database import get_setting
    return get_setting(db, key)


def db_label() -> str:
    """接続先の表示名。**生の接続文字列は絶対に出さない**（Issue は公開されうる）。

    「見ている DB が違う」は「走っていない」と全く同じ顔をするので、この1行が最大の疑いを消す。
    """
    try:
        from database import db_target_info
        return db_target_info().get("db_label", "不明")
    except Exception as e:      # noqa: BLE001 — 表示のために判定を落とさない
        return f"不明（{e}）"


# 足跡の status を画面の語彙へ。**「まだ一度も走っていない」と「止まった」を同じ顔に
# しない**のは判定側と同じで、ここが決めるのは色だけ。
BATCH_LEVEL = {"ok": "fresh", "stale": "alert",
               "missing": "alert", "unreadable": "alert",
               # 走ってはいる（遅れではない）ので alert の「古い」ではなく warn の「注意」。朝の画面は
               # 「watchdog 自身: <時刻>（注意）」、ダッシュボードは「（要確認）」と出す（#1376・JS は変えない）。
               "unconfirmed": "warn"}


def summarize(snap: dict, fmt_time=None) -> dict:
    """`collect()` の結果を**画面表示用**の形へ畳む（#561 / #563）。

    読み手は `/api/morning` の鮮度カードと `/api/stats`（ダッシュボードの「自動収集」）の
    2つで、**両方で同じ語彙・同じ閾値を使う**ためにここへ置く。片方に「何時間前なら緑」を
    書くと、窓を広げたときにもう片方だけが黙って古くなる。

    `level` は**夜間バッチの鮮度**（`gates_verdict` が立つ行）。月次と watchdog は行として
    返すだけで総合判定には効かせない——既定の推奨経路は月次成果物に依存せず、混ぜると
    次の月次まで毎日 warn が出続けて狼少年になる。

    `fmt_time` は時刻の整形関数（既定は ISO 文字列のまま）。ここで `api` を import しないのは
    循環（api -> routers -> batch_freshness）を作らないためで、**依存は呼び出し側から注入する**。
    """
    fmt_time = fmt_time or (lambda dt: dt.isoformat() if dt else None)
    rows, level = [], "unknown"
    for row in snap["rows"]:
        w = row["watched"]
        if row["status"] == "missing" and not w.missing_is_problem:
            # 自分の行を書くのは自分だけ＝watchdog の初回 missing は正常
            row_level = "fresh"
        else:
            row_level = BATCH_LEVEL.get(row["status"], "alert")
        gates = w.key_run == run_nightly.KEY_LAST_RUN
        if gates:
            level = row_level
        rows.append({
            "label": w.label,
            "task_name": w.task_name,
            "status": row["status"],
            "level": row_level,
            "last_run": fmt_time(_parse(row["run_raw"])),
            "last_success": fmt_time(_parse(row["success_raw"])),
            "age_h": row["run_age_h"],
            "stale_h": w.stale_h,
            "gates_verdict": gates,
        })
    return {"level": level, "rows": rows, "db_label": snap["db_label"]}


def collect(db, now: datetime, get=None) -> dict:
    """足跡を読む。閾値判定はしない（測るのと決めるのを分ける）。"""
    get = get or _get_setting
    rows = []
    for w in WATCHED:
        run_raw = get(db, w.key_run)
        success_raw = get(db, w.key_success) if w.key_success else None
        row = {
            "watched": w,
            "run_raw": run_raw,
            "success_raw": success_raw,
            "run_age_h": _age_hours(_parse(run_raw), now),
            "success_age_h": _age_hours(_parse(success_raw), now),
        }
        row["status"] = status_of(row)
        rows.append(row)
    return {"now": now, "rows": rows, "db_error": None, "db_label": db_label(),
            "gh_error": None}


# ── producer の鮮度（#504）──────────────────────────────────────────────────
# 上の `Watched` が見るのは「バッチが走ったか」（`*_last_run`）で、**走った結果として値が
# 前進したか**は見ていない。2026-09-01 の月次は `tune:macro_dlm` が予算切れ（exit=124）・
# `tune:macro_gbdt` が品質ゲートで persist スキップ（exit=1）となり、失敗自体は #587 として
# 起票・クローズされた。だが**穴はその後も埋まらず**、`plugin_tuned_params` は macro_gbdt が
# 50日・macro_dlm が 59日 古いまま誰にも気づかれなかった（2026-09-07 実測）。
# 「走った」と「値が前進した」は別の事実で、前者だけを見ていると後者は静かに固着する。
#
# `macro_beta` は `status=quarantined` で保全されると run 自体は残るが producer は読まない
# （#609）ので、**live の行だけ**を見る＝隔離が続けば固着として現れる。


@dataclass(frozen=True)
class Produced:
    """バッチが更新する成果物1つ（月次・夜間・日中の暦）。閾値は `Watched` と同じく `cadence + 窓` の導出。"""
    label: str
    issue_title: str
    cadence_h: float
    window_min: float
    batch_label: str        # 誰が更新するか（Issue 本文の誘導先）
    task_name: str          # 確認コマンド用
    source: str             # どこを読んだか（テーブルと条件）
    read: object            # (db) -> Optional[datetime]
    # 更新するバッチが門の前で待ってよい長さ（分・`Watched.wait_min` と同じ理由・ADR-0090）。
    wait_min: float = 0.0

    @property
    def stale_h(self) -> float:
        return self.cadence_h + (self.window_min + self.wait_min) / 60.0


def _tuned_at(plugin_name: str):
    """`plugin_tuned_params` の1行。**`database` の import は関数内に閉じる**（副作用回避）。"""
    def read(db):
        from sqlalchemy import select
        from database import PluginTunedParams
        return db.execute(select(PluginTunedParams.tuned_at)
                          .where(PluginTunedParams.plugin_name == plugin_name)).scalar()
    return read


def _macro_beta_live_at(db):
    """**live の行だけ**を見る。隔離（quarantined）は producer が読まない＝固着と同じ。

    `status IS NULL` は列が無かった時代の run で、`database.py` の定義どおり live 扱い。
    語は `database.MACRO_BETA_STATUS_LIVE` から取る（文字列を直接書かない）。
    """
    from sqlalchemy import func, or_, select
    from database import MACRO_BETA_STATUS_LIVE, MacroBetaMeta
    return db.execute(
        select(func.max(MacroBetaMeta.created_at)).where(
            or_(MacroBetaMeta.status == MACRO_BETA_STATUS_LIVE,
                MacroBetaMeta.status.is_(None)))).scalar()


def _macro_transformer_at(db):
    """M-7 の保存済み μ̂ を最後に作り直した時刻（#1342）。表は回すたびに全置換なので、`created_at` の最大が
    最後に回った時刻になる（`snapshot_date` は株価の日付で、回した日ではない）。"""
    from sqlalchemy import func, select
    from database import MacroTransformerScore
    return db.execute(select(func.max(MacroTransformerScore.created_at))).scalar()


def _factor_premia_at(db):
    from sqlalchemy import func, select
    from database import RecommendFactorPremium
    return db.execute(select(func.max(RecommendFactorPremium.computed_at))).scalar()


def _jpx_industry_at(db):
    """JPX 業種マスタを最後に取得できた時刻（#632）。

    **`companies.industry` の中身は見ない**——既存値は取得が止まっても残り続けるので、
    「更新できているか」の証拠にならない（実測で業種が空なのは 3,725社中2社のまま6晩動かず、
    画面も壊れなかった）。見るのは取得側が書く足跡だけ。
    """
    from database import KEY_JPX_INDUSTRY_LAST_SUCCESS
    return _parse(_get_setting(db, KEY_JPX_INDUSTRY_LAST_SUCCESS))


def _edinet_codelist_at(db):
    """EDINET コードリストで業種の空欄を補完できた時刻（#784）。理由は `_jpx_industry_at` と同じ
    ——埋めた業種は取得が止まっても残るので、`companies.industry` の中身は証拠にならない。"""
    from database import KEY_EDINET_CODELIST_LAST_SUCCESS
    return _parse(_get_setting(db, KEY_EDINET_CODELIST_LAST_SUCCESS))


def _prediction_snapshots_at(db):
    """源ごとの最新の写しのうち**最も古いもの**（#1005）。1 つの源でも止まれば固着として現れる。

    写しの無い源が 1 つでもあれば None（missing）。源の一覧は `prediction_snapshots.WATCHED_SOURCES`
    から取る（書き写さない）。売り専用の候補 S2 は見ない——仕様どおり空の月があり、そこで起票しないため
    （理由は `WATCHED_SOURCES` の注記・#1208）。
    """
    from sqlalchemy import func, select
    from database import PredictionSnapshot
    from prediction_snapshots import WATCHED_SOURCES as SOURCES

    latest = dict(db.execute(
        select(PredictionSnapshot.source, func.max(PredictionSnapshot.created_at))
        .group_by(PredictionSnapshot.source)).all())
    if any(latest.get(s) is None for s in SOURCES):
        return None
    return min(latest[s] for s in SOURCES)


# data_j の公表遅れ（日・#1004）。月末時点の版が翌月の初めに出る（2026-09-30 版の最終更新は
# 2026-10-05＝5日）。年末年始・GW の連休で 1 週間ほど延びても起票しないよう余裕を足した値。
# 断面の時点の前進を見る閾値は「月の最長31日＋これ」。ここに置くのは読み手がここだけだから
# （`collector_utils` は import 時に `.env` とログ設定を読むので、この module からは import しない）。
JPX_LISTING_PUBLICATION_LAG_DAYS = 10


def _jpx_listing_seen_at(db):
    """上場銘柄一覧の断面を最後に取得できた時刻（#1004）。同じ時点を見直すたびに `last_seen_at` が進む。"""
    from sqlalchemy import func, select
    from database import JpxListingSnapshot
    return db.execute(select(func.max(JpxListingSnapshot.last_seen_at))).scalar()


def _jpx_listing_as_of(db):
    """上場銘柄一覧の断面の最新の時点（#1004）。JPX が版を更新しない・取り損ねると前進しない。"""
    from sqlalchemy import func, select
    from database import JpxListingSnapshot
    as_of = db.execute(select(func.max(JpxListingSnapshot.as_of_date))).scalar()
    return None if as_of is None else datetime(as_of.year, as_of.month, as_of.day, tzinfo=timezone.utc)


def _tuning_cycle_finished_at(db):
    """M-2 の探索の周回を最後に終えて本番へ反映した時刻（#1114）。

    まだ 1 度も終わっていなければ仕組みを入れた日（`tuning_cycle.INTRODUCED_AT`）——行が無いことを「止まった」と
    同じ顔にしない（初回の周回が終わる前に起票しない）。`plugin_tuned_params.tuned_at` を読まないのは、月次の
    探索も同じ行を書くので、周回が止まっても前進して見えるから。
    """
    raw = _get_setting(db, tuning_cycle.state_key(run_daytime.CYCLE_MODEL))
    return tuning_cycle.last_finished_at(tuning_cycle.load(raw))


def _scheduled(job: str):
    """日中バッチの暦の1行。読み手と読む場所は暦側が持つ（書き写さない・#681）。"""
    return next(s for s in run_daytime.SCHEDULE if s.job == job)


# cadence は `Watched` と同じ「同一日付の最長間隔」＝31日。窓は各バッチの `WINDOW_MIN` から
# 取る（書き写さない）。**探索は窓いっぱいまで使いうる**ので、窓を広げれば閾値も広がるという
# 関係はここでも成立する（#638・ADR-0054 以後は打ち切られても畳んで永続化するが、書くのは
# やはり窓の終わり際なので、閾値の導出は変わらない）。
PRODUCERS: tuple[Produced, ...] = (
    Produced(
        label="マクロ×リスク-リターン探索の結果",
        issue_title="[ops] マクロ×リスク-リターン探索の結果が更新されていない",
        cadence_h=31 * 24.0,
        window_min=run_monthly_m1.WINDOW_MIN,
        wait_min=run_monthly_m1.WAIT_MAX_MIN,
        batch_label="月次バッチ（M-1 探索）",
        task_name="financial_app-monthly-m1",
        source="plugin_tuned_params.tuned_at (plugin_name='macro_risk_return')",
        read=_tuned_at("macro_risk_return"),
    ),
    # M-2（macro_gbdt）の `plugin_tuned_params` の行は #1118 で外した。月次から M-2 を外したので書き手は探索の周回
    # （下の「マクロ勾配ブースティング探索の周回」）で、その `last_finished_at` は本番へ反映できた周回だけが進める＝
    # 反映の失敗もそちらで拾える。両方を見ると同じ停止に Issue が 2 本立つ。
    Produced(
        label="動的線形モデル探索の結果",
        issue_title="[ops] 動的線形モデル探索の結果が更新されていない",
        cadence_h=31 * 24.0,
        window_min=run_monthly.WINDOW_MIN,
        wait_min=run_monthly.WAIT_MAX_MIN,
        batch_label="月次バッチ",
        task_name="financial_app-monthly",
        source="plugin_tuned_params.tuned_at (plugin_name='macro_dlm')",
        read=_tuned_at("macro_dlm"),
    ),
    Produced(
        label="マクロ・ベータの推論結果",
        issue_title="[ops] マクロ・ベータの推論結果が live で更新されていない",
        cadence_h=31 * 24.0,
        window_min=run_monthly_beta.WINDOW_MIN,
        wait_min=run_monthly_beta.WAIT_MAX_MIN,
        batch_label="月次バッチ（マクロ・ベータ）",
        task_name="financial_app-monthly-beta",
        source="macro_beta_meta.created_at (status=live)",
        read=_macro_beta_live_at,
    ),
    Produced(
        label="ファクタープレミアムの重み",
        issue_title="[ops] ファクタープレミアムの重みが更新されていない",
        cadence_h=31 * 24.0,
        window_min=run_monthly.WINDOW_MIN,
        wait_min=run_monthly.WAIT_MAX_MIN,
        batch_label="月次バッチ",
        task_name="financial_app-monthly",
        source="max(recommend_factor_premia.computed_at)",
        read=_factor_premia_at,
    ),
    Produced(
        # 比較用のモデル（ADR-0079）。朝の推奨には使わないが、分析画面の保存済みの順位は月次でしか前進しない＝
        # 止まっても画面は壊れず古い順位が出続ける（#1342）。
        label="時系列 Transformer の保存済みの予測",
        issue_title="[ops] 時系列 Transformer の保存済みの予測が更新されていない",
        cadence_h=31 * 24.0,
        window_min=run_monthly.WINDOW_MIN,
        wait_min=run_monthly.WAIT_MAX_MIN,
        batch_label="月次バッチ（WSL2）",
        task_name="financial_app-monthly",
        source="max(macro_transformer_scores.created_at)",
        read=_macro_transformer_at,
    ),
    Produced(
        # 唯一、月次ではなく**夜間バッチ**が更新する producer（#632）。取得が止まっても
        # 既存の業種は残るため、画面にも `*_last_run` にも現れない——2026-09-03 の拡張子変更は
        # 6晩連続の 404 になりながら `exit=0` で通った。業種は `sector_ols` の分割キーなので、
        # 止まっている間に上場した社は業種別回帰の母集団から静かに漏れ続ける。
        label="JPX 業種マスタ",
        issue_title="[ops] JPX 業種マスタが更新されていない",
        cadence_h=24.0,
        window_min=run_nightly.WINDOW_MIN,
        wait_min=run_nightly.WAIT_MAX_MIN,
        batch_label="夜間バッチ",
        task_name="financial_app-nightly",
        source="app_settings.jpx_industry_last_success",
        read=_jpx_industry_at,
    ),
    Produced(
        # JPX に載らない上場社（札証・福証の単独上場等）の業種の空欄を埋める側（#784）。止まると
        # その間に上場した社が業種別回帰から静かに漏れる＝JPX と同じ形の穴なので同じ表で見る。
        label="EDINET コードリスト（業種の空欄補完）",
        issue_title="[ops] EDINET コードリストで業種を補完できていない",
        cadence_h=24.0,
        window_min=run_nightly.WINDOW_MIN,
        wait_min=run_nightly.WAIT_MAX_MIN,
        batch_label="夜間バッチ",
        task_name="financial_app-nightly",
        source="app_settings.edinet_codelist_last_success",
        read=_edinet_codelist_at,
    ),
    Produced(
        # 業種と同じダウンロードから積む上場銘柄一覧の断面（#1004）。業種が更新できていても、
        # 健全性の外れ・見出しの欠落で断面だけ止まりうる（WARNING 止まり）ので別に見る。
        label="上場銘柄一覧の月次断面（取得）",
        issue_title="[ops] 上場銘柄一覧の月次断面を記録できていない",
        cadence_h=24.0,
        window_min=run_nightly.WINDOW_MIN,
        wait_min=run_nightly.WAIT_MAX_MIN,
        batch_label="夜間バッチ（Phase 5 の業種補完と同じダウンロード）",
        task_name="financial_app-nightly",
        source="max(jpx_listing_snapshots.last_seen_at)",
        read=_jpx_listing_seen_at,
    ),
    Produced(
        # JPX は過去版を配らない＝時点が前進しない月は永久に欠ける。取得は毎晩成功していても、
        # 版が更新されない・新しい版だけ健全性で弾かれると、ここで初めて現れる。
        label="上場銘柄一覧の月次断面（時点の前進）",
        issue_title="[ops] 上場銘柄一覧の月次断面の時点が前進していない",
        cadence_h=(31 + JPX_LISTING_PUBLICATION_LAG_DAYS) * 24.0,
        window_min=run_nightly.WINDOW_MIN,
        wait_min=run_nightly.WAIT_MAX_MIN,
        batch_label="夜間バッチ（Phase 5 の業種補完と同じダウンロード）",
        task_name="financial_app-nightly",
        source="max(jpx_listing_snapshots.as_of_date)",
        read=_jpx_listing_as_of,
    ),
    Produced(
        # 夜間バッチの最後が、当月分の無い源だけ本番予測を写す（#1005）。月に1回しか前進しないので
        # cadence は月の最長31日。1 晩の失敗は翌晩に取り直されるので窓は夜間バッチのもの。
        label="本番予測の月次の写し",
        issue_title="[ops] 本番予測の月次の写しが前進していない",
        cadence_h=31 * 24.0,
        window_min=run_nightly.WINDOW_MIN,
        wait_min=run_nightly.WAIT_MAX_MIN,
        batch_label="夜間バッチ（当月分が無い源だけ写す）",
        task_name="financial_app-nightly",
        source="min over source of max(prediction_snapshots.created_at)",
        read=_prediction_snapshots_at,
    ),
    # ── 日中バッチの暦が積む収集（#681・ADR-0056）─────────────────────────────
    # 積み忘れ・暦の故障・収集の失敗のどれでも「新しい行が入らない」として現れる。読み手は
    # 暦が「今月ぶんは入ったか」の判定に使うものと同じ（`Scheduled.produced`）＝2つの判断が
    # 別の列を見てずれることがない。閾値は `SCHEDULE_CADENCE_H`（月の最長31日＋週末＋
    # 同日のもう1件）＋日中枠の窓。
    Produced(
        label="半期財務（H1）",
        issue_title="[ops] 半期財務の収集が前進していない",
        cadence_h=run_daytime.SCHEDULE_CADENCE_H,
        window_min=run_daytime.WINDOW_MIN,
        wait_min=run_daytime.WAIT_MAX_MIN,
        batch_label="日中バッチ（暦が毎月 interim を積む）",
        task_name="financial_app-daytime",
        source=_scheduled("interim").source,
        read=_scheduled("interim").produced,
    ),
    Produced(
        label="会社予想（決算短信サマリー）",
        issue_title="[ops] 会社予想の収集が前進していない",
        cadence_h=run_daytime.SCHEDULE_CADENCE_H,
        window_min=run_daytime.WINDOW_MIN,
        wait_min=run_daytime.WAIT_MAX_MIN,
        batch_label="日中バッチ（暦が毎月 disclosures を積む）",
        task_name="financial_app-daytime",
        source=_scheduled("disclosures").source,
        read=_scheduled("disclosures").produced,
    ),
    # ── 日中枠の残りで回す探索の周回（#1114・ADR-0070 決定 4・5）───────────────────
    # 約束は「周回は毎月始まり、始めてから `GRACE_DAYS` 日以内に終わる」（`tuning_cycle` の定数・実測から逆算しない）。
    # 窓の残りを数日に分けて使うので、窓は日中枠 1 回ぶんではなく猶予の日数で表す。
    Produced(
        label="マクロ勾配ブースティング探索の周回",
        issue_title="[ops] マクロ勾配ブースティング探索の周回が終わっていない",
        cadence_h=tuning_cycle.CADENCE_DAYS * 24.0,
        window_min=tuning_cycle.GRACE_DAYS * 24 * 60.0,
        batch_label="日中バッチ（キューの後ろの探索の周回）",
        task_name="financial_app-daytime",
        source="app_settings.tuning_cycle:macro_gbdt (last_finished_at)",
        read=_tuning_cycle_finished_at,
    ),
)


# heavy プラグインの成果物をここで見るか、見ないなら理由は何か。**忘れても失敗として
# 現れない**ので `tests/test_check_batch_freshness.py` が `HEAVY_AUTOMATION` と照合する
# （`plugins/progress.py::PROGRESS_COVERAGE` と同じ作法）。理由を書いた `exempt:` は可・
# 空理由は不可。
PRODUCER_COVERAGE: dict[str, str] = {
    "macro_risk_return": "watched",
    "macro_gbdt": "watched",
    "macro_dlm": "watched",
    "sector_ols":
        "exempt: 日次（run_nightly）で毎晩回り、`nightly_scores.VerificationError` が"
        "「execute は成功したが DB への永続化を確認できなかった」をその場で失敗にする。"
        "2経路で見ると同じ事実に Issue が二重に立つ",
    "macro_enet":
        "exempt: 同上（日次・VerificationError が毎晩検証する）",
    "macro_ensemble":
        "exempt: #570 で退役（hidden・ADR-0044）＝回す相手が居らず、成果物も更新されない",
    "macro_gbdt_rank":
        "exempt: producer を持たない（produced_output=False）。永続化する μ̂ が無い（#362）",
    # 比較用だが、月次バッチが毎月作り直すと約束した（#1342）ので見る
    "macro_transformer": "watched",
}

PRODUCER_EXEMPT_PREFIX = "exempt:"


# ── 指数イベント台帳の見直しの登録（#1014）───────────────────────────────────
# TOPIX の見直し（定期入替・移行措置の再評価）は今後も来るが、台帳（`index_events`）への登録を忘れても
# 失敗は出ない——画面の注記と計測が黙って古いまま使われる。期限は台帳の `EXPECTED_REVIEWS`
# （公表見込み日）から導き、**月を定数で持たない**（2027-10 は再評価だけ・2028-10 から毎年の定期入替と、
# 見直しの種類と時期が年で違う）。DB は読まない（台帳の登録表はコード）。
#
# 猶予（日）。公表（10 月第 5 営業日）から反映（10 月最終営業日）までは約 3 週間あるので、公表見込みの
# 1 週間後に起票しても、DL・取り込み・マージに 2 週間残る。
INDEX_REVIEW_GRACE_DAYS = 7
_JST = timezone(timedelta(hours=9))


def index_registration_title(key: str) -> str:
    return f"[ops] TOPIX の見直しが指数イベント台帳に未登録: {key}"


def index_confirmation_title(key: str) -> str:
    return f"[ops] 指数イベント台帳の見直しが未確認のまま反映日を迎えた: {key}"


def collect_index_reviews(now: datetime, *, reviews=None, expected=None) -> list[dict]:
    """見直しごとの状態（`ok` / `overdue` / `unconfirmed`）。起票と自動クローズの両方がこれを読む。

    - 未登録の見直し（`EXPECTED_REVIEWS` にあって `REVIEWS` に無い）: 公表見込み日 + 猶予を過ぎたら `overdue`
    - 登録済みの見直し: 登録の検査は常に `ok`（**登録すると `EXPECTED_REVIEWS` から消える**ので、ここで
      ok と言わないと開いた起票を閉じる相手を見失う）。確度が未確認（`confirmed=False`）のまま反映日を
      迎えたら `unconfirmed`
    精度（台帳の中身の正しさ）は起票しない（ADR-0061）。日付は JST で判定する。
    """
    import index_events as IE

    reviews = IE.REVIEWS if reviews is None else reviews
    expected = IE.EXPECTED_REVIEWS if expected is None else expected
    today = now.astimezone(_JST).date()
    rows: list = []
    for key, exp in sorted(expected.items(), key=lambda kv: kv[1].announce_expected):
        if key in reviews:
            continue
        due = exp.announce_expected + timedelta(days=INDEX_REVIEW_GRACE_DAYS)
        rows.append({"key": key, "check": "registration", "title": index_registration_title(key),
                     "status": "overdue" if today > due else "ok", "due": due,
                     "detail": f"公表見込み {exp.announce_expected}・反映 {exp.effective}・{exp.basis}"})
    for key, review in sorted(reviews.items(), key=lambda kv: kv[1].announced):
        rows.append({"key": key, "check": "registration", "title": index_registration_title(key),
                     "status": "ok", "due": None, "detail": f"登録済み（公表 {review.announced}）"})
        unconfirmed = not review.confirmed and today >= review.effective
        rows.append({"key": key, "check": "confirmation", "title": index_confirmation_title(key),
                     "status": "unconfirmed" if unconfirmed else "ok", "due": review.effective,
                     "detail": f"反映 {review.effective}・確度 {'確認済み' if review.confirmed else '未確認'}"})
    return rows


def _as_utc(value):
    """DB から返る naive datetime を UTC とみなす。

    `SESSION_FIXES`（ADR-0043）で接続の TimeZone は UTC に固定されており、書き手も
    `datetime.now(timezone.utc)` なので naive 値の意味は UTC。**ここで JST とみなすと
    9時間ぶん若く見え、固着を見逃す**（#565 と同型の壊れ方）。
    """
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def producer_status_of(row: dict) -> str:
    """ok / missing / stale。`Watched` と同じ語彙を使う（読む人が覚え直さなくて済む）。"""
    if row["last"] is None:
        return "missing"
    return "ok" if row["age_h"] <= row["produced"].stale_h else "stale"


def collect_producers(db, now: datetime, read=None) -> list[dict]:
    """成果物の最終更新を読む。**`collect()` とは別関数**にしてある。

    `collect()` の戻りは `/api/morning` が `summarize()` 経由で画面に出しており、行を
    混ぜるとレスポンス構造が変わる。producer の固着は月単位でしか起きないので毎朝の
    カードには載せず、watchdog の起票だけに出す（#504 の判断）。
    """
    rows = []
    for p in PRODUCERS:
        try:
            last = _as_utc((read or (lambda db, p: p.read(db)))(db, p))
        except Exception as e:      # noqa: BLE001 — 1つの読み損ねで全体を落とさない
            rows.append({"produced": p, "last": None, "age_h": None,
                         "status": "unreadable", "error": str(e)[:200]})
            continue
        row = {"produced": p, "last": last, "error": None,
               "age_h": _age_hours(last, now)}
        row["status"] = producer_status_of(row)
        rows.append(row)
    return rows
