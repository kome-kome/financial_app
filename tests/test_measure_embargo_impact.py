"""embargo の影響を測る再現用の CLI（`scripts/measure_embargo_impact.py`・ADR-0025 が案内する）。

本番の引数が増えたのに計測用の差し替えが追随できず、6 条件すべてが TypeError のまま exit 0 で終わっていた。本物の
計測は長くて CI では回せないので、小さな検体で次を縛る:
  1. 本番のモデル 3 本が、設定も読み込みの呼び方も本番のまま最後まで回る
  2. 空ける月数 0 と 12 の両方が、各モデルの交差検証へ届く。M-1 は交差検証の結果を使い回し、その鍵に月数が
     入っていないので、月数をまたいで使い回すと 12 の欄に 0 の値が並びうる（エラーは出ず、差が 0 に見える）
  3. 替えた月数は、途中で失敗しても元へ戻る
  4. 1 条件でも失敗したら exit 1。残りの条件は最後まで回す
"""
import os
import sys
from collections import defaultdict
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import scripts.measure_embargo_impact as mei  # noqa: E402
from plugins.macro_snapshots import LABEL_HORIZON_MONTHS  # noqa: E402
from plugins.utils import coerce_params  # noqa: E402
from tests.test_macro_ensemble import HAS_XGBOOST, _make_db  # noqa: E402
from tests.test_macro_gbdt import _make_macro_cache_usdjpy_only  # noqa: E402

MODS = {"M-1": mei.m1mod, "M-2": mei.m2mod, "M-4": mei.m4mod}


def _horizons() -> set:
    return {m.LABEL_HORIZON_MONTHS for m in MODS.values()}


@pytest.mark.skipif(not HAS_XGBOOST, reason="xgboost 未インストール")
def test_both_embargos_reach_every_model(monkeypatch):
    db, prices, fin, companies = _make_db()
    # 検体のマクロは 1 系列だけなので、読む特徴量もそれに絞る（ほかの設定は本番の既定のまま）。
    # 次の 2 つは、月数をまたいで使い回す壊れ方を必ず見つけるための条件。どちらが欠けても、壊したまま通る:
    #   - M-1 にもマクロを使わせる（切ると、毎回作る空の辞書で使い回しの鍵がずれる）
    #   - 断面のキャッシュを広げる（今の上限 1 では、M-2 の断面が M-1 の断面を追い出すので使い回しが起きない）
    macro = _make_macro_cache_usdjpy_only(prices)
    only = {"use_macro": True, "macro_features": ["macro_usdjpy_yoy"]}
    monkeypatch.setitem(mei.ms._CACHE_MAXSIZE_BY_NS, "build_snapshots", 8)
    monkeypatch.setattr("database.non_tradable_codes", lambda _db: set())
    seen: dict = defaultdict(set)
    for short, mod in MODS.items():
        monkeypatch.setattr(mod, "load_data", lambda _db, with_volume=True: (prices, fin, companies))
        monkeypatch.setattr(mod, "preload_macro", lambda *_a, **_kw: macro)
        monkeypatch.setattr(mod, "get_producer_scores", lambda *_a, **_kw: {})

        def spy(*a, _short=short, _real=mod.walk_forward_cv_monthly, **kw):
            seen[_short].add(kw["embargo_months"])
            return _real(*a, **kw)
        monkeypatch.setattr(mod, "walk_forward_cv_monthly", spy)
    monkeypatch.setattr(mei, "coerce_params", lambda schema, raw: coerce_params(
        schema, {**raw, **(only if "macro_features" in schema else {})}))
    for name in mei.m4mod.BASE_MODELS:
        monkeypatch.setitem(mei.m4mod.SUB_PARAM_OVERRIDES, name, only)

    results = mei._run(db)

    assert not {k: r["error"] for k, r in results.items() if "error" in r}
    assert dict(seen) == {short: {0, 12} for short in MODS}
    for short in MODS:                 # 空ける月数が多いほど、採点できる期は減る
        assert results[(short, 0)]["n_periods"] > results[(short, 12)]["n_periods"] > 0
    assert _horizons() == {LABEL_HORIZON_MONTHS}


def test_the_horizon_is_restored_after_a_failure():
    with pytest.raises(RuntimeError), mei._embargo(0):
        assert _horizons() == {0}
        raise RuntimeError("途中で失敗")
    assert _horizons() == {LABEL_HORIZON_MONTHS}


class _FakeModel:
    def __init__(self, name: str, fails: bool):
        self.name, self.fails = name, fails

    def params_schema(self) -> dict:
        return {}

    def execute(self, params, db) -> dict:
        if self.fails:
            raise TypeError("本番の引数が増えた")
        return {"oof_backtest": {"rank_ic": {"mean": 0.02, "std": 0.1, "n": 5}, "n_periods": 5}}


@pytest.mark.parametrize("broken,code", [(None, 0), ("macro_risk_return", 1)], ids=["all_ok", "one_fails"])
def test_exit_code_says_whether_every_condition_ran(monkeypatch, capsys, broken, code):
    db = MagicMock()
    monkeypatch.setattr(mei, "SessionLocal", lambda: db)
    monkeypatch.setattr(mei, "get_plugin", lambda name: _FakeModel(name, fails=name == broken))
    assert mei.main([]) == code
    out = capsys.readouterr().out
    assert out.count("'ic_mean': 0.02") == (6 if broken is None else 4)      # 残りの条件は最後まで回る
    assert ("FAILED: M-1 embargo=0, M-1 embargo=12" in out) is (broken is not None)
    assert db.rollback.called is (broken is not None)                        # 壊れたセッションを次の条件へ渡さない
    out.encode("cp932")                                                      # Windows のリダイレクトで落ちない
