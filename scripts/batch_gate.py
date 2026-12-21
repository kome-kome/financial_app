"""ローカルバッチの門——先に走っているバッチがあれば待ち、終わったら始める（ADR-0090）。

## なぜ要るか

これまでバッチ同士の重なりは「起動時刻＋窓（`ExecutionTimeLimit`）」の割り振りだけで避けていた。
割り振りは**約束の長さ**で組むので、実際には早く終わった日も後ろのバッチは自分の時刻まで動かない
（夜間は 18:10 ごろに終わるのに、Render 用の写しの同期は 21:30 まで待っていた）。逆に、手で叩いた
バッチや窓いっぱいまで延びた回は、割り振りでは重なりを防げない。

門は「いま誰かが走っていれば待つ」を全バッチ共通で受け持つ。重ならないことを門が保証するので、
起動時刻は前へ寄せられる（同期とバックアップは夜間の直後へ・2026-12-20 の決定）。

## 仕組み

- **排他**は OS のファイルロック（`batch_activity.LOG_DIR/batch.gate.lock`。Windows は
  `msvcrt.locking`、POSIX は `fcntl.flock`）。持ったプロセスが死ねば OS が外すので、目印ファイルと
  違って残骸にならない。ハンドルは子へ継承しない（PEP 446 の既定・実測で `inheritable=False`）。
- **待合室**は `<prefix>.waiting.json`（`batch_activity.waiting_path`）。実行中マーカー
  （`<prefix>.running.json`）とは**別のファイル**にする——同じバッチを手で 2 本目に叩いたとき、
  待つ側が走っている側の印を上書きしないため。読み手（画面の 409・`render_sync` の中止判定）は
  今までどおり `running` だけを見る。
- **順番**は `PRIORITY`。自分より優先の高い待ち手が `eligible` の間は、ロックを取りに行かない。
- **夜間を守る**: 夜間以外は「今＋自分の窓 ≦ 次の夜間の起動（`run_nightly.TRIGGER_TIME`）」の
  ときだけ始める。判定は実測ではなく窓（約束）で行う（ADR-0042 と同じ考え方）。さらに夜間の起動
  から `PROTECT_GRACE_MIN` の間は始めない——17:20 ちょうどに「次の夜間」は翌日へ替わるので、それまで
  待っていた月次がその瞬間に始めてよいことになり、起動して import している最中の夜間（まだ待ち印を
  書けていない）より先にロックを取りうる。
- **遅れて来る夜間を待つ**（#1516）: 17:20 に電源が落ちていた日は、追いつき起動が電源投入の数分後に
  ばらばらに始まり、夜間が最初に門へ着くとは限らない。直近の 17:20 より後に夜間が動き出した跡
  （`nightly_YYYYMMDD.log` の更新時刻）が無ければ、夜間以外は**自分が門に着いてから**
  `PROTECT_ARRIVAL_MIN` まで始めずに待つ。17:20 からではなく着いた時刻から数えるのは、電源を入れる
  時刻が日によって違うから（夜でも翌朝でも同じ規則で効く）。来なければ今までどおり始める。
- **整列**: 最初の試行の前に `SETTLE_SEC` 置く。電源投入時に `StartWhenAvailable` で複数が同時に
  起きても、互いの待ち印が見えてから順番を決めるため。
- **待ち上限**は各 `run_*.py` の `WAIT_MAX_MIN`（`BatchSpec.wait_max_min`）。超えたら見送る。
- **壊れたら開けて通す**: ロックファイルを開けない・ロックの呼び出しが「使用中」以外で失敗する
  ときは、警告 1 行を出して待ち合わせずに走る。止めて走らない（足跡も残らない）より、今と同じ
  状態の方がましだから。この回も「門を済ませた」と記録し、離すまで同じプロセスでは取り直さない
  （#1518）——日中バッチは門の後にキューから仕事を取り出すので、`run_batch` が門を取り直して見送ると、
  取り出した仕事が走らないままキューからも消える。
- **再入**: 同じプロセスが既に門を持っていれば何もしない（日中バッチはキューを触る前に門を取り、
  その後の `run_batch` は再入になる）。

## 守ること

- ログの行の形（`待機開始（名前）:` / `待機終了（名前）:` / `見送り（名前）:`）は
  `batch_history` が読む。変えるなら `tests/test_batch_gate.py` の往復テストごと直す。
- 置き場所は `batch_activity.LOG_DIR` を**呼ぶたびに**読む（conftest がテストの間だけ差し替える）。
"""
from __future__ import annotations

import errno
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import batch_activity  # noqa: E402

# 門を通る順番（小さいほど先）。キーは `BatchSpec.log_prefix`。**バッチを足したらここへ 1 行**
# （`tests/test_batch_gate.py::TestPriorityRegistry` が全 `BatchSpec` と照合する）。
# 夜間を最優先に置く——後ろの同期・成果物の鮮度がすべて夜間に依存する。月次の 3 本は依存順
# （月次 → β → M-1・ADR-0046）。日中は月次より先: 日中は窓が短く、月次の日には自分で見送る。
PRIORITY: dict[str, int] = {
    "nightly": 1,
    "render_sync": 2,
    "backup": 3,
    "daytime": 4,
    "monthly": 5,
    "monthly_beta": 6,
    "monthly_m1": 7,
}
# 表に無いもの（テストの仮のバッチ）は最後。
UNKNOWN_PRIORITY = 99
# 夜間を守る規則の基準になるバッチ（このバッチ自身は規則の対象外）。
PROTECTED = "nightly"
# 夜間の起動から、夜間以外を始めない長さ（分）。夜間が起動して門に並ぶ（待ち印を書く）までの猶予で、
# 実測の起動〜import は数秒。夜間が起動しなかった日の遅れはこの長さで済む。
PROTECT_GRACE_MIN = 10.0
# 夜間がまだ来ていないとき、夜間以外が門に着いてから夜間を待つ長さ（分・#1516）。電源投入から夜間の
# 追いつき起動までは実測 11 回で 4 分 17 秒〜9 分 40 秒。先に着いたバッチと夜間の差は、そのばらつき
# （最大 5 分 23 秒）を見込めばよく、余裕を持たせて 15 分。夜間が来ない日の遅れもこの長さで済む。
PROTECT_ARRIVAL_MIN = 15.0
# 夜間のログの名前（`batch_common.log_path`）。
_PROTECTED_LOG = re.compile(re.escape(PROTECTED) + r"_\d{8}\.log")

# 同時に起きたバッチが互いの待ち印を見るまでの猶予（秒）と、待っている間の見直しの間隔（秒）。
# 待ち印の期限は `batch_activity` の規則（2 × POLL_SEC + 猶予）で決まる。
SETTLE_SEC = 15.0
POLL_SEC = 30.0

LOCK_NAME = "batch.gate.lock"

# 見送ったときに足跡・起票の経路へ乗せる擬似ステップ（日中バッチは使わない＝見送りが正常な日がある）。
GAVE_UP_STEP = "gate_wait"
GAVE_UP_EXIT = 75          # EX_TEMPFAIL（一時的に始められなかった）

JST = timezone(timedelta(hours=9))

# 「使用中」を表す errno。Windows の LK_NBLCK は EACCES（実測）、POSIX の flock は EAGAIN。
_BUSY_ERRNOS = {errno.EACCES, errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN),
                getattr(errno, "EDEADLK", 36)}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _jst(dt: datetime) -> str:
    return dt.astimezone(JST).strftime("%m/%d %H:%M")


def lock_path(log_dir: Optional[Path] = None) -> Path:
    return (log_dir or batch_activity.LOG_DIR) / LOCK_NAME


def priority_of(log_prefix: str) -> int:
    return PRIORITY.get(log_prefix, UNKNOWN_PRIORITY)


def next_protected_start(now: datetime) -> datetime:
    """次の夜間バッチの起動時刻（UTC）。**ちょうどその時刻は「次」に含めない**（翌日のもの）。"""
    from scripts import run_nightly   # 遅延: run_nightly → batch_common → 本モジュールの順に読まれる
    hh, mm = (int(x) for x in run_nightly.TRIGGER_TIME.split(":"))
    local = now.astimezone(JST)
    cand = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if cand <= local:
        cand += timedelta(days=1)
    return cand.astimezone(timezone.utc)


def in_protected_grace(now: datetime) -> bool:
    """夜間の起動直後（`PROTECT_GRACE_MIN` の間）か。夜間は毎日起動するので直前の起動は「次」の 1 日前。"""
    last = next_protected_start(now) - timedelta(days=1)
    return last <= now < last + timedelta(minutes=PROTECT_GRACE_MIN)


def eligible(log_prefix: str, window_min: Optional[float], now: datetime) -> bool:
    """今始めてよいか（夜間を守る規則）。夜間自身と、窓を持たないもの（テスト）は常に真。"""
    if log_prefix == PROTECTED or window_min is None:
        return True
    if in_protected_grace(now):
        return False
    return now + timedelta(minutes=window_min) <= next_protected_start(now)


def eligible_from(log_prefix: str, window_min: Optional[float], now: datetime) -> datetime:
    """夜間を守る規則のうえで、最も早く始められる時刻（今が良ければ今）。

    規則に外れている間は時刻が進むほど「次の夜間」へ近づくだけなので、次に良くなるのは夜間の起動の
    猶予が明けたとき。窓が 1 日近く長いバッチは無い（最長は月次の 16 時間）。
    """
    if eligible(log_prefix, window_min, now):
        return now
    nxt = next_protected_start(now)
    last = nxt - timedelta(days=1)
    if last <= now < last + timedelta(minutes=PROTECT_GRACE_MIN):
        return last + timedelta(minutes=PROTECT_GRACE_MIN)
    return nxt + timedelta(minutes=PROTECT_GRACE_MIN)


def protected_seen(now: datetime, log_dir: Optional[Path] = None) -> bool:
    """直近の夜間の起動時刻より後に、夜間バッチが動き出したか（終わった後も真のまま）。

    `run_batch` は門に並ぶ**前に**ログを開くので、ログの更新時刻を「もう来た」の印に使う。足跡は
    終わったときにしか書かれず、実行中・待ちの印は終われば消えるので、どちらもこの判定に使えない。
    確かめられないとき（フォルダを読めない等）は来たことにする＝この規則が無いときの動きへ倒す。
    """
    last = next_protected_start(now) - timedelta(days=1)
    if last > now:
        return True                       # 直前の起動が未来＝conftest の差し替え（規則を働かせない）
    try:
        # 時刻は 1 本ずつ stat する。Windows のフォルダ一覧の更新時刻は、開いている間は古いことがある
        return any(p.stat().st_mtime >= last.timestamp()
                   for p in (log_dir or batch_activity.LOG_DIR).iterdir()
                   if _PROTECTED_LOG.fullmatch(p.name))
    except OSError:
        return True


def arrival_hold_until(log_prefix: str, window_min: Optional[float], since: datetime, now: datetime,
                       log_dir: Optional[Path] = None) -> Optional[datetime]:
    """まだ来ていない夜間を待つなら、その終わり（`since`＝門に着いた時刻から数える）。待たないなら None。"""
    if log_prefix == PROTECTED or window_min is None:
        return None
    until = since + timedelta(minutes=PROTECT_ARRIVAL_MIN)
    return None if now >= until or protected_seen(now, log_dir) else until


class _Lock:
    """門のロック 1 つ。開けなければ `OSError` を投げる（呼び出し側が開けて通す）。"""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(path, "a+b")      # noqa: SIM115 — 持っている間ずっと開いておく
        self.held = False

    def try_acquire(self) -> bool:
        """取れたら True、使用中なら False。それ以外の失敗は `OSError` のまま投げる。"""
        try:
            if os.name == "nt":
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            if e.errno in _BUSY_ERRNOS:
                return False
            raise
        self.held = True
        return True

    def close(self) -> None:
        try:
            if self.held and os.name == "nt":
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass                          # 閉じれば OS が外す
        finally:
            self.held = False
            self.fh.close()


@dataclass
class Gate:
    """門を通った結果。`outcome` は acquired / reentrant / failopen / gave_up のどれか。"""
    log_prefix: str
    outcome: str
    waited_min: float = 0.0
    reason: str = ""
    _lock: Optional[_Lock] = None

    @property
    def gave_up(self) -> bool:
        return self.outcome == "gave_up"

    def release(self) -> None:
        """持っていれば外し、「済ませた」記録も消す。何度呼んでもよい。再入の側は何もしない。"""
        global _HELD
        if self._lock is not None:
            self._lock.close()
            self._lock = None
        if _HELD is self:
            _HELD = None


# このプロセスが済ませた門（再入の判定）。開けて通した回はロックを持たないが、ここには入る（#1518）。
_HELD: Optional[Gate] = None


def held() -> Optional[Gate]:
    return _HELD


def _fail_open(log_prefix: str) -> Gate:
    """ロックを使えないので開けて通す。**済ませた門として記録する**（後の `acquire` は再入になる）。"""
    global _HELD
    _HELD = Gate(log_prefix, "failopen")
    return _HELD


def _ahead(activity: dict, mine: int) -> list[dict]:
    """自分より先に通すべき待ち手（優先が高く、今始めてよいもの）。自分のプロセスは除く。"""
    pid = os.getpid()
    return [w for w in activity.get("waiting", [])
            if w.get("pid") != pid and w.get("eligible")
            and (w.get("priority") if isinstance(w.get("priority"), int) else UNKNOWN_PRIORITY) < mine]


def _reason(*, fits: bool, hold: Optional[datetime], ahead: list[dict], running: list[dict],
            now: datetime, window_min: Optional[float]) -> str:
    if not fits:
        if in_protected_grace(now):
            return f"夜間バッチの起動直後（{PROTECT_GRACE_MIN:.0f}分）なので、夜間が門に並ぶのを待つ"
        return (f"窓（{window_min:.0f}分）が {_jst(next_protected_start(now))} の夜間バッチまでに"
                "収まらないので、夜間バッチの後に始める")
    if hold is not None:
        return f"夜間バッチがまだ門に並んでいないので、{_jst(hold)} まで待つ"
    if ahead:
        return "優先の高い " + "・".join(w["label"] for w in ahead) + " を先に通す"
    if running:
        return "・".join(r["label"] for r in running) + " の終了待ち"
    return "他のバッチの終了待ち（実行中の印は無い）"


def _refresh_status_md(log: Callable[[str], None]) -> None:
    """状態 md（`batch_status`）を書き直す。待ち始め・見送りの時点を md に出すため。**落とさない**。"""
    try:
        import batch_status                 # 遅延: batch_status → batch_freshness → scripts.run_*
        note = batch_status.write_status_md()
    except Exception as e:                  # noqa: BLE001 — 表示のために門を止めない
        note = f"状態 md を書けない: {e}"
    if note:
        log(f"[warn] {note}")


def acquire(log_prefix: str, name: str, *, window_min: Optional[float], wait_max_min: float,
            log: Callable[[str], None], now: Callable[[], datetime] = _utcnow,
            sleep: Callable[[float], None] = time.sleep,
            log_dir: Optional[Path] = None) -> Gate:
    """門を取る。取れるまで待ち、`wait_max_min` を超えたら見送る（`Gate.gave_up`）。

    `log` はバッチのログへ 1 行書く関数。待たずに通れた回は何も書かない。
    """
    global _HELD
    if _HELD is not None:
        return Gate(log_prefix, "reentrant")
    try:
        lock = _Lock(lock_path(log_dir))
    except OSError as e:
        log(f"[warn] 門のロックを開けない（待ち合わせずに走る）: {e}")
        return _fail_open(log_prefix)

    mine = priority_of(log_prefix)
    since = now()
    give_up_at = since + timedelta(minutes=max(0.0, wait_max_min))
    marker = batch_activity.WaitingMarker(
        batch_activity.waiting_path(log_prefix, log_dir), POLL_SEC,
        warn=lambda msg: log(f"[warn] {msg}"))
    started_waiting = False
    try:
        marker.write(since=since, label=name, priority=mine,
                     eligible=(eligible(log_prefix, window_min, since) and
                               arrival_hold_until(log_prefix, window_min, since, since, log_dir) is None),
                     waiting_for=[],
                     reason=f"同時に起きたバッチとの整列（{SETTLE_SEC:.0f}秒）",
                     give_up_at=give_up_at)
        if SETTLE_SEC > 0:
            sleep(SETTLE_SEC)
        while True:
            t = now()
            # 待ち印より**先に**夜間のログを見る。夜間はログを開いた直後に待ち印を書くので、この順なら
            # 「来たと分かったのに待ち印が見えない」隙間がほぼ無い（逆の順だと追い越しうる）
            hold = arrival_hold_until(log_prefix, window_min, since, t, log_dir)
            activity = batch_activity.read_activity(t, log_dir)
            running = activity.get("running", [])
            fits = eligible(log_prefix, window_min, t)
            ok_now = fits and hold is None
            ahead = _ahead(activity, mine)
            if ok_now and not ahead:
                try:
                    got = lock.try_acquire()
                except OSError as e:
                    marker.clear()
                    lock.close()
                    log(f"[warn] 門のロックを取れない（待ち合わせずに走る）: {e}")
                    return _fail_open(log_prefix)
                if got:
                    marker.clear()
                    waited = (t - since).total_seconds() / 60.0
                    if started_waiting:
                        log(f"[{_iso(t)}] 待機終了（{name}）: {waited:.0f}分待った")
                    gate = Gate(log_prefix, "acquired", waited, _lock=lock)
                    _HELD = gate
                    return gate
            reason = _reason(fits=fits, hold=hold, ahead=ahead, running=running, now=t,
                             window_min=window_min)
            # 夜間を守る規則で始められる時刻が待ち上限より後なら、待っても無駄なので今見送る
            # （昼に手で叩いた日中バッチを 1 時間待たせてから見送らない）
            opens = t if ok_now else eligible_from(log_prefix, window_min, hold or t)
            if t >= give_up_at or opens > give_up_at:
                marker.clear()
                lock.close()
                waited = (t - since).total_seconds() / 60.0
                if t >= give_up_at:
                    log(f"[{_iso(t)}] 見送り（{name}）: {waited:.0f}分待っても始められなかった"
                        f"（上限 {wait_max_min:.0f}分・{reason}）")
                else:
                    log(f"[{_iso(t)}] 見送り（{name}）: {reason}。始められるのは {_jst(opens)} 以降で、"
                        f"待ち上限（{wait_max_min:.0f}分）の外")
                _refresh_status_md(log)
                return Gate(log_prefix, "gave_up", waited, reason)
            fresh_wait = not started_waiting
            if not started_waiting:
                started_waiting = True
                log(f"[{_iso(since)}] 待機開始（{name}）: {reason}（見送りは {_jst(give_up_at)} JST）")
            marker.write(since=since, label=name, priority=mine, eligible=ok_now,
                         waiting_for=[r["label"] for r in running], reason=reason,
                         give_up_at=give_up_at)
            if fresh_wait:
                _refresh_status_md(log)
            sleep(POLL_SEC)
    except BaseException:
        marker.clear()
        lock.close()
        raise


def describe(log_prefix: str, window_min: Optional[float], now: Optional[datetime] = None,
             log_dir: Optional[Path] = None) -> str:
    """ドライラン用。待たずに「いま門の前に立ったらどうなるか」だけを 1 行で返す（ロックは試すだけ）。"""
    t = now or _utcnow()
    hold = arrival_hold_until(log_prefix, window_min, t, t, log_dir)
    activity = batch_activity.read_activity(t, log_dir)
    running = activity.get("running", [])
    ahead = _ahead(activity, priority_of(log_prefix))
    fits = eligible(log_prefix, window_min, t)
    free = None
    if _HELD is None:
        try:
            probe = _Lock(lock_path(log_dir))
            try:
                free = probe.try_acquire()
            finally:
                probe.close()
        except OSError:
            free = None
    if fits and hold is None and not ahead and free is not False and not running:
        state = "空き（すぐ始められる）" if free else "ロックを確かめられない（実走では待ち合わせずに走る）"
        return f"門: {state}"
    return "門: " + _reason(fits=fits, hold=hold, ahead=ahead, running=running, now=t,
                            window_min=window_min) + "（実走ではここで待つ）"
