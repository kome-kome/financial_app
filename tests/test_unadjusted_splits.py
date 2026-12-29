"""tests/test_unadjusted_splits.py — 分割・併合の後で過去の株価が直っていない社を、直るまで出さない（Issue #1623）。

株式分割の晩は最新の株価だけが分割後の値になり、人が修復するまで、その社は大きく値下がりした割安な社に見える。
夜間の検知（#1253）が選んだ社を `app_settings` に残し、買い候補・絞り込み・売り候補・月初の写しが読む。ここが縛るのは:

1. 検知に成功した晩だけ一覧を丸ごと置き換え、失敗した晩は前の晩の一覧のまま（失敗を「0 社」にすると順位が黙って戻る）
2. `tradable_filters` と、そこを通らない所（絞り込み・売り候補・買う前の確認・写し）のすべてに効く
3. 一覧が空なら何も変わらず、読めなければ止まる
"""
import asyncio
import json
import os
import sys
from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("APP_SECRET_KEY", "test-secret-key")

import buy_checks  # noqa: E402
import collector_prices as cp  # noqa: E402
import prediction_snapshots as PS  # noqa: E402
from database import (  # noqa: E402
    KEY_UNADJUSTED_SPLITS, FinancialMetric, PredictionSnapshot, get_setting, non_tradable_breakdown,
    non_tradable_codes, replace_macro_enet_scores, replace_sell_quantile_scores, tradable_filters,
    unadjusted_splits, upsert_setting,
)
from plugins import sell_ranking as sr  # noqa: E402
from plugins.macro_snapshots import saved_mu_ranking, tradable_results  # noqa: E402
from plugins.utils import coerce_params  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OK, SPLIT = "E92001", "E92002"
ASOF = "2026-12-29"


def mark(db, ratios):
    """夜間の検知が残したのと同じ形で一覧を置く。"""
    cp.record_unadjusted_splits(db, {"companies": [{"edinet_code": ec, "canonical": r} for ec, r in ratios.items()]})


@pytest.fixture
def seeded(db, make_price, make_company, make_metric, make_fin):
    for ec, sec in ((OK, "2001"), (SPLIT, "2002")):
        db.add(make_company(edinet_code=ec, sec_code=sec, market="プライム", is_active=True))
        db.add(make_metric(edinet_code=ec, sec_code=sec, year=2023, is_active=True))
        db.add(make_fin(edinet_code=ec, year=2023))
        db.add(make_price(edinet_code=ec, trade_date=date.today().isoformat()))
    db.commit()
    return db


@pytest.fixture
def client(db):
    import api
    from fastapi.testclient import TestClient
    api.app.dependency_overrides[api.get_db] = lambda: db
    yield TestClient(api.app)
    api.app.dependency_overrides.clear()


def universe(db, **kw):
    return {ec for (ec,) in db.query(FinancialMetric.edinet_code).filter(*tradable_filters(db, **kw)).all()}


class TestRecord:
    def test_the_list_is_replaced_as_a_whole(self, db):
        """直った社は、次に成功した検知の晩に消える（0 社の晩も書く）。"""
        assert unadjusted_splits(db) == {}
        mark(db, {SPLIT: 0.1, "E92009": 0.5})
        assert unadjusted_splits(db) == {SPLIT: 0.1, "E92009": 0.5}
        mark(db, {"E92009": 0.5})
        assert unadjusted_splits(db) == {"E92009": 0.5}
        mark(db, {})
        assert unadjusted_splits(db) == {} and get_setting(db, KEY_UNADJUSTED_SPLITS) == "{}"

    @pytest.mark.parametrize("raw", ["", "[]", "null", '{"E92002": "x"}', "{"])
    def test_an_unreadable_list_stops_instead_of_meaning_none(self, db, raw):
        upsert_setting(db, KEY_UNADJUSTED_SPLITS, raw)
        with pytest.raises(ValueError):
            unadjusted_splits(db)
        with pytest.raises(ValueError):
            tradable_filters(db)

    def test_comparing_nothing_is_a_failure_not_zero_companies(self, monkeypatch):
        """突合日が全部 429 で取れないと、突合 0 件のまま「0 社」が返っていた。"""
        monkeypatch.setattr(cp, "JQUANTS_RATE_SLEEP", 0)
        monkeypatch.setattr(cp, "detect_price_scale_breaks", AsyncMock(
            return_value={"breaks": [], "compared": 0, "probe_dates": ["2026-10-06"], "coverage": (None, None)}))
        with pytest.raises(RuntimeError, match="1 社も突合できなかった"):
            asyncio.run(cp.scan_unadjusted_corporate_actions(object(), "key"))


class TestNightly:
    @staticmethod
    def _run(monkeypatch, scan):
        import _pipeline_incremental as pinc
        recorded, lines = MagicMock(), []
        for name, value in {
                "log": lambda m: lines.append(str(m)), "init_db": MagicMock(),
                "SessionLocal": MagicMock(return_value=MagicMock()),
                "run_full_collection": AsyncMock(return_value=False), "collect_macro_data": AsyncMock(return_value=0),
                "collect_stock_price_history_jquants": AsyncMock(return_value={"upserted": 0}),
                "fill_recent_stock_price_gap_yahoo": AsyncMock(
                    return_value={"skipped": False, "upserted": 0, "from": "a", "to": "b"}),
                "update_market_data_from_history": MagicMock(return_value=0),
                "scan_local_exchange_steps": MagicMock(return_value={"hits": [], "n_checked": 37, "n_accepted": 0}),
                "reporting_currency_mismatches": MagicMock(return_value={"hits": [], "n_recorded": 2}),
                "scan_unadjusted_corporate_actions": scan, "record_unadjusted_splits": recorded}.items():
            monkeypatch.setattr(pinc, name, value)
        asyncio.run(pinc.main())
        return recorded, lines

    def test_a_successful_scan_is_recorded(self, monkeypatch):
        res = {"companies": [], "n_breaks": 0, "n_withheld": 0, "n_accepted": 0, "n_unsnapped": 0, "probe_dates": []}
        recorded, lines = self._run(monkeypatch, AsyncMock(return_value=res))
        recorded.assert_called_once()
        assert recorded.call_args.args[1] is res
        assert any("未調整の分割・併合: 0社" in x for x in lines)

    def test_a_failed_scan_keeps_the_previous_list(self, monkeypatch):
        recorded, lines = self._run(monkeypatch, AsyncMock(side_effect=RuntimeError("429")))
        recorded.assert_not_called()
        assert any("未調整の分割・併合の検知に失敗" in x for x in lines)


class TestUniverse:
    def test_dropped_until_the_list_no_longer_has_it(self, seeded):
        assert universe(seeded) == {OK, SPLIT}
        mark(seeded, {SPLIT: 0.1})
        assert universe(seeded) == universe(seeded, include_pro_market=True) == {OK}
        mark(seeded, {})
        assert universe(seeded) == {OK, SPLIT}

    def test_breakdown_names_the_reason_and_stays_disjoint(self, seeded):
        mark(seeded, {SPLIT: 0.1})
        why = non_tradable_breakdown(seeded)
        assert why.pop("unadjusted_split") == {SPLIT} == non_tradable_codes(seeded)
        assert not any(why.values())

    def test_delisting_comes_first(self, db, make_company):
        db.add(make_company(edinet_code=SPLIT, sec_code="2002", is_active=False))
        db.commit()
        mark(db, {SPLIT: 0.1})
        why = non_tradable_breakdown(db)
        assert why["delisted"] == {SPLIT} and why["unadjusted_split"] == set()

    def test_buy_candidates_drop_it_and_count_it(self, seeded):
        replace_macro_enet_scores(seeded, [{"edinet_code": ec, "mu": mu, "r1_prime": None}
                                           for ec, mu in ((OK, 0.1), (SPLIT, 0.9))], ASOF)
        mark(seeded, {SPLIT: 0.1})
        got = saved_mu_ranking(seeded, "macro_enet")
        assert [r["edinet_code"] for r in got["rows"]] == [OK]
        assert got["excluded"]["unadjusted_split"] == 1 and got["excluded"]["fallback"] is False

    def test_no_detection_changes_nothing(self, seeded):
        before = tradable_results(seeded, [{"edinet_code": OK}, {"edinet_code": SPLIT}])
        n = len(tradable_filters(seeded))
        mark(seeded, {})
        assert tradable_results(seeded, [{"edinet_code": OK}, {"edinet_code": SPLIT}]) == before
        assert len(tradable_filters(seeded)) == n == 1


class TestScreening:
    @pytest.mark.parametrize("body", ({}, {"include_pro_market": True}, {"include_delisted": True}))
    def test_no_switch_brings_it_back(self, seeded, client, body):
        """PER・PBR も分割の比だけずれている（1:10 なら 10 分の 1 に見える）ので、絞り込みにも出さない。"""
        def codes():
            return {r["edinet_code"] for r in client.post("/api/screen", json=body).json()["results"]}
        assert codes() == {OK, SPLIT}
        mark(seeded, {SPLIT: 0.1})
        assert codes() == {OK}


class TestSellRanking:
    @pytest.mark.parametrize("with_s2", (True, False))
    def test_a_held_company_stays_listed_without_a_verdict(self, db, make_metric, with_s2):
        codes = [f"E930{i:02d}" for i in range(1, 6)] + [SPLIT]
        for i, ec in enumerate(codes):
            db.add(make_metric(edinet_code=ec, sec_code=str(3001 + i), company_name=ec, year=2023))
        db.commit()
        # 検知した社の予測を最も低くする（使ってしまえば必ず「売却」になる）。残りは買い候補の枠を埋める社
        mus = {ec: 0.1 * (i + 1) for i, ec in enumerate(codes)} | {SPLIT: -9.0}
        fillers = {f"EF{i:03d}": 9.0 + i for i in range(sr.KEEP_TOP)}
        replace_macro_enet_scores(db, [{"edinet_code": ec, "mu": v, "r1_prime": None}
                                       for ec, v in {**mus, **fillers}.items()], ASOF)
        if with_s2:
            replace_sell_quantile_scores(db, [{"edinet_code": ec, "q20": v} for ec, v in mus.items()], ASOF)
        mark(db, {SPLIT: 0.1})
        holdings = "\n".join(str(3001 + i) for i in range(len(codes)))
        got = sr.plugin.execute(coerce_params(sr.plugin.params_schema(), {"holdings": holdings}), db)
        by = {r["edinet_code"]: r for r in got["results"]}
        assert by[SPLIT]["action"] == "データ不足" and by[SPLIT]["mu"] is None
        assert [ec for ec, r in by.items() if r["action"] == "SELL"] == ["E93001"]


class TestBuyChecks:
    @staticmethod
    def _split_item(db):
        got = buy_checks.load(db, [SPLIT])[SPLIT]
        return got, next(i for i in got["items"] if i["key"] == "split")

    @pytest.mark.parametrize("ratio, label, words", (
        (0.1, "分割", "1 株 → 10 株の分割"), (1 / 1.1, "分割", "1 株 → 1.1 株の分割"), (10.0, "併合", "10 株 → 1 株の併合")))
    def test_it_no_longer_says_there_is_no_split(self, seeded, ratio, label, words):
        """公式の記録は約 12 週遅れるので、検知した晩でも「記録はありません」と出ていた。"""
        _, item = self._split_item(seeded)
        assert item["level"] == buy_checks.OK and "記録はありません" in item["text"]
        mark(seeded, {SPLIT: ratio})
        got, item = self._split_item(seeded)
        assert item["level"] == buy_checks.CHECK and words in item["text"]
        assert "過去の株価がまだ直っていません" in item["text"] and "記録はありません" not in item["text"]
        assert label in [t["label"] for t in got["tags"]]

    def test_an_older_split_is_still_explained(self):
        annuals = [buy_checks.Annual(date(2025, 3, 31), 10.0), buy_checks.Annual(date(2026, 3, 31), 10.0)]
        got = buy_checks.evaluate(annuals, [], [("2026-06-29", 0.5)], unadjusted=0.1)
        text = next(i["text"] for i in got["items"] if i["key"] == "split")
        assert "1 株 → 10 株の分割" in text and "2026-06-29 に 1 株 → 2 株の分割" in text


class TestMonthlySnapshot:
    @staticmethod
    def _snap(db):
        rows = [{"edinet_code": ec, "mu": 0.1, "r1_prime": None, "gap_ratio": None, "data_asof": ASOF} for ec in (OK, SPLIT)]
        out = PS.snapshot_month(db, today=date(2027, 1, 1), code_version="abc", preprocess_version="1",
                                sources=("macro_enet",), reader=lambda _db, _s: rows, is_local=True)
        return out["macro_enet"], {ec for (ec,) in db.query(PredictionSnapshot.edinet_code)}

    def test_it_is_left_out_and_counted(self, db):
        """画面では買わない社を、仮想運用（写しのとおりに買う計算）だけが買わないようにする。"""
        mark(db, {SPLIT: 0.1})
        (status, detail), codes = self._snap(db)
        assert status == PS.STATUS_WROTE and codes == {OK}
        assert "株価が未調整の 1 社を除く" in detail

    def test_nothing_is_said_when_nothing_is_left_out(self, db):
        (status, detail), codes = self._snap(db)
        assert status == PS.STATUS_WROTE and codes == {OK, SPLIT} and "除く" not in detail


class TestRenderAndScreen:
    def test_the_list_reaches_render(self):
        """届かないと、公開側だけ順位が違う。"""
        from scripts import render_sync
        assert render_sync.is_footprint_key(KEY_UNADJUSTED_SPLITS)

    def test_the_screen_reads_the_count(self):
        with open(os.path.join(ROOT, "static", "js", "analysis.js"), encoding="utf-8") as f:
            assert "ex.unadjusted_split" in f.read()

    def test_the_stored_form_is_plain_json(self, db):
        mark(db, {SPLIT: 0.1})
        assert json.loads(get_setting(db, KEY_UNADJUSTED_SPLITS)) == {SPLIT: 0.1}
