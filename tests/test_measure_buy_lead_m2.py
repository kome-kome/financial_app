"""合算と M-2 単独を時間順に選んだ M-2 の運用再現で比べる計測（#1380・docs/prereg/buy-lead-m2.md）の純関数と配線。

重い計算（M-4・M-2 の実行・運用再現）は回さない。入力の前提・月への設定の当て方・照合・判定の境目・事前登録と
日中枠のジョブの照合を確かめる。
"""
import json

import pytest

import scripts.measure_buy_lead_m2 as X
import scripts.run_daytime as rd
from scripts import prereg

SHA = prereg.body_sha256(prereg.read_document(X.PREREG))
SOURCE_SHA = X.job_prereg_sha(rd.JOBS[X.SOURCE_JOB].argv)


def _source(**over) -> dict:
    src = {
        "prereg_path": X.SOURCE_PREREG,
        "prereg_sha256": SOURCE_SHA,
        "head_sha": X.SOURCE_HEAD,
        "computed_at": "2026-12-07T05:55:18.502407+00:00",
        "smoke": False,
        "seeds": {"truncated": False},
        "search": {"base_params": {"use_momentum": False, "subsample": 1.0}},
        "choices": {
            "2022-05": {"chosen": 9, "params": {"max_depth": 2}},
            "2023-02": {"chosen": 20, "params": {"max_depth": 4, "subsample": 0.5}},
        },
        "series": {"time_ordered": {"top_k_excess": {"2022-05": 0.1, "2023-02": 0.2}}},
    }
    src.update(over)
    return src


def _rows(c_dd, c_ex, b_dd, b_ex, missing=0) -> dict:
    def row(dd, ex):
        return {"summary": {"max_drawdown": dd, "annual_excess_index": ex, "n_index_missing": missing}}
    return {"C": row(c_dd, c_ex), "B": row(b_dd, b_ex)}


# ── 入力（12/7 の選択の記録）─────────────────────────────────────────────────────

class TestCheckSource:
    def test_valid_source_merges_base_params_into_each_choice(self):
        got = X.check_source(_source(), SOURCE_SHA)
        assert got["choices"] == {
            "2022-05": {"use_momentum": False, "subsample": 1.0, "max_depth": 2},
            # 選んだ設定の値が base_params より優先（12/7 の計測の `{**base_params, **combo}` と同じ）
            "2023-02": {"use_momentum": False, "subsample": 0.5, "max_depth": 4},
        }
        assert got["chosen"] == {"2022-05": 9, "2023-02": 20}
        assert got["series"] == {"2022-05": 0.1, "2023-02": 0.2}

    @pytest.mark.parametrize("over", [
        {"prereg_path": "docs/prereg/label-audit.md"},
        {"prereg_sha256": "f" * 64},
        {"head_sha": "0" * 40},
        {"computed_at": "2026-12-08T00:00:00+00:00"},
        {"smoke": True},
        {"seeds": {"truncated": True}},
        {"search": {}},
        {"choices": {}},
        {"choices": {"2022-05": {"chosen": 9}}},
        {"series": {}},
    ])
    def test_any_mismatch_is_refused(self, over):
        with pytest.raises(X.SourceMismatch):
            X.check_source(_source(**over), SOURCE_SHA)

    def test_missing_file_is_refused(self, tmp_path):
        with pytest.raises(X.SourceMismatch):
            X.load_source(tmp_path / "none.json", SOURCE_SHA)

    def test_load_source_reads_the_json(self, tmp_path):
        p = tmp_path / "s.json"
        p.write_text(json.dumps(_source()), encoding="utf-8")
        assert set(X.load_source(p, SOURCE_SHA)["choices"]) == {"2022-05", "2023-02"}

    def test_expected_sha_is_read_from_the_selection_optimism_job(self):
        """12/7 の計測の凍結値は日中枠のジョブの argv から読む＝その文書の凍結値と一致する。"""
        doc = prereg.read_document(X.SOURCE_PREREG)
        assert SOURCE_SHA == prereg.recorded_sha(doc) == prereg.body_sha256(doc)

    def test_job_without_sha_raises(self):
        with pytest.raises(ValueError):
            X.job_prereg_sha(("{python}", "-m", "x"))


# ── 時間順に選んだ M-2 のつなぎ方 ─────────────────────────────────────────────────

class TestAssignChoices:
    CHOICES = ["2022-05", "2022-08", "2023-02"]

    def test_unshifted_months_use_their_own_choice(self):
        got = X.assign_choices(["2022-05", "2022-08", "2022-11", "2023-02"], self.CHOICES)
        # 2022-11 は選択が無い期＝その前の最も新しい選択（2022-08）
        assert got == {"2022-05": "2022-05", "2022-08": "2022-08", "2022-11": "2022-08", "2023-02": "2023-02"}

    def test_shifted_months_use_the_latest_earlier_choice(self):
        got = X.assign_choices(["2022-06", "2022-09", "2023-03"], self.CHOICES)
        assert got == {"2022-06": "2022-05", "2022-09": "2022-08", "2023-03": "2023-02"}

    def test_months_before_the_first_choice_are_dropped(self):
        got = X.assign_choices(["2021-02", "2022-04", "2022-05"], self.CHOICES)
        assert got == {"2022-05": "2022-05"}

    def test_never_uses_a_later_choice(self):
        """後知恵を入れない: 当てる選択の時点は必ずその月以前。"""
        months = [f"{y}-{m:02d}" for y in (2021, 2022, 2023, 2024) for m in range(1, 13)]
        assert all(t <= m for m, t in X.assign_choices(months, self.CHOICES).items())


class TestSpliceByMonth:
    def test_takes_only_the_rows_of_months_assigned_to_each_choice(self):
        assign = {"2022-05": "2022-05", "2022-06": "2022-05", "2022-08": "2022-08"}
        preds_of_t = {
            "2022-05": {("2022-05", "E1"): 1.0, ("2022-06", "E1"): 2.0, ("2022-08", "E1"): 9.0},
            "2022-08": {("2022-05", "E1"): 9.0, ("2022-08", "E1"): 3.0},
        }
        assert X.splice_by_month(assign, preds_of_t) == {
            ("2022-05", "E1"): 1.0, ("2022-06", "E1"): 2.0, ("2022-08", "E1"): 3.0}

    def test_config_key_ignores_key_order(self):
        assert X.config_key({"a": 1, "b": 2}) == X.config_key({"b": 2, "a": 1})


# ── 照合と判定 ──────────────────────────────────────────────────────────────────

class TestReproductionCheck:
    OLD = {"2022-05": 0.1, "2023-02": 0.2}

    def test_within_tolerance_passes(self):
        r = X.reproduction_check({"2022-05": 0.1 + X.REPRO_TOL / 2, "2023-02": 0.2}, self.OLD)
        assert r["passed"] and r["missing"] == []

    def test_beyond_tolerance_fails(self):
        assert not X.reproduction_check({"2022-05": 0.1 + X.REPRO_TOL + 1e-6, "2023-02": 0.2}, self.OLD)["passed"]

    def test_a_missing_period_fails(self):
        r = X.reproduction_check({"2022-05": 0.1}, self.OLD)
        assert not r["passed"] and r["missing"] == ["2023-02"]

    def test_an_extra_period_fails(self):
        assert not X.reproduction_check({**self.OLD, "2025-11": 0.0}, self.OLD)["passed"]

    def test_none_value_fails(self):
        assert not X.reproduction_check({"2022-05": None, "2023-02": 0.2}, self.OLD)["passed"]


class TestDecide:
    def test_b_when_drawdown_not_larger_everywhere_and_excess_not_lower_on_mean(self):
        paths = {0: _rows(0.10, 0.20, 0.08, 0.25), 1: _rows(0.12, 0.18, 0.12, 0.16), 2: _rows(0.15, 0.10, 0.14, 0.12)}
        d = X.decide(paths)
        assert d["judged"] and d["decision"] == "B"
        assert d["dd_not_larger_on_every_path"] and d["excess_not_lower_on_mean"]

    def test_equal_values_count_as_b(self):
        """事前登録 §4 は「以下」「0 以上」＝等しければ満たす。"""
        paths = {s: _rows(0.1, 0.2, 0.1, 0.2) for s in X.SHIFTS}
        assert X.decide(paths)["decision"] == "B"

    def test_c_when_one_path_has_a_larger_drawdown(self):
        """補正前の参考値の形（経路 +0 で B の下落が大きく、超過は 3 経路とも上）は C。"""
        paths = {0: _rows(0.0675, 0.2647, 0.1048, 0.2801), 1: _rows(0.1328, 0.2388, 0.1218, 0.2935),
                 2: _rows(0.1651, 0.1429, 0.1535, 0.1879)}
        d = X.decide(paths)
        assert d["judged"] and d["decision"] == "C" and not d["dd_not_larger_on_every_path"]

    def test_c_when_mean_excess_is_lower(self):
        paths = {0: _rows(0.2, 0.30, 0.1, 0.20), 1: _rows(0.2, 0.30, 0.1, 0.35), 2: _rows(0.2, 0.30, 0.1, 0.30)}
        d = X.decide(paths)
        assert d["decision"] == "C" and d["dd_not_larger_on_every_path"] and not d["excess_not_lower_on_mean"]

    def test_not_judged_without_three_paths(self):
        d = X.decide({0: _rows(0.1, 0.2, 0.1, 0.3), 1: _rows(0.1, 0.2, 0.1, 0.3)})
        assert not d["judged"] and d["decision"] is None

    def test_not_judged_when_a_path_did_not_run(self):
        assert not X.decide({0: _rows(0.1, 0.2, 0.1, 0.3), 1: None, 2: _rows(0.1, 0.2, 0.1, 0.3)})["judged"]

    def test_not_judged_when_index_is_missing(self):
        paths = {s: _rows(0.1, 0.2, 0.1, 0.3, missing=(1 if s == 2 else 0)) for s in X.SHIFTS}
        assert not X.decide(paths)["judged"]

    def test_not_judged_when_a_value_is_none(self):
        paths = {s: _rows(0.1, 0.2, 0.1, 0.3) for s in X.SHIFTS}
        paths[1]["B"]["summary"]["max_drawdown"] = None
        assert not X.decide(paths)["judged"]


class TestRelabel:
    def test_b_rows_are_named_time_ordered(self):
        rows = {"B": {"label": "M-2*", "summary": {}}, "C": {"label": "合算", "summary": {}}}
        got = X.relabel(rows)
        assert got["B"]["label"] == "M-2(時間順)" and got["C"]["label"] == "合算"
        assert X.relabel(None) is None


# ── 事前登録と日中キュー ────────────────────────────────────────────────────────

class TestPrereg:
    @pytest.fixture(autouse=True)
    def _quiet(self, monkeypatch):
        import collector_utils
        monkeypatch.setattr(prereg, "_head_sha", lambda: "a" * 40)
        monkeypatch.setattr(collector_utils, "force_utf8_stdout", lambda: None)

    def test_document_records_its_frozen_value(self):
        assert prereg.recorded_sha(prereg.read_document(X.PREREG)) == SHA

    def test_issue_is_1380(self):
        assert prereg.issue_url(prereg.read_document(X.PREREG)).endswith("/issues/1380")

    def test_sha_mismatch_exits_2_before_loading(self):
        with pytest.raises(SystemExit) as e:
            X.main(["--prereg", X.PREREG, "--prereg-sha", "f" * 64])
        assert e.value.code == prereg.EXIT_MISMATCH

    def test_other_document_exits_2(self):
        other = "docs/prereg/label-audit.md"
        sha = prereg.body_sha256(prereg.read_document(other))
        assert X.main(["--prereg", other, "--prereg-sha", sha]) == prereg.EXIT_MISMATCH

    def test_source_mismatch_exits_2_before_loading_the_panel(self, tmp_path, monkeypatch):
        import scripts.ensemble_base_bakeoff as eb

        def boom(_args):
            raise AssertionError("12/7 の記録が食い違うのにパネルを読んだ")
        monkeypatch.setattr(eb, "_load_panel", boom)
        p = tmp_path / "s.json"
        p.write_text(json.dumps(_source(head_sha="0" * 40)), encoding="utf-8")
        assert X.main(["--prereg", X.PREREG, "--prereg-sha", SHA, "--source", str(p)]) == prereg.EXIT_MISMATCH


class TestDaytimeJob:
    def test_job_passes_the_frozen_document(self):
        job = rd.JOBS["measure:buy-lead-m2"]
        argv = list(job.argv)
        assert job.name == "buy_lead_m2" and job.parallel_sensitive is True
        assert argv[argv.index("--prereg") + 1] == X.PREREG
        assert argv[argv.index("--prereg-sha") + 1] == SHA
        assert "--smoke" not in argv and "--source" not in argv
        assert job.measured_min <= rd.JOB_BUDGET_MIN

    def test_job_argv_is_accepted_by_the_script(self):
        argv = rd.JOBS["measure:buy-lead-m2"].argv
        assert argv[1:3] == ("-m", "scripts.measure_buy_lead_m2")
        args = X.build_parser().parse_args(list(argv[3:]))
        assert args.allow_full_pull and args.refresh_cache and not args.smoke
        assert args.source == str(X._SOURCE)
