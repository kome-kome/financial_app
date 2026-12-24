"""朝ダッシュボード API（routers/morning.py・Issue #423 子3）のテスト。

守るのは5点:
  1. 鮮度ブロック（`BLOCKS`）と総合判定が**必ず**返ること
  2. 何かが古いとき総合判定が悪化し、理由が人間の言葉で並ぶこと。強さは**売買候補への効き方**で決まること（ADR-0091）
  3. 実際の売買を見直す時期か（`review`）が、日本時間の今日で返ること
  4. **古くても一覧は返す**こと（隠すと別経路で古い値を見に行くだけ）。
     代わりに総合判定の赤で「この候補で発注しない」を明示する
  5. 学習・再計算をしないこと（heavy プラグインを呼ばない＝Render Free で動く）
"""
import os
import sys
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("APP_SECRET_KEY", "test-secret-key")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import api  # noqa: E402
import database  # noqa: E402
from database import RegressionResult  # noqa: E402
from routers import morning as _mor  # noqa: E402

client = TestClient(api.app)

# 鮮度のブロック。price だけは復旧の導線（url・command）を持たない
BLOCKS = ("batch", "price", "mu", "mu_gbdt", "sell_key", "macro", "gap_ratio")
RECOVERABLE = tuple(b for b in BLOCKS if b != "price")

TODAY = date(2027, 1, 15)      # 金曜。見直しの時期の外


@pytest.fixture(autouse=True)
def _override_db(db):
    api.app.dependency_overrides[api.get_db] = lambda: db
    yield
    api.app.dependency_overrides.clear()


def _seed_gap(db, *, age_days: int, n: int = 3):
    computed = datetime.now(timezone.utc) - timedelta(days=age_days)
    for i in range(1, n + 1):
        db.add(RegressionResult(
            edinet_code=f"E{i:05d}", year=2026, period_end=date(2026, 3, 31),
            sector="情報・通信業", model="ridge",
            predicted_market_cap=1000.0, gap_ratio=0.1 * i,
            computed_at=computed,
        ))
    db.commit()


def _seed_mu(db, source: str, day, n: int = 3):
    """買い候補の予測を入れる（`day` が None なら、日付の記録が無い行）。"""
    replace = {"macro_enet": database.replace_macro_enet_scores,
               "macro_gbdt": database.replace_macro_gbdt_scores}[source]
    iso = day.isoformat() if day else None
    replace(db, [{"edinet_code": f"E{i:05d}", "mu": 0.1 * i, "r1_prime": None} for i in range(1, n + 1)], iso, iso, 0)


def _seed_s2(db, day, n: int = 3):
    database.replace_sell_quantile_scores(
        db, [{"edinet_code": f"E{i:05d}", "q20": -0.1 * i} for i in range(1, n + 1)], day.isoformat())


def _bdays_before(day: date, n: int) -> date:
    while n:
        day -= timedelta(days=1)
        n -= day.weekday() < 5
    return day


def _blocks(**levels) -> dict:
    """全部新しい鮮度ブロック。`mu="alert"` のように、確かめたいものだけ変える。"""
    return {k: {"level": levels.get(k, "fresh")} for k in BLOCKS}


@pytest.fixture
def healthy(db, monkeypatch):
    """売買候補の元データがすべて新しい朝。1 つだけ古くして、総合判定への効き方を見る。

    予測の 3 本と乖離率は DB に入れる。株価・マクロ・足跡は、ここでは中身を試さないので「新しい」を返させる。
    「今日」は固定する（CI の時計は UTC で、日本の朝 9 時までは前の日になる）。
    """
    async def _recommend(_plugin, _raw, _db):
        return {"count": 0, "results": [], "price_freshness": {"level": "fresh"}}

    monkeypatch.setattr("routers.morning.plugin_registry.execute_plugin", _recommend)
    monkeypatch.setattr(_mor, "_macro_block", lambda _db: {"level": "fresh", "worst": []})
    monkeypatch.setattr(_mor, "_batch_block", lambda _db: {"level": "fresh", "rows": []})
    monkeypatch.setattr(_mor, "_today", lambda: TODAY)
    for source in ("macro_enet", "macro_gbdt"):
        _seed_mu(db, source, TODAY)
    _seed_s2(db, TODAY)
    _seed_gap(db, age_days=0)


class TestFreshnessBlock:
    def test_always_returns_the_blocks_and_the_review_window(self):
        r = client.get("/api/morning")
        assert r.status_code == 200
        body = r.json()
        assert set(body["freshness"]) == {*BLOCKS, "overall_verdict", "reasons", "runbook_url", "read_only_note"}
        assert set(body["review"]) == {"open", "start", "end"}

    def test_empty_db_is_red(self):
        """空DBでも 500 にせず「発注しない」を明示する。"""
        body = client.get("/api/morning").json()
        assert body["freshness"]["overall_verdict"] == "alert"
        assert body["recommend"]["count"] == 0

    def test_fresh_gap_ratio_is_not_flagged(self, db):
        _seed_gap(db, age_days=0)
        gap = client.get("/api/morning").json()["freshness"]["gap_ratio"]
        assert gap["level"] == "fresh"
        assert gap["n_rows"] == 3
        assert gap["age_days"] == 0

    def test_stale_gap_ratio_has_a_reason(self, db):
        _seed_gap(db, age_days=30)
        f = client.get("/api/morning").json()["freshness"]
        assert f["gap_ratio"]["level"] == "alert"
        assert any(s.startswith("乖離率") for s in f["reasons"])

    def test_missing_gap_ratio_reports_empty(self):
        gap = client.get("/api/morning").json()["freshness"]["gap_ratio"]
        assert gap["level"] == "empty"
        assert gap["n_rows"] == 0

    def test_mu_block_reports_source_even_when_absent(self):
        mu = client.get("/api/morning").json()["freshness"]["mu"]
        assert mu["source"] == "macro_enet"
        assert mu["level"] == "empty"
        assert mu["snapshot_date"] is None

    def test_watches_the_models_used_for_buying(self):
        """判定が見るのは買い候補の 2 本で固定。URL で別のモデルに替えられると、買わないモデルの古さで赤になる。"""
        from plugins.sell_ranking import BUY_SOURCES
        f = client.get("/api/morning?mu_source=macro_risk_return").json()["freshness"]
        assert [f["mu"]["source"], f["mu_gbdt"]["source"]] == list(BUY_SOURCES)

    def test_reports_the_age_of_the_prediction(self, db, monkeypatch):
        monkeypatch.setattr(_mor, "_today", lambda: TODAY)
        database.replace_macro_enet_scores(db, [{"edinet_code": "E00001", "mu": 0.1, "r1_prime": None}],
                                           "2027-01-14", "2026-12-18", 3)
        mu = client.get("/api/morning").json()["freshness"]["mu"]
        assert (mu["level"], mu["snapshot_date"], mu["age_bdays"]) == ("fresh", "2027-01-14", 1)
        assert (mu["snapshot_date_min"], mu["n_stale"]) == ("2026-12-18", 3)

    @pytest.mark.parametrize("source, key, label", [
        ("macro_enet", "mu", "M-6"), ("macro_gbdt", "mu_gbdt", "M-2")])
    def test_a_prediction_without_a_date_is_unknown_not_empty(self, db, source, key, label):
        """予測はあるのに日付の記録が無い回を「まだ無い」と出さない（#781）。直す場所が違う。"""
        _seed_mu(db, source, None)
        f = client.get("/api/morning").json()["freshness"]
        assert f[key]["level"] == "unknown" and f[key]["snapshot_date"] is None
        reason, = [s for s in f["reasons"] if s.startswith(f"{label} の予測")]
        assert "日付が分かりません" in reason and "まだありません" not in reason

    def test_each_block_points_at_the_local_runbook(self, db):
        """#503 で駆動がローカルへ移った。**停止済みの GHA へ誘導しない**（#561）。

        以前はここが `actions/workflows/*.yml` を指しており、cron が全て止まった後も
        リンクだけが残って「押すともう動いていないページに着く」状態だった。
        """
        _seed_gap(db, age_days=30)
        f = client.get("/api/morning").json()["freshness"]
        for block in RECOVERABLE:
            assert f[block]["url"].endswith("docs/DEPLOYMENT.md"), block
            assert "actions/workflows" not in f[block]["url"], block
        assert f["runbook_url"].endswith("docs/DEPLOYMENT.md")
        # 手で回すコマンドが画面から読める（DEPLOYMENT.md を開かずとも打てる）
        assert f["gap_ratio"]["command"] == "./run_nightly.ps1"
        assert f["gap_ratio"]["driver"] == "local:scripts/run_nightly.py"
        assert f["read_only_note"] is None


class TestReadOnlyEnvironment:
    """閲覧専用の環境（Render＝毎晩ローカル正本を写す Supabase・ADR-0081）では直し方を案内しない。

    そこからは収集も夜間バッチも走らない（#733）。復旧手順のリンクと手で回すコマンドを出すと
    「ここで直せ」と読まれる。判定と一覧は変えず、導線だけを外して
    理由の先頭で「写しであること」と最終同期の時刻を言う。
    """

    def test_drops_every_recovery_path_and_explains_first(self, db, monkeypatch):
        monkeypatch.setattr(api, "writes_blocked", lambda: True)
        _seed_gap(db, age_days=30)
        f = client.get("/api/morning").json()["freshness"]
        expected = _mor.READ_ONLY_NOTE.format(synced=_mor.NO_SYNC_RECORD)
        assert f["read_only_note"] == expected
        assert f["runbook_url"] is None
        for block in RECOVERABLE:
            assert f[block]["url"] is None, block
            assert f[block]["command"] is None, block
        assert f["reasons"][0] == expected
        # 元の理由は消さない（何が古いかは事実として出す）
        assert any(s.startswith("乖離率") for s in f["reasons"][1:])

    def test_keeps_the_verdict(self, db, healthy, monkeypatch):
        """閲覧専用でも判定は変えない（古い予測で発注させない）。"""
        monkeypatch.setattr(api, "writes_blocked", lambda: True)
        assert client.get("/api/morning").json()["freshness"]["overall_verdict"] == "fresh"
        _seed_mu(db, "macro_enet", _bdays_before(TODAY, 30))
        assert client.get("/api/morning").json()["freshness"]["overall_verdict"] == "alert"

    def test_note_says_no_date(self):
        """文に日付を書き写さない。最終同期の時刻は写しの側の記録から埋める（ADR-0081）。"""
        import re
        assert not re.search(r"\d{4}-\d{2}-\d{2}", _mor.READ_ONLY_NOTE)
        assert "{synced}" in _mor.READ_ONLY_NOTE

    def test_note_carries_the_last_sync_time(self, db, monkeypatch):
        """`render_sync` が写しへ書いた時刻を JST で出す（同期が止まれば古いまま残る＝気づける）。"""
        from database import REPLICA_SYNCED_AT_KEY, upsert_setting
        monkeypatch.setattr(api, "writes_blocked", lambda: True)
        upsert_setting(db, REPLICA_SYNCED_AT_KEY, "2026-11-29T12:35:00+00:00")
        note = _mor.read_only_note(db)
        assert "最終同期: 2026-11-29 21:35:00 JST" in note
        assert _mor.NO_SYNC_RECORD not in note

    def test_unreadable_sync_time_falls_back(self, db):
        from database import REPLICA_SYNCED_AT_KEY, upsert_setting
        upsert_setting(db, REPLICA_SYNCED_AT_KEY, "not-a-time")
        assert _mor.replica_synced_at(db) is None

    def test_writable_env_has_no_note(self, db, monkeypatch):
        monkeypatch.setattr(api, "writes_blocked", lambda: False)
        assert _mor.read_only_note(db) is None


def _mu_sources() -> set[str]:
    """μ̂ を保存しうるモデルの全部（正本から読む＝足したら追随する）。"""
    from database import _PRODUCER_SCORE_MODELS
    from plugins.recommend import MU_SOURCE_OPTIONS
    from plugins.sell_ranking import MU_SOURCE

    names = {o["value"] for o in MU_SOURCE_OPTIONS} | {MU_SOURCE} | set(_PRODUCER_SCORE_MODELS)
    return names - {""}


class TestVerdictFollowsTheTradeCandidates:
    """総合判定は「今日の売買候補の元データが新しいか」（ADR-0091）。

    赤まで効くのは、古いと候補の全体が使えなくなるもの（夜間バッチ・株価・M-6 の予測）だけ。以前は、売買に
    使わない「おすすめ銘柄ランキング」の元データを見ており、M-6 の予測が止まっても黄どまりだった。
    """

    @staticmethod
    def _freshness():
        return client.get("/api/morning").json()["freshness"]

    def test_a_healthy_morning_is_green_without_reasons(self, healthy):
        f = self._freshness()
        assert (f["overall_verdict"], f["reasons"]) == ("fresh", [])

    @pytest.mark.parametrize("bdays, verdict", [(7, "fresh"), (8, "warn"), (14, "warn"), (15, "alert")])
    def test_a_stale_m6_goes_red(self, db, healthy, bdays, verdict):
        """買い候補は M-6 の順位そのもの。14 営業日を過ぎたら「発注しないでください」まで上げる。"""
        day = _bdays_before(TODAY, bdays)
        _seed_mu(db, "macro_enet", day)
        _seed_s2(db, day)                              # 売り専用の予測は M-6 と同じ夜に作る
        f = self._freshness()
        assert (f["mu"]["age_bdays"], f["overall_verdict"]) == (bdays, verdict)
        assert [s.startswith("M-6 の予測") for s in f["reasons"]] == ([] if verdict == "fresh" else [True])

    @pytest.mark.parametrize("over, verdict", [(0, "fresh"), (1, "warn"), (300, "warn")])
    def test_a_stale_m2_stops_at_yellow(self, db, healthy, over, verdict):
        """M-2 は約 1 か月ごと。線は周回の約束（間隔＋猶予）から取り、遅れても M-6 の候補は使えるので黄まで。"""
        import tuning_cycle
        limit = tuning_cycle.CADENCE_DAYS + tuning_cycle.GRACE_DAYS
        _seed_mu(db, "macro_gbdt", TODAY - timedelta(days=limit + over))
        f = self._freshness()
        assert (f["mu_gbdt"]["age_days"], f["mu_gbdt"]["stale_days"]) == (limit + over, limit)
        assert f["overall_verdict"] == verdict

    def test_a_sell_key_from_another_night_is_yellow(self, db, healthy):
        """売り専用の予測の日付が M-6 と違う回は、売り候補の並びが M-6 に替わる（`sell_ranking.choose_sell_keys`）。"""
        _seed_s2(db, _bdays_before(TODAY, 1))
        f = self._freshness()
        assert (f["sell_key"]["level"], f["overall_verdict"]) == ("warn", "warn")
        reason, = f["reasons"]
        assert reason.startswith("売り専用の予測") and "M-6 の期待リターンの低い順" in reason

    def test_a_missing_sell_key_is_yellow(self, db, healthy):
        database.replace_sell_quantile_scores(db, [], None)
        f = self._freshness()
        assert (f["sell_key"]["level"], f["overall_verdict"]) == ("warn", "warn")

    def test_an_old_gap_ratio_alone_is_yellow(self, db, healthy):
        """乖離率を使うのは参考のランキングだけで、売買候補は変わらない。"""
        db.query(RegressionResult).update(
            {RegressionResult.computed_at: datetime.now(timezone.utc) - timedelta(days=30)})
        db.commit()
        f = self._freshness()
        assert (f["gap_ratio"]["level"], f["overall_verdict"]) == ("alert", "warn")

    @pytest.mark.parametrize("name", ["batch", "price", "mu"])
    @pytest.mark.parametrize("level", ["alert", "empty", "unknown"])
    def test_inputs_of_every_candidate_go_red(self, name, level):
        assert _mor._overall_verdict(_blocks(**{name: level})) == "alert"

    @pytest.mark.parametrize("name", ["mu_gbdt", "sell_key", "macro", "gap_ratio"])
    @pytest.mark.parametrize("level", ["warn", "alert", "empty", "unknown"])
    def test_the_rest_stop_at_yellow(self, name, level):
        assert _mor._overall_verdict(_blocks(**{name: level})) == "warn"

    def test_many_yellows_do_not_add_up_to_red(self):
        assert _mor._overall_verdict(_blocks(mu_gbdt="alert", sell_key="warn", macro="alert", gap_ratio="alert")) == "warn"

    def test_a_yellow_reason_says_which_list_it_touches(self):
        """何が古いかだけでなく、どの一覧に効くかを書く（書かないと、候補を見てよいか決められない）。"""
        b = _blocks()
        b["mu_gbdt"] = {"level": "warn", "snapshot_date": "2026-11-30", "age_days": 46, "stale_days": 45}
        b["sell_key"] = {"level": "warn", "fallback": "日付が違う"}
        b["macro"] = {"level": "alert", "worst": [{"code": "VIX"}]}
        b["gap_ratio"] = {"level": "alert", "age_days": 30}
        m2, sell, macro, gap = _mor._reasons(b)
        assert "M-2 の欄" in m2 and "M-6 の欄には影響しません" in m2
        assert "売り候補" in sell and "日付が違う" in sell
        assert "VIX" in macro and "M-6 と M-2 の予測の材料" in macro
        assert "おすすめ銘柄ランキングだけ" in gap and "売買候補は変わりません" in gap


class TestReviewWindow:
    """実際の売買を見直す時期か（画面の 1 行目）。期間の計算は `tests/test_virtual_portfolio.py`。"""

    @pytest.mark.parametrize("today, is_open", [
        (date(2027, 1, 15), False), (date(2027, 2, 26), True), (date(2027, 3, 4), True)])
    def test_the_answer_carries_the_window(self, monkeypatch, today, is_open):
        monkeypatch.setattr(_mor, "_today", lambda: today)
        assert client.get("/api/morning").json()["review"] == {
            "open": is_open, "start": "2027-02-26", "end": "2027-03-04"}

    def test_today_is_counted_in_japan(self, monkeypatch):
        """Render と CI の時計は UTC。`date.today()` だと、日本の朝 9 時まで前の日になる。"""
        class _Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2027, 2, 25, 22, 0, tzinfo=timezone.utc).astimezone(tz)    # 日本時間 2/26 07:00

        monkeypatch.setattr(_mor, "datetime", _Clock)
        assert _mor._today() == date(2027, 2, 26)


class TestMuDriver:
    """μ̂ を前進させるバッチは `MU_PRODUCER_OVERRIDES` → `HEAVY_AUTOMATION` の順に引く（#743・#1179）。

    以前は「既定の macro_enet なら夜間、それ以外は全部月次」と推測していた。その後も M-1 は
    M-1 の探索のバッチを案内していたが、M-1 の execute は何も保存せず、μ̂ と as-of は
    macro_beta 推論バッチ（`run_monthly_beta.py`）が作る（#1179）。
    """

    @pytest.mark.parametrize("source", sorted(_mu_sources()))
    def test_driver_matches_the_registry(self, source):
        from nightly_scores import HEAVY_AUTOMATION, LOCAL_PREFIX, MU_PRODUCER_OVERRIDES

        entry = MU_PRODUCER_OVERRIDES.get(source) or HEAVY_AUTOMATION.get(source, "")
        expected = entry if entry.startswith(LOCAL_PREFIX) else None
        assert _mor._mu_driver(source)[0] == expected, source

    def test_m1_points_at_the_macro_beta_batch(self):
        """照合テストが「両辺とも同じ間違い」で通らないよう、M-1 は値で縛る（#1179）。"""
        assert _mor._mu_driver("macro_risk_return") == ("local:scripts/run_monthly_beta.py", "./run_monthly_beta.ps1")

    def test_overrides_point_at_existing_batches(self):
        """例外表の指すスクリプトと、案内する `.ps1` が実在する（名前の打ち間違いは案内を黙って壊す）。"""
        from pathlib import Path

        from nightly_scores import LOCAL_PREFIX, MU_PRODUCER_OVERRIDES

        root = Path(__file__).resolve().parent.parent
        for source, entry in MU_PRODUCER_OVERRIDES.items():
            assert entry.startswith(LOCAL_PREFIX), source
            script = entry[len(LOCAL_PREFIX):]
            assert (root / script).is_file(), script
            assert (root / f"{Path(script).stem}.ps1").is_file(), script

    def test_m1_overrides_because_its_execute_writes_nothing(self):
        """例外を持つ理由（M-1 は execute で保存しない）が崩れたら、例外表も見直す。"""
        from plugins.macro_risk_return import MacroRiskReturnPlugin

        assert MacroRiskReturnPlugin.writes == ()

    @pytest.mark.parametrize("key, stem", [
        ("mu", "run_nightly"), ("sell_key", "run_nightly"), ("mu_gbdt", "run_daytime")])
    def test_each_prediction_points_at_the_batch_that_updates_it(self, key, stem):
        """M-2 だけは日中枠の周回が更新する。夜間バッチを案内すると、回しても直らない。"""
        b = client.get("/api/morning").json()["freshness"][key]
        assert (b["driver"], b["command"]) == (f"local:scripts/{stem}.py", f"./{stem}.ps1")

    def test_exempt_producer_points_at_nothing(self):
        """自動実行しないと決めた producer に、回さないバッチを案内しない。"""
        assert _mor._mu_driver("macro_ensemble") == (None, None)

    def test_every_local_driver_has_its_command(self):
        """案内したコマンドを打つとファイルが無い、という壊れ方を防ぐ。"""
        from pathlib import Path

        from nightly_scores import HEAVY_AUTOMATION, LOCAL_PREFIX

        root = Path(__file__).resolve().parent.parent
        for name, entry in HEAVY_AUTOMATION.items():
            if not entry.startswith(LOCAL_PREFIX):
                continue
            _driver, command = _mor._mu_driver(name)
            assert command is not None, name
            assert (root / command).is_file(), f"{name}: {command} が無い"


# `_batch_block` の**本物**を import 時に1度だけ捕まえる。テスト内で monkeypatch した後に
# `mor._batch_block` を読むと差し替え済みのラムダが返り、二重に包んだ側の `get` が捨てられる
# （実際それで unreadable が missing に化けた）。
_ORIG_BATCH_BLOCK = _mor._batch_block


class TestBatchBlock:
    """バッチの足跡（#561）。**「昨夜そもそも走ったのか」を画面へ出す。**

    足跡は `_batch_block` の `get` 継ぎ目から注入する——本番の `app_settings` を
    書き換えて赤を再現すると正本を汚すし、テストが実 DB の状態に依存してしまう。
    """

    @staticmethod
    def _with_store(monkeypatch, store: dict):
        """`app_settings` の中身を差し替えて /api/morning の鮮度ブロックを返す。

        **本番の `app_settings` は触らない**（正本を汚すし、実 DB の状態に依存すると
        判定が観測時刻で揺れる）。`_batch_block` の `get` 継ぎ目だけを差し替える。
        """
        monkeypatch.setattr(
            _mor, "_batch_block",
            lambda db, get=None, now=None: _ORIG_BATCH_BLOCK(
                db, get=lambda _db, key: store.get(key), now=now))
        return client.get("/api/morning").json()["freshness"]

    @classmethod
    def _freshness(cls, monkeypatch, ages_h: dict):
        """`{key: 何時間前}` を足跡として注入する。"""
        now = datetime.now(timezone.utc)
        store = {k: (now - timedelta(hours=h)).isoformat() if h is not None else None
                 for k, h in ages_h.items()}
        return cls._with_store(monkeypatch, store)

    @staticmethod
    def _healthy(**over):
        """全部健全な足跡（時間前）。個別に上書きして異常系を作る。"""
        base = {"nightly_last_run": 1.0, "nightly_last_success": 1.0,
                "monthly_last_run": 25 * 24, "monthly_last_success": 90 * 24,
                "watchdog_last_run": 20.0, "watchdog_last_success": 19.9}
        base.update(over)
        return base

    def test_a_normal_night_is_not_flagged(self, monkeypatch):
        f = self._freshness(monkeypatch, self._healthy())
        assert f["batch"]["level"] == "fresh"
        night = next(r for r in f["batch"]["rows"] if r["gates_verdict"])
        assert night["status"] == "ok"
        assert night["task_name"] == "financial_app-nightly"
        assert not any("夜間バッチ" in r for r in f["reasons"])

    def test_a_skipped_night_degrades_the_verdict_with_a_reason(self, monkeypatch):
        """閾値は 24h + 窓 6h + 門の待ち 1h = 31h（`cadence + 窓 + 待ち` の導出・watchdog と共有・ADR-0090）。"""
        f = self._freshness(monkeypatch, self._healthy(nightly_last_run=31.3))
        assert f["batch"]["level"] == "alert"
        assert f["overall_verdict"] == "alert"
        assert any("夜間バッチが" in r and "走っていない" in r for r in f["reasons"])

    def test_a_run_still_in_flight_is_silent(self, monkeypatch):
        """窓の中はまだ走っていてよい時間＝実行中に鳴らないことが構造的に成立する。"""
        f = self._freshness(monkeypatch, self._healthy(nightly_last_run=29.0))
        assert f["batch"]["level"] == "fresh"

    def test_a_stale_monthly_does_not_touch_the_verdict(self, monkeypatch):
        """月次は表示だけ。**混ぜると次の月次まで毎日 warn が出て狼少年になる。**"""
        f = self._freshness(monkeypatch, self._healthy(monthly_last_run=40 * 24))
        monthly = next(r for r in f["batch"]["rows"] if r["label"] == "月次バッチ")
        assert monthly["status"] == "stale"
        assert monthly["gates_verdict"] is False
        assert f["batch"]["level"] == "fresh"          # verdict に効くのは夜間だけ
        assert not any("月次" in r for r in f["reasons"])

    def test_missing_and_unreadable_do_not_share_a_face(self, monkeypatch):
        """「まだ一度も走っていない」と「値が壊れている」は原因が違う（watchdog と同じ語彙）。"""
        f = self._freshness(monkeypatch, self._healthy(nightly_last_run=None))
        night = next(r for r in f["batch"]["rows"] if r["gates_verdict"])
        assert night["status"] == "missing"
        assert any("足跡が app_settings に無い" in r for r in f["reasons"])

        f = self._with_store(monkeypatch, {"nightly_last_run": "壊れた値"})
        night = next(r for r in f["batch"]["rows"] if r["gates_verdict"])
        assert night["status"] == "unreadable"
        assert night["level"] == "alert"

    def test_the_watchdogs_own_first_run_is_not_an_alert(self, monkeypatch):
        """自分の行を書くのは自分だけ＝初回 missing は正常（`missing_is_problem=False`）。"""
        f = self._freshness(monkeypatch, self._healthy(watchdog_last_run=None))
        self_row = next(r for r in f["batch"]["rows"] if r["label"] == "watchdog 自身")
        assert self_row["status"] == "missing"
        assert self_row["level"] == "fresh"
        assert f["batch"]["level"] == "fresh"

    def test_a_blind_watchdog_night_shows_as_a_warning_row(self, monkeypatch):
        """前の晩の watchdog が通知経路を使えなかった（成功の足跡が実行より古い）→ 行は「注意」・総合は変えない（#1376）。"""
        f = self._freshness(monkeypatch, self._healthy(watchdog_last_success=44.0))
        self_row = next(r for r in f["batch"]["rows"] if r["label"] == "watchdog 自身")
        assert (self_row["status"], self_row["level"]) == ("unconfirmed", "warn")
        assert f["batch"]["level"] == "fresh"           # 総合判定へ効くのは夜間バッチの行だけ

    def test_a_broken_lookup_keeps_the_page_alive(self, monkeypatch):
        """判定不能でも 200 で返す（`_macro_block` と同じ作法＝朝の表示を止めない）。"""
        def _boom(db, key):
            raise RuntimeError("app_settings を読めない")

        monkeypatch.setattr(_mor, "_batch_block",
                            lambda db, get=None, now=None: _ORIG_BATCH_BLOCK(
                                db, get=_boom, now=now))
        r = client.get("/api/morning")
        assert r.status_code == 200
        f = r.json()["freshness"]
        assert f["batch"]["level"] == "unknown"
        assert f["batch"]["rows"] == []
        assert any("判定できなかった" in s for s in f["reasons"])

    def test_footprints_are_shown_in_jst(self, monkeypatch):
        """画面は JST。UTC の生値をそのまま出すと 9時間ぶん古く見える。"""
        f = self._freshness(monkeypatch, self._healthy())
        night = next(r for r in f["batch"]["rows"] if r["gates_verdict"])
        assert night["last_run"] and "JST" in night["last_run"]
        assert night["last_success"]


class TestRankingIsAlwaysReturned:
    def test_ranking_returned_even_when_stale(self, db, make_metric):
        """鮮度が赤でもランキング自体は返す（総合判定で警告する）。"""
        _seed_gap(db, age_days=30)
        # バランス型の重みは Zスコア列。min_coverage=0.5 を超える程度に埋める。
        db.add(make_metric(edinet_code="E00001", year=2026, z_roe=2.0,
                           z_op_margin=1.0, z_revenue=1.0, z_cf_ratio=0.5))
        db.commit()

        body = client.get("/api/morning").json()
        assert body["freshness"]["overall_verdict"] == "alert"
        assert body["recommend"]["count"] >= 1

    def test_preset_is_passed_through(self):
        body = client.get("/api/morning?preset=バランス型").json()
        assert body["preset"] == "バランス型"

    def test_top_n_out_of_range_rejected(self):
        assert client.get("/api/morning?top_n=1").status_code == 400
        assert client.get("/api/morning?top_n=999").status_code == 400


class TestNoHeavyRecompute:
    def test_does_not_execute_heavy_plugins(self, monkeypatch):
        """朝の経路は heavy=True のプラグインを一切呼ばない（Render Free の 30秒上限）。"""
        import plugins as plugin_registry
        called = []
        orig = plugin_registry.execute_plugin

        async def _spy(plugin, raw, db):
            called.append(plugin.name)
            return await orig(plugin, raw, db)

        monkeypatch.setattr("routers.morning.plugin_registry.execute_plugin", _spy)
        assert client.get("/api/morning").status_code == 200
        assert called == ["recommend"]
        assert plugin_registry.get_plugin("recommend").heavy is False


class TestMacroKeyMissing:
    """正本では API キーの抜けをマクロ欄の不良に数え、Render（閲覧専用）では数えない（#1331）。

    #1331 ではローカルに FRED_API_KEY が無く、FRED の系列が点検から外れて、4 か月止まっていても
    ローカルの朝の画面のマクロ欄は「正常」だった。
    """

    @pytest.fixture
    def fresh_but_no_fred_key(self, db, monkeypatch):
        import collector_prices as cp
        import macro_health as mh
        from database import MacroData
        monkeypatch.setattr(cp, "FRED_API_KEY", "")
        monkeypatch.setattr(cp, "ESTAT_API_KEY", cp.ESTAT_API_KEY or "dummy")
        today = date.today().isoformat()
        for s in mh.expected_series():                 # キーのある系列はすべて当日まで入っている
            if s["code"] not in mh.EXCLUDED_SERIES:
                db.add(MacroData(series_code=s["code"], series_name=s["code"],
                                 category="test", trade_date=today, close=1.0))
        db.commit()
        fred = {s["code"] for s in cp.FRED_SERIES}
        return fred & mh.critical_series_codes()

    def test_primary_counts_the_missing_key(self, monkeypatch, db, fresh_but_no_fred_key):
        monkeypatch.setattr(api, "writes_blocked", lambda: False)
        m = _mor._macro_block(db)
        assert m["level"] == "alert"
        assert m["n_critical_bad"] == len(fresh_but_no_fred_key) > 0
        assert m["missing_keys"] == ["FRED_API_KEY"]
        reasons = _mor._reasons({**_blocks(), "macro": m})
        assert any("FRED_API_KEY が未設定" in s for s in reasons), reasons

    def test_read_only_replica_does_not_count_it(self, monkeypatch, db, fresh_but_no_fred_key):
        monkeypatch.setattr(api, "writes_blocked", lambda: True)
        m = _mor._macro_block(db)
        assert m["level"] == "fresh"
        assert m["missing_keys"] == []


class TestMacroExcludedButUsed:
    """更新が止まって判定から除外した系列でも、モデルが読んでいる間は画面へ渡す（「すべて健全」と書かせない）。"""

    @staticmethod
    def _fake(critical: bool):
        return lambda _db, **_kw: {
            "stale": [], "missing": [], "future": [], "unkeyed": [], "require_keys": False, "n_critical_bad": 0,
            "excluded": [{"code": "JP_IIP", "reason": "配信が止まった", "last": "2026-04-30", "critical": critical}]}

    @pytest.mark.parametrize("critical,expected", [
        (True, [{"code": "JP_IIP", "last": "2026-04-30"}]),
        (False, []),
    ], ids=["read_by_a_model", "read_by_none"])
    def test_only_the_series_a_model_reads_are_passed(self, db, monkeypatch, critical, expected):
        monkeypatch.setattr("macro_health.check_macro_freshness", self._fake(critical))
        m = _mor._macro_block(db)
        assert m["excluded_used"] == expected
        assert m["level"] == "fresh" and m["n_critical_bad"] == 0      # 除外したものは不良に数えない

    def test_the_key_is_there_when_the_check_fails(self, db, monkeypatch):
        def boom(_db, **_kw):
            raise RuntimeError("読めない")
        monkeypatch.setattr("macro_health.check_macro_freshness", boom)
        m = _mor._macro_block(db)
        assert m["level"] == "unknown" and m["excluded_used"] == []


class TestBaselineReference:
    """単純な基準線の上位 10 社（参考・#1436 / ADR-0087）。読むのは最後に写した日の点だけで、学習も計算もしない。"""

    @staticmethod
    def _seed(db, make_company, snapshot_date, scores, source="simple_baseline"):
        from database import Company, PredictionSnapshot
        known = {ec for (ec,) in db.query(Company.edinet_code)}
        for ec, score in scores.items():
            if ec not in known:
                db.add(make_company(edinet_code=ec, sec_code=ec[-4:], name=f"会社{ec}"))
            db.add(PredictionSnapshot(snapshot_date=snapshot_date, source=source, edinet_code=ec, mu=score,
                                      data_asof="2026-12-11"))
        db.commit()

    def test_latest_month_top_ten_in_score_order(self, db, make_company):
        self._seed(db, make_company, "2026-11-02", {"E00099": 0.99, "E00001": 0.98})
        self._seed(db, make_company, "2026-12-13", {f"E{i:05d}": i / 100 for i in range(1, 13)})
        d = client.get("/api/morning/baseline").json()
        assert d["saved"] is True and d["snapshot_date"] == "2026-12-13" and d["n_total"] == 12
        assert [r["edinet_code"] for r in d["rows"]] == [f"E{i:05d}" for i in range(12, 2, -1)]
        assert [r["rank"] for r in d["rows"]] == list(range(1, 11))
        top = d["rows"][0]
        assert (top["sec_code"], top["company_name"], top["score"]) == ("0012", "会社E00012", 0.12)

    def test_a_newer_copy_of_another_source_does_not_hide_it(self, db, make_company):
        """写した日は源ごとに違う（2026-12 の基準線は 12/13・ほかは月初）。表全体の最後の日で探すと空になる。"""
        self._seed(db, make_company, "2026-12-13", {"E00001": 0.9})
        self._seed(db, make_company, "2027-01-01", {"E00002": 0.5}, source="macro_enet")
        d = client.get("/api/morning/baseline").json()
        assert d["snapshot_date"] == "2026-12-13"
        assert [r["edinet_code"] for r in d["rows"]] == ["E00001"]

    def test_no_copy_yet_is_an_empty_answer_not_an_error(self):
        r = client.get("/api/morning/baseline")
        assert r.status_code == 200
        assert r.json() == {"saved": False, "snapshot_date": None, "n_total": 0, "rows": []}

    def test_only_companies_you_can_buy_now(self, db, make_company):
        """買い候補の 2 枚と同じ母集団にそろえる（上場廃止の社を除き、順位を詰める）。空の点は出さない。"""
        db.add(make_company(edinet_code="E00001", sec_code="0001", name="廃止", is_active=False))
        db.commit()
        self._seed(db, make_company, "2026-12-13", {"E00001": 0.9, "E00002": 0.8, "E00003": None, "E00004": 0.7})
        d = client.get("/api/morning/baseline").json()
        assert [(r["rank"], r["edinet_code"]) for r in d["rows"]] == [(1, "E00002"), (2, "E00004")]
        assert d["n_total"] == 2

    def test_the_score_is_not_named_like_an_expected_return(self, db, make_company):
        """点は順位の平均（0〜1）。`mu` の名で返すと、画面が期待リターンとして % で出しうる。"""
        self._seed(db, make_company, "2026-12-13", {"E00001": 0.9})
        row = client.get("/api/morning/baseline").json()["rows"][0]
        assert set(row) == {"rank", "edinet_code", "sec_code", "company_name", "score"}
