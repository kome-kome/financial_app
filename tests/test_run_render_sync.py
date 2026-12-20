"""Render 用の写しの同期バッチ `scripts/run_render_sync.py` の不変条件（#1329・ADR-0081）。

`tests/test_run_backup.py` と同じ型。守るのは4点:

1. **ステップの argv が `--apply` を持つ**（無いとドライランで exit 0＝写しが更新されないことが
   失敗として現れない）
2. **予算が窓に収まり、窓は installer の既定と一致する**
3. **監視表に載り、閾値が `cadence + 窓` の導出である**（止まったことを現す手段が他に無い）
4. **起動口と登録スクリプトが実在し、毎日のトリガで、登録後の検証が夜間バッチと同じ4項目を見る**
"""
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts import batch_common as bc  # noqa: E402
from scripts import run_backup as rb  # noqa: E402
from scripts import run_daytime as rd  # noqa: E402
from scripts import run_monthly as rm  # noqa: E402
from scripts import run_monthly_beta as rmb  # noqa: E402
from scripts import run_monthly_m1 as rm1  # noqa: E402
from scripts import run_nightly as rn  # noqa: E402
from scripts import run_render_sync as rrs  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def _argv(name: str) -> tuple[str, ...]:
    return next(s.argv for s in rrs.steps_for("py") if s.name == name)


class TestSyncArgs:

    def test_apply_is_present(self):
        """`--apply` が無いと render_sync はドライラン＝何も書かずに exit 0 で返る。"""
        assert _argv("sync") == ("py", "-m", "scripts.render_sync", "--apply")

    def test_every_step_states_why(self):
        for s in rrs.steps_for(sys.executable):
            assert s.why

    def test_steps_use_the_running_interpreter(self):
        for s in rrs.steps_for(sys.executable):
            assert s.argv[0] == sys.executable

    def test_no_heavy_models(self):
        assert rrs.heavy_models() == ()


class TestBudgetFitsTheWindow:
    INSTALLER = ROOT / "scripts" / "install_render_sync_task.ps1"

    def test_every_step_has_a_budget(self):
        assert all(s.budget_min is not None for s in rrs.steps_for(sys.executable))

    def test_budget_fits_the_window(self):
        assert bc.window_problem(rrs.steps_for(sys.executable), rrs.WINDOW_MIN) is None

    def test_window_matches_the_installer_default(self):
        text = self.INSTALLER.read_text(encoding="utf-8-sig")
        m = re.search(r"\[int\]\$Hours\s*=\s*(\d+)", text)
        assert m, "install_render_sync_task.ps1 から既定の -Hours を読めない"
        assert int(m.group(1)) * 60 == rrs.WINDOW_MIN + rrs.WAIT_MAX_MIN   # 窓＋門の前の待ち（ADR-0090）


class TestWatched:

    def test_footprint_keys_do_not_collide(self):
        keys = {rrs.KEY_LAST_RUN, rrs.KEY_LAST_SUCCESS}
        for mod in (rn, rm, rmb, rm1, rb, rd):
            assert not keys & {mod.KEY_LAST_RUN, mod.KEY_LAST_SUCCESS}, mod.__name__

    def test_threshold_is_derived_from_the_cadence_and_window(self):
        import batch_freshness as bf
        w = next(w for w in bf.WATCHED if w.key_run == rrs.KEY_LAST_RUN)
        assert w.window_min == rrs.WINDOW_MIN
        assert w.cadence_h == 24.0
        assert w.stale_h == 24.0 + (rrs.WINDOW_MIN + rrs.WAIT_MAX_MIN) / 60.0   # 待ちも足す（ADR-0090）
        assert w.log_prefix == rrs.SPEC.log_prefix == rrs.LOG_PREFIX
        assert w.task_name == "financial_app-render-sync"


class TestTaskInstaller:
    INSTALLER = ROOT / "scripts" / "install_render_sync_task.ps1"
    NIGHTLY_INSTALLER = ROOT / "scripts" / "install_nightly_task.ps1"
    LAUNCHER = ROOT / "run_render_sync.ps1"

    def test_installer_and_launcher_exist(self):
        assert self.INSTALLER.is_file()
        assert self.LAUNCHER.is_file()

    def test_ps1_files_have_a_bom(self):
        for path in (self.INSTALLER, self.LAUNCHER):
            assert path.read_bytes()[:3] == b"\xef\xbb\xbf", f"{path.name}: BOM が無い"

    def test_no_stray_cr_in_ps1(self):
        for path in (self.INSTALLER, self.LAUNCHER):
            body = path.read_bytes()[3:]
            assert b"\r" not in body.replace(b"\r\n", b""), f"{path.name}: 孤立した CR"

    def test_task_name_and_launcher(self):
        text = self.INSTALLER.read_text(encoding="utf-8-sig")
        assert "financial_app-render-sync" in text
        assert "run_render_sync.ps1" in text

    def test_trigger_is_daily(self):
        """毎日でないと WATCHED の cadence（24時間）と食い違い、閾値が意味を失う。"""
        text = self.INSTALLER.read_text(encoding="utf-8-sig")
        assert "New-ScheduledTaskTrigger -Daily" in text

    def test_verification_matches_the_nightly_installer(self):
        mine = self.INSTALLER.read_text(encoding="utf-8-sig")
        theirs = self.NIGHTLY_INSTALLER.read_text(encoding="utf-8-sig")
        probes = ("$info.NextRunTime", '$logon -ne "S4U"', '$swa -ne "true"',
                  '$runlevel -eq "HighestAvailable"')
        for probe in probes:
            assert probe in theirs, f"夜間バッチ側から {probe} が消えた"
            assert probe in mine, f"登録後の検証に {probe} が無い"

    def test_launcher_pins_the_local_source(self):
        """読み元は正本＝ローカル。書き先は FINAPP_DB_TARGET を通らず RENDER_SYNC_DATABASE_URL だけ。"""
        text = self.LAUNCHER.read_text(encoding="utf-8-sig")
        assert 'FINAPP_DB_TARGET = "local"' in text
        assert "scripts.run_render_sync" in text
