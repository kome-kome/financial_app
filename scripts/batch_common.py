"""ローカル駆動バッチの共通基盤（Issue #503 Phase 2 / #504）。

## なぜ切り出すか

正本がローカルへ移り（#503・ADR-0038）、GHA が回していた定期実行はすべてこちら側へ来た。
日次（`run_nightly.py`）と月次（`run_monthly.py`）は cadence も中身も違うが、**「走らなかった
ことを検知する」ための骨格は同じ**である:

- ステップ間で止めない（片方の失敗で全部落とすと、翌朝分かるのが最初の失敗だけになる）
- `app_settings` へ足跡を残す（失敗より「そもそも起動しなかった」の方が静かで危ない）
- 失敗は `gh issue create` で起票する。**ただし通知の失敗が本業を止めることは無い**
- 長時間ステップは heartbeat を刻む（**無音は「順調」と「死亡」を区別しない**・#522）

この骨格を2本にコピーすると、片方だけ直す事故が必ず起きる（このリポジトリでは
`XBRL_MAP` の手書き・`DEFAULT_MACRO_FEATURES` の並び・`27週` の導出などで繰り返し
「唯一の源を持つ」形へ寄せてきた）。ここが唯一の源になる。

## 各バッチが持つのは「何を回すか」だけ

`BatchSpec` に名前・ログ接頭辞・`app_settings` のキー・Issue の文面を、`steps_for()` に
実行するコマンド列を書く。それ以外（順序を守る・失敗を数える・ログを綴じる）は本モジュール。

出力は ASCII 記号のみ（Windows cp932 リダイレクト対策）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional, Sequence

ROOT = Path(__file__).resolve().parents[1]
LOG_DIR = ROOT / ".logs"

# 実行中マーカー（repo 直下・副作用なし）。`python -m scripts.run_*` は repo 直下を cwd に
# 走るので import できるが、直接パス実行（`python scripts/run_*.py`）でも落ちないよう通す。
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import batch_activity  # noqa: E402
import batch_history  # noqa: E402
import jax_import_guard  # noqa: E402
from scripts import batch_gate  # noqa: E402

# 失敗を起票するときのラベル（GHA の notify-failure と同じ運用に載せる）。
ISSUE_LABELS = ("ops", "priority:high")

# 子の待ち合わせ中に経過を刻む間隔（Issue #522）。**無音は「順調」と「死亡」を区別しない**。
HEARTBEAT_SEC = 300.0
# heartbeat 行の目印。END 行の要約（`_tail_since`）はこの行を進捗と見なさない。
HEARTBEAT_MARK = "[heartbeat]"
# END 行の要約を作るためにログの末尾から読むバイト数（Issue #521）。
# 全量を読むと、直結にした意味（数時間ぶんをディスクへ流す）が END 行の瞬間に消える。
TAIL_BYTES = 8192

# ── ほかの処理との重なり（PC の利用など）──────────────────────────────────────
# 区間（heartbeat の間隔）のどこかで、ほかの処理がこのコア数を超えて使っていたら「重なった」とする。
# 1 コアの取り合いは、全コアを使う計算（MCMC・探索）の所要を延ばしうる（#1388）。画面で作業して
# いる間の機械全体は 6 コアの 44% だった（2026-12-15 実測・このセッションの作業を含む）。
OVERLAP_CORES = 1.0
# これより短い区間は「最大」の判定に使わない（数秒の揺れを 5 分ぶんの重さに読まない）。段全体の平均には入れる。
OVERLAP_MIN_INTERVAL_SEC = 60.0
# ステップのために働く別プロセス。「ほか」から外し、名前を付けて別に出す（小文字で照らす）。
DB_PROCESS_NAMES = ("postgres.exe", "postgres")
# WSL の VM。**WSL で走るステップのときだけ**自分の分とみなす（Windows のステップにとってはほかの処理）。
WSL_VM_PROCESS_NAMES = ("vmmemwsl", "vmmem", "vmmem.exe")
# 重なった段に付ける印（終わりの一覧と WARN 行）。
OVERLAP_MARK = "PC の利用やほかの処理と重なった"

# ステップの時間予算を超えたときの exit code（Issue #530）。GNU `timeout` の慣例に合わせる。
# 既存の 126（ログハンドルが無い）/ 127（起動できない）と衝突しない値を選んでいる。
TIMEOUT_EXIT = 124
# 予算超過で kill したあと、子が終わるのを待つ猶予（秒）。ここを待たないとゾンビが残る。
KILL_GRACE_SEC = 30.0
# 予算の締切を子へ伝える環境変数（Issue #638・ADR-0054）。**打ち切りは猶予を与えない**
# （Windows は `taskkill /F /T`）ので、途中経過を残したい子は自分で畳むしかない。その判断に
# 要る唯一の情報がこの時刻。読む側は `hyperparameter_search.resolve_deadline()`。
ENV_DEADLINE = "FINAPP_STEP_DEADLINE_UTC"
# Σ予算と窓の差として最低限空けておく分数（Issue #530）。予算の合計をぴったり窓に
# 合わせると、起動のオーバーヘッドや1ステップの端数で最後のステップが窓から溢れる。
WINDOW_MARGIN_MIN = 30.0

# 絶対時刻の締切（`Step.deadline_at`・#1114）を持つステップを起動する最低限の残り（分）。これ未満だと、起動して
# 「今日は測れない」と判断するだけの間に締切を踏み、打ち切り（＝失敗）として起票されうる。
DEADLINE_MIN_START_MIN = 5.0

# ── WSL2（Linux 側）で起動するステップ（#1316・ADR-0080）──────────────────────────
# Smart App Control（SAC）が jaxlib の `.pyd` を評判で遮断し続けた（2026-11-23〜・部品は毎回変わる）ので、
# jax を使う仕事は WSL2 で回す。SAC は Windows の部品を見る仕組みで、WSL の中の Linux の部品は止めない
# （2026-11-27 に WSL では `check_heavy_imports` が exit 0）。コードは元のフォルダ（`/mnt/c/...`）を
# そのまま読み、venv だけ Linux のホームに置く。作り方は docs/GOTCHAS.md「ローカルバッチの実行環境」。
RUNNER_NATIVE = "native"
RUNNER_WSL = "wsl"
WSL_DISTRO = "Ubuntu-24.04"
# Linux のホームからの相対パス。ユーザー名をリポジトリへ書かない（公開）ので `$HOME` で解く。
WSL_VENV = "finapp-venv"
# `wsl_argv` が `sh -c` の `$0` に置く名前。ここより後ろが python へ渡る引数（`python_args` が使う）。
WSL_ARG0 = "finapp"
# WSL の venv の版を照合する固定値（`check_heavy_imports --pins`・#1324）。WSL の venv は Windows とは別に
# 入れてあり、依存の版を上げても import は通るので、ずれが失敗として現れない。日中枠（`run_daytime`）と
# 月次の macro_beta（`run_monthly_beta`・#1323）が同じ値を使うのでここに置く。Windows の deps_smoke には付けない。
WSL_PINS = "requirements-inference.txt"
# Linux の既定の時刻帯は UTC。08:00 JST は前日の 23:00 UTC なので、「今日」を使うコードが期を取り違えうる。
WSL_TZ = "Asia/Tokyo"
# WSL の中の git へ渡す設定（`GIT_CONFIG_COUNT` / `GIT_CONFIG_KEY_n` / `GIT_CONFIG_VALUE_n`・#1343）。
# 作業ツリーは Git for Windows が CRLF で書いていて、`core.autocrlf=true` は Windows のシステム設定
# （`C:/Program Files/Git/etc/gitconfig`）にしか無い。WSL の git はそれを読まないので、改行の違いだけで
# 全ファイルを変更と数え、`nightly_scores._code_version` が未コミットの変更が無くても `+dirty` を返していた
# （2026-11-30 実測: WSL 528 件・`-c core.autocrlf=true` で 0 件・Windows 0 件）。
WSL_GIT_CONFIG = (("core.autocrlf", "true"),)
# WSL の PyTensor は C コンパイルを使わない（`cxx` を空に・#1352）。WSL の Python は `--enable-optimizations`
# だけでビルドしてあり共有の libpython が無い。PyTensor は `sysconfig` の `LDLIBRARY` から `-lpython3.13` を
# 付けて C 拡張（lazylinker）をリンクするので静的な `libpython3.13.a` を掴み、`ld` が `R_X86_64_TPOFF32 ...
# can not be used when making a shared object` で落ちる（2026-12-02 の月次 macro_beta・初期点の compile で）。
# Windows には g++ が無く、PyTensor は最初から C 無しで回っていた＝この値で WSL を Windows と同じ条件に揃える。
# サンプリングは JAX へ変換されるので速さは変わらない（ADR-0002 の実測・#512）。人が渡した値があれば消さない。
WSL_PYTENSOR_FLAGS = "cxx="
# Linux 側へ渡す環境変数（`WSLENV`）。締切（`ENV_DEADLINE`）が届かないと子が自分で畳めない（ADR-0054）。
# `FINAPP_DB_TARGET` / `FINAPP_JOB` も `FINAPP_` で拾う。`GIT_CONFIG_` は上の git の設定。
WSL_PASS_PREFIXES = ("FINAPP_", "GIT_CONFIG_")
WSL_PASS_NAMES = ("PYTHONUNBUFFERED", "PYTHONIOENCODING", "TZ", "PYTENSOR_FLAGS")

# 部品を止められて落ちた段を WSL2 で回し直した印（`Step.wsl_fallback`・#1602）。END 行の後の行と終わりの一覧に出す。
# **文言を変えない**——「何日 WSL2 で回ったか」はこの文字列でログを数える（ADR-0080 の見直しの条件）。
WSL_RERUN_MARK = "WSL2 で回し直した"
# 計算は終わったが収束ゲートに落ちて隔離された段の印（#609・#1632）。終わりの一覧に出す。exit は子の値のまま＝失敗。
QUARANTINE_MARK = "計算は終わったが収束の検査で不採用"
# 足跡だけを WSL2 で書くときの上限（秒）。止まっている WSL2 を起こすところから数えて 9〜31 秒（GUI の実測・ADR-0080）。
WSL_FOOTPRINT_TIMEOUT_SEC = 300.0
FOOTPRINT_OK, FOOTPRINT_FAILED = "ok", "failed"


def to_wsl_path(path) -> str:
    """Windows の絶対パス（`C:\\a\\b`）を WSL の `/mnt/c/a/b` へ直す純関数。ドライブ名の無いパスは区切りだけ直す。"""
    s = str(path)
    m = re.match(r"^([A-Za-z]):[\\/]*(.*)$", s)
    if not m:
        return s.replace("\\", "/")
    rest = m.group(2).replace("\\", "/").rstrip("/")
    return f"/mnt/{m.group(1).lower()}" + (f"/{rest}" if rest else "")


def wsl_argv(args: Sequence[str], root: Path = ROOT) -> tuple[str, ...]:
    """venv の python へ渡す引数 `args` を、WSL の中でリポジトリ直下を cwd にして起動する argv にする（純関数）。

    `--exec` はシェルを通さないので `~` も `$HOME` も展開されない。`sh -c 'exec "$HOME/..." "$@"'` で
    venv の python を解き、引数は `"$@"` でそのまま渡す（引数の中身をシェルに解釈させない）。`finapp` は `$0`。
    """
    return ("wsl.exe", "-d", WSL_DISTRO, "--cd", to_wsl_path(root), "--exec",
            "sh", "-c", f'exec "$HOME/{WSL_VENV}/bin/python" "$@"', WSL_ARG0, *args)



def wsl_env(env: dict) -> dict:
    """WSL のステップへ渡す環境変数（純関数）。`TZ`・git の設定・`PYTENSOR_FLAGS` を足し、Linux 側へ渡す名前を
    `WSLENV` に並べる。

    `WSLENV` に無い変数は Linux 側へ届かない。`/u` は「Windows から WSL を起動するときだけ渡す」の印。
    既に `WSLENV` にある名前は重ねない（人が足した設定を消さない）。git の設定も、既に `GIT_CONFIG_COUNT`
    があればその番号の後ろへ続けて足す（人の設定を消さない・同じキーは後ろが勝つ）。`PYTENSOR_FLAGS` も
    人が渡していればそのまま（その値で C コンパイルが通るかは `deps_smoke` が確かめる・#1352）。
    """
    out = dict(env)
    out["TZ"] = WSL_TZ
    out.setdefault("PYTENSOR_FLAGS", WSL_PYTENSOR_FLAGS)
    n = int(out.get("GIT_CONFIG_COUNT") or 0)
    for i, (key, value) in enumerate(WSL_GIT_CONFIG, start=n):
        out[f"GIT_CONFIG_KEY_{i}"] = key
        out[f"GIT_CONFIG_VALUE_{i}"] = value
    out["GIT_CONFIG_COUNT"] = str(n + len(WSL_GIT_CONFIG))
    names = sorted(k for k in out if k.startswith(WSL_PASS_PREFIXES) or k in WSL_PASS_NAMES)
    existing = [x for x in out.get("WSLENV", "").split(":") if x]
    have = {x.split("/")[0] for x in existing}
    out["WSLENV"] = ":".join(existing + [f"{k}/u" for k in names if k not in have])
    return out


def blocked_by_windows(text) -> bool:
    """Windows（Smart App Control）に部品を止められた文言が `text` にあるか（#1602）。

    文言は OS から取る（`jax_import_guard.block_message`・書き写さない）。**部品の名前では見分けない**——止められる
    部品は日によって変わる（2026-12-27 は psycopg2 と statsmodels が同時に止まった）。Windows 以外では常に False。
    """
    message = jax_import_guard.block_message()
    return bool(message) and message in str(text)


def terminate_wsl(echo=None, run=None) -> None:
    """WSL のディストリビューションごと止める（予算超過の打ち切りの後・#1316）。例外は投げない。

    `wsl.exe` を `taskkill /T` で落としても、Linux 側のプロセスは残りうる（消えるのは Windows 側の中継だけ）。
    残ると、予算で切ったはずの計算が翌日の仕事と並走する（翌日の仕事の所要が延びて窓を外れる・#1388）。
    `--terminate` はそのディストリビューションの全プロセスを止める——日中枠の仕事のほかに Linux 側で
    走らせるものは無い前提で、人が開いた WSL の画面も閉じる。
    """
    run = run or subprocess.run
    try:
        run(["wsl.exe", "--terminate", WSL_DISTRO],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=KILL_GRACE_SEC)
    except Exception as e:      # noqa: BLE001 — 止められなくてもバッチは続ける。黙らせず1行で出す
        if echo:
            echo(f"[warn] wsl --terminate に失敗（{e}）。Linux 側の計算が残っているかもしれない")


def _mem_line(root_pid: Optional[int] = None) -> str:
    """heartbeat / env 行へ載せるメモリ実測。**測れなくてもバッチを止めない**。

    `root_pid` はステップの子プロセス。**ツリー合計で測る**必要がある——`venv` の
    `python.exe` はランチャースタブで、`Popen` が持つ pid を単体で測ると実体が GB 級でも
    4MB と返る（`sysmem._win_process_tree` 参照）。
    """
    try:
        import sysmem
        return sysmem.format_line(root_pid)
    except Exception as e:      # noqa: BLE001 — 計測は本業ではない。失敗も黙らせず1行で出す
        return f"mem 測定不可（{type(e).__name__}）"


class OverlapMeter:
    """1 ステップのあいだ、**ほかの処理が使った CPU** を区間ごとに積む（`sysmem.split_cpu`）。

    なぜ CPU か: バッチは S4U のセッション0で走り、キーボード・マウスの操作はそこから見えない
    （sysmem の docstring・GOTCHAS）。それに結果や所要を変えるのは触れたことではなく、計算資源の
    取り合い。区間ごとに見るのは、8 時間の段の平均に 10 分の重い作業が埋もれるから。

    「自分」は `root_pid`（バッチの親）とその子孫。DB のサーバーと、WSL で走る段の VM は
    「ほか」から外して別に出す。**例外を投げない**——計測の失敗でステップの成否を変えない。
    """

    def __init__(self, root_pid: int, *, wsl: bool = False, table=None, clock=None,
                 ncpu: Optional[int] = None, avail=None):
        import time

        self.root_pid = root_pid
        self.wsl = wsl
        self.error: Optional[str] = None
        self.intervals: list[dict] = []
        self.min_avail: Optional[float] = None
        self.vm_seen = False
        self._clock = clock or time.monotonic
        self._helpers = {name: "DB" for name in DB_PROCESS_NAMES}
        if wsl:
            self._helpers.update({name: "WSL" for name in WSL_VM_PROCESS_NAMES})
        try:
            import sysmem
            self._table = table or sysmem.cpu_table
            self._split = sysmem.split_cpu
            self.ncpu = ncpu or sysmem.cpu_count()
            self._avail = avail or sysmem.available_mb
        except Exception as e:      # noqa: BLE001 — 計測は本業ではない
            self._table = self._split = self._avail = None
            self.ncpu = ncpu or 1
            self.error = type(e).__name__
        self._prev = self._read()
        self._t = self._clock()
        self._note_avail()

    def _read(self):
        if self._table is None:
            return None
        try:
            got = self._table()
        except Exception as e:      # noqa: BLE001
            self.error = type(e).__name__
            return None
        if got is None and self.error is None:
            self.error = "CPU の表が読めない"
        return got

    def _note_avail(self) -> None:
        try:
            value = self._avail() if self._avail else None
        except Exception:           # noqa: BLE001
            value = None
        if value is not None and (self.min_avail is None or value < self.min_avail):
            self.min_avail = value

    def sample(self) -> Optional[dict]:
        """前回からの区間を 1 つ積んで返す。測れなければ None。"""
        cur = self._read()
        now = self._clock()
        self._note_avail()
        prev, self._prev = self._prev, cur
        start, self._t = self._t, now
        if cur is None or prev is None:
            return None
        try:
            split = self._split(prev, cur, self.root_pid, self._helpers)
        except Exception as e:      # noqa: BLE001
            self.error = type(e).__name__
            return None
        if self.wsl and any(name.lower() in WSL_VM_PROCESS_NAMES for _pp, name, _c in cur.values()):
            self.vm_seen = True
        interval = {"wall": now - start, **split}
        self.intervals.append(interval)
        return interval

    def last_cores(self) -> Optional[float]:
        """直近の区間で、ほかの処理が使ったコア数（heartbeat 行へ載せる）。"""
        if not self.intervals or self.intervals[-1]["wall"] <= 0:
            return None
        return self.intervals[-1]["others"] / self.intervals[-1]["wall"]

    def result(self) -> dict:
        """段全体のまとめ。`overlapped` は、判定に使える区間のどれかか段全体の平均が線を超えたか。"""
        ivs = [iv for iv in self.intervals if iv["wall"] > 0]
        if not ivs:
            return {"measured": False, "overlapped": False}
        wall = sum(iv["wall"] for iv in ivs)
        mean = sum(iv["others"] for iv in ivs) / wall
        judged = [iv for iv in ivs if iv["wall"] >= OVERLAP_MIN_INTERVAL_SEC]
        cores = [iv["others"] / iv["wall"] for iv in judged]
        hot = sum(1 for c in cores if c >= OVERLAP_CORES)
        worst = max(judged, key=lambda iv: iv["others"] / iv["wall"]) if judged else None
        if worst is None:
            max_cores = mean
            by_name: dict[str, float] = {}
            for iv in ivs:
                for name, sec in iv["others_by_name"].items():
                    by_name[name] = by_name.get(name, 0.0) + sec
            top_wall = wall
        else:
            max_cores, by_name, top_wall = max(cores), worst["others_by_name"], worst["wall"]
        helpers: dict[str, float] = {}
        for iv in ivs:
            for label, sec in iv["helpers"].items():
                helpers[label] = helpers.get(label, 0.0) + sec
        top = sorted(((name, sec / top_wall) for name, sec in by_name.items()), key=lambda x: -x[1])[:3]
        return {"measured": True, "overlapped": hot > 0 or mean >= OVERLAP_CORES,
                "mean_cores": mean, "max_cores": max_cores, "own_cores": sum(iv["own"] for iv in ivs) / wall,
                "helpers": {label: sec / wall for label, sec in helpers.items()},
                "hot": hot, "n_judged": len(judged), "n": len(ivs), "top": top}

    def lines(self, step_name: str) -> list[str]:
        """END 行の直後に書く行。重なったら WARN 行を足す。"""
        ts = utc_now_iso()
        res = self.result()
        if not res["measured"]:
            return [f"[{ts}] PC    {step_name}: 測れない（{self.error or '区間が無い'}）"]

        def pct(c: float) -> str:
            return f"{c / self.ncpu * 100:.0f}%"

        helpers = "".join(f"・{label} {c:.2f}コア" for label, c in sorted(res["helpers"].items()))
        vm = "・WSL の VM が見えない（ほかの処理に混ざっているかもしれない）" if self.wsl and not self.vm_seen else ""
        mem = "?" if self.min_avail is None else f"{self.min_avail / 1024:.1f}GB"
        out = [f"[{ts}] PC    {step_name}: ほかの処理 平均 {res['mean_cores']:.2f}コア（{pct(res['mean_cores'])}）"
               f"・最大 {res['max_cores']:.2f}コア（{pct(res['max_cores'])}）"
               f" | 自分 {res['own_cores']:.2f}コア{helpers}{vm}"
               f" | 空きメモリ最小 {mem}（{self.ncpu}コア中・{res['n']}区間）"]
        if res["overlapped"]:
            top = "・".join(f"{name} {c:.2f}" for name, c in res["top"]) or "内訳なし"
            where = f"{res['hot']}/{res['n_judged']} 区間" if res["n_judged"] else "段全体の平均"
            out.append(f"[{ts}] WARN  {step_name}: ほかの処理が {OVERLAP_CORES:g} コア分を超えた"
                       f"（{where}・最大 {res['max_cores']:.2f}コア・その区間の上位 {top}）。"
                       f"{OVERLAP_MARK}ので、所要や結果が変わったかもしれない")
        return out


class _UnmeasuredMeter:
    """`OverlapMeter` を作れなかったときの代わり。「測れない」と 1 行だけ残す。"""

    def __init__(self, why: str):
        self.why = why

    def sample(self):
        return None

    def last_cores(self):
        return None

    def result(self) -> dict:
        return {"measured": False, "overlapped": False}

    def lines(self, step_name: str) -> list[str]:
        return [f"[{utc_now_iso()}] PC    {step_name}: 測れない（{self.why}）"]


def _start_meter(wsl: bool):
    try:
        return OverlapMeter(os.getpid(), wsl=wsl)
    except Exception as e:          # noqa: BLE001 — 計測は本業ではない
        return _UnmeasuredMeter(type(e).__name__)


def _quiet(fn, default=None):
    """計測の呼び出しを包む。**例外でステップを落とさない**。"""
    try:
        return fn()
    except Exception:               # noqa: BLE001
        return default


def summary_line(name: str, code: int, mark: Optional[str]) -> str:
    """終わりの一覧の 1 行。重なった段・WSL2 で回し直した段・不採用の段には印を付ける（`Runner.marks`）。"""
    mark = f"  [{mark}]" if mark else ""
    return f"  {'OK    ' if code == 0 else 'FAILED'} {name} (exit={code}){mark}"


@dataclass(frozen=True)
class Step:
    """1ステップぶんの実行単位。`why` は失敗時のログに出す＝何が止まったかを言葉で残す。

    `budget_min` は**このステップに許す分数**（Issue #530）。None なら無期限。

    予算が要るのは、バッチ全体の窓（タスクスケジューラの `ExecutionTimeLimit`）が
    **1ステップに食い尽くされうる**から。窓の終わりに来る打ち切りは「失敗」として現れず
    （タスクスケジューラがプロセスを止めるだけで `record_footprint` も `notify` も走らない）、
    後ろのステップは走った形跡すら残さずに消える——2026-09-01 の月次で `macro_beta` が
    16時間を食い、`tune:*` 3本が一度も起動しない、というのが実際に起きようとしていた形
    （#512 の実測: GHA 116分に対しローカルは741.5分でも未完走）。

    予算で切れば、それは `TIMEOUT_EXIT` を返す**普通の失敗**になる＝足跡・起票の経路に乗り、
    後続ステップはそのまま走る。

    `deadline_at` は**絶対時刻の締切**（UTC・#1114）。「前のステップが早く終わった残りを使う」ステップのためのもので、
    分数の予算では表せない（予算は「始まってから何分」なので、残りの長さが実行するまで決まらない）。`budget_min` と
    併せて渡せば早い方で切る。始まる時点で残りが `DEADLINE_MIN_START_MIN` 未満なら**走らせずに 0 を返す**——残りを使う
    ステップは「残りが無ければ今日はやらない」が正常で、起動して即打ち切れば失敗として起票されてしまう。
    `window_problem` は `deadline_at` だけのステップを Σ予算に数えない（締切が窓の内側なら、はみ出しようが無い）ので、
    **締切を窓の終わり（起動時刻 + 窓 − マージン）より後へ置かないのは呼び出し側の責任**。

    `runner` は `RUNNER_WSL` なら WSL2 の中で走るステップ（#1316）。`argv` は呼び出し側が `wsl_argv` で
    組み立てる。ここで変わるのは子へ渡す環境変数（`wsl_env`）、heartbeat のメモリ表示、打ち切りの後の
    `terminate_wsl` の3つ。

    `wsl_fallback` は、Windows に部品を止められて落ちたときだけ WSL2 で1回回し直してよい印（#1602・
    `Runner.run`）。**途中からやり直しても同じ結果になる処理にだけ付ける**。既定は False——日中枠の計測は
    過去の Windows の結果と比べるものがあり、黙って環境を替えると比べる相手がずれる。
    """
    name: str
    argv: tuple[str, ...]
    why: str
    budget_min: Optional[float] = None
    deadline_at: Optional[datetime] = None
    runner: str = RUNNER_NATIVE
    wsl_fallback: bool = False


@dataclass(frozen=True)
class BatchSpec:
    """バッチ1本ぶんの識別情報。実行するコマンド列は `steps` として別に渡す。"""
    name: str            # ログ・引数説明に出す名前（「夜間バッチ」など）
    log_prefix: str      # .logs/<prefix>_YYYYMMDD.log
    key_run: str         # app_settings: 最後に走った時刻（成否によらず）
    key_success: str     # app_settings: 最後に全ステップ成功した時刻
    job_label: str       # FINAPP_JOB（Egress 台帳の帰属ラベル・#478）
    issue_title: str     # 失敗時の Issue 件名。"{failed}" を含めること
    headline: str        # Issue 本文の1行目
    # 門（`batch_gate`・ADR-0090）に渡す窓と待ち上限（分）。本番の SPEC は各 `run_*.py` の
    # `WINDOW_MIN` / `WAIT_MAX_MIN` を渡す（`tests/test_batch_gate.py` が照合する）。既定は
    # 「窓を持たない・待たない」＝テストが作る仮のバッチ用。
    window_min: Optional[float] = None
    wait_max_min: float = 0.0


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log_path(prefix: str, now: Optional[datetime] = None) -> Path:
    """日次ローテートのログパス。日付は**ローカル時刻**で切る（人が翌朝見るため）。"""
    stamp = (now or datetime.now()).strftime("%Y%m%d")
    return LOG_DIR / f"{prefix}_{stamp}.log"


def _proc_tail(proc) -> str:
    """`subprocess.Popen` を差し替えたテスト用のフォールバック要約行。

    実運用では子の出力をログへ直結する（`Runner.run`）ので `proc.stdout` は None で、
    要約は `_tail_since` がログから読む。テストが stdout 文字列付きの偽プロセスへ
    差し替えたときだけここが効く。
    """
    text = getattr(proc, "stdout", None) or getattr(proc, "stderr", None) or ""
    if not isinstance(text, str):
        return ""
    lines = text.strip().splitlines()
    return lines[-1] if lines else ""


def kill_tree(proc, echo=None) -> None:
    """子を**プロセスツリーごと**終わらせる（Issue #530）。例外は投げない。

    Windows で `proc.kill()` だけでは足りない: venv の `python.exe` は**ランチャースタブ**で、
    CPU を持つ実体は子 PID の側にいる（#512 の調査でスタブの CPU 0秒を見て「ハングしている」と
    誤読しかけた実例がある）。スタブだけ殺すと実体が走り続け、予算で切ったつもりの計算が
    次のステップと CPU を奪い合う。`taskkill /T` でツリーごと落とせば、親の `wait()` も素直に返る。

    POSIX では `terminate()`（SIGTERM）で猶予を与えてから `kill()`。こちらはテストが走る
    CI（ubuntu）の経路でもある。
    """
    def _say(msg: str) -> None:
        if echo:
            echo(msg)

    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=KILL_GRACE_SEC)
            return
        except Exception as e:      # noqa: BLE001 — kill に失敗してもバッチは続ける
            _say(f"[warn] taskkill に失敗（{e}）。kill() へフォールバックする")
    try:
        proc.terminate()
        proc.wait(timeout=KILL_GRACE_SEC)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except Exception:           # noqa: BLE001
            pass
    except Exception as e:          # noqa: BLE001
        _say(f"[warn] 子を終了できなかった: {e}")


class Runner:
    """ステップ実行とログ出力。テストから差し替えられるよう subprocess を1箇所に閉じる。"""

    def __init__(self, log: Path, echo=print, heartbeat_sec: float = HEARTBEAT_SEC,
                 on_beat: Optional[Callable[[str], None]] = None):
        self.log = log
        self.echo = echo
        self.heartbeat_sec = heartbeat_sec
        # ステップ開始と heartbeat のたびにステップ名で呼ぶ（実行中マーカー `batch_activity` の更新）。
        # 例外は握る——マーカーは画面の安全柵で、ステップの成否を左右させない。
        self.on_beat = on_beat
        self._fh = None
        # ほかの処理と重なった段の名前 → 印（`OverlapMeter`）。終わりの一覧に載せる。
        self.overlaps: dict[str, str] = {}
        # 部品を止められて WSL2 で回し直した段の名前 → 印（`run`・#1602）。これも終わりの一覧に載せる。
        self.reruns: dict[str, str] = {}
        # 収束ゲートに落ちて隔離された段の名前 → 印（`run`・#1632）。重なりの印だけだと、それが原因に読める。
        self.quarantines: dict[str, str] = {}

    def marks(self, step_name: str) -> Optional[str]:
        """終わりの一覧で段に付ける印（`summary_line`）。無ければ None。"""
        found = [d[step_name] for d in (self.reruns, self.quarantines, self.overlaps) if step_name in d]
        return "・".join(found) or None

    def _beat(self, step_name: str) -> None:
        if self.on_beat is None:
            return
        try:
            self.on_beat(step_name)
        except Exception:      # noqa: BLE001 — 安全柵の失敗でステップを落とさない
            pass

    def __enter__(self):
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.log.open("a", encoding="utf-8")
        return self

    def __exit__(self, *exc):
        if self._fh:
            self._fh.close()
        return False

    def write(self, line: str) -> None:
        """1行を echo とログの両方へ。**ログへ書けなくても例外にしない**（Issue #521）。

        閉じたハンドル（`with` の外で使い回された Runner）では `write`/`flush` が `ValueError`
        を投げる。ここで漏らすと START 行を書いた時点でステップループごと落ち、足跡も起票も
        走らない＝「黙って走らなかった」を検知するためのモジュールが、それ自体を起こす。
        echo は先に済ませるので、少なくとも標準出力には残る。
        """
        self.echo(line)
        if self._fh is None:
            return
        try:
            self._fh.write(line + "\n")
            self._fh.flush()
        except (OSError, ValueError):
            pass

    def run(self, step: Step) -> int:
        """1ステップ実行し exit code を返す。Windows に部品を止められて落ちた段は WSL2 で1回だけ回し直す（#1602）。

        回し直すのは `step.wsl_fallback` の段が、**自分の書いたログに遮断の文言を残して**落ちたときだけ。始める前に
        点検しないのは、止められる部品が日によって違い、点検の一覧に無い部品を見逃すから。別の理由の失敗と
        予算切れはそのまま返す。WSL2 でも落ちればその exit を返す＝今までどおり失敗として起票される。

        **回し直して成功しても黙らない**: 1回目の END 行（exit≠0）は残り、`[warn]` の行と終わりの一覧の印
        （`WSL_RERUN_MARK`）が付く。
        """
        pos = self._position()
        started = datetime.now(timezone.utc)
        code = self._run_once(step)
        if code not in (0, TIMEOUT_EXIT) and self._wrote_since(pos, batch_history.QUARANTINE_LINE):
            self.quarantines[step.name] = QUARANTINE_MARK
        # 予算切れは「長く走った末の時間切れ」。途中で遮断の警告が出ていても、落ちた理由は遮断ではない。
        if (code in (0, TIMEOUT_EXIT) or not step.wsl_fallback or step.runner != RUNNER_NATIVE
                or not self._blocked_since(pos)):
            return code
        # 締切は残りの分数へ畳む。`deadline_at` のまま渡すと、残りが少ないとき `_run_once` が SKIP の 0 を返し、
        # 落ちた段が成功に化ける。
        now = datetime.now(timezone.utc)
        left = [] if step.budget_min is None else [step.budget_min - (now - started).total_seconds() / 60.0]
        if step.deadline_at is not None:
            left.append((step.deadline_at - now).total_seconds() / 60.0)
        self.write(f"[warn] {step.name}: Windows に部品を止められて落ちた（exit={code}）ので、WSL2 で回し直す"
                   "（#1602・ADR-0080）")
        self.reruns[step.name] = WSL_RERUN_MARK
        return self._run_once(replace(step, argv=wsl_argv(python_args(step)), runner=RUNNER_WSL,
                                      budget_min=max(min(left), 0.0) if left else None, deadline_at=None))

    def _position(self) -> Optional[int]:
        """ログのいまの末尾（バイト）。読めなければ None。子が fd へ直接書くので、親のバッファを先に吐く。

        閉じたハンドル（with の外で使い回された）では flush も tell も ValueError を投げる。ここで漏らすと
        ステップループごと落ち、足跡も起票も走らない（#521）。
        """
        try:
            self._fh.flush()
            return self._fh.tell()
        except (AttributeError, OSError, ValueError):
            return None

    def _blocked_since(self, pos: Optional[int]) -> bool:
        """`pos` から後ろのログに、Windows に部品を止められた文言があるか。"""
        return self._wrote_since(pos, jax_import_guard.block_message())

    def _wrote_since(self, pos: Optional[int], text: Optional[str]) -> bool:
        """`pos` から後ろのログに `text` があるか。1行ずつ読む（数百 MB になりうるのでまとめて載せない・#521）。"""
        if pos is None or not text:
            return False
        needle = text.encode("utf-8")           # 子は PYTHONIOENCODING=utf-8 で書く
        try:
            with self.log.open("rb") as fh:
                fh.seek(pos)
                return any(needle in raw for raw in fh)
        except (OSError, ValueError):
            return False

    def _run_once(self, step: Step) -> int:
        """1回だけ走らせて exit code を返す。**例外は投げない**（次のステップへ進むため）。

        子の出力は**ログファイルへ直結**する（`stdout=self._fh` / `stderr=STDOUT`）。
        `capture_output=True` で完了まで溜め込んでいた頃は、途中で親ごと落ちると
        **START 行だけが残って出力は全部消えた**——2026-08-21 の macro_beta がまさにこれで、
        7時間走った形跡がどこにも残らず「走っているのか死んでいるのか」を12時間区別できなかった。
        直結なら kill されてもそこまでの出力はディスクに残る。

        `PYTHONUNBUFFERED` / `PYTHONIOENCODING` を子へ渡すのが対で必要:
          - 前者が無いと子（Python）はブロックバッファリングし、結局まとめて書く＝直結の意味が消える
          - 後者が無いと Windows の子は cp932 で書き、utf-8 で開いたこのログが化ける

        末尾行（END 行に載せる要約）は proc.stdout ではなく**書かれたログの続きから**読む。

        **待ち合わせは heartbeat 付き**（Issue #522）。`HEARTBEAT_SEC` ごとに経過を刻むので、
        長時間ステップが無音になっても「まだ待っている」ことがログに残る。ここへ置いたのは
        `Runner.run` が**全ステップを通る唯一の場所**だから——スクリプト側の opt-in にすると
        登録漏れが構造的に起きる（`macro_beta_inference.py` だけが持っていた状態がまさにそれ）。

        刻むのは待っている**親自身**なので、これは「親が生きていて子がまだ終わっていない」の
        直接の証拠になる。子の内部が進んでいるかは別問題で、そちらは子が自分で刻む
        （`macro_beta_inference._heartbeat` は NUTS サンプリング中を刻む＝親＝ステップ生存、
        子＝サンプリング生存の2階建て）。**heartbeat は生存を示すが進行を示さない**ので、
        本当に進んでいるかの裏取りは CPU 時間で行う。

        heartbeat には**子ツリーの常駐メモリと機械の空き物理メモリ**を併記する（`_mem_line`）。
        2026-09-01 の初実走で `tune:macro_risk_return` は 156分間 heartbeat を出し続けながら
        探索候補を1件も進めなかったが、CPU は 39% で余っており空きメモリが 0.6GB まで枯れて
        ページアウトしていた——**所要だけを記録したログからは「遅い」と「止まっている」も、
        その原因も読み取れない**。資源はログに出ていなければ無かったことになる。

        `step.budget_min` があれば**そこで打ち切る**（Issue #530）。待ち時間を
        `min(heartbeat_sec, 残り予算)` にしてあるので、刻みは保ったまま予算ちょうどで起きる。
        超過したら `kill_tree` でツリーごと落とし、`TIMEOUT_EXIT` を返す——**バッチ全体の窓を
        1ステップに食い尽くさせない**ためで、これが無いと窓の終わりにタスクスケジューラが
        黙ってプロセスを止め、後続ステップは走った形跡すら残さずに消える。
        """
        if step.deadline_at is not None:
            left_min = (step.deadline_at - datetime.now(timezone.utc)).total_seconds() / 60.0
            if left_min < DEADLINE_MIN_START_MIN:
                # 失敗にしない（`Step` の docstring）。走らなかったことはこの行と END 行の不在で読める。
                self.write(f"[{utc_now_iso()}] SKIP  {step.name}: 締切 {step.deadline_at.isoformat()} まで"
                           f"残り {max(left_min, 0.0):.1f}分（{DEADLINE_MIN_START_MIN:.0f}分未満）なので走らせない")
                return 0
        self.write(f"[{utc_now_iso()}] START {step.name}: {step.why}")
        self._beat(step.name)
        started = datetime.now(timezone.utc)
        if self._fh is None:
            # コンテキストマネージャの外で呼ばれた（＝呼び出し側のバグ）。DEVNULL へ流すと
            # 子の出力が丸ごと消え、END 行も診断ゼロになる（Issue #521）。**走らせない**で
            # 失敗として返し、通常の失敗経路（足跡・起票）に乗せて見えるようにする。
            self.write(f"[{utc_now_iso()}] ERROR {step.name}: "
                       f"ログハンドルが無い（Runner を with で使っていない）ため実行しない")
            return 126
        pos = self._position()
        env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
        # 予算の**締切**を子へ渡す（Issue #638・ADR-0054）。`kill_tree` は `taskkill /F /T` で
        # 猶予を与えないので、途中経過を残せるのは子が自分で畳んだときだけ。渡すのは時刻
        # であって分数ではない——子が自分の起動時刻から数え直すと、起動の遅れぶんだけ甘くなる。
        # **予算が無いステップでは明示的に消す**。継承した古い値が残ると、無期限のはずの
        # ステップが親から漏れた締切で勝手に畳む（失敗として現れない）。
        # 予算と絶対時刻の締切は早い方で切る（`Step` の docstring）。`limit` は打ち切りの行に出す言葉。
        deadline: Optional[datetime] = None
        limit = ""
        if step.budget_min is not None:
            deadline = started + timedelta(minutes=max(step.budget_min, 0.0))
            limit = f"予算 {step.budget_min:.0f}分"
        if step.deadline_at is not None and (deadline is None or step.deadline_at < deadline):
            deadline, limit = step.deadline_at, f"締切 {step.deadline_at.isoformat()}"
        if deadline is None:
            env.pop(ENV_DEADLINE, None)
        else:
            env[ENV_DEADLINE] = deadline.isoformat()
        wsl = step.runner == RUNNER_WSL
        if wsl:
            # 締切を決めた**後**に組む。`WSLENV` に載らない変数は Linux 側へ届かない。
            env = wsl_env(env)
        # 子を起こす**前**に 1 枚目の表を取る＝子の CPU を最初から自分の分に数える。
        meter = _start_meter(wsl)
        try:
            proc = subprocess.Popen(step.argv, cwd=str(ROOT), env=env,
                                    stdout=self._fh, stderr=subprocess.STDOUT)
        except (OSError, ValueError) as e:
            # 閉じたハンドルを渡すと `fileno()` が **ValueError** を投げる（OSError ではない）。
            # 取り逃がすと run_batch のステップループごと落ち、足跡も起票も走らない＝
            # 「黙って走らなかった」を検知するためのモジュールが、それ自体を起こす（#521）。
            self.write(f"[{utc_now_iso()}] ERROR {step.name}: 起動できない: {e}")
            return 127
        # `if step.budget_min` にしない——0 が falsy で「無期限」へ化ける。
        budget_sec = None if deadline is None else max((deadline - started).total_seconds(), 0.0)
        killed = False
        while True:
            waited_sec = (datetime.now(timezone.utc) - started).total_seconds()
            wait_for = self.heartbeat_sec
            if budget_sec is not None:
                # 予算ちょうどで起きる。heartbeat の刻みは保ったまま、最後の待ちだけ短くなる。
                wait_for = min(wait_for, max(budget_sec - waited_sec, 0.0))
            try:
                returncode = proc.wait(timeout=wait_for)
                break
            except subprocess.TimeoutExpired:
                waited = (datetime.now(timezone.utc) - started).total_seconds()
                if budget_sec is not None and waited >= budget_sec:
                    # 打ち切りの行は**この後**（要約を採ったあと）に書く。先に書くと
                    # `_tail_since` がそれを拾い、END 行の要約が「打ち切った」になって
                    # **子がどこまで進んでいたか**が消える——一番知りたいのはそちら。
                    kill_tree(proc, echo=self.write)
                    if wsl:
                        terminate_wsl(echo=self.write)
                    killed = True
                    try:
                        returncode = proc.wait(timeout=KILL_GRACE_SEC)
                    except Exception:      # noqa: BLE001 — 反応しない子で END 行を落とさない
                        returncode = TIMEOUT_EXIT
                    break
                # WSL の子は Linux の VM の中にいて、Windows 側のプロセスツリーには中継しか見えない。
                # その小さい値を出すと黙って誤る（sysmem「測るのはプロセスツリーの合計」と同じ理由）。
                mem = "mem WSL 内（Windows 側からは測れない）" if wsl else _mem_line(proc.pid)
                _quiet(meter.sample)
                others = _quiet(meter.last_cores)
                pc = "" if others is None else f" | ほか {others:.1f}コア"
                self.write(f"{HEARTBEAT_MARK} {step.name} 継続中: 経過 {waited / 60.0:.0f}分"
                           f" | {mem}{pc}")
                self._beat(step.name)
        tail = self._tail_since(pos) or _proc_tail(proc)
        if killed:
            # 打ち切った子の returncode（Windows なら taskkill の 1、POSIX なら -SIGTERM）は
            # 「なぜ落ちたか」を伝えない。予算超過であることが分かる値へ翻訳する。
            returncode = TIMEOUT_EXIT
            self.write(f"[{utc_now_iso()}] TIMEOUT {step.name}: "
                       f"{limit}を超過したのでツリーごと打ち切った")
        mins = (datetime.now(timezone.utc) - started).total_seconds() / 60.0
        self.write(f"[{utc_now_iso()}] END   {step.name}: exit={returncode} "
                   f"({mins:.1f}分) | {tail[:160]}")
        # END 行の**後**に書く（前に書くと `_tail_since` が END 行の要約に拾う）。
        _quiet(meter.sample)
        fallback = [f"[{utc_now_iso()}] PC    {step.name}: 測れない（行を作れなかった）"]
        for line in _quiet(lambda: meter.lines(step.name), fallback) or fallback:
            self.write(line)
        if _quiet(lambda: meter.result().get("overlapped"), False):
            self.overlaps[step.name] = OVERLAP_MARK
        return returncode

    def _tail_since(self, pos: Optional[int]) -> str:
        """このステップが書いた範囲の最終行。読めなければ空文字（END 行は必ず出す）。

        **末尾 `TAIL_BYTES` だけを読む**（Issue #521）。以前は `pos` から EOF まで丸ごと str へ
        読み、さらに全行の list を作っていた——ログを直結にした理由は「数時間ぶんの出力を
        ディスクへ流す」ことなのに、END 行を書く瞬間にその全量をメモリへ載せ直していた。
        `pipeline` は約3,700社を1社ずつ、月次の `tune:*` は1ステップで数十〜数百MBを吐きうる。

        heartbeat 行は進捗ではないので要約に選ばない。ただし窓内が heartbeat しか無いときは、
        空文字よりマシなので最後の1行をそのまま使う。
        """
        if pos is None:
            return ""
        try:
            self._fh.flush()
            size = self.log.stat().st_size
            start = max(pos, size - TAIL_BYTES)
            with self.log.open("rb") as fh:
                fh.seek(start)
                chunk = fh.read()
        except (OSError, ValueError):
            return ""
        text = chunk.decode("utf-8", errors="replace")
        # 窓の先頭は行の途中で切れている可能性がある（マルチバイトの途中も含む）ので落とす。
        lines = [ln for ln in text.splitlines() if ln.strip()]
        if start > pos and lines:
            lines = lines[1:]
        if not lines:
            return ""
        progress = [ln for ln in lines if HEARTBEAT_MARK not in ln]
        return (progress or lines)[-1]


def record_footprint(results: dict[str, int], key_run: str, key_success: str) -> Optional[str]:
    """`app_settings` へ足跡を書く。**DB が死んでいてもバッチは落とさない**。

    ここで raise すると「収集は通ったのに記録だけ失敗した」ときに全体が異常終了し、
    翌朝の判断を誤らせる。書けなかった旨を戻り値で返してログに出すに留める。

    Windows に部品を止められて `database` を読めない日は、WSL2 で同じ関数を呼んで書く（#1602）。段を WSL2 で
    回し直して成功させても足跡が無ければ、watchdog は「走らなかった」と起票する。
    """
    try:
        from database import SessionLocal, upsert_setting
    except Exception as e:      # noqa: BLE001
        if blocked_by_windows(e):
            return _footprint_in_wsl(results, key_run, key_success)
        return f"database を import できない: {e}"
    db = None
    try:
        db = SessionLocal()
        now = utc_now_iso()
        upsert_setting(db, key_run, now)
        if all(code == 0 for code in results.values()):
            upsert_setting(db, key_success, now)
        return None
    except Exception as e:      # noqa: BLE001
        return f"app_settings へ書けない: {e}"
    finally:
        if db is not None:
            db.close()


def run_in_wsl(args: Sequence[str], run=None) -> tuple[Optional[str], Optional[str]]:
    """WSL2 の venv の python を 1 回呼び、`(標準出力, None)` か `(None, 理由)` を返す。例外は投げない。

    足跡（`_footprint_in_wsl`・#1602）と watchdog の読み取り（`check_batch_freshness --read-db`・#1605）が使う。
    数秒〜数十秒の DB の読み書き専用で、重い仕事は `Runner.step` の WSL2 の段で回す（予算と打ち切りはそちらが持つ）。
    """
    run = run or subprocess.run
    # `WSL_UTF8` は wsl.exe 自身への指定（無いと「ディストリビューションが無い」等が UTF-16 で返り、読めない）
    env = {**wsl_env({**os.environ, "PYTHONIOENCODING": "utf-8"}), "WSL_UTF8": "1"}
    try:
        proc = run(wsl_argv(args), cwd=str(ROOT), env=env, capture_output=True, text=True, encoding="utf-8",
                   errors="replace", timeout=WSL_FOOTPRINT_TIMEOUT_SEC)
    except (OSError, subprocess.SubprocessError) as e:
        return None, str(e)
    if proc.returncode != 0:
        # `db_egress` の要約は終了時に標準エラーの最後へ出る。残すと、本当の理由がその行に隠れる。
        lines = [ln for ln in ((proc.stderr or "") + (proc.stdout or "")).splitlines()
                 if ln.strip() and not ln.startswith("[egress]")]
        return None, f"exit={proc.returncode}: {lines[-1][:200] if lines else ''}"
    return proc.stdout or "", None


def _footprint_in_wsl(results: dict[str, int], key_run: str, key_success: str, run=None) -> Optional[str]:
    """足跡を WSL2 の中の `record_footprint` で書く（#1602）。書けなければ理由を返す。例外は投げない。

    渡すのは「全部成功したか」とキーだけ（段ごとの exit code は足跡に使わない）。
    """
    ok = all(code == 0 for code in results.values())
    _, error = run_in_wsl(("-m", "scripts.batch_common", FOOTPRINT_OK if ok else FOOTPRINT_FAILED,
                           key_run, key_success), run=run)
    return f"部品を止められて database を読めず、WSL2 でも書けない: {error}" if error else None


def _footprint_main(argv: Sequence[str]) -> int:
    """`python -m scripts.batch_common <ok|failed> <key_run> <key_success>`。WSL2 の側の入口（`_footprint_in_wsl`）。"""
    if len(argv) != 3 or argv[0] not in (FOOTPRINT_OK, FOOTPRINT_FAILED):
        print("使い方: python -m scripts.batch_common <ok|failed> <key_run> <key_success>"
              "（バッチが WSL2 で足跡を書くための入口・#1602）", file=sys.stderr)
        return 2
    note = record_footprint({"all": 0 if argv[0] == FOOTPRINT_OK else 1}, argv[1], argv[2])
    if note:
        print(note, file=sys.stderr)
    return 1 if note else 0


def issue_body(results: dict[str, int], log: Path, headline: str) -> str:
    failed = [n for n, c in results.items() if c != 0]
    lines = [
        headline,
        "",
        f"- 実行時刻(UTC): {utc_now_iso()}",
        f"- ログ: `{log}`",
        "",
        "| step | exit |",
        "|---|---|",
    ]
    lines += [f"| {n} | {c} |" for n, c in results.items()]
    lines += [
        "",
        f"失敗したステップ: {', '.join(failed)}",
    ]
    # exit code の凡例は**出た値だけ**出す。全部並べると本文が定型文で埋まり、
    # 「今回どれが起きたのか」が読み取りにくくなる。
    legend = {
        TIMEOUT_EXIT: f"{TIMEOUT_EXIT}: ステップの時間予算を超過して打ち切った（#530）。"
                      "バッチ全体の窓を守るための打ち切りで、後続ステップはそのまま走っている",
        126: "126: ログハンドルが無い（`Runner` を `with` で使っていない）ため実行しなかった（#521）",
        127: "127: プロセスを起動できなかった（コマンド・venv・ログハンドルを疑う）",
    }
    hits = [legend[c] for c in sorted(set(results.values())) if c in legend]
    if hits:
        lines += ["", "exit code:"] + [f"- {h}" for h in hits]
    lines += [
        "",
        "> 正本はローカル PostgreSQL（#503・ADR-0038）。GHA からは回していないので、",
        "> このバッチが止まると鮮度も止まる（失敗が GitHub 上に現れないことに注意）。",
    ]
    return "\n".join(lines)


def run_gh(run, argv: Sequence[str]) -> subprocess.CompletedProcess:
    """gh を1回呼ぶ。リポジトリは `ROOT` で決める（起動元の cwd に頼らない）。OSError は呼び出し側が受ける。"""
    return run(list(argv), cwd=str(ROOT), capture_output=True, text=True,
               encoding="utf-8", errors="replace")


def list_open_issues(run) -> tuple[Optional[list], Optional[str]]:
    """自分が立てた open な Issue の `[{number, title}]`。失敗なら (None, 理由)。

    **ラベルで絞らない**——誰かが `ops` を外した瞬間に重複起票が始まる
    （`.github/workflows/notify-failure.yml:165` の理由をそのまま継ぐ）。突き合わせは
    `--jq` に任せず Python 側で行う（シェル依存を持ち込まずテストできる）。

    **作成者は自分に絞る**——リポジトリは PUBLIC で、起票のタイトルはコードと docs から読める。
    他人が同じタイトルで先に立てると、追記も自動クローズの判定もそちらへ吸われる。
    """
    proc = run_gh(run, ["gh", "issue", "list", "--state", "open", "--limit", "200",
                        "--author", "@me", "--json", "number,title"])
    if proc.returncode != 0:
        return None, f"gh issue list が失敗: {(proc.stderr or '')[:200]}"
    try:
        return json.loads(proc.stdout or "[]"), None
    except json.JSONDecodeError as e:
        return None, f"gh issue list の出力を JSON として読めない: {e}"


def find_open_issue(run, title: str) -> tuple[Optional[int], Optional[str]]:
    """同一タイトルの open Issue 番号を返す。見つからない・失敗なら None。

    **listing が失敗したら新規起票へ倒す**（重複より沈黙の方が悪い）。
    watchdog（`check_batch_freshness`）と `notify` が共有する（#885）。
    """
    issues, warn = list_open_issues(run)
    if issues is None:
        return None, f"{warn}（新規起票へ倒す）"
    for issue in issues:
        if issue.get("title") == title:
            return issue.get("number"), None
    return None, None


def notify(results: dict[str, int], log: Path, title: str, body: str,
           run=subprocess.run) -> Optional[str]:
    """失敗を Issue として起票する。gh が無い/失敗しても None 以外を返すだけで落とさない。

    **同じタイトルの open Issue があればそこへ追記する**（#885）——鮮度ゲートのように直るまで毎晩同じ理由で
    落ちる失敗で、晩ごとに Issue が増えないため（GHA の notify-failure・watchdog と同じ寄せ方）。
    一覧を読めなければ新規起票へ倒し、その理由を返す。
    """
    failed = [n for n, c in results.items() if c != 0]
    if not failed:
        return None
    title = title.format(failed=", ".join(failed))
    try:
        existing, warn = find_open_issue(run, title)
        if existing is not None:
            action = f"gh issue comment #{existing}"
            proc = run_gh(run, ["gh", "issue", "comment", str(existing), "--body", body])
        else:
            action = "gh issue create"
            argv = ["gh", "issue", "create", "--title", title, "--body", body]
            for label in ISSUE_LABELS:
                argv += ["--label", label]
            proc = run_gh(run, argv)
    except OSError as e:
        return f"gh を起動できない: {e}"
    if proc.returncode != 0:
        return f"{action} が失敗: {(proc.stderr or '').strip()[:200]}"
    return warn


@dataclass(frozen=True)
class Hooks:
    """バッチ側のモジュール関数。**main の中で解決して渡す**——そうすればテストが
    モジュール属性を差し替えたとき（monkeypatch）にそのまま効く。

    `on_step_done` は**1ステップ終わるごと**に `(step, exit_code)` で呼ばれる（省略可）。
    要るのは日中枠だけ（#707）——1回の実走で複数の仕事を回すようになったので、どこまで
    終わったかを in-flight マーカー（#639）へ反映しないと、3件目で OS ごと消えたときに
    完了済みの1・2件目まで巻き戻る。**足跡や通知の代わりではない**（それらは全ステップが
    終わってから `run_batch` が呼ぶ）。例外は握らない＝マーカーを更新できないまま走り続けると
    回収が黙って壊れるので、失敗はその場で現す。
    """
    log_path: Callable[[], Path]
    record_footprint: Callable[[dict[str, int]], Optional[str]]
    notify: Callable[[dict[str, int], Path], Optional[str]]
    on_step_done: Optional[Callable[[Step, int], None]] = None


def build_parser(spec: BatchSpec, step_names: Sequence[str]) -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=f"{spec.name}のローカル駆動（#503）")
    ap.add_argument("--steps", help=f"実行するステップをカンマ区切りで限定"
                                    f"（既定は全部: {','.join(step_names)}）")
    ap.add_argument("--dry-run", action="store_true", help="実行計画だけ出して何もしない")
    ap.add_argument("--no-issue", action="store_true", help="失敗しても Issue を起票しない")
    return ap


def select_steps(steps: Sequence[Step], picked_csv: Optional[str]) -> tuple[Step, ...]:
    if not picked_csv:
        return tuple(steps)
    picked = [s.strip() for s in picked_csv.split(",") if s.strip()]
    known = {s.name for s in steps}
    unknown = [p for p in picked if p not in known]
    if unknown:
        raise SystemExit(f"中止: 未知のステップ {unknown}"
                         f"（有効なのは {[s.name for s in steps]}）")
    return tuple(s for s in steps if s.name in picked)


def run_batch(spec: BatchSpec, steps: Sequence[Step], hooks: Hooks,
              argv: Optional[Sequence[str]] = None) -> int:
    """バッチ本体。戻り値は**失敗したステップ数**（0 なら全部成功）。"""
    ap = build_parser(spec, [s.name for s in steps])
    args = ap.parse_args(argv)

    # 正本はローカル。**明示的に立てる**——親プロセスが prod を持っていても引きずらない。
    os.environ["FINAPP_DB_TARGET"] = "local"
    os.environ.setdefault("FINAPP_JOB", spec.job_label)

    selected = select_steps(steps, args.steps)

    log = hooks.log_path()
    if args.dry_run:
        print(f"log: {log}")
        # 実走前に接続先とセッションを確認できる（本番へ向いていないかを叩く前に見る）。
        for line in env_lines():
            print(line)
        print(batch_gate.describe(spec.log_prefix, spec.window_min))
        for s in selected:
            if s.budget_min is not None:
                budget = f"[予算 {s.budget_min:.0f}分] "
            elif s.deadline_at is not None:
                budget = f"[締切 {s.deadline_at.isoformat(timespec='minutes')}] "
            else:
                budget = "[予算なし] "
            print(f"  {s.name}: {budget}{' '.join(s.argv)}  # {s.why}")
        print("ドライラン（何も実行していない）")
        return 0

    results: dict[str, int] = {}
    # 実行中マーカー（`batch_activity`）。画面から重い分析を回す前に「いまバッチが走っているか」
    # を知るための唯一の手掛かり——足跡は終わったときにしか書かれないので、これが無いと
    # 並走（同じ正本 DB を書き換えながら読むと入力が変わり、所要も延びる）を画面側で止められない。書けなくてもバッチは続ける。
    # 置き場所は `batch_activity.LOG_DIR` だけで決める（読み手と同じ場所・テストはそこを差し替える）。
    marker = batch_activity.RunningMarker(
        batch_activity.marker_path(spec.log_prefix), HEARTBEAT_SEC)
    with Runner(log, on_beat=marker.beat) as runner:
        marker.warn = lambda msg: runner.write(f"[warn] {msg}")
        # 門（ADR-0090）。先に走っているバッチがあれば終わるまで待つ。日中バッチのように呼び出し側が
        # 先に取っていれば再入で素通りする。見送ったら何も始めず、失敗として足跡と起票の経路に乗せる。
        gate = batch_gate.acquire(spec.log_prefix, spec.name, window_min=spec.window_min,
                                  wait_max_min=spec.wait_max_min, log=runner.write)
        if gate.gave_up:
            return _gave_up(spec, hooks, runner, log, args.no_issue)
        marker.start()
        _refresh_status_md(runner)
        try:
            runner.write("=" * 70)
            runner.write(f"[{utc_now_iso()}] {spec.name}開始（正本=ローカル・#503）")
            # **どこで走ったかを最初に残す**（#550）。S4U はセッション0で走り、`.env` も PATH も
            # 対話セッションと変わりうるのに、これまでログから一切読めなかった。
            for line in env_lines():
                runner.write(line)
            for step in selected:
                results[step.name] = runner.run(step)      # 失敗しても次へ進む
                if hooks.on_step_done is not None:
                    hooks.on_step_done(step, results[step.name])
            runner.write("-" * 70)
            for name, code in results.items():
                runner.write(summary_line(name, code, runner.marks(name)))

            note = hooks.record_footprint(results)
            if note:
                runner.write(f"[warn] 足跡を残せなかった: {note}")
            if not args.no_issue:
                note = hooks.notify(results, log)
                if note:
                    runner.write(f"[warn] 通知できなかった: {note}")
            runner.write(f"[{utc_now_iso()}] {spec.name}終了")
        finally:
            # 例外で抜けても消す（残ると期限切れまで画面の重い分析を止め続ける）
            marker.clear()
            gate.release()
            _refresh_status_md(runner)

    return sum(1 for c in results.values() if c != 0)


def _gave_up(spec: BatchSpec, hooks: Hooks, runner: "Runner", log: Path, no_issue: bool) -> int:
    """門の前で待ちきれなかった回。**走らなかったことを即座に出す**——黙って終えると、翌朝の
    watchdog まで誰も気づかない。擬似ステップ `gate_wait` の失敗として足跡と起票の経路に乗せる
    （日中バッチはここへ来ない: 見送りが正常な日があるので、`run_daytime.main` が先に門を取る）。
    """
    results = {batch_gate.GAVE_UP_STEP: batch_gate.GAVE_UP_EXIT}
    runner.write(summary_line(batch_gate.GAVE_UP_STEP, batch_gate.GAVE_UP_EXIT, None))
    note = hooks.record_footprint(results)
    if note:
        runner.write(f"[warn] 足跡を残せなかった: {note}")
    if not no_issue:
        note = hooks.notify(results, log)
        if note:
            runner.write(f"[warn] 通知できなかった: {note}")
    _refresh_status_md(runner)
    return 1


def _refresh_status_md(runner: "Runner") -> None:
    """`.logs/BATCH_STATUS.md`（全バッチの状態・`batch_status`）を書き直す。**バッチを落とさない**。

    書くのは開始時（マーカーを立てた直後）と終了時（消した直後）。md は人が開いて読むものなので、
    ここで失敗しても警告1行に留める（足跡・起票の経路とは無関係）。テストは conftest が
    `batch_status.write_status_md` を差し替え、本物の DB と md に触れない。
    """
    try:
        import batch_status
        note = batch_status.write_status_md()
    except Exception as e:      # noqa: BLE001 — 表示のためにバッチを止めない
        note = f"状態 md を書けない: {e}"
    if note:
        runner.write(f"[warn] {note}")


# 値に機微が入りうる環境変数名の手掛かり。**プレフィックス一致で全部出す**方針なので、
# 将来 FINAPP_*_KEY のようなものが増えても素通りしないよう、名前の側で伏せる。
_SECRET_HINTS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASS", "CRED")


def _session_id() -> str:
    """Windows のセッション ID。S4U はセッション0で走るので対話実行と区別できる。

    S4U 化（#515）以降、**バッチは対話セッションと別の環境で走る**。どちらで走ったかは
    切り分けの最初の分岐なのに、これまでログのどこにも出ていなかった。
    """
    try:
        import ctypes
        sid = ctypes.c_ulong()
        if ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid)):
            return f"{sid.value}{'（S4U/サービス側）' if sid.value == 0 else '（対話）'}"
    except Exception:      # noqa: BLE001 — 診断用の1行のためにバッチを落とさない
        pass
    return "不明"


def env_lines() -> list[str]:
    """実行環境の要点。ログの先頭に置いて「どこで走ったか」を残す（#550）。

    **生の接続文字列は絶対に出さない**（`db_target_info()` の表示名だけ使う）。`.logs` の中身は
    Issue 本文へ貼られうるし、リポジトリは public である。

    なぜ要るか: S4U（#515）でバッチはセッション0で走るようになり、`.env` の解決も PATH も
    対話セッションと変わりうる。**取り落としても書き込み自体は成功する**ので、別の DB を見て
    いても静かに正常終了する——#503 の反転で `render.yaml` に prod を書き忘れ、空の DB に
    繋がって0件に化けた（#508）のと同型で、接続先の食い違いは沈黙する。
    """
    lines = [
        f"[env] python : {sys.executable}"
        f"{' (venv)' if sys.prefix != getattr(sys, 'base_prefix', sys.prefix) else ' (venv ではない)'}",
        f"[env] cwd    : {os.getcwd()}",
    ]
    try:
        from database import db_target_info
        lines.append(f"[env] DB     : {db_target_info().get('db_label', '不明')}")
    except Exception as e:     # noqa: BLE001 — ここで落ちるとバッチが始まらない
        lines.append(f"[env] DB     : 解決できない（{type(e).__name__}: {str(e)[:120]}）")
    lines.append(f"[env] session: {_session_id()}")
    # 資源も「どこで走ったか」の一部。GHA（2コア7GB）とローカルを所要で比べるときの前提で、
    # ここが無いと「ローカルは N 倍遅い」がマシンの話なのかコードの話なのか後から切り分け
    # られない（#512 はこの区別が付かないまま残った）。
    lines.append(f"[env] {_mem_line()}")
    finapp = {k: v for k, v in sorted(os.environ.items()) if k.startswith("FINAPP_")}
    shown = " ".join(
        f"{k}={'***' if any(h in k.upper() for h in _SECRET_HINTS) else v}"
        for k, v in finapp.items())
    lines.append(f"[env] FINAPP : {shown or '(未設定)'}")
    return lines


def window_problem(steps: Sequence[Step], window_min: float,
                   margin_min: float = WINDOW_MARGIN_MIN) -> Optional[str]:
    """ステップ予算がバッチの窓に収まっているか。問題があれば理由の文字列、無ければ None。

    **窓（タスクスケジューラの `ExecutionTimeLimit`）と予算はセットでしか意味を持たない**
    （Issue #530）。片方だけ動かすと、窓を広げたのに予算が古いまま（＝窓を使い切れない）か、
    予算を足したのに窓が足りない（＝最後のステップが黙って打ち切られる）になる。**どちらも
    失敗としては現れない**ので、CI でここを照合する。

    予算の無いステップを許さないのは、1本でも無期限があれば窓の保証がその時点で消えるから。
    絶対時刻の締切（`deadline_at`）だけを持つステップは Σ に数えない——前のステップの残りしか使わないので、締切が
    窓の内側にある限りはみ出さない（締切の置き場所は呼び出し側が照合する・#1114）。
    """
    missing = [s.name for s in steps if s.budget_min is None and s.deadline_at is None]
    if missing:
        return f"予算の無いステップがある（窓の保証が消える）: {', '.join(missing)}"
    total = sum(s.budget_min for s in steps if s.budget_min is not None)
    if total + margin_min > window_min:
        return (f"Σ予算 {total:.0f}分 + マージン {margin_min:.0f}分 が窓 {window_min:.0f}分 を超える")
    return None


def models_from_steps(steps: Sequence[Step], flag: str = "--model") -> tuple[str, ...]:
    """ステップの argv から `--model X` を抜き出す。

    「このバッチが実際に回すモデル」を**列挙で二重に持たない**ための関数。
    `HEAVY_AUTOMATION`（ADR-0031）の登録が実体を指しているかを CI で照合するのに使う。
    """
    found: list[str] = []
    for step in steps:
        argv = list(step.argv)
        for i, token in enumerate(argv[:-1]):
            if token == flag:
                found.append(argv[i + 1])
    return tuple(found)


def python_args(step: Step) -> tuple[str, ...]:
    """ステップが python へ渡す引数（実行ファイルを除いた部分）。起動の仕方（`runner`）によらず同じ形で返す。

    Windows のステップは `argv[1:]`、WSL のステップ（`wsl_argv`）は `$0`（`WSL_ARG0`）より後ろ。
    「どのスクリプトを回すか」を argv の位置で決め打ちすると、WSL へ移したステップを見失う（#1323）。
    """
    argv = tuple(step.argv)
    if step.runner == RUNNER_WSL:
        return argv[argv.index(WSL_ARG0) + 1:]
    return argv[1:]


__all__ = [
    "ROOT", "LOG_DIR", "ISSUE_LABELS", "Step", "BatchSpec", "Hooks", "Runner",
    "utc_now_iso", "log_path", "record_footprint", "issue_body", "notify",
    "run_gh", "list_open_issues", "find_open_issue",
    "build_parser", "select_steps", "run_batch", "models_from_steps", "python_args",
    "env_lines", "window_problem",
]


if __name__ == "__main__":
    sys.exit(_footprint_main(sys.argv[1:]))
