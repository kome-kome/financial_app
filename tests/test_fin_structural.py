"""銀行・保険・売上の無い医薬品の構造的な空欄を、遡る 12 か月のほかの社の中央値で埋める処理（#1466）。

M-2 / M-6 は財務特徴量が 1 つでも空欄の行を捨てるので、売上・D/E・ネットキャッシュが業種として存在しない銀行・保険と、
売上の無い創薬ベンチャーは丸ごと外れる。危ないのは次の形で、**どれも例外が出ない**:

  - その期末より後の行の値で中央値を取る（未来の情報が学習に入る）
  - 埋める対象の社どうしの値を中央値の材料に混ぜる
  - 値のある列まで書き換える・ほかの業種や売上のある医薬品まで埋める
  - M-1 まで埋まる・load_data の財務を書き換える・本番の既定が黙ってオンになる
"""
import ast
import datetime
import inspect
from unittest.mock import MagicMock, patch

import pytest

import plugins.macro_snapshots as ms
import scripts.momentum_gate as G
import scripts.run_daytime as rd
from plugins import get_plugin
from plugins.utils import coerce_params
from tests.panel_models import PANEL_MODELS

D = datetime.date


def _rec(ec, pe, industry, **vals):
    base = dict.fromkeys(ms.FIN_LOAD_FIELDS)
    base.update(edinet_code=ec, period_end=pe, industry=industry, per=10.0)
    base.update(vals)
    return ms._FinRow(**base)


def _full(ec, pe, industry="小売業", v=1.0):
    """構造的な 6 列がすべて埋まった、埋める対象でない社の行。"""
    return _rec(ec, pe, industry, **{c: v for c in ms.FIN_STRUCTURAL_COLUMNS})


def _bank(pe, **vals):
    return _rec("BANK", pe, "銀行業", **vals)


class TestFillStructuralBlanks:
    def test_bank_columns_get_the_trailing_median(self):
        fins = {"A": [_full("A", D(2025, 3, 31), v=1.0)], "B": [_full("B", D(2025, 6, 30), v=3.0)],
                "C": [_full("C", D(2025, 9, 30), v=10.0)], "BANK": [_bank(D(2025, 9, 30))]}
        out, n = ms.fill_structural_blanks(fins)
        rec = out["BANK"][0]
        for c in ms.FIN_STRUCTURAL_BANK_COLUMNS:
            assert getattr(rec, c) == 3.0, c        # median(1, 3, 10)
            assert n[c] == 1

    def test_later_rows_are_not_used(self):
        """期末より後の行は窓に入らない（未来の値を使わない）。"""
        fins = {"A": [_full("A", D(2025, 3, 31), v=1.0)], "C": [_full("C", D(2025, 12, 31), v=100.0)],
                "BANK": [_bank(D(2025, 6, 30))]}
        out, _ = ms.fill_structural_blanks(fins)
        assert out["BANK"][0].de_ratio == 1.0

    def test_rows_older_than_a_year_are_not_used(self):
        fins = {"OLD": [_full("OLD", D(2024, 3, 31), v=100.0)], "A": [_full("A", D(2025, 3, 31), v=2.0)],
                "BANK": [_bank(D(2025, 3, 31))]}
        out, _ = ms.fill_structural_blanks(fins)
        assert out["BANK"][0].nc_ratio == 2.0
        # ちょうど 365 日前の期末は窓の外（(pe − 365 日, pe]）
        fins = {"EDGE": [_full("EDGE", D(2024, 3, 31), v=7.0)], "BANK": [_bank(D(2025, 3, 31))]}
        out, n = ms.fill_structural_blanks(fins)
        assert out["BANK"][0].nc_ratio is None and sum(n.values()) == 0

    def test_other_targets_are_not_in_the_pool(self):
        """ほかの銀行が持つ値（保険の de_ratio 以外の列など）は中央値の材料に入れない。"""
        fins = {"A": [_full("A", D(2025, 3, 31), v=1.0)],
                "INS": [_rec("INS", D(2025, 3, 31), "保険業", de_ratio=None, nc_ratio=500.0,
                             net_margin=500.0, cf_ratio=500.0, rev_growth=500.0, z_cf_ratio=500.0)],
                "BANK": [_bank(D(2025, 3, 31))]}
        out, n = ms.fill_structural_blanks(fins)
        assert out["BANK"][0].nc_ratio == 1.0
        # 保険の行は空欄の de_ratio だけが埋まり、値のある列は変わらない
        assert out["INS"][0].de_ratio == 1.0 and out["INS"][0].net_margin == 500.0
        assert n["de_ratio"] == 2 and n["net_margin"] == 1

    def test_present_values_are_kept(self):
        fins = {"A": [_full("A", D(2025, 3, 31), v=1.0)], "BANK": [_bank(D(2025, 3, 31), de_ratio=9.0)]}
        out, n = ms.fill_structural_blanks(fins)
        assert out["BANK"][0].de_ratio == 9.0 and n["de_ratio"] == 0

    def test_pharma_without_revenue_gets_only_revenue_columns(self):
        fins = {"A": [_full("A", D(2025, 3, 31), v=4.0)],
                "PH": [_rec("PH", D(2025, 3, 31), "医薬品")]}
        out, n = ms.fill_structural_blanks(fins)
        rec = out["PH"][0]
        for c in ms.FIN_STRUCTURAL_REVENUE_COLUMNS:
            assert getattr(rec, c) == 4.0, c
        assert rec.de_ratio is None and rec.nc_ratio is None, "売上の無い医薬品の D/E まで埋めた"
        assert n["de_ratio"] == 0

    def test_pharma_with_revenue_and_other_industries_are_not_filled(self):
        """売上のある医薬品（net_margin あり）と、ほかの業種で売上の空欄な社（取り込み漏れかもしれない）は埋めない。"""
        fins = {"A": [_full("A", D(2025, 3, 31), v=4.0)],
                "PH": [_rec("PH", D(2025, 3, 31), "医薬品", net_margin=5.0)],
                "SV": [_rec("SV", D(2025, 3, 31), "サービス業")]}
        out, n = ms.fill_structural_blanks(fins)
        assert out["PH"][0].cf_ratio is None and out["SV"][0].net_margin is None
        assert sum(n.values()) == 0

    def test_empty_window_leaves_the_blank(self):
        out, n = ms.fill_structural_blanks({"BANK": [_bank(D(2025, 3, 31))]})
        assert out["BANK"][0].de_ratio is None and sum(n.values()) == 0

    def test_originals_are_not_touched(self):
        fins = {"A": [_full("A", D(2025, 3, 31))], "BANK": [_bank(D(2025, 3, 31))]}
        ms.fill_structural_blanks(fins)
        assert fins["BANK"][0].de_ratio is None


class _Stop(Exception):
    pass


def _fins_for_plugin():
    return {"A": [_full("A", D(2026, 3, 31), v=2.0)], "BANK": [_bank(D(2026, 3, 31))]}


def _run_until_build(name: str, fin_by_co: dict) -> dict:
    plugin = get_plugin(name)
    params = coerce_params(plugin.params_schema(), {})
    seen: dict = {}

    def fake_build(prices_by_co, fin, *a, **k):
        seen["fin"] = fin
        raise _Stop

    module = f"plugins.{name}"
    with patch(f"{module}.load_data", return_value=({"A": [object()]}, fin_by_co, {})), \
         patch(f"{module}.preload_macro", return_value={}), \
         patch("plugins.macro_transformer._jax_env", return_value={}), \
         patch(f"{module}.build_snapshots", side_effect=fake_build), \
         patch("plugins.macro_snapshots.load_fill_sources", return_value={}):
        with pytest.raises(_Stop):
            plugin.execute(params, MagicMock())
    return seen


class TestProduction:
    def test_production_is_off_until_measured(self):
        """本番の既定は False（`momentum_gate --fin-structural` で測ってから決める・#1466）。

        `conftest.fin_structural_off` がテスト中は False へ差し替えるので、定義の行をソースから読む。
        """
        tree = ast.parse(inspect.getsource(ms))
        values = [n.value.value for n in ast.walk(tree)
                  if isinstance(n, ast.Assign) and any(
                      isinstance(t, ast.Name) and t.id == "FIN_STRUCTURAL" for t in n.targets)]
        assert values == [False]

    def test_filled_columns_are_model_features(self):
        assert set(ms.FIN_STRUCTURAL_COLUMNS) <= set(ms.M2_M6_DEFAULT_FIN_FEATURES)

    @pytest.mark.parametrize("name", PANEL_MODELS)
    def test_panel_models_get_the_filled_financials_when_on(self, name, monkeypatch):
        monkeypatch.setattr(ms, "FIN_STRUCTURAL", True)
        fin = _fins_for_plugin()
        seen = _run_until_build(name, fin)
        assert seen["fin"]["BANK"][0].de_ratio == 2.0
        assert fin["BANK"][0].de_ratio is None, "load_data の財務を書き換えた"

    @pytest.mark.parametrize("name", PANEL_MODELS)
    def test_off_leaves_the_blanks(self, name):
        seen = _run_until_build(name, _fins_for_plugin())
        assert seen["fin"]["BANK"][0].de_ratio is None

    def test_m1_is_not_filled(self, monkeypatch):
        monkeypatch.setattr(ms, "FIN_STRUCTURAL", True)
        fin = _fins_for_plugin()
        seen = _run_until_build("macro_risk_return", fin)
        assert seen["fin"] is fin


class TestGateMode:
    def test_two_conditions_with_production_as_base(self):
        conds = G.build_conditions(fin_structural=True)
        assert list(conds) == ["blank", "median"]
        # 分母は本番（今は blank）。モジュールの import 時の値から取るので conftest の差し替えは効かない。
        # `--fin-fill` の条件名（fill / drop）と重なると base_of がそちらの分母を拾う
        assert G.base_of(conds) == G.FIN_STRUCTURAL_BASE_COND == "blank"
        assert not set(conds) & set(G.FIN_FILL_CONDS) and not set(conds) & set(G.FIN_NAN_CONDS)
        assert conds["blank"]._replace(fin_structural=True) == conds["median"]

    def test_mode_name_and_suffix(self):
        assert G.mode_of(fin_structural=True) == "fin_structural"
        assert G.MODE_SUFFIX["fin_structural"] == "_fin_structural"
        assert "fin_structural" in G._AXIS_VERDICTS

    def test_cannot_be_combined_with_other_modes(self):
        with pytest.raises(ValueError, match="--fin-structural"):
            G.build_conditions(fin_structural=True, fin_succession=True)

    def test_m1_never_fills(self):
        c = G.build_conditions(fin_structural=True)["median"]
        assert G.fin_source_key(c, "m1")[5] is False
        assert G.fin_source_key(c, "gbdt")[5] is True

    def test_fills_the_panel_financials(self):
        conds = {k: c._replace(earnings_yield=False, fin_fill=False, fin_succession=False)
                 for k, c in G.build_conditions(fin_structural=True).items()}
        fins = {"A": [_full("A", D(2025, 3, 31), v=2.0)], "BANK": [_bank(D(2025, 3, 31))]}
        srcs, _n, _f = G.build_fin_sources(conds, ["gbdt"], {"annual": fins}, {}, {}, {})
        filled = srcs[G.fin_source_key(conds["median"], "gbdt")]
        assert filled["BANK"][0].de_ratio == 2.0
        assert srcs[G.fin_source_key(conds["blank"], "gbdt")]["BANK"][0].de_ratio is None

    def test_nothing_filled_stops(self):
        conds = {k: c._replace(earnings_yield=False, fin_fill=False, fin_succession=False)
                 for k, c in G.build_conditions(fin_structural=True).items()}
        with pytest.raises(SystemExit, match="構造的な空欄"):
            G.build_fin_sources(conds, ["gbdt"], {"annual": {"A": [_full("A", D(2025, 3, 31))]}}, {}, {}, {})

    def test_group_labels(self):
        fins = {"A": [_full("A", D(2025, 3, 31))], "BANK": [_bank(D(2025, 3, 31))],
                "INS": [_rec("INS", D(2025, 3, 31), "保険業")],
                "PH": [_rec("PH", D(2024, 3, 31), "医薬品", net_margin=1.0), _rec("PH", D(2025, 3, 31), "医薬品")],
                "PH2": [_rec("PH2", D(2025, 3, 31), "医薬品", net_margin=1.0)]}
        groups = G.structural_groups(fins)
        assert groups == {"BANK": "structural:bank", "INS": "structural:bank", "PH": "structural:pharma_no_revenue"}
        labels = G.structural_group_labels({"2025-06": ["A", "BANK", "PH"]}, groups)
        assert labels == {("2025-06", "A"): ["structural:none"], ("2025-06", "BANK"): ["structural:bank"],
                          ("2025-06", "PH"): ["structural:pharma_no_revenue"]}

    def test_main_prints_the_group_breakdown(self):
        src = inspect.getsource(G.main)
        assert 'if mode == "fin_structural":' in src
        assert "structural_group_labels(ids, groups)" in src

    def test_daytime_job_runs_the_mode_alone(self):
        job = rd.JOBS["gate:fin-structural"]
        assert "--fin-structural" in job.argv and job.parallel_sensitive is True
        assert "--smoke" not in job.argv and job.argv[job.argv.index("--stride") + 1] == "1"
