"""仮想運用（#1424・ADR-0085）。予測も株価もすべて作り物。"""
import os
import random
import re
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

os.environ.setdefault("APP_SECRET_KEY", "test-secret-key")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import prediction_snapshots
import virtual_portfolio as V
from scripts import oof_portfolio_replay as R

START = "2027-01"
ECS = [f"E{i:05d}" for i in range(60)]


def _weeks(first="2026-11-30", n=80):
    d = date.fromisoformat(first)
    return [(d + timedelta(weeks=i)).isoformat() for i in range(n)]


def _friday(week):
    return (date.fromisoformat(week) + timedelta(days=4)).isoformat()


def _snap(day, m6, m2=None, s2=None, s2_day=None):
    values, dates = {V.M6: m6, V.M2: m2 or m6}, {V.M6: day, V.M2: day}
    if s2 is not None:
        values[V.S2], dates[V.S2] = s2, s2_day or day
    return {"dates": dates, "values": values}


def _flat(codes, weeks, price=100.0):
    return {ec: [(w, _friday(w), price) for w in weeks] for ec in codes}


def _bench(weeks, growth=0.0):
    return {w: (_friday(w), 1000.0 * (1 + growth) ** i) for i, w in enumerate(weeks)}


def _group(rep, key):
    return next(g for g in rep["groups"] if g["key"] == key)


class TestSameRuleAsTheReplay:
    """過去のシミュレーションの道具と、保有・コストが同じになる（規則を 2 か所に書いた分の照合）。"""

    @pytest.mark.parametrize("legs", [V.LEGS, (V.M6,), (V.M2,)])
    @pytest.mark.parametrize("seed", [0, 1, 2])
    def test_holdings_and_costs_match(self, legs, seed):
        rng = random.Random(seed)
        months = V.path_months(0, "2028-07", START)
        snaps, buys, sell = {}, {leg: {} for leg in V.LEGS}, {}
        for ym in months:
            present = [ec for ec in ECS if rng.random() > 0.1]          # 途中で予測が消える社も作る
            vals = {leg: {ec: round(rng.gauss(0, 1), 1) for ec in present} for leg in V.LEGS}   # 丸めて同点を作る
            s2 = {ec: round(rng.gauss(0, 1), 1) for ec in present}
            snaps[ym] = _snap(f"{ym}-01", vals[V.M6], vals[V.M2], s2)
            for leg in V.LEGS:
                buys[leg].update({(ym, ec): v for ec, v in vals[leg].items()})
            sell.update({(ym, ec): v for ec, v in s2.items()})
        weeks = _weeks(n=100)
        plan = V.plan_path(months, snaps, V.Prices(_flat(ECS, weeks)), _bench(weeks), weeks, legs)
        old = R.replay_combined(months + ["2028-10"], {leg: buys[leg] for leg in legs}, sell,
                                lambda ec, a, b: (0.0, False), V.TOP_K, V.SELL_K, V.COST_BPS)
        assert [p["holdings"] for p in plan] == [r["holdings"] for r in old]
        assert [p["cost"] for p in plan] == pytest.approx([r["cost"] for r in old])

    def test_constants_match_the_replay_and_the_snapshots(self):
        assert (V.TOP_K, V.SELL_K, V.COST_BPS) == (R.DEFAULT_TOP_K, R.DEFAULT_SELL_K, R.DEFAULT_COST_BPS)
        assert V.tie_order("2027-01", "E1") == R.tie_order("2027-01", "E1")
        assert V.S2 == prediction_snapshots.S2_SOURCE
        assert set(V.LEGS) <= set(prediction_snapshots.MU_SOURCES)


class TestReviewWindow:
    """実際の売買を見直す時期（朝の画面の 1 行目・#1539 / ADR-0091）。"""

    @pytest.mark.parametrize("today, is_open, start, end", [
        ("2027-01-15", False, "2027-02-26", "2027-03-04"),    # 見直しの無い月の平日
        ("2027-02-25", False, "2027-02-26", "2027-03-04"),    # 最終営業日の前の日
        ("2027-02-26", True,  "2027-02-26", "2027-03-04"),    # 最終営業日（2/28 は日曜なので金曜）
        ("2027-02-28", True,  "2027-02-26", "2027-03-04"),    # 期間の中の土日
        ("2027-03-04", True,  "2027-02-26", "2027-03-04"),    # 5 営業日目
        ("2027-03-05", False, "2027-05-31", "2027-06-04"),    # 6 営業日目からは、次の時期を出す
        ("2026-12-04", True,  "2026-11-30", "2026-12-04"),    # 月末が平日。月をまたぐ
        ("2026-12-23", False, "2027-02-26", "2027-03-04"),    # 年をまたいで次を探す
        ("2028-02-29", True,  "2028-02-29", "2028-03-06"),    # うるう年
    ])
    def test_opens_on_the_last_business_day_for_five_business_days(self, today, is_open, start, end):
        assert V.review_window(date.fromisoformat(today)) == {
            "open": is_open, "start": date.fromisoformat(start), "end": date.fromisoformat(end)}

    def test_the_months_are_one_rebalance_apart(self):
        """仮想運用の入れ替えの間隔（3 か月）と、実際の見直しの間隔が食い違わない。"""
        ms = V.REVIEW_CALENDAR_MONTHS
        assert all((b - a) % 12 == V.REBALANCE_MONTHS for a, b in zip(ms, ms[1:] + ms[:1]))

    @pytest.mark.parametrize("path", ["docs/VISION.md", "CONTEXT.md", "templates/analysis.html", "templates/guide.html"])
    def test_the_documents_state_the_same_period(self, path):
        """決まりは文書と画面にも書いてある。定数だけ・文だけを変えると、画面の 1 行目と説明が食い違う。"""
        text = (Path(__file__).resolve().parent.parent / path).read_text(encoding="utf-8")
        months = "・".join(map(str, V.REVIEW_CALENDAR_MONTHS))
        assert f"{months} 月の最終営業日から {V.REVIEW_BDAYS} 営業日" in text
        assert not re.search(r"\d+・\d+・\d+・\d+ 月の末", text), "期間の長さが分からない古い書き方"


class TestWhichPathIsClosestToTheRealReview:
    """実際の見直しに時期がいちばん近い本（内訳の説明に書いた月・#1612）。"""

    @staticmethod
    def _closest(copied_on):
        """2027〜2031 年の見直しごとに、売買した日がいちばん近い本と、その差（日）・次に近い本との差（日）。"""
        weeks = _weeks("2026-12-28", n=290)
        prices, bench = V.Prices(_flat(ECS[:V.TOP_K], weeks)), _bench(weeks)
        scores = {ec: 1.0 for ec in ECS[:V.TOP_K]}
        days = {}
        for path in range(V.N_PATHS):
            months = V.path_months(path, "2032-03")
            snaps = {ym: _snap(f"{ym}-{copied_on:02d}", scores) for ym in months}
            days[path] = [date.fromisoformat(r["day"]) for r in V.plan_path(months, snaps, prices, bench, weeks, V.LEGS)]
        out, w = [], V.review_window(date(2027, 1, 4))
        while w["start"].year < 2032:
            gap = {p: min(max((w["start"] - d).days, (d - w["end"]).days, 0) for d in ds) for p, ds in days.items()}
            near = sorted(gap, key=gap.get)
            out.append((near[0], gap[near[0]], gap[near[1]]))
            w = V.review_window(w["end"] + timedelta(days=1))
        return out

    @pytest.mark.parametrize("copied_on", [1, 4])       # 写しは月初の夜。遅れて数日後になることもある
    def test_the_same_path_is_closest_every_time(self, copied_on):
        rows = self._closest(copied_on)
        assert len(rows) == 20                          # 5 年 × 年 4 回
        assert {r[0] for r in rows} == {2}
        assert max(r[1] for r in rows) <= 7             # 見直しの期間から 1 週間以内に売買している
        assert min(r[2] for r in rows) >= 14            # ほかの本は 2 週間以上離れている

    @pytest.mark.parametrize("path", ["templates/analysis.html", "templates/guide.html"])
    def test_the_screens_name_that_path(self, path):
        text = (Path(__file__).resolve().parent.parent / path).read_text(encoding="utf-8")
        y, m = V.add_months(V.START_MONTH, self._closest(1)[0][0]).split("-")
        assert f"実際の見直しの時期にいちばん近いのは、{int(y)} 年 {int(m)} 月に始めた本" in text


class TestNoLookAhead:
    def test_buys_at_the_first_week_end_after_the_copy(self):
        weeks = _weeks()
        months = ["2027-01"]
        for day, want in [("2027-01-01", "2027-01-08"),     # 金曜の夜に写した → 次の週末
                          ("2027-01-04", "2027-01-08")]:    # 月曜の夜に写した → その週末
            plan = V.plan_path(months, {"2027-01": _snap(day, {ec: 1.0 for ec in ECS})},
                               V.Prices(_flat(ECS, weeks)), _bench(weeks), weeks, V.LEGS)
            assert plan[0]["day"] == want

    def test_a_company_without_a_recent_price_is_skipped_even_if_it_trades_later(self):
        weeks = _weeks()
        prices = _flat(ECS, weeks)
        top = ECS[0]
        prices[top] = [r for r in prices[top] if not "2026-12-10" < r[1] < "2027-01-10"]
        scores = {ec: -float(i) for i, ec in enumerate(ECS)}
        plan = V.plan_path(["2027-01"], {"2027-01": _snap("2027-01-04", scores)}, V.Prices(prices),
                           _bench(weeks), weeks, (V.M6,))
        assert plan[0]["holdings"] == ECS[1:11]

    def test_the_running_week_is_not_used(self):
        bench = _bench(_weeks())
        assert V.complete_weeks(bench, "2027-01-15")[-1] == "2027-01-04"     # 金曜はまだその週が終わっていない
        assert V.complete_weeks(bench, "2027-01-16")[-1] == "2027-01-11"     # 土曜に数える


class TestValues:
    def _rep(self, today, *, growth=0.01, bench_growth=0.0, months=("2027-01", "2027-02", "2027-03", "2027-04")):
        weeks = _weeks()
        scores = {ec: -float(i) for i, ec in enumerate(ECS)}
        s2 = {ec: float(i) for i, ec in enumerate(ECS)}
        prices = {ec: [(w, _friday(w), 100.0 * (1 + growth) ** i) for i, w in enumerate(weeks)] for ec in ECS}
        snaps = {m: _snap(f"{m}-01", scores, s2=s2) for m in months if f"{m}-01" <= today}
        return V.simulate(snaps, prices, _bench(weeks, bench_growth), today, START)

    def test_one_path_by_hand(self):
        rep = self._rep("2027-01-30")                # 売買 1/8 → 1/15・1/22・1/29 の 3 週
        p = _group(rep, V.M6)["paths"][0]
        assert (p["start"], p["asof"], p["n_weeks"]) == ("2027-01-08", "2027-01-29", 3)
        assert p["total_return"] == pytest.approx((1 - 0.001) * 1.01 ** 3 - 1)      # 最初の買いのコスト 10bp
        assert p["bench_return"] == 0.0 and p["excess"] == pytest.approx(p["total_return"])

    def test_rebalancing_sells_the_two_lowest_and_charges_both_sides(self):
        rep = self._rep("2027-04-24")
        p = _group(rep, V.M6)["paths"][0]
        assert p["n_rebalances"] == 2
        assert p["holdings"] == ECS[2:12]            # 売りのキーが低い 2 社を売り、次の 2 社を買う
        # 4/1 は木曜 → 4/2 に入れ替え。10bp × (売 2 + 買 2) / 10 社
        n = p["n_weeks"]
        assert p["total_return"] == pytest.approx((1 - 0.001) * (1 - 0.0004) * 1.01 ** n - 1)

    def test_blend_is_the_mean_of_the_running_paths(self):
        a = {"w1": 1.0, "w2": 1.1, "w3": 1.21}
        b = {"w2": 1.0, "w3": 0.9}
        got = V.blend([a, b, {}], ["w0", "w1", "w2", "w3"])
        assert got == pytest.approx({"w1": 1.0, "w2": 1.1, "w3": 1.1 * (1 + (0.1 - 0.1) / 2)})

    def test_groups_hold_the_union_or_one_model(self):
        weeks = _weeks()
        m6 = {ec: -float(i) for i, ec in enumerate(ECS)}
        m2 = {ec: -abs(float(i) - 14) for i, ec in enumerate(ECS)}
        rep = V.simulate({"2027-01": _snap("2027-01-04", m6, m2, s2=m6)}, _flat(ECS, weeks), _bench(weeks),
                         "2027-01-30", START)
        size = {g["key"]: len(g["paths"][0]["holdings"]) for g in rep["groups"]}
        assert size[V.M6] == size[V.M2] == 10 and 10 < size[V.COMBINED] < 20

    def test_a_delisted_company_keeps_its_last_price(self):
        weeks = _weeks()
        prices = _flat(ECS, weeks)
        gone = ECS[0]
        prices[gone] = [(w, d, 150.0 if d >= "2027-01-15" else 100.0) for w, d, _c in prices[gone] if d <= "2027-01-15"]
        snaps = {"2027-01": _snap("2027-01-04", {ec: -float(i) for i, ec in enumerate(ECS)})}
        rep = V.simulate(snaps, prices, _bench(weeks), "2027-02-27", START)
        p = _group(rep, V.M6)["paths"][0]
        assert p["asof"] == "2027-02-26" and p["total_return"] == pytest.approx(0.999 * 1.05 - 1)


class TestStatesAndProblems:
    def test_before_the_first_copy_there_is_no_result(self):
        rep = V.simulate({}, {}, _bench(_weeks()), "2026-12-12", START)
        assert rep["started"] is False and rep["problems"] == [] and rep["asof"] is None
        assert all(g["summary"]["total_return"] is None for g in rep["groups"])

    def test_copied_but_not_bought_yet(self):
        weeks = _weeks()
        rep = V.simulate({"2027-01": _snap("2027-01-01", {ec: 1.0 for ec in ECS})}, _flat(ECS, weeks),
                         _bench(weeks), "2027-01-05", START)
        p = _group(rep, V.COMBINED)["paths"][0]
        assert rep["started"] is False and p["pending"] is True and len(p["holdings"]) == 10

    def test_a_missed_month_keeps_the_holdings_and_is_reported(self):
        weeks = _weeks()
        snaps = {"2027-01": _snap("2027-01-04", {ec: -float(i) for i, ec in enumerate(ECS)})}
        rep = V.simulate(snaps, _flat(ECS, weeks), _bench(weeks), "2027-05-15", START)
        p = _group(rep, V.M6)["paths"][0]
        assert p["holdings"] == ECS[:10] and p["asof"] == "2027-05-14"
        assert any("2027-04" in t and "入れ替えをしなかった" in t for t in rep["problems"])

    @pytest.mark.parametrize("s2,s2_day", [(None, None), ({ec: 1.0 for ec in ECS}, None),
                                           ({ec: float(i) for i, ec in enumerate(ECS)}, "2027-01-09")])
    def test_sell_order_falls_back_to_m6(self, s2, s2_day):
        m6 = {ec: -float(i) for i, ec in enumerate(ECS)}
        keys, fallback = V.sell_keys(_snap("2027-01-04", m6, s2=s2, s2_day=s2_day), "2027-01-04")
        assert fallback is True and keys == m6

    def test_the_fallback_is_reported_only_when_something_was_sold(self):
        weeks = _weeks()
        snaps = {m: _snap(f"{m}-04", {ec: -float(i) for i, ec in enumerate(ECS)}) for m in ("2027-01", "2027-04")}
        prices, bench = _flat(ECS, weeks), _bench(weeks)
        first = V.simulate(snaps, prices, bench, "2027-01-30", START)["problems"]
        later = V.simulate(snaps, prices, bench, "2027-04-30", START)["problems"]
        assert not any("M-6 の予測で売る社" in t for t in first)
        assert any("M-6 の予測で売る社" in t and "2027-04" in t and "2027-01" not in t for t in later)

    def test_an_unadjusted_split_is_reported(self):
        weeks = _weeks()
        prices = _flat(ECS, weeks)
        prices[ECS[3]] = [(w, d, 1300.0 if d >= "2027-01-20" else 100.0) for w, d, _c in prices[ECS[3]]]
        snaps = {"2027-01": _snap("2027-01-04", {ec: -float(i) for i, ec in enumerate(ECS)})}
        rep = V.simulate(snaps, prices, _bench(weeks), "2027-01-30", START)
        assert any(ECS[3] in t and "分割" in t for t in rep["problems"])


class TestJudge:
    def _y(self, *excess, last_complete=True):
        return [{"excess": x, "complete": last_complete or i < len(excess) - 1} for i, x in enumerate(excess)]

    def test_nothing_is_judged_before_a_full_year(self):
        assert V.judge(self._y(-0.2, last_complete=False), -0.1) == {
            "n_complete_years": 0, "beating": None, "review": False, "stop": False}

    def test_two_losing_years_in_a_row_ask_for_a_review(self):
        assert V.judge(self._y(-0.1), None)["review"] is False
        assert V.judge(self._y(0.1, -0.1, -0.1), None)["review"] is True
        assert V.judge(self._y(-0.1, 0.1), None) == {"n_complete_years": 2, "beating": True, "review": False,
                                                    "stop": False}

    def test_stop_line(self):
        assert V.judge([], -0.30)["stop"] is False and V.judge([], -0.301)["stop"] is True

    def test_years_are_cut_every_52_weeks(self):
        weeks = _weeks(n=70)
        values = {w: 1.01 ** i for i, w in enumerate(weeks)}
        ys = V.yearly(values, _bench(weeks, 0.005))
        assert [y["complete"] for y in ys] == [True, False]
        assert ys[0]["ret"] == pytest.approx(1.01 ** 52 - 1) and ys[0]["bench_ret"] == pytest.approx(1.005 ** 52 - 1)
        assert ys[1]["ret"] == pytest.approx(1.01 ** 17 - 1)
        assert [y["complete"] for y in V.yearly({w: 1.0 for w in weeks[:53]}, _bench(weeks))] == [True]

    def test_months_multiply_back_to_the_total(self):
        weeks = _weeks(n=30)
        values = {w: 1.0 + 0.01 * (i % 5) + 0.02 * i for i, w in enumerate(weeks)}
        total = 1.0
        for m in V.monthly(values, _bench(weeks)):
            total *= 1 + m["ret"]
        assert total == pytest.approx(values[weeks[-1]] / values[weeks[0]])


def test_start_month_is_after_the_distorted_copies():
    """2026-10〜12 の写しは株式分割で歪んでいる（#1336・#1360）。始まりを過去へ動かさない。"""
    assert V.START_MONTH == "2027-01"


# ── DB・API ──────────────────────────────────────────────────────────────────

def _fill(db, *, months=("2027-01",), weeks=None):
    """作り物の写し・株価・TOPIX を in-memory の DB へ入れる。"""
    from database import Company, MacroData, PredictionSnapshot, StockPriceWeekly
    weeks = weeks or _weeks("2026-12-14", 12)
    for i, ec in enumerate(ECS):
        db.add(Company(edinet_code=ec, sec_code=f"{1000 + i}", name=f"会社{i}"))
        db.add_all(StockPriceWeekly(edinet_code=ec, week_start=w, trade_date=_friday(w), close_last=100.0 + j)
                   for j, w in enumerate(weeks))
    for w in weeks:
        db.add(MacroData(series_code="TOPIX", trade_date=_friday(w), close=1000.0))
    # 2026 年の写しは、上位に別の社を置いておく（使われたら保有が変わる）
    for ym, sign in [("2026-12", 1.0), *((m, -1.0) for m in months)]:
        for src in (V.M6, V.M2, V.S2):
            db.add_all(PredictionSnapshot(snapshot_date=f"{ym}-04", source=src, edinet_code=ec, mu=sign * i)
                       for i, ec in enumerate(ECS))
    db.commit()


class TestReport:
    def test_reads_only_the_copies_from_the_start_month(self, db):
        _fill(db)
        assert set(V.load_snapshots(db)) == {"2027-01"}
        rep = V.report(db, date(2027, 2, 6))
        p = _group(rep, V.COMBINED)["paths"][0]
        assert [h["sec_code"] for h in p["holdings"]] == [str(1000 + i) for i in range(10)]
        assert p["holdings"][0]["legs"] == ["M-6", "M-2"] and p["holdings"][0]["name"] == "会社0"
        assert rep["started"] and rep["asof"] == "2027-02-05" and p["total_return"] > 0

    def test_before_the_start(self, db):
        _fill(db, months=())
        rep = V.report(db, date(2026, 12, 12))
        assert rep["available"] is True and rep["started"] is False and rep["problems"] == []

    def test_an_empty_database_does_not_fail(self, db):
        assert V.report(db, date(2027, 2, 6))["started"] is False

    def test_every_holding_has_its_prices_loaded(self, db):
        """保有は株価を読んだ社からしか選ばれない（読む社を絞っても成績が変わらない）。"""
        _fill(db)
        snaps = V.load_snapshots(db)
        codes = V.candidate_codes(snaps)
        rep = V.report(db, date(2027, 2, 6))
        assert {h["edinet_code"] for p in _group(rep, V.COMBINED)["paths"] for h in p["holdings"]} <= codes
        assert V.N_CANDIDATES >= 20 * V.TOP_K


class TestEndpoint:
    @pytest.fixture(autouse=True)
    def _local(self, db, monkeypatch):
        import api
        import database
        monkeypatch.setattr(api, "RENDER_LIGHT_MODE", False)
        monkeypatch.setattr(database, "DB_TARGET", "local")
        api.app.dependency_overrides[api.get_db] = lambda: db
        yield
        api.app.dependency_overrides.clear()

    def _get(self):
        import api
        from fastapi.testclient import TestClient
        r = TestClient(api.app).get("/api/portfolio/virtual")
        assert r.status_code == 200, r.text
        return r.json()

    def test_returns_the_three_groups_and_the_rule(self, db):
        _fill(db, months=())
        d = self._get()
        assert [g["key"] for g in d["groups"]] == ["combined", "macro_enet", "macro_gbdt"]
        assert d["available"] is True and d["rule"]["top_k"] == V.TOP_K

    def test_the_read_only_environment_gives_the_reason_instead_of_numbers(self, db, monkeypatch):
        import api
        _fill(db)
        monkeypatch.setattr(api, "RENDER_LIGHT_MODE", True)
        d = self._get()
        assert d["available"] is False and "写し" in d["reason"] and "groups" not in d


# ── 画面の配線 ────────────────────────────────────────────────────────────────

class TestScreen:
    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def _read(self, *parts):
        with open(os.path.join(self.ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def test_every_element_the_script_reads_exists_in_the_tab(self):
        import re
        html, js = self._read("templates", "analysis.html"), self._read("static", "js", "analysis.js")
        tab = html[html.index('<div id="tab-virtual_portfolio"'):html.index("<!-- /tab-virtual_portfolio -->")]
        block = js[js.index("// ── 仮想運用"):js.index("// ── モデル比較（OOF")]
        ids = set(re.findall(r"getElementById\('([\w-]+)'\)", block))
        assert len(ids) >= 9 and not [i for i in ids if f'id="{i}"' not in tab]
        assert "/api/portfolio/virtual" in block
        show_tab = js[js.index("function showTab("):js.index("// ── 保存済みの結果")]
        assert "loadVirtualPortfolioOnce()" in show_tab

    def test_the_script_reads_only_keys_the_report_returns(self, db):
        """JS が読むキーをサーバーが返していること（名前が食い違うと、画面は「-」を出すだけで気づけない）。"""
        _fill(db)
        rep = V.report(db, date(2027, 2, 6))
        g = _group(rep, V.COMBINED)
        assert {"total_return", "bench_return", "excess", "max_drawdown", "bench_max_drawdown", "start", "asof",
                "n_weeks"} <= set(g["summary"])
        assert {"first_month", "n_rebalances", "excess", "n_holdings", "holdings", "last_decided",
                "pending"} <= set(g["paths"][0])
        assert {"beating", "review", "stop"} <= set(g["judge"]) and {"complete", "excess", "from", "to"} <= set(g["years"][0])
        assert {"month", "ret", "bench_ret", "excess"} <= set(g["months"][0])
