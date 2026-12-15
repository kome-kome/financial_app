r"""sysmem（プロセス常駐メモリと物理メモリの実測）。

**測れているつもりで測れていない**を防ぐのがここの役目。2026-09-01 に実際に踏んだのは、
`venv\Scripts\python.exe` がランチャースタブなので `Popen` の pid を単体で測ると、実体が
300MB 常駐していても **4MB** と返る形だった。エラーにならず「静かに正しく見える」ので、
子の自己申告と親の観測を突き合わせる回帰をここに置く。
"""
import os
import subprocess
import sys

import pytest

import sysmem


class TestMachineMemory:
    def test_total_is_positive(self):
        total = sysmem.total_mb()
        assert total is not None and total > 0

    def test_available_is_positive_and_below_total(self):
        avail, total = sysmem.available_mb(), sysmem.total_mb()
        assert avail is not None and avail > 0
        assert avail <= total


class TestSelfMeasurement:
    def test_rss_is_positive(self):
        rss = sysmem.rss_mb()
        assert rss is not None and rss > 0

    def test_peak_is_at_least_current(self):
        rss, peak = sysmem.rss_mb(), sysmem.peak_rss_mb()
        assert rss is not None and peak is not None
        assert peak >= rss

    def test_snapshot_has_every_key(self):
        snap = sysmem.snapshot()
        assert set(snap) == {"rss_mb", "peak_rss_mb", "avail_mb", "total_mb"}


class TestProcessTree:
    def test_tree_contains_the_root(self):
        assert os.getpid() in sysmem.process_tree(os.getpid())

    def test_unknown_pid_degrades_to_itself(self):
        """存在しない pid でも例外を投げない（計測の失敗が本業を止めない）。"""
        assert sysmem.process_tree(2 ** 31 - 1) == [2 ** 31 - 1]

    def test_unknown_pid_measures_none(self):
        """測れないことを 0.0 ではなく None で表す（「食っていない」と混ぜない）。"""
        assert sysmem.rss_mb(2 ** 31 - 1) is None

    def test_tree_rss_reports_none_when_nothing_measurable(self):
        total, counted = sysmem.tree_rss_mb(2 ** 31 - 1)
        assert total is None and counted == 0


class TestProcessAlive:
    """日中キューの `--queue` が「実行中」と「結論を出す前に消えた」を分ける材料（2026-12-07）。"""

    def test_own_process_is_alive_without_a_name_check(self):
        assert sysmem.process_alive(os.getpid(), name_hint="") is True

    def test_the_name_is_checked(self):
        """pid の再利用で、別の実行ファイルを「生きている」と読まない。"""
        assert sysmem.process_alive(os.getpid(), name_hint="no-such-executable-name") is False

    def test_unknown_pid_is_not_alive(self):
        assert sysmem.process_alive(2 ** 31 - 1) is False

    def test_a_python_child_is_alive_until_it_exits(self):
        """既定の名前（python）で、走っている Python を見つけ、終わったら見つけない。"""
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            assert sysmem.process_alive(child.pid) is True
        finally:
            child.kill()
            child.wait(timeout=30)
        assert sysmem.process_alive(child.pid) is False


class TestChildMeasurement:
    """**この回帰が本体**——親から見た子ツリーの常駐量が、子の自己申告と一致すること。"""

    def test_tree_total_matches_child_self_report(self, tmp_path):
        marker = tmp_path / "child_rss.txt"
        code = (
            "import sys; sys.path.insert(0, %r)\n"
            "import sysmem\n"
            "buf = bytearray(200 * 1024 * 1024)\n"
            "buf[::4096] = b'\x01' * (len(buf) // 4096)\n"
            "open(%r, 'w').write(str(sysmem.rss_mb()))\n"
            "import time; time.sleep(30)\n"
        ) % (os.getcwd(), str(marker))
        proc = subprocess.Popen([sys.executable, "-c", code])
        try:
            deadline = 60
            while deadline and not marker.exists():
                import time as _t
                _t.sleep(0.5)
                deadline -= 1
            if not marker.exists():
                pytest.skip("子プロセスが自己申告を書けなかった（環境依存）")
            child_says = float(marker.read_text())
            parent_sees, counted = sysmem.tree_rss_mb(proc.pid)
            assert parent_sees is not None and counted >= 1
            # スタブだけを測ると桁で外れる（実測 4MB 対 313MB）。**下限を子の自己申告に取る**
            # ——ツリーには親スタブぶんが乗るので上振れは正常、下振れだけが症状。
            assert parent_sees >= child_says * 0.9, (
                f"親が見た合計 {parent_sees:.0f}MB が子の自己申告 {child_says:.0f}MB を"
                "大きく下回る（ランチャースタブだけを測っている疑い）"
            )
        finally:
            proc.kill()
            proc.wait()


class TestFormatting:
    def test_line_mentions_both_usage_and_headroom(self):
        line = sysmem.format_line()
        assert "rss=" in line and "avail=" in line

    def test_unmeasurable_values_show_as_question_mark(self, monkeypatch):
        """欠測を黙って消さない（`?` として出す）。"""
        monkeypatch.setattr(sysmem, "rss_mb", lambda *a, **k: None)
        monkeypatch.setattr(sysmem, "available_mb", lambda: None)
        monkeypatch.setattr(sysmem, "total_mb", lambda: None)
        assert "?" in sysmem.format_line()


# ── CPU の表（ほかの処理との重なり）──────────────────────────────────────────
#
# バッチは S4U のセッション0で走り、そこからはキーボード・マウスの操作が見えない（GOTCHAS）。
# 代わりに「機械のほかの処理がどれだけ CPU を使ったか」を全プロセスの累計 CPU 時間の差で測る。
# **OpenProcess を経ない**読み方（タスクマネージャーと同じ）なので、別ユーザーのサービス（postgres）も読める。

def _row(ppid, name, cpu):
    return (ppid, name, float(cpu))


class TestCpuTable:
    def test_lists_this_process_with_its_parent(self):
        table = sysmem.cpu_table()
        assert table, "全プロセスの CPU 表が読めない"
        mine = [v for (pid, _created), v in table.items() if pid == os.getpid()]
        assert len(mine) == 1
        ppid, name, cpu = mine[0]
        if sys.platform == "win32":
            assert "python" in name.lower()
        else:
            # Linux の名前は起動したファイル名（`pytest` で起動すれば pytest）。OS の答えと照らす。
            with open("/proc/self/comm", encoding="utf-8") as fh:
                assert name == fh.read().strip()
        assert cpu >= 0.0
        assert ppid == os.getppid()

    def test_counts_cpu_spent_by_a_child(self):
        """子が使った CPU は、子が生きている間に取った表の差として自分のツリーへ入る。"""
        before = sysmem.cpu_table()
        code = "import time\nt = time.time()\nwhile time.time() - t < 0.8:\n    pass\ntime.sleep(3)"
        proc = subprocess.Popen([sys.executable, "-c", code])
        try:
            import time as _t
            _t.sleep(1.5)
            after = sysmem.cpu_table()
            split = sysmem.split_cpu(before, after, os.getpid())
            assert split["own"] >= 0.5, split
        finally:
            proc.wait(timeout=30)

    def test_cpu_count_is_positive(self):
        assert sysmem.cpu_count() >= 1


class TestSplitCpu:
    """前後 2 枚の表から、区間に使われた CPU 秒を「自分」「手伝い（DB・WSL）」「ほか」へ分ける（純関数）。"""

    def _tables(self):
        prev = {(100, 1): _row(1, "python.exe", 10), (101, 2): _row(100, "python.exe", 50),
                (200, 3): _row(1, "postgres.exe", 30), (300, 4): _row(1, "msedge.exe", 5),
                (0, 0): _row(0, "", 9000)}
        cur = {(100, 1): _row(1, "python.exe", 11), (101, 2): _row(100, "python.exe", 350),
               (102, 9): _row(101, "python.exe", 40),          # 区間内に生まれた孫
               (200, 3): _row(1, "postgres.exe", 90), (300, 4): _row(1, "msedge.exe", 305),
               (0, 0): _row(0, "", 9900)}
        return prev, cur

    def test_splits_own_tree_helpers_and_others(self):
        prev, cur = self._tables()
        got = sysmem.split_cpu(prev, cur, 100, helpers={"postgres.exe": "DB"})
        assert got["own"] == pytest.approx(1 + 300 + 40)
        assert got["helpers"] == {"DB": pytest.approx(60)}
        assert got["others"] == pytest.approx(300)
        assert got["others_by_name"] == {"msedge.exe": pytest.approx(300)}

    def test_idle_process_is_not_work(self):
        """pid 0（System Idle Process）の時間は空きであって仕事ではない。"""
        prev, cur = self._tables()
        got = sysmem.split_cpu(prev, cur, 100, helpers={"postgres.exe": "DB"})
        assert "" not in got["others_by_name"]

    def test_without_helpers_the_db_counts_as_others(self):
        prev, cur = self._tables()
        got = sysmem.split_cpu(prev, cur, 100)
        assert got["others"] == pytest.approx(360)

    def test_helper_names_match_case_insensitively(self):
        prev = {(5, 1): _row(1, "VmmemWSL", 0)}
        cur = {(5, 1): _row(1, "VmmemWSL", 120)}
        got = sysmem.split_cpu(prev, cur, 100, helpers={"vmmemwsl": "WSL"})
        assert got["helpers"] == {"WSL": pytest.approx(120)} and got["others"] == 0

    def test_reused_pid_is_a_new_process(self):
        """pid は再利用される。作成時刻が違えば別のプロセスで、差ではなく全量が区間の分。"""
        prev = {(300, 4): _row(1, "old.exe", 500)}
        cur = {(300, 8): _row(1, "new.exe", 7)}
        got = sysmem.split_cpu(prev, cur, 100)
        assert got["others"] == pytest.approx(7)

    def test_exited_process_is_dropped_not_negative(self):
        prev = {(300, 4): _row(1, "gone.exe", 500)}
        got = sysmem.split_cpu(prev, {}, 100)
        assert got["others"] == 0 and got["own"] == 0

    def test_counter_going_backwards_is_not_negative(self):
        prev = {(300, 4): _row(1, "x.exe", 500)}
        cur = {(300, 4): _row(1, "x.exe", 499)}
        assert sysmem.split_cpu(prev, cur, 100)["others"] == 0
