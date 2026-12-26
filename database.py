"""
PostgreSQL スキーマ定義・ORM・upsert処理
テーブル構成:
  companies          — 企業マスタ（EDINETコード・証券コード・業種）
  financial_records  — BS/PL/CF 再分類済み年次財務データ
  stock_price_daily  — 日次株価
  stock_price_weekly — 週次株価
  collection_logs    — 収集ジョブログ
  macro_data         — マクロ経済指標
  xbrl_raw_documents — XBRL生データキャッシュ
  regression_results — OLS回帰結果キャッシュ
  app_settings       — アプリ設定（APP_PASSWORD 等）永続化
VIEW:
  financial_metrics  — 派生指標・Zスコア・成長率（financial_records から都度算出）
"""

import os, gzip, hashlib, inspect, json, logging, math, re, contextvars
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, date, timedelta, timezone
from pathlib import Path
from typing import Optional
from dotenv import load_dotenv
from sqlalchemy import (
    create_engine, event, Column, String, Integer, Float, Boolean, DateTime, Date,
    Text, UniqueConstraint, PrimaryKeyConstraint, Index, JSON, LargeBinary, ForeignKey, text, func,
    or_, tuple_
)
from sqlalchemy.orm import declarative_base, sessionmaker, relationship
from sqlalchemy.dialects.postgresql import insert as pg_insert

load_dotenv()

log = logging.getLogger(__name__)

# ── 接続先の解決（#481 B-1・#503 で既定を反転）────────────────────────────
# Supabase が Egress 超過で restricted になるとアプリも分析も動かせない（2026-07・2026-08 に
# 2回発生し、2回目は8日間停止）。切替口が `FINAPP_DB_TARGET`。
#
# **2026-08-20（#503・ADR-0038）に既定を prod → local へ反転した。** 正本がローカル
# PostgreSQL へ移ったので、既定は「正本を見る」でなければならない。2回目の停止の真因は
# Egress ではなく NANO の実効メモリ 408MB に DB が乗らないことで、VACUUM FULL 後も
# 余裕 13MB しか無い＝Supabase を正本に置く限り同じ停止が周期的に再発する。
#
# 反転はガードの向きも正す: 従来は「うっかり本番を叩く」が既定の側にあったが、いまは
# 明示的に `prod` と書いた人だけが Supabase へ触れる。prod を要るのは Render だけで、
# `render.yaml` が env に明示している。
#
# 解決ロジックだけを純関数に切り出しているのは、テストが `importlib.reload(database)` を
# 強いられないようにするため（reload すると engine が作り直され、db_egress のリスナが
# 死んだ engine ごとに積み上がる）。辞書を渡すだけで全分岐を検証できる。
_LOCAL_DEFAULT_URL = "postgresql://edinet:edinet@localhost:5432/financial_db"
_VALID_TARGETS = ("prod", "local")
_DEFAULT_TARGET = "local"


def _looks_local(url: str) -> bool:
    return "localhost" in url or "127.0.0.1" in url


def resolve_database_url(env) -> tuple[str, str]:
    """(target, url) を返す。副作用なし（`env` は os.environ 相当のマッピング）。

    - `FINAPP_DB_TARGET`: "local"（既定・#503）| "prod"。**未知の値は握りつぶさず ValueError**——
      `localhost` のような打ち間違いを黙って既定へ落とすと、本人は指定したつもりで別の DB を
      叩き続ける（この種の取り違えは事後にログから判別できない）。
    - **未設定かつ `RENDER` があれば prod**（Render は `RENDER=true` を必ず設定する）。
      `render.yaml` の env が反映されない構成でも Render が空の DB を掴まないための保険。
    - local: `DATABASE_URL_LOCAL` → 無ければ `_LOCAL_DEFAULT_URL`。
    - prod:  `DATABASE_URL` → 無ければ同じローカル既定へフォールバック（後方互換）。

    ガードは2種で**強さを変えてある**:

    - **local 指定なのに解決先がリモート → RuntimeError**。ミラーのつもりで本番へ書く事故を
      確実に止める。既定が local になった（#503）ことでこの経路が既定側へ来たが、
      `DATABASE_URL_LOCAL` を設定していなければローカル既定に落ちるので発火しない。
      発火するのは「local と言いながらリモート URL を渡した」場合だけで、それは事故である。
    - **prod 指定で DATABASE_URL 未設定（＝ローカルへフォールバック）→ 警告どまり**。
      ここを raise にしてはいけない——過去に `ci.yml` が `DATABASE_URL` を渡さず prod 既定で
      走っていた（例外にすると CI が全滅する）。既定反転後の CI は local 経路を通るが、
      **prod を明示する Render 側でこの分岐が生きている**ので緩さは維持する。
      代わりに警告と画面バッジ（/api/system/info）で見せる。
    """
    # 明示 > Render 検知 > 既定（local）。**Render だけは既定を反転させない。**
    #
    # `render.yaml` の envVars に `FINAPP_DB_TARGET: prod` を書いてあるが、既存サービスが
    # Blueprint 管理下にない場合、その値は反映されない（ダッシュボード側の設定が正）。
    # 反映されないまま既定の local へ落ちると、Render は localhost を見て
    # **「接続失敗」ではなく「空の DB に繋がって 0 件」**になる（#481 B-0 と同型の静かな壊れ方）。
    # `RENDER` は Render が必ず `true` で設定する環境変数なので、設定漏れの保険になる。
    # https://render.com/docs/environment-variables
    explicit = (env.get("FINAPP_DB_TARGET") or "").strip().lower()
    if explicit:
        target = explicit
    elif env.get("RENDER"):
        target = "prod"
    else:
        target = _DEFAULT_TARGET
    if target not in _VALID_TARGETS:
        raise ValueError(
            f"FINAPP_DB_TARGET が不正: {target!r}（有効なのは {' / '.join(_VALID_TARGETS)}）"
        )

    if target == "local":
        url = env.get("DATABASE_URL_LOCAL") or _LOCAL_DEFAULT_URL
    else:
        url = env.get("DATABASE_URL") or _LOCAL_DEFAULT_URL

    # Supabase/Heroku は "postgres://" を返すが SQLAlchemy 2.x は "postgresql://" が必要
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql://", 1)

    if target == "local" and not _looks_local(url):
        raise RuntimeError(
            "FINAPP_DB_TARGET=local ですが接続先がローカルではありません: "
            f"{mask_url(url)}\n"
            "  DATABASE_URL_LOCAL を localhost / 127.0.0.1 のものにするか、指定を外してください"
            f"（未指定なら {_LOCAL_DEFAULT_URL} が使われます）。"
        )
    if target == "prod" and not env.get("DATABASE_URL"):
        log.warning(
            "DATABASE_URL が未設定のため、ローカル既定 %s へフォールバックします"
            "（FINAPP_DB_TARGET=prod）。本番のつもりなら .env を確認してください。",
            _LOCAL_DEFAULT_URL,
        )
    return target, url


def mask_url(url: str) -> str:
    """接続文字列のパスワードを伏せる（ログ・例外メッセージ用）。"""
    return re.sub(r"://([^:/@]+):[^@]*@", r"://\1:***@", url)


def resolve_migration_url(env, target: str, url: str) -> Optional[str]:
    """起動時の書き込み（`init_db()` の DDL など）だけに使う接続 URL（#1100）。無ければ None。

    Render の常用接続（`DATABASE_URL`）を SELECT 中心のロールへ絞れるように、所有者ロールの URL を
    `DATABASE_MIGRATION_URL` で別に渡せるようにする。未設定なら None＝常用の接続で今までどおり。

    - **prod のときだけ使う。** local では設定されていても無視する——ローカルから本番の Postgres へ
      書く経路をコードとして持たない（ADR-0035・ADR-0038）。
    - **接続先（ホスト・ポート・DB 名）が `url` と違えば RuntimeError。** 別の DB を移行して、
      常用側は古いスキーマのまま読む事故を起動時に止める。ロール（ユーザー名）は違ってよい。
    """
    from sqlalchemy.engine import make_url
    raw = (env.get("DATABASE_MIGRATION_URL") or "").strip()
    if not raw:
        return None
    if target != "prod":
        log.info("DATABASE_MIGRATION_URL は FINAPP_DB_TARGET=prod のときだけ使う（%s では無視）", target)
        return None
    if raw.startswith("postgres://"):
        raw = raw.replace("postgres://", "postgresql://", 1)
    a, b = make_url(raw), make_url(url)
    if (a.host, a.port or 5432, a.database) != (b.host, b.port or 5432, b.database):
        raise RuntimeError(
            "DATABASE_MIGRATION_URL の接続先が DATABASE_URL と違います: "
            f"{mask_url(raw)} / {mask_url(url)}（ロールだけを変えた同じ DB の URL を渡してください）"
        )
    return raw


DB_TARGET, DATABASE_URL = resolve_database_url(os.environ)
DATABASE_MIGRATION_URL = resolve_migration_url(os.environ, DB_TARGET, DATABASE_URL)

# ローカル以外（クラウドDB）は SSL を強制し、コネクション数を抑える
_is_local = _looks_local(DATABASE_URL)


def db_target_info() -> dict:
    """接続先の表示用サマリ。**接続文字列そのものはブラウザへ渡さない**（/api/system/info）。"""
    label = "ローカル" if _is_local else "本番"
    where = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0] if _is_local else "Supabase"
    return {"db_target": DB_TARGET, "db_is_local": _is_local, "db_label": f"{label}（{where}）"}


def guard_local_target() -> None:
    """ローカル正本以外へは繋がない・書かない（ADR-0038・ADR-0081: Supabase の Postgres へ書くのは
    `scripts/render_sync.py` だけで、それ以外のスクリプトは書かない）。

    ローカル専用の修復スクリプト（`scripts/refetch_financials.py` 等）が実行の最初に呼ぶ。
    **唯一の定義はここ**（#872）——スクリプトごとに写すと、接続先の判定を変えたときに1本だけ
    古い式が残り、その1本がエラーなく本番へ繋がる。モジュール変数は呼ばれた時点で読む
    （テストが `DB_TARGET` / `_is_local` を差し替えたとき、その差し替えが効くように）。
    """
    if DB_TARGET != "local" or not _is_local:
        raise SystemExit(
            f"接続先が local ではありません（FINAPP_DB_TARGET={DB_TARGET!r} / "
            f"is_local={_is_local}）。このスクリプトはローカル正本専用です。"
        )

_connect_args ={} if _is_local else {"sslmode": "require"}
_pool_size    = 10 if _is_local else 3
_max_overflow = 20 if _is_local else 5

# ── セッション設定（#565・ADR-0043）─────────────────────────────────────────
# **接続先ごとの既定値に依存した仮定は、例外を出さずに壊れる。**
#
# DateTime 列は `timestamp without time zone`（naive）なのに、Python 側は
# `datetime.now(timezone.utc)`（aware UTC）を渡している。psycopg2 は aware のまま送るので、
# PG は naive 列へキャストする際に**セッション TZ でローカル時刻へ変換して tz を落とす**。
# セッション TZ が UTC なら UTC naive、`Asia/Tokyo` なら **JST naive** が入る。
# 表示側（`api._utc_to_jst_str`）は前者を仮定して +9h するので、後者だと 9 時間先の時刻が出る。
#
# Supabase は既定 `TimeZone=UTC` なので仮定が成立していたが、#503 で正本をローカル PG
# （実測 `TimeZone=Asia/Tokyo`・サーバ設定なので全クライアントが継承）へ移した瞬間に崩れた。
# **どちらも「接続できて書き込みも成功する」ので沈黙する**（#508 と同型）。
#
# したがって設定は「読む人が思い出すもの」ではなく**接続に付いてくるもの**にする。
# ここが唯一の源で、`scripts/mirror_common._SESSION_FIXES` はこれを再利用する
# （かつて mirror 側だけが TimeZone を固定していた＝経路ごとに正しさが違う状態だった）。
#
# `extra_float_digits` はここには含めない。ミラーはチェックサムのために float の text 表現を
# 17桁へ固定する必要があるが、アプリ経路でそれを変えるのは #565 の範囲外。
SESSION_FIXES = (
    "SET TimeZone = 'UTC'",
    "SET DateStyle = 'ISO, YMD'",
)

engine = create_engine(
    DATABASE_URL,
    pool_size=_pool_size,
    max_overflow=_max_overflow,
    pool_pre_ping=True,
    pool_recycle=180,
    connect_args=_connect_args,
    echo=False,
)


@event.listens_for(engine, "connect")
def _apply_session_fixes(dbapi_conn, _record):      # noqa: ANN001
    """新しい DBAPI 接続ごとに `SESSION_FIXES` を流す（プールの再接続でも効く）。"""
    cur = dbapi_conn.cursor()
    try:
        for sql in SESSION_FIXES:
            cur.execute(sql)
    finally:
        cur.close()


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

# Egress 台帳（#478）。全プロセス（GHA バッチ・ローカル CLI・Render）で「どのクエリが何行
# 引いたか」を常時記録し、プロセス単位の上限を超えたら例外で止める。結果セットを消費しない
# ので既存の挙動には干渉しない。詳細と較正の由来は db_egress.py の docstring。
import db_egress          # noqa: E402  （engine 定義後でないと張れない）
db_egress.install(engine)


@contextmanager
def migration_engine():
    """起動時の書き込み（`init_db()` と lifespan の残り2つ）に使う engine（#1100・ADR-0038 追補）。

    `DATABASE_MIGRATION_URL` が無ければ常用の `engine` をそのまま渡す（今までと同じ）。あれば所有者
    ロールの engine を作り、**セッション設定と Egress 台帳を常用と同じものを付けて**（書き写さない・
    ADR-0043）渡し、抜けるときに閉じる。起動の後まで所有者ロールの接続を持ち続けないため。
    """
    if not DATABASE_MIGRATION_URL:
        yield engine
        return
    eng = create_engine(DATABASE_MIGRATION_URL, pool_size=2, max_overflow=0, pool_pre_ping=True,
                        connect_args=_connect_args, echo=False)
    event.listen(eng, "connect", _apply_session_fixes)
    db_egress.install(eng)
    try:
        yield eng
    finally:
        eng.dispose()


# ── タイムアウトの局所上書き（#470 / #471）────────────────────────────────────
# Supabase の postgres ロールは `statement_timeout=2min` / `lock_timeout=0` が既定
# （2026-08-09 実測）。この 2min は GHA↔Supabase の高レイテンシで走る重い1文
# （一括 UPDATE・大量 upsert・VACUUM FULL）には足りず、
#   - #470: 夜間差分収集が `update_market_data_from_history` で 2分16秒後に落ちた
#   - #471: 週次 VACUUM FULL が 2分01秒で打ち切られた（過去実測は 92MB→43MB で 9.1秒）
# として**同じ日に2本のワークフローを落とした**。
#
# 引き上げは **その文の実行中だけ**にする。プロセス全体やロール既定を書き換えると、
# 想定外の暴走クエリまで 2min で止まらなくなり、API/分析経路の安全網が消える。
#
# `lock_timeout` も併せて明示できる。既定の 0（無制限待ち）は、ACCESS EXCLUSIVE を取る
# 処理が「取れるまで待ち続けて statement_timeout で殺される」形になり、**待ち超過なのか
# 処理自体が重いのかログから区別できない**（#471 がまさにこれ・ADR-0025 に同型の前例）。
_TIMEOUT_VALUE_RE = re.compile(r"^(0|\d+(ms|s|min))$")

# スキーマ移行（DDL）が待つ上限（#597・ADR-0048）。既定 0（無制限）のままだと、長時間バッチが
# AccessShareLock を握っている間に `init_db()` を呼んだ側が**無言で待ち続ける**。さらに待機中の
# ACCESS EXCLUSIVE の後ろに後続のロック要求が並ぶため、同じ表に触る新しいクエリまで詰まる。
# 短く切って明示的な失敗にする＝ハングより診断できる。指紋ゲートが効いている定常状態では
# そもそも DDL を発行しないので、ここが効くのは実際に移行が要る回だけ。
DDL_LOCK_TIMEOUT = os.environ.get("FINAPP_DDL_LOCK_TIMEOUT", "5s")


@contextmanager
def db_timeouts(db, *, statement: Optional[str] = None, lock: Optional[str] = None):
    """`with` の内側だけ Postgres の statement_timeout / lock_timeout を差し替える。

    db: Session でも Connection でもよい（どちらも `.execute()` を持つ）。
    値は `'0'`（無制限）/ `'90s'` / `'10min'` 形式。**Postgres 以外では no-op**
    （テストは SQLite で走るため、SET を投げると全件落ちる）。

    抜けるときは `RESET` で必ず戻す。接続はプールへ返って他の処理に再利用されるため、
    差し替えたまま返すと引き上げが無関係な経路へ漏れる。例外で aborted transaction に
    なっていると RESET 自体が失敗するが、その場合は呼び出し側の rollback が
    `SET`（トランザクショナル）ごと巻き戻すので放置してよい。
    """
    for v in (statement, lock):
        if v is not None and not _TIMEOUT_VALUE_RE.match(v):
            raise ValueError(f"タイムアウト値の書式が不正: {v!r}（例 '0' / '90s' / '10min'）")

    bind = getattr(db, "bind", None) or db
    if bind.dialect.name != "postgresql":
        yield
        return

    applied = []
    for name, value in (("statement_timeout", statement), ("lock_timeout", lock)):
        if value is None:
            continue
        db.execute(text(f"SET {name} = '{value}'"))
        applied.append(name)
    try:
        yield
    finally:
        for name in applied:
            try:
                db.execute(text(f"RESET {name}"))
            except Exception:   # aborted transaction 中。rollback が SET ごと巻き戻す
                log.debug("RESET %s に失敗（rollback 待ち）", name)


# ── 1. 企業マスタ ──────────────────────────────────────────────────────────

class Company(Base):
    __tablename__ = "companies"

    id           = Column(Integer, primary_key=True, autoincrement=True)
    edinet_code  = Column(String(10), unique=True, nullable=False, index=True)
    sec_code     = Column(String(6),  index=True)          # 証券コード4桁
    name         = Column(String(200), nullable=False)
    name_en      = Column(String(200))
    industry     = Column(String(100))                     # 業種（東証33業種。JPX が正本・JPX に無い上場社の空欄だけ EDINET 提出者業種で補完・#784）
    market       = Column(String(50))                      # プライム/スタンダード/グロース/PRO Market。**最新の表示用**（夜間に data_j の断面から埋める・#1015）。時点が要る用途は jpx_listing_snapshots
    fiscal_month = Column(Integer)                         # 決算月
    accounting_standard = Column(String(20))               # JGAAP/IFRS/US-GAAP
    issued_shares = Column(Float, nullable=True)           # 発行済株式数（J-Quants 取得・最新値）
    is_active     = Column(Boolean, nullable=False, default=True)  # 上場中フラグ（J-Quants /equities/master 突合で自動更新。#315・#462。地方単独上場は株価で判定・#779）
    delisted_date = Column(Date, nullable=True)             # is_active=False へ遷移した日（再上場等で復帰した場合はNoneへ戻す）
    # 解決済みの Yahoo ティッカーサフィックス（".S"=札証 / ".F"=福証・#555）。
    # **NULL は「未解決＝.T（東証）で試す」の1つの意味しか持たない**（3状態目を作らない
    # ＝#475 のバックオフが状態を DB に持たない利点を壊さない）。値が入るのは
    # scripts/resolve_price_suffix.py が meta.exchangeName を突合して採用した社だけ。
    # `market` 列（プライム/スタンダード/グロース）とは別物なので混同しないこと。
    yahoo_suffix  = Column(String(4), nullable=True)
    # プローブの棄却理由（#560）。`scripts/resolve_price_suffix.reject_bucket` の4分類
    # （mismatch / empty / placeholder / not_found）。**採用できた社と未プローブの社は NULL**。
    #
    # **`yahoo_suffix` の NULL の意味は変えない**（未解決＝.T で試す）。この列が答えるのは
    # 「**なぜ**未解決なのか」だけで、解決の3状態目ではない。分けてあるのは打ち手が違うから:
    #   empty       … 取引所も実名も正しく返るがバーが0本＝**その取引所で再プローブする価値がある**
    #                  （札証/福証の5社。東証には居ないので .T は永久に当たらない）
    #   placeholder … Yahoo の空箱（YHD・currency も名前も無い）＝東証を廃止された大型株
    #   not_found   … Yahoo が知らない
    # 分類自体は #555 から `reject_bucket` が持っていたが、**printf されて消えていた**ため
    # 「取引所は分かっているのに絞り込めない」状態だった（#560）。
    yahoo_probe_bucket = Column(String(16), nullable=True)
    created_at   = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at   = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    records = relationship("FinancialRecord", back_populates="company",
                           cascade="all, delete-orphan")

    def __repr__(self):
        return f"<Company {self.sec_code} {self.name}>"


# ── 2. 財務レコード（BS/PL/CF 再分類済み） ────────────────────────────────

class FinancialRecord(Base):
    __tablename__ = "financial_records"
    __table_args__ = (
        # 開示粒度(period_type)を含む複合一意（Issue #219② フェーズB）。半期(H1)行は通期と
        # period_end が異なるため旧3列制約でも衝突しないが、訂正再開示や同一 period_end の
        # 別粒度を厳密に区別するため period_type を制約に含める。名称も _pt を付けて改称。
        UniqueConstraint("edinet_code", "year", "period_end", "period_type",
                         name="uq_edinet_year_period_pt"),
        Index("ix_sec_year", "sec_code", "year"),
        Index("ix_industry_year", "industry", "year"),
        Index("ix_period_type", "period_type"),   # financial_metrics VIEW の annual フィルタ用
    )

    id           = Column(Integer, primary_key=True, autoincrement=True)
    edinet_code  = Column(String(10), ForeignKey("companies.edinet_code"), nullable=False)
    sec_code     = Column(String(6))
    company_name = Column(String(200))
    industry     = Column(String(100))
    market       = Column(String(50))
    year         = Column(Integer, nullable=False)
    period_end   = Column(Date, nullable=True)              # 決算期末日
    doc_id       = Column(String(20))                      # EDINET書類管理番号
    source       = Column(String(50), default="EDINET_XBRL")
    accounting_standard = Column(String(20))
    # ── 開示粒度（Issue #219② フェーズA）─────────────────────────────────────
    # period_type: annual/H1/Q1/Q2/Q3。既存行・通期収集は既定 'annual'。半期報告書(H1)等の
    # 非通期行を同一テーブルに同居させるための識別列。financial_metrics VIEW は
    # WHERE period_type='annual' で通期のみを露出し既存プラグインを完全不変に保つ（年度単位の
    # Zスコア/成長率 WINDOW が期間混在で壊れるのを防ぐ）。非通期行は period_type<>'annual' で参照。
    # ※フェーズB（半期収集）で UNIQUE 制約に period_type を追加する（現状は非通期行ゼロで衝突なし）。
    period_type  = Column(String(10), nullable=False, default="annual")
    filing_date  = Column(Date, nullable=True)             # 提出日（point-in-time 基準・リーク防止用）

    # ── BS（貸借対照表）再分類項目。info["xbrl"] = この列へ集約する生タグ群（多対一） ──
    bs_total_assets         = Column(Float, info={"xbrl": ["Assets", "AssetsIFRS", "TotalAssetsUSGAAPSummaryOfBusinessResults"]})  # 総資産
    bs_current_assets       = Column(Float, info={"xbrl": ["CurrentAssets", "CurrentAssetsIFRS"]})  # 流動資産
    # 売上債権＝BS に載る売上債権の行。IFRS の TradeAndOtherReceivables… は「その他の債権」を含み、日本基準の
    # …AndContractAssets（収益認識基準後の「受取手形、売掛金及び契約資産」「売掛金及び契約資産」）は契約資産を
    # 含む。未登録だと注記の「売掛金」か単体の値が入り、#896 の後は空欄になっていた（#904・実物: 8093 S100W0AA）。
    # 注記の内訳の「売掛金」は BS の行に負ける（collector_financials._TAGS_LOSING_TIES）
    bs_receivables          = Column(Float, info={"xbrl": ["NotesAndAccountsReceivableTrade", "AccountsReceivableTrade", "NotesAndAccountsReceivableTradeAndContractAssets", "AccountsReceivableTradeAndContractAssets", "TradeAndOtherReceivablesCurrentIFRS"]})  # 売上債権
    bs_inventory            = Column(Float, info={"xbrl": ["Inventories", "InventoriesIFRS"]})  # 棚卸資産
    # IFRS の連結 BS の小計は日本基準の名前に IFRS を付けた形ではない（#935・2019〜2025 年度の通期と H1 で同じ）:
    # 非流動資産 NonCurrentAssetsIFRS（C が大文字）・流動負債 TotalCurrentLiabilitiesIFRS・非流動負債
    # NonCurrentLabilitiesIFRS（**タクソノミ自体の綴り。Liabilities へ直すと拾えなくなる**）。…NoncurrentAssetsIFRS 等の
    # 旧い登録名はどの書類にも無いが、消しても得るものが無いので残す
    bs_noncurrent_assets    = Column(Float, info={"xbrl": ["NoncurrentAssets", "NonCurrentAssetsIFRS", "NoncurrentAssetsIFRS"]})  # 固定資産
    # 建物及び構築物（純額のみ）。BuildingsAndStructures（Net無し）は取得原価=グロスで bs_ppe_total（純額）を超え
    # balance invariant を壊すため除外。代替綴り BuildingsNet・IFRS 純額 BuildingsAndStructuresIFRS を採用。
    bs_buildings            = Column(Float, info={"xbrl": ["BuildingsAndStructuresNet", "BuildingsNet", "BuildingsAndStructuresIFRS"]})  # 建物及び構築物（純額）
    # 機械装置（純額のみ）。MachineryAndEquipment/MachineryAndVehicles（Net無し）はグロスのため除外。
    # MachineryEquipmentAndVehiclesNet は「機械装置及び運搬具（純額）」の別名タグ（実XBRL診断で確認済み）。
    bs_machinery            = Column(Float, info={"xbrl": ["MachineryAndEquipmentNet", "MachineryEquipmentAndVehiclesNet"]})  # 機械装置及び運搬具（純額）
    bs_ppe_total            = Column(Float, info={"xbrl": ["PropertyPlantAndEquipment", "PropertyPlantAndEquipmentIFRS"]})  # 有形固定資産合計（内訳=建物+機械等の整合用。C2）
    bs_intangible_assets    = Column(Float, info={"xbrl": ["IntangibleAssets", "IntangibleAssetsIFRS", "GoodwillAndIntangibleAssetsIFRS"]})  # 無形固定資産
    bs_investments_other_assets = Column(Float, info={"xbrl": ["InvestmentsAndOtherAssets"]})  # 投資その他の資産合計（JGAAP固定資産構造。C2）
    bs_cash                 = Column(Float, info={"xbrl": ["CashAndCashEquivalents", "CashAndCashEquivalentsIFRS", "CashAndCashEquivalentsUSGAAPSummaryOfBusinessResults"]})  # 現金・預金
    # 投資有価証券（清原式ネットキャッシュ用）。IFRS は非流動その他金融資産で近似（流動性の高い金融資産は別科目のため除外）
    bs_investment_securities = Column(Float, info={"xbrl": ["InvestmentSecurities", "InvestmentsInSecurities", "ShortTermInvestmentSecurities", "OtherFinancialAssetsNonCurrentIFRS"]})  # 投資有価証券
    bs_total_liabilities    = Column(Float, info={"xbrl": ["Liabilities", "LiabilitiesIFRS"]})  # 総負債
    bs_current_liabilities  = Column(Float, info={"xbrl": ["CurrentLiabilities", "TotalCurrentLiabilitiesIFRS", "CurrentLiabilitiesIFRS"]})  # 流動負債（IFRS の名前は bs_noncurrent_assets の注記）
    bs_payables             = Column(Float, info={"xbrl": ["NotesAndAccountsPayableTrade", "AccountsPayableTrade", "TradeAndOtherPayablesCurrentIFRS"]})  # 買掛金（仕入債務）
    bs_noncurrent_liabilities = Column(Float, info={"xbrl": ["NoncurrentLiabilities", "NonCurrentLabilitiesIFRS", "NoncurrentLiabilitiesIFRS"]})  # 固定負債（同上・綴りはタクソノミのまま）
    # 有利子負債の構成要素（#920・ADR-0067）。1つの列には1つのタグの値しか入らない（_apply_row は合算しない）
    # ので、構成要素ごとに列を持ち、合計は VIEW の `interest_bearing_debt` で作る（D/E の分子・#926）。
    # どの列を足すかの唯一の源は下の `INTEREST_BEARING_DEBT_COLUMNS`。
    # IFRS の会社は連結の BS を「社債及び借入金」「有利子負債」「借入金」「長期債務」の流動・非流動で載せる
    # （jpigp_cor の標準タグ。実物: 三菱商事 S100YB25・トヨタ S100Y8NY・日立 S100YGBO・リクルート S100YDHL）。
    # これを下の2列へ別名として登録するので、**IFRS の行だけ2列の意味が広い**（社債と1年内返済分を含む）。
    # IFRS の行は下の新しい3列と社債の列が空なので、構成要素を足しても二重計上にはならない。
    # 独自拡張のタグ（日立・ソニーの1年内償還の長期債務、ホンダの資金調達に係る債務等）は登録しない（#852）
    bs_short_term_debt      = Column(Float, info={"xbrl": ["ShortTermLoansPayable", "BondsAndBorrowingsCLIFRS", "InterestBearingLiabilitiesCLIFRS", "BorrowingsCLIFRS"]})  # 短期借入金（IFRS は流動の社債及び借入金）
    bs_long_term_debt       = Column(Float, info={"xbrl": ["LongTermLoansPayable", "BondsAndBorrowingsNCLIFRS", "InterestBearingLiabilitiesNCLIFRS", "BorrowingsNCLIFRS", "LongTermDebtNCLIFRS"]})  # 長期借入金（IFRS は非流動の社債及び借入金）
    bs_bonds_payable        = Column(Float, info={"xbrl": ["BondsPayable"]})  # 社債
    # 日本基準の連結 BS の行（実物: 住友不動産 S100YI5D・JR東日本 S100YC7N・三井不動産 S100YHUO・東京ガス S100YH8W）
    bs_current_portion_long_term_debt = Column(Float, info={"xbrl": ["CurrentPortionOfLongTermLoansPayable"]})  # 1年内返済予定の長期借入金
    bs_commercial_paper     = Column(Float, info={"xbrl": ["CommercialPapersLiabilities"]})  # コマーシャル・ペーパー
    bs_current_portion_bonds_payable = Column(Float, info={"xbrl": ["CurrentPortionOfBonds"]})  # 1年内償還予定の社債
    # 純資産（連結）。US-GAAP は「株主資本」「純資産額(NCI含む)」のどちらか一方のみ載る企業があり両方登録（同優先度では先勝ち）
    bs_total_equity         = Column(Float, info={"xbrl": ["Equity", "NetAssets", "EquityIFRS", "EquityAttributableToOwnersOfParentUSGAAPSummaryOfBusinessResults", "EquityIncludingPortionAttributableToNonControllingInterestUSGAAPSummaryOfBusinessResults"]})  # 純資産（連結）
    bs_equity_parent        = Column(Float, info={"xbrl": ["EquityAttributableToOwnersOfParent", "EquityAttributableToOwnersOfParentIFRS"]})  # 親会社株主帰属持分（IFRS）
    bs_paid_in_capital      = Column(Float, info={"xbrl": ["CapitalStock", "IssuedCapitalIFRS"]})  # 資本金
    bs_retained_earnings    = Column(Float, info={"xbrl": ["RetainedEarnings", "RetainedEarningsIFRS"]})  # 利益剰余金
    # 1株純資産。IFRS の EquityToAssetRatioIFRSSummaryOfBusinessResults は名前に反して EDINET のラベルが
    # 「１株当たり親会社所有者帰属持分（IFRS）、経営指標等」（比率は RatioOfOwnersEquityToGrossAssetsIFRS…）。
    # 登録しないと IFRS の会社は単体の NetAssetsPerShare しか当たらず、#896 の規則で空欄になる（実物: トヨタ S100Y8NY）
    bs_bps                  = Column(Float, info={"xbrl": ["BookValuePerShare", "NetAssetsPerShareSummaryOfBusinessResults", "EquityAttributableToOwnersOfParentPerShareUSGAAPSummaryOfBusinessResults", "EquityToAssetRatioIFRSSummaryOfBusinessResults"]})  # 1株純資産

    # ── PL（損益計算書）再分類項目 ──────────────────────────────────────
    # 売上高。生 OperatingRevenue1（PL本体）は登録しない: 金融持株会社が単体営業収益を誤採用するため
    # Summary 変種のみ採用。NetSalesIFRS はソニー等が Revenue でなく NetSales を使う IFRS 企業対策。
    # Revenue2IFRS は売上を「収益」と呼ぶ IFRS 企業の標準タグ、OperatingRevenuesIFRS(KeyFinancialData) は
    # 「営業収益」を独自拡張でタグ付けする IFRS 企業（トヨタ等）。どれも無いと連結の売上が1つも一致せず、
    # 単体の NetSales（NonConsolidatedMember）が採られていた（#852）。独自拡張の名前は合計を指すものだけ足す
    # （トヨタ自身の SalesOfProductsIFRS が商品・製品売上だけの内訳であるように、似た名前が内訳を指しうる）。
    pl_revenue              = Column(Float, info={"xbrl": [
        "NetSales", "Revenues", "NetRevenues", "OperatingRevenues", "Revenue",
        "OperatingRevenue1SummaryOfBusinessResults",
        "RevenueIFRS", "RevenueIFRSSummaryOfBusinessResults",
        "Revenue2IFRS", "Revenue2IFRSSummaryOfBusinessResults",
        "OperatingRevenuesIFRS", "OperatingRevenuesIFRSKeyFinancialData",
        "NetSalesIFRS", "NetSalesIFRSSummaryOfBusinessResults",
        "RevenuesUSGAAPSummaryOfBusinessResults",
        # 業種独特の様式で損益計算書に NetSales 等を持たない社の売上の合計（#1468）。同じ書類に上のタグが
        # あれば負ける（collector_financials._TAGS_LOSING_TIES）。実物: 建設 きんでん S100YFY8・千代田化工
        # S100YEDH・電力 東北電力 S100YEK2（経営指標等の売上高）、東宝 S100Y5O3・アミューズ S100YBX4（営業収入）、
        # スカイマーク S100YJR8（経営指標等の営業収入・単体のみ）、博報堂DY S100YHXU（経営指標等の収益）
        "NetSalesSummaryOfBusinessResults",
        "OperatingRevenue2", "OperatingRevenue2SummaryOfBusinessResults",
        "OperatingRevenuesSummaryOfBusinessResults", "RevenueSummaryOfBusinessResults",
        # 同上の2回目（#1468）。完成工事高だけの建設業（日本電設 S100YGLL・東洋エンジ S100YI4K・新日本空調
        # S100YDMT・レイズネクスト S100YDME）、営業総収入のコンビニ（ミニストップ S100Y4UH）、IFRS の営業収益
        # （Jトラスト S100XSDT）
        "NetSalesOfCompletedConstructionContractsSummaryOfBusinessResults",
        "GrossOperatingRevenue", "GrossOperatingRevenueSummaryOfBusinessResults",
        "OperatingRevenueIFRS", "OperatingRevenueIFRSSummaryOfBusinessResults",
        # 同上の3回目（#1488）。広告業の総売上高（セーラー広告 S100YEAK）、事業収益（サスメド S100Z4GF・単体のみ）
        "GrossSales", "GrossSalesKeyFinancialData", "BusinessRevenue", "BusinessRevenueKeyFinancialData",
    ]})  # 売上高
    pl_cost_of_sales        = Column(Float, info={"xbrl": ["CostOfSales", "CostOfSalesIFRS"]})  # 売上原価
    pl_gross_profit         = Column(Float, info={"xbrl": ["GrossProfit", "GrossProfitIFRS"]})  # 売上総利益
    # 連結を作る会社の書類では、財務諸表の列に単体（NonConsolidatedMember）の値を採らない（#896）。
    # 連結の値が書類にあるのに登録していないタグは足す（例: IFRS の販管費・EPS。実物 トヨタ S100Y8NY・S100WYZE）。
    pl_sga                  = Column(Float, info={"xbrl": ["SellingGeneralAndAdministrativeExpenses", "SellingGeneralAndAdministrativeExpensesIFRS"]})  # 販売費及び一般管理費
    pl_operating_profit     = Column(Float, info={"xbrl": ["OperatingIncome", "OperatingProfit", "ProfitFromOperatingActivities", "OperatingProfitLossIFRS", "ProfitFromOperatingActivitiesIFRS"]})  # 営業利益
    pl_nonoperating_income  = Column(Float)   # 営業外損益（純額）= 経常利益 - 営業利益（派生列・tagなし）
    pl_ordinary_profit      = Column(Float, info={"xbrl": ["OrdinaryIncome"]})  # 経常利益（JGAAP概念。IFRS/US-GAAP の連結では NULL・#896）
    pl_pretax_profit        = Column(Float, info={"xbrl": ["IncomeBeforeIncomeTaxes", "ProfitLossBeforeTaxIFRS", "ProfitLossBeforeTaxIFRSSummaryOfBusinessResults", "ProfitLossBeforeTaxUSGAAPSummaryOfBusinessResults", "ProfitLossBeforeIncomeTaxes"]})  # 税前利益（JGAAP=IncomeBeforeIncomeTaxes / IFRS=ProfitLossBeforeTaxIFRS。旧ProfitLossBeforeIncomeTaxesは誤りだが互換で末尾保持）
    pl_net_income           = Column(Float, info={"xbrl": ["NetIncomeLoss", "ProfitLoss", "ProfitLossIFRS", "NetIncomeLossAttributableToOwnersOfParentUSGAAPSummaryOfBusinessResults"]})  # 当期純利益
    pl_net_income_attr      = Column(Float, info={"xbrl": ["ProfitLossAttributableToOwnersOfParent", "ProfitLossAttributableToOwnersOfParentIFRS"]})  # 親会社帰属純利益（IFRS）
    pl_eps                  = Column(Float, info={"xbrl": ["EarningsPerShare", "BasicEarningsLossPerShare", "BasicEarningsLossPerShareSummaryOfBusinessResults", "BasicEarningsLossPerShareIFRS", "EarningsPerShareIFRS", "BasicEarningsLossPerShareUSGAAPSummaryOfBusinessResults", "BasicEarningsLossPerShareIFRSSummaryOfBusinessResults", "BasicAndDilutedEarningsLossPerShareIFRS"]})  # EPS（円）
    pl_ebitda               = Column(Float)   # EBITDA（計算値=営業利益+減価償却費・派生列・tagなし）
    # ── PL 網羅性追加（C2）──
    pl_rd_expenses          = Column(Float, info={"xbrl": ["ResearchAndDevelopmentExpensesResearchAndDevelopmentActivities", "ResearchAndDevelopmentExpensesSGA"]})  # 研究開発費
    # 減価償却費及び償却費（D&A・CF add-back。EBITDA入力）。標準タグは会社ごとに名前が違う（#1145・2026-11-06 に書類で確認）:
    # 日本基準 `DepreciationAndOtherAmortizationOpeCF`（「減価償却費及びその他の償却費」）、IFRS
    # `DepreciationAndAmortizationOfIntangibleAssetsOpeCFIFRS`（日立・アステラス）・`DepreciationExpenseOpeCFIFRS`
    # （NTT・日立建機。無形資産の償却を含まないことがあるので同点では負ける＝`_TAGS_LOSING_TIES`）。
    pl_depreciation         = Column(Float, info={"xbrl": ["DepreciationAndAmortizationOpeCF", "DepreciationAndAmortizationOpeCFIFRS", "DepreciationAndOtherAmortizationOpeCF", "DepreciationAndAmortizationOfIntangibleAssetsOpeCFIFRS", "DepreciationExpenseOpeCFIFRS"]})
    pl_extraordinary_income = Column(Float, info={"xbrl": ["ExtraordinaryIncome"]})  # 特別利益（JGAAP概念。IFRS/US-GAAP の連結では NULL・#896）
    pl_extraordinary_loss   = Column(Float, info={"xbrl": ["ExtraordinaryLoss"]})  # 特別損失（JGAAP概念。IFRS/US-GAAP の連結では NULL・#896）

    # ── CF（キャッシュフロー）再分類項目 ────────────────────────────────
    # CF 合計: JGAAP=CashFlowsFrom…系、IFRS/共通=NetCashProvidedByUsedIn…系、IFRS/US-GAAP 経営指標等=…SummaryOfBusinessResults。
    # IFRS/US-GAAP は本体CF計算書が独自拡張要素のため、経営指標等セクションが確実な取得源（トヨタ等268社対策）。
    cf_operating_cf         = Column(Float, info={"xbrl": ["NetCashProvidedByUsedInOperatingActivities", "CashFlowsFromOperatingActivities", "NetCashProvidedByUsedInOperatingActivitiesIFRS", "CashFlowsFromUsedInOperatingActivitiesIFRSSummaryOfBusinessResults", "CashFlowsFromUsedInOperatingActivitiesIFRS", "CashFlowsFromUsedInOperatingActivitiesUSGAAPSummaryOfBusinessResults"]})  # 営業CF
    cf_investing_cf         = Column(Float, info={"xbrl": ["NetCashProvidedByUsedInInvestmentActivities", "NetCashProvidedByUsedInInvestingActivities", "CashFlowsFromInvestingActivities", "NetCashProvidedByUsedInInvestingActivitiesIFRS", "CashFlowsFromUsedInInvestingActivitiesIFRSSummaryOfBusinessResults", "CashFlowsFromUsedInInvestmentActivitiesIFRS", "CashFlowsFromUsedInInvestingActivitiesIFRS", "CashFlowsFromUsedInInvestingActivitiesUSGAAPSummaryOfBusinessResults"]})  # 投資CF
    cf_financing_cf         = Column(Float, info={"xbrl": ["NetCashProvidedByUsedInFinancingActivities", "CashFlowsFromFinancingActivities", "NetCashProvidedByUsedInFinancingActivitiesIFRS", "CashFlowsFromUsedInFinancingActivitiesIFRSSummaryOfBusinessResults", "CashFlowsFromUsedInFinancingActivitiesIFRS", "CashFlowsFromUsedInFinancingActivitiesUSGAAPSummaryOfBusinessResults"]})  # 財務CF
    cf_free_cf              = Column(Float)   # フリーCF（計算値・派生列・tagなし）
    cf_net_change_cash      = Column(Float, info={"xbrl": ["NetIncreaseDecreaseInCashAndCashEquivalents", "CashAndCashEquivalentsIncreaseDecrease", "CashAndCashEquivalentsPeriodIncreaseDecrease", "NetIncreaseDecreaseInCashAndCashEquivalentsIFRS"]})  # 現金増減
    # 設備投資。要素ID照合に加え _match_capex_by_label のラベル照合でも捕捉（企業独自の拡張要素対策）
    cf_capex                = Column(Float, info={"xbrl": ["PurchaseOfPropertyPlantAndEquipment", "PurchaseOfPropertyPlantAndEquipmentAndIntangibleAssets", "PurchaseOfPropertyPlantAndEquipmentInvestmentCF", "PaymentsForPurchaseOfPropertyPlantAndEquipment", "CapitalExpendituresForTangibleAssets", "PurchaseOfPropertyPlantAndEquipmentIFRS", "PurchaseOfPropertyPlantAndEquipmentAndIntangibleAssetsIFRS"]})  # 設備投資額

    # ── 市場データ（株価・バリュエーション・収集時点スナップショット）────
    stock_price             = Column(Float)   # 株価（収集時点）
    market_cap              = Column(Float)   # 時価総額（百万円）
    per                     = Column(Float)   # PER
    pbr                     = Column(Float)   # PBR
    div_yield               = Column(Float)   # 配当利回り %
    # 1株配当。section=val: 接頭辞なしで直接列にマップ（build_xbrl_map が列名から section を判定できないため明示）
    dps                     = Column(Float, info={"xbrl": ["DividendPaidPerShare", "DividendPaidPerShareSummaryOfBusinessResults"], "section": "val"})  # 1株配当

    # ── 非財務（C2・nonfin セクション経由で直接列にマップ）。section=nonfin を明示 ────────
    employees               = Column(Float, info={"xbrl": ["NumberOfEmployees"], "section": "nonfin"})  # 従業員数（連結・整数値をFloat格納）
    issued_shares           = Column(Float, info={"xbrl": ["NumberOfIssuedSharesAsOfFiscalYearEndIssuedSharesTotalNumberOfSharesEtc", "TotalNumberOfIssuedSharesSummaryOfBusinessResults"], "section": "nonfin"})  # 期末発行済株式総数（表示・参考。OLS分母はshares_outstanding維持）

    # 計算結果（派生比率・Zスコア・成長率・OLS予測値）は financial_records には保持しない。
    #   - 軽い派生／Zスコア／成長率 → financial_metrics VIEW（ソース列から都度算出）
    #   - OLS予測値（predicted_market_cap / gap_ratio）→ regression_results テーブル
    # 旧計算列は本コミットで DROP 済み（init_db の DROP マイグレーション参照）。
    # raw_xbrl_json（デバッグ用に保存していた parse 済み bs/pl/cf dict）も Issue #219 ①で
    # DROP 済み（読取箇所ゼロ・生タグを保持せず reparse 用途にも使えなかったため。GOTCHAS.md参照）。

    created_at              = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at              = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    company = relationship("Company", back_populates="records")


# ── 再分類項目レジストリ: FinancialRecord の列定義を唯一の源とした射影 ──────────────
# XBRL_MAP（生タグ → (section, field)）は手書きせず、各列の info["xbrl"] から逆引き生成する。
# 「源泉タグ付き列」= info["xbrl"] を持つ列（parse 対象）／「派生列」= 持たない列（calc_derived・市場データ）。
# section は bs_/pl_/cf_ 接頭辞から推論し、接頭辞なし列（val/nonfin）は info["section"] で明示する。

def _column_target(col) -> tuple[str, str]:
    """列から (section, field) を決める。pl_revenue→("pl","revenue")、dps→("val","dps")。"""
    section = col.info.get("section")
    if section:                       # 接頭辞なし列（val/nonfin）は section 明示・field=列名
        return section, col.name
    section, _, field = col.name.partition("_")   # bs_/pl_/cf_ 接頭辞から分解
    return section, field


def build_xbrl_map() -> dict[str, tuple[str, str]]:
    """FinancialRecord の各列 info["xbrl"] を逆引きし、生タグ → (section, field) を生成する。
    同一の生タグが2列に現れたら ValueError（多対一の一意性違反を import 時に検出）。"""
    mapping: dict[str, tuple[str, str]] = {}
    for col in FinancialRecord.__table__.columns:
        for tag in col.info.get("xbrl", ()):
            if tag in mapping:
                raise ValueError(
                    f"XBRL 生タグ '{tag}' が複数列に重複登録: {mapping[tag]} と {_column_target(col)}"
                )
            mapping[tag] = _column_target(col)
    return mapping


# upsert_financial の未知キー検出に使う、書込み可能な (section, field) の集合。
VALID_TARGETS: frozenset[tuple[str, str]] = frozenset(build_xbrl_map().values())


# ── 3. 株価履歴（2本立て: 直近=日次 / 全履歴=週次。close-only・source-only）────────
# Supabase Free 500MB 制約の恒久対策。旧 stock_price_history（日次OHLCV全履歴・359MB）を
#   - StockPriceDaily : 直近 DAILY_WINDOW_DAYS の日次終値（チャート日次ズーム・短期バックテスト）
#   - StockPriceWeekly: 全履歴の週次集約（チャート全期間・長期バックテスト・将来モデル）
# に分離。OHLC のうち close のみ保持（チャートは終値ライン）。VWAP・相対流動性は
# turnover_sum/volume_sum から「派生」（保存しない＝financial_metrics VIEW と同じ流儀）。

DAILY_WINDOW_DAYS = 183   # daily の保持窓（約6か月）。weekly が全履歴を持つため自由に変更可・移行不要

# 週次バーが「黙って書き換わりうる」窓（#480 / #481・ADR-0035 §5）。
# `_recompute_weeks_from_daily` は `record_prices_batch` が触れた週を **daily の保持窓ぶん
# 遡って再集約 upsert** する。つまり過去 DAILY_WINDOW_DAYS 日ぶんの週次バーは、追記ではなく
# 上書きで変わる。週次を差分取得する側（ミラー同期・週次価格キャッシュ）は、この窓を必ず
# 無条件で取り直さないと訂正を取り落とす。**定数を直書きしないこと**——保持窓を広げた瞬間に
# 黙って不足する（当初案の「末尾8週」は 56 日しか覆えず足りなかった）。
WEEKLY_OVERLAP_WEEKS = math.ceil(DAILY_WINDOW_DAYS / 7)   # 183/7 -> 27 週
WEEKLY_OVERLAP_DAYS  = WEEKLY_OVERLAP_WEEKS * 7           # 189 日 >= 183 日


class StockPriceDaily(Base):
    """直近 DAILY_WINDOW_DAYS 日の日次終値。ローリング削除で一定サイズに保つ。"""
    __tablename__ = "stock_price_daily"
    __table_args__ = (
        PrimaryKeyConstraint("edinet_code", "trade_date", name="pk_stock_price_daily"),
        Index("ix_spd_trade_date", "trade_date"),   # 全社横断 trim（trade_date < cutoff）用
    )

    edinet_code = Column(String(10), ForeignKey("companies.edinet_code"), nullable=False)
    trade_date  = Column(String(10), nullable=False)   # "YYYY-MM-DD"
    close       = Column(Float, nullable=False)
    volume      = Column(Float)                         # VWAP 算出用（週次集約時に消費）


class StockPriceWeekly(Base):
    """全履歴の週次集約（追記専用・trim しない）。1 ISO週 = 1 レコード。source-only。"""
    __tablename__ = "stock_price_weekly"
    __table_args__ = (
        PrimaryKeyConstraint("edinet_code", "week_start", name="pk_stock_price_weekly"),
    )

    edinet_code  = Column(String(10), ForeignKey("companies.edinet_code"), nullable=False)
    week_start   = Column(String(10), nullable=False)   # ISO週の月曜 "YYYY-MM-DD"
    trade_date   = Column(String(10))                   # 週内最終営業日の実日付
    close_last   = Column(Float, nullable=False)        # 最終営業日終値（実約定・チャート/バックテスト）
    volume_sum   = Column(Float)                         # 週内出来高合計（VWAP分母）。volume欠落週は None
    turnover_sum = Column(Float)                         # 週内売買代金合計 Σ(close*vol)（VWAP分子・流動性変量）
    n_days       = Column(Integer)                       # 週内に集約した営業日数（祝日週の信頼度判定）


def iso_week_start(trade_date: str) -> str:
    """'YYYY-MM-DD' → その ISO 週の月曜日 'YYYY-MM-DD'。"""
    d = date.fromisoformat(trade_date[:10])
    return (d - timedelta(days=d.weekday())).isoformat()


def aggregate_weeks(rows) -> list:
    """日次行を ISO 週ごとに集約する純粋関数（DB 非依存・テスト対象）。

    入力 rows: iterable of (edinet_code, trade_date, close, volume)
    出力: [{edinet_code, week_start, trade_date, close_last, volume_sum, turnover_sum, n_days}, ...]

    - close_last = 週内最終営業日の終値（trade_date 昇順の末尾）
    - volume_sum / turnover_sum = 週内に volume が取得できた日のみ合計。1日も無ければ None
      （VWAP 派生側は turnover_sum/volume_sum、None の週は close_last にフォールバック）
    - n_days = 集約に使った営業日数
    """
    groups: dict = {}
    for ec, td, close, vol in rows:
        if close is None:
            continue
        ws = iso_week_start(td)
        groups.setdefault((ec, ws), []).append((td[:10], close, vol))

    out = []
    for (ec, ws), items in groups.items():
        items.sort(key=lambda x: x[0])          # trade_date 昇順
        last_td, last_close, _ = items[-1]
        with_vol = [(c, v) for _, c, v in items if v is not None]
        if with_vol:
            volume_sum   = sum(v for _, v in with_vol)
            turnover_sum = sum(c * v for c, v in with_vol)
        else:
            volume_sum = turnover_sum = None
        out.append(dict(
            edinet_code=ec, week_start=ws, trade_date=last_td,
            close_last=last_close, volume_sum=volume_sum,
            turnover_sum=turnover_sum, n_days=len(items),
        ))
    return out


def _daily_cutoff(window_days: int = DAILY_WINDOW_DAYS) -> str:
    """daily テーブルの保持下限日（today - window_days）を 'YYYY-MM-DD' で返す。"""
    return (date.today() - timedelta(days=window_days)).isoformat()


def trim_daily(db, window_days: int = DAILY_WINDOW_DAYS) -> int:
    """daily の保持窓より古い行を削除する（ループ収集の末尾で1回だけ呼ぶ用）。戻り値: 削除行数。"""
    res = db.execute(
        StockPriceDaily.__table__.delete()
        .where(StockPriceDaily.trade_date < _daily_cutoff(window_days))
    )
    db.commit()
    return res.rowcount or 0


def record_prices_batch(db, rows: list, *, trim: bool = True) -> int:
    """価格収集の単一チョークポイント（J-Quants/Yahoo 全経路が通る）。

    rows: [{edinet_code, trade_date, close, volume?}, ...]（同一キーは呼び出し側で重複排除済み前提）
    手順: ① daily upsert → ② 触れた週のみ daily から weekly を再集約 upsert → ③ daily の trim。
    Postgres 専用（pg_insert ON CONFLICT）。集約ロジックは aggregate_weeks（純粋・テスト済）に委譲。
    戻り値: upsert した daily 行数。

    **ここは値のスケールを確かめない。** `AdjC≠C` の行を書かない選別（#620・ADR-0053）は
    `collector_prices._jquants_batch_gen` にあるので、J-Quants の値は必ず
    `collect_stock_price_history_jquants` を通して渡す。直接渡すと選別を素通りし、混ざっても
    気づく検知は無い（夜間の検知は #775 で退役した）。
    """
    rows = [r for r in rows if r.get("close") is not None and r.get("trade_date")]
    if not rows:
        return 0

    # ① daily upsert
    daily_vals = [{
        "edinet_code": r["edinet_code"], "trade_date": r["trade_date"][:10],
        "close": float(r["close"]),
        "volume": float(r["volume"]) if r.get("volume") is not None else None,
    } for r in rows]
    ins = pg_insert(StockPriceDaily).values(daily_vals)
    db.execute(ins.on_conflict_do_update(
        constraint="pk_stock_price_daily",
        set_={"close": ins.excluded.close, "volume": ins.excluded.volume},
    ))

    # ② 触れた週を daily から再集約（過去 run の部分週も含めて完全な週で確定）
    deep_week = _recompute_weeks_from_daily(db, daily_vals)

    # ③ trim（古い daily を削除。weekly が全履歴を持つので情報損失なし）
    if trim:
        db.execute(
            StockPriceDaily.__table__.delete()
            .where(StockPriceDaily.trade_date < _daily_cutoff())
        )
    db.commit()

    # ④ 保持窓より古い週を書き換えていたら、週次価格キャッシュの世代印を進める（#480・ADR-0036）。
    # **commit の後に置く**——`upsert_setting` は自前で commit するため、②の途中で呼ぶと
    # trim 前の状態が確定して手順の原子性が変わる。
    # 定常経路（Yahoo gap-fill / J-Quants catchup）は取得開始日を `today - DAILY_WINDOW_DAYS`
    # でクリップするのでここへは来ない。来る＝該当社の過去が書き換わった＝差分ロードの
    # 27週窓では覆えない、なので次回はフルロードさせる。**明示フックの列挙ではなく構造的な
    # 条件に載せてあるので、将来あらたな深い書き込み経路が足されても自動で拾える。**
    if deep_week is not None:
        import weekly_price_cache
        weekly_price_cache.bump_generation_safely(
            db, f"deep weekly rewrite: oldest_week={deep_week}")

    return len(daily_vals)


def _recompute_weeks_from_daily(db, daily_vals: list) -> Optional[str]:
    """daily_vals が触れた (edinet_code, week_start) の週を daily から再集約し weekly へ upsert。

    戻り値: 保持窓（DAILY_WINDOW_DAYS）より古い週を書き換えたなら、その最古 week_start。
    無ければ None。呼び出し側が週次価格キャッシュの世代印トリガに使う（#480）。
    """
    affected = {(r["edinet_code"], iso_week_start(r["trade_date"])) for r in daily_vals}
    if not affected:
        return None
    ecs   = {ec for ec, _ in affected}
    weeks = sorted(ws for _, ws in affected)
    lo = weeks[0]
    hi = (date.fromisoformat(weeks[-1]) + timedelta(days=6)).isoformat()

    daily_rows = (
        db.query(StockPriceDaily.edinet_code, StockPriceDaily.trade_date,
                 StockPriceDaily.close, StockPriceDaily.volume)
        .filter(StockPriceDaily.edinet_code.in_(ecs),
                StockPriceDaily.trade_date >= lo,
                StockPriceDaily.trade_date <= hi)
        .all()
    )
    agg = aggregate_weeks(
        (r.edinet_code, r.trade_date, r.close, r.volume) for r in daily_rows
    )
    weekly_vals = [a for a in agg if (a["edinet_code"], a["week_start"]) in affected]
    if not weekly_vals:
        return None
    wins = pg_insert(StockPriceWeekly).values(weekly_vals)
    db.execute(wins.on_conflict_do_update(
        constraint="pk_stock_price_weekly",
        set_={
            "trade_date":   wins.excluded.trade_date,
            "close_last":   wins.excluded.close_last,
            "volume_sum":   wins.excluded.volume_sum,
            "turnover_sum": wins.excluded.turnover_sum,
            "n_days":       wins.excluded.n_days,
        },
    ))

    # 実際に書いた週のうち保持窓より古いものがあれば、その最古週を返す（#480 の世代印トリガ）。
    # `affected` ではなく `weekly_vals` を見るのは、集約結果が空で書き込みが起きなかった週を
    # 「書き換えた」と誤検知しないため。
    oldest = min(a["week_start"] for a in weekly_vals)
    floor_week = iso_week_start((date.today() - timedelta(days=DAILY_WINDOW_DAYS)).isoformat())
    return oldest if oldest < floor_week else None


def upsert_macro_batch(db, vals: list) -> int:
    """macro_data への系列横断バルク upsert（(series_code, trade_date) 競合で最新値上書き）。

    `collect_macro_data` の単一書き込み口。系列ごとの行単位 INSERT/UPDATE 分岐を
    1 ステートメントのバルク upsert に圧縮する（Supabase pool_size 制約下の N+1 解消）。
    Postgres / SQLite 両対応（dialect に応じて insert を選択）。
    vals: [{series_code, series_name, category, trade_date, open, high, low, close, volume}, ...]
    戻り値: upsert を試みた行数（新規＋更新の合計）。
    """
    if not vals:
        return 0
    dialect = db.bind.dialect.name if db.bind is not None else "postgresql"
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as _insert
    else:
        from sqlalchemy.dialects.postgresql import insert as _insert
    stmt = _insert(MacroData).values(vals)
    # 既存行は最新値で上書き（series_name/category は系列固定のため不変＝OHLCV のみ更新）
    stmt = stmt.on_conflict_do_update(
        index_elements=["series_code", "trade_date"],
        set_={
            "open":   stmt.excluded.open,
            "high":   stmt.excluded.high,
            "low":    stmt.excluded.low,
            "close":  stmt.excluded.close,
            "volume": stmt.excluded.volume,
        },
    )
    db.execute(stmt)
    return len(vals)


def upsert_macro_beta(db, meta: dict, loadings: list) -> int:
    """M-1 per-stock 階層ベイズ推論結果を macro_beta_meta / macro_beta_loadings へ upsert。

    meta:     {run_id, snapshot_date, selected_factors[list], factor_cov[list[list]], hyperparams[dict]}
    loadings: [{run_id, edinet_code, factor_name, loading_mean, loading_se}, ...]
              （per-stock 切片は factor_name="_intercept" 行として渡す）
    run_id で冪等（既存ランは上書き）。Postgres / SQLite 両対応。戻り値は loadings 行数。
    """
    if not meta or not meta.get("run_id"):
        raise ValueError("upsert_macro_beta: meta['run_id'] は必須です")
    dialect = db.bind.dialect.name if db.bind is not None else "postgresql"
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as _insert
    else:
        from sqlalchemy.dialects.postgresql import insert as _insert

    mstmt = _insert(MacroBetaMeta).values(**meta)
    mstmt = mstmt.on_conflict_do_update(
        index_elements=["run_id"],
        set_={
            "snapshot_date":    mstmt.excluded.snapshot_date,
            "selected_factors": mstmt.excluded.selected_factors,
            "factor_cov":       mstmt.excluded.factor_cov,
            "hyperparams":      mstmt.excluded.hyperparams,
            "status":           mstmt.excluded.status,
        },
    )
    db.execute(mstmt)

    if loadings:
        lstmt = _insert(MacroBetaLoading).values(loadings)
        lstmt = lstmt.on_conflict_do_update(
            index_elements=["run_id", "edinet_code", "factor_name"],
            set_={
                "loading_mean": lstmt.excluded.loading_mean,
                "loading_se":   lstmt.excluded.loading_se,
            },
        )
        db.execute(lstmt)
    return len(loadings)


def get_macro_beta(db, run_id: str | None = None, *, with_loadings: bool = True):
    """macro_beta 推論結果を読む（M-1 producer 用）。

    run_id 未指定なら最新ラン（created_at 最大・同時刻は id で決定）。戻り値:
      (meta: dict | None, loadings: {edinet_code: {factor_name: (mean, se)}})
    未蓄積なら (None, {})。

    with_loadings=False なら loadings を引かず空 dict を返す（Issue #482）。呼び出しの
    大半は meta の selected_factors だけを見て loadings を捨てており、そこでは
    macro_beta_loadings 全行（約4,400社 × 因子数）の転送が丸ごと無駄になる。

    status（#609）
    --------------
    run_id 未指定のときは **live な run だけ**を候補にする（`status IS NULL` は列が無かった
    時代の run ＝ live 扱い）。収束ゲートに落ちた run は `quarantined` で persist されており、
    **保全はされるが producer からは見えない**——ここを絞らないと「persist した瞬間ライブ反映」
    に戻り、ゲートが persist 自体を止めるしかなくなる（reject のたびに6時間が消える）。
    run_id を明示した場合は status で絞らない（隔離された run を人が読んで昇格判断できる）。
    """
    if run_id is None:
        row = (db.query(MacroBetaMeta)
               .filter(or_(MacroBetaMeta.status.is_(None),
                           MacroBetaMeta.status == MACRO_BETA_STATUS_LIVE))
               .order_by(MacroBetaMeta.created_at.desc(), MacroBetaMeta.id.desc())
               .first())
    else:
        row = db.query(MacroBetaMeta).filter_by(run_id=run_id).first()
    if row is None:
        return None, {}
    meta = {
        "run_id":           row.run_id,
        "snapshot_date":    row.snapshot_date,
        "selected_factors": row.selected_factors,
        "factor_cov":       row.factor_cov,
        "hyperparams":      row.hyperparams,
        "status":           row.status,
    }
    loadings: dict = {}
    if with_loadings:
        # 消費するのは4列だけ（run_id は WHERE 専用・id/created_at は未使用・#482）
        for ec, fname, mean_, se in (
                db.query(MacroBetaLoading.edinet_code, MacroBetaLoading.factor_name,
                         MacroBetaLoading.loading_mean, MacroBetaLoading.loading_se)
                  .filter(MacroBetaLoading.run_id == row.run_id).all()):
            loadings.setdefault(ec, {})[fname] = (mean_, se)
    return meta, loadings


# ── ハイパーパラメータ探索中の producer 永続化抑止（Issue #264）─────────────────
# 探索（plugins/tuning.py）は候補パラメータごとに各プラグインの execute() をフル実行する。
# 対策なしでは M-2/M-3/M-4/M-6 の producer スコア（macro_gbdt_scores/macro_dlm_scores/
# macro_ensemble_scores/macro_enet_scores）が探索中の
# 中間的な（最適でない）候補予測値で都度上書きされてしまう。tuning_dry_run() 中は
# replace_macro_*_scores を no-op にし、最終選定後の本採用実行
# （tuning_dry_run() の外）でのみ実際に永続化する。
_tuning_dry_run: contextvars.ContextVar = contextvars.ContextVar("_tuning_dry_run", default=False)


@contextmanager
def tuning_dry_run():
    """このブロック内では分析結果の永続化を no-op にする。

    対象は heavy の保存先すべて——`replace_macro_*_scores` と `regression_results` の
    upsert / delete（sector_ols）。**画面からの heavy 実行も既定でこの中で回す**
    （`routers/analysis.py::run_plugin`・ADR-0072）。保存関数を足したら、ここを見ること
    （`tests/test_screen_run_persist.py` が heavy の `writes` ごとに照合する）。
    """
    token = _tuning_dry_run.set(True)
    try:
        yield
    finally:
        _tuning_dry_run.reset(token)


def is_tuning_dry_run() -> bool:
    """`tuning_dry_run()` の内側か（保存しない実行の進捗表示などに使う）。"""
    return _tuning_dry_run.get()


# ── ハイパーパラメータ探索中のスコアリング省略モード（Issue #299）───────────────────
# shared_snapshot_cache()（Issue #298）で load_data/build_snapshots の重複計算は解消したが、
# M-1/M-2/M-3 の execute() は候補ごとに oof_backtest 算出後も「最終モデル再学習＋全社
# スコアリング」（M-1: _fit_final/_score_companies、M-2: raw_items構築+SHAP計算、
# M-3: 全社分の β 経路・r_macro 整形）までフル実行しており、探索が読むのは oof_backtest
# のみ（plugins/tuning.py::search()）のため無駄。tuning_dry_run() と対になる
# contextvars.ContextVar パターンで、探索中だけ各プラグインの execute() に
# 「oof_backtest 算出後、全社スコアリングをスキップして早期returnしてよい」ことを伝える。
# 通常の API 実行（/api/plugins/{name}/run）はこのコンテキストが未設定のため常にフル実行する。
_tuning_objective_only: contextvars.ContextVar = contextvars.ContextVar(
    "_tuning_objective_only", default=False
)


@contextmanager
def tuning_objective_only():
    """このブロック内では is_tuning_objective_only() が True を返す。

    各プラグインの execute() はこれを見て、oof_backtest 算出後の全社スコアリングを
    スキップした早期return分岐に入ってよい（探索の目的関数算出には不要なため）。
    """
    token = _tuning_objective_only.set(True)
    try:
        yield
    finally:
        _tuning_objective_only.reset(token)


def is_tuning_objective_only() -> bool:
    """探索中「oof_backtest算出のみで十分（全社スコアリング省略可）」モードが有効か（Issue #299）。"""
    return _tuning_objective_only.get()


# ── 画面の並びの採点を早期returnの中でも出すモード（Issue #1042・ADR-0069）─────────────
# M-1 / M-2 / M-3 の execute() は通常の実行では「画面の並びの採点」（U = μ̂ − λR の順の OOF・
# `plugins.macro_snapshots.display_ordering_oof`）も返す。探索・比較用の計測（tuning_objective_only）
# では読まれないので計算しない（R2 を OOF の社×月で引くぶん候補ごとに重くなる）。モデル比較
# （model_comparison.run_comparison）だけはそれを横に並べるので、このブロックで包んで出させる。
_display_scoring: contextvars.ContextVar = contextvars.ContextVar("_display_scoring", default=False)


@contextmanager
def display_scoring():
    """このブロック内では tuning_objective_only() の中でも画面の並びの採点を計算させる。"""
    token = _display_scoring.set(True)
    try:
        yield
    finally:
        _display_scoring.reset(token)


def wants_display_scoring() -> bool:
    """画面の並びの採点を計算するか。通常の実行と display_scoring() の中で True（Issue #1042）。"""
    return (not _tuning_objective_only.get()) or _display_scoring.get()


# ── 5c. M-2 per-stock 勾配ブースティング予測 μ̂（ADR-0004 / Issue #234）───────────
# M-2（macro_gbdt）プラグインが execute() 末尾で書き込む。誰が読むかは 5f-2 の一覧。
# XGBoost は線形 β 表現を持たないため、M-1 の macro_beta（β 縦持ち・read 時 μ 復元）と異なり
# per-stock μ̂ を直接保存する。最新スナップショットのみ保持（履歴不要）＝ replace 方式。
# 「producer.execute() が直書き」は sector_ols→regression_results と同じパターン（ADR-0004）。

class MacroGbdtScore(Base):
    """M-2 の per-stock 期待リターン μ̂（最新実行スナップショット）。

    R_macro は共有 macro_beta から `read_producer_scores` がマージするため、本テーブルには持たない。"""
    __tablename__ = "macro_gbdt_scores"

    edinet_code   = Column(String(10), primary_key=True)
    mu            = Column(Float, nullable=False)   # XGBoost 予測 52週先対数リターン（無次元）
    r1_prime      = Column(Float)                    # コンフォーマル区間半幅＝確実性軸（Issue #365・None 可）
    snapshot_date = Column(String(10))              # "YYYY-MM-DD"（銘柄別スナップ日の中央値＝代表値・Issue #417）
    snapshot_date_min = Column(String(10))          # 最古の銘柄のスナップ日（Issue #417）
    n_stale       = Column(Integer)                  # 代表値より古いスナップ日を持つ銘柄数（Issue #417）
    created_at    = Column(DateTime, default=lambda: datetime.now(timezone.utc))


def replace_macro_gbdt_scores(db, rows: list, snapshot_date: str | None = None,
                              snapshot_date_min: str | None = None,
                              n_stale: int | None = None) -> int:
    """M-2 producer μ̂ を全置換する（最新スナップショットのみ保持）。

    rows = [{"edinet_code": str, "mu": float, "r1_prime": float|None}, ...]。1 txn で
    全削除→一括 insert。mu が None の行はスキップ（予測不能銘柄を保存しない）。r1_prime は
    任意（無ければ None・Issue #365）。戻り値は保存件数。
    `tuning_dry_run()` 内では no-op（0 を返す・Issue #264）。

    snapshot_date は銘柄別スナップ日の**代表値（中央値）**、snapshot_date_min は最古、
    n_stale は代表値より古い銘柄数（`representative_snapshot_date`・Issue #417）。
    """
    if _tuning_dry_run.get():
        return 0
    db.query(MacroGbdtScore).delete()
    objs = [
        MacroGbdtScore(
            edinet_code=r["edinet_code"], mu=float(r["mu"]),
            r1_prime=(float(r["r1_prime"]) if r.get("r1_prime") is not None else None),
            snapshot_date=snapshot_date, snapshot_date_min=snapshot_date_min,
            n_stale=n_stale,
        )
        for r in rows
        if r.get("edinet_code") and r.get("mu") is not None
    ]
    if objs:
        db.add_all(objs)
    db.commit()
    return len(objs)


def _producer_score_map(db, model, *, with_r1: bool = False) -> dict:
    """producer スコアテーブルから**消費列だけ**を引く（Issue #489・親 #478）。

    M-2/M-3/M-4/M-6 の `*_scores` は列構成が同型で、読むのは `mu`（`with_r1` のときは
    `r1_prime` も）だけ。残りの `snapshot_date` / `snapshot_date_min` / `n_stale` /
    `created_at` は as-of 表示のためにあり、`get_producer_asof` が別途1行だけ引く。
    全列 ORM ロードのままだと、**`sell_ranking` / `recommend` / `/api/morning` の
    リクエストのたび**に読まない4〜5列を銘柄数ぶん運ぶことになる。

    例外を握って {} を返すのは列未 migration・未蓄積での graceful degrade（従来どおり）。
    """
    try:
        if with_r1:
            return {ec: {"mu": mu, "r1_prime": r1}
                    for ec, mu, r1 in db.query(model.edinet_code, model.mu,
                                               model.r1_prime).all()}
        return {ec: mu for ec, mu in db.query(model.edinet_code, model.mu).all()}
    except Exception:
        return {}


def get_macro_gbdt_scores(db) -> dict:
    """M-2 producer μ̂ を {edinet_code: mu} で返す（未蓄積なら {}・graceful degrade）。

    後方互換のため mu のみを返す（produced_output 判定・既存呼出し用）。確実性軸 r1_prime も
    含めた producer 全体は get_macro_gbdt_producer を使う（Issue #365）。"""
    try:
        return _producer_score_map(db, MacroGbdtScore)
    except Exception:
        return {}


def get_macro_gbdt_producer(db) -> dict:
    """M-2 producer を {edinet_code: {"mu": float, "r1_prime": float|None}} で返す（Issue #365）。

    `read_producer_scores` の契約（ADR-0004）に要る r1_prime（コンフォーマル区間半幅）も返す拡張版。
    未蓄積・列未migration なら {}（graceful degrade）。"""
    try:
        return _producer_score_map(db, MacroGbdtScore, with_r1=True)
    except Exception:
        return {}


# ── 5d. M-3 per-stock ベイズ DLM 年率化アルファ μ̂（Issue #238）────────────────
# M-3（macro_dlm）プラグインが execute() 末尾で書き込む。誰が読むかは 5f-2 の一覧。
# macro_gbdt_scores と同型。最新スナップショットのみ保持（replace 方式）。

class MacroDlmScore(Base):
    """M-3 の per-stock 期待リターン μ̂（最新実行スナップショット）。

    R_macro は共有 macro_beta から `read_producer_scores` がマージするため、本テーブルには持たない。"""
    __tablename__ = "macro_dlm_scores"

    edinet_code   = Column(String(10), primary_key=True)
    mu            = Column(Float, nullable=False)   # 年率化アルファ α_T × 52（無次元）
    snapshot_date = Column(String(10))              # "YYYY-MM-DD"（銘柄別最終週の中央値＝代表値・Issue #417）
    snapshot_date_min = Column(String(10))          # 最古の銘柄の最終週（Issue #417）
    n_stale       = Column(Integer)                  # 代表値より古い銘柄数（Issue #417）
    created_at    = Column(DateTime, default=lambda: datetime.now(timezone.utc))


def replace_macro_dlm_scores(db, rows: list, snapshot_date: str | None = None,
                             snapshot_date_min: str | None = None,
                             n_stale: int | None = None) -> int:
    """M-3 producer μ̂ を全置換する（最新スナップショットのみ保持）。

    rows = [{"edinet_code": str, "mu": float}, ...]。1 txn で全削除→一括 insert。
    mu が None の行はスキップ（推定不能銘柄を保存しない）。戻り値は保存件数。
    `tuning_dry_run()` 内では no-op（0 を返す・Issue #264）。
    snapshot_date は代表値（中央値）・snapshot_date_min は最古・n_stale は代表値より
    古い銘柄数（Issue #417）。
    """
    if _tuning_dry_run.get():
        return 0
    db.query(MacroDlmScore).delete()
    objs = [
        MacroDlmScore(edinet_code=r["edinet_code"], mu=float(r["mu"]),
                      snapshot_date=snapshot_date,
                      snapshot_date_min=snapshot_date_min, n_stale=n_stale)
        for r in rows
        if r.get("edinet_code") and r.get("mu") is not None
    ]
    if objs:
        db.add_all(objs)
    db.commit()
    return len(objs)


def get_macro_dlm_scores(db) -> dict:
    """M-3 producer μ̂ を {edinet_code: mu} で返す（未蓄積なら {}・graceful degrade）。"""
    try:
        return _producer_score_map(db, MacroDlmScore)
    except Exception:
        return {}


# ── 5e. M-4 兄弟μ̂スタッキング・アンサンブル μ̂（Issue #367）──────────────────
# M-4（macro_ensemble・退役）プラグインが execute() 末尾で書き込む。誰が読むかは 5f-2 の一覧。
# macro_gbdt_scores と同型。最新スナップショットのみ保持（replace 方式）。

class MacroEnsembleScore(Base):
    """M-4 の per-stock 統合期待リターン μ̂（M-1+M-2 のスタッキング・最新実行スナップショット）。

    R_macro は共有 macro_beta から `read_producer_scores` がマージするため、本テーブルには持たない。"""
    __tablename__ = "macro_ensemble_scores"

    edinet_code   = Column(String(10), primary_key=True)
    mu            = Column(Float, nullable=False)   # スタッキング統合 52週先対数リターン（無次元）
    snapshot_date = Column(String(10))              # "YYYY-MM-DD"（銘柄別スナップ日の中央値＝代表値・Issue #417）
    snapshot_date_min = Column(String(10))          # 最古の銘柄のスナップ日（Issue #417）
    n_stale       = Column(Integer)                  # 代表値より古い銘柄数（Issue #417）
    created_at    = Column(DateTime, default=lambda: datetime.now(timezone.utc))


def replace_macro_ensemble_scores(db, rows: list, snapshot_date: str | None = None,
                                  snapshot_date_min: str | None = None,
                                  n_stale: int | None = None) -> int:
    """M-4 producer μ̂ を全置換する（最新スナップショットのみ保持）。

    rows = [{"edinet_code": str, "mu": float}, ...]。1 txn で全削除→一括 insert。
    mu が None の行はスキップ。戻り値は保存件数。`tuning_dry_run()` 内では no-op（0 を返す）。
    snapshot_date は代表値（中央値）・snapshot_date_min は最古・n_stale は代表値より
    古い銘柄数（Issue #417）。
    """
    if _tuning_dry_run.get():
        return 0
    db.query(MacroEnsembleScore).delete()
    objs = [
        MacroEnsembleScore(edinet_code=r["edinet_code"], mu=float(r["mu"]),
                           snapshot_date=snapshot_date,
                           snapshot_date_min=snapshot_date_min, n_stale=n_stale)
        for r in rows
        if r.get("edinet_code") and r.get("mu") is not None
    ]
    if objs:
        db.add_all(objs)
    db.commit()
    return len(objs)


def get_macro_ensemble_scores(db) -> dict:
    """M-4 producer μ̂ を {edinet_code: mu} で返す（未蓄積なら {}・graceful degrade）。"""
    try:
        return _producer_score_map(db, MacroEnsembleScore)
    except Exception:
        return {}


# ── 5f. M-6 per-stock ElasticNet 予測 μ̂（Issue #396 / ADR-0021）──────────────
# M-6（macro_enet）プラグインが execute() 末尾で書き込む。誰が読むかは 5f-2 の一覧。
# macro_gbdt_scores と同型（r1_prime 付き）。最新スナップショットのみ保持（replace 方式）。
# M-6 の予測は M-1/M-2 と同じ 52週先対数リターン単位（ADR-0021・#372 では DDL を避けて
# #396 へ切り出した）。

class MacroEnetScore(Base):
    """M-6 の per-stock 期待リターン μ̂（最新実行スナップショット）。

    R_macro は共有 macro_beta から `read_producer_scores` がマージするため、本テーブルには持たない。"""
    __tablename__ = "macro_enet_scores"

    edinet_code   = Column(String(10), primary_key=True)
    mu            = Column(Float, nullable=False)   # ElasticNet 予測 52週先対数リターン（無次元）
    r1_prime      = Column(Float)                    # コンフォーマル区間半幅＝確実性軸（ADR-0020・None 可）
    snapshot_date = Column(String(10))              # "YYYY-MM-DD"（銘柄別スナップ日の中央値＝代表値・Issue #417）
    snapshot_date_min = Column(String(10))          # 最古の銘柄のスナップ日（Issue #417）
    n_stale       = Column(Integer)                  # 代表値より古い銘柄数（Issue #417）
    created_at    = Column(DateTime, default=lambda: datetime.now(timezone.utc))


def replace_macro_enet_scores(db, rows: list, snapshot_date: str | None = None,
                              snapshot_date_min: str | None = None,
                              n_stale: int | None = None) -> int:
    """M-6 producer μ̂ を全置換する（最新スナップショットのみ保持）。

    rows = [{"edinet_code": str, "mu": float, "r1_prime": float|None}, ...]。1 txn で
    全削除→一括 insert。mu が None の行はスキップ（予測不能銘柄を保存しない）。r1_prime は
    任意（無ければ None）。戻り値は保存件数。
    `tuning_dry_run()` 内では no-op（0 を返す・Issue #264）。
    snapshot_date は代表値（中央値）・snapshot_date_min は最古・n_stale は代表値より
    古い銘柄数（Issue #417）。
    """
    if _tuning_dry_run.get():
        return 0
    db.query(MacroEnetScore).delete()
    objs = [
        MacroEnetScore(
            edinet_code=r["edinet_code"], mu=float(r["mu"]),
            r1_prime=(float(r["r1_prime"]) if r.get("r1_prime") is not None else None),
            snapshot_date=snapshot_date, snapshot_date_min=snapshot_date_min,
            n_stale=n_stale,
        )
        for r in rows
        if r.get("edinet_code") and r.get("mu") is not None
    ]
    if objs:
        db.add_all(objs)
    db.commit()
    return len(objs)


def get_macro_enet_scores(db) -> dict:
    """M-6 producer μ̂ を {edinet_code: mu} で返す（未蓄積なら {}・graceful degrade）。

    後方互換のため mu のみを返す（produced_output 判定用）。確実性軸 r1_prime も含めた
    producer 全体は get_macro_enet_producer を使う（M-2 の get_macro_gbdt_scores と同型）。"""
    try:
        return _producer_score_map(db, MacroEnetScore)
    except Exception:
        return {}


def get_macro_enet_producer(db) -> dict:
    """M-6 producer を {edinet_code: {"mu": float, "r1_prime": float|None}} で返す。

    `read_producer_scores` の契約（ADR-0004）に要る r1_prime（コンフォーマル区間半幅）も返す拡張版。
    未蓄積・列未migration なら {}（graceful degrade）。"""
    try:
        return _producer_score_map(db, MacroEnetScore, with_r1=True)
    except Exception:
        return {}


# ── 5f-1a. M-7 時系列 Transformer の μ̂（#1317・ADR-0079）──────────────────────────
# M-7（macro_transformer・比較用のモデル）が execute() 末尾で全置換する。列は macro_enet_scores と同型。
# 読むのは分析画面の保存済み一覧（`get_producer_saved`）だけで、朝の推奨・売り判定・おすすめ銘柄・
# 予測の写し（`prediction_snapshots`）は読まない（昇格は事前登録の判定の後・#1316）。

class MacroTransformerScore(Base):
    """M-7 の per-stock 期待リターン μ̂（最新実行スナップショット）。"""
    __tablename__ = "macro_transformer_scores"

    edinet_code   = Column(String(10), primary_key=True)
    mu            = Column(Float, nullable=False)   # Transformer 予測 52週先対数リターン（無次元・水準は検証の外）
    r1_prime      = Column(Float)                    # コンフォーマル区間半幅（ADR-0020・None 可）
    snapshot_date = Column(String(10))              # "YYYY-MM-DD"（銘柄別スナップ日の中央値・Issue #417）
    snapshot_date_min = Column(String(10))          # 最古の銘柄のスナップ日（Issue #417）
    n_stale       = Column(Integer)                  # 代表値より古い銘柄数（Issue #417）
    created_at    = Column(DateTime, default=lambda: datetime.now(timezone.utc))


def replace_macro_transformer_scores(db, rows: list, snapshot_date: str | None = None,
                                     snapshot_date_min: str | None = None,
                                     n_stale: int | None = None) -> int:
    """M-7 producer μ̂ を全置換する（契約は `replace_macro_enet_scores` と同じ）。

    `tuning_dry_run()` 内では no-op（0 を返す）＝モデル比較・計測の中では本番の表を書かない。
    """
    if _tuning_dry_run.get():
        return 0
    db.query(MacroTransformerScore).delete()
    objs = [
        MacroTransformerScore(
            edinet_code=r["edinet_code"], mu=float(r["mu"]),
            r1_prime=(float(r["r1_prime"]) if r.get("r1_prime") is not None else None),
            snapshot_date=snapshot_date, snapshot_date_min=snapshot_date_min,
            n_stale=n_stale,
        )
        for r in rows
        if r.get("edinet_code") and r.get("mu") is not None
    ]
    if objs:
        db.add_all(objs)
    db.commit()
    return len(objs)


def get_macro_transformer_scores(db) -> dict:
    """M-7 producer μ̂ を {edinet_code: mu} で返す（未蓄積なら {}）。"""
    try:
        return _producer_score_map(db, MacroTransformerScore)
    except Exception:
        return {}


def get_macro_transformer_producer(db) -> dict:
    """M-7 producer を {edinet_code: {"mu": float, "r1_prime": float|None}} で返す（未蓄積なら {}）。"""
    try:
        return _producer_score_map(db, MacroTransformerScore, with_r1=True)
    except Exception:
        return {}


# ── 5f-1b. 売り専用の候補 S2 の現断面予測（#1202）──────────────────────────────
# S2 = 52 週先リターンの下側 20% 点の L1+L2 分位回帰（#1158 の事前登録で採用）。M-6（macro_enet）の
# execute が**同じパネル**で S2 の最終学習も行い、ここへ全置換で書く。sell_ranking の既定の並びのキー
# （`plugins/sell_ranking.SELL_KEY_SOURCE`・ADR-0076・#1201）。予測が全社同じ値の月は書かない
# （表が空）＝読み手は「空なら M-6」の 1 規則で済む。producer プラグインの表ではないので
# `_PRODUCER_SCORE_MODELS` へは足さない（あれは「M-2/M-3/M-4/M-6 の μ̂」の一覧）。

class SellQuantileScore(Base):
    """S2 の per-stock 予測（52 週先リターンの下側 20% 点・最新実行スナップショット・#1202）。

    列は MacroEnetScore と同じ形。値は M-6 の μ̂ と同じ尺度（52 週先対数リターン）で、規模の中立化の後。
    平均ではなく下側の分位なので列名を `mu` と分ける（混ぜて並べない）。"""
    __tablename__ = "sell_quantile_scores"

    edinet_code   = Column(String(10), primary_key=True)
    q20           = Column(Float, nullable=False)   # 52 週先リターンの下側 τ=0.2 点の予測
    snapshot_date = Column(String(10))              # M-6 と同じ代表値（中央値）
    snapshot_date_min = Column(String(10))
    n_stale       = Column(Integer)
    created_at    = Column(DateTime, default=lambda: datetime.now(timezone.utc))


def replace_sell_quantile_scores(db, rows: list, snapshot_date: str | None = None,
                                 snapshot_date_min: str | None = None,
                                 n_stale: int | None = None) -> int:
    """S2 の予測を全置換する（rows = [{"edinet_code": str, "q20": float}, ...]・#1202）。

    `replace_macro_enet_scores` と同じ規則: 1 txn で全削除→一括 insert、q20 が None の行は保存しない、
    `tuning_dry_run()` 内では no-op（0 を返す）。rows が空なら表を空にする（全社同値の月・#1202）。
    """
    if _tuning_dry_run.get():
        return 0
    db.query(SellQuantileScore).delete()
    objs = [
        SellQuantileScore(
            edinet_code=r["edinet_code"], q20=float(r["q20"]),
            snapshot_date=snapshot_date, snapshot_date_min=snapshot_date_min, n_stale=n_stale,
        )
        for r in rows
        if r.get("edinet_code") and r.get("q20") is not None
    ]
    if objs:
        db.add_all(objs)
    db.commit()
    return len(objs)


def get_sell_quantile_scores(db) -> dict:
    """S2 の予測を `{"q20": {edinet_code: q20}, "snapshot_date": str|None}` で返す（#1202）。

    未蓄積・空・未 migration なら q20 は {}（graceful degrade・読み手は M-6 へ倒す）。
    snapshot_date は M-6 の as-of と比べて「同じ夜に作られたか」を見るために返す。"""
    try:
        q20 = {ec: v for ec, v in db.query(SellQuantileScore.edinet_code, SellQuantileScore.q20).all()}
        snap = (db.query(SellQuantileScore.snapshot_date).limit(1).scalar() if q20 else None)
    except Exception:
        return {"q20": {}, "snapshot_date": None}
    return {"q20": q20, "snapshot_date": snap}


# ── 5f-2. producer スコアの as-of（Issue #417）──────────────────────────────
# μ̂ は銘柄ごとに「その銘柄の最終週次バー」時点で計算される。代表値を max で潰すと
# 最新の 1〜2 銘柄が全体の as-of を名乗るため、*_scores は代表値（中央値）・最古・
# 代表値より古い銘柄数の 3 点を持つ（plugins/macro_snapshots.py の
# representative_snapshot_date が算出）。sell_ranking / UI はここから読む。
#
# **μ̂ を誰が読むか**（#1550）。説明はここ 1 か所に置き、各表とプラグインの注釈はここを指す。モデルの顔ぶれは
# 書き写さず、決めている定数の名前で書く（書き写すと、顔ぶれを変えた日から嘘になる）。
#   - 朝の買い候補: `static/js/morning.js` の `CAND_MODELS`
#   - 売り候補ランキング（`plugins/sell_ranking.py`）: `BUY_SOURCES` の上位の社を「売却」から外す。`MU_SOURCE` は
#     参考の表示と、売り専用の予測（`sell_quantile_scores`）が使えない回の並びに使う
#   - おすすめ銘柄（`plugins/recommend.py`）: `MU_SOURCE_OPTIONS`。利用者が選んだときだけで、既定は使わない
#   - 月ごとの写し: `prediction_snapshots.py` の `MU_SOURCES`
#   - 分析画面の保存済み一覧: 下の表の全部（`get_producer_saved`）
# `r1_prime`（予測の幅）を読むのは月ごとの写しだけで、どの並びにも絞り込みにも使わない。売り候補にあった R3 の
# 足切りは ADR-0071 で外した（分析画面の「R3 信頼度ゲート」は別物で、実行結果の `r3` を画面が読む）。

_PRODUCER_SCORE_MODELS = {
    "macro_gbdt":     MacroGbdtScore,
    "macro_dlm":      MacroDlmScore,
    "macro_ensemble": MacroEnsembleScore,
    "macro_enet":     MacroEnetScore,
    "macro_transformer": MacroTransformerScore,   # M-7（比較用・分析画面の保存済み一覧だけが読む）
}


_ASOF_UNKNOWN = {"snapshot_date": None, "snapshot_date_min": None, "n_stale": 0}


def get_producer_asof(db, plugin_name: str) -> dict | None:
    """producer スコアの as-of を `{snapshot_date, snapshot_date_min, n_stale}` で返す。

    戻り値は3通りで、**「未蓄積」と「as-of 不明」を分ける**（#781）:

    - None: スコアが未蓄積・未 migration・不明な plugin_name（graceful degrade）
    - 日付が None の dict: スコアはあるが日付の記録が無い（読み手は「as-of 不明」と出す）
    - 日付の入った dict: 通常

    M-1（macro_risk_return）は live run の `hyperparams.data_asof`（推論時の最終週次バー）を
    返す。`macro_beta_meta.snapshot_date` は推論バッチの**実行日**であってデータの as-of では
    ないので読まない——株価が止まっていても「今日」と表示され、#417 と同型の嘘になる。
    `data_asof` を持たない run（#781 より前）は「不明」になる。
    """
    if plugin_name == "macro_risk_return":
        try:
            meta, _ = get_macro_beta(db, with_loadings=False)
        except Exception:
            return None
        if meta is None:
            return None
        a = (meta.get("hyperparams") or {}).get("data_asof") or {}
        if not a.get("snapshot_date"):
            return dict(_ASOF_UNKNOWN)
        return {
            "snapshot_date":     a["snapshot_date"],
            "snapshot_date_min": a.get("snapshot_date_min"),
            "n_stale":           a.get("n_stale") or 0,
        }
    model = _PRODUCER_SCORE_MODELS.get(plugin_name)
    if model is None:
        return None
    try:
        row = db.query(model).first()
    except Exception:
        return None
    if row is None:
        return None
    if not row.snapshot_date:
        return dict(_ASOF_UNKNOWN)
    return {
        "snapshot_date":     row.snapshot_date,
        "snapshot_date_min": row.snapshot_date_min,
        "n_stale":           row.n_stale,
    }


def get_producer_saved(db, plugin_name: str) -> dict | None:
    """保存済みの μ̂ を `{"mu": {edinet_code: mu}, "saved_at": datetime|None}` で返す（書かない）。

    μ̂ だけが要る読み手の入口: 分析画面の heavy タブが開いたときに出す「保存済みの結果」（ADR-0072）と、
    売り候補の判定（`sell_ranking`・#1563）。読むのは `mu` と保存時刻だけ——`read_producer_scores` は
    R_macro のための macro_beta と、M-1 だけが要るマクロ値まで読むので、μ̂ だけ使うには重い（Render の断面では
    Egress になる）。
    `_PRODUCER_SCORE_MODELS` に無いモデル（保存表を持たない M-1 など）は None。
    """
    model = _PRODUCER_SCORE_MODELS.get(plugin_name)
    if model is None:
        return None
    scores = _producer_score_map(db, model)
    try:
        saved_at = db.query(func.max(model.created_at)).scalar()
    except Exception:
        saved_at = None
    return {"mu": scores, "saved_at": saved_at}


# ── 5f-3. 株価鮮度（Issue #416）─────────────────────────────────────────────
# 「株価が止まっているのに新しいランキングに見える」を防ぐための鮮度指標。
# 全社 max は代表値にしない（実測 2026-08-02: max=07-31 は 2 銘柄のみ・3,677 銘柄は
# 07-13）。判定は p50（中央値）で行い、max は参考値として並べて返すだけにする。

PRICE_STALE_WARN_BDAYS  = 5    # p50 がこれより古ければ黄（注意）
PRICE_STALE_ALERT_BDAYS = 10   # p50 がこれより古ければ赤（この結果で発注しない）


def business_days_between(d0: date, d1: date) -> int:
    """d0 → d1 の営業日数（土日を除く・祝日は数える）。d1 <= d0 なら 0。

    祝日カレンダーを持たないため祝日も 1 営業日として数える＝実際より「古く」出る
    （警告が早めに出る保守側の誤差）。
    """
    if d1 <= d0:
        return 0
    full_weeks, rem = divmod((d1 - d0).days, 7)
    n = full_weeks * 5
    wd = d0.weekday()
    for i in range(rem):
        if (wd + 1 + i) % 7 < 5:
            n += 1
    return n


def price_asof_by_code(db, codes: list | None = None) -> dict:
    """{edinet_code: 最終株価日 "YYYY-MM-DD"} を返す（stock_price_daily の銘柄別 MAX）。

    `codes` を渡すとその銘柄だけへ絞る（Issue #441）。行ごとの as-of を画面へ出すのは
    ランキング上位 `top_n`（≤100）だけなので、全銘柄（実測 3,700 行）を毎回転送する
    必要はない。母集団全体の分位・鮮度レベルは `price_freshness(db)` が DB 側集約だけで
    出す（引数ありの Python 集約と等価であることは tests/test_asof_freshness.py が assert）。

    出所を financial_metrics VIEW にしないこと。VIEW の per/pbr/market_cap は
    `update_market_data_from_history` が古い株価を焼き込むため、値からは齢が分からない。
    """
    if codes is not None and not codes:
        return {}
    try:
        q = db.query(StockPriceDaily.edinet_code,
                     func.max(StockPriceDaily.trade_date))
        if codes is not None:
            q = q.filter(StockPriceDaily.edinet_code.in_(list(codes)))
        rows = q.group_by(StockPriceDaily.edinet_code).all()
    except Exception:
        return {}
    return {ec: d for ec, d in rows if ec and d}


def _price_asof_quantiles(db) -> list:
    """銘柄別最終株価日の分位を DB 側の集約だけで取る（転送は数行・Egress 節約）。

    `/api/stats` は画面ロードのたびに呼ばれるため、3,700 行の per-code MAX を毎回
    引かない。戻り値は [p50, p05, max, n, cutoff より古い件数] に必要な材料として
    (n, p50, p05, dmax) を返し、件数集計は呼び出し側が cutoff 付きで別途行う。
    percentile_disc は SQLite に無いため LIMIT/OFFSET で分位を取る（方言非依存）。
    """
    sub = (db.query(func.max(StockPriceDaily.trade_date).label("d"))
             .group_by(StockPriceDaily.edinet_code).subquery())
    n = db.query(func.count()).select_from(sub).scalar() or 0
    if not n:
        return [0, None, None, None]

    def _nth(offset: int):
        return (db.query(sub.c.d).order_by(sub.c.d).limit(1).offset(offset).scalar())

    p50 = _nth((n - 1) // 2)
    p05 = _nth(max(0, int(n * 0.05) - 1)) if n >= 20 else _nth(0)
    dmax = db.query(func.max(sub.c.d)).scalar()
    return [n, p50, p05, dmax]


def _n_older_than(db, cutoff: str) -> int:
    """最終株価日が cutoff より古い銘柄数（DB 側集約）。"""
    sub = (db.query(func.max(StockPriceDaily.trade_date).label("d"))
             .group_by(StockPriceDaily.edinet_code).subquery())
    return db.query(func.count()).select_from(sub).filter(sub.c.d < cutoff).scalar() or 0


def price_freshness(db, asof_by_code: dict | None = None) -> dict:
    """株価鮮度サマリ（Issue #416）。

    戻り値:
      price_asof_p50 / price_asof_p05 / price_asof_max … 銘柄別最終日の分位（p50 が判定軸）
      n_codes         … 株価を持つ銘柄数
      n_stale_over_5d … 今日から PRICE_STALE_WARN_BDAYS 営業日超古い銘柄数
      stale_bdays     … p50 が今日から何営業日前か
      level           … "fresh" | "warn" | "alert" | "empty"

    `asof_by_code`（`price_asof_by_code` の戻り値）を渡すとそれを集計する（行ごとの
    as-of が要る `recommend` 用＝追加クエリなし）。省略時は DB 側集約だけで済ませる
    （`/api/stats` 用＝全銘柄行を転送しない）。
    """
    if asof_by_code is None:
        try:
            n, p50, p05, dmax = _price_asof_quantiles(db)
        except Exception:
            return _PRICE_FRESHNESS_EMPTY.copy()
        if not n or not p50:
            return _PRICE_FRESHNESS_EMPTY.copy()
        cutoff = stale_cutoff_date(date.today(), PRICE_STALE_WARN_BDAYS)
        try:
            n_stale = _n_older_than(db, cutoff)
        except Exception:
            n_stale = 0
        return _freshness_result(p50, p05, dmax, n, n_stale)

    ds = sorted(d for d in asof_by_code.values() if d)
    if not ds:
        return _PRICE_FRESHNESS_EMPTY.copy()
    cutoff = stale_cutoff_date(date.today(), PRICE_STALE_WARN_BDAYS)
    n = len(ds)
    p50 = ds[(n - 1) // 2]                                    # lower median（偶数個は古い側）
    p05 = ds[max(0, int(n * 0.05) - 1)] if n >= 20 else ds[0]
    return _freshness_result(p50, p05, ds[-1], n,
                             sum(1 for d in ds if d < cutoff))


_PRICE_FRESHNESS_EMPTY = {
    "price_asof_p50": None, "price_asof_p05": None, "price_asof_max": None,
    "n_codes": 0, "n_stale_over_5d": 0, "stale_bdays": None, "level": "empty",
}


def stale_cutoff_date(today: date, bdays: int) -> str:
    """`business_days_between(d, today) <= bdays` を満たす最古の日（これより古い＝stale）。

    件数集計を SQL 側で `d < cutoff` の 1 条件に落とすための境界日。
    """
    d = today
    while business_days_between(d - timedelta(days=1), today) <= bdays:
        d -= timedelta(days=1)
    return d.isoformat()


def _freshness_result(p50: str, p05: str, dmax: str, n: int, n_stale: int) -> dict:
    stale_bdays = business_days_between(date.fromisoformat(p50), date.today())
    level = ("alert" if stale_bdays > PRICE_STALE_ALERT_BDAYS
             else "warn" if stale_bdays > PRICE_STALE_WARN_BDAYS else "fresh")
    return {
        "price_asof_p50":  p50,
        "price_asof_p05":  p05,
        "price_asof_max":  dmax,
        "n_codes":         n,
        "n_stale_over_5d": n_stale,
        "stale_bdays":     stale_bdays,
        "level":           level,
    }


# ── 5f-4. 投資可能な母集団の生存条件（Issue #605）──────────────────────────────
# `is_active` だけでは足りない。`/equities/master` の as-of は「今日−84日」（J-Quants の
# エンバーゴ）なので、**廃止の反映が最大12週遅れる**。実測（2026-09-04）では値の付かない
# 29社が `is_active=True` のまま残り、`regression_results` 29社 /`macro_beta_loadings` 28社 /
# `macro_enet_scores` 6社へ入って μ̂ 付きで推奨候補に並んでいた（#315 の生存者バイアスの裏返し）。
#
# マスタは自分の as-of より後のことを証言できない（#463 が逆向きで書いたのと同じ制約）が、
# **価格が止まったという事実は今日わかる**。判定を「マスタ収載」から「価格が生きている」へ
# 寄せれば、84日の待ちを踏まずに実害だけ消える。

def stale_price_codes(db, bdays: int = PRICE_STALE_ALERT_BDAYS) -> set:
    """最終株価日が `bdays` 営業日超古い銘柄の edinet_code 集合。

    閾値に `PRICE_STALE_ALERT_BDAYS`（=10）を**再利用する**理由（#605）: `price_freshness`
    が「この結果で発注しない」と言う線と母集団から外す線を別々に持つと、片方だけ動かした
    ときに黙ってずれる。`PRICE_STALE_WARN_BDAYS`（=5）は連休や一時的な取得失敗で
    **生きた銘柄を落とす**危険が最も高いので採らない（#555 と同型の静かな欠測になる）。

    例外は握らない。ここで空集合へ倒すとフィルタが黙って無効化され、「除外できなかった」が
    「除外対象が無かった」と同じ見た目になる（#605 が消したい沈黙そのもの）。
    """
    sub = (db.query(StockPriceDaily.edinet_code.label("ec"),
                    func.max(StockPriceDaily.trade_date).label("d"))
             .group_by(StockPriceDaily.edinet_code).subquery())
    cutoff = stale_cutoff_date(date.today(), bdays)
    return {ec for (ec,) in db.query(sub.c.ec).filter(sub.c.d < cutoff).all() if ec}


# ── 5f-5. 売買の成立（値付き）で外す（Issue #1471）──────────────────────────────
# `stale_price_codes` は「最終株価日」しか見ないので、**行は毎日あるが売買が成立していない**社を
# 通す。Yahoo は無約定日に「出来高0・前日終値」の行を返し（GOTCHAS「幽霊バー」）、それが書かれると
# 最終株価日は新しいまま、古い約定値が時価総額・PBR・乖離率へ入る（6695 は約5年 150 円のまま
# 乖離率 731.81%）。そこで直近の営業日のうち出来高>0 の日を数える。
#
# **基準は「今日」ではなく DB にある最新の取引日**——今日を基準にすると、Render の写しの同期が
# 止まったとき全社が外れる（#801 でスクリーニングが空になったのと同じ壊れ方）。営業日も DB に
# ある取引日そのもので数える（祝日表を持たない）。数値は初期値の提案（引き継ぎ資料）。
LIQUIDITY_WINDOW_BDAYS = 60    # 直近この営業日数を見る
LIQUIDITY_LOW_MIN_DAYS = 20    # 成立日数がこれ未満（1日以上）なら「売買が少ない」（警告のみ・外さない）

LIQUIDITY_NONE   = "none"      # 値付きなし（成立0日）→ 割安判定から外す
LIQUIDITY_LOW    = "low"       # 売買が少ない → 外さず警告
LIQUIDITY_NORMAL = "normal"
LIQUIDITY_YOUNG  = "young"     # 最初の取引日が窓より後＝上場から日が浅いので判定しない


def _liquidity_window(db) -> list:
    """DB にある取引日の直近 `LIQUIDITY_WINDOW_BDAYS` 日（新しい順）。足りなければ判定しない＝[]。"""
    dates = [d for (d,) in db.query(StockPriceDaily.trade_date).distinct()
             .order_by(StockPriceDaily.trade_date.desc()).limit(LIQUIDITY_WINDOW_BDAYS).all()]
    return dates if len(dates) >= LIQUIDITY_WINDOW_BDAYS else []


def classify_liquidity(*, n_traded: int, n_rows: int, n_volume: int, one_close: bool,
                       first_date: str, window_start: str) -> str:
    """1社の窓内の集計から状態を返す純関数（`price_liquidity` の判定の中身）。

    - 行が無い日・出来高 NULL・出来高 0 は、どれも「成立なし」
    - 最初の取引日が窓の始まりより後の社は判定しない（上場から日が浅い社を値付きなしにしない）
    - **窓内の出来高がすべて NULL**（出来高を取得できない経路）の社だけは、出来高では判定できないので
      「窓の全営業日に行があり終値が1種類（`one_close`）」のときに値付きなしとする。終値が動いていれば通常とみなす
    """
    if first_date > window_start:
        return LIQUIDITY_YOUNG
    if n_rows and n_volume == 0:
        return (LIQUIDITY_NONE if n_rows >= LIQUIDITY_WINDOW_BDAYS and one_close
                else LIQUIDITY_NORMAL)
    if n_traded == 0:
        return LIQUIDITY_NONE
    return LIQUIDITY_LOW if n_traded < LIQUIDITY_LOW_MIN_DAYS else LIQUIDITY_NORMAL


def price_liquidity(db, edinet_codes=None) -> dict:
    """社ごとの売買の成立状況 `{edinet_code: {"status", "n_traded", "window_start", "asof"}}`。

    対象は `stock_price_daily` に行を1本でも持つ社（`edinet_codes` で絞れる）。行を持たない社は
    返さない＝判定しない（価格の無い社を落とさないのは `stale_price_codes` と同じ保守側）。
    DB の取引日が窓に満たなければ空を返す（判定材料が無い＝外さない）。
    例外は握らない（空集合へ倒すと除外が黙って無効になる・`stale_price_codes` と同じ理由）。
    """
    from sqlalchemy import case
    window = _liquidity_window(db)
    if not window:
        return {}
    asof, start = window[0], window[-1]
    S = StockPriceDaily

    first_q = db.query(S.edinet_code, func.min(S.trade_date)).group_by(S.edinet_code)
    win_q = (db.query(S.edinet_code,
                      func.sum(case((S.volume > 0, 1), else_=0)),
                      func.count(),
                      func.count(S.volume),
                      # 終値が1種類か。count(DISTINCT close) は社ごとの並べ替えになり、全社だと約0.7秒余計にかかる（#1552）
                      func.min(S.close) == func.max(S.close))
             .filter(S.trade_date >= start).group_by(S.edinet_code))
    if edinet_codes is not None:
        codes = list(edinet_codes)
        first_q = first_q.filter(S.edinet_code.in_(codes))
        win_q = win_q.filter(S.edinet_code.in_(codes))
    first = dict(first_q.all())
    in_win = {ec: (int(t or 0), n, nv, bool(one)) for ec, t, n, nv, one in win_q.all()}

    out = {}
    for ec, first_date in first.items():
        if not ec:
            continue
        n_traded, n_rows, n_volume, one_close = in_win.get(ec, (0, 0, 0, False))
        out[ec] = {
            "status": classify_liquidity(n_traded=n_traded, n_rows=n_rows, n_volume=n_volume,
                                         one_close=one_close, first_date=first_date, window_start=start),
            "n_traded": n_traded, "window_start": start, "asof": asof,
        }
    return out


_ILLIQUID_KEPT = "illiquid_price_codes"    # `Session.info` のキー: (調べたトランザクション, 社の集合)


def illiquid_price_codes(db) -> set:
    """値付きなし（直近 `LIQUIDITY_WINDOW_BDAYS` 営業日に売買が1日も成立していない）社の集合。

    全社ぶんの日次を読むので1回が重く、売り候補の判定1回の中で5回呼ばれる。そこで**同じトランザクションの
    中では1回だけ調べて使い回す**（#1552）。commit / rollback / close で終われば調べ直す。日次の株価を書く側は
    どれも commit で終わり、確定する前に読み直す経路は無いので、消し忘れの余地が無い。
    **セッションをまたいで覚えない**——株価が変わったことを確実に見分ける印が無く、古い答えは買えない社を
    候補へ戻す。
    """
    tx, kept = db.get_transaction(), db.info.get(_ILLIQUID_KEPT)
    if tx is not None and kept is not None and kept[0] is tx:
        return set(kept[1])
    codes = {ec for ec, v in price_liquidity(db).items() if v["status"] == LIQUIDITY_NONE}
    db.info[_ILLIQUID_KEPT] = (db.get_transaction(), frozenset(codes))   # 上の問い合わせで必ず始まっている
    return codes


def last_traded_date(db, edinet_code: str):
    """最後に売買が成立した（出来高>0 の）日。日次の窓 → 週次（その週の初日）の順に探す。無ければ None。"""
    d = (db.query(func.max(StockPriceDaily.trade_date))
         .filter(StockPriceDaily.edinet_code == edinet_code, StockPriceDaily.volume > 0).scalar())
    if d:
        return d
    w = (db.query(func.max(StockPriceWeekly.week_start))
         .filter(StockPriceWeekly.edinet_code == edinet_code, StockPriceWeekly.volume_sum > 0).scalar())
    return str(w) if w else None


# ── 5f-6. 一般の個人投資家が買えない市場（Issue #1472）──────────────────────────
# TOKYO PRO Market は特定投資家（プロ）向けの市場で、一般の個人投資家は買い注文を出せない。
# 値付きなし（#1471）の条件だけでは、たまに約定する社が残る。表記は `companies.market` の値
# （`collector_utils.JPX_MARKET_ALIASES` が data_j の「PRO Market」をそのまま保存する・#1015）。
PRO_MARKET = "PRO Market"


def pro_market_codes(db) -> set:
    """`companies.market` が TOKYO PRO Market の社の集合。市場が空欄（不明）の社は入れない。"""
    return {ec for (ec,) in db.query(Company.edinet_code).filter(Company.market == PRO_MARKET).all() if ec}


# ── 5f-6b. 財務を外貨で報告する社（Issue #1507）──────────────────────────────────
# 書類の値はユニットID が USD のまま DB に入っている（読み取りは単位を見ない）。株価は円なので、1株あたりの値や
# PER・PBR・理論株価が為替の分（約 150 倍）ずれる。換算はせず、分析の対象から外す（ユーザー判断・2026-12-22）。
# 社を足すのは、書類のユニットID を確かめてから。円へ戻った社は、最新の通期が円になったら行を消す。
# 表と食い違う社は、収集が残した通貨の記録との照合が毎晩知らせる（`collector_financials.reporting_currency_mismatches`・#1528）。
#   - E01725 三井海洋開発: 2021 年の通期（S100NRKL）から米ドル。2020 年までは円。S100YUQZ は USD 472 行・JPY 33 行
#   - E05951 ビート・ホールディングス: 収集した全期間が米ドル（通期の行は無い）。S100YW89 は USD 196 行・円換算 196 行
FOREIGN_CURRENCY_REPORTERS = {"E01725": "USD", "E05951": "USD"}


def foreign_currency_codes(db) -> set:
    """財務を外貨で報告する社のうち `companies` にある社の集合（登録表をそのまま返さない＝該当なしなら条件を積まない）。"""
    return {ec for (ec,) in db.query(Company.edinet_code)
                              .filter(Company.edinet_code.in_(list(FOREIGN_CURRENCY_REPORTERS))).all()}


def tradable_filters(db, *, is_active=None, edinet_code=None, include_pro_market: bool = False) -> list:
    """「買える銘柄」の WHERE 条件（#315 の上場廃止除外 ＋ #605 の価格停止除外 ＋ #1471 の値付きなし除外
    ＋ #1472 の TOKYO PRO Market 除外 ＋ #1507 の財務が外貨建ての社の除外）。

    **推奨・ギャップ・ネットキャッシュ・売却ランキングの4経路が必ずこれを共有する。**
    1箇所だけ直すと「推奨には出ないが売却候補には出る」状態になる。

    表示だけでなく**計算の母集団**も同じ判定を共有する（#780）: sector_ols の当日回帰は
    `financial_records`＋`companies` の JOIN を読むので、`is_active` / `edinet_code` に
    その列を渡して同じ条件を掛ける。既定は `FinancialMetric`（VIEW）の列。判定の中身を
    呼び出し側で書き写さないこと。

    `is_active` 未設定（旧データ・外部結合で companies に行が無い社）は対象に含める
    （`isnot(False)` で NULL を許容）。

    値付きなし（#1471）は `illiquid_price_codes`。基準が DB の最新取引日なので、価格停止と違って
    写しが古くなっても全社が外れることはない。

    `include_pro_market=True` は**表示だけ**の切り替え（ランキング・スクリーニングの「TOKYO PRO Market を
    含める」）。**計算の母集団（sector_ols の当日回帰・代表 as-of・標準化基準）は既定のまま呼ぶ**——
    買えない社の株価で係数を作らない。オンでも値付きなし・価格停止・廃止の除外は効いたまま。

    財務が外貨建ての社（#1507）は**買えるが数字の単位が合わない**ので、切り替え無しで常に外す。
    """
    is_active = FinancialMetric.is_active if is_active is None else is_active
    edinet_code = FinancialMetric.edinet_code if edinet_code is None else edinet_code
    conds = [is_active.isnot(False)]
    codes = stale_price_codes(db) | illiquid_price_codes(db) | foreign_currency_codes(db)
    if not include_pro_market:
        codes |= pro_market_codes(db)
    if codes:
        conds.append(edinet_code.notin_(codes))
    return conds


def non_tradable_codes(db) -> set:
    """`tradable_filters` を満たさない社の edinet_code 集合（companies 基準・#780）。

    producer が保存する代表 as-of（`macro_snapshots.tradable_snapshot_asof`）から、もう買えない社を
    除くために使う。条件は Python で書き直さず、`tradable_filters` を `companies` の列で評価した
    否定で引く（判定の源を1つに保つ）。companies に行が無い社はここに入らない＝「買えない」と
    数えない（`stale_price_codes` が価格行の無い社を落とさないのと同じ保守側）。

    例外は握らない（`stale_price_codes` と同じ理由: 空集合へ倒すと除外が黙って無効になる）。
    """
    from sqlalchemy import and_, not_
    conds = tradable_filters(db, is_active=Company.is_active, edinet_code=Company.edinet_code)
    return {ec for (ec,) in db.query(Company.edinet_code).filter(not_(and_(*conds))).all() if ec}


def non_tradable_breakdown(db) -> dict:
    """`non_tradable_codes` を理由別に分ける（#806・#1471・#1472・#1507）。
    `{"delisted", "stale", "illiquid", "pro_market", "foreign_currency"}` の各 set。

    分析タブが「何社をなぜ外したか」を1行で出すために使う。**どれに入るかを決めるのは
    `non_tradable_codes` だけ**で、ここは理由の札を付けるだけ（判定を書き写さない）。
    和は常に `non_tradable_codes` と一致する（重ならない）。

    廃止社のほとんどは価格も止まっているので、上場廃止（`is_active=False`）を優先し、次に価格停止
    （`is_active` が立ったまま最終株価日が古い＝廃止の追随待ち・#605）、値付きなし（行はあるが
    売買が成立していない・#1471）、TOKYO PRO Market（#1472）、残りを財務が外貨建ての社（#1507）とする。
    二重に数えると内訳の和が除外数と合わない。
    除外対象が無ければ追加の問い合わせをしない。
    """
    codes = non_tradable_codes(db)
    if not codes:
        return {"delisted": set(), "stale": set(), "illiquid": set(), "pro_market": set(),
                "foreign_currency": set()}
    delisted = {ec for (ec,) in db.query(Company.edinet_code)
                                  .filter(Company.is_active.is_(False)).all() if ec} & codes
    stale = (stale_price_codes(db) & codes) - delisted
    illiquid = (illiquid_price_codes(db) & codes) - delisted - stale
    pro_market = (pro_market_codes(db) & codes) - delisted - stale - illiquid
    return {"delisted": delisted, "stale": stale, "illiquid": illiquid, "pro_market": pro_market,
            "foreign_currency": codes - delisted - stale - illiquid - pro_market}


# ── 5f-7. 12か月でない決算（決算期変更・Issue #1473）──────────────────────────────
# 期首日の列は無いので、月数は**同じ社の1つ前の通期の期末日との日数**から出す（EDINET を取り直さない）。
# 元の値（financial_records）は変えない。使うのは計算と表示の側だけ：
#   - sector_ols の当日回帰は 12 か月でない最新決算を学習から外す（説明変数に EPS があり、1 年分の株価と
#     次元が揃わない）。読んだが回帰に入らない行は `_prune_unwritten` が乖離率を消す＝画面では「—」
#   - 企業詳細は年の横に月数を出し、売上高・営業利益の年換算（× 12 ÷ 月数）を添える
#   - 画面の売上成長率は年換算どうしで比べ、印を付ける（`serializers.display_growth`・#1520）
# 前の通期が無い社・18 か月超（途中の年が抜けているだけ）は「不明」として
# 12 か月と同じに扱う（外さない）。VIEW の成長率・Zスコアは変えていない（#1473 で小さい案を選んだ）。
PERIOD_FULL_YEAR_DAYS = (350, 380)   # この日数の範囲は 12 か月（期末日が月末でない社・閏年を吸収）
PERIOD_MIN_DAYS = 28                 # これ未満は「1 か月未満」＝0 を返す（書類どおりの短い決算。E05137 の 8 日・#1483）
PERIOD_MAX_DAYS = 549                # これを超えると途中の年の欠け（会社法の変更年度は最長 18 か月）
DAYS_PER_MONTH = 30.44


def period_months_from_days(days: int | None) -> int | None:
    """前の通期の期末日からの日数を月数にする。12 か月は 12、判定できなければ None（＝12 か月扱い）。

    1 か月未満（1〜27 日）は 0 を返す＝短い決算（#1483）。以前はデータの異常とみなして None（12 か月扱い）に
    していたが、9444 トーシンHD（E05137）は 2026-05-01〜05-08 の 8 日間を 1 事業年度とする本物の有価証券報告書
    （S100Z3JM・DEI も 8 日）を出しており、8 日分の売上が 1 年分として業種別OLS に入っていた。
    """
    if days is None or days <= 0 or days > PERIOD_MAX_DAYS:
        return None
    if days < PERIOD_MIN_DAYS:
        return 0
    lo, hi = PERIOD_FULL_YEAR_DAYS
    if lo <= days <= hi:
        return 12
    return max(1, round(days / DAYS_PER_MONTH))


def annual_period_months(db, edinet_code: str | list[str] | None = None,
                         recent: int | None = None) -> dict:
    """通期行ごとの月数 `{(edinet_code, period_end): months | None}`。

    1 つ前の通期は**期末日の順**で取る（年の順ではない。決算期変更の年は同じ年に通期が 2 行ある）。
    Render の転送量を増やさないため、要る分だけ読む: `edinet_code` を渡すとその社（1 社かコードの一覧）だけ、
    `recent` を渡すと各社の新しい方から `recent` 期だけ。`recent` で切った一番古い期は前の期が見えないので
    不明（None）になる——最新の期とその前の期の月数が要るなら 3 を渡す。
    """
    q = (db.query(FinancialRecord.edinet_code, FinancialRecord.period_end)
           .filter(FinancialRecord.period_type == "annual",
                   FinancialRecord.period_end.isnot(None)))
    if isinstance(edinet_code, str):
        q = q.filter(FinancialRecord.edinet_code == edinet_code)
    elif edinet_code is not None:
        q = q.filter(FinancialRecord.edinet_code.in_(list(edinet_code)))
    if recent is not None:
        rn = func.row_number().over(partition_by=FinancialRecord.edinet_code,
                                    order_by=FinancialRecord.period_end.desc()).label("rn")
        sub = q.add_columns(rn).subquery()
        q = db.query(sub.c.edinet_code, sub.c.period_end).filter(sub.c.rn <= recent)
    out: dict = {}
    prev: dict = {}
    for ec, pe in sorted(q.all()):
        before = prev.get(ec)
        out[(ec, pe)] = period_months_from_days((pe - before).days if before else None)
        prev[ec] = pe
    return out


def is_short_period(months: int | None) -> bool:
    """12 か月でない（と判定できた）決算か。不明（None）は 12 か月扱いで False。"""
    return months is not None and months != 12


def annual_month_pairs(months: dict) -> dict:
    """`annual_period_months` の戻りを `{(ec, 期末日): (今期の月数, 前期の月数)}` にする。

    前期は期末日の順で 1 つ前の通期。最初の通期の前期は None。並びは社ごとに古い期から。
    """
    out: dict = {}
    prev: dict = {}
    for (ec, pe), m in sorted(months.items(), key=lambda kv: kv[0]):
        out[(ec, pe)] = (m, prev.get(ec))
        prev[ec] = m
    return out


def annualized_growth_pct(growth: float | None, months: int | None, prev_months: int | None) -> float | None:
    """前年比（%）を年換算どうしの比に直す: `(1 + g/100) × 前期の月数 ÷ 今期の月数 − 1`。

    VIEW の前年比と月数だけで計算でき、元の額は要らない。不明（None）の月数は 12 か月として扱う。
    0 か月（1 か月未満の決算・#1483）は割れないので None。画面（#1520）と計測の道具（`momentum_gate`・#1478）が共有する。
    """
    m, pm = (12 if months is None else months), (12 if prev_months is None else prev_months)
    if growth is None or m <= 0 or pm <= 0:
        return None
    return round(((1 + float(growth) / 100) * pm / m - 1) * 100, 2)


# ── 5g. ハイパーパラメータ自動探索の結果永続化（Issue #264）─────────────────────
# hyperparameter_search.py（ローカル専用CLI）が walk-forward OOF rank-IC 等を目的関数として
# 探索した best params を保存する。plugin_name 単位で最新1件のみ保持（履歴不要）。

class PluginTunedParams(Base):
    """プラグインごとの自動調整済みハイパーパラメータ（最新1件のみ・plugin_name PK）。"""
    __tablename__ = "plugin_tuned_params"

    plugin_name      = Column(String(40), primary_key=True)
    params_json      = Column(JSON, nullable=False)    # best params（execute にそのまま渡せる形）
    objective_name   = Column(String(20), nullable=False)  # "rank_ic" | "ic_ir" | "long_short"
    objective_value  = Column(Float)
    leaderboard_json = Column(JSON)                    # 上位20件のみ（肥大化防止）
    n_combos         = Column(Integer)
    data_fingerprint = Column(String(64))              # 探索に使ったデータのハッシュ（鮮度警告用）
    tuned_at         = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    # 比較可能性の根拠（#590・ADR-0047）。objective_value は「そのとき存在したパネルでの値」で
    # あり、単体では月をまたいだ比較に使えない。fold 数を列で持つのは、今回の診断
    # （0.5068=10 fold / 0.0221=55 fold）が leaderboard_json を展開しないと見えなかったため。
    prev_objective_value     = Column(Float)    # 直前の保存値（WARNING を出した根拠）
    champion_objective_value = Column(Float)    # 今回のパネル上で測り直した champion の値
    n_periods                = Column(Integer)  # best の OOF fold 数
    n_oof_samples            = Column(Integer)  # best の OOF サンプル数

    # 探索を予算の手前で畳んだか（#638・ADR-0054）。`n_combos` は**実際に評価した件数**で、
    # こちらは**計画した件数**。両者が一致すれば完走、`n_combos < n_combos_planned` なら
    # 空間の一部しか見ていない＝champion と比べるときの条件そのものになる。
    n_combos_planned         = Column(Integer)


def upsert_tuned_params(db, plugin_name: str, params: dict, objective_name: str,
                        objective_value: float | None, leaderboard: list,
                        n_combos: int, data_fingerprint: str | None = None, *,
                        prev_objective_value: float | None = None,
                        champion_objective_value: float | None = None,
                        n_periods: int | None = None,
                        n_oof_samples: int | None = None,
                        n_combos_planned: int | None = None) -> None:
    """探索結果を plugin_tuned_params へ upsert する（plugin_name で冪等・db.merge）。

    **完走した結果とは限らない**（#638・ADR-0054）。探索は予算の手前で畳むことがあり、
    途中の暫定ベストもここへ書く。何件まで見た結果かは `n_combos`（評価した件数）と
    `n_combos_planned`（計画した件数）の対で読む。
    """
    db.merge(PluginTunedParams(
        plugin_name=plugin_name, params_json=params, objective_name=objective_name,
        objective_value=objective_value, leaderboard_json=leaderboard[:20],
        n_combos=n_combos, data_fingerprint=data_fingerprint,
        tuned_at=datetime.now(timezone.utc),
        prev_objective_value=prev_objective_value,
        champion_objective_value=champion_objective_value,
        n_periods=n_periods, n_oof_samples=n_oof_samples,
        n_combos_planned=n_combos_planned,
    ))
    db.commit()


def get_tuned_params(db, plugin_name: str) -> dict | None:
    """自動調整済みパラメータを読む（未調整なら None・graceful degrade）。"""
    row = db.query(PluginTunedParams).filter_by(plugin_name=plugin_name).first()
    if row is None:
        return None
    return {
        "params":           row.params_json,
        "objective_name":   row.objective_name,
        "objective_value":  row.objective_value,
        "n_combos":         row.n_combos,
        "data_fingerprint": row.data_fingerprint,
        "tuned_at":         row.tuned_at.isoformat() if row.tuned_at else None,
        "prev_objective_value":     row.prev_objective_value,
        "champion_objective_value": row.champion_objective_value,
        "n_periods":                row.n_periods,
        "n_oof_samples":            row.n_oof_samples,
        "n_combos_planned":         row.n_combos_planned,
    }


def prices_on_or_after(db, codes: list, after: str) -> dict:
    """各 edinet_code の after 以降・最初の終値を返す（バックテストのエントリー用）。

    解像度自動切替: after が daily 窓内なら daily を引き、無ければ weekly にフォールバック。
    戻り値: {edinet_code: {"price": close, "date": trade_date}}。
    """
    if not codes:
        return {}
    result: dict = {}
    if after >= _daily_cutoff():
        result.update(_first_from(db, StockPriceDaily, StockPriceDaily.close, codes, after))
    missing = [c for c in codes if c not in result]
    if missing:
        result.update(_first_from(db, StockPriceWeekly, StockPriceWeekly.close_last, missing, after))
    return result


def latest_prices(db, codes: list) -> dict:
    """各 edinet_code の最新終値を返す（バックテストのイグジット='now' 用）。daily 優先・無ければ weekly。"""
    if not codes:
        return {}
    result = _latest_from(db, StockPriceDaily, StockPriceDaily.close, codes)
    missing = [c for c in codes if c not in result]
    if missing:
        result.update(_latest_from(db, StockPriceWeekly, StockPriceWeekly.close_last, missing))
    return result


def _first_from(db, model, price_col, codes: list, after: str) -> dict:
    from sqlalchemy import func as _f
    sq = (
        db.query(model.edinet_code, _f.min(model.trade_date).label("d"))
        .filter(model.edinet_code.in_(codes), model.trade_date >= after)
        .group_by(model.edinet_code).subquery()
    )
    rows = (
        db.query(model.edinet_code, price_col, model.trade_date)
        .join(sq, (model.edinet_code == sq.c.edinet_code) & (model.trade_date == sq.c.d))
        .all()
    )
    return {r[0]: {"price": r[1], "date": r[2]} for r in rows}


def _latest_from(db, model, price_col, codes: list) -> dict:
    from sqlalchemy import func as _f
    sq = (
        db.query(model.edinet_code, _f.max(model.trade_date).label("d"))
        .filter(model.edinet_code.in_(codes))
        .group_by(model.edinet_code).subquery()
    )
    rows = (
        db.query(model.edinet_code, price_col, model.trade_date)
        .join(sq, (model.edinet_code == sq.c.edinet_code) & (model.trade_date == sq.c.d))
        .all()
    )
    return {r[0]: {"price": r[1], "date": r[2]} for r in rows}


# ── 4. 収集ジョブログ ──────────────────────────────────────────────────────

class CollectionLog(Base):
    __tablename__ = "collection_logs"

    id           = Column(Integer, primary_key=True, autoincrement=True)
    job_type     = Column(String(50))          # full / incremental / single
    status       = Column(String(20))          # running / done / error
    started_at   = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    finished_at  = Column(DateTime)
    companies_processed = Column(Integer, default=0)
    records_saved       = Column(Integer, default=0)
    errors_count        = Column(Integer, default=0)
    message      = Column(Text)


# ── 4b. アプリ設定永続化 ───────────────────────────────────────────────────────
# Render 等 ephemeral FS 環境でも設定が再起動後も保持されるよう DB に格納する。
# APP_PASSWORD のリセット結果はここに書き込まれ、起動時に env より優先して読まれる。

class AppSetting(Base):
    __tablename__ = "app_settings"

    key        = Column(String(64), primary_key=True)
    value      = Column(Text, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


# Render 用の写し（Supabase）を最後にローカル正本から入れ替え終えた時刻（ISO・UTC・#1329・ADR-0081）。
# 書き手は `scripts/render_sync.py`（**Supabase 側の** app_settings へ、全表の照合が合ったときだけ書く）、
# 読み手は `routers/morning.read_only_note` と `/api/system/info`（画面の「最終同期」）。**キーをここに置く**のは、
# 本番のコード（routers・api）から `scripts/` を import しない規則のため。ローカル正本にはこの行は無い。
REPLICA_SYNCED_AT_KEY = "replica_synced_at"


# JPX 業種マスタを最後に取得できた時刻（ISO・UTC）。書き手は `update_industry_from_jpx`、
# 読み手は `batch_freshness.PRODUCERS`（#632）。**キーをここに置く**のは、batch_freshness が
# 「import 時に副作用を持つモジュールを呼ばない」制約を持ち、collector 系を参照できないため。
KEY_JPX_INDUSTRY_LAST_SUCCESS = "jpx_industry_last_success"
# EDINET コードリストで業種の空欄を補完できた時刻（#784）。書き手は
# `fill_industry_from_edinet_codelist`、読み手は同じく `batch_freshness.PRODUCERS`。
KEY_EDINET_CODELIST_LAST_SUCCESS = "edinet_codelist_last_success"

# Yahoo の gap-fill が DB の直前値と100倍以上離れたバーを**書かなかった**社（JSON・#765）。
# 「新しく起きたか」を判定するためだけの記録で、書く・書かないの判断には使わない。書き手も
# 読み手も `collector_prices.classify_scale_rejections`（夜間の gap-fill の後）。
KEY_YAHOO_SCALE_REJECTIONS = "yahoo_scale_rejections"

# J-Quants から受け取った最新の営業日の `C ÷ AdjC`（JSON・#1357・ADR-0055 決定4-14）。その日より後の調整の積
# なので、12 週遅れの `AdjFactor` を待たずに分割の倍率が分かる。書き手は毎晩の catchup、読み手は台帳
# （`corporate_actions.load_pending_adjustments`）だけ。
KEY_JQUANTS_PENDING_ADJ = "jquants_pending_adj"

# 財務を外貨で報告する社の、最新の決算の通貨（JSON・#1528）。登録表 `FOREIGN_CURRENCY_REPORTERS` と毎晩比べるための
# 記録で、分析の対象から外す判断には使わない。書き手も読み手も `collector_financials`（通期と半期の収集・夜間の照合）。
KEY_REPORTING_CURRENCIES = "reporting_currencies"


# ── 5. マクロデータ（為替・金利・指数・コモディティ） ──────────────────────

class MacroData(Base):
    __tablename__ = "macro_data"
    __table_args__ = (
        UniqueConstraint("series_code", "trade_date", name="uq_macro_series_date"),
        Index("ix_macro_series_date", "series_code", "trade_date"),
    )

    id          = Column(Integer, primary_key=True, autoincrement=True)
    series_code = Column(String(32), nullable=False)  # "USDJPY" / "JP_TANKAN_NONMFG_LARGE" 等
    series_name = Column(String(50))                  # 表示名（"USD/JPY"・"米10年金利" 等）
    category    = Column(String(20))                  # "fx" / "rate" / "equity" / "commodity"
    trade_date  = Column(String(10), nullable=False)  # "YYYY-MM-DD"
    open        = Column(Float)
    high        = Column(Float)
    low         = Column(Float)
    close       = Column(Float, nullable=False)
    volume      = Column(Float)
    created_at  = Column(DateTime, default=lambda: datetime.now(timezone.utc))


# ── 5b. M-1 per-stock 階層マクロ・ベータ推論結果（#214 / ADR-0002）─────────────
# macro_beta_inference.py（GitHub Actions 推論バッチ・本番非搭載）が書き込み、M-1
# プラグイン（producer）が読む。MCMC はリクエスト時に回せないためバッチ分離する
# （ADR-0002「実行アーキ＝推論バッチ分離」）。縦持ち・DDL 追加のみ・Supabase 容量軽微。

class MacroBetaLoading(Base):
    """per-stock × 共有マクロ因子の事後ローディング（平均・SE）。

    銘柄切片は factor_name="_intercept" の行として格納する（producer が
    μ = intercept + Σ_f beta_f · macro_f を復元する）。事後SE は R1' の素。"""
    __tablename__ = "macro_beta_loadings"
    __table_args__ = (
        UniqueConstraint("run_id", "edinet_code", "factor_name", name="uq_macro_beta_loading"),
        Index("ix_macro_beta_loading_code", "edinet_code"),
    )

    id           = Column(Integer, primary_key=True, autoincrement=True)
    run_id       = Column(String(40), nullable=False)
    edinet_code  = Column(String(10), nullable=False)
    factor_name  = Column(String(40), nullable=False)   # マクロ feature 名 or "_intercept"
    loading_mean = Column(Float, nullable=False)         # 事後平均 β（= μ の予測係数）
    loading_se   = Column(Float)                         # 事後SE（R1' の素）
    created_at   = Column(DateTime, default=lambda: datetime.now(timezone.utc))


# macro_beta の収束ゲート結果（#609）。**文字列を直接書かない**——`get_macro_beta` の
# フィルタと `macro_beta_inference` の persist が同じ語を見ている必要がある。
MACRO_BETA_STATUS_LIVE = "live"
MACRO_BETA_STATUS_QUARANTINED = "quarantined"


class MacroBetaMeta(Base):
    """推論ラン単位のメタ（選択因子集合・因子共分散 Σ_macro・ハイパラ・ゲート結果）。"""
    __tablename__ = "macro_beta_meta"
    __table_args__ = (
        UniqueConstraint("run_id", name="uq_macro_beta_meta_run"),
    )

    id               = Column(Integer, primary_key=True, autoincrement=True)
    run_id           = Column(String(40), nullable=False)
    snapshot_date    = Column(String(10))               # "YYYY-MM-DD"
    selected_factors = Column(JSON)                     # list[str]
    factor_cov       = Column(JSON)                     # list[list[float]]（Σ_macro・R_macro 用）
    hyperparams      = Column(JSON)                     # dict（draws/tune/target_accept 等）
    # 収束ゲートの判定結果（#609）。"live" = producer が読む / "quarantined" = 保全のみ。
    # **NULL は status 列が無かった時代の run** で live として扱う（既存2件の意味を変えない）。
    # 隔離を持つ理由: これが無いとゲートは persist 自体を止めるしかなく、reject のたびに
    # 6時間の計算が丸ごと消えていた（2026-09-03 に実際そうなった）。
    status           = Column(String(16))
    created_at       = Column(DateTime, default=lambda: datetime.now(timezone.utc))


# ── 5f. recommend ファクタープレミアム（Fama-MacBeth・Issue #271）───────────────
# recommend_factor_premia.py（ローカル専用CLI）が期間ごとの断面OLS係数を時系列平均した
# ファクタープレミアム（Newey-West補正済みSE付き）を書き込み、recommend プラグインの
# 「統計的最適化」プリセットが読む。macro_beta と同じ producer/consumer 分離パターン。

class RecommendFactorPremium(Base):
    """recommend の指標ごとのFama-MacBethファクタープレミアム（縦持ち・run_id単位）。"""
    __tablename__ = "recommend_factor_premia"
    __table_args__ = (
        UniqueConstraint("run_id", "factor_name", name="uq_recommend_factor_premia"),
    )

    id             = Column(Integer, primary_key=True, autoincrement=True)
    run_id         = Column(String(40), nullable=False)
    factor_name    = Column(String(40), nullable=False)   # recommend.METRICS の1つ
    mean_b         = Column(Float, nullable=False)         # 期間別β_tの時系列平均（プリセット重み）
    newey_west_se  = Column(Float)                          # Newey-West補正済みSE
    t_stat         = Column(Float)
    p_value        = Column(Float)
    n_periods      = Column(Integer)                        # 回帰に使った有効期間数
    # 推定に使った断面前処理の世代（plugins.utils.PREPROCESS_VERSION・Issue #517）。
    # **NULL は「#509 以前の生スケール」**＝消費側は採用せずバランス型へフォールバックする。
    # 既存行のバックフィルは不要（NULL がそのまま正しい意味を持つ）。
    preprocess_version = Column(String(20))
    computed_at    = Column(DateTime, default=lambda: datetime.now(timezone.utc))


def upsert_recommend_factor_premia(db, run_id: str, rows: list) -> int:
    """recommend_factor_premia.py の結果を upsert する（run_id+factor_name で冪等）。

    rows = [{run_id, factor_name, mean_b, newey_west_se, t_stat, p_value, n_periods,
             preprocess_version}, ...]
    Postgres / SQLite 両対応。戻り値は書き込み行数。
    """
    if not rows:
        return 0
    dialect = db.bind.dialect.name if db.bind is not None else "postgresql"
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as _insert
    else:
        from sqlalchemy.dialects.postgresql import insert as _insert

    stmt = _insert(RecommendFactorPremium).values(rows)
    stmt = stmt.on_conflict_do_update(
        index_elements=["run_id", "factor_name"],
        set_={
            "mean_b":        stmt.excluded.mean_b,
            "newey_west_se": stmt.excluded.newey_west_se,
            "t_stat":        stmt.excluded.t_stat,
            "p_value":       stmt.excluded.p_value,
            "n_periods":     stmt.excluded.n_periods,
            "preprocess_version": stmt.excluded.preprocess_version,
        },
    )
    db.execute(stmt)
    return len(rows)


def get_latest_factor_premia(db, run_id: str | None = None) -> dict:
    """recommend ファクタープレミアムを読む（recommend.resolve_weights 用）。

    run_id 未指定なら最新ラン（computed_at 最大・同時刻は id で決定）。
    戻り値: {factor_name: {"mean_b", "newey_west_se", "t_stat", "p_value", "n_periods",
    "preprocess_version"}}。未蓄積なら空dict。

    `preprocess_version` は推定時の断面前処理の世代（Issue #517）。**採否の判断は呼び出し側**
    （`recommend.get_dynamic_preset`）が行う——ここで弾くと診断用に古いランを読むこともできなくなる。
    """
    if run_id is None:
        latest = (db.query(RecommendFactorPremium)
                  .order_by(RecommendFactorPremium.computed_at.desc(),
                            RecommendFactorPremium.id.desc())
                  .first())
        if latest is None:
            return {}
        run_id = latest.run_id
    rows = db.query(RecommendFactorPremium).filter_by(run_id=run_id).all()
    return {
        r.factor_name: {
            "mean_b":        r.mean_b,
            "newey_west_se": r.newey_west_se,
            "t_stat":        r.t_stat,
            "p_value":       r.p_value,
            "n_periods":     r.n_periods,
            "preprocess_version": r.preprocess_version,
        }
        for r in rows
    }


# ── 5g. 会社予想開示（statement_disclosure・Issue #322）───────────────────────
# J-Quants /fins/summary（決算短信サマリー）の生データをそのまま蓄積する。
# DisclosedDate 基準の point-in-time 原則（ルックアヘッド防止）で使うため disc_date を
# 素直に保持し、同一銘柄・同一日の複数開示（本開示＋ForecastRevision 等）も disc_no
# （J-Quants の開示番号・グローバルに一意）をキーに全件そのまま残す。予想対比サプライズ
# 等の特徴量化（f_*/m_*/d_f_*）は別タスク（Issue #322 改善案③）で行う。

class StatementDisclosure(Base):
    """決算短信サマリーの生開示データ（1開示 = 1レコード）。"""
    __tablename__ = "statement_disclosure"
    __table_args__ = (
        Index("ix_statement_disclosure_edinet_date", "edinet_code", "disc_date"),
    )

    disc_no      = Column(String(20), primary_key=True)   # DiscNo（開示番号・グローバルに一意）
    edinet_code  = Column(String(10), ForeignKey("companies.edinet_code"), nullable=False)
    sec_code     = Column(String(6))
    disc_date    = Column(String(10), nullable=False)      # DiscDate "YYYY-MM-DD"（point-in-time キー）
    disc_time    = Column(String(8))                       # DiscTime "HH:MM:SS"
    doc_type     = Column(String(60))                      # DocType（FYFinancialStatements_Consolidated_IFRS 等）
    cur_per_type = Column(String(4))                       # CurPerType（FY/1Q/2Q/3Q）
    cur_per_st   = Column(String(10))
    cur_per_en   = Column(String(10))
    cur_fy_st    = Column(String(10))
    cur_fy_en    = Column(String(10))
    nxt_fy_st    = Column(String(10))
    nxt_fy_en    = Column(String(10))

    # 実績
    sales   = Column(Float)
    op      = Column(Float)
    odp     = Column(Float)   # 経常利益（IFRS採用企業は空＝概念なし）
    np      = Column(Float)
    eps     = Column(Float)
    deps    = Column(Float)
    div_ann = Column(Float)   # 実績年間配当

    # 予想（当期）
    f_sales   = Column(Float)
    f_op      = Column(Float)
    f_odp     = Column(Float)
    f_np      = Column(Float)
    f_eps     = Column(Float)
    f_div_ann = Column(Float)

    # 予想（翌期）
    nxf_sales = Column(Float)
    nxf_op    = Column(Float)
    nxf_odp   = Column(Float)
    nxf_np    = Column(Float)
    nxf_eps   = Column(Float)
    nxf_div_ann = Column(Float)   # NxFDivAnn（#1549）。集め直していないので、それより前に集めた行は NULL

    # 株式数（#462）。v2 の `/equities/master` は株式数を持たないため、J-Quants 経由の
    # issued_shares 補完はこの列が唯一の入口。主経路は XBRL パース（financial_records）で、
    # ここは NULL のときだけ埋める副経路である点は従来どおり。
    sh_out_fy = Column(Float)   # ShOutFY: 期末発行済株式数（自己株含む）
    tr_sh_fy  = Column(Float)   # TrShFY: 期末自己株式数

    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


def upsert_statement_disclosures(db, rows: list) -> int:
    """statement_disclosure を disc_no（PK）で upsert する。Postgres / SQLite 両対応。

    rows = [{disc_no, edinet_code, sec_code, disc_date, ..., f_eps, nxf_eps}, ...]
    戻り値は書き込み行数。
    """
    if not rows:
        return 0
    dialect = db.bind.dialect.name if db.bind is not None else "postgresql"
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as _insert
    else:
        from sqlalchemy.dialects.postgresql import insert as _insert

    update_cols = [c.name for c in StatementDisclosure.__table__.columns
                   if c.name not in ("disc_no", "created_at")]
    stmt = _insert(StatementDisclosure).values(rows)
    stmt = stmt.on_conflict_do_update(
        index_elements=["disc_no"],
        set_={col: getattr(stmt.excluded, col) for col in update_cols},
    )
    db.execute(stmt)
    return len(rows)


# ── 6. XBRL 生データ中間テーブル ──────────────────────────────────────────

class XbrlRawDocument(Base):
    """EDINET XBRL CSV の生データ。新指標追加時に再 parse する用。1 書類 = 1 レコード。"""
    __tablename__ = "xbrl_raw_documents"
    __table_args__ = (
        UniqueConstraint("doc_id", name="uq_xbrl_raw_doc_id"),
        Index("ix_xbrl_raw_edinet_period", "edinet_code", "period_end"),
    )

    id              = Column(Integer, primary_key=True, autoincrement=True)
    doc_id          = Column(String(20), nullable=False, index=True)
    edinet_code     = Column(String(10), nullable=False, index=True)
    period_end      = Column(Date, nullable=True)
    elements_gz     = Column(LargeBinary, nullable=False)
    elements_format = Column(String(10), default="gzip+json")
    n_rows          = Column(Integer)
    fetched_at      = Column(DateTime, default=lambda: datetime.now(timezone.utc))


def pack_elements(rows: list) -> bytes:
    """[{element, context, value}, ...] を gzip(JSON) に圧縮"""
    return gzip.compress(json.dumps(rows, ensure_ascii=False).encode("utf-8"))


def unpack_elements(blob: bytes) -> list:
    return json.loads(gzip.decompress(blob).decode("utf-8"))


def _parse_period_end(s) -> "date | None":
    """文字列 'YYYY-MM-DD' または date オブジェクトを date に変換する。None/空文字は None を返す。"""
    if s is None:
        return None
    if isinstance(s, date):
        return s
    s = str(s).strip()
    if not s or s in ("", "NULL", "None"):
        return None
    try:
        return date.fromisoformat(s[:10])
    except (ValueError, TypeError):
        return None


def upsert_xbrl_raw(db, doc_id: str, edinet_code: str, period_end: str, rows: list):
    blob = pack_elements(rows)
    now  = datetime.now(timezone.utc)
    stmt = pg_insert(XbrlRawDocument).values(
        doc_id=doc_id, edinet_code=edinet_code, period_end=_parse_period_end(period_end),
        elements_gz=blob, elements_format="gzip+json", n_rows=len(rows), fetched_at=now,
    ).on_conflict_do_update(
        index_elements=["doc_id"],
        set_={"elements_gz": blob, "n_rows": len(rows), "fetched_at": now},
    )
    db.execute(stmt)


# ── 8. 回帰分析の出力（重い派生・本体から隔離） ────────────────────────────
# 業種別OLS/Ridge の予測値・乖離率。financial_records（ソース＋軽い派生）とは
# 別テーブルに保持し、「計算結果」と「生データ」をDB上で分離する。
# 重い回帰計算はローカルで実行し、ここへ書き込む（Render は読むだけ）。

class RegressionResult(Base):
    __tablename__ = "regression_results"
    __table_args__ = (
        PrimaryKeyConstraint("edinet_code", "year", "period_end",
                             name="pk_regression_results"),
        Index("ix_regr_industry_year", "sector", "year"),
    )

    edinet_code          = Column(String(10), nullable=False)
    year                 = Column(Integer, nullable=False)
    period_end           = Column(Date, nullable=True)
    predicted_market_cap = Column(Float)   # 回帰モデル予測時価総額（百万円）
    gap_ratio            = Column(Float)   # 乖離率 %（(予測-実績)/実績*100）
    model                = Column(String(20))   # "ols" / "ridge"
    sector               = Column(String(100))  # 学習に使った業種
    computed_at          = Column(DateTime, default=lambda: datetime.now(timezone.utc),
                                  onupdate=lambda: datetime.now(timezone.utc))


def upsert_regression_result(db, *, edinet_code: str, year: int, period_end: str,
                             predicted_market_cap, gap_ratio, model: str, sector: str):
    """OLS/Ridge の予測値を regression_results に upsert する。

    主キー (edinet_code, year, period_end) で merge するため PostgreSQL / SQLite の
    どちらでも動作する（pg_insert の ON CONFLICT は Postgres 専用のため使わない）。
    `tuning_dry_run()` の内側では何もしない（ADR-0072）。
    """
    if _tuning_dry_run.get():
        return
    db.merge(RegressionResult(
        edinet_code=edinet_code, year=year, period_end=_parse_period_end(period_end),
        predicted_market_cap=predicted_market_cap, gap_ratio=gap_ratio,
        model=model, sector=sector, computed_at=datetime.now(timezone.utc),
    ))


# 1文あたりのバインドパラメータ上限（Postgres 65,535）に対する安全弁。
# 8列なので 2,000 行で 16,000。業種単位の呼び出しなら1チャンクに収まる。
REGRESSION_UPSERT_CHUNK = 2000


def upsert_regression_results_batch(db, rows) -> int:
    """`regression_results` をまとめて upsert する（Issue #506）。

    1行1文の `upsert_regression_result`（`db.merge`）を置き換える。merge は行ごとに
    SELECT→INSERT/UPDATE を出すため、夜間バッチ1回の Egress 台帳で
    **`calls=3,623` / rows=3,611** になっていた（`companies` は #482 の N+1 潰しで
    `calls=2`）。転送量は 0.30MB と小さく、効くのは**往復回数**である。ローカル正本では
    往復が近いので所要 0.5分に吸収されているが、それは接続先が近いから吸収できている
    だけで、構造としては素通しで効く。

    `bulk_update_mappings` は使わない——**UPDATE を束ねない**ことが #464 で実測済み。

    rows = [{edinet_code, year, period_end, predicted_market_cap, gap_ratio, model, sector}, ...]
    `period_end` は文字列でも date でもよい（`_parse_period_end` を通す）。
    戻り値は書き込み行数。

    **単数形と挙動が違う唯一の点**: `period_end` が None の行。`period_end` は PK の一部
    なので Postgres は NOT NULL 違反で落ちる（merge 経路も同じ）が、PK に NULL を許す
    SQLite では ON CONFLICT が NULL を一意と見なさず**重複挿入**になる。テストで None を
    扱う経路は単数形（`test_empty_period_end_normalized`）に残してある。

    `tuning_dry_run()` の内側では何もせず 0 を返す（`replace_macro_*_scores` と同じ作法・
    画面からの「保存しない」実行・ADR-0072）。
    """
    if not rows or _tuning_dry_run.get():
        return 0
    dialect = db.bind.dialect.name if db.bind is not None else "postgresql"
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as _insert
    else:
        from sqlalchemy.dialects.postgresql import insert as _insert

    now = datetime.now(timezone.utc)
    vals = [{
        "edinet_code":          r["edinet_code"],
        "year":                 r["year"],
        "period_end":           _parse_period_end(r["period_end"]),
        "predicted_market_cap": r["predicted_market_cap"],
        "gap_ratio":            r["gap_ratio"],
        "model":                r["model"],
        "sector":               r["sector"],
        "computed_at":          now,
    } for r in rows]

    update_cols = ("predicted_market_cap", "gap_ratio", "model", "sector", "computed_at")
    for i in range(0, len(vals), REGRESSION_UPSERT_CHUNK):
        chunk = vals[i:i + REGRESSION_UPSERT_CHUNK]
        stmt = _insert(RegressionResult).values(chunk)
        stmt = stmt.on_conflict_do_update(
            index_elements=["edinet_code", "year", "period_end"],
            set_={col: getattr(stmt.excluded, col) for col in update_cols},
        )
        db.execute(stmt)
    return len(vals)


def delete_regression_results(db, keys) -> int:
    """`regression_results` から指定キーの行を消す（Issue #905）。

    keys = [(edinet_code, year, period_end), ...]。`period_end` は文字列でも date でもよい
    （`_parse_period_end` を通す）。`period_end` が None のキーは飛ばす——Postgres では PK の
    一部で NOT NULL なので、その行はもともと存在しない。commit は呼び出し側に任せる（upsert と同じ）。
    戻り値は消した行数。`tuning_dry_run()` の内側では何もせず 0 を返す（ADR-0072）。
    """
    if _tuning_dry_run.get():
        return 0
    norm = sorted({
        (ec, int(y), pe)
        for ec, y, p in keys
        if (pe := _parse_period_end(p)) is not None
    })
    if not norm:
        return 0
    key_cols = tuple_(RegressionResult.edinet_code, RegressionResult.year,
                      RegressionResult.period_end)
    removed = 0
    for i in range(0, len(norm), REGRESSION_UPSERT_CHUNK):
        chunk = norm[i:i + REGRESSION_UPSERT_CHUNK]
        res = db.execute(RegressionResult.__table__.delete().where(key_cols.in_(chunk)))
        removed += res.rowcount or 0
    return removed


# ── 8.5 分割補正係数（バリュエーション基準の不一致・#655・ADR-0055）────────────
# `financial_records` の per / pbr / market_cap / div_yield は「遡及調整済み株価 ÷ 提出当時の
# 1株指標」で**分子と分母の基準が食い違う**（用語は CONTEXT.md「バリュエーション基準の不一致」）。
# 補正は `financial_metrics` VIEW が LEFT JOIN でその場で当てる＝生値は壊さない。
#
# **この表の1行は (edinet_code, year) ごとの累積倍率で、その行の年より後に起きた
# イベントの積**（`corporate_actions.cumulative_factors` が唯一の源）。
# 新しい分割が1件起きればその会社の過去全行の値が変わるので、`financial_records` に列として
# 焼き付ける形は採らず毎晩全置換する。**F と2つの遅れが全部 1.0 の行は書かない**（VIEW が
# COALESCE(...,1.0) で埋めるので、歪んでいる行だけを持てば足りる）。
#
# **期末後分割の年の行は F とは別に「基準の遅れ」を持つ**（#753・ADR-0055 決定4-11・
# `corporate_actions.basis_lags`）。その行は1株指標が分割後の基準なのに、期末の発行済株式数（と
# 多くの社で1株配当）が分割前のまま＝F=1.0 でも market_cap が 1/F、div_yield が F 倍に出る。
# 遅れは F に混ぜない（同じ行の per / pbr は正しい）。どの列がどの遅れを使うかの唯一の源は
# `corporate_actions.BASIS_LAG_COLUMN`。
SPLIT_FACTOR_INSERT_CHUNK = 2000


class SplitAdjustmentFactor(Base):
    __tablename__ = "split_adjustment_factors"
    __table_args__ = (
        PrimaryKeyConstraint("edinet_code", "year", name="pk_split_adjustment_factors"),
    )

    edinet_code = Column(String(10), nullable=False)
    year        = Column(Integer, nullable=False)
    # 累積 F。per / pbr / market_cap は ×F、div_yield / nc_ratio は ÷F
    # （向きの唯一の源は corporate_actions.COLUMN_DIRECTION）。
    factor      = Column(Float, nullable=False)
    # 期末後分割の年の行の基準の遅れ（#753）。1.0 なら遅れなし。VIEW は market_cap（→ nc_ratio）と
    # predicted_market_cap へ shares_lag を掛け、div_yield を dps_lag で割る。既定 1.0 は「遅れを
    # 持たなかった時代の行」（列を足す前に書いた行）も今までどおり読めるようにするため。
    shares_lag  = Column(Float, nullable=False, default=1.0)
    dps_lag     = Column(Float, nullable=False, default=1.0)
    n_events    = Column(Integer, nullable=False)   # F に寄与したイベント数（gap_years>=2 の積も1行に畳む）
    kinds       = Column(String(64))                # 寄与イベントの種別（"split" / "composite,split"・昇順。登録表のスピンオフは "spinoff"・#740）
    computed_at = Column(DateTime, default=lambda: datetime.now(timezone.utc),
                         onupdate=lambda: datetime.now(timezone.utc))


def replace_split_adjustment_factors(db, rows) -> int:
    """`split_adjustment_factors` を全置換する。戻り値は書いた行数。

    **upsert ではなく全置換なのは F が減ることもあるから**——訂正報告や提出値の修正で検出
    イベントが消えればその行の F は 1.0 へ戻るべきだが、upsert だけだと古い補正係数が残り
    **静かに二重補正になる**。補正前後どちらの値も妥当な株価指標なのでエラーは出ない
    （#508 と同型の沈黙する壊れ方）。

    `rows` は `{edinet_code, year, factor, shares_lag, dps_lag, n_events, kinds}` の dict 列。
    F と2つの遅れが全部 1.0 の行は呼び出し側で落としてから渡す（この関数は受け取った行をそのまま書く）。
    """
    vals = list(rows)
    now = datetime.now(timezone.utc)
    db.query(SplitAdjustmentFactor).delete(synchronize_session=False)
    for i in range(0, len(vals), SPLIT_FACTOR_INSERT_CHUNK):
        chunk = [dict(v, computed_at=now) for v in vals[i:i + SPLIT_FACTOR_INSERT_CHUNK]]
        db.bulk_insert_mappings(SplitAdjustmentFactor, chunk)
    return len(vals)


# ── 8.6 公式 AdjFactor のイベント（#661・ADR-0055 決定4-5）──────────────────────
# J-Quants の日次バーで `AdjFactor != 1` の日＝公式が持つ企業イベント。分割補正の第2経路で
# **翌年の決算がまだ無い最新年**の倍率を、ここから取る（翌年の株数が取れる年は使わない）。
#
# 書き手は2つで、どちらも J-Quants を叩く経路の側にいる:
#   - 毎晩の J-Quants catchup（`collect_stock_price_history_jquants`）が、受け取った行から残す
#     ＝API 呼び出しを1回も増やさない
#   - 一回きりの取り込み `scripts/backfill_adj_factor_events.py`（契約窓の過去2年ぶん）
# 読み手の台帳（`corporate_actions.build_ledger`）は**この表だけを読み J-Quants を叩かない**。
# 外部サービスが落ちた晩は行が増えないだけで、既に残した値と補正は消えない。
#
# **行が無いことを「分割は無かった」と読まない**（夜の取りこぼし・取り込み前・エンバーゴ中と
# 区別できない）。あれば使い、無ければそのイベントを採らない側へ倒れる。
# 値は API の生値で人手の登録を経ないが、誤った社へ付いた値が単独で補正を作らないよう、
# 検出器は bps と eps の交差検証を通ったペアにだけ、向きと定番比が合うときに使う。
class JQuantsAdjFactorEvent(Base):
    __tablename__ = "jquants_adj_factor_events"
    __table_args__ = (
        PrimaryKeyConstraint("edinet_code", "event_date", name="pk_jquants_adj_factor_events"),
    )

    edinet_code   = Column(String(10), nullable=False)
    event_date    = Column(String(10), nullable=False)   # "YYYY-MM-DD"（J-Quants の `Date`）
    # 過去の株価に掛ける係数（1:2 分割なら 0.5）。分割補正係数 F とは向きが逆（CONTEXT.md）。
    adj_factor    = Column(Float, nullable=False)
    jq_code       = Column(String(6))                    # 5桁コード（普通株＝末尾0だけを残す・#465）
    first_seen_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    last_seen_at  = Column(DateTime, default=lambda: datetime.now(timezone.utc))


def upsert_jquants_adj_factor_events(db, rows) -> int:
    """`jquants_adj_factor_events` を (edinet_code, event_date) で upsert する。戻り値は行数。

    `rows` は `{edinet_code, event_date, adj_factor, jq_code}` の dict 列。**全置換にしない**
    ——書き手はどちらも窓の一部しか見ないので、消すと他の晩・他の社の値が失われる。
    既存行は `adj_factor` / `jq_code` / `last_seen_at` を更新し、`first_seen_at` は残す。
    commit は呼び出し側。
    """
    vals = list(rows)
    if not vals:
        return 0
    dialect = db.bind.dialect.name if db.bind is not None else "postgresql"
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as _insert
    else:
        from sqlalchemy.dialects.postgresql import insert as _insert

    now = datetime.now(timezone.utc)
    stmt = _insert(JQuantsAdjFactorEvent).values(
        [dict(v, first_seen_at=now, last_seen_at=now) for v in vals])
    stmt = stmt.on_conflict_do_update(
        index_elements=["edinet_code", "event_date"],
        set_={"adj_factor": stmt.excluded.adj_factor, "jq_code": stmt.excluded.jq_code,
              "last_seen_at": stmt.excluded.last_seen_at},
    )
    db.execute(stmt)
    return len(vals)


# ── 8.7 公式 AdjFactor の取得記録（#668・ADR-0055 決定4-8）──────────────────────
# 「この社はこの期間の日次バーを**実際に**受け取った」の記録。`jquants_adj_factor_events` は
# 行が無いことを「分割は無かった」と読めない（上の注記）ので、読めるのはこの記録がイベント窓を
# 覆うときだけにする。第1経路の偽陽性（増資を分割と見間違えたもの）を、公式の不在で外すのに使う。
#
# **区間は要求した期間ではなく、返ってきたバーの最初と最後の日付で持つ。** J-Quants が扱わない
# 市場の社はバーが0本で返り（実測 E03474・契約窓内 0 本）、「イベントが無い」と同じ形になる
# ——要求した期間で書くと「確かめた」に化ける（429 で取れなかったときは例外で止まり、書かない）。
# バーの空白が長い箇所で区間を切るのは台帳の純関数（`corporate_actions.bars_spans`）の役目。
#
# 書き手は社単位で取る取り込み CLI（`scripts/backfill_adj_factor_events.py`）だけ。夜間 catchup は
# 1晩に 11 日ぶんしか見ず、止まっていた晩を検出できないので書かない。
# **1社に複数行を持つ**（取得のたびに追記し、読む側が `merge_spans` で重なりを併合する）。1行へ
# 上書きすると、契約窓が進んだあとに回し直したとき古い期間の「確かめた」が消え、外した補正が
# 黙って戻る。
class JQuantsAdjFactorCoverage(Base):
    __tablename__ = "jquants_adj_factor_coverage"
    __table_args__ = (
        PrimaryKeyConstraint("edinet_code", "first_bar_date", "last_bar_date",
                             name="pk_jquants_adj_factor_coverage"),
    )

    edinet_code    = Column(String(10), nullable=False)
    first_bar_date = Column(String(10), nullable=False)   # "YYYY-MM-DD"（受け取った最初のバー）
    last_bar_date  = Column(String(10), nullable=False)   # "YYYY-MM-DD"（受け取った最後のバー）
    n_bars         = Column(Integer, nullable=False)
    jq_code        = Column(String(6))                    # 取得に使った5桁コード
    fetched_at     = Column(DateTime, default=lambda: datetime.now(timezone.utc))


def upsert_jquants_adj_factor_coverage(db, rows) -> int:
    """`jquants_adj_factor_coverage` を (edinet_code, first_bar_date, last_bar_date) で upsert する。

    `rows` は `{edinet_code, first_bar_date, last_bar_date, n_bars, jq_code}` の dict 列。
    同じ区間を取り直したら `n_bars` / `jq_code` / `fetched_at` だけ更新する。**消さない**
    （別の区間の記録は別の取得の証拠）。commit は呼び出し側。戻り値は行数。
    """
    vals = list(rows)
    if not vals:
        return 0
    dialect = db.bind.dialect.name if db.bind is not None else "postgresql"
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as _insert
    else:
        from sqlalchemy.dialects.postgresql import insert as _insert

    now = datetime.now(timezone.utc)
    stmt = _insert(JQuantsAdjFactorCoverage).values([dict(v, fetched_at=now) for v in vals])
    stmt = stmt.on_conflict_do_update(
        index_elements=["edinet_code", "first_bar_date", "last_bar_date"],
        set_={"n_bars": stmt.excluded.n_bars, "jq_code": stmt.excluded.jq_code,
              "fetched_at": stmt.excluded.fetched_at},
    )
    db.execute(stmt)
    return len(vals)


# ── 8.8 TTM 合成の行（最新業績を分析へ入れる・#424 子2・ADR-0051）─────────────
# 「前期の通期 − 前期の半期 + 今期の半期」で作った直近12か月ぶんの行（CONTEXT.md「TTM 行」）。
# 合成の規則と弾く判定は `ttm_composite.py` が唯一の源で、この表は**その出力を置くだけ**である。
#
# **毎晩全置換する**（分割補正係数と同じ理由）——行は材料（半期・通期）と F の両方に依存し、
# 新しい半期が入れば増え、新しい分割が1件起きれば F が変わる。焼き付ければ必ず陳腐化する。
#
# **財務列は `FinancialRecord` の列定義から複製する。** 再分類項目を増やすときに触るのは
# 1箇所（`FinancialRecord`）だけ、という設計制約（CLAUDE.md）をこちらへも通すため、ここに
# 列を書き写さない。列が食い違ったときは `init_db()` が表ごと作り直す（派生データなので
# 消しても翌晩に戻る）。
TTM_INSERT_CHUNK = 1000

# 複製しないメタ列。`period_type` は基準が `basis` 列（VIEW 側）で表されるので持たない
# ——同じ社の同じ年度が 2 つの期種で並ぶ表ではない（一意キーが (edinet_code, year)）。
_TTM_SKIP_COLUMNS = frozenset({
    "id", "edinet_code", "sec_code", "company_name", "industry", "market", "year",
    "period_end", "doc_id", "source", "accounting_standard", "period_type", "filing_date",
    # 行そのものの記録（材料の値ではない）。TTM 側は `computed_at` を自分で持つ。
    "created_at", "updated_at",
})


def ttm_financial_columns() -> tuple[str, ...]:
    """TTM 表が持つ財務列（bs_/pl_/cf_ と val/nonfin）。唯一の源は `FinancialRecord` の列定義。"""
    return tuple(c.name for c in FinancialRecord.__table__.columns
                 if c.name not in _TTM_SKIP_COLUMNS)


def _ttm_table_columns() -> dict:
    """`type()` へ渡す列定義。財務列は型ごと複製し、`info`（XBRL 生タグ）は持たせない
    ——持たせると `build_xbrl_map()` が 2 つの表から同じ生タグを拾って ValueError になる。"""
    cols = {name: Column(FinancialRecord.__table__.columns[name].type)
            for name in ttm_financial_columns()}
    cols.update(
        id=Column(Integer, primary_key=True, autoincrement=True),
        edinet_code=Column(String(10), nullable=False),
        sec_code=Column(String(6)),
        company_name=Column(String(200)),
        industry=Column(String(100)),
        market=Column(String(50)),
        year=Column(Integer, nullable=False),
        # 期末日・提出日は**今期 H1 のもの**（決定6）。学習パネルは期末＋45日で行を使い始めるので、
        # ここを通期の期末にすると TTM が半年遅れて効き始める。
        period_end=Column(Date),
        filing_date=Column(Date),
        doc_id=Column(String(20)),
        source=Column(String(50), default="TTM_COMPOSITE"),
        # 合成に使った材料の期末日（どの行から作ったかを後から辿れるようにする）。
        prev_annual_period_end=Column(Date),
        prev_h1_period_end=Column(Date),
        # 今期 H1 の提出日より後に起きたイベントの積（VIEW が per/pbr/market_cap へ掛ける）。
        split_factor=Column(Float),
        computed_at=Column(DateTime, default=lambda: datetime.now(timezone.utc)),
        __tablename__="ttm_financial_records",
        __table_args__=(
            UniqueConstraint("edinet_code", "year", name="uq_ttm_edinet_year"),
        ),
    )
    return cols


TtmFinancialRecord = type("TtmFinancialRecord", (Base,), _ttm_table_columns())


def replace_ttm_financial_records(db, rows) -> int:
    """`ttm_financial_records` を全置換する。戻り値は書いた行数。commit は呼び出し側。

    **upsert ではなく全置換なのは、行が消えることがあるから**——訂正報告で分割が見つかれば
    その社・年度は「合成しない」へ変わる。upsert だけだと前夜の TTM 行が残り、**判定が
    変わったのに古い合成値が生き続ける**（値としては妥当なのでエラーは出ない）。

    未知のキーは `ValueError`（`upsert_financial` と同じ fail fast）。silent-drop にすると、
    列を増やしたときに「書いたつもりで入っていない」が静かに起きる。
    """
    vals = list(rows)
    cols = {c.name for c in TtmFinancialRecord.__table__.columns}
    now = datetime.now(timezone.utc)
    prepared = []
    for v in vals:
        unknown = set(v) - cols
        if unknown:
            raise ValueError(f"TTM 行に未知のキー: {sorted(unknown)}")
        prepared.append(dict(v, source="TTM_COMPOSITE", computed_at=now))
    db.query(TtmFinancialRecord).delete(synchronize_session=False)
    for i in range(0, len(prepared), TTM_INSERT_CHUNK):
        db.bulk_insert_mappings(TtmFinancialRecord, prepared[i:i + TTM_INSERT_CHUNK])
    return len(prepared)


# ── 8.9 夜間モデルの診断値（#726・ADR-0061）──────────────────────────────────
# 夜間の producer（sector_ols / macro_enet）が**毎晩計算して捨てていた**診断値を、夜ごと・モデルごとに
# 1行ずつ積む。選ばれた正則化の強さ（ridge α・ElasticNet α / l1_ratio）、OOF 成績、業種別の統計。
# 「α が候補の端に張り付いた」「データが変わらないのに値が動いた（#697 型）」を後から確かめるための表で、
# 本番のスコアはこれを読まない。分析画面の保存済みの結果（`/api/plugins/{name}/saved`）が最新1行の要約を
# 表示に読む（#1178・`get_latest_nightly_diagnostic`）。
#
# **追記のみ**（更新も削除もしない）。何を入れるかは `nightly_scores.DIAG_EXTRACTORS` が許可したキー
# だけで決まり、結果の dict を丸ごと入れない（社別の行・社名を入れない＝リポジトリは public）。

class NightlyModelDiagnostic(Base):
    """夜間 producer の診断値（run_id × model で1行・追記のみ）。"""
    __tablename__ = "nightly_model_diagnostics"
    __table_args__ = (
        UniqueConstraint("run_id", "model", name="uq_nightly_model_diagnostics_run_model"),
    )

    id                 = Column(Integer, primary_key=True, autoincrement=True)
    run_id             = Column(String(40), nullable=False)   # 1回の nightly_scores 実行で共通
    model              = Column(String(40), nullable=False)   # プラグイン名
    snapshot_date      = Column(String(10))                    # "YYYY-MM-DD"（断面の代表値・無ければ NULL）
    # 値が動いたとき「コードが変わったから」を切り分けるための印。夜間バッチは作業ツリーを
    # そのまま import するので、未コミットの変更で回った夜は "+dirty" が付く。取れなければ "unknown"。
    code_version       = Column(String(48))
    # 断面の前処理の世代（plugins.utils.PREPROCESS_VERSION）。世代が違う行同士の α や係数は比べられない。
    preprocess_version = Column(String(20))
    diagnostics        = Column(JSON, nullable=False)
    created_at         = Column(DateTime, default=lambda: datetime.now(timezone.utc))


def insert_nightly_model_diagnostic(db, *, run_id: str, model: str,
                                    snapshot_date: str | None, code_version: str | None,
                                    preprocess_version: str | None, diagnostics: dict) -> int:
    """診断値を1行追記して commit する。戻り値は書いた行数（0 か 1）。

    `tuning_dry_run()` の内側では no-op（`replace_macro_enet_scores` と同じ作法・Issue #264）。
    書けたことの証明にはしない——呼び出し側（`nightly_scores`）が直接クエリで確かめる。
    """
    if _tuning_dry_run.get():
        return 0
    db.add(NightlyModelDiagnostic(
        run_id=run_id, model=model, snapshot_date=snapshot_date,
        code_version=code_version, preprocess_version=preprocess_version,
        diagnostics=diagnostics,
    ))
    db.commit()
    return 1


def get_latest_nightly_diagnostic(db, model: str) -> dict | None:
    """model の最新の診断値1行を `{snapshot_date, created_at, diagnostics}` で返す（#1178・書かない）。

    分析画面の保存済みの結果が「このモデルは信用できるか」の要約を出すために読む。無い（夜間が一度も
    書いていない・Render の断面に行が無い）・表が読めないときは None（画面は「まだありません」と出す）。
    同じ時刻の行は id の大きい方。CLI の `scripts/nightly_diag_report.fetch_rows` は全行を古い順に読むので
    使わない（本番のコードから scripts を import しない）。
    """
    try:
        row = (db.query(NightlyModelDiagnostic.snapshot_date, NightlyModelDiagnostic.created_at,
                        NightlyModelDiagnostic.diagnostics)
                 .filter(NightlyModelDiagnostic.model == model)
                 .order_by(NightlyModelDiagnostic.created_at.desc(), NightlyModelDiagnostic.id.desc())
                 .first())
    except Exception:
        return None
    if row is None:
        return None
    return {"snapshot_date": row.snapshot_date, "created_at": row.created_at,
            "diagnostics": row.diagnostics if isinstance(row.diagnostics, dict) else {}}


# ── 8.10 本番予測の月次の写し（#1005・親 #1001）───────────────────────────────
# `*_scores` と `regression_results` は全置換・最新だけで、過去の予測が残らない。「予測が通用しなく
# なった」を直接確かめる唯一の方法は、固定した予測と 52 週後の実現値を突き合わせる本当の OOS なので、
# 月に1回その時点の予測を**写すだけ**で積む（新しい推定はしない＝ADR-0061 決定1）。
# 書くのは `prediction_snapshots.snapshot_month`（夜間バッチの最後・源ごとに当月分が無いときだけ）。
#
# **追記のみ**（更新も削除もしない）。行はローカル正本だけに積む（本番の断面へは書かない）。

class PredictionSnapshot(Base):
    """予測の写し（写した日 × 源 × 社で1行・追記のみ）。"""
    __tablename__ = "prediction_snapshots"
    __table_args__ = (
        PrimaryKeyConstraint("snapshot_date", "source", "edinet_code", name="pk_prediction_snapshots"),
    )

    snapshot_date      = Column(String(10), nullable=False)   # 写した日（JST・"YYYY-MM-DD"）
    source             = Column(String(40), nullable=False)   # `prediction_snapshots.SOURCES`（プラグイン名ほか）
    edinet_code        = Column(String(10), nullable=False)
    mu                 = Column(Float)     # 52週先の予測（`*_scores.mu`＝各モデルの mu_raw）。gap の行は NULL、S2（source=sell_quantile）の行は q20（下側 20% 点・#1208）、単純な基準線（source=simple_baseline）の行は順位の平均（0〜1・#1430）
    r1_prime           = Column(Float)     # 予測の幅。M-6・M-2 は OOF 残差のコンフォーマル区間半幅、M-1 は macro_beta の事後 SE（別の量なので比べない）。ほかの源は NULL
    gap_ratio          = Column(Float)     # 乖離率 %（sector_ols の行だけ）
    # 予測が使ったデータの時点。μ̂ は源の代表 as-of（`get_producer_asof`）、gap はその行の決算期末。
    # 月次で回るモデルは写した日より古い。答え合わせ（#1157）の 52 週の起点は写した日にそろえ、こちらは参考。
    data_asof          = Column(String(10))
    code_version       = Column(String(48))   # 写した夜の作業ツリー（`nightly_scores._code_version`）
    preprocess_version = Column(String(20))   # plugins.utils.PREPROCESS_VERSION
    created_at         = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class JpxListingSnapshot(Base):
    """上場銘柄一覧（data_j）の月次断面（源 × 時点 × 証券コードで1行・#1004）。

    JPX は過去版を配らないので、夜間 Phase 5 が業種用に取った data_j から毎月の断面を積む。
    可視判定は `first_seen_at`（観測時刻）で行う——`as_of_date` で判定すると公表遅れの分だけ先読みになる。
    """
    __tablename__ = "jpx_listing_snapshots"
    __table_args__ = (
        PrimaryKeyConstraint("source", "as_of_date", "sec_code", name="pk_jpx_listing_snapshots"),
    )

    source         = Column(String(20), nullable=False)    # "data_j"
    as_of_date     = Column(Date, nullable=False)          # data_j の「日付」（月末時点）
    sec_code       = Column(String(6), nullable=False)
    edinet_code    = Column(String(10))                    # 書き込み時点の企業表で解決（ETF 等は NULL）
    market_segment = Column(String(100))                   # 市場・商品区分（生値）
    industry33     = Column(String(100))                   # 33業種区分（生値）
    size_code      = Column(String(10))                    # 規模コード（生値）
    size_class     = Column(String(40))                    # 規模区分（生値）
    file_sha256    = Column(String(64))
    first_seen_at  = Column(DateTime, nullable=False)
    last_seen_at   = Column(DateTime, nullable=False)


def jpx_listing_snapshot_at(db, known_at: datetime, source: str = "data_j") -> tuple:
    """`known_at` の時点で**観測済み**だった最新の断面 `(時点, {sec_code: 行})` を返す（#1004）。

    可視判定は `first_seen_at`（こちらが初めて取得した時刻）。`as_of_date` で選ぶと、月末時点の版が
    翌月の初めに出るまでの数日ぶん先読みになる。観測済みの断面が無ければ `(None, {})`。
    `known_at` は UTC の aware / naive どちらでもよい（naive は UTC として扱う）。
    """
    if known_at.tzinfo is not None:
        known_at = known_at.astimezone(timezone.utc).replace(tzinfo=None)
    as_of = (db.query(func.max(JpxListingSnapshot.as_of_date))
             .filter(JpxListingSnapshot.source == source,
                     JpxListingSnapshot.first_seen_at <= known_at)
             .scalar())
    if as_of is None:
        return None, {}
    S = JpxListingSnapshot
    rows = (db.query(S.sec_code, S.edinet_code, S.market_segment, S.industry33, S.size_code,
                     S.size_class, S.first_seen_at)
            .filter(S.source == source, S.as_of_date == as_of)
            .all())
    return as_of, {r.sec_code: r for r in rows}


def insert_prediction_snapshots(db, rows: list) -> int:
    """写しをまとめて追記して commit する。戻り値は渡した行数。

    `tuning_dry_run()` の内側では no-op（`insert_nightly_model_diagnostic` と同じ作法）。
    書けたことの証明にはしない——呼び出し側が直接数えて確かめる。
    """
    if _tuning_dry_run.get() or not rows:
        return 0
    db.bulk_insert_mappings(PredictionSnapshot, rows)
    db.commit()
    return len(rows)


# ── 8.11 売買の記録（#1222）──────────────────────────────────────────────────
# 実際に買った・売った銘柄の記録（入力は任意）。運用の成功指標（docs/VISION.md）は、この表ではなく仮想運用
# （`virtual_portfolio.py`・ADR-0085）で測る。
# 保有・損益・期間リターンは `portfolio_ledger.py` がここから導出する（保有の表を別に持たない）。
#
# **追記のみ**（更新も削除もしない）。誤入力は `side="void"` の行を足して取り消す。行はローカル正本だけに
# 積む（書く口は収集ルーターの下＝閲覧専用の環境では 403）。**リポジトリは public なので、実際の売買を
# コード・テスト・文書へ書き写さない**（テストは作り物の値で書く）。

class TradeLedgerEntry(Base):
    """売買の記録（1 行＝買い・売り・分割・取消のどれか・追記のみ）。"""
    __tablename__ = "trade_ledger"
    __table_args__ = (
        Index("ix_trade_ledger_sec_code_date", "sec_code", "trade_date"),
    )

    id          = Column(Integer, primary_key=True, autoincrement=True)
    sec_code    = Column(String(6), nullable=False)    # 証券コード（4 桁・英字入りも可）
    side        = Column(String(8), nullable=False)    # portfolio_ledger.SIDES（buy / sell / split / void）
    trade_date  = Column(String(10), nullable=False)   # 約定日・分割の効力日（"YYYY-MM-DD"）
    price       = Column(Float)      # 約定単価（当時の生の値。buy / sell だけ）
    quantity    = Column(Float)      # 株数（当時の生の値。buy / sell だけ）
    split_ratio = Column(Float)      # 1 株が何株になったか（split だけ。1 対 2 の分割なら 2.0、2 対 1 の併合なら 0.5）
    fee         = Column(Float)      # 手数料（円・buy / sell だけ・無ければ 0）
    voids_id    = Column(Integer)    # 取り消す行の id（void だけ）
    memo        = Column(String(200))
    created_at  = Column(DateTime, default=lambda: datetime.now(timezone.utc))


def insert_trade_ledger_entry(db, entry: dict) -> int:
    """売買の記録を 1 行追記して commit する。戻り値は書いた行の id。

    `entry` は `portfolio_ledger.prepare_entry` を通した dict（ここでは検証しない）。
    """
    row = TradeLedgerEntry(**entry)
    db.add(row)
    db.commit()
    return row.id


# ── 9. 読み取りモデル: financial_metrics VIEW ──────────────────────────────
# financial_records（ソース列）から軽い派生（比率・Zスコア・成長率）を「都度SQL算出」し、
# regression_results を LEFT JOIN して予測値も合成する読み取り専用 VIEW。
# 派生値はDBに保存しない（関数型）。計算は Supabase 側で走るため Render の CPU を使わない。
# 式は collector_financials.calc_derived と、廃止した旧 _calc_zscore_for_year / calc_growth_rates に一致させてある
# （truthy フォールバック・標本SD・sd=0→1.0・n>=2・丸め桁）。

ViewBase = declarative_base()   # create_all に VIEW を CREATE TABLE させないため別メタデータ


class FinancialMetric(ViewBase):
    """financial_metrics VIEW の読み取り専用 ORM マッピング。属性名は FinancialRecord と一致。"""
    __tablename__ = "financial_metrics"

    id           = Column(Integer, primary_key=True)
    edinet_code  = Column(String(10))
    sec_code     = Column(String(6))
    company_name = Column(String(200))
    industry     = Column(String(100))
    market       = Column(String(50))
    year         = Column(Integer)
    period_end   = Column(Date, nullable=True)
    doc_id       = Column(String(20))
    source       = Column(String(50))
    accounting_standard = Column(String(20))
    # companies を LEFT JOIN して合成（Issue #315）。既存行との後方互換のため NOT NULL 制約は付けない。
    is_active     = Column(Boolean)
    delisted_date = Column(Date, nullable=True)
    # ソース（financial_records からそのまま）
    bs_total_assets = Column(Float); bs_current_assets = Column(Float)
    bs_receivables = Column(Float); bs_inventory = Column(Float)
    bs_noncurrent_assets = Column(Float); bs_buildings = Column(Float)
    bs_machinery = Column(Float); bs_ppe_total = Column(Float)
    bs_intangible_assets = Column(Float); bs_investments_other_assets = Column(Float)
    bs_cash = Column(Float); bs_investment_securities = Column(Float)
    bs_total_liabilities = Column(Float); bs_current_liabilities = Column(Float)
    bs_payables = Column(Float); bs_noncurrent_liabilities = Column(Float)
    bs_short_term_debt = Column(Float); bs_long_term_debt = Column(Float)
    bs_bonds_payable = Column(Float); bs_current_portion_long_term_debt = Column(Float)
    bs_commercial_paper = Column(Float); bs_current_portion_bonds_payable = Column(Float)
    bs_total_equity = Column(Float)
    bs_equity_parent = Column(Float); bs_paid_in_capital = Column(Float)
    bs_retained_earnings = Column(Float); bs_bps = Column(Float)
    pl_revenue = Column(Float); pl_cost_of_sales = Column(Float)
    pl_gross_profit = Column(Float); pl_sga = Column(Float)
    pl_operating_profit = Column(Float); pl_nonoperating_income = Column(Float)
    pl_ordinary_profit = Column(Float); pl_pretax_profit = Column(Float)
    pl_net_income = Column(Float); pl_net_income_attr = Column(Float)
    pl_eps = Column(Float); pl_ebitda = Column(Float)
    pl_rd_expenses = Column(Float); pl_depreciation = Column(Float)
    pl_extraordinary_income = Column(Float); pl_extraordinary_loss = Column(Float)
    cf_operating_cf = Column(Float); cf_investing_cf = Column(Float)
    cf_financing_cf = Column(Float); cf_free_cf = Column(Float)
    cf_net_change_cash = Column(Float); cf_capex = Column(Float)
    stock_price = Column(Float); market_cap = Column(Float)
    per = Column(Float); pbr = Column(Float); div_yield = Column(Float); dps = Column(Float)
    employees = Column(Float); issued_shares = Column(Float)
    # 適用された分割補正係数（#655・ADR-0055）。1.0 なら無補正。per/pbr/market_cap は
    # 既に ×F、div_yield/nc_ratio は ÷F された値が上の列に入っている＝**この列は
    # 「補正が効いたか」を見るためのもので、消費側が重ねて掛けてはいけない**。
    split_factor = Column(Float)
    # 期末後分割の年の行の基準の遅れ（#753・ADR-0055 決定4-11）。1.0 なら遅れなし。market_cap /
    # nc_ratio / predicted_market_cap には split_shares_lag が、div_yield には split_dps_lag が
    # **既に反映済み**（split_factor と同じく、消費側が重ねて掛けてはいけない）。
    split_shares_lag = Column(Float)
    split_dps_lag = Column(Float)
    # 益利回り E/P = (pl_eps ÷ stock_price) ÷ F（#950）。per と同じ F で、赤字の行にも値が入る
    earnings_yield = Column(Float)
    # 軽い派生（VIEW が都度算出）
    op_margin = Column(Float); net_margin = Column(Float)
    roe = Column(Float); roa = Column(Float)
    equity_ratio = Column(Float); de_ratio = Column(Float); cf_ratio = Column(Float)
    interest_bearing_debt = Column(Float)   # D/E の分子（構成要素は INTEREST_BEARING_DEBT_COLUMNS・#926）
    rd_intensity = Column(Float); da_intensity = Column(Float)
    asset_turnover = Column(Float)
    net_cash = Column(Float); nc_ratio = Column(Float)
    z_revenue = Column(Float); z_op_margin = Column(Float); z_roe = Column(Float)
    z_equity_ratio = Column(Float); z_cf_ratio = Column(Float); z_eps = Column(Float)
    z_de_ratio = Column(Float); z_nc_ratio = Column(Float)
    rev_growth = Column(Float); op_growth = Column(Float); eps_growth = Column(Float)
    # 回帰出力（regression_results を LEFT JOIN）
    # 質・トレンド・業種内相対の追加因子（#373・追加収集ゼロ）
    accruals = Column(Float); delta_roe = Column(Float); delta_op_margin = Column(Float)
    z_roe_sec = Column(Float); z_op_margin_sec = Column(Float)
    predicted_market_cap = Column(Float); gap_ratio = Column(Float)


class FinancialMetricInterim(ViewBase):
    """financial_metrics_interim VIEW（非通期=半期H1等）の読み取り専用 ORM（Issue #219② フェーズC）。

    通期用 FinancialMetric と対をなす。#323 イベント駆動モデルへ H1 実績ファンダを供給する。
    通期版との差分: period_type/filing_date を持つ／Zスコア・回帰予測（predicted/gap）は持たない
    （#323 は独自正規化・年次OLS予測は H1 に非該当）／成長率は同一 period_type の前年同期比。"""
    __tablename__ = "financial_metrics_interim"

    id           = Column(Integer, primary_key=True)
    edinet_code  = Column(String(10))
    sec_code     = Column(String(6))
    company_name = Column(String(200))
    industry     = Column(String(100))
    market       = Column(String(50))
    year         = Column(Integer)
    period_end   = Column(Date, nullable=True)
    period_type  = Column(String(10))       # 'H1' 等（非通期）
    filing_date  = Column(Date, nullable=True)  # 提出日（point-in-time 基準）
    doc_id       = Column(String(20))
    source       = Column(String(50))
    accounting_standard = Column(String(20))
    is_active     = Column(Boolean)
    delisted_date = Column(Date, nullable=True)
    # ソース（financial_records からそのまま）
    bs_total_assets = Column(Float); bs_current_assets = Column(Float)
    bs_receivables = Column(Float); bs_inventory = Column(Float)
    bs_noncurrent_assets = Column(Float); bs_buildings = Column(Float)
    bs_machinery = Column(Float); bs_ppe_total = Column(Float)
    bs_intangible_assets = Column(Float); bs_investments_other_assets = Column(Float)
    bs_cash = Column(Float); bs_investment_securities = Column(Float)
    bs_total_liabilities = Column(Float); bs_current_liabilities = Column(Float)
    bs_payables = Column(Float); bs_noncurrent_liabilities = Column(Float)
    bs_short_term_debt = Column(Float); bs_long_term_debt = Column(Float)
    bs_bonds_payable = Column(Float); bs_current_portion_long_term_debt = Column(Float)
    bs_commercial_paper = Column(Float); bs_current_portion_bonds_payable = Column(Float)
    bs_total_equity = Column(Float)
    bs_equity_parent = Column(Float); bs_paid_in_capital = Column(Float)
    bs_retained_earnings = Column(Float); bs_bps = Column(Float)
    pl_revenue = Column(Float); pl_cost_of_sales = Column(Float)
    pl_gross_profit = Column(Float); pl_sga = Column(Float)
    pl_operating_profit = Column(Float); pl_nonoperating_income = Column(Float)
    pl_ordinary_profit = Column(Float); pl_pretax_profit = Column(Float)
    pl_net_income = Column(Float); pl_net_income_attr = Column(Float)
    pl_eps = Column(Float); pl_ebitda = Column(Float)
    pl_rd_expenses = Column(Float); pl_depreciation = Column(Float)
    pl_extraordinary_income = Column(Float); pl_extraordinary_loss = Column(Float)
    cf_operating_cf = Column(Float); cf_investing_cf = Column(Float)
    cf_financing_cf = Column(Float); cf_free_cf = Column(Float)
    cf_net_change_cash = Column(Float); cf_capex = Column(Float)
    stock_price = Column(Float); market_cap = Column(Float)
    per = Column(Float); pbr = Column(Float); div_yield = Column(Float); dps = Column(Float)
    employees = Column(Float); issued_shares = Column(Float)
    # 軽い派生（VIEW が都度算出・通期版と同一式）。市場依存（nc_ratio 等）は H1 で NULL になりうる。
    op_margin = Column(Float); net_margin = Column(Float)
    roe = Column(Float); roa = Column(Float)
    equity_ratio = Column(Float); de_ratio = Column(Float); cf_ratio = Column(Float)
    interest_bearing_debt = Column(Float)   # D/E の分子（構成要素は INTEREST_BEARING_DEBT_COLUMNS・#926）
    rd_intensity = Column(Float); da_intensity = Column(Float)
    asset_turnover = Column(Float)
    net_cash = Column(Float); nc_ratio = Column(Float)
    # 前年同期比（同一 period_type 内の YoY・H1 vs 前年 H1）
    rev_growth = Column(Float); op_growth = Column(Float); eps_growth = Column(Float)


# financial_metrics_with_ttm VIEW（通期 ＋ TTM 行・#424 子2・ADR-0051）の読み取り専用 ORM。
#
# **列は `FinancialMetric` から複製する**（`basis` と `filing_date` だけ足す）。VIEW の SQL も
# `financial_metrics_view.sql` と同じ式を使っているので、片方にだけ列を足すと静かに食い違う
# ——`tests/test_financial_metrics_with_ttm.py` が両者を照合して落とす。
FinancialMetricWithTTM = type("FinancialMetricWithTTM", (ViewBase,), dict(
    {c.name: Column(c.type, primary_key=c.primary_key)
     for c in FinancialMetric.__table__.columns},
    __tablename__="financial_metrics_with_ttm",
    __doc__=("financial_metrics_with_ttm VIEW（通期＋TTM 行）の読み取り専用 ORM。"
             "学習パネルが `plugins/macro_snapshots.use_fin_rows(\"with_ttm\")` の内側でだけ読む。"),
    # 行の基準（CONTEXT.md「行の基準」）: 'annual'（通期の決算）/ 'ttm'（直近12か月の合成）。
    basis=Column(String(10)),
    # TTM 行のもとになった H1 の提出日。通期の行では NULL（`financial_records` が持たない）。
    filing_date=Column(Date),
))


# financial_metrics VIEW DDL（sql/financial_metrics_view.sql から読み込み）
FINANCIAL_METRICS_VIEW_SQL = (Path(__file__).parent / "sql" / "financial_metrics_view.sql").read_text(encoding="utf-8")
# financial_metrics_interim VIEW DDL（Issue #219② フェーズC）
FINANCIAL_METRICS_INTERIM_VIEW_SQL = (Path(__file__).parent / "sql" / "financial_metrics_interim_view.sql").read_text(encoding="utf-8")
# financial_metrics_with_ttm VIEW DDL（#424 子2・ADR-0051）
FINANCIAL_METRICS_WITH_TTM_VIEW_SQL = (Path(__file__).parent / "sql" / "financial_metrics_with_ttm_view.sql").read_text(encoding="utf-8")

# D/E の比較から外すかを**測る候補**の業種（#927・本番は外していない）。借入が事業の資金そのもの（証券の
# 信用取引・リース・信販）で D/E が大きく出る。計測の道具（`scripts/momentum_gate --de-exclude`・#940、
# factor premia の計測・#941）だけが読む。外すと決めたら下の DE_RATIO_EXCLUDED_INDUSTRIES へ移す。
DE_RATIO_EXCLUSION_CANDIDATES: tuple[str, ...] = ("証券、商品先物取引業", "その他金融業")

# D/E を作らない業種（JPX 33業種名・#925・ADR-0067）。銀行は借入を「借用金」で載せ、保険も借入金の区分を
# 持たないので、借入金の列が空欄になり「負債合計があれば借入金の空欄は 0」（#915）で D/E = 0（無借金）に見える。
# **SQL は Python を読めないので、VIEW 3本の `de_ratio` にも同じ名前を書いてある**（一致は
# `tests/test_financial_metrics_with_ttm.py` が照合）。JPX が業種名を変えると黙って効かなくなる。
DE_RATIO_EXCLUDED_INDUSTRIES: tuple[str, ...] = ("銀行業", "保険業")

# 有利子負債（D/E の分子）の構成要素（#926・ADR-0067 決定1）。借入金と社債。**リース債務は入れない**
# （新リース基準の適用前は日本基準と IFRS で扱いが違う）。流動と非流動に分けて持つのは、企業詳細の
# BS グラフが短期・長期の2段で描くため（`serializers.record_to_dict`）。合計は VIEW 3本の
# `interest_bearing_debt` が作り、`calc_derived` も同じ列を読む。**SQL は Python を読めないので VIEW にも
# 同じ列を書き並べてある**（一致は `tests/test_financial_metrics_with_ttm.py` が照合）。
INTEREST_BEARING_DEBT_CURRENT: tuple[str, ...] = (
    "bs_short_term_debt", "bs_current_portion_long_term_debt", "bs_commercial_paper",
    "bs_current_portion_bonds_payable",
)
INTEREST_BEARING_DEBT_NONCURRENT: tuple[str, ...] = ("bs_long_term_debt", "bs_bonds_payable")
INTEREST_BEARING_DEBT_COLUMNS: tuple[str, ...] = (
    INTEREST_BEARING_DEBT_CURRENT + INTEREST_BEARING_DEBT_NONCURRENT)


# ── 10. DB初期化 ───────────────────────────────────────────────────────────

# 新規ソース列（冪等 ADD）。計算列は含めない（VIEW が担う）。
_NEW_COLS = [
    "pl_cost_of_sales", "pl_sga", "pl_nonoperating_income",
    "bs_receivables", "bs_inventory",
    "bs_buildings", "bs_machinery", "bs_intangible_assets",
    "bs_payables", "bs_bonds_payable",
    "bs_paid_in_capital", "bs_retained_earnings",
    "bs_investment_securities",
    "bs_ppe_total", "bs_investments_other_assets",
    "bs_current_portion_long_term_debt", "bs_commercial_paper", "bs_current_portion_bonds_payable",
    "pl_rd_expenses", "pl_depreciation",
    "pl_extraordinary_income", "pl_extraordinary_loss",
    "employees", "issued_shares",
]

# 旧計算列（冪等 DROP）。派生指標は financial_metrics VIEW・OLS予測値は regression_results に移行済み。
_LEGACY_COMPUTED_COLS = [
    "op_margin", "net_margin", "roe", "roa", "equity_ratio", "de_ratio",
    "cf_ratio", "net_cash", "nc_ratio",
    "z_revenue", "z_op_margin", "z_roe", "z_equity_ratio", "z_cf_ratio",
    "z_eps", "z_de_ratio", "z_nc_ratio",
    "rev_growth", "op_growth", "eps_growth",
    "predicted_market_cap", "gap_ratio",
]

# デバッグ用に保存していた列（冪等 DROP・容量削減・Issue #219 ①）。読取箇所ゼロ・
# parse済み値のみで生タグを保持せず reparse 用途にも使えなかった（GOTCHAS.md参照）。
# financial_records 約73MBの主因＝Supabase 500MB制約下の第2の容量レバー。
_DEBUG_ONLY_COLS = [
    "raw_xbrl_json",
]


def _drop_stale_derived_tables(bind=None) -> None:
    """列が ORM と食い違った**派生表**を、依存する VIEW ごと落とす（直後の create_all が作り直す）。

    対象は `ttm_financial_records` だけである。ここだけ「作り直してよい」のは、中身が毎晩の
    全置換で復元される派生データだからで、収集した生データの表には決して広げない。

    **なぜ要るか**: 財務列は `FinancialRecord` から複製している（設計制約「再分類項目の追加は
    1箇所」）。列が1つ増えると ORM の形だけが変わり、`create_all` は既存の表に列を足さないので
    **その晩の挿入が落ちる**か、`financial_metrics_with_ttm` の作成が「列が無い」で失敗する。
    指紋ゲート（ADR-0048）が拾うのは同じ理由——ORM の列は指紋に入っているので、列を足した
    次の `init_db()` でここが走る。
    """
    from sqlalchemy import inspect as _sa_inspect
    eng = bind if bind is not None else engine
    table = TtmFinancialRecord.__tablename__
    try:
        insp = _sa_inspect(eng)
        if not insp.has_table(table):
            return
        actual = {c["name"] for c in insp.get_columns(table)}
        expected = {c.name for c in TtmFinancialRecord.__table__.columns}
        if actual == expected:
            return
        with eng.connect() as conn, db_timeouts(conn, lock=DDL_LOCK_TIMEOUT):
            conn.execute(text("DROP VIEW IF EXISTS financial_metrics_with_ttm"))
            conn.execute(text(f"DROP TABLE IF EXISTS {table}"))
            conn.commit()
        log.warning("%s の列が ORM と食い違うので作り直す（差分: %s）。中身は次の夜間で戻る",
                    table, sorted(actual ^ expected))
    except Exception as e:
        # ここで落とすと空の DB からの立ち上げまで巻き込む。作り直せなければ、この後の
        # create_all / VIEW 作成が本来の失敗を出す。
        log.warning("%s の作り直し判定に失敗（続行）: %r", table, e)


def _ensure_tables(bind=None) -> None:
    """Phase 1: テーブル作成・インデックス・カラムマイグレーション（すべて冪等）

    `bind` は移行に使う engine（既定は常用の `engine`・#1100）。
    """
    eng = bind if bind is not None else engine
    _drop_stale_derived_tables(eng)  # create_all より前（落とした表をここで作り直させる）
    Base.metadata.create_all(bind=eng)
    # `db_timeouts` を同じ with 文へ並べる＝**本体を再インデントせずに**ロック上限を掛ける
    # （`with A() as a, B(a):` は後段が前段の名前を参照できる）。ACCESS EXCLUSIVE を待ち続けて
    # ハングするのを防ぐ（#597・ADR-0048）。
    with eng.connect() as conn, db_timeouts(conn, lock=DDL_LOCK_TIMEOUT):
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_companies_name_gin "
            "ON companies USING gin(to_tsvector('simple', name))"
        ))
        conn.execute(text(
            "ALTER TABLE companies ADD COLUMN IF NOT EXISTS issued_shares DOUBLE PRECISION"
        ))
        conn.execute(text(
            "ALTER TABLE companies ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE"
        ))
        conn.execute(text(
            "ALTER TABLE companies ADD COLUMN IF NOT EXISTS delisted_date DATE"
        ))
        # 地方取引所の単独上場を Yahoo から取るためのサフィックス（#555・非破壊・冪等）。
        # 既存全行は NULL のまま＝".T"（従来どおり）＝この列を足しただけでは挙動が変わらない。
        conn.execute(text(
            "ALTER TABLE companies ADD COLUMN IF NOT EXISTS yahoo_suffix VARCHAR(4)"
        ))
        # プローブの棄却理由（#560・非破壊・冪等）。既存全行は NULL＝未プローブ扱いで、
        # 足しただけでは毎晩のバックオフも月次の対象も変わらない
        # （`resolve_price_suffix --apply` が1度走って初めて値が入る）。
        conn.execute(text(
            "ALTER TABLE companies ADD COLUMN IF NOT EXISTS yahoo_probe_bucket VARCHAR(16)"
        ))
        for col in _NEW_COLS:
            conn.execute(text(
                f"ALTER TABLE financial_records ADD COLUMN IF NOT EXISTS {col} DOUBLE PRECISION"
            ))
        # 開示粒度列（Issue #219② フェーズA・加算的マイグレーション＝非破壊）。
        # NOT NULL DEFAULT 'annual' で既存全行を通期にバックフィル（原子的）。filing_date は
        # 通期の既存行では未捕捉のため nullable（フェーズB の半期収集で提出日を投入）。
        conn.execute(text(
            "ALTER TABLE financial_records ADD COLUMN IF NOT EXISTS "
            "period_type VARCHAR(10) NOT NULL DEFAULT 'annual'"
        ))
        conn.execute(text(
            "ALTER TABLE financial_records ADD COLUMN IF NOT EXISTS filing_date DATE"
        ))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_period_type ON financial_records (period_type)"
        ))
        # UNIQUE 制約に period_type を追加して改称（Issue #219② フェーズB・冪等）。
        # 新制約が既に在れば何もしない。無ければ旧3列制約を落として4列制約を張る。
        # 列追加（範囲拡大）のみで既存行の一意性は保たれるため ADD は失敗しない。
        conn.execute(text("""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM information_schema.table_constraints
                    WHERE constraint_name = 'uq_edinet_year_period_pt'
                      AND table_name = 'financial_records'
                ) THEN
                    ALTER TABLE financial_records
                        DROP CONSTRAINT IF EXISTS uq_edinet_year_period;
                    ALTER TABLE financial_records
                        ADD CONSTRAINT uq_edinet_year_period_pt
                        UNIQUE (edinet_code, year, period_end, period_type);
                END IF;
            END $$
        """))
        for col in _LEGACY_COMPUTED_COLS + _DEBUG_ONLY_COLS:
            conn.execute(text(
                f"ALTER TABLE financial_records DROP COLUMN IF EXISTS {col}"
            ))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_xbrl_raw_edinet_period "
            "ON xbrl_raw_documents (edinet_code, period_end)"
        ))
        # M-2 確実性軸 r1_prime（コンフォーマル区間半幅）の加算的マイグレーション
        # （Issue #365・非破壊・冪等）。既存 macro_gbdt_scores 行は NULL のまま。
        # 次回 M-2 実行の replace_macro_gbdt_scores が値を投入する。
        conn.execute(text(
            "ALTER TABLE macro_gbdt_scores ADD COLUMN IF NOT EXISTS r1_prime DOUBLE PRECISION"
        ))
        # producer as-of の代表値是正（Issue #417・非破壊・冪等）。既存行は NULL のまま
        # ＝「as-of 不明」として UI 側で警告表示になり、次回モデル実行で値が入る。
        for _tbl in ("macro_gbdt_scores", "macro_dlm_scores",
                     "macro_ensemble_scores", "macro_enet_scores"):
            conn.execute(text(
                f"ALTER TABLE {_tbl} ADD COLUMN IF NOT EXISTS snapshot_date_min VARCHAR(10)"
            ))
            conn.execute(text(
                f"ALTER TABLE {_tbl} ADD COLUMN IF NOT EXISTS n_stale INTEGER"
            ))
        # macro_beta の収束ゲート結果（#609・非破壊・冪等）。既存行は NULL のまま
        # ＝「status が無かった時代の run」で `get_macro_beta` は live として扱う（現状維持）。
        # 以降の run は live / quarantined を必ず入れる。
        conn.execute(text(
            "ALTER TABLE macro_beta_meta ADD COLUMN IF NOT EXISTS status VARCHAR(16)"
        ))
        # ファクタープレミアムの前処理世代（#517・非破壊・冪等）。既存行は NULL のまま
        # ＝「#509 以前の生スケール」を意味し、`recommend.get_dynamic_preset` が採用せず
        # バランス型へフォールバックする。次回 factor_premia 実行で新世代の行が入る。
        conn.execute(text(
            "ALTER TABLE recommend_factor_premia "
            "ADD COLUMN IF NOT EXISTS preprocess_version VARCHAR(20)"
        ))
        # 決算短信サマリーの株式数（#462・非破壊・冪等）。v2 の `/equities/master` が株式数を
        # 持たないため、issued_shares の J-Quants 経路をここへ移した。既存行は NULL のまま
        # ＝次回の開示収集で埋まる。`nxf_div_ann` は翌期の配当予想（#1549・同じく非破壊・冪等）。
        for _col in ("sh_out_fy", "tr_sh_fy", "nxf_div_ann"):
            conn.execute(text(
                f"ALTER TABLE statement_disclosure ADD COLUMN IF NOT EXISTS {_col} DOUBLE PRECISION"
            ))
        # 探索スコアの比較可能性の根拠（#590・ADR-0047・非破壊・冪等）。既存行は NULL のまま
        # ＝「fold 数が記録されていない世代」を意味する。次回の探索実行で埋まる。
        for _col, _type in (("prev_objective_value", "DOUBLE PRECISION"),
                            ("champion_objective_value", "DOUBLE PRECISION"),
                            ("n_periods", "INTEGER"),
                            ("n_oof_samples", "INTEGER"),
                            # 探索を畳んだかの判別（#638・ADR-0054）。既存行は NULL＝
                            # 「完走前提だった世代」で、次回の探索実行で埋まる。
                            ("n_combos_planned", "INTEGER")):
            conn.execute(text(
                f"ALTER TABLE plugin_tuned_params ADD COLUMN IF NOT EXISTS {_col} {_type}"
            ))
        # 期末後分割の年の行の基準の遅れ（#753・ADR-0055 決定4-11・非破壊・冪等）。既存行は 1.0
        # ＝遅れを持たなかった時代の補正そのもので、次の夜間の係数表の洗い替えで遅れが入る。
        # **financial_metrics の2本の VIEW がこの列を読むので、VIEW の作り直し（_ensure_view）より先に
        # 足す**（init_db は _ensure_tables → _ensure_view の順）。
        for _col in ("shares_lag", "dps_lag"):
            conn.execute(text(
                f"ALTER TABLE split_adjustment_factors ADD COLUMN IF NOT EXISTS {_col} "
                "DOUBLE PRECISION NOT NULL DEFAULT 1.0"
            ))
        # period_end を VARCHAR(20) → DATE 型に変換するマイグレーション（冪等）
        # SKIP_PERIOD_END_MIGRATION=1 で skip できるフェールセーフ付き
        if not os.environ.get("SKIP_PERIOD_END_MIGRATION"):
            try:
                # financial_metrics VIEW が financial_records.period_end に依存するため、
                # ALTER 前に VIEW を DROP する（直後に init_db→_ensure_view が再作成）。
                # VIEW を落とさないと "cannot alter type of a column used by a view" で
                # 失敗し、period_end が varchar のまま残る（→ date 比較クエリが全滅）。
                # 移行が必要なとき（financial_records.period_end が varchar）だけ落とし、
                # 既に DATE の DB（本番）は何もしない（冪等・VIEW churn なし）。
                needs_migration = conn.execute(text("""
                    SELECT EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name='financial_records' AND column_name='period_end'
                        AND data_type='character varying'
                    )
                """)).scalar()
                if needs_migration:
                    conn.execute(text("DROP VIEW IF EXISTS financial_metrics"))
                    for tbl in ("financial_records", "xbrl_raw_documents", "regression_results"):
                        conn.execute(text(f"""
                            DO $$
                            BEGIN
                                IF EXISTS (
                                    SELECT 1 FROM information_schema.columns
                                    WHERE table_name='{tbl}' AND column_name='period_end'
                                    AND data_type='character varying'
                                ) THEN
                                    ALTER TABLE {tbl}
                                    ALTER COLUMN period_end TYPE DATE
                                    USING NULLIF(NULLIF(period_end,''), 'NULL')::DATE;
                                END IF;
                            END $$
                        """))
            except Exception as _e:
                log.warning(
                    f"period_end DATE 型マイグレーション失敗"
                    f"（SKIP_PERIOD_END_MIGRATION=1 で回避可能）: {_e}"
                )
        conn.commit()


def _ensure_one_view(view_name: str, view_sql: str, bind=None) -> None:
    """VIEW を DROP して作り直す（**呼ばれたら必ず再作成する**）。

    「定義が変わったときだけ再作成する」責務は `init_db()` の指紋ゲート（ADR-0048）が持つ。
    ここに同じ判断を置かない——かつて `pg_get_viewdef()` と手書きの `view_sql` を正規化して
    比較していたが、前者は **Postgres が再構成して返す文字列**で後者と一致することはなく、
    docstring は「毎起動 DROP を避ける」と言いながら**実際には毎回 DROP していた**
    （2026-09-02 実測・#597）。判断が2箇所にあると、効いていない方が生き残る。

    列の追加・並び替えは CREATE OR REPLACE が「末尾追加のみ可」で失敗するため DROP→再作成する
    （両 VIEW とも依存オブジェクトは無く安全）。DROP は ACCESS EXCLUSIVE を取るので
    `db_timeouts(lock=...)` で囲む＝バッチと重なったとき**無言で待ち続けずに失敗する**。
    """
    eng = bind if bind is not None else engine
    with eng.connect() as conn:
        with db_timeouts(conn, lock=DDL_LOCK_TIMEOUT):
            conn.execute(text(f"DROP VIEW IF EXISTS {view_name}"))
            conn.execute(text(view_sql))
            conn.commit()

    # security_invoker=true を冪等に保証する（Issue #344・security_definer_view 解消）。
    # pg_get_viewdef() は security_invoker オプションを SQL 定義に含めないため上の
    # needs_recreate 比較では検出できない。再作成の有無に関わらずここで常に設定する
    # （冪等・churn なし）。これにより VIEW 経由の基テーブルアクセスは querying user の
    # 権限・RLS に従い、anon からの VIEW 越し読み取りを遮断する（アプリは postgres 直結の
    # BYPASSRLS ロールのため無影響）。SQLite は VIEW の SET オプション非対応のため無視
    # （テストは postgres VIEW を生成せず本パスを通らない）。
    try:
        with eng.connect() as conn:
            conn.execute(text(f"ALTER VIEW {view_name} SET (security_invoker = true)"))
            conn.commit()
    except Exception as e:
        log.debug(f"{view_name} の security_invoker 設定をスキップ（SQLite 等・理由: {e!r}）")


def _managed_views() -> tuple[tuple[str, str], ...]:
    """`init_db()` が面倒を見る VIEW と、その定義 SQL。

    **関数にしてあるのはモジュール属性を呼び出し時に引くため**——定数タプルにすると
    定義 SQL を差し替えても束縛済みの古い値が残り、指紋が変化しない。
    """
    return (("financial_metrics", FINANCIAL_METRICS_VIEW_SQL),
            ("financial_metrics_interim", FINANCIAL_METRICS_INTERIM_VIEW_SQL),
            ("financial_metrics_with_ttm", FINANCIAL_METRICS_WITH_TTM_VIEW_SQL))


def _ensure_view(bind=None) -> None:
    """Phase 2: 読み取り専用 VIEW を作り直す。

    financial_metrics（通期）・financial_metrics_interim（非通期=半期H1等・Issue #219② フェーズC）・
    financial_metrics_with_ttm（通期＋TTM 行・#424 子2）の3本。**3本とも実テーブルだけを読み、
    VIEW どうしの依存が無いため順序は任意**（依存を作ると `_ensure_one_view` の
    `DROP VIEW`（CASCADE なし）が依存元で失敗し、起動そのものが止まる）。regression_results・
    split_adjustment_factors（#655・ADR-0055）・ttm_financial_records は create_all 後なので
    LEFT JOIN / UNION は可能。呼ぶか否かは `init_db()` の指紋ゲートが決める。
    """
    for name, sql in _managed_views():
        _ensure_one_view(name, sql, bind)


# ── スキーマ指紋ゲート（#597・ADR-0048）──────────────────────────────────────
# `init_db()` は呼ばれるたび無条件に DDL を打っていた。冪等ではあるが、**冪等であることと
# ロックを取らないことは別**——`ALTER TABLE ... ADD COLUMN IF NOT EXISTS` は列が既に存在しても
# ACCESS EXCLUSIVE を取る（Postgres はロックを取ってから存在を確認する）。呼び出し元は
# `api.py::lifespan`（画面を開くたび）・`_pipeline_incremental.py`（毎晩 17:20）・
# `_pipeline_gh.py`・`scripts/setup_local_db.py` の4つあり、長時間バッチが AccessShareLock を
# 握っている間に呼ぶと無言で待ち続ける（2026-09-02 実測。#411 で実害の前例）。

_SCHEMA_FINGERPRINT_KEY = "schema_fingerprint"


@dataclass(frozen=True)
class _SchemaState:
    """DB から読み取った実体の状態（判定はしない）。"""
    stored_fingerprint: Optional[str]
    missing_tables: tuple[str, ...]
    missing_views: tuple[str, ...]
    views_without_security_invoker: tuple[str, ...]


def _schema_fingerprint() -> Optional[str]:
    """移行を決めている**入力すべて**から指紋を作る。取れなければ None（＝不一致側へ倒す）。

    DDL 文をリストへ移し替えて列挙する設計は採らない——機械的な移動はタイプミスを持ち込むし、
    `Base.metadata` 経由の列追加（CLAUDE.md「再分類項目の追加は `FinancialRecord` の列に
    足すだけ」）を拾えない。ここでは4つを混ぜる:

      1. 移行関数のソース（`_ensure_tables` / `_ensure_one_view` / `_ensure_view` /
         `_drop_stale_derived_tables`）
      2. 関数の外にある DDL 由来の定数（`_NEW_COLS` / `_LEGACY_COMPUTED_COLS` / `_DEBUG_ONLY_COLS`）
      3. VIEW 定義 SQL
      4. ORM の全 (テーブル, 列, 型)

    **DDL を書き換えれば指紋は自動的に変わる**ので「移行を足したがゲートの更新を忘れる」が
    構造的に起きない。副作用としてコメントだけの編集でも変わる（移行が1回余計に走るだけ＝安全側）。
    """
    try:
        parts = [inspect.getsource(f)
                 for f in (_ensure_tables, _ensure_one_view, _ensure_view,
                           _drop_stale_derived_tables)]
    except (OSError, TypeError) as e:
        # ソースが取れない環境（凍結・.pyc のみ等）。**例外にせず不一致へ倒す**＝
        # 移行が余計に走るだけで済ませ、「指紋が作れないので起動できない」にはしない。
        log.debug("移行関数のソースを取得できないので指紋を作らない: %r", e)
        return None
    parts.append(repr(tuple(_NEW_COLS)))
    parts.append(repr(tuple(_LEGACY_COMPUTED_COLS)))
    parts.append(repr(tuple(_DEBUG_ONLY_COLS)))
    parts.extend(sql for _name, sql in _managed_views())
    parts.append(repr(sorted(
        (tname, col.name, str(col.type))
        for tname, tbl in Base.metadata.tables.items() for col in tbl.columns
    )))
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:32]


def _read_schema_state(bind=None) -> _SchemaState:
    """実体を読むだけの層。**AccessShare しか取らない**ので走行中のバッチと競合しない。

    `information_schema.tables` は**権限のある表しか見せない**ので、移行と同じ engine で読む
    （権限の狭い常用ロールで読むと、表が欠けて見えて移行を誤発火させる・#1100）。
    """
    managed = [name for name, _sql in _managed_views()]
    eng = bind if bind is not None else engine
    with eng.connect() as conn:
        stored = conn.execute(
            text("SELECT value FROM app_settings WHERE key = :k")
            .bindparams(k=_SCHEMA_FINGERPRINT_KEY)
        ).scalar()
        actual = set(conn.execute(text(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
        )).scalars().all())
        missing_tables = tuple(sorted(t for t in Base.metadata.tables if t not in actual))
        missing_views: list[str] = []
        no_invoker: list[str] = []
        for v in managed:
            row = conn.execute(text(
                "SELECT c.reloptions FROM pg_class c "
                "WHERE c.relname = :v AND c.relkind = 'v' "
                "AND c.relnamespace = 'public'::regnamespace"
            ).bindparams(v=v)).first()
            if row is None:
                missing_views.append(v)
            elif not any("security_invoker=true" in opt for opt in (row[0] or ())):
                # security_invoker は RLS の前提（#344）。`ALTER VIEW` は再作成経路でしか
                # 打たないので、復元済み DB などで落ちていたらここで拾って作り直す。
                no_invoker.append(v)
    return _SchemaState(stored, missing_tables, tuple(missing_views), tuple(no_invoker))


def _schema_is_current(state: _SchemaState, expected: str) -> bool:
    """純関数の判定。**指紋の一致だけでは足りない**。

    `_ensure_tables()` の period_end 移行は条件付きで `DROP VIEW financial_metrics` を打つため、
    指紋が一致していても VIEW が存在しないことがありうる。実在確認を必ず併せる。
    """
    return (state.stored_fingerprint == expected
            and not state.missing_tables
            and not state.missing_views
            and not state.views_without_security_invoker)


def _record_schema_fingerprint(fingerprint: str, bind=None) -> None:
    """移行が**最後まで通ってから**指紋を書く（途中で落ちたら書かない）。"""
    now = datetime.now(timezone.utc)
    eng = bind if bind is not None else engine
    with eng.connect() as conn:
        conn.execute(
            pg_insert(AppSetting.__table__)
            .values(key=_SCHEMA_FINGERPRINT_KEY, value=fingerprint, updated_at=now)
            .on_conflict_do_update(index_elements=["key"],
                                   set_={"value": fingerprint, "updated_at": now})
        )
        conn.commit()


def init_db(bind=None):
    """テーブル作成・インデックス構築・カラムマイグレーション。

    **指紋と実体が揃っているときは DDL を1本も発行しない**（ADR-0048）。
    定常状態でロックを取らなくなるので、バッチ実行中に呼んでも競合しない。

    `bind` は移行に使う engine（既定は常用の `engine`）。Render の lifespan は
    `migration_engine()` の engine を渡す（#1100）——判定の読み取りから指紋の記録まで同じ engine で行う。
    """
    expected = _schema_fingerprint()
    try:
        state = _read_schema_state(bind)
    except Exception as e:
        # app_settings が無い新規 DB・SQLite・接続エラー。**必ず移行を走らせる側へ倒す**。
        log.debug("スキーマ状態を読めないので移行を実行する: %r", e)
        state = None

    if state is not None and expected is not None and _schema_is_current(state, expected):
        log.debug("スキーマ指紋が一致（%s）。DDL を発行しない（ADR-0048）", expected)
        return

    _ensure_tables(bind)
    _ensure_view(bind)
    if expected is not None:
        _record_schema_fingerprint(expected, bind)


# ── 7. Upsert 処理 ─────────────────────────────────────────────────────────

def get_setting(db, key: str):
    """app_settings から値を取得。未設定なら None。"""
    row = db.query(AppSetting).filter_by(key=key).first()
    return row.value if row else None


def upsert_setting(db, key: str, value: str) -> None:
    """app_settings へ key=value を upsert しコミット。"""
    row = db.query(AppSetting).filter_by(key=key).first()
    if row is None:
        db.add(AppSetting(key=key, value=value, updated_at=datetime.now(timezone.utc)))
    else:
        row.value = value
        row.updated_at = datetime.now(timezone.utc)
    db.commit()

def upsert_company(db, data: dict) -> Company:
    obj = db.query(Company).filter_by(edinet_code=data["edinet_code"]).first()
    if obj is None:
        obj = Company(**{k: v for k, v in data.items() if hasattr(Company, k)})
        db.add(obj)
        obj.updated_at = datetime.now(timezone.utc)
        return obj
    # 既存: 実値が変わるフィールドだけ更新する（空文字/None で実値を潰さない）。
    # 3500+ 社の dirty UPDATE が一気に流れると Supabase が read-only に転ぶため
    changed = False
    for k, v in data.items():
        if not hasattr(Company, k):
            continue
        if v in (None, ""):
            continue
        if getattr(obj, k) != v:
            setattr(obj, k, v)
            changed = True
    if changed:
        obj.updated_at = datetime.now(timezone.utc)
    return obj


def sync_active_status(db, active_sec_codes: set, master_as_of: Optional[str] = None) -> dict:
    """企業マスタの上場状態を、現在の上場銘柄集合（J-Quants `/equities/master` 由来）と同期する（#315・#462）。

    is_active=True の企業が active_sec_codes に無ければ delisted 扱い（is_active=False,
    delisted_date=today）。逆に is_active=False の企業が active_sec_codes に含まれていれば
    再上場・誤検出からの復帰とみなし is_active=True・delisted_date=None に戻す（自己修復）。
    sec_code が空の企業は突合不能のため対象外。

    `master_as_of`: マスタの as-of 日（レコードの `Date`・実測では全件同一の単一断面）。
    **J-Quants 無料プランはマスタもエンバーゴされ、as-of は「今日−84日」だった**（#463）。
    この日より後に新規上場した銘柄はマスタに載らないため、「載っていない＝廃止」と読むと
    **IPO 直後の銘柄を誤って delisted にする**（2026-08-08 の本番実走で 589A/607A の2社が該当。
    前日まで値がついているのに `is_active=False` にされ、recommend / gap_analysis /
    net_cash_analysis の母集団から落ちた）。**マスタは自分の as-of より後のことを証言できない**
    ので、価格履歴が as-of より後に始まる銘柄は delisted 判定から除外する。

    **マスタは東証しか載せない**（#779）。札証・福証の単独上場（`yahoo_suffix` 解決済み・#555）は
    構造的に載らず、2026-08-08 の初回同期で37社が一括 delisted になり、復帰の条件（マスタに
    再び載る）を永久に満たさなかった。マスタが証言できない社は**株価で判定する**——
    `yahoo_suffix` 解決済みで株価が生きている社は delisted にせず、既に delisted なら復帰させる。

    戻り値: {"delisted": 新規delisted件数, "reactivated": 復帰件数, "protected": as-of 以降の
    取引で保護した件数, "price_alive": 株価が生きている地方単独上場として上場扱いに保った件数}
    """
    from sqlalchemy import update as sa_update, case, and_

    currently_active = {
        sec for (sec,) in db.query(Company.sec_code)
        .filter(Company.is_active.is_(True), Company.sec_code.isnot(None), Company.sec_code != "")
        .all()
    }
    currently_inactive = {
        sec for (sec,) in db.query(Company.sec_code)
        .filter(Company.is_active.is_(False), Company.sec_code.isnot(None), Company.sec_code != "")
        .all()
    }
    newly_delisted = currently_active - active_sec_codes
    reactivated    = currently_inactive & active_sec_codes

    protected: set = set()
    if master_as_of and newly_delisted:
        # 判定基準は「価格履歴の**開始**が as-of より後」＝ as-of 時点でまだ上場していない
        # ＝マスタに載らなくて当然、というケースだけを保護する。
        #
        # 「as-of より後にも取引がある」で判定してはいけない（2026-08-08 の実測で棄却）。
        # as-of の数日後に上場廃止した銘柄（3593/4917/6901 は 2026-05-19 が最終売買）も
        # 条件を満たしてしまい、真の廃止まで保護してしまう。逆に、上場から日が浅い銘柄は
        # 履歴そのものが as-of より後にしか無い（589A=2026-06-30 開始・607A=2026-08-04 開始）。
        #
        # 前提: `stock_price_daily` の保持窓（DAILY_WINDOW_DAYS）がエンバーゴ日数より長いこと。
        # 短いと長期上場銘柄の min(trade_date) も as-of より後になり、全件が保護されてしまう。
        protected = {
            sec for (sec,) in db.query(Company.sec_code)
            .join(StockPriceDaily, StockPriceDaily.edinet_code == Company.edinet_code)
            .filter(Company.sec_code.in_(newly_delisted))
            .group_by(Company.sec_code)
            .having(func.min(StockPriceDaily.trade_date) > master_as_of)
            .all()
        }
        newly_delisted -= protected

    price_alive: set = set()
    candidates = newly_delisted | currently_inactive
    if master_as_of and candidates:
        # 地方単独上場の生存判定（#779）。「既に delisted なら復帰」だけでは翌晩
        # `currently_active - active_sec_codes` で再び delisted に戻るので、両側に効かせる。
        #
        # - 対象は `yahoo_suffix` 解決済みの社だけ。東証の社はマスタが証言できるので、
        #   上の `protected` だけで判定する（as-of 直後に廃止した 3593 を救わないため）。
        # - 最終足が `PRICE_STALE_ALERT_BDAYS` 以内＝ #605 の価格停止判定と同じ線。
        #   別の線を持つと、片方だけ動かしたときに黙ってずれる。
        # - 加えて as-of より後に**出来高>0** の足を要る。Yahoo は廃止後も出来高0の幽霊足を
        #   返しうる（#769）。窓をマスタの as-of から取るのは、そこがマスタの証言できない
        #   区間だから（実測から逆算しない）。地方株は約定の無い日が多く（実測: 最大29営業日
        #   空く社がある）、出来高>0 を10営業日へ縮めると生きている社が delisted と復帰を
        #   繰り返す。
        cutoff = stale_cutoff_date(date.today(), PRICE_STALE_ALERT_BDAYS)
        traded_after_as_of = case(
            (and_(StockPriceDaily.volume > 0, StockPriceDaily.trade_date > master_as_of), 1),
            else_=0,
        )
        price_alive = {
            sec for (sec,) in db.query(Company.sec_code)
            .join(StockPriceDaily, StockPriceDaily.edinet_code == Company.edinet_code)
            .filter(Company.sec_code.in_(candidates), Company.yahoo_suffix.isnot(None))
            .group_by(Company.sec_code)
            .having(func.max(StockPriceDaily.trade_date) >= cutoff)
            .having(func.sum(traded_after_as_of) > 0)
            .all()
        }
        newly_delisted -= price_alive
        reactivated = reactivated | (currently_inactive & price_alive)

    if newly_delisted:
        db.execute(
            sa_update(Company).where(Company.sec_code.in_(newly_delisted))
            .values(is_active=False, delisted_date=date.today())
            .execution_options(synchronize_session=False)
        )
    if reactivated:
        db.execute(
            sa_update(Company).where(Company.sec_code.in_(reactivated))
            .values(is_active=True, delisted_date=None)
            .execution_options(synchronize_session=False)
        )
    if newly_delisted or reactivated:
        db.commit()
    if protected:
        log.info(
            f"上場状態同期: マスタ as-of {master_as_of} 以降の取引がある {len(protected)}社を"
            f"delisted 判定から除外（新規上場でマスタ未収載）: {sorted(protected)}"
        )
    if price_alive:
        log.info(
            f"上場状態同期: マスタに載らないが株価が生きている地方単独上場 {len(price_alive)}社を"
            f"上場扱いに保った（うち今回の復帰 {len(currently_inactive & price_alive)}社・#779）"
        )
    return {"delisted": len(newly_delisted), "reactivated": len(reactivated),
            "protected": len(protected), "price_alive": len(price_alive)}


def financial_columns(data: dict) -> dict:
    """収集の辞書 `{bs, pl, cf, val, nonfin}` を FinancialRecord の列名へ写す（唯一の写像）。

    `upsert_financial` と、書類の取り直しで既存行を上書きする `scripts/refetch_financials.py`
    （#870）が共有する。写像を2か所に書くと、片方だけ区分を足したときに黙って列が落ちる。
    """
    flat: dict = {}
    # BS
    for k, v in data.get("bs", {}).items():
        flat[f"bs_{k}"] = v
    # PL
    for k, v in data.get("pl", {}).items():
        flat[f"pl_{k}"] = v
    # CF
    for k, v in data.get("cf", {}).items():
        flat[f"cf_{k}"] = v
    # derived（op_margin / roe / net_cash 等の計算結果）は financial_records には保存しない。
    # financial_metrics VIEW がソース列から都度算出する（計算結果と生データのDB分離）。
    # val (market data) は市場スナップショットのため保存する。
    for k, v in data.get("val", {}).items():
        flat[k] = v
    # nonfin（従業員数・発行済株式数など非財務）はプレフィックス無しの直接列にマップ（C2）
    for k, v in data.get("nonfin", {}).items():
        flat[k] = v

    # 未知キーは silent-drop せず fail fast。bs/pl/cf は XBRL_MAP=列 info 由来で構造保証されるため、
    # 実際に発火し得るのは collector が手で組む val/nonfin キーの typo（開発時バグ）に限られる。
    unknown = [k for k in flat if not hasattr(FinancialRecord, k)]
    if unknown:
        raise ValueError(
            f"upsert_financial: FinancialRecord に無い未知キー {unknown}"
            f"（val/nonfin の typo か列追加忘れ）"
        )
    return flat


def upsert_financial(db, data: dict) -> FinancialRecord:
    """BS/PL/CF辞書をフラット化してUpsert"""
    flat = {
        "edinet_code":        data.get("edinet_code"),
        "sec_code":           data.get("sec_code"),
        "company_name":       data.get("company_name"),
        "industry":           data.get("industry"),
        "market":             data.get("market"),
        "accounting_standard":data.get("accounting_standard"),
        "year":               data.get("year"),
        "period_end":         _parse_period_end(data.get("period_end")),
        "doc_id":             data.get("doc_id"),
        "source":             data.get("source", "EDINET_XBRL"),
        # 開示粒度（Issue #219②）。通期収集は未指定→既定 'annual'。半期収集は 'H1' 等を渡す。
        "period_type":        data.get("period_type", "annual"),
        "filing_date":        _parse_period_end(data.get("filing_date")),
    }
    # 区分→列の写像と未知キーの検査（fail fast）は financial_columns が持つ。
    flat.update(financial_columns(data))

    obj = db.query(FinancialRecord).filter_by(
        edinet_code=flat["edinet_code"],
        year=flat["year"],
        period_end=flat.get("period_end"),
        period_type=flat["period_type"],
    ).first()

    if obj is None:
        # flat のキーは上の検証で全て FinancialRecord 列であることを保証済み
        obj = FinancialRecord(**flat)
        db.add(obj)
        db.flush()  # autoflush=False のため明示的にフラッシュ（同一セッション内の重複を防ぐ）
    else:
        for k, v in flat.items():
            if v is not None:
                setattr(obj, k, v)
    obj.updated_at = datetime.now(timezone.utc)
    return obj


# 成長率・Zスコアの事前計算関数（calc_growth_rates / calc_zscore_normalization /
# _calc_zscore_for_year）は廃止した。これらは financial_records の計算列へ書き戻す実装
# だったが、派生指標は financial_metrics VIEW がソース列から都度算出する方式へ移行済み
# （計算結果と生データのDB分離）。算出ロジックは FINANCIAL_METRICS_VIEW_SQL を参照。


def latest_year_subq(db, model, period_type: str | None = None):
    """企業ごとの最新年度レコードを1行に絞るサブクエリを返す。

    model には FinancialRecord または FinancialMetric を渡す。
    用途: 最新年度のみを対象にするクエリで join に利用する。

    period_type を渡すとその期種（'annual' / 'H1'）だけで max(year) を取る。
    `financial_records` は同一 (edinet_code, year) に annual と H1 を持ちうるため
    （Issue #219②）、annual 前提の下流（`financial_metrics` VIEW は
    `period_type='annual'` 限定）へ渡すサブクエリは必ず 'annual' で絞ること。
    絞らないと H1 しか持たない新しい年度が max_year に選ばれ、その企業の annual 行が
    join から丸ごと落ちる／annual と H1 が二重計上される（Issue #436・#421）。
    period_type を持たないモデル（FinancialMetric＝VIEW 側で既に annual 限定）へ
    渡すと AttributeError で落ちる＝黙って無視しない（fail fast）。

    **結合は `max_year` と `max_period_end` の両方で行う**（#1479）。決算期を変えた社は同じ年度に
    期末違いの通期が 2 行あり（2026-12-18 実測で最新の年度に 11 社）、年度だけで結合すると古い期の行も
    「最新」として読まれ、同じ社が 2 行並ぶ。年度の順と期末日の順は逆転しない（同日実測 0 組）ので、
    期末日の最大は必ず最新の年度の中にある。

    例:
        subq = latest_year_subq(db, FinancialRecord, period_type="annual")
        rows = db.query(FinancialRecord).join(
            subq,
            (FinancialRecord.edinet_code == subq.c.edinet_code) &
            (FinancialRecord.year == subq.c.max_year) &
            (FinancialRecord.period_end == subq.c.max_period_end)
        ).all()
    """
    q = db.query(model.edinet_code, func.max(model.year).label("max_year"),
                 func.max(model.period_end).label("max_period_end"))
    if period_type is not None:
        q = q.filter(model.period_type == period_type)
    return q.group_by(model.edinet_code).subquery()
