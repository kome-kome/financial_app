"""pytest 共通設定・fixture。

プラグインの execute() は SQLAlchemy Session を要求するため、in-memory SQLite に
ORM モデルからテーブルを生成して渡す。init_db() は Postgres 専用 SQL（gin / DOUBLE
PRECISION）を含むので呼ばず、Base.metadata.create_all で生成する。
モデルは Integer/String/Float/DateTime/JSON/LargeBinary/Date のみで SQLite 互換。
"""
import os
import sys
from datetime import date

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# テストではレート制限（slowapi）を既定で無効化し、テスト間の誤発火を防ぐ。
# 個別検証は tests/test_rate_limit.py で limiter.enabled を実行時に切り替えて行う。
os.environ.setdefault("APP_RATELIMIT_ENABLED", "false")

# プロジェクトルートを import パスに追加（database / plugins を import するため）
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import (  # noqa: E402
    Base, ViewBase, Company, FinancialRecord, FinancialMetric,
    StockPriceDaily, StockPriceWeekly, iso_week_start, _parse_period_end,
)

# ── 1本あたりの所要の上限（#703）──────────────────────────────────────────────
# test_collect_macro の3本が本番用のリトライ待ちを本物の秒数で消費し、CI の pytest
# 約735秒のうち626秒を占めていた。遅さは失敗として現れず、ci.yml の timeout-minutes に
# 当たって初めて表に出た＝ここで失敗へ変える。意図的に重いテストは
# @pytest.mark.slow(reason="...") で外す（空理由は不可）。見るのは call だけ（fixture の
# setup は含めない）。CI の正常なテストの最大は 2.4秒（2026-09-19 実測）。
SLOW_TEST_BUDGET_S = 60.0


def pytest_addoption(parser):
    # 既定値の唯一の源は上の定数。ini にしてあるのはガード自身のテスト（pytester）が
    # 内側のセッションだけ上限を下げられるようにするため。
    parser.addini("slow_test_budget", "1本の call の上限秒（#703）", default=str(SLOW_TEST_BUDGET_S))


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "slow(reason): 1本で slow_test_budget 秒を超えてよい重いテスト（reason 必須・#703）",
    )


def pytest_collection_modifyitems(config, items):
    # 理由の無い除外は、速いうちは誰も気づかず、遅くなってから素通しになる＝収集時に落とす。
    bad = [item.nodeid for item in items
           if (m := item.get_closest_marker("slow")) is not None
           and not str(m.kwargs.get("reason", "")).strip()]
    if bad:
        raise pytest.UsageError(
            '@pytest.mark.slow には reason="..." が必須です（#703）: ' + ", ".join(bad))


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    budget = float(item.config.getini("slow_test_budget"))
    if (report.when == "call" and report.passed and call.duration > budget
            and item.get_closest_marker("slow") is None):
        report.outcome = "failed"
        report.longrepr = (
            f"所要 {call.duration:.1f}秒が上限 {budget:.0f}秒を超えました（#703）。"
            "本物の待機（asyncio.sleep / time.sleep・リトライ待ち）が走っていないか確かめ、"
            '意図的に重いなら @pytest.mark.slow(reason="...") を付けてください。'
        )
    return report


@pytest.fixture(autouse=True)
def weekly_cache_sandbox(tmp_path, monkeypatch):
    """週次価格キャッシュ（#480）はテストでは既定 OFF、書き先は必ず tmp へ隔離する。

    OFF にする理由: DB を MagicMock で差し替えるテスト（test_macro_beta_inference /
    test_recommend_factor_premia / test_macro_risk_return）は `func.max()/func.count()` の
    指紋クエリに応えられない。キャッシュ経路そのものは tests/test_weekly_price_cache.py が
    **明示的に ON にして**検証する。

    tmp へ隔離する理由: pickle がテスト間で共有されると実行順に依存したフレークになる。
    """
    monkeypatch.setenv("FINAPP_WEEKLY_CACHE_DIR", str(tmp_path / "weekly_cache"))
    monkeypatch.setenv("FINAPP_WEEKLY_CACHE", "0")


@pytest.fixture(autouse=True)
def fin_earnings_yield_off(monkeypatch):
    """M-2 / M-6 の本番の PER → E/P の差し替え（#950・`FIN_EARNINGS_YIELD`）はテストでは既定 OFF。

    DB を MagicMock で差し替えるテスト（test_macro_gbdt / test_macro_enet / test_macro_ensemble ほか）は
    `financial_metrics.earnings_yield` を返せず、空の表で差し替えると全行の per が空欄になる。本番の
    `apply_fin_fill` は空の表で止まる（#950）ので、そのテストはすべてそこで落ちる。差し替えの経路そのものは
    tests/test_fin_fill_production.py が**明示的に ON にして**検証する（`weekly_cache_sandbox` と同じ形）。
    """
    import plugins.macro_snapshots as ms
    monkeypatch.setattr(ms, "FIN_EARNINGS_YIELD", False)


@pytest.fixture(autouse=True)
def value_asof_off(monkeypatch):
    """M-2 / M-6 の本番の割安の指標の計算（#1420・`VALUE_ASOF`）はテストでは既定 OFF。

    理由は `fin_earnings_yield_off` と同じ: DB を MagicMock で差し替えるテストは材料（`financial_metrics`）を返せず、
    本番の `value_sources_for` は空の表で止まる。経路そのものは tests/test_value_asof.py が**明示的に ON にして**検証する。
    """
    import plugins.macro_snapshots as ms
    monkeypatch.setattr(ms, "VALUE_ASOF", False)


@pytest.fixture(autouse=True)
def fin_succession_off(monkeypatch):
    """M-2 / M-6 の株式移転の前身から前年比を埋める処理（#1465・`FIN_SUCCESSION`）はテストでは既定 OFF。

    理由は `fin_earnings_yield_off` と同じ（DB を MagicMock で差し替えるテストは材料を返せない）。本番の既定が True に
    なっても他のテストの結果を動かさないために置く。経路そのものは tests/test_succession_ledger.py が**明示的に ON にして**検証する。
    """
    import plugins.macro_snapshots as ms
    monkeypatch.setattr(ms, "FIN_SUCCESSION", False)


@pytest.fixture(autouse=True)
def fin_structural_off(monkeypatch):
    """M-2 / M-6 の構造的な空欄を中央値で埋める処理（#1466・`FIN_STRUCTURAL`）はテストでは既定 OFF。

    本番の既定が True になっても他のテストの結果を動かさないために置く（`fin_succession_off` と同じ）。経路そのものは
    tests/test_fin_structural.py が**明示的に ON にして**検証する。
    """
    import plugins.macro_snapshots as ms
    monkeypatch.setattr(ms, "FIN_STRUCTURAL", False)


@pytest.fixture(autouse=True)
def batch_activity_sandbox(tmp_path, monkeypatch):
    """実行中マーカー（`batch_activity`）の置き場所を tmp へ向ける。

    書き手（`run_batch` を呼ぶテスト）と読み手（重い分析の 409 判定）の両方がここを通る。
    差し替えないと、①`run_batch` を呼ぶテストが本物の `.logs` にマーカーを書いて消し、
    **走っている本物のバッチのマーカーまで消しうる**、②開発 PC で夜間バッチが走っている間だけ
    API テストが 409 を踏んで落ちる。monkeypatch を各テストに任せると1本の書き忘れで本物へ届く。
    """
    import batch_activity
    import batch_status
    monkeypatch.setattr(batch_activity, "LOG_DIR", tmp_path / "batch_activity")
    # `run_batch` は開始・終了時に状態 md を書き直す（`batch_status.write_status_md`）。本物は足跡と
    # 日中キューを読みに DB へ繋ぐので、`run_batch` を呼ぶテストが本物の DB に触れないよう止めておく。
    # md 自体を確かめるテストは `batch_status.render_markdown` / `build_overview` を直接呼ぶ。
    monkeypatch.setattr(batch_status, "write_status_md", lambda *a, **k: None)
    # 門（`scripts/batch_gate.py`・ADR-0090）のロックと待ち印は `batch_activity.LOG_DIR` に置かれるので
    # 上の差し替えで一時フォルダへ行く。整列の猶予（本番 15 秒）だけは全テストで止める——`run_batch`
    # を呼ぶテストが 1 本ごとに 15 秒眠る。待ち合わせを確かめるテストは自分で値を入れる。
    # 夜間を守る規則（「今＋窓 ≦ 次の夜間の起動」）は**回した時刻で答えが変わる**——本物の SPEC
    # （月次は窓 16 時間）で `main` を呼ぶテストが、昼に回すと最大 24 時間待って止まる。次の夜間を
    # 1 年先に置いて時刻に依存させない（規則そのものは `tests/test_batch_gate.py` が時刻を入れて確かめる）。
    # 門を持ったまま抜けたテストの持ち越し（再入の判定）も毎回戻す。
    from datetime import timedelta

    from scripts import batch_gate
    monkeypatch.setattr(batch_gate, "SETTLE_SEC", 0.0)
    monkeypatch.setattr(batch_gate, "next_protected_start", lambda now: now + timedelta(days=365))
    monkeypatch.setattr(batch_gate, "_HELD", None)


@pytest.fixture
def db():
    """各テスト独立の in-memory SQLite Session。

    StaticPool + check_same_thread=False により、FastAPI TestClient が
    エンドポイントを別スレッド（anyio portal）で実行しても同一の in-memory DB を
    共有できる（接続を 1 本に固定）。
    """
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    # 本番（Postgres）では financial_metrics は派生値を都度算出する計算 VIEW だが、SQLite には
    # STDDEV/WINDOW 等が無く同等の VIEW を作れない。テストでは FinancialMetric（読み取りモデル）
    # の列定義からテーブルを生成し、テストが派生値・予測値を直接 INSERT して読み取り挙動を検証する
    # （派生計算式の同値性は Postgres 側で別途検証）。
    ViewBase.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    session = Session()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


# ── テストデータ・ファクトリ（factory-as-fixture）────────────────────────────
# 既定値を持たせ、各テストは関連カラムだけ override する。

_FIN_DEFAULTS = dict(
    edinet_code="E00001",
    sec_code="1001",
    company_name="テスト株式会社",
    industry="情報・通信業",
    year=2023,
    period_end=date(2023, 3, 31),
    market_cap=10000.0,   # 百万円
)


@pytest.fixture
def make_fin():
    def _make(**overrides):
        kw = {**_FIN_DEFAULTS, **overrides}
        # period_end が文字列で渡された場合は date に変換する（テスト互換）
        if "period_end" in kw and isinstance(kw["period_end"], str):
            kw["period_end"] = _parse_period_end(kw["period_end"])
        return FinancialRecord(**kw)
    return _make


@pytest.fixture
def make_metric():
    """financial_metrics（読み取りモデル FinancialMetric）行のファクトリ。

    本番では VIEW が算出する派生指標・予測値も、テストでは直接 INSERT して注入する
    （FinancialMetric はソース列＋派生列＋predicted/gap を全て持つ）。
    make_fin と同じデフォルト・同じ override 形式で使える。"""
    def _make(**overrides):
        kw = {**_FIN_DEFAULTS, **overrides}
        # period_end が文字列で渡された場合は date に変換する（テスト互換）
        if "period_end" in kw and isinstance(kw["period_end"], str):
            kw["period_end"] = _parse_period_end(kw["period_end"])
        return FinancialMetric(**kw)
    return _make


@pytest.fixture
def make_company():
    def _make(**overrides):
        data = dict(edinet_code="E00001", sec_code="1001",
                    name="テスト株式会社", industry="情報・通信業")
        data.update(overrides)
        return Company(**data)
    return _make


@pytest.fixture
def make_price():
    """直近窓の日次終値 StockPriceDaily 行のファクトリ（close-only）。"""
    def _make(**overrides):
        data = dict(edinet_code="E00001", trade_date="2023-01-04", close=1000.0)
        data.update(overrides)
        return StockPriceDaily(**data)
    return _make


@pytest.fixture
def make_weekly():
    """全履歴の週次集約 StockPriceWeekly 行のファクトリ。

    trade_date を渡すと week_start を ISO 週の月曜から自動算出する（override 可）。
    close_last のみ指定すれば volume_sum/turnover_sum/n_days はデフォルト値で埋まる。"""
    def _make(**overrides):
        trade_date = overrides.pop("trade_date", "2023-01-06")
        data = dict(
            edinet_code="E00001",
            week_start=iso_week_start(trade_date),
            trade_date=trade_date,
            close_last=1000.0,
            volume_sum=10000.0, turnover_sum=1.0e7, n_days=5,
        )
        data.update(overrides)
        return StockPriceWeekly(**data)
    return _make
