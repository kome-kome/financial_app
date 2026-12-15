"""scripts/batch_common.py の失敗通知（`notify`）— Issue #885。ほかの処理との重なりの印も。

ローカル駆動バッチ（夜間・月次・日中枠・バックアップ）が共有する起票の規則を縛る。
**同じタイトルの open Issue があればそこへ追記する**——鮮度ゲート（#876）のように直るまで毎晩同じ理由で
落ちる失敗で、晩ごとに Issue が増えないため。`gh` は `run` の差し替えで扱い、本物へは届かない。
"""
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts import batch_common as bc  # noqa: E402

TITLE = "[ops] ローカル夜間バッチ失敗: {failed}"
FILED = "[ops] ローカル夜間バッチ失敗: scores"


class _FakeGh:
    """`gh` の差し替え。一覧には `issue_list` を返し、他の呼び出しは `returncode` で終わる。"""

    def __init__(self, issue_list="[]", list_returncode=0, returncode=0):
        self.issue_list, self.list_returncode, self.returncode = issue_list, list_returncode, returncode
        self.calls, self.kwargs = [], []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        self.kwargs.append(kwargs)
        if argv[:3] == ["gh", "issue", "list"]:
            return subprocess.CompletedProcess(argv, self.list_returncode,
                                               stdout=self.issue_list, stderr="list boom")
        return subprocess.CompletedProcess(argv, self.returncode, stdout="", stderr="gh boom")


def _notify(gh, results=None):
    return bc.notify(results or {"pipeline": 0, "scores": 1}, None, TITLE, "本文", run=gh)


class TestNotifyAppendsToTheOpenIssue:
    def test_open_issue_with_the_same_title_gets_a_comment(self):
        gh = _FakeGh(issue_list=f'[{{"number": 7, "title": "無関係"}}, {{"number": 42, "title": "{FILED}"}}]')
        assert _notify(gh) is None
        assert [c[:3] for c in gh.calls] == [["gh", "issue", "list"], ["gh", "issue", "comment"]]
        assert gh.calls[-1][:4] == ["gh", "issue", "comment", "42"]
        assert gh.calls[-1][gh.calls[-1].index("--body") + 1] == "本文"

    def test_a_new_issue_is_created_when_no_title_matches(self):
        # 失敗したステップの組み合わせが違えばタイトルも違う＝別の Issue
        gh = _FakeGh(issue_list='[{"number": 42, "title": "[ops] ローカル夜間バッチ失敗: pipeline, scores"}]')
        assert _notify(gh) is None
        create = gh.calls[-1]
        assert create[:3] == ["gh", "issue", "create"]
        assert create[create.index("--title") + 1] == FILED
        labels = [create[i + 1] for i, a in enumerate(create) if a == "--label"]
        assert labels == list(bc.ISSUE_LABELS)

    def test_the_listing_is_not_filtered_by_label(self):
        """ラベルで絞ると、誰かが ops を外した瞬間に重複起票が始まる。"""
        gh = _FakeGh()
        _notify(gh)
        assert "--label" not in gh.calls[0]

    def test_the_listing_is_limited_to_own_issues(self):
        """リポジトリは PUBLIC。他人が同じタイトルで先に立てた Issue へ追記を吸わせない。"""
        gh = _FakeGh()
        _notify(gh)
        listing = gh.calls[0]
        assert listing[listing.index("--author") + 1] == "@me"

    def test_a_failed_listing_falls_back_to_create(self):
        """重複より沈黙の方が悪い。倒した理由は戻り値でログへ残す。"""
        for gh in (_FakeGh(list_returncode=1), _FakeGh(issue_list="not json")):
            note = _notify(gh)
            assert gh.calls[-1][:3] == ["gh", "issue", "create"]
            assert note and "gh issue list" in note and "新規起票へ倒す" in note

    def test_a_failed_comment_is_reported_not_raised(self):
        gh = _FakeGh(issue_list=f'[{{"number": 42, "title": "{FILED}"}}]', returncode=1)
        note = _notify(gh)
        assert note and "gh issue comment #42 が失敗" in note

    def test_missing_gh_is_reported_not_raised(self):
        def boom(*_a, **_k):
            raise OSError("gh not found")

        assert "gh を起動できない" in _notify(boom)

    def test_nothing_failed_calls_no_gh(self):
        gh = _FakeGh()
        assert _notify(gh, results={"pipeline": 0, "scores": 0}) is None
        assert gh.calls == []

    def test_every_call_resolves_the_repository_from_root(self):
        """起動元の cwd に頼らない。一覧だけ別のフォルダで走ると、失敗して毎回新規起票へ倒れる。"""
        gh = _FakeGh(issue_list=f'[{{"number": 42, "title": "{FILED}"}}]')
        _notify(gh)
        assert [k.get("cwd") for k in gh.kwargs] == [str(bc.ROOT)] * 2


# ── ほかの処理との重なり（PC の利用など）──────────────────────────────────────
#
# バッチは S4U のセッション0で走り、そこからはキーボード・マウスの操作が見えない。代わりに
# 「ほかの処理が使った CPU」を区間ごとに測り、1 コア分を超えた区間があれば結果に印を付ける。
# 計測は本業ではないので、**測れなくても例外を投げず、ステップの成否を変えない**。

class _FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def _meter(tables, *, wsl=False, ncpu=6, avail=(8000.0,)):
    """`tables` を順に返す偽の表で OverlapMeter を作る。時計は表 1 枚ごとに `wall` 秒進める。"""
    clock = _FakeClock()
    queue = list(tables)
    avails = list(avail)

    def table():
        wall, tab = queue.pop(0)
        clock.t += wall
        return tab

    def free():
        return avails.pop(0) if len(avails) > 1 else avails[0]

    m = bc.OverlapMeter(100, wsl=wsl, table=table, clock=clock, ncpu=ncpu, avail=free)
    return m


def _tab(own=0.0, others=0.0, db=0.0, vm=0.0, other_name="msedge.exe"):
    return {(100, 1): (1, "python.exe", own), (300, 2): (1, other_name, others),
            (200, 3): (1, "postgres.exe", db), (400, 4): (1, "VmmemWSL", vm)}


class TestOverlapMeter:
    def test_quiet_machine_is_not_flagged(self):
        m = _meter([(0, _tab()), (300, _tab(own=1500, others=30)), (300, _tab(own=3000, others=60))])
        m.sample()
        m.sample()
        res = m.result()
        assert res["overlapped"] is False
        assert res["mean_cores"] == pytest.approx(0.1)
        lines = m.lines("x")
        assert len(lines) == 1 and "PC    x:" in lines[0]
        assert "ほかの処理 平均 0.10コア" in lines[0]

    def test_one_busy_interval_flags_the_step(self):
        """平均では埋もれる 5 分の重なり（1.5 コア）も印になる。"""
        tabs = [(0, _tab())] + [(300, _tab(own=1500 * i, others=6 * i)) for i in range(1, 12)]
        tabs.append((300, _tab(own=1500 * 12, others=66 + 450)))   # 最後の 5 分だけ 1.5 コア
        m = _meter(tabs)
        for _ in range(12):
            m.sample()
        res = m.result()
        assert res["mean_cores"] < bc.OVERLAP_CORES
        assert res["overlapped"] is True
        assert res["max_cores"] == pytest.approx(1.5)
        warn = [ln for ln in m.lines("x") if "WARN  x:" in ln]
        assert warn and "msedge.exe" in warn[0], "どの処理と重なったかが残っていない"

    def test_short_spike_alone_does_not_flag(self):
        """数秒の区間の揺れを拡大しない（短い区間は最大の判定に使わない）。"""
        m = _meter([(0, _tab()), (300, _tab(own=1500, others=3)), (5, _tab(own=1525, others=13))])
        m.sample()
        m.sample()
        assert m.result()["overlapped"] is False

    def test_short_step_is_judged_on_its_mean(self):
        m = _meter([(0, _tab()), (30, _tab(own=30, others=60))])
        m.sample()
        assert m.result()["overlapped"] is True

    def test_db_server_is_reported_but_not_counted_as_others(self):
        m = _meter([(0, _tab()), (300, _tab(own=300, db=600))])
        m.sample()
        res = m.result()
        assert res["overlapped"] is False
        assert "DB 2.00コア" in m.lines("x")[0]

    def test_wsl_vm_is_the_steps_own_work_on_wsl_steps(self):
        m = _meter([(0, _tab()), (300, _tab(own=3, vm=1800))], wsl=True)
        m.sample()
        assert m.result()["overlapped"] is False
        assert "WSL 6.00コア" in m.lines("x")[0]

    def test_wsl_vm_is_others_on_native_steps(self):
        """手で開いた WSL の計算は、Windows のステップにとってはほかの処理。"""
        m = _meter([(0, _tab()), (300, _tab(own=300, vm=1800))], wsl=False)
        m.sample()
        assert m.result()["overlapped"] is True

    def test_wsl_step_without_a_visible_vm_says_so(self):
        tab = {(100, 1): (1, "python.exe", 0.0)}
        m = _meter([(0, tab), (300, {(100, 1): (1, "python.exe", 3.0)})], wsl=True)
        m.sample()
        assert "WSL の VM が見えない" in m.lines("x")[0]

    def test_unreadable_table_says_unmeasured(self):
        m = _meter([(0, None), (300, None)])
        m.sample()
        res = m.result()
        assert res["overlapped"] is False
        assert "測れない" in m.lines("x")[0]

    def test_raising_table_never_escapes(self):
        def boom():
            raise OSError("denied")
        m = bc.OverlapMeter(100, table=boom, clock=_FakeClock(), ncpu=6, avail=lambda: None)
        assert m.sample() is None
        assert "測れない" in m.lines("x")[0]

    def test_min_free_memory_is_kept(self):
        m = _meter([(0, _tab()), (300, _tab(own=10)), (300, _tab(own=20))], avail=(9000.0, 2500.0, 7000.0))
        m.sample()
        m.sample()
        assert "空きメモリ最小 2.4GB" in m.lines("x")[0]


class TestOverlapInTheRunner:
    def test_pc_line_follows_the_end_line(self, tmp_path):
        log = tmp_path / "n.log"
        with bc.Runner(log, echo=lambda _: None) as r:
            r.run(bc.Step("x", (sys.executable, "-c", "print('last-line')"), why="test"))
        lines = log.read_text(encoding="utf-8").splitlines()
        end = [i for i, ln in enumerate(lines) if "END   x" in ln][0]
        assert "last-line" in lines[end], "PC の行が END 行の要約を奪った"
        assert "PC    x:" in lines[end + 1]

    def test_overlap_marks_the_step(self, tmp_path, monkeypatch):
        class _Busy:
            def __init__(self, *a, **k):
                pass

            def sample(self):
                return None

            def last_cores(self):
                return 2.0

            def result(self):
                return {"overlapped": True}

            def lines(self, name):
                return [f"PC    {name}: fake", f"WARN  {name}: fake"]

        monkeypatch.setattr(bc, "OverlapMeter", _Busy)
        log = tmp_path / "n.log"
        with bc.Runner(log, echo=lambda _: None) as r:
            code = r.run(bc.Step("x", (sys.executable, "-c", "print('ok')"), why="test"))
        assert code == 0, "重なりでステップの成否を変えない"
        assert "x" in r.overlaps
        assert "WARN  x: fake" in log.read_text(encoding="utf-8")

    def test_meter_failure_never_breaks_the_step(self, tmp_path, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("meter broke")
        monkeypatch.setattr(bc, "OverlapMeter", boom)
        log = tmp_path / "n.log"
        with bc.Runner(log, echo=lambda _: None) as r:
            code = r.run(bc.Step("x", (sys.executable, "-c", "print('ok')"), why="test"))
        text = log.read_text(encoding="utf-8")
        assert code == 0 and "END   x: exit=0" in text
        assert "測れない" in text

    def test_summary_line_carries_the_mark(self):
        assert bc.summary_line("x", 0, None) == "  OK     x (exit=0)"
        assert bc.summary_line("x", 1, None) == "  FAILED x (exit=1)"
        marked = bc.summary_line("x", 0, "PC の利用やほかの処理と重なった")
        assert marked.startswith("  OK     x (exit=0)") and "重なった" in marked
