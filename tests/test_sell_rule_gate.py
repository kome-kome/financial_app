"""「今も買い候補の社は売らない」の計測（#1419・docs/prereg/sell-scale.md）の純関数と配線。

重い計算（M-4・M-2 の実行）は回さない。食い違いの数え方・判定の境目・照合・事前登録と日中枠のジョブの照合を確かめる。
売り方そのもの（`replay_combined` の `sell_scope`・`keep_top`）の手計算は `tests/test_oof_portfolio_replay.py`。
"""
import random

import pytest

import scripts.oof_portfolio_replay as op
import scripts.run_daytime as rd
import scripts.sell_rule_gate as X
from scripts import prereg

SHA = prereg.body_sha256(prereg.read_document(X.PREREG))
PERIODS = ["2024-02", "2024-05", "2024-08", "2024-11", "2025-02"]
ECS = [f"E{i:03d}" for i in range(60)]


def _ret(ec, ym0, ym1):
    """社と区間だけで決まる作り物のリターン（−10%〜+10%）。"""
    return random.Random(f"{ec}{ym0}").uniform(-0.1, 0.1), False


def _index(ym0, ym1):
    return 0.01, False


def _world(seed: int = 3):
    """M-6 と M-2 の買いの点と、買いとほぼ無関係な売りのキー。"""
    rng = random.Random(seed)
    keys = [(ym, ec) for ym in PERIODS for ec in ECS]
    buys = {leg: {k: rng.gauss(0, 1) for k in keys} for leg in op.COMBINED_LEGS}
    return buys, {k: rng.gauss(0, 1) for k in keys}


def _rows(seed: int = 3) -> dict:
    buys, sell = _world(seed)
    return X.rule_rows(PERIODS, buys, sell, _ret, _index)


# ── 食い違いの数え方 ─────────────────────────────────────────────────────────────

class TestConflictStats:
    """買いの 1 位 A が売りのキーでは最下位、という 5 社の検体（保有 5 社＝売るのは下位 1 社）。"""
    P1, P2, P3 = "2024-02", "2024-05", "2024-08"
    BUY = {"L1": {("2024-02", ec): s for ec, s in zip("ABCDE", [5, 4, 3, 2, 1])}}
    SELL = {("2024-02", ec): s for ec, s in zip("ABCDE", [0.1, 0.2, 0.3, 0.4, 0.5])}

    def _iv(self, ym, holdings, bought, sold):
        return {"from": ym, "holdings": list(holdings), "bought": list(bought), "sold": list(sold)}

    def test_a_company_flagged_on_the_day_it_was_bought_is_counted(self):
        s = X.conflict_stats([self._iv(self.P1, "ABCDE", "ABCDE", "")], self.BUY, self.SELL, None)
        assert (s["n_bought"], s["n_same_day"]) == (5, 1)

    def test_the_guard_removes_the_flag_from_current_candidates(self):
        s = X.conflict_stats([self._iv(self.P1, "ABCDE", "ABCDE", "")], self.BUY, self.SELL, 1)
        assert s["n_same_day"] == 0

    def test_a_flag_on_an_old_holding_is_not_a_same_day_conflict(self):
        s = X.conflict_stats([self._iv(self.P1, "ABCDE", "BCDE", "")], self.BUY, self.SELL, None)
        assert (s["n_bought"], s["n_same_day"]) == (4, 0)

    def test_sold_next_uses_the_previous_purchases(self):
        buy = {"L1": {(p, ec): s for p in (self.P1, self.P2, self.P3) for ec, s in zip("ABCDE", [5, 4, 3, 2, 1])}}
        sell = {(p, ec): float(i) for p in (self.P1, self.P2, self.P3) for i, ec in enumerate("ABCDE")}
        ivs = [self._iv(self.P1, "ABC", "ABC", ""), self._iv(self.P2, "BCD", "D", "A"), self._iv(self.P3, "BCE", "E", "D")]
        s = X.conflict_stats(ivs, buy, sell, None)
        assert (s["n_prev_bought"], s["n_sold_next"]) == (3 + 1, 1 + 1)         # 最後の区間で買った E は分母に入れない

    def test_sold_candidates_counts_names_still_in_the_top(self, monkeypatch):
        monkeypatch.setattr(op, "PORTFOLIO_TOP_K", 2)
        s = X.conflict_stats([self._iv(self.P1, "CDE", "", "AE")], self.BUY, self.SELL, None)
        assert (s["n_sold"], s["n_sold_candidates"]) == (2, 1)                  # A は上位 2 社、E は違う

    def test_share_pools_the_paths(self):
        stats = [{"a": 1, "b": 2}, {"a": 0, "b": 6}]
        assert X.share(stats, "a", "b") == pytest.approx(1 / 8) and X.share([{"a": 0, "b": 0}], "a", "b") is None


# ── 行と照合 ────────────────────────────────────────────────────────────────────

class TestRuleRows:
    def test_the_guard_never_sells_a_top_company(self):
        rows = _rows()
        assert rows["U0"]["conflicts"]["n_sold_candidates"] > 0                 # 検体で食い違いが起きている
        assert rows["U10"]["conflicts"]["n_sold_candidates"] == 0
        assert rows["U20"]["conflicts"]["n_sold_candidates"] == 0

    def test_the_guard_reduces_the_same_day_conflict_and_the_turnover(self):
        rows = _rows()
        assert rows["U0"]["conflicts"]["n_same_day"] > rows["U10"]["conflicts"]["n_same_day"]
        assert rows["U0"]["summary"]["turnover"] > rows["U10"]["summary"]["turnover"] \
            >= rows["U20"]["summary"]["turnover"]

    def test_union_rows_sell_a_fifth_of_the_whole_holdings(self):
        ivs = _rows()["U0"]["intervals"]
        for prev, iv in zip(ivs, ivs[1:]):
            assert len(iv["sold"]) == len(prev["holdings"]) // 5 and not set(iv["sold"]) & set(iv["holdings"])

    def test_wiring_check_compares_holdings_and_returns(self):
        rows = _rows()
        same = {"C": {"intervals": [dict(iv) for iv in rows["L0"]["intervals"]]}}
        assert X.wiring_check(rows, same)
        assert not X.wiring_check(rows, {"C": {"intervals": rows["U0"]["intervals"]}})
        same["C"]["intervals"][1] = {**same["C"]["intervals"][1], "net": 9.9}
        assert not X.wiring_check(rows, same)
        assert not X.wiring_check(rows, {"C": {"intervals": rows["L0"]["intervals"][:-1]}})


# ── 判定 ────────────────────────────────────────────────────────────────────────

def _row(ex, dd, flagged=0, **kw):
    return {"summary": {"annual_excess_index": ex, "max_drawdown": dd, "n_index_missing": 0, **kw},
            "conflicts": {"n_bought": 20, "n_same_day": flagged}}


def _paths(u10, u20, base=(0.30, 0.10, 4)) -> dict:
    """3 経路とも同じ値の検体。各引数は (超過, 最大下落, 当日に売却になる社数)。"""
    return {s: {"U0": _row(*base), "U10": _row(*u10), "U20": _row(*u20)} for s in X.SHIFTS}


class TestDecide:
    def test_both_pass_takes_the_smaller_change(self):
        d = X.decide(_paths((0.30, 0.10, 0), (0.40, 0.05, 0)))
        assert d["judged"] and d["decision"] == "U10" and d["candidates"]["U20"]["passes"]

    def test_only_the_wider_guard_passes(self):
        assert X.decide(_paths((0.25, 0.10, 0), (0.29, 0.10, 0)))["decision"] == "U20"

    def test_none_passes_keeps_the_current_rule(self):
        assert X.decide(_paths((0.25, 0.10, 0), (0.30, 0.15, 0)))["decision"] == "U0"

    @pytest.mark.parametrize("u10, ok", [((0.28, 0.10, 0), True), ((0.2799, 0.10, 0), False),
                                         ((0.30, 0.12, 0), True), ((0.30, 0.1201, 0), False),
                                         ((0.30, 0.10, 3), True), ((0.30, 0.10, 4), False)])
    def test_boundaries(self, u10, ok):
        assert X.decide(_paths(u10, (0.0, 0.9, 4)))["candidates"]["U10"]["passes"] is ok

    def test_no_conflict_in_the_baseline_keeps_the_current_rule(self):
        assert X.decide(_paths((0.30, 0.10, 0), (0.30, 0.10, 0), base=(0.30, 0.10, 0)))["decision"] == "U0"

    def test_drawdown_compares_the_worst_path(self):
        """1 つの経路で下落が大きくなっても、最も悪い経路の値が増えなければ条件は満たす（事前登録 §3 の (c)）。"""
        p = _paths((0.30, 0.10, 0), (0.30, 0.10, 0))
        p[0]["U0"], p[1]["U10"] = _row(0.30, 0.20, 4), _row(0.30, 0.19, 0)
        assert X.decide(p)["candidates"]["U10"]["worst_drawdown_rise"] == pytest.approx(-0.01)

    def test_excess_is_averaged_over_the_paths(self):
        p = _paths((0.30, 0.10, 0), (0.30, 0.10, 0))
        p[0]["U10"] = _row(0.25, 0.10, 0)
        assert X.decide(p)["candidates"]["U10"]["excess_index_diff_mean"] == pytest.approx(-0.05 / 3)

    def test_missing_path_or_value_is_not_judged(self):
        p = _paths((0.30, 0.10, 0), (0.30, 0.10, 0))
        assert not X.decide({s: p[s] for s in (0, 1)})["judged"]
        p[2]["U20"] = _row(None, 0.10, 0)
        d = X.decide(p)
        assert not d["judged"] and d["decision"] is None and "U20" in d["reasons"][0]


class TestFinish:
    def _finish(self, wiring=True, reproduced=True):
        main = {s: _rows(s + 3) for s in X.SHIFTS}
        info = {s: {"wiring_ok": wiring} for s in X.SHIFTS}
        return X.finish(main, main, info, {"passed": reproduced, "by_model": {}})

    def test_passing_checks_give_a_decision_and_the_tables(self):
        rep = self._finish()
        assert rep["checks"]["passed"] and rep["prereg_decision"]["judged"]
        assert set(rep["summary"]) == set(X.RULES) == set(rep["reference_m2_star"])
        assert rep["summary"]["U0"]["same_day_share"] > 0 and "same_day_share" not in rep["summary"]["L0"]
        assert rep["interval_tests"]["time_ordered"]["0"] == {"U10": None, "U20": None}   # 4 区間＝判定できない
        X._print(rep)

    @pytest.mark.parametrize("kw", [{"wiring": False}, {"reproduced": False}])
    def test_failed_checks_withhold_the_decision(self, kw):
        rep = self._finish(**kw)
        d = rep["prereg_decision"]
        assert not rep["checks"]["passed"] and d["judged"] is False and "照合が通らない" in d["reasons"][0]
        X._print(rep)


# ── 事前登録と日中キュー ────────────────────────────────────────────────────────

class TestPrereg:
    @pytest.fixture(autouse=True)
    def _quiet(self, monkeypatch):
        import collector_utils
        monkeypatch.setattr(prereg, "_head_sha", lambda: "a" * 40)
        monkeypatch.setattr(collector_utils, "force_utf8_stdout", lambda: None)

    def test_document_records_its_frozen_value(self):
        assert prereg.recorded_sha(prereg.read_document(X.PREREG)) == SHA

    def test_issue_is_1419(self):
        assert prereg.issue_url(prereg.read_document(X.PREREG)).endswith("/issues/1419")

    def test_document_and_code_agree_on_the_rule(self):
        body, _ = prereg.split_document(prereg.read_document(X.PREREG))
        for text in (f"平均が −{X.MAX_EXCESS_DROP:.2f} 以上", f"差が {X.MAX_DRAWDOWN_RISE:.2f} 以下",
                     f"記録と {X.REPRO_TOL} 以内", "片道 10bp", *(f"| {k} |" for k in (X.BASELINE, *X.CANDIDATES))):
            assert text in body, text
        assert [X.RULES[k][1] for k in X.CANDIDATES] == [10, 20] and op.DEFAULT_COST_BPS == 10.0

    def test_sha_mismatch_exits_2_before_loading(self):
        with pytest.raises(SystemExit) as e:
            X.main(["--prereg", X.PREREG, "--prereg-sha", "f" * 64])
        assert e.value.code == prereg.EXIT_MISMATCH

    def test_other_document_exits_2(self):
        other = "docs/prereg/label-audit.md"
        sha = prereg.body_sha256(prereg.read_document(other))
        assert X.main(["--prereg", other, "--prereg-sha", sha]) == prereg.EXIT_MISMATCH

    def test_missing_source_exits_2_before_loading_the_panel(self, tmp_path, monkeypatch):
        import scripts.ensemble_base_bakeoff as eb

        def boom(_args):
            raise AssertionError("12/7 の記録が無いのにパネルを読んだ")
        monkeypatch.setattr(eb, "_load_panel", boom)
        assert X.main(["--prereg", X.PREREG, "--prereg-sha", SHA, "--source", str(tmp_path / "none.json")]) \
            == prereg.EXIT_MISMATCH


class TestDaytimeJob:
    def test_job_passes_the_frozen_document(self):
        job = rd.JOBS["measure:sell-rule"]
        argv = list(job.argv)
        assert job.name == "sell_rule" and job.parallel_sensitive is True
        assert argv[argv.index("--prereg") + 1] == X.PREREG
        assert argv[argv.index("--prereg-sha") + 1] == SHA
        assert "--smoke" not in argv and "--source" not in argv
        assert job.measured_min <= rd.JOB_BUDGET_MIN

    def test_job_argv_is_accepted_by_the_script(self):
        argv = rd.JOBS["measure:sell-rule"].argv
        assert argv[1:3] == ("-m", "scripts.sell_rule_gate")
        args = X.build_parser().parse_args(list(argv[3:]))
        assert args.allow_full_pull and args.refresh_cache and not args.smoke
