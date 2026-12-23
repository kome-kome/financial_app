"""
M-2 マクロ×財務 勾配ブースティング推奨プラグイン（ADR-0003 / Issue #234）

M-1（macro_risk_return）の非線形兄弟。同一スナップショット母集団・同一リスク-リターン幾何を
共有しつつ、XGBoost が fin×macro の交互作用を自動学習する（交差項の手動生成なし）。

次元整合性（CLAUDE.md）:
  目的変数 = 52週先対数リターン（無次元）
  説明変数 = 財務比率・マクロ変化率/Zスコア・モメンタム（全て無次元）
  特徴量 X の winsorize は撤去（木は単調不変）、y のみ p1-p99 winsorize を維持

設計決定（ADR-0003）:
  - 同期 in-execute・heavy=True（macro_beta バッチに倣わない・XGBoost は MCMC と速度域が違う）
  - 共有ビルダー build_snapshots(..., build_interactions=False)
  - セクター/サイズのカテゴリ特徴量（Issue #370・既定 OFF）: 業種のリークフリー target
    encoding（学習 fold 内の業種平均リターン）＋ log_size を execute 内で後付け連結し、
    セクター×マクロ交互作用を木に暗黙学習させる（build_snapshots 無改変＝M-1 の OLS 特徴不干渉）
  - fit_predict コールバックを walk_forward_cv_monthly に注入
  - 内蔵比較: 同一特徴量・同一 fold の素 OLS ベースライン（交差項/BIC なし）
  - SHAP: グローバル mean|SHAP|（feature_coefs スロット）＋署名付き重要度＋学習方向 corr
    ＋特徴量ペアの交互作用強度（Issue #371）＋全社 per-stock SHAP
  - R1 なし（効用軸でない）、R_macro は既存 macro_beta producer から流用
"""
import math
import statistics
from typing import Any

import numpy as np

from . import progress
from .base import AnalysisPlugin
from .tuning import seeded
from .utils import walk_forward_cv_monthly, winsorize
from .macro_snapshots import (
    FIN_BASE_OPTIONS,
    M2_M6_DEFAULT_FIN_FEATURES,
    LABEL_HORIZON_MONTHS,
    MACRO_FEATURE_OPTIONS,
    PRICE_FEATURE_OPTIONS,
    _realized_vol,
    apply_fin_fill,
    load_data,
    preload_macro,
    build_snapshots,
    get_producer_scores,
    to_date_str,
    tradable_results,
    tradable_snapshot_asof,
    oof_backtest,
    build_oof_meta,
    conformal_bucket_halfwidths,
    conformal_halfwidth_for,
    display_ordering_for,
    value_sources_for,
)
from .macro_risk_return import (
    MacroRiskReturnPlugin as _M1,
)

# ── 経済符号の事前知識（monotone_constraints・Issue #366）───────────────────────
# XGBoost の単調性制約で、符号が経済理論から明確な財務比率のみ「特徴量↑→52週先
# リターン↑（+1）/↓（−1）」を木の分岐に強制する。低 S/N な日本株リターン予測で
# 符号が経済理論と逆の過学習分岐を抑止する正則化（Chen & Guestrin 2016 KDD）。
#   +1: 高いほど将来リターンが高い（クオリティ・インカム）
#   −1: 高いほど将来リターンが低い（割高・高レバレッジ）
# マクロ系（符号がレジーム依存）・業種内Zスコア（z_*）・曖昧な成長/流動性指標・
# モメンタム・px_* は収載せず 0（制約なし）＝木の自由分岐に委ねる。本制約は符号の
# 「事前知識」の唯一の注入点。signed SHAP（#371・feature_shap_dir）は学習後に木が
# 実際に付けた方向の「事後」診断であり、本制約の事前符号とのクロスチェックに使える。
_MONOTONE_SIGN: dict[str, int] = {
    "pbr":       -1,   # 割高（高 PBR）→ バリュープレミアムの逆 → 将来リターン低
    "per":       -1,   # 割高（高 PER）→ 同上。列が E/P のとき（#950・本番）は +1 へ反転（`_build_monotone_constraints`）
    "de_ratio":  -1,   # 高レバレッジ → 財務リスク高 → 将来リターン低
    "roe":       +1,   # 高収益性（クオリティ）→ 将来リターン高
    "roa":       +1,   # 高収益性（クオリティ）→ 将来リターン高
    "op_margin": +1,   # 高営業利益率（クオリティ）→ 将来リターン高
    "div_yield": +1,   # 高配当利回り（インカム）→ 将来リターン高
}


def _build_monotone_constraints(feat_names: list) -> tuple:
    """all_feat_names の並び順に沿った monotone_constraints タプルを返す（Issue #366）。

    _MONOTONE_SIGN に載る財務比率のみ ±1、未収載（マクロ・z_*・曖昧な成長/流動性・
    モメンタム・px_*・交差項・セクター/サイズ）は 0。XGBoost へ列位置で渡す（numpy 入力は
    列名を持たないため位置整合が必須）。全要素 0 でも無害（制約なしと等価）。
    セクター/サイズ（log_size / sector_te）は符号が業種・レジーム依存のため制約なし。

    **`per` の列が益利回り E/P のとき（#950・`macro_snapshots.FIN_EARNINGS_YIELD`）は符号を反転する**——E/P は
    PER の逆数で「高いほど割安」なので +1（`div_yield` と同じ向き）。反転しないと「割安なほど将来リターンが低い」
    を木に強制する（例外は出ない）。呼ぶたびに定数を読む（テストの切り替えにも追随する）。
    """
    from . import macro_snapshots
    signs = dict(_MONOTONE_SIGN)
    if macro_snapshots.FIN_EARNINGS_YIELD:
        signs["per"] = -signs["per"]
    return tuple(signs.get(name, 0) for name in feat_names)


# ── セクター/サイズのカテゴリ特徴量（Issue #370）──────────────────────────────
# 業種別の分岐やセクター×マクロ交互作用（素材×WTI・ハイテク×DXY 等）は木が暗黙学習
# できるが、業種情報がモデル入力に無ければ学習しようがない。M-1 は交差項を ADR-0002 で
# 却下しているため、これは「木ならではの拡張」（build_snapshots は無改変＝M-1 の OLS 特徴を
# 汚さない・本特徴は M-2 execute 内で後付け連結する）。
#   log_size : log(bs_total_assets)。木は単調不変ゆえ log/raw で分岐は不変だが解釈性で log。
#              欠損は NaN（XGBoost がネイティブ処理）＝「不明」相当。全列 base+[log_size,sector_te]。
#   sector_te: 業種のリークフリー target encoding。**学習 fold 内の業種平均リターンのみ**で
#              数値化する（CV は _wrap_sector_target_encoding が per-fold で fit＝リーク厳禁を担保、
#              最終モデル/現在断面のスコアリングは全学習データで fit＝current にラベルは無く無リーク）。
#              未知/欠損業種は学習集合の全体平均へフォールバック（「不明」カテゴリ吸収）。
_SIZE_FEAT = "log_size"
_SECTOR_TE_FEAT = "sector_te"


def _log_size(size_val) -> float:
    """log(total_assets)。None/非正は NaN（XGBoost がネイティブ処理・「不明」相当）。"""
    return math.log(size_val) if (size_val is not None and size_val > 0) else float("nan")


def _fit_sector_encoding(items) -> tuple[dict, float]:
    """業種 target encoding をフィットして (業種→平均リターン, 全体平均) を返す。

    items: (industry, y) の反復子。**呼び出し側は必ず学習集合のみを渡す**（リーク防止）。
    全体平均は未知/欠損業種のフォールバック。空入力は ({}, 0.0)。
    """
    from collections import defaultdict
    sums: dict = defaultdict(float)
    cnts: dict = defaultdict(int)
    tot = 0.0
    n = 0
    for industry, y in items:
        sums[industry] += y
        cnts[industry] += 1
        tot += y
        n += 1
    gmean = tot / n if n else 0.0
    enc = {k: sums[k] / cnts[k] for k in cnts}
    return enc, gmean


def _build_sector_cv_samples(samples_by_ym: dict, sample_meta_by_ym: dict) -> dict:
    """CV 用にサンプルへ log_size を連結し industry を第3要素として運ぶ（Issue #370）。

    返り値 {ym: [(feat_row+[log_size], y, industry), ...]}。sector_te はここでは付けず、
    _wrap_sector_target_encoding が per-fold（学習集合内）で付与する（リーク厳禁）。
    OLS ベースライン（fit_predict=None）は s[0]/s[1] のみ読むため第3要素は無視される。
    """
    out: dict = {}
    for ym, samples in samples_by_ym.items():
        metas = sample_meta_by_ym.get(ym, [])
        out[ym] = [
            (feat_row + [_log_size(size_val)], y, industry)
            for (feat_row, y), (industry, size_val) in zip(samples, metas)
        ]
    return out


def _wrap_sector_target_encoding(inner_callback) -> callable:
    """XGB fit_predict コールバックを業種 target encoding でラップする（Issue #370）。

    各 3-tuple サンプル (feat_row+[log_size], y, industry) に対し、**学習 fold のみ**から
    業種→平均リターン写像を fit し、test にも同一写像を適用して sector_te 列を末尾へ連結する
    （test 自身のラベルは encoding に使わない＝リークなし）。ラップ後は 2-tuple へ縮約して
    inner_callback へ渡す。M-5（XGBRanker・pass_train_groups=True）の3引数呼び出しも
    *rest で素通しするため M-2/M-5 双方に効く。
    """
    def wrapped(train_samples, test_samples, *rest):
        enc, gmean = _fit_sector_encoding((s[2], s[1]) for s in train_samples)

        def aug(s):
            return (s[0] + [enc.get(s[2], gmean)], s[1])

        return inner_callback(
            [aug(s) for s in train_samples],
            [aug(s) for s in test_samples],
            *rest,
        )

    return wrapped


def _build_sector_final_samples(samples_by_ym: dict, sample_meta_by_ym: dict) -> tuple:
    """最終モデル用に全サンプルへ [log_size, sector_te] を連結する（Issue #370）。

    sector_te は**全学習データ**で fit した業種平均（current 断面にはラベルが無いため
    scoring は無リーク）。返り値 (final_samples_by_ym, enc, gmean)。enc/gmean は current
    断面のスコアリングで再利用する。
    """
    enc, gmean = _fit_sector_encoding(
        (industry, y)
        for ym in samples_by_ym
        for (_, y), (industry, _sz) in zip(samples_by_ym[ym], sample_meta_by_ym.get(ym, []))
    )
    out: dict = {}
    for ym, samples in samples_by_ym.items():
        metas = sample_meta_by_ym.get(ym, [])
        out[ym] = [
            (feat_row + [_log_size(size_val), enc.get(industry, gmean)], y)
            for (feat_row, y), (industry, size_val) in zip(samples, metas)
        ]
    return out, enc, gmean


def _sector_current_row(feat_row: list, info: dict, enc: dict, gmean: float) -> list:
    """current 断面 feat_row へ [log_size, sector_te] を連結（全学習 encoding を適用）。"""
    return feat_row + [_log_size(info.get("size")), enc.get(info.get("industry"), gmean)]


# ── XGBoost fit_predict コールバックファクトリ ─────────────────────────────────

_VALID_FRAC = 0.2          # 学習データから時系列末尾の何割を early_stopping 検証用に使うか
_MIN_FIT_N  = 5            # この未満なら early_stopping を諦め固定 n_estimators にフォールバック
# early_stopping の検証集合の取り方（#976・#969）。`rows` は末尾 `_VALID_FRAC` の行を行の番号で取る今の方式で、
# 区切りが月の途中に落ちる（その月のどの社が fit 側・検証側に入るかが月内の並びで決まる）。`months` は末尾の
# 月を丸ごと取る（`_tail_month_valid_rows`）。`_VALID_SPLIT_DEFAULT` は関数の既定＝opts を省いたときに回る方式。
# **M-2 本体の既定は `_VALID_SPLIT`（#987 で `months`）**。2026-10-17 の `momentum_gate --valid-split`（共通域・
# 18 期間・種 5 個の平均）で、測る前に固定した規則（rank-IC か short_side_spread の差の 95%CI が丸ごと 0 より下なら
# 採らない）に当たらなかった（#969）。ただし行の抽出（下の `_SUBSAMPLE`）を止めないと並びへの依存は減らなかったので、
# 2026-10-18 に `_SUBSAMPLE = 1.0` と合わせて切り替えた（#987）。M-4（退役済み）と候補メニューは関数の既定（`rows`）の
# まま。`momentum_gate` の分母と `Cond.valid_split` の既定はこの値から取る（ゲートの「本番の構成」を書き写さない）。
_VALID_SPLIT_CHOICES = ("rows", "months")
_VALID_SPLIT_DEFAULT = "rows"
_VALID_SPLIT = "months"
# 木ごとに学習行の何割を抽出するか（XGBoost の `subsample`・#987・#989）。どの行が選ばれるかは行の並びで決まり、
# 社の順を変えると種を変えたのと同じだけ学習が変わる。`months` の検証集合でも、社の順だけで最終モデルの木の本数が
# 幅 91 動き、1.0 にすると幅 1 に縮んだ（2026-10-18）。`_SUBSAMPLE` は **M-2 本体の既定**（`params_schema()` の既定は
# ここから取る・#987 で 1.0）、`_SUBSAMPLE_DEFAULT` は候補 `xgb_m2`（`model_candidates._b_xgb_baseline`）が opts を
# 省いたときに回る値（0.8 のまま）。2026-10-18 の `momentum_gate --subsample` で、測る前に固定した規則に当たらなかった
# （差の点推定は rank-IC −0.0028・short_side −0.0033 で ns）。狙いは成績ではなく並びへの依存を消すこと。種への依存は
# 残る（列の抽出 `colsample_bytree` は種で動く・1.0 でも種ごとの幅は縮まなかった）。月次探索の軸からは外した
# （`tuning_search_space`）。
_SUBSAMPLE_DEFAULT = 0.8
_SUBSAMPLE = 1.0
# XGBoost の種。本番の実行と最終モデルは常にこの値。月次探索の確かめ直す段（`plugins.tuning.seed_override`・#984）
# の中だけ上書きされる（`seeded`）。行の抽出を止めても列の抽出（`colsample_bytree`）が種で動くので、種だけで
# OOF rank-IC が動く（`gate:subsample` の種 5 個の幅 0.0112）。
_RANDOM_STATE = 42

# ── SHAP 解釈性強化（signed SHAP＋交互作用・Issue #371）────────────────────────
_INTERACT_TOP_K   = 15     # グローバル交互作用の上位ペア表示件数
_INTERACT_MAX_ROWS = 800   # 交互作用（pred_interactions）は O(n·F²) メモリ＋TreeSHAP O(n·T·D²) で
                           # 全社（数千）だと重い。断面を等間隔サブサンプルして上限を課す
                           # （グローバル平均 |交互作用| の順位付けには十分。決定的スライス）。


def _tail_month_valid_rows(train_groups, n_rows: int) -> int:
    """末尾の月を丸ごと early_stopping の検証に回すときの検証行数（#976）。

    `train_groups` は月の昇順に連結した学習行の各月の行数（`walk_forward_cv_monthly(pass_train_groups=True)`
    の契約・合計 = `n_rows`）。末尾の月から丸ごと足していき、検証行数が `n_rows × _VALID_FRAC` に最も近く
    なる月数を選ぶ（同点なら月数の少ない側）。少なくとも 1 か月を検証に、少なくとも 1 か月を fit に残す。
    学習月が 1 か月しか無いときは `n_rows` を返す＝fit 側が 0 行になり、呼び出し側は今と同じく
    early stopping を諦めて固定本数で学習する。
    """
    groups = [int(g) for g in train_groups]
    if sum(groups) != n_rows:
        raise ValueError(f"train_groups の合計 {sum(groups)} が学習行数 {n_rows} と合わない")
    if len(groups) < 2:
        return n_rows
    target = n_rows * _VALID_FRAC
    best_k, best_gap, cum = 1, None, 0
    for k in range(1, len(groups)):          # k = 検証に回す末尾の月数（fit に 1 か月以上残す）
        cum += groups[-k]
        gap = abs(cum - target)
        if best_gap is None or gap < best_gap:
            best_k, best_gap = k, gap
    return sum(groups[-best_k:])


def _make_xgb_fit_predict(xgb_params: dict, best_iterations: list, *,
                          valid_split: str = _VALID_SPLIT_DEFAULT,
                          split_marks: list | None = None) -> callable:
    """walk_forward_cv_monthly 注入用 XGBoost fit_predict コールバックを返す。

    各フォールドで:
      1. y を p1-p99 winsorize（X は winsorize しない）
      2. 学習データの時系列末尾を early_stopping の eval_set に（取り方は `valid_split`）
      3. best_iteration を best_iterations リストに記録（最終モデルの n_estimators 決定用）
      4. (yhat_orig, y_test_orig) を返す（y はオリジナルスケール・winsorize なし）

    `valid_split`（#976）: `rows`（既定）は末尾 `_VALID_FRAC` の行で、#976 の前と1ビットも同じ。`months` は
    末尾の月を丸ごと検証にし（`_tail_month_valid_rows`）、3 番目の引数 `train_groups`（各学習月の行数）を
    使う——`walk_forward_cv_monthly(pass_train_groups=True)` で呼ぶこと。`months` で回った fold ごとに
    `split_marks` へ印を積む（切り替えが CV まで届いたかを呼び出し側が確かめる・`momentum_gate --valid-split`）。
    `walk_forward_cv_monthly` は fit_predict の例外を握って fold を捨てるので、`train_groups` の渡し忘れは
    失敗として現れない——印で確かめる。
    """
    import xgboost as xgb

    if valid_split not in _VALID_SPLIT_CHOICES:
        raise ValueError(f"未知の valid_split: {valid_split}（{', '.join(_VALID_SPLIT_CHOICES)} のみ）")

    n_estimators_max = xgb_params.get("n_estimators", 500)
    early_stopping_rounds = xgb_params.get("early_stopping_rounds", 40)
    base_params = {k: v for k, v in xgb_params.items() if k not in ("n_estimators", "early_stopping_rounds")}

    def fit_predict(train_samples, test_samples, train_groups=None):
        X_train_all = np.array([s[0] for s in train_samples], dtype=float)
        y_train_raw = [s[1] for s in train_samples]
        X_test = np.array([s[0] for s in test_samples], dtype=float)
        y_test_orig = [s[1] for s in test_samples]

        y_w, _, _ = winsorize(y_train_raw)
        y_train_all = np.array(y_w, dtype=float)

        n = len(train_samples)
        if valid_split == "months":
            if train_groups is None:
                raise ValueError("valid_split='months' には各学習月の行数（train_groups）が要る")
            n_valid = _tail_month_valid_rows(train_groups, n)
            if split_marks is not None:
                split_marks.append(valid_split)
        else:
            n_valid = max(1, int(n * _VALID_FRAC))
        n_fit = n - n_valid

        if n_fit < _MIN_FIT_N or early_stopping_rounds is None:
            model = xgb.XGBRegressor(**base_params, n_estimators=n_estimators_max)
            model.fit(X_train_all, y_train_all, verbose=False)
            best_iterations.append(n_estimators_max)
        else:
            X_fit, X_valid = X_train_all[:n_fit], X_train_all[n_fit:]
            y_fit, y_valid = y_train_all[:n_fit], y_train_all[n_fit:]
            model = xgb.XGBRegressor(
                **base_params,
                n_estimators=n_estimators_max,
                early_stopping_rounds=early_stopping_rounds,
            )
            model.fit(X_fit, y_fit, eval_set=[(X_valid, y_valid)], verbose=False)
            bi = getattr(model, "best_iteration", None)
            best_iterations.append(bi if (bi and bi > 0) else n_estimators_max)

        yhat = model.predict(X_test).tolist()
        return yhat, y_test_orig

    return fit_predict


# ── SHAP 解釈性ヘルパー（Issue #371）──────────────────────────────────────────
#
# 寄与と交互作用は XGBoost 組み込みの TreeSHAP（`Booster.predict(pred_contribs=True)` /
# `pred_interactions=True`）で出す（#1372）。以前は shap パッケージの `TreeExplainer`（背景データ
# なし＝木の経路に沿った tree_path_dependent）を使っていたが、計算は同じで、shap は numba（JIT）を
# 必須依存として読む。Smart App Control が numba の DLL を止めた日（2026-12-05）に、説明値だけでなく
# M-2 の予測そのものが出せなくなった。**shap を本番の経路へ戻さない。**
# 一致は tests/test_macro_gbdt.py の総当たりの Shapley 値（shap を使わない独立した基準）が照合する。

def _xgb_dmatrix(X: np.ndarray):
    """学習時と同じ欠損の扱い（NaN＝欠損・XGBoost がネイティブ処理）で DMatrix を作る。"""
    import xgboost as xgb
    return xgb.DMatrix(np.asarray(X, dtype=float), missing=np.nan)


def _tree_shap(model, X: np.ndarray) -> np.ndarray:
    """TreeSHAP の寄与 (n, F)。XGBoost の `pred_contribs` の末尾の bias 列を落とす。

    行和＋bias はモデルの生の出力（`output_margin=True`）に一致する（局所精度）。
    """
    contribs = model.get_booster().predict(_xgb_dmatrix(X), pred_contribs=True)
    return np.asarray(contribs, dtype=float)[:, :-1]


def _tree_shap_interactions(model, X: np.ndarray) -> np.ndarray:
    """TreeSHAP の交互作用 (n, F, F)。XGBoost の `pred_interactions` の bias の行と列を落とす。"""
    inter = model.get_booster().predict(_xgb_dmatrix(X), pred_interactions=True)
    return np.asarray(inter, dtype=float)[:, :-1, :-1]


def _signed_global_shap(shap_matrix: np.ndarray, X_current: np.ndarray,
                        feat_names: list) -> tuple[dict, dict]:
    """署名付きグローバル SHAP（Issue #371）。

    mean|SHAP| は大きさのみで方向を持たない。各特徴量について
      - 学習された単調方向 = corr(特徴量値, その SHAP 寄与) ∈ [-1, 1]
      - 署名付き重要度      = mean|SHAP| × 方向符号
    を返す。方向符号は monotone_constraints（#366）の事前符号とのクロスチェックにも使える。
    特徴量値・SHAP に NaN/定数が混じる列は方向 0（符号なし＝正扱い）へフォールバック。
    """
    signed: dict = {}
    direction: dict = {}
    for i, name in enumerate(feat_names):
        col = shap_matrix[:, i].astype(float)
        mag = float(np.abs(col).mean())
        xv = X_current[:, i].astype(float)
        mask = np.isfinite(xv) & np.isfinite(col)
        corr = 0.0
        if mask.sum() >= 2:
            xm, cm = xv[mask], col[mask]
            if xm.std() > 0 and cm.std() > 0:
                corr = float(np.corrcoef(xm, cm)[0, 1])
        sign = 1.0 if corr >= 0 else -1.0
        signed[name] = round(mag * sign, 6)
        direction[name] = round(corr, 4)
    return signed, direction


def _global_interactions(model, X_int: np.ndarray, feat_names: list) -> list:
    """グローバル SHAP 交互作用の上位ペア（Issue #371）。

    TreeSHAP の交互作用（`_tree_shap_interactions`）→ (m, F, F)。対称行列の off-diagonal
    |交互作用| の断面平均でペア強度を測り（ペア総効果 = [i,j]+[j,i]）、上位 _INTERACT_TOP_K を
    返す。対角（主効果）は除外。交互作用を出せない場合は握って空リストへ degrade。
    """
    try:
        inter = _tree_shap_interactions(model, X_int)
    except Exception:
        return []
    if inter.ndim != 3 or inter.shape[1] != len(feat_names):
        return []
    abs_inter = np.abs(inter).mean(axis=0)  # (F, F)
    F = len(feat_names)
    pairs = []
    for i in range(F):
        for j in range(i + 1, F):
            strength = float(abs_inter[i, j] + abs_inter[j, i])
            if strength > 0:
                pairs.append((feat_names[i], feat_names[j], strength))
    pairs.sort(key=lambda t: t[2], reverse=True)
    return [
        {"a": a, "b": b, "strength": round(s, 6)}
        for a, b, s in pairs[:_INTERACT_TOP_K]
    ]


# ── プラグイン本体 ────────────────────────────────────────────────────────────

class MacroGbdtPlugin(AnalysisPlugin):
    name = "macro_gbdt"
    label = "勾配ブースティング（M-2）"
    description = (
        "財務比率×マクロ要因を XGBoost（勾配ブースティング決定木）で学習し、"
        "非線形・高次の交互作用を自動捕捉します。M-1（OLS 線形）と同一データで比較可能。"
        "SHAP で特徴量寄与を可視化。【注意】株価週次履歴とマクロデータ5年分の蓄積が必要です。"
    )
    depends_on: list[str] = []
    heavy: bool = True
    writes = ("macro_gbdt_scores",)
    # 月ごとの記録（`prediction_snapshots`）は月の最初の夜に取り、周回の書き直しはその後（12 月は 1 日と 4 日）。
    # 毎晩書き直す M-6 と違い、試しの値のまま記録に残って仮想運用の成績に入りうる（#1541）
    writes_impact = ("朝の推奨の買い候補（M-2 の上位）と、売り候補の判定（買い候補の銘柄は「売却」にしない）が変わります。"
                     "約 1 か月ごとの周回（平日の日中バッチ）が次に書き直すまで、この設定の値のままです。"
                     "その前に月が変わると、仮想運用の成績に使う月ごとの記録にも、この値が残ります")
    category = "将来リターンを予測"     # 本番（朝の買い候補が使う・ADR-0070）
    ui_order = 120
    # 種で結果が動く＝月次探索の確かめ直す段（`plugins.tuning.search(confirm_*)`・#984）の対象。値は既定の種
    tuning_seed_base: int = _RANDOM_STATE

    def params_schema(self) -> dict:
        return {
            # ── リスク-リターン幾何（M-1 と同一契約）──
            "lambda_risk": {
                "type": "slider",
                "dtype": "float",
                "label": "リスク回避度 λ",
                "description": (
                    "U = μ − λ × R。λ=0 でリターン最大化、λ大でリスク重視。"
                    "既定は λ=0（μ の順）。R2・λ=1.0 の並びは全体の順位では μ だけの並びと有意差が"
                    "ありませんでしたが、本番の設定の上位10社では有意に悪かったので、"  # #814・#816・#1112
                    "既定を 0 にしました。R_macro は λ を上げるほど成績が下がります（λ>1.0 は未測定）。"
                ),
                # 2026-11-06（#1112・ADR-0069）: 本番の設定の画面の並び U − μ̂ の上位10社超過リターンが
                # −20.9%（p=0.001・18 期）。既定の設定の M-2 は −7.0%（p=0.28）。
                "default": 0.0,
                "min": 0.0,
                "max": 5.0,
                "step": 0.1,
            },
            # 既定は R2（#816 で R_macro から変更・ADR-0050 の 2026-10-06 追記）。表示だけの
            # パラメータで、探索空間にも売り推奨にも入らない（保存済みの調整値に巻き戻されない）。
            "risk_axis": {
                "type": "select",
                "label": "横軸リスク",
                "description": (
                    "R2=実現ボラ（既定）/ R_macro=マクロ起因リスク（macro_beta 蓄積が必要）。"
                ),
                "options": [
                    {"value": "r2",      "label": "R2 実現ボラティリティ（既定）"},
                    {"value": "r_macro", "label": "R_macro マクロ起因リスク（β推論要）"},
                ],
                "default": "r2",
            },
            "r3_gate": {
                "type": "slider",
                "dtype": "float",
                "label": "R3 信頼度ゲート（足切り）",
                "description": "CV-RMSE がこの値を超える銘柄を上位表示から除外（0=ゲートなし）。",
                "default": 0.0,
                "min": 0.0,
                "max": 0.5,
                "step": 0.01,
            },
            # ── 特徴量（M-1 から継承）──
            "fin_features": {
                "type": "multiselect",
                "label": "財務ベース特徴量",
                "options": FIN_BASE_OPTIONS,
                "default": list(M2_M6_DEFAULT_FIN_FEATURES),   # 営業利益系と減価償却を外す（#1145）
            },
            "use_macro": {
                "type": "checkbox",
                "label": "マクロ特徴量を使用",
                "default": True,
            },
            "macro_features": {
                "type": "multiselect",
                "label": "マクロ特徴量",
                "options": MACRO_FEATURE_OPTIONS,
                "default": [o["value"] for o in MACRO_FEATURE_OPTIONS],
            },
            "use_momentum": {
                "type": "checkbox",
                "label": "モメンタム特徴量を使用",
                "description": (
                    "ON にしても成績は良くなりません（実測済み・既定 OFF）。"
                    "12-1ヶ月モメンタムを特徴量に加える設定です。M-2/M-6 で ON/OFF を同一 fold・"
                    "同一銘柄集合で比較したところ、買い側の予測精度（rank-IC）も売り側の識別力も"
                    "改善せず（4検定すべて有意差なし・点推定はいずれも悪化方向）、"
                    "銘柄の入れ替わりが増えて売買コスト耐性だけが落ちました。"  # ADR-0045
                ),
                "default": False,
            },
            "momentum_window": {
                "type": "number",
                "dtype": "int",
                "label": "モメンタム算出月数",
                "default": 12,
                "min": 3,
                "max": 24,
            },
            "price_features": {
                "type": "multiselect",
                "label": "価格行動系特徴量（px_*）",
                "description": (
                    "週次実現ボラ・出来高z・52週高値乖離・4週リバーサル（M-3 と共有・追加収集ゼロ）。"
                    "非線形/閾値効果が強く GBDT の得意領域。既定 OFF（use_momentum と同じ保守ゲート）。"
                    "OOF 前後比較で有効性を確認してから全選択を既定化する（検証→全選択化）。"  # #364
                ),
                "options": PRICE_FEATURE_OPTIONS,
                "default": [],
            },
            "use_sector_features": {
                "type": "checkbox",
                "label": "セクター/サイズのカテゴリ特徴量を使う",
                "description": (
                    "業種（リークフリー target encoding＝各 fold 内の業種平均リターンで数値化）と"
                    "サイズ（log 総資産）を木の入力へ追加し、セクター×マクロ交互作用（素材×WTI・"
                    "ハイテク×DXY 等）を暗黙学習させる（木ならではの拡張。M-1 の OLS "  # #370
                    "特徴は無改変）。業種欠損は「不明」カテゴリ・サイズ欠損は NaN（XGBoost が"
                    "ネイティブ処理）。target encoding はリーク厳禁のため学習 fold 内統計に限定。"
                    "既定 OFF：OOF rank-IC の ON/OFF 比較で有効性を確認してから既定化する"
                    "（use_momentum/px_* と同じ保守ゲート）。"
                ),
                "default": False,
            },
            "min_coverage": {
                "type": "slider",
                "dtype": "float",
                "label": "特徴量充足率下限",
                "description": (
                    "サンプル採用に必要な非欠損特徴量の最低割合。マクロ欠損は NaN として保持し"
                    "（XGBoost が処理）、本下限が表示可否を制御する。薄いマクロ系列を足しても"
                    "下限を割らなければ企業は脱落しない。財務特徴量が欠損した行は除外する"
                    "（無配の配当利回り・R&D の無い社の R&D 集約度は 0 で埋めてから判定）。"
                ),
                "default": 0.5,
                "min": 0.1,
                "max": 1.0,
                "step": 0.05,
            },
            "top_n": {
                "type": "number",
                "dtype": "int",
                "label": "上位表示件数",
                "default": 30,
                "min": 5,
                "max": 200,
            },
            # ── XGBoost ハイパーパラメータ（強正則化デフォルト・ADR-0003 §7）──
            "max_depth": {
                "type": "slider",
                "dtype": "int",
                "label": "XGB 最大深さ",
                "description": "小さいほど正則化が強い。低 S/N な日本株リターン予測では浅め推奨。",
                "default": 4,
                "min": 2,
                "max": 10,
                "step": 1,
            },
            "learning_rate": {
                "type": "slider",
                "dtype": "float",
                "label": "学習率",
                "default": 0.05,
                "min": 0.01,
                "max": 0.3,
                "step": 0.01,
            },
            "subsample": {
                "type": "slider",
                "dtype": "float",
                "label": "サブサンプル率",
                "description": "各ツリーで使うサンプルの割合。",
                "default": _SUBSAMPLE,
                "min": 0.4,
                "max": 1.0,
                "step": 0.05,
            },
            "colsample_bytree": {
                "type": "slider",
                "dtype": "float",
                "label": "列サブサンプル率",
                "description": "各ツリーで使う特徴量の割合。",
                "default": 0.8,
                "min": 0.4,
                "max": 1.0,
                "step": 0.05,
            },
            "min_child_weight": {
                "type": "slider",
                "dtype": "int",
                "label": "最小葉重み",
                "description": "葉ノードに必要な最小サンプル重み。大きいほど正則化が強い。",
                "default": 5,
                "min": 1,
                "max": 30,
                "step": 1,
            },
            "reg_lambda": {
                "type": "slider",
                "dtype": "float",
                "label": "L2 正則化（reg_lambda）",
                "default": 1.0,
                "min": 0.0,
                "max": 10.0,
                "step": 0.5,
            },
            "reg_alpha": {
                "type": "slider",
                "dtype": "float",
                "label": "L1 正則化（reg_alpha）",
                "default": 0.0,
                "min": 0.0,
                "max": 5.0,
                "step": 0.5,
            },
            "n_estimators_max": {
                "type": "slider",
                "dtype": "int",
                "label": "最大木数（early_stopping 上限）",
                "description": "early_stopping で実際の木数を自動決定。この値が上限。",
                "default": 500,
                "min": 100,
                "max": 2000,
                "step": 100,
            },
            "early_stopping_rounds": {
                "type": "slider",
                "dtype": "int",
                "label": "早期終了ラウンド数",
                "description": "検証誤差がこのラウンド数改善しなければ学習を停止。",
                "default": 40,
                "min": 10,
                "max": 100,
                "step": 10,
            },
            "use_monotone_constraints": {
                "type": "checkbox",
                "label": "経済符号の単調性制約を使う",
                "description": (
                    "符号が経済理論から明確な財務比率（PBR/PER/D-E→負、ROE/ROA/"
                    "営業利益率/配当利回り→正）に単調性制約を課し、符号が理論と逆の"
                    "過学習分岐を抑止する。マクロ・業種内Zスコア・"  # #366
                    "モメンタム・px_* は制約なし。既定 OFF：OOF rank-IC の ON/OFF 比較で"
                    "有効性（特に fold 間 std の低下）を確認してから既定化する"
                    "（use_momentum/px_* と同じ保守ゲート）。"
                ),
                "default": False,
            },
            "shap_interactions": {
                "type": "checkbox",
                "label": "SHAP 交互作用を算出",
                "description": (
                    "TreeSHAP の交互作用値で、どの特徴量ペアが非線形に効いているかを"
                    "可視化する（M-2 が自動学習する fin×macro 交互作用の中身）。"  # #371
                    f"計算コストが O(n·F²) のため断面を最大 {_INTERACT_MAX_ROWS} 社へ"
                    "等間隔サブサンプルして上限を課す。OFF で交互作用計算をスキップ。"
                ),
                "default": True,
            },
        }

    def tuning_search_space(self) -> tuple:
        """ハイパーパラメータ自動探索の探索空間（Issue #266・#604 でモメンタム2軸を除外）。

        XGBoost 6軸（木構造・正則化）＋符号事前知識1軸（use_monotone_constraints・#366）
        ＋セクター/サイズ特徴1軸（use_sector_features・#370）の8軸。後ろの2軸はいずれも
        build_snapshots のキャッシュキーに影響しない execute 内後処理（前者は純 xgb_param・
        後者は特徴量後付け連結）のため再構築を誘発せず LRU も圧迫しない。
        他の構造パラメータ（fin_features/macro_features/use_macro/min_coverage）は
        引き続き既定値に固定。
        `n_estimators_max`/`early_stopping_rounds` は early_stopping が自動決定するため
        対象外（#264 設計方針）。全グリッドは組合せ爆発するため、呼び出し側
        （hyperparameter_search.py）は既定 strategy="random" を推奨。

        **モメンタム2軸（`use_momentum` / `momentum_window`）は外した（#604・ADR-0050）。**
        この2軸は warmup で行を落とす＝母集団を動かす軸で、`hyperparameter_search` は各候補を
        **その候補自身の母集団**で評価するため、探索は構造的に「母集団が縮む側」を選ぶ。
        実測（2026-09-04・`python -m scripts.momentum_gate --models xgb_m2
        --windows 3,6,12,18,24`）:

            共通 (ym,ec) 域 16,867件・全条件 11 fold で **全窓が基準（モメンタム無し）以下**。
            探索が選んでいた窓18 は raw の +0.0314 が共通域では **−0.0072（符号反転）**、
            窓24 は **−0.0264（p=0.001）で補正後 α を通って有意に悪化**。

        M-1 と違い M-2 は木モデルで特徴量選択が無く、外すと列が実際に消えて **μ̂ が変わる**
        （M-1 は BIC がモメンタム列を選ばないのでモデルが変わらなかった）。変わる向きは
        上の実測では改善側。

        **副次効果としてスナップショットのキャッシュが軽くなる。** 以前は
        `build_snapshots` のキャッシュキーが use_momentum/mom_window を含むため
        momentum 構成6種（off＋窓5種）ぶんのパネルを保持しており、`_CACHE_MAXSIZE=8` の
        大半を占めていた（min_coverage を併用できなかったのもこれが理由＝6×4=24 > 8 で
        LRU スラッシュ）。いまは off の1種だけになる。

        `params_schema()` からは**消さない**（UI から手動で ON にできる。#599 で
        `min_coverage` を探索から外しつつ契約に残したのと同じ判断）。

        **行の抽出の割合（`subsample`）も外し、本番の既定 `_SUBSAMPLE`（1.0）で固定した（#987）。**
        1.0 未満では、木ごとにどの行を抽出するかが行の並び（社の順）で決まり、社が 1 つ増減するだけで種を変えたのと
        同じだけ学習が変わる。探索に残すと 1.0 未満が選ばれうる（2026-10-01 の 1 位は 0.4）。こちらも
        `params_schema()` からは消さない（画面で手動で動かせる）。保存済みの調整値に残る `subsample` は、
        `project_tuned_params()` が `base_params` の値で上書きして画面へ出す（#604 のモメンタムと同じ扱い）。
        """
        from .tuning import SearchDim

        # モメンタムは探索せず OFF で固定する（上記 docstring・#604）。行の抽出は止めて固定する（#987）
        base_params: dict = {"use_momentum": False, "subsample": _SUBSAMPLE}
        dims = [
            SearchDim("max_depth",          [2, 4, 6, 8, 10]),
            SearchDim("learning_rate",      [0.01, 0.03, 0.05, 0.1, 0.2, 0.3]),
            SearchDim("colsample_bytree",   [0.4, 0.6, 0.8, 1.0]),
            SearchDim("min_child_weight",   [1, 5, 10, 20, 30]),
            SearchDim("reg_lambda",         [0.0, 0.5, 1.0, 2.0, 5.0, 10.0]),
            SearchDim("reg_alpha",          [0.0, 0.5, 1.0, 2.0, 5.0]),
            SearchDim("use_monotone_constraints", [False, True]),
            SearchDim("use_sector_features", [False, True]),
        ]
        return base_params, dims

    def produced_output(self, db: Any) -> bool:
        """M-2 producer μ̂（macro_gbdt_scores）を DB に永続化済みか（sell_ranking の graceful 判定用）。

        M-2 を一度ローカル実行すると execute() が μ̂ を永続化する。未実行なら False を返し、
        consumer（sell_ranking, mu_source=macro_gbdt）は graceful-degrade する（ADR-0004）。"""
        try:
            from database import get_macro_gbdt_scores
            return bool(get_macro_gbdt_scores(db))
        except Exception:
            return False

    def read_producer_scores(self, db: Any, macro_snapshot: dict | None = None) -> dict:
        """M-1 と同一形 {edinet_code: {mu, r_macro, r1_prime}} を返す（sell_ranking 共用）。

        mu / r1_prime は永続化済み macro_gbdt_scores、r_macro は共有 macro_beta producer
        からマージ。r1_prime はコンフォーマル区間半幅（Issue #365）＝ sell_ranking の R3 足切り
        ゲートが読む確実性軸。列未 migration / 旧スナップショットでは None（ゲート素通り）。"""
        from database import get_macro_gbdt_producer
        prods = get_macro_gbdt_producer(db)
        if not prods:
            return {}
        r_macro_src = get_producer_scores(db, macro_snapshot)
        out: dict = {}
        for ec, rec in prods.items():
            prod = r_macro_src.get(ec) or {}
            out[ec] = {
                "mu":       float(rec["mu"]),
                "r_macro":  prod.get("r_macro"),
                "r1_prime": rec.get("r1_prime"),
            }
        return out

    # ── 兄弟モデル拡張フック（M-5 macro_gbdt_rank が override・Issue #362）──────────
    # 既定実装は M-2（MSE 回帰）の従来挙動そのもの。execute() 本体を共有しつつ、
    # 学習目的・fit_predict・最終モデル・producer 永続化の4点だけを差し替え可能にする。
    def _objective(self, params: dict) -> str:
        """XGBoost の学習目的（objective）。M-2 は MSE 固定。"""
        return "reg:squarederror"

    def _model_type(self) -> str:
        """結果メタの model_type ラベル。M-2 は "xgboost"。"""
        return "xgboost"

    def _scores_in_return_units(self) -> bool:
        """予測がリターンの単位を持つか（画面の並びの採点で μ̂ − λR を作れるか・#1042）。M-2 は持つ。"""
        return True

    def _make_cv_callback(self, xgb_params: dict, best_iterations: list) -> tuple:
        """walk-forward CV へ注入する (fit_predict, walk_forward追加kwargs) を返す。

        M-2 は XGBRegressor の early-stopping コールバック。検証集合の取り方は `_VALID_SPLIT`（#976）で、
        `months` のときだけ各学習月の行数が要るので `pass_train_groups=True` を返す（`rows` は追加 kwargs
        なし＝#976 の前と同一）。M-5 は XGBRanker コールバック＋`pass_train_groups=True`（月クエリグループ
        境界の受渡）。"""
        extra = {"pass_train_groups": True} if _VALID_SPLIT == "months" else {}
        return _make_xgb_fit_predict(xgb_params, best_iterations, valid_split=_VALID_SPLIT), extra

    def _fit_final_model(self, final_params: dict, n_est_final: int,
                         X_all, y_all, samples_by_ym: dict, feat_names: list):
        """全データ再学習の最終モデルを返す。M-2 は XGBRegressor。"""
        import xgboost as xgb
        model = xgb.XGBRegressor(**final_params, n_estimators=n_est_final)
        model.fit(X_all, y_all, verbose=False)
        return model

    def _persist_producer(self, db: Any, raw_items: list, asof: dict) -> None:
        """producer μ̂ を macro_gbdt_scores へ永続化（sell_ranking が mu_source で読む）。

        asof は `tradable_snapshot_asof` の戻り値（代表値=中央値・最古・古い銘柄数）。
        M-2 のみ。M-5 のスコアは順位（リターン単位でない）ため producer を持たず no-op
        で override する（Issue #362・下流統合は「順位→分位期待リターン写像」を別途定義
        するまで見送り）。"""
        from database import replace_macro_gbdt_scores
        try:
            replace_macro_gbdt_scores(
                db,
                [{"edinet_code": it["edinet_code"], "mu": it["mu_raw"],
                  "r1_prime": it.get("r1")} for it in raw_items],
                asof.get("snapshot_date"),
                snapshot_date_min=asof.get("snapshot_date_min"),
                n_stale=asof.get("n_stale"),
            )
        except Exception:
            pass   # 永続化失敗（読取専用DB等）は分析表示を妨げない・producer は次回実行で再生成

    def execute(self, params: dict, db: Any) -> dict:
        lambda_risk  = params["lambda_risk"]
        risk_axis    = params["risk_axis"]
        if risk_axis not in ("r2", "r_macro"):
            risk_axis = "r2"
        r3_gate      = params.get("r3_gate", 0.0)
        fin_features = params["fin_features"]
        use_macro    = params["use_macro"]
        macro_names  = list(params["macro_features"]) if use_macro else []
        use_momentum = params["use_momentum"]
        mom_window   = params["momentum_window"]
        price_features = list(params.get("price_features") or [])
        min_coverage = params["min_coverage"]
        top_n        = params["top_n"]

        if not fin_features:
            raise ValueError("財務特徴量を1つ以上選択してください。")

        # ── データロード ─────────────────────────────────────────────────────
        # volume_sum は px_volz 専用（既定 OFF）。未選択なら列ごと引かない（Issue #446）。
        prices_by_co, fin_by_co, companies = load_data(
            db, with_volume="px_volz" in price_features)
        if not prices_by_co:
            raise ValueError("株価週次履歴がありません。先に収集を実行してください。")
        # 「無い」と確かめた空欄（無配・R&D の無い社）を 0 で埋める（#983・M-6 と同じ値を共有）
        fin_by_co, fin_filled = apply_fin_fill(db, fin_by_co)
        # 割安の 4 列は各月末の株価で計算する（#1420・M-6 と同じ値を共有）
        value_sources = value_sources_for(db)

        macro_cache = preload_macro(db, prices_by_co, macro_names) if macro_names else {}

        # ── スナップショット構築（交差項なし・M-2）───────────────────────────
        samples_by_ym, sample_meta_by_ym, current_snaps, all_feat_names, stock_ids_by_ym = build_snapshots(
            prices_by_co, fin_by_co, companies, macro_cache,
            fin_features, macro_names, use_momentum, mom_window, min_coverage,
            build_interactions=False,
            macro_nan_ok=True,
            price_features=price_features,
            return_stock_ids=True,   # Issue #368: OOF ターンオーバー用に stock_id を回収
            value_sources=value_sources,
        )

        total_samples = sum(len(v) for v in samples_by_ym.values())
        if total_samples < 20:
            raise ValueError(
                f"学習サンプルが不足（{total_samples}件）。データを収集してから再実行してください。"
            )

        # ── セクター/サイズのカテゴリ特徴量（Issue #370・既定 OFF）─────────────────
        # 木の入力へ log_size と業種 target encoding（sector_te）を後付け連結する。
        #   - CV      : cv_samples_by_ym（industry を第3要素で運ぶ）＋ _wrap_sector_target_encoding
        #               で per-fold（学習集合内）に sector_te を fit＝リーク厳禁を担保。
        #   - 最終/現在: final_samples_by_ym / X_current は全学習データで fit（current にラベルなし）。
        # OLS ベースラインは無改変（sector-free＝木ならではの拡張の効果を切り分けるため）。
        # use_sector=False では model_feat_names/CV/最終が従来経路と完全一致（後方互換）。
        use_sector = params.get("use_sector_features", False)
        if use_sector:
            model_feat_names = all_feat_names + [_SIZE_FEAT, _SECTOR_TE_FEAT]
            cv_samples_by_ym = _build_sector_cv_samples(samples_by_ym, sample_meta_by_ym)
            final_samples_by_ym, _sector_enc, _sector_gmean = _build_sector_final_samples(
                samples_by_ym, sample_meta_by_ym
            )
        else:
            model_feat_names = all_feat_names
            cv_samples_by_ym = samples_by_ym
            final_samples_by_ym = samples_by_ym

        # ── XGBoost パラメータ ────────────────────────────────────────────────
        xgb_params = {
            "max_depth":          params["max_depth"],
            "learning_rate":      params["learning_rate"],
            "subsample":          params["subsample"],
            "colsample_bytree":   params["colsample_bytree"],
            "min_child_weight":   params["min_child_weight"],
            "reg_lambda":         params["reg_lambda"],
            "reg_alpha":          params["reg_alpha"],
            "n_estimators":       params["n_estimators_max"],
            "early_stopping_rounds": params["early_stopping_rounds"],
            "tree_method":        "hist",
            "objective":          self._objective(params),
            # 確かめ直す段（#984）の中だけ種が上書きされる。それ以外は常に `_RANDOM_STATE`
            "random_state":       seeded(_RANDOM_STATE),
        }

        # ── 経済符号の単調性制約（Issue #366）─────────────────────────────────
        # all_feat_names の列位置に整合したタプルを注入。xgb_params 経由のため CV の
        # fit_predict（_make_cv_callback→base_params）と最終モデル（final_params）双方へ
        # 自動伝播する。M-5（XGBRanker）も execute を継承し、XGBRanker は monotone_constraints
        # を受け付けるため同一符号表がランク学習にもそのまま効く。
        if params.get("use_monotone_constraints", False):
            xgb_params["monotone_constraints"] = _build_monotone_constraints(model_feat_names)

        # ── XGBoost walk-forward CV ───────────────────────────────────────────
        best_iterations: list[int] = []
        xgb_callback, wf_extra = self._make_cv_callback(xgb_params, best_iterations)
        if use_sector:
            # 業種 target encoding を per-fold（学習集合内）で付与するラッパー（リーク厳禁）。
            xgb_callback = _wrap_sector_target_encoding(xgb_callback)

        cv_folds_xgb, cv_residuals_xgb = walk_forward_cv_monthly(
            cv_samples_by_ym, model_feat_names,
            min_train_months=6, step_months=3,
            return_residuals=True,
            fit_predict=xgb_callback,
            embargo_months=LABEL_HORIZON_MONTHS,  # 52週先ラベルの窓重複を purge（ADR-0014）
            **wf_extra,
        )

        # ── アウトオブサンプル検証（OOF）: 無リーク walk-forward 予測のモデル評価（ADR-0004）─
        # 既存「バックテスト」(/api/backtest) とは別概念。cv_residuals_xgb が揃った時点で
        # 算出可能（このあとの OLS ベースライン CV・全社スコアリング・SHAP 計算には非依存）。
        # Issue #368: 業種中立rank-IC / 実効ターンオーバー / ブレークイーブンbps も算出（M-5 も
        # 本 execute を継承するため同時に得る）。step_months=3 の四半期リバランス（=4/年）。
        oof_meta = build_oof_meta(stock_ids_by_ym, sample_meta_by_ym, cv_residuals_xgb.keys())
        oof_bt = oof_backtest(cv_residuals_xgb, n_quantiles=5,
                              meta_by_ym=oof_meta, rebalance_per_year=4)

        # ── 画面の並びの採点（#1042・ADR-0069）: 同じ OOF を画面の既定の λ・横軸の U の順で
        # 採点し直す（参考・判定には使わない）。探索中は読まれないので計算しない（モデル比較は出す）。
        # 予測がリターンの単位を持たないモデル（M-5 の順位スコア）では μ̂ − λR が意味を持たないので出さない。
        from database import is_tuning_objective_only, wants_display_scoring
        oof_display = (display_ordering_for(self.params_schema(), cv_residuals_xgb, oof_meta,
                                            prices_by_co, db, rebalance_per_year=4)
                       if self._scores_in_return_units() and wants_display_scoring() else None)

        # ── ハイパーパラメータ探索中は oof_backtest 算出後に早期return（Issue #299）───
        # plugins/tuning.py::search() が読むのは oof_backtest のみで、以降の OLS
        # ベースライン CV・最終モデル再学習・全社 raw_items 構築（SHAP 計算含む）は
        # 探索候補の評価には不要（かつ oof_backtest の値には一切影響しない）。通常の
        # API 実行（/api/plugins/{name}/run）ではこのモードは無効のため、常に従来通り
        # フル実行する。
        if is_tuning_objective_only():
            return {
                "cv_metrics":        {"xgb": None, "ols_baseline": None},
                "selected_features": model_feat_names,
                "feature_coefs":     {},
                "feature_coefs_signed": {},
                "feature_shap_dir":     {},
                "feature_interactions": [],
                "shap_interactions_available": False,
                "n_train_samples":   total_samples,
                "n_companies":       0,
                "risk_axis":         risk_axis,
                "lambda_risk":       lambda_risk,
                "r3_gate":           r3_gate,
                "top_n":             top_n,
                "results":           [],
                "model_type":        self._model_type(),
                "best_iteration":    None,
                "oof_backtest":      oof_bt,
                "oof_backtest_display": oof_display,
                "r_macro_available": False,
            }

        # ── OLS ベースライン CV（base 特徴量・交差項なし・BIC なし）────────────
        # sector 特徴（#370）は木ならではの拡張のため常に sector-free の base 特徴で回す
        # （XGB と OLS の差 = 非線形性の効果を切り分ける・ADR-0002 が M-1 の交差項を却下したのと同型）。
        cv_folds_ols = walk_forward_cv_monthly(
            samples_by_ym, all_feat_names,
            min_train_months=6, step_months=3,
            return_residuals=False,
            fit_predict=None,  # 既定 OLS
            embargo_months=LABEL_HORIZON_MONTHS,  # XGB と同一 fold を保つ（比較の公平性）
        )

        def _cv_summary(folds):
            if not folds:
                return {"folds": [], "mean_r2": None, "mean_rmse": None, "n_folds": 0}
            return {
                "folds":     folds,
                "mean_r2":   round(statistics.mean(f["r2"]   for f in folds), 4),
                "mean_rmse": round(statistics.mean(f["rmse"] for f in folds), 4),
                "n_folds":   len(folds),
            }

        cv_metrics = {
            "xgb":          _cv_summary(cv_folds_xgb),
            "ols_baseline": _cv_summary(cv_folds_ols),
        }

        # ── R3 バケット CV-RMSE（M-1 と同一ロジック・_M1 の staticmethod を共有）─
        m1_inst = _M1()
        r3_data = m1_inst._compute_r3_buckets(cv_residuals_xgb, sample_meta_by_ym)

        # ── コンフォーマル区間半幅 r1_prime（確実性軸・Issue #365）────────────────
        # XGBoost は OLS 予測SE を持たないため、無リーク OOF 残差 |resid| の τ 分位を
        # (業種×サイズ)/業種/global 粒度で集計し per-stock の区間半幅とする（分割コンフォーマル・
        # Lei et al. 2018）。sell_ranking の R3 足切りゲートが読む。r3_data と同一の残差・
        # メタから算出（R3=√平均二乗残差=リスク軸／r1_prime=|resid| τ分位=確実性軸で役割は別）。
        conformal_data = conformal_bucket_halfwidths(cv_residuals_xgb, sample_meta_by_ym)

        # ── 最終モデル（全データで学習）─────────────────────────────────────
        n_est_final = (
            int(statistics.median(best_iterations))
            if best_iterations
            else params["n_estimators_max"] // 2
        )
        # final_samples_by_ym は sector ON なら [log_size, sector_te] 連結済（全学習 encoding）。
        # M-5 の _fit_final_model は samples_by_ym から group を復元しつつ s[0] を特徴に使うため、
        # sector 列も final_samples_by_ym 経由で最終ランカーへ伝わる。
        all_samples = [s for ym_s in final_samples_by_ym.values() for s in ym_s]
        X_all = np.array([s[0] for s in all_samples], dtype=float)
        y_all_raw = [s[1] for s in all_samples]
        y_all_w, _, _ = winsorize(y_all_raw)
        y_all = np.array(y_all_w, dtype=float)

        final_params = {k: v for k, v in xgb_params.items()
                        if k not in ("n_estimators", "early_stopping_rounds")}
        final_model = self._fit_final_model(
            final_params, n_est_final, X_all, y_all, final_samples_by_ym, model_feat_names
        )

        # ── スコアリング ─────────────────────────────────────────────────────
        codes_ordered = list(current_snaps.keys())
        if use_sector:
            X_current = np.array(
                [_sector_current_row(current_snaps[c][0], current_snaps[c][1],
                                     _sector_enc, _sector_gmean) for c in codes_ordered],
                dtype=float,
            )
        else:
            X_current = np.array([current_snaps[c][0] for c in codes_ordered], dtype=float)
        mu_preds = final_model.predict(X_current).tolist()

        # ── SHAP（グローバル＋per-stock）────────────────────────────────────
        shap_matrix = _tree_shap(final_model, X_current)  # (n_companies, n_features)・#1372

        global_shap = {
            name: round(float(np.abs(shap_matrix[:, i]).mean()), 6)
            for i, name in enumerate(model_feat_names)
        }

        # ── signed SHAP＋交互作用（解釈性強化・Issue #371）──────────────────
        # global_shap は大きさのみ。方向（学習された単調符号）と特徴量ペアの
        # 交互作用強度を追加し、M-2 が自動学習する非線形構造を可視化する。
        global_shap_signed, shap_direction = _signed_global_shap(
            shap_matrix, X_current, model_feat_names
        )
        if params.get("shap_interactions", True) and len(model_feat_names) >= 2:
            n_rows = X_current.shape[0]
            if n_rows > _INTERACT_MAX_ROWS:
                idx = np.linspace(0, n_rows - 1, _INTERACT_MAX_ROWS).astype(int)
                X_int = X_current[idx]
            else:
                X_int = X_current
            feature_interactions = _global_interactions(final_model, X_int, model_feat_names)
        else:
            feature_interactions = []
        shap_interactions_available = bool(feature_interactions)

        # ── 全社 raw items 構築 ──────────────────────────────────────────────
        raw_items: list[dict] = []
        for j, edinet_code in enumerate(codes_ordered):
            _, info = current_snaps[edinet_code]
            mu_raw = float(mu_preds[j])
            price_rows = prices_by_co.get(edinet_code, [])
            snap_date  = info["snap_date"]
            r2 = _realized_vol(price_rows, snap_date, weeks=52)
            r3 = m1_inst._r3_for(info.get("industry"), info.get("size"), r3_data)
            # r1_prime = コンフォーマル区間半幅（確実性軸・Issue #365）。XGBoost は OLS 予測SE を
            # 持たないため OOF 残差の τ 分位で代替。sell_ranking の R3 足切りゲートが読む。
            r1p = conformal_halfwidth_for(info.get("industry"), info.get("size"), conformal_data)
            stock_shap = {
                name: round(float(shap_matrix[j, i]), 4)
                for i, name in enumerate(model_feat_names)
            }
            raw_items.append({
                "edinet_code":  edinet_code,
                "sec_code":     info["sec_code"],
                "company_name": info["company_name"],
                "industry":     info["industry"],
                "snap_date":    to_date_str(snap_date),   # この銘柄の μ̂ の as-of（Issue #417）
                "mu_raw":       round(mu_raw, 6),
                "r1":           round(r1p, 6) if r1p is not None else None,  # コンフォーマル区間半幅（Issue #365）
                "r2":           round(r2, 6) if r2 is not None else None,
                "r3":           round(r3, 6) if r3 is not None else None,
                "shap":         stock_shap,
            })

        raw_items.sort(key=lambda x: x.get("mu_raw") or -1e18, reverse=True)

        # ── R_macro（macro_beta producer から流用・graceful degrade）────────────
        try:
            macro_beta_producer = get_producer_scores(db)
        except Exception:
            macro_beta_producer = {}

        for item in raw_items:
            prod = macro_beta_producer.get(item["edinet_code"])
            item["r_macro"] = (
                round(float(prod["r_macro"]), 6)
                if (prod and prod.get("r_macro") is not None)
                else None
            )
        # #273: r_macro が全社 None（macro_beta 未蓄積）かをクライアントへ明示。
        r_macro_available = any(item["r_macro"] is not None for item in raw_items)

        # oof_bt は cv_residuals_xgb が揃った時点（Issue #299 の早期return判定の直前）で
        # 算出済み（この後の全社スコアリングとは非依存のため、SHAP計算等より前に算出）。

        # ── producer μ̂ を永続化（sell_ranking が mu_source=macro_gbdt で読む・ADR-0004）─
        # M-2 は macro_gbdt_scores へ書く。M-5 は producer を持たず no-op（_persist_producer override）。
        # as-of は max ではなく中央値を代表値にする（Issue #417）。
        # 母集団は今買える社だけ（廃止・価格停止の社の μ̂ は保存するが as-of には数えない・#780）。
        _asof = tradable_snapshot_asof(
            db, ((c, current_snaps[c][1].get("snap_date")) for c in codes_ordered))
        with progress.persisting():     # 画面の取消はここまで（#849）
            self._persist_producer(db, raw_items, _asof)

        # ── 表示は今買える社だけ（#806）。永続化の後に掛ける＝保存する μ̂ は全社のまま ──
        shown, untradable = tradable_results(db, raw_items)

        return {
            "asof":              _asof,
            "cv_metrics":        cv_metrics,
            "selected_features": model_feat_names,
            "feature_coefs":       global_shap,   # mean|SHAP|（大きさのみ・方向なし・後方互換）
            "feature_coefs_signed": global_shap_signed,      # 署名付き重要度（Issue #371）
            "feature_shap_dir":     shap_direction,          # 学習された単調方向 corr∈[-1,1]
            "feature_interactions": feature_interactions,    # 上位特徴量ペアの交互作用強度
            "shap_interactions_available": shap_interactions_available,
            "n_train_samples":   total_samples,
            # 0 で埋めた財務の行数（列ごと・#983）。0 が続けば埋める判定の生の値が読めていない
            "fin_filled_rows":   fin_filled,
            "n_companies":       len(raw_items),
            "risk_axis":         risk_axis,
            "lambda_risk":       lambda_risk,
            "r3_gate":           r3_gate,
            "top_n":             top_n,
            "results":           shown,
            "untradable_excluded": untradable,
            "model_type":        self._model_type(),
            "best_iteration":    n_est_final,
            "oof_backtest":      oof_bt,
            "oof_backtest_display": oof_display,
            "r_macro_available": r_macro_available,
        }


plugin = MacroGbdtPlugin()
