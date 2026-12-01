"""statsmodels は使う子モジュールだけを読む（#1348）。

2026-12-01 01:09 JST の月次 factor_premia は、Smart App Control（SAC）が statsmodels の
`tsa/holtwinters/_exponential_smoothers.pyd` を遮断して exit=1 になった。factor_premia が使うのは
OLS と Newey-West 補正だけなのに、総合入口 `import statsmodels.api` が使わない時系列（tsa）の拡張部品
24 個まで連鎖で読んでいた。statsmodels は 2026-06 から更新しておらず、何か月も読めていた部品の判定が
反転した型（#782）で、deps_smoke でも防げない。**防げるのは使わない部品を読まないことだけ**。

守る境界:

- 本番コードが statsmodels から import してよいのは `ALLOWED_MODULES` だけ（`statsmodels.api` 等の総合入口は不可）
- `ALLOWED_MODULES` を読み、本番と同じ計算（OLS の HAC / HC3・Durbin-Watson・Jarque-Bera）をしても、
  statsmodels の拡張部品（`.pyd` / `.so`）が 1 つも読み込まれない。statsmodels を上げて回帰の部品が
  tsa を読むようになったら、ここが落ちて気づける
- 時系列の部品を本当に使う箇所は `EXEMPT_IMPORTS` に `exempt:` 理由付きで載せる（空理由は不可）

経緯は docs/GOTCHAS.md「ローカルバッチの実行環境」の SAC の節。
"""
from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

from scripts import check_heavy_imports as chi

ROOT = Path(__file__).resolve().parents[1]

# 本番コードが statsmodels から import してよいモジュール。**唯一の源は deps_smoke の `BASE_IMPORTS`**
# （#1350）——使う子モジュールは deps_smoke が先に読むので、両者を別々に持つと片方だけ古くなる。
# 足すなら下の実行テストが「拡張部品を読まない」ことを確かめてくれる（足した瞬間に照合対象へ入る）。
ALLOWED_MODULES: tuple[str, ...] = tuple(
    name for name, _ in chi.BASE_IMPORTS if name.startswith("statsmodels."))

# (リポジトリからの相対パス, import するモジュール) → 理由。時系列の部品を本当に使うので読まないことができない。
EXEMPT_IMPORTS: dict[tuple[str, str], str] = {
    ("plugins/gap_analysis.py", "statsmodels.tsa.arima.model"):
        "exempt: AR(1) の推定（ARIMA）に状態空間の拡張部品を本当に使う。呼ぶのは画面の API"
        "（routers/analysis.py）だけでバッチは通らず、遮断されても except で半減期なしに倒れる",
}

# 走査しない場所（先頭が `.` のフォルダも飛ばす: .git / .claude / .weekly_cache 等）。
SKIP_DIRS = frozenset({"venv", "tests", "node_modules", "__pycache__"})

HINT = ("docs/GOTCHAS.md「ローカルバッチの実行環境」の SAC の節と #1348 を参照。"
        "OLS は `from statsmodels.regression.linear_model import OLS` で読む")


def _production_files():
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT)
        if any(p in SKIP_DIRS or p.startswith(".") for p in rel.parts[:-1]):
            continue
        yield path, rel.as_posix()


def _imports_under(source: str, roots: tuple[str, ...] = ("statsmodels",)) -> list[str]:
    """ソースが `roots` のパッケージから読むモジュール名の一覧。

    `from statsmodels import api` は `statsmodels.api`、`from scipy import stats` は `scipy.stats` と数える。
    関数の中の import も拾う（遅延 import が大半なので）。`tests/test_check_heavy_imports.py` も使う（#1350）。
    """
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name.split(".")[0] in roots]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            top = node.module.split(".")[0]
            if top not in roots:
                continue
            if node.module == top:
                found += [f"{top}.{a.name}" for a in node.names]
            else:
                found.append(node.module)
    return found


def _all_production_imports(roots: tuple[str, ...] = ("statsmodels",)) -> dict[tuple[str, str], int]:
    seen: dict[tuple[str, str], int] = {}
    for path, rel in _production_files():
        text = path.read_text(encoding="utf-8")
        if not any(r in text for r in roots):
            continue
        for mod in _imports_under(text, roots):
            seen[(rel, mod)] = seen.get((rel, mod), 0) + 1
    return seen


class TestImportParser:
    def test_reads_every_spelling_of_the_umbrella_import(self):
        src = ("import statsmodels.api as sm\n"
               "from statsmodels import api\n"
               "def f():\n    from statsmodels.tsa.api import ExponentialSmoothing\n")
        assert _imports_under(src) == ["statsmodels.api", "statsmodels.api", "statsmodels.tsa.api"]

    def test_mentions_in_comments_and_strings_are_not_imports(self):
        src = '# import statsmodels.api as sm\nx = "statsmodels.api"\n'
        assert _imports_under(src) == []

    def test_other_roots_and_from_package_import_submodule(self):
        src = ("import numpy as np\nfrom scipy import stats as s\n"
               "def f():\n    from sklearn.linear_model import RidgeCV\n")
        assert _imports_under(src, ("scipy", "sklearn")) == ["scipy.stats", "sklearn.linear_model"]


class TestProductionCodeReadsOnlyAllowedModules:
    def test_no_umbrella_or_unlisted_statsmodels_import(self):
        bad = sorted((rel, mod) for (rel, mod) in _all_production_imports()
                     if mod not in ALLOWED_MODULES and (rel, mod) not in EXEMPT_IMPORTS)
        assert not bad, f"許可表に無い statsmodels の import: {bad}。{HINT}"

    def test_the_known_callers_are_found(self):
        # 走査が空振りしていない（除外の書き損じで 0 件になっても上のテストは通ってしまう）。
        seen = _all_production_imports()
        for rel in ("recommend_factor_premia.py", "plugins/utils.py", "index_event_study.py"):
            assert (rel, "statsmodels.regression.linear_model") in seen, rel

    def test_exemptions_have_reasons_and_are_still_used(self):
        seen = _all_production_imports()
        for key, why in EXEMPT_IMPORTS.items():
            assert why.startswith("exempt:") and why[len("exempt:"):].strip(), key
            assert key in seen, f"使われなくなった例外は外す: {key}"


# 別プロセスで動かす。同じ pytest の中では、別のテストが先に tsa を読んでいると判定できない。
_CHILD = r"""
import importlib, importlib.machinery, json, sys
import numpy as np

for name in json.loads(sys.argv[1]):
    importlib.import_module(name)

from statsmodels.regression.linear_model import OLS
from statsmodels.stats.stattools import durbin_watson, jarque_bera

rng = np.random.default_rng(0)
y = rng.normal(size=40)
X = np.column_stack([np.ones(40), rng.normal(size=40)])
hac = OLS(y, np.ones(40)).fit(cov_type="HAC", cov_kwds={"maxlags": 3})   # factor_premia / 指数効果
_ = (hac.params, hac.bse, hac.tvalues, hac.pvalues)
for cov in ("nonrobust", "HC3"):                                           # ols_with_diagnostics
    res = OLS(y, X).fit() if cov == "nonrobust" else OLS(y, X).fit(cov_type=cov)
    _ = (res.pvalues, res.fvalue, res.f_pvalue, res.rsquared_adj)
    durbin_watson(res.resid)
    jarque_bera(res.resid)

suffixes = tuple(importlib.machinery.EXTENSION_SUFFIXES)
ext = sorted(n for n, m in list(sys.modules.items())
             if n.startswith("statsmodels") and str(getattr(m, "__file__", "") or "").endswith(suffixes))
tsa = sorted(n for n in sys.modules if n.startswith("statsmodels.tsa"))
print(json.dumps({"ext": ext, "tsa": tsa}))
"""


class TestAllowedModulesLoadNoStatsmodelsExtension:
    def test_regression_path_loads_no_compiled_statsmodels_part(self):
        proc = subprocess.run([sys.executable, "-I", "-c", _CHILD, json.dumps(list(ALLOWED_MODULES))],
                              capture_output=True, text=True, timeout=120)
        assert proc.returncode == 0, proc.stderr[-2000:]
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        assert out["ext"] == [], f"拡張部品を読んだ: {out['ext']}。{HINT}"
        assert out["tsa"] == [], f"tsa を読んだ: {out['tsa']}。{HINT}"
