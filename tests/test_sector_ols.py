"""plugins/sector_ols.py のユニットテスト。

純粋: 特徴量オプション定数の次元整合性（CLAUDE.md 制約の回帰防止）。
execute(): 空DB・サンプル不足→ValueError / 予測値とランクの書き込み / カンマ文字列パース。
"""
import asyncio
import os
import sys
from datetime import date

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import FinancialRecord
from plugins import execute_plugin
from plugins.sector_ols import (
    DB_PER_SHARE_KEYS,
    DEFAULT_FEATURES_PRICE,
    FEATURE_OPTIONS,
    FEATURE_OPTIONS_PER_SHARE,
    PER_SHARE_DERIVED,
    _SECTOR_META_FIELDS,
    plugin,
    sector_load_fields,
)

_PER_SHARE_VALUES = {o["value"] for o in FEATURE_OPTIONS_PER_SHARE}


# ── 純粋: 特徴量定数の次元整合性 ─────────────────────────────────────────────

class TestConstants:
    def test_price_defaults_are_per_share(self):
        # stock_price[円/株] ターゲットの説明変数は per-share [円/株] のみ
        assert set(DEFAULT_FEATURES_PRICE) <= _PER_SHARE_VALUES

    def test_default_features_count(self):
        # デフォルト10項目（PL/BS/CF網羅）
        assert len(DEFAULT_FEATURES_PRICE) == 10

    def test_feature_options_all_per_share(self):
        # FEATURE_OPTIONS は per-share 統一後の互換参照
        assert FEATURE_OPTIONS == FEATURE_OPTIONS_PER_SHARE

    def test_per_share_derived_keys_in_options(self):
        # PER_SHARE_DERIVED の全キーが FEATURE_OPTIONS_PER_SHARE に登録されている
        for key in PER_SHARE_DERIVED:
            assert key in _PER_SHARE_VALUES, f"{key} not in FEATURE_OPTIONS_PER_SHARE"

    def test_db_per_share_keys_in_options(self):
        # DB永続 per-share (pl_eps/bs_bps/dps) も FEATURE_OPTIONS に登録されている
        for key in DB_PER_SHARE_KEYS:
            assert key in _PER_SHARE_VALUES, f"{key} not in FEATURE_OPTIONS_PER_SHARE"

    def test_derived_and_db_disjoint(self):
        # 派生キーと DB永続キーは重複しない（命名規則の整合性）
        assert set(PER_SHARE_DERIVED.keys()).isdisjoint(DB_PER_SHARE_KEYS)

    def test_c2_features_wired(self):
        # C2 収集列が per-share 派生として結線されていること（収集済み→分析未活用 の回帰防止）
        c2_map = {
            "ps_rd_expenses":              "pl_rd_expenses",
            "ps_depreciation":             "pl_depreciation",
            "ps_extraordinary_income":     "pl_extraordinary_income",
            "ps_extraordinary_loss":       "pl_extraordinary_loss",
            "ps_pretax_profit":            "pl_pretax_profit",
            "ps_ppe_total":                "bs_ppe_total",
            "ps_investments_other_assets": "bs_investments_other_assets",
        }
        for ps_key, src_col in c2_map.items():
            assert PER_SHARE_DERIVED.get(ps_key) == src_col, f"{ps_key} 未結線"
            assert ps_key in _PER_SHARE_VALUES, f"{ps_key} not in FEATURE_OPTIONS"

    def test_c2_features_not_in_defaults(self):
        # 欠損縮小（全特徴量 non-null 要件）と VIF 回避のため、C2 列はデフォルト非選択
        c2_keys = {
            "ps_rd_expenses", "ps_depreciation", "ps_extraordinary_income",
            "ps_extraordinary_loss", "ps_pretax_profit", "ps_ppe_total",
            "ps_investments_other_assets",
        }
        assert c2_keys.isdisjoint(DEFAULT_FEATURES_PRICE)

    def test_plugin_is_heavy(self):
        # 重い回帰は Render 軽量モードでブロックするため heavy フラグを持つ
        assert plugin.heavy is True
        assert plugin.to_meta()["heavy"] is True


# ── 転送列の契約（Issue #482）───────────────────────────────────────────────

class TestSectorLoadFields:
    """sector_load_fields が「選択 features を解くのに要る列ちょうど」を返す。

    列が欠けると _resolve_per_share_value の getattr(..., None) が欠測へ倒し、
    _classify_by_sector の AND フィルタが全社を落として「業種0件」になる（#459 と同型）。
    """

    def test_meta_fields_are_always_included(self):
        fields = sector_load_fields(["pl_eps"])
        for f in _SECTOR_META_FIELDS:
            assert f in fields

    def test_db_per_share_keys_pass_through(self):
        fields = sector_load_fields(["pl_eps", "dps"])
        assert "pl_eps" in fields and "dps" in fields

    def test_derived_keys_map_to_absolute_columns(self):
        fields = sector_load_fields(["ps_revenue", "ps_free_cf"])
        assert "pl_revenue" in fields and "cf_free_cf" in fields
        # per-share キー自体は列ではないので引かない
        assert "ps_revenue" not in fields

    def test_every_option_resolves_to_a_real_column(self):
        all_values = [o["value"] for o in FEATURE_OPTIONS_PER_SHARE]
        fields = sector_load_fields(all_values)
        cols = set(FinancialRecord.__table__.columns.keys())
        missing = [f for f in fields if f not in cols]
        assert not missing, f"financial_records に無い列: {missing}"

    def test_defaults_stay_a_small_subset(self):
        fields = sector_load_fields(DEFAULT_FEATURES_PRICE)
        cols = set(FinancialRecord.__table__.columns.keys())
        assert set(fields) < cols
        assert len(fields) < len(cols) / 2
        assert len(fields) == len(set(fields))       # 重複なし

    def test_unknown_feature_raises(self):
        # 黙って列を落とすと「業種0件」に化けるので fail-fast にする
        with pytest.raises(ValueError, match="未知の説明変数"):
            sector_load_fields(["pl_eps", "ps_not_a_real_feature"])


class TestSharesOutstandingFallback:
    def test_company_master_issued_shares_survives_column_scoping(self, db, make_fin,
                                                                  make_company):
        """J-Quants マスタ由来の株数（#462）が列指定でも消えないこと。

        shares_outstanding の第2優先は record.company.issued_shares だが、列指定 Row に
        リレーションは無く getattr が黙って None を返す。_load_records は SQL 側で
        COALESCE して同じ優先順位を保つ——ここが外れると株数推計不能で母集団から
        落ちるだけなので、失敗として現れない。
        """
        from plugins.utils import shares_outstanding

        db.add(make_company(edinet_code="E00001", issued_shares=1_500_000.0))
        db.add(make_fin(edinet_code="E00001", issued_shares=None,
                        bs_total_equity=None, bs_bps=None, stock_price=1500.0))
        db.commit()

        recs = plugin._load_records(db, None, DEFAULT_FEATURES_PRICE)
        row = {r.edinet_code: r for r in recs}["E00001"]
        assert shares_outstanding(row) == 1_500_000.0

    def test_record_issued_shares_wins_over_master(self, db, make_fin, make_company):
        """XBRL 期末値があればそちらが優先される（COALESCE の順序）。"""
        from plugins.utils import shares_outstanding

        db.add(make_company(edinet_code="E00001", issued_shares=1_500_000.0))
        db.add(make_fin(edinet_code="E00001", issued_shares=2_000_000.0,
                        bs_total_equity=None, bs_bps=None, stock_price=1500.0))
        db.commit()

        recs = plugin._load_records(db, None, DEFAULT_FEATURES_PRICE)
        row = {r.edinet_code: r for r in recs}["E00001"]
        assert shares_outstanding(row) == 2_000_000.0


# ── execute(): in-memory SQLite ──────────────────────────────────────────────

def _seed_sector(db, make_fin, n=12, industry="情報・通信業"):
    """OLS が回る程度に分散のある（共線でない）n 社を 1 業種に投入。

    stock_price[円/株] target 固定方式のため bs_bps と stock_price を必須 seed。
    デフォルト10項目（pl_eps, bs_bps, dps, ps_revenue, ps_gross_profit,
    ps_operating_profit, ps_total_assets, ps_total_liabilities,
    ps_operating_cf, ps_free_cf）の元となる絶対額カラムを全て埋める。
    """
    recs = []
    for i in range(1, n + 1):
        bps_val = 800.0 + 50.0 * i + (i % 4) * 10.0  # 円/株
        equity_val = bps_val * (1.0e6 + 5.0e4 * i)   # 株数 1〜2 百万株想定
        recs.append(make_fin(
            edinet_code=f"E{i:05d}", industry=industry,
            pl_revenue=1.0e9 + 1.0e8 * i,
            pl_gross_profit=4.0e8 + 5.0e7 * i + (i % 3) * 1.0e7,
            pl_operating_profit=1.0e8 + 2.0e7 * i + (i % 3) * 5.0e6,
            pl_net_income=5.0e7 + 1.0e7 * i - (i % 2) * 3.0e6,
            bs_total_assets=2.0e9 + 1.0e8 * i + (i % 4) * 5.0e7,
            bs_total_liabilities=1.0e9 + 5.0e7 * i + (i % 3) * 2.0e7,
            bs_total_equity=equity_val,
            bs_bps=bps_val,
            pl_eps=80.0 + 5.0 * i + (i % 3) * 3.0,
            dps=20.0 + 2.0 * i,
            cf_operating_cf=1.2e8 + 1.5e7 * i + (i % 5) * 2.0e6,
            cf_free_cf=8.0e7 + 1.0e7 * i + (i % 4) * 1.5e6,
            stock_price=1500.0 + 100.0 * i + (i % 3) * 50.0,
            market_cap=1000.0 + 200.0 * i + (i % 3) * 50.0,
        ))
    db.add_all(recs)
    db.commit()


def _seed_sector2(db, make_fin, n=8, industry="銀行業", n_missing_gp=None, offset=100):
    """2業種目を投入する。先頭 n_missing_gp 社の pl_gross_profit を NULL にする
    （既定は全社 NULL＝業種内 100% 欠損。銀行業に売上総利益が存在しない状況の再現）。"""
    if n_missing_gp is None:
        n_missing_gp = n
    recs = []
    for i in range(1, n + 1):
        bps_val = 1200.0 + 60.0 * i + (i % 3) * 15.0
        recs.append(make_fin(
            edinet_code=f"E{offset + i:05d}", industry=industry,
            pl_gross_profit=None if i <= n_missing_gp else 6.0e8 + 4.0e7 * i,
            bs_total_equity=bps_val * (2.0e6 + 1.0e5 * i),
            bs_bps=bps_val,
            pl_eps=120.0 + 7.0 * i + (i % 3) * 4.0,
            dps=30.0 + 3.0 * i,
            stock_price=2200.0 + 130.0 * i + (i % 3) * 60.0,
            market_cap=3000.0 + 250.0 * i,
        ))
    db.add_all(recs)
    db.commit()


_MISSING_GP = "E00013"


def _add_missing_gross_profit(db, make_fin, edinet_code=_MISSING_GP, industry="情報・通信業"):
    """`_seed_sector` と同じ業種へ、売上総利益だけが空欄の1社を足す（#905）。

    IFRS で売上総利益を出さない社（ソニー・ホンダ・武田）の再現。業種内の欠損率は 1/13 で
    `sector_missing_rate`（30%）を超えないので列は残り、この社だけが AND フィルタで外れる。
    """
    bps_val = 1500.0
    db.add(make_fin(
        edinet_code=edinet_code, industry=industry,
        pl_revenue=2.3e9, pl_gross_profit=None, pl_operating_profit=3.6e8,
        pl_net_income=1.8e8, bs_total_assets=3.3e9, bs_total_liabilities=1.65e9,
        bs_total_equity=bps_val * 1.65e6, bs_bps=bps_val, pl_eps=145.0, dps=46.0,
        cf_operating_cf=3.2e8, cf_free_cf=2.1e8, stock_price=2800.0, market_cap=3600.0,
    ))
    db.commit()


def _seed_regression_rows(db, keys, gap=999.0):
    """前回までの実行が残した `regression_results` の行を置く。"""
    from database import upsert_regression_results_batch
    upsert_regression_results_batch(db, [
        {"edinet_code": ec, "year": y, "period_end": pe, "predicted_market_cap": 1.0,
         "gap_ratio": gap, "model": "ridge", "sector": "情報・通信業"}
        for ec, y, pe in keys
    ])
    db.commit()


def _regression_keys(db):
    from database import RegressionResult
    return {(r.edinet_code, r.year, r.period_end.isoformat())
            for r in db.query(RegressionResult).all()}


class TestExecute:
    def test_empty_db_raises(self, db):
        with pytest.raises(ValueError):
            asyncio.run(execute_plugin(plugin, {}, db))

    def test_insufficient_samples_raises(self, db, make_fin):
        _seed_sector(db, make_fin, n=3)  # default min_samples=5 未満
        with pytest.raises(ValueError):
            asyncio.run(execute_plugin(plugin, {}, db))

    def test_auto_drops_high_missing_feature(self, db, make_fin):
        # 欠損率の高い説明変数を足しても AND 全除外で 0 業種に潰れず、自動ドロップして
        # 実行できること（_select_features の根本対策）。pl_pretax_profit は seed しない
        # ＝ ps_pretax_profit は 100% NULL になる。
        _seed_sector(db, make_fin, n=12)
        params = {"features": DEFAULT_FEATURES_PRICE + ["ps_pretax_profit"], "min_samples": 5}
        res = asyncio.run(execute_plugin(plugin, params, db))
        assert res["n_sectors"] >= 1
        dropped = {d["feature"] for d in res["dropped_features"]}
        assert "ps_pretax_profit" in dropped          # 100% NULL は自動ドロップ
        assert "ps_pretax_profit" not in res["features_used"]
        assert set(res["features_used"]) <= set(DEFAULT_FEATURES_PRICE)

    def test_all_features_high_missing_raises_clearly(self, db, make_fin):
        # 選択列が全て高欠損なら採用列ゼロで明確に reject（データ収集ではなく項目選択の問題）
        _seed_sector(db, make_fin, n=12)
        params = {"features": ["ps_pretax_profit", "ps_machinery"], "min_samples": 5}
        with pytest.raises(ValueError, match="自動除外"):
            asyncio.run(execute_plugin(plugin, params, db))

    def test_writes_predictions_and_ranks(self, db, make_fin):
        from database import RegressionResult
        _seed_sector(db, make_fin, n=12)
        res = asyncio.run(execute_plugin(plugin, {}, db))
        assert res["n_sectors"] >= 1
        assert res["sector_stats"][0]["r2"] is not None
        # 予測値は financial_records ではなく regression_results に保存される（計算結果の分離）
        rrs = db.query(RegressionResult).all()
        assert len(rrs) == 12
        # 乖離率は全件付与されること（市場データ揃いの seed）
        assert all(r.gap_ratio is not None for r in rrs)
        # market_cap & stock_price 揃いの場合 predicted_market_cap も書き込まれる
        assert all(r.predicted_market_cap is not None for r in rrs)
        # 業種内ランクが全件付与されていること
        assert all(p["sector_rank"] is not None for p in res["results"])

    def test_features_comma_string(self, db, make_fin):
        _seed_sector(db, make_fin, n=12)
        # per-share キーのみで指定可能（カンマ区切り）
        res = asyncio.run(execute_plugin(
            plugin, {"features": "pl_eps,bs_bps,ps_revenue,ps_operating_cf"}, db))
        assert res["n_sectors"] >= 1

    def test_resolve_c2_per_share_value(self, make_fin):
        # C2 派生 per-share が「絶対額 ÷ 発行株数」で正しく算出されること
        from plugins.sector_ols import _resolve_per_share_value
        from plugins.utils import shares_outstanding

        rec = make_fin(bs_total_equity=1.0e9, bs_bps=500.0, pl_rd_expenses=2.0e8)
        shares = shares_outstanding(rec)         # 1.0e9 / 500 = 2.0e6 株
        assert shares == pytest.approx(2.0e6)
        v = _resolve_per_share_value(rec, "ps_rd_expenses", shares)
        assert v == pytest.approx(2.0e8 / 2.0e6)  # 100 円/株

    def test_execute_with_c2_features(self, db, make_fin):
        # C2 per-share 特徴量を選択して coerce→execute が通り、予測が書かれること（結線の通し確認）
        from database import RegressionResult
        recs = []
        for i in range(1, 13):
            bps_val = 800.0 + 50.0 * i + (i % 4) * 10.0
            equity_val = bps_val * (1.0e6 + 5.0e4 * i)
            recs.append(make_fin(
                edinet_code=f"E{i:05d}", industry="情報・通信業",
                bs_total_equity=equity_val, bs_bps=bps_val,
                pl_rd_expenses=3.0e7 + 4.0e6 * i + (i % 3) * 1.0e6,
                pl_depreciation=5.0e7 + 6.0e6 * i + (i % 4) * 2.0e6,
                bs_ppe_total=8.0e8 + 7.0e7 * i + (i % 5) * 1.0e7,
                stock_price=1500.0 + 100.0 * i + (i % 3) * 50.0,
                market_cap=1000.0 + 200.0 * i,
            ))
        db.add_all(recs)
        db.commit()

        res = asyncio.run(execute_plugin(
            plugin,
            {"features": ["bs_bps", "ps_rd_expenses", "ps_depreciation", "ps_ppe_total"]},
            db,
        ))
        assert res["n_total"] == 12
        assert res["sector_stats"][0]["r2"] is not None
        assert len(db.query(RegressionResult).all()) == 12

    def test_skip_records_without_bps(self, db, make_fin):
        """bs_bps が NULL の銘柄は株数推計不能のため対象外になることを検証。"""
        # 11社は正常、3社は bs_bps=None（→ 計14社中11社のみ集計対象）
        recs_ok = []
        recs_no_bps = []
        for i in range(1, 12):
            bps_val = 800.0 + 50.0 * i
            equity_val = bps_val * (1.0e6 + 5.0e4 * i)
            recs_ok.append(make_fin(
                edinet_code=f"E{i:05d}", industry="情報・通信業",
                pl_revenue=1.0e9 + 1.0e8 * i,
                pl_operating_profit=1.0e8 + 2.0e7 * i,
                pl_net_income=5.0e7 + 1.0e7 * i,
                bs_total_equity=equity_val,
                bs_bps=bps_val,
                pl_eps=80.0 + 5.0 * i,
                dps=20.0 + 2.0 * i,
                cf_operating_cf=1.2e8 + 1.5e7 * i,
                cf_free_cf=8.0e7 + 1.0e7 * i,
                bs_total_assets=2.0e9 + 1.0e8 * i,
                bs_total_liabilities=1.0e9 + 5.0e7 * i,
                pl_gross_profit=4.0e8 + 5.0e7 * i,
                stock_price=1500.0 + 100.0 * i,
                market_cap=1000.0 + 200.0 * i,
            ))
        for i in range(20, 23):
            # bs_bps を None にしておく → shares_outstanding が None → スキップ
            recs_no_bps.append(make_fin(
                edinet_code=f"E{i:05d}", industry="情報・通信業",
                pl_revenue=1.0e9, pl_operating_profit=1.0e8,
                bs_total_equity=1.0e9, bs_bps=None,
                pl_eps=80.0, dps=20.0,
                cf_operating_cf=1.2e8, cf_free_cf=8.0e7,
                bs_total_assets=2.0e9, bs_total_liabilities=1.0e9,
                pl_gross_profit=4.0e8,
                stock_price=1500.0, market_cap=1500.0,
            ))
        db.add_all(recs_ok + recs_no_bps)
        db.commit()

        res = asyncio.run(execute_plugin(plugin, {}, db))
        # 業種に集計されたサンプル数は bs_bps 有効の 11 社のみ
        assert res["n_total"] == 11

    def test_zero_fill_keeps_no_dividend_companies(self, db, make_fin):
        """dps NULL（無配）が 0 埋めされ AND フィルタで落ちないこと（Issue #434）。

        XBRL は配当が無いとタグ自体を出さないため、無配（真の0）と未収集が同じ NULL に
        潰れる。本番実測では dps NULL 662社のうち「実績配当>0 なのに NULL」は1社のみ。
        """
        _seed_sector(db, make_fin, n=12)
        # 12社中3社（25%）を無配にする。業種内欠損率 25% ≤ 既定 0.3 なので
        # 業種内ドロップは発動せず、0 埋めの有無だけがカバレッジ差になる。
        for ec in ("E00001", "E00002", "E00003"):
            db.query(FinancialRecord).filter_by(edinet_code=ec).update({"dps": None})
        db.commit()

        params = {"features": ["pl_eps", "bs_bps", "dps"], "min_samples": 5}
        res_on = asyncio.run(execute_plugin(plugin, {**params, "zero_fill_no_dividend": True}, db))
        assert res_on["n_total"] == 12                      # 無配3社も母集団に残る
        assert "dps" in res_on["sector_stats"][0]["features"]
        assert res_on["zero_filled_features"] == ["dps"]

        res_off = asyncio.run(execute_plugin(plugin, {**params, "zero_fill_no_dividend": False}, db))
        assert res_off["n_total"] == 9                      # 従来挙動: 無配3社は AND で除外
        assert res_off["zero_filled_features"] == []

    def test_sector_local_feature_drop(self, db, make_fin):
        """業種内 100% 欠損の列をその業種からのみ外す（銀行業の売上総利益・Issue #434）。

        母集団全体の欠損率は 40% で MAX_FEATURE_MISSING_RATE(50%) に届かないため、
        全体ドロップでは救えない。業種単位で外すことで業種ごと全滅するのを防ぐ。
        """
        _seed_sector(db, make_fin, n=12, industry="情報・通信業")
        _seed_sector2(db, make_fin, n=8, industry="銀行業", offset=100)

        feats = ["pl_eps", "bs_bps", "ps_gross_profit"]
        res = asyncio.run(execute_plugin(
            plugin, {"features": feats, "min_samples": 5}, db))

        stats = {s["industry"]: s for s in res["sector_stats"]}
        assert set(stats) == {"情報・通信業", "銀行業"}
        # 銀行業だけ ps_gross_profit が外れ、情報・通信業では残る
        assert stats["銀行業"]["features"] == ["pl_eps", "bs_bps"]
        assert "ps_gross_profit" in stats["情報・通信業"]["features"]
        assert stats["情報・通信業"]["dropped_features"] == []
        assert [d["feature"] for d in stats["銀行業"]["dropped_features"]] == ["ps_gross_profit"]
        # 全体ドロップは発動していない（業種内ドロップと混同しないこと）
        assert res["dropped_features"] == []
        assert res["n_sectors_with_dropped_features"] == 1
        assert res["sector_dropped_features"] == ["銀行業:ps_gross_profit"]
        assert res["n_total"] == 20

    def test_sector_missing_rate_1_disables_rate_drop(self, db, make_fin):
        """sector_missing_rate=1.0 で率によるドロップが無効になること。

        銀行業 12社中6社（50%）だけ売上総利益が欠損。AND 通過 6社 ≥ min_samples なので
        貪欲ドロップ（サンプル不足時の救済）は発動せず、率ドロップの有無だけが差になる。
        """
        _seed_sector(db, make_fin, n=12, industry="情報・通信業")
        _seed_sector2(db, make_fin, n=12, industry="銀行業", n_missing_gp=6, offset=100)
        params = {"features": ["pl_eps", "bs_bps", "ps_gross_profit"], "min_samples": 5}

        res_on = asyncio.run(execute_plugin(plugin, params, db))       # 既定 0.3
        stats_on = {s["industry"]: s for s in res_on["sector_stats"]}
        assert stats_on["銀行業"]["n"] == 12                            # 列を外して全社救済
        assert stats_on["銀行業"]["features"] == ["pl_eps", "bs_bps"]

        res_off = asyncio.run(execute_plugin(
            plugin, {**params, "sector_missing_rate": 1.0}, db))
        stats_off = {s["industry"]: s for s in res_off["sector_stats"]}
        assert stats_off["銀行業"]["n"] == 6                            # 従来挙動: 6社が AND で脱落
        assert "ps_gross_profit" in stats_off["銀行業"]["features"]
        assert res_off["n_sectors_with_dropped_features"] == 0

    def test_sector_greedy_drop_survives_rate_disabled(self, db, make_fin):
        """率ドロップ無効でも、min_samples に届かない業種は貪欲ドロップで救済されること。"""
        _seed_sector(db, make_fin, n=12, industry="情報・通信業")
        _seed_sector2(db, make_fin, n=8, industry="銀行業", offset=100)  # 業種内 100% 欠損

        res = asyncio.run(execute_plugin(plugin, {
            "features": ["pl_eps", "bs_bps", "ps_gross_profit"],
            "min_samples": 5, "sector_missing_rate": 1.0,
        }, db))
        stats = {s["industry"]: s for s in res["sector_stats"]}
        assert stats["銀行業"]["n"] == 8
        assert stats["銀行業"]["features"] == ["pl_eps", "bs_bps"]

    def test_resolve_zero_fill_flag(self, make_fin):
        """_resolve_per_share_value: dps NULL は zero_fill で 0.0 / OFF で None。"""
        from plugins.sector_ols import ZERO_FILL_FEATURES, _resolve_per_share_value

        assert ZERO_FILL_FEATURES == {"dps"}
        rec = make_fin(dps=None, pl_eps=None, bs_total_equity=1.0e9, bs_bps=500.0)
        assert _resolve_per_share_value(rec, "dps", 2.0e6, zero_fill=True) == 0.0
        assert _resolve_per_share_value(rec, "dps", 2.0e6, zero_fill=False) is None
        # 0 埋め対象外の列は zero_fill に関わらず None のまま（無配以外へ波及させない）
        assert _resolve_per_share_value(rec, "pl_eps", 2.0e6, zero_fill=True) is None
        # 値があればそのまま
        assert _resolve_per_share_value(rec, "bs_bps", 2.0e6, zero_fill=True) == 500.0

    def test_target_default_is_stock_price(self):
        """params_schema の target デフォルトが stock_price であること（market_cap 削除済み）。"""
        schema = plugin.params_schema()
        assert schema["target"]["default"] == "stock_price"
        options = schema["target"]["options"]
        assert len(options) == 1
        assert options[0]["value"] == "stock_price"


# ── サブメソッド単体テスト（#169：回帰検出粒度の向上）──────────────────────────
import statistics

from plugins.utils import normalize, winsorize


class TestPreprocessSector:
    """_preprocess_sector: winsorize(p1-p99) → z-score 正規化 + 切片列付与。"""

    def test_winsorize_then_zscore_and_intercept(self):
        features = ["f0", "f1"]
        # 100 サンプル。f0 と y に巨大外れ値を1つ仕込み、winsorize でクリップされることを見る
        rows = [[float(i), float(i) * 2.0] for i in range(100)]
        ys   = [float(i) for i in range(100)]
        rows[0][0] = 1e9
        ys[0]      = 1e9
        samples = [(rows[i], ys[i], None) for i in range(100)]

        X_norm, y_normed, y_mu, y_sd, X_win_cols, raw_y_win = \
            plugin._preprocess_sector(samples, features)

        # 切片列（1.0）＋特徴量列。各行は len(features)+1 要素
        assert all(row[0] == 1.0 for row in X_norm)
        assert all(len(row) == len(features) + 1 for row in X_norm)
        assert len(X_norm) == len(samples)

        # winsorize 適用: f0 列の外れ値（1e9）が p99 でクリップされ最大値が激減
        assert max(X_win_cols[0]) < 1e9
        assert X_win_cols[0] == winsorize([r[0] for r in rows])[0]

        # z-score 正規化: 第1特徴量列の平均≈0・標準偏差≈1
        feat0_norm = [row[1] for row in X_norm]
        assert abs(statistics.mean(feat0_norm)) < 1e-9
        assert abs(statistics.stdev(feat0_norm) - 1.0) < 1e-6

        # y も winsorize → zscore（mu/sd は winsorize 済み y から算出）
        assert raw_y_win == winsorize(ys)[0]
        _, exp_mu, exp_sd = normalize(raw_y_win, "zscore")
        assert y_mu == exp_mu and y_sd == exp_sd


class TestFitAndPredict:
    """_fit_and_predict: regularization による OLS / Ridge 分岐 + 逆正規化予測。"""

    def _xy(self):
        # 切片付き設計行列（線形 y=2x）。正規化済み入力という前提
        X_norm   = [[1.0, float(i)] for i in range(10)]
        y_normed = [0.5 * i for i in range(10)]
        return X_norm, y_normed

    def test_ols_branch(self):
        X_norm, y_normed = self._xy()
        result, all_yhat = plugin._fit_and_predict(
            X_norm, y_normed, y_mu=100.0, y_sd=2.0, regularization="ols")
        assert result is not None
        assert "alpha" not in result  # OLS は正則化パラメータを返さない
        # 逆正規化: yhat_norm * y_sd + y_mu と一致
        beta = result["beta"]
        expected = [sum(x * b for x, b in zip(row, beta)) * 2.0 + 100.0 for row in X_norm]
        assert all(abs(a - e) < 1e-9 for a, e in zip(all_yhat, expected))

    def test_ridge_branch(self):
        X_norm, y_normed = self._xy()
        result, all_yhat = plugin._fit_and_predict(
            X_norm, y_normed, y_mu=0.0, y_sd=1.0, regularization="ridge")
        assert result is not None
        assert "alpha" in result  # Ridge は選択された α を返す（OLS との分岐確認）
        beta = result["beta"]
        expected = [sum(x * b for x, b in zip(row, beta)) for row in X_norm]
        assert all(abs(a - e) < 1e-9 for a, e in zip(all_yhat, expected))

    def test_returns_none_on_empty(self):
        # フィット不能（空行列）→ (None, None)
        result, all_yhat = plugin._fit_and_predict([], [], 0.0, 1.0, "ols")
        assert result is None and all_yhat is None


class TestBuildStatEntry:
    """_build_stat_entry: 診断統計の NaN/欠損を安全に詰める（境界値）。"""

    def test_nan_values_packed_as_none(self):
        result = {
            "r2": 0.5, "adj_r2": 0.4, "rmse": 1.0,
            "df": 3, "rank": 3, "method": "ridge", "alpha": 1.0,
            "condition_number": float("nan"),               # NaN → None
            "p_value": [float("nan"), float("nan"), float("nan")],
            "t_stat":  [float("nan"), 2.0, float("nan")],   # 一部のみ有限
        }
        # 2特徴量（+切片）で check_collinearity が単列スカラー化を踏まない構成
        X_win_cols = [
            [1.0, 2.0, 3.0, 4.0, 5.0],
            [2.0, 1.0, 4.0, 3.0, 5.0],
        ]
        entry = plugin._build_stat_entry(
            sector="X", samples=[(None, 1.0, None)] * 5, result=result,
            y_sd=1.0, X_norm=[[1.0, 0.0, 0.0]] * 5, y_normed=[0.0] * 5,
            features=["f0", "f1"], regularization="ridge", X_win_cols=X_win_cols,
        )
        assert entry["condition_number"] is None           # NaN → None
        assert entry["p_values"] == [None, None, None]      # NaN → None
        assert entry["t_stats"] == [None, 2.0, None]        # 有限値のみ残る
        assert entry["n_significant_features"] is None      # ridge は算出しない
        assert "diagnostics" not in entry                   # ridge は HC3 診断をスキップ
        assert entry["n"] == 5 and entry["industry"] == "X"

    def test_finite_condition_number_rounded(self):
        result = {
            "r2": 0.5, "adj_r2": 0.4, "rmse": 1.0,
            "df": 3, "rank": 3, "method": "ridge", "alpha": 1.0,
            "condition_number": 12.3456,
            "p_value": [], "t_stat": [],
        }
        entry = plugin._build_stat_entry(
            sector="Y", samples=[(None, 1.0, None)] * 5, result=result,
            y_sd=1.0, X_norm=[[1.0, 0.0, 0.0]] * 5, y_normed=[0.0] * 5,
            features=["f0", "f1"], regularization="ridge",
            X_win_cols=[[1.0, 2.0, 3.0, 4.0, 5.0], [2.0, 1.0, 4.0, 3.0, 5.0]],
        )
        assert entry["condition_number"] == round(12.3456, 2)


# ── 部分プーリング（薄業種縮約）テスト ────────────────────────────────────────────

class TestShrinkage:
    """shrink_threshold による薄業種の gap_ratio 安定化を検証。"""

    FEATURES = ["pl_eps", "bs_bps"]  # 2特徴量: 薄業種でも OLS が回る最小構成

    def _seed_two_sectors(self, db, make_fin, n_thin=7, n_thick=20):
        """薄業種（n_thin 社・外れ値1社含む）＋厚業種（n_thick 社）を投入。"""
        recs = []
        # 厚業種: 正常データ
        for i in range(1, n_thick + 1):
            bps_val = 500.0 + 30.0 * i
            recs.append(make_fin(
                edinet_code=f"T{i:05d}", industry="厚業種",
                bs_total_equity=bps_val * 1.0e6,
                bs_bps=bps_val,
                pl_net_income=5.0e7 + 1.0e7 * i,
                pl_eps=50.0 + 5.0 * i,
                dps=10.0 + i,
                stock_price=800.0 + 50.0 * i,
                market_cap=1000.0 + 100.0 * i,
            ))
        # 薄業種: 正常 (n_thin-1) 社 ＋ 外れ値 1 社（stock_price が 50倍）
        for i in range(1, n_thin):
            bps_val = 600.0 + 40.0 * i
            recs.append(make_fin(
                edinet_code=f"S{i:05d}", industry="薄業種",
                bs_total_equity=bps_val * 1.0e6,
                bs_bps=bps_val,
                pl_net_income=4.0e7 + 8.0e6 * i,
                pl_eps=40.0 + 4.0 * i,
                dps=8.0 + i,
                stock_price=700.0 + 40.0 * i,
                market_cap=900.0 + 80.0 * i,
            ))
        # 外れ値: EPS・BPS は普通だが stock_price が極端
        recs.append(make_fin(
            edinet_code="SOUT1", industry="薄業種",
            bs_total_equity=650.0 * 1.0e6,
            bs_bps=650.0,
            pl_net_income=4.5e7,
            pl_eps=45.0,
            dps=9.0,
            stock_price=50000.0,  # 50倍の外れ値
            market_cap=60000.0,
        ))
        db.add_all(recs)
        db.commit()

    def test_shrink_threshold_in_return(self, db, make_fin):
        """shrink_threshold と n_shrunk_sectors が戻り値に含まれること。"""
        self._seed_two_sectors(db, make_fin)
        res = asyncio.run(execute_plugin(
            plugin,
            {"features": self.FEATURES, "min_samples": 5, "shrink_threshold": 15},
            db,
        ))
        assert "shrink_threshold" in res
        assert res["shrink_threshold"] == 15
        assert "n_shrunk_sectors" in res
        assert res["n_shrunk_sectors"] >= 0

    def test_no_shrinkage_when_threshold_zero(self, db, make_fin):
        """shrink_threshold=0 のとき n_shrunk_sectors=0（従来 separate OLS と同等）。"""
        self._seed_two_sectors(db, make_fin)
        res = asyncio.run(execute_plugin(
            plugin,
            {"features": self.FEATURES, "min_samples": 5, "shrink_threshold": 0},
            db,
        ))
        assert res["shrink_threshold"] == 0
        assert res["n_shrunk_sectors"] == 0

    def test_thin_sector_counted_as_shrunk(self, db, make_fin):
        """薄業種（n < threshold）が n_shrunk_sectors に計上されること。"""
        self._seed_two_sectors(db, make_fin, n_thin=7, n_thick=20)
        res = asyncio.run(execute_plugin(
            plugin,
            {"features": self.FEATURES, "min_samples": 5, "shrink_threshold": 15},
            db,
        ))
        # 薄業種 n=7 < threshold=15 → shrunk にカウントされる
        assert res["n_shrunk_sectors"] >= 1

    def test_shrinkage_reduces_gap_ratio_variance(self, db, make_fin):
        """薄業種に外れ値がある場合、縮約あり/なしで gap_ratio 標準偏差が低下すること。"""
        from database import RegressionResult
        self._seed_two_sectors(db, make_fin, n_thin=7, n_thick=20)

        # 縮約なし
        asyncio.run(execute_plugin(
            plugin,
            {"features": self.FEATURES, "min_samples": 5, "shrink_threshold": 0},
            db,
        ))
        thin_gaps_no_shrink = [
            r.gap_ratio for r in db.query(RegressionResult).all()
            if r.sector == "薄業種" and r.gap_ratio is not None
        ]
        db.query(RegressionResult).delete()
        db.commit()

        # 縮約あり
        asyncio.run(execute_plugin(
            plugin,
            {"features": self.FEATURES, "min_samples": 5, "shrink_threshold": 15},
            db,
        ))
        thin_gaps_shrunk = [
            r.gap_ratio for r in db.query(RegressionResult).all()
            if r.sector == "薄業種" and r.gap_ratio is not None
        ]

        assert len(thin_gaps_no_shrink) > 0 and len(thin_gaps_shrunk) > 0
        std_no_shrink = statistics.stdev(thin_gaps_no_shrink) if len(thin_gaps_no_shrink) > 1 else 0
        std_shrunk    = statistics.stdev(thin_gaps_shrunk)    if len(thin_gaps_shrunk) > 1 else 0
        # 縮約後の std は縮約前以下（外れ値がグローバル予測に引き寄せられる）
        assert std_shrunk <= std_no_shrink, (
            f"shrunk std={std_shrunk:.2f} should be <= no-shrink std={std_no_shrink:.2f}"
        )


# ── 母集団の期種分離（#436）─────────────────────────────────────────────────

class TestPeriodTypeIsolation:
    """回帰母集団は通期（annual）のみ。H1 が同居しても二重計上しない（#436）。

    H1 のフロー項目（売上・利益・CF）は半期分なので per-share 換算しても年次の
    説明変数と次元が揃わない（BS は期末値なので揃う）。同じ企業を2回カウントし、
    片方だけ説明変数が概ね半分、という状態で OLS を推定してしまうのを防ぐ。
    """

    def test_h1_rows_excluded_from_population(self, db, make_fin):
        _seed_sector(db, make_fin, n=12)
        # 同一 (edinet_code, year) に H1 を追加（period_end は annual より新しい）
        db.add(make_fin(edinet_code="E00001", industry="情報・通信業",
                        year=2023, period_end="2023-09-30", period_type="H1",
                        bs_bps=850.0, pl_eps=40.0, stock_price=1600.0,
                        bs_total_equity=850.0 * 1.05e6))
        db.commit()

        # period_type は WHERE 専用で転送しない（#482）ので、H1 の混入は
        # 「同じ edinet_code が2行になる」形と period_end の値で検出する。
        records = plugin._load_records(db, None, DEFAULT_FEATURES_PRICE)
        assert len({r.edinet_code for r in records}) == len(records)
        assert all(r.period_end != date(2023, 9, 30) for r in records)

    def test_company_with_newer_h1_year_still_loads_annual(self, db, make_fin):
        """H1 だけが新しい年度にある社でも annual 行が落ちない。

        サブクエリ側を annual で絞らないと max_year が H1 の年度になり、
        join 条件（year == max_year）に合う annual 行が 1 つも無くなる。
        """
        _seed_sector(db, make_fin, n=12)
        db.add(make_fin(edinet_code="E00001", industry="情報・通信業",
                        year=2024, period_end="2024-09-30", period_type="H1",
                        bs_bps=900.0, pl_eps=45.0, stock_price=1700.0))
        db.commit()

        records = plugin._load_records(db, None, DEFAULT_FEATURES_PRICE)
        loaded = {r.edinet_code: r for r in records}
        assert "E00001" in loaded
        # H1 が拾われていれば year=2024 / period_end=2024-09-30 になる
        assert loaded["E00001"].year == 2023
        assert loaded["E00001"].period_end != date(2024, 9, 30)

    def test_explicit_year_also_filters_h1(self, db, make_fin):
        """year 指定パス（別クエリ）でも H1 を除外する。"""
        _seed_sector(db, make_fin, n=12)
        db.add(make_fin(edinet_code="E00001", industry="情報・通信業",
                        year=2023, period_end="2023-09-30", period_type="H1"))
        db.commit()

        records = plugin._load_records(db, 2023, DEFAULT_FEATURES_PRICE)
        assert len({r.edinet_code for r in records}) == len(records)
        assert all(r.period_end != date(2023, 9, 30) for r in records)

    def test_all_years_loads_every_annual_row_but_not_h1(self, db, make_fin):
        """all_years=True は全年度の通期行を返す（時点再現 `sector_gap_asof` 用・#626）。"""
        _seed_sector(db, make_fin, n=12)
        db.add(make_fin(edinet_code="E00001", industry="情報・通信業",
                        year=2022, period_end="2022-03-31",
                        bs_bps=800.0, pl_eps=70.0, stock_price=1400.0))
        db.add(make_fin(edinet_code="E00001", industry="情報・通信業",
                        year=2023, period_end="2023-09-30", period_type="H1"))
        db.commit()

        records = plugin._load_records(db, None, DEFAULT_FEATURES_PRICE, all_years=True)
        e1 = sorted(r.year for r in records if r.edinet_code == "E00001")
        assert e1 == [2022, 2023]
        assert all(r.period_end != date(2023, 9, 30) for r in records)


# ── 当日回帰の母集団: 今買える社だけ（#780）─────────────────────────────────────

class TestTradablePopulation:
    """当日回帰（既定・year 指定）は廃止・価格停止の社を読まない。時点再現は絞らない（#780）。

    廃止社は最終株価のまま残り、整理銘柄の暴落価格（実測 `stock_price=1.0` → gap +47,963%）が
    業種の係数と α を通じて現役社の gap_ratio を動かしていた。判定は推奨系の表示母集団と
    同じ `tradable_filters`（唯一の源）。
    """

    DELISTED, STALE, LIVE, NO_ROW = "E00001", "E00002", "E00003", "E00004"

    def _seed(self, db, make_fin, make_company, make_price):
        from datetime import timedelta

        from database import PRICE_STALE_ALERT_BDAYS, stale_cutoff_date
        _seed_sector(db, make_fin, n=15)
        cutoff = date.fromisoformat(stale_cutoff_date(date.today(), PRICE_STALE_ALERT_BDAYS))
        db.add(make_company(edinet_code=self.DELISTED, sec_code="1001", is_active=False))
        # マスタの追随待ち（is_active は True のまま・最終足が cutoff の前日）＝#605 の停止
        db.add(make_company(edinet_code=self.STALE, sec_code="1002", is_active=True))
        db.add(make_price(edinet_code=self.STALE,
                          trade_date=(cutoff - timedelta(days=1)).isoformat()))
        db.add(make_company(edinet_code=self.LIVE, sec_code="1003", is_active=True))
        db.add(make_price(edinet_code=self.LIVE, trade_date=date.today().isoformat()))
        # NO_ROW は companies にも株価にも行が無い＝判定できないので落とさない（#555 と同型の欠測を作らない）
        db.commit()

    def _codes(self, db, year=None, **kw):
        return {r.edinet_code for r in plugin._load_records(db, year, DEFAULT_FEATURES_PRICE, **kw)}

    def test_default_path_drops_delisted_and_stale(self, db, make_fin, make_company, make_price):
        self._seed(db, make_fin, make_company, make_price)
        codes = self._codes(db)
        assert self.DELISTED not in codes
        assert self.STALE not in codes
        assert {self.LIVE, self.NO_ROW} <= codes
        assert len(codes) == 13

    def test_year_path_drops_delisted_and_stale(self, db, make_fin, make_company, make_price):
        self._seed(db, make_fin, make_company, make_price)
        codes = self._codes(db, 2023)
        assert self.DELISTED not in codes and self.STALE not in codes
        assert {self.LIVE, self.NO_ROW} <= codes

    def test_all_years_keeps_delisted(self, db, make_fin, make_company, make_price):
        """時点再現は今日の上場状態で絞らない。過去の月末に生きていた社を落とすと生存者バイアス。"""
        self._seed(db, make_fin, make_company, make_price)
        codes = self._codes(db, all_years=True)
        assert {self.DELISTED, self.STALE, self.LIVE, self.NO_ROW} <= codes

    def test_execute_does_not_write_excluded(self, db, make_fin, make_company, make_price):
        from database import RegressionResult
        self._seed(db, make_fin, make_company, make_price)
        asyncio.run(execute_plugin(plugin, {}, db))
        written = {ec for (ec,) in db.query(RegressionResult.edinet_code).all()}
        assert self.DELISTED not in written and self.STALE not in written
        assert self.LIVE in written


# ── 回帰に入らなかった社の古い行（#905）──────────────────────────────────────────

class TestNonPositivePrediction:
    """理論株価が 0 以下の社は乖離率・理論時価総額を空欄で保存し、業種内順位を末尾に置く（#1480）。

    株価の水準を当てる線形回帰なので、低位株・無配の社は 0 を割る（2026-12-18 実測 74 社）。
    負の理論値から出る −100% 未満の乖離率をランキングへ載せない。
    """

    @staticmethod
    def _rec(i, price):
        from types import SimpleNamespace
        return SimpleNamespace(edinet_code=f"E{i:05d}", year=2026, period_end=date(2026, 3, 31),
                               stock_price=price, market_cap=price * 10.0,
                               sec_code=f"{1000 + i}", company_name=f"社{i}")

    def test_persist_blanks_non_positive_and_ranks_it_last(self, db):
        from database import RegressionResult
        samples = [((), 100.0, self._rec(1, 100.0)),
                   ((), 84.0, self._rec(2, 84.0)),     # 予測が負（6494 の形）
                   ((), 200.0, self._rec(3, 200.0)),
                   ((), 50.0, self._rec(4, 50.0))]      # 予測がちょうど 0
        yhat = [150.0, -609.9, 100.0, 0.0]
        preds = plugin._persist_and_rank(db, "機械", samples, yhat, "ridge")

        rows = {r.edinet_code: r for r in db.query(RegressionResult).all()}
        assert len(rows) == 4                                       # 行は書く（空欄で上書き）
        for ec in ("E00002", "E00004"):
            assert rows[ec].gap_ratio is None
            assert rows[ec].predicted_market_cap is None
        assert rows["E00001"].gap_ratio == pytest.approx(50.0)
        assert rows["E00001"].predicted_market_cap == pytest.approx(1500.0)
        assert rows["E00003"].gap_ratio == pytest.approx(-50.0)

        rank = {p["sec_code"]: p["sector_rank"] for p in preds}
        # 値のある社が先（乖離率の昇順）、空欄は「0%」の位置に紛れず末尾
        assert rank["1003"] == 1 and rank["1001"] == 2
        assert {rank["1002"], rank["1004"]} == {3, 4}

    def test_execute_blanks_a_negative_prediction(self, db, make_fin, monkeypatch):
        from database import RegressionResult
        from plugins.sector_ols import SectorOLSPlugin
        _seed_sector(db, make_fin, n=12)
        p = SectorOLSPlugin()
        real = p._fit_and_predict

        def _one_negative(*a, **k):
            result, yhat = real(*a, **k)
            return result, [-1.0] + list(yhat[1:])
        monkeypatch.setattr(p, "_fit_and_predict", _one_negative)

        res = asyncio.run(execute_plugin(p, {}, db))
        rrs = db.query(RegressionResult).all()
        assert len(rrs) == 12
        blank = [r for r in rrs if r.gap_ratio is None]
        assert len(blank) == 1 and blank[0].predicted_market_cap is None
        assert all(r.predicted_market_cap is not None for r in rrs if r.gap_ratio is not None)
        last = max(res["results"], key=lambda x: x["sector_rank"])
        assert last["gap_ratio"] is None


class TestPruneRowsLeftOutOfTheFit:
    """回帰に入らなかった社の前回までの gap_ratio を `regression_results` から消す（#905）。

    保存は上書きなので、列が空欄になって外れた社には、前回の値（#900 の前なら単体の値から計算した
    乖離率）が残り、`financial_metrics` VIEW が同じキーで結合して乖離分析と買い推奨に出続ける。
    消すのは今回読んだ行だけ——過去の年度の行と、読まなかった廃止の社の行（#780）は残す。
    """

    LATEST = "2023-03-31"
    DELISTED = "E00014"

    def _seed(self, db, make_fin, make_company):
        _seed_sector(db, make_fin, n=12)
        _add_missing_gross_profit(db, make_fin)
        # 廃止の社（全列そろう）。当日回帰は読まない＝前回の行は消さず、表示は tradable_filters が隠す
        _add_missing_gross_profit(db, make_fin, edinet_code=self.DELISTED)
        db.query(FinancialRecord).filter_by(edinet_code=self.DELISTED).update(
            {"pl_gross_profit": 9.0e8})
        db.add(make_company(edinet_code=self.DELISTED, sec_code="1014", is_active=False))
        db.commit()
        _seed_regression_rows(db, [
            ("E00001", 2023, self.LATEST),        # 今回も回帰に入る → 上書き
            (_MISSING_GP, 2023, self.LATEST),     # 今回は外れる → 消す
            (_MISSING_GP, 2022, "2022-03-31"),    # 過去の年度 → 今回読んでいないので残す
            (self.DELISTED, 2023, self.LATEST),   # 廃止 → 読んでいないので残す
        ])

    def test_removes_only_rows_read_this_time_and_left_out(self, db, make_fin, make_company):
        from database import RegressionResult
        self._seed(db, make_fin, make_company)

        res = asyncio.run(execute_plugin(plugin, {}, db))

        keys = _regression_keys(db)
        assert (_MISSING_GP, 2023, self.LATEST) not in keys
        assert (_MISSING_GP, 2022, "2022-03-31") in keys
        assert (self.DELISTED, 2023, self.LATEST) in keys
        assert len(keys) == 12 + 2
        overwritten = db.query(RegressionResult).filter_by(edinet_code="E00001").one()
        assert overwritten.gap_ratio != 999.0
        assert res["n_removed_stale"] == 1

    def test_counts_exclusions_by_column(self, db, make_fin, make_company):
        self._seed(db, make_fin, make_company)

        res = asyncio.run(execute_plugin(plugin, {}, db))

        assert res["n_total"] == 12
        assert res["n_excluded_missing"] == 1
        assert [(d["feature"], d["missing"]) for d in res["excluded_by_feature"]] == [
            ("ps_gross_profit", 1)]
        assert res["excluded_by_feature"][0]["label"]

    def test_nothing_is_removed_when_no_sector_fits(self, db, make_fin):
        """1業種も当てはめられない回（設定の誤り・データ不足）は表を空にしない。"""
        _seed_sector(db, make_fin, n=3)
        _seed_regression_rows(db, [("E00001", 2023, self.LATEST)])

        with pytest.raises(ValueError):
            asyncio.run(execute_plugin(plugin, {}, db))

        assert _regression_keys(db) == {("E00001", 2023, self.LATEST)}

    def test_predict_gaps_does_not_touch_the_table(self, db, make_fin, make_company):
        """時点再現の経路（#626）は DB に書かない＝消しもしない。"""
        from plugins.utils import coerce_params
        self._seed(db, make_fin, make_company)
        before = _regression_keys(db)
        plugin.predict_gaps(plugin._load_records(db, None, DEFAULT_FEATURES_PRICE),
                            coerce_params(plugin.params_schema(), {}))
        assert _regression_keys(db) == before


# ── predict_gaps(): 保存しない計算経路（#626）──────────────────────────────────

class TestPredictGaps:
    """`predict_gaps` は `execute` と同じ手続きで、DB へは書かない。"""

    @staticmethod
    def _params(**raw):
        from plugins.utils import coerce_params
        return coerce_params(plugin.params_schema(), raw)

    @pytest.mark.parametrize("raw", [{}, {"regularization": "ridge"},
                                     {"features": ["pl_eps", "bs_bps"], "shrink_threshold": 30}])
    def test_matches_what_execute_persists(self, db, make_fin, raw):
        # 2業種（銀行業は売上総利益が業種内 100% 欠損＝業種別の採用列が効く）。
        # shrink_threshold=30 で両業種とも縮約が掛かる経路も通す。
        from database import RegressionResult
        _seed_sector(db, make_fin, n=12)
        _seed_sector2(db, make_fin, n=8)
        records = plugin._load_records(db, None, self._params(**raw)["features"])
        gaps = plugin.predict_gaps(records, self._params(**raw))

        asyncio.run(execute_plugin(plugin, raw, db))
        persisted = {(r.edinet_code, r.year, r.period_end): r.gap_ratio
                     for r in db.query(RegressionResult).all()}
        assert gaps == persisted
        assert len(gaps) == 20

    def test_writes_nothing(self, db, make_fin):
        from database import RegressionResult
        _seed_sector(db, make_fin, n=12)
        records = plugin._load_records(db, None, DEFAULT_FEATURES_PRICE)
        gaps = plugin.predict_gaps(records, self._params())
        assert len(gaps) == 12
        assert db.query(RegressionResult).count() == 0

    def test_sector_below_min_samples_yields_no_gap(self, db, make_fin):
        _seed_sector(db, make_fin, n=12)
        _seed_sector2(db, make_fin, n=3)          # min_samples=5 未満の業種
        records = plugin._load_records(db, None, DEFAULT_FEATURES_PRICE)
        gaps = plugin.predict_gaps(records, self._params())
        assert {k[0] for k in gaps} == {f"E{i:05d}" for i in range(1, 13)}

    @staticmethod
    def _noisy_records():
        """ノイズのある30社の業種＋縮約が掛かる6社の業種（うち1社は同じ年度に期末違いの2行）。

        本番には同じ (edinet_code, year) に期末違いの通期行を持つ社が実在する（決算期変更・
        実測12件）。DB を通さず `_SectorRec` 形の行を直接組む（`_load_records` の戻りと同じ形）。
        """
        import random
        from collections import namedtuple
        rec_cls = namedtuple("_SectorRec", sector_load_fields(DEFAULT_FEATURES_PRICE))
        rng = random.Random(11)

        def _row(ec, industry, period_end, i):
            bps = 800.0 + 40.0 * i + rng.gauss(0, 60.0)
            shares = 1.0e6 + 5.0e4 * i
            vals = dict.fromkeys(rec_cls._fields)
            vals.update(
                edinet_code=ec, sec_code=ec[-4:], company_name=ec, industry=industry,
                year=2024, period_end=period_end,
                stock_price=max(100.0, 1500.0 + 60.0 * i + rng.gauss(0, 400.0)),
                market_cap=1000.0 + 50.0 * i, issued_shares=shares,
                bs_total_equity=bps * shares, bs_bps=bps,
                pl_eps=80.0 + 4.0 * i + rng.gauss(0, 15.0), dps=20.0 + rng.gauss(0, 5.0),
                pl_revenue=1.0e9 + 1.0e8 * i + rng.gauss(0, 2.0e8),
                pl_gross_profit=4.0e8 + 4.0e7 * i + rng.gauss(0, 8.0e7),
                pl_operating_profit=1.0e8 + 1.5e7 * i + rng.gauss(0, 3.0e7),
                bs_total_assets=2.0e9 + 1.0e8 * i + rng.gauss(0, 3.0e8),
                bs_total_liabilities=1.0e9 + 5.0e7 * i + rng.gauss(0, 2.0e8),
                cf_operating_cf=1.2e8 + 1.2e7 * i + rng.gauss(0, 4.0e7),
                cf_free_cf=8.0e7 + 8.0e6 * i + rng.gauss(0, 3.0e7),
            )
            return rec_cls(**vals)

        recs = [_row(f"E{i:05d}", "情報・通信業", date(2025, 3, 31), i) for i in range(1, 31)]
        recs += [_row(f"E{100 + i:05d}", "小売業", date(2025, 3, 31), i) for i in range(1, 6)]
        # 決算期変更: 同じ 2024 年度に 2024-03-31 と 2024-12-31 の2行
        recs.append(_row("E00199", "小売業", date(2024, 3, 31), 7))
        recs.append(_row("E00199", "小売業", date(2024, 12, 31), 9))
        return recs

    @pytest.mark.parametrize("regularization", ["none", "ridge"])
    def test_gaps_ignore_row_order(self, regularization):
        # #697: 同じ行を並べ替えただけで gap が変わってはいけない。
        # - ridge: α を選ぶ CV の fold が並びで決まっていた（シャッフルなしの KFold）
        # - none(OLS) / ridge 共通: 縮約に使う全社プール予測を (edinet_code, year) で引いていたので、
        #   期末違いの2行はどちらの予測で縮約されるかが並びで決まっていた
        import random
        params = self._params(regularization=regularization, shrink_threshold=15)
        recs = self._noisy_records()
        base = plugin.predict_gaps(recs, params)
        assert ("E00199", 2024, date(2024, 3, 31)) in base
        assert ("E00199", 2024, date(2024, 12, 31)) in base
        for seed in range(6):
            shuffled = recs[:]
            random.Random(seed).shuffle(shuffled)
            got = plugin.predict_gaps(shuffled, params)
            assert got.keys() == base.keys()
            for k, v in base.items():
                assert got[k] == pytest.approx(v, abs=0.01), (seed, k)


# ── 期末後分割の年の行の基準の遅れ（#758・ADR-0055 決定4-12）───────────────────────

class TestBasisLagAtLoad:
    """`_load_records` が係数表の基準の遅れ（#753）を ps_* の分母と dps に当てる。

    期末後分割の年の行は、株価と1株指標が分割後の基準なのに、期末の発行済株式数と（多くの社で）
    1株配当が分割前のまま残る。sector_ols は VIEW を通らず `financial_records` を読むので VIEW の
    補正（決定4-11）が届かず、ps_* と dps が分割比ぶん大きく出て gap_ratio が割安側へ寄っていた
    （実測 87 社の中央値 55.0%・他社 16.5%）。当て損ねても失敗としては現れない。
    """

    @staticmethod
    def _lag(db, edinet_code="E00001", year=2023, *, factor=1.0, shares_lag=1.0, dps_lag=1.0):
        from database import SplitAdjustmentFactor
        db.add(SplitAdjustmentFactor(edinet_code=edinet_code, year=year, factor=factor,
                                     shares_lag=shares_lag, dps_lag=dps_lag, n_events=0))
        db.commit()

    @staticmethod
    def _one(records, edinet_code="E00001"):
        return {r.edinet_code: r for r in records}[edinet_code]

    def test_record_issued_shares_carries_the_shares_lag(self, db, make_fin):
        db.add(make_fin(issued_shares=1.0e6, bs_bps=1000.0, bs_total_equity=1.0e9,
                        stock_price=1500.0))
        db.commit()
        self._lag(db, shares_lag=2.0)
        r = self._one(plugin._load_records(db, None, DEFAULT_FEATURES_PRICE))
        assert r.issued_shares == pytest.approx(2.0e6)

    def test_master_issued_shares_is_not_lagged(self, db, make_fin, make_company):
        """XBRL の期末値が無くマスタへ落ちる行には掛けない（マスタは最新の株数＝既に分割後）。"""
        db.add(make_company(issued_shares=1.5e6))
        db.add(make_fin(issued_shares=None, bs_bps=None, bs_total_equity=None,
                        stock_price=1500.0))
        db.commit()
        self._lag(db, shares_lag=2.0)
        r = self._one(plugin._load_records(db, None, DEFAULT_FEATURES_PRICE))
        assert r.issued_shares == pytest.approx(1.5e6)

    def test_dps_is_divided_by_the_dps_lag(self, db, make_fin):
        db.add(make_fin(issued_shares=1.0e6, dps=120.0, stock_price=1500.0))
        db.add(make_fin(edinet_code="E00002", issued_shares=1.0e6, dps=None, stock_price=1500.0))
        db.commit()
        self._lag(db, dps_lag=2.0)
        self._lag(db, "E00002", dps_lag=2.0)
        recs = plugin._load_records(db, None, DEFAULT_FEATURES_PRICE)
        assert self._one(recs).dps == pytest.approx(60.0)
        # NULL は NULL のまま（無配の 0 埋めは後段の _resolve_per_share_value が持つ・#434）
        assert self._one(recs, "E00002").dps is None

    def test_market_cap_and_stock_price_stay_raw(self, db, make_fin):
        """VIEW が predicted_market_cap（予測株価 ÷ 株価 × この market_cap）へ shares_lag を掛ける
        （決定4-11-5）ので、ここで market_cap を直すと二重になる。株価は既に分割後の基準。"""
        db.add(make_fin(issued_shares=1.0e6, stock_price=1500.0, market_cap=1500.0))
        db.commit()
        self._lag(db, shares_lag=2.0, dps_lag=2.0)
        r = self._one(plugin._load_records(db, None, DEFAULT_FEATURES_PRICE))
        assert r.market_cap == pytest.approx(1500.0)
        assert r.stock_price == pytest.approx(1500.0)

    @pytest.mark.parametrize("year", [None, 2023])
    def test_factor_restates_per_share_values_to_todays_units(self, db, make_fin, year):
        """当日回帰では 1 株指標と株数を今の株価の単位へ揃える（#1357）。株価は動かさない。"""
        db.add(make_fin(issued_shares=1.0e6, dps=120.0, pl_eps=100.0, bs_bps=1000.0, stock_price=1500.0,
                        market_cap=1500.0))
        db.commit()
        self._lag(db, factor=2.0)
        r = self._one(plugin._load_records(db, year, DEFAULT_FEATURES_PRICE))
        assert (r.pl_eps, r.bs_bps, r.dps) == (pytest.approx(50.0), pytest.approx(500.0), pytest.approx(60.0))
        assert (r.issued_shares, r.market_cap) == (pytest.approx(2.0e6), pytest.approx(3000.0))
        assert r.stock_price == pytest.approx(1500.0)

    def test_factor_does_not_touch_the_master_issued_shares(self, db, make_fin, make_company):
        """マスタの株数は最新＝もう分割後。F を掛けない。"""
        db.add(make_company(issued_shares=2.0e6))
        db.add(make_fin(issued_shares=None, bs_bps=None, bs_total_equity=None, stock_price=1500.0))
        db.commit()
        self._lag(db, factor=2.0)
        r = self._one(plugin._load_records(db, None, DEFAULT_FEATURES_PRICE))
        assert r.issued_shares == pytest.approx(2.0e6)

    @pytest.mark.parametrize("kw", [{"all_years": True}, {"period_end_until": date(2024, 3, 31)}])
    def test_factor_is_not_applied_on_the_point_in_time_paths(self, db, make_fin, kw):
        """時点再現（`sector_gap_asof`）は自分で月末株価 × F へ差し替える。ここで掛けると 2 回になる。"""
        db.add(make_fin(year=2023, period_end=date(2023, 3, 31), issued_shares=1.0e6, stock_price=1500.0,
                        market_cap=1500.0, pl_eps=100.0, bs_bps=1000.0, dps=20.0))
        db.commit()
        self._lag(db, factor=2.0)
        r = self._one(plugin._load_records(db, None, DEFAULT_FEATURES_PRICE, **kw))
        assert (r.stock_price, r.market_cap, r.issued_shares) == (1500.0, 1500.0, 1.0e6)
        assert (r.pl_eps, r.bs_bps, r.dps) == (100.0, 1000.0, 20.0)

    def test_split_after_the_latest_period_equals_a_row_filed_after_the_split(self, db, make_fin):
        """F=5 が入った社の gap は、決算が分割の後の単位で出ていた場合と一致する（全社の gap も）。

        F を当てないと別の値になる（空振りの確認）。予測時価総額は VIEW の時価総額（株価 × 株数 × F）と同じ単位。
        """
        from database import FinancialRecord, RegressionResult
        self._seed_noisy(db, make_fin)

        def results():
            asyncio.run(execute_plugin(plugin, {}, db))
            db.expire_all()
            return {r.edinet_code: (r.gap_ratio, r.predicted_market_cap) for r in db.query(RegressionResult).all()}

        # 株価だけが 1/5（分割の後）・決算と株数は分割の前。時価総額（株価 × 株数）も 1/5 に見える
        rec = db.query(FinancialRecord).filter_by(edinet_code="E00007").one()
        year, mcap = rec.year, rec.market_cap
        rec.stock_price, rec.market_cap = rec.stock_price / 5.0, mcap / 5.0
        db.commit()
        without = results()
        self._lag(db, "E00007", year, factor=5.0)
        after = results()

        # 同じ決算が分割の後の単位で出ていた場合（F なし）
        from database import SplitAdjustmentFactor
        db.query(SplitAdjustmentFactor).delete()
        rec = db.query(FinancialRecord).filter_by(edinet_code="E00007").one()
        rec.issued_shares, rec.market_cap = rec.issued_shares * 5.0, mcap
        rec.pl_eps, rec.bs_bps, rec.dps = rec.pl_eps / 5.0, rec.bs_bps / 5.0, rec.dps / 5.0
        db.commit()
        filed_after = results()

        assert {k: v[0] for k, v in after.items()} == pytest.approx({k: v[0] for k, v in filed_after.items()})
        assert after["E00007"][1] == pytest.approx(filed_after["E00007"][1], abs=1.0)
        assert abs(without["E00007"][0] - after["E00007"][0]) > 1.0

    @pytest.mark.parametrize("mode", ["latest", "year", "all_years"])
    def test_every_load_path_applies_the_lag(self, db, make_fin, mode):
        """最新・年度指定・全年度（時点再現 `sector_gap_asof`）の3経路とも同じ補正を通る。"""
        db.add(make_fin(year=2022, period_end="2022-03-31", issued_shares=1.0e6, dps=100.0,
                        stock_price=1400.0))
        db.add(make_fin(year=2023, period_end="2023-03-31", issued_shares=1.0e6, dps=120.0,
                        stock_price=1500.0))
        db.commit()
        self._lag(db, year=2023, shares_lag=2.0, dps_lag=2.0)
        year, all_years = {"latest": (None, False), "year": (2023, False),
                           "all_years": (None, True)}[mode]
        recs = plugin._load_records(db, year, DEFAULT_FEATURES_PRICE, all_years=all_years)
        by_year = {r.year: r for r in recs}
        assert by_year[2023].issued_shares == pytest.approx(2.0e6)
        assert by_year[2023].dps == pytest.approx(60.0)
        if mode == "all_years":                  # 遅れの無い年は生値のまま
            assert by_year[2022].issued_shares == pytest.approx(1.0e6)
            assert by_year[2022].dps == pytest.approx(100.0)

    def test_lag_columns_and_directions_follow_the_ledger(self, db, make_fin):
        """遅れの列と向きは、VIEW と同じ唯一の源（`corporate_actions`）に従う。

        market_cap = 株価 × 株数、div_yield = 配当 ÷ 株価。VIEW がこの2列へ当てる遅れの列と向きが、
        そのまま分母の生の列（issued_shares / dps）の補正になる。VIEW 側は
        `tests/test_split_adjustment_factors.py::TestViewAppliesTheDirections` が同じ表と照合する。
        """
        import corporate_actions as C
        from database import SplitAdjustmentFactor

        db.add(make_fin(issued_shares=1.0e6, dps=120.0, stock_price=1500.0))
        db.commit()
        lags = {C.BASIS_LAG_COLUMN["market_cap"]: 2.0, C.BASIS_LAG_COLUMN["div_yield"]: 4.0}
        db.add(SplitAdjustmentFactor(edinet_code="E00001", year=2023, factor=1.0, n_events=0,
                                     **lags))
        db.commit()
        r = self._one(plugin._load_records(db, None, DEFAULT_FEATURES_PRICE))
        assert r.issued_shares / 1.0e6 == pytest.approx(2.0 ** C.COLUMN_DIRECTION["market_cap"])
        assert r.dps / 120.0 == pytest.approx(4.0 ** C.COLUMN_DIRECTION["div_yield"])

    @staticmethod
    def _seed_noisy(db, make_fin, n=30):
        """回帰が補間にならない（残差が残る）ようノイズを入れた n 社。株数は XBRL の期末値で持つ。

        `_seed_sector`（12 社・10 特徴量）は係数 11 個に対して社数がほぼ同じで、当てはめが補間に
        なり全社の gap が 0.0 に丸まる——入力を変えても gap が動かず、この照合が空振りする。
        """
        import random
        rng = random.Random(758)
        recs = []
        for i in range(1, n + 1):
            shares = 1.0e6 + 5.0e4 * i
            bps = 800.0 + 40.0 * i + rng.gauss(0, 60.0)
            recs.append(make_fin(
                edinet_code=f"E{i:05d}", issued_shares=shares,
                bs_bps=bps, bs_total_equity=bps * shares,
                pl_eps=80.0 + 4.0 * i + rng.gauss(0, 15.0),
                dps=20.0 + rng.gauss(0, 5.0),
                pl_revenue=1.0e9 + 1.0e8 * i + rng.gauss(0, 2.0e8),
                pl_gross_profit=4.0e8 + 4.0e7 * i + rng.gauss(0, 8.0e7),
                pl_operating_profit=1.0e8 + 1.5e7 * i + rng.gauss(0, 3.0e7),
                bs_total_assets=2.0e9 + 1.0e8 * i + rng.gauss(0, 3.0e8),
                bs_total_liabilities=1.0e9 + 5.0e7 * i + rng.gauss(0, 2.0e8),
                cf_operating_cf=1.2e8 + 1.2e7 * i + rng.gauss(0, 4.0e7),
                cf_free_cf=8.0e7 + 8.0e6 * i + rng.gauss(0, 3.0e7),
                stock_price=max(100.0, 1500.0 + 60.0 * i + rng.gauss(0, 400.0)),
                market_cap=1000.0 + 50.0 * i,
            ))
        db.add_all(recs)
        db.commit()

    def test_execute_regresses_on_the_restated_values(self, db, make_fin):
        """遅れ付きの社の gap は、生値を分割後の基準へ書き直して遅れを外した場合と一致する。

        つまり回帰と予測は補正後の値だけを見ている。遅れを当てない場合と gap が違うことも
        確かめる（補正が効かない種の値で空振りしていないこと）。
        """
        from database import FinancialRecord, RegressionResult, SplitAdjustmentFactor

        def _gaps():
            asyncio.run(execute_plugin(plugin, {}, db))
            return {r.edinet_code: r.gap_ratio for r in db.query(RegressionResult).all()}

        self._seed_noisy(db, make_fin)
        # E00001 を「期末後分割（1:2）の年の行」にする: 株数と配当が分割前のまま残る
        fr = db.query(FinancialRecord).filter_by(edinet_code="E00001").one()
        shares, dps = fr.issued_shares, fr.dps
        fr.issued_shares, fr.dps = shares / 2, dps * 2
        db.commit()
        unlagged = _gaps()

        self._lag(db, shares_lag=2.0, dps_lag=2.0)
        lagged = _gaps()

        # 同じ行を分割後の基準へ書き直し、遅れを外して回し直す
        fr.issued_shares, fr.dps = shares, dps
        db.query(SplitAdjustmentFactor).delete()
        db.commit()
        restated = _gaps()

        assert lagged == restated
        assert unlagged["E00001"] != restated["E00001"]


class TestMeasureSectorCoverageScript:
    """`scripts/measure_sector_coverage.py`（MODELS.md が案内する実測手順）が現行の私的 API で動く（#762）。

    このスクリプトは `_load_records` と `_persist_and_rank` を差し替えて使う。#482 で `_load_records` に
    `features` が足されたとき追随しておらず `TypeError` で止まっていたが、`scripts/` は CI で実行されない
    ので失敗として現れなかった。シグネチャを変えた人がこのファイルで落ちを見るよう、ここで通し実行する。
    """

    def test_runs_to_end_without_writing(self, db, make_fin, monkeypatch, capsys):
        from database import RegressionResult
        from scripts import measure_sector_coverage as m

        _seed_sector(db, make_fin, n=12)
        monkeypatch.setattr(m, "SessionLocal", lambda: db)
        m.main([])

        out = capsys.readouterr().out
        assert "読み込み: 12 レコード" in out
        assert "★新既定" in out
        # 書き込みは差し替えで止まっている（実測のたびに本番の gap を上書きしない）
        assert db.query(RegressionResult).count() == 0
        # 差し替えは専用のインスタンスに当てる。登録済みのシングルトンに当てると、後続の sector_ols が
        # 書かず・読み直さないまま動き、外す実装にすると中断時に取り残したワーカーが正本へ書く
        assert "_load_records" not in vars(plugin)
        assert "_persist_and_rank" not in vars(plugin)
        assert "_prune_unwritten" not in vars(plugin)

    def test_does_not_delete_rows_of_excluded_companies(self, db, make_fin, monkeypatch, capsys):
        """回帰に入らなかった社の行も消さない（#905）。削除の対象は「回帰に入ったか」で決まるので、
        upsert だけ止めると、設定ごとに外れた社の行が正本から消える。"""
        from database import RegressionResult
        from scripts import measure_sector_coverage as m

        _seed_sector(db, make_fin, n=12)
        _add_missing_gross_profit(db, make_fin)
        _seed_regression_rows(db, [(_MISSING_GP, 2023, "2023-03-31")])
        monkeypatch.setattr(m, "SessionLocal", lambda: db)
        m.main([])
        capsys.readouterr()

        assert _regression_keys(db) == {(_MISSING_GP, 2023, "2023-03-31")}
        assert db.query(RegressionResult).one().gap_ratio == 999.0


class TestMeasureRidgeAlphaStabilityScript:
    """`scripts/measure_ridge_alpha_stability.py`（ADR-0064 の実測値の正本）が現行の私的 API で動く（#761）。

    `_prepare_fit` / `_fit_sector` を直に呼び、旧格子は `plugins.utils.RIDGE_ALPHAS` の差し替えで当てる。
    `scripts/` は CI で実行されないので、ここで通し実行する（#762 と同じ理由）。
    """

    def test_runs_to_end_without_writing(self, db, make_fin, monkeypatch, capsys):
        import plugins.utils as putils
        from database import RegressionResult
        from scripts import measure_ridge_alpha_stability as m

        _seed_sector(db, make_fin, n=20)
        _seed_sector2(db, make_fin, n=20, industry="電気機器", n_missing_gp=0)
        monkeypatch.setattr(m, "SessionLocal", lambda: db)
        before = putils.RIDGE_ALPHAS
        assert m.main(["--reps", "2"]) == 0

        out = capsys.readouterr().out
        for head in ("[1] 谷の平坦さ", "[3] 切替の一度きりの移動", "[4] 安定性", "1社抜き", "2%抜き", "所要:"):
            assert head in out
        assert "情報・通信業" in out and "電気機器" in out
        # 書き込みは経路として持たない（実測のたびに本番の gap を上書きしない）
        assert db.query(RegressionResult).count() == 0
        # 旧格子の差し替えは必ず戻る（戻らないと同じプロセスの後続が7点で回る）
        assert putils.RIDGE_ALPHAS is before

    def test_alpha_swap_is_restored_on_error(self):
        import plugins.utils as putils
        from scripts import measure_ridge_alpha_stability as m

        before = putils.RIDGE_ALPHAS
        with pytest.raises(RuntimeError):
            with m.ridge_alphas(m.LEGACY_ALPHAS):
                assert putils.RIDGE_ALPHAS == m.LEGACY_ALPHAS
                raise RuntimeError("boom")
        assert putils.RIDGE_ALPHAS is before

    def test_drop_keys_is_reproducible_and_per_sector(self):
        import numpy as np
        from scripts import measure_ridge_alpha_stability as m

        keys = {"A": [("E1", 2025, None), ("E2", 2025, None), ("E3", 2025, None)],
                "B": [(f"E{i}", 2025, None) for i in range(10, 110)]}
        d1 = m.drop_keys(keys, 0.02, 1, np.random.default_rng(5))
        d2 = m.drop_keys(keys, 0.02, 1, np.random.default_rng(5))
        assert d1 == d2
        assert len(d1 & set(keys["A"])) == 1      # 最低1社
        assert len(d1 & set(keys["B"])) == 2      # 100社の 2%
