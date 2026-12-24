"""M-2 の構成のパネルを自分で作る計測が、本番の財務の前処理を通す（#1460）。

本番の M-2 / M-6 は `build_snapshots` の前に、空欄の 0 埋めと per → E/P の差し替え（`apply_fin_fill`）と、割安の 4 列を
各月末の株価で計算する材料（`value_sources_for`・ADR-0089）を通す。計測がこれを通さないと、**本番では測っていない
パネルで採否を決める**——しかも例外は出ず、もっともらしい数字が返る。M-1 の構成は本番どおり元の値のまま。
"""
import sys
from collections import namedtuple
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import plugins.macro_snapshots as ms
import scripts.candidate_bakeoff as CB
import scripts.macro_feature_bakeoff as MFB
import scripts.measure_strict_binding as MSB
from plugins.macro_snapshots import ValueSource

RAW = {"E1": [SimpleNamespace(period_end="2021-03-31", per=12.5)]}      # 本番の前処理の前
FILLED = {"E1": [SimpleNamespace(period_end="2021-03-31", per=0.08)]}   # 前処理の後（per は E/P）
N_FILLED = {"div_yield": 1}
SOURCES = {("E1", "2021-03-31"): "src"}
_Row = namedtuple("_Row", ("period_end", "per", "div_yield", "rd_intensity"))


class _Stop(Exception):
    pass


@pytest.fixture
def fake_inputs(monkeypatch):
    """`production_fin_inputs` の中身（本番の 2 関数）を偽物にし、呼ばれた財務を記録する。"""
    seen = []
    monkeypatch.setattr(ms, "apply_fin_fill", lambda db, fin: seen.append(fin) or (FILLED, N_FILLED))
    monkeypatch.setattr(ms, "value_sources_for", lambda db: SOURCES)
    return seen


def _recorder(monkeypatch, module, ret):
    calls = []

    def fake(prices, fin, companies, macro_cache, fin_features, macro_names, *a, **kw):
        calls.append({"fin": fin, "value_sources": kw.get("value_sources"),
                      "m1": kw.get("build_interactions", False)})
        if isinstance(ret, Exception):
            raise ret
        return ret
    monkeypatch.setattr(module, "build_snapshots", fake)
    return calls


class TestProductionFinInputs:
    def test_calls_the_production_functions(self, fake_inputs):
        assert ms.production_fin_inputs(MagicMock(), RAW) == (FILLED, N_FILLED, {"value_sources": SOURCES})
        assert fake_inputs == [RAW]

    def test_follows_the_production_switch_with_value_asof_on(self, monkeypatch):
        """本番の関数をそのまま通す: `VALUE_ASOF` が ON なら材料が渡り、OFF なら None（書き写していない）。"""
        src = ValueSource(*([1.0] * len(ms.VALUE_SOURCE_FIELDS)))
        monkeypatch.setattr(ms, "load_value_sources", lambda db: {("E1", "2021-03-31"): src})
        monkeypatch.setattr(ms, "load_fill_sources", lambda db: {})
        monkeypatch.setattr(ms, "load_earnings_yields", lambda db: {("E1", "2021-03-31"): 0.08})
        monkeypatch.setattr(ms, "VALUE_ASOF", True)                # conftest はどちらも OFF にしている
        monkeypatch.setattr(ms, "FIN_EARNINGS_YIELD", True)
        fin ={"E1": [_Row(period_end="2021-03-31", per=12.5, div_yield=1.0, rd_intensity=0.1)]}
        filled, _n, inputs = ms.production_fin_inputs(MagicMock(), fin)
        assert inputs == {"value_sources": {("E1", "2021-03-31"): src}}
        assert filled["E1"][0].per == pytest.approx(0.08) and fin["E1"][0].per == 12.5   # E/P へ差し替えた写し
        monkeypatch.setattr(ms, "VALUE_ASOF", False)
        assert ms.production_fin_inputs(MagicMock(), fin)[2] == {"value_sources": None}

    def test_the_shared_cache_returns_the_same_objects(self, monkeypatch):
        """夜間と探索の使い回し: 財務か材料の写しを作ると id が変わり、`build_snapshots` が断面を毎回作り直す。"""
        src = ValueSource(*([1.0] * len(ms.VALUE_SOURCE_FIELDS)))
        monkeypatch.setattr(ms, "load_value_sources", lambda db: {("E1", "2021-03-31"): src})
        monkeypatch.setattr(ms, "load_fill_sources", lambda db: {})
        monkeypatch.setattr(ms, "load_earnings_yields", lambda db: {("E1", "2021-03-31"): 0.08})
        monkeypatch.setattr(ms, "VALUE_ASOF", True)
        monkeypatch.setattr(ms, "FIN_EARNINGS_YIELD", True)
        db, fin = MagicMock(), {"E1": [_Row(period_end="2021-03-31", per=12.5, div_yield=1.0, rd_intensity=0.1)]}
        with ms.shared_snapshot_cache():
            fin1, _n1, in1 = ms.production_fin_inputs(db, fin)
            fin2, _n2, in2 = ms.production_fin_inputs(db, fin)
        assert fin1 is fin2 and fin1 is not fin
        assert in1["value_sources"] is in2["value_sources"] and in1["value_sources"] is not None


class TestCandidateBakeoff:
    def test_build_panel_passes_the_production_inputs(self, monkeypatch, fake_inputs):
        monkeypatch.setattr(CB, "_load_prices", lambda allow: {"E1": []})
        monkeypatch.setattr(CB, "_load_financials", lambda db: (RAW, {}))
        monkeypatch.setattr(CB, "cached", lambda key, fn: {})
        calls = _recorder(monkeypatch, CB, _Stop())
        with pytest.raises(_Stop):
            CB.build_panel(MagicMock(), SimpleNamespace(allow_full_pull=False, stride=1))
        assert calls == [{"fin": FILLED, "value_sources": SOURCES, "m1": False}]


class TestMacroFeatureBakeoff:
    def test_every_panel_gets_the_production_inputs(self, monkeypatch, fake_inputs):
        monkeypatch.setattr(sys, "argv", ["macro_feature_bakeoff"])
        monkeypatch.setattr(MFB, "SessionLocal", MagicMock)
        monkeypatch.setattr(MFB, "_load_prices", lambda allow: {"E1": []})
        monkeypatch.setattr(MFB, "_load_financials", lambda db: (RAW, {}))
        monkeypatch.setattr(MFB, "_macro_cache", lambda db, prices, names: {})
        calls = _recorder(monkeypatch, MFB, _Stop())
        with pytest.raises(_Stop):
            MFB.main()
        assert calls == [{"fin": FILLED, "value_sources": SOURCES, "m1": False}]


class TestMeasureStrictBinding:
    def test_only_the_m2_contract_gets_the_production_inputs(self, monkeypatch, fake_inputs, tmp_path):
        monkeypatch.setattr(sys, "argv", ["measure_strict_binding", "--json", str(tmp_path / "out.json")])
        monkeypatch.setattr(MSB, "SessionLocal", MagicMock)
        monkeypatch.setattr(MSB, "_load_prices", lambda allow: {"E1": []})
        monkeypatch.setattr(MSB, "_price_only_months", lambda prices: (["2021-01"], ["2021-01-08"]))
        monkeypatch.setattr(MSB, "_load_financials", lambda db: (RAW, {}))
        monkeypatch.setattr(MSB, "_macro_cache", lambda db, prices, names: {})
        monkeypatch.setattr(MSB, "_macro_first_seen", lambda cache, month_last, feats: ({}, []))
        calls = _recorder(monkeypatch, MSB, ({"2021-01": [1]}, {}, {}, ["x"]))
        MSB.main()
        by_contract = [(c["fin"] is FILLED, c["value_sources"]) for c in calls]
        assert by_contract == [(False, None)] * 3 + [(True, SOURCES)]     # M-1 の構成 3 つ＋M-2 の構成 1 つ
