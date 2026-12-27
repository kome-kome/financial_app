"""Render 用の写しの同期 `scripts/render_sync.py` の不変条件（#1329・ADR-0081）。

本番の Supabase へ書くのはこのモジュールだけなので、**書く前の守り**を中心に固める:

1. 登録表 `REPLICA_PLAN` が ORM の全表と過不足なく一致する（足した表が黙って写らない／
   黙って消えるのを防ぐ）。FK で companies につながる表は必ず family に入る
2. `app_settings` は足跡のキーだけを写し、Render 側の行（パスワード・Egress 累計・スキーマの
   指紋・同期時刻）には触らない。Render が読む足跡は全部写る
3. 書き先は本番の Supabase かつ `finapp_sync` に限る。ローカル・別ホスト・所有者ロールは止める
4. 容量の見込みと列の照合が、1 行も書く前に止める
5. 実 PostgreSQL（`FINAPP_TEST_PG_URL`）では、各表の `where` が通り、送る行が全行以下になる
   （**読むだけ**。この DB へ TRUNCATE や COPY FROM は投げない）

入れ替えの経路そのもの（family / swap / settings / 照合）は、使い捨てクラスタへの予行で通した
（2026-11-29・PR 本文に記録）。ここで本物の DB へ書く形のテストは置かない——
`FINAPP_TEST_PG_URL` は正本を指しうるので、書くテストは正本を消しうる。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import database  # noqa: E402
from database import Base  # noqa: E402
from scripts import mirror_common as mc  # noqa: E402
from scripts import render_sync as rs  # noqa: E402

PROD = "postgresql://postgres.ref:pw@aws-1-ap-northeast-1.pooler.supabase.com:5432/postgres"
SYNC = "postgresql://finapp_sync.ref:pw@aws-1-ap-northeast-1.pooler.supabase.com:5432/postgres"


def _env(**extra):
    return {"DATABASE_URL": PROD, **extra}


# ── 1. 登録表 ─────────────────────────────────────────────────────────────────

class TestRegistry:

    def test_covers_every_orm_table(self):
        """表を足したら1行足す（`mirror_common.SYNC_PLAN` と同じ型）。漏れは失敗として現れない。"""
        assert set(rs.REPLICA_PLAN) == set(Base.metadata.tables)

    def test_every_entry_has_a_known_mode_and_a_reason(self):
        for t, r in rs.REPLICA_PLAN.items():
            assert r.mode in rs.MODES, t
            assert r.note.strip(), f"{t}: 理由が無い"

    def test_trade_ledger_is_not_sent(self):
        """実際の売買の記録は写さない（#1329 でユーザーが決めた）。"""
        assert rs.REPLICA_PLAN["trade_ledger"].mode == rs.MODE_SKIP
        assert "trade_ledger" not in rs.sent_tables()

    def test_family_is_companies_and_everything_that_references_it(self):
        """参照されている表は、参照する表と同じ TRUNCATE 文でしか空にできない。

        companies を参照する表を swap / skip に置くと、family の TRUNCATE がエラーで止まる。
        """
        referencing = {
            name for name, tbl in Base.metadata.tables.items()
            for col in tbl.columns for fk in col.foreign_keys
            if fk.column.table.name == "companies"
        }
        family = rs.tables_in(rs.MODE_FAMILY)
        assert family[0] == "companies", "親を先に流さないと子の FK が満たせない"
        assert set(family) == {"companies"} | referencing

    def test_swap_tables_are_not_referenced_by_anything(self):
        """swap は単独で TRUNCATE する。他から参照されていると止まる。"""
        swap = set(rs.tables_in(rs.MODE_SWAP))
        for name, tbl in Base.metadata.tables.items():
            for col in tbl.columns:
                for fk in col.foreign_keys:
                    assert fk.column.table.name not in swap, f"{name} -> {fk.column.table.name}"

    def test_only_app_settings_is_upserted(self):
        assert rs.tables_in(rs.MODE_SETTINGS) == ("app_settings",)

    def test_where_is_only_on_sent_tables_and_uses_known_params(self):
        import re
        for t, r in rs.REPLICA_PLAN.items():
            if not r.where:
                continue
            assert r.mode in (rs.MODE_FAMILY, rs.MODE_SWAP), t
            names = set(re.findall(r"%\((\w+)\)s", r.where))
            assert names <= {"beta_run_id"}, f"{t}: 未知の実行時パラメータ {names}"
            assert "%" not in re.sub(r"%\(\w+\)s", "", r.where), f"{t}: 素の % は書けない（mogrify）"

    def test_sent_disclosures_give_the_same_buy_checks(self, db, make_company, make_metric):
        """送る行だけで計算しても、買う前の確認（#1540）の答えが変わらない。

        足りないと Render でだけ「予想なし」になり、減配予想の印が欠ける（失敗として現れない）。
        SQLite は `interval` と `public.` を知らないので、買う前の確認が読む条件だけを、別名の DB に写して確かめる。
        """
        from sqlalchemy import text

        import buy_checks
        from database import StatementDisclosure as D
        fy = "2027-03-31"
        given = {
            # 短信の後に、配当だけ・利益だけの修正がある
            "E00001": [("2026-05-14", "FYFinancialStatements_JP", None, None), ("2026-08-07", "1QFinancialStatements_JP", 100.0, 1e9),
                       ("2026-08-20", "DividendForecastRevision", 40.0, None), ("2026-08-25", "EarnForecastRevision", None, -1e9)],
            "E00002": [("2026-08-07", "1QFinancialStatements_JP", 40.0, -1e9), ("2026-08-14", "2QFinancialStatements_JP", None, None)],
            "E00003": [("2026-08-07", "DividendForecastRevision", 40.0, None)],      # 短信がまだ 1 件も無い
        }
        n = 0
        for i, (ec, rows) in enumerate(given.items()):
            db.add(make_company(edinet_code=ec, sec_code=str(1001 + i)))
            db.add_all([make_metric(edinet_code=ec, year=y, period_end=f"{y}-03-31", dps=100.0) for y in (2025, 2026)])
            for day, kind, div, profit in rows:
                n += 1
                db.add(D(disc_no=str(n), edinet_code=ec, disc_date=day, doc_type=kind, cur_fy_en=fy, f_div_ann=div, f_np=profit))
        db.commit()
        full = buy_checks.load(db, given)
        assert [[t["label"] for t in full[ec]["tags"]] for ec in given] == [
            ["減配予想", "赤字予想"], ["予想なし"], ["減配予想", "利益予想不明"]]

        assert rs._BUY_CHECK_ROWS in rs.REPLICA_PLAN["statement_disclosure"].where
        db.execute(text("ATTACH DATABASE ':memory:' AS public"))
        db.execute(text("CREATE TABLE public.statement_disclosure AS SELECT * FROM main.statement_disclosure"))
        sent = {r[0] for r in db.execute(text(f"SELECT disc_no FROM public.statement_disclosure WHERE {rs._BUY_CHECK_ROWS}"))}
        assert len(sent) == 5 and "1" not in sent, "最新の短信より前の行は送らない"
        db.query(D).filter(D.disc_no.notin_(sent)).delete()
        db.execute(text("DROP TABLE public.statement_disclosure"))
        assert buy_checks.load(db, given) == full

    def test_sent_predictions_are_the_latest_run_of_each_source(self, db):
        """源ごとに、その源の最新から1日以内の行だけを送る（#1606）。

        最新は源ごとに違う（夜間で回る源と、月次で回る源がある）。全体の最新で切ると、月次の源が丸ごと消える。
        SQLite は `interval` を知らないので、1日引く所だけを読み替え、`public.` は別名の DB で受ける。
        SQLite の時刻は文字列で比べるので、小数を保存の形（6桁）にそろえる（桁が違うと境目が狂う）。
        """
        from datetime import datetime, timedelta

        from sqlalchemy import text

        from database import PredictionSnapshot as P
        nightly, monthly = datetime(2026, 12, 1, 9, 0), datetime(2026, 11, 3, 9, 0)
        day = timedelta(days=1)
        rows = {                                             # 社コード: (源, 作った時刻, 送るか)
            "E1": ("macro_enet", nightly, True),
            "E2": ("macro_enet", nightly - day, True),       # ちょうど1日前は入る
            "E3": ("macro_enet", nightly - day - timedelta(seconds=1), False),
            "E4": ("macro_beta", monthly, True),             # 夜間の源より1か月古くても、その源の最新
            "E5": ("macro_beta", monthly - 30 * day, False),
            "E6": ("sector_ols", None, False),               # 時刻の無い行は送らない
        }
        db.add_all([P(snapshot_date="2026-12-01", source=s, edinet_code=ec) for ec, (s, _t, _w) in rows.items()])
        db.commit()
        for ec, (_s, at, _w) in rows.items():                # 列の既定（今の時刻）が入るので、後から決めた値にする
            db.query(P).filter(P.edinet_code == ec).update({"created_at": at})
        db.commit()

        where = rs.REPLICA_PLAN["prediction_snapshots"].where
        assert where.count("m.latest - interval '1 day'") == 1
        where = where.replace("m.latest - interval '1 day'", "strftime('%Y-%m-%d %H:%M:%f000', m.latest, '-1 day')")
        db.execute(text("ATTACH DATABASE ':memory:' AS public"))
        db.execute(text("CREATE TABLE public.prediction_snapshots AS SELECT * FROM main.prediction_snapshots"))
        sent = {r[0] for r in db.execute(
            text("SELECT edinet_code FROM public.prediction_snapshots WHERE " + where.replace(":", "\\:")))}
        assert sent == {ec for ec, (_s, _t, want) in rows.items() if want}

    def test_macro_beta_rows_follow_the_same_run(self):
        """meta と loadings で違う run を送ると、Render が選ぶ run の loadings が空になる。"""
        assert rs.REPLICA_PLAN["macro_beta_meta"].where == rs.REPLICA_PLAN["macro_beta_loadings"].where


# ── 2. app_settings のキー ───────────────────────────────────────────────────

class TestFootprintKeys:

    @pytest.mark.parametrize("key", sorted(rs.NEVER_SYNC_KEYS))
    def test_render_side_rows_are_never_sent(self, key):
        """Render 側の行をローカルの値で上書きすると、パスワード・Egress・スキーマの指紋が壊れる。"""
        assert not rs.is_footprint_key(key)

    def test_never_list_names_the_real_keys(self):
        """キー名を書き写さない（変わったら黙って守りが外れる）。"""
        import db_egress
        assert {"APP_PASSWORD", db_egress.CYCLE_START_KEY, db_egress.CYCLE_BYTES_KEY,
                database._SCHEMA_FINGERPRINT_KEY, database.REPLICA_SYNCED_AT_KEY} <= rs.NEVER_SYNC_KEYS

    def test_every_watched_footprint_reaches_render(self):
        """Render の「自動収集」表と鮮度は `WATCHED` の足跡を読む。届かないと Render だけ古く見える。

        同期自身の足跡だけは写さずに `mark_synced` が書く（次のテスト）。それ以外は写す。
        """
        import batch_freshness as bf
        for w in bf.WATCHED:
            for key in filter(None, (w.key_run, w.key_success)):
                assert rs.is_footprint_key(key) or key in rs.OWN_FOOTPRINT_KEYS, key

    def test_own_footprint_is_written_not_copied(self):
        """同期の足跡をローカルから写すと、Render には常に1回前の時刻が載る。

        batch_common がローカルへ足跡を書くのは同期の**後**なので、写すと朝には閾値
        （cadence＋窓）を超え、Render の朝の推奨に「未実行／古い」と出続けた（#1329 の初回）。
        """
        from scripts import run_render_sync as rrs
        assert set(rs.OWN_FOOTPRINT_KEYS) == {rrs.KEY_LAST_RUN, rrs.KEY_LAST_SUCCESS}
        for key in rs.OWN_FOOTPRINT_KEYS:
            assert not rs.is_footprint_key(key), key

    def test_mark_synced_stamps_sync_time_and_own_footprint_together(self, monkeypatch):
        from datetime import datetime, timezone
        written = []
        monkeypatch.setattr(rs, "upsert_settings", lambda conn, rows: written.extend(rows))
        at = datetime(2026, 11, 29, 10, 59, 8, tzinfo=timezone.utc)
        stamp = rs.mark_synced(object(), now=at)
        assert stamp == "2026-11-29T10:59:08+00:00"   # batch_common.utc_now_iso と同じ書式
        assert {k: v for k, v, _ in written} == {
            database.REPLICA_SYNCED_AT_KEY: stamp,
            **{k: stamp for k in rs.OWN_FOOTPRINT_KEYS},
        }

    def test_producer_and_generation_keys_are_sent(self):
        import tuning_cycle
        import weekly_price_cache
        import api  # noqa: F401 — routers は api から読む（単独で読むと循環 import で止まる）
        from routers.analysis import LAST_RUN_KEY_PREFIX
        assert rs.is_footprint_key(database.KEY_JPX_INDUSTRY_LAST_SUCCESS)
        assert rs.is_footprint_key(database.KEY_EDINET_CODELIST_LAST_SUCCESS)
        assert rs.is_footprint_key(tuning_cycle.state_key("macro_gbdt"))
        assert rs.is_footprint_key(weekly_price_cache.GENERATION_KEY)
        assert rs.is_footprint_key(LAST_RUN_KEY_PREFIX + "sector_ols")

    def test_plugin_prefix_matches_the_router(self):
        """routers を import すると api ごと読み込むので値で持っている。同値を照合する。"""
        import api  # noqa: F401 — routers は api から読む（単独で読むと循環 import で止まる）
        from routers.analysis import LAST_RUN_KEY_PREFIX
        assert LAST_RUN_KEY_PREFIX in rs._FOOTPRINT_PREFIXES

    @pytest.mark.parametrize("key", ["daytime_queue", "daytime_inflight", "refetch_financials_cursor",
                                     database.KEY_YAHOO_SCALE_REJECTIONS, "tz_jst_backfill_applied"])
    def test_local_working_state_is_not_sent(self, key):
        assert not rs.is_footprint_key(key)


# ── 3. 書き先のガード ────────────────────────────────────────────────────────

class TestDestGuard:

    def test_unset_means_no_destination(self):
        assert rs.dest_endpoint(_env()) is None

    def test_accepts_the_sync_role_on_the_prod_host(self):
        dest = rs.dest_endpoint(_env(**{rs.ENV_DEST_URL: SYNC}))
        assert dest is not None and not dest.is_local

    @pytest.mark.parametrize("url, why", [
        ("postgresql://edinet:edinet@localhost:5432/financial_db", "ローカル"),
        ("postgresql://finapp_sync.ref:pw@other-host.example.com:5432/postgres", "本番の Supabase と違"),
        ("postgresql://finapp_sync.ref:pw@aws-1-ap-northeast-1.pooler.supabase.com:6543/postgres", "本番の Supabase と違"),
        ("postgresql://finapp_sync.ref:pw@aws-1-ap-northeast-1.pooler.supabase.com:5432/other", "本番の Supabase と違"),
        (PROD, "finapp_sync ではありません"),
        ("prod", "接続 URL ではありません"),
    ])
    def test_refuses_anything_else(self, url, why):
        with pytest.raises(SystemExit, match=why):
            rs.dest_endpoint(_env(**{rs.ENV_DEST_URL: url}))

    def test_refuses_when_prod_url_is_unknown(self):
        """本番の URL が無いと照合できない＝任意の URL へ書ける口になるので止める。"""
        with pytest.raises(SystemExit, match="照合できません"):
            rs.dest_endpoint({rs.ENV_DEST_URL: SYNC})

    def test_mirror_guard_still_refuses_remote(self):
        """ミラー（ADR-0035）の向きは変えていない＝本番へ書くのは render_sync だけ。"""
        with pytest.raises(SystemExit):
            mc.guard_dest_local(mc.Endpoint("url", SYNC))

    @pytest.mark.parametrize("who, ok", [("finapp_sync", True), ("postgres", False), ("finapp_web", False)])
    def test_connected_role_is_checked(self, who, ok):
        class _Conn:
            def execute(self, _sql):
                class _R:
                    def scalar(self_inner):
                        return who
                return _R()
        if ok:
            rs.guard_connected_role(_Conn())
        else:
            with pytest.raises(SystemExit):
                rs.guard_connected_role(_Conn())

    def test_other_batches_exclude_itself(self):
        act = {"running": [{"label": "夜間バッチ", "log_prefix": "nightly"},
                           {"label": "Render 用の写しの同期", "log_prefix": rs.LOG_PREFIX}]}
        assert rs.other_batches_running(act) == ["夜間バッチ"]
        assert rs.other_batches_running({"running": []}) == []


# ── 4. 容量と列（書く前に止める） ────────────────────────────────────────────

def _plan(table, n_total, n_send, local, dest=None, mode=rs.MODE_SWAP):
    p = rs.TablePlan(table, mode, None)
    p.n_total, p.n_send, p.local_bytes, p.dest_bytes = n_total, n_send, local, dest
    return p


class TestCapacity:

    def test_estimate_is_proportional_to_the_rows_sent(self):
        assert _plan("t", 100, 25, 4_000).est_bytes == 1_000
        assert _plan("t", 0, 0, 4_000).est_bytes == 0

    def test_projection_replaces_the_current_tables(self):
        plans = [_plan("a", 10, 10, 30, dest=50), _plan("b", 10, 5, 100, dest=None)]
        assert rs.projected_usage(1_000, plans) == 1_000 - 50 + 30 + 50

    def test_usage_adds_the_gap_like_the_health_check(self):
        from scripts import check_egress_health as ceh
        assert rs.usage_bytes(100) == 100 + ceh.DB_USAGE_GAP_BYTES

    def _cols(self):
        return {t: {c: "x" for c in mc.table_columns(t)} for t in rs.sent_tables() + ("app_settings",)}

    def test_no_refusal_when_it_fits(self):
        plans = [_plan("macro_data", 10, 10, int(10e6), dest=int(10e6))]
        assert rs.refusals(plans, int(300e6), self._cols()) == []

    def test_refuses_over_the_ratio(self):
        from scripts.check_egress_health import DB_QUOTA_BYTES
        plans = [_plan("macro_data", 10, 10, int(0.2 * DB_QUOTA_BYTES), dest=0)]
        out = rs.refusals(plans, int(0.75 * DB_QUOTA_BYTES), self._cols())
        assert any("超える" in s for s in out)

    def test_refuses_when_a_column_is_missing_on_the_replica(self):
        """Render が新しい版をデプロイして列を作る前に、新しい列を送らない。"""
        cols = self._cols()
        cols["financial_records"].pop(mc.table_columns("financial_records")[-1])
        out = rs.refusals([], 0, cols)
        assert any("financial_records" in s and "無い列" in s for s in out)

    def test_refuses_when_a_table_is_missing(self):
        cols = self._cols()
        cols.pop("macro_transformer_scores")
        assert rs.missing_columns(cols, ("macro_transformer_scores",)) == {
            "macro_transformer_scores": ["(表が無い)"]}


class TestSql:

    def test_checksum_uses_the_orm_columns_and_the_where(self):
        sql = rs.checksum_sql("jpx_listing_snapshots", "as_of_date = '2026-10-31'")
        assert sql.endswith("WHERE as_of_date = '2026-10-31'")
        assert mc.checksum_expr(mc.table_columns("jpx_listing_snapshots")) in sql

    def test_dest_checksum_has_no_where(self):
        """Supabase 側は全行で数える（選んだ行しか無いはず＝余分な行が残っていれば気づける）。"""
        assert "WHERE" not in rs.checksum_sql("companies", None)


class TestRunScriptSeparation:

    def test_batch_entry_does_not_import_the_sync_body(self):
        """`batch_freshness`（API も読む）が `run_render_sync` を import するので、本体を連れてこない。"""
        import ast
        from pathlib import Path
        src = (Path(__file__).resolve().parents[1] / "scripts" / "run_render_sync.py").read_text(encoding="utf-8")
        imported = {a.name for n in ast.walk(ast.parse(src)) if isinstance(n, ast.ImportFrom)
                    for a in n.names}
        assert "render_sync" not in imported


# ── 5. 実 PostgreSQL（読むだけ） ─────────────────────────────────────────────

PG_URL = os.environ.get("FINAPP_TEST_PG_URL", "")


@pytest.mark.skipif(not PG_URL, reason="FINAPP_TEST_PG_URL 未設定（ローカル PostgreSQL がある環境でのみ実行）")
class TestWhereOnRealPostgres:
    """各表の `where` が実 PG で通り、送る行が全行以下になる。**SELECT だけ**を投げる。"""

    def test_every_where_runs_and_selects_a_subset(self):
        from sqlalchemy import create_engine, text
        from sqlalchemy.orm import Session
        eng = create_engine(PG_URL)
        try:
            with eng.connect() as c:
                with Session(bind=c) as s:
                    params = rs.runtime_params(s)
                raw = c.connection.dbapi_connection
                for t, r in rs.REPLICA_PLAN.items():
                    if not r.where:
                        continue
                    where = rs.resolve_where(raw, r, params)
                    n_all = c.execute(text(f'SELECT count(*) FROM public."{t}"')).scalar()
                    n, _ck = c.execute(text(rs.checksum_sql(t, where))).one()
                    assert 0 <= n <= n_all, t
                c.rollback()
        finally:
            eng.dispose()

    def test_latest_predictions_are_not_looked_up_row_by_row(self):
        """行ごとに最新を引き直す形（SubPlan）へ戻すと、行数の2乗で遅くなる（#1606）。遅いだけで落ちない。"""
        from sqlalchemy import create_engine, text
        eng = create_engine(PG_URL)
        try:
            with eng.connect() as c:
                sql = rs.checksum_sql("prediction_snapshots", rs.REPLICA_PLAN["prediction_snapshots"].where)
                plan = "\n".join(r[0] for r in c.execute(text(f"EXPLAIN {sql}")))
                c.rollback()
        finally:
            eng.dispose()
        assert "SubPlan" not in plan, plan
