"""1つの価格列に2つのスケールが混ざる事故を、書き手の側で防ぐ選別のテスト（#620・ADR-0053）。

この壊れ方は**エラーとして現れない**——どちらの値も妥当な株価で、upsert は成功し、
行数も鮮度も正常に見える。混ざった後に気づく夜間の検知は #775 で退役したので、
**防ぐのはこの選別だけ**。「書かなかったこと」をここで押さえる。
"""
import asyncio
import os
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest

from collector_prices import collect_stock_price_history_jquants
from collector_utils import rounding_tolerance, same_price_scale


class TestSamePriceScale:
    """丸め差と本物のスケール差を分ける（判定は収集側と修復側で共有する）。"""

    def test_rounding_difference_is_same_scale(self):
        assert same_price_scale(2861.0, 2861.4) is True

    def test_adjustment_difference_is_not(self):
        # #620 の実測: E32779 の 2026-05-29（Yahoo=C=2861.0・公式 AdjC=2384.2）
        assert same_price_scale(2861.0, 2384.2) is False

    def test_low_priced_stock_gets_a_wider_tolerance(self):
        # 丸め幅 1円は株価 21円では 4.8% にあたる（#466 の E01300）
        assert rounding_tolerance(21.0, 24.7) == pytest.approx(1.0 / 21.0)
        assert same_price_scale(21.0, 21.9) is True

    def test_non_positive_is_never_the_same_scale(self):
        assert same_price_scale(0.0, 100.0) is False
        assert same_price_scale(None, 100.0) is False


class TestCatchupSkipsMismatchedScale:
    """J-Quants catchup は AdjC≠C の行を書かない（本丸）。"""

    _MON = date(2024, 1, 8)

    def _row(self, *, c: float, adjc: float) -> dict:
        return {"Code": "10010", "Date": "2024-01-08",
                "O": c, "H": c, "L": c, "C": c, "Vo": 5000.0,
                "AdjO": adjc, "AdjH": adjc, "AdjL": adjc, "AdjC": adjc, "AdjVo": 6000.0,
                "AdjFactor": 1.0}

    def _run(self, db, row):
        with patch("collector_prices._jquants_fetch_date",
                   new_callable=AsyncMock, return_value=[row]):
            with patch("collector_prices.record_prices_batch", return_value=1) as batch:
                with patch("collector_prices.trim_daily", return_value=0):
                    with patch.dict(os.environ, {"JQUANTS_API_KEY": "test-key"}):
                        with patch("collector_prices.JQUANTS_RATE_SLEEP", 0):
                            result = asyncio.run(collect_stock_price_history_jquants(
                                db, date_from=self._MON, date_to=self._MON))
        return result, batch

    def _add_company(self, db, make_company):
        db.add(make_company(edinet_code="E00001", sec_code="1001", name="テスト"))
        db.commit()

    def test_writes_when_the_adjustment_matches(self, db, make_company):
        self._add_company(db, make_company)
        result, batch = self._run(db, self._row(c=1005.0, adjc=1005.0))
        batch.assert_called_once()
        assert result["scale_mismatch"] == 0
        assert result["scale_mismatch_companies"] == []

    def test_does_not_write_when_the_adjustment_differs(self, db, make_company):
        self._add_company(db, make_company)
        result, batch = self._run(db, self._row(c=2768.0, adjc=2306.7))
        batch.assert_not_called()
        assert result["scale_mismatch"] == 1
        assert result["scale_mismatch_companies"] == ["E00001"]

    def test_rounding_difference_still_gets_written(self, db, make_company):
        """1円の丸め差で公式値を捨てない（捨てると是正の機会を全社で失う）。"""
        self._add_company(db, make_company)
        result, batch = self._run(db, self._row(c=1005.0, adjc=1005.4))
        batch.assert_called_once()
        assert result["scale_mismatch"] == 0
