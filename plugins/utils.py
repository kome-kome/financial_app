"""プラグイン共通ユーティリティ。

VISION.md「サードパーティーライブラリ採用基準」に従い、統計推論および数値計算は
numpy / scipy / statsmodels を利用する（旧 Pure Python 実装からの移行済み）。
- OLS は numpy.linalg.lstsq（SVD ベース、数値安定）
- p 値は scipy.stats.t.sf（df < 30 でも正確）
- 詳細診断は statsmodels.OLS（Durbin-Watson・Jarque-Bera・F検定）
"""
import logging
import math
import statistics

log = logging.getLogger(__name__)

import numpy as np
from scipy import stats as scipy_stats

from . import progress

# 予測値の log-space 上限（exp(LOG_PRED_CAP) ≈ 3.3 百万円/株）
LOG_PRED_CAP = 15.0

# `ridge_regression` が LOO で選ぶ α の候補。1e-3〜1e3 を1桁10点に刻んだ対数格子61点（ADR-0064）。
# **1桁刻みへ粗く戻さない**——多くの業種で LOO 誤差の谷が平坦で、桁違いに離れた候補がほぼ同点に
# なる。粗い格子だと数社の入力が変わるだけで α が10倍・100倍へ跳び、業種全体の gap が一晩で動いた（#761）。
# 範囲は広げない（下端は罰なし同等・上端の外は誤差が悪化する・#728）。`10.0 ** (k / 10)` は各桁の
# 10^k を厳密に含む。夜間の診断（`nightly_scores`・#726）が「選ばれた α が候補の端か」を判定するのにも
# 使う＝書き写さずここを参照する（写すと候補を変えたときに端の判定だけが古いまま残る）。
RIDGE_ALPHAS: tuple[float, ...] = tuple(10.0 ** (k / 10) for k in range(-30, 31))


# ── パラメータ契約（param contract）の coerce seam ──────────────────────────
# CONTEXT.md「パラメータ契約」を参照。プラグインの params_schema() を型契約として読み、
# raw params を型付け・default 補完・bounds/membership 検証する単一の純粋関数。
# 各 execute 冒頭に散在していた int()/float()/isinstance().split()/clamp/or-default を
# ここへ集約する。違反は ValueError（runner が 400 へマップ）。
#
# 2軸: type = ウィジェット（select/multiselect/slider/number/checkbox/text/weights）、
#      dtype = データ型（int/float/str/list[str]/bool/dict）。
#      dtype は数値ウィジェット（number/slider）にのみ明示必須、他は type から推論する。

# widget type → 推論 dtype（数値は曖昧なため推論せず dtype 明示を要求する）
_WIDGET_DTYPE = {
    "select":      "str",
    "text":        "str",
    "multiselect": "list[str]",
    "checkbox":    "bool",
    "weights":     "dict",
}
_TRUE_STRINGS = {"true", "1", "on", "yes"}
_MISSING = object()


def _is_blank(v) -> bool:
    """欠損とみなす値（未指定・None・空文字・NaN）。NaN はフロントの空数値入力由来。"""
    if v is _MISSING or v is None:
        return True
    if isinstance(v, str) and v.strip() == "":
        return True
    if isinstance(v, float) and math.isnan(v):
        return True
    return False


def _resolve_dtype(key: str, field: dict) -> str:
    """フィールドの dtype を決める。number/slider は dtype 明示必須、他は widget から推論。"""
    if "dtype" in field:
        return field["dtype"]
    wtype = field.get("type")
    if wtype in ("number", "slider"):
        raise ValueError(
            f"schema バグ: '{key}' は {wtype} のため dtype（int/float）の明示が必須です"
        )
    inferred = _WIDGET_DTYPE.get(wtype)
    if inferred is None:
        raise ValueError(f"schema バグ: '{key}' の type='{wtype}' は未知のウィジェットです")
    return inferred


def _coerce_scalar(key: str, dtype: str, value):
    """単一スカラーを dtype に従って変換する。変換不能は ValueError。"""
    if dtype == "int":
        if isinstance(value, bool):          # bool は int サブクラスのため明示的に弾く
            raise ValueError(f"'{key}' は整数である必要があります")
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            if value.is_integer():
                return int(value)
            raise ValueError(f"'{key}' は整数である必要があります（{value}）")
        try:
            return int(str(value).strip())
        except (ValueError, TypeError):
            raise ValueError(f"'{key}' を整数に変換できません: {value!r}")
    if dtype == "float":
        if isinstance(value, bool):
            raise ValueError(f"'{key}' は数値である必要があります")
        if isinstance(value, (int, float)):
            return float(value)
        try:
            return float(str(value).strip())
        except (ValueError, TypeError):
            raise ValueError(f"'{key}' を数値に変換できません: {value!r}")
    if dtype == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        return str(value).strip().lower() in _TRUE_STRINGS
    if dtype == "str":
        return str(value)
    raise ValueError(f"内部エラー: 未対応 dtype '{dtype}'")


def coerce_params(schema: dict, raw: dict) -> dict:
    """パラメータ契約（schema）に従い raw params を型付け・default 補完・検証する。

    処理（フィールドごと）:
      1. dtype 解決（number/slider は int/float 明示、他は type から推論）
      2. 欠損（_is_blank）→ default があれば適用（None 可）／optional なら None／
         どちらも無ければ ValueError（必須欠落）
      3. dtype 別 coerce（int/float/str/bool/list[str]/dict）。変換不能は ValueError
      4. bounds（min/max、数値のみ）違反は ValueError（reject）
      5. membership（select/multiselect の options・weights の metrics）違反は
         ValueError（reject）

    出力は schema 宣言キーのみ（raw の未知キーは無視）。意味的 validation
    （features 非空・weights 合計≠0 等）は execute 側に残す。
    """
    out: dict = {}
    for key, field in schema.items():
        if not isinstance(field, dict):
            continue
        dtype = _resolve_dtype(key, field)
        raw_val = raw.get(key, _MISSING)

        # ── 欠損処理 ──────────────────────────────────────────────
        if _is_blank(raw_val):
            if "default" in field:
                out[key] = field["default"]
            elif field.get("optional"):
                out[key] = None
            else:
                raise ValueError(f"'{key}' は必須です")
            continue

        # ── dtype 別 coerce ───────────────────────────────────────
        if dtype == "list[str]":
            if isinstance(raw_val, str):
                val = [s.strip() for s in raw_val.split(",") if s.strip()]
            elif isinstance(raw_val, (list, tuple)):
                val = [str(x).strip() for x in raw_val if str(x).strip()]
            else:
                raise ValueError(f"'{key}' はリストである必要があります: {raw_val!r}")
        elif dtype == "dict":
            if not isinstance(raw_val, dict):
                raise ValueError(f"'{key}' は辞書である必要があります: {raw_val!r}")
            val = {str(k): _coerce_scalar(key, "float", v) for k, v in raw_val.items()}
        else:
            val = _coerce_scalar(key, dtype, raw_val)

        # ── bounds（数値のみ・reject）─────────────────────────────
        if dtype in ("int", "float"):
            lo, hi = field.get("min"), field.get("max")
            if lo is not None and val < lo:
                raise ValueError(f"'{key}' は {lo} 以上である必要があります（{val}）")
            if hi is not None and val > hi:
                raise ValueError(f"'{key}' は {hi} 以下である必要があります（{val}）")

        # ── membership（select/multiselect・reject）───────────────
        if field.get("type") in ("select", "multiselect"):
            allowed = {
                o["value"] for o in field.get("options", [])
                if isinstance(o, dict) and "value" in o
            }
            if allowed:
                check = val if isinstance(val, list) else [val]
                bad = [v for v in check if v not in allowed]
                if bad:
                    raise ValueError(f"'{key}' に無効な値があります: {bad}")

        # ── membership（weights のキー・reject・Issue #441）────────
        # `metrics` は UI ラベルの一覧ではなくキー許可集合（CONTEXT.md「パラメータ契約」）。
        # 読み取り側は宣言された指標ぶんの列しか引かないため、宣言外のキーを黙って
        # 受けると値が取れず None 扱いになり、スコアとカバレッジが静かに変わる。
        if field.get("type") == "weights":
            allowed = set(field.get("metrics") or [])
            if allowed:
                bad = sorted(k for k in val if k not in allowed)
                if bad:
                    raise ValueError(
                        f"'{key}' に無効な指標があります: {bad}"
                        f"（指定可能: {', '.join(sorted(allowed))}）")

        out[key] = val
    return out


def shares_outstanding(record) -> float | None:
    """発行済株式数を返す（優先順位: XBRL期末値 → J-Quantsマスタ値 → BS推計）。

    1. record.issued_shares   — XBRL 直接収集列（期末発行済株式数タグ）
    2. record.company.issued_shares — J-Quants `/fins/summary` の ShOutFY 由来の最新値（#462）
    3. bs_total_equity / bs_bps     — 純資産÷BPS 推計（外れ値リスクあり）

    bs_bps が誤った XBRL タグを捕捉すると推計値が実際の数十万倍になる企業が
    散見される（実DB比較で中央乖離 3.2%、p95 で 44%）。
    """
    issued = getattr(record, "issued_shares", None)
    if issued and issued > 0:
        return float(issued)
    # J-Quants マスタ値（company リレーション経由・遅延ロード）
    company = getattr(record, "company", None)
    co_issued = getattr(company, "issued_shares", None) if company is not None else None
    if co_issued and co_issued > 0:
        return float(co_issued)
    eq = getattr(record, "bs_total_equity", None)
    bps = getattr(record, "bs_bps", None)
    if eq and bps and bps > 0:
        return float(eq) / float(bps)
    return None


def winsorize(vals: list[float], lo_pct: float = 1.0, hi_pct: float = 99.0) -> tuple[list[float], float, float]:
    """外れ値を lo/hi パーセンタイルでクリップする。(clipped_vals, lo_bound, hi_bound) を返す。

    numpy ベクトル化版（Issue #304）。旧 Pure Python 実装（`sorted()` + インデックス計算）と
    完全に同一の境界・数値を返すよう、np.sort() に同じインデックス計算式を適用し、
    np.clip() でクリップする（np.percentile() の補間モードには依存しない）。
    ソート・比較・クリップは丸め誤差を生まない演算のため、旧実装とビット単位で一致する
    （tests/test_utils.py の新旧比較テストで検証済み）。
    """
    n = len(vals)
    if n < 4:
        return vals, min(vals), max(vals)
    arr = np.asarray(vals, dtype=float)
    sv = np.sort(arr)
    lo_i = max(0, int(n * lo_pct / 100))
    hi_i = min(n - 1, int(math.ceil(n * hi_pct / 100)) - 1)
    lo, hi = float(sv[lo_i]), float(sv[hi_i])
    if lo >= hi:
        return vals, lo, hi
    return np.clip(arr, lo, hi).tolist(), lo, hi


# 断面の前処理（p1-p99 winsorize → zscore）の世代印。`recommend_factor_premia` が推定時に
# 使った前処理を永続化行へ書き、`recommend.get_dynamic_preset` が消費時に照合する（Issue #517）。
# **前処理を変えたらこの値を上げる**——係数の単位が変わるのに永続化行が世代を持たないと、
# 旧単位の重みが新単位の特徴量へ黙って掛かり続ける（#509 の是正で実際に起きた）。
# 値の履歴: 生スケール時代の行は NULL（列そのものが無かった）／"winsor_z_v1" = #509 以降。
PREPROCESS_VERSION = "winsor_z_v1"


def fit_zscore_stats(vals: list[float]) -> tuple[float, float] | None:
    """断面（同一期・同一母集団）の生値から winsorize 済みの (mean, sd) を返す。

    消費側で「期内 winsorize → Zスコア化」を行うための前段。値の変換自体は
    `normalize_transform(v, mean, sd, "zscore")` が担う（±5 クリップもそちら）。

    **mean/sd は winsorize 後の値から求めるが、変換する値は生値のまま**にする
    （クリップ済みの値を Z にすると両端が同点になり順位が潰れる）。外れ値は大きい Z を
    保ったまま（`normalize_transform` の ±5 クリップが最終的な上限）、散らばりの尺度だけが
    その1社に支配されなくなる——これが Issue #509 の是正の核。

    **非有限値（NaN / ±inf）は入口で落とす**（Issue #516）。1件でも混ざると
    `winsorize` の `np.percentile` が nan を返し → `np.clip(arr, nan, nan)` で全要素が nan
    → mean も nan → `sd = var ** 0.5 or 1.0` は **nan が truthy** なのでフォールバックが
    働かず、`standardize_metric` が全レコードで nan を返す。#509 で断面統計を共有させた結果、
    **1社の破損が断面の全社スコアへ伝播する経路**が同時にできていた（例外もログも出ないまま
    `scored.sort` がでたらめな順位を返す）。落とすのはここ1箇所にする——呼び出し側5箇所へ
    散らすと、次に足した経路が漏れる。

    有効サンプルが4件未満なら None。`winsorize` が n<4 で素通りする（＝外れ値耐性を
    持たない）ため、そこで標準化を掛けても意味の無い変換になる。呼び出し側は生値のまま
    扱うか、その指標を使わないかを選ぶ。

    `recommend.compute_momentum_z` / `compute_mu_z` / `sell_ranking.execute` が個別に持って
    いた同一の4行をここへ集約した（Issue #509）。総和の順序を変えると数値が変わるため、
    `statistics.mean` ではなく `sum()/len()` の逐次加算を維持する（`normalize` の
    docstring と同じ理由）。
    """
    finite = [v for v in vals if math.isfinite(v)]
    if len(finite) < len(vals):
        # 無言で除外すると「なぜこの銘柄だけスコアが出ないか」を後から追えない。
        log.warning("fit_zscore_stats: 非有限値 %d 件を除外（有効 %d 件）",
                    len(vals) - len(finite), len(finite))
    if len(finite) < 4:
        return None
    wv, _, _ = winsorize(finite)
    mean_ = sum(wv) / len(wv)
    var = sum((v - mean_) ** 2 for v in wv) / (len(wv) - 1)
    sd = var ** 0.5
    if not math.isfinite(sd) or sd == 0:
        sd = 1.0                      # `or 1.0` では nan を弾けない（nan は truthy）
    return mean_, sd


def normalize(vals: list, method: str) -> tuple[list, float, float]:
    """正規化。(normed, param1, param2) を返す。

    numpy ベクトル化版（Issue #304）。要素ごとの変換（log／減算／除算）は numpy でベクトル化
    するが、平均・標準偏差の集計は `statistics.mean`/`statistics.stdev`（内部で Fraction による
    厳密演算）をそのまま用いる。`np.mean`/`np.std` は総和の演算順序が異なり丸め誤差が生じ得る
    ため、旧 Pure Python 実装と完全に同一の数値を返す要件（Issue #304）を満たせない
    （実測: ランダム入力での不一致率 mean 約57%・std 約23%）。log 変換自体は
    `math.log`/`np.log` が同一 libm を呼ぶためビット一致することを確認済み。
    """
    if method == "log":
        logged = np.log(np.maximum(np.asarray(vals, dtype=float), 1e-9)).tolist()
        mu = statistics.mean(logged)
        sd = statistics.stdev(logged) if len(logged) > 1 else 1.0
        sd = sd or 1.0
        return ((np.asarray(logged, dtype=float) - mu) / sd).tolist(), mu, sd
    if method == "minmax":
        mn, mx = min(vals), max(vals)
        r = mx - mn or 1.0
        return ((np.asarray(vals, dtype=float) - mn) / r).tolist(), mn, r
    # zscore (default)
    mu = statistics.mean(vals)
    sd = statistics.stdev(vals) if len(vals) > 1 else 1.0
    sd = sd or 1.0
    return ((np.asarray(vals, dtype=float) - mu) / sd).tolist(), mu, sd


def fit_feature_columns(
    X_raw: list[list[float]],
    n_feat: int,
    method: str = "zscore",
) -> tuple[list[list[float]], list[tuple[float, float]], list[tuple[float, float]]]:
    """列ごとに winsorize → normalize を適用し、intercept 付き設計行列と学習パラメータを返す。

    OLS 学習側の共通前処理。`(X_norm, win_params, norm_params)` を返す:
      - X_norm[ri] = [1.0, v1, v2, ...]（先頭が intercept、列順は特徴量順）
      - win_params[fi] = (w_lo, w_hi)   winsorize 境界（推論時のクランプに使用）
      - norm_params[fi] = (p1, p2)      normalize パラメータ（推論時の変換に使用）

    推論側は `transform_feature_row` で同じパラメータを使って 1 サンプルを変換する
    （学習データの統計でテストを変換することでリークを防ぐ）。

    欠損値（NaN）は winsorize 前に当該列の平均（nanmean・全 NaN 列は 0）で補完する。
    補完統計は学習フォールド内のみで計算するためリークしない（M-2 のマクロ欠損許容用。
    M-1/sector_ols は NaN を生成しないため無影響）。

    numpy ベクトル化版（Issue #304）。NaN 判定・補完の選択（np.isnan/np.where）はビット単位で
    元実装と一致する（値の選択のみで演算を伴わない）。補完平均（col_mean）の集計は
    `sum()/len()`（Python 組み込み・逐次加算）を維持する（`np.sum` は総和順序が異なり
    丸め誤差が生じ得るため、旧実装との数値完全一致要件を満たせない）。

    **行が1つも無い入力は `winsorize` が `min() on empty` で落ちる（＝fail-fast）**。
    中立なパラメータを返して救わない（Issue #518）: `win_params=(0.0, 0.0)` は
    `transform_feature_row` の `max(w_lo, min(w_hi, v))` で**どんな入力も 0.0** にするため、
    params を保持する呼び出し側では切片だけの予測が例外もログも無く出る。空断面を飛ばしたい
    呼び出し側（Fama-MacBeth の空期間）は自分で先に弾く。
    """
    n_rows = len(X_raw)
    X_norm = [[1.0] + [0.0] * n_feat for _ in range(n_rows)]
    win_params: list[tuple[float, float]] = []
    norm_params: list[tuple[float, float]] = []
    X_arr = np.asarray(X_raw, dtype=float) if n_rows else np.empty((0, n_feat), dtype=float)
    for fi in range(n_feat):
        col = X_arr[:, fi]
        is_nan = np.isnan(col)
        present = col[~is_nan].tolist()        # NaN 除外（元の行順を保持）
        col_mean = (sum(present) / len(present)) if present else 0.0
        col_filled = np.where(is_nan, col_mean, col).tolist()
        col_w, w_lo, w_hi = winsorize(col_filled)
        win_params.append((w_lo, w_hi))
        normed, p1, p2 = normalize(col_w, method)
        norm_params.append((p1, p2))
        for ri, v in enumerate(normed):
            X_norm[ri][fi + 1] = v
    return X_norm, win_params, norm_params


def transform_feature_row(
    feat_row: list[float],
    win_params: list[tuple[float, float]],
    norm_params: list[tuple[float, float]],
) -> list[float]:
    """学習済み win/norm パラメータで 1 サンプルを intercept 付き行へ変換する。

    `fit_feature_columns` が返した win_params / norm_params をそのまま渡す。
    欠損値（NaN）は学習列の中心値（norm_params[fi][0]）で補完 → winsorize 境界でクランプ
    → normalize_transform（±5 クランプ）の順。中心値補完は正規化後ほぼ 0 の中立値となり、
    学習統計のみ使用するためリークしない。
    """
    row = [1.0]
    for fi, v in enumerate(feat_row):
        if v != v:   # NaN → 学習列の中心値で補完（中立化・リークなし）
            v = norm_params[fi][0]
        w_lo, w_hi = win_params[fi]
        v_w = max(w_lo, min(w_hi, v))
        row.append(normalize_transform(v_w, *norm_params[fi]))
    return row


def _two_sided_pvalue(t: float, df: int) -> float:
    """両側 p 値。scipy.stats.t.sf による正確な計算（df < 30 でも正しい裾確率）。

    sf(x, df) = 1 - cdf(x, df) は |t| が大きい時に数値的に安定（cdf ≈ 1 の桁落ち回避）。
    """
    if df <= 0 or not math.isfinite(t):
        return float("nan")
    return float(2.0 * scipy_stats.t.sf(abs(t), df))


def ols(X: list, y: list) -> dict | None:
    """OLS 回帰（numpy.linalg.lstsq + scipy.stats.t）。

    SVD ベースの最小二乗法を用いるため、条件数の悪い行列でも数値的に安定。
    返り値: {beta, yhat, r2, adj_r2, rmse, mae, se, t_stat, p_value, df, rank,
            condition_number}。rank < p の場合は se / t_stat / p_value が NaN。
    詳細統計診断（Durbin-Watson・Jarque-Bera・F検定）が必要な場合は
    `ols_with_diagnostics()` を使用すること。
    """
    X_np = np.asarray(X, dtype=float)
    y_np = np.asarray(y, dtype=float)
    if X_np.ndim != 2 or len(X_np) == 0:
        return None
    n, p = X_np.shape

    # SVD ベースの最小二乗解（rcond=None で機械イプシロン × max(n,p) × max(sv)）
    try:
        beta_np, _residuals, rank, sv = np.linalg.lstsq(X_np, y_np, rcond=None)
    except np.linalg.LinAlgError:
        return None
    rank = int(rank)

    yhat_np = X_np @ beta_np
    resid = y_np - yhat_np
    sse = float((resid ** 2).sum())
    ymean = float(y_np.mean())
    sst = float(((y_np - ymean) ** 2).sum())
    r2 = 1.0 - sse / sst if sst > 0 else 0.0
    adj_r2 = 1.0 - (1.0 - r2) * (n - 1) / (n - p - 1) if n > p + 1 else r2
    rmse = math.sqrt(sse / n)
    mae = float(np.abs(resid).mean())

    # 標準誤差・t統計量・p値（df = n - p）。
    # df ≤ 0 または rank < p は推定不能として NaN。
    df = n - p
    se: list[float] = [float("nan")] * p
    t_stat: list[float] = [float("nan")] * p
    p_value: list[float] = [float("nan")] * p
    if df > 0 and rank == p:
        sigma2 = sse / df
        try:
            XtX_inv = np.linalg.inv(X_np.T @ X_np)
            for i in range(p):
                var_i = float(sigma2 * XtX_inv[i, i])
                if var_i >= 0:
                    se[i] = math.sqrt(var_i)
                    if se[i] > 0:
                        t_stat[i] = float(beta_np[i]) / se[i]
                        p_value[i] = _two_sided_pvalue(t_stat[i], df)
        except np.linalg.LinAlgError:
            pass  # 数値特異 — NaN のまま

    # 条件数（特異値の最大 / 最小）。大きいほど数値的に不安定
    cond_number = float(sv[0] / sv[-1]) if len(sv) > 0 and sv[-1] > 0 else float("inf")

    return {
        "beta": [float(b) for b in beta_np],
        "yhat": [float(v) for v in yhat_np],
        "r2": r2, "adj_r2": adj_r2,
        "rmse": rmse, "mae": mae,
        "se": se, "t_stat": t_stat, "p_value": p_value, "df": df,
        "rank": rank,
        "condition_number": cond_number,
    }


def ols_with_diagnostics(X: list, y: list, cov_type: str = "nonrobust") -> dict | None:
    """statsmodels.OLS を用いた詳細統計診断付き OLS。

    cov_type:
        - "nonrobust": 標準 (homoskedastic) 標準誤差
        - "HC3": White の不均一分散頑健 SE（推奨：金融データは異分散が多い）
        - "HC0", "HC1", "HC2": 他の HC 系
    返り値は ols() に以下を追加:
        - durbin_watson: 残差自己相関の検定統計量（1.5〜2.5 なら問題なし）
        - jarque_bera: {stat, pvalue, skew, kurtosis} — 残差正規性
        - f_stat: モデル全体の F 統計量
        - f_pvalue: F 検定の p 値（モデルが意味あるかどうか）
        - cov_type: 使用した共分散行列タイプ
    """
    # 総合入口 `statsmodels.api` は使わない時系列の拡張部品まで読む（SAC の遮断で落ちる・#1348）
    from statsmodels.regression.linear_model import OLS
    from statsmodels.stats.stattools import durbin_watson, jarque_bera

    X_np = np.asarray(X, dtype=float)
    y_np = np.asarray(y, dtype=float)
    if X_np.ndim != 2 or len(X_np) == 0:
        return None
    n, p = X_np.shape

    try:
        model = OLS(y_np, X_np)
        if cov_type == "nonrobust":
            res = model.fit()
        else:
            res = model.fit(cov_type=cov_type)
    except Exception as e:
        log.debug(f"OLS失敗: {e}")
        return None

    df = int(res.df_resid)
    yhat_np = np.asarray(res.fittedvalues)
    resid = np.asarray(res.resid)

    # JB は残差サンプル数が少なすぎると意味がない（n < 8 はスキップ）
    if n >= 8:
        try:
            jb_stat, jb_p, skew, kurt = jarque_bera(resid)
            jb = {
                "stat": float(jb_stat), "pvalue": float(jb_p),
                "skew": float(skew), "kurtosis": float(kurt),
            }
        except Exception as e:
            log.debug(f"Jarque-Bera 計算失敗（jb=None でフォールバック）: {e}")
            jb = None
    else:
        jb = None

    try:
        dw = float(durbin_watson(resid))
    except Exception as e:
        log.debug(f"Durbin-Watson 計算失敗（dw=NaN でフォールバック）: {e}")
        dw = float("nan")

    return {
        "beta": [float(b) for b in res.params],
        "yhat": [float(v) for v in yhat_np],
        "r2": float(res.rsquared),
        "adj_r2": float(res.rsquared_adj),
        "rmse": math.sqrt(float((resid ** 2).mean())),
        "mae": float(np.abs(resid).mean()),
        "se": [float(s) for s in res.bse],
        "t_stat": [float(t) for t in res.tvalues],
        "p_value": [float(pv) for pv in res.pvalues],
        "df": df,
        "rank": int(res.df_model) + 1,  # +1 for intercept-or-not (statsmodels 流儀)
        "condition_number": float(res.condition_number) if hasattr(res, "condition_number") else float("nan"),
        # 追加診断
        "durbin_watson": dw,
        "jarque_bera": jb,
        "f_stat": float(res.fvalue) if res.fvalue is not None else float("nan"),
        "f_pvalue": float(res.f_pvalue) if res.f_pvalue is not None else float("nan"),
        "cov_type": cov_type,
    }


def ridge_regression(X: list, y: list,
                     alphas: list[float] | None = None) -> dict | None:
    """Ridge 回帰（L2 正則化）。多重共線性が高い特徴量で OLS が不安定な場合の代替。

    `sklearn.linear_model.RidgeCV` で `alphas` から最適 α を選択する。選び方は
    **効率的な一個抜き交差検証（LOO・`cv=None`）で、行の並び順に依存しない**。
    KFold（`cv=整数`）へ戻さないこと——シャッフルなしの KFold は fold が行の並びで決まり、
    同じデータでも DB の返す順だけで業種ごと α と gap_ratio が変わっていた（#697・ADR-0058）。
    `shuffle=True, random_state=固定` でも置換が行番号に掛かるので並び依存は消えない。

    返り値は `ols()` と同じスキーマ（beta, yhat, r2, adj_r2, rmse, mae, df,
    rank, condition_number）。SE / t / p 値は Ridge では伝統的に定義されないため
    NaN を返す（推論より予測精度を重視する場合に適切）。
    追加で `alpha`（選択された正則化パラメータ）を返す。

    Args:
        X: 設計行列（切片列を含む）
        y: 目的変数
        alphas: 探索する α 候補（None なら `RIDGE_ALPHAS`）
    """
    from sklearn.linear_model import RidgeCV

    X_np = np.asarray(X, dtype=float)
    y_np = np.asarray(y, dtype=float)
    if X_np.ndim != 2 or len(X_np) == 0:
        return None
    n, p = X_np.shape

    if alphas is None:
        alphas = list(RIDGE_ALPHAS)

    # 切片は X に含めて RidgeCV(fit_intercept=False) とする（既存呼び出しと一貫）
    try:
        model = RidgeCV(
            alphas=alphas,
            fit_intercept=False,
            cv=None,                       # LOO（並び順に依存しない・#697）
            scoring="neg_mean_squared_error",
        )
        model.fit(X_np, y_np)
    except Exception as e:
        log.debug(f"Ridge 回帰の fitting 失敗（None を返却）: {e}")
        return None

    beta_np = np.asarray(model.coef_)
    yhat_np = X_np @ beta_np
    resid = y_np - yhat_np
    sse = float((resid ** 2).sum())
    ymean = float(y_np.mean())
    sst = float(((y_np - ymean) ** 2).sum())
    r2 = 1.0 - sse / sst if sst > 0 else 0.0
    adj_r2 = 1.0 - (1.0 - r2) * (n - 1) / (n - p - 1) if n > p + 1 else r2
    rmse = math.sqrt(sse / n)
    mae = float(np.abs(resid).mean())

    return {
        "beta":  [float(b) for b in beta_np],
        "yhat":  [float(v) for v in yhat_np],
        "r2": r2, "adj_r2": adj_r2,
        "rmse": rmse, "mae": mae,
        "se":      [float("nan")] * p,
        "t_stat":  [float("nan")] * p,
        "p_value": [float("nan")] * p,
        "df": n - p,
        "rank": p,
        "condition_number": float("nan"),
        "alpha": float(model.alpha_),
        "method": "ridge",
    }


def macro_risk_exposure(loadings, factor_cov) -> float:
    """系統的マクロリスク曝露 R_macro = sqrt(betaᵀ・Σ_macro・beta)（ADR-0002 §5）。

    マクロ因子で説明されるリターンの標準偏差。per-stock 事後ローディング ``loadings``
    （β ベクトル）と選択マクロ因子の共分散行列 ``factor_cov``（Σ_macro）から算出する。
    μ・R2 と同じ「リターン単位」になるため、効用 U = μ − λ·R の λ が次元整合する
    （総リスク ≒ sqrt(系統的² + 固有²) として R2 のマクロ起因成分に分解できる）。
    ‖β‖（L2 ノルム）では単位がリターンにならないため ADR で棄却された定義。

    Raises:
        ValueError: ベクトル/行列の次元が不整合なとき（fail fast）。
    """
    b = np.asarray(loadings, dtype=float).ravel()
    S = np.asarray(factor_cov, dtype=float)
    if b.size == 0:
        return 0.0
    if S.shape != (b.size, b.size):
        raise ValueError(
            f"factor_cov の形状 {tuple(S.shape)} が loadings 次元 ({b.size},) と不整合"
        )
    var = float(b @ S @ b)
    # 対称半正定値行列からの僅少な数値的負値を 0 にクリップしてから sqrt をとる。
    return math.sqrt(max(var, 0.0))


def normalize_transform(val: float, param1: float, param2: float, method: str = "zscore") -> float:
    """学習データから求めたパラメータでスカラー値を変換する。z-score は ±5 にクリップ。"""
    if method == "log":
        z = (math.log(max(val, 1e-9)) - param1) / (param2 or 1.0)
    elif method == "minmax":
        z = (val - param1) / (param2 or 1.0)
    else:
        z = (val - param1) / (param2 or 1.0)
    return max(-5.0, min(5.0, z))


def check_collinearity(X_cols: list[list[float]], feature_names: list[str],
                       corr_threshold: float = 0.9,
                       vif_threshold: float = 10.0) -> dict:
    """多重共線性チェック。Pearson 相関行列と VIF を計算する。

    X_cols: 列指向の特徴量行列 [feature1_vals, feature2_vals, ...]
    feature_names: 各列の名前。len(X_cols) と一致する必要がある。

    Returns:
        {
            "correlation": [[float]],          # k×k 行列（対称、対角=1）
            "vif": [float],                    # 各特徴量の VIF（計算不能なら NaN）
            "high_corr_pairs": [(i, j, r)],    # |r| > corr_threshold の組
            "high_vif": [(i, vif)],            # vif > vif_threshold の特徴量
        }

    VIF (Variance Inflation Factor) は特徴量 i を他の特徴量で回帰した R² から
    VIF_i = 1 / (1 - R²_i) で求める。VIF > 10 で多重共線性ありと判断するのが
    慣例（Kutner et al. 2005）。
    """
    k = len(X_cols)
    if k == 0 or len(X_cols[0]) < 3 or len(feature_names) != k:
        return {"correlation": [], "vif": [], "high_corr_pairs": [], "high_vif": []}

    n = len(X_cols[0])

    # ── Pearson 相関行列（np.corrcoef でベクトル化）──────────────────
    X_arr = np.array(X_cols, dtype=float)  # shape: (k, n)
    corr_matrix = np.corrcoef(X_arr)       # shape: (k, k)、ゼロ分散列は NaN
    corr = corr_matrix.tolist()
    high_corr_pairs: list[tuple] = []
    for i in range(k):
        for j in range(i + 1, k):
            r = corr_matrix[i, j]
            if not np.isnan(r) and abs(r) > corr_threshold:
                high_corr_pairs.append((i, j, round(float(r), 4)))

    # ── VIF（各特徴量を他の特徴量で OLS 回帰）───────────────────────
    vif: list[float] = []
    high_vif: list[tuple] = []
    if k < 2:
        # 特徴量が 1 つしかない場合、VIF は定義できない（常に 1）
        vif = [1.0]
    else:
        for i in range(k):
            # 特徴量 i を目的変数、その他を説明変数として OLS
            y_i = X_cols[i]
            X_others = [
                [1.0] + [X_cols[j][r] for j in range(k) if j != i]
                for r in range(n)
            ]
            res = ols(X_others, y_i)
            if res is None or res["r2"] >= 0.9999:
                # 完全共線（行列特異 or R²≈1）→ VIF は無限大相当
                vif_i = float("inf")
            else:
                vif_i = 1.0 / max(1.0 - res["r2"], 1e-12)
            vif.append(vif_i)
            if vif_i > vif_threshold:
                high_vif.append((i, round(vif_i, 2) if math.isfinite(vif_i) else None))

    return {
        "correlation": [[round(v, 4) if v == v else None for v in row] for row in corr],
        "vif": [round(v, 2) if math.isfinite(v) else None for v in vif],
        "high_corr_pairs": [
            {"feature_a": feature_names[i], "feature_b": feature_names[j], "r": r}
            for i, j, r in high_corr_pairs
        ],
        "high_vif": [
            {"feature": feature_names[i], "vif": v}
            for i, v in high_vif
        ],
    }


def _fit_predict_fold(
    train_samples: list[tuple],
    test_samples: list[tuple],
    n_feat: int,
    y_norm_method: str = "zscore",
) -> tuple[list[float], list[float]] | None:
    """フォールドの学習・予測を実行し (yhat_orig, y_test_orig) を返す。失敗時は None。

    kfold_cv / walk_forward_cv_monthly の共通フレーム:
    winsorize → normalize → OLS → 予測 → 逆変換。
    """
    X_train_raw = [s[0] for s in train_samples]
    y_train_raw = [s[1] for s in train_samples]

    X_train_norm, win_params, norm_params = fit_feature_columns(X_train_raw, n_feat)

    y_train, y_mu, y_sd = normalize(y_train_raw, y_norm_method)
    result = ols(X_train_norm, y_train)
    if not result:
        return None
    beta = result["beta"]

    X_test_norm = [transform_feature_row(s[0], win_params, norm_params) for s in test_samples]

    yhat_norm = [sum(row[j] * beta[j] for j in range(len(beta))) for row in X_test_norm]
    if y_norm_method == "log":
        yhat_orig = [math.exp(min(v * y_sd + y_mu, LOG_PRED_CAP)) for v in yhat_norm]
    else:
        yhat_orig = [v * y_sd + y_mu for v in yhat_norm]
    return yhat_orig, [s[1] for s in test_samples]


def kfold_cv(samples: list, n_folds: int = 5,
             y_norm_method: str = "log") -> list[dict]:
    """
    横断的 k-fold CV。
    samples: [(feature_row: list[float], target: float), ...]
    Returns: [{fold, n_train, n_test, r2, rmse_pct}, ...]
    各 fold で学習データの正規化パラメータのみを使いテストを評価する（リーク防止）。
    """
    import random
    n = len(samples)
    n_feat = len(samples[0][0]) if n > 0 else 0
    if n < n_folds * 2 or n_feat == 0:
        return []

    rng = random.Random(42)
    indices = list(range(n))
    rng.shuffle(indices)
    fold_size = n // n_folds

    fold_results = []
    for fold in range(n_folds):
        test_idx  = set(indices[fold * fold_size: (fold + 1) * fold_size])
        train_idx = [i for i in indices if i not in test_idx]

        train_samples = [samples[i] for i in train_idx]
        test_samples  = [samples[i] for i in list(test_idx)]

        fold_res = _fit_predict_fold(train_samples, test_samples, n_feat, y_norm_method)
        if fold_res is None:
            continue
        yhat_orig, y_test_orig = fold_res

        ymean = statistics.mean(y_test_orig)
        sst = sum((v - ymean) ** 2 for v in y_test_orig)
        sse = sum((yhat_orig[i] - v) ** 2 for i, v in enumerate(y_test_orig))
        r2 = 1 - sse / sst if sst > 0 else 0.0
        rmse = math.sqrt(sse / len(y_test_orig))
        rmse_pct = rmse / abs(ymean) * 100 if ymean != 0 else 0.0

        fold_results.append({
            "fold":    fold + 1,
            "n_train": len(train_samples),
            "n_test":  len(test_samples),
            "r2":      round(r2, 4),
            "rmse_pct": round(abs(rmse_pct), 2),
        })

    return fold_results


def walk_forward_cv_monthly(
    samples_by_ym: dict,
    feature_names: list,
    min_train_months: int = 18,
    step_months: int = 3,
    return_residuals: bool = False,
    fit_predict=None,
    embargo_months: int = 0,
    pass_train_groups: bool = False,
    train_exclude: dict | None = None,
) -> list[dict] | tuple[list[dict], dict]:
    """月次ウォークフォワードCV（FUTURE_TASKS.md 仕様）。
    samples_by_ym: {"YYYY-MM": [(feature_row: list[float], target: float), ...]}
    学習: index < i の全月、テスト: index = i の1ヶ月、step_months ずつスライド。
    y正規化: zscore（対数リターンは無次元のため log 変換不要）。
    ルックアヘッドバイアスなし: テスト月データは学習に使わない。
    Returns: [{test_ym, n_train, n_test, r2, rmse}, ...]
    return_residuals=True のとき (fold_results, residuals_by_ym) を返す。
      residuals_by_ym = {test_ym: [(yhat, y_true), ...]}（テストサンプル順）。
      R3（セクター×サイズ別バケットの CV-RMSE・`macro_snapshots.r3_buckets`）のように、個別残差を
      外部メタデータでグループ集計したい用途向け。テストサンプルの並び順は
      samples_by_ym[test_ym] と一致するため、呼び出し側で同順のメタ列と突合できる。
    fit_predict: None=OLS（既定）。callable の場合 fit_predict(train_samples, test_samples)
      → (yhat_orig, y_test_orig) を呼ぶ（XGBoost 等の injectable コールバック用・ADR-0003 §3）。
      None を返したフォールドはスキップ。callable を渡しても M-1 の挙動は変わらない。
    pass_train_groups: True のとき fit_predict を 3 引数 fit_predict(train_samples, test_samples,
      train_groups) で呼ぶ。train_groups = 各学習月のサンプル数リスト（train_samples の連結順と
      一致・合計=len(train_samples)）。learning-to-rank（XGBRanker）が各月を1クエリグループとして
      fit(group=...) へ渡すための最小拡張（M-5・Issue #362）。既定 False では従来の 2 引数呼び出し
      で M-1/M-2/M-3 の挙動は不変。
    embargo_months: purge ギャップ（月数・既定0=後方互換）。目的変数が H 週先リターンの
      とき、テスト月のラベル窓 [t, t+H] と時間重複する直近 embargo_months ヶ月分を学習
      集合から除外し、López de Prado (2018, Ch.7) の purged walk-forward を実現する
      （ADR-0014）。0 のとき従来の train_yms = all_yms[:i] と完全一致。M-1/M-2 は 52 週先
      ラベルのため LABEL_HORIZON_MONTHS(=12) を渡す。学習開始は min_train_months + embargo_months
      月目に後ろ倒しされ（案B）、embargo 後も min_train_months 分の学習期間が保証される。
    train_exclude: {ym: {行番号, ...}}（行番号は samples_by_ym[ym] の位置）。学習側に積むときだけ該当行を
      落とし、train_groups も落とした後の行数で数える。**テスト月の行には効かない**＝評価域は変わらない。
      fold_results に `n_train_excluded`（その fold で落とした行数）を載せる。既定 None では従来と完全に
      同一（`momentum_gate --train-exclude-index`・#1068）。
    """
    all_yms = sorted(samples_by_ym.keys())
    if len(all_yms) < min_train_months + embargo_months + 1:
        return ([], {}) if return_residuals else []

    n_feat = len(feature_names)

    fold_results = []
    residuals_by_ym: dict[str, list[tuple[float, float]]] = {}
    # 進捗（#545）。ここは M-1/M-2/M-6 が共有する CV ループで、**実行時間の後半を占める**
    # （M-1 の実測では全体の6割がスナップショット構築より後段）。刻まないと画面は
    # 「構築 4024/4024」のまま静止し、固まっているのと区別できない。
    fold_idx = [i for i in range(min_train_months + embargo_months, len(all_yms), step_months)]
    for done, i in enumerate(fold_idx):
        progress.emit("交差検証（walk-forward）", done, len(fold_idx))
        test_ym = all_yms[i]
        train_yms = all_yms[:max(0, i - embargo_months)]

        train_samples: list[tuple] = []
        train_groups: list[int] = []
        n_excluded = 0
        for ym in train_yms:
            ym_samples = samples_by_ym[ym]
            drop = train_exclude.get(ym) if train_exclude else None
            if drop:
                kept = [s for j, s in enumerate(ym_samples) if j not in drop]
                n_excluded += len(ym_samples) - len(kept)
                ym_samples = kept
            if not ym_samples:
                continue
            train_samples.extend(ym_samples)
            train_groups.append(len(ym_samples))
        test_samples = samples_by_ym.get(test_ym, [])

        if len(train_samples) < 5 or not test_samples:
            continue

        if fit_predict is None:
            fold_res = _fit_predict_fold(train_samples, test_samples, n_feat)
        else:
            try:
                if pass_train_groups:
                    fold_res = fit_predict(train_samples, test_samples, train_groups)
                else:
                    fold_res = fit_predict(train_samples, test_samples)
            except Exception:
                continue
        if fold_res is None:
            continue
        yhat_orig, y_test_orig = fold_res

        ymean = statistics.mean(y_test_orig)
        sst = sum((v - ymean) ** 2 for v in y_test_orig)
        sse = sum((yhat_orig[i2] - v) ** 2 for i2, v in enumerate(y_test_orig))
        r2 = 1 - sse / sst if sst > 0 else 0.0
        rmse = math.sqrt(sse / len(y_test_orig))

        fold_row = {
            "test_ym": test_ym,
            "n_train": len(train_samples),
            "n_test":  len(test_samples),
            "r2":      round(r2, 4),
            "rmse":    round(rmse, 4),
        }
        if train_exclude is not None:
            fold_row["n_train_excluded"] = n_excluded
        fold_results.append(fold_row)
        if return_residuals:
            residuals_by_ym[test_ym] = list(zip(yhat_orig, y_test_orig))

    progress.emit("交差検証（walk-forward）", len(fold_idx), len(fold_idx))
    if return_residuals:
        return fold_results, residuals_by_ym
    return fold_results


# ── M-1/M-2 Phase A: マクロ特徴量 ──────────────────────────────────────────

# feature_name → (series_code, transform: "yoy" | "zscore") の正本は
# plugins/macro_snapshots.py::_MACRO_MAP（ADR-0003 §3 循環依存ハック解消）。
def _macro_feature_map() -> dict[str, tuple[str, str]]:
    from plugins.macro_snapshots import _MACRO_MAP
    return _MACRO_MAP


def get_macro_features(
    db,
    ref_date: str,
    feature_names: list[str],
    window_days: int = 30,
    zscore_years: int = 5,
) -> dict[str, float | None]:
    """MacroData テーブルから ref_date 時点のマクロ特徴量 dict を返す。

    yoy  : (直近 window_days 平均 − 1年前 window_days 平均) / 1年前平均
    zscore: (直近 window_days 平均 − zscore_years 全体平均) / 全体標準偏差
    DB 未蓄積（データなし/不足）は None を返す。呼び出し側でサンプルを除外すること。
    """
    from datetime import date as _date, timedelta as _td
    from database import MacroData  # lazy import to avoid circular dependency

    ref = _date.fromisoformat(ref_date)
    result: dict[str, float | None] = {}
    macro_map = _macro_feature_map()

    # 必要な series_code を集約し、1 クエリで取得（N+1 回避）
    series_needed: dict[str, str] = {}  # series_code → transform
    valid_fnames: list[str] = []
    for fname in feature_names:
        if fname not in macro_map:
            result[fname] = None
            continue
        scode, ttype = macro_map[fname]
        series_needed[scode] = ttype
        valid_fnames.append(fname)

    if not series_needed:
        return result

    has_zscore = any(t == "zscore" for t in series_needed.values())
    lookback_days = zscore_years * 366 if has_zscore else 365 + window_days + 30
    since = (ref - _td(days=lookback_days)).isoformat()

    # 3列だけ引く（Issue #482）。macro_data は11列あり ORM 全列だと 8.7MB / 3列なら 2.6MB
    # （db_egress の EGRESS_COST_TABLE 実測）。読むのは直後の3属性だけで、
    # macro_snapshots._preload_macro_impl も同じ3列に絞っている（非対称の解消）。
    rows = (
        db.query(MacroData.series_code, MacroData.trade_date, MacroData.close)
        .filter(
            MacroData.series_code.in_(list(series_needed.keys())),
            MacroData.trade_date >= since,
            MacroData.trade_date <= ref_date,
            MacroData.close.isnot(None),
        )
        .order_by(MacroData.series_code, MacroData.trade_date)
        .all()
    )

    by_series: dict[str, dict[str, float]] = {}
    for r in rows:
        by_series.setdefault(r.series_code, {})[r.trade_date] = r.close

    win_start = (ref - _td(days=window_days)).isoformat()

    for fname in valid_fnames:
        scode, ttype = macro_map[fname]
        date_close = by_series.get(scode, {})
        if not date_close:
            result[fname] = None
            continue

        current_vals = [v for d, v in date_close.items() if d >= win_start]
        if not current_vals:
            result[fname] = None
            continue
        current_avg = statistics.mean(current_vals)

        if ttype == "yoy":
            ref_1y  = ref - _td(days=365)
            p_start = (ref_1y - _td(days=window_days)).isoformat()
            p_end   = (ref_1y + _td(days=window_days)).isoformat()
            prev_vals = [v for d, v in date_close.items() if p_start <= d <= p_end]
            if not prev_vals:
                result[fname] = None
                continue
            prev_avg = statistics.mean(prev_vals)
            result[fname] = (current_avg - prev_avg) / prev_avg if prev_avg else None

        elif ttype == "zscore":
            all_vals = list(date_close.values())
            if len(all_vals) < 20:
                result[fname] = None
                continue
            mu = statistics.mean(all_vals)
            sigma = statistics.stdev(all_vals) if len(all_vals) > 1 else 0.0
            result[fname] = (current_avg - mu) / sigma if sigma else None

    return result


def current_macro_snapshot(db, ref_date: str | None = None) -> dict | None:
    """`read_producer_scores(db, macro_snapshot)` へ渡す当日のマクロ値（ADR-0004）。

    共有 macro_beta の `selected_factors` の分だけを `ref_date`（既定は今日）の値で返す。M-1 の μ̂ は
    これが無いと再構成されない（`producer_scores` が r_macro しか返さない）。他のモデルは無視する。
    選ばれた因子が無い・値が全部欠けているときは None。読み手（`recommend` / `prediction_snapshots`）は
    これ1つを使う——組み立てを写すと、1か所だけ渡し忘れても例外が出ず
    M-1 の μ̂ だけが黙って空になる（#1005 で実際に起きた）。
    """
    from datetime import date as _date
    from database import get_macro_beta

    meta, _ = get_macro_beta(db, with_loadings=False)   # 因子名だけ（#482）
    factors = (meta or {}).get("selected_factors") or []
    if not factors:
        return None
    raw = get_macro_features(db, ref_date or _date.today().isoformat(), factors)
    return {k: v for k, v in raw.items() if v is not None} or None


def momentum_cutoffs(ref_date: str, long_months: int = 12,
                     short_months: int = 1) -> tuple[str, str]:
    """モメンタム2脚の基準日 `(short_cutoff, long_cutoff)` を返す。

    `get_momentum_return` と、DB 側で必要な2本だけを引く呼び出し側
    （`recommend.compute_momentum_z`）が同じ境界を使うための単一情報源。
    ここがズレると「DB から取った行では届かない cutoff」を関数側が要求して
    静かに欠測が増えるため、定数を二重に持たない。
    """
    from datetime import date as _date, timedelta as _td

    ref = _date.fromisoformat(ref_date)
    return ((ref - _td(days=short_months * 30)).isoformat(),
            (ref - _td(days=long_months * 30)).isoformat())


def get_momentum_return(
    price_rows: list,
    ref_date: str,
    long_months: int = 12,
    short_months: int = 1,
) -> float | None:
    """Jegadeesh-Titman 型モメンタムを算出する。

    log(P_{ref - short_months} / P_{ref - long_months}) を返す。
    price_rows: .trade_date (str "YYYY-MM-DD") と .close (float) を持つオブジェクト列。
    リークなし — ref_date より未来の行は無視する。

    price_rows は「各 cutoff 以下の最終バー」さえ含んでいれば全期間である必要はない
    （`momentum_cutoffs` で絞った2行だけを渡しても結果は同一）。
    """
    if not price_rows:
        return None

    short_cutoff, long_cutoff = momentum_cutoffs(ref_date, long_months, short_months)

    eligible = [
        (r.trade_date, r.close)
        for r in price_rows
        if r.trade_date <= ref_date and r.close and r.close > 0
    ]
    if not eligible:
        return None

    short_cands = [(d, c) for d, c in eligible if d <= short_cutoff]
    long_cands  = [(d, c) for d, c in eligible if d <= long_cutoff]

    if not short_cands or not long_cands:
        return None

    # 両脚が同一バーに解決されたら測定不能（#430）。株価が止まった銘柄では
    # short_cutoff / long_cutoff のどちらも同じ最終バーを指し、log(P/P)=0.0 が
    # 「モメンタム 0 の正常な銘柄」として返る＝呼び出し側（compute_momentum_z）が
    # winsorize/Zスコアの母集団へ混入させてしまう。0 は測定結果ではなく欠測。
    if short_cands[-1][0] == long_cands[-1][0]:
        return None

    short_price = short_cands[-1][1]
    long_price  = long_cands[-1][1]

    return math.log(short_price / long_price)
