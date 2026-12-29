"""collection_jobs.py（収集ジョブ registry）の単体テスト。

候補2「収集ジョブを1モジュールへ集約」の状態遷移を HTTP なしで固定する:
  - JobState の log_seq 累積／切り捨て
  - start の running ガード・force・progress/cancel 注入・例外時の error append と running 解除
  - request_cancel / snapshot / SSE 差分 / スロット独立性
  - 終わり方（outcome）と、強制再開した後の古い実行の扱い（#1618）
"""
import asyncio
import os
import sys

import pytest
from fastapi import BackgroundTasks, HTTPException

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from collection_jobs import CollectionJobs, JobFailed, JobRun, JobState, _sse_stream, _LOG_MAX


def _run_bg(bg: BackgroundTasks) -> None:
    """BackgroundTasks に積まれた _runner を同期テストから実行する。"""
    asyncio.run(bg())


class TestJobState:
    def test_append_log_increments_seq(self):
        st = JobState()
        st.append_log("a")
        st.append_log("b")
        assert st.log == ["a", "b"]
        assert st.log_seq == 2

    def test_append_log_truncates_but_seq_keeps_counting(self):
        st = JobState()
        for i in range(_LOG_MAX + 50):
            st.append_log(str(i))
        assert len(st.log) == _LOG_MAX
        assert st.log_seq == _LOG_MAX + 50          # 切り捨て後も seq は単調増加
        assert st.log[-1] == str(_LOG_MAX + 49)

    def test_reset_for_run(self):
        st = JobState(running=False, progress=5, total=9, cancel_requested=True)
        st.log = ["x"]
        st.log_seq = 1
        st.reset_for_run()
        assert st.running is True
        assert st.progress == 0 and st.total == 0
        assert st.log == [] and st.log_seq == 0 and st.cancel_requested is False


class TestStart:
    def test_busy_guard_raises_400(self):
        jobs = CollectionJobs()
        jobs.state("j").running = True
        bg = BackgroundTasks()

        async def body(progress, cancel):
            ...

        with pytest.raises(HTTPException) as ei:
            jobs.start("j", bg, body, busy_message="busy")
        assert ei.value.status_code == 400

    def test_force_bypasses_guard(self):
        jobs = CollectionJobs()
        jobs.state("j").running = True
        bg = BackgroundTasks()
        ran = []

        async def body(progress, cancel):
            ran.append(True)

        jobs.start("j", bg, body, busy_message="busy", force=True)
        _run_bg(bg)
        assert ran == [True]
        assert jobs.is_running("j") is False

    def test_body_runs_with_injected_progress_and_cancel(self):
        jobs = CollectionJobs()
        bg = BackgroundTasks()
        seen = {}

        async def body(progress, cancel):
            seen["cancel0"] = cancel()
            progress(3, 10, "進捗")
            seen["running_mid"] = jobs.is_running("j")

        jobs.start("j", bg, body, busy_message="busy")
        assert jobs.is_running("j") is True          # reset_for_run で同期的に True
        _run_bg(bg)
        st = jobs.state("j")
        assert seen["cancel0"] is False
        assert seen["running_mid"] is True
        assert st.progress == 3 and st.total == 10
        assert st.log == ["進捗"]
        assert st.running is False                    # finally で解除

    def test_body_exception_appends_error_and_clears(self):
        jobs = CollectionJobs()
        bg = BackgroundTasks()

        async def body(progress, cancel):
            raise RuntimeError("boom")

        jobs.start("j", bg, body, busy_message="busy", error_message="[エラー] X")
        _run_bg(bg)
        st = jobs.state("j")
        assert st.running is False
        assert st.log[-1] == "[エラー] X"

    def test_cancel_visible_to_body(self):
        jobs = CollectionJobs()
        bg = BackgroundTasks()
        seen = {}

        async def body(progress, cancel):
            jobs.request_cancel("j")
            seen["after"] = cancel()

        jobs.start("j", bg, body, busy_message="busy")
        _run_bg(bg)
        assert seen["after"] is True


class TestRequestCancel:
    def test_sets_flag_and_returns_prior_running(self):
        jobs = CollectionJobs()
        jobs.state("j").running = True
        assert jobs.request_cancel("j") is True
        assert jobs.state("j").cancel_requested is True

    def test_not_running_returns_false(self):
        jobs = CollectionJobs()
        assert jobs.request_cancel("j") is False


class TestSnapshot:
    def test_shape_and_recent_slice(self):
        jobs = CollectionJobs()
        st = jobs.state("j")
        st.running = True
        st.progress = 2
        st.total = 7
        for i in range(30):
            st.append_log(str(i))
        snap = jobs.snapshot("j", recent=20)
        assert snap == {
            "running": True,
            "progress": 2,
            "total": 7,
            "outcome": "",
            "recent_logs": [str(i) for i in range(10, 30)],
        }


class TestSseStream:
    def test_breaks_when_not_running_and_emits_logs(self):
        st = JobState()
        st.running = False
        st.append_log("done")
        frames = []

        async def consume():
            async for chunk in _sse_stream(st):
                frames.append(chunk)

        asyncio.run(consume())
        assert len(frames) == 1                  # not running → 1フレームで break
        assert '"running": false' in frames[0]
        assert "done" in frames[0]


    def test_the_last_frame_is_never_dropped(self):
        """送っている間に終わっても、結果を載せた 1 通を必ず送る。落とすと、画面は接続切れと見分けられない。"""
        st = JobState()
        st.reset_for_run()
        run = JobRun(st)

        async def consume():
            frames = []
            async for chunk in _sse_stream(st):
                frames.append(chunk)
                run.finish("[エラー] X")      # 1 通目を送っている間に終わった
            return frames

        frames = asyncio.run(consume())
        assert '"running": true' in frames[0]
        assert '"outcome": "error"' in frames[-1] and "[エラー] X" in frames[-1]


class TestOutcome:
    """止まったことだけでなく、どう終わったかを持つ（#1618）。画面は「止まった＝成功」とみなしていた。"""

    def _run(self, body, jobs=None):
        jobs = jobs or CollectionJobs()
        bg = BackgroundTasks()
        jobs.start("j", bg, body, busy_message="busy", error_message="[エラー] X")
        assert jobs.state("j").outcome == ""       # 前の回の終わり方を持ち越さない
        _run_bg(bg)
        return jobs.state("j")

    def test_done(self):
        async def body(progress, cancel):
            assert cancel() is False
        assert self._run(body).outcome == "done"

    def test_exception_is_an_error(self):
        async def body(progress, cancel):
            raise RuntimeError("秘密")
        st = self._run(body)
        assert st.outcome == "error"
        assert st.log == ["[エラー] X"]             # 例外の文は画面へ出さない

    def test_job_failed_shows_its_own_reason(self):
        async def body(progress, cancel):
            raise JobFailed("[設定エラー] キーが未設定です")
        st = self._run(body)
        assert (st.outcome, st.log) == ("error", ["[設定エラー] キーが未設定です"])

    def test_cancelled_only_when_the_body_saw_the_request(self):
        jobs = CollectionJobs()

        async def stops(progress, cancel):
            jobs.request_cancel("j")
            assert cancel() is True

        async def never_looks(progress, cancel):
            jobs.request_cancel("j")

        assert self._run(stops, jobs).outcome == "cancelled"
        assert self._run(never_looks, jobs).outcome == "done"

    def test_an_old_run_does_not_end_the_new_one(self):
        """強制再開では、古い実行も裏で最後まで走る。その終わり・進捗・停止の印を、新しい実行に混ぜない。"""
        st = JobState()
        st.reset_for_run()
        old = JobRun(st)
        st.reset_for_run()
        new = JobRun(st)
        new.progress(1, 4, "新")
        st.cancel_requested = True
        assert old.cancel() is True
        st.cancel_requested = False
        old.progress(9, 9, "旧")
        old.finish("[エラー] 旧")
        assert (st.running, st.outcome, st.progress, st.log) == (True, "", 1, ["新"])
        new.finish()
        assert (st.running, st.outcome) == (False, "done")

    def test_force_stop_is_an_error_and_stays_so(self):
        st = JobState()
        st.reset_for_run()
        run = JobRun(st)
        st.force_stop()
        assert (st.running, st.outcome) == (False, "error")
        run.finish()
        assert st.outcome == "error"

    def test_force_stop_leaves_a_finished_job_alone(self):
        st = JobState()
        st.reset_for_run()
        JobRun(st).finish()
        st.force_stop()
        assert st.outcome == "done"


class TestIndependentSlots:
    def test_slots_do_not_interfere(self):
        jobs = CollectionJobs()
        jobs.state("a").running = True
        assert jobs.is_running("a") is True
        assert jobs.is_running("b") is False
