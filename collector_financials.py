"""XBRL 財務データの収集・パース・正規化、および CF / PL-BS 補完・再解析。"""
import io
import json
import re
import traceback
import zipfile
import asyncio
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import Optional, Callable

import httpx
import pandas as pd
from sqlalchemy import extract
from sqlalchemy.exc import SQLAlchemyError

from database import (
    SessionLocal, Company, FinancialRecord, XbrlRawDocument, upsert_company, upsert_financial,
    upsert_xbrl_raw, unpack_elements,
    build_xbrl_map, db_timeouts, DE_RATIO_EXCLUDED_INDUSTRIES, INTEREST_BEARING_DEBT_COLUMNS,
    FOREIGN_CURRENCY_REPORTERS, KEY_REPORTING_CURRENCIES, get_setting, upsert_setting,
)

# 設定定数・log。スター import だと ruff が未定義名（F821）を検出できないので名前を明示する（#824）。
from collector_utils import (
    API_KEY, BATCH_PAUSE, COLLECT_COMMIT_BATCH, COLLECT_SLEEP_BATCH, EDINET_BASE,
    EDINET_CUTOFF_JST, EDINET_MAX_CONSECUTIVE_FAILURES, EdinetAccessError,
    EdinetCodelistError, HEAVY_STATEMENT_TIMEOUT, JST, JpxIndustryError,
    MASTER_COMMIT_BATCH, PROGRESS_LOG_BATCH, PROGRESS_REPORT_BATCH, RATE_SLEEP,
    REPARSE_COMMIT_BATCH, REPARSE_FETCH_BATCH, SKIP_XBRL_RAW, log, redact_secrets,
)
from collector_master import (fetch_edinet_code_list, update_industry_from_jpx,
                              fill_industry_from_edinet_codelist)


# ── XBRL パース用ドメイン定数 ────────────────────────────────────────────
# XBRL 生タグ → (section, field) のマップ。手書きせず FinancialRecord の各列 info["xbrl"]
# から逆引き生成する（再分類項目の唯一の源は列定義。database.build_xbrl_map 参照）。
XBRL_MAP = build_xbrl_map()

# 連結データ優先判定キー。"Prior1Year" は含めない（前期連結データが当期データを上書きするバグを防ぐ）
CONSOLIDATED_KEYS = ["Consolidated"]

# 棚卸資産サブ項目 — aggregate Inventories 要素を出さない会社（JGAAP の ~92%）向けフォールバック。
# 各タプルは precedence 順（先頭が取れたら後続をスキップして二重計上を防ぐ）。
_INVENTORY_GROUPS: tuple = (
    ("MerchandiseAndFinishedGoods", "Merchandise", "FinishedGoods"),  # 商品及び製品
    ("WorkInProcess",),                                                # 仕掛品
    ("RawMaterialsAndSupplies", "RawMaterials", "Supplies"),          # 原材料及び貯蔵品
    ("OtherInventories",),                                             # その他の棚卸資産
)
_INVENTORY_SUB_ELEMS: frozenset = frozenset(e for g in _INVENTORY_GROUPS for e in g)

# ── capex（設備投資）のラベル照合 ─────────────────────────────────────────
# 設備投資の CF 明細行は企業独自の拡張要素IDでタグ付けされることが多く、要素ID照合では
# 捕捉できない（実証: 標準要素 PurchaseOfPropertyPlantAndEquipment は0件）。
# EDINET CSV の「項目名」列（日本語標準ラベル）で照合することで拡張要素も捕捉する。
# INCLUDE 条件（いずれかを含む）かつ EXCLUDE 条件（いずれも含まない）で判定する。
CAPEX_LABEL_INCLUDE = ["取得による支出", "購入による支出"]   # 取得＝支出（アウトフロー）
CAPEX_LABEL_REQUIRE = ["有形固定資産"]                         # 有形固定資産を必ず含む（無形のみ除外、有形及び無形は可）
CAPEX_LABEL_EXCLUDE = ["売却", "収入", "減少"]                 # 売却収入・回収は capex ではない

# ── DEI（書類が名乗る期間・会計基準）────────────────────────────────────────
# 抽出する DEI 要素（接頭辞除去後の要素名）。年度・半期の収集と取り直し（scripts/refetch_financials）
# が `_extract_dei` を共有する（半期収集から移した・#859）。
_DEI_TYPE     = "TypeOfCurrentPeriodDEI"
_DEI_PEND     = "CurrentPeriodEndDateDEI"
_DEI_FYEND    = "CurrentFiscalYearEndDateDEI"
_DEI_STANDARD = "AccountingStandardsDEI"
# 連結決算の有無（"true" / "false"）。実物で確かめた表記（2026-10-10: トヨタ S100G1ZO=US GAAP 有報・
# S100Y8NY=IFRS 有報・S100WYZE=半期報告書がいずれも true、E01033 S100W071・E02753 S100VZR8 が false）。
_DEI_CONSOLIDATED = "WhetherConsolidatedFinancialStatementsArePreparedDEI"
_DEI_KEYS = frozenset({_DEI_TYPE, _DEI_PEND, _DEI_FYEND, _DEI_STANDARD, _DEI_CONSOLIDATED})

# 連結を作る書類で単体（NonConsolidated）の値を採らない区分＝財務諸表の列（#896）。
# val の1株配当は有報の「主要な経営指標等」の提出会社（＝単体）の欄にしか載らず、nonfin の従業員数・
# 発行済株式数は会社単位の値なので外す（実物: トヨタ S100G1ZO の配当は NonConsolidatedMember だけ）。
_STATEMENT_SECTIONS = frozenset({"bs", "pl", "cf"})

# DEI `AccountingStandardsDEI` の表記 -> financial_records.accounting_standard（#859）。
# 表記は実物で確かめたものだけを置く（2026-10-09: E00317 S100YHJP=Japan GAAP、トヨタ S100Y8NY・
# S100WYZE・S100K3J3=IFRS、キヤノン S100XTLJ・S100YUDN=US GAAP。年度・半期・旧四半期で同じ）。
# 修正国際基準（JMIS）は DB に実例が見つからず表記を確かめられないので置かない＝未知として警告し NULL。
ACCOUNTING_STANDARDS = {"Japan GAAP": "JGAAP", "IFRS": "IFRS", "US GAAP": "US-GAAP"}
# EDINET が空欄に入れる印。値が無いのと同じに扱う（警告しない）。
_DEI_BLANK = "－"


def _match_capex_by_label(label) -> bool:
    """項目名（日本語ラベル）が設備投資（有形固定資産の取得による支出）に該当するか判定。

    例: "有形固定資産の取得による支出" → True
        "有形固定資産及び無形固定資産の取得による支出" → True
        "有形固定資産の売却による収入" → False（売却収入）
        "無形固定資産の取得による支出" → False（有形を含まない）
    """
    if not isinstance(label, str) or not label:  # NaN(float) は str でないため早期リターン
        return False
    if not any(kw in label for kw in CAPEX_LABEL_REQUIRE):
        return False
    if not any(kw in label for kw in CAPEX_LABEL_INCLUDE):
        return False
    if any(kw in label for kw in CAPEX_LABEL_EXCLUDE):
        return False
    return True


async def fetch_doc_list(client: httpx.AsyncClient, target_date: date) -> list:
    """その日の有価証券報告書（010/030000・secCode 有り）を返す。

    **失敗は握らず `EdinetAccessError` で送出する**（#577）。旧実装は `except Exception` で
    `[]` を返しており、「提出がゼロの日」と「取得に失敗した日」が呼び出し側から同一に見えた。
    連続失敗の打ち切り判断はループ側（`collect_doc_ids_for_period`）の仕事なので、
    単発失敗を許容するかどうかもそちらで決める。
    """
    url = f"{EDINET_BASE}/documents.json"
    params = {"date": target_date.isoformat(), "type": 2, "Subscription-Key": API_KEY}
    try:
        r = await client.get(url, params=params, timeout=30)
        r.raise_for_status()
        results = r.json().get("results") or []
    except Exception as e:
        # 例外文字列にはクエリ付き URL＝`Subscription-Key` が入る。必ず伏せる（#577）。
        raise EdinetAccessError(
            f"書類一覧取得失敗 {target_date}: {redact_secrets(f'{type(e).__name__}: {e}')}") from e
    return [d for d in results
            if d.get("ordinanceCode") == "010"
            and d.get("formCode") == "030000"
            and d.get("secCode")]


async def collect_doc_ids_for_period(client, start: date, end: date,
                                     edinet_codes: Optional[set] = None,
                                     max_companies: Optional[int] = None,
                                     on_progress: Optional[Callable] = None) -> list:
    docs = []
    seen_order: dict = {}  # edinet_code -> 発見順(0始まり)
    total_days = (end - start).days + 1
    cur = start
    day_idx = 0
    consecutive_failures = 0
    while cur <= end:
        day_idx += 1
        if on_progress:
            on_progress(day_idx, total_days,
                        f"[書類スキャン {day_idx}/{total_days}日] {cur}  累計 {len(seen_order)}社")
        try:
            daily = await fetch_doc_list(client, cur)
        except EdinetAccessError as e:
            # 単発の失敗は握って続行する（差分収集は翌日この日付を再スキャンする）。
            # ただし**連続**すると構造的な障害なので、窓ぶんを叩き切らずに送出する（#577）。
            consecutive_failures += 1
            log.warning(str(e))
            if consecutive_failures >= EDINET_MAX_CONSECUTIVE_FAILURES:
                raise EdinetAccessError(
                    f"書類一覧が連続で取得できない（{cur} まで走査・"
                    f"最後の理由: {e}）", consecutive_failures) from e
            await asyncio.sleep(RATE_SLEEP)
            cur += timedelta(days=1)
            continue
        consecutive_failures = 0
        matched = daily if edinet_codes is None else [d for d in daily if d.get("edinetCode") in edinet_codes]
        for d in matched:
            ec = d.get("edinetCode")
            if ec not in seen_order:
                seen_order[ec] = len(seen_order)
        docs.extend(matched)
        if matched:
            log.info(f"{cur} -> {len(matched)}件（累計 {len(seen_order)} 社）")
        await asyncio.sleep(RATE_SLEEP)
        cur += timedelta(days=1)

    # max_companies 指定時: 最初に発見した N 社の書類だけ返す（全期間スキャン済みなので両年分が含まれる）
    if max_companies and len(seen_order) > max_companies:
        top = {ec for ec, rank in seen_order.items() if rank < max_companies}
        docs = [d for d in docs if d.get("edinetCode") in top]
        log.info(f"max_companies={max_companies}: 先着{max_companies}社({len(docs)}件)に絞り込み")

    return docs


# ── XBRL 取得失敗の理由別集計（#630）─────────────────────────────────────────
# `fetch_xbrl_csv` は失敗を全部 `None` へ畳む（呼び出し側の分岐を増やさないための設計）。
# そのままだと「CSV 形式を持たない書類（恒久）」と「ネットワーク断（一時）」が区別できず、
# 再試行を止めてよいかも判断できない。**署名は変えずに run 単位で数える**——`fetch_xbrl_csv`
# は通期収集・半期収集・単社更新の3経路から呼ばれるため。形は `yahoo_http_stats()`（#556）と同じ。
_XBRL_FETCH_ERRORS: Optional[dict] = None

# EDINET は CSV 形式を持たない書類（`csvFlag='0'`＝外国会社等の HTML のみ提出）に対して、
# **HTTP 200 で ZIP ではない JSON 本文**（`{"metadata":{"status":"404",...}}`）を返す。
# raise_for_status を通り抜けて `zipfile.BadZipFile` に落ちるので、`badzip` は恒久的失敗が主。
XBRL_FETCH_REASONS = ("badzip", "no_csv", "oversize", "http", "other")


@contextmanager
def xbrl_fetch_stats():
    """この with の中で `fetch_xbrl_csv` が踏んだ失敗を理由別に数える。

    yield される dict は `{"badzip": n, "no_csv": n, "oversize": n, "http": n, "other": n}`。
    **入れ子にしない**（内側が外側の集計を奪う）。集計は「数える」だけで、判断は呼び出し側が持つ。
    """
    global _XBRL_FETCH_ERRORS
    prev = _XBRL_FETCH_ERRORS
    stats: dict = {k: 0 for k in XBRL_FETCH_REASONS}
    _XBRL_FETCH_ERRORS = stats
    try:
        yield stats
    finally:
        _XBRL_FETCH_ERRORS = prev


def _count_xbrl_fetch_failure(reason: str) -> None:
    """失敗を1つ数える。**未知の理由も必ず `other` として数える**（0 を「起きなかった」の意味に保つ）。"""
    if _XBRL_FETCH_ERRORS is None:
        return
    key = reason if reason in _XBRL_FETCH_ERRORS else "other"
    _XBRL_FETCH_ERRORS[key] += 1


def format_xbrl_fetch_stats(stats: dict) -> str:
    """ログ1行へ整形する。**0 のときも出す**（出ていないことが読めないと監視にならない）。"""
    return "XBRL取得失敗 " + " ".join(f"{k}={stats.get(k, 0)}" for k in XBRL_FETCH_REASONS)


async def fetch_xbrl_csv(client: httpx.AsyncClient, doc_id: str):
    url = f"{EDINET_BASE}/documents/{doc_id}"
    params = {"type": 5, "Subscription-Key": API_KEY}
    try:
        r = await client.get(url, params=params, timeout=60)
        r.raise_for_status()
        _ZIP_MAX_BYTES = 200 * 1024 * 1024  # 展開後200MB上限（ZIP爆弾対策）
        with zipfile.ZipFile(io.BytesIO(r.content)) as z:
            csv_files = [n for n in z.namelist() if n.endswith(".csv")]
            if not csv_files:
                _count_xbrl_fetch_failure("no_csv")
                return None
            total_uncompressed = sum(z.getinfo(n).file_size for n in z.namelist())
            if total_uncompressed > _ZIP_MAX_BYTES:
                log.warning(f"ZIPサイズ超過（{total_uncompressed // 1024 // 1024}MB）: {doc_id}")
                _count_xbrl_fetch_failure("oversize")
                return None
            # EDINET XBRL ZIP には概要ファイルと詳細（CF 明細等）の複数 CSV が存在する。
            # 最大ファイルだけでは CF 明細（capex 等）を取り逃がすため全 CSV を結合する。
            all_dfs = []
            for fname in csv_files:
                with z.open(fname) as f:
                    raw = f.read()
                try:
                    df_part = pd.read_csv(io.BytesIO(raw), encoding="utf-8", low_memory=False)
                except UnicodeDecodeError:
                    # EDINET の XBRL CSV は UTF-16 LE (BOM付き) + タブ区切りの場合がある
                    content = raw.decode("utf-16", errors="replace")
                    df_part = pd.read_csv(io.StringIO(content), sep="\t", low_memory=False)
                except Exception as e:
                    log.warning(f"XBRL CSVスキップ: {fname} / {e}")
                    continue
                if df_part is not None and not df_part.empty:
                    all_dfs.append(df_part)
        if not all_dfs:
            _count_xbrl_fetch_failure("no_csv")
            return None
        if len(all_dfs) == 1:
            return all_dfs[0]
        return pd.concat(all_dfs, ignore_index=True, sort=False)
    except zipfile.BadZipFile:
        # EDINET が CSV 形式を持たない書類へ返す JSON 本文（HTTP 200）もここへ落ちる（#630）。
        log.warning(f"ZIPエラー: {doc_id}")
        _count_xbrl_fetch_failure("badzip")
        return None
    except httpx.HTTPError as e:
        log.warning(f"XBRL取得失敗 {doc_id}: {redact_secrets(f'{type(e).__name__}: {e}')}")
        _count_xbrl_fetch_failure("http")
        return None
    except Exception as e:
        log.warning(f"XBRL取得失敗 {doc_id}: {redact_secrets(f'{type(e).__name__}: {e}')}")
        _count_xbrl_fetch_failure("other")
        return None


def _detect_xbrl_columns(df) -> dict:
    """XBRL CSV の列名マップ {element, context, value, label} を検出して返す"""
    col_map = {}
    for c in df.columns:
        if not isinstance(c, str):  # pd.concat 後に NaN 列名が混入する場合に備えたガード
            continue
        lc = c.lower()
        if "要素" in c or "element" in lc:          col_map["element"] = c
        elif "コンテキスト" in c or "context" in lc: col_map["context"] = c
        elif "項目名" in c or "label" in lc:          col_map["label"] = c   # 日本語標準ラベル（capex 照合用）
        elif "ユニット" in c or "unit" in lc:          col_map["unit"] = c    # USD / JPY 等（売上の同順位の比較・#1506）
        elif "値" in c and "id" not in lc:            col_map["value"] = c
    return col_map


def _col_as_str_list(df, col) -> list:
    """列を文字列リスト化する。NaN は空文字に正規化する。

    pandas 3.0 から `Series.astype(str)` は NaN を文字列 "nan" へ変換せず float の
    まま残すため、`.astype(str).tolist()` の結果に float NaN が混入する。これが
    後段の `"Prior" in ctx` / `kw in label` / `elem.split(":")` を TypeError で
    落とす（C2 補完で全件失敗の原因）。fillna("") で NaN を先に潰してから変換する。
    """
    return df[col].fillna("").astype(str).tolist()


def _scan_dei(pairs) -> dict:
    """(要素名, 値) の並びから DEI を1パスで抜く。CSV（_extract_dei）と raw 行（parse_raw_rows）共通。"""
    out: dict = {}
    for raw_elem, val in pairs:
        elem = raw_elem.split(":")[-1] if ":" in raw_elem else raw_elem
        if elem in _DEI_KEYS and elem not in out:
            out[elem] = str(val).strip()
            if len(out) == len(_DEI_KEYS):
                break
    return out


def _extract_dei(df) -> dict:
    """XBRL df から DEI のメタ（当期種別・当期末日・会計年度末日・会計基準・連結決算の有無）を1パスで抽出する。"""
    col_map = _detect_xbrl_columns(df)
    if not {"element", "value"}.issubset(col_map):
        return {}
    return _scan_dei(zip(_col_as_str_list(df, col_map["element"]),
                         _col_as_str_list(df, col_map["value"])))


def prepares_consolidated(dei: dict) -> Optional[bool]:
    """DEI の連結決算の有無。"true" -> True・"false" -> False・無い/読めない -> None（#896）。"""
    raw = (dei.get(_DEI_CONSOLIDATED) or "").strip().lower()
    return {"true": True, "false": False}.get(raw)


def accounting_standard_from_dei(dei: dict, doc_id: str = "") -> Optional[str]:
    """DEI の会計基準を `JGAAP` / `IFRS` / `US-GAAP` へ写す（#859）。

    要素が無い・空欄（`－`）は None。写し表に無い表記は推測で丸めず、警告して None
    （収集は止めない。現れたら表記を実物で確かめて `ACCOUNTING_STANDARDS` へ足す）。
    """
    raw = (dei.get(_DEI_STANDARD) or "").strip()
    if not raw or raw == _DEI_BLANK:
        return None
    std = ACCOUNTING_STANDARDS.get(raw)
    if std is None:
        log.warning(f"会計基準の表記が未知のため NULL にする: {raw!r} {doc_id}")
    return std


def accounting_standard_of(xbrl_df, doc_id: str = "") -> Optional[str]:
    """取得した書類から会計基準を読む。書類が無い（取得失敗）なら None。"""
    if xbrl_df is None or getattr(xbrl_df, "empty", True):
        return None
    return accounting_standard_from_dei(_extract_dei(xbrl_df), doc_id)


def df_to_raw_rows(df) -> list:
    """XBRL CSV DataFrame を [{element, context, value}, ...] に変換（raw 保存用）"""
    col_map = _detect_xbrl_columns(df)
    if not {"element", "value"}.issubset(col_map):
        return []
    # iterrows() は1行ごとに Series を生成して遅い。列を一括で list 化し zip で回す
    # （1書類あたり数千〜数万行になりうる収集ホットパス）。
    ctx_col  = col_map.get("context")
    elements = _col_as_str_list(df, col_map["element"])
    values   = _col_as_str_list(df, col_map["value"])
    contexts = (_col_as_str_list(df, ctx_col)
                if ctx_col and ctx_col in df.columns else [""] * len(df))
    rows = []
    for raw_elem, ctx, val in zip(elements, contexts, values):
        elem = raw_elem.split(":")[-1] if ":" in raw_elem else raw_elem
        rows.append({"element": elem, "context": ctx, "value": val})
    return rows


def _context_priority(ctx: str) -> int:
    """コンテキスト名から、同じ項目の値どうしの優先度を返す（大きいほど優先）。

    _apply_row / _collect_inventory_row 共通（式を書き写さない。#852 では2箇所に同じ穴があった）。

    - 3: 名前で連結を名乗り、単体でもメンバーでもない（旧形式の `CurrentYearConsolidatedDuration` 等）
    - 2: メンバー無し（現行の EDINET では連結総額がここ。`CurrentYearDuration` は Consolidated を含まない）
    - 1: 単体の総額（メンバーが `NonConsolidatedMember` だけ）。連結を作る書類の財務諸表の列では、単体の値は
      優先度以前に採らない（_drops_nonconsolidated・#896）
    - 0: そのほかのメンバー付き（セグメント別・株式種類別等。単体のセグメント `…NonConsolidatedMember_…Member` も）

    単体の総額をセグメントより上に置くのは #1488 から。単体だけの会社は全ての値を `NonConsolidatedMember` で
    載せ、セグメント別の値も `NonConsolidatedMember_<セグメント>Member` で並ぶ。同じ優先度だと先に来た行が勝つので、
    CSV の並びしだいでセグメント 1 つ分の値が総額に勝っていた（実物: サスメド S100Z4GF の事業収益・営業利益）。

    次元メンバーは全て "...Member" で終わる breakdown。"_Member" 限定だと "ReportableSegmentMember"
    （直前にアンダースコア無し）を取りこぼし、連結総額と同優先度で並んで CSV 順次第で上書きされる
    （従業員数で顕在化）。メンバーは名前に Consolidated を含んでも 2 にしない——
    `...ConsolidatedSubsidiariesReportableSegmentsMember` 等のセグメントが連結総額に勝ち、
    売上高がセグメント1つ分の値になっていた（#852・実測 E00317 / E05663）。
    """
    if "NonConsolidated" in ctx:
        return 1 if ctx.count("Member") == 1 else 0
    if "Member" in ctx:
        return 0
    return 3 if any(k in ctx for k in CONSOLIDATED_KEYS) else 2


# 文脈の優先度（_context_priority）が同じとき、同じ列の他のタグに負ける生タグ（#904）。
# 現行の有報は BS の行に加えて、注記（収益認識「顧客との契約から生じた債権」）の内訳にも同じタグ・
# 同じ文脈で数値を付ける。BS の「受取手形及び売掛金」「受取手形、売掛金及び契約資産」と注記の
# 「売掛金」が並び、CSV の並び順で値が決まっていた（標本 200件中 58件・実測 S100W4DK / S100W5BJ）。
# BS に「売掛金」だけを載せる会社（受取手形・契約資産と別建て）は他のタグが無いので従来どおり採る。
# `DepreciationExpenseOpeCFIFRS`（減価償却費だけ）は、無形資産の償却を別の行に分ける会社がある（日立建機
# S100YIBR: 682億＋償却 96億）。償却を含む合計のタグが同じ書類にあればそちらを採る（#1145）。
# 売上の列に #1468 で足した業種独特・経営指標等のタグ（`database.FinancialRecord.pl_revenue`）は、損益計算書の
# 売上のタグ（`NetSales` 等）を持たない社のためのもの。両方ある書類では損益計算書の値を採る（今ある社の売上を
# 置き換えない）。
# うち `_REVENUE_PARTIAL_TAGS` は売上の一部のことがあるので、同じ書類にほかの合計のタグがあれば、さらに負ける:
# 営業収入はコンビニでは営業総収入の内訳（ミニストップ S100Y4UH）、完成工事高は兼業事業の売上を含まない。
_REVENUE_PARTIAL_TAGS = frozenset({
    "OperatingRevenue2", "OperatingRevenue2SummaryOfBusinessResults",
    "NetSalesOfCompletedConstructionContractsSummaryOfBusinessResults",
})
_REVENUE_FALLBACK_TAGS = frozenset({
    "NetSalesSummaryOfBusinessResults", "OperatingRevenuesSummaryOfBusinessResults",
    "RevenueSummaryOfBusinessResults", "GrossOperatingRevenue", "GrossOperatingRevenueSummaryOfBusinessResults",
    "OperatingRevenueIFRS", "OperatingRevenueIFRSSummaryOfBusinessResults",
    "GrossSales", "GrossSalesKeyFinancialData", "BusinessRevenue", "BusinessRevenueKeyFinancialData",  # #1488
    # IFRS の「収益」は売上収益より広い合計のことがある（その他の収益などを含む）。売上収益のタグと同じ順位だと
    # 大きい方の規則で勝ってしまう（HOYA S100VW2P: 売上収益 8,660億・収益 8,858億・#1506）。収益しか無い社は従来どおり読む
    "Revenue2IFRS", "Revenue2IFRSSummaryOfBusinessResults",
}) | _REVENUE_PARTIAL_TAGS
_TAGS_LOSING_TIES = frozenset({"AccountsReceivableTrade", "DepreciationExpenseOpeCFIFRS"}) | _REVENUE_FALLBACK_TAGS


def _tag_rank(elem: str) -> int:
    """文脈の優先度が同じ値どうしの順位（大きいほど優先・#904）。_apply_row が使う。"""
    if elem in _REVENUE_PARTIAL_TAGS:
        return -1
    return 0 if elem in _TAGS_LOSING_TIES else 1


def _larger_revenue_ties(field: str, rank: tuple, val: float, held_rank, held: dict,
                         unit: str = "", held_unit: str = "") -> bool:
    """売上の総額どうしが同じ順位で並んだら、大きい方を採るか（#1495）。_apply_row が使う。

    経営指標等の営業収益（`OperatingRevenue1SummaryOfBusinessResults`）と損益計算書の売上高（`NetSales`）は
    文脈もタグの順位も同じで、従来は CSV で先に来た行が勝っていた。営業収益は売上高に営業収入を足した額
    （小売のハローズ S100VUO3: 2,107億 ＝ 売上高 2,048億 ＋ 営業収入 59億）なので、売上高より小さいことは無い。
    小さいのは提出者のタグの付け誤りで、大阪チタニウム S100W7ZO は営業利益 100.88億を営業収益のタグで
    載せていた（売上高 519.14億）。大きい方を採れば、どちらの場合も行の並びに依存しない。
    セグメント別の値（文脈の優先度 0）には当てはめない——セグメントどうしで大きい方を採っても総額にならない。

    単位（ユニットID）が違う値どうしは大きさで比べない（#1506）。外貨で報告する社は同じタグ・同じ文脈に円換算を
    並べる（三井海洋開発 S100U6YR: USD 1,877,747,000 と JPY 302,373,000,000）ので、大きい円の値が勝つとドルの
    ままのほかの列と単位が混ざる。単位が違えば円でない方（報告通貨）を採る＝行の並びに依存しない。
    円へは揃えず、外貨で報告する社を分析から外す（#1507・`database.FOREIGN_CURRENCY_REPORTERS`）。
    """
    if field != "revenue" or rank != held_rank or rank[0] < 1:
        return False
    if unit and held_unit and unit != held_unit:
        return held_unit == "JPY"
    return val > held[field]


def _drop_segment_only_revenue(result: dict, _priority: dict) -> None:
    """売上の候補がセグメント別の値（文脈の優先度 0）しか無ければ、売上を採らない（#1499）。

    優先度 0 の値どうしは CSV で先に来た行が勝つので、売上がセグメント 1 つ分になる。実物: あおぞら銀行
    S100YCRO は事業収益を報告セグメントの文脈にしか載せず、戦略投資ユニットの 617.54億が売上になっていた
    （報告セグメントの合計は 1,054.34億・銀行の売上は設計上 NULL）。総額（優先度 1 以上）が 1 つでもあれば変えない。
    """
    if _priority.get("pl_revenue", (-1,))[0] == 0:
        result["pl"].pop("revenue", None)
        _priority.pop("pl_revenue")


# ── 財務の通貨（#1528）─────────────────────────────────────────────────────
# 通貨のユニットID は 3 文字のコード。1 株あたり（JPYPerShares）・株数（shares）・比率（pure）は通貨として数えない。
_CURRENCY_UNIT = re.compile(r"[A-Z]{3}")


def _statement_currency(result: dict, _priority: dict) -> Optional[str]:
    """採った財務諸表の値（bs / pl / cf）に最も多い通貨。単位の無い書類は None（分からない）。

    書類の全行ではなく**採った値だけ**を数える。外貨の書類は同じ値の円換算を並べるので（ビート HD S100YW89 は
    USD 196 行・円換算 196 行）、全行で数えると決まらない。同数なら円でない方＝見落とすより知らせる側へ倒す。
    """
    units = Counter(
        unit for cat in _STATEMENT_SECTIONS for field in result[cat]
        if _CURRENCY_UNIT.fullmatch(unit := _priority.get(f"{cat}_{field}@unit", "")))
    if not units:
        return None
    return max(units, key=lambda u: (units[u], u != "JPY", u))


def _load_reporting_currencies(db) -> dict:
    """通貨の記録 `{社: {currency, period_end, doc_id, sec_code}}`。まだ無ければ空、壊れていれば例外（0 社と読ませない）。"""
    raw = get_setting(db, KEY_REPORTING_CURRENCIES)
    known = json.loads(raw)["companies"] if raw else {}
    if not isinstance(known, dict):
        raise ValueError("companies が辞書でない")
    return known


def note_reporting_currency(db, rec: dict) -> None:
    """書類の通貨を記録する（通期と半期の収集が `upsert_financial` の直後に呼ぶ・#1528）。

    残すのは、外貨の社・登録済みの社・既に記録のある社だけ（円の社は書かない）。古い期の書類で新しい記録を
    上書きしない。**見つけたその場でコミットする**——収集済みの書類は読み直さないので、途中で落ちると二度と
    気づけない。記録の失敗で財務の保存を巻き戻さないよう、溜まっている財務を先に確定する。
    """
    currency = rec.get("meta", {}).get("currency")
    if not currency:
        return
    ec, doc_id = rec["edinet_code"], rec.get("doc_id")
    try:
        known = _load_reporting_currencies(db)
    except (ValueError, KeyError, TypeError) as e:      # 記録の中身が壊れている。DB は正常なので rollback しない
        log.error(f"通貨の記録を読めない（財務の保存は続ける）: {ec}/{doc_id} {currency}: {type(e).__name__}: {e}")
        return
    if currency == "JPY" and ec not in known and ec not in FOREIGN_CURRENCY_REPORTERS:
        return
    period_end = str(rec.get("period_end") or "")
    if period_end < known.get(ec, {}).get("period_end", ""):
        return
    known[ec] = {"currency": currency, "period_end": period_end, "doc_id": doc_id,
                 "sec_code": rec.get("sec_code") or ""}
    db.commit()
    try:
        upsert_setting(db, KEY_REPORTING_CURRENCIES, json.dumps({"companies": known}, sort_keys=True))
    except SQLAlchemyError as e:
        _safe_rollback(db)
        log.error(f"通貨を記録できない（財務は保存済み）: {ec}/{doc_id} {currency}: {type(e).__name__}: {e}")


def reporting_currency_mismatches(db) -> dict:
    """通貨の記録と登録表 `FOREIGN_CURRENCY_REPORTERS` を比べる（登録の無い社は円とみなす・夜間に毎晩）。

    登録表を直せば次の晩に消える。**自動では登録しない**——誤って外すと、正しい社が順位から消える。
    """
    known = _load_reporting_currencies(db)
    hits = [{**r, "edinet_code": ec, "registered": FOREIGN_CURRENCY_REPORTERS.get(ec)}
            for ec, r in sorted(known.items())
            if r["currency"] != FOREIGN_CURRENCY_REPORTERS.get(ec, "JPY")]
    return {"hits": hits, "n_recorded": len(known)}


def reporting_currency_log_line(res: dict) -> str:
    """夜間ログの1行（`scripts/check_nightly_collect.py::RE_CURRENCY` が読む・#1528）。"""
    hits = res["hits"]
    line = f"財務の通貨が登録表と食い違う: {len(hits)}社（記録のある {res['n_recorded']}社と照合）"
    if not hits:
        return line
    examples = " / ".join(
        f"{h['edinet_code']}（{h['sec_code']}） 書類 {h['currency']}・登録 {h['registered'] or 'なし'} "
        f"{h['period_end']} {h['doc_id']}" for h in hits[:3])
    return (line + f"（例: {examples}）＝書類のユニットID を確かめ、外貨なら database.FOREIGN_CURRENCY_REPORTERS へ足し、"
            "円に戻った社なら行を消す（docs/GOTCHAS.md・#1528）")


def _outside_current_period(ctx: str) -> bool:
    """当期の値として採らないコンテキストか。_apply_row / _collect_inventory_row 共通（式を書き写さない）。

    - 前期比較（`Prior1YearDuration` / `Prior1YTDDuration` / `Prior1InterimDuration` 等）。
      当期を列挙せず `Prior*` を除外する方式なので、新式半期の `InterimDuration` も無改修で残る（#647）
    - 直近3か月の期間（`CurrentQuarterDuration`・旧形式の `CurrentQuarterConsolidatedDuration`）。
      旧様式の四半期報告書は同じ要素を半期累計（`CurrentYTDDuration`）と3か月の2つで並べ、
      優先度（`_context_priority`）が同じなので CSV の並び順で勝つ方が決まっていた（#871・実測 S100K3J3）。
      3か月しか無い項目は採らない（H1 行へ3か月分が入ると黙って誤る）。
      **時点（`CurrentQuarterInstant`＝半期末の残高）は Duration ではないので採る。**
    """
    if "Prior" in ctx and "CurrentYear" not in ctx:
        return True
    return "Quarter" in ctx and "Duration" in ctx


def _drops_nonconsolidated(ctx: str, cat: str, consolidated_doc: bool) -> bool:
    """連結を作る書類の、財務諸表の列の単体の値か（採らない）。_apply_row / _collect_inventory_row 共通（#896）。

    連結の値が無い列へ単体の値を優先度0で入れると、同じ行に連結と単体が混ざる（エラーは出ない）。
    US-GAAP の有報は連結の明細を標準タグで持たず、要約（売上高・純利益・総資産等）だけを載せるので、
    売上原価・販管費・営業利益・負債が単体の値になっていた（トヨタ 2019年度の営業利益率 4.4%＝単体の
    営業利益 ÷ 連結の売上高）。連結の値が無い列は「取れなかった」＝空欄にする。

    - 判定は書類単位（DEI の連結決算の有無・`prepares_consolidated`）。**単体だけの会社も全ての値を
      `NonConsolidatedMember` で載せる**（実物: E01033 S100W071）ので、context だけでは決められない。
      DEI が読めない書類（`consolidated_doc=False`）は従来どおり読む
    - `NonConsolidated` を含む context だけ。セグメント・株式種類のメンバーは単体ではない
    - 財務諸表の列（`_STATEMENT_SECTIONS`）だけ。1株配当・従業員数・発行済株式数は対象外
    """
    return consolidated_doc and cat in _STATEMENT_SECTIONS and "NonConsolidated" in ctx


# 有利子負債の列（bs のキー・#926 の D/E の分子）。IFRS の書類ではこれらに日本基準（jppfs_cor）のタグを
# 割り当てない（#944）。連結を作らない IFRS の社は、同じ書類に IFRS と日本基準の財務諸表を単体の文脈で
# 両方載せるので、`BorrowingsCLIFRS`（短期）と `CurrentPortionOfLongTermLoansPayable`（1年内返済の長期）に
# 同じ借入が入り、6列の和で二重に数える（実物: ベイカレント S100TI4B）。IFRS の行は短期・長期の2列が社債と
# 1年内返済分を含む前提で、残りの4列は空欄でなければならない（database.py の注記）。
# 列の唯一の源は database.INTEREST_BEARING_DEBT_COLUMNS（書き写さない・#926）。
_IFRS_DEBT_FIELDS = frozenset(c.removeprefix("bs_") for c in INTEREST_BEARING_DEBT_COLUMNS)


def _skips_jgaap_debt_tag(raw_elem: str, cat: str, field: str, ifrs_doc: bool) -> bool:
    """IFRS の書類の有利子負債の列へ、日本基準のタグを割り当てないか（#944）。"""
    return ifrs_doc and cat == "bs" and field in _IFRS_DEBT_FIELDS and raw_elem.startswith("jppfs_cor:")


def _demotes_jgaap_depreciation(raw_elem: str, cat: str, field: str, ifrs_doc: bool) -> bool:
    """IFRS の書類で、日本基準の減価償却費のタグを最下位の順位に落とすか（#1498）。

    連結を作らない IFRS の社は、同じ書類に IFRS と日本基準の財務諸表を単体の文脈で両方載せる（実物:
    ベイカレント S100TI4B は IFRS 2,415 百万円・日本基準 818 百万円）。文脈もタグの順位も同じなので、従来は
    CSV で先に来た行が勝ち、売上・利益は IFRS なのに減価償却費だけ日本基準になって EBITDA が混在した。
    有利子負債（#944）と違って読み飛ばさないのは、IFRS のタグを持たない書類で空欄にしないため
    （空欄だと da_intensity が欠け、M-2 / M-6 の予測から外れる）。IFRS のタグがあれば必ずそちらが勝つ。
    """
    return ifrs_doc and cat == "pl" and field == "depreciation" and raw_elem.startswith("jppfs_cor:")


def _lacks_consolidated_pl(pairs) -> bool:
    """当期の連結の損益の値が 1 つも無く、単体の損益の値はあるか（#1491）。`pairs` は (要素名, コンテキスト, 値) の並び。

    連結を作ると DEI で名乗る書類でも、期中に子会社を手放した社は連結の損益計算書を「－」で出し、損益と CF を
    単体の文脈にしか載せない（実物: 9262 シルバーライフ S100Z8TU。期末の連結の純資産は単体と同じ値）。
    #896 の規則のまま読むと損益と CF が全部空欄になるので、呼び出し側はこの書類を連結を作らない書類として読む。
    連結の値＝当期・メンバーも単体の文脈も付かない（`_context_priority` が 2 以上）・数値として読める行。
    単体の損益も無い書類（損益を載せない断片）は当てはめない＝従来どおり。
    """
    single = False
    for elem, ctx, val in pairs:
        if XBRL_MAP.get(elem, (None,))[0] != "pl" or _outside_current_period(ctx):
            continue
        prio = _context_priority(ctx)
        if prio == 0:
            continue
        try:
            float(str(val).replace(",", ""))
        except (ValueError, TypeError):
            continue
        if prio >= 2:
            return False
        single = True
    return single


def _apply_row(
    elem: str, ctx: str, val_raw, cat: str, field: str,
    result: dict, _priority: dict, apply_capex_sign: bool = False,
    consolidated_doc: bool = False, single_entity_doc: bool = False,
    drops_consolidated: bool = False, demoted: bool = False, unit: str = "",
) -> None:
    """共通フィルタ・優先度計算・結果反映。parse_raw_rows / parse_xbrl_csv の中核共通ロジック。

    当期外コンテキストのスキップ（_outside_current_period）・連結を作る書類の単体の値のスキップ
    （_drops_nonconsolidated）・OperatingRevenue1 非連結フィルタ・優先度計算（_context_priority、
    同じ優先度ではタグの順位 _tag_rank）・float 変換・priority 更新を担う。
    apply_capex_sign=True のとき capex を負値（支出＝アウトフロー）に統一する。
    """
    # 前期比較・直近3か月の値はスキップ。当期（通期・半期累計）のデータのみ処理する
    if _outside_current_period(ctx):
        return
    if _drops_nonconsolidated(ctx, cat, consolidated_doc):
        return
    # 連結の損益が無いので単体の書類として読む書類（#1491）は、財務諸表の列に連結の値を採らない（混在させない）
    if drops_consolidated and cat in _STATEMENT_SECTIONS and "NonConsolidated" not in ctx:
        return
    # OperatingRevenue1 系（営業収益）は連結のみ採用。金融持株会社は連結営業収益を持たず
    # 提出会社単体（NonConsolidatedMember）の営業収益しか無いため、非連結値を売上に誤採用しない。
    # ただし DEI が「連結なし」と明示した書類（`single_entity_doc`）は単体の値がその社の売上の全て
    # なので採る（#1468・実物: 松井証券 S100YFPS）。DEI が読めない書類は従来どおり採らない。
    if field == "revenue" and elem.startswith("OperatingRevenue1") and \
            (("NonConsolidated" in ctx and not single_entity_doc) or "_Member" in ctx):
        return
    priority = _context_priority(ctx)
    try:
        val = float(str(val_raw).replace(",", ""))
    except (ValueError, TypeError):
        return
    if apply_capex_sign and field == "capex":
        # capex は支出＝負（アウトフロー）で統一する（UI の符号ロバスト実装と整合）
        val = -abs(val)
    # 業種は XBRL から取れない（`section="meta"` の列は無い）。業種の源は `collector_master`
    # （JPX 上場会社一覧と EDINET コードリスト・#784）。
    key = f"{cat}_{field}"
    # demoted: IFRS の書類の日本基準の減価償却費（_demotes_jgaap_depreciation・#1498）。同じ文脈のどのタグにも負ける
    rank = (priority, -2 if demoted else _tag_rank(elem))
    unit_key = f"{key}@unit"   # 採った値の単位（売上の同順位の比較だけが読む・#1506）
    if rank > _priority.get(key, (-1, -1)) or _larger_revenue_ties(
            field, rank, val, _priority.get(key), result[cat], unit, _priority.get(unit_key, "")):
        result[cat][field] = val
        _priority[key] = rank
        _priority[unit_key] = unit


def _inventory_fallback(inv_parts: dict, result: dict) -> None:
    """aggregate Inventories 未取得時にサブ項目の合計を bs["inventory"] へ設定する。"""
    if result["bs"].get("inventory") is not None or not inv_parts:
        return
    total = 0.0
    found = False
    for group in _INVENTORY_GROUPS:
        for elem in group:
            if elem in inv_parts:
                total += inv_parts[elem]
                found = True
                break
    if found:
        result["bs"]["inventory"] = total


def _collect_inventory_row(elem: str, ctx: str, raw_value, inv_parts: dict, inv_prio: dict,
                           consolidated_doc: bool = False) -> None:
    """棚卸資産サブ項目を連結優先度付きで inv_parts へ集約する（in-place）。

    parse_raw_rows / parse_xbrl_csv 共通。当期外（_outside_current_period）と連結を作る書類の単体の値
    （_drops_nonconsolidated。合算先は bs の棚卸資産）は除外し、
    連結 > 単体(メンバー無し) > メンバー有り の優先度が高い値で上書きする。
    パース不能な値は無視する。
    """
    if _outside_current_period(ctx) or _drops_nonconsolidated(ctx, "bs", consolidated_doc):
        return
    prio = _context_priority(ctx)
    try:
        val = float(str(raw_value).replace(",", ""))
    except (ValueError, TypeError):
        return
    if prio > inv_prio.get(elem, -1):
        inv_parts[elem] = val
        inv_prio[elem] = prio


def parse_raw_rows(rows: list) -> dict:
    """[{element, context, value}, ...] から {bs, pl, cf, val, nonfin, meta} を抽出（再解析用）

    保存行の要素名は接頭辞を持たないので、IFRS の書類で日本基準の借入金タグを外す規則（#944）は
    効かない（`xbrl_raw_documents` は 2026-10 時点で 0 行。読み直すなら `parse_xbrl_csv` の経路で）。
    """
    result = {"bs": {}, "pl": {}, "cf": {}, "val": {}, "nonfin": {}, "meta": {}}
    _priority: dict = {}
    _inv_parts: dict = {}
    _inv_prio: dict = {}
    consolidated = prepares_consolidated(
        _scan_dei((row.get("element", ""), row.get("value", "")) for row in rows))
    consolidated_doc = consolidated is True
    single_entity_doc = consolidated is False
    drops_consolidated = False
    if consolidated_doc and _lacks_consolidated_pl(
            (row.get("element", ""), row.get("context", ""), row.get("value", "")) for row in rows):
        consolidated_doc, single_entity_doc, drops_consolidated = False, True, True   # #1491
    for row in rows:
        elem = row.get("element", "")
        category_field = XBRL_MAP.get(elem)
        if not category_field:
            if elem in _INVENTORY_SUB_ELEMS:
                _collect_inventory_row(
                    elem, row.get("context", ""), row.get("value", ""),
                    _inv_parts, _inv_prio, consolidated_doc,
                )
            continue
        cat, field = category_field
        ctx = row.get("context", "")
        _apply_row(elem, ctx, row.get("value", ""), cat, field, result, _priority,
                   consolidated_doc=consolidated_doc, single_entity_doc=single_entity_doc,
                   drops_consolidated=drops_consolidated)
    _inventory_fallback(_inv_parts, result)
    _drop_segment_only_revenue(result, _priority)
    return result


def parse_xbrl_csv(df, edinet_code: str, period_end: str, *,
                   nonconsolidated_fallback: bool = False) -> dict:
    """XBRL CSV の df から {bs, pl, cf, val, nonfin, meta} を抽出する（年度・半期・補完・取り直しの共通入口）。

    連結を作る書類（DEI）では財務諸表の列に単体の値を採らない（_drops_nonconsolidated・#896）。
    IFRS の書類では有利子負債の列に日本基準のタグを割り当てない（_skips_jgaap_debt_tag・#944）。
    IFRS の書類の日本基準の減価償却費は、同じ文脈のどのタグにも負ける（_demotes_jgaap_depreciation・#1498）。
    `nonconsolidated_fallback=True` はこの2つの規則を外した旧来の読み方で、規則で空欄になる列を既存行から
    消す差分を取るため（`scripts/refetch_financials --clear-nonconsolidated`）だけに使う。
    """
    result = {"bs": {}, "pl": {}, "cf": {}, "val": {}, "nonfin": {}, "meta": {}}
    if df is None or df.empty:
        return result
    df.columns = [c.strip() for c in df.columns]
    col_map = _detect_xbrl_columns(df)
    if not {"element", "value"}.issubset(col_map):
        return result

    dei = _extract_dei(df)
    consolidated_doc = (not nonconsolidated_fallback
                        and prepares_consolidated(dei) is True)
    # 連結を作らないと DEI が明示した書類（#1468）。旧来の読み方には効かせない（差分を取る基準を動かさない）
    single_entity_doc = (not nonconsolidated_fallback
                         and prepares_consolidated(dei) is False)
    # 旧来の読み方には効かせない: 効かせると二重に入った値が「消す列」（cleared_columns）として
    # 検出されず、`--clear-nonconsolidated` の取り直しで残る（#944）
    ifrs_doc = (not nonconsolidated_fallback
                and accounting_standard_from_dei(dei) == "IFRS")
    _priority: dict = {}
    _inv_parts: dict = {}
    _inv_prio: dict = {}
    label_col = col_map.get("label")

    # iterrows() は1行ごとに Series を生成して遅い。列を一括で list 化し zip で回す
    # （1書類あたり数千〜数万行になりうる収集ホットパス）。value は生のまま渡し、
    # 後段の _apply_row / _collect_inventory_row が float 変換する。
    ctx_col  = col_map.get("context")
    elements = _col_as_str_list(df, col_map["element"])
    values   = df[col_map["value"]].tolist()
    contexts = (_col_as_str_list(df, ctx_col)
                if ctx_col and ctx_col in df.columns else [""] * len(df))
    labels   = (_col_as_str_list(df, label_col)
                if label_col is not None and label_col in df.columns else [""] * len(df))
    unit_col = col_map.get("unit")
    units    = (_col_as_str_list(df, unit_col)
                if unit_col is not None and unit_col in df.columns else [""] * len(df))
    # 連結を名乗るのに当期の連結の損益が 1 つも無い書類は、連結を作らない書類として読む（#1491）
    drops_consolidated = False
    if consolidated_doc and _lacks_consolidated_pl(
            ((e.split(":")[-1] if ":" in e else e), c, v) for e, c, v in zip(elements, contexts, values)):
        consolidated_doc, single_entity_doc, drops_consolidated = False, True, True

    for raw_elem, ctx, val, label, unit in zip(elements, contexts, values, labels, units):
        elem = raw_elem.split(":")[-1] if ":" in raw_elem else raw_elem
        category_field = XBRL_MAP.get(elem)

        # 要素ID照合で外れた行は capex のラベル照合、次に棚卸資産サブ項目照合を試みる。
        if not category_field:
            if label_col is not None and _match_capex_by_label(label):
                category_field = ("cf", "capex")
            elif elem in _INVENTORY_SUB_ELEMS:
                _collect_inventory_row(elem, ctx, val, _inv_parts, _inv_prio, consolidated_doc)
                continue
            else:
                continue

        cat, field = category_field
        if _skips_jgaap_debt_tag(raw_elem, cat, field, ifrs_doc):
            continue
        _apply_row(elem, ctx, val, cat, field, result, _priority, apply_capex_sign=True,
                   consolidated_doc=consolidated_doc, single_entity_doc=single_entity_doc,
                   drops_consolidated=drops_consolidated,
                   demoted=_demotes_jgaap_depreciation(raw_elem, cat, field, ifrs_doc), unit=unit)

    _inventory_fallback(_inv_parts, result)
    if not nonconsolidated_fallback:
        # 旧来の読み方には効かせない: `--clear-nonconsolidated` がこの規則で空欄になる売上を数えて戻せるように
        _drop_segment_only_revenue(result, _priority)
    if currency := _statement_currency(result, _priority):
        result["meta"]["currency"] = currency
    return result


def calc_derived(rec: dict) -> dict:
    bs, pl, cf = rec.get("bs", {}), rec.get("pl", {}), rec.get("cf", {})
    rev   = pl.get("revenue", 0) or 0
    op    = pl.get("operating_profit", 0) or 0
    ord_p = pl.get("ordinary_profit", 0) or 0
    net   = pl.get("net_income", 0) or pl.get("net_income_attr", 0) or 0
    asset = bs.get("total_assets", 0) or 0
    eq    = bs.get("total_equity", 0) or bs.get("equity_parent", 0) or 0
    # 有利子負債（D/E の分子）は VIEW の interest_bearing_debt と同じ列を足す（構成要素の唯一の源は
    # database.INTEREST_BEARING_DEBT_COLUMNS・#926）。bs のキーは列名から接頭辞 bs_ を外した名前
    debt_keys = tuple(c.removeprefix("bs_") for c in INTEREST_BEARING_DEBT_COLUMNS)
    debt  = sum(bs.get(k, 0) or 0 for k in debt_keys)
    # 借入の行が無いのは無借金だからとして 0 で足すが、負債合計まで無ければ負債の側を観測していない
    # ので D/E を作らない（VIEW の de_ratio と同じ・#915）
    liab_seen = any(bs.get(k) is not None for k in debt_keys + ("total_liabilities",))
    # 銀行業・保険業は D/E を作らない（VIEW と同じ・#925）。収集の経路は業種を付ける前にここを呼ぶが、
    # derived は保存しない（読み手は VIEW）ので、効くのは業種を持った rec を渡したときだけ
    de_applies = rec.get("industry") not in DE_RATIO_EXCLUDED_INDUSTRIES
    ocf   = cf.get("operating_cf", 0) or 0
    # free_cf は cf セクションに置くことで upsert_financial が cf_free_cf 列に正しくマップする
    cf["free_cf"] = ocf + (cf.get("investing_cf", 0) or 0)
    # 営業外損益（純額）= 経常利益 - 営業利益。pl セクションに置くことで pl_ プレフィックスが付く
    if op and ord_p:
        pl["nonoperating_income"] = round(ord_p - op, 0)
    # EBITDA = 営業利益 + 減価償却費及び償却費（C2 で depreciation を収集。両方揃う時のみ算出）
    dep = pl.get("depreciation")
    if op and dep:
        pl["ebitda"] = round(op + dep, 0)
    # 清原達郎式ネットキャッシュ = 流動資産 + 投資有価証券×0.7 − 総負債
    # 投資有価証券が未取得の古いレコードは 0 として扱う（簡易NCAV式相当）。
    # 流動資産と総負債は片方でも無ければ作らない（片方を 0 とすると過大・過小に出る。VIEW と同じ・#915）。
    # derived は upsert_financial が破棄する（保存しない）。net_cash / nc_ratio は financial_metrics VIEW が都度計算する。
    ca   = bs.get("current_assets")
    inv  = bs.get("investment_securities", 0) or 0
    tl   = bs.get("total_liabilities")
    net_cash = ca + inv * 0.7 - tl if (ca is not None and tl is not None and (ca or tl)) else None
    rec["derived"] = {
        # 営業利益が取れない行は 0% ではなく空欄（VIEW の op_margin と同じ・#896）
        "op_margin":    round(op / rev * 100, 2) if rev and pl.get("operating_profit") is not None else None,
        "net_margin":   round(net / rev * 100, 2) if rev else None,
        "roe":          round(net / eq * 100, 2) if eq else None,
        "roa":          round(net / asset * 100, 2) if asset else None,
        "equity_ratio": round(eq / asset * 100, 2) if asset else None,
        "de_ratio":     round(debt / eq, 4) if eq and liab_seen and de_applies else None,
        "cf_ratio":     round(ocf / rev * 100, 2) if rev else None,
        "net_cash":     round(net_cash, 0) if net_cash is not None else None,
    }
    return rec


def _fill_persisted_derived(rec) -> None:
    """ORM の行の今の値から、実列へ保存する派生額のうち空欄のものだけを埋める（#1496）。

    補完の経路（`_refill_records_from_xbrl`）は `parse_xbrl_csv` の結果を空欄の列へ書き写すだけで
    `calc_derived` を通らない。そのままだと減価償却費だけが埋まって EBITDA が空欄に残る。
    条件と丸めは `calc_derived` と同じ（両方が 0 でないときだけ・`round(…, 0)`）。既存値は上書きしない
    （補完の経路は「空欄だけ書く」約束）。free_cf は CF 補完が自分で計算し直すのでここでは扱わない。
    """
    op = rec.pl_operating_profit
    dep = rec.pl_depreciation
    ord_p = rec.pl_ordinary_profit
    if rec.pl_ebitda is None and op and dep:
        rec.pl_ebitda = round(op + dep, 0)
    if rec.pl_nonoperating_income is None and op and ord_p:
        rec.pl_nonoperating_income = round(ord_p - op, 0)


async def _refill_records_from_xbrl(db, target_q, field_updater, *, label: str,
                                    limit: Optional[int] = None,
                                    sleep_sec: float = RATE_SLEEP, order: str = "desc",
                                    on_progress: Optional[Callable[[int, int, str], None]] = None) -> dict:
    """EDINET XBRL 再取得で NULL 列を補完する共通骨格（CF / PL・BS の refill が共用）。

    `target_q()` は対象レコードのフィルタ済みクエリを返す callable（targets 取得と
    remaining 集計の両方で呼ぶ）。列ごとの補完ロジックは `field_updater(rec, parsed) -> bool`
    に注入し、何か書き込めば True（=更新扱い）を返す。骨格（httpx セッション・enumerate
    ループ・on_progress・fetch→parse・100件ごと commit・例外処理・sleep）は共通。

    `order` は period_end の処理順（"desc"=新しい順 / "asc"=古い順）。limit 付き／途中
    中断（タイムアウト等）でも本命コホートを先に処理したい補完では "asc" を指定する。
    """
    period_order = FinancialRecord.period_end.asc() if order == "asc" else FinancialRecord.period_end.desc()
    q = target_q().order_by(period_order)
    if limit:
        q = q.limit(limit)
    targets = q.all()

    total = len(targets)
    log.info(f"  対象レコード: {total}件")
    if total == 0:
        return {"updated": 0, "skipped": 0, "failed": 0, "remaining": 0}

    updated = skipped = failed = 0

    async with httpx.AsyncClient(timeout=60) as client:
        for i, rec in enumerate(targets, 1):
            msg = f"[{label} {i}/{total}] {rec.company_name} {rec.period_end}"
            if on_progress:
                on_progress(i, total, msg)
            if i % PROGRESS_LOG_BATCH == 0:
                log.info(msg)

            try:
                df = await fetch_xbrl_csv(client, rec.doc_id)
                if df is None or df.empty:
                    skipped += 1
                    continue

                pe = rec.period_end
                period_end_str = pe.isoformat() if hasattr(pe, "isoformat") else str(pe) if pe else ""
                parsed = parse_xbrl_csv(df, rec.edinet_code, period_end_str)
                if field_updater(rec, parsed):
                    # 書いた列から作る派生額も同じ行で埋める（骨組みで呼ぶので補完の関数ごとの書き忘れが起きない）
                    _fill_persisted_derived(rec)
                    db.add(rec)
                    updated += 1
                else:
                    skipped += 1

                # 100件ごとに commit（長時間トランザクション対策）
                if updated % REPARSE_COMMIT_BATCH == 0 and updated > 0:
                    db.commit()

            except Exception as e:
                log.warning(f"  {label}失敗 {rec.edinet_code} {rec.doc_id}: {e}\n{traceback.format_exc()}")
                failed += 1

            await asyncio.sleep(sleep_sec)

    db.commit()

    # 残件数を集計（スケジュール実行の終了判定に使う）
    remaining = target_q().count()
    result = {"updated": updated, "skipped": skipped, "failed": failed, "remaining": remaining}
    log.info(f"{label} 完了: {result}")
    return result


async def refill_cf_from_xbrl(
    db,
    limit: int = 3000,
    capex_only: bool = False,
    missing_cf: bool = False,
    sleep_sec: float = 0.5,
    on_progress: Optional[Callable[[int, int, str], None]] = None,
) -> dict:
    """CF フィールドが NULL の既存レコードを EDINET XBRL から再取得して補完する。

    通常モード（capex_only=False, missing_cf=False）:
      対象 = cf_net_change_cash IS NULL かつ cf_operating_cf IS NOT NULL かつ doc_id IS NOT NULL
      net_change_cash は標準要素で充足率100%のため「未補完」マーカーとして使う。
      補完されると net_change_cash が埋まり対象から外れるため、繰り返し実行で自然終了する
      （capex を対象マーカーにすると、設備投資が存在しない企業を永久に再取得してしまう）。

    capex_only モード:
      対象 = cf_capex IS NULL かつ cf_net_change_cash IS NOT NULL かつ cf_operating_cf IS NOT NULL
      通常モードで net_change_cash 等は補完済みだが capex だけ未取得のレコード（ラベル照合追加前の
      旧バッチ分）を一度だけ補完する。手動ワンショット専用（スケジュールには載せない）。

    missing_cf モード:
      対象 = cf_operating_cf IS NULL かつ doc_id IS NOT NULL（＝CF が全 NULL）
      営業CFすら取得できていないレコード。IFRS決算の大企業（トヨタ等）が該当し、
      上記2モードは cf_operating_cf IS NOT NULL を前提とするため拾えなかった。
      XBRL_MAP への IFRS CF 要素追加（NetCash...IFRS / ...IFRSSummaryOfBusinessResults）と
      併用して埋める。営業CFが埋まれば対象から外れるため繰り返し実行で自然終了する。

    fetch_xbrl_csv の全 CSV concat + capex ラベル照合により capex/net_change_cash を補完する。
    """

    mode = "missing" if missing_cf else ("capex_only" if capex_only else "normal")
    log.info(f"refill_cf_from_xbrl 開始 (mode={mode}, limit={limit}, sleep={sleep_sec})")

    def _target_q():
        """モード別の対象レコードクエリ（targets 取得と remaining 集計で共用）。"""
        if missing_cf:
            return db.query(FinancialRecord).filter(
                FinancialRecord.cf_operating_cf.is_(None),
                FinancialRecord.doc_id.isnot(None),
            )
        q = db.query(FinancialRecord).filter(
            FinancialRecord.cf_operating_cf.isnot(None),
            FinancialRecord.doc_id.isnot(None),
        )
        if capex_only:
            return q.filter(
                FinancialRecord.cf_capex.is_(None),
                FinancialRecord.cf_net_change_cash.isnot(None),
            )
        return q.filter(FinancialRecord.cf_net_change_cash.is_(None))

    def _cf_updater(rec, parsed) -> bool:
        cf = parsed.get("cf", {})
        if not cf:
            return False
        changed = False
        # CF フィールドが NULL の場合のみ書き込む（既存値を保護）
        for field, col in [
            ("capex",           "cf_capex"),
            ("net_change_cash", "cf_net_change_cash"),
            ("investing_cf",    "cf_investing_cf"),
            ("operating_cf",    "cf_operating_cf"),
            ("financing_cf",    "cf_financing_cf"),
        ]:
            val = cf.get(field)
            if val is not None and getattr(rec, col) is None:
                setattr(rec, col, val)
                changed = True
        if changed:
            # free_cf = 営業CF + 投資CF
            if rec.cf_operating_cf is not None and rec.cf_investing_cf is not None:
                rec.cf_free_cf = rec.cf_operating_cf + rec.cf_investing_cf
        return changed

    return await _refill_records_from_xbrl(
        db, _target_q, _cf_updater, label="CF補完",
        limit=limit, sleep_sec=sleep_sec, on_progress=on_progress,
    )


async def refill_pl_bs_from_xbrl(
    db,
    limit: Optional[int] = None,
    sleep_sec: float = RATE_SLEEP,
    on_progress: Optional[Callable[[int, int, str], None]] = None,
) -> dict:
    """`bs_inventory` が NULL のレコードを EDINET XBRL から再取得し、
    NULL の PL/BS 列を一括補完する（既存値は上書きしない）。

    駆動マーカー = `bs_inventory IS NULL` かつ `doc_id IS NOT NULL`。棚卸資産が埋まると
    対象から外れるため、繰り返し実行で自然終了する（refill_cf_from_xbrl と同じ思想）。
    注意: 棚卸資産を持たない企業（金融・サービス等）は何度実行しても埋まらないため
    永続的な少数残件として残る（無害）。

    処理順は `order="asc"`（period_end 古い順）。NULL は主にパーサ修正前に収集した
    古いコホート（旧年度）に集中するため、古い順に処理することで limit 付き／タイムアウト
    時も本命の旧年度に着実に前進・再開できる（新しい順だと直近の正当 NULL=金融等で
    limit を浪費し旧年度に届かない）。

    タグ修正・パースロジック変更後の既存データ是正用。生タグはDBに保持しない
    （`xbrl_raw_documents` は容量制約で本番0行）ため `reparse_from_raw` は使えず
    再フェッチが必須。値は parse_xbrl_csv の連結優先ロジックで選ばれるため通常収集と
    同等の信頼性。CF は refill_cf_from_xbrl が担当するため対象外。
    """
    log.info(f"refill_pl_bs_from_xbrl 開始 (limit={limit}, sleep={sleep_sec})")

    def _target_q():
        return db.query(FinancialRecord).filter(
            FinancialRecord.bs_inventory.is_(None),
            FinancialRecord.doc_id.isnot(None),
        )

    def _pl_bs_updater(rec, parsed) -> bool:
        changed = False
        # NULL の PL/BS 列のみ書き込む（既存値を保護＝上書き禁止）
        for cat in ("pl", "bs"):
            for field, val in (parsed.get(cat) or {}).items():
                col = f"{cat}_{field}"
                if val is not None and hasattr(rec, col) and getattr(rec, col) is None:
                    setattr(rec, col, val)
                    changed = True
        return changed

    return await _refill_records_from_xbrl(
        db, _target_q, _pl_bs_updater, label="PL/BS補完",
        limit=limit, sleep_sec=sleep_sec, order="asc", on_progress=on_progress,
    )


async def refill_c2_from_xbrl(
    db,
    limit: Optional[int] = None,
    sleep_sec: float = RATE_SLEEP,
    on_progress: Optional[Callable[[int, int, str], None]] = None,
) -> dict:
    """`pl_depreciation` が NULL のレコードを EDINET XBRL から再取得し、
    C2 追加列（PL/BS/nonfin）を一括補完する（既存値は上書きしない）。

    駆動マーカー = `pl_depreciation IS NULL` かつ `doc_id IS NOT NULL`。
    C2 対象列: pl_depreciation / pl_rd_expenses / pl_extraordinary_income / pl_extraordinary_loss
               bs_ppe_total / bs_investments_other_assets / employees / issued_shares

    nonfin 列（employees / issued_shares）はプレフィックスなしで直接列にマップする。
    金融・サービス等で正当に pl_depreciation が取れない少数残件は永続的に残る（無害）。
    """
    log.info(f"refill_c2_from_xbrl 開始 (limit={limit}, sleep={sleep_sec})")

    def _target_q():
        return db.query(FinancialRecord).filter(
            FinancialRecord.pl_depreciation.is_(None),
            FinancialRecord.doc_id.isnot(None),
        )

    def _c2_updater(rec, parsed) -> bool:
        changed = False
        for cat in ("pl", "bs"):
            for field, val in (parsed.get(cat) or {}).items():
                col = f"{cat}_{field}"
                if val is not None and hasattr(rec, col) and getattr(rec, col) is None:
                    setattr(rec, col, val)
                    changed = True
        for field, val in (parsed.get("nonfin") or {}).items():
            if val is not None and hasattr(rec, field) and getattr(rec, field) is None:
                setattr(rec, field, val)
                changed = True
        return changed

    return await _refill_records_from_xbrl(
        db, _target_q, _c2_updater, label="C2補完",
        limit=limit, sleep_sec=sleep_sec, order="asc", on_progress=on_progress,
    )


async def refill_machinery_from_xbrl(
    db,
    limit: Optional[int] = None,
    sleep_sec: float = RATE_SLEEP,
    on_progress: Optional[Callable[[int, int, str], None]] = None,
) -> dict:
    """`bs_machinery` が NULL かつ `bs_ppe_total` が取得済みのレコードを EDINET XBRL
    から再取得し、bs_machinery を補完する（既存値は上書きしない）。

    駆動マーカー = `bs_machinery IS NULL AND bs_ppe_total IS NOT NULL AND doc_id IS NOT NULL`。
    MachineryAndVehiclesNet タグ追加後の既存データ是正用。金融・サービス等で機械装置を
    持たない企業は永続的に残るが無害（bs_ppe_total も NULL のため対象外）。
    """
    log.info(f"refill_machinery_from_xbrl 開始 (limit={limit}, sleep={sleep_sec})")

    def _target_q():
        return db.query(FinancialRecord).filter(
            FinancialRecord.bs_machinery.is_(None),
            FinancialRecord.bs_ppe_total.isnot(None),
            FinancialRecord.doc_id.isnot(None),
        )

    def _machinery_updater(rec, parsed) -> bool:
        changed = False
        for field, val in (parsed.get("bs") or {}).items():
            col = f"bs_{field}"
            if val is not None and hasattr(rec, col) and getattr(rec, col) is None:
                setattr(rec, col, val)
                changed = True
        return changed

    return await _refill_records_from_xbrl(
        db, _target_q, _machinery_updater, label="機械装置補完",
        limit=limit, sleep_sec=sleep_sec, order="asc", on_progress=on_progress,
    )


async def diagnose_cf_labels(db, limit: int = 20) -> dict:
    """診断モード: サンプル書類の CF 関連ファクト（要素ID・項目名・値）をログに出力する。

    capex のラベル照合パターンを実データで検証するために使う。
    cf_operating_cf IS NOT NULL のレコードから先着 limit 件をサンプリングし、
    項目名に固定資産/設備/取得/支出 を含む、または要素IDに Purchase/Property/Capital/
    Acquisition/Tangible を含むファクトを全て出力する。
    """

    KW_LABEL = ["固定資産", "設備", "取得", "支出", "購入"]
    KW_ELEM  = ["Purchase", "Property", "Capital", "Acquisition", "Tangible", "PaymentsFor"]

    targets = (
        db.query(FinancialRecord)
        .filter(
            FinancialRecord.cf_operating_cf.isnot(None),
            FinancialRecord.doc_id.isnot(None),
        )
        .order_by(FinancialRecord.period_end.desc())
        .limit(limit)
        .all()
    )
    log.info(f"diagnose_cf_labels: {len(targets)}件をサンプリング")

    found: dict = {}
    async with httpx.AsyncClient(timeout=60) as client:
        for rec in targets:
            df = await fetch_xbrl_csv(client, rec.doc_id)
            if df is None or df.empty:
                continue
            df.columns = [c.strip() for c in df.columns]
            col_map = _detect_xbrl_columns(df)
            ecol = col_map.get("element"); lcol = col_map.get("label"); vcol = col_map.get("value")
            if not ecol:
                continue
            log.info(f"--- {rec.company_name} ({rec.edinet_code}) {rec.period_end} doc={rec.doc_id} ---")
            log.info(f"    検出列: element={ecol}, label={lcol}, value={vcol}")
            for _, row in df.iterrows():
                raw_elem = str(row[ecol])
                elem = raw_elem.split(":")[-1] if ":" in raw_elem else raw_elem
                label = str(row.get(lcol, "")) if lcol else ""
                if any(k in label for k in KW_LABEL) or any(k in elem for k in KW_ELEM):
                    val = row.get(vcol, "") if vcol else ""
                    matched = "★capex一致" if _match_capex_by_label(label) else ""
                    log.info(f"    [{elem}] 「{label}」 = {val} {matched}")
                    found[elem] = label
            await asyncio.sleep(0.5)

    log.info(f"diagnose_cf_labels 完了: ユニーク要素 {len(found)}種")
    return found


async def reparse_from_raw(year: Optional[int] = None,
                            edinet_code: Optional[str] = None,
                            on_progress: Optional[Callable] = None,
                            cancel_check: Optional[Callable] = None):
    """xbrl_raw_documents の生データから financial_records を再構築する。
    EDINET への通信は行わないため Render Free プランでも実行可能。

    **BLOB は件数ぶん一度に載せない**（Issue #507）。旧実装は `db.query(XbrlRawDocument).all()`
    で `elements_gz`（gzip BLOB）を全件 materialize していた。この表は現在 0 行（#219 で
    `raw_xbrl_json` を落として以降、再取得元は EDINET 側）なので実害は出ていないが、
    再取得を始めた瞬間に BLOB × 全件がメモリへ載る。

    先に id だけを引き、BLOB は `REPARSE_FETCH_BATCH` 件ずつ取りに行く。`yield_per` を使わない
    のは、**ループ内で commit するとストリーミング中の結果カーソルが壊れる**ため
    （進捗を刻む以上 commit は消せない）。チャンクの区切りで commit → `expunge_all()` まで
    やらないと、identity map が処理済みの BLOB を掴んだままになりメモリが件数に比例する。
    """
    db = SessionLocal()
    try:
        q = db.query(XbrlRawDocument.id)
        if year:
            q = q.filter(extract('year', XbrlRawDocument.period_end) == year)
        if edinet_code:
            q = q.filter(XbrlRawDocument.edinet_code == edinet_code)
        doc_ids = [r[0] for r in q.order_by(XbrlRawDocument.period_end.desc()).all()]
        total = len(doc_ids)
        log.info(f"XBRL 再解析開始: {total} 書類")

        # 会社属性はループの外で1文にまとめる。旧実装は1書類ごとに
        # `db.query(Company).filter_by(...).first()` を出しており、書類数ぶん往復していた（#506 と同型）。
        companies = {
            row[0]: row[1:] for row in
            db.query(Company.edinet_code, Company.sec_code, Company.name, Company.industry).all()
        }

        i = 0
        for start in range(0, total, REPARSE_FETCH_BATCH):
            chunk = doc_ids[start:start + REPARSE_FETCH_BATCH]
            by_id = {d.id: d for d in
                     db.query(XbrlRawDocument).filter(XbrlRawDocument.id.in_(chunk)).all()}

            for doc_id in chunk:
                i += 1
                doc = by_id.get(doc_id)
                if doc is None:      # 走査中に消えた行。件数だけ進めて飛ばす
                    continue

                if cancel_check and cancel_check():
                    if on_progress:
                        on_progress(i, total, f"[停止] ユーザーによる停止（{i}/{total}件処理済み）")
                    db.commit()
                    return True

                rows   = unpack_elements(doc.elements_gz)
                parsed = parse_raw_rows(rows)
                if not any(parsed.get(cat) for cat in ("bs", "pl", "cf")):
                    continue

                rec = calc_derived(parsed)
                sec_code, co_name, co_industry = companies.get(doc.edinet_code, ("", "", ""))
                xbrl_industry = rec.get("meta", {}).get("industry_name", "")
                rec.update({
                    "edinet_code":  doc.edinet_code,
                    "sec_code":     sec_code or "",
                    "company_name": co_name or "",
                    "industry":     xbrl_industry or (co_industry or ""),
                    "year":         doc.period_end.year if doc.period_end else 0,
                    "period_end":   doc.period_end.isoformat() if doc.period_end else "",
                    "doc_id":       doc.doc_id,
                    "source":       "EDINET_XBRL",
                })
                upsert_financial(db, rec)

                if on_progress:
                    on_progress(i, total, f"[再解析 {i}/{total}] {doc.edinet_code} {doc.period_end}")

            db.commit()
            # チャンクぶんの BLOB を明示的に落とす保険。**これが無くても現状はメモリが
            # 件数に比例しない**——identity map は weak ref で、doc を書き換えていない限り
            # `by_id` の再代入だけで解放される（実測: expunge_all を潰しても identity map は
            # 空のまま）。効くのは、この関数が将来 doc を dirty にしたとき。Session が
            # `_dirty` で strong ref を持ち、黙って件数比例へ戻る。そのときの歯止め。
            db.expunge_all()
            log.info(f"再解析 commit ({i}/{total})")

        db.commit()
        log.info(f"再解析完了: {total} 書類")
    finally:
        db.close()
    return False


async def _phase_upsert_master(db, client, on_progress, max_companies) -> tuple:
    """Phase 1: EDINET から企業マスタを取得し DB に一括 Upsert する。
    (company_info, known_edinet, edinet_set) を返す。
    """
    companies_df = await fetch_edinet_code_list(client)
    master_total = len(companies_df)
    # 「`df_master` は常に全件」（CLAUDE.md の設計制約）を**実行時にも効かせる**（#577）。
    # 空でも upsert ループが 0 回回るだけで例外は出ず、以降の全 Phase が静かに no-op になる。
    # 2026-08-29 のホスト移設ではここを 0 社で通過し、バッチは exit=0 で成功を報告した。
    if master_total == 0:
        raise EdinetAccessError(
            "企業マスタが 0 社（EDINET から1社も取得できていない）。"
            "収集を続けても全 Phase が no-op になるので中止する")
    log.info(f"企業マスタをDBに保存中... ({master_total}社)")
    if on_progress:
        on_progress(0, master_total, f"[企業マスタ保存] {master_total}社をDBに登録中...")
    # iterrows() の二重走査を避け、to_dict('records') で1パスに統一
    # （upsert と company_info 構築を同一ループで行う）。
    records = companies_df.to_dict("records")
    company_info = {}
    # 3978 社の dirty を 1 トランザクションに溜めると Supabase が read-only
    # に切り替わるため、MASTER_COMMIT_BATCH 件ごとに commit + expire_all してトランザクションを短く保つ
    for i, row in enumerate(records):
        upsert_company(db, {
            "edinet_code":  row["edinet_code"],
            "sec_code":     row.get("sec_code", ""),
            "name":         row["company_name"],
            "industry":     row.get("industry", ""),
            "fiscal_month": int(row["fiscal_month"]) if str(row.get("fiscal_month", "")).isdigit() else None,
        })
        company_info[row["edinet_code"]] = {
            "company_name": row["company_name"],
            "industry":     row.get("industry", ""),
        }
        if (i + 1) % MASTER_COMMIT_BATCH == 0:
            db.commit()
            db.expire_all()
        if on_progress and (i + 1) % PROGRESS_REPORT_BATCH == 0:
            on_progress(i + 1, master_total, f"[企業マスタ保存] {i+1}/{master_total}社完了")
    db.commit()
    if on_progress:
        on_progress(master_total, master_total, f"[企業マスタ保存完了] {master_total}社")
    # 全件収集時は formCode=030000+secCode フィルタ（fetch_doc_list内）に委任し
    # 不完全なマスタリストで絞り込まない。max_companies 指定時のみ絞り込む。
    edinet_set = set(companies_df["edinet_code"].tolist()) if max_companies and not companies_df.empty else None
    known_edinet = set(company_info.keys())
    return company_info, known_edinet, edinet_set


def _phase_build_skip_ids(db, skip_existing: bool, skip_if_raw_exists: bool) -> set:
    """Phase 2: 差分スキップ対象の doc_id セットを DB から一括取得する。

    **どちらの分岐も表を丸ごと1列スキャンする**（`financial_records` は 50,478 行 / 68MB）。
    平時は数秒で終わるが、Supabase 側の I/O が遅い日には postgres ロール既定の
    `statement_timeout=2min` を踏む。2026-08-19 の実走（run 32185144206）が実例で、
    17分走った末にここで `QueryCanceled` を出して収集ごと落ちた。#470 の対策
    （ADR-0032 の `db_timeouts`）は `collector_prices.py` にしか入っておらず、
    **同じ死因を持つこの経路に届いていなかった**。

    引き上げは ADR-0032 の原則どおり**この文の実行中だけ**で、ロール既定は変えない。
    """
    if skip_existing:
        with db_timeouts(db, statement=HEAVY_STATEMENT_TIMEOUT):
            rows = db.query(FinancialRecord.doc_id).filter(FinancialRecord.doc_id.isnot(None)).all()
        ids = {r[0] for r in rows}
        log.info(f"差分収集モード: {len(ids)}件の収集済みdoc_idをスキップ対象として読み込み")
        return ids
    if skip_if_raw_exists:
        with db_timeouts(db, statement=HEAVY_STATEMENT_TIMEOUT):
            rows = db.query(XbrlRawDocument.doc_id).all()
        ids = {r[0] for r in rows}
        log.info(f"raw_skip モード: xbrl_raw_documents に保存済みの {len(ids)} 件をスキップ")
        return ids
    return set()


def _safe_rollback(db) -> None:
    """rollback 失敗（二次例外）でも収集ループを止めないための安全 rollback。"""
    try:
        db.rollback()
    except Exception as rollback_err:
        log.error(f"rollback失敗: {rollback_err}")


async def _phase_process_docs(db, client, all_docs: list,
                               company_info: dict, known_edinet: set,
                               existing_doc_ids: set, skip_existing: bool,
                               on_progress, cancel_check) -> tuple:
    """Phase 4: XBRL 取得→パース→DB 保存のメインループ。(skipped, cancelled) を返す。"""
    total   = len(all_docs)
    skipped = 0
    for i, doc in enumerate(all_docs):
        if cancel_check and cancel_check():
            if on_progress:
                on_progress(i, total, f"[停止] ユーザーによる停止（{i}/{total}件処理済み）")
            db.commit()
            log.info(f"収集をキャンセルしました（{i}/{total}件処理済み）")
            return skipped, True

        doc_id      = doc["docID"]
        edinet_code = doc["edinetCode"]
        sec_code    = (doc.get("secCode") or "")[:4]
        period_end  = doc.get("periodEnd") or ""
        filer_name  = doc.get("filerName") or company_info.get(edinet_code, {}).get("company_name", "")
        year        = int(period_end[:4]) if period_end else 0

        if skip_existing and doc_id in existing_doc_ids:
            skipped += 1
            if on_progress:
                on_progress(i + 1, total,
                            f"[{i+1}/{total}] スキップ（収集済み）: {filer_name} {period_end}")
            continue

        if on_progress:
            on_progress(i + 1, total, f"[{i+1}/{total}] {filer_name}({sec_code}) {period_end}")
        log.info(f"[{i+1}/{total}] {filer_name}({sec_code}) {period_end}")

        # 失敗種別の切り分け用に現在のフェーズを追跡する（fetch / parse / db）。
        phase = "master"
        try:
            if edinet_code not in known_edinet:
                upsert_company(db, {
                    "edinet_code": edinet_code, "sec_code": sec_code,
                    "name": filer_name, "industry": "",
                })
                db.flush()
                known_edinet.add(edinet_code)

            phase = "fetch"
            xbrl_df = await fetch_xbrl_csv(client, doc_id)
            await asyncio.sleep(RATE_SLEEP)

            # XBRL 全行を raw テーブルに保存（新指標追加時の再解析用）
            # xbrl_raw_documents への書き込みは即コミットしてロックを解放する
            # （financial_records との間でデッドロックが起きるのを防ぐため）
            phase = "db"
            if not SKIP_XBRL_RAW and xbrl_df is not None and not xbrl_df.empty:
                raw_rows = df_to_raw_rows(xbrl_df)
                if raw_rows:
                    upsert_xbrl_raw(db, doc_id, edinet_code, period_end, raw_rows)
                    db.commit()

            phase = "parse"
            raw = parse_xbrl_csv(xbrl_df, edinet_code, period_end)
            if not any(raw.get(cat) for cat in ("bs", "pl", "cf")):
                log.warning(f"財務データなし（スキップ）: {filer_name} {doc_id}")
                continue
            rec = calc_derived(raw)

            xbrl_industry   = rec.get("meta", {}).get("industry_name", "")
            master_industry = company_info.get(edinet_code, {}).get("industry", "")
            rec.update({
                "edinet_code":  edinet_code,
                "sec_code":     sec_code,
                "company_name": filer_name,
                "industry":     xbrl_industry or master_industry,
                "year":         year,
                "period_end":   period_end,
                "doc_id":       doc_id,
                "source":       "EDINET_XBRL",
                "accounting_standard": accounting_standard_of(xbrl_df, doc_id),
            })
            phase = "db"
            upsert_financial(db, rec)
            note_reporting_currency(db, rec)

            if (i + 1) % COLLECT_COMMIT_BATCH == 0:
                db.commit()
                log.info(f"DB commit ({COLLECT_COMMIT_BATCH}件)")
            if (i + 1) % COLLECT_SLEEP_BATCH == 0:
                await asyncio.sleep(BATCH_PAUSE)

        # 1社の失敗で収集全体を止めないフェイルソフト方針（個社スキップ＋種別別ログ）。
        except httpx.HTTPError as e:
            log.error(f"[取得失敗 phase={phase}] {edinet_code}/{doc_id} {filer_name}: "
                      f"{e.__class__.__name__}: {e}")
            _safe_rollback(db)
        except SQLAlchemyError as e:
            log.error(f"[DB保存失敗 phase={phase}] {edinet_code}/{doc_id} {filer_name}: "
                      f"{e.__class__.__name__}: {e}", exc_info=True)
            _safe_rollback(db)
        except Exception as e:
            log.error(f"[パース/処理失敗 phase={phase}] {edinet_code}/{doc_id} {filer_name}: "
                      f"{e.__class__.__name__}: {e}", exc_info=True)
            _safe_rollback(db)

    return skipped, False


def latest_settled_edinet_date(now_jst: datetime) -> date:
    """書類一覧が確定しているとみなせる最新の **JST 日付**（#476）。

    EDINET の提出受付は平日 9:00〜17:15。受付が終わっていれば当日ぶんの一覧は
    確定しているので、`EDINET_CUTOFF_JST` を過ぎていれば当日を、まだなら前日を返す。

    旧実装は `date.today() - 1日` ＝ **ランナーの UTC 日付**から引いていた。
    UTC 18:00 起動（JST 翌03:00）では `end` が JST の前々日まで下がり、**受付が
    終わって確定済みの JST 前日ぶんを丸ごと落としていた**（提出から反映まで約33時間）。
    定時実行を JST 17:17 へ移した（#476）ことで、当日提出ぶんが同じ晩に入る。

    締切間際の提出が一覧へ載るまでのラグで取りこぼしても、差分収集（`skip_existing`）が
    翌日に同じ日付を再スキャンするため欠落にはならない。取りすぎ側へ倒してある。
    """
    d = now_jst.date()
    return d if now_jst.time() >= EDINET_CUTOFF_JST else d - timedelta(days=1)


async def run_full_collection(db,
                              years_back: int = 5,
                              max_companies: Optional[int] = None,
                              on_progress: Optional[Callable] = None,
                              skip_existing: bool = False,
                              skip_if_raw_exists: bool = False,
                              cancel_check: Optional[Callable] = None):
    async with httpx.AsyncClient(timeout=60) as client:
        # Phase 1: 企業マスタ Upsert
        company_info, known_edinet, edinet_set = await _phase_upsert_master(
            db, client, on_progress, max_companies
        )

        # Phase 2: 差分スキップ集合の構築
        existing_doc_ids = _phase_build_skip_ids(db, skip_existing, skip_if_raw_exists)

        # Phase 3: 書類一覧スキャン。範囲は **JST** で決める（#476）。
        now_jst = datetime.now(JST)
        start   = date(now_jst.year - years_back, 1, 1)
        end     = latest_settled_edinet_date(now_jst)
        log.info(f"書類一覧収集: {start} ~ {end}（JST {now_jst:%Y-%m-%d %H:%M}）")
        if on_progress:
            on_progress(0, 1, f"[書類スキャン開始] {start} ～ {end}（{(end - start).days + 1}日分）")
        all_docs = await collect_doc_ids_for_period(
            client, start, end, edinet_set, max_companies=max_companies, on_progress=on_progress
        )
        log.info(f"対象書類数: {len(all_docs)}")
        # 母集団全体を走査したのに1件も無い＝収集経路が壊れている（#577）。健全時は
        # 4,700社規模が返るので誤検知しない。**`edinet_set` が指定された経路（`max_companies`
        # 指定・`refresh_company` の1社指定）はこの判定に入れない**——数社なら0件は正常であり、
        # 区別しないと誤爆する。`skip_existing` は Phase 4 の話で `all_docs` は絞る前の値。
        if edinet_set is None and not all_docs:
            raise EdinetAccessError(
                f"書類一覧が 0 件（{start} ~ {end} の {(end - start).days + 1}日を走査）。"
                "全件走査で1件も無いのは収集経路の異常なので中止する")

        # Phase 4: XBRL 取得 / パース / DB 保存
        skipped, cancelled = await _phase_process_docs(
            db, client, all_docs, company_info, known_edinet,
            existing_doc_ids, skip_existing, on_progress, cancel_check
        )
        if cancelled:
            return True
        db.commit()
        log.info(f"全収集完了（スキップ: {skipped}件 / 取得: {len(all_docs) - skipped}件）")

        # Phase 5: 業種補完（JPX 上場会社一覧から XBRL で取れない業種を補完）
        # **ここで送出しない**（#632）——この関数は `_pipeline_incremental._run_with_retry` の
        # 内側にあり、最後の1歩で raise すると XBRL 差分収集を丸ごと retry させてしまう。
        # 失敗は足跡（`jpx_industry_last_success`）が進まないことで watchdog に現れる。
        try:
            await update_industry_from_jpx(client, db, on_progress=on_progress)
        except JpxIndustryError as e:
            log.warning(f"業種補完をスキップ（収集は継続する）: {e}")
        # JPX に載らない上場社（地方単独上場等）の空欄を EDINET コードリストで埋め、会社の業種を
        # 空の財務行へ写す（#784）。**JPX の後に回す**——許す業種名は JPX が書いた名前だけ。
        # 失敗の扱いは JPX と同じ（足跡 `edinet_codelist_last_success` が進まないことで現れる）。
        try:
            await fill_industry_from_edinet_codelist(client, db, on_progress=on_progress)
        except EdinetCodelistError as e:
            log.warning(f"EDINET コードリストでの業種補完をスキップ（収集は継続する）: {e}")
    return False


async def refresh_company(edinet_code: str, years_back: int = 5,
                          on_progress: Optional[Callable] = None):
    db = SessionLocal()
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            today = date.today()
            start = date(today.year - years_back, 1, 1)
            docs  = await collect_doc_ids_for_period(client, start, today, {edinet_code})
            total = len(docs)
            for i, doc in enumerate(docs):
                if on_progress:
                    on_progress(i + 1, total, f"[{i+1}/{total}] リフレッシュ中...")
                xbrl_df = await fetch_xbrl_csv(client, doc["docID"])
                await asyncio.sleep(RATE_SLEEP)
                raw = parse_xbrl_csv(xbrl_df, edinet_code, doc.get("periodEnd", ""))
                rec = calc_derived(raw)
                xbrl_industry = rec.get("meta", {}).get("industry_name", "")
                rec.update({
                    "edinet_code":  edinet_code,
                    "sec_code":     (doc.get("secCode") or "")[:4],
                    "company_name": doc.get("filerName", ""),
                    "industry":     xbrl_industry,
                    "year":         int(doc.get("periodEnd", "0000")[:4]),
                    "period_end":   doc.get("periodEnd", ""),
                    "doc_id":       doc["docID"],
                    "source":       "EDINET_XBRL",
                    "accounting_standard": accounting_standard_of(xbrl_df, doc["docID"]),
                })
                upsert_financial(db, rec)
            db.commit()
            log.info(f"{edinet_code}: {len(docs)}件更新完了")
    finally:
        db.close()
