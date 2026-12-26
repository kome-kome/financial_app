"""会社予想開示収集（collector_disclosures.py）のユニットテスト。

HTTP 通信（_jquants_fetch_summary_date）はモックし、DB 書き込みは in-memory
SQLite（conftest.py の db fixture）に対して実際に行う（upsert_statement_disclosures
のロジックそのものを検証するため）。
"""
import asyncio
import os
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest

from collector_disclosures import (
    _num, _row_to_record, collect_statement_disclosures,
    JQuantsAccessError, JQuantsOutOfCoverage, JQuantsRateLimited,
)
from database import StatementDisclosure


def _sample_row(**overrides):
    row = {
        "DiscNo": "20240424575411",
        "Code": "72030",
        "DiscDate": "2024-05-08",
        "DiscTime": "13:55:00",
        "DocType": "FYFinancialStatements_Consolidated_IFRS",
        "CurPerType": "FY",
        "CurPerSt": "2023-04-01",
        "CurPerEn": "2024-03-31",
        "CurFYSt": "2023-04-01",
        "CurFYEn": "2024-03-31",
        "NxtFYSt": "2024-04-01",
        "NxtFYEn": "2025-03-31",
        "Sales": "45095325000000",
        "OP": "5352934000000",
        "OdP": "",
        "NP": "4944933000000",
        "EPS": "365.94",
        "DEPS": "365.94",
        "DivAnn": "75.0",
        "FSales": "",
        "FOP": "",
        "FOdP": "",
        "FNP": "",
        "FEPS": "",
        "FDivAnn": "",
        "NxFSales": "46000000000000",
        "NxFOP": "4300000000000",
        "NxFOdP": "",
        "NxFNp": "3570000000000",
        "NxFEPS": "264.95",
        "NxFDivAnn": "80.0",
    }
    row.update(overrides)
    return row


class TestNum:
    def test_parses_numeric_string(self):
        assert _num("365.94") == 365.94

    def test_empty_string_is_none(self):
        assert _num("") is None

    def test_none_is_none(self):
        assert _num(None) is None

    def test_non_numeric_is_none(self):
        assert _num("N/A") is None


class TestRowToRecord:
    def test_maps_fields_and_derives_edinet_code(self):
        sec_to_edinet = {"7203": "E00001"}
        rec = _row_to_record(_sample_row(), sec_to_edinet)
        assert rec["edinet_code"] == "E00001"
        assert rec["sec_code"] == "7203"
        assert rec["disc_no"] == "20240424575411"
        assert rec["disc_date"] == "2024-05-08"
        assert rec["sales"] == 45095325000000.0
        assert rec["odp"] is None   # IFRS採用企業は経常利益概念なし
        assert rec["nxf_np"] == 3570000000000.0   # J-Quants側の実フィールド名 "NxFNp"
        # 本決算の短信は、配当の予想を翌期の欄だけに持つ（当期の FDivAnn は空・#1549）
        assert (rec["f_div_ann"], rec["nxf_div_ann"]) == (None, 80.0)

    @pytest.mark.parametrize("raw, expected", [("", None), ("0.0", 0.0)])
    def test_an_undecided_dividend_is_not_a_zero_dividend(self, raw, expected):
        """「未定」は空欄、「無配」は 0 で届く。混ぜると、未定の社が「減配予想」になる。"""
        assert _row_to_record(_sample_row(NxFDivAnn=raw), {"7203": "E00001"})["nxf_div_ann"] == expected

    def test_unknown_code_returns_none(self):
        rec = _row_to_record(_sample_row(), sec_to_edinet={})
        assert rec is None

    def test_missing_disc_date_returns_none(self):
        rec = _row_to_record(_sample_row(DiscDate=""), sec_to_edinet={"7203": "E00001"})
        assert rec is None


def _collect_with_mock(db, fetch_return, **kwargs):
    with patch("collector_disclosures._jquants_fetch_summary_date",
               new_callable=AsyncMock, return_value=fetch_return):
        with patch.dict(os.environ, {"JQUANTS_API_KEY": "test-key"}):
            with patch("collector_disclosures.JQUANTS_RATE_SLEEP", 0):
                return asyncio.run(collect_statement_disclosures(db, **kwargs))


class TestCollectStatementDisclosures:
    def test_missing_api_key_raises(self, db):
        with patch.dict(os.environ, {"JQUANTS_API_KEY": ""}):
            with pytest.raises(ValueError):
                asyncio.run(collect_statement_disclosures(db))

    def test_backfills_from_scratch_and_persists_row(self, db, make_company):
        db.add(make_company(edinet_code="E00001", sec_code="7203", name="トヨタ自動車"))
        db.commit()

        d_from = date(2024, 5, 6)
        d_to = date(2024, 5, 8)
        result = _collect_with_mock(
            db, fetch_return=[_sample_row()],
            date_from=d_from, date_to=d_to,
        )

        assert result["cancelled"] is False
        assert result["upserted"] > 0
        saved = db.query(StatementDisclosure).filter_by(disc_no="20240424575411").one()
        assert saved.edinet_code == "E00001"
        assert saved.sales == 45095325000000.0
        assert saved.nxf_div_ann == 80.0

    def test_upsert_is_idempotent_on_disc_no(self, db, make_company):
        db.add(make_company(edinet_code="E00001", sec_code="7203", name="トヨタ自動車"))
        db.commit()

        d_from = d_to = date(2024, 5, 8)
        _collect_with_mock(db, fetch_return=[_sample_row()], date_from=d_from, date_to=d_to)
        _collect_with_mock(db, fetch_return=[_sample_row(EPS="999.99")], date_from=d_from, date_to=d_to)

        rows = db.query(StatementDisclosure).filter_by(disc_no="20240424575411").all()
        assert len(rows) == 1
        assert rows[0].eps == 999.99   # 2回目のフェッチ内容で上書きされている

    def test_no_op_when_date_range_already_covers_delay_boundary(self, db):
        """date_from > 有効な date_to（配信遅延境界でクランプ後）なら収集をスキップする。"""
        today = date.today()
        result = _collect_with_mock(
            db, fetch_return=[],
            date_from=today, date_to=today,
        )
        assert result == {"cancelled": False, "upserted": 0, "days": 0}

    def test_cancel_check_stops_collection(self, db, make_company):
        db.add(make_company(edinet_code="E00001", sec_code="7203", name="トヨタ自動車"))
        db.commit()
        result = _collect_with_mock(
            db, fetch_return=[_sample_row()],
            date_from=date(2024, 5, 6), date_to=date(2024, 5, 8),
            cancel_check=lambda: True,
        )
        assert result["cancelled"] is True
        assert result["upserted"] == 0

    def test_incremental_resumes_from_latest_disc_date(self, db, make_company):
        """date_from 省略時は DB 内の最新 disc_date から再開する。"""
        db.add(make_company(edinet_code="E00001", sec_code="7203", name="トヨタ自動車"))
        db.commit()
        # 既存の最新開示日を 2024-05-08 にしておく
        _collect_with_mock(db, fetch_return=[_sample_row()],
                            date_from=date(2024, 5, 8), date_to=date(2024, 5, 8))

        fetch_calls = []

        async def _mock_fetch(session, api_key, date_str):
            fetch_calls.append(date_str)
            return []

        with patch("collector_disclosures._jquants_fetch_summary_date", new=_mock_fetch):
            with patch.dict(os.environ, {"JQUANTS_API_KEY": "test-key"}):
                with patch("collector_disclosures.JQUANTS_RATE_SLEEP", 0):
                    asyncio.run(collect_statement_disclosures(
                        db, date_to=date(2024, 5, 10)
                    ))

        assert fetch_calls[0] == "2024-05-08"
        assert fetch_calls[-1] == "2024-05-10"

    def _collect_with_fetch(self, db, fetch, **kwargs):
        with patch("collector_disclosures._jquants_fetch_summary_date", new=fetch):
            with patch.dict(os.environ, {"JQUANTS_API_KEY": "test-key"}):
                with patch("collector_disclosures.JQUANTS_RATE_SLEEP", 0):
                    return asyncio.run(collect_statement_disclosures(db, **kwargs))

    def test_403_day_is_skipped_and_collection_continues(self, db, make_company):
        """403 の日は欠測扱いでスキップし、後続日の収集を継続する（Issue #412）。"""
        db.add(make_company(edinet_code="E00001", sec_code="7203", name="トヨタ自動車"))
        db.commit()

        async def _fetch(session, api_key, date_str):
            if date_str == "2024-05-06":
                raise JQuantsAccessError(date_str)
            return [_sample_row()]

        result = self._collect_with_fetch(
            db, _fetch, date_from=date(2024, 5, 6), date_to=date(2024, 5, 8),
        )

        assert result["forbidden"] == 1
        assert result["upserted"] > 0   # 403 の翌営業日以降は正常に保存される
        assert db.query(StatementDisclosure).filter_by(disc_no="20240424575411").one()

    def test_all_403_raises(self, db, make_company):
        """全日程 403 は窓外では説明できない（窓外は 400・#462）→ 中断する。"""
        db.add(make_company(edinet_code="E00001", sec_code="7203", name="トヨタ自動車"))
        db.commit()

        async def _fetch(session, api_key, date_str):
            raise JQuantsAccessError(date_str)

        with pytest.raises(ValueError, match="403"):
            self._collect_with_fetch(
                db, _fetch, date_from=date(2024, 5, 6), date_to=date(2024, 5, 8),
            )


    def test_429_stops_there_and_keeps_what_was_collected(self, db, make_company):
        """取れない日で止め、手前の日の開示と株数は保存してから失敗にする。

        次の日へ進むと、後の日の開示が入った時点で再開位置（最新の disc_date）が取れなかった日を
        追い越し、その日の開示は二度と入らない。
        """
        from database import Company
        db.add(make_company(edinet_code="E00001", sec_code="7203", name="トヨタ自動車"))
        db.commit()
        attempted, down = [], True

        async def _fetch(session, api_key, date_str):
            attempted.append(date_str)
            if down and date_str == "2024-05-08":
                raise JQuantsRateLimited(date_str)
            return [_sample_row(DiscNo=date_str, DiscDate=date_str,
                                ShOutFY=f"{int(date_str[-2:])}000000")]

        with pytest.raises(JQuantsRateLimited, match="2024-05-08"):
            self._collect_with_fetch(
                db, _fetch, date_from=date(2024, 5, 6), date_to=date(2024, 5, 10))

        def saved():
            return sorted(r.disc_date for r in db.query(StatementDisclosure).all())
        assert attempted == ["2024-05-06", "2024-05-07", "2024-05-08"]
        assert saved() == ["2024-05-06", "2024-05-07"]
        assert db.query(Company).one().issued_shares == 7000000.0

        # 次の回は最後に入った日から再開し、止まった日が埋まる
        down = False
        self._collect_with_fetch(db, _fetch, date_to=date(2024, 5, 10))
        assert saved() == ["2024-05-06", "2024-05-07", "2024-05-08", "2024-05-09", "2024-05-10"]


class TestIssuedSharesFromSummary:
    """発行済株式数を /fins/summary の ShOutFY から取る経路（#462）。

    v1 の `/markets/listed/info` は v2 に存在せず（403 `The requested endpoint does not
    exist`）、後継の `/equities/master` は株式数フィールドを持たない。実測でこの2点が
    確定したため、J-Quants 経由の issued_shares はここが唯一の入口になった。
    """

    def _collect(self, db, fetch, **kwargs):
        with patch("collector_disclosures._jquants_fetch_summary_date", new=fetch):
            with patch.dict(os.environ, {"JQUANTS_API_KEY": "test-key"}):
                with patch("collector_disclosures.JQUANTS_RATE_SLEEP", 0):
                    return asyncio.run(collect_statement_disclosures(db, **kwargs))

    def test_sh_out_fy_is_persisted(self, db, make_company):
        db.add(make_company(edinet_code="E00001", sec_code="7203", name="トヨタ自動車"))
        db.commit()

        async def _fetch(session, api_key, date_str):
            if date_str != "2024-05-08":
                return []
            return [_sample_row(ShOutFY="16314987460", TrShFY="520000")]

        self._collect(db, _fetch, date_from=date(2024, 5, 8), date_to=date(2024, 5, 8))

        rec = db.query(StatementDisclosure).filter_by(disc_no="20240424575411").one()
        assert rec.sh_out_fy == 16314987460.0
        assert rec.tr_sh_fy == 520000.0

    def test_companies_issued_shares_is_updated(self, db, make_company):
        from database import Company
        db.add(make_company(edinet_code="E00001", sec_code="7203", name="トヨタ自動車"))
        db.commit()

        async def _fetch(session, api_key, date_str):
            if date_str != "2024-05-08":
                return []
            return [_sample_row(ShOutFY="16314987460")]

        self._collect(db, _fetch, date_from=date(2024, 5, 8), date_to=date(2024, 5, 8))

        co = db.query(Company).filter_by(edinet_code="E00001").one()
        assert co.issued_shares == 16314987460.0

    def test_latest_disclosure_wins(self, db, make_company):
        """日付は昇順に回るため、後の開示の株式数が残る（自己株消却・増資の反映）。"""
        from database import Company
        db.add(make_company(edinet_code="E00001", sec_code="7203", name="トヨタ自動車"))
        db.commit()

        async def _fetch(session, api_key, date_str):
            if date_str == "2024-05-08":
                return [_sample_row(DiscNo="A1", DiscDate="2024-05-08", ShOutFY="16314987460")]
            if date_str == "2024-05-09":
                return [_sample_row(DiscNo="A2", DiscDate="2024-05-09", ShOutFY="15794987460")]
            return []

        self._collect(db, _fetch, date_from=date(2024, 5, 8), date_to=date(2024, 5, 9))

        co = db.query(Company).filter_by(edinet_code="E00001").one()
        assert co.issued_shares == 15794987460.0

    def test_missing_sh_out_fy_does_not_clobber(self, db, make_company):
        """ShOutFY が空の開示で既存値を潰さない（IFRS 等で欠損しうる）。"""
        from database import Company
        co = make_company(edinet_code="E00001", sec_code="7203", name="トヨタ自動車")
        co.issued_shares = 999.0
        db.add(co)
        db.commit()

        async def _fetch(session, api_key, date_str):
            if date_str != "2024-05-08":
                return []
            return [_sample_row(ShOutFY="")]

        self._collect(db, _fetch, date_from=date(2024, 5, 8), date_to=date(2024, 5, 8))

        assert db.query(Company).filter_by(edinet_code="E00001").one().issued_shares == 999.0


class TestDisclosureCoverageWindow:
    """開示側も契約窓（400）を 403 と分けて扱う（#462）。"""

    def _collect(self, db, fetch, **kwargs):
        with patch("collector_disclosures._jquants_fetch_summary_date", new=fetch):
            with patch.dict(os.environ, {"JQUANTS_API_KEY": "test-key"}):
                with patch("collector_disclosures.JQUANTS_RATE_SLEEP", 0):
                    return asyncio.run(collect_statement_disclosures(db, **kwargs))

    def test_window_is_learned_and_skips_without_http(self, db, make_company):
        db.add(make_company(edinet_code="E00001", sec_code="7203", name="トヨタ自動車"))
        db.commit()
        attempted: list = []

        async def _fetch(session, api_key, date_str):
            attempted.append(date_str)
            raise JQuantsOutOfCoverage(date_str, "2020-01-01", "2020-01-31")

        result = self._collect(db, _fetch, date_from=date(2024, 5, 6), date_to=date(2024, 5, 10))

        assert len(attempted) == 1
        assert result["out_of_coverage"] == result["days"] == 5
        assert result["forbidden"] == 0

    def test_all_out_of_coverage_does_not_raise(self, db, make_company):
        """窓外だけで終わっても中断しない（中断するのは 403 が全日のときだけ・#462）。"""
        db.add(make_company(edinet_code="E00001", sec_code="7203", name="トヨタ自動車"))
        db.commit()

        async def _fetch(session, api_key, date_str):
            raise JQuantsOutOfCoverage(date_str, "2020-01-01", "2020-01-31")

        result = self._collect(db, _fetch, date_from=date(2024, 5, 6), date_to=date(2024, 5, 8))
        assert result["cancelled"] is False
        assert result["upserted"] == 0
