"""割安の指標を各月末の株価で計算する（#1420・ADR-0089）: 本番の M-2 / M-6 と、採否を測った `--value-asof` モード。

保存済みの E/P・PBR・配当利回り・ネットキャッシュ比率は、過去の行では決算期末の株価、今日の断面だけ最新の株価で計算した
値。M-2 / M-6 は `build_snapshots(value_sources=)` で、学習の行も今日の断面もその行の月末の終値から計算し直す。
危ないのは、**例外が出ずにもっともらしい別の値になる**形:
  - 分割の補正を 2 回掛ける・掛け忘れる（株価の水準は合って見える）
  - まだ公表されていない決算や、その月より後の終値を使う（成績が良く見える）
  - 行・並び・目的変数まで動く
  - 材料が execute から渡らない・空のまま渡る（切り替えたつもりで、決算期末の株価のまま学習が続く）
  - M-1 にまで掛かる（本番の M-1 は元の値・交差項ごと別物になる）
"""
import argparse
import inspect
import logging
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import plugins.macro_snapshots as ms
from database import FinancialMetric
from plugins import get_plugin
from plugins.macro_snapshots import (
    M2_M6_DEFAULT_FIN_FEATURES, VALUE_ASOF_FEATURES, ValueSource, build_snapshots, load_value_sources,
    value_features_at,
)
from plugins.utils import coerce_params
from scripts import momentum_gate as G
from scripts import prereg
from tests.panel_models import PANEL_MODELS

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


# ── パネル（build_snapshots）────────────────────────────────────────────────
FEATS = ["roe", "per", "pbr", "div_yield", "nc_ratio"]
DAYS = [(date(2022, 1, 7) + timedelta(weeks=w)).isoformat() for w in range(90)]      # 2022-01-07 〜 2023-09-22
CLOSE = {"E1": [100.0 + i for i in range(90)], "E2": [500.0 - i for i in range(90)]}
# FY22 は期末 + 45 日（2022-05-15）から使える＝4 月末（4/29）はまだ FY21、5 月末（5/27）から FY22。
FY21, FY22 = date(2021, 3, 31), date(2022, 3, 31)
PLAIN = ValueSource(pl_eps=10.0, bs_bps=50.0, issued_shares=1000.0, bs_total_equity=5e4, dps=1.0,
                    net_cash=1e4, split_factor=1.0, split_shares_lag=1.0, split_dps_lag=1.0)
SOURCES = {("E1", "2021-03-31"): PLAIN, ("E1", "2022-03-31"): PLAIN._replace(pl_eps=20.0),
           ("E2", "2021-03-31"): PLAIN._replace(dps=None), ("E2", "2022-03-31"): PLAIN._replace(dps=None)}
STORED = {"roe": 0.08, "per": 0.05, "pbr": 1.1, "div_yield": 3.3, "nc_ratio": 0.5}   # 決算期末の株価で計算した値


def _fin(period_end, **over):
    return SimpleNamespace(**{"period_end": period_end, "industry": "x", "sec_code": "1", "company_name": "c",
                              "bs_total_assets": 1.0, **STORED, **over})


def _prices():
    return {ec: [SimpleNamespace(trade_date=d, close_last=c, volume_sum=1.0) for d, c in zip(DAYS, closes)]
            for ec, closes in CLOSE.items()}


def _fins(**e1):
    return {"E1": [_fin(FY21, **e1), _fin(FY22, **e1)], "E2": [_fin(FY21, div_yield=0.0), _fin(FY22, div_yield=0.0)]}


def _build(sources=SOURCES, fins=None, feats=FEATS, **kw):
    return build_snapshots(_prices(), fins or _fins(), {}, {}, list(feats), [], False, 12, 0.0,
                           build_interactions=False, return_stock_ids=True, value_sources=sources, **kw)


def _row(out, ym, ec):
    return out[0][ym][out[4][ym].index(ec)][0]


def _month_end(ec, ym):
    return [c for d, c in zip(DAYS, CLOSE[ec]) if d[:7] == ym][-1]


class TestBuildSnapshots:
    def test_training_rows_use_the_month_end_close_and_only_the_published_annual_row(self):
        out = _build()
        for ym, key in (("2022-04", "2021-03-31"), ("2022-05", "2022-03-31")):
            want = value_features_at(SOURCES[("E1", key)], _month_end("E1", ym))
            assert _row(out, ym, "E1") == pytest.approx([0.08] + [want[f] for f in FEATS[1:]])
        assert _month_end("E1", "2022-05") == 120.0                       # 5/27 の足。6 月の終値は見ない

    def test_todays_row_goes_through_the_same_calculation(self):
        """学習と予測で作り方がそろっていることが、この切り替えの目的（ADR-0089）。"""
        feats, meta = _build()[2]["E1"]
        want = value_features_at(SOURCES[("E1", "2022-03-31")], CLOSE["E1"][-1])
        assert meta["snap_date"] == DAYS[-1]
        assert feats == pytest.approx([0.08] + [want[f] for f in FEATS[1:]])

    def test_rows_order_targets_and_other_features_do_not_move(self):
        new, old = _build(), _build(None)
        assert new[4] == old[4] and new[1] == old[1] and new[3] == old[3]
        assert list(new[0]) == list(old[0]) and list(new[2]) == list(old[2])
        for ym, pairs in old[0].items():
            assert [y for _r, y in new[0][ym]] == [y for _r, y in pairs]
            assert [r[0] for r, _y in new[0][ym]] == [r[0] for r, _y in pairs]

    def test_without_sources_the_stored_values_are_used(self):
        """M-1・推薦の重み・`VALUE_ASOF` を False に戻した本番。"""
        out = _build(None)
        assert all(r == list(STORED.values()) for ym in out[0] for (r, _y), ec in zip(out[0][ym], out[4][ym])
                   if ec == "E1")

    def test_values_that_cannot_be_rebuilt_stay(self):
        """無配の社の配当利回りは 0（`FIN_FILL`）のまま。"""
        row = _row(_build(), "2022-04", "E2")
        assert row[FEATS.index("div_yield")] == 0.0
        assert row[FEATS.index("pbr")] == pytest.approx(_month_end("E2", "2022-04") / 50.0)

    def test_company_without_sources_is_left_alone(self):
        out = _build({k: v for k, v in SOURCES.items() if k[0] == "E1"})
        assert _row(out, "2022-04", "E2") == [0.08, 0.05, 1.1, 0.0, 0.5]
        assert _row(out, "2022-04", "E1") != list(STORED.values())

    def test_blank_values_keep_dropping_the_row(self):
        """空欄を計算した値で埋めると母集団が動く。空欄の扱いは `fin_nan_ok` だけが決める。"""
        out = _build(fins=_fins(pbr=None))
        assert {ec for ids in out[4].values() for ec in ids} == {"E2"}
        row = _row(_build(fins=_fins(pbr=None), fin_nan_ok=True), "2022-04", "E1")
        assert row[FEATS.index("pbr")] != row[FEATS.index("pbr")]
        assert row[FEATS.index("per")] == pytest.approx(10.0 / _month_end("E1", "2022-04"))

    def test_financials_are_not_modified(self):
        fins = _fins()
        _build(fins=fins)
        assert all(getattr(rec, f) == v for rec in fins["E1"] for f, v in STORED.items())

    def test_other_features_only(self):
        assert _build(feats=["roe"])[0] == _build(None, feats=["roe"])[0]

    def test_the_shared_cache_separates_the_two(self):
        """鍵に入れ忘れると、元の値の断面が切り替え後の要求へ黙って返る（逆も同じ）。"""
        prices, fins, comp, mc = _prices(), _fins(), {}, {}

        def run(sources):
            return build_snapshots(prices, fins, comp, mc, FEATS, [], False, 12, 0.0, build_interactions=False,
                                   return_stock_ids=True, value_sources=sources)
        with ms.shared_snapshot_cache():
            old, new = run(None), run(SOURCES)
            assert old[0] != new[0]
            assert run(SOURCES) is new


class TestKeptRowCounts:
    """置き換えられずに保存値のまま残った行数（#1459）。残った行は 2 つの基準の値が 1 つの列に黙って混ざる。"""

    @staticmethod
    def _log(caplog, **kw):
        caplog.clear()
        with caplog.at_level(logging.INFO, logger=ms.__name__):
            out = _build(**kw)
        lines = [r.getMessage() for r in caplog.records if "#1459" in r.getMessage()]
        return out, lines

    @staticmethod
    def _rows(out, ec):
        """パネルに入った ec の行数（答えの付いた学習の行＋今日の断面）。"""
        return sum(ids.count(ec) for ids in out[4].values()) + (ec in out[2])

    @staticmethod
    def _col(line, fn):
        return next(p for p in line.split(": ", 1)[1].split(" / ") if p.startswith(fn + " "))

    def test_uncomputable_values_are_counted(self, caplog):
        """E2 は無配（dps なし）なので div_yield だけが計算不能で残り、ほかの列は置き換わる。"""
        out, [line] = self._log(caplog)
        n1, n2 = self._rows(out, "E1"), self._rows(out, "E2")
        assert self._col(line, "div_yield") == f"div_yield 置換={n1} 残り[終値なし=0 材料なし=0 計算不能={n2} 空欄=0]"
        assert self._col(line, "pbr") == f"pbr 置換={n1 + n2} 残り[終値なし=0 材料なし=0 計算不能=0 空欄=0]"

    def test_missing_sources_are_counted(self, caplog):
        out, [line] = self._log(caplog, sources={k: v for k, v in SOURCES.items() if k[0] == "E1"})
        n1, n2 = self._rows(out, "E1"), self._rows(out, "E2")
        for fn in VALUE_ASOF_FEATURES:
            assert self._col(line, fn) == f"{fn} 置換={n1} 残り[終値なし=0 材料なし={n2} 計算不能=0 空欄=0]"

    def test_rows_without_a_close_are_counted(self, caplog):
        """今日の断面の終値が 0 の社（答えの付く学習の行は終値が要るので、残るのは今日の行だけ）。"""
        prices = _prices()
        prices["E1"][-1].close_last = 0.0
        caplog.clear()
        with caplog.at_level(logging.INFO, logger=ms.__name__):
            out = build_snapshots(prices, _fins(), {}, {}, FEATS, [], False, 12, 0.0, build_interactions=False,
                                  return_stock_ids=True, value_sources=SOURCES)
        [line] = [r.getMessage() for r in caplog.records if "#1459" in r.getMessage()]
        assert "E1" in out[2]
        n = self._rows(out, "E1") + self._rows(out, "E2")
        assert self._col(line, "pbr") == f"pbr 置換={n - 1} 残り[終値なし=1 材料なし=0 計算不能=0 空欄=0]"

    def test_blank_values_are_counted_apart(self, caplog):
        """`fin_nan_ok`（計測専用）の空欄は置き換えも保存値も使わない。合計が入った行数と合うように分ける。"""
        out, [line] = self._log(caplog, fins=_fins(pbr=None), fin_nan_ok=True)
        n1, n2 = self._rows(out, "E1"), self._rows(out, "E2")
        assert self._col(line, "pbr") == f"pbr 置換={n2} 残り[終値なし=0 材料なし=0 計算不能=0 空欄={n1}]"

    def test_rows_dropped_later_are_not_counted(self, caplog):
        """置き換えの後で捨てた行（答えも今日の断面も無い行）は数えない＝合計がパネルの行数と一致する。"""
        out, [line] = self._log(caplog)
        total = self._rows(out, "E1") + self._rows(out, "E2")
        for fn in VALUE_ASOF_FEATURES:
            nums = [int(x.split("=")[1].rstrip("]")) for x in self._col(line, fn).split() if "=" in x]
            assert sum(nums) == total

    def test_m1_logs_nothing(self, caplog):
        assert self._log(caplog, sources=None)[1] == []

    def test_other_features_only_log_nothing(self, caplog):
        assert self._log(caplog, feats=["roe"])[1] == []


def test_period_end_price_reproduces_the_stored_values():
    """#1420 の検証条件: 決算期末の株価で計算すると、保存済みの値（収集の式 × 分割補正）と一致する。"""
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


# ── 本番の配線 ────────────────────────────────────────────────────────────
class _Stop(Exception):
    """`build_snapshots` に届いたところで execute を止める（渡った引数だけを見る）。"""


def _build_kwargs(name: str) -> dict:
    """プラグインの execute を `build_snapshots` の手前まで回し、渡した引数を返す。"""
    module, seen = f"plugins.{name}", {}

    def fake_build(*a, **kw):
        seen.update(kw)
        raise _Stop

    plugin = get_plugin(name)
    with patch(f"{module}.load_data", return_value=({"E1": [object()]}, {}, {})), \
         patch(f"{module}.preload_macro", return_value={}), \
         patch("plugins.macro_transformer._jax_env", return_value={}), \
         patch(f"{module}.build_snapshots", side_effect=fake_build), \
         patch("plugins.macro_snapshots.load_fill_sources", return_value={}), \
         patch("plugins.macro_snapshots.load_earnings_yields", return_value={("E1", "2021-03-31"): 0.1}), \
         patch("plugins.macro_snapshots.load_value_sources", return_value=SOURCES):
        with pytest.raises(_Stop):
            plugin.execute(coerce_params(plugin.params_schema(), {}), MagicMock())
    return seen


class TestProduction:
    """conftest は既定で OFF にするので、ここで ON にする。"""

    @pytest.fixture(autouse=True)
    def _on(self, monkeypatch):
        monkeypatch.setattr(ms, "FIN_EARNINGS_YIELD", True)
        monkeypatch.setattr(ms, "VALUE_ASOF", True)

    def test_production_uses_month_end_prices(self):
        """ADR-0089 の決定（2026-12-15）。conftest が書き換えるので、ソースの値で確かめる。"""
        import importlib
        src = importlib.util.find_spec("plugins.macro_snapshots").loader.get_source("plugins.macro_snapshots")
        assert "\nVALUE_ASOF = True\n" in src

    @pytest.mark.parametrize("name", PANEL_MODELS)
    def test_the_models_that_share_the_panel_pass_the_sources(self, name):
        assert _build_kwargs(name)["value_sources"] is SOURCES

    def test_m1_does_not(self):
        assert _build_kwargs("macro_risk_return").get("value_sources") is None

    def test_m4_passes_them_to_the_m2_leg_only(self):
        import plugins.macro_ensemble as me
        calls = []

        def fake(*a, **kw):
            calls.append(kw.get("value_sources"))
            return {}, {}, {}, [], {}

        m1p = coerce_params(get_plugin("macro_risk_return").params_schema(), {})
        m2p = coerce_params(get_plugin("macro_gbdt").params_schema(), {})
        with patch.object(me, "build_snapshots", fake), patch.object(me, "preload_macro", return_value={}), \
                patch("plugins.macro_snapshots.load_fill_sources", return_value={}), \
                patch("plugins.macro_snapshots.load_earnings_yields", return_value={("E1", "2021-03-31"): 0.1}), \
                patch("plugins.macro_snapshots.load_value_sources", return_value=SOURCES):
            me.plugin._m1_build(MagicMock(), {}, {}, {}, m1p)
            me.plugin._m2_build(MagicMock(), {}, {}, {}, m2p)
        assert calls[0] is None and calls[1] is SOURCES

    def test_empty_sources_stop(self):
        with patch("plugins.macro_snapshots.load_value_sources", return_value={}):
            with pytest.raises(ValueError, match="材料"):
                ms.value_sources_for(MagicMock())

    def test_raw_per_cannot_be_combined(self, monkeypatch):
        """`per` の列は E/P で計算する。PER のままの行と混ざると、1 つの列に向きの逆な 2 つの量が入る。"""
        monkeypatch.setattr(ms, "FIN_EARNINGS_YIELD", False)
        with pytest.raises(ValueError, match="FIN_EARNINGS_YIELD"):
            ms.value_sources_for(MagicMock())

    def test_switching_off_reads_nothing(self, monkeypatch):
        monkeypatch.setattr(ms, "VALUE_ASOF", False)
        with patch("plugins.macro_snapshots.load_value_sources") as lvs:
            assert ms.value_sources_for(MagicMock()) is None
        lvs.assert_not_called()

    def test_the_shared_cache_returns_the_same_sources(self):
        """毎回読むと id が変わり、断面のキャッシュが M-2 と M-6・探索の候補ごとに外れる。"""
        db = MagicMock()
        with patch("plugins.macro_snapshots.load_value_sources", side_effect=lambda db: dict(SOURCES)) as lvs, \
                ms.shared_snapshot_cache():
            assert ms.value_sources_for(db) is ms.value_sources_for(db)
        assert lvs.call_count == 1


def test_sources_come_from_the_view_rows(db):
    db.add(FinancialMetric(id=1, edinet_code="E1", year=2023, period_end=date(2023, 3, 31), pl_eps=1.0, bs_bps=2.0,
                           issued_shares=3.0, bs_total_equity=4.0, dps=5.0, net_cash=6.0, split_factor=7.0,
                           split_shares_lag=8.0, split_dps_lag=9.0))
    db.commit()
    assert load_value_sources(db) == {("E1", "2023-03-31"): ValueSource(*[float(i) for i in range(1, 10)])}


# ── 計測のモード（`--value-asof`）────────────────────────────────────────────
class TestMode:
    def test_only_the_price_date_differs(self):
        conds = G.build_conditions(value_asof=True)
        assert list(conds) == ["fixed", "asof"]
        assert conds["asof"] == G.Cond(False, G.MOM_WINDOW)               # 今の本番の構成（ADR-0089）
        assert conds["fixed"] == conds["asof"]._replace(value_asof=False)  # 測った時点の本番
        assert G.base_of(conds) == "fixed"
        assert len({G.panel_cond(c) for c in conds.values()}) == 2        # パネルは別々に作る

    def test_both_models_are_required(self):
        G.build_conditions(value_asof=True, models=["elasticnet", "xgb_m2"])
        for models in (["xgb_m2"], ["elasticnet"], ["xgb_m2", "elasticnet", "risk_return"]):
            with pytest.raises(ValueError, match="両方"):
                G.build_conditions(value_asof=True, models=models)

    def test_other_modes_measure_the_production_panel(self):
        """分母が昔の本番のままだと、今の本番と比べているつもりで別物を比べる。"""
        for kw in (dict(), dict(fin_fill=True), dict(inner_cv_purge=True), dict(macro_demean=True),
                   dict(fin_rows=True)):
            assert all(c.value_asof for c in G.build_conditions(**kw).values()), kw

    def test_the_per_mode_keeps_the_stored_values(self):
        """各月末の株価で計算すると `per` は必ず E/P になり、per と ep の2条件が同じ値になる。"""
        assert not any(c.value_asof for c in G.build_conditions(earnings_yield=True).values())

    def test_build_applies_it_to_gbdt_only(self, monkeypatch):
        seen = []
        monkeypatch.setattr(G, "build_snapshots",
                            lambda *a, **kw: seen.append(kw["value_sources"]) or ({}, {}, {}, FEATS, {}))
        monkeypatch.setattr(G, "_select_bic", lambda s, feats, n: (s, feats))
        monkeypatch.setattr(G, "macro_names_for", lambda kind: [])
        args = SimpleNamespace(stride=1)
        for kind in ("gbdt", "m1"):
            G._build(kind, args, {}, {}, {}, {}, False, G.MOM_WINDOW, value_sources=SOURCES)
        assert seen == [SOURCES, None]

    def test_main_passes_the_flag_and_checks_the_reach(self):
        """渡し忘れても例外は出ない（両条件が同じパネルになり「差なし」だけが残る）。"""
        src = inspect.getsource(G.main)
        assert src.count("value_asof=args.value_asof") == 2               # build_conditions / mode_of
        assert "value_sources=value_sources if c.value_asof else None" in src
        assert "割安の指標を作り直しても特徴量が1行も変わっていません" in src
        assert "割安の指標の材料を1行も読めませんでした" in src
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
        return argparse.Namespace(**{**dict(inner_cv_score=False, value_asof=True, macro_demean=False, fin_rows_fallback=False,
                                            macro_drop=False,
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
