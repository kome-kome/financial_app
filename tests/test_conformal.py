"""コンフォーマル予測区間（Issue #365）のユニットテスト。

M-2（macro_gbdt）に確実性軸 r1_prime を与える分割コンフォーマルの中核ロジック:
  - conformal_bucket_halfwidths: OOF 残差 |resid| の τ 分位をバケット粒度で集計
  - conformal_halfwidth_for: bucket→sector→global フォールバック解決
  - oof_backtest の honest walk-forward 被覆診断（interval_coverage）

同じ残差から作る R3 との違い（サイズ三分位の境目を決める月）・各モデルの `execute` が R3 と r1_prime を正しい社へ
渡すこと・共通部への依存の向きもここで縛る。
"""
import ast
import math
from collections import defaultdict
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from plugins import get_plugin, list_plugins
from plugins.macro_snapshots import (
    conformal_bucket_halfwidths,
    conformal_halfwidth_for,
    oof_backtest,
    r3_buckets,
    CONFORMAL_TAU,
    R3_MIN_BUCKET_N,
)
from plugins.utils import coerce_params

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"


def _resid(vals):
    """|resid| のリスト vals を (yhat, ytrue) ペアへ（yhat=0, ytrue=val≥0 → |resid|=val）。"""
    return [(0.0, v) for v in vals]


class TestBucketHalfwidths:
    def test_bucket_quantile_matches_numpy(self):
        res = {"2020-01": _resid([0.1, 0.2, 0.3, 0.4])}
        meta = {"2020-01": [("X", 10), ("X", 11), ("X", 12), ("X", 13)]}
        d = conformal_bucket_halfwidths(res, meta, tau=0.9, min_bucket=3)
        hw = conformal_halfwidth_for("X", 10, d)
        assert hw == pytest.approx(float(np.quantile([0.1, 0.2, 0.3, 0.4], 0.9)))

    def test_fallback_bucket_to_sector_to_global(self):
        res = {"2020-01": _resid([0.1, 0.2, 0.3, 0.9, 0.8, 0.7])}
        meta = {"2020-01": [("X", 5), ("X", 100), ("X", 100),
                            ("Y", 5), ("Y", 100), ("Y", 100)]}
        d = conformal_bucket_halfwidths(res, meta, tau=0.9, min_bucket=2)
        # X の小型（size=5）は S バケット1標本（<min_bucket）→ X sector へフォールバック
        assert conformal_halfwidth_for("X", 5, d) == pytest.approx(float(np.quantile([0.1, 0.2, 0.3], 0.9)))
        # 未知業種 → global へフォールバック
        assert conformal_halfwidth_for("Z", 5, d) == pytest.approx(d["global"])

    def test_global_always_available_with_residuals(self):
        res = {"2020-01": _resid([0.1, 0.2, 0.3])}
        meta = {"2020-01": [(None, None), (None, None), (None, None)]}
        d = conformal_bucket_halfwidths(res, meta, tau=0.9, min_bucket=100)
        assert d["global"] is not None
        assert conformal_halfwidth_for(None, None, d) == pytest.approx(d["global"])

    def test_empty_data_returns_none(self):
        assert conformal_halfwidth_for("X", 10, {}) is None
        d = conformal_bucket_halfwidths({}, {}, tau=0.9)
        assert d["global"] is None
        assert conformal_halfwidth_for("X", 10, d) is None

    def test_default_tau(self):
        res = {"2020-01": _resid([0.1] * 30)}
        meta = {"2020-01": [("X", 10)] * 30}
        d = conformal_bucket_halfwidths(res, meta)
        assert d["tau"] == CONFORMAL_TAU


class TestSizeThresholdMonths:
    def test_r3_and_r1_prime_draw_the_size_line_from_different_months(self):
        """サイズ三分位の境目は、R3 が残差のある月だけ・r1_prime が全部の月から決める。

        計算が 2 か所に複製されていたころは「同一」と書かれていて、違いに気づけなかった。そろえると、R3（画面の値と
        足切り）か r1_prime（保存値と月ごとの写し）が変わるので、変えるときに分かって変えられるよう値で固定する。"""
        meta = {"2020-01": [("X", 1.0), ("X", 2.0), ("X", 3.0)],     # 残差の無い月
                "2020-02": [("X", 10.0), ("X", 20.0), ("X", 30.0)]}
        res = {"2020-02": _resid([0.1, 0.2, 0.3])}
        assert r3_buckets(res, meta)["thresholds"] == (20.0, 30.0)
        assert conformal_bucket_halfwidths(res, meta)["thresholds"] == (3.0, 20.0)


class TestEachCompanyGetsItsOwnValues:
    """各モデルの `execute` が返す R3 と r1（＝r1_prime）は、その社の業種×規模の残差から作られている。

    ほかの検体は全社が同じ業種・同じ総資産で、業種のキーや社の並びを取り違えても値が変わらない。ここは 6 社を
    2 業種×3 規模にして 1 社＝1 区分とし、`oof_backtest` に渡った残差から社ごとに計算し直した値と比べる。"""

    @staticmethod
    def _six_companies():
        """総資産は社の順に大きくなる検体なので、業種を 1 社おきに替えると 1 社＝1 区分になる。"""
        from tests.test_macro_transformer import _make_data
        prices, seq_rows, fin, companies = _make_data(n_companies=6)
        for k, ec in enumerate(sorted(companies)):
            companies[ec].industry = fin[ec][0].industry = ("業種A", "業種B")[k % 2]
            for w, row in enumerate(prices[ec]):
                row.close_last *= math.exp(0.003 * k * w)   # 財務と結びつく傾き（無いと M-1 は列を 1 つも選べず止まる）
        return prices, seq_rows, fin, companies

    @staticmethod
    def _execute(name, data):
        if name == "macro_transformer":
            from tests.test_save_scores import _run_m7
            return _run_m7(data)
        prices, _seq_rows, fin, companies = data
        plugin = get_plugin(name)
        with patch(f"plugins.{name}.load_data", return_value=(prices, fin, companies)), \
             patch(f"plugins.{name}.preload_macro", return_value={}), \
             patch(f"plugins.{name}.get_producer_scores", return_value={}):
            return plugin.execute(coerce_params(plugin.params_schema(), {"use_macro": False}), MagicMock())

    @pytest.mark.parametrize("name", ["macro_risk_return", "macro_gbdt", "macro_enet", "macro_transformer"])
    def test_r3_and_r1_come_from_the_companys_own_residuals(self, name, monkeypatch):
        monkeypatch.setattr("database.non_tradable_codes", lambda _db: set())   # MagicMock の db では組めない（#780）
        seen: dict = {}

        def spy_oof(resid, **kw):
            seen.update(resid=resid, ids=kw["meta_by_ym"])
            return oof_backtest(resid, **kw)

        monkeypatch.setattr(f"plugins.{name}.oof_backtest", spy_oof)
        has_interval = name != "macro_risk_return"      # M-1 の r1 は OLS の予測 SE で、残差からは作らない
        if has_interval:
            # 本番の下限 20 件では 6 社とも全体の値に落ち、取り違えが見えない。下限だけ下げる
            monkeypatch.setattr(f"plugins.{name}.conformal_bucket_halfwidths",
                                lambda resid, meta: conformal_bucket_halfwidths(resid, meta, min_bucket=R3_MIN_BUCKET_N))
        res = self._execute(name, self._six_companies())

        errors = defaultdict(list)
        for ym, pairs in seen["resid"].items():
            for (ec, _industry), (yhat, y) in zip(seen["ids"][ym], pairs, strict=True):
                errors[ec].append(y - yhat)
        assert len(errors) == 6 and min(map(len, errors.values())) >= R3_MIN_BUCKET_N

        def check(key, expected):
            vals = sorted(expected.values())
            assert min(b - a for a, b in zip(vals, vals[1:])) > 1e-4, f"{key} が社どうしで近く、取り違えが見えない"
            assert {r["edinet_code"]: r[key] for r in res["results"]} == pytest.approx(expected, abs=1e-6)

        check("r3", {ec: math.sqrt(sum(e * e for e in errs) / len(errs)) for ec, errs in errors.items()})
        if has_interval:
            check("r1", {ec: float(np.quantile(np.abs(errs), CONFORMAL_TAU)) for ec, errs in errors.items()})


def _names_in_code(path: Path) -> set[str]:
    """コードに出てくるモジュール・プラグインの名前。コメントと、文章の中の名前は数えない。

    import 文だけを見ると、`get_plugin("名前")`・`importlib`・`plugins.名前` の形で頼っていても気づけない。"""
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            found.update(a.name.rsplit(".", 1)[-1] for a in node.names)
            if isinstance(node, ast.ImportFrom) and node.module:
                found.add(node.module.rsplit(".", 1)[-1])
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.add(node.value.rsplit(".", 1)[-1])
        elif isinstance(node, ast.Attribute):
            found.add(node.attr)
    return found


class TestDependencyDirection:
    """計算を共有する向きは「モデル → macro_snapshots」だけ（ADR-0003 決定 3）。

    本番の M-2・M-6 は R3 の計算のためだけに比較用の M-1 を import していて、M-1 を直す・外すと本番が一緒に
    壊れる形だった。逆戻りしてもほかのテストは落ちないので、ここで照合する。"""

    # M-1 の名前が出てよいファイルと、その理由
    M1_ALLOWED = {
        "macro_risk_return.py": "M-1 自身",
        "macro_ensemble.py": "退役した M-4。M-1 を基底の 1 つとして `get_plugin` で回す",
        "progress.py": "進捗の登録表",
        "recommend.py": "おすすめ銘柄の μ̂ の出所の選択肢（既定は使わない）",
    }

    def test_m1_is_named_only_where_allowed(self):
        users = {p.name for p in PLUGINS.glob("*.py") if "macro_risk_return" in _names_in_code(p)}
        assert users == set(self.M1_ALLOWED), "共有する計算は M-1 ではなく macro_snapshots.py へ置く"

    def test_shared_module_names_no_model(self):
        # 予測モデル（M-1〜M-7）だけを見る。net_cash_analysis の式を借りるのは可（式の写しを作らないため）
        models = {type(p).__module__.rsplit(".", 1)[-1] for p in list_plugins() if p.name.startswith("macro_")}
        assert {"macro_risk_return", "macro_gbdt", "macro_enet"} <= models
        assert _names_in_code(PLUGINS / "macro_snapshots.py") & models == set()


class TestOofCoverage:
    def test_coverage_keys_present(self):
        res = {
            "2020-01": _resid(list(np.linspace(0.0, 0.4, 30))),
            "2020-02": _resid(list(np.linspace(0.0, 0.4, 30))),
            "2020-03": _resid(list(np.linspace(0.0, 0.4, 30))),
        }
        bt = oof_backtest(res, n_quantiles=3)
        assert bt["interval_tau"] == CONFORMAL_TAU
        assert bt["interval_halfwidth"] is not None
        assert bt["n_interval_calib"] > 0
        assert 0.0 <= bt["interval_coverage"] <= 1.0

    def test_coverage_near_tau_for_stationary_residuals(self):
        rng = np.random.RandomState(0)
        res = {f"2020-{m:02d}": _resid(list(np.abs(rng.normal(0, 0.1, 200))))
               for m in range(1, 8)}
        bt = oof_backtest(res, n_quantiles=5, tau=0.9)
        assert bt["interval_coverage"] == pytest.approx(0.9, abs=0.05)

    def test_coverage_none_when_insufficient(self):
        res = {"2020-01": _resid([0.1, 0.2])}
        bt = oof_backtest(res, n_quantiles=2)
        assert bt["interval_coverage"] is None
        assert bt["n_interval_calib"] == 0


class TestReadProducerFillsR1Prime:
    def test_read_producer_scores_returns_r1_prime(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from database import Base, replace_macro_gbdt_scores
        from plugins.macro_gbdt import plugin as m2

        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        db = sessionmaker(bind=engine)()
        replace_macro_gbdt_scores(db, [
            {"edinet_code": "E1", "mu": 0.12, "r1_prime": 0.3},
            {"edinet_code": "E2", "mu": -0.05},
        ], "2026-06-26")

        with patch("plugins.macro_gbdt.get_producer_scores", return_value={}):
            out = m2.read_producer_scores(db, macro_snapshot=None)
        assert out["E1"]["mu"] == pytest.approx(0.12)
        assert out["E1"]["r1_prime"] == pytest.approx(0.3)
        assert out["E2"]["r1_prime"] is None
