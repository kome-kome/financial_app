"""画面の見た目が DESIGN.md の段から外れないことの静的検証（#1177）。角の丸みと左帯は全画面を見る（#1544）。

どれも破っても画面は壊れず、少しずつ揃わなくなるだけなので失敗として現れない:

- 角の丸みが段（DESIGN.md「Shapes」）の外の値（7px・999px・2px）になっていた
- 色付きの左帯が、決めてある囲み 3 種のほか（リストの行・画面だけの注意書き）へ広がっていた
- 進捗バーだけグラデーションを持っていた（DESIGN.md「飾りの色・グラデーション・影は持たない」）
- CSV のボタンが「CSV出力」と「CSVダウンロード」で混在、バリュエーション分析の実行ボタンだけ小さい（btn-sm）
- 撤去したロック演出の CSS（`.locked`）が残っていた
- 入門の解説の表は 1 列目を折らないので、長い見出しが狭い幅で説明の列を押しつぶしていた
- おすすめタブの「★ 業種別OLS を先に実行すると…」が、夜間が計算済みのときも常に出ていた

テンプレートと静的 JS をファイルとして読むだけで、アプリも DB も起動しない。
"""
import glob
import os
import re

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ANALYSIS_HTML = os.path.join(BASE_DIR, "templates", "analysis.html")
ANALYSIS_JS = os.path.join(BASE_DIR, "static", "js", "analysis.js")
TEMPLATES = sorted(glob.glob(os.path.join(BASE_DIR, "templates", "*.html")))
STATIC_JS = sorted(glob.glob(os.path.join(BASE_DIR, "static", "js", "*.js")))

# DESIGN.md「Shapes」の段: 3〜4px（札）・6px（ボタン・入力欄）・8px（囲み・トースト・吹き出し）・
# 10px（カード）・10〜12px（丸い札）・円（50%）。0 は片側だけ丸める棒グラフの角に使う
RADIUS_SCALE = {"0", "3px", "4px", "6px", "8px", "10px", "12px", "50%"}
_RADIUS_RE = re.compile(r"border-radius:\s*([^;\"'}]+)")

# DESIGN.md「左帯は既存の囲みだけの規則」。後ろの 2 種は帯ではなく、目次の現在地の印と、つながったボタンの区切り
LEFT_LINE_OWNERS = {".info-box", ".analogy", ".formula-block",
                    ".toc a", ".toc a:hover", ".toc a.active", ".seg button+button"}
_LEFT_LINE_RE = re.compile(r"border-(?:left|inline-start)[a-z-]*\s*:")
_CSS_RULE_RE = re.compile(r"([^{}]+)\{([^{}]*)\}")


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def test_radii_stay_on_the_design_scale():
    off = []
    for path in TEMPLATES + STATIC_JS:
        found = _RADIUS_RE.findall(_read(path))
        assert found or path in STATIC_JS, (
            f"{os.path.basename(path)}: border-radius を拾えない（検出の正規表現が実体とずれた）")
        for value in found:
            parts = value.strip().split()
            if any(p not in RADIUS_SCALE for p in parts):
                off.append(f"{os.path.basename(path)}: border-radius:{value.strip()}")
    assert not off, "DESIGN.md「Shapes」の段から選ぶ（新しい丸みを足さない）:\n" + "\n".join(off)


def test_radius_detector_catches_the_old_values():
    # 測定器の較正: #1177 で直した値を必ず拾い、段の外と判定する
    for old in ("border-radius:7px", "border-radius:999px;", "border-radius:2px;"):
        value = _RADIUS_RE.search(old).group(1).strip()
        assert value not in RADIUS_SCALE


def _left_lines(text, is_js):
    """左の線を引いている所。CSS の規則はセレクタ、style 属性と JS の HTML は「直書き」で返す。"""
    css = "" if is_js else "\n".join(re.findall(r"<style\b[^>]*>(.*?)</style>", text, flags=re.S))
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    owners = [sel.strip() for sel, body in _CSS_RULE_RE.findall(css) if _LEFT_LINE_RE.search(body)]
    rest = text if is_js else re.sub(r"<style\b[^>]*>.*?</style>", "", text, flags=re.S)
    return owners + ["直書き"] * len(_LEFT_LINE_RE.findall(rest))


def test_only_the_note_boxes_have_a_left_bar():
    off, seen = [], set()
    for path in TEMPLATES + STATIC_JS:
        for owner in _left_lines(_read(path), path in STATIC_JS):
            seen.add(owner)
            if owner not in LEFT_LINE_OWNERS:
                off.append(f"{os.path.basename(path)}: {owner}")
    assert not off, "左帯は既存の囲みだけ（補足なら .info-box を使う・DESIGN.md「Shapes」）:\n" + "\n".join(off)
    assert seen == LEFT_LINE_OWNERS, f"許している部品がもう無い（一覧から外す）: {LEFT_LINE_OWNERS - seen}"


def test_left_bar_detector_catches_the_old_forms():
    # 測定器の較正: #1544 で直した 2 つの形（直書きと、画面だけの CSS）を拾う
    assert _left_lines('<div style="border-radius:8px;border-left:3px solid var(--accent)">', False) == ["直書き"]
    assert _left_lines("html += `<div style=\"border-left:3px solid var(--status-warn)\">`", True) == ["直書き"]
    assert _left_lines("<style>/* 帯 */ .er-relation-row{border-left:3px solid var(--accent)}</style>", False) == [".er-relation-row"]


def test_analysis_page_has_no_gradients():
    assert "gradient(" not in _read(ANALYSIS_HTML)


# 幅 375px の本文は約 300px。1 列目の字（13px）がこれより長いと、説明の列が半分を割る
GUIDE_LABEL_MAX_EM = 10


def _em(text):
    return sum(0.55 if ord(c) < 0x250 else 1 for c in text)


def test_guide_table_labels_leave_room_for_the_text():
    """ページは横にはみ出さず、表の中だけが潰れるので、はみ出しを測る確認では気づけない（#1544）。"""
    html = _read(os.path.join(BASE_DIR, "templates", "guide.html"))
    assert "td:first-child{white-space:nowrap}" in html, "1 列目を折るようになったら、このテストは要らない"
    cells = re.findall(r"<tr>\s*<td[^>]*>(.*?)</td>", html, flags=re.S)
    assert len(cells) >= 20, f"表の 1 列目を拾えない（{len(cells)} 件）"
    lines = [re.sub(r"<[^>]+>", "", part).strip() for c in cells for part in re.split(r"<br\s*/?>", c)]
    long = [x for x in lines if _em(x) > GUIDE_LABEL_MAX_EM]
    assert not long, f"1 列目が長すぎる（<br> で分けるか短くする）: {long}"


def test_csv_buttons_share_one_label():
    labels = re.findall(r'data-click="exportCSV"[^>]*>([^<]+)</button>', _read(ANALYSIS_HTML))
    assert labels, "CSV のボタンを拾えない"
    assert set(labels) == {"CSV出力"}, labels


def test_gap_run_button_is_full_size():
    tag = re.search(r'<button[^>]*id="btn-gap-analysis"[^>]*>', _read(ANALYSIS_HTML)).group(0)
    assert "btn-sm" not in tag, "ほかの分析の実行ボタンと同じ大きさにする（375px でタップ領域が小さい）"


def test_no_leftover_lock_styles():
    assert ".locked" not in _read(ANALYSIS_HTML)
    assert "'locked'" not in _read(ANALYSIS_JS)


def test_gap_hint_shows_only_without_regression_results():
    html = _read(ANALYSIS_HTML)
    assert re.search(r'<span id="rec-gap-hint" class="hidden">', html), "既定で隠しておく（計算済みが普通）"
    js = _read(ANALYSIS_JS)
    start = js.index("function refreshGapAvailability(")
    body = js[start:js.index("\n}\n", start)]
    assert "_updateGapHint(available)" in body, "鮮度バーと同じ判定で出し分ける"
