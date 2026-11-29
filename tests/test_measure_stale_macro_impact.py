"""scripts/measure_stale_macro_impact.py（#1334・#1338・親 #1333）— FRED が止まっていた入力と今の入力で M-6 / M-2 の上位10社を比べる。

守る境界:

1. **差し替えは FRED の系列だけ**: 他の系列に触れない／基準日より後の行を使わない／控えに無い系列は今の値のまま／
   元の読み込み結果を書き換えない（now の条件と同じ結果を使い回しても汚れない）
2. **比べ方**: 同じ上位なら入れ替わり 0 社・相関 1.0、総入れ替えなら k 社。対照が動いたら読めないと判定する
3. **本番の表へ書かない**: モデルは必ず `tuning_dry_run()` の内側で回り、差し替えた読み込み関数は元へ戻る
4. **本番と同じ設定で回す**（#1338）: M-6 は既定、M-2 は探索の 1 位。M-2 の本番の設定が無ければ既定へ倒れずに止まる

DB も本物のプラグインも使わない（重い学習は親 #1333 が日中キューで回す）。
"""
from __future__ import annotations

import ast
import sys
import types
from collections import namedtuple
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import collector_prices  # noqa: E402
import database  # noqa: E402
from scripts import measure_stale_macro_impact as X  # noqa: E402
from scripts import run_daytime as rd  # noqa: E402

FRED = ("BAA_SPREAD", "US_EPU", "HY_OAS")


# ── 入力の読み方 ──────────────────────────────────────────────────────────

class TestInputs:
    def test_fred_codes_come_from_the_collector(self):
        assert X.fred_codes() == tuple(s["code"] for s in collector_prices.FRED_SERIES)
        assert {"BAA_SPREAD", "US_EPU", "JP_UNEMP"} <= set(X.fred_codes())

    def test_load_before_csv_keeps_only_the_wanted_series_and_skips_blank_close(self, tmp_path):
        p = tmp_path / "before.csv"
        p.write_text(
            "﻿id,series_code,series_name,category,trade_date,open,high,low,close,volume,created_at\n"
            "1,BAA_SPREAD,x,credit,2026-07-24,,,,2.65,,2026-07-24 09:50:24\n"
            "2,BAA_SPREAD,x,credit,2026-07-27,,,,,,2026-07-27 09:50:24\n"
            "3,N225,x,equity,2026-07-24,,,,40000,,2026-07-24 09:50:24\n"
            "4,US_EPU,x,policy,2026-07-01,,,,120.5,,2026-07-24 09:50:24\n",
            encoding="utf-8")
        got = X.load_before_csv(p, FRED)
        assert got == {"BAA_SPREAD": {"2026-07-24": 2.65}, "US_EPU": {"2026-07-01": 120.5}}

    def test_months(self):
        assert X.parse_months("2026-08, 2026-09,2026-08") == ["2026-08", "2026-09"]
        for bad in ("2026-13", "202608", "", "2026-8"):
            with pytest.raises(ValueError):
                X.parse_months(bad)

    def test_month_end_is_the_real_last_day(self):
        assert X.month_end("2026-11") == "2026-11-30"
        assert X.month_end("2026-02") == "2026-02-28"
        assert X.month_end("2028-02") == "2028-02-29"


class TestSubstitute:
    NOW = {
        "BAA_SPREAD": {"2026-07-31": 2.0, "2026-08-20": 2.2, "2026-09-10": 2.4},
        "HY_OAS": {"2026-08-20": 3.0},
        "N225X": {"2026-08-20": 1.0},   # FRED ではない系列
    }
    BEFORE = {
        "BAA_SPREAD": {"2026-07-24": 1.9, "2026-07-31": 1.95, "2026-08-04": 1.97},
        "US_EPU": {"2026-07-01": 120.0},
    }

    def _snapshot(self, d):
        return {k: dict(v) for k, v in d.items()}

    def test_only_fred_series_in_the_control_are_replaced(self):
        out = X.substitute_series(self.NOW, self.BEFORE, FRED)
        assert out["BAA_SPREAD"] == self.BEFORE["BAA_SPREAD"]
        assert out["US_EPU"] == self.BEFORE["US_EPU"]
        assert out["HY_OAS"] is self.NOW["HY_OAS"]       # 控えに無い FRED 系列は今の値のまま
        assert out["N225X"] is self.NOW["N225X"]         # FRED ではない系列には触れない

    def test_rows_after_the_reference_date_are_not_used(self):
        out = X.substitute_series(self.NOW, self.BEFORE, FRED, upto="2026-07-31")
        assert out["BAA_SPREAD"] == {"2026-07-24": 1.9, "2026-07-31": 1.95}

    def test_inputs_are_not_mutated(self):
        now, before = self._snapshot(self.NOW), self._snapshot(self.BEFORE)
        X.substitute_series(self.NOW, self.BEFORE, FRED, upto="2026-07-31")
        assert self.NOW == now and self.BEFORE == before

    def test_series_outside_the_codes_is_left_alone_even_if_in_the_control(self):
        out = X.substitute_series(self.NOW, {"N225X": {"2026-07-01": 9.9}}, FRED)
        assert out["N225X"] is self.NOW["N225X"]


class TestCutPrices:
    PX = namedtuple("PX", "trade_date close_last volume_sum")

    def test_rows_after_the_month_end_are_dropped(self):
        prices = {
            "E1": [self.PX("2026-08-28", 100.0, None), self.PX("2026-09-04", 101.0, None)],
            "E2": [("2026-09-11", 50.0, None)],       # キャッシュのワイヤ形式（素のタプル）でも読める
        }
        out = X.cut_prices(prices, "2026-08-31")
        assert list(out) == ["E1"]                    # 行が残らない社は落とす
        assert [r[0] for r in out["E1"]] == ["2026-08-28"]
        assert X.max_price_date(out) == "2026-08-28"
        assert len(prices["E1"]) == 2                 # 元は書き換えない


# ── 比べ方 ────────────────────────────────────────────────────────────────

def _items(codes, base=1.0, step=0.01):
    return [{"edinet_code": c, "sec_code": c[1:], "mu_raw": round(base - i * step, 6)}
            for i, c in enumerate(codes)]


CODES = [f"E{i:02d}" for i in range(20)]


class TestCompareTop:
    def test_same_ranking_swaps_nothing(self):
        cmp = X.compare_top(_items(CODES), _items(CODES))
        assert cmp["n_swapped"] == 0
        assert cmp["spearman_top"] == 1.0 and cmp["spearman_all"] == 1.0
        assert cmp["median_mu_shift"] == 0.0
        assert cmp["only_in_stale_top"] == [] and cmp["only_in_now_top"] == []
        assert not X.control_moved(cmp)

    def test_total_swap_is_k(self):
        cmp = X.compare_top(_items(CODES), _items(list(reversed(CODES))))
        assert cmp["n_swapped"] == 10
        assert len(cmp["only_in_stale_top"]) == len(cmp["only_in_now_top"]) == 10
        assert cmp["spearman_all"] == -1.0

    def test_one_swap_at_the_border(self):
        stale = CODES[:9] + [CODES[10], CODES[9]] + CODES[11:]
        cmp = X.compare_top(_items(CODES), _items(stale))
        assert cmp["n_swapped"] == 1
        assert [d["edinet_code"] for d in cmp["only_in_stale_top"]] == ["E10"]
        assert [d["edinet_code"] for d in cmp["only_in_now_top"]] == ["E09"]
        d = cmp["only_in_stale_top"][0]
        assert (d["rank_now"], d["rank_stale"]) == (10, 9)

    def test_a_common_level_shift_keeps_the_ranking_but_is_reported(self):
        """M-6 ではマクロが全社共通の定数として入る＝順位は動かず水準だけがずれる見込み。その形を読めること。"""
        cmp = X.compare_top(_items(CODES), _items(CODES, base=1.05))
        assert cmp["n_swapped"] == 0 and cmp["spearman_all"] == 1.0
        assert cmp["median_mu_shift"] == pytest.approx(0.05)
        assert X.control_moved(cmp)                    # 対照で水準が動いたら読めない

    def test_k_is_respected(self):
        stale = CODES[:3] + [CODES[4], CODES[3]] + CODES[5:]
        assert X.compare_top(_items(CODES), _items(stale), k=4)["n_swapped"] == 1
        assert X.compare_top(_items(CODES), _items(stale), k=5)["n_swapped"] == 0


# ── 本番の表へ書かない ──────────────────────────────────────────────────

class _FakePlugin:
    name = "fake_enet"
    label = "fake"
    depends_on: list = []

    def params_schema(self):
        return {}


def _fake_module(monkeypatch, seen):
    mod = types.ModuleType("fake_enet_mod")

    def real_load(db, with_volume=True):
        raise AssertionError("本物の load_data を呼んだ（差し替えが効いていない）")

    def real_preload(db, prices_by_co, macro_names=None):
        return {"BAA_SPREAD": {"2026-08-20": 2.2}, "N225X": {"2026-08-20": 1.0}}

    class Plugin(_FakePlugin):
        def execute(self, params, db):
            seen["dry_run"] = database.is_tuning_dry_run()
            prices, fin, companies = mod.load_data(db, with_volume=False)
            seen["prices"] = prices
            seen["macro"] = mod.preload_macro(db, prices, None)
            return {"results": [{"edinet_code": "E1", "sec_code": "1", "company_name": "a", "mu_raw": 0.1}]}

    Plugin.__module__ = mod.__name__
    mod.load_data, mod.preload_macro = real_load, real_preload
    monkeypatch.setitem(sys.modules, mod.__name__, mod)
    return mod, Plugin()


class TestRunCondition:
    DATA = ({"E1": [("2026-08-28", 100.0, None)]}, {}, {})

    def test_the_model_runs_inside_tuning_dry_run_with_the_loaders_swapped(self, monkeypatch):
        seen = {}
        mod, plugin = _fake_module(monkeypatch, seen)
        real_load, real_preload = mod.load_data, mod.preload_macro
        got = X.run_condition(plugin, object(), self.DATA)
        assert seen["dry_run"] is True                 # macro_enet_scores / sell_quantile_scores は no-op になる
        assert seen["prices"] is self.DATA[0]
        assert seen["macro"]["BAA_SPREAD"] == {"2026-08-20": 2.2}
        assert got == [{"edinet_code": "E1", "sec_code": "1", "company_name": "a", "mu_raw": 0.1}]
        assert (mod.load_data, mod.preload_macro) == (real_load, real_preload)   # 元へ戻る
        assert database.is_tuning_dry_run() is False

    def test_the_stale_condition_sees_the_substituted_macro(self, monkeypatch):
        seen = {}
        _mod, plugin = _fake_module(monkeypatch, seen)
        before = {"BAA_SPREAD": {"2026-07-31": 1.95}}
        X.run_condition(plugin, object(), self.DATA,
                        macro_override=lambda c: X.substitute_series(c, before, FRED, "2026-08-31"))
        assert seen["macro"]["BAA_SPREAD"] == {"2026-07-31": 1.95}
        assert seen["macro"]["N225X"] == {"2026-08-20": 1.0}

    def test_loaders_are_restored_when_the_model_fails(self, monkeypatch):
        seen = {}
        mod, plugin = _fake_module(monkeypatch, seen)
        real_load = mod.load_data

        def boom(params, db):
            raise RuntimeError("x")

        plugin.execute = boom
        with pytest.raises(RuntimeError):
            X.run_condition(plugin, object(), self.DATA)
        assert mod.load_data is real_load

    def test_the_script_never_calls_a_persisting_function(self):
        """保存の関数・断面キャッシュを直接呼ぶ経路を作らない（`tuning_dry_run` を外しても書かないように）。"""
        tree = ast.parse((ROOT / "scripts" / "measure_stale_macro_impact.py").read_text(encoding="utf-8"))
        called = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                f = node.func
                called.add(f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", ""))
        bad = {n for n in called if "persist" in n or n.startswith("replace_") or n == "shared_snapshot_cache"}
        assert not bad, bad
        assert "tuning_dry_run" in called


# ── モデルの設定（#1338） ──────────────────────────────────────────────

class _Named:
    def __init__(self, name):
        self.name = name


class TestResolveParams:
    def test_m6_runs_with_the_default_and_never_reads_the_tuned_table(self, monkeypatch):
        import model_comparison
        monkeypatch.setattr(model_comparison, "_production_config",
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError("M-6 は本番も既定")))
        raw, config = X.resolve_params(_Named("macro_enet"), object())
        assert raw == {} and config["config"] == "default"

    def test_m2_uses_the_production_config(self, monkeypatch):
        import model_comparison
        from datetime import datetime as _dt
        seen = {}

        def fake(db, plugin, name, cache):
            seen["name"] = name
            return {"max_depth": 4}, {"tuned_at": _dt(2026, 11, 20, 13, 0), "panel_changed": True, "stale_params": []}

        monkeypatch.setattr(model_comparison, "_production_config", fake)
        raw, config = X.resolve_params(_Named("macro_gbdt"), object())
        assert seen["name"] == "macro_gbdt"
        assert raw == {"max_depth": 4}
        assert config["config"] == "production" and config["panel_changed"] is True
        assert config["tuned_at"] == "2026-11-20 13:00:00"

    def test_m2_without_a_production_config_stops_instead_of_falling_back(self, monkeypatch):
        """既定の M-2 は本番の M-2 ではない＝黙って既定で回すと、測ったつもりで別物を測る。"""
        import model_comparison
        monkeypatch.setattr(model_comparison, "_production_config",
                            lambda *a, **k: (None, {"reason": "no_production_config"}))
        with pytest.raises(X.ConfigMissing):
            X.resolve_params(_Named("macro_gbdt"), object())

    def test_which_models_use_the_production_config_follows_model_comparison(self):
        """どれを本番の設定で回すかは `model_comparison.PRODUCTION_VARIANTS` が正本（ここで書き写さない）。"""
        import model_comparison
        assert set(X.MODELS) == {"macro_enet", "macro_gbdt"}
        assert "macro_gbdt" in model_comparison.PRODUCTION_VARIANTS
        assert "macro_enet" not in model_comparison.PRODUCTION_VARIANTS

    def test_out_path_carries_the_model(self):
        from datetime import datetime as _dt
        assert X.out_path("macro_gbdt", _dt(2026, 12, 4)).name == "stale_macro_impact_macro_gbdt_20261204.json"
        assert X.out_path("macro_enet", _dt(2026, 12, 4)).name == "stale_macro_impact_macro_enet_20261204.json"


class TestRunConditionPassesParams:
    def test_the_same_params_reach_execute(self, monkeypatch):
        seen = {}
        mod, plugin = _fake_module(monkeypatch, seen)
        schema = {"max_depth": {"type": "slider", "dtype": "int", "label": "d",
                                "default": 3, "min": 1, "max": 10}}
        plugin.params_schema = lambda: schema
        real_execute = plugin.execute

        def execute(params, db):
            seen["params"] = dict(params)
            return real_execute(params, db)

        plugin.execute = execute
        X.run_condition(plugin, object(), TestRunCondition.DATA, params={"max_depth": 4})
        assert seen["params"] == {"max_depth": 4}
        assert seen["dry_run"] is True
        X.run_condition(plugin, object(), TestRunCondition.DATA)          # 渡さなければ既定（M-6 と同じ）
        assert seen["params"] == {"max_depth": 3}


class TestMainStopsWithoutTheProductionConfig:
    def test_exit_3_before_loading_prices(self, monkeypatch, tmp_path, capsys):
        import model_comparison
        import plugins.macro_snapshots as ms

        class _DB:
            closed = False

            def close(self):
                _DB.closed = True

        p = tmp_path / "before.csv"
        p.write_text("id,series_code,trade_date,close\n1,BAA_SPREAD,2026-07-24,2.65\n", encoding="utf-8")
        monkeypatch.setattr(database, "SessionLocal", _DB)
        monkeypatch.setattr(model_comparison, "_production_config",
                            lambda *a, **k: (None, {"reason": "no_production_config"}))
        monkeypatch.setattr(ms, "load_data",
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError("設定が無いのに株価を読んだ")))
        assert X.main(["--model", "macro_gbdt", "--before", str(p)]) == X.EXIT_INPUT
        out = capsys.readouterr().out
        assert "production config of macro_gbdt not found" in out
        assert _DB.closed


# ── CLI の入力の不備 ────────────────────────────────────────────────────

class TestMainRejectsBadInputsBeforeTheDb:
    @pytest.fixture(autouse=True)
    def _no_db(self, monkeypatch):
        def fail(*a, **k):
            raise AssertionError("入力の不備なのに DB を開いた")
        monkeypatch.setattr(database, "SessionLocal", fail)

    def test_missing_control_csv(self, tmp_path, capsys):
        assert X.main(["--before", str(tmp_path / "nope.csv")]) == X.EXIT_INPUT
        assert "not found" in capsys.readouterr().out

    def test_bad_months(self, tmp_path):
        assert X.main(["--before", str(tmp_path / "nope.csv"), "--months", "2026-13"]) == X.EXIT_INPUT

    def test_control_without_fred_rows(self, tmp_path, capsys):
        p = tmp_path / "before.csv"
        p.write_text("id,series_code,trade_date,close\n1,N225,2026-07-24,40000\n", encoding="utf-8")
        assert X.main(["--before", str(p)]) == X.EXIT_INPUT
        assert "no FRED rows" in capsys.readouterr().out


# ── 日中キューの登録 ────────────────────────────────────────────────────

class TestDaytimeJob:
    KEY = "measure:stale-macro-impact"

    def test_job_runs_this_script_with_the_control_and_months(self):
        job = rd.JOBS[self.KEY]
        assert job.argv[1:3] == ("-m", "scripts.measure_stale_macro_impact")
        argv = list(job.argv)
        assert argv[argv.index("--before") + 1] == X.DEFAULT_BEFORE
        assert argv[argv.index("--months") + 1] == X.DEFAULT_MONTHS
        assert "--inputs-only" not in argv

    def test_job_is_parallel_sensitive_and_fits_the_window(self):
        job = rd.JOBS[self.KEY]
        assert job.parallel_sensitive is True
        assert job.measured_min * rd.JOB_HEADROOM <= rd.JOB_BUDGET_MIN

    def test_m6_job_uses_the_default_model(self):
        argv = rd.JOBS[self.KEY].argv
        assert "--model" not in argv and X.DEFAULT_MODEL == "macro_enet"


class TestDaytimeJobM2:
    KEY = "measure:stale-macro-impact-m2"

    def test_job_runs_m2_on_the_same_control_and_months_as_m6(self):
        m2, m6 = list(rd.JOBS[self.KEY].argv), list(rd.JOBS[TestDaytimeJob.KEY].argv)
        assert m2[1:3] == ["-m", "scripts.measure_stale_macro_impact"]
        assert m2[m2.index("--model") + 1] == "macro_gbdt"
        for flag in ("--before", "--months"):
            assert m2[m2.index(flag) + 1] == m6[m6.index(flag) + 1]
        assert "--inputs-only" not in m2

    def test_job_is_parallel_sensitive_and_fits_the_window(self):
        job = rd.JOBS[self.KEY]
        assert job.parallel_sensitive is True
        assert job.measured_min * rd.JOB_HEADROOM <= rd.JOB_BUDGET_MIN
