"""M-6 のマクロ列を、学習の答えから月平均を引くことで置き換えるモード（`--macro-demean`・#1421）。

交差項の無い線形の M-6 では、マクロ列は社の順位を直接は動かさない。外すと成績が落ちるのは月ごとの相場の上げ下げを吸収して
いるからで、答えから月平均を引けば列が要らなくなる、という見立てを事前登録（`docs/prereg/macro-demean.md`）の規則で測る。
危ないのは**もっともらしい別のものを比べる**形:
  - マクロ列が外れていない・財務の列まで変わっている
  - 月平均が引かれていない（候補が対照と同じになる）
  - 分母が本番でない（M-6 の本番がマクロ無しに変わった後で回す）
  - 対照が落ちていない（マクロの効きが再現していない）のに「置き換えられた」と読む
"""
import argparse
import inspect
import random
from pathlib import Path
from types import SimpleNamespace

import pytest

from plugins.macro_snapshots import M2_M6_DEFAULT_FIN_FEATURES, oof_backtest
from scripts import momentum_gate as G
from scripts import prereg

ROOT = Path(__file__).resolve().parent.parent
PREREG_TEXT = (ROOT / G.MACRO_DEMEAN_PREREG).read_text(encoding="utf-8")
FROZEN = prereg.recorded_sha(PREREG_TEXT)
BASE, CONTROL, CANDIDATE = "macro_raw", "fin_raw", "fin_demean"


class TestConditions:
    def test_three_conditions_and_nothing_else_moves(self):
        conds = G.build_conditions(macro_demean=True)
        assert list(conds) == [BASE, CONTROL, CANDIDATE]
        assert conds[BASE] == G.Cond(False, G.MOM_WINDOW)                 # M-6 の本番の構成
        assert conds[CONTROL] == conds[BASE]._replace(use_macro=False)
        assert conds[CANDIDATE] == conds[CONTROL]._replace(demean_target=True)
        assert len({G.panel_cond(c) for c in conds.values()}) == 3        # パネルは条件ごとに作る

    def test_the_production_configuration_is_the_denominator(self):
        assert G.base_of(G.build_conditions(macro_demean=True)) == BASE == G.MACRO_DEMEAN_BASE_COND

    def test_names_do_not_collide_with_the_other_modes(self):
        """分母は名前で引く（`base_of`）。他のモードの分母と同じ名前を使うと、黙って別の条件が分母になる。"""
        others = {*G.MACRO_CONDS, *G.DEMEAN_CONDS, *G.SIZE_NEUTRAL_CONDS, *G.FIN_NAN_CONDS, *G.VALUE_ASOF_CONDS}
        assert not others & set(G.MACRO_DEMEAN_CONDS)

    @pytest.mark.parametrize("models", [["risk_return"], ["xgb_m2"], ["elasticnet", "xgb_m2"]])
    def test_only_m6_is_measured(self, models):
        G.build_conditions(macro_demean=True, models=["elasticnet"])
        with pytest.raises(ValueError, match="M-6"):
            G.build_conditions(macro_demean=True, models=models)

    def test_stops_when_production_m6_no_longer_uses_macro(self, monkeypatch):
        monkeypatch.setattr(G, "production_use_macro", lambda models: False)
        with pytest.raises(ValueError, match="本番がマクロ無し"):
            G.build_conditions(macro_demean=True)

    def test_production_m6_uses_macro_today(self):
        assert G.production_use_macro(G.MACRO_DEMEAN_MODELS) is True


class TestReach:
    MACRO = ["usdjpy", "vix"]
    FIN = ["roe", "per"]

    def _feats(self, **kw):
        return {BASE: self.FIN + self.MACRO, CONTROL: list(self.FIN), CANDIDATE: list(self.FIN), **kw}

    def test_healthy(self):
        assert G.macro_demean_reach_problems(self._feats(), self.MACRO) == []

    @pytest.mark.parametrize("kw, word", [
        ({CONTROL: ["roe", "per", "vix"]}, CONTROL),          # マクロ列が残っている
        ({CANDIDATE: ["roe"]}, CANDIDATE),                    # 財務の列まで減っている
        ({CANDIDATE: ["per", "roe"]}, CANDIDATE),             # 列の並びが違う
        ({BASE: ["roe", "per", "usdjpy"]}, BASE),             # 分母にマクロ列が足りない
    ])
    def test_each_mismatch_is_named(self, kw, word):
        problems = G.macro_demean_reach_problems(self._feats(**kw), self.MACRO)
        assert problems and any(p.startswith(word) for p in problems)

    def test_an_empty_macro_list_is_a_problem(self):
        assert G.macro_demean_reach_problems(self._feats(), [])

    def test_the_target_check_covers_both_raw_sides(self):
        """候補だけ月平均 0・残りは 0 でない。どちらが崩れても CV の前に分かる。"""
        conds = G.build_conditions(macro_demean=True)
        ok = {f"{BASE}|gbdt": 0.2, f"{CONTROL}|gbdt": 0.2, f"{CANDIDATE}|gbdt": 0.0}
        assert G.demean_reach_problems(ok, conds) == []
        assert G.demean_reach_problems({**ok, f"{CANDIDATE}|gbdt": 0.2}, conds)
        assert G.demean_reach_problems({**ok, f"{CONTROL}|gbdt": 0.0}, conds)

    def test_build_drops_only_macro_and_demeans_only_the_candidate(self, monkeypatch):
        seen = []

        def fake_build(prices, fins, companies, cache, fin_features, macro_names, *a, **kw):
            seen.append((list(fin_features), list(macro_names)))
            return {"2024-01": [([1.0], 0.1), ([2.0], 0.5)]}, {}, {}, fin_features + macro_names, {"2024-01": ["A", "B"]}

        monkeypatch.setattr(G, "build_snapshots", fake_build)
        monkeypatch.setattr(G, "_thin", lambda s, m, i, stride: (s, m, i))
        targets = {}
        for name, c in G.build_conditions(macro_demean=True).items():
            s, *_ = G._build("gbdt", SimpleNamespace(stride=1), {}, {}, {}, {}, c.use_momentum, c.momentum_window,
                             c.use_macro, c.build_interactions, c.max_features, c.demean_target)
            targets[name] = [tgt for _row, tgt in s["2024-01"]]
        fins, macros = zip(*seen)
        assert fins[0] == fins[1] == fins[2] and set(fins[0]) == set(M2_M6_DEFAULT_FIN_FEATURES)
        assert macros[0] == G.macro_names_for("gbdt") and macros[1] == macros[2] == []
        assert targets[BASE] == targets[CONTROL] == [0.1, 0.5]
        assert targets[CANDIDATE] == pytest.approx([-0.2, 0.2])

    def test_main_wires_the_flag_the_checks_and_the_decision(self):
        """渡し忘れても例外は出ない（別のモードの条件で回り、数値はもっともらしく出る）。"""
        src = inspect.getsource(G.main)
        assert src.count("macro_demean=args.macro_demean") == 2           # build_conditions / mode_of
        assert 'mode in ("demean_target", "macro_demean")' in src
        assert "macro_demean_reach_problems(feats_by_cond, macro_names_for(" in src
        assert "default_models = MACRO_DEMEAN_MODELS" in src


class TestBetweenMonthShare:
    @staticmethod
    def _panel(shift, n=60):
        rng = random.Random(0)
        return {f"2024-{m:02d}": [([shift * m + rng.gauss(0, 1), rng.gauss(0, 1), 3.0, float("nan")], 0.0)
                                  for _ in range(n)] for m in range(1, 13)}

    def test_separates_a_moving_column_from_a_still_one(self):
        share = G.between_month_share(self._panel(shift=5.0), ["moving", "still", "constant", "blank"])
        assert share["moving"] > 0.9
        assert 0.0 <= share["still"] < 0.05
        assert share["constant"] is None and share["blank"] is None

    def test_a_single_outlier_does_not_hide_the_movement(self):
        """学習と同じく外れ値を丸めてから測る。丸めないと 1 社の外れ値が割合を 0 近くへ下げる。"""
        panel = self._panel(shift=5.0)
        panel["2024-01"][0] = ([1e6, 0.0, 3.0, float("nan")], 0.0)
        assert G.between_month_share(panel, ["moving", "still", "constant", "blank"])["moving"] > 0.9

    def test_empty_panel(self):
        assert G.between_month_share({"2024-01": []}, ["a"]) == {"a": None}


class TestMonthlyShiftDoesNotMoveTheMeasures:
    """答えから月平均を引いても、判定と参考に使う量は変わらない（変わるなら候補だけ別の物差しで測ることになる）。"""

    def test_rank_ic_short_side_and_top_k(self):
        rng = random.Random(1)
        raw = {f"2024-{m:02d}": [(y := rng.gauss(0, 1), 0.3 * y + rng.gauss(0, 1) + m) for _ in range(40)]
               for m in (1, 4, 7, 10)}
        shifted = {ym: [(p, t - sum(x[1] for x in pairs) / len(pairs)) for p, t in pairs] for ym, pairs in raw.items()}
        a, b = oof_backtest(raw, n_quantiles=5), oof_backtest(shifted, n_quantiles=5)
        for _metric, key in G.METRICS:
            assert a[key] == pytest.approx(b[key], abs=1e-5)
        k = str(G.OPERATIONAL_TOP_K)
        assert a["top_k_excess_return_by_period"][k] == pytest.approx(b["top_k_excess_return_by_period"][k], abs=1e-5)


# ── 判定（事前登録 §4）──────────────────────────────────────────────────────
PERIODS = [f"20{y}-{m:02d}" for y in range(21, 26) for m in (1, 4, 7, 10)]
NOISE = [0.004, -0.003, 0.001, -0.002, 0.003, -0.004, 0.002, -0.001]


def _bt(ic=0.0, short=0.0, n=19):
    """rank-IC と売り側spread の差が平均 `ic` / `short` になる系列（期ごとの小さな揺れ付き）。"""
    return {"rank_ic_by_period": {p: ic + NOISE[i % 8] for i, p in enumerate(PERIODS[:n])},
            "short_side_spread_by_period": {p: short + NOISE[(i + 3) % 8] for i, p in enumerate(PERIODS[:n])}}


def _decide(control, candidate, n=19, flat=None):
    zero = {"rank_ic_by_period": {p: 0.0 for p in PERIODS[:n]},
            "short_side_spread_by_period": {p: 0.0 for p in PERIODS[:n]}}
    return G.macro_demean_decision({f"{BASE}|elasticnet": zero, f"{CONTROL}|elasticnet": control,
                                    f"{CANDIDATE}|elasticnet": candidate},
                                   {f"{c}|elasticnet": (flat or {}).get(c, []) for c in G.MACRO_DEMEAN_CONDS})


def _without(bt, periods):
    """その期の値が抜けた系列（予測が全社で同じ期を `oof_backtest` が外した形）。"""
    return {k: {p: v for p, v in by.items() if p not in periods} for k, by in bt.items()}


class TestDecision:
    DROPPED = _bt(ic=-0.04, short=-0.02)          # 2026-10-06 の実測に近い落ち方

    @pytest.mark.parametrize("candidate, want", [
        (_bt(), "candidate"),                     # 分母とほぼ同じ＝置き換えられた
        (_bt(ic=0.05, short=0.05), "candidate"),
        (_bt(ic=-0.04), "keep"),                  # 対照と同じだけ落ちた
        (_bt(short=-0.05), "keep"),               # 売り側の悪化
    ])
    def test_rule_when_the_control_dropped(self, candidate, want):
        got = _decide(self.DROPPED, candidate)
        assert got["decision"] == want and got["control_dropped"] is True

    @pytest.mark.parametrize("candidate", [_bt(), _bt(ic=0.05), _bt(ic=-0.05)])
    def test_cannot_judge_when_the_control_did_not_drop(self, candidate):
        """マクロを外しても落ちないなら、月平均を引いて同じでも「置き換えた」とは言えない。"""
        got = _decide(_bt(ic=-0.005), candidate)
        assert got["decision"] == "undecidable" and got["control_dropped"] is False

    def test_a_large_mean_drop_is_enough_without_significance(self):
        noisy = _bt()
        noisy["rank_ic_by_period"] = {p: (-0.30 if i < 5 else 0.085) for i, p in enumerate(PERIODS[:19])}
        got = _decide(self.DROPPED, noisy)
        sig = got["tests"][f"{CANDIDATE}|rank_ic"]
        assert sig["significant"] is False and sig["mean"] < G.MACRO_DEMEAN_MIN_IC_DIFF
        assert got["decision"] == "keep" and got["worse"] == [f"{CANDIDATE}|rank_ic: mean below -0.01"]

    def test_short_side_mean_has_no_floor(self):
        noisy = _bt()
        noisy["short_side_spread_by_period"] = {p: (-0.30 if i < 5 else 0.085) for i, p in enumerate(PERIODS[:19])}
        assert _decide(self.DROPPED, noisy)["decision"] == "candidate"

    def test_a_small_consistent_drop_is_kept_out_by_the_significance_rule(self):
        """0.01 以内でも、どの期でも同じだけ悪ければ有意な悪化として今のままにする。"""
        got = _decide(self.DROPPED, _bt(ic=-0.008))
        assert got["tests"][f"{CANDIDATE}|rank_ic"]["significant"] is True
        assert got["decision"] == "keep"

    def test_too_few_periods_is_not_no_difference(self):
        got = _decide(_bt(ic=-0.04, n=14), _bt(n=14), n=14)
        assert got["decision"] == "undecidable" and got["control_dropped"] is None
        assert len(got["undecidable_tests"]) == 3

    def test_periods_without_a_ranking_count_as_zero(self):
        """順位を付けられなかった期を外すと、候補の失敗が消えて分母と同じに見える。0 として数えると残る。"""
        early = PERIODS[:11]
        base = _bt(ic=0.15, short=0.07)
        results = {f"{BASE}|elasticnet": base, f"{CONTROL}|elasticnet": _without(base, early),
                   f"{CANDIDATE}|elasticnet": _without(base, early)}
        flat = {f"{BASE}|elasticnet": [], f"{CONTROL}|elasticnet": early, f"{CANDIDATE}|elasticnet": early}
        got = G.macro_demean_decision(results, flat)
        sig = got["tests"][f"{CANDIDATE}|rank_ic"]
        assert sig["n_common"] == 19 and sig["mean"] == pytest.approx(-0.15 * 11 / 19, abs=2e-3)
        assert got["decision"] == "keep" and got["flat_periods"][CANDIDATE] == early
        dropped = G.macro_demean_decision(results, {k: [] for k in flat})        # 外した場合は 8 期しか残らない
        assert dropped["decision"] == "undecidable"

    def test_zero_replaces_a_value_that_rounding_left_behind(self):
        """中立化の後の丸めの差で順位が付いてしまっても、中立化の前に同じ値だった期は 0 にする。"""
        noisy = _bt()
        noisy["rank_ic_by_period"][PERIODS[0]] = 0.9
        got = _decide(self.DROPPED, noisy, flat={CANDIDATE: [PERIODS[0]]})
        plain = _decide(self.DROPPED, _bt(), flat={CANDIDATE: [PERIODS[0]]})
        assert got["tests"][f"{CANDIDATE}|rank_ic"] == plain["tests"][f"{CANDIDATE}|rank_ic"]

    def test_a_period_both_sides_cannot_rank_is_a_zero_difference(self):
        got = _decide(self.DROPPED, _bt(), flat={BASE: [PERIODS[0]], CONTROL: [PERIODS[0]], CANDIDATE: [PERIODS[0]]})
        assert got["tests"][f"{CANDIDATE}|rank_ic"]["n_common"] == 19

    def test_recovery_is_candidate_minus_control_and_only_a_reference(self):
        got = _decide(self.DROPPED, _bt())
        assert got["recovery"]["rank_ic"]["mean"] == pytest.approx(0.04, abs=1e-3)
        assert "recovery" not in " ".join(got["tests"])


class TestFlatPredictionPeriods:
    def test_only_periods_with_a_single_prediction_value(self):
        resid = {"2021-05": [(0.1, 0.0), (0.1, 0.5)], "2021-02": [(0.1, 0.0), (0.1, 0.2)],
                 "2021-08": [(0.1, 0.0), (0.2, 0.5)], "2021-11": []}
        assert G.flat_prediction_periods(resid) == ["2021-02", "2021-05"]

    def test_the_backtest_drops_exactly_those_periods(self):
        """`oof_backtest` の期別系列から抜ける期と一致する（0 を入れるのは抜けた期だけ）。"""
        rng = random.Random(2)
        resid = {f"2021-{m:02d}": [(0.1 if m < 6 else rng.gauss(0, 1), rng.gauss(0, 1)) for _ in range(40)]
                 for m in (2, 5, 8, 11)}
        bt = oof_backtest(resid, n_quantiles=5)
        for _metric, key in G.METRICS:
            assert set(resid) - set(bt[key]) == set(G.flat_prediction_periods(resid)) == {"2021-02", "2021-05"}

    def test_main_looks_before_the_size_neutralization(self):
        src = inspect.getsource(G.main)
        at = src.index("flat_prediction_periods(part[0])")
        assert at < src.index("neutralize_size_by_ym(part[0], part[1], prod_logcap[cond])", at)
        assert "macro_demean_decision(common_results, flat_periods)" in src


class TestPrereg:
    @pytest.fixture(autouse=True)
    def _repo_root(self, monkeypatch):
        monkeypatch.chdir(ROOT)
        monkeypatch.setattr(prereg, "_head_sha", lambda: "a" * 40)

    @staticmethod
    def _args(**kw):
        return argparse.Namespace(**{**dict(inner_cv_score=False, value_asof=False, macro_demean=True, fin_rows_fallback=False,
                                            macro_drop=False,
                                            prereg=G.MACRO_DEMEAN_PREREG, prereg_sha=FROZEN), **kw})

    def test_matching_document_returns_the_stamp(self):
        assert G.prereg_stamp_for(self._args())["prereg_sha256"] == FROZEN == prereg.body_sha256(PREREG_TEXT)

    @pytest.mark.parametrize("kw", [
        dict(prereg=None), dict(prereg_sha=None), dict(prereg_sha="0" * 64),
        dict(prereg=G.VALUE_ASOF_PREREG,
             prereg_sha=prereg.recorded_sha((ROOT / G.VALUE_ASOF_PREREG).read_text(encoding="utf-8"))),
    ])
    def test_anything_else_stops_with_exit_2(self, kw, capsys):
        with pytest.raises(SystemExit) as e:
            G.prereg_stamp_for(self._args(**kw))
        assert e.value.code == prereg.EXIT_MISMATCH
        assert "[prereg] NG" in capsys.readouterr().err

    def test_the_numbers_and_names_in_the_document_match_the_code(self):
        body, _ = prereg.split_document(PREREG_TEXT)
        assert body.count("−0.01 を下回") == 2 and G.MACRO_DEMEAN_MIN_IC_DIFF == -0.01
        assert "両側 5%" in body and G.MACRO_DEMEAN_ALPHA == 0.05
        assert "予測が全社で同じ期は 0 として数える" in body
        for cond in G.MACRO_DEMEAN_CONDS:
            assert f"`{cond}`" in body
        for decision in ("candidate", "keep", "undecidable"):
            assert f"`{decision}`" in body
