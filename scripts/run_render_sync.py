"""Render 用の写し（Supabase）を毎晩ローカル正本から入れ替える（Issue #1329・ADR-0081）。

## なぜ独立タスクか

入力は夜間バッチの成果（収集・スコア）なので、その後に走らせる。夜間バッチの最後の
ステップにすると、**Supabase 側の失敗が夜間バッチの失敗として記録され**、ローカルの
`nightly_last_success` が進まなくなる——ローカルのデータは健全なのに、ローカルの画面が
「夜間バッチが失敗した」と出る。写しはローカルの成否と運命を共有させない（週次バックアップ
と同じ理由・`scripts/run_backup.py`）。

起動は 17:25（2026-12-20 までは 21:30）。夜間バッチ（17:20 開始・実測約50〜70分）の直後に起き、
**門（`scripts/batch_gate.py`・ADR-0090）で夜間の終わりを待ってから始める**——夜間が終われば
すぐ写すので、21:30 固定だった頃の毎日約3時間20分の空きが消える。夜間が窓いっぱい（23:20）まで
延びても待ち上限（`WAIT_MAX_MIN`）の内側。`render_sync` 自身の「他のバッチが走っていれば中止」は
手で叩いたときの守りとして残る（定時の実行は門を通るので、そこへは来ない）。

## 1ステップしか無いのにバッチの骨格へ乗せる理由

`run_backup` と同じ。`batch_common` が提供するのは**「走らなかったこと」を検知できる形**
（足跡・通知・heartbeat・ステップ予算）で、`batch_freshness.WATCHED` へ載せて初めて、
止まったことが watchdog（毎日 JST 20:00）から Issue として現れる。

実行:
    python -m scripts.run_render_sync                # 通常
    python -m scripts.run_render_sync --dry-run      # 実行計画だけ（同期のドライランではない）

出力は ASCII 記号のみ（Windows cp932 リダイレクト対策）。
"""
from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Optional, Sequence

from scripts import batch_common as bc
from scripts.batch_common import Step

# `.logs/<prefix>_YYYYMMDD.log` と実行中マーカーの名前。`render_sync` は自分のマーカーを
# 「他のバッチ」から除くのにこれを使う。**ここから `render_sync` を import しない**——
# `batch_freshness`（API も読む）がこのモジュールを import するので、同期の本体
# （`check_egress_health` ほか）まで本番の画面に読み込ませないため。
LOG_PREFIX = "render_sync"

KEY_LAST_RUN = "render_sync_last_run"
KEY_LAST_SUCCESS = "render_sync_last_success"

# タスクスケジューラの窓（`install_render_sync_task.ps1` の既定 `-Hours 1`）。
# **この値と下の予算はセットでしか意味を持たない**ので `tests/test_run_render_sync.py` が
# ps1 側の既定と突き合わせる。
WINDOW_MIN = 60

# 門の前で待ってよい長さ（分・ADR-0090）。夜間バッチ（窓 6 時間）が窓いっぱいまで延びても、その後ろで待ちきれる長さ＋余白。
# タスクスケジューラの上限（`install_*_task.ps1` の `-Hours`）は **窓＋待ち** で、
# `tests/test_run_render_sync.py` が照合する。
WAIT_MAX_MIN = 8 * 60

# 起動時刻（JST・`install_render_sync_task.ps1` の既定 `-Time`）。`tests/test_batch_schedule.py` が照合する。
# 夜間バッチ（17:20）の直後に置き、門で夜間の終わりを待つ（ADR-0090・以前は 21:30 で約3時間20分空いていた）。
TRIGGER_TIME = "17:25"

# ステップごとの時間予算（分・ADR-0040）。**Σ + マージン ≤ WINDOW_MIN**。
# 30分は窓から導出した値（60 − マージン30）で、実測から逆算したものではない。
# 打ち切られても、全表の照合が合うまで同期時刻を書かないので、画面は前回の時刻のまま出る。
# 使い捨てクラスタでの予行（2026-11-29）は書き出し 1.6分＋流し込み 1.0分＋照合 0.1分。
# Supabase では上り（約 146 MiB）と NANO の書き込みが足されるので、ここから伸びる。
BUDGET_MIN: dict[str, float] = {
    "sync": 30,
}

SPEC = bc.BatchSpec(
    name="Render 用の写しの同期",
    log_prefix=LOG_PREFIX,
    key_run=KEY_LAST_RUN,
    key_success=KEY_LAST_SUCCESS,
    job_label="render-sync-local",
    issue_title="[ops] Render 用の写しの同期に失敗: {failed}",
    headline="Render 用の写しの同期（`scripts/run_render_sync.py`）でステップが失敗した。",
    window_min=WINDOW_MIN,
    wait_max_min=WAIT_MAX_MIN,
)


def steps_for(python: str) -> tuple[Step, ...]:
    """実行するステップ列。

    **`--apply` が必須**。無いと `render_sync` はドライラン（計画を出して何も書かない）で
    exit 0 を返すため、写しが更新されないことが失敗として現れない。
    `tests/test_run_render_sync.py` が argv を固定する。
    """
    steps: list[Step] = [
        Step("sync", (python, "-m", "scripts.render_sync", "--apply"),
             why="ローカル正本から Render 用の写し（Supabase）へ、Render が読む表を丸ごと入れ替える。"
                 "止まると Render の画面が黙って古くなる（#1329 は 112 日前のままだった）"),
    ]
    # 予算は**名前で引く**（Step へ直書きしない）。付け忘れを `window_problem` が CI で落とす。
    # 部品を止められて落ちた段は WSL2 で1回回し直す（#1602・ADR-0080）。
    return tuple(replace(s, budget_min=BUDGET_MIN.get(s.name),
                         wsl_fallback=s.runner == bc.RUNNER_NATIVE) for s in steps)


def heavy_models() -> tuple[str, ...]:
    """このバッチが回す heavy プラグイン名（`HEAVY_AUTOMATION` の照合先）。分析ではないので空。"""
    return bc.models_from_steps(steps_for(sys.executable))


def log_path(now=None) -> Path:
    return bc.log_path(SPEC.log_prefix, now)


def record_footprint(results: dict[str, int]) -> Optional[str]:
    return bc.record_footprint(results, SPEC.key_run, SPEC.key_success)


def issue_body(results: dict[str, int], log: Path) -> str:
    return bc.issue_body(results, log, SPEC.headline)


def notify(results: dict[str, int], log: Path, run=subprocess.run) -> Optional[str]:
    return bc.notify(results, log, SPEC.issue_title, issue_body(results, log), run=run)


def main(argv: Optional[Sequence[str]] = None) -> int:
    # フックは**ここでモジュール属性として解決する**——テストが差し替えたときに効くように。
    hooks = bc.Hooks(log_path=log_path, record_footprint=record_footprint, notify=notify)
    return bc.run_batch(SPEC, steps_for(sys.executable), hooks, argv)


if __name__ == "__main__":
    raise SystemExit(main())
