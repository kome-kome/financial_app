"""単純な基準線とモデルの比較（#1417・docs/prereg/simple-baseline.md）の純関数と配線。

重い計算（M-4・M-2 の実行・運用再現）は回さない。基準線の式・社の並び順に依らないこと・照合・判定の境目・事前登録と
日中枠のジョブの照合を確かめる。
"""
import random

import pytest

import scripts.run_daytime as rd
import scripts.simple_baseline_gate as X
from plugins.macro_snapshots import oof_backtest
from scripts import prereg

SHA = prereg.body_sha256(prereg.read_document(X.PREREG))
PERIODS = [f"{2021 + (2 + 3 * i - 1) // 12}-{(2 + 3 * i - 1) % 12 + 1:02d}" for i in range(19)]


def _oof(ic: dict, top: dict) -> dict:
    return {"rank_ic_by_period": ic, "top_k_excess_return_by_period": {str(X.TOP_K): top}}


def _scores(ic_diff: float, top_diff: float, n: int = 19, noise: float = 0.02) -> tuple[dict, dict]:
    """モデルと基準線の組。差は ic_diff のまわりに交互に noise だけ揺らす。"""
    ps = PERIODS[:n]
    base = {p: 0.20 for p in ps}
    model = {p: 0.20 + ic_diff + noise * (-1) ** i for i, p in enumerate(ps)}
    return _oof(model, {p: 0.10 + top_diff for p in ps}), _oof(base, {p: 0.10 for p in ps})


# ── 単純な基準線 ────────────────────────────────────────────────────────────────

class TestIndicatorValues:
    FEATS = ["per", "roe", "pbr", "div_yield"]

    def test_reads_the_three_columns_by_name(self):
        got = X.indicator_values({"2021-02": [([0.08, 9.0, 0.6, 4.0], 0.1), ([-0.02, 9.0, 1.5, 0.0], 0.2)]},
                                 {"2021-02": ["E1", "E2"]}, self.FEATS)
        assert got["益利回り"] == {("2021-02", "E1"): 0.08, ("2021-02", "E2"): -0.02}
        assert got["PBR"][("2021-02", "E2")] == 1.5 and got["配当利回り"][("2021-02", "E1")] == 4.0

    def test_a_missing_column_is_an_error(self):
        with pytest.raises(ValueError):
            X.indicator_values({}, {}, ["per", "pbr"])

    def test_rows_and_companies_must_match(self):
        with pytest.raises(ValueError):
            X.indicator_values({"2021-02": [([1.0, 1.0, 1.0, 1.0], 0.1)]}, {"2021-02": ["E1", "E2"]}, self.FEATS)

    def test_stops_when_per_is_not_the_earnings_yield(self, monkeypatch):
        """列 per が本物の PER に戻ると、向きが逆のまま例外なく計算が通ってしまう。"""
        monkeypatch.setattr(X, "FIN_EARNINGS_YIELD", False)
        with pytest.raises(ValueError, match="FIN_EARNINGS_YIELD"):
            X.indicator_values({}, {}, self.FEATS)

    def test_the_columns_are_what_m6_uses(self):
        """3 指標の列が M-6 の財務の入力の既定に全部ある（無ければ共通域の行から読めない）。"""
        from plugins import get_plugin
        from plugins.utils import coerce_params
        names = coerce_params(get_plugin(X.M6).params_schema(), {})["fin_features"]
        assert {col for col, _sign in X.INDICATORS.values()} <= set(names)


class TestBaselineScores:
    VALUES = {
        "配当利回り": {("m", "A"): 4.0, ("m", "B"): 0.0, ("m", "C"): 0.0, ("m", "D"): 2.0},
        "PBR":       {("m", "A"): 0.5, ("m", "B"): -3.0, ("m", "C"): 2.0, ("m", "D"): 1.0},
        "益利回り":   {("m", "A"): 0.10, ("m", "B"): -0.20, ("m", "C"): 0.02, ("m", "D"): 0.05},
    }

    def test_matches_a_hand_calculation(self):
        got = X.baseline_scores(self.VALUES, {"m": ["A", "B", "C", "D"]})
        # 順位（大きいほど割安）: 配当 A4 D3 BC1.5 / PBR A4 D3 C2 B1（債務超過は最も割高）/ 益利回り A4 D3 C2 B1
        want = {"A": (4 + 4 + 4) / 12, "D": (3 + 3 + 3) / 12, "C": (1.5 + 2 + 2) / 12, "B": (1.5 + 1 + 1) / 12}
        assert got == {("m", ec): pytest.approx(v) for ec, v in want.items()}

    def test_negative_book_values_tie_at_the_bottom(self):
        assert X.cheapness("PBR", -0.1) == X.cheapness("PBR", -9.0) == X.cheapness("PBR", 0.0) < X.cheapness("PBR", 99.0)

    def test_does_not_depend_on_the_order_of_companies(self):
        rng = random.Random(0)
        ecs = [f"E{i:03d}" for i in range(60)]
        values = {label: {("m", ec): round(rng.uniform(-1, 5), 1) for ec in ecs} for label in X.INDICATORS}
        want = X.baseline_scores(values, {"m": ecs})
        for seed in range(5):
            shuffled = random.Random(seed).sample(ecs, len(ecs))
            got = X.baseline_scores(values, {"m": shuffled})
            assert got == {k: pytest.approx(v, abs=1e-12) for k, v in want.items()}

    def test_ranks_only_within_the_period_and_the_given_companies(self):
        vals = {"配当利回り": {("m", "A"): 1.0, ("m", "B"): 2.0, ("n", "A"): 9.0}}
        assert X.baseline_scores(vals, {"m": ["A"], "n": ["A"], "k": []}) == {("m", "A"): 1.0, ("n", "A"): 1.0}

    def test_cheap_winners_get_a_positive_rank_ic(self):
        """割安な社ほど値上がりする作り物で rank-IC が +1 になる＝向きを取り違えていない。"""
        ecs = [f"E{i:02d}" for i in range(30)]
        vals = {"配当利回り": {("m", ec): i for i, ec in enumerate(ecs)},
                "PBR": {("m", ec): 10.0 - i * 0.1 for i, ec in enumerate(ecs)},
                "益利回り": {("m", ec): 0.01 * i for i, ec in enumerate(ecs)}}
        sc = X.baseline_scores(vals, {"m": ecs})
        out = oof_backtest({"m": [(sc[("m", ec)], 0.01 * i) for i, ec in enumerate(ecs)]})
        assert out["rank_ic_by_period"]["m"] == pytest.approx(1.0)


# ── 照合と判定 ──────────────────────────────────────────────────────────────────

class TestReproductionCheck:
    OLD = {m: {"2022-05": 0.20, "2022-08": 0.30} for m in X.MODELS}

    def _new(self, **over):
        return {m: _oof({**self.OLD[m], **over.get(m, {})}, {}) for m in X.MODELS}

    def test_compares_the_mean_not_each_period(self):
        """1 期だけ大きく動いても、期平均が許容に入っていれば通す（ADR-0082 の外れ方を避ける）。"""
        assert X.reproduction_check(self._new(**{X.M6: {"2022-05": 0.20 + 1.9 * X.REPRO_TOL}}), self.OLD)["passed"]
        assert not X.reproduction_check(self._new(**{X.M6: {"2022-05": 0.20 + 2.1 * X.REPRO_TOL}}), self.OLD)["passed"]

    def test_both_models_must_pass(self):
        r = X.reproduction_check(self._new(**{X.TIME_ORDERED: {"2022-05": 0.5}}), self.OLD)
        assert r["by_model"][X.M6]["passed"] and not r["passed"]

    def test_different_periods_or_no_record_fail(self):
        r = X.reproduction_check(self._new(**{X.M6: {"2022-11": 0.25}}), self.OLD)
        assert not r["passed"] and r["by_model"][X.M6]["period_mismatch"] == ["2022-11"]
        assert not X.reproduction_check(self._new(), {})["passed"]


class TestDecide:
    WIN, LOSE = (0.05, 0.03), (-0.05, -0.03)

    def _d(self, m6, m2, **kw):
        return X.decide({X.M6: _scores(*m6, **kw), X.TIME_ORDERED: _scores(*m2, **kw)})

    @pytest.mark.parametrize("m6,m2,want,names", [
        (WIN, WIN, "both_confirmed", [X.M6, X.TIME_ORDERED]),
        (WIN, LOSE, "one_confirmed", [X.M6]),
        (LOSE, WIN, "one_confirmed", [X.TIME_ORDERED]),
        (LOSE, LOSE, "none_confirmed", []),
    ])
    def test_counts_the_confirmed_models(self, m6, m2, want, names):
        d = self._d(m6, m2)
        assert d["judged"] and d["decision"] == want and d["confirmed"] == names

    def test_rank_ic_alone_is_not_enough(self):
        """rank-IC で勝っても、上位 10 社の超過が基準線以下なら未確認。等しいのも「上回る」ではない。"""
        assert self._d((0.05, -0.01), (0.05, 0.0))["decision"] == "none_confirmed"

    def test_an_insignificant_edge_is_unconfirmed(self):
        ps = PERIODS
        wild = _oof({p: 0.20 + (0.4 if i < 10 else -0.35) for i, p in enumerate(ps)}, {p: 0.2 for p in ps})
        base = _oof({p: 0.20 for p in ps}, {p: 0.1 for p in ps})
        d = X.decide({X.M6: (wild, base), X.TIME_ORDERED: (wild, base)})
        assert d["judged"] and d["tests"][X.M6]["rank_ic"]["mean"] > 0 and d["decision"] == "none_confirmed"

    def test_too_few_periods_is_not_judged(self):
        d = X.decide({X.M6: _scores(*self.WIN), X.TIME_ORDERED: _scores(*self.WIN, n=14)})
        assert not d["judged"] and d["decision"] is None and "M-2(時間順)" in d["reasons"][0]
        assert X.decide({m: _scores(*self.WIN, n=15) for m in X.MODELS})["judged"]


class TestJudge:
    """採点 → 照合 → 判定の一続き（作り物の 20 期・60 社）。"""

    MONTHS = [f"{2021 + (1 + 3 * i) // 12}-{(1 + 3 * i) % 12 + 1:02d}" for i in range(20)]
    ECS = [f"E{i:02d}" for i in range(60)]

    def _inputs(self):
        rng = random.Random(7)
        order = {m: list(self.ECS) for m in self.MONTHS}
        keys = [(m, ec) for m in self.MONTHS for ec in self.ECS]
        y = {k: rng.gauss(0, 1) for k in keys}
        values = {label: {k: rng.uniform(0.1, 5) for k in keys} for label in X.INDICATORS}     # 答えと無関係
        good = {k: v + rng.gauss(0, 0.5) for k, v in y.items()}                                # 答えに近い予測
        bad = {k: rng.gauss(0, 1) for k in keys}
        return order, y, values, good, bad

    def _judge(self, m6, m2, recorded=None, months=None):
        order, y, values, good, bad = self._inputs()
        pick = {"good": good, "bad": bad}
        months = months or self.MONTHS[5:]
        args = (pick[m6], bad, {k: v for k, v in pick[m2].items() if k[0] in months}, y, order, values, months)
        if recorded is None:
            series = X.judge(*args, {})["series_selected"]
            recorded = {m: series[m]["rank_ic"] for m in X.MODELS}
        return X.judge(*args, recorded)

    def test_a_model_close_to_the_answer_is_confirmed_and_noise_is_not(self):
        got = self._judge("good", "bad")
        d = got["prereg_decision"]
        assert got["reproduction"]["passed"] and d["judged"]
        assert d["decision"] == "one_confirmed" and d["confirmed"] == [X.M6]

    def test_each_model_is_compared_on_its_own_periods(self):
        got = self._judge("good", "good")
        assert got["prereg_decision"]["tests"][X.M6]["rank_ic"]["n_common"] == 20
        assert got["prereg_decision"]["tests"][X.TIME_ORDERED]["rank_ic"]["n_common"] == 15
        assert got["scores_selected"][X.PRODUCTION]["n_periods"] == 15
        assert set(got["scores_full"]) == {X.M6, X.BASELINE, *(f"指標: {label}" for label in X.INDICATORS)}

    def test_failed_reproduction_withholds_the_decision(self):
        off = {m: dict.fromkeys(self.MONTHS[5:], 0.0) for m in X.MODELS}
        got = self._judge("good", "good", recorded=off)
        assert not got["reproduction"]["passed"] and got["prereg_decision"]["judged"] is False
        assert "照合が通らない" in got["prereg_decision"]["reasons"][0] and got["prereg_decision"]["tests"] == {}

    def test_months_without_a_choice_are_not_judged(self):
        """選択の月と test 月の格子がずれると M-2 の期が 0 になる（社数を絞った動作確認で起きる形）。落ちずに判定しない。"""
        got = self._judge("good", "good", recorded={}, months=["2022-01", "2022-04"])
        assert got["scores_selected"][X.TIME_ORDERED]["n_periods"] == 0
        assert got["prereg_decision"]["judged"] is False


class TestSimilarity:
    def test_same_order_and_reversed_order(self):
        ecs = [f"E{i:02d}" for i in range(40)]
        up = {("m", ec): float(i) for i, ec in enumerate(ecs)}
        down = {k: -v for k, v in up.items()}
        same, rev = X.similarity(up, up, {"m": ecs}, ["m"]), X.similarity(up, down, {"m": ecs}, ["m"])
        assert same["mean_rank_corr"] == pytest.approx(1.0) and same["mean_top_overlap"] == X.TOP_K
        assert rev["mean_rank_corr"] == pytest.approx(-1.0) and rev["mean_top_overlap"] == 0


class TestReplaySummary:
    def test_missing_index_is_not_averaged_away(self):
        def row(ex, dd):
            return {"label": "x", "summary": {"annual_excess_index": ex, "max_drawdown": dd}}
        s = X.replay_summary({0: {"rows": {"C": row(0.1, 0.05), "S": row(0.2, 0.10)}},
                              1: {"rows": {"C": row(0.3, 0.02), "S": row(None, 0.20)}}})
        assert s["C"]["mean_excess_index"] == pytest.approx(0.2) and s["C"]["worst_drawdown"] == 0.05
        assert s["S"]["mean_excess_index"] is None and s["S"]["worst_drawdown"] == 0.20


# ── 事前登録と日中キュー ────────────────────────────────────────────────────────

class TestPrereg:
    @pytest.fixture(autouse=True)
    def _quiet(self, monkeypatch):
        import collector_utils
        monkeypatch.setattr(prereg, "_head_sha", lambda: "a" * 40)
        monkeypatch.setattr(collector_utils, "force_utf8_stdout", lambda: None)

    def test_document_records_its_frozen_value(self):
        assert prereg.recorded_sha(prereg.read_document(X.PREREG)) == SHA

    def test_issue_is_1417(self):
        assert prereg.issue_url(prereg.read_document(X.PREREG)).endswith("/issues/1417")

    def test_document_and_code_agree_on_the_rule(self):
        body, _ = prereg.split_document(prereg.read_document(X.PREREG))
        for text in (f"成分 {X.EWC_COMPONENTS_QUARTERLY}", f"共通の期が {X.EWC_MIN_PERIODS} に満たない",
                     f"片側 p が {X.ALPHA:.2f} 未満", f"差の絶対値が {X.REPRO_TOL} 以下",
                     "both_confirmed", "one_confirmed", "none_confirmed", *X.INDICATORS):
            assert text in body, text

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
        job = rd.JOBS["measure:simple-baseline"]
        argv = list(job.argv)
        assert job.name == "simple_baseline" and job.parallel_sensitive is True
        assert argv[argv.index("--prereg") + 1] == X.PREREG
        assert argv[argv.index("--prereg-sha") + 1] == SHA
        assert "--smoke" not in argv and "--source" not in argv
        assert job.measured_min <= rd.JOB_BUDGET_MIN

    def test_job_argv_is_accepted_by_the_script(self):
        argv = rd.JOBS["measure:simple-baseline"].argv
        assert argv[1:3] == ("-m", "scripts.simple_baseline_gate")
        args = X.build_parser().parse_args(list(argv[3:]))
        assert args.allow_full_pull and args.refresh_cache and not args.smoke
