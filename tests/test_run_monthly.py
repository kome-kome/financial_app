"""ローカル月次バッチ `scripts/run_monthly.py` の不変条件（Issue #504・親 #503）。

#503 で GHA の cron を全部止めたとき、日次だけをローカルへ移して月次3本は止まったまま
残った。**無実行は failure を出さない**ので、notify-failure でも macro-health でも
拾えない——気づけるのは誰かが「この値いつのだ？」と思ったときだけになる。

守るのは4点:

1. **移設漏れが無い**。GHA で回していた3本（tune / macro-beta / factor-premia）が
   すべてステップとして載っていること
2. **ステップ順**（軽い順）。打ち切られても前方は当月分が揃う
3. **GHA と同じ引数**で回すこと。探索規模を移設のついでに変えると `objective_value` の
   品質ゲート（#291）が別条件の値と比較される
4. **足跡・ログが日次と混ざらない**。月次は1か月に1度しか機会が無く、混ざると
   「走らなかった月」が日次の成功で隠れる

骨格（ステップ間で止めない・記録と通知が本業を殺さない）は `scripts/batch_common.py` に
あり、`tests/test_run_nightly.py` が同じ経路を通して守っている。
"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts import run_monthly as rm  # noqa: E402
from scripts import run_nightly as rn  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = ROOT / ".github" / "workflows"


class _FakeProc:
    """`subprocess.Popen` の差し替え用。`wait()` は即返る＝heartbeat は刻まれない（#522）。"""

    def __init__(self, returncode=0, stdout="ok", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr

    def wait(self, timeout=None):
        return self.returncode


def _names() -> list[str]:
    return [s.name for s in rm.steps_for(sys.executable)]


def _argv(name: str) -> tuple[str, ...]:
    return next(s.argv for s in rm.steps_for("py") if s.name == name)


class TestMigrationIsComplete:
    """GHA で回していたものが1本も落ちていないこと。"""

    @pytest.mark.parametrize("script", [
        "recommend_factor_premia.py",   # recommend-factor-premia.yml
        "macro_beta_inference.py",      # macro-beta-inference.yml
        "hyperparameter_search.py",     # tune-hyperparameters.yml
        "_pipeline_vacuum.py",          # vacuum-maintenance.yml（正本側の受け皿・#290）
    ])
    def test_every_stopped_workflow_has_a_local_step(self, script):
        """受け皿は**ローカル駆動バッチ全体**で見る（1本のファイルに限らない）。

        `macro_beta` は #579 で `run_monthly_beta.py` へ出た。ここを本体だけで見ていると、
        別タスクへ切り出した瞬間に「GHA を止めたぶんの穴」と区別が付かなくなる。
        """
        from scripts import batch_common as bc
        from scripts import run_monthly_beta as rmb

        # WSL のステップ（macro_beta・#1323）は argv の先頭が wsl.exe なので、python へ渡す引数で見る
        entrypoints = {Path(bc.python_args(s)[0]).name
                       for mod in (rm, rmb)
                       for s in mod.steps_for("py")}
        assert script in entrypoints, (
            f"{script} を回すステップが無い＝GHA を止めたぶんの穴が空いたまま"
        )

    def test_factor_premia_matches_the_cli_defaults(self):
        """月次が渡す値と CLI の既定が一致すること（#504 で GHA から移した検査）。

        かつては `recommend-factor-premia.yml` の入力既定と CLI 定数の一致を
        `tests/test_recommend_factor_premia_workflow.py` が見ていた。yml を削除したので
        同じ不変条件をこちらで持つ。**人が手で CLI を叩いて測った重みと、月次が本番へ書く
        重みが別のパラメータで計算されていても、どちらもエラーを出さない**——
        `scripts/preset_ic_gate.py`（ADR-0041）が「本番と別物を測るな」と言うのと同じ穴。
        """
        import recommend_factor_premia as rfp

        argv = _argv("factor_premia")
        pairs = {argv[i]: argv[i + 1] for i in range(len(argv) - 1)}
        assert pairs["--min-companies-per-period"] == str(rfp.DEFAULT_MIN_COMPANIES_PER_PERIOD)
        assert pairs["--maxlags"] == str(rfp.DEFAULT_MAXLAGS)

    def test_tune_covers_the_same_three_models(self):
        """tune-hyperparameters.yml の matrix と同じ3モデルを回すこと。

        **M-2 は日中枠の探索の周回**（`scripts/run_daytime.py`・#1118）なので、網羅は2本の合併で見る。
        片方だけを見ると「M-2 が消えた」ことに気づけない——移設の穴は失敗として現れない。
        """
        from scripts import run_daytime as rd

        # 月次本体は M-7 の作り直し（探索ではない・#1342）も回すので、本体からは探索の行だけを数える。
        tunes = {s.name.split(":", 1)[1] for s in rm.steps_for("py") if s.name.startswith("tune:")}
        assert tunes | {rd.CYCLE_MODEL} == {
            "macro_risk_return", "macro_gbdt", "macro_dlm"}

    def test_m2_is_not_in_the_monthly_body(self):
        """M-2 は月次本体に**居ない**（#1118・ADR-0070 決定 5）。戻すと、締切で途中まで測った結果と
        周回の結果が同じ `plugin_tuned_params` を書き合う。"""
        assert "macro_gbdt" not in rm.heavy_models()
        assert "tune:macro_gbdt" not in rm.BUDGET_MIN

    def test_m1_is_in_the_monthly_body(self):
        """M-1 の探索は月次本体が回す（#1514 で専用タスクから戻した）。

        落とすと `plugin_tuned_params` の行が黙って古くなる（watchdog が気づくのは1か月以上先）。
        """
        assert _names().count("tune:macro_risk_return") == 1

    def test_m1_stays_a_single_candidate(self):
        """M-1 を月次本体に置いてよい前提＝**候補が 1 つ**であること（#1514・ADR-0046 の追記）。

        軸が 288 候補だった頃は約752分かかって窓に入らず、専用タスクへ出していた（#584）。軸を足すなら、
        先に所要を測り、予算（`BUDGET_MIN`）と置き場所を決め直してからここを直す。
        """
        from plugins.macro_risk_return import MacroRiskReturnPlugin

        _base, dims = MacroRiskReturnPlugin().tuning_search_space()
        assert list(dims) == []

    def test_heavy_models_come_from_the_steps_not_a_copy(self):
        """`heavy_models()` は argv から導く＝列挙を二重に持たない（ADR-0031 の照合先）。"""
        from_argv = tuple(
            argv[argv.index("--model") + 1]
            for argv in (list(s.argv) for s in rm.steps_for("py")) if "--model" in argv
        )
        assert rm.heavy_models() == from_argv

    def test_registered_in_heavy_automation(self):
        """レジストリ側がこのバッチを指していること（逆向きは test_nightly_scores.py）。"""
        from nightly_scores import HEAVY_AUTOMATION

        for model in rm.heavy_models():
            assert HEAVY_AUTOMATION.get(model) == "local:scripts/run_monthly.py", (
                f"{model} の HEAVY_AUTOMATION 登録が月次バッチを指していない"
            )


class TestStepOrder:
    def test_macro_beta_runs_in_its_own_batch_only(self):
        """macro_beta を複数のバッチで回すと、同じ月に2回推論することになる（#579）。

        かつてはここで「β の推論（2日）が M-1 の探索（3日）より前」も縛っていた。#1179 で探索から
        `--persist-scores` を外してから、探索は `macro_beta_loadings` を読まない＝前後は問わない（#1514）。
        """
        from scripts import run_monthly_beta as rmb

        assert "macro_beta" in [s.name for s in rmb.steps_for("py")]
        assert "macro_beta" not in _names()

    def test_vacuum_runs_first(self):
        """VACUUM FULL は ACCESS EXCLUSIVE ロックを取るので先頭（#290）。

        後ろに置くと tune が長引いたぶん実行機会が減り、上限で打ち切られると
        一度も走らない。**打ち切りは失敗として現れない**ので気づけない。
        """
        assert _names()[0] == "vacuum"

    def test_lightest_runs_first(self):
        """打ち切られても前方は当月分が揃う（nightly_scores の NIGHTLY_MODELS と同じ思想）。

        実測 deps_smoke は約20秒・factor_premia は約2分、price_suffix は #841 で全バケットへ
        戻して見積り約7〜11分。tune は GHA で 300〜355分の timeout を積んでいた。

        **名前で固定しない**——ステップを足すたびにここを書き換える形にすると、
        「軽い順」という不変条件ではなく「そのときの並び」を検査することになる
        （実際 #560 で price_suffix を足したとき、意図は満たしているのに落ちた）。
        """
        steps = [s for s in rm.steps_for(sys.executable) if s.name != "vacuum"]
        assert steps[0].budget_min == min(s.budget_min for s in steps), (
            f"先頭が最軽量でない: {steps[0].name}({steps[0].budget_min}分) / "
            f"最小 {min(s.budget_min for s in steps)}分"
        )

    def test_deps_smoke_runs_before_the_steps_that_need_those_imports(self):
        """重い依存の import 確認は、それを実際に使うステップより前（2026-09-01）。

        後ろに置くと役目が消える——Smart App Control が未評価の jaxlib DLL を初回ロードで
        ブロックしたとき、`macro_beta` は 180分の予算ではなく **1.4分の exit=1** で落ち、
        その月の `macro_beta_loadings` が丸ごと固着した。先に消化しておけば本番ステップは
        通り、消化できなければ予算を待たずに失敗として現れる。
        """
        names = _names()
        for name in (n for n in names if n.startswith("tune:")):
            assert names.index("deps_smoke") < names.index(name)
        # macro_beta を持つバッチ側でも同じ不変条件が要る（#579 で出ていった先）。
        from scripts import run_monthly_beta as rmb

        beta_names = [s.name for s in rmb.steps_for("py")]
        assert beta_names.index("deps_smoke") < beta_names.index("macro_beta")

    def test_wsl_deps_smoke_runs_before_m7(self):
        """M-7 は WSL2 の中で jax を使う（#1342）。WSL の venv の import 確認がその前に要る（月次 beta と同じ形）。"""
        names = _names()
        assert names.index(rm.DEPS_SMOKE_WSL) < names.index(rm.M7_STEP)

    def test_m7_and_its_smoke_run_in_wsl(self):
        """Windows では Smart App Control が jaxlib を止め続けた（ADR-0080）。Windows の venv で回さない。"""
        from scripts import batch_common as bc

        by_name = {s.name: s for s in rm.steps_for("py")}
        for name in (rm.DEPS_SMOKE_WSL, rm.M7_STEP):
            assert by_name[name].runner == bc.RUNNER_WSL, name
            assert by_name[name].argv[0] == "wsl.exe", name
        smoke = by_name[rm.DEPS_SMOKE_WSL].argv
        assert smoke[smoke.index("--pins") + 1] == bc.WSL_PINS     # 版の照合も月次 beta・日中枠と同じ

    def test_m7_runs_before_the_m3_search(self):
        """「軽い順」: M-7（実測 18 分）は M-3 の探索（300 分台）より前。打ち切られても M-7 の当月分は揃う。"""
        names = _names()
        assert names.index(rm.M7_STEP) < names.index("tune:macro_dlm")

    def test_deps_smoke_checks_only_the_base(self):
        """月次本体の Windows 側は jax / numpyro / pymc を使わない（macro_beta は #579 で出た・M-7 は WSL2）。

        使わない jaxlib の部品が Smart App Control に遮断されただけで失敗扱いにしない（#789）。
        """
        argv = _argv("deps_smoke")
        assert argv[argv.index("--profile") + 1] == "base"
        assert not any(name.startswith("macro_beta") for name in _names())

    def test_remaining_tunes_are_ordered_lightest_first(self):
        """本体の tune は M-1（約1分）と M-3（300分台）。M-2 は日中枠の周回へ移った（#1118）。

        打ち切られても前方は当月分が揃う、という「軽い順」の思想は変わらない。
        """
        names = [n for n in _names() if n.startswith("tune:")]
        assert names == ["tune:macro_risk_return", "tune:macro_dlm"]

    def test_every_step_states_why(self):
        for s in rm.steps_for(sys.executable):
            assert s.why.strip(), f"{s.name} に理由が書かれていない"

    def test_steps_use_the_running_interpreter(self):
        """Windows 側のステップは走っている python で回す。WSL のステップ（#1342）は WSL の venv で回す。"""
        from scripts import batch_common as bc

        for s in rm.steps_for("/x/py.exe"):
            expected = "wsl.exe" if s.runner == bc.RUNNER_WSL else "/x/py.exe"
            assert s.argv[0] == expected, s.name


class TestArgsMatchTheWorkflowsTheyReplace:
    """移設のついでに探索条件を変えない（#291 の品質ゲートが別条件の値と比較される）。"""

    def test_every_tune_persists_the_params(self):
        """`--persist` が `plugin_tuned_params` を書く（watchdog の足跡はこの `tuned_at`）。

        見るのは探索の行（`TUNE_MATRIX`）だけ。`heavy_models()` は M-7 の作り直し（#1342・探索ではない）も含む。
        """
        for model, _strategy, _persist in rm.TUNE_MATRIX:
            assert "--persist" in _argv(f"tune:{model}"), model

    def test_m3_persists_the_scores(self):
        """M-3 は `--persist-scores` が μ̂ の唯一の更新経路。落とすと鮮度が止まる。"""
        assert "--persist-scores" in _argv("tune:macro_dlm")

    def test_m1_does_not_persist_scores(self):
        """M-1 の execute は何も保存しない（`writes = ()`）ので、`--persist-scores` を渡しても最後に
        1 回 execute するだけで μ̂ は進まない。M-1 の μ̂ は macro_beta 推論バッチが作る（#1179）。"""
        from plugins.macro_risk_return import MacroRiskReturnPlugin

        assert "--persist-scores" not in _argv("tune:macro_risk_return")
        assert MacroRiskReturnPlugin.writes == ()

    def test_monthly_tunes_use_grid_search(self):
        """random で探すのは M-2 だけで、M-2 は #1118 で日中枠へ移った（その引数は `tests/test_run_daytime.py`）。"""
        for model, _strategy, _persist in rm.TUNE_MATRIX:
            argv = _argv(f"tune:{model}")
            assert argv[argv.index("--strategy") + 1] == "grid"


class TestFootprintIsSeparateFromNightly:
    def test_keys_do_not_collide_with_the_nightly_batch(self):
        """月次の停止が日次の成功で隠れないこと。"""
        assert rm.KEY_LAST_RUN != rn.KEY_LAST_RUN
        assert rm.KEY_LAST_SUCCESS != rn.KEY_LAST_SUCCESS

    def test_log_is_daily_rotated_under_dot_logs(self):
        p = rm.log_path()
        assert p.parent.name == ".logs"
        assert p.name.startswith("monthly_") and p.suffix == ".log"

    def test_issue_title_names_the_monthly_batch(self):
        """日次と同じ件名だと、Issue 一覧でどちらが止まったか読めない。"""
        assert "月次" in rm.SPEC.issue_title and "{failed}" in rm.SPEC.issue_title


class TestKeepsGoing:
    def test_a_failing_step_does_not_stop_the_rest(self, tmp_path, monkeypatch):
        """月次は1か月に1度。1本の失敗で残りを落とすと、その月ぶんが丸ごと空く。"""
        seen = []

        def fake_run(argv, **kw):
            seen.append(Path(argv[1]).name)
            # **本体に実在するステップで失敗させる**（#579 で macro_beta が出ていったので、
            # 存在しない名前を書くと「全部成功」になってこのテスト自体が無意味になる）。
            return _FakeProc(returncode=1 if "recommend_factor_premia.py" in argv[1] else 0)

        monkeypatch.setattr(rm.subprocess, "Popen", fake_run)
        monkeypatch.setattr(rm, "log_path", lambda now=None: tmp_path / "m.log")
        monkeypatch.setattr(rm, "record_footprint", lambda results: None)
        monkeypatch.setattr(rm, "notify", lambda results, log, run=None: None)

        code = rm.main([])
        assert len(seen) == len(_names()), "失敗の後ろが実行されていない＝途中で止まっている"
        assert code == 1


class TestTaskInstaller:
    """起動手順が再現可能な形で存在すること（人の記憶に置かない）。"""

    INSTALLER = ROOT / "scripts" / "install_monthly_task.ps1"

    def test_installer_exists_with_bom(self):
        """BOM 無しは cp932 扱いで日本語が化ける（#503 で踏んだ）。"""
        assert self.INSTALLER.is_file()
        assert self.INSTALLER.read_bytes().startswith(b"\xef\xbb\xbf")

    def test_launcher_exists_with_bom(self):
        launcher = ROOT / "run_monthly.ps1"
        assert launcher.is_file()
        assert launcher.read_bytes().startswith(b"\xef\xbb\xbf")

    def test_no_stray_cr_in_generated_ps1(self):
        """`\\r` がリテラルのまま混ざると parse は通るのに中身が壊れる（#503）。

        `.\\run_monthly.ps1` の `\\r` が実際の CR へ化けると `.` + CR + `un_monthly.ps1` になり、
        CRLF を除いた残りに CR として現れる。実際に `docs/DEPLOYMENT.md` で同じ壊れ方をしていた。

        **改行そのもの（LF か CRLF か）は縛らない。** このリポジトリは `.gitattributes` が無く
        `core.autocrlf=true` なので、**作業ツリーは CRLF・リポジトリと Linux の CI は LF** になる。
        当初ここに「孤立した LF が無いこと」も入れていたが、それは
        **Windows ローカルでしか通らない条件**で、ローカル 2,121 passed の直後に CI だけが落ちた
        （[[feedback_local_green_is_not_ci_green]] と同型）。改行コードは git の正規化対象なので
        テストの対象にしない。
        """
        for path in (self.INSTALLER, ROOT / "run_monthly.ps1"):
            body = path.read_bytes()[3:]
            assert b"\r" not in body.replace(b"\r\n", b""), f"{path.name}: 孤立した CR"

    def test_installer_refuses_days_that_some_months_lack(self):
        """29-31 日を許すと、その月だけ黙って走らない。"""
        text = self.INSTALLER.read_text(encoding="utf-8-sig")
        assert "-gt 28" in text, "Day の上限チェックが無い"

    def test_every_installer_compares_the_limit_as_a_duration(self):
        """登録後の上限の照合は、文字列でなく時間の長さで行う。

        Windows はタスクを保存するときに `ExecutionTimeLimit` の表記を正規化し、24 時間以上は
        日を含めた形で返す（40 時間 → `P1DT16H`）。`$limit -ne "PT${Hours}H"` と文字列で比べて
        いたため、#1513 で上限を 40 時間にした月次・β・M-1 を登録し直した 2026-12-21 に、
        正しく登録できていたのに 3 本とも「ExecutionTimeLimit が P1DT16H（期待 PT40H）」で
        exit 1 になった（実物の値と、新しい照合がそれを通すことはローカルで確かめた）。
        CI（Linux）ではタスクを登録できないので、書き方で縛る。
        """
        import re
        checked = []
        for path in sorted((ROOT / "scripts").glob("install_*_task.ps1")):
            text = path.read_text(encoding="utf-8-sig")
            if "$limit" not in text:
                continue   # β は install_monthly_task.ps1 へ委譲していて自分では照合しない
            checked.append(path.name)
            assert not re.search(r'\$limit\s+-(?:ne|eq)\s+"P', text), (
                f"{path.name}: 上限を文字列で比べている（24時間以上や60分以上で正しい登録を弾く）"
            )
            assert "[System.Xml.XmlConvert]::ToTimeSpan($limit)" in text, (
                f"{path.name}: 上限を時間の長さで比べていない"
            )
        assert len(checked) >= 6, f"上限を照合するインストーラが減った（照合が無意味になる）: {checked}"


# ── ステップの時間予算（Issue #530）──────────────────────────────────────────
#
# ステップ順は「打ち切られても軽い順に並べてあるので前方は当月分が揃う」という設計だが、
# **前方の1本が窓を食い尽くすとその設計が成立しない**。2026-09-01 がまさにそれで、
# macro_beta（ローカル実測 741.5分でも未完走・#512）が16時間を使い切り、tune×3 は
# 一度も起動しないはずだった。μ̂ の最終更新は 2026-07-10。

class TestBudgetFitsTheWindow:
    INSTALLER = ROOT / "scripts" / "install_monthly_task.ps1"

    def test_every_step_has_a_budget(self):
        """1本でも無期限があれば窓の保証はその時点で消える。"""
        missing = [s.name for s in rm.steps_for(sys.executable) if s.budget_min is None]
        assert not missing, f"予算の無いステップ: {missing}（BUDGET_MIN への追加漏れ）"

    def test_budgets_fit_inside_the_scheduler_window(self):
        import scripts.batch_common as bc
        problem = bc.window_problem(rm.steps_for(sys.executable), rm.WINDOW_MIN)
        assert problem is None, problem

    def test_window_matches_the_installer(self):
        """`install_monthly_task.ps1` の既定 `-Hours` と `WINDOW_MIN` を照合する。

        窓と予算はセットでしか意味を持たない。片方だけ動かしても**失敗としては現れない**
        （窓が足りなければ最後のステップが黙って打ち切られ、窓が余れば使われないだけ）ので
        CI で見るしかない。`tests/test_db_target.py` が `launch.py` の既定を `database` 側と
        照合しているのと同型。
        """
        import re
        text = self.INSTALLER.read_text(encoding="utf-8-sig")
        m = re.search(r"\[int\]\$Hours\s*=\s*(\d+)", text)
        assert m, "install_monthly_task.ps1 から既定の -Hours を読めない（書式が変わった）"
        assert int(m.group(1)) * 60 == rm.WINDOW_MIN + rm.WAIT_MAX_MIN, (   # 窓＋門の前の待ち（ADR-0090）
            f"ps1 の既定 {m.group(1)}時間 と run_monthly.WINDOW_MIN {rm.WINDOW_MIN}分 が食い違う"
        )

    def test_the_tune_steps_can_still_start_after_everything_before_them(self):
        """**tune×3 が窓に届く**こと＝本 Issue（#530）の目的そのもの。

        前方（vacuum / factor_premia / macro_beta）の予算を全部使い切っても、後ろの tune が
        開始でき、かつ最後の1本が窓の中で終われることを見る。ここが崩れたら、並びを
        変えたか予算を膨らませたかのどちらか。
        """
        steps = rm.steps_for(sys.executable)
        elapsed = 0.0
        for s in steps:
            assert elapsed < rm.WINDOW_MIN, f"{s.name} が窓の外で開始することになる"
            elapsed += s.budget_min
        assert elapsed <= rm.WINDOW_MIN, "最後のステップが窓から溢れる"

    def test_macro_beta_is_no_longer_budgeted_here(self):
        """`macro_beta` は #579 で `run_monthly_beta.py` へ出た。

        本体に予算だけ残っていると「Σ が窓に収まる」判定が実態とずれる（走らないものに
        180分を積んだまま tune の余地を狭める）。**出したら予算も消す**ことをここで縛る。
        """
        assert "macro_beta" not in rm.BUDGET_MIN
        assert "macro_beta" not in [s.name for s in rm.steps_for(sys.executable)]

    def test_dry_run_shows_the_budget(self, capsys):
        rm.main(["--dry-run"])
        out = capsys.readouterr().out
        assert "予算" in out and "factor_premia" in out


# 予算が実測に対して確保していなければならない倍率（#633）。
#
# **なぜ「窓に収まる」だけでは足りないのか**: `window_problem` は Σ が窓を超えないことしか
# 見ない。1本の予算が実測ぎりぎりでも Σ さえ収まれば通る——そして超過は `exit=124` の
# 打ち切りになり、`hyperparameter_search` は完走してからしか永続化しないので、
# **その月ぶんの探索結果が丸ごと消える**。実際 2026-09-01 の `tune:macro_dlm` がそうなり、
# μ̂ は 7/10 のまま 59.5日 固着した（#633・watchdog が拾うまで誰も気づかなかった）。
#
# 値の根拠は `macro_gbdt` の現行値（240 / 179.4 = 1.34倍）。「余裕2%では次回落ちる」として
# 積んだ実績があり、それを下回らない範囲で、実測を差し替えるたびに落ちない緩さとして
# 1.25 を採る。**パネルは毎晩伸びるので所要は据え置かず伸びる**＝余裕は据え置きでは足りない。
MIN_BUDGET_RATIO = 1.25

# 上の倍率から外すステップ（`exempt:` に理由・空理由は不可）。**どの予算でも締切で畳む**ステップは、
# 実測が「計算に要る時間」ではなく「予算 − 取り置き」に張り付くので、比率で縛ると予算を上げるたびに
# 次の実測も上がって際限なく積み増しを求められる。打ち切り（exit=124）は畳む仕組み（#638・ADR-0054）が
# 先に止めるので、#633 の「その月ぶんが丸ごと消える」はこのステップでは起きない。ここでは
# 「予算 ≥ 実測」（＝前回の所要が今の予算に収まる）だけを縛る。
FOLDS_BY_DESIGN: dict[str, str] = {
    # 2026-11-05 まで `tune:macro_gbdt` が居た（締切で畳み、実測が予算に張り付く）。#1118 で月次から外れたので空。
}

# 日中枠に `Job` を持たない tune ステップの実測（分）と理由（`exempt:`・空理由は不可・#1514）。
# 実測の唯一の源は `run_daytime.JOBS` だが、日中枠で回さない軽いステップまで `Job` を作ると、積む理由の
# 無い仕事が `JOBS` に並ぶ。ここへ書いた実測も、下の余裕の照合の対象になる。
MEASURED_WITHOUT_A_JOB: dict[str, tuple[float, str]] = {
    "tune:macro_risk_return": (
        1.1, "exempt: 候補が 1 つで約1分。日中枠へ積む理由が無い（実測は .logs/monthly_m1_20261203.log の END 行）"),
}


class TestTuneBudgetsMatchTheMeasurement:
    """月次の tune 予算を、日中枠が持つ**実測**（`run_daytime.JOBS[...].measured_min`）と結ぶ。

    実測値をここへ書き写さないのは、書き写すと2箇所が黙って食い違うから。日中枠の `Job` が
    実測の唯一の源で、月次はそれを参照する側に回る。

    **その実測が月次と同じ計算を測った値であること**は
    `tests/test_run_daytime.py::TestArgumentsMatchTheExistingBatches` が argv の一致で
    別に縛っている（片方の引数だけ動くと、ここは別物の所要と比べることになる）。
    """

    @staticmethod
    def _daytime_jobs():
        from scripts import run_daytime as rd
        return rd.JOBS

    def test_tune_budgets_keep_a_margin_over_the_measurement(self):
        jobs = self._daytime_jobs()
        thin = []
        for model, _strategy, _persist in rm.TUNE_MATRIX:
            name = f"tune:{model}"
            if name in jobs:
                measured = jobs[name].measured_min
            elif name in MEASURED_WITHOUT_A_JOB:
                measured = MEASURED_WITHOUT_A_JOB[name][0]
            else:
                # 実測が無い。ここでは判定できないので別テストの領分。
                continue
            budget = rm.BUDGET_MIN[name]
            ratio = 1.0 if name in FOLDS_BY_DESIGN else MIN_BUDGET_RATIO
            need = measured * ratio
            if budget < need:
                thin.append(
                    f"{name}: 予算 {budget}分 < 実測 {measured}分 × {ratio} "
                    f"= {need:.0f}分（余裕 {budget / measured - 1:.1%}）")
        assert not thin, (
            "実測に対して予算が薄いステップがある（超過は exit=124 で打ち切られ、"
            "完走前提の永続化なのでその月ぶんが丸ごと消える・#633）:\n  " + "\n  ".join(thin))

    def test_every_tune_step_has_a_measurement(self):
        """**実測を持たない tune ステップを作らない。**

        上のマージン検査は日中枠に同名の `Job` がある分しか見ない。月次にだけ tune を足すと
        検査対象から静かに外れ、「予算が薄い」ことが失敗として現れなくなる。
        """
        jobs = self._daytime_jobs()
        missing = [f"tune:{m}" for m, _s, _p in rm.TUNE_MATRIX
                   if f"tune:{m}" not in jobs and f"tune:{m}" not in MEASURED_WITHOUT_A_JOB]
        assert not missing, (
            f"実測が無い tune ステップ: {missing}"
            "（`run_daytime.JOBS` か `MEASURED_WITHOUT_A_JOB` へ。無いと予算の妥当性を誰も検査しない・#633）")

    def test_measured_without_a_job_entries_are_real_and_explained(self):
        """日中枠の外の実測は、実在する tune ステップだけを理由付きで持つ。日中枠に `Job` ができたら消す
        （同じステップの実測が 2 か所にあると、片方だけ古くなる）。"""
        tune_steps = {f"tune:{m}" for m, _s, _p in rm.TUNE_MATRIX}
        assert set(MEASURED_WITHOUT_A_JOB) <= tune_steps
        assert not set(MEASURED_WITHOUT_A_JOB) & set(self._daytime_jobs())
        for name, (measured, why) in MEASURED_WITHOUT_A_JOB.items():
            assert measured > 0, name
            assert why.startswith("exempt:") and why[len("exempt:"):].strip(), name

    def test_the_m1_budget_leaves_room_before_the_fold(self):
        """探索は締切の `FINAL_RESERVE_MIN` 手前で畳む。予算からそれを引いた残りに実測が入ること。

        予算だけを見ると、20分でも「実測の18倍」で通るのに、探索が使えるのは 5分しか残らない。
        """
        import hyperparameter_search as hs

        name = "tune:macro_risk_return"
        usable = rm.BUDGET_MIN[name] - hs.FINAL_RESERVE_MIN
        assert usable >= MEASURED_WITHOUT_A_JOB[name][0] * MIN_BUDGET_RATIO

    def test_m7_budget_keeps_a_margin_over_the_measurement(self):
        """M-7 の作り直し（#1342）も、日中枠の `JOBS["model:macro_transformer"].measured_min` を実測の唯一の源にする。

        超過は exit=124 で打ち切られ、表は全置換なのでその月は古い順位が残る（watchdog が起票する）。
        引数が同じ計算であることは `tests/test_run_daytime.py` が別に縛る。
        """
        job = self._daytime_jobs()["model:macro_transformer"]
        assert job.name == rm.M7_STEP          # ログのステップ名を両方のバッチでそろえる
        budget = rm.BUDGET_MIN[rm.M7_STEP]
        assert budget >= job.measured_min * MIN_BUDGET_RATIO, (
            f"{rm.M7_STEP}: 予算 {budget}分 < 実測 {job.measured_min}分 × {MIN_BUDGET_RATIO}")

    def test_folds_by_design_entries_are_real_and_explained(self):
        """倍率から外す登録表（#994）は、実在する tune ステップだけを、空でない `exempt:` 理由で持つ。
        消えたステップの登録が残ると、同じ名前で足し直したステップが黙って倍率の外へ出る。"""
        tune_steps = {f"tune:{m}" for m, _s, _p in rm.TUNE_MATRIX}
        stale = sorted(set(FOLDS_BY_DESIGN) - tune_steps)
        assert not stale, f"月次に無いステップが登録されている: {stale}"
        bad = sorted(name for name, why in FOLDS_BY_DESIGN.items()
                     if not why.startswith("exempt:") or not why[len("exempt:"):].strip())
        assert not bad, f"理由が `exempt: <理由>` の形でない: {bad}"
