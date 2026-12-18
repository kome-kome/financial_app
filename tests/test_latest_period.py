"""tests/test_latest_period.py — 各社の最新の通期を 1 行に絞る（Issue #1479）。

決算期を変えた社は同じ年度に期末違いの通期が 2 行ある（2901 ウェルディッシュ E00471 の 2025 年度は
2025-03-31 と 2025-08-31）。`latest_year_subq` を年度だけで結合すると古い期の行も「最新」として読まれ、
回帰・ランキングに同じ社が 2 行並ぶ。ここが縛るのは:

1. `latest_year_subq` は `max_period_end` を返し、年度と期末日の両方で結合すると新しい期の 1 行だけになる
2. 業種別OLS の当日回帰は古い期の行を学習に入れない（短い新しい期は #1473 の規則で外れる）
3. 本番コードの `<サブクエリ>.c.max_year` の結合は、すべて `max_period_end` でも結合している（業種別OLS の時点再現の
   `visible` を含む・#1484）
4. 時点再現（`period_end_until`）も、決算期を変えた社を新しい期の 1 行だけ読む（#1484）
"""
import asyncio
import os
import re
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("APP_SECRET_KEY", "test-secret-key")

from database import FinancialMetric, FinancialRecord, RegressionResult, latest_year_subq  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def _latest_rows(db, model, **kw):
    subq = latest_year_subq(db, model, **kw)
    q = db.query(model.edinet_code, model.period_end).join(
        subq, (model.edinet_code == subq.c.edinet_code)
        & (model.year == subq.c.max_year)
        & (model.period_end == subq.c.max_period_end))
    if kw.get("period_type"):
        q = q.filter(model.period_type == kw["period_type"])
    return sorted((ec, pe) for ec, pe in q.all())


class TestLatestYearSubq:
    def test_two_annual_rows_in_one_year_give_the_newer(self, db, make_fin):
        db.add_all([
            make_fin(edinet_code="E00471", year=2024, period_end="2024-03-31"),
            make_fin(edinet_code="E00471", year=2025, period_end="2025-03-31"),
            make_fin(edinet_code="E00471", year=2025, period_end="2025-08-31"),
            make_fin(edinet_code="E00001", year=2025, period_end="2025-03-31"),
        ])
        db.commit()
        assert _latest_rows(db, FinancialRecord, period_type="annual") == [
            ("E00001", date(2025, 3, 31)), ("E00471", date(2025, 8, 31))]

    def test_a_newer_half_year_row_does_not_win(self, db, make_fin):
        # 期種で絞れば、新しい H1 の期末日が max_period_end に選ばれて annual が消えることはない（#436 と同型）
        db.add_all([
            make_fin(edinet_code="E00001", year=2025, period_end="2025-03-31"),
            make_fin(edinet_code="E00001", year=2026, period_end="2025-09-30", period_type="H1"),
        ])
        db.commit()
        assert _latest_rows(db, FinancialRecord, period_type="annual") == [("E00001", date(2025, 3, 31))]

    def test_metric_view_side(self, db, make_metric):
        db.add_all([
            make_metric(edinet_code="E00471", year=2025, period_end="2025-03-31", gap_ratio=40.0),
            make_metric(edinet_code="E00471", year=2025, period_end="2025-08-31", gap_ratio=None),
        ])
        db.commit()
        assert _latest_rows(db, FinancialMetric) == [("E00471", date(2025, 8, 31))]


def _sector_values(i):
    """test_short_period.py と同じ形の 1 社ぶんの値（回帰に入る列をすべて埋める）。"""
    bps = 800.0 + 50.0 * i + (i % 4) * 10.0
    return dict(
        industry="情報・通信業",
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
    )


def _seed_sector(db, make_fin, n=12):
    """1 業種 n 社（2023-03-31 期）。"""
    for i in range(1, n + 1):
        db.add(make_fin(edinet_code=f"E{i:05d}", **_sector_values(i)))
    db.commit()


class TestSectorOlsReadsOnlyTheNewerPeriod:
    def test_the_older_period_of_the_same_year_is_not_fitted(self, db, make_fin):
        from plugins import execute_plugin
        from plugins.sector_ols import plugin
        _seed_sector(db, make_fin, n=13)
        # E00001 は 2023 年度に 2022-10-31 期（12 か月）と 2023-03-31 期（5 か月）を持つ＝決算期変更。
        # 年度だけで結合すると 2022-10-31 の行も「最新」として学習に入り、乖離率が出続けていた
        # 古い期の行も回帰に入る値をすべて持つ（値が欠けていると、直す前でも回帰に入らずテストが空振りする）
        db.add_all([make_fin(edinet_code="E00001", year=2022, period_end="2021-10-31", **_sector_values(1)),
                    make_fin(edinet_code="E00001", year=2023, period_end="2022-10-31", **_sector_values(1))])
        db.commit()

        res = asyncio.run(execute_plugin(plugin, {}, db))

        rows = [(r.edinet_code, r.period_end) for r in db.query(RegressionResult).all()]
        assert ("E00001", date(2022, 10, 31)) not in rows     # 古い期は回帰に入らない
        assert ("E00001", date(2023, 3, 31)) not in rows      # 新しい期は 5 か月で外れる（#1473）
        assert len(rows) == 12 and len({ec for ec, _ in rows}) == 12
        assert res["n_excluded_short_period"] == 1

    def test_companies_with_one_row_per_year_are_unchanged(self, db, make_fin):
        from plugins import execute_plugin
        from plugins.sector_ols import plugin
        _seed_sector(db, make_fin, n=12)
        res = asyncio.run(execute_plugin(plugin, {}, db))
        assert len(res["results"]) == 12
        assert db.query(RegressionResult).count() == 12


class TestEveryLatestJoinUsesThePeriodEnd:
    """`<サブクエリ>.c.max_year` で結合する本番コードは、`max_period_end` でも結合する（#1479・#1484）。

    書き忘れても例外は出ず、決算期を変えた社だけが古い期の行と 2 行で読まれる。サブクエリの名前（`subq`・
    `visible` など）に依らず探す——#1479 の時点では `subq` だけを探し、業種別OLS の時点再現の `visible` が漏れていた。
    """

    def test_all_joins(self):
        files = [p for p in ROOT.rglob("*.py")
                 if not {"tests", ".claude", "venv", ".venv", "node_modules"} & set(p.relative_to(ROOT).parts)]
        missing = []
        for p in files:
            src = p.read_text(encoding="utf-8")
            for m in re.finditer(r"\b\w+\.c\.max_year\b", src):
                window = src[m.start(): m.start() + 200]
                if "max_period_end" not in window:
                    line = src.count("\n", 0, m.start()) + 1
                    missing.append(f"{p.relative_to(ROOT)}:{line}")
        assert missing == [], "max_period_end でも結合していない: " + ", ".join(missing)


class TestAsofPathReadsOnlyTheNewerPeriod:
    """業種別OLS の時点再現（`period_end_until`・バックテストの開始日・#1248）も新しい期の 1 行だけを読む（#1484）。

    直す前は年度だけで結合して 2 行を読み、`sector_gap_asof.asof_records` が期末日の新しい行を選び直していた
    ＝結果は同じ。ここでは読み込みが約束どおり 1 社 1 行であることと、選び直した後の行が変わらないことを縛る。
    """

    def _seed(self, db, make_fin):
        _seed_sector(db, make_fin, n=12)
        db.add_all([make_fin(edinet_code="E00001", year=2022, period_end="2021-10-31", **_sector_values(1)),
                    make_fin(edinet_code="E00001", year=2023, period_end="2022-10-31", **_sector_values(1))])
        db.commit()

    def test_loader_returns_one_row_per_company(self, db, make_fin):
        from plugins.sector_ols import plugin
        self._seed(db, make_fin)
        rows = plugin._load_records(db, None, [], period_end_until=date(2023, 6, 30))
        e1 = sorted(str(r.period_end) for r in rows if r.edinet_code == "E00001")
        assert e1 == ["2023-03-31"]
        assert len(rows) == 12

    def test_before_the_newer_period_the_older_one_is_read(self, db, make_fin):
        """新しい期の期末より前の日なら、その時点の最新（古い期）を読む＝未来の行を使わない。"""
        from plugins.sector_ols import plugin
        self._seed(db, make_fin)
        rows = plugin._load_records(db, None, [], period_end_until=date(2022, 12, 31))
        assert [str(r.period_end) for r in rows if r.edinet_code == "E00001"] == ["2022-10-31"]

    def test_the_row_used_for_the_regression_is_unchanged(self, db, make_fin):
        """`asof_records` が選ぶ行は、直す前（2 行を読んで選び直す）と同じ新しい期の行。"""
        import sector_gap_asof as SGA
        self._seed(db, make_fin)
        fin_by_co, factors = SGA.load_inputs(db, [], period_end_until=date(2023, 6, 30))
        assert [str(r.period_end) for r in fin_by_co["E00001"]] == ["2023-03-31"]
        recs = SGA.asof_records(fin_by_co, {"E00001": {"2023-08-31": ("2023-08-31", 1000.0)}}, factors, "2023-08-31")
        assert [str(r.period_end) for r in recs] == ["2023-03-31"]
