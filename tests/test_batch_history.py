"""実行履歴の読み取り（`batch_history`）のテスト。

書き手は `scripts/batch_common.run_batch` だけ。読み手が書式を推測で持つと、書き手の文言を1つ変えた日から
画面とmdが黙って「実行なし」を出す（失敗として現れない）。だから**本物の `run_batch` に書かせてから読む**
往復で書式を縛る。手書きの行は、書き手が書かない場合（途中で消えた・前置きの注記・壊れた行）だけに使う。
"""
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone

from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import batch_history as bh  # noqa: E402
from scripts import batch_common as bc  # noqa: E402
from scripts import batch_gate  # noqa: E402
from tests.batch_log_samples import QUARANTINED_ONE, QUARANTINED_THREE  # noqa: E402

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

    def test_a_step_rerun_in_wsl_counts_by_its_last_result(self, tmp_path, monkeypatch):
        """部品を止められた段は WSL2 で回し直すので、同じ名前の段が1回の実行に2回出る（#1602）。"""
        block = "BLOCKED-BY-POLICY"
        monkeypatch.setattr(bc.jax_import_guard, "block_message", lambda: block)
        outcomes = []
        for codes in ([1, 0], [1, 5]):
            procs = iter(codes)

            def popen(argv, **kw):
                kw["stdout"].write(block + "\n")
                kw["stdout"].flush()
                return _FakeProc(next(procs))

            monkeypatch.setattr(bc.subprocess, "Popen", popen)
            log = tmp_path / f"nightly_2026122{len(outcomes)}.log"
            hooks = bc.Hooks(log_path=lambda: log, record_footprint=lambda results: None,
                             notify=lambda results, log: None)
            bc.run_batch(SPEC, [bc.Step("s1", ("x", "a.py"), why="t", wsl_fallback=True)], hooks, argv=["--no-issue"])
            r = bh.read_file(log, "nightly")[0]
            assert [(s.name, s.exit) for s in r.steps] == [("s1", codes[0]), ("s1", codes[1])], "1回目の失敗を隠した"
            assert bc.WSL_RERUN_MARK in log.read_text(encoding="utf-8")
            outcomes.append(r.outcome())
        assert outcomes == ["ok", "failed"]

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


class TestSecondAttemptGaveUp:
    """走っている間に、手で叩いた同じバッチの 2 本目が門で見送る（#1517）。2 本は同じログへ書く。"""

    @staticmethod
    def _second_attempt(log):
        """2 本目を本物の門で待たせて見送らせる。別プロセスの代わりに、再入の印だけを外して叩く。"""
        t = [datetime.now(timezone.utc)]

        def sleep(sec):
            t[0] += timedelta(seconds=sec)

        held, batch_gate._HELD = batch_gate._HELD, None
        try:
            assert held is not None and held.outcome == "acquired"      # 1 本目が門を持っている
            with bc.Runner(log) as runner:
                gate = batch_gate.acquire(SPEC.log_prefix, SPEC.name, window_min=None, wait_max_min=2,
                                          log=runner.write, now=lambda: t[0], sleep=sleep)
            assert gate.gave_up
        finally:
            batch_gate._HELD = held

    def _run_with_a_second_attempt(self, tmp_path, monkeypatch, codes, during):
        """`during` 番目（1 始まり）のステップの最中に 2 本目を叩く。"""
        log = tmp_path / "nightly_20261220.log"
        original, seen = _FakeProc.wait, []

        def wait(proc, timeout=None):
            seen.append(proc)
            if len(seen) == during:
                self._second_attempt(log)
            return original(proc, timeout)

        monkeypatch.setattr(_FakeProc, "wait", wait)
        return bh.read_file(_run(tmp_path, monkeypatch, codes, name=log.name), "nightly")

    def test_the_running_run_keeps_its_steps_and_its_end(self, tmp_path, monkeypatch):
        runs = self._run_with_a_second_attempt(tmp_path, monkeypatch, [0, 0], during=1)
        assert [r.outcome() for r in runs] == ["ok", "gave_up"]
        first, second = runs
        assert [(s.name, s.exit) for s in first.steps] == [("s1", 0), ("s2", 0)]
        assert first.end is not None and first.waited_from is None
        assert second.steps == [] and second.waited_from == second.start < second.end

    def test_a_failure_after_the_gave_up_line_is_still_a_failure(self, tmp_path, monkeypatch):
        """見送りの後で落ちたステップも 1 本目のもの（捨てると「途中で消えた」に化ける）。"""
        runs = self._run_with_a_second_attempt(tmp_path, monkeypatch, [0, 3], during=1)
        assert [r.outcome() for r in runs] == ["failed", "gave_up"]


def _write_quarantine_line(monkeypatch, capsys, by_param) -> str:
    """本物の `macro_beta_inference.main` を不合格の診断で通し、標準エラーへ出た行を返す（重い推論だけ代役）。"""
    import database
    import macro_beta_inference as mbi

    result = mbi.InferenceResult(
        run_id="mb_test", snapshot_date="2027-01-02", selected_factors=["f0"], loadings={}, alpha={}, mu_pred={},
        factor_cov=[[1.0]],
        diagnostics={"n_divergences": 0, "by_param": {k: {"n": 10, "r_hat_p99": v} for k, v in by_param.items()}})
    saved = []
    capsys.readouterr()
    with monkeypatch.context() as m:
        m.setattr(database, "SessionLocal", MagicMock)
        m.setattr(mbi, "assert_persist_schema", lambda db: None)
        m.setattr(mbi, "run_inference", lambda **kw: result)
        m.setattr(mbi, "persist", lambda db, res, status=None: saved.append(status))
        m.setattr(sys, "argv", ["macro_beta_inference.py", "--r-hat-threshold", "1.05"])
        # 行頭の書式（`ERROR:macro_beta_inference:`）は main の basicConfig が決める。pytest の受け口を外して本物に書かせる
        m.setattr(logging.root, "handlers", [])
        m.setattr(logging.root, "level", logging.root.level)
        with pytest.raises(SystemExit) as stop:
            mbi.main()
    assert stop.value.code == 1 and saved == [database.MACRO_BETA_STATUS_QUARANTINED]
    return capsys.readouterr().err


def _run_children(tmp_path, monkeypatch, children):
    """本物の `run_batch` に、`(出す文字列, 終了コード)` の子を順に走らせる。(実行, ログ, 足跡と起票へ渡った結果, 戻り値)"""
    todo, handed = iter(children), []

    def popen(argv, **kw):
        text, code = next(todo)
        kw["stdout"].write(text + "\n")
        kw["stdout"].flush()
        return _FakeProc(code)

    monkeypatch.setattr(bc.subprocess, "Popen", popen)
    log = tmp_path / "nightly_20270102.log"
    hooks = bc.Hooks(log_path=lambda: log, record_footprint=lambda results: handed.append(dict(results)),
                     notify=lambda results, log: handed.append(dict(results)))
    steps = [bc.Step(f"s{i + 1}", ("x",), why="t") for i in range(len(children))]
    failed = bc.run_batch(SPEC, steps, hooks, argv=[])
    return bh.read_file(log, "nightly")[0], log.read_text(encoding="utf-8"), handed, failed


class TestFinishedButNotAccepted:
    """計算は終わったが収束ゲートで不採用（#609）の回を、途中で落ちた回と見分ける（#1632）。"""
    REAL_LINE = next(x for x in QUARANTINED_ONE[1].splitlines() if x.startswith("ERROR:"))

    @pytest.mark.parametrize("sample, over", [
        (QUARANTINED_ONE, {"alpha": 1.0701}),
        (QUARANTINED_THREE, {"alpha": 1.1843, "mu_universe": 1.0837, "beta": 1.079}),
    ], ids=["one", "three"])
    def test_the_real_logs(self, sample, over):
        runs = bh.parse_lines(sample[1].splitlines(), "monthly_beta", file=sample[0])
        assert [r.outcome() for r in runs] == ["quarantined"]
        smoke, beta = runs[0].to_dict()["steps"]
        assert smoke["quarantine"] is None
        assert beta["exit"] == 1 and beta["quarantine"] == {"threshold": 1.05, "over": over}

    def test_without_the_line_the_same_log_is_a_failure(self):
        lines = [x for x in QUARANTINED_ONE[1].splitlines() if x != self.REAL_LINE]
        run = bh.parse_lines(lines, "monthly_beta")[0]
        assert run.outcome() == "failed" and run.to_dict()["steps"][1]["quarantine"] is None

    def test_round_trip_with_the_real_writers(self, tmp_path, monkeypatch, capsys):
        """隔離の行も終わりの一覧も本物に書かせる。文言を変えると画面が黙って「失敗」へ戻る。"""
        text = _write_quarantine_line(monkeypatch, capsys, {"alpha": 1.07012, "beta": 1.0601, "mu_universe": 1.01})
        run, log, handed, failed = _run_children(tmp_path, monkeypatch, [(text, 1)])
        assert run.outcome() == "quarantined"
        assert run.steps[0].quarantine == {"threshold": 1.05, "over": {"alpha": 1.0701, "beta": 1.0601}}
        assert f"  FAILED s1 (exit=1)  [{bc.QUARANTINE_MARK}" in log
        # 見せ方だけを変える: 足跡・起票へ渡る結果と戻り値は、ただの失敗と同じ
        assert handed == [{"s1": 1}, {"s1": 1}] and failed == 1

    @pytest.mark.parametrize("children, outcome, marked", [
        ([(REAL_LINE, 1), ("boom", 3)], "failed", ["s1"]),               # 本当に落ちた段があれば失敗
        ([(REAL_LINE, 1), ("slow", bc.TIMEOUT_EXIT)], "quarantined", ["s1"]),
        ([(REAL_LINE, bc.TIMEOUT_EXIT)], "timeout", []),
        ([(REAL_LINE, 0), ("boom", 1)], "failed", []),                   # 前の段の行を、後の段のものにしない
        ([("boom", 1)], "failed", []),
    ])
    def test_only_the_step_that_wrote_the_line_counts(self, tmp_path, monkeypatch, children, outcome, marked):
        run, log, _, _ = _run_children(tmp_path, monkeypatch, children)
        assert run.outcome() == outcome
        assert [s.name for s in run.steps if s.quarantined] == marked
        assert [x.split()[1] for x in log.splitlines() if bc.QUARANTINE_MARK in x] == marked

    @pytest.mark.parametrize("over", ["{'alpha': nan}", "{'alpha': inf}", "{}", "{'alpha'", "なし"])
    def test_unreadable_values_still_say_not_accepted(self, over):
        """値が読めなくても「不採用」とは出す。`nan` をそのまま返すと API が JSON にできず画面ごと落ちる。"""
        line = self.REAL_LINE.replace("{'alpha': 1.0701}", over)
        assert line != self.REAL_LINE
        run = bh.parse_lines([line if x == self.REAL_LINE else x for x in QUARANTINED_ONE[1].splitlines()], "m")[0]
        assert run.outcome() == "quarantined" and run.steps[1].quarantine["over"] == {}
        json.dumps(run.to_dict(), allow_nan=False)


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
