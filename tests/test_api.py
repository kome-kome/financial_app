"""api.py のユニットテスト。

純粋関数（JST変換・edinet_code 検証・トークン署名/検証）と、DB 不要の軽量エンドポイント
（system/info・auth/status・auth/login dev-mode・edinet_code バリデーション 400）を検証。
DB 直結エンドポイント（/health 等は SessionLocal を直接使う）と SSE・収集系は対象外。
"""
import base64
import hashlib
import hmac
import os
import re
import sys
import time as _time
from datetime import datetime, date

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# import 時の APP_SECRET_KEY 未設定警告を避けるため、import 前にダミーを設定
os.environ.setdefault("APP_SECRET_KEY", "test-secret-key")

import api  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(api.app)


@pytest.fixture(autouse=True)
def _clear_overrides():
    """各テスト後に dependency_overrides を必ずクリア（状態汚染防止）。"""
    yield
    api.app.dependency_overrides.clear()


# ── 純粋関数 ─────────────────────────────────────────────────────────────────

class TestUtcToJstStr:
    def test_none_returns_none(self):
        assert api._utc_to_jst_str(None) is None

    def test_adds_9_hours_and_suffix(self):
        assert api._utc_to_jst_str(datetime(2023, 1, 1, 0, 0, 0)) == "2023-01-01 09:00:00 JST"


class TestEdinetCodeRegex:
    @pytest.mark.parametrize("code", ["E12345", "E123456"])
    def test_valid(self, code):
        assert api._EDINET_CODE_RE.match(code)

    @pytest.mark.parametrize("code", ["E1234", "E1234567", "e12345", "12345", "E12A45", ""])
    def test_invalid(self, code):
        assert api._EDINET_CODE_RE.match(code) is None


class TestToken:
    def test_roundtrip(self, monkeypatch):
        monkeypatch.setattr(api, "APP_PASSWORD", "secret-pw")
        token = api._create_token()
        assert api._verify_token(token) is True

    def test_rejects_tampered(self, monkeypatch):
        monkeypatch.setattr(api, "APP_PASSWORD", "secret-pw")
        token = api._create_token()
        assert api._verify_token(token + "AAAA") is False
        assert api._verify_token("not-valid-base64!!!") is False

    def test_rejects_expired(self, monkeypatch):
        monkeypatch.setattr(api, "APP_PASSWORD", "secret-pw")
        old_ts = str(int(_time.time()) - api._TOKEN_TTL - 10)
        sig = hmac.new(api.APP_SECRET_KEY.encode(), old_ts.encode(), hashlib.sha256).hexdigest()
        token = base64.urlsafe_b64encode(f"{old_ts}:{sig}".encode()).decode()
        assert api._verify_token(token) is False

    def test_devmode_accepts_anything(self, monkeypatch):
        monkeypatch.setattr(api, "APP_PASSWORD", "")
        assert api._verify_token("whatever") is True


# ── DB 不要の軽量エンドポイント（認証は APP_PASSWORD 未設定の dev モード）──────

class TestEndpoints:
    def test_system_info(self):
        r = client.get("/api/system/info")
        assert r.status_code == 200
        d = r.json()
        assert "writes_blocked" in d
        # 判定の源を1本にする（#733）。旗が抜けた Render で古い方を見る画面を作らせない。
        assert "render_light_mode" not in d

    def test_system_info_exposes_db_target(self):
        """接続先（#481 B-1）。common.js がこれを見てローカル接続時のバッジを出す。"""
        d = client.get("/api/system/info").json()
        assert d["db_target"] in ("prod", "local")
        assert isinstance(d["db_is_local"], bool)
        assert d["db_label"]

    @pytest.mark.parametrize("light, target, expected", [
        (False, "local", False),
        (True,  "local", True),    # render.yaml の旗
        (False, "prod",  True),    # 旗が反映されない Render・ローカルから prod へ繋いだ場合
    ])
    def test_system_info_exposes_writes_blocked(self, monkeypatch, light, target, expected):
        """collection.js が書き込み系ボタンを無効化する判定に使う（#733）。"""
        import database
        monkeypatch.setattr(api, "RENDER_LIGHT_MODE", light)
        monkeypatch.setattr(database, "DB_TARGET", target)
        d = client.get("/api/system/info").json()
        assert d["writes_blocked"] is expected

    def test_system_info_has_no_sync_time_on_local(self):
        """ローカル（正本）は写しではないので最終同期の時刻を持たない（DB も読まない）。"""
        d = client.get("/api/system/info").json()
        assert d["db_is_local"] is True
        assert d["replica_synced_at"] is None

    def test_system_info_exposes_the_last_sync_time_on_the_replica(self, monkeypatch, db):
        """Supabase（Render 用の写し）へ繋いでいるときは、写しの側に記録した最終同期を返す（ADR-0081）。

        common.js のバッジはこの値を出す（日付を直書きしていた #1328 の表示の置き換え）。
        """
        import database
        from database import REPLICA_SYNCED_AT_KEY, upsert_setting
        upsert_setting(db, REPLICA_SYNCED_AT_KEY, "2026-11-29T12:35:00+00:00")
        monkeypatch.setattr(database, "_is_local", False)
        monkeypatch.setattr(api, "SessionLocal", lambda: db)
        d = client.get("/api/system/info").json()
        assert d["db_is_local"] is False
        assert d["replica_synced_at"] == "2026-11-29 21:35:00 JST"

    def test_system_info_does_not_leak_the_connection_string(self):
        """ブラウザへ渡る値なので資格情報・ホストを含めない（表示用ラベルだけ返す）。"""
        d = client.get("/api/system/info").json()
        assert "://" not in d["db_label"] and "@" not in d["db_label"]

    def test_auth_status(self):
        r = client.get("/api/auth/status")
        assert r.status_code == 200
        assert r.json()["auth_required"] is False

    def test_auth_login_devmode(self):
        r = client.post("/api/auth/login", json={"password": "x"})
        assert r.status_code == 200
        d = r.json()
        # Cookie 認証移行後: dev モード（APP_PASSWORD 未設定）は token を返さず ok/dev_mode を返す
        assert d["ok"] is True and d.get("dev_mode") is True

    def test_refresh_invalid_edinet_code_returns_400(self):
        r = client.post("/api/collect/refresh/INVALID")
        assert r.status_code == 400


# ── /health（SessionLocal を直接呼ぶため monkeypatch で差し替え）──────────────

class TestHealth:
    def test_ok(self, monkeypatch):
        engine = create_engine("sqlite://")
        monkeypatch.setattr(api, "SessionLocal", sessionmaker(bind=engine))
        r = client.get("/health")
        assert r.status_code == 200
        assert r.json() == {"status": "ok", "db": "ok"}

    def test_degraded_on_db_error(self, monkeypatch):
        def boom():
            raise RuntimeError("db down")
        monkeypatch.setattr(api, "SessionLocal", boom)
        r = client.get("/health")
        assert r.status_code == 503
        assert r.json()["status"] == "degraded"


# ── DB-backed エンドポイント（get_db を SQLite fixture に差し替え）─────────────

# `_batch_status` の**本物**を import 時に1度だけ捕まえる（monkeypatch 後に読むと
# 差し替え済みの側が返り、包んだ `get` が捨てられる）。
from routers import market as _market  # noqa: E402

_ORIG_BATCH_STATUS = _market._batch_status


class TestStatsBatchFootprint:
    """ダッシュボードの「自動収集」は**足跡から描く**（#563）。

    以前ここは「GitHub Actions で毎日 03:00 JST」を緑ドット付きで固定表示しており、
    #503 で cron が止まった後もトップページが嘘をつき続けていた。静的な予定表を
    持たせない限り同じことが再発するので、`/api/stats` が実データを返すことを縛る。
    """

    @staticmethod
    def _stats(db, monkeypatch, ages_h: dict):
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        now = _dt.now(_tz.utc)
        store = {k: (now - _td(hours=h)).isoformat() if h is not None else None
                 for k, h in ages_h.items()}
        monkeypatch.setattr(
            _market, "_batch_status",
            lambda db_, get=None: _ORIG_BATCH_STATUS(
                db_, get=lambda _db, key: store.get(key)))
        api.app.dependency_overrides[api.get_db] = lambda: db
        r = client.get("/api/stats")
        assert r.status_code == 200
        return r.json()

    @staticmethod
    def _healthy(**over):
        base = {"nightly_last_run": 1.0, "nightly_last_success": 1.0,
                "monthly_last_run": 25 * 24, "monthly_last_success": 90 * 24,
                "watchdog_last_run": 20.0, "watchdog_last_success": 19.9}
        base.update(over)
        return base

    def test_stats_carries_the_batch_footprint(self, db, monkeypatch):
        b = self._stats(db, monkeypatch, self._healthy())["batch"]
        assert b["level"] == "fresh"
        night = next(r for r in b["rows"] if r["gates_verdict"])
        assert night["task_name"] == "financial_app-nightly"
        assert night["last_run"] and "JST" in night["last_run"]

    def test_a_stopped_batch_turns_the_dot_red(self, db, monkeypatch):
        """閾値は `/api/morning` と同じ（24h + 窓6h = 30h）＝ `batch_freshness` が両方へ配る。"""
        b = self._stats(db, monkeypatch, self._healthy(nightly_last_run=31.0))["batch"]
        assert b["level"] == "alert"
        night = next(r for r in b["rows"] if r["gates_verdict"])
        assert night["status"] == "stale"

    def test_a_broken_lookup_keeps_stats_alive(self, db, monkeypatch):
        """足跡を読めなくても統計表示は止めない（`/api/morning` と同じ作法）。"""
        def _boom(db_, key):
            raise RuntimeError("app_settings を読めない")

        monkeypatch.setattr(_market, "_batch_status",
                            lambda db_, get=None: _ORIG_BATCH_STATUS(db_, get=_boom))
        api.app.dependency_overrides[api.get_db] = lambda: db
        r = client.get("/api/stats")
        assert r.status_code == 200
        b = r.json()["batch"]
        assert (b["level"], b["rows"]) == ("unknown", [])
        # 読めないときこそ復旧手順が要る（#1212）
        assert b["url"].endswith("docs/DEPLOYMENT.md")

    def test_stats_batch_carries_the_runbook_url(self, db, monkeypatch):
        """収集画面とホームの「自動収集」が、遅れた行の隣へ復旧手順を出す（#1212）。

        URL は `/api/morning` と同じ定数（書き写すと片方だけ古くなる）。
        """
        from routers.morning import RUNBOOK_URL
        b = self._stats(db, monkeypatch, self._healthy(nightly_last_run=31.0))["batch"]
        assert b["url"] == RUNBOOK_URL
        assert b["url"].endswith("docs/DEPLOYMENT.md")

    def test_read_only_env_drops_the_runbook_and_says_why(self, db, monkeypatch):
        """閲覧専用の環境（Render 用の写し）では直し方を案内しない（#733・ADR-0081）。

        そこからは収集も夜間バッチも走らない。復旧手順を出すと「ここで直せ」と読まれるので、
        URL を外して理由の文（最終同期の時刻入り）を返す。判定（level）は変えない——古いものは古いと出す。
        """
        from routers.morning import NO_SYNC_RECORD, READ_ONLY_NOTE
        monkeypatch.setattr(api, "writes_blocked", lambda: True)
        body = self._stats(db, monkeypatch, self._healthy(nightly_last_run=31.0))
        assert body["read_only_note"] == READ_ONLY_NOTE.format(synced=NO_SYNC_RECORD)
        assert body["batch"]["url"] is None
        assert body["batch"]["level"] == "alert"

    def test_writable_env_keeps_the_runbook(self, db, monkeypatch):
        """ローカル（正本）では今までどおり復旧手順を返し、理由の文は返さない。"""
        from routers.morning import RUNBOOK_URL
        monkeypatch.setattr(api, "writes_blocked", lambda: False)
        body = self._stats(db, monkeypatch, self._healthy(nightly_last_run=31.0))
        assert body["read_only_note"] is None
        assert body["batch"]["url"] == RUNBOOK_URL


class TestStatsEndpoint:
    def test_counts_and_freshness(self, db, make_company, make_fin):
        db.add(make_company(edinet_code="E00001"))
        db.add(make_company(edinet_code="E00002", name="2社目"))
        db.add(make_fin(edinet_code="E00001", year=2023))
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        r = client.get("/api/stats")
        assert r.status_code == 200
        body = r.json()
        assert body["companies"] == 2
        assert body["records"] == 1
        assert body["latest_year"] == 2023
        assert "freshness" in body
        # 予測値（gap_ratio）が無いので 0（乖離分析はUIでロック）
        assert body["records_with_prediction"] == 0

    def test_records_with_prediction_counts_gap_ratio(self, db, make_fin):
        # 予測値は regression_results に保存される。gap_ratio 付きの件数をカウント（OLS実行済み判定）
        from database import RegressionResult
        db.add(make_fin(edinet_code="E00001", year=2023))
        db.add(RegressionResult(edinet_code="E00001", year=2023,
                                period_end=date(2023, 3, 31), gap_ratio=12.3))
        db.add(RegressionResult(edinet_code="E00002", year=2023,
                                period_end=date(2023, 3, 31), gap_ratio=None))
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        body = client.get("/api/stats").json()
        assert body["records_with_prediction"] == 1

    def test_latest_year_ignores_newer_h1(self, db, make_fin):
        """H1 だけの新しい年度を最新年度と読まない（#680）。

        12月期の H1（2026-06-30）は year=2026 を名乗るが、通期の最新は 2025。
        H1 を拾うと「年度遅れ」警告を H1 が覆い隠す。"""
        db.add(make_fin(edinet_code="E00001", year=2025, period_end="2025-12-31"))
        db.add(make_fin(edinet_code="E00001", year=2026, period_end="2026-06-30",
                        period_type="H1"))
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        body = client.get("/api/stats").json()
        assert body["latest_year"] == 2025
        assert body["latest_period_end"] == "2025-12-31"

    def test_price_asof_is_p50_not_max(self, db, make_company):
        """株価 as-of は p50 で判定する（max だけ新しいケースで警告が消えない・Issue #416）。"""
        from datetime import timedelta
        from database import StockPriceDaily
        old = (date.today() - timedelta(days=25)).isoformat()
        new = date.today().isoformat()
        for i in range(20):
            ec = f"E{i:05d}"
            db.add(make_company(edinet_code=ec))
            db.add(StockPriceDaily(edinet_code=ec, trade_date=old, close=100.0))
        db.add(make_company(edinet_code="E09999"))
        db.add(StockPriceDaily(edinet_code="E09999", trade_date=new, close=100.0))
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        body = client.get("/api/stats").json()
        assert body["price_asof_p50"] == old        # max（今日）ではない
        assert body["price_asof_max"] == new        # max は参考値としては返る
        assert body["price_freshness"] == "alert"
        assert body["price_n_stale_over_5d"] == 20


class TestHeavyPluginRenderBlock:
    def test_sector_ols_blocked_in_light_mode(self, db, monkeypatch):
        # Render 軽量モードでは重い回帰プラグインは 403（ローカル実行を促す）
        monkeypatch.setattr(api, "RENDER_LIGHT_MODE", True)
        api.app.dependency_overrides[api.get_db] = lambda: db
        r = client.post("/api/plugins/sector_ols/run", json={})
        assert r.status_code == 403

    def test_sector_ols_blocked_when_target_is_prod(self, db, monkeypatch):
        # 旗が反映されない Render（`RENDER` 検知で prod）でも止める＝sector_ols は
        # regression_results へ書くので、通すと断面へ書き込む（#733）
        import database
        monkeypatch.setattr(api, "RENDER_LIGHT_MODE", False)
        monkeypatch.setattr(database, "DB_TARGET", "prod")
        api.app.dependency_overrides[api.get_db] = lambda: db
        r = client.post("/api/plugins/sector_ols/run", json={})
        assert r.status_code == 403

    def test_sector_ols_not_blocked_when_not_light(self, db, monkeypatch):
        # 通常モードでは heavy ブロックは発火しない（データ無しで実行→400 になる）
        import database
        monkeypatch.setattr(api, "RENDER_LIGHT_MODE", False)
        monkeypatch.setattr(database, "DB_TARGET", "local")
        api.app.dependency_overrides[api.get_db] = lambda: db
        r = client.post("/api/plugins/sector_ols/run", json={})
        assert r.status_code != 403


class TestGapAnalysisDependency:
    """candidate4: depends_on の実行時強制を HTTP レイヤで検証（C1: 専用404 / 汎用400）。"""

    def test_gap_analysis_404_when_sector_ols_not_run(self, db):
        # 回帰未実行（regression_results 空）→ depends_on 未充足で 404
        api.app.dependency_overrides[api.get_db] = lambda: db
        r = client.get("/api/gap-analysis")
        assert r.status_code == 404
        # 画面は案内を足さず、この detail をそのまま出す（#1175）。次の一手がここに無いと利用者は迷う
        import plugins as plugin_registry
        label = plugin_registry.get_plugin("sector_ols").label
        assert r.json()["detail"] == f"先に「{label}」を実行してください"

    def test_gap_analysis_validation_error_is_not_the_dependency_hint(self, db):
        # 404 は入力の検証エラーにも使う。画面が「先に業種別OLS」を付け足すと原因と違う案内になっていた（#1175）
        from database import RegressionResult
        db.add(RegressionResult(edinet_code="E00001", year=2023, period_end=date(2023, 3, 31),
                                predicted_market_cap=1.0, gap_ratio=5.0, model="ols", sector="x"))
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        r = client.get("/api/gap-analysis?sort=sideways")
        assert r.status_code == 404
        assert "先に" not in r.json()["detail"]

    def test_run_plugin_400_when_dependency_unsatisfied(self, db):
        # 汎用 runner 経由は同じ前提条件未充足を 400 で返す
        api.app.dependency_overrides[api.get_db] = lambda: db
        assert client.post("/api/plugins/gap_analysis/run", json={}).status_code == 400

    def test_gap_analysis_200_empty_when_regression_exists_but_no_rows(self, db):
        # 回帰はある（depends_on 充足）が当該フィルタに該当行なし → 200・空結果（404 ではない）
        from database import RegressionResult
        db.add(RegressionResult(edinet_code="E00001", year=2023, period_end=date(2023, 3, 31),
                                predicted_market_cap=1.0, gap_ratio=5.0, model="ols", sector="x"))
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        r = client.get("/api/gap-analysis")
        assert r.status_code == 200
        assert r.json()["count"] == 0


class TestGapAnalysisQueryReachesThePlugin:
    """画面の条件が `/api/gap-analysis` を通ってプラグインまで届くこと。

    以前は endpoint が year・sort しか受けず、画面の「最低配当利回り」が黙って無視されていた
    （プラグイン単体のテストは通るので、endpoint の受け渡しを別に縛る）。"""

    @pytest.fixture
    def seeded(self, db, make_metric):
        from database import RegressionResult
        db.add(RegressionResult(edinet_code="E00001", year=2023, period_end=date(2023, 3, 31),
                                predicted_market_cap=1.0, gap_ratio=5.0, model="ols", sector="x"))
        db.add_all([
            make_metric(edinet_code="E00001", sec_code="1001", gap_ratio=10.0,
                        stock_price=100.0, div_yield=4.0),
            make_metric(edinet_code="E00002", sec_code="1002", gap_ratio=20.0,
                        stock_price=100.0, div_yield=1.0),
        ])
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        yield
        api.app.dependency_overrides.clear()

    def test_min_div_yield_filters(self, seeded):
        r = client.get("/api/gap-analysis?min_div_yield=3")
        assert r.status_code == 200
        assert [x["edinet_code"] for x in r.json()["results"]] == ["E00001"]

    def test_no_query_uses_the_schema_defaults(self, seeded):
        # 既定（sort=desc・配当で絞らない）。endpoint が独自の既定値を持たない
        r = client.get("/api/gap-analysis")
        assert [x["edinet_code"] for x in r.json()["results"]] == ["E00002", "E00001"]

    def test_sort_and_year_pass_through(self, seeded):
        assert [x["edinet_code"] for x in
                client.get("/api/gap-analysis?sort=asc").json()["results"]] == ["E00001", "E00002"]
        assert client.get("/api/gap-analysis?year=1999").json()["count"] == 0


class TestBacktestEndpoint:
    """candidate3: backtest 抽出後のエンドポイント配線（routing→backtest.run 委譲）を検証。"""

    def test_validation_rejects_bad_months_ago(self, db):
        api.app.dependency_overrides[api.get_db] = lambda: db
        assert client.get("/api/backtest", params={"months_ago": 0}).status_code == 400

    def test_returns_no_data_on_empty_db(self, db):
        api.app.dependency_overrides[api.get_db] = lambda: db
        r = client.get("/api/backtest")
        assert r.status_code == 200
        assert r.json()["total_candidates"] == 0

    @staticmethod
    def _bar_at_start(make_weekly, ec="E00001"):
        """開始日（既定の months_ago=6）の 3 日前の週次の終値。開始日に買えた社だけが候補になる（#1242）。"""
        from datetime import timedelta
        return make_weekly(edinet_code=ec, trade_date=(date.today() - timedelta(days=6 * 30 + 3)).isoformat())

    def test_scores_via_financial_metric(self, db, make_metric, make_weekly):
        # 旧バグ（FinancialRecord 引きで常に空）の HTTP レイヤ回帰。backtest は本番と同じく
        # 被覆率 0.5 未満の社を採点しない（#745）ので、バランス型の重み 5.1 のうち 3.6 に値を入れる
        db.add(make_metric(edinet_code="E00001", year=2020, period_end="2020-03-31",
                           market_cap=10000.0, z_roe=2.0, z_op_margin=1.0,
                           z_revenue=0.5, z_cf_ratio=0.5))
        db.add(self._bar_at_start(make_weekly))
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        r = client.get("/api/backtest")
        assert r.status_code == 200
        assert r.json()["total_candidates"] == 1

    def test_rejects_unknown_source(self, db):
        api.app.dependency_overrides[api.get_db] = lambda: db
        assert client.get("/api/backtest", params={"source": "nope"}).status_code == 400

    def test_valuation_source_passes_through(self, db, make_metric, make_weekly, monkeypatch):
        # source=valuation: gap_ratio を持つ銘柄のみ候補化（HTTP レイヤ）。gap は開始日 1 日分の回帰で
        # 作り直す（#1248）ので、回帰そのもの（tests/test_sector_gap_asof.py）はここでは差し替える
        import sector_gap_asof
        monkeypatch.setattr(sector_gap_asof, "gaps_on",
                            lambda _db, closes, _d: ({(ec, 2020): 15.0 for ec in closes},
                                                     {"n_universe": len(closes), "n_gap": len(closes)}))
        db.add(make_metric(edinet_code="E00001", year=2020, period_end="2020-03-31",
                           gap_ratio=15.0, div_yield=2.0))
        db.add(self._bar_at_start(make_weekly))
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        r = client.get("/api/backtest", params={"source": "valuation"})
        assert r.status_code == 200
        body = r.json()
        assert body["source"] == "valuation"
        assert body["total_candidates"] == 1
        assert body["asof_valuation"] is True
        assert body["asof_gap"] == {"n_universe": 1, "n_gap": 1}


class TestCompaniesEndpoint:
    def test_list_and_filters(self, db, make_company):
        db.add(make_company(edinet_code="E00001", name="トヨタ自動車", industry="輸送用機器"))
        db.add(make_company(edinet_code="E00002", name="ソニーグループ", industry="電気機器"))
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        assert client.get("/api/companies").json()["total"] == 2
        q = client.get("/api/companies", params={"q": "トヨタ"}).json()
        assert [i["name"] for i in q["items"]] == ["トヨタ自動車"]
        ind = client.get("/api/companies", params={"industry": "電気機器"}).json()
        assert [i["edinet_code"] for i in ind["items"]] == ["E00002"]

    def test_active_only_excludes_delisted(self, db, make_company):
        """同業比較は上場中の社だけを並べる（#797）。既定（active_only なし）は従来どおり全社。"""
        db.add(make_company(edinet_code="E00001", sec_code="1001", industry="電気機器"))
        db.add(make_company(edinet_code="E00002", sec_code="1002", industry="電気機器",
                            is_active=False))
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        everyone = client.get("/api/companies", params={"industry": "電気機器"}).json()
        assert everyone["total"] == 2
        active = client.get("/api/companies",
                            params={"industry": "電気機器", "active_only": "true"}).json()
        assert active["total"] == 1
        assert [i["edinet_code"] for i in active["items"]] == ["E00001"]

    def test_limit_out_of_range_returns_400(self, db):
        api.app.dependency_overrides[api.get_db] = lambda: db
        assert client.get("/api/companies", params={"limit": 0}).status_code == 400
        assert client.get("/api/companies", params={"limit": 501}).status_code == 400
        assert client.get("/api/companies", params={"limit": 100000000}).status_code == 400

    def test_negative_offset_returns_400(self, db):
        api.app.dependency_overrides[api.get_db] = lambda: db
        assert client.get("/api/companies", params={"offset": -1}).status_code == 400

    def test_valid_limit_and_offset_returns_200(self, db, make_company):
        db.add(make_company(edinet_code="E00001", name="テスト", industry="情報"))
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        assert client.get("/api/companies", params={"limit": 1, "offset": 0}).status_code == 200
        assert client.get("/api/companies", params={"limit": 500, "offset": 0}).status_code == 200

    def test_include_latest_survives_newer_h1(self, db, make_company, make_fin, make_metric):
        """H1 だけの新しい年度があっても latest は通期の最新行を返す（#680）。

        最新年度を期種で絞らないと max(year)=2026（H1）が選ばれ、annual 限定の
        financial_metrics と year で JOIN できず latest が NULL になる。同業比較は
        latest の無い社を黙って除外するので、エラーにならず表から消える。"""
        db.add(make_company(edinet_code="E00001"))
        db.add(make_fin(edinet_code="E00001", year=2025, period_end="2025-12-31"))
        db.add(make_fin(edinet_code="E00001", year=2026, period_end="2026-06-30",
                        period_type="H1"))
        db.add(make_metric(edinet_code="E00001", year=2025, period_end="2025-12-31"))
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        items = client.get("/api/companies", params={"include_latest": "true"}).json()["items"]
        assert items[0]["latest"] is not None
        assert items[0]["latest"]["year"] == 2025

    def test_static_js_literal_limits_within_api_bound(self):
        """画面 JS が `/api/companies` へ直書きする limit は API の上限以下（#803）。

        `collection.js` は `limit=9999` のまま #254 の上限検証に掛かり、毎回 400 を
        `catch(e){}` が捨てて業種プルダウンが黙って空になっていた。呼ぶ側と検証する側が
        ずれても失敗として現れないので、ここで照合する。`${dbLimit}` のような変数経由は
        拾えない（対象はリテラルだけ）。"""
        from routers.market import COMPANIES_LIMIT_MAX
        js_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                              "static", "js")
        pat = re.compile(r"/api/companies\?[^'\"`]*?\blimit=(\d+)")
        found = []
        for fname in sorted(os.listdir(js_dir)):
            if not fname.endswith(".js"):
                continue
            with open(os.path.join(js_dir, fname), encoding="utf-8") as f:
                found += [(fname, int(m)) for m in pat.findall(f.read())]
        # 何も拾えないまま通る照合にしない（正規表現が壊れても緑になる）。
        assert found, "static/js から /api/companies の limit を1件も拾えなかった"
        over = [(f, n) for f, n in found if not 1 <= n <= COMPANIES_LIMIT_MAX]
        assert not over, f"API の上限 {COMPANIES_LIMIT_MAX} を超える limit: {over}"


class TestIndustriesEndpoint:
    def test_distinct_sorted_and_skips_blank(self, db, make_company):
        """重複なし・空欄（None / ""）除外・昇順（#803）。"""
        db.add(make_company(edinet_code="E00001", sec_code="1001", industry="電気機器"))
        db.add(make_company(edinet_code="E00002", sec_code="1002", industry="輸送用機器"))
        db.add(make_company(edinet_code="E00003", sec_code="1003", industry="電気機器"))
        db.add(make_company(edinet_code="E00004", sec_code="1004", industry=None))
        db.add(make_company(edinet_code="E00005", sec_code="1005", industry=""))
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        r = client.get("/api/industries")
        assert r.status_code == 200
        assert r.json()["items"] == sorted(["電気機器", "輸送用機器"])

    def test_includes_delisted(self, db, make_company):
        """廃止社の業種も並べる（DB ブラウザは廃止社も出し、スクリーニングは含められる）。"""
        db.add(make_company(edinet_code="E00001", sec_code="1001", industry="銀行業",
                            is_active=False))
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        assert client.get("/api/industries").json()["items"] == ["銀行業"]

    def test_empty(self, db):
        api.app.dependency_overrides[api.get_db] = lambda: db
        assert client.get("/api/industries").json() == {"items": []}


class TestEdinetCoverageEndpoint:
    def test_year_coverage_counts_annual_only(self, db, make_company, make_fin):
        """年度別カバレッジは通期の年度で数える（H1 だけの年度を出さない・#680）。"""
        db.add(make_company(edinet_code="E00001"))
        db.add(make_fin(edinet_code="E00001", year=2025, period_end="2025-12-31"))
        db.add(make_fin(edinet_code="E00001", year=2026, period_end="2026-06-30",
                        period_type="H1"))
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        body = client.get("/api/collect/edinet-coverage").json()
        assert body["year_coverage"] == [{"year": 2025, "count": 1}]
        assert body["with_records"] == 1


class TestFinancialsEndpoint:
    def test_returns_records_year_ascending(self, db, make_metric):
        # get_financials は financial_metrics（読み取りモデル）を参照する
        db.add(make_metric(edinet_code="E00001", year=2022, period_end="2022-03-31"))
        db.add(make_metric(edinet_code="E00001", year=2023, period_end="2023-03-31"))
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        r = client.get("/api/financials/E00001")
        assert r.status_code == 200
        body = r.json()
        assert body["edinet_code"] == "E00001"
        assert [rec["year"] for rec in body["records"]] == [2022, 2023]

    def test_404_when_missing(self, db):
        api.app.dependency_overrides[api.get_db] = lambda: db
        assert client.get("/api/financials/E99999").status_code == 404

    def test_400_when_invalid_edinet_code(self, db):
        api.app.dependency_overrides[api.get_db] = lambda: db
        assert client.get("/api/financials/INVALID").status_code == 400


class TestStockHistoryEndpoint:
    def test_returns_rows_date_ascending(self, db, make_price):
        # DB からは trade_date 降順で取得し、reversed で昇順に整列して返す
        db.add(make_price(edinet_code="E00001", trade_date="2023-01-04", close=1000.0))
        db.add(make_price(edinet_code="E00001", trade_date="2023-01-05", close=1010.0))
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        r = client.get("/api/stock/history/E00001")
        assert r.status_code == 200
        rows = r.json()
        assert [row["trade_date"] for row in rows] == ["2023-01-04", "2023-01-05"]

    def test_400_when_invalid_edinet_code(self, db):
        api.app.dependency_overrides[api.get_db] = lambda: db
        assert client.get("/api/stock/history/INVALID").status_code == 400

    def test_400_when_days_out_of_range(self, db):
        api.app.dependency_overrides[api.get_db] = lambda: db
        assert client.get("/api/stock/history/E00001", params={"days": 0}).status_code == 400
        assert client.get("/api/stock/history/E00001", params={"days": 99999}).status_code == 400


class TestCollectStatusEndpoint:
    def test_recent_jobs(self, db):
        from database import CollectionLog
        db.add(CollectionLog(job_type="full", status="done",
                             companies_processed=10, records_saved=50))
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        r = client.get("/api/collect/status")
        assert r.status_code == 200
        body = r.json()
        assert body["running"] is False
        assert len(body["recent_jobs"]) == 1
        assert body["recent_jobs"][0]["status"] == "done"


class TestScreenEndpoint:
    """#74: /api/screen フィルタ条件の統合テスト。"""

    def _setup(self, db, make_fin, make_metric, rows):
        """FinancialRecord + FinancialMetric を同一 edinet_code/year でペア挿入。"""
        for kw in rows:
            db.add(make_fin(edinet_code=kw["edinet_code"], year=kw.get("year", 2023)))
            db.add(make_metric(**kw))
        db.commit()

    def test_no_filter_returns_all(self, db, make_fin, make_metric):
        self._setup(db, make_fin, make_metric, [
            {"edinet_code": "E00001", "year": 2023, "roe": 0.15},
            {"edinet_code": "E00002", "year": 2023, "roe": 0.08},
        ])
        api.app.dependency_overrides[api.get_db] = lambda: db
        r = client.post("/api/screen", json={})
        assert r.status_code == 200
        assert r.json()["count"] == 2

    def test_combined_filters_industry_and_roe(self, db, make_fin, make_metric):
        self._setup(db, make_fin, make_metric, [
            {"edinet_code": "E00001", "year": 2023, "industry": "情報・通信業", "roe": 0.20},
            {"edinet_code": "E00002", "year": 2023, "industry": "銀行業", "roe": 0.20},
        ])
        api.app.dependency_overrides[api.get_db] = lambda: db
        r = client.post("/api/screen", json={"min_roe": 0.15, "industry": "情報・通信業"})
        assert r.status_code == 200
        body = r.json()
        assert body["count"] == 1
        assert body["results"][0]["edinet_code"] == "E00001"

    def test_market_filter_reads_companies_market(self, db, make_fin, make_metric, make_company):
        """市場は companies.market で絞る（#1015）。VIEW の market（年度の行）は常に NULL で、
        以前はそれで絞っていたので市場を指定すると黙って 0 件になっていた。"""
        self._setup(db, make_fin, make_metric, [
            {"edinet_code": "E00001", "year": 2023},
            {"edinet_code": "E00002", "year": 2023},
        ])
        db.add_all([make_company(edinet_code="E00001", sec_code="1001"),
                    make_company(edinet_code="E00002", sec_code="1002")])
        db.commit()
        from database import Company
        db.query(Company).filter(Company.edinet_code == "E00001").update({"market": "プライム"})
        db.query(Company).filter(Company.edinet_code == "E00002").update({"market": "グロース"})
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        r = client.post("/api/screen", json={"market": "プライム"})
        assert r.status_code == 200
        assert [x["edinet_code"] for x in r.json()["results"]] == ["E00001"]

    def test_no_match_returns_empty(self, db, make_fin, make_metric):
        self._setup(db, make_fin, make_metric, [
            {"edinet_code": "E00001", "year": 2023, "roe": 0.05},
        ])
        api.app.dependency_overrides[api.get_db] = lambda: db
        r = client.post("/api/screen", json={"min_roe": 999.0})
        assert r.status_code == 200
        assert r.json()["count"] == 0

    def test_returns_every_match_not_the_largest_500(self, db, make_fin, make_metric):
        """該当する全社を返し、件数も総数にする（#1542）。以前は時価総額の大きい 500 社で切り、件数も 500 と
        返していた。画面は受け取った社だけを並べ替えるので、切ると PER の低い順の 1 位が黙って消える。"""
        self._setup(db, make_fin, make_metric, [
            {"edinet_code": f"E{i:05d}", "market_cap": 1000.0 - i, "per": 1000.0 - i} for i in range(501)])
        api.app.dependency_overrides[api.get_db] = lambda: db
        r = client.post("/api/screen", json={"max_per": 1000.0})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["count"] == len(body["results"]) == 501
        # 時価総額が最も小さい社が、PER の低い順の 1 位
        assert min(body["results"], key=lambda x: x["per"])["edinet_code"] == "E00500"
        assert set(body["results"][0]) == set(_market.SCREEN_COLUMNS), "画面が読む列だけを返す"

    def test_invalid_condition_type_returns_422(self, db):
        api.app.dependency_overrides[api.get_db] = lambda: db
        assert client.post("/api/screen", json={"max_per": "not_a_number"}).status_code == 422

    def test_excludes_delisted_by_default(self, db, make_fin, make_metric):
        """廃止社は廃止前の古い財務のまま並ぶので既定で外す（#801）。NULL（旧データ）は残す。"""
        self._setup(db, make_fin, make_metric, [
            {"edinet_code": "E00001", "is_active": True},
            {"edinet_code": "E00002", "is_active": False},
            {"edinet_code": "E00003", "is_active": None},
        ])
        api.app.dependency_overrides[api.get_db] = lambda: db
        body = client.post("/api/screen", json={}).json()
        assert {r["edinet_code"] for r in body["results"]} == {"E00001", "E00003"}

    def test_include_delisted_returns_them_flagged(self, db, make_fin, make_metric):
        """含めたときは画面が見分けられるよう is_active=false が付いて返る。"""
        self._setup(db, make_fin, make_metric, [
            {"edinet_code": "E00001", "is_active": True},
            {"edinet_code": "E00002", "is_active": False},
        ])
        api.app.dependency_overrides[api.get_db] = lambda: db
        body = client.post("/api/screen", json={"include_delisted": True}).json()
        flags = {r["edinet_code"]: r["is_active"] for r in body["results"]}
        assert flags == {"E00001": True, "E00002": False}

    def test_orders_by_market_cap(self, db, make_fin, make_metric):
        """時価総額の降順（NULL は最後・同値は edinet_code）で返す（#801）。並べ替える前の表の順になる。"""
        self._setup(db, make_fin, make_metric, [
            {"edinet_code": "E00001", "market_cap": 10.0},
            {"edinet_code": "E00002", "market_cap": None},
            {"edinet_code": "E00003", "market_cap": 300.0},
            {"edinet_code": "E00004", "market_cap": 200.0},
            {"edinet_code": "E00005", "market_cap": 200.0},
        ])
        api.app.dependency_overrides[api.get_db] = lambda: db
        codes = [r["edinet_code"] for r in client.post("/api/screen", json={}).json()["results"]]
        assert codes == ["E00003", "E00004", "E00005", "E00001", "E00002"]


class TestPeersEndpoint:
    """#801: 同業比較は業種の全件で並べ、上位と表示中の社の順位・母数をサーバーが返す。"""

    IND = "情報・通信業"

    def _add(self, db, make_company, make_fin, make_metric, ec, market_cap, *,
             industry=IND, is_active=True, with_fin=True):
        db.add(make_company(edinet_code=ec, sec_code=ec[-4:], name=f"社{ec}",
                            industry=industry, is_active=is_active))
        if with_fin:
            db.add(make_fin(edinet_code=ec, year=2025, period_end="2025-03-31"))
            db.add(make_metric(edinet_code=ec, year=2025, period_end="2025-03-31",
                               industry=industry, market_cap=market_cap))

    def _seed(self, db, make_company, make_fin, make_metric):
        # 業種内の上場中で財務を持つ社は4社。母数に入らない社を3種類混ぜる
        for ec, mc in (("E00001", 100.0), ("E00002", 400.0), ("E00003", None), ("E00004", 250.0)):
            self._add(db, make_company, make_fin, make_metric, ec, mc)
        self._add(db, make_company, make_fin, make_metric, "E00009", 9999.0, is_active=False)
        self._add(db, make_company, make_fin, make_metric, "E00008", 5000.0, industry="銀行業")
        self._add(db, make_company, make_fin, make_metric, "E00007", None, with_fin=False)
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db

    def test_ranks_whole_industry_and_counts_listed_with_financials(
            self, db, make_company, make_fin, make_metric):
        self._seed(db, make_company, make_fin, make_metric)
        body = client.get("/api/peers", params={"industry": self.IND, "code": "E00004"}).json()
        assert body["total"] == 4
        assert body["rank"] == 2
        assert [(i["edinet_code"], i["rank"]) for i in body["items"]] == [
            ("E00002", 1), ("E00004", 2), ("E00001", 3), ("E00003", 4)]
        assert body["items"][0]["latest"]["val"]["market_cap"] == 400.0
        assert body["items"][0]["name"] == "社E00002"

    def test_code_outside_top_is_appended_with_its_rank(
            self, db, make_company, make_fin, make_metric):
        self._seed(db, make_company, make_fin, make_metric)
        body = client.get("/api/peers", params={"industry": self.IND, "code": "E00003",
                                                "top": 2}).json()
        assert body["total"] == 4
        assert body["rank"] == 4
        assert [(i["edinet_code"], i["rank"]) for i in body["items"]] == [
            ("E00002", 1), ("E00004", 2), ("E00003", 4)]

    def test_delisted_code_has_no_rank(self, db, make_company, make_fin, make_metric):
        """廃止社のページは母集団に居ない＝順位を出さない（旧「第(M+1)位」をやめる）。"""
        self._seed(db, make_company, make_fin, make_metric)
        body = client.get("/api/peers", params={"industry": self.IND, "code": "E00009"}).json()
        assert body["rank"] is None
        assert "E00009" not in {i["edinet_code"] for i in body["items"]}
        assert body["total"] == 4

    def test_uses_latest_annual_even_with_newer_h1(self, db, make_company, make_fin, make_metric):
        """H1 だけの新しい年度があっても通期の最新行で並べる（#680 と同じ罠）。"""
        self._add(db, make_company, make_fin, make_metric, "E00001", 100.0)
        db.add(make_fin(edinet_code="E00001", year=2026, period_end="2025-09-30",
                        period_type="H1"))
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        body = client.get("/api/peers", params={"industry": self.IND, "code": "E00001"}).json()
        assert body["total"] == 1
        assert body["items"][0]["latest"]["year"] == 2025

    def test_two_annual_rows_in_one_year_count_once(self, db, make_company, make_fin, make_metric):
        """決算期変更で同じ年度に通期行が2本ある社は1社に数え、period_end の新しい方を採る。"""
        self._add(db, make_company, make_fin, make_metric, "E00001", 100.0)
        db.add(make_fin(edinet_code="E00001", year=2025, period_end="2025-12-31"))
        db.add(make_metric(edinet_code="E00001", year=2025, period_end="2025-12-31",
                           market_cap=300.0))
        self._add(db, make_company, make_fin, make_metric, "E00002", 200.0)
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        body = client.get("/api/peers", params={"industry": self.IND}).json()
        assert body["total"] == 2
        assert [i["edinet_code"] for i in body["items"]] == ["E00001", "E00002"]
        assert body["items"][0]["latest"]["period_end"] == "2025-12-31"
        assert body["rank"] is None

    def test_invalid_params_return_400(self, db):
        api.app.dependency_overrides[api.get_db] = lambda: db
        assert client.get("/api/peers", params={"industry": ""}).status_code == 400
        assert client.get("/api/peers", params={"industry": self.IND,
                                                "code": "INVALID"}).status_code == 400
        assert client.get("/api/peers", params={"industry": self.IND, "top": 0}).status_code == 400
        assert client.get("/api/peers", params={"industry": self.IND, "top": 51}).status_code == 400
        assert client.get("/api/peers").status_code == 422
