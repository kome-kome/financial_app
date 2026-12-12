"""割安の指標を各月末の株価で作り直すモード（`--value-asof`・#1420）。

過去の行の E/P・PBR・配当利回り・ネットキャッシュ比率は決算期末の株価で計算した値で、今日の予想だけが最新の株価を
使う。学習パネルの 4 列を各月末の終値で作り直したら悪くなるかを、事前登録（`docs/prereg/value-asof.md`）の規則で測る。
危ないのは**もっともらしい別の値で測る**形:
  - 分割の補正を 2 回掛ける・掛け忘れる（株価の水準は合って見える）
  - まだ公表されていない決算や、その月より後の終値を使う（成績が良く見える）
  - 行・並び・目的変数まで動き、株価の日付以外の差が混ざる
  - 作り直しが届かず、両条件が同じパネルになる（「差なし」だけが残る）
"""
import argparse
import inspect
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from database import FinancialMetric
from plugins.macro_snapshots import (
    M2_M6_DEFAULT_FIN_FEATURES, VALUE_ASOF_FEATURES, ValueSource, build_snapshots, load_value_sources,
    reprice_value_features, value_features_at,
)
from scripts import momentum_gate as G
from scripts import prereg

ROOT = Path(__file__).resolve().parent.parent
PREREG_TEXT = (ROOT / G.VALUE_ASOF_PREREG).read_text(encoding="utf-8")
FROZEN = prereg.recorded_sha(PREREG_TEXT)

# 期末の後に 1:2 の分割があった社。週次の終値は遡って半分（500 円）、1株の材料と株数は提出当時の基準のまま。
# PBR は収集と同じく小数 2 桁へ丸めた後で補正するので、割り切れる値を使う。
SPLIT = ValueSource(pl_eps=100.0, bs_bps=400.0, issued_shares=1000.0, bs_total_equity=4e5, dps=20.0,
                    net_cash=2e5, split_factor=2.0, split_shares_lag=1.0, split_dps_lag=1.0)


class TestValueFeaturesAt:
    def test_split_is_corrected_exactly_once(self):
        """分割の前の基準なら株価は 1,000 円: E/P 10%・PBR 2.5 倍・配当利回り 2%・時価総額 100 万円。"""
        got = value_features_at(SPLIT, 500.0)
        assert got == pytest.approx({"per": 0.1, "pbr": 2.5, "div_yield": 2.0, "nc_ratio": 0.2})

    def test_moves_with_the_price(self):
        a, b = value_features_at(SPLIT, 500.0), value_features_at(SPLIT, 1000.0)
        assert b["pbr"] == pytest.approx(a["pbr"] * 2)
        assert b["per"] == pytest.approx(a["per"] / 2)
        assert b["div_yield"] == pytest.approx(a["div_yield"] / 2)
        assert b["nc_ratio"] == pytest.approx(a["nc_ratio"] / 2)

    def test_basis_lags_hit_only_their_own_columns(self):
        """期末後分割の年の遅れ（#753）は、株数の遅れが時価総額（→ nc_ratio）、配当の遅れが配当利回りにだけ効く。"""
        base = value_features_at(SPLIT, 500.0)
        lag = value_features_at(SPLIT._replace(split_shares_lag=2.0, split_dps_lag=4.0), 500.0)
        assert (lag["per"], lag["pbr"]) == (base["per"], base["pbr"])
        assert lag["nc_ratio"] == pytest.approx(base["nc_ratio"] / 2)
        assert lag["div_yield"] == pytest.approx(base["div_yield"] / 4)

    def test_missing_factor_means_no_correction(self):
        none = SPLIT._replace(split_factor=None, split_shares_lag=None, split_dps_lag=None)
        assert value_features_at(none, 500.0) == value_features_at(none._replace(split_factor=1.0), 500.0)

    def test_loss_making_company_keeps_a_negative_earnings_yield(self):
        assert value_features_at(SPLIT._replace(pl_eps=-50.0), 500.0)["per"] == pytest.approx(-0.05)

    def test_uncomputable_columns_are_left_out(self):
        got = value_features_at(SPLIT._replace(dps=0.0, bs_bps=None, issued_shares=None), 500.0)
        assert set(got) == {"per"}                       # 無配・株数なし・1株純資産なし
        assert "div_yield" not in value_features_at(SPLIT._replace(dps=None), 500.0)

    def test_shares_fall_back_to_equity_over_bps_as_the_collector_does(self):
        assert value_features_at(SPLIT._replace(issued_shares=None), 500.0)["nc_ratio"] == pytest.approx(0.2)

    def test_the_covered_columns_are_price_based_features_of_both_models(self):
        assert set(VALUE_ASOF_FEATURES) <= set(M2_M6_DEFAULT_FIN_FEATURES)


# ── パネル ───────────────────────────────────────────────────────────────
def _px(trade_date, close):
    return SimpleNamespace(trade_date=trade_date, close_last=close)


def _fin(period_end):
    return SimpleNamespace(period_end=period_end)


FEATS = ["roe", "per", "pbr", "div_yield", "nc_ratio"]
FY23, FY24 = date(2023, 3, 31), date(2024, 3, 31)
# 2024-04 の月末（4/26）は FY24 の期末 + 45 日（5/15）より前＝まだ FY23 しか使えない。5 月末からは FY24。
PRICES = {"E1": [_px("2024-04-19", 900.0), _px("2024-04-26", 1000.0), _px("2024-05-24", 1500.0),
                 _px("2024-05-31", 2000.0), _px("2024-06-07", 9999.0)],
          "E2": [_px("2024-04-26", 50.0), _px("2024-05-31", 100.0), _px("2024-06-07", 1.0)]}
FINS = {"E1": [_fin(FY23), _fin(FY24)], "E2": [_fin(FY23)]}
PLAIN = ValueSource(pl_eps=100.0, bs_bps=500.0, issued_shares=1000.0, bs_total_equity=5e5, dps=10.0,
                    net_cash=1e5, split_factor=1.0, split_shares_lag=1.0, split_dps_lag=1.0)
SOURCES = {("E1", "2023-03-31"): PLAIN, ("E1", "2024-03-31"): PLAIN._replace(pl_eps=200.0),
           ("E2", "2023-03-31"): PLAIN._replace(dps=None)}
IDS = {"2024-04": ["E1", "E2"], "2024-05": ["E1", "E2"]}


def _panel():
    return {ym: [([0.08, 0.05, 1.0, 3.0, 0.5], 0.11), ([0.02, 0.04, 2.0, 0.0, 0.4], -0.07)] for ym in IDS}


def _reprice(samples=None, sources=SOURCES, feats=FEATS):
    return reprice_value_features(samples or _panel(), IDS, feats, FINS, PRICES, sources)


class TestRepricePanel:
    def test_uses_the_month_end_close_and_only_the_published_annual_row(self):
        out, _ = _reprice()
        # 4 月末: 終値 1,000 円 × 前の期（EPS 100）。FY24 はまだ公表されていない
        assert out["2024-04"][0][0] == pytest.approx([0.08, 0.1, 2.0, 1.0, 0.1])
        # 5 月末: 終値 2,000 円 × FY24（EPS 200）。6 月の 9,999 円は見ない
        assert out["2024-05"][0][0] == pytest.approx([0.08, 0.1, 4.0, 0.5, 0.05])

    def test_rows_order_and_targets_do_not_move(self):
        out, _ = _reprice()
        assert list(out) == list(IDS)
        assert [[t for _r, t in pairs] for pairs in out.values()] == [[0.11, -0.07]] * 2
        assert all(r[0] == s[0] for ym in IDS for (r, _), (s, _) in zip(out[ym], _panel()[ym]))   # 他の特徴量

    def test_input_panel_is_not_modified(self):
        panel = _panel()
        _reprice(panel)
        assert panel == _panel()

    def test_values_that_cannot_be_rebuilt_stay_and_are_counted(self):
        """無配の社の配当利回りは 0（`FIN_FILL`）のまま。"""
        out, stats = _reprice()
        assert out["2024-04"][1][0][3] == 0.0
        assert stats["div_yield"] == {"repriced": 2, "kept": 2}
        assert stats["per"] == {"repriced": 4, "kept": 0}

    def test_company_without_sources_is_left_alone(self):
        out, stats = _reprice(sources={k: v for k, v in SOURCES.items() if k[0] == "E1"})
        assert out["2024-05"][1] == _panel()["2024-05"][1]
        assert stats["pbr"] == {"repriced": 2, "kept": 2}

    def test_blank_values_are_not_filled(self):
        """空欄（NaN）を埋めると、値の作り方ではなく空欄の形が両条件で違ってしまう。"""
        panel = _panel()
        panel["2024-04"][0][0][2] = float("nan")
        out, _ = _reprice(panel)
        assert out["2024-04"][0][0][2] != out["2024-04"][0][0][2]

    def test_only_listed_features_are_touched(self):
        out, stats = _reprice({ym: [([0.08], 0.1), ([0.02], 0.2)] for ym in IDS}, feats=["roe"])
        assert stats == {} and out["2024-04"][0] == ([0.08], 0.1)

    def test_period_end_price_reproduces_the_stored_values(self):
        """#1420 の検証条件: 決算期末の株価で作り直すと、保存済みの値（収集の式 × 分割補正）と一致する。"""
        from collector_prices import _compute_market_values
        from corporate_actions import view_basis

        close = 640.0
        raw = _compute_market_values(close, SPLIT.pl_eps, SPLIT.bs_bps, SPLIT.issued_shares,
                                     SPLIT.bs_total_equity, SPLIT.dps)
        got = value_features_at(SPLIT, close)
        assert got["pbr"] == view_basis(SPLIT, "pbr", raw["pbr"])
        assert got["div_yield"] == view_basis(SPLIT, "div_yield", raw["div_yield"])
        assert got["per"] == pytest.approx(1 / view_basis(SPLIT, "per", raw["per"]), abs=1e-9)
        assert got["nc_ratio"] == pytest.approx(
            SPLIT.net_cash / (view_basis(SPLIT, "market_cap", raw["market_cap"]) * 1e6))

    def test_month_end_matches_the_panel_builder(self):
        """`build_snapshots` が作った行の月・社をそのまま読める（月末の足と決算の行の選び方が同じ）。"""
        from datetime import timedelta

        start = date(2022, 1, 7)
        days = [(start + timedelta(weeks=w)).isoformat() for w in range(90)]
        prices = {"E1": [SimpleNamespace(trade_date=d, close_last=100.0 + i, volume_sum=1.0, turnover_sum=1.0)
                         for i, d in enumerate(days)]}
        fin = SimpleNamespace(period_end=date(2021, 3, 31), per=0.5, pbr=9.9, industry="x", sec_code="1",
                              company_name="c", bs_total_assets=1.0)
        s, _m, _c, feats, ids = build_snapshots(prices, {"E1": [fin]}, {}, {}, ["per", "pbr"], [], False, 12,
                                                0.0, build_interactions=False, return_stock_ids=True)
        out, stats = reprice_value_features(s, ids, feats, {"E1": [fin]}, prices,
                                            {("E1", "2021-03-31"): PLAIN})
        assert sum(map(len, s.values())) > 5 and stats["pbr"]["kept"] == 0
        closes = {d[:7]: 100.0 + i for i, d in enumerate(days)}          # 同じ月は後の足が残る＝月末
        for ym, pairs in out.items():
            assert pairs[0][0][feats.index("pbr")] == pytest.approx(closes[ym] / 500.0, abs=0.006)


def test_sources_come_from_the_view_rows(db):
    db.add(FinancialMetric(id=1, edinet_code="E1", year=2023, period_end=FY23, pl_eps=1.0, bs_bps=2.0,
                           issued_shares=3.0, bs_total_equity=4.0, dps=5.0, net_cash=6.0, split_factor=7.0,
                           split_shares_lag=8.0, split_dps_lag=9.0))
    db.commit()
    assert load_value_sources(db) == {("E1", "2023-03-31"): ValueSource(*[float(i) for i in range(1, 10)])}


# ── 条件・配線 ────────────────────────────────────────────────────────────
class TestMode:
    def test_only_the_price_date_differs(self):
        conds = G.build_conditions(value_asof=True)
        assert list(conds) == ["fixed", "asof"]
        assert conds["fixed"] == G.Cond(False, G.MOM_WINDOW)              # 本番の構成
        assert conds["asof"] == conds["fixed"]._replace(value_asof=True)
        assert G.base_of(conds) == "fixed"
        assert len({G.panel_cond(c) for c in conds.values()}) == 2        # パネルは別々に作る

    def test_both_models_are_required(self):
        G.build_conditions(value_asof=True, models=["elasticnet", "xgb_m2"])
        for models in (["xgb_m2"], ["elasticnet"], ["xgb_m2", "elasticnet", "risk_return"]):
            with pytest.raises(ValueError, match="両方"):
                G.build_conditions(value_asof=True, models=models)

    def test_other_modes_do_not_rebuild(self):
        for kw in (dict(), dict(fin_fill=True), dict(earnings_yield=True), dict(inner_cv_purge=True)):
            assert not any(c.value_asof for c in G.build_conditions(**kw).values())

    def test_build_applies_it_to_gbdt_only(self, monkeypatch):
        calls = []
        monkeypatch.setattr(G, "build_snapshots", lambda *a, **kw: (_panel(), {}, {}, FEATS, IDS))
        monkeypatch.setattr(G, "_thin", lambda s, m, i, stride: (s, m, i))
        monkeypatch.setattr(G, "_select_bic", lambda s, feats, n: (s, feats))
        monkeypatch.setattr(G, "macro_names_for", lambda kind: [])
        real = G.reprice_value_features
        monkeypatch.setattr(G, "reprice_value_features", lambda *a: calls.append(1) or real(*a))
        args = SimpleNamespace(stride=1)

        def build(kind, **kw):
            return G._build(kind, args, PRICES, FINS, {}, {}, False, G.MOM_WINDOW, **kw)

        fixed, asof = build("gbdt"), build("gbdt", value_sources=SOURCES)
        assert calls == [1]
        assert fixed[0] == _panel()
        assert G.count_changed_rows(fixed, asof) == 4
        build("m1", value_sources=SOURCES)
        assert calls == [1]

    def test_main_passes_the_flag_and_checks_the_reach(self):
        """渡し忘れても例外は出ない（両条件が同じパネルになり「差なし」だけが残る）。"""
        src = inspect.getsource(G.main)
        assert src.count("value_asof=args.value_asof") == 2               # build_conditions / mode_of
        assert "value_sources=value_sources if c.value_asof else None" in src
        assert "割安の指標を作り直しても特徴量が1行も変わっていません" in src
        assert "value_asof_decision(common_results, models)" in src


# ── 判定（事前登録 §4）──────────────────────────────────────────────────────
PERIODS = [f"20{y}-{m:02d}" for y in range(21, 26) for m in (1, 4, 7, 10)]
NOISE = [0.004, -0.003, 0.001, -0.002, 0.003, -0.004, 0.002, -0.001]


def _bt(ic=0.0, short=0.0, n=19):
    """rank-IC と売り側spread の差が平均 `ic` / `short` になる系列（期ごとの小さな揺れ付き）。"""
    return {"rank_ic_by_period": {p: ic + NOISE[i % 8] for i, p in enumerate(PERIODS[:n])},
            "short_side_spread_by_period": {p: short + NOISE[(i + 3) % 8] for i, p in enumerate(PERIODS[:n])}}


def _results(m2, m6, n=19):
    zero = {"rank_ic_by_period": {p: 0.0 for p in PERIODS[:n]},
            "short_side_spread_by_period": {p: 0.0 for p in PERIODS[:n]}}
    return {"fixed|xgb_m2": zero, "fixed|elasticnet": zero, "asof|xgb_m2": m2, "asof|elasticnet": m6}


class TestDecision:
    @pytest.mark.parametrize("m2, m6, want", [
        (_bt(), _bt(), "adopt"),                                   # ほぼ差なし＝採る
        (_bt(ic=0.05, short=0.05), _bt(ic=0.05), "adopt"),
        (_bt(ic=-0.05), _bt(ic=0.05), "keep"),                     # 片方だけの悪化でも据え置き
        (_bt(), _bt(short=-0.05), "keep"),                         # 売り側の悪化
    ])
    def test_rule(self, m2, m6, want):
        assert G.value_asof_decision(_results(m2, m6))["decision"] == want

    def test_a_large_mean_drop_is_enough_without_significance(self):
        """有意でなくても、rank-IC の差の平均が −0.01 を下回れば据え置き。"""
        noisy = _bt()
        noisy["rank_ic_by_period"] = {p: (-0.30 if i < 5 else 0.085) for i, p in enumerate(PERIODS[:19])}
        got = G.value_asof_decision(_results(_bt(), noisy))
        sig = got["tests"]["elasticnet|rank_ic"]
        assert sig["significant"] is False and sig["mean"] < G.VALUE_ASOF_MIN_IC_DIFF
        assert got["decision"] == "keep" and got["worse"] == ["elasticnet|rank_ic: mean below -0.01"]

    def test_short_side_mean_has_no_floor(self):
        """平均の下限は rank-IC だけ（事前登録 §4）。売り側は有意な悪化だけを見る。"""
        noisy = _bt()
        noisy["short_side_spread_by_period"] = {p: (-0.30 if i < 5 else 0.085)
                                                for i, p in enumerate(PERIODS[:19])}
        assert G.value_asof_decision(_results(_bt(), noisy))["decision"] == "adopt"

    def test_too_few_periods_is_not_no_difference(self):
        got = G.value_asof_decision(_results(_bt(n=14), _bt(n=14), n=14))
        assert got["decision"] == "undecidable" and len(got["undecidable_tests"]) == 4

    def test_a_found_deterioration_wins_over_a_missing_test(self):
        short = _bt(n=14)
        assert G.value_asof_decision(_results(_bt(ic=-0.05), short))["decision"] == "keep"


class TestPrereg:
    @pytest.fixture(autouse=True)
    def _repo_root(self, monkeypatch):
        monkeypatch.chdir(ROOT)
        monkeypatch.setattr(prereg, "_head_sha", lambda: "a" * 40)

    @staticmethod
    def _args(**kw):
        return argparse.Namespace(**{**dict(inner_cv_score=False, value_asof=True, macro_demean=False,
                                            prereg=G.VALUE_ASOF_PREREG,
                                            prereg_sha=FROZEN), **kw})

    def test_matching_document_returns_the_stamp(self):
        assert G.prereg_stamp_for(self._args())["prereg_sha256"] == FROZEN

    @pytest.mark.parametrize("kw", [
        dict(prereg=None), dict(prereg_sha=None), dict(prereg_sha="0" * 64),
        dict(prereg=G.INNER_CV_SCORE_PREREG,
             prereg_sha=prereg.recorded_sha((ROOT / G.INNER_CV_SCORE_PREREG).read_text(encoding="utf-8"))),
    ])
    def test_anything_else_stops_with_exit_2(self, kw, capsys):
        with pytest.raises(SystemExit) as e:
            G.prereg_stamp_for(self._args(**kw))
        assert e.value.code == prereg.EXIT_MISMATCH
        assert "[prereg] NG" in capsys.readouterr().err

    def test_the_numbers_in_the_document_match_the_code(self):
        body, _ = prereg.split_document(PREREG_TEXT)
        assert "−0.01 を下回る" in body and G.VALUE_ASOF_MIN_IC_DIFF == -0.01
        assert "両側 5%" in body and G.VALUE_ASOF_ALPHA == 0.05
