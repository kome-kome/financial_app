"""実行履歴の読み取り（`batch_history`）のテスト。

書き手は `scripts/batch_common.run_batch` だけ。読み手が書式を推測で持つと、書き手の文言を1つ変えた日から
画面とmdが黙って「実行なし」を出す（失敗として現れない）。だから**本物の `run_batch` に書かせてから読む**
往復で書式を縛る。手書きの行は、書き手が書かない場合（途中で消えた・前置きの注記・壊れた行）だけに使う。
"""
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import batch_history as bh  # noqa: E402
from scripts import batch_common as bc  # noqa: E402

SPEC = bc.BatchSpec(name="テストバッチ", log_prefix="nightly", key_run="k_run",
                    key_success="k_ok", job_label="test", issue_title="t {failed}",
                    headline="h")


class _FakeProc:
    def __init__(self, returncode):
        self.returncode = returncode
        self.pid = 0

    def wait(self, timeout=None):
        return self.returncode


def _run(tmp_path, monkeypatch, codes, name="nightly_20261220.log"):
    """本物の `run_batch` に、終了コード `codes` のステップを順に走らせてログを書かせる。"""
    procs = iter(codes)
    monkeypatch.setattr(bc.subprocess, "Popen", lambda argv, **kw: _FakeProc(next(procs)))
    log = tmp_path / name
    hooks = bc.Hooks(log_path=lambda: log, record_footprint=lambda results: None,
                     notify=lambda results, log: None)
    steps = [bc.Step(f"s{i + 1}", ("x",), why="t") for i in range(len(codes))]
    bc.run_batch(SPEC, steps, hooks, argv=["--no-issue"])
    return log


class TestRoundTripWithTheRealWriter:
    def test_a_successful_run_is_read_back_with_its_steps(self, tmp_path, monkeypatch):
        log = _run(tmp_path, monkeypatch, [0, 0])
        runs = bh.read_file(log, "nightly")
        assert len(runs) == 1, log.read_text(encoding="utf-8")
        r = runs[0]
        assert r.name == SPEC.name
        assert r.start and r.end and r.start <= r.end
        assert [s.name for s in r.steps] == ["s1", "s2"]
        assert [s.exit for s in r.steps] == [0, 0]
        assert all(s.minutes is not None and s.start and s.end for s in r.steps)
        assert r.outcome() == "ok"

    def test_a_failed_step_makes_the_run_failed(self, tmp_path, monkeypatch):
        r = bh.read_file(_run(tmp_path, monkeypatch, [0, 3]), "nightly")[0]
        assert [s.exit for s in r.steps] == [0, 3]
        assert r.outcome() == "failed"

    def test_a_timed_out_step_is_a_timeout_not_a_failure(self, tmp_path, monkeypatch):
        r = bh.read_file(_run(tmp_path, monkeypatch, [0, bc.TIMEOUT_EXIT]), "nightly")[0]
        assert r.outcome() == "timeout"

    def test_two_runs_in_one_file_are_kept_apart(self, tmp_path, monkeypatch):
        _run(tmp_path, monkeypatch, [0])
        log = _run(tmp_path, monkeypatch, [1])
        runs = bh.read_file(log, "nightly")
        assert [r.outcome() for r in runs] == ["ok", "failed"]
        assert [len(r.steps) for r in runs] == [1, 1]

    def test_runs_since_finds_the_run_in_the_log_dir(self, tmp_path, monkeypatch):
        today = datetime.now().strftime("%Y%m%d")      # ファイル名の日付はローカル時刻（batch_common.log_path）
        _run(tmp_path, monkeypatch, [0], name=f"nightly_{today}.log")
        runs = bh.runs_since("nightly", datetime.now(timezone.utc) - timedelta(hours=1), tmp_path)
        assert len(runs) == 1 and runs[0].outcome() == "ok"


def test_timeout_exit_matches_the_writer():
    """読み手は `scripts` を import しないので値を写している。書き手と食い違うと打ち切りが「失敗」に化ける。"""
    assert bh.TIMEOUT_EXIT == bc.TIMEOUT_EXIT


class TestLinesTheWriterDoesNotFinish:
    START = "[2026-12-20T08:20:04+00:00] 夜間バッチ開始（正本=ローカル・#503）"

    def test_a_run_without_an_end_line_is_running_or_interrupted(self):
        lines = [self.START, "[2026-12-20T08:20:06+00:00] START pipeline: 差分収集"]
        r = bh.parse_lines(lines, "nightly")[0]
        assert r.end is None
        assert r.outcome(running=True) == "running"
        assert r.outcome(running=False) == "interrupted"

    def test_notes_before_the_start_and_garbage_are_skipped(self):
        lines = ["[calendar] 今日は月次の日なので見送る", "子の出力の行", self.START,
                 "[2026-12-20T08:20:06+00:00] START s1: x", "壊れた行 END s1",
                 "[2026-12-20T08:30:06+00:00] END   s1: exit=0 (10.0分) | tail",
                 "[2026-12-20T08:30:07+00:00] 夜間バッチ終了"]
        runs = bh.parse_lines(lines, "nightly")
        assert len(runs) == 1 and runs[0].outcome() == "ok"
        assert runs[0].steps[0].minutes == 10.0

    def test_an_end_line_of_another_name_does_not_close_the_run(self):
        lines = [self.START, "[2026-12-20T08:30:07+00:00] 別のバッチ終了"]
        assert bh.parse_lines(lines, "nightly")[0].end is None

    def test_a_run_with_no_steps_is_empty(self):
        lines = [self.START, "[2026-12-20T08:20:07+00:00] 夜間バッチ終了"]
        assert bh.parse_lines(lines, "nightly")[0].outcome() == "empty"

    def test_trial_runs_are_marked(self):
        lines = ["[2026-12-20T13:30:00+00:00] 試し実行（macro_beta）開始（正本=ローカル・#503）"]
        assert bh.parse_lines(lines, "monthly_beta")[0].to_dict()["trial"] is True


def test_prefix_does_not_catch_a_longer_prefix(tmp_path):
    """`monthly_*.log` の glob は `monthly_beta_*.log` にも掛かる。接頭辞の直後が日付のものだけ読む。"""
    line = "[{t}] {n}開始（正本=ローカル・#503）\n[{t}] {n}終了\n"
    now = datetime.now(timezone.utc)
    t = now.isoformat(timespec="seconds")
    day = datetime.now().strftime("%Y%m%d")
    (tmp_path / f"monthly_{day}.log").write_text(line.format(t=t, n="月次バッチ"), encoding="utf-8")
    (tmp_path / f"monthly_beta_{day}.log").write_text(line.format(t=t, n="ベータ"), encoding="utf-8")
    runs = bh.runs_since("monthly", now - timedelta(hours=1), tmp_path)
    assert [r.name for r in runs] == ["月次バッチ"]
