"""
M-5 マクロ×財務 ランク学習（learning-to-rank）推奨プラグイン（Issue #362 / ADR-0017）

M-2（macro_gbdt）の rank-IC 整合版。M-2 が **MSE 最小化**（reg:squarederror）で学習する一方、
評価・ハイパラ探索・VISION 比較はすべて **期内クロスセクション Spearman rank-IC**。この
「学習目的 ≠ 評価指標」不一致（ADR-0007 が auto_hyperparams を撤去した理由と同型）を、
XGBoost の learning-to-rank 目的（rank:pairwise 既定）で解消する。**各 test 月を1クエリ
グループ**として期内順位を直接最適化し、外れリターンに MSE が引きずられて順位が歪む問題を
避ける。

設計（Issue #362 の実装注意に対応）:
  - M-2 を無改変ベースラインとして残すため **新兄弟モデル（M-5）** として追加。execute() 本体は
    MacroGbdtPlugin から丸ごと継承し、4フック（_objective / _make_cv_callback / _fit_final_model /
    _persist_producer）＋ _model_type / params_schema のみ override（DRY・同一 fold/特徴量で純比較）。
  - walk_forward_cv_monthly は月境界を落として train_samples を flat 化するため、
    `pass_train_groups=True`（utils.py・#362 の最小拡張）で各学習月のサンプル数配列を
    fit_predict へ渡し、XGBRanker.fit(group=...) の各月=1クエリグループを復元する。
  - 予測は**順位スコア**（リターン単位でない）。OOF 比較専用とし、予測を保存しない（produced_output=False /
    read_producer_scores={} / _persist_producer=no-op）。「順位→分位期待リターン写像」を別途
    定義するまで、μ̂ を読む側（`database.py` の 5f-2 の一覧）へはつながない。
  - ラベル: rank:pairwise は順序のみ使うため生の対数リターンをそのまま渡す（負値可）。
    rank:ndcg/map は非負の段階的関連度を要求し 2^rel ゲインがオーバーフローするため、各クエリ
    グループ内で `_NDCG_GRADES` 段の分位グレード（0..K-1）へ変換する。
  - 検証: model_comparison（POST /api/backtest/model-comparison）の COMPARISON_MODELS に M-5 を
    1行追加。M-2(MSE) と同一 fold・同一特徴量で OOF rank-IC を純比較する。

参考: Burges 2010 "From RankNet to LambdaRank to LambdaMART"; XGBoost Learning-to-Rank docs。
"""
from typing import Any

import numpy as np

from .macro_gbdt import _MIN_FIT_N, MacroGbdtPlugin, _tail_month_valid_rows

# rank:ndcg/map 用の段階的関連度グレード数（2^rel ゲインのオーバーフロー回避・上限）。
# 期内銘柄数（数百）をそのまま関連度にすると 2^rel が発散するため分位でバケット化する。
_NDCG_GRADES = 16

# XGBRanker が受け付けないハイパーパラメータ（fit_predict/final で除外する）。
_RANKER_DROP_KEYS = ("n_estimators", "early_stopping_rounds")

# 学習の止め方（#1582）。`none` は固定の木の本数（退役の計測と同じ・既定）、`months` は M-2 と同じく学習期間の
# 末尾の月を丸ごと検証に回し、検証の順位の指標が伸びなくなったら止める。
_EARLY_STOPPING_CHOICES = ("none", "months")
_EARLY_STOPPING_DEFAULT = "none"
# 止める判断に使う指標。XGBoost の `rank:ndcg` の既定と同じものを明示する（既定が変わっても黙って替わらない）。
_RANK_EVAL_METRIC = "ndcg@32"


def _prep_rank_labels(y: np.ndarray, groups: list[int], objective: str) -> np.ndarray:
    """クエリグループごとに XGBRanker 用のラベルを整える。

    rank:pairwise → 生リターンをそのまま返す（順序のみ使用・負値可）。
    rank:ndcg / rank:map → 各グループ内で _NDCG_GRADES 段の分位グレード（0..K-1・非負整数）へ
    変換する（2^rel ゲインのオーバーフロー回避）。順位スコアの学習目的は「期内順位」なので、
    グレード化しても最適化対象の順序情報は保たれる。
    """
    if not objective.startswith(("rank:ndcg", "rank:map")):
        return np.asarray(y, dtype=float)

    out = np.empty(len(y), dtype=float)
    start = 0
    for g in groups:
        seg = np.asarray(y[start:start + g], dtype=float)
        k = min(_NDCG_GRADES, g)
        if k <= 1:
            out[start:start + g] = 0.0
        else:
            order = seg.argsort()               # 昇順インデックス
            ranks = np.empty(g, dtype=float)
            ranks[order] = np.arange(g)          # 0..g-1 の密順位
            # 0..g-1 → 0..k-1 の分位グレードへ圧縮
            out[start:start + g] = np.floor(ranks / g * k).clip(0, k - 1)
        start += g
    return out


def _split_tail_months(train_groups: list[int], n_rows: int) -> tuple[list[int], list[int]]:
    """各学習月の行数を、fit に使う月と検証に回す末尾の月へ分ける（#1582）。

    検証に回す行数は M-2 と同じ `_tail_month_valid_rows` が決める（月を丸ごと取るので、必ず月の境界に落ちる）。
    学習月が 1 か月しか無ければ fit 側が空になる＝呼び出し側は固定の本数で学習する。
    """
    n_valid = _tail_month_valid_rows(train_groups, n_rows)
    k, cum = 0, 0
    while cum < n_valid:
        k += 1
        cum += int(train_groups[-k])
    return list(train_groups[:-k]), list(train_groups[-k:])


def _make_xgb_rank_fit_predict(xgb_params: dict, best_iterations: list, *,
                               early_stopping_split: str = _EARLY_STOPPING_DEFAULT) -> callable:
    """walk_forward_cv_monthly（pass_train_groups=True）注入用の XGBRanker fit_predict を返す。

    シグネチャは 3 引数 fit_predict(train_samples, test_samples, train_groups)。train_groups は
    各学習月のサンプル数配列（train_samples の連結順と一致）＝ XGBRanker の各クエリグループ。

    `early_stopping_split`（#1582）:
      - `none`（既定）: 固定 n_estimators で学習する。初版からの手順で、退役の計測（ADR-0017）もこれ
      - `months`: 末尾の月を丸ごと検証に回し（`_split_tail_months`）、`_RANK_EVAL_METRIC` で止める

    `months` は `rank:ndcg` だけで使える。`rank:pairwise` のラベルは負の値を含むリターンで、XGBoost は検証の指標を
    計算するときに非負の整数でないラベルを拒否する。**ここで先に止める**——fit_predict の中の例外は
    `walk_forward_cv_monthly` が握ってその fold を捨てるので、期が黙って減る形になる。
    """
    import xgboost as xgb

    objective = xgb_params.get("objective", "rank:pairwise")
    if early_stopping_split not in _EARLY_STOPPING_CHOICES:
        raise ValueError(f"未知の early_stopping_split: {early_stopping_split}"
                         f"（{', '.join(_EARLY_STOPPING_CHOICES)} のみ）")
    if early_stopping_split == "months" and objective != "rank:ndcg":
        raise ValueError(f"early_stopping_split='months' は rank:ndcg だけで使える（{objective} のラベルは"
                         "負の値を含み、XGBoost が検証の指標を計算できない）")
    n_estimators = xgb_params.get("n_estimators", 500)
    early_stopping_rounds = xgb_params.get("early_stopping_rounds")
    base_params = {k: v for k, v in xgb_params.items() if k not in _RANKER_DROP_KEYS}

    def fit_predict(train_samples, test_samples, train_groups):
        X_train = np.array([s[0] for s in train_samples], dtype=float)
        y_train = np.array([s[1] for s in train_samples], dtype=float)
        X_test = np.array([s[0] for s in test_samples], dtype=float)
        y_test_orig = [s[1] for s in test_samples]

        # ラベルは月（クエリグループ）の中だけで決まるので、検証の月を分ける前にまとめて作ってよい
        y_lab = _prep_rank_labels(y_train, train_groups, objective)

        fit_groups: list[int] = []
        if early_stopping_split == "months" and early_stopping_rounds is not None:
            fit_groups, valid_groups = _split_tail_months(train_groups, len(train_samples))
        n_fit = sum(fit_groups)

        if n_fit < _MIN_FIT_N:   # `none`、または検証に回すと学習の行が残らない
            model = xgb.XGBRanker(**base_params, n_estimators=n_estimators)
            model.fit(X_train, y_lab, group=train_groups, verbose=False)
            best_iterations.append(n_estimators)
        else:
            model = xgb.XGBRanker(**base_params, n_estimators=n_estimators,
                                  early_stopping_rounds=early_stopping_rounds,
                                  eval_metric=_RANK_EVAL_METRIC)
            model.fit(X_train[:n_fit], y_lab[:n_fit], group=fit_groups,
                      eval_set=[(X_train[n_fit:], y_lab[n_fit:])], eval_group=[valid_groups],
                      verbose=False)
            best_iterations.append(int(model.best_iteration) + 1)   # 0 始まりの番号 → 予測に使う本数

        yhat = model.predict(X_test).tolist()
        return yhat, y_test_orig

    return fit_predict


class MacroGbdtRankPlugin(MacroGbdtPlugin):
    name = "macro_gbdt_rank"
    label = "ランク学習（M-5）"
    description = (
        "M-2 と同一データ・同一 fold で、学習目的を評価指標（期内クロスセクション rank-IC）へ"
        "整合させた兄弟モデル。XGBoost の learning-to-rank（rank:pairwise 既定）で各月を1クエリ"
        "グループとして期内順位を直接最適化します。予測は順位スコア（リターン単位でない）ため"
        "初版は OOF 比較専用です。【注意】株価週次履歴とマクロデータ5年分の蓄積が必要です。"
    )
    depends_on: list[str] = []
    heavy: bool = True
    writes = ()   # _persist_producer が no-op（順位はリターン単位でない・#362）
    category = "比較用のモデル"
    ui_order = 540                       # 退役（hidden）。サイドバーには出ない
    # 退役（#570・ADR-0044）: ADR-0017 が約束していた実測をようやく取ったところ、
    # **M-2(MSE) に有意に劣後**した（rank-IC 0.0808 vs 0.1578・差 −0.0771・
    # 95%CI [−0.0995, −0.0558]・p=0.001／17期・OOF 25,738ペア・2026-08-30）。ADR-0017 の
    # 「上回らなければ MSE で十分を確定」に該当する。学習目的を評価指標へ揃えるという
    # 動機は正しかったが、**この実装では**効かなかった（early_stopping 不使用の非対称が
    # 残る点は ADR-0017 の実測節に caveat として記録。`early_stopping_split="months"` で
    # 揃えられるようにした・#1582。測り直しは #1581）。サイドバーからは外すが、
    # コード・テスト・COMPARISON_MODELS の M-5 行は残す（再評価は
    # `python -m scripts.model_comparison_run --models macro_gbdt,macro_gbdt_rank`）。
    hidden = True

    def params_schema(self) -> dict:
        """M-2 のスキーマ＋ learning-to-rank 目的関数の選択軸。"""
        schema = super().params_schema()
        schema["objective"] = {
            "type": "select",
            "label": "ランク学習の目的関数",
            "description": (
                "rank:pairwise=ペアワイズ順序損失（既定・生リターンをそのまま使用）。"
                "rank:ndcg=NDCG最適化（期内分位グレードへ変換して学習）。"
            ),
            "options": [
                {"value": "rank:pairwise", "label": "rank:pairwise（ペアワイズ・既定）"},
                {"value": "rank:ndcg",     "label": "rank:ndcg（NDCG最適化）"},
            ],
            "default": "rank:pairwise",
        }
        schema["early_stopping_split"] = {
            "type": "select",
            "label": "学習の止め方",
            "description": (
                "none=固定の木の本数で学習（既定）。"
                "months=学習期間の末尾の月を検証に回し、順位の指標が伸びなくなったら止める（rank:ndcg のときだけ）。"
            ),
            "options": [
                {"value": "none",   "label": "固定の本数（既定）"},
                {"value": "months", "label": "末尾の月で止める（rank:ndcg のみ）"},
            ],
            "default": _EARLY_STOPPING_DEFAULT,
        }
        return schema

    # ── MacroGbdtPlugin フックの override（execute 本体は継承・#362）──────────────
    def _objective(self, params: dict) -> str:
        return params["objective"]

    def _model_type(self) -> str:
        return "xgboost_ranker"

    def _scores_in_return_units(self) -> bool:
        # 順位スコアはリターンの単位を持たない（ADR-0017）＝ μ̂ − λR が意味を持たないので
        # 画面の並びの採点（#1042）は出さない
        return False

    def _make_cv_callback(self, xgb_params: dict, best_iterations: list,
                          params: dict | None = None) -> tuple:
        """XGBRanker コールバック＋ pass_train_groups=True（月クエリグループ境界の受渡）。"""
        split = (params or {}).get("early_stopping_split", _EARLY_STOPPING_DEFAULT)
        fit_predict = _make_xgb_rank_fit_predict(xgb_params, best_iterations, early_stopping_split=split)
        return fit_predict, {"pass_train_groups": True}

    def _fit_final_model(self, final_params: dict, n_est_final: int,
                         X_all, y_all, samples_by_ym: dict, feat_names: list):
        """全データ再学習の最終ランカー。samples_by_ym を月ソート順に連結し group を復元する。

        （execute が渡す X_all/y_all は samples_by_ym.values() の dict 順・winsorize 済みで
        月境界を持たないため使わず、ここで sorted(ym) 順に組み直して各月=1クエリグループとする。）
        """
        import xgboost as xgb

        objective = final_params.get("objective", "rank:pairwise")
        X_parts: list = []
        y_parts: list = []
        groups: list[int] = []
        for ym in sorted(samples_by_ym.keys()):
            seg = samples_by_ym[ym]
            if not seg:
                continue
            X_parts.extend(s[0] for s in seg)
            y_parts.extend(s[1] for s in seg)
            groups.append(len(seg))

        X = np.array(X_parts, dtype=float)
        y = np.array(y_parts, dtype=float)
        y_lab = _prep_rank_labels(y, groups, objective)

        model = xgb.XGBRanker(**final_params, n_estimators=n_est_final)
        model.fit(X, y_lab, group=groups, verbose=False)
        return model

    def _persist_producer(self, db: Any, raw_items: list, asof: dict) -> str | None:
        """no-op。M-5 のスコアは順位（リターン単位でない）ため producer を持たない（#362）。"""
        return None

    # ── producer を持たない（予測を保存しないので、どこからも読まれない）──────────────
    def produced_output(self, db: Any) -> bool:
        return False

    def read_producer_scores(self, db: Any, macro_snapshot: dict | None = None) -> dict:
        return {}


plugin = MacroGbdtRankPlugin()
