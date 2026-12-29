"""収集ジョブの実行時状態を1箇所に集約する registry。

api.py に散在していた6本の並列グローバル status dict（_job_status / _market_status /
_history_status / _jquants_status / _macro_status / _reparse_status）と、各ジョブ種別が
手書きしていた start/stop/status/stream の反復スケルトンを、job 名キーの1つの registry へ畳む。

- `jobs.state(name)`  : 種別ごとの JobState（独立スロット。種別をまたいだ並行実行は可）
- `jobs.start(...)`   : 単純種別の定型ライフサイクル（running ガード→状態リセット→
                        progress/cancel 注入→try/finally で running 解除）を一括提供
- `jobs.request_cancel(name)` / `jobs.snapshot(name)` / `jobs.stream(name)`
- `JobRun(state)`      : 実行 1 回ぶんの窓口。**終わり方（outcome）の規則はここだけ**（#1618）

SSE 配信ジェネレータ（_sse_stream）と状態遷移は HTTP なしで単体テストできる
（tests/test_collection_jobs.py）。full/smart 収集のように CollectionLog へ書き込む
bespoke なジョブは、`jobs.state("collection")` を `JobRun` で包んだ body を自前で組む（`api._run_bg_job`）。
"""
import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from fastapi import BackgroundTasks, HTTPException
from fastapi.responses import StreamingResponse

log = logging.getLogger(__name__)

_LOG_MAX = 500
_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}

# ジョブの開始を待つ猶予（`stream_awaiting_start`・Issue #545）。
_START_GRACE_SEC = 10.0
_START_POLL_SEC = 0.2

# body は registry が注入する progress(current, total, msg) と cancel() -> bool を使って収集を実行する。
ProgressFn = Callable[[int, int, str], None]
CancelFn = Callable[[], bool]
JobBody = Callable[[ProgressFn, CancelFn], Awaitable[object]]

# 終わり方（`JobState.outcome`）。空文字は「実行中」か「このプロセスではまだ走っていない」。
OUTCOME_DONE = "done"
OUTCOME_ERROR = "error"
OUTCOME_CANCELLED = "cancelled"


class JobFailed(Exception):
    """理由を画面のログに出して、失敗で終える。**文はそのまま画面へ出る**（ほかの例外の文は出さない）。"""


@dataclass
class JobState:
    """1つの収集ジョブ種別の実行時状態。SSE 配信と進捗表示が読む単一の真実。"""
    running: bool = False
    progress: int = 0
    total: int = 0
    log: list = field(default_factory=list)
    log_seq: int = 0            # 累積カウンタ（単調増加）。log 切り捨て後も SSE 差分計算を可能にする
    cancel_requested: bool = False
    outcome: str = ""           # 終わり方（OUTCOME_*）。running だけでは、失敗も停止も成功と見分けられない（#1618）
    run_no: int = 0             # 何回目の実行か。強制再開の後も裏で走る古い実行を見分ける（`JobRun`）

    def append_log(self, msg: str) -> None:
        self.log.append(msg)
        self.log_seq += 1
        if len(self.log) > _LOG_MAX:
            self.log = self.log[-_LOG_MAX:]

    def reset_for_run(self) -> None:
        self.running = True
        self.progress = 0
        self.total = 0
        self.log = []
        self.log_seq = 0
        self.cancel_requested = False
        self.outcome = ""
        self.run_no += 1

    def end(self, outcome: str) -> None:
        self.outcome = outcome
        self.cancel_requested = False
        self.running = False

    def force_stop(self) -> None:
        """強制リセット。動いていた実行は失敗とし、番号を進めて、後から終わっても受け付けない。"""
        self.cancel_requested = False
        if self.running:
            self.run_no += 1
            self.end(OUTCOME_ERROR)


class JobRun:
    """実行 1 回ぶんの窓口（`reset_for_run` の後に作る）。

    強制再開では、古い実行と新しい実行が同じ `JobState` を使い、古い方も裏で最後まで走る。番号が違う実行からの
    進捗と終わりは捨てる。「停止を受け取った」の印も `JobState` でなくここに持つ——共有すると、古い実行が
    受け取った停止で、新しい実行まで「停止した」になる。
    """

    def __init__(self, state: JobState) -> None:
        self._state = state
        self._no = state.run_no
        self._saw_cancel = False

    def progress(self, current: int, total: int, msg: str) -> None:
        if self._state.run_no != self._no:
            return
        self._state.progress = current
        self._state.total = total
        self._state.append_log(msg)

    def cancel(self) -> bool:
        """停止を求められたか。True を返した実行だけが「停止した」で終わる（求めただけでは停止と呼ばない）。"""
        self._saw_cancel = self._saw_cancel or self._state.cancel_requested
        return self._state.cancel_requested

    def finish(self, error: str | None = None) -> None:
        """終わり方を決めて実行を閉じる。`error` は失敗の理由（画面のログの最後の行になる）。"""
        if self._state.run_no != self._no:
            return
        if error:
            self._state.append_log(error)
        self._state.end(OUTCOME_ERROR if error else OUTCOME_CANCELLED if self._saw_cancel else OUTCOME_DONE)


async def _sse_stream(state: JobState):
    """JobState を監視してリアルタイム配信する SSE 共通ジェネレータ。

    log_seq（累積カウンタ）で差分計算するため、内部リストが切り捨てされても
    ログの取りこぼしを最小化できる（切り捨て分は復元不可だが以降は連続配信可能）。
    """
    last_seq = 0
    while True:
        log_list = state.log
        cur_seq = state.log_seq
        # log_list[-1] の seq == cur_seq、log_list[0] の seq == cur_seq - len(log_list) + 1
        oldest_seq = cur_seq - len(log_list) + 1
        start = max(0, last_seq - oldest_seq + 1) if log_list else 0
        new_logs = log_list[start:]
        last_seq = cur_seq
        data = {
            "running": state.running,
            "progress": state.progress,
            "total": state.total,
            "outcome": state.outcome,
            "new_logs": new_logs,
        }
        yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
        # いまの state でなく、**送った中身**で閉じる。送っている間に終わると、最後のログと終わり方を送らずに
        # 閉じてしまい、画面からは接続切れに見える（#1618）
        if not data["running"]:
            break
        await asyncio.sleep(1)


async def _sse_stream_awaiting_start(state: JobState, grace: float = _START_GRACE_SEC):
    """開始を最大 grace 秒待ってから `_sse_stream` へ委譲する（Issue #545）。

    待っても始まらなければそのまま `_sse_stream` へ落ちる＝「実行中でない」1件を
    配って閉じる。**待ち続けない**——開始しないまま接続を保持すると、実行が
    弾かれた（依存不足で 400 等）ときに画面のストリームだけが生き残る。
    """
    waited = 0.0
    while not state.running and waited < grace:
        await asyncio.sleep(_START_POLL_SEC)
        waited += _START_POLL_SEC
    async for chunk in _sse_stream(state):
        yield chunk


class CollectionJobs:
    """job 名キーの収集ジョブ registry。種別ごとに独立した JobState を1箇所で保持する。"""

    def __init__(self) -> None:
        self._states: dict[str, JobState] = {}

    def state(self, name: str) -> JobState:
        return self._states.setdefault(name, JobState())

    def is_running(self, name: str) -> bool:
        return self.state(name).running

    def any_running(self) -> bool:
        """いずれかのジョブが実行中か（ブラウザ連動自動停止の保留判定用）。"""
        return any(st.running for st in self._states.values())

    def start(
        self,
        name: str,
        background_tasks: BackgroundTasks,
        body: JobBody,
        *,
        busy_message: str,
        force: bool = False,
        error_message: str = "[エラー] 処理中に問題が発生しました（詳細はサーバーログを確認）",
    ) -> None:
        """単純種別の定型ライフサイクルでジョブを開始する。

        running 中で force でなければ HTTPException(400)。body には registry が注入する
        progress/cancel を渡し、未捕捉例外は error_message をログへ append して失敗で終える（body が理由を
        画面に出したいときは `JobFailed` を送出する）。
        body 側の db ライフサイクル・特殊例外処理（例: ValueError）は body 内で完結させる。
        """
        st = self.state(name)
        if st.running and not force:
            raise HTTPException(400, busy_message)
        st.reset_for_run()
        run = JobRun(st)

        async def _runner() -> None:
            error: str | None = error_message      # 最後まで進んだときだけ消す（途中で抜けたら失敗）
            try:
                await body(run.progress, run.cancel)
                error = None
            except JobFailed as e:
                log.error("収集ジョブ '%s' 失敗: %s", name, e)
                error = str(e)
            except Exception as e:
                log.error("収集ジョブ '%s' エラー: %s", name, e, exc_info=True)
            finally:
                run.finish(error)

        background_tasks.add_task(_runner)

    def request_cancel(self, name: str) -> bool:
        """停止フラグを立てる。戻り値=立てた時点で実行中だったか。"""
        st = self.state(name)
        was_running = st.running
        st.cancel_requested = True
        return was_running

    def snapshot(self, name: str, recent: int = 20) -> dict:
        st = self.state(name)
        return {
            "running": st.running,
            "progress": st.progress,
            "total": st.total,
            "outcome": st.outcome,
            "recent_logs": st.log[-recent:],
        }

    def stream(self, name: str) -> StreamingResponse:
        return StreamingResponse(
            _sse_stream(self.state(name)),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )

    def stream_awaiting_start(self, name: str) -> StreamingResponse:
        """まだ開始していないジョブの SSE（Issue #545）。

        収集系は `start()` が同期で running を立ててから 200 を返すため、画面が
        レスポンス後にストリームを開けば必ず running=True に間に合う。**heavy
        プラグインの実行は完了まで返らない POST** なので同じ順序が取れず、画面は
        POST の応答を待たずにストリームを開くしかない。素の `_sse_stream` は
        running=False を見た瞬間に切れるため、そのままでは開始前の接続が空振りで
        閉じ、進捗が1件も届かないまま「沈黙」に戻る。
        """
        return StreamingResponse(
            _sse_stream_awaiting_start(self.state(name)),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )


# アプリ全体で共有する単一の registry。
jobs = CollectionJobs()
