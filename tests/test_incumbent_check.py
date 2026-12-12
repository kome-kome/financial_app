"""買いに使っているモデルを単純な基準線と年 1 回比べる点検（#1430）: `scripts.incumbent_check`。

本物の DB と週次株価は使わず、合成の写しと週次足で確かめる。4 つの判定と連続の回数・12 月の写しの答えが出そろうまで
読まないこと・記録済みの年を計算し直さないこと・DB へ書かないことを見る。
"""
import contextlib
import json
import math
from datetime import date, timedelta

import pytest

import database
import plugins.macro_snapshots as ms
import prediction_snapshots as PS
import scripts.incumbent_check as C
import scripts.run_daytime as rd
from database import PredictionSnapshot
from scripts import prereg

SHA = prereg.body_sha256(prereg.read_document(C.PREREG))
N_CO = 60
MONTHS = [f"2027-{m:02d}-01" for m in range(1, 13)]
READ_DAY = "2028-12-05"               # 2027-12-01 の写し + 52 週（2028-11-29）を過ぎた日


def _growth(k: int) -> float:
    return (k - N_CO // 2) * 0.002


def _code(k: int) -> str:
    return f"E{k:05d}"


def _prices(n_bars: int = 160) -> dict:
    """社 k は毎週 g_k ずつ値上がりする。最初の足は 2026-12-04（金）、最後は 2029-12-21。"""
    dates = [(date(2026, 12, 4) + timedelta(weeks=i)).isoformat() for i in range(n_bars)]
    return {_code(k): [ms._WEEKLY_PX(t, 100.0 * math.exp(_growth(k) * i), None) for i, t in enumerate(dates)]
            for k in range(N_CO)}


def _rows(quality: dict, sds=MONTHS) -> list:
    """`quality` は {源: 係数 or {写した日: 係数}}。+1 は完全な予測、-1 は真逆。0 は成長率と無関係な並び。"""
    out = []
    for source, q in quality.items():
        for sd in sds:
            c = q.get(sd) if isinstance(q, dict) else q
            if c is None:
                continue
            for k in range(N_CO):
                noise = ((k * 37) % N_CO - N_CO / 2) * 0.002
                out.append((sd, source, _code(k), c * _growth(k) + (1 - abs(c)) * noise, None, "2026-12-30"))
    return out


def _read(quality, today=READ_DAY, history=None, sds=MONTHS):
    return C.run(_rows(quality, sds), _prices(), today, history or {})


def _by_model(rep: dict) -> dict:
    return {r["model"]: r for r in rep["readings"]}


class TestVerdict:
    @pytest.mark.parametrize("args, want", [
        ((12, -0.01, -0.02), C.BELOW), ((12, 0.01, 0.02), C.ABOVE),
        ((12, 0.01, -0.02), C.SPLIT), ((12, -0.01, 0.02), C.SPLIT), ((12, 0.0, 0.02), C.SPLIT),
        ((10, -0.01, -0.02), C.BELOW), ((9, -0.01, -0.02), C.NOT_JUDGED), ((0, None, None), C.NOT_JUDGED),
    ])
    def test_the_four_verdicts(self, args, want):
        assert C.verdict(*args) == want

    def test_streak(self):
        assert C.below_streak({2027: C.BELOW, 2028: C.BELOW}) == 2
        assert C.below_streak({2027: C.BELOW, 2028: C.NOT_JUDGED, 2029: C.BELOW}) == 2     # 数えず、切らない
        assert C.below_streak({2027: C.BELOW, 2028: C.SPLIT, 2029: C.BELOW}) == 1
        assert C.below_streak({2027: C.BELOW, 2028: C.ABOVE}) == 0
        assert C.below_streak({}) == 0

    def test_the_document_has_the_same_lines(self):
        body, _ = prereg.split_document(prereg.read_document(C.PREREG))
        assert f"{C.MIN_SNAPSHOTS} 本に満たない" in body and f"**{C.STREAK_TO_ACT} 年続けて**" in body
        assert all(f"| **{v}** |" in body for v in C.VERDICTS)
        assert "数え始めは 2027 年" in body and set(C.INCUMBENTS.values()) == {2027}


class TestYearClosed:
    def test_waits_for_the_december_answers(self):
        assert not C.year_closed(2027, MONTHS, "2028-11-28")
        assert C.year_closed(2027, MONTHS, "2028-11-29")

    def test_a_year_without_december_waits_as_if_written_on_the_31st(self):
        assert not C.year_closed(2027, MONTHS[:11], "2028-12-28")
        assert C.year_closed(2027, MONTHS[:11], "2028-12-29")


class TestRun:
    def test_below_and_above(self):
        """M-6 は真逆の予測で基準線を下回り、M-2 は完全な予測で上回る。"""
        rep = _read({C.M6: -1, C.M2: 1, C.BASELINE: 0})
        got = _by_model(rep)
        assert got[C.M6]["verdict"] == C.BELOW and got[C.M6]["n_snapshots"] == 12
        assert got[C.M6]["rank_ic_diff"] < 0 and got[C.M6]["top_k_excess_diff"] < 0
        assert got[C.M6]["below_streak"] == 1 and got[C.M6]["act"] is False
        assert got[C.M2]["verdict"] == C.ABOVE and got[C.M2]["below_streak"] == 0
        assert got[C.M2]["first_above"] is True and got[C.M6]["first_above"] is False
        ref = rep["reference_m6_minus_m2"][2027]
        assert ref["rank_ic_diff"] == pytest.approx(got[C.M6]["rank_ic_diff"] - got[C.M2]["rank_ic_diff"])

    def test_the_same_order_is_split(self):
        """基準線と同じ並びなら差は 0。負でも正でもないので「割れた年」。"""
        got = _by_model(_read({C.M6: 0, C.M2: 1, C.BASELINE: 0}))
        assert got[C.M6]["rank_ic_diff"] == 0 and got[C.M6]["verdict"] == C.SPLIT

    def test_nine_common_snapshots_are_not_judged(self):
        """基準線が 9 か月ぶんしか無ければ判定しない。モデル側が 12 本あっても同じ。"""
        base = {sd: 0 for sd in MONTHS[3:]}
        got = _by_model(_read({C.M6: -1, C.M2: 1, C.BASELINE: base}))
        assert got[C.M6]["n_snapshots"] == 9 and got[C.M6]["verdict"] == C.NOT_JUDGED
        assert got[C.M2]["verdict"] == C.NOT_JUDGED

    def test_a_month_written_on_another_day_is_not_a_pair(self):
        """モデルと基準線が別の日に写された月は、そろった写しとして数えない。"""
        rows = _rows({C.M6: -1, C.M2: 1}) + _rows({C.BASELINE: 0}, MONTHS[1:] + ["2027-01-02"])
        got = _by_model(C.run(rows, _prices(), READ_DAY, {}))
        assert got[C.M6]["n_snapshots"] == 11

    def test_companies_are_matched_per_model(self):
        """M-2 の社が少なくても、M-6 と基準線の比べ方は変わらない。"""
        full = _by_model(_read({C.M6: -1, C.M2: 1, C.BASELINE: 0}))
        rows = [r for r in _rows({C.M6: -1, C.M2: 1, C.BASELINE: 0}) if r[1] != C.M2 or int(r[2][1:]) % 2]
        got = _by_model(C.run(rows, _prices(), READ_DAY, {}))
        assert got[C.M6]["rank_ic_diff"] == full[C.M6]["rank_ic_diff"]
        assert got[C.M2]["n_snapshots"] == 12

    def test_an_open_year_shows_only_the_count(self, capsys):
        """12 月の写しの答えが出そろうまでは、差の数字を結果にも画面にも出さない。"""
        rep = _read({C.M6: -1, C.M2: 1, C.BASELINE: 0}, today="2028-11-20")
        assert rep["readings"] == [] and rep["reference_m6_minus_m2"] == {}
        assert rep["waiting"][0] == {"year": 2027, "model": C.M6, "n_matured": 11}
        C._print(rep)
        out = capsys.readouterr().out
        assert "まだ判定しない" in out and "新しく判定する年は無い" in out and "rank-IC" not in out

    def test_two_years_in_a_row_ask_for_an_issue(self, capsys):
        sds = [f"{y}{sd[4:]}" for y in (2027, 2028) for sd in MONTHS]
        rep = _read({C.M6: -1, C.M2: 1, C.BASELINE: 0}, today="2029-12-05", sds=sds)
        m6 = [r for r in rep["readings"] if r["model"] == C.M6]
        assert [(r["year"], r["below_streak"], r["act"]) for r in m6] == [(2027, 1, False), (2028, 2, True)]
        m2 = [r for r in rep["readings"] if r["model"] == C.M2]
        assert [r["first_above"] for r in m2] == [True, False]
        C._print(rep)
        out = capsys.readouterr().out
        assert "2 年続けて下回った" in out and out.count("経過措置の注記を外す") == 1

    def test_recorded_years_are_not_read_again(self):
        """表に記録した年は、数字が動いても付け直さない。連続は表の判定で数える。"""
        sds = [f"{y}{sd[4:]}" for y in (2027, 2028) for sd in MONTHS]
        quality = {C.M6: -1, C.M2: 1, C.BASELINE: 0}
        rep = _read(quality, today="2029-12-05", sds=sds, history={"M-6": {2027: C.ABOVE}, "M-2": {2027: C.BELOW}})
        assert {r["year"] for r in rep["readings"]} == {2028}
        assert _by_model(rep)[C.M6]["below_streak"] == 1

    def test_years_before_the_first_year_are_ignored(self, monkeypatch):
        """現職が入れ替わったら、前の現職だった頃の連続は引き継がない。"""
        monkeypatch.setattr(C, "INCUMBENTS", {C.M6: 2028})
        sds = [f"{y}{sd[4:]}" for y in (2027, 2028) for sd in MONTHS]
        rep = _read({C.M6: -1, C.M2: 1, C.BASELINE: 0}, today="2029-12-05", sds=sds, history={"M-6": {2027: C.BELOW}})
        assert [(r["year"], r["below_streak"]) for r in rep["readings"]] == [(2028, 1)]

    def test_empty_inputs_stop(self):
        with pytest.raises(C.InputMissing):
            C.run([], _prices(), READ_DAY, {})


class TestLedger:
    def _doc(self, *lines) -> str:
        text = prereg.read_document(C.PREREG)
        return text.replace("|---|---|---|---|---|---|---|---|", "|---|---|---|---|---|---|---|---|\n" + "\n".join(lines))

    def test_the_line_reads_back(self):
        rep = _read({C.M6: -1, C.M2: 1, C.BASELINE: 0})
        rows = C.ledger_rows(self._doc(*[r["ledger_line"] for r in rep["readings"]]))
        assert rows == {"M-6": {2027: C.BELOW}, "M-2": {2027: C.ABOVE}}

    def test_the_document_table_has_the_columns_and_is_empty_now(self):
        text = prereg.read_document(C.PREREG)
        assert "| " + " | ".join(C.LEDGER_COLUMNS) + " |" in prereg.appendix_section(text, C.LEDGER_HEADING)
        assert all(v in C.VERDICTS for by_year in C.ledger_rows(text).values() for v in by_year.values())

    def test_an_unknown_verdict_stops(self):
        with pytest.raises(ValueError, match="読めない"):
            C.ledger_rows(self._doc("| 2027 | M-6 | 12 | -0.1 | -0.1 | 下回った | 1 | 2028-12-05 |"))


# ── 入口 ────────────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    import collector_utils
    monkeypatch.setattr(prereg, "_head_sha", lambda: "a" * 40)
    monkeypatch.setattr(collector_utils, "force_utf8_stdout", lambda: None)


def _boom(*_a, **_k):
    raise AssertionError("DB に触った")


class TestMain:
    def test_sha_mismatch_exits_2_before_touching_the_db(self, monkeypatch):
        monkeypatch.setattr(database, "SessionLocal", _boom)
        with pytest.raises(SystemExit) as e:
            C.main(["--prereg", C.PREREG, "--prereg-sha", "f" * 64])
        assert e.value.code == prereg.EXIT_MISMATCH

    def test_other_document_exits_2(self, monkeypatch):
        monkeypatch.setattr(database, "SessionLocal", _boom)
        other = "docs/prereg/live-oos.md"
        sha = prereg.body_sha256(prereg.read_document(other))
        assert C.main(["--prereg", other, "--prereg-sha", sha]) == prereg.EXIT_MISMATCH

    def test_reads_the_table_and_writes_nothing(self, db, monkeypatch, tmp_path):
        for sd, source, ec, mu, gap, asof in _rows({C.M6: -1, C.M2: 1, C.BASELINE: 0}):
            db.add(PredictionSnapshot(snapshot_date=sd, source=source, edinet_code=ec, mu=mu, gap_ratio=gap,
                                      data_asof=asof, code_version="x", preprocess_version="v"))
        db.commit()
        before, doc = db.query(PredictionSnapshot).count(), prereg.read_document(C.PREREG)
        monkeypatch.setattr(database, "SessionLocal", lambda: contextlib.nullcontext(db))
        monkeypatch.setattr(ms, "load_weekly_prices_chunked", lambda _db, **_k: _prices())
        out = tmp_path / "incumbent.json"
        assert C.main(["--prereg", C.PREREG, "--prereg-sha", SHA, "--today", READ_DAY, "--out", str(out)]) == 0
        assert db.query(PredictionSnapshot).count() == before and not db.new and not db.dirty
        assert prereg.read_document(C.PREREG) == doc
        payload = json.loads(out.read_text(encoding="utf-8"))
        assert payload["prereg_sha256"] == SHA and len(payload["readings"]) == 2

    def test_empty_snapshots_exit_3(self, db, monkeypatch, tmp_path):
        monkeypatch.setattr(database, "SessionLocal", lambda: contextlib.nullcontext(db))
        monkeypatch.setattr(ms, "load_weekly_prices_chunked", lambda _db, **_k: _prices())
        assert C.main(["--prereg", C.PREREG, "--prereg-sha", SHA, "--out", str(tmp_path / "o.json")]) == C.EXIT_INPUT


class TestRegistration:
    def test_incumbents_are_the_production_models(self):
        """買いに使うモデルを入れ替えたら、点検の相手も替える（数え始めの年を書く）。"""
        import api  # noqa: F401  （routers.analysis と循環して import し合うので、先に api を読む）
        from routers.analysis import PRODUCTION_MODELS

        assert set(C.INCUMBENTS) == set(PRODUCTION_MODELS)

    def test_baseline_is_snapshotted(self):
        assert C.BASELINE in PS.SOURCES and C.BASELINE in PS.WATCHED_SOURCES

    def test_document_records_its_frozen_value(self):
        text = prereg.read_document(C.PREREG)
        assert prereg.recorded_sha(text) == SHA and prereg.issue_url(text).endswith(f"/issues/{C.ISSUE}")

    def test_job_passes_the_frozen_document(self):
        job = rd.JOBS["measure:incumbent-check"]
        argv = list(job.argv)
        assert argv[1:3] == ["-m", "scripts.incumbent_check"] and job.parallel_sensitive is True
        args = C.build_parser().parse_args(argv[3:])
        assert (args.prereg, args.prereg_sha, args.today) == (C.PREREG, SHA, None)
        assert job.measured_min * rd.JOB_HEADROOM <= rd.JOB_BUDGET_MIN
