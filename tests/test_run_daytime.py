"""平日日中バッチ `scripts/run_daytime.py` の不変条件（Issue #618）。

**重い計算の裏で作業をしない**ために、人が PC を触らない平日日中を専用の枠にした。
並走すると所要が延びて窓と予算を外れ、所要で採否を決める計測が汚れる。並走で答えが変わらないと
測れたのは WSL・合成 250 銘柄の `macro_beta` だけ（#1388）。当初の根拠「2026-09-07 に並走で発散が
0 → 344 回」は Windows・本番規模の 1 組の比較で、今の経路では再現していない。

守るのは12点:

1. **キューは先頭を取り除いてから返す**（失敗しても戻さない＝同じ計算を繰り返さない）
2. **窓に入らない仕事は積ませない**（走ってから打ち切られると何も残らない）
3. **予算が窓に収まり、窓は installer の既定と一致する**
4. **監視表に載っている**（走らなかったことに気づけるのはここだけ）
5. **重い計算の引数が既存バッチと同一**（片方だけ動かすと同じ名前の別物を測る）
6. **並走で結果が変わる仕事に印が付いている**（`-Now` の手動キックはここで分岐する）
7. **手動キックはタスク経由で走る**（直に走らせると端末を閉じた瞬間に死ぬ・#515 と同型）
8. **仕事は手で作ったキャッシュに依存しない**（待っている間に退避されると即死する・#674）
9. **日付で決まる仕事は暦が積む**（積むのが人だと、積み忘れが失敗として現れない・#681）
10. **月次系のバッチと時間が重なる日は、並走に敏感な仕事を取り出さない**（#681）
11. **祝日・年末年始も取り出さない。`-Now -Force` だけが今日の祝日の見送りを外す**（#684）
12. **1回の実走で窓に収まるだけ取り出し、未完了の仕事をキューから失わない**（#707・ADR-0060）
"""
import json
import os
import re
import sys
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import batch_freshness  # noqa: E402
from scripts import batch_common as bc  # noqa: E402
from scripts import run_daytime as rd  # noqa: E402
from scripts import run_monthly as rm  # noqa: E402
from scripts import run_monthly_beta as rmb  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

# 暦と月次の重なりは「今日」で結果が変わる。**テストの結果を実行日に依存させない**ため、
# 既定では暦を空にし、月次と重ならず暦の期限も来ない日へ固定する。暦のテストは本物を戻す。
REAL_SCHEDULE = rd.SCHEDULE
QUIET_DAY = date(2026, 9, 10)      # 木曜・10日（月次系は 1日と2日、暦は 16日）

# 探索の周回（#1114）は周回の状態が無いと「初回」としてキューの後ろに付く。既存のテストのステップ列を
# 変えないよう既定では止め、周回のテスト（`TestTuningCycleStep`）は本物を戻す。
REAL_CYCLE_PLANNED = rd.cycle_planned


@pytest.fixture(autouse=True)
def _quiet_calendar(monkeypatch):
    monkeypatch.setattr(rd, "_today", lambda: QUIET_DAY)
    monkeypatch.setattr(rd, "SCHEDULE", ())
    monkeypatch.setattr(rd, "cycle_planned", lambda *a, **k: (False, None))


@pytest.fixture(autouse=True)
def _no_process_table(monkeypatch):
    """in-flight の印の生死を、既定では「見分けられない」に固定する。

    `write_inflight` が書く pid は pytest 自身＝生きている。本物のプロセス一覧を引くと答えが
    OS で変わる（Windows は python.exe、Linux の CI は comm が pytest のことがある）ので、
    見分けを縛るテスト（`TestQueueViewTellsRunningFromVanished`）だけが上書きする。
    """
    import sysmem

    monkeypatch.setattr(sysmem, "process_alive", lambda pid, name_hint="python": None)


# Windows で回す、M-2 / M-6 の候補を回す仕事（`deps_smoke` が `--profile gbdt` で付く・#1371）。
NATIVE_M2_KEY = "gate:macro"


class _FakeDB:
    """`get_setting` / `upsert_setting` だけを持つ最小の器（実 DB を触らない）。"""

    def __init__(self, initial=None):
        self.store = dict(initial or {})

    def close(self):
        """`_session()` 経由（db 引数なし）の呼び出しが閉じにくるので受ける。"""


@pytest.fixture
def fake_db(monkeypatch):
    db = _FakeDB()

    def _get(session, key):
        return session.store.get(key)

    def _upsert(session, key, value):
        session.store[key] = value

    import database

    monkeypatch.setattr(database, "get_setting", _get)
    monkeypatch.setattr(database, "upsert_setting", _upsert)
    return db


class TestQueue:
    def test_enqueue_then_read_round_trips(self, fake_db):
        rd.enqueue(["beta", "tune:macro_gbdt"], db=fake_db)
        assert rd.read_queue(db=fake_db) == ["beta", "tune:macro_gbdt"]

    def test_pop_removes_the_head_before_returning(self, fake_db):
        """**取り出したら戻さない。**

        失敗した仕事を戻すと毎日同じ計算を繰り返し、先へ進まなくなる——このバッチを
        作った動機がまさにそれ。再試行は積み直しで行う。
        """
        rd.enqueue(["beta", "tune:macro_dlm"], db=fake_db)
        assert rd.pop_queue(db=fake_db) == "beta"
        assert rd.read_queue(db=fake_db) == ["tune:macro_dlm"], "先頭が残っている"

    def test_pop_on_empty_queue_is_none_not_an_error(self, fake_db):
        assert rd.pop_queue(db=fake_db) is None

    def test_unknown_job_is_rejected_at_enqueue(self, fake_db):
        """走ってから「そんな仕事は無い」と気づく形にしない。"""
        with pytest.raises(SystemExit):
            rd.enqueue(["tune:macro_risk_return"], db=fake_db)
        assert rd.read_queue(db=fake_db) == [], "弾いたのに積まれている"

    def test_job_that_cannot_fit_the_window_is_rejected(self, fake_db, monkeypatch):
        """窓に入らない仕事は積ませない（打ち切られると何も残らない）。"""
        big = rd.Job(name="huge", argv=("{python}", "-c", "pass"), why="test",
                     measured_min=rd.JOB_BUDGET_MIN + 1, parallel_sensitive=True)
        monkeypatch.setitem(rd.JOBS, "huge", big)
        with pytest.raises(SystemExit):
            rd.enqueue(["huge"], db=fake_db)

    def test_corrupt_queue_value_reads_as_empty(self, fake_db):
        """壊れた値で**バッチが起動不能にならない**こと（例外にしない）。"""
        fake_db.store[rd.KEY_QUEUE] = "{ not json"
        assert rd.read_queue(db=fake_db) == []
        fake_db.store[rd.KEY_QUEUE] = json.dumps({"a": 1})
        assert rd.read_queue(db=fake_db) == []

    def test_m1_search_is_not_offerable(self):
        """M-1 探索は日中枠に置かない＝約1分で月次本体が回す（#1514）。置くと書き手が2つになる。"""
        assert "tune:macro_risk_return" not in rd.JOBS
        assert "m1" not in rd.JOBS


class TestSteps:
    def test_empty_queue_produces_no_steps(self):
        assert rd.steps_for("py", None) == ()

    def test_beta_gets_the_dependency_smoke_first(self):
        """macro_beta は WSL で回す（#1323）＝確認も WSL 側の `deps_smoke_wsl`。"""
        names = [s.name for s in rd.steps_for("py", "beta")]
        assert names == [rd.DEPS_SMOKE_WSL, "macro_beta"]

    def test_each_side_checks_what_its_jobs_import(self):
        """Windows は M-2 の部品（`gbdt`）、WSL は jax まで（inference）。base に絞らない（#789・#1371）。"""
        smoke = rd.steps_for("py", NATIVE_M2_KEY)[0]
        assert smoke.name == "deps_smoke"
        assert smoke.argv[smoke.argv.index("--profile") + 1] == rd.NATIVE_SMOKE_PROFILE == "gbdt"
        wsl_smoke = rd.steps_for("py", "beta")[0]
        assert wsl_smoke.name == rd.DEPS_SMOKE_WSL
        assert "base" not in wsl_smoke.argv and "--profile" not in wsl_smoke.argv   # 既定＝inference

    def test_the_m2_search_gets_the_smoke_first(self):
        """M-2 の探索は xgboost を読む。SAC が xgboost.dll を止めた日は、学習の前に名指しで落ちる（#1371）。"""
        names = [s.name for s in rd.steps_for("py", "tune:macro_gbdt")]
        assert names == ["deps_smoke", rd.JOBS["tune:macro_gbdt"].name]

    def test_a_queued_job_that_lost_its_definition_fails_loudly(self):
        """定義が消えた仕事は**黙って何もしない**のではなく失敗にする。"""
        steps = rd.steps_for("py", "gone")
        assert len(steps) == 1 and steps[0].name == "unknown:gone"

    def test_python_placeholder_is_substituted(self):
        for step in rd.steps_for("/tmp/py.exe", "tune:macro_gbdt"):
            assert step.argv[0] == "/tmp/py.exe"
            assert "{python}" not in step.argv


class TestWslJobs:
    """WSL2 で回す仕事（`Job.runner`・#1316・ADR-0080）。

    Windows では jaxlib が Smart App Control に止められ続けた（2026-11-23〜）ので、M-7 を回すジョブは WSL2 の
    venv で起動する。依存の確認も Linux 側で行う（Windows の `deps_smoke` では Linux の venv を確かめられない）。
    """

    M7 = ("measure:m7-transformer", "model:macro_transformer", "measure:model-scoreboard")
    # macro_beta（ユーザー判断 2026-11-30・#1323）。Windows との数値の差は `bench:wsl-parity` で測り、WSL2 を続けると
    # 決めた（ユーザー判断 2026-12-08・ADR-0080 の追記）。
    # 回し直しと混ざりの計測（#1389・#1355）も同じ合成パネルの格子＝同じ依存。
    BETA = ("beta", "bench:rhat-scale", "bench:wsl-parity",
            "bench:determinism", "bench:mix-chains4", "bench:mix-draws1600")

    @pytest.mark.parametrize("key", M7 + BETA)
    def test_jax_jobs_run_in_wsl(self, key):
        assert rd.JOBS[key].runner == bc.RUNNER_WSL

    def test_the_wsl_jobs_are_exactly_the_jax_jobs_and_the_check(self):
        """jax（numpyro）を使う仕事は全部 WSL。Windows に 1 本残ると、その日だけ SAC の遮断で落ちる（#1323）。

        Windows の確認は jax を見ない（`gbdt`・#1371）ので、WSL の仕事が増えた・減ったらここで気づく。
        """
        wsl = {k for k, j in rd.JOBS.items() if j.runner == bc.RUNNER_WSL}
        assert wsl == set(self.M7 + self.BETA) | {"check:wsl"}

    def test_daytime_and_monthly_beta_run_in_the_same_place(self):
        """日中枠の `beta` と月次の macro_beta が別の環境だと、同じ名前の別物を比べることになる。"""
        here = next(s for s in rd.steps_for("py", "beta") if s.name == "macro_beta")
        there = next(s for s in rmb.steps_for("py") if s.name == "macro_beta")
        assert here.runner == there.runner == bc.RUNNER_WSL

    def test_every_wsl_job_starts_with_the_python_placeholder_only_once(self):
        """`steps_for_many` は先頭の `{python}` だけを Linux 側の python へ差し替える（`Job.runner` の約束）。"""
        for key, job in rd.JOBS.items():
            if job.runner == bc.RUNNER_WSL:
                assert job.argv[0] == "{python}" and "{python}" not in job.argv[1:], key

    def test_runner_values_are_known(self):
        assert {j.runner for j in rd.JOBS.values()} <= {bc.RUNNER_NATIVE, bc.RUNNER_WSL}

    @pytest.mark.parametrize("key", M7 + BETA)
    def test_wsl_job_gets_the_wsl_smoke_then_runs_through_wsl(self, key):
        job = rd.JOBS[key]
        smoke, step = rd.steps_for("py.exe", key)
        assert (smoke.name, step.name) == (rd.DEPS_SMOKE_WSL, job.name)
        assert smoke.runner == step.runner == bc.RUNNER_WSL
        assert step.argv == bc.wsl_argv(job.argv[1:])
        assert "py.exe" not in step.argv and "{python}" not in step.argv

    def test_the_wsl_smoke_checks_the_inference_stack_in_linux(self):
        smoke = rd.steps_for("py.exe", "measure:m7-transformer")[0]
        assert smoke.argv == bc.wsl_argv(("-m", "scripts.check_heavy_imports", "--pins", rd.WSL_PINS))
        assert "base" not in smoke.argv
        assert smoke.budget_min == rd.DEPS_SMOKE_MIN

    def test_wsl_checks_compare_versions_with_the_pins(self):
        """WSL の venv は Windows とは別に入れてある。版を上げても import は通るので、照合しないとずれが現れない（#1324）。"""
        assert rd.WSL_PINS == "requirements-inference.txt"
        assert (ROOT / rd.WSL_PINS).is_file()
        smoke = rd.steps_for("py.exe", "measure:m7-transformer")[0]
        check = rd.steps_for("py.exe", "check:wsl")[0]
        for step in (smoke, check):
            assert step.argv[step.argv.index("--pins") + 1] == rd.WSL_PINS

    def test_the_windows_smoke_does_not_compare_versions(self):
        """Windows の venv の運用は変えない（#1324 の範囲外）。"""
        smoke = rd.steps_for("py.exe", NATIVE_M2_KEY)[0]
        assert smoke.name == "deps_smoke" and "--pins" not in smoke.argv

    def test_a_mixed_day_splits_the_smoke_budget_and_fits_the_window(self):
        """Windows の仕事と WSL の仕事が並ぶ日は確認が 2 本。窓から引いた枠（`DEPS_SMOKE_MIN`）は増やさない。"""
        keys = ["gate:macro", "measure:m7-transformer", "gate:ttm"]
        steps, owner = rd.steps_for_many("py", keys)
        smokes = {s.name: s for s in steps if s.name in ("deps_smoke", rd.DEPS_SMOKE_WSL)}
        assert set(smokes) == {"deps_smoke", rd.DEPS_SMOKE_WSL}
        assert sum(s.budget_min for s in smokes.values()) == pytest.approx(rd.DEPS_SMOKE_MIN)
        assert smokes["deps_smoke"].runner == bc.RUNNER_NATIVE
        assert bc.window_problem(steps, rd.WINDOW_MIN) is None
        # 仕事のステップは従来どおり owner に載る（確認のステップは載らない）
        assert set(owner.values()) == set(keys)

    def test_native_jobs_are_unchanged(self):
        steps = rd.steps_for("py.exe", NATIVE_M2_KEY)
        assert [s.name for s in steps] == ["deps_smoke", rd.JOBS[NATIVE_M2_KEY].name]
        assert all(s.runner == bc.RUNNER_NATIVE and s.argv[0] == "py.exe" for s in steps)

    def test_the_session_zero_check_runs_alone_in_wsl(self):
        """`check:wsl` は日中枠のタスク（セッション0）から WSL が動くかを見るだけ＝`-Now` を -Force なしで叩ける。"""
        job = rd.JOBS["check:wsl"]
        assert job.runner == bc.RUNNER_WSL and job.parallel_sensitive is False
        steps = rd.steps_for("py.exe", "check:wsl")
        assert [s.name for s in steps] == ["check_wsl"], "中身が確認そのものなので deps_smoke_wsl を重ねない"
        assert steps[0].argv == bc.wsl_argv(("-m", "scripts.check_heavy_imports", "--pins", rd.WSL_PINS))

    def test_the_wsl_smoke_is_a_known_step_name(self):
        """`--steps` で名指しできる＝手で再実行できる。"""
        ns = rd.build_parser().parse_args(["--steps", rd.DEPS_SMOKE_WSL, "--dry-run"])
        assert rd.DEPS_SMOKE_WSL in str(ns.steps)


class TestDepsSmokeIsOnByDefault:
    """依存の確認は**既定で付き、外すなら理由を書く**（#1371）。

    2026-12-05 に SAC が numba を止め、M-2 の仕事が `deps_smoke` を通った後に落ちた——Windows の仕事には確認が
    1 つも付いておらず、付いていても M-2 の部品を見ていなかった。旗を仕事ごとに立てる形だと、新しい M-2 の仕事で
    立て忘れても失敗として現れない。
    """

    # M-2 / M-4 を回す Windows の仕事の代表（除外に入っていたら、その仕事は確認を失っている）。
    M2_USERS = ("tune:macro_gbdt", "gate:macro", "gate:risk-axis-m2", "measure:buy-lead-m2",
                "measure:selection-optimism", "measure:oof-replay-portfolio", "oof:split-post-period",
                "measure:stale-macro-impact-m2", "measure:simple-baseline", "measure:sell-rule")

    def test_exemptions_are_known_jobs_with_reasons(self):
        for key, why in rd.DEPS_SMOKE_EXEMPT.items():
            assert key in rd.JOBS, f"JOBS に無い仕事の除外は外す: {key}"
            assert why.startswith("exempt:") and why[len("exempt:"):].strip(), key

    @pytest.mark.parametrize("key", M2_USERS)
    def test_m2_jobs_are_not_exempt(self, key):
        assert key in rd.JOBS and key not in rd.DEPS_SMOKE_EXEMPT
        names = [s.name for s in rd.steps_for("py", key)]
        assert names == ["deps_smoke", rd.JOBS[key].name]

    def test_only_the_check_itself_is_exempt_on_the_wsl_side(self):
        """jax の仕事は全部 WSL で確かめる。除外できるのは確認そのもの（`check:wsl`）だけ。"""
        wsl_exempt = {k for k in rd.DEPS_SMOKE_EXEMPT if rd.JOBS[k].runner == bc.RUNNER_WSL}
        assert wsl_exempt == {"check:wsl"}

    @pytest.mark.parametrize("key", sorted(rd.DEPS_SMOKE_EXEMPT))
    def test_an_exempt_job_runs_alone(self, key):
        assert [s.name for s in rd.steps_for("py", key)] == [rd.JOBS[key].name]

    def test_a_cycle_day_gets_the_windows_smoke_even_without_jobs(self):
        """探索の周回は M-2。キューが空でも、除外の仕事だけでも、Windows の確認を先頭に置く。"""
        steps, owner = rd.steps_for_many("py", [], cycle=True)
        assert [s.name for s in steps] == ["deps_smoke"] and owner == {}
        assert steps[0].budget_min == rd.DEPS_SMOKE_MIN and steps[0].runner == bc.RUNNER_NATIVE
        steps, _ = rd.steps_for_many("py", ["interim"], cycle=True)
        assert [s.name for s in steps] == ["deps_smoke", rd.JOBS["interim"].name]

    def test_a_cycle_day_with_a_wsl_job_splits_the_smoke_budget(self):
        steps, _ = rd.steps_for_many("py", ["beta"], cycle=True)
        smokes = [s for s in steps if s.name in ("deps_smoke", rd.DEPS_SMOKE_WSL)]
        assert [s.name for s in smokes] == ["deps_smoke", rd.DEPS_SMOKE_WSL]
        assert sum(s.budget_min for s in smokes) == pytest.approx(rd.DEPS_SMOKE_MIN)

    def test_no_cycle_and_no_jobs_is_still_nothing(self):
        assert rd.steps_for_many("py", []) == ((), {})

    def test_the_windows_profile_exists_and_reads_xgboost(self):
        from scripts import check_heavy_imports as chi

        names = {name for name, _ in chi.PROFILES[rd.NATIVE_SMOKE_PROFILE]}
        assert "xgboost" in names
        assert not names & {"pymc", "pytensor", "arviz", "jax", "numpyro"}, "Windows では jax を見ない（ADR-0080）"


class TestArgumentsMatchTheExistingBatches:
    """**同じ名前の別物を測らない。** 片方の引数だけ動かすと比較が成立しなくなる。"""

    def _argv_of(self, steps, name):
        return next(s.argv for s in steps if s.name == name)

    def test_beta_argv_matches_run_monthly_beta(self):
        here = self._argv_of(rd.steps_for("py", "beta"), "macro_beta")
        there = self._argv_of(rmb.steps_for("py"), "macro_beta")
        assert here == there

    def test_beta_does_not_pass_force(self):
        """`--force` はゲートを迂回する。日中枠は通常判定でなければ検証にならない。"""
        assert "--force" not in self._argv_of(rd.steps_for("py", "beta"), "macro_beta")

    @pytest.mark.parametrize("key", ["tune:macro_dlm"])
    def test_tune_argv_matches_run_monthly(self, key):
        here = self._argv_of(rd.steps_for("py", key), key)
        there = self._argv_of(rm.steps_for("py"), key)
        assert here == there

    def test_m7_argv_matches_run_monthly(self):
        """M-7 の作り直し（#1342）。月次の予算は日中枠の実測から決めるので、同じ計算でなければ比べられない。

        `run_daytime` が `run_monthly` を import する向きなので、月次側は名前と引数を写して持つ＝ここで照合する。
        """
        job = rd.JOBS["model:macro_transformer"]
        here = self._argv_of(rd.steps_for("py", "model:macro_transformer"), job.name)
        there = self._argv_of(rm.steps_for("py"), rm.M7_STEP)
        assert here == there
        assert job.runner == bc.RUNNER_WSL
        assert rm.DEPS_SMOKE_WSL == rd.DEPS_SMOKE_WSL     # 依存確認のステップ名も両方のバッチでそろえる

    def test_gbdt_is_no_longer_in_the_monthly_batch(self):
        """M-2 の固定の候補集合の唯一の源は `JOBS["tune:macro_gbdt"]`（#1118）。月次に戻すと 2 経路が書き合う。"""
        assert "tune:macro_gbdt" not in [s.name for s in rm.steps_for("py")]

    def test_gbdt_keeps_the_fixed_candidate_set(self):
        """月次から移した M-2 の探索条件をここで縛る（#1118 まで `tests/test_run_monthly.py` が持っていた）。

        grid で張れないのは M-2 だけ（GHA で n_iter=200 相当が4〜8時間）。150 件は移設時の値で、動かすと
        探索の周回の候補集合と `plugin_tuned_params` の比較の前提が変わる。確かめ直す段（#984）も落とさない。
        """
        argv = rd.JOBS["tune:macro_gbdt"].argv
        pairs = dict(zip(argv, argv[1:]))
        assert pairs["--strategy"] == "random"
        assert pairs["--n-iter"] == "150"
        assert pairs["--confirm-top"] == "5" and pairs["--confirm-seeds"] == "5"
        assert "--persist" in argv and "--persist-scores" in argv


class TestRhatScaleSamplesLikeProduction:
    """合成パネルの格子（#664・#1323）は**本番の `beta` と同じサンプリング設定**で回す。

    測りたいのは本番の収束ゲートの余裕が規模で縮むか。tune・draws・軌道長・target_accept の
    どれかが違えば `r_hat` の分布そのものが変わり、本番のゲートの話ではなくなる——しかも
    例外は出ず、もっともらしい p99 が並ぶ。旗の名前はドライバ側で違うので値で突き合わせる。

    **業種の層の置き方だけは揃えない**（#1501・ADR-0002 決定16）: 格子は過去の記録と比べる仕事なので、本番が
    centered へ移った後も前の置き方のまま。
    """

    GRIDS = ("bench:rhat-scale", "bench:wsl-parity")

    # (beta の旗, 格子の旗)
    PAIRS = (("--draws", "--draws"), ("--tune", "--tune"), ("--chains", "--chains"),
             ("--target-accept", "--target-accepts"), ("--max-tree-depth", "--depths"),
             ("--nuts-sampler", "--nuts-sampler"), ("--init", "--init"))

    def _value(self, argv, flag):
        return argv[argv.index(flag) + 1]

    @pytest.mark.parametrize("key", GRIDS)
    @pytest.mark.parametrize("beta_flag,grid_flag", PAIRS)
    def test_sampling_config_matches_beta(self, beta_flag, grid_flag, key):
        beta = rd.JOBS["beta"].argv
        grid = rd.JOBS[key].argv
        assert self._value(grid, grid_flag) == self._value(beta, beta_flag)

    @pytest.mark.parametrize("key", GRIDS)
    def test_grid_takes_single_values_where_beta_does(self, key):
        """格子の旗は複数値を取れる。本番と揃えるなら1値だけ（2値目があれば別の条件を足している）。"""
        grid = list(rd.JOBS[key].argv)
        for _, flag in self.PAIRS:
            nxt = grid[grid.index(flag) + 2]
            assert nxt.startswith("--"), f"{flag} に2つ目の値がある: {nxt}"

    @pytest.mark.parametrize("key", GRIDS)
    def test_measures_only_the_sampler_seed(self, key):
        """反復は chain の乱数だけを振る（パネル固定）＝本番の run 間差と同じ種類の揺れ。"""
        argv = rd.JOBS[key].argv
        assert "--panel-seed" in argv
        assert "--resume" in argv          # 積み直しで続きから回る前提
        assert argv[argv.index("--mode") + 1] == "synth"

    def test_scale_job_gets_the_dependency_smoke_first(self):
        names = [s.name for s in rd.steps_for("py", "bench:rhat-scale")]
        assert names == [rd.DEPS_SMOKE_WSL, "bench_rhat_scale"]      # WSL で回す（#1323）

    @staticmethod
    def _cells_and_out(key):
        """格子の argv を (セルの集合, 出力先, それ以外の旗) へ割る。"""
        argv = list(rd.JOBS[key].argv)

        def take(flag):
            at = argv.index(flag)
            end = next((i for i in range(at + 1, len(argv)) if argv[i].startswith("--")), len(argv))
            values = tuple(argv[at + 1:end])
            del argv[at:end]
            return values

        n_stock, seed, out = take("--n-stock"), take("--seed"), take("--out")
        return {(n, s) for n in n_stock for s in seed}, out, argv

    def test_parity_cells_all_have_a_windows_record(self):
        """#1323: 比べる相手（Windows で回した `bench:rhat-scale` の記録）がある条件だけを回す。"""
        here, _, flags = self._cells_and_out("bench:wsl-parity")
        there, _, base = self._cells_and_out("bench:rhat-scale")
        assert here < there
        assert flags == base
        # 1000・2000 銘柄は Windows でも不合格（#664）＝環境の差を読めない。
        assert {n for n, _ in here} == {"250", "500"}

    def test_parity_writes_to_its_own_file(self):
        """`--resume` の照合に OS は入らない。同じ出力先だと「済み」と見なして 1 セルも回らず、成功で終わる。"""
        _, here, _ = self._cells_and_out("bench:wsl-parity")
        _, there, _ = self._cells_and_out("bench:rhat-scale")
        assert len(here) == len(there) == 1 and here != there

    # ── 回し直し（#1389）と混ざりの計測（#1355）────────────────────────────────
    # (仕事, 比べる元から差し替えてよい旗と値)。ここに無い旗が 1 つでも違えば、比べる元と別物を測ることになる。
    VARIANTS = (("bench:determinism", {}),
                ("bench:mix-chains4", {"--chains": ("4",)}),
                ("bench:mix-draws1600", {"--draws": ("1600",)}))

    @staticmethod
    def _flag_map(flags):
        """argv を {旗: 値の tuple} へ。最初の旗より前（`{python} -m scripts.grid_macro_beta`）は `None` に入れる。"""
        out, key = {None: ()}, None
        for token in flags:
            if token.startswith("--"):
                key = token
                out[key] = ()
            else:
                out[key] = out[key] + (token,)
        return out

    @pytest.mark.parametrize("key,changed", VARIANTS)
    def test_variant_changes_only_its_own_flag(self, key, changed):
        """比べる元（`bench:wsl-parity`）と違うのは、差し替えると決めた旗だけ（#1355 は 1 案 1 旗）。"""
        _, _, flags = self._cells_and_out(key)
        _, _, base = self._cells_and_out("bench:wsl-parity")
        here, there = self._flag_map(flags), self._flag_map(base)
        assert set(here) == set(there)
        diff = {f: here[f] for f in here if here[f] != there[f]}
        assert diff == changed

    def test_determinism_reruns_the_two_cells_around_the_pc_use(self):
        """#1389: PC の操作と重なった 250 銘柄・seed 0 と、重ならなかった seed 1 だけを回す。"""
        here, _, _ = self._cells_and_out("bench:determinism")
        parity, _, _ = self._cells_and_out("bench:wsl-parity")
        assert here == {("250", "0"), ("250", "1")}
        assert here < parity

    @pytest.mark.parametrize("key", ("bench:mix-chains4", "bench:mix-draws1600"))
    def test_mixing_arms_cover_every_baseline_cell(self, key):
        """#1355 の判定は比べる元の 6 セル全部と並べる（中央値と最大値）。セルが欠けると規則を当てられない。"""
        here, _, _ = self._cells_and_out(key)
        parity, _, _ = self._cells_and_out("bench:wsl-parity")
        assert here == parity

    def test_every_grid_job_writes_to_its_own_file(self):
        """照合キーが同じ仕事どうしで出力先を共有すると、後の仕事が 1 セルも回らず成功で終わる。"""
        keys = self.GRIDS + tuple(k for k, _ in self.VARIANTS)
        outs = [self._cells_and_out(k)[1] for k in keys]
        assert all(len(o) == 1 for o in outs)
        assert len(set(outs)) == len(outs)

    def test_grid_argv_without_overrides_is_the_shared_argv(self):
        assert rd.grid_argv({}) == rd.RHAT_GRID_ARGV

    def test_grid_argv_refuses_a_flag_it_does_not_have(self):
        """無い旗を黙って足すと、比べる元と違う条件を「差し替え」として測ってしまう。"""
        with pytest.raises(ValueError):
            rd.grid_argv({"--no-such-flag": ("1",)})


class TestJobsBuildTheirOwnInputs:
    """**積んだ時点のキャッシュを当てにしない**（#674）。

    2026-09-07 に `gate:interactions` を積んだ時点では `scripts/.cache/weekly_prices_close.pkl`
    があったが、順番を待つ間の 9/8 に #620 の株価修復で `_stale_pre620/` へ退避された。
    9/14 に順番が来たジョブは `--allow-full-pull` を持たず、`candidate_bakeoff._load_prices` が
    読み込みを拒否して 0.1分で exit=1——平日1日ぶんの枠が消え、「結論を出した失敗」なので
    キューにも戻らなかった。

    `--allow-full-pull` だけでも足りない。キャッシュは**世代の印を持たず古い世代を黙って返す**
    ので、財務（8/31）とマクロ（9/3）は #655 の分割補正より前のまま、株価だけ新しい世代という
    混ざったパネルを測ることになる。だから `--refresh-cache` も要る。

    判定はスクリプトのソースから取る＝同じ系統のスクリプトを呼ぶ仕事を後から足しても
    自動で対象になる（書き忘れは失敗として現れない）。
    """

    FLAGS = ("--allow-full-pull", "--refresh-cache")

    @staticmethod
    def _script_of(argv):
        """`-m scripts.X` なら `scripts/X.py` を返す（それ以外の起動形は対象外）。"""
        if "-m" not in argv:
            return None
        module = argv[argv.index("-m") + 1]
        path = ROOT.joinpath(*module.split(".")).with_suffix(".py")
        return path if path.is_file() else None

    @pytest.mark.parametrize("key", sorted(rd.JOBS))
    def test_cache_flags_the_script_accepts_are_passed(self, key):
        argv = rd.JOBS[key].argv
        script = self._script_of(argv)
        if script is None:
            pytest.skip("scripts/ 配下のモジュール起動ではない")
        source = script.read_text(encoding="utf-8")
        missing = [f for f in self.FLAGS if f'"{f}"' in source and f not in argv]
        assert not missing, (
            f"{key}: {script.name} は {missing} を受け付けるのに argv に無い。"
            "積んだ時点のキャッシュは待っている間に退避されうる（即死する）し、"
            "世代の印が無いので古い世代を黙って返す（#674）")

    def test_the_rule_actually_covers_the_gate(self):
        """照合が空振りしていないこと（対象0件でも上のテストは全部通ってしまう）。"""
        script = self._script_of(rd.JOBS["gate:interactions"].argv)
        assert script is not None and script.name == "momentum_gate.py"
        source = script.read_text(encoding="utf-8")
        assert all(f'"{f}"' in source for f in self.FLAGS)


class TestMaxFeaturesGateComparesAgainstProduction:
    """**列数ジョブの値に本番の既定を含める**（#615）。

    列数モードの分母は「本番値」（`params_schema()` の `max_features` 既定）で、条件集合に
    無いと `base_of` は最小値へ黙って倒れる。本番の既定を 20 から動かしたのにジョブの値を
    直し忘れると、**本番との比較のつもりで `mf5` との比較を測る**——例外は出ず、数値も
    もっともらしい。
    """

    def test_production_default_is_among_the_values(self):
        from plugins import get_plugin
        from plugins.utils import coerce_params

        argv = rd.JOBS["gate:max-features"].argv
        values = [int(v) for v in argv[argv.index("--max-features") + 1].split(",")]
        prod = coerce_params(get_plugin("macro_risk_return").params_schema(), {})["max_features"]
        assert prod in values, f"本番の既定 {prod} がジョブの値 {values} に無い"

    def test_the_job_measures_at_full_resolution(self):
        """`--smoke` の共通域は間引きで壊れるので読まない（ADR-0050 Decision 3）。"""
        argv = rd.JOBS["gate:max-features"].argv
        assert "--smoke" not in argv
        assert argv[argv.index("--stride") + 1] == "1"


class TestDemeanGateMeasuresTheTargetAxis:
    """目的変数のジョブ（#615）は目的変数モードで、間引かずに測る。

    フラグを落とすと既定モード（モメンタムの昇格ゲート・M-2/M-6）が走り、exit 0 のまま
    別の軸の結果が `momentum_gate.json` に残る。
    """

    def test_the_job_runs_the_target_mode(self):
        assert "--demean-target" in rd.JOBS["gate:demean"].argv

    def test_the_job_measures_at_full_resolution(self):
        """`--smoke` の共通域は間引きで壊れるので読まない（ADR-0050 Decision 3）。"""
        argv = rd.JOBS["gate:demean"].argv
        assert "--smoke" not in argv
        assert argv[argv.index("--stride") + 1] == "1"


class TestRiskAxisM6GateMeasuresTheScreenOrdering:
    """M-6 のリスク軸ジョブ（#808）は λ を明示し、画面と同じ生の R で、間引かずに測る。

    `--lambdas` を落とすと λ が M-6 の既定 0 に解決されて止まり（平日1日ぶんの枠が消える）、
    `--risk-scale raw` を落とすと z-score の λ（画面の約 4.7 倍）で測って exit 0 のまま残る。
    """

    KEY = "gate:risk-axis-m6"

    def test_the_job_runs_the_risk_axis_on_m6(self):
        argv = rd.JOBS[self.KEY].argv
        assert "--risk-axis" in argv
        assert argv[argv.index("--models") + 1] == "elasticnet"
        assert argv[argv.index("--risk-scale") + 1] == "raw"

    def test_lambdas_are_explicit_and_positive(self):
        from scripts.momentum_gate import normalize_lambdas

        argv = rd.JOBS[self.KEY].argv
        vals = [float(v) for v in argv[argv.index("--lambdas") + 1].split(",")]
        assert normalize_lambdas(vals) == vals   # 昇順・重複なし・正（0 を含むと止まる）

    def test_the_job_measures_at_full_resolution(self):
        """`--smoke` の共通域は間引きで壊れるので読まない（ADR-0050 Decision 3）。"""
        argv = rd.JOBS[self.KEY].argv
        assert "--smoke" not in argv
        assert argv[argv.index("--stride") + 1] == "1"


class TestRiskAxisM1GateMeasuresTheScreenOrdering:
    """M-1 のリスク軸ジョブ（#709・#815）は、画面と同じ生の R に画面の既定の λ を掛けて測る。

    9/21 の事前登録は z-score の λ=1.0 で、画面の λ≈4.6（R2）〜7.9（R_macro）に当たる並びを測る形
    だった（ADR-0050 の 2026-10-07 追記）。`--risk-scale raw` を落とすとその形へ戻り、exit 0 のまま
    画面とは別物の結果が残る。λ は書き写さず、画面の既定から導出する（`--lambdas` を持たない）。
    """

    KEY = "gate:risk-axis"

    def test_the_job_measures_on_the_screen_scale(self):
        argv = rd.JOBS[self.KEY].argv
        assert "--risk-axis" in argv
        assert argv[argv.index("--risk-scale") + 1] == "raw"

    def test_lambda_is_explicit_because_the_screen_default_is_zero(self):
        """#1040 で M-1 の既定 λ が 0 になった。`--lambdas` 無しだと 0 に解決されて止まる（平日1日ぶんの枠が消える）。"""
        from scripts.momentum_gate import RISK_MODELS, production_risk, resolve_risk_lambda

        argv = rd.JOBS[self.KEY].argv
        assert argv[argv.index("--lambdas") + 1] == "1.0"
        assert "--models" not in argv          # 既定のモデル（M-1）＝出力先も 9/21 と同じ
        assert RISK_MODELS == ["risk_return"]
        assert production_risk("risk_return")[0] == 0.0
        with pytest.raises(ValueError, match="--lambdas"):
            resolve_risk_lambda(RISK_MODELS)

    def test_the_preregistered_conditions_and_tests(self):
        from scripts.momentum_gate import (RISK_BASE_COND, RISK_MODELS, bonferroni_alpha,
                                           resolve_risk_base, risk_specs)

        argv = rd.JOBS[self.KEY].argv
        assert "--risk-base" not in argv       # 分母は画面の既定の並び（上書きしない）
        specs = risk_specs([float(argv[argv.index("--lambdas") + 1])])
        assert set(specs) == {"mu_only", "r2@1.0", "r_macro@1.0"}
        base, production = resolve_risk_base(RISK_MODELS, specs)
        assert base == production == "mu_only"            # #1040 で画面の既定が μ̂ の順になった
        assert RISK_BASE_COND == "r2"                      # 9/21 の事前登録の分母（記録）
        assert bonferroni_alpha(1, len(specs)) == pytest.approx(0.0125)   # 4検定

    def test_the_job_measures_at_full_resolution(self):
        """`--smoke` の共通域は間引きで壊れるので読まない（ADR-0050 Decision 3）。"""
        argv = rd.JOBS[self.KEY].argv
        assert "--smoke" not in argv
        assert argv[argv.index("--stride") + 1] == "1"


class TestRiskAxisM2GateMeasuresTheScreenOrdering:
    """M-2 のリスク軸ジョブ（#814）。形は M-6 と同じで、分母だけが画面の既定（#814 当時は λ=1.0 ×
    R_macro・#816 で R2 へ変えたので、いま回すと λ=1.0 × R2）。

    `--lambdas` に画面の既定 λ が入っていないと、分母（本番の並び）が条件に無いとして
    `risk_base_cond` が止まる＝平日1日ぶんの枠が exit≠0 で消える。ここで先に捕まえる。
    """

    KEY = "gate:risk-axis-m2"

    def test_the_job_runs_the_risk_axis_on_m2(self):
        argv = rd.JOBS[self.KEY].argv
        assert "--risk-axis" in argv
        assert argv[argv.index("--models") + 1] == "xgb_m2"
        assert argv[argv.index("--risk-scale") + 1] == "raw"

    def test_lambdas_are_explicit_and_positive(self):
        from scripts.momentum_gate import normalize_lambdas

        argv = rd.JOBS[self.KEY].argv
        vals = [float(v) for v in argv[argv.index("--lambdas") + 1].split(",")]
        assert normalize_lambdas(vals) == vals   # 昇順・重複なし・正（0 を含むと止まる）

    def test_the_lambdas_contain_the_screen_default(self):
        from scripts.momentum_gate import risk_base_cond, risk_specs

        argv = rd.JOBS[self.KEY].argv
        vals = [float(v) for v in argv[argv.index("--lambdas") + 1].split(",")]
        risk_base_cond(["xgb_m2"], risk_specs(vals))   # 分母が無ければ ValueError

    def test_the_job_measures_at_full_resolution(self):
        """`--smoke` の共通域は間引きで壊れるので読まない（ADR-0050 Decision 3）。"""
        argv = rd.JOBS[self.KEY].argv
        assert "--smoke" not in argv
        assert argv[argv.index("--stride") + 1] == "1"


class TestRiskAxisM2AgainstMuOnly:
    """M-2 の既定の横軸の候補 r2@1.0 を μ̂ だけの並びと比べるジョブ（#816）。

    事前登録（ADR-0050 の 2026-10-06 追記）は「λ=1.0 だけの3条件・分母 mu_only・4検定」。
    `--risk-base` を落とすと分母が画面の既定へ戻り、#814 と同じ比較を黙ってやり直す。
    """

    KEY = "gate:risk-axis-m2-mu"

    def test_the_job_overrides_the_base_to_mu_only(self):
        from scripts.momentum_gate import RISK_NO_AXIS

        argv = rd.JOBS[self.KEY].argv
        assert "--risk-axis" in argv
        assert argv[argv.index("--models") + 1] == "xgb_m2"
        assert argv[argv.index("--risk-scale") + 1] == "raw"
        assert argv[argv.index("--risk-base") + 1] == RISK_NO_AXIS

    def test_the_preregistered_conditions_and_tests(self):
        from scripts.momentum_gate import (bonferroni_alpha, resolve_risk_base, risk_cond_name,
                                           risk_specs)

        argv = rd.JOBS[self.KEY].argv
        vals = [float(v) for v in argv[argv.index("--lambdas") + 1].split(",")]
        assert vals == [1.0]
        specs = risk_specs(vals)
        assert risk_cond_name("r2", 1.0) in specs              # 候補
        base, _production = resolve_risk_base(["xgb_m2"], specs, argv[argv.index("--risk-base") + 1])
        assert base == "mu_only"
        assert len(specs) == 3
        assert bonferroni_alpha(1, len(specs)) == pytest.approx(0.0125)   # 4検定

    def test_the_job_measures_at_full_resolution(self):
        """`--smoke` の共通域は間引きで壊れるので読まない（ADR-0050 Decision 3）。"""
        argv = rd.JOBS[self.KEY].argv
        assert "--smoke" not in argv
        assert argv[argv.index("--stride") + 1] == "1"


class TestMacroM6GateMeasuresM6Alone:
    """M-6 のマクロ軸ジョブ（#809）は M-6 だけを、間引かずに、本番（macro）を分母に測る。

    事前登録（ADR-0050 の 2026-10-06・その2 追記）は「M-6 だけ・nomacro / macro・2検定・α 0.025」。
    M-2 を混ぜると α が 0.0125 に締まり、M-1 を混ぜると分母が食い違って止まる（平日1日ぶんの枠が消える）。
    """

    KEY = "gate:macro-m6"

    def test_the_job_runs_the_macro_axis_on_m6(self):
        argv = rd.JOBS[self.KEY].argv
        assert "--macro" in argv
        assert argv[argv.index("--models") + 1] == "elasticnet"

    def test_the_preregistered_base_and_tests(self):
        from scripts.momentum_gate import bonferroni_alpha, build_conditions, macro_base_cond

        argv = rd.JOBS[self.KEY].argv
        models = argv[argv.index("--models") + 1].split(",")
        conds = build_conditions(macro=True)
        assert macro_base_cond(models) == "macro"           # M-6 の本番の構成
        assert bonferroni_alpha(len(models), len(conds)) == pytest.approx(0.025)   # 2検定

    def test_the_job_measures_at_full_resolution(self):
        """`--smoke` の共通域は間引きで壊れるので読まない（ADR-0050 Decision 3）。"""
        argv = rd.JOBS[self.KEY].argv
        assert "--smoke" not in argv
        assert argv[argv.index("--stride") + 1] == "1"

    def test_the_m1_job_keeps_its_registration(self):
        """M-1 は既定のモデル・分母 nomacro（ADR-0050 の 9/6・9/20 の形）のまま。"""
        argv = rd.JOBS["gate:macro"].argv
        assert "--models" not in argv


class TestFinNanGateMeasuresM2AndM6:
    """財務の空欄のジョブ（#938・#916）は M-2 / M-6 を、間引かずに、本番（drop）を分母に測る。

    M-2 と M-6 は同じ gbdt のパネルを共有するので、パネルに効く軸は両方を測る（4検定・α 0.0125）。
    """

    KEY = "gate:fin-nan"

    def test_the_job_runs_the_fin_nan_axis_with_the_default_models(self):
        from scripts.momentum_gate import FIN_NAN_MODELS

        argv = rd.JOBS[self.KEY].argv
        assert "--fin-nan" in argv
        assert "--models" not in argv
        assert FIN_NAN_MODELS == ["xgb_m2", "elasticnet"]

    def test_the_preregistered_base_and_tests(self):
        from scripts.momentum_gate import FIN_NAN_MODELS, base_of, bonferroni_alpha, build_conditions

        conds = build_conditions(fin_nan=True)
        assert base_of(conds) == "drop"                      # 本番の構成
        assert bonferroni_alpha(len(FIN_NAN_MODELS), len(conds)) == pytest.approx(0.0125)

    def test_the_job_measures_at_full_resolution(self):
        """`--smoke` の共通域は間引きで壊れるので読まない（ADR-0050 Decision 3）。"""
        argv = rd.JOBS[self.KEY].argv
        assert "--smoke" not in argv
        assert argv[argv.index("--stride") + 1] == "1"


class TestDeExcludeGateMeasuresM2AndM6:
    """D/E の業種除外のジョブ（#940・#927）は M-2 / M-6 を、間引かずに、本番（keep）を分母に測る。"""

    KEY = "gate:de-exclude"

    def test_the_job_runs_the_de_exclude_axis_with_the_default_models(self):
        from scripts.momentum_gate import DE_EXCLUDE_MODELS

        argv = rd.JOBS[self.KEY].argv
        assert "--de-exclude" in argv
        assert "--models" not in argv
        assert DE_EXCLUDE_MODELS == ["xgb_m2", "elasticnet"]

    def test_the_preregistered_base_and_tests(self):
        from scripts.momentum_gate import (
            DE_EXCLUDE_MODELS, base_of, bonferroni_alpha, build_conditions)

        conds = build_conditions(de_exclude=True)
        assert base_of(conds) == "keep"                      # 本番の構成
        assert bonferroni_alpha(len(DE_EXCLUDE_MODELS), len(conds)) == pytest.approx(0.0125)

    def test_the_job_measures_at_full_resolution(self):
        argv = rd.JOBS[self.KEY].argv
        assert "--smoke" not in argv
        assert argv[argv.index("--stride") + 1] == "1"


class TestRetiredInnerCvGate:
    """M-6 の内側 CV を行で区切るか月で区切るかのジョブ `gate:inner-cv`（#971・#964）は、#968 で本番が
    `months_purged` になり両側とも本番でなくなったので退役した（2026-10-18）。積めないこと＝名前が残って
    誤って積まれ、`momentum_gate` が知らない引数で落ちる形を防ぐ。"""

    def test_the_job_is_gone(self):
        assert "gate:inner-cv" not in rd.JOBS
        assert all("--inner-cv" not in job.argv for job in rd.JOBS.values())   # argv は要素の完全一致


class TestValidSplitGateMeasuresM2:
    """M-2 の検証集合のジョブ（#976・#969）は M-2 だけを、間引かずに、本番を分母に測る
    （#969 で本番は valid_rows → valid_months へ切り替わった。分母は `macro_gbdt._VALID_SPLIT` から取る）。

    事前登録（ADR-0050 の 2026-10-17・その4 追記）は「M-2 だけ・valid_rows / valid_months・2検定・α 0.025」。
    """

    KEY = "gate:valid-split"

    def test_the_job_runs_the_valid_split_axis_with_the_default_models(self):
        from scripts.momentum_gate import VALID_SPLIT_MODELS

        argv = rd.JOBS[self.KEY].argv
        assert "--valid-split" in argv
        assert "--models" not in argv
        assert VALID_SPLIT_MODELS == ["xgb_m2"]

    def test_the_preregistered_base_and_tests(self):
        import plugins.macro_gbdt as mg
        from scripts.momentum_gate import VALID_SPLIT_MODELS, base_of, bonferroni_alpha, build_conditions

        conds = build_conditions(valid_split=True, models=VALID_SPLIT_MODELS)
        assert base_of(conds) == f"valid_{mg._VALID_SPLIT}" == "valid_months"   # 本番の構成（#969）
        assert bonferroni_alpha(len(VALID_SPLIT_MODELS), len(conds)) == pytest.approx(0.025)

    def test_the_job_measures_at_full_resolution(self):
        argv = rd.JOBS[self.KEY].argv
        assert "--smoke" not in argv
        assert argv[argv.index("--stride") + 1] == "1"

    def test_the_result_changes_with_background_work(self):
        assert rd.JOBS[self.KEY].parallel_sensitive is True


class TestSubsampleGateMeasuresM2:
    """M-2 の行の抽出の割合のジョブ（#989・#987）は M-2 だけを、間引かずに、本番を分母に測る（#987 で分母は
    subsample_0.8 → subsample_1.0 へ移った）。

    事前登録（#987 の 2026-10-18 のコメント・ADR-0050）は「M-2 だけ・subsample_0.8 / subsample_1.0・2検定・α 0.025」。
    """

    KEY = "gate:subsample"

    def test_the_job_runs_the_subsample_axis_with_the_default_models(self):
        from scripts.momentum_gate import SUBSAMPLE_MODELS

        argv = rd.JOBS[self.KEY].argv
        assert "--subsample" in argv
        assert "--models" not in argv
        assert SUBSAMPLE_MODELS == ["xgb_m2"]

    def test_the_preregistered_base_and_tests(self):
        import plugins.macro_gbdt as mg
        from scripts.momentum_gate import SUBSAMPLE_MODELS, base_of, bonferroni_alpha, build_conditions

        conds = build_conditions(subsample=True, models=SUBSAMPLE_MODELS)
        assert base_of(conds) == f"subsample_{float(mg._SUBSAMPLE)}" == "subsample_1.0"   # 本番の構成（#987）
        assert bonferroni_alpha(len(SUBSAMPLE_MODELS), len(conds)) == pytest.approx(0.025)

    def test_the_job_measures_at_full_resolution(self):
        argv = rd.JOBS[self.KEY].argv
        assert "--smoke" not in argv
        assert argv[argv.index("--stride") + 1] == "1"

    def test_the_result_changes_with_background_work(self):
        assert rd.JOBS[self.KEY].parallel_sensitive is True


class TestInnerCvPurgeGateMeasuresM6:
    """M-6 の内側 CV の空白のジョブ（#979・#968）は M-6 だけを、間引かずに、本番を分母に測る（#968 で分母は
    nogap(months) → gap(months_purged) へ付け替わった）。

    事前登録（ADR-0050 の 2026-10-17・その5 追記）は「M-6 だけ・nogap(months) / gap(months_purged)・2検定・α 0.025」。
    """

    KEY = "gate:inner-cv-purge"

    def test_the_job_runs_the_purge_axis_with_the_default_models(self):
        from scripts.momentum_gate import INNER_CV_PURGE_MODELS

        argv = rd.JOBS[self.KEY].argv
        assert "--inner-cv-purge" in argv
        assert "--models" not in argv
        assert INNER_CV_PURGE_MODELS == ["elasticnet"]

    def test_the_preregistered_base_and_tests(self):
        import plugins.macro_enet as me
        from scripts.momentum_gate import (
            INNER_CV_PURGE_CONDS, INNER_CV_PURGE_MODELS, base_of, bonferroni_alpha, build_conditions)

        conds = build_conditions(inner_cv_purge=True, models=INNER_CV_PURGE_MODELS)
        assert base_of(conds) == "gap"
        assert INNER_CV_PURGE_CONDS["gap"] == me._INNER_CV == "months_purged"     # 本番の構成（#968）
        assert bonferroni_alpha(len(INNER_CV_PURGE_MODELS), len(conds)) == pytest.approx(0.025)

    def test_the_job_measures_at_full_resolution(self):
        argv = rd.JOBS[self.KEY].argv
        assert "--smoke" not in argv
        assert argv[argv.index("--stride") + 1] == "1"

    def test_the_result_changes_with_background_work(self):
        assert rd.JOBS[self.KEY].parallel_sensitive is True


class TestInnerCvScoreGateMeasuresM6:
    """M-6 の選ぶ基準のジョブ（#1116・親 #1112）は M-6 だけを、間引かずに、本番（mse）を分母に、事前登録の凍結値で測る。

    事前登録（docs/prereg/m6-inner-score.md）は「M-6 だけ・mse / rank_ic・2検定・α 0.025」。
    """

    KEY = "gate:inner-cv-score"

    def test_the_job_runs_the_score_axis_with_the_default_models(self):
        from scripts.momentum_gate import INNER_CV_SCORE_MODELS

        argv = rd.JOBS[self.KEY].argv
        assert "--inner-cv-score" in argv
        assert "--models" not in argv
        assert INNER_CV_SCORE_MODELS == ["elasticnet"]

    def test_the_preregistered_base_and_tests(self):
        import plugins.macro_enet as me
        from scripts.momentum_gate import (
            INNER_CV_SCORE_CONDS, INNER_CV_SCORE_MODELS, base_of, bonferroni_alpha, build_conditions)

        conds = build_conditions(inner_cv_score=True, models=INNER_CV_SCORE_MODELS)
        assert base_of(conds) == "mse"
        assert INNER_CV_SCORE_CONDS["mse"] == me._INNER_SCORE == "mse"            # 本番の構成
        assert bonferroni_alpha(len(INNER_CV_SCORE_MODELS), len(conds)) == pytest.approx(0.025)

    def test_frozen_value_matches_the_prereg_appendix(self):
        """凍結し直したら（本文と追記節の凍結値を変えたら）日中キューの引数も直す。"""
        from pathlib import Path

        from scripts import prereg
        from scripts.momentum_gate import INNER_CV_SCORE_PREREG

        argv = rd.JOBS[self.KEY].argv
        assert argv[argv.index("--prereg") + 1] == INNER_CV_SCORE_PREREG
        text = (Path(__file__).resolve().parent.parent / INNER_CV_SCORE_PREREG).read_text(encoding="utf-8")
        assert argv[argv.index("--prereg-sha") + 1] == prereg.recorded_sha(text) == prereg.body_sha256(text)

    def test_the_job_measures_at_full_resolution(self):
        argv = rd.JOBS[self.KEY].argv
        assert "--smoke" not in argv
        assert argv[argv.index("--stride") + 1] == "1"

    def test_the_result_changes_with_background_work(self):
        assert rd.JOBS[self.KEY].parallel_sensitive is True


class TestMacroDemeanGateMeasuresOnlyM6:
    """マクロ列の置き換えのジョブ（#1421）は M-6 だけを、間引かずに、事前登録の凍結値で測る。"""

    KEY = "gate:macro-demean"

    def test_the_job_measures_m6_at_full_resolution(self):
        from scripts.momentum_gate import MACRO_DEMEAN_MODELS

        argv = rd.JOBS[self.KEY].argv
        assert "--macro-demean" in argv and "--models" not in argv and "--smoke" not in argv
        assert argv[argv.index("--stride") + 1] == "1"
        assert MACRO_DEMEAN_MODELS == ["elasticnet"]
        assert rd.JOBS[self.KEY].parallel_sensitive is True

    def test_frozen_value_matches_the_prereg_appendix(self):
        from pathlib import Path

        from scripts import prereg
        from scripts.momentum_gate import MACRO_DEMEAN_PREREG

        argv = rd.JOBS[self.KEY].argv
        assert argv[argv.index("--prereg") + 1] == MACRO_DEMEAN_PREREG
        text = (Path(__file__).resolve().parent.parent / MACRO_DEMEAN_PREREG).read_text(encoding="utf-8")
        assert argv[argv.index("--prereg-sha") + 1] == prereg.recorded_sha(text) == prereg.body_sha256(text)


class TestMacroDropGateMeasuresBothModels:
    """棄却したマクロ列を外すジョブ（#1573）は M-2 / M-6 の両方を、間引かずに、事前登録の凍結値で測る。"""

    KEY = "gate:macro-drop"

    def test_the_job_measures_both_models_at_full_resolution(self):
        from scripts.momentum_gate import MACRO_DROP_MODELS

        argv = rd.JOBS[self.KEY].argv
        assert "--macro-drop" in argv and "--models" not in argv and "--smoke" not in argv
        assert argv[argv.index("--stride") + 1] == "1"
        assert MACRO_DROP_MODELS == ["xgb_m2", "elasticnet"]
        assert rd.JOBS[self.KEY].parallel_sensitive is True

    def test_frozen_value_matches_the_prereg_appendix(self):
        from pathlib import Path

        from scripts import prereg
        from scripts.momentum_gate import MACRO_DROP_PREREG

        argv = rd.JOBS[self.KEY].argv
        assert argv[argv.index("--prereg") + 1] == MACRO_DROP_PREREG
        text = (Path(__file__).resolve().parent.parent / MACRO_DROP_PREREG).read_text(encoding="utf-8")
        assert argv[argv.index("--prereg-sha") + 1] == prereg.recorded_sha(text) == prereg.body_sha256(text)


class TestTtmFallbackGateMeasuresBothModels:
    """空欄のある TTM 行を通期の行へ戻すジョブ（#1530）は M-2 / M-6 を、間引かずに、事前登録の凍結値で測る。"""

    KEY = "gate:ttm-fallback"

    def test_the_job_measures_both_models_at_full_resolution(self):
        from scripts.momentum_gate import TTM_FALLBACK_MODELS

        argv = rd.JOBS[self.KEY].argv
        assert "--fin-rows-fallback" in argv and "--fin-rows" not in argv
        assert "--models" not in argv and "--smoke" not in argv
        assert argv[argv.index("--stride") + 1] == "1"
        assert TTM_FALLBACK_MODELS == ["xgb_m2", "elasticnet"]
        assert rd.JOBS[self.KEY].parallel_sensitive is True

    def test_frozen_value_matches_the_prereg_appendix(self):
        from pathlib import Path

        from scripts import prereg
        from scripts.momentum_gate import TTM_FALLBACK_PREREG

        argv = rd.JOBS[self.KEY].argv
        assert argv[argv.index("--prereg") + 1] == TTM_FALLBACK_PREREG
        text = (Path(__file__).resolve().parent.parent / TTM_FALLBACK_PREREG).read_text(encoding="utf-8")
        assert argv[argv.index("--prereg-sha") + 1] == prereg.recorded_sha(text) == prereg.body_sha256(text)


class TestSizeNeutralGateMeasuresM2AndM6:
    """規模の中立化のジョブ（#970・#957）は M-2 / M-6 を、間引かずに、予測そのまま（raw）を分母に測る。

    事前登録（ADR-0050 の 2026-10-17・その2 追記）は「M-2 / M-6・raw / size_neutral・4検定・α 0.0125」。
    """

    KEY = "gate:size-neutral"

    def test_the_job_runs_the_size_neutral_axis_with_the_default_models(self):
        from scripts.momentum_gate import SIZE_NEUTRAL_MODELS

        argv = rd.JOBS[self.KEY].argv
        assert "--size-neutral" in argv
        assert "--models" not in argv
        assert SIZE_NEUTRAL_MODELS == ["xgb_m2", "elasticnet"]

    def test_the_preregistered_base_and_tests(self):
        from scripts.momentum_gate import (
            SIZE_NEUTRAL_MODELS, base_of, bonferroni_alpha, build_conditions)

        conds = build_conditions(size_neutral=True, models=SIZE_NEUTRAL_MODELS)
        assert base_of(conds) == "raw"                       # 本番の構成（予測そのまま）
        assert bonferroni_alpha(len(SIZE_NEUTRAL_MODELS), len(conds)) == pytest.approx(0.0125)

    def test_the_job_measures_at_full_resolution(self):
        argv = rd.JOBS[self.KEY].argv
        assert "--smoke" not in argv
        assert argv[argv.index("--stride") + 1] == "1"

    def test_the_result_changes_with_background_work(self):
        assert rd.JOBS[self.KEY].parallel_sensitive is True


class TestFinFillGateMeasuresM2AndM6:
    """空欄を 0 で埋めるジョブ（#950）は M-2 / M-6 を、間引かずに、本番（#983 で fill）を分母に測る。"""

    KEY = "gate:fin-fill"

    def test_the_job_runs_the_fin_fill_axis_with_the_default_models(self):
        from scripts.momentum_gate import FIN_FILL_MODELS

        argv = rd.JOBS[self.KEY].argv
        assert "--fin-fill" in argv
        assert "--models" not in argv
        assert FIN_FILL_MODELS == ["xgb_m2", "elasticnet"]

    def test_the_preregistered_base_and_tests(self):
        from scripts.momentum_gate import (
            FIN_FILL_MODELS, base_of, bonferroni_alpha, build_conditions)

        conds = build_conditions(fin_fill=True)
        assert base_of(conds) == "fill"                      # 本番の構成（#983）
        assert bonferroni_alpha(len(FIN_FILL_MODELS), len(conds)) == pytest.approx(0.0125)

    def test_the_job_measures_at_full_resolution(self):
        argv = rd.JOBS[self.KEY].argv
        assert "--smoke" not in argv
        assert argv[argv.index("--stride") + 1] == "1"


class TestBudgetFitsTheWindow:
    INSTALLER = ROOT / "scripts" / "install_daytime_task.ps1"

    @pytest.mark.parametrize("key", sorted(rd.JOBS))
    def test_every_step_has_a_budget(self, key):
        missing = [s.name for s in rd.steps_for(sys.executable, key) if s.budget_min is None]
        assert not missing, f"予算の無いステップ: {missing}"

    @pytest.mark.parametrize("key", sorted(rd.JOBS))
    def test_budget_fits_the_window(self, key):
        problem = bc.window_problem(rd.steps_for(sys.executable, key), rd.WINDOW_MIN)
        assert problem is None, problem

    def test_window_matches_the_installer_default(self):
        """`-Hours` と `WINDOW_MIN` はセットでしか意味を持たない。"""
        text = self.INSTALLER.read_text(encoding="utf-8-sig")
        m = re.search(r"\[int\]\$Hours\s*=\s*(\d+)", text)
        assert m, "install_daytime_task.ps1 から既定の -Hours を読めない（書式が変わった）"
        assert int(m.group(1)) * 60 == rd.WINDOW_MIN + rd.WAIT_MAX_MIN   # 窓＋門の前の待ち（ADR-0090）

    def test_every_offered_job_actually_fits(self):
        """`JOBS` に置いた時点で窓に入ることを縛る（積むときの検査より前に落とす）。"""
        too_big = {k: j.measured_min for k, j in rd.JOBS.items()
                   if j.measured_min > rd.JOB_BUDGET_MIN}
        assert not too_big, f"窓に入らない仕事が JOBS にある: {too_big}"

    def test_window_leaves_room_before_the_nightly_batch(self):
        """夜間バッチとの間隔。門で待ちきった日も、窓が夜間の起動へ食い込まない（ADR-0090）。

        窓を広げてメモリを取り合わせない（#1388）。待ちを足しても届かないことは、門の「夜間までに
        窓が収まるときだけ始める」規則でも守るが、それに頼ると毎日見送りになる——起動・待ち・窓の
        約束そのものが夜間の手前で終わっていることをここで縛る。
        """
        from scripts import run_nightly
        text = self.INSTALLER.read_text(encoding="utf-8-sig")
        m = re.search(r'\[string\]\$Time\s*=\s*"(\d+):(\d+)"', text)
        assert m, "installer から既定の -Time を読めない"
        start_min = int(m.group(1)) * 60 + int(m.group(2))
        hh, mm = (int(x) for x in run_nightly.TRIGGER_TIME.split(":"))
        assert start_min + rd.WAIT_MAX_MIN + rd.WINDOW_MIN <= hh * 60 + mm, (
            "日中枠の起動＋待ち＋窓が夜間バッチの起動へ食い込む＝メモリを取り合う")


class TestWatchedByTheFreshnessCheck:
    def test_registered_in_the_watch_table(self):
        """監視表に無いと「走らなかったのに誰も気づかない」（#515 の穴そのもの）。"""
        keys = {w.key_run for w in batch_freshness.WATCHED}
        assert rd.KEY_LAST_RUN in keys

    def test_footprint_keys_do_not_collide(self):
        """足跡キーが他バッチと衝突すると、片方の実行がもう片方の鮮度を偽装する。"""
        keys = {rd.KEY_LAST_RUN, rd.KEY_LAST_SUCCESS}
        for mod in (rm, rmb):
            assert not keys & {mod.KEY_LAST_RUN, mod.KEY_LAST_SUCCESS}

    def test_cadence_spans_the_weekend(self):
        """平日トリガなので金→月の 72時間が正常な最長間隔。

        24 にすると毎週土曜に「走っていない」と鳴り、鳴りっぱなしの警告は読まれなくなる。
        """
        w = next(w for w in batch_freshness.WATCHED if w.key_run == rd.KEY_LAST_RUN)
        assert w.cadence_h >= 72.0
        assert w.window_min == rd.WINDOW_MIN


class TestTaskInstaller:
    INSTALLER = ROOT / "scripts" / "install_daytime_task.ps1"
    LAUNCHER = ROOT / "run_daytime.ps1"

    def test_installer_and_launcher_exist(self):
        """**起動手順を人の記憶に置かない**——PC を入れ替えた時点で黙って消える。"""
        assert self.INSTALLER.is_file()
        assert self.LAUNCHER.is_file()

    def test_ps1_files_have_a_bom(self):
        """BOM が無いと PowerShell が cp932 として読み、日本語が化ける。"""
        for path in (self.INSTALLER, self.LAUNCHER):
            assert path.read_bytes()[:3] == b"\xef\xbb\xbf", f"{path.name}: BOM が無い"

    def test_trigger_covers_weekdays_only(self):
        text = self.INSTALLER.read_text(encoding="utf-8-sig")
        assert "-Weekly" in text
        for day in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday"):
            assert day in text, f"{day} がトリガに無い"
        assert "Saturday" not in text and "Sunday" not in text, "休日にも起動する形になっている"

    def test_runs_in_session_zero(self):
        """S4U でないと対話コンソールの終了に巻き込まれて即死する（#515）。"""
        assert "S4U" in self.INSTALLER.read_text(encoding="utf-8-sig")


class TestParallelSensitivity:
    """**並走で結果が変わる仕事と、遅くなるだけの仕事を混ぜない**（#618）。

    `-Now` の手動キックは人が PC を触っている時間帯に叩かれる前提なので、この区別が
    そのまま「確認を挟むか素通しか」の分岐になる。
    """

    def test_the_flag_has_no_default(self):
        """既定値があると、新しい仕事を足したとき黙って非敏感側へ倒れる。

        忘れたことが失敗として現れないので、**必須フィールドにして TypeError で落とす**
        （CLAUDE.md「増やしたら登録表へ1行足す」と同じ狙い）。
        """
        import dataclasses

        field = next(f for f in dataclasses.fields(rd.Job) if f.name == "parallel_sensitive")
        assert field.default is dataclasses.MISSING
        assert field.default_factory is dataclasses.MISSING

    @pytest.mark.parametrize("key", ["beta", "tune:macro_gbdt", "tune:macro_dlm",
                                     "gate:interactions", "gate:max-features", "gate:ttm", "gate:ttm-fallback",
                                     "gate:demean", "gate:risk-axis-m6", "gate:risk-axis-m2",
                                     "gate:risk-axis-m2-mu", "gate:macro-m6",
                                     "gate:fin-nan", "gate:de-exclude", "gate:fin-fill",
                                     "measure:de-exclusion", "measure:index-event-a", "measure:index-event-m",
                                     "measure:index-event-b", "measure:index-event-monitor",
                                     "measure:index-event-monitor-add", "measure:in-layer-sell",
                                     "measure:oof-replay", "measure:oof-replay-bands",
                                     "measure:oof-replay-portfolio", "measure:oof-replay-ties",
                                     "measure:label-audit", "measure:selection-optimism",
                                     "measure:delisting-redesign", "measure:live-oos",
                                     "measure:incumbent-check", "bench:rhat-scale",
                                     "bench:wsl-parity", "bench:determinism", "bench:mix-chains4",
                                     "bench:mix-draws1600"])
    def test_computations_are_sensitive(self, key):
        """MCMC も探索も昇格ゲートも、数値の揺れが**採否や重みそのもの**を変える。"""
        assert rd.JOBS[key].parallel_sensitive is True

    @pytest.mark.parametrize("key", ["interim", "disclosures", "refetch:financials"])
    def test_collection_is_not_sensitive(self, key):
        """収集は外部 API の応答待ちが所要の大半で、取れる中身は裏で何が動いても同じ。"""
        assert rd.JOBS[key].parallel_sensitive is False


class TestPeek:
    """`-Now` が判断に使う機械可読口。**キューを減らさない**ことが不変条件。"""

    @pytest.fixture
    def db(self, fake_db, monkeypatch):
        monkeypatch.setattr(rd, "_session", lambda: fake_db)
        return fake_db

    def _peek(self, capsys):
        assert rd.main(["--peek"]) == 0
        line = next(ln for ln in capsys.readouterr().out.splitlines()
                    if ln.lstrip().startswith("{"))
        return json.loads(line)

    def test_empty_queue_reports_no_key(self, db, capsys):
        got = self._peek(capsys)
        assert got["key"] is None and got["remaining"] == 0
        assert got["sensitive"] is False, "空を敏感扱いすると空振りのたびに止まる"

    def test_reports_the_head_without_consuming_it(self, db, capsys):
        rd.enqueue(["interim", "beta"], db=db)
        got = self._peek(capsys)
        assert got["key"] == "interim"
        assert got["sensitive"] is False and got["known"] is True
        assert got["remaining"] == 2
        assert rd.read_queue(db=db) == ["interim", "beta"], "peek がキューを減らしている"

    def test_sensitive_head_is_reported_as_such(self, db, capsys):
        rd.enqueue(["beta"], db=db)
        assert self._peek(capsys)["sensitive"] is True

    def test_unknown_job_falls_to_the_sensitive_side(self, db, capsys):
        """判断材料が無いときに**黙って走らせない**（積んだ後で定義が消えた場合）。"""
        rd.write_queue(["vanished"], db=db)
        got = self._peek(capsys)
        assert got["known"] is False and got["sensitive"] is True

    def test_output_is_ascii(self, db, capsys):
        """cp932 へリダイレクトされても落ちない（このモジュールの出力規約）。"""
        rd.enqueue(["beta"], db=db)
        assert rd.main(["--peek"]) == 0
        capsys.readouterr().out.encode("ascii")


class TestManualKick:
    """`-Now` は**タスクを叩く**（自分で走らない）。ここが崩れると長時間ジョブが端末と心中する。"""

    LAUNCHER = ROOT / "run_daytime.ps1"
    INSTALLER = ROOT / "scripts" / "install_daytime_task.ps1"

    @pytest.fixture(scope="class")
    def text(self):
        return self.LAUNCHER.read_text(encoding="utf-8-sig")

    def test_now_and_force_are_parameters(self, text):
        assert re.search(r"\[switch\]\$Now", text)
        assert re.search(r"\[switch\]\$Force", text)

    def test_now_starts_the_scheduled_task(self, text):
        """対話ターミナルで直に走らせると、画面を閉じた瞬間に死ぬ（#515 と同型）。"""
        assert "Start-ScheduledTask" in text

    def test_now_verifies_the_task_actually_started(self, text):
        """Start-ScheduledTask は起動しなくても例外を投げない＝確認しないと嘘をつく。"""
        assert 'State -ne "Running"' in text

    def test_now_refuses_to_stack_on_a_running_task(self, text):
        """走っている最中に叩くと重い計算が2本並ぶ（IgnoreNew は理由を返さない）。"""
        assert 'State -eq "Running"' in text

    def test_now_consults_peek_and_gates_on_sensitivity(self, text):
        assert "--peek" in text
        assert re.search(r"\$peek\.sensitive\s+-and\s+-not\s+\$Force", text), (
            "敏感な仕事を -Force 無しで素通しする形になっている")

    def test_now_stops_on_a_blocked_day_before_starting(self, text):
        """月次と重なる日は、キューに仕事があっても起動しない（-Force でも同じ・#681）。

        `key` が空なので、見ないと「キューが空です」と誤った理由を出してしまう。
        """
        blocked = text.find("$peek.blocked")
        assert blocked != -1, "-Now が --peek の blocked を見ていない"
        assert blocked < text.find("-not $peek.key"), "空の判定より後ろで見ている"
        assert blocked < text.find("Start-ScheduledTask -TaskName"), "起動の後ろで見ている"

    def test_force_lifts_only_the_holiday_before_blocked_is_read(self, text):
        """祝日の見送りは -Force で今日だけ外す（#684）。月次の重なりは外さない。

        解除印を書くのが blocked の判定より後ろだと、祝日に -Force を付けても止まる。
        """
        lift = text.find("--allow-holiday")
        assert lift != -1, "-Now -Force が祝日の解除印を書いていない"
        assert re.search(r"\$peek\.holiday_skip\s+-and\s+\$Force", text), (
            "解除印を -Force 無しでも書く形になっている")
        assert lift < text.find("$peek.blocked"), "blocked を見た後で解除している"
        assert lift < text.find("Start-ScheduledTask -TaskName"), "起動の後ろで解除している"
        assert 'blocked_by -eq "holiday"' in text, "祝日と月次を同じ文言で止めている"

    def test_task_name_default_matches_the_installer(self, text):
        """既定がずれると -Now が『登録されていないタスク』を叩き続ける。"""
        here = re.search(r'\[string\]\$TaskName\s*=\s*"([^"]+)"', text)
        there = re.search(r'\[string\]\$TaskName\s*=\s*"([^"]+)"',
                          self.INSTALLER.read_text(encoding="utf-8-sig"))
        assert here and there, "TaskName の既定を読めない（書式が変わった）"
        assert here.group(1) == there.group(1)


class TestInflightReclaim:
    """中断（結論を出す前にプロセスごと消えた）だけをキューへ戻す（#639）。

    2026-09-09 に Windows Update の再起動が `tune:macro_dlm` を 285分（255/294件）で殺し、
    285分の計算とキューの1件が同時に消えた。`daytime_last_run` は閾値の内側だったので
    watchdog も起票せず、**失敗としてはどこにも現れなかった**。
    """

    @pytest.fixture
    def db(self, fake_db, monkeypatch):
        monkeypatch.setattr(rd, "_session", lambda: fake_db)
        return fake_db

    @staticmethod
    def _mark(db, job, state, requeued=0):
        db.store[rd.KEY_INFLIGHT] = json.dumps(
            {"job": job, "state": state, "requeued": requeued, "at": "2026-09-09T08:00:04+00:00"})

    def test_no_marker_reclaims_nothing(self, db):
        rd.write_queue(["beta"], db=db)
        assert rd.reclaim_inflight(db=db) == []
        assert rd.read_queue(db=db) == ["beta"]

    def test_interrupted_job_goes_back_to_the_head(self, db):
        """先頭へ戻す。末尾だと、消えた仕事が数日後まで進まない。"""
        rd.write_queue(["beta", "interim"], db=db)
        self._mark(db, "tune:macro_dlm", rd._STATE_RUNNING, requeued=0)

        lines = rd.reclaim_inflight(db=db)

        assert rd.read_queue(db=db) == ["tune:macro_dlm", "beta", "interim"]
        assert any("tune:macro_dlm" in ln for ln in lines)

    def test_requeue_count_is_carried_so_the_cap_can_be_counted(self, db):
        """引き継がないと毎回 0 から数え直して無限に戻り続ける。"""
        self._mark(db, "beta", rd._STATE_RUNNING, requeued=0)
        rd.reclaim_inflight(db=db)

        mark = rd.read_inflight(db=db)
        assert mark["state"] == rd._STATE_QUEUED
        assert mark["requeued"] == 1
        assert rd.carried_requeue("beta", db=db) == 1
        assert rd.carried_requeue("interim", db=db) == 0, "無関係な仕事に回数が漏れている"

    def test_a_queued_marker_is_left_alone(self, db):
        """戻したがまだ pop されていないだけ。触ると毎回キューの先頭へ積み直してしまう。"""
        rd.write_queue(["beta"], db=db)
        self._mark(db, "beta", rd._STATE_QUEUED, requeued=1)

        assert rd.reclaim_inflight(db=db) == []
        assert rd.read_queue(db=db) == ["beta"]

    def test_second_interruption_is_dropped_and_filed(self, db):
        """2回続けて消えるのは環境側の問題。戻し続けると先へ進まない。"""
        calls = []

        def _run(argv, **kw):
            calls.append(argv)
            return type("P", (), {"returncode": 0, "stderr": ""})()

        rd.write_queue(["interim"], db=db)
        self._mark(db, "beta", rd._STATE_RUNNING, requeued=rd.MAX_REQUEUE)

        lines = rd.reclaim_inflight(db=db, run=_run)

        assert rd.read_queue(db=db) == ["interim"], "上限を超えても戻している"
        assert rd.read_inflight(db=db) is None
        assert calls and calls[0][:3] == ["gh", "issue", "create"]
        assert any("戻さず捨てる" in ln for ln in lines)

    def test_filing_failure_does_not_raise(self, db):
        """gh が無くてもバッチは走り続ける（`bc.notify` と同じ方針）。"""
        def _run(argv, **kw):
            raise OSError("gh not found")

        self._mark(db, "beta", rd._STATE_RUNNING, requeued=rd.MAX_REQUEUE)
        lines = rd.reclaim_inflight(db=db, run=_run)
        assert any("通知できなかった" in ln for ln in lines)

    def test_corrupt_marker_reads_as_absent(self, db):
        """例外にすると、値が1つ壊れただけでバッチが起動不能になる。"""
        db.store[rd.KEY_INFLIGHT] = "{壊れている"
        assert rd.read_inflight(db=db) is None
        assert rd.reclaim_inflight(db=db) == []

    def test_marker_for_a_job_that_lost_its_definition_is_dropped(self, db):
        rd.write_queue(["beta"], db=db)
        self._mark(db, "gone", rd._STATE_RUNNING, requeued=0)

        lines = rd.reclaim_inflight(db=db)

        assert rd.read_queue(db=db) == ["beta"]
        assert rd.read_inflight(db=db) is None
        assert any("JOBS に無い" in ln for ln in lines)

    def test_requeue_does_not_duplicate_an_already_queued_job(self, db):
        rd.write_queue(["beta", "interim"], db=db)
        self._mark(db, "beta", rd._STATE_RUNNING, requeued=0)

        rd.reclaim_inflight(db=db)

        assert rd.read_queue(db=db) == ["beta", "interim"]

    @pytest.mark.parametrize("job,requeued,gh", [
        ("beta", 0, "ok"),                     # 戻す
        ("beta", rd.MAX_REQUEUE, "ok"),        # 上限で捨てる
        ("beta", rd.MAX_REQUEUE, "missing"),   # 捨てるが gh が無い
        ("gone", 0, "ok"),                     # 定義が消えた
    ])
    def test_every_message_survives_cp932(self, db, job, requeued, gh):
        """回収の出力は cp932 で書ける文字だけで組む（このモジュールの出力規約）。

        `bc.Runner.write` は**ログへ書く前に print を呼び**、その例外は try の外にある。
        em dash 1文字で `UnicodeEncodeError` が漏れ、**回収そのものが走らなくなる**——
        「走らなかったことを検知する」ための仕組みが、それ自体を起こす形になる。
        """
        def _run(argv, **kw):
            if gh == "missing":
                raise OSError("gh not found")
            return type("P", (), {"returncode": 0, "stderr": ""})()

        self._mark(db, job, rd._STATE_RUNNING, requeued)
        for line in rd.reclaim_inflight(db=db, run=_run):
            line.encode("cp932")


class TestInflightLifecycleInMain:
    """マーカーは Python が生きていれば必ず消える。**残ること自体が中断の証拠**（#639）。"""

    @pytest.fixture
    def db(self, fake_db, monkeypatch, tmp_path):
        monkeypatch.setattr(rd, "_session", lambda: fake_db)
        monkeypatch.setattr(rd, "log_path", lambda *a, **k: tmp_path / "daytime.log")
        monkeypatch.setattr(rd, "record_footprint", lambda results: None)
        return fake_db

    def test_marker_is_written_while_the_job_runs(self, db, monkeypatch):
        seen = {}

        def _run_batch(spec, steps, hooks, argv):
            seen["mark"] = rd.read_inflight(db=db)
            return 0

        monkeypatch.setattr(rd.bc, "run_batch", _run_batch)
        rd.write_queue(["interim"], db=db)
        rd.main([])

        assert seen["mark"]["job"] == "interim"
        assert seen["mark"]["state"] == rd._STATE_RUNNING

    def test_marker_is_cleared_after_a_failing_run(self, db, monkeypatch):
        """結論を出した失敗は戻さない（`pop_queue` の設計判断をそのまま残す）。"""
        monkeypatch.setattr(rd.bc, "run_batch", lambda *a, **k: 1)
        rd.write_queue(["interim"], db=db)

        assert rd.main([]) == 1
        assert rd.read_inflight(db=db) is None
        assert rd.read_queue(db=db) == []

    def test_marker_is_cleared_when_the_run_raises(self, db, monkeypatch):
        def _boom(*a, **k):
            raise RuntimeError("boom")

        monkeypatch.setattr(rd.bc, "run_batch", _boom)
        rd.write_queue(["interim"], db=db)

        with pytest.raises(RuntimeError):
            rd.main([])
        assert rd.read_inflight(db=db) is None

    def test_a_fail_open_gate_does_not_lose_the_taken_job(self, db, monkeypatch):
        """門を開けて通した回も、取り出した仕事を最後まで走らせる（#1518）。

        `run_batch` が門を取り直すと、別のバッチが使用中なら見送りになり、仕事はキューから消えたまま
        走らず `gate_wait` の失敗として起票される。
        """
        from scripts import batch_gate
        real_lock, real_acquire = batch_gate._Lock, batch_gate.acquire
        holder = real_lock(batch_gate.lock_path())
        assert holder.try_acquire()                   # 別のバッチが門を使っている
        opened = []

        def flaky(path):
            opened.append(path)
            if len(opened) == 1:
                raise PermissionError("denied")       # 1 回目だけ開けない
            return real_lock(path)

        monkeypatch.setattr(batch_gate, "_Lock", flaky)
        # 取り直したら待たずに見送りになるようにする（本番の上限 60 分を実際に待たない）
        monkeypatch.setattr(batch_gate, "acquire",
                            lambda *a, **k: real_acquire(*a, **{**k, "wait_max_min": 0}))
        monkeypatch.setattr(rd, "_today", lambda: date(2026, 12, 22))      # 月次とも祝日とも重ならない平日
        monkeypatch.setattr(rd, "apply_schedule", lambda *a, **k: (["interim"], []))
        monkeypatch.setattr(rd, "cycle_planned", lambda *a, **k: (False, None))
        monkeypatch.setattr(rd, "steps_for_many", lambda *a, **k: (
            (rd.Step("job", (sys.executable, "-c", "pass"), why="t"),), {"job": "interim"}))
        seen = {}
        monkeypatch.setattr(rd, "record_footprint", lambda r: seen.setdefault("footprint", dict(r)) and None)
        monkeypatch.setattr(rd, "notify", lambda r, log: seen.setdefault("notify", dict(r)) and None)
        rd.write_queue(["interim"], db=db)
        try:
            assert rd.main([]) == 0
        finally:
            holder.close()
        assert seen == {"footprint": {"job": 0}, "notify": {"job": 0}}, "取り出した仕事が走っていない"
        assert rd.read_queue(db=db) == [] and rd.read_inflight(db=db) is None
        assert batch_gate.held() is None, "終わったのに門を済ませた記録が残っている"

    def test_dry_run_touches_neither_queue_nor_marker(self, db, monkeypatch):
        monkeypatch.setattr(rd.bc, "run_batch", lambda *a, **k: 0)
        rd.write_queue(["interim"], db=db)

        rd.main(["--dry-run"])

        assert rd.read_queue(db=db) == ["interim"], "ドライランがキューを減らした"
        assert rd.read_inflight(db=db) is None

    def test_a_reclaimed_job_becomes_todays_run(self, db, monkeypatch):
        """回収はキューを読む前。戻した仕事がその場で今日の1件になる。"""
        seen = {}

        def _run_batch(spec, steps, hooks, argv):
            seen["steps"] = [s.name for s in steps]
            return 0

        monkeypatch.setattr(rd.bc, "run_batch", _run_batch)
        rd.write_queue(["interim"], db=db)
        db.store[rd.KEY_INFLIGHT] = json.dumps(
            {"job": "tune:macro_dlm", "state": rd._STATE_RUNNING, "requeued": 0, "at": "x"})

        rd.main([])

        assert "tune:macro_dlm" in seen["steps"]
        assert rd.read_queue(db=db) == ["interim"]
        assert rd.read_inflight(db=db) is None

    @pytest.mark.parametrize("state", [rd._STATE_RUNNING, rd._STATE_QUEUED])
    def test_queue_listing_with_a_marker_survives_cp932(self, db, capsys, state):
        """`--queue` は毎セッション叩く。マーカーの行で落ちるとキューが読めなくなる。"""
        rd.write_queue(["interim"], db=db)
        db.store[rd.KEY_INFLIGHT] = json.dumps(
            {"job": "interim", "state": state, "requeued": 1, "at": "x"})

        assert rd.main(["--queue"]) == 0
        capsys.readouterr().out.encode("cp932")

    def test_clear_queue_also_clears_the_marker(self, db, capsys):
        """残すと、消したはずの仕事を次の実走が黙って積み直す。"""
        rd.write_queue(["interim"], db=db)
        db.store[rd.KEY_INFLIGHT] = json.dumps(
            {"job": "interim", "state": rd._STATE_QUEUED, "requeued": 1, "at": "x"})

        rd.main(["--clear-queue"])

        assert rd.read_queue(db=db) == []
        assert rd.read_inflight(db=db) is None


# ── 暦（#681・ADR-0056）──────────────────────────────────────────────────────
# H1（半期）と会社予想の収集は、人が積んだときにしか走らなかった。積み忘れは失敗として
# 現れず、次の提出の波（3月期の H1・提出期限 11/14）を逃しても誰も気づけない。


def _utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def _const(value):
    """`Scheduled.produced` の代役。例外を渡すとそれを送出する。"""
    def read(_db):
        if isinstance(value, Exception):
            raise value
        return value
    return read


def _with_produced(**last):
    """本物の暦の読み手だけを差し替えたもの（日・順序は本物のまま）。"""
    return tuple(replace(s, produced=_const(last.get(s.job))) for s in REAL_SCHEDULE)


@pytest.fixture
def real_schedule(monkeypatch):
    monkeypatch.setattr(rd, "SCHEDULE", REAL_SCHEDULE)
    return REAL_SCHEDULE


class TestScheduleDefinition:
    def test_scheduled_jobs_are_offerable(self):
        for s in REAL_SCHEDULE:
            assert s.job in rd.JOBS, f"暦の {s.job} が JOBS に無い"
            assert rd.JOBS[s.job].measured_min <= rd.JOB_BUDGET_MIN, s.job

    def test_scheduled_jobs_are_not_parallel_sensitive(self):
        """暦は先頭へ割り込ませる。重い計算を割り込ませると、並走の条件を暦が作る。

        期限の日が祝日でもその日に取り出せるのも、これに依存する。
        """
        for s in REAL_SCHEDULE:
            assert rd.JOBS[s.job].parallel_sensitive is False, s.job

    def test_days_exist_in_every_month(self):
        for s in REAL_SCHEDULE:
            assert 1 <= s.day <= 28, s.job

    def test_jobs_are_unique(self):
        jobs = [s.job for s in REAL_SCHEDULE]
        assert len(jobs) == len(set(jobs))

    def test_interim_comes_after_the_filing_deadlines(self):
        """半期報告書の期限は期末+45日。月末期末の12通りのうち11通りが16日より前に来る。

        残る1通り（1月末期末 -> 3/17）は翌月の実走で取る。
        """
        s = next(s for s in REAL_SCHEDULE if s.job == "interim")
        month_ends = [date(2026, m + 1, 1) - timedelta(days=1) for m in range(1, 12)]
        month_ends.append(date(2026, 12, 31))
        before = [e for e in month_ends if (e + timedelta(days=45)).day < s.day]
        assert len(before) == 11

    def test_forecasts_arrive_before_each_trading_review(self):
        """会社予想は、その四半期の決算短信が届いた後、売買の見直しが始まる前に集める（#1548）。

        短信は期末+45日までに出て、無料プランはさらに84日遅れて届く＝見直しの月の 6〜9 日。1日に集めると
        間に合わず、8月の見直しでは半分以上の会社が「予想なし」だった。
        """
        import virtual_portfolio as vp
        from collector_utils import JQUANTS_DISCLOSURE_DELAY_DAYS

        s = next(s for s in REAL_SCHEDULE if s.job == "disclosures")
        for year in (2026, 2027, 2028):
            for month in vp.REVIEW_CALENDAR_MONTHS:
                quarter_end = (date.fromisoformat(vp.add_months(f"{year}-{month:02d}", -4) + "-01")
                               - timedelta(days=1))
                arrives = quarter_end + timedelta(days=45 + JQUANTS_DISCLOSURE_DELAY_DAYS)
                collected = date(year, month, s.day)
                assert arrives <= collected, f"{quarter_end} の決算が届くのは {arrives}"
                while collected.weekday() >= 5:      # 日中枠は平日だけ
                    collected += timedelta(days=1)
                assert collected < vp.review_window(date(year, month, 1))["start"], collected


class TestProducedReaders:
    """暦の「今月ぶんは入ったか」と watchdog の「前進したか」が共有する読み手。"""

    def test_h1_reads_only_h1_rows(self, db, make_fin):
        import collector_interim

        db.add(make_fin(edinet_code="E00001", year=2026, period_end="2026-03-31",
                        created_at=datetime(2026, 9, 20)))
        db.add(make_fin(edinet_code="E00001", year=2026, period_end="2025-09-30",
                        period_type=collector_interim.INTERIM_PERIOD_TYPE,
                        created_at=datetime(2026, 9, 16, 0, 4)))
        db.commit()
        assert rd.h1_created_at(db) == _utc(2026, 9, 16, 0, 4)

    def test_h1_ignores_updates_to_existing_rows(self, db, make_fin):
        """株価の補完などで `updated_at` が進んでも、収集が前進したことにはならない。"""
        db.add(make_fin(edinet_code="E00001", year=2026, period_end="2025-09-30",
                        period_type="H1", created_at=datetime(2026, 8, 1),
                        updated_at=datetime(2026, 9, 20)))
        db.commit()
        assert rd.h1_created_at(db) == _utc(2026, 8, 1)

    def test_empty_tables_read_as_none(self, db):
        assert rd.h1_created_at(db) is None
        assert rd.disclosure_created_at(db) is None

    def test_disclosure_created_at_survives_a_re_fetch(self, db):
        """同じ日を取り直しても進まない（upsert が `created_at` を上書きしない）。"""
        from database import upsert_statement_disclosures

        row = {"disc_no": "1", "edinet_code": "E00001", "disc_date": "2026-06-16"}
        upsert_statement_disclosures(db, [row])
        db.commit()
        first = rd.disclosure_created_at(db)
        upsert_statement_disclosures(db, [{**row, "sales": 1.0}])
        db.commit()
        assert first is not None
        assert rd.disclosure_created_at(db) == first


class TestPlanSchedule:
    @staticmethod
    def _plan(today, queue=(), marks=None, **last):
        calls = []

        def produced_at(s):
            calls.append(s.job)
            return _const(last.get(s.job))(None)

        items, new_marks, notes = rd.plan_schedule(list(queue), marks or {}, today, produced_at)
        return items, new_marks, notes, calls

    def test_not_due_before_the_day(self, real_schedule):
        items, marks, notes, _ = self._plan(date(2026, 10, 15), ["beta"], {"disclosures": "2026-10"})
        assert items == ["beta"]
        assert "interim" not in marks
        assert notes == []

    def test_due_on_the_day_goes_to_the_head(self, real_schedule):
        """先頭へ積む。末尾だと待ちに上限が無く、watchdog の閾値を約束から導けない。"""
        items, marks, _, _ = self._plan(date(2026, 10, 16), ["beta", "gate:max-features"],
                                        {"disclosures": "2026-10"}, interim=_utc(2026, 9, 16))
        assert items == ["interim", "beta", "gate:max-features"]
        assert marks["interim"] == "2026-10"

    def test_forecasts_wait_for_the_16th(self, real_schedule):
        """会社予想は15日には積まず、16日以降の最初の実走で1回だけ積む（#1548）。"""
        done = {"interim": "2027-01"}
        assert self._plan(date(2027, 1, 15), [], done)[0] == []
        items, marks, *_ = self._plan(date(2027, 1, 18), [], done,          # 16日は土曜
                                      disclosures=_utc(2026, 12, 23, 23, 7))
        assert items == ["disclosures"]
        assert self._plan(date(2027, 1, 19), [], marks)[0] == []

    def test_handled_once_a_month(self, real_schedule):
        marks = {"disclosures": "2026-10", "interim": "2026-10"}
        items, _, notes, calls = self._plan(date(2026, 10, 19), ["beta"], marks)
        assert items == ["beta"] and notes == [] and calls == []

    def test_a_late_start_still_catches_up(self, real_schedule):
        """「16日ちょうど」ではなく「16日以降の最初の実走」。土日や休暇を挟んでも取りこぼさない。"""
        items, *_ = self._plan(date(2026, 11, 30), [], {"disclosures": "2026-11"},
                               interim=_utc(2026, 10, 16))
        assert items == ["interim"]

    def test_already_produced_this_month_is_not_queued(self, real_schedule):
        """手で回した月に二重に回さない（2026-09-16 の手動実走の直後にデプロイする形）。"""
        items, marks, notes, _ = self._plan(date(2026, 9, 17), ["oof:split-bias"], {},
                                            disclosures=_utc(2026, 9, 16, 0, 20),
                                            interim=_utc(2026, 9, 16, 0, 4))
        assert items == ["oof:split-bias"]
        assert marks == {"disclosures": "2026-09", "interim": "2026-09"}
        assert len(notes) == 2 and all("積まない" in n for n in notes)

    def test_the_anchor_is_midnight_jst(self, real_schedule):
        """16日 00:30 JST（＝15日 15:30 UTC）に入った行は今月ぶん。UTC の日付で比べると取り違える。"""
        marks = {"disclosures": "2026-10"}
        items, *_ = self._plan(date(2026, 10, 16), [], marks, interim=_utc(2026, 10, 15, 15, 30))
        assert items == []
        items, *_ = self._plan(date(2026, 10, 16), [], marks, interim=_utc(2026, 10, 15, 14, 30))
        assert items == ["interim"]

    def test_already_queued_is_moved_not_duplicated(self, real_schedule):
        items, *_ = self._plan(date(2026, 10, 16), ["beta", "interim"], {"disclosures": "2026-10"},
                               interim=_utc(2026, 9, 16))
        assert items == ["interim", "beta"]

    def test_two_due_jobs_keep_the_schedule_order(self, real_schedule):
        items, *_ = self._plan(date(2026, 10, 16), ["beta"], {})
        assert items == [s.job for s in REAL_SCHEDULE] + ["beta"]

    def test_never_produced_is_queued(self, real_schedule):
        items, *_ = self._plan(date(2026, 10, 16), [], {"interim": "2026-10"})
        assert items == ["disclosures"]

    def test_unmeasurable_falls_to_the_enqueue_side(self, real_schedule):
        """積まない側へ倒すと、次に気づくのは1か月以上先の watchdog になる。収集は冪等。"""
        items, marks, notes, _ = self._plan(date(2026, 10, 16), [], {"disclosures": "2026-10"},
                                            interim=RuntimeError("接続できない"))
        assert items == ["interim"]
        assert marks["interim"] == "2026-10"
        assert any("測れない" in n for n in notes)

    def test_notes_survive_cp932(self, real_schedule):
        """暦の行は `Runner.write` を通る＝print が先に走る。1文字で暦ごと落とさない。"""
        _, _, notes, _ = self._plan(date(2026, 10, 16), [], {},
                                    disclosures=RuntimeError("壊れた — 値"),
                                    interim=_utc(2026, 10, 16))
        assert notes
        for n in notes:
            n.encode("cp932")


class TestApplySchedule:
    @pytest.fixture
    def db(self, fake_db, monkeypatch, real_schedule):
        monkeypatch.setattr(rd, "_session", lambda: fake_db)
        return fake_db

    def test_writes_queue_and_marks(self, db, monkeypatch):
        monkeypatch.setattr(rd, "SCHEDULE", _with_produced())
        rd.write_queue(["beta"], db=db)

        items, notes = rd.apply_schedule(date(2026, 10, 16), db=db)

        assert rd.read_queue(db=db) == items == ["disclosures", "interim", "beta"]
        assert rd.read_schedule_marks(db=db) == {"disclosures": "2026-10", "interim": "2026-10"}
        assert len(notes) == 2

    def test_read_only_writes_nothing(self, db, monkeypatch):
        """`--peek` / `--queue` / ドライランは見せるだけ。書くと見ただけで今月ぶんが消費される。"""
        monkeypatch.setattr(rd, "SCHEDULE", _with_produced())
        rd.write_queue(["beta"], db=db)

        items, _ = rd.apply_schedule(date(2026, 10, 16), db=db, write=False)

        assert items[:2] == ["disclosures", "interim"]
        assert rd.read_queue(db=db) == ["beta"]
        assert rd.KEY_SCHEDULE not in db.store

    def test_a_failed_read_is_rolled_back_before_writing(self, db, monkeypatch):
        """後始末しないと、続くキュー書き込みが失敗した文に巻き込まれる（PostgreSQL）。"""
        rolled = []
        db.rollback = lambda: rolled.append(True)
        monkeypatch.setattr(rd, "SCHEDULE", _with_produced(
            disclosures=RuntimeError("boom"), interim=RuntimeError("boom")))

        rd.apply_schedule(date(2026, 10, 16), db=db)

        assert len(rolled) == 2
        assert rd.read_queue(db=db) == ["disclosures", "interim"]

    def test_corrupt_marks_read_as_empty(self, db):
        """例外にすると、値が1つ壊れただけで日中バッチが起動不能になる。"""
        db.store[rd.KEY_SCHEDULE] = "{壊れている"
        assert rd.read_schedule_marks(db=db) == {}
        db.store[rd.KEY_SCHEDULE] = json.dumps(["not", "a", "dict"])
        assert rd.read_schedule_marks(db=db) == {}


class TestMonthlyOverlap:
    """月次系のバッチ（01:00 起動・16時間の窓）と日中枠（8:00〜）は時間が重なる。

    並走は所要を延ばし、窓と予算を外れさせる（WSL・250 銘柄の macro_beta では答えは変わらなかった・#1388）。
    """

    @pytest.mark.parametrize("mod,ps1", [
        (rm, "install_monthly_task.ps1"),
        (rmb, "install_monthly_beta_task.ps1"),
    ])
    def test_trigger_matches_the_installer(self, mod, ps1):
        """書き写した起動日がずれると、重なる日を見送らず重ならない日を見送る。"""
        text = (ROOT / "scripts" / ps1).read_text(encoding="utf-8-sig")
        day = re.search(r"\[int\]\$Day\s*=\s*(\d+)", text)
        time = re.search(r'\[string\]\$Time\s*=\s*"([^"]+)"', text)
        assert day and time, f"{ps1} から既定の -Day / -Time を読めない（書式が変わった）"
        assert mod.TRIGGER_DAY == int(day.group(1))
        assert mod.TRIGGER_TIME == time.group(1)

    def test_daytime_trigger_matches_the_installer(self):
        text = (ROOT / "scripts" / "install_daytime_task.ps1").read_text(encoding="utf-8-sig")
        m = re.search(r'\[string\]\$Time\s*=\s*"([^"]+)"', text)
        assert m, "install_daytime_task.ps1 から既定の -Time を読めない（書式が変わった）"
        assert m.group(1) == rd.TRIGGER_TIME

    def test_every_monthly_batch_is_considered(self):
        """月次系のバッチを足したらここへ。忘れると、その日に重い計算が並走する。"""
        monthly = {w.key_run for w in batch_freshness.WATCHED if w.cadence_h >= 28 * 24}
        assert {m.KEY_LAST_RUN for m in rd.MONTHLY_BATCHES} == monthly

    def test_the_days_are_derived_from_the_promises(self):
        assert rd.monthly_overlap_days() == frozenset({1, 2})

    def test_a_batch_that_ends_before_the_slot_does_not_block(self, monkeypatch):
        monkeypatch.setattr(rmb, "WINDOW_MIN", 6 * 60)       # 01:00〜07:00
        assert 2 not in rd.monthly_overlap_days()

    def test_a_window_crossing_midnight_blocks_the_next_day(self, monkeypatch):
        monkeypatch.setattr(rmb, "TRIGGER_TIME", "20:00")    # 翌日 12:00 まで
        days = rd.monthly_overlap_days()
        assert 3 in days and 2 not in days

    def test_other_days_take_the_head(self):
        assert rd.select_job(["beta", "interim"], QUIET_DAY) == ("beta", None)

    def test_the_third_is_an_ordinary_day(self):
        """3日は M-1 の専用タスクがあった日。月次本体へ戻したので（#1514）、平日なら重い計算に使える。"""
        third = date(2027, 2, 3)                             # 水曜・祝日でない
        assert third.weekday() < 5 and not rd.is_holiday(third)
        assert rd.select_job(["beta", "interim"], third) == ("beta", None)

    @pytest.mark.parametrize("day", [1, 2])
    def test_monthly_days_skip_sensitive_jobs(self, day):
        key, why = rd.select_job(["beta", "tune:macro_dlm", "interim", "disclosures"],
                                 date(2026, 10, day))
        assert key == "interim"
        assert why and "interim" in why
        why.encode("cp932")

    def test_a_collection_head_needs_no_note(self):
        assert rd.select_job(["interim", "beta"], date(2026, 10, 1)) == ("interim", None)

    def test_nothing_runnable_is_none_with_a_reason(self):
        key, why = rd.select_job(["beta"], date(2026, 10, 2))
        assert key is None and why
        why.encode("cp932")

    def test_unknown_jobs_are_not_taken_on_monthly_days(self):
        """判断材料が無い名前は敏感側に倒す（`--peek` と同じ方針）。"""
        assert rd.select_job(["vanished", "interim"], date(2026, 10, 1))[0] == "interim"
        assert rd.select_job(["vanished"], date(2026, 10, 1))[0] is None

    def test_empty_queue(self):
        assert rd.select_job([], date(2026, 10, 1)) == (None, None)


class TestHolidays:
    """祝日・年末年始は並走に敏感な仕事を取り出さない（#684）。

    トリガは月〜金の固定で祝日を知らない。見送りを忘れても値はもっともらしいまま出るので、
    失敗としては現れない。
    """

    SILVER_WEEK = (date(2026, 9, 21), date(2026, 9, 22), date(2026, 9, 23))

    @pytest.mark.parametrize("day", SILVER_WEEK)
    def test_the_2026_silver_week_is_a_holiday(self, day):
        assert rd.is_holiday(day) is True

    @pytest.mark.parametrize("day", [date(2026, 9, 24), date(2026, 12, 28), date(2027, 1, 4)])
    def test_ordinary_weekdays_are_not(self, day):
        assert rd.is_holiday(day) is False

    @pytest.mark.parametrize("day", [date(2026, 12, 29), date(2026, 12, 31),
                                     date(2027, 1, 2), date(2027, 1, 3)])
    def test_the_year_end_break_counts(self, day):
        assert rd.is_holiday(day) is True

    def test_a_year_outside_the_table_is_unknown(self):
        assert rd.is_holiday(date(2030, 5, 6)) is None

    def test_the_quiet_day_used_by_other_tests_is_not_a_holiday(self):
        """既定の「今日」が祝日だと、他のテストが黙って見送りの経路を通る。"""
        assert rd.is_holiday(QUIET_DAY) is False

    def test_the_table_is_well_formed(self):
        for year, days in rd.HOLIDAYS.items():
            assert all(d.year == year for d in days), f"{year} 年の表に別の年が混ざっている"
            assert list(days) == sorted(set(days)), f"{year} 年の表が昇順・重複なしでない"

    def test_the_table_covers_next_year_from_october(self):
        """**実行日に依存する（意図して）。** 内閣府は翌年分を毎年2月に公表するので、
        10月になっても翌年が無いのは足し忘れ。表が切れると祝日の見送りが黙って外れる。"""
        today = date.today()
        need = today.year + (1 if today.month >= 10 else 0)
        assert need in rd.HOLIDAYS, (
            f"run_daytime.HOLIDAYS に {need} 年が無い。"
            "https://www8.cao.go.jp/chosei/shukujitsu/gaiyou.html から足すこと")

    def test_a_holiday_skips_sensitive_jobs_but_takes_collection(self):
        key, why = rd.select_job(["beta", "gate:macro", "interim"], date(2026, 9, 21))
        assert key == "interim"
        assert why and "祝日" in why and "interim" in why
        why.encode("cp932")

    def test_nothing_runnable_on_a_holiday_waits_for_a_weekday(self):
        key, why = rd.select_job(["beta"], date(2026, 9, 22))
        assert key is None
        assert why and "次の平日" in why
        why.encode("cp932")

    def test_the_override_lifts_the_holiday(self):
        assert rd.select_job(["beta", "interim"], date(2026, 9, 21), True) == ("beta", None)

    def test_the_override_does_not_lift_a_monthly_day(self):
        """2027-01-01 は元日で、かつ月次の起動日。月次は人の有無と関係が無い。"""
        day = date(2027, 1, 1)
        assert rd.blocked_by(day, holiday_override=True) == "monthly"
        assert rd.select_job(["beta"], day, True)[0] is None

    def test_a_weekday_is_unchanged(self):
        assert rd.blocked_by(date(2026, 9, 24)) is None
        assert rd.select_job(["beta", "interim"], date(2026, 9, 24)) == ("beta", None)

    def test_outside_the_table_does_not_block_but_says_so(self):
        day = date(2030, 5, 6)
        assert rd.blocked_by(day) is None
        note = rd.holiday_table_note(day)
        assert note and "2030" in note
        note.encode("cp932")
        assert rd.holiday_table_note(QUIET_DAY) is None

    def test_the_override_is_only_valid_on_its_day(self, fake_db):
        today = date(2026, 9, 21)
        assert rd.read_holiday_override(today, db=fake_db) is False
        rd.write_holiday_override(today, db=fake_db)
        assert rd.read_holiday_override(today, db=fake_db) is True
        assert rd.read_holiday_override(date(2026, 9, 22), db=fake_db) is False

    @pytest.mark.parametrize("raw", ["", "garbage", "2026-09-21T00:00:00", None])
    def test_a_broken_override_reads_as_absent(self, fake_db, raw):
        fake_db.store[rd.KEY_HOLIDAY_OVERRIDE] = raw
        assert rd.read_holiday_override(date(2026, 9, 21), db=fake_db) is False


class TestCalendarInMain:
    """実走・ドライラン・`--peek`・`--queue` が同じ暦と同じ選び方を使う。"""

    @pytest.fixture
    def db(self, fake_db, monkeypatch, tmp_path):
        monkeypatch.setattr(rd, "_session", lambda: fake_db)
        monkeypatch.setattr(rd, "log_path", lambda *a, **k: tmp_path / "daytime.log")
        self.log = tmp_path / "daytime.log"
        self.footprints = []
        monkeypatch.setattr(rd, "record_footprint", lambda results: self.footprints.append(results))
        self.ran = []

        def _run_batch(spec, steps, hooks, argv):
            self.ran.append([s.name for s in steps])
            return 0

        monkeypatch.setattr(rd.bc, "run_batch", _run_batch)
        return fake_db

    @staticmethod
    def _on(monkeypatch, day, **last):
        monkeypatch.setattr(rd, "_today", lambda: day)
        monkeypatch.setattr(rd, "SCHEDULE", _with_produced(**last))

    @staticmethod
    def _settled(day):
        """暦が何もしない月（どの仕事も今月ぶんが入っている）。"""
        return {s.job: _utc(day.year, day.month, s.day, 0, 0) for s in REAL_SCHEDULE}

    def test_a_monthly_day_leaves_sensitive_jobs_queued(self, db, monkeypatch):
        day = date(2026, 10, 2)
        self._on(monkeypatch, day, **self._settled(day))
        rd.write_queue(["beta"], db=db)

        assert rd.main([]) == 0

        assert self.ran == []
        assert rd.read_queue(db=db) == ["beta"], "見送った仕事がキューから消えた"
        assert self.footprints == [{}], "見送った日にも足跡は残す（起動しなかった、と区別する）"
        assert rd.read_inflight(db=db) is None
        assert "[calendar]" in self.log.read_text(encoding="utf-8")

    def test_a_monthly_day_runs_collection_from_the_middle(self, db, monkeypatch):
        day = date(2026, 10, 2)
        self._on(monkeypatch, day, **self._settled(day))
        rd.write_queue(["beta", "interim"], db=db)

        rd.main([])

        assert self.ran == [["collect_interim"]]
        assert rd.read_queue(db=db) == ["beta"]

    def test_a_holiday_leaves_sensitive_jobs_queued(self, db, monkeypatch):
        day = date(2026, 9, 21)
        self._on(monkeypatch, day, **self._settled(day))
        rd.write_queue(["gate:max-features", "gate:macro"], db=db)

        assert rd.main([]) == 0

        assert self.ran == []
        assert rd.read_queue(db=db) == ["gate:max-features", "gate:macro"]
        assert self.footprints == [{}]
        assert "祝日" in self.log.read_text(encoding="utf-8")

    def test_allow_holiday_lets_todays_run_take_the_head(self, db, monkeypatch, capsys):
        day = date(2026, 9, 21)
        self._on(monkeypatch, day, **self._settled(day))
        rd.write_queue(["gate:macro"], db=db)

        assert rd.main(["--allow-holiday"]) == 0
        assert db.store[rd.KEY_HOLIDAY_OVERRIDE] == "2026-09-21"
        capsys.readouterr().out.encode("cp932")
        rd.main([])

        assert self.ran == [["deps_smoke", "gate_macro"]]
        assert rd.read_queue(db=db) == []

    def test_yesterdays_override_does_not_carry_over(self, db, monkeypatch):
        day = date(2026, 9, 22)
        self._on(monkeypatch, day, **self._settled(day))
        db.store[rd.KEY_HOLIDAY_OVERRIDE] = "2026-09-21"
        rd.write_queue(["beta"], db=db)

        rd.main([])

        assert self.ran == []
        assert rd.read_queue(db=db) == ["beta"]

    def test_a_year_outside_the_table_is_logged(self, db, monkeypatch):
        day = date(2030, 5, 7)
        self._on(monkeypatch, day, **self._settled(day))
        rd.write_queue(["gate:macro"], db=db)

        rd.main([])

        assert self.ran == [["deps_smoke", "gate_macro"]], "表が切れた年に見送る側へ倒すとキューが止まる"
        assert "2030" in self.log.read_text(encoding="utf-8")

    def test_the_scheduled_job_is_todays_run(self, db, monkeypatch):
        self._on(monkeypatch, date(2026, 10, 16),
                 disclosures=_utc(2026, 10, 1, 0, 0), interim=_utc(2026, 9, 16, 0, 4))
        rd.write_queue(["oof:split-bias"], db=db)

        rd.main([])

        # 暦が積んだ `disclosures`(14.1分) と `interim`(64.6分) の後ろに `oof:split-bias`(8.6分) が入る余地が
        # あるので、同じ窓で続けて回る（#707）。暦は「先頭へ積む」だけで、件数には関与しない。
        # 収集は確認の除外だが `oof:split-bias` は M-2 を回すので、Windows の確認が先頭に付く（#1371）。
        assert self.ran == [["deps_smoke", "collect_disclosures", "collect_interim", "oof_split_bias"]]
        assert rd.read_queue(db=db) == []
        assert rd.read_schedule_marks(db=db) == {"disclosures": "2026-10", "interim": "2026-10"}
        log = self.log.read_text(encoding="utf-8")
        assert "[schedule] disclosures" in log and "[schedule] interim" in log

    def test_the_scheduled_job_goes_ahead_of_a_reclaimed_job(self, db, monkeypatch):
        self._on(monkeypatch, date(2026, 10, 16),
                 disclosures=_utc(2026, 10, 1, 0, 0), interim=_utc(2026, 9, 16, 0, 4))
        rd.write_queue(["gate:max-features"], db=db)
        db.store[rd.KEY_INFLIGHT] = json.dumps(
            {"job": "beta", "state": rd._STATE_RUNNING, "requeued": 0, "at": "x"})

        rd.main([])

        assert self.ran == [["collect_disclosures", "collect_interim"]]
        assert rd.read_queue(db=db) == ["beta", "gate:max-features"]

    def test_the_first_run_after_deploy_does_not_rerun_september(self, db, monkeypatch):
        """2026-09-16 に手で回した直後の形。暦は印だけ付け、キューの先頭がそのまま走る。"""
        self._on(monkeypatch, date(2026, 9, 17),
                 disclosures=_utc(2026, 9, 16, 0, 20), interim=_utc(2026, 9, 16, 0, 4))
        rd.write_queue(["oof:split-bias", "gate:max-features"], db=db)

        rd.main([])

        # どちらも短い（8.6分 / 20.1分）ので同じ窓に収まる（#707）。
        assert self.ran == [["deps_smoke", "oof_split_bias", "gate_max_features"]]
        assert rd.read_queue(db=db) == []
        assert rd.read_schedule_marks(db=db) == {"disclosures": "2026-09", "interim": "2026-09"}

    def test_dry_run_writes_neither_queue_marks_nor_footprint(self, db, monkeypatch, capsys):
        self._on(monkeypatch, date(2026, 10, 16))
        rd.write_queue(["beta"], db=db)

        rd.main(["--dry-run"])

        # 暦が `disclosures` と `interim` を積み、`beta`(419分) は窓に入らず残る。
        assert self.ran == [["collect_disclosures", "collect_interim"]], (
            "ドライランが実走と違う並びを見せている")
        assert rd.read_queue(db=db) == ["beta"]
        assert rd.KEY_SCHEDULE not in db.store
        assert self.footprints == []
        assert "[schedule]" in capsys.readouterr().out

    def test_dry_run_on_an_empty_queue_does_not_crash(self, db, monkeypatch):
        day = date(2026, 10, 20)
        self._on(monkeypatch, day, **self._settled(day))

        assert rd.main(["--dry-run"]) == 0
        assert self.footprints == [], "ドライランが足跡を書いた"

    def _peek(self, capsys):
        assert rd.main(["--peek"]) == 0
        line = next(ln for ln in capsys.readouterr().out.splitlines()
                    if ln.lstrip().startswith("{"))
        return json.loads(line)

    def test_peek_shows_the_scheduled_job(self, db, monkeypatch, capsys):
        self._on(monkeypatch, date(2026, 10, 16),
                 disclosures=_utc(2026, 10, 1, 0, 0), interim=_utc(2026, 9, 16, 0, 4))
        rd.write_queue(["beta"], db=db)

        got = self._peek(capsys)

        assert got["keys"] == ["disclosures", "interim"] and got["sensitive"] is False
        assert got["remaining"] == 3 and got["blocked"] is False
        assert rd.read_queue(db=db) == ["beta"], "peek がキューを書き換えた"
        assert rd.KEY_SCHEDULE not in db.store, "peek が暦の印を書いた"

    def test_peek_reports_a_blocked_day(self, db, monkeypatch, capsys):
        day = date(2026, 10, 2)
        self._on(monkeypatch, day, **self._settled(day))
        rd.write_queue(["beta"], db=db)

        got = self._peek(capsys)

        assert got["key"] is None and got["blocked"] is True and got["remaining"] == 1
        assert got["blocked_by"] == "monthly" and got["holiday_skip"] is False

    def test_peek_reports_a_holiday(self, db, monkeypatch, capsys):
        """`-Now -Force` はこれを見て解除印を書く。月次と区別できないと外してはいけない方を外す。"""
        day = date(2026, 9, 23)
        self._on(monkeypatch, day, **self._settled(day))
        rd.write_queue(["beta"], db=db)

        got = self._peek(capsys)

        assert got["key"] is None and got["blocked"] is True
        assert got["blocked_by"] == "holiday" and got["holiday_skip"] is True

        db.store[rd.KEY_HOLIDAY_OVERRIDE] = day.isoformat()
        got = self._peek(capsys)
        assert got["key"] == "beta" and got["blocked"] is False
        assert got["blocked_by"] is None and got["holiday_skip"] is False

    def test_peek_on_a_holiday_with_collection_still_flags_the_skip(self, db, monkeypatch, capsys):
        day = date(2026, 9, 21)
        self._on(monkeypatch, day, **self._settled(day))
        rd.write_queue(["beta", "interim"], db=db)

        got = self._peek(capsys)

        assert got["key"] == "interim" and got["blocked"] is False
        assert got["holiday_skip"] is True, "-Force でも先頭の beta に届かなくなる"

    def test_queue_listing_shows_a_holiday(self, db, monkeypatch, capsys):
        day = date(2026, 9, 21)
        self._on(monkeypatch, day, **self._settled(day))
        rd.write_queue(["beta"], db=db)

        assert rd.main(["--queue"]) == 0

        out = capsys.readouterr().out
        assert "祝日" in out
        out.encode("cp932")

    def test_queue_listing_shows_the_calendar(self, db, monkeypatch, capsys):
        """セッション開始時に必ず見る画面。次の実走で何が積まれ、何が見送られるかを出す。"""
        self._on(monkeypatch, date(2026, 10, 2))
        rd.write_queue(["beta"], db=db)

        assert rd.main(["--queue"]) == 0

        out = capsys.readouterr().out
        assert "[schedule]" in out and "[calendar]" in out
        out.encode("cp932")
        assert rd.read_queue(db=db) == ["beta"]
        assert rd.KEY_SCHEDULE not in db.store


# ── 引数はキューに触る前に解析する（#692）──────────────────────────────────
# 以前は `"--x" in args` の手書き判定のあと、実走経路の最後（`bc.run_batch` の中）で
# 初めて解析していた。`--help` は `take` の後で `SystemExit(0)` になり、キュー先頭の仕事が
# 黙って消えた（ヘルプが出て exit 0。in-flight マーカーも `finally` で消えるので #639 の
# 回収にも引っかからない）。2026-09-18 に実際に踏んだ。


class TestArgumentsAreParsedBeforeTheQueue:
    LAUNCHER = ROOT / "run_daytime.ps1"

    @pytest.fixture
    def db(self, fake_db, monkeypatch, tmp_path):
        monkeypatch.setattr(rd, "_session", lambda: fake_db)
        self.log = tmp_path / "daytime.log"
        monkeypatch.setattr(rd, "log_path", lambda *a, **k: self.log)
        self.footprints = []
        monkeypatch.setattr(rd, "record_footprint", lambda results: self.footprints.append(results))
        self.ran = []

        def _run_batch(spec, steps, hooks, argv):
            self.ran.append([s.name for s in steps])
            return 0

        monkeypatch.setattr(rd.bc, "run_batch", _run_batch)
        return fake_db

    def _loaded(self, db, monkeypatch):
        """触られたら必ず跡が残る状態: 暦が積む日・回収すべきマーカー・キューに仕事。"""
        monkeypatch.setattr(rd, "_today", lambda: date(2026, 10, 16))
        monkeypatch.setattr(rd, "SCHEDULE", _with_produced())      # 成果物なし＝両方積む日
        rd.write_queue(["gate:macro"], db=db)
        db.store[rd.KEY_INFLIGHT] = json.dumps(
            {"job": "beta", "state": rd._STATE_RUNNING, "requeued": 0, "at": "x"})
        return dict(db.store)

    def _untouched(self, db, before):
        assert db.store == before, "キュー・暦の印・in-flight マーカーのどれかが書き換わった"
        assert self.ran == [], "バッチが起動した"
        assert self.footprints == [], "足跡を書いた"
        assert not self.log.exists(), "ログへ書いた"

    @pytest.mark.parametrize("argv,code", [
        (["--help"], 0),
        (["-h"], 0),
        (["--no-such-flag"], 2),
        (["--dry-run", "--typo"], 2),
        (["--steps"], 2),                      # 値の欠落
        (["--enqueue"], 2),
    ])
    def test_help_and_bad_arguments_touch_nothing(self, db, monkeypatch, capsys, argv, code):
        before = self._loaded(db, monkeypatch)

        with pytest.raises(SystemExit) as e:
            rd.main(argv)

        assert e.value.code == code
        self._untouched(db, before)
        captured = capsys.readouterr()
        (captured.out + captured.err).encode("cp932")

    def test_help_lists_the_queue_operations(self, db, monkeypatch, capsys):
        with pytest.raises(SystemExit):
            rd.main(["--help"])
        out = capsys.readouterr().out
        for flag in ("--queue", "--peek", "--allow-holiday", "--clear-queue", "--enqueue",
                     "--steps", "--dry-run", "--no-issue"):
            assert flag in out, f"ヘルプに {flag} が無い"

    def test_two_queue_operations_are_rejected_not_resolved_silently(self, db, monkeypatch):
        """以前は先に判定した `--queue` が黙って勝った。`--clear-queue` を含むので止める側へ倒す。"""
        before = self._loaded(db, monkeypatch)

        with pytest.raises(SystemExit) as e:
            rd.main(["--queue", "--clear-queue"])

        assert e.value.code == 2
        self._untouched(db, before)

    def test_an_unknown_step_is_rejected_before_the_job_is_taken(self, db, monkeypatch):
        """`--steps` の検証は取り出す1件が決まってからでないとできないが、`take` の前に置く。"""
        monkeypatch.setattr(rd, "_today", lambda: QUIET_DAY)
        monkeypatch.setattr(rd, "SCHEDULE", _with_produced())      # 期限の前の日＝何も積まない
        rd.write_queue(["gate:macro"], db=db)

        with pytest.raises(SystemExit):
            rd.main(["--steps", "no_such_step"])

        assert rd.read_queue(db=db) == ["gate:macro"], "打ち間違いの --steps で仕事が消えた"
        assert rd.read_inflight(db=db) is None
        assert self.ran == []

    def test_a_known_step_still_runs(self, db, monkeypatch):
        monkeypatch.setattr(rd, "_today", lambda: QUIET_DAY)
        monkeypatch.setattr(rd, "SCHEDULE", _with_produced())      # 期限の前の日＝何も積まない
        rd.write_queue(["gate:macro"], db=db)

        assert rd.main(["--steps", "gate_macro", "--no-issue"]) == 0

        # `run_batch` へは全ステップを渡し、`--steps` の絞り込みはその中で行う（確認も渡る・#1371）
        assert self.ran == [["deps_smoke", "gate_macro"]]
        assert rd.read_queue(db=db) == []

    def test_enqueue_splits_on_commas(self, db):
        assert rd.main(["--enqueue", "beta,gate:ttm"]) == 0
        assert rd.read_queue(db=db) == ["beta", "gate:ttm"]

    def test_enqueue_with_no_names_is_refused(self, db):
        with pytest.raises(SystemExit) as e:
            rd.main(["--enqueue", ","])
        assert "--enqueue" in str(e.value.code)
        assert rd.read_queue(db=db) == []

    def test_every_flag_the_launcher_passes_is_known(self):
        """ps1 が渡す引数をパーサが知らないと、今後は exit 2 で止まる（黙って実走へは進まない）。"""
        text = self.LAUNCHER.read_text(encoding="utf-8-sig")
        passed = set(re.findall(r'"(--[a-z][a-z-]*)"', text))
        assert passed, "run_daytime.ps1 から引数を読めない（書式が変わった）"
        known = {s for a in rd.build_parser()._actions for s in a.option_strings}
        assert passed <= known, f"パーサが知らない引数: {sorted(passed - known)}"


class TestHowManyJobsFitTheWindow:
    """1回の実走で**窓に収まるだけ**取り出す（#707・ADR-0060）。

    守っているのは「重い計算の裏で別の作業を並走させない」ことであって件数ではない——
    同じ窓の中で順番に回すのは並走ではない。1日1件だった頃、合計44分の3件
    （`gate:macro` 7分 / `gate:ttm` 30分 / `gate:demean` 7分）が 445分の窓を3日ぶん
    食い潰していた。しかもこの3つは同じデータ世代で並べてから判断する設計（#615・#424）
    なので、別々の日に出ても揃うまで判断できない。
    """

    DAY = QUIET_DAY

    def _pick(self, queue):
        keys, _ = rd.select_jobs(queue, self.DAY)
        return keys

    def test_the_head_is_always_taken_even_if_it_fills_the_window(self):
        """先頭は無条件。余裕の規則を当てると、窓いっぱいの仕事が自分で自分を弾く。"""
        assert rd.JOBS["bench:rhat-scale"].measured_min * rd.JOB_HEADROOM > rd.JOB_BUDGET_MIN
        assert self._pick(["bench:rhat-scale", "gate:macro"]) == ["bench:rhat-scale"]

    def test_a_window_filling_head_gets_the_whole_budget(self):
        """1件だけの日は現行と完全に同じ＝退行していない。"""
        steps, _ = rd.steps_for_many("py", ["bench:rhat-scale"])
        job = next(s for s in steps if s.name == "bench_rhat_scale")
        assert job.budget_min == rd.JOB_BUDGET_MIN

    def test_todays_short_queue_runs_three_in_one_window(self):
        """2026-09-20 のキューの形。4件目（440分）で打ち切る。"""
        queue = ["gate:macro", "gate:ttm", "gate:demean", "bench:rhat-scale"]
        assert self._pick(queue) == ["gate:macro", "gate:ttm", "gate:demean"]

    def test_budgets_are_the_window_split_evenly_not_the_measurement(self):
        keys = ["gate:macro", "gate:ttm", "gate:demean"]
        steps, owner = rd.steps_for_many("py", keys)
        budgets = {owner[s.name]: s.budget_min for s in steps if s.name in owner}
        assert set(budgets) == set(keys)
        assert all(b == pytest.approx(rd.JOB_BUDGET_MIN / 3) for b in budgets.values()), (
            "予算が所要の按分になっている（パネルは毎晩伸びるので実測から逆算しない）")

    @pytest.mark.parametrize("queue", [
        ["gate:macro"],
        ["bench:rhat-scale"],
        ["gate:macro", "gate:ttm", "gate:demean", "bench:rhat-scale"],
        ["wf:preset-weights"] * 6,
        ["disclosures", "interim", "beta"],
        list(rd.JOBS),
    ])
    def test_sigma_budget_always_fits_the_window(self, queue):
        """件数が何件でも Σ予算 + マージン <= 窓（`window_problem` の不変条件）。"""
        keys, _ = rd.select_jobs(queue, self.DAY)
        steps, _ = rd.steps_for_many(sys.executable, keys)
        assert bc.window_problem(steps, rd.WINDOW_MIN) is None

    def test_the_same_job_is_not_taken_twice_in_one_day(self):
        """ステップ名は results 辞書のキー。重複すると結果が片方に潰れる。"""
        assert self._pick(["gate:macro", "gate:macro", "gate:ttm"]) == ["gate:macro"]

    def test_a_job_that_lost_its_definition_is_taken_alone_and_fails_loudly(self):
        assert self._pick(["gone", "gate:macro"]) == ["gone"]
        steps, _ = rd.steps_for_many("py", ["gone"])
        assert [s.name for s in steps] == ["unknown:gone"]

    def test_the_dependency_smoke_is_added_once_for_the_whole_run(self):
        steps, _ = rd.steps_for_many("py", ["beta", "bench:rhat-scale", "gate:macro"])
        assert [s.name for s in steps].count(rd.DEPS_SMOKE_WSL) == 1
        steps, _ = rd.steps_for_many("py", ["gate:macro", "gate:ttm", "gate:demean"])
        assert [s.name for s in steps].count("deps_smoke") == 1

    def test_the_smoke_is_absent_when_nothing_needs_it(self):
        """除外の仕事（xgboost を読まない）だけの日は確認を付けない（#789 の誤報を作らない・#1371）。"""
        steps, _ = rd.steps_for_many("py", ["disclosures", "interim"])
        assert not {"deps_smoke", rd.DEPS_SMOKE_WSL} & {s.name for s in steps}

    def test_an_empty_queue_picks_nothing(self):
        assert self._pick([]) == []

    def test_the_headroom_is_a_promise_not_a_derived_measurement(self):
        """余裕は「所要が倍に伸びても切られない」という約束。実測からの逆算ではない。"""
        assert rd.JOB_HEADROOM == 2.0
        assert rd.budget_share(1) == rd.JOB_BUDGET_MIN
        assert rd.budget_share(4) == rd.JOB_BUDGET_MIN / 4

    def test_a_blocked_day_collects_several_insensitive_jobs(self):
        """祝日は敏感な仕事だけを読み飛ばし、残りは同じ規則で集める（#684 の複数件版）。"""
        holiday = date(2026, 9, 21)
        keys, why = rd.select_jobs(
            ["beta", "interim", "gate:macro", "disclosures"], holiday)
        assert keys == ["interim", "disclosures"]
        assert why and "飛ばして" in why

    def test_a_blocked_day_with_only_sensitive_jobs_takes_nothing(self):
        holiday = date(2026, 9, 21)
        keys, why = rd.select_jobs(["beta", "gate:macro"], holiday)
        assert keys == []
        assert why and "取り出さない" in why

    def test_select_job_still_answers_with_the_head(self):
        """既存の読み手のための包み。先頭が一致することを縛る。"""
        queue = ["gate:macro", "gate:ttm"]
        assert rd.select_job(queue, self.DAY)[0] == rd.select_jobs(queue, self.DAY)[0][0]


class TestInflightHoldsEveryUnfinishedJob:
    """複数件を取り出す日は、**まだ走っていない仕事をキューから失わない**（#707・#639）。

    件数を増やすと、3件目の途中で OS ごと消えたときに 1〜3件目すべてがキューから消える
    経路ができる。#639 が塞いだ穴と同じ形で、失敗としては現れない。
    """

    @pytest.fixture
    def db(self, fake_db, monkeypatch):
        monkeypatch.setattr(rd, "_session", lambda: fake_db)
        return fake_db

    def test_a_legacy_single_job_marker_is_still_readable(self, db):
        """複数件へ広げた回のデプロイで、前夜の中断を取り落とさない。"""
        db.store[rd.KEY_INFLIGHT] = json.dumps({"job": "beta", "state": rd._STATE_RUNNING})
        assert rd.inflight_jobs(rd.read_inflight(db=db)) == ["beta"]

    def test_every_unfinished_job_goes_back_in_order(self, db):
        rd.write_queue(["disclosures"], db=db)
        rd.write_inflight(["gate:ttm", "gate:demean"], rd._STATE_RUNNING, 0, db=db)

        rd.reclaim_inflight(db=db)

        assert rd.read_queue(db=db) == ["gate:ttm", "gate:demean", "disclosures"]
        assert rd.inflight_jobs(rd.read_inflight(db=db)) == ["gate:ttm", "gate:demean"]

    def test_a_finished_job_is_not_reclaimed(self, db):
        """マーカーは1件終わるごとに縮む。完了済みまで巻き戻すと計算を捨てる。"""
        rd.write_inflight(["gate:demean"], rd._STATE_RUNNING, 0, db=db)   # 1件目は済み

        rd.reclaim_inflight(db=db)

        assert rd.read_queue(db=db) == ["gate:demean"]

    def test_a_missing_definition_is_dropped_but_the_rest_comes_back(self, db):
        rd.write_inflight(["gone", "gate:macro"], rd._STATE_RUNNING, 0, db=db)

        lines = rd.reclaim_inflight(db=db)

        assert rd.read_queue(db=db) == ["gate:macro"]
        assert any("JOBS に無い" in ln for ln in lines)

    def test_a_duplicate_in_the_queue_is_offset_only_once(self, db):
        """同じ名前をわざと複数積む運用（bench:rhat-scale ×3）で、残りの回まで消さない。"""
        rd.write_queue(["bench:rhat-scale", "bench:rhat-scale"], db=db)
        rd.write_inflight(["bench:rhat-scale"], rd._STATE_RUNNING, 0, db=db)

        lines = rd.reclaim_inflight(db=db)

        assert rd.read_queue(db=db) == ["bench:rhat-scale"] * 2
        assert any("相殺" in ln for ln in lines), "黙って1つ減らしている"

    def test_the_requeue_cap_is_counted_from_the_head(self, db):
        rd.write_inflight(["gate:ttm", "gate:demean"], rd._STATE_RUNNING, 0, db=db)
        rd.reclaim_inflight(db=db)

        assert rd.carried_requeue("gate:ttm", db=db) == 1
        assert rd.carried_requeue("gate:demean", db=db) == 0

    def test_every_message_survives_cp932(self, db):
        rd.write_queue(["bench:rhat-scale"], db=db)
        rd.write_inflight(["bench:rhat-scale", "gone"], rd._STATE_RUNNING, 0, db=db)
        for line in rd.reclaim_inflight(db=db):
            line.encode("cp932")


class TestMultiJobLifecycleInMain:
    """実走経路で、取り出した件数ぶんが take され、終わるごとにマーカーが縮む。"""

    @pytest.fixture
    def db(self, fake_db, monkeypatch, tmp_path):
        monkeypatch.setattr(rd, "_session", lambda: fake_db)
        monkeypatch.setattr(rd, "log_path", lambda *a, **k: tmp_path / "daytime.log")
        monkeypatch.setattr(rd, "record_footprint", lambda results: None)
        return fake_db

    def test_the_marker_shrinks_as_steps_finish(self, db, monkeypatch):
        seen = []

        def _run_batch(spec, steps, hooks, argv):
            for step in steps:
                seen.append(rd.inflight_jobs(rd.read_inflight(db=db)))
                hooks.on_step_done(step, 0)
            seen.append(rd.inflight_jobs(rd.read_inflight(db=db)))
            return 0

        monkeypatch.setattr(rd.bc, "run_batch", _run_batch)
        rd.write_queue(["gate:macro", "gate:ttm", "gate:demean"], db=db)
        rd.main([])

        assert seen == [
            ["gate:macro", "gate:ttm", "gate:demean"],
            ["gate:macro", "gate:ttm", "gate:demean"],   # 確認（deps_smoke・#1371）は仕事ではないので縮めない
            ["gate:ttm", "gate:demean"],
            ["gate:demean"],
            [],
        ]
        assert rd.read_inflight(db=db) is None

    def test_an_interruption_midway_returns_only_what_did_not_run(self, db, monkeypatch):
        """2件目で OS ごと消えた形。1件目は完了しているので戻さない。

        本物の中断は Python ごと消えるので `finally` が走らない。ここでは死んだ瞬間の
        マーカーを控えておき、`finally` が消したあとに書き戻して回収を測る。
        """
        died = {}

        def _run_batch(spec, steps, hooks, argv):
            for step in steps[:2]:                    # 確認（deps_smoke・#1371）と 1件目は終わった
                hooks.on_step_done(step, 0)
            assert steps[0].name == "deps_smoke"
            died["mark"] = db.store[rd.KEY_INFLIGHT]  # 2件目の途中で OS ごと消える
            raise KeyboardInterrupt

        monkeypatch.setattr(rd.bc, "run_batch", _run_batch)
        rd.write_queue(["gate:macro", "gate:ttm", "gate:demean"], db=db)
        with pytest.raises(KeyboardInterrupt):
            rd.main([])
        assert rd.read_queue(db=db) == [], "3件とも take されている"

        db.store[rd.KEY_INFLIGHT] = died["mark"]      # 消える直前の状態を復元する
        assert rd.reclaim_inflight(db=db)
        assert rd.read_queue(db=db) == ["gate:ttm", "gate:demean"]

    def test_steps_filter_only_takes_the_jobs_that_survive(self, db, monkeypatch):
        """`--steps` で絞った日に、走らせていない仕事をキューから消さない。"""
        monkeypatch.setattr(rd.bc, "run_batch", lambda *a, **k: 0)
        rd.write_queue(["gate:macro", "gate:ttm", "gate:demean"], db=db)

        assert rd.main(["--steps", "gate_macro", "--no-issue"]) == 0

        assert rd.read_queue(db=db) == ["gate:ttm", "gate:demean"]


class TestPeekReportsEveryJobItWillTake:
    """`run_daytime.ps1 -Now` が読む口。**既存フィールドは壊さない**（#707）。"""

    @pytest.fixture
    def db(self, fake_db, monkeypatch):
        monkeypatch.setattr(rd, "_session", lambda: fake_db)
        return fake_db

    def _peek(self, capsys):
        assert rd.main(["--peek"]) == 0
        line = next(ln for ln in capsys.readouterr().out.splitlines()
                    if ln.lstrip().startswith("{"))
        return json.loads(line)

    def test_the_head_fields_are_unchanged(self, db, capsys):
        rd.write_queue(["gate:macro", "gate:ttm", "gate:demean"], db=db)
        got = self._peek(capsys)
        assert got["key"] == "gate:macro"
        assert got["name"] == "gate_macro"
        assert got["known"] is True
        assert got["measured_min"] == rd.JOBS["gate:macro"].measured_min
        assert got["remaining"] == 3

    def test_every_job_and_the_total_are_reported(self, db, capsys):
        rd.write_queue(["gate:macro", "gate:ttm", "gate:demean"], db=db)
        got = self._peek(capsys)
        assert got["keys"] == ["gate:macro", "gate:ttm", "gate:demean"]
        # 合計は JOBS から導く。数値を書き写すと、実走のたびに `measured_min` を実測へ
        # 差し替える運用（CLAUDE.md）でこのテストだけが落ちる。
        assert got["total_measured_min"] == pytest.approx(
            sum(rd.JOBS[k].measured_min for k in ("gate:macro", "gate:ttm", "gate:demean"))
        )

    def test_one_sensitive_job_makes_the_whole_run_sensitive(self, db, capsys):
        """`-Force` の門はここで開く。混ざっていたら安全側へ倒す。"""
        rd.write_queue(["disclosures", "gate:macro"], db=db)
        got = self._peek(capsys)
        assert got["keys"] == ["disclosures", "gate:macro"]
        assert got["sensitive"] is True

    def test_an_all_insensitive_run_stays_insensitive(self, db, capsys):
        rd.write_queue(["disclosures", "wf:preset-weights"], db=db)
        got = self._peek(capsys)
        assert got["sensitive"] is False

    def test_the_output_is_ascii(self, db, capsys):
        rd.write_queue(["gate:macro", "gate:ttm"], db=db)
        rd.main(["--peek"])
        capsys.readouterr().out.encode("ascii")


class TestPreviewSeesTheInflightReclaim:
    """`--peek`・`--queue`・ドライランは**中断の回収を見込んで**今日の計画を出す（#742）。

    回収するのが実走だけだった間、前回消えた敏感な仕事（`beta`）がマーカーに残っていても
    `--peek` はキューの残り（敏感でない仕事）だけを見て `sensitive=false` と答え、
    `run_daytime.ps1 -Now` は人の作業中に実走を起動した——実走は回収した `beta` を先頭へ
    戻してそのまま走らせる。#618・ADR-0056 が防ごうとしている状況そのもの。
    """

    @pytest.fixture
    def db(self, fake_db, monkeypatch, tmp_path):
        monkeypatch.setattr(rd, "_session", lambda: fake_db)
        monkeypatch.setattr(rd, "log_path", lambda *a, **k: tmp_path / "daytime.log")
        monkeypatch.setattr(rd, "record_footprint", lambda results: None)
        return fake_db

    @staticmethod
    def _mark(db, jobs, state=rd._STATE_RUNNING, requeued=0):
        db.store[rd.KEY_INFLIGHT] = json.dumps(
            {"jobs": jobs, "job": jobs[0], "state": state, "requeued": requeued,
             "at": "2026-09-25T00:00:04+00:00"})

    def _peek(self, capsys):
        assert rd.main(["--peek"]) == 0
        line = next(ln for ln in capsys.readouterr().out.splitlines()
                    if ln.lstrip().startswith("{"))
        return json.loads(line)

    def test_peek_reports_the_interrupted_sensitive_job(self, db, capsys):
        rd.write_queue(["interim"], db=db)
        self._mark(db, ["beta"])
        before = dict(db.store)

        got = self._peek(capsys)

        assert got["sensitive"] is True, "-Now が回収される beta を知らずに起動する"
        assert got["keys"][0] == "beta" and got["key"] == "beta"
        assert db.store == before, "peek がキューかマーカーを書き換えた"

    def test_queue_view_dry_run_and_real_run_agree(self, db, capsys, monkeypatch):
        """見せる並び（`--queue`・`--peek`・ドライラン）と実走で取り出す並びが同じ。"""
        rd.write_queue(["gate:ttm", "gate:macro"], db=db)
        self._mark(db, ["gate:demean"])

        peek = self._peek(capsys)["keys"]

        assert rd.main(["--queue"]) == 0
        today = next(ln for ln in capsys.readouterr().out.splitlines() if "[today]" in ln)
        assert ", ".join(peek) in today

        ran = []

        def _run_batch(spec, steps, hooks, argv):
            ran.append([s.name for s in steps])
            return 0

        monkeypatch.setattr(rd.bc, "run_batch", _run_batch)
        want = [s.name for s in rd.steps_for_many(sys.executable, peek)[0]]
        assert rd.main(["--dry-run"]) == 0
        assert rd.main([]) == 0
        assert ran == [want, want]
        assert peek[0] == "gate:demean"

    def test_a_marker_at_the_limit_is_not_previewed(self, db, capsys):
        """上限に達した仕事は実走も戻さず捨てる＝見込みにも入れない。"""
        rd.write_queue(["interim"], db=db)
        self._mark(db, ["beta"], requeued=rd.MAX_REQUEUE)
        got = self._peek(capsys)
        assert got["keys"] == ["interim"] and got["sensitive"] is False

    def test_an_already_requeued_marker_adds_nothing(self, db, capsys):
        """`queued` は既にキュー先頭へ戻してある。見込みで足すと二重に数える。"""
        rd.write_queue(["beta", "interim"], db=db)
        self._mark(db, ["beta"], state=rd._STATE_QUEUED, requeued=1)
        assert self._peek(capsys)["remaining"] == 2

    def test_a_vanished_job_is_not_previewed(self, db, capsys):
        rd.write_queue(["interim"], db=db)
        self._mark(db, ["vanished"])
        assert self._peek(capsys)["keys"] == ["interim"]

    def test_the_queue_view_says_what_the_next_run_will_do(self, db, capsys):
        rd.write_queue([], db=db)
        self._mark(db, ["beta"], requeued=rd.MAX_REQUEUE)
        assert rd.main(["--queue"]) == 0
        assert "戻さず捨てる" in capsys.readouterr().out

    def test_preview_is_refused_on_the_writing_path(self, db):
        with pytest.raises(ValueError):
            rd.apply_schedule(QUIET_DAY, db=db, write=True, preview_reclaim=True)


class TestQueueViewTellsRunningFromVanished:
    """日中枠の最中に `--queue` を見ると、走っている仕事を「結論を出す前に消えている」と出していた
    （2026-12-07・`measure:selection-optimism` の 290 分目）。`[today]` もその仕事を今日もう一度
    取り出すように見せた。印を立てたプロセスがまだいれば実行中で、終われば印ごと消える。

    見分けは見込み（`--queue`・`--peek`・ドライラン）だけに使い、**実走の回収は変えない**。
    """

    @pytest.fixture
    def db(self, fake_db, monkeypatch, tmp_path):
        monkeypatch.setattr(rd, "_session", lambda: fake_db)
        monkeypatch.setattr(rd, "log_path", lambda *a, **k: tmp_path / "daytime.log")
        monkeypatch.setattr(rd, "record_footprint", lambda results: None)
        return fake_db

    @staticmethod
    def _alive(monkeypatch, answer):
        import sysmem

        seen = []

        def _probe(pid, name_hint="python"):
            seen.append(pid)
            return answer

        monkeypatch.setattr(sysmem, "process_alive", _probe)
        return seen

    def test_the_marker_records_the_process_that_set_it(self, db):
        rd.write_inflight(["beta"], rd._STATE_RUNNING, 0, db=db)
        assert rd.read_inflight(db=db)["pid"] == os.getpid()

    @pytest.mark.parametrize("answer", [True, False, None])
    def test_inflight_alive_passes_the_probe_through(self, answer):
        mark = {"jobs": ["beta"], "state": rd._STATE_RUNNING, "pid": 4242}
        assert rd.inflight_alive(mark, alive=lambda pid: answer) is answer

    @pytest.mark.parametrize("mark", [
        None,
        {"jobs": ["beta"], "state": rd._STATE_RUNNING},                 # pid の無い古い印
        {"jobs": ["beta"], "state": rd._STATE_RUNNING, "pid": "4242"},
        {"jobs": ["beta"], "state": rd._STATE_RUNNING, "pid": True},
        {"jobs": ["beta"], "state": rd._STATE_RUNNING, "pid": 0},
        {"jobs": ["beta"], "state": rd._STATE_QUEUED, "pid": 4242},     # 戻し済みは走っていない
    ])
    def test_inflight_alive_does_not_guess(self, mark):
        def _never(pid):
            raise AssertionError("見分ける材料が無いのにプロセスを探した")

        assert rd.inflight_alive(mark, alive=_never) is None

    def test_a_running_job_is_shown_as_running(self, db, capsys, monkeypatch):
        rd.write_queue(["bench:wsl-parity", "oof:split-post-period"], db=db)
        rd.write_inflight(["measure:selection-optimism"], rd._STATE_RUNNING, 0, db=db)
        seen = self._alive(monkeypatch, True)
        before = dict(db.store)

        assert rd.main(["--queue"]) == 0
        out = capsys.readouterr().out

        assert set(seen) == {os.getpid()}
        assert "measure:selection-optimism を実行中" in out
        assert "消えている" not in out, "走っている仕事を消えたと出している"
        today = next(ln for ln in out.splitlines() if "[today]" in ln)
        assert "実行中" in today and "selection-optimism" not in today
        assert db.store == before, "--queue がキューかマーカーを書き換えた"
        out.encode("cp932")

    def test_a_vanished_job_is_still_reported_as_vanished(self, db, capsys, monkeypatch):
        rd.write_queue(["interim"], db=db)
        rd.write_inflight(["beta"], rd._STATE_RUNNING, 0, db=db)
        self._alive(monkeypatch, False)

        assert rd.main(["--queue"]) == 0
        out = capsys.readouterr().out

        assert "前回 beta が結論を出す前に消えている" in out
        assert "キュー先頭へ戻す" in out
        assert "beta" in next(ln for ln in out.splitlines() if "[today]" in ln)

    def test_a_marker_without_a_pid_says_it_cannot_tell(self, db, capsys):
        """デプロイ前に立った印（pid 無し）。消えたと断定せず、回収の見込みは従来どおり出す。"""
        rd.write_queue(["interim"], db=db)
        db.store[rd.KEY_INFLIGHT] = json.dumps(
            {"jobs": ["beta"], "job": "beta", "state": rd._STATE_RUNNING, "requeued": 0, "at": "x"})

        assert rd.main(["--queue"]) == 0
        out = capsys.readouterr().out

        assert "見分けられない" in out and "キュー先頭へ戻す" in out
        out.encode("cp932")

    def test_peek_does_not_reclaim_a_running_job(self, db, capsys, monkeypatch):
        """走っている回は終われば印ごと消える＝次の実走は戻さない。見込みも戻さない。"""
        rd.write_queue(["interim"], db=db)
        rd.write_inflight(["beta"], rd._STATE_RUNNING, 0, db=db)
        self._alive(monkeypatch, True)

        assert rd.main(["--peek"]) == 0
        got = json.loads(next(ln for ln in capsys.readouterr().out.splitlines()
                              if ln.lstrip().startswith("{")))

        assert got["keys"] == ["interim"] and got["sensitive"] is False

    def test_the_real_run_still_reclaims_without_asking(self, db, monkeypatch):
        """実走の回収は生死を見ない。pid の再利用で「生きている」と誤ると、本当に消えた仕事を失う。"""
        rd.write_queue(["interim"], db=db)
        rd.write_inflight(["beta"], rd._STATE_RUNNING, 0, db=db)
        seen = self._alive(monkeypatch, True)

        rd.reclaim_inflight(db=db)

        assert rd.read_queue(db=db) == ["beta", "interim"]
        assert seen == []


class TestRunBatchCallsTheStepHook:
    """`batch_common.run_batch` が **1ステップ終わるごとに** `on_step_done` を呼ぶ（#707）。

    この呼び出しが消えると、日中枠の in-flight マーカーが縮まなくなる。中断したときに
    完了済みの仕事まで巻き戻すが、**それは失敗としては現れない**（キューが1件多いだけに
    見える）ので、ここで縛る。日中枠以外の4バッチは `on_step_done` を渡さない＝既定 None の
    経路も一緒に確かめる。
    """

    @staticmethod
    def _step(name):
        return bc.Step(name, (sys.executable, "-c", "pass"), why="テスト用", budget_min=1)

    @pytest.fixture
    def hooks(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FINAPP_DB_TARGET", "local")
        monkeypatch.setenv("FINAPP_JOB", "test")
        self.log = tmp_path / "batch.log"
        return dict(log_path=lambda: self.log,
                    record_footprint=lambda results: None,
                    notify=lambda results, log: None)

    def test_the_hook_sees_every_step_with_its_exit_code(self, hooks):
        seen = []
        h = bc.Hooks(on_step_done=lambda step, code: seen.append((step.name, code)), **hooks)

        assert bc.run_batch(rd.SPEC, [self._step("a"), self._step("b")], h, ["--no-issue"]) == 0
        assert seen == [("a", 0), ("b", 0)]

    def test_a_filtered_step_does_not_reach_the_hook(self, hooks):
        """`--steps` で外したステップまで「終わった」と言うと、マーカーが先に空になる。"""
        seen = []
        h = bc.Hooks(on_step_done=lambda step, code: seen.append(step.name), **hooks)

        bc.run_batch(rd.SPEC, [self._step("a"), self._step("b")], h,
                     ["--steps", "a", "--no-issue"])
        assert seen == ["a"]

    def test_omitting_the_hook_still_runs(self, hooks):
        """既定 None＝夜間・月次・バックアップの4バッチは何も変わらない。"""
        h = bc.Hooks(**hooks)
        assert bc.run_batch(rd.SPEC, [self._step("a")], h, ["--no-issue"]) == 0
        assert "END   a" in self.log.read_text(encoding="utf-8")


# ── 窓の残りで回す探索の周回（#1114・ADR-0070 決定 4・5）──────────────────────────

class TestTuningCycleStep:
    """キューの仕事の後ろに、窓の終わりまでを使う探索の周回を 1 本だけ足す。

    - 月次と重なる日・祝日・今月の周回が済んだ日は足さない
    - キューの仕事ではない（積まない・取り除かない・in-flight に載せない）
    - 予算は窓の等分ではなく窓の終わりまで（`Step.deadline_at`）。キューの仕事の予算は変わらない
    - 足す日は `--peek` が敏感と答える（`-Force` の無い手動キックで走らせない）
    """

    @pytest.fixture
    def db(self, fake_db, monkeypatch, tmp_path):
        monkeypatch.setattr(rd, "cycle_planned", REAL_CYCLE_PLANNED)
        monkeypatch.setattr(rd, "_session", lambda: fake_db)
        monkeypatch.setattr(rd, "log_path", lambda *a, **k: tmp_path / "daytime.log")
        monkeypatch.setattr(rd, "record_footprint", lambda results: None)
        self.ran = []

        def _run_batch(spec, steps, hooks, argv):
            self.ran.append(list(steps))
            return 0

        monkeypatch.setattr(rd.bc, "run_batch", _run_batch)
        return fake_db

    @staticmethod
    def _done_this_month(db, day):
        import tuning_cycle as tc
        st = tc.new_state(model=rd.CYCLE_MODEL, today=day.replace(day=1), fp="f", n_total=150)
        st["phase"] = tc.PHASE_DONE
        db.store[tc.state_key(rd.CYCLE_MODEL)] = tc.dump(st)

    def test_the_argv_is_the_monthly_search_plus_cycle(self):
        """固定の候補集合はキューの `tune:macro_gbdt` と同じ（`--n-iter` や種を書き写さない）。"""
        assert rd.CYCLE_ARGV == rd.JOBS["tune:macro_gbdt"].argv + ("--cycle",)
        assert rd.bc.models_from_steps([rd.cycle_step(sys.executable, datetime.now(timezone.utc))]) \
            == (rd.CYCLE_MODEL,)

    def test_planned_without_a_state(self, db):
        planned, note = rd.cycle_planned(QUIET_DAY, db=db)
        assert planned and "探索の周回" in note

    @pytest.mark.parametrize("day,word", [(date(2026, 10, 2), "月次"), (date(2026, 9, 21), "祝日")])
    def test_not_planned_on_days_that_block_sensitive_work(self, db, day, word):
        planned, note = rd.cycle_planned(day, db=db)
        assert not planned and word in note

    def test_not_planned_once_this_months_cycle_is_done(self, db):
        self._done_this_month(db, QUIET_DAY)
        planned, note = rd.cycle_planned(QUIET_DAY, db=db)
        assert not planned and "済み" in note

    def test_the_cycle_runs_after_the_queue(self, db):
        rd.write_queue(["tune:macro_dlm"], db=db)
        before = datetime.now(timezone.utc)
        assert rd.main([]) == 0

        (steps,) = self.ran
        # M-3 は除外（xgboost を読まない）だが、周回は M-2 なので Windows の確認が先頭に付く（#1371）
        assert [s.name for s in steps] == ["deps_smoke", "tune:macro_dlm", rd.CYCLE_STEP]
        _, queue_step, cycle = steps
        assert queue_step.budget_min == rd.JOB_BUDGET_MIN, "周回を足したらキューの仕事の予算が削られた"
        assert cycle.budget_min is None
        window_end = timedelta(minutes=rd.WINDOW_MIN - rd.MARGIN_MIN)
        assert before + window_end <= cycle.deadline_at <= datetime.now(timezone.utc) + window_end
        assert rd.read_queue(db=db) == []
        assert rd.read_inflight(db=db) is None

    def test_an_empty_queue_runs_the_cycle_alone(self, db):
        assert rd.main([]) == 0
        assert [[s.name for s in steps] for steps in self.ran] == [["deps_smoke", rd.CYCLE_STEP]]

    def test_no_smoke_when_the_cycle_is_done_and_the_queue_is_exempt(self, db):
        """12/10 の形（`tune:macro_dlm` だけ・今月の周回は済み）は確認を付けない＝#1371 の前と同じ並び。"""
        self._done_this_month(db, QUIET_DAY)
        rd.write_queue(["tune:macro_dlm"], db=db)
        assert rd.main([]) == 0
        assert [[s.name for s in steps] for steps in self.ran] == [["tune:macro_dlm"]]

    def test_nothing_runs_when_the_cycle_is_done_and_the_queue_is_empty(self, db):
        self._done_this_month(db, QUIET_DAY)
        assert rd.main([]) == 0
        assert self.ran == []

    def test_the_steps_still_fit_the_window(self, db):
        rd.write_queue(["tune:macro_dlm"], db=db)
        rd.main([])
        (steps,) = self.ran
        assert bc.window_problem(steps, rd.WINDOW_MIN) is None

    def test_peek_is_sensitive_on_a_cycle_day(self, db, capsys):
        rd.write_queue(["interim"], db=db)
        assert rd.main(["--peek"]) == 0
        out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert out["cycle"] is True
        assert out["sensitive"] is True, "収集だけの日でも周回が付けば、手動キックで走らせてはいけない"

    def test_peek_is_not_sensitive_once_the_cycle_is_done(self, db, capsys):
        self._done_this_month(db, QUIET_DAY)
        rd.write_queue(["interim"], db=db)
        rd.main(["--peek"])
        out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert out["cycle"] is False and out["sensitive"] is False

    def test_the_step_name_is_accepted_by_steps(self):
        """`--steps tune_cycle:macro_gbdt` で周回だけを選べる（打ち間違い扱いにしない）。"""
        rd.build_parser().parse_args(["--steps", rd.CYCLE_STEP])
