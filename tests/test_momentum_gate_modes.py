"""`scripts.momentum_gate` の測り方ごとに、`main` が組み立てるものを丸ごと縛る。

測り方（`--macro`・`--fin-fill` など）は 1 つの表 `momentum_gate.MODES` にまとめてある。表の行を足す・直すときに、
**ほかの測り方の条件・モデル・分母・有意水準・出力名が動いていない**ことをここで確かめる。引数を渡し忘れると、例外は出ずに
別の条件で回って、もっともらしい数字だけが残る。下の期待値は、表にまとめる前の
コードで `main` を DB に触る直前まで動かして写したもの（2026-12-27）。

`main` のソースに文字列があるかを見る形にしないのは、配線を書き換えると、正しいままでも落ち、誤っていても通るため。
"""
from __future__ import annotations

import sys

import pytest

from scripts import momentum_gate as G
from scripts import prereg

M2, M6, M1 = "xgb_m2", "elasticnet", "risk_return"
IIP = G.MACRO_DROP_IIP_COLS
ATTN = G.MACRO_DROP_ATTN_COLS
OP = G.FIN_DROP_OP_COLS


class _Reached(Exception):
    """`main` が DB に触る直前（条件・分母・出力名が全部決まった所）まで来た印。"""


@pytest.fixture
def run_main(monkeypatch):
    """`main` を引数つきで動かし、DB に触る直前の変数を返す。途中で止まる指定なら `SystemExit` がそのまま出る。"""
    def _stop(*_a, **_k):
        raise _Reached

    monkeypatch.setattr(G, "SessionLocal", _stop)
    # 文書の中身の照合（sha256）は tests/test_prereg.py の担当。ここは「どの測り方が、どの文書を求めるか」だけを見る
    monkeypatch.setattr(prereg, "stamp_from_args",
                        lambda a: {"prereg_path": a.prereg, "prereg_sha256": a.prereg_sha})

    def _run(argv: str) -> dict:
        monkeypatch.setattr(sys, "argv", ["momentum_gate", *argv.split()])
        with pytest.raises(_Reached) as e:
            G.main()
        return next(t.frame.f_locals for t in e.traceback if t.name == "main")

    return _run


@pytest.fixture
def before_adoption(monkeypatch):
    """列を外す測り方（`--fin-drop`・`--macro-drop`）は採用済みで、今の本番では止まる。分母を採用前の列に戻す。"""
    names = G.macro_names_for
    monkeypatch.setattr(G, "_gbdt_default_fin_features", lambda: [o["value"] for o in G.FIN_BASE_OPTIONS])
    monkeypatch.setattr(G, "macro_names_for", lambda kind: [*names(kind), *IIP, *ATTN])


def _prereg(doc: str) -> str:
    return f" --prereg {doc} --prereg-sha {'0' * 64}"


# 引数 → (mode, モデル, 分母, 検定の数, 出力名, {条件名: 本番の構成から変える項目})。有意水準は 0.05 ÷ 検定の数。
# 検定の数 = モデルの数 × 指標 2 つ × 分母以外の条件の数
MODES = [
    ("", "default", [M2, M6], "off", 4, "", {"off": {}, "on": {"use_momentum": True}}),
    ("--windows 3,6,12", "windows", [M2, M6], "off", 12, "",
     {"off": {}, "mw3": {"use_momentum": True, "momentum_window": 3},
      "mw6": {"use_momentum": True, "momentum_window": 6}, "mw12": {"use_momentum": True, "momentum_window": 12}}),
    ("--macro", "macro", [M1], "nomacro", 2, "_macro", {"nomacro": {"use_macro": False}, "macro": {"use_macro": True}}),
    ("--macro --models elasticnet", "macro", [M6], "macro", 2, "_macro_elasticnet",
     {"nomacro": {"use_macro": False}, "macro": {"use_macro": True}}),
    ("--interactions", "interactions", [M1], "nointer", 2, "_interactions",
     {"nointer": {"build_interactions": False}, "inter": {"build_interactions": True}}),
    ("--max-features 5,10,20", "max_features", [M1], "mf20", 4, "_maxfeat",
     {"mf5": {"max_features": 5}, "mf10": {"max_features": 10}, "mf20": {"max_features": 20}}),
    ("--fin-rows", "fin_rows", [M2, M6], "annual", 4, "_fin_rows",
     {"annual": {"fin_rows": "annual"}, "with_ttm": {"fin_rows": "with_ttm"}}),
    ("--fin-rows-fallback" + _prereg("docs/prereg/ttm-fallback.md"), "fin_rows_fallback", [M2, M6], "annual", 4,
     "_fin_rows_fallback", {"annual": {}, "ttm_fallback": {"fin_rows": "with_ttm", "ttm_fallback": True}}),
    ("--demean-target", "demean_target", [M1], "raw", 2, "_demean", {"raw": {}, "demean": {"demean_target": True}}),
    ("--risk-axis --lambdas 0.3,1.0 --risk-scale raw", "risk_axis", [M1], "mu_only", 8, "_risk_axis",
     dict.fromkeys(["mu_only", "r2@0.3", "r2@1.0", "r_macro@0.3", "r_macro@1.0"], {"use_macro": False})),
    ("--risk-axis --lambdas 0.3 --models elasticnet", "risk_axis", [M6], "mu_only", 4, "_risk_axis_elasticnet",
     dict.fromkeys(["mu_only", "r2@0.3", "r_macro@0.3"], {"use_macro": True})),
    ("--risk-axis --lambdas 0.3 --models xgb_m2 --risk-base r2@0.3", "risk_axis", [M2], "r2@0.3", 4,
     "_risk_axis_xgb_m2_base-r2@0.3", dict.fromkeys(["mu_only", "r2@0.3", "r_macro@0.3"], {"use_macro": True})),
    ("--fin-nan", "fin_nan", [M2, M6], "drop", 4, "_fin_nan", {"drop": {}, "nan": {"fin_nan_ok": True}}),
    ("--de-exclude", "de_exclude", [M2, M6], "keep", 4, "_de_exclude",
     {"keep": {}, "exclude": {"de_null_industries": ("証券、商品先物取引業", "その他金融業")}}),
    ("--fin-fill", "fin_fill", [M2, M6], "fill", 4, "_fin_fill",
     {"drop": {"fin_fill": False}, "fill": {"fin_fill": True}}),
    ("--fin-succession", "fin_succession", [M2, M6], "linked", 4, "_fin_succession",
     {"split": {"fin_succession": False}, "linked": {"fin_succession": True}}),
    ("--fin-structural", "fin_structural", [M2, M6], "blank", 4, "_fin_structural",
     {"blank": {"fin_structural": False}, "median": {"fin_structural": True}}),
    ("--fin-period", "fin_period", [M2, M6], "as_is", 4, "_fin_period",
     {"as_is": {"fin_period": False}, "adjusted": {"fin_period": True}}),
    # 益利回りの測り方だけは、割安の指標を両側とも決算期末の株価の値に固定する（#1420）
    ("--earnings-yield", "earnings_yield", [M2, M6], "ep", 4, "_earnings_yield",
     {"per": {"earnings_yield": False, "value_asof": False}, "ep": {"earnings_yield": True, "value_asof": False}}),
    ("--value-asof" + _prereg("docs/prereg/value-asof.md"), "value_asof", [M2, M6], "fixed", 4, "_value_asof",
     {"fixed": {"value_asof": False}, "asof": {"value_asof": True}}),
    ("--macro-demean" + _prereg("docs/prereg/macro-demean.md"), "macro_demean", [M6], "macro_raw", 4, "_macro_demean",
     {"macro_raw": {}, "fin_raw": {"use_macro": False}, "fin_demean": {"use_macro": False, "demean_target": True}}),
    ("--size-neutral", "size_neutral", [M2, M6], "raw", 4, "_size_neutral", {"raw": {}, "size_neutral": {}}),
    ("--valid-split", "valid_split", [M2], "valid_months", 2, "_valid_split",
     {"valid_rows": {"valid_split": "rows"}, "valid_months": {"valid_split": "months"}}),
    ("--inner-cv-purge", "inner_cv_purge", [M6], "gap", 2, "_inner_cv_purge",
     {"nogap": {"inner_cv": "months"}, "gap": {"inner_cv": "months_purged"}}),
    ("--inner-cv-score" + _prereg("docs/prereg/m6-inner-score.md"), "inner_cv_score", [M6], "mse", 2, "_inner_cv_score",
     {"mse": {"inner_score": "mse"}, "rank_ic": {"inner_score": "rank_ic"}}),
    ("--subsample", "subsample", [M2], "subsample_1.0", 2, "_subsample",
     {"subsample_0.8": {"subsample": 0.8}, "subsample_1.0": {"subsample": 1.0}}),
    ("--train-exclude-index", "train_exclude_index", [M2, M6], "keep_index", 4, "_train_exclude_index",
     {"keep_index": {}, "exclude_index": {"train_exclude_index": True}}),
]
ADOPTED_MODES = [
    ("--fin-drop", "fin_drop", [M2, M6], "keep", 8, "_fin_drop",
     {"keep": {}, "drop_da": {"fin_drop": ("da_intensity",)}, "drop_op_da": {"fin_drop": (*OP, "da_intensity")}}),
    ("--macro-drop" + _prereg("docs/prereg/macro-drop.md"), "macro_drop", [M2, M6], "macro_all", 8, "_macro_drop",
     {"macro_all": {}, "drop_iip": {"macro_drop": IIP}, "drop_iip_attn": {"macro_drop": (*IIP, *ATTN)}}),
]


def _check(got: dict, mode, models, base, n_tests, suffix, conds) -> None:
    production = G.Cond(False, G.MOM_WINDOW)
    want = {name: production._replace(**fields) for name, fields in conds.items()}
    assert list(got["conds"]) == list(want)                 # 並びも同じ（表に出る順）
    assert got["conds"] == want
    assert (got["mode"], got["models"], got["base"]) == (mode, models, base)
    assert got["alpha"] == pytest.approx(0.05 / n_tests)
    assert got["out_path"].name == f"momentum_gate{suffix}.json"


@pytest.mark.parametrize("argv, mode, models, base, n_tests, suffix, conds", MODES, ids=[a or "default" for a, *_ in MODES])
def test_what_main_builds(run_main, argv, mode, models, base, n_tests, suffix, conds):
    _check(run_main(argv), mode, models, base, n_tests, suffix, conds)


@pytest.mark.usefixtures("before_adoption")
@pytest.mark.parametrize("argv, mode, models, base, n_tests, suffix, conds", ADOPTED_MODES,
                         ids=[a.split()[0] for a, *_ in ADOPTED_MODES])
def test_what_main_builds_with_the_columns_still_in(run_main, argv, mode, models, base, n_tests, suffix, conds):
    _check(run_main(argv), mode, models, base, n_tests, suffix, conds)


class TestTable:
    def test_every_mode_is_covered(self):
        """測り方を足したら、上の期待値にも 1 行足す。判定文が無いと、モメンタムの昇格判定の文で出力される（#615）。"""
        assert {row[1] for row in MODES + ADOPTED_MODES} == set(G.MODES)
        assert set(G._AXIS_VERDICTS) == set(G.MODES) - {"default"}

    def test_condition_names_tell_the_modes_apart(self):
        """`base_of` は条件の名前の組で測り方を見分ける。組が同じ測り方が 2 つあると、別の分母を拾う（#1466）。"""
        names = [frozenset(m.conds) for m in G.MODES.values() if m.conds]
        assert len(names) == len(set(names))

    def test_the_base_is_one_of_its_conditions(self):
        assert all(m.base in m.conds for m in G.MODES.values() if m.conds)

    def test_an_unknown_mode_is_an_error(self):
        """名前の打ち間違いが、黙って既定の 2 条件にならない。"""
        for build in (G.build_conditions, G.mode_of):
            with pytest.raises(TypeError, match="fin_fil"):
                build(fin_fil=True)


class TestRefusals:
    """重い計算の前に止まる指定。文言は、何をどう直せばよいかを読み手に伝える唯一の手がかり。"""

    @pytest.mark.parametrize("argv, words", [
        ("--fin-nan --fin-fill", "--fin-nan と --fin-fill は同時に指定できません"),
        ("--macro --interactions --subsample", "--macro と --interactions と --subsample は同時に指定できません"),
        ("--fin-drop", "は本番の既定の財務特徴量に無い（#1145 で外し済み）"),
        ("--macro-drop" + _prereg("docs/prereg/macro-drop.md"), "は本番の既定のマクロ特徴量に無い（#1573 で外し済み）"),
        ("--value-asof --models elasticnet" + _prereg("docs/prereg/value-asof.md"),
         "--value-asof は M-2 と M-6（xgb_m2, elasticnet）を必ず両方測る。採否は両方の結果で決め"),
        ("--fin-rows-fallback --models xgb_m2" + _prereg("docs/prereg/ttm-fallback.md"),
         "--fin-rows-fallback は M-2 と M-6（xgb_m2, elasticnet）を必ず両方測る。採否は両方の結果で決め"),
        ("--macro-drop --models xgb_m2" + _prereg("docs/prereg/macro-drop.md"),
         "--macro-drop は M-2 と M-6（xgb_m2, elasticnet）を必ず両方測る。採否は両方の結果で決め"),
        ("--macro-demean --models xgb_m2" + _prereg("docs/prereg/macro-demean.md"),
         "--macro-demean は M-6（elasticnet）だけを測る。xgb_m2 は対象外"),
        ("--subsample --models elasticnet", "--subsample は M-2（xgb_m2）だけを測る。elasticnet にこの軸は無く"),
        ("--valid-split --models elasticnet", "--valid-split は M-2（xgb_m2）だけを測る。elasticnet にこの軸は無く"),
        ("--inner-cv-purge --models xgb_m2", "--inner-cv-purge は M-6（elasticnet）だけを測る。xgb_m2 にこの軸は無く"),
        ("--inner-cv-score --models xgb_m2" + _prereg("docs/prereg/m6-inner-score.md"),
         "--inner-cv-score は M-6（elasticnet）だけを測る。xgb_m2 にこの軸は無く"),
        ("--train-exclude-index --models risk_return",
         "--train-exclude-index は M-2 / M-6（xgb_m2, elasticnet）だけを測る。risk_return はパネルが別物（#1068）"),
        ("--size-neutral --models risk_return",
         "--size-neutral は M-2 / M-6（xgb_m2, elasticnet）だけを測る。risk_return はパネルが別物（#970）"),
        ("--windows 0", "モメンタム窓は1以上の整数で指定してください: [0]"),
        ("--max-features 0", "列数上限は1以上の整数で指定してください: [0]"),
        ("--lambdas 0.3", "--lambdas は --risk-axis と一緒にしか使えません"),
        ("--prereg x --prereg-sha y", "--prereg / --prereg-sha は --inner-cv-score / --value-asof / --macro-demean / "
                                      "--fin-rows-fallback / --macro-drop と一緒にしか使えません"),
        ("--models nosuch", "未知のモデル: nosuch"),
    ])
    def test_stops_with_the_reason(self, monkeypatch, argv, words):
        monkeypatch.setattr(prereg, "stamp_from_args",
                            lambda a: {"prereg_path": a.prereg, "prereg_sha256": a.prereg_sha})
        monkeypatch.setattr(sys, "argv", ["momentum_gate", *argv.split()])
        with pytest.raises(SystemExit) as e:
            G.main()
        assert words in str(e.value.code)

    @pytest.mark.parametrize("flag, doc", [
        ("--inner-cv-score", "docs/prereg/m6-inner-score.md"), ("--value-asof", "docs/prereg/value-asof.md"),
        ("--macro-demean", "docs/prereg/macro-demean.md"), ("--fin-rows-fallback", "docs/prereg/ttm-fallback.md"),
        ("--macro-drop", "docs/prereg/macro-drop.md"),
    ])
    def test_preregistered_modes_need_their_document(self, monkeypatch, capsys, flag, doc):
        monkeypatch.setattr(sys, "argv", ["momentum_gate", flag])
        with pytest.raises(SystemExit) as e:
            G.main()
        assert e.value.code == prereg.EXIT_MISMATCH
        assert f"[prereg] NG: {flag} には --prereg {doc} と --prereg-sha が要る" in capsys.readouterr().err
