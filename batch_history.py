"""ローカルバッチの実行履歴を `.logs/<prefix>_YYYYMMDD.log` から読む（読み取り専用）。

## なぜ新しい記録を作らずログを読むのか

ログの骨格の行（`[UTC] <名前>開始` / `[UTC] START <step>:` / `[UTC] END   <step>: exit=N (M.M分)` /
`[UTC] <名前>終了`）を書くのは `scripts/batch_common.run_batch` と `Runner` だけで、全ローカルバッチが
そこを通る。別に履歴の表（jsonl 等）を足すと書き手が2つになり、片方だけ書き損じたときに
画面とログが食い違う。**書き手が1つの既存の記録を読む**方が、食い違いが構造的に起きない。

## 読むのは骨格の行だけ

子プロセスの出力はログへ直結されている（`Runner.run`）ので、ログには子の行も混ざる。
骨格の行は**秒まで入った UTC の ISO 時刻**で始まる（`utc_now_iso()`）——子の行（`[17:20:08] ...` など）
と形で区別できるので、正規表現をその形に固定し、それ以外は読まない。書式は
`tests/test_batch_history.py` が **`Runner` に本物の行を書かせてから読む**往復で縛る
（推測で書いた検体は、本物を読めないことを検出できない）。

**例外は1つだけ**: 収束ゲートに落ちて隔離された回（#609）の `persist を隔離` の行（`QUARANTINE_LINE`）。書くのは
子（`macro_beta_inference.main`）で、骨格の行には exit=1 としか残らない。これを読まないと、計算を最後まで
終えて不採用になった回が「途中で落ちた」と見分けられない（#1632）。**行が見つからなければ「失敗」のまま**に倒す。

## 守ること

- **書かない・DB に触れない**（API と状態 md の両方から呼ぶ）。`scripts/` を import しない。
- 置き場所は `batch_activity.LOG_DIR` を**呼ぶたびに**読む（テストの差し替えが効くように）。
- 読めない・壊れた行は飛ばす。画面のために例外を外へ出さない。
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional

_ISO = r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\+00:00|Z))"
_RUN_START = re.compile(rf"^\[{_ISO}\] (.+?)開始（")
_RUN_END = re.compile(rf"^\[{_ISO}\] (.+?)終了$")
_STEP_START = re.compile(rf"^\[{_ISO}\] START (\S+?): ")
_STEP_END = re.compile(rf"^\[{_ISO}\] END\s+(\S+?): exit=(-?\d+) \(([\d.]+)分\)")
_STEP_SKIP = re.compile(rf"^\[{_ISO}\] SKIP\s+(\S+?): ")
# 門（`scripts/batch_gate.py`・ADR-0090）の行。開始の行より**前**に書かれる。
_WAIT_START = re.compile(rf"^\[{_ISO}\] 待機開始（(.+?)）: ")
_WAIT_GAVE_UP = re.compile(rf"^\[{_ISO}\] 見送り（(.+?)）: ")
_FILE_DATE = re.compile(r"_(\d{8})\.log$")
# 収束ゲートに落ちて隔離された段の行（子の `logging` が書く形のまま・#609）。`batch_common` も終わりの一覧の印に使う。
# 文言は `tests/test_batch_history.py` が本物の `macro_beta_inference.main` に書かせて照合する。
QUARANTINE_LINE = "ERROR:macro_beta_inference:persist を隔離"
_QUARANTINE_DETAIL = re.compile(r"threshold（<=([\d.]+)）を超えた変数 (\{.*?\})")

# `batch_common.TIMEOUT_EXIT`。ここで scripts を import しない（API から読むため）ので値を置き、
# `tests/test_batch_history.py` が `batch_common` と一致することを照合する。
TIMEOUT_EXIT = 124

# 1回の実行が日をまたいで続きうる長さ（日）。月次は窓 16 時間なので、2 日前のファイルまで見れば足りる。
LOOKBACK_EXTRA_DAYS = 2


@dataclass
class StepRun:
    name: str
    start: Optional[datetime] = None
    end: Optional[datetime] = None
    exit: Optional[int] = None
    minutes: Optional[float] = None
    skipped: bool = False
    # 隔離の行から読んだ線と超えた変数（`_quarantine_detail`）。行が無ければ None。
    quarantine: Optional[dict] = None

    @property
    def quarantined(self) -> bool:
        """計算は終わったが収束ゲートで不採用になったか。成功と打ち切りは数えない。"""
        return self.quarantine is not None and self.exit not in (None, 0, TIMEOUT_EXIT)

    def to_dict(self) -> dict:
        return {"name": self.name, "start": _iso(self.start), "end": _iso(self.end),
                "exit": self.exit, "minutes": self.minutes, "skipped": self.skipped,
                "quarantine": self.quarantine if self.quarantined else None}


@dataclass
class Run:
    log_prefix: str
    name: str
    start: datetime
    end: Optional[datetime] = None
    file: str = ""
    steps: list[StepRun] = field(default_factory=list)
    # 門の前で待ち始めた時刻（待たずに通れた回は None）。待った区間は `waited_from`〜`start`。
    waited_from: Optional[datetime] = None
    # 門の前で待ちきれずに見送った回（ステップは 1 つも走っていない・`start`〜`end` が待った区間）。
    gave_up: bool = False

    def outcome(self, running: bool = False) -> str:
        """`running` / `ok` / `failed` / `quarantined` / `timeout` / `interrupted` / `empty` / `gave_up` のどれか。

        - `gave_up`: 門の前で待ちきれずに見送った（ADR-0090）
        - `interrupted`: 終了の行が無く、いま走ってもいない＝プロセスごと消えた（窓の打ち切り・電源断）
        - `empty`: 終わったがステップが1つも走らなかった（日中枠の見送りの日など）
        - `quarantined`: 計算は終わったが収束ゲートで不採用（#609）。**失敗の一種**で、exit も足跡も起票も失敗の
          まま——見せ方だけを分ける（#1632）。本当に落ちた段が1つでもあれば `failed`
        - `timeout`: 予算で打ち切られたステップがあり、それ以外の失敗は無い

        同じ名前の段が2回あれば**最後の結果**で決める——部品を止められた段は WSL2 で回し直すので（`Runner.run`・
        #1602）、1回目の失敗も同じ実行に残る。1回目を数えると、回し直して成功した晩が「失敗」と出る。
        """
        if self.gave_up:
            return "gave_up"
        if self.end is None:
            return "running" if running else "interrupted"
        last = {s.name: s for s in self.steps if s.exit is not None}.values()
        if not last:
            return "empty"
        bad = [s for s in last if s.exit != 0]
        if not bad:
            return "ok"
        if any(s.exit != TIMEOUT_EXIT and not s.quarantined for s in bad):
            return "failed"
        return "quarantined" if any(s.quarantined for s in bad) else "timeout"

    def to_dict(self, running: bool = False) -> dict:
        return {"log_prefix": self.log_prefix, "name": self.name,
                # 試し実行（`run_monthly_beta --trial`）は同じログに並ぶが、足跡を残さない別物
                "trial": self.name.startswith("試し実行"),
                "start": _iso(self.start), "end": _iso(self.end), "file": self.file,
                "waited_from": _iso(self.waited_from),
                "outcome": self.outcome(running),
                "steps": [s.to_dict() for s in self.steps]}


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def _ts(raw: str) -> datetime:
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


def _quarantine_detail(line: str) -> dict:
    """隔離の行から線（`threshold`）と超えた変数（`over`: 名前 → 値）を読む。読めない部分は None / 空。

    値が `nan` / `inf` の行は `literal_eval` が弾くので空になる（そのまま API へ出すと JSON にできない）。
    """
    m = _QUARANTINE_DETAIL.search(line)
    if not m:
        return {"threshold": None, "over": {}}
    try:
        return {"threshold": float(m.group(1)),
                "over": {str(k): float(v) for k, v in ast.literal_eval(m.group(2)).items()}}
    except (ValueError, SyntaxError, TypeError, AttributeError):
        return {"threshold": None, "over": {}}


def parse_lines(lines: Iterable[str], log_prefix: str, file: str = "") -> list[Run]:
    """ログの行から実行の並びを作る。1ファイルに複数回の実行があっても実行ごとに分ける。

    開始の行より前の行（日中枠の `[calendar]` 注記など）は捨てる。開始の行が来るたびに新しい実行を始め、
    前の実行に終了の行が無ければ終わりは不明のまま残す（＝途中で消えた、または走っている）。
    門の「待機開始」の行は次の開始の行へ待った区間として付け、「見送り」の行はそれだけで 1 回の
    実行（`gave_up`）にする。**見送りは走っている実行を終わらせない**——同じバッチの 2 本目は 1 本目と
    同じファイルへ書くので、見送りの後に来るステップと終了の行は 1 本目のもの（#1517）。
    """
    runs: list[Run] = []
    cur: Optional[Run] = None
    open_steps: dict[str, StepRun] = {}
    waited_from: Optional[datetime] = None
    for raw in lines:
        line = raw.rstrip("\r\n")
        if not line.startswith("[20"):
            if open_steps and line.startswith(QUARANTINE_LINE):      # 段は1つずつ走る＝最後に始まった段のもの
                next(reversed(open_steps.values())).quarantine = _quarantine_detail(line)
            continue
        m = _WAIT_START.match(line)
        if m:
            waited_from = _ts(m.group(1))
            continue
        m = _WAIT_GAVE_UP.match(line)
        if m:
            at = _ts(m.group(1))
            runs.append(Run(log_prefix=log_prefix, name=m.group(2), start=waited_from or at,
                            end=at, file=file, waited_from=waited_from or at, gave_up=True))
            waited_from = None
            continue
        m = _RUN_START.match(line)
        if m:
            cur = Run(log_prefix=log_prefix, name=m.group(2), start=_ts(m.group(1)), file=file,
                      waited_from=waited_from)
            runs.append(cur)
            open_steps, waited_from = {}, None
            continue
        if cur is None:
            continue
        m = _STEP_START.match(line)
        if m:
            step = StepRun(name=m.group(2), start=_ts(m.group(1)))
            cur.steps.append(step)
            open_steps[step.name] = step
            continue
        m = _STEP_END.match(line)
        if m:
            name = m.group(2)
            step = open_steps.pop(name, None)
            if step is None:                       # START を取りこぼした（ここでは起きないはず）
                step = StepRun(name=name)
                cur.steps.append(step)
            step.end = _ts(m.group(1))
            step.exit = int(m.group(3))
            step.minutes = float(m.group(4))
            continue
        m = _STEP_SKIP.match(line)
        if m:
            cur.steps.append(StepRun(name=m.group(2), start=_ts(m.group(1)),
                                     end=_ts(m.group(1)), skipped=True))
            continue
        m = _RUN_END.match(line)
        if m and m.group(2) == cur.name:
            cur.end = _ts(m.group(1))
            open_steps = {}
            continue
    return runs


# path -> (mtime_ns, size, runs)。ログは追記だけなので、大きさと更新時刻が同じなら中身も同じ。
_CACHE: dict[str, tuple[int, int, list[Run]]] = {}


def read_file(path: Path, log_prefix: str) -> list[Run]:
    """1ファイルぶんの実行。読めなければ空。(mtime, size) が変わらない限りキャッシュを返す。"""
    try:
        st = path.stat()
    except OSError:
        return []
    key = str(path)
    hit = _CACHE.get(key)
    if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2]
    try:
        # 実行中のログは別プロセスが書いている。Windows でも読み取りは共有で開ける。
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            runs = parse_lines(fh, log_prefix, file=path.name)
    except OSError:
        return []
    _CACHE[key] = (st.st_mtime_ns, st.st_size, runs)
    return runs


def _log_dir(log_dir: Optional[Path]) -> Path:
    if log_dir is not None:
        return log_dir
    import batch_activity                  # 呼ぶたびに読む（テストの差し替えを効かせる）
    return batch_activity.LOG_DIR


def runs_since(log_prefix: str, since: datetime, log_dir: Optional[Path] = None) -> list[Run]:
    """`since`（UTC）以降に**かかっている**実行を古い順に。終わっていない実行も含む。

    ファイル名の日付はローカル時刻で切ってある（`batch_common.log_path`）ので、日をまたいだ実行を
    取りこぼさないよう `LOOKBACK_EXTRA_DAYS` だけ前のファイルから読む。
    """
    d = _log_dir(log_dir)
    first = (since.astimezone() - timedelta(days=LOOKBACK_EXTRA_DAYS)).strftime("%Y%m%d")
    try:
        files = sorted(d.glob(f"{log_prefix}_*.log"))
    except OSError:
        return []
    out: list[Run] = []
    for path in files:
        m = _FILE_DATE.search(path.name)
        # `monthly_beta_*.log` が `monthly_*` の glob に掛かるので、接頭辞の直後が日付のものだけ読む
        if not m or path.name != f"{log_prefix}_{m.group(1)}.log" or m.group(1) < first:
            continue
        for run in read_file(path, log_prefix):
            if (run.end or datetime.max.replace(tzinfo=timezone.utc)) >= since:
                out.append(run)
    out.sort(key=lambda r: r.start)
    return out


def latest_run(log_prefix: str, now: Optional[datetime] = None, days: int = 40,
               log_dir: Optional[Path] = None) -> Optional[Run]:
    """直近 `days` 日で最後に始まった実行（月次でも前回が入るよう既定は 40 日）。"""
    now = now or datetime.now(timezone.utc)
    runs = runs_since(log_prefix, now - timedelta(days=days), log_dir)
    return runs[-1] if runs else None
