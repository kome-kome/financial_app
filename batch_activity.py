"""ローカル駆動バッチの「いま走っているか」——実行中マーカーの唯一の源。

## なぜ要るか

足跡（`app_settings` の `*_last_run`）は**終わったときにしか書かれない**ので、「走ったか」は
分かっても「いま走っているか」は分からない（`batch_freshness.status_of` の docstring どおり、
あちらは実行中に鳴らない作り）。一方で、画面から重い分析（sector_ols・M 系）を回すと、
夜間・日中・月次のバッチと同じ正本 DB を同時に読み書きする。書き換えの途中を読めば**計算の入力
そのもの**が変わり、そうでなくても所要が延びて窓と予算を外れうる（並走が MCMC の答えまで変えるか
は、WSL・250 銘柄の macro_beta では変えなかったが、本番規模では未確定・#1388）ので、画面側が
「いまバッチが走っている」を知って止める必要がある。

## 書き手と読み手

- 書き手は `scripts/batch_common.run_batch` だけ（全ローカルバッチが通る唯一の骨格）。
  開始時に書き、ステップの開始と heartbeat ごとに更新し、終了時に消す（`RunningMarker`）。
  手で `python -m scripts.run_*` を叩いた分も同じ経路を通るので拾える。
- 読み手は API（`routers/analysis.py`）。`batch_freshness.WATCHED` の `log_prefix` を回して読む。
- **待っている印**（`<prefix>.waiting.json`・`WaitingMarker`）は門（`scripts/batch_gate.py`・ADR-0090）
  だけが書く。実行中マーカーとは別のファイルで、`read_activity` の `waiting` に入る。**`running` には
  数えない**——数えると、待っている側を見た `render_sync` の中止判定や画面の 409 が「走っている」と
  誤って止まり、待ち合わせ同士が互いに譲って誰も始めない。

## 残骸の扱い

OS ごと落ちると `finally` が走らずマーカーが残る。**残ったマーカーで重い分析を永久に止めない**
ために、マーカー自身が書いた `heartbeat_sec` から導出した期限（`2 × heartbeat_sec + 猶予`）を
過ぎたものは「実行中」と見なさず、`stale`（異常終了の残骸）として別に返す。期限を書き写さず
マーカーに載せた値から導出するので、`batch_common.HEARTBEAT_SEC` を変えても追随する。

## 守ること

- **書けなくてもバッチは落とさない**（`record_footprint` と同じ扱い）。失敗は呼び出し側の
  `warn` へ1回だけ渡す。
- 本モジュールは `scripts/` を import しない（API から import するため。`batch_freshness` は
  読むときだけ遅延 import する）。
- 置き場所は `batch_common.LOG_DIR` と同じ `.logs/`（`tests/test_batch_activity.py` が照合する）。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).resolve().parent
LOG_DIR = ROOT / ".logs"

# heartbeat が1回遅れても「実行中」のまま扱うための余白（秒）。期限は
# `2 × heartbeat_sec + STALE_GRACE_SEC`＝既定で 15分。heartbeat は子を待つ親が刻むので、
# 親が生きている限り 5分ごとに必ず更新される。
STALE_GRACE_SEC = 300.0


def marker_path(log_prefix: str, log_dir: Optional[Path] = None) -> Path:
    """`.logs/<log_prefix>.running.json`。ログ本体（`<prefix>_YYYYMMDD.log`）と並べる。

    既定の置き場所はモジュール属性 `LOG_DIR` を**呼ぶたびに**読む——テストは conftest で
    これを一時フォルダへ差し替える（`run_batch` を呼ぶテストが本物の `.logs` に書いたり、
    走っている本物のバッチのマーカーを消したりしないように）。
    """
    return (log_dir or LOG_DIR) / f"{log_prefix}.running.json"


def waiting_path(log_prefix: str, log_dir: Optional[Path] = None) -> Path:
    """`.logs/<log_prefix>.waiting.json`（門の前で待っている印）。置き場所の規則は `marker_path` と同じ。"""
    return (log_dir or LOG_DIR) / f"{log_prefix}.waiting.json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic_write(path: Path, data: dict) -> None:
    """読み手が書きかけを読まないよう、一時ファイルへ書いてから置き換える。失敗は `OSError`。"""
    tmp = path.with_name(path.name + ".tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


class RunningMarker:
    """1回のバッチ実行ぶんの実行中マーカー（書き手側）。

    `start` → `beat`（ステップ開始と heartbeat ごと）→ `clear` の順に呼ぶ。どれも
    **例外を外へ出さない**——マーカーは画面の安全柵であって、バッチ本体の成否には関係しない。
    書けなかったら `warn` へ1回だけ伝える（毎回出すとログが警告で埋まる）。
    """

    def __init__(self, path: Path, heartbeat_sec: float,
                 warn: Optional[Callable[[str], None]] = None):
        self.path = path
        self.heartbeat_sec = heartbeat_sec
        self.warn = warn
        self._data: dict = {}
        self._warned = False

    def _write(self) -> None:
        try:
            _atomic_write(self.path, self._data)
        except OSError as e:
            if not self._warned and self.warn is not None:
                self._warned = True
                self.warn(f"実行中マーカーを書けない（画面の重い分析を止められない）: {e}")

    def start(self) -> None:
        now = _now_iso()
        self._data = {"pid": os.getpid(), "started_at": now, "heartbeat_at": now,
                      "heartbeat_sec": self.heartbeat_sec, "step": None}
        self._write()

    def beat(self, step: Optional[str] = None) -> None:
        if not self._data:
            return
        self._data["heartbeat_at"] = _now_iso()
        if step is not None:
            self._data["step"] = step
        self._write()

    def clear(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError as e:
            if self.warn is not None:
                self.warn(f"実行中マーカーを消せない（{self.heartbeat_sec * 2:.0f}秒強で残骸扱いになる）: {e}")


class WaitingMarker:
    """門の前で待っている印（書き手は `scripts/batch_gate.py` だけ）。例外は外へ出さない。

    `heartbeat_sec` は門の見直しの間隔。期限は実行中マーカーと同じ規則
    （`2 × heartbeat_sec + STALE_GRACE_SEC`）で、待っている側が死ねば期限切れで消えたものと扱う。
    """

    def __init__(self, path: Path, heartbeat_sec: float,
                 warn: Optional[Callable[[str], None]] = None):
        self.path = path
        self.heartbeat_sec = heartbeat_sec
        self.warn = warn
        self._warned = False

    def write(self, *, since: datetime, label: str, priority: int, eligible: bool,
              waiting_for: list, reason: str, give_up_at: datetime) -> None:
        data = {"pid": os.getpid(), "label": label,
                "since": since.astimezone(timezone.utc).isoformat(timespec="seconds"),
                "heartbeat_at": _now_iso(), "heartbeat_sec": self.heartbeat_sec,
                "priority": priority, "eligible": eligible, "waiting_for": list(waiting_for),
                "reason": reason,
                "give_up_at": give_up_at.astimezone(timezone.utc).isoformat(timespec="seconds")}
        try:
            _atomic_write(self.path, data)
        except OSError as e:
            if not self._warned and self.warn is not None:
                self._warned = True
                self.warn(f"待っている印を書けない（順番と画面に出ない）: {e}")

    def clear(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError as e:
            if self.warn is not None:
                self.warn(f"待っている印を消せない（期限切れで無視される）: {e}")


def _fresh(data: dict, now: datetime) -> tuple[Optional[float], bool]:
    """(heartbeat からの経過秒, 期限内か)。"""
    beat = _parse(data.get("heartbeat_at"))
    try:
        hb_sec = float(data.get("heartbeat_sec") or 0)
    except (TypeError, ValueError):
        hb_sec = 0.0
    age = (now - beat).total_seconds() if beat else None
    return age, (age is not None and hb_sec > 0 and age <= 2 * hb_sec + STALE_GRACE_SEC)


def _parse(ts) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def read_activity(now: Optional[datetime] = None, log_dir: Optional[Path] = None) -> dict:
    """いま走っているローカルバッチ（`running`）、期限切れで残ったマーカー（`stale`）、
    門の前で待っているバッチ（`waiting`）。

    `running` / `stale` の各要素は `label` / `log_prefix` / `started_at` / `heartbeat_at` / `step` /
    `age_sec`（ISO は UTC）。**読めないマーカーは `stale` へ入れる**（実行中とは言えないが、黙って
    捨てると壊れた書き手に気づけない）。`waiting` は `label` / `log_prefix` / `pid` / `since` /
    `priority` / `eligible` / `waiting_for` / `reason` / `give_up_at` / `wait_sec`。期限切れの待ち印
    （待っていた側が死んだ）と読めない待ち印は**捨てる**——誰も止めず、門の順番にも数えない。
    """
    from batch_freshness import WATCHED            # 遅延 import（モジュール冒頭で scripts を引かない）

    now = now or datetime.now(timezone.utc)
    running: list[dict] = []
    stale: list[dict] = []
    waiting: list[dict] = []
    for w in WATCHED:
        try:
            wd = json.loads(waiting_path(w.log_prefix, log_dir).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            wd = None
        if isinstance(wd, dict) and _fresh(wd, now)[1]:
            since = _parse(wd.get("since"))
            waiting.append({"label": w.label, "log_prefix": w.log_prefix, "pid": wd.get("pid"),
                            "since": wd.get("since"), "priority": wd.get("priority"),
                            "eligible": bool(wd.get("eligible")),
                            "waiting_for": wd.get("waiting_for") or [],
                            "reason": wd.get("reason"), "give_up_at": wd.get("give_up_at"),
                            "wait_sec": None if since is None else round((now - since).total_seconds())})
        path = marker_path(w.log_prefix, log_dir)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            stale.append({"label": w.label, "log_prefix": w.log_prefix, "started_at": None,
                          "heartbeat_at": None, "step": None, "age_sec": None,
                          "note": "マーカーを読めない"})
            continue
        age, alive = _fresh(data, now)
        entry = {"label": w.label, "log_prefix": w.log_prefix,
                 "started_at": data.get("started_at"), "heartbeat_at": data.get("heartbeat_at"),
                 "step": data.get("step"), "age_sec": None if age is None else round(age)}
        if alive:
            running.append(entry)
        else:
            stale.append(entry)
    return {"running": running, "stale": stale, "waiting": waiting}
