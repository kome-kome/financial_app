"""表どうしの関係の正本（schema_relations.py）のテスト。

関係の書き忘れ・列名の打ち間違い・設計書の図のずれは、どれも失敗として現れない（図に線が
出ないだけ）。ここで ORM と正本と設計書を照合する。
"""
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import database  # noqa: E402
import schema_relations as sr  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ORM = database.Base.metadata.tables


def _rel(from_table, to_table, kind=None):
    hits = [r for r in sr.schema_relations()
            if r.from_table == from_table and r.to_table == to_table and (kind is None or r.kind == kind)]
    assert len(hits) == 1, f"{from_table} → {to_table} がちょうど 1 本でない: {hits}"
    return hits[0]


class TestLogicalRelationsExist:
    @pytest.mark.parametrize("lr", sr.LOGICAL_RELATIONS, ids=lambda lr: f"{lr.from_table}->{lr.to_table}")
    def test_tables_and_columns_exist(self, lr):
        assert lr.from_table in ORM, f"ORM に無い表: {lr.from_table}"
        assert lr.to_table in ORM, f"ORM に無い表: {lr.to_table}"
        for c in lr.from_columns:
            assert c in ORM[lr.from_table].columns, f"{lr.from_table} に無い列: {c}"
        for c in lr.to_columns:
            assert c in ORM[lr.to_table].columns, f"{lr.to_table} に無い列: {c}"
        assert len(lr.from_columns) == len(lr.to_columns) >= 1
        assert lr.kind in (sr.REF, sr.DERIVED)
        assert lr.label

    @pytest.mark.parametrize("lr", sr.LOGICAL_RELATIONS, ids=lambda lr: f"{lr.from_table}->{lr.to_table}")
    def test_overrides_are_known_cardinalities(self, lr):
        for card in (lr.card_from, lr.card_to):
            assert card is None or card in sr.CARDINALITIES

    def test_no_duplicate_and_no_shadowed_foreign_key(self):
        keys = [(r.from_table, r.from_columns, r.to_table) for r in sr.schema_relations()]
        assert len(keys) == len(set(keys)), "同じ関係が 2 回載っている（外部キーを LOGICAL_RELATIONS にも書いた等）"


class TestEveryEdinetCodeTableIsLinked:
    def test_tables_with_edinet_code_are_in_some_relation(self):
        # edinet_code を持つ表は企業を指している。外部キーも LOGICAL_RELATIONS も無いと、図で孤立して見える
        linked = {r.from_table for r in sr.schema_relations() if "edinet_code" in r.from_columns}
        lacking = sorted(name for name, t in ORM.items()
                         if "edinet_code" in t.columns and name != "companies" and name not in linked)
        assert not lacking, (
            f"edinet_code を持つのに関係が無い表: {lacking}。外部キーを張るか、"
            "schema_relations.LOGICAL_RELATIONS へ 1 行足す（設計書は python -m schema_relations で作り直す）"
        )


class TestCardinality:
    def test_foreign_key_to_companies_is_one_to_many(self):
        r = _rel("financial_records", "companies", sr.FK)
        assert (r.card_from, r.card_to) == (sr.ZERO_OR_MANY, sr.ONE)

    def test_key_equal_to_primary_key_is_zero_or_one(self):
        r = _rel("macro_gbdt_scores", "companies")
        assert (r.card_from, r.card_to) == (sr.ZERO_OR_ONE, sr.ONE)
        r = _rel("regression_results", "financial_records")
        assert (r.card_from, r.card_to) == (sr.ZERO_OR_ONE, sr.ONE)

    def test_nullable_key_makes_the_parent_optional(self):
        # ETF などは企業が無く edinet_code が NULL
        r = _rel("jpx_listing_snapshots", "companies")
        assert (r.card_from, r.card_to) == (sr.ZERO_OR_MANY, sr.ZERO_OR_ONE)

    def test_primary_key_column_is_not_nullable_even_if_orm_says_so(self):
        # PrimaryKeyConstraint で組んだ列は ORM 上 nullable=True のままのことがあるが、DB は NOT NULL
        assert not sr.is_nullable(ORM["regression_results"], "period_end")

    def test_override_wins_over_derivation(self):
        r = _rel("ttm_financial_records", "financial_records", sr.DERIVED)
        assert (r.card_from, r.card_to) == (sr.ZERO_OR_MANY, sr.ONE_OR_MANY)


class TestForeignKeysComeFromTheOrm:
    def test_foreign_keys_equal_the_orm_definitions(self):
        got = {(r.from_table, r.from_columns[0], r.to_table, r.to_columns[0])
               for r in sr.schema_relations() if r.kind == sr.FK}
        expected = {(name, col.name, fk.column.table.name, fk.column.name)
                    for name, t in ORM.items() for col in t.columns for fk in col.foreign_keys}
        assert got == expected

    def test_labels_are_for_tables_with_a_foreign_key(self):
        fk_tables = {r.from_table for r in sr.foreign_key_relations()}
        assert set(sr.FK_LABELS) <= fk_tables


class TestViewSources:
    def test_sources_of_each_view(self):
        assert sr.view_sources() == {
            "financial_metrics": ("financial_records", "companies", "split_adjustment_factors",
                                  "regression_results"),
            "financial_metrics_interim": ("financial_records", "companies"),
            "financial_metrics_with_ttm": ("financial_records", "split_adjustment_factors",
                                           "ttm_financial_records", "companies", "regression_results"),
        }

    def test_every_managed_view_is_covered(self):
        assert set(sr.view_sources()) == set(database.ViewBase.metadata.tables)

    def test_comments_are_ignored(self, monkeypatch):
        sql = "-- FROM companies\n/* JOIN macro_data */\nSELECT 1 FROM financial_records fr"
        monkeypatch.setattr(database, "_managed_views", lambda: (("v", sql),))
        assert sr.view_sources() == {"v": ("financial_records",)}


class TestArchitectureDiagram:
    """docs/ARCHITECTURE.md §3 の mermaid が正本の出力と一致する（手書きで黙ってずれない）。"""

    def _doc_block(self):
        with open(os.path.join(ROOT, "docs", "ARCHITECTURE.md"), encoding="utf-8") as f:
            text = f.read()
        m = re.search(r"```mermaid\n(erDiagram\n.*?)\n```", text, re.DOTALL)
        assert m, "ARCHITECTURE.md に erDiagram の mermaid が無い"
        return m.group(1)

    def test_doc_diagram_is_the_generated_one(self):
        assert self._doc_block() == sr.mermaid_er(), (
            "docs/ARCHITECTURE.md §3 の ER 図が正本とずれている。"
            "`python -m schema_relations` の出力を ```mermaid の中へ貼り直す"
        )

    def test_every_orm_table_is_drawn(self):
        drawn = set(re.findall(r"^    (\w+) \{$", sr.mermaid_er(), re.MULTILINE))
        assert drawn == set(ORM)

    def test_line_style_and_ends(self):
        mmd = sr.mermaid_er()
        assert '    companies ||--o{ financial_records : "' in mmd          # 外部キー＝実線
        assert '    financial_records ||..o| regression_results : "' in mmd  # 論理参照＝破線
        assert '    companies |o..o{ jpx_listing_snapshots : "' in mmd       # NULL を許す側は 0..1
        block = re.search(r"^    regression_results \{\n(.*?)^    \}", mmd, re.MULTILINE | re.DOTALL).group(1)
        assert re.search(r"^\s+date\s+period_end\s+PK$", block, re.MULTILINE)  # 型は date（string ではない）
