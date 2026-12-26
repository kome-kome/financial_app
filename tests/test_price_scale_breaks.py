"""週次株価の段差（株式分割の遡及調整もれ）検出・修復のテスト（Issue #465）。

stock_price_weekly は append-only で、分割が起きても過去行が再調整されない。
J-Quants の AdjC（JPX公式・調整後）と突合して段差を検出し、該当銘柄だけ Yahoo で
取り直す経路を、HTTP を遮断して検証する（DB は conftest の SQLite セッション）。
"""
import asyncio
import json
import os
import sys
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import collector_prices                   # noqa: E402
from database import StockPriceDaily        # noqa: E402
from collector_prices import (            # noqa: E402
    OFFICIAL_SPLIT_STAMP_KEY,
    _pick_probe_dates,
    drop_from_official_split_stamp,
    merge_official_split_stamp,
    read_official_split_stamp,
    _probe_official_closes,
    classify_unadjusted_breaks,
    collect_stock_price_history_jquants,
    compare_official_vs_weekly,
    detect_price_scale_breaks,
    lasting_price_steps,
    local_exchange_step_log_line,
    repair_price_scale_breaks,
    scan_local_exchange_steps,
    scan_unadjusted_corporate_actions,
    unadjusted_split_log_line,
)
from collector_utils import (             # noqa: E402
    JQuantsOutOfCoverage,
    JQuantsRateLimited,
    is_common_stock_code,
)
from corporate_actions import (           # noqa: E402
    SPINOFF_ADJUSTMENTS,
    WITHHELD_OFFICIAL_ADJUSTMENTS,
    before_spinoff_ex_date,
    spinoff_factor,
    withheld_official_events,
)


class TestCommonStockCode:
    """J-Quants 5桁コードの普通株判定（#465）。"""

    def test_five_digit_trailing_zero_is_common(self):
        assert is_common_stock_code("13010")

    def test_other_suffix_is_not_common(self):
        """末尾が0以外＝優先株・優先出資証券などの別クラス。"""
        assert not is_common_stock_code("94345")

    def test_four_digit_sec_code_is_not_common(self):
        """4桁の sec_code には種類の桁が無いので普通株とは判定しない。"""
        assert not is_common_stock_code("1301")


class TestJquantsDedupPrefersCommonStock:
    """同一 edinet_code に複数クラスがあるとき、普通株の終値を採る（#465 の回帰）。

    旧実装はレスポンス到着順の先着勝ちで、順序が変われば優先株の終値が普通株の枠に
    入っていた（実測で先頭4桁が重複するのは 9434 / 5076 / 2593）。
    """

    _PX = {"94340": 200.0, "94345": 999.0}

    @pytest.mark.parametrize("order", [["94340", "94345"], ["94345", "94340"]])
    def test_daily_upsert_uses_common_stock_close(self, db, make_company, order):
        db.add(make_company(edinet_code="E90001", sec_code="9434", name="多クラス社"))
        db.commit()
        captured: list = []

        async def fetch(session, api_key, date_str):
            # 未調整 C も調整後と同値で持たせる（実 API は必ず返す）。無いと #620 の
            # 選別が「スケールを突き合わせられない行」として不採用にする。
            return [{"Code": c, "Date": date_str,
                     "AdjO": None, "AdjH": None, "AdjL": None,
                     "C": self._PX[c], "AdjC": self._PX[c], "AdjVo": None} for c in order]

        def capture(db_, rows, **kw):
            captured.extend(rows)
            return len(rows)

        with patch("collector_prices._jquants_fetch_date", new=fetch):
            with patch("collector_prices.record_prices_batch", new=capture):
                with patch("collector_prices.trim_daily", return_value=0):
                    with patch("collector_prices._fetch_jquants_equity_master",
                               new_callable=AsyncMock, return_value=(set(), None)):
                        with patch.dict(os.environ, {"JQUANTS_API_KEY": "test-key"}):
                            with patch("collector_prices.JQUANTS_RATE_SLEEP", 0):
                                asyncio.run(collect_stock_price_history_jquants(
                                    db, date_from=date(2025, 1, 10),
                                    date_to=date(2025, 1, 10)))

        assert len(captured) == 1                      # 1 edinet_code につき1行
        assert captured[0]["close"] == 200.0           # 普通株（94340）の値


class TestProbeOfficialCloses:
    """突合用の公式終値取得（#465）。"""

    @pytest.mark.parametrize("order", [["94340", "94345"], ["94345", "94340"]])
    def test_prefers_common_regardless_of_arrival_order(self, db, make_company, order):
        """突合側も普通株優先にしないと、段差でない銘柄を段差として拾う。"""
        db.add(make_company(edinet_code="E90001", sec_code="9434", name="多クラス社"))
        db.commit()
        px = {"94340": 200.0, "94345": 999.0}

        async def fetch(session, api_key, date_str):
            return [{"Code": c, "Date": date_str, "AdjC": px[c]} for c in order]

        with patch("collector_prices._jquants_fetch_date", new=fetch):
            with patch("collector_prices.JQUANTS_RATE_SLEEP", 0):
                out = asyncio.run(
                    _probe_official_closes(db, None, "key", ["2025-01-10"]))

        assert out["2025-01-10"]["E90001"] == 200.0

    def test_out_of_coverage_date_is_skipped_not_fatal(self, db, make_company):
        """窓外の突合日は落とさずスキップする（窓は月をまたぐと端が外れうる）。"""
        db.add(make_company(edinet_code="E00001", sec_code="1001"))
        db.commit()

        async def fetch(session, api_key, date_str):
            if date_str == "2023-01-06":
                raise JQuantsOutOfCoverage(date_str, "2024-05-16", "2026-05-16")
            return [{"Code": "10010", "Date": date_str, "AdjC": 500.0}]

        with patch("collector_prices._jquants_fetch_date", new=fetch):
            with patch("collector_prices.JQUANTS_RATE_SLEEP", 0):
                out = asyncio.run(_probe_official_closes(
                    db, None, "key", ["2023-01-06", "2025-01-10"]))

        assert "2023-01-06" not in out
        assert out["2025-01-10"]["E00001"] == 500.0


    def test_rate_limited_date_is_dropped_not_recorded_as_empty(self, db, make_company):
        """429 の日を0銘柄の日として残すと、「突合したが段差なし」と区別できない。"""
        db.add(make_company(edinet_code="E00001", sec_code="1001"))
        db.commit()

        async def fetch(session, api_key, date_str):
            if date_str == "2025-01-10":
                raise JQuantsRateLimited(date_str)
            return [{"Code": "10010", "Date": date_str, "AdjC": 500.0}]

        with patch("collector_prices._jquants_fetch_date", new=fetch):
            with patch("collector_prices.JQUANTS_RATE_SLEEP", 0):
                out = asyncio.run(_probe_official_closes(
                    db, None, "key", ["2025-01-10", "2025-02-14"]))

        assert out == {"2025-02-14": {"E00001": 500.0}}


class TestPickProbeDates:
    """突合日の選定（#465）。カレンダーの金曜決め打ちではなく weekly の実在日から選ぶ。"""

    def test_picks_busiest_date_per_month(self, db, make_weekly):
        """月内で最も行数の多い trade_date を選ぶ＝突合できる銘柄数が最大になる。"""
        for ec in ("E00001", "E00002"):
            db.add(make_weekly(edinet_code=ec, trade_date="2025-01-10"))
        db.add(make_weekly(edinet_code="E00001", trade_date="2025-01-17"))
        db.commit()

        assert _pick_probe_dates(db, 0, "2025-01-01", "2025-12-31") == ["2025-01-10"]

    def test_tie_is_broken_deterministically(self, db, make_weekly):
        """同数のときも実行ごとに入れ替わらない（ORDER BY 無しの最大値走査を避ける・#464）。"""
        db.add(make_weekly(edinet_code="E00001", trade_date="2025-01-10"))
        db.add(make_weekly(edinet_code="E00001", trade_date="2025-01-17"))
        db.commit()

        picked = [_pick_probe_dates(db, 0, "2025-01-01", "2025-12-31") for _ in range(5)]
        assert picked == [["2025-01-17"]] * 5

    def test_thins_to_requested_count_keeping_both_ends(self, db, make_weekly):
        """months で間引いても先頭と末尾は残す（期間の両端を必ず突合する）。"""
        for m in range(1, 13):
            db.add(make_weekly(edinet_code="E00001", trade_date=f"2025-{m:02d}-10"))
        db.commit()

        picked = _pick_probe_dates(db, 3, "2025-01-01", "2025-12-31")
        assert len(picked) == 3
        assert picked[0] == "2025-01-10"
        assert picked[-1] == "2025-12-10"

    def test_window_bounds_are_respected(self, db, make_weekly):
        """契約窓の外側の週は候補に入れない（叩いても 400 で 20秒を捨てるだけ）。"""
        db.add(make_weekly(edinet_code="E00001", trade_date="2023-06-09"))
        db.add(make_weekly(edinet_code="E00001", trade_date="2025-01-10"))
        db.commit()

        assert _pick_probe_dates(db, 0, "2024-05-16", "2026-05-16") == ["2025-01-10"]


class TestCompareOfficialVsWeekly:
    """公式値と weekly.close_last の突合（#465）。"""

    def _setup(self, db, make_company, make_weekly, close_last=1000.0):
        db.add(make_company(edinet_code="E00001", sec_code="1001", name="分割社"))
        db.add(make_weekly(edinet_code="E00001", trade_date="2025-01-10",
                           close_last=close_last))
        db.commit()

    def test_below_threshold_not_reported(self, db, make_company, make_weekly):
        """0.5% の差は段差ではない（丸め・配当調整の差）。"""
        self._setup(db, make_company, make_weekly)
        r = compare_official_vs_weekly(db, {"2025-01-10": {"E00001": 1005.0}}, 0.01)
        assert r["breaks"] == []
        assert r["compared"] == 1

    def test_split_break_reported_with_ratio_and_meta(self, db, make_company, make_weekly):
        """1:5 分割の取り残しは ratio 0.2 として出る（ソニーG E01777 の実測と同型）。"""
        self._setup(db, make_company, make_weekly)
        r = compare_official_vs_weekly(db, {"2025-01-10": {"E00001": 200.0}}, 0.01)

        assert len(r["breaks"]) == 1
        b = r["breaks"][0]
        assert b["edinet_code"] == "E00001"
        assert b["sec_code"] == "1001"
        assert b["name"] == "分割社"
        assert b["ratio"] == pytest.approx(0.2)
        assert b["max_dev"] == pytest.approx(0.8)
        assert b["hits"] == 1
        assert b["worst_date"] == "2025-01-10"

    def test_hits_counts_days_and_max_dev_wins(self, db, make_company, make_weekly):
        """複数日でずれたら hits に数え、最大乖離の日を worst_date に採る。"""
        db.add(make_company(edinet_code="E00001", sec_code="1001", name="分割社"))
        db.add(make_weekly(edinet_code="E00001", trade_date="2025-01-10", close_last=1000.0))
        db.add(make_weekly(edinet_code="E00001", trade_date="2025-02-14", close_last=1000.0))
        db.commit()

        r = compare_official_vs_weekly(db, {
            "2025-01-10": {"E00001": 500.0},    # 乖離 50%
            "2025-02-14": {"E00001": 200.0},    # 乖離 80% ← こちらが worst
        }, 0.01)

        b = r["breaks"][0]
        assert b["hits"] == 2
        assert b["worst_date"] == "2025-02-14"
        assert b["max_dev"] == pytest.approx(0.8)

    def test_order_is_deterministic(self, db, make_company, make_weekly):
        """並びは max_dev 降順・同値は edinet_code 昇順で固定する。"""
        for i, (ec, jq) in enumerate([("E00003", 200.0), ("E00001", 500.0),
                                      ("E00002", 500.0)]):
            db.add(make_company(edinet_code=ec, sec_code=f"100{i}", name=ec))
            db.add(make_weekly(edinet_code=ec, trade_date="2025-01-10", close_last=1000.0))
        db.commit()

        official = {"2025-01-10": {"E00003": 200.0, "E00001": 500.0, "E00002": 500.0}}
        for _ in range(5):
            r = compare_official_vs_weekly(db, official, 0.01)
            assert [b["edinet_code"] for b in r["breaks"]] == ["E00003", "E00001", "E00002"]

    def test_zero_or_missing_close_is_skipped(self, db, make_company, make_weekly):
        """close_last が 0 の行は相対乖離を計算できない＝突合対象から外す。"""
        db.add(make_company(edinet_code="E00001", sec_code="1001"))
        db.add(make_weekly(edinet_code="E00001", trade_date="2025-01-10", close_last=0.0))
        db.commit()

        r = compare_official_vs_weekly(db, {"2025-01-10": {"E00001": 200.0}}, 0.01)
        assert r["compared"] == 0
        assert r["breaks"] == []


class TestSpinoffAdjustment:
    """公式 `AdjFactor` が持たないスピンオフの換算（#568）。

    E02086（6676 バッファロー）はシマダヤ（250A）の株式分配型スピンオフで、Yahoo（= DB）だけが
    権利落ち日 2024-09-27 より前へ (3820 − 1760) / 3820 を掛ける。週次リターンには DB 側が
    正しいので、突合では公式値を DB のスケールへ換算してから比べる。
    """

    EC = "E02086"
    F = (3820.0 - 1760.0) / 3820.0
    OFFICIAL = {"2024-09-20": {"E02086": 1890.0}, "2024-10-04": {"E02086": 1140.0}}

    def _setup(self, db, make_company, make_weekly, before, after):
        db.add(make_company(edinet_code=self.EC, sec_code="6676", name="株式会社バッファロー"))
        db.add(make_weekly(edinet_code=self.EC, trade_date="2024-09-20", close_last=before))
        db.add(make_weekly(edinet_code=self.EC, trade_date="2024-10-04", close_last=after))
        db.commit()

    def test_factor_applies_only_before_ex_date(self):
        assert spinoff_factor(self.EC, "2024-09-26") == pytest.approx(self.F)
        assert spinoff_factor(self.EC, "2024-09-27") == 1.0
        assert spinoff_factor(self.EC, "2026-06-12") == 1.0

    def test_unregistered_company_is_untouched(self):
        assert spinoff_factor("E00001", "2020-01-10") == 1.0

    def test_before_ex_date_predicate(self):
        """収集経路が書かない日付の判定（#651）。権利落ち当日は Yahoo も係数を掛けない＝書いてよい。"""
        assert before_spinoff_ex_date(self.EC, "2024-09-26") is True
        assert before_spinoff_ex_date(self.EC, "2024-09-27") is False
        assert before_spinoff_ex_date(self.EC, "2026-06-12") is False
        assert before_spinoff_ex_date("E00001", "2020-01-10") is False

    def test_factor_matches_the_ratio_measured_in_466(self):
        """係数の逆数は #466 の実測（公式 / DB = 1.854369）と一致する＝根拠の2値の書き誤りを縛る。"""
        assert 1.0 / spinoff_factor(self.EC, "2024-09-20") == pytest.approx(1.854369, abs=1e-6)

    def test_registry_entries_are_well_formed(self):
        for events in SPINOFF_ADJUSTMENTS.values():
            for ex_date, factor, reason in events:
                date.fromisoformat(ex_date)
                assert 0.0 < factor < 1.0       # スピンオフは権利落ち前の株価を必ず下げる
                assert reason.strip()

    def test_withheld_registry_entries_are_well_formed(self):
        """公式調整を当てない表（#652）。窓は ISO 日付の両端含み・根拠は空にしない。

        書き込みを止める向きにしか効かない表なので、形の誤りが「黙って止まらない」形で出ないよう縛る
        （例: 始まりと終わりを逆に書くと、どの日付も窓に入らずガードが消える）。
        """
        for windows in WITHHELD_OFFICIAL_ADJUSTMENTS.values():
            assert windows
            for start, end, expected, reason in windows:
                assert date.fromisoformat(start) <= date.fromisoformat(end)
                assert len(start) == len(end) == 10     # 文字列比較で窓を判定するため
                assert expected > 0.0
                assert reason.strip()

    def test_withheld_window_for_e05716_covers_only_the_2026_rights_allotment(self):
        """地域新聞社（E05716）の窓は 2026-08-07 の公式イベントだけを止める（#1254）。

        2025-10-30・2026-06-24 の公式イベントは DB と既に一致している＝窓へ入れると、
        台帳が F の検出からも外してしまう。窓を広げ過ぎた書き誤りをここで縛る。
        """
        events = [("2025-10-30", 0.5), ("2026-06-24", 0.555556), ("2026-08-07", 0.668663)]
        hit = withheld_official_events("E05716", events)
        assert [d for d, *_ in hit] == ["2026-08-07"]

    def test_yahoo_scale_db_is_not_reported(self, db, make_company, make_weekly):
        """権利落ち前は DB = 公式 × 係数（Yahoo が調整済み）＝段差ではない。"""
        self._setup(db, make_company, make_weekly, before=1890.0 * self.F, after=1140.0)
        r = compare_official_vs_weekly(db, self.OFFICIAL, 0.01)
        assert r["breaks"] == []
        assert r["compared"] == 2

    def test_db_without_the_adjustment_is_reported(self, db, make_company, make_weekly):
        """DB が公式と同値（Yahoo が調整をやめた・未調整値で取り直した）なら段差として出す。

        登録は「社を除外する」ではなく「換算して比べる」＝DB が変われば再び検出される。
        """
        self._setup(db, make_company, make_weekly, before=1890.0, after=1140.0)
        r = compare_official_vs_weekly(db, self.OFFICIAL, 0.01)
        assert [b["edinet_code"] for b in r["breaks"]] == [self.EC]
        assert r["breaks"][0]["worst_date"] == "2024-09-20"
        assert r["breaks"][0]["ratio"] == pytest.approx(self.F)

    def test_after_ex_date_the_official_value_is_used_as_is(self, db, make_company, make_weekly):
        """権利落ち日以降は換算しない（掛けると、正しい DB 値を段差と読む）。"""
        self._setup(db, make_company, make_weekly,
                    before=1890.0 * self.F, after=1140.0 * self.F)
        r = compare_official_vs_weekly(db, self.OFFICIAL, 0.01)
        assert [b["worst_date"] for b in r["breaks"]] == ["2024-10-04"]


class TestDetectPriceScaleBreaks:
    """検出の一連（窓の学習 → 突合日選定 → 突合）（#465）。"""

    def test_learns_window_before_probing(self, db, make_company, make_weekly):
        db.add(make_company(edinet_code="E00001", sec_code="1001", name="分割社"))
        db.add(make_weekly(edinet_code="E00001", trade_date="2025-01-10", close_last=1000.0))
        db.commit()
        seen: list = []

        async def fetch(session, api_key, date_str):
            seen.append(date_str)
            if date_str == date.today().isoformat():
                raise JQuantsOutOfCoverage(date_str, "2024-05-16", "2026-05-16")
            return [{"Code": "10010", "Date": date_str, "AdjC": 200.0}]

        with patch("collector_prices._jquants_fetch_date", new=fetch):
            with patch("collector_prices.JQUANTS_RATE_SLEEP", 0):
                r = asyncio.run(detect_price_scale_breaks(db, "key", months=0))

        assert seen[0] == date.today().isoformat()     # 窓の学習が先（窓外を叩かないため）
        assert r["coverage"] == ("2024-05-16", "2026-05-16")
        assert r["probe_dates"] == ["2025-01-10"]
        assert r["breaks"][0]["edinet_code"] == "E00001"

    def test_raises_when_window_cannot_be_learned(self, db):
        """窓が分からないまま突合日を決めない（窓外を叩き続ける事故を防ぐ）。"""
        async def fetch(session, api_key, date_str):
            return []

        with patch("collector_prices._jquants_fetch_date", new=fetch):
            with pytest.raises(RuntimeError, match="カバレッジ窓"):
                asyncio.run(detect_price_scale_breaks(db, "key"))

    def test_given_probe_dates_skips_window_learning(self, db, make_company, make_weekly):
        """probe_dates を渡した検算パスでは窓の学習を省く（20秒 × 1 の節約）。"""
        db.add(make_company(edinet_code="E00001", sec_code="1001"))
        db.add(make_weekly(edinet_code="E00001", trade_date="2025-01-10", close_last=1000.0))
        db.commit()
        seen: list = []

        async def fetch(session, api_key, date_str):
            seen.append(date_str)
            return [{"Code": "10010", "Date": date_str, "AdjC": 1000.0}]

        with patch("collector_prices._jquants_fetch_date", new=fetch):
            with patch("collector_prices.JQUANTS_RATE_SLEEP", 0):
                r = asyncio.run(detect_price_scale_breaks(
                    db, "key", probe_dates=["2025-01-10"]))

        assert seen == ["2025-01-10"]
        assert r["breaks"] == []


class TestRepairPriceScaleBreaks:
    """修復の安全弁と検算（#465）。"""

    @pytest.fixture(autouse=True)
    def market(self):
        """financial_records への反映（#1411）は全テストで差し替える（本物の一括 UPDATE へ届かせない）。"""
        with patch("collector_prices.update_market_data_from_history", return_value=7) as m:
            yield m

    @staticmethod
    def _found(n, **over):
        r = {
            "breaks": [{"edinet_code": f"E{i:05d}", "sec_code": f"{1000 + i}",
                        "name": f"社{i}", "max_dev": 0.8, "ratio": 0.2,
                        "hits": 1, "worst_date": "2025-01-10"} for i in range(n)],
            "compared": 100, "probe_dates": ["2025-01-10"], "coverage": (None, None),
        }
        r.update(over)
        return r

    @staticmethod
    def _patched(detect_returns, yahoo_rows=None):
        """detect をモックし、Yahoo と書き込みを差し替えたコンテキストを返す。"""
        return (
            patch("collector_prices.detect_price_scale_breaks",
                  new_callable=AsyncMock, side_effect=detect_returns),
            patch("collector_prices.fetch_yahoo_history", new_callable=AsyncMock,
                  return_value=yahoo_rows if yahoo_rows is not None
                  else [{"trade_date": "2025-01-10", "close": 200.0, "volume": 1.0}]),
            patch("collector_prices.YAHOO_STOCK_RATE_SLEEP", 0),
        )

    def test_dry_run_does_not_write(self, db):
        """既定は dry-run。検出だけして weekly には触れない。"""
        p_detect, p_yahoo, p_sleep = self._patched([self._found(3)])
        with p_detect, p_yahoo, p_sleep:
            with patch("collector_prices.record_prices_batch") as rec:
                r = asyncio.run(repair_price_scale_breaks(db, "key", persist=False))

        rec.assert_not_called()
        assert r["persisted"] is False
        assert r["detected"] == 3
        assert r["repaired"] == 0

    def test_aborts_above_max_repair_without_writing(self, db):
        """検出が上限を超えたら書かずに中止する。

        想定は全体の1〜2%。大きく超えるのは突合側の前提（コード対応・窓・API 仕様）が
        壊れた疑いが濃く、その状態で全銘柄を上書きするほうが危ない。
        """
        p_detect, p_yahoo, p_sleep = self._patched([self._found(5)])
        with p_detect, p_yahoo, p_sleep:
            with patch("collector_prices.record_prices_batch") as rec:
                r = asyncio.run(repair_price_scale_breaks(
                    db, "key", persist=True, max_repair=4))

        rec.assert_not_called()
        assert r["aborted"] is True
        assert r["persisted"] is False

    def test_persist_repairs_and_verifies(self, db):
        """修復後に同じ突合日で検算し、乖離が消えていれば remaining は空。"""
        after = self._found(0)
        p_detect, p_yahoo, p_sleep = self._patched([self._found(1), after])
        with p_detect, p_yahoo, p_sleep:
            with patch("collector_prices.record_prices_batch", return_value=1) as rec:
                r = asyncio.run(repair_price_scale_breaks(db, "key", persist=True))

        rec.assert_called_once()
        assert rec.call_args.kwargs["trim"] is True    # 1社ごとに trim＝daily を溜めない
        assert r["persisted"] is True
        assert r["repaired"] == 1
        assert r["remaining"] == []
        assert r["introduced"] == []

    def test_remaining_break_is_reported_not_swallowed(self, db):
        """Yahoo で取り直しても収束しない銘柄は残存として報告する（黙って通さない）。"""
        p_detect, p_yahoo, p_sleep = self._patched([self._found(1), self._found(1)])
        with p_detect, p_yahoo, p_sleep:
            with patch("collector_prices.record_prices_batch", return_value=1):
                r = asyncio.run(repair_price_scale_breaks(db, "key", persist=True))

        assert r["repaired"] == 1
        assert [b["edinet_code"] for b in r["remaining"]] == ["E00000"]

    def test_newly_broken_company_is_reported_as_introduced(self, db):
        """修復対象でなかった銘柄が検算で段差になったら introduced として出す。"""
        after = self._found(0, breaks=[{"edinet_code": "E99999", "sec_code": "9999",
                                        "name": "巻き添え社", "max_dev": 0.5,
                                        "ratio": 0.5, "hits": 1,
                                        "worst_date": "2025-01-10"}])
        p_detect, p_yahoo, p_sleep = self._patched([self._found(1), after])
        with p_detect, p_yahoo, p_sleep:
            with patch("collector_prices.record_prices_batch", return_value=1):
                r = asyncio.run(repair_price_scale_breaks(db, "key", persist=True))

        assert [b["edinet_code"] for b in r["introduced"]] == ["E99999"]
        assert r["remaining"] == []

    def test_empty_yahoo_response_is_recorded_as_failure(self, db):
        """Yahoo が空を返したら「修復した」に数えない（#438 の静かな劣化を繰り返さない）。"""
        p_detect, p_yahoo, p_sleep = self._patched([self._found(1), self._found(1)],
                                                   yahoo_rows=[])
        with p_detect, p_yahoo, p_sleep:
            with patch("collector_prices.record_prices_batch") as rec:
                r = asyncio.run(repair_price_scale_breaks(db, "key", persist=True))

        rec.assert_not_called()
        assert r["repaired"] == 0
        assert r["failed"][0]["edinet_code"] == "E00000"

    def test_repair_range_starts_at_oldest_weekly_row(self, db, make_weekly):
        """取り直しは weekly の最古日から。分割日より前を残すと段差が消えない。"""
        db.add(make_weekly(edinet_code="E00000", trade_date="2019-03-08", close_last=1.0))
        db.commit()
        p_detect, p_yahoo, p_sleep = self._patched([self._found(1), self._found(0)])
        with p_detect, p_yahoo as yahoo, p_sleep:
            with patch("collector_prices.record_prices_batch", return_value=1):
                asyncio.run(repair_price_scale_breaks(db, "key", persist=True))

        assert yahoo.call_args.args[1] == "1000.T"
        assert yahoo.call_args.args[2] == "20190308"

    def test_scaled_yahoo_against_db_latest_is_not_written(self, db, make_price):
        """DB の最新値と100倍以上食い違う社は書かない（#765）。

        Yahoo が株式併合を split として持つと全履歴を比率倍で揃えて返すので、応答の中には
        段差が無い。この道具が直すのは2〜10倍の分割の遡及調整もれで、100倍は仕事に含まれない。
        """
        db.add(make_price(edinet_code="E00000", trade_date="2025-01-10", close=3700.0))
        db.commit()
        p_detect, p_yahoo, p_sleep = self._patched(
            [self._found(1), self._found(1)],
            yahoo_rows=[{"trade_date": "2025-01-10", "close": 16278046720.0, "volume": 0.0}])
        with p_detect, p_yahoo, p_sleep:
            with patch("collector_prices.record_prices_batch") as rec:
                r = asyncio.run(repair_price_scale_breaks(db, "key", persist=True))

        rec.assert_not_called()
        assert r["repaired"] == 0
        assert "スケール段差" in r["failed"][0]["reason"]

    @staticmethod
    def _stamp(db, fixed):
        collector_prices.upsert_setting(db, OFFICIAL_SPLIT_STAMP_KEY, json.dumps({
            "applied_at": "2026-08-29T11:39:35+00:00", "issue": 466,
            "cover": ["2024-06-06", "2026-06-06"], "fixed": fixed}))

    def test_rewriting_official_fix_is_reported_and_unstamped(self, db):
        """公式の係数だけで直した社を Yahoo で取り直したら、消えたことを報告し印から外す（#1279）。

        E00484 の実例: 8/29 に公式だけで直した 335 週が、1:2 分割の取り直しで黙って未調整へ戻った。
        外すので `--only <社> --apply` が --force 無しで通り、他社の記録は残る。
        """
        self._stamp(db, {"E00000": 335, "E99999": 17})
        p_detect, p_yahoo, p_sleep = self._patched([self._found(2), self._found(0)])
        with p_detect, p_yahoo, p_sleep:
            with patch("collector_prices.record_prices_batch", return_value=1):
                r = asyncio.run(repair_price_scale_breaks(db, "key", persist=True))

        assert [b["edinet_code"] for b in r["official_lost"]] == ["E00000"]
        stamp = read_official_split_stamp(db)
        assert stamp["fixed"] == {"E99999": 17}
        assert stamp["lost_by_ec"]["E00000"]["by"] == "repair-price-breaks"
        assert stamp["cover"] == ["2024-06-06", "2026-06-06"]

    def test_failed_rewrite_keeps_the_stamp(self, db):
        """取り直しが書けなかった社は印に残す（補正は消えていない）。"""
        self._stamp(db, {"E00000": 335})
        p_detect, p_yahoo, p_sleep = self._patched([self._found(1), self._found(1)], yahoo_rows=[])
        with p_detect, p_yahoo, p_sleep:
            with patch("collector_prices.record_prices_batch") as rec:
                r = asyncio.run(repair_price_scale_breaks(db, "key", persist=True))

        rec.assert_not_called()
        assert r["official_lost"] == []
        assert read_official_split_stamp(db)["fixed"] == {"E00000": 335}

    def test_dry_run_does_not_touch_the_stamp(self, db):
        self._stamp(db, {"E00000": 335})
        p_detect, p_yahoo, p_sleep = self._patched([self._found(1)])
        with p_detect, p_yahoo, p_sleep:
            r = asyncio.run(repair_price_scale_breaks(db, "key", persist=False))

        assert r["official_lost"] == []
        assert read_official_split_stamp(db)["fixed"] == {"E00000": 335}

    def test_only_rewrites_the_named_company_and_skips_the_rest(self, db):
        """`only` の社だけを取り直す（#1408）。

        検出には夜間が除く登録済みの社（DB が正しい・直さないと決めた社）も出るので、
        名指しした社以外は触らない。対象外の社は修復前から段差があるので、検算で
        「新規」と誤報しない。
        """
        before = self._found(3)
        after = self._found(0, breaks=[b for b in before["breaks"]
                                       if b["edinet_code"] != "E00001"])
        p_detect, p_yahoo, p_sleep = self._patched([before, after])
        with p_detect, p_yahoo as yahoo, p_sleep:
            with patch("collector_prices.record_prices_batch", return_value=1) as rec:
                r = asyncio.run(repair_price_scale_breaks(
                    db, "key", persist=True, only=["E00001"]))

        rec.assert_called_once()
        assert {x["edinet_code"] for x in rec.call_args.args[1]} == {"E00001"}
        assert yahoo.call_args.args[1] == "1001.T"
        assert [b["edinet_code"] for b in r["targets"]] == ["E00001"]
        assert [b["edinet_code"] for b in r["skipped"]] == ["E00000", "E00002"]
        assert r["repaired"] == 1
        assert r["remaining"] == []
        assert r["introduced"] == []

    def test_only_naming_an_undetected_company_writes_nothing(self, db):
        """指定した社に段差が無ければ何も書かず、検算も回さない（`not_detected` に出す）。"""
        p_detect, p_yahoo, p_sleep = self._patched([self._found(2)])
        with p_detect as detect, p_yahoo, p_sleep:
            with patch("collector_prices.record_prices_batch") as rec:
                r = asyncio.run(repair_price_scale_breaks(
                    db, "key", persist=True, only=["E77777"]))

        rec.assert_not_called()
        assert detect.call_count == 1
        assert r["persisted"] is False
        assert r["targets"] == []
        assert r["not_detected"] == ["E77777"]
        assert [b["edinet_code"] for b in r["skipped"]] == ["E00000", "E00001"]

    def test_only_does_not_bypass_the_max_repair_guard(self, db):
        """上限は絞る前の検出の総数で見る。総数が異常に多いのは突合の前提が壊れた印。"""
        p_detect, p_yahoo, p_sleep = self._patched([self._found(5)])
        with p_detect, p_yahoo, p_sleep:
            with patch("collector_prices.record_prices_batch") as rec:
                r = asyncio.run(repair_price_scale_breaks(
                    db, "key", persist=True, max_repair=4, only=["E00000"]))

        rec.assert_not_called()
        assert r["aborted"] is True
        assert r["persisted"] is False

    def test_reflects_only_the_companies_that_were_fixed(self, db, market):
        """直せた社だけを同じ実行で financial_records へ反映する（#1411）。

        書けなかった社（失敗）と、取り直しても段差が残った社（残存）は直っていない値なので
        広げない。全社で回すと約4.2万件を書き直すので必ず `only` で絞る。
        """
        before = self._found(3)
        after = self._found(0, breaks=[b for b in before["breaks"] if b["edinet_code"] == "E00002"])

        def write(db_, recs, trim):
            if recs[0]["edinet_code"] == "E00000":
                raise RuntimeError("書き込み失敗")
            return 1

        p_detect, p_yahoo, p_sleep = self._patched([before, after])
        with p_detect, p_yahoo, p_sleep:
            with patch("collector_prices.record_prices_batch", side_effect=write):
                r = asyncio.run(repair_price_scale_breaks(db, "key", persist=True))

        assert [f["edinet_code"] for f in r["failed"]] == ["E00000"]
        assert [b["edinet_code"] for b in r["remaining"]] == ["E00002"]
        market.assert_called_once_with(db, point_in_time=True, only=["E00001"])
        assert r["reflected"] == ["E00001"]
        assert r["market_updated"] == 7

    @pytest.mark.parametrize("persist, max_repair, yahoo_rows", [
        (False, 30, None),      # dry-run は書かない
        (True, 4, None),        # 上限超過で中止
        (True, 30, []),         # Yahoo が空＝全社失敗
    ], ids=["dry-run", "aborted", "all-failed"])
    def test_does_not_reflect_when_nothing_was_fixed(self, db, market, persist, max_repair,
                                                     yahoo_rows):
        p_detect, p_yahoo, p_sleep = self._patched([self._found(5), self._found(5)],
                                                   yahoo_rows=yahoo_rows)
        with p_detect, p_yahoo, p_sleep:
            with patch("collector_prices.record_prices_batch", return_value=1):
                r = asyncio.run(repair_price_scale_breaks(
                    db, "key", persist=persist, max_repair=max_repair))

        market.assert_not_called()
        assert r["reflected"] == []
        assert r["market_updated"] is None

    def test_does_not_reflect_companies_whose_break_remains(self, db, market):
        """書けても検算で段差が残った社は反映しない（分割以外の要因で、直っていない）。"""
        p_detect, p_yahoo, p_sleep = self._patched([self._found(2), self._found(2)])
        with p_detect, p_yahoo, p_sleep:
            with patch("collector_prices.record_prices_batch", return_value=1):
                r = asyncio.run(repair_price_scale_breaks(db, "key", persist=True))

        assert r["repaired"] == 2
        assert len(r["remaining"]) == 2
        market.assert_not_called()
        assert r["reflected"] == []


class TestOfficialSplitStamp:
    """公式補正の印は社ごと（#1279）。掛け直しが他社の記録を消さない。"""

    OLD = {"applied_at": "2026-08-29T11:39:35+00:00", "issue": 466,
           "cover": ["2024-06-06", "2026-06-06"], "fixed": {"E01300": 337, "E00484": 335}}

    def test_merge_keeps_other_companies(self):
        got = merge_official_split_stamp(self.OLD, {"E00484": 335}, cover=("2024-11-20", "2026-11-20"),
                                         applied_at="2026-11-20T00:00:00+00:00")
        assert got["fixed"] == {"E01300": 337, "E00484": 335}
        # 古い形の社は印全体の時刻を引き継ぐ
        assert got["applied_at_by_ec"] == {"E01300": "2026-08-29T11:39:35+00:00",
                                           "E00484": "2026-11-20T00:00:00+00:00"}
        assert got["cover"] == ["2024-11-20", "2026-11-20"]
        assert self.OLD["fixed"] == {"E01300": 337, "E00484": 335}     # 入力を変えない

    def test_drop_then_merge_clears_lost(self):
        dropped, ecs = drop_from_official_split_stamp(self.OLD, ["E00484", "E77777"],
                                                      at="t1", by="repair-price-breaks")
        assert ecs == ["E00484"]
        assert dropped["fixed"] == {"E01300": 337}
        assert dropped["lost_by_ec"] == {"E00484": {"at": "t1", "by": "repair-price-breaks"}}
        again = merge_official_split_stamp(dropped, {"E00484": 335}, cover=("a", "b"), applied_at="t2")
        assert again["fixed"] == {"E01300": 337, "E00484": 335}
        assert "lost_by_ec" not in again

    def test_drop_of_unstamped_company_is_a_no_op(self):
        same, ecs = drop_from_official_split_stamp(self.OLD, ["E77777"], at="t", by="x")
        assert same is self.OLD and ecs == []

    def test_broken_stamp_raises_instead_of_reading_as_empty(self, db):
        """壊れた印を空とみなすと、2度掛けの守りが黙って外れる。"""
        collector_prices.upsert_setting(db, OFFICIAL_SPLIT_STAMP_KEY, "[1, 2]")
        with pytest.raises(ValueError):
            read_official_split_stamp(db)


class TestClassifyUnadjustedBreaks:
    """夜間の「未調整の分割・併合」の選び方（#1253）。形だけでは選ばず、公式 AdjC と DB の比が
    分割・併合の比にそろう社だけを残す。除いた社は数で返す（黙って消さない）。"""

    @staticmethod
    def _found(*pairs):
        return {"breaks": [{"edinet_code": ec, "ratio": r, "sec_code": ec[-4:], "max_dev": abs(r - 1)}
                           for ec, r in pairs],
                "probe_dates": ["2026-07-21", "2026-08-21", "2026-06-19"]}

    def _codes(self, *pairs, **kw):
        res = classify_unadjusted_breaks(self._found(*pairs), accepted=kw.get("accepted", {}),
                                         withheld=kw.get("withheld", {}))
        return [c["edinet_code"] for c in res["companies"]], res

    def test_split_and_consolidation_ratios_are_kept(self):
        """1:2 分割（公式/DB=0.5）・10:1 併合（10.0）・1:15（0.0667）・1:1.1 の無償割当（0.9091）。"""
        codes, res = self._codes(("E00001", 0.5), ("E00002", 10.0), ("E00003", 1 / 15),
                                 ("E00004", 1 / 1.1))
        assert codes == ["E00001", "E00002", "E00003", "E00004"]
        assert [round(c["canonical"], 4) for c in res["companies"]] == [0.5, 10.0, round(1 / 15, 4),
                                                                       round(1 / 1.1, 4)]

    def test_ratio_that_is_not_a_split_is_dropped_and_counted(self):
        """公式とずれていても比が分割の比にそろわない（1.37 倍・0.6391 倍）社は選ばない。"""
        codes, res = self._codes(("E00001", 1.37), ("E00002", 0.6391), ("E00003", 0.5))
        assert codes == ["E00003"]
        assert (res["n_breaks"], res["n_unsnapped"]) == (3, 2)

    def test_withheld_and_accepted_are_excluded_and_counted(self):
        codes, res = self._codes(("E34165", 2 / 3), ("E32779", 1 / 1.2), ("E00001", 0.5),
                                 withheld={"E34165": ()}, accepted={"E32779": "理由"})
        assert codes == ["E00001"]
        assert (res["n_withheld"], res["n_accepted"]) == (1, 1)

    def test_defaults_read_the_registries(self):
        """既定は DB が正と決めた公式イベント（#652）と、直さないと決めた社の登録表を読む。"""
        from collector_utils import PRICE_BREAK_ACCEPTED
        assert "E34165" in WITHHELD_OFFICIAL_ADJUSTMENTS
        res = classify_unadjusted_breaks(self._found(("E34165", 2 / 3),
                                                     (next(iter(PRICE_BREAK_ACCEPTED)), 1 / 1.2)))
        assert res["companies"] == []
        assert (res["n_withheld"], res["n_accepted"]) == (1, 1)

    def test_every_accepted_entry_has_a_reason(self):
        from collector_utils import PRICE_BREAK_ACCEPTED
        assert all(isinstance(v, str) and v.strip() for v in PRICE_BREAK_ACCEPTED.values())

    def test_log_line(self):
        _codes, res = self._codes(("E00065", 0.5), ("E00001", 1.37))
        line = unadjusted_split_log_line(res)
        assert line.startswith("未調整の分割・併合: 1社（公式 AdjC と 1% 超ずれ 2社・突合 3日・"
                               "比が分割にそろわない 1社・")
        assert "0065 公式/DB=0.5000" in line and "--repair-price-breaks" in line
        assert unadjusted_split_log_line(self._codes(("E00001", 1.37))[1]).endswith("社を除く）")


class TestScanUnadjustedCorporateActions:
    """夜間の入口（#1253）。突合は契約窓から等間隔の 3 日だけで、読み取りのみ（直さない）。"""

    def test_uses_the_nightly_probe_months_and_classifies(self, monkeypatch):
        from collector_utils import NIGHTLY_PRICE_BREAK_PROBE_MONTHS
        seen = {}

        async def fake_detect(db, api_key=None, *, months, **_kw):
            seen["months"] = months
            return {"breaks": [{"edinet_code": "E00001", "ratio": 0.5, "sec_code": "1001"}],
                    "probe_dates": ["2026-08-21"], "compared": 1, "coverage": (None, None)}

        monkeypatch.setattr(collector_prices, "detect_price_scale_breaks", fake_detect)
        monkeypatch.setattr(collector_prices, "JQUANTS_RATE_SLEEP", 0)
        res = asyncio.run(scan_unadjusted_corporate_actions(object(), "key"))
        assert seen["months"] == NIGHTLY_PRICE_BREAK_PROBE_MONTHS == 3
        assert [c["edinet_code"] for c in res["companies"]] == ["E00001"]

    def test_missing_key_fails_before_waiting(self, monkeypatch):
        """キーが無い晩は待たずに落とす（夜間は握って「検知に失敗」と出す）。"""
        slept = AsyncMock()
        monkeypatch.delenv("JQUANTS_API_KEY", raising=False)
        monkeypatch.setattr(collector_prices.asyncio, "sleep", slept)
        with pytest.raises(RuntimeError, match="JQUANTS_API_KEY"):
            asyncio.run(scan_unadjusted_corporate_actions(object()))
        slept.assert_not_called()


class TestLastingPriceSteps:
    """戻らない段差の選び方（#1441・純関数）。"""

    @staticmethod
    def _steps(*closes):
        rows = [(f"2026-09-{i + 1:02d}", float(c)) for i, c in enumerate(closes)]
        return [(s["to_date"], round(s["ratio"], 3)) for s in lasting_price_steps(rows)]

    def test_split_and_consolidation_are_found(self):
        assert self._steps(5490, 5490, 1345, 1300, 1310) == [("2026-09-03", 0.245)]      # 9027 の実値（1:4）
        assert self._steps(100, 1000, 1010) == [("2026-09-02", 10.0)]
        assert self._steps(700, 100, 101) == [("2026-09-02", 0.143)]                     # 1:7 は分割比の表に無い

    def test_step_on_the_latest_day_is_reported_at_once(self):
        assert self._steps(1000, 1005, 500) == [("2026-09-03", 0.498)]

    @pytest.mark.parametrize("closes", [
        (1000, 100, 1010, 1000),                # 1 日だけ跳んで戻る
        (1000, 100, 101, 100, 990, 1000),       # 3 本続いて戻る。戻る側も段差に数えない
        (1000, 910, 1000, 905),                 # 1.1 倍
        (1000, 730, 720, 700),                  # 大きな値下がりでもしきい値の手前
    ])
    def test_round_trips_and_small_moves_are_ignored(self, closes):
        assert self._steps(*closes) == []

    def test_return_after_the_limit_is_two_steps(self):
        """4 本以上続いてから戻ったものは、別々の段差として両方出す（どちらかが誤りだと人が見る）。"""
        assert [d for d, _ in self._steps(1000, 100, 100, 100, 100, 1000)] == ["2026-09-02", "2026-09-06"]


class TestScanLocalExchangeSteps:
    """札証・福証だけに上場する社の段差（#1441）。J-Quants が行を返さないので、公式との突合には出ない。"""

    @staticmethod
    def _add(db, make_company, ec, closes, suffix=".S"):
        db.add(make_company(edinet_code=ec, sec_code=ec[-4:], yahoo_suffix=suffix))
        db.flush()
        for i, c in enumerate(closes):
            db.add(StockPriceDaily(edinet_code=ec, trade_date=f"2026-09-{25 + i:02d}", close=float(c)))
        db.flush()

    def test_only_local_exchange_companies_are_checked(self, db, make_company):
        self._add(db, make_company, "E00001", (5490, 1345, 1300))
        self._add(db, make_company, "E00002", (5490, 1345, 1300), suffix=None)    # 東証は公式との突合が見る
        self._add(db, make_company, "E00003", (1000, 1010, 1005), suffix=".F")
        res = scan_local_exchange_steps(db, accepted={}, registered={})
        assert [(h["edinet_code"], h["sec_code"], h["from_close"], h["to_close"]) for h in res["hits"]] == [
            ("E00001", "0001", 5490.0, 1345.0)]
        assert (res["n_checked"], res["n_accepted"]) == (2, 0)
        line = local_exchange_step_log_line(res)
        assert line.startswith("札証・福証の分割・併合の疑い: 1社（日次のある 2社・受け入れ済み 0件を除く）")
        assert "0001 2026-09-26 5490→1345円（1:4 の分割に近い）" in line and "REGISTERED_SPLITS" in line

    def test_registered_split_keeps_warning_until_the_price_is_repaired(self, db, make_company):
        """登録しただけで株価を直し忘れると誰も気づかない。直れば段差そのものが消える。"""
        self._add(db, make_company, "E00001", (5490, 1345, 1300))
        registered = {"E00001": (("2026-09-26", 0.25, "検体"),)}
        res = scan_local_exchange_steps(db, accepted={}, registered=registered)
        assert [h["registered"] for h in res["hits"]] == [True]
        assert "登録済み" in local_exchange_step_log_line(res) and "repair_registered_splits" in local_exchange_step_log_line(res)

    def test_accepted_step_is_counted_but_not_listed(self, db, make_company):
        """受け入れるのは会社と日付の組。同じ社の次の段差は鳴る。"""
        self._add(db, make_company, "E00001", (1000, 600, 610, 605, 600, 200))
        res = scan_local_exchange_steps(db, accepted={("E00001", "2026-09-26"): "業績予想の修正"}, registered={})
        assert [h["to_date"] for h in res["hits"]] == ["2026-09-30"] and res["n_accepted"] == 1

    def test_quiet_night(self, db, make_company):
        self._add(db, make_company, "E00001", (1000, 1010, 1005))
        assert local_exchange_step_log_line(scan_local_exchange_steps(db)) == (
            "札証・福証の分割・併合の疑い: 0社（日次のある 1社・受け入れ済み 0件を除く）")

    def test_no_company_to_check_is_a_failure(self, db):
        """対象が 0 社なら、`yahoo_suffix` か日次の読み込みが壊れている。「疑いなし」と読ませない。"""
        with pytest.raises(RuntimeError, match="0 社"):
            scan_local_exchange_steps(db)

    def test_every_accepted_step_has_a_reason(self):
        from collector_utils import LOCAL_STEP_ACCEPTED
        for (ec, d), reason in LOCAL_STEP_ACCEPTED.items():
            assert ec.startswith("E") and date.fromisoformat(d) and reason.strip()
