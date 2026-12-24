"""学習パネルを作る所（`build_snapshots` の呼び出し元）が、本番の財務の前処理を通すかを必ず決める（#1572）。

本番の M-2 / M-6 は `build_snapshots` の前に `production_fin_inputs` を通す。通し忘れてもエラーにならず、本番と違う
パネルのもっともらしい数字が出る（#1058 は M-4 の中、#1460 は計測 3 本で起きた）。呼び出し元を増やしたら下の
`CALLERS` へ 1 行足す。通さないなら `exempt: 理由` を書く。

見られないもの: 別の変数へ入れてから呼ぶ形（`orig = macro_ensemble.build_snapshots`）。今あるのは M-4 の呼び出しを
包んで結果を横取りする計測（`scripts/measure_label_audit.py`・`measure_delisting_redesign.py`）で、引数は M-4 が渡す。
"""
import ast
import pathlib

import pytest

from tests.panel_models import PANEL_MODELS

ROOT = pathlib.Path(__file__).resolve().parents[1]
PRODUCTION = "production"      # `production_fin_inputs` を通し、3 つ目の戻り値を `**` で渡す

# "ファイル::関数" → PRODUCTION か "exempt: 理由"
CALLERS = {
    "plugins/macro_gbdt.py::execute": PRODUCTION,
    "plugins/macro_enet.py::execute": PRODUCTION,
    "plugins/macro_transformer.py::execute": PRODUCTION,
    "plugins/macro_ensemble.py::_m2_build": PRODUCTION,
    "scripts/candidate_bakeoff.py::build_panel": PRODUCTION,
    "scripts/macro_feature_bakeoff.py::_build": PRODUCTION,
    "scripts/measure_strict_binding.py::main": PRODUCTION,
    "plugins/macro_risk_return.py::execute": "exempt: 本番の M-1 は元の値を使う",
    "plugins/macro_risk_return.py::_build_snapshots": "exempt: M-1 の構築を包んだだけの関数（使うのはテストだけ）",
    "plugins/macro_ensemble.py::_m1_build": "exempt: M-4 の中の M-1。本番の M-1 と同じく元の値を使う",
    "recommend_factor_premia.py::build_period_panel": "exempt: ファクタープレミアの推定は元の値を使う",
    "macro_beta_inference.py::build_panel": "exempt: 財務の列を使わない（fin_features=[]）",
    "scripts/momentum_gate.py::_build": "exempt: 前処理を 1 つずつ入れ替えて測る道具なので、自分で組み立てる",
}
# 前処理の部品を直接呼んでよい所。パネルを作る所は `production_fin_inputs` を呼ぶ（部品を並べて書くと 1 つ抜ける）。
DIRECT_PART_CALLERS = {
    "plugins/macro_snapshots.py::production_fin_inputs": "exempt: 部品をまとめる本体",
    "prediction_snapshots.py::_read_baseline": "exempt: パネルを作らず、財務の 3 指標だけを読む",
}


def _sources():
    """本番と計測の Python（テストは除く）。隠しフォルダ・venv は中の別のコードを拾うので見ない。"""
    paths = [*ROOT.glob("*.py")]
    for d in ROOT.iterdir():
        if d.is_dir() and not d.name.startswith(".") and d.name not in {"tests", "venv", "node_modules"}:
            paths += d.rglob("*.py")
    return {p.relative_to(ROOT).as_posix(): p.read_text(encoding="utf-8") for p in paths}


def _calls(source: str, names: set[str]) -> list[tuple[str, ast.Call]]:
    """`names` の関数を呼ぶ所を `(囲む関数の名前, 呼び出し)` で返す。`ms.f()` と `import f as g` も拾う。"""
    tree = ast.parse(source)
    aliases = names | {a.asname for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
                       for a in n.names if a.name in names and a.asname}
    found: list[tuple[str, ast.Call]] = []

    def visit(node, func):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func = node.name
        if isinstance(node, ast.Call):
            f = node.func
            if (isinstance(f, ast.Name) and f.id in aliases) or (isinstance(f, ast.Attribute) and f.attr in names):
                found.append((func, node))
        for child in ast.iter_child_nodes(node):
            visit(child, func)

    visit(tree, "<module>")
    return found


def _callers_of(sources: dict[str, str], *names: str) -> dict[str, list[ast.Call]]:
    out: dict[str, list[ast.Call]] = {}
    for path, src in sources.items():
        if any(n in src for n in names):
            for func, call in _calls(src, set(names)):
                out.setdefault(f"{path}::{func}", []).append(call)
    return out


@pytest.fixture(scope="module")
def sources():
    return _sources()


@pytest.fixture(scope="module")
def panel_calls(sources):
    return _callers_of(sources, "build_snapshots")


def test_every_caller_is_listed(panel_calls):
    assert set(panel_calls) == set(CALLERS), (
        "build_snapshots の呼び出し元と CALLERS が違う。本番と同じパネルなら production_fin_inputs を通して PRODUCTION、"
        "通さないなら exempt: 理由 を書く")


def test_exempt_entries_have_a_reason():
    for where, how in [*CALLERS.items(), *DIRECT_PART_CALLERS.items()]:
        assert how == PRODUCTION or how.removeprefix("exempt:").strip() not in ("", how), where


@pytest.mark.parametrize("where", sorted(w for w, how in CALLERS.items() if how == PRODUCTION))
def test_production_callers_pass_every_production_input(where, sources, panel_calls):
    """前処理を呼ぶだけでなく、結果の引数を `**` で渡す（名指しで渡すと、次に増えた引数が届かない）。"""
    path = where.split("::")[0]
    assert _calls(sources[path], {"production_fin_inputs"}), f"{path} が production_fin_inputs を呼んでいない"
    for call in panel_calls[where]:
        kwargs = [k.arg for k in call.keywords]
        assert None in kwargs, f"{where} が production_fin_inputs の引数を ** で渡していない"
        assert "value_sources" not in kwargs, f"{where} が前処理の引数を名指しで渡している"


def test_the_parts_are_not_called_one_by_one(sources):
    assert set(_callers_of(sources, "apply_fin_fill", "value_sources_for")) == set(DIRECT_PART_CALLERS)


def test_the_shared_panel_models_are_the_same_list():
    """`PANEL_MODELS`（前処理が届くことを動かして確かめるモデル）に、本番の前処理を通すモデルが全部入っている。

    M-4 は execute ではなくレグの構築で通すので、tests/test_macro_ensemble.py と test_value_asof.py が別に確かめる。
    """
    models = {w.split("/")[1].split(".")[0] for w, how in CALLERS.items()
              if how == PRODUCTION and w.startswith("plugins/")}
    assert models - {"macro_ensemble"} == set(PANEL_MODELS)


class TestScanner:
    """数え方そのもの。拾えない形があると、一覧に無い呼び出し元が増えても通ってしまう。"""

    @pytest.mark.parametrize("src", [
        "def f():\n    build_snapshots(1)",
        "def f():\n    ms.build_snapshots(1)",
        "from plugins.macro_snapshots import build_snapshots as bs\ndef f():\n    bs(1)",
        "async def f():\n    x = [build_snapshots(1) for _ in y]",
    ])
    def test_finds_the_call(self, src):
        assert [func for func, _c in _calls(src, {"build_snapshots"})] == ["f"]

    def test_ignores_comments_strings_and_other_names(self):
        src = '"""build_snapshots(1)"""\n# build_snapshots(1)\nself._build_snapshots(1)\n_build_snapshots_impl(1)\n'
        assert _calls(src, {"build_snapshots"}) == []
