"""スクリーニングの画面（収集画面の 4 つ目のタブ）の約束（#1542）。

以前はサーバーが時価総額の大きい 500 社で切り、画面はその中だけを並べ替えていた。PER の低い順の本当の上位 10 社の
うち 9 社が消えていたのに、画面には「500社」と出るだけだった。切っても並べ替えを誤っても画面は壊れず、
**失敗として現れない**ので、ここで縛る。

サーバーの側（全社を返す・外す社・売上成長率の扱い）は `tests/test_api.py` と `tests/test_short_period.py`、
URL に残す状態は `tests/test_url_state.py`。
"""
from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import api  # noqa: F401  （先に読む。routers.market を単独で読むと循環になる）
from routers import market

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static" / "js" / "collection.js").read_text(encoding="utf-8")
HTML = (ROOT / "templates" / "collection.html").read_text(encoding="utf-8")
CSS = re.search(r"<style[^>]*>(.*?)</style>", HTML, flags=re.S).group(1)
TAB = HTML[HTML.index('<div id="tab-screen"'):HTML.index("<!-- 実行前の確認")]


def _source(name: str) -> str:
    """collection.js から、関数か定数を 1 つ分だけ切り出す。"""
    m = (re.search(rf"^(?:async )?function {name}\(.*?^\}}", JS, flags=re.S | re.M)
         or re.search(rf"^const {name} = .*?;", JS, flags=re.S | re.M))
    assert m, f"collection.js に {name} が無い"
    return m.group(0)


SORT_COLUMNS = re.findall(r"^\s*(\w+):\s*\{name:", _source("SCREEN_SORTS"), flags=re.M)


# ── 並べ替えと件数の文（関数を実際に動かす）─────────────────────────────────

def _rows(n: int = 600) -> list[dict]:
    """サーバーの並び（時価総額の大きい順）のつもりの合成データ。値なし・同じ値・負の値を混ぜる。"""
    rng = random.Random(1542)
    spans = {"per": (1, 60), "pbr": (0, 8), "roe": (-30, 40), "op_margin": (-20, 40),
             "equity_ratio": (5, 95), "div_yield": (0, 8), "cf_ratio": (-10, 30)}
    return [{"edinet_code": f"E{i:05d}",
             **{c: None if rng.random() < 0.2 else round(rng.uniform(lo, hi), 1) for c, (lo, hi) in spans.items()}}
            for i in range(n)]


def _harness(rows: list[dict]) -> str:
    """画面の関数をそのまま写し、答えを JSON で書き出す JavaScript。"""
    parts = [_source(n) for n in ("SCREEN_ROWS_MAX", "SCREEN_SORTS", "calcScore", "sortScreenRows",
                                  "nextScreenSort", "screenSummary")]
    return "\n".join(parts) + f"""
const rows = {json.dumps(rows)};
const codes = list => list.map(r => r.edinet_code);
const press = cols => cols.reduce((seen, c) => [...seen, nextScreenSort(seen.length ? seen[seen.length-1] : null, c)], []);
const out = {{sorted: {{}}, scores: rows.map(calcScore), unsorted: codes(sortScreenRows(rows, null)), max: SCREEN_ROWS_MAX}};
for (const col of Object.keys(SCREEN_SORTS))
  for (const asc of [true, false]) out.sorted[col + (asc ? ':asc' : ':desc')] = codes(sortScreenRows(rows, {{col, asc}}));
out.after = codes(rows);
out.press = {{per: press(['per','per','per','per']), roe: press(['roe','roe','roe']), change: press(['per','roe'])}};
out.text = {{none: screenSummary(0, null), few: screenSummary(37, {{col:'per', asc:true}}),
            edge: screenSummary(SCREEN_ROWS_MAX, null), cut: screenSummary(2404, {{col:'roe', asc:false}})}};
console.log(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def ran() -> tuple[list[dict], dict]:
    node = shutil.which("node")
    if node is None:
        # 飛ばしたまま緑にすると、並べ替えを誰も確かめていないことに気づけない
        assert not os.environ.get("CI"), "CI の機械に node が無い（並べ替えの答えを確かめられない）"
        pytest.skip("この PC に node が無い（CI で動かす）")
    rows = _rows()
    done = subprocess.run([node, "-"], input=_harness(rows), capture_output=True, encoding="utf-8", timeout=30)
    assert done.returncode == 0, done.stderr
    return rows, json.loads(done.stdout)


class TestSorting:
    @pytest.mark.parametrize("asc", [True, False])
    @pytest.mark.parametrize("col", SORT_COLUMNS)
    def test_the_order_is_the_order_of_every_company(self, ran, col, asc):
        """値の無い社はどちらの向きでも末尾、同じ値どうしは元の並び（時価総額の大きい順）。"""
        rows, got = ran
        value = ({r["edinet_code"]: s for r, s in zip(rows, got["scores"])} if col == "score"
                 else {r["edinet_code"]: r[col] for r in rows})
        have = sorted((c for c, v in value.items() if v is not None), key=value.get, reverse=not asc)
        none = [c for c, v in value.items() if v is None]
        assert col == "score" or none, "値の無い社が検体に入っていない"
        assert got["sorted"][f"{col}:{'asc' if asc else 'desc'}"] == have + none

    def test_the_received_order_is_kept(self, ran):
        """元の並びを壊すと、並べ替えをやめたときに戻す先が無くなる。"""
        rows, got = ran
        assert got["unsorted"] == got["after"] == [r["edinet_code"] for r in rows]

    def test_the_third_press_goes_back_to_market_cap(self, ran):
        press = ran[1]["press"]
        up, down = ({"col": "per", "asc": a} for a in (True, False))
        assert press["per"] == [up, down, None, up], "PER は低い順が先"
        assert press["roe"] == [{"col": "roe", "asc": False}, {"col": "roe", "asc": True}, None], "ROE は高い順が先"
        assert press["change"] == [up, {"col": "roe", "asc": False}], "列を替えたら、その列の最初の向き"

    def test_the_summary_says_the_total_and_the_order(self, ran):
        text, shown = ran[1]["text"], ran[1]["max"]
        assert "2,404 社" in text["cut"] and f"{shown} 社を表示" in text["cut"] and "ROEの高い順" in text["cut"]
        assert "37 社" in text["few"] and "PERの低い順" in text["few"] and "を表示" not in text["few"]
        assert "時価総額の大きい順" in text["edge"] and "を表示" not in text["edge"], "全社を描けるのに切ったと言わない"
        assert "ありません" in text["none"] and not re.search(r"\d", text["none"]), "0 社は数字ではなく文で"


# ── サーバーと画面の列・問い合わせ ─────────────────────────────────────────

class TestThePageAndTheApi:
    def test_the_page_reads_what_the_api_returns(self):
        """列の片方だけを変えると、値が「-」になるだけで失敗に見えない。使わない列を返すのも無駄になる。"""
        text = JS[JS.index("// ── スクリーニング"):JS.index("// ── 正規化ビュー")] + _source("exportScreenCSV")
        used = set(re.findall(r"\br\.([a-z_]+)\b", text))
        assert used == set(market.SCREEN_COLUMNS), f"食い違う列: {used ^ set(market.SCREEN_COLUMNS)}"
        assert set(SORT_COLUMNS) - {"score"} <= used

    def test_the_page_asks_for_everything(self):
        assert not re.search(r"\blimit\b", _source("runScreen")), "件数を区切って頼むと、並べ替えがその中の順位になる"

    def test_the_csv_has_every_company_in_the_shown_order(self):
        body = _source("exportScreenCSV")
        assert "sortScreenRows(screenResults, _scSort)" in body and "SCREEN_ROWS_MAX" not in body


# ── 状態の見分け ───────────────────────────────────────────────────────────

class TestStates:
    def test_before_the_first_run(self):
        """実行前に「0社」と出すと、条件に合う社が無いと読める。"""
        status = re.search(r'<p id="screen-status"([^>]*)>([^<]*)</p>', TAB)
        assert status and 'role="status"' in status.group(1), "変わったことが読み上げソフトに伝わらない"
        assert "実行" in status.group(2) and "社" not in re.sub("会社", "", status.group(2)), status.group(2)
        assert re.search(r'<div id="screen-table" class="hidden"', TAB), "中身の無い表を見せない"
        assert re.search(r'<button[^>]*id="btn-screen-csv"[^>]*\bdisabled\b', TAB)

    def test_waiting_failure_and_nothing_found_read_differently(self):
        run = _source("runScreen")
        wait = run.index("renderScreen('問い合わせ中")
        ask = run.index("await apiFetch('/api/screen'")
        assert run.index("screenResults = [];") < wait < ask, "前の条件の表を残したまま待たない"
        assert re.search(r"catch\(e\)\{.*?renderScreen\(`取得できませんでした", run, flags=re.S)

    def test_no_second_run_while_waiting(self):
        run = _source("runScreen")
        assert run.index("btn.disabled = true;") < run.index("await apiFetch(")
        assert re.search(r"finally\{\s*btn\.disabled = false;", run), "失敗しても押せる状態へ戻す"


# ── 操作（キーボード・スマホ）─────────────────────────────────────────────

class TestKeyboardAndPhones:
    def test_enter_runs_the_search(self):
        form = re.search(r'<form id="screen-form"([^>]*)>(.*?)</form>', TAB, flags=re.S)
        assert form, "条件の欄がフォームに入っていないと、Enter で実行できない"
        # type="number" の刻みは既定で 1。検査を切らないと 1.5 などの条件で送信が止まる
        assert "novalidate" in form.group(1)
        assert set(re.findall(r'id="(sc-[a-z-]+)"', form.group(2))) == set(re.findall(r'id="(sc-[a-z-]+)"', TAB))
        assert re.search(r'<button type="submit"[^>]*id="btn-screen-run"', form.group(2))
        assert 'data-click="runScreen"' not in TAB, "押したときの処理が 2 つあると、2 回問い合わせる"
        assert re.search(r"getElementById\('screen-form'\)\.addEventListener\('submit',\s*e\s*=>\s*\{\s*"
                         r"e\.preventDefault\(\);\s*runScreen\(\);", JS)

    def test_every_sort_header_is_a_button(self):
        """`th` を押す作りだと、キーボードで並べ替えられない。"""
        assert not re.search(r"<th[^>]*data-click", TAB)
        buttons = re.findall(r'<th class="sortable"><button type="button" class="th-sort" '
                             r'data-click="sortScreen" data-arg="(\w+)">', TAB)
        assert sorted(buttons) == sorted(SORT_COLUMNS) and len(SORT_COLUMNS) == 7
        body = _source("renderScreen")
        assert "'aria-sort'" in body and "'ascending'" in body and "'descending'" in body

    def test_the_company_name_is_readable_on_a_phone(self):
        """幅 375px で社名が 1 行 2 文字に潰れていた。左右の余白 20px を引いて 120px 以上にする。"""
        assert '<th class="col-name">企業名</th>' in TAB
        width = re.search(r"\.col-name\{min-width:(\d+)px\}", CSS)
        assert width and int(width.group(1)) >= 140

    def test_the_current_tab_is_brought_into_view(self):
        """タブの帯は 375px に収まらず横に流れる。今いるタブが画面の外にあると、どこに居るか分からない。"""
        body = _source("showTab")
        assert "scrollLeft" in body
        assert "scrollIntoView" not in body, "ページ本体まで動く"
