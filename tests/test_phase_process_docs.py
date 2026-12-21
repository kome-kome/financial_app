"""_phase_process_docs のフェイルソフト挙動テスト (#140)。

XBRL 取得→パース→DB 保存ループで、1社の失敗（fetch/parse/DB）が起きても
収集全体を止めず個社スキップで継続すること、rollback の二次例外でも
ループが止まらないことを検証する。
"""
import asyncio
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
from sqlalchemy.exc import OperationalError

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from collector import _phase_process_docs
from collector_financials import reporting_currency_mismatches
from database import FinancialRecord


def _doc(doc_id, edinet, sec="1001", period="2023-03-31", name="テスト"):
    return {"docID": doc_id, "edinetCode": edinet, "secCode": sec,
            "periodEnd": period, "filerName": name}


def _run(docs, **patches):
    """known_edinet を事前投入（master フェーズの DB 書き込みを回避）して実行する。"""
    db = MagicMock()
    known = {"E00001", "E00002"}
    with patch("collector_financials.RATE_SLEEP", 0), patch("collector_financials.BATCH_PAUSE", 0):
        return asyncio.run(_phase_process_docs(
            db, client=MagicMock(), all_docs=docs,
            company_info={}, known_edinet=known,
            existing_doc_ids=set(), skip_existing=False,
            on_progress=None, cancel_check=None,
        )), db


def _good_parsed():
    return {"bs": {"assets": 1.0}, "pl": {}, "cf": {}}


class TestPhaseProcessDocsFailSoft:
    def test_parse_failure_skips_company_and_continues(self):
        docs = [_doc("S1", "E00001"), _doc("S2", "E00002")]

        def parse_side(df, ec, pe):
            if ec == "E00001":
                raise ValueError("broken XBRL")
            return _good_parsed()

        with (
            patch("collector_financials.fetch_xbrl_csv", new=AsyncMock(return_value="df")),
            patch("collector_financials.parse_xbrl_csv", side_effect=parse_side),
            patch("collector_financials.calc_derived", return_value={"meta": {}}),
            patch("collector_financials.upsert_financial") as upsert,
        ):
            result, _db = _run(docs)

        skipped, cancelled = result
        assert cancelled is False
        # 失敗した E00001 はスキップ、E00002 のみ保存される
        assert upsert.call_count == 1

    def test_db_failure_does_not_stop_loop(self):
        docs = [_doc("S1", "E00001"), _doc("S2", "E00002")]

        def upsert_side(db, rec):
            if rec["edinet_code"] == "E00001":
                raise OperationalError("stmt", {}, Exception("db down"))

        with (
            patch("collector_financials.fetch_xbrl_csv", new=AsyncMock(return_value="df")),
            patch("collector_financials.parse_xbrl_csv", return_value=_good_parsed()),
            patch("collector_financials.calc_derived", return_value={"meta": {}}),
            patch("collector_financials.upsert_financial", side_effect=upsert_side) as upsert,
        ):
            result, db = _run(docs)

        _, cancelled = result
        assert cancelled is False
        assert upsert.call_count == 2          # 両社とも試行（1社失敗でも継続）
        assert db.rollback.called               # 失敗時に rollback

    def test_rollback_secondary_exception_is_swallowed(self):
        docs = [_doc("S1", "E00001"), _doc("S2", "E00002")]

        def parse_side(df, ec, pe):
            raise ValueError("always fails")

        with (
            patch("collector_financials.fetch_xbrl_csv", new=AsyncMock(return_value="df")),
            patch("collector_financials.parse_xbrl_csv", side_effect=parse_side),
            patch("collector_financials.upsert_financial"),
        ):
            db = MagicMock()
            db.rollback.side_effect = Exception("rollback boom")
            known = {"E00001", "E00002"}
            with patch("collector_financials.RATE_SLEEP", 0), patch("collector_financials.BATCH_PAUSE", 0):
                # 二次例外が送出されずに完走すれば成功
                result = asyncio.run(_phase_process_docs(
                    db, client=MagicMock(), all_docs=docs,
                    company_info={}, known_edinet=known,
                    existing_doc_ids=set(), skip_existing=False,
                    on_progress=None, cancel_check=None,
                ))

        assert result == (0, False)
        assert db.rollback.call_count == 2      # 各社で rollback 試行


class TestAccountingStandardIsSaved:
    """年度の収集が書類の DEI から会計基準を読み、upsert_financial へ渡す（#859）。"""

    def test_dei_standard_reaches_upsert(self):
        # 実物 S100XTLJ（キヤノン・有価証券報告書）の DEI 行＋売上高の行の形
        df = pd.DataFrame([
            ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "US GAAP"),
            ("jpdei_cor:CurrentPeriodEndDateDEI", "FilingDateInstant", "2025-12-31"),
            ("jpcrp_cor:RevenuesUSGAAPSummaryOfBusinessResults", "CurrentYearDuration", "4624727000000"),
        ], columns=["要素ID", "コンテキストID", "値"])
        docs = [_doc("S100XTLJ", "E00001", period="2025-12-31")]
        with (
            patch("collector_financials.fetch_xbrl_csv", new=AsyncMock(return_value=df)),
            patch("collector_financials.upsert_financial") as upsert,
        ):
            _run(docs)

        rec = upsert.call_args.args[1]
        assert rec["accounting_standard"] == "US-GAAP"
        assert rec["pl"]["revenue"] == 4624727000000.0

    def test_unreadable_standard_is_none_and_still_saved(self):
        df = pd.DataFrame([
            ("jppfs_cor:NetSales", "CurrentYearDuration", "100"),
        ], columns=["要素ID", "コンテキストID", "値"])
        with (
            patch("collector_financials.fetch_xbrl_csv", new=AsyncMock(return_value=df)),
            patch("collector_financials.upsert_financial") as upsert,
        ):
            _run([_doc("S1", "E00001")])

        assert upsert.call_count == 1
        assert upsert.call_args.args[1]["accounting_standard"] is None


class TestReportingCurrencyIsRecorded:
    def test_foreign_document_is_recorded_with_its_row(self, db):
        """外貨の書類は、財務の行と通貨の記録がその場で確定する（後の失敗で消えない・#1528）。"""
        def fetch(_client, doc_id):
            unit = "USD" if doc_id == "S1" else "JPY"
            return pd.DataFrame([
                ("jppfs_cor:NetSales", "CurrentYearDuration", unit, "100"),
                ("jppfs_cor:Assets", "CurrentYearInstant", unit, "200"),
            ], columns=["要素ID", "コンテキストID", "ユニットID", "値"])

        with (
            patch("collector_financials.RATE_SLEEP", 0), patch("collector_financials.BATCH_PAUSE", 0),
            patch("collector_financials.fetch_xbrl_csv", new=AsyncMock(side_effect=fetch)),
        ):
            asyncio.run(_phase_process_docs(
                db, client=MagicMock(), all_docs=[_doc("S1", "E00001"), _doc("S2", "E00002", sec="1002")],
                company_info={}, known_edinet=set(), existing_doc_ids=set(), skip_existing=False,
                on_progress=None, cancel_check=None))
        db.rollback()       # 溜まったままの分（円の社）だけが消える

        res = reporting_currency_mismatches(db)
        assert [(h["edinet_code"], h["currency"], h["doc_id"]) for h in res["hits"]] == [("E00001", "USD", "S1")]
        assert res["n_recorded"] == 1
        assert [r.edinet_code for r in db.query(FinancialRecord)] == ["E00001"]
