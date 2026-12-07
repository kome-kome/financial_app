"""DB の表どうしの関係の正本（DB 画面の ER 図と `docs/ARCHITECTURE.md` §3 の mermaid が読む）。

関係は 3 種類ある。

- ``fk``: 外部キー制約。ORM（`database.Base.metadata`）から導出し、ここには書かない
- ``ref``: 制約は無いが、キーで相手の行を指す論理参照。`LOGICAL_RELATIONS` に手で書く
- ``derived``: 他の表の行から作る合成（`ttm_financial_records`）。`LOGICAL_RELATIONS` に手で書く

VIEW の材料（``view``）は `view_sources()` が VIEW の SQL から取り出す。

多重度は制約から導出する（`derive_cardinality`）。実態が制約と違う行だけ `LogicalRelation` に
上書きを書き、理由をコメントに残す。

**`edinet_code` を持つ表を足したら、外部キーを張るか `LOGICAL_RELATIONS` へ 1 行足す**
（`tests/test_schema_relations.py` が照合する。忘れると図に線が出ない）。

純関数で DB に接続しない。読み手は `routers/market.py`（`/api/db/relations`）とテストだけで、
バッチは import しない。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import Table, UniqueConstraint

import database

# ── 種類と多重度 ────────────────────────────────────────────────────────────

FK, REF, DERIVED, VIEW = "fk", "ref", "derived", "view"

# 多重度（IE 記法の線の端の 4 種）。
# card_from: 先の表の 1 行に対して、元の表が何行あるか（元の表の側の端に描く）
# card_to:   元の表の 1 行に対して、先の表が何行あるか（先の表の側の端に描く）
ONE, ZERO_OR_ONE, ZERO_OR_MANY, ONE_OR_MANY = "1", "0..1", "0..N", "1..N"
CARDINALITIES = (ONE, ZERO_OR_ONE, ZERO_OR_MANY, ONE_OR_MANY)

# 外部キーの説明（無い外部キーは説明なしで出る）
FK_LABELS: dict[str, str] = {
    "financial_records":    "1社 → 複数年度の財務データ",
    "stock_price_daily":    "1社 → 直近6か月の日次終値",
    "stock_price_weekly":   "1社 → 全履歴の週次終値",
    "statement_disclosure": "1社 → 複数回の会社予想開示",
}


@dataclass(frozen=True)
class LogicalRelation:
    """外部キー制約の無い関係 1 本（元の表の列 → 先の表の列）。"""
    from_table: str
    from_columns: tuple[str, ...]
    to_table: str
    to_columns: tuple[str, ...]
    kind: str                      # REF / DERIVED
    label: str
    card_from: str | None = None   # 導出値を上書きするときだけ（理由はコメントへ）
    card_to: str | None = None


@dataclass(frozen=True)
class Relation:
    """多重度まで決まった関係 1 本（API と設計書の照合が読む形）。"""
    from_table: str
    from_columns: tuple[str, ...]
    to_table: str
    to_columns: tuple[str, ...]
    kind: str
    label: str
    card_from: str
    card_to: str


def _company_ref(table: str, label: str) -> LogicalRelation:
    return LogicalRelation(table, ("edinet_code",), "companies", ("edinet_code",), REF, label)


LOGICAL_RELATIONS: tuple[LogicalRelation, ...] = (
    # ── 財務の行を指すもの ──
    # sector_ols が financial_records の通期行のキーで書き（plugins/sector_ols.py の persist）、
    # financial_metrics VIEW が 3 列で結合する（sql/financial_metrics_view.sql の LEFT JOIN regression_results）。
    LogicalRelation("regression_results", ("edinet_code", "year", "period_end"),
                    "financial_records", ("edinet_code", "year", "period_end"), REF,
                    "通期の行ごとの予測時価総額と乖離率"),
    # 通期の行ごとの補正係数 F（F と遅れが全部 1.0 の行は書かない・corporate_actions.py）。
    # VIEW が (edinet_code, year) で結合する。financial_records 側は H1 の行も同じ (edinet_code, year) を
    # 持つが、指すのは通期の行だけなので先の側は「ちょうど 1」。
    LogicalRelation("split_adjustment_factors", ("edinet_code", "year"),
                    "financial_records", ("edinet_code", "year"), REF,
                    "通期の行ごとの分割補正係数（歪んだ行だけ）"),
    # 収集が同じ doc_id を両表へ書き（collector_financials.py の upsert_xbrl_raw と upsert_financial）、
    # 再解析は原本から doc_id 付きで財務の行を作り直す。原本の保存は既定で切ってある（SKIP_XBRL_RAW）。
    LogicalRelation("financial_records", ("doc_id",), "xbrl_raw_documents", ("doc_id",), REF,
                    "書類番号で XBRL の原本と対応（再解析用）"),
    # 材料（前期通期・前期H1・今期H1）の 3 行から 1 行を作る（ttm_composite.py・毎晩全置換・ADR-0051）。
    # 1 行の材料は 1 行以上、財務の 1 行は前後の年の合成にも使われるので、両側とも上書きする。
    LogicalRelation("ttm_financial_records", ("edinet_code", "year"),
                    "financial_records", ("edinet_code", "year"), DERIVED,
                    "材料3行（前期通期・前期H1・今期H1）から1行を合成",
                    card_from=ZERO_OR_MANY, card_to=ONE_OR_MANY),

    # ── 推論ランの親子 ──
    # 同じ run_id で同時に書き、読むときは meta の run_id で loadings を絞る（database.get_macro_beta）。
    LogicalRelation("macro_beta_loadings", ("run_id",), "macro_beta_meta", ("run_id",), REF,
                    "1推論ラン → 銘柄×因子の事後ローディング"),

    # ── 企業を edinet_code で指すもの（外部キー制約は無い）──
    _company_ref("macro_beta_loadings",         "1社 → 推論ランごと・因子ごとのローディング"),
    _company_ref("macro_gbdt_scores",           "1社 → M-2 の μ̂（最新のみ）"),
    _company_ref("macro_dlm_scores",            "1社 → M-3 の μ̂（最新のみ）"),
    _company_ref("macro_ensemble_scores",       "1社 → 退役した M-4 の μ̂"),
    _company_ref("macro_enet_scores",           "1社 → M-6 の μ̂（最新のみ）"),
    _company_ref("macro_transformer_scores",    "1社 → M-7 の μ̂（最新のみ）"),
    _company_ref("sell_quantile_scores",        "1社 → 売りの予測 S2（最新のみ）"),
    _company_ref("prediction_snapshots",        "1社 → 月ごと・モデルごとの予測の写し"),
    _company_ref("jquants_adj_factor_events",   "1社 → 公式 AdjFactor のイベント"),
    _company_ref("jquants_adj_factor_coverage", "1社 → 公式の日次バーを受け取った区間"),
    _company_ref("xbrl_raw_documents",          "1社 → XBRL の原本"),
    # edinet_code は書き込み時に sec_code から companies で解決し、ETF などは NULL（collector_master.py）。
    _company_ref("jpx_listing_snapshots",       "1社 → 東証上場一覧の月次断面（ETF 等は企業なし）"),

    # ── 画面に出さない表（routers/market._DB_VIEWER_EXCLUDED）。設計書の図にだけ載る ──
    # companies.sec_code に一意制約は無いが、上場銘柄の証券コードとして実質一意なので先の側は 1。
    LogicalRelation("trade_ledger", ("sec_code",), "companies", ("sec_code",), REF,
                    "証券コードで銘柄を指す（外部キーなし）"),
    LogicalRelation("trade_ledger", ("voids_id",), "trade_ledger", ("id",), REF,
                    "取消の行 → 取り消す行（portfolio_ledger.py）"),
)


# ── 導出 ────────────────────────────────────────────────────────────────────

def _table(name: str) -> Table:
    return database.Base.metadata.tables[name]


def unique_keys(table: Table) -> list[frozenset[str]]:
    """主キーと一意制約（複数列のものを含む）の列の組。"""
    keys = [frozenset(c.name for c in table.primary_key.columns)]
    keys += [frozenset(c.name for c in con.columns)
             for con in table.constraints if isinstance(con, UniqueConstraint)]
    keys += [frozenset((c.name,)) for c in table.columns if c.unique]
    return [k for k in keys if k]


def is_nullable(table: Table, column: str) -> bool:
    """NULL を許すか。主キーの列は DB が NOT NULL にするので許さない側に倒す。"""
    col = table.columns[column]
    return bool(col.nullable) and not col.primary_key


def derive_cardinality(table: Table, columns: tuple[str, ...]) -> tuple[str, str]:
    """元の表 `table` の `columns` で相手を指すときの (card_from, card_to)。

    - card_from: 指す列が主キーか一意制約を含むなら 0..1（1 社に 1 行まで）、そうでなければ 0..N
    - card_to:   指す列のどれかが NULL を許すなら 0..1（指さない行がある）、そうでなければ 1
    """
    cols = set(columns)
    card_from = ZERO_OR_ONE if any(k <= cols for k in unique_keys(table)) else ZERO_OR_MANY
    card_to = ZERO_OR_ONE if any(is_nullable(table, c) for c in columns) else ONE
    return card_from, card_to


def foreign_key_relations() -> list[Relation]:
    """ORM に定義された外部キー制約（ORM の表の定義順）。"""
    out = []
    for name, table in database.Base.metadata.tables.items():
        for col in table.columns:
            for fk in col.foreign_keys:
                card_from, card_to = derive_cardinality(table, (col.name,))
                out.append(Relation(
                    name, (col.name,), fk.column.table.name, (fk.column.name,),
                    FK, FK_LABELS.get(name, ""), card_from, card_to,
                ))
    return out


def schema_relations() -> list[Relation]:
    """外部キーと `LOGICAL_RELATIONS` を合わせた、ORM の全表の関係（VIEW の材料は含まない）。"""
    out = foreign_key_relations()
    for lr in LOGICAL_RELATIONS:
        card_from, card_to = derive_cardinality(_table(lr.from_table), lr.from_columns)
        out.append(Relation(
            lr.from_table, lr.from_columns, lr.to_table, lr.to_columns, lr.kind, lr.label,
            lr.card_from or card_from, lr.card_to or card_to,
        ))
    return out


_SQL_COMMENTS = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)
_FROM_OR_JOIN = re.compile(r"\b(?:FROM|JOIN)\s+([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE)


def view_sources() -> dict[str, tuple[str, ...]]:
    """VIEW ごとの材料の表（SQL の FROM / JOIN に現れる ORM の表・出てきた順）。

    VIEW の SQL は `database._managed_views()`（`init_db` が作る VIEW と同じもの）から受け取り、
    ファイルを読み直さない。CTE の名前や別名は ORM の表名に当たらないので落ちる。
    """
    tables = set(database.Base.metadata.tables)
    out: dict[str, tuple[str, ...]] = {}
    for name, sql in database._managed_views():
        found: list[str] = []
        for m in _FROM_OR_JOIN.finditer(_SQL_COMMENTS.sub("", sql)):
            if m.group(1) in tables and m.group(1) not in found:
                found.append(m.group(1))
        out[name] = tuple(found)
    return out


# ── 設計書の ER 図（docs/ARCHITECTURE.md §3 の mermaid）─────────────────────
# 設計書の図はこの出力と一致させる（`tests/test_schema_relations.py` が照合する）。
# 表や関係を変えたら `python -m schema_relations` の出力を §3 の ```mermaid の中へ貼り直す。

_MERMAID_TYPES = {"int": "int", "str": "string", "float": "float", "date": "date",
                  "datetime": "datetime", "bool": "boolean", "dict": "json", "list": "json",
                  "bytes": "bytes"}
# mermaid の線の端（左＝先の表の側・右＝元の表の側）
_MERMAID_LEFT = {ONE: "||", ZERO_OR_ONE: "|o", ZERO_OR_MANY: "}o", ONE_OR_MANY: "}|"}
_MERMAID_RIGHT = {ONE: "||", ZERO_OR_ONE: "o|", ZERO_OR_MANY: "o{", ONE_OR_MANY: "|{"}


def _mermaid_type(col) -> str:
    try:
        py = col.type.python_type.__name__
    except NotImplementedError:
        py = str(col.type).lower()
    return _MERMAID_TYPES.get(py, py)


def mermaid_er() -> str:
    """ORM の全表の ER 図（mermaid の erDiagram）。

    箱に載せる列は、主キー・外部キー・単一列の一意キーと、関係に使う列（印なし）だけ。
    線は外部キーが実線（``--``）、論理参照と合成が破線（``..``）。VIEW の材料は載せない。
    """
    rels = schema_relations()
    used: dict[str, set[str]] = {}
    for r in rels:
        used.setdefault(r.from_table, set()).update(r.from_columns)
        used.setdefault(r.to_table, set()).update(r.to_columns)
    lines = ["erDiagram"]
    for name, table in database.Base.metadata.tables.items():
        single_uk = {next(iter(k)) for k in unique_keys(table) if len(k) == 1}
        cols = [c for c in table.columns
                if c.primary_key or c.foreign_keys or c.name in single_uk or c.name in used.get(name, ())]
        wt = max(len(_mermaid_type(c)) for c in cols)
        wn = max(len(c.name) for c in cols)
        lines.append(f"    {name} {{")
        for c in cols:
            keys = [k for k, on in (("PK", c.primary_key), ("FK", bool(c.foreign_keys)),
                                    ("UK", c.name in single_uk and not c.primary_key)) if on]
            lines.append(f"        {_mermaid_type(c):<{wt}} {c.name:<{wn}} {', '.join(keys)}".rstrip())
        lines.append("    }")
        lines.append("")
    for r in rels:
        line = "--" if r.kind == FK else ".."
        lines.append(f'    {r.to_table} {_MERMAID_LEFT[r.card_to]}{line}{_MERMAID_RIGHT[r.card_from]} '
                     f'{r.from_table} : "{r.label}"')
    return "\n".join(lines)


if __name__ == "__main__":
    print(mermaid_er())
