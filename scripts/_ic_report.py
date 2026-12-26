"""計測の道具（`scripts/*_bakeoff.py`・`*_gate.py`・`measure_*.py`）が共有する、結果の表示の小さな部品。

同じ 1 行を各道具が自分で書いていた間に、区間の水準の書き方だけが割れた。`sell_mu_source_bakeoff` は補正後の水準
（α=0.025 → 97.5%）で計算した区間を「95%CI」と出し、その表が事前登録の結果と ADR-0076 へそのまま写った（判定には
同じ α を使っていたので、採否は正しい）。**水準の文字は、必ず計算に使った値 `sig["alpha"]` から作る。**

道具ごとに規則が違う判定の関数（`decide` など）は、ここへまとめない。
"""
from __future__ import annotations

from model_stats import ci_level_label


def fmt_sig(sig: dict | None, alpha: float | None = None, *, p_floor: float | None = None,
            alpha_digits: int = 4) -> str:
    """対比較の検定 1 本（`model_stats.paired_*_significance` の返り値）を 1 行にする。

    `alpha` を渡すと、判定はその α と p の比較で書く（`SIG` / `ns`）。**区間の水準は `alpha` ではなく `sig["alpha"]`**
    ——95% の区間を並べながら補正後の α で判定する道具があり、2 つは別の値になる。
    省くと、判定も `sig` の値（`significant`・`alpha`）から書く（`有意` / `非有意`）。

    `p_floor` を渡すと p を 4 桁で出し、ブートストラップの下限に張り付いた p に印を付ける（下限は強さを表さない）。
    """
    if not sig:
        return "n/a（共通 test 期 < 2）" if alpha is None else "n/a (common test periods < 2)"
    p = sig.get("p_value")
    shown_p = float("nan") if p is None else p
    # p 値は bootstrap_mean_ci が 4 桁へ丸めて返すので、下限も同じ桁で比べる
    at_floor = p is not None and p_floor is not None and p <= round(p_floor, 4)
    if alpha is None:
        verdict, alpha = ("有意" if sig["significant"] else "非有意"), sig["alpha"]
    else:
        verdict = "SIG" if (p is not None and p < alpha) else "ns"
    return (f"diff={sig['mean']:+.4f} {ci_level_label(sig['alpha'])}CI[{sig['ci_lo']:+.4f},{sig['ci_hi']:+.4f}] "
            f"p={shown_p:.{3 if p_floor is None else 4}f} n={sig['n_common']} "
            f"{verdict}(alpha={alpha:.{alpha_digits}f}){' [p at floor]' if at_floor else ''}")


def sign_verdict(sig: dict | None) -> str:
    """対比較の判定を符号で返す: "+"（正に有意）/ "-"（負に有意）/ "0"（有意でない・検定が出ない）。"""
    if not sig or not sig.get("significant"):
        return "0"
    return "+" if sig["mean"] > 0 else "-"


def months_between(ym0: str, ym1: str) -> int:
    """`YYYY-MM` どうしの月数の差（ym1 − ym0）。"""
    y0, m0 = map(int, ym0.split("-"))
    y1, m1 = map(int, ym1.split("-"))
    return (y1 - y0) * 12 + (m1 - m0)
