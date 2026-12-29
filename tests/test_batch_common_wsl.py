"""scripts/batch_common.py の WSL2 で起動するステップ（`Step.runner`）— #1316・ADR-0080。

Smart App Control が Windows の jaxlib を止め続けたので、jax を使う仕事は WSL2 の venv で回す。守る境界は3つ:

1. **argv**: リポジトリ直下を cwd にし、`$HOME` の venv の python へ引数をそのまま渡す（ユーザー名を書かない）
2. **環境変数**: 締切（`FINAPP_STEP_DEADLINE_UTC`）などは `WSLENV` に載せないと Linux 側へ届かない。時刻帯は JST
3. **打ち切り**: `wsl.exe` を落としても Linux 側の計算は残りうるので、ディストリビューションごと止める

4. **回し直し**（#1602）: Windows の段が部品を止められて落ちたときだけ、WSL2 で1回だけ回し直す。足跡も同じ

`wsl.exe` は CI（ubuntu）に無いので、subprocess はすべて差し替える。本物の WSL での確認は PR の検証で行う。
"""
import builtins
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts import batch_common as bc  # noqa: E402


class TestWslPath:
    def test_drive_path_becomes_mnt(self):
        assert bc.to_wsl_path(r"C:\Users\u\.local\bin\financial_app") == "/mnt/c/Users/u/.local/bin/financial_app"

    def test_forward_slashes_and_trailing_separator(self):
        assert bc.to_wsl_path("D:/data/x/") == "/mnt/d/data/x"

    def test_drive_root(self):
        assert bc.to_wsl_path("C:\\") == "/mnt/c"

    def test_posix_path_is_left_alone(self):
        """CI（ubuntu）の ROOT は POSIX のパス。壊さずに返す。"""
        assert bc.to_wsl_path("/home/runner/work/repo") == "/home/runner/work/repo"


class TestWslArgv:
    ARGS = ("-m", "scripts.measure_transformer", "--prereg", "docs/prereg/m7 transformer.md")

    def test_runs_the_venv_python_with_the_arguments_untouched(self):
        argv = bc.wsl_argv(self.ARGS, root=r"C:\repo")
        assert argv[:6] == ("wsl.exe", "-d", bc.WSL_DISTRO, "--cd", "/mnt/c/repo", "--exec")
        # 引数はシェルに解釈させない（空白を含んでも 1 つのまま）
        assert argv[-len(self.ARGS):] == self.ARGS

    def test_python_is_resolved_from_home_not_a_hardcoded_user(self):
        """公開リポジトリなので Linux のユーザー名を書かない。`--exec` は `~` を展開しないので `$HOME` を sh で解く。"""
        argv = bc.wsl_argv(self.ARGS, root=r"C:\repo")
        sh = argv.index("sh")
        assert argv[sh + 1] == "-c"
        script = argv[sh + 2]
        assert f'"$HOME/{bc.WSL_VENV}/bin/python" "$@"' in script and script.startswith("exec ")
        assert "~" not in script and "/home/" not in script

    def test_default_root_is_the_repository(self):
        assert bc.wsl_argv(())[4] == bc.to_wsl_path(bc.ROOT)


class TestWslEnv:
    BASE = {
        bc.ENV_DEADLINE: "2026-11-30T05:23:00+00:00",
        "FINAPP_DB_TARGET": "local",
        "FINAPP_JOB": "daytime-local",
        "PYTHONUNBUFFERED": "1",
        "PYTHONIOENCODING": "utf-8",
        "PATH": r"C:\Windows",
        "DATABASE_URL_LOCAL": "secret",
    }

    def _names(self, env):
        return {x.split("/")[0] for x in env["WSLENV"].split(":") if x}

    def test_deadline_and_job_labels_reach_linux(self):
        names = self._names(bc.wsl_env(self.BASE))
        assert {bc.ENV_DEADLINE, "FINAPP_DB_TARGET", "FINAPP_JOB",
                "PYTHONUNBUFFERED", "PYTHONIOENCODING", "TZ"} <= names

    def test_timezone_is_jst(self):
        """Linux の既定は UTC。08:00 JST は前日の 23:00 UTC で、「今日」を使うコードが期を取り違える。"""
        assert bc.wsl_env(self.BASE)["TZ"] == "Asia/Tokyo"

    def test_windows_only_and_secret_variables_are_not_forwarded(self):
        """PATH を渡すと Linux の PATH が壊れる。接続文字列は Linux 側で .env から読む（環境変数で運ばない）。"""
        names = self._names(bc.wsl_env(self.BASE))
        assert "PATH" not in names and "DATABASE_URL_LOCAL" not in names

    def test_existing_wslenv_is_kept_and_not_duplicated(self):
        env = dict(self.BASE, WSLENV="USERPROFILE/p:FINAPP_JOB/u")
        parts = bc.wsl_env(env)["WSLENV"].split(":")
        assert parts[:2] == ["USERPROFILE/p", "FINAPP_JOB/u"]
        assert [p.split("/")[0] for p in parts].count("FINAPP_JOB") == 1

    def test_input_is_not_mutated(self):
        env = dict(self.BASE)
        bc.wsl_env(env)
        assert env == self.BASE

    def test_git_in_wsl_counts_line_endings_like_windows(self):
        """作業ツリーは Git for Windows が CRLF で書く。WSL の git が `core.autocrlf` を知らないと全ファイルを
        変更と数え、`code_version` が常に `+dirty` になる（#1343）。設定は環境変数で渡し、`WSLENV` に載せる。"""
        out = bc.wsl_env(self.BASE)
        assert (out["GIT_CONFIG_COUNT"], out["GIT_CONFIG_KEY_0"], out["GIT_CONFIG_VALUE_0"]) == \
            ("1", "core.autocrlf", "true")
        assert {"GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"} <= self._names(out)
        assert {f"{k}/u" for k in ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0")} <= \
            set(out["WSLENV"].split(":"))

    def test_existing_git_config_is_kept_and_extended(self):
        """人が既に `GIT_CONFIG_COUNT` で渡している設定は消さず、その番号の後ろへ続ける。"""
        env = dict(self.BASE, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="safe.directory",
                   GIT_CONFIG_VALUE_0="*")
        out = bc.wsl_env(env)
        assert out["GIT_CONFIG_COUNT"] == "2"
        assert (out["GIT_CONFIG_KEY_0"], out["GIT_CONFIG_VALUE_0"]) == ("safe.directory", "*")
        assert (out["GIT_CONFIG_KEY_1"], out["GIT_CONFIG_VALUE_1"]) == ("core.autocrlf", "true")
        assert {"GIT_CONFIG_KEY_0", "GIT_CONFIG_KEY_1", "GIT_CONFIG_VALUE_1"} <= self._names(out)

    def test_pytensor_compiles_no_c_in_wsl(self):
        """WSL の Python には共有の libpython が無く、PyTensor の C 拡張はリンクで落ちる（#1352）。
        `cxx` を空にして Windows（g++ 無し）と同じ条件で回す。`WSLENV` に載らないと Linux 側へ届かない。"""
        out = bc.wsl_env(self.BASE)
        assert out["PYTENSOR_FLAGS"] == "cxx="
        assert "PYTENSOR_FLAGS/u" in out["WSLENV"].split(":")

    def test_existing_pytensor_flags_are_kept(self):
        """人が渡した値は消さない（その値で compile が通るかは deps_smoke が確かめる）。"""
        out = bc.wsl_env(dict(self.BASE, PYTENSOR_FLAGS="cxx=,floatX=float64"))
        assert out["PYTENSOR_FLAGS"] == "cxx=,floatX=float64"
        assert "PYTENSOR_FLAGS" in self._names(out)


class TestTerminateWsl:
    def test_terminates_the_whole_distribution(self):
        calls = []
        bc.terminate_wsl(run=lambda argv, **kw: calls.append(argv))
        assert calls == [["wsl.exe", "--terminate", bc.WSL_DISTRO]]

    def test_a_failure_is_reported_not_raised(self):
        said = []

        def boom(argv, **kw):
            raise FileNotFoundError("wsl.exe")

        bc.terminate_wsl(echo=said.append, run=boom)
        assert said and "wsl --terminate" in said[0]


# ── Runner を通したときの振る舞い ─────────────────────────────────────────────

class _Proc:
    """`wait` が `hang` 回だけ TimeoutExpired を投げ、その後は `returncode` を返す偽プロセス。"""

    pid = 4242
    stdout = None

    def __init__(self, hang=0, returncode=0):
        self.hang, self.returncode, self.killed = hang, returncode, False

    def wait(self, timeout=None):
        if self.killed:
            return -9
        if self.hang:
            self.hang -= 1
            raise subprocess.TimeoutExpired("x", timeout)
        return self.returncode


def _run(tmp_path, monkeypatch, step, proc, heartbeat_sec=30.0):
    seen = {}

    def popen(argv, **kw):
        seen["argv"], seen["env"] = argv, kw["env"]
        return proc

    terminated = []
    monkeypatch.setattr(bc.subprocess, "Popen", popen)
    monkeypatch.setattr(bc, "kill_tree", lambda p, echo=None: setattr(p, "killed", True))
    monkeypatch.setattr(bc, "terminate_wsl", lambda echo=None, run=None: terminated.append(True))
    log = tmp_path / "d.log"
    with bc.Runner(log, echo=lambda _: None, heartbeat_sec=heartbeat_sec) as r:
        code = r.run(step)
    return code, seen, terminated, log.read_text(encoding="utf-8")


def _wsl_step(**kw):
    return bc.Step("m7_transformer", bc.wsl_argv(("-m", "scripts.measure_transformer")),
                   why="test", runner=bc.RUNNER_WSL, **kw)


class TestRunnerWithWslSteps:
    def test_the_deadline_is_forwarded_through_wslenv(self, tmp_path, monkeypatch):
        _, seen, _, _ = _run(tmp_path, monkeypatch, _wsl_step(budget_min=30), _Proc())
        env = seen["env"]
        assert bc.ENV_DEADLINE in env
        assert f"{bc.ENV_DEADLINE}/u" in env["WSLENV"].split(":")
        assert env["TZ"] == bc.WSL_TZ

    def test_native_steps_get_no_wsl_variables(self, tmp_path, monkeypatch):
        monkeypatch.delenv("WSLENV", raising=False)
        monkeypatch.delenv("TZ", raising=False)
        monkeypatch.delenv("PYTENSOR_FLAGS", raising=False)
        step = bc.Step("x", ("py", "-m", "x"), why="test", budget_min=30)
        _, seen, _, _ = _run(tmp_path, monkeypatch, step, _Proc())
        assert "WSLENV" not in seen["env"] and "TZ" not in seen["env"]
        assert "PYTENSOR_FLAGS" not in seen["env"]      # Windows の venv の運用は変えない（#1352）

    def test_timeout_terminates_the_linux_side_too(self, tmp_path, monkeypatch):
        """`wsl.exe` を落としても Linux 側の計算は残りうる。残ると翌日の仕事と並走する。"""
        code, _, terminated, text = _run(tmp_path, monkeypatch, _wsl_step(budget_min=0), _Proc(hang=10**6))
        assert code == bc.TIMEOUT_EXIT
        assert terminated == [True]
        assert "TIMEOUT m7_transformer" in text

    def test_native_timeout_does_not_touch_wsl(self, tmp_path, monkeypatch):
        step = bc.Step("x", ("py", "-m", "x"), why="test", budget_min=0)
        code, _, terminated, _ = _run(tmp_path, monkeypatch, step, _Proc(hang=10**6))
        assert code == bc.TIMEOUT_EXIT and terminated == []

    def test_heartbeat_does_not_claim_a_windows_side_memory_number(self, tmp_path, monkeypatch):
        """Windows 側のツリーには中継の wsl.exe しか見えない。その小さい値を実測として出さない。"""
        monkeypatch.setattr(bc, "_mem_line", lambda pid=None: "mem SHOULD-NOT-APPEAR")
        _, _, _, text = _run(tmp_path, monkeypatch, _wsl_step(), _Proc(hang=1), heartbeat_sec=0.01)
        beat = [x for x in text.splitlines() if x.startswith(bc.HEARTBEAT_MARK)]
        assert beat and "WSL 内" in beat[0] and "SHOULD-NOT-APPEAR" not in beat[0]


def test_steps_default_to_native():
    """印の無いステップは Windows で走り、部品を止められても環境を替えない（日中枠の計測が比べる相手を守る）。"""
    step = bc.Step("x", ("py",), why="t")
    assert step.runner == bc.RUNNER_NATIVE and step.wsl_fallback is False


# ── 部品を止められて落ちた段の回し直し（#1602）────────────────────────────────────

BLOCK = "アプリケーション制御ポリシーによってこのファイルがブロックされました。"


@pytest.fixture
def blocked_os(monkeypatch):
    """遮断の文言を返す OS のふりをする（CI は Linux で、本物は None を返す）。"""
    monkeypatch.setattr(bc.jax_import_guard, "block_message", lambda: BLOCK)


class TestRerunInWsl:
    ARGS = ("-m", "scripts.check_macro_health", "--require-keys")

    def _run(self, tmp_path, monkeypatch, attempts, **step_kw):
        """`attempts` = [(ログへ書く文, exit code), ...]。(終わりの code, 起動した順の (argv, env), Runner, ログ)。"""
        started, todo = [], iter(attempts)

        def popen(argv, **kw):
            text, code = next(todo)
            started.append((tuple(argv), kw["env"]))
            kw["stdout"].write(text + "\n")
            kw["stdout"].flush()
            return _Proc(returncode=code)

        monkeypatch.setattr(bc.subprocess, "Popen", popen)
        step = bc.Step("macro_health", ("py.exe", *self.ARGS), why="t", **{"wsl_fallback": True, **step_kw})
        log = tmp_path / "n.log"
        with bc.Runner(log, echo=lambda _: None) as r:
            code = r.run(step)
        return code, started, r, log.read_text(encoding="utf-8")

    def test_a_blocked_step_runs_once_more_in_wsl(self, tmp_path, monkeypatch, blocked_os):
        code, started, r, text = self._run(
            tmp_path, monkeypatch, [(f"ImportError: DLL load failed while importing _psycopg: {BLOCK}", 1), ("ok", 0)])
        assert code == 0
        assert [a[0] for a, _ in started] == ["py.exe", "wsl.exe"]
        assert started[1][0] == bc.wsl_argv(self.ARGS), "同じ引数で回し直していない"
        assert "WSLENV" in started[1][1]
        # 黙って成功にしない: 1回目の失敗・理由・一覧の印が残る
        assert "END   macro_health: exit=1" in text and "END   macro_health: exit=0" in text
        assert "[warn] macro_health: Windows に部品を止められて落ちた" in text
        assert bc.WSL_RERUN_MARK in bc.summary_line("macro_health", code, r.marks("macro_health"))

    def test_any_blocked_part_counts(self, tmp_path, monkeypatch, blocked_os):
        """部品の名前では見分けない（2026-12-27 は psycopg2 と statsmodels が同時に止まった）。"""
        code, started, _, _ = self._run(tmp_path, monkeypatch, [(f"importing linbin: {BLOCK}", 1), ("ok", 0)])
        assert code == 0 and len(started) == 2

    def test_another_failure_is_not_rerun(self, tmp_path, monkeypatch, blocked_os):
        code, started, r, text = self._run(tmp_path, monkeypatch, [("系列が古い", 2)])
        assert code == 2 and len(started) == 1
        assert r.reruns == {} and "回し直す" not in text

    def test_a_warning_in_a_successful_step_is_not_rerun(self, tmp_path, monkeypatch, blocked_os):
        """使わない部品が止まっただけで成功した段（プラグインの読み込みの警告など）は、そのまま成功。"""
        code, started, _, _ = self._run(tmp_path, monkeypatch, [(f"WARNING 読み込み失敗: {BLOCK}", 0)])
        assert code == 0 and len(started) == 1

    def test_a_failure_in_wsl_too_stays_a_failure(self, tmp_path, monkeypatch, blocked_os):
        """回し直しは1回だけ。2回目も落ちれば、その exit で今までどおり起票される。"""
        code, started, _, _ = self._run(tmp_path, monkeypatch, [(BLOCK, 1), (BLOCK, 3)])
        assert code == 3 and len(started) == 2

    def test_steps_without_the_mark_are_left_alone(self, tmp_path, monkeypatch, blocked_os):
        code, started, _, _ = self._run(tmp_path, monkeypatch, [(BLOCK, 1)], wsl_fallback=False)
        assert code == 1 and len(started) == 1

    def test_an_older_block_in_the_same_log_does_not_count(self, tmp_path, monkeypatch, blocked_os):
        """前の段が残した文言で、別の理由で落ちた段を回し直さない（ログは1日1ファイルで全段が続けて書く）。"""
        (tmp_path / "n.log").write_text(f"{BLOCK}\n", encoding="utf-8")
        code, started, _, _ = self._run(tmp_path, monkeypatch, [("別の失敗", 1)])
        assert code == 1 and len(started) == 1

    def test_nothing_is_rerun_where_the_os_has_no_such_block(self, tmp_path, monkeypatch):
        monkeypatch.setattr(bc.jax_import_guard, "block_message", lambda: None)
        code, started, _, _ = self._run(tmp_path, monkeypatch, [(BLOCK, 1)])
        assert code == 1 and len(started) == 1

    def test_a_timeout_is_not_rerun(self, tmp_path, monkeypatch, blocked_os):
        monkeypatch.setattr(bc, "kill_tree", lambda p, echo=None: setattr(p, "killed", True))

        def popen(argv, **kw):
            kw["stdout"].write(BLOCK + "\n")
            kw["stdout"].flush()
            assert argv[0] != "wsl.exe", "予算切れの段を回し直した"
            return _Proc(hang=10**6)

        monkeypatch.setattr(bc.subprocess, "Popen", popen)
        with bc.Runner(tmp_path / "n.log", echo=lambda _: None) as r:
            assert r.run(bc.Step("x", ("py.exe", "a.py"), why="t", budget_min=0,
                                 wsl_fallback=True)) == bc.TIMEOUT_EXIT

    def test_the_rerun_gets_only_the_time_that_is_left(self, tmp_path, monkeypatch, blocked_os):
        """予算を渡し直すと、1段で2回ぶん使ってバッチの窓を食い破る。"""
        before = datetime.now(timezone.utc)
        _, started, _, _ = self._run(tmp_path, monkeypatch, [(BLOCK, 1), ("ok", 0)], budget_min=30)
        first, second = (datetime.fromisoformat(env[bc.ENV_DEADLINE]) for _, env in started)
        assert before + timedelta(minutes=29) < second <= first + timedelta(seconds=1)

    def test_a_near_deadline_does_not_turn_the_failure_into_a_skip(self, tmp_path, monkeypatch, blocked_os):
        """`deadline_at` のまま回し直すと「残りが少ないので走らせない」の 0 が返り、失敗が成功に化ける。"""
        at = datetime.now(timezone.utc) + timedelta(minutes=30)
        real = bc.Runner._run_once

        def once(self, step):
            code = real(self, step)
            monkeypatch.setattr(bc, "DEADLINE_MIN_START_MIN", 60.0)     # 1回目のあとは「残りが足りない」側にいる
            return code

        monkeypatch.setattr(bc.Runner, "_run_once", once)
        code, started, _, text = self._run(tmp_path, monkeypatch, [(BLOCK, 1), ("だめ", 4)], deadline_at=at)
        assert code == 4 and len(started) == 2 and "SKIP" not in text


class TestRunInWsl:
    """WSL2 の python を 1 回呼んで標準出力を受け取る口（足跡と watchdog の読み取りが共有・#1605）。"""

    @staticmethod
    def _run(returncode=0, stdout="", stderr=""):
        return lambda argv, **kw: subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr=stderr)

    def test_success_returns_stdout(self):
        assert bc.run_in_wsl(("-m", "x"), run=self._run(stdout="hi\n")) == ("hi\n", None)

    def test_the_reason_is_not_hidden_by_the_egress_summary(self):
        """要約行は終了時に標準エラーの最後へ出る。末尾の行をそのまま採ると理由が消える。"""
        out, error = bc.run_in_wsl(("-m", "x"), run=self._run(1, stderr="boom\n[egress] summary job=x\n"))
        assert out is None and "exit=1" in error and "boom" in error and "egress" not in error

    def test_a_timeout_is_returned_not_raised(self):
        def slow(argv, **kw):
            raise subprocess.TimeoutExpired(argv, kw["timeout"])

        out, error = bc.run_in_wsl(("-m", "x"), run=slow)
        assert out is None and error


class TestFootprintInWsl:
    """段を WSL2 で成功させても足跡が無ければ、watchdog は「走らなかった」と起票する。"""

    @pytest.fixture
    def no_database(self, monkeypatch):
        def install(message):
            real = builtins.__import__

            def fake(name, *a, **k):
                if name == "database":
                    raise ImportError(message)
                return real(name, *a, **k)
            monkeypatch.setattr(builtins, "__import__", fake)
        return install

    def _record(self, monkeypatch, results, returncode=0, stderr=""):
        calls = []

        def run(argv, **kw):
            calls.append((tuple(argv), kw))
            return subprocess.CompletedProcess(argv, returncode, stdout="", stderr=stderr)

        monkeypatch.setattr(bc.subprocess, "run", run)
        return bc.record_footprint(results, "nightly_last_run", "nightly_last_success"), calls

    @pytest.mark.parametrize("results, flag", [({"a": 0, "b": 0}, "ok"), ({"a": 0, "b": 1}, "failed"), ({}, "ok")])
    def test_a_blocked_import_writes_through_wsl(self, monkeypatch, blocked_os, no_database, results, flag):
        no_database(f"DLL load failed while importing _psycopg: {BLOCK}")
        note, calls = self._record(monkeypatch, results)
        assert note is None and len(calls) == 1
        argv, kw = calls[0]
        assert argv == bc.wsl_argv(("-m", "scripts.batch_common", flag, "nightly_last_run", "nightly_last_success"))
        assert "WSLENV" in kw["env"] and kw["timeout"] == bc.WSL_FOOTPRINT_TIMEOUT_SEC

    def test_another_import_error_does_not_start_wsl(self, monkeypatch, blocked_os, no_database):
        no_database("No module named 'psycopg2'")
        note, calls = self._record(monkeypatch, {"a": 0})
        assert "import できない" in note and calls == []

    def test_a_failure_in_wsl_is_reported(self, monkeypatch, blocked_os, no_database):
        no_database(BLOCK)
        note, _ = self._record(monkeypatch, {"a": 0}, returncode=1, stderr="x\napp_settings へ書けない: down\n")
        assert "exit=1" in note and "app_settings へ書けない: down" in note

    def test_a_missing_wsl_is_reported_not_raised(self, monkeypatch, blocked_os, no_database):
        no_database(BLOCK)

        def boom(argv, **kw):
            raise FileNotFoundError("wsl.exe")

        monkeypatch.setattr(bc.subprocess, "run", boom)
        assert "wsl.exe" in bc.record_footprint({"a": 0}, "k", "s")

    @pytest.mark.parametrize("flag, success", [("ok", True), ("failed", False)])
    def test_the_wsl_side_writes_the_same_keys(self, monkeypatch, flag, success):
        """WSL2 の側の入口は同じ `record_footprint` を通る（書き方を二重に持たない）。"""
        import database
        written = []

        class _Db:
            def close(self):
                pass

        monkeypatch.setattr(database, "SessionLocal", _Db)
        monkeypatch.setattr(database, "upsert_setting", lambda db, key, value: written.append(key))
        assert bc._footprint_main([flag, "k_run", "k_ok"]) == 0
        assert written == (["k_run", "k_ok"] if success else ["k_run"])

    def test_bad_arguments_write_nothing(self, monkeypatch, capsys):
        monkeypatch.setattr(bc, "record_footprint", lambda *a: pytest.fail("書いた"))
        assert bc._footprint_main([]) == bc._footprint_main(["--help"]) == bc._footprint_main(["maybe", "k", "s"]) == 2


def _batches():
    from scripts import run_backup, run_monthly, run_nightly, run_render_sync
    return [run_nightly, run_render_sync, run_backup, run_monthly]


@pytest.mark.parametrize("batch", _batches(), ids=lambda m: m.__name__)
def test_every_windows_step_of_the_unattended_batches_can_fall_back(batch):
    """印の付け忘れは失敗として現れない（部品を止められた日に、その段だけ落ちて初めて分かる）。"""
    native = [s for s in batch.steps_for("py") if s.runner == bc.RUNNER_NATIVE]
    assert native, "Windows の段が1つも無い（この照合の対象から外す）"
    assert [s.name for s in native if not s.wsl_fallback] == []


def test_python_args_are_the_same_for_both_runners():
    """「どのスクリプトを回すか」は起動の仕方によらず同じ形で取り出せる（#1323）。

    WSL の argv は `wsl.exe ... sh -c '...' finapp <args>`。`argv[1]` で決め打ちすると `-d` を拾う。
    引数に `finapp` と同じ文字列があっても、最初の `$0` の後ろから取る。
    """
    args = ("macro_beta_inference.py", "--draws", "800", "finapp")
    native = bc.Step("x", ("py.exe", *args), why="t")
    wsl = bc.Step("x", bc.wsl_argv(args), why="t", runner=bc.RUNNER_WSL)
    assert bc.python_args(native) == bc.python_args(wsl) == args
    assert wsl.argv[1] == "-d"


def test_root_resolves_to_a_wsl_path_on_windows():
    if os.name != "nt":
        return
    assert bc.to_wsl_path(bc.ROOT).startswith("/mnt/") and "\\" not in bc.to_wsl_path(Path(bc.ROOT))
