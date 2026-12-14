"""TTM 表の作り直し（#424 子2・ADR-0051）の I/O 側を SQLite で確かめる。

純関数の検証は `tests/test_ttm_composite.py`。ここで縛るのは**表に触る/触らないの規約**である。
全置換は「消してから書く」ので、途中で失敗したときに何が残るかが挙動を決める。
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import corporate_actions as C  # noqa: E402
import ttm_composite as T  # noqa: E402
from database import (FinancialRecord, StockPriceWeekly, TtmFinancialRecord,  # noqa: E402
                      replace_ttm_financial_records, ttm_financial_columns,
                      upsert_jquants_adj_factor_events)


def seed(db, *, ec="E00001", split=False):
    """3 材料（3月期・H1 は 9月末）と、期末近傍の週次株価を入れる。"""
    rows = [
        FinancialRecord(edinet_code=ec, year=2025, period_type="annual",
                        period_end=date(2025, 3, 31), industry="小売業",
                        pl_revenue=1000.0, pl_operating_profit=100.0, pl_net_income_attr=60.0,
                        pl_eps=60.0, cf_operating_cf=90.0, bs_total_assets=5000.0,
                        bs_total_equity=2000.0, bs_bps=200.0, issued_shares=10.0, dps=10.0),
        FinancialRecord(edinet_code=ec, year=2025, period_type="H1",
                        period_end=date(2024, 9, 30), filing_date=date(2024, 11, 14),
                        industry="小売業",
                        pl_revenue=500.0, pl_operating_profit=50.0, pl_net_income_attr=30.0,
                        pl_eps=30.0, cf_operating_cf=45.0, bs_total_assets=4900.0,
                        bs_total_equity=1950.0, issued_shares=10.0),
        FinancialRecord(edinet_code=ec, year=2026, period_type="H1",
                        period_end=date(2025, 9, 30), filing_date=date(2025, 11, 14),
                        industry="小売業",
                        pl_revenue=550.0, pl_operating_profit=60.0, pl_net_income_attr=35.0,
                        pl_eps=35.0, cf_operating_cf=50.0, bs_total_assets=5200.0,
                        bs_total_equity=2100.0,
                        issued_shares=20.0 if split else 10.0),
    ]
    db.add_all(rows)
    db.add(StockPriceWeekly(edinet_code=ec, week_start="2025-09-29", trade_date="2025-10-03",
                            close_last=1500.0, volume_sum=1.0, turnover_sum=1.0, n_days=5))
    db.commit()


class TestRebuild:
    def test_writes_one_row_per_company_year(self, db):
        seed(db)
        n = T.rebuild_ttm_financial_records(db)
        assert n == 1
        (r,) = db.query(TtmFinancialRecord).all()
        assert (r.edinet_code, r.year, r.period_end) == ("E00001", 2026, date(2025, 9, 30))
        assert r.pl_revenue == pytest.approx(1000.0 - 500.0 + 550.0)
        assert r.source == "TTM_COMPOSITE" and r.split_factor == 1.0
        assert r.filing_date == date(2025, 11, 14)
        assert r.prev_annual_period_end == date(2025, 3, 31)

    def test_market_values_are_computed_from_the_price(self, db):
        seed(db)
        T.rebuild_ttm_financial_records(db)
        (r,) = db.query(TtmFinancialRecord).all()
        # その社の最新の行なので現在株価（週次にしか値が無いので 1500）。
        assert r.stock_price == 1500.0
        assert r.per == pytest.approx(1500.0 / r.pl_eps, rel=1e-3)

    def test_split_between_materials_is_not_composed(self, db):
        """株数が倍になった社は作らない（1株指標の基準が混ざるため）。"""
        seed(db, split=True)
        with pytest.raises(RuntimeError):
            T.rebuild_ttm_financial_records(db)
        assert db.query(TtmFinancialRecord).count() == 0

    def test_full_replace_drops_previous_rows(self, db):
        seed(db)
        db.add(TtmFinancialRecord(edinet_code="E99999", year=1999))
        db.commit()
        T.rebuild_ttm_financial_records(db)
        assert {r.edinet_code for r in db.query(TtmFinancialRecord).all()} == {"E00001"}

    def test_no_h1_rows_keeps_the_table(self, db):
        """H1 が 0 件＝入力そのものが無い。既存の表に触らず 0 を返す。"""
        db.add(FinancialRecord(edinet_code="E00001", year=2025, period_type="annual",
                               period_end=date(2025, 3, 31)))
        db.add(TtmFinancialRecord(edinet_code="E00001", year=2024))
        db.commit()
        assert T.rebuild_ttm_financial_records(db) == 0
        assert db.query(TtmFinancialRecord).count() == 1

    def test_nothing_composable_raises_and_keeps_the_table(self, db):
        """入力はあるのに 1 件も作れない＝合成か判定が壊れた側。表は温存する。"""
        seed(db, split=True)
        db.add(TtmFinancialRecord(edinet_code="E00001", year=2024))
        db.commit()
        with pytest.raises(RuntimeError):
            T.rebuild_ttm_financial_records(db)
        db.rollback()
        assert db.query(TtmFinancialRecord).count() == 1


class TestWithheldOfficialEvent:
    """保留の窓（#652）に入る公式イベントは TTM の分割窓にならない（#739）。

    E34165 型: 公式だけが権利落ち日より前へ理論係数 2/3 を掛け、DB（実約定値）は調整しない。
    窓にすると、提出日がイベントより前の TTM 行すべてに F=1.5 が付く（どの値も妥当な株価指標
    なのでエラーは出ない）。登録は架空の社で行う（実登録は根拠の Issue で外されうる）。
    """
    EC = "E99999"
    RIGHTS = 1.0 / 1.5

    @pytest.fixture
    def registered(self, monkeypatch):
        monkeypatch.setitem(C.WITHHELD_OFFICIAL_ADJUSTMENTS, self.EC,
                            (("2026-09-01", "2026-12-31", self.RIGHTS, "テスト用の登録・#739"),))

    def _rebuild_with_official(self, db, event_date):
        seed(db, ec=self.EC)
        upsert_jquants_adj_factor_events(db, [{"edinet_code": self.EC, "event_date": event_date,
                                               "adj_factor": self.RIGHTS, "jq_code": None}])
        db.commit()
        T.rebuild_ttm_financial_records(db)
        (r,) = db.query(TtmFinancialRecord).all()
        return r

    def test_withheld_event_leaves_the_factor_at_one(self, db, registered):
        assert self._rebuild_with_official(db, "2026-09-11").split_factor == 1.0

    def test_event_outside_the_window_still_applies(self, db, registered):
        """窓の外の公式イベントは今までどおり F になる（外し方が広すぎない）。"""
        assert self._rebuild_with_official(db, "2027-01-05").split_factor == pytest.approx(1.5)


class TestSplitKnownToBothSources:
    """検出器と公式の両方が知る分割で、TTM 行の F が同じ年度の通期の行の F と一致する（#1442）。

    片方だけが 2 乗になっても、どの値も妥当な株価指標なのでエラーは出ない。**2 種類の行を突き合わせる**のが
    このテストの役目で、窓の作り方の細かい規則は `test_corporate_actions.py::TestTtmCountsASplitOnce` が縛る。
    """

    def test_ttm_factor_equals_the_annual_factor(self, db):
        seed(db)
        for year, shares, bps in ((2026, 10.0, 210.0), (2027, 30.0, 70.0)):      # 2027 年度に 1:3 の分割
            db.add(FinancialRecord(
                edinet_code="E00001", year=year, period_type="annual", period_end=date(year, 3, 31),
                industry="小売業", pl_revenue=1000.0, pl_net_income_attr=60.0, pl_eps=600.0 / shares,
                bs_total_assets=5000.0, bs_total_equity=2100.0, bs_bps=bps, issued_shares=shares))
        upsert_jquants_adj_factor_events(db, [{"edinet_code": "E00001", "event_date": "2026-09-29",
                                               "adj_factor": 1 / 3, "jq_code": None}])
        db.commit()
        ledger = C.build_ledger(db)
        assert ledger.factors[("E00001", 2026)] == pytest.approx(3.0)
        rows, stats, _ = T.compute_ttm_rows(db, ledger=ledger)
        (r,) = [r for r in rows if r["year"] == 2026]
        assert r["split_factor"] == pytest.approx(3.0)
        assert stats["duplicates"] == {"agree": 1}


class TestRegisteredSpinoff:
    """登録表のスピンオフ（#568）は権利落ち日の 1 点の窓として TTM に効く（#740）。

    DB の株価は権利落ち日より前へ係数を掛けてあり、それより前に提出した材料の1株指標は子会社込み。
    提出日より後の権利落ちは F（= 1/係数）になり、危ない窓（前期 H1 の提出日, 今期 H1 の提出日]の
    中の権利落ちはその行を作らない。登録は架空の社で行う（実登録は根拠の Issue で変わりうる）。
    """
    EC = "E99998"
    KEEP = (3820.0 - 1760.0) / 3820.0

    def _register(self, monkeypatch, ex_date):
        monkeypatch.setitem(C.SPINOFF_ADJUSTMENTS, self.EC,
                            ((ex_date, self.KEEP, "テスト用の登録・#740"),))

    def test_ex_date_after_the_filing_is_the_factor(self, db, monkeypatch):
        self._register(monkeypatch, "2026-06-01")          # 今期 H1 の提出（2025-11-14）より後
        seed(db, ec=self.EC)
        T.rebuild_ttm_financial_records(db)
        (r,) = db.query(TtmFinancialRecord).all()
        assert r.split_factor == pytest.approx(1.0 / self.KEEP)

    def test_ex_date_between_the_materials_is_not_composed(self, db, monkeypatch):
        self._register(monkeypatch, "2025-06-02")          # (2024-11-14, 2025-11-14] の中
        seed(db, ec=self.EC)
        with pytest.raises(RuntimeError, match="split_spinoff"):
            T.rebuild_ttm_financial_records(db)
        assert db.query(TtmFinancialRecord).count() == 0


class TestTable:
    def test_financial_columns_mirror_financial_records(self):
        """財務列は `FinancialRecord` の複製＝再分類項目を増やす場所は1箇所のまま。"""
        src = {c.name for c in FinancialRecord.__table__.columns}
        ttm = {c.name for c in TtmFinancialRecord.__table__.columns}
        assert set(ttm_financial_columns()) <= src
        assert set(ttm_financial_columns()) <= ttm
        # 期種は持たない（基準は VIEW の `basis` が表す）。提出日は H1 のものを持つ。
        assert "period_type" not in ttm and "filing_date" in ttm

    def test_no_xbrl_tags_are_duplicated(self):
        """複製した列が `info["xbrl"]` を持つと `build_xbrl_map()` が重複で落ちる。"""
        assert all(not c.info.get("xbrl") for c in TtmFinancialRecord.__table__.columns)

    def test_unknown_key_raises(self, db):
        with pytest.raises(ValueError):
            replace_ttm_financial_records(db, [{"edinet_code": "E1", "year": 2026,
                                                "mystery": 1.0}])
