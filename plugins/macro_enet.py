"""
M-6 マクロ×財務 正則化線形（ElasticNet）推奨プラグイン（Issue #372 / ADR-0021）

M-2（macro_gbdt・XGBoost）の**線形兄弟**。Issue #372 の候補メニューで実測した結果、
当時（2026-07-26・ADR-0021）の本番パネル（57,955 サンプル・43ヶ月・71 特徴量・honest OOF・embargo=12。
その後の学習窓の延伸と先読みの是正より前で、現行の規模・性能ではない）で

    OOF rank-IC  M-6 ElasticNet 0.1713  >  M-2 XGBoost 0.1419
    差 +0.0294（定常ブートストラップ 95%CI [+0.0116, +0.0469]・p=0.002・ADR-0018）

と **M-2 を有意に上回った**（8 候補中で唯一、多重比較補正 α/8=0.00625 を通過）。ADR-0021 の
昇格ゲートを満たしたため正式兄弟へ昇格した。低 S/N な日本株リターン予測では、木の非線形性より
**グループ共線性に対する縮小推定**（金利カーブ us5y/10y/30y・信用スプレッド・株価指数・
コモディティが各々ブロックを成す）のほうが効く、というのが本モデルが示した知見である。

**マクロ特徴量の寄与は別に実測した**（#809・ADR-0050 の 2026-10-06・その2 追記）。上の比較は
マクロ込みの構成どうしなので、同一母集団の共通 (ym,ec) 域でマクロの有無だけを比べたところ、
外すと rank-IC −0.0383・売り側 spread −0.0209 で**どちらも有意に悪化**した（`use_macro=True` は
据え置き）。交互作用を持たないのでマクロの寄与は同じ月の全社で同じ値で、月内の順位を直接は
動かさない——効くのは時点の水準を吸収して財務係数の推定を助ける間接経路と読める（見立て）。

設計:
  - **候補実装をそのまま使う**: CV の fit_predict は `model_candidates.make_elasticnet_fit_predict`
    を呼ぶ。ADR-0021 の実測値と本プラグインの OOF が**同一コードパス**であることを保証する
    （数字だけドキュメントに残って実装が乖離するのを防ぐ）。
  - **同一スナップショット・同一 fold**: `build_snapshots(build_interactions=False, macro_nan_ok=True)`
    と `walk_forward_cv_monthly(min_train_months=6, step_months=3, embargo_months=12)` は M-2 と同値。
    `model_comparison` で M-2 と apples-to-apples に並ぶ。
  - **解釈性**: 最終モデルの符号付き係数を `feature_coefs`（M-2 の mean|SHAP| と同じスロット）へ
    載せる。ElasticNet は L1 成分でゼロ係数を作るため「使われた特徴量」がそのまま読める。
  - **マクロ fold 内 PCA は載せない**: ADR-0021 の改善案④（マクロ 46 列を fold 内 PCA で圧縮）は
    同じ bake-off で実測したが、5 主成分で分散の 90.9% を説明しても rank-IC は 0.1713→0.1714 と
    不変、ターンオーバー・ブレークイーブンも横ばいで、木モデルではむしろ悪化した（LightGBM
    0.1474→0.1379）。**昇格ゲートを通らなかったため本プラグインには入れない**（ラッパー
    `model_candidates.wrap_macro_pca` は探索枠に残す）。
  - **producer あり（Issue #396）**: 予測は M-1/M-2 と同じ 52 週先対数リターン単位のため、
    `macro_enet_scores`（M-2 の `macro_gbdt_scores` と同型・r1_prime 付き）へ全置換永続化し、
    `sell_ranking` の `mu_source="macro_enet"` へ供給する。#372 の昇格時は DDL を避けて
    切り出していた残タスク。既定 `mu_source` は M-2 のまま（切替は要バックテスト事後検証）。
    順位スコアで水準を持たない M-5 とは異なり、M-6 は水準を持つため統合できる。
  - **規模の中立化（#957・#995）**: 予測から断面ごとに log(時価総額) の線形の効果を除く後処理
    （`_SIZE_NEUTRAL`）。CV の OOF と現断面の μ̂ の両方に掛け、社ごとの補正量を内訳の行に出す。
    採否の根拠は `_SIZE_NEUTRAL` のコメントと ADR-0050 の 2026-10-18 の追記。
  - **売り専用の候補 S2 の相乗り（#1202）**: 最終学習と同じ学習行・現断面・規模の中立化で、当てる答えを
    52 週先リターンの下側 20% 点に替えた分位回帰（`model_candidates.make_quantile_enet_fit_predict`・#1158 で
    採用）も 1 回解き、`sell_quantile_scores` へ全置換で保存する。M-6 と同じパネルであることを構造で保つため
    に別プラグインにしない。S2 の失敗は M-6 を止めない（応答と夜間の診断値の `sell_quantile.error` に残す）。
    夜間バッチは応答と表を点検し、失敗を非ゼロ終了の理由にする（`nightly_scores.SIDE_OUTPUT_CHECKS`・#1237）。
    売りの並びの既定のキーはこの表（`sell_ranking.SELL_KEY_SOURCE`・ADR-0076）。S2 が失敗した回は売りの並びが M-6 の μ̂ へ倒れる。
"""
import logging
import math
import statistics
import time
from typing import Any

import numpy as np

from . import progress
from .base import AnalysisPlugin
from .model_candidates import (
    _EN_INNER_CV_BY_MONTH,
    _EN_INNER_SCORE_DEFAULT,
    fit_elasticnet,
    make_diag,
    make_elasticnet_fit_predict,
    make_quantile_enet_fit_predict,
    summarize_diag,
)
from .macro_snapshots import (
    FIN_BASE_OPTIONS,
    M2_M6_DEFAULT_FIN_FEATURES,
    LABEL_HORIZON_MONTHS,
    MACRO_FEATURE_OPTIONS,
    PRICE_FEATURE_OPTIONS,
    _realized_vol,
    apply_fin_fill,
    build_oof_meta,
    build_snapshots,
    conformal_bucket_halfwidths,
    conformal_halfwidth_for,
    get_producer_scores,
    load_data,
    load_market_caps,
    log_market_cap_by_ym,
    log_market_caps_current,
    neutralize_size,
    neutralize_size_by_ym,
    oof_backtest,
    to_date_str,
    tradable_results,
    tradable_snapshot_asof,
    preload_macro,
    value_sources_for,
)
from .macro_risk_return import MacroRiskReturnPlugin as _M1
from .utils import fit_feature_columns, normalize, transform_feature_row, walk_forward_cv_monthly, winsorize

# CV と最終学習で共有する ElasticNet の探索設定（ADR-0021 の実測と同一値）。
# 実体は候補実装（`model_candidates`）の定数を**再エクスポート**する（Issue #452）。以前は
# 同じ値をこちらでも宣言しており、片方だけ書き換えると CV（候補実装）と最終学習
# （`_fit_final_and_score`）・M-4（`macro_ensemble` が本モジュールを参照）で設定が割れた。
from .model_candidates import _EN_CV_SPLITS as _CV_SPLITS
from .model_candidates import _EN_L1_RATIOS as _L1_RATIOS
from .model_candidates import _EN_MAX_ITER as _MAX_ITER
from .model_candidates import _EN_N_ALPHAS as _N_ALPHAS

logger = logging.getLogger(__name__)

# α・l1_ratio を選ぶ内側 CV の区切り方（#971・`model_candidates.elasticnet_inner_cv`）。**CV と最終モデルの
# 両方へこの1つを渡す**（片方だけ切り替えると、検証した区切り方と本番の μ̂ の区切り方が割れる）。
# 既定は月の塊で区切ったうえで、学習の最後の月と検証の最初の月の間を `LABEL_HORIZON_MONTHS` か月を上限に
# 空ける `months_purged`（#968）。目的変数は 52 週先リターンで、隣り合う月のラベル期間がほぼ丸ごと重なる
# ので、空けないと検証誤差が楽観的になる。その前の `months`（#964）は行で区切る `rows` の「区切りが月の途中に
# 落ち、月内の社の順だけで最終モデルの α が 165 倍動く」を直したもので、`months_purged` もこの性質を保つ。
# どちらも 2026-10-17 の `momentum_gate`（`--inner-cv` → `--inner-cv-purge`・共通域・18 期間）で、測る前に
# 固定した規則（rank-IC か short_side_spread の差の 95%CI が丸ごと 0 より下なら採らない）に当たらなかった
# ので切り替えた。M-4（退役済み）の M-6 のレグはこの値と `_SIZE_NEUTRAL` を読む（#1058・計測の道具が本番の M-6 を
# 測るため）。候補メニューは関数の既定（`rows`）のままで、ここに追随しない。
# `momentum_gate` の分母と M-6 の既定の条件はこの値から取る（ゲートの「本番の構成」を書き写さない）。
_INNER_CV = "months_purged"

# α・l1_ratio を内側 CV で選ぶ基準（#1116・`model_candidates.fit_elasticnet`）。`_INNER_CV` と同じく **CV と最終モデルの
# 両方へこの1つを渡す**。既定は二乗誤差（`ElasticNetCV`）。評価と探索の基準は rank-IC なので、内側を rank-IC で選ぶ版
# （`rank_ic`）を `momentum_gate --inner-cv-score` で比べる（ADR-0070 決定 7）。判定の規則は測る前に
# `docs/prereg/m6-inner-score.md` へ凍結した。切り替えるかは親 #1112 でその結果を読んでから決める（ここは測る前の値）。
# `momentum_gate` の分母はこの値から取る（ゲートの「本番の構成」を書き写さない）。
_INNER_SCORE = _EN_INNER_SCORE_DEFAULT

# 予測の後処理として、断面ごとに log(時価総額) の線形の効果を除く（#957・#995）。`μ̂' = μ̂ − b·(x − x̄)`
# （`macro_snapshots.neutralize_size`・x のある社の平均は保つ・時価総額の無い社は補正しない）。M-6 は大型株を
# 実際より低く置いていた（規模の最大の十分位の bias −0.069）。2026-10-18 の `momentum_gate --size-neutral`
# （#983 の後の本番パネル・3,338 社・共通域 19 期間）で、測る前に固定した3条件（rank-IC の差が補正後 α 0.0125 で
# 有意に正・short_side_spread の差の 95%CI が丸ごと負でない・規模の十分位の |d9−d0| が縮む）をすべて満たした
# （rank-IC +0.0041・p=0.001・|d9−d0| 0.047 → 0.011）。M-2 は rank-IC の差が有意でなく入れない（ADR-0050 の同日の追記）。
# **CV の OOF（評価・r3・conformal）と現断面の μ̂ の両方に掛ける**（片方だけだと、評価した予測と画面・永続化の
# μ̂ が割れる）。`momentum_gate` は M-6 を測る軸でこの値を読み、本番と同じ後処理を当てる（書き写さない）。
_SIZE_NEUTRAL = True


def _final_training_rows(samples_by_ym: dict, inner_cv: str) -> tuple[list, list[int] | None]:
    """最終モデルの学習行と各月の行数を返す（#971）。

    `rows` は修正前と同じ辞書の順の連結で、行数は返さない（None）。`months`・`months_purged`（#979）は月を
    昇順に並べて連結し、各月の行数を返す——月で区切る内側 CV は行が月の昇順に並んでいる前提で、辞書の順は
    それを保証しない（walk-forward 側は `sorted()` で並べ直している・M-5 の最終モデルも同じ）。
    """
    if inner_cv == "rows":
        return [s for ym_s in samples_by_ym.values() for s in ym_s], None
    rows: list = []
    groups: list[int] = []
    for ym in sorted(samples_by_ym):
        seg = samples_by_ym[ym]
        if not seg:
            continue
        rows.extend(seg)
        groups.append(len(seg))
    return rows, groups


class MacroEnetPlugin(AnalysisPlugin):
    name = "macro_enet"
    label = "正則化線形（M-6）"
    description = (
        "M-2 と同一データ・同一 fold で、L1+L2 正則化した線形モデル（ElasticNet）を学習します。"
        "金利カーブや信用スプレッドのようなグループ共線性に強く、符号付き係数がそのまま読めます。"
        "2026-07 の本番パネルの honest OOF rank-IC で M-2（XGBoost）を有意に上回った兄弟です。"  # ADR-0021
        "【注意】株価週次履歴とマクロデータ5年分の蓄積が必要です。"
    )
    depends_on: list[str] = []
    heavy: bool = True
    # 売りランキング既定の μ̂（mu_source）と、売り専用の候補 S2 の予測（#1202・既定の並びでは読まない）
    writes = ("macro_enet_scores", "sell_quantile_scores")
    writes_impact = ("売り候補ランキングの μ̂（期待リターン）と、μ̂ を使うおすすめ銘柄。朝の推奨の μ̂ の鮮度表示も動きます。"
                     "売り専用の候補 S2 の予測（今の売りの並びでは使っていません）も置き換わります。"
                     "次の夜間バッチまでこの設定の値に置き換わります")
    category = "将来リターンを予測"     # 本番（routers/analysis.PRODUCTION_MODELS）はここ
    ui_order = 110                       # サイドバーの先頭＝/analysis の既定タブ

    def params_schema(self) -> dict:
        return {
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
                "description": "週次実現ボラ・出来高z・52週高値乖離・4週リバーサル（M-2/M-3 と共有）。既定 OFF。",
                "options": PRICE_FEATURE_OPTIONS,
                "default": [],
            },
            "min_coverage": {
                "type": "slider",
                "dtype": "float",
                "label": "特徴量充足率下限",
                "description": (
                    "サンプル採用に必要な非欠損特徴量の最低割合。マクロ欠損は学習 fold 内の"
                    "列平均で補完する（線形モデルは NaN をネイティブ処理できないため）。"
                    "財務特徴量が欠損した行は除外する（無配の配当利回り・R&D の無い社の R&D 集約度は"
                    " 0 で埋めてから判定・M-2 と同じ）。"
                ),
                "default": 0.5,
                "min": 0.1,
                "max": 1.0,
                "step": 0.05,
            },
            "l1_ratio": {
                "type": "select",
                "label": "L1 比率の探索範囲",
                "description": (
                    "0 に近いほど Ridge 寄り（共線性グループで係数を分け合う）、1 に近いほど Lasso 寄り"
                    "（スパース）。既定は 0.1/0.5/0.9 を学習 fold 内 CV で自動選択。"
                ),
                "options": [
                    {"value": "auto",  "label": "自動選択（0.1 / 0.5 / 0.9・既定）"},
                    {"value": "ridge", "label": "Ridge 寄り固定（0.1）"},
                    {"value": "even",  "label": "均等固定（0.5）"},
                    {"value": "lasso", "label": "Lasso 寄り固定（0.9）"},
                ],
                "default": "auto",
            },
            # ── ここから下は表示だけのパラメータ（サーバーは受け取って返すだけ・M-2 と同じ）──
            # 画面は全社の μ̂ とリスク軸を持ち、λ・横軸・R3 ゲート・件数の変更を再実行なしで
            # 描き直す（#807）。
            "lambda_risk": {
                "type": "slider",
                "dtype": "float",
                "label": "リスク回避度 λ",
                "description": (
                    "U = μ − λ × R で表を並べ替えます。既定 0＝μ̂ の順（OOF で検証済みの並び）。"
                    "λ=0.1/0.3/1.0 で測った結果、R2 では μ̂ の順と有意差なし、R_macro では"  # #808
                    "λ を上げるほど悪化し λ=1.0 で売り側が有意に劣後しました（λ>1.0 は未測定）。"
                    "M-6 の μ̂ は銘柄間のばらつきがリスク軸より小さいため、λ を上げると表はほぼ"
                    "「低リスク銘柄の並び」になります。"
                ),
                "default": 0.0,
                "min": 0.0,
                "max": 5.0,
                "step": 0.1,
            },
            "risk_axis": {
                "type": "select",
                "label": "横軸リスク",
                "description": "R2=実現ボラ（既定）/ R_macro=マクロ起因リスク（macro_beta の蓄積が必要）。",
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
                "description": "CV-RMSE がこの値を超える銘柄を表と図から除外（0=ゲートなし）。",
                "default": 0.0,
                "min": 0.0,
                "max": 0.5,
                "step": 0.01,
            },
            "top_n": {
                "type": "number",
                "dtype": "int",
                "label": "上位表示件数",
                "default": 30,
                "min": 5,
                "max": 200,
            },
        }

    # ── producer（M-2 と同一契約・Issue #396）────────────────────────────────
    def produced_output(self, db: Any) -> bool:
        """M-6 producer μ̂（macro_enet_scores）を DB に永続化済みか（sell_ranking の graceful 判定用）。

        M-6 を一度ローカル実行すると execute() が μ̂ を永続化する。未実行なら False を返し、
        consumer（sell_ranking, mu_source=macro_enet）は graceful-degrade する（ADR-0004）。"""
        try:
            from database import get_macro_enet_scores
            return bool(get_macro_enet_scores(db))
        except Exception:
            return False

    def read_producer_scores(self, db: Any, macro_snapshot: dict | None = None) -> dict:
        """M-1/M-2 と同一形 {edinet_code: {mu, r_macro, r1_prime}} を返す（sell_ranking 共用）。

        mu / r1_prime は永続化済み macro_enet_scores、r_macro は共有 macro_beta producer
        からマージ。r1_prime はコンフォーマル区間半幅（ADR-0020）＝ sell_ranking の R3 足切り
        ゲートが読む確実性軸。未蓄積・旧スナップショットでは None（ゲート素通り）。"""
        from database import get_macro_enet_producer
        prods = get_macro_enet_producer(db)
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

    def tuning_search_space(self) -> tuple:
        """探索軸は構造パラメータのみ（α・l1_ratio は学習 fold 内 CV が自動決定するため対象外）。"""
        from .tuning import SearchDim

        return {}, [
            SearchDim("use_momentum", [True, False]),
            SearchDim("momentum_window", [3, 6, 12, 18, 24],
                      only_if=lambda c: c.get("use_momentum") is True),
        ]

    @staticmethod
    def _l1_ratios(param: str) -> tuple:
        return {"auto": _L1_RATIOS, "ridge": (0.1,), "even": (0.5,), "lasso": (0.9,)}[param]

    def execute(self, params: dict, db: Any) -> dict:
        fin_features = params["fin_features"]
        use_macro = params["use_macro"]
        macro_names = list(params["macro_features"]) if use_macro else []
        use_momentum = params["use_momentum"]
        mom_window = params["momentum_window"]
        price_features = list(params.get("price_features") or [])
        min_coverage = params["min_coverage"]
        l1_ratios = self._l1_ratios(params["l1_ratio"])
        top_n = params["top_n"]

        if not fin_features:
            raise ValueError("財務特徴量を1つ以上選択してください。")

        # ── データロード・スナップショット構築（M-2 と同一契約）────────────────
        # 週次 volume_sum は px_volz 専用（既定 OFF）。選ばれていなければ列ごと引かない
        # ＝夜間バッチの Egress −12.1MB/回（Issue #446）。
        prices_by_co, fin_by_co, companies = load_data(
            db, with_volume="px_volz" in price_features)
        if not prices_by_co:
            raise ValueError("株価週次履歴がありません。先に収集を実行してください。")
        # 「無い」と確かめた空欄（無配・R&D の無い社）を 0 で埋める（#983・M-2 と同じ値を共有）
        fin_by_co, fin_filled = apply_fin_fill(db, fin_by_co)
        # 割安の 4 列は各月末の株価で計算する（#1420・M-2 と同じ値を共有）
        value_sources = value_sources_for(db)
        macro_cache = preload_macro(db, prices_by_co, macro_names) if macro_names else {}
        # 規模の中立化（#995）の時価総額。CPU 計算の前に読む
        market_caps = load_market_caps(db) if _SIZE_NEUTRAL else {}

        samples_by_ym, sample_meta_by_ym, current_snaps, all_feat_names, stock_ids_by_ym = build_snapshots(
            prices_by_co, fin_by_co, companies, macro_cache,
            fin_features, macro_names, use_momentum, mom_window, min_coverage,
            build_interactions=False,
            macro_nan_ok=True,
            price_features=price_features,
            return_stock_ids=True,
            value_sources=value_sources,
        )
        total_samples = sum(len(v) for v in samples_by_ym.values())
        if total_samples < 20:
            raise ValueError(
                f"学習サンプルが不足（{total_samples}件）。データを収集してから再実行してください。"
            )

        model_feat_names = all_feat_names

        # ── walk-forward CV（候補実装をそのまま注入＝ADR-0021 と同一コードパス）──
        diag = make_diag()
        fit_predict = make_elasticnet_fit_predict(
            l1_ratios=l1_ratios, n_alphas=_N_ALPHAS, cv_splits=_CV_SPLITS,
            max_iter=_MAX_ITER, diag=diag, inner_cv=_INNER_CV, inner_score=_INNER_SCORE,
        )

        cv_folds, cv_residuals = walk_forward_cv_monthly(
            samples_by_ym, model_feat_names,
            min_train_months=6, step_months=3,
            return_residuals=True,
            fit_predict=fit_predict,
            embargo_months=LABEL_HORIZON_MONTHS,   # 52週先ラベルの窓重複を purge（ADR-0014）
            # 月で区切る内側 CV（#971・空白付きは #979）だけ各月の行数が要る
            pass_train_groups=(_INNER_CV in _EN_INNER_CV_BY_MONTH),
        )

        oof_meta = build_oof_meta(stock_ids_by_ym, sample_meta_by_ym, cv_residuals.keys())
        # 規模の中立化（#995）: OOF の予測にも本番と同じ後処理を掛ける＝評価（oof_bt）・r3・conformal を、
        # 画面と永続化に出す μ̂ と同じ形の予測から作る。行は落とさない（r3・conformal は index で突合する）。
        oof_without_cap = None
        if _SIZE_NEUTRAL:
            cv_residuals, oof_without_cap = neutralize_size_by_ym(
                cv_residuals, oof_meta,
                log_market_cap_by_ym(stock_ids_by_ym, fin_by_co, market_caps))
        oof_bt = oof_backtest(cv_residuals, n_quantiles=5,
                              meta_by_ym=oof_meta, rebalance_per_year=4)

        cv_diag = summarize_diag(diag)

        def _cv_summary(folds):
            if not folds:
                return {"folds": [], "mean_r2": None, "mean_rmse": None, "n_folds": 0}
            return {
                "folds":     folds,
                "mean_r2":   round(statistics.mean(f["r2"] for f in folds), 4),
                "mean_rmse": round(statistics.mean(f["rmse"] for f in folds), 4),
                "n_folds":   len(folds),
            }

        # ── ハイパラ探索／モデル比較中は OOF 算出後に早期 return（Issue #299）────
        from database import is_tuning_objective_only
        if is_tuning_objective_only():
            return {
                "cv_metrics":        {"enet": _cv_summary(cv_folds)},
                "selected_features": model_feat_names,
                "feature_coefs":     {},
                "cv_diagnostics":    cv_diag,
                "n_train_samples":   total_samples,
                "n_companies":       0,
                "lambda_risk":       params["lambda_risk"],
                "risk_axis":         params["risk_axis"],
                "r3_gate":           params["r3_gate"],
                "top_n":             top_n,
                "results":           [],
                "model_type":        "elasticnet",
                "oof_backtest":      oof_bt,
                "r_macro_available": False,
            }

        # ── 最終モデル（全データ）: CV と同一前処理で fit し現在断面をスコアリング ──
        all_samples, train_groups = _final_training_rows(samples_by_ym, _INNER_CV)
        codes_ordered = list(current_snaps.keys())
        current_rows = [current_snaps[c][0] for c in codes_ordered]
        coefs, mu_preds, final_meta, breakdown = self._fit_final_and_score(
            all_samples, current_rows, l1_ratios, return_breakdown=True,
            inner_cv=_INNER_CV, train_groups=train_groups, inner_score=_INNER_SCORE)
        # 規模の中立化（#995）。母集団は永続化する全社（今買えない社も含む）を1つの断面として回す。
        # 社ごとの補正量は内訳の行（`contrib_size`）に出し、「基準＋寄与＝μ̂」を保つ。
        size_adj = [0.0] * len(codes_ordered)
        size_info = None
        cur_logcaps = None
        if _SIZE_NEUTRAL:
            cur_logcap = log_market_caps_current(current_snaps, fin_by_co, market_caps)
            cur_logcaps = [cur_logcap.get(c) for c in codes_ordered]
            neutral, slope, n_without = neutralize_size(mu_preds, cur_logcaps)
            size_adj = [a - m for a, m in zip(neutral, mu_preds)]
            mu_preds = neutral
            size_info = {
                "slope":                 round(float(slope), 6),
                "n_companies":           len(codes_ordered),
                "n_without_cap":         n_without,
                "oof_rows_without_cap":  oof_without_cap,
            }
        # ── 売り専用の候補 S2 の現断面予測（#1202）: 同じ学習行・現断面・規模の中立化で、違いは当てる答えだけ ──
        # 保存の段階の前に解く（画面の取消が効く範囲・#849）。失敗しても M-6 は続ける。
        progress.emit("売り専用の候補 S2 を学習")
        s2 = self._fit_sell_quantile(all_samples, current_rows, train_groups, l1_ratios, cur_logcaps)
        feature_coefs = {name: round(float(c), 6)
                         for name, c in zip(model_feat_names, coefs)}
        # 内訳の列（#807）: マクロ列は同じ日付なら全社同一＝順位を動かさないので1行に合算する。
        # 係数 0 の列は省く（L1 で落ちた列を 0 の棒として並べない・応答を軽くする）。
        macro_set = set(macro_names)
        macro_idx = [i for i, n in enumerate(model_feat_names) if n in macro_set]
        own_idx = [i for i, n in enumerate(model_feat_names)
                   if n not in macro_set and coefs[i] != 0.0]
        contrib_mat = breakdown["contrib"]

        # ── リスク軸（M-2 と同一ヘルパーを共有）────────────────────────────
        m1_inst = _M1()
        r3_data = m1_inst._compute_r3_buckets(cv_residuals, sample_meta_by_ym)
        conformal_data = conformal_bucket_halfwidths(cv_residuals, sample_meta_by_ym)
        try:
            macro_beta_producer = get_producer_scores(db)
        except Exception:
            macro_beta_producer = {}

        raw_items: list[dict] = []
        for j, edinet_code in enumerate(codes_ordered):
            _, info = current_snaps[edinet_code]
            r2 = _realized_vol(prices_by_co.get(edinet_code, []), info["snap_date"], weeks=52)
            r3 = m1_inst._r3_for(info.get("industry"), info.get("size"), r3_data)
            r1p = conformal_halfwidth_for(info.get("industry"), info.get("size"), conformal_data)
            prod = macro_beta_producer.get(edinet_code)
            raw_items.append({
                "edinet_code":  edinet_code,
                "sec_code":     info["sec_code"],
                "company_name": info["company_name"],
                "industry":     info["industry"],
                "snap_date":    to_date_str(info.get("snap_date")),   # この銘柄の μ̂ の as-of（Issue #417）
                "mu_raw":       round(float(mu_preds[j]), 6),
                "r1":           round(r1p, 6) if r1p is not None else None,
                "r2":           round(r2, 6) if r2 is not None else None,
                "r3":           round(r3, 6) if r3 is not None else None,
                "r_macro":      (round(float(prod["r_macro"]), 6)
                                 if (prod and prod.get("r_macro") is not None) else None),
                # 予測の内訳（基準は応答の `breakdown_base`）。基準＋contrib＋contrib_macro＋contrib_size
                # = mu_raw（丸め誤差の範囲）
                "contrib":       {model_feat_names[i]: round(float(contrib_mat[j, i]), 6)
                                  for i in own_idx},
                "contrib_macro": round(float(contrib_mat[j, macro_idx].sum()), 6) if macro_idx else 0.0,
                # 規模の中立化の補正量（#995・`_SIZE_NEUTRAL` が偽なら 0）
                "contrib_size":  round(float(size_adj[j]), 6),
            })
        raw_items.sort(key=lambda x: x.get("mu_raw") or -1e18, reverse=True)
        r_macro_available = any(it["r_macro"] is not None for it in raw_items)

        # ── producer μ̂ を永続化（sell_ranking が mu_source=macro_enet で読む・Issue #396）─
        # as-of は max ではなく中央値を代表値にする（Issue #417）。
        # 母集団は今買える社だけ（廃止・価格停止の社の μ̂ は保存するが as-of には数えない・#780）。
        _asof = tradable_snapshot_asof(
            db, ((c, current_snaps[c][1].get("snap_date")) for c in codes_ordered))
        with progress.persisting():     # 画面の取消はここまで（#849）
            self._persist_producer(db, raw_items, _asof)
            self._persist_sell_quantile(db, codes_ordered, s2, _asof)

        # ── 表示は今買える社だけ（#806）。永続化の後に掛ける＝保存する μ̂ は全社のまま ──
        shown, untradable = tradable_results(db, raw_items)

        # ── 相対 μ̂（#807）: 今買える社の μ̂ 中央値との差。M-6 は順位だけが OOF で検証済みで
        # 水準は検証の外（今買える社の平均 −0.225・M-2 は +0.040）。全社を同じ量だけ平行移動
        # するので、順位・フロンティア・U=μ−λR の並びは μ̂ と同じで、変わるのは図の目盛りだけ。
        mu_rel_center = (round(float(statistics.median(it["mu_raw"] for it in shown)), 6)
                         if shown else None)
        for it in shown:
            it["mu_rel"] = round(it["mu_raw"] - mu_rel_center, 6)

        return {
            "asof":              _asof,
            "cv_metrics":        {"enet": _cv_summary(cv_folds)},
            "selected_features": model_feat_names,
            # 符号付き係数（L1 でゼロになった特徴量はそのまま 0＝「使われなかった」が読める）。
            "feature_coefs":     feature_coefs,
            "cv_diagnostics":    cv_diag,
            "final_model":       final_meta,
            "n_train_samples":   total_samples,
            # 0 で埋めた財務の行数（列ごと・#983）。0 が続けば埋める判定の生の値が読めていない
            "fin_filled_rows":   fin_filled,
            # 規模の中立化（#995）: 現断面の傾き・時価総額の無い社の数（補正しない）・OOF で無かった行数
            "size_neutral":      size_info,
            "n_companies":       len(raw_items),
            # 表示だけのパラメータ（計算には使わない・画面が全社から描き直す・M-2 と同じ）
            "lambda_risk":       params["lambda_risk"],
            "risk_axis":         params["risk_axis"],
            "r3_gate":           params["r3_gate"],
            "top_n":             top_n,
            # 今買える社を全件返す（表の件数・λ・横軸はクライアントが切る＝M-2 と同じ・#807）。
            "results":           shown,
            "untradable_excluded": untradable,
            "mu_rel_center":     mu_rel_center,
            "breakdown_base":    round(float(breakdown["base"]), 6),
            "model_type":        "elasticnet",
            "oof_backtest":      oof_bt,
            "r_macro_available": r_macro_available,
            # 売り専用の候補 S2 の学習と保存の結果（#1202・夜間の診断値にも載る）。予測そのものは返さない
            "sell_quantile":     s2["info"],
        }

    @staticmethod
    def _fit_sell_quantile(all_samples: list, current_rows: list, train_groups: list[int] | None,
                           l1_ratios: tuple, logcaps: list | None) -> dict:
        """売り専用の候補 S2 を全学習行で解き、現断面の予測を返す（#1202）。

        計測（`scripts.sell_mu_source_bakeoff.sell_candidate_fit_predict`・#1158）と同じく、l1_ratio・内側 CV の
        区切り方・分割数は M-6 の値を渡す（書き写さない）。現断面のラベルは 0.0 を入れて渡す（`_prep_matrices` は
        テスト側のラベルを使わない）。`logcaps` があれば M-6 の μ̂ と同じ規模の中立化を掛ける。

        戻り値 `{"preds": list|None, "info": dict}`。preds が None になるのは2通りで、info で分かる:
          - `flat=True`: 予測が全社同じ値（#1158 の計測で 19 期のうち 2 期）。順位が付かないので保存しない
            （表を空にする＝sell_ranking は M-6 へ倒れる）。判定は**中立化の前**の予測で行う——係数が全て 0 なら
            全社が切片だけの同じ値になる。中立化は時価総額の無い社を補正しないので、後で見ると丸めの差で取り逃しうる
          - `error`: 例外。M-6 を止めない代わりに握りつぶさず、警告のログと info に残す（表は前回のまま。
            M-6 と日付が食い違えば sell_ranking が M-6 へ倒れる）
        画面の取消（`AnalysisCancelled`）はそのまま送出する。
        """
        t0 = time.perf_counter()
        diag = make_diag()
        try:
            fit_predict = make_quantile_enet_fit_predict(
                l1_ratios=l1_ratios, cv_splits=_CV_SPLITS, inner_cv=_INNER_CV, diag=diag)
            raw, _ = fit_predict(all_samples, [(row, 0.0) for row in current_rows], train_groups)
        except progress.AnalysisCancelled:
            raise
        except Exception as e:   # noqa: BLE001 — S2 の失敗で M-6 の保存を止めない（警告と info に残す）
            err = f"{type(e).__name__}: {e}"[:300]
            logger.warning("売り専用の候補 S2 の学習に失敗（M-6 は続ける・#1202）: %s", err)
            return {"preds": None, "info": {"error": err, "seconds": round(time.perf_counter() - t0, 1)}}
        flat = (not raw) or min(raw) == max(raw)
        preds = None
        if not flat:
            preds = neutralize_size(raw, logcaps)[0] if logcaps is not None else list(raw)

        def _first(key: str, cast):
            # 学習 1 回ぶんの診断値。積まれていなくても M-6 を落とさない（None にする）
            vals = diag.get(key) or []
            return cast(vals[0]) if vals else None

        info = {
            "flat":              flat,
            "n_rows":            0 if flat else len(preds),
            "alpha":             _first("alpha", lambda v: round(float(v), 6)),
            "l1_ratio":          _first("l1_ratio", lambda v: round(float(v), 4)),
            "n_nonzero":         _first("n_nonzero", int),
            "alpha_at_path_min": _first("alpha_at_path_min", bool),
            "alpha_at_path_max": _first("alpha_at_path_max", bool),
            "n_iter_capped":     _first("n_iter_capped", int),
            "seconds":           round(time.perf_counter() - t0, 1),
        }
        return {"preds": preds, "info": info}

    @staticmethod
    def _persist_sell_quantile(db: Any, codes: list, s2: dict, asof: dict) -> None:
        """S2 の予測を sell_quantile_scores へ全置換する（#1202）。

        学習が失敗した回（info に `error`）は書かない＝前回の表を残す。全社同値の回（`flat`）は空で全置換する。
        保存の失敗は M-6 の `_persist_producer` と違って握りつぶさず、info の `persist_error` に残す
        （夜間の診断値で読める）。探索中は replace 側が `tuning_dry_run()` で no-op。
        """
        from database import replace_sell_quantile_scores
        info = s2["info"]
        if "error" in info:
            return
        rows = ([] if s2["preds"] is None else
                [{"edinet_code": c, "q20": round(float(p), 6)} for c, p in zip(codes, s2["preds"])])
        try:
            info["n_saved"] = replace_sell_quantile_scores(
                db, rows, asof.get("snapshot_date"),
                snapshot_date_min=asof.get("snapshot_date_min"), n_stale=asof.get("n_stale"))
        except Exception as e:   # noqa: BLE001 — M-6 の表示を妨げない（info に残す）
            db.rollback()
            info["persist_error"] = f"{type(e).__name__}: {e}"[:300]
            logger.warning("売り専用の候補 S2 を保存できなかった（#1202）: %s", info["persist_error"])

    @staticmethod
    def _persist_producer(db: Any, raw_items: list, asof: dict) -> None:
        """producer μ̂ を macro_enet_scores へ永続化（M-2 の _persist_producer と同型）。

        asof は `tradable_snapshot_asof` の戻り値（代表値=中央値・最古・古い銘柄数）。
        永続化失敗（読取専用DB等）は分析表示を妨げない＝握りつぶす（producer は次回実行で
        再生成される）。探索中は replace 側が `tuning_dry_run()` で no-op（Issue #264）。"""
        from database import replace_macro_enet_scores
        try:
            replace_macro_enet_scores(
                db,
                [{"edinet_code": it["edinet_code"], "mu": it["mu_raw"],
                  "r1_prime": it.get("r1")} for it in raw_items],
                asof.get("snapshot_date"),
                snapshot_date_min=asof.get("snapshot_date_min"),
                n_stale=asof.get("n_stale"),
            )
        except Exception:
            pass

    @staticmethod
    def _fit_final_and_score(all_samples: list, current_rows: list, l1_ratios: tuple,
                             return_breakdown: bool = False, *, inner_cv: str = "rows",
                             train_groups: list[int] | None = None,
                             inner_score: str = _EN_INNER_SCORE_DEFAULT) -> tuple:
        """全学習データで ElasticNet を再学習し、現在断面 μ̂ と係数・メタを返す。

        CV の fit_predict（`make_elasticnet_fit_predict`）と同じ前処理・同じ探索設定を使う。
        現在断面にはラベルが無いため `fit_predict` をそのまま使い回せない（2 番目の返り値が
        テストラベルである契約のため）ので、同じ手順を「学習＝全サンプル／テスト＝現在断面」
        として明示的に組み立てる。

        `return_breakdown=True` のときだけ4つ目に予測の内訳 `{"base", "contrib"}` を返す（#807）。
        μ̂ = (Σ coef_i·x_i + intercept)·y_sd + y_mu なので、寄与_i = coef_i·x_i·y_sd・
        基準 = intercept·y_sd + y_mu と置けば `base + contrib[j].sum() == mu[j]`（近似なし）。
        `contrib` は (現在断面の社数 × 特徴量数) の配列。M-4（`macro_ensemble`）は3つ組で呼ぶ。

        `inner_cv` / `train_groups`（#971）は CV の fit_predict と同じ内側 CV の区切り方
        （`elasticnet_inner_cv`）。`months`・`months_purged` では `all_samples` が月の昇順に連結され、`train_groups` が
        その各月の行数であること（`_final_training_rows` が作る）。既定 `rows` は修正前と同一。
        `inner_score`（#1116）も CV の fit_predict と同じ選ぶ基準（`fit_elasticnet`）。既定 `mse` は修正前と同一で、
        `rank_ic` のときだけメタに `inner_score` と選んだ組の内側の点数 `inner_rank_ic` を足す。
        """
        train = list(all_samples)
        test = [(row, 0.0) for row in current_rows]   # ラベルは未知（予測には一切使わない）

        n_feat = len(train[0][0])
        X_tr, win_p, norm_p = fit_feature_columns([s[0] for s in train], n_feat)
        y_w, _, _ = winsorize([s[1] for s in train])
        y_z, y_mu, y_sd = normalize(y_w, "zscore")
        X_te = [transform_feature_row(s[0], win_p, norm_p) for s in test]

        model, chosen = fit_elasticnet(
            np.asarray(X_tr, dtype=float)[:, 1:], np.asarray(y_z, dtype=float),
            l1_ratios=l1_ratios, n_alphas=_N_ALPHAS, cv_splits=_CV_SPLITS, max_iter=_MAX_ITER,
            inner_cv=inner_cv, train_groups=train_groups, inner_score=inner_score,
            y_rank=[s[1] for s in train])
        X_cur = np.asarray(X_te, dtype=float)[:, 1:]
        mu = model.predict(X_cur) * y_sd + y_mu
        path_min, path_max = chosen["path_min"], chosen["path_max"]
        meta = {
            "alpha":     round(chosen["alpha"], 6),
            "l1_ratio":  round(chosen["l1_ratio"], 4),
            "n_nonzero": int(np.count_nonzero(model.coef_)),
            "n_features": n_feat,
            # 選ばれた α / l1_ratio が候補の端かを後から読むための値（夜間の診断・#726）。
            # 端の判定は丸める前の値で行う（丸めた α と比べると一致を取り逃す）。
            "alpha_path_min": path_min,
            "alpha_path_max": path_max,
            "alpha_at_path_min": math.isclose(chosen["alpha"], path_min, rel_tol=1e-9),
            "alpha_at_path_max": math.isclose(chosen["alpha"], path_max, rel_tol=1e-9),
            "l1_ratio_grid": [float(r) for r in l1_ratios],
        }
        if inner_score != _EN_INNER_SCORE_DEFAULT:
            meta["inner_score"] = inner_score
            meta["inner_rank_ic"] = chosen["inner_rank_ic"]
        if return_breakdown:
            breakdown = {
                "base":    float(model.intercept_) * y_sd + y_mu,
                "contrib": X_cur * (np.asarray(model.coef_, dtype=float) * y_sd),
            }
            return model.coef_.tolist(), mu.tolist(), meta, breakdown
        return model.coef_.tolist(), mu.tolist(), meta


plugin = MacroEnetPlugin()
