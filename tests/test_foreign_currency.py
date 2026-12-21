"""tests/test_foreign_currency.py — 財務を外貨で報告する社を分析から外す（Issue #1507）。

ドルの数字が円として DB に入っているので、円の株価と比べる値（PER・PBR・理論株価・予測）が約 150 倍ずれる。
ここが縛るのは:

1. `tradable_filters` が切り替え無しで外し、除外理由の内訳の和が除外の集合と一致する
2. 共通の関数を通らない2か所（スクリーニング・売り候補ランキング）でも外れる
3. 企業詳細は開けたまま通貨コードを返し、画面が注記を出す
"""
import os
import sys
from datetime import date

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("APP_SECRET_KEY", "test-secret-key")

from database import (  # noqa: E402
    FOREIGN_CURRENCY_REPORTERS, PRO_MARKET, FinancialMetric, foreign_currency_codes,
    non_tradable_breakdown, non_tradable_codes, replace_macro_enet_scores,
    replace_sell_quantile_scores, tradable_filters,
)
from plugins import sell_ranking as sr  # noqa: E402
from plugins.macro_snapshots import tradable_results  # noqa: E402
from plugins.utils import coerce_params  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FOREIGN = "E01725"
ASOF = "2026-07-29"


def seed(db, make_price, make_company, make_metric, make_fin):
    """円の社・外貨の社・廃止の社・PRO Market の社。"""
    for ec, sec, market, active in (("E92001", "2001", "プライム", True), (FOREIGN, "2002", "プライム", True),
                                    ("E92003", "2003", "プライム", False), ("E92004", "2004", PRO_MARKET, True)):
        db.add(make_company(edinet_code=ec, sec_code=sec, market=market, is_active=active))
        db.add(make_metric(edinet_code=ec, sec_code=sec, year=2023, is_active=active))
        db.add(make_fin(edinet_code=ec, year=2023))
        db.add(make_price(edinet_code=ec, trade_date=date.today().isoformat()))
    db.commit()


@pytest.fixture
def seeded(db, make_price, make_company, make_metric, make_fin):
    seed(db, make_price, make_company, make_metric, make_fin)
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


class TestTradableFilters:
    def test_the_registered_companies(self):
        assert FOREIGN_CURRENCY_REPORTERS == {"E01725": "USD", "E05951": "USD"}

    def test_dropped_with_and_without_the_pro_market_switch(self, seeded):
        assert universe(seeded) == {"E92001"}
        assert universe(seeded, include_pro_market=True) == {"E92001", "E92004"}

    def test_only_companies_in_the_db_become_a_condition(self, db, make_company):
        """登録表をそのまま返すと、該当が無い DB でも NOT IN が積まれる。"""
        db.add(make_company(edinet_code="E92001", sec_code="2001", is_active=True))
        db.commit()
        assert foreign_currency_codes(db) == set()
        assert len(tradable_filters(db)) == 1

    def test_breakdown_is_disjoint_and_sums_to_the_excluded_set(self, seeded):
        why = non_tradable_breakdown(seeded)
        assert why == {"delisted": {"E92003"}, "stale": set(), "illiquid": set(),
                       "pro_market": {"E92004"}, "foreign_currency": {FOREIGN}}
        assert set().union(*why.values()) == non_tradable_codes(seeded)
        assert sum(len(v) for v in why.values()) == len(non_tradable_codes(seeded))

    def test_delisting_comes_before_the_currency(self, db, make_company):
        """外貨の社が廃止になったら、理由は上場廃止だけに数える（重ねない）。"""
        db.add(make_company(edinet_code=FOREIGN, sec_code="2002", is_active=False))
        db.commit()
        why = non_tradable_breakdown(db)
        assert why["delisted"] == {FOREIGN} and why["foreign_currency"] == set()

    def test_model_tables_drop_it_and_count_it(self, seeded):
        kept, excluded = tradable_results(seeded, [{"edinet_code": "E92001"}, {"edinet_code": FOREIGN}])
        assert [r["edinet_code"] for r in kept] == ["E92001"]
        assert excluded["foreign_currency"] == 1 and excluded["fallback"] is False


class TestScreening:
    @pytest.mark.parametrize("body, expected", (
        ({}, {"E92001"}),
        ({"include_pro_market": True}, {"E92001", "E92004"}),
        ({"include_delisted": True}, {"E92001", "E92003"}),
        ({"market": "プライム"}, {"E92001"}),
    ))
    def test_no_switch_brings_it_back(self, seeded, client, body, expected):
        rows = client.post("/api/screen", json=body).json()["results"]
        assert {r["edinet_code"] for r in rows} == expected


class TestSellRanking:
    """予測はドルの数字を円として作った値なので、保有していても売りの札を付けない。"""

    @staticmethod
    def _run(db, make_metric, with_s2):
        codes = [f"E930{i:02d}" for i in range(1, 6)] + [FOREIGN]
        for i, ec in enumerate(codes):
            db.add(make_metric(edinet_code=ec, sec_code=str(3001 + i), company_name=ec, year=2023))
        db.commit()
        # 外貨の社の予測を最も低くする（使ってしまえば必ず「売却」になる）。残りは買い候補の枠を埋める社
        mus = {ec: 0.1 * (i + 1) for i, ec in enumerate(codes)} | {FOREIGN: -9.0}
        fillers = {f"EF{i:03d}": 9.0 + i for i in range(sr.KEEP_TOP)}
        replace_macro_enet_scores(db, [{"edinet_code": ec, "mu": v, "r1_prime": None}
                                       for ec, v in {**mus, **fillers}.items()], ASOF)
        if with_s2:
            replace_sell_quantile_scores(db, [{"edinet_code": ec, "q20": v} for ec, v in mus.items()], ASOF)
        holdings = "\n".join(str(3001 + i) for i in range(len(codes)))
        return sr.plugin.execute(coerce_params(sr.plugin.params_schema(), {"holdings": holdings}), db)

    @pytest.mark.parametrize("with_s2, source", ((True, sr.SELL_KEY_S2), (False, sr.MU_SOURCE)))
    def test_held_foreign_reporter_is_no_data(self, db, make_metric, with_s2, source):
        got = self._run(db, make_metric, with_s2)
        assert got["sell_key_source"] == source
        by = {r["edinet_code"]: r for r in got["results"]}
        assert by[FOREIGN]["action"] == "データ不足" and by[FOREIGN]["mu"] is None
        assert got["results"][-1]["edinet_code"] == FOREIGN
        # 下位 1/5 は残りの 5 社で数える（外貨の社が枠を使わない）
        assert [ec for ec, r in by.items() if r["action"] == "SELL"] == ["E93001"]
        assert got["n_no_data"] == 1


class TestCompanyPage:
    def test_api_returns_the_currency_only_for_foreign_reporters(self, seeded, client):
        got = client.get(f"/api/financials/{FOREIGN}")
        assert got.status_code == 200 and got.json()["reporting_currency"] == "USD"
        assert client.get("/api/financials/E92001").json()["reporting_currency"] is None

    def test_screens_read_the_keys(self):
        """応答のキーの名前が画面とずれても失敗として現れない（注記が黙って出なくなる）。"""
        def js(name):
            return open(os.path.join(ROOT, "static", "js", name), encoding="utf-8").read()
        assert "foreignCurrencyNote(d.reporting_currency)" in js("company.js")
        assert "ex.foreign_currency" in js("analysis.js")
