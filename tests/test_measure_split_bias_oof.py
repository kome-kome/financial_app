"""`scripts/measure_split_bias_oof.py` の再集計（純関数だけ・DB に触れない）。

前後の平均の差だけでは「数期の大きな揺れ」と「全期で一様に下がった」を区別できないので、
同じ期どうしの差を数える部分を縛る（ADR-0055 決定7 の 2026-09-17 追記）。
"""
from __future__ import annotations

import pytest

from scripts import measure_split_bias_oof as M


def _res(name: str, by_period: dict[str, float] | None, available: bool = True) -> dict:
    return {"models": [{
        "name": name,
        "available": available,
        "oof_backtest": {"rank_ic": {"mean": 0.1},
                         "rank_ic_by_period": by_period or {}},
    }]}


class TestSignTest:
    def test_matches_the_exact_binomial(self):
        # 17期中15期で低下＝2 × (C(17,0)+C(17,1)+C(17,2)) / 2^17
        assert M.sign_test_p(15, 2) == pytest.approx(2 * (1 + 17 + 136) / 2 ** 17)

    def test_is_symmetric(self):
        assert M.sign_test_p(3, 9) == M.sign_test_p(9, 3)

    def test_balanced_is_capped_at_one(self):
        assert M.sign_test_p(2, 2) == 1.0

    def test_no_informative_pairs_is_none(self):
        assert M.sign_test_p(0, 0) is None


class TestPairedByPeriod:
    def test_counts_only_common_periods(self):
        r = M.paired_by_period({"2021-06": 0.1, "2021-09": 0.2, "2022-03": 0.5},
                               {"2021-06": 0.05, "2021-09": 0.25, "2021-12": 9.9})
        assert r["n"] == 2
        assert (r["n_down"], r["n_up"]) == (1, 1)
        assert r["mean_diff"] == pytest.approx(0.0)
        assert set(r["diff_by_period"]) == {"2021-06", "2021-09"}

    def test_ties_are_neither_up_nor_down(self):
        r = M.paired_by_period({"a": 0.1, "b": 0.2}, {"a": 0.1, "b": 0.1})
        assert (r["n_down"], r["n_up"]) == (1, 0)
        assert r["sign_p"] == 1.0

    def test_empty_is_not_an_error(self):
        r = M.paired_by_period({}, {})
        assert r["n"] == 0 and r["mean_diff"] is None and r["sign_p"] is None


class TestByPeriodExtraction:
    def test_unavailable_model_is_kept_empty(self):
        assert M._rank_ics_by_period(_res("m", {"x": 0.1}, available=False)) == {"m": {}}

    def test_none_values_are_dropped(self):
        assert M._rank_ics_by_period(_res("m", {"x": 0.1, "y": None})) == {"m": {"x": 0.1}}


class TestReport:
    def test_report_pairs_before_and_after(self, capsys):
        before = _res("macro_gbdt", {"p1": 0.3, "p2": 0.2, "p3": 0.1})
        after = _res("macro_gbdt", {"p1": 0.2, "p2": 0.1, "p3": 0.2})
        paired = M.report({"before": before, "after": after})
        assert paired["macro_gbdt"]["n_down"] == 2
        out = capsys.readouterr().out
        assert "macro_gbdt" in out
        out.encode("cp932")     # タスクスケジューラ経由のログへ書ける文字だけ

    def test_summarize_does_not_touch_the_db(self, tmp_path, monkeypatch, capsys):
        import json

        import collector_utils

        def _boom(*a, **k):
            raise AssertionError("--summarize が係数表かモデル比較を呼んだ")

        monkeypatch.setattr(M, "_phase", _boom)
        # stdout を差し替えるので、そのままだと capsys が何も拾えない
        monkeypatch.setattr(collector_utils, "force_utf8_stdout", lambda: None)
        p = tmp_path / "r.json"
        p.write_text(json.dumps({"before": _res("m", {"a": 0.2}),
                                 "after": _res("m", {"a": 0.1})}), encoding="utf-8")
        assert M.main(["--summarize", str(p)]) == 0
        assert "m" in capsys.readouterr().out


# ── 軸 post-period（#1361）─────────────────────────────────────────────────────

def _row(name: str, ic: dict, top: dict | None = None, variant: str | None = None,
         available: bool = True) -> dict:
    m = {"name": name, "available": available,
         "oof_backtest": {"rank_ic": {"mean": 0.1}, "rank_ic_by_period": ic,
                          "top_k_excess_return_by_period": {"10": top or {}}}}
    if variant:
        m["variant"] = variant
    return m


def _three(shift_m2: float = 0.0, shift_top: float = 0.0, n: int = 12) -> dict:
    """M-6 が上・既定の M-2・本番の設定の M-2 の 3 行。shift で M-2 側を動かす。"""
    ps = [f"20{20 + i // 4}-{(i % 4) * 3 + 1:02d}" for i in range(n)]
    noise = [0.01 * ((i * 7) % 5 - 2) for i in range(n)]
    m6 = {p: 0.20 + e for p, e in zip(ps, noise)}
    m2 = {p: 0.10 + e + shift_m2 for p, e in zip(ps, noise)}
    t6 = {p: 0.15 + e for p, e in zip(ps, noise)}
    t2 = {p: 0.05 + e + shift_top for p, e in zip(ps, noise)}
    return {"models": [_row("macro_enet", m6, t6),
                       _row("macro_gbdt", m2, t2),
                       _row("macro_gbdt", m2, t2, variant="production")]}


class TestPostPeriodPureFunctions:
    def test_production_row_gets_its_own_key(self):
        res = {"models": [_row("macro_gbdt", {"a": 0.1}), _row("macro_gbdt", {"a": 0.3}, variant="production")]}
        assert M._rank_ics_by_period(res) == {"macro_gbdt": {"a": 0.1}, "macro_gbdt*": {"a": 0.3}}

    def test_top10_series_comes_from_top_k_excess_by_period(self):
        res = {"models": [_row("macro_enet", {"a": 0.1}, {"a": 0.4, "b": None})]}
        assert M._series_by_period(res, "top10_excess") == {"macro_enet": {"a": 0.4}}
        with pytest.raises(ValueError):
            M._series_by_period(res, "nope")

    def test_verdict_folds_into_three_plus_untestable(self):
        assert M.verdict(None) == "untestable"
        assert M.verdict({"significant": False, "mean": 0.5}) == "0"
        assert M.verdict({"significant": True, "mean": 0.5}) == "+"
        assert M.verdict({"significant": True, "mean": -0.5}) == "-"

    def test_pair_verdicts_detects_m6_above_m2(self):
        v = M.pair_verdicts(_three())
        assert set(v) == {f"{m}:{a}-{b}" for m in M.METRICS for a, b in M.PAIRS}
        assert all(x["verdict"] == "+" for x in v.values())
        assert v["rank_ic:macro_enet-macro_gbdt*"]["n_common"] == 12

    def test_flip_is_read_when_the_gap_closes(self):
        before = M.pair_verdicts(_three(shift_m2=0.0))
        after = M.pair_verdicts(_three(shift_m2=0.10))   # rank-IC の差が消える
        fl = M.flips(before, after)
        assert "rank_ic:macro_enet-macro_gbdt" in fl
        assert "top10_excess:macro_enet-macro_gbdt" not in fl   # 上位10社の差は残る

    def test_untestable_side_is_not_a_flip(self):
        b = {"k": {"verdict": "+"}}
        assert M.flips(b, {"k": {"verdict": "untestable"}}) == []
        assert M.flips(b, {"k": {"verdict": "0"}}) == ["k"]

    def test_identical_series_means_the_swap_did_not_reach_the_panel(self):
        assert M.identical_series(_three(), _three()) is True
        assert M.identical_series(_three(), _three(shift_m2=0.01)) is False
        assert M.identical_series({"models": []}, {"models": []}) is True

    def test_post_period_rows_are_counted_from_kinds(self):
        rows = [{"kinds": "post_period"}, {"kinds": "composite,post_period"},
                {"kinds": "split"}, {"kinds": None}, {"kinds": "post_period_x"}]
        assert M.n_post_period(rows) == 2


class _FakeSession:
    def close(self):
        pass

    def commit(self):
        pass


class TestPostPeriodRoundTrip:
    """順序（後 → 作り直し → 前 → 戻す）と、失敗しても必ず開始時の表へ戻すこと。DB には触れない。"""

    START = [{"edinet_code": "E1", "year": 2024, "factor": 2.0, "shares_lag": 1.0, "dps_lag": 1.0,
              "n_events": 1, "kinds": "post_period"}]

    def _wire(self, monkeypatch, *, left=0, before_raises=False, start=None, after_res=None, before_res=None):
        calls: list = []
        monkeypatch.setattr(M, "SessionLocal", lambda: _FakeSession())
        monkeypatch.setattr(M, "_factor_rows", lambda db: list(start if start is not None else self.START))

        def _compare(label, models):
            calls.append(f"compare:{label}")
            if label == "before" and before_raises:
                raise RuntimeError("boom")
            return (before_res if label == "before" else after_res) or _three(shift_m2=0.0 if label == "after" else 0.05)

        monkeypatch.setattr(M, "_compare", _compare)
        monkeypatch.setattr(M, "_rebuild_without_post_period", lambda: calls.append("rebuild") or left)
        monkeypatch.setattr(M, "_restore", lambda start_rows: calls.append(("restore", len(start_rows))))
        return calls

    def test_after_is_measured_first_and_the_table_is_restored_last(self, monkeypatch):
        calls = self._wire(monkeypatch)
        payload = M.run_post_period(["macro_gbdt", "macro_enet"])
        assert calls == ["compare:after", "rebuild", "compare:before", ("restore", 1)]
        assert payload["axis"] == M.AXIS_POST and payload["n_post_period_rows"] == 1
        assert set(payload["verdicts_before"]) == set(payload["verdicts_after"])

    def test_no_post_period_rows_at_start_stops_before_touching_anything(self, monkeypatch):
        start = [dict(self.START[0], kinds="split")]
        calls = self._wire(monkeypatch, start=start)
        with pytest.raises(M.ControlFailed):
            M.run_post_period(["macro_gbdt"])
        assert calls == []

    def test_rows_left_after_rebuild_stop_but_still_restore(self, monkeypatch):
        calls = self._wire(monkeypatch, left=3)
        with pytest.raises(M.ControlFailed):
            M.run_post_period(["macro_gbdt"])
        assert calls == ["compare:after", "rebuild", ("restore", 1)]

    def test_a_crash_in_before_still_restores(self, monkeypatch):
        calls = self._wire(monkeypatch, before_raises=True)
        with pytest.raises(RuntimeError, match="boom"):
            M.run_post_period(["macro_gbdt"])
        assert calls[-1] == ("restore", 1)

    def test_identical_before_and_after_is_a_control_failure(self, monkeypatch):
        same = _three()
        self._wire(monkeypatch, after_res=same, before_res=same)
        with pytest.raises(M.ControlFailed, match="同じ"):
            M.run_post_period(["macro_gbdt"])


class TestRestore:
    def test_mismatch_after_restore_is_an_error(self, monkeypatch):
        import database

        written: list = []
        monkeypatch.setattr(M, "SessionLocal", lambda: _FakeSession())
        monkeypatch.setattr(database, "replace_split_adjustment_factors", lambda db, rows: written.append(rows) or len(rows))
        monkeypatch.setattr(M, "_factor_rows", lambda db: [])          # 戻したのに空
        with pytest.raises(M.RestoreFailed):
            M._restore(TestPostPeriodRoundTrip.START)
        assert written == [TestPostPeriodRoundTrip.START]

    def test_exact_match_passes(self, monkeypatch):
        import database

        monkeypatch.setattr(M, "SessionLocal", lambda: _FakeSession())
        monkeypatch.setattr(database, "replace_split_adjustment_factors", lambda db, rows: len(rows))
        monkeypatch.setattr(M, "_factor_rows", lambda db: list(TestPostPeriodRoundTrip.START))
        M._restore(TestPostPeriodRoundTrip.START)


class TestPostPeriodMain:
    def _quiet(self, monkeypatch):
        import collector_utils
        monkeypatch.setattr(collector_utils, "force_utf8_stdout", lambda: None)

    def test_control_failure_exits_2(self, monkeypatch, tmp_path):
        self._quiet(monkeypatch)
        monkeypatch.setattr(M, "run_post_period", lambda models: (_ for _ in ()).throw(M.ControlFailed("x")))
        assert M.main(["--axis", "post-period", "--json", str(tmp_path / "o.json")]) == M.EXIT_CONTROL

    def test_restore_failure_exits_3(self, monkeypatch, tmp_path):
        self._quiet(monkeypatch)
        monkeypatch.setattr(M, "run_post_period", lambda models: (_ for _ in ()).throw(M.RestoreFailed("x")))
        assert M.main(["--axis", "post-period", "--json", str(tmp_path / "o.json")]) == M.EXIT_RESTORE

    def test_success_writes_json_that_summarize_reads_back(self, monkeypatch, tmp_path, capsys):
        import json

        self._quiet(monkeypatch)
        before, after = _three(shift_m2=0.10), _three()
        vb, va = M.pair_verdicts(before), M.pair_verdicts(after)
        payload = {"axis": M.AXIS_POST, "models": ["macro_gbdt"], "n_post_period_rows": 5,
                   "verdicts_before": vb, "verdicts_after": va, "flips": M.flips(vb, va),
                   "before": before, "after": after}
        monkeypatch.setattr(M, "run_post_period", lambda models: dict(payload))
        out = tmp_path / "o.json"
        assert M.main(["--axis", "post-period", "--json", str(out)]) == 0
        saved = json.loads(out.read_text(encoding="utf-8"))
        assert saved["flips"] and "paired_by_period" in saved
        text_out = capsys.readouterr().out
        assert "過去の結論が動く" in text_out
        text_out.encode("cp932")
        monkeypatch.setattr(M, "run_post_period", lambda models: (_ for _ in ()).throw(AssertionError("測り直した")))
        assert M.main(["--summarize", str(out)]) == 0
        assert "M-6 − M-2" in capsys.readouterr().out


class TestDaytimeJob:
    def test_job_runs_this_axis(self):
        from scripts import run_daytime as rd
        job = rd.JOBS["oof:split-post-period"]
        assert job.argv[2] == "scripts.measure_split_bias_oof"
        assert ("--axis", "post-period") == tuple(job.argv[3:5])
        assert job.parallel_sensitive is True
        assert job.measured_min <= rd.JOB_BUDGET_MIN
