"""証券会社（SBI 証券）の「保有証券一覧」CSV と優待一覧を読む純関数（database を import しない）。

`scripts/holdings_report.py`（口座別レポート）と `plugins/sell_ranking.py`（売り候補ランキングの入力欄）が
共有する。本番コード（plugins）から `scripts/` を import しないため、読み取りだけをここへ置いた。

書き出しは cp932 で、区分ごと（株式／投資信託 × 特定・NISA 等）に「合計」と「明細」が並ぶ。読むときに
照合するもの（黙って捨てない）: 区分の見出しが既知・列名の行が既知の並び・明細ごとに 評価額 − 取得金額 =
評価損益・区分ごとに明細の和 = 合計の行。形が違えば `HoldingsCsvError`。

リポジトリは PUBLIC。実際の保有をコード・テスト・文書へ書き写さない（テストの値は作り物）。
"""
from __future__ import annotations

import csv
import io
import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Mapping, Optional

from portfolio_ledger import normalize_sec_code

# ── 口座と区分 ────────────────────────────────────────────────────────────────
ACCOUNT_TAXABLE = "taxable"
ACCOUNT_GENERAL = "general"
ACCOUNT_NISA_GROWTH = "nisa_growth"
ACCOUNT_NISA_TSUMITATE = "nisa_tsumitate"
ACCOUNT_OLD_NISA = "old_nisa"
ACCOUNT_ORDER = (ACCOUNT_TAXABLE, ACCOUNT_GENERAL, ACCOUNT_NISA_GROWTH, ACCOUNT_NISA_TSUMITATE,
                 ACCOUNT_OLD_NISA)
ACCOUNT_NAMES = {
    ACCOUNT_TAXABLE: "特定口座",
    ACCOUNT_GENERAL: "一般口座",
    ACCOUNT_NISA_GROWTH: "新NISA 成長投資枠",
    ACCOUNT_NISA_TSUMITATE: "新NISA つみたて投資枠",
    ACCOUNT_OLD_NISA: "旧NISA",
}
TAXABLE_ACCOUNTS = (ACCOUNT_TAXABLE, ACCOUNT_GENERAL)
NISA_ACCOUNTS = (ACCOUNT_NISA_GROWTH, ACCOUNT_NISA_TSUMITATE)
# CSV の区分見出しの括弧の中（投信は先頭の `金額/` `口数/` を外したもの）→ 口座
ACCOUNT_OF_LABEL = {
    "特定預り": ACCOUNT_TAXABLE,
    "一般預り": ACCOUNT_GENERAL,
    "NISA預り（成長投資枠）": ACCOUNT_NISA_GROWTH,
    "NISA預り（つみたて投資枠）": ACCOUNT_NISA_TSUMITATE,
    "旧NISA預り": ACCOUNT_OLD_NISA,
}
FUND_UNITS = ("金額", "口数")

KIND_STOCK, KIND_FUND = "stock", "fund"
KIND_OF_HEAD = {"株式": KIND_STOCK, "投資信託": KIND_FUND}

TITLE = "保有証券一覧"
STOCK_COLUMNS = ("銘柄コード", "銘柄名称", "保有株数", "売却注文中", "取得単価", "現在値", "取得金額",
                 "評価額", "評価損益")
FUND_COLUMNS = ("ファンド名", "保有口数", "売却注文中", "取得単価", "基準価額", "取得金額", "評価額",
                "評価損益", "分配金受取方法")
TOTAL_COLUMNS = ("評価額合計", "評価損益合計")
# 区分の見出し: `株式（特定預り）` / `投資信託（金額/NISA預り（成長投資枠））合計` など（括弧は全角）
_HEAD = re.compile(r"^(株式|投資信託)（(.+)）(合計)?$")


# ── 優待一覧（`.portfolio/yutai.csv`・UTF-8） ─────────────────────────────────
YUTAI_YES, YUTAI_NO, YUTAI_UNKNOWN = "あり", "なし", "不明"
YUTAI_STATUSES = (YUTAI_YES, YUTAI_NO, YUTAI_UNKNOWN)
YUTAI_REQUIRED = ("code", "has_yutai")
YUTAI_COLUMNS = ("code", "name", "has_yutai", "min_shares", "record_months", "content", "est_value_yen",
                 "source_url", "checked_on", "confirmed")


class HoldingsCsvError(ValueError):
    """CSV・優待一覧が読めない、または照合に合わない。"""


# ── 純関数ブロック（database を import しない） ──────────────────────────────

@dataclass(frozen=True)
class Holding:
    account: str
    kind: str                 # KIND_STOCK（株式の欄）/ KIND_FUND（投資信託の欄）
    code: Optional[str]       # 証券コード（投信は None）
    name: str                 # NFKC で全角英数をそろえた名前
    quantity: float           # 株数・口数
    avg_cost: float           # 取得単価（投信は 1 万口あたり）
    price: float              # 現在値・基準価額
    cost: int                 # 取得金額
    value: int                # 評価額
    pnl: int                  # 評価損益

    @property
    def key(self) -> str:
        """口座をまたいで同じ銘柄・同じ投信をまとめる鍵。"""
        return self.code if self.code else f"fund:{self.name}"


@dataclass(frozen=True)
class ParsedHoldings:
    holdings: tuple
    totals: Mapping           # {(kind, account): (評価額合計, 評価損益合計)}


@dataclass(frozen=True)
class Yutai:
    code: str
    name: str
    status: str               # あり / なし / 不明
    min_shares: Optional[float]
    record_months: str
    content: str
    est_value_yen: Optional[int]
    source_url: str
    checked_on: str
    confirmed: bool           # 利用者が確かめた（confirmed 列が空でない）


def _nfkc(s: str) -> str:
    return unicodedata.normalize("NFKC", s).strip()


def _decimal(raw: str, what: str) -> Decimal:
    s = raw.strip().replace(",", "")
    try:
        return Decimal(s)
    except InvalidOperation:
        raise HoldingsCsvError(f"{what} が数値でない: {raw!r}") from None


def _int(raw: str, what: str) -> int:
    v = _decimal(raw, what)
    if v != v.to_integral_value():
        raise HoldingsCsvError(f"{what} が整数でない: {raw!r}")
    return int(v)


def _float(raw: str, what: str) -> float:
    return float(_decimal(raw, what))


def _section(m: re.Match, line_no: int) -> tuple:
    kind = KIND_OF_HEAD[m.group(1)]
    label = m.group(2)
    if kind == KIND_FUND:
        unit, sep, rest = label.partition("/")
        if not sep or unit not in FUND_UNITS:
            raise HoldingsCsvError(f"{line_no} 行目: 投資信託の区分 {m.group(0)!r} の形を知らない")
        label = rest
    account = ACCOUNT_OF_LABEL.get(label)
    if account is None:
        raise HoldingsCsvError(f"{line_no} 行目: 知らない口座の区分 {m.group(0)!r}（{sorted(ACCOUNT_OF_LABEL)}）")
    return kind, account, bool(m.group(3))


def _is_heading(row: list) -> bool:
    return len(row) == 1 and (row[0] == TITLE or bool(_HEAD.match(row[0])))


def _expect_columns(rows: list, i: int, columns: tuple, where: str) -> None:
    got = tuple(rows[i]) if i < len(rows) else ()
    if got != columns:
        raise HoldingsCsvError(f"{where}: 列名の行が {got!r}（期待は {columns!r}）")


def _holding(row: list, kind: str, account: str, where: str) -> Holding:
    columns = STOCK_COLUMNS if kind == KIND_STOCK else FUND_COLUMNS
    if len(row) != len(columns):
        raise HoldingsCsvError(f"{where}: 明細の列の数が {len(row)}（列名は {len(columns)}）: {row[:2]!r}")
    c = dict(zip(columns, row))
    if kind == KIND_STOCK:
        try:
            code = normalize_sec_code(c["銘柄コード"])
        except ValueError as e:
            raise HoldingsCsvError(f"{where}: {e}") from None
        name, qty_raw, price_raw = c["銘柄名称"], c["保有株数"], c["現在値"]
    else:
        code, name, price_raw = None, c["ファンド名"], c["基準価額"]
        qty_raw = c["保有口数"].removesuffix("口")
    h = Holding(
        account=account, kind=kind, code=code, name=_nfkc(name),
        quantity=_float(qty_raw, f"{where} の数量"),
        avg_cost=_float(c["取得単価"], f"{where} の取得単価"),
        price=_float(price_raw, f"{where} の現在値"),
        cost=_int(c["取得金額"], f"{where} の取得金額"),
        value=_int(c["評価額"], f"{where} の評価額"),
        pnl=_int(c["評価損益"], f"{where} の評価損益"),
    )
    if h.value - h.cost != h.pnl:
        raise HoldingsCsvError(f"{where}: {h.name} の 評価額 {h.value} − 取得金額 {h.cost} ≠ 評価損益 {h.pnl}")
    return h


def looks_like_sbi_holdings(text: str) -> bool:
    """先頭の非空行が「保有証券一覧」か区分の見出し（`株式（特定預り）` 等）なら True。

    売り候補ランキングの入力欄が、貼られた文字列を従来の 1 行形式と見分けるのに使う。
    """
    for line in (text or "").lstrip("﻿").splitlines():
        s = line.strip().strip('"').strip()
        if s:
            return s == TITLE or bool(_HEAD.match(s))
    return False


def parse_holdings_csv(data: bytes) -> ParsedHoldings:
    """保有証券一覧の書き出し（cp932 のバイト列）を読む。形が違う・合計が合わないときは HoldingsCsvError。"""
    try:
        text = data.decode("cp932")
    except UnicodeDecodeError as e:
        raise HoldingsCsvError(f"cp932 として読めない（{e}）") from None
    return parse_holdings_csv_text(text)


def parse_holdings_csv_text(text: str) -> ParsedHoldings:
    """保有証券一覧を文字列で読む（画面の入力欄へ貼られたもの・デコード済み）。照合は bytes 版と同じ。"""
    rows = [[c.strip() for c in r] for r in csv.reader(io.StringIO(text.lstrip("﻿")))]
    rows = [r for r in rows if any(r)]          # 空行は区切りでしかない
    holdings: list = []
    totals: dict = {}
    details: set = set()
    i = 0
    while i < len(rows):
        row = rows[i]
        line_no = i + 1
        if len(row) == 1 and row[0] == TITLE:
            i += 1
            continue
        m = _HEAD.match(row[0]) if len(row) == 1 else None
        if m is None:
            raise HoldingsCsvError(f"{line_no} 行目（空行を除く）: 区分の見出しのはずの行が {row[:3]!r}")
        kind, account, is_total = _section(m, line_no)
        key = (kind, account)
        where = m.group(0)
        i += 1
        if is_total:
            _expect_columns(rows, i, TOTAL_COLUMNS, where)
            i += 1
            vals = rows[i] if i < len(rows) else []
            if len(vals) != len(TOTAL_COLUMNS) or key in totals:
                raise HoldingsCsvError(f"{where}: 合計の行が無い・重複している（{vals!r}）")
            totals[key] = (_int(vals[0], f"{where} の評価額合計"), _int(vals[1], f"{where} の評価損益合計"))
            i += 1
            continue
        _expect_columns(rows, i, STOCK_COLUMNS if kind == KIND_STOCK else FUND_COLUMNS, where)
        i += 1
        if key in details:
            raise HoldingsCsvError(f"{where}: 明細の区分が 2 回出てきた")
        details.add(key)
        while i < len(rows) and not _is_heading(rows[i]):
            holdings.append(_holding(rows[i], kind, account, where))
            i += 1
    for key in sorted(details | set(totals)):
        name = f"{'株式' if key[0] == KIND_STOCK else '投資信託'}（{ACCOUNT_NAMES[key[1]]}）"
        if key not in totals or key not in details:
            raise HoldingsCsvError(f"{name}: 合計と明細の片方しか無い")
        got = (sum(h.value for h in holdings if (h.kind, h.account) == key),
               sum(h.pnl for h in holdings if (h.kind, h.account) == key))
        if got != totals[key]:
            raise HoldingsCsvError(f"{name}: 明細の和（評価額 {got[0]}・評価損益 {got[1]}）が合計の行 {totals[key]} と違う")
    if not holdings:
        raise HoldingsCsvError("保有の明細が 1 行も無い")
    return ParsedHoldings(holdings=tuple(holdings), totals=totals)


def _opt_float(raw: Optional[str], what: str) -> Optional[float]:
    s = (raw or "").strip()
    return _float(s, what) if s else None


def _opt_int(raw: Optional[str], what: str) -> Optional[int]:
    s = (raw or "").strip()
    return _int(s, what) if s else None


def parse_yutai_csv(text: str) -> dict:
    """優待一覧（UTF-8・BOM 可）を `{証券コード: Yutai}` にする。"""
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    missing = [c for c in YUTAI_REQUIRED if c not in (reader.fieldnames or [])]
    if missing:
        raise HoldingsCsvError(f"優待一覧に列 {missing} が無い（列: {YUTAI_COLUMNS}）")
    out: dict = {}
    for n, r in enumerate(reader, start=2):
        where = f"優待一覧の {n} 行目"
        try:
            code = normalize_sec_code(r["code"])
        except ValueError as e:
            raise HoldingsCsvError(f"{where}: {e}") from None
        status = (r["has_yutai"] or "").strip()
        if status not in YUTAI_STATUSES:
            raise HoldingsCsvError(f"{where}: has_yutai は {YUTAI_STATUSES} のどれか（{status!r}）")
        if code in out:
            raise HoldingsCsvError(f"{where}: {code} が 2 回出てきた")
        out[code] = Yutai(
            code=code, name=(r.get("name") or "").strip(), status=status,
            min_shares=_opt_float(r.get("min_shares"), f"{where} の min_shares"),
            record_months=(r.get("record_months") or "").strip(),
            content=(r.get("content") or "").strip(),
            est_value_yen=_opt_int(r.get("est_value_yen"), f"{where} の est_value_yen"),
            source_url=(r.get("source_url") or "").strip(),
            checked_on=(r.get("checked_on") or "").strip(),
            confirmed=bool((r.get("confirmed") or "").strip()),
        )
    return out
