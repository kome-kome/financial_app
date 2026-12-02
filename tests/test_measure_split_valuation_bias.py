"""scripts/measure_split_valuation_bias.py（測定 CLI）のテスト — Issue #653。

検出器そのもののテストは `tests/test_corporate_actions.py`（台帳が唯一の源・#746）。

純関数だけを対象にし、**DB・ネットワーク・環境変数に一切触れない**
（`tests/test_repair_splits_from_jquants.py` と同じ構え）。`database` を import すると
接続先解決が走るので、モジュールのトップでは重い import をしていないこと自体もここで守られる。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import corporate_actions as C  # noqa: E402
from scripts import measure_split_valuation_bias as M  # noqa: E402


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


class TestEquityGateCrosstab:
    """チェックが落とすイベントを突合ステータスで数える — Issue #657 の既定判定の材料。"""

    def _ungated(self):
        return [ev(2025, ec="E1"), ev(2025, ec="E2"), ev(2025, ec="E3"),
                ev(2025, ec="E4"), ev(2025, ec="E5")]

    def _results(self):
        return [C.MatchResult("E1", 2025, 2.0, 2.0, 2.0, 1, "agree"),
                C.MatchResult("E2", 2025, 2.0, 2.0, None, 0, "no_official_event"),
                C.MatchResult("E3", 2025, 2.0, 2.0, 3.0, 1, "disagree_magnitude"),
                C.MatchResult("E4", 2025, 2.0, 2.0, 2.0, 1, "agree")]

    def test_harm_and_benefit_are_counted_from_the_dropped_events(self):
        gated = [ev(2025, ec="E4")]
        ct = M.equity_gate_crosstab(self._results(), self._ungated(), gated)
        assert ct["dropped"] == [("E1", 2025), ("E2", 2025), ("E3", 2025), ("E5", 2025)]
        assert ct["dropped_status"] == {"agree": 1, "no_official_event": 1,
                                        "disagree_magnitude": 1, "not_in_census": 1}
        assert ct["harm"] == 1               # 公式と一致する本物を落とした
        assert ct["benefit"] == 1            # 公式に無いイベントを落とした
        assert ct["not_in_census"] == [("E5", 2025)]

    def test_raw_only_agreement_counts_as_harm(self):
        results = [C.MatchResult("E1", 2025, 2.0, 2.0, 2.0, 1, "agree_raw_only")]
        ct = M.equity_gate_crosstab(results, [ev(2025, ec="E1")], [])
        assert ct["harm"] == 1 and ct["benefit"] == 0

    def test_readmission_by_another_path_is_not_a_drop(self):
        """同じ (ec, year) を第2経路が拾い直したら、そのイベントは消えていない。"""
        gated = [ev(2025, ec=ec) for ec in ("E1", "E3", "E4", "E5")]
        gated.append(ev(2025, ec="E2")._replace(source="bps"))
        ct = M.equity_gate_crosstab(self._results(), self._ungated(), gated)
        assert ct["dropped"] == []
        assert ct["readmitted"] == [("E2", 2025)]
        assert ct["benefit"] == 0

    def test_events_that_only_appear_after_gating_are_listed(self):
        """落としたことで畳まれなくなった第2経路のイベントは、黙って増やさない。"""
        gated = self._ungated() + [ev(2024, ec="E1")._replace(source="bps")]
        ct = M.equity_gate_crosstab(self._results(), self._ungated(), gated)
        assert ct["added"] == [("E1", 2024)]


class TestTallyByGroup:
    def test_groups_by_source_and_kind(self):
        events = [ev(2025, ec="E1", kind="split"), ev(2025, ec="E2", kind="composite"),
                  ev(2025, ec="E3", kind="composite")]
        results = [C.MatchResult("E1", 2025, 2.0, 2.0, 2.0, 1, "agree"),
                   C.MatchResult("E2", 2025, 2.0, 2.0, None, 0, "no_official_event"),
                   C.MatchResult("E3", 2025, 2.0, 2.0, 2.0, 1, "agree")]
        got = M.tally_by_group(results, events)
        assert got == {"shares:composite": {"agree": 1, "no_official_event": 1},
                       "shares:split": {"agree": 1}}


class TestCorrectedValues:
    def test_direction_differs_by_column(self):
        """per/pbr/market_cap は x F、div_yield と nc_ratio は / F。取り違えると全部逆になる。"""
        r = row(2020, 1000.0, 100.0, per=3.29, pbr=0.97, div_yield=2.0, market_cap=500.0)
        got = M.corrected_values(r, 2.0)
        assert got["per"] == pytest.approx(6.58)
        assert got["pbr"] == pytest.approx(1.94)
        assert got["market_cap"] == pytest.approx(1000.0)
        assert got["div_yield"] == pytest.approx(1.0)
        assert "nc_ratio" not in got               # AnnualRow は持たない（VIEW 側の列）
        assert C.COLUMN_DIRECTION["nc_ratio"] == -1

    def test_reverse_split_flips_the_direction(self):
        r = row(2020, 1000.0, 100.0, per=100.0)
        assert M.corrected_values(r, 0.05)["per"] == pytest.approx(5.0)


class TestPriceBasis:
    def test_classify(self):
        weekly = [("2024-03-29", 1000.0)]
        assert M.classify_price_basis(1000.0, weekly, 2.0) == "adjusted"
        assert M.classify_price_basis(2000.0, weekly, 2.0) == "raw"
        assert M.classify_price_basis(1500.0, weekly, 2.0) == "unknown"
        assert M.classify_price_basis(1000.0, [], 2.0) == "unknown"
        assert M.classify_price_basis(None, weekly, 2.0) == "unknown"

    def test_factor_near_one_cannot_separate(self):
        """F が 1 に近いと両仮説が分離できない。分離できないものを断定しない。"""
        assert M.classify_price_basis(1000.0, [("2024-03-29", 1000.0)], 1.02) == "unknown"


class TestPartialCoverage:
    """`coverage_mode="partial"` — 倍率が合っているかだけを測るための緩め方（#659）。

    第2経路の倍率は翌年の `issued_shares` から取るので、突合には「公式が判定できる」と
    「翌年の行が提出済み」の両方が要る。契約窓は直近2年しかないため、full のままでは
    この2条件が排他になり分母が 0 になる。
    """

    def _ev(self):
        # 窓 = (2024-03-31 - 45日, 2025-03-31 + 45日] = 2024-02-15 〜 2025-05-15
        return ev(2025, canonical=2.0, sh_ratio=2.0,
                  prev_period_end="2024-03-31", period_end="2025-03-31")

    COVER = ("2024-06-20", "2026-06-20")

    def test_full_rejects_what_partial_accepts(self):
        """窓の左端が契約窓より前。full は判定できないと見なし、partial は重なりを見る。"""
        e = self._ev()
        assert C.in_coverage(e, self.COVER) is False
        assert C.in_coverage(e, self.COVER, mode="partial") is True

    def test_official_event_inside_the_overlap_is_compared(self):
        e = self._ev()
        r = C.match_event(e, [("2024-10-01", 0.5)], coverage=self.COVER,
                          coverage_mode="partial")
        assert r.status == "agree" and r.official == pytest.approx(2.0)

    def test_official_event_before_the_overlap_is_not_used(self):
        """重なりの外にある公式イベントは、そもそも API が返さない。拾いにいかない。"""
        e = self._ev()
        r = C.match_event(e, [("2024-04-01", 0.5)], coverage=self.COVER,
                          coverage_mode="partial")
        assert r.status == "no_official_event_partial"

    def test_partial_miss_is_excluded_from_the_denominator(self):
        """**ここが partial の肝**。「分割が無かった」と「窓の外で起きた」を区別できない。

        full の `no_official_event` は分母に入る（公式が返さない＝分割が無かったと読めるので
        検出が間違いだと言える）。partial の同じ状況は分母から外す。
        """
        rows = [C.MatchResult("E1", 2025, 2.0, 2.0, 2.0, 1, "agree"),
                C.MatchResult("E2", 2025, 2.0, 2.0, 3.0, 1, "disagree_magnitude"),
                C.MatchResult("E3", 2025, 2.0, 2.0, None, 0, "no_official_event_partial"),
                C.MatchResult("E4", 2025, 2.0, 2.0, None, 0, "out_of_coverage")]
        tally, denom, rate, rate_raw = M.tally_rates(rows)
        assert denom == 2
        assert rate == pytest.approx(0.5)
        assert rate_raw == pytest.approx(0.5)
        assert tally["no_official_event_partial"] == 1

    def test_full_miss_stays_in_the_denominator(self):
        rows = [C.MatchResult("E1", 2025, 2.0, 2.0, 2.0, 1, "agree"),
                C.MatchResult("E2", 2025, 2.0, 2.0, None, 0, "no_official_event")]
        _, denom, rate, _ = M.tally_rates(rows)
        assert denom == 2 and rate == pytest.approx(0.5)

    def test_empty_denominator_does_not_divide_by_zero(self):
        rows = [C.MatchResult("E1", 2025, 2.0, 2.0, None, 0, "out_of_coverage")]
        _, denom, rate, rate_raw = M.tally_rates(rows)
        assert denom == 0 and rate == 0.0 and rate_raw == 0.0


class TestChooseSample:
    def _events(self):
        out = []
        for i in range(20):
            out.append(ev(2021, ec="E%05d" % i, kind="split"))
        for i in range(20, 26):
            out.append(ev(2021, ec="E%05d" % i, kind="reverse", canonical=0.5))
        for i in range(26, 30):
            out.append(ev(2023, ec="E%05d" % i, kind="composite", prev_year=2021))
        return out

    def test_deterministic_and_stratified(self):
        evs = self._events()
        flat = ["F%05d" % i for i in range(50)]
        pos1, ctrl1 = M.choose_sample(evs, flat, n=10, controls=5, seed=0)
        pos2, ctrl2 = M.choose_sample(evs, flat, n=10, controls=5, seed=0)
        assert (pos1, ctrl1) == (pos2, ctrl2)
        assert len(pos1) == 10 and len(ctrl1) == 5
        kinds = {e.kind for e in evs if e.edinet_code in set(pos1)}
        assert kinds == {"split", "reverse", "composite"}   # 各層から最低1社
        assert not (set(pos1) & set(ctrl1))                 # 対照は陽性と重複しない

    def test_seed_changes_the_draw(self):
        evs = self._events()
        flat = ["F%05d" % i for i in range(50)]
        assert M.choose_sample(evs, flat, n=10, seed=0) != \
            M.choose_sample(evs, flat, n=10, seed=7)


class TestReport:
    def _report(self):
        rows = [row(y, 1000.0, 100.0, ec="E%05d" % i)
                for i in range(40) for y in (2020, 2021)]
        events = [ev(2021, canonical=2.0, ec="E00000")]
        factors = C.cumulative_factors(rows, events)
        rep = M.build_report(rows, events, factors, extras={
            "input": {"db_target": "local", "n_rows": len(rows), "n_companies": 40,
                      "year_from": 2020, "year_to": 2021, "non_null": {"per": len(rows)}},
            "detect": {"n_candidate_pairs": 1, "n_candidate_companies": 1, "n_events": 1,
                       "n_event_companies": 1, "skipped": {}, "by_kind": {"split": 1},
                       "n_gap_years_ge2": 0, "canonical_hist": {"2": 1}},
            "nc_ratio": {}, "price_basis": {"adjusted": 1}, "top": [],
            "min_cross_n": 5, "settings": {},
        })
        rep["verdict"] = M.build_verdict(rep)
        return rep

    def test_render_text_is_ascii_only_for_symbols(self):
        """cp932 リダイレクトで落ちる装飾記号を機械的に締め出す（日本語ラベルは可）。"""
        out = M.render_text(self._report())
        forbidden = set("─│┌┐└┘├┤┬┴┼✓✗★☆→←↑↓≥≤±·—–‘’“”")
        assert not (set(out) & forbidden)

    def test_json_keys_are_fixed(self):
        """指標を黙って落とす変更をここで落とす。"""
        assert tuple(M.to_json_dict(self._report()).keys()) == M.JSON_KEYS

    def test_verdict_mentions_damage(self):
        rep = self._report()
        assert "rows distorted" in rep["verdict"]

    def test_percentile_shift_flags_thin_cross_sections(self):
        vals = [("E%05d" % i, float(i)) for i in range(5)]
        got = M.percentile_shift(vals, {}, "per", min_n=30)
        assert got["thin_cross_section"] is True

    def test_percentile_shift_measures_rank_movement(self):
        vals = [("E%05d" % i, float(i + 1)) for i in range(40)]
        factors = {"E00000": 50.0}          # 最下位が最上位へ飛ぶ
        got = M.percentile_shift(vals, factors, "per", min_n=10)
        assert got["n_affected"] == 1
        assert got["max_shift_pt"] > 90.0
        assert got["n_gt_25pt"] == 1


class TestSeverityBands:
    def test_bands_exclude_unaffected_rows(self):
        bands = M.severity_bands([1.0, 1.0, 2.0, 5.0, 0.05])
        assert bands[">=2"] == 2 and bands[">=5"] == 1
        assert bands["<=0.05"] == 1
        assert bands[">=1.2"] == 2          # F == 1.0 の行は数えない


class TestNoOfficialBars:
    """全数突合が「公式のバーが無い」を偽陽性に数えない — Issue #668。

    #657 の census は E03474 を `no_official_event`（偽陽性）に数えたが、J-Quants はこの社のバーを
    契約窓で 1 本も返していなかった（2026-09-14 実測）。判定できないものは分母から外す。
    """

    E = dict(prev_period_end="2025-03-31", period_end="2026-03-31")
    COVER = ("2024-06-22", "2026-06-22")

    def test_zero_bars_is_not_a_false_positive(self):
        e = ev(2026, **self.E)
        r = C.match_event(e, [], coverage=self.COVER, official_spans=[])
        assert r.status == "no_official_bars"
        assert "no_official_bars" not in M.MATCH_DENOMINATOR
        assert "no_official_bars" not in M.GATE_BENEFIT_STATUSES

    def test_bars_covering_the_window_keep_the_false_positive(self):
        e = ev(2026, **self.E)
        r = C.match_event(e, [], coverage=self.COVER,
                          official_spans=[("2024-06-24", "2026-06-22", 486)])
        assert r.status == "no_official_event"

    def test_bars_not_covering_the_window_are_excluded_in_full_mode(self):
        """途中から上場した社・長い空白のある社。窓の一部しかバーが無ければ不在と読まない。"""
        e = ev(2026, **self.E)
        r = C.match_event(e, [], coverage=self.COVER,
                          official_spans=[("2025-09-01", "2026-06-22", 200)])
        assert r.status == "no_official_bars"

    def test_official_event_wins_over_missing_spans(self):
        e = ev(2026, canonical=2.0, sh_ratio=2.0, **self.E)
        assert C.match_event(e, [("2025-09-29", 0.5)], coverage=self.COVER,
                             official_spans=[]).status == "agree"

    def test_partial_mode_only_excludes_zero_bars(self):
        """partial は重なりの中だけを見る緩め方（#659）。区間が窓を覆わないのは前提なので、
        0 本のときだけ `no_official_bars` にし、それ以外は従来の `no_official_event_partial`。"""
        e = ev(2025, prev_period_end="2024-03-31", period_end="2025-03-31")
        cover = ("2024-06-20", "2026-06-20")
        assert C.match_event(e, [], coverage=cover, coverage_mode="partial",
                             official_spans=[]).status == "no_official_bars"
        assert C.match_event(e, [], coverage=cover, coverage_mode="partial",
                             official_spans=[("2024-06-21", "2026-06-19", 480)]
                             ).status == "no_official_event_partial"

    def test_none_keeps_the_previous_behaviour(self):
        e = ev(2026, **self.E)
        assert C.match_event(e, [], coverage=self.COVER).status == "no_official_event"

    def test_tally_excludes_it_from_the_denominator(self):
        rows = [C.MatchResult("E1", 2026, 2.0, 2.0, 2.0, 1, "agree"),
                C.MatchResult("E2", 2026, 2.0, 2.0, None, 0, "no_official_event"),
                C.MatchResult("E3", 2026, 2.0, 2.0, None, 0, "no_official_bars")]
        tally, denom, rate, _ = M.tally_rates(rows)
        assert denom == 2 and rate == pytest.approx(0.5)
        assert tally["no_official_bars"] == 1


def test_equity_tol_grid_contains_the_ledger_default():
    """感度表の格子は台帳の既定（`corporate_actions.DEFAULT_EQUITY_TOL`）を含む。

    既定を動かしたのに格子へ入れ忘れると、`detect --sweep` の表に本番の値の行が無くなる。
    """
    assert C.DEFAULT_EQUITY_TOL is None or C.DEFAULT_EQUITY_TOL in M.EQUITY_TOL_GRID


class TestVerifySources:
    """`verify-sources`（#751・ADR-0055 決定4-10）の純関数。

    Yahoo の検体は `v8/finance/chart?interval=1mo&events=split` の実応答から写した（2026-09-26）。
    """

    # 6676.T（E02086）の 2025-02-14〜2026-05-15。キーは月足の開始（2026-03-01 00:00 JST）で、
    # 権利落ち日は `date`（2026-03-30 00:00 UTC）。
    BUFFALO_CHART = {"chart": {"result": [{
        "meta": {"currency": "JPY", "symbol": "6676.T", "exchangeName": "JPX",
                 "instrumentType": "EQUITY"},
        "events": {"splits": {"1772290800": {"date": 1774828800, "numerator": 2.0,
                                             "denominator": 1.0, "splitRatio": "2:1"}}}}],
        "error": None}}
    # 同じ銘柄の 2024-02-15〜2025-05-15（分割なし＝`events` が無い）。
    NO_SPLIT_CHART = {"chart": {"result": [{
        "meta": {"currency": "JPY", "symbol": "6676.T", "exchangeName": "JPX"}}], "error": None}}
    # 存在しない銘柄（HTTP 404）。
    NOT_FOUND_CHART = {"chart": {"result": None, "error": {
        "code": "Not Found", "description": "No data found, symbol may be delisted"}}}

    def _ev(self, canonical=2.0, official_ratio=None):
        return ev(2026, canonical=canonical, ec="E02086")._replace(
            source="bps", cross_check="consistency", official_ratio=official_ratio,
            lagged_sh_ratio=None if official_ratio else canonical)

    def test_split_date_is_the_ex_date_in_jst(self):
        splits, meta = M.parse_yahoo_splits(self.BUFFALO_CHART)
        assert splits == [("2026-03-30", 2.0)]
        assert meta["exchangeName"] == "JPX"

    def test_no_events_is_no_split_and_errors_are_unavailable(self):
        """「分割が無い」（`[]`）と「取れなかった」（None）を同じ形にしない。"""
        assert M.parse_yahoo_splits(self.NO_SPLIT_CHART)[0] == []
        assert M.parse_yahoo_splits(self.NOT_FOUND_CHART)[0] is None
        assert M.parse_yahoo_splits({})[0] is None
        broken = {"chart": {"result": [{"meta": {}, "events": {"splits": {"1": {"date": 1}}}}]}}
        assert M.parse_yahoo_splits(broken)[0] is None

    def test_reverse_split_ratio_follows_the_share_count(self):
        chart = {"chart": {"result": [{"meta": {}, "events": {"splits": {"0": {
            "date": 1774828800, "numerator": 1.0, "denominator": 10.0}}}}]}}
        assert M.parse_yahoo_splits(chart)[0] == [("2026-03-30", pytest.approx(0.1))]

    def test_yahoo_ratio_uses_the_same_half_open_window_as_official(self):
        splits = [("2026-03-30", 2.0), ("2026-06-30", 3.0)]
        assert M.yahoo_ratio_in_window(splits, ("2025-02-14", "2026-05-15")) == (
            pytest.approx(2.0), 1)
        assert M.yahoo_ratio_in_window(splits, ("2026-03-30", "2026-05-15")) == (None, 0)
        assert M.yahoo_ratio_in_window(splits, ("2025-02-14", "2026-12-31"))[0] == (
            pytest.approx(6.0))

    def test_official_judgement(self):
        e = self._ev()
        assert M.judge_against_official(e, [("2026-03-30", 0.5)], []) == (
            "agree", pytest.approx(2.0))
        assert M.judge_against_official(e, [("2026-03-30", 1 / 3)], [])[0] == "disagree"
        # 受信区間が窓 (2025-02-14, 2026-05-15] を覆うのに公式イベントが無い＝分割は無かった
        assert M.judge_against_official(e, [], [("2024-07-01", "2026-06-30")]) == ("absent", None)
        # 区間が窓を覆わない・取り込んでいない＝公式では確かめられない
        assert M.judge_against_official(e, [], [("2025-06-01", "2026-06-30")]) == (
            "unconfirmed", None)
        assert M.judge_against_official(e, [], []) == ("unconfirmed", None)

    def test_official_magnitude_is_not_judged_against_the_official(self):
        """公式から倍率を決めたイベントは公式と比べれば必ず一致する。基準1の分母に入れない。"""
        e = self._ev(official_ratio=2.0)
        assert M.judge_against_official(e, [("2026-03-30", 0.5)], [])[0] == "official_magnitude"

    def test_yahoo_judgement(self):
        e = self._ev()
        splits, _ = M.parse_yahoo_splits(self.BUFFALO_CHART)
        assert M.judge_against_yahoo(e, splits) == ("agree", pytest.approx(2.0))
        assert M.judge_against_yahoo(self._ev(canonical=3.0), splits)[0] == "disagree"
        assert M.judge_against_yahoo(e, [])[0] == "no_split"
        assert M.judge_against_yahoo(e, None)[0] == "unavailable"

    def test_criteria(self):
        ok = M.judge_sources({"agree": 19, "disagree": 1}, {"agree": 27, "no_split": 3})
        assert ok["pass"] is True
        assert ok["criterion1"]["agree_rate"] == pytest.approx(0.95)
        assert ok["criterion3"]["denominator"] == 30
        # 分母が 20 に届かない基準は満たさない
        assert M.judge_sources({"agree": 19}, {"agree": 27})["criterion1"]["pass"] is False
        # 公式で分割なしと確かめられた新規イベントが 1 件でもあれば基準2 は満たさない
        assert M.judge_sources({"agree": 20, "absent": 1}, {"agree": 20})["pass"] is False
        # Yahoo の窓に分割が無いものは不一致として分母に入る。取得できないものは入らない
        c3 = M.judge_sources({"agree": 20}, {"agree": 18, "no_split": 2, "unavailable": 9})[
            "criterion3"]
        assert (c3["denominator"], c3["agree_rate"], c3["pass"]) == (20, pytest.approx(0.9), True)

    def test_criteria_constants_are_the_preregistered_ones(self):
        """決定4-10 で測る前に固定した値。結果を見て動かしたらここで落ちる。"""
        assert (M.SOURCES_MIN_AGREE_RATE, M.SOURCES_MIN_DENOMINATOR, M.SOURCES_MATCH_TOL) == (
            0.90, 20, 0.05)

    def test_ledger_diff_only_adds_consistency_events(self):
        """E02086 の実値。照合を入れると整合度で認めた 1 件が足され、既存は動かない。"""
        from tests.test_corporate_actions import TestConsistencyCrossCheck as T, real_rows
        rows = real_rows("E02086", T.BUFFALO)
        kw = dict(official=T.BUFFALO_OFFICIAL, coverage={}, series={}, pending=None)
        off = C.compute_ledger(rows, consistency_crosscheck=False, **kw)
        on = C.compute_ledger(rows, consistency_crosscheck=True, **kw)
        d = M.ledger_diff(off, on)
        assert d["n_added"] == 1
        assert (d["added_unexpected"], d["removed"], d["changed_existing"]) == ([], [], [])
        # 2019〜2025 の 7 行（2019〜2024 はスピンオフの F の上に掛かる・2025 は新たに補正）
        assert (d["n_rows_changed"], d["n_rows_newly_corrected"], d["n_companies"]) == (7, 1, 1)


class TestPostPeriodSourcesWindow:
    """verify-sources の照合窓を期末後分割に合わせて広げる（#755）。

    日付は #755 の実測の E00167 2024（期末 2024-03-31・Yahoo の 1:2 が 2024-05-30＝期末+60日）と
    E02242 2025（期末 2025-03-31・1:2 が 2025-09-29＝期末+182日）の形。
    """

    SPLIT = [("2024-05-30", 2.0)]

    @staticmethod
    def _ev(year, cross_check="consistency", ec="E00167", canonical=2.0):
        return ev(year, canonical=canonical, ec=ec)._replace(
            source="bps", cross_check=cross_check, lagged_sh_ratio=canonical)

    @staticmethod
    def _by_key(*events):
        return {(e.edinet_code, e.year): e for e in events}

    def test_post_period_split_after_45_days_agrees_for_consistency_events(self):
        e = self._ev(2024)
        assert M.sources_window(e) == ("2023-02-14", "2024-06-29")
        assert M.judge_against_yahoo(e, self.SPLIT, window=M.sources_window(e)) == (
            "agree", pytest.approx(2.0))
        # 本番の窓（当期末+45日）では本物の分割を読み違えていた
        assert C.event_window(e) == ("2023-02-14", "2024-05-15")
        assert M.judge_against_yahoo(e, self.SPLIT)[0] == "no_split"

    def test_eps_events_keep_the_production_window(self):
        e = self._ev(2024, cross_check="eps")
        assert M.sources_window(e) == C.event_window(e)
        assert M.judge_against_yahoo(e, self.SPLIT, window=M.sources_window(e))[0] == "no_split"
        [r] = M.judge_rows_against_official([e], {}, {}, claimed={})
        assert r["window"] == C.event_window(e)

    def test_split_beyond_the_widened_window_stays_no_split(self):
        """E02242 2025 の形（期末+182日＝翌年度の期中）は広げた窓にも入らない＝既知の例外。"""
        e = self._ev(2025)
        assert M.judge_against_yahoo(e, [("2025-09-29", 2.0)],
                                     window=M.sources_window(e))[0] == "no_split"

    def test_end_days_is_adjustable(self):
        e = self._ev(2024)
        assert M.sources_window(e, end_days=45) == C.event_window(e)
        assert M.build_parser().parse_args(["verify-sources"]).post_period_end_days == 90
        assert M.POST_PERIOD_WINDOW_END_DAYS == 90

    def test_one_split_is_counted_as_agree_by_one_event_only(self):
        """広げた窓は翌年度の窓（前期末-45日から）と重なる。古い年が先に一致に数え、新しい年は使えない。"""
        y1, y2 = self._ev(2024), self._ev(2025)
        # 手当てが無ければ両方が同じ分割を一致に数える
        assert all(M.judge_against_yahoo(e, self.SPLIT, window=M.sources_window(e))[0] == "agree"
                   for e in (y1, y2))
        claimed: dict = {}
        rows = M.judge_rows_against_official([y2, y1], {}, {}, claimed=claimed)
        assert [(r["year"], r["official_status"]) for r in rows] == [
            (2024, "unconfirmed"), (2025, "unconfirmed")]
        M.judge_rows_against_yahoo(rows, self._by_key(y1, y2), {"E00167": self.SPLIT},
                                   claimed=claimed)
        assert [(r["year"], r["yahoo_status"], r["withheld"]) for r in rows] == [
            (2024, "agree", []), (2025, "no_split", ["2024-05-30"])]

    def test_disagreeing_event_does_not_take_the_split(self):
        y1, y2 = self._ev(2024, canonical=3.0), self._ev(2025)
        claimed: dict = {}
        rows = M.judge_rows_against_official([y1, y2], {}, {}, claimed=claimed)
        M.judge_rows_against_yahoo(rows, self._by_key(y1, y2), {"E00167": self.SPLIT},
                                   claimed=claimed)
        assert [r["yahoo_status"] for r in rows] == ["disagree", "agree"]

    def test_split_counted_by_the_official_is_not_counted_again_by_yahoo(self):
        y1, y2 = self._ev(2024), self._ev(2025)
        official = {"E00167": [("2024-05-30", 0.5)]}
        claimed: dict = {}
        rows = M.judge_rows_against_official([y1, y2], official, {}, claimed=claimed)
        assert [(r["year"], r["official_status"], r["withheld"]) for r in rows] == [
            (2024, "agree", []), (2025, "unconfirmed", ["2024-05-30"])]
        pending = [r for r in rows if r["official_status"] == "unconfirmed"]
        M.judge_rows_against_yahoo(pending, self._by_key(y1, y2), {"E00167": self.SPLIT},
                                   claimed=claimed)
        assert pending[0]["yahoo_status"] == "no_split"
        # 公式の受信区間が窓を覆えば、残ったイベントは「公式で分割なしと確かめられた」（基準2）に数えられる
        rows = M.judge_rows_against_official(
            [y1, y2], official, {"E00167": [("2023-01-01", "2025-12-31")]}, claimed={})
        assert [r["official_status"] for r in rows] == ["agree", "absent"]

    def test_claims_do_not_cross_companies(self):
        a, b = self._ev(2024, ec="E00001"), self._ev(2024, ec="E00002")
        claimed: dict = {}
        rows = M.judge_rows_against_official([a, b], {}, {}, claimed=claimed)
        M.judge_rows_against_yahoo(rows, self._by_key(a, b),
                                   {"E00001": self.SPLIT, "E00002": self.SPLIT}, claimed=claimed)
        assert [r["yahoo_status"] for r in rows] == ["agree", "agree"]


class TestVerifyInPeriod:
    """`verify-sources --axis in-period`（#756・ADR-0055 決定4-13）の純関数。

    検体の行は `tests/test_corporate_actions.py::TestInPeriodDecomposition` の実値。Yahoo の分割の日付と比は
    Issue #756 の本文（`verify-sources` が 2026-09-26 に Yahoo から読んだもの）。
    """

    @staticmethod
    def _ledgers(ec="E35140"):
        from tests.test_corporate_actions import TestInPeriodDecomposition as T, real_rows
        rows = real_rows(ec, getattr(T, ec))
        kw = dict(official={}, coverage={}, series={}, pending=None)
        return (C.compute_ledger(rows, in_period_decompose=False, **kw),
                C.compute_ledger(rows, in_period_decompose=True, **kw))

    def test_ledger_diff_only_adds_in_period_events(self):
        off, on = self._ledgers()
        d = M.ledger_diff(off, on, expected=lambda e: e.source == "in_period")
        assert d["n_added"] == 1
        assert (d["added_unexpected"], d["removed"], d["changed_existing"]) == ([], [], [])
        # 2019〜2021 の 3 行の F が 2 -> 4（新たに補正された行は無い）
        assert (d["n_rows_changed"], d["n_rows_newly_corrected"], d["n_companies"]) == (3, 0, 1)
        # 整合度照合の述語のままなら「照合以外で増えた」に数える＝述語が効いている
        assert M.ledger_diff(off, on)["added_unexpected"] == [["E35140", 2022, "2022-09-30", "in_period"]]

    def test_pairs_carry_the_product(self):
        _, on = self._ledgers()
        [(ip, partner, combined)] = M.in_period_pairs(on.events)
        assert (ip.source, partner.source, ip.year, partner.year) == ("in_period", "bps", 2022, 2022)
        assert combined == pytest.approx(4.0)

    def test_window_reaches_past_the_filing_deadline(self):
        """期末後分割の権利落ち日は、提出期限（期末から 3 か月）より前に来る。+45日では狭い（決定4-10）。"""
        _, on = self._ledgers()
        [(ip, _, _)] = M.in_period_pairs(on.events)
        assert M.in_period_window(ip) == ("2021-08-16", "2022-12-31")
        assert C.event_window(ip) == ("2021-08-16", "2022-11-14")

    def test_product_is_judged_against_yahoo_and_official(self):
        _, on = self._ledgers()
        [(ip, partner, combined)] = M.in_period_pairs(on.events)
        judge, win = partner._replace(canonical=combined), M.in_period_window(ip)
        both = [("2021-12-29", 2.0), ("2022-09-29", 2.0)]
        assert M.judge_against_yahoo(judge, both, window=win) == ("agree", pytest.approx(4.0))
        # 期末後の 1 回だけ（分解しない今の F と同じ値）は不一致
        assert M.judge_against_yahoo(judge, both[1:], window=win)[0] == "disagree"
        assert M.judge_against_yahoo(judge, [], window=win)[0] == "no_split"
        official = [("2021-12-29", 0.5), ("2022-09-29", 0.5)]
        assert M.judge_against_official(judge, official, [], window=win) == (
            "agree", pytest.approx(4.0))
        # 受信区間が広い窓を覆うのに公式イベントが無い＝分割は無かった。覆わなければ確かめられない
        assert M.judge_against_official(judge, [], [("2021-01-01", "2023-06-30")], window=win) == (
            "absent", None)
        assert M.judge_against_official(judge, [], [("2021-01-01", "2022-11-30")], window=win) == (
            "unconfirmed", None)

    def test_criteria(self):
        clean = {"changed_existing": [], "removed": [], "added_unexpected": []}
        ok = M.judge_in_period(clean, {"unconfirmed": 5, "agree": 1}, {"agree": 3, "unavailable": 2}, 6)
        assert ok["pass"] is True
        assert (ok["criterion3"]["confirmed"], ok["criterion3"]["required"]) == (4, 3)
        # 判定できた組が 1 件でも食い違えば基準2 を満たさない（窓に分割が無いものも不一致）
        assert M.judge_in_period(clean, {}, {"agree": 5, "no_split": 1}, 6)["criterion2"]["pass"] is False
        assert M.judge_in_period(clean, {"absent": 1}, {"agree": 5}, 6)["criterion2"]["pass"] is False
        # 判定できた組が半数に届かなければ基準3 を満たさない
        c3 = M.judge_in_period(clean, {}, {"agree": 2, "unavailable": 4}, 6)["criterion3"]
        assert (c3["pass"], c3["required"], c3["unavailable"]) == (False, 3, 4)
        # 既存のイベントが動いたら基準1 を満たさない
        moved = dict(clean, changed_existing=[["E1", 2022, "2022-03-31", "bps"]])
        assert M.judge_in_period(moved, {}, {"agree": 6}, 6)["criterion1"]["pass"] is False
        # 分けた組が無ければ採用しない
        assert M.judge_in_period(clean, {}, {}, 0)["pass"] is False

    def test_criteria_constants_are_the_preregistered_ones(self):
        """決定4-13 で測る前に固定した値。結果を見て動かしたらここで落ちる。"""
        assert (M.IN_PERIOD_WINDOW_END_DAYS, M.IN_PERIOD_MIN_CONFIRMED_SHARE, M.SOURCES_MATCH_TOL) == (
            92, 0.5, 0.05)


class TestConsistencyAxisReadsInPeriodPairs:
    """verify-sources（整合度照合の軸）が、期中の分割を分けた組（決定4-13）を想定外・不一致に数えない（#898）。

    検体は `TestVerifyInPeriod` と同じ実値（E35140・E35767）。組の期末後イベントは整合度照合で認めたもので、
    分解はそれを相方にして期中のイベントを足す。Yahoo の分割の日付は `TestInPeriodDecomposition` の注記より。
    """

    YAHOO = {"E35140": [("2021-12-29", 2.0), ("2022-09-29", 2.0)],
             "E35767": [("2021-12-06", 2.0), ("2022-08-30", 2.0)]}

    @staticmethod
    def _ledgers(ec):
        from tests.test_corporate_actions import TestInPeriodDecomposition as T, real_rows
        rows = real_rows(ec, getattr(T, ec))
        kw = dict(official={}, coverage={}, series={}, pending=None)
        return (C.compute_ledger(rows, consistency_crosscheck=False, **kw),
                C.compute_ledger(rows, consistency_crosscheck=True, **kw))

    @staticmethod
    def _targets(on):
        return [e for e in on.events if e.source == "bps" and e.cross_check == "consistency"]

    @pytest.mark.parametrize("ec", ["E35140", "E35767"])
    def test_in_period_partnered_by_consistency_is_expected(self, ec):
        off, on = self._ledgers(ec)
        d = M.ledger_diff(off, on, expected=M.consistency_rule_events(on.events))
        assert d["n_added"] == 2
        assert (d["added_unexpected"], d["removed"], d["changed_existing"]) == ([], [], [])
        # 整合度照合だけの述語（#898 以前の verify-sources）は、組の期中のイベントを想定外に数えていた
        assert [k[3] for k in M.ledger_diff(off, on)["added_unexpected"]] == ["in_period"]

    def test_in_period_without_a_consistency_partner_stays_unexpected(self):
        import dataclasses
        off, on = self._ledgers("E35140")
        [ip] = [e for e in on.events if e.source == "in_period"]
        [partner] = self._targets(on)
        key = ["E35140", 2022, "2022-09-30"]
        # 相方が無い／相方が整合度照合でない（そのときは相方自身も想定外）
        for events, unexpected in (([ip], ["in_period"]),
                                   ([ip, partner._replace(cross_check="eps")], ["bps", "in_period"])):
            lone = dataclasses.replace(on, events=events)
            d = M.ledger_diff(off, lone, expected=M.consistency_rule_events(lone.events))
            assert d["added_unexpected"] == [key + [s] for s in unexpected]

    @pytest.mark.parametrize("ec", ["E35140", "E35767"])
    def test_pair_partner_is_judged_by_the_product(self, ec):
        _, on = self._ledgers(ec)
        targets = self._targets(on)
        judged = M.judged_as_pairs(targets, on.events)
        assert [(e.year, e.canonical) for e in targets] == [(2022, pytest.approx(2.0))]
        assert [(e.year, e.canonical) for e in judged] == [(2022, pytest.approx(4.0))]

        def yahoo(events):
            claimed: dict = {}
            rows = M.judge_rows_against_official(events, {}, {}, claimed=claimed)
            M.judge_rows_against_yahoo(rows, {(e.edinet_code, e.year): e for e in events},
                                       self.YAHOO, claimed=claimed)
            return [(r["yahoo_status"], r["yahoo_ratio"]) for r in rows]

        # 窓に期中と期末後の 1:2 が 2 本。期末後の 1 回分（2.0）と比べると不一致、組の積（4.0）なら一致
        assert yahoo(judged) == [("agree", pytest.approx(4.0))]
        assert yahoo(targets) == [("disagree", pytest.approx(4.0))]
        # 公式も同じ窓・同じ倍率で比べる
        official = {ec: [(d, 0.5) for d, _ in self.YAHOO[ec]]}
        [r] = M.judge_rows_against_official(judged, official, {}, claimed={})
        assert (r["official_status"], r["official_ratio"]) == ("agree", pytest.approx(4.0))

    def test_events_outside_a_pair_are_judged_as_before(self):
        e = TestPostPeriodSourcesWindow._ev(2024)
        assert M.judged_as_pairs([e], [e]) == [e]
        _, on = self._ledgers("E35140")
        assert M.judged_as_pairs([e], on.events) == [e]
