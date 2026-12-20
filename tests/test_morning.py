"""朝ダッシュボード API（routers/morning.py・Issue #423 子3）のテスト。

守るのは4点:
  1. 鮮度ブロックが**必ず**返ること（price / gap_ratio / mu / macro / overall_verdict）
  2. 何かが古いとき overall_verdict が悪化し、理由が人間の言葉で並ぶこと
  3. **古くてもランキングは返す**こと（隠すと別経路で古い値を見に行くだけ）。
     代わりに tradable=false で「この結果で発注しない」を明示する
  4. 学習・再計算をしないこと（heavy プラグインを呼ばない＝Render Free で動く）
"""
import os
import sys
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("APP_SECRET_KEY", "test-secret-key")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import api  # noqa: E402
from database import RegressionResult  # noqa: E402
from routers import morning as _mor  # noqa: E402

client = TestClient(api.app)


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


class TestFreshnessBlock:
    def test_always_returns_freshness_keys(self):
        r = client.get("/api/morning")
        assert r.status_code == 200
        f = r.json()["freshness"]
        assert set(f) >= {"price", "gap_ratio", "mu", "macro", "batch",
                          "overall_verdict", "tradable", "reasons", "runbook_url",
                          "read_only_note"}

    def test_empty_db_is_not_tradable(self):
        """空DBでも 500 にせず「発注不可」を明示する。"""
        body = client.get("/api/morning").json()
        assert body["freshness"]["overall_verdict"] != "fresh"
        assert body["freshness"]["tradable"] is False
        assert body["recommend"]["count"] == 0

    def test_fresh_gap_ratio_is_not_flagged(self, db):
        _seed_gap(db, age_days=0)
        gap = client.get("/api/morning").json()["freshness"]["gap_ratio"]
        assert gap["level"] == "fresh"
        assert gap["n_rows"] == 3
        assert gap["age_days"] == 0

    def test_stale_gap_ratio_degrades_verdict_with_reason(self, db):
        _seed_gap(db, age_days=30)
        f = client.get("/api/morning").json()["freshness"]
        assert f["gap_ratio"]["level"] == "alert"
        assert f["overall_verdict"] == "alert"
        assert f["tradable"] is False
        assert any("gap_ratio" in s for s in f["reasons"])

    def test_missing_gap_ratio_reports_empty(self):
        gap = client.get("/api/morning").json()["freshness"]["gap_ratio"]
        assert gap["level"] == "empty"
        assert gap["n_rows"] == 0

    def test_mu_block_reports_source_even_when_absent(self):
        mu = client.get("/api/morning").json()["freshness"]["mu"]
        assert mu["source"] == "macro_enet"
        assert mu["level"] == "empty"
        assert mu["snapshot_date"] is None

    def test_mu_source_is_selectable(self):
        mu = client.get("/api/morning?mu_source=macro_gbdt").json()["freshness"]["mu"]
        assert mu["source"] == "macro_gbdt"

    @staticmethod
    def _put_m1_run(db, hyperparams):
        from database import upsert_macro_beta
        upsert_macro_beta(db, {"run_id": "mb_test", "snapshot_date": date.today().isoformat(),
                               "selected_factors": ["f1"], "factor_cov": [[1.0]],
                               "hyperparams": hyperparams},
                          [{"run_id": "mb_test", "edinet_code": "E00001", "factor_name": "f1",
                            "loading_mean": 1.0, "loading_se": 0.1}])
        db.commit()

    def test_m1_run_without_data_asof_is_unknown_not_empty(self, db):
        """#781 より前の M-1 run は μ̂ が読めるのに「未蓄積」と出ていた。理由文を分ける。"""
        self._put_m1_run(db, {"draws": 800})
        f = client.get("/api/morning?mu_source=macro_risk_return").json()["freshness"]
        assert f["mu"]["level"] == "unknown"
        assert f["mu"]["snapshot_date"] is None
        mu_reasons = [s for s in f["reasons"] if "macro_risk_return" in s]
        assert any("as-of が不明" in s for s in mu_reasons)
        assert not any("未蓄積" in s for s in mu_reasons)
        assert f["tradable"] is False        # 判定不能は発注不可に寄せる（_LEVEL_ORDER）

    def test_m1_run_with_data_asof_reports_its_age(self, db):
        """実行日ではなく、推論が見た最終週次バーの日付で鮮度を判定する（#781）。"""
        today = date.today().isoformat()
        self._put_m1_run(db, {"data_asof": {"snapshot_date": today,
                                            "snapshot_date_min": "2026-09-18", "n_stale": 3}})
        mu = _mor._mu_block(db, "macro_risk_return")
        assert mu["level"] == "fresh"
        assert mu["snapshot_date"] == today
        assert mu["snapshot_date_min"] == "2026-09-18"
        assert mu["n_stale"] == 3
        assert mu["age_bdays"] == 0

    def test_m1_stale_data_asof_degrades(self, db):
        """実行日が今日でも、データが古ければ古いと出す（実行日を as-of にしていた嘘の再発防止）。"""
        old = (date.today() - timedelta(days=60)).isoformat()
        self._put_m1_run(db, {"data_asof": {"snapshot_date": old,
                                            "snapshot_date_min": old, "n_stale": 0}})
        mu = _mor._mu_block(db, "macro_risk_return")
        assert mu["level"] == "alert"
        assert any(old in s for s in _mor._reasons(
            {"level": "fresh"}, {"level": "fresh"}, mu, {"level": "fresh"}, {}))

    def test_each_block_points_at_the_local_runbook(self, db):
        """#503 で駆動がローカルへ移った。**停止済みの GHA へ誘導しない**（#561）。

        以前はここが `actions/workflows/*.yml` を指しており、cron が全て止まった後も
        リンクだけが残って「押すともう動いていないページに着く」状態だった。
        """
        _seed_gap(db, age_days=30)
        f = client.get("/api/morning").json()["freshness"]
        for block in ("gap_ratio", "mu", "macro", "batch"):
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
    「ここで直せ」と読まれる。判定（verdict・tradable）とランキングは変えず、導線だけを外して
    理由の先頭で「写しであること」と最終同期の時刻を言う。
    """

    def test_drops_every_recovery_path_and_explains_first(self, db, monkeypatch):
        monkeypatch.setattr(api, "writes_blocked", lambda: True)
        _seed_gap(db, age_days=30)
        f = client.get("/api/morning").json()["freshness"]
        expected = _mor.READ_ONLY_NOTE.format(synced=_mor.NO_SYNC_RECORD)
        assert f["read_only_note"] == expected
        assert f["runbook_url"] is None
        for block in ("gap_ratio", "mu", "macro", "batch"):
            assert f[block]["url"] is None, block
            assert f[block]["command"] is None, block
        assert f["reasons"][0] == expected
        # 元の理由は消さない（何が古いかは事実として出す）
        assert any("gap_ratio" in s for s in f["reasons"][1:])

    def test_keeps_the_verdict(self, db, monkeypatch):
        """閲覧専用でも「発注してよいか」は変えない（古いデータで発注させない）。"""
        monkeypatch.setattr(api, "writes_blocked", lambda: True)
        _seed_gap(db, age_days=30)
        f = client.get("/api/morning").json()["freshness"]
        assert f["overall_verdict"] == "alert"
        assert f["tradable"] is False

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
    """`mu_source` に渡りうる producer 名の全部（正本から読む＝足したら追随する）。"""
    from database import _PRODUCER_SCORE_MODELS
    from plugins.recommend import MU_SOURCE_OPTIONS
    from plugins.sell_ranking import MU_SOURCE

    names = {o["value"] for o in MU_SOURCE_OPTIONS} | {MU_SOURCE} | set(_PRODUCER_SCORE_MODELS)
    return names - {""}


class TestVerdictGatesOnRankingInputs:
    """総合判定は「この並びで発注してよいか」。赤まで効くのはランキングの元データだけ。

    μ̂ とマクロは朝のランキングのスコアに入っていない（`DEFAULT_MU_SOURCE` のコメント・
    ADR-0030）。それらで赤にすると、並びと無関係な理由で「発注しないでください」が出続け、
    本当に元データが止まった朝に効かなくなる。黄までに抑え、発注可（tradable）とは言わない。
    """
    FRESH = {"level": "fresh"}

    def _verdict(self, **levels):
        blocks = {k: {"level": levels.get(k, "fresh")}
                  for k in ("price", "gap", "mu", "macro", "batch")}
        return _mor._overall_verdict(**blocks)

    @pytest.mark.parametrize("level", ["warn", "alert", "empty", "unknown"])
    def test_stale_mu_alone_is_yellow_not_red(self, level):
        assert self._verdict(mu=level) == "warn"

    def test_bad_macro_alone_is_yellow_not_red(self):
        assert self._verdict(macro="alert") == "warn"

    def test_mu_and_macro_both_bad_stay_yellow(self):
        assert self._verdict(mu="alert", macro="alert") == "warn"

    @pytest.mark.parametrize("source", ["price", "gap", "batch"])
    @pytest.mark.parametrize("level", ["alert", "empty", "unknown"])
    def test_ranking_inputs_still_go_red(self, source, level):
        assert self._verdict(**{source: level}) == "alert"

    def test_all_fresh_is_green(self):
        assert self._verdict() == "fresh"

    def test_mu_only_stale_is_not_tradable(self, db):
        """黄は発注可ではない。μ̂ だけが判定不能の朝も tradable は False のまま。"""
        TestFreshnessBlock._put_m1_run(db, {"draws": 800})
        f = client.get("/api/morning?mu_source=macro_risk_return").json()["freshness"]
        assert f["mu"]["level"] == "unknown"
        assert f["tradable"] is False

    def test_mu_and_macro_reasons_say_they_do_not_rank(self):
        mu = {"level": "alert", "source": "macro_enet",
              "snapshot_date": "2026-09-01", "age_bdays": 20}
        macro = {"level": "alert", "worst": [{"code": "VIX"}]}
        reasons = _mor._reasons(self.FRESH, self.FRESH, mu, macro, {})
        assert len(reasons) == 2
        assert all("ランキングには使っていない" in s for s in reasons)

    def test_ranking_input_reasons_do_not_claim_that(self):
        """株価・gap_ratio の理由に「注意のみ」を付けると、赤の理由を読み流させてしまう。"""
        gap = {"level": "alert", "age_days": 30}
        reasons = _mor._reasons(self.FRESH, gap, self.FRESH, self.FRESH, {})
        assert reasons and not any("ランキングには使っていない" in s for s in reasons)


class TestMuDriver:
    """μ̂ を前進させるバッチは `MU_PRODUCER_OVERRIDES` → `HEAVY_AUTOMATION` の順に引く（#743・#1179）。

    以前は「既定の macro_enet なら夜間、それ以外は全部月次」と推測していた。その後も M-1 は
    `run_monthly_m1.py`（M-1 の探索）を案内していたが、M-1 の execute は何も保存せず、μ̂ と as-of は
    macro_beta 推論バッチ（`run_monthly_beta.py`）が作る（#1179）。
    """

    @pytest.mark.parametrize("source", sorted(_mu_sources()))
    def test_driver_matches_the_registry(self, source):
        from nightly_scores import HEAVY_AUTOMATION, LOCAL_PREFIX, MU_PRODUCER_OVERRIDES

        entry = MU_PRODUCER_OVERRIDES.get(source) or HEAVY_AUTOMATION.get(source, "")
        expected = entry if entry.startswith(LOCAL_PREFIX) else None
        mu = client.get(f"/api/morning?mu_source={source}").json()["freshness"]["mu"]
        assert mu["driver"] == expected, source

    def test_m1_points_at_the_macro_beta_batch(self):
        """照合テストが「両辺とも同じ間違い」で通らないよう、M-1 は値で縛る（#1179）。"""
        mu = client.get("/api/morning?mu_source=macro_risk_return").json()["freshness"]["mu"]
        assert mu["driver"] == "local:scripts/run_monthly_beta.py"
        assert mu["command"] == "./run_monthly_beta.ps1"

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

    def test_default_points_at_the_nightly_batch(self):
        mu = client.get("/api/morning").json()["freshness"]["mu"]
        assert mu["driver"] == "local:scripts/run_nightly.py"
        assert mu["command"] == "./run_nightly.ps1"

    def test_exempt_producer_points_at_nothing(self):
        """自動実行しないと決めた producer に、回さないバッチを案内しない。"""
        mu = client.get("/api/morning?mu_source=macro_ensemble").json()["freshness"]["mu"]
        assert mu["driver"] is None
        assert mu["command"] is None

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
        assert f["tradable"] is False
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
        """鮮度が赤でもランキング自体は返す（tradable=false で警告する）。"""
        _seed_gap(db, age_days=30)
        # バランス型の重みは Zスコア列。min_coverage=0.5 を超える程度に埋める。
        db.add(make_metric(edinet_code="E00001", year=2026, z_roe=2.0,
                           z_op_margin=1.0, z_revenue=1.0, z_cf_ratio=0.5))
        db.commit()

        body = client.get("/api/morning").json()
        assert body["freshness"]["tradable"] is False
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
        reasons = _mor._reasons({}, {"level": "fresh"}, {"level": "fresh"}, m, {})
        assert any("FRED_API_KEY が未設定" in s for s in reasons), reasons

    def test_read_only_replica_does_not_count_it(self, monkeypatch, db, fresh_but_no_fred_key):
        monkeypatch.setattr(api, "writes_blocked", lambda: True)
        m = _mor._macro_block(db)
        assert m["level"] == "fresh"
        assert m["missing_keys"] == []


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
