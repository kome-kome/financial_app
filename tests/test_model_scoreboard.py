"""M-1〜M-7 の成績表（#1581・#1583・docs/prereg/model-scoreboard.md）の純関数と配線。

重い計算（各モデルの実行）は回さない。検査・全社同じ期の扱い・判定の境目・動作確認で成績を出さないこと・事前登録と
日中枠のジョブの照合を確かめる。
"""
import json
import random
import statistics

import pytest

import collector_utils
import scripts.model_scoreboard as X
import scripts.run_daytime as rd
from plugins.macro_snapshots import oof_backtest
from scripts import prereg

SHA = prereg.body_sha256(prereg.read_document(X.PREREG))
PERIODS = [f"{2021 + (2 + 3 * i - 1) // 12}-{(2 + 3 * i - 1) % 12 + 1:02d}" for i in range(19)]
ALL = [X.M1, X.M4, X.M6, X.BASELINE, X.M2, X.M5, X.M5_FIXED, X.M7]


# ── 検査 ────────────────────────────────────────────────────────────────────────

def _domain(n_periods=3, n_cos=200):
    order = {ym: [f"E{i:03d}" for i in range(n_cos)] for ym in PERIODS[:n_periods]}
    keys = [(ym, ec) for ym, ecs in order.items() for ec in ecs]
    return order, {k: 0.01 * (hash(k[1]) % 7) for k in keys}, keys


class TestCheckInputs:
    def test_full_coverage_passes(self):
        order, y, keys = _domain()
        got = X.check_inputs({"a": dict.fromkeys(keys, 1.0)}, {"a": dict(y)}, y, order)
        assert got["n_periods"] == 3 and got["n_rows_scored"] == got["n_rows_common"] == 600
        assert got["row_loss"] == 0 and got["max_realized_diff"] == {"a": 0.0}

    def test_extra_rows_outside_the_domain_are_ignored(self):
        order, y, keys = _domain()
        extra = {("2030-01", "E000"): 9.9}
        got = X.check_inputs({"a": {**dict.fromkeys(keys, 1.0), **extra}}, {"a": {**y, **extra}}, y, order)
        assert got["n_rows_scored"] == 600

    @pytest.mark.parametrize("n_lost, ok", [(6, True), (7, False)])
    def test_the_row_loss_limit_is_one_percent(self, n_lost, ok):
        order, y, keys = _domain()
        preds = {"a": dict.fromkeys(keys, 1.0), "b": dict.fromkeys(keys[n_lost:], 1.0)}
        if ok:
            assert X.check_inputs(preds, {}, y, order)["missing_rows"] == {"a": 0, "b": 6}
        else:
            with pytest.raises(X.InputMissing, match="減った"):
                X.check_inputs(preds, {}, y, order)

    def test_a_lost_period_stops_even_when_the_rows_are_few(self):
        """期が丸ごと消えると、残りの期だけで静かに比べることになる（walk-forward は失敗した期を捨てる）。"""
        order, y, keys = _domain(3, 1000)
        small = PERIODS[0]
        order[small] = order[small][:5]
        keys = [(ym, ec) for ym, ecs in order.items() for ec in ecs]
        preds = {"a": dict.fromkeys(keys, 1.0), "b": {k: 1.0 for k in keys if k[0] != small}}
        with pytest.raises(X.InputMissing, match=small):
            X.check_inputs(preds, {}, y, order)

    @pytest.mark.parametrize("bad", [0.5, float("nan")])
    def test_a_different_realized_return_stops(self, bad):
        order, y, keys = _domain()
        ys = {**y, keys[5]: bad}
        with pytest.raises(X.InputMissing, match="実現リターン"):
            X.check_inputs({"a": dict.fromkeys(keys, 1.0)}, {"a": ys}, y, order)

    @pytest.mark.parametrize("bad", [float("nan"), float("inf")])
    def test_a_non_finite_prediction_counts_as_missing(self, bad):
        order, y, keys = _domain()
        preds = {"a": X.finite_only({**dict.fromkeys(keys, 1.0), **dict.fromkeys(keys[:7], bad)})}
        with pytest.raises(X.InputMissing, match="減った"):
            X.check_inputs(preds, {}, y, order)

    def test_an_empty_domain_stops(self):
        with pytest.raises(X.InputMissing):
            X.check_inputs({"a": {}}, {}, {}, {})


# ── 期別の系列 ──────────────────────────────────────────────────────────────────

def _oof(ic: dict, top: dict) -> dict:
    return {"rank_ic_by_period": ic, "top_k_excess_return_by_period": {str(X.TOP_K): top}}


class TestPeriodSeries:
    def test_a_flat_period_counts_as_zero_not_dropped(self):
        ps = PERIODS[:3]
        o = _oof({ps[0]: 0.3, ps[1]: 0.02, ps[2]: 0.3}, {p: 0.1 for p in ps})     # ps[1] は丸めの差で付いた値
        got = X.period_series(o, [ps[1]], ps)
        assert got["rank_ic"] == {ps[0]: 0.3, ps[1]: 0.0, ps[2]: 0.3}
        assert got["top_k_excess"][ps[1]] == 0.0

    def test_a_flat_period_without_a_value_is_still_zero(self):
        got = X.period_series(_oof({PERIODS[0]: 0.3}, {PERIODS[0]: 0.1}), [PERIODS[1]], PERIODS[:2])
        assert got["rank_ic"][PERIODS[1]] == 0.0

    @pytest.mark.parametrize("o", [_oof({}, {PERIODS[0]: 0.1}), _oof({PERIODS[0]: 0.1}, {}),
                                   _oof({PERIODS[0]: None}, {PERIODS[0]: 0.1})])
    def test_a_missing_value_stops(self, o):
        with pytest.raises(X.InputMissing, match=PERIODS[0]):
            X.period_series(o, [], PERIODS[:1])

    def test_flat_periods_reads_only_the_domain(self):
        order = {PERIODS[0]: ["A", "B"], PERIODS[1]: ["A", "B"]}
        preds = {(PERIODS[0], "A"): 1.0, (PERIODS[0], "B"): 1.0, (PERIODS[0], "Z"): 5.0,
                 (PERIODS[1], "A"): 1.0, (PERIODS[1], "B"): 2.0}
        assert X.flat_periods(preds, order) == [PERIODS[0]]


# ── 判定 ────────────────────────────────────────────────────────────────────────

def _series(n=19, **levels) -> dict:
    """{モデル: 系列}。levels[モデル] = (rank-IC, 上位10社超過)。無いモデルは相手より低い。"""
    levels = {X.BASELINE: (0.25, 0.20), X.M6: (0.20, 0.25), **levels}
    return {name: {"rank_ic": {p: levels.get(name, (0.1, 0.1))[0] + 0.02 * (-1) ** i for i, p in enumerate(PERIODS[:n])},
                   "top_k_excess": {p: levels.get(name, (0.1, 0.1))[1] for p in PERIODS[:n]}} for name in ALL}


class TestDecide:
    def test_beating_both_bars_on_both_metrics_passes(self):
        d = X.decide(_series(**{X.M4: (0.26, 0.26)}))
        assert d["judged"] is True and d["may_rechallenge"] == [X.M4]
        assert d["tests"][X.M4]["diff"][X.BASELINE]["rank_ic"] == pytest.approx(0.01)

    @pytest.mark.parametrize("level", [(0.22, 0.30), (0.30, 0.22), (0.19, 0.30), (0.30, 0.19)])
    def test_missing_any_one_condition_fails(self, level):
        """片方の相手・片方の指標だけでは越えたことにしない。"""
        assert X.decide(_series(**{X.M4: level}))["may_rechallenge"] == []

    def test_a_tie_is_not_a_pass(self):
        s = _series(**{X.M4: (0.30, 0.25)})
        assert X.decide(s)["tests"][X.M4]["diff"][X.M6]["top_k_excess"] == 0
        assert X.decide(s)["may_rechallenge"] == []

    def test_only_the_registered_models_are_judged(self):
        """M-2 と M-5 の今の版は、上回っても判定に出ない（参考）。"""
        d = X.decide(_series(**{X.M2: (0.9, 0.9), X.M5: (0.9, 0.9)}))
        assert d["may_rechallenge"] == [] and set(d["tests"]) == {X.M1, X.M4, X.M5_FIXED, X.M7}

    @pytest.mark.parametrize("n, judged", [(15, True), (14, False)])
    def test_too_few_periods_is_not_judged(self, n, judged):
        d = X.decide(_series(n, **{X.M4: (0.9, 0.9)}))
        assert d["judged"] is judged
        if not judged:
            assert d["may_rechallenge"] is None and "14" in d["reasons"][0]

    def test_the_chance_level_written_in_the_document(self):
        """事前登録 §4-4: 実力が同じモデルが越える割合は約 1/5（4 つの差の相関 0.5）。"""
        rng = random.Random(0)
        n = 40000
        hit = 0
        for _ in range(n):
            common = rng.gauss(0, 1)
            hit += all(common + rng.gauss(0, 1) > 0 for _ in range(4))
        assert hit / n == pytest.approx(0.2, abs=0.01)


class TestJudge:
    def _inputs(self, n_periods=16, n_cos=60):
        rng = random.Random(1)
        order = {ym: [f"E{i:02d}" for i in range(n_cos)] for ym in PERIODS[:n_periods]}
        y = {(ym, ec): rng.gauss(0, 0.2) for ym, ecs in order.items() for ec in ecs}
        noise = {X.M4: 0.05}                       # M-4 だけ答えに近い
        preds = {name: {k: v + rng.gauss(0, noise.get(name, 1.0)) for k, v in y.items()} for name in ALL}
        return preds, y, order

    def test_scores_match_an_independent_backtest(self):
        preds, y, order = self._inputs()
        rep = X.judge(preds, preds[X.M2], y, order, {})
        own = oof_backtest({ym: [(preds[X.M4][(ym, ec)], y[(ym, ec)]) for ec in ecs] for ym, ecs in order.items()})
        assert rep["scores"][X.M4]["rank_ic"] == own["rank_ic"]["mean"]
        means = rep["prereg_decision"]["means"][X.M4]
        assert means["rank_ic"] == pytest.approx(statistics.fmean(own["rank_ic_by_period"].values()))
        assert rep["prereg_decision"]["may_rechallenge"] == [X.M4]
        assert set(rep["reference_ewc"]) == set(X.JUDGED)

    def test_the_production_row_does_not_shrink_the_judged_domain(self):
        preds, y, order = self._inputs()
        half = {k: v for k, v in preds[X.M2].items() if int(k[1][1:]) < 30}
        rep = X.judge(preds, half, y, order, {})
        assert set(rep["n_rows"].values()) == {60} and set(rep["n_rows_reference"].values()) == {30}
        assert X.PRODUCTION not in rep["scores"] and X.PRODUCTION in rep["scores_reference"]

    def test_flat_periods_lower_the_mean(self):
        preds, y, order = self._inputs()
        flat = {X.M4: PERIODS[:8]}
        full, cut = (X.judge(preds, preds[X.M2], y, order, f)["prereg_decision"]["means"][X.M4]["rank_ic"]
                     for f in ({}, flat))
        assert cut < 0.6 * full


# ── 配線 ────────────────────────────────────────────────────────────────────────

class TestWiring:
    def test_flat_m6_is_read_before_the_size_neutralization(self, monkeypatch):
        from plugins import macro_ensemble
        monkeypatch.setattr(macro_ensemble, "neutralize_size_by_ym",
                            lambda resid, meta, cap: ({ym: [(yh + i, y) for i, (yh, y) in enumerate(v)]
                                                       for ym, v in resid.items()}, 0))
        store: dict = {}
        with X.capture_flat_m6(store):
            out, _n = macro_ensemble.neutralize_size_by_ym({"2021-02": [(1.0, 0.1), (1.0, 0.2)],
                                                            "2021-05": [(1.0, 0.1), (2.0, 0.2)]}, {}, {})
        assert X.m6_flat_periods(store, {"2021-02": [], "2021-05": []}) == ["2021-02"]
        assert out["2021-02"][1][0] == 2.0

    def test_an_unseen_m6_period_stops(self):
        """中立化が呼ばれないと一覧は空になる。それを「全社同じ期は無かった」と読まない。"""
        store: dict = {}
        with X.capture_flat_m6(store):
            pass
        with pytest.raises(X.InputMissing, match="2021-02"):
            X.m6_flat_periods(store, {"2021-02": []})

    def _common(self):
        rng = random.Random(2)
        return {ym: [(f"E{i:02d}", (rng.random(), rng.random(), rng.random()), rng.gauss(0, 0.2)) for i in range(40)]
                for ym in PERIODS[:5]}

    def _m4(self, common):
        from plugins import macro_ensemble
        from plugins.utils import coerce_params
        p = coerce_params(macro_ensemble.plugin.params_schema(), {})
        stacked, _w = macro_ensemble._stack_walk_forward(common, p["weight_method"], p["grid_step"],
                                                         p["min_meta_months"], n_base=3)
        return stacked

    def test_stacked_predictions_keep_the_company_order(self):
        common = self._common()
        stacked = self._m4(common)
        got = X.stacked_predictions({"common": common, "bases": ["a", "b", "c"], "oof": oof_backtest(stacked)})
        ym = PERIODS[3]
        assert [got[(ym, ec)] for ec, *_ in common[ym]] == [yh for yh, _y in stacked[ym]]

    def test_stacked_predictions_that_do_not_reproduce_m4_stop(self):
        common = self._common()
        with pytest.raises(X.InputMissing, match="作り直せない"):
            X.stacked_predictions({"common": common, "bases": ["a", "b", "c"], "oof": {"rank_ic": {"mean": 0.5}}})

    def test_the_fixed_m5_config_is_accepted_and_differs_from_the_current_one(self):
        from plugins import get_plugin
        from plugins.utils import coerce_params
        schema = get_plugin(X.M5).params_schema()
        now, fixed = coerce_params(schema, X.STANDALONE[X.M5][1]), coerce_params(schema, X.STANDALONE[X.M5_FIXED][1])
        assert {k for k in now if now[k] != fixed[k]} == {"objective", "early_stopping_split"}
        assert (now["objective"], now["early_stopping_split"]) == ("rank:pairwise", "none")

    def test_the_m5_rows_change_nothing_else_from_m2(self):
        """M-5 と M-2 の差は学習の目的と止め方だけ（特徴量や木の設定が違うと、何を比べたのか分からない）。"""
        from plugins import get_plugin
        from plugins.utils import coerce_params
        m2 = coerce_params(get_plugin(X.M2).params_schema(), {})
        m5 = coerce_params(get_plugin(X.M5).params_schema(), {})
        assert {k: m5[k] for k in m2} == m2 and set(m5) - set(m2) == {"objective", "early_stopping_split"}


class TestLoadPanel:
    class Db:
        commits = 0

        def commit(self):
            self.commits += 1

    @pytest.fixture
    def loaded(self, monkeypatch):
        import plugins.macro_snapshots as ms
        seen: dict = {}
        prices = {f"E{i}": [ms._WEEKLY_PX("2026-12-18", 100.0 + i, None)] for i in range(5)}

        def load_data(db, with_volume=True):
            seen["with_volume"] = with_volume
            return prices, {"E0": []}, {"E0": object()}

        def preload_macro(db, prices_by_co, names):
            seen["prices"], seen["names"] = prices_by_co, names
            return {"x": {}}
        monkeypatch.setattr(ms, "load_data", load_data)
        monkeypatch.setattr(ms, "preload_macro", preload_macro)
        return prices, seen

    def test_the_production_loader_is_used_as_is(self, loaded):
        """日付は本番と同じ最後の営業日のまま渡す（月曜に直すと月末の週がずれ、M-7 の照合で止まる）。"""
        prices, seen = loaded
        db = self.Db()
        got = X.load_panel(db)
        assert got[0] is prices and seen["with_volume"] is False and db.commits == 1

    def test_every_model_finds_its_macro_series(self, loaded):
        from plugins import get_plugin
        from plugins.macro_transformer import _m6_panel_args
        X.load_panel(self.Db())
        names = loaded[1]["names"]
        need = {n for m in (X.M2, X.M6) for n in get_plugin(m).params_schema()["macro_features"]["default"]}
        assert need | set(_m6_panel_args()["macro_names"]) <= set(names) and len(names) == len(set(names))

    def test_smoke_keeps_the_first_companies(self, loaded):
        assert list(X.load_panel(self.Db(), 2)[0]) == ["E0", "E1"] == list(loaded[1]["prices"])

    def test_no_prices_stops(self, monkeypatch):
        import plugins.macro_snapshots as ms
        monkeypatch.setattr(ms, "load_data", lambda db, with_volume=True: ({}, {}, {}))
        with pytest.raises(X.InputMissing):
            X.load_panel(self.Db())


# ── CLI ─────────────────────────────────────────────────────────────────────────

ARGS = ["--prereg", X.PREREG, "--prereg-sha", SHA]


@pytest.fixture(autouse=True)
def _keep_stdout(monkeypatch):
    # 標準出力の差し替えは pytest のキャプチャを壊す（force_utf8_stdout の docstring）
    monkeypatch.setattr(collector_utils, "force_utf8_stdout", lambda: None)


def _report(judged=True) -> dict:
    row = {"rank_ic": 0.123456, "top_k_excess_return": 0.234567, "short_side_spread": 0.1}
    n = 16 if judged else 14
    return {"checks": {"n_periods": n, "n_rows_scored": 99, "row_loss": 0.0, "flat_periods": {k: [] for k in ALL}},
            "timings_min": {X.M7: 1.0}, "macro_features": {X.M2: ["a", "b"]}, "scores": {k: dict(row) for k in ALL},
            "scores_reference": {X.PRODUCTION: dict(row)}, "series": _series(n),
            "prereg_decision": X.decide(_series(n, **{X.M4: (0.9, 0.9)}))}


@pytest.fixture
def _no_panel(monkeypatch):
    monkeypatch.setattr(X, "load_panel", lambda db, smoke_companies=None: ({}, {}, {}, {}))


class TestCli:
    def test_sha_mismatch_exits_2_before_loading(self):
        with pytest.raises(SystemExit) as e:
            X.main(["--prereg", X.PREREG, "--prereg-sha", "f" * 64])
        assert e.value.code == prereg.EXIT_MISMATCH

    def test_other_document_exits_2(self):
        other = "docs/prereg/label-audit.md"
        sha = prereg.body_sha256(prereg.read_document(other))
        assert X.main(["--prereg", other, "--prereg-sha", sha]) == prereg.EXIT_MISMATCH

    def test_missing_input_exits_3_without_an_output(self, monkeypatch, tmp_path, _no_panel):
        def boom(*a, **k):
            raise X.InputMissing("M-7 が回せない")
        monkeypatch.setattr(X, "run", boom)
        out = tmp_path / "o.json"
        assert X.main([*ARGS, "--out", str(out)]) == X.EXIT_INPUT
        assert not out.exists()

    @pytest.mark.parametrize("judged, code", [(True, 0), (False, X.EXIT_INPUT)])
    def test_the_exit_code_follows_the_decision(self, monkeypatch, tmp_path, capsys, _no_panel, judged, code):
        monkeypatch.setattr(X, "run", lambda *a, **k: _report(judged))
        out = tmp_path / "o.json"
        assert X.main([*ARGS, "--out", str(out)]) == code
        got = json.loads(out.read_text(encoding="utf-8"))
        assert got["prereg_sha256"] == SHA and got["prereg_decision"]["judged"] is judged
        assert ("判定しない" in capsys.readouterr().out) is not judged

    def test_smoke_never_shows_a_score(self, monkeypatch, tmp_path, capsys, _no_panel):
        """動作確認で成績が見えると、測る前に結果を見たことになる。画面にも JSON にも出さない。"""
        seen = {}

        def run(panel, db, *, quiet=False):
            seen["quiet"] = quiet
            return _report()
        monkeypatch.setattr(X, "run", run)
        out = tmp_path / "s.json"
        assert X.main([*ARGS, "--smoke", "--out", str(out)]) == 0
        text = out.read_text(encoding="utf-8") + capsys.readouterr().out
        assert seen == {"quiet": True}
        assert "0.123456" not in text and "0.234567" not in text and "+0.1235" not in text
        got = json.loads(out.read_text(encoding="utf-8"))
        assert not {"scores", "series", "prereg_decision", "reference_ewc", "scores_reference"} & set(got)
        assert got["checks"]["n_periods"] == 16 and set(got["models"]) == {*ALL, X.PRODUCTION}

    def test_smoke_writes_to_its_own_file(self):
        assert X._SMOKE_OUT != X._OUT


class TestDaytimeJob:
    JOB = rd.JOBS["measure:model-scoreboard"]

    def test_job_passes_the_frozen_document(self):
        argv = list(self.JOB.argv)
        assert self.JOB.name == "model_scoreboard" and self.JOB.parallel_sensitive is True
        assert argv[argv.index("--prereg") + 1] == X.PREREG
        assert argv[argv.index("--prereg-sha") + 1] == SHA
        assert "--smoke" not in argv and self.JOB.measured_min <= rd.JOB_BUDGET_MIN

    def test_job_argv_is_accepted_by_the_script(self):
        argv = self.JOB.argv
        assert argv[1:3] == ("-m", "scripts.model_scoreboard")
        assert not X.build_parser().parse_args(list(argv[3:])).smoke
