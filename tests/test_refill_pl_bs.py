"""refill_pl_bs_from_xbrl のユニットテスト。

EDINET 再取得（fetch_xbrl_csv / parse_xbrl_csv）をモックし、bs_inventory を駆動
マーカーに NULL の PL/BS 列のみ補完する挙動（既存値は上書きしない）を検証する。
"""
import asyncio
import os
import sys
from unittest.mock import AsyncMock, patch

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from collector import refill_pl_bs_from_xbrl


def _df():
    """fetch_xbrl_csv モックの戻り（非空 DataFrame）。"""
    return pd.DataFrame([{"element": "dummy"}])


def _parsed(pl=None, bs=None):
    return {"pl": pl or {}, "bs": bs or {}}


class TestRefillPlBsFromXbrl:
    def _run(self, coro):
        return asyncio.run(coro)

    def test_fills_pretax_and_other_null_pl_bs(self, db, make_fin):
        rec = make_fin(
            edinet_code="E00001", doc_id="S100A",
            pl_pretax_profit=None,   # 駆動マーカー（NULL）
            pl_revenue=None,         # NULL → 補完対象
            bs_inventory=None,       # NULL → 補完対象
        )
        db.add(rec)
        db.commit()

        with (
            patch("collector_financials.fetch_xbrl_csv", new=AsyncMock(return_value=_df())),
            patch("collector_financials.parse_xbrl_csv", return_value=_parsed(
                pl={"pretax_profit": 126.0, "revenue": 500.0},
                bs={"inventory": 77.0},
            )),
        ):
            result = self._run(refill_pl_bs_from_xbrl(db, sleep_sec=0))

        assert result["updated"] == 1
        assert result["remaining"] == 0
        db.refresh(rec)
        assert rec.pl_pretax_profit == 126.0
        assert rec.pl_revenue == 500.0
        assert rec.bs_inventory == 77.0

    def test_does_not_overwrite_existing_values(self, db, make_fin):
        rec = make_fin(
            edinet_code="E00002", doc_id="S100B",
            pl_pretax_profit=None,
            pl_revenue=999.0,        # 既存の非 NULL → 上書きされない
        )
        db.add(rec)
        db.commit()

        with (
            patch("collector_financials.fetch_xbrl_csv", new=AsyncMock(return_value=_df())),
            patch("collector_financials.parse_xbrl_csv", return_value=_parsed(
                pl={"pretax_profit": 100.0, "revenue": 555.0},
            )),
        ):
            result = self._run(refill_pl_bs_from_xbrl(db, sleep_sec=0))

        assert result["updated"] == 1
        db.refresh(rec)
        assert rec.pl_pretax_profit == 100.0   # NULL だったので補完
        assert rec.pl_revenue == 999.0          # 既存値は保護

    def test_skips_records_with_inventory_present(self, db, make_fin):
        # 駆動マーカー bs_inventory が既に埋まっているレコードは対象外＝再取得しない
        # （自然終了の検証）
        rec = make_fin(
            edinet_code="E00003", doc_id="S100C",
            bs_inventory=50.0,
        )
        db.add(rec)
        db.commit()

        fetch = AsyncMock(return_value=_df())
        with (
            patch("collector_financials.fetch_xbrl_csv", new=fetch),
            patch("collector_financials.parse_xbrl_csv", return_value=_parsed(bs={"inventory": 999.0})),
        ):
            result = self._run(refill_pl_bs_from_xbrl(db, sleep_sec=0))

        assert result == {"updated": 0, "skipped": 0, "failed": 0, "remaining": 0}
        fetch.assert_not_called()
        db.refresh(rec)
        assert rec.bs_inventory == 50.0

    def test_skips_when_xbrl_empty(self, db, make_fin):
        db.add(make_fin(edinet_code="E00004", doc_id="S100D", pl_pretax_profit=None))
        db.commit()
        with patch("collector_financials.fetch_xbrl_csv", new=AsyncMock(return_value=None)):
            result = self._run(refill_pl_bs_from_xbrl(db, sleep_sec=0))
        assert result["skipped"] == 1
        assert result["updated"] == 0
        assert result["remaining"] == 1   # 補完できず対象に残る

    def test_processes_oldest_period_first(self, db, make_fin):
        # order="asc": NULL は旧コホートに集中するため古い period_end から処理する。
        # 挿入順をバラバラにしても doc_id の取得順が period_end 昇順になることを検証。
        db.add(make_fin(edinet_code="E10002", doc_id="D2022",
                        year=2022, period_end="2022-03-31", bs_inventory=None))
        db.add(make_fin(edinet_code="E10000", doc_id="D2020",
                        year=2020, period_end="2020-03-31", bs_inventory=None))
        db.add(make_fin(edinet_code="E10001", doc_id="D2021",
                        year=2021, period_end="2021-03-31", bs_inventory=None))
        db.commit()

        fetched_order: list[str] = []

        async def _fetch(client, doc_id):
            fetched_order.append(doc_id)
            return _df()

        with (
            patch("collector_financials.fetch_xbrl_csv", new=AsyncMock(side_effect=_fetch)),
            patch("collector_financials.parse_xbrl_csv", return_value=_parsed(bs={"inventory": 1.0})),
        ):
            result = self._run(refill_pl_bs_from_xbrl(db, sleep_sec=0))

        assert result["updated"] == 3
        assert fetched_order == ["D2020", "D2021", "D2022"]   # 古い順


class TestRefillFillsPersistedDerived:
    """補完の経路で書いた列から、実列へ保存する派生額（EBITDA・営業外損益）も埋まる（#1496）。

    補完は `calc_derived` を通らないので、骨組みの `_fill_persisted_derived` が無いと
    減価償却費だけが埋まって EBITDA が空欄に残る（2026-11-05 の refill_c2 で起きた）。
    """
    def _run(self, coro):
        return asyncio.run(coro)

    def test_c2_refill_fills_ebitda_from_new_depreciation(self, db, make_fin):
        from collector import refill_c2_from_xbrl
        rec = make_fin(
            edinet_code="E20001", doc_id="S100E",
            pl_operating_profit=1000.0, pl_ordinary_profit=1200.0,
            pl_depreciation=None,   # 駆動マーカー（NULL）
            pl_ebitda=None, pl_nonoperating_income=None,
        )
        db.add(rec)
        db.commit()

        with (
            patch("collector_financials.fetch_xbrl_csv", new=AsyncMock(return_value=_df())),
            patch("collector_financials.parse_xbrl_csv", return_value=_parsed(pl={"depreciation": 300.0})),
        ):
            result = self._run(refill_c2_from_xbrl(db, sleep_sec=0))

        assert result["updated"] == 1
        db.refresh(rec)
        assert rec.pl_depreciation == 300.0
        assert rec.pl_ebitda == 1300.0               # 営業利益 + 減価償却費
        assert rec.pl_nonoperating_income == 200.0   # 経常利益 − 営業利益

    def test_does_not_overwrite_existing_derived(self, db, make_fin):
        from collector import refill_c2_from_xbrl
        rec = make_fin(
            edinet_code="E20002", doc_id="S100F",
            pl_operating_profit=1000.0, pl_ordinary_profit=1200.0,
            pl_depreciation=None,
            pl_ebitda=9999.0, pl_nonoperating_income=8888.0,   # 既存値は保護
        )
        db.add(rec)
        db.commit()

        with (
            patch("collector_financials.fetch_xbrl_csv", new=AsyncMock(return_value=_df())),
            patch("collector_financials.parse_xbrl_csv", return_value=_parsed(pl={"depreciation": 300.0})),
        ):
            self._run(refill_c2_from_xbrl(db, sleep_sec=0))

        db.refresh(rec)
        assert rec.pl_ebitda == 9999.0
        assert rec.pl_nonoperating_income == 8888.0

    def test_zero_operating_profit_leaves_derived_empty(self, db, make_fin):
        # calc_derived と同じく、片方が 0 なら作らない
        rec = make_fin(
            edinet_code="E20003", doc_id="S100G",
            pl_operating_profit=0.0, pl_ordinary_profit=500.0,
            pl_depreciation=300.0, bs_inventory=None,
        )
        db.add(rec)
        db.commit()

        with (
            patch("collector_financials.fetch_xbrl_csv", new=AsyncMock(return_value=_df())),
            patch("collector_financials.parse_xbrl_csv", return_value=_parsed(bs={"inventory": 10.0})),
        ):
            result = self._run(refill_pl_bs_from_xbrl(db, sleep_sec=0))

        assert result["updated"] == 1
        db.refresh(rec)
        assert rec.pl_ebitda is None
        assert rec.pl_nonoperating_income is None

    def test_pl_bs_refill_fills_derived_from_new_operating_profit(self, db, make_fin):
        rec = make_fin(
            edinet_code="E20004", doc_id="S100H",
            pl_operating_profit=None, pl_ordinary_profit=1200.0,
            pl_depreciation=300.0, bs_inventory=None,
        )
        db.add(rec)
        db.commit()

        with (
            patch("collector_financials.fetch_xbrl_csv", new=AsyncMock(return_value=_df())),
            patch("collector_financials.parse_xbrl_csv", return_value=_parsed(
                pl={"operating_profit": 1000.0}, bs={"inventory": 10.0},
            )),
        ):
            self._run(refill_pl_bs_from_xbrl(db, sleep_sec=0))

        db.refresh(rec)
        assert rec.pl_ebitda == 1300.0
        assert rec.pl_nonoperating_income == 200.0

    def test_matches_calc_derived(self):
        # 条件と丸めが calc_derived と揃っていること（片方だけ直して食い違うのを防ぐ）
        from types import SimpleNamespace
        from collector_financials import _fill_persisted_derived, calc_derived
        for op, dep, ord_p in [(1000.4, 300.3, 1200.2), (0, 300, 500), (-50.5, 20.2, -10.1), (100, None, None)]:
            row = SimpleNamespace(pl_operating_profit=op, pl_depreciation=dep, pl_ordinary_profit=ord_p,
                                  pl_ebitda=None, pl_nonoperating_income=None)
            _fill_persisted_derived(row)
            pl = calc_derived({"pl": {"operating_profit": op, "depreciation": dep, "ordinary_profit": ord_p},
                               "bs": {}, "cf": {}})["pl"]
            assert row.pl_ebitda == pl.get("ebitda")
            assert row.pl_nonoperating_income == pl.get("nonoperating_income")
