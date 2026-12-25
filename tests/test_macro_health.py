"""macro_health.py と鮮度ゲート CLI の不変条件ガード（Issue #420）。

守るのは2系統:

判定ロジック（macro_health.py）
  1. 期待更新頻度ごとの許容遅延で stale / missing を分類すること
  2. 既定モデルが使う系列（critical）だけが非ゼロ終了の根拠になること。**画面に出すモデルの既定が読む系列は
     1 つも漏らさない**（M-1 と M-3 だけを見ていた間は、本番の M-2・M-6 だけが読む 9 系列が漏れていた）
  3. 除外系列は判定から外すが**レポートには必ず出す**（黙って消さない）。モデルが読んでいるなら「すべて健全」と
     言い切らない
  4. 系列一覧は collector_prices の定義から生成する（テストに列挙を二重管理しない）

ゲート（scripts/check_macro_health.py・起動元は夜間バッチの `macro_health` ステップ・#876）
  5. critical 系列が古ければ exit 2、健全なら 0（`--warn-only` は常に 0）
  6. 収集本体は鮮度で非ゼロ終了しない（収集の失敗と鮮度切れを混ぜない）

夜間バッチがこのゲートを回し、鮮度切れを起票することは `tests/test_run_nightly.py`
（`TestStaleMacroIsReported`）が縛る。
"""
import os
import sys
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import macro_health as mh  # noqa: E402
from database import MacroData  # noqa: E402

AS_OF = date(2026, 8, 4)


@pytest.fixture(autouse=True)
def _api_keys_present(monkeypatch):
    """API キーで開閉するグループ（FRED / e-Stat）を常に「有り」に固定する。

    `expected_series()` はキー未設定のグループを列挙から外す（収集が走らない系列を
    stale と誤検知しないための正しい挙動）。しかしテスト側がそれを素通しにすると、
    **キーを持つ開発機と持たない CI で検証対象の系列集合が変わる**——実際 CI では
    JP_CPI_TOKYO / JP_IIP が消えて 2 件が落ち続けていた（ローカルは緑）。

    判定ロジックの不変条件は環境変数に依存しないはずのものなので、ここで固定して
    どの環境でも同じ系列集合を見る。キー有無そのものの挙動は
    `test_api_key_gated_groups_are_skipped_when_unset` が明示的に両状態を検証する
    （関数内の monkeypatch が後勝ちするため、この fixture と衝突しない）。
    """
    import collector_prices as cp
    monkeypatch.setattr(cp, "FRED_API_KEY", cp.FRED_API_KEY or "dummy")
    monkeypatch.setattr(cp, "ESTAT_API_KEY", cp.ESTAT_API_KEY or "dummy")


def _seed(db, code: str, last: date):
    db.add(MacroData(series_code=code, series_name=code, category="test",
                     trade_date=last.isoformat(), close=1.0))
    db.commit()


def _seed_all_fresh(db, as_of: date = AS_OF):
    """除外系列を除く全ての収集対象を「当日更新済み」で埋める。"""
    for s in mh.expected_series():
        if s["code"] not in mh.EXCLUDED_SERIES:
            _seed(db, s["code"], as_of)


# ── 判定ロジック ──────────────────────────────────────────────────────────

class TestFreshnessCheck:
    def test_all_fresh_is_healthy(self, db):
        _seed_all_fresh(db)
        r = mh.check_macro_freshness(db, as_of=AS_OF)
        assert r["stale"] == []
        assert r["missing"] == []
        assert r["n_critical_bad"] == 0
        assert r["checked"] == len(mh.expected_series()) - len(r["excluded"])

    def test_stale_critical_series_is_flagged(self, db):
        _seed_all_fresh(db)
        # USDJPY は日次（許容 14日）かつ M-1/M-2/M-3 の既定特徴量が参照する critical 系列
        db.query(MacroData).filter(MacroData.series_code == "USDJPY").delete()
        _seed(db, "USDJPY", AS_OF - timedelta(days=30))

        r = mh.check_macro_freshness(db, as_of=AS_OF)
        stale = {e["code"]: e for e in r["stale"]}
        assert "USDJPY" in stale
        assert stale["USDJPY"]["lag_days"] == 30
        assert stale["USDJPY"]["limit"] == mh.FREQ_STALE_DAYS["daily"]
        assert stale["USDJPY"]["critical"] is True
        assert r["n_critical_bad"] == 1

    def test_within_limit_is_not_flagged(self, db):
        """FRED 日次の公表ラグ（実測最大7日）＋週末で落ちないこと。"""
        _seed_all_fresh(db)
        db.query(MacroData).filter(MacroData.series_code == "USDJPY").delete()
        _seed(db, "USDJPY", AS_OF - timedelta(days=mh.FREQ_STALE_DAYS["daily"]))

        r = mh.check_macro_freshness(db, as_of=AS_OF)
        assert [e["code"] for e in r["stale"]] == []

    def test_missing_series_is_reported_separately(self, db):
        _seed_all_fresh(db)
        db.query(MacroData).filter(MacroData.series_code == "USDJPY").delete()
        db.commit()

        r = mh.check_macro_freshness(db, as_of=AS_OF)
        assert [e["code"] for e in r["missing"]] == ["USDJPY"]
        assert r["missing"][0]["lag_days"] is None
        assert r["n_critical_bad"] == 1

    def test_low_frequency_series_use_wider_limit(self, db):
        """月次・四半期は公表ラグが大きいので日次基準（14日）で落とさない。"""
        _seed_all_fresh(db)
        db.query(MacroData).filter(MacroData.series_code == "JP_M2").delete()
        _seed(db, "JP_M2", AS_OF - timedelta(days=40))   # 月次: 許容 62日

        r = mh.check_macro_freshness(db, as_of=AS_OF)
        assert "JP_M2" not in {e["code"] for e in r["stale"]}

    def test_series_stale_days_overrides_freq_default(self, db, monkeypatch):
        """lag_days でシフトした系列は個別 stale_days で検知力を保つ（#444）。

        JP10Y_FRED は lag_days=64 で trade_date が後ろへずれる＝last がその分だけ
        「新しく」見える。freq 既定（monthly=105日）のままでは配信停止の検知が遅れる
        ため、系列定義の stale_days=62 を優先する。
        """
        import collector_prices as cp
        monkeypatch.setattr(cp, "FRED_API_KEY", "dummy")
        _seed_all_fresh(db)
        db.query(MacroData).filter(MacroData.series_code == "JP10Y_FRED").delete()
        # monthly 既定（105日）なら通る遅れだが、個別 stale_days=62 を超えるので stale
        _seed(db, "JP10Y_FRED", AS_OF - timedelta(days=100))

        r = mh.check_macro_freshness(db, as_of=AS_OF)
        stale = {e["code"]: e for e in r["stale"]}
        assert "JP10Y_FRED" in stale
        assert stale["JP10Y_FRED"]["limit"] == 62
        assert stale["JP10Y_FRED"]["limit"] < mh.FREQ_STALE_DAYS["monthly"]

    def test_lag_days_alone_does_not_tighten_limit(self, db, monkeypatch):
        """freq 既定から `lag_days` を一律に差し引いてはいけない（#444 の回帰防止・ADR-0028）。

        `lag_days` は先読み防止の保守的シフト量であって実配信ラグの推定値ではない。
        一律差し引きにすると JP_REAL_GDP / JP_TRADE_BAL が本番実測 80日で即 CRITICAL になる
        （210-135=75 < 80）。この 80日は**次の四半期速報の公表を待っている平常運転の値**で
        あって遅延ではない。検知力は系列個別の `stale_days` で与える。

        （旧版は JP_IIP / JP_IIP_INVENTORY の実測 96日も反例に挙げていたが、あれは e-Stat の
        配信停止による異常値だった＝#451。停止中の系列を「健全な反例」に使ってはいけない。）
        """
        import collector_prices as cp
        monkeypatch.setattr(cp, "FRED_API_KEY", "dummy")
        monkeypatch.setattr(cp, "ESTAT_API_KEY", "dummy")
        _seed_all_fresh(db)
        for code, lag in [("JP_REAL_GDP", 80), ("JP_TRADE_BAL", 80)]:
            db.query(MacroData).filter(MacroData.series_code == code).delete()
            _seed(db, code, AS_OF - timedelta(days=lag))

        r = mh.check_macro_freshness(db, as_of=AS_OF)
        assert {e["code"] for e in r["stale"]} == set()

    def test_future_trade_date_is_reported_as_warning(self, db, monkeypatch):
        """`trade_date` が基準日より先なら future に出す（stale には混ぜない・#447）。

        `lag_days` が実配信ラグを超えると起きる。数日なら安全側の失敗なので warn 止まりだが、
        **黙って通してはいけない**——経過日数が負の間は stale 判定が構造的に成立せず、
        #444 が作った JP10Y_FRED の 6 日先 `trade_date` はどのゲートにも掛からなかった。
        """
        import collector_prices as cp
        monkeypatch.setattr(cp, "FRED_API_KEY", "dummy")
        _seed_all_fresh(db)
        db.query(MacroData).filter(MacroData.series_code == "JP10Y_FRED").delete()
        _seed(db, "JP10Y_FRED", AS_OF + timedelta(days=6))

        r = mh.check_macro_freshness(db, as_of=AS_OF)
        future = {e["code"]: e for e in r["future"]}
        assert "JP10Y_FRED" in future
        assert future["JP10Y_FRED"]["ahead_days"] == 6
        assert "JP10Y_FRED" not in {e["code"] for e in r["stale"]}
        assert r["n_critical_bad"] == 0          # 1 周期（31日）以内は落とさない
        assert "6日先" in "\n".join(mh.format_report(r))

    def test_future_beyond_one_period_is_critical(self, db, monkeypatch):
        """観測周期を超える未来日は `lag_days` が丸ごと1周期ぶん過大＝設計ミスとして落とす。"""
        import collector_prices as cp
        monkeypatch.setattr(cp, "FRED_API_KEY", "dummy")
        _seed_all_fresh(db)
        db.query(MacroData).filter(MacroData.series_code == "JP10Y_FRED").delete()
        _seed(db, "JP10Y_FRED", AS_OF + timedelta(days=40))   # monthly の観測周期 31日 < 40

        r = mh.check_macro_freshness(db, as_of=AS_OF)
        assert r["future"][0]["code"] == "JP10Y_FRED"
        assert r["n_critical_bad"] == 1

    def test_stopped_series_are_rejected_and_excluded_together(self):
        """配信停止が確定した系列は「昇格ゲートの棄却」と「鮮度判定の除外」を同期させる（#451）。

        除外だけだと固定値のままモデルの入力になり、棄却だけだと stale に出続ける。
        """
        from plugins.macro_snapshots import _GATE_REJECTED_FEATURES
        assert {"JP_IIP", "JP_IIP_INVENTORY"} <= set(mh.EXCLUDED_SERIES)
        assert {"macro_jp_iip_yoy", "macro_jp_iip_inventory_yoy"} <= _GATE_REJECTED_FEATURES

    def test_no_model_reads_an_excluded_series_by_default(self):
        """棄却が M-1 の既定にしか効かない間、本番の M-2・M-6 は止まった鉱工業指数を読み続けていた（#1573）。

        また読むようになったときにレポートへ出すことは、下の 2 つのテストが見る。
        """
        assert not mh.critical_series_codes() & set(mh.EXCLUDED_SERIES)

    def test_an_excluded_series_a_model_reads_is_not_called_healthy(self, db, monkeypatch):
        """除外した系列は不良に数えないが、モデルが読んでいる間は「すべて健全」と言い切らない。

        夜間のログが、鉱工業指数の最終日が 4 月末のまま「すべて健全」と書いて exit 0 で終わっていた。
        """
        _seed_all_fresh(db)
        critical = mh.critical_series_codes() - set(mh.EXCLUDED_SERIES)
        monkeypatch.setattr(mh, "critical_series_codes", lambda: critical | {"JP_IIP"})
        r = mh.check_macro_freshness(db, as_of=AS_OF)
        assert r["n_critical_bad"] == 0
        assert [e["code"] for e in r["excluded"] if e["critical"]] == ["JP_IIP"]
        last = mh.format_report(r)[-1]
        assert "除外した 1 本（JP_IIP）のほかは健全" in last and "すべて健全" not in last

    def test_all_healthy_is_said_when_no_model_reads_an_excluded_series(self, db, monkeypatch):
        _seed_all_fresh(db)
        critical = mh.critical_series_codes() - set(mh.EXCLUDED_SERIES)
        monkeypatch.setattr(mh, "critical_series_codes", lambda: critical)
        r = mh.check_macro_freshness(db, as_of=AS_OF)
        assert r["excluded"] and not any(e["critical"] for e in r["excluded"])
        assert mh.format_report(r)[-1].endswith("すべて健全")

    def test_large_lag_days_monthly_series_declare_stale_days(self):
        """月次かつ `lag_days` が大きい系列は個別 `stale_days` を宣言する（ADR-0028）。

        `lag_days` が大きいほど last が新しく見え freq 既定との乖離が開くため、既定のままでは
        配信停止の検知が鈍る（JP_CLI は理論最大 5日に対し freq 既定 105日＝21倍）。
        しきい値は**観測周期 31日**。`lag_days` が 1 周期を超えた時点で last は「1 回分の
        公表を先取りした」ように見えるため、そこから個別指定を必須にする（#447 で月次系列の
        `lag_days` を実配信ラグベースへ引き上げた際に 60 から下げた）。
        """
        import collector_prices as cp
        offenders = []
        for group_name, series_list in [
            ("FRED_SERIES", cp.FRED_SERIES), ("OECD_SERIES", cp.OECD_SERIES),
            ("ESTAT_SERIES", cp.ESTAT_SERIES), ("ESTAT_INDEX_SERIES", cp.ESTAT_INDEX_SERIES),
            ("BOJ_SERIES", cp.BOJ_SERIES),
        ]:
            default_freq = mh._GROUP_DEFAULT_FREQ[group_name]
            for s in series_list:
                if s.get("freq", default_freq) != "monthly":
                    continue
                if (s.get("lag_days", 0) >= mh.FREQ_PERIOD_DAYS["monthly"]
                        and s.get("stale_days") is None):
                    offenders.append(s["code"])
        assert offenders == []

    def test_lag_days_cover_measured_release_lag(self):
        """`lag_days` は実測した実配信ラグ以上でなければ先読みが残る（ADR-0028 規則4・#447）。

        値は 2026-08-04 に `macro_data.created_at`（行の初回挿入時刻＝その観測が外部ソース上で
        取得可能になった日）と公表カレンダーの双方で突き合わせた実測。観測基準日はいずれも
        参照月の**期首**（`SERIES_ANCHOR` が period_start）。

        JP10Y_FRED は #444 の再収集で全行の `created_at` が潰れており実測点が無いため対象外。
        新しい観測が入った時点で同じ手順（`created_at` − 観測期首）で測り直す。
        """
        import collector_prices as cp
        measured = {           # 系列 → 実測した実配信ラグ（日・期首起点）
            "JP_CPI_TOTAL":     53,   # 2026年6月分が 07-24 公表（created_at 一致）
            "JP_CPI_CORE":      53,   # 同一リリース
            "JP_CPI_TOKYO":     26,   # 当月26日を含む週の金曜（2026年6月分は 06-26）
            "JP_M2":            38,   # 2026年6月分が 07-09 公表（翌月第7営業日・created_at 一致）
            "JP_CGPI":          39,   # 2026年6月分が 07-10 公表（翌月第8営業日）
            "JP_MONETARY_BASE": 31,   # 2026年6月分が 07-02 公表（翌月第2営業日）
            "JP_UNEMP":         80,   # 2026年5月分が FRED へ 07-20 に出現（総務省公表は 06-30）
        }
        defined = {s["code"]: s.get("lag_days", 0)
                   for group in (cp.FRED_SERIES, cp.BOJ_SERIES, cp.ESTAT_SERIES)
                   for s in group}
        shortfall = {code: (defined[code], lag)
                     for code, lag in measured.items() if defined[code] < lag}
        assert shortfall == {}, f"lag_days が実配信ラグ未満＝先読み: {shortfall}"

    def test_excluded_series_never_counted_but_always_reported(self, db):
        """除外系列は判定対象外。ただしレポートには必ず出す（黙って消さない）。"""
        _seed_all_fresh(db)
        r = mh.check_macro_freshness(db, as_of=AS_OF)

        # 収集定義にまだ残っている除外系列が excluded に出る（JP_IP のように収集対象から
        # 既に外れた系列は expected_series に現れないため、部分集合であることを見る。
        # JP10Y も #442 で MACRO_SERIES から削除したので、ここには現れない）
        excluded = {e["code"] for e in r["excluded"]}
        assert excluded <= set(mh.EXCLUDED_SERIES)
        # JP_IIP は e-Stat 側が止まったまま収集を続けている＝定義に残る除外系列の代表例。
        # BCOM は #438 で DJP 代理へ差し替えて鮮度が戻ったため除外から外した（2026-08-06）。
        assert {"JP_IIP"} <= excluded
        assert "BCOM" not in excluded
        assert "JP10Y" not in excluded
        assert excluded & {e["code"] for e in r["stale"] + r["missing"]} == set()
        report = "\n".join(mh.format_report(r))
        for code in excluded:
            assert code in report

    def test_excluded_series_have_reasons(self):
        """除外の理由は必須（後から「なぜ外したか」を辿れるようにする）。"""
        for code, reason in mh.EXCLUDED_SERIES.items():
            assert reason.strip(), code

    @pytest.mark.parametrize("name", ["macro_enet", "macro_gbdt", "macro_dlm"])
    def test_every_series_a_model_reads_by_default_is_critical(self, name):
        """モデルの既定が読む系列は、すべて critical。

        M-1 と M-3 の既定だけを見ていた間、M-1 の既定からは外れたが本番の M-2・M-6 は読んでいた 9 系列（社債スプレッド・
        鉱工業指数・ニュース・閲覧数。後の 7 系列は #1573 で外した）が止まっても、夜間の点検は成功し「すべて健全」と出ていた。
        """
        from plugins import get_plugin
        from plugins.macro_dlm import _DLM_MACRO_MAP
        from plugins.macro_snapshots import _MACRO_MAP
        table = _DLM_MACRO_MAP if name == "macro_dlm" else _MACRO_MAP
        read = {table[f][0] for f in get_plugin(name).params_schema()["macro_features"]["default"]}
        assert read and read <= mh.critical_series_codes()

    def test_the_production_models_are_among_those_checked(self):
        """上の一覧から本番のモデルが抜けていない（本番が入れ替わったら、ここで足す）。"""
        import api  # noqa: F401 — 先に読まないと routers.analysis と循環する
        from routers.analysis import PRODUCTION_MODELS
        assert set(PRODUCTION_MODELS) <= {"macro_enet", "macro_gbdt", "macro_dlm"}

    def test_only_what_a_model_on_the_screen_reads_by_default_counts(self, monkeypatch):
        """選べるだけの系列・退役したモデル（`hidden`）・マクロを既定で使わないモデルは数えない。"""
        import plugins
        from plugins.macro_dlm import _DLM_MACRO_MAP
        from plugins.macro_snapshots import _MACRO_MAP
        assert set(_MACRO_MAP).isdisjoint(_DLM_MACRO_MAP)      # 名前が重なると、どちらの系列か決まらない

        def model(default: list, options: tuple = (), hidden: bool = False, use_macro: bool = True):
            schema = {"macro_features": {"default": default, "options": [{"value": f} for f in options]},
                      "use_macro": {"default": use_macro}}
            return SimpleNamespace(hidden=hidden, params_schema=lambda: schema)
        monkeypatch.setattr(plugins, "list_plugins", lambda: [
            model(["macro_usdjpy_yoy"], options=("macro_usdjpy_yoy", "macro_us10y_zscore")),
            model(["macro_vix_zscore"], hidden=True),
            model(["macro_us10y_zscore"], use_macro=False),
            SimpleNamespace(hidden=False, params_schema=lambda: {}),      # マクロの設定を持たない分析
            SimpleNamespace(hidden=False, params_schema=lambda: {         # 切り替えを持たない（M-3 の形）
                "macro_features": {"default": ["macro_wti_yoy"]}}),
        ])
        assert mh.critical_series_codes() == {"USDJPY", "WTI"}

    def test_non_critical_stale_does_not_trigger_exit(self, db):
        _seed_all_fresh(db)
        assert "JP_CPI_TOKYO" not in mh.critical_series_codes()      # どのモデルの選択肢にも無い系列
        db.query(MacroData).filter(MacroData.series_code == "JP_CPI_TOKYO").delete()
        _seed(db, "JP_CPI_TOKYO", AS_OF - timedelta(days=400))

        r = mh.check_macro_freshness(db, as_of=AS_OF)
        assert "JP_CPI_TOKYO" in {e["code"] for e in r["stale"]}
        assert r["n_critical_bad"] == 0

    def test_expected_series_come_from_collector_definitions(self):
        """系列一覧は collector_prices の定義が唯一の情報源（列挙を二重管理しない）。"""
        import collector_prices as cp
        codes = {s["code"] for s in mh.expected_series()}
        assert {s["code"] for s in cp.MACRO_SERIES} <= codes
        assert {s["code"] for s in cp.BOJ_SERIES} <= codes
        # freq は全系列で許容遅延表に載っている値
        assert all(s["freq"] in mh.FREQ_STALE_DAYS for s in mh.expected_series())
        assert all(s["freq"] in mh.FREQ_PERIOD_DAYS for s in mh.expected_series())
        # stale_days は常にキーとして存在する（未指定は None＝freq 既定を使う・#444）
        assert all("stale_days" in s for s in mh.expected_series())
        # anchor（観測基準日）も定義から引く。lag_days の比較可能性を示すため（#447）
        assert all(s["anchor"] in {"period_start", "period_end", "collection"}
                   for s in mh.expected_series())
        by_code = {s["code"]: s for s in mh.expected_series()}
        assert by_code["JP_CPI_TOKYO"]["anchor"] == "period_start"
        assert by_code["JP_GDP_CAPEX"]["anchor"] == "period_end"
        assert by_code["USDJPY"]["anchor"] == "collection"

    def test_api_key_gated_groups_are_skipped_when_unset(self, monkeypatch):
        """キー未設定で収集自体が走らないグループは判定対象から外す（誤検知防止）。"""
        import collector_prices as cp
        monkeypatch.setattr(cp, "FRED_API_KEY", "")
        monkeypatch.setattr(cp, "ESTAT_API_KEY", "")
        codes = {s["code"] for s in mh.expected_series()}
        assert "HY_OAS" not in codes and "JP_CPI_CORE" not in codes

        monkeypatch.setattr(cp, "FRED_API_KEY", "dummy")
        monkeypatch.setattr(cp, "ESTAT_API_KEY", "dummy")
        codes = {s["code"] for s in mh.expected_series()}
        assert "HY_OAS" in codes and "JP_CPI_CORE" in codes

    def test_report_is_ascii_safe(self, db):
        """Windows cp932 リダイレクトで落ちない記号だけを使う。"""
        _seed_all_fresh(db)
        db.query(MacroData).filter(MacroData.series_code == "USDJPY").delete()
        _seed(db, "USDJPY", AS_OF - timedelta(days=30))
        report = "\n".join(mh.format_report(mh.check_macro_freshness(db, as_of=AS_OF)))
        report.encode("cp932")   # 例外が出ないこと自体が検証対象


class TestUnkeyedGroups:
    """キー未設定で点検から外れた系列を黙って消さない。正本の夜間ゲートでは不良に数える（#1331）。

    #1331 では FRED_API_KEY がローカル（正本）に無く、既定モデルの FRED 9 系列が 2026-07 末から
    4 か月止まっていた。`expected_series()` がキー未設定のグループを外すので、毎晩
    「43系列を判定・stale=0」「すべて健全」と出て exit 0 だった。
    """

    @staticmethod
    def _fred_critical():
        import collector_prices as cp
        fred = {s["code"] for s in cp.FRED_SERIES}
        return fred & mh.critical_series_codes()

    @pytest.fixture
    def no_fred_key(self, monkeypatch):
        import collector_prices as cp
        monkeypatch.setattr(cp, "FRED_API_KEY", "")

    def test_key_table_names_real_groups_and_keys(self):
        """対応表のグループとキーの名前が実在する（打ち間違いは点検を黙って外す）。"""
        import collector_prices as cp
        for group, key in mh.KEY_GATED_GROUPS.items():
            assert group in mh._GROUP_DEFAULT_FREQ, group
            assert hasattr(cp, group) and hasattr(cp, key), (group, key)
        # 常に収集するグループとキーで開閉するグループは重ならず、合わせて頻度表の全グループ
        assert set(mh._ALWAYS_GROUPS).isdisjoint(mh.KEY_GATED_GROUPS)
        assert set(mh._ALWAYS_GROUPS) | set(mh.KEY_GATED_GROUPS) == set(mh._GROUP_DEFAULT_FREQ)

    def test_unkeyed_series_are_exactly_what_expected_series_drops(self, no_fred_key):
        import collector_prices as cp
        expected = {s["code"] for s in mh.expected_series()}
        unkeyed = mh.unkeyed_series()
        assert {s["code"] for s in unkeyed} == {s["code"] for s in cp.FRED_SERIES}
        assert expected.isdisjoint({s["code"] for s in unkeyed})
        assert {s["key"] for s in unkeyed} == {"FRED_API_KEY"}

    def test_reported_but_not_failed_without_require_keys(self, db, no_fred_key):
        """キーの無い環境（CI・手で調べる）では今までどおり失敗にしない。ただしレポートに出す。"""
        _seed_all_fresh(db)
        r = mh.check_macro_freshness(db, as_of=AS_OF)
        assert r["require_keys"] is False
        assert {e["code"] for e in r["unkeyed"]} >= self._fred_critical()
        assert r["n_critical_bad"] == 0
        report = "\n".join(mh.format_report(r))
        assert "[未点検] FRED_API_KEY 未設定" in report
        assert "unkeyed=" in report
        assert "[CRITICAL]" not in report

    def test_critical_unkeyed_series_fail_when_keys_are_required(self, db, no_fred_key):
        crit = self._fred_critical()
        assert "BAA_SPREAD" in crit          # 既定モデルが使う FRED 系列がある（空集合で空振りしない）
        _seed_all_fresh(db)
        r = mh.check_macro_freshness(db, as_of=AS_OF, require_keys=True)
        assert r["n_critical_bad"] == len(crit)
        report = "\n".join(mh.format_report(r))
        assert "[CRITICAL] FRED_API_KEY 未設定" in report
        assert "BAA_SPREAD" in report
        report.encode("cp932")

    def test_reproduces_1331_stale_rows_hidden_behind_missing_key(self, db, no_fred_key):
        """#1331 の形: FRED の行は 7 月で止まっているが、キーが無いので古さを判定されない。"""
        as_of = date(2026, 11, 29)
        _seed_all_fresh(db, as_of)                  # キーのある系列は当日まで入っている
        for code in self._fred_critical():
            _seed(db, code, date(2026, 7, 28))
        lax = mh.check_macro_freshness(db, as_of=as_of)
        assert lax["n_critical_bad"] == 0            # 直す前の夜間はこれで「すべて健全」だった
        strict = mh.check_macro_freshness(db, as_of=as_of, require_keys=True)
        assert strict["n_critical_bad"] == len(self._fred_critical())
        hidden = {e["code"]: e for e in strict["unkeyed"] if e["critical"]}
        assert set(hidden) == self._fred_critical()
        assert str(hidden["BAA_SPREAD"]["last"])[:10] == "2026-07-28"   # 最後の値も読める

    def test_require_keys_changes_nothing_when_keys_are_present(self, db):
        _seed_all_fresh(db)
        lax = mh.check_macro_freshness(db, as_of=AS_OF)
        strict = mh.check_macro_freshness(db, as_of=AS_OF, require_keys=True)
        assert lax["unkeyed"] == strict["unkeyed"] == []
        assert lax["n_critical_bad"] == strict["n_critical_bad"] == 0

    def test_excluded_series_are_not_counted_as_unkeyed(self, db, monkeypatch):
        """e-Stat のキーが無くても、除外済みの JP_IIP は unkeyed に数えない（判定しない系列）。"""
        import collector_prices as cp
        monkeypatch.setattr(cp, "ESTAT_API_KEY", "")
        r = mh.check_macro_freshness(db, as_of=AS_OF)
        codes = {e["code"] for e in r["unkeyed"]}
        assert "JP_IIP" not in codes and "JP_CPI_CORE" in codes


# ── ゲート（CLI） ─────────────────────────────────────────────────────────

class TestGateCli:
    """終了コードが夜間バッチの起票の根拠になる（0 = 健全 / 2 = 鮮度切れ・#876）。"""

    @pytest.fixture
    def gate(self, db, monkeypatch):
        from scripts import check_macro_health as cmh
        monkeypatch.setattr(cmh, "SessionLocal", lambda: db)
        return cmh

    def _stale_usdjpy(self, db):
        today = date.today()
        _seed_all_fresh(db, today)
        db.query(MacroData).filter(MacroData.series_code == "USDJPY").delete()
        _seed(db, "USDJPY", today - timedelta(days=30))

    def test_stale_critical_series_exits_2(self, db, gate):
        self._stale_usdjpy(db)
        assert gate.main([]) == gate.EXIT_UNHEALTHY == 2

    def test_healthy_exits_0(self, db, gate):
        _seed_all_fresh(db, date.today())
        assert gate.main([]) == 0

    def test_warn_only_never_fails(self, db, gate):
        """誤検知の調査用。夜間バッチの argv には付けない（付けると起票されなくなる）。"""
        self._stale_usdjpy(db)
        assert gate.main(["--warn-only"]) == 0

    def test_require_keys_fails_on_missing_key(self, db, gate, monkeypatch):
        """正本の夜間（`--require-keys`）はキーの抜けで exit 2。引数なしは今までどおり 0（#1331）。"""
        import collector_prices as cp
        monkeypatch.setattr(cp, "FRED_API_KEY", "")
        _seed_all_fresh(db, date.today())
        assert gate.main([]) == 0
        assert gate.main(["--require-keys"]) == gate.EXIT_UNHEALTHY

    def test_require_keys_passes_when_keys_present_and_fresh(self, db, gate):
        _seed_all_fresh(db, date.today())
        assert gate.main(["--require-keys"]) == 0


class TestGateIsSeparateFromCollection:
    def test_collection_pipelines_do_not_exit_on_macro_health(self):
        """収集本体は健全性で非ゼロ終了しない（sector_ols 夜間更新の巻き添え防止・#425/#432）。"""
        root = Path(__file__).resolve().parents[1]
        for name in ("_pipeline_incremental.py", "_pipeline_gh.py"):
            src = (root / name).read_text(encoding="utf-8")
            assert "format_report(check_macro_freshness" in src, name
            assert "n_critical_bad" not in src, f"{name} が終了コードを判定している"
