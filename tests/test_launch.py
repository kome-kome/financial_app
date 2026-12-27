"""ランチャー（launch.py）のサーバー起動・遮断時の WSL2 への退避・停止のテスト。

窓（tkinter）は開かない。実際に起動する確認は、部品が止められた日に手で行う。
"""
import contextlib
import errno
import socket
import subprocess
import sys

import pytest

import jax_import_guard
import launch
from scripts import batch_common

# 2026-12-27 の logs/server.log の末尾（実出力。cp932 で書かれていたものを読み直した）。
BLOCK_MESSAGE = "アプリケーション制御ポリシーによってこのファイルがブロックされました。"
BLOCKED_LOG = f"""  File "C:\\app\\venv\\Lib\\site-packages\\psycopg2\\__init__.py", line 64, in <module>
    from psycopg2._psycopg import (                     # noqa
    ...<10 lines>...
    )
ImportError: DLL load failed while importing _psycopg: {BLOCK_MESSAGE}
"""


class FakeProc:
    """`poll()` が渡した順に値を返すサーバーの代役。"""

    def __init__(self, polls=(None,), runner=launch.RUNNER_WIN):
        self._polls = list(polls)
        self._runner = runner
        self.pid = 4242
        self.calls = []

    def poll(self):
        return self._polls.pop(0) if len(self._polls) > 1 else self._polls[0]

    def terminate(self):
        self.calls.append("terminate")

    def wait(self, timeout=None):
        self.calls.append("wait")


class TestServerCommand:
    def test_windows_runs_the_venv_python(self):
        argv, env = launch._server_command(8000, "local", launch.RUNNER_WIN)
        assert argv == [launch.PYTHON, "-m", "uvicorn", "api:app",
                        "--host", "127.0.0.1", "--port", "8000"]
        assert env["FINAPP_AUTO_SHUTDOWN"] == "1"
        assert env["FINAPP_DB_TARGET"] == "local"
        assert env["PYTHONIOENCODING"] == "utf-8"

    def test_wsl_runs_the_same_server_on_loopback(self):
        """退避先でも同じサーバーを立てる。127.0.0.1 以外で待つと LAN から見えうる。"""
        argv, _ = launch._server_command(8003, "local", launch.RUNNER_WSL)
        assert argv[0] == "wsl.exe"
        tail = argv[argv.index(batch_common.WSL_ARG0) + 1:]
        assert tail == ["-m", "uvicorn", "api:app", "--host", "127.0.0.1", "--port", "8003"]

    @pytest.mark.parametrize("name", ["FINAPP_AUTO_SHUTDOWN", "FINAPP_DB_TARGET"])
    def test_wsl_receives_the_settings(self, name):
        """`WSLENV` に載らない変数は Linux 側へ届かない。接続先が落ちると別の DB を見る。"""
        _, env = launch._server_command(8000, "prod", launch.RUNNER_WSL)
        assert env["FINAPP_DB_TARGET"] == "prod"
        assert name in {x.split("/")[0] for x in env["WSLENV"].split(":")}


class TestReadCrash:
    @pytest.fixture
    def log(self, tmp_path, monkeypatch):
        """文言は OS から取るので、CI（Linux）では None になる。ここでは実物の文を渡す。"""
        monkeypatch.setattr(jax_import_guard, "block_message", lambda: BLOCK_MESSAGE)
        monkeypatch.setattr(launch, "LOG_PATH", str(tmp_path / "server.log"))
        return tmp_path / "server.log"

    def test_blocked_library_is_recognised(self, log):
        log.write_text(BLOCKED_LOG, encoding="utf-8")
        blocked, reason = launch._read_crash()
        assert blocked
        assert reason.startswith("ImportError: DLL load failed while importing _psycopg")

    def test_ordinary_import_error_is_not_a_block(self, log):
        """コードの誤りまで WSL2 へ逃がすと、同じ失敗を30秒待ってから見ることになる。"""
        log.write_text("ModuleNotFoundError: No module named 'nope'\n\n", encoding="utf-8")
        assert launch._read_crash() == (False, "ModuleNotFoundError: No module named 'nope'")

    def test_missing_log_is_not_a_block(self, log):
        assert launch._read_crash() == (False, "")

    def test_no_message_outside_windows(self, log, monkeypatch):
        monkeypatch.setattr(jax_import_guard, "block_message", lambda: None)
        log.write_text(BLOCKED_LOG, encoding="utf-8")
        assert launch._read_crash()[0] is False


@pytest.mark.skipif(sys.platform != "win32", reason="文言は Windows の OS から取る")
def test_specimen_matches_the_message_windows_returns():
    """検体の文が、この PC の Windows が返す文と同じこと（日本語版の Windows のときだけ照合できる）。"""
    message = jax_import_guard.block_message()
    if message and message.isascii():
        pytest.skip("Windows の表示言語が日本語ではない")
    assert message == BLOCK_MESSAGE


class TestShouldFallBack:
    def test_blocked_on_windows_goes_to_wsl(self):
        assert launch._should_fall_back(launch.RUNNER_WIN, "exited", True)

    @pytest.mark.parametrize("runner,outcome,blocked", [
        (launch.RUNNER_WSL, "exited", True),    # 退避は1回だけ（繰り返すと止まらない）
        (launch.RUNNER_WIN, "exited", False),   # 遮断以外の失敗
        (launch.RUNNER_WIN, "timeout", True),   # プロセスはまだ生きている
    ])
    def test_everything_else_fails_at_once(self, runner, outcome, blocked):
        assert not launch._should_fall_back(runner, outcome, blocked)


class TestWaitServer:
    def test_ready(self, monkeypatch):
        monkeypatch.setattr(launch, "_is_running", lambda url: True)
        assert launch._wait_server(FakeProc(), "u", sleep=lambda s: None) == "ready"

    def test_exit_is_noticed_without_waiting_for_the_timeout(self, monkeypatch):
        """落ちたサーバーを最後まで待ち続けていたのが 2026-12-27 の「起動中...」。"""
        monkeypatch.setattr(launch, "_is_running", lambda url: False)
        slept = []
        assert launch._wait_server(FakeProc([None, None, 1]), "u", sleep=slept.append) == "exited"
        assert len(slept) == 2

    def test_timeout_while_alive(self, monkeypatch):
        monkeypatch.setattr(launch, "_is_running", lambda url: False)
        assert launch._wait_server(FakeProc(), "u", tries=3, sleep=lambda s: None) == "timeout"


class TestCloseProc:
    @pytest.fixture
    def killed(self, monkeypatch):
        got = []
        monkeypatch.setattr(batch_common, "kill_tree", got.append)
        return got

    def test_wsl_is_stopped_as_a_tree(self, killed):
        proc = FakeProc(runner=launch.RUNNER_WSL)
        launch._close_proc(proc)
        assert killed == [proc]
        assert proc.calls == ["wait"]

    def test_wsl_already_gone_is_left_alone(self, killed):
        """終わった pid は別のプロセスに使い回されうるので、taskkill を打たない。"""
        launch._close_proc(FakeProc([0], runner=launch.RUNNER_WSL))
        assert killed == []

    def test_windows_is_terminated_as_before(self, killed):
        proc = FakeProc()
        launch._close_proc(proc)
        assert killed == []
        assert proc.calls == ["terminate", "wait"]


class TestStartServer:
    @pytest.fixture
    def log(self, tmp_path, monkeypatch):
        monkeypatch.setattr(launch, "LOG_PATH", str(tmp_path / "logs" / "server.log"))
        monkeypatch.setattr(subprocess, "Popen", lambda argv, **kw: FakeProc())
        return tmp_path / "logs" / "server.log"

    def test_wsl_keeps_the_reason_windows_failed(self, log):
        first = launch._start_server(8000, "local")
        first._log_file.write("ImportError: first\n")
        first._log_file.close()
        second = launch._start_server(8000, "local", launch.RUNNER_WSL)
        second._log_file.close()
        assert second._runner == launch.RUNNER_WSL
        text = log.read_text(encoding="utf-8")
        assert text.index("ImportError: first") < text.index("WSL2 で起動")

    def test_windows_starts_with_a_clean_log(self, log):
        """前回の遮断の文が残っていると、別の理由で落ちた回まで遮断と読む。"""
        log.parent.mkdir()
        log.write_text(BLOCKED_LOG, encoding="utf-8")
        launch._start_server(8000, "local")._log_file.close()
        assert log.read_text(encoding="utf-8") == ""


class TestPortFree:
    @pytest.fixture
    def unused(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    @staticmethod
    def _bind_fails(monkeypatch, code):
        class Sock(socket.socket):
            def bind(self, addr):
                raise OSError(code, "bind")

        def refused(addr, timeout):
            raise ConnectionRefusedError

        monkeypatch.setattr(socket, "create_connection", refused)
        monkeypatch.setattr(socket, "socket", Sock)

    def test_listener_makes_it_busy(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen(1)
            assert not launch._port_free(s.getsockname()[1])

    def test_listener_that_bind_cannot_see(self, unused, monkeypatch):
        """WSL2 の中の待受は Windows の bind とぶつからない。つながるなら空きではない。"""
        monkeypatch.setattr(socket, "create_connection",
                            lambda addr, timeout: contextlib.nullcontext())
        assert not launch._port_free(unused)

    def test_leftover_of_a_stopped_server_is_free(self, unused, monkeypatch):
        """止めた WSL2 のサーバーの名残。避けると、閉じて開き直すたびにポートが変わる。"""
        self._bind_fails(monkeypatch, errno.EADDRINUSE)
        assert launch._port_free(unused)

    def test_port_reserved_by_the_os_is_not_free(self, unused, monkeypatch):
        self._bind_fails(monkeypatch, errno.EACCES)
        assert not launch._port_free(unused)

    def test_unused_port_is_free(self, unused):
        assert launch._port_free(unused)


@pytest.mark.parametrize("target,runner,label", [
    ("local", launch.RUNNER_WIN, "● 稼働中（ローカルDB）"),
    ("prod", launch.RUNNER_WIN, "● 稼働中"),
    ("local", launch.RUNNER_WSL, "● 稼働中（ローカルDB・WSL2）"),
    ("prod", launch.RUNNER_WSL, "● 稼働中（WSL2）"),
])
def test_label_names_the_database_and_the_runner(target, runner, label):
    assert launch._label_for(target, runner) == label
