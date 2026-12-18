"""
業種別OLS回帰分析プラグイン

全銘柄一括回帰ではなく業種ごとに個別OLSを実行することで
業種間の構造差（P/E・P/B水準の違い）を排除し、
業種内での相対的な割安・割高スコアリングを実現する。

次元整合性（CLAUDE.md制約・UI/APIレベルで強制）:
  target = stock_price [円/株] に固定。market_cap モードは削除済み。
  説明変数 = per-share [円/株] のみ。Ohlsonモデル拡張型。
    - DB永続 per-share: pl_eps / bs_bps / dps
    - 派生 per-share (ps_*): PL/BS/CFの絶対額を発行株数で割って実行時計算
    - 発行株数 = utils.shares_outstanding（XBRL期末値 → J-Quantsマスタ → 純資産÷BPS）
    - 株数をどの経路でも求められない銘柄は自動的に対象外
    - 期末後分割の年の行は、株数と dps に係数表の基準の遅れを当ててから使う（#758・_load_records）

母集団: 当日回帰（既定・year 指定）は今買える社だけ（tradable_filters・#780）。時点再現
（all_years）は今日の上場状態で絞らない（生存者バイアス・#315）。

前処理: winsorize(p1-p99) → z-score正規化（業種内） → OLS / Ridge
"""
import logging
import math
from collections import defaultdict, namedtuple
from dataclasses import dataclass, field
from typing import Any

from . import progress
from .base import AnalysisPlugin
from .utils import (
    check_collinearity,
    normalize,
    ols,
    ols_with_diagnostics,
    ridge_regression,
    shares_outstanding,
    winsorize,
)

log = logging.getLogger(__name__)


# 派生 per-share キー → 対応する絶対額カラム名 のマッピング
# 「pl_/bs_/cf_」プレフィックスの絶対額を発行株数で割って ps_* per-share 値を作る
PER_SHARE_DERIVED: dict[str, str] = {
    # PL（損益計算書）
    "ps_revenue":              "pl_revenue",
    "ps_cost_of_sales":        "pl_cost_of_sales",
    "ps_gross_profit":         "pl_gross_profit",
    "ps_sga":                  "pl_sga",
    "ps_rd_expenses":          "pl_rd_expenses",          # C2: 研究開発費（無形投資の代理変数）
    "ps_operating_profit":     "pl_operating_profit",
    "ps_depreciation":         "pl_depreciation",         # C2: 減価償却費（D&A・EBITDA 入力）
    "ps_nonoperating_income":  "pl_nonoperating_income",
    "ps_ordinary_profit":      "pl_ordinary_profit",
    "ps_extraordinary_income": "pl_extraordinary_income", # C2: 特別利益（JGAAP概念・IFRS/USは概ねnull）
    "ps_extraordinary_loss":   "pl_extraordinary_loss",   # C2: 特別損失（JGAAP概念・IFRS/USは概ねnull）
    "ps_pretax_profit":        "pl_pretax_profit",        # 税引前利益（標準項目だが従来未結線）
    "ps_net_income":           "pl_net_income",
    # BS — 資産
    "ps_total_assets":         "bs_total_assets",
    "ps_current_assets":       "bs_current_assets",
    "ps_receivables":          "bs_receivables",
    "ps_inventory":            "bs_inventory",
    "ps_cash":                 "bs_cash",
    "ps_noncurrent_assets":    "bs_noncurrent_assets",
    "ps_buildings":            "bs_buildings",
    "ps_machinery":            "bs_machinery",
    "ps_ppe_total":            "bs_ppe_total",            # C2: 有形固定資産合計（建物+機械の整合用）
    "ps_intangible_assets":    "bs_intangible_assets",
    "ps_investments_other_assets": "bs_investments_other_assets",  # C2: 投資その他の資産合計（JGAAP）
    "ps_investment_securities":"bs_investment_securities",
    # BS — 負債
    "ps_total_liabilities":    "bs_total_liabilities",
    "ps_current_liabilities":  "bs_current_liabilities",
    "ps_payables":             "bs_payables",
    "ps_noncurrent_liabilities":"bs_noncurrent_liabilities",
    "ps_short_term_debt":      "bs_short_term_debt",
    "ps_long_term_debt":       "bs_long_term_debt",
    "ps_bonds_payable":        "bs_bonds_payable",
    # BS — 純資産
    "ps_total_equity":         "bs_total_equity",
    "ps_paid_in_capital":      "bs_paid_in_capital",
    "ps_retained_earnings":    "bs_retained_earnings",
    # CF（キャッシュフロー）
    "ps_operating_cf":         "cf_operating_cf",
    "ps_investing_cf":         "cf_investing_cf",
    "ps_financing_cf":         "cf_financing_cf",
    "ps_free_cf":              "cf_free_cf",
    "ps_net_change_cash":      "cf_net_change_cash",
    "ps_capex":                "cf_capex",
}

# DB に直接保存されている per-share カラム（株数除算不要）
DB_PER_SHARE_KEYS: set[str] = {"pl_eps", "bs_bps", "dps"}

# per-share 特徴量 [円/株] — stock_price ターゲット向け（次元整合）
FEATURE_OPTIONS_PER_SHARE = [
    # DB永続 per-share（公式開示値）
    {"value": "pl_eps", "label": "[PL/株] EPS（円/株・公式）"},
    {"value": "bs_bps", "label": "[BS/株] BPS（円/株・公式）"},
    {"value": "dps",    "label": "[株主還元/株] DPS 1株配当（円/株・公式）"},
    # 派生 per-share — PL（純資産/BPSで株数推計して割り算）
    {"value": "ps_revenue",              "label": "[PL/株] 売上高（円/株）"},
    {"value": "ps_cost_of_sales",        "label": "[PL/株] 売上原価（円/株）"},
    {"value": "ps_gross_profit",         "label": "[PL/株] 売上総利益（円/株）"},
    {"value": "ps_sga",                  "label": "[PL/株] 販管費（円/株）"},
    {"value": "ps_rd_expenses",          "label": "[PL/株] 研究開発費（円/株・C2）"},
    {"value": "ps_operating_profit",     "label": "[PL/株] 営業利益（円/株）"},
    {"value": "ps_depreciation",         "label": "[PL/株] 減価償却費（円/株・C2）"},
    {"value": "ps_nonoperating_income",  "label": "[PL/株] 営業外損益（円/株）"},
    {"value": "ps_ordinary_profit",      "label": "[PL/株] 経常利益（円/株）"},
    {"value": "ps_extraordinary_income", "label": "[PL/株] 特別利益（円/株・C2・JGAAP）"},
    {"value": "ps_extraordinary_loss",   "label": "[PL/株] 特別損失（円/株・C2・JGAAP）"},
    {"value": "ps_pretax_profit",        "label": "[PL/株] 税引前利益（円/株）"},
    {"value": "ps_net_income",           "label": "[PL/株] 当期純利益（円/株）"},
    # 派生 per-share — BS資産
    {"value": "ps_total_assets",         "label": "[BS資産/株] 総資産（円/株）"},
    {"value": "ps_current_assets",       "label": "[BS資産/株] 流動資産（円/株）"},
    {"value": "ps_receivables",          "label": "[BS資産/株] 売掛金（円/株）"},
    {"value": "ps_inventory",            "label": "[BS資産/株] 棚卸資産（円/株）"},
    {"value": "ps_cash",                 "label": "[BS資産/株] 現金・預金（円/株）"},
    {"value": "ps_noncurrent_assets",    "label": "[BS資産/株] 固定資産（円/株）"},
    {"value": "ps_buildings",            "label": "[BS資産/株] 建物及び構築物（円/株）"},
    {"value": "ps_machinery",            "label": "[BS資産/株] 機械装置（円/株）"},
    {"value": "ps_ppe_total",            "label": "[BS資産/株] 有形固定資産合計（円/株・C2）"},
    {"value": "ps_intangible_assets",    "label": "[BS資産/株] 無形固定資産（円/株）"},
    {"value": "ps_investments_other_assets","label": "[BS資産/株] 投資その他の資産合計（円/株・C2）"},
    {"value": "ps_investment_securities","label": "[BS資産/株] 投資有価証券（円/株）"},
    # 派生 per-share — BS負債
    {"value": "ps_total_liabilities",    "label": "[BS負債/株] 総負債（円/株）"},
    {"value": "ps_current_liabilities",  "label": "[BS負債/株] 流動負債（円/株）"},
    {"value": "ps_payables",             "label": "[BS負債/株] 買掛金（円/株）"},
    {"value": "ps_noncurrent_liabilities","label": "[BS負債/株] 固定負債（円/株）"},
    {"value": "ps_short_term_debt",      "label": "[BS負債/株] 短期借入金（円/株）"},
    {"value": "ps_long_term_debt",       "label": "[BS負債/株] 長期借入金（円/株）"},
    {"value": "ps_bonds_payable",        "label": "[BS負債/株] 社債（円/株）"},
    # 派生 per-share — BS純資産
    {"value": "ps_total_equity",         "label": "[BS純資産/株] 純資産（円/株・BPS近似）"},
    {"value": "ps_paid_in_capital",      "label": "[BS純資産/株] 資本金（円/株）"},
    {"value": "ps_retained_earnings",    "label": "[BS純資産/株] 利益剰余金（円/株）"},
    # 派生 per-share — CF
    {"value": "ps_operating_cf",         "label": "[CF/株] 営業CF（円/株）"},
    {"value": "ps_investing_cf",         "label": "[CF/株] 投資CF（円/株）"},
    {"value": "ps_financing_cf",         "label": "[CF/株] 財務CF（円/株）"},
    {"value": "ps_free_cf",              "label": "[CF/株] フリーCF（円/株）"},
    {"value": "ps_net_change_cash",      "label": "[CF/株] 現金増減（円/株）"},
    {"value": "ps_capex",                "label": "[CF/株] 設備投資（円/株）"},
]

# 互換: 旧名称 FEATURE_OPTIONS は per-share 統一後の参照用に維持
FEATURE_OPTIONS = FEATURE_OPTIONS_PER_SHARE

# value → label の逆引き（自動ドロップ警告の表示用）
FEATURE_LABELS: dict[str, str] = {o["value"]: o["label"] for o in FEATURE_OPTIONS_PER_SHARE}

# 説明変数の欠損率がこの割合を超えたら実行時に自動ドロップする。
# _classify_by_sector は「選択列が1つでも NULL なら企業を丸ごと除外」する AND フィルタのため、
# 欠損の多い1項目（特別損益・社債・機械装置等）が全社を巻き込んで 0 業種に潰す事故が起きる。
# 母集団全体での欠損率がしきい値超の列を事前に間引くことでこれを防ぐ。
MAX_FEATURE_MISSING_RATE = 0.5

# 業種内でこの割合を超えて欠損する説明変数は、その業種の回帰からのみ外す（Issue #434）。
# 銀行業の「売上総利益 / 売上高」は業種内 100% 欠損（そもそも概念が無い）だが母集団全体では
# 7.7% / 3.8% に過ぎず MAX_FEATURE_MISSING_RATE では救えない。結果として AND フィルタが
# 銀行・証券・保険・陸運等を業種ごと全滅させていた。業種別に別の β を推定する本モデルでは
# 採用列も業種別で構造的に整合する（業種横断で同じ列である必要はない）。
SECTOR_MAX_FEATURE_MISSING_RATE = 0.3

# 値が NULL のとき「該当なし＝0」とみなす DB永続 per-share 列（Issue #434）。
# XBRL は配当が無い場合そもそもタグを出さないため、無配（真の 0）と未収集が同じ NULL に潰れる。
# 本番実測（2026-08-03・dps NULL 662社）を同一年度の FY 開示（statement_disclosure.div_ann）と
# 突合したところ「実績配当 > 0 なのに dps が NULL」は 1社（0.2%）のみで、残りは真の無配だった。
# 0 埋めは情報を捨てず（無配という事実が dps=0 として回帰へ入る）、AND フィルタの巻き添えを消す。
ZERO_FILL_FEATURES: set[str] = {"dps"}

# stock_price ターゲット時のデフォルト10項目
# PL/BS/CF を網羅しつつ多重共線性を抑える主要指標
DEFAULT_FEATURES_PRICE = [
    "pl_eps",                # 収益力（DB永続）
    "bs_bps",                # 簿価（DB永続・Ohlson モデル中核）
    "dps",                   # 配当（DB永続）
    "ps_revenue",            # 売上トップライン
    "ps_gross_profit",       # 粗利・コスト構造
    "ps_operating_profit",   # 本業収益
    "ps_total_assets",       # 企業規模
    "ps_total_liabilities",  # 負債規模
    "ps_operating_cf",       # 実キャッシュ創出力
    "ps_free_cf",            # 株主還元原資
]


# ── 転送列の契約（Issue #482）────────────────────────────────────────────────
# financial_records は69列あり、ORM 全列で最新 annual 4,430行を引くと 2.8MB/回
# （db_egress の EGRESS_COST_TABLE 実測）。夜間バッチが毎晩払っている。実際に読むのは
# 下記メタ列と、選択された features に対応する絶対額列だけ。
_SECTOR_META_FIELDS = (
    "edinet_code", "sec_code", "company_name", "industry", "year", "period_end",
    "stock_price",      # target（次元整合のため stock_price 固定）
    "market_cap",       # 結果テーブル・永続化
    # shares_outstanding の3経路（XBRL期末値 → J-Quants マスタ → 純資産÷BPS）。
    # 第2経路は本来 record.company リレーションだが、列指定 Row にリレーションは無く
    # getattr が黙って None を返す。_load_records 側で COALESCE して同じ優先順位を保つ。
    "issued_shares", "bs_total_equity", "bs_bps",
)


def sector_load_fields(features: list) -> tuple[str, ...]:
    """選択 features から FinancialRecord の転送列を導出する。

    features は per-share キー（pl_eps 等の DB永続 / ps_* の派生）なので、派生側は
    PER_SHARE_DERIVED で絶対額カラム名へ引き当ててから列に混ぜる。未知キーは
    ValueError（fail-fast）——列を落としたまま進むと _resolve_per_share_value の
    getattr(..., None) が欠測と同じ経路へ流し、_classify_by_sector の AND フィルタが
    全社を除外して「業種0件」に化ける（#459 と同型で failure としては現れない）。
    """
    src = []
    unknown = []
    for f in features:
        if f in DB_PER_SHARE_KEYS:
            src.append(f)
        elif f in PER_SHARE_DERIVED:
            src.append(PER_SHARE_DERIVED[f])
        else:
            unknown.append(f)
    if unknown:
        raise ValueError(
            f"未知の説明変数です: {unknown}。FEATURE_OPTIONS_PER_SHARE の value を使ってください")
    return tuple(dict.fromkeys(_SECTOR_META_FIELDS + tuple(src)))


def _resolve_per_share_value(record, feat: str, shares: float,
                             zero_fill: bool = True) -> float | None:
    """説明変数キーから per-share[円/株] の値を取得する。

    `feat` の種別:
      - DB永続 per-share（pl_eps/bs_bps/dps）: そのまま getattr
      - 派生 per-share（ps_*）: 対応する絶対額カラム ÷ shares
      - 未知キー: None（呼び出し側で record スキップ）

    zero_fill=True のとき ZERO_FILL_FEATURES の NULL は 0.0 として返す
    （「該当なし」を「未収集」と同じ NULL に潰さない・Issue #434）。
    """
    if feat in DB_PER_SHARE_KEYS:
        v = getattr(record, feat, None)
        if v is None:
            return 0.0 if (zero_fill and feat in ZERO_FILL_FEATURES) else None
        return float(v)
    src = PER_SHARE_DERIVED.get(feat)
    if not src:
        return None
    src_val = getattr(record, src, None)
    if src_val is None or shares <= 0:
        return None
    return float(src_val) / shares


def gap_ratio_pct(predicted: float, actual: float) -> float | None:
    """乖離率 [%] = (理論株価 − 実株価) / 実株価 × 100。正なら割安。

    保存経路（`_persist_and_rank`）と時点再現（`sector_gap_asof`・#626）が共有する。
    式を二重に持つと、片方だけ丸めや符号を変えたときに学習パネルと本番の gap が別物になる。
    """
    return round((predicted - actual) / actual * 100, 2) if actual else None


def _row_key(r) -> tuple:
    """1行を一意に指すキー。`regression_results` と `predict_gaps` の戻りと同じ3つ組。

    (edinet_code, year) では足りない——決算期変更で同じ年度に期末違いの通期行が2本ある社が
    実在する（2026-09 時点で12件・#697）。
    """
    return (r.edinet_code, r.year, r.period_end)


@dataclass
class _FitInputs:
    """業種ごとの当てはめに入る前の共通部分（母集団・採用列・プール予測）。"""
    features: list              # 段階1（全業種一括）の採用列
    dropped_features: list
    features_by_sector: dict
    dropped_by_sector: dict
    by_sector: dict             # 業種名 → [(row, y, record), ...]
    global_pred_map: dict       # (edinet_code, year, period_end) → プール予測 [円/株]
    # 採用列のどれかが空欄で AND フィルタに落ちた社（#905）。1社が複数の列で数えられうるので、
    # excluded_by_feature の合計は n_excluded_missing 以上になる。
    n_excluded_missing: int = 0
    excluded_by_feature: list = field(default_factory=list)   # [{feature,label,missing}, ...]


@dataclass
class _SectorFit:
    samples: list
    all_yhat: list
    result: dict
    X_norm: list
    y_normed: list
    y_sd: float
    X_win_cols: list
    features: list              # この業種の採用列


class SectorOLSPlugin(AnalysisPlugin):
    name = "sector_ols"
    label = "業種別OLS"
    description = (
        "業種ごとに個別OLS回帰を実行し、業種内の割安・割高スコアリングを行います。"
        "目的変数は株価[円/株]、説明変数は per-share[円/株] に固定（次元整合性を構造的に強制）。"
        "結果は毎晩の夜間バッチが保存し、バリュエーション分析と朝の推奨の乖離率になります。"
        "ここで実行した結果は、「結果を保存する」にチェックを入れたときだけ保存されます。"
    )
    depends_on = []
    heavy = True   # 業種ごとの行列回帰。Render Free では OOM するためローカル実行に限定
    writes = ("regression_results",)
    writes_impact = ("朝の推奨とバリュエーション分析の乖離率、乖離率を使うおすすめ銘柄のプリセット。"
                     "次の夜間バッチまでこの設定の値に置き換わります")
    category = "割安度を測る"
    ui_order = 420

    def produced_output(self, db) -> bool:
        """regression_results に gap_ratio 付きの予測値を書き終えているか。
        gap_analysis（depends_on=["sector_ols"]）の前提充足判定に使う。"""
        from database import RegressionResult
        return (
            db.query(RegressionResult.edinet_code)
              .filter(RegressionResult.gap_ratio.isnot(None))
              .first() is not None
        )

    def params_schema(self) -> dict:
        return {
            "target": {
                "type": "select",
                "label": "目的変数",
                "options": [
                    {"value": "stock_price", "label": "株価（円/株）— Ohlsonモデル型"},
                ],
                "default": "stock_price",
                "description": (
                    "次元整合性のため stock_price[円/株]に固定。"
                    "説明変数 [円/株] と被説明変数 [円/株] の単位を揃えることで"
                    "OLS 係数が経済的に解釈可能になる（β = implied 倍率）。"
                ),
            },
            "features": {
                "type": "multiselect",
                "label": "説明変数（per-share[円/株]）",
                "options": FEATURE_OPTIONS_PER_SHARE,
                "default": DEFAULT_FEATURES_PRICE,
                "description": (
                    "全項目 [円/株] per-share。派生 ps_* は実行時に "
                    "「絶対額 ÷ 発行株数」で計算（株数 = 純資産 ÷ BPS）。"
                    "bs_bps 欠損企業は株数推計不能のため自動的に対象外。"
                ),
            },
            "min_samples": {
                "type": "number",
                "dtype": "int",
                "label": "業種最低サンプル数",
                "default": 5,
                "min": 5,
            },
            "sector_missing_rate": {
                "type": "number",
                "dtype": "float",
                "label": "業種内 欠損率ドロップ閾値（1.0=無効）",
                "default": SECTOR_MAX_FEATURE_MISSING_RATE,
                "min": 0.0,
                "max": 1.0,
                "description": (
                    "業種内でこの割合を超えて欠損する説明変数を、その業種の回帰からのみ外す。"
                    "銀行業の売上総利益のように業種構造上そもそも概念が無い列が、"
                    "AND フィルタで業種を丸ごと分析対象外にするのを防ぐ。1.0 で率ドロップ無効"
                    "（ただし min_samples に届かない業種を救う貪欲ドロップは残る）。"
                ),
            },
            "zero_fill_no_dividend": {
                "type": "checkbox",
                "label": "配当 NULL を無配（0円/株）とみなす",
                "default": True,
                "description": (
                    "XBRL は配当が無いとタグ自体を出さないため、無配と未収集が同じ NULL に潰れる。"
                    "ON で dps の NULL を 0 として回帰へ入れる（無配企業が AND フィルタで"
                    "落ちなくなる）。OFF で従来通り NULL 扱い＝当該企業は分析対象外。"
                ),
            },
            "year": {
                "type": "number",
                "dtype": "int",
                "label": "対象年度（空=最新年度）",
                "default": None,
                "optional": True,
            },
            "regularization": {
                "type": "select",
                "label": "正則化（多重共線性対策）",
                "options": [
                    {"value": "none",  "label": "なし（OLS）"},
                    {"value": "ridge", "label": "Ridge（L2 正則化、α は一個抜き CV で自動選択）"},
                ],
                "default": "none",
                "description": (
                    "VIF > 10 や |相関| > 0.9 の特徴量がある業種では Ridge を推奨。"
                    "per-share 10項目以上選択時は PL同士・BS同士の比例関係から"
                    "VIF>10 が頻発するため Ridge を強く推奨。"
                ),
            },
            "shrink_threshold": {
                "type": "number",
                "dtype": "int",
                "label": "薄業種縮約閾値（0=無効）",
                "default": 15,
                "min": 0,
                "description": (
                    "業種サンプル数がこの値未満の場合、全社プール OLS との予測ブレンドで係数を安定化"
                    "（部分プーリング）。n/threshold が小さいほどグローバル予測への縮約が強い。"
                    "0 で無効化（従来の separate OLS 動作）。"
                ),
            },
        }

    def _load_records(self, db, year: int | None, features: list, *,
                      all_years: bool = False, period_end_until=None) -> list:
        """回帰の母集団を読む。既定は各社の最新の通期行、`year` 指定でその年度の通期行。

        既定と `year` 指定（＝当日回帰）は、**今買える社だけ**を読む（`tradable_filters`・#780）。
        廃止・価格停止の社は最終株価のまま残り、整理銘柄の暴落価格（実測 `stock_price=1.0`）が
        業種の係数と ridge の α を通じて現役社の gap_ratio を動かしていた。時点再現の gap は
        「その月末に週次の足を持つ社」だけで回帰するので、もともと廃止社を含まない
        ＝ここで絞ると学習パネルと本番の母集団が揃う。

        `all_years=True` は**全年度の通期行**を返す（時点再現 `sector_gap_asof` 用・#626）。
        どの行を使うかは呼び出し側が月末ごとに選ぶので、ここでは絞らない。**今日の上場状態でも
        絞らない**——過去の月末に生きていた社を落とすと生存者バイアスになる（#315）。

        `period_end_until`（日付）は、**決算日がその日以前の通期行のうち各社の最新の 1 行**を返す
        （1 日分の時点再現・バックテストの開始日・#1248）。全年度を読まないのは、Render が読む
        Supabase の転送量を増やさないため（全年度は約 3 万行・1 社 1 行なら約 4 千行）。今日の上場状態では
        `all_years` と同じ理由で絞らない。`year`・`all_years` とは同時に使えない。
        """
        if period_end_until is not None and (year or all_years):
            raise ValueError("period_end_until は year・all_years と同時に使えません")
        from sqlalchemy import func as _sqla_func, literal as _sqla_literal

        from database import (Company, FinancialRecord, SplitAdjustmentFactor, latest_year_subq,
                              tradable_filters)

        # 転送は sector_load_fields(features) の列だけ（#482）。戻りは ORM インスタンス
        # ではなく _SectorRec なので、絞っていない列を後から読むと AttributeError で露見する。
        fields = sector_load_fields(features)
        rec_cls = namedtuple("_SectorRec", fields)
        # 期末後分割の年の行は、株価と1株指標が分割後の基準なのに、期末の発行済株式数と（多くの社で）
        # 1株配当が分割前のまま残る（#753）。そのままだと ps_* と dps が分割比ぶん大きく、gap_ratio が
        # 割安側へ寄る（#758）。VIEW を通らないので、VIEW と同じ係数表の遅れをここで当てる
        # （ADR-0055 決定4-12）。向きは VIEW が market_cap（株価 × 株数）と div_yield（配当 ÷ 株価）へ
        # 当てるものと同じで、唯一の源 corporate_actions.BASIS_LAG_COLUMN / COLUMN_DIRECTION との
        # 一致は tests/test_sector_ols.py::TestBasisLagAtLoad が照合する。
        #
        # **F は当日回帰（既定と `year` 指定）でだけ当てる**（#1357・決定4-14）。株価は今の単位、1 株指標と株数は
        # 決算の時点の単位なので、最新の通期より後に分割した社（F≠1）は、揃えないと gap_ratio が分割の比だけ割安に
        # 出る。揃える先は**今の株価の単位**（1 株指標 ÷ F・株数 × F）で、株価は動かさない——株価に F を掛けて
        # 決算の時点の単位へ揃えると、1 株が数万円の行が回帰に入り、同じ業種のほかの社の gap まで引っ張る
        # （2026-12-02 実測・101 社を外した回帰との差の中央値: 当てない 3.11・株価 × F 1.84・今の単位 0.50）。
        # 時点再現（sector_gap_asof）が通る `all_years`・`period_end_until` では当てない——あちらは目的変数を
        # 「月末株価 × F」へ差し替えるので、ここで当てると 2 回になる。
        same_day = not all_years and period_end_until is None
        split_f = (_sqla_func.coalesce(SplitAdjustmentFactor.factor, 1.0) if same_day
                   else _sqla_literal(1.0))
        shares_lag = _sqla_func.coalesce(SplitAdjustmentFactor.shares_lag, 1.0)
        dps_lag = _sqla_func.coalesce(SplitAdjustmentFactor.dps_lag, 1.0)
        cols = []
        for f in fields:
            if f == "issued_shares":
                # shares_outstanding の第2経路（record.company.issued_shares・#462）は
                # リレーション経由なので Row では消える。SQL 側で COALESCE して優先順位を
                # 保つ。副産物として NULL 社ごとに companies を引く N+1 が JOIN 1本になる。
                # 遅れは XBRL の期末値にだけ掛ける——マスタ値は最新の株数、純資産 ÷ BPS（第3経路）は
                # BPS と同じ基準なので、どちらも遅れていない。
                cols.append(_sqla_func.coalesce(FinancialRecord.issued_shares * shares_lag * split_f,
                                                Company.issued_shares).label("issued_shares"))
            elif f == "dps":
                cols.append((FinancialRecord.dps / dps_lag / split_f).label("dps"))
            elif f in ("pl_eps", "bs_bps"):
                cols.append((getattr(FinancialRecord, f) / split_f).label(f))
            elif f == "market_cap":
                # shares_lag は掛けない。VIEW が predicted_market_cap（予測株価 ÷ 株価 × この値）へ shares_lag を
                # 掛ける（決定4-11）ので、ここで直すと二重になる。F は VIEW が掛けないのでここで掛ける。
                cols.append((FinancialRecord.market_cap * split_f).label("market_cap"))
            else:
                cols.append(getattr(FinancialRecord, f))

        def _base_query():
            return (db.query(*cols)
                      .select_from(FinancialRecord)
                      .outerjoin(Company,
                                 FinancialRecord.edinet_code == Company.edinet_code)
                      # 係数表は F か遅れが 1.0 でない行だけを持つ（VIEW と同じ LEFT JOIN＋COALESCE）。
                      .outerjoin(SplitAdjustmentFactor,
                                 (SplitAdjustmentFactor.edinet_code == FinancialRecord.edinet_code) &
                                 (SplitAdjustmentFactor.year == FinancialRecord.year)))

        # 母集団は **通期（annual）のみ**（#436）。同一 (edinet_code, year) に H1 が
        # 併存すると同じ企業が2行で回帰に入り、しかも H1 のフロー項目（売上・利益・CF）は
        # 半期分＝年次の説明変数と次元が揃わない（BS は期末値なので揃う）。
        # サブクエリ側も絞らないと、H1 だけが新しい年度にある企業で max_year がずれて
        # annual 行が1行も取れなくなる。
        subq = latest_year_subq(db, FinancialRecord, period_type="annual")
        query = (
            _base_query()
            .filter(FinancialRecord.period_type == "annual")
            .join(subq, (FinancialRecord.edinet_code == subq.c.edinet_code) &
                        (FinancialRecord.year == subq.c.max_year)
                        & (FinancialRecord.period_end == subq.c.max_period_end))
        )
        if year:
            query = (_base_query()
                     .filter(FinancialRecord.year == year,
                             FinancialRecord.period_type == "annual"))
        elif all_years:
            query = _base_query().filter(FinancialRecord.period_type == "annual")
        elif period_end_until is not None:
            # 年度と期末日の両方で結合する（#1484・#1479 と同じ選び方）。決算期を変えた社は同じ年度に期末違いの
            # 通期が 2 行あり、年度だけでは古い期の行も読む。呼び出し側（`sector_gap_asof.asof_records`）が期末日の
            # 新しい 1 行を選び直すので結果は変わらないが、「各社の最新の 1 行」という約束どおりに読む。
            visible = (db.query(FinancialRecord.edinet_code,
                                _sqla_func.max(FinancialRecord.year).label("max_year"),
                                _sqla_func.max(FinancialRecord.period_end).label("max_period_end"))
                       .filter(FinancialRecord.period_type == "annual",
                               FinancialRecord.period_end <= period_end_until)
                       .group_by(FinancialRecord.edinet_code)
                       .subquery())
            query = (_base_query()
                     .filter(FinancialRecord.period_type == "annual",
                             FinancialRecord.period_end <= period_end_until)
                     .join(visible, (FinancialRecord.edinet_code == visible.c.edinet_code) &
                                    (FinancialRecord.year == visible.c.max_year) &
                                    (FinancialRecord.period_end == visible.c.max_period_end)))
        if not all_years and period_end_until is None:
            # 推奨系の表示母集団と同じ判定（唯一の源）を、この JOIN の列で掛ける。companies は
            # 外部結合なので、行の無い社は is_active が NULL になり残る（VIEW 側と同じ扱い）。
            query = query.filter(*tradable_filters(db, is_active=Company.is_active,
                                                   edinet_code=FinancialRecord.edinet_code))
        records = [rec_cls(*row) for row in query.all()]
        if not records:
            raise ValueError("データがありません。先にデータ収集を実行してください。")
        return records

    @staticmethod
    def _drop_short_periods(db, records: list) -> tuple[list, list]:
        """12 か月でない通期行を外す（#1473）。戻りは (残す行, 外した社の [{edinet_code, year, months}])。

        月数は `database.annual_period_months`（1 つ前の通期の期末日との日数）。判定できない行
        （前の通期が無い等）は 12 か月扱いで残す。
        """
        if not records:   # 読んだ行が無ければ DB を引かない（取消のテストは db なしで execute を通す）
            return records, []
        from database import annual_period_months, is_short_period
        months = annual_period_months(db)
        keep, dropped = [], []
        for r in records:
            m = months.get((r.edinet_code, r.period_end))
            if is_short_period(m):
                dropped.append({"edinet_code": r.edinet_code, "year": r.year, "months": m})
            else:
                keep.append(r)
        return keep, dropped

    def _eligible_base(self, records: list, target: str) -> list:
        """回帰の母集団を作る。(record, shares, y) のタプル列を返す。

        除外条件は 業種なし / target が None・非正 / 株数推計不能 の3つのみ。
        株数は issued_shares 優先（fill率100%）で bs_bps はフォールバック
        （utils.shares_outstanding）のため、bs_bps 欠損だけでは除外されない。
        """
        base = []
        for r in records:
            if not r.industry:
                continue
            y_val = getattr(r, target, None)
            if y_val is None or y_val <= 0:
                continue
            shares = shares_outstanding(r)
            if shares is None or shares <= 0:
                continue
            base.append((r, float(shares), float(y_val)))
        return base

    def _presence_map(self, base: list, features: list,
                      zero_fill: bool) -> list[tuple[str, set]]:
        """各企業の (業種, 値が存在する選択列の集合) を前計算する。"""
        return [
            (r.industry,
             {f for f in features
              if _resolve_per_share_value(r, f, sh, zero_fill) is not None})
            for (r, sh, _y) in base
        ]

    def _select_features(self, base: list, features: list,
                         zero_fill: bool = True,
                         present: list | None = None) -> tuple[list, list]:
        """母集団全体で欠損率の高い説明変数を一括ドロップし、採用列集合を返す。

        _classify_by_sector の AND フィルタは「選択列が1つでも NULL の企業を全除外」
        するため、欠損のある列を重ねるほど全列が揃う企業が積で減り、最終的に 0 業種へ
        潰れる。ここでは母集団での欠損率が MAX_FEATURE_MISSING_RATE 超の列
        （特別損益・社債等の極端に疎な列）を全業種から一括で外す。

        業種構造上そもそも概念が無い列（銀行業の売上総利益など）は全体欠損率が低く
        ここでは残るため、業種単位の間引きは _sector_feature_sets が担う（Issue #434）。

        (kept_features, dropped_info) を返す。dropped_info は警告表示用の
        [{feature,label,missing,missing_rate}, ...]。
        """
        n = len(base)
        if n == 0 or not features:
            return list(features), []

        if present is None:
            present = self._presence_map(base, features, zero_fill)
        miss_count = {f: sum(1 for _ind, s in present if f not in s) for f in features}

        kept, dropped = [], []
        for f in features:
            if miss_count[f] / n > MAX_FEATURE_MISSING_RATE:
                dropped.append({
                    "feature":      f,
                    "label":        FEATURE_LABELS.get(f, f),
                    "missing":      miss_count[f],
                    "missing_rate": round(miss_count[f] / n * 100, 1),
                })
            else:
                kept.append(f)
        return kept, dropped

    def _sector_feature_sets(self, present: list, features: list, min_samples: int,
                             sector_missing_rate: float) -> tuple[dict, dict]:
        """業種ごとの採用列を決める（Issue #434）。

        業種内欠損率が sector_missing_rate 超の列をその業種からのみ外す。
        銀行業の売上総利益（業種内 100% 欠損）のように、業種構造上そもそも存在しない
        列が AND フィルタで業種を丸ごと全滅させるのを防ぐ。なお min_samples に届かない
        業種は、欠損最多列から1つずつ貪欲にドロップして届くか試す（中欠損列の AND 累積
        による全滅を解消）。

        (features_by_sector, dropped_by_sector) を返す。値はどちらも業種名キーの dict。
        """
        by_sector_present: dict[str, list[set]] = defaultdict(list)
        for ind, s in present:
            by_sector_present[ind].append(s)

        features_by_sector: dict[str, list] = {}
        dropped_by_sector: dict[str, list] = {}
        for ind, sets in by_sector_present.items():
            m = len(sets)
            miss = {f: sum(1 for s in sets if f not in s) for f in features}
            kept, dropped = [], []

            def _drop(f: str) -> None:
                dropped.append({
                    "feature":      f,
                    "label":        FEATURE_LABELS.get(f, f),
                    "missing":      miss[f],
                    "missing_rate": round(miss[f] / m * 100, 1),
                })

            for f in features:
                if miss[f] / m > sector_missing_rate:
                    _drop(f)
                else:
                    kept.append(f)

            # 貪欲ドロップ: AND 通過数が min_samples 未満の間、欠損最多列を外す
            while kept and sum(1 for s in sets if set(kept) <= s) < min_samples:
                worst = max(kept, key=lambda f: miss[f])
                if miss[worst] == 0:
                    break  # 残るは欠損ゼロ列のみ＝これ以上は純粋なサンプル不足
                kept.remove(worst)
                _drop(worst)

            features_by_sector[ind] = kept
            dropped_by_sector[ind] = dropped
        return features_by_sector, dropped_by_sector

    def _classify_by_sector(self, base: list, features, zero_fill: bool = True) -> dict:
        """母集団を業種ごとに振り分ける。features が全て揃う企業のみ採用（AND）。

        features はリスト（全業種共通）か、業種名 → 列リストの dict（業種別採用列）。
        """
        by_sector: dict[str, list] = defaultdict(list)
        for (r, shares, y_val) in base:
            feats = features.get(r.industry) if isinstance(features, dict) else features
            if not feats:
                continue
            row, ok = [], True
            for feat in feats:
                v = _resolve_per_share_value(r, feat, shares, zero_fill)
                if v is None:
                    ok = False
                    break
                row.append(v)
            if ok:
                by_sector[r.industry].append((row, y_val, r))
        return by_sector

    def _preprocess_sector(self, samples: list, features: list) -> tuple:
        """winsorize + z-score 正規化。(X_norm, y_normed, y_mu, y_sd, X_win_cols, raw_y_win) を返す。"""
        raw_X = [s[0] for s in samples]
        raw_y = [s[1] for s in samples]
        X_win_cols = []
        for fi in range(len(features)):
            col_w, _, _ = winsorize([row[fi] for row in raw_X])
            X_win_cols.append(col_w)
        raw_X_win = [
            [X_win_cols[fi][ri] for fi in range(len(features))]
            for ri in range(len(samples))
        ]
        raw_y_win, _, _ = winsorize(raw_y)
        X_norm: list = []
        for fi in range(len(features)):
            normed, _, _ = normalize([row[fi] for row in raw_X_win], "zscore")
            for ri, v in enumerate(normed):
                if fi == 0:
                    X_norm.append([1.0, v])
                else:
                    X_norm[ri].append(v)
        y_normed, y_mu, y_sd = normalize(raw_y_win, "zscore")
        return X_norm, y_normed, y_mu, y_sd, X_win_cols, raw_y_win

    def _fit_and_predict(self, X_norm: list, y_normed: list,
                         y_mu: float, y_sd: float, regularization: str) -> tuple:
        """OLS/Ridge フィット + 逆正規化予測値。失敗時は (None, None)。"""
        result = ridge_regression(X_norm, y_normed) if regularization == "ridge" \
            else ols(X_norm, y_normed)
        if not result:
            return None, None
        beta = result["beta"]
        all_yhat_norm = [sum(x * b for x, b in zip(row, beta)) for row in X_norm]
        all_yhat = [v * y_sd + y_mu for v in all_yhat_norm]
        return result, all_yhat

    def _persist_and_rank(self, db, sector: str, samples: list,
                          all_yhat: list, regularization: str) -> list:
        """予測値・乖離率を DB に保存し、業種内ランク付きリストを返す。

        書き込みは業種ぶんをまとめて1文で出す（Issue #506）。行ごとの `db.merge()` は
        SELECT→INSERT/UPDATE を行数ぶん往復し、夜間バッチ1回の台帳で `calls=3,623` に
        なっていた。転送量（0.30MB）ではなく往復回数の問題なので、台帳は `est_bytes` だけ
        でなく `calls` も所要の指標として読むこと。

        理論株価が 0 以下の社は乖離率・理論時価総額を空欄で保存し、業種内順位は末尾に置く（#1480）。
        株価の水準を当てる線形回帰なので、低位株・無配の社は業種平均から下へ引く寄与が積み上がって
        0 を割る（2026-12-18 実測 74 社・元データの異常ではない）。空欄なら乖離分析のランキングから
        外れる。`gap_ratio_pct` は学習パネル（`predict_gaps`）と共有なので、ここだけで空欄にする。
        """
        from database import upsert_regression_results_batch
        model = "ridge" if regularization == "ridge" else "ols"
        pending = []
        sector_preds = []
        for i, (_, actual, r) in enumerate(samples):
            predicted = all_yhat[i]
            meaningful = predicted > 0
            gap = gap_ratio_pct(predicted, actual) if meaningful else None
            predicted_mcap = (
                round(predicted / r.stock_price * r.market_cap, 0)
                if meaningful and r.market_cap and r.stock_price and r.stock_price > 0 else None
            )
            pending.append({
                "edinet_code": r.edinet_code, "year": r.year, "period_end": r.period_end,
                "predicted_market_cap": predicted_mcap, "gap_ratio": gap,
                "model": model, "sector": sector,
            })
            sector_preds.append({
                "sec_code":     r.sec_code or r.edinet_code,
                "company_name": r.company_name,
                "industry":     sector,
                "year":         r.year,
                "actual":       round(actual, 0),
                "predicted":    round(predicted, 0),
                "gap_ratio":    gap,
                "sector_rank":  None,
                "sector_total": len(samples),
            })
        upsert_regression_results_batch(db, pending)
        db.commit()
        # 空欄（理論株価が 0 以下・#1480）は「乖離率 0%」の位置へ紛れ込ませず末尾へ回す
        sorted_idxs = sorted(range(len(sector_preds)),
                             key=lambda i: (sector_preds[i]["gap_ratio"] is None,
                                            sector_preds[i]["gap_ratio"] or 0))
        for rank, idx in enumerate(sorted_idxs, 1):
            sector_preds[idx]["sector_rank"] = rank
        return sector_preds

    def _prune_unwritten(self, db, records: list, fitted_keys: set) -> int:
        """今回読んだ行のうち回帰に入らなかった行を `regression_results` から消す（#905）。

        保存は上書き（upsert）なので、列が空欄になった・業種が min_samples を割った等で回帰から
        外れた社には、前回までの gap_ratio が残る。`financial_metrics` VIEW が同じキーで結合する
        ため、乖離分析と買い推奨に古い値が出続け、次の晩以降も上書きされない（#900 で単体の値を
        消すと、単体の値から計算した乖離率だけが残る）。
        消すのは**今回読んだ行（各社の最新の通期行、`year` 指定ならその年度）だけ**。過去の年度の行と、
        `tradable_filters` で読まなかった廃止・停止の社の行（#780 で残すと決めた）には触れない。

        **`_persist_and_rank` を差し替えて書き込みを止める計測（`scripts/measure_sector_coverage.py`）は、
        このメソッドも差し替える**——消す対象は「回帰に入ったか」で決めるので、保存を止めても削除は走る。
        """
        from database import delete_regression_results
        stale = {_row_key(r) for r in records} - fitted_keys
        removed = delete_regression_results(db, stale)
        db.commit()
        return removed

    def _build_stat_entry(self, sector: str, samples: list, result: dict,
                          y_sd: float, X_norm: list, y_normed: list,
                          features: list, regularization: str,
                          X_win_cols: list) -> dict:
        """業種統計エントリ（診断統計・多重共線性チェック含む）を構築する。"""
        p_values = result.get("p_value", [])
        n_significant = (
            sum(1 for pv in p_values[1:] if not math.isnan(pv) and pv < 0.05)
            if regularization != "ridge" else None
        )
        collinearity = check_collinearity(X_win_cols, list(features))
        diag = None
        if regularization != "ridge":
            try:
                diag = ols_with_diagnostics(X_norm, y_normed, cov_type="HC3")
            except Exception as e:
                log.debug(f"業種 {sector} の診断統計（HC3）計算失敗（diag=None でフォールバック）: {e}")
                diag = None
        stat_entry = {
            "industry": sector,
            "n":        len(samples),
            "r2":       round(result["r2"], 4),
            "adj_r2":   round(result["adj_r2"], 4),
            "rmse":     round(result["rmse"] * y_sd, 2),
            "df":       result.get("df"),
            "rank":     result.get("rank"),
            "method":   result.get("method", "ols"),
            "alpha":    result.get("alpha"),
            "condition_number": (
                round(result["condition_number"], 2)
                if result.get("condition_number") is not None
                and math.isfinite(result.get("condition_number", float("inf")))
                else None
            ),
            "n_significant_features": n_significant,
            "p_values": [round(pv, 4) if not math.isnan(pv) else None for pv in p_values],
            "t_stats":  [round(t, 4) if t == t else None for t in result.get("t_stat", [])],
            "collinearity_warnings": {
                "high_corr_pairs": collinearity["high_corr_pairs"],
                "high_vif":        collinearity["high_vif"],
            },
        }
        if diag is not None:
            stat_entry["diagnostics"] = {
                "durbin_watson": round(diag["durbin_watson"], 3),
                "jarque_bera": (
                    {
                        "stat":     round(diag["jarque_bera"]["stat"], 3),
                        "pvalue":   round(diag["jarque_bera"]["pvalue"], 4),
                        "skew":     round(diag["jarque_bera"]["skew"], 3),
                        "kurtosis": round(diag["jarque_bera"]["kurtosis"], 3),
                    }
                    if diag.get("jarque_bera") is not None else None
                ),
                "f_stat":   round(diag["f_stat"], 3) if math.isfinite(diag.get("f_stat", float("nan"))) else None,
                "f_pvalue": round(diag["f_pvalue"], 6) if math.isfinite(diag.get("f_pvalue", float("nan"))) else None,
                "se_hc3":   [round(s, 4) if math.isfinite(s) else None for s in diag["se"]],
                "cov_type": diag["cov_type"],
            }
        return stat_entry

    def _prepare_fit(self, records: list, params: dict) -> _FitInputs:
        """母集団の選別・採用列の決定・プール予測までの共通部分（DB に触れない）。

        `execute`（保存する）と `predict_gaps`（保存しない・#626）が共有する。片方にだけ
        手を入れると、学習パネルの時点再現 gap と本番の gap が黙って別の手続きになる。
        """
        target              = params["target"]
        features            = params["features"]
        min_samples         = params["min_samples"]
        regularization      = params["regularization"]
        shrink_threshold    = params["shrink_threshold"]
        sector_missing_rate = params["sector_missing_rate"]
        zero_fill           = params["zero_fill_no_dividend"]

        base    = self._eligible_base(records, target)
        # 欠損率が高い説明変数を自動ドロップ（1項目の NULL で全社除外される事故を防ぐ）。
        # 段階1（全業種一括）→ 段階2（業種内）の順。以降の features は段階1の採用列を指す。
        present = self._presence_map(base, features, zero_fill)
        features, dropped_features = self._select_features(
            base, features, zero_fill, present=present)
        if not features:
            raise ValueError(
                f"選択した説明変数はすべて欠損率が高く（>{int(MAX_FEATURE_MISSING_RATE * 100)}%）"
                "自動除外されました（"
                + "、".join(f"{d['label']}: NULL {d['missing_rate']}%" for d in dropped_features)
                + "）。EPS・BPS・売上高・総資産など欠損の少ない項目を選択してください。"
            )

        present = [(ind, s & set(features)) for ind, s in present]
        features_by_sector, dropped_by_sector = self._sector_feature_sets(
            present, features, min_samples, sector_missing_rate)
        by_sector = self._classify_by_sector(base, features_by_sector, zero_fill)
        n_excluded_missing, excluded_by_feature = self._count_missing_exclusions(
            present, features_by_sector)

        # 部分プーリング: 薄業種の係数安定化のため全社プール OLS を事前フィット。
        # 業種別に採用列が違うと行ベクトルの次元が揃わないため、プール側は段階1採用列
        # （全業種共通）で別途組み直す。予測値は [円/株] なので業種予測とブレンド可能。
        global_pred_map: dict = {}
        if shrink_threshold > 0:
            pool_by_sector = self._classify_by_sector(base, features, zero_fill)
            all_eligible = [
                s for _, samples in pool_by_sector.items()
                if len(samples) >= min_samples
                for s in samples
            ]
            if all_eligible:
                X_g, y_g, y_g_mu, y_g_sd, _, _ = self._preprocess_sector(all_eligible, features)
                g_result, g_yhat = self._fit_and_predict(X_g, y_g, y_g_mu, y_g_sd, regularization)
                if g_result is not None:
                    # キーに period_end まで含める。決算期変更で同じ年度に期末違いの2行を持つ社が
                    # 実在し、(edinet_code, year) だと後の行が前の行を上書きして、どちらの予測で
                    # 縮約されるかが行の並びで決まる（#697）。
                    for i, s in enumerate(all_eligible):
                        global_pred_map[_row_key(s[2])] = g_yhat[i]

        return _FitInputs(
            features=features, dropped_features=dropped_features,
            features_by_sector=features_by_sector, dropped_by_sector=dropped_by_sector,
            by_sector=by_sector, global_pred_map=global_pred_map,
            n_excluded_missing=n_excluded_missing, excluded_by_feature=excluded_by_feature,
        )

    @staticmethod
    def _count_missing_exclusions(present: list, features_by_sector: dict) -> tuple[int, list]:
        """採用列のどれかが空欄で `_classify_by_sector` の AND に落ちる社を数える（#905）。

        `present` は `_classify_by_sector` と同じ判定（`_resolve_per_share_value`）で作った
        各社の「値がある列」なので、ここで数えた社がそのまま回帰から外れた社になる。
        業種の採用列が空（`_classify_by_sector` が業種ごと飛ばす）の社は欠損の除外ではないので数えない。
        連結の値が無い列（US-GAAP の営業利益・IFRS の売上総利益など）は補完せずに外す
        （ADR-0066）ので、黙って外さず列ごとの社数を返して画面と夜間の診断値に出す。
        """
        n_excluded = 0
        by_feature: dict[str, int] = defaultdict(int)
        for ind, s in present:
            kept = features_by_sector.get(ind) or []
            missing = [f for f in kept if f not in s]
            if not missing:
                continue
            n_excluded += 1
            for f in missing:
                by_feature[f] += 1
        excluded = [
            {"feature": f, "label": FEATURE_LABELS.get(f, f), "missing": n}
            for f, n in sorted(by_feature.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        return n_excluded, excluded

    def _fit_sector(self, prep: _FitInputs, sector: str, samples: list,
                    params: dict) -> _SectorFit | None:
        """1業種を当てはめて予測値を返す。社数不足・当てはめ失敗は None（DB に触れない）。"""
        regularization   = params["regularization"]
        shrink_threshold = params["shrink_threshold"]
        if len(samples) < params["min_samples"]:
            return None

        sector_features = prep.features_by_sector[sector]
        X_norm, y_normed, y_mu, y_sd, X_win_cols, _ = self._preprocess_sector(
            samples, sector_features)
        result, all_yhat = self._fit_and_predict(X_norm, y_normed, y_mu, y_sd, regularization)
        if result is None:
            return None

        # 薄業種: グローバル予測へ縮約（w = 1 - n/threshold、n=0 → 完全グローバル）
        n = len(samples)
        if prep.global_pred_map and n < shrink_threshold:
            w = 1.0 - n / shrink_threshold
            all_yhat = [
                w * prep.global_pred_map.get(_row_key(s[2]), yhat) + (1.0 - w) * yhat
                for s, yhat in zip(samples, all_yhat)
            ]
        return _SectorFit(samples=samples, all_yhat=all_yhat, result=result,
                          X_norm=X_norm, y_normed=y_normed, y_sd=y_sd,
                          X_win_cols=X_win_cols, features=sector_features)

    def predict_gaps(self, records: list, params: dict) -> dict:
        """読み込み済みレコードから乖離率だけを返す。**DB へは書かない**（#626・ADR-0057）。

        学習パネルの時点再現（`sector_gap_asof`）が月末ごとに呼ぶ。手続きは `execute` と
        同じ `_prepare_fit` → `_fit_sector` を通るので、本番の gap と同じ意味の値になる。
        戻りのキーは `(edinet_code, year, period_end)`。
        ただし理論株価が 0 以下の社は、本番（`_persist_and_rank`）が空欄にするのに対しここは
        −100% 未満の値を返す（#1480）。学習パネルの特徴量を変えないため。揃えるなら測り直しが要る。
        """
        prep = self._prepare_fit(records, params)
        out: dict = {}
        for sector, samples in sorted(prep.by_sector.items()):
            fit = self._fit_sector(prep, sector, samples, params)
            if fit is None:
                continue
            for (_row, actual, r), predicted in zip(fit.samples, fit.all_yhat):
                out[_row_key(r)] = gap_ratio_pct(predicted, actual)
        return out

    def execute(self, params: dict, db: Any) -> dict:
        features            = params["features"]
        min_samples         = params["min_samples"]
        regularization      = params["regularization"]
        year                = params["year"]
        shrink_threshold    = params["shrink_threshold"]
        zero_fill           = params["zero_fill_no_dividend"]

        if not features:
            raise ValueError("説明変数を1つ以上選択してください")

        progress.emit("財務データをロード")
        records = self._load_records(db, year, features)
        # 12 か月でない決算（決算期変更の短い・長い期・#1473）は学習から外す。records には残すので、
        # 前回までの乖離率は下の `_prune_unwritten` が消す（画面では「—」・ランキングに乗らない）。
        fit_records, short_period = self._drop_short_periods(db, records)
        prep = self._prepare_fit(fit_records, params)
        features, dropped_features = prep.features, prep.dropped_features
        dropped_by_sector = prep.dropped_by_sector

        sector_stats, all_predictions, n_skipped = [], [], 0
        fitted_keys: set = set()   # 回帰に入った行（#905 の削除の基準。`_persist_and_rank` の戻りに頼らない）
        n_removed_stale = 0

        # 進捗（#545）。業種数は数十なので間引かず1業種1件流す（業種名がそのまま
        # 「いまどこを回帰しているか」になる）。
        sectors = sorted(prep.by_sector.items())
        n_sectors = len(sectors)
        # 業種ごとに commit する（`_persist_and_rank`）ので、最初の業種から先は止めない（#849）。
        # 途中で止めると regression_results に新旧の業種が混ざる。取消はロードと前処理の間だけ。
        with progress.persisting("業種ごとに回帰して保存（ここからは取消できません）",
                                 "業種ごとに回帰（保存しない・ここからは取消できません）"):
            for done, (sector, samples) in enumerate(sectors):
                progress.emit(f"業種別に回帰: {sector}", done, n_sectors,
                              every=progress.EVERY_SECTORS)
                fit = self._fit_sector(prep, sector, samples, params)
                if fit is None:
                    n_skipped += 1
                    continue

                sector_preds = self._persist_and_rank(db, sector, fit.samples, fit.all_yhat,
                                                      regularization)
                stat_entry   = self._build_stat_entry(
                    sector, fit.samples, fit.result, fit.y_sd, fit.X_norm, fit.y_normed,
                    fit.features, regularization, fit.X_win_cols
                )
                stat_entry["features"] = list(fit.features)
                stat_entry["dropped_features"] = dropped_by_sector.get(sector, [])
                all_predictions.extend(sector_preds)
                sector_stats.append(stat_entry)
                fitted_keys.update(_row_key(s[2]) for s in fit.samples)

            progress.emit("業種別に回帰", n_sectors, n_sectors)
            # 1業種も当てはめられなかった回は消さない（設定の誤りで表を空にしない）。直後に raise する。
            if sector_stats:
                progress.emit("回帰に入らなかった社の古い乖離率を消す")
                n_removed_stale = self._prune_unwritten(db, records, fitted_keys)
        if not sector_stats:
            msg = (
                f"分析可能な業種がありません（各業種 {min_samples}社以上が必要）。"
                "min_samples を下げるか、説明変数を減らしてください。"
            )
            if dropped_features:
                msg += ("（欠損が多く自動除外: "
                        + "、".join(d["label"] for d in dropped_features) + "）")
            raise ValueError(msg)

        sector_stats.sort(key=lambda s: s["r2"], reverse=True)

        # 業種別ドロップの要約（採用業種のみ）。運用ログ・UI 警告で「なぜその業種の
        # 説明変数が減ったか」を追えるようにする（黙って落とすと原因追跡不能・#432 の教訓）。
        used_sectors = {s["industry"] for s in sector_stats}
        sector_dropped_summary = sorted(
            (
                f"{sec}:{'/'.join(d['feature'] for d in drops)}"
                for sec, drops in dropped_by_sector.items()
                if drops and sec in used_sectors
            )
        )

        return {
            "n_sectors":         len(sector_stats),
            "n_total":           sum(s["n"] for s in sector_stats),
            "n_skipped_sectors": n_skipped,
            "features_used":     features,
            "dropped_features":  dropped_features,
            "sector_dropped_features": sector_dropped_summary,
            "n_sectors_with_dropped_features": len(sector_dropped_summary),
            "zero_filled_features": sorted(ZERO_FILL_FEATURES & set(features)) if zero_fill else [],
            "sector_stats":      sector_stats,
            "results":           all_predictions,
            "shrink_threshold":  shrink_threshold,
            "n_shrunk_sectors":  (
                sum(1 for s in sector_stats if s["n"] < shrink_threshold)
                if shrink_threshold > 0 else 0
            ),
            # 採用列の空欄で外した社と、その列ごとの社数（#905・補完しない＝ADR-0066）
            "n_excluded_missing":  prep.n_excluded_missing,
            "excluded_by_feature": prep.excluded_by_feature,
            # 回帰に入らなかったので regression_results から消した前回までの行の数
            "n_removed_stale":     n_removed_stale,
            # 12 か月でない決算で学習から外した社（#1473）。乖離率は出さない
            "n_excluded_short_period": len(short_period),
            "excluded_short_period":   short_period,
        }


plugin = SectorOLSPlugin()
