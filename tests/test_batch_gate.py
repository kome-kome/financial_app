"""門（`scripts/batch_gate.py`・ADR-0090）——先に走っているバッチがあれば待ち、終わったら始める。

排他は OS のファイルロックなので、**本物の別プロセス**で確かめる（同じプロセスの中では再入の判定が
先に効いて、取り合いにならない）。置き場所は conftest が一時フォルダへ向けた `batch_activity.LOG_DIR`
で、子プロセスにはそのフォルダを引数で渡す。時刻に依存する規則（夜間を守る規則）は、時計を差し替えた
同じプロセスの中で確かめる。
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import batch_activity
import batch_freshness
import batch_history
from scripts import batch_common as bc
from scripts import batch_gate, render_sync
from scripts import run_backup, run_daytime, run_monthly, run_monthly_beta, run_monthly_m1
from scripts import run_nightly, run_render_sync

ROOT = Path(__file__).resolve().parents[1]
JST = timezone(timedelta(hours=9))
# conftest は「次の夜間」を 1 年先へ差し替える。規則そのものを確かめるテストは本物へ戻す。
REAL_NEXT_PROTECTED_START = batch_gate.next_protected_start

BATCH_MODULES = (run_nightly, run_render_sync, run_backup, run_daytime, run_monthly,
                 run_monthly_beta, run_monthly_m1)

# 門を取って `hold` 秒持ち、時刻を JSON で出す子プロセス。窓は持たせない（夜間を守る規則は時刻で
# 答えが変わるので、ここでは順番と排他だけを見る）。
CHILD = r"""
import json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import batch_activity
from scripts import batch_gate
batch_activity.LOG_DIR = Path(sys.argv[2])
batch_gate.SETTLE_SEC = 0.3
batch_gate.POLL_SEC = 0.1
prefix, hold, wait_max = sys.argv[3], float(sys.argv[4]), float(sys.argv[5])
g = batch_gate.acquire(prefix, prefix, window_min=None, wait_max_min=wait_max,
                       log=lambda s: print(json.dumps({"log": s}), flush=True))
print(json.dumps({"outcome": g.outcome, "at": time.time()}), flush=True)
if not g.gave_up:
    time.sleep(hold)
    print(json.dumps({"released": time.time()}), flush=True)
    g.release()
"""


def _spawn(log_dir: Path, prefix: str, hold: float, wait_max_min: float = 1.0) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", CHILD, str(ROOT), str(log_dir), prefix, str(hold), str(wait_max_min)],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")


def _read_until_acquired(proc: subprocess.Popen) -> dict:
    """門を取った行まで読む（取るまで待つ）。"""
    for line in proc.stdout:
        msg = json.loads(line)
        if "outcome" in msg:
            return msg
    raise AssertionError(f"子が門を取る前に終わった: {proc.stderr.read()}")


def _finish(proc: subprocess.Popen, timeout: float = 30) -> list[dict]:
    out, err = proc.communicate(timeout=timeout)
    assert proc.returncode == 0, err
    return [json.loads(x) for x in out.splitlines() if x.strip()]


def _wait_for(path: Path, timeout: float = 15.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if path.exists():
            return
        time.sleep(0.05)
    raise AssertionError(f"{path.name} が現れない")


def _log_dir() -> Path:
    d = batch_activity.LOG_DIR
    d.mkdir(parents=True, exist_ok=True)
    return d


class TestTwoProcesses:
    def test_second_batch_waits_and_starts_after_the_first_ends(self):
        """① 先に門を持つバッチがいる間、後のバッチは待ち印を出して待ち、終わった後に始める。"""
        d = _log_dir()
        a = _spawn(d, "backup", hold=2.0)
        first = _read_until_acquired(a)
        b = _spawn(d, "render_sync", hold=0.0)
        _wait_for(batch_activity.waiting_path("render_sync", d))
        mark = json.loads(batch_activity.waiting_path("render_sync", d).read_text(encoding="utf-8"))
        assert mark["priority"] == batch_gate.PRIORITY["render_sync"]
        a_msgs = [first, *_finish(a)]
        b_msgs = _finish(b)
        released = next(m["released"] for m in a_msgs if "released" in m)
        got = next(m for m in b_msgs if "outcome" in m)
        assert got["outcome"] == "acquired"
        assert got["at"] >= released, "先のバッチが門を離す前に後のバッチが始まった"
        logs = [m["log"] for m in b_msgs if "log" in m]
        assert any("待機開始（render_sync）" in x for x in logs)
        assert any("待機終了（render_sync）" in x for x in logs)
        assert not batch_activity.waiting_path("render_sync", d).exists(), "始めたのに待ち印が残っている"

    def test_nightly_goes_before_an_earlier_monthly_waiter(self):
        """② 先に並んでいた月次より、後から来た夜間（優先 1）が先に通る。"""
        d = _log_dir()
        holder = _spawn(d, "backup", hold=2.5)
        _read_until_acquired(holder)
        monthly = _spawn(d, "monthly", hold=0.5)
        _wait_for(batch_activity.waiting_path("monthly", d))
        nightly = _spawn(d, "nightly", hold=0.5)
        _wait_for(batch_activity.waiting_path("nightly", d))
        _finish(holder)
        n_at = next(m["at"] for m in _finish(nightly) if "outcome" in m)
        m_msgs = _finish(monthly)
        m_at = next(m["at"] for m in m_msgs if "outcome" in m)
        assert n_at < m_at, "優先の高い夜間より先に月次が始まった"

    def test_killing_the_holder_releases_the_gate(self):
        """④ 門を持ったプロセスが死ねば OS がロックを外し、待っていたバッチが始まる（残骸にならない）。"""
        d = _log_dir()
        a = _spawn(d, "backup", hold=120.0)
        _read_until_acquired(a)
        b = _spawn(d, "render_sync", hold=0.0)
        _wait_for(batch_activity.waiting_path("render_sync", d))
        bc.kill_tree(a)              # venv の python.exe はランチャー＝ツリーごと止める（#512）
        a.communicate(timeout=30)
        got = next(m for m in _finish(b) if "outcome" in m)
        assert got["outcome"] == "acquired"


class _Clock:
    """`acquire` に渡す時計。`sleep` で進み、進むたびに `on_sleep` を呼ぶ。"""

    def __init__(self, start: datetime, on_sleep=None):
        self.t = start
        self.on_sleep = on_sleep
        self.sleeps = 0

    def now(self) -> datetime:
        return self.t

    def sleep(self, sec: float) -> None:
        self.t += timedelta(seconds=sec)
        self.sleeps += 1
        if self.on_sleep:
            self.on_sleep(self)


def _jst(y, mo, d, h, mi) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=JST).astimezone(timezone.utc)


class TestProtectNightly:
    @pytest.fixture(autouse=True)
    def _real_rule(self, monkeypatch):
        monkeypatch.setattr(batch_gate, "next_protected_start", REAL_NEXT_PROTECTED_START)

    @pytest.mark.parametrize("prefix,window,at,expect", [
        ("nightly", 6 * 60, (17, 20), True),          # 夜間自身は規則の外
        ("daytime", 8 * 60, (8, 0), True),            # 08:00＋8時間＝16:00
        ("monthly", 16 * 60, (1, 0), True),           # 01:00＋16時間＝17:00
        ("monthly", 16 * 60, (1, 21), False),         # 17:21 に終わる＝夜間に食い込む
        ("render_sync", 60, (17, 25), False),         # 夜間の起動直後（猶予の中）
        ("render_sync", 60, (17, 30), True),          # 猶予が明けた（次の夜間は翌日）
        ("monthly", 16 * 60, (18, 0), True),          # 夜間の後＝翌 10:00 までに終わる
    ])
    def test_eligible(self, prefix, window, at, expect):
        assert batch_gate.eligible(prefix, window, _jst(2026, 12, 1, *at)) is expect

    @pytest.mark.parametrize("at,expect", [
        ((8, 0), (8, 0)),            # 今始められる
        ((13, 0), (17, 30)),         # 夜間の起動の猶予が明けてから
        ((17, 22), (17, 30)),        # 猶予の中
    ])
    def test_eligible_from(self, at, expect):
        got = batch_gate.eligible_from("daytime", 8 * 60, _jst(2026, 12, 1, *at))
        assert got == _jst(2026, 12, 1, *expect)

    def test_hand_started_daytime_at_noon_gives_up_without_waiting(self):
        """昼に手で叩いた日中（8 時間の窓が 17:20 に収まらない）は、1 時間待たせずに見送る。"""
        clock = _Clock(_jst(2026, 12, 1, 13, 0))
        lines: list[str] = []
        gate = batch_gate.acquire("daytime", "日中バッチ", window_min=8 * 60, wait_max_min=60,
                                  log=lines.append, now=clock.now, sleep=clock.sleep)
        assert gate.gave_up
        assert clock.sleeps == 0, "待っても始められないのに待った"
        assert any("12/01 17:30 以降" in x and "待ち上限（60分）の外" in x for x in lines)
        assert not batch_activity.waiting_path("daytime").exists()

    def test_an_ineligible_monthly_waits_until_after_the_nightly(self, monkeypatch):
        """③ 17:20 に間に合わない月次は `eligible: false` で待ち、夜間の起動の猶予が明けてから始める。"""
        monkeypatch.setattr(batch_gate, "POLL_SEC", 600.0)
        seen = []

        def peek(clock):
            p = batch_activity.waiting_path("monthly")
            if p.exists():
                seen.append(json.loads(p.read_text(encoding="utf-8"))["eligible"])

        clock = _Clock(_jst(2026, 12, 1, 2, 0), peek)
        lines: list[str] = []
        gate = batch_gate.acquire("monthly", "月次バッチ", window_min=16 * 60, wait_max_min=24 * 60,
                                  log=lines.append, now=clock.now, sleep=clock.sleep)
        try:
            assert gate.outcome == "acquired"
            assert clock.t >= _jst(2026, 12, 1, 17, 30), "夜間の起動の猶予の中で始めた"
            assert seen and not any(seen), "待っている間に eligible が真になっていた"
            assert any("夜間バッチの後に始める" in x for x in lines)
        finally:
            gate.release()


class TestGiveUpAndFailOpen:
    def test_gives_up_after_the_wait_limit(self):
        """⑤ 待ち上限を超えたら見送る。待ち印は消し、ロックは持たない。"""
        holder = batch_gate._Lock(batch_gate.lock_path())
        assert holder.try_acquire()
        try:
            clock = _Clock(datetime(2026, 12, 1, tzinfo=timezone.utc))
            lines: list[str] = []
            gate = batch_gate.acquire("backup", "週次バックアップ", window_min=None, wait_max_min=5,
                                      log=lines.append, now=clock.now, sleep=clock.sleep)
            assert gate.gave_up
            assert batch_gate.held() is None
            assert any(x.split("] ", 1)[-1].startswith("見送り（週次バックアップ）") for x in lines)
            assert not batch_activity.waiting_path("backup").exists()
        finally:
            holder.close()

    def test_fails_open_when_the_lock_cannot_be_opened(self, monkeypatch):
        """⑥ ロックを開けないときは警告して走る（止めて足跡も残らないより、今と同じ動きの方がまし）。"""
        def broken(path):
            raise PermissionError("denied")

        monkeypatch.setattr(batch_gate, "_Lock", broken)
        lines: list[str] = []
        gate = batch_gate.acquire("nightly", "夜間バッチ", window_min=None, wait_max_min=60,
                                  log=lines.append)
        assert gate.outcome == "failopen" and not gate.gave_up
        assert any("門のロックを開けない" in x for x in lines)

    def test_reentrant_in_the_same_process(self):
        gate = batch_gate.acquire("daytime", "日中バッチ", window_min=None, wait_max_min=0,
                                  log=lambda s: None)
        try:
            assert gate.outcome == "acquired"
            again = batch_gate.acquire("daytime", "日中バッチ", window_min=None, wait_max_min=0,
                                       log=lambda s: None)
            assert again.outcome == "reentrant"
            again.release()
            assert batch_gate.held() is gate, "再入の側が門を離した"
        finally:
            gate.release()
        assert batch_gate.held() is None


class TestRunBatchGaveUp:
    def _spec(self):
        return bc.BatchSpec(name="仮バッチ", log_prefix="x", key_run="k", key_success="ks",
                            job_label="t", issue_title="[ops] 仮: {failed}", headline="h")

    def _gave_up(self, monkeypatch):
        monkeypatch.setattr(batch_gate, "acquire",
                            lambda *a, **k: batch_gate.Gate("x", "gave_up", 5.0, "待ち"))
        monkeypatch.setattr(bc.subprocess, "Popen",
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError("ステップを始めた")))

    def test_gave_up_is_a_failure_on_the_footprint_and_issue_path(self, monkeypatch, tmp_path):
        """日中以外は、見送りを擬似ステップ `gate_wait` の失敗として足跡と起票の経路に乗せる。"""
        self._gave_up(monkeypatch)
        seen = {}
        hooks = bc.Hooks(log_path=lambda: tmp_path / "x.log",
                         record_footprint=lambda r: seen.setdefault("footprint", r) and None,
                         notify=lambda r, log: seen.setdefault("notify", r) and None)
        steps = [bc.Step("a", (sys.executable, "-c", "pass"), why="t")]
        assert bc.run_batch(self._spec(), steps, hooks, []) == 1
        assert seen["footprint"] == {batch_gate.GAVE_UP_STEP: batch_gate.GAVE_UP_EXIT}
        assert seen["notify"] == {batch_gate.GAVE_UP_STEP: batch_gate.GAVE_UP_EXIT}
        assert not batch_activity.marker_path("x").exists()

    def test_no_issue_skips_the_notice(self, monkeypatch, tmp_path):
        self._gave_up(monkeypatch)
        seen = {}
        hooks = bc.Hooks(log_path=lambda: tmp_path / "x.log",
                         record_footprint=lambda r: None,
                         notify=lambda r, log: seen.setdefault("notify", r))
        steps = [bc.Step("a", (sys.executable, "-c", "pass"), why="t")]
        assert bc.run_batch(self._spec(), steps, hooks, ["--no-issue"]) == 1
        assert "notify" not in seen


class TestDaytimeGaveUp:
    def test_gave_up_leaves_the_queue_untouched(self, monkeypatch):
        """⑦ 日中は門をキューの take より前に取る。見送った日はキューに触れず、足跡だけ残す。"""
        def boom(*a, **k):
            raise AssertionError("見送った日にキューへ触れた")

        for name in ("reclaim_inflight", "apply_schedule", "take", "write_inflight", "clear_inflight"):
            monkeypatch.setattr(run_daytime, name, boom)
        monkeypatch.setattr(run_daytime, "_take_gate",
                            lambda: batch_gate.Gate("daytime", "gave_up", 60.0, "待ち"))
        seen = []
        monkeypatch.setattr(run_daytime, "record_footprint", lambda r: seen.append(r))
        assert run_daytime.main([]) == 0
        assert seen == [{}]


class TestRenderSyncDoesNotCountWaiters:
    def test_waiting_marker_is_not_running(self):
        """⑧ 待っている印は「走っている」に数えない（数えると同期の中止判定と譲り合って止まる）。"""
        d = _log_dir()
        batch_activity.WaitingMarker(batch_activity.waiting_path("nightly", d), 30).write(
            since=datetime.now(timezone.utc), label="夜間バッチ", priority=1, eligible=True,
            waiting_for=[], reason="r", give_up_at=datetime.now(timezone.utc) + timedelta(hours=1))
        act = batch_activity.read_activity()
        assert act["running"] == [] and [w["log_prefix"] for w in act["waiting"]] == ["nightly"]
        assert render_sync.other_batches_running(act) == []

    def test_stale_waiting_marker_is_ignored(self):
        d = _log_dir()
        old = datetime.now(timezone.utc) - timedelta(hours=2)
        p = batch_activity.waiting_path("nightly", d)
        p.write_text(json.dumps({"pid": 1, "since": old.isoformat(), "heartbeat_at": old.isoformat(),
                                 "heartbeat_sec": 30, "priority": 1, "eligible": True}),
                     encoding="utf-8")
        assert batch_activity.read_activity()["waiting"] == []


class TestLogLinesRoundTrip:
    """門が書く行を `batch_history` が読む（書式の変更が画面の「待った区間」を黙って消さないように）。"""

    def test_waited_then_started(self):
        holder = batch_gate._Lock(batch_gate.lock_path())
        assert holder.try_acquire()

        def free_after_two(clock):
            if clock.sleeps == 2:
                holder.close()

        clock = _Clock(datetime(2026, 12, 1, 8, 20, tzinfo=timezone.utc), free_after_two)
        lines: list[str] = []
        gate = batch_gate.acquire("render_sync", "Render 用の写しの同期", window_min=None,
                                  wait_max_min=60, log=lines.append, now=clock.now, sleep=clock.sleep)
        gate.release()
        lines.append(f"[{clock.t.isoformat(timespec='seconds')}] Render 用の写しの同期開始（正本=ローカル・#503）")
        runs = batch_history.parse_lines(lines, "render_sync")
        assert len(runs) == 1
        assert runs[0].waited_from == datetime(2026, 12, 1, 8, 20, tzinfo=timezone.utc)
        assert runs[0].to_dict()["waited_from"] == "2026-12-01T08:20:00+00:00"

    def test_gave_up_is_one_run(self):
        holder = batch_gate._Lock(batch_gate.lock_path())
        assert holder.try_acquire()
        try:
            clock = _Clock(datetime(2026, 12, 1, 8, 20, tzinfo=timezone.utc))
            lines: list[str] = []
            gate = batch_gate.acquire("backup", "週次バックアップ", window_min=None, wait_max_min=2,
                                      log=lines.append, now=clock.now, sleep=clock.sleep)
            assert gate.gave_up
        finally:
            holder.close()
        runs = batch_history.parse_lines(lines, "backup")
        assert [r.outcome() for r in runs] == ["gave_up"]
        assert runs[0].name == "週次バックアップ" and runs[0].steps == []


class TestPriorityRegistry:
    """バッチを足したら `batch_gate.PRIORITY` へ 1 行・SPEC に窓と待ち上限（登録表の共通形）。"""

    def test_every_batch_spec_has_a_priority(self):
        prefixes = {m.SPEC.log_prefix for m in BATCH_MODULES}
        assert prefixes == set(batch_gate.PRIORITY), "PRIORITY と BatchSpec の log_prefix が食い違う"
        assert len(set(batch_gate.PRIORITY.values())) == len(batch_gate.PRIORITY), "優先が重なっている"

    def test_protected_is_the_nightly_batch(self):
        assert batch_gate.PROTECTED == run_nightly.SPEC.log_prefix
        assert batch_gate.PRIORITY[batch_gate.PROTECTED] == min(batch_gate.PRIORITY.values())

    @pytest.mark.parametrize("mod", BATCH_MODULES, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
    def test_spec_carries_window_and_wait(self, mod):
        assert mod.SPEC.window_min == mod.WINDOW_MIN
        assert mod.SPEC.wait_max_min == mod.WAIT_MAX_MIN

    @pytest.mark.parametrize("mod", BATCH_MODULES, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
    def test_watchdog_threshold_includes_the_wait(self, mod):
        """足跡は待った分だけ遅れて書かれる。閾値に待ちを足さないと、正常に待った回で鳴る。"""
        w = next(w for w in batch_freshness.WATCHED if w.log_prefix == mod.SPEC.log_prefix)
        assert w.wait_min == mod.WAIT_MAX_MIN
        assert w.stale_h == w.cadence_h + (mod.WINDOW_MIN + mod.WAIT_MAX_MIN) / 60.0

    def test_every_watched_batch_except_the_watchdog_goes_through_the_gate(self):
        gated = {m.SPEC.log_prefix for m in BATCH_MODULES}
        assert {w.log_prefix for w in batch_freshness.WATCHED} - gated == {"watchdog"}


class TestDescribe:
    def test_free(self):
        assert batch_gate.describe("nightly", None) == "門: 空き（すぐ始められる）"

    def test_busy(self):
        holder = batch_gate._Lock(batch_gate.lock_path())
        assert holder.try_acquire()
        try:
            assert "他のバッチの終了待ち" in batch_gate.describe("render_sync", None)
        finally:
            holder.close()
