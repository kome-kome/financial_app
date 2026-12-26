"""画面どうしで共有する JS（`common.js`）と、収集画面の進捗の受信。

`common.js` は全画面が先に読む。同じ名前をページ側でもう一度書くと、関数なら黙って上書きされ、`const` ならその画面の
JS 全体が SyntaxError で止まる。写しは片方だけ直されて食い違っていく（行の中のリンクを除く処理は分析画面にだけ
入り、収集画面の写しには無かった）。
"""
import re

import pytest

from tests import page_js

DECL = re.compile(r"^(?:async )?(?:function|const|let) (\w+)", re.M)
PAGES = sorted(p.name for p in page_js.JS_DIR.glob("*.js") if p.name not in ("common.js", "theme-init.js"))


def _read(name):
    return (page_js.JS_DIR / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("page", PAGES)
def test_pages_do_not_redeclare_what_common_js_defines(page):
    shared = set(DECL.findall(_read("common.js")))
    assert {"esc", "fmt0", "fmtX", "downloadCsv", "toOku", "OKU", "wireDataHandlers"} <= shared
    assert not shared & set(DECL.findall(_read(page)))


@pytest.mark.parametrize("page", ["analysis", "collection"])
def test_pages_with_data_handlers_wire_them(page):
    html = (page_js.JS_DIR.parents[1] / "templates" / f"{page}.html").read_text(encoding="utf-8")
    assert 'data-click="' in html
    assert re.search(r"^wireDataHandlers\(\);", _read(f"{page}.js"), re.M), "data-click を書いても何も起きない"


class TestCallDataHandler:
    """data-click などの受け渡し。要素は `closest` と `contains` だけを持つ代役にする。"""

    DOM = """
    const calls = [], window = { open(...a){ calls.push([this.id, ...a]); } };
    // chain: 内側から外側へ並べた要素。押した場所は先頭
    const link = (href, up) => ({ kind: 'a', href, up });
    const node = (id, dataset, up) => ({ id, kind: 'div', dataset, up });
    function fire(chain){
      const has = (e, sel) => sel === 'a[href]' ? e.kind === 'a' : !!(e.dataset && e.dataset.click !== undefined);
      chain.forEach((e, i) => {
        e.closest = sel => chain.slice(i).find(x => has(x, sel)) || null;
        e.contains = x => chain.indexOf(x) <= i;
      });
      _callDataHandler({ target: chain[0] }, 'click');
    }
    """

    def _run(self, *chains):
        return page_js.run("\n".join([page_js.source("common.js", "_coerceArg", "_callDataHandler"), self.DOM,
                                      *[f"fire({c});" for c in chains], "console.log(JSON.stringify(calls));"]))

    def test_calls_the_named_function_with_this_and_converted_args(self):
        assert self._run("[node('b', {click: 'open', arg: 'true', arg2: '12'})]",
                         "[node('t', {}), node('row', {click: 'open'})]",
                         "[node('x', {click: 'noSuchFunction'})]", "[node('y', {})]") == [["b", True, "12"], ["row"]]

    def test_a_link_inside_a_row_only_works_as_a_link(self):
        """銘柄名のリンクを押したときに、行の詳細まで開かない（#1176）。行の外側のリンクは対象外。"""
        assert self._run("[link('/company/E1'), node('row', {click: 'open'})]",
                         "[node('btn', {click: 'open'}), link('#')]") == [["btn"]]


class TestProgressStream:
    """収集画面の進捗の受信。5 つの入口が同じ受け方をする。"""

    DOM = """
    const out = [], els = {}, opened = [];
    const document = { getElementById: id => els[id] || (els[id] = { style: {}, textContent: '' }) };
    class EventSource {
      constructor(url){ this.url = url; this.closed = false; opened.push(this); }
      close(){ this.closed = true; }
    }
    const say = name => (...a) => out.push([name, ...a.slice(0, 1)]);
    const send = d => opened[opened.length - 1].onmessage({ data: JSON.stringify(d) });
    const opts = { bar: 'bar', label: 'label', log: say('log'), onDone: say('done') };
    """

    def _run(self, *steps):
        names = ("openProgressStream",)
        return page_js.run("\n".join(["const _progressStreams = {};", page_js.source("collection.js", *names), self.DOM,
                                      *steps]))

    def test_shows_progress_and_finishes_once(self):
        got = self._run(
            "openProgressStream('a', '/s', opts);",
            "send({running: true, progress: 1, total: 4, new_logs: ['x', 'y']});",
            "send({running: false, progress: 0, total: 0});",      # 始まる前の空の通知では終わりにしない
            "const open = opened[0].closed; send({running: false, progress: 4, total: 4, new_logs: ['z']});",
            "console.log(JSON.stringify([out, els.bar.style.width, els.label.textContent, open, opened[0].closed]));")
        assert got == [[["log", "x"], ["log", "y"], ["log", "z"], ["done"]], "100%", "z", False, True]

    def test_reopening_closes_the_previous_one_of_the_same_name(self):
        """二重に受けると、ログが 2 行ずつ出る。"""
        assert self._run("openProgressStream('a', '/s', opts); openProgressStream('b', '/s', opts);",
                         "openProgressStream('a', '/s', opts);",
                         "console.log(JSON.stringify(opened.map(e => e.closed)));") == [True, False, False]

    def test_lost_connection_runs_its_own_handler_or_the_same_cleanup(self):
        assert self._run("openProgressStream('a', '/s', opts); opened[0].onerror();",
                         "openProgressStream('b', '/s', {...opts, onError: say('poll')}); opened[1].onerror();",
                         "console.log(JSON.stringify([out, opened.map(e => e.closed)]));") == [
            [["done"], ["poll"]], [True, True]]

    def test_every_endpoint_goes_through_it(self):
        js = _read("collection.js")
        assert js.count("new EventSource(") == 1
        assert len(re.findall(r"^  openProgressStream\('", js, re.M)) == 6
