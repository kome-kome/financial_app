"""tests/test_macro_risk_return.py — M-1 Phase B: MacroRiskReturnPlugin"""
import math
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from collections import defaultdict

import pytest

from plugins.macro_risk_return import (
    MacroRiskReturnPlugin,
    _pareto_frontier,
    _realized_vol,
    _macro_from_cache,
)
from plugins.macro_snapshots import _size_bucket, r3_buckets, r3_for
from plugins.utils import coerce_params


# ── フィクスチャ ──────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _no_tradable_lookup(monkeypatch):
    """結果表の母集団判定（#806）を素通しにする（M-2/M-3/M-6 のテストと同じ）。

    このファイルの execute は MagicMock の db で回すことが多く、`stale_price_codes` の
    比較式（`sub.c.d < cutoff`）が組めず TypeError になる。母集団の判定そのものはここの
    主題ではなく、tests/test_tradable_universe.py が実 DB（SQLite）で縛る。空集合なら
    results は全社のまま＝変更前と同じなので、既存の assert はそのまま読める。
    """
    monkeypatch.setattr("database.non_tradable_codes", lambda db: set())


def _make_price(trade_date: str, close_last: float):
    return SimpleNamespace(trade_date=trade_date, close_last=close_last)


def _make_fin(period_end_str: str, **kwargs):
    """load_data の列指定クエリが返す行（FIN_LOAD_FIELDS 順の tuple・Issue #459）。

    `_load_data_impl` は ORM 行ではなく tuple を受け取って `_FinRow` へ組み直すので、
    モックも同じ形にする（**行の幅で分岐せず要求した列で決める**＝本物とズレたら落ちる）。
    """
    from plugins.macro_snapshots import FIN_LOAD_FIELDS

    values = {f: None for f in FIN_LOAD_FIELDS}
    values.update(
        edinet_code="E01234",
        sec_code="1234",
        company_name="テスト株式会社",
        industry="製造業",
        period_end=date.fromisoformat(period_end_str),
        per=15.0, pbr=1.2, roe=8.0, roa=4.0, equity_ratio=55.0,
        de_ratio=0.4, cf_ratio=9.0, eps_growth=5.0, op_growth=6.0,
        rd_intensity=2.0, da_intensity=3.0,
        z_op_margin=0.5, z_roe=0.3, z_cf_ratio=0.1,
        op_margin=8.0, net_margin=5.0, asset_turnover=0.8,
        div_yield=2.0, rev_growth=4.0, nc_ratio=0.1,
        bs_total_assets=1.0e5,  # R3 サイズ代理（総資産）
    )
    values.update(kwargs)
    return tuple(values[f] for f in FIN_LOAD_FIELDS)


def _weekly_prices(ref: date, n_weeks: int = 60, base: float = 1000.0, drift: float = 0.001):
    rows = []
    for i in range(n_weeks, 0, -1):
        d = (ref - timedelta(days=i * 7)).isoformat()
        rows.append(_make_price(d, base * math.exp(drift * (n_weeks - i))))
    return rows


# ── _pareto_frontier ─────────────────────────────────────────────────────────

class TestParetoFrontier:

    def test_simple_domination(self):
        items = [
            {"edinet_code": "A", "r2": 0.1, "mu_raw": 0.2},  # 非劣
            {"edinet_code": "B", "r2": 0.3, "mu_raw": 0.1},  # A に劣後
        ]
        pareto = _pareto_frontier(items)
        assert "A" in pareto
        assert "B" not in pareto

    def test_no_domination(self):
        items = [
            {"edinet_code": "A", "r2": 0.1, "mu_raw": 0.1},
            {"edinet_code": "B", "r2": 0.3, "mu_raw": 0.3},
        ]
        pareto = _pareto_frontier(items)
        assert pareto == {"A", "B"}

    def test_single_item(self):
        items = [{"edinet_code": "A", "r2": 0.2, "mu_raw": 0.1}]
        assert _pareto_frontier(items) == {"A"}

    def test_three_items(self):
        # A(低リスク・中リターン)、B(中・高)、C(高リスク・低リターン)
        # A と B は互いを支配しない → 両方非劣。C は A に劣後。
        items = [
            {"edinet_code": "A", "r2": 0.1, "mu_raw": 0.2},  # 非劣
            {"edinet_code": "B", "r2": 0.3, "mu_raw": 0.4},  # 非劣
            {"edinet_code": "C", "r2": 0.3, "mu_raw": 0.2},  # B に劣後（同リスク・低リターン）
        ]
        pareto = _pareto_frontier(items)
        assert "A" in pareto
        assert "B" in pareto
        assert "C" not in pareto


# ── _realized_vol ─────────────────────────────────────────────────────────────

class TestRealizedVol:

    def test_basic(self):
        ref = date(2025, 6, 1)
        rows = _weekly_prices(ref, n_weeks=60, base=1000.0, drift=0.0)
        vol = _realized_vol(rows, ref.isoformat())
        assert vol is not None
        assert vol >= 0.0

    def test_no_future_leak(self):
        """ref_date より未来のデータを含めても結果が変わらない。"""
        ref = date(2025, 6, 1)
        rows_past = _weekly_prices(ref, n_weeks=60)
        future = _make_price("2026-01-01", 9999.0)
        rows_with_future = rows_past + [future]
        vol_past = _realized_vol(rows_past, ref.isoformat())
        vol_mixed = _realized_vol(rows_with_future, ref.isoformat())
        assert vol_past == vol_mixed

    def test_insufficient_data_returns_none(self):
        rows = [_make_price("2025-01-01", 1000.0)]
        assert _realized_vol(rows, "2025-06-01") is None


# ── _macro_from_cache ────────────────────────────────────────────────────────

class TestMacroFromCache:

    def _build_cache(self, ref: date) -> dict:
        cache: dict[str, dict[str, float]] = {}
        for i in range(400, 0, -1):
            d = (ref - timedelta(days=i)).isoformat()
            cache.setdefault("USDJPY", {})[d] = 130.0 if i > 330 else 150.0
        return cache

    def test_yoy_calculation(self):
        ref = date(2025, 6, 1)
        cache = self._build_cache(ref)
        result = _macro_from_cache(cache, ref.isoformat(), ["macro_usdjpy_yoy"])
        val = result.get("macro_usdjpy_yoy")
        assert val is not None
        assert abs(val - (150 - 130) / 130) < 0.01

    def test_empty_cache_returns_none(self):
        result = _macro_from_cache({}, "2025-06-01", ["macro_usdjpy_yoy"])
        assert result["macro_usdjpy_yoy"] is None

    def test_monthly_series_forward_fill(self):
        """月次系列で30日窓内に観測がなくても前月の値を forward-fill して None にならない。
        JP10Y_FRED シナリオ: 最終観測2025-05-01、ref=2025-06-15（5/1 は30日窓外）。"""
        ref = date(2025, 6, 15)
        cache: dict[str, dict[str, float]] = {}
        # 月次データを2020-01〜2025-05 で用意（zscore に必要な20件超・値に変動あり）
        d = date(2020, 1, 1)
        i = 0
        while d <= date(2025, 5, 1):
            cache.setdefault("JP10Y_FRED", {})[d.isoformat()] = 0.3 + i * 0.02
            m, y = d.month + 1, d.year
            if m > 12:
                m, y = 1, y + 1
            d = date(y, m, 1)
            i += 1

        result = _macro_from_cache(cache, ref.isoformat(), ["macro_jp10y_fred_zscore"])
        # 30日窓（5/16〜6/15）に観測なし → 5/1 を forward-fill → None にならないこと
        assert result["macro_jp10y_fred_zscore"] is not None

    # ── 低頻度系列（Issue #379）: 変換が構造的に None になり strict の M-1 が全滅した回帰 ──

    def _quarterly(self, code: str, ref: date, years: int = 10) -> dict:
        """四半期系列（92日間隔・本番 JP_REAL_GDP 相当）。"""
        cache: dict[str, dict[str, float]] = {code: {}}
        d = ref - timedelta(days=92 * 4 * years)
        i = 0
        while d <= ref:
            cache[code][d.isoformat()] = 100.0 + i
            d += timedelta(days=92)
            i += 1
        return cache

    def _semiannual(self, code: str, ref: date, years: int = 30) -> dict:
        """年2回系列（183日間隔・本番 IMF WEO 相当）。"""
        cache: dict[str, dict[str, float]] = {code: {}}
        d = ref - timedelta(days=183 * 2 * years)
        i = 0
        while d <= ref:
            cache[code][d.isoformat()] = 1.0 + (i % 7) * 0.3
            d += timedelta(days=183)
            i += 1
        return cache

    def test_quarterly_yoy_not_none(self):
        """四半期系列の yoy: 前年同期±30日窓に点が無くても ffill で値が出る（#379）。"""
        ref = date(2025, 6, 28)
        cache = self._quarterly("JP_REAL_GDP", ref)
        val = _macro_from_cache(cache, ref.isoformat(), ["macro_jp_real_gdp_yoy"])["macro_jp_real_gdp_yoy"]
        assert val is not None, "四半期 yoy が None（#379 の回帰）"

    def test_semiannual_zscore_not_none(self):
        """年2回系列の zscore: 5年窓に20点入らなくても直近20点で算出する（#379）。"""
        ref = date(2025, 6, 28)
        cache = self._semiannual("JP_WEO_GDP_FCAST", ref)
        val = _macro_from_cache(cache, ref.isoformat(),
                                ["macro_jp_weo_gdp_fcast_zscore"])["macro_jp_weo_gdp_fcast_zscore"]
        assert val is not None, "年2回 zscore が None（#379 の回帰）"

    def test_sparse_history_below_minimum_still_none(self):
        """全履歴でも点数が足りない系列は従来どおり None（無条件に値を捏造しない）。"""
        ref = date(2025, 6, 28)
        cache = {"JP_WEO_GDP_FCAST": {
            (ref - timedelta(days=183 * i)).isoformat(): 1.0 + i for i in range(1, 4)}}  # 3点のみ
        val = _macro_from_cache(cache, ref.isoformat(),
                                ["macro_jp_weo_gdp_fcast_zscore"])["macro_jp_weo_gdp_fcast_zscore"]
        assert val is None

    def test_high_frequency_values_unchanged(self):
        """高頻度系列（日次）の値はフォールバック導入前と不変（回帰防止）。"""
        ref = date(2025, 6, 1)
        cache = self._build_cache(ref)
        val = _macro_from_cache(cache, ref.isoformat(), ["macro_usdjpy_yoy"])["macro_usdjpy_yoy"]
        assert abs(val - (150 - 130) / 130) < 0.01   # 既存 test_yoy_calculation と同値

    def test_no_leak_future_points_excluded(self):
        """ffill/点数フォールバックとも ref_date より未来の点を一切使わない（リーク防止）。"""
        ref = date(2025, 6, 28)
        cache = self._quarterly("JP_REAL_GDP", ref)
        base = _macro_from_cache(cache, ref.isoformat(), ["macro_jp_real_gdp_yoy"])["macro_jp_real_gdp_yoy"]
        for k in range(1, 9):    # 未来に極端な値を追加しても結果は変わらない
            cache["JP_REAL_GDP"][(ref + timedelta(days=92 * k)).isoformat()] = 1e6
        after = _macro_from_cache(cache, ref.isoformat(), ["macro_jp_real_gdp_yoy"])["macro_jp_real_gdp_yoy"]
        assert after == base


# ── params_schema + coerce_params ────────────────────────────────────────────

class TestParamsSchema:

    def setup_method(self):
        self.plugin = MacroRiskReturnPlugin()
        self.schema = self.plugin.params_schema()

    def test_schema_keys(self):
        for key in ["lambda_risk", "risk_axis", "fin_features", "top_n"]:
            assert key in self.schema

    def test_coerce_defaults(self):
        result = coerce_params(self.schema, {})
        assert result["lambda_risk"] == 0.0       # #1040 で 1.0 → 0（表は μ̂ の順）
        assert result["risk_axis"] == "r2"
        assert isinstance(result["fin_features"], list)
        assert result["top_n"] == 30

    def test_coerce_lambda_bounds(self):
        with pytest.raises(ValueError):
            coerce_params(self.schema, {"lambda_risk": -0.1})
        with pytest.raises(ValueError):
            coerce_params(self.schema, {"lambda_risk": 5.1})  # max=5.0 (#215 拡張)

    def test_coerce_invalid_risk_axis(self):
        with pytest.raises(ValueError):
            coerce_params(self.schema, {"risk_axis": "r99"})

    def test_coerce_r1_r3_axis_invalid(self):
        """R1/R3 は効用軸から除外（#215 リスク軸再編）：選択肢として拒否される。"""
        with pytest.raises(ValueError):
            coerce_params(self.schema, {"risk_axis": "r1"})
        with pytest.raises(ValueError):
            coerce_params(self.schema, {"risk_axis": "r3"})

    def test_coerce_r_macro_axis_valid(self):
        """r_macro が有効な risk_axis 値として受理される（#215）。"""
        result = coerce_params(self.schema, {"risk_axis": "r_macro"})
        assert result["risk_axis"] == "r_macro"

    def test_default_fin_features_include_price_free(self):
        """既定の財務特徴量に価格フリーの roa・eps_growth が混合されている。"""
        result = coerce_params(self.schema, {})
        assert set(result["fin_features"]) == {
            "per", "pbr", "roe", "equity_ratio", "roa", "eps_growth"
        }

    def test_coerce_new_fin_features(self):
        """追加した価格フリー特徴量が fin_features 選択肢として受理される。"""
        result = coerce_params(
            self.schema,
            {"fin_features": ["roa", "cf_ratio", "de_ratio", "eps_growth", "op_growth"]},
        )
        assert result["fin_features"] == ["roa", "cf_ratio", "de_ratio", "eps_growth", "op_growth"]

    def test_coerce_invalid_fin_feature_rejected(self):
        with pytest.raises(ValueError):
            coerce_params(self.schema, {"fin_features": ["not_a_feature"]})

    def test_macro_features_default(self):
        """macro_features の既定は全選択肢から「除外セット」を引いた集合（#358 で全系列を
        既定 ON にしたが、#381 で FRED の ICE BofA 3年窓制限に律速される HY_OAS/IG_OAS は
        strict の学習窓を壊すため除外。#404 で昇格ゲート未通過の新規系列も同様に除外）。
        過剰選択は LassoLarsIC(BIC) が抑える。"""
        from plugins.macro_risk_return import MACRO_FEATURE_OPTIONS
        from plugins.macro_snapshots import (
            _GATE_REJECTED_FEATURES,
            _PENDING_EVAL_FEATURES,
            _STRICT_TRUNCATED_FEATURES,
        )
        result = coerce_params(self.schema, {})
        option_values = [o["value"] for o in MACRO_FEATURE_OPTIONS]
        excluded = (_STRICT_TRUNCATED_FEATURES | _PENDING_EVAL_FEATURES
                    | _GATE_REJECTED_FEATURES)
        assert result["macro_features"] == [v for v in option_values if v not in excluded]
        # コモディティ8系列＋非ICE信用代替 BAA は既定に含まれる
        for k in ("macro_bcom_yoy", "macro_copper_yoy", "macro_platinum_yoy", "macro_baa_spread_zscore"):
            assert k in result["macro_features"]
        # ICE BofA 系列は既定から外れる（選択肢としては残る）
        assert "macro_hy_oas_zscore" not in result["macro_features"]
        assert "macro_ig_oas_zscore" not in result["macro_features"]

    def test_macro_features_accepts_nikkei(self):
        result = coerce_params(
            self.schema, {"macro_features": ["macro_nikkei225_yoy"]}
        )
        assert result["macro_features"] == ["macro_nikkei225_yoy"]

    def test_macro_features_invalid_rejected(self):
        # macro_data 蓄積の無い系列（JP10Y は収集失敗で未公開）は選択肢外として reject される。
        with pytest.raises(ValueError):
            coerce_params(self.schema, {"macro_features": ["macro_jp10y_zscore"]})

    def test_macro_features_accepts_exposed_commodities_and_eurjpy(self):
        """#218 フェーズ1: 既収集の EURJPY・WTI・GOLD が選択可能・正しく結線される。"""
        from plugins.macro_risk_return import _MACRO_MAP
        assert _MACRO_MAP["macro_eurjpy_yoy"] == ("EURJPY", "yoy")
        assert _MACRO_MAP["macro_wti_yoy"] == ("WTI", "yoy")
        assert _MACRO_MAP["macro_gold_yoy"] == ("GOLD", "yoy")
        result = coerce_params(
            self.schema,
            {"macro_features": ["macro_eurjpy_yoy", "macro_wti_yoy", "macro_gold_yoy"]},
        )
        assert result["macro_features"] == [
            "macro_eurjpy_yoy", "macro_wti_yoy", "macro_gold_yoy"
        ]

    def test_macro_features_topix_accepted(self):
        """#250: TOPIX 指数 ^TPX 廃止に伴い収集を ETF 1306.T へ修正し、YoY で公開。"""
        from plugins.macro_risk_return import _MACRO_MAP
        assert _MACRO_MAP["macro_topix_yoy"] == ("TOPIX", "yoy")
        result = coerce_params(self.schema, {"macro_features": ["macro_topix_yoy"]})
        assert result["macro_features"] == ["macro_topix_yoy"]

    def test_macro_features_japan_real_economy_accepted(self):
        """#250: 日本実体経済指標（GDP・失業率・貿易収支）を選択可能。鉱工業生産は #253 で除外中。"""
        jp = [
            "macro_jp_real_gdp_yoy", "macro_jp_unemp_zscore",
            "macro_jp_trade_bal_zscore",
        ]
        result = coerce_params(self.schema, {"macro_features": jp})
        assert result["macro_features"] == jp

    def test_macro_map_has_nikkei(self):
        """_MACRO_MAP に NIKKEI225(YoY) が結線されている。"""
        from plugins.macro_risk_return import _MACRO_MAP
        assert _MACRO_MAP["macro_nikkei225_yoy"] == ("NIKKEI225", "yoy")

    def test_use_momentum_default_off(self):
        """use_momentum の既定は OFF。**M-1 でも実測して棄却した**（#583・2026-09-04）。

        導入時の理由は「マクロ ON のままで walk-forward CV を成立させる」（週次株価が約2年
        しかなく ON では 0 fold だった）。**その制約は #198 のバックフィルで解けている**ので、
        M-1 の strict（`macro_nan_ok=False`）母集団で測り直した（`python -m
        scripts.momentum_gate --models risk_return --windows 3,6,12,18,24`）:

          共通 (ym,ec) 域 32,438件・全条件 11 fold で **10検定すべて非有意**
          （補正後 α=0.00500）。標準の 12-1 モメンタムは共通域で **−0.0792**（p=0.093）と負。

        raw の母集団のままなら窓を伸ばすほど改善して見える（+0.1334 → +0.1793）が、
        **差の 91〜93% は母集団が縮んだ効果**だった（ADR-0045 と同型）。
        """
        result = coerce_params(self.schema, {})
        assert result["use_momentum"] is False

    def test_use_momentum_can_enable(self):
        result = coerce_params(self.schema, {"use_momentum": True})
        assert result["use_momentum"] is True

    def test_new_price_free_fin_features_accepted(self):
        """追加した価格フリー特徴量（収益性・成長・財務健全性）が受理される。"""
        feats = ["op_margin", "net_margin", "asset_turnover", "rev_growth", "nc_ratio"]
        result = coerce_params(self.schema, {"fin_features": feats})
        assert result["fin_features"] == feats

    def test_div_yield_fin_feature_accepted(self):
        """配当利回り（バリュー因子）が fin_features 選択肢として受理される。"""
        result = coerce_params(self.schema, {"fin_features": ["div_yield"]})
        assert result["fin_features"] == ["div_yield"]


# ── _select_macro_features (BIC が有効特徴量を選ぶ) ──────────────────────────

class TestSelectMacroFeatures:

    def _make_samples(self, n: int = 200) -> dict[str, list]:
        """y = 2*x0 - x1 + noise の合成データ。BIC が x0, x1 を選びノイズ列を落とすことを確認。"""
        import random
        rng = random.Random(42)
        samples: dict[str, list] = defaultdict(list)
        for i in range(n):
            x0 = rng.gauss(0, 1)
            x1 = rng.gauss(0, 1)
            x_noise = rng.gauss(0, 1)
            y = 2.0 * x0 - 1.0 * x1 + rng.gauss(0, 0.3)
            ym = f"2024-{(i % 12) + 1:02d}"
            samples[ym].append(([x0, x1, x_noise], y))
        return dict(samples)

    def test_bic_selects_informative_features(self):
        plugin = MacroRiskReturnPlugin()
        samples = self._make_samples(300)
        selected = plugin._select_macro_features(
            samples, ["x0", "x1", "x_noise"], max_features=3
        )
        # x0, x1 は選ばれるはず（ノイズ列は BIC で落とされる可能性大）
        assert "x0" in selected
        assert "x1" in selected

    def test_bic_respects_max_features(self):
        plugin = MacroRiskReturnPlugin()
        feat_names = [f"f{i}" for i in range(10)]
        # 全列をランダムノイズにして max_features=2 で上限が守られることを確認
        import random
        rng = random.Random(0)
        fixed_samples: dict[str, list] = {"2024-01": [
            ([rng.gauss(0, 1) for _ in range(10)], rng.gauss(0, 1))
            for _ in range(50)
        ]}
        selected = plugin._select_macro_features(fixed_samples, feat_names, max_features=2)
        assert len(selected) <= 2

    def test_bic_empty_samples_returns_empty(self):
        plugin = MacroRiskReturnPlugin()
        result = plugin._select_macro_features({}, ["f0", "f1"])
        assert result == []


# ── R3: セクター×サイズ・バケット CV-RMSE ─────────────────────────────────────

class TestR3Buckets:

    def test_size_bucket(self):
        th = (50.0, 100.0)
        assert _size_bucket(10, th) == "S"
        assert _size_bucket(70, th) == "M"
        assert _size_bucket(150, th) == "L"
        # 欠損・閾値なし・非正は None
        assert _size_bucket(None, th) is None
        assert _size_bucket(10, None) is None
        assert _size_bucket(0, th) is None

    def test_bucket_rmse_by_sector_size(self):
        """セクター×サイズ三分位ごとに残差 RMSE が分離して算出される。"""
        residuals, metas = [], []
        for size, err in [(1.0, 0.1), (50.0, 0.2), (100.0, 0.3)]:
            for _ in range(6):
                residuals.append((0.0, err))   # (yhat, ytrue) → 残差 = err
                metas.append(("A", size))
        r3 = r3_buckets({"2024-01": residuals}, {"2024-01": metas})

        assert r3["thresholds"] == (50.0, 100.0)  # size 1→S / 50→M / 100→L
        assert r3_for("A", 1.0, r3) == pytest.approx(0.1)
        assert r3_for("A", 50.0, r3) == pytest.approx(0.2)
        assert r3_for("A", 100.0, r3) == pytest.approx(0.3)

    def test_fallback_hierarchy(self):
        """小標本バケットは sector→global へフォールバックする。"""
        residuals, metas = [], []
        for _ in range(6):  # sector A: 十分な標本
            residuals.append((0.0, 0.1)); metas.append(("A", 10.0))
        for _ in range(2):  # sector Z: バケットもセクターも標本不足（<5）
            residuals.append((0.0, 0.5)); metas.append(("Z", 10.0))
        r3 = r3_buckets({"2024-01": residuals}, {"2024-01": metas})

        assert r3_for("A", 10.0, r3) == pytest.approx(0.1)
        expected_global = math.sqrt((6 * 0.1 ** 2 + 2 * 0.5 ** 2) / 8)
        assert r3_for("Z", 10.0, r3) == pytest.approx(expected_global)

    def test_the_sector_is_used_when_only_the_bucket_is_small(self):
        """業種×規模では標本が足りず、業種なら足りるときは業種の値を使う（全体の値へ飛ばない）。"""
        rows = [(1.0, "A", 0.1)] * 3 + [(100.0, "A", 0.3)] * 3 + [(50.0, "B", 0.5)] * 6
        r3 = r3_buckets({"2024-01": [(0.0, err) for _size, _sec, err in rows]},
                        {"2024-01": [(sec, size) for size, sec, _err in rows]})
        assert {k: n for k, (_sse, n) in r3["bucket"].items()} == {("A", "S"): 3, ("A", "L"): 3, ("B", "L"): 6}

        expected = math.sqrt((3 * 0.1 ** 2 + 3 * 0.3 ** 2) / 6)
        assert r3_for("A", 1.0, r3) == r3_for("A", 100.0, r3) == pytest.approx(expected)
        assert r3_for("B", 50.0, r3) == pytest.approx(0.5)

    def test_no_residuals_returns_none(self):
        """残差ゼロ件なら R3 は None（global も空）。"""
        r3 = r3_buckets({}, {})
        assert r3["thresholds"] is None
        assert r3_for("A", 10.0, r3) is None


# ── execute（モック DB で統合確認）────────────────────────────────────────────

class TestExecuteIntegration:

    def _build_mock_db(self, ref: date = date(2025, 6, 1), n_weeks: int = 210):
        """合成データ（3社・既定210週・6決算）で execute が通ることを確認。
        既定210週（≈48ヶ月・52週先ラベル差引後≈36ヶ月）は M-1 の walk-forward CV に
        embargo_months=12（ADR-0014）が入っても複数フォールドが残る量（#363）。120週だと
        有効月≈15 で embargo 適用時に fold が全滅するため延伸した。
        n_weeks はモメンタム（過去履歴要件）テスト用に更に延伸できる。"""
        codes = ["E01234", "E02345", "E03456"]
        bases  = [1000.0,   2000.0,   500.0]

        # (edinet_code, trade_date, close_last, volume_sum) タプル列（3社分）。
        # volume_sum は M-1 が参照しないため固定値でよい（列数のみ合わせる・Issue #317）。
        price_tuples = [
            (ec,
             (ref - timedelta(days=(n_weeks - i) * 7)).isoformat(),
             base * math.exp(0.001 * i * (1 + j * 0.2)),
             1_000_000.0)
            for j, (ec, base) in enumerate(zip(codes, bases))
            for i in range(n_weeks)
        ]

        # 各社 6期分の財務データ
        fin_list = [
            _make_fin((ref - timedelta(days=365 * (5 - y))).isoformat(),
                      edinet_code=ec,
                      year=2020 + y,
                      per=15.0 + j * 2,
                      pbr=1.2 + j * 0.3,
                      roa=4.0 + j + y * 0.5,           # 価格フリー特徴量に横断/時系列の変動を持たせる
                      eps_growth=5.0 + j * 2 + y,
                      bs_total_assets=(j + 1) * 1.0e5)  # 社ごとに S/M/L サイズを変える
            for j, ec in enumerate(codes)
            for y in range(6)
        ]

        companies = [
            SimpleNamespace(edinet_code=ec, sec_code=f"{1234 + j * 1000}",
                            name=f"テスト株式会社{j+1}", industry="製造業")
            for j, ec in enumerate(codes)
        ]

        # エンティティ識別ベースのモック（呼び出し順に依存しない）。load_weekly_prices_chunked
        # が Company.edinet_code のコード列 → StockPriceWeekly 列を分割 fetch するようになった
        # ため（Issue #311）、順序ではなく args[0] の str 表現（"table.column" / クラス repr）で
        # 振り分ける。
        def _query_side_effect(*args):
            mock_q = MagicMock()
            mock_q.filter.return_value = mock_q
            mock_q.filter_by.return_value = mock_q
            mock_q.order_by.return_value = mock_q
            mock_q.first.return_value = None
            # str(InstrumentedAttribute)="Class.attr"、str(クラス)="<class 'database.Class'>"。
            s0 = str(args[0]) if args else ""
            if "StockPriceWeekly" in s0:                 # StockPriceWeekly 列クエリ
                mock_q.all.return_value = price_tuples
            elif "Company.edinet_code" in s0:            # チャンク分割用のコード列
                mock_q.all.return_value = [(ec,) for ec in codes]
            elif "FinancialMetric" in s0:                # FinancialMetric（FIN_LOAD_FIELDS の列指定）
                mock_q.all.return_value = fin_list
            else:                                        # db.query(Company)
                mock_q.all.return_value = companies
            return mock_q

        db = MagicMock()
        db.query.side_effect = _query_side_effect
        return db

    def test_execute_minimal(self):
        plugin = MacroRiskReturnPlugin()
        schema = plugin.params_schema()
        params = coerce_params(schema, {"use_macro": False})

        db = self._build_mock_db()
        result = plugin.execute(params, db)

        assert "results" in result
        assert "cv_metrics" in result
        assert "selected_features" in result
        assert isinstance(result["results"], list)

    def test_untradable_rows_are_hidden(self):
        """廃止・価格停止の社は results から外れ、内訳が応答に出る（#806）。

        M-1 は execute で永続化しない（μ̂ の producer は macro_beta 推論バッチ）ので、
        確かめるのは返す表と件数だけ。`n_companies` はスコアを付けた全社数のまま。
        """
        plugin = MacroRiskReturnPlugin()
        params = coerce_params(plugin.params_schema(), {"use_macro": False})
        with patch("database.non_tradable_breakdown",
                   return_value={"delisted": {"E01234"}, "stale": set()}):
            result = plugin.execute(params, self._build_mock_db())

        assert {it["edinet_code"] for it in result["results"]} == {"E02345", "E03456"}
        assert result["untradable_excluded"] == {"delisted": 1, "stale": 0, "fallback": False}
        assert result["n_companies"] == 3

    def test_execute_has_oof_backtest(self):
        """execute が oof_backtest（アウトオブサンプル検証）を返す（#272・ADR-0004・M-2/M-3 と同型）。"""
        plugin = MacroRiskReturnPlugin()
        schema = plugin.params_schema()
        params = coerce_params(schema, {"use_macro": False})

        db = self._build_mock_db()
        result = plugin.execute(params, db)

        assert "oof_backtest" in result, "execute 出力に oof_backtest がない"
        oof = result["oof_backtest"]
        for k in ("n_quantiles", "n_periods", "n_periods_quantile", "n_oof_samples",
                  "quantile_returns", "rank_ic", "long_short_spread", "hit_rate"):
            assert k in oof, f"oof_backtest に '{k}' がない"
        assert set(oof["rank_ic"].keys()) == {"mean", "std", "n"}
        # embargo=12（ADR-0014）適用後も OOF fold が生存していることを検証。キー存在のみだと
        # fold 全滅（120週の旧データでは実際に 0 fold）でも緑になりサイレント空洞化する（#363）。
        # fold 生存の直接指標は n_periods / n_oof_samples を使う（M-2 と対称・データ非依存）。
        assert oof["n_periods"] > 0, "embargo 適用で OOF fold が全滅している"
        assert oof["n_oof_samples"] > 0

    def test_execute_returns_raw_risk_return_fields(self):
        """サーバーは全社の raw 値（mu_raw/r1/r2/r3）を返す。
        効用 U・パレート・top_n スライスはクライアント側の後処理へ移譲したため返さない。"""
        plugin = MacroRiskReturnPlugin()
        schema = plugin.params_schema()
        params = coerce_params(schema, {"use_macro": False, "top_n": 5})

        db = self._build_mock_db()
        result = plugin.execute(params, db)

        assert result["risk_axis"] == "r2"
        # λ・top_n はクライアント初期表示シードとしてエコーされる
        assert result["lambda_risk"] == params["lambda_risk"]
        assert result["top_n"] == 5
        for item in result["results"]:
            assert "edinet_code" in item
            assert "mu_raw" in item
            assert "r1" in item
            assert "r2" in item
            assert "r3" in item  # R3 リスク指標（float or None）
            # 後処理（U・パレート）はサーバーから除去された
            assert "utility" not in item
            assert "is_pareto" not in item

    def test_execute_returns_all_companies_not_sliced(self):
        """top_n はサーバーでスライスしない（クライアントが U で並べ替え・上位抽出する）。"""
        plugin = MacroRiskReturnPlugin()
        schema = plugin.params_schema()
        res_small = plugin.execute(
            coerce_params(schema, {"use_macro": False, "top_n": 5}), self._build_mock_db())
        res_large = plugin.execute(
            coerce_params(schema, {"use_macro": False, "top_n": 100}), self._build_mock_db())
        # top_n を変えても返却件数は同じ（= 全社）
        assert len(res_small["results"]) == len(res_large["results"])
        assert len(res_small["results"]) == res_small["n_companies"]

    def test_execute_r3_in_results(self):
        """R3 は各銘柄の raw 値（足切りゲート用）として結果に付与される（#215 ゲート降格）。"""
        plugin = MacroRiskReturnPlugin()
        schema = plugin.params_schema()
        params = coerce_params(schema, {"use_macro": False, "top_n": 5})

        db = self._build_mock_db()
        result = plugin.execute(params, db)

        for item in result["results"]:
            assert "r3" in item
            assert "mu_raw" in item

    def test_execute_r_macro_in_results(self):
        """全社 results に r_macro キーが含まれる（#215）。macro_beta 未蓄積なら None。"""
        plugin = MacroRiskReturnPlugin()
        schema = plugin.params_schema()
        params = coerce_params(schema, {"use_macro": False, "top_n": 5, "risk_axis": "r_macro"})

        db = self._build_mock_db()
        result = plugin.execute(params, db)

        assert result["risk_axis"] == "r_macro"
        for item in result["results"]:
            assert "r_macro" in item  # macro_beta 未蓄積 → None だが key は必ず存在

    def test_execute_r_macro_available_false_when_producer_empty(self):
        """#273: macro_beta 未蓄積時、r_macro_available は False（UI が risk_axis の
        r_macro 選択肢を無効化する判断材料）。"""
        plugin = MacroRiskReturnPlugin()
        schema = plugin.params_schema()
        params = coerce_params(schema, {"use_macro": False, "top_n": 5})

        result = plugin.execute(params, self._build_mock_db())

        assert result["r_macro_available"] is False
        assert all(item["r_macro"] is None for item in result["results"])

    def test_execute_r_macro_available_true_when_producer_has_data(self):
        """#273: macro_beta が1社でも蓄積済みなら r_macro_available は True。"""
        plugin = MacroRiskReturnPlugin()
        schema = plugin.params_schema()
        params = coerce_params(schema, {"use_macro": False, "top_n": 5})
        producer = {"E01234": {"mu": 0.01, "r_macro": 0.05, "r1_prime": 0.02}}

        with patch("plugins.macro_risk_return.get_producer_scores", return_value=producer):
            result = plugin.execute(params, self._build_mock_db())

        assert result["r_macro_available"] is True

    def test_execute_returns_feature_coefs(self):
        """execute は selected_features と整合する標準化係数 feature_coefs を返す。"""
        plugin = MacroRiskReturnPlugin()
        schema = plugin.params_schema()
        params = coerce_params(schema, {"use_macro": False, "top_n": 5})

        result = plugin.execute(params, self._build_mock_db())

        assert "feature_coefs" in result
        coefs = result["feature_coefs"]
        assert isinstance(coefs, dict)
        # 係数のキー集合は選択特徴量と一致し、値は float
        assert set(coefs.keys()) == set(result["selected_features"])
        assert len(coefs) == len(result["selected_features"])
        assert all(isinstance(v, float) for v in coefs.values())

    def test_execute_with_momentum(self):
        """use_momentum=True で momentum_12m1 が候補に入り execute が通る。
        モメンタムは過去履歴を要するため週次株価を延伸（n_weeks=200）して検証する。"""
        plugin = MacroRiskReturnPlugin()
        schema = plugin.params_schema()
        params = coerce_params(schema, {"use_macro": False, "use_momentum": True})

        db = self._build_mock_db(n_weeks=200)
        result = plugin.execute(params, db)

        assert "results" in result
        assert "cv_metrics" in result
        assert isinstance(result["results"], list)

    def test_momentum_independent_of_macro(self):
        """momentum は use_macro と独立。use_macro=False・use_momentum=True で
        momentum 特徴量が候補生成され、サンプルが組める（従来は use_macro 連動だった）。"""
        plugin = MacroRiskReturnPlugin()
        db = self._build_mock_db(n_weeks=200)
        prices_by_co, fin_by_co, companies = plugin._load_data(db)
        # macro_names=[]（use_macro 相当 OFF）でも use_momentum=True なら momentum が候補に入る
        _samples, _meta, _snaps, all_feat_names = plugin._build_snapshots(
            prices_by_co, fin_by_co, companies, {},
            ["per", "pbr", "roa"], [], True, 12, 0.5,
        )
        assert "momentum_12m1" in all_feat_names

    def test_no_momentum_when_disabled(self):
        """use_momentum=False なら macro 有無に関わらず momentum 特徴量は候補に入らない。"""
        plugin = MacroRiskReturnPlugin()
        db = self._build_mock_db(n_weeks=200)
        prices_by_co, fin_by_co, companies = plugin._load_data(db)
        _samples, _meta, _snaps, all_feat_names = plugin._build_snapshots(
            prices_by_co, fin_by_co, companies, {},
            ["per", "pbr", "roa"], [], False, 12, 0.5,
        )
        assert "momentum_12m1" not in all_feat_names


# ── tuning_search_space（ハイパーパラメータ自動探索の探索空間・#265） ──────────

class TestTuningSearchSpace:

    def setup_method(self):
        self.plugin = MacroRiskReturnPlugin()

    def test_returns_base_params_and_dims(self):
        """軸は1本も残らない（#791 で最後の `max_features` も外した）。

        探索そのものは `plugin_tuned_params`（足跡・分析画面の初期値）を書くために残る＝1候補で
        完走する。M-1 の μ̂ は macro_beta 推論バッチが作る（#1179）。
        """
        base_params, dims = self.plugin.tuning_search_space()
        assert isinstance(base_params, dict)
        names = {d.name for d in dims}
        assert names == set()

    def test_min_coverage_is_not_a_search_axis(self):
        """M-1 で `min_coverage` を振っても結果が1ミリも動かない（#596）。

        到達する行の充足率は常に 1.0 になる。**根拠は #615 で既定が変わった前後で
        入れ替わったが、結論は変わらない**——`use_macro=ON` のときは `macro_nan_ok=False`
        でマクロ欠損の断面が充足率チェックの**手前**で破棄され、`use_macro=OFF`（現在の
        既定）ではマクロ列も交差項も作らないので**そもそも NaN 源が無い**。
        実測（当時の既定 ON）でも 0.0〜1.0 のどの値でもサンプル総数 181,862 で同一、
        探索スコアも 288件全件（72群 × 4値）で群内不変だった。
        """
        _base_params, dims = self.plugin.tuning_search_space()
        assert "min_coverage" not in {d.name for d in dims}

    def test_min_coverage_stays_in_the_params_contract(self):
        """探索から外すのと契約から消すのは別。消費側（UI・coerce_params）は使い続ける。"""
        assert "min_coverage" in self.plugin.params_schema()

    def test_m1_stays_strict_so_dropping_the_axis_stays_valid(self):
        """M-1 が strict（`macro_nan_ok=False`）である前提を縛る（#596）。

        `min_coverage` を探索軸から外した根拠の片側が「マクロ欠損の断面が充足率チェックの
        手前で破棄される」であり、**strict をやめた瞬間に `use_macro=ON` の経路でこの軸が
        再び意味を持つ**。ところが軸はもう無いので探索されず、**誰も気づかないまま探索空間が
        不完全になる**（ADR-0031 と同型の「失敗として現れない」形）。ここで前提ごと縛る。

        既定が OFF になった（#615）あとも縛り続ける。OFF 側の根拠は「NaN 源が無い」だが、
        ユーザーが画面で ON にする経路は残っており、そこでは strict が効いている。

        判定は AST で行う（`tests/test_column_scoping.py` と同じ手）。文字列一致だと
        docstring の散文（「M-2 のように macro_nan_ok=True で呼ぶモデル」）で誤爆する
        ——実際に最初の実装がそれで落ちた。
        """
        import ast
        import inspect

        import plugins.macro_risk_return as m1

        tree = ast.parse(inspect.getsource(m1))
        calls = [n for n in ast.walk(tree)
                 if isinstance(n, ast.Call)
                 and getattr(n.func, "id", getattr(n.func, "attr", None)) == "build_snapshots"]
        assert calls, "build_snapshots の呼び出しが見つからない（テストの前提が壊れている）"
        for call in calls:
            kw = {k.arg: k.value for k in call.keywords}
            assert "macro_nan_ok" in kw, (
                f"行 {call.lineno}: macro_nan_ok を明示していない。既定任せだと "
                "`build_snapshots` 側の既定変更で M-1 が黙って strict でなくなる（#596）"
            )
            val = kw["macro_nan_ok"]
            assert isinstance(val, ast.Constant) and val.value is False, (
                f"行 {call.lineno}: M-1 が strict でなくなった。min_coverage が再び効くので、"
                "tuning_search_space へ軸を戻すか、効かない根拠を測り直すこと（#596）"
            )

    def test_momentum_is_not_a_search_axis(self):
        """モメンタム2軸は探索しない（#604・ADR-0050）。

        `min_coverage`（#596）と違い、この2軸は**スコアを動かす**。動かしているのが
        特徴量の効果ではなく母集団だという点が理由で、`hyperparameter_search` は各候補を
        その候補自身の母集団で評価するため、探索は構造的に「母集団が縮む側」を選ぶ。
        共通 (ym,ec) 域では10検定すべて非有意（探索が選んでいた窓18 は +0.0039・p=0.757）。
        """
        _base_params, dims = self.plugin.tuning_search_space()
        names = {d.name for d in dims}
        assert "use_momentum" not in names
        assert "momentum_window" not in names

    def test_momentum_is_pinned_off_in_base_params(self):
        """外すだけでなく **OFF で固定**する。

        `coerce_params` の既定補完に任せても今は同じ値になるが、明示すると
        `plugin_tuned_params.params_json` へ「探索がこの値を固定した」ことが残り、
        `params_schema()` の既定が将来変わっても探索条件が動かない。
        """
        base_params, _dims = self.plugin.tuning_search_space()
        assert base_params.get("use_momentum") is False

    def test_momentum_stays_in_the_params_contract(self):
        """探索から外すのと契約から消すのは別（`min_coverage` と同じ判断）。

        UI からは手動で ON にできる。消すと消費側（フォーム・`coerce_params`）が壊れる。
        """
        schema = self.plugin.params_schema()
        assert "use_momentum" in schema
        assert "momentum_window" in schema

    def test_macro_is_not_a_search_axis(self):
        """`use_macro` は探索しない（#615・ADR-0050 の 2026-09-20 追記）。

        モメンタム2軸と違い、この軸は**母集団を動かさない**（2回の実測で months /
        samples / companies / 共通域がすべて一致）。外したのは**効果を測り終えたから**で、
        共通 (ym,ec) 域で ON は rank-IC を有意に下げた（−0.0706・p=0.015）。交互作用を
        切る・列の枠を増やす・目的変数から月平均を引く、のどれでも改善しなかった。
        """
        _base_params, dims = self.plugin.tuning_search_space()
        assert "use_macro" not in {d.name for d in dims}

    def test_macro_is_pinned_off_in_base_params(self):
        """外すだけでなく **OFF で固定**する。これが無いと既定 OFF が本番へ届かない。

        `hyperparameter_search` は保存値を champion として投入し、`_project_champion` は
        dims にある軸の保存値をそのまま使う。軸に残したままだと ON が勝った回に
        `plugin_tuned_params` へ再び書かれ、その行は `/api/plugins/{name}/tuned` 経由で
        画面のフォームへ**ページ読込時に自動適用**される。実行時は全フィールドが明示値と
        して POST されるので、**既定はフォームの初期 HTML にしか効かない**。
        base で False を固定すると保存値が `stale_params` に落ちて還流が止まる。
        """
        base_params, _dims = self.plugin.tuning_search_space()
        assert base_params.get("use_macro") is False

    def test_macro_stays_in_the_params_contract(self):
        """探索から外すのと契約から消すのは別（`min_coverage`・モメンタムと同じ判断）。

        UI からは手動で ON にできる。`macro_features` も効かないつまみとして残す。
        """
        schema = self.plugin.params_schema()
        assert "use_macro" in schema
        assert "macro_features" in schema

    def test_grid_is_a_single_candidate(self):
        """72 → 12（#604）→ 6（#615）→ **1**（#791）。

        72 の内訳は use_macro 2 × (use_momentum False 1 + True × 窓5) × max_features 6。
        最後に残った `max_features` も、固定条件では候補列が上限に届かず6値すべてが同値
        だった（2026-10-03 の月次で全候補 0.1926）ので外した。軸が無いとき `_grid_combos`
        は空の combo を1つ返し、`search()` は `base_params` だけで1回評価する。
        """
        from plugins.tuning import _grid_combos

        _base_params, dims = self.plugin.tuning_search_space()
        assert _grid_combos(dims) == [{}]

    def test_max_features_is_not_a_search_axis(self):
        """`max_features` は探索しない（#791・ADR-0049 の 2026-10-03 追記）。

        モメンタムとマクロを OFF に固定した空間では、候補列は財務の既定6列だけになる
        （交差項はマクロがあるときしか作られない）。BIC の上限が6以上なら上限に届かない
        ので 10/15/20/30/40 は**構造上かならず同値**で、5 も今回のデータでは同値だった。
        軸に残すと同点の先頭（champion＝前回の保存値）が毎月「測って選んだ値」として
        保存され続ける。
        """
        _base_params, dims = self.plugin.tuning_search_space()
        assert "max_features" not in {d.name for d in dims}

    def test_max_features_is_pinned_to_the_production_default(self):
        """外すだけでなく **本番既定（20）で固定**する（#791）。

        固定しないと、9月に `use_macro=ON` の条件で選ばれた保存値 `max_features=5` が
        射影（`project_tuned_params`）を素通りして画面へ出続ける。base に置けば保存値は
        `stale_params` に落ちる。値は schema の既定と揃える——ずれると「探索が固定した値」と
        「製品の既定」が別物になり、画面の2つのボタンが同じ意味でなくなる。
        """
        base_params, _dims = self.plugin.tuning_search_space()
        schema = self.plugin.params_schema()
        assert base_params.get("max_features") == schema["max_features"]["default"] == 20

    def test_max_features_stays_in_the_params_contract(self):
        """探索から外すのと契約から消すのは別。画面で `use_macro` を ON にすると候補列が
        増えて上限が効くので、スライダーは残す。"""
        assert "max_features" in self.plugin.params_schema()

    def test_pinned_space_cannot_reach_the_max_features_cap(self):
        """`max_features` を外した前提を縛る（#791・ADR-0049 の「前提を縛る」と同じ扱い）。

        外せる根拠は「固定条件での候補列の数 ≤ 固定した上限」であること。候補列は
        `fin_features + マクロ + モメンタム + 交差項（マクロがあるときだけ）` なので、
        マクロとモメンタムが OFF なら財務の既定列数だけになる。どれかが崩れると上限が
        再び効くのに、**軸はもう無いので探索されず、誰も気づかない**（ADR-0031 と同型）。
        """
        base_params, _dims = self.plugin.tuning_search_space()
        schema = self.plugin.params_schema()
        n_candidates = len(schema["fin_features"]["default"])
        assert base_params.get("use_macro") is False and base_params.get("use_momentum") is False, (
            "マクロかモメンタムが固定 OFF でなくなった。候補列が増えて max_features が再び効く"
            "ので、軸へ戻すか測り直すこと（#791・ADR-0049）")
        assert n_candidates <= base_params["max_features"], (
            f"財務の既定列（{n_candidates}）が固定した上限（{base_params['max_features']}）を"
            "超えた。max_features が再び効くので、軸へ戻すか測り直すこと（#791・ADR-0049）")

    def test_display_only_params_excluded(self):
        _base_params, dims = self.plugin.tuning_search_space()
        names = {d.name for d in dims}
        assert "lambda_risk" not in names
        assert "risk_axis" not in names
        assert "r3_gate" not in names
        assert "top_n" not in names
        assert "fin_features" not in names
        assert "macro_features" not in names

    def test_no_dim_depends_on_a_removed_axis(self):
        """`only_if` が探索空間に無い軸を参照していないこと（#604 の後始末）。

        以前は `momentum_window` が `only_if=lambda c: c.get("use_momentum") is True` で
        `use_momentum` に依存していた。両方まとめて外したので依存は残っていないが、
        **片方だけ外すと `only_if` は例外を出さず `c.get(...)` が None を返して
        全 combo で条件が False になり、その軸が values[0] へ静かに縮退する**
        （＝探索したつもりで1点しか見ない）。ここで構造的に縛る。
        """
        from plugins.tuning import _grid_combos

        _base_params, dims = self.plugin.tuning_search_space()
        names = {d.name for d in dims}
        combos = _grid_combos(dims)
        for d in dims:
            if d.only_if is None:
                continue
            # only_if が参照するキーは、必ず探索空間の中に在ること
            for c in combos:
                assert set(c) <= names, f"{d.name} の combo に未知のキー: {set(c) - names}"
        # 縮退が起きていない＝各軸が全値ぶん展開されている
        for d in dims:
            assert len({c[d.name] for c in combos}) == len(d.values), (
                f"{d.name} が {len(d.values)} 値あるのに combo では縮退している")

    def test_dim_values_within_schema_bounds(self):
        schema = self.plugin.params_schema()
        _base_params, dims = self.plugin.tuning_search_space()
        for d in dims:
            field = schema[d.name]
            lo, hi = field.get("min"), field.get("max")
            for v in d.values:
                if lo is not None:
                    assert v >= lo, f"{d.name}={v} は schema min={lo} 未満"
                if hi is not None:
                    assert v <= hi, f"{d.name}={v} は schema max={hi} 超過"

    def test_combos_pass_coerce_params(self):
        from plugins.tuning import _grid_combos

        base_params, dims = self.plugin.tuning_search_space()
        schema = self.plugin.params_schema()
        combos = _grid_combos(dims)
        assert len(combos) > 0
        for combo in combos:
            coerce_params(schema, {**base_params, **combo})


# ── ハイパーパラメータ探索中のスコアリング省略モード（Issue #299） ─────────────

class TestObjectiveOnlyMode:

    def _params(self, **overrides):
        plugin = MacroRiskReturnPlugin()
        schema = plugin.params_schema()
        return coerce_params(schema, {"use_macro": False, **overrides})

    def test_skips_fit_final_and_score_companies(self):
        """database.tuning_objective_only() 内では _fit_final/_score_companies が
        呼ばれず、oof_backtest 算出直後に早期return する。"""
        import database

        plugin = MacroRiskReturnPlugin()
        db = TestExecuteIntegration()._build_mock_db()
        params = self._params()

        with patch.object(MacroRiskReturnPlugin, "_fit_final") as mock_fit, \
             patch.object(MacroRiskReturnPlugin, "_score_companies") as mock_score, \
             database.tuning_objective_only():
            result = plugin.execute(params, db)

        mock_fit.assert_not_called()
        mock_score.assert_not_called()
        assert result["results"] == []
        assert result["n_companies"] == 0
        assert result["feature_coefs"] == {}
        assert "oof_backtest" in result
        assert result["oof_backtest"]["rank_ic"]["n"] is not None

    def test_oof_backtest_identical_with_and_without_objective_only(self):
        """スコアリング省略の有無で oof_backtest の値は一切変わらない（統計的妥当性の担保）。"""
        import database

        plugin = MacroRiskReturnPlugin()
        params = self._params()

        db_full = TestExecuteIntegration()._build_mock_db()
        result_full = plugin.execute(params, db_full)

        db_skip = TestExecuteIntegration()._build_mock_db()
        with database.tuning_objective_only():
            result_skip = plugin.execute(params, db_skip)

        assert result_full["oof_backtest"] == result_skip["oof_backtest"]
        assert result_full["cv_metrics"] == result_skip["cv_metrics"]
        assert result_full["selected_features"] == result_skip["selected_features"]

    def test_display_ordering_is_skipped_at_the_zero_default(self):
        """既定の λ=0（#1040）では U = μ̂ なので、画面の並びの採点は出さない（#1042 の λ=0 の規則）。"""
        plugin = MacroRiskReturnPlugin()
        assert plugin.params_schema()["lambda_risk"]["default"] == 0.0
        result = plugin.execute(self._params(), TestExecuteIntegration()._build_mock_db())
        assert result["oof_backtest_display"] is None

    def test_display_ordering_scoring_follows_the_switch(self):
        """画面の並びの採点（#1042）: 通常の実行は出し、探索中は出さず、モデル比較のスイッチで出す。

        既定の λ は 0（#1040）なので、λ>0 の画面（λ=1.0・R2）に差し替えて確かめる。
        """
        import database

        schema = MacroRiskReturnPlugin().params_schema()
        schema["lambda_risk"] = {**schema["lambda_risk"], "default": 1.0}
        plugin = MacroRiskReturnPlugin()
        plugin.params_schema = lambda: schema
        params = self._params()
        result_full = plugin.execute(params, TestExecuteIntegration()._build_mock_db())
        with database.tuning_objective_only():
            result_skip = plugin.execute(params, TestExecuteIntegration()._build_mock_db())
        with database.tuning_objective_only(), database.display_scoring():
            result_cmp = plugin.execute(params, TestExecuteIntegration()._build_mock_db())

        disp = result_full["oof_backtest_display"]
        assert disp["ordering"]["lambda"] == 1.0 and disp["ordering"]["risk_axis"] == "r2"
        assert disp["ordering"]["time_reproducible"] is True
        # R2 が引けて行が残っている（社の識別子が株価の表と噛み合っている）
        assert disp["n_oof_samples"] > 0
        assert disp["ordering"]["n_dropped_rows"] < result_full["oof_backtest"]["n_oof_samples"]
        assert result_skip["oof_backtest_display"] is None
        assert result_cmp["oof_backtest_display"] == disp

    def test_normal_mode_still_returns_full_results_outside_context(self):
        """コンテキスト外（通常の /api/plugins/{name}/run 相当）は従来通りフルスコアリングする。"""
        import database

        plugin = MacroRiskReturnPlugin()
        db = TestExecuteIntegration()._build_mock_db()
        params = self._params()

        assert database.is_tuning_objective_only() is False
        result = plugin.execute(params, db)

        assert len(result["results"]) > 0
        assert result["n_companies"] > 0
        assert result["feature_coefs"] != {}


# ── BIC選択結果（selected_names）に紐づく CV/OLS 結果キャッシュ（Issue #304） ────────
# 異なる max_features 候補間で LassoLarsIC(BIC) の選択結果（selected_names）が偶然
# 同一になった場合、samples_by_ym が同一（#298 の build_snapshots キャッシュにより
# 候補間で共有）である限り samples_sel も数学的に完全に同一になるため、
# walk_forward_cv_monthly() の再実行は純粋な重複計算（近似ではない）。
# load_data/build_snapshots はモックで固定オブジェクトを返し、#298 のキャッシュ挙動とは
# 独立に本キャッシュ（cv_by_selected_features）だけを検証する。

def _make_samples_by_ym(months: int = 10, n_per_month: int = 6, seed: int = 0) -> dict:
    """CV に十分な月次サンプル（features=["per","pbr"]相当の2列）を合成する。"""
    import random
    rng = random.Random(seed)
    data: dict = {}
    for m in range(months):
        ym = f"2023-{m + 1:02d}"
        data[ym] = [
            ([rng.uniform(-1.0, 1.0), rng.uniform(-1.0, 1.0)], rng.uniform(-0.1, 0.1))
            for _ in range(n_per_month)
        ]
    return data


class TestCvResultCacheBySelectedFeatures:

    def _run(self, db, samples_by_ym, selected_names_per_call, max_features_list):
        """build_snapshots/_select_macro_features をモックし、max_features_list の各値で
        execute() を順に呼ぶ。selected_names_per_call は呼び出し順に対応する
        _select_macro_features の戻り値のリスト（`[names_call1, names_call2, ...]`）。"""
        import plugins.macro_risk_return as mrr

        plugin = MacroRiskReturnPlugin()
        schema = plugin.params_schema()
        real_cv = mrr.walk_forward_cv_monthly
        wrapped_cv = MagicMock(wraps=real_cv)

        with patch("plugins.macro_risk_return.load_data",
                   return_value=({"E1": []}, {}, {})), \
             patch("plugins.macro_risk_return.build_snapshots",
                   return_value=(samples_by_ym, {}, {}, ["per", "pbr"], {})), \
             patch.object(MacroRiskReturnPlugin, "_select_macro_features",
                          side_effect=list(selected_names_per_call)), \
             patch("plugins.macro_risk_return.walk_forward_cv_monthly", wrapped_cv):
            results = []
            for mf in max_features_list:
                params = coerce_params(schema, {"use_macro": False, "max_features": mf})
                results.append(plugin.execute(params, db))
        return results, wrapped_cv

    def test_cv_computed_once_when_selected_names_match(self):
        """selected_names が一致する2候補（max_features=5/30）は CV を1回だけ実行する。"""
        import database
        import plugins.macro_snapshots as ms

        samples_by_ym = _make_samples_by_ym()
        db = MagicMock()
        with ms.shared_snapshot_cache(), database.tuning_objective_only():
            results, wrapped_cv = self._run(
                db, samples_by_ym, [["per", "pbr"], ["per", "pbr"]], [5, 30]
            )

        assert wrapped_cv.call_count == 1
        assert results[0]["selected_features"] == ["per", "pbr"]
        assert results[1]["selected_features"] == ["per", "pbr"]
        assert results[0]["oof_backtest"] == results[1]["oof_backtest"]

    def test_cv_recomputed_when_selected_names_differ(self):
        """selected_names が異なれば CV はキャッシュを共有せず2回実行される。"""
        import database
        import plugins.macro_snapshots as ms

        samples_by_ym = _make_samples_by_ym()
        db = MagicMock()
        with ms.shared_snapshot_cache(), database.tuning_objective_only():
            _results, wrapped_cv = self._run(
                db, samples_by_ym, [["per", "pbr"], ["pbr"]], [5, 30]
            )

        assert wrapped_cv.call_count == 2

    def test_cv_recomputed_outside_tuning_context(self):
        """shared_snapshot_cache() コンテキスト外（通常の /api/plugins/{name}/run）では
        selected_names が同一でもキャッシュされず毎回フル計算する。"""
        samples_by_ym = _make_samples_by_ym()
        db = MagicMock()
        _results, wrapped_cv = self._run(
            db, samples_by_ym, [["per", "pbr"], ["per", "pbr"]], [5, 30]
        )

        assert wrapped_cv.call_count == 2
