import logging
from typing import Any
from collections import defaultdict, namedtuple
from .base import AnalysisPlugin
from .utils import PREPROCESS_VERSION, fit_zscore_stats, normalize_transform

log = logging.getLogger(__name__)


METRICS = [
    "z_roe", "z_op_margin", "z_revenue", "z_cf_ratio",
    "z_equity_ratio", "z_eps", "gap_ratio", "z_de_ratio", "z_momentum", "mu",
]

# financial_metrics VIEW の列ではなく実行時計算で埋める指標（SELECT_COLS から除く）。
# z_momentum = 週次株価から都度計算（compute_momentum_z）
# mu         = μ producer（M-1/M-2/M-3/M-4/M-6）の永続化スコア（compute_mu_z・Issue #423 子4）
RUNTIME_METRICS = ("z_momentum", "mu")

# μ̂ の出所（sell_ranking の mu_source と同じ producer 集合・ADR-0004）。
# 買い側の既定は **None＝μ̂ を使わない**（Issue #423 子4）。売り側は既定 macro_enet だが、
# 買い側 rank-IC と売り側 spread は順位が逆転しうる（ADR-0022）ため、買いの既定重みへ
# 無検証で持ち込まない。既定を動かすときは ADR-0028 の昇格ゲート（増減どちらも補正後αを
# 通す実測）を必ず通すこと。
MU_SOURCE_OPTIONS = [
    {"value": "",                  "label": "使わない（既定）"},
    {"value": "macro_risk_return", "label": "線形回帰（M-1）"},
    {"value": "macro_dlm",         "label": "ベイズ状態空間（M-3）"},
    # M-4（macro_ensemble）は退役につき選択肢から除去（ADR-0044・p=0.810 で M-6 単体と互角）。
    # M-2（macro_gbdt）は**退役ではない**が供給者から降ろした（ADR-0052）。画面のタブも
    # COMPARISON_MODELS も残り、SHAP による解釈と比較の基準線として動き続ける。
    {"value": "macro_enet",        "label": "正則化線形（M-6）"},
]

# 成長重視だけは walk-forward 推定（scripts/preset_weight_walkforward.py）の重みを反映した
# （#546・ADR-0059 追記）。OOF の対比較で補正後 α を通ったのが成長重視だけで、残り3つは ns
# なので静的のまま。反映値は推定の比（2.504 : 0.449 = 5.58）を 0.1 刻みに乗せた 2.8 : 0.5。
# スコアは重みの合計で割るので定数倍は順位を変えないが、分析画面のプリセットボタンは重みを
# 0.1 刻みのスライダーへ入れてから送る＝刻みに乗っていないと画面経由だけ黙って別の重みになる
# （test_recommend.py::TestConstants が analysis.js の刻みと照合する）。
PRESETS = {
    "バランス型":  {"z_roe": 1.0, "z_op_margin": 1.0, "z_revenue": 0.8, "z_cf_ratio": 0.8, "z_equity_ratio": 0.5, "gap_ratio": 0.5, "z_momentum": 0.5},
    "成長重視":    {"z_revenue": 2.8, "z_roe": 0.5, "z_op_margin": 0.5, "z_cf_ratio": 0.5, "gap_ratio": 0.5},
    "割安重視":    {"gap_ratio": 2.0, "z_roe": 1.0, "z_op_margin": 1.0, "z_equity_ratio": 0.5},
    "高収益重視":  {"z_roe": 2.0, "z_op_margin": 2.0, "z_cf_ratio": 1.0, "z_equity_ratio": 0.5},
}

# 被覆率（値がある指標の |w| 和 ÷ 全指標の |w| 和）の下限の既定値＝画面の min_coverage
# スライダーの初期値。/api/backtest と昇格ゲート（scripts/preset_ic_gate.py）はこの値で採点する
# ＝画面の既定の並びを測る（Issue #745）。
DEFAULT_MIN_COVERAGE = 0.5

# 表示・フィルタで使う financial_metrics 列（Issue #441）。VIEW は97列あるが recommend が
# 読むのはここと METRICS だけで、全列×全社（実測 4,430 行）を転送すると本番 Supabase 実測
# 3.00s、必要列だけなら 1.16s。Render の 30秒リクエスト上限は有料プランでも変わらないため、
# 余裕は列を絞って確保する。
_DISPLAY_COLS = (
    "edinet_code", "sec_code", "company_name", "industry", "year", "period_end",
    "market_cap", "per", "pbr", "roe", "op_margin", "rev_growth",
)

# VIEW（financial_metrics）由来の指標。実行時計算の RUNTIME_METRICS の補集合で、
# **消費側の期内 winsorize→標準化の対象**でもある（Issue #509・fit_view_metric_stats）。
VIEW_METRICS = tuple(m for m in METRICS if m not in RUNTIME_METRICS)

# 実際に SELECT する列。METRICS から導出するので、指標を METRICS へ足せば転送列も自動で
# 追従する（列リストを二重管理しない）。RUNTIME_METRICS は VIEW 列ではなく実行時計算なので除く。
# weights のキーは coerce_params が METRICS へ制限するため、ここに無い列は読まれない。
SELECT_COLS = tuple(dict.fromkeys(_DISPLAY_COLS + VIEW_METRICS))

_MomentumPX = namedtuple("_MomentumPX", "trade_date close")

# 週次株価ロードの遡及上限日数（Issue #418）。get_momentum_return は long_months=12＝
# as_of - 360日 までしか参照しないため、余裕1ヶ月を足した 400 日で情報損失はゼロ。
# 下限なしの全期間ロード（本番 stock_price_weekly は実測 1,271,282 行）は Supabase pooler の
# statement_timeout(2min) を踏んで接続を壊す（docs/GOTCHAS.md・Issue #311 と同型）。
_MOMENTUM_LOOKBACK_DAYS = 400

# edinet_code の IN 句チャンクサイズ（Issue #311/#418）。候補全社（実測 3,677）を単一クエリへ
# 一括バインドするとプランナ負荷が上がるため、macro_snapshots.load_weekly_prices_chunked と
# 同じ 500 社ずつに分割する。
_MOMENTUM_CODE_BATCH = 500

# データ駆動プリセット名（Issue #271）。PRESETS には含めず、recommend_factor_premia.py が
# 永続化した最新のFama-MacBethファクタープレミアムから resolve_weights() が動的に組み立てる。
STATISTICAL_PRESET_NAME = "統計的最適化"


def get_dynamic_preset(db: Any) -> dict | None:
    """DB永続化済みのFama-MacBethファクタープレミアムから統計的最適化プリセットの重みを
    組み立てる（recommend_factor_premia.py --persist が書き込む・未実行ならNone）。

    METRICS 外の factor は採らない（Issue #441）。この重みは coerce_params を通らない
    経路（execute 内の resolve_weights）で使われる一方、読み取り列は METRICS から導出
    するため、範囲外のキーが混ざると値が取れず黙って None 扱い＝カバレッジが下がる。
    全て範囲外なら None を返してバランス型へフォールバックさせる。

    mu は対象外（Issue #423 子4）。Fama-MacBeth の断面回帰は財務・株価由来の factor だけを
    推定しており（`recommend_factor_premia.build_period_panel` が RUNTIME_METRICS を除外）
    μ̂ の premium は存在しない。仮に混ざると mu_source 未指定の実行を reject させてしまい、
    「統計的最適化」プリセットが選べなくなるため、ここで構造的に落とす。

    **前処理の世代が一致しない行は採らない**（Issue #517）。`mean_b` の単位は推定時の断面
    前処理に依存する（#509 で「生スケール1単位あたり」→「1sd あたり」へ変わった）。永続化行が
    世代を持たなかったため、是正から次の月次実行までの間、**旧単位の重み × 新単位の特徴量**
    という昇格ゲート（ADR-0028）が一度も測っていない組み合わせが本番に出ていた。

    不一致なら「まだ算出されていない」と同じ扱い（None → バランス型へフォールバック）にする。
    **古い一致ランを探しにいかない**——鮮度が落ちた重みを黙って使うのは、この Issue が塞ごうと
    している失敗そのもの。世代を上げたら `factor_premia` を回す、が構造的に強制される。
    """
    from database import get_latest_factor_premia
    premia = get_latest_factor_premia(db)
    if not premia:
        return None
    versions = {vals.get("preprocess_version") for vals in premia.values()}
    if versions != {PREPROCESS_VERSION}:
        log.warning(
            "統計的最適化プリセットを採用しない: 永続化された前処理世代 %s が期待値 %r と一致しない"
            "（recommend_factor_premia を回し直すまでバランス型へフォールバック・#517）",
            sorted(str(v) for v in versions), PREPROCESS_VERSION)
        return None
    weights = {factor: vals["mean_b"] for factor, vals in premia.items()
               if factor in METRICS and factor != "mu"}
    return weights or None


def get_all_presets(db: Any) -> dict:
    """UI表示用: 静的PRESETSに動的プリセット（算出済みなら）をマージして返す。

    recommend.execute() と GET /api/recommend/presets が共用する（両者とも
    フロントエンドのプリセット切替UIが参照する presets 辞書を返す必要があるため）。
    """
    dynamic_preset = get_dynamic_preset(db)
    if dynamic_preset is not None:
        return {**PRESETS, STATISTICAL_PRESET_NAME: dynamic_preset}
    return PRESETS


def resolve_weights(db: Any, preset_name: str) -> dict:
    """プリセット名から重みdictを解決する。

    静的PRESETSに一致すればそれを返す。STATISTICAL_PRESET_NAMEはDBの動的プリセットから
    解決し、未実行（データなし）ならバランス型へフォールバックする（recommend/backtest共用）。
    """
    if preset_name in PRESETS:
        return PRESETS[preset_name]
    if preset_name == STATISTICAL_PRESET_NAME:
        dynamic = get_dynamic_preset(db)
        if dynamic is not None:
            return dynamic
    return PRESETS["バランス型"]


def fit_view_metric_stats(records: list, weights: dict) -> dict:
    """断面レコード集合から VIEW 由来指標の (mean, sd) を作る（Issue #509）。

    `financial_metrics` VIEW の `z_*` は年度窓で `(x - AVG) / STDDEV_SAMP` を掛けるだけで
    **winsorize を通らない**。`op_margin` と `cf_ratio` は分母が `pl_revenue` で共通なため、
    それがゼロ近傍の1社が両列で同じ極端値（実測 -61.6）を取り、その1社が `STDDEV_SAMP` を
    支配して残り全社の Z を 0 近傍へ潰す。実測では `z_op_margin` の 99.4% が |z|<0.2・尖度
    1562 で、**同じ重み 1.0 の実効的な影響力が列間で最大 73倍違っていた**（#469 で決着）。

    ここで期内（＝同一断面）winsorize→標準化のパラメータを作り直すことで、重み 1.0 の意味を
    列間で揃える。`gap_ratio` のような Z でない列（単位は％）も同じ扱いにする——揃えるべきは
    「VIEW 列かどうか」ではなく「同一のスコア合成へ入るかどうか」。
    `sell_ranking.execute` が保有銘柄のスコアで先に採っていた方式と同型。

    RUNTIME_METRICS（`z_momentum` / `mu`）は `compute_momentum_z` / `compute_mu_z` が既に
    期内標準化済みなので**除外する**（二重標準化しない）。

    **`records` の `year` が混ざるのは正常**（Issue #520・2026-08-25 に実測して決着）。
    `latest_year_subq` は各社の最新年度を1行ずつ返すので、実測では 2025年度 1,249社 /
    2026年度 2,475社（33.5% : 66.5%）と**3社に1社が別年度**になる。これは提出の遅速ではなく
    **決算期の違い**で、year=2025 の中身は 2025-12 期(537社)・2025-09 期(189社)・2025-06 期
    (157社)、year=2026 はほぼ 2026-03 期(2,141社)。直近決算からの経過はどちらも 5〜8ヶ月で
    鮮度は同程度＝**「同一時点で入手可能な各社の最新財務」という正しい断面**である。

    したがって**年度別に標準化し直さない**。年度で切ると 12月期決算と3月期決算を別々の分布で
    評価することになり、「同じ市場で割安な銘柄を探す」という目的に反する。年度別標準化に
    変えると順位は動く（Spearman 0.908・上位100の重複 76%・上位100 の 2025年度組が 43→26社）
    が、**動いた先が正しいという根拠は無い**——同一企業で両年度を持つ 1,723社の `gap_ratio` は
    median diff +1.11・2026 が大きい会社 51.4% と**系統的なシフトが無い**ため、年度別の
    mean 差（+54.2 vs +42.7）は母集団の構成差であって混在が持ち込んだ歪みではない。

    なお「`gap_ratio` だけが年度正規化を通らないので危ない」という非対称も**成り立たない**。
    VIEW の `z_*` も年度で sd が桁違いに変わる（実測 `z_op_margin` は 2025年度 0.0159 /
    2026年度 0.0003 ＝ 53倍）。上の #469 の機構がそのまま出ているだけで、**この関数が断面で
    作り直す (mean, sd) はまさにその歪みを取り除いている**。

    戻りは `{metric: (mean, sd)}`。有効サンプルが4件未満の指標はキーを持たない
    （`standardize_metric` が生値へフォールバックする）。
    """
    stats: dict[str, tuple[float, float]] = {}
    for metric in weights:
        if metric in RUNTIME_METRICS:
            continue
        vals = [float(v) for v in (getattr(r, metric, None) for r in records)
                if v is not None]
        s = fit_zscore_stats(vals)
        if s is not None:
            stats[metric] = s
    return stats


def standardize_metric(val: float, metric: str, stats: dict) -> float:
    """`fit_view_metric_stats` のパラメータで1値を Zスコアへ変換する（Issue #509）。

    stats に指標が無い（＝断面の有効サンプルが4件未満）ときは**生値をそのまま返す**。
    本番の断面は常に3,000社超なので実務上は起きず、小標本（テスト・極端に絞った業種）で
    意味の無い標準化を掛けないための退避。
    """
    s = stats.get(metric)
    if s is None:
        return float(val)
    return normalize_transform(float(val), s[0], s[1], "zscore")


# 1社の採点結果（`weighted_score` の戻り値）。
WeightedScore = namedtuple("WeightedScore", "score coverage detail")


def weighted_score(r: Any, weights: dict, view_stats: dict, *, min_coverage: float,
                   runtime: dict | None = None) -> WeightedScore:
    """1社の重み付き合成スコア（Issue #745）。

      score    = Σ(w_i × ẑ_i) / Σ|w_i|   （i は値が存在する指標のみ）
      coverage = Σ|w_i|（値が存在する指標） / Σ|w|（全指標）

    本番の買い推奨（`RecommendPlugin.execute`）・`/api/backtest`（`backtest.score_record`）・
    昇格ゲート（`scripts/preset_ic_gate.score_period`）が共有する**唯一の実体**。以前は3か所に
    書き写されていて、backtest は分母を（Σw·ẑ のまま＝欠けた指標が実質 0）、昇格ゲートは被覆率の
    除外を欠いていた＝指標が欠けた銘柄の順位が経路ごとに違った。書き写さずここを呼ぶこと。

    score は、重みの乗る値が1つも無いとき、または coverage < min_coverage のとき None。
    coverage と detail は採点できない行でも返す（画面の除外件数・表示用）。
    `min_coverage` に既定値を持たせないのは、書き忘れた呼び出し側が黙って別の規則で採点
    しないため（画面の既定は `DEFAULT_MIN_COVERAGE`）。

    ẑ_i は `standardize_metric(val, metric, view_stats)`。断面統計は1社では作れないので、呼び出し
    側が `fit_view_metric_stats` で作って渡す。`view_stats` に無い指標（算出側で標準化済みの
    RUNTIME_METRICS・有効4件未満の列）は生値のまま。

    runtime: `{metric: {edinet_code: 値}}`。RUNTIME_METRICS（`z_momentum` / `mu`）は VIEW 列に
    無く、算出側（`compute_momentum_z` / `compute_mu_z`）が期内標準化して渡す。渡されない指標は
    `getattr(r, metric)` で読む（昇格ゲートのパネルは z_momentum を列として持つ）。

    detail は**生値**のまま返す。画面は指標の実額を見せる場所で、スコアの合成単位とは役割が違う
    （sell_ranking も raw を返している）。
    """
    total_weight = sum(abs(w) for w in weights.values())
    weighted_sum = 0.0
    weight_present = 0.0
    detail = {}
    for metric, weight in weights.items():
        values = (runtime or {}).get(metric)
        val = values.get(r.edinet_code) if values is not None else getattr(r, metric, None)
        if val is not None:
            # 算出側で標準化済みの RUNTIME_METRICS は view_stats に入っておらず素通りする
            # （昇格ゲートはパネルの生の momentum を揃えるため、その統計を足して渡す）。
            weighted_sum += weight * standardize_metric(val, metric, view_stats)
            weight_present += abs(weight)
        detail[metric] = round(val, 4) if val is not None else None
    coverage = weight_present / total_weight if total_weight > 0 else 0.0
    if coverage < min_coverage or weight_present == 0:
        return WeightedScore(None, coverage, detail)
    return WeightedScore(weighted_sum / weight_present, coverage, detail)


def compute_momentum_z(db: Any, edinet_codes: list, as_of_date: str) -> dict:
    """12-1モメンタム（get_momentum_return）を候補集団横断でZスコア化する。

    z_momentum は financial_metrics VIEW の列ではなく実行時計算（sell_ranking の
    _resolve_metric と同じ方式）。モメンタムは週次で更新される価格由来データで、
    VIEW の年度別Zスコアとは cadence が異なるため。

    as_of_date 以前の StockPriceWeekly のみ参照するため、backtest の as-of 検証でも
    リークしない（get_momentum_return 自体も ref_date 以前でフィルタする二重の安全策）。
    有効サンプルが4件未満の場合は winsorize が機能しないため空 dict を返す
    （呼び出し側では他の欠損指標と同様 None 扱いになる）。

    ロードは as_of - _MOMENTUM_LOOKBACK_DAYS の下限付き＋_MOMENTUM_CODE_BATCH 社ずつの
    チャンクで行う（Issue #418）。下限は week_start（PK の第2列）へ掛けることで
    (edinet_code, week_start) 複合インデックスの範囲スキャンになる。trade_date は
    nullable かつ非インデックス列なので、上限側（リークガード）だけに使う。

    **転送するのは各社2行だけ**（各 cutoff 以下の最終バー・Issue #423 子3）。全期間を
    引いていた頃は約4,000社 × 約57週 ≈ 23万行を毎回転送し、本番実測で `/api/recommend`
    が 37.9秒＝**Render の 30秒リクエスト上限を超えていた**（z_momentum を外すと 3.65秒
    だったため犯人はここと特定）。`get_momentum_return` は「cutoff 以下の最終バー」しか
    見ないので、行を絞っても結果は変わらない（両脚が同一バーなら None を返す #430 の
    ガードもそのまま効く）。Supabase の Egress 節約にもなる。
    """
    if not edinet_codes:
        return {}
    from datetime import date as _date, timedelta as _td
    from sqlalchemy import func as _sqla_func
    from database import StockPriceWeekly, iso_week_start
    from .utils import get_momentum_return, momentum_cutoffs

    week_from = iso_week_start(
        (_date.fromisoformat(as_of_date) - _td(days=_MOMENTUM_LOOKBACK_DAYS)).isoformat())
    short_cutoff, long_cutoff = momentum_cutoffs(as_of_date)
    codes = list(edinet_codes)
    price_rows_by_ec = defaultdict(list)

    def _latest_before(chunk: list, cutoff: str) -> list:
        """chunk 各社について trade_date <= cutoff の最終バー1本を返す。"""
        rn = _sqla_func.row_number().over(
            partition_by=StockPriceWeekly.edinet_code,
            order_by=StockPriceWeekly.trade_date.desc(),
        ).label("rn")
        sub = (
            db.query(StockPriceWeekly.edinet_code, StockPriceWeekly.trade_date,
                     StockPriceWeekly.close_last, rn)
              .filter(StockPriceWeekly.edinet_code.in_(chunk),
                      StockPriceWeekly.week_start >= week_from,
                      StockPriceWeekly.trade_date <= cutoff,
                      StockPriceWeekly.close_last.isnot(None),
                      StockPriceWeekly.close_last > 0)
              .subquery()
        )
        return db.query(sub.c.edinet_code, sub.c.trade_date, sub.c.close_last) \
                 .filter(sub.c.rn == 1).all()

    for i in range(0, len(codes), _MOMENTUM_CODE_BATCH):
        chunk = codes[i:i + _MOMENTUM_CODE_BATCH]
        seen = set()
        # long → short の順に積む（get_momentum_return は昇順を前提にしないが、
        # 同一バーが両脚に解決されるケースを重複させないため集合で弾く）
        for cutoff in (long_cutoff, short_cutoff):
            for ec, td, cl in _latest_before(chunk, cutoff):
                if (ec, td) in seen:
                    continue
                seen.add((ec, td))
                price_rows_by_ec[ec].append(_MomentumPX(td, cl))

    raw = {}
    for ec, price_rows in price_rows_by_ec.items():
        m = get_momentum_return(price_rows, as_of_date)
        if m is not None:
            raw[ec] = m

    stats = fit_zscore_stats(list(raw.values()))
    if stats is None:
        return {}
    mean_, sd = stats
    return {ec: normalize_transform(v, mean_, sd, "zscore") for ec, v in raw.items()}


def load_producer_mu(db: Any, mu_source: str) -> dict:
    """mu_source の producer から {edinet_code: μ̂} を読む（未実行・失敗なら空 dict）。

    sell_ranking.execute の μ 読み出しと同じ契約（ADR-0004）: producer は
    `read_producer_scores(db, macro_snapshot) -> {edinet_code: {mu, r_macro, r1_prime}}`
    を返す。買い側が使うのは mu のみ（r_macro は売り側の −Rᴹ 観点専用、r1_prime は
    売り側 R3 足切り専用）。

    macro_snapshot は共有 macro_beta の selected_factors 分だけを当日値で渡す
    （M-1 の μ̂ 再構成に必要・他モデルは無視する）。producer 未実行・DB 未 migration・
    マクロ欠測はいずれも graceful-degrade（空 dict → μ̂ 抜きでスコアリング継続）。
    """
    from plugins import get_plugin as _get_plugin

    producer = _get_plugin(mu_source)
    if producer is None or not producer.produced_output(db):
        return {}
    try:
        from .utils import current_macro_snapshot
        scores = producer.read_producer_scores(db, current_macro_snapshot(db))
    except Exception:
        return {}
    return {ec: float(ps["mu"]) for ec, ps in (scores or {}).items()
            if ps.get("mu") is not None}


def compute_mu_z(db: Any, mu_source: str, edinet_codes: list) -> dict:
    """producer μ̂ を候補集団横断でZスコア化する（Issue #423 子4）。

    μ̂ は週次リターンの期待値[小数]で、他指標（z_*）とスケールが2桁違う。加重和
    Σ(w·z)/Σ|w| は指標が同一スケールであることを前提にしているため、compute_momentum_z
    と同じ winsorize(p1-p99)→Zスコアで揃えてから重みを掛ける。

    標準化の母集団は**フィルタ適用後の候補集団**（compute_momentum_z と同一基準）。
    業種・時価総額で絞ったときは絞った集団内での相対順位になる＝同一画面内の他指標と
    基準が揃う。売り側（sell_ranking）は保有銘柄がユニバースの一部でしかないため
    ユニバース（tradable）にいる社の μ̂ を母集団に取っており、そちらとは基準が異なる
    （意図的）。どちらも廃止・価格停止の社の μ̂ は基準に入らない（#605・#780）。

    有効サンプルが4件未満なら空 dict（winsorize が機能しない・compute_momentum_z と同じ）。
    """
    if not mu_source or not edinet_codes:
        return {}

    raw_all = load_producer_mu(db, mu_source)
    if not raw_all:
        return {}
    wanted = set(edinet_codes)
    raw = {ec: v for ec, v in raw_all.items() if ec in wanted}

    stats = fit_zscore_stats(list(raw.values()))
    if stats is None:
        return {}
    mean_, sd = stats
    return {ec: normalize_transform(v, mean_, sd, "zscore") for ec, v in raw.items()}


CandidateScores = namedtuple("CandidateScores", "scored skipped_low_coverage mu_z mu_asof")


def score_candidates(db: Any, weights: dict, *, min_coverage: float, year=None, industry=None,
                     min_market_cap=None, mu_source=None, include_pro_market: bool = False) -> CandidateScores:
    """買い推奨の候補を集めて**全社を採点**する（`RecommendPlugin.execute` と露出τの道具 #1006 が共有）。

    `scored` は `(score, coverage, row, detail)` を点数の高い順に並べたもの（上位 N に切らない）。
    候補の条件（各社の最新年度・`tradable_filters`・年度／業種／時価総額の絞り込み）と採点
    （`weighted_score`）は画面と同じ1か所にある——道具の側で書き写すと、採点だけが黙ってずれる。
    """
    # Zスコア・gap_ratio・派生指標は financial_metrics VIEW が都度算出/合成する。
    # z_momentum のみ VIEW 外の実行時計算（compute_momentum_z）。
    from database import FinancialMetric, latest_year_subq, tradable_filters
    from datetime import date

    subq = latest_year_subq(db, FinancialMetric)
    # SELECT は SELECT_COLS だけ（Issue #441）。is_active は WHERE でしか使わないので
    # 転送しない。戻りは ORM インスタンスではなく Row タプル＝絞っていない列を後から
    # 読むことが構造的に起きない。
    query = (db.query(*[getattr(FinancialMetric, c) for c in SELECT_COLS])
               .join(subq, (FinancialMetric.edinet_code == subq.c.edinet_code) &
                           (FinancialMetric.year == subq.c.max_year)
                           & (FinancialMetric.period_end == subq.c.max_period_end))
               # 買えない銘柄は対象外＝上場廃止（#315）と、価格が止まって12週の廃止
               # 待ち行列に居る社（#605）。条件は tradable_filters が唯一の源で、
               # gap_analysis / net_cash_analysis / sell_ranking と共有する。
               .filter(*tradable_filters(db, include_pro_market=include_pro_market)))
    if year:
        query = query.filter(FinancialMetric.year == int(year))
    if industry:
        query = query.filter(FinancialMetric.industry == industry)
    if min_market_cap is not None:
        query = query.filter(FinancialMetric.market_cap >= float(min_market_cap))

    records = query.all()

    candidate_codes = [r.edinet_code for r in records if r.edinet_code]

    momentum_z = {}
    if "z_momentum" in weights:
        momentum_z = compute_momentum_z(db, candidate_codes, date.today().isoformat())

    # μ̂（producer スコア）。mu へ重みが無ければ producer を読まない＝既定経路のコストは 0。
    mu_z = {}
    mu_asof = None
    if weights.get("mu") and mu_source:
        mu_z = compute_mu_z(db, mu_source, candidate_codes)
        if mu_z:
            # μ̂ の as-of（銘柄ごとの最終週次バー基準・#417）。UI の鮮度表示と /api/morning が読む。
            try:
                from database import get_producer_asof
                mu_asof = get_producer_asof(db, mu_source)
            except Exception:
                mu_asof = None

    # VIEW 由来指標を断面内で winsorize→標準化する（Issue #509）。これを通さないと
    # 「重み 1.0」の実効的な影響力が列間で最大 73倍違う（詳細は fit_view_metric_stats）。
    view_stats = fit_view_metric_stats(records, weights)

    # 採点は `weighted_score`（/api/backtest・昇格ゲートと共有する唯一の実体・#745）。
    runtime = {"z_momentum": momentum_z, "mu": mu_z}
    scored = []
    skipped_low_coverage = 0
    for r in records:
        ws = weighted_score(r, weights, view_stats, runtime=runtime,
                            min_coverage=min_coverage)
        if ws.score is None:
            if ws.coverage < min_coverage:
                skipped_low_coverage += 1
            continue
        scored.append((ws.score, ws.coverage, r, ws.detail))
    scored.sort(key=lambda x: x[0], reverse=True)
    return CandidateScores(scored, skipped_low_coverage, mu_z, mu_asof)


class RecommendPlugin(AnalysisPlugin):
    name = "recommend"
    label = "おすすめ銘柄"
    description = "Zスコア指標を重み付けスコアリングしてランキング表示します"
    depends_on = []
    category = "銘柄を探す"
    ui_order = 310

    def params_schema(self) -> dict:
        return {
            "preset": {
                "type": "select",
                "label": "プリセット",
                "options": [{"value": k, "label": k} for k in PRESETS]
                           + [{"value": STATISTICAL_PRESET_NAME, "label": STATISTICAL_PRESET_NAME}],
                "default": "バランス型",
                "description": "カスタムウェイトを使う場合は「カスタム」を選択",
            },
            "weights": {
                "type": "weights",
                "label": "カスタムウェイト",
                "metrics": METRICS,
                "default": None,
                "optional": True,   # 未指定なら execute が preset の重みにフォールバック
                "description": "各指標の重要度（-2〜3）。z_de_ratioは負ウェイト推奨。muはmu_source必須",
            },
            "mu_source": {
                "type": "select",
                "label": "μ̂（期待リターン）の出所",
                "options": MU_SOURCE_OPTIONS,
                "default": None,           # 既定は μ̂ 不使用（既存プリセットは mu 重み 0）
                "optional": True,
                "description": "指標ウェイトの mu に重みを付けたときだけ使う推奨モデル。"
                               "未指定のまま mu へ重みを付けると reject（黙って無視しない）。",
            },
            "top_n": {
                "type": "slider",
                "dtype": "int",
                "label": "表示件数",
                "min": 10, "max": 100, "step": 10,
                "default": 30,
            },
            "min_coverage": {
                "type": "slider",
                "dtype": "float",
                "label": "必須指標カバレッジ（0-1）",
                "min": 0.0, "max": 1.0, "step": 0.1,
                "default": DEFAULT_MIN_COVERAGE,
                "description": "重み付き指標のうち、値が揃っている比率の下限。1.0=全指標必須。",
            },
            "year": {
                "type": "number",
                "dtype": "int",
                "label": "対象年度（空=最新）",
                "default": None,
                "optional": True,
            },
            "industry": {
                "type": "text",
                "label": "業種フィルタ（空=全業種）",
                "default": None,
                "optional": True,
            },
            "min_market_cap": {
                "type": "number",
                "dtype": "float",
                "label": "最低時価総額（百万円）",
                "default": None,
                "optional": True,
            },
            "include_pro_market": {
                "type": "checkbox",
                "label": "TOKYO PRO Market を含める",
                "default": False,
                "optional": True,
                "description": "一般の個人投資家は買い注文を出せない市場。オンでも売買が成立していない社は出ない",
            },
        }

    def execute(self, params: dict, db: Any) -> dict:
        """重み付き指標スコアでランキング。

        スコア計算: weighted mean を用いる（式の実体は `weighted_score`・#745）。
          score = Σ(w_i × ẑ_i) / Σ|w_i|   (i は値が存在する指標のみ)
        これにより指標カバレッジが異なる銘柄を公平に比較できる。
        min_coverage は重み付き指標のうち値が存在する比率（重み総和ベース）の下限。

        ẑ_i は**この断面で winsorize→標準化し直した値**（Issue #509・fit_view_metric_stats）。
        VIEW の `z_*` をそのまま線形結合していた頃は、外れ値1社が `STDDEV_SAMP` を支配する
        列とそうでない列が混在し、同じ重み 1.0 の実効的な影響力が最大 73倍違っていた。
        `z_momentum` / `mu` は算出側（compute_momentum_z / compute_mu_z）で期内標準化済み。

        results[].detail は生値のまま返す＝画面の表示値とスコアの合成単位は別物。
        """
        # Zスコア・gap_ratio・派生指標は financial_metrics VIEW が都度算出/合成する。
        # z_momentum のみ VIEW 外の実行時計算（compute_momentum_z）。
        from database import (annual_month_pairs, annual_period_months, price_asof_by_code,
                              price_freshness)
        from serializers import display_growth

        # params はパラメータ契約に従い coerce 済み。weights 未指定時は preset の重みへ。
        preset       = params["preset"]
        weights      = params["weights"] or resolve_weights(db, preset)
        top_n        = params["top_n"]
        min_coverage = params["min_coverage"]
        year         = params["year"]
        industry     = params["industry"]
        min_market_cap = params["min_market_cap"]
        mu_source    = params["mu_source"]

        # μ̂ を使う意思表示（mu 重み≠0）があるのに出所未指定なら reject（Issue #423 子4）。
        # 黙って None 扱いにすると「重みを付けたのに効いていない」状態が画面から見分けられず、
        # カバレッジだけが静かに下がる（設計制約の fail fast と同じ思想）。
        if weights.get("mu") and not mu_source:
            raise ValueError(
                "'mu'（μ̂）に重みを付けるときは mu_source を指定してください"
                "（指定可能: " + ", ".join(o["value"] for o in MU_SOURCE_OPTIONS if o["value"]) + "）")

        # UI表示用: 動的プリセット（統計的最適化）が算出済みならPRESETSへマージして返す
        # （フロントエンドのプリセット切替は presets[name] を直接参照するため無改修で動く）。
        all_presets = get_all_presets(db)

        # 重み総和（絶対値ベース）。0 なら採点できる指標が無いので DB を引かずに空で返す
        total_weight = sum(abs(w) for w in weights.values())
        if total_weight == 0:
            return {"count": 0, "total_candidates": 0, "presets": all_presets,
                    "metrics": METRICS, "results": [],
                    "mu_source": mu_source, "mu_available": False, "mu_asof": None}

        cand = score_candidates(db, weights, min_coverage=min_coverage, year=year,
                                industry=industry, min_market_cap=min_market_cap,
                                mu_source=mu_source,
                                include_pro_market=params["include_pro_market"])
        scored, skipped_low_coverage = cand.scored, cand.skipped_low_coverage
        mu_z, mu_asof = cand.mu_z, cand.mu_asof

        # 株価 as-of（Issue #416）。z_momentum も PER/PBR も株価由来なので、株価が
        # 止まっていればスコア全体が静かに古くなる。行ごとの齢を返して UI で見せる。
        # 母集団の分位・鮮度レベルは DB 側集約だけで出し（全銘柄の MAX を転送しない）、
        # 行ごとの as-of は画面に出る上位 top_n 社だけ引く（Issue #441）。
        price = price_freshness(db)

        top = scored[:top_n]
        asof_by_code = price_asof_by_code(
            db, [r.edinet_code for _, _, r, _ in top if r.edinet_code])
        # 12 か月でない決算の売上成長率は年換算して見せる（#1520）。点数には使わない列なので順位は変わらない。
        month_pairs = annual_month_pairs(annual_period_months(
            db, [r.edinet_code for _, _, r, _ in top if r.edinet_code])) if top else {}

        results = []
        for rank, (score, coverage, r, detail) in enumerate(top, 1):
            growth, growth_note = display_growth(
                r.rev_growth, *month_pairs.get((r.edinet_code, r.period_end), (None, None)))
            results.append({
                "rank":         rank,
                "price_asof":   asof_by_code.get(r.edinet_code),
                "edinet_code":  r.edinet_code,
                "sec_code":     r.sec_code,
                "company_name": r.company_name,
                "industry":     r.industry,
                "year":         r.year,
                "score":        round(score, 4),
                "coverage":     round(coverage, 2),
                "market_cap":   r.market_cap,
                "per":          r.per,
                "pbr":          r.pbr,
                "roe":          r.roe,
                "op_margin":    r.op_margin,
                "rev_growth":   r.rev_growth,
                "rev_growth_display": growth,
                "rev_growth_note":    growth_note,
                "gap_ratio":    r.gap_ratio,
                "detail":       detail,
            })

        # TOPIX 移行措置・新規採用の事実の注記（#1013）。並べ終えた後に付けるだけで順位は変えない。
        # 比率の分母は採点できた候補全体。
        from index_event_notes import annotate
        notes, index_events = annotate(
            db, [row["edinet_code"] for row in results],
            [r.edinet_code for _, _, r, _ in scored], what="上位")
        for row in results:
            row["index_event"] = notes.get(row["edinet_code"])

        return {
            "count":            len(results),
            "total_candidates": len(scored),
            "skipped_low_coverage": skipped_low_coverage,
            "min_coverage":     min_coverage,
            "presets":          all_presets,
            "metrics":          METRICS,
            "price_freshness":  price,       # as-of 分位・鮮度レベル（Issue #416）
            # μ̂ の結線状態（Issue #423 子4）。mu_available=False は「重みを付けたが producer
            # 未実行 or 候補集団に4件未満」＝ graceful-degrade したことを画面へ明示するための旗。
            "mu_source":        mu_source,
            "mu_available":     bool(mu_z),
            "mu_asof":          mu_asof,
            "results":          results,
            # 台帳の有無・表示した社のうちの件数・母集団での比率・表の上の 1 行・バナー（#1013）
            "index_events":     index_events,
        }


plugin = RecommendPlugin()
