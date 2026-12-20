"""
FastAPI バックエンド（エントリポイント）

エンドポイントは routers/ 配下に分割：
  routers/collect.py  ─ /api/collect/*, /api/scheduler/*
  routers/market.py   ─ /api/stock/*, /api/macro/*, /api/screen, /api/db/*, /api/export/*
  routers/analysis.py ─ /api/plugins/*, /api/gap-analysis, /api/recommend, /api/backtest
  routers/auth.py     ─ /api/auth/*, /health

このファイルは: 共有状態・認証ヘルパー・ミドルウェア・HTML配信・バックグラウンドジョブ関数を担う。
"""

import logging, re, threading, ipaddress
import hmac, hashlib, base64, secrets, time as _time, os

# .env を「APP_PASSWORD 等の認証設定を読む前」に読み込む。
# 注意: これらの os.getenv(...) は database の import より前に実行されるため、
#       ここで明示的に load_dotenv() しないと .env のみ設定の環境（ローカル等）で
#       APP_PASSWORD="" → 認証無効・APP_SECRET_KEY が dev 既定値、という事故になる。
#       override=False（既定）なので本番の実環境変数（Render dashboard）が優先される。
from dotenv import load_dotenv
load_dotenv()

log = logging.getLogger(__name__)
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional
from datetime import datetime, timedelta, timezone

_JST = timezone(timedelta(hours=9))


def _utc_to_jst_str(dt: Optional[datetime]) -> Optional[str]:
    """DB に UTC 保存された naive datetime を 'YYYY-MM-DD HH:MM:SS JST' に整形

    aware な値（`app_settings.updated_at` は唯一の timestamptz 列・
    `routers/morning.py` は `datetime.now(timezone.utc)` を直接渡す）は
    `astimezone` で正しく変換する。naive 経路の結果は従来と同一（#565）。

    **naive 値が UTC であることは `database.SESSION_FIXES` が接続時に担保している。**
    セッション TZ が Asia/Tokyo だと書き込みが JST naive になり、ここが更に +9h する
    ＝画面に 9 時間先の時刻が出る（#565・ADR-0043）。
    """
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(_JST).strftime("%Y-%m-%d %H:%M:%S") + " JST"
    return (dt + timedelta(hours=9)).strftime("%Y-%m-%d %H:%M:%S") + " JST"

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

BASE_DIR = Path(__file__).parent

# ── 認証設定 ──────────────────────────────────────────────────────────────
_INSECURE_SECRET_KEY = "dev-secret-key-DO-NOT-USE-IN-PRODUCTION"
RENDER_LIGHT_MODE = os.environ.get("RENDER_LIGHT_MODE", "").lower() in ("1", "true", "yes")


def _is_production_like() -> bool:
    """本番相当環境かを判定する（Issue #345 のフェイルオープン防止ガード用）。

    Render は本番サービスで環境変数 ``RENDER=true`` を自動注入し、本プロジェクトの
    render.yaml は ``RENDER_LIGHT_MODE=true`` を設定する。いずれかが立っていれば
    「本番相当」とみなし、必須の秘密（署名鍵・アプリパスワード）が未設定/既定値の
    まま起動しようとした場合に fail-fast で停止する（設定ミスが即防御無効化に
    つながるのを防ぐ）。ローカル/テストではどちらも立たないため従来どおり継続する。
    """
    if os.environ.get("RENDER", "").lower() in ("1", "true", "yes"):
        return True
    return RENDER_LIGHT_MODE


def writes_blocked() -> bool:
    """収集・書き込み系 API を止める環境か（#733・ADR-0038 追補）。

    Render は Supabase の写し（毎晩ローカル正本から丸ごと入れ替える・ADR-0081）を読むだけの窓で、
    そこへ書くと写しだけが前進して正本と違う状態になり、しかも翌晩の同期で黙って消える。
    **どちらの DB でも書き込みは成功するので黙って進む**。写しへ書くのは `scripts/render_sync.py` だけ。
    条件を2つ持つのは、どちらか1つでは穴が残るから:

    - ``RENDER_LIGHT_MODE``: render.yaml が設定する旗。Blueprint 管理外のサービスでは
      反映されないことがある（database.resolve_database_url の `RENDER` 検知と同じ事情）。
    - 接続先が prod: 「断面へ書かない」という決まりそのもの。`RENDER` 検知で prod へ倒れた
      Render も、ローカルから ``FINAPP_DB_TARGET=prod`` で起動した場合も含む。

    呼び出し時に評価する（テストの monkeypatch と接続先の差し替えを効かせるため）。
    """
    return RENDER_LIGHT_MODE or db_target_info()["db_target"] == "prod"


# 収集ルーター（routers/collect.py）の外に置く GET 以外のルートの登録表（#733）。
# 収集ルーター配下はルーター依存が閲覧専用の環境で一律 403 にするが、ここに並ぶルートには
# 掛からない。**足したら「断面へ書くか」を判断して理由付きで1行足す**——書くなら収集
# ルーターへ置く。tests/test_api_collect.py::TestWriteRouteRegistry が実体と照合する。
WRITE_ROUTE_EXEMPTIONS: dict[tuple[str, str], str] = {
    ("POST", "/heartbeat"):
        "exempt: ブラウザ生存通知。プロセス内の時刻を更新するだけで DB へ書かない",
    ("POST", "/api/auth/login"):
        "exempt: Cookie を発行するだけで DB へ書かない",
    ("POST", "/api/auth/logout"):
        "exempt: Cookie を消すだけで DB へ書かない",
    ("POST", "/api/auth/reset-password"):
        "exempt: app_settings のパスワードを書く。閲覧専用でもログインを復旧できる必要がある"
        "（断面の分析データではない）",
    ("POST", "/api/plugins/{plugin_name}/run"):
        "exempt: 書くのは heavy だけ。保存済みの表（writes＝regression_results・macro_*_scores）は"
        "?persist=1 のときだけで、既定は tuning_dry_run で保存しない（ADR-0072）。ほかは所要の記録"
        "（app_settings）。heavy は writes_blocked() で 403。heavy でないプラグインは DB へ書かない",
    ("POST", "/api/plugins/{plugin_name}/cancel"):
        "exempt: 画面から回した heavy の取消（#849）。プロセス内の取消の旗を立てるだけで DB へ書かない",
    ("POST", "/api/recommend"):
        "exempt: 推薦の計算。DB を読むだけ",
    ("POST", "/api/backtest/model-comparison"):
        "exempt: OOF 比較。各モデルは tuning_dry_run で保存しない。heavy は writes_blocked() の"
        "とき飛ばし、所要の記録（app_settings）も writes_blocked() のときは書かない",
    ("POST", "/api/screen"):
        "exempt: スクリーニングの条件を body で受けるだけで DB を読むだけ",
}


APP_PASSWORD     = os.getenv("APP_PASSWORD", "")
APP_RECOVERY_KEY = os.getenv("APP_RECOVERY_KEY", "")
APP_SECRET_KEY   = os.getenv("APP_SECRET_KEY", "")
if not APP_SECRET_KEY:
    if _is_production_like():
        raise RuntimeError(
            "APP_SECRET_KEY が本番相当環境で未設定です。トークン署名鍵が既定値のまま "
            "起動すると認証が実質無効化されるため、起動を停止します。"
            "Render の環境変数に APP_SECRET_KEY を設定してください。"
        )
    import warnings as _warnings
    APP_SECRET_KEY = _INSECURE_SECRET_KEY
    _warnings.warn(
        "APP_SECRET_KEY が未設定です。開発用の既定鍵で継続します"
        "（本番相当環境=RENDER/RENDER_LIGHT_MODE では起動を停止します）。",
        stacklevel=1,
    )
_TOKEN_TTL      = 30 * 24 * 3600


# ── パスワードのハッシュ化（Issue #345: DB(app_settings) 保存値の平文回避）──────────
#   env の APP_PASSWORD は Render の秘密管理下でプロセスメモリにのみ載る（従来どおり
#   平文可）。一方 DB(app_settings) への保存値は流出時に即漏洩し得る（RLS 見直し #344
#   と複合するとリスク増）ため、reset 時と起動時移行で scrypt ハッシュ化して保存する。
#   _verify_password は平文/ハッシュ両対応で、env 平文運用・既存 DB 平文値からの移行を
#   無停止で吸収する（照合はいずれも定数時間比較）。
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 16384, 8, 1
_SCRYPT_MAXMEM = 128 * 1024 * 1024


def _hash_password(pw: str) -> str:
    """パスワードを salt 付き scrypt でハッシュ化し、パラメータ込みの文字列で返す。"""
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        pw.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P,
        dklen=32, maxmem=_SCRYPT_MAXMEM,
    )
    return "scrypt${}${}${}${}${}".format(
        _SCRYPT_N, _SCRYPT_R, _SCRYPT_P,
        base64.b64encode(salt).decode(), base64.b64encode(dk).decode(),
    )


def _is_password_hashed(v: str) -> bool:
    return bool(v) and v.startswith("scrypt$")


def _verify_password(pw: str, stored: str) -> bool:
    """入力 pw が保存値 stored（scrypt ハッシュ or 平文）に一致するか。定数時間比較。"""
    if not stored:
        return False
    if _is_password_hashed(stored):
        try:
            _, n_s, r_s, p_s, salt_b64, dk_b64 = stored.split("$")
            salt     = base64.b64decode(salt_b64)
            expected = base64.b64decode(dk_b64)
            dk = hashlib.scrypt(
                pw.encode(), salt=salt, n=int(n_s), r=int(r_s), p=int(p_s),
                dklen=len(expected), maxmem=_SCRYPT_MAXMEM,
            )
            return hmac.compare_digest(dk, expected)
        except Exception:
            return False
    # 平文（env 直指定・移行前の DB 値）との後方互換比較。
    return hmac.compare_digest(pw.encode(), stored.encode())

def _pw_fingerprint() -> str:
    """APP_PASSWORD の HMAC 断片。トークン署名に混入してパスワード変更時に旧トークンを失効させる。"""
    if not APP_PASSWORD:
        return ""
    return hmac.new(APP_SECRET_KEY.encode(), APP_PASSWORD.encode(), hashlib.sha256).hexdigest()[:16]

def _create_token() -> str:
    ts  = str(int(_time.time()))
    msg = f"{ts}:{_pw_fingerprint()}"
    sig = hmac.new(APP_SECRET_KEY.encode(), msg.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{ts}:{sig}".encode()).decode()

def _verify_token(token: str) -> bool:
    if not APP_PASSWORD:
        return True
    try:
        raw     = base64.urlsafe_b64decode(token.encode()).decode()
        ts, sig = raw.rsplit(":", 1)
        msg = f"{ts}:{_pw_fingerprint()}"
        expected = hmac.new(APP_SECRET_KEY.encode(), msg.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected) and _time.time() - int(ts) < _TOKEN_TTL
    except Exception:
        return False

_AUTH_COOKIE   = "auth_token"
_CSRF_COOKIE   = "csrf_token"


def _cookie_secure() -> bool:
    """認証 Cookie に Secure を付けるか。

    ``COOKIE_SECURE`` を明示すればそれに従う。未設定なら本番相当（``_is_production_like``）で
    付ける。render.yaml の値は Blueprint 管理外のサービスでは反映されないことがあり
    （database.resolve_database_url の `RENDER` 検知と同じ事情）、そのとき Secure の無い
    Cookie を平文の通信へ出さないため。
    """
    raw = os.getenv("COOKIE_SECURE", "").strip().lower()
    if raw:
        return raw in ("1", "true", "yes")
    return _is_production_like()


_COOKIE_SECURE = _cookie_secure()
_CSRF_UNSAFE_METHODS = ("POST", "PUT", "DELETE", "PATCH")

def _create_csrf() -> str:
    return secrets.token_urlsafe(32)

def _set_auth_cookies(response, token: str, csrf: str) -> None:
    response.set_cookie(_AUTH_COOKIE, token, max_age=_TOKEN_TTL, httponly=True,
                        secure=_COOKIE_SECURE, samesite="lax", path="/")
    response.set_cookie(_CSRF_COOKIE, csrf, max_age=_TOKEN_TTL, httponly=False,
                        secure=_COOKIE_SECURE, samesite="lax", path="/")

def _clear_auth_cookies(response) -> None:
    response.delete_cookie(_AUTH_COOKIE, path="/", secure=_COOKIE_SECURE, httponly=True, samesite="lax")
    response.delete_cookie(_CSRF_COOKIE, path="/", secure=_COOKIE_SECURE, samesite="lax")

# ── DB / コレクター インポート ──────────────────────────────────────────────
from database import (
    SessionLocal, init_db, migration_engine, db_target_info,
    Company, FinancialRecord, CollectionLog,
)
from collector import run_full_collection
from collection_jobs import jobs
import plugins as plugin_registry

# ── edinet_code 検証正規表現 ────────────────────────────────────────────
_EDINET_CODE_RE = re.compile(r"^E\d{5,6}$")

# ── レート制限定数 ────────────────────────────────────────────────────────
RATELIMIT_ENABLED  = os.getenv("APP_RATELIMIT_ENABLED", "true").lower() == "true"
RATELIMIT_COLLECT  = "3/minute"
RATELIMIT_ANALYSIS = "20/minute"
RATELIMIT_REFRESH  = "10/minute"
RATELIMIT_AUTH     = "10/minute"
RATELIMIT_RESET    = "3/minute"
# Render では uvicorn が X-Forwarded-For の**先頭**を接続元（request.client）として採る（全部の
# 中継を信じる設定で動いている。Environment に `FORWARDED_ALLOW_IPS` は無い・2026-11-01 実測）。
# 先頭は送り手が自由に書けるので、素の get_remote_address だと偽の値を毎回変えるだけでレート制限を
# すり抜けられた（#1096）。Render は受け取った値の後ろへ [送り手, Cloudflare の端, Render 内部の中継]
# の3つを書き足すので、末尾から N=3 番目だけを信じる（Render の Environment に設定済み）。0＝従来どおり。
# **`--forwarded-allow-ips='*'` は解決にならない**——そのとき uvicorn が採るのはまさに先頭。
RATELIMIT_XFF_HOPS = int(os.getenv("APP_RATELIMIT_XFF_HOPS", "0"))


def _forwarded_for(request: Request) -> list[str]:
    """X-Forwarded-For を全行つないで要素の一覧にする（中継が行を分けて足す場合に備える）。"""
    joined = ",".join(request.headers.getlist("x-forwarded-for"))
    return [h.strip() for h in joined.split(",") if h.strip()]


def _rate_limit_key(request: Request) -> str:
    """レート制限を数える単位（送り手の IP）。

    N（`RATELIMIT_XFF_HOPS`）が 0 以下なら従来どおり接続元。N 以上の要素があり、末尾から
    N 番目が IP として読めればそれを採る。足りない・読めないときは接続元へ倒す。Render では
    中継が必ず3つ足すのでここへは来ない（要素は送り手が増やせても減らせない）。
    """
    if RATELIMIT_XFF_HOPS <= 0:
        return get_remote_address(request)
    hosts = _forwarded_for(request)
    if len(hosts) >= RATELIMIT_XFF_HOPS:
        try:
            return str(ipaddress.ip_address(hosts[-RATELIMIT_XFF_HOPS]))
        except ValueError:
            pass
    return get_remote_address(request)


limiter = Limiter(key_func=_rate_limit_key, enabled=RATELIMIT_ENABLED)
limiter.enabled = RATELIMIT_ENABLED

# ── 収集ジョブ定数 ────────────────────────────────────────────────────────
_COLLECTION = "collection"   # full / smart / incremental の共有スロット名


# ── ブラウザ連動自動停止（launch.py 経由起動時のみ）──────────────────────
# launch.py が FINAPP_AUTO_SHUTDOWN=1 を設定した場合のみ watchdog を起動する。
# Render 本番・pytest・手動 uvicorn は既定 OFF（環境変数なし）で従来どおり常駐。
AUTO_SHUTDOWN = os.environ.get("FINAPP_AUTO_SHUTDOWN", "0") == "1"
HEARTBEAT_TIMEOUT = float(os.environ.get("FINAPP_HB_TIMEOUT", "30"))  # 最終ハートビートからの許容秒
STARTUP_GRACE = float(os.environ.get("FINAPP_STARTUP_GRACE", "90"))   # 起動〜初回接続までの猶予秒
_hb = {"boot": None, "last": None}


def _shutdown_due(now: float) -> bool:
    """自動停止すべきか。収集ジョブまたは分析プラグイン実行中は保留し、ハートビート途絶で True。

    プラグイン実行は to_thread オフロード（Issue #357）で heartbeat 自体は途絶しないが、
    タブを閉じたまま長時間の分析が走るケースで os._exit による実行中断を防ぐ。"""
    if jobs.any_running() or plugin_registry.any_executing():
        return False
    last = _hb["last"]
    deadline = (last + HEARTBEAT_TIMEOUT) if last is not None \
        else ((_hb["boot"] or now) + STARTUP_GRACE)
    return now > deadline


def _auto_shutdown_watchdog() -> None:
    while True:
        _time.sleep(5)
        if _shutdown_due(_time.monotonic()):
            log.info("ブラウザ切断（ハートビート途絶）のためサーバーを自動停止します")
            os._exit(0)


# ── アプリ初期化 ──────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    global APP_PASSWORD
    # 起動時の書き込み3つ（DDL・パスワード移行・スタックジョブの回収）は移行用の接続で行う。
    # `DATABASE_MIGRATION_URL` が無ければ常用の engine のまま＝従来どおり（#1100・ADR-0038 追補）。
    with migration_engine() as mig:
        init_db(bind=mig)
        db = SessionLocal(bind=mig)
        try:
            # DB に保存されたパスワードがあれば env より優先（Render ephemeral FS 対策）
            from database import get_setting, upsert_setting
            pw_from_db = get_setting(db, "APP_PASSWORD")
            if pw_from_db:
                if not _is_password_hashed(pw_from_db):
                    # 既存の平文保存値を scrypt ハッシュへ移行し、DB から平文を除去する（#345）
                    pw_from_db = _hash_password(pw_from_db)
                    upsert_setting(db, "APP_PASSWORD", pw_from_db)  # 内部で commit する
                    log.info("app_settings.APP_PASSWORD を平文から scrypt ハッシュへ移行しました")
                APP_PASSWORD = pw_from_db
            # 本番相当環境で認証が全開放のまま公開されるのを防ぐ（DB 復元後に判定・#345）
            if _is_production_like() and not APP_PASSWORD:
                raise RuntimeError(
                    "APP_PASSWORD が本番相当環境で未設定です。認証が全開放のまま公開される"
                    "ため、起動を停止します。Render の環境変数に APP_PASSWORD を設定してください。"
                )

            stuck = db.query(CollectionLog).filter(CollectionLog.status == "running").all()
            for job in stuck:
                job.status = "error"
                job.message = "サーバー再起動により中断"
                job.finished_at = datetime.now(timezone.utc)
            if stuck:
                db.commit()
                log.warning("起動時に %d 件のスタックジョブを error にリセットしました", len(stuck))
        finally:
            db.close()
    if AUTO_SHUTDOWN:
        _hb["boot"] = _time.monotonic()
        threading.Thread(target=_auto_shutdown_watchdog, daemon=True).start()
        log.info("ブラウザ連動自動停止を有効化（timeout=%.0fs / grace=%.0fs）",
                 HEARTBEAT_TIMEOUT, STARTUP_GRACE)
    yield

def _api_docs_urls() -> dict:
    """FastAPI の /docs・/redoc・/openapi.json の出し方。本番相当では閉じる。

    認証ミドルウェアは /api/ 配下だけを守るので、既定のままだと全ルートの一覧が未認証で
    読める。ソースは公開だが、稼働中のサービスが自分で地図を配る理由は無い。ローカルでは残す。
    """
    if _is_production_like():
        return {"docs_url": None, "redoc_url": None, "openapi_url": None}
    return {}


app = FastAPI(title="EDINET Financial API", version="2.0", lifespan=lifespan,
              **_api_docs_urls())
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

class _RevalidateStaticFiles(StaticFiles):
    """静的アセットに Cache-Control: no-cache を付与し、ブラウザに毎回 ETag 再検証を強制する。
    （変更なしは 304 で軽量・変更時は確実に最新取得。JS/CSS 更新がキャッシュで反映されない事故を防ぐ）"""
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/static", _RevalidateStaticFiles(directory=str(BASE_DIR / "static")), name="static")

_ALLOWED_ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGIN", "http://localhost:8000").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-CSRF-Token"],
)

class _SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            # 外部のスクリプトは許さない。Chart.js は static/vendor/ に同梱している（#1095）——
            # CDN を許すと、CDN の乗っ取りや HTML 注入の穴が CSP の迂回路になる
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; "
            "img-src 'self' data:; "
            "object-src 'none'; "
            "base-uri 'self'; "
            "form-action 'self'; "
            "frame-src 'none'; "
            "frame-ancestors 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = (
            "geolocation=(), camera=(), microphone=(), payment=(), usb=()"
        )
        if request.headers.get("x-forwarded-proto") == "https" or request.url.scheme == "https":
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

app.add_middleware(_SecurityHeadersMiddleware)

@app.middleware("http")
async def _auth_middleware(request: Request, call_next):
    if not APP_PASSWORD:
        return await call_next(request)
    path = request.url.path
    if path == "/login" or path.startswith("/api/auth/"):
        return await call_next(request)
    if path.startswith("/api/"):
        if not _verify_token(request.cookies.get(_AUTH_COOKIE, "")):
            resp = JSONResponse({"detail": "認証が必要です"}, status_code=401)
            _clear_auth_cookies(resp)
            return resp
        if request.method in _CSRF_UNSAFE_METHODS:
            header_tok = request.headers.get("X-CSRF-Token", "")
            cookie_tok = request.cookies.get(_CSRF_COOKIE, "")
            if not header_tok or not cookie_tok or not hmac.compare_digest(header_tok, cookie_tok):
                return JSONResponse({"detail": "CSRF トークンが無効です"}, status_code=403)
    return await call_next(request)

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ── バックグラウンドジョブ関数（テスト互換性のため api モジュールに保持）────────

async def _run_bg_job(coro_factory, log_id: int, error_msg: str = "収集処理でエラーが発生しました（詳細はサーバーログを確認）") -> None:
    """full / smart 収集ジョブの共通ライフサイクルラッパー。"""
    st = jobs.state(_COLLECTION)
    _prog_ticks = [0]
    db = SessionLocal()
    baseline_records = db.query(FinancialRecord).count()

    def on_progress(current: int, total: int, msg: str) -> None:
        st.progress = current
        st.total    = total
        st.append_log(msg)
        _prog_ticks[0] += 1
        if _prog_ticks[0] % 10 == 0:
            try:
                obj = db.get(CollectionLog, log_id)
                if obj:
                    obj.companies_processed = current
                    db.commit()
            except Exception:
                db.rollback()

    def cancel_check() -> bool:
        return st.cancel_requested

    try:
        cancelled = await coro_factory(on_progress, cancel_check, db)
        log_obj = db.get(CollectionLog, log_id)
        if log_obj:
            log_obj.status        = "done"
            log_obj.finished_at   = datetime.now(timezone.utc)
            log_obj.records_saved = max(0, db.query(FinancialRecord).count() - baseline_records)
            if cancelled:
                log_obj.message = "ユーザーにより停止"
            db.commit()
    except Exception as e:
        log.error("収集ジョブエラー (log_id=%s): %s", log_id, e, exc_info=True)
        log_obj = db.get(CollectionLog, log_id)
        if log_obj:
            log_obj.status        = "error"
            log_obj.message       = error_msg
            log_obj.finished_at   = datetime.now(timezone.utc)
            log_obj.records_saved = max(0, db.query(FinancialRecord).count() - baseline_records)
            db.commit()
    finally:
        st.running          = False
        st.cancel_requested = False
        db.close()


async def _run_collection_bg(years: int, max_co: Optional[int], log_id: int, skip_existing: bool = False):
    async def coro(on_progress, cancel_check, _db):
        return await run_full_collection(
            _db, years, max_co, on_progress=on_progress,
            skip_existing=skip_existing, cancel_check=cancel_check,
        )
    await _run_bg_job(coro, log_id)


async def _run_smart_collection_bg(log_id: int, years: int):
    # モジュールトップでは循環インポートになるため関数内ローカルインポートで単一定義を参照
    from routers.collect import SMART_CHUNK_SIZE, SMART_FULL_THRESHOLD

    async def coro(on_progress, cancel_check, db):
        company_count = db.query(Company).count()
        st = jobs.state(_COLLECTION)
        if company_count >= SMART_FULL_THRESHOLD:
            st.append_log(f"[スマート判定] DB企業数={company_count}社 → 差分収集モード（過去{years}年）")
            return await run_full_collection(
                db, years, None, on_progress=on_progress,
                skip_existing=True, cancel_check=cancel_check,
            )
        elif company_count == 0:
            st.append_log(f"[スマート判定] DB企業数=0社 → 初回チャンク収集（先着{SMART_CHUNK_SIZE}社）")
            return await run_full_collection(
                db, years, SMART_CHUNK_SIZE, on_progress=on_progress,
                skip_existing=False, cancel_check=cancel_check,
            )
        else:
            chunk_no = (company_count // SMART_CHUNK_SIZE) + 1
            target   = chunk_no * SMART_CHUNK_SIZE
            st.append_log(
                f"[スマート判定] DB企業数={company_count}社 → "
                f"チャンク{chunk_no}（先着{target}社のうち未収集を処理）"
            )
            return await run_full_collection(
                db, years, target, on_progress=on_progress,
                skip_existing=True, cancel_check=cancel_check,
            )
    await _run_bg_job(coro, log_id, error_msg="スマート収集でエラーが発生しました（詳細はサーバーログを確認）")


# ── ルーターのインクルード ────────────────────────────────────────────────
# 注: routers/* は import api で共有状態を参照するため、
#     すべての定数・limiter・app・get_db の定義後にインポートする。

from routers import collect as _r_collect
from routers import market  as _r_market
from routers import analysis as _r_analysis
from routers import auth     as _r_auth
from routers import morning  as _r_morning
from routers import portfolio as _r_portfolio

app.include_router(_r_collect.router)
app.include_router(_r_market.router)
app.include_router(_r_analysis.router)
app.include_router(_r_auth.router)
app.include_router(_r_morning.router)
app.include_router(_r_portfolio.router)


# ── システム情報・HTML ページ配信 ──────────────────────────────────────────

@app.get("/api/system/info")
async def system_info():
    """環境フラグ。接続先（#481 B-1）も返し、common.js が**本番接続時に**バッジを出す。

    **どちらの DB を見ているかが分からないと古いスコアを最新と誤読する**（#438 と同型の
    静かな劣化）。#503 で正本がローカルへ移ったので、警告を出す向きも反転した——
    Supabase はローカル正本を毎晩写す閲覧用の写しで（ADR-0081）、そちらを見ているときに
    **最終同期の時刻**（`replica_synced_at`・JST の表示用文字列）を添えてバッジを出す。
    同期が止まれば時刻が古いまま残るので、「写しが古い」と「ローカルが古い」を切り分けられる。
    `db_label` はサーバ側で組み立てた表示用文字列で、接続文字列そのものは返さない。
    """
    info = db_target_info()
    synced = None
    if not info["db_is_local"]:
        from routers.morning import replica_synced_at   # routers は api を import するので遅延
        db = SessionLocal()
        try:
            synced = replica_synced_at(db)
        except Exception as e:      # noqa: BLE001 — バッジのために全画面の初期化を落とさない
            log.warning("最終同期の時刻を読めない: %s", e)
        finally:
            db.close()
    # 旗は writes_blocked の1本だけ出す。RENDER_LIGHT_MODE を並べると、画面が旗の抜けた
    # Render で古い方を見て押せるボタンを出しうる（#733）。
    return {"writes_blocked": writes_blocked(), **info, "replica_synced_at": synced}


@app.post("/heartbeat")
async def heartbeat():
    """ブラウザ生存通知（launch.py 経由起動時の自動停止判定用）。
    認証前の /login からも送信するため /api/ 外に置き、認証・CSRF を通過させる。"""
    _hb["last"] = _time.monotonic()
    return {"ok": True, "auto_shutdown": AUTO_SHUTDOWN}

_NO_CACHE = {"Cache-Control": "no-cache, no-store, must-revalidate"}

@app.get("/")
async def serve_dashboard():
    return FileResponse(BASE_DIR / "templates" / "dashboard.html", headers=_NO_CACHE)

@app.get("/morning")
async def serve_morning():
    """朝の推奨（読むだけ・Issue #423 子3）。計算は夜間バッチ側にあり本ページは表示のみ。"""
    return FileResponse(BASE_DIR / "templates" / "morning.html", headers=_NO_CACHE)

@app.get("/batches")
async def serve_batches():
    """ローカルバッチの状態（実行中・タイムライン・日中キュー・足跡）。読むだけ。"""
    return FileResponse(BASE_DIR / "templates" / "batches.html", headers=_NO_CACHE)

@app.get("/collection")
async def serve_collection():
    return FileResponse(BASE_DIR / "templates" / "collection.html", headers=_NO_CACHE)

@app.get("/analysis")
async def serve_analysis():
    return FileResponse(BASE_DIR / "templates" / "analysis.html", headers=_NO_CACHE)

@app.get("/models")
async def serve_models():
    return FileResponse(BASE_DIR / "templates" / "models.html", headers=_NO_CACHE)

@app.get("/guide")
async def serve_guide():
    return FileResponse(BASE_DIR / "templates" / "guide.html", headers=_NO_CACHE)

@app.get("/db")
async def serve_db_viewer():
    return FileResponse(BASE_DIR / "templates" / "db.html", headers=_NO_CACHE)

@app.get("/company")
async def serve_company_search():
    return FileResponse(BASE_DIR / "templates" / "company.html", headers=_NO_CACHE)

@app.get("/company/{edinet_code}")
async def serve_company(edinet_code: str):
    return FileResponse(BASE_DIR / "templates" / "company.html", headers=_NO_CACHE)

@app.get("/login")
async def serve_login():
    return FileResponse(BASE_DIR / "templates" / "login.html", headers=_NO_CACHE)
