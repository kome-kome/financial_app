"""空欄のある TTM 行を通期の行へ戻すモード（`--fin-rows-fallback`・#1530・ADR-0051）。

`--fin-rows` の TTM 側は、TTM 行に空欄がある月にその社を行ごと落とす。このモードは空欄のある TTM 行を候補から除き、その月は
直前の通期の行を使う。危ないのは**例外が出ずに別のものを比べる**形:
  - 空欄のある TTM 行がまだ選ばれている（`--fin-rows` と同じものを測る）
  - 通期の行まで除く（1 年古い決算で測る）
  - 特徴量は通期の行・時価総額は除いたはずの TTM 行から来る（M-6 の規模の中立化だけが別の決算を見る）
  - 空欄を埋める前の財務で判定する（埋まるはずの TTM 行まで除く）
"""
import argparse
import inspect
import math
import random
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from model_stats import EWC_MIN_PERIODS
from plugins.macro_snapshots import build_snapshots, log_market_cap_by_ym
from scripts import momentum_gate as G
from scripts import prereg

ROOT = Path(__file__).resolve().parent.parent
PREREG_TEXT = (ROOT / G.TTM_FALLBACK_PREREG).read_text(encoding="utf-8")
FROZEN = prereg.recorded_sha(PREREG_TEXT)
BASE, COND = "annual", "ttm_fallback"


class TestConditions:
    def test_only_the_rows_differ_from_production(self):
        conds = G.build_conditions(fin_rows_fallback=True)
        assert list(conds) == [BASE, COND]
        assert conds[BASE] == G.Cond(False, G.MOM_WINDOW)                 # 本番の構成
        assert conds[COND] == conds[BASE]._replace(fin_rows="with_ttm", ttm_fallback=True)
        assert G.base_of(conds) == BASE
        assert len({G.fin_source_key(c, "gbdt") for c in conds.values()}) == 2      # 財務の写しは条件ごとに別

    def test_the_existing_fin_rows_mode_is_unchanged(self):
        """`--fin-rows` は空欄のある TTM 行も足したまま（過去の計測と同じ条件・同じファイル）。"""
        conds = G.build_conditions(fin_rows=True)
        assert {name: (c.fin_rows, c.ttm_fallback) for name, c in conds.items()} == {
            "annual": ("annual", False), "with_ttm": ("with_ttm", False)}
        assert G.MODE_SUFFIX["fin_rows"] == "_fin_rows"
        assert G.MODE_SUFFIX["fin_rows_fallback"] == "_fin_rows_fallback"

    @pytest.mark.parametrize("models", [["xgb_m2"], ["elasticnet"], ["risk_return"],
                                        ["xgb_m2", "elasticnet", "risk_return"]])
    def test_both_models_are_required(self, models):
        G.build_conditions(fin_rows_fallback=True, models=["elasticnet", "xgb_m2"])
        with pytest.raises(ValueError, match="必ず両方測る"):
            G.build_conditions(fin_rows_fallback=True, models=models)

    def test_alpha_is_the_four_test_correction_of_adr_0051(self):
        conds = G.build_conditions(fin_rows_fallback=True)
        assert G.TTM_FALLBACK_ALPHA == pytest.approx(G.bonferroni_alpha(len(G.TTM_FALLBACK_MODELS), len(conds)))


# ── 行の選び方（本物の断面と時価総額の関数へ通す）────────────────────────────
DAYS = [(date(2022, 1, 7) + timedelta(weeks=w)).isoformat() for w in range(90)]      # 断面ができる月は 2022-02 〜 2022-08
FEATS = ["roe", "per"]


def _fin(period_end, roe, per=0.05):
    return SimpleNamespace(period_end=period_end, roe=roe, per=per, industry="x", sec_code="1", company_name="c",
                           bs_total_assets=1.0)


# 期末 + 45 日から使える。E1 は 3 月決算で TTM 行がそろっている。E2 は 12 月決算で TTM 行の roe が空欄（2022-08-14 から選ばれる＝2022-08 の断面）。
# E3 は通期の行の roe が空欄で、TTM 行だけがそろっている。
ANNUAL = {"E1": [_fin(date(2021, 3, 31), 0.01), _fin(date(2022, 3, 31), 0.03)],
          "E2": [_fin(date(2020, 12, 31), 0.11), _fin(date(2021, 12, 31), 0.12)],
          "E3": [_fin(date(2021, 3, 31), None), _fin(date(2022, 3, 31), None)]}
TTM = {"E1": _fin(date(2021, 9, 30), 0.02), "E2": _fin(date(2022, 6, 30), None), "E3": _fin(date(2021, 9, 30), 0.22)}
WITH_TTM = {ec: sorted([*rows, TTM[ec]], key=lambda r: r.period_end) for ec, rows in ANNUAL.items()}
# 時価総額は決算の行ごとに違う値にする＝どの行から来たかが分かる
CAPS = {(ec, r.period_end.isoformat()): 1e9 * (i + 1) * 10 ** n
        for n, (ec, rows) in enumerate(WITH_TTM.items()) for i, r in enumerate(rows)}


def _panel(fins):
    prices = {ec: [SimpleNamespace(trade_date=d, close_last=100.0 + i, volume_sum=1.0) for i, d in enumerate(DAYS)]
              for ec in fins}
    samples, meta, _current, feats, ids = build_snapshots(prices, fins, {}, {}, list(FEATS), [], False, 12, 0.0,
                                                          build_interactions=False, return_stock_ids=True)
    return samples, meta, ids, feats


def _roe(panel, ym, ec):
    """その月の断面にある社の roe。社が落ちていれば None。月そのものが無ければ KeyError（空振りで通さない）。"""
    samples, _meta, ids, feats = panel
    return samples[ym][ids[ym].index(ec)][0][feats.index("roe")] if ec in ids[ym] else None


class TestRowsReachThePanel:
    def _sides(self):
        kept, raw_kept, n = G.fall_back_to_annual(ANNUAL, WITH_TTM, WITH_TTM, FEATS)
        assert n == 1
        return _panel(ANNUAL), _panel(kept), raw_kept

    def test_incomplete_months_use_the_annual_row(self):
        _base, cond, _raw = self._sides()
        assert _roe(_panel(WITH_TTM), "2022-08", "E2") is None      # 除かないと、その月の E2 は行ごと落ちる
        assert _roe(cond, "2022-08", "E2") == 0.12                  # 直前の通期（2021-12 期）

    def test_complete_months_use_the_ttm_row(self):
        base, cond, _raw = self._sides()
        assert (_roe(base, "2022-04", "E1"), _roe(cond, "2022-04", "E1")) == (0.01, 0.02)
        assert (_roe(base, "2022-06", "E1"), _roe(cond, "2022-06", "E1")) == (0.03, 0.03)    # 新しい通期が出れば通期

    def test_no_annual_row_is_lost_and_complete_ttm_rows_can_add_companies(self):
        base, cond, _raw = self._sides()
        assert G.lost_base_rows(base, cond) == 0
        assert _roe(base, "2022-04", "E3") is None and _roe(cond, "2022-04", "E3") == 0.22
        assert G.count_changed_rows(base, cond) > 0

    def test_the_check_sees_a_loss_that_the_row_counts_hide(self):
        """空欄の TTM 行を除き忘れると E2 が落ちる。E3 が増えるので、行数の合計では減って見えない。"""
        base, leaked = _panel(ANNUAL), _panel(WITH_TTM)
        assert sum(map(len, leaked[2].values())) >= sum(map(len, base[2].values()))
        assert G.lost_base_rows(base, leaked) == 1                   # 2022-08 の E2

    def test_the_market_cap_comes_from_the_same_row_as_the_features(self):
        _base, cond, raw_kept = self._sides()
        cap = log_market_cap_by_ym(cond[2], raw_kept, CAPS)
        assert cap[("2022-08", "E2")] == pytest.approx(math.log(CAPS[("E2", "2021-12-31")]))
        assert cap[("2022-04", "E1")] == pytest.approx(math.log(CAPS[("E1", "2021-09-30")]))
        # 片方だけ除くと、特徴量は通期のまま時価総額だけが TTM の決算になる
        assert log_market_cap_by_ym(cond[2], WITH_TTM, CAPS)[("2022-08", "E2")] == pytest.approx(
            math.log(CAPS[("E2", "2022-06-30")]))


class TestFallBackToAnnual:
    def test_annual_rows_are_never_removed(self):
        kept, raw_kept, _n = G.fall_back_to_annual(ANNUAL, WITH_TTM, WITH_TTM, FEATS)
        for fins in (kept, raw_kept):
            assert all(r in fins[ec] for ec, rows in ANNUAL.items() for r in rows)      # E3 の空欄の通期も残る
        assert [r.period_end for r in kept["E1"]] == [date(2021, 3, 31), date(2021, 9, 30), date(2022, 3, 31)]

    def test_the_inputs_are_not_modified(self):
        before = {ec: list(rows) for ec, rows in WITH_TTM.items()}
        G.fall_back_to_annual(ANNUAL, WITH_TTM, WITH_TTM, FEATS)
        assert WITH_TTM == before

    def test_blanks_are_judged_after_filling(self):
        """埋める前の財務では空欄でも、0 埋めの後に値があれば TTM 行を使う。時価総額の側も同じ行を残す。"""
        filled = {**WITH_TTM, "E2": [*ANNUAL["E2"], _fin(date(2022, 6, 30), 0.0)]}
        kept, raw_kept, n = G.fall_back_to_annual(ANNUAL, filled, WITH_TTM, FEATS)
        assert n == 0 and len(kept["E2"]) == len(raw_kept["E2"]) == 3

    def test_only_the_model_features_count(self):
        assert G.incomplete_ttm_keys(ANNUAL, WITH_TTM, ["per"]) == set()
        assert G.incomplete_ttm_keys(ANNUAL, WITH_TTM, FEATS) == {("E2", "2022-06-30")}

    def test_date_and_text_period_ends_are_the_same_row(self):
        text = {ec: [SimpleNamespace(**{**vars(r), "period_end": r.period_end.isoformat()}) for r in rows]
                for ec, rows in ANNUAL.items()}
        assert G.incomplete_ttm_keys(text, WITH_TTM, FEATS) == {("E2", "2022-06-30")}


class TestMainWiring:
    SRC = inspect.getsource(G.main)

    def test_both_sources_are_replaced_before_anything_reads_them(self):
        call = "fin_srcs[ttm_key], fins[ttm_cond.fin_rows], n_dropped = fall_back_to_annual("
        assert self.SRC.count(call) == 1
        at = self.SRC.index(call)
        assert self.SRC.index("build_fin_sources(conds, kinds, fins") < at          # 埋めた後
        assert at < self.SRC.index("fin_src = fin_srcs[fin_source_key(c, kind)]")   # パネルの前
        assert at < self.SRC.index("fins[conds[cond].fin_rows]")                    # 時価総額の行選びの前

    def test_the_mode_shares_the_checks_of_the_fin_rows_mode(self):
        """TTM 行が 0 行・特徴量が 1 行も変わらない回は止める。財務は両側ともキャッシュせずに読む。"""
        assert G.TTM_MODES == ("fin_rows", "fin_rows_fallback")
        assert "use_cache=(mode not in TTM_MODES)" in self.SRC
        assert self.SRC.count("if mode in TTM_MODES:") == 3
        assert 'mode == "fin_rows"' not in self.SRC

    def test_a_lost_annual_row_stops_the_run(self):
        at = self.SRC.index("lost_base_rows(")
        assert "raise SystemExit" in self.SRC[at:at + 1200]
        assert "if args.stride == 1 else None" in self.SRC[at:at + 200]             # 間引くと社がずれるので照合しない


# ── 判定（事前登録 §4）───────────────────────────────────────────────────────
PERIODS = [f"{2021 + i // 4}-{(2, 5, 8, 11)[i % 4]:02d}" for i in range(20)]


def _bt(ic=0.0, short=0.0, n=20, seed=1):
    rng = random.Random(seed)
    return {"rank_ic_by_period": {p: ic + rng.gauss(0, 0.004) for p in PERIODS[:n]},
            "short_side_spread_by_period": {p: short + rng.gauss(0, 0.004) for p in PERIODS[:n]}}


ZERO = {"rank_ic_by_period": {p: 0.0 for p in PERIODS}, "short_side_spread_by_period": {p: 0.0 for p in PERIODS}}


def _decide(m2, m6, base=ZERO, flat=None):
    results = {f"{BASE}|xgb_m2": base, f"{BASE}|elasticnet": base, f"{COND}|xgb_m2": m2, f"{COND}|elasticnet": m6}
    return G.ttm_fallback_decision(results, {k: (flat or {}).get(k, []) for k in results})


class TestDecision:
    @pytest.mark.parametrize("m2, m6, want", [
        (_bt(), _bt(seed=2), "keep"),                                      # 差が見えなければ入れない
        (_bt(ic=0.05), _bt(seed=2), "candidate"),                          # 1 つでも有意に良ければ候補
        (_bt(ic=0.05, short=0.05), _bt(ic=0.05, short=0.05), "candidate"),
        (_bt(ic=0.05, short=0.05), _bt(short=-0.05), "keep"),              # 有意な悪化が 1 つでもあれば据え置き
        (_bt(ic=-0.05), _bt(seed=2), "keep"),
    ])
    def test_rule(self, m2, m6, want):
        got = _decide(m2, m6)
        assert got["decision"] == want, {k: v["p_value"] for k, v in got["tests"].items()}

    def test_the_four_tests_and_the_alpha(self):
        got = _decide(_bt(ic=0.05), _bt(seed=2))
        assert set(got["tests"]) == {"xgb_m2|rank_ic", "xgb_m2|short_side_spread",
                                     "elasticnet|rank_ic", "elasticnet|short_side_spread"}
        assert {sig["alpha"] for sig in got["tests"].values()} == {0.0125} == {got["alpha"]}
        assert got["better"] == ["xgb_m2|rank_ic"] and got["worse"] == []

    def test_too_few_periods_is_not_no_difference(self):
        got = _decide(_bt(ic=0.05, n=14), _bt(ic=0.05, n=14))
        assert got["decision"] == "undecidable" and len(got["undecidable_tests"]) == 4

    def test_one_missing_model_blocks_a_candidate_but_not_a_deterioration(self):
        short = _bt(ic=0.05, n=14)
        assert _decide(_bt(ic=0.05), short)["decision"] == "undecidable"
        assert _decide(_bt(ic=-0.05), short)["decision"] == "keep"

    def test_periods_without_a_ranking_count_as_zero(self):
        """順位を付けられなかった期を外すと失敗が消える。0 として数え、期の数も減らさない（#1421 と同じ）。"""
        flat = PERIODS[:6]
        failed = {k: {p: v for p, v in s.items() if p not in flat} for k, s in _bt(ic=0.15).items()}
        base = _bt(ic=0.15, seed=3)
        got = _decide(failed, _bt(ic=0.15), base=base, flat={f"{COND}|xgb_m2": flat})
        sig = got["tests"]["xgb_m2|rank_ic"]
        assert sig["n_common"] == 20 and sig["mean"] == pytest.approx(-0.15 * 6 / 20, abs=5e-3)
        assert got["flat_periods"][f"{COND}|xgb_m2"] == flat


class TestPrereg:
    @pytest.fixture(autouse=True)
    def _repo_root(self, monkeypatch):
        monkeypatch.chdir(ROOT)
        monkeypatch.setattr(prereg, "_head_sha", lambda: "a" * 40)

    @staticmethod
    def _args(**kw):
        return argparse.Namespace(**{**dict(inner_cv_score=False, value_asof=False, macro_demean=False,
                                            fin_rows_fallback=True, macro_drop=False, prereg=G.TTM_FALLBACK_PREREG,
                                            prereg_sha=FROZEN), **kw})

    def test_matching_document_returns_the_stamp(self):
        assert G.prereg_stamp_for(self._args())["prereg_sha256"] == FROZEN == prereg.body_sha256(PREREG_TEXT)

    @pytest.mark.parametrize("kw", [
        dict(prereg=None), dict(prereg_sha=None), dict(prereg_sha="0" * 64),
        dict(prereg=G.MACRO_DEMEAN_PREREG,
             prereg_sha=prereg.recorded_sha((ROOT / G.MACRO_DEMEAN_PREREG).read_text(encoding="utf-8"))),
    ])
    def test_anything_else_stops_with_exit_2(self, kw, capsys):
        with pytest.raises(SystemExit) as e:
            G.prereg_stamp_for(self._args(**kw))
        assert e.value.code == prereg.EXIT_MISMATCH
        assert "[prereg] NG" in capsys.readouterr().err

    def test_the_numbers_and_names_in_the_document_match_the_code(self):
        body, _ = prereg.split_document(PREREG_TEXT)
        assert "両側・有意水準 0.0125" in body and G.TTM_FALLBACK_ALPHA == 0.0125
        assert "共通の期が 15 に満たない" in body and EWC_MIN_PERIODS == 15
        for name in (*G.TTM_FALLBACK_CONDS, "candidate", "keep", "undecidable"):
            assert f"`{name}`" in body
        for fn in (G.incomplete_ttm_keys, G.ttm_fallback_decision):
            assert f"momentum_gate.{fn.__name__}" in body
