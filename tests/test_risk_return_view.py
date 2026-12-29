"""分析画面のリスク-リターン散布図と、その並び（U = μ − λR）の答えを確かめる（#1619）。

散布図のコードは M-1 用・M-2/M-6/M-7 の共用・M-3 用の 3 本に分かれていたのを 1 本にまとめた。
関数名ではなく画面の入口（`renderMacro*`）を呼び、出てきた表とグラフの中身を、定義から Python で
計算した答えと比べる。
"""
from __future__ import annotations

import json
import re

import pytest

from tests import page_js

# 画面の JS を丸ごと読み込むための、最小限のブラウザの代役。`PARAMS` は設定フォームの値、
# `CHARTS` は描かれたグラフ（canvas の id → 設定）。それ以外の要素は、呼ばれたら空の物を返す。
_DOM = """
let READY = false;
const PARAMS = {}, EL = {}, CHARTS = {}, LISTENERS = {};
const makeEl = id => ({ id, innerHTML: '', textContent: '', value: '', style: {}, dataset: {}, options: [],
  classList: { add(){}, remove(){}, contains: () => false, toggle(){} },
  querySelector: () => null, querySelectorAll: () => [], appendChild(){}, insertAdjacentElement(){},
  scrollIntoView(){}, focus(){}, parentElement: null });
const document = {
  addEventListener: (type, fn) => { (LISTENERS[type] = LISTENERS[type] || []).push(fn); },
  getElementById: id => {
    if (!READY) return null;
    if (id.startsWith('param-')) return id in PARAMS ? { id, value: String(PARAMS[id]), options: [] } : null;
    return EL[id] || (EL[id] = makeEl(id));
  },
  querySelector: () => null, querySelectorAll: () => [], createElement: () => makeEl(''),
  documentElement: { dataset: {}, getAttribute: () => null, setAttribute(){} }, body: makeEl('body'),
};
const location = { hash: '', search: '', pathname: '/analysis' };
const window = { addEventListener(){}, location, matchMedia: () => ({ matches: false, addEventListener(){} }) };
const localStorage = { getItem: () => null, setItem(){} };
const getComputedStyle = () => ({ getPropertyValue: () => '#123456' });
globalThis.fetch = () => new Promise(() => {});
globalThis.setInterval = () => 0;   // 画面の定期更新が残ると Node.js が終わらない
class Chart { constructor(canvas, cfg) { CHARTS[canvas.id] = cfg; } destroy(){} }
Chart.Ticks = { formatters: { logarithmic: (v, i) => i % 2 ? '' : String(v) } };   // 本物と同じく間引く
"""

_COLLECT = """
READY = true;
window.Chart = Chart;
const later = ms => new Promise(done => setTimeout(done, ms));
const fire = (type, target) => LISTENERS[type].forEach(fn => fn({ target: { closest: () => null, ...target } }));
function chartOf(id) {
  const cfg = CHARTS[id];
  if (!cfg) return null;
  const sets = cfg.data.datasets;
  const line = head => sets.find(s => s.label.startsWith(head)).data.map(p => [p.x, p.y]);
  const dots = sets.find(s => s.data.some(p => p._p)).data;
  const tick = (axis, type, v, i) => {
    const cb = (cfg.options.scales[axis].ticks || {}).callback;
    return cb ? cb.call({ type }, v, i, [{}, {}, {}, {}]) : null;
  };
  const label = cfg.options.plugins.tooltip.callbacks.label;
  return {
    front: line('効率的'), anti: line('非効率的'),
    dots: dots.map(p => p._p.edinet_code),
    tips: Object.fromEntries(dots.map(p => [p._p.edinet_code, label({ raw: p, datasetIndex: 0 })])),
    ticks: { x: tick('x', 'linear', 0.2, 1), y: tick('y', 'linear', -0.0125, 1),
             edges: [tick('x', 'linear', 0.02638, 0), tick('x', 'linear', 1.0293, 3)],
             log: [2, 1].map(i => tick('x', 'logarithmic', 0.2, i)) },
    xTitle: cfg.options.scales.x.title.text,
  };
}
"""

# 並びが入力の順と変わり、R の列で答えが変わり、使えない値の社も混ざる組（値はどれも作り物）。
ROWS = [
    # コード, μ, R2, R_macro, R3
    ("E1", 0.10, 0.30, 0.050, 0.20),
    ("E2", 0.25, 0.60, 0.020, 0.40),
    ("E3", 0.18, 0.20, 0.080, 0.10),
    ("E4", -0.05, 0.15, 0.030, 0.15),
    ("E5", -0.20, 0.70, 0.090, 0.35),
    ("E6", 0.02, 0.45, 0.010, None),
    ("E7", 0.05, 0.10, None, 0.12),
    ("E8", None, 0.25, 0.040, 0.12),
    ("E9", -0.10, 0.40, 0.060, 0.22),
]
AXES = {"r2": 2, "r_macro": 3}


def _result(mu_key: str, **extra) -> dict:
    rows = [{"edinet_code": ec, "sec_code": f"{1000 + i}", "company_name": f"会社{ec}", "industry": "業種",
             mu_key: mu, "r2": r2, "r_macro": rm, "r3": r3}
            for i, (ec, mu, r2, rm, r3) in enumerate(ROWS)]
    return {"results": rows, **extra}


def _expected(lam: float, axis: str, gate: float = 0.0) -> dict:
    """定義どおりの答え。フロンティアは「同じかそれ以下のリスクで、同じかそれ以上の μ の社がほかに無い」。"""
    pts = [(r[0], r[1], r[AXES[axis]]) for r in ROWS
           if r[1] is not None and r[AXES[axis]] is not None and (gate <= 0 or r[4] is None or r[4] <= gate)]
    best = [p for p in pts if not any(q is not p and q[2] <= p[2] and q[1] >= p[1] for q in pts)]
    worst = [p for p in pts if not any(q is not p and q[2] >= p[2] and q[1] <= p[1] for q in pts)]
    u = {ec: mu - lam * r for ec, mu, r in pts}
    return {"order": sorted(u, key=lambda ec: -u[ec]), "u": u,
            "front": sorted([r, mu] for _, mu, r in best), "anti": sorted([r, mu] for _, mu, r in worst),
            "mark": {**{p[0]: "★" for p in best}, **{p[0]: "▼" for p in worst}}}


def _show(entry: str, tab: str, chart_id: str, data: dict, params: dict | None = None, after: str = "") -> dict:
    """画面の入口に応答を渡し、表の HTML とグラフの中身を返す。`after` は描いた後に動かす JavaScript。"""
    js = [(page_js.JS_DIR / f).read_text(encoding="utf-8") for f in ("common.js", "analysis.js")]
    form = {f"param-{tab}-{k}": v for k, v in (params or {}).items()}
    return page_js.run("\n".join([
        _DOM, *js, _COLLECT, f"Object.assign(PARAMS, {json.dumps(form)});",
        f"""(async () => {{
          let html = {entry}({json.dumps(data, ensure_ascii=False)});
          await later(5);
          {after}
          console.log(JSON.stringify({{ html, chart: chartOf({json.dumps(chart_id)}) }}));
        }})();"""]))


def _table(html: str) -> list[dict]:
    """銘柄の行ごとの、コードと列の文字。"""
    out = []
    for tr in re.findall(r"<tr\b.*?</tr>", html, re.S):
        ec = re.search(r'href="/company/(E\d+)"', tr)
        if ec:
            cells = [re.sub(r"<[^>]+>", "", td).strip() for td in re.findall(r"<td\b[^>]*>(.*?)</td>", tr, re.S)]
            out.append({"code": ec.group(1), "cells": cells, "tr": tr})
    return out


def _check_chart(chart: dict, want: dict) -> None:
    assert sorted(chart["dots"]) == sorted(want["u"])
    assert chart["front"] == want["front"]
    assert chart["anti"] == want["anti"]


@pytest.mark.parametrize("lam, axis, gate, top_n", [
    (0.0, "r2", 0.0, 30), (1.0, "r2", 0.0, 30), (0.5, "r2", 0.25, 30), (1.0, "r_macro", 0.0, 30),
    (0.3, "r2", 0.0, 3)])
def test_linear_model_order_and_frontier(lam, axis, gate, top_n):
    """M-1: 並び・U・D・フロンティアが定義どおり。件数は表だけを絞り、図は全社を描く。"""
    got = _show("renderMacroRiskReturn", "macro_risk_return", "chart-mrr-bubble", _result("mu_raw"),
                {"lambda_risk": lam, "risk_axis": axis, "r3_gate": gate, "top_n": top_n})
    want = _expected(lam, axis, gate)
    rows = _table(got["html"])
    assert [r["code"] for r in rows] == want["order"][:top_n]
    for r in rows:
        u = want["u"][r["code"]]
        assert float(r["cells"][8]) == pytest.approx(u, abs=6e-5)
        assert float(r["cells"][9]) == pytest.approx(-u, abs=6e-5)
        assert r["cells"][10] == want["mark"].get(r["code"], "")
    _check_chart(got["chart"], want)


@pytest.mark.parametrize("lam", [0.0, 1.0, 3.0])
def test_state_space_model_utility_and_frontier(lam):
    """M-3: 表は応答の順のまま全社を出し、U とフロンティアの印だけを足す（横軸は R_macro に固定）。"""
    got = _show("renderMacroDlm", "macro_dlm", "chart-dlm-bubble", _result("mu"), {"lambda_risk": lam, "top_n": 50})
    want = _expected(lam, "r_macro")
    rows = _table(got["html"])
    assert [r["code"] for r in rows] == [r[0] for r in ROWS]
    for r in rows:
        u = want["u"].get(r["code"])
        assert r["cells"][6] == "-" if u is None else float(r["cells"][6]) == pytest.approx(u, abs=6e-4)
        assert r["cells"][7] == want["mark"].get(r["code"], "")
    _check_chart(got["chart"], want)


def test_state_space_model_keeps_its_own_defaults():
    """M-3 の既定は λ=1.0（ほかのモデルは 0）。応答に λ があればそれに従う。"""
    for extra, lam in (({}, 1.0), ({"lambda_risk": 2.0}, 2.0)):
        got = _show("renderMacroDlm", "macro_dlm", "chart-dlm-bubble", _result("mu", **extra))
        assert f"λ={lam:g}<" in got["html"]
        assert float(_table(got["html"])[0]["cells"][6]) == pytest.approx(0.10 - lam * 0.05, abs=6e-4)


# モデル → 画面の入口・タブ・グラフの id。どれも同じ 1 本のコードで描く。
VIEWS = {
    "M-1": ("renderMacroRiskReturn", "macro_risk_return", "chart-mrr-bubble"),
    "M-2": ("renderMacroGbdt", "macro_gbdt", "chart-mg-bubble"),
    "M-3": ("renderMacroDlm", "macro_dlm", "chart-dlm-bubble"),
    "M-6": ("renderMacroEnet", "macro_enet", "chart-enet-bubble"),
    "M-7": ("renderMacroTransformer", "macro_transformer", "chart-tf-bubble"),
}


def _response(model: str) -> dict:
    data = _result("mu" if model == "M-3" else "mu_raw", mu_rel_center=0.0)
    for r in data["results"]:
        r["mu_rel"] = r.get("mu_raw")
    return data


@pytest.mark.parametrize("model", sorted(VIEWS))
def test_risk_is_shown_as_percent_everywhere(model):
    """リスク（R2・R_macro）は、どのモデルでも表・吹き出し・軸の目盛りが % の形（#1619）。"""
    entry, tab, chart_id = VIEWS[model]
    got = _show(entry, tab, chart_id, _response(model), {"lambda_risk": 0, "risk_axis": "r2", "top_n": 30})
    row = next(r for r in _table(got["html"]) if r["code"] == "E1")          # R2=0.30・R_macro=0.050
    shown = ["5.00%"] if model == "M-3" else ["30.00%", "5.00%"] if model == "M-1" else ["30.00%"]
    assert all(v in row["cells"] for v in shown), row["cells"]
    assert "0.300" not in row["cells"] and "0.050" not in row["cells"]
    tip = "\n".join(got["chart"]["tips"]["E1"])
    assert all(v in tip for v in shown), tip
    assert got["chart"]["ticks"] == {
        "x": "20%", "y": "-1.25%", "edges": ["2.6%", "102.9%"], "log": ["20%", ""]}, "端は丸め、対数軸は間引きに従う"


@pytest.mark.parametrize("model", ["M-1", "M-2", "M-6", "M-7"])
def test_axis_title_follows_the_chosen_risk(model):
    entry, tab, chart_id = VIEWS[model]
    for axis, title in (("r2", "実現ボラ（R2）"), ("r_macro", "マクロ起因リスク（R_macro）")):
        got = _show(entry, tab, chart_id, _response(model), {"risk_axis": axis})
        assert got["chart"]["xTitle"] == title


@pytest.mark.parametrize("model, has_detail", [("M-1", False), ("M-2", True), ("M-6", True), ("M-7", False)])
def test_detail_entry_only_where_there_is_a_detail(model, has_detail):
    """押しても何も開かない「詳細」ボタンと行のクリックを出さない（M-1・M-7 は内訳を持たない）。"""
    entry, tab, chart_id = VIEWS[model]
    html = _show(entry, tab, chart_id, _response(model))["html"]
    assert ("row-detail" in html) is has_detail
    assert ("_rrSelectRow" in html) is has_detail
    assert ("detail-panel" in html) is has_detail


@pytest.mark.parametrize("model", sorted(VIEWS))
def test_form_changes_redraw_without_rerunning(model):
    """λ を動かすと、再計算せずに図と表が描き直る。対数の切替は図だけを描き直す。"""
    entry, tab, chart_id = VIEWS[model]
    prefix = chart_id.split("-")[1]
    got = _show(entry, tab, chart_id, _response(model), {"lambda_risk": 0, "risk_axis": "r_macro", "top_n": 30}, after=f"""
      PARAMS['param-{tab}-lambda_risk'] = 5;
      delete CHARTS['{chart_id}'];
      fire('input', {{ id: 'param-{tab}-lambda_risk' }});
      await later(150);
      if (!CHARTS['{chart_id}']) throw new Error('λ を動かしても図を描き直さない');
      html = EL['dynresult-content-{tab}'].innerHTML;
      fire('change', {{ id: '{prefix}-log-x', checked: true }});
      if (CHARTS['{chart_id}'].options.scales.x.type !== 'logarithmic') throw new Error('対数にならない');
    """)
    want = _expected(5.0, "r_macro")
    rows = _table(got["html"])
    if model == "M-3":
        assert float(rows[0]["cells"][6]) == pytest.approx(want["u"]["E1"], abs=6e-4)
    else:
        assert [r["code"] for r in rows] == want["order"]
