"""株価収集関数のユニットテスト（JQuants版 / Yahoo backfill）。

collector.py の HTTP ヘルパー（fetch_yahoo_history / _jquants_fetch_date）と
DB 書き込み（record_prices_batch / trim_daily）をモックすることで
ネットワーク通信・PostgreSQL なしで各収集ブランチを検証する。
"""
import asyncio
import os
import sys
from datetime import date, timedelta
from unittest.mock import AsyncMock, patch

import httpx
import pytest


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _const(response: httpx.Response):
    def handler(request):
        return response
    return handler

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from collector import (
    JQUANTS_MAX_CONSECUTIVE_FORBIDDEN,
    JQuantsAccessError, JQuantsOutOfCoverage, JQuantsRateLimited,
    backfill_historical_stock_prices_yahoo,
    backfill_weekly_history_yahoo,
    collect_stock_price_history_jquants,
)
from corporate_actions import load_jquants_adj_factor_events
from database import FinancialRecord, JQuantsAdjFactorEvent, aggregate_weeks


# ── Yahoo backfill：backfill_historical_stock_prices_yahoo ───────────────────

class TestBackfillYahooNearestMatch:
    """Yahoo backfill の period_end 近傍マッチングの境界値テスト（fetch_yahoo_history
    をモックし、_nearest_price 経由の最近傍選択を統合レベルで検証する）。"""

    # default period_end="2023-03-31" は cutoff（today-730日）より前で backfill 対象。
    _PERIOD_END = "2023-03-31"

    def _run(self, db, rows):
        async def mock_fetch(session, ticker, d_from, d_to):
            return rows

        with patch("collector_prices.fetch_yahoo_history", new=mock_fetch):
            with patch("collector_prices.YAHOO_STOCK_RATE_SLEEP", 0):
                return asyncio.run(backfill_historical_stock_prices_yahoo(db))

    def test_picks_nearest_when_both_sides_present(self, db, make_company, make_fin):
        """period_end の前後どちらにも候補があるとき、より近い日付の終値を採用する。"""
        db.add(make_company(edinet_code="E00001", sec_code="1001"))
        db.add(make_fin(period_end=self._PERIOD_END))
        db.commit()

        # 2023-03-31 に対し前(03-20:11日)より後(04-01:1日)が近い
        updated = self._run(db, [
            {"trade_date": "2023-03-20", "close": 900.0},
            {"trade_date": "2023-04-01", "close": 1100.0},
        ])

        assert updated == 1
        rec = db.query(FinancialRecord).first()
        assert rec.stock_price == 1100.0

    def test_no_update_when_gap_exceeded(self, db, make_company, make_fin):
        """最近傍でも MAX_GAP_DAYS(30日)を超える場合は更新しない。"""
        db.add(make_company(edinet_code="E00001", sec_code="1001"))
        db.add(make_fin(period_end=self._PERIOD_END))
        db.commit()

        # 2023-03-31 から最も近い候補でも 60 日以上離れている
        updated = self._run(db, [
            {"trade_date": "2023-01-15", "close": 900.0},
            {"trade_date": "2023-06-15", "close": 1100.0},
        ])

        assert updated == 0
        rec = db.query(FinancialRecord).first()
        assert rec.stock_price is None

    def test_no_target_records_returns_zero(self, db, make_company, make_fin):
        """stock_price が既に埋まっているレコードは対象外（NULL のみ補完）。"""
        db.add(make_company(edinet_code="E00001", sec_code="1001"))
        db.add(make_fin(period_end=self._PERIOD_END, stock_price=500.0))
        db.commit()

        updated = self._run(db, [{"trade_date": "2023-03-30", "close": 1000.0}])
        assert updated == 0


# ── 週次バックフィル：backfill_weekly_history_yahoo（#198）────────────────────

class TestBackfillWeeklyHistoryYahoo:
    """stock_price_weekly 過去延伸の対象選定ロジックを検証する。

    record_prices_batch は Postgres 専用（pg_insert）のためモックし、fetch_yahoo_history へ
    渡される (ticker, d_from, d_to) を捕捉して「どの社をどの範囲で取得するか」を確認する。
    """

    def _run(self, db, years_back=5):
        fetch_calls: list = []

        async def mock_fetch(session, ticker, d_from, d_to):
            fetch_calls.append((ticker, d_from, d_to))
            return []  # 取得 0 件（保存経路は別途モック）

        with patch("collector_prices.fetch_yahoo_history", new=mock_fetch):
            with patch("collector_prices.record_prices_batch", return_value=0):
                with patch("collector_prices.YAHOO_STOCK_RATE_SLEEP", 0):
                    result = asyncio.run(
                        backfill_weekly_history_yahoo(db, years_back=years_back))
        return result, fetch_calls

    def test_skips_already_covered_company(self, db, make_company, make_weekly):
        """週次の最古日が floor(today-years_back) 以前の社は取得対象外。"""
        old = (date.today() - timedelta(days=365 * 6)).strftime("%Y-%m-%d")
        db.add(make_company(edinet_code="E00001", sec_code="1001"))
        db.add(make_weekly(edinet_code="E00001", trade_date=old, close_last=1000.0))
        db.commit()

        result, fetch_calls = self._run(db, years_back=5)
        assert fetch_calls == []
        assert result.get("skipped") is True
        assert result.get("companies") == 0

    def test_extends_company_with_recent_only_weekly(self, db, make_company, make_weekly):
        """週次が直近2年分しかない社は floor〜最古日 で取得される（最古日を含む・#1624）。"""
        oldest = (date.today() - timedelta(days=365 * 2)).strftime("%Y-%m-%d")
        db.add(make_company(edinet_code="E00001", sec_code="1001"))
        db.add(make_weekly(edinet_code="E00001", trade_date=oldest, close_last=1000.0))
        db.commit()

        result, fetch_calls = self._run(db, years_back=5)
        assert len(fetch_calls) == 1
        ticker, d_from, d_to = fetch_calls[0]
        assert ticker == "1001.T"
        floor_d = date(date.today().year - 5, date.today().month, date.today().day)
        assert d_from == floor_d.strftime("%Y%m%d")
        assert d_to == oldest.replace("-", "")
        assert result.get("companies") == 1

    def test_fetches_full_range_when_no_weekly(self, db, make_company):
        """週次が未収集の社は floor〜today の全範囲で取得される。"""
        db.add(make_company(edinet_code="E00001", sec_code="1001"))
        db.commit()

        _, fetch_calls = self._run(db, years_back=5)
        assert len(fetch_calls) == 1
        ticker, d_from, d_to = fetch_calls[0]
        assert ticker == "1001.T"
        assert d_to == date.today().strftime("%Y%m%d")

    # つなぎ目の週。DB の最古の行は、週の最終営業日（金曜）の終値を持つ
    SEAM = [("2024-05-23", 98.0), ("2024-05-24", 99.0),
            ("2024-05-27", 100.0), ("2024-05-28", 101.0), ("2024-05-29", 102.0), ("2024-05-30", 103.0),
            ("2024-05-31", 105.0)]

    def _written(self, db, make_company, make_weekly, bars):
        """`bars` を持つ Yahoo から遡ったとき、書かれる行を週へ集約して返す {週の月曜: (最終日, 終値, 日数)}。"""
        db.add(make_company(edinet_code="E00001", sec_code="1001"))
        db.add(make_weekly(edinet_code="E00001", trade_date="2024-05-31", close_last=105.0))
        db.commit()

        async def mock_fetch(session, ticker, d_from, d_to, **kw):
            return [{"trade_date": d, "close": c, "volume": 1.0} for d, c in bars
                    if d_from <= d.replace("-", "") <= d_to]

        with (
            patch("collector_prices.fetch_yahoo_history", new=mock_fetch),
            patch("collector_prices.record_prices_batch", return_value=0) as rec,
            patch("collector_prices.YAHOO_STOCK_RATE_SLEEP", 0),
        ):
            asyncio.run(backfill_weekly_history_yahoo(db, years_back=date.today().year - 2020))
        rows = [r for call in rec.call_args_list for r in call.args[1]]
        return {w["week_start"]: (w["trade_date"], w["close_last"], w["n_days"]) for w in aggregate_weeks(
            (r["edinet_code"], r["trade_date"], r["close"], r["volume"]) for r in rows)}

    def test_the_seam_week_keeps_its_last_day(self, db, make_company, make_weekly):
        """週次は日次から丸ごと作り直す。つなぎ目の週を金曜抜きで取ると、金曜の行を木曜の値で上書きする（#1624）。"""
        got = self._written(db, make_company, make_weekly, self.SEAM)
        assert got == {"2024-05-20": ("2024-05-24", 99.0, 2), "2024-05-27": ("2024-05-31", 105.0, 5)}

    def test_the_seam_week_is_left_alone_when_yahoo_lacks_its_last_day(self, db, make_company, make_weekly):
        got = self._written(db, make_company, make_weekly, self.SEAM[:-1])
        assert got == {"2024-05-20": ("2024-05-24", 99.0, 2)}

    def test_a_scaled_answer_is_caught_on_the_seam_day_itself(self, db, make_company, make_weekly):
        """同じ日を取っても、桁違いの検査は DB の値と比べる（Yahoo の値で隠れない・#765）。"""
        assert self._written(db, make_company, make_weekly, [(d, c * 20_000_000) for d, c in self.SEAM]) == {}

    def test_scaled_history_against_oldest_week_is_not_written(
            self, db, make_company, make_weekly):
        """過去側が比率倍で返ったら、DB の最古の週との境目の段差で社ごと書かない（#765）。

        検体は E03530（8303 SBI新生銀行）: Yahoo は split 1:20,000,000 で 2,766 を
        55,319,998,464 として返す。再上場後の DB の最古週は 1,731。
        """
        oldest = (date.today() - timedelta(days=365 * 2)).strftime("%Y-%m-%d")
        db.add(make_company(edinet_code="E03530", sec_code="8303"))
        db.add(make_weekly(edinet_code="E03530", trade_date=oldest, close_last=1731.0))
        db.commit()
        before = (date.today() - timedelta(days=365 * 3)).isoformat()

        async def mock_fetch(session, ticker, d_from, d_to, **kw):
            return [{"trade_date": before, "close": 55319998464.0, "volume": 0.0}]

        with (
            patch("collector_prices.fetch_yahoo_history", new=mock_fetch),
            patch("collector_prices.record_prices_batch", return_value=0) as rec,
            patch("collector_prices.YAHOO_STOCK_RATE_SLEEP", 0),
        ):
            result = asyncio.run(backfill_weekly_history_yahoo(db, years_back=5))

        rec.assert_not_called()
        assert result["scale_rejected"] == 1


# ── JQuants版：collect_stock_price_history_jquants ───────────────────────────

class TestCollectJQuantsHistory:
    """JQuants 経由の日次株価収集ロジックのテスト（HTTP 通信・DB 書き込みはモック）。"""

    # 祝日の影響を受けない固定月曜日
    _MON = date(2024, 1, 8)
    _TUE = date(2024, 1, 9)

    def _add_company(self, db, make_company):
        db.add(make_company(edinet_code="E00001", sec_code="1001", name="テスト"))
        db.commit()

    def test_normal_upsert_reflects_in_result(self, db, make_company):
        """正常系: 取得した日次 OHLCV が DB に upsert され件数が返り値に反映される。"""
        self._add_company(db, make_company)
        jquants_row = {
            "Code": "10010", "Date": "2024-01-08",
            "O": 1000.0, "H": 1010.0, "L": 990.0, "C": 1005.0, "Vo": 10000.0,
            "AdjO": 1000.0, "AdjH": 1010.0, "AdjL": 990.0, "AdjC": 1005.0, "AdjVo": 10000.0,
            "AdjFactor": 1.0,
        }

        with patch("collector_prices._jquants_fetch_date",
                   new_callable=AsyncMock, return_value=[jquants_row]):
            with patch("collector_prices.record_prices_batch", return_value=1) as mock_batch:
                with patch("collector_prices.trim_daily", return_value=0):
                    with patch.dict(os.environ, {"JQUANTS_API_KEY": "test-key"}):
                        with patch("collector_prices.JQUANTS_RATE_SLEEP", 0):
                            result = asyncio.run(
                                collect_stock_price_history_jquants(
                                    db, date_from=self._MON, date_to=self._MON,
                                )
                            )

        assert result["cancelled"] is False
        assert result["upserted"] == 1
        mock_batch.assert_called_once()

    def test_skips_rows_whose_adjustment_differs(self, db, make_company):
        """AdjC と C が乖離する行は**書かない**（#620。旧 test_uses_adjusted_close_not_unadjusted）。

        #314 は「未調整 C を使うと分割日で系列が段差になる」として調整後 AdjC を採った。
        列マッピングはそのままだが、**同じ `close` 列を毎晩 Yahoo も埋める**ことが #620 で
        分かった。Yahoo は無償割当を splits として持たないので、調整差のある社では2つの
        スケールが日付で交互に入り、帯の両端に企業イベントではない段差ができる。
        したがって「調整の中身が食い違う行」は採らず、Yahoo スケールで一貫させる。
        書かれた行では AdjC == C なので、#314 の懸念（分割日の段差）はそのまま消える。
        """
        self._add_company(db, make_company)
        jquants_row = {
            "Code": "10010", "Date": "2024-01-08",
            "O": 2000.0, "H": 2020.0, "L": 1980.0, "C": 2010.0, "Vo": 5000.0,
            "AdjO": 1000.0, "AdjH": 1010.0, "AdjL": 990.0, "AdjC": 1005.0, "AdjVo": 10000.0,
            "AdjFactor": 0.5,
        }

        with patch("collector_prices._jquants_fetch_date",
                   new_callable=AsyncMock, return_value=[jquants_row]):
            with patch("collector_prices.record_prices_batch", return_value=1) as mock_batch:
                with patch("collector_prices.trim_daily", return_value=0):
                    with patch.dict(os.environ, {"JQUANTS_API_KEY": "test-key"}):
                        with patch("collector_prices.JQUANTS_RATE_SLEEP", 0):
                            result = asyncio.run(
                                collect_stock_price_history_jquants(
                                    db, date_from=self._MON, date_to=self._MON,
                                )
                            )

        mock_batch.assert_not_called()
        assert result["scale_mismatch"] == 1
        assert result["scale_mismatch_companies"] == ["E00001"]

    def _run_spinoff_row(self, db, make_company, day: date, close: float):
        """登録済みスピンオフ社 E02086（6676・権利落ち 2024-09-27・#568）の1行を流す。"""
        db.add(make_company(edinet_code="E02086", sec_code="6676", name="株式会社バッファロー"))
        db.commit()
        # 公式はスピンオフを調整しない＝`AdjC == C`（#620 の選別を素通りする形）
        jquants_row = {
            "Code": "66760", "Date": day.isoformat(),
            "O": close, "H": close, "L": close, "C": close, "Vo": 1000.0,
            "AdjO": close, "AdjH": close, "AdjL": close, "AdjC": close, "AdjVo": 1000.0,
            "AdjFactor": 1.0,
        }
        with patch("collector_prices._jquants_fetch_date",
                   new_callable=AsyncMock, return_value=[jquants_row]):
            with patch("collector_prices.record_prices_batch", return_value=1) as mock_batch:
                with patch("collector_prices.trim_daily", return_value=0):
                    with patch.dict(os.environ, {"JQUANTS_API_KEY": "test-key"}):
                        with patch("collector_prices.JQUANTS_RATE_SLEEP", 0):
                            result = asyncio.run(
                                collect_stock_price_history_jquants(
                                    db, date_from=day, date_to=day,
                                )
                            )
        return result, mock_batch

    def test_skips_rows_before_registered_spinoff_ex_date(self, db, make_company):
        """登録済みスピンオフの権利落ち日より前は**書かない**（#651）。

        公式 `AdjC` はスピンオフを調整せず `AdjC == C` のままなので #620 の選別を素通りするが、
        DB（Yahoo）は権利落ち前へ係数を掛けたスケールで持つ＝書けば1列に2つのスケールが入る。
        3820円は権利付最終日 2024-09-26 の終値（登録表の根拠）。
        """
        result, mock_batch = self._run_spinoff_row(db, make_company, date(2024, 9, 26), 3820.0)

        mock_batch.assert_not_called()
        assert result["spinoff_unadjusted"] == 1
        assert result["spinoff_unadjusted_companies"] == ["E02086"]
        assert result["scale_mismatch"] == 0   # 分割の選別とは混ぜない

    def test_writes_registered_spinoff_rows_on_or_after_ex_date(self, db, make_company):
        """権利落ち日以降は公式と Yahoo のスケールが一致する＝従来どおり書く（#651）。"""
        result, mock_batch = self._run_spinoff_row(db, make_company, date(2024, 10, 4), 1140.0)

        mock_batch.assert_called_once()
        assert result["spinoff_unadjusted"] == 0
        assert result["spinoff_unadjusted_companies"] == []

    def _run_rows(self, db, rows):
        with patch("collector_prices._jquants_fetch_date",
                   new_callable=AsyncMock, return_value=rows):
            with patch("collector_prices.record_prices_batch", return_value=1):
                with patch("collector_prices.trim_daily", return_value=0):
                    with patch.dict(os.environ, {"JQUANTS_API_KEY": "test-key"}):
                        with patch("collector_prices.JQUANTS_RATE_SLEEP", 0):
                            return asyncio.run(collect_stock_price_history_jquants(
                                db, date_from=self._MON, date_to=self._MON))

    @staticmethod
    def _bar(code, *, adj_factor, c=1005.0, adjc=1005.0, date_str="2024-01-08"):
        return {"Code": code, "Date": date_str, "O": c, "H": c, "L": c, "C": c, "Vo": 1.0,
                "AdjO": adjc, "AdjH": adjc, "AdjL": adjc, "AdjC": adjc, "AdjVo": 1.0,
                "AdjFactor": adj_factor}

    def test_official_adj_factor_events_are_kept(self, db, make_company):
        """捨てていた公式 `AdjFactor` のイベントを残す（#661）。API 呼び出しは増えない。

        分割の日は `AdjC != C` で価格行を**書かない**日と重なりやすいので、選別の後ろではなく
        前で拾う。価格行が捨てられても、イベントは残ること。
        """
        self._add_company(db, make_company)
        result = self._run_rows(db, [self._bar("10010", adj_factor=0.5, c=2010.0, adjc=1005.0)])

        assert result["scale_mismatch"] == 1              # 価格行は従来どおり書かない
        assert result["adj_factor_events"] == 1
        assert load_jquants_adj_factor_events(db) == {"E00001": [("2024-01-08", 0.5)]}
        assert db.query(JQuantsAdjFactorEvent).one().jq_code == "10010"

    def test_non_events_and_other_share_classes_are_not_kept(self, db, make_company):
        """`AdjFactor` が 1 のゆらぎの範囲・欠損の行と、優先株など末尾0でないコードは残さない
        （別クラスの係数を普通株の社へ付けない・#465）。"""
        self._add_company(db, make_company)
        result = self._run_rows(db, [
            self._bar("10010", adj_factor=1.0 + 1e-9),
            self._bar("10010", adj_factor=None),
            self._bar("10015", adj_factor=0.5),
        ])
        assert result["adj_factor_events"] == 0
        assert load_jquants_adj_factor_events(db) == {}

    def test_spinoff_filtered_rows_still_keep_their_event(self, db, make_company):
        """スピンオフの選別（#651）で価格行を捨てる日でも、イベントの記録は選別と独立。"""
        db.add(make_company(edinet_code="E02086", sec_code="6676", name="株式会社バッファロー"))
        db.commit()
        with patch("collector_prices._jquants_fetch_date", new_callable=AsyncMock,
                   return_value=[self._bar("66760", adj_factor=0.5, c=3820.0, adjc=3820.0,
                                           date_str="2024-09-26")]):
            with patch("collector_prices.record_prices_batch", return_value=1):
                with patch("collector_prices.trim_daily", return_value=0):
                    with patch.dict(os.environ, {"JQUANTS_API_KEY": "test-key"}):
                        with patch("collector_prices.JQUANTS_RATE_SLEEP", 0):
                            result = asyncio.run(collect_stock_price_history_jquants(
                                db, date_from=date(2024, 9, 26), date_to=date(2024, 9, 26)))
        assert result["spinoff_unadjusted"] == 1
        assert load_jquants_adj_factor_events(db) == {"E02086": [("2024-09-26", 0.5)]}

    def test_failed_event_write_does_not_hide_the_price_result(self, db, make_company):
        """イベントを書けなくても価格収集の結果は返し、失敗は 0 件ではなく None で示す。"""
        from sqlalchemy.exc import OperationalError

        self._add_company(db, make_company)
        with patch("collector_prices.upsert_jquants_adj_factor_events",
                   side_effect=OperationalError("stmt", {}, Exception("boom"))):
            result = self._run_rows(db, [self._bar("10010", adj_factor=0.5)])
        assert result["upserted"] == 1
        assert result["adj_factor_events"] is None

    # ── 残す `C ÷ AdjC`（#1357） ──
    def _stored(self, db):
        import json

        from database import KEY_JQUANTS_PENDING_ADJ, get_setting
        raw = get_setting(db, KEY_JQUANTS_PENDING_ADJ)
        return None if raw is None else json.loads(raw)

    def test_ratio_of_the_latest_day_is_kept(self, db, make_company):
        """食い違う行は価格としては書かない（#620）が、比は残す。食い違わない社は持たない。"""
        self._add_company(db, make_company)
        db.add(make_company(edinet_code="E00002", sec_code="1002"))
        db.commit()
        with patch("collector_prices.PENDING_ADJ_MIN_COMPANIES", 2):
            result = self._run_rows(db, [self._bar("10010", adj_factor=1.0, c=2010.0, adjc=201.0),
                                         self._bar("10020", adj_factor=1.0),
                                         self._bar("10025", adj_factor=1.0, c=900.0, adjc=90.0)])   # 優先株
        assert result["scale_mismatch"] == 2 and result["pending_adj"] == "2024-01-08"
        doc = self._stored(db)
        assert (doc["as_of"], doc["n_companies"]) == ("2024-01-08", 2)
        assert doc["ratios"] == {"E00001": {"ratio": pytest.approx(10.0), "adj_close": 201.0}}

    def test_incomplete_day_is_not_kept(self, db, make_company):
        """社数の足りない日（応答が途中で切れた日）を残すと、載らなかった社の分割が「無かった」になる。"""
        self._add_company(db, make_company)
        result = self._run_rows(db, [self._bar("10010", adj_factor=1.0, c=2010.0, adjc=201.0)])
        assert result["pending_adj"] == "" and self._stored(db) is None

    def test_snapshot_refuses_a_day_with_too_few_companies(self):
        from collector_prices import PENDING_ADJ_MIN_COMPANIES, pending_adj_snapshot
        closes = {f"E{i:05d}": (100.0, 100.0) for i in range(PENDING_ADJ_MIN_COMPANIES - 1)}
        assert pending_adj_snapshot([("2026-09-09", closes)], {}) is None
        assert pending_adj_snapshot([], {}) is None
        closes["E99999"] = (1000.0, 100.0)
        assert pending_adj_snapshot([("2026-09-09", closes)], {})["ratios"] == {
            "E99999": {"ratio": 10.0, "adj_close": 100.0}}

    # ── 最新の日に取引の無い社（#1359） ──
    @staticmethod
    def _snapshot(*days, official=None):
        from collector_prices import pending_adj_snapshot
        with patch("collector_prices.PENDING_ADJ_MIN_COMPANIES", 1):
            return pending_adj_snapshot([(d, {"E99998": (50.0, 50.0), **c}) for d, c in days], official or {})

    def test_company_without_a_trade_uses_the_day_before(self):
        """取引の無い日は公式の終値が無い。その晩だけ補正が外れないよう、前の日の値で埋める。"""
        doc = self._snapshot(("2026-09-07", {"E00001": (3000.0, 300.0)}), ("2026-09-08", {"E00001": (2000.0, 200.0)}),
                             ("2026-09-09", {}))
        assert doc["as_of"] == "2026-09-09" and doc["n_companies"] == 1
        assert doc["ratios"] == {"E00001": {"ratio": 10.0, "adj_close": 200.0, "price_date": "2026-09-08"}}

    def test_the_latest_day_wins_over_the_day_before(self):
        doc = self._snapshot(("2026-09-08", {"E00001": (2000.0, 200.0), "E00002": (900.0, 300.0)}),
                             ("2026-09-09", {"E00001": (1900.0, 380.0), "E00002": (310.0, 310.0)}))
        assert doc["ratios"] == {"E00001": {"ratio": 5.0, "adj_close": 380.0}}

    @pytest.mark.parametrize("events, kept", [
        ([("2026-09-09", 0.1)], None),              # 間に分割＝公式の期日から 1 回だけ掛かる。残さない
        ([("2026-09-09", 0.5)], 5.0),               # 間の 1 つだけ割り戻し、その後の分割は残す
        ([("2026-09-08", 0.5)], 10.0),              # 値の日と同じ日の権利落ち＝その値はもう分割後
        ([("2026-09-10", 0.5)], 10.0),              # 残した日より後＝まだ残っている
        ([("2026-09-09", 0.5), ("2026-09-09", 0.4)], 2.0),
        ([("2026-09-09", 0.0)], 10.0),              # 壊れた係数は使わない
    ])
    def test_split_between_the_two_days_is_taken_out(self, events, kept):
        """残す比は必ず「残した日より後」の分にそろえる。そろえないと同じ分割を 2 回掛ける。"""
        doc = self._snapshot(("2026-09-08", {"E00001": (2000.0, 200.0)}), ("2026-09-09", {}),
                             official={"E00001": events, "E00002": [("2026-09-09", 0.1)]})
        got = doc["ratios"].get("E00001")
        assert got is None if kept is None else got["ratio"] == pytest.approx(kept)

    def test_unadjusted_company_is_not_filled(self):
        doc = self._snapshot(("2026-09-08", {"E00001": (2000.0, 2000.0)}), ("2026-09-09", {}))
        assert doc["ratios"] == {}

    def _run_days(self, db, pages, first, last):
        with patch("collector_prices.PENDING_ADJ_MIN_COMPANIES", 1), \
             patch("collector_prices._jquants_fetch_date", new_callable=AsyncMock, side_effect=pages), \
             patch("collector_prices.record_prices_batch", return_value=1), \
             patch("collector_prices.trim_daily", return_value=0), \
             patch.dict(os.environ, {"JQUANTS_API_KEY": "test-key"}), \
             patch("collector_prices.JQUANTS_RATE_SLEEP", 0):
            return asyncio.run(collect_stock_price_history_jquants(
                db, date_from=date.fromisoformat(first), date_to=date.fromisoformat(last)))

    @pytest.mark.parametrize("n_days, kept", [(5, ["E00001"]), (6, [])])
    def test_only_the_last_days_of_the_same_run_are_used(self, db, make_company, caplog, n_days, kept):
        """前の日の値は、同じ晩に受け取った直近 5 営業日に限る（古い値や上場廃止の社を残さない）。"""
        self._add_company(db, make_company)
        db.add(make_company(edinet_code="E00002", sec_code="1002"))
        db.commit()
        days = ["2024-01-08", "2024-01-09", "2024-01-10", "2024-01-11", "2024-01-12", "2024-01-15"][:n_days]
        pages = [[self._bar("10010", adj_factor=1.0, c=None if i else 2010.0, adjc=None if i else 201.0, date_str=d),
                  self._bar("10020", adj_factor=1.0, date_str=d)] for i, d in enumerate(days)]
        with caplog.at_level("INFO", logger="collector"):
            result = self._run_days(db, pages, days[0], days[-1])
        assert result["pending_adj"] == days[-1]
        assert list(self._stored(db)["ratios"]) == kept
        assert ("E00001@2024-01-08" in caplog.text) is bool(kept)

    def test_split_first_seen_tonight_is_taken_out(self, db, make_company):
        """間の分割の記録が今夜の応答で初めて届いた場合も割り戻す（記録を先に書いてから残す）。"""
        self._add_company(db, make_company)
        db.add(make_company(edinet_code="E00002", sec_code="1002"))
        db.commit()
        pages = [[self._bar("10010", adj_factor=1.0, c=2010.0, adjc=201.0), self._bar("10020", adj_factor=1.0)],
                 [self._bar("10010", adj_factor=0.1, c=None, adjc=None, date_str="2024-01-09"),
                  self._bar("10020", adj_factor=1.0, date_str="2024-01-09")]]
        self._run_days(db, pages, "2024-01-08", "2024-01-09")
        assert load_jquants_adj_factor_events(db) == {"E00001": [("2024-01-09", 0.1)]}
        assert self._stored(db)["ratios"] == {}

    def test_event_read_failure_keeps_the_previous_value(self, db, make_company):
        """記録を読めなければ割り戻せない。残さず None で返す（前に残した値のまま・価格収集の結果は返す）。"""
        from sqlalchemy.exc import OperationalError

        self._add_company(db, make_company)
        with patch("collector_prices.PENDING_ADJ_MIN_COMPANIES", 1), \
             patch("collector_prices.load_jquants_adj_factor_events",
                   side_effect=OperationalError("stmt", {}, Exception("boom"))):
            result = self._run_rows(db, [self._bar("10010", adj_factor=1.0)])
        assert result["upserted"] == 1 and result["pending_adj"] is None and self._stored(db) is None

    def test_incomplete_latest_day_falls_back_to_the_day_before(self, db, make_company):
        """最新の日が途中で切れていたら、その前のそろった日を残す（切れた日で置き換えない）。"""
        self._add_company(db, make_company)
        db.add(make_company(edinet_code="E00002", sec_code="1002"))
        db.commit()
        full = [self._bar("10010", adj_factor=1.0, c=2010.0, adjc=201.0), self._bar("10020", adj_factor=1.0)]
        cut = [self._bar("10020", adj_factor=1.0, date_str="2024-01-09")]
        with patch("collector_prices.PENDING_ADJ_MIN_COMPANIES", 2), \
             patch("collector_prices._jquants_fetch_date", new_callable=AsyncMock, side_effect=[full, cut]), \
             patch("collector_prices.record_prices_batch", return_value=1), \
             patch("collector_prices.trim_daily", return_value=0), \
             patch.dict(os.environ, {"JQUANTS_API_KEY": "test-key"}), \
             patch("collector_prices.JQUANTS_RATE_SLEEP", 0):
            result = asyncio.run(collect_stock_price_history_jquants(
                db, date_from=date(2024, 1, 8), date_to=date(2024, 1, 9)))
        assert result["pending_adj"] == "2024-01-08"
        assert list(self._stored(db)["ratios"]) == ["E00001"]

    def test_older_day_does_not_overwrite_a_newer_one(self, db, make_company):
        """過去の日付の取り直し（手動の収集）が、新しい日の値を消さない。"""
        from collector_prices import record_pending_adj
        assert record_pending_adj(db, {"version": 1, "as_of": "2026-09-09", "n_companies": 1, "ratios": {}})
        assert not record_pending_adj(db, {"version": 1, "as_of": "2026-09-08", "n_companies": 1, "ratios": {}})
        assert self._stored(db)["as_of"] == "2026-09-09"

    def test_failed_write_does_not_hide_the_price_result(self, db, make_company):
        from sqlalchemy.exc import OperationalError

        self._add_company(db, make_company)
        with patch("collector_prices.PENDING_ADJ_MIN_COMPANIES", 1), \
             patch("collector_prices.record_pending_adj",
                   side_effect=OperationalError("stmt", {}, Exception("boom"))):
            result = self._run_rows(db, [self._bar("10010", adj_factor=1.0)])
        assert result["upserted"] == 1 and result["pending_adj"] is None

    def test_cancel_check_stops_jquants(self, db, make_company):
        """cancel_check が True を返すと処理が中断され cancelled: True が返る。"""
        self._add_company(db, make_company)

        with patch("collector_prices._jquants_fetch_date",
                   new_callable=AsyncMock, return_value=[]):
            with patch("collector_prices.record_prices_batch", return_value=0):
                with patch("collector_prices.trim_daily", return_value=0):
                    with patch.dict(os.environ, {"JQUANTS_API_KEY": "test-key"}):
                        with patch("collector_prices.JQUANTS_RATE_SLEEP", 0):
                            result = asyncio.run(
                                collect_stock_price_history_jquants(
                                    db,
                                    date_from=self._MON,
                                    date_to=self._TUE,
                                    cancel_check=lambda: True,
                                )
                            )

        assert result["cancelled"] is True

    def test_empty_api_response_yields_zero_upserts(self, db, make_company):
        """API が空レスポンスを返す日付（非営業日等）は upsert されない。"""
        self._add_company(db, make_company)

        with patch("collector_prices._jquants_fetch_date",
                   new_callable=AsyncMock, return_value=[]):
            with patch("collector_prices.record_prices_batch", return_value=0) as mock_batch:
                with patch("collector_prices.trim_daily", return_value=0):
                    with patch.dict(os.environ, {"JQUANTS_API_KEY": "test-key"}):
                        with patch("collector_prices.JQUANTS_RATE_SLEEP", 0):
                            result = asyncio.run(
                                collect_stock_price_history_jquants(
                                    db,
                                    date_from=self._MON,
                                    date_to=self._TUE,
                                )
                            )

        assert result["cancelled"] is False
        assert result["upserted"] == 0
        # 空レスポンスのため record_prices_batch は呼ばれない
        mock_batch.assert_not_called()

    def test_syncs_is_active_from_equity_master(self, db, make_company):
        """J-Quants /equities/master の現在の上場銘柄集合と companies.is_active を同期する（#315・#462）。"""
        from database import Company
        self._add_company(db, make_company)   # E00001 / sec_code=1001
        db.add(make_company(edinet_code="E00002", sec_code="1002", name="廃止予定"))
        db.commit()

        with patch("collector_prices._jquants_fetch_date",
                   new_callable=AsyncMock, return_value=[]):
            with patch("collector_prices.record_prices_batch", return_value=0):
                with patch("collector_prices.trim_daily", return_value=0):
                    with patch("collector_prices._fetch_jquants_equity_master",
                               new_callable=AsyncMock, return_value=({"1001"}, None)):
                        with patch.dict(os.environ, {"JQUANTS_API_KEY": "test-key"}):
                            with patch("collector_prices.JQUANTS_RATE_SLEEP", 0):
                                asyncio.run(
                                    collect_stock_price_history_jquants(
                                        db, date_from=self._MON, date_to=self._MON,
                                    )
                                )

        co1 = db.query(Company).filter_by(edinet_code="E00001").one()
        co2 = db.query(Company).filter_by(edinet_code="E00002").one()
        assert co1.is_active is True
        assert co2.is_active is False
        assert co2.delisted_date is not None

    def test_equity_master_fetch_failure_skips_sync(self, db, make_company):
        """/equities/master 取得失敗（active_codes 空）時は同期をスキップし、既存 is_active を保つ。"""
        from database import Company
        self._add_company(db, make_company)   # E00001 / sec_code=1001
        db.commit()

        with patch("collector_prices._jquants_fetch_date",
                   new_callable=AsyncMock, return_value=[]):
            with patch("collector_prices.record_prices_batch", return_value=0):
                with patch("collector_prices.trim_daily", return_value=0):
                    with patch("collector_prices._fetch_jquants_equity_master",
                               new_callable=AsyncMock, return_value=(set(), None)):
                        with patch.dict(os.environ, {"JQUANTS_API_KEY": "test-key"}):
                            with patch("collector_prices.JQUANTS_RATE_SLEEP", 0):
                                asyncio.run(
                                    collect_stock_price_history_jquants(
                                        db, date_from=self._MON, date_to=self._MON,
                                    )
                                )

        co1 = db.query(Company).filter_by(edinet_code="E00001").one()
        assert co1.is_active is True   # 誤って全件 delisted 化しない

    # ── 403（契約失効／プラン対象外／URL 不在）の扱い・#412 → #462 ───────────
    # **カバレッジ境界はここに来ない**（境界は 400・下の TestJquantsCoverageWindow）。
    _JQ_ROW = {
        "Code": "10010", "Date": "2024-01-09",
        # 未調整の C も持たせる（実 API は必ず返す）。持たせないと #620 の選別で
        # 「スケールを突き合わせられない行」として不採用になる。
        "O": 1000.0, "H": 1010.0, "L": 990.0, "C": 1005.0, "Vo": 10000.0,
        "AdjO": 1000.0, "AdjH": 1010.0, "AdjL": 990.0, "AdjC": 1005.0, "AdjVo": 10000.0,
    }

    def _run_jq(self, db, fetch_mock, active_codes):
        with patch("collector_prices._jquants_fetch_date", new=fetch_mock):
            with patch("collector_prices.record_prices_batch", return_value=1):
                with patch("collector_prices.trim_daily", return_value=0):
                    with patch("collector_prices._fetch_jquants_equity_master",
                               new_callable=AsyncMock, return_value=(active_codes, None)):
                        with patch.dict(os.environ, {"JQUANTS_API_KEY": "test-key"}):
                            with patch("collector_prices.JQUANTS_RATE_SLEEP", 0):
                                return asyncio.run(
                                    collect_stock_price_history_jquants(
                                        db, date_from=self._MON, date_to=self._TUE,
                                    )
                                )

    def test_403_day_is_skipped_and_collection_continues(self, db, make_company):
        """403 の日は欠測扱いでスキップし、後続日の収集を継続する（Issue #412）。"""
        self._add_company(db, make_company)

        async def fetch(session, api_key, date_str):
            if date_str == self._MON.strftime("%Y-%m-%d"):
                raise JQuantsAccessError(date_str)
            return [self._JQ_ROW]

        result = self._run_jq(db, fetch, {"1001"})

        assert result["cancelled"] is False
        assert result["forbidden"] == 1
        assert result["upserted"] == 1     # 403 の翌営業日は正常に upsert される

    def test_all_403_with_valid_key_does_not_raise(self, db, make_company):
        """全日程 403 でも例外は投げず警告のみで完走する（#425 の構造を維持）。"""
        self._add_company(db, make_company)

        async def fetch(session, api_key, date_str):
            raise JQuantsAccessError(date_str)

        result = self._run_jq(db, fetch, {"1001"})

        assert result["cancelled"] is False
        assert result["forbidden"] == result["days"] == 2
        assert result["upserted"] == 0
        assert result["all_forbidden"] is True

    def test_all_403_and_master_failure_does_not_raise(self, db, make_company):
        """全日程 403 かつ上場銘柄一覧も失敗しても例外を投げない（Issue #425 の構造を維持）。

        J-Quants（収集元A）の失敗が、同じキーに依存しない Yahoo ギャップ補完（収集元B・
        株価鮮度の実質唯一の担い手）まで巻き添えで止めるのは誤り。継続可否は結果を見て
        呼び出し側が決める。
        """
        self._add_company(db, make_company)

        async def fetch(session, api_key, date_str):
            raise JQuantsAccessError(date_str)

        result = self._run_jq(db, fetch, set())   # listed/info 失敗＝active_codes 空

        assert result["cancelled"] is False
        assert result["forbidden"] == result["days"] == 2
        assert result["all_forbidden"] is True

    def test_429_day_is_counted_apart_from_a_holiday_and_collection_continues(self, db, make_company):
        """取れなかった日を「非営業日」と記録しない。夜間は同じ窓を毎晩取り直すので、止めずに続ける。"""
        self._add_company(db, make_company)
        attempted, messages = [], []

        async def fetch(session, api_key, date_str):
            attempted.append(date_str)
            if date_str == "2024-01-08":
                raise JQuantsRateLimited(date_str)
            return []

        with patch("collector_prices._jquants_fetch_date", new=fetch), \
             patch("collector_prices.trim_daily", return_value=0), \
             patch("collector_prices._fetch_jquants_equity_master",
                   new_callable=AsyncMock, return_value=(set(), None)), \
             patch.dict(os.environ, {"JQUANTS_API_KEY": "test-key"}), \
             patch("collector_prices.JQUANTS_RATE_SLEEP", 0):
            result = asyncio.run(collect_stock_price_history_jquants(
                db, date_from=date(2024, 1, 8), date_to=date(2024, 1, 9),
                on_progress=lambda c, t, m: messages.append(m)))

        assert attempted == ["2024-01-08", "2024-01-09"]
        assert result["rate_limited"] == 1 and result["forbidden"] == 0
        by_day = {d: m for d in attempted for m in messages if d in m}
        assert "429" in by_day["2024-01-08"] and "非営業日" not in by_day["2024-01-08"]
        assert "非営業日" in by_day["2024-01-09"]

    # ── 契約失効の分離と連続403の早期打ち切り・Issue #461 ──────────────────
    def _run_jq_window(self, db, fetch_mock, days: int):
        """days 営業日ぶんの窓で収集する（早期打ち切りの検証用）。"""
        with patch("collector_prices._jquants_fetch_date", new=fetch_mock):
            with patch("collector_prices.record_prices_batch", return_value=1):
                with patch("collector_prices.trim_daily", return_value=0):
                    with patch("collector_prices._fetch_jquants_equity_master",
                               new_callable=AsyncMock, return_value=(set(), None)):
                        with patch.dict(os.environ, {"JQUANTS_API_KEY": "test-key"}):
                            with patch("collector_prices.JQUANTS_RATE_SLEEP", 0):
                                return asyncio.run(
                                    collect_stock_price_history_jquants(
                                        db, date_from=date(2024, 1, 1),
                                        date_to=date(2024, 1, 1) + timedelta(days=days),
                                    )
                                )

    def test_consecutive_403_aborts_remaining_days(self, db, make_company):
        """連続 403 が閾値に達したら残り日数を叩かない（#461）。

        契約失効・権限喪失は全日 403 になるため、打ち切らないと窓の長さ ×
        JQUANTS_RATE_SLEEP(20秒) を丸ごと捨てる（本番実測: 523営業日で174分を空振りに使い
        full-pipeline finalize が timeout・run 31126473273）。
        """
        self._add_company(db, make_company)
        attempted: list[str] = []

        async def fetch(session, api_key, date_str):
            attempted.append(date_str)
            raise JQuantsAccessError(date_str, reason="no_subscription")

        result = self._run_jq_window(db, fetch, days=40)

        assert len(attempted) == JQUANTS_MAX_CONSECUTIVE_FORBIDDEN
        assert result["aborted_days"] > 0
        assert result["forbidden"] + result["aborted_days"] == result["days"]
        assert result["all_forbidden"] is True     # 1日も取れていない事実は保たれる
        assert result["cancelled"] is False        # 例外は投げない（#425 の構造を維持）

    def test_success_resets_consecutive_counter(self, db, make_company):
        """間に成功日が挟まれば打ち切らない（403 が飛び飛びの窓を捨てない）。"""
        self._add_company(db, make_company)
        attempted: list[str] = []

        async def fetch(session, api_key, date_str):
            attempted.append(date_str)
            # 5日ごとに1日成功させる＝連続403が閾値へ届かない
            if len(attempted) % 5 == 0:
                return [{**self._JQ_ROW, "Date": date_str}]
            raise JQuantsAccessError(date_str)

        result = self._run_jq_window(db, fetch, days=40)

        assert result["aborted_days"] == 0
        assert len(attempted) == result["days"]
        assert result["all_forbidden"] is False

    def test_no_subscription_is_counted_separately(self, db, make_company):
        """契約失効は他の403と区別して数える（平常運転と読み違えない・#461）。"""
        self._add_company(db, make_company)

        async def fetch(session, api_key, date_str):
            raise JQuantsAccessError(date_str, reason="no_subscription")

        result = self._run_jq(db, fetch, set())
        assert result["no_subscription"] == result["forbidden"] == 2

    def test_other_403_is_not_counted_as_subscription_lapse(self, db, make_company):
        """プラン対象外・URL 不在の403を失効として数えない（対処が別物・#462）。"""
        self._add_company(db, make_company)

        async def fetch(session, api_key, date_str):
            raise JQuantsAccessError(date_str, reason="endpoint_missing")

        result = self._run_jq(db, fetch, set())
        assert result["no_subscription"] == 0
        assert result["forbidden"] == 2

    def test_partial_403_is_not_all_forbidden(self, db, make_company):
        """一部日だけ 403 なら all_forbidden は False（キー失効の誤検知を避ける）。"""
        self._add_company(db, make_company)

        async def fetch(session, api_key, date_str):
            if date_str == self._MON.strftime("%Y-%m-%d"):
                raise JQuantsAccessError(date_str)
            return [self._JQ_ROW]

        result = self._run_jq(db, fetch, set())

        assert result["forbidden"] == 1
        assert result["all_forbidden"] is False


class TestJquantsCoverageWindow:
    """契約カバレッジ窓（400）の扱い・#462。

    **403 はカバレッジ境界を意味しない**。2026-08-08 に契約有効な状態で実 API を叩いた結果、
    窓の外側（過去側・エンバーゴ側の両端）は 400 で
    `Your subscription covers the following dates: 2024-05-16 ~ 2026-05-16` を返した。
    #412 / #425 が「403＝カバー範囲外」と読んだ観測は、実際には契約失効だった（#461）。
    """

    _JQ_ROW = {
        "Code": "10010", "Date": "2024-01-09",
        # 未調整の C も持たせる（実 API は必ず返す）。持たせないと #620 の選別で
        # 「スケールを突き合わせられない行」として不採用になる。
        "O": 1000.0, "H": 1010.0, "L": 990.0, "C": 1005.0, "Vo": 10000.0,
        "AdjO": 1000.0, "AdjH": 1010.0, "AdjL": 990.0, "AdjC": 1005.0, "AdjVo": 10000.0,
    }

    def _add_company(self, db, make_company):
        db.add(make_company(edinet_code="E00001", sec_code="1001", name="テスト社"))
        db.commit()

    def _run(self, db, fetch_mock, date_from, date_to):
        with patch("collector_prices._jquants_fetch_date", new=fetch_mock):
            with patch("collector_prices.record_prices_batch", return_value=1):
                with patch("collector_prices.trim_daily", return_value=0):
                    with patch("collector_prices._fetch_jquants_equity_master",
                               new_callable=AsyncMock, return_value=(set(), None)):
                        with patch.dict(os.environ, {"JQUANTS_API_KEY": "test-key"}):
                            with patch("collector_prices.JQUANTS_RATE_SLEEP", 0):
                                return asyncio.run(collect_stock_price_history_jquants(
                                    db, date_from=date_from, date_to=date_to))

    def test_400_with_coverage_message_raises_out_of_coverage(self):
        """400＋covers 文言は非営業日の 400 と区別して送出する（#462）。"""
        from collector_prices import _jquants_fetch_date

        body = ('{"message": "Your subscription covers the following dates: '
                '2024-05-16 ~ 2026-05-16. If you want more data..."}')
        client = _client(_const(httpx.Response(400, text=body)))
        with pytest.raises(JQuantsOutOfCoverage) as ei:
            asyncio.run(_jquants_fetch_date(client, "key", "2026-05-18"))
        assert ei.value.cover_from == "2024-05-16"
        assert ei.value.cover_to == "2026-05-16"

    def test_400_without_coverage_message_is_holiday(self):
        """covers 文言の無い 400 は非営業日＝空リストで正常終了（従来どおり）。"""
        from collector_prices import _jquants_fetch_date

        client = _client(_const(httpx.Response(400, text='{"message": "no data"}')))
        assert asyncio.run(_jquants_fetch_date(client, "key", "2024-01-01")) == []

    def test_learned_window_skips_without_http_call(self, db, make_company):
        """窓を1日学習したら、窓外の残り日は**リクエストせず**に飛ばす（#462）。

        叩いてから 400 を受ける実装だと 1日あたり JQUANTS_RATE_SLEEP=20秒 を捨てる。
        730日窓では上限側の約60営業日が該当し、約20分の空振りになる。
        """
        self._add_company(db, make_company)
        attempted: list = []

        async def fetch(session, api_key, date_str):
            attempted.append(date_str)
            # 窓は 2024-01-01 〜 2024-01-05。以降の日付はすべて窓外
            raise JQuantsOutOfCoverage(date_str, "2024-01-01", "2024-01-05")

        result = self._run(db, fetch, date(2024, 1, 8), date(2024, 1, 19))

        assert len(attempted) == 1                      # 学習は1回で足りる
        assert result["out_of_coverage"] == result["days"] == 10
        assert result["forbidden"] == 0                 # 403 とは別集計（#462）
        assert result["all_forbidden"] is False         # 窓外は異常ではない

    def test_in_window_days_are_still_fetched(self, db, make_company):
        """窓内の日付は学習後も従来どおり取得する（窓の下限側で1日踏んだだけで止めない）。"""
        self._add_company(db, make_company)
        attempted: list = []

        async def fetch(session, api_key, date_str):
            attempted.append(date_str)
            if date_str < "2024-01-10":
                raise JQuantsOutOfCoverage(date_str, "2024-01-10", "2024-01-31")
            return [{**self._JQ_ROW, "Date": date_str}]

        result = self._run(db, fetch, date(2024, 1, 8), date(2024, 1, 12))

        # 01-08 が窓外 → 学習。01-09 は窓外なので叩かない。01-10〜01-12 は窓内で取得。
        assert attempted == ["2024-01-08", "2024-01-10", "2024-01-11", "2024-01-12"]
        assert result["out_of_coverage"] == 2
        assert result["upserted"] == 3

    def test_embargo_days_are_learned_not_hardcoded(self, db, make_company):
        """エンバーゴ境界は**API から学習**し、日数をコードに決め打ちしない（#462）。

        `today − 84日` のような固定値で窓を切ると、プランやエンバーゴが変わったときに
        取れるはずのデータを黙って捨てる（ログは平常時と区別がつかない）＝#438/#461 と
        同型の静かな劣化。学習型なら境界を1日踏むコスト（20秒）だけで自動追随する。

        **窓の下限は平日へ寄せる（#484）**: `collect_stock_price_history_jquants` は
        `weekday() < 5` で土日をリクエスト対象から外すため、`today − 60日` が週末に
        当たる週は最古の試行日が翌営業日へずれる。暦日をそのまま期待すると曜日次第で
        落ちる（2026-08-13 は `today − 60日` が日曜で main が赤になった）。
        """
        self._add_company(db, make_company)
        attempted: list = []
        today = date.today()
        date_from = today - timedelta(days=60)
        while date_from.weekday() >= 5:
            date_from += timedelta(days=1)
        # API 側のエンバーゴが 40日へ短縮された想定。決め打ち 84日なら取り逃す領域。
        cutoff = today - timedelta(days=40)

        async def fetch(session, api_key, date_str):
            attempted.append(date_str)
            if date_str > cutoff.strftime("%Y-%m-%d"):
                raise JQuantsOutOfCoverage(
                    date_str, "2024-01-01", cutoff.strftime("%Y-%m-%d"))
            return [{**self._JQ_ROW, "Date": date_str}]

        result = self._run(db, fetch, date_from, today - timedelta(days=30))

        # 短縮後に取得可能になった 60〜40日前は取り逃さない
        assert min(attempted) == date_from.strftime("%Y-%m-%d")
        assert result["upserted"] > 0
        # 学習後、窓外の残りは叩かない（境界を踏むのは1日だけ）
        assert sum(1 for d in attempted if d > cutoff.strftime("%Y-%m-%d")) == 1

    def test_fully_embargoed_window_costs_one_request(self, db, make_company):
        """窓が丸ごとエンバーゴ内なら、1日だけ叩いて残りは学習でスキップする（#462）。"""
        self._add_company(db, make_company)
        attempted: list = []
        today = date.today()

        async def fetch(session, api_key, date_str):
            attempted.append(date_str)
            raise JQuantsOutOfCoverage(
                date_str, "2024-01-01", (today - timedelta(days=84)).strftime("%Y-%m-%d"))

        result = self._run(db, fetch, today - timedelta(days=10), today)

        assert len(attempted) == 1
        assert result["upserted"] == 0
        assert result["out_of_coverage"] == result["days"]


class TestMasterAsOfProtectsNewListings:
    """マスタの as-of より後に上場した銘柄を delisted にしない（#463）。

    J-Quants 無料プランは `/equities/master` もエンバーゴし、実測の as-of は「今日−84日」
    だった。この日より後に新規上場した銘柄はマスタに載らないため、「載っていない＝廃止」と
    読むと IPO 直後の銘柄を誤って `is_active=False` にする。2026-08-08 の本番実走で
    589A / 607A の2社が実際にこれで落ちた（前日まで値がついていた）。
    """

    def test_recently_listed_company_is_not_delisted(self, db, make_company, make_price):
        """価格履歴が as-of より後に始まる＝ as-of 時点で未上場 → 保護（589A 実例）。"""
        from database import Company, sync_active_status

        db.add(make_company(edinet_code="E00001", sec_code="1001", name="既存上場"))
        db.add(make_company(edinet_code="E00002", sec_code="589A", name="新規上場"))
        db.commit()
        db.add(make_price(edinet_code="E00002", trade_date="2026-06-30", close=1500.0))
        db.add(make_price(edinet_code="E00002", trade_date="2026-08-07", close=1600.0))
        db.commit()

        # master は 1001 のみ・as-of は 2026-05-15（エンバーゴ境界）
        result = sync_active_status(db, {"1001"}, master_as_of="2026-05-15")

        assert result["delisted"] == 0
        assert result["protected"] == 1
        assert db.query(Company).filter_by(sec_code="589A").one().is_active is True

    def test_delisted_just_after_as_of_is_still_flagged(self, db, make_company, make_price):
        """as-of の直後に廃止した銘柄は保護しない（3593/4917/6901 実例・#463 の要注意ケース）。

        「as-of より後にも取引がある」を保護条件にするとこの3社まで救ってしまう。
        as-of 前から履歴がある＝ as-of 時点で上場していた＝マスタに載るはずだった、が正しい読み。
        """
        from database import Company, sync_active_status

        db.add(make_company(edinet_code="E00001", sec_code="1001", name="既存上場"))
        db.add(make_company(edinet_code="E00003", sec_code="3593", name="as-of直後に廃止"))
        db.commit()
        db.add(make_price(edinet_code="E00003", trade_date="2026-02-06", close=800.0))
        db.add(make_price(edinet_code="E00003", trade_date="2026-05-19", close=810.0))
        db.commit()

        result = sync_active_status(db, {"1001"}, master_as_of="2026-05-15")

        assert result["delisted"] == 1
        assert result["protected"] == 0
        assert db.query(Company).filter_by(sec_code="3593").one().is_active is False

    def test_company_without_prices_is_still_flagged(self, db, make_company):
        """株価が1行も無い社は保護対象外（本番 699件中 648件がこれ）。"""
        from database import Company, sync_active_status

        db.add(make_company(edinet_code="E00004", sec_code="8888", name="株価なし"))
        db.commit()

        result = sync_active_status(db, {"1001"}, master_as_of="2026-05-15")

        assert result["protected"] == 0
        assert db.query(Company).filter_by(sec_code="8888").one().is_active is False

    def test_without_as_of_behaviour_is_unchanged(self, db, make_company, make_price):
        """as-of 未指定なら従来どおり（呼び出し側が渡し忘れても壊れないこと）。"""
        from database import Company, sync_active_status

        db.add(make_company(edinet_code="E00002", sec_code="589A", name="新規上場"))
        db.commit()
        db.add(make_price(edinet_code="E00002", trade_date="2026-08-07", close=1500.0))
        db.commit()

        result = sync_active_status(db, set())

        assert result["delisted"] == 1
        assert result["protected"] == 0
        assert db.query(Company).filter_by(sec_code="589A").one().is_active is False


class TestPriceAliveLocalListings:
    """マスタに載らない地方単独上場を、株価が生きていれば delisted にしない（#779）。

    `/equities/master` は東証銘柄しか載せないので、札証・福証の単独上場（`yahoo_suffix`
    解決済み・#555）は「載っていない＝廃止」と読まれ、2026-08-08 の初回同期で37社が
    一括 delisted になった。復帰の条件（マスタに再び載る）を永久に満たさず、推奨・売却・
    ギャップ・ネットキャッシュの母集団から静かに落ちていた。

    判定は「最終足が #605 と同じ10営業日以内」かつ「as-of より後に出来高>0 の足がある」。
    日付は今日基準の相対値（固定日付だと時間が経つと最終足が古くなって意味が変わる）。
    """

    _AS_OF_DAYS = 84   # 実測のマスタ as-of は「今日−84日」（#463）

    def _setup(self, db, make_company, make_price, *, suffix=".S", is_active=True,
               after_as_of_volume=500.0, recent_volume=100.0, recent_days_ago=1):
        """1001（マスタ収載）と 2137（マスタ未収載）を作り、2137 に3本の足を置く。

        as-of より前の足を必ず持たせる＝ #463 の `protected`（履歴が as-of 後に始まる）で
        救われないようにして、#779 の判定だけを測る。
        """
        today = date.today()
        as_of = today - timedelta(days=self._AS_OF_DAYS)
        db.add(make_company(edinet_code="E00001", sec_code="1001", name="東証上場"))
        db.add(make_company(edinet_code="E00010", sec_code="2137", name="札証単独上場",
                            yahoo_suffix=suffix, is_active=is_active,
                            delisted_date=None if is_active else date(2026, 8, 8)))
        db.commit()
        for d, vol in ((as_of - timedelta(days=30), 300.0),
                       (as_of + timedelta(days=10), after_as_of_volume),
                       (today - timedelta(days=recent_days_ago), recent_volume)):
            db.add(make_price(edinet_code="E00010", trade_date=d.isoformat(), volume=vol))
        db.commit()
        return as_of.isoformat()

    def _company(self, db):
        from database import Company
        return db.query(Company).filter_by(sec_code="2137").one()

    def test_live_local_listing_is_not_delisted(self, db, make_company, make_price):
        from database import sync_active_status

        as_of = self._setup(db, make_company, make_price)
        result = sync_active_status(db, {"1001"}, master_as_of=as_of)

        assert result == {"delisted": 0, "reactivated": 0, "protected": 0, "price_alive": 1}
        assert self._company(db).is_active is True

    def test_already_delisted_local_listing_is_reactivated(self, db, make_company, make_price):
        """本番の37社の状態（2026-08-08 に一括 delisted）から戻ること。"""
        from database import sync_active_status

        as_of = self._setup(db, make_company, make_price, is_active=False)
        result = sync_active_status(db, {"1001"}, master_as_of=as_of)

        assert result["reactivated"] == 1
        assert result["price_alive"] == 1
        co = self._company(db)
        assert co.is_active is True
        assert co.delisted_date is None

    def test_thinly_traded_listing_survives_zero_volume_days(self, db, make_company, make_price):
        """直近の足が出来高0でも、as-of より後に約定があれば生きている（実測: 約定が29営業日空く社）。"""
        from database import sync_active_status

        as_of = self._setup(db, make_company, make_price, recent_volume=0.0)
        result = sync_active_status(db, {"1001"}, master_as_of=as_of)

        assert result["price_alive"] == 1
        assert self._company(db).is_active is True

    def test_ghost_bars_do_not_keep_it_listed(self, db, make_company, make_price):
        """as-of より後の足が全部出来高0＝幽霊足（#769 の 1734）なら救わない。"""
        from database import sync_active_status

        as_of = self._setup(db, make_company, make_price,
                            after_as_of_volume=0.0, recent_volume=0.0)
        result = sync_active_status(db, {"1001"}, master_as_of=as_of)

        assert result["delisted"] == 1
        assert result["price_alive"] == 0
        assert self._company(db).is_active is False

    def test_ghost_bars_do_not_reactivate(self, db, make_company, make_price):
        from database import sync_active_status

        as_of = self._setup(db, make_company, make_price, is_active=False,
                            after_as_of_volume=0.0, recent_volume=0.0)
        result = sync_active_status(db, {"1001"}, master_as_of=as_of)

        assert result["reactivated"] == 0
        assert self._company(db).is_active is False

    def test_stopped_prices_do_not_keep_it_listed(self, db, make_company, make_price):
        """最終足が10営業日より古い＝ #605 の価格停止と同じ線を越えたら救わない。"""
        from database import sync_active_status

        as_of = self._setup(db, make_company, make_price, recent_days_ago=30)
        result = sync_active_status(db, {"1001"}, master_as_of=as_of)

        assert result["delisted"] == 1
        assert result["price_alive"] == 0

    def test_tse_company_is_still_judged_by_master(self, db, make_company, make_price):
        """接尾辞が無い（東証）社はマスタが証言できるので、株価が生きていても救わない。

        株価で救うと、as-of の直後に廃止した 3593 型（#463）まで上場扱いに戻りうる。
        """
        from database import sync_active_status

        as_of = self._setup(db, make_company, make_price, suffix=None)
        result = sync_active_status(db, {"1001"}, master_as_of=as_of)

        assert result["delisted"] == 1
        assert result["price_alive"] == 0
        assert self._company(db).is_active is False

    def test_without_as_of_no_price_protection(self, db, make_company, make_price):
        """as-of が無い晩は窓を決められないので掛けない（`protected` と同じ扱い）。"""
        from database import sync_active_status

        self._setup(db, make_company, make_price)
        result = sync_active_status(db, {"1001"})

        assert result["delisted"] == 1
        assert result["price_alive"] == 0
