"""画面のアクセシビリティ規則の静的検証（#850）。

ここで縛る規則は、どれも破っても画面は壊れず、失敗として現れない:

- 補足文字（`--text-muted`）が背景に対して WCAG AA（4.5:1）に届かない
  （#850 以前はライト約 2.5:1・ダーク約 4.0:1 で、鮮度カードのラベルや表の見出しが読みにくかった）
- `outline:none` でフォーカス枠を消す（重みのスライダーはフォーカスが全く見えなかった）
- 11px 未満の文字（9〜10.5px が 62 箇所あった）
- 用語ツールチップ（分析画面の `.gloss`・/guide の `.term`）がホバー専用で、キーボードでは説明に届かない
  （#850 は `.gloss` だけを照合していて、同じ作りの `.term` が外れていた・#893）
- `showNotif` を呼ぶのにトーストの CSS が無い（#850 まで一度も無く、エラーはページ最下部に
  装飾なしで足されて 4 秒で消えていた＝誰の目にも入っていなかった）

テンプレートと静的 JS をファイルとして読むだけで、アプリも DB も起動しない。
"""
import glob
import os
import re

import pytest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATES = sorted(glob.glob(os.path.join(BASE_DIR, "templates", "*.html")))
STATIC_JS = sorted(glob.glob(os.path.join(BASE_DIR, "static", "js", "*.js")))

AA_TEXT = 4.5          # WCAG 2.x AA・通常サイズの文字
MIN_FONT_PX = 11.0     # 意味を持つ文字の下限
# `--text-muted` が載りうる背景（カード・地・表の行ホバー・入力欄）
MUTED_BACKGROUNDS = ("--bg", "--bg-elevated", "--bg-sunken", "--bg-hover")
NOTIF_CSS_SELECTORS = (".notif-stack{", ".notif{", ".notif-error{", ".notif-close{")
# ホバーで ::after の吹き出しを出す用語のクラス（分析画面・/guide）
TOOLTIP_CLASSES = ("gloss", "term")

_ROOT_RE = re.compile(r'(:root(?:\[data-theme="light"\])?)\{(.*?)\}', re.S)
_TOKEN_RE = re.compile(r"(--[a-z0-9-]+):\s*(#[0-9a-fA-F]{6})\s*;")
_FONT_RE = re.compile(r"font-size:\s*(\d+(?:\.\d+)?)px")
# CSS の `font-size:Npx` 以外で文字の大きさを決める書き方（#1387）。SVG の属性（単位なし＝ユーザー単位）と
# `font:` の短縮形。CSS の形だけを見ていた間、分析画面のヒストグラムの `font-size="9"` が素通りした。
_FONT_ATTR_RE = re.compile(r"""font-size\s*=\s*["']?(\d+(?:\.\d+)?)(?:px)?\b""")
_FONT_SHORTHAND_RE = re.compile(r"""\bfont\s*:\s*[^;{}"'`]*?(\d+(?:\.\d+)?)px""")
_FONT_RES = (_FONT_RE, _FONT_ATTR_RE, _FONT_SHORTHAND_RE)
_OUTLINE_OFF_RE = re.compile(r"outline\s*:\s*(?:none|0)\b")
_FOCUS_VISIBLE_RE = re.compile(r":focus-visible\{outline:\s*2px solid var\(--accent-text\)")
_SCRIPT_RE = re.compile(r'<script src="/static/js/([\w-]+\.js)')
_SELECTOR_LIST_RE = re.compile(r"([^{}]+)\{")
_NOTIF_CALL_RE = re.compile(r"(?<!function )\bshowNotif\(")


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _name(path):
    return os.path.basename(path)


def _luminance(hex_color):
    rgb = [int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(a, b):
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _root_blocks(text):
    return {sel: dict(_TOKEN_RE.findall(body)) for sel, body in _ROOT_RE.findall(text)}


def test_contrast_formula_matches_wcag_reference_values():
    # 測定器の較正: 白黒は 21:1、同色は 1:1（式が崩れると全テンプレートが素通りする）
    assert round(contrast("#000000", "#ffffff"), 2) == 21.0
    assert contrast("#777777", "#777777") == 1.0


def test_every_template_defines_both_themes():
    for path in TEMPLATES:
        blocks = _root_blocks(_read(path))
        assert set(blocks) == {":root", ':root[data-theme="light"]'}, _name(path)


# 2026-11 時点のテンプレートの枚数。**これより少なく拾えたら空振り**（glob やパターンが外れても、
# 比べる相手が 1 枚だけなら同一性の照合は必ず通る）。増えるのは構わない。
MIN_TEMPLATES_WITH_TOKENS = 9


def _raw_root_blocks(text):
    """`:root` と `:root[data-theme="light"]` の本文を、空白を除いた生の文字列で返す。

    `_root_blocks` は `#rrggbb` の値しか拾わないので、rgba や var() のトークンの食い違いを見落とす。
    """
    return {sel: re.sub(r"\s+", "", body) for sel, body in _ROOT_RE.findall(text)}


def test_token_blocks_are_identical_in_every_template():
    """#1132: 9 枚のトークン 2 ブロックは同一のコピー（DESIGN.md「トークン」）。1 枚だけ値を変えても
    画面は壊れず、テーマを切り替えた先でだけ色がずれる。"""
    blocks = {_name(p): _raw_root_blocks(_read(p)) for p in TEMPLATES}
    blocks = {name: b for name, b in blocks.items() if len(b) == 2}
    assert len(blocks) >= MIN_TEMPLATES_WITH_TOKENS, sorted(blocks)
    (ref_name, ref), *rest = sorted(blocks.items())
    failures = []
    for name, b in rest:
        for sel in ref:
            if b.get(sel) != ref[sel]:
                theirs = dict(_TOKEN_RE.findall(b.get(sel, "")))
                mine = dict(_TOKEN_RE.findall(ref[sel]))
                diff = sorted(k for k in set(mine) | set(theirs) if mine.get(k) != theirs.get(k))
                failures.append(f"{name} {sel} が {ref_name} と違う（#rrggbb の差: {diff or 'それ以外の値'}）")
    assert not failures, "\n".join(failures)


def test_muted_text_meets_aa_on_every_background():
    failures = []
    for path in TEMPLATES:
        for sel, tokens in _root_blocks(_read(path)).items():
            muted = tokens["--text-muted"]
            for bg in MUTED_BACKGROUNDS:
                ratio = contrast(muted, tokens[bg])
                if ratio < AA_TEXT:
                    failures.append(f"{_name(path)} {sel} --text-muted {muted} on {bg} {tokens[bg]}: {ratio:.2f}")
    assert not failures, "\n".join(failures)


def test_no_focus_outline_is_removed():
    hits = [
        f"{_name(p)}:{text.count(chr(10), 0, m.start()) + 1}"
        for p in TEMPLATES + STATIC_JS
        for text in [_read(p)]
        for m in _OUTLINE_OFF_RE.finditer(text)
    ]
    assert not hits, f"outline:none / outline:0 はフォーカス位置を消す（:focus-visible の枠に任せる）: {hits}"


def test_every_template_draws_a_focus_ring():
    missing = [_name(p) for p in TEMPLATES if not _FOCUS_VISIBLE_RE.search(_read(p))]
    assert not missing, f":focus-visible の枠が無い: {missing}"


def test_no_text_below_minimum_size():
    small = [
        f"{_name(p)}:{text.count(chr(10), 0, m.start()) + 1} {m.group(0)}"
        for p in TEMPLATES + STATIC_JS
        for text in [_read(p)]
        for regex in _FONT_RES
        for m in regex.finditer(text)
        if float(m.group(1)) < MIN_FONT_PX
    ]
    assert not small, "\n".join(small)


def test_font_size_detectors_catch_every_form():
    """測定器の較正（#1387）: 拾うべき形を必ず拾い、別の旗を大きさと取り違えない。"""
    def sizes(text):
        return sorted(float(m.group(1)) for regex in _FONT_RES for m in regex.finditer(text))

    assert sizes('<text x="1" font-size="9">') == [9.0]
    assert sizes("<text font-size='10px'>") == [10.0]
    assert sizes(".n{font:600 9px 'Segoe UI'}") == [9.0]
    assert sizes(".n{font:11px/1.4 sans-serif}") == [11.0]
    assert sizes(".n{font-size:12px;font-family:x}") == [12.0]
    assert sizes("Chart.defaults.font.family = 'Segoe UI'") == []
    assert sizes("ticks: { font: { size: 12 } }") == []


# viewBox を固定したまま幅 100% で伸縮させる SVG（#1395）。文字も図の幅に比例して縮むので、
# font-size 11 でも図の幅 340px では 7.2px で描かれ、上の属性の照合では拾えない。
_SCALED_SVG_RE = re.compile(
    r"""<svg\b(?=[^>]*\bviewBox=)(?=[^>]*\bwidth\s*(?::|=\s*["']?)\s*100%)[^>]*>""", re.I)


def test_no_svg_scales_its_text_with_the_container():
    scaled = [
        f"{_name(p)}:{text.count(chr(10), 0, m.start()) + 1}"
        for p in TEMPLATES + STATIC_JS
        for text in [_read(p)]
        for m in _SCALED_SVG_RE.finditer(text)
    ]
    assert not scaled, (
        "幅を測って viewBox を実寸にそろえる（DESIGN.md の 11px の床・#1395）:\n" + "\n".join(scaled))


def test_scaled_svg_detector_catches_the_old_form():
    """測定器の較正: 伸縮する形は拾い、実寸で描く形とアイコンは拾わない。"""
    assert _SCALED_SVG_RE.search(
        '<svg viewBox="0 0 ${W} ${H}" style="width:100%;max-height:160px;display:block">')
    assert _SCALED_SVG_RE.search('<svg width="100%" viewBox="0 0 520 150">')
    assert not _SCALED_SVG_RE.search(
        '<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" style="display:block">')
    assert not _SCALED_SVG_RE.search('<svg width="13" height="13" viewBox="0 0 24 24" fill="none">')
    assert not _SCALED_SVG_RE.search('<svg style="width:100%" height="20">')


def _tooltip_tag_re(cls):
    # class 属性の中の単語として照合する（`term-xxx` のような別のクラスを拾わない）
    return re.compile(rf'<[a-z]+\b[^>]*\bclass="(?:[^"]*\s)?{cls}(?:\s[^"]*)?"[^>]*>')


def test_glossary_tooltips_are_keyboard_reachable():
    for cls in TOOLTIP_CLASSES:
        tags = [
            (_name(p), tag)
            for p in TEMPLATES + STATIC_JS
            for tag in _tooltip_tag_re(cls).findall(_read(p))
        ]
        assert tags, f"`.{cls}` を1つも拾えない（検出の正規表現が実体とずれた）"
        unreachable = [f"{name}: {tag[:80]}" for name, tag in tags if 'tabindex="0"' not in tag]
        assert not unreachable, "\n".join(unreachable)
        # ホバーで開く規則ごとにフォーカスを並べる。ファイルのどこかに `:focus::after` があるかだけを見ると、
        # @starting-style（フェードの開始）側に残った1つで、開く規則から外しても通ってしまう（#893 で実測）
        for path in TEMPLATES:
            text = _read(path)
            if f".{cls}::after{{" not in text:
                continue
            hover_rules = [s.strip() for s in _SELECTOR_LIST_RE.findall(text) if f".{cls}:hover::after" in s]
            assert hover_rules, f"{_name(path)}: `.{cls}:hover::after` の規則を拾えない（検出の正規表現が実体とずれた）"
            no_focus = [s for s in hover_rules if f".{cls}:focus::after" not in s]
            assert not no_focus, f"{_name(path)}: `.{cls}` はフォーカスでもツールチップを出す: {no_focus}"


def test_glossary_tooltips_flip_inside_the_page():
    """右端の用語の吹き出しが画面の外へはみ出さない（#888・#893・#1137）。

    位置合わせは common.js の placeTip が 1 つで受け持つ。どのツールチップのクラスも
    (1) common.js の対象に入っていて、(2) CSS が --tip-room で外寸を抑え、.tip-flip で左へ開く。
    片方だけでは効かない（JS が測っても CSS が受けなければ動かず、CSS だけでは誰も印を付けない）。
    """
    common = _read(next(p for p in STATIC_JS if _name(p) == "common.js"))
    m = re.search(r"const TIP_SELECTOR = '([^']+)'", common)
    assert m, "common.js の TIP_SELECTOR を拾えない（検出の正規表現が実体とずれた）"
    selectors = {s.strip() for s in m.group(1).split(",")}
    # 複製に戻さない: placeTip は common.js だけに置く
    dup = [_name(p) for p in STATIC_JS if _name(p) != "common.js" and "function placeTip" in _read(p)]
    assert not dup, f"placeTip が common.js 以外にもある（複製は片方だけ直って食い違う）: {dup}"
    for cls in TOOLTIP_CLASSES:
        assert f".{cls}" in selectors, f"`.{cls}` が common.js の TIP_SELECTOR に無い"
        styled = [p for p in TEMPLATES if f".{cls}::after{{" in _read(p)]
        assert styled, f"`.{cls}::after` を持つ画面を拾えない"
        for path in styled:
            text = _read(path)
            assert "max-width:min(280px,var(--tip-room,280px))" in text, \
                f"{_name(path)}: `.{cls}::after` の max-width が --tip-room を受けない"
            assert f".{cls}.tip-flip::after{{left:auto;right:calc(0px - var(--tip-shift,0px))}}" in text, \
                f"{_name(path)}: `.{cls}.tip-flip::after` の規則が無い（左へ開けない）"
            script = re.search(r'<script src="/static/js/common\.js[^"]*"></script>', text)
            assert script, f"{_name(path)}: common.js を読み込んでいない（placeTip が動かない）"


def test_pages_that_raise_toasts_style_them():
    js = {_name(p): _read(p) for p in STATIC_JS}
    callers = []
    for path in TEMPLATES:
        text = _read(path)
        if any(_NOTIF_CALL_RE.search(js.get(src, "")) for src in _SCRIPT_RE.findall(text)):
            callers.append(_name(path))
            missing = [s for s in NOTIF_CSS_SELECTORS if s not in text]
            assert not missing, f"{_name(path)} は showNotif を呼ぶがトーストの CSS が無い: {missing}"
    assert callers, "showNotif を呼ぶ画面を1つも拾えない（検出の正規表現が実体とずれた）"


# ── 分析画面のキーボード・読み上げ・ライトテーマの対比（#1176）────────────────────────────
# どれも破っても画面は壊れず、マウスと目で使う人には違いが見えない。

_ANALYSIS_HTML = os.path.join(BASE_DIR, "templates", "analysis.html")
_ANALYSIS_JS = os.path.join(BASE_DIR, "static", "js", "analysis.js")

# JS が組み立てる inline style の中の直書きの色。トークン（var(--…)）ならテーマに追随するが、
# 直書きはライトテーマの白地で読めなくなる（#c084fc は白地で約 2.6:1 だった）。
_JS_INLINE_HEX_RE = re.compile(
    r"\b(?:color|background(?:-color)?|border(?:-[a-z]+)*|fill|stroke)\s*:\s*#[0-9a-fA-F]{3,8}\b")
# 色トークンの表などに置いた引用符付きの色の値
_QUOTED_HEX_RE = re.compile(r"""['"]#[0-9a-fA-F]{3,8}['"]""")
_LABEL_RE = re.compile(r"<label\b([^>]*)>(.*?)</label>", re.S)
# カードの題。`toc-section-title`（目次の区切り）は別の部品なので拾わない
_TITLE_TAG_RE = re.compile(r'<(\w+)\b[^>]*\bclass="(?:[^"]* )?section-title[ "]')


def test_js_inline_styles_use_color_tokens():
    hits = [
        f"{_name(p)}:{text.count(chr(10), 0, m.start()) + 1} {m.group(0)}"
        for p in STATIC_JS
        for text in [_read(p)]
        for m in _JS_INLINE_HEX_RE.finditer(text)
    ]
    assert not hits, "JS の inline style は var(--…) のトークンで書く（DESIGN.md）:\n" + "\n".join(hits)


def test_js_inline_hex_detector_catches_the_old_form():
    # 測定器の較正: #1176 で直した形を必ず拾う（正規表現が外れると上のテストが素通りする）
    assert _JS_INLINE_HEX_RE.search('<div style="font-size:15px;font-weight:700;color:#c084fc">')
    assert _JS_INLINE_HEX_RE.search("background:#c084fc;border-radius:0 3px 3px 0")
    assert not _JS_INLINE_HEX_RE.search("color:var(--accent-text)")


# HTML・SVG へ解決後の色を焼き付ける 2 つの形（#1387 で件数を固定し、#1394 で 0 件にした）。
# `cssVar()` は描いた瞬間の値（#rrggbb）を返すので、テーマを切り替えても塗り直されない。HTML に入る色は
# `var(--…)` で書けばブラウザがテーマに合わせて塗り替える（半透明は `color-mix(in srgb, var(--…) N%, transparent)`）。
# `cssVar` が要るのは Chart.js のように値を受け取る所だけ（`onThemeChange` で作り直す）。
# 変数に入れてから `${col}` で埋め込む形は静的には拾えないので、DESIGN.md の規則で止める。
_JS_BAKED_TOKEN_RE = re.compile(r"\$\{[^{}]*?\bcssVar(?:Alpha)?\(")
_JS_STYLE_ASSIGN_TOKEN_RE = re.compile(r"\.style\.[A-Za-z]+\s*=\s*[^;\n]*\bcssVar(?:Alpha)?\(")


def _hits(regex):
    return [f"{_name(p)}:{text.count(chr(10), 0, m.start()) + 1} {m.group(0)[:80]}"
            for p in STATIC_JS
            for text in [_read(p)]
            for m in regex.finditer(text)]


def test_js_does_not_bake_token_colors_into_templates():
    hits = _hits(_JS_BAKED_TOKEN_RE)
    assert not hits, ("テンプレート文字列へ ${cssVar(…)} で色を焼き込まない。HTML・SVG の色は var(--…) で書く"
                      "（DESIGN.md・#1394）:\n" + "\n".join(hits))


def test_js_does_not_assign_resolved_token_colors_to_style():
    hits = _hits(_JS_STYLE_ASSIGN_TOKEN_RE)
    assert not hits, ("element.style へ cssVar(…) の値を代入しない。'var(--…)' を代入する"
                      "（DESIGN.md・#1394）:\n" + "\n".join(hits))


def test_style_assign_detector_catches_the_assignment_forms():
    # 測定器の較正: 単独・三項演算子・空白なしの代入を拾い、var(--…) の代入とグラフの既定色は拾わない
    assert _JS_STYLE_ASSIGN_TOKEN_RE.search("badge.style.color     = cssVar('--text-secondary');")
    assert _JS_STYLE_ASSIGN_TOKEN_RE.search("el.style.background = ok ? cssVar('--status-good') : cssVar('--status-bad');")
    assert _JS_STYLE_ASSIGN_TOKEN_RE.search("document.getElementById('s-api').style.color=cssVar('--status-good');")
    assert not _JS_STYLE_ASSIGN_TOKEN_RE.search("badge.style.color = 'var(--status-good)';")
    assert not _JS_STYLE_ASSIGN_TOKEN_RE.search("Chart.defaults.color = cssVar('--text-secondary');")


def test_baked_token_detector_catches_the_embedding_forms():
    # 測定器の較正: 直接・三項演算子の中・半透明の3つの形を拾い、var(--…) と描画前の解決（グラフの既定色）は拾わない
    assert _JS_BAKED_TOKEN_RE.search("""<text fill="${cssVar('--text')}">""")
    assert _JS_BAKED_TOKEN_RE.search("color:${ok ? cssVar('--val-up') : cssVar('--val-down')}")
    assert _JS_BAKED_TOKEN_RE.search("background:${cssVarAlpha('--accent', .2)}")
    assert not _JS_BAKED_TOKEN_RE.search("color:var(--text-muted)")
    assert not _JS_BAKED_TOKEN_RE.search("Chart.defaults.color = cssVar('--text-secondary');")


def test_js_has_no_hex_color_values():
    # 色の表（例: MRR_COEF_COLOR_TOKENS）やグラフの系列色もトークン名で持ち、cssVar() で描く直前に解決する。
    # 直書きはダーク向けの値のままライトで塗られる（企業詳細のグラフ・#1266）。
    hits = [f"{_name(p)}:{text.count(chr(10), 0, m.start()) + 1} {m.group(0)}"
            for p in STATIC_JS
            for text in [_read(p)]
            for m in _QUOTED_HEX_RE.finditer(text)]
    assert not hits, "\n".join(hits)


# 数値で直書きした rgb(…)／rgba(…)（#1396）。分析画面のグラフの格子線は白の 5% で、ライトの白地では消えていた。
# 半透明はトークンから作る: グラフは cssVarAlpha('--…', α)、HTML は color-mix(in srgb, var(--…) N%, transparent)、
# 影は var(--shadow-color)。cssVarAlpha が組み立てる `rgba(${…})` は数字で始まらないので拾わない。
_JS_RGB_LITERAL_RE = re.compile(r"rgba?\(\s*\d+\s*,\s*\d+\s*,\s*\d+")


def test_js_has_no_rgb_literals():
    hits = _hits(_JS_RGB_LITERAL_RE)
    assert not hits, ("JS に rgb/rgba の数値を直書きしない。cssVarAlpha・color-mix・var(--shadow-color) で"
                      "トークンから作る（DESIGN.md・#1396）:\n" + "\n".join(hits))


def test_rgb_literal_detector_catches_the_old_forms():
    # 測定器の較正: グラフの格子線・影・空白入りを拾い、cssVarAlpha の組み立てとトークンの半透明は拾わない
    assert _JS_RGB_LITERAL_RE.search("grid:{color:'rgba(255,255,255,0.05)'}")
    assert _JS_RGB_LITERAL_RE.search("boxShadow: '0 2px 8px rgba(0,0,0,.25)'")
    assert _JS_RGB_LITERAL_RE.search("background:rgba(124, 58, 237, 0.14)")
    assert _JS_RGB_LITERAL_RE.search("color:'rgb(15,23,42)'")
    assert not _JS_RGB_LITERAL_RE.search(
        "return `rgba(${parseInt(m[1], 16)},${parseInt(m[2], 16)},${parseInt(m[3], 16)},${alpha})`;")
    assert not _JS_RGB_LITERAL_RE.search("borderColor: cssVarAlpha('--text', 0.9)")


# グラフはテーマを切り替えたら描き直す（分析画面 #1396・企業画面 #1401）。Chart.js のグラフは作った時点の色
# （cssVar の値）を持つので、`new Chart(` を含む関数は `new Chart(` より前で `_keepRepaint(`（common.js）に
# 「最後の引数で描き直す手順」を登録し、`onThemeChange` が `_repaintCharts()` で呼び直す。登録を忘れたグラフは、
# 切り替えても前のテーマの色のまま。値はグラフを描く関数の最低数（区切りの正規表現が外れていないかも見る）。
CHART_PAGES = {"analysis.js": 5, "company.js": 15}
_TOP_FUNCTION_RE = re.compile(r"^(?:async\s+)?function\s+(\w+)\s*\(", re.M)


def _chart_functions(text):
    """`new Chart(` を含むトップレベルの関数の (名前, 本文)。本文は次のトップレベルの function の手前まで。"""
    starts = list(_TOP_FUNCTION_RE.finditer(text))
    out = []
    for m, nxt in zip(starts, starts[1:] + [None]):
        body = text[m.start():nxt.start() if nxt else len(text)]
        if "new Chart(" in body:
            out.append((m.group(1), body))
    return out


def test_every_page_with_charts_is_listed():
    with_charts = {_name(p) for p in STATIC_JS if "new Chart(" in _read(p)}
    assert with_charts == set(CHART_PAGES), f"グラフを持つ JS を CHART_PAGES に足す: {sorted(with_charts)}"


@pytest.mark.parametrize("page", sorted(CHART_PAGES))
def test_every_chart_registers_a_repaint(page):
    text = _read(next(p for p in STATIC_JS if _name(p) == page))
    charts = _chart_functions(text)
    assert len(charts) >= CHART_PAGES[page], (
        f"グラフを描く関数が見つからない（区切りの正規表現が外れた？）: {[n for n, _ in charts]}")
    missing = [name for name, body in charts
               if "_keepRepaint(" not in body or body.index("_keepRepaint(") > body.index("new Chart(")]
    assert not missing, ("グラフを描く関数は new Chart( より前で _keepRepaint( に描き直しを登録する"
                         "（テーマを切り替えたら描き直すため・#1396・#1401）: " + ", ".join(missing))
    on_theme = re.search(r"window\.onThemeChange\s*=\s*function\s*\(\)\s*\{(.*?)\n\};", text, re.S)
    assert on_theme and "_repaintCharts()" in on_theme.group(1), "onThemeChange が _repaintCharts() を呼んでいない"


def test_chart_function_splitter_finds_each_function():
    # 測定器の較正: 2 つ目の関数の new Chart は 2 つ目にだけ数え、async function も区切りにする
    src = ("function a(){\n  _keepRepaint('a', () => a());\n  x = new Chart(c, {});\n}\n"
           "async function b(){\n  y = new Chart(c, {});\n}\nfunction c(){ return 1; }\n")
    assert [n for n, _ in _chart_functions(src)] == ["a", "b"]


# テーマ切替（`onThemeChange`）では API を取り直さない（#1397）。HTML・SVG の色は var(--…) なので
# ブラウザが塗り替え、Chart.js のグラフは描いた時点の引数で描き直せる。取り直すと、切り替えるたびに
# 本番では写しの DB へ問い合わせが走る。例外は理由と issue を書いて足す（空の理由は不可）。
_ON_THEME_RE = re.compile(r"window\.onThemeChange\s*=(?!=)\s*(function\s*\(\)\s*\{.*?\n\};|[^;\n]+;)", re.S)
_REFETCH_CALL_RE = re.compile(r"\b(?:apiFetch|fetch\w*|load\w*)\b")
THEME_CHANGE_REFETCH_EXEMPT: dict[str, str] = {}  # 企業画面の例外は #1401 で外した


def _theme_change_refetches(text):
    return [m.group(0) for h in _ON_THEME_RE.finditer(text) for m in _REFETCH_CALL_RE.finditer(h.group(1))]


def test_theme_change_does_not_refetch():
    found = {_name(p): calls for p in STATIC_JS
             for calls in [_theme_change_refetches(_read(p))]
             if calls and _name(p) not in THEME_CHANGE_REFETCH_EXEMPT}
    assert not found, f"onThemeChange が API を取り直している（色は var(--…)・グラフは描き直しで足りる・#1397）: {found}"
    for name, reason in THEME_CHANGE_REFETCH_EXEMPT.items():
        assert reason.startswith("exempt: ") and reason.strip() != "exempt:", f"{name} の例外に理由が無い"
        # 直したのに例外が残ると、次の取り直しを見逃す
        assert _theme_change_refetches(_read(next(p for p in STATIC_JS if _name(p) == name))), (
            f"{name} はもう取り直していない。THEME_CHANGE_REFETCH_EXEMPT から外す")


def test_theme_change_refetch_detector_catches_both_forms():
    """測定器の較正: 関数を渡す形と関数の本文の両方を拾い、描き直しと呼び出し側は拾わない。"""
    assert _theme_change_refetches("window.onThemeChange = loadStats;\n") == ["loadStats"]
    assert _theme_change_refetches(
        "window.onThemeChange = function(){\n  _repaintCharts();\n  fetchModelStatus();\n};\n") == ["fetchModelStatus"]
    assert _theme_change_refetches(
        "window.onThemeChange = function(){\n  if (window.Chart){\n    Chart.defaults.color = cssVar('--x');\n"
        "  }\n  _repaintCharts();\n};\n") == []
    assert _theme_change_refetches(
        "if (typeof window.onThemeChange === 'function') window.onThemeChange();\n") == []


# テンプレートの色の直書き（トークンの 2 ブロックとコメントの外）。許されるのは塗りボタンの上の白文字だけ（DESIGN.md）
# 色の値の位置（`:` か `=` の直後）だけを見る。本文の「Issue #513」のような番号は 3 桁の16進と同じ形なので拾わない
_TEMPLATE_HEX_RE = re.compile(r"""[:=]\s*["']?(#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{3}))\b""")
_ALLOWED_TEMPLATE_HEX = {"#fff"}


def _strip_tokens_and_comments(text):
    text = _ROOT_RE.sub("", text)
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return re.sub(r"<!--.*?-->", "", text, flags=re.S)


def test_templates_have_no_hex_colors_outside_the_tokens():
    """SVG の stroke/fill・inline style の background/color も var(--…) で書く（#1266）。
    ダーク向けの値の直書きは、ライトの白地で濃い塊や読めない文字になる。"""
    hits = []
    for path in TEMPLATES:
        text = _strip_tokens_and_comments(_read(path))
        for m in _TEMPLATE_HEX_RE.finditer(text):
            if m.group(1).lower() in _ALLOWED_TEMPLATE_HEX:
                continue
            before = text[max(0, m.start() - 12):m.start() + 1]
            if re.search(r'(?:href|id|for|aria-controls|data-[\w-]+)=$', before):   # ページ内リンク等
                continue
            line = text[text.rfind("\n", 0, m.start()) + 1:text.find("\n", m.end())]
            hits.append(f"{_name(path)}: {m.group(1)} {' '.join(line.split())[:100]}")
    assert not hits, "色は var(--…) のトークンで書く（DESIGN.md）:\n" + "\n".join(hits)


def test_template_hex_detector_catches_the_old_form():
    # 測定器の較正: #1266 で直した形を必ず拾い、トークンの定義とコメントは拾わない
    old = '<div class="nav-card-icon" style="background:#3f2d0b"><svg stroke="#fcd34d"></svg></div>'
    assert len(_TEMPLATE_HEX_RE.findall(_strip_tokens_and_comments(old))) == 2
    assert not _TEMPLATE_HEX_RE.search(_strip_tokens_and_comments(":root{--bg:#0f1117;}/* #888 */<!-- #423 -->"))


def test_chart_series_tokens_read_on_cards():
    """グラフの系列色（--chart-*）は線・棒の色であり、グラフの注記の色見本の文字にも使う。
    両テーマで持ち上げた面（--bg-elevated＝グラフのカード）に対して AA（4.5:1）以上（#1266）。"""
    failures, seen = [], 0
    for path in TEMPLATES:
        for sel, tokens in _root_blocks(_read(path)).items():
            for name, value in tokens.items():
                if not name.startswith("--chart-"):
                    continue
                seen += 1
                ratio = contrast(value, tokens["--bg-elevated"])
                if ratio < AA_TEXT:
                    failures.append(f"{_name(path)} {sel} {name} {value}: {ratio:.2f}")
    assert seen, "--chart-* のトークンを拾えない"
    assert not failures, "\n".join(failures)


# ラベルを照合する画面 → `<label>` を持つファイル（先頭がテンプレート）。収集画面は #1186 で足した
# （collection.js は `<label>` を組み立てない）
_LABEL_SCREENS = {
    "analysis": (_ANALYSIS_HTML, _ANALYSIS_JS),
    "collection": (os.path.join(BASE_DIR, "templates", "collection.html"),),
}


@pytest.mark.parametrize("screen", sorted(_LABEL_SCREENS))
def test_labels_name_their_field(screen):
    """`<label>` は for で入力欄と結ぶか、入力欄を中に含む（無いと読み上げで「textbox」としか読まれない）。"""
    unbound = []
    for path in _LABEL_SCREENS[screen]:
        text = _read(path)
        labels = _LABEL_RE.findall(text)
        assert labels, f"{_name(path)}: <label> を1つも拾えない（検出の正規表現が実体とずれた）"
        for attrs, inner in labels:
            if "for=" in attrs or re.search(r"<(?:input|select|textarea)\b", inner):
                continue
            unbound.append(f"{_name(path)}: <label{attrs}>{inner[:40]}")
    assert not unbound, "\n".join(unbound)


@pytest.mark.parametrize("screen", sorted(_LABEL_SCREENS))
def test_label_for_targets_exist(screen):
    """静的な `<label for>` の行き先の id が同じテンプレートにある（id の書き換えで黙って外れる）。"""
    text = _read(_LABEL_SCREENS[screen][0])
    targets = re.findall(r'<label\b[^>]*\bfor="([^"]+)"', text)
    assert targets, "テンプレートの <label for> を拾えない"
    missing = [t for t in targets if f'id="{t}"' not in text]
    assert not missing, missing


def test_card_titles_are_headings():
    """カードの見出しは h2（小見出しは h3）。div のままだと見出しで移動できない。全画面を見る（#1544）。"""
    tags = {_name(p): set(_TITLE_TAG_RE.findall(_read(p))) for p in TEMPLATES + STATIC_JS}
    assert not {name: t - {"h2", "h3"} for name, t in tags.items() if t - {"h2", "h3"}}, "カードの題は h2・h3 で書く"
    # 題を持つ画面を拾えている（正規表現が外れると、上の照合が空で通る）
    assert {n for n, t in tags.items() if "h2" in t} >= {
        "analysis.html", "analysis.js", "batches.html", "collection.html", "collection.js",
        "dashboard.html", "db.html", "morning.html"}


def test_title_detector_catches_the_old_forms():
    # 測定器の較正: #1176・#1544 で直した形を拾い、目次の区切りは拾わない
    assert _TITLE_TAG_RE.findall('<div class="section-title" style="margin-bottom:0">') == ["div"]
    assert _TITLE_TAG_RE.findall('<summary class="section-title" id="fresh-summary">') == ["summary"]
    assert not _TITLE_TAG_RE.findall('<div class="toc-section-title">第1部</div>')


def test_sort_headers_are_buttons():
    """並べ替えの見出しは、押せる所をボタンにする（`th` に直接付けるとキーボードで押せない・#1542・#1544）。"""
    pages = {}
    for path in TEMPLATES:
        text = _read(path)
        assert not re.search(r"<th\b[^>]*\bdata-click=", text), f"{_name(path)}: th に直接クリックを付けている"
        heads = re.findall(r'<th class="sortable"[^>]*>(.*?)</th>', text, flags=re.S)
        for head in heads:
            assert re.match(r'<button type="button" class="th-sort"[^>]*>[^<]+<span aria-hidden="true">↕</span></button>$', head), head
        if heads:
            pages[_name(path)] = len(heads)
            assert ".th-sort{" in text and ".th-sort:focus-visible{" in text, f"{_name(path)}: 部品の CSS が無い"
    assert set(pages) == {"analysis.html", "collection.html"}, pages


def test_late_text_is_announced():
    """読み込みの後で出る判定と鮮度は、読み上げにも伝える（#1544）。"""
    morning, home = (_read(os.path.join(BASE_DIR, "templates", f"{n}.html")) for n in ("morning", "dashboard"))
    assert re.search(r'<div class="verdict verdict-loading" id="verdict" role="status">', morning)
    assert re.search(r'<div class="stat-card" id="card-freshness" role="status">', home)
    # バナーは display:none から現れる。現れる要素そのものに付けると伝わらないので、常にある外側に付ける
    assert re.search(r'<div role="status">\s*<div class="update-banner" id="update-banner">', home)


def test_analysis_skip_link_reaches_the_main_content():
    text = _read(_ANALYSIS_HTML)
    m = re.search(r'<a class="skip-link" href="#([\w-]+)">', text)
    assert m, "本文へのスキップリンクが無い（ナビ 8・サイドバー 12 を Tab で抜ける必要がある）"
    assert re.search(rf'<main\b[^>]*\bid="{m.group(1)}"', text), "スキップリンクの行き先が main に無い"
    assert ".skip-link:focus{" in text, "スキップリンクがフォーカスで現れない"
    # 本文より前（ナビより前）に置く。後ろに置くと Tab で先にナビを抜けることになる
    assert text.index('class="skip-link"') < text.index('<nav class="gnav">')


def test_analysis_sidebar_marks_the_current_tab():
    js = _read(_ANALYSIS_JS)
    body = js[js.index("function showTab("):]
    body = body[:body.index("\n}\n")]
    assert "setAttribute('aria-current', 'true')" in body, "現在のタブが色だけで示されている"
    assert "removeAttribute('aria-current')" in body, "前のタブの aria-current が残る"


def test_analysis_tab_click_reaches_the_content_on_narrow_screens():
    """狭い幅（サイドバーが本文の上に積まれる）でタブを押したら本文の先頭へ移す。URL で開いた最初の表示では
    動かさない（#1265）。移さないと押した結果が画面の外に出て、何も起きなかったように見える。"""
    js = _read(_ANALYSIS_JS)
    html = _read(_ANALYSIS_HTML)
    m = re.search(r"const NARROW_LAYOUT_MQ = '([^']+)';", js)
    assert m, "NARROW_LAYOUT_MQ を拾えない"
    assert f"@media {m.group(1)}{{" in html, "JS の幅の判定が CSS のサイドバーの積み替えと食い違う"
    body = js[js.index("function showTab("):]
    body = body[:body.index("\n}\n")]
    assert "function showTab(t, initial)" in body
    assert "initial !== true && window.matchMedia(NARROW_LAYOUT_MQ).matches" in body
    assert "getElementById('analysis-main')" in body and "scrollIntoView" in body
    assert "showTab(startTab, true);" in js, "最初の表示でも画面が動く"


def test_analysis_sidebar_sticks_on_desktop():
    """デスクトップ幅ではサイドバーを画面に貼り付け、長いタブの下からでも届くようにする（#1265）。
    狭い幅（上に積まれる）では貼り付けない（本文を覆う）。中身が画面より長いときはサイドバーの中でスクロールする。"""
    html = _read(_ANALYSIS_HTML)
    m = re.search(r"@media \(min-width: 769px\)\{\s*\.sidebar\{([^}]*)\}", html)
    assert m, "デスクトップ幅の .sidebar の指定を拾えない"
    for decl in ("position:sticky", "top:0", "max-height:100vh", "overflow-y:auto"):
        assert decl in m.group(1), decl
    narrow = html[html.index("@media (max-width: 768px){"):]
    narrow = narrow[:narrow.index("\n}\n")]
    assert "sticky" not in narrow


def test_analysis_result_rows_have_keyboard_entry_and_company_links():
    """M-2/M-3/M-6 の結果の行: 詳細はボタンで開け、銘柄名は企業詳細へのリンク（M-1 の表と同じ）。"""
    js = _read(_ANALYSIS_JS)
    for click in ("_rrSelectRow", "_dlmSelectRow"):
        assert re.search(rf'_rowDetailBtn\([^;]*data-click="{click}"', js, re.S), \
            f"{click} を開くボタンが無い（行のクリックはマウス専用）"
    assert 'class="row-detail"' in js and ".row-detail{" in _read(_ANALYSIS_HTML)
    assert js.count("_companyLink(r.edinet_code, name)") >= 2, "M-2/M-6 と M-3 の銘柄名がリンクになっていない"
    # 行の中のリンクは行の data-click を起こさない（企業詳細を開くたびに詳細パネルも開いてしまう）
    # （動きは tests/test_page_shared_js.py が確かめる）
    common = _read(os.path.join(BASE_DIR, "static", "js", "common.js"))
    assert "closest('a[href]')" in common[common.index("function _callDataHandler("):][:800]


_RANGE_RE = re.compile(r'<input\b[^>]*\btype="range"[^>]*>', re.S)
_ID_RE = re.compile(r'\bid="([^"]+)"')


def test_every_range_input_has_a_bound_label():
    """スライダー（range）は `<label for>` で名前を持つ（JS が組み立てるものも・#1263）。

    名前が無いと読み上げは値（例「1」）しか読まず、どの指標の重みか分からない。
    `<label>` の照合（test_labels_name_their_field）はラベルの側から見るので、ラベルの無い欄は拾えない。
    """
    found, unbound = 0, []
    for path in TEMPLATES + STATIC_JS:
        text = _read(path)
        for tag in _RANGE_RE.findall(text):
            found += 1
            m = _ID_RE.search(tag)
            if not m or f'for="{m.group(1)}"' not in text:
                unbound.append(f"{_name(path)}: {' '.join(tag.split())[:80]}")
    assert found >= 2, "range 入力を拾えない（検出の正規表現が実体とずれた）"
    assert not unbound, "\n".join(unbound)
