"""画面に出る文が、事実と食い違わない（#1544）。

どれも、間違っていても画面は壊れない。ホームは前日の更新を翌朝も「本日」と言い、凡例は青い数字を「緑」と呼び、
止まったバッチは「784時間」と出ていた。

- 「N日前」は日本時間の日付の差（24 時間刻みではない）
- 色の名前は、その文字に付いている色と同じ
- 経過と閾値の時間数は、1 日を超えたら日数で書く（書き方は `common.js` の `fmtHours` 1 つ）
- `/company/<証券コード>` で開いても、その会社の画面へ着く
- バックテスト結果を低い順に並べても、値の無い社が「最も下がった社」に見えない
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import api
from routers import market
from tests import page_js

ROOT = Path(__file__).resolve().parent.parent
UTC = timezone.utc
client = TestClient(api.app)


def _read(*parts: str) -> str:
    return ROOT.joinpath(*parts).read_text(encoding="utf-8")


# ── 本日／N日前 ───────────────────────────────────────────────────────────

class TestDaysSince:
    # DB の時刻は UTC の naive（`database.SESSION_FIXES`）。画面に出るのは日本時間
    @pytest.mark.parametrize("updated, now, days", [
        (datetime(2026, 12, 22, 8, 33), datetime(2026, 12, 22, 21, 30, tzinfo=UTC), 1),     # 前日 17:33 → 翌朝 06:30
        (datetime(2026, 12, 22, 21, 30), datetime(2026, 12, 23, 8, 33, tzinfo=UTC), 0),     # 06:30 → 同じ日の 17:33
        (datetime(2026, 12, 22, 14, 59), datetime(2026, 12, 22, 15, 1, tzinfo=UTC), 1),     # 23:59 → 日が変わった 00:01
        (datetime(2026, 12, 22, 8, 33, tzinfo=UTC), datetime(2026, 12, 25, 1, 0, tzinfo=UTC), 3),
        (None, datetime(2026, 12, 23, tzinfo=UTC), None),
    ])
    def test_it_counts_japanese_calendar_days(self, updated, now, days):
        assert market._days_since(updated, now) == days

    def test_the_home_page_gets_that_number(self, db, make_fin, monkeypatch):
        db.add(make_fin(edinet_code="E00001", year=2026,
                        updated_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(days=5)))
        db.commit()
        monkeypatch.setitem(api.app.dependency_overrides, api.get_db, lambda: db)
        body = client.get("/api/stats").json()
        assert body["days_since_update"] == 5 and body["freshness"] == "ok"


# ── 色の名前 ─────────────────────────────────────────────────────────────

class TestColourWords:
    """`.gap-positive` は青、`.gap-negative` は赤（騰落色・DESIGN.md）。"""
    PAGES = sorted(p.name for p in (ROOT / "templates").glob("*.html"))

    def test_a_legend_names_the_colour_it_shows(self):
        seen = []
        for page in self.PAGES:
            for sign, word in re.findall(r'<span class="gap-(positive|negative)">[^<]*（(.)）</span>', _read("templates", page)):
                seen.append(sign)
                assert word == {"positive": "青", "negative": "赤"}[sign], f"{page}: {sign} を「{word}」と呼んでいる"
        assert {"positive", "negative"} <= set(seen), "凡例を拾えない（検出の正規表現が実体とずれた）"

    def test_the_colours_are_still_blue_and_red(self):
        """色を変えたら、上の文も直す。"""
        css = _read("templates", "analysis.html")
        assert re.search(r"\.gap-positive\{[^}]*var\(--val-up-text\)", css)
        assert re.search(r"\.gap-negative\{[^}]*var\(--val-down-text\)", css)

    def test_the_guide_uses_the_same_words(self):
        assert re.search(r"割安（青）.*割高（赤）", _read("templates", "guide.html"))


# ── 経過の時間数 ───────────────────────────────────────────────────────────

class TestElapsedHours:
    WANT = {"0.4": "0時間", "3.6": "4時間", "23.4": "23時間", "23.6": "1日", "24": "1日", "31": "1日7時間",
            "47.6": "2日", "784": "32日16時間", "null": "—", "undefined": "—"}

    def test_a_long_wait_is_given_in_days(self):
        got = page_js.run(page_js.source("common.js", "fmtHours")
                          + f"\nconsole.log(JSON.stringify([{', '.join(self.WANT)}].map(fmtHours)));")
        assert got == list(self.WANT.values())

    @pytest.mark.parametrize("file", ["common.js", "morning.js", "batches.js"])
    def test_every_screen_uses_the_same_wording(self, file):
        lines = [x for x in _read("static", "js", file).splitlines() if re.search(r"\b(?:age_h|stale_h)\b", x)]
        assert any("fmtHours(" in x for x in lines), f"{file}: 経過の時間数を出していない"
        assert not [x for x in lines if "時間" in x], f"{file}: 時間数をそのまま書いている"


# ── /company/<証券コード> ──────────────────────────────────────────────────

class TestOpeningACompanyFromTheAddress:
    ITEMS = [{"edinet_code": "E00001", "sec_code": "9A01"}, {"edinet_code": "E00002", "sec_code": "9A0B"}]

    def _open(self, code: str, search: str = "", fail: str | None = None) -> dict:
        """`openFromUrl` を、通信と画面だけ差し替えて動かす。"""
        return page_js.run("\n".join([
            page_js.source("company.js", "SEC_CODE_RE", "showEmpty", "showNoCompany", "openFromUrl"),
            f"""
const out = {{asked: [], moved: [], loaded: [], text: {{}}}};
const location = {{search: {json.dumps(search)}, replace: u => out.moved.push(u)}};
const document = {{getElementById: () => ({{style: {{}}, querySelector: s => ({{set textContent(v) {{ out.text[s] = v; }}}})}})}};
const loadCompany = c => out.loaded.push(c);
const apiFetch = async path => {{
  out.asked.push(path);
  if ({json.dumps(fail)}) throw new Error({json.dumps(fail)});
  return {{items: {json.dumps(self.ITEMS)}}};
}};
openFromUrl({json.dumps(code)}).then(() => console.log(JSON.stringify(out)));
"""]))

    def test_an_edinet_code_opens_as_before(self):
        got = self._open("E00001")
        assert got["loaded"] == ["E00001"] and not got["asked"] and not got["moved"]

    @pytest.mark.parametrize("typed", ["9A0B", "9a0b", " 9A0B "])
    def test_a_securities_code_goes_to_its_company(self, typed):
        """検索は部分一致なので、証券コードがちょうど同じ社だけを開く。開いていたタブ（?tab=）も運ぶ。"""
        got = self._open(typed, search="?tab=bs")
        assert got["asked"] == ["/api/companies?limit=20&q=9A0B"]
        assert got["moved"] == ["/company/E00002?tab=bs"] and not got["loaded"]

    def test_an_unknown_code_points_to_the_search_box(self):
        got = self._open("9999")
        assert not got["moved"] and not got["loaded"]
        assert got["text"][".big"] == "会社が見つかりません"
        assert "検索欄" in got["text"]["div:last-child"] and "9999" in got["text"]["div:last-child"]

    def test_a_failed_lookup_is_not_called_not_found(self):
        got = self._open("9A0B", fail="サーバー再起動中")
        assert got["text"] == {".big": "読み込みに失敗しました", "div:last-child": "サーバー再起動中"}

    def test_the_api_does_not_show_a_column_name(self, db, monkeypatch):
        monkeypatch.setitem(api.app.dependency_overrides, api.get_db, lambda: db)
        r = client.get("/api/financials/XYZ")
        assert r.status_code == 400 and "EDINET コード" in r.json()["detail"]
        for file in ("market.py", "collect.py"):
            assert "の形式が不正です" not in _read("routers", file), file


# ── バックテスト結果の並べ替え ────────────────────────────────────────────────

class TestBacktestSort:
    """リターンの見出しを押すたびに 高い順 → 低い順 → 元の順位。値の無い社はいつも末尾。"""

    def test_each_press_reorders_the_table_and_the_arrow(self):
        rows = [{"rank": i, "edinet_code": "", "company_name": "", "industry": "", "score": 0, "return_pct": v}
                for i, v in enumerate([5.0, None, -3.0, 0.0, None, 12.5], start=1)]
        got = page_js.run("\n".join([
            page_js.source("analysis.js", "sortBtRows", "_renderBtTable", "btSort"),
            f"""
const btResults = {json.dumps(rows)};
let btSortAsc = null;
const esc = v => v;
const th = {{sort: null, setAttribute(_, v) {{ this.sort = v; }}, removeAttribute() {{ this.sort = null; }}}};
const arrow = {{textContent: ''}}, tbody = {{innerHTML: ''}};
const document = {{getElementById: id => id === 'bt-tbody' ? tbody : {{parentElement: th, querySelector: () => arrow}}}};
const seen = () => ({{ranks: [...tbody.innerHTML.matchAll(/<tr>\\s*<td>(\\d+)/g)].map(m => Number(m[1])),
                      arrow: arrow.textContent, sort: th.sort}});
_renderBtTable();
const out = [seen()];
for (let i = 0; i < 3; i++) {{ btSort(); out.push(seen()); }}
console.log(JSON.stringify(out));
"""]))
        assert got == [
            {"ranks": [1, 2, 3, 4, 5, 6], "arrow": "↕", "sort": None},
            {"ranks": [6, 1, 4, 3, 2, 5], "arrow": "▼", "sort": "descending"},
            {"ranks": [3, 4, 1, 6, 2, 5], "arrow": "▲", "sort": "ascending"},
            {"ranks": [1, 2, 3, 4, 5, 6], "arrow": "↕", "sort": None},
        ]

    def test_a_new_run_starts_from_the_ranking(self):
        """前の結果で選んだ並びが残ると、新しい結果が順位順でないことに気づけない。"""
        run = page_js.source("analysis.js", "runBacktest")
        assert run.index("btResults = d.results;") < run.index("btSortAsc = null;") < run.index("_renderBtTable();")
