"""tests/test_macro_gbdt_rank.py — M-5 MacroGbdtRankPlugin テスト（Issue #362 / ADR-0017）

M-2（macro_gbdt）の rank-IC 整合版。学習目的を MSE→learning-to-rank（rank:pairwise 既定）へ
差し替えた兄弟モデル。execute() 本体は M-2 から継承し、4フックのみ override する。

テスト観点:
  1. meta   : 登録・ui_order=540・producer を持たない（produced_output=False / read=空）
  2. coerce : objective select の membership 検証・M-2 スキーマ継承
  3. labels : _prep_rank_labels（pairwise 素通し / ndcg 非負グレード・上限クリップ）
  4. cv     : walk_forward_cv_monthly(pass_train_groups=True) が 3 引数コールバックで XGBRanker を
              月クエリグループ学習し、oof_backtest で rank-IC を出す（DB 非依存・合成データ）
  5. compat : pass_train_groups=False（既定）は従来の 2 引数呼び出しで不変（M-2 回帰保護）
  6. smoke  : execute が model_type=xgboost_ranker を返し producer を永続化しない
  7. 止め方 : early_stopping_split（#1582）。既定は不変・検証は月の境界・使えない組み合わせは学習の前に拒否
"""
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from plugins.macro_gbdt import _tail_month_valid_rows
from plugins.macro_gbdt_rank import (
    MacroGbdtRankPlugin,
    _make_xgb_rank_fit_predict,
    _prep_rank_labels,
    _split_tail_months,
    _NDCG_GRADES,
)
from plugins.utils import coerce_params, walk_forward_cv_monthly
from plugins.macro_snapshots import oof_backtest
# M-2 スモーク用 DB ビルダーを流用（同一母集団で純比較の前提を共有）。
# エイリアスは Test* を避ける（pytest による二重 collection 防止）。
from tests.test_macro_gbdt import TestExecuteSmoke as _M2Smoke

plugin = MacroGbdtRankPlugin()


# ── 1. meta ───────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _no_tradable_lookup(monkeypatch):
    """producer の as-of の母集団判定（#780）を素通しにする。

    このファイルの execute は MagicMock の db で回すことが多く、`stale_price_codes` の
    比較式（`sub.c.d < cutoff`）が組めず TypeError になる。母集団の判定そのものはここの
    主題ではなく、tests/test_tradable_universe.py が実 DB（SQLite）で縛る。空集合なら
    as-of は全行の代表値＝変更前と同じ値になるので、既存の assert はそのまま読める。
    """
    monkeypatch.setattr("database.non_tradable_codes", lambda db: set())


class TestPluginMeta:
    def test_registered_in_registry(self):
        import plugins as reg
        assert isinstance(reg.get_plugin("macro_gbdt_rank"), MacroGbdtRankPlugin)

    def test_name_label(self):
        assert plugin.name == "macro_gbdt_rank"
        assert plugin.label.endswith("（M-5）")   # 画面の表記は「手法名（M 番号）」（CONTEXT.md）

    def test_ui_order_after_m4(self):
        assert plugin.ui_order == 540

    def test_category(self):
        assert plugin.category == "比較用のモデル"

    def test_heavy(self):
        assert plugin.heavy is True

    def test_no_producer_output(self):
        """順位スコアはリターン単位でないため producer を持たない（sell_ranking へ流さない）。"""
        assert plugin.produced_output(MagicMock()) is False

    def test_read_producer_scores_empty(self):
        assert plugin.read_producer_scores(MagicMock(), None) == {}

    def test_in_comparison_models(self):
        import model_comparison
        assert ("macro_gbdt_rank", "M-5") in model_comparison.COMPARISON_MODELS


# ── 2. coerce ─────────────────────────────────────────────────────────────────

class TestCoerce:
    schema = plugin.params_schema()

    def _coerce(self, raw):
        return coerce_params(self.schema, raw)

    def test_objective_default_pairwise(self):
        c = self._coerce({})
        assert c["objective"] == "rank:pairwise"

    def test_objective_ndcg_accepted(self):
        c = self._coerce({"objective": "rank:ndcg"})
        assert c["objective"] == "rank:ndcg"

    def test_invalid_objective_rejected(self):
        with pytest.raises(ValueError, match="objective"):
            self._coerce({"objective": "reg:squarederror"})

    def test_inherits_m2_schema_fields(self):
        """M-2 の主要フィールド（max_depth / fin_features / lambda_risk）を継承している。"""
        for k in ("max_depth", "fin_features", "lambda_risk", "learning_rate"):
            assert k in self.schema

    def test_m2_bounds_still_enforced(self):
        raw = {k: v["default"] for k, v in self.schema.items() if "default" in v}
        raw["max_depth"] = 100
        with pytest.raises(ValueError, match="max_depth"):
            self._coerce(raw)


# ── 3. labels ─────────────────────────────────────────────────────────────────

class TestPrepRankLabels:
    def test_pairwise_passthrough(self):
        y = np.array([0.1, -0.2, 0.3, -0.5])
        out = _prep_rank_labels(y, [4], "rank:pairwise")
        assert np.array_equal(out, y)

    def test_ndcg_non_negative_and_bounded(self):
        y = np.array([0.1, -0.2, 0.3, -0.5, 0.05, 0.4, -0.1, 0.2])
        out = _prep_rank_labels(y, [4, 4], "rank:ndcg")
        assert out.min() >= 0.0
        assert out.max() <= _NDCG_GRADES - 1

    def test_ndcg_preserves_within_group_order(self):
        """グレード化後も期内順序が保たれる（最大リターンが最大グレード）。"""
        y = np.array([0.1, 0.9, 0.5, 0.3])
        out = _prep_rank_labels(y, [4], "rank:ndcg")
        assert out.argmax() == y.argmax()
        assert out.argmin() == y.argmin()

    def test_ndcg_large_group_grades_capped(self):
        """500 銘柄でもグレードは _NDCG_GRADES 未満（2^rel オーバーフロー回避）。"""
        y = np.arange(500, dtype=float)
        out = _prep_rank_labels(y, [500], "rank:ndcg")
        assert out.max() <= _NDCG_GRADES - 1
        assert out.min() >= 0.0

    def test_singleton_group(self):
        out = _prep_rank_labels(np.array([0.5]), [1], "rank:ndcg")
        assert out[0] == 0.0


# ── 4. cv（DB 非依存・合成データ）─────────────────────────────────────────────

def _synthetic_samples(n_months=15, n_stocks=50, n_feat=4, seed=0):
    rng = np.random.default_rng(seed)
    w = np.array([1.0, -0.7, 0.4, 0.0])[:n_feat]
    samples_by_ym = {}
    for mi in range(n_months):
        ym = f"2020-{mi+1:02d}" if mi < 12 else f"2021-{mi-11:02d}"
        rows = []
        for _ in range(n_stocks):
            x = rng.normal(size=n_feat)
            yv = float(x @ w + rng.normal(scale=0.5))
            rows.append((x.tolist(), yv))
        samples_by_ym[ym] = rows
    return samples_by_ym


_XGB_PARAMS = {
    "max_depth": 3, "learning_rate": 0.1, "subsample": 0.8, "colsample_bytree": 0.8,
    "min_child_weight": 5, "reg_lambda": 1.0, "reg_alpha": 0.0,
    "n_estimators": 60, "early_stopping_rounds": 40,
    "tree_method": "hist", "objective": "rank:pairwise", "random_state": 42,
}


class TestRankCv:
    def test_pass_train_groups_invokes_3arg_callback(self):
        """pass_train_groups=True で fit_predict が 3 引数（train_groups 付き）で呼ばれ、
        train_groups の合計が train_samples 件数と一致する。"""
        received = {}

        def spy(train_samples, test_samples, train_groups):
            received["groups"] = train_groups
            received["n_train"] = len(train_samples)
            return [0.0] * len(test_samples), [t for _, t in test_samples]

        s = _synthetic_samples()
        walk_forward_cv_monthly(
            s, ["f0", "f1", "f2", "f3"],
            min_train_months=6, step_months=3, return_residuals=False,
            fit_predict=spy, embargo_months=0, pass_train_groups=True,
        )
        assert sum(received["groups"]) == received["n_train"]
        assert all(g > 0 for g in received["groups"])

    def test_ranker_produces_positive_ic_on_signal(self):
        """rank:pairwise が強シグナル合成データで正の rank-IC を出す。"""
        s = _synthetic_samples()
        params = dict(_XGB_PARAMS, objective="rank:pairwise")
        best_iters = []
        cb = _make_xgb_rank_fit_predict(params, best_iters)
        _folds, resid = walk_forward_cv_monthly(
            s, ["f0", "f1", "f2", "f3"],
            min_train_months=6, step_months=3, return_residuals=True,
            fit_predict=cb, embargo_months=0, pass_train_groups=True,
        )
        bt = oof_backtest(resid, n_quantiles=5)
        assert bt["rank_ic"]["n"] >= 1
        assert bt["rank_ic"]["mean"] > 0.3, "強シグナルで正の rank-IC が出ていない"
        assert best_iters and all(b == params["n_estimators"] for b in best_iters)

    def test_ndcg_objective_runs(self):
        s = _synthetic_samples(seed=1)
        params = dict(_XGB_PARAMS, objective="rank:ndcg")
        cb = _make_xgb_rank_fit_predict(params, [])
        _folds, resid = walk_forward_cv_monthly(
            s, ["f0", "f1", "f2", "f3"],
            min_train_months=6, step_months=3, return_residuals=True,
            fit_predict=cb, embargo_months=0, pass_train_groups=True,
        )
        bt = oof_backtest(resid, n_quantiles=5)
        assert bt["rank_ic"]["n"] >= 1


# ── 5. compat（既定 pass_train_groups=False は 2 引数呼び出し・M-2 回帰保護）──────

class TestBackwardCompat:
    def test_default_calls_2arg_callback(self):
        """pass_train_groups 未指定（既定 False）では従来の 2 引数コールバックが呼ばれる。"""
        arities = []

        def cb2(train_samples, test_samples):
            arities.append(2)
            return [0.0] * len(test_samples), [t for _, t in test_samples]

        s = _synthetic_samples()
        walk_forward_cv_monthly(
            s, ["f0", "f1", "f2", "f3"],
            min_train_months=6, step_months=3, return_residuals=False,
            fit_predict=cb2, embargo_months=0,
        )
        assert arities and all(a == 2 for a in arities)


# ── 6. smoke（execute end-to-end・DB モック）───────────────────────────────────

class TestExecuteSmokeRank:
    def _make_params(self, **overrides):
        base = {k: v["default"] for k, v in plugin.params_schema().items() if "default" in v}
        base.update(overrides)
        return coerce_params(plugin.params_schema(), base)

    def _make_db(self, n_companies=4, n_weeks=210):
        return _M2Smoke()._make_db(n_companies=n_companies, n_weeks=n_weeks)

    def test_execute_returns_ranker_model_type(self):
        db, prices_by_co, fin_by_co, companies = self._make_db()
        params = self._make_params(use_macro=False)
        with patch("plugins.macro_gbdt.load_data", return_value=(prices_by_co, fin_by_co, companies)), \
             patch("plugins.macro_gbdt.preload_macro", return_value={}), \
             patch("plugins.macro_gbdt.get_producer_scores", return_value={}):
            result = plugin.execute(params, db)

        assert result["model_type"] == "xgboost_ranker"
        assert result["n_companies"] == len(result["results"]) > 0
        assert "oof_backtest" in result
        assert result["best_iteration"] is not None
        for item in result["results"]:
            assert item["mu_raw"] == item["mu_raw"], "スコアが NaN"

    def test_execute_does_not_persist_producer(self):
        """M-5 は producer を持たない → macro_gbdt_scores を書かない（_persist_producer=no-op）。"""
        db, prices_by_co, fin_by_co, companies = self._make_db()
        params = self._make_params(use_macro=False)
        with patch("plugins.macro_gbdt.load_data", return_value=(prices_by_co, fin_by_co, companies)), \
             patch("plugins.macro_gbdt.preload_macro", return_value={}), \
             patch("plugins.macro_gbdt.get_producer_scores", return_value={}), \
             patch("database.replace_macro_gbdt_scores") as mock_replace:
            plugin.execute(params, db)

        mock_replace.assert_not_called()

    def test_execute_oof_has_rank_ic(self):
        db, prices_by_co, fin_by_co, companies = self._make_db()
        params = self._make_params(use_macro=False)
        with patch("plugins.macro_gbdt.load_data", return_value=(prices_by_co, fin_by_co, companies)), \
             patch("plugins.macro_gbdt.preload_macro", return_value={}), \
             patch("plugins.macro_gbdt.get_producer_scores", return_value={}):
            result = plugin.execute(params, db)

        oof = result["oof_backtest"]
        assert set(oof["rank_ic"].keys()) == {"mean", "std", "n"}
        assert oof["n_oof_samples"] > 0


# ── 7. 学習の止め方（early_stopping_split・#1582）─────────────────────────────

def _flat_train(groups, n_feat=4, seed=3):
    """月ごとの行数が違う学習行（月の境界の取り違えが行数の差として見える）。"""
    rng = np.random.default_rng(seed)
    w = np.array([1.0, -0.7, 0.4, 0.0])[:n_feat]
    rows = []
    for g in groups:
        for _ in range(g):
            x = rng.normal(size=n_feat)
            rows.append((x.tolist(), float(x @ w + rng.normal(scale=0.5))))
    return rows


class TestSplitTailMonths:
    @pytest.mark.parametrize("groups", [[50, 60, 40, 55, 45, 30], [10, 10, 100], [100, 10, 10], [7, 9]])
    def test_splits_on_month_boundary_like_m2(self, groups):
        """検証の行数は M-2 と同じ関数の値で、月を割らない。"""
        n = sum(groups)
        fit, valid = _split_tail_months(groups, n)
        assert fit + valid == groups
        assert sum(valid) == _tail_month_valid_rows(groups, n)
        assert fit and valid

    def test_single_month_leaves_no_fit_rows(self):
        assert _split_tail_months([40], 40) == ([], [40])


class TestEarlyStoppingSplit:
    groups = [50, 60, 40, 55, 45, 30]

    def _run(self, groups=None, *, seed=3, **kw):
        groups = groups or self.groups
        params = dict(_XGB_PARAMS, **kw.pop("params", {}))
        iters: list = []
        fp = _make_xgb_rank_fit_predict(params, iters, **kw)
        yhat, _y = fp(_flat_train(groups, seed=seed), _flat_train([25], seed=99), groups)
        return yhat, iters

    @pytest.mark.parametrize("objective", ["rank:pairwise", "rank:ndcg"])
    def test_default_is_the_fixed_length_ranker(self, objective):
        """既定の予測は、固定の本数で全学習月を使うランカーと一致する（#1582 の前の手順）。"""
        import xgboost as xgb
        train, test = _flat_train(self.groups), _flat_train([25], seed=99)
        base = {k: v for k, v in _XGB_PARAMS.items() if k not in ("n_estimators", "early_stopping_rounds")}
        ref = xgb.XGBRanker(**dict(base, objective=objective), n_estimators=60)
        X = np.array([s[0] for s in train])
        y = _prep_rank_labels(np.array([s[1] for s in train]), self.groups, objective)
        ref.fit(X, y, group=self.groups, verbose=False)
        yhat, iters = self._run(params={"objective": objective})
        assert yhat == ref.predict(np.array([s[0] for s in test])).tolist()
        assert iters == [60]

    def test_months_fits_on_the_head_and_validates_on_the_tail(self):
        """fit と検証の行・グループが月の境界で分かれ、検証の指標が明示したものになっている。"""
        import xgboost as xgb
        seen = {}
        orig = xgb.XGBRanker.fit

        def spy(self, X, y, **kw):
            seen.update(n=len(X), group=list(kw["group"]), n_valid=len(kw["eval_set"][0][0]),
                        eval_group=[list(g) for g in kw["eval_group"]], metric=self.eval_metric)
            return orig(self, X, y, **kw)

        with patch.object(xgb.XGBRanker, "fit", spy):
            _yhat, iters = self._run(params={"objective": "rank:ndcg"}, early_stopping_split="months")
        fit, valid = _split_tail_months(self.groups, sum(self.groups))
        assert (seen["group"], seen["eval_group"]) == (fit, [valid])
        assert (seen["n"], seen["n_valid"]) == (sum(fit), sum(valid))
        assert seen["metric"] == "ndcg@32"
        assert 1 <= iters[0] <= 60

    def test_months_stops_early_and_records_the_number_of_trees(self):
        """止まった回は、記録した本数＝予測に使う木の本数（0 始まりの番号のままだと 1 本ずれる）。"""
        import xgboost as xgb
        models = []
        orig = xgb.XGBRanker.fit

        def keep(self, *a, **kw):
            models.append(self)
            return orig(self, *a, **kw)

        with patch.object(xgb.XGBRanker, "fit", keep):
            yhat, iters = self._run(params={"objective": "rank:ndcg", "n_estimators": 400,
                                            "early_stopping_rounds": 5}, early_stopping_split="months")
        assert iters[0] < 400
        X = np.array([s[0] for s in _flat_train([25], seed=99)])
        assert yhat == models[0].predict(X, iteration_range=(0, iters[0])).tolist()

    def test_single_training_month_falls_back_to_fixed_length(self):
        _yhat, iters = self._run([60], params={"objective": "rank:ndcg"}, early_stopping_split="months")
        assert iters == [60]

    def test_pairwise_with_months_is_rejected_before_training(self):
        """学習関数を作る時点で止める。中で落ちると walk-forward が fold を捨て、期が黙って減る。"""
        with pytest.raises(ValueError, match="rank:ndcg"):
            _make_xgb_rank_fit_predict(_XGB_PARAMS, [], early_stopping_split="months")

    def test_unknown_split_is_rejected(self):
        with pytest.raises(ValueError, match="early_stopping_split"):
            _make_xgb_rank_fit_predict(_XGB_PARAMS, [], early_stopping_split="rows")

    def test_no_fold_is_lost_in_walk_forward(self):
        """`months` でも、既定と同じ期数の OOF が出る（例外で捨てられた fold が無い）。"""
        folds = {}
        for split in ("none", "months"):
            cb = _make_xgb_rank_fit_predict(dict(_XGB_PARAMS, objective="rank:ndcg"), [],
                                            early_stopping_split=split)
            _f, resid = walk_forward_cv_monthly(
                _synthetic_samples(), ["f0", "f1", "f2", "f3"], min_train_months=6, step_months=3,
                return_residuals=True, fit_predict=cb, embargo_months=0, pass_train_groups=True)
            folds[split] = {ym: len(v) for ym, v in resid.items()}
        assert folds["none"] == folds["months"] and len(folds["none"]) == 3


class TestEarlyStoppingParam(TestExecuteSmokeRank):
    """設定が `execute` から学習関数まで届くか（DB モック）。"""

    # 親のテストは親のクラスで回る。ここでは受け渡しだけを見る
    test_execute_returns_ranker_model_type = None
    test_execute_does_not_persist_producer = None
    test_execute_oof_has_rank_ic = None

    def _execute(self, **overrides):
        db, prices_by_co, fin_by_co, companies = self._make_db()
        with patch("plugins.macro_gbdt.load_data", return_value=(prices_by_co, fin_by_co, companies)), \
             patch("plugins.macro_gbdt.preload_macro", return_value={}), \
             patch("plugins.macro_gbdt.get_producer_scores", return_value={}):
            return plugin.execute(self._make_params(use_macro=False, **overrides), db)

    def test_default_is_none(self):
        assert self._make_params()["early_stopping_split"] == "none"

    def test_split_reaches_the_fit_predict(self):
        import plugins.macro_gbdt_rank as mr
        with patch.object(mr, "_make_xgb_rank_fit_predict", wraps=_make_xgb_rank_fit_predict) as spy:
            self._execute(objective="rank:ndcg", early_stopping_split="months")
        assert spy.call_args.kwargs == {"early_stopping_split": "months"}

    def test_rejected_combination_fails_the_run(self):
        """既定の目的関数のまま `months` を選ぶと、結果を返さずに失敗する。"""
        with pytest.raises(ValueError, match="rank:ndcg"):
            self._execute(early_stopping_split="months")
