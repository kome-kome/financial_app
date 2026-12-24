"""株式移転の台帳と、新会社の最初の通期の前年比を前身から埋める処理（#1465）。

単独の株式移転で新しい EDINET コードになった社は、新会社の最初の通期で VIEW の前年比が空欄になり、M-2 / M-6 から
1〜2 年外れる（売り候補で「データ不足」）。危ないのは次の形で、**どれも例外が出ない**:

  - 前身の EPS を比率で直さずに比べる（1:1 でない株式移転で EPS 成長率が比率ぶんずれる）
  - VIEW が値を出している列まで書き換える
  - 新会社の 2 期目以降の行まで前身と比べ直す
  - 準備会社の通期（株式 1 株・資産 0）を前年の行として使う
  - M-1 まで埋まる・load_data の財務を書き換える
"""
import datetime
import inspect
import re
from collections import namedtuple
from unittest.mock import MagicMock, patch

import pytest

import plugins.macro_snapshots as ms
import scripts.momentum_gate as G
import scripts.run_daytime as rd
import succession_ledger as L
from plugins import get_plugin
from plugins.utils import coerce_params
from tests.panel_models import PANEL_MODELS

Row = namedtuple("Row", ["period_end", "rev_growth", "eps_growth", "delta_roe", "roe"])
D = datetime.date


def _row(pe, rev=None, eps=None, droe=None, roe=None):
    return Row(pe, rev, eps, droe, roe)


S = L.Succession("NEW", "OLD", 1.0, "2025-12-01", "test")


class TestLedger:
    def test_entries_are_well_formed(self):
        succ = [s.successor for s in L.SUCCESSIONS]
        assert len(succ) == len(set(succ)), "同じ新会社が2回ある"
        for s in L.SUCCESSIONS:
            assert re.fullmatch(r"E\d{5}", s.successor) and re.fullmatch(r"E\d{5}", s.predecessor)
            assert s.successor != s.predecessor
            assert s.ratio > 0
            assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", s.effective)
            assert s.source, f"{s.successor} の出典が空"

    def test_excluded_companies_are_not_linked(self):
        assert not {s.successor for s in L.SUCCESSIONS} & set(L.EXCLUDED)
        assert all(reason for reason in L.EXCLUDED.values())

    def test_shell_rows_are_iso_and_explained(self):
        for (ec, pe), reason in L.SHELL_ROWS.items():
            assert re.fullmatch(r"E\d{5}", ec) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", pe) and reason

    def test_ledger_codes_cover_both_sides_and_shells(self):
        codes = L.ledger_codes()
        assert {s.successor for s in L.SUCCESSIONS} <= codes
        assert {s.predecessor for s in L.SUCCESSIONS} <= codes
        assert {ec for ec, _ in L.SHELL_ROWS} <= codes

    def test_the_issue_case_is_linked(self):
        """#1465 の発端: 463A インテリックスHD（E40879）← 8940 インテリックス（E04036）。"""
        assert L.Succession("E40879", "E04036", 1.0, "2025-12-01",
                            next(s.source for s in L.SUCCESSIONS if s.successor == "E40879")) in L.SUCCESSIONS

    def test_ledger_does_not_import_the_db_or_scripts(self):
        imports = [ln for ln in inspect.getsource(L).splitlines() if ln.startswith(("import ", "from "))]
        assert not [ln for ln in imports if "database" in ln or "scripts" in ln], imports


class TestLinkSuccessions:
    # SUCCESSION_SOURCE_FIELDS の順（pl_revenue, pl_eps, roe）
    SOURCES = {("NEW", "2026-05-31"): (120.0, 50.0, 9.95), ("NEW", "2027-05-31"): (130.0, 60.0, 10.0),
               ("OLD", "2025-05-31"): (100.0, 40.0, 12.24), ("OLD", "2024-05-31"): (90.0, 10.0, 3.0)}

    def _fins(self):
        return {"NEW": [_row(D(2026, 5, 31)), _row(D(2027, 5, 31), 8.33, 20.0, 0.05)],
                "OLD": [_row(D(2024, 5, 31)), _row(D(2025, 5, 31), 11.11, 300.0, 9.24)]}

    def test_first_year_growth_uses_the_view_formula(self):
        out, n = ms.link_successions(self._fins(), self.SOURCES, [S], {})
        rec = out["NEW"][0]
        assert rec.rev_growth == 20.0          # (120/100 - 1) * 100
        assert rec.eps_growth == 25.0          # (50/40 - 1) * 100
        assert rec.delta_roe == round(9.95 - 12.24, 2)
        assert (n["rev_growth"], n["eps_growth"], n["delta_roe"]) == (1, 1, 1)

    def test_eps_is_converted_by_the_ratio(self):
        """前身 1 株に新会社 2 株なら、前身の EPS 40 円は新会社の 1 株あたり 20 円。"""
        out, _ = ms.link_successions(self._fins(), self.SOURCES, [S._replace(ratio=2.0)], {})
        assert out["NEW"][0].eps_growth == 150.0   # (50/20 - 1) * 100
        assert out["NEW"][0].rev_growth == 20.0    # 売上は株数に依らない

    def test_later_rows_and_present_values_are_kept(self):
        fins = self._fins()
        fins["NEW"][0] = fins["NEW"][0]._replace(rev_growth=1.5)
        out, n = ms.link_successions(fins, self.SOURCES, [S], {})
        assert out["NEW"][0].rev_growth == 1.5, "VIEW が出した値を書き換えた"
        assert out["NEW"][1] == fins["NEW"][1], "2 期目の行を前身と比べ直した"
        assert n["rev_growth"] == 0

    def test_originals_are_not_touched(self):
        fins = self._fins()
        ms.link_successions(fins, self.SOURCES, [S], {})
        assert fins["NEW"][0].rev_growth is None

    def test_no_predecessor_year_in_the_window_fills_nothing(self):
        """前身の直前の通期が無い（2 年前しか無い）ときは埋めない（253A・547A の今の形）。"""
        src = {k: v for k, v in self.SOURCES.items() if k != ("OLD", "2025-05-31")}
        out, n = ms.link_successions(self._fins(), src, [S], {})
        assert out["NEW"][0].rev_growth is None and sum(n[c] for c in ms.SUCCESSION_COLUMNS) == 0

    def test_zero_or_blank_values_leave_the_column_blank(self):
        src = dict(self.SOURCES)
        src[("OLD", "2025-05-31")] = (0.0, None, 12.24)
        out, _ = ms.link_successions(self._fins(), src, [S], {})
        assert out["NEW"][0].rev_growth is None and out["NEW"][0].eps_growth is None
        assert out["NEW"][0].delta_roe is not None

    def test_shell_row_is_dropped_and_the_next_growth_blanked(self):
        fins = {"X": [_row(D(2026, 3, 31), None, -100.0, 5.0), _row(D(2027, 3, 31), 10.0, -99.9, 3.0)]}
        out, n = ms.link_successions(fins, {}, [], {("X", "2026-03-31"): "shell"})
        assert [r.period_end for r in out["X"]] == [D(2027, 3, 31)]
        assert (out["X"][0].rev_growth, out["X"][0].eps_growth, out["X"][0].delta_roe) == (None, None, None)
        assert n["shell_dropped"] == 1

    def test_shell_row_is_not_the_successor_first_year(self):
        """新会社の最初の通期は準備会社の行を除いて数える。"""
        fins = {"NEW": [_row(D(2025, 5, 31)), _row(D(2026, 5, 31))]}
        src = dict(self.SOURCES)
        src[("NEW", "2025-05-31")] = (None, -1e8, None)
        out, n = ms.link_successions(fins, src, [S], {("NEW", "2025-05-31"): "shell"})
        assert [r.period_end for r in out["NEW"]] == [D(2026, 5, 31)]
        assert out["NEW"][0].rev_growth == 20.0


def _fin():
    vals = dict.fromkeys(ms.FIN_LOAD_FIELDS)
    vals.update(edinet_code="E40879", period_end=D(2026, 5, 31), per=12.0)
    return {"E40879": [ms._FinRow(**vals)]}


SOURCES_463A = {("E40879", "2026-05-31"): (58471441000.0, 196.64, 9.95),
                ("E04036", "2025-05-31"): (44793776000.0, 206.54, 12.24)}


class _Stop(Exception):
    pass


def _run_until_build(name: str, fin_by_co: dict) -> dict:
    plugin = get_plugin(name)
    params = coerce_params(plugin.params_schema(), {})
    seen: dict = {}

    def fake_build(prices_by_co, fin, *a, **k):
        seen["fin"] = fin
        raise _Stop

    module = f"plugins.{name}"
    with patch(f"{module}.load_data", return_value=({"E40879": [object()]}, fin_by_co, {})), \
         patch(f"{module}.preload_macro", return_value={}), \
         patch("plugins.macro_transformer._jax_env", return_value={}), \
         patch(f"{module}.build_snapshots", side_effect=fake_build), \
         patch("plugins.macro_snapshots.load_fill_sources", return_value={}), \
         patch("plugins.macro_snapshots.load_succession_sources", return_value=SOURCES_463A) as lss:
        with pytest.raises(_Stop):
            plugin.execute(params, MagicMock())
    seen["sources_read"] = lss.call_count
    return seen


class TestProduction:
    def test_production_is_on(self):
        """#1465 の決定（2026-12-18・ユーザー判断）: 共通域で差なし＝悪化しないので本番は埋める。

        `conftest.fin_succession_off` がテスト中は False へ差し替えるので、`ms.FIN_SUCCESSION` を読むと
        本番の値を確かめられない。定義の行をソースから読む。
        """
        import ast
        import inspect
        tree = ast.parse(inspect.getsource(ms))
        values = [n.value.value for n in ast.walk(tree)
                  if isinstance(n, ast.Assign) and any(
                      isinstance(t, ast.Name) and t.id == "FIN_SUCCESSION" for t in n.targets)]
        assert values == [True]

    def test_filled_columns_are_model_features(self):
        assert set(ms.SUCCESSION_COLUMNS) <= set(ms.M2_M6_DEFAULT_FIN_FEATURES)

    @pytest.mark.parametrize("name", PANEL_MODELS)
    def test_panel_models_get_the_linked_financials_when_on(self, name, monkeypatch):
        monkeypatch.setattr(ms, "FIN_SUCCESSION", True)
        fin = _fin()
        seen = _run_until_build(name, fin)
        rec = seen["fin"]["E40879"][0]
        assert rec.rev_growth == round((58471441000.0 / 44793776000.0 - 1) * 100, 2)
        assert rec.eps_growth == round((196.64 / 206.54 - 1) * 100, 2)
        assert fin["E40879"][0].rev_growth is None, "load_data の財務を書き換えた"
        assert seen["sources_read"] == 1

    def test_m1_is_not_linked(self, monkeypatch):
        monkeypatch.setattr(ms, "FIN_SUCCESSION", True)
        fin = _fin()
        seen = _run_until_build("macro_risk_return", fin)
        assert seen["fin"] is fin and seen["sources_read"] == 0

    @pytest.mark.parametrize("name", PANEL_MODELS)
    def test_off_reads_nothing(self, name):
        seen = _run_until_build(name, _fin())
        assert seen["sources_read"] == 0
        assert seen["fin"]["E40879"][0].rev_growth is None


class TestGateMode:
    def test_two_conditions_with_production_as_base(self):
        conds = G.build_conditions(fin_succession=True)
        assert list(conds) == ["split", "linked"]
        # 分母は本番（2026-12-18 から linked・#1465）。モジュールの import 時の値から取るので conftest の差し替えは効かない
        assert G.base_of(conds) == G.FIN_SUCCESSION_BASE_COND == "linked"
        assert conds["split"]._replace(fin_succession=True) == conds["linked"]

    def test_mode_name_and_suffix(self):
        assert G.mode_of(fin_succession=True) == "fin_succession"
        assert G.MODE_SUFFIX["fin_succession"] == "_fin_succession"
        assert "fin_succession" in G._AXIS_VERDICTS

    def test_cannot_be_combined_with_other_modes(self):
        with pytest.raises(ValueError, match="--fin-succession"):
            G.build_conditions(fin_succession=True, fin_fill=True)

    def test_m1_never_links(self):
        c = G.build_conditions(fin_succession=True)["linked"]
        assert G.fin_source_key(c, "m1")[4] is False
        assert G.fin_source_key(c, "gbdt")[4] is True

    def test_nothing_linked_stops(self):
        # E/P の差し替えは空の財務で先に止まるので切る（止まる理由を前年比の側に絞る）
        conds = {k: c._replace(earnings_yield=False) for k, c in G.build_conditions(fin_succession=True).items()}
        with pytest.raises(SystemExit, match="前年比"):
            G.build_fin_sources(conds, ["gbdt"], {"annual": {}}, {}, {}, {})

    def test_main_reads_sources_only_when_needed(self):
        src = inspect.getsource(G.main)
        assert "load_succession_sources(db)" in src
        assert "fin_source_key(c, MODEL_SPECS[m][2])[4]" in src
        assert "ey_sources, succession_sources," in src

    def test_daytime_job_runs_the_mode_alone(self):
        job = rd.JOBS["gate:fin-succession"]
        assert "--fin-succession" in job.argv and job.parallel_sensitive is True
        assert "--smoke" not in job.argv and job.argv[job.argv.index("--stride") + 1] == "1"
