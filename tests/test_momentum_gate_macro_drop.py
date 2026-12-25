"""棄却したマクロ列を M-2 / M-6 の入力から外すモード（`--macro-drop`・#1573）。

昇格ゲートの棄却が M-1 の既定にしか効いておらず、本番の M-2・M-6 は 7 列を読み続けていた。配信の止まった鉱工業指数 2 列は
結果によらず外し、ニュース・閲覧数の 5 列を外すかを事前登録（`docs/prereg/macro-drop.md`）の規則で決めた。2026-12-25 の
判定は `drop` で、本番の既定から 7 列とも外した（`TestProductionDefault`）。組み立ての検査は、分母を測った時点の 53 列に戻して見る。
危ないのは**もっともらしい別のものを比べる**形:
  - 列が外れていない・巻き添えで別の列まで消えている・行まで動いている
  - 外す列がもともと空で、外しても何も変わらない
  - 採否を今の本番との差で読む（鉱工業指数を外した影響が混ざる）
  - 本番の既定から外した後で回す（3 条件が同じ列になる）
"""
import argparse
import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest

from plugins import get_plugin
from plugins.macro_snapshots import (
    _GATE_REJECTED_FEATURES, _PENDING_EVAL_FEATURES, _STRICT_TRUNCATED_FEATURES, DEFAULT_MACRO_FEATURES,
    M2_M6_DEFAULT_FIN_FEATURES, MACRO_FEATURE_OPTIONS,
)
from plugins.utils import coerce_params
from scripts import momentum_gate as G
from scripts import prereg

ROOT = Path(__file__).resolve().parent.parent
PREREG_TEXT = (ROOT / G.MACRO_DROP_PREREG).read_text(encoding="utf-8")
FROZEN = prereg.recorded_sha(PREREG_TEXT)
BASE, REFERENCE, CANDIDATE = "macro_all", "drop_iip", "drop_iip_attn"
IIP, ATTN = list(G.MACRO_DROP_IIP_COLS), list(G.MACRO_DROP_ATTN_COLS)
ALL_53 = [o["value"] for o in MACRO_FEATURE_OPTIONS]


def _default(plugin: str) -> list[str]:
    return coerce_params(get_plugin(plugin).params_schema(), {})["macro_features"]


class TestProductionDefault:
    """#1573 の採用: M-2 / M-6 の既定から、棄却した 7 列を外す（選択肢には残す・M-1 は変えない）。"""

    @pytest.mark.parametrize("plugin", ["macro_gbdt", "macro_enet"])
    def test_the_seven_leave_the_default_and_nothing_else_does(self, plugin):
        """並びも選択肢の順のまま（M-2 は列順に依存する・#457）。"""
        assert _default(plugin) == [f for f in ALL_53 if f not in IIP + ATTN]

    @pytest.mark.parametrize("plugin", ["macro_gbdt", "macro_enet"])
    def test_columns_stay_selectable(self, plugin):
        options = {o["value"] for o in get_plugin(plugin).params_schema()["macro_features"]["options"]}
        assert set(IIP + ATTN) <= options

    @pytest.mark.parametrize("plugin", ["macro_gbdt", "macro_enet", "macro_risk_return"])
    def test_no_default_reads_an_unmeasured_or_rejected_column(self, plugin):
        """保留の枠へ足した列も、どのモデルの既定にも入らない（以前は選択肢へ足した時点で M-2・M-6 の入力になった）。"""
        assert not set(_default(plugin)) & (_PENDING_EVAL_FEATURES | _GATE_REJECTED_FEATURES)

    def test_only_m1_leaves_out_the_short_credit_spreads(self):
        """履歴の短い社債スプレッドは棄却していない。欠けた値のある行を捨てる M-1 だけが外す。"""
        assert _default("macro_risk_return") == DEFAULT_MACRO_FEATURES
        for plugin in ("macro_gbdt", "macro_enet"):
            assert set(_default(plugin)) - set(DEFAULT_MACRO_FEATURES) == _STRICT_TRUNCATED_FEATURES

    def test_mode_stops_once_adopted(self):
        """本番の既定が既に外した側なので、そのまま回すと 3 条件が同じ列になる。"""
        with pytest.raises(ValueError, match="外し済み"):
            G.build_conditions(macro_drop=True)


@pytest.fixture
def before_adoption(monkeypatch):
    """組み立ての検査だけを見るため、分母を採用前の 53 列に戻す。"""
    monkeypatch.setattr(G, "macro_names_for", lambda kind: list(ALL_53))


@pytest.mark.usefixtures("before_adoption")
class TestConditions:
    def test_three_conditions_and_only_the_dropped_columns_differ(self):
        conds = G.build_conditions(macro_drop=True)
        assert list(conds) == [BASE, REFERENCE, CANDIDATE] == list(G.MACRO_DROP_CONDS)
        assert conds[BASE] == G.Cond(False, G.MOM_WINDOW)                 # ほかの軸は本番の構成
        assert conds[REFERENCE] == conds[BASE]._replace(macro_drop=tuple(IIP))
        assert conds[CANDIDATE] == conds[BASE]._replace(macro_drop=tuple(IIP + ATTN))
        assert len({G.panel_cond(c) for c in conds.values()}) == 3        # パネルは条件ごとに作る
        assert G.base_of(conds) == BASE == G.MACRO_DROP_BASE_COND

    def test_the_two_groups_are_exactly_the_gate_rejected_features(self):
        assert set(IIP) | set(ATTN) == _GATE_REJECTED_FEATURES and not set(IIP) & set(ATTN)
        assert len(IIP) == 2 and len(ATTN) == 5

    def test_names_do_not_collide_with_the_other_modes(self):
        """分母は名前で引く（`base_of`）。他のモードの分母と同じ名前を使うと、黙って別の条件が分母になる。"""
        others = {*G.MACRO_CONDS, *G.MACRO_DEMEAN_CONDS, *G.FIN_DROP_CONDS, *G.VALUE_ASOF_CONDS, *G.DE_EXCLUDE_CONDS}
        assert not others & set(G.MACRO_DROP_CONDS)

    @pytest.mark.parametrize("models", [["xgb_m2"], ["elasticnet"], ["xgb_m2", "elasticnet", "risk_return"]])
    def test_both_models_are_required(self, models):
        G.build_conditions(macro_drop=True, models=["elasticnet", "xgb_m2"])
        with pytest.raises(ValueError, match="両方"):
            G.build_conditions(macro_drop=True, models=models)

    def test_stops_once_production_no_longer_reads_them(self, monkeypatch):
        kept = [n for n in G.macro_names_for("gbdt") if n not in IIP]
        monkeypatch.setattr(G, "macro_names_for", lambda kind: kept)
        with pytest.raises(ValueError, match="外し済み"):
            G.build_conditions(macro_drop=True)

    def test_stops_when_production_no_longer_uses_macro(self, monkeypatch):
        monkeypatch.setattr(G, "production_use_macro", lambda models: False)
        with pytest.raises(ValueError, match="本番がマクロ無し"):
            G.build_conditions(macro_drop=True)

    def test_other_modes_keep_the_production_columns(self):
        for kw in (dict(), dict(value_asof=True), dict(macro_demean=True), dict(fin_fill=True)):
            assert not any(c.macro_drop for c in G.build_conditions(**kw).values()), kw


def _panels(**kw):
    """健全な 3 条件のパネル。`kw` は {条件: (samples, ids, 列名)} の差し替え。"""
    feats = ["roe", "macro_usdjpy_yoy", *IIP, "macro_vix_zscore", *ATTN]
    rows = {"2024-01": [[float(i) for i in range(len(feats))], [float(i) for i in range(len(feats))]],
            "2024-02": [[float(i) + 1 for i in range(len(feats))]]}
    ids = {"2024-01": ["A", "B"], "2024-02": ["A"]}
    out = {}
    for cond, cols in G.MACRO_DROP_CONDS.items():
        keep = [j for j, f in enumerate(feats) if f not in cols]
        out[cond] = ({ym: [([r[j] for j in keep], 0.1) for r in rs] for ym, rs in rows.items()},
                     {ym: list(v) for ym, v in ids.items()}, [feats[j] for j in keep])
    return {**out, **kw}


class TestReach:
    def test_healthy(self):
        assert G.macro_drop_reach_problems(_panels()) == []

    def test_a_column_left_behind_is_named(self):
        p = _panels()
        assert any(x.startswith(REFERENCE) for x in G.macro_drop_reach_problems(_panels(**{REFERENCE: p[BASE]})))

    def test_an_extra_dropped_column_is_named(self):
        s, ids, feats = _panels()[CANDIDATE]
        problems = G.macro_drop_reach_problems(_panels(**{CANDIDATE: (s, ids, [f for f in feats if f != "roe"])}))
        assert any(x.startswith(CANDIDATE) and "列が" in x for x in problems)

    def test_a_reordered_column_is_named(self):
        """M-2 は列順に依存するので、並びが変わっただけでも差が出る（#457）。"""
        s, ids, feats = _panels()[CANDIDATE]
        assert G.macro_drop_reach_problems(_panels(**{CANDIDATE: (s, ids, feats[::-1])}))

    def test_a_column_missing_from_production_is_named(self):
        """分母に無い列を「外した」と数えない。"""
        p = {c: (s, ids, [f for f in feats if f != IIP[0]]) for c, (s, ids, feats) in _panels().items()}
        assert any(x.startswith(REFERENCE) for x in G.macro_drop_reach_problems(p))

    @pytest.mark.parametrize("ids", [
        {"2024-01": ["B", "A"], "2024-02": ["A"]},          # 並びが違う
        {"2024-01": ["A", "B"]},                            # 月が欠けた
    ])
    def test_rows_must_not_move(self, ids):
        s, _ids, feats = _panels()[REFERENCE]
        problems = G.macro_drop_reach_problems(_panels(**{REFERENCE: (s, ids, feats)}))
        assert problems == [f"{REFERENCE}: 月と社の並びが {BASE} と違う"]

    @pytest.mark.parametrize("fill", [None, float("nan"), 0.0])
    def test_an_empty_or_constant_column_is_named(self, fill):
        """外す列が空か一定なら、外しても学習が変わらず「差なし」だけが残る。"""
        s, ids, feats = _panels()[BASE]
        j = feats.index(ATTN[0])
        blank = {ym: [([fill if k == j else v for k, v in enumerate(row)], t) for row, t in rows] for ym, rows in s.items()}
        problems = G.macro_drop_reach_problems(_panels(**{BASE: (blank, ids, feats)}))
        assert len(problems) == 1 and problems[0].startswith(ATTN[0])


@pytest.mark.usefixtures("before_adoption")
class TestWiring:
    def test_build_drops_only_the_macro_columns_and_keeps_the_order(self, monkeypatch):
        seen = {}
        cond_now = []

        def fake_build(prices, fins, companies, cache, fin_features, macro_names, *a, **kw):
            seen[cond_now[-1]] = (list(fin_features), list(macro_names), kw["macro_nan_ok"])
            return {}, {}, {}, fin_features + macro_names, {}

        monkeypatch.setattr(G, "build_snapshots", fake_build)
        for name, c in G.build_conditions(macro_drop=True).items():
            cond_now.append(name)
            G._build("gbdt", SimpleNamespace(stride=1), {}, {}, {}, {}, c.use_momentum, c.momentum_window,
                     c.use_macro, macro_drop=c.macro_drop)
        full = G.macro_names_for("gbdt")
        assert seen[BASE][1] == full
        assert seen[REFERENCE][1] == [n for n in full if n not in IIP] and len(seen[REFERENCE][1]) == len(full) - 2
        assert seen[CANDIDATE][1] == [n for n in full if n not in IIP + ATTN] and len(seen[CANDIDATE][1]) == len(full) - 7
        assert all(set(fin) == set(M2_M6_DEFAULT_FIN_FEATURES) and nan_ok for fin, _m, nan_ok in seen.values())

    def test_build_never_touches_m1(self, monkeypatch):
        seen = []
        monkeypatch.setattr(G, "build_snapshots", lambda *a, **kw: seen.append(list(a[5])) or ({}, {}, {}, ["x"], {}))
        monkeypatch.setattr(G, "_select_bic", lambda s, feats, n: (s, feats))
        monkeypatch.setattr(G, "macro_names_for", lambda kind: [*IIP, "macro_vix_zscore"])
        G._build("m1", SimpleNamespace(stride=1), {}, {}, {}, {}, False, G.MOM_WINDOW, macro_drop=tuple(IIP))
        assert seen == [[*IIP, "macro_vix_zscore"]]

    def test_main_wires_the_flag_the_check_and_the_decision(self):
        """渡し忘れても例外は出ない（別の条件で回り、数値はもっともらしく出る）。"""
        src = inspect.getsource(G.main)
        assert src.count("macro_drop=args.macro_drop") == 2               # build_conditions / mode_of
        assert "macro_drop=c.macro_drop" in src
        assert "macro_drop_reach_problems(drop_panels)" in src
        assert "default_models = MACRO_DROP_MODELS" in src
        assert "macro_drop_decision(common_results, flat_periods, models)" in src
        assert 'mode in ("macro_demean", "fin_rows_fallback", "macro_drop")' in src     # 0 として数える期を集める


# ── 判定（事前登録 §4）──────────────────────────────────────────────────────
PERIODS = [f"20{y}-{m:02d}" for y in range(21, 26) for m in (1, 4, 7, 10)]
NOISE = [0.004, -0.003, 0.001, -0.002, 0.003, -0.004, 0.002, -0.001]


def _bt(ic=0.0, short=0.0, n=19):
    """rank-IC と売り側spread の差が平均 `ic` / `short` になる系列（期ごとの小さな揺れ付き）。"""
    return {"rank_ic_by_period": {p: ic + NOISE[i % 8] for i, p in enumerate(PERIODS[:n])},
            "short_side_spread_by_period": {p: short + NOISE[(i + 3) % 8] for i, p in enumerate(PERIODS[:n])}}


def _const(v, n=19):
    return {"rank_ic_by_period": {p: v for p in PERIODS[:n]}, "short_side_spread_by_period": {p: v for p in PERIODS[:n]}}


def _decide(m2, m6, n=19, base=0.0, flat=None):
    results = {f"{BASE}|{m}": _const(base, n) for m in G.MACRO_DROP_MODELS}
    results |= {f"{REFERENCE}|{m}": _const(0.0, n) for m in G.MACRO_DROP_MODELS}
    results |= {f"{CANDIDATE}|xgb_m2": m2, f"{CANDIDATE}|elasticnet": m6}
    return G.macro_drop_decision(results, {k: (flat or {}).get(k, []) for k in results})


class TestDecision:
    @pytest.mark.parametrize("m2, m6, want", [
        (_bt(), _bt(), "drop"),                                    # ほぼ差なし＝外す
        (_bt(ic=0.05, short=0.05), _bt(ic=0.05), "drop"),
        (_bt(ic=-0.05), _bt(ic=0.05), "keep"),                     # 片方だけの悪化でも残す
        (_bt(), _bt(short=-0.05), "keep"),                         # 売り側の悪化
    ])
    def test_rule(self, m2, m6, want):
        assert _decide(m2, m6)["decision"] == want

    def test_the_comparison_is_against_the_side_without_iip(self):
        """今の本番より大きく悪くても、鉱工業指数を外した側と同じなら外す（鉱工業指数は結果によらず外すため）。"""
        got = _decide(_bt(), _bt(), base=0.10)
        assert got["decision"] == "drop" and got["worse"] == []
        ref = got["reference"][f"{CANDIDATE}|xgb_m2|rank_ic"]
        assert ref["mean"] == pytest.approx(-0.10, abs=1e-3) and ref["significant"] is True

    def test_a_large_mean_drop_is_enough_without_significance(self):
        noisy = _bt()
        noisy["rank_ic_by_period"] = {p: (-0.30 if i < 5 else 0.085) for i, p in enumerate(PERIODS[:19])}
        got = _decide(_bt(), noisy)
        sig = got["tests"]["elasticnet|rank_ic"]
        assert sig["significant"] is False and sig["mean"] < G.MACRO_DROP_MIN_IC_DIFF
        assert got["decision"] == "keep" and got["worse"] == ["elasticnet|rank_ic: mean below -0.01"]

    def test_short_side_mean_has_no_floor(self):
        noisy = _bt()
        noisy["short_side_spread_by_period"] = {p: (-0.30 if i < 5 else 0.085) for i, p in enumerate(PERIODS[:19])}
        assert _decide(_bt(), noisy)["decision"] == "drop"

    def test_too_few_periods_is_not_no_difference(self):
        got = _decide(_bt(n=14), _bt(n=14), n=14)
        assert got["decision"] == "undecidable" and len(got["undecidable_tests"]) == 4

    def test_periods_without_a_ranking_count_as_zero(self):
        """順位を付けられなかった期を外すと、候補の失敗が消えて比べる元と同じに見える。0 として数えると残る。"""
        early = PERIODS[:6]
        full = _const(0.15)
        cut = {k: {p: v for p, v in by.items() if p not in early} for k, by in full.items()}
        results = {f"{c}|{m}": full for c in G.MACRO_DROP_CONDS for m in G.MACRO_DROP_MODELS}
        results[f"{CANDIDATE}|elasticnet"] = cut
        flat = {k: [] for k in results}
        flat[f"{CANDIDATE}|elasticnet"] = early
        got = G.macro_drop_decision(results, flat)
        sig = got["tests"]["elasticnet|rank_ic"]
        assert sig["n_common"] == 19 and sig["mean"] == pytest.approx(-0.15 * 6 / 19, abs=1e-6)
        assert got["decision"] == "keep" and got["flat_periods"][f"{CANDIDATE}|elasticnet"] == early


class TestPrereg:
    @pytest.fixture(autouse=True)
    def _repo_root(self, monkeypatch):
        monkeypatch.chdir(ROOT)
        monkeypatch.setattr(prereg, "_head_sha", lambda: "a" * 40)

    @staticmethod
    def _args(**kw):
        return argparse.Namespace(**{**{attr: False for attr, _doc in G.PREREG_MODES.values()}, "macro_drop": True,
                                     "prereg": G.MACRO_DROP_PREREG, "prereg_sha": FROZEN, **kw})

    def test_matching_document_returns_the_stamp(self):
        assert G.prereg_stamp_for(self._args())["prereg_sha256"] == FROZEN == prereg.body_sha256(PREREG_TEXT)

    @pytest.mark.parametrize("kw", [
        dict(prereg=None), dict(prereg_sha=None), dict(prereg_sha="0" * 64),
        dict(prereg=G.VALUE_ASOF_PREREG,
             prereg_sha=prereg.recorded_sha((ROOT / G.VALUE_ASOF_PREREG).read_text(encoding="utf-8"))),
    ])
    def test_anything_else_stops_with_exit_2(self, kw, capsys):
        with pytest.raises(SystemExit) as e:
            G.prereg_stamp_for(self._args(**kw))
        assert e.value.code == prereg.EXIT_MISMATCH
        assert "[prereg] NG" in capsys.readouterr().err

    def test_the_recorded_result_is_the_adopted_one(self):
        """測った結果（追記節）と、本番の既定が食い違っていない。"""
        _, appendix = prereg.split_document(PREREG_TEXT)
        assert "未実施" not in appendix and "判定は `drop`" in appendix

    def test_the_numbers_and_names_in_the_document_match_the_code(self):
        body, _ = prereg.split_document(PREREG_TEXT)
        assert "−0.01 を下回る" in body and G.MACRO_DROP_MIN_IC_DIFF == -0.01
        assert "両側 5%" in body and G.MACRO_DROP_ALPHA == 0.05
        assert "予測が全社で同じ期は 0 として数える" in body
        assert f"`{CANDIDATE}` − `{REFERENCE}`" in body
        for word in (*G.MACRO_DROP_CONDS, *IIP, *ATTN, "drop", "keep", "undecidable"):
            assert f"`{word}`" in body, word
        for cond, cols in G.MACRO_DROP_CONDS.items():
            assert f"{len(MACRO_FEATURE_OPTIONS) - len(cols)} 列" in body, cond
