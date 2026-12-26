"""collector.py のユニットテスト（純粋関数・DB/ネットワーク不要）。

対象: XBRL_MAP/CONSOLIDATED_KEYS 定数、XBRL パース（連結優先・前期スキップ・
値整形）、派生指標計算 calc_derived、列検出、raw 変換。
"""
import asyncio
import io
import os
import sys
import zipfile
from datetime import date, timedelta

import httpx
import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import collector
import collector_disclosures
import collector_financials
import collector_utils
import database
from collector import (
    CONSOLIDATED_KEYS,
    XBRL_MAP,
    _detect_xbrl_columns,
    _jquants_fetch_code,
    _jquants_fetch_date,
    calc_derived,
    collect_doc_ids_for_period,
    df_to_raw_rows,
    fetch_doc_list,
    fetch_xbrl_csv,
    parse_raw_rows,
    parse_xbrl_csv,
)
from collector_utils import (
    EDINET_MAX_CONSECUTIVE_FAILURES,
    EdinetAccessError,
    JQuantsRateLimited,
    redact_secrets,
)


# ── ネットワーク系のモック補助（httpx 組み込み MockTransport・新規依存なし）──────

def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _const(response: httpx.Response):
    def handler(request):
        return response
    return handler


def _queue(*responses):
    it = iter(responses)
    def handler(request):
        return next(it)
    return handler


def _zip_bytes(name: str, data: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(name, data)
    return buf.getvalue()


# ── 定数 ─────────────────────────────────────────────────────────────────────

class TestConstants:
    def test_xbrl_map_structure(self):
        for elem, mapped in XBRL_MAP.items():
            assert isinstance(mapped, tuple) and len(mapped) == 2
            assert mapped[0] in {"bs", "pl", "cf", "val", "nonfin", "meta"}

    def test_xbrl_map_known_mappings(self):
        assert XBRL_MAP["NetSales"] == ("pl", "revenue")
        assert XBRL_MAP["Assets"] == ("bs", "total_assets")
        assert XBRL_MAP["NetCashProvidedByUsedInOperatingActivities"] == ("cf", "operating_cf")

    def test_xbrl_map_c2_mappings(self):
        # 網羅性追加（C2）の標準要素マッピング
        assert XBRL_MAP["PropertyPlantAndEquipment"] == ("bs", "ppe_total")
        assert XBRL_MAP["PropertyPlantAndEquipmentIFRS"] == ("bs", "ppe_total")
        assert XBRL_MAP["InvestmentsAndOtherAssets"] == ("bs", "investments_other_assets")
        assert XBRL_MAP["DepreciationAndAmortizationOpeCF"] == ("pl", "depreciation")
        assert XBRL_MAP["ExtraordinaryIncome"] == ("pl", "extraordinary_income")
        assert XBRL_MAP["ExtraordinaryLoss"] == ("pl", "extraordinary_loss")
        assert XBRL_MAP["NumberOfEmployees"] == ("nonfin", "employees")
        assert XBRL_MAP["NumberOfIssuedSharesAsOfFiscalYearEndIssuedSharesTotalNumberOfSharesEtc"] \
            == ("nonfin", "issued_shares")

    def test_consolidated_keys(self):
        assert CONSOLIDATED_KEYS == ["Consolidated"]


# ── parse_raw_rows ───────────────────────────────────────────────────────────

class TestParseRawRows:
    def _row(self, element, context, value):
        return {"element": element, "context": context, "value": value}

    def test_maps_elements(self):
        rows = [
            self._row("NetSales", "CurrentYearConsolidatedDuration", "1000"),
            self._row("OperatingIncome", "CurrentYearConsolidatedDuration", "200"),
            self._row("Assets", "CurrentYearConsolidatedInstant", "5000"),
        ]
        res = parse_raw_rows(rows)
        assert res["pl"]["revenue"] == 1000.0
        assert res["pl"]["operating_profit"] == 200.0
        assert res["bs"]["total_assets"] == 5000.0

    def test_consolidated_beats_member(self):
        # 行順に依存せず、連結(優先度2) が メンバー付き(優先度0) に勝つ
        rows = [
            self._row("NetSales", "CurrentYearDuration_NonConsolidatedMember", "100"),
            self._row("NetSales", "CurrentYearConsolidatedDuration", "1000"),
        ]
        assert parse_raw_rows(rows)["pl"]["revenue"] == 1000.0

    def test_comma_in_value(self):
        rows = [self._row("NetSales", "CurrentYearConsolidatedDuration", "1,234")]
        assert parse_raw_rows(rows)["pl"]["revenue"] == 1234.0

    def test_prior_year_skipped(self):
        rows = [self._row("NetSales", "Prior1YearConsolidatedDuration", "999")]
        assert "revenue" not in parse_raw_rows(rows)["pl"]

    def test_invalid_value_skipped(self):
        rows = [self._row("NetSales", "CurrentYearConsolidatedDuration", "N/A")]
        assert "revenue" not in parse_raw_rows(rows)["pl"]

    def test_unknown_element_ignored(self):
        rows = [self._row("SomeUnknownTag", "CurrentYearConsolidatedDuration", "123")]
        res = parse_raw_rows(rows)
        assert res["bs"] == {} and res["pl"] == {} and res["cf"] == {}


# ── parse_xbrl_csv ───────────────────────────────────────────────────────────

class TestParseXbrlCsv:
    def test_parses_dataframe(self):
        df = pd.DataFrame({
            "要素ID": ["jppfs_cor:NetSales", "jppfs_cor:Assets"],
            "コンテキストID": ["CurrentYearConsolidatedDuration", "CurrentYearConsolidatedInstant"],
            "値": ["1000", "5000"],
        })
        res = parse_xbrl_csv(df, "E00001", "2023-03-31")
        assert res["pl"]["revenue"] == 1000.0
        assert res["bs"]["total_assets"] == 5000.0

    def test_none_or_empty_returns_empty(self):
        empty = {"bs": {}, "pl": {}, "cf": {}, "val": {}, "nonfin": {}, "meta": {}}
        assert parse_xbrl_csv(None, "E00001", "2023-03-31") == empty
        assert parse_xbrl_csv(pd.DataFrame(), "E00001", "2023-03-31") == empty

    def test_element_namespace_is_stripped(self):
        df = pd.DataFrame({
            "要素ID": ["jpcrp_cor:OperatingProfit"],
            "コンテキストID": ["CurrentYearConsolidatedDuration"],
            "値": ["321"],
        })
        assert parse_xbrl_csv(df, "E00001", "2023-03-31")["pl"]["operating_profit"] == 321.0

    def test_capex_extracted_by_label_for_extension_element(self):
        """設備投資は企業独自の拡張要素IDでタグ付けされるため、項目名（ラベル）で捕捉する。
        値は支出＝負（アウトフロー）に統一される。"""
        df = pd.DataFrame({
            "要素ID": [
                "jppfs_cor:NetCashProvidedByUsedInInvestmentActivities",
                "jpcrp030000-asr_E99999-000:PurchaseOfPPEExtension",  # 拡張要素（要素IDでは不一致）
            ],
            "項目名": ["投資活動によるキャッシュ・フロー", "有形固定資産の取得による支出"],
            "コンテキストID": ["CurrentYearConsolidatedDuration", "CurrentYearConsolidatedDuration"],
            "値": ["-5000", "3000"],
        })
        cf = parse_xbrl_csv(df, "E99999", "2025-03-31")["cf"]
        assert cf["investing_cf"] == -5000.0
        assert cf["capex"] == -3000.0  # 支出＝負に統一（絶対値3000）

    def test_capex_label_does_not_match_sale_proceeds(self):
        """「有形固定資産の売却による収入」を capex に誤マッチしないこと。"""
        df = pd.DataFrame({
            "要素ID": ["jpcrp030000-asr_E99999-000:ProceedsExt"],
            "項目名": ["有形固定資産の売却による収入"],
            "コンテキストID": ["CurrentYearConsolidatedDuration"],
            "値": ["200"],
        })
        assert "capex" not in parse_xbrl_csv(df, "E99999", "2025-03-31")["cf"]

    def test_nan_cells_do_not_crash_parse(self):
        """pandas 3.0 で `astype(str)` が NaN を float のまま残す回帰の防止。

        要素ID/コンテキストID/項目名のいずれに NaN があってもクラッシュせず、
        正常行（有形固定資産・capex）は抽出される。修正前は label の NaN が
        `_match_capex_by_label` で `argument of type 'float' is not iterable` を
        投げ、C2 補完が全件失敗していた。
        """
        df = pd.DataFrame({
            "要素ID": ["jppfs_cor:PropertyPlantAndEquipment", np.nan,
                       "jpcrp030000-asr_E99999-000:PurchaseOfPPEExtension"],
            "コンテキストID": ["CurrentYearConsolidatedInstant", "CurrentYearConsolidatedDuration", np.nan],
            "項目名": [np.nan, "ダミー", "有形固定資産の取得による支出"],
            "値": ["1000", "999", "500"],
        })
        res = parse_xbrl_csv(df, "E99999", "2025-03-31")
        assert res["bs"]["ppe_total"] == 1000.0
        assert res["cf"]["capex"] == -500.0

    # ── C2: 網羅性追加項目 ──────────────────────────────────────────────────
    def test_c2_bs_pl_fields_extracted(self):
        """有形固定資産合計/投資その他/研究開発費/減価償却費/特別損益を標準要素から抽出。"""
        df = pd.DataFrame({
            "要素ID": [
                "jppfs_cor:PropertyPlantAndEquipment",
                "jppfs_cor:InvestmentsAndOtherAssets",
                "jpcrp_cor:ResearchAndDevelopmentExpensesResearchAndDevelopmentActivities",
                "jppfs_cor:DepreciationAndAmortizationOpeCF",
                "jppfs_cor:ExtraordinaryIncome",
                "jppfs_cor:ExtraordinaryLoss",
            ],
            "コンテキストID": ["CurrentYearConsolidatedInstant", "CurrentYearConsolidatedInstant",
                              "CurrentYearConsolidatedDuration", "CurrentYearConsolidatedDuration",
                              "CurrentYearConsolidatedDuration", "CurrentYearConsolidatedDuration"],
            "値": ["31778", "12066", "3241", "2757", "445", "41"],
        })
        res = parse_xbrl_csv(df, "E00001", "2025-03-31")
        assert res["bs"]["ppe_total"] == 31778.0
        assert res["bs"]["investments_other_assets"] == 12066.0
        assert res["pl"]["rd_expenses"] == 3241.0
        assert res["pl"]["depreciation"] == 2757.0
        assert res["pl"]["extraordinary_income"] == 445.0
        assert res["pl"]["extraordinary_loss"] == 41.0

    @pytest.mark.parametrize("elem,ctx", [
        # 書類の実物から写した要素と文脈（#1145・2026-11-06）
        ("jppfs_cor:DepreciationAndOtherAmortizationOpeCF", "CurrentYearDuration_NonConsolidatedMember"),  # かっこ S100XTRE（単体のみの会社）
        ("jpigp_cor:DepreciationAndAmortizationOfIntangibleAssetsOpeCFIFRS", "CurrentYearDuration"),       # 日立 S100YGBO
        ("jpigp_cor:DepreciationExpenseOpeCFIFRS", "CurrentYearDuration"),                                 # NTT S100YCP3
    ])
    def test_depreciation_tag_variants(self, elem, ctx):
        df = pd.DataFrame({"要素ID": [elem], "コンテキストID": [ctx], "値": ["1790983000000"]})
        assert parse_xbrl_csv(df, "E00001", "2026-03-31")["pl"]["depreciation"] == 1790983000000.0

    @pytest.mark.parametrize("order", [0, 1])
    def test_depreciation_expense_only_loses_tie_to_total(self, order):
        """減価償却費だけのタグは、償却を含む合計のタグに CSV の並び順に関わらず負ける（#1145）。"""
        rows = [("jpigp_cor:DepreciationExpenseOpeCFIFRS", "68282000000"),
                ("jpigp_cor:DepreciationAndAmortizationOpeCFIFRS", "77853000000")]
        if order:
            rows.reverse()
        df = pd.DataFrame({"要素ID": [r[0] for r in rows],
                           "コンテキストID": ["CurrentYearDuration"] * 2,
                           "値": [r[1] for r in rows]})
        assert parse_xbrl_csv(df, "E01585", "2026-03-31")["pl"]["depreciation"] == 77853000000.0

    def test_c2_ppe_total_ifrs_variant(self):
        df = pd.DataFrame({
            "要素ID": ["jpigp_cor:PropertyPlantAndEquipmentIFRS"],
            "コンテキストID": ["CurrentYearInstant"],
            "値": ["15333693"],
        })
        assert parse_xbrl_csv(df, "E02144", "2025-03-31")["bs"]["ppe_total"] == 15333693.0

    def test_c2_employees_consolidated_total_beats_segments(self):
        """従業員数は連結総額(メンバー無し context=priority1)がセグメント/非連結(member=priority0)に勝つ。
        セグメント context は ...ReportableSegmentMember（直前にアンダースコア無し）でも breakdown 扱い。"""
        df = pd.DataFrame({
            "要素ID": ["jpcrp_cor:NumberOfEmployees"] * 3,
            "コンテキストID": [
                "CurrentYearInstant_jpcrp030000-asr_E03144-000NITORIReportableSegmentMember",  # segment → 0
                "CurrentYearInstant_NonConsolidatedMember",                                    # 非連結 → 0
                "CurrentYearInstant",                                                          # 連結総額 → 1
            ],
            "値": ["18670", "939", "19967"],
        })
        assert parse_xbrl_csv(df, "E03144", "2025-03-31")["nonfin"]["employees"] == 19967.0

    def test_c2_issued_shares_prefers_fiscal_year_end_exact(self):
        """期末発行済株式総数: 正確値(FilingDateInstant・メンバー無し=priority1)が
        経営指標等の丸めSummary(NonConsolidatedMember=priority0)に勝つ。大株数もfloatで保持。"""
        df = pd.DataFrame({
            "要素ID": [
                "jpcrp_cor:TotalNumberOfIssuedSharesSummaryOfBusinessResults",
                "jpcrp_cor:NumberOfIssuedSharesAsOfFiscalYearEndIssuedSharesTotalNumberOfSharesEtc",
            ],
            "コンテキストID": ["CurrentYearInstant_NonConsolidatedMember", "FilingDateInstant"],
            "値": ["15794987000", "15794987460"],
        })
        assert parse_xbrl_csv(df, "E02144", "2025-03-31")["nonfin"]["issued_shares"] == 15794987460.0

    def test_ifrs_cf_detail_elements_extracted(self):
        """IFRS決算のCF計算書本体（NetCash...IFRS）から営業/投資/財務CF・現金増減を抽出する。
        トヨタ等のIFRS大企業のCFが全NULLになっていた根本原因（要素ID未登録）の回帰防止。
        コンテキストは Consolidated を含まない CurrentYearDuration。"""
        df = pd.DataFrame({
            "要素ID": [
                "jpigp_cor:NetCashProvidedByUsedInOperatingActivitiesIFRS",
                "jpigp_cor:NetCashProvidedByUsedInInvestingActivitiesIFRS",
                "jpigp_cor:NetCashProvidedByUsedInFinancingActivitiesIFRS",
                "jpigp_cor:NetIncreaseDecreaseInCashAndCashEquivalentsIFRS",
            ],
            "コンテキストID": ["CurrentYearDuration"] * 4,
            "値": ["3696934", "-4189736", "197236", "-429656"],
        })
        cf = parse_xbrl_csv(df, "E02144", "2025-03-31")["cf"]
        assert cf["operating_cf"] == 3696934.0
        assert cf["investing_cf"] == -4189736.0
        assert cf["financing_cf"] == 197236.0
        assert cf["net_change_cash"] == -429656.0

    def test_ifrs_cf_summary_section_elements_extracted(self):
        """CF計算書本体を独自拡張要素でタグ付けする企業向けに、
        「主要な経営指標等の推移」(...IFRSSummaryOfBusinessResults) からも当期CFを拾う。
        Prior年度（Prior4YearDuration）は除外し CurrentYearDuration のみ採用する。"""
        df = pd.DataFrame({
            "要素ID": [
                "jpcrp_cor:CashFlowsFromUsedInOperatingActivitiesIFRSSummaryOfBusinessResults",
                "jpcrp_cor:CashFlowsFromUsedInOperatingActivitiesIFRSSummaryOfBusinessResults",
                "jpcrp_cor:CashFlowsFromUsedInInvestingActivitiesIFRSSummaryOfBusinessResults",
                "jpcrp_cor:CashFlowsFromUsedInFinancingActivitiesIFRSSummaryOfBusinessResults",
            ],
            "コンテキストID": [
                "Prior4YearDuration",   # 過年度 → 除外されること
                "CurrentYearDuration",
                "CurrentYearDuration",
                "CurrentYearDuration",
            ],
            "値": ["2727162", "3696934", "-4189736", "197236"],
        })
        cf = parse_xbrl_csv(df, "E02144", "2025-03-31")["cf"]
        assert cf["operating_cf"] == 3696934.0  # 過年度2727162ではなく当期
        assert cf["investing_cf"] == -4189736.0
        assert cf["financing_cf"] == 197236.0

    def test_usgaap_cf_and_consolidated_metrics_from_summary(self):
        """US-GAAP決算（キヤノン・コマツ・オリックス・野村等）のCF合計・連結売上・純利益・
        総資産・純資産・EPS/BPS は ...USGAAPSummaryOfBusinessResults に集約される。
        連結値(CurrentYear*,優先度1)が非連結NetSales(メンバー,優先度0)に勝つことも確認。"""
        df = pd.DataFrame({
            "要素ID": [
                "jpcrp_cor:RevenuesUSGAAPSummaryOfBusinessResults",
                "jppfs_cor:NetSales",  # 非連結（メンバー）→ 連結値に負ける
                "jpcrp_cor:NetIncomeLossAttributableToOwnersOfParentUSGAAPSummaryOfBusinessResults",
                "jpcrp_cor:TotalAssetsUSGAAPSummaryOfBusinessResults",
                "jpcrp_cor:EquityAttributableToOwnersOfParentUSGAAPSummaryOfBusinessResults",  # 株主資本 → total_equity
                "jpcrp_cor:BasicEarningsLossPerShareUSGAAPSummaryOfBusinessResults",
                "jpcrp_cor:EquityAttributableToOwnersOfParentPerShareUSGAAPSummaryOfBusinessResults",
                "jpcrp_cor:CashFlowsFromUsedInOperatingActivitiesUSGAAPSummaryOfBusinessResults",
                "jpcrp_cor:CashFlowsFromUsedInInvestingActivitiesUSGAAPSummaryOfBusinessResults",
                "jpcrp_cor:CashFlowsFromUsedInFinancingActivitiesUSGAAPSummaryOfBusinessResults",
            ],
            "コンテキストID": [
                "CurrentYearDuration",
                "CurrentYearDuration_NonConsolidatedMember",
                "CurrentYearDuration",
                "CurrentYearInstant",
                "CurrentYearInstant",
                "CurrentYearDuration",
                "CurrentYearInstant",
                "CurrentYearDuration",
                "CurrentYearDuration",
                "CurrentYearDuration",
            ],
            "値": ["4624727", "1837606", "332053", "6135044", "3491808",
                   "367.48", "3974.81", "475903", "-237450", "-179221"],
        })
        res = parse_xbrl_csv(df, "E02274", "2025-12-31")
        assert res["pl"]["revenue"] == 4624727.0  # 連結。非連結1837606ではない
        assert res["pl"]["net_income"] == 332053.0
        assert res["bs"]["total_assets"] == 6135044.0
        assert res["bs"]["total_equity"] == 3491808.0  # 株主資本→total_equity（ROE/自己資本比率の整合）
        assert res["pl"]["eps"] == 367.48
        assert res["bs"]["bps"] == 3974.81
        assert res["cf"]["operating_cf"] == 475903.0
        assert res["cf"]["investing_cf"] == -237450.0
        assert res["cf"]["financing_cf"] == -179221.0

    def test_ifrs_netsales_beats_nonconsolidated(self):
        """「売上収益(Revenue)」ではなく「売上高(NetSales)」をIFRSで使う企業（ソニー等）。
        連結 NetSalesIFRS(CurrentYearDuration,優先度1) が非連結 NetSales(メンバー,優先度0)に勝つ。"""
        df = pd.DataFrame({
            "要素ID": [
                "jpigp_cor:NetSalesIFRS",
                "jppfs_cor:NetSales",  # 非連結（メンバー）
            ],
            "コンテキストID": [
                "CurrentYearDuration",
                "CurrentYearDuration_NonConsolidatedMember",
            ],
            "値": ["12034917", "173940"],
        })
        assert parse_xbrl_csv(df, "E01777", "2025-03-31")["pl"]["revenue"] == 12034917.0

    def test_operating_revenue_summary_mapped_to_revenue(self):
        """「売上高」ではなく「営業収益」を使う非金融＋証券（鉄道・電力・小売・不動産・証券等）。
        経営指標等の OperatingRevenue1SummaryOfBusinessResults（必ず連結, CurrentYearDuration）を
        売上に採り、非連結 NetSales(メンバー,優先度0) に勝つ。"""
        df = pd.DataFrame({
            "要素ID": [
                "jpcrp_cor:OperatingRevenue1SummaryOfBusinessResults",
                "jppfs_cor:NetSales",  # 非連結（メンバー）
            ],
            "コンテキストID": [
                "CurrentYearDuration",
                "CurrentYearDuration_NonConsolidatedMember",
            ],
            "値": ["2887553", "100000"],
        })
        assert parse_xbrl_csv(df, "E04147", "2025-03-31")["pl"]["revenue"] == 2887553.0

    def test_holdco_nonconsolidated_operating_revenue_not_mapped(self):
        """金融持株会社（銀行・保険）対策: 連結営業収益が無く、提出会社単体（NonConsolidatedMember）の
        OperatingRevenue1SummaryOfBusinessResults しか無い場合は revenue に採らない（NULL維持）。
        経常収益(OrdinaryIncomeSummary)も売上ではないので未マップ。
        （非連結値を採ると MUFG 1.3兆=単体・純利益率144% になる回帰の防止）"""
        df = pd.DataFrame({
            "要素ID": [
                "jpcrp_cor:OperatingRevenue1SummaryOfBusinessResults",  # 提出会社単体のみ（連結なし）
                "jpcrp_cor:OrdinaryIncomeSummaryOfBusinessResults",     # 経常収益（売上ではない）
            ],
            "コンテキストID": ["CurrentYearDuration_NonConsolidatedMember", "CurrentYearDuration"],
            "値": ["1343267", "13629997"],
        })
        assert "revenue" not in parse_xbrl_csv(df, "E03606", "2025-03-31")["pl"]

    def test_operating_revenue_consolidated_beats_nonconsolidated_member(self):
        """連結 OperatingRevenue1Summary(CurrentYearDuration) が、同一企業の提出会社単体
        (NonConsolidatedMember) の同要素に勝つ（大和証券・JR東日本のように両方ある場合）。"""
        df = pd.DataFrame({
            "要素ID": ["jpcrp_cor:OperatingRevenue1SummaryOfBusinessResults"] * 2,
            "コンテキストID": ["CurrentYearDuration_NonConsolidatedMember", "CurrentYearDuration"],
            "値": ["111013", "1372014"],
        })
        assert parse_xbrl_csv(df, "E03753", "2025-03-31")["pl"]["revenue"] == 1372014.0


class TestMatchCapexByLabel:
    @pytest.mark.parametrize("label,expected", [
        ("有形固定資産の取得による支出", True),
        ("有形固定資産及び無形固定資産の取得による支出", True),
        ("有形固定資産の購入による支出", True),
        ("有形固定資産の売却による収入", False),
        ("無形固定資産の取得による支出", False),
        ("投資有価証券の取得による支出", False),
        ("有形固定資産の除却による減少", False),
        ("", False),
    ])
    def test_label_matching(self, label, expected):
        from collector import _match_capex_by_label
        assert _match_capex_by_label(label) is expected


# ── 連結の売上高の選択（#852）────────────────────────────────────────────────
# 検体は 2026-10-08 に EDINET から取得した実際の書類の行（要素ID・コンテキストID・値）を写した。
# 推測で書くと、実際の書類のタグ名・コンテキスト名を読めないことを検出できない。

def _xbrl_df(rows):
    return pd.DataFrame(rows, columns=["要素ID", "コンテキストID", "値"])


# E02144 トヨタ 2026年度（S100Y8NY）: 連結の営業収益は独自拡張タグ。単体の NetSales が採られていた
_TOYOTA_S100Y8NY = [
    ("jpcrp030000-asr_E02144-000:OperatingRevenuesIFRSKeyFinancialData", "CurrentYearDuration", "50684952000000"),
    ("jpcrp_cor:NetSalesSummaryOfBusinessResults", "CurrentYearDuration_NonConsolidatedMember", "18259979000000"),
    ("jpcrp030000-asr_E02144-000:SalesOfProductsIFRS", "CurrentYearDuration", "45865949000000"),
    ("jpigp_cor:CostOfSalesIFRS", "CurrentYearDuration", "39141418000000"),
    ("jppfs_cor:NetSales", "CurrentYearDuration_NonConsolidatedMember", "18259979000000"),
]
# E05156 2026年度（S100YIB5）: 売上を「収益」と呼ぶ IFRS の標準タグ Revenue2IFRS
_E05156_S100YIB5 = [
    ("jpcrp030000-asr_E05156-000:Revenue2IFRSSummaryOfBusinessResults", "CurrentYearDuration", "40971000000"),
    ("jpcrp_cor:NetSalesSummaryOfBusinessResults", "CurrentYearDuration_NonConsolidatedMember", "10171000000"),
    ("jpigp_cor:Revenue2IFRS", "CurrentYearDuration", "40971000000"),
    ("jpigp_cor:CostOfSalesIFRS", "CurrentYearDuration", "13285000000"),
    ("jppfs_cor:NetSales", "CurrentYearDuration_NonConsolidatedMember", "10171000000"),
]
# E03345 2023年度（S100QTB3）: 営業収益の独自拡張タグ（トヨタと同名）
_E03345_S100QTB3 = [
    ("jpcrp030000-asr_E03345-000:OperatingRevenuesIFRSKeyFinancialData", "CurrentYearDuration", "1000385000000"),
    ("jpcrp030000-asr_E03345-000:OperatingRevenuesIFRS", "CurrentYearDuration", "1000385000000"),
    ("jpigp_cor:CostOfSalesIFRS", "CurrentYearDuration", "473074000000"),
    ("jppfs_cor:NetSales", "CurrentYearDuration_NonConsolidatedMember", "26419000000"),
]
# E00317 2026年度（S100YHJP）: 名前に Consolidated を含むセグメントが連結総額に勝っていた
_E00317_S100YHJP = [
    ("jppfs_cor:NetSales",
     "CurrentYearDuration_jpcrp030000-asr_E00317-000ConsolidatedSubsidiariesReportableSegmentsMember",
     "93814000000"),
    ("jppfs_cor:NetSales", "CurrentYearDuration", "439615000000"),
    ("jppfs_cor:NetSales", "CurrentYearDuration_NonConsolidatedMember", "413353000000"),
]
# E05663 2026年度（S100Z38F）: 同上
_E05663_S100Z38F = [
    ("jppfs_cor:NetSales",
     "CurrentYearDuration_jpcrp030000-asr_E05663-000ConsolidatedFinancialDisclosureBusinessReportableSegmentMember",
     "9648249000"),
    ("jppfs_cor:NetSales", "CurrentYearDuration", "30481393000"),
    ("jppfs_cor:OperatingRevenue1", "CurrentYearDuration_NonConsolidatedMember", "5524677000"),
]
# E01254 2026年度（S100YDBT）: 日本基準の連結。売上総利益が本当に赤字（売上原価 > 売上高）で、選択は変わらない
_E01254_S100YDBT = [
    ("jppfs_cor:NetSales", "CurrentYearDuration", "9414000000"),
    ("jppfs_cor:CostOfSales", "CurrentYearDuration", "12555000000"),
    ("jppfs_cor:NetSales", "CurrentYearDuration_NonConsolidatedMember", "8679000000"),
    ("jppfs_cor:CostOfSales", "CurrentYearDuration_NonConsolidatedMember", "11861000000"),
]


class TestConsolidatedRevenue:
    """連結の売上高が単体・セグメントの値に負けないこと（#852）。行の並びに依存しないことも縛る。"""

    @pytest.mark.parametrize("rows, revenue", [
        (_TOYOTA_S100Y8NY, 50684952000000.0),
        (_E05156_S100YIB5, 40971000000.0),
        (_E03345_S100QTB3, 1000385000000.0),
        (_E00317_S100YHJP, 439615000000.0),
        (_E05663_S100Z38F, 30481393000.0),
        (_E01254_S100YDBT, 9414000000.0),
    ], ids=["E02144", "E05156", "E03345", "E00317", "E05663", "E01254-unchanged"])
    @pytest.mark.parametrize("order", ["as_filed", "reversed"])
    def test_consolidated_revenue_is_chosen(self, rows, revenue, order):
        rows = rows if order == "as_filed" else rows[::-1]
        assert parse_xbrl_csv(_xbrl_df(rows), "E00000", "2026-03-31")["pl"]["revenue"] == revenue

    @pytest.mark.parametrize("order", ["as_filed", "reversed"])
    def test_parse_raw_rows_agrees(self, order):
        rows = _E00317_S100YHJP if order == "as_filed" else _E00317_S100YHJP[::-1]
        raw = [{"element": e.split(":")[-1], "context": c, "value": v} for e, c, v in rows]
        assert parse_raw_rows(raw)["pl"]["revenue"] == 439615000000.0

    def test_revenue_and_cost_share_the_consolidated_basis(self):
        """トヨタ: 売上高と売上原価が同じ連結の基準になる（食い違いの本体）。"""
        pl = parse_xbrl_csv(_xbrl_df(_TOYOTA_S100Y8NY), "E02144", "2026-03-31")["pl"]
        assert pl["revenue"] == 50684952000000.0
        assert pl["cost_of_sales"] == 39141418000000.0
        assert pl["cost_of_sales"] < pl["revenue"]

    def test_new_revenue_tags_are_mapped(self):
        for tag in ("Revenue2IFRS", "Revenue2IFRSSummaryOfBusinessResults",
                    "OperatingRevenuesIFRS", "OperatingRevenuesIFRSKeyFinancialData"):
            assert XBRL_MAP[tag] == ("pl", "revenue")

    def test_component_extension_tags_are_not_mapped(self):
        """トヨタの SalesOfProductsIFRS は商品・製品売上だけの内訳。合計に似た名前を足していない。"""
        assert "SalesOfProductsIFRS" not in XBRL_MAP

    @pytest.mark.parametrize("ctx, priority", [
        ("CurrentYearConsolidatedDuration", 3),  # 旧形式: 名前で連結を名乗る
        ("CurrentYearDuration", 2),               # 現行の連結総額
        ("CurrentYearDuration_NonConsolidatedMember", 1),   # 単体の総額はセグメントより上（#1488）
        ("CurrentYearDuration_NonConsolidatedMember_jpcrp030000-asr_E37207-000DTxProductBusinessReportableSegmentMember", 0),
        ("CurrentYearDuration_jpcrp030000-asr_E00317-000ConsolidatedSubsidiariesReportableSegmentsMember", 0),
        ("CurrentYearDuration_ConsolidatedAccountingGroupMember", 0),
        ("CurrentYearInstant_jpcrp030000-asr_E03144-000NITORIReportableSegmentMember", 0),
    ])
    def test_context_priority(self, ctx, priority):
        assert collector_financials._context_priority(ctx) == priority


# ── 旧様式の四半期報告書の H1: 半期累計と直近3か月（#871）──────────────────────
# 検体は E02144 トヨタ 2021年 H1（S100K3J3）の実際の行。同じ要素が半期の累計
# （CurrentYTDDuration）と直近3か月（CurrentQuarterDuration）の2つで並び、どちらも
# メンバーを持たないので優先度が同じ＝先に来た方が採られていた。
_TOYOTA_S100K3J3 = [
    ("jpcrp040300-q2r_E02144-000:OperatingRevenuesIFRSKeyFinancialData", "CurrentYTDDuration", "11375223000000"),
    ("jpcrp040300-q2r_E02144-000:OperatingRevenuesIFRSKeyFinancialData", "CurrentQuarterDuration", "6774427000000"),
]


class TestInterimYtdOverQuarter:
    """H1 行の P/L・CF は並び順に関わらず半期累計から採る（#871）。"""

    @pytest.mark.parametrize("order", ["as_filed", "reversed"])
    def test_ytd_is_chosen_regardless_of_order(self, order):
        rows = _TOYOTA_S100K3J3 if order == "as_filed" else _TOYOTA_S100K3J3[::-1]
        pl = parse_xbrl_csv(_xbrl_df(rows), "E02144", "2021-09-30")["pl"]
        assert pl["revenue"] == 11375223000000.0, "3か月分（7〜9月）の値が採られている"

    @pytest.mark.parametrize("order", ["as_filed", "reversed"])
    def test_parse_raw_rows_agrees(self, order):
        rows = _TOYOTA_S100K3J3 if order == "as_filed" else _TOYOTA_S100K3J3[::-1]
        raw = [{"element": e.split(":")[-1], "context": c, "value": v} for e, c, v in rows]
        assert parse_raw_rows(raw)["pl"]["revenue"] == 11375223000000.0

    def test_quarter_only_value_is_not_taken(self):
        """3か月しか無い項目は NULL のまま（H1 行へ3か月分が入ると黙って誤る）。"""
        rows = [r for r in _TOYOTA_S100K3J3 if r[1] == "CurrentQuarterDuration"]
        assert "revenue" not in parse_xbrl_csv(_xbrl_df(rows), "E02144", "2021-09-30")["pl"]

    def test_quarter_end_balance_is_still_taken(self):
        """B/S は時点（CurrentQuarterInstant＝第2四半期末＝半期末の残高）から採る。Duration ではない。"""
        rows = [("jppfs_cor:Assets", "CurrentQuarterInstant", "999")]
        assert parse_xbrl_csv(_xbrl_df(rows), "E00000", "2021-09-30")["bs"]["total_assets"] == 999.0

    def test_quarter_inventory_parts_are_not_collected(self):
        """棚卸資産の集約も同じ判定を通る（#852 では2箇所に同じ穴があった）。"""
        elem = next(iter(collector_financials._INVENTORY_SUB_ELEMS))
        parts, prio = {}, {}
        collector_financials._collect_inventory_row(elem, "CurrentQuarterDuration", "5", parts, prio)
        collector_financials._collect_inventory_row(elem, "CurrentQuarterInstant", "7", parts, prio)
        assert parts == {elem: 7.0}

    @pytest.mark.parametrize("ctx, outside", [
        ("CurrentYTDDuration", False),                          # 旧様式 H1 の累計
        ("CurrentYTDDuration_NonConsolidatedMember", False),
        ("CurrentQuarterDuration", True),                       # 旧様式の直近3か月
        ("CurrentQuarterDuration_NonConsolidatedMember", True),
        ("CurrentQuarterConsolidatedDuration", True),           # 旧形式の3か月
        ("CurrentQuarterInstant", False),                       # 半期末の残高
        ("CurrentYearDuration", False),                         # 年度
        ("CurrentYearInstant", False),
        ("InterimDuration", False),                             # 新式半期（#647）
        ("Prior1InterimDuration", True),
        ("Prior1YTDDuration", True),
        ("Prior1YearDuration", True),
        ("Prior1YearInstant", True),
    ])
    def test_outside_current_period(self, ctx, outside):
        assert collector_financials._outside_current_period(ctx) is outside

    def test_period_rule_lives_in_one_place(self):
        """期間の判定の式は `_outside_current_period` だけに置く（呼び出し側へ書き写さない）。"""
        import inspect
        for fn in (collector_financials._apply_row, collector_financials._collect_inventory_row):
            src = inspect.getsource(fn)
            assert "_outside_current_period(ctx)" in src, fn.__name__
            assert '"Prior" in ctx' not in src and '"Quarter" in ctx' not in src, (
                f"{fn.__name__} が期間の判定を書き写している"
            )


# ── 会計基準（DEI `AccountingStandardsDEI`・#859）──────────────────────────────
# 検体は 2026-10-09 に EDINET から取得した実際の書類の DEI 行。表記は年度・半期・旧四半期で同じだった。

_DEI_JGAAP_S100YHJP = [  # E00317 有価証券報告書
    ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "Japan GAAP"),
    ("jpdei_cor:CurrentPeriodEndDateDEI", "FilingDateInstant", "2026-03-31"),
    ("jpdei_cor:TypeOfCurrentPeriodDEI", "FilingDateInstant", "FY"),
]
_DEI_IFRS_S100Y8NY = [   # トヨタ 有価証券報告書
    ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "IFRS"),
    ("jpdei_cor:CurrentPeriodEndDateDEI", "FilingDateInstant", "2026-03-31"),
    ("jpdei_cor:TypeOfCurrentPeriodDEI", "FilingDateInstant", "FY"),
]
_DEI_USGAAP_S100XTLJ = [  # キヤノン 有価証券報告書
    ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "US GAAP"),
    ("jpdei_cor:CurrentPeriodEndDateDEI", "FilingDateInstant", "2025-12-31"),
    ("jpdei_cor:TypeOfCurrentPeriodDEI", "FilingDateInstant", "FY"),
]


class TestAccountingStandard:
    @pytest.mark.parametrize("rows, expected", [
        (_DEI_JGAAP_S100YHJP, "JGAAP"),
        (_DEI_IFRS_S100Y8NY, "IFRS"),
        (_DEI_USGAAP_S100XTLJ, "US-GAAP"),
    ], ids=["E00317-JGAAP", "E02144-IFRS", "E02274-USGAAP"])
    def test_real_dei_maps_to_column_values(self, rows, expected):
        assert collector_financials.accounting_standard_of(_xbrl_df(rows), "S100") == expected

    def test_dei_also_keeps_the_period_meta(self):
        """会計基準を足しても、半期収集と取り直しが読む期間の要素は同じ1パスで取れる。"""
        dei = collector_financials._extract_dei(_xbrl_df(_DEI_USGAAP_S100XTLJ))
        assert dei["CurrentPeriodEndDateDEI"] == "2025-12-31"
        assert dei["TypeOfCurrentPeriodDEI"] == "FY"
        assert dei["AccountingStandardsDEI"] == "US GAAP"

    @pytest.mark.parametrize("rows", [
        [("jpdei_cor:CurrentPeriodEndDateDEI", "FilingDateInstant", "2026-03-31")],   # 要素が無い
        [("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "－")],            # EDINET の空欄
    ], ids=["missing", "blank"])
    def test_missing_or_blank_is_none_without_warning(self, rows, caplog):
        with caplog.at_level("WARNING", logger="collector"):
            assert collector_financials.accounting_standard_of(_xbrl_df(rows), "S100") is None
        assert not caplog.records

    def test_unknown_notation_is_none_with_warning(self, caplog):
        """推測で丸めない。現れたら実物で表記を確かめて写し表へ足す。"""
        rows = [("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "Unknown GAAP")]
        with caplog.at_level("WARNING", logger="collector"):
            assert collector_financials.accounting_standard_of(_xbrl_df(rows), "S100X") is None
        assert "Unknown GAAP" in caplog.text and "S100X" in caplog.text

    @pytest.mark.parametrize("df", [None, pd.DataFrame()], ids=["none", "empty"])
    def test_no_document_is_none(self, df):
        assert collector_financials.accounting_standard_of(df) is None

    def test_interim_collection_shares_the_extractor(self):
        """DEI の抽出を写して二重に持たない（年度・半期・取り直しが同じ関数を使う）。"""
        import collector_interim
        assert collector_interim._extract_dei is collector_financials._extract_dei


# ── 連結を作る会社の書類では単体の値を採らない（#896）─────────────────────────────
# 検体は 2026-10-10 に EDINET から取得した実際の書類の行を写した（要素ID・コンテキストID・値）。
# 推測で書くと、実際の書類のタグ名・コンテキスト名・DEI の表記を読めないことを検出できない。

# E02144 トヨタ 2019年度（S100G1ZO・US-GAAP）: 連結は要約（…USGAAPSummaryOfBusinessResults）だけで、
# 明細は単体（NonConsolidatedMember）しか無い。営業利益率が「単体の営業利益 ÷ 連結の売上高」になっていた
_TOYOTA_USGAAP_S100G1ZO = [
    ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "US GAAP"),
    ("jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI", "FilingDateInstant", "true"),
    ("jpdei_cor:CurrentPeriodEndDateDEI", "FilingDateInstant", "2019-03-31"),
    ("jpcrp_cor:RevenuesUSGAAPSummaryOfBusinessResults", "CurrentYearDuration", "30225681000000"),
    ("jppfs_cor:NetSales", "CurrentYearDuration_NonConsolidatedMember", "12634439000000"),
    ("jppfs_cor:CostOfSales", "CurrentYearDuration_NonConsolidatedMember", "9991345000000"),
    ("jppfs_cor:GrossProfit", "CurrentYearDuration_NonConsolidatedMember", "2643093000000"),
    ("jppfs_cor:SellingGeneralAndAdministrativeExpenses", "CurrentYearDuration_NonConsolidatedMember", "1316956000000"),
    ("jppfs_cor:OperatingIncome", "CurrentYearDuration_NonConsolidatedMember", "1326137000000"),
    ("jppfs_cor:OrdinaryIncome", "CurrentYearDuration_NonConsolidatedMember", "2323121000000"),
    ("jpcrp_cor:NetIncomeLossAttributableToOwnersOfParentUSGAAPSummaryOfBusinessResults", "CurrentYearDuration", "1882873000000"),
    ("jppfs_cor:ProfitLoss", "CurrentYearDuration_NonConsolidatedMember", "1896824000000"),
    ("jpcrp_cor:BasicEarningsLossPerShareUSGAAPSummaryOfBusinessResults", "CurrentYearDuration", "650.55"),
    ("jpcrp_cor:BasicEarningsLossPerShareSummaryOfBusinessResults", "CurrentYearDuration_NonConsolidatedMember", "657.10"),
    ("jpcrp_cor:TotalAssetsUSGAAPSummaryOfBusinessResults", "CurrentYearInstant", "51936949000000"),
    ("jppfs_cor:Assets", "CurrentYearInstant_NonConsolidatedMember", "17716993000000"),
    ("jppfs_cor:Liabilities", "CurrentYearInstant_NonConsolidatedMember", "5266718000000"),
    ("jppfs_cor:CurrentAssets", "CurrentYearInstant_NonConsolidatedMember", "7078259000000"),
    ("jpcrp_cor:EquityIncludingPortionAttributableToNonControllingInterestUSGAAPSummaryOfBusinessResults", "CurrentYearInstant", "20565210000000"),
    ("jppfs_cor:NetAssets", "CurrentYearInstant_NonConsolidatedMember", "12450274000000"),
    ("jpcrp_cor:EquityAttributableToOwnersOfParentPerShareUSGAAPSummaryOfBusinessResults", "CurrentYearInstant", "6830.92"),
    ("jpcrp_cor:NetAssetsPerShareSummaryOfBusinessResults", "CurrentYearInstant_NonConsolidatedMember", "4225.55"),
    ("jpcrp_cor:CashFlowsFromUsedInOperatingActivitiesUSGAAPSummaryOfBusinessResults", "CurrentYearDuration", "3766597000000"),
    ("jpcrp_cor:DividendPaidPerShareSummaryOfBusinessResults", "CurrentYearDuration_NonConsolidatedMember", "220"),
    ("jpcrp_cor:NumberOfEmployees", "CurrentYearInstant", "370870"),
    ("jpcrp_cor:NumberOfEmployees", "CurrentYearInstant_NonConsolidatedMember", "74515"),
    ("jpcrp_cor:NumberOfIssuedSharesAsOfFiscalYearEndIssuedSharesTotalNumberOfSharesEtc", "FilingDateInstant", "3310097492"),
    ("jppfs_cor:MerchandiseAndFinishedGoods", "CurrentYearInstant_NonConsolidatedMember", "187526000000"),
    ("jppfs_cor:WorkInProcess", "CurrentYearInstant_NonConsolidatedMember", "86559000000"),
    ("jppfs_cor:RawMaterialsAndSupplies", "CurrentYearInstant_NonConsolidatedMember", "155428000000"),
]
# E02144 トヨタ 2026年度（S100Y8NY・IFRS）: 販管費・EPS・BPS の連結は未登録のタグにだけあり、単体の値が
# 採られていた。BPS の要素名は EquityToAssetRatio…だが EDINET のラベルは「１株当たり親会社所有者帰属持分」
_TOYOTA_IFRS_S100Y8NY = [
    ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "IFRS"),
    ("jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI", "FilingDateInstant", "true"),
    ("jpdei_cor:CurrentPeriodEndDateDEI", "FilingDateInstant", "2026-03-31"),
    ("jpcrp030000-asr_E02144-000:OperatingRevenuesIFRSKeyFinancialData", "CurrentYearDuration", "50684952000000"),
    ("jppfs_cor:NetSales", "CurrentYearDuration_NonConsolidatedMember", "18259979000000"),
    ("jpigp_cor:CostOfSalesIFRS", "CurrentYearDuration", "39141418000000"),
    ("jppfs_cor:CostOfSales", "CurrentYearDuration_NonConsolidatedMember", "14279645000000"),
    ("jppfs_cor:GrossProfit", "CurrentYearDuration_NonConsolidatedMember", "3980334000000"),
    ("jpigp_cor:SellingGeneralAndAdministrativeExpensesIFRS", "CurrentYearDuration", "4697524000000"),
    ("jppfs_cor:SellingGeneralAndAdministrativeExpenses", "CurrentYearDuration_NonConsolidatedMember", "2174945000000"),
    ("jpigp_cor:OperatingProfitLossIFRS", "CurrentYearDuration", "3766216000000"),
    ("jppfs_cor:OperatingIncome", "CurrentYearDuration_NonConsolidatedMember", "1805389000000"),
    ("jppfs_cor:OrdinaryIncome", "CurrentYearDuration_NonConsolidatedMember", "4197319000000"),
    ("jpcrp_cor:BasicEarningsLossPerShareIFRSSummaryOfBusinessResults", "CurrentYearDuration", "295.25"),
    ("jpigp_cor:BasicAndDilutedEarningsLossPerShareIFRS", "CurrentYearDuration", "295.25"),
    ("jpcrp_cor:BasicEarningsLossPerShareSummaryOfBusinessResults", "CurrentYearDuration_NonConsolidatedMember", "260.28"),
    ("jpcrp_cor:EquityToAssetRatioIFRSSummaryOfBusinessResults", "CurrentYearInstant", "3062.82"),
    ("jpcrp_cor:RatioOfOwnersEquityToGrossAssetsIFRSSummaryOfBusinessResults", "CurrentYearInstant", "0.378"),
    ("jpcrp_cor:NetAssetsPerShareSummaryOfBusinessResults", "CurrentYearInstant_NonConsolidatedMember", "1815.72"),
    ("jpigp_cor:LiabilitiesIFRS", "CurrentYearInstant", "64502263000000"),
    ("jppfs_cor:Liabilities", "CurrentYearInstant_NonConsolidatedMember", "7991401000000"),
    ("jppfs_cor:CurrentLiabilities", "CurrentYearInstant_NonConsolidatedMember", "6185881000000"),
    ("jpcrp_cor:DividendPaidPerShareSummaryOfBusinessResults", "CurrentYearDuration_NonConsolidatedMember", "95"),
]
# E01033 ヤスハラケミカル 2025年度（S100W071・連結を作らない）: 全ての値を NonConsolidatedMember で載せる。
# context だけでは連結を作る会社と区別できない＝判定は DEI の連結決算の有無（書類単位）
_E01033_SINGLE_S100W071 = [
    ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "Japan GAAP"),
    ("jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI", "FilingDateInstant", "false"),
    ("jpdei_cor:CurrentPeriodEndDateDEI", "FilingDateInstant", "2025-03-31"),
    ("jppfs_cor:NetSales", "CurrentYearDuration_NonConsolidatedMember", "14661000000"),
    ("jppfs_cor:GrossProfit", "CurrentYearDuration_NonConsolidatedMember", "3837000000"),
    ("jppfs_cor:SellingGeneralAndAdministrativeExpenses", "CurrentYearDuration_NonConsolidatedMember", "2017000000"),
    ("jppfs_cor:OperatingIncome", "CurrentYearDuration_NonConsolidatedMember", "1820000000"),
    ("jppfs_cor:OrdinaryIncome", "CurrentYearDuration_NonConsolidatedMember", "1882000000"),
    ("jppfs_cor:ProfitLoss", "CurrentYearDuration_NonConsolidatedMember", "1376000000"),
    ("jpcrp_cor:BasicEarningsLossPerShareSummaryOfBusinessResults", "CurrentYearDuration_NonConsolidatedMember", "150.79"),
    ("jppfs_cor:Assets", "CurrentYearInstant_NonConsolidatedMember", "27468000000"),
    ("jppfs_cor:Liabilities", "CurrentYearInstant_NonConsolidatedMember", "6400000000"),
    ("jppfs_cor:NetAssets", "CurrentYearInstant_NonConsolidatedMember", "21067000000"),
    ("jpcrp_cor:NetAssetsPerShareSummaryOfBusinessResults", "CurrentYearInstant_NonConsolidatedMember", "2321.33"),
    ("jppfs_cor:NetCashProvidedByUsedInOperatingActivities", "CurrentYearDuration_NonConsolidatedMember", "3057000000"),
    ("jpcrp_cor:DividendPaidPerShareSummaryOfBusinessResults", "CurrentYearDuration_NonConsolidatedMember", "12.00"),
    ("jpcrp_cor:NumberOfEmployees", "CurrentYearInstant_NonConsolidatedMember", "231"),
    ("jppfs_cor:WorkInProcess", "CurrentYearInstant_NonConsolidatedMember", "2159000000"),
    ("jppfs_cor:RawMaterialsAndSupplies", "CurrentYearInstant_NonConsolidatedMember", "5883000000"),
]
# E02144 トヨタ 半期報告書（S100WYZE・2025-09-30）: 新しい様式の半期報告書は単体の値を持たない。
# 販管費・EPS の連結は #896 で登録したタグにある
_TOYOTA_H1_S100WYZE = [
    ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "IFRS"),
    ("jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI", "FilingDateInstant", "true"),
    ("jpdei_cor:TypeOfCurrentPeriodDEI", "FilingDateInstant", "HY"),
    ("jpdei_cor:CurrentPeriodEndDateDEI", "FilingDateInstant", "2025-09-30"),
    ("jpcrp040300-ssr_E02144-000:OperatingRevenuesIFRSKeyFinancialData", "InterimDuration", "24630753000000"),
    ("jpigp_cor:SellingGeneralAndAdministrativeExpensesIFRS", "InterimDuration", "2158959000000"),
    ("jpigp_cor:OperatingProfitLossIFRS", "InterimDuration", "2005692000000"),
    ("jpcrp_cor:BasicEarningsLossPerShareIFRSSummaryOfBusinessResults", "InterimDuration", "136.07"),
    ("jpigp_cor:BasicAndDilutedEarningsLossPerShareIFRS", "InterimDuration", "136.07"),
]

# ── 売上債権（#904）: 検体は 2026-10-11 に EDINET から取得した実際の書類の行を写した ─────────
_DEI_JGAAP_CONSOLIDATED_2025_03 = [
    ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "Japan GAAP"),
    ("jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI", "FilingDateInstant", "true"),
    ("jpdei_cor:CurrentPeriodEndDateDEI", "FilingDateInstant", "2025-03-31"),
]
# 極東貿易 2025年3月期（S100W0AA）: 連結 BS は「受取手形、売掛金及び契約資産」。注記は文章だけで内訳のタグが無い。
# 未登録だった間は単体の売掛金（10,738百万円）が入り、#896 の後は空欄になっていた
_E8093_S100W0AA = _DEI_JGAAP_CONSOLIDATED_2025_03 + [
    ("jppfs_cor:NotesAndAccountsReceivableTradeAndContractAssets", "Prior1YearInstant", "16025000000"),
    ("jppfs_cor:NotesAndAccountsReceivableTradeAndContractAssets", "CurrentYearInstant", "20891000000"),
    ("jppfs_cor:AccountsReceivableTrade", "Prior1YearInstant_NonConsolidatedMember", "9783000000"),
    ("jppfs_cor:AccountsReceivableTrade", "CurrentYearInstant_NonConsolidatedMember", "10738000000"),
]
# E02769 2025年3月期（S100W4DK）: BS の合算の行（CSV 496行目）のあとに、注記の内訳（売掛金・契約資産。
# 891・893行目）が同じタグ・同じ文脈で並ぶ。契約資産が売掛金より大きい
_E02769_S100W4DK = _DEI_JGAAP_CONSOLIDATED_2025_03 + [
    ("jppfs_cor:NotesAndAccountsReceivableTradeAndContractAssets", "CurrentYearInstant", "33414000000"),
    ("jppfs_cor:AccountsReceivableTrade", "CurrentYearInstant", "14778000000"),
    ("jppfs_cor:ContractAssets", "CurrentYearInstant", "17940000000"),
    ("jppfs_cor:AccountsReceivableTrade", "CurrentYearInstant_NonConsolidatedMember", "4931000000"),
]
# E04191 2025年3月期（S100W5BJ）: BS の「受取手形及び売掛金」と注記の「売掛金」（登録済みのタグどうし）
_E04191_S100W5BJ = _DEI_JGAAP_CONSOLIDATED_2025_03 + [
    ("jppfs_cor:NotesAndAccountsReceivableTrade", "CurrentYearInstant", "37079000000"),
    ("jppfs_cor:AccountsReceivableTrade", "CurrentYearInstant", "36726000000"),
    ("jppfs_cor:AccountsReceivableTrade", "CurrentYearInstant_NonConsolidatedMember", "976000000"),
]
# E30466 2025年3月期（S100W9FR）: BS は「売掛金及び契約資産」。注記に売掛金・契約資産の内訳
_E30466_S100W9FR = _DEI_JGAAP_CONSOLIDATED_2025_03 + [
    ("jppfs_cor:AccountsReceivableTradeAndContractAssets", "CurrentYearInstant", "382131000"),
    ("jppfs_cor:AccountsReceivableTrade", "CurrentYearInstant", "363851000"),
    ("jppfs_cor:ContractAssets", "CurrentYearInstant", "18279000"),
    ("jppfs_cor:AccountsReceivableTradeAndContractAssets", "CurrentYearInstant_NonConsolidatedMember", "286511000"),
]
# E05332 2025年3月期（S100W5KF）: BS が「売掛金」と「契約資産」を別の行で載せる（注記に内訳のタグは無い）
_E05332_S100W5KF = _DEI_JGAAP_CONSOLIDATED_2025_03 + [
    ("jppfs_cor:AccountsReceivableTrade", "CurrentYearInstant", "5829956000"),
    ("jppfs_cor:ContractAssets", "CurrentYearInstant", "2030603000"),
    ("jppfs_cor:AccountsReceivableTrade", "CurrentYearInstant_NonConsolidatedMember", "5080999000"),
    ("jppfs_cor:ContractAssets", "CurrentYearInstant_NonConsolidatedMember", "1344147000"),
]

# ── 有利子負債の構成要素と IFRS の借入金（#925）: 検体は 2026-10-11 に EDINET から取得した実際の書類の行を写した ──
_DEI_JGAAP_CONSOLIDATED_2026_03 = [
    ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "Japan GAAP"),
    ("jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI", "FilingDateInstant", "true"),
    ("jpdei_cor:CurrentPeriodEndDateDEI", "FilingDateInstant", "2026-03-31"),
]
_DEI_IFRS_2026_03 = [
    ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "IFRS"),
    ("jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI", "FilingDateInstant", "true"),
    ("jpdei_cor:CurrentPeriodEndDateDEI", "FilingDateInstant", "2026-03-31"),
]
# 住友不動産 2026年3月期（S100YI5D）: 連結 BS に新しい3タグ（1年内返済予定の長期借入金・CP・1年内償還予定の社債）が
# 全部載る。ノンリコースの行は独自拡張（登録しない）。同じタグが単体の文脈にも並ぶ
_E03907_S100YI5D = _DEI_JGAAP_CONSOLIDATED_2026_03 + [
    ("jppfs_cor:ShortTermLoansPayable", "Prior1YearInstant", "27615000000"),
    ("jppfs_cor:ShortTermLoansPayable", "CurrentYearInstant", "22767000000"),
    ("jppfs_cor:CurrentPortionOfLongTermLoansPayable", "Prior1YearInstant", "253855000000"),
    ("jppfs_cor:CurrentPortionOfLongTermLoansPayable", "CurrentYearInstant", "313062000000"),
    ("jpcrp030000-asr_E03907-000:CurrentPortionOfLongTermNonRecourseLoansPayableCL", "CurrentYearInstant", "34819000000"),
    ("jppfs_cor:CommercialPapersLiabilities", "CurrentYearInstant", "236000000000"),
    ("jppfs_cor:CurrentPortionOfBonds", "CurrentYearInstant", "20000000000"),
    ("jpcrp030000-asr_E03907-000:CurrentPortionOfNonRecourseBondsCL", "CurrentYearInstant", "6000000000"),
    ("jppfs_cor:BondsPayable", "CurrentYearInstant", "210000000000"),
    ("jppfs_cor:LongTermLoansPayable", "CurrentYearInstant", "2998320000000"),
    ("jpcrp030000-asr_E03907-000:LongTermNonRecourseLoansPayableNCL", "CurrentYearInstant", "118852000000"),
    ("jppfs_cor:ShortTermLoansPayable", "CurrentYearInstant_NonConsolidatedMember", "22500000000"),
    ("jppfs_cor:CurrentPortionOfLongTermLoansPayable", "CurrentYearInstant_NonConsolidatedMember", "312872000000"),
    ("jppfs_cor:CommercialPapersLiabilities", "CurrentYearInstant_NonConsolidatedMember", "236000000000"),
    ("jppfs_cor:CurrentPortionOfBonds", "CurrentYearInstant_NonConsolidatedMember", "20000000000"),
    ("jppfs_cor:BondsPayable", "CurrentYearInstant_NonConsolidatedMember", "210000000000"),
    ("jppfs_cor:LongTermLoansPayable", "CurrentYearInstant_NonConsolidatedMember", "2959650000000"),
]
# JR東日本 2026年3月期（S100YC7N）: 1年内返済予定の長期借入金は単体の文脈にしか無い（連結 BS に行が無い）
_E04147_S100YC7N = _DEI_JGAAP_CONSOLIDATED_2026_03 + [
    ("jppfs_cor:ShortTermLoansPayable", "CurrentYearInstant", "184873000000"),
    ("jppfs_cor:CurrentPortionOfBonds", "CurrentYearInstant", "89999000000"),
    ("jppfs_cor:BondsPayable", "CurrentYearInstant", "3289601000000"),
    ("jppfs_cor:LongTermLoansPayable", "CurrentYearInstant", "1295607000000"),
    ("jppfs_cor:CurrentPortionOfBonds", "CurrentYearInstant_NonConsolidatedMember", "89999000000"),
    ("jppfs_cor:CurrentPortionOfLongTermLoansPayable", "CurrentYearInstant_NonConsolidatedMember", "184250000000"),
    ("jppfs_cor:BondsPayable", "CurrentYearInstant_NonConsolidatedMember", "3289601000000"),
    ("jppfs_cor:LongTermLoansPayable", "CurrentYearInstant_NonConsolidatedMember", "1295600000000"),
]
# 三菱商事 2026年3月期（S100YB25・IFRS）: 連結 BS は「社債及び借入金」の流動・非流動。日本基準のタグは単体だけ
# （未登録だった間は単体の長期借入金 2,751,255百万円が bs_long_term_debt に入っていた）
_MITSUBISHI_CORP_S100YB25 = _DEI_IFRS_2026_03 + [
    ("jpigp_cor:BondsAndBorrowingsCLIFRS", "Prior1YearInstant", "1338274000000"),
    ("jpigp_cor:BondsAndBorrowingsCLIFRS", "CurrentYearInstant", "1610898000000"),
    ("jpigp_cor:BondsAndBorrowingsNCLIFRS", "CurrentYearInstant", "4136045000000"),
    ("jppfs_cor:ShortTermLoansPayable", "CurrentYearInstant_NonConsolidatedMember", "489122000000"),
    ("jppfs_cor:CurrentPortionOfBonds", "Prior1YearInstant_NonConsolidatedMember", "－"),
    ("jppfs_cor:CurrentPortionOfBonds", "CurrentYearInstant_NonConsolidatedMember", "79914000000"),
    ("jppfs_cor:LongTermLoansPayable", "CurrentYearInstant_NonConsolidatedMember", "2751255000000"),
    ("jppfs_cor:BondsPayable", "CurrentYearInstant_NonConsolidatedMember", "1066940000000"),
]
# トヨタ 2026年3月期（S100Y8NY・IFRS）: 連結 BS は「有利子負債」の流動・非流動
_TOYOTA_DEBT_S100Y8NY = _DEI_IFRS_2026_03 + [
    ("jpigp_cor:InterestBearingLiabilitiesCLIFRS", "CurrentYearInstant", "17581104000000"),
    ("jpigp_cor:InterestBearingLiabilitiesNCLIFRS", "CurrentYearInstant", "25624365000000"),
    ("jppfs_cor:CurrentPortionOfLongTermLoansPayable", "CurrentYearInstant_NonConsolidatedMember", "193500000000"),
    ("jppfs_cor:CurrentPortionOfBonds", "CurrentYearInstant_NonConsolidatedMember", "119940000000"),
    ("jppfs_cor:BondsPayable", "CurrentYearInstant_NonConsolidatedMember", "979520000000"),
    ("jppfs_cor:LongTermLoansPayable", "CurrentYearInstant_NonConsolidatedMember", "153857000000"),
]
# 日立 2026年3月期（S100YGBO・IFRS）: 「借入金（流動）」「長期債務（非流動）」と、独自拡張の「1年内償還の長期債務」
_E01737_S100YGBO = _DEI_IFRS_2026_03 + [
    ("jpigp_cor:BorrowingsCLIFRS", "CurrentYearInstant", "43407000000"),
    ("jpcrp030000-asr_E01737-000:CurrentPortionOfLongTermDebtCLIFRS", "CurrentYearInstant", "425877000000"),
    ("jpigp_cor:LongTermDebtNCLIFRS", "CurrentYearInstant", "539753000000"),
    ("jppfs_cor:ShortTermLoansPayable", "CurrentYearInstant_NonConsolidatedMember", "330007000000"),
    ("jppfs_cor:CurrentPortionOfBonds", "CurrentYearInstant_NonConsolidatedMember", "20000000000"),
    ("jppfs_cor:CurrentPortionOfLongTermLoansPayable", "CurrentYearInstant_NonConsolidatedMember", "319844000000"),
    ("jppfs_cor:BondsPayable", "CurrentYearInstant_NonConsolidatedMember", "200000000000"),
    ("jppfs_cor:LongTermLoansPayable", "CurrentYearInstant_NonConsolidatedMember", "84000000000"),
]
# リクルート 2026年3月期（S100YDHL・IFRS）: 連結は「借入金（非流動）」だけ。単体には短期借入金 543,092百万円がある
_RECRUIT_S100YDHL = _DEI_IFRS_2026_03 + [
    ("jpigp_cor:BorrowingsNCLIFRS", "CurrentYearInstant", "645000000"),
    ("jppfs_cor:ShortTermLoansPayable", "CurrentYearInstant_NonConsolidatedMember", "543092000000"),
    ("jppfs_cor:LongTermLoansPayable", "CurrentYearInstant_NonConsolidatedMember", "200000000000"),
]
# トヨタ 2026年3月期（S100Y8NY・IFRS）の BS の小計と合計（#935）。連結は jpigp_cor の名前（非流動負債は
# タクソノミ自体の綴り Labilities）、単体は jppfs_cor の名前。書類の値をそのまま写した
_TOYOTA_SUBTOTALS_S100Y8NY = _DEI_IFRS_2026_03 + [
    ("jpigp_cor:CurrentAssetsIFRS", "CurrentYearInstant", "42824081000000"),
    ("jpigp_cor:NonCurrentAssetsIFRS", "CurrentYearInstant", "62698250000000"),
    ("jpigp_cor:AssetsIFRS", "CurrentYearInstant", "105522331000000"),
    ("jpigp_cor:TotalCurrentLiabilitiesIFRS", "CurrentYearInstant", "33605019000000"),
    ("jpigp_cor:NonCurrentLabilitiesIFRS", "CurrentYearInstant", "30897244000000"),
    ("jpigp_cor:LiabilitiesIFRS", "CurrentYearInstant", "64502263000000"),
    ("jppfs_cor:CurrentAssets", "CurrentYearInstant_NonConsolidatedMember", "16512121000000"),
    ("jppfs_cor:NoncurrentAssets", "CurrentYearInstant_NonConsolidatedMember", "15144204000000"),
    ("jppfs_cor:Assets", "CurrentYearInstant_NonConsolidatedMember", "31656325000000"),
    ("jppfs_cor:CurrentLiabilities", "CurrentYearInstant_NonConsolidatedMember", "6185881000000"),
    ("jppfs_cor:NoncurrentLiabilities", "CurrentYearInstant_NonConsolidatedMember", "1805520000000"),
    ("jppfs_cor:Liabilities", "CurrentYearInstant_NonConsolidatedMember", "7991401000000"),
]


def _without_dei(rows):
    return [r for r in rows if not r[0].startswith("jpdei_cor:")]


def _raw(rows):
    return [{"element": e.split(":")[-1], "context": c, "value": v} for e, c, v in rows]


_ORDERS = pytest.mark.parametrize("order", ["as_filed", "reversed"])


def _parse(rows, order="as_filed", **kw):
    rows = rows if order == "as_filed" else rows[::-1]
    return parse_xbrl_csv(_xbrl_df(rows), "E02144", "", **kw)


class TestNonConsolidatedValuesAreDropped:
    """連結を作る会社の書類では、財務諸表の列に単体の値を採らない（#896）。行の並びに依存しない。"""

    @_ORDERS
    def test_usgaap_keeps_only_the_consolidated_summary(self, order):
        p = _parse(_TOYOTA_USGAAP_S100G1ZO, order)
        assert p["pl"] == {"revenue": 30225681000000.0, "net_income": 1882873000000.0,
                           "eps": 650.55}
        assert p["bs"] == {"total_assets": 51936949000000.0, "total_equity": 20565210000000.0,
                           "bps": 6830.92}
        assert p["cf"] == {"operating_cf": 3766597000000.0}

    @_ORDERS
    def test_ifrs_takes_consolidated_sga_eps_bps_and_no_ordinary_profit(self, order):
        p = _parse(_TOYOTA_IFRS_S100Y8NY, order)
        assert p["pl"]["sga"] == 4697524000000.0           # 連結（登録したタグ）。単体は 2,174,945百万円
        assert p["pl"]["operating_profit"] == 3766216000000.0
        assert p["pl"]["cost_of_sales"] == 39141418000000.0
        assert p["pl"]["eps"] == 295.25                    # 単体は 260.28
        assert p["bs"]["bps"] == 3062.82                   # 単体は 1815.72・比率 0.378 ではない
        assert p["bs"]["total_liabilities"] == 64502263000000.0
        for col in ("ordinary_profit", "gross_profit"):    # IFRS に無い概念・連結の値が無い
            assert col not in p["pl"], col
        assert "current_liabilities" not in p["bs"]

    @_ORDERS
    def test_company_level_values_are_kept(self, order):
        """1株配当（提出会社の欄にしか載らない）・従業員数・発行済株式数は規則の外。"""
        p = _parse(_TOYOTA_USGAAP_S100G1ZO, order)
        assert p["val"] == {"dps": 220.0}
        assert p["nonfin"] == {"employees": 370870.0, "issued_shares": 3310097492.0}
        assert _parse(_TOYOTA_IFRS_S100Y8NY, order)["val"] == {"dps": 95.0}

    def test_inventory_is_not_summed_from_nonconsolidated_parts(self):
        assert "inventory" not in _parse(_TOYOTA_USGAAP_S100G1ZO)["bs"]

    @_ORDERS
    def test_single_only_company_is_read_as_before(self, order):
        """連結を作らない会社（DEI=false）は、NonConsolidatedMember の値を従来どおり全部採る。"""
        p = parse_xbrl_csv(_xbrl_df(_E01033_SINGLE_S100W071 if order == "as_filed"
                                    else _E01033_SINGLE_S100W071[::-1]), "E01033", "")
        assert p["pl"] == {"revenue": 14661000000.0, "gross_profit": 3837000000.0,
                           "sga": 2017000000.0, "operating_profit": 1820000000.0,
                           "ordinary_profit": 1882000000.0, "net_income": 1376000000.0,
                           "eps": 150.79}
        assert p["bs"] == {"total_assets": 27468000000.0, "total_liabilities": 6400000000.0,
                           "total_equity": 21067000000.0, "bps": 2321.33,
                           "inventory": 2159000000.0 + 5883000000.0}
        assert p["cf"] == {"operating_cf": 3057000000.0}
        assert p["val"] == {"dps": 12.0} and p["nonfin"] == {"employees": 231.0}

    def test_document_without_dei_is_read_as_before(self):
        """DEI が読めない書類は従来どおり（単体の値で埋まる）。規則で値をまとめて消さない。"""
        p = _parse(_without_dei(_TOYOTA_USGAAP_S100G1ZO))
        assert p["pl"]["operating_profit"] == 1326137000000.0
        assert p["pl"]["revenue"] == 30225681000000.0      # 連結の優先は従来どおり

    def test_fallback_reads_the_old_way(self):
        """掃除の差分（refetch_financials --clear-nonconsolidated）が比べる旧来の読み方。"""
        p = _parse(_TOYOTA_USGAAP_S100G1ZO, nonconsolidated_fallback=True)
        assert p["pl"]["operating_profit"] == 1326137000000.0
        assert p["bs"]["total_liabilities"] == 5266718000000.0
        assert p["bs"]["inventory"] == 187526000000.0 + 86559000000.0 + 155428000000.0

    @_ORDERS
    def test_interim_report_takes_the_new_consolidated_tags(self, order):
        p = _parse(_TOYOTA_H1_S100WYZE, order)
        assert p["pl"]["sga"] == 2158959000000.0
        assert p["pl"]["eps"] == 136.07
        assert p["pl"]["operating_profit"] == 2005692000000.0

    @pytest.mark.parametrize("rows", [
        _TOYOTA_USGAAP_S100G1ZO, _TOYOTA_IFRS_S100Y8NY, _E01033_SINGLE_S100W071, _TOYOTA_H1_S100WYZE,
        _E8093_S100W0AA, _E02769_S100W4DK, _E04191_S100W5BJ, _E30466_S100W9FR, _E05332_S100W5KF,
        _E03907_S100YI5D, _E04147_S100YC7N, _MITSUBISHI_CORP_S100YB25, _TOYOTA_DEBT_S100Y8NY,
        _E01737_S100YGBO, _RECRUIT_S100YDHL,
    ], ids=["usgaap", "ifrs", "single-only", "h1",
            "recv-combined", "recv-combined-and-note", "recv-notes-and-ar", "recv-ar-and-ca",
            "recv-ar-only",
            "debt-jgaap-all", "debt-jgaap-cpltd-single-only", "debt-ifrs-bonds-and-borrowings",
            "debt-ifrs-interest-bearing", "debt-ifrs-borrowings", "debt-ifrs-noncurrent-only"])
    @_ORDERS
    def test_parse_raw_rows_agrees(self, rows, order):
        rows = rows if order == "as_filed" else rows[::-1]
        csv = parse_xbrl_csv(_xbrl_df(rows), "E02144", "")
        raw = parse_raw_rows(_raw(rows))
        for cat in ("bs", "pl", "cf", "val", "nonfin"):
            assert raw[cat] == csv[cat], cat

    def test_new_consolidated_tags_are_mapped(self):
        assert XBRL_MAP["SellingGeneralAndAdministrativeExpensesIFRS"] == ("pl", "sga")
        assert XBRL_MAP["BasicEarningsLossPerShareIFRSSummaryOfBusinessResults"] == ("pl", "eps")
        assert XBRL_MAP["BasicAndDilutedEarningsLossPerShareIFRS"] == ("pl", "eps")
        assert XBRL_MAP["EquityToAssetRatioIFRSSummaryOfBusinessResults"] == ("bs", "bps")
        assert "RatioOfOwnersEquityToGrossAssetsIFRSSummaryOfBusinessResults" not in XBRL_MAP

    @pytest.mark.parametrize("value, expected", [
        ("true", True), ("false", False), ("TRUE", True), ("", None), ("－", None),
    ])
    def test_prepares_consolidated(self, value, expected):
        dei = {"WhetherConsolidatedFinancialStatementsArePreparedDEI": value}
        assert collector_financials.prepares_consolidated(dei) is expected

    def test_members_other_than_nonconsolidated_are_not_dropped(self):
        """セグメント・株式種類のメンバーは単体ではない（規則は NonConsolidated だけ）。"""
        drops = collector_financials._drops_nonconsolidated
        assert drops("CurrentYearDuration_NonConsolidatedMember", "pl", True)
        assert not drops("CurrentYearDuration_NonConsolidatedMember", "pl", False)
        assert not drops("CurrentYearDuration_NonConsolidatedMember", "val", True)
        assert not drops("CurrentYearInstant_NonConsolidatedMember", "nonfin", True)
        assert not drops(
            "CurrentYearDuration_jpcrp030000-asr_E02144-000AutomotiveReportableSegmentMember",
            "pl", True)
        assert not drops("FilingDateInstant_OrdinaryShareMember", "bs", True)

    def test_rule_lives_in_one_place(self):
        """単体の判定の式は `_drops_nonconsolidated` だけに置く（呼び出し側へ書き写さない）。"""
        import inspect
        for fn in (collector_financials._apply_row, collector_financials._collect_inventory_row):
            assert "_drops_nonconsolidated(" in inspect.getsource(fn), fn.__name__


class TestReceivablesTakeTheBalanceSheetLine:
    """売上債権は BS に載る行を採る。注記の内訳の「売掛金」が同じ文脈で並んでも、行の並びに依存しない（#904）。"""

    @_ORDERS
    @pytest.mark.parametrize("rows, expected", [
        (_E8093_S100W0AA, 20891000000.0),    # 合算の行だけ。単体の 10,738百万円ではない
        (_E02769_S100W4DK, 33414000000.0),   # 注記の売掛金 14,778百万円ではない
        (_E04191_S100W5BJ, 37079000000.0),   # 注記の売掛金 36,726百万円ではない
        (_E30466_S100W9FR, 382131000.0),     # 注記の売掛金 363,851千円ではない
        (_E05332_S100W5KF, 5829956000.0),    # BS の行が売掛金（契約資産は別の行）
    ], ids=["combined", "combined-and-note", "notes-and-ar", "ar-and-ca", "ar-only"])
    def test_balance_sheet_line_wins(self, rows, expected, order):
        assert _parse(rows, order)["bs"]["receivables"] == expected

    def test_combined_tags_are_mapped(self):
        assert XBRL_MAP["NotesAndAccountsReceivableTradeAndContractAssets"] == ("bs", "receivables")
        assert XBRL_MAP["AccountsReceivableTradeAndContractAssets"] == ("bs", "receivables")
        assert "ContractAssets" not in XBRL_MAP   # 契約資産だけの行は売上債権の列へ足さない

    def test_tags_losing_ties_are_registered(self):
        """順位を下げるタグは登録済みの列のタグであること（綴り違いだと黙って効かない）。"""
        for tag in collector_financials._TAGS_LOSING_TIES:
            assert tag in XBRL_MAP, tag

    def test_context_priority_still_comes_first(self):
        """タグの順位は文脈の優先度が同じときだけ効く。連結の売掛金は単体の合算の行に勝つ。"""
        rows = [
            ("jppfs_cor:AccountsReceivableTrade", "CurrentYearInstant", "100"),
            ("jppfs_cor:NotesAndAccountsReceivableTrade", "CurrentYearInstant_NonConsolidatedMember", "200"),
        ]
        for order in ("as_filed", "reversed"):
            assert _parse(rows, order)["bs"]["receivables"] == 100.0


_DEBT_FIELDS = ("short_term_debt", "current_portion_long_term_debt", "long_term_debt",
                "commercial_paper", "bonds_payable", "current_portion_bonds_payable")


class TestInterestBearingDebtComponents:
    """有利子負債の構成要素を連結の値で読む（#925）。単体の値は採らず、行の並びに依存しない。

    日本基準は構成要素ごとの列へ、IFRS は「社債及び借入金」等の流動・非流動を短期・長期借入金の列へ入れる
    （IFRS の行は2列の意味が広い。構成要素の和で二重計上しないよう、社債の列には IFRS のタグを登録しない）。
    """

    @_ORDERS
    @pytest.mark.parametrize("rows, expected", [
        (_E03907_S100YI5D, {"short_term_debt": 22767000000.0,
                            "current_portion_long_term_debt": 313062000000.0,
                            "long_term_debt": 2998320000000.0,
                            "commercial_paper": 236000000000.0,
                            "bonds_payable": 210000000000.0,
                            "current_portion_bonds_payable": 20000000000.0}),
        # 1年内返済予定の長期借入金は単体（184,250百万円）にしか無いので空欄のまま
        (_E04147_S100YC7N, {"short_term_debt": 184873000000.0,
                            "long_term_debt": 1295607000000.0,
                            "bonds_payable": 3289601000000.0,
                            "current_portion_bonds_payable": 89999000000.0}),
        # 単体の短期借入金 489,122百万円・長期借入金 2,751,255百万円・社債 1,066,940百万円ではない
        (_MITSUBISHI_CORP_S100YB25, {"short_term_debt": 1610898000000.0,
                                     "long_term_debt": 4136045000000.0}),
        (_TOYOTA_DEBT_S100Y8NY, {"short_term_debt": 17581104000000.0,
                                 "long_term_debt": 25624365000000.0}),
        # 独自拡張の「1年内償還の長期債務」425,877百万円は登録しない（既知の取りこぼし・ADR-0067）
        (_E01737_S100YGBO, {"short_term_debt": 43407000000.0,
                            "long_term_debt": 539753000000.0}),
        # 単体の短期借入金 543,092百万円を連結の空欄へ入れない
        (_RECRUIT_S100YDHL, {"long_term_debt": 645000000.0}),
    ], ids=["jgaap-all", "jgaap-cpltd-single-only", "ifrs-bonds-and-borrowings",
            "ifrs-interest-bearing", "ifrs-borrowings", "ifrs-noncurrent-only"])
    def test_consolidated_components_are_read(self, rows, expected, order):
        bs = _parse(rows, order)["bs"]
        assert {k: v for k, v in bs.items() if k in _DEBT_FIELDS} == expected

    def test_jgaap_component_tags_are_mapped(self):
        assert XBRL_MAP["CurrentPortionOfLongTermLoansPayable"] == ("bs", "current_portion_long_term_debt")
        assert XBRL_MAP["CommercialPapersLiabilities"] == ("bs", "commercial_paper")
        assert XBRL_MAP["CurrentPortionOfBonds"] == ("bs", "current_portion_bonds_payable")

    @pytest.mark.parametrize("tag", [
        "BondsAndBorrowingsCLIFRS", "InterestBearingLiabilitiesCLIFRS", "BorrowingsCLIFRS",
    ])
    def test_ifrs_current_tags_go_to_short_term_debt(self, tag):
        assert XBRL_MAP[tag] == ("bs", "short_term_debt")

    @pytest.mark.parametrize("tag", [
        "BondsAndBorrowingsNCLIFRS", "InterestBearingLiabilitiesNCLIFRS", "BorrowingsNCLIFRS",
        "LongTermDebtNCLIFRS",
    ])
    def test_ifrs_noncurrent_tags_go_to_long_term_debt(self, tag):
        assert XBRL_MAP[tag] == ("bs", "long_term_debt")

    @pytest.mark.parametrize("tag", [
        "CurrentPortionOfLongTermDebtCLIFRS",            # 日立・ソニー
        "LongTermDebt2NCLIFRS",                          # ソニー
        "FinancingLiabilitiesCLIFRS",                    # ホンダ
        "BondsBorrowingsAndLeaseObligationsCLIFRS",      # 日本製鉄（リース負債を含む）
        "CurrentPortionOfLongTermNonRecourseLoansPayableCL",  # 住友不動産のノンリコース
    ])
    def test_company_specific_extensions_are_not_registered(self, tag):
        """独自拡張のタグは登録しない（#852 と同じ。似た名前が内訳や別の範囲を指しうる）。"""
        assert tag not in XBRL_MAP

    def test_new_columns_are_added_to_existing_databases(self):
        """`create_all` は既存の表に列を足さない。`_NEW_COLS` に無いと、既存の DB で `FinancialRecord` の
        全列 SELECT が落ちる（CI は空の DB から作るので緑のまま）。"""
        for col in ("bs_current_portion_long_term_debt", "bs_commercial_paper",
                    "bs_current_portion_bonds_payable"):
            assert col in database._NEW_COLS, col


# ベイカレント 2024年2月期（S100TI4B・IFRS・連結財務諸表なし）。同じ書類に IFRS（jpigp_cor）と日本基準
# （jppfs_cor）の財務諸表を単体の文脈で両方載せる（#944）。書類の値をそのまま写した
_BAYCURRENT_S100TI4B = [
    ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "IFRS"),
    ("jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI", "FilingDateInstant", "false"),
    ("jpdei_cor:CurrentPeriodEndDateDEI", "FilingDateInstant", "2024-02-29"),
    ("jppfs_cor:CurrentPortionOfLongTermLoansPayable", "CurrentYearInstant_NonConsolidatedMember", "1050000000"),
    ("jppfs_cor:LongTermLoansPayable", "CurrentYearInstant_NonConsolidatedMember", "1313000000"),
    ("jpigp_cor:BorrowingsCLIFRS", "CurrentYearInstant_NonConsolidatedMember", "1050000000"),
    ("jpigp_cor:BorrowingsNCLIFRS", "CurrentYearInstant_NonConsolidatedMember", "1306000000"),
]


class TestIfrsDocumentsReadDebtFromIfrsTagsOnly:
    """IFRS の書類では有利子負債の列に日本基準のタグを割り当てない（#944）。

    連結を作らない IFRS の社は IFRS と日本基準の表を両方載せ、同じ借入が「借入金（流動）」と
    「1年内返済予定の長期借入金」の2列に入って、#926 の6列の和で二重に数えていた。
    """

    @_ORDERS
    def test_only_ifrs_borrowings_are_read(self, order):
        bs = _parse(_BAYCURRENT_S100TI4B, order)["bs"]
        assert {k: v for k, v in bs.items() if k in _DEBT_FIELDS} == {
            "short_term_debt": 1050000000.0,    # 借入金（流動・IFRS）。1年内返済分を含む
            "long_term_debt": 1306000000.0,     # 借入金（非流動・IFRS）。日本基準の 1,313 ではない
        }

    def test_the_legacy_reading_still_sees_the_jgaap_values(self):
        """旧来の読み方（--clear-nonconsolidated の比べる相手）には効かせない。効かせると、二重に
        入った値が「消す列」として検出されず、取り直しで残る。"""
        bs = _parse(_BAYCURRENT_S100TI4B, nonconsolidated_fallback=True)["bs"]
        assert bs["current_portion_long_term_debt"] == 1050000000.0

    def test_the_refetch_clears_the_double_counted_column(self):
        from scripts.refetch_financials import cleared_columns, document_columns

        df = _xbrl_df(_BAYCURRENT_S100TI4B)
        values = document_columns(df, "E32549", "2024-02-29")
        assert "bs_current_portion_long_term_debt" not in values
        assert "bs_current_portion_long_term_debt" in cleared_columns(df, "E32549", "2024-02-29", values)

    def test_jgaap_documents_are_unaffected(self):
        """日本基準の書類は jppfs_cor のタグを今までどおり読む（規則は IFRS の書類だけ）。"""
        rows = [("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "Japan GAAP")] + \
            _BAYCURRENT_S100TI4B[1:]
        bs = _parse(rows)["bs"]
        assert bs["current_portion_long_term_debt"] == 1050000000.0


_SUBTOTAL_FIELDS = ("current_assets", "noncurrent_assets", "total_assets",
                    "current_liabilities", "noncurrent_liabilities", "total_liabilities")


class TestIfrsBalanceSheetSubtotals:
    """IFRS の連結 BS の小計を連結の値で読む（#935・#930）。

    登録していた `CurrentLiabilitiesIFRS` / `NoncurrentAssetsIFRS` / `NoncurrentLiabilitiesIFRS` はどの書類にも無く、
    連結の小計を1つも拾えていなかった（以前は単体の値が入り、トヨタの流動負債 6.19 兆円は単体だった）。
    """

    @_ORDERS
    def test_consolidated_subtotals_are_read(self, order):
        bs = _parse(_TOYOTA_SUBTOTALS_S100Y8NY, order)["bs"]
        assert {k: v for k, v in bs.items() if k in _SUBTOTAL_FIELDS} == {
            "current_assets": 42824081000000.0,
            "noncurrent_assets": 62698250000000.0,       # 単体の 15,144,204百万円ではない
            "total_assets": 105522331000000.0,
            "current_liabilities": 33605019000000.0,     # 単体の 6,185,881百万円ではない
            "noncurrent_liabilities": 30897244000000.0,  # 単体の 1,805,520百万円ではない
            "total_liabilities": 64502263000000.0,
        }

    def test_subtotals_add_up_to_the_totals(self):
        """小計の和が合計に一致する（#930 の「足しても合計にならない」が解消したことの確認）。"""
        bs = _parse(_TOYOTA_SUBTOTALS_S100Y8NY)["bs"]
        assert bs["current_assets"] + bs["noncurrent_assets"] == bs["total_assets"]
        assert bs["current_liabilities"] + bs["noncurrent_liabilities"] == bs["total_liabilities"]

    @pytest.mark.parametrize("tag, col", [
        ("NonCurrentAssetsIFRS", "noncurrent_assets"),
        ("TotalCurrentLiabilitiesIFRS", "current_liabilities"),
        # タクソノミ自体の綴り（Labilities）。Liabilities へ直すと拾えなくなる
        ("NonCurrentLabilitiesIFRS", "noncurrent_liabilities"),
    ])
    def test_ifrs_subtotal_tags_are_mapped(self, tag, col):
        assert XBRL_MAP[tag] == ("bs", col)


# ── calc_derived ─────────────────────────────────────────────────────────────

class TestCalcDerived:
    def _rec(self):
        return {
            "bs": {"total_assets": 5000.0, "total_equity": 2500.0,
                   "current_assets": 1000.0, "investment_securities": 500.0,
                   "total_liabilities": 800.0,
                   "short_term_debt": 100.0, "long_term_debt": 200.0},
            "pl": {"revenue": 1000.0, "operating_profit": 200.0,
                   "ordinary_profit": 250.0, "net_income": 100.0},
            "cf": {"operating_cf": 150.0, "investing_cf": -50.0},
        }

    def test_margins_and_ratios(self):
        d = calc_derived(self._rec())["derived"]
        assert d["op_margin"] == 20.0
        assert d["net_margin"] == 10.0
        assert d["roe"] == 4.0
        assert d["roa"] == 2.0
        assert d["equity_ratio"] == 50.0
        assert d["de_ratio"] == 0.12
        assert d["cf_ratio"] == 15.0

    def test_free_cf_added_to_cf_section(self):
        rec = calc_derived(self._rec())
        assert rec["cf"]["free_cf"] == 100.0  # 営業CF + 投資CF

    def test_nonoperating_income(self):
        rec = calc_derived(self._rec())
        assert rec["pl"]["nonoperating_income"] == 50.0  # 経常 - 営業

    def test_net_cash(self):
        # 流動資産 1000 + 投資有価証券 500×0.7 − 総負債 800 = 550
        assert calc_derived(self._rec())["derived"]["net_cash"] == 550.0

    def test_missing_operating_profit_yields_none_not_zero(self):
        """営業利益が取れない行は営業利益率を 0% にせず、営業利益から作る派生額も作らない（#896）。"""
        rec = self._rec()
        del rec["pl"]["operating_profit"]
        rec["pl"]["depreciation"] = 30.0
        out = calc_derived(rec)
        assert out["derived"]["op_margin"] is None
        assert out["derived"]["net_margin"] == 10.0
        assert "ebitda" not in out["pl"] and "nonoperating_income" not in out["pl"]

    def test_zero_revenue_yields_none(self):
        rec = self._rec()
        rec["pl"]["revenue"] = 0
        d = calc_derived(rec)["derived"]
        assert d["op_margin"] is None
        assert d["net_margin"] is None
        assert d["cf_ratio"] is None

    def test_net_cash_none_without_assets_or_liabilities(self):
        rec = self._rec()
        rec["bs"]["current_assets"] = 0
        rec["bs"]["total_liabilities"] = 0
        assert calc_derived(rec)["derived"]["net_cash"] is None

    @pytest.mark.parametrize("missing", ["current_assets", "total_liabilities"])
    def test_net_cash_none_when_one_side_is_missing(self, missing):
        """片方を 0 とみなすと過大・過小に出る（銀行は流動資産の区分が無い・VIEW と同じ・#915）。"""
        rec = self._rec()
        del rec["bs"][missing]
        assert calc_derived(rec)["derived"]["net_cash"] is None

    def test_de_ratio_zero_without_debt_lines_when_liabilities_are_present(self):
        """借入金の行が無く負債合計がある社は無借金として D/E 0（#915）。"""
        rec = self._rec()
        del rec["bs"]["short_term_debt"], rec["bs"]["long_term_debt"]
        assert calc_derived(rec)["derived"]["de_ratio"] == 0.0

    def test_de_ratio_none_when_no_liability_is_observed(self):
        """構成要素と負債合計がすべて無ければ負債の側を観測していないので D/E を作らない（#915）。"""
        rec = self._rec()
        for col in database.INTEREST_BEARING_DEBT_COLUMNS + ("bs_total_liabilities",):
            rec["bs"].pop(col.removeprefix("bs_"), None)
        assert calc_derived(rec)["derived"]["de_ratio"] is None

    def test_de_ratio_sums_all_interest_bearing_debt_components(self):
        """D/E の分子は VIEW の interest_bearing_debt と同じ6列の和（#926）。純資産 2500。"""
        rec = self._rec()
        rec["bs"].update(current_portion_long_term_debt=50.0, commercial_paper=30.0,
                         current_portion_bonds_payable=20.0, bonds_payable=200.0)
        # 100 + 50 + 30 + 20 + 200 + 200 = 600
        assert calc_derived(rec)["derived"]["de_ratio"] == 0.24

    def test_new_components_alone_count_as_observed(self):
        """負債合計と2列が無くても、新しい構成要素（CP）があれば D/E を作る（VIEW と同じ・#926）。"""
        rec = self._rec()
        for k in ("short_term_debt", "long_term_debt", "total_liabilities"):
            del rec["bs"][k]
        rec["bs"]["commercial_paper"] = 250.0
        assert calc_derived(rec)["derived"]["de_ratio"] == 0.1

    @pytest.mark.parametrize("industry", database.DE_RATIO_EXCLUDED_INDUSTRIES)
    def test_de_ratio_none_for_banks_and_insurers(self, industry):
        """銀行は借入を「借用金」で載せ借入金の列が空欄になる＝0（無借金）に見えるので作らない（VIEW と同じ・#925）。"""
        rec = self._rec()
        rec["industry"] = industry
        assert calc_derived(rec)["derived"]["de_ratio"] is None

    @pytest.mark.parametrize("industry", ["証券、商品先物取引業", "その他金融業", "小売業", "", None])
    def test_de_ratio_kept_for_other_industries(self, industry):
        """証券業・その他金融業は残す（外すかは #927 で測る）。業種が空・無い行も今までどおり。"""
        rec = self._rec()
        rec["industry"] = industry
        assert calc_derived(rec)["derived"]["de_ratio"] == 0.12

    def test_excluded_industries_are_banks_and_insurers(self):
        assert database.DE_RATIO_EXCLUDED_INDUSTRIES == ("銀行業", "保険業")


# ── 列検出・raw 変換・二分探索 ───────────────────────────────────────────────

class TestDetectColumns:
    def test_detects_japanese_columns(self):
        df = pd.DataFrame(columns=["要素ID", "項目名", "コンテキストID", "ユニットID", "値"])
        cm = _detect_xbrl_columns(df)
        assert cm["element"] == "要素ID"
        assert cm["context"] == "コンテキストID"
        assert cm["value"] == "値"

    def test_detects_english_element_context(self):
        df = pd.DataFrame(columns=["element", "context", "値"])
        cm = _detect_xbrl_columns(df)
        assert cm["element"] == "element"
        assert cm["context"] == "context"
        assert cm["value"] == "値"


class TestDfToRawRows:
    def test_converts_and_strips_namespace(self):
        df = pd.DataFrame({
            "要素ID": ["jppfs_cor:NetSales"],
            "コンテキストID": ["CurrentYearConsolidatedDuration"],
            "値": ["1000"],
        })
        assert df_to_raw_rows(df) == [
            {"element": "NetSales", "context": "CurrentYearConsolidatedDuration", "value": "1000"}
        ]

    def test_missing_columns_returns_empty(self):
        assert df_to_raw_rows(pd.DataFrame({"foo": [1]})) == []


# ── ネットワーク系（httpx MockTransport でレスポンスを擬似） ──────────────────

class TestFetchDocList:
    def test_filters_securities_reports(self):
        payload = {"results": [
            {"ordinanceCode": "010", "formCode": "030000", "secCode": "1301", "edinetCode": "E00001"},
            {"ordinanceCode": "010", "formCode": "030000", "secCode": None, "edinetCode": "E00002"},   # secCode 無し→除外
            {"ordinanceCode": "010", "formCode": "043000", "secCode": "1305", "edinetCode": "E00003"},  # 別 formCode→除外
            {"ordinanceCode": "999", "formCode": "030000", "secCode": "1306", "edinetCode": "E00004"},  # 別 ordinance→除外
        ]}
        client = _client(_const(httpx.Response(200, json=payload)))
        out = asyncio.run(fetch_doc_list(client, date(2023, 6, 30)))
        assert [d["edinetCode"] for d in out] == ["E00001"]

    def test_http_error_raises_instead_of_returning_empty(self):
        """失敗は `[]` にしない（#577）。

        旧実装は `except Exception` で `[]` を返しており、このテスト自身が
        「失敗も空リスト」という**穴のほうをピン留め**していた。EDINET が 2026-08-29 に
        ホストを移設して 301 を返し始めたとき、892/892 の失敗が「提出ゼロの日が892日続いた」
        に化けて `exit=0` で通ったのはこの契約が原因である。
        """
        client = _client(_const(httpx.Response(500)))
        with pytest.raises(EdinetAccessError):
            asyncio.run(fetch_doc_list(client, date(2023, 6, 30)))

    def test_redirect_is_not_silently_empty(self):
        """301/302 を黙って空にしない（旧ホストの再発を型で止める）。

        `disclosure.edinet-fsa.go.jp` は 301 を返すようになったが、リダイレクト先は
        API ではなく人間用画面なので `follow_redirects=True` も解ではない。どちらにせよ
        **JSON が取れないことが例外として現れる**ことだけをここで固定する。
        """
        client = _client(_const(httpx.Response(
            301, headers={"location": "https://disclosure2.edinet-fsa.go.jp/api/v2/documents.json"})))
        with pytest.raises(EdinetAccessError):
            asyncio.run(fetch_doc_list(client, date(2023, 6, 30)))

    def test_error_message_redacts_api_key(self):
        """例外文字列にクエリ付き URL が乗るので、キーが素通りしないこと（#577）。"""
        key = "s3cret-edinet-subscription-key"
        os.environ["EDINET_API_KEY"] = key
        try:
            client = _client(_const(httpx.Response(
                401, request=httpx.Request(
                    "GET", f"https://api.edinet-fsa.go.jp/api/v2/documents.json?Subscription-Key={key}"))))
            with pytest.raises(EdinetAccessError) as ei:
                asyncio.run(fetch_doc_list(client, date(2023, 6, 30)))
            assert key not in str(ei.value)
        finally:
            os.environ.pop("EDINET_API_KEY", None)


class TestScanAbortsOnConsecutiveFailures:
    """`collect_doc_ids_for_period` は単発失敗を許し、連続失敗で打ち切る（#577）。"""

    def _run(self, handler, days: int):
        client = _client(handler)
        return asyncio.run(collect_doc_ids_for_period(
            client, date(2023, 6, 1), date(2023, 6, 1) + timedelta(days=days - 1)))

    def test_isolated_failure_is_tolerated(self, monkeypatch):
        # 差分収集は翌日に同じ日付を再スキャンするので、単発の失敗で全体を止めない。
        monkeypatch.setattr(collector_financials, "RATE_SLEEP", 0)
        ok = {"results": [
            {"ordinanceCode": "010", "formCode": "030000", "secCode": "1301", "edinetCode": "E00001"}]}
        out = self._run(_queue(httpx.Response(500),
                               httpx.Response(200, json=ok),
                               httpx.Response(200, json=ok)), days=3)
        assert [d["edinetCode"] for d in out] == ["E00001", "E00001"]

    def test_consecutive_failures_abort_the_scan(self, monkeypatch):
        monkeypatch.setattr(collector_financials, "RATE_SLEEP", 0)
        # 窓は上限よりずっと長いが、上限に達した時点で送出するので全部は叩かない。
        with pytest.raises(EdinetAccessError) as ei:
            self._run(_const(httpx.Response(500)), days=EDINET_MAX_CONSECUTIVE_FAILURES * 5)
        assert ei.value.consecutive == EDINET_MAX_CONSECUTIVE_FAILURES

    def test_success_resets_the_counter(self, monkeypatch):
        """成功を挟めばカウンタは 0 へ戻る（「通算 N 回」で誤爆させない）。"""
        monkeypatch.setattr(collector_financials, "RATE_SLEEP", 0)
        ok = httpx.Response(200, json={"results": []})
        n = EDINET_MAX_CONSECUTIVE_FAILURES
        # 失敗 N-1 → 成功 → 失敗 N-1。通算は 2N-2 回だが連続は一度も N に達しない。
        seq = [httpx.Response(500)] * (n - 1) + [ok] + [httpx.Response(500)] * (n - 1)
        assert self._run(_queue(*seq), days=len(seq)) == []


class TestRedactSecrets:
    def test_masks_long_secret_values(self):
        os.environ["FAKE_API_KEY"] = "abcdefgh-very-secret"
        try:
            assert "abcdefgh-very-secret" not in redact_secrets("boom: abcdefgh-very-secret")
        finally:
            os.environ.pop("FAKE_API_KEY", None)

    def test_ignores_short_values(self):
        # 短い値を消すと無関係な文字列まで壊れる（`PASS=1` で "1" が全滅する）。
        os.environ["FAKE_PASSWORD"] = "1234"
        try:
            assert redact_secrets("port 1234") == "port 1234"
        finally:
            os.environ.pop("FAKE_PASSWORD", None)

    def test_ignores_non_secret_names(self):
        os.environ["FAKE_PUBLIC_URL"] = "https://example.com/public"
        try:
            assert redact_secrets("https://example.com/public") == "https://example.com/public"
        finally:
            os.environ.pop("FAKE_PUBLIC_URL", None)

    def test_hints_match_batch_common(self):
        """`scripts/batch_common._SECRET_HINTS` の写しが黙って割れないよう CI で照合する。

        機構は別（あちらは**名前**で伏せる／こちらは**値**を消す）だが語彙は同じであるべきで、
        片方にだけ新しい手掛かりが足されると、もう片方が素通りし始める。
        """
        from scripts import batch_common
        assert collector_utils.SECRET_HINTS == batch_common._SECRET_HINTS


class TestEdinetBase:
    def test_points_at_migrated_host(self):
        # 旧ホストは 301 を返す（#577）。戻したら収集が無言で 0 件になる。
        assert collector_utils.EDINET_BASE == "https://api.edinet-fsa.go.jp/api/v2"

    def test_no_hardcoded_edinet_urls_remain(self):
        """URL 直書きが再び散らないこと（`yahoo_ticker` 集約・#555 と同じ作法）。

        ホスト移設で実際に取り残されたのは `edinet_ping.py` の2箇所だった＝**疎通確認**
        だけが旧ホストを見ていると、本体が直っているのに ping が落ちて切り分けが濁る。
        """
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        offenders = []
        for name in os.listdir(root):
            if not name.endswith(".py"):
                continue
            body = open(os.path.join(root, name), encoding="utf-8").read()
            for line in body.splitlines():
                if "edinet-fsa.go.jp" in line and "EDINET_BASE   =" not in line \
                        and "EDINET_CODELIST_URL =" not in line \
                        and not line.lstrip().startswith("#"):
                    offenders.append(f"{name}: {line.strip()}")
        assert not offenders, ("EDINET の URL は collector_utils.EDINET_BASE（書類 API）か "
                               "EDINET_CODELIST_URL（コードリスト・#784）経由にする: " + str(offenders))


class TestFetchXbrlCsv:
    def test_reads_utf8_csv(self):
        csv = "要素ID,コンテキストID,値\njppfs_cor:NetSales,CurrentYearConsolidatedDuration,1000\n"
        client = _client(_const(httpx.Response(200, content=_zip_bytes("XBRL_TO_CSV/x.csv", csv.encode("utf-8")))))
        df = asyncio.run(fetch_xbrl_csv(client, "S100ABCD"))
        assert df is not None
        # 取得した DataFrame は parse_xbrl_csv にそのまま通せる（統合確認）
        assert parse_xbrl_csv(df, "E00001", "2023-03-31")["pl"]["revenue"] == 1000.0

    def test_reads_utf16_tab_csv(self):
        # EDINET は UTF-16 LE + タブ区切りの場合がある（utf-8 読込失敗 → フォールバック）
        csv = "要素ID\tコンテキストID\t値\njppfs_cor:NetSales\tCurrentYearConsolidatedDuration\t1000\n"
        client = _client(_const(httpx.Response(200, content=_zip_bytes("XBRL_TO_CSV/x.csv", csv.encode("utf-16")))))
        df = asyncio.run(fetch_xbrl_csv(client, "S100ABCD"))
        assert df is not None
        assert parse_xbrl_csv(df, "E00001", "2023-03-31")["pl"]["revenue"] == 1000.0

    def test_no_csv_in_zip_returns_none(self):
        client = _client(_const(httpx.Response(200, content=_zip_bytes("readme.txt", b"hello"))))
        assert asyncio.run(fetch_xbrl_csv(client, "S100ABCD")) is None

    def test_bad_zip_returns_none(self):
        client = _client(_const(httpx.Response(200, content=b"this is not a zip")))
        assert asyncio.run(fetch_xbrl_csv(client, "S100ABCD")) is None


class TestXbrlFetchStats:
    """失敗を理由別に数える（#630）。理由を1つに畳むと恒久的失敗と一時的失敗が区別できない。"""

    def test_counts_badzip(self):
        # EDINET は CSV 形式を持たない書類へ HTTP 200 で JSON 本文を返す（実測・#630）。
        body = b'{"metadata":{"status":"404","message":"Not Found"}}'
        client = _client(_const(httpx.Response(200, content=body)))
        with collector_financials.xbrl_fetch_stats() as stats:
            assert asyncio.run(fetch_xbrl_csv(client, "S100T096")) is None
        assert stats["badzip"] == 1
        assert stats["no_csv"] == stats["http"] == stats["other"] == 0

    def test_counts_no_csv(self):
        client = _client(_const(httpx.Response(200, content=_zip_bytes("readme.txt", b"hello"))))
        with collector_financials.xbrl_fetch_stats() as stats:
            assert asyncio.run(fetch_xbrl_csv(client, "S100ABCD")) is None
        assert stats["no_csv"] == 1
        assert stats["badzip"] == 0

    def test_counts_http_error(self):
        client = _client(_const(httpx.Response(503, content=b"upstream down")))
        with collector_financials.xbrl_fetch_stats() as stats:
            assert asyncio.run(fetch_xbrl_csv(client, "S100ABCD")) is None
        assert stats["http"] == 1
        assert stats["badzip"] == stats["no_csv"] == 0

    def test_outside_context_does_not_raise(self):
        # 集計を張っていない経路（通期収集・単社更新）からも従来どおり呼べる。
        client = _client(_const(httpx.Response(200, content=b"not a zip")))
        assert asyncio.run(fetch_xbrl_csv(client, "S100ABCD")) is None

    def test_format_emits_zero_counts(self):
        # 0 のときも出す。出ていないことが読めないと監視にならない。
        line = collector_financials.format_xbrl_fetch_stats({"badzip": 2})
        assert "badzip=2" in line
        for k in ("no_csv", "oversize", "http", "other"):
            assert f"{k}=0" in line


class TestJquantsFetchDate:
    def test_single_page(self):
        payload = {"data": [{"Code": "13010", "Date": "2023-09-01", "C": 2000}]}
        client = _client(_const(httpx.Response(200, json=payload)))
        assert asyncio.run(_jquants_fetch_date(client, "key", "2023-09-01")) == payload["data"]

    def test_400_returns_empty(self):
        client = _client(_const(httpx.Response(400)))
        assert asyncio.run(_jquants_fetch_date(client, "key", "2023-01-01")) == []

    def test_403_raises_access_error_with_reason(self):
        """403 は raise_for_status ではなく JQuantsAccessError で返し、
        ボディから理由を分類して呼び出し側に切り分けさせる（#412・#461・#462）。

        **カバレッジ境界はここに来ない**（境界は 400・#462 実測）。403 は契約失効・
        プラン対象外・URL 不在のいずれかで、どれも日付を変えても直らない。
        """
        from collector_prices import JQuantsAccessError

        cases = [
            ('{"message": "No active subscription found."}', "no_subscription"),
            ('{"message": "This API is not available on your subscription."}', "plan_restricted"),
            ('{"message": "The requested endpoint does not exist."}', "endpoint_missing"),
            ("", "unknown"),
        ]
        for body, expected in cases:
            client = _client(_const(httpx.Response(403, text=body)))
            with pytest.raises(JQuantsAccessError) as ei:
                asyncio.run(_jquants_fetch_date(client, "key", "2024-08-01"))
            assert ei.value.reason == expected
            assert ei.value.no_subscription is (expected == "no_subscription")

    def test_pagination(self, monkeypatch):
        async def _noop(*a, **k):
            pass
        monkeypatch.setattr(collector.asyncio, "sleep", _noop)  # ページ間スリープを無効化
        client = _client(_queue(
            httpx.Response(200, json={"data": [{"Code": "13010"}], "pagination_key": "K2"}),
            httpx.Response(200, json={"data": [{"Code": "99840"}]}),
        ))
        rows = asyncio.run(_jquants_fetch_date(client, "key", "2023-09-01"))
        assert [d["Code"] for d in rows] == ["13010", "99840"]

    def test_429_then_success(self, monkeypatch):
        async def _noop(*a, **k):
            pass
        monkeypatch.setattr(collector.asyncio, "sleep", _noop)  # 90秒待機を無効化
        client = _client(_queue(
            httpx.Response(429),
            httpx.Response(200, json={"data": [{"Code": "13010"}]}),
        ))
        rows = asyncio.run(_jquants_fetch_date(client, "key", "2023-09-01"))
        assert [d["Code"] for d in rows] == ["13010"]


    def test_429_twice_raises_instead_of_looking_like_a_holiday(self, monkeypatch):
        """再試行も 429 なら送出する。空で返すと、呼び手が「非営業日」と読む。待つのは90秒を1回だけ。"""
        waits = []

        async def _record(sec, *a, **k):
            waits.append(sec)
        monkeypatch.setattr(collector.asyncio, "sleep", _record)
        client = _client(_queue(httpx.Response(429), httpx.Response(429)))
        with pytest.raises(JQuantsRateLimited) as ei:
            asyncio.run(_jquants_fetch_date(client, "key", "2023-09-01"))
        assert ei.value.label == "2023-09-01"
        assert waits == [90]

    def test_429_on_a_later_page_does_not_return_the_pages_before_it(self, monkeypatch):
        """途中のページまで取れていても返さない（欠けた日を、揃った日として保存させない）。"""
        async def _noop(*a, **k):
            pass
        monkeypatch.setattr(collector.asyncio, "sleep", _noop)
        client = _client(_queue(
            httpx.Response(200, json={"data": [{"Code": "13010"}], "pagination_key": "K2"}),
            httpx.Response(429), httpx.Response(429),
        ))
        with pytest.raises(JQuantsRateLimited):
            asyncio.run(_jquants_fetch_date(client, "key", "2023-09-01"))

    def test_summary_goes_through_the_same_rules(self, monkeypatch):
        """決算短信サマリーも同じ1本を通る（宛先だけが違う）。"""
        async def _noop(*a, **k):
            pass
        monkeypatch.setattr(collector.asyncio, "sleep", _noop)
        seen = []

        def handler(request):
            seen.append((str(request.url.copy_with(query=None)), dict(request.url.params),
                         request.headers["x-api-key"]))
            return httpx.Response(429)

        with pytest.raises(JQuantsRateLimited):
            asyncio.run(collector_disclosures._jquants_fetch_summary_date(
                _client(handler), "key", "2024-05-08"))
        assert seen == [(collector_utils.JQUANTS_SUMMARY_ENDPOINT, {"date": "2024-05-08"}, "key")] * 2


class TestJquantsFetchCode:
    """銘柄単位の履歴取得（#466）。**日付単位経路しか無かったため**、#466 本文は
    「523営業日の全走査（≒174分）が公式値を取る唯一の経路」と書いていたが、これは
    v1 時点の記述で、v2 は `code=` で1銘柄ぶんを1リクエストで返す（実測 487行）。

    エラー処理は `_jquants_fetch_date` と**同じ規約**であること。揃っていないと、
    片方だけが知っている失敗の形が出たときに握りつぶす。
    """

    def test_sends_code_and_period(self):
        seen = {}

        def handler(request):
            seen.update(dict(request.url.params))
            return httpx.Response(200, json={"data": [{"Date": "2025-01-06", "AdjC": 1.0}]})

        rows = asyncio.run(_jquants_fetch_code(
            _client(handler), "key", "82270", "2024-06-06", "2026-06-06"))
        assert seen["code"] == "82270"
        assert seen["from"] == "2024-06-06" and seen["to"] == "2026-06-06"
        assert len(rows) == 1

    def test_pagination_is_followed(self, monkeypatch):
        async def _noop(*a, **k):
            pass
        monkeypatch.setattr(collector.asyncio, "sleep", _noop)
        client = _client(_queue(
            httpx.Response(200, json={"data": [{"Date": "2025-01-06"}], "pagination_key": "K2"}),
            httpx.Response(200, json={"data": [{"Date": "2025-01-07"}]}),
        ))
        rows = asyncio.run(_jquants_fetch_code(client, "key", "82270", "a", "b"))
        assert [r["Date"] for r in rows] == ["2025-01-06", "2025-01-07"]

    def test_429_then_success(self, monkeypatch):
        async def _noop(*a, **k):
            pass
        monkeypatch.setattr(collector.asyncio, "sleep", _noop)
        client = _client(_queue(
            httpx.Response(429),
            httpx.Response(200, json={"data": [{"Date": "2025-01-06"}]}),
        ))
        rows = asyncio.run(_jquants_fetch_code(client, "key", "82270", "a", "b"))
        assert len(rows) == 1

    def test_429_twice_raises_instead_of_looking_like_no_bars(self, monkeypatch):
        """空で返すと「この社は株価が無い」と読まれ、修復や公式係数の判定へ進んでしまう。"""
        async def _noop(*a, **k):
            pass
        monkeypatch.setattr(collector.asyncio, "sleep", _noop)
        client = _client(_queue(httpx.Response(429), httpx.Response(429)))
        with pytest.raises(JQuantsRateLimited) as ei:
            asyncio.run(_jquants_fetch_code(client, "key", "82270", "a", "b"))
        assert ei.value.label == "82270"

    def test_400_without_coverage_text_is_empty(self):
        """上場前・廃止後などは空で正常終了する（例外にしない）。"""
        rows = asyncio.run(_jquants_fetch_code(
            _client(_const(httpx.Response(400, text="no data"))), "key", "99990", "a", "b"))
        assert rows == []


class TestCliOutputSurvivesCp932:
    """**cp932 コンソールへリダイレクトすると出力済みの内容ごとクラッシュする。**

    2026-08-29 に `--repair-price-breaks` の結果表示が `U+2014 EM DASH` で
    `UnicodeEncodeError` を投げ、**8分ぶんの J-Quants 突合結果が丸ごと捨てられた**
    （cp932 に EM DASH は無い。見た目が同じ `U+2015 HORIZONTAL BAR` は在る）。
    個別の記号を1つずつ直すのは過去に2度繰り返しているので、ここで縛る。
    """

    def test_collector_source_is_cp932_encodable(self):
        src = io.open(
            os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "collector.py"), encoding="utf-8").read()
        try:
            src.encode("cp932")
        except UnicodeEncodeError as e:
            bad = src[e.start:e.end]
            raise AssertionError(
                f"collector.py に cp932 で出せない文字がある: {bad!r} "
                f"(U+{ord(bad[0]):04X})。リダイレクト時に出力ごとクラッシュする"
            ) from None


# ── 業種独特の売上のタグ（#1468）───────────────────────────────────────────────
# 検体は 2026-12-17 に EDINET から取得した実際の書類の行（要素ID・コンテキストID・値）を写した。
_DEI_TRUE = ("jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI", "FilingDateInstant", "true")
_DEI_FALSE = ("jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI", "FilingDateInstant", "false")
# 1944 きんでん（S100YFY8）: 建設業の様式。損益計算書は完成工事高（CNS）で、売上の合計は経営指標等だけ
_KINDEN_S100YFY8 = [
    _DEI_TRUE,
    ("jpcrp_cor:NetSalesSummaryOfBusinessResults", "CurrentYearDuration", "750742000000"),
    ("jppfs_cor:NetSalesOfCompletedConstructionContractsCNS", "CurrentYearDuration", "750742000000"),
]
# 6366 千代田化工建設（S100YEDH）: 経営指標等に連結と単体が並ぶ
_CHIYODA_S100YEDH = [
    _DEI_TRUE,
    ("jpcrp_cor:NetSalesSummaryOfBusinessResults", "CurrentYearDuration", "493942000000"),
    ("jpcrp_cor:NetSalesSummaryOfBusinessResults", "CurrentYearDuration_NonConsolidatedMember", "240476000000"),
]
# 9506 東北電力（S100YEK2）: 電気事業の様式。電気事業営業収益（2,218,410百万円）は部分で、合計は経営指標等の売上高
_TOHOKU_S100YEK2 = [
    _DEI_TRUE,
    ("jpcrp_cor:NetSalesSummaryOfBusinessResults", "CurrentYearDuration", "2372420000000"),
    ("jppfs_cor:ElectricUtilityOperatingRevenueELE", "CurrentYearDuration", "2218410000000"),
    ("jppfs_cor:OperatingRevenueELE", "CurrentYearDuration", "2372420000000"),
]
# 9602 東宝（S100Y5O3）: 営業収入
_TOHO_S100Y5O3 = [
    _DEI_TRUE,
    ("jpcrp_cor:OperatingRevenue2SummaryOfBusinessResults", "CurrentYearDuration", "360663000000"),
    ("jppfs_cor:OperatingRevenue2", "CurrentYearDuration", "360663000000"),
]
# 4301 アミューズ（S100YBX4）: 営業収入。単体の値は連結を作る書類なので採らない
_AMUSE_S100YBX4 = [
    _DEI_TRUE,
    ("jppfs_cor:OperatingRevenue2", "CurrentYearDuration", "69655000000"),
    ("jppfs_cor:OperatingRevenue2", "CurrentYearDuration_NonConsolidatedMember", "44249000000"),
]
# 2433 博報堂DYホールディングス（S100YHXU）: 経営指標等の「収益」。単体の営業収益（58,457百万円）は持株会社の値
_HAKUHODO_S100YHXU = [
    _DEI_TRUE,
    ("jpcrp_cor:RevenueSummaryOfBusinessResults", "CurrentYearDuration", "861003000000"),
    ("jpcrp_cor:OperatingRevenue1SummaryOfBusinessResults", "CurrentYearDuration_NonConsolidatedMember", "58457000000"),
]
# 9204 スカイマーク（S100YJR8）: 連結を作らない。経営指標等の営業収入が単体の文脈だけにある
_SKYMARK_S100YJR8 = [
    _DEI_FALSE,
    ("jpcrp_cor:OperatingRevenuesSummaryOfBusinessResults", "CurrentYearDuration_NonConsolidatedMember", "110441000000"),
]
# 8628 松井証券（S100YFPS）: 連結を作らない証券会社。営業収益が単体の文脈だけにある
_MATSUI_S100YFPS = [
    _DEI_FALSE,
    ("jpcrp_cor:OperatingRevenue1SummaryOfBusinessResults", "CurrentYearDuration_NonConsolidatedMember", "52660000000"),
]
# 6178 日本郵政（S100YE7T）: 銀行業の様式の経常収益は売上ではない。単体の営業収益は持株会社の値（採らない）
_JAPANPOST_S100YE7T = [
    _DEI_TRUE,
    ("jpcrp_cor:OrdinaryIncomeSummaryOfBusinessResults", "CurrentYearDuration", "11440586000000"),
    ("jppfs_cor:OrdinaryIncome", "CurrentYearDuration", "1074966000000"),   # 連結の経常利益（#1491 で写し足した）
    ("jpcrp_cor:OperatingRevenue1SummaryOfBusinessResults", "CurrentYearDuration_NonConsolidatedMember", "199391000000"),
    ("jppfs_cor:OperatingRevenue1", "CurrentYearDuration_NonConsolidatedMember", "199391000000"),
]


# 1950 日本電設工業（S100YGLL）: 建設業の様式で、経営指標等も完成工事高だけ
_NIHON_DENSETSU_S100YGLL = [
    _DEI_TRUE,
    ("jpcrp_cor:NetSalesOfCompletedConstructionContractsSummaryOfBusinessResults", "CurrentYearDuration", "229207000000"),
    ("jpcrp_cor:NetSalesOfCompletedConstructionContractsSummaryOfBusinessResults",
     "CurrentYearDuration_NonConsolidatedMember", "183669000000"),
    ("jppfs_cor:NetSalesOfCompletedConstructionContractsCNS", "CurrentYearDuration", "229207000000"),
]
# 9946 ミニストップ（S100Y4UH）: 営業総収入。単体の営業収入・売上高は内訳（連結を作る書類なので採らない）
_MINISTOP_S100Y4UH = [
    _DEI_TRUE,
    ("jpcrp_cor:GrossOperatingRevenueSummaryOfBusinessResults", "CurrentYearDuration", "91788000000"),
    ("jppfs_cor:GrossOperatingRevenue", "CurrentYearDuration", "91788000000"),
    ("jppfs_cor:OperatingRevenue2", "CurrentYearDuration_NonConsolidatedMember", "27542000000"),
    ("jppfs_cor:NetSales", "CurrentYearDuration_NonConsolidatedMember", "43082000000"),
]
# 8508 Jトラスト（S100XSDT）: IFRS の営業収益（単数形のタグ）
_JTRUST_S100XSDT = [
    _DEI_TRUE,
    ("jpcrp_cor:OperatingRevenueIFRSSummaryOfBusinessResults", "CurrentYearDuration", "124265000000"),
    ("jpigp_cor:OperatingRevenueIFRS", "CurrentYearDuration", "124265000000"),
    ("jpigp_cor:OtherOperatingRevenueIFRS", "CurrentYearDuration", "37401000000"),
]
# 2156 セーラー広告（S100YEAK・2026-12-19 取得）: 広告業の総売上高
_SAILOR_S100YEAK = [
    _DEI_TRUE,
    ("jpcrp_cor:GrossSalesKeyFinancialData", "CurrentYearDuration", "7858502000"),
    ("jpcrp_cor:GrossSalesKeyFinancialData", "CurrentYearDuration_NonConsolidatedMember", "5578875000"),
    ("jppfs_cor:GrossSales", "CurrentYearDuration", "7858502000"),
]
# 4263 サスメド（S100Z4GF・同）: 連結を作らない。事業収益が単体の文脈だけにある
_SUSMED_S100Z4GF = [
    _DEI_FALSE,
    ("jpcrp_cor:BusinessRevenueKeyFinancialData", "CurrentYearDuration_NonConsolidatedMember", "497211000"),
    ("jppfs_cor:BusinessRevenue", "CurrentYearDuration_NonConsolidatedMember", "497211000"),
    ("jppfs_cor:BusinessRevenue",
     "CurrentYearDuration_NonConsolidatedMember_jpcrp030000-asr_E37207-000DTxProductBusinessReportableSegmentMember",
     "340234000"),
]
# 5726 大阪チタニウムテクノロジーズ（S100W7ZO・2026-12-19 取得）: 連結を作らない。経営指標等の営業収益の
# タグに営業利益（10,088百万円）を載せている。売上高は 51,914百万円（#1495）
_OSAKA_TITANIUM_S100W7ZO = [
    _DEI_FALSE,
    ("jpcrp_cor:NetSalesSummaryOfBusinessResults", "CurrentYearDuration_NonConsolidatedMember", "51914000000"),
    ("jpcrp_cor:OperatingRevenue1SummaryOfBusinessResults", "CurrentYearDuration_NonConsolidatedMember", "10088000000"),
    ("jppfs_cor:NetSales", "CurrentYearDuration_NonConsolidatedMember", "51914000000"),
    ("jppfs_cor:NetSales",
     "CurrentYearDuration_NonConsolidatedMember_jpcrp030000-asr_E01327-000TitaniumReportableSegmentsMember",
     "47947000000"),
]
# 2742 ハローズ（S100VUO3・同）: 連結を作らない小売。営業収益 ＝ 売上高 ＋ 営業収入（#1495）
_HALLOWS_S100VUO3 = [
    _DEI_FALSE,
    ("jpcrp_cor:OperatingRevenue1SummaryOfBusinessResults", "CurrentYearDuration_NonConsolidatedMember", "210752000000"),
    ("jppfs_cor:NetSales", "CurrentYearDuration_NonConsolidatedMember", "204846000000"),
    ("jppfs_cor:OperatingRevenue2", "CurrentYearDuration_NonConsolidatedMember", "5906000000"),
]
# 8304 あおぞら銀行（S100YCRO・2026-12-19 取得）: 事業収益を報告セグメントの文脈にしか載せない。
# 連結の総額は無く、銀行の売上は設計上 NULL（#1499）
_AOZORA_S100YCRO = [
    _DEI_TRUE,
    ("jppfs_cor:BusinessRevenue",
     "CurrentYearDuration_jpcrp030000-asr_E03531-000StrategicInvestmentsUnitReportableSegmentMember", "61754000000"),
    ("jppfs_cor:BusinessRevenue",
     "CurrentYearDuration_jpcrp030000-asr_E03531-000MarketAndInternationalBusinessUnitReportableSegmentMember",
     "18108000000"),
    ("jppfs_cor:BusinessRevenue", "CurrentYearDuration_ReportableSegmentsMember", "105434000000"),
]
# 1945 東京エネシス（S100W2UG・同）: 連結の売上高は経営指標等にあり、損益計算書の NetSales はセグメント別だけ
_TOKYO_ENESYS_S100W2UG = [
    _DEI_TRUE,
    ("jpcrp_cor:NetSalesSummaryOfBusinessResults", "CurrentYearDuration", "67722000000"),
    ("jppfs_cor:NetSales",
     "CurrentYearDuration_jpcrp030000-asr_E00092-000FacilityAndEquipmentWorkReportableSegmentsMember", "64283000000"),
    ("jppfs_cor:NetSales", "CurrentYearDuration_TotalOfReportableSegmentsAndOthersMember", "72621000000"),
]
# 8421 信金中央金庫（S100YH59・同）: 経常収益は売上ではない（日本郵政と同じ）
_SHINKIN_S100YH59 = [
    _DEI_TRUE,
    ("jpcrp_cor:OrdinaryIncomeSummaryOfBusinessResults", "CurrentYearDuration", "662624000000"),
    ("jppfs_cor:OrdinaryIncomeBNK", "CurrentYearDuration", "662624000000"),
]
# 9262 シルバーライフ（S100Z8TU・2026-12-19 取得）: DEI は連結ありだが、連結の損益は全部「－」（#1491）
_SILVERLIFE_S100Z8TU = [
    _DEI_TRUE,
    ("jpcrp_cor:NetSalesSummaryOfBusinessResults", "CurrentYearDuration", "－"),
    ("jpcrp_cor:NetSalesSummaryOfBusinessResults", "CurrentYearDuration_NonConsolidatedMember", "16212562000"),
    ("jppfs_cor:NetSales", "CurrentYearDuration_NonConsolidatedMember", "16212562000"),
    ("jppfs_cor:OperatingIncome", "CurrentYearDuration_NonConsolidatedMember", "1034923000"),
    ("jppfs_cor:NetCashProvidedByUsedInOperatingActivities", "CurrentYearDuration_NonConsolidatedMember", "1718867000"),
    ("jppfs_cor:NetSales", "Prior1YearDuration", "15000000000"),      # 前期の連結（当期の判定に数えない）
    ("jppfs_cor:CurrentAssets", "CurrentYearInstant", "4419088000"),
    ("jppfs_cor:CurrentAssets", "CurrentYearInstant_NonConsolidatedMember", "4373967000"),
]


class TestConsolidatedDocWithoutConsolidatedPl:
    """連結を名乗るのに当期の連結の損益が 1 つも無い書類は、連結を作らない書類として読む（#1491）。"""

    @_ORDERS
    def test_statements_come_from_the_single_entity(self, order):
        r = _parse(_SILVERLIFE_S100Z8TU, order)
        assert r["pl"]["revenue"] == 16212562000.0
        assert r["pl"]["operating_profit"] == 1034923000.0
        assert r["cf"]["operating_cf"] == 1718867000.0
        # 貸借対照表も単体にそろえる（連結の 4,419,088 千円と混ぜない）
        assert r["bs"]["current_assets"] == 4373967000.0

    @_ORDERS
    def test_a_consolidated_pl_value_keeps_the_896_rule(self, order):
        """当期の連結の損益が 1 つでもあれば、従来どおり単体の値を採らない。"""
        rows = _SILVERLIFE_S100Z8TU + [("jppfs_cor:ProfitLoss", "CurrentYearDuration", "900000000")]
        r = _parse(rows, order)
        assert "revenue" not in r["pl"] and r["bs"]["current_assets"] == 4419088000.0

    @_ORDERS
    def test_balance_sheet_only_fragment_is_unchanged(self, order):
        """損益の行が無い断片（単体の損益も無い）には当てはめない。"""
        rows = [_DEI_TRUE] + [r for r in _SILVERLIFE_S100Z8TU if "CurrentAssets" in r[0]]
        assert _parse(rows, order)["bs"]["current_assets"] == 4419088000.0

    @_ORDERS
    def test_unreadable_dei_is_unchanged(self, order):
        r = _parse(_SILVERLIFE_S100Z8TU[1:], order)
        assert r["bs"]["current_assets"] == 4419088000.0

    def test_toyota_is_unchanged(self):
        pl = parse_xbrl_csv(_xbrl_df(_TOYOTA_S100Y8NY), "E02144", "2026-03-31")["pl"]
        assert pl["revenue"] == 50684952000000.0 and pl["cost_of_sales"] == 39141418000000.0

    def test_raw_rows_path_agrees(self):
        rows = [{"element": e.split(":")[-1], "context": c, "value": v} for e, c, v in _SILVERLIFE_S100Z8TU]
        r = collector_financials.parse_raw_rows(rows)
        assert r["pl"]["revenue"] == 16212562000.0 and r["bs"]["current_assets"] == 4373967000.0


class TestIndustrySpecificRevenue:
    """損益計算書に NetSales 等を持たない業種の売上の合計を採る（#1468）。行の並びに依存しない。"""

    @_ORDERS
    @pytest.mark.parametrize("rows, revenue", [
        (_KINDEN_S100YFY8, 750742000000.0),
        (_CHIYODA_S100YEDH, 493942000000.0),      # 単体の 240,476百万円ではない
        (_TOHOKU_S100YEK2, 2372420000000.0),      # 電気事業営業収益（部分）ではない
        (_TOHO_S100Y5O3, 360663000000.0),
        (_AMUSE_S100YBX4, 69655000000.0),
        (_HAKUHODO_S100YHXU, 861003000000.0),     # 持株会社の単体の営業収益ではない
        (_SKYMARK_S100YJR8, 110441000000.0),
        (_MATSUI_S100YFPS, 52660000000.0),
        (_NIHON_DENSETSU_S100YGLL, 229207000000.0),
        (_MINISTOP_S100Y4UH, 91788000000.0),
        (_JTRUST_S100XSDT, 124265000000.0),
        (_SAILOR_S100YEAK, 7858502000.0),         # 単体の 5,578,875千円ではない
        (_SUSMED_S100Z4GF, 497211000.0),          # セグメントの 340,234千円ではない
    ], ids=["construction", "construction-both", "electric", "operating-revenue2", "operating-revenue2-pl",
            "revenue-summary", "single-entity-summary", "single-entity-securities",
            "completed-construction-only", "gross-operating-revenue", "ifrs-operating-revenue",
            "gross-sales", "business-revenue"])
    def test_total_revenue_is_taken(self, rows, revenue, order):
        assert _parse(rows, order)["pl"]["revenue"] == revenue

    @_ORDERS
    @pytest.mark.parametrize("rows, revenue", [
        (_OSAKA_TITANIUM_S100W7ZO, 51914000000.0),   # 営業収益のタグに載った営業利益ではない
        (_HALLOWS_S100VUO3, 210752000000.0),         # 売上高 ＋ 営業収入（売上高だけではない）
    ], ids=["mistagged-operating-revenue", "operating-revenue-includes-sales"])
    def test_tied_totals_take_the_larger(self, rows, revenue, order):
        """同じ順位の売上の総額どうしは大きい方を採る。行の並びで変わらない（#1495）。"""
        assert _parse(rows, order)["pl"]["revenue"] == revenue
        assert parse_raw_rows(_raw(rows))["pl"]["revenue"] == revenue

    @_ORDERS
    def test_segment_only_revenue_is_not_taken(self, order):
        """売上の候補がセグメントの値しか無ければ売上を採らない（セグメント 1 つ分を売上にしない・#1499）。"""
        assert "revenue" not in _parse(_AOZORA_S100YCRO, order)["pl"]
        assert "revenue" not in parse_raw_rows(_raw(_AOZORA_S100YCRO))["pl"]

    @_ORDERS
    def test_a_total_beside_segments_is_kept(self, order):
        """総額が 1 つでもあれば従来どおり総額を採る（東京エネシス S100W2UG: 経営指標等の連結の売上高）。"""
        assert _parse(_TOKYO_ENESYS_S100W2UG, order)["pl"]["revenue"] == 67722000000.0

    def test_fallback_reading_keeps_segment_only_revenue(self):
        """旧来の読み方には効かせない（`--clear-nonconsolidated` が空欄になる売上を数えて戻せるように）。"""
        r = _parse(_AOZORA_S100YCRO, nonconsolidated_fallback=True)
        assert r["pl"]["revenue"] == 61754000000.0

    @_ORDERS
    def test_bank_style_holding_company_stays_blank(self, order):
        """経常収益は売上にしない（GOTCHAS「銀行・保険の売上は設計上 NULL」）。"""
        assert "revenue" not in _parse(_JAPANPOST_S100YE7T, order)["pl"]
        assert "revenue" not in _parse(_SHINKIN_S100YH59, order)["pl"]     # #1488

    @_ORDERS
    def test_unreadable_dei_keeps_dropping_nonconsolidated_operating_revenue(self, order):
        """DEI が読めない書類は従来どおり単体の営業収益を採らない（連結なしと言い切れない）。"""
        assert "revenue" not in _parse(_MATSUI_S100YFPS[1:], order)["pl"]

    @_ORDERS
    @pytest.mark.parametrize("fallback", sorted(collector_financials._REVENUE_FALLBACK_TAGS))
    def test_income_statement_tag_wins_over_the_fallback(self, fallback, order):
        """損益計算書の売上のタグがある書類では、足したタグに置き換わらない（今ある社の売上を変えない）。"""
        rows = [_DEI_TRUE,
                ("jppfs_cor:NetSales", "CurrentYearDuration", "100"),
                (f"jpcrp_cor:{fallback}", "CurrentYearDuration", "200")]
        assert _parse(rows, order)["pl"]["revenue"] == 100.0

    @_ORDERS
    @pytest.mark.parametrize("partial", sorted(collector_financials._REVENUE_PARTIAL_TAGS))
    def test_partial_tag_loses_to_another_total(self, partial, order):
        """売上の一部のことがあるタグ（営業収入・完成工事高）は、ほかの合計のタグに負ける（コンビニの営業総収入）。"""
        rows = [_DEI_TRUE,
                ("jpcrp_cor:NetSalesSummaryOfBusinessResults", "CurrentYearDuration", "300"),
                (f"jpcrp_cor:{partial}", "CurrentYearDuration", "100")]
        assert _parse(rows, order)["pl"]["revenue"] == 300.0

    def test_fallback_tags_are_revenue_tags(self):
        for tag in collector_financials._REVENUE_FALLBACK_TAGS:
            assert XBRL_MAP[tag] == ("pl", "revenue"), tag
        assert "OrdinaryIncomeSummaryOfBusinessResults" not in XBRL_MAP

    @pytest.mark.parametrize("rows", [_SKYMARK_S100YJR8, _MATSUI_S100YFPS, _KINDEN_S100YFY8])
    def test_parse_raw_rows_agrees(self, rows):
        assert parse_raw_rows(_raw(rows))["pl"] == _parse(rows)["pl"]


# ── IFRS の書類の日本基準の減価償却費（#1498）: 検体は 2026-12-20 に EDINET から取得した書類の行を写した ──
# E32549 ベイカレント 2025年2月期（S100TI4B・IFRS・連結を作らない）: IFRS と日本基準の単体の財務諸表を
# 同じ文脈で両方載せる。IFRS は使用権資産の償却を含む
_E32549_IFRS_SINGLE_S100TI4B = [
    ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "IFRS"),
    ("jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI", "FilingDateInstant", "false"),
    ("jppfs_cor:DepreciationAndOtherAmortizationOpeCF", "Prior1YearDuration_NonConsolidatedMember", "163000000"),
    ("jppfs_cor:DepreciationAndOtherAmortizationOpeCF", "CurrentYearDuration_NonConsolidatedMember", "818000000"),
    ("jpigp_cor:DepreciationAndAmortizationOpeCFIFRS", "Prior1YearDuration_NonConsolidatedMember", "1064000000"),
    ("jpigp_cor:DepreciationAndAmortizationOpeCFIFRS", "CurrentYearDuration_NonConsolidatedMember", "2415000000"),
]


class TestIfrsDocumentDemotesJgaapDepreciation:
    """IFRS の書類では、日本基準の減価償却費のタグは同じ文脈のどのタグにも負ける（#1498）。

    読み飛ばさない＝IFRS のタグが無い書類では日本基準の値を使い続ける（空欄にしない）。
    """

    @_ORDERS
    def test_ifrs_value_wins(self, order):
        assert _parse(_E32549_IFRS_SINGLE_S100TI4B, order)["pl"]["depreciation"] == 2415000000.0

    @_ORDERS
    def test_jgaap_document_keeps_jgaap_tags(self, order):
        rows = [("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "Japan GAAP")] + \
            _E32549_IFRS_SINGLE_S100TI4B[1:4]
        assert _parse(rows, order)["pl"]["depreciation"] == 818000000.0

    def test_jgaap_tag_alone_is_still_read_in_ifrs_document(self):
        # IFRS のタグを持たない IFRS の書類は、日本基準の値で空欄を避ける
        rows = _E32549_IFRS_SINGLE_S100TI4B[:4]
        assert _parse(rows)["pl"]["depreciation"] == 818000000.0

    @_ORDERS
    def test_loses_even_to_the_depreciation_only_ifrs_tag(self, order):
        # 合成: 実物のタグ名と文脈で組んだ。順位 0 の DepreciationExpenseOpeCFIFRS（#1145）にも負ける
        rows = _E32549_IFRS_SINGLE_S100TI4B[:2] + [
            ("jppfs_cor:DepreciationAndAmortizationOpeCF", "CurrentYearDuration_NonConsolidatedMember", "818000000"),
            ("jpigp_cor:DepreciationExpenseOpeCFIFRS", "CurrentYearDuration_NonConsolidatedMember", "2000000000"),
        ]
        assert _parse(rows, order)["pl"]["depreciation"] == 2000000000.0

    def test_legacy_reading_is_unchanged(self):
        # 旧来の読み方（--clear-nonconsolidated の差分の基準）は IFRS と判定しないので動かさない
        res = _parse(_E32549_IFRS_SINGLE_S100TI4B, nonconsolidated_fallback=True)
        assert res["pl"]["depreciation"] == 818000000.0


# ── 売上の「同じ順位なら大きい方」が効かない場合（#1506）: 検体は 2026-12-20 に EDINET から取得した書類の行を写した ──
def _xbrl_df_units(rows):
    return pd.DataFrame(rows, columns=["要素ID", "コンテキストID", "ユニットID", "値"])


# HOYA 2025年3月期（S100VW2P・IFRS）: 売上収益はセグメント合計（8,665.14億 − 調整 4.83億）と一致。収益はより広い合計
_E01124_S100VW2P = [
    ("jpcrp_cor:RevenueIFRSSummaryOfBusinessResults", "CurrentYearDuration", "JPY", "866032000000"),
    ("jpcrp_cor:NetSalesSummaryOfBusinessResults", "CurrentYearDuration_NonConsolidatedMember", "JPY", "242671000000"),
    ("jpigp_cor:RevenueIFRS", "CurrentYearDuration", "JPY", "866032000000"),
    ("jpigp_cor:Revenue2IFRS", "CurrentYearDuration", "JPY", "885814000000"),
]
# クレディセゾン 2025年3月期（S100W4A7・IFRS）: 売上収益は経営指標等だけ。収益はセグメントの収益の合計
_E03041_S100W4A7 = [
    ("jpcrp_cor:RevenueIFRSSummaryOfBusinessResults", "CurrentYearDuration", "JPY", "422818000000"),
    ("jpcrp_cor:OperatingRevenue1SummaryOfBusinessResults", "CurrentYearDuration_NonConsolidatedMember", "JPY", "310066000000"),
    ("jpigp_cor:Revenue2IFRS", "CurrentYearDuration", "JPY", "492238000000"),
]
# マネックス 2024年3月期（S100TR45・IFRS）: 営業収益は独自拡張タグと経営指標等
_E03815_S100TR45 = [
    ("jpcrp_cor:RevenueIFRSSummaryOfBusinessResults", "CurrentYearDuration", "JPY", "66796000000"),
    ("jpcrp_cor:OperatingRevenue1SummaryOfBusinessResults", "CurrentYearDuration_NonConsolidatedMember", "JPY", "7180000000"),
    ("jpcrp030000-asr_E03815-000:OperatingRevenueIFRS", "CurrentYearDuration", "JPY", "66796000000"),
    ("jpigp_cor:Revenue2IFRS", "CurrentYearDuration", "JPY", "84973000000"),
]
# 三井海洋開発 2024年6月中間期（S100U6YR・IFRS・米ドルで報告）: 経営指標等に USD と円換算を並べる
_E01725_S100U6YR = [
    ("jpcrp_cor:RevenueIFRSSummaryOfBusinessResults", "CurrentYTDDuration", "USD", "1877747000"),
    ("jpcrp_cor:RevenueIFRSSummaryOfBusinessResults", "CurrentYTDDuration", "JPY", "302373000000"),
    ("jpigp_cor:RevenueIFRS", "CurrentYTDDuration", "USD", "1877747000"),
]
# ビート HD 2024年6月中間期（S100U7Q4・米ドルで報告）: 全行に円換算がある
_E05951_S100U7Q4 = [
    ("jppfs_cor:NetSales", "CurrentYTDDuration", "USD", "1122000"),
    ("jppfs_cor:NetSales", "CurrentYTDDuration", "JPY", "181000000"),
]
# モスフード 2026年9月中間期（S100ZGJA）: 営業収益のタグに営業利益 30.68億（#1497 で直した型・変えない）
_E02675_S100ZGJA = [
    ("jpcrp_cor:NetSalesSummaryOfBusinessResults", "InterimDuration", "JPY", "58682000000"),
    ("jpcrp_cor:OperatingRevenue1SummaryOfBusinessResults", "InterimDuration", "JPY", "3068000000"),
    ("jppfs_cor:NetSales", "InterimDuration", "JPY", "58682000000"),
]
# トレーディア 2025年3月期（S100W67G）: 損益計算書の円単位の値が、経営指標等の百万円に丸めた値より大きい
_E04346_S100W67G = [
    ("jpcrp_cor:OperatingRevenue2SummaryOfBusinessResults", "CurrentYearDuration", "JPY", "16646000000"),
    ("jppfs_cor:OperatingRevenue2", "CurrentYearDuration", "JPY", "16646150000"),
]


class TestRevenueTiesRespectScopeAndUnit:
    """同じ順位の売上の総額は大きい方を採る（#1497）が、IFRS の「収益」と単位の違う値には効かせない（#1506）。"""

    @_ORDERS
    @pytest.mark.parametrize("rows, expected", [
        (_E01124_S100VW2P, 866032000000.0),   # 収益 8,858億ではない
        (_E03041_S100W4A7, 422818000000.0),   # 収益 4,922億ではない
        (_E03815_S100TR45, 66796000000.0),    # 収益 849億ではない
        (_E01725_S100U6YR, 1877747000.0),     # 円換算 3,024億ではない（ほかの列と同じ USD）
        (_E05951_S100U7Q4, 1122000.0),        # 円換算 1.81億ではない
        (_E02675_S100ZGJA, 58682000000.0),    # #1497: 営業収益のタグの営業利益ではない
        (_E04346_S100W67G, 16646150000.0),    # #1497: 同じ単位なら大きい方
    ], ids=["hoya", "credit-saison", "monex", "modec-usd", "beat-usd", "mos", "tradia"])
    def test_revenue(self, rows, expected, order):
        rows = rows if order == "as_filed" else rows[::-1]
        assert parse_xbrl_csv(_xbrl_df_units(rows), "E0", "")["pl"]["revenue"] == expected

    def test_revenue2_ifrs_alone_is_still_read(self):
        rows = [("jpigp_cor:Revenue2IFRS", "CurrentYearDuration", "JPY", "492238000000")]
        assert parse_xbrl_csv(_xbrl_df_units(rows), "E0", "")["pl"]["revenue"] == 492238000000.0

    @_ORDERS
    @pytest.mark.parametrize("rows, expected", [
        (_E01725_S100U6YR, "USD"),            # 経営指標等に円換算が並んでも、採ったのは USD の値
        (_E05951_S100U7Q4, "USD"),            # 全行に円換算がある
        (_E01124_S100VW2P, "JPY"),
    ], ids=["modec-usd", "beat-usd", "hoya"])
    def test_currency_of_the_adopted_values(self, rows, expected, order):
        """登録表に無い外貨の社を見つける材料（#1528）。"""
        rows = rows if order == "as_filed" else rows[::-1]
        assert parse_xbrl_csv(_xbrl_df_units(rows), "E0", "")["meta"] == {"currency": expected}

    def test_the_majority_decides_the_currency(self):
        rows = [("jppfs_cor:NetSales", "CurrentYearDuration", "JPY", "100"),
                ("jppfs_cor:Assets", "CurrentYearInstant", "JPY", "200"),
                ("jppfs_cor:NetAssets", "CurrentYearInstant", "USD", "50")]
        assert parse_xbrl_csv(_xbrl_df_units(rows), "E0", "")["meta"]["currency"] == "JPY"

    def test_currency_is_unknown_without_a_currency_unit(self):
        """1 株あたり・株数の単位は通貨として数えない。単位の列が無い書類も「分からない」。"""
        rows = [("jpcrp_cor:NetAssetsPerShareSummaryOfBusinessResults", "CurrentYearInstant", "USDPerShares", "1"),
                ("jppfs_cor:NetSales", "CurrentYearDuration", "", "100")]
        got = parse_xbrl_csv(_xbrl_df_units(rows), "E0", "")
        assert got["pl"]["revenue"] == 100.0 and got["meta"] == {}
        no_unit = pd.DataFrame([r[:2] + r[3:] for r in _E01124_S100VW2P], columns=["要素ID", "コンテキストID", "値"])
        got = parse_xbrl_csv(no_unit, "E0", "")
        assert got["pl"]["revenue"] == 866032000000.0 and got["meta"] == {}

    def test_unit_column_is_detected(self):
        from collector_financials import _detect_xbrl_columns
        cols = ["要素ID", "項目名", "コンテキストID", "相対年度", "連結・個別", "期間・時点", "ユニットID", "単位", "値"]
        cm = _detect_xbrl_columns(pd.DataFrame(columns=cols))
        assert cm["unit"] == "ユニットID" and cm["value"] == "値" and cm["label"] == "項目名"
