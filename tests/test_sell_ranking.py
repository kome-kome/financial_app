"""plugins/sell_ranking.py のユニットテスト。

手法は 1 つだけ（ADR-0071）: 売り専用の予測 S2 の低い順に並べ、下位 1/5 が「売却」（並びのキーは ADR-0076）。
S2 が使えない回は M-6 の μ̂ の低い順へ倒す。**S2 を入れていないテストはこの倒れた経路を通る**
（Render と同じ状態＝M-6 の μ̂ だけで並ぶ）。S2 で並ぶ経路は TestSellKeySource。
純粋: parse_holdings / _compute_trend / n_to_sell / assign_actions / 外した手法が戻っていないこと。
execute(): 並び・札・データ不足・not_found / invalid・損益・トレンド（参考）（in-memory SQLite）。
買い候補の社を売却から外す決まり（ADR-0088）は TestBuyCandidatesAreNotSold。
依存ゲート（M-6 の μ̂）は execute_plugin 経由で確かめる。
保有の中身をサーバーのログへ残さないこと（#1553）は TestHoldingsStayOutOfTheLog（API 経由）。
"""
import asyncio
import logging
import os
import re
import sys
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import api
from database import FinancialMetric, iso_week_start
from plugins import execute_plugin
from plugins import sell_ranking as sr
from plugins.base import DependencyError
from plugins.utils import coerce_params
from plugins.sell_ranking import (
    MU_SOURCE, SELL_QUANTILES, SELL_SELECT_COLS, plugin, _WeeklyBar, _TREND_LOOKBACK_DAYS,
    parse_holdings, _compute_trend, n_to_sell, assign_actions,
)

ROOT = Path(__file__).resolve().parent.parent


def _run(raw, db):
    """依存ゲートをバイパスして execute を直接実行（coerce 済み params を渡す）。"""
    return plugin.execute(coerce_params(plugin.params_schema(), raw), db)


def _wk(week_start, close):
    return SimpleNamespace(week_start=week_start, close_last=close)


def _universe(make_metric, n, **kw):
    """最新年度の会社を n 社（sec_code=1001.., edinet=E0001..）。"""
    return [make_metric(edinet_code=f"E{i:04d}", sec_code=f"{1000 + i}",
                        company_name=f"会社{i}", year=2023, **kw) for i in range(1, n + 1)]


def _seed_m6(db, mus, r1_primes=None, fillers=sr.KEEP_TOP):
    """M-6 の μ̂ を入れる。`fillers` は、保有していない μ̂ の高い社の数（買い候補の枠を埋める）。

    買い候補の社には売却を付けない（ADR-0088）ので、社の少ない検体のままだと全社が上位 10 社に入り、札が付かない。
    """
    from database import replace_macro_enet_scores
    r1_primes = r1_primes or {}
    mus = {**mus, **{f"EF{i:03d}": 9.0 + i for i in range(fillers)}}
    replace_macro_enet_scores(
        db, [{"edinet_code": ec, "mu": v, "r1_prime": r1_primes.get(ec)} for ec, v in mus.items()],
        "2026-07-29")


# ── 手法は 1 つだけ（ADR-0071）──────────────────────────────────────────────

class TestSingleMethod:
    def test_mu_source_is_m6(self):
        assert MU_SOURCE == "macro_enet"
        assert plugin.depends_on == ["macro_enet"]

    def test_only_holdings_is_a_parameter(self):
        """プリセット・ウェイト・閾値・トレンド補正・μ の出所・R3 足切りは選べない。"""
        assert set(plugin.params_schema()) == {"holdings"}

    def test_retired_parameters_have_no_effect(self):
        """外した手法の値を送っても execute へ届かない（coerce_params は schema に無いキーを捨てる）。
        並びが μ̂ だけで決まることは下の TestExecute が確かめる。"""
        typed = coerce_params(plugin.params_schema(),
                              {"holdings": "1001", "preset": "バランス型", "mu_source": "macro_dlm"})
        assert set(typed) == {"holdings"}

    def test_retired_names_are_gone_from_the_module(self):
        for name in ("PRESETS", "SELL_METRICS", "sell_score", "_apply_timing", "_base_action"):
            assert not hasattr(sr, name), f"{name} が sell_ranking に残っている"

    def test_screen_offers_no_alternative(self):
        """画面にプリセットのボタン・ウェイト・閾値・μ の出所の選択が残っていない。"""
        html = (ROOT / "templates" / "analysis.html").read_text(encoding="utf-8")
        tab = re.search(r'<div id="tab-sell_ranking".*?<!-- /tab-sell_ranking -->', html, re.S)
        assert tab, "売り候補タブの終端コメントが無い"
        body = tab.group(0)
        for gone in ("applySellPreset", "sell-weight-grid", 'id="sell-th"', 'id="reduce-th"',
                     "sell-timing-adjust", "sell-mu-source"):
            assert gone not in body, f"{gone} が売り候補タブに残っている"
        js = (ROOT / "static" / "js" / "analysis.js").read_text(encoding="utf-8")
        for gone in ("SELL_PRESETS", "SELL_WEIGHT_LABELS", "applySellPreset"):
            assert gone not in js, f"{gone} が analysis.js に残っている"


# ── 転送列の契約（Issue #482）───────────────────────────────────────────────

class TestSellSelectCols:
    def test_all_columns_exist_on_the_view(self):
        view_cols = set(FinancialMetric.__table__.columns.keys())
        assert not [c for c in SELL_SELECT_COLS if c not in view_cols]

    def test_only_display_columns(self):
        assert set(SELL_SELECT_COLS) == {"edinet_code", "sec_code", "company_name", "industry",
                                         "year", "stock_price", "is_active", "delisted_date"}

    def test_weekly_bar_carries_only_what_compute_trend_reads(self):
        assert _WeeklyBar._fields == ("week_start", "close_last")
        out = _compute_trend([_WeeklyBar("2026-01-05", 100.0), _WeeklyBar("2026-01-12", 90.0)])
        assert out["last_close"] == 90.0


# ── 純粋: parse_holdings ─────────────────────────────────────────────────────

class TestParseHoldings:
    def test_code_only(self):
        parsed, invalid = parse_holdings("7203\n9984")
        assert [p["sec_code"] for p in parsed] == ["7203", "9984"]
        assert all(p["avg_cost"] is None and p["buy_date"] is None for p in parsed)
        assert invalid == []

    def test_cost_and_date(self):
        parsed, invalid = parse_holdings("7203, @1500, 2024-03-10")
        assert parsed[0] == {"sec_code": "7203", "avg_cost": 1500.0, "buy_date": "2024-03-10", "accounts": None}
        assert invalid == []

    def test_cost_without_at_and_whitespace_sep(self):
        parsed, _ = parse_holdings("6758 12000")
        assert parsed[0]["sec_code"] == "6758"
        assert parsed[0]["avg_cost"] == 12000.0

    def test_invalid_line_collected(self):
        parsed, invalid = parse_holdings("7203\nAAPL\nへんな行")
        assert [p["sec_code"] for p in parsed] == ["7203"]
        assert invalid == ["AAPL", "へんな行"]

    def test_duplicate_skipped(self):
        parsed, _ = parse_holdings("7203, @1000\n7203, @2000")
        assert len(parsed) == 1
        assert parsed[0]["avg_cost"] == 1000.0   # 先勝ち

    def test_blank_and_comment_ignored(self):
        parsed, invalid = parse_holdings("\n# メモ\n7203\n")
        assert [p["sec_code"] for p in parsed] == ["7203"]
        assert invalid == []

    def test_alphanumeric_code_is_parsed(self):
        """2024 年以降の英字入りのコードを売買の記録と同じ規則で読む（#1306・コードは作り物）。"""
        parsed, invalid = parse_holdings("9Z9Z, @1500, 2026-01-05\n9z8y")
        assert [p["sec_code"] for p in parsed] == ["9Z9Z", "9Z8Y"]   # 小文字は大文字へ
        assert parsed[0]["avg_cost"] == 1500.0 and parsed[0]["buy_date"] == "2026-01-05"
        assert invalid == []

    def test_same_rule_as_the_ledger(self):
        """判定の規則を書き写さず、記録の `normalize_sec_code` と同じ答えになる（3 桁は 0 を補う）。"""
        import portfolio_ledger as pl
        for raw in ("7203", "9z9z", "123"):
            parsed, invalid = parse_holdings(raw)
            assert invalid == [] and parsed[0]["sec_code"] == pl.normalize_sec_code(raw)
        for raw in ("AAPL", "12345", "Z123"):
            assert parse_holdings(raw) == ([], [raw])

    def test_duplicate_detected_after_normalizing(self):
        parsed, _ = parse_holdings("9z9z, @1000\n9Z9Z, @2000")
        assert len(parsed) == 1 and parsed[0]["avg_cost"] == 1000.0   # 先勝ち


# ── 純粋: _compute_trend（参考表示）─────────────────────────────────────────

class TestComputeTrend:
    def _series(self, prices):
        return [_wk(f"2023-{(i // 4) + 1:02d}-{(i % 4) * 7 + 1:02d}", p)
                for i, p in enumerate(prices)]

    def test_uptrend(self):
        res = _compute_trend(self._series([1000 + i * 25 for i in range(14)]))
        assert res["trend"] == "上昇" and res["ret_13w"] > 10

    def test_downtrend(self):
        res = _compute_trend(self._series([1000 - i * 25 for i in range(14)]))
        assert res["trend"] == "下落" and res["ret_13w"] < -10

    def test_flat(self):
        assert _compute_trend(self._series([1000 + (i % 2) for i in range(14)]))["trend"] == "横ばい"

    def test_insufficient_weeks(self):
        res = _compute_trend(self._series([1000, 1100, 1200]))
        assert res["trend"] == "不明" and res["ret_13w"] is None and res["last_close"] == 1200


# ── 純粋: 下位 1/5 の切り方 ──────────────────────────────────────────────────

class TestBottomFifth:
    def test_same_cut_as_the_measurement(self):
        """`in_layer_short_side` の下位（昇順の先頭 m // n_quantiles 社）と同じ。"""
        assert SELL_QUANTILES == 5
        assert [n_to_sell(m) for m in (0, 1, 4, 5, 9, 10, 14, 15, 23)] == [0, 0, 0, 1, 1, 2, 2, 3, 4]

    def test_lowest_mu_is_sold(self):
        mus = {f"C{i}": 0.01 * i for i in range(10)}
        order, actions, _ = assign_actions(mus)
        assert order == [f"C{i}" for i in range(10)]
        assert [k for k in order if actions[k] == "SELL"] == ["C0", "C1"]
        assert all(actions[f"C{i}"] == "HOLD" for i in range(2, 10))

    def test_missing_mu_goes_last_and_does_not_count(self):
        mus = {"A": None, **{f"C{i}": -0.01 * i for i in range(5)}, "B": None}
        order, actions, _ = assign_actions(mus)
        assert order[-2:] == ["A", "B"]
        assert actions["A"] == actions["B"] == "データ不足"
        # μ̂ がそろった 5 社のうち 1 社（最も低い C4）
        assert [k for k in order if actions[k] == "SELL"] == ["C4"]

    def test_ties_break_by_key(self):
        order, _, _ = assign_actions({"B": 0.0, "A": 0.0, "C": -0.1})
        assert order == ["C", "A", "B"]

    def test_fewer_than_five_sells_nothing(self):
        _, actions, _ = assign_actions({"A": -0.5, "B": 0.1, "C": 0.2})
        assert set(actions.values()) == {"HOLD"}


# ── execute(): in-memory SQLite ──────────────────────────────────────────────

class TestExecute:
    def test_ranks_by_mu_and_sells_bottom_fifth(self, db, make_metric):
        db.add_all(_universe(make_metric, 10, roe=10.0))
        db.commit()
        # 財務（roe）が全社同じでも、並びは μ̂ だけで決まる
        _seed_m6(db, {f"E{i:04d}": 0.02 * i - 0.1 for i in range(1, 11)})
        res = _run({"holdings": "\n".join(str(1000 + i) for i in range(10, 0, -1))}, db)
        assert res["count"] == 10 and res["mu_available"] is True
        assert [r["sec_code"] for r in res["results"]] == [str(1000 + i) for i in range(1, 11)]
        assert [r["action"] for r in res["results"]] == ["SELL"] * 2 + ["HOLD"] * 8
        assert (res["n_sell"], res["n_hold"], res["n_no_data"]) == (2, 8, 0)
        assert res["results"][0]["mu"] == pytest.approx(-0.08)
        assert res["results"][0]["rank"] == 1 and res["mu_source"] == "macro_enet"

    def test_holding_without_mu_is_no_data(self, db, make_metric):
        db.add_all(_universe(make_metric, 6))
        db.commit()
        _seed_m6(db, {f"E{i:04d}": 0.01 * i for i in range(1, 6)})   # E0006 は μ̂ なし
        res = _run({"holdings": "1006\n1001\n1002\n1003\n1004\n1005"}, db)
        assert res["results"][-1]["sec_code"] == "1006"
        assert res["results"][-1]["action"] == "データ不足"
        assert res["results"][0]["sec_code"] == "1001" and res["results"][0]["action"] == "SELL"
        assert res["n_no_data"] == 1

    def test_without_mu_everything_is_no_data(self, db, make_metric):
        db.add_all(_universe(make_metric, 3))
        db.commit()
        res = _run({"holdings": "1001\n1002"}, db)
        assert res["mu_available"] is False
        assert {r["action"] for r in res["results"]} == {"データ不足"}

    def test_trend_does_not_change_the_action(self, db, make_metric, make_weekly):
        """下落トレンドでも札は μ̂ だけで決まる（トレンド補正は外した）。"""
        db.add_all(_universe(make_metric, 5))
        today = date.today()
        for i in range(14):
            db.add(make_weekly(edinet_code="E0005",
                               week_start=iso_week_start((today - timedelta(weeks=13 - i)).isoformat()),
                               close_last=1000 - i * 30))
        db.commit()
        _seed_m6(db, {f"E{i:04d}": 0.01 * i for i in range(1, 6)})
        by = {r["sec_code"]: r for r in _run({"holdings": "1001\n1002\n1003\n1004\n1005"}, db)["results"]}
        assert by["1005"]["trend"] == "下落"
        assert by["1005"]["action"] == "HOLD"     # μ̂ が最も高い
        assert by["1001"]["action"] == "SELL"

    def test_not_found_and_invalid(self, db, make_metric):
        db.add_all(_universe(make_metric, 3))
        db.commit()
        res = _run({"holdings": "1001\n9999\nNOPE"}, db)
        assert res["not_found"] == ["9999"]
        assert res["invalid"] == ["NOPE"]
        assert res["count"] == 1

    def test_alphanumeric_holding_is_found(self, db, make_metric):
        """英字入りのコードの保有も判定に入る（`invalid` にも `not_found` にも回らない・#1306）。"""
        db.add_all([make_metric(edinet_code="E9Z9Z", sec_code="9Z9Z", company_name="作り物", year=2023),
                    *_universe(make_metric, 3)])
        db.commit()
        res = _run({"holdings": "9z9z, @1000\n1001"}, db)
        assert res["invalid"] == [] and res["not_found"] == []
        assert {r["sec_code"] for r in res["results"]} == {"9Z9Z", "1001"}

    def test_pnl_from_avg_cost(self, db, make_metric):
        db.add(make_metric(edinet_code="E0001", sec_code="1001", stock_price=1200.0))
        db.commit()
        row = _run({"holdings": "1001, @1000"}, db)["results"][0]
        # 週次が無いので stock_price(1200) にフォールバック → +20%
        assert row["pnl_pct"] == 20.0

    def test_empty_holdings_returns_empty(self, db, make_metric):
        res = _run({"holdings": ""}, db)
        assert res["count"] == 0 and res["results"] == []

    def test_delisted_holding_surfaces_flag_but_not_excluded(self, db, make_metric):
        db.add_all([make_metric(edinet_code="E9001", sec_code="9001",
                                is_active=False, delisted_date=date(2024, 6, 1)),
                    *_universe(make_metric, 4)])
        db.commit()
        res = _run({"holdings": "9001"}, db)
        assert res["not_found"] == []
        row = res["results"][0]
        assert row["is_active"] is False and row["delisted_date"] == "2024-06-01"


# ── 週次ロードの窓とチャンク（Issue #482）───────────────────────────────────

class TestWeeklyLoadWindow:
    def test_bars_older_than_lookback_are_not_loaded(self, db, make_metric, make_weekly):
        db.add_all(_universe(make_metric, 5))
        old = date.today() - timedelta(days=_TREND_LOOKBACK_DAYS + 30)
        for i in range(14):
            db.add(make_weekly(edinet_code="E0003",
                               week_start=iso_week_start((old - timedelta(weeks=13 - i)).isoformat()),
                               close_last=1000 - i * 30))
        db.commit()
        row = _run({"holdings": "1003"}, db)["results"][0]
        assert row["trend"] == "不明" and row["ret_13w"] is None

    def test_all_holdings_are_loaded_across_chunk_boundary(self, db, make_metric, make_weekly, monkeypatch):
        monkeypatch.setattr(sr, "_TREND_CODE_BATCH", 2)
        db.add_all(_universe(make_metric, 5))
        today = date.today()
        for i in range(1, 6):
            for w in range(14):
                db.add(make_weekly(edinet_code=f"E{i:04d}",
                                   week_start=iso_week_start((today - timedelta(weeks=13 - w)).isoformat()),
                                   close_last=1000 - w * 30))
        db.commit()
        res = _run({"holdings": "1001\n1002\n1003\n1004\n1005"}, db)
        assert res["count"] == 5
        assert all(r["trend"] == "下落" for r in res["results"])
        assert all(r["last_close"] == 610.0 for r in res["results"])


# ── 依存ゲート（M-6 の μ̂）────────────────────────────────────────────────────

class TestDependencyGate:
    def test_blocks_without_m6(self, db, make_metric):
        db.add_all(_universe(make_metric, 3))
        db.commit()
        with pytest.raises(DependencyError):
            asyncio.run(execute_plugin(plugin, {"holdings": "1001"}, db))

    def test_runs_with_m6(self, db, make_metric):
        db.add_all(_universe(make_metric, 3))
        db.commit()
        _seed_m6(db, {"E0001": 0.01})
        res = asyncio.run(execute_plugin(plugin, {"holdings": "1001"}, db))
        assert res["count"] == 1 and res["results"][0]["mu"] == pytest.approx(0.01)


# ── 読む量: 使わない表を読まない（#1563）─────────────────────────────────────

class TestReadsOnlyWhatItUses:
    def test_does_not_read_the_macro_tables(self, db, make_metric):
        """M-6 から使うのは μ̂ だけ。R_macro と M-1 のための表は読まない（直す前は読み取りの 4 分の 3 を占めた）。

        macro_beta の推定結果を入れておく。空だと、読む形のコードでも途中で引き返し、違いが出ない。
        """
        from sqlalchemy import event
        from database import upsert_macro_beta
        from db_egress import extract_table
        db.add_all(_universe(make_metric, 6))
        upsert_macro_beta(
            db, {"run_id": "r1", "snapshot_date": "2026-07-29", "selected_factors": ["macro_usdjpy_yoy"],
                 "factor_cov": [[0.01]], "hyperparams": {}},
            [{"run_id": "r1", "edinet_code": "E0001", "factor_name": "macro_usdjpy_yoy",
              "loading_mean": 1.0, "loading_se": 0.1}])
        db.commit()
        _seed_m6(db, {f"E{i:04d}": 0.01 * i for i in range(1, 7)})
        tables = []

        def seen(conn, cursor, statement, *_):
            tables.append(extract_table(statement))
        event.listen(db.bind, "before_cursor_execute", seen)
        try:
            res = asyncio.run(execute_plugin(plugin, {"holdings": "1001\n1002"}, db))
        finally:
            event.remove(db.bind, "before_cursor_execute", seen)
        assert [r["mu"] for r in res["results"]] == [pytest.approx(0.01), pytest.approx(0.02)]
        assert "macro_enet_scores" in tables   # SQL を集められている（空振りしていない）
        assert sorted({"macro_beta_meta", "macro_beta_loadings", "macro_data"} & set(tables)) == []


# ── 並びのキーの出どころ: 既定は S2（ADR-0076・#1201）。使えない回は M-6 の μ̂ へ倒す（#1202）──────────

def _seed_s2(db, q20s, snapshot_date="2026-07-29"):
    from database import replace_sell_quantile_scores
    replace_sell_quantile_scores(db, [{"edinet_code": ec, "q20": v} for ec, v in q20s.items()], snapshot_date)


class TestSellKeySource:
    def test_default_is_s2_and_not_a_parameter(self):
        """既定は S2（#1158 の判定 adopt・ADR-0076）。出どころの選択は画面のパラメータにしない（ADR-0071 決定 4）。"""
        assert sr.SELL_KEY_SOURCE == sr.SELL_KEY_S2 == "sell_quantile"
        assert MU_SOURCE == "macro_enet"          # 参考表示と、S2 が使えない回の倒れる先
        assert plugin.depends_on == [MU_SOURCE]   # S2 は M-6 の実行が同じ夜に作る
        assert set(plugin.params_schema()) == {"holdings"}

    def test_choose_default_keeps_mu(self):
        mus = {"a": 0.1, "b": None}
        assert sr.choose_sell_keys(MU_SOURCE, mus, {"a": "E1", "b": "E2"}, {}, None) == (mus, MU_SOURCE, None)

    def test_choose_s2_uses_q20_and_leaves_missing_as_no_data(self):
        keys, src, why = sr.choose_sell_keys(
            sr.SELL_KEY_S2, {"a": 0.1, "b": 0.2, "c": 0.3}, {"a": "E1", "b": "E2", "c": None},
            {"q20": {"E1": -0.3, "E2": -0.1}, "snapshot_date": "2026-11-12"}, "2026-11-12")
        assert (keys, src, why) == ({"a": -0.3, "b": -0.1, "c": None}, sr.SELL_KEY_S2, None)

    def test_choose_s2_falls_back_when_empty(self):
        mus = {"a": 0.1}
        keys, src, why = sr.choose_sell_keys(sr.SELL_KEY_S2, mus, {"a": "E1"},
                                             {"q20": {}, "snapshot_date": None}, "2026-11-12")
        assert keys is mus and src == MU_SOURCE and "保存されていない" in why

    def test_choose_s2_falls_back_when_the_dates_differ(self):
        """S2 だけ古い（学習に失敗して前回のまま）なら M-6 へ倒す。M-6 の日付が無いときも倒す。"""
        s2 = {"q20": {"E1": -0.3}, "snapshot_date": "2026-11-11"}
        for m6_date in ("2026-11-12", None):
            keys, src, why = sr.choose_sell_keys(sr.SELL_KEY_S2, {"a": 0.1}, {"a": "E1"}, s2, m6_date)
            assert src == MU_SOURCE and "2026-11-11" in why

    def test_choose_unknown_source_is_rejected(self):
        with pytest.raises(ValueError):
            sr.choose_sell_keys("macro_dlm", {}, {}, {}, None)

    def test_execute_m6_source_does_not_read_s2(self, db, make_metric, monkeypatch):
        """定数を M-6 へ戻した形（ADR-0071）は S2 の表を読まない＝戻す道が 1 行で済む。"""
        monkeypatch.setattr(sr, "SELL_KEY_SOURCE", MU_SOURCE)
        db.add_all(_universe(make_metric, 5))
        db.commit()
        _seed_m6(db, {f"E{i:04d}": 0.01 * i for i in range(1, 6)})
        _seed_s2(db, {f"E{i:04d}": -0.01 * i for i in range(1, 6)})   # 逆の並び
        res = _run({"holdings": "1001\n1002\n1003\n1004\n1005"}, db)
        assert res["results"][0]["sec_code"] == "1001"                # μ̂ の最小
        assert (res["sell_key_source"], res["sell_key_fallback"]) == (MU_SOURCE, None)
        assert "q20" not in res["results"][0]

    def test_execute_default_ranks_by_q20_and_keeps_mu_for_display(self, db, make_metric):
        """既定（定数を差し替えない）で S2 の q20 の低い順に並ぶ。μ̂ とは逆の並びを入れて区別する。"""
        db.add_all(_universe(make_metric, 5))
        db.commit()
        _seed_m6(db, {f"E{i:04d}": 0.01 * i for i in range(1, 6)})
        _seed_s2(db, {f"E{i:04d}": -0.01 * i for i in range(1, 6)})
        res = _run({"holdings": "1001\n1002\n1003\n1004\n1005"}, db)
        assert [r["sec_code"] for r in res["results"]] == ["1005", "1004", "1003", "1002", "1001"]
        assert res["results"][0]["action"] == "SELL" and res["n_sell"] == 1
        assert res["results"][0]["q20"] == pytest.approx(-0.05)
        assert res["results"][0]["mu"] == pytest.approx(0.05)         # 表示する μ̂ は M-6 のまま
        assert (res["sell_key_source"], res["sell_key_fallback"]) == (sr.SELL_KEY_S2, None)

    def test_execute_default_marks_holdings_without_q20_as_no_data(self, db, make_metric):
        """S2 だけ欠けた保有は「データ不足」（μ̂ があっても混ぜない・下側の分位と平均は尺度が違う）。"""
        db.add_all(_universe(make_metric, 6))
        db.commit()
        _seed_m6(db, {f"E{i:04d}": 0.01 * i for i in range(1, 7)})
        _seed_s2(db, {f"E{i:04d}": -0.01 * i for i in range(1, 6)})   # E0006 は S2 に無い
        res = _run({"holdings": "1001\n1002\n1003\n1004\n1005\n1006"}, db)
        last = res["results"][-1]
        assert (last["sec_code"], last["action"], last["q20"]) == ("1006", "データ不足", None)
        assert last["mu"] == pytest.approx(0.06)
        assert (res["n_sell"], res["n_hold"], res["n_no_data"]) == (1, 4, 1)

    def test_execute_falls_back_to_m6_when_s2_is_empty(self, db, make_metric):
        """S2 の表が空（Render の断面・全社同値の回）でも並びは空にならず、理由が応答に出る。"""
        db.add_all(_universe(make_metric, 5))
        db.commit()
        _seed_m6(db, {f"E{i:04d}": 0.01 * i for i in range(1, 6)})
        res = _run({"holdings": "1001\n1002\n1003\n1004\n1005"}, db)
        assert res["results"][0]["sec_code"] == "1001" and res["n_sell"] == 1
        assert res["sell_key_source"] == MU_SOURCE and "保存されていない" in res["sell_key_fallback"]
        assert "q20" not in res["results"][0]

    def test_execute_falls_back_when_s2_is_older_than_m6(self, db, make_metric):
        db.add_all(_universe(make_metric, 5))
        db.commit()
        _seed_m6(db, {f"E{i:04d}": 0.01 * i for i in range(1, 6)})   # 2026-07-29
        _seed_s2(db, {f"E{i:04d}": -0.01 * i for i in range(1, 6)}, snapshot_date="2026-07-22")
        res = _run({"holdings": "1001\n1002\n1003\n1004\n1005"}, db)
        assert res["results"][0]["sec_code"] == "1001"
        assert res["sell_key_source"] == MU_SOURCE and "2026-07-22" in res["sell_key_fallback"]


# ── 今も買い候補の社には「売却」を付けない（ADR-0088・#1419）────────────────────────────────────

def _seed_m2(db, mus):
    from database import replace_macro_gbdt_scores
    replace_macro_gbdt_scores(db, [{"edinet_code": ec, "mu": v} for ec, v in mus.items()], "2026-07-24")


class TestBuyCandidatesAreNotSold:
    def _two_models(self, db, make_metric, n=40):
        """M-6 の上位は番号の小さい社、M-2 の上位は番号の大きい社、S2 は番号の大きい社ほど低い（＝M-2 だけの候補が下位）。"""
        db.add_all(_universe(make_metric, n))
        db.commit()
        _seed_m6(db, {f"E{i:04d}": 1.0 - 0.01 * i for i in range(1, n + 1)}, fillers=0)
        _seed_m2(db, {f"E{i:04d}": 0.01 * i for i in range(1, n + 1)})
        _seed_s2(db, {f"E{i:04d}": -0.01 * i for i in range(1, n + 1)})

    @staticmethod
    def _codes(nums):
        return "\n".join(str(1000 + i) for i in nums)

    def test_holding_exactly_the_buy_candidates_sells_none(self, db, make_metric, monkeypatch):
        """買い候補をそのまま保有にしたとき、売却の札が元のモデルの上位の社に付かない（#1419 の検証欄）。"""
        self._two_models(db, make_metric)
        holdings = {"holdings": self._codes([*range(1, 11), *range(31, 41)])}
        res = _run(holdings, db)
        assert res["count"] == 20 and res["n_sell"] == 0 and res["n_hold"] == 20
        assert res["n_kept_buy"] == 4 and res["buy_sources_missing"] == []
        assert [(r["sec_code"], r["action"], r["kept_by"]) for r in res["results"][:4]] == [
            (str(c), "HOLD", ["M-2"]) for c in (1040, 1039, 1038, 1037)]
        assert all(r["kept_by"] == [] for r in res["results"][4:])     # 印は下位 1/5 から外した社だけ
        # 外す決まりが無ければ 4 社とも売却になる＝この検体が食い違いを含んでいる
        monkeypatch.setattr(sr, "KEEP_TOP", 0)
        assert [r["action"] for r in _run(holdings, db)["results"]][:5] == ["SELL"] * 4 + ["HOLD"]

    def test_the_freed_place_is_not_refilled(self, db, make_metric):
        """下位 1/5（4 社）のうち 2 社が買い候補なら、売却は残りの 2 社だけ（次に低い社で埋めない）。"""
        self._two_models(db, make_metric)
        res = _run({"holdings": self._codes([40, 39, 30, 29, *range(13, 29)])}, db)
        assert [r["action"] for r in res["results"][:5]] == ["HOLD", "HOLD", "SELL", "SELL", "HOLD"]
        assert (res["n_sell"], res["n_kept_buy"]) == (2, 2)

    def test_a_stock_in_both_lists_names_both_models(self, db, make_metric):
        db.add_all(_universe(make_metric, 5))
        db.commit()
        _seed_m6(db, {f"E{i:04d}": 0.01 * i for i in range(1, 6)}, fillers=0)
        _seed_m2(db, {f"E{i:04d}": 0.01 * i for i in range(1, 6)})
        res = _run({"holdings": self._codes(range(1, 6))}, db)
        assert res["results"][0]["kept_by"] == ["M-6", "M-2"] and res["n_sell"] == 0

    def test_without_m2_only_m6_is_used_and_it_says_so(self, db, make_metric):
        self._two_models(db, make_metric)
        from database import MacroGbdtScore
        db.query(MacroGbdtScore).delete()
        db.commit()
        res = _run({"holdings": self._codes([*range(1, 11), *range(31, 41)])}, db)
        assert res["buy_sources_missing"] == ["M-2"]
        assert [r["action"] for r in res["results"][:5]] == ["SELL"] * 4 + ["HOLD"]

    def test_the_tops_are_the_list_the_screen_shows(self, db, make_metric, make_company):
        """もう買えない社は買い候補に数えない（画面の一覧と同じ・11 番目の社が繰り上がる）。"""
        self._two_models(db, make_metric)
        db.add(make_company(edinet_code="E0040", sec_code="1040", name="廃止の社", is_active=False))
        db.commit()
        tops, missing = sr.buy_candidates(db)
        assert missing == [] and "E0040" not in tops
        assert {ec for ec, by in tops.items() if "M-2" in by} == {f"E{i:04d}" for i in range(30, 40)}
        assert {ec for ec, by in tops.items() if "M-6" in by} == {f"E{i:04d}" for i in range(1, 11)}

    def test_one_judgment_scans_prices_once(self, db, make_metric, make_company, monkeypatch):
        """判定1回の中で、売買の成立を全社ぶん調べるのは1回だけ（直す前は5回・#1552）。"""
        import database
        self._two_models(db, make_metric)
        db.add(make_company(edinet_code="E0040", sec_code="1040", name="廃止の社", is_active=False))
        db.commit()
        real, scans = database.price_liquidity, []

        def counted(session, edinet_codes=None):
            scans.append(1)
            return real(session, edinet_codes)
        monkeypatch.setattr(database, "price_liquidity", counted)
        assert _run({"holdings": self._codes(range(1, 11))}, db)["count"] == 10
        assert len(scans) == 1

    def test_no_data_stays_no_data(self):
        order, actions, spared = assign_actions({"A": None, **{f"C{i}": 0.01 * i for i in range(5)}}, {"A", "C0"})
        assert order[-1] == "A" and actions["A"] == "データ不足"
        assert spared == ["C0"] and "SELL" not in actions.values()

    @pytest.mark.parametrize("seed", range(5))
    def test_same_stocks_as_the_measured_rule(self, seed):
        """計測した規則 U10（`oof_portfolio_replay.sell_picks`）と、売る社が同じになる。"""
        import random
        from scripts import oof_portfolio_replay as R
        rng = random.Random(seed)
        ecs = [f"E{i:04d}" for i in range(60)]
        sell = {("2026-01", ec): rng.gauss(0, 1) for ec in ecs}
        legs = {leg: {("2026-01", ec): rng.gauss(0, 1) for ec in ecs} for leg in sr.BUY_SOURCES}
        tops = {leg: R.top_names("2026-01", buy, set(ecs), sr.KEEP_TOP) for leg, buy in legs.items()}
        held = sorted(set(rng.sample(ecs, 12)) | set().union(*(set(sorted(t)[:4]) for t in tops.values())))
        want = R.sell_picks("2026-01", {"all": held}, sell, 0, R.SELL_SCOPE_UNION, tops)["all"]
        _, actions, _ = assign_actions({ec: sell[("2026-01", ec)] for ec in held}, set().union(*tops.values()))
        assert {ec for ec, a in actions.items() if a == "SELL"} == want

    def test_same_models_and_count_as_the_morning_screen(self):
        """社数とモデルは、朝の買い候補・本番の札・計測した規則と同じ（書き写した値の照合）。"""
        from routers.analysis import PRODUCTION_MODELS
        from scripts.sell_rule_gate import RULES
        from virtual_portfolio import LEG_LABELS
        js = (ROOT / "static" / "js" / "morning.js").read_text(encoding="utf-8")
        block = re.search(r"const CAND_MODELS = \[(.*?)\];", js, re.S).group(1)
        assert list(sr.BUY_SOURCES) == re.findall(r"name:\s*'([a-z_]+)'", block)
        assert set(sr.BUY_SOURCES) == set(PRODUCTION_MODELS) and sr.BUY_SOURCES == LEG_LABELS
        assert sr.KEEP_TOP == int(re.search(r"const CAND_TOP_K = (\d+);", js).group(1)) == RULES["U10"][1]

    def test_the_screens_show_the_mark_and_the_reason(self):
        for name in ("morning.js", "analysis.js"):
            js = (ROOT / "static" / "js" / name).read_text(encoding="utf-8")
            for key in ("kept_by", "n_kept_buy", "buy_sources_missing"):
                assert key in js, (name, key)


# ── SBI の保有証券一覧 CSV を入力欄へ貼る・方針後の列 ─────────────────────────
# 形は tests/test_holdings_report.py の検体（実際の書き出しから写した形）にそろえた。値はすべて作り物。
# 1001 は特定 100 株と成長投資枠 300 株、1004 は旧NISA だけ、投信 1 本は並べられないので外す。

_SBI = """
保有証券一覧

株式（特定預り）合計

評価額合計,評価損益合計
300000,+0

株式（特定預り）

銘柄コード,銘柄名称,保有株数,売却注文中,取得単価,現在値,取得金額,評価額,評価損益
"1001","架空一",100,,1000,1100,100000,110000,+10000
"1002","架空二",200,,500,450,100000,90000,-10000
"1005","架空五",100,,1000,1000,100000,100000,+0

株式（NISA預り（成長投資枠））合計

評価額合計,評価損益合計
540000,+70000

株式（NISA預り（成長投資枠））

銘柄コード,銘柄名称,保有株数,売却注文中,取得単価,現在値,取得金額,評価額,評価損益
"1001","架空一",300,,900,1100,270000,330000,+60000
"1003","架空三",100,,2000,2100,200000,210000,+10000

株式（旧NISA預り）合計

評価額合計,評価損益合計
100000,+0

株式（旧NISA預り）

銘柄コード,銘柄名称,保有株数,売却注文中,取得単価,現在値,取得金額,評価額,評価損益
"1004","架空四",100,,1000,1000,100000,100000,+0

投資信託（金額/NISA預り（成長投資枠））合計

評価額合計,評価損益合計
1100,+100

投資信託（金額/NISA預り（成長投資枠））

ファンド名,保有口数,売却注文中,取得単価,基準価額,取得金額,評価額,評価損益,分配金受取方法
"架空ファンド",1000口,,10000,11000,1000,1100,+100,再投資

"""
# 実際の書き出しは株式の明細の行末に空白が 1 つ付く
SBI_SAMPLE = "\n".join(line + " " if re.match(r'^"[0-9][0-9A-Z]{3}",', line) else line
                       for line in _SBI.split("\n"))

_YUTAI_HEAD = "code,name,has_yutai,min_shares,record_months,content,est_value_yen,source_url,checked_on,confirmed\n"


@pytest.fixture(autouse=True)
def _no_real_yutai(tmp_path, monkeypatch):
    """手元の .portfolio/yutai.csv（実際の保有に関わる）を読まない。既定は「一覧が無い」。"""
    monkeypatch.setattr(sr, "YUTAI_PATH", tmp_path / "no_such_yutai.csv")


def _write_yutai(tmp_path, monkeypatch, rows: str):
    p = tmp_path / "yutai.csv"
    p.write_text("﻿" + _YUTAI_HEAD + rows, encoding="utf-8")
    monkeypatch.setattr(sr, "YUTAI_PATH", p)


class TestSbiInput:
    def test_detects_the_format(self):
        from sbi_holdings import looks_like_sbi_holdings
        assert looks_like_sbi_holdings(SBI_SAMPLE)
        assert looks_like_sbi_holdings("﻿株式（特定預り）合計\n")
        assert not looks_like_sbi_holdings("7203, @1500\n9984")
        assert not looks_like_sbi_holdings("")

    def test_groups_accounts_by_code_and_drops_funds(self):
        inp = sr.read_holdings_input(SBI_SAMPLE)
        assert inp["input_format"] == sr.INPUT_SBI and inp["invalid"] == []
        assert inp["skipped_funds"] == ["架空ファンド"]
        by = {h["sec_code"]: h for h in inp["holdings"]}
        assert set(by) == {"1001", "1002", "1003", "1004", "1005"}
        assert [(a["account"], a["quantity"]) for a in by["1001"]["accounts"]] == [
            ("taxable", 100.0), ("nisa_growth", 300.0)]
        # 取得単価は 取得金額の合計 ÷ 株数の合計 = (100000 + 270000) / 400
        assert by["1001"]["avg_cost"] == pytest.approx(925.0)
        assert [a["account"] for a in by["1004"]["accounts"]] == ["old_nisa"]

    def test_mismatched_total_is_rejected_not_read_as_lines(self):
        broken = SBI_SAMPLE.replace("300000,+0", "300001,+0", 1)
        with pytest.raises(ValueError, match="保有証券一覧の CSV を読めませんでした"):
            sr.read_holdings_input(broken)

    def test_lines_format_still_works(self):
        inp = sr.read_holdings_input("7203, @1500\n9984")
        assert inp["input_format"] == sr.INPUT_LINES
        assert [h["sec_code"] for h in inp["holdings"]] == ["7203", "9984"]
        assert all(h["accounts"] is None for h in inp["holdings"])

    def test_text_and_bytes_parsers_agree(self):
        from sbi_holdings import parse_holdings_csv, parse_holdings_csv_text
        assert parse_holdings_csv(SBI_SAMPLE.encode("cp932")) == parse_holdings_csv_text(SBI_SAMPLE)


def _acc(**qty):
    return [{"account": a, "account_name": a, "quantity": q} for a, q in qty.items()]


class TestPolicyAction:
    def test_not_sell_keeps_the_action(self):
        assert sr.policy_action("HOLD", _acc(taxable=100), "なし") == ("保有継続", sr.POLICY_NONE, None)
        assert sr.policy_action("データ不足", None, "不明")[1] == sr.POLICY_NONE

    def test_unknown_accounts(self):
        assert sr.policy_action("SELL", None, "なし") == ("売却（口座不明）", sr.POLICY_SELL, None)

    def test_taxable_without_yutai_is_a_candidate(self):
        assert sr.policy_action("SELL", _acc(taxable=200), "なし") == (
            "売却候補（特定 200 株）", sr.POLICY_SELL, 200)

    def test_taxable_with_unknown_yutai_is_flagged(self):
        label, kind, qty = sr.policy_action("SELL", _acc(taxable=100), "不明")
        assert kind == sr.POLICY_SELL and "優待未確認" in label and qty == 100

    def test_taxable_with_yutai_is_kept(self):
        assert sr.policy_action("SELL", _acc(taxable=100), "あり") == ("保有（優待）", sr.POLICY_KEEP, 0.0)

    def test_nisa_only_is_kept_regardless_of_period(self):
        for acc in (_acc(nisa_growth=100), _acc(old_nisa=100), _acc(nisa_tsumitate=3.5)):
            assert sr.policy_action("SELL", acc, "なし") == ("保有（NISA）", sr.POLICY_KEEP, 0.0)

    def test_mixed_sells_only_the_taxable_part(self):
        label, kind, qty = sr.policy_action("SELL", _acc(taxable=100, nisa_growth=300), "なし")
        assert (label, kind, qty) == ("売却候補（特定 100 株）", sr.POLICY_SELL, 100)


class TestLoadYutai:
    def test_missing_file_means_unknown(self):
        got, source = sr.load_yutai()
        assert got == {} and "不明" in source

    def test_reads_status(self, tmp_path, monkeypatch):
        _write_yutai(tmp_path, monkeypatch, "1001,架空一,あり,,,,,,,\n1002,架空二,なし,,,,,,,\n")
        got, source = sr.load_yutai()
        assert got == {"1001": "あり", "1002": "なし"} and "yutai.csv" in source

    def test_broken_file_means_unknown(self, tmp_path, monkeypatch):
        _write_yutai(tmp_path, monkeypatch, "1001,架空一,たぶん,,,,,,,\n")
        got, source = sr.load_yutai()
        assert got == {} and "形が違う" in source


class TestExecuteWithSbiCsv:
    def test_policy_column_does_not_change_the_ranking(self, db, make_metric, tmp_path, monkeypatch):
        db.add_all(_universe(make_metric, 5))
        db.commit()
        _seed_m6(db, {f"E{i:04d}": 0.01 * i for i in range(1, 6)})   # 1001 が最も低い
        _write_yutai(tmp_path, monkeypatch, "1001,架空一,なし,,,,,,,\n")
        res = _run({"holdings": SBI_SAMPLE}, db)
        assert [r["sec_code"] for r in res["results"]] == ["1001", "1002", "1003", "1004", "1005"]
        assert [r["action"] for r in res["results"]] == ["SELL"] + ["HOLD"] * 4
        top = res["results"][0]
        assert top["policy_action"] == "売却候補（特定 100 株）" and top["sellable_qty"] == 100
        assert top["avg_cost"] == pytest.approx(925.0)
        assert res["n_sell"] == 1 and res["n_policy_sell"] == 1
        assert res["input_format"] == "sbi" and res["skipped_funds"] == ["架空ファンド"]
        assert "yutai.csv" in res["yutai_source"]
        # 優待一覧に無い銘柄は「不明」
        assert {r["sec_code"]: r["yutai"] for r in res["results"]}["1002"] == "不明"

    def test_nisa_only_sell_is_kept_by_policy(self, db, make_metric):
        db.add_all(_universe(make_metric, 5))
        db.commit()
        _seed_m6(db, {"E0004": -0.5, **{f"E{i:04d}": 0.01 * i for i in (1, 2, 3, 5)}})
        res = _run({"holdings": SBI_SAMPLE}, db)
        top = res["results"][0]
        assert top["sec_code"] == "1004" and top["action"] == "SELL"
        assert top["policy_action"] == "保有（NISA）" and top["policy_kind"] == sr.POLICY_KEEP
        assert res["n_sell"] == 1 and res["n_policy_sell"] == 0

    def test_lines_input_marks_accounts_unknown(self, db, make_metric):
        db.add_all(_universe(make_metric, 5))
        db.commit()
        _seed_m6(db, {f"E{i:04d}": 0.01 * i for i in range(1, 6)})
        res = _run({"holdings": "1001\n1002\n1003\n1004\n1005"}, db)
        assert res["input_format"] == "lines" and res["results"][0]["policy_action"] == "売却（口座不明）"


class TestHoldingsStayOutOfTheLog:
    """保有の銘柄名・証券コード・金額を、サーバーのログへ残さない（#1553）。画面には理由を返す。

    朝の画面は開くたびに控えの保有を送る。控えが読めない形だと、開くたびにログへ書くことになる。
    """

    SECRETS = ("架空", "1001", "110000")

    @pytest.fixture
    def post(self, db, caplog):
        _seed_m6(db, {"E0001": 0.1})   # 依存の確認（M-6 が計算済みか）を通す
        api.app.dependency_overrides[api.get_db] = lambda: db
        caplog.set_level(logging.INFO)
        yield lambda name, body: TestClient(api.app).post(f"/api/plugins/{name}/run", json=body)
        api.app.dependency_overrides.clear()

    def _logged(self, caplog) -> str:
        """受け口が残したログ。中身が漏れていないことも、ここで確かめる。"""
        ours = [r for r in caplog.records if r.name == "routers.analysis"]
        assert len(ours) == 1, "失敗したこと自体は残す（黙って消さない）"
        leaked = [s for s in self.SECRETS if s in caplog.text]
        assert not leaked, f"保有の中身がログに残った: {leaked}"
        return caplog.text

    def test_an_unreadable_csv_tells_the_screen_but_not_the_log(self, post, caplog):
        r = post("sell_ranking", {"holdings": SBI_SAMPLE.replace("110000,+10000", "110000,+10001", 1)})
        assert r.status_code == 400
        assert "架空一" in r.json()["detail"] and "110000" in r.json()["detail"], "画面には、どの行が読めないかを返す"
        assert "ValueError" in self._logged(caplog)

    def test_an_unexpected_error_leaves_the_place_but_not_the_text(self, post, caplog, monkeypatch):
        """想定外の例外の文にも、入力の値が入りうる（SQLAlchemy は問い合わせの値を文に含める）。"""
        def boom(text):
            raise RuntimeError(f"読めない行: {text}")

        monkeypatch.setattr(sr, "read_holdings_input", boom)
        r = post("sell_ranking", {"holdings": "1001, @110000"})
        assert r.status_code == 500 and "1001" not in r.text
        logged = self._logged(caplog)
        assert "RuntimeError" in logged and "sell_ranking.py" in logged, "種類と止まった場所は残す（直す手がかり）"

    def test_other_analyses_still_log_why(self, post, caplog):
        r = post("gap_analysis", {})
        assert r.status_code == 400
        assert r.json()["detail"] in caplog.text, "伏せるのは、保有を貼る欄を持つ分析だけ"
