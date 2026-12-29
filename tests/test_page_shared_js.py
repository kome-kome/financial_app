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
    """収集画面の進捗の受信。6 つの入口が同じ受け方をし、どう終わったかを出し分ける（#1618）。"""

    # 通信と時計は偽物。`send` は配信の 1 通、`replies` は状態を確かめたときの答え（Error なら失敗）、`tick` は 5 秒後
    DOM = """
    const out = [], els = {}, opened = [], timers = [], asked = [], replies = [];
    const document = { getElementById: id => els[id] || (els[id] = { style: {}, textContent: '' }) };
    class EventSource {
      constructor(url){ this.url = url; this.closed = false; opened.push(this); }
      close(){ this.closed = true; }
    }
    const setTimeout = (fn, ms) => timers.push([fn, ms]);
    const apiFetch = async url => {
      asked.push(url);
      const r = replies.length > 1 ? replies.shift() : replies[0];
      if (r instanceof Error) throw r;
      return r;
    };
    const settle = async () => { for (let i = 0; i < 20; i++) await null; };
    const tick = async () => { const [fn] = timers.shift(); fn(); await settle(); };
    const log = (msg, type) => out.push([type, msg]);
    const send = d => opened[opened.length - 1].onmessage({ data: JSON.stringify(d) });
    const opts = { what: '収集', status: '/st', bar: 'bar', label: 'label', log, onEnd: () => out.push('後始末') };
    const show = v => console.log(JSON.stringify(v));
    """
    NAMES = ("_progressStreams", "PROGRESS_CHECK_MS", "PROGRESS_CHECK_MAX_FAILS", "_endMessage", "openProgressStream")

    def _run(self, *steps):
        return page_js.run("\n".join([self.DOM, page_js.source("collection.js", *self.NAMES),
                                      "(async () => {", *steps, "})();"]))

    def test_shows_progress_and_finishes_once(self):
        got = self._run(
            "openProgressStream('a', '/s', opts);",
            "send({running: true, outcome: '', progress: 1, total: 4, new_logs: ['x', 'y']});",
            "send({running: false, outcome: '', progress: 0, total: 0});",      # 終わり方の無い通知では終わりにしない
            "const open = opened[0].closed;",
            "send({running: false, outcome: 'done', progress: 4, total: 4, new_logs: ['z']});",
            "show([out, els.bar.style.width, els.label.textContent, open, opened[0].closed]);")
        assert got == [[["info", "x"], ["info", "y"], ["info", "z"], "後始末", ["success", "収集完了"]],
                       "100%", "z", False, True]

    @pytest.mark.parametrize("outcome, stop_asked, said", [
        ("done", False, ["success", "収集完了"]),
        ("error", False, ["error", "収集に失敗しました"]),
        ("error", True, ["error", "収集に失敗しました"]),
        ("cancelled", True, ["warn", "収集を停止しました"]),
        ("done", True, ["info", "収集は、停止の前に最後まで終わりました"]),
    ])
    def test_says_how_it_ended(self, outcome, stop_asked, said):
        """進捗が 0 のまま終わった失敗も拾う（以前は進捗が 1 以上のときだけ「終わった」とみなした）。"""
        assert self._run("openProgressStream('a', '/s', opts);",
                         f"_progressStreams.a.stopAsked = {str(stop_asked).lower()};",
                         f"send({{running: false, outcome: '{outcome}', progress: 0, total: 0}});",
                         "show(out);") == ["後始末", said]

    def test_reopening_closes_the_previous_one_of_the_same_name(self):
        """二重に受けると、ログが 2 行ずつ出る。"""
        assert self._run("openProgressStream('a', '/s', opts); openProgressStream('b', '/s', opts);",
                         "openProgressStream('a', '/s', opts);",
                         "show(opened.map(e => e.closed));") == [True, False, False]

    LOST = ["warn", "接続が切れました。状態を確認しています"]

    def test_a_lost_connection_is_not_a_success(self):
        """処理はサーバーで続いている。終わるまで確かめ、本当の終わり方を出す。"""
        got = self._run("replies.push({running: true}, new Error('x'), {running: true}, {running: false, outcome: 'error'});",
                        "openProgressStream('a', '/s', opts); opened[0].onerror(); await settle();",
                        "const first = [...out], ms = timers[0][1];",
                        "await tick(); await tick(); await tick();",
                        "show([first, ms, out, asked.length, timers.length, opened[0].closed]);")
        assert got == [[self.LOST], 5000, [self.LOST, "後始末", ["error", "収集に失敗しました"]], 4, 0, True]

    @pytest.mark.parametrize("replies, checks", [
        ("new Error('x')", 12),                              # 応答が無い
        ("{running: false, outcome: ''}", 1),                # サーバーが再起動して、結果が残っていない
        ("{running: false}", 1),                             # 再起動する前の古いサーバー（終わり方を返さない）
    ])
    def test_gives_up_when_the_result_is_unknown(self, replies, checks):
        got = self._run(f"replies.push({replies}); openProgressStream('a', '/s', opts); opened[0].onerror(); await settle();",
                        "while (timers.length) await tick();", "show([out, asked.length]);")
        assert got[1] == checks
        assert got[0][:2] == [self.LOST, "後始末"]
        assert got[0][2][0] == "warn" and "結果を確認できません" in got[0][2][1]

    def test_a_long_job_is_followed_past_ten_minutes(self):
        """全件収集は数時間かかる。以前は 10 分で「タイムアウト」と出て、開始ボタンが押せないままだった。"""
        assert self._run("replies.push({running: true}); openProgressStream('a', '/s', opts); opened[0].onerror();",
                         "await settle(); for (let i = 0; i < 500; i++) await tick();",
                         "show([out.length, timers.length]);") == [1, 1]

    def test_reopening_stops_the_checking(self):
        """確かめている間にもう一度始めたら、前の回の答えで新しい回を終わりにしない。"""
        assert self._run("replies.push({running: true}, {running: false, outcome: 'done'});",
                         "openProgressStream('a', '/s', opts); opened[0].onerror(); await settle();",
                         "openProgressStream('a', '/s', opts); await tick();",
                         "show([out, asked.length, opened[1].closed]);") == [[self.LOST], 1, False]

    def test_every_endpoint_goes_through_it(self):
        js = _read("collection.js")
        assert js.count("new EventSource(") == 1
        assert len(re.findall(r"^  openProgressStream\('", js, re.M)) == 6
        # 状態を確かめる口は、受信の口と同じジョブを見る
        routes = (page_js.JS_DIR.parent.parent / "routers" / "collect.py").read_text(encoding="utf-8")
        checked = re.findall(r"status: '(/api/collect/[^']+)'", js)
        assert len(checked) == 6 and all(f'@router.get("{path}")' in routes for path in checked)


class TestStopThenRunAgain:
    """どの終わり方でもボタンを開始前へ戻す。以前は「停止中...」のまま次の回で押せなかった（#1618）。"""

    ENV = TestProgressStream.DOM.replace(
        "els[id] || (els[id] = { style: {}, textContent: '' })",
        "els[id] || (els[id] = { style: {}, textContent: '', innerHTML: '■ 停止', disabled: false, value: '7', open: false,"
        " hidden: true, classList: { add: () => { els[id].hidden = true; }, remove: () => { els[id].hidden = false; } } })"
    ).replace("asked.push(url);", "asked.push(url); if (!/status$/.test(url)) return {};") + """
    const _jqLog = log, _macroLog = log, _reparseLog = log, mktLog = log, confirmDialog = async () => true;
    const checkApi = () => {}, initWizardState = () => {}, loadHistoryCoverage = () => {}, loadMacroCoverage = () => {};
    const btn = id => [els[id].style.display, els[id].disabled, els[id].innerHTML];
    """
    NAMES = TestProgressStream.NAMES + (
        "_stopLabels", "_stopButton", "_stopAsked", "_resetCollectionUi", "_onCollectionEnd", "_showSmartMode", "_startSmartSSE", "startSSEProgress",
        "startSmartCollection", "startIncremental", "startFullCollection", "stopCollection",
        "startJQuantsCollection", "_startJQuantsSSE", "stopJQuantsCollection",
        "startMacroCollection", "_startMacroSSE", "stopMacroCollection",
        "startReparse", "_startReparseSSE", "stopReparse",
        "startMarketUpdate", "startMarketSSE", "stopMarketUpdate", "OUTCOME_LABEL", "checkMarketStatus")

    KINDS = [
        ("startIncremental", "stopCollection", "btn-stop", "btn-run-now", "collect-progress"),
        ("startFullCollection", "stopCollection", "btn-stop", "btn-collect", "collect-progress"),
        ("startSmartCollection", "stopCollection", "btn-smart-stop", "btn-smart", "smart-progress"),
        ("startJQuantsCollection", "stopJQuantsCollection", "btn-jq-stop", "btn-jq-start", "jq-progress"),
        ("startMacroCollection", "stopMacroCollection", "btn-macro-stop", "btn-macro-start", "macro-progress"),
        ("startReparse", "stopReparse", "btn-reparse-stop", "btn-reparse-start", None),
        ("startMarketUpdate", "stopMarketUpdate", "btn-market-stop", "btn-market", "market-progress"),
    ]

    def _run(self, *steps):
        return page_js.run("\n".join([self.ENV, page_js.source("collection.js", *self.NAMES),
                                      "(async () => {", *steps, "})();"]))

    @pytest.mark.parametrize("end", [
        "send({running: false, outcome: 'cancelled', progress: 1, total: 4});",
        "send({running: false, outcome: 'error', progress: 0, total: 0});",
        "replies.push({running: false, outcome: 'done'}); opened[0].onerror(); await settle();",
        "replies.push(new Error('x')); opened[0].onerror(); await settle(); while (timers.length) await tick();",
    ])
    @pytest.mark.parametrize("start, stop, stop_btn, start_btn, box", KINDS)
    def test_buttons_come_back(self, start, stop, stop_btn, start_btn, box, end):
        got = self._run(
            f"await {start}(); const state = () => [btn('{stop_btn}'), els['{start_btn}'].disabled"
            + (f", els['{box}'].hidden];" if box else ", null];"),
            f"const running = state(); await {stop}(); const stopping = state();", end,
            f"const ended = state(); await {start}(); show([running, stopping, ended, state(), opened.length]);")
        shown = None if box is None else False
        running = [["", False, "■ 停止"], True, shown]
        assert got == [running, [["", True, "停止中..."], True, shown],
                       [["none", False, "■ 停止"], False, None if box is None else True], running, 2]

    def test_stopping_smart_does_not_jam_the_next_incremental(self):
        """スマートの停止は、全件・差分の停止ボタンも書き換える（同じジョブを止めるため）。"""
        assert self._run("await startSmartCollection(); await stopCollection();",
                         "send({running: false, outcome: 'cancelled', progress: 1, total: 4});",
                         "await startIncremental(); show([btn('btn-stop'), btn('btn-smart-stop')[0]]);") == [
            ["", False, "■ 停止"], "none"]

    def test_forcing_smart_over_a_running_job_ends_once(self):
        """全件・差分とスマートはサーバーで同じ状態を使う。別々に受けると、終わりの表示が 2 回出る。"""
        got = self._run("await startIncremental(); await startSmartCollection(true);",
                        "const mid = [els['collect-progress'].hidden, btn('btn-stop')[0], els['btn-run-now'].disabled];",
                        "out.length = 0; opened.forEach(e => { if (!e.closed)",
                        "  e.onmessage({ data: JSON.stringify({running: false, outcome: 'done', progress: 1, total: 1}) }); });",
                        "show([mid, out]);")
        assert got == [[True, "none", False], [["success", "スマート収集完了"]]]

    @pytest.mark.parametrize("reply, word", [
        ("{running: false, outcome: 'done', progress: 1, total: 1}", "完了"),
        ("{running: false, outcome: 'error', progress: 0, total: 1}", "失敗"),
        ("{running: false, outcome: '', progress: 0, total: 0}", "まだ実行していません"),
    ])
    def test_market_status_button_tells_how_it_ended(self, reply, word):
        said = self._run(f"replies.push({reply}); await checkMarketStatus(); show(out);")
        assert len(said) == 1 and word in said[0][1]

    def test_market_status_button_does_not_reopen_an_open_stream(self):
        assert self._run("await startMarketUpdate(); replies.push({running: true}); await checkMarketStatus();",
                         "const open = opened.length; opened[0].closed = _progressStreams.market.closed = true;",
                         "await checkMarketStatus(); show([open, opened.length]);") == [1, 2]
