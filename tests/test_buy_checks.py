"""買う前の確認 3 点（buy_checks.py・#1540）のテスト。

いちばん困るのは、**確かめられなかった会社が「印なし＝問題なし」に見える**こと。画面は壊れず、失敗として現れない。
そこで、どのケースも `check()` を通し、「当てはまらない」と言えない項目があれば必ず印が付くことを一緒に確かめる。
"""
from __future__ import annotations

import re
from datetime import date
from pathlib import Path

import pytest

import buy_checks as B
import corporate_actions as CA
from database import JQuantsAdjFactorEvent, StatementDisclosure

ROOT = Path(__file__).resolve().parent.parent
FY25, FY26, FY27 = date(2025, 3, 31), date(2026, 3, 31), "2027-03-31"

_seq = iter(range(1, 10_000))


def disc(day="2026-08-07", kind="1QFinancialStatements_Consolidated_JP", fy=FY27, **kw):
    """会社予想の開示 1 件。既定は 2027 年 3 月期の第 1 四半期の短信（予想の数字は渡したものだけ）。"""
    n = next(_seq)
    return StatementDisclosure(**{"disc_no": f"{n:08d}", "disc_time": "15:00:00", "disc_date": day, "doc_type": kind,
                                  "edinet_code": "E00001", "cur_fy_en": fy, **kw})


def fy_disc(day="2026-05-14", **kw):
    """2026 年 3 月期の本決算の短信。予想は翌期（nxf_*）だけに入る。"""
    return disc(day, "FYFinancialStatements_Consolidated_JP", fy="2026-03-31", nxt_fy_en=FY27, **kw)


def years(*dps, last=FY26, **last_kw):
    """12 か月ずつ離れた通期。最後の 1 期にだけ補正係数などを渡せる。"""
    n = len(dps)
    out = [B.Annual(last.replace(year=last.year - (n - 1 - i)), v) for i, v in enumerate(dps)]
    out[-1] = B.Annual(last, dps[-1], **last_kw)
    return out


OK_FORECAST = [disc(f_div_ann=100.0, f_np=5e9)]


def check(annuals, disclosures=OK_FORECAST, splits=()):
    got = B.evaluate(annuals, disclosures, splits)
    assert [i["key"] for i in got["items"]] == ["dividend", "forecast", "split"]
    open_items = [i for i in got["items"] if i["level"] != B.OK]
    assert bool(open_items) == bool(got["tags"]), f"印と 3 行が食い違う: {got}"
    assert any(t["level"] == B.STOP for t in got["tags"]) == any(i["level"] == B.STOP for i in open_items)
    return got


def labels(got):
    return [t["label"] for t in got["tags"]]


def text_of(got, key):
    return next(i["text"] for i in got["items"] if i["key"] == key)


class TestDividendRise:
    """①特別配当・記念配当で、配当利回りが高く見えていないか。"""

    @pytest.mark.parametrize("now, tagged", [(150.0, True), (149.0, False), (90.0, False)])
    def test_the_line_is_exactly_one_and_a_half_times(self, now, tagged):
        got = check(years(100.0, now), [disc(f_div_ann=now, f_np=1e9)])
        assert ("増配" in labels(got)) is tagged

    def test_says_it_cannot_tell_a_special_dividend(self):
        text = text_of(check(years(10.0, 80.0), [disc(f_div_ann=80.0, f_np=1e9)]), "dividend")
        assert "80 円" in text and "10 円" in text and "8 倍" in text
        assert "特別配当" in text and "開示で確かめ" in text

    @pytest.mark.parametrize("before", [0.0, None])
    def test_a_dividend_after_none_is_a_rise(self, before):
        """記念配当での復配がありうる。空欄はほぼ無配（例外 0.2%）。"""
        got = check(years(before, 30.0), [disc(f_div_ann=30.0, f_np=1e9)])
        assert labels(got) == ["増配"]

    @pytest.mark.parametrize("now", [0.0, None])
    def test_no_dividend_has_no_yield_to_check(self, now):
        assert labels(check(years(50.0, now), [disc(f_np=1e9)])) == []

    def test_a_ratio_just_under_the_line_is_not_shown_as_the_line(self):
        """149.9 円を「1.5 倍」と書くと、印が付かない理由が読めない（切り捨てて出す）。"""
        got = check(years(100.0, 149.9), [disc(f_div_ann=149.9, f_np=1e9)])
        assert labels(got) == [] and "1.49 倍" in text_of(got, "dividend")

    def test_one_year_of_records_is_not_called_clear(self):
        assert labels(check(years(50.0), [disc(f_div_ann=50.0, f_np=1e9)])) == ["配当未比較"]

    @pytest.mark.parametrize("ends", [
        (date(2024, 3, 31), date(2025, 3, 31), date(2025, 12, 31)),      # 最新の期が 9 か月
        (date(2024, 3, 31), date(2024, 12, 31), date(2025, 12, 31)),     # 前の期が 9 か月
    ])
    def test_a_short_year_is_not_compared(self, ends):
        annuals = [B.Annual(e, d) for e, d in zip(ends, (50.0, 50.0, 100.0))]
        got = check(annuals, [disc(fy="2026-12-31", f_div_ann=100.0, f_np=1e9)])
        assert labels(got) == ["配当未比較"]


class TestForecast:
    """②会社が減配・赤字の見込みを出していないか。"""

    @pytest.mark.parametrize("forecast, tagged", [(95.0, True), (95.1, False), (0.0, True), (120.0, False)])
    def test_the_line_is_exactly_five_percent(self, forecast, tagged):
        got = check(years(100.0, 100.0), [disc(f_div_ann=forecast, f_np=1e9)])
        assert ("減配予想" in labels(got)) is tagged

    def test_shows_the_numbers_the_year_and_the_day(self):
        text = text_of(check(years(80.0, 80.0), [disc("2026-08-07", f_div_ann=40.0, f_np=-3.2e8)]), "forecast")
        for part in ("40 円", "80 円", "50%", "2027年3月期", "2026-08-07", "3.2 億円の赤字"):
            assert part in text, (part, text)

    def test_a_loss_forecast_in_a_quarterly_report(self):
        assert labels(check(years(100.0, 100.0), [disc(f_div_ann=100.0, f_np=-1.0)])) == ["赤字予想"]

    def test_a_zero_profit_forecast_is_neither(self):
        """純利益 0 円の予想は実在する（41 社・2026-12-23）。「0 万円の黒字」と書かない。"""
        got = check(years(100.0, 100.0), [disc(f_div_ann=100.0, f_np=0.0)])
        assert labels(got) == [] and "純利益の予想は 0 円です" in text_of(got, "forecast")

    def test_a_loss_forecast_for_next_year_in_the_annual_report(self):
        """本決算の短信は、翌期の予想だけを持つ。"""
        assert labels(check(years(100.0, 100.0), [fy_disc(nxf_np=-1e8, nxf_div_ann=100.0)])) == ["赤字予想"]

    @pytest.mark.parametrize("forecast, tagged", [(95.0, True), (95.1, False), (0.0, True), (120.0, False)])
    def test_next_years_dividend_in_the_annual_report_has_the_same_line(self, forecast, tagged):
        """最新の短信が本決算の社は、翌期の配当予想でしか確かめられない（#1549）。"""
        got = check(years(100.0, 100.0), [fy_disc(nxf_div_ann=forecast, nxf_np=1e9)])
        assert labels(got) == (["減配予想"] if tagged else [])
        assert "2027年3月期の配当予想は" in text_of(got, "forecast") and "2026-05-14" in text_of(got, "forecast")

    def test_an_annual_report_without_a_dividend_forecast_is_named(self):
        """「未定」とした社と、この項目を集め始める前の開示。どちらも空欄で、見分けは付かない。"""
        got = check(years(100.0, 100.0), [fy_disc(nxf_np=1e9)])
        assert labels(got) == ["配当予想不明"]
        assert "会社が出していないか、まだ集めていません" in text_of(got, "forecast")

    def test_a_revision_after_the_annual_report_wins(self):
        got = check(years(100.0, 100.0), [fy_disc(nxf_div_ann=100.0, nxf_np=1e9),
                                          disc("2026-06-20", "DividendForecastRevision", f_div_ann=50.0)])
        assert labels(got) == ["減配予想"] and "2026-06-20" in text_of(got, "forecast")

    def test_a_forecast_for_the_reported_year_is_not_used(self):
        """最新の通期と同じ年度の予想は、もう終わった年の数字。"""
        got = check(years(100.0, 100.0), [disc("2026-02-10", "3QFinancialStatements_Consolidated_JP",
                                               fy="2026-03-31", f_div_ann=10.0, f_np=-1e9)])
        assert labels(got) == ["予想なし"]

    def test_next_years_forecast_is_not_used_once_that_year_is_reported(self):
        """翌期の決算が先に届いた社。予想していた年は、もう終わっている。"""
        got = check(years(100.0, 100.0, last=date(2027, 3, 31)), [fy_disc(nxf_div_ann=50.0, nxf_np=-1e9)])
        assert labels(got) == ["予想なし"]

    @pytest.mark.parametrize("numbers, expected", [
        ({"f_np": 1e9}, ["配当予想不明"]), ({"f_div_ann": 100.0}, ["利益予想不明"]), ({}, ["予想なし"])])
    def test_missing_forecasts_are_named(self, numbers, expected):
        assert labels(check(years(100.0, 100.0), [disc(**numbers)])) == expected

    def test_no_disclosure_at_all(self):
        assert labels(check(years(100.0, 100.0), [])) == ["予想なし"]

    def test_a_company_without_dividends_cannot_cut_them(self):
        assert labels(check(years(0.0, 0.0), [disc(f_np=1e9)])) == []

    def test_a_withdrawn_forecast_is_not_replaced_by_an_old_one(self):
        """最新の短信で予想を取り下げた社に、前の短信の予想を当てない。"""
        got = check(years(100.0, 100.0), [disc("2026-08-07", f_div_ann=50.0, f_np=-1e9),
                                          disc("2026-11-07", "2QFinancialStatements_Consolidated_JP")])
        assert labels(got) == ["予想なし"]

    def test_a_revision_after_the_report_wins(self):
        got = check(years(100.0, 100.0), [disc("2026-08-07", f_div_ann=100.0, f_np=1e9),
                                          disc("2026-09-01", "EarnForecastRevision", f_np=-1e9),
                                          disc("2026-09-02", "DividendForecastRevision", f_div_ann=20.0)])
        assert labels(got) == ["減配予想", "赤字予想"]
        assert "2026-09-01" in text_of(got, "forecast") and "2026-09-02" in text_of(got, "forecast")

    def test_a_revision_on_the_day_of_the_report_counts(self):
        """修正と短信は同じ日に出ることが多い。時刻が短信より前でも使う。"""
        got = check(years(100.0, 100.0), [disc("2026-08-07", "DividendForecastRevision", disc_time="13:00:00",
                                               f_div_ann=20.0), disc("2026-08-07", f_np=1e9)])
        assert labels(got) == ["減配予想"]

    def test_a_short_forecast_year_is_not_compared(self):
        """決算期を変える年は、9 か月ぶんの配当予想が減配に見える。"""
        got = check(years(100.0, 100.0), [disc(fy="2026-12-31", f_div_ann=75.0, f_np=1e9)])
        assert labels(got) == ["配当未比較"]

    def test_a_short_latest_year_is_not_compared_with_a_full_year(self):
        """9 か月ぶんの実績 75 円に、12 か月ぶんの予想 90 円。月割りでは減配なのに、多く見える。"""
        got = check([B.Annual(FY25, 100.0), B.Annual(date(2025, 12, 31), 75.0)],
                    [disc(fy="2026-12-31", f_div_ann=90.0, f_np=1e9)])
        assert labels(got) == ["配当未比較"] and "比べていません" in text_of(got, "forecast")


class TestSplit:
    """③分割・併合が 1 株あたりの数字に反映されているか。分割した社を減配・増配と取り違えない。"""

    AFTER = {"factor": 5.0}                       # 最新の通期より後の 1:5 分割
    EVENT = [("2026-06-29", 0.2)]                 # 同じ分割の公式の記録（過去の株価に掛ける係数）

    def split_years(self, dps=100.0):
        return [B.Annual(FY25, dps, factor=5.0), B.Annual(FY26, dps, **self.AFTER)]

    def test_the_actual_is_put_on_the_new_share_count(self):
        """100 円は分割後の 20 円。予想 22 円は増配で、「8 割の減配」ではない。"""
        got = check(self.split_years(), [disc(f_div_ann=22.0, f_np=1e9)], self.EVENT)
        assert labels(got) == ["分割"]
        assert "20 円" in text_of(got, "forecast") and "22 円" in text_of(got, "forecast")
        assert "2026-06-29 に 1 株 → 5 株の分割" in text_of(got, "split")
        assert "そろえてあります" in text_of(got, "split")

    def test_a_real_cut_after_a_split_is_found(self):
        assert labels(check(self.split_years(), [disc(f_div_ann=18.0, f_np=1e9)], self.EVENT)) == ["減配予想", "分割"]

    def test_a_forecast_made_before_the_split_is_not_compared(self):
        """分割前の株数のままの予想を分割後の実績と比べると、本当の減配が「増配」に見えて隠れる。"""
        got = check(self.split_years(), [disc("2026-05-20", f_div_ann=60.0, f_np=1e9)], self.EVENT)
        assert labels(got) == ["分割"] and "比べていません" in text_of(got, "forecast")

    def test_next_years_forecast_made_before_the_split_is_not_compared(self):
        got = check(self.split_years(), [fy_disc(nxf_div_ann=60.0, nxf_np=1e9)], self.EVENT)
        assert labels(got) == ["分割"] and "比べていません" in text_of(got, "forecast")

    def test_a_split_after_the_interim_record_day_is_not_compared(self):
        """予想 60 円 = 分割前の株数の中間 40 円 + 分割後の期末 20 円。そろえれば 40 円で、実績 50 円からの減配が隠れる。"""
        annuals = [B.Annual(FY25, 100.0, factor=2.0), B.Annual(FY26, 100.0, factor=2.0)]
        got = check(annuals, [disc("2026-11-07", "2QFinancialStatements_Consolidated_JP", f_div_ann=60.0, f_np=1e9)],
                    [("2026-09-29", 0.5)])
        assert labels(got) == ["分割"] and "比べていません" in text_of(got, "forecast")

    def test_a_split_without_a_date_is_not_compared(self):
        """公式の記録は約 12 週遅れる。補正だけが先に入った分割は、予想の前か後かが分からない。"""
        got = check(self.split_years(), [disc(f_div_ann=18.0, f_np=1e9)], [])
        assert labels(got) == ["分割"] and "日付" in text_of(got, "split")

    def test_a_second_split_not_yet_recorded_is_not_compared(self):
        """補正は 2 回ぶん（10 倍）、記録は 1 回ぶん（5 倍）。片方だけ後の予想を、そろったと見なさない。"""
        annuals = [B.Annual(FY25, 100.0, factor=10.0), B.Annual(FY26, 100.0, factor=10.0)]
        got = check(annuals, [disc(f_div_ann=22.0, f_np=1e9)], self.EVENT)
        assert labels(got) == ["分割"] and "比べていません" in text_of(got, "forecast")

    @pytest.mark.parametrize("now, forecast", [(100.0, 50.0), (75.0, 50.0), (50.0, 50.0)])
    def test_a_split_between_the_two_years_compares_nothing(self, now, forecast):
        """年間の配当に分割前と分割後の分が混ざる（75 円 = 50 + 25）。割っても正しい数字にならない。"""
        got = check([B.Annual(FY25, 100.0, factor=2.0), B.Annual(FY26, now)],
                    [disc(f_div_ann=forecast, f_np=1e9)], [("2025-09-29", 0.5)])
        assert labels(got) == ["分割"]
        assert "比べていません" in text_of(got, "dividend") and "比べていません" in text_of(got, "forecast")

    def test_a_split_at_the_year_end_is_put_on_the_new_share_count(self):
        """4 月 1 日付の分割は権利落ちが期末より前で、決算の配当は分割前の株数のまま出る（遅れ・#753）。"""
        annuals = [B.Annual(FY25, 100.0, factor=2.0), B.Annual(FY26, 100.0, shares_lag=2.0, dps_lag=2.0)]
        got = check(annuals, [disc(f_div_ann=50.0, f_np=1e9)], [("2026-03-30", 0.5)])
        assert labels(got) == ["分割"] and "50 円" in text_of(got, "forecast")

    def test_a_restated_year_is_compared_as_it_is(self):
        """前の期の決算が分割後の株数で出し直されていれば、補正は 1 倍のままで、比べてよい。"""
        got = check(years(50.0, 80.0), [disc(f_div_ann=50.0, f_np=1e9)], [("2025-04-30", 0.5)])
        assert labels(got) == ["減配予想", "増配", "分割"]

    def test_a_split_without_a_correction_asks_to_check(self):
        got = check(years(100.0, 100.0), [disc(f_div_ann=20.0, f_np=1e9)], self.EVENT)
        assert labels(got) == ["分割"]
        assert "補正は入っていません" in text_of(got, "split")

    def test_a_consolidation_has_its_own_name(self):
        annuals = [B.Annual(FY25, 1.0, factor=0.1), B.Annual(FY26, 1.0, factor=0.1)]
        got = check(annuals, [disc(f_div_ann=10.0, f_np=1e9)], [("2026-06-29", 10.0)])
        assert labels(got) == ["併合"] and "10 株 → 1 株の併合" in text_of(got, "split")

    def test_an_old_split_is_not_flagged(self):
        """前の期末より前の分割は、どちらの決算にも入っている。"""
        assert labels(check(years(100.0, 100.0), splits=[("2024-09-27", 0.5)])) == []


class TestForecastOnAnotherShareCount:
    """翌期の予想だけが、これから分割した後の株数で書かれている社。公式の記録は約 12 週遅れるので、まだ届いていない。

    2026-05-14 の本決算 487 社では、減配に見えた 44 社のうち 2 社がこれだった（#1549）。
    """

    def report(self, times=1.0, **kw):
        """期末の株数は自己株を除いて 980 万株。`times` は、予想が前提にしている株数が期末の何倍か。"""
        return fy_disc(**{"nxf_np": 9.8e8, "nxf_eps": 100.0 / times, "sh_out_fy": 1e7, "tr_sh_fy": 2e5,
                          "nxf_div_ann": 100.0 / times, **kw})

    def test_is_not_called_a_cut(self):
        """実績 100 円、予想 25 円。1 株を 4 株に分けた後の数字なので、受け取る額は変わらない。"""
        got = check(years(100.0, 100.0), [self.report(times=4.0)])
        assert labels(got) == ["配当未比較"]
        assert "約 4 倍" in text_of(got, "forecast") and "比べていません" in text_of(got, "forecast")

    @pytest.mark.parametrize("times, compared", [(1.0, True), (1.2, True), (1.21, False), (0.8, True), (0.79, False),
                                                 (0.1, False)])
    def test_the_line_is_two_tenths(self, times, compared):
        """新株の発行や自己株買いの差は比べる。1.2 倍以下の分割は、公式の記録 381 件のうち 1 件だけ。"""
        got = check(years(100.0, 100.0), [self.report(times, nxf_div_ann=50.0)])
        assert labels(got) == (["減配予想"] if compared else ["配当未比較"])

    def test_treasury_shares_are_left_out(self):
        """1 株利益は自己株を除いた株数で出る。除かないと、自己株の多い社を取り違える。"""
        report = self.report(sh_out_fy=1.4e7, tr_sh_fy=4.2e6, nxf_div_ann=50.0)
        assert labels(check(years(100.0, 100.0), [report])) == ["減配予想"]

    @pytest.mark.parametrize("numbers", [
        {"nxf_eps": None}, {"nxf_eps": -100.0}, {"sh_out_fy": None}, {"sh_out_fy": 2e5},
        {"nxf_np": 9e6, "nxf_eps": 0.2},                    # 利益がごく小さいと、丸めの誤差で株数が当てにならない
    ])
    def test_compares_as_before_when_the_share_count_is_unknown(self, numbers):
        assert labels(check(years(100.0, 100.0), [self.report(**{"nxf_div_ann": 50.0, **numbers})])) == ["減配予想"]

    @pytest.mark.parametrize("times", [1.0, 2.0])
    def test_a_split_already_in_the_official_list_is_compared(self, times):
        """4 月 1 日付の 1:2 分割。期末の株数は、分割前で書く社も分割後で書く社もある。"""
        annuals = [B.Annual(FY25, 100.0, factor=2.0), B.Annual(FY26, 100.0, shares_lag=2.0, dps_lag=2.0)]
        got = check(annuals, [self.report(times, nxf_div_ann=50.0)], [("2026-03-30", 0.5)])
        assert labels(got) == ["分割"] and "実績（50 円" in text_of(got, "forecast")


class TestTags:
    def test_the_ones_to_pass_on_come_first(self):
        order = [t["label"] for t in B.TAGS.values()]
        assert order[:2] == ["減配予想", "赤字予想"]
        assert [t["level"] for t in B.TAGS.values()] == sorted(
            (t["level"] for t in B.TAGS.values()), key=[B.STOP, B.CHECK].index)

    def test_each_tag_carries_its_reason(self):
        got = check(years(10.0, 80.0), [disc(f_div_ann=40.0, f_np=1e9)])
        notes = {t["label"]: t["note"] for t in got["tags"]}
        assert notes["増配"] == text_of(got, "dividend") and notes["減配予想"] == text_of(got, "forecast")


class TestLoad:
    """DB からの読み込み。"""

    @pytest.fixture
    def seeded(self, db, make_metric, make_company):
        for ec, sec in (("E00001", "1001"), ("E00002", "1002")):
            db.add(make_company(edinet_code=ec, sec_code=sec))
            db.add_all([make_metric(edinet_code=ec, year=y, period_end=f"{y}-03-31", dps=v)
                        for y, v in ((2025, 10.0), (2026, 80.0))])
        db.add(disc("2026-08-07", f_div_ann=40.0, f_np=1e9))
        db.commit()
        return db

    def test_reads_each_company_and_skips_unknown_ones(self, seeded):
        got = B.load(seeded, ["E00001", "E00002", "E99999"])
        assert set(got) == {"E00001", "E00002"}
        assert labels(got["E00001"]) == ["減配予想", "増配"]
        assert labels(got["E00002"]) == ["増配", "予想なし"]

    @pytest.mark.parametrize("eps, expected", [(100.0, ["減配予想", "増配"]), (25.0, ["増配", "配当未比較"])])
    def test_reads_what_next_years_forecast_needs(self, seeded, eps, expected):
        """本決算の短信だけの社。前提の株数（10 億円 ÷ 1 株利益）は、期末の 1,000 万株と同じか、その 4 倍。"""
        seeded.add(fy_disc(edinet_code="E00002", nxf_div_ann=40.0, nxf_np=1e9, nxf_eps=eps,
                           sh_out_fy=1.2e7, tr_sh_fy=2e6))
        seeded.commit()
        assert labels(B.load(seeded, ["E00002"])["E00002"]) == expected

    def test_two_annual_rows_in_one_year_are_ordered_by_the_closing_day(self, db, make_metric):
        """決算期を変えた年は、同じ year に通期が 2 行ある（#1473）。"""
        db.add_all([make_metric(year=2025, period_end="2025-12-31", dps=30.0),
                    make_metric(year=2025, period_end="2025-03-31", dps=40.0)])
        db.commit()
        assert "比べていません" in text_of(B.load(db, ["E00001"])["E00001"], "dividend")

    def test_rights_offerings_in_the_official_list_are_not_splits(self, seeded, monkeypatch):
        """新株予約権の無償割当は、公式の係数にはあるが株数は動いていない（#652）。"""
        seeded.add_all([JQuantsAdjFactorEvent(edinet_code=ec, event_date="2026-06-29", adj_factor=0.5)
                        for ec in ("E00001", "E00002")])
        seeded.commit()
        monkeypatch.setattr(CA, "WITHHELD_OFFICIAL_ADJUSTMENTS", {"E00001": (("2026-06-01", "2026-06-30", 0.5, "x"),)})
        got = B.load(seeded, ["E00001", "E00002"])
        assert "分割" not in labels(got["E00001"]) and "分割" in labels(got["E00002"])

    def test_splits_registered_for_regional_exchanges_are_read(self, seeded, monkeypatch):
        """札証・福証だけの社は公式の表に行が無く、登録表が日付を持つ（#1254）。"""
        monkeypatch.setattr(CA, "REGISTERED_SPLITS", {"E00001": (("2026-06-29", 0.25, "x"),)})
        assert "2026-06-29 に 1 株 → 4 株の分割" in text_of(B.load(seeded, ["E00001"])["E00001"], "split")

    def test_no_codes_reads_nothing(self, db):
        assert B.load(db, []) == {}


class TestAsOf:
    def test_says_until_which_day_the_forecasts_are_seen(self, db, make_company):
        db.add(make_company())
        db.add_all([disc("2026-08-07"), disc("2026-09-08")])
        db.commit()
        got = B.asof(db)
        assert got["disclosed_until"] == "2026-09-08" and "2026-09-08 まで" in got["note"]

    def test_the_guidance_covers_the_whole_gap(self):
        """TDnet で見られるのは 31 日分で、12 週の空きには足りない。"""
        note = B.note_text("2026-09-08")
        assert "31 日" in note and "東証上場会社情報サービス" in note

    def test_an_empty_table_is_not_shown_as_a_day(self, db):
        got = B.asof(db)
        assert got["disclosed_until"] is None and "None" not in got["note"]


class TestEndpoints:
    @pytest.fixture
    def client(self, db, make_metric, make_company):
        from fastapi.testclient import TestClient

        import api
        db.add(make_company())
        db.add_all([make_metric(year=y, period_end=f"{y}-03-31", dps=v) for y, v in ((2025, 10.0), (2026, 80.0))])
        db.add(disc("2026-08-07", f_div_ann=40.0, f_np=1e9))
        db.commit()
        api.app.dependency_overrides[api.get_db] = lambda: db
        try:
            yield TestClient(api.app)
        finally:
            api.app.dependency_overrides.clear()

    def test_checks_the_companies_it_is_given(self, client):
        r = client.get("/api/buy-checks?codes=E00001,E00002")
        assert r.status_code == 200, r.text
        body = r.json()
        assert labels(body["checks"]["E00001"]) == ["減配予想", "増配"] and "E00002" not in body["checks"]
        assert body["disclosed_until"] == "2026-08-07" and body["note"]

    @pytest.mark.parametrize("codes", ["", "abc", "E00001,1001", ",".join(f"E{i:05d}" for i in range(51))])
    def test_rejects_malformed_lists(self, client, codes):
        assert client.get("/api/buy-checks", params={"codes": codes}).status_code == 400

    def test_the_company_page_gets_the_same_result(self, client):
        page = client.get("/api/financials/E00001").json()["buy_checks"]
        table = client.get("/api/buy-checks?codes=E00001").json()
        assert page["items"] == table["checks"]["E00001"]["items"]
        assert page["note"] == table["note"]


class TestOnlyShown:
    def test_no_model_reads_it(self):
        """順位・点数・売買の判定へ混ぜない（混ぜるなら事前登録が要る）。"""
        readers = [p.name for p in (ROOT / "plugins").glob("*.py") if "buy_checks" in p.read_text(encoding="utf-8")]
        assert readers == []


class TestCompanyPage:
    HTML = (ROOT / "templates" / "company.html").read_text(encoding="utf-8")
    JS = (ROOT / "static" / "js" / "company.js").read_text(encoding="utf-8")

    def test_sits_above_the_cards(self):
        assert self.HTML.index('id="co-buy-checks"') < self.HTML.index('id="summary-cards"')

    def test_only_renders_the_server_text(self):
        body = re.search(r"function buyChecks\(.*?\n\}", self.JS, flags=re.S).group(0)
        assert "esc(i.text)" in body and "esc(i.title)" in body and "esc(i.label)" in body and "esc(c.note)" in body
        assert "buyChecks(d.buy_checks)" in self.JS
