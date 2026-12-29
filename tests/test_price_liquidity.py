"""tests/test_price_liquidity.py — 売買が成立していない銘柄（値付きなし）を割安判定から外す（Issue #1471）。

6695（キャストリコ・TOKYO PRO Market）は約5年間 150 円・出来高0のまま、乖離率 731.81% で並んでいた。
`stale_price_codes` は最終株価日しか見ないので、Yahoo が無約定日に返す「出来高0・前日終値」の行が
書かれると通ってしまう。ここが縛るのは:

1. 判定の境界（成立 0日＝値付きなし・1〜19日＝売買が少ない・20日以上＝通常）と、出来高 NULL / 0 /
   すべて NULL（出来高を取得できない経路）/ 上場から日が浅い社の扱い
2. **基準日が今日ではなく DB の最新取引日であること**（#801: 写しが古いと全社が外れる）
3. `tradable_filters`・除外理由の内訳・スクリーニング・企業詳細の警告が同じ判定を使うこと
4. 全社ぶんを調べるのは1つのトランザクションにつき1回だけで、株価を確定した後は調べ直すこと（#1552）
"""
import os
import sys
from datetime import date, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("APP_SECRET_KEY", "test-secret-key")

from database import (  # noqa: E402
    LIQUIDITY_LOW, LIQUIDITY_LOW_MIN_DAYS, LIQUIDITY_NONE, LIQUIDITY_NORMAL, LIQUIDITY_WINDOW_BDAYS,
    LIQUIDITY_YOUNG, FinancialMetric, classify_liquidity, illiquid_price_codes, last_traded_date,
    non_tradable_breakdown, price_liquidity, tradable_filters,
)

W = LIQUIDITY_WINDOW_BDAYS


def weekdays_ending(end: date, n: int) -> list:
    """`end` 以前の平日 n 日（古い順・'YYYY-MM-DD'）。"""
    out, d = [], end
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d -= timedelta(days=1)
    return out[::-1]


def seed(db, make_price, ec, dates, *, volume=1000.0, close=1000.0):
    """dates の各日に1行。volume / close は値か、日付の位置 i を受ける関数。"""
    for i, d in enumerate(dates):
        v = volume(i) if callable(volume) else volume
        c = close(i) if callable(close) else close
        db.add(make_price(edinet_code=ec, trade_date=d, close=c, volume=v))


def classify(**kw):
    base = dict(n_traded=0, n_rows=W, n_volume=W, one_close=True, first_date="2020-01-01",
                window_start="2020-06-01")
    base.update(kw)
    return classify_liquidity(**base)


class TestClassifyLiquidity:
    def test_zero_traded_is_none(self):
        """出来高0の行が毎日あっても、成立は0日＝値付きなし（6695 の形）。"""
        assert classify(n_traded=0) == LIQUIDITY_NONE

    def test_no_rows_in_window_is_none(self):
        """窓に行が1本も無い（J-Quants は無約定日の行を書かない）も成立0日。"""
        assert classify(n_traded=0, n_rows=0, n_volume=0, one_close=False) == LIQUIDITY_NONE

    def test_boundary_low_and_normal(self):
        assert classify(n_traded=1) == LIQUIDITY_LOW
        assert classify(n_traded=LIQUIDITY_LOW_MIN_DAYS - 1) == LIQUIDITY_LOW
        assert classify(n_traded=LIQUIDITY_LOW_MIN_DAYS) == LIQUIDITY_NORMAL

    def test_young_listing_is_not_judged(self):
        """最初の取引日が窓の始まりより後なら、成立0日でも値付きなしにしない。"""
        assert classify(n_traded=0, first_date="2020-06-02") == LIQUIDITY_YOUNG

    def test_first_day_equal_to_window_start_is_judged(self):
        assert classify(n_traded=0, first_date="2020-06-01") == LIQUIDITY_NONE

    def test_all_null_volume_constant_close_is_none(self):
        """出来高を取得できない社は、窓の全営業日で終値が1種類なら値付きなし。"""
        assert classify(n_traded=0, n_volume=0, one_close=True) == LIQUIDITY_NONE

    def test_all_null_volume_moving_close_is_normal(self):
        assert classify(n_traded=0, n_volume=0, one_close=False) == LIQUIDITY_NORMAL

    def test_all_null_volume_with_gaps_is_not_none(self):
        """行が窓の全日に揃っていないと「続けて同じ」とは言えない。"""
        assert classify(n_traded=0, n_rows=W - 1, n_volume=0, one_close=True) == LIQUIDITY_NORMAL


class TestPriceLiquidity:
    def _window(self, end=date(2020, 9, 30)):
        return weekdays_ending(end, W)

    def test_statuses_from_db(self, db, make_price):
        dates = self._window()
        seed(db, make_price, "E_REF", dates)                                          # 毎日成立
        seed(db, make_price, "E_GHOST", dates, volume=0.0, close=150.0)               # 6695 の形
        seed(db, make_price, "E_NULL0", dates, volume=lambda i: None if i % 2 else 0.0)  # NULL と 0 の混在
        seed(db, make_price, "E_LOW", dates, volume=lambda i: 100.0 if i < 5 else 0.0)
        seed(db, make_price, "E_NOVOL", dates, volume=None, close=150.0)              # 出来高を取れない・終値一定
        seed(db, make_price, "E_NOVOL_MOVE", dates, volume=None, close=lambda i: 100.0 + i)
        # 途中の1日だけ動いて戻った社（最初と最後の終値だけを比べると見落とす）
        seed(db, make_price, "E_NOVOL_BACK", dates, volume=None, close=lambda i: 151.0 if i == 30 else 150.0)
        seed(db, make_price, "E_YOUNG", dates[-10:], volume=0.0)                      # 上場から10営業日
        db.add(make_price(edinet_code="E_ONE", trade_date="2020-03-02", close=150.0, volume=0.0))  # 窓より前の1行だけ
        db.commit()

        got = {ec: v["status"] for ec, v in price_liquidity(db).items()}
        assert got == {
            "E_REF": LIQUIDITY_NORMAL, "E_GHOST": LIQUIDITY_NONE, "E_NULL0": LIQUIDITY_NONE,
            "E_LOW": LIQUIDITY_LOW, "E_NOVOL": LIQUIDITY_NONE, "E_NOVOL_MOVE": LIQUIDITY_NORMAL,
            "E_NOVOL_BACK": LIQUIDITY_NORMAL,
            "E_YOUNG": LIQUIDITY_YOUNG, "E_ONE": LIQUIDITY_NONE,
        }
        assert illiquid_price_codes(db) == {"E_GHOST", "E_NULL0", "E_NOVOL", "E_ONE"}

    def test_basis_is_latest_db_date_not_today(self, db, make_price):
        """DB の最新取引日（2020-09-30）を基準にする。今日を基準にすると全社が成立0日になる（#801）。"""
        dates = self._window()
        seed(db, make_price, "E_REF", dates)
        db.commit()
        liq = price_liquidity(db)["E_REF"]
        assert liq["status"] == LIQUIDITY_NORMAL
        assert liq["asof"] == dates[-1] and liq["window_start"] == dates[0]
        assert liq["n_traded"] == W

    def test_short_history_judges_nothing(self, db, make_price):
        """DB の取引日が窓に満たなければ判定しない（材料が無い＝外さない）。"""
        seed(db, make_price, "E_GHOST", self._window()[-(W - 1):], volume=0.0)
        db.commit()
        assert price_liquidity(db) == {}
        assert illiquid_price_codes(db) == set()

    def test_filter_by_codes(self, db, make_price):
        dates = self._window()
        seed(db, make_price, "E_REF", dates)
        seed(db, make_price, "E_GHOST", dates, volume=0.0)
        db.commit()
        assert set(price_liquidity(db, ["E_GHOST"])) == {"E_GHOST"}


@pytest.fixture
def scans(monkeypatch):
    """全社ぶんの判定（会社を絞らない `price_liquidity`）が走るたびに1つ増えるリスト。"""
    import database
    real, seen = database.price_liquidity, []

    def counted(db, edinet_codes=None):
        if edinet_codes is None:
            seen.append(1)
        return real(db, edinet_codes)
    monkeypatch.setattr(database, "price_liquidity", counted)
    return seen


class TestScansOncePerTransaction:
    """全社ぶんを調べるのは1回が重い（正本で約1秒だった）ので、同じトランザクションの中では使い回す（#1552）。"""

    def _seed(self, db, make_price, make_company):
        dates = weekdays_ending(date(2020, 9, 30), W)
        seed(db, make_price, "E_REF", dates)
        seed(db, make_price, "E_GHOST", dates, volume=0.0, close=150.0)
        db.add(make_company(edinet_code="E_GONE", sec_code="1009", is_active=False))
        db.commit()

    def test_one_judgment_scans_once(self, db, make_price, make_company, scans):
        self._seed(db, make_price, make_company)
        why = non_tradable_breakdown(db)          # この中だけで2回呼ぶ
        tradable_filters(db)
        assert illiquid_price_codes(db) == {"E_GHOST"}
        assert why["delisted"] == {"E_GONE"} and len(scans) == 1

    def test_committed_prices_are_seen(self, db, make_price, make_company, scans):
        """株価を足して確定したら調べ直す。古い答えのままだと、買えない社が候補に残る（逆も同じ）。"""
        self._seed(db, make_price, make_company)
        assert illiquid_price_codes(db) == {"E_GHOST"}
        db.add(make_price(edinet_code="E_GHOST", trade_date="2020-10-01", close=151.0, volume=10.0))
        db.commit()
        assert illiquid_price_codes(db) == set() and len(scans) == 2

    def test_rollback_and_another_session_scan_again(self, db, make_price, make_company, scans):
        from sqlalchemy.orm import sessionmaker
        self._seed(db, make_price, make_company)
        illiquid_price_codes(db)
        db.rollback()
        assert illiquid_price_codes(db) == {"E_GHOST"} and len(scans) == 2
        with sessionmaker(bind=db.get_bind())() as other:
            assert illiquid_price_codes(other) == {"E_GHOST"} and len(scans) == 3

    def test_the_caller_cannot_change_the_kept_answer(self, db, make_price, make_company, scans):
        self._seed(db, make_price, make_company)
        illiquid_price_codes(db).add("E_REF")
        illiquid_price_codes(db).clear()
        assert illiquid_price_codes(db) == {"E_GHOST"} and len(scans) == 1


class TestLastTradedDate:
    def test_daily_first(self, db, make_price):
        db.add(make_price(edinet_code="E1", trade_date="2020-09-01", volume=10.0))
        db.add(make_price(edinet_code="E1", trade_date="2020-09-02", volume=0.0))
        db.commit()
        assert last_traded_date(db, "E1") == "2020-09-01"

    def test_falls_back_to_weekly(self, db, make_price, make_weekly):
        db.add(make_price(edinet_code="E1", trade_date="2020-09-02", volume=0.0))
        db.add(make_weekly(edinet_code="E1", trade_date="2017-06-30", volume_sum=100.0))
        db.add(make_weekly(edinet_code="E1", trade_date="2019-06-28", volume_sum=0.0))
        db.commit()
        assert last_traded_date(db, "E1") == "2017-06-26"   # その週の月曜

    def test_none_when_never_traded(self, db, make_price):
        db.add(make_price(edinet_code="E1", trade_date="2020-09-02", volume=0.0))
        db.commit()
        assert last_traded_date(db, "E1") is None


def _seed_recent(db, make_price):
    """今日で終わる窓（価格停止 #605 の判定に掛からないように）に、通常・値付きなし・少ないの3社。"""
    dates = weekdays_ending(date.today(), W)
    seed(db, make_price, "E90001", dates)
    seed(db, make_price, "E90002", dates, volume=0.0, close=150.0)
    seed(db, make_price, "E90003", dates, volume=lambda i: 100.0 if i < 3 else 0.0)


class TestTradableFiltersDropIlliquid:
    def test_ghost_is_dropped_low_is_kept(self, db, make_price, make_metric, make_company):
        _seed_recent(db, make_price)
        for ec, sec in (("E90001", "1001"), ("E90002", "1002"), ("E90003", "1003")):
            db.add(make_metric(edinet_code=ec, is_active=True))
            db.add(make_company(edinet_code=ec, sec_code=sec, is_active=True))
        db.commit()
        got = {ec for (ec,) in db.query(FinancialMetric.edinet_code).filter(*tradable_filters(db)).all()}
        assert got == {"E90001", "E90003"}

    def test_breakdown_labels_illiquid_separately(self, db, make_price, make_company):
        _seed_recent(db, make_price)
        for ec, sec in (("E90001", "1001"), ("E90002", "1002"), ("E90003", "1003")):
            db.add(make_company(edinet_code=ec, sec_code=sec, is_active=True))
        db.commit()
        why = non_tradable_breakdown(db)
        assert why == {"delisted": set(), "stale": set(), "illiquid": {"E90002"}, "pro_market": set(),
                       "unadjusted_split": set(), "foreign_currency": set()}


class TestTradableResultsCountsIlliquid:
    def test_excluded_has_illiquid_count(self, db, make_price, make_company):
        from plugins.macro_snapshots import tradable_results
        _seed_recent(db, make_price)
        for ec, sec in (("E90001", "1001"), ("E90002", "1002")):
            db.add(make_company(edinet_code=ec, sec_code=sec, is_active=True))
        db.commit()
        kept, excluded = tradable_results(db, [{"edinet_code": "E90001"}, {"edinet_code": "E90002"}])
        assert [k["edinet_code"] for k in kept] == ["E90001"]
        assert excluded == {"delisted": 0, "stale": 0, "illiquid": 1, "pro_market": 0,
                            "unadjusted_split": 0, "foreign_currency": 0, "fallback": False}


@pytest.fixture
def client(db):
    import api
    from fastapi.testclient import TestClient
    api.app.dependency_overrides[api.get_db] = lambda: db
    yield TestClient(api.app)
    api.app.dependency_overrides.clear()


class TestEndpoints:
    def test_company_page_warns_but_opens(self, db, client, make_price, make_metric):
        _seed_recent(db, make_price)
        db.add(make_metric(edinet_code="E90002", year=2026, period_end="2026-03-31"))
        db.add(make_metric(edinet_code="E90001", year=2026, period_end="2026-03-31"))
        db.commit()
        r = client.get("/api/financials/E90002")
        assert r.status_code == 200
        liq = r.json()["liquidity"]
        assert liq["status"] == LIQUIDITY_NONE and liq["window_bdays"] == W
        assert liq["last_traded_date"] is None
        assert client.get("/api/financials/E90001").json()["liquidity"] is None

    def test_saved_candidates_scan_once(self, db, client, make_price, make_company, scans):
        """朝の買い候補1枚の読み込みで、全社ぶんの判定は1回だけ（直す前は2回・#1552）。"""
        from database import replace_macro_enet_scores
        _seed_recent(db, make_price)
        for ec, sec in (("E90001", "1001"), ("E90002", "1002")):
            db.add(make_company(edinet_code=ec, sec_code=sec, is_active=True))
        db.commit()
        replace_macro_enet_scores(db, [{"edinet_code": ec, "mu": 0.1} for ec in ("E90001", "E90002")], "2026-07-29")
        got = client.get("/api/plugins/macro_enet/saved").json()
        assert [r["edinet_code"] for r in got["rows"]] == ["E90001"]
        assert got["untradable_excluded"]["illiquid"] == 1 and len(scans) == 1

    def test_company_page_low_liquidity_warns(self, db, client, make_price, make_metric):
        _seed_recent(db, make_price)
        db.add(make_metric(edinet_code="E90003", year=2026, period_end="2026-03-31"))
        db.commit()
        liq = client.get("/api/financials/E90003").json()["liquidity"]
        assert liq["status"] == LIQUIDITY_LOW and liq["n_traded"] == 3
        assert liq["last_traded_date"] is not None

    def test_screen_drops_illiquid_by_default(self, db, client, make_price, make_fin, make_metric):
        _seed_recent(db, make_price)
        for ec in ("E90001", "E90002"):
            db.add(make_fin(edinet_code=ec, year=2023))
            db.add(make_metric(edinet_code=ec, year=2023, is_active=True))
        db.commit()
        got = {r["edinet_code"] for r in client.post("/api/screen", json={}).json()["results"]}
        assert got == {"E90001"}
        got_all = {r["edinet_code"] for r in
                   client.post("/api/screen", json={"include_delisted": True}).json()["results"]}
        assert got_all == {"E90001", "E90002"}
