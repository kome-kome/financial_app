"""分割補正係数（バリュエーション基準の不一致・#655・ADR-0055）のテスト。

ここで守るのは4つ。

1. **検出アルゴリズムを写していない**——`rebuild_split_adjustment_factors` が書く factor は
   台帳（`corporate_actions`）の検出器の純関数が出す値と厳密に一致する。
2. **寄与イベントの集合と factor が整合する**——`kinds` / `n_events` は `Ledger.factor_rows` で
   引き直しているので、`e.year > row.year` の述語が正本から乖離したらここで落ちる。
3. **F と2つの遅れが全部 1.0 の行は書かない**（VIEW が `COALESCE(...,1.0)` で埋める前提）。
   期末後分割の年の行は F=1.0 で遅れ（`shares_lag` / `dps_lag`・#753）だけを持つ。
4. **検出0件では既存の表に触らず失敗する**——全置換の順序で「消してから失敗」にすると、
   補正が静かに全部外れた VIEW が残る（どの値も妥当な株価指標なのでエラーは出ない）。

補正の**適用**（VIEW の `× F` / `÷ F`）は SQLite では検証できない。テストの
`financial_metrics` は VIEW ではなく ORM 列から生成した実テーブルで、STDDEV/WINDOW を
持たない SQLite に同等の VIEW を作れないため（`tests/conftest.py` の `db` fixture 参照）。
代わりに VIEW 定義 SQL の**向き**をソース照合し、実値の突合は Postgres 側で行う。
"""
from __future__ import annotations

import math
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import corporate_actions as C  # noqa: E402
from corporate_actions import (  # noqa: E402
    build_ledger, load_jquants_adj_factor_coverage, load_jquants_adj_factor_events,
    load_price_series, rebuild_split_adjustment_factors,
)
from database import (  # noqa: E402
    FinancialRecord, JQuantsAdjFactorCoverage, JQuantsAdjFactorEvent, SplitAdjustmentFactor,
    StockPriceWeekly, replace_split_adjustment_factors, upsert_jquants_adj_factor_coverage,
    upsert_jquants_adj_factor_events,
)

VIEW_SQL = (ROOT / "sql" / "financial_metrics_view.sql").read_text(encoding="utf-8")


def _seed_split_company(db, make_fin, ec="E00001"):
    """2021年に 1:2 分割した社。株数が倍・BPS が半分で交差検証を通る。

    F は「その行の年より**後**」のイベントの積なので、2019 と 2020 の行だけが F=2.0、
    2021（分割当年・既に新株数基準の提出値）と 2022 は F=1.0 になる。
    """
    spec = [
        (2019, 1000.0, 2000.0),
        (2020, 1000.0, 2100.0),
        (2021, 2000.0, 1050.0),   # sh_ratio=2.0 / bps_ratio=2100/1050=2.0 → split
        (2022, 2000.0, 1100.0),
    ]
    for year, shares, bps in spec:
        db.add(make_fin(edinet_code=ec, year=year, period_end=date(year, 3, 31),
                        issued_shares=shares, bs_bps=bps, pl_eps=100.0, dps=20.0,
                        stock_price=1000.0, per=10.0, pbr=0.5,
                        div_yield=2.0, market_cap=5000.0))
    db.commit()


def _seed_quiet_company(db, make_fin, ec="E00002"):
    """株数が一切動かない社。イベントは検出されない＝1行も書かれない。"""
    for year in (2019, 2020, 2021, 2022):
        db.add(make_fin(edinet_code=ec, year=year, period_end=date(year, 3, 31),
                        issued_shares=500.0, bs_bps=800.0, pl_eps=50.0, dps=10.0,
                        stock_price=400.0, per=8.0, pbr=0.5,
                        div_yield=2.5, market_cap=200.0))
    db.commit()


class TestRebuild:
    def test_factor_matches_the_pure_functions(self, db, make_fin):
        """書いた factor が測定器の純関数の出力と厳密に一致する（写していない証拠）。"""
        _seed_split_company(db, make_fin)
        _seed_quiet_company(db, make_fin)

        n = rebuild_split_adjustment_factors(db)

        rows = [C.AnnualRow(
            r.edinet_code, r.year, r.period_end, r.issued_shares, r.bs_bps, r.pl_eps,
            r.dps, r.stock_price, r.per, r.pbr, r.div_yield, r.market_cap, r.bs_total_equity,
        ) for r in db.query(FinancialRecord).filter_by(period_type="annual").all()]
        events, _ = C.detect_events(rows)
        expected = {k: v for k, v in C.cumulative_factors(rows, events).items() if v != 1.0}

        stored = {(r.edinet_code, r.year): r.factor
                  for r in db.query(SplitAdjustmentFactor).all()}
        assert stored == expected
        assert n == len(expected)

    def test_only_rows_before_the_event_are_written(self, db, make_fin):
        """分割当年とそれ以降は F=1.0 なので書かれない。"""
        _seed_split_company(db, make_fin)
        rebuild_split_adjustment_factors(db)

        got = {(r.year, r.factor) for r in db.query(SplitAdjustmentFactor).all()}
        assert got == {(2019, 2.0), (2020, 2.0)}

    def test_quiet_company_gets_no_row(self, db, make_fin):
        """株数が動かない社は1行も持たない（VIEW 側が 1.0 を埋める）。"""
        _seed_split_company(db, make_fin)
        _seed_quiet_company(db, make_fin)
        rebuild_split_adjustment_factors(db)

        assert db.query(SplitAdjustmentFactor).filter_by(edinet_code="E00002").count() == 0

    def test_kinds_and_n_events_multiply_back_to_the_factor(self, db, make_fin):
        """寄与イベントの積が factor に一致する。

        `kinds` / `n_events` は `Ledger.factor_rows` で寄与集合を引き直して作るため、
        `e.year > row.year` の述語が正本（`cumulative_factors`）から乖離しうる。
        積で突き合わせることでその乖離をここで捕まえる。
        """
        _seed_split_company(db, make_fin)
        rebuild_split_adjustment_factors(db)

        rows = [C.AnnualRow(
            r.edinet_code, r.year, r.period_end, r.issued_shares, r.bs_bps, r.pl_eps,
            r.dps, r.stock_price, r.per, r.pbr, r.div_yield, r.market_cap, r.bs_total_equity,
        ) for r in db.query(FinancialRecord).filter_by(period_type="annual").all()]
        events, _ = C.detect_events(rows)

        for saf in db.query(SplitAdjustmentFactor).all():
            contrib = [e for e in events
                       if e.edinet_code == saf.edinet_code and e.canonical is not None
                       and e.year > saf.year]
            prod = math.prod(e.canonical for e in contrib)
            assert saf.n_events == len(contrib)
            assert saf.factor == pytest.approx(prod)
            assert saf.kinds == ",".join(sorted({e.kind for e in contrib}))
        assert {r.kinds for r in db.query(SplitAdjustmentFactor).all()} == {"split"}

    def test_no_events_preserves_the_existing_table(self, db, make_fin):
        """検出0件では既存の係数を消さずに失敗する。

        消してから失敗すると、補正が全部外れた VIEW が残り、しかも値はどれも
        妥当な株価指標なのでエラーとしては現れない（#508 と同型の沈黙する壊れ方）。
        """
        _seed_quiet_company(db, make_fin)
        replace_split_adjustment_factors(
            db, [{"edinet_code": "E09999", "year": 2020, "factor": 3.0,
                  "n_events": 1, "kinds": "split"}])
        db.commit()

        with pytest.raises(RuntimeError, match="1件も作れなかった"):
            rebuild_split_adjustment_factors(db)

        db.rollback()
        survived = db.query(SplitAdjustmentFactor).all()
        assert [(r.edinet_code, r.year, r.factor) for r in survived] == [("E09999", 2020, 3.0)]

    def test_empty_db_skips_instead_of_failing(self, db):
        """annual 行が0件ならスキップする（失敗にしない）。

        初回ブートストラップ前やスタブ DB でここを失敗にすると、空の DB からの立ち上げと
        パイプラインのテストが通らない。「走らなかった」の検知は収集本体が担う——annual 行が
        消えていれば前段がとうに失敗している。**「入力が無い」と「入力はあるのに作れない」を
        取り違えないこと**が要点で、後者だけが検出の壊れを意味する。
        """
        assert rebuild_split_adjustment_factors(db) == 0
        assert db.query(SplitAdjustmentFactor).count() == 0

    def test_rebuild_is_a_full_replacement(self, db, make_fin):
        """前回の係数が残らない。F が減る（訂正で検出が消える）ケースで二重補正を防ぐ。"""
        _seed_split_company(db, make_fin)
        replace_split_adjustment_factors(
            db, [{"edinet_code": "E09999", "year": 2020, "factor": 9.0,
                  "n_events": 1, "kinds": "split"}])
        db.commit()

        rebuild_split_adjustment_factors(db)

        assert db.query(SplitAdjustmentFactor).filter_by(edinet_code="E09999").count() == 0

    def test_unsnapped_events_are_excluded(self, db, make_fin):
        """定番比へ寄せられない比（`unsnapped`）は積に入らない＝行が書かれない。

        `cumulative_factors(use_canonical=True)` が canonical=None を飛ばすため。
        観測比 7.0 は `CANONICAL_RATIOS` に無く、残差も composite の帯の外。
        """
        ec = "E00003"
        for year, shares, bps in ((2020, 1000.0, 7000.0), (2021, 7000.0, 1000.0)):
            db.add(make_fin(edinet_code=ec, year=year, period_end=date(year, 3, 31),
                            issued_shares=shares, bs_bps=bps, pl_eps=100.0, dps=20.0,
                            stock_price=1000.0, per=10.0, pbr=0.5,
                            div_yield=2.0, market_cap=5000.0))
        db.commit()

        _, _, kind = C.snap_to_canonical(7.0, tol=C.DEFAULT_SNAP_TOL)
        assert kind == "unsnapped", "前提が崩れている（7.0 が定番比へ寄るようになった）"

        with pytest.raises(RuntimeError, match="1件も作れなかった"):
            rebuild_split_adjustment_factors(db)


class TestLedgerIsWhatRebuildWrites:
    """`build_ledger` は書き込まずに、係数表と同じ F を返す（#685・#746）。

    リークの測定（`scripts/measure_split_leak.py`）と TTM 合成はこの台帳で F とイベントを作る。
    係数表の入力を読み手ごとに揃え直すと、読み忘れがあっても値はもっともらしいまま出る。
    """

    def test_empty_db_is_none(self, db):
        assert build_ledger(db) is None

    def test_does_not_write(self, db, make_fin):
        _seed_split_company(db, make_fin)
        build_ledger(db)
        assert db.query(SplitAdjustmentFactor).count() == 0

    def test_nontrivial_factors_equal_the_table(self, db, make_fin):
        _seed_split_company(db, make_fin)
        _seed_quiet_company(db, make_fin)
        ledger = build_ledger(db)
        assert ledger.events and "n_official_companies" in ledger.stats
        assert {r.edinet_code for r in ledger.rows} == {"E00001", "E00002"}

        rebuild_split_adjustment_factors(db)

        table = {(r.edinet_code, r.year): r.factor
                 for r in db.query(SplitAdjustmentFactor).all()}
        assert table == {k: v for k, v in ledger.factors.items() if v != 1.0}

    def test_a_given_ledger_is_written_without_detecting_again(self, db, make_fin, monkeypatch):
        """パイプラインが作った台帳を渡すと、ここでは検出し直さない＝係数表と TTM が同じ検出を使う。"""
        _seed_split_company(db, make_fin)
        ledger = build_ledger(db)
        calls: list = []
        real = C.detect_events

        def spy(rows, **kw):
            calls.append(1)
            return real(rows, **kw)

        monkeypatch.setattr(C, "detect_events", spy)
        assert rebuild_split_adjustment_factors(db, ledger=ledger) == 2
        assert calls == []

    def test_ledger_and_bps_path_are_not_given_together(self, db, make_fin):
        """台帳は作った時点の bps_path で固まっている。両方渡すと片方が黙って無視される。"""
        _seed_split_company(db, make_fin)
        with pytest.raises(ValueError, match="同時に渡さない"):
            rebuild_split_adjustment_factors(db, ledger=build_ledger(db), bps_path=True)


def _seed_bps_path_company(db, make_fin, ec="E00004"):
    """株数が分割に追随しない社（#656）。E03137 しまむらの形。

    2022 に 1:2 分割したが `issued_shares` は据え置きで、`bs_bps` と `pl_eps` だけが半分に
    なる。第1経路は候補にすら上げられない＝第2経路だけが拾える。

    **株数は翌年（2023）に x2 される。** これが倍率を決める第3の信号で、無ければ
    第2経路はイベントを採らない（#659）。第1経路は 2023 のペアを交差検証で落とす
    （bps は下がらず上がっている）ので、同じ動きが2件に数えられることもない。
    """
    spec = [
        (2020, 1000.0, 2000.0, 200.0),
        (2021, 1000.0, 2100.0, 210.0),
        (2022, 1000.0, 1050.0, 105.0),   # bps_ratio=2.0 / eps_ratio=2.0 → split
        (2023, 2000.0, 1100.0, 110.0),   # 株数が1年遅れて追随＝倍率の出どころ
    ]
    for year, shares, bps, eps in spec:
        # market_cap は「株価 × 発行済株式数」（百万円）に揃える。分割した年の行の株数の遅れ（#753）は、
        # 保存された market_cap がこの行の株数で計算されていることを確かめてから入れる。
        db.add(make_fin(edinet_code=ec, year=year, period_end=date(year, 3, 31),
                        issued_shares=shares, bs_bps=bps, pl_eps=eps, dps=20.0,
                        stock_price=1000.0, per=10.0, pbr=0.5,
                        div_yield=2.0, market_cap=1000.0 * shares / 1e6))
    db.commit()


class TestBpsPathReachesTheTable:
    """第2経路（#656）が係数表まで届くこと。既定の ON/OFF は検出器側が唯一の源。"""

    def test_default_follows_the_detector(self, db, make_fin):
        """呼び出し側は既定を**書き写さない**。写すと2箇所が乖離する。"""
        _seed_bps_path_company(db, make_fin)
        _seed_split_company(db, make_fin)      # 検出0件で失敗しないよう第1経路の社も置く

        rebuild_split_adjustment_factors(db)

        got = db.query(SplitAdjustmentFactor).filter_by(edinet_code="E00004").count()
        assert (got > 0) is C.DEFAULT_BPS_PATH

    def test_enabled_writes_the_factor_and_kinds(self, db, make_fin):
        _seed_bps_path_company(db, make_fin)
        rebuild_split_adjustment_factors(db, bps_path=True)

        got = {(r.year, r.factor, r.shares_lag, r.dps_lag, r.n_events, r.kinds)
               for r in db.query(SplitAdjustmentFactor).filter_by(edinet_code="E00004").all()}
        assert got == {(2020, 2.0, 1.0, 1.0, 1, "split"), (2021, 2.0, 1.0, 1.0, 1, "split"),
                       # 分割した年の行は F=1.0 のまま、株数と配当の遅れだけを持つ（#753）。
                       # n_events / kinds は F の寄与だけを表すので 0 / None
                       (2022, 1.0, 2.0, 2.0, 0, None)}

    def test_disabled_leaves_the_company_alone(self, db, make_fin):
        _seed_bps_path_company(db, make_fin)
        _seed_split_company(db, make_fin)

        rebuild_split_adjustment_factors(db, bps_path=False)

        assert db.query(SplitAdjustmentFactor).filter_by(edinet_code="E00004").count() == 0
        # 第1経路の社は影響を受けない
        assert {(r.year, r.factor) for r in db.query(SplitAdjustmentFactor)
                .filter_by(edinet_code="E00001").all()} == {(2019, 2.0), (2020, 2.0)}

    def test_both_paths_do_not_square_the_factor(self, db, make_fin):
        """株数も bps も動く普通の分割は 1 件へ畳む。畳み損ねると F が 2.0 -> 4.0 になる。"""
        _seed_split_company(db, make_fin)
        rebuild_split_adjustment_factors(db, bps_path=True)

        got = {(r.year, r.factor, r.n_events)
               for r in db.query(SplitAdjustmentFactor).filter_by(edinet_code="E00001").all()}
        assert got == {(2019, 2.0, 1), (2020, 2.0, 1)}


def _seed_latest_year_bps_company(db, make_fin, ec="E00006"):
    """最新年（2022）に bps / eps だけが半分になり、翌年の行がまだ無い社（#661）。

    翌年の株数という第3の信号が無いので #659 までは採らない。公式 `AdjFactor` が
    イベント窓 (2021-03-31 - 45日, 2022-03-31 + 45日] の中にあれば、そこから倍率を取る。
    """
    for year, shares, bps, eps in ((2020, 1000.0, 2000.0, 200.0),
                                   (2021, 1000.0, 2100.0, 210.0),
                                   (2022, 1000.0, 1050.0, 105.0)):
        db.add(make_fin(edinet_code=ec, year=year, period_end=date(year, 3, 31),
                        issued_shares=shares, bs_bps=bps, pl_eps=eps, dps=20.0,
                        stock_price=1000.0, per=10.0, pbr=0.5,
                        div_yield=2.0, market_cap=1000.0 * shares / 1e6))
    db.commit()


class TestOfficialEventsReachTheTable:
    """catchup が残した公式 AdjFactor（#661）が係数表まで届くこと。rebuild は DB だけを読む。"""

    def _official(self, db, rows):
        upsert_jquants_adj_factor_events(db, rows)
        db.commit()

    def test_empty_table_leaves_the_latest_year_alone(self, db, make_fin):
        """表が空の夜（取り込み前・catchup が書けなかった）は #659 と同じく採らない。"""
        _seed_latest_year_bps_company(db, make_fin)
        _seed_split_company(db, make_fin)      # 検出0件で失敗しないよう第1経路の社も置く

        rebuild_split_adjustment_factors(db, bps_path=True)

        assert db.query(SplitAdjustmentFactor).filter_by(edinet_code="E00006").count() == 0

    def test_official_event_fills_the_latest_year(self, db, make_fin):
        _seed_latest_year_bps_company(db, make_fin)
        self._official(db, [{"edinet_code": "E00006", "event_date": "2021-10-01",
                             "adj_factor": 0.5, "jq_code": "99990"}])

        rebuild_split_adjustment_factors(db, bps_path=True)

        got = {(r.year, r.factor, r.shares_lag, r.n_events, r.kinds)
               for r in db.query(SplitAdjustmentFactor).filter_by(edinet_code="E00006").all()}
        # 最新年（分割した年）の行は遅れだけを持つ（#753）。既定の画面に出るのはこの行
        assert got == {(2020, 2.0, 1.0, 1, "split"), (2021, 2.0, 1.0, 1, "split"),
                       (2022, 1.0, 2.0, 0, None)}

    def test_official_event_confirms_a_split_in_a_year_of_equity_growth(self, db, make_fin):
        """純資産が増えた年の分割（#1445・E01330 の実値）は、公式イベントが表にある晩から補正が入る。"""
        for year, shares, bps, eps, equity in ((2024, 48328193.0, 5745.42, 287.38, 302046000000.0),
                                               (2025, 46328193.0, 6421.37, 585.97, 319588000000.0),
                                               (2026, 185312772.0, 1916.24, 214.75, 384866000000.0)):
            db.add(make_fin(edinet_code="E01330", year=year, period_end=date(year, 3, 31),
                            issued_shares=shares, bs_bps=bps, pl_eps=eps, dps=20.0, stock_price=1000.0,
                            per=10.0, pbr=0.5, div_yield=2.0, market_cap=5000.0, bs_total_equity=equity))
        _seed_split_company(db, make_fin)
        rebuild_split_adjustment_factors(db)
        assert db.query(SplitAdjustmentFactor).filter_by(edinet_code="E01330").count() == 0

        self._official(db, [{"edinet_code": "E01330", "event_date": "2025-09-29",
                             "adj_factor": 0.25, "jq_code": "99990"}])
        rebuild_split_adjustment_factors(db)
        got = {(r.year, r.factor, r.shares_lag, r.kinds)
               for r in db.query(SplitAdjustmentFactor).filter_by(edinet_code="E01330").all()}
        assert got == {(2024, 4.0, 1.0, "split"), (2025, 4.0, 1.0, "split")}

    def test_factor_matches_the_pure_functions_given_the_same_official_events(self, db, make_fin):
        """表の値は、同じ公式イベントを純関数に渡した結果と厳密に一致する（写していない証拠）。"""
        _seed_latest_year_bps_company(db, make_fin)
        _seed_bps_path_company(db, make_fin)
        _seed_split_company(db, make_fin)
        self._official(db, [
            {"edinet_code": "E00006", "event_date": "2021-10-01", "adj_factor": 0.5, "jq_code": None},
            # 翌年の株数がある社の公式イベント（食い違い）。倍率は翌年の株数のまま動かない
            {"edinet_code": "E00004", "event_date": "2021-10-01", "adj_factor": 0.2, "jq_code": None},
        ])

        rebuild_split_adjustment_factors(db, bps_path=True)

        rows = [C.AnnualRow(
            r.edinet_code, r.year, r.period_end, r.issued_shares, r.bs_bps, r.pl_eps,
            r.dps, r.stock_price, r.per, r.pbr, r.div_yield, r.market_cap, r.bs_total_equity,
        ) for r in db.query(FinancialRecord).filter_by(period_type="annual")
            .order_by(FinancialRecord.edinet_code, FinancialRecord.year).all()]
        events, _ = C.detect_events(rows, bps_path=True,
                                    official_events=load_jquants_adj_factor_events(db))
        factors = C.cumulative_factors(rows, events)
        shares_lags, dps_lags, _ = C.basis_lags(rows, events)
        expected = {k: (f, shares_lags.get(k, 1.0), dps_lags.get(k, 1.0))
                    for k, f in factors.items()}
        expected = {k: v for k, v in expected.items() if v != (1.0, 1.0, 1.0)}
        stored = {(r.edinet_code, r.year): (r.factor, r.shares_lag, r.dps_lag)
                  for r in db.query(SplitAdjustmentFactor).all()}
        assert stored == expected
        # 食い違った公式値は E00004 の係数を動かさない（翌年の株数 x2 のまま）
        assert stored[("E00004", 2020)][0] == pytest.approx(2.0)

    def test_rebuild_passes_what_the_table_holds(self, db, make_fin, monkeypatch):
        """読み込みを書き忘れると、公式の値は表にあるのに黙って使われない。"""
        _seed_split_company(db, make_fin)
        self._official(db, [{"edinet_code": "E00001", "event_date": "2020-10-01",
                             "adj_factor": 0.5, "jq_code": "12340"}])
        seen: dict = {}
        real = C.detect_events

        def spy(rows, **kw):
            seen.update(kw)
            return real(rows, **kw)

        monkeypatch.setattr(C, "detect_events", spy)
        rebuild_split_adjustment_factors(db)
        assert seen["official_events"] == {"E00001": [("2020-10-01", 0.5)]}


class TestWithheldOfficialEventsAreNotUsed:
    """保留の窓（#652）に入る公式イベントは、係数表の倍率にも使われない（#739）。

    台帳（`compute_ledger`）が検出器へ渡す前に外す。登録はテスト用の社に架空の窓を置いて行う
    （実登録 E34165 は根拠の Issue で外されうるので、実登録の確認は
    `tests/test_repair_splits_from_jquants.py` の1本に閉じ込めてある）。
    """
    EC = "E00006"

    @pytest.fixture
    def registered(self, monkeypatch):
        monkeypatch.setitem(C.WITHHELD_OFFICIAL_ADJUSTMENTS, self.EC,
                            (("2021-09-01", "2021-12-31", 0.5, "テスト用の登録・#739"),))

    def _seed(self, db, make_fin, event_date):
        _seed_latest_year_bps_company(db, make_fin, ec=self.EC)
        _seed_split_company(db, make_fin)      # 検出0件で失敗しないよう第1経路の社も置く
        upsert_jquants_adj_factor_events(db, [{"edinet_code": self.EC, "event_date": event_date,
                                               "adj_factor": 0.5, "jq_code": None}])
        db.commit()

    def test_withheld_event_does_not_fill_the_latest_year(self, db, make_fin, registered):
        """窓の中の公式イベントは第2経路の倍率（#661）に使われない＝倍率待ちのまま F の行を書かない。"""
        self._seed(db, make_fin, "2021-10-01")
        rebuild_split_adjustment_factors(db, bps_path=True)
        assert db.query(SplitAdjustmentFactor).filter_by(edinet_code=self.EC).count() == 0

    def test_event_outside_the_window_still_fills_it(self, db, make_fin, registered):
        """同じ社でも窓の外の公式イベントは今までどおり倍率になる（外し方が広すぎない）。"""
        self._seed(db, make_fin, "2022-01-05")
        rebuild_split_adjustment_factors(db, bps_path=True)
        got = {(r.year, r.factor, r.shares_lag)
               for r in db.query(SplitAdjustmentFactor).filter_by(edinet_code=self.EC).all()}
        # 分割した年（2022）の行は遅れだけを持つ（#753）
        assert got == {(2020, 2.0, 1.0), (2021, 2.0, 1.0), (2022, 1.0, 2.0)}

    def test_withheld_events_are_logged(self, db, make_fin, registered, caplog):
        """外したものはどこにも届かないので、件数と中身を毎晩のログへ出す。"""
        self._seed(db, make_fin, "2021-10-01")
        with caplog.at_level("INFO", logger="collector"):
            rebuild_split_adjustment_factors(db, bps_path=True)
        assert "保留の窓で外した公式イベント 1 件" in caplog.text
        assert "2021-10-01" in caplog.text

    def test_zero_is_logged_too(self, db, make_fin, caplog):
        """外すものが無い晩も 0 件の行を出す（届いたあとに 0 件へ戻ったら壊れた合図）。"""
        _seed_split_company(db, make_fin)
        with caplog.at_level("INFO", logger="collector"):
            rebuild_split_adjustment_factors(db)
        assert "保留の窓で外した公式イベント 0 件（登録 %d 社）" % len(
            C.WITHHELD_OFFICIAL_ADJUSTMENTS) in caplog.text


class TestRegisteredSpinoffEntersTheTable:
    """登録表のスピンオフ（#568）は係数表へ `kinds="spinoff"` の行として入る（#740）。

    株数が動かないので検出器には見えない。登録はテスト用の社に架空の権利落ち日を置いて行う
    （実登録 E02086 の確認は `tests/test_corporate_actions.py` の1本に閉じ込めてある）。
    """
    EC = "E99998"
    KEEP = (3820.0 - 1760.0) / 3820.0

    @pytest.fixture
    def registered(self, monkeypatch):
        # 株数の動かない社（2019〜2022・3月期）の 2021年3月期と 2022年3月期の間に権利落ちを置く
        monkeypatch.setitem(C.SPINOFF_ADJUSTMENTS, self.EC,
                            (("2021-09-27", self.KEEP, "テスト用の登録・#740"),))

    def test_rows_before_the_ex_date_are_written(self, db, make_fin, registered):
        """期末が権利落ち日より前の年だけが書かれ、同じ晩の他社の行は変わらない。"""
        _seed_quiet_company(db, make_fin, ec=self.EC)
        _seed_split_company(db, make_fin)
        rebuild_split_adjustment_factors(db)

        got = {(r.year, r.n_events, r.kinds): r.factor
               for r in db.query(SplitAdjustmentFactor).filter_by(edinet_code=self.EC).all()}
        assert got == pytest.approx({(y, 1, "spinoff"): 1.0 / self.KEEP for y in (2019, 2020, 2021)})
        assert {(r.year, r.factor, r.kinds)
                for r in db.query(SplitAdjustmentFactor).filter_by(edinet_code="E00001").all()} == {
            (2019, 2.0, "split"), (2020, 2.0, "split")}

    def test_registry_alone_is_not_a_working_detector(self, db, make_fin, registered):
        """F を持つのが登録表の社だけの晩は、検出が壊れた晩と同じく既存の表に触らず失敗する。

        登録表の行は検出が壊れても必ず出る。それを数えると、その数行だけで表が全置換されて
        他社の補正が静かに全部外れる（ADR-0055 決定5）。
        """
        _seed_quiet_company(db, make_fin, ec=self.EC)
        replace_split_adjustment_factors(
            db, [{"edinet_code": "E09999", "year": 2020, "factor": 3.0,
                  "n_events": 1, "kinds": "split"}])
        db.commit()

        with pytest.raises(RuntimeError, match="1件も作れなかった.*スピンオフ 1 件は数えない"):
            rebuild_split_adjustment_factors(db)

        db.rollback()
        survived = db.query(SplitAdjustmentFactor).all()
        assert [(r.edinet_code, r.year, r.factor) for r in survived] == [("E09999", 2020, 3.0)]

    def test_applied_spinoffs_are_logged(self, db, make_fin, registered, caplog):
        """F に入れた登録は検出ではなく登録で決まるので、件数と中身を毎晩のログへ出す。"""
        _seed_quiet_company(db, make_fin, ec=self.EC)
        _seed_split_company(db, make_fin)
        with caplog.at_level("INFO", logger="collector"):
            rebuild_split_adjustment_factors(db)
        assert "登録表のスピンオフ 1 件を F に入れた" in caplog.text
        assert "2021-09-27" in caplog.text

    def test_zero_is_logged_too(self, db, make_fin, caplog):
        """F に入れた登録が無い晩も 0 件の行を出す（登録した社の行があるのに 0 件なら壊れた合図）。"""
        _seed_split_company(db, make_fin)
        with caplog.at_level("INFO", logger="collector"):
            rebuild_split_adjustment_factors(db)
        assert "登録表のスピンオフ 0 件を F に入れた（登録 %d 社）" % len(
            C.SPINOFF_ADJUSTMENTS) in caplog.text


def _seed_relisted_company(db, make_fin, ec="E00007"):
    """E05714 型: 上場廃止した旧社の行と、再上場した新社の行が欠損年をまたいで隣り合う社（#672）。

    株数比 15.56・bps 逆比 16.91 は E05714 の実値。週次は再上場の週から始まる。
    """
    for year, shares, bps, equity in ((2020, 435087405.0, 1584.9, 691978000000.0),
                                      (2026, 6770358214.0, 93.74, 629284000000.0)):
        db.add(make_fin(edinet_code=ec, year=year, period_end=date(year, 3, 31),
                        issued_shares=shares, bs_bps=bps, pl_eps=100.0, dps=20.0,
                        stock_price=1000.0, per=10.0, pbr=0.5,
                        div_yield=2.0, market_cap=5000.0, bs_total_equity=equity))
    _seed_weekly(db, {ec: ["2025-09-29", "2025-10-06"], "E00001": ["2019-07-29"]})


def _seed_weekly(db, weeks_by_ec):
    for ec, weeks in weeks_by_ec.items():
        for ws in weeks:
            db.add(StockPriceWeekly(edinet_code=ec, week_start=ws, trade_date=ws, close_last=100.0))
    db.commit()


class TestListingGapReachesTheTable:
    """上場廃止をまたぐペアの判定（#672）の入力が係数表まで届くこと。"""

    def test_load_price_series_returns_the_first_week_and_the_holes(self, db):
        """空白は隣り合う週の間隔が閾値以上のものだけ。E03530 型（途中で途切れる）を拾う入力。"""
        _seed_weekly(db, {
            "E00001": ["2020-01-06", "2019-07-29", "2019-08-05"],
            "E00002": ["2025-09-29"],
            # 2023-09-25 の次が 2025-11-17（784 日）。364 日の間隔は空白に数えない
            "E00003": ["2022-09-26", "2023-09-25", "2025-11-17", "2025-11-24"],
        })
        assert load_price_series(db, min_hole_days=365) == {
            "E00001": ("2019-07-29", ()),
            "E00002": ("2025-09-29", ()),
            "E00003": ("2022-09-26", (("2023-09-25", "2025-11-17"),)),
        }

    def test_rebuild_passes_the_series_starts(self, db, make_fin, monkeypatch):
        """読み込みを書き忘れると判定は黙って無効になり、15 が E05714 型を補正へ入れる。"""
        _seed_split_company(db, make_fin)
        _seed_relisted_company(db, make_fin)
        seen: dict = {}
        real = C.detect_events

        def spy(rows, **kw):
            seen.update(kw)
            return real(rows, **kw)

        monkeypatch.setattr(C, "detect_events", spy)
        rebuild_split_adjustment_factors(db)
        assert seen["price_series"] == {"E00007": ("2025-09-29", ()), "E00001": ("2019-07-29", ())}

    def test_relisted_company_gets_no_factor(self, db, make_fin):
        _seed_split_company(db, make_fin)          # 検出0件で失敗しないよう普通の分割も置く
        _seed_relisted_company(db, make_fin)

        rebuild_split_adjustment_factors(db)

        assert db.query(SplitAdjustmentFactor).filter_by(edinet_code="E00007").count() == 0
        assert db.query(SplitAdjustmentFactor).filter_by(edinet_code="E00001").count() == 2


class TestAdjFactorEventTable:
    def test_upsert_updates_the_value_and_keeps_first_seen(self, db):
        upsert_jquants_adj_factor_events(db, [{"edinet_code": "E00001", "event_date": "2020-10-01",
                                               "adj_factor": 0.5, "jq_code": "12340"}])
        db.commit()
        first = db.query(JQuantsAdjFactorEvent).one().first_seen_at
        upsert_jquants_adj_factor_events(db, [{"edinet_code": "E00001", "event_date": "2020-10-01",
                                               "adj_factor": 0.25, "jq_code": "12340"},
                                              {"edinet_code": "E00001", "event_date": "2019-04-01",
                                               "adj_factor": 0.5, "jq_code": "12340"}])
        db.commit()
        db.expire_all()
        got = db.query(JQuantsAdjFactorEvent).filter_by(event_date="2020-10-01").one()
        assert got.adj_factor == 0.25
        assert got.first_seen_at == first
        # 読み出しは社ごとに日付順
        assert load_jquants_adj_factor_events(db) == {
            "E00001": [("2019-04-01", 0.5), ("2020-10-01", 0.25)]}

    def test_empty_upsert_writes_nothing(self, db):
        assert upsert_jquants_adj_factor_events(db, []) == 0
        assert load_jquants_adj_factor_events(db) == {}


def _seed_false_positive_company(db, make_fin, ec="E00008"):
    """E01121 日本板硝子の実値を写した偽陽性の社（#668）。株数 x1.5545・bps の交差検証も
    純資産比（x1.3027）も通るので、公式の不在を確かめない限り composite 1.5 で補正される。

    2024 年の行は 2025 と同じ株数で置き、F=1.5 の行が 2024 / 2025 の2本になるようにした。
    """
    for year, shares, bps, eps, equity in (
            (2024, 91431499.0, 3111.09, 100.0, 153838000000.0),
            (2025, 91568599.0, 3182.04, -173.2, 142411000000.0),
            (2026, 142341906.0, 2230.45, 44.51, 185519000000.0)):
        db.add(make_fin(edinet_code=ec, year=year, period_end=date(year, 3, 31),
                        issued_shares=shares, bs_bps=bps, pl_eps=eps, dps=20.0,
                        stock_price=1000.0, per=10.0, pbr=0.5,
                        div_yield=2.0, market_cap=5000.0, bs_total_equity=equity))
    db.commit()


class TestOfficialAbsenceReachesTheTable:
    """公式の取得区間（#668）が係数表まで届くこと。rebuild は DB だけを読み J-Quants を叩かない。"""

    # E01121 に J-Quants が実際に返した区間（2026-09-14・486 本）
    SPAN = {"edinet_code": "E00008", "first_bar_date": "2024-06-24",
            "last_bar_date": "2026-06-22", "n_bars": 486, "jq_code": "52020"}

    def test_no_record_keeps_the_correction(self, db, make_fin):
        """記録表が空の夜は今日までどおり（公式イベントが無いだけでは外さない・決定4-5）。"""
        _seed_false_positive_company(db, make_fin)
        _seed_split_company(db, make_fin)

        rebuild_split_adjustment_factors(db)

        got = {(r.year, r.factor, r.kinds)
               for r in db.query(SplitAdjustmentFactor).filter_by(edinet_code="E00008").all()}
        assert got == {(2024, 1.5, "composite"), (2025, 1.5, "composite")}

    def test_confirmed_absence_removes_the_correction(self, db, make_fin):
        _seed_false_positive_company(db, make_fin)
        _seed_split_company(db, make_fin)          # 本物の分割（記録なし）は残る
        upsert_jquants_adj_factor_coverage(db, [self.SPAN])
        db.commit()

        rebuild_split_adjustment_factors(db)

        assert db.query(SplitAdjustmentFactor).filter_by(edinet_code="E00008").count() == 0
        assert db.query(SplitAdjustmentFactor).filter_by(edinet_code="E00001").count() == 2

    def test_real_split_with_an_official_event_is_kept(self, db, make_fin):
        """本物の分割は、区間があっても窓の中に公式イベントがあるので外れない。"""
        _seed_split_company(db, make_fin)          # 2021 の 1:2・窓 (2020-02-15, 2021-05-15]
        upsert_jquants_adj_factor_coverage(db, [dict(self.SPAN, edinet_code="E00001",
                                                     first_bar_date="2019-06-24",
                                                     last_bar_date="2021-06-22")])
        upsert_jquants_adj_factor_events(db, [{"edinet_code": "E00001", "event_date": "2020-09-29",
                                               "adj_factor": 0.5, "jq_code": "12340"}])
        db.commit()

        rebuild_split_adjustment_factors(db)

        assert db.query(SplitAdjustmentFactor).filter_by(edinet_code="E00001").count() == 2

    def test_rebuild_merges_the_spans_before_passing(self, db, make_fin, monkeypatch):
        """区間は取り込みのたびに追記される。併合せずに渡すと、2本にまたがる窓が確かめられない。"""
        _seed_split_company(db, make_fin)
        upsert_jquants_adj_factor_coverage(db, [
            dict(self.SPAN, first_bar_date="2025-01-06", last_bar_date="2026-06-22"),
            dict(self.SPAN, first_bar_date="2024-06-24", last_bar_date="2025-06-30"),
        ])
        db.commit()
        seen: dict = {}
        real = C.detect_events

        def spy(rows, **kw):
            seen.update(kw)
            return real(rows, **kw)

        monkeypatch.setattr(C, "detect_events", spy)
        rebuild_split_adjustment_factors(db)
        assert seen["official_coverage"] == {"E00008": [("2024-06-24", "2026-06-22")]}


class TestAdjFactorCoverageTable:
    SPAN = {"edinet_code": "E00001", "first_bar_date": "2024-06-24",
            "last_bar_date": "2026-06-22", "n_bars": 486, "jq_code": "12340"}

    def test_same_span_is_updated_not_duplicated(self, db):
        upsert_jquants_adj_factor_coverage(db, [self.SPAN])
        db.commit()
        upsert_jquants_adj_factor_coverage(db, [dict(self.SPAN, n_bars=487)])
        db.commit()
        db.expire_all()
        got = db.query(JQuantsAdjFactorCoverage).one()
        assert got.n_bars == 487

    def test_other_spans_are_kept_and_returned_raw(self, db):
        """**追記であって上書きではない**。古い期間の「確かめた」が消えると外した補正が黙って戻る。"""
        upsert_jquants_adj_factor_coverage(db, [self.SPAN])
        db.commit()
        upsert_jquants_adj_factor_coverage(db, [dict(self.SPAN, first_bar_date="2024-09-02",
                                                     last_bar_date="2026-09-01", n_bars=480)])
        db.commit()
        assert load_jquants_adj_factor_coverage(db) == {
            "E00001": [("2024-06-24", "2026-06-22"), ("2024-09-02", "2026-09-01")]}

    def test_empty_upsert_writes_nothing(self, db):
        assert upsert_jquants_adj_factor_coverage(db, []) == 0
        assert load_jquants_adj_factor_coverage(db) == {}


def _seed_issuance_company(db, make_fin, ec="E00005"):
    """株数 x2・bps 半減で第1経路の交差検証は通るが、純資産総額が x2.16 になっている社（#657）。

    `bs_bps` と純資産総額が食い違う形で、純資産比は E05716 地域新聞社の実測（x2.1611）に揃えた。
    既定の許容（1.0＝2倍超）の外側なので、純資産比チェックが有効なら増資と読んで採らない。
    """
    for year, shares, bps, equity in ((2020, 1000.0, 2000.0, 2.0e6),
                                      (2021, 2000.0, 1000.0, 4.32e6)):
        db.add(make_fin(edinet_code=ec, year=year, period_end=date(year, 3, 31),
                        issued_shares=shares, bs_bps=bps, pl_eps=100.0, dps=20.0,
                        stock_price=1000.0, per=10.0, pbr=0.5,
                        div_yield=2.0, market_cap=5000.0, bs_total_equity=equity))
    db.commit()


class TestEquityCheckReachesTheTable:
    """純資産比チェック（#657）の入力と既定が係数表まで届くこと。既定は検出器側が唯一の源。"""

    def test_rebuild_passes_the_total_equity(self, db, make_fin, monkeypatch):
        """SELECT に列を足し忘れると、チェックは全社で「判定不能」になり黙って効かない。"""
        _seed_issuance_company(db, make_fin)
        _seed_split_company(db, make_fin)      # 既定で増資型が落ちても検出0件で失敗しないように
        seen: list = []
        real = C.detect_events

        def spy(rows, **kw):
            seen.extend(rows)
            return real(rows, **kw)

        monkeypatch.setattr(C, "detect_events", spy)
        rebuild_split_adjustment_factors(db)
        assert sorted((r.year, r.bs_total_equity) for r in seen
                      if r.edinet_code == "E00005") == [(2020, 2.0e6), (2021, 4.32e6)]

    def test_default_follows_the_detector(self, db, make_fin):
        """呼び出し側は既定を**書き写さない**。写すと2箇所が乖離する。"""
        _seed_issuance_company(db, make_fin)
        _seed_split_company(db, make_fin)      # 検出0件で失敗しないよう普通の分割も置く

        rebuild_split_adjustment_factors(db)

        got = db.query(SplitAdjustmentFactor).filter_by(edinet_code="E00005").count()
        assert (got > 0) is (C.DEFAULT_EQUITY_TOL is None)
        assert db.query(SplitAdjustmentFactor).filter_by(edinet_code="E00001").count() == 2


class TestBasisLagsReachTheTable:
    """期末後分割の年の行の基準の遅れ（#753・ADR-0055 決定4-11）が係数表まで届くこと。

    判定の中身（株数・配当の比べ方）は `tests/test_corporate_actions.py::TestBasisLags` が純関数で縛る。
    ここで守るのは、台帳の遅れがそのまま表へ書かれることと、遅れが入るのは第2経路のイベントの年の
    行だけであること。
    """

    @staticmethod
    def _rows(db):
        return [C.AnnualRow(
            r.edinet_code, r.year, r.period_end, r.issued_shares, r.bs_bps, r.pl_eps,
            r.dps, r.stock_price, r.per, r.pbr, r.div_yield, r.market_cap, r.bs_total_equity,
        ) for r in db.query(FinancialRecord).filter_by(period_type="annual")
            .order_by(FinancialRecord.edinet_code, FinancialRecord.year).all()]

    def test_lags_land_only_on_the_split_year_rows_of_the_bps_path(self, db, make_fin):
        _seed_bps_path_company(db, make_fin)
        _seed_split_company(db, make_fin)
        rebuild_split_adjustment_factors(db, bps_path=True)

        events, _ = C.detect_events(self._rows(db), bps_path=True)
        bps_years = {(e.edinet_code, e.year) for e in events
                     if e.source == "bps" and e.canonical is not None}
        lagged = {(r.edinet_code, r.year) for r in db.query(SplitAdjustmentFactor).all()
                  if r.shares_lag != 1.0 or r.dps_lag != 1.0}
        assert lagged == bps_years == {("E00004", 2022)}
        # 第1経路の社（株数と1株指標が同じ年に動く）は遅れを持たない
        assert {(r.shares_lag, r.dps_lag) for r in db.query(SplitAdjustmentFactor)
                .filter_by(edinet_code="E00001").all()} == {(1.0, 1.0)}

    def test_restated_dividend_keeps_only_the_shares_lag(self, db, make_fin, caplog):
        """分割した年の配当が分割後の基準へ書き直されていれば、配当の遅れは入れない（今のまま正しい）。"""
        _seed_bps_path_company(db, make_fin)
        db.query(FinancialRecord).filter_by(edinet_code="E00004", year=2022).one().dps = 10.0
        db.commit()                       # 前年 20 円の 1/2＝分割後の基準で書かれた配当

        with caplog.at_level("INFO", logger="collector"):
            rebuild_split_adjustment_factors(db, bps_path=True)

        r = db.query(SplitAdjustmentFactor).filter_by(edinet_code="E00004", year=2022).one()
        assert (r.factor, r.shares_lag, r.dps_lag) == (1.0, 2.0, 1.0)
        assert "配当は書き直し済み" in caplog.text and "E00004" in caplog.text

    def test_market_cap_already_on_the_post_split_count_gets_no_shares_lag(self, db, make_fin, caplog):
        """保存された market_cap が分割後の株数で計算済みなら、株数の遅れは入れない（実測 E01150 2024 の形）。

        issued_shares が当時欠けていて純資産 ÷ BPS（分割後の基準）で計算した行は、もともと歪んでいない。
        配当の遅れは market_cap と関係なく判定する。
        """
        _seed_bps_path_company(db, make_fin)
        db.query(FinancialRecord).filter_by(edinet_code="E00004", year=2022).one().market_cap = 2.0
        db.commit()                       # 株価 1000 円 × 2000 株＝分割後の株数で計算した値

        with caplog.at_level("INFO", logger="collector"):
            rebuild_split_adjustment_factors(db, bps_path=True)

        r = db.query(SplitAdjustmentFactor).filter_by(edinet_code="E00004", year=2022).one()
        assert (r.factor, r.shares_lag, r.dps_lag) == (1.0, 1.0, 2.0)
        assert "時価総額が既に分割後" in caplog.text

    def test_lags_are_logged(self, db, make_fin, caplog):
        """遅れの内訳は毎晩出す（第2経路のイベントがあるのに 0 件へ落ちたら判定が壊れた合図）。"""
        _seed_bps_path_company(db, make_fin)
        with caplog.at_level("INFO", logger="collector"):
            rebuild_split_adjustment_factors(db, bps_path=True)
        assert ("分割補正係数（期末後分割の年の行の遅れ）: 株数 1 行（株数が既に動いた 0・時価総額が既に"
                "分割後 0・時価総額なし 0・同じ年に通期行が2本 0・株数なし 0）／配当 1 行（分割後の基準へ"
                "書き直し済み 0・配当なし 0）") in caplog.text


class TestViewAppliesTheDirections:
    """VIEW 定義 SQL の補正の向きを照合する。

    実値の突合は Postgres でしか出来ないが、**向きの取り違えは符号が逆の歪みを新しく作る**
    ので、せめて演算子だけはソースで縛る。唯一の源は
    `corporate_actions.COLUMN_DIRECTION`。
    """

    def test_every_distorted_column_is_corrected_in_the_right_direction(self):
        for col, sign in C.COLUMN_DIRECTION.items():
            if col == "nc_ratio":
                # VIEW 内で補正後 market_cap から計算されるので、この列を直接は触らない。
                continue
            op = "*" if sign > 0 else "/"
            assert f"fr.{col}" in VIEW_SQL, f"{col} が VIEW から消えている"
            line = next(l for l in VIEW_SQL.splitlines()
                        if f"fr.{col}" in l and "saf.factor" in l)
            assert op in line.split(f"fr.{col}", 1)[1].split("saf.factor", 1)[0], (
                f"{col} の補正の向きが COLUMN_DIRECTION（{sign:+d}）と違う: {line.strip()}")

    def test_nc_ratio_denominator_reads_the_corrected_market_cap(self):
        """`nc_ratio` は CTE d の補正後 market_cap を参照する＝別途 ÷F しない。"""
        assert "d.market_cap * 1000000" in VIEW_SQL
        assert "saf.factor" not in VIEW_SQL.split("AS nc_ratio")[0].rsplit("net_cash", 1)[-1]

    def test_split_factor_is_exposed(self):
        """適用した F が列として見える（補正が効いた行を SQL / API から追える）。"""
        assert "AS split_factor" in VIEW_SQL

    def test_every_lag_is_applied_in_the_direction_of_its_column(self):
        """期末後分割の年の遅れ（#753）は、`BASIS_LAG_COLUMN` の列にだけ F と同じ向きで当たる。

        per / pbr（分母は分割後の基準の1株指標）に遅れを当てると、正しい値を F 倍に壊す。
        """
        assert set(C.BASIS_LAG_COLUMN) == set(C.COLUMN_DIRECTION)
        lags = {v for v in C.BASIS_LAG_COLUMN.values() if v}
        for col, lag in C.BASIS_LAG_COLUMN.items():
            if col == "nc_ratio":
                # 補正後の market_cap から計算される（別の遅れを当てない）。
                continue
            line = next(l for l in VIEW_SQL.splitlines()
                        if f"fr.{col}" in l and "saf.factor" in l)
            if lag is None:
                assert not any(f"saf.{x}" in line for x in lags), (
                    f"{col} には遅れを当てない（分母は分割後の基準）: {line.strip()}")
                continue
            op = "*" if C.COLUMN_DIRECTION[col] > 0 else "/"
            assert f"saf.{lag}" in line, f"{col} が {lag} を使っていない: {line.strip()}"
            assert op in line.split(f"fr.{col}", 1)[1].split(f"saf.{lag}", 1)[0], (
                f"{col} の遅れの向きが COLUMN_DIRECTION（{C.COLUMN_DIRECTION[col]:+d}）と違う: "
                f"{line.strip()}")
        # nc_ratio の遅れは market_cap と同じ列（VIEW の中で補正後の market_cap から計算するため）
        assert C.BASIS_LAG_COLUMN["nc_ratio"] == C.BASIS_LAG_COLUMN["market_cap"]

    def test_lags_are_exposed(self):
        assert "AS split_shares_lag" in VIEW_SQL
        assert "AS split_dps_lag" in VIEW_SQL

    def test_predicted_market_cap_carries_only_the_shares_lag(self):
        """sector_ols の保存値は生の market_cap から作るので、株数の遅れだけを掛ける（#753）。

        F は掛けない（保存した時点でその行は最新＝F=1。時価総額は1株の基準によらない）。
        """
        body = " ".join(VIEW_SQL.split())
        assert "rr.predicted_market_cap * n.split_shares_lag AS predicted_market_cap" in body
        line = next(l for l in VIEW_SQL.splitlines() if "rr.predicted_market_cap" in l)
        assert "factor" not in line

    def test_stock_price_is_left_alone(self):
        """`stock_price` は補正しない（COLUMN_DIRECTION に無い・意図した非対称）。"""
        assert "stock_price" not in C.COLUMN_DIRECTION
        line = next(l for l in VIEW_SQL.splitlines() if "fr.stock_price" in l)
        assert "saf.factor" not in line


class TestEarningsYieldUsesTheSameFactorAsPer:
    """益利回り E/P（#950）は per と同じ F を、EPS の符号によらず ÷F の向きで当てる（per は ×F）。

    `COLUMN_DIRECTION` は `financial_records` の生の列の登録表（測定器も読む）なので、`fr` に無いこの列は
    載せない。代わりに式の形をここで縛る（per は ×F ＝ E/P は ÷F）。
    """
    TTM_SQL = (ROOT / "sql" / "financial_metrics_with_ttm_view.sql").read_text(encoding="utf-8")

    @staticmethod
    def _line(sql):
        return next(line for line in sql.splitlines() if "earnings_yield" in line and "fr.pl_eps" in line)

    def test_annual_view_divides_eps_by_price_times_the_split_factor(self):
        line = self._line(VIEW_SQL)
        assert "(fr.pl_eps / NULLIF(fr.stock_price, 0)) / NULLIF(COALESCE(saf.factor, 1.0), 0)" in line
        assert "lag" not in line          # per と同じく遅れを当てない（分母の EPS は分割後の基準）

    def test_ttm_view_uses_the_ttm_rows_factor(self):
        assert "(fr.pl_eps / NULLIF(fr.stock_price, 0)) / NULLIF(fr.factor, 0)" in self._line(self.TTM_SQL)

    def test_not_registered_as_a_raw_distorted_column(self):
        assert "earnings_yield" not in C.COLUMN_DIRECTION
        assert "earnings_yield" not in C.BASIS_LAG_COLUMN

    def test_orm_has_the_column(self):
        from database import FinancialMetric
        assert "earnings_yield" in FinancialMetric.__table__.columns


class TestRegisteredSplitReachesTheTable:
    """公式（J-Quants）が行を返さない社の分割は、登録表から係数表まで届く（#1254）。

    札証・福証だけに上場する社は `AdjFactor` も `C ÷ AdjC` も来ないので、決定 4-14 の経路に乗らない。
    登録した分割を公式と同じ形で渡すが、**DB の株価が分割後の単位へ直っているときだけ**にする。直る前に F だけが
    入ると、株価が未調整のまま釣り合っていた過去の行が分割の比だけ割高に出る。
    """
    EC = "E00003"
    EX = "2026-09-29"

    @pytest.fixture
    def registered(self, monkeypatch):
        monkeypatch.setattr(C, "REGISTERED_SPLITS", {self.EC: ((self.EX, 0.25, "テスト用の登録・#1254"),)})

    def _seed(self, db, make_fin, before, after):
        _seed_split_company(db, make_fin)
        for year, bps in ((2025, 2000.0), (2026, 2200.0)):
            db.add(make_fin(edinet_code=self.EC, year=year, period_end=date(year, 3, 31), issued_shares=1000.0,
                            bs_bps=bps, bs_total_equity=bps * 1000.0, pl_eps=100.0, dps=20.0, stock_price=200.0,
                            per=2.0, pbr=0.1, div_yield=10.0, market_cap=0.2))
        for ws, td, close in (("2026-09-14", "2026-09-18", before), ("2026-09-21", "2026-09-25", before),
                              ("2026-09-28", "2026-10-02", after), ("2026-10-05", "2026-10-09", after)):
            if close is not None:
                db.add(StockPriceWeekly(edinet_code=self.EC, week_start=ws, trade_date=td, close_last=close))
        db.commit()

    def _factors(self, db):
        return {r.year: r.factor for r in db.query(SplitAdjustmentFactor).filter_by(edinet_code=self.EC).all()}

    def test_enters_when_the_price_is_already_on_the_new_scale(self, db, make_fin, registered, caplog):
        self._seed(db, make_fin, before=1247.5, after=1270.0)
        with caplog.at_level("INFO", logger="collector"):
            rebuild_split_adjustment_factors(db)
        assert self._factors(db) == {2025: pytest.approx(4.0), 2026: pytest.approx(4.0)}
        assert "登録表の分割 %s %s ×4 を公式と同じ扱いで入れた" % (self.EC, self.EX) in caplog.text

    @pytest.mark.parametrize("before, after, why", [(4990.0, 1270.0, "price_not_adjusted"),
                                                    (None, 1270.0, "no_price"), (1247.5, None, "no_price")])
    def test_does_not_enter_before_the_price_is_repaired(self, db, make_fin, registered, caplog, before, after, why):
        """株価が分割前の単位のまま（修復待ち）か、前後の株価が無ければ入れず、理由を警告で出す。"""
        self._seed(db, make_fin, before=before, after=after)
        with caplog.at_level("WARNING", logger="collector"):
            rebuild_split_adjustment_factors(db)
        assert self._factors(db) == {}
        assert "登録表の分割 %s %s を入れなかった（%s）" % (self.EC, self.EX, why) in caplog.text

    @pytest.mark.parametrize("source", ["event", "coverage", "pending"])
    def test_does_not_enter_for_a_company_jquants_returns(self, db, make_fin, registered, caplog, source):
        """J-Quants が行を返す社では登録を使わない。公式と登録で同じ分割が 2 回入る経路を塞ぐ。"""
        import json

        from database import KEY_JQUANTS_PENDING_ADJ, upsert_setting
        self._seed(db, make_fin, before=1247.5, after=1270.0)
        if source == "event":
            db.add(JQuantsAdjFactorEvent(edinet_code=self.EC, event_date="2024-09-27", adj_factor=0.5, jq_code="10030"))
        elif source == "coverage":
            db.add(JQuantsAdjFactorCoverage(edinet_code=self.EC, first_bar_date="2024-09-01",
                                            last_bar_date="2026-09-18", n_bars=500))
        else:
            upsert_setting(db, KEY_JQUANTS_PENDING_ADJ, json.dumps(
                {"version": 1, "as_of": "2026-09-18", "n_companies": 3700,
                 "ratios": {self.EC: {"ratio": 4.0, "adj_close": 1246.25}}}))
        db.commit()
        with caplog.at_level("WARNING", logger="collector"):
            rebuild_split_adjustment_factors(db)
        assert self._factors(db) == {}
        assert "を入れなかった（official_available）" in caplog.text

    def _seed_weeks(self, db, make_fin, closes):
        _seed_split_company(db, make_fin)
        for year, bps in ((2025, 2000.0), (2026, 2200.0)):
            db.add(make_fin(edinet_code=self.EC, year=year, period_end=date(year, 3, 31), issued_shares=1000.0,
                            bs_bps=bps, bs_total_equity=bps * 1000.0, pl_eps=100.0, dps=20.0, stock_price=200.0,
                            per=2.0, pbr=0.1, div_yield=10.0, market_cap=0.2))
        for (ws, td), close in zip((("2026-09-07", "2026-09-11"), ("2026-09-14", "2026-09-18"),
                                    ("2026-09-21", "2026-09-25"), ("2026-09-28", "2026-10-02")), closes):
            db.add(StockPriceWeekly(edinet_code=self.EC, week_start=ws, trade_date=td, close_last=close))
        db.commit()

    def test_step_before_the_ex_date_does_not_enter(self, db, make_fin, registered, caplog):
        """段差が権利落ち日の 1 週前（Yahoo が直前の数日だけ調整した・#1451）。前後 1 週だけ見ると直って見える。"""
        self._seed_weeks(db, make_fin, (4990.0, 4990.0, 1247.5, 1270.0))
        with caplog.at_level("WARNING", logger="collector"):
            rebuild_split_adjustment_factors(db)
        assert self._factors(db) == {}
        assert "登録表の分割 %s %s を入れなかった（step_off_ex_date）" % (self.EC, self.EX) in caplog.text

    @pytest.mark.parametrize("closes, want", [((1247.5, 1247.5, 1250.0, 1270.0), 4.0),     # 直した後
                                              ((4990.0, 4990.0, 1250.0, 1270.0), None)])  # 直す前
    def test_registered_step_date_is_where_the_price_is_judged(self, db, make_fin, registered, monkeypatch,
                                                                closes, want):
        """段差の日を登録すると、その日の前後で判定する。F の日付（権利落ち日）は動かない。"""
        monkeypatch.setattr(C, "REGISTERED_SPLIT_PRICE_STEPS", {(self.EC, self.EX): ("2026-09-22", "テスト")})
        self._seed_weeks(db, make_fin, closes)
        rebuild_split_adjustment_factors(db)
        assert self._factors(db) == ({2025: pytest.approx(want), 2026: pytest.approx(want)} if want else {})

    def test_company_without_annual_rows_is_silent(self, db, make_fin, registered, caplog):
        """F を掛ける行が無い社（通期行が無い）は、入れもせず警告も出さない。"""
        _seed_split_company(db, make_fin)
        with caplog.at_level("INFO", logger="collector"):
            rebuild_split_adjustment_factors(db)
        assert "登録表の分割" not in caplog.text

    def test_real_registry_is_well_formed(self):
        """実登録の形。日付は読める ISO・係数は 1 でない「過去の株価に掛ける向き」・根拠は空でない。"""
        for ec, splits in C.REGISTERED_SPLITS.items():
            assert ec not in C.SPINOFF_ADJUSTMENTS and ec not in C.WITHHELD_OFFICIAL_ADJUSTMENTS
            assert [d for d, _, _ in splits] == sorted({d for d, _, _ in splits})
            for ex_date, factor, reason in splits:
                assert date.fromisoformat(ex_date).isoformat() == ex_date
                # 1.5 倍より小さい分割は、週をまたぐ値動きと見分けられない（株価が直っているかを比で判定する）
                assert factor > 0 and max(factor, 1 / factor) >= 1.5 and reason
        assert [(d, f) for d, f, _ in C.REGISTERED_SPLITS["E04232"]] == [("2026-09-29", 0.25)]
        assert [(d, f) for d, f, _ in C.REGISTERED_SPLITS["E34221"]] == [("2025-11-27", 0.5)]

    def test_real_price_steps_are_well_formed(self):
        """段差の日は登録した分割にだけ付け、権利落ち日より前の 30 日以内（Yahoo が直前の数日だけ調整した範囲）。"""
        for (ec, ex_date), (step, reason) in C.REGISTERED_SPLIT_PRICE_STEPS.items():
            assert ex_date in {d for d, _, _ in C.REGISTERED_SPLITS.get(ec, ())} and reason
            gap = (date.fromisoformat(ex_date) - date.fromisoformat(step)).days
            assert 0 < gap <= 30
        assert C.registered_price_step("E34221", "2025-11-27") == "2025-11-20"
        assert C.registered_price_step("E04232", "2026-09-29") == "2026-09-29"

    def test_real_accepted_moves_are_well_formed(self):
        """判定から外す行は登録した分割にだけ付け、境目より前の読める日付・根拠は空でない（#1451）。"""
        for (ec, ex_date), moves in C.REGISTERED_SPLIT_ACCEPTED_MOVES.items():
            assert ex_date in {d for d, _, _ in C.REGISTERED_SPLITS.get(ec, ())} and moves
            for d, reason in moves.items():
                assert date.fromisoformat(d).isoformat() == d and d < C.registered_price_step(ec, ex_date) and reason


class TestPostPeriodReachesTheTable:
    """残した `C ÷ AdjC` が係数表まで届く（#1357）。"""
    AS_OF = "2026-09-09"

    def _seed(self, db, make_fin, ec="E00003"):
        for year, bps in ((2025, 2000.0), (2026, 2200.0)):
            db.add(make_fin(edinet_code=ec, year=year, period_end=date(year, 3, 31), issued_shares=1000.0,
                            bs_bps=bps, bs_total_equity=bps * 1000.0, pl_eps=100.0, dps=20.0, stock_price=200.0,
                            per=2.0, pbr=0.1, div_yield=10.0, market_cap=0.2))
        db.commit()

    def _store(self, db, ratios, as_of=None):
        import json

        from database import KEY_JQUANTS_PENDING_ADJ, upsert_setting
        upsert_setting(db, KEY_JQUANTS_PENDING_ADJ, json.dumps(
            {"version": 1, "as_of": as_of or self.AS_OF, "n_companies": 3700, "ratios": ratios}))

    def _price(self, db, close, ec="E00003"):
        from database import StockPriceDaily
        db.add(StockPriceDaily(edinet_code=ec, trade_date=self.AS_OF, close=close))
        db.commit()

    def _factors(self, db, ec="E00003"):
        return {r.year: r.factor for r in db.query(SplitAdjustmentFactor).filter_by(edinet_code=ec).all()}

    def test_stored_ratio_is_written_when_the_db_price_is_on_the_official_scale(self, db, make_fin, caplog):
        _seed_split_company(db, make_fin)
        self._seed(db, make_fin)
        self._price(db, 200.0)
        self._store(db, {"E00003": {"ratio": 10.0, "adj_close": 200.0}})
        with caplog.at_level("INFO", logger="collector"):
            rebuild_split_adjustment_factors(db)
        assert self._factors(db) == {2025: pytest.approx(10.0), 2026: pytest.approx(10.0)}
        assert "最新の通期より後" in caplog.text and "E00003×10" in caplog.text

    @pytest.mark.parametrize("close", [2000.0, None])
    def test_unrepaired_or_missing_price_is_not_corrected(self, db, make_fin, close):
        """DB の株価が分割前の単位のまま（修復待ち）か、その日の株価が無い社には入れない。"""
        _seed_split_company(db, make_fin)
        self._seed(db, make_fin)
        if close is not None:
            self._price(db, close)
        self._store(db, {"E00003": {"ratio": 10.0, "adj_close": 200.0}})
        rebuild_split_adjustment_factors(db)
        assert self._factors(db) == {}

    # ── 前の日の値で埋めた社（#1359） ──
    @pytest.mark.parametrize("on_day, on_as_of, kept", [(200.0, 2000.0, True), (2000.0, 200.0, False),
                                                        (None, 200.0, False)])
    def test_filled_company_is_checked_on_the_day_of_its_value(self, db, make_fin, on_day, on_as_of, kept):
        """株価の照合は、残した日でなく、その社の値の日の株価で行う。"""
        from database import StockPriceDaily
        _seed_split_company(db, make_fin)
        self._seed(db, make_fin)
        self._price(db, on_as_of)
        if on_day is not None:
            db.add(StockPriceDaily(edinet_code="E00003", trade_date="2026-09-08", close=on_day))
            db.commit()
        self._store(db, {"E00003": {"ratio": 10.0, "adj_close": 200.0, "price_date": "2026-09-08"}})
        rebuild_split_adjustment_factors(db)
        assert bool(self._factors(db)) is kept

    def test_each_company_is_checked_against_its_own_price_and_day(self, db, make_fin):
        """埋めた社と埋めていない社が混ざる晩も、社ごとに自分の値の日の自分の株価で照らす。"""
        from corporate_actions import load_pending_adjustments
        from database import StockPriceDaily
        for ec, day, close in (("E00003", "2026-09-08", 200.0), ("E00003", self.AS_OF, 999.0),
                               ("E00004", "2026-09-08", 999.0), ("E00004", self.AS_OF, 300.0),
                               ("E00005", "2026-09-08", 200.0), ("E00005", self.AS_OF, 999.0)):
            db.add(StockPriceDaily(edinet_code=ec, trade_date=day, close=close))
        db.commit()
        self._store(db, {"E00003": {"ratio": 10.0, "adj_close": 200.0, "price_date": "2026-09-08"},
                         "E00004": {"ratio": 2.0, "adj_close": 300.0},
                         "E00005": {"ratio": 3.0, "adj_close": 200.0}})
        pending = load_pending_adjustments(db)
        assert pending.as_of == self.AS_OF
        assert pending.ratios == {"E00003": 10.0, "E00004": 2.0} and pending.unverified == {"E00005": 3.0}

    @pytest.mark.parametrize("event_day", ["2026-09-09", "2026-09-29"])
    def test_split_is_counted_once_when_the_latest_day_has_no_trade(self, db, make_fin, event_day):
        """値の日と残した日の間の分割も、残した日より後の分割も、ちょうど 1 回だけ掛かる。"""
        from collector_prices import pending_adj_snapshot, record_pending_adj
        from database import StockPriceDaily
        _seed_split_company(db, make_fin)
        self._seed(db, make_fin)
        db.add(StockPriceDaily(edinet_code="E00003", trade_date="2026-09-08", close=200.0))
        if event_day <= self.AS_OF:           # 公式の期日は、残した日までしか届かない
            db.add(JQuantsAdjFactorEvent(edinet_code="E00003", event_date=event_day, adj_factor=0.1, jq_code="10030"))
        db.commit()
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("collector_prices.PENDING_ADJ_MIN_COMPANIES", 1)
            doc = pending_adj_snapshot([("2026-09-08", {"E00003": (2000.0, 200.0), "E00009": (5.0, 5.0)}),
                                        (self.AS_OF, {"E00009": (5.0, 5.0)})],
                                       load_jquants_adj_factor_events(db))
        assert record_pending_adj(db, doc)
        rebuild_split_adjustment_factors(db)
        assert self._factors(db) == {2025: pytest.approx(10.0), 2026: pytest.approx(10.0)}

    def test_nothing_stored_is_logged_as_a_warning(self, db, make_fin, caplog):
        _seed_split_company(db, make_fin)
        with caplog.at_level("WARNING", logger="collector"):
            rebuild_split_adjustment_factors(db)
        assert "1 件も入れていない" in caplog.text

    def test_stale_value_is_logged_as_a_warning(self, db, make_fin, caplog):
        _seed_split_company(db, make_fin)
        self._store(db, {}, as_of="2020-01-06")
        with caplog.at_level("WARNING", logger="collector"):
            rebuild_split_adjustment_factors(db)
        assert "2020-01-06" in caplog.text and "止まっている" in caplog.text

    def test_broken_value_raises_and_keeps_the_table(self, db, make_fin):
        """読めないことを「分割は無かった」と読まない。既存の表には触らない。"""
        from database import KEY_JQUANTS_PENDING_ADJ, upsert_setting
        _seed_split_company(db, make_fin)
        rebuild_split_adjustment_factors(db)
        before = db.query(SplitAdjustmentFactor).count()
        upsert_setting(db, KEY_JQUANTS_PENDING_ADJ, "{}")
        with pytest.raises(ValueError):
            rebuild_split_adjustment_factors(db)
        assert db.query(SplitAdjustmentFactor).count() == before > 0

    def test_post_period_alone_is_not_a_working_detector(self, db, make_fin):
        """検出が壊れた晩（検出 0 件）を、公式から足した行で「作れた」ことにしない。"""
        _seed_quiet_company(db, make_fin)
        self._seed(db, make_fin)
        self._price(db, 200.0)
        self._store(db, {"E00003": {"ratio": 10.0, "adj_close": 200.0}})
        with pytest.raises(RuntimeError):
            rebuild_split_adjustment_factors(db)
