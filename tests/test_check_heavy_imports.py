"""check_heavy_imports のプロファイル（バッチが使う依存だけを確かめる・#789・子モジュールまで #1350）。

2026-10-03 の月次 M-1 は、M-1 が一度も import しない jaxlib の部品（`cpu/_sparse.pyd`）を
Smart App Control が遮断しただけで `deps_smoke` が exit=1 になった。守る境界は2つ:
**base は推論系に触れない**ことと、**既定は推論系まで確かめる**こと（指定を忘れたバッチが
macro_beta 直前の確認を失わない）。
"""
import sys
import types
from pathlib import Path

import pytest

import jax_import_guard
from scripts import check_heavy_imports as chi

INFERENCE_ONLY = {"pymc", "pytensor", "arviz", "jax", "numpyro"}


def _names(profile: str) -> set[str]:
    return {name for name, _ in chi.PROFILES[profile]}


class TestProfiles:
    def test_base_never_touches_the_inference_stack(self):
        assert not _names("base") & INFERENCE_ONLY

    def test_inference_includes_base_and_the_whole_stack(self):
        assert _names("base") <= _names("inference")
        assert INFERENCE_ONLY <= _names("inference")

    def test_default_is_the_strict_side(self):
        assert chi.DEFAULT_PROFILE == "inference"


# ── 子モジュールまで読む（#1350）──────────────────────────────────────────────────
#
# 最上位パッケージは拡張部品をほとんど読まない（statsmodels は 1 つも読まない）ので、最上位だけでは
# 本番が初めて読む子モジュールの部品が deps_smoke を素通りする。守る境界: 本番が import する子モジュールは
# base か `NOT_IN_BASE`（理由付き）のどちらかに必ず載る・両方には載らない・使われなくなった例外は外す。

SUBMODULE_ROOTS = ("scipy", "sklearn", "statsmodels")


def _production_submodules() -> set[str]:
    from tests.test_statsmodels_imports import _all_production_imports
    return {mod for (_, mod) in _all_production_imports(SUBMODULE_ROOTS) if "." in mod}


class TestSubmodulesAreProbed:
    def test_every_production_submodule_is_in_base_or_exempt(self):
        missing = sorted(_production_submodules() - _names("base") - set(chi.NOT_IN_BASE))
        assert not missing, (
            f"本番コードが読む子モジュールが deps_smoke に無い: {missing}。M-1・月次本体が読むなら "
            "scripts/check_heavy_imports.py の BASE_IMPORTS へ、読まないなら NOT_IN_BASE へ exempt: 理由付きで足す")

    def test_scan_finds_the_known_submodules(self):
        # 走査が空振りしていない（除外の書き損じで 0 件になっても上のテストは通ってしまう）。
        assert {"scipy.stats", "sklearn.linear_model", "statsmodels.regression.linear_model"} <= _production_submodules()

    def test_exemptions_have_reasons_are_used_and_stay_out_of_base(self):
        seen = _production_submodules()
        for name, why in chi.NOT_IN_BASE.items():
            assert why.startswith("exempt:") and why[len("exempt:"):].strip(), name
            assert name in seen, f"使われなくなった例外は外す: {name}"
            assert name not in _names("base"), name

    def test_submodules_follow_their_parent(self):
        names = [name for name, _ in chi.BASE_IMPORTS]
        for i, name in enumerate(names):
            if "." in name:
                parent = name.partition(".")[0]
                assert parent in names[:i], f"{name} は親 {parent} の後に置く"


class TestProbeVersion:
    def test_a_submodule_reports_its_parent_version(self, monkeypatch):
        parent, child = types.ModuleType("fakepkg_1350"), types.ModuleType("fakepkg_1350.sub")
        parent.__version__ = "9.9.9"
        monkeypatch.setitem(sys.modules, "fakepkg_1350", parent)
        monkeypatch.setitem(sys.modules, "fakepkg_1350.sub", child)
        assert chi.probe("fakepkg_1350.sub") == ("ok", "9.9.9")

    def test_a_missing_module_is_still_a_skip(self):
        assert chi.probe("fakepkg_1350_absent.sub")[0] == "skip"


class TestMain:
    @pytest.fixture
    def probed(self, monkeypatch):
        """probe / warm_jax を記録係に差し替える（本物の import をしない）。"""
        calls: list[str] = []

        def probe(name):
            calls.append(name)
            return "ok", "1.0"

        def warm_jax():
            calls.append("jax.devices")
            return "ok", "devices=['cpu:0']"

        def warm_pytensor():
            calls.append("pytensor.function")
            return "ok", "cxx=''"

        monkeypatch.setattr(jax_import_guard, "install", lambda: None)
        monkeypatch.setattr(jax_import_guard, "substituted", lambda: ())
        monkeypatch.setattr(chi, "probe", probe)
        monkeypatch.setattr(chi, "warm_jax", warm_jax)
        monkeypatch.setattr(chi, "warm_pytensor", warm_pytensor)
        return calls

    def test_base_probes_only_the_base_and_skips_jax_devices(self, probed, capsys):
        assert chi.main(["--profile", "base"]) == 0
        assert probed == [name for name, _ in chi.BASE_IMPORTS]
        assert "jax" not in capsys.readouterr().out

    def test_no_argument_checks_everything(self, probed):
        assert chi.main() == 0
        assert probed == [name for name, _ in chi.PROFILES["inference"]] + ["jax.devices", "pytensor.function"]

    def test_base_does_not_compile_pytensor(self, probed):
        assert chi.main(["--profile", "base"]) == 0
        assert "pytensor.function" not in probed

    def test_a_pytensor_compile_failure_fails_and_points_to_the_flag(self, probed, monkeypatch, capsys):
        """#1352 の再現: import は全部通るのに、compile の段（lazylinker のリンク）で落ちる。"""
        monkeypatch.setattr(chi, "warm_pytensor",
                            lambda: ("error", "cxx='/usr/bin/g++' CompileError: ld returned 1 exit status"))
        assert chi.main([]) == 1
        out = capsys.readouterr().out
        assert "pytensor.function: cxx='/usr/bin/g++' CompileError" in out
        assert "PYTENSOR_FLAGS=cxx=" in out
        assert "Smart App Control" not in out     # 型の違う案内を出さない（SAC の話ではない）

    def test_an_import_failure_still_gets_the_sac_advice(self, probed, monkeypatch, capsys):
        monkeypatch.setattr(chi, "probe",
                            lambda name: ("error", "ImportError: blocked") if name == "jax" else ("ok", "1.0"))
        assert chi.main([]) == 1
        out = capsys.readouterr().out
        assert "Smart App Control" in out and "PYTENSOR_FLAGS" not in out

    def test_base_ignores_a_blocked_jax(self, monkeypatch, probed):
        """#789 の再現: jax が遮断されていても base は通る（使わない部品で落ちない）。"""
        monkeypatch.setattr(chi, "probe",
                            lambda name: ("error", "ImportError: blocked") if name == "jax"
                            else ("ok", "1.0"))
        assert chi.main(["--profile", "base"]) == 0
        assert chi.main([]) == 1

    def test_unknown_profile_is_rejected(self, probed):
        with pytest.raises(SystemExit):
            chi.main(["--profile", "everything"])


# ── PyTensor は compile まで踏み込む（#1352）──────────────────────────────────────
#
# C のコンパイル（lazylinker）は import では起きず、関数を compile して初めて起きる。CI は pytensor を入れない
# ので偽のモジュールで縛る（実物の確認は WSL で `check_heavy_imports` を回す・docs/GOTCHAS.md）。

class _Sym:
    """`2.0 * x` と `.sum()` を受けるだけの記号。"""

    def __rmul__(self, other):
        return self

    def sum(self):
        return self


class CompileError(Exception):
    """pytensor.link.c.exceptions.CompileError の代役（ImportError ではない＝make_vm が握らない）。"""


def _fake_pytensor(monkeypatch, cxx, function):
    calls = []
    pkg = types.ModuleType("pytensor")
    pkg.config = types.SimpleNamespace(cxx=cxx)

    def _function(inputs, outputs, mode=None):
        calls.append(mode)
        return function(inputs, outputs)

    pkg.function = _function
    tensor = types.ModuleType("pytensor.tensor")
    tensor.dvector = lambda name: _Sym()
    pkg.tensor = tensor
    monkeypatch.setitem(sys.modules, "pytensor", pkg)
    monkeypatch.setitem(sys.modules, "pytensor.tensor", tensor)
    return calls


class TestWarmPytensor:
    def test_compiles_in_the_mode_pymc_uses_for_the_initial_point(self, monkeypatch):
        calls = _fake_pytensor(monkeypatch, "", lambda i, o: (lambda v: 6.0))
        assert chi.warm_pytensor() == ("ok", "cxx=''")
        assert calls == ["FAST_COMPILE"]

    def test_a_compile_error_is_a_failure_naming_the_compiler(self, monkeypatch):
        def boom(i, o):
            raise CompileError("Compilation failed (return status=1):\n/usr/bin/g++ -shared " + "-m" * 500 +
                               "\n/usr/bin/ld: libpython3.13.a(obmalloc.o): relocation R_X86_64_TPOFF32"
                               "\n/usr/bin/ld: failed to set dynamic section sizes: bad value"
                               "\ncollect2: error: ld returned 1 exit status\n")
        _fake_pytensor(monkeypatch, "/usr/bin/g++", boom)
        state, detail = chi.warm_pytensor()
        assert state == "error"
        assert detail.startswith("cxx='/usr/bin/g++' CompileError:")
        # 原因は末尾の ld の行に出る。g++ の長い1行に押し出されず、ログの1行に収まる。
        assert "R_X86_64_TPOFF32" in detail and "bad value" in detail and "\n" not in detail

    def test_a_wrong_value_is_a_failure(self, monkeypatch):
        _fake_pytensor(monkeypatch, "", lambda i, o: (lambda v: 0.0))
        assert chi.warm_pytensor()[0] == "error"

    def test_missing_pytensor_is_not_checked(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "pytensor", None)
        assert chi.warm_pytensor() is None


# ── 版の照合（`--pins`・#1324）────────────────────────────────────────────────
#
# WSL2 の venv は Windows とは別に入れてある。依存の版を上げても import は通るので、照合しないと
# M-7 の計測が古い版で黙って走る。守る境界: `-r` をたどる・名前を正規化する・ずれと未導入を失敗にする・
# 固定値が取れないファイルを「ずれ 0 件」で通さない。

ROOT = Path(__file__).resolve().parents[1]


def _write(path, text):
    path.write_text(text, encoding="utf-8")
    return path


class TestParsePins:
    def test_follows_nested_requirements_relative_to_the_file(self, tmp_path):
        sub = tmp_path / "sub"
        sub.mkdir()
        _write(tmp_path / "base.txt", "numpy==2.4.5\n# コメント\n\nPyYAML==6.0.3  # 行末のコメント\n")
        top = _write(sub / "inference.txt", "-r ../base.txt\njax==0.10.2\n")
        pins = chi.parse_pins(top)
        assert pins == {"numpy": ("numpy", "2.4.5"), "pyyaml": ("PyYAML", "6.0.3"), "jax": ("jax", "0.10.2")}

    def test_later_lines_win_over_included_ones(self, tmp_path):
        _write(tmp_path / "base.txt", "numpy==2.4.5\n")
        top = _write(tmp_path / "top.txt", "-r base.txt\nnumpy==2.5.0\n")
        assert chi.parse_pins(top)["numpy"] == ("numpy", "2.5.0")

    def test_extras_markers_and_unpinned_lines(self, tmp_path):
        req = _write(tmp_path / "r.txt",
                     "uvicorn[standard]==0.46.0\n"
                     "colorama==0.4.6 ; sys_platform == 'win32'\n"
                     "requests>=2.0\n"
                     "-e .\n"
                     "--index-url https://example.invalid/simple\n")
        pins = chi.parse_pins(req)
        assert pins == {"uvicorn": ("uvicorn", "0.46.0"), "colorama": ("colorama", "0.4.6")}

    def test_a_cycle_of_includes_terminates(self, tmp_path):
        _write(tmp_path / "a.txt", "-r b.txt\nnumpy==1\n")
        _write(tmp_path / "b.txt", "--requirement=a.txt\nscipy==2\n")
        assert set(chi.parse_pins(tmp_path / "a.txt")) == {"numpy", "scipy"}

    def test_names_are_normalized(self):
        assert chi.normalize_name("typing_extensions") == chi.normalize_name("Typing-Extensions")
        assert chi.normalize_name("zope.interface") == "zope-interface"

    def test_the_real_inference_requirements_include_both_layers(self):
        """実物の requirements-inference.txt から、直書き（jax）と `-r` の先（numpy）の両方が取れる。"""
        pins = chi.parse_pins(ROOT / "requirements-inference.txt")
        assert "jax" in pins and "numpyro" in pins
        assert "numpy" in pins and "psycopg2-binary" in pins


class TestCheckPins:
    PINS = {"numpy": ("numpy", "2.4.5"), "jax": ("jax", "0.10.2"), "pymc": ("pymc", "5.28.5")}

    def test_matching_versions_report_nothing(self):
        installed = {"numpy": "2.4.5", "jax": "0.10.2", "pymc": "5.28.5"}
        assert chi.check_pins(self.PINS, version_of=installed.get) == []

    def test_mismatch_and_missing_are_both_reported_with_the_versions(self):
        installed = {"numpy": "2.3.0", "jax": "0.10.2"}
        problems = chi.check_pins(self.PINS, version_of=installed.get)
        assert problems == ["numpy: 固定値 2.4.5 / 実際 2.3.0", "pymc: 固定値 5.28.5 / 未導入"]


class TestMainWithPins:
    @pytest.fixture
    def quiet(self, monkeypatch):
        monkeypatch.setattr(jax_import_guard, "install", lambda: None)
        monkeypatch.setattr(jax_import_guard, "substituted", lambda: ())
        monkeypatch.setattr(chi, "probe", lambda name: ("ok", "1.0"))
        monkeypatch.setattr(chi, "warm_jax", lambda: ("ok", "devices=['cpu:0']"))
        monkeypatch.setattr(chi, "warm_pytensor", lambda: ("ok", "cxx=''"))

    def test_a_drifted_version_fails_even_when_every_import_works(self, quiet, monkeypatch, tmp_path, capsys):
        req = _write(tmp_path / "r.txt", "numpy==2.4.5\njax==0.10.2\n")
        monkeypatch.setattr(chi, "installed_version", {"numpy": "2.4.5", "jax": "0.9.0"}.get)
        assert chi.main(["--pins", str(req)]) == 1
        out = capsys.readouterr().out
        assert "jax: 固定値 0.10.2 / 実際 0.9.0" in out
        assert "pip install -r" in out

    def test_matching_versions_pass(self, quiet, monkeypatch, tmp_path, capsys):
        req = _write(tmp_path / "r.txt", "numpy==2.4.5\n")
        monkeypatch.setattr(chi, "installed_version", {"numpy": "2.4.5"}.get)
        assert chi.main(["--pins", str(req)]) == 0
        assert "版も固定値どおり" in capsys.readouterr().out

    def test_a_file_without_pins_is_a_failure_not_a_pass(self, quiet, tmp_path):
        """取り違えたファイルを「ずれ 0 件」で通さない（空を返すと全件失敗が隠れるのと同型）。"""
        req = _write(tmp_path / "r.txt", "# 空\nrequests>=2\n")
        assert chi.main(["--pins", str(req)]) == 1

    def test_a_missing_file_is_a_failure(self, quiet, tmp_path):
        assert chi.main(["--pins", str(tmp_path / "nope.txt")]) == 1

    def test_without_pins_versions_are_not_compared(self, quiet, monkeypatch):
        """Windows の deps_smoke と月次は `--pins` を付けない＝従来どおり import だけを見る。"""
        monkeypatch.setattr(chi, "installed_version", lambda name: pytest.fail("照合していないのに版を読んだ"))
        assert chi.main([]) == 0
