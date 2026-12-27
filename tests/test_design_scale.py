"""画面の見た目が DESIGN.md の段から外れないことの静的検証（#1177）。角の丸みと左帯は全画面を見る（#1544）。

どれも破っても画面は壊れず、少しずつ揃わなくなるだけなので失敗として現れない:

- 角の丸みが段（DESIGN.md「Shapes」）の外の値（7px・999px・2px）になっていた
- 色付きの左帯が、決めてある囲み 3 種のほか（リストの行・画面だけの注意書き）へ広がっていた
- 進捗バーだけグラデーションを持っていた（DESIGN.md「飾りの色・グラデーション・影は持たない」）
- CSV のボタンが「CSV出力」と「CSVダウンロード」で混在、バリュエーション分析の実行ボタンだけ小さい（btn-sm）
- 撤去したロック演出の CSS（`.locked`）が残っていた
- おすすめタブの「★ 業種別OLS を先に実行すると…」が、夜間が計算済みのときも常に出ていた
- ホームの狭い画面用の指定が、後ろに書いた普段の指定に負けていた（#1601。スマホでも 3 列のまま、右へはみ出した）
- 状態を示す丸が、隣の長い文に押されてスマホ幅で細い線につぶれていた（#1607。3.7×8px）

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


# `@media` は指定の強さを足さない。同じセレクタなら**後に書いた方が勝つ**ので、先に書くと条件が合っていても効かない
_MEDIA_RE = re.compile(r"@media\s*([^{]*)\{((?:[^{}]*\{[^{}]*\})*)[^{}]*\}")


def _declarations(css):
    """[(`{` の後ろの位置, セレクタ, プロパティ, 値)]。並べたセレクタは1つずつに分ける。"""
    out = []
    for m in _CSS_RULE_RE.finditer(css):
        for decl in filter(None, map(str.strip, m.group(2).split(";"))):
            prop, _, value = decl.partition(":")
            out += [(m.start(2), " ".join(sel.split()), prop.strip(), value.strip()) for sel in m.group(1).split(",")]
    return out


def _beaten_media_rules(html):
    """後ろにある普段の指定（同じセレクタ・同じプロパティ・違う値）に負けている `@media` の中の指定。"""
    css = "\n".join(re.findall(r"<style\b[^>]*>(.*?)</style>", html, flags=re.S))
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    base = _declarations(_MEDIA_RE.sub(lambda m: " " * len(m.group(0)), css))     # 位置をずらさずに消す
    return [f"@media {m.group(1).strip()} の {sel}{{{prop}:{value}}} は、後ろの {{{prop}:{later}}} に負ける"
            for m in _MEDIA_RE.finditer(css)
            for _, sel, prop, value in _declarations(m.group(2)) if "!important" not in value
            for pos, base_sel, base_prop, later in base
            if pos > m.start() and (base_sel, base_prop) == (sel, prop) and later != value]


def test_media_rules_come_after_the_rules_they_override():
    texts = {os.path.basename(p): _read(p) for p in TEMPLATES}
    assert sum(len(_MEDIA_RE.findall(t)) for t in texts.values()) == sum(
        len(re.findall(r"@media\b", re.sub(r"/\*.*?\*/", "", t, flags=re.S))) for t in texts.values()), "@media を拾いきれない"
    beaten = [f"{name}: {hit}" for name, text in texts.items() for hit in _beaten_media_rules(text)]
    assert not beaten, "狭い画面用の指定は、普段の指定より後ろに書く:\n" + "\n".join(beaten)


def test_media_order_detector_catches_the_old_form():
    # 測定器の較正: #1601 で直した形を拾い、正しい順・同じ値・別のセレクタは拾わない
    old = "<style>@media (max-width: 480px){\n .a,.g{gap:1px}\n .g{color:red}\n}\n.g{gap:2px;color:red}</style>"
    assert len(_beaten_media_rules(old)) == 1 and ".g{gap:1px}" in _beaten_media_rules(old)[0]
    assert _beaten_media_rules("<style>.g{gap:2px} @media (max-width:480px){.g{gap:1px}} .h{gap:3px}</style>") == []


def _shrinkable_dots(html):
    """横並びの入れ物の中で縮みうる `.dot`（状態の丸）の指定。"""
    return [body for sel, body in _CSS_RULE_RE.findall(html)
            if sel.strip() == ".dot" and "flex-shrink:0" not in body.replace(" ", "")]


def test_status_dots_do_not_shrink():
    texts = {os.path.basename(p): _read(p) for p in TEMPLATES}
    owners = {name for name, t in texts.items() if re.search(r"^\.dot\{", t, flags=re.M)}
    assert owners >= {"dashboard.html", "collection.html", "analysis.html", "batches.html", "morning.html"}
    bad = sorted(name for name in owners if _shrinkable_dots(texts[name]))
    assert not bad, f".dot に flex-shrink:0 が無い（スマホ幅で細い線につぶれる）: {bad}"


def test_analysis_page_has_no_gradients():
    assert "gradient(" not in _read(ANALYSIS_HTML)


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
