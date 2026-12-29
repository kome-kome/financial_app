"""Render 用の写し（Supabase の Postgres）を、ローカル正本から丸ごと入れ替える（#1329・ADR-0081）。

## なぜ要るか

#503（ADR-0038）で正本がローカル PostgreSQL へ移ってから、Render は 2026-08-07 で凍結した
Supabase の断面を読み続けていた。112 日たつと株価もスコアもマクロも古く、朝の推奨は常に
「発注しないでください」になり、Render を見ても今の状態が何も分からない。ここで毎晩
ローカルから写して、Render をローカルと同じ鮮度の**閲覧用の写し**にする。

## 向きと範囲

- 向きは**ローカル → Supabase の一方向だけ**。Render からは今までどおり書かない（#733 の
  `api.writes_blocked()`）。毎晩丸ごと入れ替えるので、写しがずれても翌晩に消える。
- 範囲は `REPLICA_PLAN`。**ORM の全表を1行ずつ登録し、送らない表にも理由を書く**
  （`tests/test_render_sync.py` が `Base.metadata` と過不足なく照合する）。全部送ると
  500MB の 102% になって入らない（#1329 の計測）ので、Render が読む表と行に絞っている。

## 入れ替え方（mode）

- `family` … `companies` と、それを FK で参照する4表。**参照されている表は、参照する表と
  同じ TRUNCATE 文でしか空にできない**。かといって同じトランザクションで入れ替えると、
  コミットまで旧と新のファイルが並び、`stock_price_weekly` のぶん +175MiB（500MB の 117%）
  膨らむ。そこで5表を1文の TRUNCATE で空にしてコミットし、親から順に COPY する。
  **数分のあいだ Render からこの5表は空に見える**（ADR-0081 で受け入れた）。
- `swap` … 表ごとに TRUNCATE と COPY を1トランザクションで。Render からは空に見えない。
  一番大きい `macro_data` でも一時的な山は 500MB の 88% に収まる。
- `settings` … `app_settings`。**バッチの足跡のキーだけ** upsert し、行は消さない。
  `APP_PASSWORD`・`egress_cycle_*`・`schema_fingerprint` は Render 側の行なので触らない。
- `skip` … 送らない。Supabase 側の行にも触らない。

## 守り（書く前に全部確かめる）

1. 既定はドライラン。書くのは `--apply` のときだけ。ドライランは Supabase のカタログ
   （サイズ・列）しか読まない。
2. 読み元はローカルに限る（`Endpoint.is_local`）。
3. 書き先は `RENDER_SYNC_DATABASE_URL` だけ。**ホスト・ポート・DB 名が本番の
   `DATABASE_URL` と同じで、ユーザー名が `finapp_sync`** であること、接続後の
   `current_user` も `finapp_sync` であることを確かめる。`finapp_sync` は表の構造を
   変えられないロール（DDL 不可）で、中身を壊してもローカルから流し直せば戻る。
4. 容量の事前判定: 入れ替え後の見込みが 500MB の 90% を超えるなら 1 行も書かずに止める。
5. 列の照合: ローカルにある列が Supabase に無ければ止める（Render のデプロイ前に新しい
   列を送らない）。
6. TRUNCATE はロック待ちを 30 秒で打ち切る。既定の `lock_timeout=0` のままだと、Render の
   読み取りが掴んだ表で無限に待ち、その後ろの読み取りまで止める。
7. 他のローカルバッチが走っている間は始めない（`batch_activity`）。
8. 照合: 表ごとに行数とチェックサムをローカルと Supabase で比べる。**全表が合ったとき
   だけ** Supabase の `app_settings` に同期時刻（`database.REPLICA_SYNCED_AT_KEY`）と、
   同期自身の足跡（`run_render_sync.KEY_LAST_*`）を同じ時刻で書く（`mark_synced`）。

## 流し方と Egress

ローカルの REPEATABLE READ のスナップショット1つの中で、表ごとに
`COPY (SELECT 列 FROM 表 WHERE 条件) TO STDOUT` を一時ファイルへ書き出し（照合用の
チェックサムも同じスナップショットで取る）、Supabase へ `COPY 表 (列) FROM STDIN` で流す。
**書き出しを全部終えてから Supabase に触る**——ローカル側で落ちたときに写しを空にしない。

書き込みはクライアント→サーバの向きで、Supabase の Egress（サーバ→クライアント）には
数えない見込み（#1329 の計測コメント・初回の同期で Usage を比べて確かめる）。Supabase から
読むのはカタログ・行数・チェックサム（表あたり1行）だけ。接続は `mirror_common.make_engine`
で作るので、`extra_float_digits`（float8 を 17 桁で運ぶ・#501）と Egress 台帳が両端に付く。
このプロセスは `FINAPP_DB_TARGET=local` で走るので、Supabase のサイクル累計には積まない
（読みは1回 0.1MB 未満で、JSONL 台帳には残る・ADR-0081）。

実行（`-m` 必須）:
    python -m scripts.render_sync            # ドライラン: 計画と容量の見込みだけ
    python -m scripts.render_sync --apply    # 入れ替える（定常は run_render_sync が毎晩回す）

終了コード: 0 成功 / 1 入れ替えか照合の失敗 / 2 事前の確認で止めた / 3 他のバッチが実行中
"""
from __future__ import annotations

import argparse
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Optional, Sequence
from urllib.parse import unquote, urlsplit

from sqlalchemy import text
from sqlalchemy.orm import Session

import buy_checks
import database
import db_egress
import tuning_cycle
import weekly_price_cache
from scripts import mirror_common as mc
from scripts.check_egress_health import DB_QUOTA_BYTES, DB_USAGE_GAP_BYTES
from scripts.run_render_sync import KEY_LAST_RUN, KEY_LAST_SUCCESS, LOG_PREFIX

# ── 定数 ──────────────────────────────────────────────────────────────────────

ENV_DEST_URL = "RENDER_SYNC_DATABASE_URL"
SYNC_ROLE = "finapp_sync"

# 入れ替え後の見込みがこれを超えたら書かない。`egress-health` の警告は 85%（DB_WARN_RATIO）で、
# その手前で鳴ってから 90% までに、案 C（週次株価の古い年を落とす）へ進む余白を残す。
MAX_PROJECTED_RATIO = 0.90

LOCK_TIMEOUT = "30s"       # TRUNCATE のロック待ち（守り 6）
COPY_TIMEOUT = "15min"     # COPY と照合の文の間だけ引き上げる（既定 statement_timeout=2min）

EXIT_OK, EXIT_FAILED, EXIT_REFUSED, EXIT_BUSY = 0, 1, 2, 3

MODE_FAMILY = "family"
MODE_SWAP = "swap"
MODE_SETTINGS = "settings"
MODE_SKIP = "skip"
MODES = (MODE_FAMILY, MODE_SWAP, MODE_SETTINGS, MODE_SKIP)


@dataclass(frozen=True)
class Replica:
    """1表ぶんの送り方。`note` に根拠を持たせる（`mirror_common.TableSync` と同じ作法）。

    `where` は**ローカル側で送る行を選ぶ条件**（無ければ全行）。実行時の値は psycopg2 の
    pyformat（`%(beta_run_id)s`）で受け、`mogrify` で値を埋めてから使う。そのため条件の中に
    素の `%` は書けない。Supabase 側には選んだ行しか無いので、照合は Supabase 側を全行で取る
    （＝余分な行が残っていても気づける）。
    """
    mode: str
    where: Optional[str] = None
    note: str = ""


_FAMILY_NOTE = ("FK で companies につながる5表。1文の TRUNCATE で空にしてコミットしてから流す"
                "（同じトランザクションだと大きい表のぶん一時的に 117% まで膨らむ）")

# 買う前の確認（`buy_checks.latest_forecasts`・#1540）が読む行＝会社ごとの、最新の決算短信の日以降の開示。
# 短信の種類は読む側の定数から作る（ずれると、Render でだけ減配予想などの印が欠けて気づけない）。
_BUY_CHECK_ROWS = (
    "disc_date >= coalesce((SELECT max(d.disc_date) FROM public.statement_disclosure AS d"
    " WHERE d.edinet_code = statement_disclosure.edinet_code AND substr(d.doc_type, 1, 2) IN ("
    + ", ".join(f"'{p}'" for p in buy_checks.SUMMARY_PREFIXES) + ")), '')")

REPLICA_PLAN: dict[str, Replica] = {
    # ── family（親が先・この並びで流す） ──
    "companies": Replica(MODE_FAMILY, note="全行。4表の FK の参照先・業種や上場状態は VIEW と画面の土台。"
                                           + _FAMILY_NOTE),
    "financial_records": Replica(MODE_FAMILY, note="全列・全年。financial_metrics VIEW の基表で、"
                                                   "/api/financials は全年を出す"),
    "stock_price_weekly": Replica(MODE_FAMILY, note="全期間。個社の週次チャート・モメンタム 400日・"
                                                    "バックテストの開始日が過去を読む"),
    "stock_price_daily": Replica(MODE_FAMILY, note="全行（183日のローリング窓そのもの）。個社チャートと"
                                                   "銘柄別の最終日（tradable の判定）"),
    "statement_disclosure": Replica(
        MODE_FAMILY,
        where=("created_at >= (SELECT max(s.created_at) FROM public.statement_disclosure AS s)"
               f" - interval '35 days' OR {_BUY_CHECK_ROWS}"),
        note="Render が読むのは、鮮度表示の max(created_at)（run_daytime の暦の produced）と、買う前の確認の"
             "会社ごとの最新の短信以降の行（#1540）。その2つに要る分だけ送り、13.9→約1.2 MiB にする"),

    # ── swap（表ごとに1トランザクション） ──
    "macro_data": Replica(MODE_SWAP, note="全行。系列ごとの窓・ベンチマーク・/api/macro/data"),
    "regression_results": Replica(MODE_SWAP, note="全行。gap 分析は全社×全年を読み、VIEW も JOIN する"),
    "split_adjustment_factors": Replica(MODE_SWAP, note="全行。financial_metrics VIEW の LEFT JOIN（ADR-0055）"),
    "macro_dlm_scores": Replica(MODE_SWAP, note="全行（全置換のスコア表・saved で読む）"),
    "macro_enet_scores": Replica(MODE_SWAP, note="全行。朝の推奨の μ̂ と売り候補が読む"),
    "macro_gbdt_scores": Replica(MODE_SWAP, note="全行（saved）"),
    "macro_ensemble_scores": Replica(MODE_SWAP, note="全行（saved）"),
    "macro_transformer_scores": Replica(MODE_SWAP, note="全行（M-7・saved）"),
    "sell_quantile_scores": Replica(MODE_SWAP, note="全行。売り候補が q20 を読む"),
    "recommend_factor_premia": Replica(MODE_SWAP, note="全行（数十行）。プリセットの重みに最新の run を読む"),
    "plugin_tuned_params": Replica(MODE_SWAP, note="全行（プラグインごとに1行）"),
    "nightly_model_diagnostics": Replica(MODE_SWAP, note="全行（百数十行）。モデルごとの最新を読む"),
    "collection_logs": Replica(MODE_SWAP, note="全行（数行）。収集画面と DB ビューア"),
    "jquants_adj_factor_events": Replica(MODE_SWAP, note="全行（数百行）。保有の分割補正で読む"),
    "macro_beta_meta": Replica(
        MODE_SWAP, where="run_id = %(beta_run_id)s",
        note="Render が選ぶ run（最新の live・database.get_macro_beta）だけ。鮮度表示も live の max を読む"),
    "macro_beta_loadings": Replica(
        MODE_SWAP, where="run_id = %(beta_run_id)s",
        note="同上。7 run 中 1 つしか読まないので 69.6→約10 MiB にする（おすすめ銘柄で μ̂ を使うとき読む）"),
    "prediction_snapshots": Replica(
        MODE_SWAP,
        # 源ごとの最新は先に1回だけまとめる。行ごとに max を引く形だと行数の2乗で遅くなる（6万行で91秒・#1606）
        where=("EXISTS (SELECT 1 FROM (SELECT p.source, max(p.created_at) AS latest"
               " FROM public.prediction_snapshots AS p GROUP BY p.source) AS m"
               " WHERE m.source = prediction_snapshots.source"
               " AND prediction_snapshots.created_at >= m.latest - interval '1 day')"),
        note="Render が読むのは源ごとの max(created_at) だけ。源ごとの最新の回だけ送る（月に1回ずつ増える）"),
    "jpx_listing_snapshots": Replica(
        MODE_SWAP,
        where="as_of_date = (SELECT max(j.as_of_date) FROM public.jpx_listing_snapshots AS j)",
        note="Render が読むのは max(last_seen_at) と max(as_of_date) だけ。最新の時点だけ送る"),

    # ── settings ──
    "app_settings": Replica(MODE_SETTINGS, note="バッチの足跡のキーだけ upsert（is_footprint_key）。行は消さない"),

    # ── skip ──
    "trade_ledger": Replica(MODE_SKIP, note="実際の売買の記録。写さない（#1329 でユーザーが決めた）"),
    "ttm_financial_records": Replica(MODE_SKIP, note="Render は読まない（TTM は use_fin_rows('with_ttm') の内側だけ）"),
    "jquants_adj_factor_coverage": Replica(MODE_SKIP, note="Render は読まない（取り込み CLI と検証だけ）"),
    "xbrl_raw_documents": Replica(MODE_SKIP, note="Render は読まない（0行・再取得元は EDINET）"),
}

# `app_settings` のうち写すキー（Render の鮮度表示と weekly の世代印、買い候補から外す社の一覧（#1623）が読むもの）。
# `plugin_last_run_min:` は `routers/analysis.LAST_RUN_KEY_PREFIX` の値（ここから routers を
# import すると api ごと読み込むので値で持ち、`tests/test_render_sync.py` が同値を照合する）。
_FOOTPRINT_SUFFIXES = ("_last_run", "_last_success")
_FOOTPRINT_PREFIXES = ("plugin_last_run_min:", tuning_cycle.STATE_KEY_PREFIX)
_FOOTPRINT_KEYS = frozenset({weekly_price_cache.GENERATION_KEY, database.KEY_UNADJUSTED_SPLITS})

# 同期自身の足跡。ローカルから写さず、照合が合ったときに `mark_synced` が直接書く。
# batch_common がローカルへ書くのは同期の**後**なので、写すと Render には常に1回前の時刻が
# 載り、朝には閾値（cadence＋窓）を超えて「未実行／古い」と出続ける（#1329 の初回で見えた）。
OWN_FOOTPRINT_KEYS = (KEY_LAST_RUN, KEY_LAST_SUCCESS)

# どの規則に当たっても写さないキー。Render 側（Supabase）の行で、ローカルの値で上書きすると
# パスワード・Egress のサイクル累計・スキーマの指紋（ADR-0048）が壊れる。同期時刻と同期自身の
# 足跡は `mark_synced` が書く。
NEVER_SYNC_KEYS = frozenset({
    "APP_PASSWORD",
    db_egress.CYCLE_START_KEY,
    db_egress.CYCLE_BYTES_KEY,
    database._SCHEMA_FINGERPRINT_KEY,
    database.REPLICA_SYNCED_AT_KEY,
    *OWN_FOOTPRINT_KEYS,
})


def is_footprint_key(key: str) -> bool:
    if key in NEVER_SYNC_KEYS:
        return False
    return (key.endswith(_FOOTPRINT_SUFFIXES) or key.startswith(_FOOTPRINT_PREFIXES)
            or key in _FOOTPRINT_KEYS)


def tables_in(mode: str) -> tuple[str, ...]:
    """mode ごとの表を `REPLICA_PLAN` の並び順で返す（family は親が先）。"""
    return tuple(t for t, r in REPLICA_PLAN.items() if r.mode == mode)


def sent_tables() -> tuple[str, ...]:
    return tables_in(MODE_FAMILY) + tables_in(MODE_SWAP)


# ── 接続先とガード ────────────────────────────────────────────────────────────

def source_endpoint(env: Optional[Mapping[str, str]] = None) -> mc.Endpoint:
    """読み元＝ローカル正本。解決は `mirror_common.resolve_endpoint` に任せる（二重実装しない）。"""
    src = mc.resolve_endpoint("local", env)
    if not src.is_local:
        raise SystemExit("中止: 読み元がローカルではありません: " + database.mask_url(src.url))
    return src


def dest_endpoint(env: Optional[Mapping[str, str]] = None) -> Optional[mc.Endpoint]:
    """書き先＝Render 用の写し。未設定なら None（ドライランはローカルの計画だけ出す）。"""
    env = dict(os.environ if env is None else env)
    raw = (env.get(ENV_DEST_URL) or "").strip()
    if not raw:
        return None
    if not raw.startswith(("postgres://", "postgresql://")):
        raise SystemExit(f"中止: {ENV_DEST_URL} が接続 URL ではありません")
    dest = mc.resolve_endpoint(raw, env)
    guard_dest_is_replica(dest, mc.resolve_endpoint("prod", env))
    return dest


def guard_dest_is_replica(dest: mc.Endpoint, prod: mc.Endpoint) -> None:
    """書き先が「本番の Supabase」かつ「同期専用ロール」でなければ止める（守り 3）。

    ミラー（`mirror_common.guard_dest_local`）とは向きが逆で、こちらはローカルを**拒む**。
    ホストの照合を本番の `DATABASE_URL` に頼るのは、任意の URL へ書ける口を作らないため。
    """
    if dest.is_local:
        raise SystemExit("中止: 書き先がローカルです。Render 用の写しは Supabase にしかありません: "
                         + database.mask_url(dest.url))
    if prod.is_local:
        raise SystemExit("中止: 本番の DATABASE_URL が無いので、書き先が本番の Supabase か照合できません")
    d, p = urlsplit(dest.url), urlsplit(prod.url)
    if (d.hostname, d.port or 5432, dest.dbname) != (p.hostname, p.port or 5432, prod.dbname):
        raise SystemExit("中止: 書き先が本番の Supabase と違います: " + database.mask_url(dest.url))
    role = unquote(d.username or "").split(".", 1)[0]
    if role != SYNC_ROLE:
        raise SystemExit(f"中止: 書き先のロールが {SYNC_ROLE} ではありません（{role or '?'}）。"
                         "postgres などの所有者ロールでは書かない（ADR-0081）")


def guard_connected_role(conn) -> None:
    """接続後の `current_user` を見る。URL のユーザー名だけでは pooler の表記に騙されうる。"""
    who = conn.execute(text("SELECT current_user")).scalar()
    if who != SYNC_ROLE:
        raise SystemExit(f"中止: 接続したロールが {SYNC_ROLE} ではありません（{who}）")


def other_batches_running(activity: Optional[dict] = None) -> list[str]:
    """自分以外に走っているローカルバッチの名前（守り 7）。"""
    if activity is None:
        import batch_activity
        activity = batch_activity.read_activity()
    return [r["label"] for r in activity.get("running", []) if r.get("log_prefix") != LOG_PREFIX]


# ── 計画（ローカル） ──────────────────────────────────────────────────────────

@dataclass
class TablePlan:
    table: str
    mode: str
    where_sql: Optional[str]
    n_total: int = 0
    n_send: int = 0
    local_bytes: int = 0
    dest_bytes: Optional[int] = None
    checksum: Optional[int] = None
    dump_path: Optional[Path] = None

    @property
    def est_bytes(self) -> int:
        """送ったあとの Supabase 上のサイズの見込み。ローカルの実サイズを行数比で按分する
        （ローカルは死領域を含むぶん大きめ＝見込みは安全側に倒れる）。"""
        if self.n_total <= 0:
            return 0
        return int(self.local_bytes * self.n_send / self.n_total)


def runtime_params(session) -> dict:
    """`where` に埋める実行時の値。選び方は本番の読み手と同じ関数を使う（書き写さない）。"""
    meta, _ = database.get_macro_beta(session, with_loadings=False)
    return {"beta_run_id": meta["run_id"] if meta else None}


def resolve_where(raw_conn, replica: Replica, params: dict) -> Optional[str]:
    if not replica.where:
        return None
    with raw_conn.cursor() as cur:
        return cur.mogrify(replica.where, params).decode()


def _where_clause(where_sql: Optional[str]) -> str:
    return f" WHERE {where_sql}" if where_sql else ""


def _col_list(table: str) -> str:
    return ", ".join(f'"{c}"' for c in mc.table_columns(table))


def _relation_sizes(conn, tables: Sequence[str]) -> dict[str, int]:
    rows = conn.execute(text(
        "SELECT c.relname, pg_total_relation_size(c.oid) FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relname = ANY(:names)"
    ), {"names": list(tables)}).fetchall()
    return {name: int(size) for name, size in rows}


def checksum_sql(table: str, where_sql: Optional[str]) -> str:
    """行数と、列の物理順に依存しないチェックサム（`mirror_common.checksum_expr`）を1行で返す。"""
    expr = mc.checksum_expr(mc.table_columns(table))
    return f'SELECT count(*), {expr} FROM public."{table}"{_where_clause(where_sql)}'


def plan_local(src_conn, *, dump_dir: Optional[Path]) -> tuple[list[TablePlan], dict, list[tuple]]:
    """ローカルの1スナップショットの中で、送る行を数え、（dump_dir があれば）書き出して照合値も取る。

    `src_conn` は REPEATABLE READ・READ ONLY のトランザクションに入っていること。
    戻り値: (表ごとの計画, 実行時の値, 写す app_settings の行)
    """
    raw = src_conn.connection.dbapi_connection
    with Session(bind=src_conn) as s:
        params = runtime_params(s)
    sizes = _relation_sizes(src_conn, sent_tables())
    plans: list[TablePlan] = []
    for t in sent_tables():
        rep = REPLICA_PLAN[t]
        p = TablePlan(t, rep.mode, resolve_where(raw, rep, params))
        p.n_total = int(src_conn.execute(text(f'SELECT count(*) FROM public."{t}"')).scalar() or 0)
        p.local_bytes = sizes.get(t, 0)
        if dump_dir is None:
            p.n_send = (p.n_total if not p.where_sql else int(src_conn.execute(text(
                f'SELECT count(*) FROM public."{t}"{_where_clause(p.where_sql)}')).scalar() or 0))
        else:
            n, ck = src_conn.execute(text(checksum_sql(t, p.where_sql))).one()
            p.n_send, p.checksum = int(n), int(ck)
            p.dump_path = dump_dir / f"{t}.copy"
            with raw.cursor() as cur, open(p.dump_path, "wb") as f:
                cur.copy_expert(f'COPY (SELECT {_col_list(t)} FROM public."{t}"'
                                f'{_where_clause(p.where_sql)}) TO STDOUT', f)
        plans.append(p)
    settings = [tuple(r) for r in src_conn.execute(text(
        "SELECT key, value, updated_at FROM public.app_settings ORDER BY key")).fetchall()
        if is_footprint_key(r[0])]
    return plans, params, settings


# ── 事前の確認（Supabase のカタログだけ） ────────────────────────────────────

def usage_bytes(db_bytes: int) -> int:
    """Usage 画面の値に換算する（`check_egress_health` と同じ式・#1109）。"""
    return int(db_bytes) + DB_USAGE_GAP_BYTES


def projected_usage(current_usage: int, plans: Sequence[TablePlan]) -> int:
    """入れ替え後の Usage の見込み＝今 − 入れ替える表の今のサイズ ＋ 送る行の見込み。"""
    return (int(current_usage) - sum(p.dest_bytes or 0 for p in plans)
            + sum(p.est_bytes for p in plans))


def missing_columns(dest_cols: Mapping[str, Mapping[str, str]], tables: Sequence[str]) -> dict[str, list[str]]:
    """ローカル（ORM）にあって Supabase に無い列（守り 5）。表ごと無いときは `["(表が無い)"]`。"""
    out: dict[str, list[str]] = {}
    for t in tables:
        have = dest_cols.get(t) or {}
        if not have:
            out[t] = ["(表が無い)"]
            continue
        lack = [c for c in mc.table_columns(t) if c not in have]
        if lack:
            out[t] = lack
    return out


def refusals(plans: Sequence[TablePlan], current_usage: int,
             dest_cols: Mapping[str, Mapping[str, str]]) -> list[str]:
    """書く前に止める理由。空なら書いてよい。"""
    out: list[str] = []
    gaps = missing_columns(dest_cols, sent_tables() + ("app_settings",))
    for t, cols in gaps.items():
        out.append(f"Supabase に無い列: {t}: {', '.join(cols)}"
                   "（Render の新しい版のデプロイ＝init_db を待ってから流す）")
    proj = projected_usage(current_usage, plans)
    limit = MAX_PROJECTED_RATIO * DB_QUOTA_BYTES
    if proj > limit:
        out.append(f"入れ替え後の見込み {proj / 1e6:.1f}MB が上限 {DB_QUOTA_BYTES / 1e6:.0f}MB の "
                   f"{MAX_PROJECTED_RATIO:.0%} を超える（{proj / DB_QUOTA_BYTES:.1%}）")
    return out


def read_dest_catalog(dst_conn, plans: Sequence[TablePlan]) -> tuple[int, dict]:
    """Supabase のカタログを読む（行は読まない）。戻り値: (Usage 換算の今のサイズ, 列)。"""
    db_bytes = int(dst_conn.execute(text("SELECT pg_database_size(current_database())")).scalar() or 0)
    sizes = _relation_sizes(dst_conn, [p.table for p in plans])
    for p in plans:
        p.dest_bytes = sizes.get(p.table)
    cols = mc.schema_columns(dst_conn, sent_tables() + ("app_settings",))
    return usage_bytes(db_bytes), cols


# ── 入れ替え（Supabase） ──────────────────────────────────────────────────────

def copy_in(dst_conn, table: str, path: Path) -> None:
    """流し込んで、続けて統計を取り直す。

    TRUNCATE は表の統計（行数の見積り）を空にするので、autovacuum の ANALYZE が回るまで Render の
    検索の段取りが狂いうる。所有者でない `finapp_sync` に権限が無ければ PostgreSQL は WARNING を
    出して飛ばすだけ（エラーにならない）ので、同期は止めない。
    """
    raw = dst_conn.connection.dbapi_connection
    with raw.cursor() as cur, open(path, "rb") as f:
        cur.copy_expert(f'COPY public."{table}" ({_col_list(table)}) FROM STDIN', f)
        cur.execute(f'ANALYZE public."{table}"')


def replace_family(dst_conn, plans: Sequence[TablePlan], echo=print) -> None:
    """family の5表を1文で空にしてコミットし、親から順に流す（各表1トランザクション）。"""
    family = [p for p in plans if p.mode == MODE_FAMILY]
    names = ", ".join(f'public."{p.table}"' for p in family)
    with dst_conn.begin():
        with database.db_timeouts(dst_conn, lock=LOCK_TIMEOUT):
            dst_conn.execute(text(f"TRUNCATE {names}"))
    echo(f"  [family] TRUNCATE {len(family)} 表")
    for p in family:
        with dst_conn.begin():
            with database.db_timeouts(dst_conn, statement=COPY_TIMEOUT, lock=LOCK_TIMEOUT):
                copy_in(dst_conn, p.table, p.dump_path)
        echo(f"  [family] {p.table:30s} {p.n_send:>10,} 行")


def replace_swap(dst_conn, plan: TablePlan, echo=print) -> None:
    with dst_conn.begin():
        with database.db_timeouts(dst_conn, statement=COPY_TIMEOUT, lock=LOCK_TIMEOUT):
            dst_conn.execute(text(f'TRUNCATE public."{plan.table}"'))
            copy_in(dst_conn, plan.table, plan.dump_path)
    echo(f"  [swap]   {plan.table:30s} {plan.n_send:>10,} 行")


_UPSERT_SETTING = text(
    "INSERT INTO public.app_settings (key, value, updated_at) VALUES (:k, :v, :u) "
    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at")


def upsert_settings(dst_conn, rows: Sequence[tuple]) -> None:
    if not rows:
        return
    with dst_conn.begin():
        dst_conn.execute(_UPSERT_SETTING, [{"k": k, "v": v, "u": u} for k, v, u in rows])


def verify(dst_conn, plans: Sequence[TablePlan], settings: Sequence[tuple]) -> list[str]:
    """Supabase 側を全行で数え、ローカルで選んだ行の照合値と比べる（守り 8）。"""
    bad: list[str] = []
    with dst_conn.begin():
        with database.db_timeouts(dst_conn, statement=COPY_TIMEOUT):
            for p in plans:
                n, ck = dst_conn.execute(text(checksum_sql(p.table, None))).one()
                if (int(n), int(ck)) != (p.n_send, p.checksum):
                    bad.append(f"{p.table}: 行数 {n} / ローカル {p.n_send}、"
                               f"チェックサム {'一致' if int(ck) == p.checksum else '不一致'}")
            if settings:
                got = dict(dst_conn.execute(text(
                    "SELECT key, value FROM public.app_settings WHERE key = ANY(:keys)"),
                    {"keys": [k for k, _, _ in settings]}).fetchall())
                for k, v, _ in settings:
                    if got.get(k) != v:
                        bad.append(f"app_settings[{k}] が写っていない")
    return bad


def mark_synced(dst_conn, now: Optional[datetime] = None) -> str:
    """全表の照合が合った後に、同期時刻と同期自身の足跡を同じ時刻で書く。

    足跡の書式は batch_common と同じ（UTC の ISO・秒まで）。照合が合わなかった晩は書かないので、
    同期が止まれば Render でも閾値を過ぎた時点で「古い」と出る。
    """
    at = now or datetime.now(timezone.utc)
    stamp = at.isoformat(timespec="seconds")
    upsert_settings(dst_conn, [(k, stamp, at)
                               for k in (database.REPLICA_SYNCED_AT_KEY, *OWN_FOOTPRINT_KEYS)])
    return stamp


# ── 表示 ──────────────────────────────────────────────────────────────────────

def _mib(n: Optional[int]) -> str:
    return "-" if n is None else f"{n / 1024 ** 2:8.1f}"


def print_plan(plans: Sequence[TablePlan], params: dict, settings: Sequence[tuple],
               current_usage: Optional[int]) -> None:
    print(f"macro_beta の run: {params.get('beta_run_id')}")
    print(f"{'table':30s} {'mode':7s} {'送る行':>10s} {'全行':>10s} {'見込みMiB':>9s} {'今MiB':>8s}")
    for p in plans:
        print(f"{p.table:30s} {p.mode:7s} {p.n_send:>10,} {p.n_total:>10,} "
              f"{_mib(p.est_bytes)} {_mib(p.dest_bytes)}")
    print(f"app_settings: 足跡のキー {len(settings)} 件を upsert（{', '.join(k for k, _, _ in settings[:6])}"
          f"{' ...' if len(settings) > 6 else ''}）")
    skipped = tables_in(MODE_SKIP)
    print(f"送らない表: {', '.join(skipped)}")
    est = sum(p.est_bytes for p in plans)
    print(f"送る表の見込み: 計 {est / 1024 ** 2:.1f} MiB")
    if current_usage is not None:
        proj = projected_usage(current_usage, plans)
        peak = proj + max((p.est_bytes for p in plans if p.mode == MODE_SWAP), default=0)
        print(f"Supabase（Usage 換算）: 今 {current_usage / 1e6:.1f}MB ({current_usage / DB_QUOTA_BYTES:.1%})"
              f" -> 入れ替え後の見込み {proj / 1e6:.1f}MB ({proj / DB_QUOTA_BYTES:.1%})"
              f"・入れ替え中の山 {peak / 1e6:.1f}MB ({peak / DB_QUOTA_BYTES:.1%})"
              f"  [止める線 {MAX_PROJECTED_RATIO:.0%}]")


# ── main ──────────────────────────────────────────────────────────────────────

def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Render 用の写し（Supabase）をローカル正本から入れ替える")
    ap.add_argument("--apply", action="store_true", help="実際に入れ替える（既定はドライラン）")
    args = ap.parse_args(argv)

    src = source_endpoint()
    dest = dest_endpoint()
    print(f"source: {src.label}")
    print(f"dest  : {dest.label if dest else f'未設定（{ENV_DEST_URL}）'}")

    if args.apply:
        if dest is None:
            print(f"中止: {ENV_DEST_URL} が未設定です（.env に finapp_sync の接続 URL を足す）")
            return EXIT_REFUSED
        busy = other_batches_running()
        if busy:
            # 定時の実行は門（batch_gate・ADR-0090）で順番を待つのでここへは来ない。来るのは手で叩いたとき
            print(f"中止: 他のバッチが走っています: {', '.join(busy)}（終わってから叩き直す）")
            return EXIT_BUSY

    src_eng = mc.make_engine(src)
    dst_eng = mc.make_engine(dest) if dest else None
    try:
        with tempfile.TemporaryDirectory(prefix="render_sync_") as tmp:
            dump_dir = Path(tmp) if args.apply else None
            # ローカルは1つのスナップショットで読む（表どうしの時点を揃え、照合値と中身を一致させる）
            with src_eng.connect().execution_options(isolation_level="REPEATABLE READ") as sc:
                with sc.begin():
                    sc.execute(text("SET TRANSACTION READ ONLY"))
                    sc.execute(text("SET LOCAL client_encoding = 'UTF8'"))
                    plans, params, settings = plan_local(sc, dump_dir=dump_dir)

            if dst_eng is None:
                print_plan(plans, params, settings, None)
                print("（書き先が未設定なので、Supabase との比較はしていない）")
                return EXIT_OK

            with dst_eng.connect() as dc:
                dc.execute(text("SET client_encoding = 'UTF8'"))
                guard_connected_role(dc)
                dc.commit()
                current, cols = read_dest_catalog(dc, plans)
                dc.commit()
                print_plan(plans, params, settings, current)
                stop = refusals(plans, current, cols)
                for s in stop:
                    print(f"  [止める] {s}")
                if not args.apply:
                    print("ドライランです。入れ替えるには --apply")
                    return EXIT_REFUSED if stop else EXIT_OK
                if stop:
                    return EXIT_REFUSED

                print("[apply] 入れ替えます")
                replace_family(dc, plans)
                for p in plans:
                    if p.mode == MODE_SWAP:
                        replace_swap(dc, p)
                upsert_settings(dc, settings)
                print(f"  [settings] app_settings {len(settings)} 件")

                bad = verify(dc, plans, settings)
                if bad:
                    for b in bad:
                        print(f"  [NG] {b}")
                    print("照合が合わないので、同期時刻は書きません")
                    return EXIT_FAILED
                stamp = mark_synced(dc)
                print(f"[ok] 全 {len(plans)} 表の行数とチェックサムが一致。同期時刻 {stamp}")
                return EXIT_OK
    finally:
        src_eng.dispose()
        if dst_eng is not None:
            dst_eng.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
