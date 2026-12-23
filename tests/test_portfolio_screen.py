"""売り候補の画面の並び（#1543）と、売買の記録の配線（#1222）。

分析画面の「保有を見直す」に置いた欄と、`static/js/analysis.js` の関数・API の対応を照合する。
片方だけ名前を変えても画面は壊れず、押しても何も起きないだけ＝失敗として現れない。
並びも同じで、任意の記録が必須の入力より先に出ても、画面は動いてしまう。
"""
import re
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "templates" / "analysis.html").read_text(encoding="utf-8")
JS = (ROOT / "static" / "js" / "analysis.js").read_text(encoding="utf-8")

# 売り候補のタブの中身（次のタブの手前まで）
TAB = HTML[HTML.index('<div id="tab-sell_ranking"'):HTML.index("<!-- /tab-sell_ranking -->")]
# 売買の記録の JS の節（次の節の手前まで）
BLOCK = JS[JS.index("// ── 売買の記録と運用成績"):JS.index("const SELL_ACTION_STYLE")]


def test_every_handler_in_the_tab_is_defined():
    names = set(re.findall(r'data-(?:click|change)="(\w+)"', TAB)) | set(
        re.findall(r'data-click="(\w+)"', BLOCK))
    assert {"addLedgerEntry", "onLedgerSideChange", "fillHoldingsFromLedger", "voidLedgerEntry"} <= names
    missing = [n for n in sorted(names) if not re.search(rf"\bfunction {n}\b", JS)]
    assert not missing, f"analysis.js に無い関数を呼んでいる: {missing}"


def test_every_element_the_script_reads_exists_in_the_tab():
    ids = set(re.findall(r"getElementById\('([\w-]+)'\)", BLOCK))
    ids |= set(re.findall(r"'((?:ledger|pf)-[\w-]+)'", BLOCK))
    ids -= {"confirm-dialog"}
    missing = [i for i in sorted(ids) if f'id="{i}"' not in TAB]
    assert ids and not missing, f"テンプレートに無い id を読んでいる: {missing}"


def test_split_toggle_classes_exist_on_both_sides():
    for cls in ("ledger-trade-field", "ledger-split-field"):
        assert f".{cls}" in BLOCK and cls in TAB
    # 分割の欄は最初は隠れている（買いが既定）
    assert re.search(r'class="form-group ledger-split-field hidden"', TAB)


def test_script_calls_the_portfolio_endpoints():
    for path in ("/api/portfolio/ledger", "/api/portfolio/summary", "/void"):
        assert path in BLOCK


def test_portfolio_loads_when_the_tab_opens():
    show_tab = JS[JS.index("function showTab("):JS.index("// ── 保存済みの結果")]
    assert "loadPortfolioOnce()" in show_tab


def test_void_asks_before_it_writes():
    """取消は元に戻せないので、送る前に画面内の確認を通す（ブラウザ標準の confirm は使わない）。"""
    void = BLOCK[BLOCK.index("async function voidLedgerEntry"):BLOCK.index("async function fillHoldingsFromLedger")]
    assert void.index("confirmDialog(") < void.index("apiFetch(")
    assert not re.search(r"(?<![\w.])confirm\(", BLOCK)


class _Folds(HTMLParser):
    """要素の id と文を、それを包む `<details>`（外側から）の属性と一緒に集める。"""

    def __init__(self, html):
        super().__init__()
        self._stack = []
        self.ids = {}      # id → 包んでいる <details> の属性の並び
        self.texts = []    # (文, 包んでいる <details> の属性の並び)
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if "id" in a:
            self.ids[a["id"]] = list(self._stack)
        if tag == "details":
            self._stack.append(a)

    def handle_endtag(self, tag):
        if tag == "details":
            self._stack.pop()

    def handle_data(self, data):
        if data.strip():
            self.texts.append((data.strip(), list(self._stack)))


FOLDS = _Folds(TAB)


class TestInputComesFirst:
    """開いてすぐ保有を入れて判定できる（#1543）。

    長い説明と任意の売買の記録が先に並ぶと、判定ボタンが最初の画面の外へ出る。
    """

    def test_cards_run_from_the_input_to_the_optional_records(self):
        titles = re.findall(r'<h2 class="section-title"[^>]*>([^<]+)', TAB)
        assert titles == ["保有銘柄を入力", "判定結果", "使い方", "売買の記録", "保有と運用成績（記録から）"]

    def test_the_input_and_the_result_are_never_folded(self):
        for i in ("param-sell_ranking-holdings", "btn-sell-csv", "btn-ledger-fill", "btn-sell-ranking",
                  "sell-result-card", "sell-notes", "sell-tbody"):
            assert FOLDS.ids[i] == [], f"{i} が折りたたみの中にある"

    def test_the_optional_records_start_folded_and_say_so(self):
        for i in ("ledger-side", "btn-ledger-add", "ledger-list", "pf-empty", "pf-body"):
            assert FOLDS.ids[i], f"{i} が折りたたみの外にある"
            assert "open" not in FOLDS.ids[i][0], "任意の記録は、閉じて始める"
        summary = re.findall(r"<summary[^>]*>(.*?)</summary>", TAB[:TAB.index('id="ledger-side"')], flags=re.S)[-1]
        assert "売買の記録" in summary and "任意" in summary, "たたんだままでも、任意だと分かること"

    def test_the_steps_stay_visible_and_the_notes_are_folded_not_deleted(self):
        visible = " ".join(t for t, folds in FOLDS.texts if not folds)
        folded = " ".join(t for t, folds in FOLDS.texts if folds)
        assert "「売り候補を判定」を押します" in visible and "3 か月ごと" in visible
        assert "※" not in visible, "細かい説明が、たたまれずに残っている"
        for note in ("5 銘柄未満だと「売却」は付きません", "予測が無い銘柄", "買い候補の銘柄を売却にしない理由",
                     "売り専用の予測が使えない日", "手法を 1 つにしている理由", "投資助言ではなく"):
            assert note in folded, f"説明が消えた: {note}"

    def test_the_steps_point_to_where_the_input_is(self):
        """入力は使い方より上にある。「下の欄」のままだと、無い欄を探させる。"""
        assert "上の欄に持っている銘柄" in TAB and "下の欄" not in TAB

    def test_the_holdings_box_has_a_name(self):
        """ラベルの照合（test_templates_a11y）はラベルの側から見るので、ラベルの無い欄は拾えない。"""
        assert '<label for="param-sell_ranking-holdings"' in TAB

    def test_moving_cards_left_no_duplicate_ids(self):
        ids = re.findall(r'\bid="([\w-]+)"', HTML)
        dup = sorted({i for i in ids if ids.count(i) > 1})
        assert ids and not dup, f"同じ id が 2 つある（JS は最初の 1 つしか触らない）: {dup}"
