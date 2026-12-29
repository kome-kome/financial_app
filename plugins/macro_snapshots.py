"""
plugins/macro_snapshots.py — 予測モデル（M-1〜M-7）の共通部（ADR-0003 決定 3）

プラグインではない（`plugin` を持たないので自動登録されない）。予測モデルがここを import し、ここはどの
予測モデルも import しない。本番のモデルが比較用の M-1 を import すると M-1 の変更が本番に届くので、共有する計算は
M-1 ではなくここに置く（向きは tests/test_conformal.py が照合する）。

直す場所で、届くものが違う:
  - 前半（アウトオブサンプル検証の節より前）＝読み込みと学習パネルの構築。直すと μ̂ が変わりうる
  - 後半（その節から）＝採点と信頼度。その回の μ̂ は変わらないが、M-2・M-3 は探索が採点の値で設定を選ぶので、
    次の探索から変わりうる。例外は 2 つで、その回から変わる: 退役した M-4 は重みをここの順位相関（`_spearman`）で
    選び、単純な基準線の点（`prediction_snapshots.baseline_points`）はここの順位（`_avg_ranks`）から作る

正本として保有するもの:
  - FINANCIAL_LAG_DAYS / HORIZON_WEEKS
  - FIN_BASE_OPTIONS / DEFAULT_FIN_FEATURES
  - _MACRO_MAP / MACRO_FEATURE_NAMES / MACRO_FEATURE_OPTIONS / DEFAULT_MACRO_FEATURES（M-1）/
    M2_M6_DEFAULT_MACRO_FEATURES（M-2・M-6）
  - スナップショット構築（build_snapshots / preload_macro / load_data）
  - リーク感応 helpers（_find_applicable_fin / _macro_from_cache / _realized_vol）
  - producer スコア（producer_scores / get_producer_scores）
  - 採点（oof_backtest）と信頼度（r3_buckets / conformal_bucket_halfwidths）
"""
import bisect
import contextvars
import logging
import math
import statistics
import sys
from collections import Counter, OrderedDict, defaultdict, namedtuple
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd

from . import progress
from .utils import coerce_params, macro_risk_exposure, normalize, winsorize

logger = logging.getLogger(__name__)

# ── 定数 ──────────────────────────────────────────────────────────────────

FINANCIAL_LAG_DAYS = 45
HORIZON_WEEKS = 52
# walk-forward CV の purge ギャップ（月数）: 52週先ラベルの窓重複を学習集合から除外する
# （ADR-0014・Issue #363）。math.ceil(52*12/52) = 12。walk_forward_cv_monthly(embargo_months=)
# へ M-1/M-2 双方が渡す（HORIZON_WEEKS の月換算の単一情報源）。
LABEL_HORIZON_MONTHS = math.ceil(HORIZON_WEEKS * 12 / 52)  # = 12

# ── OOF の上位K社の参考指標（#1041・ADR-0069）──────────────────────────────
# `oof_backtest` が上位K社超過リターン・precision@K・NDCG@K を出す K。参考（判定には使わない）で、
# 主審は rank-IC のまま。拒否権に使う K は #1044 の事前登録した規則で別に決める。
TOP_K_REFERENCE = (5, 10, 30)
# 運用の K（利用者は 1 モデルの画面から上位 10 社前後を買う・ADR-0070）。M-2 の探索の 2 段目（同点決め）が
# `top_k_excess_return_by_period[str(OPERATIONAL_TOP_K)]` を読むので、TOP_K_REFERENCE に含まれていること。
OPERATIONAL_TOP_K = 10
# 上位10%内 rank-IC の「上位」＝期内社数の 1/TOP_DECILE_DIVISOR（切り上げ・整数で割る）。
# `m * 0.1` を切り上げると 30*0.1=3.0000000000000004 が 4 社になる。
TOP_DECILE_DIVISOR = 10

# ── 低頻度マクロ系列の変換パラメータ（Issue #379）─────────────────────────
# `_macro_from_cache` の既定窓は日次/月次（median gap 1〜31日）前提で、四半期(92日)や
# 年2回(183日)の系列では変換が構造的に None になり、strict（macro_nan_ok=False）の M-1 が
# 全スナップショットを破棄して学習0件になっていた（#358 の全マクロ既定 ON 以降）。
# 高頻度系列の値は不変のまま、低頻度系列だけを救うためのフォールバック定数。
_YOY_PREV_FLOOR_DAYS  = 366   # yoy の前年同期 ffill 下限（ref-1y からこれ以上遡らない）
_ZSCORE_MIN_PTS       = 20    # zscore の必要点数（従来のハードコード値）
_ZSCORE_MIN_PTS_SPARSE = 8    # 全履歴でも足りない超低頻度系列の最低許容点数

# 財務ベース特徴量の選択肢（全て financial_metrics VIEW の実列）。
FIN_BASE_OPTIONS = [
    {"value": "per",            "label": "PER"},
    {"value": "pbr",            "label": "PBR"},
    {"value": "div_yield",      "label": "配当利回り（%）"},
    {"value": "roe",            "label": "ROE（%）"},
    {"value": "roa",            "label": "ROA（%）"},
    {"value": "op_margin",      "label": "営業利益率（%）"},
    {"value": "net_margin",     "label": "純利益率（%）"},
    {"value": "asset_turnover", "label": "総資産回転率（回）"},
    {"value": "equity_ratio",   "label": "自己資本比率（%）"},
    {"value": "de_ratio",       "label": "D/Eレシオ"},
    {"value": "nc_ratio",       "label": "ネットキャッシュ比率"},
    {"value": "cf_ratio",       "label": "営業CF/売上（%）"},
    {"value": "eps_growth",     "label": "EPS成長率（%）"},
    {"value": "op_growth",      "label": "営業利益成長率（%）"},
    {"value": "rev_growth",     "label": "売上成長率（%）"},
    {"value": "rd_intensity",   "label": "R&D集約度"},
    {"value": "da_intensity",   "label": "D&A集約度"},
    {"value": "z_op_margin",    "label": "営業利益率Zスコア"},
    {"value": "z_roe",          "label": "ROE Zスコア"},
    {"value": "z_cf_ratio",     "label": "CF比率Zスコア"},
    # ── 質・トレンド・業種内相対の追加因子（#373・追加収集ゼロ・成長/バリューと直交）──
    {"value": "accruals",        "label": "アクルーアル（(純利益−営業CF)/総資産・Sloan質因子）"},
    {"value": "delta_roe",       "label": "ROE前年差（%pt・改善/悪化トレンド）"},
    {"value": "delta_op_margin", "label": "営業利益率前年差（%pt・改善/悪化トレンド）"},
    {"value": "z_roe_sec",       "label": "ROE 業種内Zスコア"},
    {"value": "z_op_margin_sec", "label": "営業利益率 業種内Zスコア"},
]
DEFAULT_FIN_FEATURES = ["per", "pbr", "roe", "equity_ratio", "roa", "eps_growth"]

# M-2 / M-6 の既定の財務特徴量から外す列（#1145）。財務特徴量が 1 つでも空欄の行は捨てるので、営業利益を
# 開示しない社（IFRS の一部・#905）と減価償却費のタグを持たない社が、この 6 列のせいで学習と予測から外れていた。
# 2026-11-09 の `momentum_gate --fin-drop`（共通域・8検定・α 0.00625）で外しても有意な悪化が無く、学習パネルは
# 3,477 → 3,514 社に広がった（ユーザー判断で採用）。選択肢（FIN_BASE_OPTIONS）には残す。M-1 の既定は別。
M2_M6_DROPPED_FIN_FEATURES = ("op_margin", "op_growth", "z_op_margin", "delta_op_margin",
                              "z_op_margin_sec", "da_intensity")
M2_M6_DEFAULT_FIN_FEATURES = [o["value"] for o in FIN_BASE_OPTIONS
                              if o["value"] not in M2_M6_DROPPED_FIN_FEATURES]

# `load_data` が financial_metrics VIEW から実際に引く列（Issue #459）。VIEW は 97 列あるが
# 消費側（`_build_snapshots_impl` が唯一）が読むのはここだけで、ORM の全列ロードは本番実測
# 22.5MB/回＝夜間バッチ 67.7MB の 33% を占めていた。`load_weekly_prices_chunked`（3列）・
# `_preload_macro_impl`（3列）と同じ「消費列だけ引く」方針を財務側へ広げる（#446 の続き）。
#
# 突合・メタ列: edinet_code（グルーピング）/ period_end（`_find_applicable_fin`）/
# industry・sec_code・company_name・bs_total_assets（スナップショットのメタ）。
_FIN_META_FIELDS = ("edinet_code", "period_end", "industry", "sec_code",
                    "company_name", "bs_total_assets")
# `recommend.METRICS` の非 RUNTIME 列のうち FIN_BASE_OPTIONS に無いもの。
# `recommend_factor_premia.build_period_panel` が fin_features として渡す（ADR-0008）。
# recommend 側との対応は `tests/test_macro_snapshots_loaders.py` のメタテストが CI で照合する
# （ここで `plugins.recommend` を import すると plugins の自動検出と循環しうるため）。
_FIN_RECOMMEND_FIELDS = ("z_revenue", "z_equity_ratio", "z_eps", "z_de_ratio", "gap_ratio")
FIN_LOAD_FIELDS = tuple(dict.fromkeys(
    tuple(o["value"] for o in FIN_BASE_OPTIONS) + _FIN_RECOMMEND_FIELDS + _FIN_META_FIELDS))
_FinRow = namedtuple("_FinRow", FIN_LOAD_FIELDS)

# feature_name → (series_code, transform: "yoy" | "zscore") の正本。
# utils.py の _macro_feature_map() はここから import する（循環依存ハック解消）。
_MACRO_MAP = {
    "macro_usdjpy_yoy":    ("USDJPY",    "yoy"),
    "macro_eurjpy_yoy":    ("EURJPY",    "yoy"),
    "macro_dxy_yoy":       ("DXY",       "yoy"),
    "macro_sp500_yoy":     ("SP500",     "yoy"),
    "macro_us5y_zscore":   ("US5Y",      "zscore"),
    "macro_us10y_zscore":  ("US10Y",     "zscore"),
    "macro_us30y_zscore":  ("US30Y",     "zscore"),
    "macro_nikkei225_yoy": ("NIKKEI225", "yoy"),
    "macro_topix_yoy":     ("TOPIX",     "yoy"),
    "macro_vix_zscore":    ("VIX",       "zscore"),
    "macro_wti_yoy":       ("WTI",       "yoy"),
    "macro_gold_yoy":      ("GOLD",      "yoy"),
    # ── FRED チャネル（#221・2026-06-24 本番蓄積確認済み） ──────────────────────
    "macro_hy_oas_zscore":       ("HY_OAS",      "zscore"),
    "macro_ig_oas_zscore":       ("IG_OAS",       "zscore"),
    # 非ICE代替の信用スプレッド（#381）。HY_OAS/IG_OAS は FRED の ICE BofA ライセンス制約で
    # 2023-06 以降しか取得できず strict の学習窓を律速する。BAA10Y（Moody's Baa−10Y）は
    # truncate されず 2016 以前まで遡れるため、既定の信用ファクターをこちらへ移す（下の
    # DEFAULT_MACRO_FEATURES 参照）。
    "macro_baa_spread_zscore":   ("BAA_SPREAD",   "zscore"),
    "macro_breakeven10y_zscore": ("BREAKEVEN10Y", "zscore"),
    "macro_jp10y_fred_zscore":   ("JP10Y_FRED",   "zscore"),
    "macro_t10y2y_zscore":       ("T10Y2Y",       "zscore"),
    # ── 政策不確実性チャネル（#404）──────────────────────────────────────────
    # Baker-Bloom-Davis EPU（新聞記事ベースの指数・常に正の水準系）。VIX が市場の織り込む
    # 変動を測るのに対し EPU は政策・制度側の不確実性を測る別チャネル。水準そのもの（平時比
    # で高いか低いか）がレジーム情報なので、既存の指数系（VIX/CLI/短観DI）と同じ zscore 規約。
    "macro_us_epu_zscore":        ("US_EPU",        "zscore"),
    "macro_us_equity_epu_zscore": ("US_EQUITY_EPU", "zscore"),
    # ── 日本 実体経済指標（#250・米国偏重の是正）─────────────────────────────────
    # 水準系（GDP・生産指数）は常に正なので yoy。失業率は「率」なので既存金利と同じ
    # zscore 規約。貿易収支は符号がプラス/マイナス両方を取り yoy（除算）が発散するため
    # zscore。低頻度＋公表ラグは収集側（FRED_SERIES.lag_days）で trade_date を補正済み。
    "macro_jp_real_gdp_yoy":     ("JP_REAL_GDP",  "yoy"),
    "macro_jp_unemp_zscore":     ("JP_UNEMP",     "zscore"),
    "macro_jp_trade_bal_zscore": ("JP_TRADE_BAL", "zscore"),
    # ── ESRI 四半期別GDP速報 需要項目（#373・追加収集ゼロの死蔵解消）─────
    # collector_macro.py ESRI_SERIES で既収集の実質季節調整4系列（十億円・水準系→yoy）。
    # 総需要 JP_REAL_GDP の内訳を民間消費/住宅/設備/公共の需要項目へ分解し業種別露出を捉える。
    # M-1/M-2 向け（四半期→月次ffill で週次変化は疎・ADR-0012 により M-3=DLM には不適・
    # 既存 JP_REAL_GDP と同じ扱い）。公表ラグは ESRI_SERIES.lag_days=60 で trade_date 補正済。
    "macro_jp_gdp_consumption_yoy": ("JP_GDP_PRIVATE_CONSUMPTION", "yoy"),
    "macro_jp_gdp_residential_yoy": ("JP_GDP_RESIDENTIAL_INV",     "yoy"),
    "macro_jp_gdp_capex_yoy":       ("JP_GDP_CAPEX",               "yoy"),
    "macro_jp_gdp_public_inv_yoy":  ("JP_GDP_PUBLIC_INV",          "yoy"),
    # ── 鉱工業指数（e-Stat・#253 の FRED 凍結代替・#281）────────────────────────
    # JPNPROINDMISMEI（旧 FRED 系列）は2024-04-30凍結。e-Stat「鉱工業指数」2020年基準・
    # 鉱工業総合を直接取得する代替に切替。生産・在庫とも水準系（常に正）なので yoy。
    "macro_jp_iip_yoy":           ("JP_IIP",           "yoy"),
    "macro_jp_iip_inventory_yoy": ("JP_IIP_INVENTORY", "yoy"),
    # ── 日銀/e-Stat チャネル（ADR-0006・#251 第2弾）───────────────────────────
    # 日銀コア CPI は BOJ が金融政策判断基準に使う指標で M-1 の金利文脈と整合。
    # 短観 DI は既に拡散指数（水準値）なため yoy は解釈が歪む → zscore。
    # M2 は名目水準なので yoy。公表ラグは収集側（BOJ_SERIES/ESTAT_SERIES.lag_days）で補正済み。
    "macro_jp_cpi_core_yoy":          ("JP_CPI_CORE",         "yoy"),
    "macro_jp_tankan_mfg_large_zscore": ("JP_TANKAN_MFG_LARGE", "zscore"),
    "macro_jp_m2_yoy":                ("JP_M2",               "yoy"),
    # ── 日銀追加系列（#282・#280サブイシュー）─────────────────────────────────
    # CGPI は CPI と川上/川下が異なる独立した物価チャネル。指数値（常に正）なので yoy。
    # マネタリーベースは M2（マネーストック）とは異なる金融政策スタンスの直接指標。水準系なので yoy。
    # 短観の残り3バリアント（従来 JP_TANKAN_MFG_LARGE のみ公開）は収集コストゼロのため公開し、
    # pooled BIC による特徴選定に委ねる（多重共線性の判定はモデル側の責務）。
    "macro_jp_cgpi_yoy":                  ("JP_CGPI",              "yoy"),
    "macro_jp_monetary_base_yoy":         ("JP_MONETARY_BASE",     "yoy"),
    "macro_jp_tankan_nonmfg_large_zscore": ("JP_TANKAN_NONMFG_LARGE", "zscore"),
    "macro_jp_tankan_mfg_small_zscore":    ("JP_TANKAN_MFG_SMALL",    "zscore"),
    "macro_jp_tankan_nonmfg_small_zscore": ("JP_TANKAN_NONMFG_SMALL", "zscore"),
    # ── OECD 先行指標（ADR-0009・Issue #283）─────────────────────────────────
    # CLI（振幅調整済み・100を中心とした指数）は水準（100からの乖離）自体がトレンド
    # 転換点シグナルであり yoy（前年比）を取ると意味が薄れるため zscore を採用。
    "macro_jp_cli_zscore": ("JP_CLI", "zscore"),
    # ── IMF WEO 見通し（forward-looking・#284）─────────────────────────────
    # GDP成長率・インフレ率とも符号が反転しうる（マイナス成長・デフレ見通し）ため
    # 既存の実績GDP（yoy）とは区別し、率指標として zscore を採用（貿易収支と同じ規約）。
    "macro_jp_weo_gdp_fcast_zscore": ("JP_WEO_GDP_FCAST", "zscore"),
    "macro_jp_weo_cpi_fcast_zscore": ("JP_WEO_CPI_FCAST", "zscore"),
    # ── コモディティ・チャネル拡張（ADR-0013・#358）──────────────────────────
    # 日本株の業種別コモディティ感応度（銅=非鉄/電線/機械・天然ガス=電力ガス/化学・
    # 貴金属=商社/触媒/電子材料・穀物=食品/飼料）を捕捉。既存 WTI/GOLD と同じく商品価格は
    # 常に正の水準系なので yoy（前年比）を採用（変換規約 L79 準拠。docs/MODELS.md §9.2 が
    # DXY/WTI/金を「Zスコア」と記すのは陳腐化した誤記で、コード側 yoy が正本）。
    "macro_bcom_yoy":     ("BCOM",     "yoy"),
    "macro_copper_yoy":   ("COPPER",   "yoy"),
    "macro_natgas_yoy":   ("NATGAS",   "yoy"),
    "macro_silver_yoy":   ("SILVER",   "yoy"),
    "macro_wheat_yoy":    ("WHEAT",    "yoy"),
    "macro_corn_yoy":     ("CORN",     "yoy"),
    "macro_soybean_yoy":  ("SOYBEAN",  "yoy"),
    "macro_platinum_yoy": ("PLATINUM", "yoy"),
    # ── ニューストーン／関心度チャネル（#406・GDELT / Wikimedia Pageviews）────────
    # EPU（#404）が新聞記事「量」で政策不確実性を測るのに対し、GDELT のトーンは記事の
    # **極性**（悲観/楽観）を、報道量・Wikipedia 閲覧数は**注目度**を測る別チャネル。
    # トーンは正負を跨ぐため yoy（除算）が発散する → zscore。報道量(%)・閲覧数は水準系だが、
    # 「平時比でどれだけ注目されているか」がレジーム情報なので EPU/VIX と同じ zscore 規約
    # （yoy にすると水準の高低が消える）。いずれも日次＝低頻度変換窓（#379/#382）・
    # strict 律速（#381）に触れない。
    "macro_jp_news_tone_zscore":       ("JP_NEWS_TONE",       "zscore"),
    "macro_jp_news_econ_tone_zscore":  ("JP_NEWS_ECON_TONE",  "zscore"),
    "macro_jp_news_econ_vol_zscore":   ("JP_NEWS_ECON_VOL",   "zscore"),
    "macro_jp_wiki_market_attn_zscore": ("JP_WIKI_MARKET_ATTN", "zscore"),
    "macro_jp_wiki_macro_attn_zscore":  ("JP_WIKI_MACRO_ATTN",  "zscore"),
}
MACRO_FEATURE_NAMES = list(_MACRO_MAP.keys())

MACRO_FEATURE_OPTIONS = [
    {"value": "macro_usdjpy_yoy",    "label": "USD/JPY 前年比（YoY）"},
    {"value": "macro_eurjpy_yoy",    "label": "EUR/JPY 前年比（YoY）"},
    {"value": "macro_dxy_yoy",       "label": "ドル指数（DXY）前年比（YoY）"},
    {"value": "macro_sp500_yoy",     "label": "S&P500 前年比（YoY）"},
    {"value": "macro_us5y_zscore",   "label": "米5年金利 Zスコア"},
    {"value": "macro_us10y_zscore",  "label": "米10年金利 Zスコア"},
    {"value": "macro_us30y_zscore",  "label": "米30年金利 Zスコア"},
    {"value": "macro_nikkei225_yoy", "label": "日経225 前年比（YoY）"},
    {"value": "macro_topix_yoy",     "label": "TOPIX 前年比（YoY）"},
    {"value": "macro_vix_zscore",    "label": "VIX恐怖指数 Zスコア"},
    {"value": "macro_wti_yoy",       "label": "WTI原油 前年比（YoY）"},
    {"value": "macro_gold_yoy",      "label": "金（ゴールド）前年比（YoY）"},
    {"value": "macro_hy_oas_zscore",       "label": "米HYスプレッド（OAS）Zスコア"},
    {"value": "macro_ig_oas_zscore",       "label": "米IGスプレッド（OAS）Zスコア"},
    {"value": "macro_baa_spread_zscore",   "label": "米Baa社債スプレッド（Baa−10Y）Zスコア"},
    {"value": "macro_breakeven10y_zscore", "label": "米10年BEI（インフレ期待）Zスコア"},
    {"value": "macro_jp10y_fred_zscore",   "label": "日10年金利（FRED）Zスコア"},
    {"value": "macro_t10y2y_zscore",       "label": "米10y−2yスプレッド Zスコア"},
    # 政策不確実性チャネル（#404）
    {"value": "macro_us_epu_zscore",        "label": "米 経済政策不確実性指数（EPU）Zスコア"},
    {"value": "macro_us_equity_epu_zscore", "label": "米 株式市場関連 経済不確実性指数 Zスコア"},
    {"value": "macro_jp_real_gdp_yoy",     "label": "日本 実質GDP 前年比（YoY）"},
    {"value": "macro_jp_gdp_consumption_yoy", "label": "日本 GDP 民間最終消費支出 前年比（YoY）"},
    {"value": "macro_jp_gdp_residential_yoy", "label": "日本 GDP 民間住宅投資 前年比（YoY）"},
    {"value": "macro_jp_gdp_capex_yoy",       "label": "日本 GDP 民間企業設備投資 前年比（YoY）"},
    {"value": "macro_jp_gdp_public_inv_yoy",  "label": "日本 GDP 公的固定資本形成（公共投資）前年比（YoY）"},
    {"value": "macro_jp_unemp_zscore",     "label": "日本 失業率 Zスコア"},
    {"value": "macro_jp_trade_bal_zscore", "label": "日本 貿易収支 Zスコア"},
    {"value": "macro_jp_iip_yoy",           "label": "日本 鉱工業生産指数 前年比（YoY）"},
    {"value": "macro_jp_iip_inventory_yoy", "label": "日本 鉱工業在庫指数 前年比（YoY）"},
    # macro_jp_cpi_core_yoy: #262 で解決済み。cdTab（表章項目=指数）と lvTime（時間軸レベル=月次）
    # の両方を fetch_estat_series に追加し、実APIで月次125行（2016-01〜2026-05）の取得を確認済み。
    {"value": "macro_jp_cpi_core_yoy",             "label": "日本 CPI コア（生鮮除く）前年比（YoY）"},
    {"value": "macro_jp_tankan_mfg_large_zscore", "label": "日銀短観 製造業大企業 業況DI Zスコア"},
    {"value": "macro_jp_m2_yoy",                 "label": "日本 M2（マネーストック）前年比（YoY）"},
    {"value": "macro_jp_cgpi_yoy",                  "label": "日本 企業物価指数（CGPI）前年比（YoY）"},
    {"value": "macro_jp_monetary_base_yoy",         "label": "日本 マネタリーベース 前年比（YoY）"},
    {"value": "macro_jp_tankan_nonmfg_large_zscore", "label": "日銀短観 非製造業大企業 業況DI Zスコア"},
    {"value": "macro_jp_tankan_mfg_small_zscore",    "label": "日銀短観 製造業中小企業 業況DI Zスコア"},
    {"value": "macro_jp_tankan_nonmfg_small_zscore", "label": "日銀短観 非製造業中小企業 業況DI Zスコア"},
    {"value": "macro_jp_cli_zscore", "label": "OECD景気先行指数（CLI）Zスコア"},
    {"value": "macro_jp_weo_gdp_fcast_zscore", "label": "IMF WEO 実質GDP成長率見通し（翌年）Zスコア"},
    {"value": "macro_jp_weo_cpi_fcast_zscore", "label": "IMF WEO インフレ率見通し（翌年）Zスコア"},
    # コモディティ・チャネル拡張（ADR-0013・#358）
    {"value": "macro_bcom_yoy",     "label": "ブルームバーグ商品指数 前年比（YoY）"},
    {"value": "macro_copper_yoy",   "label": "銅先物 前年比（YoY）"},
    {"value": "macro_natgas_yoy",   "label": "天然ガス先物 前年比（YoY）"},
    {"value": "macro_silver_yoy",   "label": "銀先物 前年比（YoY）"},
    {"value": "macro_wheat_yoy",    "label": "小麦先物 前年比（YoY）"},
    {"value": "macro_corn_yoy",     "label": "トウモロコシ先物 前年比（YoY）"},
    {"value": "macro_soybean_yoy",  "label": "大豆先物 前年比（YoY）"},
    {"value": "macro_platinum_yoy", "label": "プラチナ先物 前年比（YoY）"},
    # ニューストーン／関心度チャネル（#406）
    {"value": "macro_jp_news_tone_zscore",       "label": "日本ニュース 平均トーン（GDELT）Zスコア"},
    {"value": "macro_jp_news_econ_tone_zscore",  "label": "日本 株式市場ニュース 平均トーン（GDELT）Zスコア"},
    {"value": "macro_jp_news_econ_vol_zscore",   "label": "日本 株式市場ニュース 報道量（GDELT）Zスコア"},
    {"value": "macro_jp_wiki_market_attn_zscore", "label": "日本 株式市場 関心度（Wikipedia 閲覧数）Zスコア"},
    {"value": "macro_jp_wiki_macro_attn_zscore",  "label": "日本 景気・金融政策 関心度（Wikipedia 閲覧数）Zスコア"},
]
# 既定は全選択肢（#358・ユーザー方針変更）。従来は米国寄り3本（USDJPY/SP500/US10Y）のみ
# だったが、コモディティを含む全マクロ系列を既定 ON にし M-2/M-3 と揃える。過剰選択は
# LassoLarsIC(BIC) の pooled 選択が抑えるため、既定を広げても最終モデルは自動的に絞られる。
#
# 例外（#381）: HY_OAS/IG_OAS は FRED の ICE BofA ライセンス制約で 2026-04 以降ローリング
# 3年窓に制限され 2023-06 以前を配信しない。strict（macro_nan_ok=False・同一母集団保証・
# ADR-0003）の M-1 は「選択中の全マクロ特徴が同時に非None」の行しか使わないため、学習窓が
# この2系列に律速され 24ヶ月＝honest OOF の fold が2期しか立たない。よって両系列を既定から
# 除外し（選択肢としては残す＝直近3年窓で使いたいユーザーは手動 ON 可能）、信用スプレッドの
# 経済的情報は非ICE代替 macro_baa_spread_zscore（Baa−10Y・日次・truncate されず 2016 以前まで
# 遡れる）が既定で担う。
#
# **現況（2026-08-01 実測・`python -m scripts.measure_strict_binding`）**: 除外後の既定マクロ
# 46本は全て 2019-07 から非 None で、strict / nan_ok / マクロ無しの3条件でスナップショット
# 母集団が完全一致する（**71ヶ月・2019-08〜2025-06・173,836サンプル**）。
# ＝**strict 制約は1行も落としておらず、学習窓を律速していない**。窓を決めているのは
# stock_price_weekly と financial_records のデータ履歴長で、マクロ既定の増減では伸びない。
# 実際 #411 で株価を 2019-08 まで・財務を 2018 まで延伸し窓は 47→71ヶ月（fold 10→18 期）に
# 広がった（ADR-0025）。現在の律速は週次株価（price-only cap = 実測月数）。かつてここに
# 書かれていた「次の律速はコモディティ8系列（2020-07 開始）」は、その後の再収集で 8系列とも
# 2016-07 まで遡ったため解消済み。
_STRICT_TRUNCATED_FEATURES = {"macro_hy_oas_zscore", "macro_ig_oas_zscore"}
# 追加直後で昇格ゲート（#372 基準＝有意差＋多重比較補正）を**まだ実測していない**特徴量の枠。ADR-0016
# の順序制約と同じく、本番 macro_data へ蓄積し rank-IC / short_side_spread を実測して有意と
# 判定されるまでは既定へ入れない（strict は「選択中の全マクロが同時に非None」の行しか使わない
# ため、未蓄積の系列を既定に混ぜると学習母集団が消える）。選択肢としては即日使える。
#
# #404 の EPU 2系列は `scripts/macro_feature_bakeoff.py --preset epu` の実測（3,979社・
# 43ヶ月・57,955サンプル・9 fold）で M-6 の売り側 spread +0.0652→+0.0684（diff +0.0032・
# p=0.001・Bonferroni α=0.0125 通過）を示し既定へ昇格した（ADR-0023）。
#
# 現在は空＝実測待ちの系列なし。
_PENDING_EVAL_FEATURES: set[str] = set()
# 昇格ゲートを実測した結果 **有意な改善が無かった**特徴量の枠（未実測の保留枠とは区別する）。
# 選択肢としては残し、既定からは外す。再判定するなら
# `python -m scripts.macro_feature_bakeoff --features <カンマ区切り>`。
# **保留と棄却の枠は、M-1（`DEFAULT_MACRO_FEATURES`）と M-2・M-6（`M2_M6_DEFAULT_MACRO_FEATURES`）の両方の既定に
# 効く**（#1573。それまでは M-1 だけで、棄却した 7 列を本番の M-2・M-6 が読み続けていた）。履歴の短い系列の枠
# （`_STRICT_TRUNCATED_FEATURES`）だけは M-1 専用（欠けた値のある行を捨てるのは M-1 だけ）。
#
# #406（ADR-0024）の GDELT / Wikimedia 5系列: `--preset attention` の実測（3,979社・43ヶ月・
# 57,955サンプル・9 fold・honest embargo=12）で4検定すべて非有意——M-2 rank-IC −0.0060
# (p=0.140) / M-2 売り側 spread −0.0021 (p=0.495) / M-6 rank-IC +0.0010 (p=0.214) / M-6 売り側
# spread −0.0002 (p=0.623)。strict 母集団は 43ヶ月・57,955サンプルで不変（律速はしない）。
#
# #451（ADR-0028）の鉱工業指数2系列: `--features macro_jp_iip_yoy,macro_jp_iip_inventory_yoy`
# の実測（3,981社・67ヶ月・91,482サンプル・17 fold）で4検定すべて非有意——M-2 rank-IC
# −0.0027 (p=0.527) / M-2 売り側 spread −0.0008 (p=0.731) / M-6 rank-IC +0.0001 (p=0.942) /
# M-6 売り側 spread −0.0017 (p=0.472)。strict 母集団は 67ヶ月・91,482サンプルで不変
# （外しても 1 サンプルも減らない）。
# 併せて e-Stat 側が 2026年3月分（trade_date=2026-04-30）で配信を止めており、代替ソース
# （経産省直接CSV・ESRI 級の工数）を実装する根拠も無いと判断した。収集自体は継続する
# （e-Stat が年単位で更新されるため・`macro_health.EXCLUDED_SERIES` で鮮度判定からは退避）。
#
# **#454 の再判定（2026-08-05・lag_days 是正後データ）**: 上の2群はどちらも #447 以前の
# データで判定しており、`trade_date` が動いた以上は前提が変わっている（asof が拾う値が別物に
# なるため）。同一パネル（3,981社・67ヶ月・91,482サンプル・17 fold）で測り直し、**両群とも
# 棄却が維持**された:
#   attention 5系列 … M-2 rank-IC +0.0054 (p=0.626) / M-2 売り側 +0.0054 (p=0.155) /
#                     M-6 rank-IC −0.0013 (p=0.146) / M-6 売り側 +0.0012 (p=0.112)
#   鉱工業指数2系列 … M-2 rank-IC +0.0033 (p=0.229) / M-2 売り側 +0.0055 (p=0.027) /
#                     M-6 rank-IC −0.0025 (p=0.233) / M-6 売り側 −0.0012 (p=0.653)
# いずれも Bonferroni α=0.0125 を通らず strict 母集団も不変。ただし**鉱工業指数の符号構成は
# 是正前後で入れ替わった**（是正前 3負1正 → 是正後 2正2負・最接近は M-2 売り側 p=0.027）。
# 棄却の根拠は「符号が負」ではなく「補正後 α を通らないこと」＋ e-Stat の配信停止に置く
# （符号の向きだけを棄却理由に書くと、データ世代が変わるたびに理由が揺れる）。
_GATE_REJECTED_FEATURES: set[str] = {
    "macro_jp_news_tone_zscore",
    "macro_jp_news_econ_tone_zscore",
    "macro_jp_news_econ_vol_zscore",
    "macro_jp_wiki_market_attn_zscore",
    "macro_jp_wiki_macro_attn_zscore",
    "macro_jp_iip_yoy",
    "macro_jp_iip_inventory_yoy",
}
# **既定入りの再判定（#454・2026-08-05）**: #447 で `lag_days` を引き直した月次6本
# （`macro_jp_cpi_core_yoy` / `macro_jp_m2_yoy` / `macro_jp_cgpi_yoy` /
# `macro_jp_monetary_base_yoy` / `macro_jp_unemp_zscore` / `macro_jp10y_fred_zscore`）を
# leave-out で測り直した（base=既定−6本 vs 既定）。**既定は変更していない**——4検定とも
# Bonferroni α=0.0125 を通らず、除外を正当化する有意な悪化も無かったため:
#   M-2 rank-IC +0.0041 (p=0.562) / M-2 売り側 −0.0068 (p=0.270) /
#   M-6 rank-IC +0.0009 (p=0.714) / M-6 売り側 +0.0023 (p=0.070)
# strict 母集団は 67ヶ月・91,482サンプルで不変（外してもサンプルは1行も増えない）。
#
# **判定規則（既定入りに対する非対称性）**: 昇格ゲートは「候補を足すか否か」の検定であり、
# 帰無仮説は「base のまま」に置かれる。これを既定入りの特徴量へそのまま当てると帰無が反転し
# 「残す根拠」を要求する形になるため、スクリプトの `keep as option only` という verdict 文字列を
# 既定からの除外と読み替えてはならない。**既定を減らす向きの変更も、増やす向きと同じく
# 補正後 α を通る実測を要する**（#358 の「全選択肢を既定 ON・過剰選択は BIC/正則化が抑える」
# 方針を、検出力の低い非有意結果で崩さないため）。例外は、**昇格ゲートで棄却済みの系列**が既定に残っていたとき:
# 「悪くならない」の幅を測る前に固定して確かめれば外せる（ADR-0028 の 2026-12-25 の追記・#1573）。
#
# **M-2 の点差に関する注意（Issue #457）**: leave-out 用法では base と with_cand で特徴量の
# **列順**が変わる（抜いた6本が末尾へ回る）。XGBoost は `random_state=42` 固定でも列順に依存
# するため、同一集合・順序違いだけで rank-IC が 0.0014 動く実測がある。M-6（ElasticNet）は
# 順序不変（同一集合の再実行で差 0.0001）なので、leave-out の解釈は M-6 側を主に読む。
# 候補追加という本来の用法では共通部分の順序が保たれるため、この交絡は起きない。
DEFAULT_MACRO_FEATURES = [o["value"] for o in MACRO_FEATURE_OPTIONS
                          if o["value"] not in _STRICT_TRUNCATED_FEATURES
                          and o["value"] not in _PENDING_EVAL_FEATURES
                          and o["value"] not in _GATE_REJECTED_FEATURES]

# M-2 / M-6 の既定のマクロ特徴量（#1573。M-4・M-5・M-7 と S2 も、この 2 つの既定を借りる）。上の M-1 の既定と違うのは、
# 履歴の短い社債スプレッド 2 列を残すこと（M-2・M-6 は欠けた値のある行を捨てないので、外す理由が無い）。
# 並びは選択肢の順のまま（M-2 は列順に依存する・#457）。
M2_M6_DEFAULT_MACRO_FEATURES = [o["value"] for o in MACRO_FEATURE_OPTIONS
                                if o["value"] not in _PENDING_EVAL_FEATURES
                                and o["value"] not in _GATE_REJECTED_FEATURES]


# ── 価格行動系特徴量定義（Issue #317・#364 で M-2/M-3 共有化）────────────────────
# stock_price_weekly（close_last/volume_sum・全履歴保持・分割調整済み）のみで構築する
# 銘柄固有の特徴量。マクロ列（week t の「同時点」変化＝ファクター・エクスポージャー）とは
# 意味が異なる、銘柄固有の遅行特徴量（academic factor model のモメンタム/リバーサル/ボラ
# 特徴量と同じ扱い）。M-3（DLM・macro_dlm）と M-2（GBDT・macro_gbdt）が本定義を共有する。
_PX_RVOL_WINDOW   = 12   # 週次実現ボラ（対数リターン標準偏差）の窓（週）
_PX_VOLZ_WINDOW   = 12   # 出来高z-score の窓（週）
_PX_HIGH52_WINDOW = 52   # 52週高値判定の窓（週）
_PX_REV_WINDOW    = 4    # N週リバーサルの窓（週）

PRICE_FEATURE_OPTIONS = [
    {"value": "px_rvol",      "label": f"週次実現ボラティリティ（直近{_PX_RVOL_WINDOW}週の対数リターン標準偏差）"},
    {"value": "px_volz",      "label": f"出来高z-score（直近{_PX_VOLZ_WINDOW}週の自己相対）"},
    {"value": "px_high52dev", "label": f"{_PX_HIGH52_WINDOW}週高値からの乖離（対数）"},
    {"value": "px_rev4w",     "label": f"{_PX_REV_WINDOW}週リバーサル（過去{_PX_REV_WINDOW}週リターン）"},
]
# 既定は全選択（Issue #317・実データ検証済み）: 本番DB（3,600社規模）でのOOF比較で
# rank_ic mean +35%（0.0097→0.0131）・rank_ic std 半減（0.0572→0.0304・IC情報比率で約2.5倍）・
# long_short_spread 負→正転換（-0.0012→+0.0008）・hit_rate 0.45→0.59（コイン投げ以下→明確に上回る）
# の一貫した改善を確認した上でユーザー承認を得て全選択化。トレードオフ: px_high52dev の52週
# warmup により対象企業数は微減（実測 3,641→3,546社）。
DEFAULT_PRICE_FEATURES: list[str] = [o["value"] for o in PRICE_FEATURE_OPTIONS]


def build_price_features(px_rows: list, selected: list[str]) -> dict[str, list]:
    """1銘柄分の価格行動系特徴量を週インデックス整列で事前計算する（Issue #317・#364）。

    px_rows: StockPriceWeekly 由来の (trade_date, close_last, volume_sum) 行（trade_date昇順）。
    戻り値: {feature_name: [値|nan, ...]}（長さ=len(px_rows)）。各インデックス i の値は
    「i 番目の週までの情報で計算可能な既知値」（rolling の窓は i を含む過去 w 週）。M-3 は
    week (t-1) のインデックスを参照する遅行特徴量として、M-2 は snap_idx（スナップショット週）の
    既知値として利用する（いずれも未来を覗かない）。窓に満たない先頭や NaN の混入は nan
    （pandas rolling の min_periods=window により窓内が完全に揃わないと nan）。
    """
    if not selected:
        return {}
    closes = pd.Series(
        [r.close_last if r.close_last and r.close_last > 0 else np.nan for r in px_rows],
        dtype=float,
    )
    out: dict[str, list] = {}

    if "px_rvol" in selected or "px_rev4w" in selected:
        logret = np.log(closes / closes.shift(1))

    if "px_rvol" in selected:
        w = _PX_RVOL_WINDOW
        out["px_rvol"] = logret.rolling(window=w, min_periods=w).std(ddof=1).tolist()

    if "px_volz" in selected:
        w = _PX_VOLZ_WINDOW
        # 出来高列を落としてロードした行で px_volz を求めようとしたら即落とす（Issue #446）。
        # 番兵を欠測として扱うと全 nan の px_volz が黙って出来上がる＝壊れたのか薄いのかを
        # 後から区別できない。
        if px_rows and getattr(px_rows[0], "volume_sum", None) is _VOLUME_NOT_LOADED:
            raise ValueError(
                "px_volz には volume_sum が要る。load_data/load_weekly_prices_chunked を "
                "with_volume=True でロードすること（Issue #446）"
            )
        vols = pd.Series(
            [r.volume_sum if getattr(r, "volume_sum", None) and r.volume_sum > 0 else np.nan
             for r in px_rows],
            dtype=float,
        )
        roll_mean = vols.rolling(window=w, min_periods=w).mean()
        roll_std  = vols.rolling(window=w, min_periods=w).std(ddof=1).replace(0, np.nan)
        out["px_volz"] = ((vols - roll_mean) / roll_std).tolist()

    if "px_high52dev" in selected:
        w = _PX_HIGH52_WINDOW
        roll_max = closes.rolling(window=w, min_periods=w).max()
        out["px_high52dev"] = np.log(closes / roll_max).tolist()

    if "px_rev4w" in selected:
        w = _PX_REV_WINDOW
        out["px_rev4w"] = np.log(closes / closes.shift(w)).tolist()

    return out


# ── 日付 / 財務 helpers ────────────────────────────────────────────────────

def _add_days(date_str: str, days: int) -> str:
    d = datetime.strptime(date_str, "%Y-%m-%d")
    return (d + timedelta(days=days)).strftime("%Y-%m-%d")


def to_date_str(d) -> str | None:
    """date / datetime / str を "YYYY-MM-DD" へ正規化する（None・空は None）。"""
    if not d:
        return None
    return d.isoformat() if hasattr(d, "isoformat") else str(d)[:10]


def representative_snapshot_date(snap_dates) -> dict:
    """銘柄別スナップ日から producer の as-of 代表値を作る（Issue #417）。

    μ̂ は銘柄ごとに「その銘柄の最終週次バー」時点で計算される（`build_snapshots` の
    `is_current = (snap_idx == n - 1)`）。したがって as-of は本来 1 個の値ではない。
    ここを `max` で潰すと「最新の 1〜2 銘柄」が全体の as-of を名乗る
    （実測 2026-08-02: 2 銘柄 2026-07-31 / 3,677 銘柄 2026-07-13 → max は 19 日新しい嘘）。

    代表値は中央値（p50）を採る。偶数個は古い側（lower median）＝保守側へ寄せる。

    戻り値 `{"snapshot_date": p50, "snapshot_date_min": 最古, "snapshot_date_max": 最新,
    "n_stale": 代表値より古い銘柄数}`。入力が空なら日付 3 つとも None・n_stale=0。
    """
    ds = sorted(s for s in (to_date_str(d) for d in snap_dates) if s)
    if not ds:
        return {"snapshot_date": None, "snapshot_date_min": None,
                "snapshot_date_max": None, "n_stale": 0}
    p50 = ds[(len(ds) - 1) // 2]
    return {
        "snapshot_date":     p50,
        "snapshot_date_min": ds[0],
        "snapshot_date_max": ds[-1],
        "n_stale":           sum(1 for s in ds if s < p50),
    }


def tradable_snapshot_asof(db, pairs) -> dict:
    """producer の代表 as-of を「今買える社」だけで作る（#780）。

    producer は廃止・価格停止の社にも各社の最終週次バー時点の「現在の」μ̂ を付けて保存する
    （読み手の推奨・売却はそれぞれ tradable な母集団へ絞り、分析タブの結果表は
    `tradable_results` で絞るので、μ̂ の行そのものは無害・#806）。
    しかし as-of は保存時に全行から作るため、M-6 で `n_stale=113` の大半がもう売買されて
    いない社だった＝朝の鮮度カードと売却画面の as-of 行が鮮度の問題を表していなかった。
    社ごとのスナップ日は保存していないので、絞れるのはここ（保存時）だけ。

    `pairs` は `(edinet_code, snap_date)` の列。除く社は `database.non_tradable_codes`
    （`tradable_filters` の否定）で、判定を書き写さない。

    **全社が除かれたとき**（価格収集そのものが `PRICE_STALE_ALERT_BDAYS` 超止まった）は全社で
    代表させる。空のまま返すと as-of が None になり、画面は「未蓄積」と出すが、本当の状態は
    「古い」——古さが見える方を採る。
    """
    from database import non_tradable_codes

    pairs = list(pairs)
    excluded = non_tradable_codes(db)
    kept = [d for ec, d in pairs if ec not in excluded]
    if (not any(to_date_str(d) for d in kept)
            and any(to_date_str(d) for _, d in pairs)):
        logger.warning("代表 as-of: 買える社が1社も残らない（%d社すべて廃止・価格停止）。"
                       "全社で代表させる（価格収集の停止を疑う）", len(pairs))
        kept = [d for _, d in pairs]
    return representative_snapshot_date(kept)


def save_scores(db, replace, rows: list, asof: dict, label: str) -> tuple[int | None, str | None]:
    """予測を保存用の表へ全置換し、`(保存した行数, 失敗の理由)` を返す（どちらかは None）。

    予測を保存するモデルと、M-6 が一緒に書く売り専用の予測 S2 が共有する。`replace` は
    `database.replace_*_scores`、`asof` は `tradable_snapshot_asof` の戻り値、`label` はログに出す名前。

    **失敗しても例外は出さない**（計算し終えた結果を捨てずに返すため）。代わりに必ず次の 2 つをする:
      - `db.rollback()`。しないとセッションが壊れたままで、直後の読み取り（`tradable_results`）が落ち、
        計算した結果ごと失われる
      - 理由をログへ書いて返す。モデルは応答の `persist_error` に載せる。画面は「保存できなかった」と出し、
        バッチ（`nightly_scores`・`hyperparameter_search`）は失敗にする。握りつぶすと、表は前回のままなのに
        成功に見える

    探索と画面の既定の実行（`database.tuning_dry_run()`）では、replace 側が何も書かずに 0 を返す。
    """
    try:
        n = replace(db, rows, asof.get("snapshot_date"),
                    snapshot_date_min=asof.get("snapshot_date_min"), n_stale=asof.get("n_stale"))
    except Exception as e:   # noqa: BLE001 — 理由は呼び手が応答へ載せる
        db.rollback()
        reason = f"{type(e).__name__}: {e}"[:300]
        logger.warning("%s を保存できなかった: %s", label, reason, exc_info=True)
        return None, reason
    return n, None


def save_raw_items(db, replace, raw_items: list, asof: dict, label: str) -> str | None:
    """`execute()` の全社の予測（`mu_raw` と予測の幅 `r1`）を保存し、失敗したらその理由を返す（成功は None）。

    M-2・M-6・M-7 が共有する。引数と失敗の扱いは `save_scores` と同じ。
    """
    rows = [{"edinet_code": it["edinet_code"], "mu": it["mu_raw"], "r1_prime": it.get("r1")}
            for it in raw_items]
    return save_scores(db, replace, rows, asof, label)[1]


def tradable_results(db, items) -> tuple[list, dict]:
    """分析タブが返す `results` を「今買える社」だけへ絞る（#806）。`(kept, excluded)` を返す。

    M 系の「現在」の μ̂ は社ごとに**その社の最終週次バー**で作るので、株価が止まった社は止まった
    日付のまま並ぶ（`build_snapshots` の `is_current`）。線形の M-6 ではその日付のマクロ値が全社共通の
    定数として μ̂ を押し上げ、上位30のうち23社が廃止社だった。OOF rank-IC が検証したのは同じ月の中の
    順位なので、日付の違う社を混ぜた表は検証の外にある＝除外は表示を検証された使い方へ戻す修正。

    **永続化の後に掛ける**: 保存する μ̂（`*_scores`）は全社のまま（読み手が各自の母集団で絞る・#780）。

    `excluded = {"delisted": 件数, "stale": 件数, "illiquid": 件数, "pro_market": 件数,
    "unadjusted_split": 件数, "foreign_currency": 件数, "fallback": bool}`（応答の `untradable_excluded`）。
    画面はこれを1行で出す（黙って消さない）。判定は `database.non_tradable_breakdown`
    （＝ `non_tradable_codes` の内訳）で、書き写さない。並び順は保つ。

    **全社が除かれたとき**は `tradable_snapshot_asof` と同じく全社を返して警告する
    （空の表は「予測できる社が無い」に見えるが、本当の状態は価格収集の停止）。
    """
    from database import non_tradable_breakdown

    items = list(items)
    why = non_tradable_breakdown(db)
    gone = set().union(*why.values())
    kept = [it for it in items if it.get("edinet_code") not in gone]
    excluded = {reason: sum(1 for it in items if it.get("edinet_code") in codes)
                for reason, codes in why.items()}
    excluded["fallback"] = False
    if items and not kept:
        logger.warning("分析結果: 買える社が1社も残らない（%d社すべて廃止・価格停止）。"
                       "全社を返す（価格収集の停止を疑う）", len(items))
        kept = items
        excluded["fallback"] = True
    return kept, excluded


def saved_mu_ranking(db, plugin_name: str) -> dict | None:
    """保存済みの μ̂ を「今買える社」に絞り、高い順に並べる＝画面の買い候補の並び（読むだけ）。

    分析画面と朝の画面の一覧（`/api/plugins/{name}/saved`・ADR-0072）と、売り候補ランキングの「買い候補の社には
    売却を付けない」（ADR-0088）が共有する。書き写すと、画面の買い候補と、売却から外す社がずれる。

    Returns: `{"rows": [{"edinet_code", "mu"}], "excluded", "saved_at"}`。保存済みの μ̂ が無ければ None。
    """
    from database import get_producer_saved

    got = get_producer_saved(db, plugin_name) or {}
    items = [{"edinet_code": ec, "mu": v} for ec, v in (got.get("mu") or {}).items() if v is not None]
    if not items:
        return None
    kept, excluded = tradable_results(db, items)
    return {"rows": sorted(kept, key=lambda r: r["mu"], reverse=True), "excluded": excluded,
            "saved_at": got.get("saved_at")}


def month_end_indices(dates: list) -> list[int]:
    """週次足の日付列（昇順・'YYYY-MM-DD'）から、各月の最後の足の位置を返す。

    スナップショットの月末はこの位置で決まる。`build_snapshots` と時点再現の乖離率
    （`sector_gap_asof`・#626）が共有する——片方だけ月末の定義を変えると、パネルの行と
    その行に付ける gap_ratio が別の日付の株価を見る。
    """
    n = len(dates)
    if n == 0:
        return []
    return [i for i in range(n - 1) if dates[i][:7] != dates[i + 1][:7]] + [n - 1]


def _find_applicable_fin(fin_recs: list, snap_date: str):
    """snap_date より FINANCIAL_LAG_DAYS 前以前に period_end がある最新の財務レコードを返す。"""
    result = None
    for fr in fin_recs:
        if not fr.period_end:
            continue
        pe = fr.period_end
        pe_str = pe.isoformat() if hasattr(pe, "isoformat") else str(pe)[:10]
        if _add_days(pe_str, FINANCIAL_LAG_DAYS) <= snap_date:
            result = fr
    return result


# ── マクロ helpers ─────────────────────────────────────────────────────────

def _macro_from_cache(
    by_series: dict[str, dict[str, float]],
    ref_date: str,
    feature_names: list[str],
    window_days: int = 30,
    zscore_years: int = 5,
) -> dict[str, float | None]:
    """プリロード済みマクロデータから特徴量を計算（DB クエリなし）。"""
    from datetime import date as _date, timedelta as _td
    ref = _date.fromisoformat(ref_date)
    win_start = (ref - _td(days=window_days)).isoformat()
    result: dict[str, float | None] = {}

    for fname in feature_names:
        if fname not in _MACRO_MAP:
            result[fname] = None
            continue
        scode, ttype = _MACRO_MAP[fname]
        date_close = by_series.get(scode, {})
        if not date_close:
            result[fname] = None
            continue

        current_vals = [v for d, v in date_close.items() if win_start <= d <= ref_date]
        if not current_vals:
            past = sorted((d, v) for d, v in date_close.items() if d <= ref_date)
            if not past:
                result[fname] = None
                continue
            current_vals = [past[-1][1]]
        current_avg = statistics.mean(current_vals)

        if ttype == "yoy":
            from datetime import timedelta as _td2
            ref_1y = ref - _td2(days=365)
            p_s = (ref_1y - _td2(days=window_days)).isoformat()
            p_e = (ref_1y + _td2(days=window_days)).isoformat()
            prev_vals = [v for d, v in date_close.items() if p_s <= d <= p_e]
            if not prev_vals:
                # 低頻度系列（四半期=92日間隔等）は前年同期 ±window に点が無い（Issue #379）。
                # current 側（L233-239）と対称に「p_e 以前の直近点」へフォールバックする。
                # 古すぎる点で yoy が無意味化しないよう _YOY_PREV_FLOOR_DAYS で下限を切る。
                floor = (ref_1y - _td2(days=_YOY_PREV_FLOOR_DAYS)).isoformat()
                past = sorted((d, v) for d, v in date_close.items() if floor <= d <= p_e)
                if not past:
                    result[fname] = None
                    continue
                prev_vals = [past[-1][1]]
            prev_avg = statistics.mean(prev_vals)
            result[fname] = (current_avg - prev_avg) / prev_avg if prev_avg else None

        elif ttype == "zscore":
            from datetime import timedelta as _td3
            hist_start = (ref - _td3(days=zscore_years * 366)).isoformat()
            all_vals = [v for d, v in date_close.items() if hist_start <= d <= ref_date]
            if len(all_vals) < _ZSCORE_MIN_PTS:
                # 低頻度系列（IMF WEO=年2回）は5年窓に _ZSCORE_MIN_PTS 点が構造的に入らない
                # （実測5点・Issue #379）。窓を「直近 _ZSCORE_MIN_PTS 点」へ切り替えて点数を
                # 確保する（＝低頻度ほど実効窓が伸びる）。全履歴でも足りなければ
                # _ZSCORE_MIN_PTS_SPARSE 点まで許容し、それ未満のみ None。
                past = sorted((d, v) for d, v in date_close.items() if d <= ref_date)
                if len(past) >= _ZSCORE_MIN_PTS:
                    all_vals = [v for _, v in past[-_ZSCORE_MIN_PTS:]]
                elif len(past) >= _ZSCORE_MIN_PTS_SPARSE:
                    all_vals = [v for _, v in past]
                else:
                    result[fname] = None
                    continue
            mu = statistics.mean(all_vals)
            sigma = statistics.stdev(all_vals) if len(all_vals) > 1 else 0.0
            result[fname] = (current_avg - mu) / sigma if sigma else None

    return result


# ── 実現ボラ ───────────────────────────────────────────────────────────────

def _realized_vol(price_rows: list, ref_date: str, weeks: int = 52) -> float | None:
    """ref_date 直前 weeks 週の実現ボラティリティ（年率）を返す。リークなし。"""
    eligible = [(r.trade_date, r.close_last)
                for r in price_rows
                if r.trade_date <= ref_date and r.close_last and r.close_last > 0]
    if len(eligible) < 4:
        return None
    recent = eligible[max(0, len(eligible) - weeks - 1):]
    if len(recent) < 4:
        return None
    log_rets = [
        math.log(recent[i][1] / recent[i - 1][1])
        for i in range(1, len(recent))
        if recent[i - 1][1] > 0
    ]
    if len(log_rets) < 3:
        return None
    return statistics.stdev(log_rets) * math.sqrt(52)


def _vol_index(price_rows: list) -> tuple[list, list] | None:
    """同じ社の `_realized_vol` を多くの ref_date で呼ぶための下ごしらえ（#1042）。

    株価が正の行と、その日付の列を返す。日付順でなければ None（呼び出し側は素の
    `_realized_vol` へ倒す——`_realized_vol` は並びの順で直近の行を取るので、並べ直すと値が変わりうる）。
    """
    eligible = [r for r in price_rows if r.close_last and r.close_last > 0]
    dates = [r.trade_date for r in eligible]
    if any(a > b for a, b in zip(dates, dates[1:])):
        return None
    return eligible, dates


def _realized_vol_indexed(index: tuple[list, list], ref_date: str, weeks: int = 52) -> float | None:
    """`_realized_vol` と同じ値を、ref_date 以前の直近 weeks+1 行だけを渡して速く得る（#1042）。

    式は `_realized_vol` のまま（書き写さない）。日付順の行では ref_date 以前の行が先頭からの連続になるので、
    二分探索で切り出した直近の行を渡せば、全期間を走査したときと同じ行が使われる。
    """
    eligible, dates = index
    hi = bisect.bisect_right(dates, ref_date)
    return _realized_vol(eligible[max(0, hi - weeks - 1):hi], ref_date, weeks)


# ── 1プロセス内で execute を複数回まわすときの共有スナップショットキャッシュ（Issue #298）──
# load_data/preload_macro/build_snapshots はいずれもモデルのハイパーパラメータに依存しない
# 重い処理（DB全件ロード・特徴量スナップショット構築）で、構造パラメータ
# （fin_features/macro_features/use_momentum/min_coverage 等）が同じなら結果が完全に一致する
# （実測: 1回あたり load_data 約23〜33秒 + build_snapshots 約25秒）。
# database.tuning_dry_run() と対になる contextvars.ContextVar パターンで、明示的に包んだ
# ブロックの中だけ有効なプロセス内メモリキャッシュ（DB永続化なし）を提供する。
#
# 利用者は2つ:
#   - ハイパーパラメータ探索（plugins/tuning.py の search()・Issue #298/#304）。各候補を
#     execute_plugin() でフル実行するため、候補数だけ同じロードが繰り返される。
#   - 夜間スコア更新バッチ（nightly_scores.py・Issue #443）。1プロセスで複数の producer を
#     順に回すため、モデルを増やすと週次127万行の再ロードが線形に増え、Supabase の
#     Egress 上限（5GB/月）を圧迫する。
#
# 通常の API 実行（/api/plugins/{name}/run）はこのコンテキストが未設定（None）のため
# 常に従来通りフル計算する（キャッシュは明示的に包んだ場合のみ・副作用が漏れ出さない）。

_CACHE_MAXSIZE = 8

# **`build_snapshots` だけは1エントリが約 1.7GB**（2026-09-01 実測・#584）。`min_coverage` が
# 変わるたびに断面が作り直されるので、上限8では 0.3/0.5/0.7 の3ぶん＝約 5GB が同時に常駐し、
# 8GB のマシンが詰む。実走では **`[13/288]`（min_coverage 0.7 の最初）の直後から 156分間
# 1件も進まなくなった**——CPU は 39% で余っており、枯れていたのはメモリだった。
#
# 1 で足りる理由: 探索では `min_coverage` が**外側ループ**なので、古い断面へ戻ることがない。
# 夜間バッチ（`nightly_scores`・#443）と `model_comparison` は**全モデルで同一の断面**を使う
# ため、そもそもエントリを1つしか作らず、この上限の影響を受けない。
#
# 他の namespace は軽いので 8 のまま（実測: `cv_by_selected_features` は8エントリで 8MB、
# `preload_macro` は 1MB）。**上限は「1エントリの大きさ」で決まる**ので、名前空間ごとに持つ。
_CACHE_MAXSIZE_BY_NS: dict[str, int] = {"build_snapshots": 1}

_shared_cache: contextvars.ContextVar = contextvars.ContextVar("_shared_cache", default=None)


class _BoundedCache:
    """コンテキスト内専用の簡易 LRU（辞書/リスト引数を含むキーは hashable 化済み前提）。

    maxsize 超過時は最も長く使われていないエントリを追い出す。標準ライブラリの
    functools.lru_cache は引数が辞書/リスト（hashable でない）だと使えないため、
    呼び出し側でキーを正規化（id()・tuple 化）した上でこのクラスに渡す設計。
    """

    def __init__(self, maxsize: int = _CACHE_MAXSIZE):
        # 0 以下を許すと get_or_compute の追い出しが空の辞書を回して止まらない。
        self._maxsize = max(1, int(maxsize))
        self._data: OrderedDict = OrderedDict()

    def get_or_compute(self, key: Any, compute) -> Any:
        if key in self._data:
            self._data.move_to_end(key)
            return self._data[key]
        # **compute() の前に空きを作る**（#584）。作ってから捨てる順序だと、compute 中は
        # 常に maxsize+1 エントリぶんが同時に存在する——1エントリ 1.7GB の build_snapshots
        # では、上限をいくつにしても peak が下がらない（実測: 8→2 で 4,908→4,645MB の
        # わずか 5% 減）。ピークを決めるのは上限そのものではなく「同時に生きている数」。
        while len(self._data) >= self._maxsize:
            self._data.popitem(last=False)
        value = compute()
        self._data[key] = value
        self._data.move_to_end(key)
        return value


# キャッシュ名前空間の一覧。load_data/preload_macro/build_snapshots は本モジュール内の
# 専用ラッパー（下記）が直接 _shared_cache から引く。load_prices/load_macro_levels
# （M-3・plugins/macro_dlm.py）と cv_by_selected_features（M-1・plugins/macro_risk_return.py）
# は `shared_cache_get_or_compute` 経由で他モジュールから使う汎用名前空間（Issue #304）。
# fin_fill は M-2 / M-6 の空欄を 0 で埋めた財務の写し（`apply_fin_fill`・#983）。
# value_sources は M-2 / M-6 の割安の指標を各月末の株価で計算する材料（`value_sources_for`・#1420）。
_CACHE_NAMESPACES = (
    "load_data", "preload_macro", "build_snapshots",
    "load_prices", "load_macro_levels",
    "cv_by_selected_features", "fin_fill", "value_sources",
)


@contextmanager
def shared_snapshot_cache():
    """このブロック内ではハイパーパラメータに依存しない重い処理の結果をキャッシュする。

    利用者はハイパーパラメータ探索（plugins/tuning.py の search()）と夜間スコア更新バッチ
    （nightly_scores.py・Issue #443）の2つ。load_data/preload_macro/build_snapshots
    （Issue #298・M-1/M-2/M-6 共有）に加え、M-3 の load_prices/load_macro_levels
    （plugins/macro_dlm.py）・M-1 の BIC選択結果に紐づく CV 結果（cv_by_selected_features・
    plugins/macro_risk_return.py）も同じコンテキストで管理する（Issue #304・モジュールを
    またぐ利用は `shared_cache_get_or_compute` 経由）。ブロックを抜けるとキャッシュは破棄され、
    以後の呼び出し（次回の探索・通常の API 実行）には一切影響しない。

    **キャッシュが正しいのは「ブロック中に DB の中身が変わらない」ときだけ**。同じ db
    セッションに対して load_data の結果は不変という前提を置いている（探索は読むだけ、
    夜間バッチは producer が自分の出力テーブルへ書くだけで、キャッシュ対象の入力
    （株価・財務・マクロ）は書き換えない）。収集と同じプロセスで包んではいけない。
    """
    token = _shared_cache.set({
        ns: _BoundedCache(_CACHE_MAXSIZE_BY_NS.get(ns, _CACHE_MAXSIZE))
        for ns in _CACHE_NAMESPACES})
    try:
        yield
    finally:
        _shared_cache.reset(token)


def shared_cache_get_or_compute(namespace: str, key: Any, compute) -> Any:
    """`shared_snapshot_cache()` の名前空間付きキャッシュへ汎用アクセスする（Issue #304）。

    macro_snapshots.py 外のモジュール（plugins/macro_dlm.py の load_prices/load_macro_levels・
    plugins/macro_risk_return.py の BIC選択結果に紐づく CV 結果）が、load_data 等と同じ
    contextvars パターンを再利用するための公開ヘルパー。`shared_snapshot_cache()` コンテキスト
    外（通常の API 実行）では常に `compute()` を実行しキャッシュしない。namespace は
    `_CACHE_NAMESPACES` に定義済みのもののみ有効（未定義は KeyError）。
    """
    cache = _shared_cache.get()
    if cache is None:
        return compute()
    return cache[namespace].get_or_compute(key, compute)


def _cached_or_computed(cache: "_BoundedCache", key: Any, compute, label: str) -> Any:
    """`get_or_compute` のラッパ。**キャッシュから返ったときだけ**進捗へ1行出す（#545）。

    ヒットすると重い段が丸ごと飛ぶため、進捗は件数ゼロのまま次の段へ移る。それを黙って
    やると画面では「0件のまま終わった」と見分けがつかない（探索の2回目以降は毎回これに
    なる）ので、復元したことを明示する。ミス時は `compute` 側のループが進捗を出す。
    """
    computed: list[bool] = []

    def _compute():
        computed.append(True)
        return compute()

    result = cache.get_or_compute(key, _compute)
    if not computed:
        progress.emit(f"{label}: キャッシュから復元")
    return result


# ── データロード ───────────────────────────────────────────────────────────

# 週次株価ロードのチャンクサイズ（edinet_code を N 社ずつ IN 句で分割・Issue #311）。
# stock_price_weekly は本番で ~95万行あり、単一クエリ（全件 .all()）で取ると Supabase
# pooler 経由で statement_timeout(2min) 超過・大結果セットで接続破損（lost synchronization）を
# 起こす。500社/チャンクなら各クエリが PK インデックス（edinet_code, week_start）で数秒完了し、
# 全件でも実測 ~30秒で安定完走する（単発は失敗）。
_WEEKLY_LOAD_BATCH = 500
_WEEKLY_PX = namedtuple("_WeeklyPX", "trade_date close_last volume_sum")

# `with_volume=False` でロードした行の volume_sum に入れる番兵（Issue #446）。
# **None にしない**——`build_price_features` の欠測扱い（nan）と区別できず、出来高z-score が
# 全 nan になっただけの状態を「データが薄い」と誤読する。#438 の「静かな固定」と同型の罠なので、
# 未ロードは値ではなく状態として持ち、参照されたら例外にする。
_VOLUME_NOT_LOADED = object()


def load_weekly_prices_chunked(db, batch: int = _WEEKLY_LOAD_BATCH,
                               with_volume: bool = True) -> dict:
    """stock_price_weekly を企業単位のチャンクに分割ロードし {edinet_code: [_WeeklyPX,...]}
    を返す（各社リストは trade_date 昇順）。Issue #311。

    edinet_code の一覧は companies から取る（週次株価の edinet_code は companies の部分集合＝
    孤立コード無しを実測確認済み。行数が全件 count と一致）。各チャンクは
    `WHERE edinet_code IN (...) ORDER BY edinet_code, trade_date` で PK インデックスを使う。
    `load_data`（M-3 以外の予測モデルほか）・M-3（`macro_dlm.load_prices`）・M-7 の出来高の系列が共用する
    唯一の週次ローダー。

    volume_sum は価格行動系特徴量の `px_volz`（出来高z-score・Issue #317）**だけ**が読む。
    本番実測で 1,282,436 行 × 12.1MB/回の Egress を占めるため、`px_volz` を選んでいない
    呼び出し（M-1 は price_features 非対応・M-2/M-6 は既定 OFF）は `with_volume=False` で
    列ごと落とす（Issue #446・無料枠 5GB/月に対し夜間バッチ1回 86MB のうち 14%）。

    **全件ではなく差分で引く（#480・ADR-0036）。** 毎晩 1,282,436 行を引き直していたが増分は
    約4,400行＝転送の 99.7% が不変データの再送だった。`weekly_price_cache` が run 間の永続
    キャッシュを持ち、ここは「DB から何を引くか」だけを担う。戻り値の契約（各社 trade_date
    昇順・`_WeeklyPX`・番兵）はキャッシュ経由でも素通しでも同一。`FINAPP_WEEKLY_CACHE=0` で
    従来のフルロードへ戻せる（そのときは指紋クエリすら発行しない＝1文も変わらない）。
    """
    import weekly_price_cache as wpc
    from database import Company, StockPriceWeekly

    def _fetch(since):
        """since 以降（None なら全件）を {edinet_code: [_WeeklyPX,...]} で返す。"""
        codes = [c[0] for c in db.query(Company.edinet_code).all()]
        # plain dict + setdefault（defaultdict にしない）: 消費側は .get()/.items()/.values() か
        # 存在キー前提の [] アクセスのみで、欠損キーの暗黙生成に依存しない（従来の M-3 は plain dict）。
        prices_by_co: dict[str, list] = {}
        cols = [StockPriceWeekly.edinet_code, StockPriceWeekly.trade_date,
                StockPriceWeekly.close_last]
        if with_volume:
            cols.append(StockPriceWeekly.volume_sum)
        for i in range(0, len(codes), batch):
            progress.emit("週次株価をロード", i, len(codes), every=progress.EVERY_CHUNKS)
            chunk = codes[i:i + batch]
            q = db.query(*cols).filter(StockPriceWeekly.edinet_code.in_(chunk))
            if since is not None:
                # 高水位は **week_start**（PK 第2列）。`trade_date` は週内最終営業日で PK に
                # 含まれず nullable ＝範囲スキャンの索引条件に入らない。かつ、この条件は
                # `edinet_code IN (...)` の**中に**足すこと——week_start 単独では PK の先頭列に
                # ならず seq scan になり、チャンク分割の意味が消える。
                q = q.filter(StockPriceWeekly.week_start >= since)
            rows = q.order_by(StockPriceWeekly.edinet_code,
                              StockPriceWeekly.trade_date).all()
            # 行の幅で分岐せず **要求した列で** 決める。DB をモックするテストは cols に関わらず
            # 4要素の行を返すため、`for ec, td, cl in rows` と書くと本物だけ通ってモックが落ちる。
            for row in rows:
                vs = row[3] if with_volume else _VOLUME_NOT_LOADED
                prices_by_co.setdefault(row[0], []).append(_WEEKLY_PX(row[1], row[2], vs))
        progress.emit("週次株価をロード", len(codes), len(codes))
        return prices_by_co

    # ワイヤ形式は **素のタプル**。namedtuple ごと pickle すると `_VOLUME_NOT_LOADED`（object()）
    # の同一性が round-trip で壊れ、`is` 判定が False になる＝px_volz が ValueError を投げずに
    # 全 nan を返す「静かな故障」（#438/#446 が番兵で潰した罠）がキャッシュ経由で復活する。
    # 番兵の再付与はここで行い、キャッシュ層には行の型を一切知らせない。
    # trade_date は intern する: 1,282,436 行に対し distinct な日付は約1,500個しかなく、
    # 同一オブジェクトにしておくと pickle が memo 参照にまとめてファイルが大幅に縮む。
    def _to_wire(r):
        td = sys.intern(r.trade_date) if isinstance(r.trade_date, str) else r.trade_date
        return (td, r.close_last, r.volume_sum) if with_volume else (td, r.close_last)

    def _from_wire(t):
        return _WEEKLY_PX(t[0], t[1], t[2] if with_volume else _VOLUME_NOT_LOADED)

    return wpc.load_incremental(
        db, with_volume=with_volume, fetch=_fetch, to_wire=_to_wire,
        from_wire=_from_wire, trade_date_of=lambda r: r.trade_date,
    )


# ── 行の基準の切替（#424 子2・ADR-0051 決定3）────────────────────────────────
# 学習パネルが読む VIEW を選ぶ。`annual` は通期の行だけ（`financial_metrics`）、`with_ttm` は
# 通期＋TTM 行（`financial_metrics_with_ttm`）。**既定は `annual`** ＝この切替を入れても、
# 画面・推薦・夜間スコアの結果は 1 つも変わらない。
#
# **プラグインの param にしない。** param は `params_schema()` がそのまま UI のフォームになり、
# 誰でも本番の実行で TTM を選べてしまう。M-2 / M-6 は実行すると μ̂ を本番の表へ保存し
# `sell_ranking` がそれを読むので、昇格ゲート（子3）を通る前の値が本番へ出る。
FIN_ROW_SOURCES = ("annual", "with_ttm")
_fin_rows: contextvars.ContextVar = contextvars.ContextVar("_fin_rows", default="annual")


@contextmanager
def use_fin_rows(source: str):
    """このブロック内で学習パネルが読む行の基準を選ぶ（`annual` / `with_ttm`）。

    **`with_ttm` の内側では producer スコアの永続化を止める**（`database.tuning_dry_run`）。
    測るために TTM で回した結果が `macro_gbdt_scores` / `macro_enet_scores` を上書きすると、
    本番の売りランキングが「測定用の断面で作られた μ̂」を読む——どの値ももっともらしいので
    エラーは出ない（#509 と同型）。

    **`shared_snapshot_cache()` の内側で基準を変えることは禁止する。** 断面キャッシュの上限は
    1 で、M-1 の CV キャッシュ（`cv_by_selected_features`）は `id(samples_by_ym)` をキーに
    している。解放されたオブジェクトの id は再利用されうるので、切替の前の結果が返りうる。
    """
    if source not in FIN_ROW_SOURCES:
        raise ValueError(f"未知の行の基準: {source!r}（{FIN_ROW_SOURCES} のどれか）")
    if _shared_cache.get() is not None and source != _fin_rows.get():
        raise RuntimeError(
            "shared_snapshot_cache() の内側で行の基準を変えられない"
            "（キャッシュが前の基準のパネルを返しうる）。外側で use_fin_rows() を張ること")
    from database import tuning_dry_run
    token = _fin_rows.set(source)
    try:
        if source == "annual":
            yield
        else:
            with tuning_dry_run():
                yield
    finally:
        _fin_rows.reset(token)


def current_fin_rows() -> str:
    """いま学習パネルが読む行の基準。"""
    return _fin_rows.get()


def fin_rows_model() -> tuple:
    """いまの行の基準で読む ORM と並び順 `(model, order_by)` を返す。

    **基準 → VIEW の対応はここだけに置く**（`load_data` と検証スクリプトの
    `candidate_bakeoff._load_financials` が共有する）。検証スクリプトが `FinancialMetric` を
    直に読んでいた間は、`use_fin_rows("with_ttm")` で包んでも**黙って通期だけを測った**
    （#424 子3 で見つけた。どちらの基準でも妥当なパネルができるので例外は出ない）。

    並びを一つに決める理由: `_find_applicable_fin` は period_end 昇順の前提で「最後の行」を
    選ぶ。通期＋TTM では同じ社の行が 2 つの基準から来るので、同じ period_end で並びが
    揺れると run ごとに選ばれる行が変わりうる（id まで入れれば完全に決まる）。
    """
    from database import FinancialMetric, FinancialMetricWithTTM
    if current_fin_rows() == "annual":
        return FinancialMetric, [FinancialMetric.edinet_code, FinancialMetric.period_end]
    m = FinancialMetricWithTTM
    return m, [m.edinet_code, m.period_end, m.id]


def _fin_columns_by_period(db, fields) -> dict[tuple[str, str], tuple]:
    """いまの行の基準の VIEW から {(edinet_code, period_end の ISO): fields の順の値} を引く（読み取りのみ）。

    `_FinRow` に入れない列を、断面の行へ後から突き合わせるための読み口（0 埋めの判定・E/P・割安の指標の材料・
    時価総額）。**断面と同じ基準で読む**——通期だけを読んでいた間は、`use_fin_rows("with_ttm")` の TTM 行が
    どれとも突き合わず、E/P が空欄になって 1 行残らず断面から落ちていた（例外は出ない・#1444）。
    通期の行と TTM 行の期末は重ならない（同じ社の通期の期末と半期の期末）。
    """
    model, _order = fin_rows_model()
    rows = db.query(model.edinet_code, model.period_end, *[getattr(model, f) for f in fields]).all()
    return {(r[0], to_date_str(r[1])): tuple(r[2:]) for r in rows if r[1]}


def load_data(db, with_volume: bool = True) -> tuple:
    """Company / FinancialMetric / StockPriceWeekly を一括ロード。

    shared_snapshot_cache() コンテキスト内では (id(db), with_volume, 行の基準) 単位で結果を
    キャッシュし、2回目以降の呼び出しは DB へ再クエリしない（Issue #298）。探索中は
    同一 db セッションに対して結果は不変という前提。コンテキスト外では常にフル計算する。

    with_volume: 週次の `volume_sum` を引くか。`px_volz` を選んでいる呼び出しだけ True に
    する（Issue #446）。**キャッシュキーに含める**——False でロードした結果を True の要求へ
    再利用すると `px_volz` が壊れる（番兵に当たって ValueError）。

    行の基準（`use_fin_rows`）も同じ理由でキーに含める——通期だけのパネルを「通期＋TTM」の
    要求へ再利用すると、**測っているつもりのものが入れ替わる**（こちらは例外が出ない）。
    """
    cache = _shared_cache.get()
    if cache is None:
        return _load_data_impl(db, with_volume)
    return _cached_or_computed(
        cache["load_data"], (id(db), with_volume, current_fin_rows()),
        lambda: _load_data_impl(db, with_volume), "財務・株価",
    )


def _load_data_impl(db, with_volume: bool = True) -> tuple:
    """load_data の実体（キャッシュなし・毎回フル計算）。

    financial_metrics は ORM 全列（97列）ではなく `FIN_LOAD_FIELDS` だけを引き、軽量な
    `_FinRow`（namedtuple）で返す（Issue #459）。**行の幅で分岐せず要求した列で決める**——
    DB をモックするテストは要求列に関わらず固定幅の行を返しうるため、位置展開にしておくと
    本物とモックのズレがテストで露見する（`load_weekly_prices_chunked` と同じ考え方）。

    読む VIEW は `use_fin_rows()` が決める。**引数ではなく ContextVar から読む**のは、
    呼び出し経路（M-1〜M-6・`macro_beta_inference`・`recommend_factor_premia`）のすべてに
    引数を通す必要が無く、テストの偽の `load_data` も壊れないため。

    `companies` は全列でも実測 0.5MB と小さいので絞らない（#446 の実測表）。
    """
    from database import Company
    # 読む VIEW と並び（id まで入れて一意に決める）は `fin_rows_model` が唯一の源。
    model, order = fin_rows_model()
    # 週次株価は単一クエリだと本番 pooler で timeout/接続破損するため分割ロード（Issue #311）。
    prices_by_co = load_weekly_prices_chunked(db, with_volume=with_volume)

    progress.emit("財務指標をロード")
    fin_cols = [getattr(model, f) for f in FIN_LOAD_FIELDS]
    fin_by_co: dict[str, list] = defaultdict(list)
    for row in db.query(*fin_cols).order_by(*order).all():
        rec = _FinRow(*row)
        fin_by_co[rec.edinet_code].append(rec)

    companies = {c.edinet_code: c for c in db.query(Company).all()}
    return prices_by_co, fin_by_co, companies


# ── 「無い」と確かめた財務の空欄を 0 で埋める（#950・#983）───────────────────────
# M-2 / M-6 の本番は、書類の実物で「無い」と確かめた空欄だけを 0 で埋めてから `build_snapshots` へ渡す。
# 無配の社は 1 株配当を「−」で載せ、R&D の無い社は「研究開発活動 該当事項はありません」と書く（2026-10-15 に
# 8 社ずつ確認・#950）。財務特徴量が 1 つでも空欄の行は捨てる規則なので、埋めないと無配・R&D の無い社が
# 丸ごと学習と予測から外れる（2026-10-17 の `momentum_gate --fin-fill` で 1,820 → 3,338 社・共通域で害なし）。
#
# **M-2 / M-6 で 1 つの値を共有する**（同じ断面・同じ fold で並べる契約・`macro_enet` の docstring）。
# M-1（`macro_risk_return`）は母集団が別物なので埋めない。`financial_metrics` VIEW は変えない＝factor premia・
# sector_ols など他の読み手には効かない（`PREPROCESS_VERSION` は上げない）。
# `scripts/momentum_gate` の分母と `Cond.fin_fill` の既定はこの値から取る（ゲートの「本番の構成」を書き写さない）。
FIN_FILL = True
# 埋める判定に使う生の値（VIEW は補正せずにそのまま出す）。`_FinRow` には入っていないので別に引く。
# `FIN_LOAD_FIELDS` に足さないのは、検証スクリプトのキャッシュ（`_FinRow` の形）を変えないため。
FIN_FILL_SOURCE_FIELDS = ("dps", "stock_price", "pl_rd_expenses", "pl_revenue")
# 埋める列（`fill_fin_blanks` が数える列）。
FIN_FILL_COLUMNS = ("rd_intensity", "div_yield")


def load_fill_sources(db) -> dict[tuple[str, str], tuple]:
    """埋める判定に使う生の値を {(edinet_code, period_end の ISO): FIN_FILL_SOURCE_FIELDS の順} で返す
    （#950・読み取りのみ）。行の基準は `use_fin_rows` に従う（`_fin_columns_by_period`）。
    """
    return _fin_columns_by_period(db, FIN_FILL_SOURCE_FIELDS)


def load_earnings_yields(db) -> dict[tuple[str, str], float]:
    """益利回り E/P を {(edinet_code, period_end の ISO): earnings_yield} で返す（#1082・読み取りのみ）。

    出どころは `financial_metrics` VIEW（TTM の基準では `financial_metrics_with_ttm`）の `earnings_yield`（#950・`(pl_eps ÷ stock_price) ÷ F`＝per と同じ F・
    赤字の行にも値が入る）。`_FinRow` に列を足さないのは `load_fill_sources` / `load_market_caps` と同じ理由
    （検証スクリプトのキャッシュの形を変えない）。値の無い行は入れない。
    """
    return {k: float(ey) for k, (ey,) in _fin_columns_by_period(db, ("earnings_yield",)).items() if ey is not None}


# ── PER → 益利回り E/P（#950・#1082）───────────────────────────────────────
# M-2 / M-6 の本番は、特徴量の `per` の列を `financial_metrics.earnings_yield`（`(pl_eps ÷ stock_price) ÷ F`・per と同じ F・
# 赤字の行にも値が入る）に差し替えてから `build_snapshots` へ渡す。per は赤字の行で空欄になり、財務特徴量が 1 つでも
# 空欄の行は捨てる規則なので、差し替えないと赤字の社が学習と予測から丸ごと外れる（2026-10-30 の
# `momentum_gate --earnings-yield` で共通域で害なし・ユーザー判断で両モデルとも採用）。**列の名前は `per` のまま**で、
# 値の向きは逆（大きいほど割安）。E/P の無い行は `per` も空欄にする（2 つの量を混ぜない）。M-1 には掛けない。
# `FIN_FILL` と同じく `scripts/momentum_gate` の分母と `Cond.earnings_yield` の既定はこの値から取る。
FIN_EARNINGS_YIELD = True


def swap_per_for_earnings_yield(fin_by_co: dict, ey: dict) -> tuple[dict, int, int]:
    """財務の写しの `per` を益利回り E/P に差し替える（#1082・#950）。戻り値は (写し, 差し替えた行数, per が空欄だった
    行のうち値が入った行数)。E/P の無い行は `per` を空欄にする（per だけ残すと 2 つの量が混ざる）。元の dict と行は
    書き換えない。
    """
    out: dict = {}
    n_swap = n_new = 0
    for ec, recs in fin_by_co.items():
        new_recs = []
        for rec in recs:
            v = ey.get((ec, to_date_str(rec.period_end)))
            if v is not None and rec.per is None:
                n_new += 1
            n_swap += 1
            new_recs.append(rec._replace(per=v))
        out[ec] = new_recs
    return out, n_swap, n_new


# ── 株価を使う指標を各月末の株価で計算する（#1420・ADR-0089）──────────────────────
# 過去の行の per（中身は E/P）・pbr・div_yield・nc_ratio は決算期末の株価で計算した値で、学習に使う月末から見ると
# 約 1.5〜15 か月古い。今日の断面だけは最新の株価で計算した値なので、そのまま使うと学習と予測で作り方がそろわない。
# M-2 / M-6（と、同じパネルを読む S2・M-7・M-4 の M-2 / M-6 のレグ）の本番は、学習の行も今日の断面も、その行の
# 月末の終値で計算した値を使う（2026-12-15 の計測で害なし・docs/prereg/value-asof.md）。**M-1 には掛けない**。
# False に戻すと保存済みの値（決算期末の株価）へ戻る。`FIN_FILL` と同じく `scripts/momentum_gate` の
# `Cond.value_asof` の既定はこの値から取る。`financial_metrics` VIEW は変えない（`PREPROCESS_VERSION` は上げない）。
VALUE_ASOF = True
VALUE_ASOF_FEATURES = ("per", "pbr", "div_yield", "nc_ratio")
# 作り直しの材料（株価を含まない列と、VIEW の分割補正の係数）。`stock_price` は読まない——後の株価が残った行が
# あるので（#1420・docs/GOTCHAS.md）、保存済みの株価との比では直さない。
VALUE_SOURCE_FIELDS = ("pl_eps", "bs_bps", "issued_shares", "bs_total_equity", "dps", "net_cash",
                       "split_factor", "split_shares_lag", "split_dps_lag")
ValueSource = namedtuple("ValueSource", VALUE_SOURCE_FIELDS)


def load_value_sources(db) -> dict[tuple[str, str], ValueSource]:
    """作り直しの材料を {(edinet_code, period_end の ISO): ValueSource} で返す（#1420・読み取りのみ）。

    出どころは断面と同じ行の基準の VIEW（`_fin_columns_by_period`）。株価に依らない列は生の値のまま出ており、分割の係数だけを
    `corporate_actions.view_basis` で当てる。`_FinRow` に列を足さないのは `load_market_caps` と同じ理由。
    """
    return {k: ValueSource(*v) for k, v in _fin_columns_by_period(db, VALUE_SOURCE_FIELDS).items()}


def value_sources_for(db) -> dict[tuple[str, str], ValueSource] | None:
    """`build_snapshots(value_sources=...)` へ渡す材料（#1420）。`VALUE_ASOF` が False なら None。

    呼ぶのは `production_fin_inputs` だけ（モデルと計測はそちらを呼ぶ・#1572）。

    **1 行も読めなければ止める**——空の表を渡すと全行が決算期末の株価の値のまま残り、切り替えたつもりで元の
    計算が続く。`per` の列は E/P で計算するので、`FIN_EARNINGS_YIELD` だけを外した構成も止める（PER と E/P が混ざる）。
    `shared_snapshot_cache()` の内側では db と行の基準ごとに 1 回だけ読む。毎回読むと、id で鍵を作る `build_snapshots` の
    キャッシュが M-2 と M-6・探索の候補ごとに外れる（`apply_fin_fill` と同じ）。
    """
    if not VALUE_ASOF:
        return None
    if not FIN_EARNINGS_YIELD:
        raise ValueError("VALUE_ASOF は per の列を益利回り E/P で計算する。FIN_EARNINGS_YIELD を外すときは VALUE_ASOF も"
                         "外してください（PER と E/P が 1 つの列に混ざります・#1420）")

    def _compute():
        progress.emit("割安の指標の材料をロード")
        sources = load_value_sources(db)
        if not sources:
            raise ValueError("割安の指標の材料を 1 行も読めませんでした（financial_metrics）。決算期末の株価の値の"
                             "まま学習が続いてしまうので止めます（#1420）")
        return sources

    return shared_cache_get_or_compute("value_sources", (id(db), current_fin_rows()), _compute)


def value_features_at(src: ValueSource, close: float) -> dict[str, float]:
    """1 社の通期の行を、渡した終値で計算し直した割安の指標（`VALUE_ASOF_FEATURES`）。計算できない列は入れない。

    `close` は週次の終値（分割を遡って調整済み）。pbr・div_yield・時価総額の式は毎晩の収集と同じ
    `_compute_market_values`（書き写さない）。E/P は VIEW の `earnings_yield` と同じ `(pl_eps ÷ 株価) ÷ F` で、
    赤字の行にも値が入る。
    """
    from collector_prices import _compute_market_values
    from corporate_actions import view_basis

    from .net_cash_analysis import compute_nc_ratio

    raw = _compute_market_values(close, src.pl_eps, src.bs_bps, src.issued_shares, src.bs_total_equity, src.dps)
    out = {
        "per": None if src.pl_eps is None else (src.pl_eps / close) / (src.split_factor or 1.0),
        "pbr": view_basis(src, "pbr", raw.get("pbr")),
        "div_yield": view_basis(src, "div_yield", raw.get("div_yield")),
        "nc_ratio": compute_nc_ratio(src.net_cash, view_basis(src, "market_cap", raw.get("market_cap"))),
    }
    return {k: v for k, v in out.items() if v is not None}


VALUE_ASOF_KEPT_REASONS = (("no_close", "終値なし"), ("no_source", "材料なし"),
                           ("uncomputable", "計算不能"), ("blank", "空欄"))


def format_value_asof_counts(counts: dict) -> str:
    """割安の列ごとに、月末の株価へ置き換えた行数と保存値のまま残った行数（理由別）を 1 行にする（#1459）。

    数えるのはパネルに入った行（答えの付いた学習の行と今日の断面）だけ。残った行は決算期末の株価の値が
    月末の株価の値と 1 つの列に混ざる。夜間ログで前の晩と比べられるよう、列と理由の並びは固定する。
    """
    parts = []
    for fn in VALUE_ASOF_FEATURES:
        c = counts.get(fn)
        if c is None:
            continue
        kept = " ".join(f"{label}={c.get(key, 0)}" for key, label in VALUE_ASOF_KEPT_REASONS)
        parts.append(f"{fn} 置換={c.get('replaced', 0)} 残り[{kept}]")
    return "割安の指標を月末の株価へ置き換えた行数（#1459）: " + " / ".join(parts)


def fill_fin_blanks(fin_by_co: dict, sources: dict) -> tuple[dict, dict[str, int]]:
    """「無い」と確かめた空欄を 0 で埋めた財務の写しと、列ごとに埋めた行数を返す（#950）。

    - `rd_intensity`: 空欄で、`pl_rd_expenses` が空欄かつ売上 > 0 の行（R&D の無い社）
    - `div_yield`: 空欄で、`dps` が空欄か 0 かつ株価 > 0 の行（無配の社）

    **株価が空欄の行・売上が空欄か 0 の行は埋めない**（別の理由の欠けで、0 にすると意味が変わる）。
    **元の dict と行は書き換えない**（`load_data` のキャッシュや、埋めない条件が同じ財務を読む）。
    突き合わせる生の値が無い行も埋めない。
    """
    out: dict = {}
    n = {c: 0 for c in FIN_FILL_COLUMNS}
    for ec, recs in fin_by_co.items():
        new_recs = []
        for rec in recs:
            src = sources.get((ec, to_date_str(rec.period_end)))
            if src is not None:
                dps, price, rd, revenue = src
                upd = {}
                if rec.rd_intensity is None and rd is None and revenue is not None and revenue > 0:
                    upd["rd_intensity"] = 0.0
                if (rec.div_yield is None and (dps is None or dps == 0)
                        and price is not None and price > 0):
                    upd["div_yield"] = 0.0
                if upd:
                    rec = rec._replace(**upd)
                    for k in upd:
                        n[k] += 1
            new_recs.append(rec)
        out[ec] = new_recs
    return out, n


# ── 株式移転の前身から最初の通期の前年比を埋める（#1465）──────────────────────────
# 単独の株式移転で新しい EDINET コードになった社は、新会社の最初の通期で VIEW の前年比（`rev_growth`・
# `eps_growth`・`delta_roe`）が空欄になり、財務特徴量が 1 つでも空欄の行を捨てる規則で M-2 / M-6 から 1〜2 年外れる。
# 台帳（`succession_ledger.SUCCESSIONS`）に載せた社だけ、その空欄を前身の最後の通期と比べた値で埋める。準備会社の
# 通期（`SHELL_ROWS`）は入力から外す。**VIEW は変えない**（他の読み手には効かない・`PREPROCESS_VERSION` は上げない）。
# `FIN_FILL` と同じく M-2 / M-6 で 1 つの値を共有し、M-1 には掛けない。`scripts/momentum_gate` の分母と
# `Cond.fin_succession` の既定はこの値から取る。2026-12-18 に `momentum_gate --fin-succession` で測り、共通域で M-2 / M-6
# とも差なし（4 検定とも ns・学習期間 2019-08〜2025-11 で戻った行は 7 行・1 社）＝悪化しないので採用した（#1465）。
# 効くのは今の予測で、台帳の新会社（463A など）が M-2 / M-6 と売りの S2 に入る。戻すときは False に。
FIN_SUCCESSION = True
# 前年比の計算に使う生の値（通期の VIEW から引く・`_FinRow` には入れない）。
SUCCESSION_SOURCE_FIELDS = ("pl_revenue", "pl_eps", "roe")
# 埋める列（`link_successions` が数える列）。VIEW の前年比（`LAG ... OVER cw`）と同じ式・同じ丸めで計算する。
SUCCESSION_COLUMNS = ("rev_growth", "eps_growth", "delta_roe")
# 前身の前年の通期として採る期末の間隔（日）。通期どうしの 1 年（変則決算の幅を見込む）。
_SUCCESSION_GAP_DAYS = (300, 430)


def load_succession_sources(db) -> dict[tuple[str, str], tuple]:
    """台帳の社の通期の生の値を {(edinet_code, period_end の ISO): SUCCESSION_SOURCE_FIELDS の順} で返す（読み取りのみ）。

    **行の基準に依らず通期の VIEW（`financial_metrics`）から読む**——前年比は通期どうしで比べる（TTM 行の前年比は
    埋めない）。台帳の社だけを読む。
    """
    from database import FinancialMetric
    from succession_ledger import ledger_codes
    codes = sorted(ledger_codes())
    if not codes:
        return {}
    m = FinancialMetric
    rows = (db.query(m.edinet_code, m.period_end, *[getattr(m, f) for f in SUCCESSION_SOURCE_FIELDS])
              .filter(m.edinet_code.in_(codes)).all())
    return {(r[0], to_date_str(r[1])): tuple(r[2:]) for r in rows if r[1]}


def _growth_pct(cur, prev) -> float | None:
    """VIEW の `rev_growth` / `eps_growth` と同じ式（両方が非空・非0のときだけ・小数2桁）。"""
    if cur is None or prev is None or cur == 0 or prev == 0:
        return None
    return round((cur / prev - 1) * 100, 2)


def link_successions(fin_by_co: dict, sources: dict, successions=None,
                     shell_rows=None) -> tuple[dict, dict[str, int]]:
    """新会社の最初の通期の前年比を前身の最後の通期から埋め、準備会社の通期を外す（#1465）。

    戻り値は (写し, {列: 埋めた行数, "shell_dropped": 外した行数})。元の dict と行は書き換えない。
    - 新会社の最初の通期＝`sources`（通期）にある新会社の期末のうち、準備会社の行を除いた最も古いもの
    - 前身の前年の通期＝その期末の 300〜430 日前に期末がある前身の通期のうち最も新しいもの。無ければ埋めない
    - 埋めるのは空欄の列だけ（VIEW が値を出していれば変えない）。EPS は前身の値 ÷ `ratio` で新会社の 1 株へ直す
    - 準備会社の行は写しから外し、同じ社の次の行の前年比（準備会社の行と比べた値）を空欄にする
    """
    from succession_ledger import SHELL_ROWS, SUCCESSIONS
    successions = SUCCESSIONS if successions is None else successions
    shell_rows = SHELL_ROWS if shell_rows is None else shell_rows
    counts = {c: 0 for c in SUCCESSION_COLUMNS}
    counts["shell_dropped"] = 0
    out = dict(fin_by_co)

    shell_ecs = {ec for ec, _pe in shell_rows}
    for ec in shell_ecs:
        recs = out.get(ec)
        if not recs:
            continue
        new_recs, after_shell = [], False
        for rec in recs:
            if (ec, to_date_str(rec.period_end)) in shell_rows:
                counts["shell_dropped"] += 1
                after_shell = True
                continue
            if after_shell:
                rec = rec._replace(**{c: None for c in SUCCESSION_COLUMNS})
                after_shell = False
            new_recs.append(rec)
        out[ec] = new_recs

    def _d(iso: str):
        return datetime.strptime(iso, "%Y-%m-%d").date()

    for s in successions:
        recs = out.get(s.successor)
        if not recs:
            continue
        succ_pes = sorted(pe for (ec, pe) in sources if ec == s.successor and (ec, pe) not in shell_rows)
        if not succ_pes:
            continue
        first_pe = succ_pes[0]
        lo, hi = _SUCCESSION_GAP_DAYS
        pred_pes = [pe for (ec, pe) in sources if ec == s.predecessor
                    and lo <= (_d(first_pe) - _d(pe)).days <= hi]
        if not pred_pes:
            continue
        rev_s, eps_s, roe_s = sources[(s.successor, first_pe)]
        rev_p, eps_p, roe_p = sources[(s.predecessor, max(pred_pes))]
        calc = {
            "rev_growth": _growth_pct(rev_s, rev_p),
            "eps_growth": _growth_pct(eps_s, eps_p / s.ratio if eps_p is not None else None),
            "delta_roe": (round(roe_s - roe_p, 2) if roe_s is not None and roe_p is not None else None),
        }
        new_recs = []
        for rec in recs:
            if to_date_str(rec.period_end) == first_pe:
                upd = {c: v for c, v in calc.items() if v is not None and getattr(rec, c) is None}
                if upd:
                    rec = rec._replace(**upd)
                    for c in upd:
                        counts[c] += 1
            new_recs.append(rec)
        out[s.successor] = new_recs
    return out, counts


# ── 業種や事業の形で構造的に空欄の列を、ほかの社の中央値で埋める（#1466）──────────────────
# 銀行・保険は売上・D/E・ネットキャッシュが業種として存在せず（VIEW の `de_ratio` は 2 業種を除外・売上系は空欄）、
# 売上の無い創薬ベンチャーは売上系の列が空欄になる。財務特徴量が 1 つでも空欄の行を捨てる規則で、この約 110 社は
# M-2 / M-6 と売りの S2 から丸ごと外れる。その空欄だけを「その行の期末から遡る 12 か月の、ほかの社の値の中央値」
# （平均的な社とみなす中立の値・その期末より後の値は使わない）で埋める。0 で埋めないのは、利益率 0%・D/E 0 が
# 銀行として不自然な値だから（2026-12-19 ユーザー判断）。売上の無い社は医薬品だけを埋める——ほかの業種で売上が
# 空欄の社は取り込み漏れ（#1468）かもしれず、埋めると誤りが隠れる。`net_margin` は売上が空欄か 0 のときだけ空欄に
# なる（VIEW の式）ので、医薬品で `net_margin` が空欄の行を「売上の無い社」とみなす。
# **本番の既定は False**（`momentum_gate --fin-structural` で共通域を測ってから決める）。`FIN_FILL` と同じく M-2 / M-6 で
# 1 つの値を共有し、M-1 には掛けない。VIEW は変えない（`PREPROCESS_VERSION` は上げない）。
FIN_STRUCTURAL = False
# {業種: 埋める列}。値のある列には触れない。
FIN_STRUCTURAL_BANK_INDUSTRIES = ("銀行業", "保険業")
# 売上を分母（か比較の基準）にする列。`rd_intensity`（R&D ÷ 売上）も売上が無いと定義できない——#950 の 0 埋めは売上 > 0 の
# 社だけを埋めるので、ここに入れないと銀行と創薬ベンチャーはこの列だけで外れたままになる（2026-12-19 の実データで確認）。
# 創薬ベンチャーの本当の R&D 集約度は非常に大きいので、中央値は「平均的」に見せる——計測の群ごとの内訳で読む。
FIN_STRUCTURAL_REVENUE_COLUMNS = ("net_margin", "cf_ratio", "rev_growth", "z_cf_ratio", "rd_intensity")
FIN_STRUCTURAL_BANK_COLUMNS = FIN_STRUCTURAL_REVENUE_COLUMNS + ("de_ratio", "nc_ratio")
FIN_STRUCTURAL_NO_REVENUE_INDUSTRIES = ("医薬品",)
FIN_STRUCTURAL_COLUMNS = FIN_STRUCTURAL_BANK_COLUMNS
# 中央値を取る窓（日）。期末が (期末 − 365 日, 期末] の行。
_STRUCTURAL_WINDOW_DAYS = 365


def _structural_targets(rec) -> tuple[str, ...]:
    """この行で埋める候補の列（業種と空欄の形で決める・#1466）。"""
    if rec.industry in FIN_STRUCTURAL_BANK_INDUSTRIES:
        return FIN_STRUCTURAL_BANK_COLUMNS
    if rec.industry in FIN_STRUCTURAL_NO_REVENUE_INDUSTRIES and rec.net_margin is None:
        return FIN_STRUCTURAL_REVENUE_COLUMNS
    return ()


def fill_structural_blanks(fin_by_co: dict) -> tuple[dict, dict[str, int]]:
    """構造的に空欄の列を、遡る 12 か月のほかの社の中央値で埋めた財務の写しと、列ごとに埋めた行数を返す（#1466）。

    - 対象: 銀行業・保険業の行の `FIN_STRUCTURAL_BANK_COLUMNS`、医薬品で売上の無い行（`net_margin` が空欄）の
      `FIN_STRUCTURAL_REVENUE_COLUMNS`。**空欄の列だけ**を埋める
    - 値: その行の期末 pe について、期末が (pe − 365 日, pe] にある**埋める対象でない**行の、その列の値の中央値。
      窓に値が 1 つも無ければ埋めない（その行は従来どおり外れる）
    - 元の dict と行は書き換えない（`load_data` のキャッシュや、埋めない条件が同じ財務を読む）
    """
    from bisect import bisect_right
    from statistics import median

    # 中央値の材料: 埋める対象でない行の値を、列ごとに期末の昇順で並べる
    pool: dict[str, list[tuple[str, float]]] = {c: [] for c in FIN_STRUCTURAL_COLUMNS}
    for recs in fin_by_co.values():
        for rec in recs:
            if _structural_targets(rec) or rec.period_end is None:
                continue
            pe = to_date_str(rec.period_end)
            for c in FIN_STRUCTURAL_COLUMNS:
                v = getattr(rec, c)
                if v is not None:
                    pool[c].append((pe, float(v)))
    keys = {}
    for c in FIN_STRUCTURAL_COLUMNS:
        pool[c].sort()
        keys[c] = [pe for pe, _ in pool[c]]

    memo: dict[tuple[str, str], float | None] = {}

    def _median_at(c: str, pe: str) -> float | None:
        if (c, pe) not in memo:
            lo_d = (datetime.strptime(pe, "%Y-%m-%d").date()
                    - timedelta(days=_STRUCTURAL_WINDOW_DAYS)).isoformat()
            lo, hi = bisect_right(keys[c], lo_d), bisect_right(keys[c], pe)
            memo[(c, pe)] = median(v for _, v in pool[c][lo:hi]) if hi > lo else None
        return memo[(c, pe)]

    out: dict = {}
    n = {c: 0 for c in FIN_STRUCTURAL_COLUMNS}
    for ec, recs in fin_by_co.items():
        new_recs = []
        for rec in recs:
            targets = _structural_targets(rec)
            if targets and rec.period_end is not None:
                pe = to_date_str(rec.period_end)
                upd = {}
                for c in targets:
                    if getattr(rec, c) is None:
                        v = _median_at(c, pe)
                        if v is not None:
                            upd[c] = v
                if upd:
                    rec = rec._replace(**upd)
                    for c in upd:
                        n[c] += 1
            new_recs.append(rec)
        out[ec] = new_recs
    return out, n


def apply_fin_fill(db, fin_by_co: dict) -> tuple[dict, dict[str, int]]:
    """`build_snapshots` へ渡す前の財務に掛ける前処理（#983・#950）。**パネルを作る所は `production_fin_inputs` を呼ぶ**（#1572）。

    `FIN_FILL` が True なら「無い」と確かめた空欄を 0 で埋め、`FIN_EARNINGS_YIELD` が True なら続けて `per` を
    益利回り E/P へ差し替える（埋める列と per は別の列なので順で結果は変わらない）。どちらも False なら
    `fin_by_co` をそのまま返す（埋めた行数は全列 0）。**E/P を 1 行も読めなければ止める**——空の表で差し替えると
    全行の per が空欄になり、全社が黙って外れる。

    `shared_snapshot_cache()` の内側では (id(db), id(fin_by_co)) で結果を持つ。**写しを毎回作ると、id で
    鍵を作る `build_snapshots` のキャッシュが M-2 と M-6・探索の候補ごとに外れ**、夜間と探索で断面を作り直す。
    値には元の `fin_by_co` も入れて生かしておく（解放されると id が別の dict に再利用され、別の財務の写しが
    返りうる）。

    `FIN_SUCCESSION` が True なら、最初に株式移転の新会社の最初の通期の前年比を前身から埋め、準備会社の通期を外す
    （#1465・`link_successions`）。前年比の列は 0 埋め・E/P と別の列なので順で結果は変わらない。戻り値の数は従来どおり
    0 で埋めた行数だけ（埋めた前年比の数は進捗に出す）。

    `FIN_STRUCTURAL` が True なら、0 埋めの後に銀行・保険・売上の無い医薬品の構造的な空欄を、遡る 12 か月のほかの社の
    中央値で埋める（#1466・`fill_structural_blanks`）。埋める列は 0 埋め・E/P・前年比の前身と重ならない（`rev_growth` は
    前身の値が先に入っていれば空欄でないので触れない）。埋めた数は進捗に出す。
    """
    if not FIN_FILL and not FIN_EARNINGS_YIELD and not FIN_SUCCESSION and not FIN_STRUCTURAL:
        return fin_by_co, {c: 0 for c in FIN_FILL_COLUMNS}

    def _compute():
        filled, n = fin_by_co, {c: 0 for c in FIN_FILL_COLUMNS}
        if FIN_SUCCESSION:
            filled, n_succ = link_successions(filled, load_succession_sources(db))
            progress.emit(f"株式移転の前身から前年比を埋める（{n_succ}）")
        if FIN_FILL:
            progress.emit("財務の空欄（無配・R&D なし）を 0 で埋める")
            filled, n = fill_fin_blanks(filled, load_fill_sources(db))
        if FIN_STRUCTURAL:
            filled, n_struct = fill_structural_blanks(filled)
            progress.emit(f"銀行・保険・売上の無い医薬品の空欄をほかの社の中央値で埋める（{n_struct}）")
        if FIN_EARNINGS_YIELD:
            progress.emit("PER を益利回り E/P へ差し替える")
            ey = load_earnings_yields(db)
            if not ey:
                raise ValueError("益利回り E/P を 1 行も読めませんでした（financial_metrics.earnings_yield）。"
                                 "差し替えると全行の per が空欄になるので止めます（#950）")
            filled, _n_swap, _n_new = swap_per_for_earnings_yield(filled, ey)
        return fin_by_co, filled, n

    _src, filled, n = shared_cache_get_or_compute("fin_fill", (id(db), id(fin_by_co)), _compute)
    return filled, dict(n)


def production_fin_inputs(db, fin_by_co: dict) -> tuple[dict, dict[str, int], dict[str, Any]]:
    """本番の M-2 / M-6 と同じパネルを作る所が、`build_snapshots` の前に必ず通す財務の前処理（#1460・#1572）。

    戻り値は `(前処理した財務, 0 で埋めた行数, build_snapshots へそのまま渡す引数)`。前の 2 つは `apply_fin_fill`、
    3 つ目は割安の 4 列を各月末の株価で計算する材料（`value_sources_for`）。**3 つ目は `**` で渡す**——前処理が
    `build_snapshots` の引数を増やしても、ここへ足すだけで全部の呼び手に届く。1 か所だけ抜けてもエラーにならず、
    本番と違うパネルのもっともらしい数字が出る（#1058・#1460）。

    M-1 には使わない（本番の M-1 は元の値）。どこが通し、どこがなぜ通さないかの一覧は
    `tests/test_build_snapshots_callers.py`。**財務と材料の写しをここで作らない**——`shared_snapshot_cache()` の
    内側で同じ物を返さないと、id で鍵を作る `build_snapshots` のキャッシュが外れ、断面を毎回作り直す。
    """
    filled, n_filled = apply_fin_fill(db, fin_by_co)
    return filled, n_filled, {"value_sources": value_sources_for(db)}


# ── 規模の中立化（#957・#995）──────────────────────────────────────────────
# 予測から、断面ごとに log(時価総額) の線形の効果を除く後処理の部品。M-6 の本番（`macro_enet._SIZE_NEUTRAL`）と
# `scripts/momentum_gate`（`--size-neutral` 軸と、M-6 を本番の構成で測る全軸）が共有する＝回帰の式を書き写さない。
# M-2 には掛けない（2026-10-18 の判定で rank-IC の改善が有意でなかった・ADR-0050 の同日の追記）。

def _month_end_bound(ym: str) -> str:
    """`"2019-08"` → `"2019-08-31"`。**日付ではなく ISO 文字列の上限**として使う。

    `_realized_vol` の絞り込みや `_find_applicable_fin` は文字列比較なので、月の実日数を
    知らなくても「その月までの全行」を取れる（`"2019-02-28" <= "2019-02-31"` は真）。
    `calendar` を持ち込んで月末を計算すると、閏年の分岐が1つ増えるだけで結果は同じ。
    """
    return f"{ym}-31"


def load_market_caps(db) -> dict[tuple[str, str], float]:
    """時価総額を {(edinet_code, period_end の ISO): 時価総額} で返す（#970・#995・読み取りのみ）。

    出どころはパネルの財務と同じ VIEW・同じ行の基準（`_fin_columns_by_period`）。**`financial_records` の
    生の値は使わない**——分割のあった年は遡及調整済みの株価 × 提出当時の株数で 1/F ずれ、VIEW が ×F で
    直している（ADR-0055）。`_FinRow` に列を足さないのは、本番の読み込みと検証スクリプトのキャッシュの形を
    変えないため（`load_fill_sources` と同じ）。
    """
    return {k: float(mc) for k, (mc,) in _fin_columns_by_period(db, ("market_cap",)).items() if mc is not None}


def _log_cap_for(fin_recs: list, snap_date: str, ec: str,
                 caps: dict[tuple[str, str], float]) -> float | None:
    """その時点の断面が使う通期の行（`_find_applicable_fin`）の log(時価総額)。行が無い・0 以下なら None。"""
    rec = _find_applicable_fin(fin_recs, snap_date)
    if rec is None:
        return None
    mc = caps.get((ec, to_date_str(rec.period_end)))
    return math.log(mc) if mc is not None and mc > 0 else None


def log_market_cap_by_ym(ids_by_ym: dict, fin_by_co: dict,
                         caps: dict[tuple[str, str], float]) -> dict[tuple[str, str], float]:
    """各 (ym, ec) に、その月の断面が使う通期の行の log(時価総額) を当てる（#970）。

    行の選び方は `build_snapshots` と同じ `_find_applicable_fin` を月末の上限（`_month_end_bound`）で
    呼ぶ＝**「決算日 + FINANCIAL_LAG_DAYS ≦ 月末」の最新の行だけ**を使い、先を読まない。その行の
    時価総額が無い・0 以下なら当てない。
    """
    out: dict[tuple[str, str], float] = {}
    for ym, ids in ids_by_ym.items():
        snap = _month_end_bound(ym)
        for ec in ids:
            x = _log_cap_for(fin_by_co.get(ec, []), snap, ec, caps)
            if x is not None:
                out[(ym, ec)] = x
    return out


def log_market_caps_current(current_snaps: dict, fin_by_co: dict,
                            caps: dict[tuple[str, str], float]) -> dict[str, float]:
    """現断面の各社に、その社の μ̂ が使う通期の行の log(時価総額) を当てる（#995）。

    行は `build_snapshots` が現断面の特徴量に使ったのと同じ `_find_applicable_fin(…, snap_date)`
    （社ごとの最終週次バーの日付）で選ぶ。時価総額が無い・0 以下の社は当てない。
    """
    out: dict[str, float] = {}
    for ec, (_row, info) in current_snaps.items():
        snap = to_date_str(info.get("snap_date"))
        if not snap:
            continue
        x = _log_cap_for(fin_by_co.get(ec, []), snap, ec, caps)
        if x is not None:
            out[ec] = x
    return out


def size_slope(values: list[float], logcaps: list[float]) -> tuple[float, float, float]:
    """`values` を [定数, `logcaps`] へ OLS で回帰した傾きと、x・y の平均 `(slope, mean_x, mean_y)` を返す。

    3点未満か、x が全て同じなら傾きは推定できないので 0 にする。入力は x の欠けていない行だけ。
    """
    n = len(values)
    mx = sum(logcaps) / n
    my = sum(values) / n
    sxx = sum((x - mx) ** 2 for x in logcaps)
    slope = (sum((x - mx) * (v - my) for x, v in zip(logcaps, values)) / sxx
             if n >= 3 and sxx > 0 else 0.0)
    return slope, mx, my


def neutralize_size(values: list[float], logcaps: list) -> tuple[list[float], float, int]:
    """断面の予測から log(時価総額) の線形の効果を除く（#957・#995）。`(補正後, 傾き, x の無い行数)` を返す。

    `μ̂' = μ̂ − b·(x − x̄)`。b と x̄ は x のある行だけで取る（`size_slope`）。
      - **水準を保つ**: x のある行の平均は変わらない＝52 週先対数リターンの単位のまま（`mu_rel_center`・
        画面の % 表示・λR との足し算の意味を変えない）。x のある行どうしの順位は `momentum_gate` の
        `size_neutralize`（月平均を引いた残差）と同一。
      - **x の無い行（None）は補正しない**（x = x̄ とみなすのと同値）。社を落とさない。
    """
    out = [float(v) for v in values]
    idx = [j for j, x in enumerate(logcaps) if x is not None]
    if not idx:
        return out, 0.0, len(out)
    slope, mx, _my = size_slope([out[j] for j in idx], [logcaps[j] for j in idx])
    for j in idx:
        out[j] = out[j] - slope * (logcaps[j] - mx)
    return out, slope, len(out) - len(idx)


def neutralize_size_by_ym(resid_by_ym: dict, meta_by_ym: dict,
                          logcap: dict[tuple[str, str], float]) -> tuple[dict, int]:
    """OOF の残差 {ym: [(yhat, y), ...]} の予測を、月ごとに `neutralize_size` で補正する（#995）。

    `meta_by_ym` は `build_oof_meta` の形（[0] が edinet_code）、`logcap` は `log_market_cap_by_ym` の形。
    **行は落とさず並びも保つ**（`r3_buckets`・`conformal_bucket_halfwidths` は残差と
    `sample_meta_by_ym` を index で突合する）。実現値は触らない。戻り値は `(補正後の残差, x の無い行数の合計)`。
    """
    out: dict[str, list] = {}
    missing = 0
    for ym, pairs in resid_by_ym.items():
        metas = meta_by_ym.get(ym, [])
        xs = [logcap.get((ym, metas[j][0])) if j < len(metas) else None for j in range(len(pairs))]
        adj, _slope, n_miss = neutralize_size([yh for yh, _y in pairs], xs)
        out[ym] = [(a, y) for a, (_yh, y) in zip(adj, pairs)]
        missing += n_miss
    return out, missing


def preload_macro(db, prices_by_co: dict, macro_names: list[str] | None = None) -> dict:
    """MacroData を一括プリロードしキャッシュ dict を返す。

    shared_snapshot_cache() コンテキスト内では (id(prices_by_co), macro_names) の
    組み合わせで結果をキャッシュする（Issue #298）。コンテキスト外では常にフル計算する。
    """
    cache = _shared_cache.get()
    if cache is None:
        return _preload_macro_impl(db, prices_by_co, macro_names)
    key = (id(prices_by_co), tuple(sorted(macro_names)) if macro_names else ())
    return _cached_or_computed(
        cache["preload_macro"], key,
        lambda: _preload_macro_impl(db, prices_by_co, macro_names), "マクロ系列",
    )


def _preload_macro_impl(db, prices_by_co: dict, macro_names: list[str] | None = None) -> dict:
    """preload_macro の実体（キャッシュなし・毎回フル計算）。"""
    progress.emit("マクロ系列をロード")
    from database import MacroData
    from datetime import date as _date, timedelta as _td
    all_dates = [row.trade_date for rows in prices_by_co.values() for row in rows]
    if not all_dates:
        return {}
    min_d = min(all_dates)
    since = (_date.fromisoformat(min_d) - _td(days=5 * 366)).isoformat()
    max_d = max(all_dates)
    series_codes = sorted({_MACRO_MAP[n][0] for n in (macro_names or MACRO_FEATURE_NAMES) if n in _MACRO_MAP})
    # 戻り値は {series_code: {trade_date: close}} だけなので3列で足りる。ORM 行（open/high/low/
    # volume/series_name/category/created_at 込み）を引くと本番実測で 8.7MB/回、3列なら 2.6MB
    # ＝夜間バッチ1回 86MB のうち 7%（Issue #446）。
    q = (
        db.query(MacroData.series_code, MacroData.trade_date, MacroData.close)
        .filter(
            MacroData.trade_date >= since,
            MacroData.trade_date <= max_d,
            MacroData.close.isnot(None),
        )
    )
    if series_codes:
        q = q.filter(MacroData.series_code.in_(series_codes))
    rows = q.order_by(MacroData.series_code, MacroData.trade_date).all()
    by_series: dict[str, dict[str, float]] = {}
    # 属性で読む（tuple 展開にしない）: SQLAlchemy の Row は列名で属性アクセスでき、
    # DB をモックして ORM 風オブジェクトを返すテストとも両立する。
    for r in rows:
        by_series.setdefault(r.series_code, {})[r.trade_date] = r.close
    return by_series


# ── モメンタム helper ──────────────────────────────────────────────────────

def _momentum(closes: list, dates: list, snap_idx: int, long_months: int) -> float | None:
    """12-1 モメンタム（log リターン）。データ不足は None。"""
    short_months = 1
    snap_date = dates[snap_idx]
    from datetime import date as _date, timedelta as _td
    ref = _date.fromisoformat(snap_date)
    short_cutoff = (ref - _td(days=short_months * 30)).isoformat()
    long_cutoff  = (ref - _td(days=long_months  * 30)).isoformat()
    eligible = [(dates[i], closes[i]) for i in range(snap_idx + 1)
                if closes[i] and closes[i] > 0]
    if not eligible:
        return None
    short_cands = [(d, c) for d, c in eligible if d <= short_cutoff]
    long_cands  = [(d, c) for d, c in eligible if d <= long_cutoff]
    if not short_cands or not long_cands:
        return None
    return math.log(short_cands[-1][1] / long_cands[-1][1])


# ── スナップショット構築（M-3 以外の予測モデルと macro_beta・factor premia が共有）──

def build_snapshots(
    prices_by_co: dict,
    fin_by_co: dict,
    companies: dict,
    macro_cache: dict,
    fin_features: list[str],
    macro_names: list[str],
    use_momentum: bool,
    mom_window: int,
    min_coverage: float,
    build_interactions: bool = True,
    macro_nan_ok: bool = False,
    return_stock_ids: bool = False,
    price_features: list[str] | None = None,
    fin_nan_ok: bool = False,
    return_no_future: bool = False,
    return_no_future_rows: bool = False,
    value_sources: dict | None = None,
) -> tuple:
    """月末ごとのスナップショット（学習パネル）と現在スナップショットを構築する。

    build_interactions=True（M-1 既定）: fin×macro 交差項を生成。
    build_interactions=False（M-1 以外）: 交差項なし＝同一母集団を保証しつつ特徴量を削減。

    macro_nan_ok=False（既定・M-1 と macro_beta・factor premia の推定）: マクロ特徴量が1つでも欠損したら
      スナップショットを破棄。
    macro_nan_ok=True（M-2・M-4〜M-7。M-4 は M-1 の分だけ False）: マクロ欠損を float('nan') として保持し企業を残す。
      表示母集団を財務＋株価で決められる（薄いマクロ系列を足しても企業が激減しない）。表示可否は min_coverage が
      制御する。NaN の扱いはモデル側: XGBoost（M-2・M-5）はそのまま読み、線形の M-6 は学習データの列平均で補い
      （`utils.fit_feature_columns`）、M-7 は財務の列しか使わない。
      **本番の M-2 と M-6 の両方に届く**＝ここを直すと、両方の対象会社と μ̂ が変わる。
      **build_interactions=False と併用すること**（交差項に NaN が混入すると OLS が壊れる）。

    return_stock_ids=True（M-3 以外のモデルの採点と、macro_beta・factor premia の推定）: 5番目の戻り値として
      `stock_ids_by_ym: dict[str, list[str]]`（各サンプルの edinet_code・samples_by_ym と同じ並び順）
      を追加する。既定 False では戻り値の形（4-tuple）は従来どおり変わらない。

    price_features（既定 None＝空・Issue #364）: 価格行動系特徴量（px_rvol/px_volz/
      px_high52dev/px_rev4w）を指定すると、各スナップショット snap_idx 時点の既知値を
      momentum の直後・交差項の手前に追加する（feature 名は all_feat_names 末尾側へ）。
      M-2・M-6・M-7 が渡せ（M-4 は M-2 の設定を借りる）、`use_momentum` と同様に呼び出し側でゲートする。
      M-1（OLS）は既定の None のままにして OLS 特徴を汚さない。px_* は全て無次元→木で
      単調不変・次元整合 OK。px_high52dev の52週 warmup 分は nan となり coverage で制御される。

    fin_nan_ok=False（既定・本番の全モデル）: 財務特徴量が1つでも空欄の行は捨てる。
    fin_nan_ok=True（計測専用・#938/#916）: 財務の空欄も float('nan') として保持し企業を残す。
      `scripts/momentum_gate --fin-nan` が「M-2/M-6 で空欄の社を外さずに学習へ通すか」を共通域で
      測るために使う。**本番のプラグインはまだ渡さない**（採るかは #916 の実測で決める）。
      macro_nan_ok と同じく **build_interactions=False と併用すること**（交差項の OLS が壊れる）。

    return_no_future=False（既定・本番の全モデル）: 戻り値は従来どおり。
    return_no_future=True（計測専用・#1154）: 末尾に `no_future_by_ym: dict[str, list[str]]` を足す。
      特徴量の条件（財務・マクロ・momentum・min_coverage）を**すべて通った**のに、52 週先の終値が無い
      （または終値が正でない）ために答えを作れず捨てた行の edinet_code。直近 52 週の月末と、系列が途中で
      終わった社（上場廃止・売買停止）の両方が入る。見分けは呼び出し側が株価の日付で行う
      （`scripts/measure_label_audit.py`）。条件を書き写さずに数えるため、ここで記録する。

    return_no_future_rows=False（既定）: 戻り値は従来どおり。
    return_no_future_rows=True（計測専用・#1197・`return_no_future=True` と併用）: さらに末尾に
      `no_future_rows_by_ym: dict[str, list[tuple]]` を足す。中身は上の消えた行の
      `(edinet_code, feat_row, industry, size_val)`（答えのある行と同じ特徴量の並び）。消えた行にも OOF の
      予想を出して採点し直すため（`scripts/measure_delisting_redesign.py`）。本番のプラグインは渡さない。

    value_sources=None（既定・M-1）: 財務特徴量は `fin_by_co` の値をそのまま使う。
    value_sources（M-2 / M-6 の本番・`value_sources_for`・#1420）: 割安の 4 列（`VALUE_ASOF_FEATURES`）を、その行の
      月末の終値で計算した値に置き換える。学習の行も今日の断面も同じ計算を通る。**行は増減しない**——元が空欄の行の
      扱い（捨てる・NaN）は変わらず、計算できない値（無配の配当利回り・材料の無い行）は元の値のまま残る。
      交差項を持つ M-1 には渡さない（交差項まで値が変わり、M-1 では測っていない）。

    行の並び: 各月の行（samples_by_ym / sample_meta_by_ym / stock_ids_by_ym）は edinet_code の
      昇順で、`prices_by_co` の挿入順に依らない（Issue #954）。M-2 は行の並びで木が変わるので、
      読み出し順のままだと同じパネルでも run ごとに結果が動いた。

    shared_snapshot_cache() コンテキスト内では、大きいオブジェクト引数（prices_by_co/
    fin_by_co/companies/macro_cache）は id()、それ以外の引数は値そのものからキーを
    構築してキャッシュする（Issue #298）。コンテキスト外では常にフル計算する。
    """
    price_features = list(price_features) if price_features else []
    if return_no_future_rows and not return_no_future:
        raise ValueError("return_no_future_rows は return_no_future=True と併用する（#1197）")
    cache = _shared_cache.get()
    if cache is None:
        return _build_snapshots_impl(
            prices_by_co, fin_by_co, companies, macro_cache,
            fin_features, macro_names, use_momentum, mom_window, min_coverage,
            build_interactions, macro_nan_ok, return_stock_ids, price_features,
            fin_nan_ok=fin_nan_ok, return_no_future=return_no_future,
            return_no_future_rows=return_no_future_rows, value_sources=value_sources,
        )
    # fin_nan_ok もキーに入れる。入れないと、空欄を通した条件と通さない条件が同じ結果を共有する（#938）。
    # return_no_future / return_no_future_rows も戻り値の形を変えるのでキーに入れる（#1154・#1197）
    # value_sources も同じ（None と材料ありが同じ結果を共有しない・#1420）
    key = (
        id(prices_by_co), id(fin_by_co), id(companies), id(macro_cache),
        tuple(fin_features), tuple(macro_names), use_momentum, mom_window,
        min_coverage, build_interactions, macro_nan_ok, return_stock_ids,
        tuple(price_features), fin_nan_ok, return_no_future, return_no_future_rows,
        id(value_sources),
    )
    return _cached_or_computed(
        cache["build_snapshots"], key,
        lambda: _build_snapshots_impl(
            prices_by_co, fin_by_co, companies, macro_cache,
            fin_features, macro_names, use_momentum, mom_window, min_coverage,
            build_interactions, macro_nan_ok, return_stock_ids, price_features,
            fin_nan_ok=fin_nan_ok, return_no_future=return_no_future,
            return_no_future_rows=return_no_future_rows, value_sources=value_sources,
        ),
        "スナップショット",
    )


def _build_snapshots_impl(
    prices_by_co: dict,
    fin_by_co: dict,
    companies: dict,
    macro_cache: dict,
    fin_features: list[str],
    macro_names: list[str],
    use_momentum: bool,
    mom_window: int,
    min_coverage: float,
    build_interactions: bool,
    macro_nan_ok: bool,
    return_stock_ids: bool,
    price_features: list[str] | None = None,
    fin_nan_ok: bool = False,
    return_no_future: bool = False,
    return_no_future_rows: bool = False,
    value_sources: dict | None = None,
) -> tuple:
    """build_snapshots の実体（キャッシュなし・毎回フル計算）。"""
    use_macro = bool(macro_names)
    price_features = price_features or []
    momentum_name = ["momentum_12m1"] if use_momentum else []

    interaction_names: list[str] = []
    if build_interactions and use_macro:
        for fn in fin_features:
            for mn in macro_names:
                interaction_names.append(f"{fn}_x_{mn}")

    all_feat_names = (
        fin_features + macro_names + momentum_name + list(price_features) + interaction_names
    )
    n_feat = len(all_feat_names)

    # ロードされていない財務列を早期に落とす（Issue #459）。`load_data` は FIN_LOAD_FIELDS
    # だけを引くため、範囲外の列は `getattr(fin_rec, fn, None)` が None を返し、**欠測と同じ
    # 経路で全社が静かに捨てられて「データが薄い」に化ける**。属性が無い＝設定ミス、属性が
    # あって値が None＝欠測、として分ける（#446 の番兵と同じ考え方）。
    probe = next((recs[0] for recs in fin_by_co.values() if recs), None)
    if probe is not None:
        unknown = [fn for fn in fin_features if not hasattr(probe, fn)]
        if unknown:
            raise ValueError(
                f"build_snapshots: ロードされていない財務列が fin_features にあります: {unknown}"
                "（plugins/macro_snapshots.py の FIN_LOAD_FIELDS へ追加してください・Issue #459）")

    samples_by_ym: dict[str, list] = defaultdict(list)
    sample_meta_by_ym: dict[str, list] = defaultdict(list)
    stock_ids_by_ym: dict[str, list] = defaultdict(list)
    no_future_by_ym: dict[str, list] = defaultdict(list)
    no_future_rows_by_ym: dict[str, list] = defaultdict(list)
    current_snaps: dict[str, tuple] = {}
    min_rows = HORIZON_WEEKS + 4
    macro_memo: dict[str, dict] = {}
    # 各月末の株価で計算する列の位置（#1420）。fin_row は fin_features と同じ並び
    value_cols = ({f: i for i, f in enumerate(fin_features) if f in VALUE_ASOF_FEATURES}
                  if value_sources is not None else {})
    # 置き換えた行と、保存値（決算期末の株価）のまま残った行の数を列・理由ごとに（#1459）
    value_counts: dict[str, Counter] = {fn: Counter() for fn in value_cols}

    n_companies = len(prices_by_co)
    # 社は edinet_code 順に回す（Issue #954）。各月の行はこのループの順に積まれ、辞書の
    # 順番は DB の読み出し順（ORDER BY 無し＝夜間の書き込みで変わる）で決まる。XGBoost は
    # subsample と early stopping の検証集合を「何行目か」で選ぶので、並びが変わると
    # random_state を固定していても別の木になる（同じパネルで M-2 の rank-IC が 0.0982 / 0.1117）。
    for done, (edinet_code, price_rows) in enumerate(
            sorted(prices_by_co.items(), key=lambda kv: kv[0])):
        progress.emit("スナップショットを構築", done, n_companies,
                      every=progress.EVERY_COMPANIES)
        n = len(price_rows)
        if n < min_rows:
            continue
        fin_recs = fin_by_co.get(edinet_code, [])
        if not fin_recs:
            continue

        dates  = [r.trade_date for r in price_rows]
        closes = [r.close_last  for r in price_rows]

        # 価格行動系特徴量（Issue #364）: 銘柄単位で1回だけ週インデックス整列で事前計算。
        # 各 snap_idx 時点の既知値（未来を覗かない）を feat_row 末尾側へ追加する。
        px_feats = build_price_features(price_rows, price_features) if price_features else {}

        for snap_idx in month_end_indices(dates):
            if snap_idx < 4:
                continue
            snap_date = dates[snap_idx]
            snap_ym   = snap_date[:7]
            is_current = (snap_idx == n - 1)
            has_future = (snap_idx + HORIZON_WEEKS < n)

            fin_rec = _find_applicable_fin(fin_recs, snap_date)
            if fin_rec is None:
                continue

            fin_row: list[float] = []
            ok = True
            for fn in fin_features:
                v = getattr(fin_rec, fn, None)
                if v is None:
                    if not fin_nan_ok:
                        ok = False
                        break
                    # 計測専用（#938）: 空欄を NaN として保持（XGBoost は分岐で、ElasticNet は
                    # fold 内の列平均補完で扱う）。表示可否は下の min_coverage が制御する
                    fin_row.append(float("nan"))
                    continue
                fin_row.append(float(v))
            if not ok:
                continue
            # 列ごとの行き先（#1459）。パネルに入った行だけを最後に value_counts へ足す
            value_status: dict[str, str] = {}
            if value_cols:
                has_close = bool(closes[snap_idx] and closes[snap_idx] > 0)
                src = (value_sources.get((edinet_code, to_date_str(fin_rec.period_end)))
                       if has_close else None)
                vals = {} if src is None else value_features_at(src, float(closes[snap_idx]))
                for fn, i in value_cols.items():
                    # 元が空欄（NaN）の値は埋めない＝空欄の扱いは fin_nan_ok だけが決める
                    if fin_row[i] != fin_row[i]:
                        value_status[fn] = "blank"
                    elif not has_close:
                        value_status[fn] = "no_close"
                    elif src is None:
                        value_status[fn] = "no_source"
                    elif fn not in vals:
                        value_status[fn] = "uncomputable"
                    else:
                        fin_row[i] = float(vals[fn])
                        value_status[fn] = "replaced"

            macro_row: list[float] = []
            macro_dict: dict[str, float] = {}
            if use_macro:
                m_feats = macro_memo.get(snap_date)
                if m_feats is None:
                    m_feats = _macro_from_cache(macro_cache, snap_date, macro_names)
                    macro_memo[snap_date] = m_feats
                if any(v is None for v in m_feats.values()):
                    if not macro_nan_ok:
                        continue
                    # 欠損は NaN のまま残し、企業は落とさない（NaN の扱いはモデル側・docstring の macro_nan_ok）
                for mn in macro_names:
                    val = m_feats[mn]
                    fval = float("nan") if val is None else float(val)
                    macro_row.append(fval)
                    macro_dict[mn] = fval

            mom_row: list[float] = []
            if use_momentum:
                mom = _momentum(closes, dates, snap_idx, mom_window)
                if mom is None:
                    continue
                mom_row = [mom]

            # 価格行動系特徴量（snap_idx 時点の既知値・warmup 未満は nan → XGBoost 処理）
            px_row: list[float] = [
                float(px_feats[name][snap_idx]) for name in price_features
            ] if price_features else []

            industry = (
                fin_rec.industry
                or (companies.get(edinet_code) and companies[edinet_code].industry)
                or "不明"
            )

            size_val = getattr(fin_rec, "bs_total_assets", None)
            size_val = float(size_val) if (size_val is not None and size_val > 0) else None

            inter_row: list[float] = []
            if build_interactions and use_macro:
                for fn, fv in zip(fin_features, fin_row):
                    for mn in macro_names:
                        inter_row.append(fv * macro_dict[mn])

            feat_row = fin_row + macro_row + mom_row + px_row + inter_row

            non_null = sum(1 for v in feat_row if v == v)
            if non_null / n_feat < min_coverage:
                continue

            labelled = False
            if has_future:
                c_snap, c_fut = closes[snap_idx], closes[snap_idx + HORIZON_WEEKS]
                if c_snap and c_fut and c_snap > 0 and c_fut > 0:
                    samples_by_ym[snap_ym].append((feat_row, math.log(c_fut / c_snap)))
                    sample_meta_by_ym[snap_ym].append((industry, size_val))
                    if return_stock_ids:
                        stock_ids_by_ym[snap_ym].append(edinet_code)
                    labelled = True
            if return_no_future and not labelled:
                # 計測専用（#1154）: 特徴量はそろったが答えを作れずに捨てた行
                no_future_by_ym[snap_ym].append(edinet_code)
                if return_no_future_rows:
                    # 計測専用（#1197）: その行の特徴量も（消えた行にも予想を出すため）
                    no_future_rows_by_ym[snap_ym].append((edinet_code, feat_row, industry, size_val))
            if labelled or is_current:
                for fn, status in value_status.items():
                    value_counts[fn][status] += 1

            if is_current:
                comp = companies.get(edinet_code)
                current_snaps[edinet_code] = (feat_row, {
                    "sec_code":     fin_rec.sec_code or (comp.sec_code if comp else ""),
                    "company_name": fin_rec.company_name or (comp.name if comp else edinet_code),
                    "industry":     industry,
                    "size":         size_val,
                    "price_rows":   price_rows,
                    "snap_date":    snap_date,
                })

    progress.emit("スナップショットを構築", n_companies, n_companies)
    if value_counts:
        logger.info("%s", format_value_asof_counts(value_counts))
    out: tuple = (dict(samples_by_ym), dict(sample_meta_by_ym), current_snaps, all_feat_names)
    if return_stock_ids:
        out += (dict(stock_ids_by_ym),)
    if return_no_future:
        out += (dict(no_future_by_ym),)
    if return_no_future_rows:
        out += (dict(no_future_rows_by_ym),)
    return out


# ── 特徴量選択（BIC） ──────────────────────────────────────────────────────

def select_features_bic(X: np.ndarray, y: np.ndarray, max_features: int) -> list[int]:
    """winsorize+zscore 正規化した上で LassoLarsIC(BIC) により特徴量を選択し、列インデックスを返す。

    M-1（macro_risk_return._select_macro_features）と M-1' per-stock 階層ベイズ
    （macro_beta_inference.select_shared_factors）が共有する「pooled BIC 選択」の実体
    （ADR-0002 §1・Considered Options）。L1 正則化が共線性をネイティブに処理する。
    選択は LASSO で行い、最終係数は呼び出し側の OLS/階層モデル再フィットで不偏化する。
    BIC 最小解が max_features を超える場合は |係数| 降順の上位 max_features に切り詰める。

    コスト計測（Issue #304・本番DB読取専用・M-1 max_features 6候補グリッド）: フルパイプライン
    199.08秒（本Issueの他3案適用後）のうち本関数の累計実行時間は31.49秒（15.82%）。
    無視できない割合だが単体では支配的ボトルネックではなく（残り84.18%は Walk-Forward CV・
    最終 OLS・全社スコアリング）、本 Issue のスコープでは高速化を見送る（`LassoLarsIC` 自体の
    アルゴリズム変更は統計的妥当性に影響し得るため4案の対象外）。max_features 候補間で
    選択結果（selected_names）が偶然一致するケースが実測でも観測された（30/40 候補で
    score 完全一致）ため、BIC 自体の高速化ではなく後続 CV の重複排除（`macro_risk_return.py`
    の `cv_by_selected_features` キャッシュ）で対処した。
    """
    from sklearn.linear_model import LassoLarsIC

    n_samples, n_cand = X.shape
    if n_samples < 5:
        return []

    X_norm = np.empty_like(X, dtype=float)
    for ci in range(n_cand):
        col_w, _, _ = winsorize(X[:, ci].tolist())
        col_n, _, _ = normalize(col_w, "zscore")
        X_norm[:, ci] = col_n
    y_w, _, _ = winsorize(list(y))
    y_n, _, _ = normalize(y_w, "zscore")
    y_np = np.asarray(y_n, dtype=float)

    try:
        model = LassoLarsIC(criterion="bic")
        model.fit(X_norm, y_np)
    except Exception:
        return []

    coef = model.coef_
    nz = [i for i in range(n_cand) if abs(coef[i]) > 1e-12]
    if not nz:
        return []
    nz.sort(key=lambda i: abs(coef[i]), reverse=True)
    return sorted(nz[:max_features])


# ── producer スコア ────────────────────────────────────────────────────────

def producer_scores(meta: dict, loadings: dict, macro_snapshot: dict | None = None) -> dict:
    """macro_beta 推論結果から per-stock μ・R_macro・R1' を算出（ADR-0002 §5）。"""
    factors = list(meta.get("selected_factors") or [])
    cov = meta.get("factor_cov") or []
    out: dict = {}
    for code, fmap in loadings.items():
        beta = [float(fmap.get(f, (0.0, None))[0]) for f in factors]
        rec: dict = {"r_macro": macro_risk_exposure(beta, cov) if (cov and beta) else 0.0}
        if macro_snapshot is not None:
            m = [float(macro_snapshot.get(f) or 0.0) for f in factors]
            se = [float(fmap.get(f, (0.0, 0.0))[1] or 0.0) for f in factors]
            a_mean, a_se = fmap.get("_intercept", (0.0, 0.0))
            a_se = float(a_se or 0.0)
            rec["mu"] = float(a_mean) + sum(b * mm for b, mm in zip(beta, m))
            rec["r1_prime"] = math.sqrt(a_se ** 2 + sum((s * mm) ** 2 for s, mm in zip(se, m)))
        out[code] = rec
    return out


def get_producer_scores(db: Any, macro_snapshot: dict | None = None) -> dict:
    """DB から macro_beta を読み producer_scores を返す。未蓄積なら {}（graceful degrade）。"""
    try:
        from database import get_macro_beta
        meta, loadings = get_macro_beta(db)
        if not meta or not loadings:
            return {}
        return producer_scores(meta, loadings, macro_snapshot)
    except Exception:
        return {}


def with_r_macro(db: Any, saved: dict, macro_snapshot: dict | None = None) -> dict:
    """保存済みの予測に共有 macro_beta の R_macro を合わせる＝`read_producer_scores` の契約の形（ADR-0004）。

    saved = {edinet_code: {"mu": float, "r1_prime": float|None}}（`database.get_*_producer`。予測の幅を持たない
    M-3・M-4 は `r1_prime` を省く）。戻り値は M-1 と同一形 {edinet_code: {mu, r_macro, r1_prime}}。
    R_macro が無い社（macro_beta 未蓄積を含む）は None。saved が空なら macro_beta も読まずに {} を返す。
    """
    if not saved:
        return {}
    r_macro_src = get_producer_scores(db, macro_snapshot)
    return {ec: {"mu":       float(rec["mu"]),
                 "r_macro":  (r_macro_src.get(ec) or {}).get("r_macro"),
                 "r1_prime": rec.get("r1_prime")}
            for ec, rec in saved.items()}


def cv_summary(folds: list) -> dict:
    """fold ごとの当てはまり（`r2`・`rmse`）を応答の `cv_metrics` の形にまとめる（M-2・M-6・M-7 が共有）。"""
    if not folds:
        return {"folds": [], "mean_r2": None, "mean_rmse": None, "n_folds": 0}
    return {
        "folds":     folds,
        "mean_r2":   round(statistics.mean(f["r2"] for f in folds), 4),
        "mean_rmse": round(statistics.mean(f["rmse"] for f in folds), 4),
        "n_folds":   len(folds),
    }


# ── アウトオブサンプル検証（OOF）: 無リーク walk-forward 予測のモデル評価（ADR-0004）──
# 既存「バックテスト」(/api/backtest・preset/as-of ポートフォリオ模擬) とは別概念。
# こちらは「μ̂ が将来リターンを順序付けるか」を OOF 予測のみで評価する（再学習・追加価格取得なし）。
# 全モデルが同じ関数で採点する（関数は ADR-0004 決定 5、全モデルへの配線は ADR-0018 決定 4）。

def _avg_ranks(vals: list) -> list:
    """同順位を平均順位に割り当てた順位列（1始まり）を返す。"""
    order = sorted(range(len(vals)), key=lambda i: vals[i])
    ranks = [0.0] * len(vals)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and vals[order[j + 1]] == vals[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0   # i..j の平均順位（1始まり）
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def _spearman(xs: list, ys: list) -> float | None:
    """Spearman 順位相関（= 順位の Pearson）。n<3 または無分散なら None。"""
    n = len(xs)
    if n < 3:
        return None
    rx, ry = _avg_ranks(xs), _avg_ranks(ys)
    mx, my = sum(rx) / n, sum(ry) / n
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    vx = sum((a - mx) ** 2 for a in rx)
    vy = sum((b - my) ** 2 for b in ry)
    if vx <= 0 or vy <= 0:
        return None
    return cov / math.sqrt(vx * vy)


def _industry_neutral_spearman(yhats: list, ytrues: list, industries: list) -> float | None:
    """業種中立 rank-IC（Issue #368・Grinold & Kahn 流の順位版）。

    各業種内で yhat/y_true をそれぞれ平均順位化→業種平均順位を引く（順位デミーン）→
    全業種をプールして Spearman を取る。これにより「素材>ハイテクを WTI で一括に並べる」
    ような**業種ベット（セクター傾斜）で稼いだ IC** を除去し、**業種内の真の銘柄選択力**
    だけを測る。単独銘柄の業種はデミーンで消える（情報量ゼロ）ため除外する。
    有効ペア<3 または無分散なら None。
    """
    groups: dict = defaultdict(list)
    for i, ind in enumerate(industries):
        groups[ind].append(i)
    dyh: list[float] = []
    dyt: list[float] = []
    for idxs in groups.values():
        if len(idxs) < 2:
            continue
        ry = _avg_ranks([yhats[i] for i in idxs])
        rt = _avg_ranks([ytrues[i] for i in idxs])
        my = sum(ry) / len(ry)
        mt = sum(rt) / len(rt)
        dyh.extend(r - my for r in ry)
        dyt.extend(r - mt for r in rt)
    return _spearman(dyh, dyt)


def _jaccard_nonoverlap(a: set, b: set) -> float | None:
    """1 − |a∩b|/|a∪b|（両集合とも空なら None）。分位メンバーシップの入替割合＝実効ターンオーバー。"""
    union = a | b
    if not union:
        return None
    return 1.0 - len(a & b) / len(union)


def build_oof_meta(stock_ids_by_ym: dict | None, sample_meta_by_ym: dict, yms) -> dict:
    """oof_backtest 用の {ym: [(stock_id, industry), ...]} を残差と同順で組む（Issue #368）。

    build_snapshots は samples_by_ym / sample_meta_by_ym / stock_ids_by_ym を同一サンプル順で
    返し、walk_forward_cv_monthly の残差もその順序を保存する（r3_buckets や
    macro_ensemble._align が依拠する既存契約）。よって index で 1:1 突合できる。
      sample_meta_by_ym[ym][j] = (industry, size)（build_snapshots 出力）。
      stock_ids_by_ym[ym][j]  = edinet_code（return_stock_ids=True 時・None 可＝ターンオーバー無効）。
    """
    meta: dict = {}
    for ym in yms:
        metas = sample_meta_by_ym.get(ym, [])
        sids = (stock_ids_by_ym or {}).get(ym, [])
        meta[ym] = [
            (sids[j] if j < len(sids) else None,
             metas[j][0] if j < len(metas) else None)
            for j in range(len(metas))
        ]
    return meta


# ── 信頼度（R3 と r1_prime）: 予測の外れ方を業種×サイズごとに集計する ──────────────
# どちらも無リーク walk-forward OOF 残差から作る。リスクの軸ではない（CONTEXT.md「結果リスクと信頼度の分離」）。
#   R3       … √平均二乗残差。分析画面の表示と足切りゲートに使う（保存しない）
#   r1_prime … |残差| の τ 分位＝分割コンフォーマルの区間半幅。producer の表へ保存する
# バケット（業種×サイズ三分位）→業種→global の順に、最小標本数を満たす最も細かい粒度を採用する。
#
# **サイズ三分位の境目を決める月は 2 つで違う**: R3 は残差のある月（walk-forward のテスト月）の社だけ、
# r1_prime は `meta_by_ym` の全部の月の社。そのため同じ社が違うバケットに入ることがある
# （複製だったころは「同一」と書かれていた・ADR-0020 の 2026-12-24 追記）。そろえないと決めた（同 2026-12-25 追記）。
R3_MIN_BUCKET_N = 5          # R3 でその粒度を採用する最小残差数（未満は下位粒度へ）


def _size_thresholds(meta_by_ym: dict, yms) -> tuple | None:
    """`yms` の月の (sector, size) から size 三分位閾値 (t1,t2) を返す（値が3つ未満なら None）。"""
    sizes = sorted(size for ym in yms for (_sector, size) in meta_by_ym.get(ym, [])
                   if size is not None and size > 0)
    if len(sizes) < 3:
        return None
    return (sizes[len(sizes) // 3], sizes[2 * len(sizes) // 3])


def _size_bucket(size: float | None, thresholds: tuple | None) -> str | None:
    """総資産を S/M/L の三分位バケットへ割当てる。サイズ/閾値欠損は None。"""
    if size is None or size <= 0 or thresholds is None:
        return None
    t1, t2 = thresholds
    return "S" if size < t1 else ("M" if size < t2 else "L")


def r3_buckets(residuals_by_ym: dict, meta_by_ym: dict) -> dict:
    """OOF 残差を (sector, size三分位) バケットへ集計する（引数の形は `conformal_bucket_halfwidths` と同じ）。

    返り値は二乗残差の累積 {(sector,bucket):[sse,n]} / {sector:[sse,n]} / [sse,n] と
    三分位閾値。実 RMSE と粒度フォールバックは `r3_for` が担う。
    サイズ閾値は「残差を持つサンプル」の母集団から決め、現企業へも同閾値を適用する。
    """
    thresholds = _size_thresholds(meta_by_ym, residuals_by_ym)
    bucket: dict = defaultdict(lambda: [0.0, 0])
    sector: dict = defaultdict(lambda: [0.0, 0])
    glob = [0.0, 0]
    for ym, resids in residuals_by_ym.items():
        metas = meta_by_ym.get(ym, [])
        for k, (yhat, ytrue) in enumerate(resids):
            if k >= len(metas):
                break  # 添字対応が崩れた場合の安全策（通常は同長）
            sec, size = metas[k]
            e2 = (ytrue - yhat) ** 2
            glob[0] += e2; glob[1] += 1
            if sec:
                s = sector[sec]; s[0] += e2; s[1] += 1
                bkt = _size_bucket(size, thresholds)
                if bkt is not None:
                    b = bucket[(sec, bkt)]; b[0] += e2; b[1] += 1
    return {
        "bucket":     dict(bucket),
        "sector":     dict(sector),
        "global":     glob,
        "thresholds": thresholds,
    }


def r3_for(sector: str | None, size: float | None, r3_data: dict) -> float | None:
    """企業の (sector, size) から R3 = √(平均二乗残差) を返す。
    (sector,bucket) → sector → global の順に、最小残差数を満たす最も細かい粒度を採用。"""
    def _rmse(acc) -> float | None:
        return math.sqrt(acc[0] / acc[1]) if (acc and acc[1] > 0) else None

    bkt = _size_bucket(size, r3_data.get("thresholds"))
    if sector and bkt is not None:
        acc = r3_data["bucket"].get((sector, bkt))
        if acc and acc[1] >= R3_MIN_BUCKET_N:
            return _rmse(acc)
    if sector:
        acc = r3_data["sector"].get(sector)
        if acc and acc[1] >= R3_MIN_BUCKET_N:
            return _rmse(acc)
    return _rmse(r3_data.get("global"))


# ── コンフォーマル予測区間（r1_prime・Issue #365・分割コンフォーマル）────────────
# XGBoost（M-2）は OLS のような閉形式の予測 SE を持たない。代わりに無リーク
# walk-forward OOF 残差の絶対値の τ 分位を区間半幅（r1_prime）とする分割コンフォーマル
# （Lei et al. 2018, JASA DOI:10.1080/01621459.2017.1307116）で確実性軸を与える。
# marginal 版（全銘柄一定半幅）では銘柄ごとの確実性の差が出ないため、業種×サイズ三分位の
# バケット条件付きで per-stock 化する（Koenker & Bassett 1978 の分位のノンパラ近似・ADR-0020）。
# τ は狙いの水準で、必ず収まるという意味ではない。標本数の補正（⌈(n+1)τ⌉ 番目を使う）を入れていないので、標本の少ない
# バケットでは τ に届かない（20 件で約 86%）。入れない理由は ADR-0020 の 2026-12-25 追記。
CONFORMAL_TAU = 0.9          # 狙う被覆水準（|resid| の 0.9 分位＝片側 90% を半幅とする）
CONFORMAL_MIN_BUCKET = 20    # τ 分位を使う最小の |resid| 標本数（未満は下位粒度へ）


def conformal_bucket_halfwidths(residuals_by_ym: dict, meta_by_ym: dict,
                                tau: float = CONFORMAL_TAU,
                                min_bucket: int = CONFORMAL_MIN_BUCKET) -> dict:
    """OOF 残差 |resid| の τ 分位を (業種×サイズ)/業種/global 粒度で集計し半幅マップを返す。

    residuals_by_ym = {ym: [(yhat, ytrue), ...]}（walk_forward_cv_monthly の return_residuals=True）。
    meta_by_ym[ym][k] = (sector, size)（build_snapshots の sample_meta_by_ym・残差と同順）。
    返り値: {"bucket":{(sec,bkt):hw}, "sector":{sec:hw}, "global":hw|None,
             "thresholds":(t1,t2)|None, "tau":tau}。半幅は該当粒度の標本数 >= min_bucket の
    ときのみ格納（未満は conformal_halfwidth_for が下位粒度へフォールバック）。"""
    thresholds = _size_thresholds(meta_by_ym, meta_by_ym)   # 全部の月（R3 は残差のある月だけ）
    bkt_abs: dict = defaultdict(list)
    sec_abs: dict = defaultdict(list)
    glob_abs: list = []
    for ym, resids in residuals_by_ym.items():
        metas = meta_by_ym.get(ym, [])
        for k, (yhat, ytrue) in enumerate(resids):
            if k >= len(metas):
                break  # 添字対応が崩れた場合の安全策（通常は同長）
            sec, size = metas[k]
            ae = abs(ytrue - yhat)
            glob_abs.append(ae)
            if sec:
                sec_abs[sec].append(ae)
                b = _size_bucket(size, thresholds)
                if b is not None:
                    bkt_abs[(sec, b)].append(ae)

    def _q(vals):
        return float(np.quantile(vals, tau)) if len(vals) >= min_bucket else None

    return {
        "bucket":     {k: q for k, v in bkt_abs.items() if (q := _q(v)) is not None},
        "sector":     {k: q for k, v in sec_abs.items() if (q := _q(v)) is not None},
        "global":     (float(np.quantile(glob_abs, tau)) if glob_abs else None),
        "thresholds": thresholds,
        "tau":        tau,
    }


def conformal_halfwidth_for(sector, size, data: dict) -> float | None:
    """企業の (sector, size) から r1_prime（区間半幅）を返す。bucket→sector→global フォールバック。"""
    if not data:
        return None
    bkt = _size_bucket(size, data.get("thresholds"))
    if sector and bkt is not None:
        hw = data["bucket"].get((sector, bkt))
        if hw is not None:
            return hw
    if sector:
        hw = data["sector"].get(sector)
        if hw is not None:
            return hw
    return data.get("global")


def quantile_period_ok(pairs: list, n_quantiles: int) -> bool:
    """この期を分位で測る指標に入れてよいか（`oof_backtest` と `momentum_gate.quantile_risk_profile` が共有）。

    pairs = [(yhat, y_true), ...]。期内サンプルが n_quantiles*2 未満の期と、yhat が全行同じ期を外す。
    後者は安定ソートで入力の順（＝社の順）のまま分位へ切られ、値が社の順で決まるため（#977）。
    rank-IC（`_spearman`）が無分散で外す期と揃う。上位K社の参考指標（#1041）は n_quantiles=K で
    呼ぶ（期内サンプルが 2K 未満の期をその K から外す）。
    """
    if len(pairs) < n_quantiles * 2:
        return False
    yhats = [p[0] for p in pairs]
    return min(yhats) != max(yhats)


def _top_k_shares(yhats: list, desc: list, k: int) -> tuple[dict, dict]:
    """yhat 降順の上位 k 枠に各行が入る取り分と、NDCG の割引の取り分（#1041）。

    desc = yhat 降順の index 列。予測が同じ行のかたまりは、そのかたまりが占める順位の枠を均等に
    分ける＝同点を無作為に並べたときの期待値（McSherry & Najork 2008）。境目の社が入力の順
    （＝社の順）で決まらない（#977 と同じ理由）。割引は 1/log2(順位+1)（Järvelin & Kekäläinen 2002）。
    戻り値は {index: 枠の取り分（0〜1）} と {index: 割引の取り分}。上位 k 枠に掛からない行は入らない。
    """
    shares: dict[int, float] = {}
    discounts: dict[int, float] = {}
    n = len(desc)
    pos = 0
    while pos < min(k, n):
        end = pos
        while end + 1 < n and yhats[desc[end + 1]] == yhats[desc[pos]]:
            end += 1
        size = end - pos + 1
        last = min(end, k - 1)   # かたまりのうち上位 k 枠に掛かる最後の順位（0始まり）
        share = (last - pos + 1) / size
        disc = sum(1.0 / math.log2(p + 2) for p in range(pos, last + 1)) / size
        for i in desc[pos:end + 1]:
            shares[i] = share
            discounts[i] = disc
        pos = end + 1
    return shares, discounts


def _top_k_period(ytrues: list, shares: dict, discounts: dict, gains: list, mean_y: float,
                  k: int, base_rate: float) -> tuple[float, float, float, float, float | None]:
    """1 期の上位 k 社の (超過リターン, precision, NDCG, 実現順位の平均, lift)（#1041・#1156）。

    期の選別は呼び出し側が行う。gains は y_true の期内順位を 0〜1 に正規化したもの（最下位 0・最上位 1）。
    NDCG は理想の並び（gains の降順）の DCG で割る。期内サンプルが 2 以上なら最上位の gain が正なので
    分母は 0 にならない。実現順位の平均は上位 k 枠の gains の平均（でたらめな並びで約 0.5）で、
    1 社の大勝ちに引っ張られない。base_rate は期内で y_true が平均を上回った社の割合で、lift は
    precision ÷ base_rate（全社同じ値で base_rate が 0 の期は None）。
    """
    top_mean = sum(w * ytrues[i] for i, w in shares.items()) / k
    precision = sum(w for i, w in shares.items() if ytrues[i] > mean_y) / k
    dcg = sum(d * gains[i] for i, d in discounts.items())
    ideal = sorted(gains, reverse=True)[:k]
    idcg = sum(g / math.log2(p + 2) for p, g in enumerate(ideal))
    pct_rank = sum(w * gains[i] for i, w in shares.items()) / k
    lift = precision / base_rate if base_rate > 0 else None
    return top_mean - mean_y, precision, dcg / idcg, pct_rank, lift


def oof_backtest(residuals_by_ym: dict, n_quantiles: int = 5, cost_bps: float = 0.0,
                 meta_by_ym: dict | None = None, rebalance_per_year: float | None = None,
                 tau: float = CONFORMAL_TAU) -> dict:
    """無リーク OOF 予測から「アウトオブサンプル検証（OOF）」指標を算出する（ADR-0004）。

    residuals_by_ym = {test_ym: [(yhat, y_true), ...]}（walk_forward_cv_monthly の
    return_residuals=True 出力・テストサンプル順）。再学習・追加の価格取得は不要。

    手法（ADR-0004「分位の作り方」）:
      - 各 test_ym 内で yhat を横断ランク→ n_quantiles 分位→分位平均 y_true（期内）
        →期間平均（per-period cross-sectional・μ̂ 水準の時系列ドリフトに頑健）。
      - rank-IC = Spearman(yhat, y_true) を fold 毎→ mean/std/n。
      - long_short_spread = top分位平均 − bottom分位平均（期間平均）。
      - hit_rate = top分位 > bottom分位 だった期の割合。
      - short_side_spread = 期内全体平均 − bottom分位平均（期間平均・Issue #402）。売り判定
        （売り候補ランキングは予測の下位を売る）専用の識別力。正なら売り候補が市場平均を下回った。
        short_side_hit_rate はそれが成立した期の割合、short_side_spread_by_period は per-fold 系列。
      - 期内サンプルが n_quantiles*2 未満の期は分位計算から自動除外（IC には使用）。
      - yhat が全行同じ期も分位計算から除外（同点が社の順で分位へ切られるため・#977）。rank-IC も
        無分散で外すので、分位系と IC 系の期が揃う。判定は `quantile_period_ok`。
    quantile_returns[0]=最低 μ̂ バケット, [-1]=最高 μ̂ バケットの実現リターン。

    cost_bps（Issue #316）: 片道売買コスト（bp、1bp=0.01%）。long_short_spread は毎期
    ロング・ショートを1回転する前提のため、往復（買い+売り）で2倍控除した
    long_short_spread_net を併記する（デフォルト0＝控除なし・既存キーは不変）。
    このコストは「期」1回あたりの控除であり、期の頻度（週次/月次）はホライズン
    ごとに異なる（ADR-0012）ため、複数モデルの spread を跨いで cost_bps ベースで
    直接比較する場合は呼び出し側で頻度差を考慮すること。

    meta_by_ym（Issue #368・任意）: {test_ym: [(stock_id, industry), ...]}。residuals_by_ym と
    同順（build_oof_meta が組む）。渡すと以下を追加算出する（無印キーは不変・後方互換）:
      - rank_ic_industry_neutral: 業種内で順位デミーンしてから Spearman（業種ベットを除去した
        真の銘柄選択力）。期毎に算出しサンプル数で加重平均。industry が None の行は除外。
      - effective_turnover: 隣接期の top/bottom 分位メンバーシップ（stock_id）の Jaccard 非重複
        （入替割合）の平均。安定・低回転モデルほど小さい。stock_id が無ければ None。
      - breakeven_cost_bps: エッジ（gross spread）を実効ターンオーバーで割り戻し、片道コスト何 bp で
        long_short_spread が消えるか＝ gross·50/turnover（cost_bps 換算と同一規約）。頻度依存の
        gross/turnover が比で相殺されるため、リバランス頻度に依らずモデル横断で直接比較できる
        単一スカラー（Grinold & Kahn "Active Portfolio Management" の turnover 調整）。
      - long_short_spread_net_turnover: gross − (cost_bps/100)·2·turnover（実効回転で控除・#316 の
        100%回転固定版 long_short_spread_net の一般化）。
    rebalance_per_year（任意）: 年間リバランス回数。渡すと annual_turnover（＝実効回転×頻度）を
    参考値として併記する（breakeven_cost_bps 自体は頻度不変）。

    上位K社の参考指標（#1041・ADR-0069・**判定には使わない**＝主審は rank-IC のまま）。K は
    `TOP_K_REFERENCE`。各期で yhat の上位 K 社を取り、予測が同じ社が境目をまたぐときは枠を均等に
    分ける（`_top_k_shares`）。期内サンプルが 2K 未満の期と yhat が全行同じ期はその K から外す
    （`quantile_period_ok(pairs, K)`）。いずれも期間平均で、top_k[str(K)] に入る:
      - excess_return: 上位 K 社の y_true 平均 − 期内全体平均。期別系列は
        top_k_excess_return_by_period[str(K)]（拒否権の対比較・#1044 が読む）。
      - precision: 上位 K 社のうち y_true が期内平均を上回った社の割合。
      - ndcg: gain＝y_true の期内順位を 0〜1 に正規化、割引 1/log2(順位+1) の NDCG@K。
      - mean_pct_rank（#1156）: 上位 K 社の gain（y_true の期内順位 0〜1）の平均。でたらめな並びで
        約 0.5・完全に当てて 1−(K−1)/(2(m−1))。1 社の大勝ちに引っ張られない。期別系列は
        top_k_pct_rank_by_period[str(K)]。
      - lift（#1156）: precision ÷ 期内の基準率（y_true が期内平均を上回った社の割合）を期ごとに出した
        平均。値動きは右に裾が長く基準率が 0.5 より小さく期ごとに違うので、その違いをならす。
        基準率が 0 の期（全社同じ値）は lift だけから外す。
    top_decile_rank_ic: yhat 上位 1/`TOP_DECILE_DIVISOR`（切り上げ・境目の同点は全部入れる）の中だけの
      Spearman の期間平均。3 社未満・無分散の期は外す（`_spearman`）。
    """
    yms = sorted(residuals_by_ym.keys())
    n_oof = sum(len(residuals_by_ym[y]) for y in yms)

    # rank-IC（fold 毎・サンプル<3 の期は除外）。ym→ic を保持し、モデル間の
    # 「共通 test 期ペアリング」（model_stats.paired_ic_significance・Issue #369）へ供する。
    # 業種中立 rank-IC（Issue #368・meta_by_ym 有時のみ）: 同じ第1ループで期毎に算出し
    # (ic, 有効n) を蓄積してサンプル数加重平均する。
    ic_by_period: dict[str, float] = {}
    in_ic_pairs: list[tuple[float, int]] = []
    for ym in yms:
        pairs = residuals_by_ym[ym]
        ic = _spearman([p[0] for p in pairs], [p[1] for p in pairs])
        if ic is not None:
            ic_by_period[ym] = ic
        if meta_by_ym is not None:
            metas = meta_by_ym.get(ym, [])
            idxs = [i for i in range(len(pairs)) if i < len(metas) and metas[i][1] is not None]
            if len(idxs) >= 3:
                nic = _industry_neutral_spearman(
                    [pairs[i][0] for i in idxs],
                    [pairs[i][1] for i in idxs],
                    [metas[i][1] for i in idxs],
                )
                if nic is not None:
                    in_ic_pairs.append((nic, len(idxs)))
    ics = list(ic_by_period.values())
    ic_mean = statistics.mean(ics) if ics else None
    ic_std = statistics.pstdev(ics) if len(ics) > 1 else (0.0 if ics else None)
    in_ic_n = len(in_ic_pairs)
    _in_w = sum(n for _, n in in_ic_pairs)
    in_ic_mean = (sum(ic * n for ic, n in in_ic_pairs) / _in_w) if _in_w else None

    # 期内横断分位リターン（各期で yhat 昇順→ n_quantiles 等分→分位平均 y_true）
    q_sums = [0.0] * n_quantiles
    q_periods = 0
    ls_spreads: list[float] = []
    hits = 0
    # 単調性（Issue #369）: top-bottom spread へ畳むと中間分位の U 字/非単調が隠れる。
    # 期毎に Spearman(分位idx, 分位平均) と隣接分位の正順数を蓄積し model_stats で畳む。
    q_idx = list(range(n_quantiles))
    mono_spearmans: list[float] = []
    adj_increasing = 0
    adj_total = 0
    # 実効ターンオーバー（Issue #368・meta_by_ym 有時）: 分位計算対象の各期で top/bottom
    # 分位の stock_id 集合を保持し、後段で隣接期の Jaccard 非重複を平均する。yms は昇順の
    # ため append 順＝時系列順。
    membership: list[tuple[set, set]] = []
    # 売り側（ショート側）識別力（Issue #402）: 売り候補ランキングは予測の**下位**を売る。
    # long_short_spread は top 分位の強さに引っ張られるため、売りに使う予測を選ぶ材料に
    # ならない（top が強いだけのモデルでも spread は大きくなる）。ロングオンリーの
    # 保有者にとっての売りの価値は「市場平均 − 売り候補平均」なので、期内全体平均を
    # ベンチマークに bottom 分位の劣後幅を測る。正なら売り候補が市場平均を下回った＝有効。
    ss_spread_by_period: dict[str, float] = {}
    ss_hits = 0
    for ym in yms:
        pairs = residuals_by_ym[ym]
        if not quantile_period_ok(pairs, n_quantiles):
            continue
        metas = meta_by_ym.get(ym, []) if meta_by_ym is not None else []
        order = sorted(range(len(pairs)), key=lambda i: pairs[i][0])   # yhat 昇順（index）
        m = len(order)
        q_means = []
        top_ids: set = set()
        bot_ids: set = set()
        for q in range(n_quantiles):
            lo = q * m // n_quantiles
            hi = (q + 1) * m // n_quantiles
            seg = order[lo:hi]
            q_means.append(sum(pairs[i][1] for i in seg) / len(seg))
            if meta_by_ym is not None:
                sid_set = {metas[i][0] for i in seg if i < len(metas) and metas[i][0] is not None}
                if q == n_quantiles - 1:
                    top_ids = sid_set
                elif q == 0:
                    bot_ids = sid_set
        for q in range(n_quantiles):
            q_sums[q] += q_means[q]
        q_periods += 1
        if meta_by_ym is not None:
            membership.append((top_ids, bot_ids))
        ls = q_means[-1] - q_means[0]   # top（高 yhat）− bottom（低 yhat）
        ls_spreads.append(ls)
        if ls > 0:
            hits += 1
        # 売り側 spread（Issue #402）: 期内全体平均 − bottom 分位平均。分位平均は
        # 等分セグメントの単純平均だが端数（m % n_quantiles）で分位サイズが不均一に
        # なりうるため、ベンチマークは q_means の平均ではなく全サンプル平均で取る。
        ss = sum(p[1] for p in pairs) / m - q_means[0]
        ss_spread_by_period[ym] = ss
        if ss > 0:
            ss_hits += 1
        sp = _spearman(q_idx, q_means)   # 分位idx と 分位平均の順位相関（+1=完全単調）
        if sp is not None:
            mono_spearmans.append(sp)
        for i in range(n_quantiles - 1):
            adj_total += 1
            if q_means[i + 1] > q_means[i]:
                adj_increasing += 1

    quantile_returns = [round(s / q_periods, 6) for s in q_sums] if q_periods else []
    long_short_spread = round(statistics.mean(ls_spreads), 6) if ls_spreads else None
    hit_rate = round(hits / q_periods, 4) if q_periods else None
    short_side_spread = (round(statistics.mean(ss_spread_by_period.values()), 6)
                         if ss_spread_by_period else None)
    short_side_hit_rate = (round(ss_hits / len(ss_spread_by_period), 4)
                           if ss_spread_by_period else None)

    round_trip_cost_pct = cost_bps / 100.0 * 2
    long_short_spread_net = (
        round(long_short_spread - round_trip_cost_pct, 6) if long_short_spread is not None else None
    )

    # ── 実効ターンオーバー → ネット / ブレークイーブンbps（Issue #368）─────────────
    # 隣接期の top・bottom 分位メンバーシップの Jaccard 非重複を平均。t=0 は完全据置、
    # t=1 は毎期総入替。gross・turnover はともにリバランス頻度に比例するため breakeven は
    # 比で頻度不変（モデル横断で直接比較可能な単一スカラー）。
    effective_turnover = None
    if len(membership) >= 2:
        ts: list[float] = []
        for (t0, b0), (t1, b1) in zip(membership, membership[1:]):
            parts = [x for x in (_jaccard_nonoverlap(t0, t1), _jaccard_nonoverlap(b0, b1))
                     if x is not None]
            if parts:
                ts.append(sum(parts) / len(parts))
        effective_turnover = round(statistics.mean(ts), 6) if ts else None

    long_short_spread_net_turnover = (
        round(long_short_spread - round_trip_cost_pct * effective_turnover, 6)
        if (long_short_spread is not None and effective_turnover is not None) else None
    )
    # gross·50/turnover: net = gross − (cost_bps/100)·2·turnover = 0 を解いた片道コスト[bp]。
    breakeven_cost_bps = (
        round(long_short_spread * 50.0 / effective_turnover, 2)
        if (long_short_spread is not None and long_short_spread > 0
            and effective_turnover is not None and effective_turnover > 0) else None
    )
    annual_turnover = (
        round(effective_turnover * rebalance_per_year, 4)
        if (effective_turnover is not None and rebalance_per_year) else None
    )

    # ── コンフォーマル区間の被覆診断（Issue #365）─────────────────────────────
    # honest split-conformal 被覆率: 各 test 期を、それより前の全 test 期の |resid| で較正した
    # marginal 半幅（τ 分位）で被覆判定し、標本加重平均する（Lei et al. 2018 の妥当性検査）。
    # 追加学習・Egress ゼロ。marginal（全銘柄一定半幅）で、per-stock バケット化は producer 側
    # （conformal_bucket_halfwidths）が別途担う。yms は昇順なので calib は過去の期だけ。ただし 52 週先を予測する
    # モデル（M-3 以外）の test 月は 3 か月おきなので、直前 3 期ぶんは test 月の時点でまだ答えが出ていない
    # （影響は模擬計算で 0〜0.4 ポイント・ADR-0020 の 2026-12-25 追記）。
    cov_covered = 0
    cov_total = 0
    calib_abs: list = []
    for ym in yms:
        if len(calib_abs) >= CONFORMAL_MIN_BUCKET:
            hw = float(np.quantile(calib_abs, tau))
            for yhat, ytrue in residuals_by_ym[ym]:
                cov_total += 1
                if abs(ytrue - yhat) <= hw:
                    cov_covered += 1
        calib_abs.extend(abs(ytrue - yhat) for yhat, ytrue in residuals_by_ym[ym])
    interval_coverage = round(cov_covered / cov_total, 4) if cov_total else None
    interval_halfwidth = round(float(np.quantile(calib_abs, tau)), 6) if calib_abs else None

    # 分位単調性の畳み込み（純後処理・Egress ゼロ）。model_stats はブートストラップに
    # stdlib random のみ使用（seed 固定で決定的）。
    from model_stats import monotonicity_summary
    monotonicity = monotonicity_summary(mono_spearmans, adj_increasing, adj_total)

    # ── 上位K社の参考指標（#1041・ADR-0069）──────────────────────────────────
    # 参考（判定には使わない）。上の分位系とは別のループで、既存の値には触れない。
    top_k_rows: dict[int, dict[str, tuple[float, float, float]]] = {k: {} for k in TOP_K_REFERENCE}
    top_decile_ics: list[float] = []
    for ym in yms:
        pairs = residuals_by_ym[ym]
        m = len(pairs)
        if m == 0:
            continue
        yhats = [p[0] for p in pairs]
        ytrues = [p[1] for p in pairs]
        desc = sorted(range(m), key=lambda i: yhats[i], reverse=True)   # yhat 降順（index）
        n_top = -(-m // TOP_DECILE_DIVISOR)
        top = [i for i in desc if yhats[i] >= yhats[desc[n_top - 1]]]   # 境目の同点は全部入れる
        dic = _spearman([yhats[i] for i in top], [ytrues[i] for i in top])
        if dic is not None:
            top_decile_ics.append(dic)
        valid_k = [k for k in TOP_K_REFERENCE if quantile_period_ok(pairs, k)]
        if not valid_k:
            continue
        mean_y = sum(ytrues) / m
        gains = [(r - 1.0) / (m - 1) for r in _avg_ranks(ytrues)]
        base_rate = sum(1 for y in ytrues if y > mean_y) / m
        for k in valid_k:
            shares, discounts = _top_k_shares(yhats, desc, k)
            top_k_rows[k][ym] = _top_k_period(ytrues, shares, discounts, gains, mean_y, k, base_rate)
    top_k: dict[str, dict] = {}
    top_k_excess_return_by_period: dict[str, dict] = {}
    top_k_pct_rank_by_period: dict[str, dict] = {}
    for k, rows in top_k_rows.items():
        vals = list(rows.values())
        lifts = [v[4] for v in vals if v[4] is not None]
        top_k[str(k)] = {
            "n_periods":     len(vals),
            "excess_return": round(statistics.mean(v[0] for v in vals), 6) if vals else None,
            "precision":     round(statistics.mean(v[1] for v in vals), 4) if vals else None,
            "ndcg":          round(statistics.mean(v[2] for v in vals), 4) if vals else None,
            "mean_pct_rank": round(statistics.mean(v[3] for v in vals), 4) if vals else None,
            "lift":          round(statistics.mean(lifts), 4) if lifts else None,
        }
        top_k_excess_return_by_period[str(k)] = {ym: round(v[0], 6) for ym, v in rows.items()}
        top_k_pct_rank_by_period[str(k)] = {ym: round(v[3], 6) for ym, v in rows.items()}

    return {
        "n_quantiles":        n_quantiles,
        "n_periods":          len(yms),
        "n_periods_quantile": q_periods,
        "n_oof_samples":      n_oof,
        "quantile_returns":   quantile_returns,
        "rank_ic": {
            "mean": round(ic_mean, 4) if ic_mean is not None else None,
            "std":  round(ic_std, 4) if ic_std is not None else None,
            "n":    len(ics),
        },
        # per-fold IC（ym→ic）: モデル間の共通 test 期ペアリング用（Issue #369）。
        "rank_ic_by_period":     {ym: round(v, 6) for ym, v in ic_by_period.items()},
        # 業種中立 rank-IC（Issue #368・meta_by_ym 有時のみ非 None）。
        "rank_ic_industry_neutral": {
            "mean": round(in_ic_mean, 4) if in_ic_mean is not None else None,
            "n":    in_ic_n,
        },
        "monotonicity":          monotonicity,
        "long_short_spread":     long_short_spread,
        "hit_rate":              hit_rate,
        # 売り側識別力（Issue #402・売りに使う予測を選ぶため）。期内全体平均 − bottom
        # 分位平均の期間平均／勝率／per-fold 系列（model_stats.paired_ic_significance で
        # モデル間の共通 test 期ペアリング検定に渡せる形）。
        "short_side_spread":           short_side_spread,
        "short_side_hit_rate":         short_side_hit_rate,
        "short_side_spread_by_period": {ym: round(v, 6) for ym, v in ss_spread_by_period.items()},
        "cost_bps":              cost_bps,
        "long_short_spread_net": long_short_spread_net,
        # ターンオーバー調整（Issue #368・meta_by_ym 有時のみ非 None）。
        "effective_turnover":             effective_turnover,
        "annual_turnover":                annual_turnover,
        "long_short_spread_net_turnover": long_short_spread_net_turnover,
        "breakeven_cost_bps":             breakeven_cost_bps,
        # コンフォーマル区間の被覆診断（Issue #365・全モデル family-wide）。honest
        # walk-forward split-conformal の実測被覆率。理想は ≈ interval_tau。
        "interval_coverage":   interval_coverage,
        "interval_tau":        tau,
        "interval_halfwidth":  interval_halfwidth,
        "n_interval_calib":    cov_total,
        # 上位K社の参考指標（#1041・ADR-0069・判定には使わない）。キーは str(K)（JSON へ出しても同じ形）。
        "top_k":                         top_k,
        "top_k_excess_return_by_period": top_k_excess_return_by_period,
        # 上位K社の実現順位の平均の期別系列（#1156）。外れ値に引っ張られない物差しで #1044 の
        # K の規則をやり直す計測の入力。夜間の診断値には残さない（上の超過リターンの系列と同じ）。
        "top_k_pct_rank_by_period":      top_k_pct_rank_by_period,
        "top_decile_rank_ic": {
            "mean": round(statistics.mean(top_decile_ics), 4) if top_decile_ics else None,
            "n":    len(top_decile_ics),
        },
    }


# ── 画面の並びの採点（U = μ̂ − λR・#1042・ADR-0069）──────────────────────────────
# M-1 / M-2 / M-3 の画面は U = μ̂ − λR の順に並ぶが、`oof_backtest` は μ̂ の順で採点する（予想の採点）。
# ここは同じ OOF 予測を、画面の既定の λ・横軸で U へ置き換えて採点し直す（画面の並びの採点）。
# **参考で、判定（昇格・退役・探索・▲▼）には使わない**。部品は `scripts/momentum_gate.py` の
# `--risk-axis` と共有する（本番コードから scripts を import しないので、正本をこちらに置く）。

RISK_AXES = ("r2", "r_macro")


def display_ordering_defaults(schema: dict, default_axis: str = "r2") -> tuple[float, str]:
    """画面が既定で出す並びの `(λ, 横軸)`。プラグインの `params_schema` の既定だけから取る。

    利用者が画面で動かした λ ではなく既定を使う（λ は好みのつまみで、モデルの成績を λ に依存させない・
    ADR-0069）。横軸の選択肢を持たないプラグイン（M-3 は R_macro 固定）は `default_axis` を返す。
    `momentum_gate.production_risk` もここを通る（λ の源を2つにしない・#808）。
    """
    params = coerce_params(schema, {})
    return float(params.get("lambda_risk") or 0.0), str(params.get("risk_axis") or default_axis)


def risk_by_ym(axis: str | None, prices_by_co: dict, ids_by_ym: dict,
               producer: dict) -> dict[tuple, float]:
    """`{(ym, edinet_code): R}` を返す。`axis` は `RISK_AXES` の値（`None` は軸なし）。

    **`r2` は時点再現できる。** `_realized_vol` を月末を `ref_date` として呼ぶので、見るのは
    その月までの52週だけ＝未来を見ない。本番の M-1 と同じ関数を呼び、ボラの計算を書き写さない。
    社ごとに `_vol_index` で一度だけ下ごしらえし、月末ごとの呼び出しを直近の行だけにする（#1042）。
    値は素の呼び出しと同じで、合成データ（1,000社×800週・28期）では約2倍速い。残りの大半は
    `_realized_vol` の `statistics.stdev` で、式を変えると本番の R2 が動くので削らない。

    **`r_macro` は時点再現できない。** `get_producer_scores` が返すのは
    `r_macro = √(βᵀΣ_macroβ)` で、β も Σ_macro も**単一 run のスナップショット**である
    （`macro_beta_loadings` に時点列が無く、run は 2026-07 以降の数本しかない）。したがって
    過去のどの月に当てても「その月より後のデータで推定した β」になる。#709 はこれを
    **未来情報を与えた場合の上限**として測ると決めた——ここで負ければ採用しないと結論できる。

    副作用として `r_macro` は**銘柄ごとの定数**（月で変わらない）になる。つまりこの軸は
    「マクロか実現ボラか」と「静的か動的か」を同時に動かす。分離には3つ目の条件が要り、
    #709 のスコープ外（判定文と JSON に注意書きを出す）。
    """
    if axis is None:
        return {}
    out: dict[tuple, float] = {}
    if axis == "r_macro":
        for ym, ids in ids_by_ym.items():
            for ec in ids:
                v = (producer.get(ec) or {}).get("r_macro")
                if v is not None:
                    out[(ym, ec)] = float(v)
        return out
    if axis != "r2":
        raise ValueError(f"未知のリスク軸: {axis}（{', '.join(RISK_AXES)}）")
    indexes: dict = {}
    for ym, ids in ids_by_ym.items():
        bound = _month_end_bound(ym)
        for ec in ids:
            rows = prices_by_co.get(ec) or []
            if ec not in indexes:
                indexes[ec] = _vol_index(rows)
            index = indexes[ec]
            v = (_realized_vol_indexed(index, bound) if index is not None
                 else _realized_vol(rows, bound))
            if v is not None:
                out[(ym, ec)] = float(v)
    return out


def apply_risk_axis(resid_by_ym: dict, meta_by_ym: dict, rmap: dict,
                    lam: float, standardize: bool = True) -> tuple[dict, dict, int]:
    """`yhat` を `U = yhat − λ·z(R)` へ置き換える。戻り値は `(resid, meta, 落とした行数)`。

    **R は月内で z-score 標準化する。** `r2`（年率ボラ）と `r_macro`（√(βᵀΣβ)）はスケールが
    違うので、同じ λ で比べると軸の差ではなく**スケールの差**を測ることになる。月内で揃える
    のは M-1 が月内の順位で評価されるからで、月をまたいだ水準は順位に影響しない。

    月内の R が全て同じ値なら標準偏差が 0 になる。そのときは傾けない（`z=0`）——`r_macro` は
    銘柄ごとの定数なので、1銘柄しか残らない月でこれが起きる。

    `standardize=False` は**画面と同じ生の R**で `U = yhat − λR` を作る（`--risk-scale raw`・#808）。
    λ がスライダーの値と同じ意味になる代わりに、軸の間で同じ λ を比べる意味は無くなる
    （各軸を分母と比べるだけ）。z の λ=1.0 は画面の λ≈1/sd(R) に当たり、M-6 では約 4.7。

    `rmap` が空なら恒等変換（`mu_only`）。
    """
    if not rmap:
        return resid_by_ym, meta_by_ym, 0
    out_r: dict[str, list] = {}
    out_m: dict[str, list] = {}
    dropped = 0
    for ym, pairs in resid_by_ym.items():
        metas = meta_by_ym.get(ym, [])
        rows = []
        for j, (yh, y) in enumerate(pairs):
            meta = metas[j] if j < len(metas) else (None, None)
            r = rmap.get((ym, meta[0]))
            if r is None:
                dropped += 1
                continue
            rows.append((yh, y, meta, r))
        if not rows:
            continue
        if standardize:
            rs = [r for _yh, _y, _m, r in rows]
            mu = sum(rs) / len(rs)
            sd = statistics.stdev(rs) if len(rs) > 1 else 0.0
            out_r[ym] = [(yh - lam * ((r - mu) / sd if sd else 0.0), y)
                         for yh, y, _m, r in rows]
        else:
            out_r[ym] = [(yh - lam * r, y) for yh, y, _m, r in rows]
        out_m[ym] = [m for _yh, _y, m, _r in rows]
    return out_r, out_m, dropped


def display_scores(residuals_by_ym: dict, meta_by_ym: dict, rmap: dict,
                   lam: float) -> tuple[dict, dict, int]:
    """yhat を画面の並びの U = yhat − λR（画面と同じ生の R）へ置き換える。戻り値は `apply_risk_axis` と同じ。

    R が取れない行は落とし、その数を返す。`rmap` が空なら全行を落とす（`apply_risk_axis` の空は「軸なし」の
    恒等変換なので、そのまま通すと R が1社も無いのに μ̂ の並びがそのまま出る）。画面の並びの採点（#1042）と
    上位層の売り側spread の買いの並び（#1043）が共有する。
    """
    if rmap:
        return apply_risk_axis(residuals_by_ym, meta_by_ym, rmap, lam, standardize=False)
    return {}, {}, sum(len(v) for v in residuals_by_ym.values())


def display_risk_map(schema: dict, meta_by_ym: dict, prices_by_co: dict,
                     db: Any) -> tuple[float, str, dict]:
    """画面の既定の `(λ, 横軸, {(ym, 社): R})`。λ=0 なら R を引かず空の表を返す。

    meta_by_ym は `build_oof_meta` の `{ym: [(stock_id, industry), ...]}`。R_macro の横軸のときだけ
    macro_beta を読む（既定の R2 では DB を読まない）。
    """
    lam, axis = display_ordering_defaults(schema)
    if not lam > 0:
        return lam, axis, {}
    producer = get_producer_scores(db) if axis == "r_macro" else {}
    ids_by_ym = {ym: [m[0] for m in metas] for ym, metas in meta_by_ym.items()}
    return lam, axis, risk_by_ym(axis, prices_by_co, ids_by_ym, producer)


def display_ordering_oof(residuals_by_ym: dict, meta_by_ym: dict, rmap: dict, lam: float,
                         risk_axis: str, time_reproducible: bool, n_quantiles: int = 5,
                         rebalance_per_year: float | None = None) -> dict | None:
    """画面の並びの採点（#1042・ADR-0069）。λ=0 なら None（予想の採点と構造的に同じなので出さない）。

    yhat を U = yhat − λR へ置き換えて `oof_backtest` を当て直し、`ordering` を付けて返す。R は画面と
    同じ生の値（`standardize=False`）——z-score の λ は画面の λ と意味が違う（#815）。R が取れない行は
    落とし、その数を `ordering.n_dropped_rows` に返す（予想の採点との母集団の差が見えるように）。
    `rmap` が空なら全行を落とす（`display_scores`）。`time_reproducible=False` は R を過去の時点で
    作り直せない（R_macro は単一 run のスナップショット・#709）＝未来情報込みの上限。
    """
    if not lam > 0:
        return None
    u_res, u_meta, dropped = display_scores(residuals_by_ym, meta_by_ym, rmap, lam)
    out = oof_backtest(u_res, n_quantiles=n_quantiles, meta_by_ym=u_meta,
                       rebalance_per_year=rebalance_per_year)
    out["ordering"] = {
        "lambda":            lam,
        "risk_axis":         risk_axis,
        "time_reproducible": time_reproducible,
        "n_dropped_rows":    dropped,
    }
    return out


def display_ordering_for(schema: dict, residuals_by_ym: dict, meta_by_ym: dict,
                         prices_by_co: dict, db: Any,
                         rebalance_per_year: float | None = None) -> dict | None:
    """M-1 / M-2 の画面の並びの採点。λ・横軸は `schema` の既定、R は OOF の (ym, 社) ごとに引く
    （`display_risk_map`）。"""
    lam, axis, rmap = display_risk_map(schema, meta_by_ym, prices_by_co, db)
    if not lam > 0:
        return None
    return display_ordering_oof(residuals_by_ym, meta_by_ym, rmap, lam, axis,
                                time_reproducible=(axis == "r2"),
                                rebalance_per_year=rebalance_per_year)


# ── 上位層の売り側spread（#1043・ADR-0069 の決定 4）──────────────────────────────
# 保有はもともと買いの並びの上位から買った社なので、全社の下位を測る `short_side_spread` は
# 「保有の中でどれを手放すか」を測れない。ここは 1 つ前の期の買いの並びで上位層だった社だけを母集団に、
# 売りの並びの下位が層の平均より劣後したかを測る。**参考で、判定には使わない**（拒否権に置くかは実測後・#1040）。

def upper_layers(buy: dict, domain: dict, n_quantiles: int = 5) -> dict[str, dict]:
    """期ごとの上位層 `{ym: {"prev_ym", "n_ranked", "members"}}`。

    buy = {(ym, 社): 買いのスコア}（高いほど買う）。domain = {ym: 社の集合}＝その期に測れる社（共通域）。
    期 t の上位層は、1 つ前の期 t−1（domain の期を昇順に並べた直前）に domain[t−1] の中で買いのスコアが
    上位 1/n_quantiles だった社のうち、domain[t] にもいる社。**t の値は見ない**。上位の切り方は
    `oof_backtest` の最上位分位と同じ（昇順に並べた m·(n−1)//n 番目から末尾。同点は社の順で決める）。
    t−1 の並びが `quantile_period_ok` を満たさない期と、前の期が無い最初の期は返さない。
    n_ranked は t−1 に順位を付けた社数（買いのスコアが無い社＝R が取れない社は入らない）。
    """
    yms = sorted(domain)
    out: dict[str, dict] = {}
    for prev, ym in zip(yms, yms[1:]):
        ranked = sorted((buy[(prev, ec)], ec) for ec in domain[prev] if (prev, ec) in buy)
        if not quantile_period_ok(ranked, n_quantiles):
            continue
        m = len(ranked)
        top = {ec for _s, ec in ranked[(n_quantiles - 1) * m // n_quantiles:]}
        out[ym] = {"prev_ym": prev, "n_ranked": m, "members": top & domain[ym]}
    return out


def in_layer_short_side(buy: dict, sells: dict, y: dict, n_quantiles: int = 5) -> dict:
    """上位層の売り側spread（#1043・ADR-0069）。

    sells = {条件名: {(ym, 社): 売りのキー}}（**低いほど先に売る**＝μ̂ の昇順）。y = {(ym, 社): 実現リターン}。
    共通域は期ごとに「全ての売りの条件と y がそろう社」で、全条件が共有する＝比べる条件どうしの母集団は
    常に同じ（ADR-0045 の縮む側の罠を避ける）。上位層はその共通域で `upper_layers` が選ぶ。

    各期の値 = 層全体の y 平均 − 層の中で売りのキーが下位 1/n_quantiles だった社の y 平均。
    `short_side_spread` と同じ向きで、**大きいほど売りが当たった**（正なら売った社が層の平均を下回った）。
    下位の切り方は `oof_backtest` の最下位分位と同じ（昇順の先頭 m//n 社）。層の中の売りのキーが
    `quantile_period_ok` を満たさない期は、その条件から外す。

    戻り値:
      by_condition[名] = {mean, hit_rate（正だった期の割合）, n_periods, by_period（{ym: 値}・
        `model_stats.paired_ic_significance` の入力形）, 参考の 5 キー（下）}
      periods[ym] = {prev_ym, n_common（共通域の社数）, n_ranked（t−1 に順位を付けた社数）, n_layer}
      n_common_rows = 共通域の (ym, 社) の行数

    参考（#1156・判定には使わない）。平均の差だけでは「何割当たったか」「外したときにいくら損したか」が
    見えないので、売った社（層の中の下位 1/n）ごとに数える。期の選別は by_period と同じ:
      precision / precision_by_period = 売った社のうち y が層の平均を下回った割合（期ごと → 期の平均）
      mis_sell_loss / mis_sell_loss_by_period = 売ったのに y が層の平均を上回った社の「y − 層の平均」の平均
        （外したときの大きさ・正の値）。外した社が 0 の期は数えない（期の平均は外した社がいた期だけ）
      n_mis_sell_periods = 外した社がいた期の数
    """
    keys = set(y)
    for sell in sells.values():
        keys &= set(sell)
    domain: dict[str, set] = defaultdict(set)
    for ym, ec in keys:
        domain[ym].add(ec)
    layers = upper_layers(buy, domain, n_quantiles)

    by_condition: dict[str, dict] = {}
    for name, sell in sells.items():
        by_period: dict[str, float] = {}
        precision_by_period: dict[str, float] = {}
        mis_sell_loss_by_period: dict[str, float] = {}
        for ym, layer in layers.items():
            rows = sorted((sell[(ym, ec)], ec, y[(ym, ec)]) for ec in layer["members"])
            if not quantile_period_ok(rows, n_quantiles):
                continue
            m = len(rows)
            bottom = rows[:m // n_quantiles]
            layer_mean = sum(r[2] for r in rows) / m
            by_period[ym] = layer_mean - sum(r[2] for r in bottom) / len(bottom)
            # 参考（#1156）: 売った社ごとの当たり・外れ。同値（y == 層の平均）はどちらにも数えない
            precision_by_period[ym] = sum(r[2] < layer_mean for r in bottom) / len(bottom)
            missed = [r[2] - layer_mean for r in bottom if r[2] > layer_mean]
            if missed:
                mis_sell_loss_by_period[ym] = sum(missed) / len(missed)
        vals = list(by_period.values())
        precisions = list(precision_by_period.values())
        losses = list(mis_sell_loss_by_period.values())
        by_condition[name] = {
            "mean":      round(statistics.mean(vals), 6) if vals else None,
            "hit_rate":  round(sum(v > 0 for v in vals) / len(vals), 4) if vals else None,
            "n_periods": len(vals),
            "by_period": by_period,
            "precision":               round(statistics.mean(precisions), 4) if precisions else None,
            "precision_by_period":     precision_by_period,
            "mis_sell_loss":           round(statistics.mean(losses), 6) if losses else None,
            "mis_sell_loss_by_period": mis_sell_loss_by_period,
            "n_mis_sell_periods":      len(losses),
        }
    periods = {ym: {"prev_ym": layer["prev_ym"], "n_common": len(domain[ym]),
                    "n_ranked": layer["n_ranked"], "n_layer": len(layer["members"])}
               for ym, layer in sorted(layers.items())}
    return {"by_condition": by_condition, "periods": periods, "n_common_rows": len(keys)}
