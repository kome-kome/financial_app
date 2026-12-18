"""tests/test_fin_period_gate.py — 12 か月でない決算の扱いを測る `--fin-period`（Issue #1478）。

決算期を変えた年の短い（長い）決算は VIEW で 1 年分として計算され、6695 キャストリコの売上の前年比は 5 か月分を
12 か月分と比べて −60% 近くに出る。採用の本番の変更は VIEW の SQL なので、ここで縛るのは計測の側だけ:

1. 成長率は年換算どうしの比に直る（VIEW の値 g と月数だけで計算する）
2. 12 か月でない行の ROE 系の Zスコアは空欄、12 か月の行と月数が判定できない行は触らない
3. ゲートの条件・分母・鍵・止まり方・内訳・日中キューの Job
"""
import datetime
import inspect
from collections import namedtuple

import pytest

import scripts.momentum_gate as G
import scripts.run_daytime as rd

D = datetime.date
R = namedtuple("R", "edinet_code period_end rev_growth eps_growth z_roe z_roe_sec delta_roe cf_ratio")


def _r(ec, pe, rev=10.0, eps=20.0, z=0.5, zs=0.4, d=1.0, cf=8.0):
    return R(ec, pe, rev, eps, z, zs, d, cf)


def _months(rows):
    """{(ec, 期末日): 月数} から `period_month_sources` の形を作る。"""
    return G.period_month_sources(rows)


class TestMonthSources:
    def test_previous_is_by_period_end(self):
        m = _months({("A", D(2024, 3, 31)): None, ("A", D(2024, 8, 31)): 5, ("A", D(2025, 8, 31)): 12})
        assert m == {("A", "2024-03-31"): (None, None), ("A", "2024-08-31"): (5, None),
                     ("A", "2025-08-31"): (12, 5)}


class TestAdjustPeriodRows:
    def test_short_period_growth_is_annualized(self):
        # 6695 と同じ形: 前期は判定できない（12 か月扱い）、今期 5 か月、売上 −60.47% → 年換算で −5.13%
        m = _months({("A", D(2025, 10, 31)): None, ("A", D(2026, 3, 31)): 5})
        fin = {"A": [_r("A", D(2025, 10, 31), rev=None), _r("A", D(2026, 3, 31), rev=-60.47)]}
        out, n = G.adjust_period_rows(fin, m)
        assert out["A"][1].rev_growth == round(((1 - 0.6047) * 12 / 5 - 1) * 100, 2) == -5.13
        assert n["rev_growth"] == 1

    def test_year_after_a_short_period_is_annualized_too(self):
        m = _months({("A", D(2024, 3, 31)): None, ("A", D(2024, 8, 31)): 5, ("A", D(2025, 8, 31)): 12})
        fin = {"A": [_r("A", D(2024, 3, 31)), _r("A", D(2024, 8, 31)), _r("A", D(2025, 8, 31), rev=140.0, eps=100.0)]}
        out, _ = G.adjust_period_rows(fin, m)
        assert out["A"][2].rev_growth == 0.0          # 2.4 倍 × 5/12 = 1.0
        assert out["A"][2].eps_growth == round((2.0 * 5 / 12 - 1) * 100, 2)

    def test_roe_z_scores_blank_only_on_the_short_row(self):
        m = _months({("A", D(2024, 3, 31)): None, ("A", D(2024, 8, 31)): 5, ("A", D(2025, 8, 31)): 12})
        fin = {"A": [_r("A", D(2024, 3, 31)), _r("A", D(2024, 8, 31)), _r("A", D(2025, 8, 31))]}
        out, n = G.adjust_period_rows(fin, m)
        short, after = out["A"][1], out["A"][2]
        assert (short.z_roe, short.z_roe_sec, short.delta_roe) == (None, None, None)
        # 翌年は z_roe が 12 か月どうしの比較なので残し、短い期との差になる delta_roe だけ空欄
        assert (after.z_roe, after.z_roe_sec, after.delta_roe) == (0.5, 0.4, None)
        assert short.cf_ratio == 8.0                  # 営業CF÷売上は月数が打ち消すので触らない
        assert n == {"rev_growth": 2, "eps_growth": 2, "z_roe": 1, "z_roe_sec": 1, "delta_roe": 2}

    def test_full_years_and_unknown_months_are_untouched(self):
        m = _months({("A", D(2024, 3, 31)): None, ("A", D(2025, 3, 31)): 12})
        fin = {"A": [_r("A", D(2024, 3, 31)), _r("A", D(2025, 3, 31))], "B": [_r("B", D(2025, 3, 31))]}
        out, n = G.adjust_period_rows(fin, m)
        assert out == fin and sum(n.values()) == 0

    def test_zero_month_period_keeps_growth(self):
        """8 日間の決算（0 か月・#1483）は割れないので成長率は触らず、ROE 系だけ空欄。"""
        m = _months({("A", D(2026, 4, 30)): 12, ("A", D(2026, 5, 8)): 0})
        fin = {"A": [_r("A", D(2026, 4, 30)), _r("A", D(2026, 5, 8), rev=-97.0)]}
        out, _ = G.adjust_period_rows(fin, m)
        assert out["A"][1].rev_growth == -97.0 and out["A"][1].z_roe is None

    def test_input_is_not_mutated(self):
        m = _months({("A", D(2025, 10, 31)): None, ("A", D(2026, 3, 31)): 5})
        fin = {"A": [_r("A", D(2025, 10, 31)), _r("A", D(2026, 3, 31))]}
        before = {k: list(v) for k, v in fin.items()}
        G.adjust_period_rows(fin, m)
        assert fin == before


class TestGateMode:
    def test_two_conditions_with_production_as_base(self):
        conds = G.build_conditions(fin_period=True)
        assert list(conds) == ["as_is", "adjusted"]
        assert G.base_of(conds) == G.FIN_PERIOD_BASE_COND == "as_is"
        for other in (G.FIN_FILL_CONDS, G.FIN_NAN_CONDS, G.FIN_STRUCTURAL_CONDS, G.FIN_SUCCESSION_CONDS):
            assert not set(conds) & set(other)
        assert conds["as_is"]._replace(fin_period=True) == conds["adjusted"]

    def test_mode_name_and_suffix(self):
        assert G.mode_of(fin_period=True) == "fin_period"
        assert G.MODE_SUFFIX["fin_period"] == "_fin_period"
        assert "fin_period" in G._AXIS_VERDICTS

    def test_cannot_be_combined_with_other_modes(self):
        with pytest.raises(ValueError, match="--fin-period"):
            G.build_conditions(fin_period=True, fin_structural=True)

    def test_m1_is_never_adjusted(self):
        c = G.build_conditions(fin_period=True)["adjusted"]
        assert G.fin_source_key(c, "m1")[6] is False
        assert G.fin_source_key(c, "gbdt")[6] is True

    def test_adjusts_the_panel_financials(self):
        conds = {k: c._replace(earnings_yield=False, fin_fill=False, fin_succession=False, fin_structural=False)
                 for k, c in G.build_conditions(fin_period=True).items()}
        m = _months({("A", D(2025, 10, 31)): None, ("A", D(2026, 3, 31)): 5})
        fins = {"A": [_r("A", D(2025, 10, 31)), _r("A", D(2026, 3, 31))]}
        srcs, _n, _f = G.build_fin_sources(conds, ["gbdt"], {"annual": fins}, {}, {}, {}, m)
        assert srcs[G.fin_source_key(conds["adjusted"], "gbdt")]["A"][1].z_roe is None
        assert srcs[G.fin_source_key(conds["as_is"], "gbdt")]["A"][1].z_roe == 0.5

    def test_nothing_adjusted_stops(self):
        conds = {k: c._replace(earnings_yield=False, fin_fill=False, fin_succession=False, fin_structural=False)
                 for k, c in G.build_conditions(fin_period=True).items()}
        with pytest.raises(SystemExit, match="12 か月でない"):
            G.build_fin_sources(conds, ["gbdt"], {"annual": {"A": [_r("A", D(2025, 3, 31))]}}, {}, {}, {}, {})

    def test_group_labels(self):
        m = _months({("A", D(2025, 3, 31)): 12, ("B", D(2025, 8, 31)): 5})
        groups = G.period_groups(m)
        assert groups == {"B": "period:odd"}
        assert G.period_group_labels({"2025-12": ["A", "B"]}, groups) == {
            ("2025-12", "A"): ["period:none"], ("2025-12", "B"): ["period:odd"]}

    def test_main_reads_months_and_prints_the_breakdown(self):
        src = inspect.getsource(G.main)
        assert "period_month_sources(annual_period_months(db))" in src
        assert 'if mode == "fin_period":' in src and "period_group_labels(ids, groups)" in src

    def test_daytime_job_runs_the_mode_alone(self):
        job = rd.JOBS["gate:fin-period"]
        assert "--fin-period" in job.argv and job.parallel_sensitive is True
        assert "--smoke" not in job.argv and job.argv[job.argv.index("--stride") + 1] == "1"
