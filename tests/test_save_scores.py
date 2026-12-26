"""予測の保存に失敗しても、計算した結果と失敗の理由が返る（`plugins.macro_snapshots.save_scores`）。

以前は保存の例外を黙って捨て、rollback もしなかった。直後の読み取りが壊れたセッションで落ちて、計算し終えた結果まで
失われ、元の原因はどこにも残らなかった。縛ること:
  1. 失敗したら理由を返し、セッションは使えるまま・表は前回のまま
  2. 予測を保存するすべてのモデルが、結果と一緒に理由を `persist_error` で返す
  3. M-6 の μ̂ を保存できなかったら、組で使う売り専用の予測 S2 も前回のまま残す

理由を受け取る側は別のファイル: 画面 `test_screen_run_persist.py`・夜間 `test_nightly_scores.py`・探索
`test_hyperparameter_search.py`。
"""
import logging
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import database  # noqa: E402
from plugins import get_plugin  # noqa: E402
from plugins.macro_snapshots import save_scores  # noqa: E402

ASOF = {"snapshot_date": "2026-12-18", "snapshot_date_min": "2026-12-11", "n_stale": 1}


class TestSaveScores:
    def test_success_returns_the_row_count(self, db):
        rows = [{"edinet_code": "E1", "mu": 0.1, "r1_prime": 0.2}]
        assert save_scores(db, database.replace_macro_enet_scores, rows, ASOF, "M-6 の予測") == (1, None)
        row = db.query(database.MacroEnetScore).one()
        assert (row.snapshot_date, row.snapshot_date_min, row.n_stale) == ("2026-12-18", "2026-12-11", 1)

    def test_failure_returns_the_reason_and_leaves_the_session_and_the_table_usable(self, db, caplog):
        database.replace_macro_enet_scores(db, [{"edinet_code": "E0", "mu": 0.3}], "2026-12-17")
        twice = [{"edinet_code": "E1", "mu": 0.1}] * 2          # 主キーの重複
        with caplog.at_level(logging.WARNING, logger="plugins.macro_snapshots"):
            n, reason = save_scores(db, database.replace_macro_enet_scores, twice, ASOF, "M-6 の予測")
        assert n is None and reason.startswith("IntegrityError")
        assert "M-6 の予測 を保存できなかった" in caplog.text
        # rollback しないと、ここの読み取りが PendingRollbackError で落ちる
        assert [(r.edinet_code, r.mu) for r in db.query(database.MacroEnetScore)] == [("E0", 0.3)]

    def test_a_dry_run_is_not_a_failure(self, db):
        """画面の既定の実行と探索の中は保存しない（ADR-0072）。失敗とは区別する。"""
        with database.tuning_dry_run():
            got = save_scores(db, database.replace_macro_enet_scores, [{"edinet_code": "E1", "mu": 0.1}], ASOF, "x")
        assert got == (0, None)


# 保存の関数 → (表, 予測の列, 予測の幅の列を持つか, 読み出しの関数)
TABLES = {
    "replace_macro_gbdt_scores":        ("MacroGbdtScore", "mu", True, "get_macro_gbdt_scores"),
    "replace_macro_dlm_scores":         ("MacroDlmScore", "mu", False, "get_macro_dlm_scores"),
    "replace_macro_ensemble_scores":    ("MacroEnsembleScore", "mu", False, "get_macro_ensemble_scores"),
    "replace_macro_enet_scores":        ("MacroEnetScore", "mu", True, "get_macro_enet_scores"),
    "replace_macro_transformer_scores": ("MacroTransformerScore", "mu", True, "get_macro_transformer_scores"),
    "replace_sell_quantile_scores":     ("SellQuantileScore", "q20", False, None),
}


class TestEveryTableFollowsTheSameContract:
    """本体は `database._replace_scores` の 1 本。表を取り違えて渡しても例外は出ないので、表ごとに確かめる。"""

    @pytest.mark.parametrize("fn", sorted(TABLES))
    def test_replaces_its_own_table_only(self, db, fn):
        name, col, has_r1, getter = TABLES[fn]
        model, replace = getattr(database, name), getattr(database, fn)
        replace(db, [{"edinet_code": "OLD", col: 9.0}], "2026-12-11")
        rows = [{"edinet_code": "E1", col: 0.1, "r1_prime": 0.2}, {"edinet_code": "E2", col: 0},
                {"edinet_code": "E3", col: None}, {"edinet_code": None, col: 0.4}]
        assert replace(db, rows, "2026-12-18", snapshot_date_min="2026-12-04", n_stale=3) == 2
        saved = {r.edinet_code: r for r in db.query(model)}
        assert {ec: getattr(r, col) for ec, r in saved.items()} == {"E1": 0.1, "E2": 0.0}
        assert {(r.snapshot_date, r.snapshot_date_min, r.n_stale) for r in saved.values()} == {
            ("2026-12-18", "2026-12-04", 3)}
        assert hasattr(model, "r1_prime") is has_r1
        if has_r1:
            assert (saved["E1"].r1_prime, saved["E2"].r1_prime) == (0.2, None)
        others = [getattr(database, t[0]) for t in TABLES.values() if t[0] != name]
        assert not any(db.query(m).count() for m in others)
        if getter:
            assert getattr(database, getter)(db) == {"E1": 0.1, "E2": 0.0}

    @pytest.mark.parametrize("fn", sorted(TABLES))
    def test_a_dry_run_keeps_the_saved_rows(self, db, fn):
        name, col, _, _ = TABLES[fn]
        model, replace = getattr(database, name), getattr(database, fn)
        replace(db, [{"edinet_code": "E1", col: 0.1}], "2026-12-11")
        with database.tuning_dry_run():
            assert replace(db, [{"edinet_code": "E2", col: 0.2}], "2026-12-18") == 0
        assert [r.edinet_code for r in db.query(model)] == ["E1"]


# ── モデルごと ──────────────────────────────────────────────────────────────
# 学習まで通す検体は各モデルのテストから借りる（ここで作り直すと、本番の引数が増えたときに片方だけ古くなる）

def _run_m2():
    from tests.test_macro_gbdt import TestExecuteSmoke as M2
    db, prices, fin, companies = M2()._make_db()
    with patch("plugins.macro_gbdt.load_data", return_value=(prices, fin, companies)), \
         patch("plugins.macro_gbdt.preload_macro", return_value={}), \
         patch("plugins.macro_gbdt.get_producer_scores", return_value={}):
        return get_plugin("macro_gbdt").execute(M2()._make_params(use_macro=False), db)


def _run_m3():
    from tests.test_macro_dlm import TestExecuteSmoke as M3
    return M3()._run()


def _run_m4():
    from tests.test_macro_ensemble import TestExecuteSmoke as M4
    case = M4()
    case.setUp()
    try:
        return case._run()
    finally:
        case.tearDown()


def _run_m6():
    from tests.test_macro_enet import _params, _run
    return _run(_params(use_macro=False))


def _run_m7(data=None):
    """学習の部分だけ差し替える（jax の無い環境でも、保存まで通す）。"""
    from tests.test_macro_transformer import _params, _run
    fitted = SimpleNamespace(epochs=1, es_used=False, predict=lambda rows, *_a: np.arange(len(rows), dtype=float))
    with patch("plugins.macro_transformer._jax_env", return_value={}), \
         patch("plugins.seq_transformer.fit_model", return_value=fitted):
        return _run(_params(use_sequence=False), data=data)


RUNS = {
    "macro_gbdt": ("replace_macro_gbdt_scores", _run_m2),
    "macro_dlm": ("replace_macro_dlm_scores", _run_m3),
    "macro_ensemble": ("replace_macro_ensemble_scores", _run_m4),
    "macro_enet": ("replace_macro_enet_scores", _run_m6),
    "macro_transformer": ("replace_macro_transformer_scores", _run_m7),
}


@pytest.fixture
def failing_saver(monkeypatch):
    """保存関数を必ず失敗するものに替え、渡された db を集める。母集団の判定（#780）は検体の MagicMock では組めない。"""
    monkeypatch.setattr(database, "non_tradable_codes", lambda _db: set())

    def install(name: str) -> list:
        dbs: list = []

        def boom(db, *_a, **_kw):
            dbs.append(db)
            raise RuntimeError("書けない")
        monkeypatch.setattr(database, name, boom)
        return dbs
    return install


class TestEveryModelReportsAFailedSave:
    @pytest.mark.parametrize("name", sorted(RUNS))
    def test_the_results_and_the_reason_come_back(self, name, failing_saver):
        saver, run = RUNS[name]
        dbs = failing_saver(saver)
        res = run()
        assert res["persist_error"] == "RuntimeError: 書けない"
        assert res["results"], "計算した結果が返っていない"
        assert len(dbs) == 1 and dbs[0].rollback.called

    def test_a_successful_save_has_no_reason(self, monkeypatch):
        """夜間は `persist_error` があれば失敗にするので、成功した回に何か入ると毎晩失敗になる。"""
        monkeypatch.setattr(database, "non_tradable_codes", lambda _db: set())
        res = _run_m6()
        assert res["persist_error"] is None and "persist_error" not in res["sell_quantile"]

    def test_every_model_that_saves_predictions_is_listed(self):
        """予測を保存するモデルを足したら `RUNS` に足す。

        業種別OLS だけは別: 業種ごとに書き、失敗は例外のまま出す（画面は 500・夜間は失敗になり、成功には見えない）。
        """
        from tests.test_screen_run_persist import _heavy_writers
        assert {p.name for p in _heavy_writers()} - {"sector_ols"} == set(RUNS)


def test_s2_stays_with_the_previous_mu_when_mu_is_not_saved(failing_saver, monkeypatch):
    """売り候補の並びは、同じ断面の μ̂ と S2 を組で使う。μ̂ だけ前回のままなら S2 も前回のまま残す。"""
    failing_saver("replace_macro_enet_scores")
    s2 = MagicMock()
    monkeypatch.setattr(database, "replace_sell_quantile_scores", s2)
    res = _run_m6()
    s2.assert_not_called()
    assert "S2 も保存していない" in res["sell_quantile"]["persist_error"]
