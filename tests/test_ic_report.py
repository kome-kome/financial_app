"""`scripts/_ic_report.py`（計測の道具が共有する結果の 1 行表示）。"""
import re
from pathlib import Path

import pytest

from model_stats import p_floor, paired_ic_significance, significance_matrix
from scripts._ic_report import fmt_sig, months_between, sign_verdict
from tests.test_model_stats import MID_DIFFS

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _sig(**kw):
    return {"mean": 0.01, "ci_lo": -0.02, "ci_hi": 0.04, "p_value": 0.02, "n_common": 19, "alpha": 0.05,
            "significant": True, **kw}


class TestFmtSig:
    def test_the_level_comes_from_the_value_used_to_compute_the_interval(self):
        """α=0.025 で計算した区間に「95%」と書かない（#1152・#1158 の結果の表がこの誤りを写していた）。"""
        line = fmt_sig(_sig(alpha=0.025))
        assert "97.5%CI[-0.0200,+0.0400]" in line and "95%" not in line

    def test_level_and_alpha_are_different_things(self):
        """95% の区間を並べながら、補正後の α で判定する道具がある。どちらも、その値のまま出す。"""
        assert fmt_sig(_sig(), 0.0125) == "diff=+0.0100 95%CI[-0.0200,+0.0400] p=0.020 n=19 ns(alpha=0.0125)"
        assert fmt_sig(_sig(p_value=0.001), 0.0125).endswith("SIG(alpha=0.0125)")

    def test_without_alpha_it_reports_the_verdict_stored_in_the_result(self):
        assert fmt_sig(_sig(alpha=0.0125)) == (
            "diff=+0.0100 98.75%CI[-0.0200,+0.0400] p=0.020 n=19 有意(alpha=0.0125)")
        assert "非有意(alpha=0.0125)" in fmt_sig(_sig(alpha=0.0125, significant=False))

    def test_a_result_without_its_level_is_an_error(self):
        """「無ければ 95%」とは書かない。渡し漏れを黙って誤表示にしないため。"""
        sig = _sig()
        del sig["alpha"]
        with pytest.raises(KeyError):
            fmt_sig(sig, 0.0125)

    def test_none_is_reported_as_na(self):
        assert fmt_sig(None, 0.05).startswith("n/a") and fmt_sig(None).startswith("n/a")

    def test_p_at_bootstrap_floor_is_marked(self):
        """p の下限は 2/(n_boot+1)。「p=0.001 だから強い」と読まないための印。"""
        out = fmt_sig(_sig(p_value=0.001), 0.0125, p_floor=2 / 2001)
        assert out.endswith("p=0.0010 n=19 SIG(alpha=0.0125) [p at floor]")
        assert "p at floor" not in fmt_sig(_sig(p_value=0.478), 0.0125, p_floor=2 / 2001)

    def test_real_results_carry_everything_the_line_needs(self):
        a = {f"20{i:02d}-01": d for i, d in enumerate(MID_DIFFS)}
        b = dict.fromkeys(a, 0.0)
        assert "98.75%CI" in fmt_sig(paired_ic_significance(a, b, alpha=0.0125))
        # `preset_ic_gate --all-pairs` は総当たりの結果から 1 行ぶんを組み立てる
        assert significance_matrix({"a": a, "b": b}, correction="none")["alpha"] == 0.05
        assert fmt_sig(paired_ic_significance(a, b), 0.0125, p_floor=p_floor(2000)).startswith("diff=")


@pytest.mark.parametrize("sig, want", [
    (None, "0"), ({"significant": False, "mean": 0.5}, "0"),
    ({"significant": True, "mean": 0.1}, "+"), ({"significant": True, "mean": -0.1}, "-"),
])
def test_sign_verdict(sig, want):
    assert sign_verdict(sig) == want


def test_months_between():
    assert months_between("2020-11", "2021-02") == 3
    assert months_between("2021-02", "2020-11") == -3


def test_no_script_writes_a_fixed_level_next_to_an_interval():
    """`95%CI[{…}]` を道具の中へ直書きすると、水準を変えたときに表示だけが古いまま残る。"""
    found = [p.name for p in sorted(SCRIPTS.glob("*.py"))
             if re.search(r"\d%CI\[?\{|\d%CI\[\"", p.read_text(encoding="utf-8"))]
    assert found == []
