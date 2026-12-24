"""tests/test_macro_enet.py — M-6 MacroEnetPlugin テスト（Issue #372 / ADR-0021）

候補メニュー（`plugins/model_candidates.py`）で M-2 を有意に上回ったため正式兄弟へ昇格した
ElasticNet 線形モデル。

テスト観点:
  1. meta   : 登録・サイドバー先頭（ui_order=110）・未実行時は producer 無し（graceful-degrade）
  2. coerce : l1_ratio の membership 検証・macro_pca_components の bounds 検証
  3. fold   : M-2 と同一の walk-forward 設定（min_train_months=6 / step=3 / embargo=12）で回す
  3.5 config: 探索設定（l1_ratios / n_alphas / cv_splits / max_iter）が候補実装の単一ソース（#452）
  4. smoke  : execute の出力契約（model_type=elasticnet・係数と特徴量名の対応・results は今買える社の全件）
  4.5 view  : 散布図の入力（#807）＝表示だけのパラメータ・相対 μ̂・予測の内訳（合計＝μ̂）
  5. tuning : tuning_objective_only で OOF 算出後に早期 return する（model_comparison の高速化）
  6. compare: model_comparison.COMPARISON_MODELS に M-6 として登録されている

マクロ fold 内 PCA（ADR-0021 改善案④）は bake-off の実測で昇格ゲートを通らなかったため
**本プラグインには載せない**（探索枠 `model_candidates.wrap_macro_pca` に残す）。その契約も
`test_no_pca_knob_promoted` で固定する。
"""
import statistics
from unittest.mock import patch

import numpy as np
import pytest

from plugins.macro_enet import MacroEnetPlugin
from plugins.macro_snapshots import LABEL_HORIZON_MONTHS
from plugins.utils import coerce_params
# M-2 スモーク用 DB ビルダーを流用（同一母集団で純比較する前提を共有）。
# エイリアスは Test* を避ける（pytest による二重 collection 防止）。
from tests.test_macro_gbdt import TestExecuteSmoke as _M2Smoke

plugin = MacroEnetPlugin()


@pytest.fixture(autouse=True)
def _no_tradable_lookup(monkeypatch):
    """producer の as-of の母集団判定（#780）を素通しにする。

    このファイルの execute は MagicMock の db で回すことが多く、`stale_price_codes` の
    比較式（`sub.c.d < cutoff`）が組めず TypeError になる。母集団の判定そのものはここの
    主題ではなく、tests/test_tradable_universe.py が実 DB（SQLite）で縛る。空集合なら
    as-of は全行の代表値＝変更前と同じ値になるので、既存の assert はそのまま読める。
    """
    monkeypatch.setattr("database.non_tradable_codes", lambda db: set())


def _params(**overrides):
    base = {k: v["default"] for k, v in plugin.params_schema().items() if "default" in v}
    base.update(overrides)
    return coerce_params(plugin.params_schema(), base)


def _run(params, n_companies=4, **patches):
    db, prices_by_co, fin_by_co, companies = _M2Smoke()._make_db(n_companies=n_companies)
    # as-of の母集団判定（#780）もここで素通しにする。autouse fixture はこのモジュールの
    # テストにしか効かないが、`_run` は tests/test_nightly_scores.py からも借りられる。
    with patch("plugins.macro_enet.load_data", return_value=(prices_by_co, fin_by_co, companies)), \
         patch("plugins.macro_enet.preload_macro", return_value={}), \
         patch("plugins.macro_enet.get_producer_scores", return_value={}), \
         patch("database.non_tradable_codes", return_value=set()):
        return plugin.execute(params, db)


# ── 1. meta ───────────────────────────────────────────────────────────────────

class TestPluginMeta:
    def test_registered_in_registry(self):
        import plugins as reg
        assert isinstance(reg.get_plugin("macro_enet"), MacroEnetPlugin)

    def test_name_label(self):
        assert plugin.name == "macro_enet"
        assert plugin.label.endswith("（M-6）")   # 画面の表記は「手法名（M 番号）」（CONTEXT.md）

    def test_ui_order_is_first_in_sidebar(self):
        # 本番のモデルを先頭に置く＝/analysis を開いたときの既定タブ
        assert plugin.ui_order == 110

    def test_category_and_heavy(self):
        assert plugin.category == "将来リターンを予測"
        assert plugin.heavy is True

    def test_producer_absent_before_run(self, db):
        """未実行（macro_enet_scores 空）なら producer 無し＝consumer は graceful-degrade。"""
        assert plugin.produced_output(db) is False
        assert plugin.read_producer_scores(db) == {}

    def test_registered_in_model_comparison(self):
        from model_comparison import COMPARISON_MODELS
        assert ("macro_enet", "M-6") in COMPARISON_MODELS


# ── 2. パラメータ契約 ─────────────────────────────────────────────────────────

class TestParamsContract:
    def test_l1_ratio_membership_enforced(self):
        with pytest.raises(ValueError):
            coerce_params(plugin.params_schema(), {"l1_ratio": "elastic"})

    def test_l1_ratio_presets_map_to_tuples(self):
        assert plugin._l1_ratios("auto") == (0.1, 0.5, 0.9)
        assert plugin._l1_ratios("ridge") == (0.1,)
        assert plugin._l1_ratios("lasso") == (0.9,)

    def test_no_pca_knob_promoted(self):
        """PCA 圧縮は実測で昇格ゲートを通らなかったため本モデルには載せない（ADR-0021）。"""
        assert "macro_pca_components" not in plugin.params_schema()

    def test_use_momentum_default_off(self):
        """モメンタムの既定 OFF は実測の結論（ADR-0045）＝惰性ではない。

        ON/OFF を同一 fold・同一 (ym,ec) 域で比較して4検定すべて補正後 α を通らず符号も負
        （M-6 rank-IC −0.0104 p=0.100 / 売り側 −0.0043 p=0.269）。**この既定は UI の初期値
        であると同時に本番 producer の設定**でもあり（`nightly_scores.NIGHTLY_PARAMS` は M-6 の
        default をそのまま使う）、変えると `macro_enet_scores` が「評価していない構成」で
        生成される。再検討するなら `python -m scripts.momentum_gate` を回してから。
        """
        assert coerce_params(plugin.params_schema(), {})["use_momentum"] is False

    def test_empty_fin_features_rejected(self):
        with pytest.raises(ValueError, match="財務特徴量"):
            _run(_params(fin_features=[], use_macro=False))

    def test_tuning_search_space_is_structural_only(self):
        """α/l1_ratio は学習 fold 内 CV が決めるため探索軸に含めない。"""
        _base, dims = plugin.tuning_search_space()
        names = {d.name for d in dims}
        assert names == {"use_momentum", "momentum_window"}


# ── 3. fold 設定（M-2 と同一）─────────────────────────────────────────────────

class TestFoldConfigMatchesM2:
    def test_walk_forward_called_with_m2_settings(self):
        captured: dict = {}

        def _spy(samples, names, **kw):
            captured.update(kw)
            return [], {}

        db, prices_by_co, fin_by_co, companies = _M2Smoke()._make_db()
        with patch("plugins.macro_enet.load_data", return_value=(prices_by_co, fin_by_co, companies)), \
             patch("plugins.macro_enet.preload_macro", return_value={}), \
             patch("plugins.macro_enet.get_producer_scores", return_value={}), \
             patch("plugins.macro_enet.walk_forward_cv_monthly", side_effect=_spy):
            plugin.execute(_params(use_macro=False), db)

        assert captured["min_train_months"] == 6
        assert captured["step_months"] == 3
        assert captured["embargo_months"] == LABEL_HORIZON_MONTHS == 12
        assert captured["return_residuals"] is True
        assert callable(captured["fit_predict"])
        # 本番の内側 CV は月の塊で区切る（#964・#968 で空白付き）＝各学習月の行数を 3 番目の引数で渡す
        assert captured["pass_train_groups"] is True


# ── 3.5 探索設定の単一ソース（Issue #452）─────────────────────────────────────

class TestSearchConfigSingleSource:
    """CV（候補実装）・最終学習・M-4 が同じ ElasticNet 探索設定を見ることを固定する。

    以前は同じ値を `macro_enet` と `model_candidates` の双方で宣言していたため、片方だけ
    書き換えると「CV は収束するのに最終学習だけ未収束」のような割れ方をしうる状態だった。
    """

    def test_constants_are_reexported_from_candidate_impl(self):
        import plugins.macro_enet as me
        import plugins.model_candidates as mc
        assert (me._L1_RATIOS, me._N_ALPHAS, me._CV_SPLITS, me._MAX_ITER) == (
            mc._EN_L1_RATIOS, mc._EN_N_ALPHAS, mc._EN_CV_SPLITS, mc._EN_MAX_ITER)

    def test_max_iter_calibrated_for_convergence(self):
        """max_iter は本番規模で収束する水準を保つ（#452 実測: 5000 は 17 fold 中 10 件が未収束）。"""
        import plugins.macro_enet as me
        assert me._MAX_ITER >= 50_000


# ── 3.6 内側 CV の区切り方（#971）──────────────────────────────────────────────

# 月ごとの社数をわざと不揃いにする（揃っていると行の区切りも月の境界に落ち、区切り方の差が出ない）。
_MONTH_SIZES = [40, 17, 33, 25, 38, 21, 29, 15, 36, 23, 31, 19, 27, 40, 22, 34, 18, 30, 26, 39]


def _noisy_months(seed=971, sizes=_MONTH_SIZES, n_cur=30, n_feat=6):
    """月ごとの学習パネル {ym: [(row, y), ...]}（月の昇順）と現在断面の行。"""
    rng = np.random.default_rng(seed)
    beta = np.array([0.6, -0.3, 0.2, 0.0, 0.0, 0.1])[:n_feat]
    by_ym: dict = {}
    for m, g in enumerate(sizes):
        X = rng.normal(size=(g, n_feat))
        y = X @ beta + rng.normal(scale=0.5, size=g)
        by_ym[f"20{20 + m // 12:02d}-{m % 12 + 1:02d}"] = [(X[i].tolist(), float(y[i]))
                                                          for i in range(g)]
    return by_ym, rng.normal(size=(n_cur, n_feat)).tolist()


def _scrambled(by_ym: dict, seed=964) -> dict:
    """同じ中身で、月の順を崩した辞書（辞書の順は月の昇順を保証しない）。"""
    keys = list(by_ym)
    order = np.random.default_rng(seed).permutation(len(keys))
    return {keys[i]: by_ym[keys[i]] for i in order}


def _final_reference(samples, current, l1_ratios):
    """修正前（#971 より前）の `_fit_final_and_score` の手順を書き写した参照実装（係数と μ̂）。"""
    from sklearn.linear_model import ElasticNetCV
    from sklearn.model_selection import TimeSeriesSplit

    from plugins.macro_enet import _CV_SPLITS, _MAX_ITER, _N_ALPHAS
    from plugins.utils import fit_feature_columns, normalize, transform_feature_row, winsorize

    n_feat = len(samples[0][0])
    X_tr, win_p, norm_p = fit_feature_columns([s[0] for s in samples], n_feat)
    y_w, _, _ = winsorize([s[1] for s in samples])
    y_z, y_mu, y_sd = normalize(y_w, "zscore")
    X_te = [transform_feature_row(r, win_p, norm_p) for r in current]
    splits = max(2, min(_CV_SPLITS, len(X_tr) // 2 - 1))
    model = ElasticNetCV(l1_ratio=list(l1_ratios), alphas=_N_ALPHAS,
                         cv=TimeSeriesSplit(n_splits=splits), max_iter=_MAX_ITER,
                         random_state=42, selection="cyclic")
    model.fit(np.asarray(X_tr, dtype=float)[:, 1:], np.asarray(y_z, dtype=float))
    mu = model.predict(np.asarray(X_te, dtype=float)[:, 1:]) * y_sd + y_mu
    return model.coef_.tolist(), mu.tolist()


class TestInnerCv:
    """M-6 の α・l1_ratio を選ぶ内側 CV の区切り方（#971）。`rows` の手順は #971 の前と1ビットも変えない。"""

    def test_production_default_is_months_purged(self):
        """#964 が `months` へ、#968 が `momentum_gate --inner-cv-purge`（2026-10-17）の結果で `months_purged` へ切り替えた。"""
        import plugins.macro_enet as me
        assert me._INNER_CV == "months_purged"

    def test_final_rows_is_bit_identical_to_the_pre_971_procedure(self):
        from plugins.macro_enet import _L1_RATIOS, _final_training_rows

        by_ym, current = _noisy_months()
        samples, groups = _final_training_rows(by_ym, "rows")
        assert groups is None
        want_coef, want_mu = _final_reference(samples, current, _L1_RATIOS)
        for kw in ({}, {"inner_cv": "rows"}):
            coefs, mu, _meta = MacroEnetPlugin._fit_final_and_score(samples, current, _L1_RATIOS, **kw)
            assert coefs == want_coef and mu == want_mu
        # 空振り防止: この検体では区切り方を変えると μ̂ が動く（一致が自明に通る検体ではない）
        m_rows, m_groups = _final_training_rows(by_ym, "months")
        _c, mu_m, _m = MacroEnetPlugin._fit_final_and_score(
            m_rows, current, _L1_RATIOS, inner_cv="months", train_groups=m_groups)
        assert mu_m != want_mu

    def test_rows_training_rows_keep_the_dict_order(self):
        """rows は修正前と同じ辞書の順の連結（本番の最終モデルの入力を動かさない）。"""
        from plugins.macro_enet import _final_training_rows

        by_ym = _scrambled(_noisy_months()[0])
        rows, groups = _final_training_rows(by_ym, "rows")
        assert rows == [s for v in by_ym.values() for s in v]
        assert groups is None

    def test_months_training_rows_are_sorted_by_month(self):
        from plugins.macro_enet import _final_training_rows

        by_ym, _cur = _noisy_months()
        scrambled = _scrambled(by_ym)
        assert list(scrambled) != sorted(scrambled)              # 月の順は実際に崩れている
        rows, groups = _final_training_rows({**scrambled, "2019-12": []}, "months")
        assert rows == [s for ym in sorted(by_ym) for s in by_ym[ym]]
        assert groups == [len(by_ym[ym]) for ym in sorted(by_ym)]   # 空の月は数えない

    def test_months_final_model_ignores_the_dict_order(self):
        """months の最終モデルは、月の順が崩れた辞書を渡しても月の昇順に連結して学習する。"""
        from plugins.macro_enet import _L1_RATIOS, _final_training_rows

        by_ym, current = _noisy_months()

        def fit(d, inner_cv):
            rows, groups = _final_training_rows(d, inner_cv)
            return MacroEnetPlugin._fit_final_and_score(
                rows, current, _L1_RATIOS, inner_cv=inner_cv, train_groups=groups)

        sorted_fit, scrambled_fit = fit(by_ym, "months"), fit(_scrambled(by_ym), "months")
        assert sorted_fit[0] == scrambled_fit[0] and sorted_fit[1] == scrambled_fit[1]
        # 空振り防止: rows は辞書の順に連結するので、同じ崩れ方で μ̂ が動く
        assert fit(by_ym, "rows")[1] != fit(_scrambled(by_ym), "rows")[1]

    def test_months_needs_the_month_sizes(self):
        from plugins.macro_enet import _L1_RATIOS

        samples, current = _noisy_panel(n_cur=5)
        with pytest.raises(ValueError, match="train_groups"):
            MacroEnetPlugin._fit_final_and_score(samples, current, _L1_RATIOS, inner_cv="months")

    def test_execute_passes_one_scheme_to_cv_and_final(self, monkeypatch):
        """CV と最終モデルは同じ `_INNER_CV` で回る（片方だけ切り替わると検証と本番の区切り方が割れる）。
        本番の既定（`months_purged`・#968）のまま回す。"""
        seen: dict = {}
        real = MacroEnetPlugin._fit_final_and_score

        def spy(*a, **kw):
            seen.update(kw)
            return real(*a, **kw)

        monkeypatch.setattr(MacroEnetPlugin, "_fit_final_and_score", staticmethod(spy))
        res = _run(_params(use_macro=False))
        assert res["cv_metrics"]["enet"]["n_folds"] > 0, "months_purged の CV で fold が1つも立たなかった"
        assert res["cv_diagnostics"]["inner_cv"] == "months_purged"
        assert 0 <= res["cv_diagnostics"]["inner_cv_gap"] <= LABEL_HORIZON_MONTHS
        assert seen["inner_cv"] == "months_purged"
        assert seen["train_groups"] and all(g > 0 for g in seen["train_groups"])

    def test_execute_rows_reaches_both_cv_and_final(self, monkeypatch):
        """定数1つを `rows` へ戻せば CV と最終モデルの両方が戻る（切り戻しの経路が生きている）。"""
        import plugins.macro_enet as me

        monkeypatch.setattr(me, "_INNER_CV", "rows")
        seen: dict = {}
        real = MacroEnetPlugin._fit_final_and_score

        def spy(*a, **kw):
            seen.update(kw)
            return real(*a, **kw)

        monkeypatch.setattr(MacroEnetPlugin, "_fit_final_and_score", staticmethod(spy))
        res = _run(_params(use_macro=False))
        assert res["cv_metrics"]["enet"]["n_folds"] > 0
        assert "inner_cv" not in res["cv_diagnostics"]      # rows は診断値に何も足さない
        assert seen["inner_cv"] == "rows"
        assert seen.get("train_groups") is None

    def test_purged_final_model_uses_month_sorted_rows(self):
        """months_purged（#979）も最終モデルは月の昇順に連結した行と各月の行数で学習する。"""
        from plugins.macro_enet import _L1_RATIOS, _final_training_rows

        by_ym, current = _noisy_months()
        rows, groups = _final_training_rows(_scrambled(by_ym), "months_purged")
        assert rows == [s for ym in sorted(by_ym) for s in by_ym[ym]]
        assert groups == [len(by_ym[ym]) for ym in sorted(by_ym)]
        _coefs, mu, _meta = MacroEnetPlugin._fit_final_and_score(
            rows, current, _L1_RATIOS, inner_cv="months_purged", train_groups=groups)
        assert len(mu) == len(current)
        with pytest.raises(ValueError, match="train_groups"):
            MacroEnetPlugin._fit_final_and_score(rows, current, _L1_RATIOS, inner_cv="months_purged")

    def test_execute_months_reaches_both_cv_and_final(self, monkeypatch):
        """定数1つを `months`（#968 の前の本番）へ戻せば CV と最終モデルの両方が戻る（切り戻しの経路が生きている）。"""
        import plugins.macro_enet as me

        monkeypatch.setattr(me, "_INNER_CV", "months")
        seen: dict = {}
        real = MacroEnetPlugin._fit_final_and_score

        def spy(*a, **kw):
            seen.update(kw)
            return real(*a, **kw)

        monkeypatch.setattr(MacroEnetPlugin, "_fit_final_and_score", staticmethod(spy))
        res = _run(_params(use_macro=False))
        assert res["cv_metrics"]["enet"]["n_folds"] > 0, "months の CV で fold が1つも立たなかった"
        assert res["cv_diagnostics"]["inner_cv"] == "months"
        assert "inner_cv_gap" not in res["cv_diagnostics"]   # 空白の印は months_purged だけ（#979）
        assert seen["inner_cv"] == "months"
        assert seen["train_groups"] and all(g > 0 for g in seen["train_groups"])


class TestInnerScore:
    """α・l1_ratio を選ぶ基準（#1116）。本番の既定は二乗誤差のままで、rank-IC の版は計測と判定の後でしか入れない。"""

    def test_production_default_is_still_mse(self):
        """切り替えは事前登録（docs/prereg/m6-inner-score.md）の計測と判定の後（#1112）。"""
        import plugins.macro_enet as me
        assert me._INNER_SCORE == "mse"

    def test_mse_final_model_is_unchanged(self):
        """既定の最終モデルは修正前の手順（`ElasticNetCV`）とビット一致し、メタの形も変えない。"""
        from plugins.macro_enet import _L1_RATIOS, _final_training_rows

        by_ym, current = _noisy_months()
        rows, groups = _final_training_rows(by_ym, "rows")
        want_coef, want_mu = _final_reference(rows, current, _L1_RATIOS)
        coefs, mu, meta = MacroEnetPlugin._fit_final_and_score(rows, current, _L1_RATIOS, inner_score="mse")
        assert coefs == want_coef and mu == want_mu
        assert "inner_score" not in meta and "inner_rank_ic" not in meta

    def test_rank_ic_final_model_chooses_by_rank_ic(self):
        """rank_ic の最終モデルは CV と同じ関数で選び、メタに基準と内側の点数を出す（二乗誤差とは別の組になる検体）。"""
        from plugins.macro_enet import _L1_RATIOS, _final_training_rows

        by_ym, current = _noisy_months()
        rows, groups = _final_training_rows(by_ym, "months_purged")
        _c, mu, meta = MacroEnetPlugin._fit_final_and_score(
            rows, current, _L1_RATIOS, inner_cv="months_purged", train_groups=groups, inner_score="rank_ic")
        _c2, mu_mse, meta_mse = MacroEnetPlugin._fit_final_and_score(
            rows, current, _L1_RATIOS, inner_cv="months_purged", train_groups=groups)
        assert meta["inner_score"] == "rank_ic" and meta["inner_rank_ic"] is not None
        assert meta["alpha_path_min"] <= meta["alpha"] <= meta["alpha_path_max"]
        assert len(mu) == len(current)
        assert (meta["alpha"], meta["l1_ratio"]) != (meta_mse["alpha"], meta_mse["l1_ratio"])   # 空振り防止
        with pytest.raises(ValueError, match="月で区切る"):
            MacroEnetPlugin._fit_final_and_score(rows, current, _L1_RATIOS, inner_score="rank_ic")

    def test_execute_passes_one_score_to_cv_and_final(self, monkeypatch):
        """定数1つを `rank_ic` にすれば CV と最終モデルの両方が切り替わる（片方だけ替わると検証と本番が割れる）。"""
        import plugins.macro_enet as me

        monkeypatch.setattr(me, "_INNER_SCORE", "rank_ic")
        seen: dict = {}
        real = MacroEnetPlugin._fit_final_and_score

        def spy(*a, **kw):
            seen.update(kw)
            return real(*a, **kw)

        monkeypatch.setattr(MacroEnetPlugin, "_fit_final_and_score", staticmethod(spy))
        res = _run(_params(use_macro=False))
        assert res["cv_metrics"]["enet"]["n_folds"] > 0, "rank_ic の CV で fold が1つも立たなかった"
        assert res["cv_diagnostics"]["inner_score"] == "rank_ic"
        assert seen["inner_score"] == "rank_ic"

    def test_execute_default_leaves_the_diagnostics_as_they_were(self, monkeypatch):
        """既定（mse）は診断値に選ぶ基準の印を足さない（夜間の診断値の形を変えない）。"""
        seen: dict = {}
        real = MacroEnetPlugin._fit_final_and_score

        def spy(*a, **kw):
            seen.update(kw)
            return real(*a, **kw)

        monkeypatch.setattr(MacroEnetPlugin, "_fit_final_and_score", staticmethod(spy))
        res = _run(_params(use_macro=False))
        assert "inner_score" not in res["cv_diagnostics"]
        assert seen["inner_score"] == "mse"


# ── 4. execute スモーク ───────────────────────────────────────────────────────

class TestExecuteSmoke:
    def test_required_keys(self):
        res = _run(_params(use_macro=False))
        required = {"cv_metrics", "selected_features", "feature_coefs", "cv_diagnostics",
                    "n_train_samples", "n_companies", "results", "model_type", "oof_backtest"}
        assert required <= set(res)

    def test_model_type(self):
        assert _run(_params(use_macro=False))["model_type"] == "elasticnet"

    def test_coefficients_align_with_feature_names(self):
        res = _run(_params(use_macro=False))
        assert set(res["feature_coefs"]) == set(res["selected_features"])
        assert all(isinstance(v, float) for v in res["feature_coefs"].values())

    def test_final_model_meta_reported(self):
        meta = _run(_params(use_macro=False))["final_model"]
        # 合成スモークデータは価格が完全な線形列で目的変数がほぼ定数のため、α パスの上端
        # （alpha_max = max|Xᵀy|/(n·l1_ratio)）自体が 0 に潰れうる。ここでは値域と型の契約だけ
        # 固定する（実データで α>0 が選ばれることは ADR-0021 の実測 α=0.062 が示す）。
        assert meta["alpha"] >= 0
        assert meta["l1_ratio"] in (0.1, 0.5, 0.9)
        assert 0 <= meta["n_nonzero"] <= meta["n_features"]

    def test_final_model_reports_alpha_path_edges(self):
        """夜間の診断（#726）が「α がパスの端か」を読めるよう、パスの両端と判定を返す。"""
        meta = _run(_params(use_macro=False))["final_model"]
        assert meta["l1_ratio_grid"] == [0.1, 0.5, 0.9]
        assert meta["alpha_path_min"] <= meta["alpha_path_max"]
        # 丸める前の α で判定する（表示用の alpha は 6桁に丸めてある）
        assert meta["alpha_path_min"] - 1e-6 <= meta["alpha"] <= meta["alpha_path_max"] + 1e-6
        assert isinstance(meta["alpha_at_path_min"], bool)
        assert isinstance(meta["alpha_at_path_max"], bool)

    def test_results_are_all_tradable_and_sorted(self):
        """今買える社を全件返す（top_n で切らない＝表の件数・λ・横軸は画面が切る・#807）。"""
        res = _run(_params(use_macro=False, top_n=5), n_companies=8)
        assert len(res["results"]) == res["n_companies"] == 8
        mus = [r["mu_raw"] for r in res["results"]]
        assert mus == sorted(mus, reverse=True)

    def test_result_rows_have_risk_axes(self):
        rows = _run(_params(use_macro=False))["results"]
        assert rows, "スモークDBで結果が空になった"
        for key in ("edinet_code", "company_name", "industry", "mu_raw", "r1", "r2", "r3", "r_macro"):
            assert key in rows[0]

    def test_oof_backtest_present(self):
        oof = _run(_params(use_macro=False))["oof_backtest"]
        assert "rank_ic" in oof and "n_periods" in oof


# ── 4.5 散布図の入力（#807）────────────────────────────────────────────────────

class TestViewParams:
    """λ・横軸・R3 ゲートは表示だけのパラメータ（サーバーは受け取って返すだけ・M-2 と同じ）。"""

    def test_defaults_keep_mu_order_and_r2_axis(self):
        """既定は λ=0（表は μ̂ の順＝OOF で検証済みの並び）・横軸 R2（macro_beta に依存しない）。"""
        p = coerce_params(plugin.params_schema(), {})
        assert p["lambda_risk"] == 0.0
        assert p["risk_axis"] == "r2"
        assert p["r3_gate"] == 0.0

    def test_risk_axis_membership_enforced(self):
        opts = {o["value"] for o in plugin.params_schema()["risk_axis"]["options"]}
        assert opts == {"r2", "r_macro"}
        with pytest.raises(ValueError):
            coerce_params(plugin.params_schema(), {"risk_axis": "r1"})

    def test_view_params_echoed_and_unused_by_model(self):
        """値は返るだけで μ̂ を変えない（変えると画面の再計算と食い違う）。"""
        a = _run(_params(use_macro=False))
        b = _run(_params(use_macro=False, lambda_risk=2.5, risk_axis="r_macro", r3_gate=0.2))
        assert (b["lambda_risk"], b["risk_axis"], b["r3_gate"]) == (2.5, "r_macro", 0.2)
        assert [r["mu_raw"] for r in a["results"]] == [r["mu_raw"] for r in b["results"]]


class TestRelativeMu:
    """相対 μ̂ = μ̂ − 今買える社の μ̂ 中央値（CONTEXT.md「相対 μ̂」）。"""

    def test_is_a_uniform_shift_centered_at_median(self):
        res = _run(_params(use_macro=False), n_companies=8)
        rows = res["results"]
        shifts = {round(r["mu_raw"] - r["mu_rel"], 6) for r in rows}
        # 全社に同じ量＝順位・パレート集合・U=μ−λR の並びは μ̂ と同じ（変わるのは目盛りだけ）
        assert len(shifts) == 1
        assert shifts.pop() == pytest.approx(res["mu_rel_center"], abs=1e-6)
        assert res["mu_rel_center"] == pytest.approx(
            statistics.median(r["mu_raw"] for r in rows), abs=1e-6)
        assert statistics.median(r["mu_rel"] for r in rows) == pytest.approx(0.0, abs=1e-6)

    def test_center_uses_tradable_companies_only(self):
        """中央値は表示する（今買える）社だけで取る＝廃止社の μ̂ に引っ張られない（#806）。"""
        db, prices_by_co, fin_by_co, companies = _M2Smoke()._make_db(n_companies=6)
        with patch("plugins.macro_enet.load_data", return_value=(prices_by_co, fin_by_co, companies)), \
             patch("plugins.macro_enet.preload_macro", return_value={}), \
             patch("plugins.macro_enet.get_producer_scores", return_value={}), \
             patch("database.non_tradable_breakdown",
                   return_value={"delisted": {"E00000", "E00001"}, "stale": set()}):
            res = plugin.execute(_params(use_macro=False), db)
        shown = res["results"]
        assert {r["edinet_code"] for r in shown} == {"E00002", "E00003", "E00004", "E00005"}
        assert res["mu_rel_center"] == pytest.approx(
            statistics.median(r["mu_raw"] for r in shown), abs=1e-6)


def _noisy_panel(seed=807, n_train=300, n_cur=40, n_feat=6):
    """ノイズ入りの線形パネル。完全線形の検体だと全社の μ̂ が揃い、合計の一致が空振りする。"""
    rng = np.random.default_rng(seed)
    beta = np.array([0.8, -0.5, 0.3, 0.0, 0.0, 0.2])[:n_feat]
    X = rng.normal(size=(n_train, n_feat))
    y = X @ beta + rng.normal(scale=0.5, size=n_train)
    samples = [(X[i].tolist(), float(y[i])) for i in range(n_train)]
    current = rng.normal(size=(n_cur, n_feat)).tolist()
    return samples, current


class TestBreakdown:
    """予測の内訳（#807）: 基準 + Σ寄与 = μ̂ を近似なしで満たす（線形モデルなので）。"""

    def test_sums_to_mu_on_noisy_panel(self):
        samples, current = _noisy_panel()
        coefs, mu, _meta, bd = MacroEnetPlugin._fit_final_and_score(
            samples, current, (0.5,), return_breakdown=True)
        mu = np.asarray(mu)
        assert bd["contrib"].shape == (len(current), len(current[0]))
        np.testing.assert_allclose(bd["base"] + bd["contrib"].sum(axis=1), mu, atol=1e-9)
        # 空振り防止: 内訳が「全社同じ」「基準だけ」だと一致は自明に通る
        assert np.std(mu) > 0.1
        assert sum(1 for c in coefs if c != 0.0) >= 2
        assert np.abs(bd["contrib"].sum(axis=1)).max() > 0.1
        assert np.ptp(bd["contrib"], axis=0).max() > 0.1

    def test_default_keeps_three_tuple_for_m4(self):
        """M-4（macro_ensemble）は3つ組で呼ぶ＝既定の戻り値の形を変えない。"""
        samples, current = _noisy_panel(n_cur=5)
        out = MacroEnetPlugin._fit_final_and_score(samples, current, (0.5,))
        assert len(out) == 3

    def test_rows_sum_to_mu_raw(self):
        res = _run(_params(use_macro=False), n_companies=8)
        base = res["breakdown_base"]
        for r in res["results"]:
            total = base + r["contrib_macro"] + sum(r["contrib"].values()) + r["contrib_size"]
            assert total == pytest.approx(r["mu_raw"], abs=1e-4)

    def test_macro_columns_fold_into_one_row_and_zero_coefs_dropped(self):
        """マクロ列は「マクロ環境（全社共通）」1行へ合算し、係数 0 の列は内訳に並べない。"""
        def _fake_fit(all_samples, current_rows, l1_ratios, return_breakdown=False, **_inner_cv):
            n, k = len(current_rows), len(current_rows[0])
            contrib = np.random.default_rng(1).normal(size=(n, k))
            coefs = [1.0] * k
            coefs[0] = 0.0                    # L1 で落ちた列
            contrib[:, 0] = 0.0
            base = 0.05
            mu = (base + contrib.sum(axis=1)).tolist()
            return coefs, mu, {}, {"base": base, "contrib": contrib}

        # 検体はマクロ値を持たない（全欠測）。系列を絞らないと充足率下限で全サンプルが落ちる。
        two = [o["value"] for o in plugin.params_schema()["macro_features"]["options"]][:2]
        params = _params(use_macro=True, macro_features=two)
        with patch.object(MacroEnetPlugin, "_fit_final_and_score", staticmethod(_fake_fit)):
            res = _run(params)
        macro = set(params["macro_features"])
        feats = res["selected_features"]
        assert macro & set(feats), "マクロ列が特徴量に入っていない（検体が主題を踏んでいない）"
        for r in res["results"]:
            assert not (macro & set(r["contrib"]))
            assert feats[0] not in r["contrib"]
            assert r["contrib_macro"] != 0.0
            total = (res["breakdown_base"] + r["contrib_macro"] + sum(r["contrib"].values())
                     + r["contrib_size"])
            assert total == pytest.approx(r["mu_raw"], abs=1e-4)

    def test_no_macro_means_zero_macro_row(self):
        for r in _run(_params(use_macro=False))["results"]:
            assert r["contrib_macro"] == 0.0


# ── 4.6 規模の中立化（#957・#995）──────────────────────────────────────────────

def _pearson(a, b) -> float:
    return float(np.corrcoef(np.asarray(a, float), np.asarray(b, float))[0, 1])


def _sized(n=200, slope=0.8, seed=995):
    """予測 = slope × log 時価総額 ＋ ノイズ。補間で一致が空振りしないようノイズを入れる。"""
    rng = np.random.default_rng(seed)
    xs = rng.normal(10.0, 1.5, size=n)
    preds = slope * xs + rng.normal(0.0, 0.3, size=n)
    return preds.tolist(), xs.tolist()


class TestNeutralizeSize:
    """`macro_snapshots.neutralize_size`（本番の形: 傾きの分を除き、x のある行の平均は保つ）。"""

    def test_removes_the_size_slope_and_keeps_the_level(self):
        from plugins.macro_snapshots import neutralize_size
        preds, xs = _sized()
        assert _pearson(preds, xs) > 0.9                     # 検体は実際に規模と強く相関している
        out, slope, n_missing = neutralize_size(preds, xs)
        assert n_missing == 0
        assert slope == pytest.approx(0.8, abs=0.1)
        assert abs(_pearson(out, xs)) < 1e-10
        assert statistics.mean(out) == pytest.approx(statistics.mean(preds), abs=1e-12)
        # 補正なしとは違う（空振りしていない）
        assert max(abs(a - b) for a, b in zip(out, preds)) > 0.5

    def test_rows_without_cap_are_left_as_they_are(self):
        from plugins.macro_snapshots import neutralize_size
        preds, xs = _sized(n=40)
        missing = {0, 7, 19}
        xs_m = [None if j in missing else x for j, x in enumerate(xs)]
        out, slope, n_missing = neutralize_size(preds, xs_m)
        assert n_missing == 3
        for j in missing:
            assert out[j] == preds[j]
        kept = [j for j in range(len(preds)) if j not in missing]
        # 傾きと平均は x のある行だけで取る
        assert abs(_pearson([out[j] for j in kept], [xs[j] for j in kept])) < 1e-10
        assert statistics.mean(out[j] for j in kept) == pytest.approx(
            statistics.mean(preds[j] for j in kept), abs=1e-12)
        assert slope != 0.0

    @pytest.mark.parametrize("n, same_size", [(2, False), (5, True)])
    def test_no_usable_slope_leaves_values_unchanged(self, n, same_size):
        """3社未満・x が全社同じなら傾きは 0 で、値は変わらない（ゲートの残差と違い平均も引かない）。"""
        from plugins.macro_snapshots import neutralize_size
        preds, xs = _sized(n=n)
        if same_size:
            xs = [9.0] * n
        out, slope, _m = neutralize_size(preds, xs)
        assert slope == 0.0
        assert out == pytest.approx(preds, abs=0)

    def test_no_cap_at_all_is_a_no_op(self):
        from plugins.macro_snapshots import neutralize_size
        out, slope, n_missing = neutralize_size([0.1, 0.2, 0.3], [None, None, None])
        assert out == [0.1, 0.2, 0.3] and slope == 0.0 and n_missing == 3

    def test_by_ym_keeps_rows_order_and_realized_values(self):
        """OOF 版は行を落とさず並びも保つ（r3・conformal は index で突合する）。実現値は触らない。"""
        from plugins.macro_snapshots import neutralize_size_by_ym
        preds, xs = _sized(n=30)
        ecs = [f"E{k:05d}" for k in range(30)]
        resid = {"2024-06": [(p, float(k)) for k, p in enumerate(preds)]}
        meta = {"2024-06": [(ec, "業種") for ec in ecs]}
        logcap = {("2024-06", ec): x for ec, x in zip(ecs, xs) if ec != "E00004"}
        out, missing = neutralize_size_by_ym(resid, meta, logcap)
        assert missing == 1
        assert len(out["2024-06"]) == 30
        assert [y for _p, y in out["2024-06"]] == [float(k) for k in range(30)]
        assert out["2024-06"][4][0] == preds[4]
        assert out["2024-06"][5][0] != preds[5]


class TestCurrentMarketCaps:
    """現断面の時価総額は、その社の μ̂ が使った通期の行（社ごとの snap_date で選ぶ）から取る。"""

    def test_uses_the_row_the_current_snapshot_used(self):
        import math
        from collections import namedtuple
        from plugins.macro_snapshots import log_market_caps_current
        Fin = namedtuple("Fin", ("period_end",))
        fins = {"E1": [Fin("2025-03-31"), Fin("2026-03-31")], "E2": [Fin("2026-03-31")]}
        caps = {("E1", "2025-03-31"): 1000.0, ("E1", "2026-03-31"): 5000.0,
                ("E2", "2026-03-31"): 0.0}
        current = {"E1": ([], {"snap_date": "2026-05-01"}),     # 2026-03-31 は 5/15 まで使えない
                   "E2": ([], {"snap_date": "2026-06-01"}),     # 時価総額 0 は当てない
                   "E3": ([], {"snap_date": "2026-06-01"})}     # 財務の行が無い
        got = log_market_caps_current(current, fins, caps)
        assert got == {"E1": pytest.approx(math.log(1000.0))}


def _run_sized(params, n_companies=8, caps_for=None, size_neutral=True, spies=None):
    """時価総額を差し替えて execute を回す。最終モデルは規模と相関した μ̂ を返す偽物に替える
    （スモーク DB の価格は完全な線形列で、本物の μ̂ はほぼ全社同じ＝傾きが空振りする）。"""
    db, prices_by_co, fin_by_co, companies = _M2Smoke()._make_db(n_companies=n_companies)
    codes = sorted(fin_by_co)
    caps_for = caps_for or {ec: float(np.exp(8.0 + k)) for k, ec in enumerate(codes)}
    caps = {(ec, str(fin_by_co[ec][0].period_end)[:10]): mc for ec, mc in caps_for.items()}

    def _fake_fit(all_samples, current_rows, l1_ratios, return_breakdown=False, **_inner_cv):
        n, k = len(current_rows), len(current_rows[0])
        rng = np.random.default_rng(3)
        contrib = rng.normal(scale=0.001, size=(n, k))
        contrib[:, 0] = -0.05 * np.arange(n)      # 大きい社ほど低い（#957 の向き・社は edinet_code 順）
        base = 0.05
        mu = (base + contrib.sum(axis=1)).tolist()
        return [1.0] * k, mu, {}, {"base": base, "contrib": contrib}

    with patch("plugins.macro_enet.load_data", return_value=(prices_by_co, fin_by_co, companies)), \
         patch("plugins.macro_enet.preload_macro", return_value={}), \
         patch("plugins.macro_enet.get_producer_scores", return_value={}), \
         patch("plugins.macro_enet.load_market_caps", return_value=caps), \
         patch("plugins.macro_enet._SIZE_NEUTRAL", size_neutral), \
         patch.object(MacroEnetPlugin, "_fit_final_and_score", staticmethod(_fake_fit)), \
         patch("database.non_tradable_codes", return_value=set()):
        if spies:
            with spies:
                return plugin.execute(params, db), caps_for
        return plugin.execute(params, db), caps_for


class TestSizeNeutralInExecute:
    def test_current_mu_loses_the_size_slope_and_breakdown_still_sums(self):
        import math
        res, caps = _run_sized(_params(use_macro=False))
        off, _ = _run_sized(_params(use_macro=False), size_neutral=False)
        rows = {r["edinet_code"]: r for r in res["results"]}
        raw = {r["edinet_code"]: r["mu_raw"] for r in off["results"]}
        xs = [math.log(caps[ec]) for ec in rows]
        assert _pearson([raw[ec] for ec in rows], xs) < -0.9          # 補正前は規模と強く負に相関
        assert abs(_pearson([rows[ec]["mu_raw"] for ec in rows], xs)) < 1e-3
        # 水準（平均）は保つ・補正なしとは違う
        assert statistics.mean(r["mu_raw"] for r in rows.values()) == pytest.approx(
            statistics.mean(raw.values()), abs=1e-5)
        assert max(abs(rows[ec]["mu_raw"] - raw[ec]) for ec in rows) > 0.05
        for r in rows.values():
            total = (res["breakdown_base"] + r["contrib_macro"] + sum(r["contrib"].values())
                     + r["contrib_size"])
            assert total == pytest.approx(r["mu_raw"], abs=1e-4)
            assert r["contrib_size"] == pytest.approx(r["mu_raw"] - raw[r["edinet_code"]], abs=1e-5)
        info = res["size_neutral"]
        assert info["n_companies"] == 8 and info["n_without_cap"] == 0
        assert info["slope"] < 0
        assert off["size_neutral"] is None
        assert all(r["contrib_size"] == 0.0 for r in off["results"])

    def test_company_without_cap_is_kept_unadjusted(self):
        caps = {f"E{k:05d}": float(np.exp(8.0 + k)) for k in range(8) if k != 3}
        res, _ = _run_sized(_params(use_macro=False), caps_for=caps)
        off, _ = _run_sized(_params(use_macro=False), size_neutral=False)
        row = next(r for r in res["results"] if r["edinet_code"] == "E00003")
        raw = next(r for r in off["results"] if r["edinet_code"] == "E00003")
        assert row["mu_raw"] == pytest.approx(raw["mu_raw"], abs=1e-9)
        assert row["contrib_size"] == 0.0
        assert res["size_neutral"]["n_without_cap"] == 1
        assert len(res["results"]) == 8                               # 社を落とさない

    def test_oof_r3_and_conformal_read_the_neutralized_residuals(self):
        """評価（oof_bt）・r3・conformal は、中立化した同じ OOF の予測から作る（片方だけだと割れる）。"""
        from contextlib import ExitStack
        import plugins.macro_enet as me

        seen: dict = {}
        real_neutralize, real_oof = me.neutralize_size_by_ym, me.oof_backtest
        real_conf, real_r3 = me.conformal_bucket_halfwidths, me.r3_buckets

        def _spy_neutralize(resid, meta, logcap):
            out = real_neutralize(resid, meta, logcap)
            seen["neutral"] = out[0]
            seen["raw"] = resid
            return out

        def _spy_oof(resid, **kw):
            seen["oof_in"] = resid
            return real_oof(resid, **kw)

        def _spy_conf(resid, meta, *a, **kw):
            seen["conf_in"] = resid
            return real_conf(resid, meta, *a, **kw)

        def _spy_r3(resid, meta):
            seen["r3_in"] = resid
            return real_r3(resid, meta)

        stack = ExitStack()
        stack.enter_context(patch("plugins.macro_enet.neutralize_size_by_ym", _spy_neutralize))
        stack.enter_context(patch("plugins.macro_enet.oof_backtest", _spy_oof))
        stack.enter_context(patch("plugins.macro_enet.conformal_bucket_halfwidths", _spy_conf))
        stack.enter_context(patch("plugins.macro_enet.r3_buckets", _spy_r3))
        res, _ = _run_sized(_params(use_macro=False), spies=stack)
        assert seen["neutral"], "OOF が空（検体が CV を1回も回していない）"
        assert seen["oof_in"] is seen["neutral"]
        assert seen["conf_in"] is seen["neutral"]
        assert seen["r3_in"] is seen["neutral"]
        assert res["size_neutral"]["oof_rows_without_cap"] == 0
        assert sum(len(v) for v in seen["neutral"].values()) == sum(len(v) for v in seen["raw"].values())


# ── 5. tuning 早期 return（model_comparison 高速化）───────────────────────────

class TestTuningObjectiveOnly:
    def test_early_return_skips_scoring(self):
        from database import tuning_objective_only
        with tuning_objective_only():
            res = _run(_params(use_macro=False))
        assert res["results"] == []
        assert res["n_companies"] == 0
        assert res["feature_coefs"] == {}
        assert "oof_backtest" in res           # 比較ビューが読む値は返る


# ── 6. 昇格しなかった軸を持ち込んでいないこと ────────────────────────────────

class TestPromotionScope:
    def test_feature_names_are_raw_not_compressed(self):
        """マクロ列は主成分へ畳まず生のまま使う（PCA は昇格対象外・ADR-0021）。"""
        res = _run(_params(use_macro=False))
        assert not any(n.startswith("macro_pc") for n in res["selected_features"])


# ── 7. producer 往復（in-memory SQLite・conftest の db fixture・Issue #396）───────

class TestProducer:
    def test_replace_and_read_round_trip(self, db):
        from database import get_macro_enet_scores, replace_macro_enet_scores
        n = replace_macro_enet_scores(
            db,
            [{"edinet_code": "E1", "mu": 0.12, "r1_prime": 0.30},
             {"edinet_code": "E2", "mu": None, "r1_prime": 0.10}],
            "2026-07-01")
        assert n == 1                      # mu=None はスキップ
        assert get_macro_enet_scores(db) == {"E1": 0.12}
        assert plugin.produced_output(db) is True

        scores = plugin.read_producer_scores(db)
        assert scores["E1"]["mu"] == pytest.approx(0.12)
        assert scores["E1"]["r1_prime"] == pytest.approx(0.30)   # 確実性軸（区間半幅）
        assert "r_macro" in scores["E1"]                          # macro_beta 未蓄積なら None

    def test_r1_prime_optional(self, db):
        """r1_prime を渡さなくても保存でき、読むと None になる。"""
        from database import replace_macro_enet_scores
        replace_macro_enet_scores(db, [{"edinet_code": "E1", "mu": 0.1}], "2026-07-01")
        assert plugin.read_producer_scores(db)["E1"]["r1_prime"] is None

    def test_replace_is_snapshot_overwrite(self, db):
        from database import get_macro_enet_scores, replace_macro_enet_scores
        replace_macro_enet_scores(db, [{"edinet_code": "E1", "mu": 0.1}], "2026-07-01")
        replace_macro_enet_scores(db, [{"edinet_code": "E2", "mu": 0.2}], "2026-07-02")
        assert get_macro_enet_scores(db) == {"E2": 0.2}

    def test_dry_run_noop(self, db):
        """探索中（tuning_dry_run）は中間候補で producer を上書きしない（Issue #264）。"""
        import database
        from database import get_macro_enet_scores, replace_macro_enet_scores
        with database.tuning_dry_run():
            n = replace_macro_enet_scores(db, [{"edinet_code": "E1", "mu": 0.1}], None)
        assert n == 0
        assert get_macro_enet_scores(db) == {}

    def test_execute_persists_producer(self):
        """execute() 末尾で μ̂ と r1_prime が macro_enet_scores へ渡る（sell_ranking の入力）。"""
        with patch("database.replace_macro_enet_scores") as m:
            res = _run(_params(use_macro=False))
        assert m.call_count == 1
        rows, snap = m.call_args[0][1], m.call_args[0][2]
        assert len(rows) == res["n_companies"]
        assert {"edinet_code", "mu", "r1_prime"} == set(rows[0])
        assert all(r["mu"] is not None for r in rows)
        assert snap is None or len(snap) == 10          # "YYYY-MM-DD"

    def test_execute_skips_persist_in_objective_only(self):
        """探索の早期 return 経路では永続化しない（全社スコアリング前に return するため）。"""
        from database import tuning_objective_only
        with patch("database.replace_macro_enet_scores") as m:
            with tuning_objective_only():
                _run(_params(use_macro=False))
        assert m.call_count == 0


class TestSellQuantileRide:
    """売り専用の候補 S2 の相乗り（#1202）: M-6 と同じ学習行・現断面・規模の中立化で解き、別の表へ保存する。

    合成の DB（4 社）では S2 の予測が全社同じになるかがデータで揺れるので、保存までの配線は学習器を差し替えて
    決め打ちにし、学習器そのものは月ごとのパネル（`_noisy_months`・信号あり）で確かめる。
    """

    @staticmethod
    def _const_maker(value=0.05):
        """全社に同じ値を返す fit_predict を作る差し替え（係数が全て 0 の回を模す）。"""
        def maker(**_kw):
            return lambda train, test, train_groups=None: ([value] * len(test), [0.0] * len(test))
        return maker

    @staticmethod
    def _ramp_maker():
        """社ごとに違う値を返す fit_predict を作る差し替え。"""
        def maker(**_kw):
            return lambda train, test, train_groups=None: ([0.01 * i for i in range(len(test))],
                                                           [0.0] * len(test))
        return maker

    def test_table_round_trip(self, db):
        import database
        from database import get_sell_quantile_scores, replace_sell_quantile_scores
        n = replace_sell_quantile_scores(
            db, [{"edinet_code": "E1", "q20": -0.12}, {"edinet_code": "E2", "q20": None}], "2026-11-12")
        assert n == 1                                   # q20 が None の行は保存しない
        assert get_sell_quantile_scores(db) == {"q20": {"E1": -0.12}, "snapshot_date": "2026-11-12"}
        assert replace_sell_quantile_scores(db, [], "2026-11-13") == 0   # 全社同値の回は空で全置換
        assert get_sell_quantile_scores(db) == {"q20": {}, "snapshot_date": None}
        with database.tuning_dry_run():
            assert replace_sell_quantile_scores(db, [{"edinet_code": "E1", "q20": 0.1}], None) == 0
        assert get_sell_quantile_scores(db)["q20"] == {}

    def test_writes_declares_the_table(self):
        """画面の実行前の確認（ADR-0072）に「保存します」として出る。"""
        assert plugin.writes == ("macro_enet_scores", "sell_quantile_scores")

    def test_fit_is_the_measured_learner_with_m6_settings(self):
        """予測は計測（#1158）と同じ学習器・M-6 の l1_ratio・内側 CV・分割数から出る（書き写さない）。"""
        from plugins.macro_enet import _CV_SPLITS, _INNER_CV, _final_training_rows
        from plugins.model_candidates import make_quantile_enet_fit_predict

        by_ym, current = _noisy_months()
        rows, groups = _final_training_rows(by_ym, _INNER_CV)
        l1 = MacroEnetPlugin._l1_ratios("auto")
        got = MacroEnetPlugin._fit_sell_quantile(rows, current, groups, l1, None)
        want, _ = make_quantile_enet_fit_predict(l1_ratios=l1, cv_splits=_CV_SPLITS, inner_cv=_INNER_CV)(
            rows, [(r, 0.0) for r in current], groups)
        assert got["info"]["flat"] is False
        assert got["preds"] == pytest.approx(want, abs=1e-12)
        assert got["info"]["n_rows"] == len(current)
        assert set(got["info"]) == {"flat", "n_rows", "alpha", "l1_ratio", "n_nonzero", "alpha_at_path_min",
                                    "alpha_at_path_max", "n_iter_capped", "seconds"}

    def test_size_neutralization_is_the_same_as_m6(self):
        from plugins.macro_enet import _INNER_CV, _final_training_rows
        from plugins.macro_snapshots import neutralize_size

        by_ym, current = _noisy_months()
        rows, groups = _final_training_rows(by_ym, _INNER_CV)
        l1 = MacroEnetPlugin._l1_ratios("auto")
        raw = MacroEnetPlugin._fit_sell_quantile(rows, current, groups, l1, None)["preds"]
        caps = [float(i % 7) + 20.0 if i % 5 else None for i in range(len(current))]   # 時価総額の無い社も混ぜる
        got = MacroEnetPlugin._fit_sell_quantile(rows, current, groups, l1, caps)["preds"]
        assert got == pytest.approx(neutralize_size(raw, caps)[0], abs=1e-12)

    def test_flat_predictions_are_not_kept(self, monkeypatch):
        monkeypatch.setattr("plugins.macro_enet.make_quantile_enet_fit_predict", self._const_maker())
        by_ym, current = _noisy_months()
        got = MacroEnetPlugin._fit_sell_quantile([s for v in by_ym.values() for s in v], current, None,
                                                 (0.5,), [20.0 + i for i in range(len(current))])
        assert got["preds"] is None
        assert got["info"]["flat"] is True and got["info"]["n_rows"] == 0

    def test_execute_saves_the_same_companies_and_asof_as_m6(self, monkeypatch):
        monkeypatch.setattr("plugins.macro_enet.make_quantile_enet_fit_predict", self._ramp_maker())
        with patch("database.replace_macro_enet_scores") as m6, \
             patch("database.replace_sell_quantile_scores", return_value=4) as s2:
            res = _run(_params(use_macro=False))
        assert m6.call_count == 1 and s2.call_count == 1
        m6_rows, s2_rows = m6.call_args[0][1], s2.call_args[0][1]
        assert {r["edinet_code"] for r in s2_rows} == {r["edinet_code"] for r in m6_rows}
        assert set(s2_rows[0]) == {"edinet_code", "q20"}
        assert s2.call_args[0][2] == m6.call_args[0][2]                       # 同じ断面の日付
        assert s2.call_args.kwargs["n_stale"] == m6.call_args.kwargs["n_stale"]
        assert res["sell_quantile"]["flat"] is False and res["sell_quantile"]["n_saved"] == 4

    def test_execute_empties_the_table_when_flat(self, monkeypatch):
        monkeypatch.setattr("plugins.macro_enet.make_quantile_enet_fit_predict", self._const_maker())
        with patch("database.replace_macro_enet_scores"), \
             patch("database.replace_sell_quantile_scores", return_value=0) as s2:
            res = _run(_params(use_macro=False))
        assert s2.call_count == 1 and s2.call_args[0][1] == []
        assert res["sell_quantile"]["flat"] is True

    def test_failure_does_not_stop_m6_and_is_reported(self, monkeypatch):
        def boom(**_kw):
            raise RuntimeError("S2 が解けない")
        monkeypatch.setattr("plugins.macro_enet.make_quantile_enet_fit_predict", boom)
        with patch("database.replace_macro_enet_scores") as m6, \
             patch("database.replace_sell_quantile_scores") as s2:
            res = _run(_params(use_macro=False))
        assert m6.call_count == 1                          # M-6 の μ̂ は保存される
        assert s2.call_count == 0                          # S2 の表は前回のまま（M-6 と日付が食い違えば倒れる）
        assert "RuntimeError: S2 が解けない" in res["sell_quantile"]["error"]
        assert res["results"]                              # 画面の結果も返る

    def test_save_failure_is_reported_not_swallowed(self, monkeypatch):
        monkeypatch.setattr("plugins.macro_enet.make_quantile_enet_fit_predict", self._ramp_maker())
        with patch("database.replace_macro_enet_scores"), \
             patch("database.replace_sell_quantile_scores", side_effect=RuntimeError("書けない")):
            res = _run(_params(use_macro=False))
        assert "RuntimeError: 書けない" in res["sell_quantile"]["persist_error"]

    def test_cancel_is_not_swallowed(self, monkeypatch):
        from plugins import progress

        def cancelled(**_kw):
            raise progress.AnalysisCancelled()
        monkeypatch.setattr("plugins.macro_enet.make_quantile_enet_fit_predict", cancelled)
        by_ym, current = _noisy_months()
        with pytest.raises(progress.AnalysisCancelled):
            MacroEnetPlugin._fit_sell_quantile([s for v in by_ym.values() for s in v], current, None, (0.5,), None)

    def test_objective_only_does_not_fit_or_save_s2(self, monkeypatch):
        """探索の早期 return は最終学習より前＝S2 も解かない・書かない。"""
        from database import tuning_objective_only
        spy = []
        monkeypatch.setattr(MacroEnetPlugin, "_fit_sell_quantile",
                            staticmethod(lambda *a, **k: spy.append(1) or {"preds": None, "info": {}}))
        with patch("database.replace_sell_quantile_scores") as s2:
            with tuning_objective_only():
                res = _run(_params(use_macro=False))
        assert spy == [] and s2.call_count == 0 and "sell_quantile" not in res


class TestUntradableHidden:
    """廃止・価格停止の社は results から外れ、保存する μ̂ には残る（#806）。

    M-6 では株価が止まった日のマクロ値で μ̂ が押し上がり、上位30のうち23社が廃止社だった。
    """

    def test_hidden_from_results_but_persisted(self):
        db, prices_by_co, fin_by_co, companies = _M2Smoke()._make_db()
        persisted: list[dict] = []
        with patch("plugins.macro_enet.load_data", return_value=(prices_by_co, fin_by_co, companies)), \
             patch("plugins.macro_enet.preload_macro", return_value={}), \
             patch("plugins.macro_enet.get_producer_scores", return_value={}), \
             patch("database.non_tradable_breakdown",
                   return_value={"delisted": {"E00001"}, "stale": {"E00002"}}), \
             patch("database.replace_macro_enet_scores",
                   side_effect=lambda db, rows, *a, **k: persisted.extend(rows)):
            result = plugin.execute(_params(use_macro=False), db)

        assert {it["edinet_code"] for it in result["results"]} == {"E00000", "E00003"}
        assert {r["edinet_code"] for r in persisted} == set(companies)
        assert result["untradable_excluded"] == {"delisted": 1, "stale": 1, "fallback": False}
        assert result["n_companies"] == len(companies)


class TestScreenWiring:
    """画面側（static/js/analysis.js）が応答のキーを読んでいること（#807）。

    JS の実行環境は CI に無いので文字列で縛る。キー名がずれても失敗としては現れず、
    散布図が空になる・内訳が開かないだけになる。
    """

    @staticmethod
    def _js() -> str:
        import os
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return open(os.path.join(root, "static", "js", "analysis.js"), encoding="utf-8").read()

    def test_renderer_registered(self):
        assert "'macro_enet':        renderMacroEnet," in self._js()

    def test_reads_view_keys(self):
        js = self._js()
        for key in ("mu_rel", "mu_rel_center", "breakdown_base", "contrib_macro", "item.contrib"):
            assert key in js, key

    def test_rows_use_delegation_not_inline_onclick(self):
        """インラインの onclick は CSP（script-src-attr）で遮断され、行クリックが黙って効かない。"""
        js = self._js()
        assert 'data-click="_rrSelectRow"' in js
        assert "CustomEvent('mg-shap'" not in js
