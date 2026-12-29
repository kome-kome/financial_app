"""市場データ・財務データ・スクリーニング・DBビューア API ルーター。

/api/stock/*, /api/macro/*, /api/stats, /api/companies, /api/industries,
/api/financials/*, /api/screen, /api/db/*, /api/export/csv を担当。
"""
import csv
import io
import json
import logging
from datetime import date, datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import String, func, inspect, literal, or_, select, text, union_all
from sqlalchemy.orm import Session

import api
import buy_checks
import index_event_notes
import schema_relations
import serializers
from database import (
    Company, FinancialRecord, FinancialMetric, RegressionResult,
    StockPriceDaily, StockPriceWeekly, MacroData, CollectionLog,
    TtmFinancialRecord, StatementDisclosure, XbrlRawDocument,
    SplitAdjustmentFactor, JQuantsAdjFactorEvent, JQuantsAdjFactorCoverage,
    JpxListingSnapshot, MacroBetaLoading, MacroBetaMeta, MacroGbdtScore,
    MacroDlmScore, MacroEnsembleScore, MacroEnetScore, MacroTransformerScore,
    SellQuantileScore, RecommendFactorPremium, PredictionSnapshot,
    NightlyModelDiagnostic, PluginTunedParams, Base, ViewBase,
    latest_year_subq, illiquid_price_codes, last_traded_date, price_liquidity,
    LIQUIDITY_LOW, LIQUIDITY_NONE, LIQUIDITY_WINDOW_BDAYS, PRO_MARKET, pro_market_codes,
    annual_month_pairs, annual_period_months, is_short_period,
    FOREIGN_CURRENCY_REPORTERS, foreign_currency_codes, unadjusted_splits,
)
from collector_macro import all_macro_series

router = APIRouter()
log = logging.getLogger(__name__)

# `/api/companies` の limit 上限（#254）。画面 JS が直書きする limit は
# `tests/test_api.py` がこの値と照合する（超えると毎回 400 で、画面は黙って空になる・#803）。
COMPANIES_LIMIT_MAX = 500
# `/api/buy-checks` に一度に渡せる社数（朝の買い候補は 1 モデル 10 社）
BUY_CHECKS_MAX = 50


# ── DB ビューア設定 ─────────────────────────────────────────────────────────

# DB ビューアに出す表（見出しごと。並びがそのまま画面の並び）。**ここが唯一の源**で、
# `_DB_VIEWER_TABLES`（許可リスト）はここから導出する。**ORM の表を足したら、ここか
# `_DB_VIEWER_EXCLUDED` のどちらかへ1行足す**（`tests/test_api_db_viewer.py::TestViewerRegistry`
# が照合する）。手書きの許可リストが表の追加に追従せず、ORM の 28 表のうち 6 表しか
# 画面に出ていなかった（2026-12-01 の監査）。VIEW（`financial_metrics` 等）は出さない
# （分析画面と CSV で見られる・統計タブの全列集計を毎回 VIEW で計算させないため）。
_DB_VIEWER_GROUPS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("マスタ・財務", {
        "companies":             Company,
        "financial_records":     FinancialRecord,
        "ttm_financial_records": TtmFinancialRecord,
        "statement_disclosure":  StatementDisclosure,
        "xbrl_raw_documents":    XbrlRawDocument,
    }),
    ("株価・マクロ", {
        "stock_price_daily":  StockPriceDaily,
        "stock_price_weekly": StockPriceWeekly,
        "macro_data":         MacroData,
    }),
    ("補正・上場断面", {
        "split_adjustment_factors":    SplitAdjustmentFactor,
        "jquants_adj_factor_events":   JQuantsAdjFactorEvent,
        "jquants_adj_factor_coverage": JQuantsAdjFactorCoverage,
        "jpx_listing_snapshots":       JpxListingSnapshot,
    }),
    ("分析結果", {
        "regression_results":        RegressionResult,
        "macro_beta_loadings":       MacroBetaLoading,
        "macro_beta_meta":           MacroBetaMeta,
        "macro_gbdt_scores":         MacroGbdtScore,
        "macro_dlm_scores":          MacroDlmScore,
        "macro_ensemble_scores":     MacroEnsembleScore,
        "macro_enet_scores":         MacroEnetScore,
        "macro_transformer_scores":  MacroTransformerScore,
        "sell_quantile_scores":      SellQuantileScore,
        "recommend_factor_premia":   RecommendFactorPremium,
        "prediction_snapshots":      PredictionSnapshot,
        "nightly_model_diagnostics": NightlyModelDiagnostic,
        "plugin_tuned_params":       PluginTunedParams,
    }),
    ("運用記録", {
        "collection_logs": CollectionLog,
    }),
)

_DB_VIEWER_TABLES = {name: model for _, tables in _DB_VIEWER_GROUPS for name, model in tables.items()}
_DB_VIEWER_GROUP_OF = {name: label for label, tables in _DB_VIEWER_GROUPS for name in tables}

# 画面に出さない ORM の表と、その理由（`exempt:` で始める・空理由は不可）。ここに載せた表は
# schema / preview / stats / export のすべてで 404 になる。
_DB_VIEWER_EXCLUDED: dict[str, str] = {
    "app_settings": "exempt: Render ではログイン用パスワードのハッシュ（APP_PASSWORD）を持つ。"
                    "画面にも CSV にも出さない",
    "trade_ledger": "exempt: 実際の売買の記録。Render へも写さないと決めた表（#1329）",
}

# 一覧の「最終更新」に使う列の優先順。表ごとの辞書を持たず、最初に見つかった列を使う
# （以前は updated_at / created_at だけを見ていて、株価や分析結果の表が「—」になっていた）。
_FRESHNESS_COLUMNS = (
    "updated_at", "computed_at", "created_at", "tuned_at", "fetched_at",
    "last_seen_at", "finished_at", "trade_date", "snapshot_date",
)

# 企業別ドリルダウンの財務表に出す列（画面はこの並びで描く）。**`financial_records` の実在の列だけ**
# （テストが照合する）。以前は画面に VIEW にしか無い `roe` を直書きしていて、常に NULL を出していた。
# per / pbr / market_cap は収集時の生値（分割補正前）で、補正は VIEW 側（ADR-0055）。
_DRILLDOWN_FIN_COLUMNS = (
    "year", "period_type", "period_end",
    "pl_revenue", "pl_operating_profit", "pl_net_income",
    "bs_total_assets", "bs_total_equity",
    "stock_price", "market_cap", "per", "pbr",
)


def _relation_dict(r: schema_relations.Relation) -> dict:
    return {
        "from_table": r.from_table, "from_columns": list(r.from_columns),
        "to_table": r.to_table, "to_columns": list(r.to_columns),
        "kind": r.kind, "label": r.label,
        "card_from": r.card_from, "card_to": r.card_to,
    }


def _viewer_relations() -> tuple[list[dict], list[dict]]:
    """表示する表どうしの関係を (外部キー, 論理参照と合成) に分けて返す（正本は `schema_relations`）。

    除外表（`_DB_VIEWER_EXCLUDED`）が絡む関係は落とす。外部キーの要素は単数形の
    `from_column` / `to_column` も持つ（外部キーは 1 列）。
    """
    fks, logical = [], []
    for r in schema_relations.schema_relations():
        if r.from_table not in _DB_VIEWER_TABLES or r.to_table not in _DB_VIEWER_TABLES:
            continue
        d = _relation_dict(r)
        if r.kind == schema_relations.FK:
            d["from_column"], d["to_column"] = r.from_columns[0], r.to_columns[0]
            fks.append(d)
        else:
            logical.append(d)
    return fks, logical


def _diagram_columns(table, used: set[str]) -> list[dict]:
    """図の箱に出す列（`_column_meta` に、一意キー・関係に使うか・図の既定で出すかを足したもの）。"""
    single_unique = {next(iter(k)) for k in schema_relations.unique_keys(table) if len(k) == 1}
    composite_unique = {c for k in schema_relations.unique_keys(table) if len(k) > 1 for c in k}
    out = []
    for col in table.columns:
        meta = _column_meta(col)
        meta["nullable"] = schema_relations.is_nullable(table, col.name)
        meta["uk"] = col.name in single_unique and not col.primary_key
        meta["ref"] = col.name in used and not meta["fk"]
        meta["key"] = bool(meta["pk"] or meta["uk"] or meta["fk"] or meta["ref"]
                           or col.name in composite_unique)
        out.append(meta)
    return out


def _catalog_diff(db: Session) -> dict:
    """接続中の DB の表・VIEW を ORM と比べる（DB にだけある表／ORM にあって DB に無い表）。"""
    insp = inspect(db.get_bind())
    in_db = set(insp.get_table_names()) | set(insp.get_view_names())
    known = set(Base.metadata.tables) | set(ViewBase.metadata.tables)
    return {"db_only": sorted(in_db - known), "missing": sorted(known - in_db)}


def _freshness_column(model):
    """「最終更新」に使う列（`_FRESHNESS_COLUMNS` の優先順で最初に見つかったもの）。無ければ None。"""
    cols = model.__table__.columns
    for name in _FRESHNESS_COLUMNS:
        if name in cols:
            return cols[name]
    return None


def _format_freshness(v) -> Optional[str]:
    """datetime は JST 文字列、date は ISO、文字列（"YYYY-MM-DD" の列）はそのまま。"""
    if v is None:
        return None
    if isinstance(v, datetime):
        return api._utc_to_jst_str(v)
    if isinstance(v, date):
        return v.isoformat()
    return str(v)


def _default_order(model):
    """並びの指定が無いときの既定（主キーの先頭列の降順）。プレビューと CSV で同じものを使う。"""
    pk_cols = [c for c in model.__table__.columns if c.primary_key]
    return pk_cols[0].desc() if pk_cols else None


def _company_table_counts(db: Session, edinet_code: str) -> list[dict]:
    """表示する表のうち `edinet_code` を持つ表ごとの、この企業の行数（companies 自身は除く）。

    1 回の UNION ALL で取る（Render から Supabase へ表の数だけ往復させない）。
    表名は許可リストから組むので、利用者の入力は WHERE の束縛値にしか入らない。
    """
    parts = []
    for name, model in _DB_VIEWER_TABLES.items():
        if name == "companies":
            continue
        col = model.__table__.columns.get("edinet_code")
        if col is None:
            continue
        parts.append(
            select(literal(name, String).label("tbl"), func.count().label("n"))
            .select_from(model.__table__)
            .where(col == edinet_code)
        )
    counts = {r.tbl: int(r.n) for r in db.execute(union_all(*parts)).all()}
    return [
        {"table": name, "group": _DB_VIEWER_GROUP_OF[name], "count": counts[name]}
        for name in _DB_VIEWER_TABLES if name in counts
    ]


def _column_meta(col):
    """SQLAlchemy カラム→ {name, type, nullable, pk, fk, numeric} の辞書"""
    py_type = getattr(col.type, "python_type", None)
    try:
        py_name = py_type.__name__ if py_type else str(col.type)
    except NotImplementedError:
        py_name = str(col.type)
    is_numeric = py_name in ("int", "float")
    fks = [f"{fk.column.table.name}.{fk.column.name}" for fk in col.foreign_keys]
    return {
        "name":     col.name,
        "type":     py_name,
        "nullable": bool(col.nullable),
        "pk":       bool(col.primary_key),
        "fk":       fks[0] if fks else None,
        "numeric":  is_numeric,
    }


def _normalize_row(row) -> dict:
    """SQLAlchemy 行 → JSON 可能な dict（datetime/dict は文字列化）"""
    out = {}
    for col in row.__table__.columns:
        v = getattr(row, col.name)
        if isinstance(v, datetime):
            v = v.strftime("%Y-%m-%d %H:%M:%S")
        elif isinstance(v, (dict, list)):
            v = json.dumps(v, ensure_ascii=False)[:200]
        out[col.name] = v
    return out


_CSV_DANGER = frozenset(("=", "+", "-", "@", "\t", "\r"))


def _csv_safe(v: Any) -> Any:
    """先頭が数式メタ文字の文字列を単引用符でエスケープ（CWE-1236対策）。"""
    if isinstance(v, str) and v[:1] in _CSV_DANGER:
        return "'" + v
    return v


def _csv_row(values) -> str:
    """値リストを CSV 1行（改行含む）に変換する。"""
    buf = io.StringIO()
    csv.writer(buf).writerow(values)
    return buf.getvalue()


# ── 株価履歴 ─────────────────────────────────────────────────────────────

@router.get("/api/stock/history/{edinet_code}")
async def get_stock_history(
    edinet_code: str, days: int = 365,
    resolution: str = "daily",
    db: Session = Depends(api.get_db),
):
    """指定企業の終値時系列を返す（close-only）。
    resolution=daily : 直近 days 日の日次終値
    resolution=weekly: 全履歴の週次終値（全期間表示・長期用）
    """
    if not api._EDINET_CODE_RE.match(edinet_code):
        raise HTTPException(400, "EDINET コードの形が違います（例: E02167）")
    if not 1 <= days <= 3650:
        raise HTTPException(400, "days は 1〜3650 の範囲で指定してください")
    if resolution not in ("daily", "weekly"):
        raise HTTPException(400, "resolution は daily / weekly のいずれか")

    if resolution == "weekly":
        rows = (
            db.query(StockPriceWeekly.trade_date, StockPriceWeekly.close_last)
            .filter(StockPriceWeekly.edinet_code == edinet_code)
            .order_by(StockPriceWeekly.trade_date.desc())
            .limit(days)
            .all()
        )
    else:
        rows = (
            db.query(StockPriceDaily.trade_date, StockPriceDaily.close)
            .filter(StockPriceDaily.edinet_code == edinet_code)
            .order_by(StockPriceDaily.trade_date.desc())
            .limit(days)
            .all()
        )
    return [{"trade_date": r[0], "close": r[1]} for r in reversed(rows)]


# ── マクロデータ ──────────────────────────────────────────────────────────

@router.get("/api/macro/series")
async def list_macro_series(db: Session = Depends(api.get_db)):
    """マクロ系列のカバレッジ一覧（系列ごとの件数・最新日・最古日）"""
    rows = (
        db.query(
            MacroData.series_code,
            MacroData.series_name,
            MacroData.category,
            func.count(MacroData.id).label("rows"),
            func.min(MacroData.trade_date).label("oldest"),
            func.max(MacroData.trade_date).label("newest"),
        )
        .group_by(MacroData.series_code, MacroData.series_name, MacroData.category)
        .all()
    )
    by_code = {r.series_code: r for r in rows}
    all_series = all_macro_series()
    items = []
    for s in all_series:
        r = by_code.get(s["code"])
        items.append({
            "code":     s["code"],
            "name":     s["name"],
            "category": s["category"],
            "ticker":   s.get("ticker", ""),
            "rows":     int(r.rows) if r else 0,
            "oldest":   r.oldest if r else None,
            "newest":   r.newest if r else None,
        })
    return {"series": items}


@router.get("/api/macro/data/{series_code}")
async def get_macro_data(series_code: str, days: int = 365, db: Session = Depends(api.get_db)):
    """指定系列の日次データを最新 days 日分返す"""
    all_codes = {s["code"] for s in all_macro_series()}
    if series_code not in all_codes:
        raise HTTPException(404, "未知の系列コードです")
    if not (1 <= days <= 10000):
        raise HTTPException(400, "days は 1〜10000 の範囲で指定してください")
    rows = (
        db.query(MacroData)
        .filter(MacroData.series_code == series_code)
        .order_by(MacroData.trade_date.desc())
        .limit(days)
        .all()
    )
    return {
        "series_code": series_code,
        "rows": [
            {"trade_date": r.trade_date, "open": r.open, "high": r.high,
             "low": r.low, "close": r.close, "volume": r.volume}
            for r in reversed(rows)
        ],
    }


# ── 統計サマリー ──────────────────────────────────────────────────────────

def _batch_status(db: Session, get=None) -> dict:
    """ローカル駆動バッチの足跡（#563）。判定・整形とも `batch_freshness` と共有する。

    ここで「何時間前なら緑」を書くと、窓（`run_*.WINDOW_MIN`）を広げたときに
    ダッシュボードだけが黙って古くなる。**表示は足跡から導出し、静的な予定表は持たない。**

    `url` は復旧手順（#1212・収集画面とホームの「自動収集」が、遅れた行の隣へ出す）。
    `/api/morning` の `batch` と同じキー・同じ定数で、**判定不能のときも返す**
    （読めないときこそ手順書が要る）。
    """
    from datetime import datetime as _dt, timezone as _timezone

    from batch_freshness import collect, summarize
    from routers.morning import RUNBOOK_URL
    try:
        snap = collect(db, _dt.now(_timezone.utc), get=get)
    except Exception as e:                     # 判定不能でも統計表示は止めない
        log.info("バッチ鮮度の判定に失敗（統計表示は継続）: %s", e)
        return {"level": "unknown", "rows": [], "url": RUNBOOK_URL}
    return {**summarize(snap, fmt_time=api._utc_to_jst_str), "url": RUNBOOK_URL}


def _days_since(updated_at: Optional[datetime], now: datetime) -> Optional[int]:
    """最後の更新から何日たったか。**日本時間の日付の差**で数える（#1544）。

    24 時間刻みで数えると、前日 17:33 の更新が翌朝 06:30 でも 0 日＝「本日」になる。
    """
    if updated_at is None:
        return None
    ref = updated_at if updated_at.tzinfo else updated_at.replace(tzinfo=timezone.utc)
    return (now.astimezone(api._JST).date() - ref.astimezone(api._JST).date()).days


@router.get("/api/stats")
async def get_stats(db: Session = Depends(api.get_db)):
    n_companies   = db.query(Company).count()
    n_records     = db.query(FinancialRecord).count()
    n_stock_price = db.query(func.count(StockPriceWeekly.edinet_code)).scalar() or 0
    n_predicted = (
        db.query(func.count(RegressionResult.edinet_code))
        .filter(RegressionResult.gap_ratio.isnot(None))
        .scalar()
    ) or 0

    # 最新年度は通期で測る（#680）。H1 だけの新しい年度を拾うと「年度遅れ」警告を覆い隠す。
    latest_fr = (
        db.query(FinancialRecord.year, FinancialRecord.period_end, FinancialRecord.updated_at)
        .filter(FinancialRecord.period_type == "annual")
        .order_by(FinancialRecord.year.desc(), FinancialRecord.period_end.desc())
        .first()
    )
    last_db_update = db.query(func.max(FinancialRecord.updated_at)).scalar()

    today = date.today()
    expected_year = today.year if today.month >= 7 else today.year - 1

    days_since = _days_since(last_db_update, datetime.now(timezone.utc))
    if days_since is None:
        freshness = "empty"
    elif days_since <= 2:
        freshness = "fresh"
    elif days_since <= 14:
        freshness = "ok"
    elif days_since <= 60:
        freshness = "stale"
    else:
        freshness = "outdated"

    # 株価の as-of（Issue #416）。件数だけでは「19日古いランキング」を見分けられない。
    # 判定軸は p50（max は 2 銘柄だけ新しいといった実測ケースで嘘になる）。
    from database import price_freshness
    price = price_freshness(db)

    # ダッシュボードの「自動収集」カードは、#503 の後も **停止済みの GitHub Actions を
    # 緑ドットで宣伝し続けていた**（毎日 03:00 JST——GHA 時代ですら 17:17 JST で、
    # 03:00 は更に前の世代の残骸）。最初に目に入る場所が嘘をついていたので、静的な文言を
    # 書き直すのではなく**足跡そのものを出す**（#563）。判定と語彙は `/api/morning` と共有。
    batch = _batch_status(db)
    # 閲覧専用の環境（Render 用の写し・ADR-0081）では、そこから直す手段が無い。復旧手順を外し、
    # ホームのバナーと「自動収集」に「写しであること」と最終同期の時刻を出させる（`/api/morning` と共有）。
    from routers.morning import drop_recovery, read_only_note
    note = read_only_note(db)
    if note:
        batch = drop_recovery(batch)

    return {
        "companies":            n_companies,
        "records":              n_records,
        "stock_price_records":  n_stock_price,
        "records_with_prediction": n_predicted,
        "price_asof_p50":       price["price_asof_p50"],
        "price_asof_p05":       price["price_asof_p05"],
        "price_asof_max":       price["price_asof_max"],
        "price_asof_codes":     price["n_codes"],
        "price_stale_bdays":    price["stale_bdays"],
        "price_n_stale_over_5d": price["n_stale_over_5d"],
        "price_freshness":      price["level"],
        "latest_year":          latest_fr.year       if latest_fr else None,
        "latest_period_end":    str(latest_fr.period_end) if latest_fr and latest_fr.period_end else None,
        "last_db_update":       api._utc_to_jst_str(last_db_update),
        "days_since_update":    days_since,
        "expected_latest_year": expected_year,
        "freshness":            freshness,
        "batch":                batch,
        "read_only_note":       note,
    }


# ── 企業検索 ────────────────────────────────────────────────────────────

@router.get("/api/companies")
async def list_companies(
    q: Optional[str] = None,
    industry: Optional[str] = None,
    market: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    include_latest: bool = False,
    active_only: bool = False,
    db: Session = Depends(api.get_db),
):
    if not (1 <= limit <= COMPANIES_LIMIT_MAX):
        raise HTTPException(400, f"limit は 1〜{COMPANIES_LIMIT_MAX} の範囲で指定してください")
    if offset < 0:
        raise HTTPException(400, "offset は 0 以上で指定してください")
    query = db.query(Company)
    if q:
        query = query.filter(Company.name.ilike(f"%{q}%") | Company.sec_code.ilike(f"%{q}%"))
    if industry:
        query = query.filter(Company.industry == industry)
    if market:
        query = query.filter(Company.market == market)
    if active_only:
        # 上場中の社だけ（同業比較・#797）。廃止社は業種が付いていても古い財務のまま順位に混ざる。
        # limit の枠も現役だけで埋まるよう、絞り込みはクエリ側で掛ける。
        query = query.filter(Company.is_active.isnot(False))
    total = query.count()
    rows = query.offset(offset).limit(limit).all()
    items = [{"edinet_code": c.edinet_code, "sec_code": c.sec_code,
              "name": c.name, "industry": c.industry, "market": c.market,
              "is_active": c.is_active is not False}
             for c in rows]
    if include_latest and rows:
        codes = [c.edinet_code for c in rows]
        # annual で絞る（#680・latest_year_subq と同じ理由）。絞らないと H1 だけの新しい
        # 年度が選ばれ、annual 限定の financial_metrics と JOIN できず latest が消える。
        subq = (
            db.query(FinancialRecord.edinet_code, func.max(FinancialRecord.year).label("max_year"),
                                                  func.max(FinancialRecord.period_end).label("max_period_end"))
            .filter(FinancialRecord.edinet_code.in_(codes))
            .filter(FinancialRecord.period_type == "annual")
            .group_by(FinancialRecord.edinet_code)
            .subquery()
        )
        latest_recs = (
            db.query(FinancialMetric)
            .join(subq, (FinancialMetric.edinet_code == subq.c.edinet_code) &
                        (FinancialMetric.year == subq.c.max_year)
                        & (FinancialMetric.period_end == subq.c.max_period_end))
            .all()
        )
        latest_map = {r.edinet_code: serializers.record_to_dict(r) for r in latest_recs}
        for item in items:
            item["latest"] = latest_map.get(item["edinet_code"])
    return {"total": total, "items": items}


@router.get("/api/industries")
async def list_industries(db: Session = Depends(api.get_db)):
    """業種プルダウン用の業種一覧（#803）。

    以前は画面が `/api/companies?limit=9999` で全社を取って業種を集めていたが、上限
    `COMPANIES_LIMIT_MAX` に掛かって毎回 400 になり、プルダウンが黙って空になっていた。
    上場区分では絞らない（DB ブラウザは廃止社も並べ、スクリーニングは廃止社を含められる）。
    並びは Python の符号点順＝旧 JS の `.sort()` と同じ（DB の照合順序に依存させない）。
    """
    rows = (db.query(Company.industry)
            .filter(Company.industry.isnot(None), Company.industry != "")
            .distinct().all())
    return {"items": sorted(r[0] for r in rows)}


@router.get("/api/peers")
async def list_peers(
    industry: str,
    code: Optional[str] = None,
    top: int = 15,
    db: Session = Depends(api.get_db),
):
    """同業比較: 業種内の上場中の社を時価総額順に並べた上位 `top` 社と、`code` の順位（#801）。

    母集団は「業種が一致・上場中・通期の財務を持つ社」（`/api/companies?active_only=true` と同じ
    `companies` の列で判定）。並べ替えと順位はここで全件に対して決める——件数で切ってから画面で
    並べると、大きな業種（情報・通信業 613社）で上位の社が切られた側に入り、母数も小さく出る。
    レコード全体を返すのは上位と `code` の社だけ。`code` が母集団に居なければ（廃止社など）
    `rank` は None で items にも入れない。
    """
    if not industry:
        raise HTTPException(400, "industry を指定してください")
    if code is not None and not api._EDINET_CODE_RE.match(code):
        raise HTTPException(400, "EDINET コードの形が違います（例: E02167）")
    if not (1 <= top <= 50):
        raise HTTPException(400, "top は 1〜50 の範囲で指定してください")
    # annual で絞る（#680）。同じ年度に通期行が2本ある社（決算期変更）は period_end の新しい方を採る。
    subq = latest_year_subq(db, FinancialRecord, period_type="annual")
    on_latest = ((FinancialMetric.edinet_code == subq.c.edinet_code) &
                 (FinancialMetric.year == subq.c.max_year)
                 & (FinancialMetric.period_end == subq.c.max_period_end))
    rows = (db.query(Company.edinet_code, Company.sec_code, Company.name,
                     FinancialMetric.market_cap, FinancialMetric.period_end)
              .join(FinancialMetric, FinancialMetric.edinet_code == Company.edinet_code)
              .join(subq, on_latest)
              .filter(Company.industry == industry, Company.is_active.isnot(False))
              .all())
    newest = {}
    for r in rows:
        cur = newest.get(r.edinet_code)
        if cur is None or (r.period_end or date.min) > (cur.period_end or date.min):
            newest[r.edinet_code] = r
    # 時価総額の降順・NULL は最後・同値は edinet_code の昇順（スクリーニングと同じ並び）
    ranked = sorted(newest.values(),
                    key=lambda r: (r.market_cap is None, -(r.market_cap or 0), r.edinet_code))
    rank_of = {r.edinet_code: i + 1 for i, r in enumerate(ranked)}
    picked = ranked[:top]
    if rank_of.get(code, 0) > top:
        picked.append(ranked[rank_of[code] - 1])
    latest_map = {}
    if picked:
        recs = (db.query(FinancialMetric).join(subq, on_latest)
                  .filter(FinancialMetric.edinet_code.in_([r.edinet_code for r in picked]))
                  .all())
        for rec in recs:
            if rec.period_end == newest[rec.edinet_code].period_end:
                latest_map[rec.edinet_code] = serializers.record_to_dict(rec)
    items = [{"edinet_code": r.edinet_code, "sec_code": r.sec_code, "name": r.name,
              "rank": rank_of[r.edinet_code], "latest": latest_map.get(r.edinet_code)}
             for r in picked]
    return {"industry": industry, "total": len(ranked), "rank": rank_of.get(code), "items": items}


# ── 財務データ取得 ─────────────────────────────────────────────────────────

@router.get("/api/financials/{edinet_code}")
async def get_financials(edinet_code: str, db: Session = Depends(api.get_db)):
    if not api._EDINET_CODE_RE.match(edinet_code):
        raise HTTPException(400, "EDINET コードの形が違います（例: E02167）")
    # 決算期変更の年は同じ year に通期が2行ある（#1473）。期末日でも並べ、画面の「最新」を後の期にする
    records = (db.query(FinancialMetric)
               .filter_by(edinet_code=edinet_code)
               .order_by(FinancialMetric.year, FinancialMetric.period_end)
               .all())
    if not records:
        raise HTTPException(404, "データが見つかりません")
    # TOPIX 移行措置・新規採用の事実と日程（#1013）。台帳が無ければ None とバナー
    note, index_events = index_event_notes.company_note(db, edinet_code)
    # 決算の月数（#1473）。12 か月でない決算は年の横に月数を出し、売上高・営業利益の年換算を添える。
    # 不明（前の通期が無い等）は null で、画面は 12 か月と同じに扱う
    months = annual_month_pairs(annual_period_months(db, edinet_code))
    out = []
    for r in records:
        pair = months.get((r.edinet_code, r.period_end), (None, None))
        row = serializers.record_to_dict(r, pair)
        row["period_months"] = pair[0]
        out.append(row)
    return {"edinet_code": edinet_code, "records": out,
            "index_event": note, "index_events": index_events,
            "liquidity": _company_liquidity(db, edinet_code),
            # 買う前の確認 3 点（#1540）。朝の買い候補の印（/api/buy-checks）と同じ関数で、答えが食い違わない
            "buy_checks": _company_buy_checks(db, edinet_code),
            # 市場区分は companies.market（最新の表示用・#1015）。VIEW の market は年度の行で常に空（#1472）
            "market": db.query(Company.market).filter(Company.edinet_code == edinet_code).scalar(),
            # 財務を外貨で報告する社だけ通貨コード（他は null）。画面は注記を出す（#1507）
            "reporting_currency": FOREIGN_CURRENCY_REPORTERS.get(edinet_code)}


def _company_buy_checks(db, edinet_code: str) -> dict | None:
    checks = buy_checks.load(db, [edinet_code]).get(edinet_code)
    return {**checks, **buy_checks.asof(db)} if checks else None


@router.get("/api/buy-checks")
async def get_buy_checks(codes: str = "", db: Session = Depends(api.get_db)):
    """買う前の確認 3 点の印（`buy_checks.py`・#1540）。`codes` は edinet_code のカンマ区切り。

    朝の画面が、**表に出した社のコード**を渡す。ここで買い候補を計算し直すと約 5 秒かかり、表と違う社に
    印が付くこともありうる。通期の決算が無い社は `checks` に入れない（画面は「未確認」と出す）。
    """
    ecs = codes.split(",")
    if len(ecs) > BUY_CHECKS_MAX or not all(api._EDINET_CODE_RE.match(c) for c in ecs):
        raise HTTPException(400, f"codes は EDINET コードのカンマ区切りで、{BUY_CHECKS_MAX} 社までです（例: E02167,E02144）")
    return {"checks": buy_checks.load(db, ecs), **buy_checks.asof(db)}


def _company_liquidity(db, edinet_code: str) -> dict | None:
    """企業詳細の上部に出す売買の状況（#1471）。値付きなし・売買が少ない社だけ返し、他は None。

    ページは開けたまま警告を出す（割安指標は古い約定値から計算されているため参考にならない）。
    判定は `database.price_liquidity`（ランキングの除外と同じもの）で、ここでは書き写さない。
    """
    liq = price_liquidity(db, [edinet_code]).get(edinet_code)
    if not liq or liq["status"] not in (LIQUIDITY_NONE, LIQUIDITY_LOW):
        return None
    return {**liq, "window_bdays": LIQUIDITY_WINDOW_BDAYS,
            "last_traded_date": last_traded_date(db, edinet_code)}


# ── スクリーニング ─────────────────────────────────────────────────────────

# 画面（収集画面のスクリーニング）の表と CSV が読む列。**これだけを返す**: VIEW の全列を読むと、使わない Z スコア
# まで全社ぶん計算し、500 社でも 2.7 秒かかっていた（この列だけなら 2,404 社で 0.2 秒・2026-12-23）。
# 読む側（static/js/collection.js）との食い違いは tests/test_screen_page.py が照合する。
SCREEN_COLUMNS = ("edinet_code", "sec_code", "company_name", "industry", "is_active",
                  "per", "pbr", "roe", "op_margin", "equity_ratio", "div_yield", "cf_ratio")


class ScreenRequest(BaseModel):
    year: Optional[int] = None
    industry: Optional[str] = None
    market: Optional[str] = None
    min_rev_growth: Optional[float] = None
    min_op_margin: Optional[float] = None
    min_net_margin: Optional[float] = None
    min_roe: Optional[float] = None
    min_roa: Optional[float] = None
    min_equity_ratio: Optional[float] = None
    max_de_ratio: Optional[float] = None
    max_per: Optional[float] = None
    max_pbr: Optional[float] = None
    min_div_yield: Optional[float] = None
    min_cf_ratio: Optional[float] = None
    include_delisted: bool = False
    include_pro_market: bool = False


@router.post("/api/screen")
@api.limiter.limit(api.RATELIMIT_ANALYSIS)
async def screening(request: Request, req: ScreenRequest, db: Session = Depends(api.get_db)):
    # max_year は FinancialRecord から取るが、join 先の FinancialMetric VIEW は
    # period_type='annual' 限定。annual で絞らないと H1 しか持たない新しい年度が
    # max_year になり、その企業がスクリーニング結果から丸ごと落ちる（#436 と同型）。
    subq = latest_year_subq(db, FinancialRecord, period_type="annual")
    cols = [getattr(FinancialMetric, c) for c in SCREEN_COLUMNS]
    if req.min_rev_growth is not None:
        cols.append(FinancialMetric.rev_growth)        # 下の判定し直しにだけ使う（画面へは返さない）
    query = (db.query(*cols)
               .join(subq, (FinancialMetric.edinet_code == subq.c.edinet_code) &
                           (FinancialMetric.year == subq.c.max_year)
                           & (FinancialMetric.period_end == subq.c.max_period_end)))

    if not req.include_delisted:
        # 廃止社は廃止前の古い年度の財務のまま並ぶ（#801）。`tradable_filters` は使わない:
        # 価格停止の判定は今日を基準にするので、Render が読む写しの同期が止まって古くなると
        # 株価を持つ全社が「停止」になり、結果がほぼ空になる（2026-08-07 の凍結断面で実際にそうなった）。
        # NULL（旧データ）は残す。
        query = query.filter(FinancialMetric.is_active.isnot(False))
        # 値付きなし（売買が成立していない・#1471）も外す。こちらは DB の最新取引日が基準なので、
        # 写しが古くなっても上の #801 の壊れ方はしない。
        illiquid = illiquid_price_codes(db)
        if illiquid:
            query = query.filter(FinancialMetric.edinet_code.notin_(illiquid))
    # TOKYO PRO Market（一般の個人投資家は買えない・#1472）は既定で外す。市場に PRO Market を選んだときは
    # 含める指定とみなす（外したまま絞ると常に0件になる）。
    if not (req.include_pro_market or req.market == PRO_MARKET):
        pro = pro_market_codes(db)
        if pro:
            query = query.filter(FinancialMetric.edinet_code.notin_(pro))
    # 財務が外貨建ての社（#1507）と、分割・併合の後で過去の株価が直っていない社（#1623）は、PER などの数字が
    # 正しくないので、どの切り替えでも含めない。
    wrong = foreign_currency_codes(db) | unadjusted_splits(db).keys()
    if wrong:
        query = query.filter(FinancialMetric.edinet_code.notin_(wrong))
    if req.year:
        query = query.filter(FinancialMetric.year == req.year)
    if req.industry:
        query = query.filter(FinancialMetric.industry == req.industry)
    if req.market:
        # 市場は companies.market（最新の表示用・data_j の断面から毎晩埋める・#1015）で絞る。
        # VIEW の market（年度の行）は埋めない＝常に NULL で、ここで絞ると黙って 0 件になっていた。
        query = query.filter(FinancialMetric.edinet_code.in_(
            db.query(Company.edinet_code).filter(Company.market == req.market)))
    # 売上成長率の下限は、画面に出す値（12 か月でない決算は年換算・#1520）で比べる。VIEW を 2 回計算しない
    # よう、SQL では該当しうる社を多めに取り、下で判定し直す。
    short: dict = {}
    if req.min_rev_growth is not None:
        short = _latest_short_periods(db)
        cond = FinancialMetric.rev_growth >= req.min_rev_growth
        query = query.filter(or_(cond, FinancialMetric.edinet_code.in_(list(short))) if short else cond)
    if req.min_op_margin is not None:
        query = query.filter(FinancialMetric.op_margin >= req.min_op_margin)
    if req.min_net_margin is not None:
        query = query.filter(FinancialMetric.net_margin >= req.min_net_margin)
    if req.min_roe is not None:
        query = query.filter(FinancialMetric.roe >= req.min_roe)
    if req.min_roa is not None:
        query = query.filter(FinancialMetric.roa >= req.min_roa)
    if req.min_equity_ratio is not None:
        query = query.filter(FinancialMetric.equity_ratio >= req.min_equity_ratio)
    if req.max_de_ratio is not None:
        query = query.filter(FinancialMetric.de_ratio <= req.max_de_ratio)
    if req.max_per is not None:
        query = query.filter(FinancialMetric.per <= req.max_per)
    if req.max_pbr is not None:
        query = query.filter(FinancialMetric.pbr <= req.max_pbr)
    if req.min_div_yield is not None:
        query = query.filter(FinancialMetric.div_yield >= req.min_div_yield)
    if req.min_cf_ratio is not None:
        query = query.filter(FinancialMetric.cf_ratio >= req.min_cf_ratio)

    # 時価総額の大きい順（#801）。画面が並べ替える前の順で、同じ値どうしの順にもなる。
    # **件数で切らない**（#1542）。画面は受け取った社だけを並べ替えるので、切ると上位が黙って抜ける
    # （500 社で切っていた頃、PER の低い順の上位 10 社のうち 9 社が出なかった）。1 社 1 行なので会社の数より増えない。
    rows = query.order_by(FinancialMetric.market_cap.desc().nullslast(), FinancialMetric.edinet_code).all()
    if short:
        rows = [r for r in rows if r.edinet_code not in short
                or _at_least(serializers.display_growth(r.rev_growth, *short[r.edinet_code])[0],
                             req.min_rev_growth)]
    return {"count": len(rows), "results": [{c: getattr(r, c) for c in SCREEN_COLUMNS} for r in rows]}


def _at_least(value: float | None, floor: float) -> bool:
    return value is not None and value >= floor


def _latest_short_periods(db: Session) -> dict[str, tuple[int | None, int | None]]:
    """最新の通期か、その 1 つ前が 12 か月でない社の `{edinet_code: (今期の月数, 前期の月数)}`（#1520）。

    最新の期と前の期の月数には直近 3 期の期末日で足りる（全期を読むと Render の転送量が増える）。
    """
    latest: dict = {}
    for (ec, _), pair in annual_month_pairs(annual_period_months(db, recent=3)).items():
        latest[ec] = pair                      # 並びは社ごとに古い期からなので、最後に残るのが最新の期
    return {ec: p for ec, p in latest.items() if is_short_period(p[0]) or is_short_period(p[1])}


# ── DB ビューア ─────────────────────────────────────────────────────────────

@router.get("/api/db/tables")
async def db_tables(db: Session = Depends(api.get_db)):
    items = []
    for name, model in _DB_VIEWER_TABLES.items():
        fresh = _freshness_column(model)
        # 行数と「最終更新」は 1 回の問い合わせで取る（表を 2 回なめない）
        if fresh is not None:
            row_count, last_updated = db.query(func.count(), func.max(fresh)).select_from(model).one()
        else:
            row_count, last_updated = db.query(func.count()).select_from(model).scalar(), None
        items.append({
            "name":             name,
            "group":            _DB_VIEWER_GROUP_OF[name],
            "row_count":        row_count or 0,
            "column_count":     len(model.__table__.columns),
            "last_updated":     _format_freshness(last_updated),
            "last_updated_col": fresh.name if fresh is not None else None,
        })
    return {"tables": items}


@router.get("/api/db/schema/{table}")
async def db_schema(table: str, db: Session = Depends(api.get_db)):
    if table not in _DB_VIEWER_TABLES:
        raise HTTPException(404, "テーブルが見つかりません")
    model = _DB_VIEWER_TABLES[table]
    row_count = db.query(func.count()).select_from(model).scalar() or 0
    table_cols = list(model.__table__.columns)
    null_counts: dict[str, int] = {}
    if row_count > 0:
        null_exprs = [
            func.count().filter(col.is_(None)).label(col.name)
            for col in table_cols
        ]
        row = db.query(*null_exprs).select_from(model).first()
        null_counts = {col.name: (getattr(row, col.name) or 0) for col in table_cols}

    cols = []
    for col in table_cols:
        meta = _column_meta(col)
        if row_count > 0:
            null_count = null_counts.get(col.name, 0)
            meta["null_rate"] = round(null_count / row_count * 100, 1)
            meta["null_count"] = null_count
        else:
            meta["null_rate"] = None
            meta["null_count"] = 0
        cols.append(meta)
    return {"table": table, "row_count": row_count, "columns": cols}


@router.get("/api/db/preview/{table}")
async def db_preview(
    table: str,
    limit:      int = 50,
    offset:     int = 0,
    sort:       Optional[str] = None,
    order:      str = "desc",
    filter_col: Optional[str] = None,
    filter_val: Optional[str] = None,
    db: Session = Depends(api.get_db),
):
    if table not in _DB_VIEWER_TABLES:
        raise HTTPException(404, "テーブルが見つかりません")
    if not (1 <= limit <= 500):
        raise HTTPException(400, "limit は 1〜500 の範囲で指定してください")
    if offset < 0:
        raise HTTPException(400, "offset は 0 以上で指定してください")
    if order not in ("asc", "desc"):
        raise HTTPException(400, "order は asc / desc のいずれか")

    model   = _DB_VIEWER_TABLES[table]
    col_map = {c.name: c for c in model.__table__.columns}
    query   = db.query(model)

    if filter_col and filter_val:
        if filter_col not in col_map:
            raise HTTPException(400, "filter_col が不正です")
        col_meta = _column_meta(col_map[filter_col])
        typed_val: Any = filter_val
        if col_meta["numeric"]:
            try:
                typed_val = int(filter_val) if col_meta["type"] == "int" else float(filter_val)
            except ValueError:
                raise HTTPException(400, f"filter_val は数値カラム {filter_col} に変換できません")
        query = query.filter(col_map[filter_col] == typed_val)
    total = query.count()

    if sort:
        if sort not in col_map:
            raise HTTPException(400, "sort カラムが不正です")
        sort_col = col_map[sort]
        query = query.order_by(sort_col.desc() if order == "desc" else sort_col.asc())
    else:
        default = _default_order(model)
        if default is not None:
            query = query.order_by(default)

    rows = query.offset(offset).limit(limit).all()
    return {
        "table":   table,
        "total":   total,
        "limit":   limit,
        "offset":  offset,
        "columns": [c.name for c in model.__table__.columns],
        "rows":    [_normalize_row(r) for r in rows],
    }


@router.get("/api/db/stats/{table}")
async def db_stats(table: str, db: Session = Depends(api.get_db)):
    """テーブルの統計サマリー（数値カラムは min/max/avg/p50/p99、文字列カラムはユニーク数）"""
    if table not in _DB_VIEWER_TABLES:
        raise HTTPException(404, "テーブルが見つかりません")
    model = _DB_VIEWER_TABLES[table]
    row_count = db.query(func.count()).select_from(model).scalar() or 0

    all_cols   = list(model.__table__.columns)
    col_metas  = {col.name: _column_meta(col) for col in all_cols}
    num_cols   = [col for col in all_cols if col_metas[col.name]["numeric"]]
    str_cols   = [col for col in all_cols if not col_metas[col.name]["numeric"]]

    num_agg: dict = {}
    if row_count > 0 and num_cols:
        exprs = []
        for col in num_cols:
            exprs += [
                func.min(col).label(f"{col.name}__min"),
                func.max(col).label(f"{col.name}__max"),
                func.avg(col).label(f"{col.name}__avg"),
                func.count(col).label(f"{col.name}__cnt"),
            ]
        row = db.query(*exprs).select_from(model).first()
        for col in num_cols:
            num_agg[col.name] = {
                "min":   getattr(row, f"{col.name}__min"),
                "max":   getattr(row, f"{col.name}__max"),
                "avg":   getattr(row, f"{col.name}__avg"),
                "count": getattr(row, f"{col.name}__cnt"),
            }

    pct_agg: dict = {}
    if row_count > 0 and num_cols:
        try:
            table_name = model.__tablename__
            col_names = {c.name for c in model.__table__.columns}
            select_parts = ", ".join(
                f'percentile_cont(0.5) WITHIN GROUP (ORDER BY "{c.name}") AS "{c.name}__p50", '
                f'percentile_cont(0.99) WITHIN GROUP (ORDER BY "{c.name}") AS "{c.name}__p99"'
                for c in num_cols
                if c.name in col_names
            )
            p = db.execute(text(f'SELECT {select_parts} FROM "{table_name}"')).first()
            for col in num_cols:
                p50 = getattr(p, f"{col.name}__p50", None)
                p99 = getattr(p, f"{col.name}__p99", None)
                pct_agg[col.name] = {
                    "p50": round(float(p50), 4) if p50 is not None else None,
                    "p99": round(float(p99), 4) if p99 is not None else None,
                }
        except Exception as e:
            log.warning("percentile_cont 一括取得失敗 [%s]: %s: %s", table, type(e).__name__, e)

    str_agg: dict = {}
    if row_count > 0 and str_cols:
        try:
            exprs = [
                func.count(func.distinct(col)).label(col.name)
                for col in str_cols
            ]
            row = db.query(*exprs).select_from(model).first()
            for col in str_cols:
                str_agg[col.name] = int(getattr(row, col.name) or 0)
        except Exception as e:
            log.warning("distinct 一括取得失敗 [%s]: %s: %s", table, type(e).__name__, e)

    stats = []
    for col in all_cols:
        meta = col_metas[col.name]
        s = {"name": col.name, "type": meta["type"], "numeric": meta["numeric"]}
        if row_count == 0:
            stats.append(s)
            continue
        if meta["numeric"]:
            agg = num_agg.get(col.name, {})
            mn, mx, avg, cnt = agg.get("min"), agg.get("max"), agg.get("avg"), agg.get("count")
            s["min"]   = float(mn)  if mn  is not None else None
            s["max"]   = float(mx)  if mx  is not None else None
            s["avg"]   = round(float(avg), 4) if avg is not None else None
            s["count"] = int(cnt or 0)
            p = pct_agg.get(col.name, {})
            s["p50"] = p.get("p50")
            s["p99"] = p.get("p99")
        else:
            s["distinct"] = str_agg.get(col.name)
        stats.append(s)
    return {"table": table, "row_count": row_count, "stats": stats}


@router.get("/api/db/relations")
async def db_relations(db: Session = Depends(api.get_db)):
    """ER 図の材料: 表と VIEW の列、外部キー、論理参照と合成、VIEW の材料、実 DB との照合。

    `relations` は外部キーだけ（ORM の定義と完全に一致）。制約の無い関係は `logical_relations`。
    VIEW は図にだけ出し、表の一覧・詳細には出さない（`_DB_VIEWER_TABLES` に入れない）。
    """
    fks, logical = _viewer_relations()
    used: dict[str, set[str]] = {}
    for r in fks + logical:
        used.setdefault(r["from_table"], set()).update(r["from_columns"])
        used.setdefault(r["to_table"], set()).update(r["to_columns"])
    tables = []
    for name, model in _DB_VIEWER_TABLES.items():
        t = model.__table__
        tables.append({
            "name":           name,
            "group":          _DB_VIEWER_GROUP_OF[name],
            "kind":           "table",
            "columns":        [c.name for c in t.columns],
            "pk":             [c.name for c in t.primary_key.columns],
            "composite_unique": [sorted(k) for k in schema_relations.unique_keys(t)
                                 if len(k) > 1 and k != frozenset(c.name for c in t.primary_key.columns)],
            "columns_detail": _diagram_columns(t, used.get(name, set())),
        })
    sources = schema_relations.view_sources()
    for name, t in ViewBase.metadata.tables.items():
        tables.append({
            "name":           name,
            "group":          "VIEW",
            "kind":           "view",
            "columns":        [c.name for c in t.columns],
            "pk":             [],
            "composite_unique": [],
            "columns_detail": [dict(_column_meta(c), pk=False, nullable=True, uk=False, ref=False, key=False)
                               for c in t.columns],
        })
    return {
        "tables":            tables,
        "relations":         fks,
        "logical_relations": logical,
        "view_sources":      [{"view": v, "tables": [s for s in src if s in _DB_VIEWER_TABLES]}
                              for v, src in sources.items()],
        "catalog":           _catalog_diff(db),
    }


@router.get("/api/db/company/{edinet_code}")
async def db_company_drilldown(edinet_code: str, db: Session = Depends(api.get_db)):
    """企業別ドリルダウン: 企業マスタ・財務・株価の中身と、表示する全表のこの企業の行数。

    `table_counts` が「この企業の行がある表」の一覧（画面はそこからプレビューを絞り込んで開く）。
    財務表の列は `financial_columns`（`_DRILLDOWN_FIN_COLUMNS`）の並びで描く。
    """
    if not api._EDINET_CODE_RE.match(edinet_code):
        raise HTTPException(400, "EDINET コードの形が違います（例: E02167）")
    company = db.query(Company).filter_by(edinet_code=edinet_code).first()
    if not company:
        raise HTTPException(404, "企業が見つかりません")

    fr_rows = (
        db.query(FinancialRecord)
        .filter_by(edinet_code=edinet_code)
        .order_by(FinancialRecord.year.desc(), FinancialRecord.period_end.desc())
        .all()
    )
    sph_count  = db.query(func.count(StockPriceWeekly.edinet_code)).filter_by(edinet_code=edinet_code).scalar() or 0
    sph_oldest = db.query(func.min(StockPriceWeekly.trade_date)).filter_by(edinet_code=edinet_code).scalar()
    sph_newest = db.query(func.max(StockPriceWeekly.trade_date)).filter_by(edinet_code=edinet_code).scalar()
    sph_recent = (
        db.query(StockPriceDaily)
        .filter_by(edinet_code=edinet_code)
        .order_by(StockPriceDaily.trade_date.desc())
        .limit(30).all()
    )

    return {
        "company":           _normalize_row(company),
        "financial_records": [_normalize_row(r) for r in fr_rows],
        "financial_columns": list(_DRILLDOWN_FIN_COLUMNS),
        "table_counts":      _company_table_counts(db, edinet_code),
        "stock_price_history": {
            "total":       sph_count,
            "oldest_date": sph_oldest,
            "newest_date": sph_newest,
            "recent":      [_normalize_row(r) for r in sph_recent],
        },
    }


@router.get("/api/db/export/{table}")
@api.limiter.limit(api.RATELIMIT_ANALYSIS)
async def db_export_table(
    request: Request,
    table: str,
    limit:      int = 5000,
    filter_col: Optional[str] = None,
    filter_val: Optional[str] = None,
    db: Session = Depends(api.get_db),
):
    if table not in _DB_VIEWER_TABLES:
        raise HTTPException(404, "テーブルが見つかりません")
    if not (1 <= limit <= 10000):
        raise HTTPException(400, "limit は 1〜10000 の範囲で指定してください")

    model   = _DB_VIEWER_TABLES[table]
    col_map = {c.name: c for c in model.__table__.columns}
    cols    = list(model.__table__.columns)

    query = db.query(model)
    if filter_col and filter_val:
        if filter_col not in col_map:
            raise HTTPException(400, "filter_col が不正です")
        col_meta = _column_meta(col_map[filter_col])
        typed_val: Any = filter_val
        if col_meta["numeric"]:
            try:
                typed_val = int(filter_val) if col_meta["type"] == "int" else float(filter_val)
            except ValueError:
                raise HTTPException(400, f"filter_val は数値カラム {filter_col} に変換できません")
        query = query.filter(col_map[filter_col] == typed_val)
    # 並びはプレビューの既定と同じにする（並び無しで切ると、どの行が入るかが DB の返却順で決まる）
    default = _default_order(model)
    if default is not None:
        query = query.order_by(default)
    rows = query.limit(limit).all()

    def row_gen():
        yield _csv_row([c.name for c in cols])
        for r in rows:
            row_vals = []
            for c in cols:
                v = getattr(r, c.name)
                if isinstance(v, datetime):
                    v = v.strftime("%Y-%m-%d %H:%M:%S")
                elif isinstance(v, (dict, list)):
                    v = json.dumps(v, ensure_ascii=False)
                row_vals.append(_csv_safe(v))
            yield _csv_row(row_vals)

    return StreamingResponse(
        row_gen(),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={table}.csv"},
    )


# ── CSV エクスポート ──────────────────────────────────────────────────────

# CSV の (見出し, `financial_metrics` の列名)。**ここが唯一の源**——見出しの列と値の列を
# 別々に並べると、片方だけ足したときに黙って1つ隣へずれる（エラーにならない）。
# VIEW は 97 列あるがここに挙がる 21 列しか書き出さないので、クエリもこの列だけを引く（#489）。
CSV_COLUMNS: tuple[tuple[str, str], ...] = (
    ("証券コード",   "sec_code"),
    ("企業名",       "company_name"),
    ("業種",         "industry"),
    ("期",           "year"),
    ("決算期末",     "period_end"),
    ("売上高",       "pl_revenue"),
    ("営業利益",     "pl_operating_profit"),
    ("純利益",       "pl_net_income"),
    ("総資産",       "bs_total_assets"),
    ("純資産",       "bs_total_equity"),
    ("営業CF",       "cf_operating_cf"),
    ("時価総額",     "market_cap"),
    ("PER",          "per"),
    ("PBR",          "pbr"),
    ("ROE",          "roe"),
    ("自己資本比率", "equity_ratio"),
    ("営業利益率",   "op_margin"),
    ("純利益率",     "net_margin"),
    ("D/Eレシオ",    "de_ratio"),
    ("予測時価総額", "predicted_market_cap"),
    ("乖離率%",      "gap_ratio"),
)
CSV_HEADER = tuple(h for h, _ in CSV_COLUMNS)
CSV_FIELDS = tuple(c for _, c in CSV_COLUMNS)

# CSV へ書くときだけ必要な整形。文字列列は _csv_safe（数式インジェクション対策）を通す。
_CSV_TEXT_FIELDS = frozenset(("company_name", "industry"))


def _csv_value(row, field: str):
    v = getattr(row, field)
    if field == "period_end":
        return v.isoformat() if v else ""
    return _csv_safe(v) if field in _CSV_TEXT_FIELDS else v


@router.get("/api/export/csv")
@api.limiter.limit(api.RATELIMIT_ANALYSIS)
async def export_csv(request: Request, year: Optional[int] = None, db: Session = Depends(api.get_db)):
    # VIEW は 97 列あるが CSV に出るのは CSV_COLUMNS の 21 列だけ（Issue #489）。
    cols = [getattr(FinancialMetric, f) for f in CSV_FIELDS]
    query = db.query(*cols)
    if year:
        query = query.filter(FinancialMetric.year == year)
    records = query.limit(10000).all()

    def row_gen():
        yield _csv_row(CSV_HEADER)
        for r in records:
            yield _csv_row([_csv_value(r, f) for f in CSV_FIELDS])

    return StreamingResponse(
        row_gen(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=financial_db.csv"}
    )
