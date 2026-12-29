"""tests/test_pro_market.py — TOKYO PRO Market の銘柄を初期設定で外す（Issue #1472）。

一般の個人投資家は PRO Market で買い注文を出せない。値付きなし（#1471）だけでは、たまに約定する社が残る。
ここが縛るのは:

1. `tradable_filters` が既定で外し、`include_pro_market=True` でも値付きなしの除外は効いたまま
2. **計算の母集団（sector_ols の当日回帰など）は切り替えを渡さない**＝オンでも学習に入らない
3. ランキング3種・スクリーニングの切り替え（既定オフ）と、企業詳細の市場区分
"""
import ast
import os
import sys
from datetime import date, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("APP_SECRET_KEY", "test-secret-key")

from database import (  # noqa: E402
    LIQUIDITY_WINDOW_BDAYS, PRO_MARKET, FinancialMetric, non_tradable_breakdown, pro_market_codes,
    tradable_filters,
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 切り替えを渡してよいのは表示の3経路だけ。計算の母集団は既定（PRO Market を外す）のまま呼ぶ。
DISPLAY_CALLERS = ("plugins/recommend.py", "plugins/gap_analysis.py", "plugins/net_cash_analysis.py")
COMPUTE_CALLERS = ("plugins/sector_ols.py", "plugins/sell_ranking.py", "plugins/macro_snapshots.py",
                   "database.py")


def weekdays_ending(end: date, n: int) -> list:
    out, d = [], end
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d -= timedelta(days=1)
    return out[::-1]


def seed(db, make_price, make_company, make_metric, make_fin=None):
    """プライム（通常）・PRO（売買あり）・PRO（値付きなし）・市場不明の4社。今日で終わる窓に株価を置く。"""
    dates = weekdays_ending(date.today(), LIQUIDITY_WINDOW_BDAYS)
    spec = (("E91001", "1001", "プライム", 1000.0), ("E91002", "1002", PRO_MARKET, 100.0),
            ("E91003", "1003", PRO_MARKET, 0.0), ("E91004", "1004", None, 1000.0))
    for ec, sec, market, vol in spec:
        db.add(make_company(edinet_code=ec, sec_code=sec, market=market, is_active=True))
        db.add(make_metric(edinet_code=ec, year=2023, is_active=True))
        if make_fin is not None:
            db.add(make_fin(edinet_code=ec, year=2023))
        for d in dates:
            db.add(make_price(edinet_code=ec, trade_date=d, close=500.0, volume=vol))
    db.commit()


def universe(db, **kw):
    return {ec for (ec,) in db.query(FinancialMetric.edinet_code).filter(*tradable_filters(db, **kw)).all()}


class TestTradableFilters:
    def test_pro_market_is_dropped_by_default(self, db, make_price, make_company, make_metric):
        seed(db, make_price, make_company, make_metric)
        assert pro_market_codes(db) == {"E91002", "E91003"}
        # 市場が不明（空欄）の社は黙って外さない
        assert universe(db) == {"E91001", "E91004"}

    def test_switch_keeps_illiquid_exclusion(self, db, make_price, make_company, make_metric):
        seed(db, make_price, make_company, make_metric)
        assert universe(db, include_pro_market=True) == {"E91001", "E91002", "E91004"}

    def test_breakdown_labels_pro_market_after_illiquid(self, db, make_price, make_company, make_metric):
        seed(db, make_price, make_company, make_metric)
        assert non_tradable_breakdown(db) == {"delisted": set(), "stale": set(),
                                              "illiquid": {"E91003"}, "pro_market": {"E91002"},
                                              "unadjusted_split": set(), "foreign_currency": set()}


class TestOnlyDisplayPathsPassTheSwitch:
    """計算の母集団へ切り替えを渡すと、オンにしたとき PRO Market の株価で係数や基準が作られる。構文で縛る。"""

    @staticmethod
    def _passes_switch(relpath: str) -> bool:
        tree = ast.parse(open(os.path.join(ROOT, relpath), encoding="utf-8").read())
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "tradable_filters"
                    and any(k.arg == "include_pro_market" for k in node.keywords)):
                return True
        return False

    @pytest.mark.parametrize("relpath", COMPUTE_CALLERS)
    def test_compute_paths_use_the_default(self, relpath):
        assert not self._passes_switch(relpath), f"{relpath} が include_pro_market を渡している"

    @pytest.mark.parametrize("relpath", DISPLAY_CALLERS)
    def test_display_paths_pass_the_switch(self, relpath):
        assert self._passes_switch(relpath), f"{relpath} が切り替えを tradable_filters へ渡していない"


class TestPluginParams:
    @pytest.mark.parametrize("name", ("recommend", "gap_analysis", "net_cash_analysis"))
    def test_switch_defaults_off(self, name):
        from plugins import get_plugin
        from plugins.utils import coerce_params
        p = get_plugin(name)
        assert p.params_schema()["include_pro_market"]["type"] == "checkbox"
        assert coerce_params(p.params_schema(), {})["include_pro_market"] is False

    def test_gap_analysis_respects_switch(self, db, make_price, make_company, make_metric):
        from plugins import get_plugin
        from plugins.utils import coerce_params
        seed(db, make_price, make_company, make_metric)
        for ec in ("E91001", "E91002", "E91003"):
            m = db.query(FinancialMetric).filter(FinancialMetric.edinet_code == ec).one()
            m.gap_ratio, m.predicted_market_cap, m.market_cap = 10.0, 1100.0, 1000.0
        db.commit()
        p = get_plugin("gap_analysis")
        # 依存（業種別OLSの実行済み）の確認は通さず execute を直接呼ぶ（test_gap_analysis.py と同じ作法）
        off = p.execute(coerce_params(p.params_schema(), {}), db)
        on = p.execute(coerce_params(p.params_schema(), {"include_pro_market": True}), db)
        assert {r["edinet_code"] for r in off["results"]} == {"E91001"}
        assert {r["edinet_code"] for r in on["results"]} == {"E91001", "E91002"}


@pytest.fixture
def client(db):
    import api
    from fastapi.testclient import TestClient
    api.app.dependency_overrides[api.get_db] = lambda: db
    yield TestClient(api.app)
    api.app.dependency_overrides.clear()


class TestEndpoints:
    def test_screen_switch(self, db, client, make_price, make_company, make_metric, make_fin):
        seed(db, make_price, make_company, make_metric, make_fin)

        def codes(body):
            return {r["edinet_code"] for r in client.post("/api/screen", json=body).json()["results"]}

        assert codes({}) == {"E91001", "E91004"}
        assert codes({"include_pro_market": True}) == {"E91001", "E91002", "E91004"}
        # 市場に PRO Market を選んだら含める指定とみなす（値付きなしは外したまま）
        assert codes({"market": PRO_MARKET}) == {"E91002"}

    def test_company_page_shows_market(self, db, client, make_price, make_company, make_metric):
        seed(db, make_price, make_company, make_metric)
        assert client.get("/api/financials/E91002").json()["market"] == PRO_MARKET
        assert client.get("/api/financials/E91001").json()["market"] == "プライム"
        assert client.get("/api/financials/E91004").json()["market"] is None
