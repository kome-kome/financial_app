"""_pipeline_incremental.main() の差分収集固有の制御フローを検証する。

外部 I/O（DB・ネットワーク）は全てモックし、Phase 4 の
「J-Quants 直近取得 → catchup（Yahoo 暫定値を J-Quants 公式値で上書き）→
Yahoo gap-fill → financial_records 反映」の呼び出し制御と、
Phase 1 キャンセル時の早期終了を検証する。test_pipeline_utils.py の方針に倣う。
"""
import asyncio
import os
import sys
from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import _pipeline_incremental as pinc
from collector_utils import EdinetAccessError
from scripts.check_nightly_collect import parse_nightly_log

# 未調整の分割・併合の検知（#1253）が何も見つけなかった晩の戻り
_EMPTY_UNADJ = {"companies": [], "n_breaks": 0, "n_withheld": 0, "n_accepted": 0,
                "n_unsnapped": 0, "probe_dates": []}


@pytest.fixture(autouse=True)
def _no_jquants_in_unadjusted_scan(monkeypatch):
    """未調整の分割・併合の検知は J-Quants を叩く。`.env` にキーがある環境で本物へ届かないよう、
    このファイルの全テストで差し替える（測るテストは `patch.multiple` で上書きする）。"""
    monkeypatch.setattr(pinc, "scan_unadjusted_corporate_actions",
                        AsyncMock(return_value=dict(_EMPTY_UNADJ)))
    # 札証・福証の段差の検知（#1441）は DB を読む。このファイルのセッションは偽物なので同じく差し替える。
    monkeypatch.setattr(pinc, "scan_local_exchange_steps",
                        MagicMock(return_value={"hits": [], "n_checked": 37, "n_accepted": 0}))
    # 財務の通貨の照合（#1528）も DB を読む
    monkeypatch.setattr(pinc, "reporting_currency_mismatches",
                        MagicMock(return_value={"hits": [], "n_recorded": 2}))


def _run_main_with_mocks(*, cancelled=False):
    """main() の外部依存をモックし、各モックを返す。実 DB / 通信なし。"""
    mocks = {
        "log": MagicMock(),                      # ファイル書き込みを抑止
        "init_db": MagicMock(),
        "SessionLocal": MagicMock(return_value=MagicMock()),
        "run_full_collection": AsyncMock(return_value=cancelled),  # 戻り値=cancelled
        "collect_macro_data": AsyncMock(return_value=0),
        "collect_stock_price_history_jquants": AsyncMock(return_value={"upserted": 0}),
        "fill_recent_stock_price_gap_yahoo": AsyncMock(
            return_value={"skipped": False, "upserted": 0, "from": "a", "to": "b"}),
        "update_market_data_from_history": MagicMock(return_value=0),
    }
    with patch.multiple(pinc, **mocks):
        asyncio.run(pinc.main())
    return mocks


class TestPhase4Control:
    def test_jquants_catchup_and_yahoo_gapfill_sequence(self):
        mocks = _run_main_with_mocks(cancelled=False)

        jq = mocks["collect_stock_price_history_jquants"]
        # J-Quants は catchup の1回のみ。直近 days_back=14 の取得は 84日エンバーゴ内で
        # 構造的に常に0件かつ全日403で中断ガードを誤発火させたため撤去した（#419 / #425）
        assert jq.await_count == 1
        catchup = jq.await_args_list[0]
        # catchup は today-90 〜 today-80（J-Quants 公式値で Yahoo 暫定値を上書きする経路）
        assert catchup.kwargs["date_from"] == date.today() - timedelta(days=90)
        assert catchup.kwargs["date_to"] == date.today() - timedelta(days=80)
        assert "days_back" not in catchup.kwargs   # catchup は明示日付指定

        # Yahoo gap-fill が gap_days=0 で必ず走る（steady-state の直近補完フォールバック）
        gap = mocks["fill_recent_stock_price_gap_yahoo"]
        assert gap.await_count == 1
        assert gap.await_args.kwargs["gap_days"] == 0

        # 最後に financial_records.stock_price へ反映（point_in_time=False のデフォルト）
        assert mocks["update_market_data_from_history"].call_count == 1

    def test_macro_collection_runs_before_market_phase(self):
        mocks = _run_main_with_mocks(cancelled=False)
        assert mocks["collect_macro_data"].await_count == 1

    def test_yahoo_runs_before_jquants(self):
        """鮮度を担う Yahoo を J-Quants より先に走らせる（#425）。

        片方の収集元の障害がもう片方を巻き添えにしないための順序。
        """
        order = []

        async def _yahoo(*a, **kw):
            order.append("yahoo")
            return {"skipped": False, "upserted": 0, "from": "a", "to": "b"}

        async def _jq(*a, **kw):
            order.append("jquants")
            return {"upserted": 0}

        with patch.multiple(
            pinc,
            log=MagicMock(), init_db=MagicMock(),
            SessionLocal=MagicMock(return_value=MagicMock()),
            run_full_collection=AsyncMock(return_value=False),
            collect_macro_data=AsyncMock(return_value=0),
            collect_stock_price_history_jquants=AsyncMock(side_effect=_jq),
            fill_recent_stock_price_gap_yahoo=AsyncMock(side_effect=_yahoo),
            update_market_data_from_history=MagicMock(return_value=0),
        ):
            asyncio.run(pinc.main())

        assert order == ["yahoo", "jquants"]

    def test_jquants_catchup_failure_does_not_block_market_data_update(self):
        """J-Quants catchup が例外を出しても Yahoo 補完と PER/PBR 反映は完了する（#425）。"""
        mocks = {
            "log": MagicMock(),
            "init_db": MagicMock(),
            "SessionLocal": MagicMock(return_value=MagicMock()),
            "run_full_collection": AsyncMock(return_value=False),
            "collect_macro_data": AsyncMock(return_value=0),
            "collect_stock_price_history_jquants": AsyncMock(
                side_effect=ValueError("J-Quants 側の障害")),
            "fill_recent_stock_price_gap_yahoo": AsyncMock(
                return_value={"skipped": False, "upserted": 5, "from": "a", "to": "b"}),
            "update_market_data_from_history": MagicMock(return_value=3),
        }
        with patch.multiple(pinc, **mocks):
            asyncio.run(pinc.main())   # 例外が伝播しないこと自体が検証対象

        assert mocks["fill_recent_stock_price_gap_yahoo"].await_count == 1
        assert mocks["update_market_data_from_history"].call_count == 1


class TestPhase1Cancellation:
    def test_cancellation_skips_all_later_phases(self):
        # Phase 1（XBRL 差分収集）がキャンセルを返したら後続フェーズは実行されない
        mocks = _run_main_with_mocks(cancelled=True)
        assert mocks["collect_macro_data"].await_count == 0
        assert mocks["collect_stock_price_history_jquants"].await_count == 0
        assert mocks["fill_recent_stock_price_gap_yahoo"].await_count == 0
        assert mocks["update_market_data_from_history"].call_count == 0


class TestEdinetFailureDoesNotBlockPricesOrMacro:
    """EDINET の障害が株価・マクロを巻き添えにしない（#425 の原則・#580）。

    #577 で「全件失敗を失敗として現す」ために `EdinetAccessError` を送出するようにしたが、
    それを `main()` で素通りさせると Phase 3（マクロ）と Phase 4（株価）が丸ごと走らなくなる。
    2026-08-30 は EDINET が全滅していてもマクロ 41,306件・Yahoo gap-fill 341社・鮮度 fresh を
    取れており、その半分を落とすのは直した穴より高くつく。
    """

    def _mocks(self):
        return {
            "log": MagicMock(),
            "init_db": MagicMock(),
            "SessionLocal": MagicMock(return_value=MagicMock()),
            "run_full_collection": AsyncMock(
                side_effect=EdinetAccessError("書類一覧が連続で取得できない", 10)),
            "collect_macro_data": AsyncMock(return_value=41306),
            "collect_stock_price_history_jquants": AsyncMock(return_value={"upserted": 0}),
            "fill_recent_stock_price_gap_yahoo": AsyncMock(
                return_value={"skipped": False, "upserted": 26, "from": "a", "to": "b"}),
            "update_market_data_from_history": MagicMock(return_value=3),
        }

    def test_macro_and_prices_still_run(self):
        mocks = self._mocks()
        with patch.multiple(pinc, **mocks):
            with pytest.raises(SystemExit):
                asyncio.run(pinc.main())
        assert mocks["collect_macro_data"].await_count == 1
        assert mocks["fill_recent_stock_price_gap_yahoo"].await_count == 1
        assert mocks["update_market_data_from_history"].call_count == 1

    def test_exits_non_zero_so_the_failure_is_filed(self):
        """握って続けるが**成功にはしない**——さもないと #577 で塞いだ穴がそのまま戻る。

        非ゼロで抜ければ `batch_common` が `nightly_last_success` を進めず起票する。
        """
        with patch.multiple(pinc, **self._mocks()):
            with pytest.raises(SystemExit) as ei:
                asyncio.run(pinc.main())
        assert ei.value.code != 0

    def test_healthy_run_still_exits_zero(self):
        """正常時に SystemExit を投げない（失敗フラグが立ちっぱなしにならないこと）。"""
        mocks = self._mocks()
        mocks["run_full_collection"] = AsyncMock(return_value=False)
        with patch.multiple(pinc, **mocks):
            asyncio.run(pinc.main())   # 例外が出ないこと自体が検証対象


class TestTtmRebuildFailureIsContainedButReported:
    """TTM の作り直し（#424 子2）が失敗しても、後続の自己検証は続けて最後に非0で抜ける。

    TTM は既定では誰も読まない側の表（学習パネルが `use_fin_rows("with_ttm")` の内側でだけ
    読む）なので、ここで抜けると株価鮮度と段差の走査——**本番の画面が依存する側**——まで
    巻き添えで止まる。一方、黙って成功にすると前夜の TTM 行が「新しい半期を反映したもの」に
    見え続ける（#504 と同型）。
    """

    def _mocks(self):
        return {
            "log": MagicMock(),
            "init_db": MagicMock(),
            "SessionLocal": MagicMock(return_value=MagicMock()),
            "run_full_collection": AsyncMock(return_value=False),
            "collect_macro_data": AsyncMock(return_value=0),
            "collect_stock_price_history_jquants": AsyncMock(return_value={"upserted": 0}),
            "fill_recent_stock_price_gap_yahoo": AsyncMock(
                return_value={"skipped": False, "upserted": 0, "from": "a", "to": "b"}),
            "update_market_data_from_history": MagicMock(return_value=0),
            "rebuild_ttm_financial_records": MagicMock(
                side_effect=RuntimeError("TTM 行が1件も作れなかった")),
            "price_freshness": MagicMock(return_value={}),
        }

    def test_later_self_checks_still_run_and_exit_is_non_zero(self):
        mocks = self._mocks()
        with patch.multiple(pinc, **mocks):
            with pytest.raises(SystemExit) as ei:
                asyncio.run(pinc.main())
        assert mocks["price_freshness"].call_count == 1      # 後続は巻き添えにしない
        assert ei.value.code != 0

    def test_success_exits_zero(self):
        mocks = self._mocks()
        mocks["rebuild_ttm_financial_records"] = MagicMock(return_value=17268)
        with patch.multiple(pinc, **mocks):
            asyncio.run(pinc.main())
        assert mocks["rebuild_ttm_financial_records"].call_count == 1


class TestFullPipelineKeepsFailFast:
    def test_gh_pipeline_does_not_swallow_edinet_error(self):
        """全件収集（`_pipeline_gh.py`）は握らない＝意図的な非対称（#580）。

        XBRL が取れないなら全件収集は走らせる意味が無いので、早く落ちるほうが正しい。
        差分側と揃えようとして握りを足すと、手動実行が黙って空振りするようになる。
        """
        body = open(os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "_pipeline_gh.py"), encoding="utf-8").read()
        assert "except EdinetAccessError" not in body


class TestScaleGuardLines:
    """#765 の2行（Yahoo の不採用・株価表の段差の走査）が毎晩ログに出る。

    書式は `collector_prices` の書式関数が唯一の源で、`scripts/check_nightly_collect.py` が
    それを読む。走査の失敗は収集を止めない。
    """

    def _run(self, gap_result, scan):
        mocks = {
            "log": MagicMock(),
            "init_db": MagicMock(),
            "SessionLocal": MagicMock(return_value=MagicMock()),
            "run_full_collection": AsyncMock(return_value=False),
            "collect_macro_data": AsyncMock(return_value=0),
            "collect_stock_price_history_jquants": AsyncMock(return_value={"upserted": 0}),
            "fill_recent_stock_price_gap_yahoo": AsyncMock(return_value=gap_result),
            "update_market_data_from_history": MagicMock(return_value=0),
            "scan_price_scale_steps": scan,
        }
        with patch.multiple(pinc, **mocks):
            asyncio.run(pinc.main())
        return [str(c.args[0]) for c in mocks["log"].call_args_list if c.args]

    def test_both_lines_are_logged(self):
        gap = {"skipped": False, "upserted": 1, "from": "a", "to": "b",
               "scale_rejected": 1, "scale_rejected_new": 1, "scale_dropped_bars": 2,
               "scale_rejected_examples": [{"edinet_code": "E25282", "from_date": "2026-09-11",
                                            "from_close": 3700.0, "to_date": "2026-09-14",
                                            "to_close": 16280000512.0}]}
        scan = MagicMock(return_value={"companies": [], "daily_steps": 0,
                                       "weekly_steps": 0, "hits": []})
        lines = self._run(gap, scan)
        assert any("Yahoo スケール段差で不採用: 1社・2本（うち新規 1社）" in l for l in lines)
        assert any("株価スケール段差（≥100倍）: 0社（日次 0件・週次 0件）" in l for l in lines)

    def test_old_gap_result_without_keys_logs_no_rejection_line(self):
        """新しいキーを持たない結果（旧書式）では不採用の行を出さない＝「不明」のまま。"""
        scan = MagicMock(return_value={"companies": [], "daily_steps": 0,
                                       "weekly_steps": 0, "hits": []})
        lines = self._run({"skipped": False, "upserted": 0, "from": "a", "to": "b"}, scan)
        assert not any("スケール段差で不採用" in l for l in lines)

    def test_scan_failure_does_not_stop_the_pipeline(self):
        scan = MagicMock(side_effect=RuntimeError("boom"))
        lines = self._run({"skipped": False, "upserted": 0, "from": "a", "to": "b"}, scan)
        assert any("株価スケール段差の走査に失敗（継続します）: RuntimeError: boom" in l
                   for l in lines)
        assert any("差分収集パイプライン完了" in l for l in lines)


class TestScaleMismatchIsAlwaysWritten:
    """公式値を書かなかった行数（#620 の選別）を、0 の晩もログに出す（#775）。

    混ざった後に気づく夜間の検知は退役したので、選別が働いているかを見る手がかりはこの行だけ。
    0 を省くと「選別が 0 件」と「選別が走らなかった・書式が変わった」を見分けられない。
    """

    def _catchup(self, result):
        mocks = {
            "log": MagicMock(),
            "init_db": MagicMock(),
            "SessionLocal": MagicMock(return_value=MagicMock()),
            "run_full_collection": AsyncMock(return_value=False),
            "collect_macro_data": AsyncMock(return_value=0),
            "collect_stock_price_history_jquants": AsyncMock(return_value=result),
            "fill_recent_stock_price_gap_yahoo": AsyncMock(
                return_value={"skipped": False, "upserted": 0, "from": "a", "to": "b"}),
            "update_market_data_from_history": MagicMock(return_value=0),
        }
        with patch.multiple(pinc, **mocks):
            asyncio.run(pinc.main())
        lines = [str(c.args[0]) for c in mocks["log"].call_args_list if c.args]
        return parse_nightly_log("\n".join(lines))

    @pytest.mark.parametrize("rows, companies", [(0, []), (3, ["E00001", "E00002"])])
    def test_count_is_logged_and_read_back(self, rows, companies):
        r = self._catchup({"upserted": 10, "scale_mismatch": rows,
                           "scale_mismatch_companies": companies})
        assert r["catchup_upserted"] == 10
        assert (r["scale_mismatch_rows"], r["scale_mismatch_companies"]) == (rows, len(companies))

    def test_result_without_the_count_stays_unknown(self):
        r = self._catchup({"upserted": 10})
        assert r["catchup_upserted"] == 10 and r["scale_mismatch_rows"] is None


class TestUnadjustedSplitLine:
    """未調整の分割・併合の検知（#1253）の行が毎晩出る。失敗しても収集は止めない。"""

    _SCAN = MagicMock(return_value={"companies": [], "daily_steps": 0, "weekly_steps": 0, "hits": []})

    def _run(self, unadj):
        mocks = {
            "log": MagicMock(),
            "init_db": MagicMock(),
            "SessionLocal": MagicMock(return_value=MagicMock()),
            "run_full_collection": AsyncMock(return_value=False),
            "collect_macro_data": AsyncMock(return_value=0),
            "collect_stock_price_history_jquants": AsyncMock(return_value={"upserted": 0}),
            "fill_recent_stock_price_gap_yahoo": AsyncMock(
                return_value={"skipped": False, "upserted": 0, "from": "a", "to": "b"}),
            "update_market_data_from_history": MagicMock(return_value=0),
            "scan_price_scale_steps": self._SCAN,
            "scan_unadjusted_corporate_actions": unadj,
        }
        with patch.multiple(pinc, **mocks):
            asyncio.run(pinc.main())
        return [str(c.args[0]) for c in mocks["log"].call_args_list if c.args]

    def test_line_is_logged_every_night(self):
        unadj = AsyncMock(return_value={**_EMPTY_UNADJ, "n_breaks": 2, "n_withheld": 1,
                                        "probe_dates": ["2026-08-21"] * 3})
        lines = self._run(unadj)
        unadj.assert_awaited_once()
        assert any("未調整の分割・併合: 0社（公式 AdjC と 1% 超ずれ 2社・突合 3日" in l for l in lines)

    def test_local_exchange_line_is_logged_every_night(self):
        lines = self._run(AsyncMock(return_value=dict(_EMPTY_UNADJ)))
        assert any("札証・福証の分割・併合の疑い: 0社（日次のある 37社" in l for l in lines)

    def test_local_exchange_failure_does_not_stop_the_pipeline(self, monkeypatch):
        monkeypatch.setattr(pinc, "scan_local_exchange_steps", MagicMock(side_effect=RuntimeError("0 社")))
        lines = self._run(AsyncMock(return_value=dict(_EMPTY_UNADJ)))
        assert any("札証・福証の分割・併合の検知に失敗（継続します）: RuntimeError" in l for l in lines)
        assert any("差分収集パイプライン完了" in l for l in lines)

    def test_reporting_currency_line_is_logged_every_night(self):
        lines = self._run(AsyncMock(return_value=dict(_EMPTY_UNADJ)))
        assert any("財務の通貨が登録表と食い違う: 0社（記録のある 2社と照合）" in l for l in lines)

    def test_reporting_currency_failure_does_not_stop_the_pipeline(self, monkeypatch):
        monkeypatch.setattr(pinc, "reporting_currency_mismatches", MagicMock(side_effect=ValueError("壊れた記録")))
        lines = self._run(AsyncMock(return_value=dict(_EMPTY_UNADJ)))
        assert any("財務の通貨の照合に失敗（継続します）: ValueError" in l for l in lines)
        assert not any("財務の通貨が登録表と食い違う" in l for l in lines)      # 「0社」と読ませない
        assert any("差分収集パイプライン完了" in l for l in lines)

    def test_failure_does_not_stop_the_pipeline(self):
        lines = self._run(AsyncMock(side_effect=RuntimeError("JQUANTS_API_KEY が未設定")))
        assert any("未調整の分割・併合の検知に失敗（継続します）: RuntimeError" in l for l in lines)
        assert any("札証・福証の分割・併合" in l for l in lines)      # 後続の検知も回る
        assert any("差分収集パイプライン完了" in l for l in lines)
