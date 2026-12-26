"""企業イベント台帳（`corporate_actions.py`）の検出器のテスト — Issue #653・#746。

純関数だけを対象にし、**DB・ネットワーク・環境変数に一切触れない**。`database` を import すると
接続先解決が走るので、台帳の純関数ブロックが重い import をしていないこと自体もここで守る。
測定 CLI（`scripts/measure_split_valuation_bias.py`）専用の関数のテストは
`tests/test_measure_split_valuation_bias.py` にある。
"""
from __future__ import annotations

import math
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import corporate_actions as C  # noqa: E402


def row(year: int, shares, bps, *, eps=100.0, dps=10.0, price=1000.0,
        per=10.0, pbr=1.0, div_yield=1.0, market_cap=500.0, ec="E00001",
        period_end=None, equity=None) -> C.AnnualRow:
    return C.AnnualRow(
        edinet_code=ec, year=year,
        period_end=period_end or ("%d-03-31" % year),
        issued_shares=shares, bs_bps=bps, pl_eps=eps, dps=dps,
        stock_price=price, per=per, pbr=pbr, div_yield=div_yield, market_cap=market_cap,
        bs_total_equity=equity)


def ev(year, *, canonical=2.0, sh_ratio=2.0, kind="split", ec="E00001",
       prev_year=None, period_end=None, prev_period_end=None) -> C.ShareEvent:
    prev_year = prev_year if prev_year is not None else year - 1
    return C.ShareEvent(
        edinet_code=ec, year=year, prev_year=prev_year, gap_years=year - prev_year,
        period_end=period_end or ("%d-03-31" % year),
        prev_period_end=prev_period_end or ("%d-03-31" % prev_year),
        sh_ratio=sh_ratio, bps_ratio=sh_ratio, canonical=canonical,
        residual=1.0, kind=kind)


class TestDetectEvents:
    def test_clean_split_is_detected(self):
        """1:2 分割＝株数×2・bps÷2。これが検出の基本形。"""
        rows = [row(2020, 1000.0, 200.0), row(2021, 2000.0, 100.0)]
        events, stats = C.detect_events(rows)
        assert len(events) == 1
        e = events[0]
        assert e.kind == "split"
        assert e.canonical == pytest.approx(2.0)
        assert e.year == 2021 and e.prev_year == 2020 and e.gap_years == 1
        assert stats["n_events"] == 1 and stats["n_event_companies"] == 1

    def test_bps_only_move_is_not_an_event(self):
        """資産再評価で bps だけ動く。株数が動かないので候補ゲートに掛からない。"""
        rows = [row(2020, 1000.0, 200.0), row(2021, 1000.0, 100.0)]
        events, _ = C.detect_events(rows)
        assert events == []

    def test_share_issuance_is_rejected_by_cross_check(self):
        """時価発行増資: 株数 1.5 倍だが bps はほぼ動かない。

        偽陽性を止めているのは閾値ではなく bps 逆比の交差検証である、という中心の主張。
        """
        rows = [row(2020, 1000.0, 200.0), row(2021, 1500.0, 198.0)]
        events, stats = C.detect_events(rows)
        assert events == []
        assert stats["n_candidate_pairs"] == 1        # 候補にはなるが交差検証で落ちる

    def test_reverse_split(self):
        """1:20 併合。F < 1 になり per は過大＝割高に見える向きへ反転する。"""
        rows = [row(2020, 20000.0, 10.0), row(2021, 1000.0, 200.0)]
        events, _ = C.detect_events(rows)
        assert len(events) == 1
        assert events[0].kind == "reverse"
        assert events[0].canonical == pytest.approx(0.05)

    def test_composite_snaps_to_five_not_four(self):
        """実測の合成例 4.7891。5.0 へ寄り、4.0 は選ばれない。"""
        c, residual, kind = C.snap_to_canonical(4.7891)
        assert kind == "composite"
        assert c == pytest.approx(5.0)
        assert c != pytest.approx(4.0)
        assert residual == pytest.approx(4.7891 / 5.0)

    def test_unsnappable_ratio_is_not_rounded(self):
        """7.0 は最近傍 5.0 に対し残差 1.4＝合成としても寄らない。丸めずに別枠へ出す。"""
        c, residual, kind = C.snap_to_canonical(7.0)
        assert kind == "unsnapped"
        assert c is None
        assert residual == pytest.approx(7.0)

    @pytest.mark.parametrize("ec,y0,prev,y1,cur,expected", [
        # E03717 unbanked の 3:1 併合（2024-09-27・公式 AdjFactor 1/3・Yahoo 1:3）。値は DB の実値
        ("E03717", 2024, (30070543.0, 185.21, 13.17, 5569522000.0),
         2025, (10023514.0, 552.41, 23.63, 5752092000.0), 1 / 3),
        # E37831 INEST の 15:1 併合（2025-09-29・公式 1/15・Yahoo 1:15）
        ("E37831", 2025, (109596485.0, 30.42, 0.39, 4944000000.0),
         2026, (7306432.0, 458.87, 24.74, 5103000000.0), 1 / 15),
    ])
    def test_confirmed_reverse_splits_snap_to_added_ratios(self, ec, y0, prev, y1, cur, expected):
        """#669 で足した比。足す前は `unsnapped` で F に入らず、併合前の断面が補正されなかった。"""
        rows = [row(y0, prev[0], prev[1], eps=prev[2], equity=prev[3], ec=ec),
                row(y1, cur[0], cur[1], eps=cur[2], equity=cur[3], ec=ec)]
        events, _ = C.detect_events(rows)
        assert [(e.source, e.kind, e.canonical) for e in events] == [
            ("shares", "reverse", pytest.approx(expected))]
        assert C.cumulative_factors(rows, events)[(ec, y0)] == pytest.approx(expected)

    def test_real_one_to_fifteen_split_is_corrected(self):
        """E05698 UT グループの 1:15（2025-12-29・公式/Yahoo とも 15）。値は DB の実値。

        #669 では E05714 を巻き込むので 15 を足せず、2019〜2025 年の 7 行が未補正だった（#672）。
        """
        ec = "E05698"
        rows = [row(2025, 39860383.0, 741.37, eps=225.32, equity=36323000000.0, ec=ec),
                row(2026, 601193745.0, 44.26, eps=12.37, equity=32141000000.0, ec=ec)]
        events, _ = C.detect_events(rows)
        assert [(e.source, e.kind, e.canonical) for e in events] == [
            ("shares", "split", pytest.approx(15.0))]
        assert C.cumulative_factors(rows, events)[(ec, 2025)] == pytest.approx(15.0)
        assert 15.0 in C.CANONICAL_RATIOS

    def test_real_split_across_two_fiscal_years_is_fifteen_before_both(self):
        """E23634 アミタ HD。Yahoo は 5:1（2021-12-29）と 3:1（2022-09-29）。値は DB の実値。

        第2経路が 2021 年の bps の動きを拾い、翌年の株数比 15.0086 を倍率にする。5:1 と 3:1 は
        どちらも 2018〜2020 年の行より後なので、この 3 行の F=15 は分割の積と一致する
        （ADR-0055 決定4-7）。2021 年の行は bps が既に 5:1 後の基準で本来 F=3 だが、この形では
        拾えず F=1 のまま残る（限界として固定する）。
        """
        ec = "E23634"
        spec = [
            (2018, 1169424.0, 228.4, 20.78, 267051000.0),
            (2019, 1169424.0, 363.16, 139.03, 424609000.0),
            (2020, 1169424.0, 691.99, 332.43, 809085000.0),
            (2021, 1169424.0, 248.9, 108.25, 1455024000.0),
            (2022, 17551360.0, 113.69, 30.29, 2001050000.0),
            (2023, 17556360.0, 128.77, 17.57, 2266204000.0),
        ]
        rows = [row(y, sh, bps, eps=eps, equity=eq, ec=ec, period_end="%d-12-31" % y)
                for y, sh, bps, eps, eq in spec]
        events, _ = C.detect_events(rows, bps_path=True)
        assert [(e.source, e.year, e.kind, e.canonical) for e in events] == [
            ("bps", 2021, "split", pytest.approx(15.0))]
        f = C.cumulative_factors(rows, events)
        assert [f[(ec, y)] for y in (2018, 2019, 2020)] == [pytest.approx(15.0)] * 3
        assert f[(ec, 2021)] == 1.0

    def test_share_count_ratio_near_six_stays_composite_five(self):
        """E05426 みずほリースの翌年株数比 5.7682 は 1:5 分割（Yahoo 2024-03-28）＋増資。

        #669 は 1:6 を疑ったが本物の比は 5 で、今の composite 5.0 が正しい。6 は足さない。
        """
        c, residual, kind = C.snap_to_canonical(282666300.0 / 49004000.0)
        assert (c, kind) == (pytest.approx(5.0), "composite")
        assert residual == pytest.approx(5.7682 / 5.0, abs=1e-4)   # 増資の分（純資産 +21.7%）

    def test_gate_boundary_is_log_symmetric(self):
        """閾値は対数対称。予備クエリの `< 0.72` との差がここに出る。"""
        # 上側 1.4 ちょうどは通り、1.399 は通らない
        assert C.detect_events([row(2020, 1000.0, 140.0), row(2021, 1400.0, 100.0)])[0]
        assert C.detect_events([row(2020, 1000.0, 139.9), row(2021, 1399.0, 100.0)])[0] == []
        # 下側 0.716 は 0.72 より小さいが 1/1.4 = 0.7143 より大きい＝対称なら通らない
        assert C.detect_events([row(2020, 1000.0, 71.6), row(2021, 716.0, 100.0)])[0] == []
        # 0.71 は 1/1.4 を超えるので通る
        assert C.detect_events([row(2020, 1000.0, 71.0), row(2021, 710.0, 100.0)])[0]

    def test_missing_year_pairs_with_previous_available_row(self):
        rows = [row(2019, 1000.0, 200.0), row(2021, 2000.0, 100.0)]
        events, stats = C.detect_events(rows)
        assert len(events) == 1
        assert events[0].gap_years == 2
        assert stats["n_gap_years_ge2"] == 1

    def test_unusable_rows_are_skipped_and_counted(self):
        """欠損・ゼロ・負の bps。ゼロ除算も符号反転による幽霊イベントも起こさない。"""
        rows = [row(2019, 1000.0, 200.0), row(2020, None, 100.0),
                row(2021, 2000.0, 0.0), row(2022, 3000.0, -50.0)]
        events, stats = C.detect_events(rows)
        assert events == []
        assert stats["skipped"]["missing_shares"] == 1
        assert stats["skipped"]["missing_bps"] == 1
        assert stats["skipped"]["negative_bps"] == 1


class TestListingGap:
    """上場廃止をまたいで別の実体の行が隣り合うペアを比べない — Issue #672（ADR-0055 決定4-7）。"""

    COVER = "2019-07-29"   # 週次株価表全体の開始日（2026-09-14 の実測）

    # E05714 ソニーフィナンシャルグループの実値。2020-03-31 は旧ソニーフィナンシャルHD（2020 年に
    # 上場廃止）、2026-03-31 は 2025-09-29 に再上場した新社。週次の系列開始も 2025-09-29。
    SONY_FG = [(2019, 435062983.0, 1505.2, 142.69, 656846000000.0),
               (2020, 435087405.0, 1584.9, 171.09, 691978000000.0),
               (2026, 6770358214.0, 93.74, 7.96, 629284000000.0)]

    def _sony(self):
        return [row(y, sh, bps, eps=eps, equity=eq, ec="E05714")
                for y, sh, bps, eps, eq in self.SONY_FG]

    def _series(self, **kw):
        """`price_series` の写像。値は開始日の文字列か `(開始日, 空白の列)`。

        週次株価表全体の開始日は各社の最初の週の最小値から取るので、開始日から系列を持つ社を1社置く。
        """
        out = {"E99999": (self.COVER, ())}
        for ec, v in kw.items():
            out[ec] = (v, ()) if isinstance(v, str) else v
        return out

    def _after_cover(self, days):
        return (date.fromisoformat(self.COVER) + timedelta(days=days)).isoformat()

    def _n_rejected(self, rows, series):
        ps = self._series() if series is None else self._series(E00001=series)
        events, stats = C.detect_events(rows, price_series=ps)
        assert len(events) + stats["listing_gap"]["n_rejected"] == 1   # どちらか一方にだけ入る
        return stats["listing_gap"]["n_rejected"]

    def test_without_price_series_the_fifteen_takes_the_relisted_pair(self):
        """判定が要る理由: 系列を渡さないと、株数比 15.56 が composite 15 で F=15 になる。"""
        rows = self._sony()
        events, stats = C.detect_events(rows)
        assert [(e.year, e.kind, e.canonical) for e in events] == [
            (2026, "composite", pytest.approx(15.0))]
        assert C.cumulative_factors(rows, events)[("E05714", 2020)] == pytest.approx(15.0)
        assert stats["listing_gap"]["enabled"] is False

    def test_relisted_company_pair_is_not_compared(self):
        rows = self._sony()
        events, stats = C.detect_events(rows, price_series=self._series(E05714="2025-09-29"))
        assert events == []
        lg = stats["listing_gap"]
        assert lg["enabled"] and lg["n_rejected"] == 1 and lg["coverage_start"] == self.COVER
        r = lg["rejected"][0]
        assert (r["edinet_code"], r["prev_year"], r["year"]) == ("E05714", 2020, 2026)
        assert (r["no_price_after"], r["price_back"]) == (None, "2025-09-29")
        assert r["sh_ratio"] == pytest.approx(15.5609, abs=1e-4)
        assert C.cumulative_factors(rows, events)[("E05714", 2020)] == 1.0

    def test_hole_inside_the_series_is_a_listing_gap_too(self):
        """E03530 SBI新生銀行の実値。2023 年に上場廃止し 2025 年に再上場、旧社の価格が表に残る形。

        週次は 2023-09-25 の次が 2025-11-17（784 日）。このペアは交差検証（株数 x4.3676 に対し
        bps 逆比 x3.4118）で落ちるので今もイベントにはならないが、判定は系列の開始だけでなく
        途中の空白でも効くこと。
        """
        ec = "E03530"
        rows = [row(2023, 205034689.0, 4712.33, eps=209.47, equity=966506000000.0, ec=ec),
                row(2026, 895500000.0, 1381.19, eps=137.66, equity=1233041000000.0, ec=ec)]
        series = self._series(E03530=(self.COVER, (("2023-09-25", "2025-11-17"),)))
        events, stats = C.detect_events(rows, price_series=series)
        assert events == []
        r = stats["listing_gap"]["rejected"][0]
        assert (r["prev_year"], r["year"], r["no_price_after"], r["price_back"]) == (
            2023, 2026, "2023-09-25", "2025-11-17")

    def test_internal_hole_suppresses_a_split_shaped_pair(self):
        rows = [row(2020, 1000.0, 200.0), row(2023, 2000.0, 100.0)]
        assert self._n_rejected(rows, (self.COVER, (("2020-09-28", "2022-10-03"),))) == 1

    def test_internal_hole_resuming_after_the_current_period_says_nothing(self):
        rows = [row(2020, 1000.0, 200.0), row(2023, 2000.0, 100.0)]
        assert self._n_rejected(rows, (self.COVER, (("2021-09-27", "2023-05-01"),))) == 0

    def test_only_the_part_of_the_hole_inside_the_pair_counts(self):
        """空白の大半が前期末より前なら、ペアの期間の中の価格の無い長さは短い。"""
        rows = [row(2021, 1000.0, 200.0), row(2023, 2000.0, 100.0)]
        # 空白 2019-10-07 -> 2022-03-30 のうち前期末 2021-03-31 より後は 364 日
        assert self._n_rejected(rows, (self.COVER, (("2019-10-07", "2022-03-30"),))) == 0
        # 前期末から 365 日で戻る
        assert self._n_rejected(rows, (self.COVER, (("2019-10-07", "2022-03-31"),))) == 1

    def test_date_objects_are_accepted(self):
        """係数表の経路は ORM から `datetime.date` を渡し、CLI は ISO 文字列を渡す。"""
        rows = [r._replace(period_end=date.fromisoformat(r.period_end)) for r in self._sony()]
        events, stats = C.detect_events(rows, price_series=self._series(E05714="2025-09-29"))
        assert events == [] and stats["listing_gap"]["n_rejected"] == 1

    def test_one_year_gap_is_never_a_listing_gap(self):
        """決算期変更で期末が 15 か月離れ、系列がその途中で始まっても gap_years 1 なら比べる。"""
        rows = [row(2020, 1000.0, 200.0, period_end="2019-12-31"),
                row(2021, 2000.0, 100.0, period_end="2021-03-31")]
        assert self._n_rejected(rows, "2021-01-05") == 0     # 空白は 371 日

    def test_series_from_the_start_of_the_table_is_not_a_gap(self):
        """欠損年があっても、系列が表の開始から途切れずに続いていれば同じ実体（XBRL の取りこぼし等）。"""
        rows = [row(2019, 1000.0, 200.0), row(2021, 2000.0, 100.0)]
        assert self._n_rejected(rows, self.COVER) == 0

    def test_company_without_series_is_not_judged(self):
        """週次を持たない社（上場廃止で価格が消えた社など）は判定できないので今日どおり比べる。"""
        rows = [row(2019, 1000.0, 200.0), row(2021, 2000.0, 100.0)]
        assert self._n_rejected(rows, None) == 0

    def test_series_starting_after_the_current_period_says_nothing(self):
        rows = [row(2020, 1000.0, 200.0), row(2022, 2000.0, 100.0)]
        assert self._n_rejected(rows, "2022-05-01") == 0

    def test_hole_boundary_is_365_days(self):
        rows = [row(2020, 1000.0, 200.0), row(2022, 2000.0, 100.0)]
        assert self._n_rejected(rows, "2021-03-30") == 0     # 前期末 2020-03-31 から 364 日
        assert self._n_rejected(rows, "2021-03-31") == 1     # 365 日

    def test_hole_is_measured_from_the_start_of_the_table(self):
        """前期末が表の開始より前なら、その間はどの社にも価格が無いので空白に数えない。"""
        rows = [row(2018, 1000.0, 200.0), row(2021, 2000.0, 100.0)]
        assert self._n_rejected(rows, self._after_cover(364)) == 0
        assert self._n_rejected(rows, self._after_cover(365)) == 1

    def test_bps_path_does_not_borrow_the_next_row_across_a_listing_gap(self):
        """第2経路の翌年先読みも、(当年, 翌年) が別実体のペアなら翌年の行として使わない。"""
        rows = [row(2020, 1000.0, 200.0, eps=100.0), row(2021, 1000.0, 100.0, eps=50.0),
                row(2024, 2000.0, 80.0, eps=40.0)]
        base, _ = C.detect_events(rows, bps_path=True)
        assert [(e.source, e.year, e.canonical) for e in base] == [("bps", 2021, 2.0)]

        events, stats = C.detect_events(rows, bps_path=True,
                                        price_series=self._series(E00001="2023-06-01"))
        assert events == []
        assert stats["listing_gap"]["n_rejected"] == 1        # 2021 -> 2024 のペア
        assert stats["listing_gap"]["n_lagged"] == 1          # 2020 -> 2021 の先読み
        assert stats["bps_path"]["rejected"]["no_lagged_row"] == 1


class TestBpsPath:
    """第2経路（`bs_bps` 候補ゲート x `pl_eps` 交差検証）— Issue #656 / #659。

    検体は E03137 しまむらの `financial_records` 実値をそのまま写した（2026-09-12・
    接続先 local）。**推測で書いた検体は「本物を読めないこと」を検出できない。**

        year | issued_shares | bs_bps   | pl_eps
        2023 |    36,913,299 | 11973.98 | 1034.57
        2024 |    36,913,299 |  6413.61 |  545.35
        2025 |    73,826,598 |  6815.66 |  569.83
        2026 |    73,826,598 |  2353.09 |  202.36

    株数は 2025 に x2 されるが、1 株指標は 2024（→1:2）と 2026（→1:3）に動く。
    つまり**株数と 1 株指標が 1 年ずれて報告されている**ので、第1経路は 2025 の候補を
    交差検証で落とし（bps は下がるどころか上がっている）、2024 と 2026 は候補にすら上がらない。

    **倍率は翌年の株数比から取る**（#659）。2024 のイベントは 2025 の株数 x2.0000 が倍率になる。
    2026 のイベントは 2027 の行がまだ無いので**採らない**——bps 比 2.8965 をスナップすれば
    3.0 が出るが、bps は内部留保でも動くため「何倍か」の根拠にならない。
    """

    SHIMAMURA = (
        (2023, 36913299.0, 11973.98, 1034.57),
        (2024, 36913299.0, 6413.61, 545.35),
        (2025, 73826598.0, 6815.66, 569.83),
        (2026, 73826598.0, 2353.09, 202.36),
    )

    def _rows(self):
        return [row(y, sh, bps, eps=eps, ec="E03137") for y, sh, bps, eps in self.SHIMAMURA]

    def test_shares_path_alone_finds_nothing(self):
        """#656 が報告した取りこぼしそのもの。第2経路が無ければ 1 件も立たない。"""
        assert C.detect_events(self._rows(), bps_path=False)[0] == []

    def test_bps_path_finds_the_split_with_a_third_signal(self):
        """翌年の株数が裏を取れる 2024 だけが立つ。2026 は第3信号が無いので採らない。"""
        events, stats = C.detect_events(self._rows(), bps_path=True)
        assert [(e.year, e.canonical) for e in events] == [(2024, pytest.approx(2.0))]
        assert events[0].source == "bps"
        assert stats["n_events_by_source"] == {"bps": 1}
        assert stats["bps_path"]["n_events"] == 1
        assert stats["bps_path"]["rejected"]["no_lagged_row"] == 1

    def test_magnitude_comes_from_the_lagged_shares_not_from_bps(self):
        """**倍率の出どころが `bs_bps` から翌年の `issued_shares` へ移ったこと**（#659）。

        bps 比 1.8670 をスナップすると残差 0.9335 の `composite` になり、値としては 2.0 に
        寄るが、これは「たまたま同じ定番比へ落ちた」だけである（実測では 1.7032 が 1.5 へ
        落ちて公式 2.0 を外す）。ここでは倍率が翌年の株数比 2.0000 ちょうどから決まるので
        `kind` は `split`・残差は 1.0 になる。bps 比と株数比は観測値のまま残す。
        """
        e = [e for e in C.detect_events(self._rows(), bps_path=True)[0] if e.year == 2024][0]
        assert e.lagged_sh_ratio == pytest.approx(2.0)
        assert e.kind == "split"
        assert e.residual == pytest.approx(1.0)
        assert e.bps_ratio == pytest.approx(1.8670, abs=1e-4)
        # 株数比は捏造せず観測値のまま残す（あとから「当年は株数が動いていない」が読める）
        assert e.sh_ratio == pytest.approx(1.0)

    def test_a_half_ratio_snaps_to_the_lagged_shares_answer(self):
        """#659 の表そのもの。bps 比 1.7036 だけ見ると 1.5 へ落ちるが、公式は 2.0。

        翌年の株数比を倍率にすれば 2.0 が出る。**bps 比は「分割があった」は言えるが
        「何倍か」を決められない**、という本 issue の主張を固定する。
        """
        rows = [row(2020, 1000.0, 100.0, eps=10.0),
                row(2021, 1000.0, 58.7, eps=5.87),
                row(2022, 2000.0, 58.7, eps=5.87)]
        # bps 比だけを見たときのスナップ先（＝#659 が直した誤り）を先に押さえておく
        assert C.snap_to_canonical(100.0 / 58.7)[0] == pytest.approx(1.5)
        events, _ = C.detect_events(rows, bps_path=True)
        assert [(e.year, e.canonical, e.source) for e in events] == [(2021, 2.0, "bps")]

    def test_cumulative_factor_is_the_product_of_later_events(self):
        """F は**その行より後**のイベントの積。立つのは 2024 の 1 件だけ。

        2026 の 1:3 は第3信号が無いので今回は入らない。**係数表は毎晩全置換**なので、
        2027 の決算が提出されて株数が x3 になった時点で自動的に F へ入る（#659）。
        """
        rows = self._rows()
        f = C.cumulative_factors(rows, C.detect_events(rows, bps_path=True)[0])
        assert f[("E03137", 2023)] == pytest.approx(2.0)
        assert f[("E03137", 2024)] == pytest.approx(1.0)
        assert f[("E03137", 2025)] == pytest.approx(1.0)
        assert f[("E03137", 2026)] == pytest.approx(1.0)

    def test_impairment_is_rejected_by_the_eps_cross_check(self):
        """bps だけが半分になる（減損・資産再評価）。eps が追随しないので立たない。"""
        rows = [row(2020, 1000.0, 200.0, eps=100.0), row(2021, 1000.0, 100.0, eps=100.0)]
        events, stats = C.detect_events(rows, bps_path=True)
        assert events == []
        assert stats["bps_path"]["rejected"]["eps_mismatch"] == 1

    @pytest.mark.parametrize("eps_prev,eps_cur", [(100.0, -50.0), (-100.0, -50.0),
                                                  (100.0, 0.0), (None, 50.0), (100.0, None)])
    def test_non_positive_eps_is_rejected(self, eps_prev, eps_cur):
        """赤字・ゼロ・欠損の年は比の意味が壊れる。赤字幅の増減が分割比に化ける。"""
        rows = [row(2020, 1000.0, 200.0, eps=eps_prev), row(2021, 1000.0, 100.0, eps=eps_cur)]
        events, stats = C.detect_events(rows, bps_path=True)
        assert events == []
        assert stats["bps_path"]["rejected"]["eps_sign"] == 1

    def test_latest_year_event_is_not_taken(self):
        """翌年の決算がまだ提出されていない年は倍率の出どころが無い。採らずに次回へ送る。"""
        rows = [row(2020, 1000.0, 200.0, eps=20.0), row(2021, 1000.0, 100.0, eps=10.0)]
        events, stats = C.detect_events(rows, bps_path=True)
        assert events == []
        assert stats["bps_path"]["rejected"]["no_lagged_row"] == 1

    def test_flat_lagged_shares_is_rejected(self):
        """翌年も株数が動かない。1 株指標だけが動いた理由を分割と言い切れない。"""
        rows = [row(2020, 1000.0, 200.0, eps=20.0), row(2021, 1000.0, 100.0, eps=10.0),
                row(2022, 1000.0, 100.0, eps=10.0)]
        events, stats = C.detect_events(rows, bps_path=True)
        assert events == []
        assert stats["bps_path"]["rejected"]["lagged_flat"] == 1

    def test_opposite_direction_lagged_shares_is_rejected(self):
        """bps は分割方向・翌年の株数は併合方向。同じ事象ではないので採らない。"""
        rows = [row(2020, 1000.0, 200.0, eps=20.0), row(2021, 1000.0, 100.0, eps=10.0),
                row(2022, 100.0, 100.0, eps=10.0)]
        events, stats = C.detect_events(rows, bps_path=True)
        assert events == []
        assert stats["bps_path"]["rejected"]["lagged_direction"] == 1

    def test_unsnappable_lagged_ratio_is_not_rounded(self):
        """どの定番比にも合成としても寄らない比は捨てる（第1経路と同じ扱い）。"""
        rows = [row(2020, 1000.0, 700.0, eps=70.0), row(2021, 1000.0, 100.0, eps=10.0),
                row(2022, 7000.0, 100.0, eps=10.0)]
        events, stats = C.detect_events(rows, bps_path=True)
        assert events == []
        assert stats["bps_path"]["rejected"]["lagged_unsnapped"] == 1

    def test_clean_split_is_not_counted_twice(self):
        """株数も bps も同じ年に動く普通の分割。両経路が拾うが 1 件へ畳む。"""
        rows = [row(2020, 1000.0, 200.0, eps=20.0), row(2021, 2000.0, 100.0, eps=10.0)]
        events, stats = C.detect_events(rows, bps_path=True)
        assert len(events) == 1
        assert events[0].source == "shares"       # 株数の方が基準として素直
        assert stats["bps_path"]["rejected"]["dup_with_shares"] == 1
        # 畳み損ねると F が比の二乗（4.0）になる。そこが実害。
        assert C.cumulative_factors(rows, events)[("E00001", 2020)] == pytest.approx(2.0)

    def test_lagged_move_already_taken_by_the_shares_path_is_folded(self):
        """**同じ株数の動きを2回数えない**（#659）。

        2021 で bps だけが半分になり、2022 で株数 x2 と bps 半減が揃う。株数の動きは
        1 回しか起きていないのに、bps 経路が 2021 の倍率として同じ動きを使い、第1経路が
        2022 のイベントとして採ると、F が比の二乗（4.0）になる。第1経路を残す側へ畳む。
        """
        rows = [row(2020, 1000.0, 200.0, eps=20.0), row(2021, 1000.0, 100.0, eps=10.0),
                row(2022, 2000.0, 50.0, eps=5.0)]
        events, stats = C.detect_events(rows, bps_path=True)
        assert [(e.year, e.source) for e in events] == [(2022, "shares")]
        assert stats["bps_path"]["rejected"]["dup_lagged_with_shares"] == 1
        assert C.cumulative_factors(rows, events)[("E00001", 2020)] == pytest.approx(2.0)

    def test_disabled_path_reproduces_the_previous_behaviour(self):
        """`bps_path=False` は #655 までの検出と 1 件も違わないこと。"""
        rows = [row(2020, 1000.0, 200.0, eps=20.0), row(2021, 2000.0, 100.0, eps=10.0),
                row(2022, 2000.0, 50.0, eps=5.0), row(2023, 4000.0, 50.0, eps=5.0)]
        off, off_stats = C.detect_events(rows, bps_path=False)
        assert [(e.year, e.canonical, e.source) for e in off] == [(2021, 2.0, "shares")]
        assert off_stats["bps_path"]["enabled"] is False
        assert off_stats["bps_path"]["n_events"] == 0
        # 第2経路を入れると 2022 の分割（株数は 2023 に追随）が増える
        on, _ = C.detect_events(rows, bps_path=True)
        assert [(e.year, e.source) for e in on] == [(2021, "shares"), (2022, "bps")]

    def test_reverse_split_via_bps(self):
        """1:10 併合（株数は翌年に追随）。bps と eps が 10 倍になり canonical は 0.1。"""
        rows = [row(2020, 1000.0, 100.0, eps=10.0), row(2021, 1000.0, 1000.0, eps=100.0),
                row(2022, 100.0, 1000.0, eps=100.0)]
        events, _ = C.detect_events(rows, bps_path=True)
        assert len(events) == 1
        assert events[0].canonical == pytest.approx(0.1)
        assert events[0].kind == "reverse" and events[0].source == "bps"
        assert events[0].lagged_sh_ratio == pytest.approx(0.1)


class TestOfficialMagnitude:
    """翌年の行が無い第2経路の倍率を公式 `AdjFactor` から取る — Issue #661。

    公式の値は DB に残したもの（`jquants_adj_factor_events`）を呼び出し側が渡す。検出器は
    純関数のままで、**渡されなければ #659 と1件も違わない**。
    """

    # 最新年（2021）に bps / eps が半分・株数は据え置き・翌年の行は無い。窓は
    # (2020-03-31 - 45日, 2021-03-31 + 45日] = (2020-02-15, 2021-05-15]。
    ROWS = (
        (2020, 1000.0, 200.0, 20.0),
        (2021, 1000.0, 100.0, 10.0),
    )

    def _rows(self, ec="E00001"):
        return [row(y, sh, bps, eps=eps, ec=ec) for y, sh, bps, eps in self.ROWS]

    def test_official_event_in_the_window_fills_the_magnitude(self):
        events, stats = C.detect_events(self._rows(), bps_path=True,
                                        official_events={"E00001": [("2020-10-01", 0.5)]})
        assert [(e.year, e.canonical, e.kind, e.source) for e in events] == [
            (2021, pytest.approx(2.0), "split", "bps")]
        e = events[0]
        assert e.official_ratio == pytest.approx(2.0)
        assert e.lagged_sh_ratio is None
        # 観測値は捏造せずそのまま残す
        assert e.sh_ratio == pytest.approx(1.0) and e.bps_ratio == pytest.approx(2.0)
        assert stats["bps_path"]["magnitude_source"] == {"lagged_shares": 0, "official": 1}
        assert stats["bps_path"]["awaiting_magnitude"] == []
        assert "no_lagged_row" not in stats["bps_path"]["rejected"]

    @pytest.mark.parametrize("official", [
        {},                                         # 取り込み前・その晩に取れなかった
        {"E00001": []},
        {"E09999": [("2020-10-01", 0.5)]},          # 別の社のイベント
        {"E00001": [("2020-02-15", 0.5)]},          # 窓の左端は開区間
        {"E00001": [("2021-05-16", 0.5)]},          # 窓の右端より後
    ])
    def test_no_official_event_in_the_window_is_not_taken(self, official):
        """**行が無いことを「分割は無かった」とも「倍率は1」とも読まない**。今日までどおり採らず、
        倍率待ちとして残す＝公式が落ちた晩も補正が誤るのではなく採らない側へ倒れる。"""
        events, stats = C.detect_events(self._rows(), bps_path=True, official_events=official)
        assert events == []
        assert stats["bps_path"]["rejected"]["no_lagged_row"] == 1
        # どちらの交差検証で認めたか・整合度（純資産が無いので None）も残る（#751）
        assert stats["bps_path"]["awaiting_magnitude"] == [{
            "edinet_code": "E00001", "year": 2021, "prev_period_end": "2020-03-31",
            "period_end": "2021-03-31", "bps_ratio": pytest.approx(2.0),
            "cross_check": "eps", "consistency": None}]

    def test_none_and_empty_mapping_reproduce_the_previous_behaviour(self):
        """`official_events=None`（測定器の CLI）と `{}`（表が空の夜）は #659 と完全に一致する。"""
        rows = TestBpsPath()._rows()
        base, base_stats = C.detect_events(rows, bps_path=True)
        for official in (None, {}):
            events, stats = C.detect_events(rows, bps_path=True, official_events=official)
            assert events == base
            assert stats["bps_path"]["rejected"] == base_stats["bps_path"]["rejected"]
        assert base_stats["bps_path"]["official"]["enabled"] is False

    def test_flat_official_ratio_is_rejected(self):
        """公式は 1:1.1 しか動いていない。bps の半減を説明しないので採らない。"""
        events, stats = C.detect_events(
            self._rows(), bps_path=True,
            official_events={"E00001": [("2020-10-01", 1.0 / 1.1)]})
        assert events == []
        assert stats["bps_path"]["rejected"]["official_flat"] == 1
        assert stats["bps_path"]["awaiting_magnitude"] == []

    def test_opposite_direction_official_ratio_is_rejected(self):
        """bps は分割方向・公式は併合方向（別の社の値が付いた等）。同じ事象ではない。"""
        events, stats = C.detect_events(
            self._rows(), bps_path=True, official_events={"E00001": [("2020-10-01", 2.0)]})
        assert events == []
        assert stats["bps_path"]["rejected"]["official_direction"] == 1

    @pytest.mark.parametrize("prev_pe,cur_pe,adj_factors,expected", [
        # E38205 の実値（1:6 が1件）。定番比の表に 6 は無く、丸めると 5（composite）へ寄る
        ("2024-06-30", "2025-06-30", [("2025-06-27", 1.0 / 6.0)], 6.0),
        # E38979 の実値（1:2 と 1:3 が同じ窓 (2024-05-16, 2025-08-14] に2件・積 6）
        ("2024-06-30", "2025-06-30", [("2024-12-27", 0.5), ("2025-06-27", 1.0 / 3.0)], 6.0),
        # E02128 の実値（1:7）。丸めると残差 1.4 で unsnapped になり採られない
        ("2025-03-31", "2026-03-31", [("2025-09-29", 1.0 / 7.0)], 7.0),
    ])
    def test_official_ratio_is_used_as_is_without_snapping(self, prev_pe, cur_pe,
                                                           adj_factors, expected):
        """**公式の比は定番比へ丸めない**（#661・2026-09-13 実測で判明）。丸めは株数比に増資の分が
        混ざるのを切り離す仕組みで、`AdjFactor` は株価の遡及調整に使われた係数そのものである。"""
        # 日付の実値は取り込んだ `jquants_adj_factor_events`。株数・bps は形だけ（bps 比 = 0.9F）
        y0, y1 = int(prev_pe[:4]), int(cur_pe[:4])
        rows = [row(y0, 1000.0, 100.0 * expected * 0.9, eps=10.0 * expected * 0.9,
                    period_end=prev_pe),
                row(y1, 1000.0, 100.0, eps=10.0, period_end=cur_pe)]
        assert C.snap_to_canonical(expected)[0] != expected   # 丸めると真の比から外れる、を先に押さえる
        events, _ = C.detect_events(rows, bps_path=True, official_events={"E00001": adj_factors})
        assert [(e.canonical, e.kind, e.residual) for e in events] == [
            (pytest.approx(expected), "split", 1.0)]
        assert C.cumulative_factors(rows, events)[("E00001", y0)] == pytest.approx(expected)

    def test_several_official_events_in_the_window_multiply(self):
        """同じ窓に 1:2 が2回ある。株数比は積の 4.0（`match_event` と同じ定義）。"""
        rows = [row(2020, 1000.0, 400.0, eps=40.0), row(2021, 1000.0, 100.0, eps=10.0)]
        events, _ = C.detect_events(
            rows, bps_path=True,
            official_events={"E00001": [("2020-06-01", 0.5), ("2020-12-01", 0.5)]})
        assert [(e.canonical, e.official_ratio) for e in events] == [
            (pytest.approx(4.0), pytest.approx(4.0))]

    def test_lagged_shares_win_and_disagreement_is_only_counted(self):
        """翌年の株数があるペアは公式を倍率に使わない。**食い違っても同じイベントのまま**、
        交差検証の件数と中身だけが変わる（既存の係数表を公式で動かさない）。"""
        rows = TestBpsPath()._rows()
        base, _ = C.detect_events(rows, bps_path=True)
        # 2024 のイベント（翌年の株数 x2）の窓 (2023-02-14, 2024-05-15] に公式 1:3 を置く
        events, stats = C.detect_events(rows, bps_path=True,
                                        official_events={"E03137": [("2023-10-01", 1.0 / 3.0)]})
        assert events == base
        cc = stats["bps_path"]["official"]["crosscheck"]
        assert (cc["agree"], cc["disagree"]) == (0, 1)
        assert cc["disagreements"][0]["edinet_code"] == "E03137"
        assert cc["disagreements"][0]["year"] == 2024
        assert cc["disagreements"][0]["official"] == pytest.approx(3.0)

    def test_agreeing_official_event_is_counted_as_agree(self):
        rows = TestBpsPath()._rows()
        _, stats = C.detect_events(rows, bps_path=True,
                                   official_events={"E03137": [("2023-10-01", 0.5)]})
        cc = stats["bps_path"]["official"]["crosscheck"]
        assert (cc["agree"], cc["disagree"], cc["disagreements"]) == (1, 0, [])

    def test_latest_year_official_event_reaches_the_cumulative_factor(self):
        """しまむら型の 2026（翌年の行が無い 1:3）が公式で埋まると、2025 以前の F に掛かる。

        公式イベントは E03137 の `jquants_adj_factor_events` 実値（2026-09-13 取り込み・
        `2026-02-19` の `AdjFactor` 1/3）。2024 のイベントは翌年の株数で決まったままで、
        公式を渡しても変わらない。
        """
        rows = TestBpsPath()._rows()
        events, stats = C.detect_events(rows, bps_path=True,
                                        official_events={"E03137": [("2026-02-19", 1.0 / 3.0)]})
        assert [(e.year, e.canonical) for e in events] == [
            (2024, pytest.approx(2.0)), (2026, pytest.approx(3.0))]
        assert stats["bps_path"]["magnitude_source"] == {"lagged_shares": 1, "official": 1}
        f = C.cumulative_factors(rows, events)
        assert f[("E03137", 2023)] == pytest.approx(6.0)
        assert f[("E03137", 2024)] == pytest.approx(3.0)
        assert f[("E03137", 2025)] == pytest.approx(3.0)
        assert f[("E03137", 2026)] == pytest.approx(1.0)

    def test_shares_path_is_untouched_by_official_events(self):
        """公式のバーを受け取った区間が無ければ、第1経路の倍率は公式が食い違っても変えない（決定4-16 の C）。"""
        rows = [row(2020, 1000.0, 200.0), row(2021, 2000.0, 100.0)]
        base, _ = C.detect_events(rows)
        events, _ = C.detect_events(rows, official_events={"E00001": [("2020-10-01", 0.2)]})
        assert events == base


def real_rows(ec, table):
    """`(year, period_end, issued_shares, bs_bps, pl_eps, bs_total_equity)` の実値の表を行へ直す。"""
    return [row(y, sh, bps, eps=eps, ec=ec, period_end=pe, equity=eq)
            for y, pe, sh, bps, eps, eq in table]


class TestConsistencyCrossCheck:
    """第2経路の整合度照合 — Issue #751・ADR-0055 決定4-10。

    期末後分割（期末日の後・決算書の提出前に効力が生じた分割）では、その期の EPS / BPS は分割後の
    株数で書き直されるが、発行済株式数は分割前のまま残る。EPS 照合は利益の伸びと打ち消し合うと
    分割比に届かないので、純資産総額から逆算した株数と発行済株式数の比の年次変化（整合度）でも
    存在を認める。**倍率は今までどおり翌年の株数か公式から取り、整合度と一致するときだけ採る。**

    検体はすべて `financial_records` の実値（2026-09-26・接続先 local）。
    """

    # E02086（6676 バッファロー）。2026-04-01 効力の 1:2 分割で、2026 行の bps / eps は分割後の基準、
    # 株数は自己株消却で 15.3M → 12.0M に減っただけ。bps 比 1.6312 に対し eps 比 1.2003
    # （分割前の基準の EPS は +67%）で EPS 照合に落ちる。整合度は 1.9857。
    BUFFALO = (
        (2019, "2019-03-31", 22237873.0, 2779.07, 187.98, 54767000000.0),
        (2020, "2020-03-31", 22237873.0, 2887.36, 173.61, 48260000000.0),
        (2021, "2021-03-31", 22237873.0, 3277.94, 402.08, 52193000000.0),
        (2022, "2022-03-31", 17937873.0, 3739.64, 584.32, 63123000000.0),
        (2023, "2023-03-31", 16937873.0, 3705.7, 181.23, 62463000000.0),
        (2024, "2024-03-31", 16937873.0, 3826.71, 179.66, 63922000000.0),
        (2025, "2025-03-31", 15300000.0, 2961.91, 383.99, 45037000000.0),
        (2026, "2026-03-31", 12000000.0, 1815.81, 319.92, 43000000000.0),
    )
    # E02086 の公式 AdjFactor（1:2・権利落ち 2026-03-30）。Yahoo の split 2026-03-30 と同じ日。
    BUFFALO_OFFICIAL = {"E02086": [("2026-03-30", 0.5)]}

    # E03186。2022 と 2023 の 1 株指標が続けて分割後の基準に書き直され、株数はそれぞれ翌年に x2・x4。
    # 2022 は整合度 2.001・翌年の株数 2.0 で一致する。2023 は前の年の分割に株数が追いついた分（2 倍）が
    # 打ち消して 1.997 に見えるが、掛け戻すと 3.994 で翌年の株数 4.0 と合う（#1447）。週次の株価も 8 倍・4 倍で
    # 整数の円に戻る（＝本当に 2 回分割している）。
    SUCCESSIVE = (
        (2021, "2021-03-31", 1136854.0, 2457.9, 189.7, 2712046000.0),
        (2022, "2022-03-31", 1136854.0, 1172.12, 121.23, 2588085000.0),
        (2023, "2023-03-31", 2273708.0, 327.37, 40.66, 2886876000.0),
        (2024, "2024-03-31", 9094832.0, 368.23, 52.56, 3238712000.0),
        (2025, "2025-03-31", 9094832.0, 390.6, 39.44, 3425948000.0),
    )

    # E02794。2023 は赤字（eps -266.53）で EPS 照合は符号で落ちる。整合度 9.998・翌年の株数 10.0。
    LOSS_YEAR = (
        (2022, "2022-12-20", 512070.0, 8842.7, -12.07, 4501562000.0),
        (2023, "2023-12-20", 512070.0, 8732.07, -266.53, 4443821000.0),
        (2024, "2024-12-20", 512070.0, 917.71, 24.44, 4669512000.0),
        (2025, "2025-12-20", 5120700.0, 888.66, 3.44, 4521695000.0),
    )

    def test_off_reproduces_the_miss(self):
        """#751 が報告した取りこぼしそのもの。整合度照合が無ければ EPS 照合で落ちる。"""
        events, stats = C.detect_events(real_rows("E02086", self.BUFFALO), bps_path=True,
                                        official_events=self.BUFFALO_OFFICIAL,
                                        consistency_crosscheck=False)
        assert events == []
        assert stats["bps_path"]["rejected"] == {"eps_mismatch": 1}
        assert stats["bps_path"]["consistency"]["enabled"] is False
        assert stats["bps_path"]["consistency"]["n_rescued"] == 0

    def test_consistency_ratio_of_the_post_period_split(self):
        rs = real_rows("E02086", self.BUFFALO)
        assert C.consistency_ratio(rs[-2], rs[-1]) == pytest.approx(1.98569, abs=1e-5)
        # 前の年（分割の無い年）は 1 前後
        assert C.consistency_ratio(rs[-3], rs[-2]) == pytest.approx(1.0, abs=0.1)

    def test_without_official_the_rescued_pair_awaits_its_magnitude(self):
        """存在は整合度で認めるが、倍率は整合度から取らない。翌年の行も公式も無ければ倍率待ち。"""
        events, stats = C.detect_events(real_rows("E02086", self.BUFFALO), bps_path=True,
                                        consistency_crosscheck=True)
        assert events == []
        cs = stats["bps_path"]["consistency"]
        assert (cs["enabled"], cs["n_rescued"], cs["n_events"], cs["n_awaiting"]) == (True, 1, 0, 1)
        assert stats["bps_path"]["rejected"] == {"no_lagged_row": 1}
        [a] = stats["bps_path"]["awaiting_magnitude"]
        assert (a["edinet_code"], a["year"], a["cross_check"]) == ("E02086", 2026, "consistency")
        assert a["consistency"] == pytest.approx(1.98569, abs=1e-5)

    def test_official_magnitude_that_agrees_is_taken(self):
        events, stats = C.detect_events(real_rows("E02086", self.BUFFALO), bps_path=True,
                                        official_events=self.BUFFALO_OFFICIAL,
                                        consistency_crosscheck=True)
        [e] = events
        assert (e.year, e.source, e.cross_check, e.kind) == (2026, "bps", "consistency", "split")
        assert e.canonical == pytest.approx(2.0) and e.official_ratio == pytest.approx(2.0)
        assert e.consistency == pytest.approx(1.98569, abs=1e-5)
        assert stats["bps_path"]["consistency"]["n_events"] == 1
        f = C.cumulative_factors(real_rows("E02086", self.BUFFALO), events)
        assert [f[("E02086", y)] for y in range(2019, 2027)] == [
            pytest.approx(2.0)] * 7 + [pytest.approx(1.0)]

    def test_ledger_multiplies_the_split_with_the_registered_spinoff(self):
        """Issue #751 の完了条件。2019〜2024 はスピンオフ（#740）と分割の積、2025 は分割だけ。"""
        led = C.compute_ledger(real_rows("E02086", self.BUFFALO), official=self.BUFFALO_OFFICIAL,
                               coverage={}, series={}, pending=None, consistency_crosscheck=True)
        spinoff = 3820.0 / (3820.0 - 1760.0)
        assert [led.factors[("E02086", y)] for y in range(2019, 2025)] == [
            pytest.approx(2.0 * spinoff)] * 6
        assert led.factors[("E02086", 2019)] == pytest.approx(3.708738, abs=1e-6)
        assert led.factors[("E02086", 2025)] == pytest.approx(2.0)
        assert led.factors[("E02086", 2026)] == pytest.approx(1.0)

    def test_official_magnitude_that_disagrees_is_not_taken(self):
        """公式が 1:3 を示すのに整合度は 2 倍。どちらが正しいか決められないので採らずに一覧へ出す。"""
        events, stats = C.detect_events(real_rows("E02086", self.BUFFALO), bps_path=True,
                                        official_events={"E02086": [("2026-03-30", 1.0 / 3.0)]},
                                        consistency_crosscheck=True)
        assert events == []
        assert stats["bps_path"]["rejected"] == {"consistency_magnitude_mismatch": 1}
        [m] = stats["bps_path"]["consistency"]["magnitude_mismatch"]
        assert (m["edinet_code"], m["year"], m["magnitude_source"]) == ("E02086", 2026, "official")
        assert m["magnitude"] == pytest.approx(3.0)

    def test_successive_post_period_splits_are_both_taken(self):
        events, stats = C.detect_events(real_rows("E03186", self.SUCCESSIVE), bps_path=True,
                                        consistency_crosscheck=True)
        assert [(e.year, e.canonical, e.cross_check, e.prior_lag) for e in events] == [
            (2022, pytest.approx(2.0), "consistency", None), (2023, pytest.approx(4.0), "consistency", 2.0)]
        assert [e.lagged_sh_ratio for e in events] == [pytest.approx(2.0), pytest.approx(4.0)]
        assert events[1].consistency == pytest.approx(3.994, abs=1e-3)
        assert stats["bps_path"]["consistency"]["magnitude_mismatch"] == []

    def test_lagged_shares_that_disagree_are_listed(self):
        """E34289 の翌年の株数 2.485 倍には増資が混ざる。整合度 2.044 と合わず、公式も無ければ採らない。"""
        events, stats = C.detect_events(real_rows("E34289", TestOfficialBacksTheSplit.ISSUED_NEXT_YEAR),
                                        bps_path=True, consistency_crosscheck=True)
        assert events == []
        [m] = stats["bps_path"]["consistency"]["magnitude_mismatch"]
        assert (m["year"], m["magnitude_source"]) == (2025, "lagged_shares")
        assert m["consistency"] == pytest.approx(2.044, abs=1e-3) and m["magnitude"] == pytest.approx(2.5)
        assert stats["bps_path"]["rejected"]["consistency_magnitude_mismatch"] == 1

    def test_loss_year_is_rescued_too(self):
        """赤字の年は EPS の比が意味を持たないが、整合度は EPS を使わない（決定4-10 の決定3）。"""
        rs = real_rows("E02794", self.LOSS_YEAR)
        off, off_stats = C.detect_events(rs, bps_path=True, consistency_crosscheck=False)
        assert off == [] and off_stats["bps_path"]["rejected"]["eps_sign"] == 1
        events, _ = C.detect_events(rs, bps_path=True, consistency_crosscheck=True)
        assert [(e.year, e.canonical, e.cross_check) for e in events] == [
            (2024, pytest.approx(10.0), "consistency")]
        assert events[0].consistency == pytest.approx(9.998, abs=1e-3)

    def test_equity_collapse_is_not_rescued(self):
        """E37115 の実値。bps が 1/4 になったのは純資産そのものが 1/4 になったから（分割ではない）。
        整合度は 1.000 のまま動かず、EPS 照合の不一致として落ちる。"""
        rs = real_rows("E37115", (
            (2021, "2021-12-31", 2899000.0, 732.21, 143.98, 2122681000.0),
            (2022, "2022-12-31", 2920300.0, 176.27, 26.74, 514745000.0)))
        events, stats = C.detect_events(rs, bps_path=True, consistency_crosscheck=True)
        assert events == []
        assert stats["bps_path"]["rejected"] == {"eps_mismatch": 1}
        assert stats["bps_path"]["consistency"]["not_rescued"] == {"flat": 1}

    def test_consistency_moving_against_the_bps_is_not_rescued(self):
        """E05091 の実値。bps は分割の向き（1/1.475）だが、純資産が 1/2.9 に減って整合度は併合の向き。"""
        rs = real_rows("E05091", (
            (2024, "2024-03-31", 8261600.0, 1030.99, 89.74, 8517538000.0),
            (2025, "2025-03-31", 8261600.0, 699.0, 128.74, 2921800000.0)))
        events, stats = C.detect_events(rs, bps_path=True, consistency_crosscheck=True)
        assert events == []
        assert stats["bps_path"]["consistency"]["not_rescued"] == {"direction": 1}

    def test_unknown_equity_is_not_rescued(self):
        """純資産が無ければ整合度を計算できない。今日までどおり EPS 照合の理由で落ちる。"""
        rows = [row(2020, 1000.0, 200.0, eps=100.0), row(2021, 1000.0, 100.0, eps=100.0)]
        events, stats = C.detect_events(rows, bps_path=True, consistency_crosscheck=True)
        assert events == []
        assert stats["bps_path"]["rejected"] == {"eps_mismatch": 1}
        assert stats["bps_path"]["consistency"]["not_rescued"] == {"unknown_equity": 1}

    def test_eps_path_is_unchanged(self):
        """EPS 照合を通るペア（E03137 しまむらの実値・純資産つき）は、照合を足しても同じイベントのまま。
        整合度は診断のために残る（2024: 2.0001）。"""
        rs = real_rows("E03137", (
            (2023, "2023-02-20", 36913299.0, 11973.98, 1034.57, 440048000000.0),
            (2024, "2024-02-20", 36913299.0, 6413.61, 545.35, 471408000000.0),
            (2025, "2025-02-20", 73826598.0, 6815.66, 569.83, 500976000000.0),
            (2026, "2026-02-20", 73826598.0, 2353.09, 202.36, 488545000000.0)))
        off, off_stats = C.detect_events(rs, bps_path=True, consistency_crosscheck=False)
        on, on_stats = C.detect_events(rs, bps_path=True, consistency_crosscheck=True)
        assert on == off
        assert on_stats["bps_path"]["rejected"] == off_stats["bps_path"]["rejected"]
        [e] = on
        assert (e.year, e.cross_check) == (2024, "eps")
        assert e.consistency == pytest.approx(2.0001, abs=1e-4)
        assert on_stats["bps_path"]["consistency"]["n_rescued"] == 0

    def test_shares_path_events_have_no_cross_check(self):
        events, _ = C.detect_events([row(2020, 1000.0, 200.0), row(2021, 2000.0, 100.0)],
                                    consistency_crosscheck=True)
        [e] = events
        assert (e.source, e.cross_check, e.consistency) == ("shares", None, None)

    def test_default_is_declared_in_one_place(self):
        """既定は定数1か所。`detect_events` と台帳は None のとき検出器の既定へ従う（書き写さない）。"""
        import inspect
        sig = inspect.signature(C.detect_events)
        assert sig.parameters["consistency_crosscheck"].default is C.DEFAULT_CONSISTENCY_CROSSCHECK
        assert inspect.signature(C.compute_ledger).parameters["consistency_crosscheck"].default is None
        assert inspect.signature(C.build_ledger).parameters["consistency_crosscheck"].default is None

    @pytest.mark.parametrize("cons,mag,ok", [(1.9857, 2.0, True), (1.997, 4.0, False),
                                             (2.0, 2.25, True), (2.0, 2.5, False)])
    def test_magnitude_agreement_uses_the_bps_tolerance(self, cons, mag, ok):
        assert C.magnitudes_agree(cons, mag) is ok


class TestInPeriodDecomposition:
    """同じ年の期中の分割と期末後分割を 2 件に分ける — Issue #756・ADR-0055 決定4-13。

    期中の分割は株数と 1 株指標の両方に、期末後分割は 1 株指標だけに入るので、その年のペアは 1 株指標が
    2 回分・株数が 1 回分だけ動く。第2経路は期末後の分（翌年の株数）しか倍率にしないので F が半分になる。
    **整合度（発行済株式数では説明できない 1 株指標の基準の動き）が倍率と一致する組だけ**を分ける。

    検体は `financial_records` の実値（2026-09-30・接続先 local）。Yahoo の分割は Issue #756 の本文より。
    """

    # E35140。Yahoo の分割は 2021-12-29（1:2・期中）と 2022-09-29（1:2・期末 2022-09-30 の後に効力）。
    # 2022 は株数比 2.015・bps 比 3.218・純資産 +25%（Issue の案1「bps逆比 ÷ 整合度 ≈ 株数比」＝純資産比 ≈ 1
    # は通らない）・整合度 2.000・翌年の株数 2.004。
    E35140 = (
        (2019, "2019-09-30", 10000000.0, 107.03, 60.26, 1070252000.0),
        (2020, "2020-09-30", 22522000.0, 231.6, 53.78, 5216105000.0),
        (2021, "2021-09-30", 24280000.0, 673.04, 112.31, 16341000000.0),
        (2022, "2022-09-30", 48917600.0, 209.12, 44.03, 20458000000.0),
        (2023, "2023-09-30", 98033400.0, 270.56, 64.44, 26523000000.0),
        (2024, "2024-09-30", 98112000.0, 339.39, 75.86, 33212000000.0),
        (2025, "2025-09-30", 98112000.0, 370.46, 37.52, 36132000000.0),
    )
    # E35140 の (dps, stock_price, market_cap)。2022 の market_cap は 2440 円 × 期中分割後・期末後分割前の株数。
    E35140_MARKET = {2021: (9.0, 1967.5, 47770.9), 2022: (6.0, 2440.0, 119358.94),
                     2023: (3.0, 2603.0, 255180.94)}

    # E35767。Yahoo の分割は 2021-12-06（1:2）と 2022-08-30（1:2・期末 2022-08-31 の後に効力）。
    E35767 = (
        (2020, "2020-08-31", 5173400.0, 96.72, 16.34, 503416000.0),
        (2021, "2021-08-31", 5192040.0, 111.46, 14.63, 581724000.0),
        (2022, "2022-08-31", 10469440.0, 34.99, 6.46, 736916000.0),
        (2023, "2023-08-31", 20986080.0, 42.52, 8.11, 897074000.0),
        (2024, "2024-08-31", 43294960.0, 66.46, 4.45, 2885810000.0),
        (2025, "2025-08-31", 43493360.0, 77.05, 11.38, 3467931000.0),
    )

    # E38979。EPS 照合を通った同じ形（2025: 株数比 2.031・整合度 3.000・翌年の株数 3.067）。公式は窓の中に
    # 1:2（2024-12-27）と 1:3（2025-06-27）の 2 件＝積 6 を持つ。
    E38979 = (
        (2023, "2023-06-30", 224507.0, 1480.02, 354.82, 9968000000.0),
        (2024, "2024-06-30", 8076944.0, 1752.09, 252.16, 14151000000.0),
        (2025, "2025-06-30", 16404628.0, 325.99, 41.35, 16043000000.0),
        (2026, "2026-06-30", 50311340.0, 391.78, 55.65, 19719000000.0),
    )
    E38979_OFFICIAL = {"E38979": [("2024-12-27", 0.5), ("2025-06-27", 1.0 / 3.0)]}

    # E00066。2023 の 1 株指標が期末後分割（1:2）で書き直され、2024 に株数が追いつく（株数比 2.000）。2024 は
    # さらに期末後分割（倍率 5）。2024 の株数の動きは 2023 のイベントが倍率に使った＝期中の分割ではない。
    E00066 = (
        (2021, "2021-03-31", 5220023.0, 9585.74, 948.69, 48026000000.0),
        (2022, "2022-03-31", 5220023.0, 10303.13, 765.54, 50466000000.0),
        (2023, "2023-03-31", 5220023.0, 5402.32, 333.64, 52711000000.0),
        (2024, "2024-03-31", 10440046.0, 1162.69, 79.94, 56075000000.0),
        (2025, "2025-03-31", 50394730.0, 1197.37, 89.22, 56931000000.0),
        (2026, "2026-03-31", 50394730.0, 1160.86, 74.24, 55059000000.0),
    )

    # E35824。2021 は株数比 2.129・整合度 1.000＝株数と 1 株指標が同じ 1 回の分割で動いた（純資産 +23% で
    # 第1経路の bps 照合に落ち、第2経路が翌年の株数 2.0 を倍率にして採っている）。分けてはいけない。
    E35824 = (
        (2020, "2020-11-30", 1792800.0, 338.12, 71.91, 1212351000.0),
        (2021, "2021-11-30", 3816600.0, 195.87, 39.42, 1495082000.0),
        (2022, "2022-11-30", 7633200.0, 229.69, 58.14, 1733503000.0),
        (2023, "2023-11-30", 7633200.0, 285.45, 62.61, 2163249000.0),
    )

    # E38695。最新年（2026）で倍率を公式（2026-06-29 の 1:2）から決めている。株数比 3.224・整合度 1.999。
    E38695 = (
        (2023, "2023-06-30", 3334230.0, 485.2, 201.86, 1622077000.0),
        (2024, "2024-06-30", 3827130.0, 807.33, 183.38, 3094081000.0),
        (2025, "2025-06-30", 3843379.0, 1011.08, 191.42, 3890227000.0),
        (2026, "2026-06-30", 12390486.0, 193.37, 32.77, 4793994000.0),
    )

    @classmethod
    def _e35140_rows(cls):
        """E35140 に dps / 株価 / market_cap を載せた行（`basis_lags` が読む）。"""
        out = []
        for y, pe, sh, bps, eps, eq in cls.E35140:
            dps, px, mc = cls.E35140_MARKET.get(y, (10.0, 1000.0, 500.0))
            out.append(row(y, sh, bps, eps=eps, ec="E35140", period_end=pe, equity=eq,
                           dps=dps, price=px, market_cap=mc))
        return out

    def test_off_reproduces_the_half(self):
        """#756 が報告した形そのもの。分けなければ期末後の 1 回だけが F に入る。"""
        rs = real_rows("E35140", self.E35140)
        events, stats = C.detect_events(rs, bps_path=True, in_period_decompose=False)
        assert [(e.year, e.source, e.cross_check, e.canonical) for e in events] == [
            (2022, "bps", "consistency", pytest.approx(2.0))]
        assert stats["bps_path"]["in_period"] == {
            "enabled": False, "n_events": 0, "not_decomposed": {}, "decomposed": []}
        f = C.cumulative_factors(rs, events)
        assert f[("E35140", 2021)] == pytest.approx(2.0)

    @pytest.mark.parametrize("ec", ["E35140", "E35767"])
    def test_on_gives_the_product_of_both_splits(self, ec):
        """Issue #756 の完了条件。分割より前の行の F が 4、2022年度以降は 1。"""
        rs = real_rows(ec, getattr(self, ec))
        events, stats = C.detect_events(rs, bps_path=True, in_period_decompose=True)
        assert sorted((e.year, e.source, e.canonical) for e in events) == [
            (2022, "bps", pytest.approx(2.0)), (2022, "in_period", pytest.approx(2.0))]
        ip = next(e for e in events if e.source == "in_period")
        assert (ip.kind, ip.prev_year, ip.cross_check) == ("split", 2021, None)
        assert ip.consistency == pytest.approx(2.0, abs=0.01)
        f = C.cumulative_factors(rs, events)
        assert {y: f[(ec, y)] for y in (2020, 2021, 2022, 2023)} == {
            2020: pytest.approx(4.0), 2021: pytest.approx(4.0),
            2022: pytest.approx(1.0), 2023: pytest.approx(1.0)}
        s = stats["bps_path"]["in_period"]
        assert (s["enabled"], s["n_events"], s["not_decomposed"]) == (True, 1, {})
        [d] = s["decomposed"]
        assert (d["edinet_code"], d["year"], d["in_period"], d["post_period"], d["cross_check"]) == (
            ec, 2022, pytest.approx(2.0), pytest.approx(2.0), "consistency")
        assert stats["n_events_by_source"] == {"bps": 1, "in_period": 1}
        # 第2経路の数え（bps_path の n_events・by_kind）は期中のイベントを混ぜない
        assert stats["bps_path"]["n_events"] == 1

    def test_eps_verified_pair_is_decomposed_too(self):
        """EPS 照合で認めた組も同じ規則で分ける。公式の窓の積 6（1:2 と 1:3）と一致する。"""
        rs = real_rows("E38979", self.E38979)
        events, _ = C.detect_events(rs, bps_path=True, official_events=self.E38979_OFFICIAL,
                                    in_period_decompose=True)
        assert sorted((e.year, e.source, e.canonical) for e in events) == [
            (2025, "bps", pytest.approx(3.0)), (2025, "in_period", pytest.approx(2.0))]
        assert next(e for e in events if e.source == "bps").cross_check == "eps"
        f = C.cumulative_factors(rs, events)
        assert f[("E38979", 2024)] == pytest.approx(6.0)
        assert f[("E38979", 2025)] == pytest.approx(1.0)

    def test_official_crosscheck_compares_the_product(self):
        """公式の窓の積は期中と期末後の両方を含む。分けたら積で比べ、分けなければ食い違いのまま。"""
        rs = real_rows("E38979", self.E38979)
        _, off = C.detect_events(rs, bps_path=True, official_events=self.E38979_OFFICIAL,
                                 in_period_decompose=False)
        _, on = C.detect_events(rs, bps_path=True, official_events=self.E38979_OFFICIAL,
                                in_period_decompose=True)
        cc_off = off["bps_path"]["official"]["crosscheck"]
        cc_on = on["bps_path"]["official"]["crosscheck"]
        assert (cc_off["agree"], cc_off["disagree"]) == (0, 1)
        assert cc_off["disagreements"][0]["official"] == pytest.approx(6.0)
        assert (cc_on["agree"], cc_on["disagree"]) == (1, 0)

    def test_catch_up_of_the_prior_lag_is_not_decomposed(self):
        """前年の期末後分割に株数が追いついた年（E00066 2024）。前年のイベントが倍率に使った株数の動きなので
        期中の分割として 2 回数えない。"""
        rs = real_rows("E00066", self.E00066)
        off, _ = C.detect_events(rs, bps_path=True, in_period_decompose=False)
        on, stats = C.detect_events(rs, bps_path=True, in_period_decompose=True)
        assert on == off
        assert [(e.year, e.source) for e in on] == [(2023, "bps"), (2024, "bps")]
        assert stats["bps_path"]["in_period"]["not_decomposed"] == {"prior_lag": 1}

    def test_single_in_period_split_is_not_decomposed(self):
        """整合度 ≈ 1＝株数の動きと 1 株指標の動きは同じ 1 回の分割。分けると F が二乗になる。"""
        rs = real_rows("E35824", self.E35824)
        off, _ = C.detect_events(rs, bps_path=True, in_period_decompose=False)
        on, stats = C.detect_events(rs, bps_path=True, in_period_decompose=True)
        assert on == off and [(e.year, e.source) for e in on] == [(2021, "bps")]
        assert stats["bps_path"]["in_period"]["not_decomposed"] == {"single_split": 1}

    def test_official_magnitude_is_not_decomposed(self):
        """倍率を公式から決めた組は分けない。公式の積が窓の中の調整の正本である。"""
        rs = real_rows("E38695", self.E38695)
        off, _ = C.detect_events(rs, bps_path=True, official_events={"E38695": [("2026-06-29", 0.5)]},
                                 in_period_decompose=False)
        on, stats = C.detect_events(rs, bps_path=True,
                                    official_events={"E38695": [("2026-06-29", 0.5)]},
                                    in_period_decompose=True)
        assert on == off
        assert [(e.year, e.source, e.official_ratio) for e in on] == [
            (2026, "bps", pytest.approx(2.0))]
        assert stats["bps_path"]["in_period"]["not_decomposed"] == {"official_magnitude": 1}

    def test_consistency_off_the_magnitude_is_not_decomposed(self):
        """整合度が 1 でも倍率でもない組（前年のずれの残りなど）は分けない。"""
        rs = [row(2020, 1000.0, 300.0, eps=30.0, equity=300000.0),
              row(2021, 2000.0, 50.0, eps=5.0, equity=300000.0),     # 株数 x2・1 株指標 x6＝整合度 3
              row(2022, 4000.0, 52.0, eps=5.2, equity=312000.0)]     # 翌年の株数 x2＝倍率 2
        events, stats = C.detect_events(rs, bps_path=True, in_period_decompose=True)
        assert [(e.year, e.source, e.canonical) for e in events] == [(2021, "bps", 2.0)]
        assert stats["bps_path"]["in_period"]["not_decomposed"] == {"magnitude_mismatch": 1}

    def test_equity_moving_with_the_shares_is_not_decomposed(self):
        """株数 x2 と同じ向きに純資産が 2.2 倍＝増資と読む（第1経路と同じ純資産比チェック）。整合度は増資と
        期末後分割の組でも倍率に一致するので、ここでしか止まらない。"""
        rs = [row(2020, 1000.0, 200.0, eps=100.0, equity=200000.0),
              row(2021, 2015.0, 109.18, eps=54.6, equity=440000.0),
              row(2022, 4030.0, 115.0, eps=57.0, equity=463450.0)]
        events, stats = C.detect_events(rs, bps_path=True, in_period_decompose=True)
        assert [(e.year, e.source) for e in events] == [(2021, "bps")]
        assert stats["bps_path"]["in_period"]["not_decomposed"] == {"equity": 1}
        assert stats["equity"]["n_rejected"] == 1        # 第1経路も同じ理由で落としている

    def test_official_absence_rejects_the_in_period_part(self):
        """公式のバーを窓の全期間ぶん受け取ったのに企業イベントが無ければ、期中の分割は分けない（#668 と同じ）。"""
        rs = real_rows("E35140", self.E35140)
        events, stats = C.detect_events(
            rs, bps_path=True, official_events={"E35140": []},
            official_coverage={"E35140": [("2021-01-01", "2023-12-31")]}, in_period_decompose=True)
        assert [(e.year, e.source) for e in events] == [(2022, "bps")]
        assert stats["bps_path"]["in_period"]["not_decomposed"] == {"official_absence": 1}

    def test_partner_removed_by_the_dedup_takes_the_in_period_event_with_it(self):
        """翌年の株数の動きを第1経路が独立に採ったら、第2経路の組は消える。期中の分割も根拠を失うので一緒に消す。"""
        rs = [row(2020, 1000.0, 400.0, eps=100.0, equity=400000.0),
              row(2021, 2000.0, 100.0, eps=25.0, equity=400000.0),   # 株数 x2・1 株指標 x4
              row(2022, 4000.0, 50.0, eps=12.5, equity=400000.0)]    # 株数 x2・1 株指標 x2（第1経路が採る）
        events, stats = C.detect_events(rs, bps_path=True, in_period_decompose=True)
        assert [(e.year, e.source) for e in events] == [(2022, "shares")]
        s = stats["bps_path"]["in_period"]
        assert (s["n_events"], s["not_decomposed"], s["decomposed"]) == (
            0, {"dup_lagged_with_shares": 1}, [])
        assert stats["bps_path"]["rejected"]["dup_lagged_with_shares"] == 1

    def test_reasons_are_counted_only_for_the_surviving_pairs(self):
        """重複除去で消えた第2経路の組の「分けなかった理由」は数えない。内訳の合計を、残った「株数も動いた
        第2経路のイベント」の数と合わせるため。"""
        rs = [row(2020, 1000.0, 200.0, eps=100.0, equity=200000.0),
              row(2021, 2000.0, 130.0, eps=65.0, equity=260000.0),   # 1 回の期中分割（整合度 1.0）
              row(2022, 4000.0, 67.5, eps=33.75, equity=270000.0)]   # 第1経路が採る
        events, stats = C.detect_events(rs, bps_path=True, in_period_decompose=True)
        assert [(e.year, e.source) for e in events] == [(2022, "shares")]
        assert stats["bps_path"]["rejected"]["dup_lagged_with_shares"] == 1
        assert stats["bps_path"]["in_period"]["not_decomposed"] == {}

    def test_ledger_passes_the_flag_and_the_factor_rows_carry_both_events(self):
        rows = real_rows("E35140", self.E35140)
        led = C.compute_ledger(rows, official={}, coverage={}, series={}, pending=None, in_period_decompose=True)
        assert led.factors[("E35140", 2021)] == pytest.approx(4.0)
        r = next(x for x in led.factor_rows() if x["year"] == 2021)
        assert (r["n_events"], r["kinds"]) == (2, "split")
        # 検出として数える（係数表の安全網は登録表のスピンオフだけを除く）
        assert sorted(e.source for e in led.detected_events()) == ["bps", "in_period"]
        off = C.compute_ledger(rows, official={}, coverage={}, series={}, pending=None, in_period_decompose=False)
        assert off.factors[("E35140", 2021)] == pytest.approx(2.0)

    def test_split_year_row_gets_the_post_period_lags(self):
        """分割した年の行は、期中の分を除いてから期末後の分の遅れを判定する（決定4-11 の限界だった形）。
        2022 の株数は期中分割後・期末後分割前、配当 6 円は期中分割後の基準（翌年 3 円＝期末後分割後）。"""
        rows = self._e35140_rows()
        off, _ = C.detect_events(rows, bps_path=True, in_period_decompose=False)
        on, _ = C.detect_events(rows, bps_path=True, in_period_decompose=True)
        sh_off, dps_off, st_off = C.basis_lags(rows, off)
        assert (sh_off, dps_off, st_off["n_shares_moved"]) == ({}, {}, 1)
        sh_on, dps_on, st_on = C.basis_lags(rows, on)
        assert sh_on == {("E35140", 2022): pytest.approx(2.0)}
        assert dps_on == {("E35140", 2022): pytest.approx(2.0)}
        assert (st_on["n_shares_moved"], st_on["n_shares_lag"], st_on["n_dps_lag"]) == (0, 1, 1)

    def test_in_period_factors_are_keyed_by_the_row(self):
        events = [ev(2022, canonical=2.0)._replace(source="in_period"),
                  ev(2022, canonical=2.0)._replace(source="bps"),
                  ev(2023, canonical=None)._replace(source="in_period")]
        assert C.in_period_factors(events) == {("E00001", 2022, "2022-03-31"): pytest.approx(2.0)}

    def test_nightly_log_lists_the_decomposed_pairs(self, caplog):
        _, stats = C.detect_events(real_rows("E35140", self.E35140), bps_path=True,
                                   in_period_decompose=True)
        with caplog.at_level("INFO", logger=C.log.name):
            C._log_split_adjustment_stats(0, stats)
        assert "期中分割の分解）: 分けた 1 組・分けなかった内訳 {}" in caplog.text
        assert "'edinet_code': 'E35140'" in caplog.text

    def test_default_is_declared_in_one_place(self):
        import inspect
        assert (inspect.signature(C.detect_events).parameters["in_period_decompose"].default
                is C.DEFAULT_IN_PERIOD_DECOMPOSE)
        assert inspect.signature(C.compute_ledger).parameters["in_period_decompose"].default is None
        assert inspect.signature(C.build_ledger).parameters["in_period_decompose"].default is None


class TestOfficialRatioInWindow:
    def test_reciprocal_of_the_product_inside_the_half_open_window(self):
        official = [("2020-01-01", 0.5), ("2020-06-01", 0.5), ("2021-01-01", 0.1)]
        assert C.official_ratio_in_window(official, ("2020-01-01", "2020-12-31")) == (
            pytest.approx(2.0), 1)
        assert C.official_ratio_in_window(official, ("2019-12-31", "2020-12-31")) == (
            pytest.approx(4.0), 2)

    def test_nothing_inside_or_no_window(self):
        assert C.official_ratio_in_window([("2020-06-01", 0.5)], ("2021-01-01", "2021-12-31")) == (
            None, 0)
        assert C.official_ratio_in_window([("2020-06-01", 0.5)], None) == (None, 0)
        # 0 以下の係数は壊れた値として数えない
        assert C.official_ratio_in_window([("2020-06-01", 0.0)], ("2020-01-01", "2020-12-31")) == (
            None, 0)


class TestCumulativeFactors:
    def test_only_later_events_count(self):
        """`e.year > y` であって `>=` ではない。分割当年の行は既に新基準で歪んでいない。"""
        rows = [row(y, 1000.0, 100.0) for y in (2019, 2021, 2022, 2023, 2024)]
        events = [ev(2021, canonical=2.0), ev(2023, canonical=3.0)]
        f = C.cumulative_factors(rows, events)
        assert f[("E00001", 2019)] == pytest.approx(6.0)
        assert f[("E00001", 2021)] == pytest.approx(3.0)
        assert f[("E00001", 2022)] == pytest.approx(3.0)
        assert f[("E00001", 2023)] == pytest.approx(1.0)   # 当年は歪まない
        assert f[("E00001", 2024)] == pytest.approx(1.0)

    def test_unsnapped_events_are_excluded_from_main_aggregate(self):
        rows = [row(2019, 1000.0, 100.0), row(2021, 1000.0, 100.0)]
        events = [ev(2021, canonical=None, sh_ratio=7.0, kind="unsnapped")]
        assert C.cumulative_factors(rows, events)[("E00001", 2019)] == pytest.approx(1.0)
        # 上限見積りが要るときだけ観測比を使う
        raw = C.cumulative_factors(rows, events, use_canonical=False)
        assert raw[("E00001", 2019)] == pytest.approx(7.0)


class TestBasisLags:
    """期末後分割の年の行の基準の遅れ（`basis_lags`）— Issue #753・ADR-0055 決定4-11。

    その行は1株指標が分割後の基準に書き直されているのに、期末の発行済株式数（と多くの社で1株配当）は
    分割前のまま＝per / pbr は揃うが market_cap は 1/F、div_yield は F 倍に出る。**F に混ぜない**
    （`TestCumulativeFactors.test_only_later_events_count` の「当年は歪まない」は per / pbr について正しい）。
    判定はどちらも「比が 1 と倍率のどちらに近いか」を対数で比べるだけ。
    """

    @staticmethod
    def _r(year, shares, bps, *, price=1000.0, **kw):
        """market_cap を「株価 × 株数 ÷ 1e6」（百万円）に揃えた行（収集が計算するのと同じ形）。"""
        return row(year, shares, bps, price=price, market_cap=price * shares / 1e6, **kw)

    @classmethod
    def _post_period_rows(cls, dps_prev=20.0, dps_cur=20.0):
        """2021 期の 1 株指標だけが 1:2 分割後の基準に書き直され、株数は 2022 に追随する社。"""
        return [cls._r(2020, 1000.0, 200.0, eps=100.0, dps=dps_prev),
                cls._r(2021, 1000.0, 100.0, eps=50.0, dps=dps_cur),
                cls._r(2022, 2000.0, 105.0, eps=52.0, dps=11.0)]

    @staticmethod
    def _bps_ev(year, *, canonical, sh_ratio, ec="E00001", **kw):
        return ev(year, canonical=canonical, sh_ratio=sh_ratio, ec=ec, **kw)._replace(source="bps")

    def test_post_period_split_with_the_pre_split_dividend_lags_both(self):
        rows = self._post_period_rows()
        events, _ = C.detect_events(rows, bps_path=True)
        assert [(e.year, e.source, e.canonical) for e in events] == [(2021, "bps", 2.0)]
        shares, dps, stats = C.basis_lags(rows, events)
        assert shares == {("E00001", 2021): pytest.approx(2.0)}
        assert dps == {("E00001", 2021): pytest.approx(2.0)}
        assert (stats["n_shares_lag"], stats["n_dps_lag"], stats["n_dps_restated"]) == (1, 1, 0)
        # F は今までどおり分割した年の行を含まない（per / pbr はこの行で正しい）
        f = C.cumulative_factors(rows, events)
        assert (f[("E00001", 2020)], f[("E00001", 2021)]) == (pytest.approx(2.0), pytest.approx(1.0))

    def test_restated_dividend_lags_only_the_shares(self):
        """当年の配当が前年の 1/2＝分割後の基準へ書き直し済み。÷F すると逆に 1/F へ壊れる。"""
        rows = self._post_period_rows(dps_cur=10.0)
        shares, dps, stats = C.basis_lags(rows, C.detect_events(rows, bps_path=True)[0])
        assert shares == {("E00001", 2021): pytest.approx(2.0)} and dps == {}
        assert stats["n_dps_restated"] == 1
        assert stats["dps_restated"] == [{"edinet_code": "E00001", "year": 2021, "factor": 2.0,
                                          "prev_dps": 20.0, "dps": 10.0}]

    @pytest.mark.parametrize("dps_prev, dps_cur", [(None, 20.0), (20.0, None), (0.0, 20.0)])
    def test_missing_dividend_lags_only_the_shares(self, dps_prev, dps_cur):
        """配当が無い行は判定しない（今のまま）。株数の遅れは配当と関係なく入る。"""
        rows = self._post_period_rows(dps_prev=dps_prev, dps_cur=dps_cur)
        shares, dps, stats = C.basis_lags(rows, C.detect_events(rows, bps_path=True)[0])
        assert shares == {("E00001", 2021): pytest.approx(2.0)} and dps == {}
        assert stats["n_dps_missing"] == 1

    def test_dividend_is_not_compared_with_the_next_year(self):
        """翌年の配当は分割後の基準で、増配が混ざる。前の行とだけ比べる（分割をまたがない）。"""
        rows = self._post_period_rows()
        rows[2] = rows[2]._replace(dps=40.0)     # 分割後に倍へ増配しても判定は変わらない
        _, dps, _ = C.basis_lags(rows, C.detect_events(rows, bps_path=True)[0])
        assert dps == {("E00001", 2021): pytest.approx(2.0)}

    def test_market_cap_on_the_post_split_count_gets_no_shares_lag(self):
        """保存された market_cap が分割後の株数で計算済み（issued_shares が当時欠けて純資産 ÷ BPS で
        計算した等）なら、もともと歪んでいない。配当の遅れは market_cap と関係なく判定する。"""
        rows = self._post_period_rows()
        rows[1] = rows[1]._replace(market_cap=1000.0 * 2000.0 / 1e6)
        shares, dps, stats = C.basis_lags(rows, C.detect_events(rows, bps_path=True)[0])
        assert shares == {} and dps == {("E00001", 2021): pytest.approx(2.0)}
        assert stats["n_mcap_post_split"] == 1
        assert stats["mcap_post_split"][0]["edinet_code"] == "E00001"

    @pytest.mark.parametrize("field", ["market_cap", "stock_price"])
    def test_missing_market_cap_gets_no_shares_lag(self, field):
        """market_cap が出ない行は VIEW でも NULL のまま＝遅れを入れても効かない。判定しない。"""
        rows = self._post_period_rows()
        rows[1] = rows[1]._replace(**{field: None})
        shares, dps, stats = C.basis_lags(rows, C.detect_events(rows, bps_path=True)[0])
        assert shares == {} and dps == {("E00001", 2021): pytest.approx(2.0)}
        assert stats["n_mcap_missing"] == 1

    def test_shares_that_already_moved_have_no_lag(self):
        """株数も F 倍に動いた年＝期中に効力が生じた分割。第1経路と同じく遅れは無い（実測 E05521 など）。"""
        rows = [self._r(2020, 1000.0, 200.0), self._r(2021, 2000.0, 100.0)]
        shares, dps, stats = C.basis_lags(rows, [self._bps_ev(2021, canonical=2.0, sh_ratio=2.0)])
        assert (shares, dps) == ({}, {})
        assert (stats["n_shares_lag"], stats["n_shares_moved"]) == (0, 1)

    def test_successive_split_counts_the_catch_up_as_flat(self):
        """前の行の遅れが追いついて株数が 2 倍になった年に 1:5 の期末後分割（実測 E00066 2024 の形）。

        株数比 2 は 1 と 5 のうち 1 に近い＝この分割については分割前の株数のまま。
        """
        rows = [self._r(2023, 1000.0, 200.0), self._r(2024, 2000.0, 40.0)]
        shares, _, _ = C.basis_lags(rows, [self._bps_ev(2024, canonical=5.0, sh_ratio=2.0)])
        assert shares == {("E00001", 2024): pytest.approx(5.0)}

    def test_reverse_split_lags_in_the_same_direction(self):
        """併合（F < 1）も同じ式。期末後の 2:1 併合は株数が 2 倍多く残る＝market_cap × 0.5 で直る。"""
        rows = [self._r(2020, 2000.0, 100.0, dps=10.0), self._r(2021, 2000.0, 200.0, dps=10.0)]
        shares, dps, _ = C.basis_lags(rows, [self._bps_ev(2021, canonical=0.5, sh_ratio=1.0)])
        assert shares == {("E00001", 2021): pytest.approx(0.5)}
        assert dps == {("E00001", 2021): pytest.approx(0.5)}

    def test_other_sources_and_unsnapped_events_have_no_lag(self):
        """第1経路（株数と1株指標が同じ年に動く）・登録表のスピンオフ（株数も配当の基準も動かさない）・
        倍率の決まっていないイベントには遅れを入れない。"""
        rows = [self._r(2020, 1000.0, 200.0), self._r(2021, 1000.0, 100.0)]
        events = [ev(2021, canonical=2.0, sh_ratio=1.0),                        # source="shares"
                  ev(2021, canonical=1.5, sh_ratio=1.0)._replace(source="registry", kind="spinoff"),
                  self._bps_ev(2021, canonical=None, sh_ratio=1.0)]
        shares, dps, stats = C.basis_lags(rows, events)
        assert (shares, dps) == ({}, {})
        assert stats["n_shares_lag"] == stats["n_shares_moved"] == 0

    # 実値（2026-09-26・接続先 local）: (year, period_end, issued_shares, bs_bps, pl_eps, dps, stock_price, market_cap)。
    # E22560。2020 年に通期行が2本ある（決算期の変更）。遅れが要るのは 3 月期の行（株数 1,457 万＝分割前）だけで、
    # 12 月期の行は株数 4,400 万（分割後）。係数表のキー (edinet_code, year) では2本を区別できない。
    DUPLICATE_YEAR = (
        (2019, "2019-03-31", 14344100.0, 1216.22, 98.99, 35.0, 624.6666870117188, 8960.28),
        (2020, "2020-03-31", 14567300.0, 450.94, 57.57, 50.0, 1619.0, 23584.46),
        (2020, "2020-12-31", 44001900.0, 525.83, 89.18, 25.0, 1612.0, 70931.06),
    )
    # E01150。2024 期の 1 株指標が 1:4 分割後の基準に書き直され、株数は翌期に x4。2024 行の market_cap
    # 121,055 百万円は 株価 3,380 円 × 3,582 万株＝分割後の株数で計算済み（issued_shares は 911 万）。
    MCAP_POST_SPLIT = (
        (2023, "2023-03-31", 9114528.0, 8731.68, 983.46, 290.0, 1660.0, 14801.77),
        (2024, "2024-03-31", 9114528.0, 2588.21, 368.64, 400.0, 3380.0, 121055.04),
        (2025, "2025-03-31", 36458112.0, 2820.55, 372.23, 105.0, 4180.0, 152394.91),
    )
    # E04357。2025 期の 1 株指標が分割後の基準に書き直され（bps 1789.27 → 954.39）、株数は翌期に x2。
    # 配当も 55 円 → 31.5 円と分割後の基準で書かれている＝配当の遅れは入れない（株数の遅れは入る）。
    RESTATED = (
        (2024, "2024-03-31", 23543800.0, 1789.27, 144.18, 55.0, 851.0, 20035.77),
        (2025, "2025-03-31", 23543800.0, 954.39, 77.49, 31.5, 817.0, 19235.28),
        (2026, "2026-03-31", 47087600.0, 1076.71, 77.92, 34.0, 963.0, 45345.36),
    )
    # E02086 の実値の (dps, stock_price, market_cap)（`TestConsistencyCrossCheck.BUFFALO` の行に足す）。
    # 2026 期も配当 120 円・market_cap は 株価 3,535 円 × 1,200 万株（分割前の株数）。
    BUFFALO_MARKET = {
        2019: (60.0, 1046.177978515625, 23264.77), 2020: (60.0, 576.7460327148438, 12825.61),
        2021: (70.0, 1035.392578125, 23024.93), 2022: (110.0, 1051.5706787109375, 18862.94),
        2023: (120.0, 881.7015380859375, 14934.15), 2024: (120.0, 984.1622924804688, 16669.62),
        2025: (120.0, 1147.0, 17549.1), 2026: (120.0, 3535.0, 42420.0),
    }

    @staticmethod
    def _real(ec, table):
        return [row(y, sh, bps, eps=eps, dps=d, price=px, market_cap=mc, ec=ec, period_end=pe)
                for y, pe, sh, bps, eps, d, px, mc in table]

    def test_real_duplicate_year_e22560_gets_no_lag(self):
        rows = self._real("E22560", self.DUPLICATE_YEAR)
        e = self._bps_ev(2020, canonical=3.0, sh_ratio=14567300.0 / 14344100.0, ec="E22560")
        shares, dps, stats = C.basis_lags(rows, [e])
        assert (shares, dps) == ({}, {})
        assert stats["n_duplicate_year"] == 1
        assert stats["duplicate_year"] == [{"edinet_code": "E22560", "year": 2020, "factor": 3.0}]

    def test_real_market_cap_already_post_split_e01150(self):
        rows = self._real("E01150", self.MCAP_POST_SPLIT)
        e = self._bps_ev(2024, canonical=4.0, sh_ratio=1.0, ec="E01150")
        shares, dps, stats = C.basis_lags(rows, [e])
        assert shares == {}
        assert dps == {("E01150", 2024): pytest.approx(4.0)}     # 290 円 → 400 円＝分割前の実額
        assert stats["n_mcap_post_split"] == 1

    def test_real_restated_dividend_e04357(self):
        rows = self._real("E04357", self.RESTATED)
        events, _ = C.detect_events(rows, bps_path=True)
        assert [(e.year, e.source, e.canonical) for e in events] == [(2025, "bps", 2.0)]
        shares, dps, _ = C.basis_lags(rows, events)
        assert shares == {("E04357", 2025): pytest.approx(2.0)} and dps == {}

    def test_real_latest_row_e02086_in_the_ledger(self):
        """issue #753 の実例。最新行（2026）は株数 1,200 万・配当 120 円とも分割前の基準。

        market_cap 42,420 → 84,840 百万円、div_yield 3.39% → 1.695%（VIEW が ×2 / ÷2 する）。
        """
        cc = TestConsistencyCrossCheck
        rows = []
        for r in real_rows("E02086", cc.BUFFALO):
            d, px, mc = self.BUFFALO_MARKET[r.year]
            rows.append(r._replace(dps=d, stock_price=px, market_cap=mc))
        led = C.compute_ledger(rows, official=cc.BUFFALO_OFFICIAL, coverage={}, series={}, pending=None,
                               consistency_crosscheck=True)
        assert led.shares_lags == {("E02086", 2026): pytest.approx(2.0)}
        assert led.dps_lags == {("E02086", 2026): pytest.approx(2.0)}
        assert led.stats["basis_lag"]["n_shares_lag"] == 1
        by_year = {r["year"]: r for r in led.factor_rows()}
        latest = by_year[2026]
        assert (latest["factor"], latest["shares_lag"], latest["dps_lag"],
                latest["n_events"], latest["kinds"]) == (1.0, 2.0, 2.0, 0, None)
        assert 42420.0 * latest["shares_lag"] == pytest.approx(84840.0)
        assert 3.39 / latest["dps_lag"] == pytest.approx(1.695)
        # それより前の行は遅れを持たない（F だけ）
        assert {(r["shares_lag"], r["dps_lag"]) for y, r in by_year.items() if y < 2026} == {(1.0, 1.0)}

    def test_real_shimamura_2024_is_the_split_year_row(self):
        """E03137 しまむら。2024 の 1 株指標は分割後・株数は 2025 に追随＝2024 行に株数の遅れ 2.0。

        検体に株価と時価総額は無いので、収集が計算するのと同じ形（株価 × 株数）に揃える。
        """
        rows = [r._replace(market_cap=r.stock_price * r.issued_shares / 1e6)
                for r in TestBpsPath()._rows()]
        led = C.compute_ledger(rows, official={}, coverage={}, series={}, pending=None)
        assert led.shares_lags == {("E03137", 2024): pytest.approx(2.0)}

    def test_factor_rows_skip_only_rows_where_everything_is_one(self):
        led = C.compute_ledger(self._post_period_rows(), official={}, coverage={}, series={}, pending=None)
        assert [(r["year"], r["factor"], r["shares_lag"], r["dps_lag"], r["n_events"], r["kinds"])
                for r in led.factor_rows()] == [
            (2020, 2.0, 1.0, 1.0, 1, "split"),
            (2021, 1.0, 2.0, 2.0, 0, None),      # 分割した年の行: F は 1.0 のまま遅れだけ
        ]                                        # 2022 は3つとも 1.0 なので持たない


class TestMatchEvent:
    E = dict(prev_period_end="2023-03-31", period_end="2024-03-31")

    def test_official_factor_is_inverted(self):
        """公式の AdjFactor は過去株価に掛ける係数。1:2 分割は 0.5 で返る。"""
        e = ev(2024, canonical=2.0, sh_ratio=2.0, **self.E)
        r = C.match_event(e, [("2023-10-02", 0.5)])
        assert r.status == "agree"
        assert r.official == pytest.approx(2.0)

    def test_two_events_in_one_window_multiply(self):
        e = ev(2024, canonical=4.0, sh_ratio=4.0, **self.E)
        r = C.match_event(e, [("2023-10-02", 0.5), ("2023-11-01", 0.5)])
        assert r.status == "agree" and r.n_official_events == 2

    def test_no_official_event(self):
        e = ev(2024, canonical=2.0, sh_ratio=2.0, **self.E)
        assert C.match_event(e, []).status == "no_official_event"

    def test_window_slack_controls_inclusion(self):
        e = ev(2024, canonical=2.0, sh_ratio=2.0, **self.E)
        assert C.match_event(e, [("2024-08-01", 0.5)]).status == "no_official_event"
        assert C.match_event(e, [("2024-08-01", 0.5)],
                             slack_days=180).status == "agree"

    def test_event_window_absorbs_the_period_shift(self):
        e = ev(2024, **self.E)
        assert C.event_window(e, slack_days=45) == ("2023-02-14", "2024-05-15")

    def test_in_coverage_requires_the_whole_window(self):
        """窓が契約期間へ**完全に**収まるときだけ判定できる。

        抽出をこの条件で絞らないと、大半が out_of_coverage に落ちて分母が消える
        （実測 2026-09-12: 30件中 21件が窓外で分母 9 まで縮んだ）。
        """
        e = ev(2024, **self.E)
        assert C.in_coverage(e, ("2023-01-01", "2026-06-20")) is True
        assert C.in_coverage(e, ("2024-06-20", "2026-06-20")) is False   # 窓の頭が外
        assert C.in_coverage(e, ("2023-01-01", "2024-03-31")) is False   # 窓の尻が外
        assert C.in_coverage(e, None) is True                            # 窓を知らなければ通す

    def test_out_of_coverage_is_excluded(self):
        """契約窓の外は分母から外す。混ぜると一致率が理由なく下がる。"""
        e = ev(2019, canonical=2.0, sh_ratio=2.0,
               prev_period_end="2018-03-31", period_end="2019-03-31")
        r = C.match_event(e, [("2018-10-01", 0.5)],
                          coverage=("2020-01-01", "2026-09-01"))
        assert r.status == "out_of_coverage"

    def test_snap_is_credited_separately_from_raw(self):
        """生比では外れ、スナップ後で合う＝スナップが効いた証拠。別ラベルで数える。"""
        # 実測の 4.7891 は 5.0 へ寄り、公式 0.2（= 1:5）と一致する
        e = ev(2024, canonical=5.0, sh_ratio=4.7891, **self.E)
        assert C.match_event(e, [("2023-10-02", 0.2)]).status == "agree"
        # 残差が突合許容（5%）より大きい合成では、生比だけが合う。スナップの当否が数字に出る
        e2 = ev(2024, canonical=5.0, sh_ratio=4.5, **self.E)
        r = C.match_event(e2, [("2023-10-02", 1 / 4.5)])
        assert r.status == "agree_raw_only"

    def test_magnitude_disagreement(self):
        e = ev(2024, canonical=2.0, sh_ratio=2.0, **self.E)
        assert C.match_event(e, [("2023-10-02", 0.2)]).status == "disagree_magnitude"

    def test_bps_event_is_matched_on_the_lagged_shares_ratio(self):
        """第2経路の生比は倍率を決めた量＝翌年の株数比（#659）。

        `bps_ratio` を生比に使っていた頃の意味のままにすると、`agree_raw_only` が
        「もう倍率に使っていない量では合う」を数えることになり、指標が黙って壊れる。
        """
        e = ev(2024, canonical=2.0, sh_ratio=1.0, **self.E)._replace(
            source="bps", bps_ratio=1.7036, lagged_sh_ratio=2.0)
        r = C.match_event(e, [("2023-10-02", 0.5)])
        assert r.status == "agree"
        assert r.raw_detected == pytest.approx(2.0)

    def test_bps_event_without_a_lagged_row_is_matched_on_the_official_ratio(self):
        """翌年の行が無く公式で倍率を決めたイベント（#661）の生比は公式の比。bps 比へ落ちない。"""
        e = ev(2024, canonical=2.0, sh_ratio=1.0, **self.E)._replace(
            source="bps", bps_ratio=1.7036, official_ratio=2.0)
        assert C.match_event(e, [("2023-10-02", 0.5)]).raw_detected == pytest.approx(2.0)


class TestBarsSpans:
    """公式の日次バーを受け取った区間 — Issue #668。「イベントが無い」と読めるのはこの中だけ。"""

    def _bars(self, *dates):
        return [{"Date": d, "AdjFactor": 1.0} for d in dates]

    def test_consecutive_bars_make_one_span(self):
        # 年末年始の休場（2024-12-31〜2025-01-03）をまたいでも1本（暦日 6 日）
        got = C.bars_spans(self._bars("2024-12-27", "2024-12-30", "2025-01-06", "2025-01-07"))
        assert got == [("2024-12-27", "2025-01-07", 4)]

    def test_long_gap_splits_the_span(self):
        """取得漏れ・売買停止の中で起きたイベントを見落としうるので、空白をまたいで1本にしない。"""
        got = C.bars_spans(self._bars("2025-01-06", "2025-01-07", "2025-02-03", "2025-02-04"))
        assert got == [("2025-01-06", "2025-01-07", 2), ("2025-02-03", "2025-02-04", 2)]

    def test_gap_of_exactly_the_limit_does_not_split(self):
        d0 = date(2025, 3, 3)
        d1 = d0 + timedelta(days=C.MAX_BAR_GAP_DAYS)
        assert C.bars_spans(self._bars(d0.isoformat(), d1.isoformat())) == [
            (d0.isoformat(), d1.isoformat(), 2)]
        d2 = d0 + timedelta(days=C.MAX_BAR_GAP_DAYS + 1)
        assert len(C.bars_spans(self._bars(d0.isoformat(), d2.isoformat()))) == 2

    def test_zero_bars_is_no_span(self):
        """**E03474（3032）は契約窓で 0 本**（2026-09-14 実測）。「イベントが無い」と同じ形で返るので、
        区間を作らない＝公式で確かめたことにしない。"""
        assert C.bars_spans([]) == []
        assert C.bars_spans([{"AdjFactor": 1.0}]) == []          # Date の無い行は数えない

    def test_order_and_duplicates_do_not_matter(self):
        got = C.bars_spans(self._bars("2025-01-08", "2025-01-06", "2025-01-07", "2025-01-07"))
        assert got == [("2025-01-06", "2025-01-08", 3)]


class TestMergeSpans:
    def test_overlapping_and_adjacent_spans_merge(self):
        """取り込みを回すたびに区間を追記するので、同じ社に重なる行が並ぶ。読む側で1本にする。"""
        got = C.merge_spans([("2025-01-01", "2025-06-30"), ("2024-06-24", "2025-03-01"),
                             ("2025-07-01", "2025-08-01")])
        assert got == [("2024-06-24", "2025-08-01")]

    def test_disjoint_spans_stay_apart(self):
        got = C.merge_spans([("2025-02-03", "2025-03-01"), ("2024-06-24", "2025-01-07")])
        assert got == [("2024-06-24", "2025-01-07"), ("2025-02-03", "2025-03-01")]

    def test_bars_spans_output_can_be_passed_as_is(self):
        assert C.merge_spans([("2024-06-24", "2026-06-22", 486)]) == [("2024-06-24", "2026-06-22")]
        assert C.merge_spans([]) == []


class TestWindowConfirmed:
    # 窓 = (2025-03-31 - 45日, 2026-03-31 + 45日] = (2025-02-14, 2026-05-15]
    E = dict(prev_period_end="2025-03-31", period_end="2026-03-31")

    def test_window_inside_a_span(self):
        e = ev(2026, **self.E)
        assert C.window_confirmed(e, [("2024-06-24", "2026-06-22")]) is True

    @pytest.mark.parametrize("spans", [
        [("2025-03-01", "2026-06-22")],        # 窓の頭が外（途中から上場した社）
        [("2024-06-24", "2026-05-14")],        # 窓の尻が外
        [("2024-06-24", "2025-09-30"), ("2025-10-20", "2026-06-22")],   # 空白で切れた2本
        [],
        None,
    ])
    def test_window_not_inside_any_span(self, spans):
        assert C.window_confirmed(ev(2026, **self.E), spans) is False

    def test_unmerged_spans_must_be_merged_first(self):
        spans = [("2024-06-24", "2025-10-01"), ("2025-10-02", "2026-06-22")]
        assert C.window_confirmed(ev(2026, **self.E), spans) is False
        assert C.window_confirmed(ev(2026, **self.E), C.merge_spans(spans)) is True


class TestOfficialAbsence:
    """第1経路のイベントを、公式に分割が無いと**確かめられた**ときだけ外す — Issue #668。

    検体は `financial_records` の実値（`TestEquityCheck.NSG`）と、J-Quants から実際に返った区間
    （2026-09-14・契約窓 2024-06-22〜2026-06-22）。

        E01121 日本板硝子（5202） | バー 486 本 2024-06-24〜2026-06-22 | AdjFactor イベント 0 件
        E03474 ゴルフ・ドゥ（3032）| バー 0 本（J-Quants が扱っていない・2026-08-08 上場廃止）

    E01121 は #657 の全数突合で偽陽性と確定したが、純資産比（x1.3027）では落とせなかった社。
    """

    SPAN = [("2024-06-24", "2026-06-22")]
    # E03474 の実値（2025→2026 で株数がちょうど 2 倍・bps はほぼ半分）。eps は検体に無いので既定値
    GOLF_DO = ((2025, 2605642.0, 311.94, 822899000.0), (2026, 5211284.0, 169.82, 878844000.0))

    def _nsg(self):
        return TestEquityCheck()._rows(TestEquityCheck.NSG, "E01121")

    def _golf_do(self):
        return [row(y, sh, bps, equity=eq, ec="E03474") for y, sh, bps, eq in self.GOLF_DO]

    def test_confirmed_absence_rejects_the_known_false_positive(self):
        rows = self._nsg()
        before, _ = C.detect_events(rows, official_events={})
        assert [(e.year, e.kind, e.source) for e in before] == [(2026, "composite", "shares")]

        events, stats = C.detect_events(rows, official_events={},
                                        official_coverage={"E01121": self.SPAN})
        assert events == []
        oa = stats["official_absence"]
        assert oa["enabled"] is True and oa["n_companies_with_record"] == 1
        assert oa["n_rejected"] == 1
        r = oa["rejected"][0]
        assert (r["edinet_code"], r["year"], r["prev_year"], r["kind"]) == (
            "E01121", 2026, 2025, "composite")
        assert r["canonical"] == pytest.approx(1.5)
        assert r["window"] == ("2025-02-14", "2026-05-15")

    def test_zero_bars_company_is_kept(self):
        """**E03474 は公式のバーが 0 本なので区間が無い**。#657 の突合はこれを偽陽性に数えていたが、
        「分割が無かった」とは読めないので今日までどおり採る。"""
        rows = self._golf_do()
        base, _ = C.detect_events(rows)
        assert [(e.year, e.kind) for e in base] == [(2026, "split")]
        spans = C.bars_spans([])
        for coverage in ({}, {"E03474": spans}):
            events, stats = C.detect_events(rows, official_events={}, official_coverage=coverage)
            assert events == base
            assert stats["official_absence"]["n_rejected"] == 0

    def test_official_event_inside_the_window_keeps_the_event(self):
        """公式にイベントがあれば（倍率が違っても、#652 のような分割以外の事象でも）補正を残す。"""
        events, stats = C.detect_events(
            self._nsg(), official_events={"E01121": [("2025-09-29", 1 / 1.5)]},
            official_coverage={"E01121": self.SPAN})
        assert [(e.year, e.kind) for e in events] == [(2026, "composite")]
        assert stats["official_absence"]["n_rejected"] == 0

    @pytest.mark.parametrize("span", [
        [("2025-03-03", "2026-06-22")],        # 窓の頭が区間の外
        [("2024-06-24", "2026-05-01")],        # 窓の尻が区間の外
    ])
    def test_window_sticking_out_of_the_span_keeps_the_event(self, span):
        """区間の外で起きた分割は公式が返さない。窓が区間に収まらなければ不在を読まない。"""
        events, stats = C.detect_events(self._nsg(), official_events={},
                                        official_coverage={"E01121": span})
        assert len(events) == 1
        assert stats["official_absence"]["n_rejected"] == 0

    def test_record_of_another_company_does_not_apply(self):
        events, _ = C.detect_events(self._nsg(), official_events={},
                                    official_coverage={"E09999": self.SPAN})
        assert len(events) == 1

    def test_none_reproduces_the_previous_behaviour(self):
        """`official_coverage=None`（測定器の CLI・記録表が無い頃）は #672 と1件も違わない。"""
        rows = self._nsg() + self._golf_do() + TestBpsPath()._rows()
        base, base_stats = C.detect_events(rows, official_events={})
        events, stats = C.detect_events(rows, official_events={}, official_coverage=None)
        assert events == base
        assert stats["official_absence"] == {"enabled": False, "n_companies_with_record": 0,
                                             "n_rejected": 0, "rejected": []}
        assert base_stats["bps_path"] == stats["bps_path"]

    def test_coverage_without_official_events_is_rejected(self):
        """不在を読む相手（公式イベント）が無いのに判定したことにしない。"""
        with pytest.raises(ValueError):
            C.detect_events(self._nsg(), official_coverage={"E01121": self.SPAN})

    def test_bps_path_is_not_affected(self):
        """第2経路には掛けない。期末後・提出前の分割を1株指標だけが先取りする社を拾う経路で、
        効力日がイベント窓の外に出うる（同じ窓の不在は「分割が無い」の証拠にならない）。"""
        # 2021 に bps / eps が半分・株数は据え置き、2022 に株数 x2。窓 (2020-02-15, 2021-05-15]
        rows = [row(2020, 1000.0, 200.0, eps=20.0), row(2021, 1000.0, 100.0, eps=10.0),
                row(2022, 2000.0, 100.0, eps=10.0)]
        base, _ = C.detect_events(rows, bps_path=True, official_events={})
        assert [(e.year, e.source) for e in base] == [(2021, "bps")]
        events, stats = C.detect_events(rows, bps_path=True, official_events={},
                                        official_coverage={"E00001": [("2019-01-04", "2023-06-30")]})
        assert events == base
        assert stats["official_absence"]["n_rejected"] == 0


class TestEquityCheck:
    """第1経路の純資産総額チェック — Issue #657。

    検体は `financial_records` の実値をそのまま写した（2026-09-13・接続先 local）。

        E01121 日本板硝子 | year | issued_shares | bs_bps  | pl_eps  | bs_total_equity
                          | 2025 |    91,568,599 | 3182.04 | -173.20 | 142,411,000,000
                          | 2026 |   142,341,906 | 2230.45 |   44.51 | 185,519,000,000
        E05716 地域新聞社 | 2024 |     2,670,276 |  113.20 |    1.55 |     302,271,000
                          | 2025 |     3,741,914 |   87.22 |    5.52 |     653,233,000
        E01777 ソニーG    | 2024 | 1,261,231,889 | 2661.69 |  788.29 | 7,756,105,000,000
                          | 2025 | 6,149,810,645 |  540.61 |  188.71 | 8,510,151,000,000

    **この信号で分離できるのは `bs_bps` と純資産総額が食い違う社だけ**である。
    `bps逆比 / 株数比 = 1 / 純資産比` なので、`bs_bps ≈ 純資産 / 株数` が成り立つ社では
    bps の交差検証（許容 15%）が既に「純資産の伸びが ±15% 程度」を見ている。E01121 は
    `(bps逆比/株数比) x 純資産比 = 1.196`、E05716 は 2.002 で、ここが食い違っている。
    """

    NSG = ((2025, 91568599.0, 3182.04, -173.2, 142411000000.0),
           (2026, 142341906.0, 2230.45, 44.51, 185519000000.0))
    CHIIKI = ((2024, 2670276.0, 113.2, 1.55, 302271000.0),
              (2025, 3741914.0, 87.22, 5.52, 653233000.0))
    SONY = ((2024, 1261231889.0, 2661.69, 788.29, 7756105000000.0),
            (2025, 6149810645.0, 540.61, 188.71, 8510151000000.0))

    def _rows(self, table, ec):
        return [row(y, sh, bps, eps=eps, equity=eq, ec=ec) for y, sh, bps, eps, eq in table]

    @pytest.mark.parametrize("table,ec,eq_ratio", [
        (NSG, "E01121", 1.3027), (CHIIKI, "E05716", 2.1611)])
    def test_equity_jump_rejects_the_known_false_positives(self, table, ec, eq_ratio):
        """株数と同じ向きに純資産が許容を超えて動いた。増資と読んで採らない。"""
        rows = self._rows(table, ec)
        off, _ = C.detect_events(rows, bps_path=False, equity_tol=None)
        assert len(off) == 1 and off[0].kind == "composite"          # 今日までは採っていた
        assert off[0].equity_ratio == pytest.approx(eq_ratio, abs=1e-4)
        on, stats = C.detect_events(rows, bps_path=False, equity_tol=0.25)
        assert on == []
        eq = stats["equity"]
        assert eq["enabled"] is True and eq["tol"] == 0.25
        assert eq["n_rejected"] == 1 and eq["rejected_by_kind"] == {"composite": 1}
        assert [(r["edinet_code"], r["year"]) for r in eq["rejected"]] == [(ec, table[1][0])]
        assert eq["rejected"][0]["equity_ratio"] == pytest.approx(eq_ratio, abs=1e-4)

    def test_real_split_with_organic_growth_is_kept(self):
        """ソニーG の 1:5。純資産は業績で +9.7% 伸びているが、許容の内側なので残る。"""
        events, stats = C.detect_events(self._rows(self.SONY, "E01777"),
                                        bps_path=False, equity_tol=0.15)
        assert [(e.year, e.canonical, e.kind) for e in events] == [(2025, 5.0, "composite")]
        assert events[0].equity_ratio == pytest.approx(1.0972, abs=1e-4)
        assert stats["equity"]["n_rejected"] == 0

    def test_equity_falling_while_shares_rise_is_not_evidence_of_issuance(self):
        """赤字・減損で純資産が減るのは増資の証拠にならない。片側でしか判定しない。"""
        rows = [row(2020, 1000.0, 200.0, equity=200000.0),
                row(2021, 2000.0, 100.0, equity=100000.0)]
        events, stats = C.detect_events(rows, bps_path=False, equity_tol=0.25)
        assert len(events) == 1
        assert events[0].equity_ratio == pytest.approx(0.5)
        assert stats["equity"]["n_rejected"] == 0

    def test_reverse_direction_rejects_a_same_direction_drop(self):
        """併合側は株数と純資産が一緒に減ったときに落ちる（減資・自己株式の取得）。"""
        rows = [row(2020, 2000.0, 100.0, equity=200000.0),
                row(2021, 1000.0, 200.0, equity=100000.0)]
        assert C.detect_events(rows, bps_path=False, equity_tol=0.25)[0] == []
        flat = [row(2020, 2000.0, 100.0, equity=200000.0),
                row(2021, 1000.0, 200.0, equity=200000.0)]
        events, _ = C.detect_events(flat, bps_path=False, equity_tol=0.25)
        assert len(events) == 1 and events[0].kind == "reverse"

    @pytest.mark.parametrize("eq_prev,eq_cur", [(None, 100000.0), (200000.0, None),
                                                (0.0, 100000.0), (-5.0, 100000.0)])
    def test_unknown_equity_keeps_the_event_and_is_counted(self, eq_prev, eq_cur):
        """判定できない社を「増資でない」とも「増資だ」とも読まない。今日までどおり採って数える。"""
        rows = [row(2020, 1000.0, 200.0, equity=eq_prev), row(2021, 2000.0, 100.0, equity=eq_cur)]
        events, stats = C.detect_events(rows, bps_path=False, equity_tol=0.25)
        assert len(events) == 1 and events[0].equity_ratio is None
        assert stats["equity"]["n_unknown"] == 1
        assert stats["equity"]["n_rejected"] == 0

    def test_unknown_is_not_counted_when_the_check_is_off(self):
        rows = [row(2020, 1000.0, 200.0), row(2021, 2000.0, 100.0)]
        _, stats = C.detect_events(rows, bps_path=False, equity_tol=None)
        assert stats["equity"] == {"enabled": False, "tol": None, "n_rejected": 0,
                                   "rejected_by_kind": {}, "n_unknown": 0, "rejected": []}

    def test_disabled_check_reproduces_the_previous_behaviour(self):
        """`equity_tol=None` は #659 までの検出と 1 件も違わないこと（倍率・種別・経路）。"""
        rows = (self._rows(self.NSG, "E01121") + self._rows(self.CHIIKI, "E05716")
                + self._rows(self.SONY, "E01777") + TestBpsPath()._rows())
        plain = [r._replace(bs_total_equity=None) for r in rows]
        a, _ = C.detect_events(rows, equity_tol=None)
        b, _ = C.detect_events(plain, equity_tol=None)
        strip = lambda evs: [e._replace(equity_ratio=None) for e in evs]  # noqa: E731
        assert strip(a) == strip(b)
        assert len(a) == 4

    def test_bps_path_is_not_gated(self):
        """第2経路は倍率を翌年の株数から取る別の主張なので、純資産比では落とさない。"""
        rows = [row(y, sh, bps, eps=eps, ec="E03137", equity=eq) for (y, sh, bps, eps), eq
                in zip(TestBpsPath.SHIMAMURA, (1.0e11, 1.0e11, 3.0e11, 3.0e11))]
        a, _ = C.detect_events(rows, bps_path=True, equity_tol=None)
        b, _ = C.detect_events(rows, bps_path=True, equity_tol=0.15)
        assert a == b and [(e.year, e.source) for e in b] == [(2024, "bps")]

    def test_rejected_pair_can_still_be_taken_by_the_bps_path(self):
        """第1経路が落としたペアを第2経路が独立に拾うことは妨げない（畳む規則と揃える）。

        2021 は株数 x2・bps 半減・純資産 x2（増資型）。2022 に株数がもう一度 x2 になり、
        bps 経路は「2021 に 1 株指標が動き、翌年に株数が追随した」と主張する。
        """
        rows = [row(2020, 1000.0, 200.0, eps=20.0, equity=200000.0),
                row(2021, 2000.0, 100.0, eps=10.0, equity=400000.0),
                row(2022, 4000.0, 100.0, eps=10.0, equity=400000.0)]
        events, stats = C.detect_events(rows, bps_path=True, equity_tol=0.25)
        assert [(e.year, e.source) for e in events] == [(2021, "bps")]
        assert stats["equity"]["n_rejected"] == 1

    # E36173 の実値（2026-09-13・接続先 local）。純資産 x1.9848 だが Yahoo に 2023-05-16 の
    # 1:2 分割がある本物。**既定の許容を 1.0 より下げられない理由そのもの**（決定4-4）。
    E36173 = ((2022, 4939380.0, 175.99, -53.7, 879146000.0),
              (2023, 10072890.0, 94.1, -20.47, 1744943000.0))

    def test_default_drops_only_what_the_census_allowed(self):
        """既定（1.0）で落ちるのは E05716 だけ。E01121 は偽陽性と確定しているが残る。

        E01121 を落とせる許容（< 0.30）では、本物の E36173 も一緒に落ちる。
        """
        assert C.DEFAULT_EQUITY_TOL == 1.0
        rows = (self._rows(self.NSG, "E01121") + self._rows(self.CHIIKI, "E05716")
                + self._rows(self.E36173, "E36173") + self._rows(self.SONY, "E01777"))
        events, stats = C.detect_events(rows)
        assert sorted(e.edinet_code for e in events if e.source == "shares") == [
            "E01121", "E01777", "E36173"]
        assert [r["edinet_code"] for r in stats["equity"]["rejected"]] == ["E05716"]
        # 0.25 まで下げると本物の E36173 を巻き込む
        _, low = C.detect_events(rows, equity_tol=0.25)
        assert {r["edinet_code"] for r in low["equity"]["rejected"]} >= {"E01121", "E36173"}

    def test_default_is_declared_in_one_place(self):
        """既定は定数1つ。`rebuild_split_adjustment_factors` は書き写さずこれに従う。"""
        import inspect
        sig = inspect.signature(C.detect_events)
        assert sig.parameters["equity_tol"].default == C.DEFAULT_EQUITY_TOL

    def test_annual_row_still_accepts_twelve_positional_fields(self):
        """`collector_prices` とテストの位置指定生成（12 列）を壊さない。"""
        r = C.AnnualRow("E1", 2020, "2020-03-31", 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0)
        assert r.bs_total_equity is None



class TestOfficialBacksTheSplit:
    """公式 `AdjFactor` を分割の裏付けと倍率に使う — Issue #1445・ADR-0055 決定4-16。

    - A: 株数の比が公式と合い、1株指標も同じ年に動いていれば、1株純資産の比が 15% の許容の外でも採る
    - B: 期末後分割で翌年の株数が整合度と合わず、公式が合うなら、公式の倍率で採る
    - C: 採った第1経路の倍率が公式と違えば、公式のバーが窓を覆う社に限り公式の倍率へ置き換える

    検体は `financial_records` と `jquants_adj_factor_events` の実値（2026-12-14・接続先 local）。
    """

    # E01330。1:4 分割（権利落ち 2025-09-29）の年に純資産が 1.2 倍。株数 4.000 倍に対し 1株純資産は 1/3.351
    EQUITY_GREW = ((2024, "2024-03-31", 48328193.0, 5745.42, 287.38, 302046000000.0),
                   (2025, "2025-03-31", 46328193.0, 6421.37, 585.97, 319588000000.0),
                   (2026, "2026-03-31", 185312772.0, 1916.24, 214.75, 384866000000.0))
    EQUITY_GREW_OFFICIAL = {"E01330": [("2025-09-29", 0.25)]}
    # E35614。1:2 を 2 年続けて期中に行った（権利落ち 2024-10-30 と 2025-10-30・7 月期）
    TWICE = ((2023, "2023-07-31", 5951800.0, 1195.86, 166.09, 7132380000.0),
             (2024, "2024-07-31", 5975600.0, 1483.03, 308.83, 8877647000.0),
             (2025, "2025-07-31", 11968400.0, 925.01, 199.37, 11085182000.0),
             (2026, "2026-07-31", 23972000.0, 551.2, 98.9, 13227000000.0))
    TWICE_OFFICIAL = {"E35614": [("2024-10-30", 0.5), ("2025-10-30", 0.5)]}
    # E34729。1:2 を 2 年続けて**期末の直後**に効力発生（権利落ち 2024-08-29 と 2025-08-28・8 月期）。
    # 2025 年の株数 2.012 倍は前の年の分割の追いつきで、2025 年の分割ではない
    TWICE_AFTER_YEAR_END = ((2023, "2023-08-31", 7439100.0, 830.39, 155.95, 6176908000.0),
                            (2024, "2024-08-31", 7450800.0, 512.69, 104.31, 7639325000.0),
                            (2025, "2025-08-31", 14993100.0, 325.99, 81.34, 9797903000.0),
                            (2026, "2026-08-31", 30091000.0, 397.06, 83.07, 12008489000.0))
    TWICE_AFTER_YEAR_END_OFFICIAL = {"E34729": [("2024-08-29", 0.5), ("2025-08-28", 0.5)]}
    # E34289。1:2（権利落ち 2025-08-28・8 月期）で、翌年の株数 2.485 倍には増資が混ざる。整合度は 2.044
    ISSUED_NEXT_YEAR = ((2024, "2024-08-31", 9859947.0, 2729.17, 541.68, 27739576000.0),
                        (2025, "2025-08-31", 9905629.0, 1830.18, 520.37, 38193000000.0),
                        (2026, "2026-08-31", 24618929.0, 3531.57, 709.49, 87836000000.0))
    ISSUED_NEXT_YEAR_OFFICIAL = {"E34289": [("2025-08-28", 0.5)]}
    # E01234。1:4（権利落ち 2025-06-27）と自己株式の消却で株数は 3.376 倍＝定番比 3 へ寄っていた
    CANCELLED = ((2024, "2024-03-31", 19886675.0, 12712.37, 334.03, 262010000000.0),
                 (2025, "2025-03-31", 19109187.0, 12142.53, 398.02, 243398000000.0),
                 (2026, "2026-03-31", 64520820.0, 3690.48, 170.63, 248926000000.0))
    CANCELLED_OFFICIAL = {"E01234": [("2025-06-27", 0.25)]}
    SPAN = [("2024-06-24", "2026-06-22")]

    @staticmethod
    def _factors(rows, events):
        return {k[1]: f for k, f in C.cumulative_factors(rows, events).items()}

    # ── A ──
    def test_split_in_a_year_of_equity_growth_is_taken_with_the_official_ratio(self):
        rows = real_rows("E01330", self.EQUITY_GREW)
        assert C.detect_events(rows, official_events={})[0] == []      # 公式が無ければ今までどおり採らない
        events, stats = C.detect_events(rows, official_events=self.EQUITY_GREW_OFFICIAL)
        assert [(e.year, e.source, e.kind, e.cross_check) for e in events] == [
            (2026, "shares", "split", "official")]
        assert events[0].canonical == pytest.approx(4.0)
        assert self._factors(rows, events) == {2024: pytest.approx(4.0), 2025: pytest.approx(4.0), 2026: 1.0}
        assert [(d["edinet_code"], d["year"]) for d in stats["official_basis"]["confirmed"]] == [("E01330", 2026)]

    def test_the_official_ratio_must_match_the_share_count(self):
        """公式が 1:2 なら、株数 4 倍の残りは増資。倍率を決められないので採らない。"""
        rows = real_rows("E01330", self.EQUITY_GREW)
        events, stats = C.detect_events(rows, official_events={"E01330": [("2025-09-29", 0.5)]})
        assert events == [] and stats["official_basis"]["confirmed"] == []

    def test_per_share_values_must_move_in_the_same_year(self):
        """株数だけが動いた年（前の年の期末後分割の追いつき）は、公式が窓の余裕に入っていても採らない。

        1株指標はもう前の年に書き直されている。採ると前の年の行に F が余計に掛かる。"""
        rows = [row(2024, 1000.0, 200.0, equity=200000.0, eps=None),
                row(2025, 1000.0, 100.0, equity=200000.0, eps=None),
                row(2026, 2000.0, 100.0, equity=200000.0, eps=None)]
        events, _ = C.detect_events(rows, official_events={"E00001": [("2025-03-28", 0.5)]},
                                    consistency_crosscheck=False)
        assert events == []

    def test_unknown_equity_is_not_taken(self):
        rows = [r._replace(bs_total_equity=None) for r in real_rows("E01330", self.EQUITY_GREW)]
        assert C.detect_events(rows, official_events=self.EQUITY_GREW_OFFICIAL)[0] == []

    def test_two_consecutive_in_period_splits_are_both_counted(self):
        """2025 年の組は第2経路が翌年の株数で 1 件にまとめていた。両方が期中の分割なので 2 件になる。"""
        rows = real_rows("E35614", self.TWICE)
        before, _ = C.detect_events(rows, official_events={})
        assert self._factors(rows, before) == {2023: 2.0, 2024: 2.0, 2025: 1.0, 2026: 1.0}
        events, _ = C.detect_events(rows, official_events=self.TWICE_OFFICIAL)
        assert [(e.year, e.source) for e in events] == [(2025, "shares"), (2026, "shares")]
        assert self._factors(rows, events) == {2023: pytest.approx(4.0), 2024: pytest.approx(4.0),
                                               2025: pytest.approx(2.0), 2026: 1.0}

    def test_share_move_used_by_the_previous_year_is_not_reused(self):
        """2025 年の株数の動きは 2024 年の分割が使っている。第1経路が採ると 2024 年の分割が消えて入れ替わるだけになる。

        公式が今年の分だけ残っていても（前の年の分が取得範囲の外）同じ。"""
        rows = real_rows("E34729", self.TWICE_AFTER_YEAR_END)
        for official in (self.TWICE_AFTER_YEAR_END_OFFICIAL, {"E34729": [("2025-08-28", 0.5)]}):
            events, stats = C.detect_events(rows, official_events=official)
            assert [(e.year, e.source) for e in events] == [(2024, "bps"), (2025, "bps")]
            assert stats["official_basis"]["confirmed"] == []

    def test_reverse_split_is_confirmed_too(self):
        rows = [row(2024, 10000.0, 100.0, equity=1000000.0), row(2025, 1000.0, 700.0, equity=700000.0)]
        assert C.detect_events(rows, official_events={})[0] == []
        events, _ = C.detect_events(rows, official_events={"E00001": [("2024-09-27", 10.0)]})
        assert [(e.kind, e.canonical) for e in events] == [("reverse", pytest.approx(0.1))]

    # ── B ──
    def test_official_decides_when_next_year_shares_disagree_with_consistency(self):
        rows = real_rows("E34289", self.ISSUED_NEXT_YEAR)
        before, st = C.detect_events(rows, official_events={})
        assert before == [] and st["bps_path"]["rejected"]["consistency_magnitude_mismatch"] == 1
        events, stats = C.detect_events(rows, official_events=self.ISSUED_NEXT_YEAR_OFFICIAL)
        assert [(e.year, e.source, e.canonical, e.lagged_sh_ratio) for e in events] == [(2025, "bps", 2.0, None)]
        assert "consistency_magnitude_mismatch" not in stats["bps_path"]["rejected"]
        assert [d["edinet_code"] for d in stats["official_basis"]["lagged"]] == ["E34289"]
        # 倍率の出どころは公式に数え、翌年の株数と公式の突合には混ぜない
        assert stats["bps_path"]["magnitude_source"] == {"lagged_shares": 0, "official": 1}
        assert stats["bps_path"]["official"]["crosscheck"]["agree"] == 0

    def test_official_that_disagrees_with_consistency_is_not_used(self):
        rows = real_rows("E34289", self.ISSUED_NEXT_YEAR)
        events, stats = C.detect_events(rows, official_events={"E34289": [("2025-08-28", 0.25)]})
        assert events == [] and stats["official_basis"]["lagged"] == []

    def test_agreeing_next_year_shares_keep_their_ratio(self):
        """翌年の株数が整合度と合う組は、今までどおり翌年の株数の倍率（決定4-5）。"""
        rows = real_rows("E02086", TestConsistencyCrossCheck.BUFFALO) + real_rows(
            "E02086", ((2027, "2027-03-31", 24000000.0, 1900.0, 330.0, 45000000000.0),))
        events, stats = C.detect_events(rows, official_events=TestConsistencyCrossCheck.BUFFALO_OFFICIAL)
        assert [(e.year, e.lagged_sh_ratio, e.official_ratio) for e in events] == [(2026, 2.0, None)]
        assert stats["official_basis"]["lagged"] == []

    # ── C ──
    def test_snapped_ratio_is_replaced_by_the_official_one(self):
        rows = real_rows("E01234", self.CANCELLED)
        before, _ = C.detect_events(rows, official_events=self.CANCELLED_OFFICIAL)
        assert [e.canonical for e in before] == [3.0]                 # 区間が無ければ変えない
        events, stats = C.detect_events(rows, official_events=self.CANCELLED_OFFICIAL,
                                        official_coverage={"E01234": self.SPAN})
        assert [(e.canonical, e.kind, e.source) for e in events] == [(pytest.approx(4.0), "split", "shares")]
        assert [(d["edinet_code"], d["canonical"], d["official"]) for d in stats["official_basis"]["replaced"]] == [
            ("E01234", 3.0, pytest.approx(4.0))]

    def test_partial_coverage_does_not_replace(self):
        """窓の途中からしかバーが無ければ、別の分割を見落としている恐れがあるので変えない。"""
        rows = real_rows("E01234", self.CANCELLED)
        events, _ = C.detect_events(rows, official_events=self.CANCELLED_OFFICIAL,
                                    official_coverage={"E01234": [("2025-05-01", "2026-06-22")]})
        assert [e.canonical for e in events] == [3.0]

    def test_official_event_in_the_slack_belongs_to_a_neighbour_year(self):
        """窓の余裕（前後 45 日）に隣の年の分割が入る社では、積が 2 年分になるので変えない。"""
        rows = real_rows("E01234", self.CANCELLED)
        events, _ = C.detect_events(rows, official_events={"E01234": [("2025-03-28", 0.5), ("2025-06-27", 0.25)]},
                                    official_coverage={"E01234": self.SPAN})
        assert [e.canonical for e in events] == [3.0]

    def test_agreeing_ratio_keeps_the_canonical_value(self):
        rows = [row(2024, 1000.0, 200.0), row(2025, 2010.0, 100.0), ]
        events, stats = C.detect_events(rows, official_events={"E00001": [("2024-09-27", 0.5)]},
                                        official_coverage={"E00001": [("2023-12-01", "2025-06-30")]})
        assert [(e.canonical, e.kind, e.official_ratio) for e in events] == [(2.0, "split", None)]
        assert stats["official_basis"]["replaced"] == []

    # ── 台帳 ──
    def test_withheld_event_does_not_confirm(self, monkeypatch):
        """保留の窓（#652）に入る公式イベントは、裏付けにも倍率にも使わない。"""
        monkeypatch.setitem(C.WITHHELD_OFFICIAL_ADJUSTMENTS, "E01330",
                            (("2025-09-01", "2025-10-31", 0.25, "検体"),))
        led = C.compute_ledger(real_rows("E01330", self.EQUITY_GREW), official=self.EQUITY_GREW_OFFICIAL,
                               coverage={}, series={}, pending=None)
        assert led.events == []

    def test_ttm_counts_the_confirmed_split_once(self):
        led = C.compute_ledger(real_rows("E01330", self.EQUITY_GREW), official=self.EQUITY_GREW_OFFICIAL,
                               coverage={}, series={}, pending=None)
        assert C.factor_after(led.windows_by_company()["E01330"], date(2024, 11, 14)) == pytest.approx(4.0)


class TestPriorLagAndImpliedRatio:
    """前の年の追いつきを除いた整合度と、逆算の比での公式の照合 — Issue #1447・ADR-0055 決定4-17。

    - 2 年続けて期末後に分割すると、前の年の分割に株数が追いついた分が今年のずれを打ち消し、整合度が 1 に見える。
      前の年の倍率を掛け戻してから見る
    - 自己株式の消却で発行済株式数が減ると整合度が膨らむ。公式との照合は、発行済株式数を使わない逆算の比
      （純資産 ÷ 1株純資産 の前年比）でも認める

    検体は `financial_records` と `jquants_adj_factor_events` の実値（2026-12-14・接続先 local）。
    """

    CONSECUTIVE = TestOfficialBacksTheSplit.TWICE_AFTER_YEAR_END
    CONSECUTIVE_OFFICIAL = TestOfficialBacksTheSplit.TWICE_AFTER_YEAR_END_OFFICIAL
    # E34729 の (year, dps, stock_price, market_cap)
    CONSECUTIVE_MARKET = {2023: (13.0, 562.0, 4180.77), 2024: (28.0, 689.5, 5137.33),
                          2025: (19.0, 947.0, 14198.47), 2026: (13.0, 1325.0, 39870.57)}
    # E02258。1:2（権利落ち 2026-03-30・3 月期）の年に自己株式を消却し、発行済株式数が 0.860 倍。整合度 2.324・
    # 逆算の比 1.999
    CANCELLED = ((2024, "2024-03-31", 6045326.0, 6396.34, 303.94, 36010000000.0),
                 (2025, "2025-03-31", 6045326.0, 6526.8, 391.71, 31578000000.0),
                 (2026, "2026-03-31", 5200000.0, 3609.33, 159.55, 34905000000.0))
    CANCELLED_OFFICIAL = {"E02258": [("2026-03-30", 0.5)]}

    @staticmethod
    def _factors(rows, events):
        return {k[1]: f for k, f in C.cumulative_factors(rows, events).items()}

    # ── 前の年の追いつき ──
    def test_second_post_period_split_in_a_row_is_found(self):
        """公式が無くても、翌年の株数の伸び（2.007 倍）で倍率が決まる。"""
        rows = real_rows("E34729", self.CONSECUTIVE)
        for official in (None, {}, self.CONSECUTIVE_OFFICIAL):
            events, stats = C.detect_events(rows, official_events=official)
            assert [(e.year, e.source, e.canonical, e.prior_lag) for e in events] == [
                (2024, "bps", 2.0, None), (2025, "bps", 2.0, 2.0)]
            assert events[1].consistency == pytest.approx(2.004, abs=1e-3)
            assert events[1].lagged_sh_ratio == pytest.approx(2.007, abs=1e-3)
            assert self._factors(rows, events) == {2023: 4.0, 2024: 2.0, 2025: 1.0, 2026: 1.0}
            assert [(d["edinet_code"], d["year"]) for d in stats["bps_path"]["after_prior_lag"]] == [("E34729", 2025)]

    def test_official_crosscheck_counts_each_split_once(self):
        """窓の前側の余裕には前の年の分割が入る。追いつきを除いた組は、今年の分だけと突き合わせる。"""
        _, stats = C.detect_events(real_rows("E34729", self.CONSECUTIVE), official_events=self.CONSECUTIVE_OFFICIAL)
        cc = stats["bps_path"]["official"]["crosscheck"]
        assert (cc["agree"], cc["disagree"]) == (2, 0)

    def test_second_split_in_the_latest_year_uses_the_official_ratio(self):
        """翌年の行がまだ無い年。公式の積に前の年の分割を混ぜない。公式が無ければ倍率待ちに残す。"""
        rows = real_rows("E34729", self.CONSECUTIVE[:3])
        events, _ = C.detect_events(rows, official_events=self.CONSECUTIVE_OFFICIAL)
        assert [(e.year, e.source, e.canonical, e.official_ratio) for e in events] == [
            (2024, "bps", 2.0, None), (2025, "bps", 2.0, 2.0)]
        events, stats = C.detect_events(rows, official_events={})
        assert [e.year for e in events] == [2024]
        assert [(a["edinet_code"], a["year"]) for a in stats["bps_path"]["awaiting_magnitude"]] == [("E34729", 2025)]

    def test_official_windows_of_consecutive_years_do_not_overlap(self):
        """権利落ちが期末より後の社（3 月期なら 4 月以降）でも、前の年の分割を今年の倍率に混ぜない。"""
        rows = real_rows("E34729", self.CONSECUTIVE[:3])
        events, _ = C.detect_events(rows, official_events={"E34729": [("2024-09-27", 0.5), ("2025-09-29", 0.5)]})
        assert [(e.year, e.canonical) for e in events] == [(2024, 2.0), (2025, 2.0)]
        assert C.event_window(events[0])[1] == C.event_window(events[1])[0] == "2024-10-15"
        assert C.event_window(events[1], slack_days=0) == ("2024-08-31", "2025-08-31")     # TTM の窓は変わらない

    def test_consecutive_splits_confirmed_by_prices(self):
        """E35169。公式の記録より前の 1:3 を 2 年続けて。週次の株価は 9 倍・3 倍で整数の円に戻る。"""
        rows = real_rows("E35169", ((2019, "2019-10-31", 1920000.0, 837.35, 137.74, 1607703000.0),
                                    (2020, "2020-10-31", 2048800.0, 331.9, 45.56, 2042507000.0),
                                    (2021, "2021-10-31", 6208800.0, 145.14, 35.17, 2720353000.0),
                                    (2022, "2022-10-31", 18685800.0, 200.37, 54.54, 3785531000.0)))
        events, _ = C.detect_events(rows, official_events={})
        assert self._factors(rows, events) == {2019: 9.0, 2020: 3.0, 2021: 1.0, 2022: 1.0}

    def test_catching_up_alone_is_not_a_split(self):
        """株数が追いついただけの年に、赤字で 1株純資産が大きく減っても、分割とは読まない。"""
        rows = [row(2023, 1000.0, 200.0, eps=20.0, equity=200000.0),
                row(2024, 1000.0, 100.0, eps=10.0, equity=200000.0),
                row(2025, 2000.0, 60.0, eps=-40.0, equity=120000.0),
                row(2026, 4000.0, 55.0, eps=5.0, equity=220000.0)]     # 翌年の増資（株数 2 倍）とも取り違えない
        events, _ = C.detect_events(rows, official_events={})
        assert [(e.year, e.source) for e in events] == [(2024, "bps")]

    def test_lag_of_the_second_split_is_judged_without_the_catch_up(self):
        """2025 年の株数 2.012 倍は前の年の追いつき。今年の分割は株数にも配当にもまだ入っていない。"""
        rows = [r._replace(dps=m[0], stock_price=m[1], market_cap=m[2]) for r, m in
                ((r, self.CONSECUTIVE_MARKET[r.year]) for r in real_rows("E34729", self.CONSECUTIVE))]
        events, _ = C.detect_events(rows, official_events=self.CONSECUTIVE_OFFICIAL)
        shares, dps, stats = C.basis_lags(rows, events)
        assert shares == dps == {("E34729", 2024): 2.0, ("E34729", 2025): 2.0}
        assert stats["n_shares_moved"] == 0

    def test_dividend_already_restated_last_year_has_no_catch_up(self):
        """前の行の配当が分割後の基準なら、当年との比に追いつきは入っていない。両年とも書き直す社は遅れなし。"""
        rows = [r._replace(dps=d) for r, d in zip(real_rows("E34729", self.CONSECUTIVE), (20.0, 10.0, 5.0, 5.0))]
        _, dps, stats = C.basis_lags(rows, C.detect_events(rows, official_events={})[0])
        assert dps == {} and stats["n_dps_restated"] == 2

    def test_consecutive_splits_found_by_eps_keep_their_events(self):
        """EPS 照合で既に採れている社（E00066）は、イベントも倍率も変わらない。"""
        rows = real_rows("E00066", TestInPeriodDecomposition.E00066)
        events, stats = C.detect_events(rows, official_events={})
        assert [(e.year, e.canonical, e.cross_check, e.prior_lag) for e in events] == [
            (2023, 2.0, "consistency", None), (2024, 5.0, "eps", 2.0)]
        assert stats["bps_path"]["after_prior_lag"] == []          # 追いつきを除いたから採れた組だけを数える

    # ── 逆算の比 ──
    def test_official_is_matched_by_the_implied_share_ratio(self):
        rows = real_rows("E02258", self.CANCELLED)
        before, st = C.detect_events(rows, official_events={})
        assert before == [] and [a["year"] for a in st["bps_path"]["awaiting_magnitude"]] == [2026]
        events, _ = C.detect_events(rows, official_events=self.CANCELLED_OFFICIAL)
        assert [(e.year, e.source, e.canonical, e.cross_check) for e in events] == [(2026, "bps", 2.0, "consistency")]
        assert self._factors(rows, events) == {2024: 2.0, 2025: 2.0, 2026: 1.0}

    def test_implied_ratio_still_decides_after_the_next_year_arrives(self):
        """翌年の株数（2.0 倍）は整合度 2.324 と食い違う。公式が逆算の比と合うので、入ったままになる。"""
        rows = real_rows("E02258", self.CANCELLED + (
            (2027, "2027-03-31", 10400000.0, 3700.0, 170.0, 35780000000.0),))
        assert C.detect_events(rows, official_events={})[0] == []
        events, stats = C.detect_events(rows, official_events=self.CANCELLED_OFFICIAL)
        assert [(e.year, e.canonical, e.official_ratio) for e in events] == [(2026, 2.0, 2.0)]
        assert [d["edinet_code"] for d in stats["official_basis"]["lagged"]] == ["E02258"]

    @pytest.mark.parametrize("factor", [1.0 / 1.8, 1.0 / 3.0])
    def test_official_that_matches_neither_ratio_is_not_used(self, factor):
        rows = real_rows("E02258", self.CANCELLED)
        events, stats = C.detect_events(rows, official_events={"E02258": [("2026-03-30", factor)]})
        assert events == [] and stats["bps_path"]["rejected"]["consistency_magnitude_mismatch"] == 1

    # ── 直さない 3 社（増資・債務超過・記録の外の分割が重なり、公式と合わない）──
    @pytest.mark.parametrize("ec, table, official, expected", [
        ("E38739", ((2024, "2024-01-31", 34296600.0, 566.44, 126.41, 19664000000.0),
                    (2025, "2025-01-31", 78304850.0, 226.54, 22.66, 35690000000.0),
                    (2026, "2026-01-31", 187756582.0, 352.81, 21.55, 65357000000.0)),
         [("2025-03-28", 0.5)], {2024: 2.5, 2025: 1.0, 2026: 1.0}),
        ("E05716", ((2024, "2024-08-31", 2670276.0, 113.2, 1.55, 302271000.0),
                    (2025, "2025-08-31", 3741914.0, 87.22, 5.52, 653233000.0),
                    (2026, "2026-08-31", 20964231.0, 35.91, -19.61, 755929000.0)),
         [("2026-06-24", 1.0 / 1.8)], {2024: 1.0, 2025: 1.0, 2026: 1.0}),
        ("E30119", ((2024, "2024-03-31", 3005399.0, 20.57, -147.05, 63254000.0),
                    (2025, "2025-03-31", 3242574.0, 9.84, -8.83, 235249000.0),
                    (2026, "2026-02-28", 11486022.0, -1.95, -5.32, -223181000.0)),
         [("2025-04-09", 1.0 / 3.0), ("2026-04-22", 0.1)], {2024: 1.0, 2025: 1.0, 2026: 1.0}),
    ])
    def test_companies_left_as_they_are(self, ec, table, official, expected):
        rows = real_rows(ec, table)
        events, _ = C.detect_events(rows, official_events={ec: official},
                                    official_coverage={ec: [("2024-07-04", "2026-07-03")]})
        assert self._factors(rows, events) == expected


class TestLedger:
    """台帳の interface（`compute_ledger` → `Ledger`）— #746・ADR-0062。

    台帳の役目は、F の表と TTM の分割窓を**同じ検出・同じ公式イベント**から作ること。
    読み手ごとに入力を組み立てていた頃は、登録表を通る読み手と通らない読み手ができた（#739・#740）。
    """
    NO_INPUT = dict(official={}, coverage={}, series={}, pending=None)

    def _split_rows(self, ec="E00001"):
        """2021 年に 1:2 分割した社。F は 2019 / 2020 の行だけが 2.0。"""
        return [row(2019, 1000.0, 200.0, ec=ec), row(2020, 1000.0, 210.0, ec=ec),
                row(2021, 2000.0, 105.0, ec=ec), row(2022, 2000.0, 110.0, ec=ec)]

    def _spy(self, monkeypatch) -> dict:
        seen: dict = {}
        real = C.detect_events

        def spy(rows, **kw):
            seen.update(kw)
            return real(rows, **kw)

        monkeypatch.setattr(C, "detect_events", spy)
        return seen

    def test_inputs_are_keyword_only_and_required(self):
        """入力を1つ渡し忘れても検出はもっともらしい結果を返す＝渡し忘れを型で止める。"""
        with pytest.raises(TypeError):
            C.compute_ledger(self._split_rows())
        with pytest.raises(TypeError):
            C.compute_ledger(self._split_rows(), official={}, coverage={})

    def test_factor_rows_and_detected_windows_come_from_the_same_events(self):
        ledger = C.compute_ledger(self._split_rows(), **self.NO_INPUT)
        assert [(r["year"], r["factor"], r["n_events"], r["kinds"]) for r in ledger.factor_rows()] == [
            (2019, 2.0, 1, "split"), (2020, 2.0, 1, "split")]
        (e,) = ledger.events
        (w,) = ledger.windows_by_company()["E00001"]
        assert (w.start, w.end, w.canonical, w.source) == (
            date.fromisoformat(e.prev_period_end), date.fromisoformat(e.period_end),
            e.canonical, "detected")

    def test_official_events_seen_by_the_detector_are_the_ttm_windows(self, monkeypatch):
        """検出器へ渡した公式イベントと、TTM の official 窓は同じ集合（#739 の再発防止）。

        公式イベントの見え方を変える（保留の窓を効かせる等）ときに片方だけへ手を入れると、
        ここで落ちる。
        """
        seen = self._spy(monkeypatch)
        official = {"E00001": [("2020-10-01", 0.5)], "E00009": [("2024-04-01", 0.25)]}
        ledger = C.compute_ledger(self._split_rows(), official=official, coverage={}, series={}, pending=None)

        assert seen["official_events"] == ledger.official == official
        from_windows = {
            ec: [(w.end.isoformat(), round(1.0 / w.canonical, 9)) for w in ws if w.source == "official"]
            for ec, ws in ledger.windows_by_company().items()}
        assert {ec: v for ec, v in from_windows.items() if v} == {
            ec: [(d, round(f, 9)) for d, f in evs] for ec, evs in seen["official_events"].items()}
        assert ledger.stats["n_official_companies"] == 2

    def test_coverage_is_merged_inside(self, monkeypatch):
        """受信区間は生のまま渡してよい。併合（`merge_spans`）は台帳の中で1回だけ通す。"""
        seen = self._spy(monkeypatch)
        C.compute_ledger(self._split_rows(), official={}, series={}, pending=None,
                         coverage={"E00001": [("2025-01-06", "2026-06-22"),
                                              ("2024-06-24", "2025-06-30")]})
        assert seen["official_coverage"] == {"E00001": [("2024-06-24", "2026-06-22")]}

    def test_awaiting_magnitude_is_a_window_without_a_factor(self):
        """第2経路の倍率待ち（翌年の行も公式も無い）は F を持たないが、TTM の窓には入る。

        倍率が決まっていないだけで分割そのものは起きているので、材料の間にあれば TTM を作らない。
        """
        rows = [row(y, 1000.0, bps, eps=eps, ec="E00006")
                for y, bps, eps in ((2020, 2000.0, 200.0), (2021, 2100.0, 210.0),
                                    (2022, 1050.0, 105.0))]
        ledger = C.compute_ledger(rows, bps_path=True, **self.NO_INPUT)
        assert ledger.factor_rows() == []
        assert [(w.canonical, w.source) for w in ledger.windows_by_company()["E00006"]] == [
            (None, "awaiting")]

    # 保留の窓（#652）の仕組みは架空の社を登録して確かめる。実登録（E34165）は根拠の Issue で
    # 外されうるので、実登録の確認は `tests/test_repair_splits_from_jquants.py` の1本に閉じ込めてある。
    WITHHELD_EC = "E99999"
    RIGHTS = 1.0 / 1.5      # 目的株式 0.5株の予約権を全員が行使したときの理論係数（E34165 の形）

    def _register_withheld(self, monkeypatch):
        monkeypatch.setitem(C.WITHHELD_OFFICIAL_ADJUSTMENTS, self.WITHHELD_EC,
                            (("2026-09-01", "2026-12-31", self.RIGHTS, "テスト用の登録・#739"),))

    def test_withheld_event_reaches_neither_the_detector_nor_the_ttm_windows(self, monkeypatch):
        """保留の窓に入る公式イベントは、F の検出にも TTM の窓にも届かない（#739）。

        以前は修復スクリプトだけが登録を読み、TTM は公式イベントを素通しで窓にしていた。取り込みが
        イベントに届いた晩から、その社の過去の TTM 行すべてに F=1.5 が付く（どの値も妥当な株価指標
        なのでエラーは出ない）。同じ社でも窓の外のイベントは今までどおり両方へ届く。
        """
        self._register_withheld(monkeypatch)
        seen = self._spy(monkeypatch)
        official = {self.WITHHELD_EC: [("2026-09-11", self.RIGHTS), ("2027-01-05", 0.5)],
                    "E00001": [("2020-10-01", 0.5)]}
        ledger = C.compute_ledger(self._split_rows(), official=official, coverage={}, series={}, pending=None)

        kept = {self.WITHHELD_EC: [("2027-01-05", 0.5)], "E00001": [("2020-10-01", 0.5)]}
        assert seen["official_events"] == ledger.official == kept
        assert [(w.end.isoformat(), w.source)
                for w in ledger.windows_by_company()[self.WITHHELD_EC]] == [("2027-01-05", "official")]
        wh = ledger.stats["withheld_official"]
        assert wh["n_withheld"] == 1
        (r,) = wh["withheld"]
        assert (r["edinet_code"], r["date"]) == (self.WITHHELD_EC, "2026-09-11")
        assert r["factor"] == pytest.approx(self.RIGHTS) and "#739" in r["reason"]
        assert len(official[self.WITHHELD_EC]) == 2          # 渡した辞書は書き換えない

    def test_company_left_without_official_events_is_as_if_it_had_none(self, monkeypatch):
        """窓の中のイベントしか持たない社は、公式イベントを持たない社と同じ扱いになる。"""
        self._register_withheld(monkeypatch)
        ledger = C.compute_ledger(self._split_rows(), coverage={}, series={}, pending=None,
                                  official={self.WITHHELD_EC: [("2026-09-11", self.RIGHTS)]})
        assert ledger.official == {}
        assert self.WITHHELD_EC not in ledger.windows_by_company()
        assert ledger.stats["n_official_companies"] == 0
        assert ledger.stats["withheld_official"]["n_withheld"] == 1

    def test_nothing_withheld_is_still_counted(self):
        """外すものが無い晩も件数を持つ（夜間ログは 0 件の行を出す）。"""
        ledger = C.compute_ledger(self._split_rows(), **self.NO_INPUT)
        assert ledger.stats["withheld_official"] == {
            "n_registered_companies": len(C.WITHHELD_OFFICIAL_ADJUSTMENTS),
            "n_withheld": 0, "withheld": []}

    def test_withheld_event_reads_as_absent_to_the_first_path(self, monkeypatch):
        """外した公式イベントは検出器から見て「無かった」ことになる（#668 との関係・#739）。

        予約権が行使されて株数が 1.5 倍・1株純資産が 2/3 になった年は、第1経路には分割と同じ形に
        見える。公式のバーの受信区間がイベント窓を覆っていれば、公式の不在として**補正しない側へ**
        外れる。DB の株価は遡及調整されていない＝F を掛けないという登録の意味と同じ向き。
        登録が無ければ、窓の中の公式イベントが第1経路を裏付けて F=1.5 が入る（今までどおり）。
        """
        rows = [row(2026, 1000.0, 300.0, ec=self.WITHHELD_EC),
                row(2027, 1500.0, 200.0, ec=self.WITHHELD_EC)]
        inputs = dict(official={self.WITHHELD_EC: [("2026-09-11", self.RIGHTS)]},
                      coverage={self.WITHHELD_EC: [("2026-01-05", "2027-06-30")]}, series={}, pending=None)

        unregistered = C.compute_ledger(rows, **inputs)
        assert unregistered.factors[(self.WITHHELD_EC, 2026)] == pytest.approx(1.5)

        self._register_withheld(monkeypatch)
        ledger = C.compute_ledger(rows, **inputs)
        assert ledger.factor_rows() == []
        assert [r["edinet_code"] for r in ledger.stats["official_absence"]["rejected"]] == [
            self.WITHHELD_EC]

    # 登録表のスピンオフ（#568）も架空の社を登録して確かめる。実登録（E02086）の確認は
    # `test_real_registration_is_e02086` の1本に閉じ込める（根拠の Issue で登録が変われば、そこだけ直す）。
    SPINOFF_EC = "E99998"
    KEEP = (3820.0 - 1760.0) / 3820.0      # E02086 と同じ形（権利付最終日の終値と分配株式の初値から）

    def _register_spinoff(self, monkeypatch, ex_date="2024-09-27"):
        monkeypatch.setitem(C.SPINOFF_ADJUSTMENTS, self.SPINOFF_EC,
                            ((ex_date, self.KEEP, "テスト用の登録・#740"),))

    def _quiet_rows(self, years=range(2019, 2027), ec=None):
        """株数も1株純資産も動かない3月期の社。検出器には何も見えない。"""
        return [row(y, 1000.0, 500.0, ec=ec or self.SPINOFF_EC) for y in years]

    def test_spinoff_enters_f_only_before_the_ex_date(self, monkeypatch):
        """期末が権利落ち日より前の年（2019〜2024）だけに 1/係数 が入る（#740）。

        株数が動かないので検出器には見えない。2025年3月期は期末が権利落ち（2024-09-27）より後で、
        株価も1株指標も子会社を除いた基準で揃っている。
        """
        self._register_spinoff(monkeypatch)
        ledger = C.compute_ledger(self._quiet_rows(), **self.NO_INPUT)

        f = 1.0 / self.KEEP
        got = {y: ledger.factors[(self.SPINOFF_EC, y)] for y in range(2019, 2027)}
        assert got == pytest.approx({**{y: f for y in range(2019, 2025)}, 2025: 1.0, 2026: 1.0})
        assert [(r["year"], r["n_events"], r["kinds"]) for r in ledger.factor_rows()] == [
            (y, 1, "spinoff") for y in range(2019, 2025)]
        (e,) = ledger.events
        assert (e.year, e.kind, e.source, e.ex_date) == (2025, "spinoff", "registry", "2024-09-27")
        # 検出器の数は検出だけのまま（夜間ログの「イベント N 件・種別」に登録を混ぜない）
        assert ledger.stats["n_events"] == 0 and ledger.stats["by_kind"] == {}
        (a,) = ledger.stats["registered_spinoff"]["applied"]
        assert (a["edinet_code"], a["ex_date"], a["year"], a["n_rows"]) == (
            self.SPINOFF_EC, "2024-09-27", 2025, 6)
        assert a["factor"] == pytest.approx(f) and "#740" in a["reason"]

    def test_spinoff_and_a_detected_split_multiply(self, monkeypatch):
        """同じ社に検出した分割があれば F は積になり、寄与の種別も両方を持つ。"""
        self._register_spinoff(monkeypatch)
        ec = self.SPINOFF_EC
        rows = [row(2019, 1000.0, 200.0, ec=ec), row(2020, 1000.0, 210.0, ec=ec)] + [
            row(y, 2000.0, 105.0, ec=ec) for y in range(2021, 2026)]     # 2021 年に 1:2 分割
        ledger = C.compute_ledger(rows, **self.NO_INPUT)

        f = 1.0 / self.KEEP
        assert [(r["year"], r["factor"], r["n_events"], r["kinds"]) for r in ledger.factor_rows()] == [
            (2019, pytest.approx(2.0 * f), 2, "spinoff,split"),
            (2020, pytest.approx(2.0 * f), 2, "spinoff,split"),
            *[(y, pytest.approx(f), 1, "spinoff") for y in range(2021, 2025)]]

    def test_detected_events_leave_out_the_registry(self, monkeypatch):
        """`detected_events()` は検出器のイベントだけ＝安全網とリークの測定が数える集合（#740）。"""
        self._register_spinoff(monkeypatch)
        ledger = C.compute_ledger(self._split_rows() + self._quiet_rows(), **self.NO_INPUT)
        assert [e.source for e in ledger.events] == ["shares", "registry"]
        assert [(e.edinet_code, e.kind) for e in ledger.detected_events()] == [("E00001", "split")]

    def test_ex_date_after_the_last_row_covers_every_row(self, monkeypatch):
        """権利落ち日が最終行の期末より後なら、既存の全行が権利落ち前＝全行に入る。"""
        self._register_spinoff(monkeypatch, ex_date="2027-06-01")
        ledger = C.compute_ledger(self._quiet_rows(), **self.NO_INPUT)
        assert [r["year"] for r in ledger.factor_rows()] == list(range(2019, 2027))
        (e,) = ledger.events
        assert (e.year, e.period_end, e.prev_period_end) == (2027, None, "2026-03-31")

    def test_registration_before_every_row_is_not_an_event(self, monkeypatch):
        """全行が権利落ち後なら F を掛ける行が無い＝イベントにしない（TTM の窓にもならない）。"""
        self._register_spinoff(monkeypatch, ex_date="2018-09-27")
        ledger = C.compute_ledger(self._quiet_rows(), **self.NO_INPUT)
        assert ledger.events == [] and ledger.factor_rows() == []
        assert self.SPINOFF_EC not in ledger.windows_by_company()
        assert ledger.stats["registered_spinoff"]["n_applied"] == 0

    @pytest.mark.parametrize("ex_date", ["2024-09-27", "2027-06-01"])
    def test_ttm_window_is_the_ex_date_alone(self, monkeypatch, ex_date):
        """TTM の窓は権利落ち日の 1 点（公式イベントと同じ形）で、会計年度の窓にしない。

        会計年度全体の窓にすると、その 1 年に提出日がある TTM 行まで作らない側へ倒れる。期末の無い
        イベント（全行が権利落ち前・2027-06-01）でも端は欠けない＝全期間と重なる窓にならない。
        """
        self._register_spinoff(monkeypatch, ex_date=ex_date)
        ledger = C.compute_ledger(self._quiet_rows(), **self.NO_INPUT)
        (w,) = ledger.windows_by_company()[self.SPINOFF_EC]
        ex = date.fromisoformat(ex_date)
        assert (w.start, w.end, w.source) == (ex - timedelta(days=1), ex, "spinoff")
        assert w.canonical == pytest.approx(1.0 / self.KEEP)

    def test_nothing_applied_is_still_counted(self):
        """F に入れた登録が無い晩も件数を持つ（夜間ログは 0 件の行を出す）。"""
        ledger = C.compute_ledger(self._split_rows(), **self.NO_INPUT)
        assert ledger.stats["registered_spinoff"] == {
            "n_registered_companies": len(C.SPINOFF_ADJUSTMENTS), "n_applied": 0, "applied": []}

    def test_real_registration_is_e02086(self):
        """実登録: E02086（メルコHD → シマダヤ・権利落ち 2024-09-27）の 2019〜2024年度に F=1.854369。

        #466 で実測した公式 / DB 比と同じ値。実登録の確認はこの1本に閉じ込める。
        """
        ledger = C.compute_ledger(self._quiet_rows(ec="E02086"), **self.NO_INPUT)
        got = {y: round(ledger.factors[("E02086", y)], 6) for y in range(2019, 2027)}
        assert got == {**{y: 1.854369 for y in range(2019, 2025)}, 2025: 1.0, 2026: 1.0}



def test_pure_blocks_do_not_import_heavy_modules_at_top_level():
    """I/O より上（登録表・検出器・台帳）はトップで重い import をしない（#653・#746）。

    DB 無しでテストを回すためと、**本番が測定用スクリプトへ依存しない**ため（以前は
    `collector_prices` / `ttm_composite` が `scripts.measure_split_valuation_bias` を import していた）。
    """
    src = (ROOT / "corporate_actions.py").read_text(encoding="utf-8")
    head = src.split("# ── I/O ──")[0]
    for bad in ("\nimport database", "\nfrom database import",
                "\nimport collector_prices", "\nfrom collector_prices import",
                "\nimport httpx", "\nfrom scripts", "\nimport scripts"):
        assert bad not in head


def test_production_modules_do_not_import_scripts():
    """本番の module は `scripts/` を import しない（#746）。測定は台帳を import する側に回る。"""
    for name in ("corporate_actions.py", "collector_prices.py", "collector_macro.py", "collector_yahoo.py",
                 "ttm_composite.py", "database.py"):
        src = (ROOT / name).read_text(encoding="utf-8")
        assert "from scripts" not in src and "import scripts" not in src, name


def test_canonical_ratios_are_log_sorted_and_unique():
    assert len(set(C.CANONICAL_RATIOS)) == len(C.CANONICAL_RATIOS)
    assert all(r > 0 for r in C.CANONICAL_RATIOS)
    assert math.isclose(min(C.CANONICAL_RATIOS), 1 / 20)


class TestTtmCountsASplitOnce:
    """検出器と公式の両方が知っている分割は、TTM の F に 1 回だけ掛ける（#1442）。

    両方とも窓のまま残す（「分割をまたぐので TTM 行を作らない」の判定に使う）。掛け算から外すのは公式の方で、
    通期の行の F（`cumulative_factors`）と同じ検出器の倍率が残る＝2 種類の行の基準がずれない。
    実測（2026-12-14）: 両方が知る 263 組のうち 260 組は倍率が合い、TTM の 743 行で F が 2 乗になっていた。
    """
    BEFORE = date(2019, 11, 14)          # 2020 年度の H1 の提出日＝下の分割（2021 年度）より前

    def _windows(self, events, official):
        return C.split_windows(events, (), official)

    def _factor(self, events, official):
        return C.factor_after(self._windows(events, official), self.BEFORE)

    def test_a_split_known_to_both_is_multiplied_once(self):
        assert self._factor([ev(2021, canonical=3.0)], [("2020-10-01", 1 / 3)]) == pytest.approx(3.0)

    def test_the_official_window_is_kept_for_the_gate(self):
        """窓は 2 本のまま＝TTM 行を作る・作らないの判定は変わらない。"""
        ws = self._windows([ev(2021)], [("2020-10-01", 0.5)])
        assert [(w.source, w.canonical, w.duplicate) for w in ws] == [
            ("detected", 2.0, None), ("official", pytest.approx(2.0), "agree")]

    def test_two_official_events_can_make_one_detected_event(self):
        """1:2 と 1:1.5 が同じ年度にあると、検出器には 3 倍の 1 件に見える。"""
        assert self._factor([ev(2021, canonical=3.0)],
                            [("2020-07-01", 0.5), ("2020-12-01", 1 / 1.5)]) == pytest.approx(3.0)

    def test_in_period_and_post_period_parts_are_matched_separately(self):
        """期中と期末後の 2 件に分けた年（#756）は、それぞれを別の公式に当てる。期末後の分が期中の公式を先に取らない。"""
        parts = [ev(2021, canonical=2.0)._replace(source="bps"), ev(2021, canonical=4.0)._replace(source="in_period")]
        assert self._factor(parts, [("2020-06-01", 0.25), ("2021-04-20", 0.5)]) == pytest.approx(8.0)
        # 期末後の分の公式がまだ無くても、期中の 2 件（1:2 が 2 回）は期中の 4 倍に当たる。
        ws = self._windows(parts, [("2020-06-01", 0.5), ("2021-02-01", 0.5)])
        assert C.factor_after(ws, self.BEFORE) == pytest.approx(8.0)
        assert [w.duplicate for w in ws if w.source == "official"] == ["agree", "agree"]

    def test_effective_day_just_after_the_year_end_is_the_same_split(self):
        """期末後分割の権利落ち日は期末の後。突合（`event_window`）と同じ 45 日の余裕で同じ分割とみなす。"""
        assert self._factor([ev(2021)], [("2021-04-28", 0.5)]) == pytest.approx(2.0)

    def test_effective_day_months_after_the_year_end_is_the_same_split(self):
        """決算の発表前に決めて半年後に実施した分割（E02242 型・期末の 182 日後）。倍率は翌年の株数から取っているので、
        翌年の期末までの公式が同じ分割である。第1経路（当年の株数が動いた年）には広げない。"""
        official = [("2021-09-29", 0.5)]
        assert self._factor([ev(2021)._replace(source="bps")], official) == pytest.approx(2.0)
        assert self._factor([ev(2021)], official) == pytest.approx(4.0)

    def test_next_years_own_split_is_matched_first(self):
        """翌年度に検出された分割の公式を、前の年度の期末後分割が先に取らない。"""
        events = [ev(2021)._replace(source="bps"), ev(2022)]
        ws = self._windows(events, [("2021-10-01", 0.5)])
        assert C.factor_after(ws, self.BEFORE) == pytest.approx(4.0)
        assert [w.duplicate for w in ws] == [None, None, "agree"]

    def test_a_small_official_event_in_the_same_year_still_counts(self):
        """検出器に見えない 1:1.1 の無償割当は、同じ年度に別の分割があっても公式の分として残る。"""
        assert self._factor([ev(2021)], [("2020-07-01", 0.5), ("2020-12-01", 1 / 1.1)]) == pytest.approx(2.2)

    def test_disagreeing_magnitude_follows_the_detector(self):
        """倍率が合わなければ、通期の行と同じ検出器の倍率を採る（掛け合わせない）。数えられるよう印を残す。"""
        ws = self._windows([ev(2021, canonical=3.0)], [("2020-06-27", 0.25)])
        assert C.factor_after(ws, self.BEFORE) == pytest.approx(3.0)
        assert [w.duplicate for w in ws] == [None, "mismatch"]

    def test_disagreeing_event_outside_the_year_is_another_split(self):
        """年度の外（45 日の余裕の中）で倍率も違えば、別の分割なので両方掛ける。"""
        assert self._factor([ev(2021, canonical=3.0)], [("2021-04-28", 0.5)]) == pytest.approx(6.0)

    def test_one_official_event_is_matched_to_one_year_only(self):
        """2 年続けて同じ比で分割した社で、公式の 1 件が両方の年度の余裕に入っても、外れるのは 1 回だけ。"""
        events = [ev(2021), ev(2022)]
        ws = self._windows(events, [("2020-10-01", 0.5), ("2021-04-10", 0.5)])
        assert C.factor_after(ws, self.BEFORE) == pytest.approx(4.0)
        assert [w.duplicate for w in ws] == [None, None, "agree", "agree"]

    def test_split_known_to_one_side_only_is_unchanged(self):
        assert self._factor([ev(2021)], []) == pytest.approx(2.0)
        assert self._factor([], [("2020-10-01", 0.5)]) == pytest.approx(2.0)

    def test_event_without_a_magnitude_does_not_hide_the_official_one(self):
        """倍率へ寄せられなかった検出（`unsnapped`）は掛からないので、公式の倍率を残す。"""
        assert self._factor([ev(2021, canonical=None, kind="unsnapped")],
                            [("2020-10-01", 0.5)]) == pytest.approx(2.0)

    def test_post_period_split_is_not_taken_for_a_duplicate(self):
        """最新の通期より後の分割（#1357）はイベントから窓を作らないので、公式の窓が唯一の 1 回である。"""
        late = ev(2022, canonical=2.0, kind="post_period")._replace(source="post_period")
        assert self._factor([ev(2021), late], [("2020-10-01", 0.5), ("2021-09-29", 0.5)]) == pytest.approx(4.0)


class TestPostPeriodSplits:
    """最新の通期より後の分割を F に入れる（#1357・ADR-0055 決定4-14）。

    検出器は通期の行どうしを比べるので、分割の後の行がまだ無い社には見えない。株価だけが分割後の単位に
    なり、per / pbr が分割の比だけ小さく出た（2026-12-02 実測 101 社・M-6 の上位 10 社のうち 8 社）。
    **誤って入れると、正しかった値が比の倍だけずれる**（どの値も妥当な株価指標なのでエラーは出ない）ので、
    入れない条件を 1 つずつ縛る。
    """
    EC = "E00001"
    AS_OF = "2026-09-09"

    def _rows(self, *, last_shares=1000.0, last_bps=220.0, last_equity=220_000.0, period_end="2026-03-31"):
        return [row(2025, 1000.0, 200.0, ec=self.EC, equity=200_000.0),
                row(2026, last_shares, last_bps, ec=self.EC, equity=last_equity, period_end=period_end)]

    def _pending(self, ratios=None, unverified=None, as_of=None):
        return C.PendingAdjustments(as_of or self.AS_OF, {self.EC: 10.0} if ratios is None else ratios,
                                    unverified or {})

    def _ledger(self, rows=None, *, official=None, pending="default", **kw):
        return C.compute_ledger(self._rows() if rows is None else rows, official=official or {},
                                coverage={}, series={},
                                pending=self._pending() if pending == "default" else pending, **kw)

    def _why(self, ledger):
        return ledger.stats["post_period"]["skipped"]

    def _direct(self, rows, events=(), official=None, pending=None):
        """検出器を通さずに判定だけを呼ぶ（検出イベントを自分で決める）。"""
        return C._post_period_events(rows, list(events), official or {}, pending or self._pending())

    # ── 入れる ──
    def test_undated_split_reaches_every_row_of_the_company(self):
        """公式の期日がまだ出ていない分割（エンバーゴの中）でも、残した比で全部の行に入る。"""
        ledger = self._ledger()
        assert ledger.factors == {(self.EC, 2025): pytest.approx(10.0), (self.EC, 2026): pytest.approx(10.0)}
        (r, _) = ledger.factor_rows()
        assert (r["kinds"], r["n_events"], r["shares_lag"]) == ("post_period", 1, 1.0)
        assert ledger.stats["post_period"]["n_events"] == 1

    def test_dated_and_undated_are_multiplied_once_each(self):
        """期日つき（残した日まで）× 残した比（残した日より後）。残した日より後の期日つきは掛けない。"""
        official = {self.EC: [("2025-10-01", 0.25),        # 期末より前＝もう行に入っている
                              ("2026-06-29", 0.5),         # 期末より後・残した日より前
                              ("2026-09-29", 0.1)]}        # 残した日より後＝残した比に入っている
        ledger = self._ledger(official=official)
        assert ledger.factors[(self.EC, 2026)] == pytest.approx(2.0 * 10.0)

    def test_dated_split_alone_is_enough(self):
        """残した日には差が無くなっていても（分割が残した日より前）、期日つきの公式から入る。"""
        ledger = self._ledger(official={self.EC: [("2026-06-29", 0.1)]}, pending=self._pending(ratios={}))
        assert ledger.factors[(self.EC, 2026)] == pytest.approx(10.0)

    def test_reverse_split_goes_the_other_way(self):
        ledger = self._ledger(pending=self._pending(ratios={self.EC: 0.1}))
        assert ledger.factors[(self.EC, 2026)] == pytest.approx(0.1)

    def test_multiplies_with_a_detected_split_of_an_older_year(self):
        rows = [row(2024, 500.0, 400.0, ec=self.EC, equity=200_000.0)] + self._rows()
        ledger = self._ledger(rows)
        assert ledger.factors[(self.EC, 2024)] == pytest.approx(2.0 * 10.0)
        assert ledger.factors[(self.EC, 2026)] == pytest.approx(10.0)

    # ── 入れない ──
    def test_nothing_is_added_without_a_stored_ratio(self):
        """残した値が無ければ 1 件も入れない（公式の期日があっても）。"""
        ledger = self._ledger(official={self.EC: [("2026-06-29", 0.1)]}, pending=None)
        assert ledger.factor_rows() == [] and ledger.stats["post_period"]["as_of"] is None

    def test_default_can_be_switched_off(self):
        assert self._ledger(post_period=False).factor_rows() == []
        assert C.DEFAULT_POST_PERIOD is True

    def test_price_not_on_the_official_scale_is_left_alone(self):
        """DB の株価が公式と違う単位の社（公式だけが調整する企業イベント・株価の修復待ち）には入れない。"""
        ledger = self._ledger(pending=self._pending(ratios={}, unverified={self.EC: 1.5}))
        assert ledger.factor_rows() == [] and self._why(ledger) == {"price_not_adjusted": 1}

    def test_withheld_company_does_not_use_the_undated_ratio(self, monkeypatch):
        monkeypatch.setitem(C.WITHHELD_OFFICIAL_ADJUSTMENTS, self.EC,
                            (("2026-09-01", "2026-12-31", 0.1, "テスト用の登録"),))
        ledger = self._ledger()
        assert ledger.factor_rows() == [] and self._why(ledger) == {"withheld": 1}

    def test_per_share_already_restated_is_left_alone(self):
        """分割を決めた後に出た決算は、1 株指標だけ先に分割後へ書き直される（株数は期末のまま）。F は 1 が正しい。"""
        events, stats = self._direct(self._rows(last_bps=22.0))
        assert events == [] and stats["skipped"] == {"restated": 1}

    def test_event_the_detector_already_put_on_the_row_is_not_counted_twice(self):
        """期末後分割（第2経路）が公式の倍率で既に入っている年の行には足さない。"""
        rows = [row(2025, 1000.0, 200.0, eps=100.0, ec=self.EC, equity=200_000.0),
                row(2026, 1000.0, 22.0, eps=11.0, ec=self.EC, equity=220_000.0)]
        ledger = self._ledger(rows, official={self.EC: [("2026-04-01", 0.1)]}, pending=self._pending(ratios={}))
        assert ledger.factors[(self.EC, 2025)] == pytest.approx(10.0)       # 検出器の 1 回だけ
        assert ledger.factors[(self.EC, 2026)] == pytest.approx(1.0)
        assert self._why(ledger) == {"already_on_row": 1}

    def test_detected_event_that_does_not_match_is_not_guessed(self):
        """その年の期末後分割と倍率が合わない＝2 つ目の分割か同じ分割かを決められない。入れない。"""
        rows = [row(2025, 1000.0, 200.0, eps=100.0, ec=self.EC, equity=200_000.0),
                row(2026, 1000.0, 22.0, eps=11.0, ec=self.EC, equity=220_000.0)]
        ledger = self._ledger(rows, official={self.EC: [("2026-04-01", 0.1)]},
                              pending=self._pending(ratios={self.EC: 3.0}))
        assert ledger.factors[(self.EC, 2026)] == pytest.approx(1.0)
        assert self._why(ledger) == {"ambiguous_with_detected": 1}

    def test_row_whose_period_ends_after_the_stored_day_is_not_split_twice(self):
        """決算が出た直後は、期中の分割がまだ「残した日より後」に入っている。株数が動いた行には足さない。"""
        rows = self._rows(last_shares=10_000.0, last_bps=22.0, period_end="2026-09-30")
        ledger = self._ledger(rows)
        assert ledger.factors[(self.EC, 2026)] == pytest.approx(1.0)
        assert ledger.factors[(self.EC, 2025)] == pytest.approx(10.0)       # 検出器（第1経路）の 1 回だけ
        assert self._why(ledger) == {"already_on_row": 1}

    def test_moved_shares_that_the_detector_did_not_take_are_not_split_either(self):
        """検出器が採らなかった組（検出イベント無し）でも、期末が残した日より後で株数が動いた行には足さない。"""
        moved = self._rows(last_shares=10_000.0, last_bps=22.0, period_end="2026-09-30")
        events, stats = self._direct(moved)
        assert events == [] and stats["skipped"] == {"moved_on_row": 1}
        # 期末が残した日より前なら、残した比は必ず期末より後の分割（同じ比でもう 1 回割った社）
        again, _ = self._direct(self._rows(last_shares=10_000.0, last_bps=22.0))
        assert [e.canonical for e in again] == [pytest.approx(10.0)]

    def test_row_ending_after_the_stored_day_still_gets_a_later_split(self):
        """期末が残した日より後でも、株数も 1 株指標も動いていなければ、期末より後の分割と読む。"""
        ledger = self._ledger(self._rows(period_end="2026-09-30"))
        assert ledger.factors[(self.EC, 2026)] == pytest.approx(10.0)

    def test_company_without_equity_is_left_alone(self):
        """整合度を計算できない（純資産が空）社には入れない。"""
        ledger = self._ledger(self._rows(last_equity=None))
        assert ledger.factor_rows() == [] and self._why(ledger) == {"no_consistency": 1}

    def test_unusable_latest_row_is_left_alone(self):
        ledger = self._ledger(self._rows(last_bps=None))
        assert ledger.factor_rows() == [] and self._why(ledger) == {"unusable_latest": 1}

    def test_rounding_of_the_closing_price_is_not_a_split(self):
        ledger = self._ledger(pending=self._pending(ratios={self.EC: 1.0004}))
        assert ledger.factor_rows() == [] and self._why(ledger) == {"net_one": 1}

    def test_split_and_merge_that_cancel_out_are_not_an_event(self):
        ledger = self._ledger(official={self.EC: [("2026-06-29", 0.1)]},
                              pending=self._pending(ratios={self.EC: 0.1}))
        assert ledger.factor_rows() == [] and self._why(ledger) == {"net_one": 1}

    # ── ほかの読み手 ──
    def test_is_not_a_detected_event(self):
        """安全網（検出 0 件なら表に触らない）とリークの測定は、検出器のイベントだけを数える。"""
        ledger = self._ledger()
        assert [e.source for e in ledger.events] == ["post_period"]
        assert ledger.detected_events() == []
        assert ledger.shares_lags == {} and ledger.dps_lags == {}

    def test_ttm_windows_hold_each_split_once(self):
        """期日つきは official の窓、未公表は「残した日より後」の窓。イベントからもう 1 つ窓を作らない。"""
        ledger = self._ledger(official={self.EC: [("2026-06-29", 0.5)]})
        ws = ledger.windows_by_company()[self.EC]
        assert sorted((w.start.isoformat(), w.canonical, w.source) for w in ws) == [
            ("2026-06-28", 2.0, "official"), (self.AS_OF, 10.0, "official")]
        assert C.factor_after(ws, date(2026, 5, 10)) == pytest.approx(20.0)

    # ── 公式を受け取れない社の登録した分割（#1254） ──
    @pytest.fixture
    def registered(self, monkeypatch):
        monkeypatch.setitem(C.REGISTERED_SPLITS, self.EC, (("2026-09-29", 0.25, "テスト用の登録・#1254"),))

    def test_registered_split_enters_once_past_the_stored_day(self, registered):
        """登録した分割は、残した日（as_of）より後の日付でもちょうど 1 回だけ入る。公式の行が来ない社なので、
        残した比に同じ分割が混ざることは無い。"""
        ledger = self._ledger(official={self.EC: [("2026-09-29", 0.25)]}, pending=self._pending(ratios={}))
        assert ledger.factors == {(self.EC, 2025): pytest.approx(4.0), (self.EC, 2026): pytest.approx(4.0)}
        (w,) = ledger.windows_by_company()[self.EC]
        assert (w.start, w.end, w.canonical) == (date(2026, 9, 28), date(2026, 9, 29), pytest.approx(4.0))

    def test_registered_split_enters_even_when_nothing_is_stored(self, registered):
        """残した値が 1 度も無い晩でも、登録した分割は公式の残りに頼らない。"""
        ledger = self._ledger(official={self.EC: [("2026-09-29", 0.25)]}, pending=None)
        assert ledger.factors[(self.EC, 2026)] == pytest.approx(4.0)

    def test_registered_split_is_not_added_to_an_undated_ratio(self, registered):
        """残した比を持つ社（＝公式が行を返す社）では、登録の日付で 2 回目を掛けない。"""
        ledger = self._ledger(official={self.EC: [("2026-09-29", 0.25)]}, pending=self._pending(ratios={self.EC: 4.0}))
        assert ledger.factors[(self.EC, 2026)] == pytest.approx(4.0)

    def test_registered_split_is_dropped_once_the_next_annual_shows_it(self, registered):
        """次の本決算に分割が入れば検出器の 1 回だけになる（4 × 4 = 16 にならない）。"""
        rows = self._rows() + [row(2027, 4000.0, 60.0, ec=self.EC, equity=240_000.0, period_end="2027-03-31")]
        ledger = self._ledger(rows, official={self.EC: [("2026-09-29", 0.25)]}, pending=self._pending(ratios={}))
        assert ledger.factors == {(self.EC, 2025): pytest.approx(4.0), (self.EC, 2026): pytest.approx(4.0),
                                  (self.EC, 2027): pytest.approx(1.0)}

    def test_unregistered_date_past_the_stored_day_still_does_not_enter(self):
        """登録の無い社は今までどおり残した日で切る（例外は登録した日だけ）。"""
        ledger = self._ledger(official={self.EC: [("2026-09-29", 0.25)]}, pending=self._pending(ratios={}))
        assert ledger.factor_rows() == []

    def test_inputs_still_fail_without_pending(self):
        """渡し忘れると最新の通期より後の補正が黙って外れる＝必須のキーワードにする。"""
        with pytest.raises(TypeError):
            C.compute_ledger(self._rows(), official={}, coverage={}, series={})
