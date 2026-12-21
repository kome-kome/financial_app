"""tests/test_short_period.py — 12か月でない決算（決算期変更）の扱い（Issue #1473）。

キャストリコ（6695）の 2026年3月期は 2025-11-01〜2026-03-31 の5か月分で、前期の12か月分と並べると
売上が6割減ったように見え、業種別OLSでは1年分の株価に5か月分の EPS を当てていた。ここが縛るのは:

1. 月数は 1 つ前の通期の期末日との日数から出す（12か月の幅・不明の扱い・途中の年の欠け）
2. sector_ols の当日回帰は 12 か月でない最新決算を学習から外し、前回までの乖離率を消す（「—」）
3. 企業詳細 API は通期行ごとに月数を返す
4. 画面の売上成長率は年換算どうしで見せ、印を付ける。スクリーナーも同じ値で比べる（#1520）
"""
import asyncio
import os
import re
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("APP_SECRET_KEY", "test-secret-key")

import serializers  # noqa: E402
from database import (  # noqa: E402
    RegressionResult, annual_month_pairs, annual_period_months, is_short_period, period_months_from_days,
    upsert_regression_results_batch,
)

ROOT = Path(__file__).resolve().parents[1]


class TestPeriodMonthsFromDays:
    @pytest.mark.parametrize("days, months", [
        (365, 12), (366, 12), (350, 12), (380, 12),   # 12 か月の幅（期末が月末でない社・閏年）
        (151, 5),                                      # 6695: 2025-10-31 → 2026-03-31
        (275, 9), (334, 11), (349, 11), (381, 13), (426, 14), (518, 17), (549, 18),
    ])
    def test_months(self, days, months):
        assert period_months_from_days(days) == months

    @pytest.mark.parametrize("days", [None, 0, -3, 550, 1096, 2191])
    def test_unknown(self, days):
        # 前の通期が無い・日数が 0 以下（データの異常）・18か月超（途中の年が抜けているだけ）は判定しない
        assert period_months_from_days(days) is None

    @pytest.mark.parametrize("days", [1, 8, 27])
    def test_under_one_month_is_a_short_period(self, days):
        # 1か月未満は 0＝短い決算（#1483）。9444 トーシンHD（E05137）は 2026-05-01〜05-08 の 8 日間を
        # 1 事業年度とする本物の有価証券報告書（S100Z3JM）を出しており、12 か月扱いだと 8 日分の売上が
        # 1 年分として業種別OLS に入っていた
        assert period_months_from_days(days) == 0
        assert is_short_period(period_months_from_days(days))

    def test_the_month_boundary(self):
        assert period_months_from_days(28) == 1

    def test_unknown_is_treated_as_full_year(self):
        assert not is_short_period(None)
        assert not is_short_period(12)
        assert is_short_period(5) and is_short_period(14)


class TestAnnualPeriodMonths:
    def test_uses_previous_period_end_not_year(self, db, make_fin):
        # 決算期変更の年は同じ year に通期が2行ある（2901 ウェルディッシュ: 2025-03-31 と 2025-08-31）
        db.add_all([
            make_fin(edinet_code="E00471", year=2024, period_end="2024-03-31"),
            make_fin(edinet_code="E00471", year=2025, period_end="2025-03-31"),
            make_fin(edinet_code="E00471", year=2025, period_end="2025-08-31"),
            make_fin(edinet_code="E00471", year=2026, period_end="2025-09-30", period_type="H1"),
        ])
        db.commit()
        m = annual_period_months(db)
        assert m[("E00471", date(2024, 3, 31))] is None        # 前が無い
        assert m[("E00471", date(2025, 3, 31))] == 12
        assert m[("E00471", date(2025, 8, 31))] == 5
        # 半期の行は数えない
        assert ("E00471", date(2025, 9, 30)) not in m

    def test_filter_by_company(self, db, make_fin):
        db.add_all([
            make_fin(edinet_code="E33345", year=2025, period_end="2025-10-31"),
            make_fin(edinet_code="E33345", year=2026, period_end="2026-03-31"),
            make_fin(edinet_code="E00001", year=2026, period_end="2026-03-31"),
        ])
        db.commit()
        assert annual_period_months(db, "E33345") == {
            ("E33345", date(2025, 10, 31)): None, ("E33345", date(2026, 3, 31)): 5}


def _seed_sector(db, make_fin, n=12):
    """test_sector_ols.py と同じ形の 1 業種 n 社（2023-03-31 期）。"""
    for i in range(1, n + 1):
        bps = 800.0 + 50.0 * i + (i % 4) * 10.0
        db.add(make_fin(
            edinet_code=f"E{i:05d}", industry="情報・通信業",
            pl_revenue=1.0e9 + 1.0e8 * i, pl_gross_profit=4.0e8 + 5.0e7 * i + (i % 3) * 1.0e7,
            pl_operating_profit=1.0e8 + 2.0e7 * i + (i % 3) * 5.0e6,
            pl_net_income=5.0e7 + 1.0e7 * i - (i % 2) * 3.0e6,
            bs_total_assets=2.0e9 + 1.0e8 * i + (i % 4) * 5.0e7,
            bs_total_liabilities=1.0e9 + 5.0e7 * i + (i % 3) * 2.0e7,
            bs_total_equity=bps * (1.0e6 + 5.0e4 * i), bs_bps=bps,
            pl_eps=80.0 + 5.0 * i + (i % 3) * 3.0, dps=20.0 + 2.0 * i,
            cf_operating_cf=1.2e8 + 1.5e7 * i + (i % 5) * 2.0e6,
            cf_free_cf=8.0e7 + 1.0e7 * i + (i % 4) * 1.5e6,
            stock_price=1500.0 + 100.0 * i + (i % 3) * 50.0,
            market_cap=1000.0 + 200.0 * i + (i % 3) * 50.0,
        ))
    db.commit()


class TestSectorOlsExcludesShortPeriods:
    def test_short_latest_period_is_not_fitted_and_its_gap_is_removed(self, db, make_fin):
        from plugins import execute_plugin
        from plugins.sector_ols import plugin
        _seed_sector(db, make_fin, n=13)
        # E00001 は前の通期が 2022-10-31 → 最新の 2023-03-31 期は5か月。E00002 は前期が12か月前
        db.add_all([make_fin(edinet_code="E00001", year=2022, period_end="2022-10-31"),
                    make_fin(edinet_code="E00002", year=2022, period_end="2022-03-31")])
        # 前回までの実行が残した乖離率（消えて「—」になるべき）
        upsert_regression_results_batch(db, [{
            "edinet_code": "E00001", "year": 2023, "period_end": date(2023, 3, 31),
            "predicted_market_cap": 1.0, "gap_ratio": 731.81, "model": "ridge", "sector": "情報・通信業"}])
        db.commit()

        res = asyncio.run(execute_plugin(plugin, {}, db))

        assert res["n_excluded_short_period"] == 1
        assert res["excluded_short_period"] == [{"edinet_code": "E00001", "year": 2023, "months": 5}]
        fitted = {r.edinet_code for r in db.query(RegressionResult).all()}
        assert "E00001" not in fitted                 # 古い乖離率も残らない
        assert "E00002" in fitted and len(fitted) == 12
        assert all(p["sec_code"] != "E00001" for p in res["results"])

    def test_an_eight_day_latest_period_is_not_fitted(self, db, make_fin):
        # 9444 トーシンHD（E05137）の形: 前の通期から 8 日後に期末の通期（#1483）
        from plugins import execute_plugin
        from plugins.sector_ols import plugin
        _seed_sector(db, make_fin, n=13)
        db.add(make_fin(edinet_code="E00003", year=2023, period_end="2023-03-23"))
        db.commit()

        res = asyncio.run(execute_plugin(plugin, {}, db))

        assert res["excluded_short_period"] == [{"edinet_code": "E00003", "year": 2023, "months": 0}]
        assert "E00003" not in {r.edinet_code for r in db.query(RegressionResult).all()}

    def test_twelve_month_companies_are_unchanged(self, db, make_fin):
        # 12 か月の社だけなら、除外の有無で結果は変わらない（前期の行を足しても同じ）
        from plugins import execute_plugin
        from plugins.sector_ols import plugin
        _seed_sector(db, make_fin, n=12)
        before = asyncio.run(execute_plugin(plugin, {}, db))
        for i in range(1, 13):
            db.add(make_fin(edinet_code=f"E{i:05d}", year=2022, period_end="2022-03-31"))
        db.commit()
        after = asyncio.run(execute_plugin(plugin, {}, db))
        assert after["n_excluded_short_period"] == 0
        key = lambda rs: sorted((r["sec_code"], r["gap_ratio"]) for r in rs)  # noqa: E731
        assert key(before["results"]) == key(after["results"])


class TestFinancialsEndpoint:
    def test_records_carry_period_months(self, db, make_fin, make_metric):
        import api
        from fastapi.testclient import TestClient
        for y, pe in ((2025, "2025-10-31"), (2026, "2026-03-31")):
            db.add(make_fin(edinet_code="E33345", year=y, period_end=pe))
            db.add(make_metric(edinet_code="E33345", year=y, period_end=pe))
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        try:
            body = TestClient(api.app).get("/api/financials/E33345").json()
        finally:
            api.app.dependency_overrides.clear()
        assert [(r["year"], r["period_months"]) for r in body["records"]] == [(2025, None), (2026, 5)]

    def test_same_year_rows_are_ordered_by_period_end(self, db, make_fin, make_metric):
        # 2901 ウェルディッシュ: 2025 年に 3 月期（12か月）と 8 月期（5か月）。画面は最後の行を「最新」に使う
        import api
        from fastapi.testclient import TestClient
        for y, pe in ((2024, "2024-03-31"), (2025, "2025-08-31"), (2025, "2025-03-31")):
            db.add(make_fin(edinet_code="E00471", year=y, period_end=pe))
            db.add(make_metric(edinet_code="E00471", year=y, period_end=pe))
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        try:
            body = TestClient(api.app).get("/api/financials/E00471").json()
        finally:
            api.app.dependency_overrides.clear()
        assert [(r["period_end"], r["period_months"]) for r in body["records"]] == [
            ("2024-03-31", None), ("2025-03-31", 12), ("2025-08-31", 5)]


class TestDisplayGrowth:
    """画面の売上成長率は年換算どうしで見せ、印を付ける（#1520）。VIEW の値（予測の入力）は変えない。"""

    @pytest.mark.parametrize("months,prev,growth,expected", [
        (5, None, -60.47, (-5.13, "5か月決算・年換算")),            # 6695 の 2026 年 3 月期
        (12, 5, 140.0, (0.0, "前期5か月・年換算")),                 # 短い期の翌年
        (15, 12, 25.0, (0.0, "15か月決算・年換算")),                # 長い決算
        (6, 9, 0.0, (50.0, "6か月決算・前期9か月・年換算")),
        (0, 12, -97.0, (None, "1か月未満の決算")),                  # 9444 の 8 日間の決算（#1483）
        (12, 0, 4000.0, (None, "前期1か月未満")),
        (5, None, None, (None, "5か月決算")),                       # 前の期の売上が無い
    ])
    def test_odd_periods(self, months, prev, growth, expected):
        assert serializers.display_growth(growth, months, prev) == expected

    @pytest.mark.parametrize("months,prev", [(12, 12), (12, None), (None, None), (None, 12)])
    @pytest.mark.parametrize("growth", [12.34, -0.01, 0.0, None, 1.23456789])
    def test_full_years_are_returned_as_is(self, months, prev, growth):
        assert serializers.display_growth(growth, months, prev) == (growth, None)


class TestRecentPeriods:
    """`recent` と社の一覧は、読む行を減らすだけで、残った期の答えを変えない。"""

    def _seed(self, db, make_fin):
        for pe in ("2022-03-31", "2023-03-31", "2024-03-31", "2024-08-31", "2025-08-31"):
            db.add(make_fin(edinet_code="E00001", year=int(pe[:4]), period_end=pe))
        for pe in ("2024-03-31", "2025-03-31"):
            db.add(make_fin(edinet_code="E00002", year=int(pe[:4]), period_end=pe))
        db.commit()

    def test_three_periods_are_enough_for_the_latest_pair(self, db, make_fin):
        self._seed(db, make_fin)
        full, recent = annual_period_months(db), annual_period_months(db, recent=3)
        assert len(full) == 7 and len(recent) == 5
        for ec, pe in (("E00001", date(2025, 8, 31)), ("E00002", date(2025, 3, 31))):
            assert annual_month_pairs(recent)[(ec, pe)] == annual_month_pairs(full)[(ec, pe)]
        assert annual_month_pairs(recent)[("E00001", date(2025, 8, 31))] == (12, 5)

    def test_a_list_of_codes(self, db, make_fin):
        self._seed(db, make_fin)
        assert annual_period_months(db, ["E00002"]) == annual_period_months(db, "E00002")
        assert annual_period_months(db, []) == {}


class TestGrowthOnTheScreens:
    """12 か月決算の社は今までどおり、短い決算の社だけ年換算した値と印が出る。"""

    @pytest.fixture
    def client(self, db, make_fin, make_metric):
        import api
        from fastapi.testclient import TestClient
        # (社, 年, 期末, VIEW の売上成長率)。E33345 は 5 か月決算、E00003 は 8 日間の決算
        for ec, y, pe, g in (("E33345", 2025, "2025-10-31", None), ("E33345", 2026, "2026-03-31", -60.47),
                             ("E00001", 2025, "2025-03-31", 3.0), ("E00001", 2026, "2026-03-31", -8.0),
                             ("E00002", 2025, "2025-03-31", 1.0), ("E00002", 2026, "2026-03-31", 7.77),
                             ("E00003", 2026, "2026-04-30", 2.0), ("E00003", 2026, "2026-05-08", 9999.0)):
            db.add(make_fin(edinet_code=ec, year=y, period_end=pe))
            db.add(make_metric(edinet_code=ec, year=y, period_end=pe, rev_growth=g, z_roe=1.0))
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        yield TestClient(api.app)
        api.app.dependency_overrides.clear()

    def _screen(self, client, **body):
        r = client.post("/api/screen", json=body)
        assert r.status_code == 200, r.text
        return [x["edinet_code"] for x in r.json()["results"]]

    def test_financials(self, client):
        pl = client.get("/api/financials/E33345").json()["records"][-1]["pl"]
        assert (pl["rev_growth"], pl["rev_growth_display"], pl["rev_growth_note"]) == (-60.47, -5.13, "5か月決算・年換算")
        pl = client.get("/api/financials/E00001").json()["records"][-1]["pl"]
        assert (pl["rev_growth"], pl["rev_growth_display"], pl["rev_growth_note"]) == (-8.0, -8.0, None)

    def test_recommend(self, client):
        r = client.post("/api/recommend", json={"weights": {"z_roe": 1.0}, "min_coverage": 0.0})
        assert r.status_code == 200, r.text
        got = {x["edinet_code"]: (x["rev_growth"], x["rev_growth_display"], x["rev_growth_note"])
               for x in r.json()["results"]}
        assert got == {"E33345": (-60.47, -5.13, "5か月決算・年換算"), "E00001": (-8.0, -8.0, None),
                       "E00002": (7.77, 7.77, None), "E00003": (9999.0, None, "1か月未満の決算")}

    def test_the_screener_compares_the_value_on_the_screen(self, client):
        # E33345 は −60.47 のままなら外れ、年換算の −5.13 なら残る。E00003 は比べられないので残さない
        assert self._screen(client, min_rev_growth=-6.0) == ["E00002", "E33345"]
        assert self._screen(client, min_rev_growth=-5.0) == ["E00002"]
        assert self._screen(client) == ["E00001", "E00002", "E00003", "E33345"], "条件なしの結果が変わった"

    def test_the_screener_limit_holds_after_the_recheck(self, client):
        """多めに取った分で件数が増えたり、外した分だけ減ったりしない。"""
        assert self._screen(client, min_rev_growth=-6.0, limit=1) == ["E00002"]
        assert self._screen(client, min_rev_growth=-9.0, limit=2) == ["E00001", "E00002"]
        assert self._screen(client, min_rev_growth=-9.0, limit=3) == ["E00001", "E00002", "E33345"]


def test_the_screens_read_the_display_value():
    """画面が VIEW の生の前年比へ戻ると、短い決算だけ誤った値が出て、失敗としては現れない（#1520）。"""
    js = {n: (ROOT / "static" / "js" / f"{n}.js").read_text(encoding="utf-8") for n in ("analysis", "collection")}
    assert "fmtPct(r.rev_growth_display)" in js["analysis"] and "fmtPct(r.pl.rev_growth_display)" in js["collection"]
    for name, text in js.items():
        assert not re.search(r"\br\.(pl\??\.)?rev_growth\b", text), f"{name}.js が生の rev_growth を読んでいる"
        assert "rev_growth_note" in text, f"{name}.js が印を出していない"
