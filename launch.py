"""
財務分析ツール ランチャー
  - uvicorn サーバーをバックグラウンドで起動し、ブラウザを自動で開く
  - コントロールウィンドウを閉じると同時にサーバーも停止する
  - 既に起動済みの場合はブラウザを開くだけ（既存プロセスはそのまま）
  - ポート8000を別アプリが占有している場合は 8001〜 の空きポートへ退避して起動
  - Windows（Smart App Control）が部品を止めてサーバーが落ちた日は、WSL2 で起動し直す
"""
import errno
import json
import os
import socket
import subprocess
import threading
import time
import webbrowser
from urllib.error import HTTPError
from urllib.request import urlopen

BASE_DIR     = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PORT = 8000
PYTHON       = os.path.join(BASE_DIR, "venv", "Scripts", "python.exe")
ICON_PATH    = os.path.join(BASE_DIR, "image", "finance_app_icon.png")
LOG_PATH     = os.path.join(BASE_DIR, "logs", "server.log")
RUNNER_WIN   = "windows"
RUNNER_WSL   = "wsl"             # 部品が止められた日の退避先（ADR-0080 の追記）
_CLOSING     = {"flag": False}   # 「停止して閉じる」操作中は停止検知の表示を抑止


def _is_running(url: str) -> bool:
    try:
        urlopen(url, timeout=1)
        return True
    except Exception:
        return False


def _port_free(port: int) -> bool:
    """このポートで起動してよいか。決め手は bind でなく「つながる相手がいるか」。

    WSL2 の中のサーバーは Windows の bind では見分けられない（2026-12-27 実測）。動いている間も
    bind は通り、止めた後は通信の名残で1分以上「使用中」になる。名残を他人のポートと誤ると別の
    ポートへ逃げ、ブラウザに保存した入力（ポートごとに別）が消えて見える。bind は、OS が予約して
    いるポート（使用中とは別のエラー）を避けるためだけに試す。
    """
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return False
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", port))
    except OSError as e:
        return e.errno == errno.EADDRINUSE
    return True


def _is_own_server(port: int) -> bool:
    """ポート占有者が本アプリか判定。/health が {"db": ...} を返すのは本アプリのみ。"""
    try:
        with urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as res:
            body = res.read()
    except HTTPError as e:
        if e.code != 503:  # /health は DB 断でも 503 + JSON を返す
            return False
        body = e.read()
    except Exception:
        return False
    try:
        return "db" in json.loads(body)
    except Exception:
        return False


def _pick_port() -> int:
    """8001〜8020 から空きポートを返す（全滅なら OS 任せの動的ポート）。"""
    for port in range(DEFAULT_PORT + 1, DEFAULT_PORT + 21):
        if _port_free(port):
            return port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _server_command(port: int, target: str, runner: str) -> tuple[list, dict]:
    """サーバーを起動する argv と環境変数。どちらの runner でも待受は 127.0.0.1 だけ。"""
    args = ["-m", "uvicorn", "api:app", "--host", "127.0.0.1", "--port", str(port)]
    # ブラウザ連動自動停止（ハートビート途絶で自動終了）はランチャー経由のみ有効
    # FINAPP_DB_TARGET は接続先の切替（#481 B-1・#503 で既定を反転）。呼び出し元は必ず target を渡す。
    # PYTHONIOENCODING が無いと、Windows のエラー文が cp932 で書かれて server.log が文字化けする。
    env = {**os.environ, "FINAPP_AUTO_SHUTDOWN": "1", "FINAPP_DB_TARGET": target,
           "PYTHONIOENCODING": "utf-8"}
    if runner == RUNNER_WSL:
        # 退避するときだけ読む（普段の起動をバッチの部品に依存させない）
        from scripts.batch_common import wsl_argv, wsl_env
        return list(wsl_argv(args)), {**wsl_env(env), "WSL_UTF8": "1"}
    return [PYTHON, *args], env


def _start_server(port: int, target: str, runner: str = RUNNER_WIN):
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    argv, env = _server_command(port, target, runner)
    # WSL2 での起動は追記にする。上書きすると、Windows 側で落ちた理由が消える。
    log_file = open(LOG_PATH, "a" if runner == RUNNER_WSL else "w", encoding="utf-8")
    try:
        if runner == RUNNER_WSL:
            log_file.write("\n=== WSL2 で起動 ===\n")
            log_file.flush()
        proc = subprocess.Popen(
            argv, cwd=BASE_DIR, stdout=log_file, stderr=log_file, env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        log_file.close()
        raise
    proc._log_file = log_file  # type: ignore[attr-defined]
    proc._runner = runner      # type: ignore[attr-defined]
    return proc


def _close_proc(proc):
    if proc is None:
        return
    if getattr(proc, "_runner", RUNNER_WIN) == RUNNER_WSL:
        # wsl.exe は子の wsl.exe を持つ。親だけ止めると Linux 側のサーバーが残る。
        if proc.poll() is None:
            from scripts.batch_common import kill_tree
            kill_tree(proc)
    else:
        proc.terminate()
    try:
        proc.wait(timeout=10)
    except Exception:
        pass
    log_file = getattr(proc, "_log_file", None)
    if log_file is not None:
        try:
            log_file.close()
        except Exception:
            pass


def _wait_server(proc, url: str, tries: int = 120, sleep=time.sleep) -> str:
    """応答するまで待つ。`ready` / `exited`（プロセスが落ちた）/ `timeout` を返す。"""
    for _ in range(tries):
        if _is_running(url):
            return "ready"
        if proc.poll() is not None:
            return "exited"
        sleep(0.5)
    return "timeout"


def _read_crash() -> tuple[bool, str]:
    """落ちたサーバーのログから（Windows に部品を止められたか, 最後の1行）を返す。

    文言は OS から取る `jax_import_guard.block_message()` を使う（書き写さない）。部品の名前では
    見分けない——止められる部品は日によって変わる。
    """
    from jax_import_guard import block_message
    try:
        with open(LOG_PATH, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return False, ""
    message = block_message()
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return bool(message and message in text), (lines[-1] if lines else "")


def _should_fall_back(runner: str, outcome: str, blocked: bool) -> bool:
    """WSL2 で起動し直すか。Windows で落ち、理由が部品の遮断だったときの1回だけ。"""
    return runner == RUNNER_WIN and outcome == "exited" and blocked


def _label_for(target: str, runner: str) -> str:
    notes = [t for t, on in (("ローカルDB", target == "local"), ("WSL2", runner == RUNNER_WSL)) if on]
    return "● 稼働中" + (f"（{'・'.join(notes)}）" if notes else "")


def _load_icons(root):
    """PNG ファイルから全サイズ＋ヘッダー用サムネイル(28px)を返す。"""
    import tkinter as tk
    img = tk.PhotoImage(file=ICON_PATH)
    factor = max(1, min(img.width(), img.height()) // 28)
    thumb = img.subsample(factor, factor) if factor > 1 else img
    return img, thumb


def main():
    import tkinter as tk        # ここで読む: 画面の無い CI でも上の関数をテストできるように

    # ── ポート決定（別アプリ占有時は空きポートへ退避）──────────────────
    port, already_up, hijacked = DEFAULT_PORT, False, False
    if not _port_free(DEFAULT_PORT):
        if _is_own_server(DEFAULT_PORT):
            already_up = True
        else:
            # WSL2 のサーバーは、止めた後も約2秒はつながって見える（2026-12-27 実測）。閉じてすぐ
            # 開き直した回を「別アプリが使用中」と誤らないよう、間を置いて一度だけ見直す。
            time.sleep(3)
            if not _port_free(DEFAULT_PORT):
                hijacked = True
                port = _pick_port()
    url = f"http://127.0.0.1:{port}"

    # ── 接続先（#481 B-1・#503 で既定を反転）──────────────────────────────
    # 既定は local＝正本（ローカル PostgreSQL）を見る。**選択は永続化しない**——毎回
    # 正本から始めるほうが、写しで起動していることに気づかず使い続ける事故を防げる。
    # 反転前は「毎回 prod から」が同じ理由で正しかった。**どちらが正本かで向きが変わる**
    # ので、ここを触るときは #503 / ADR-0038 を読むこと。prod を選ぶと Supabase に
    # ある Render 用の写し（毎晩ローカルから入れ替え・ADR-0081）を見ることになる。
    # 既定値の源は database.py の `_DEFAULT_TARGET`。ランチャーは database を import
    # しない（engine 生成の副作用を避ける）ので、ここだけ値を写している。
    initial_target = (os.environ.get("FINAPP_DB_TARGET") or "local").strip().lower()
    if initial_target not in ("prod", "local"):
        initial_target = "local"
    # proc は再起動で差し替わるので dict に持つ。gen は「再起動由来の停止」を旧監視スレッドが
    # 誤って『サーバー停止を検知』と表示しないための世代番号。lock は入れ替えと「停止して閉じる」が
    # 重なって、起動したばかりのサーバーを誰も止めないまま残すのを防ぐ。
    state = {"proc": None if already_up else _start_server(port, initial_target),
             "gen": 0, "runner": RUNNER_WIN, "lock": threading.Lock()}

    # ── ウィンドウ構築 ──────────────────────────────────────────────────
    root = tk.Tk()
    root.title("財務分析ツール")
    root.geometry("300x214" if hijacked else "300x196")
    root.resizable(False, False)

    # タスクバー・タイトルバーアイコン＋ヘッダーサムネイル
    _icon_full = _icon_thumb = None
    try:
        _icon_full, _icon_thumb = _load_icons(root)
        root.iconphoto(True, _icon_full)
    except Exception:
        pass

    # ヘッダー Canvas
    hdr = tk.Canvas(root, width=300, height=36, bg="#1e293b", highlightthickness=0)
    hdr.pack(fill="x")
    if _icon_thumb:
        hdr.create_image(18, 18, image=_icon_thumb, anchor="center")
    hdr.create_text(42, 13, text="財務分析ツール", fill="#f1f5f9",
                    font=("", 11, "bold"), anchor="w")
    hdr.create_text(42, 26, text="Japan Equity Financial Analysis",
                    fill="#64748b", font=("", 7), anchor="w")

    status_var = tk.StringVar(value="サーバー起動中...")

    frm = tk.Frame(root, padx=16, pady=10)
    frm.pack(fill="both", expand=True)

    status_lbl = tk.Label(frm, textvariable=status_var, fg="orange",
                          font=("", 10, "bold"), anchor="w")
    status_lbl.grid(row=0, column=0, columnspan=2, sticky="w")

    tk.Label(frm, text=url, fg="#64748b",
             font=("", 9), anchor="w").grid(row=1, column=0, columnspan=2, sticky="w")

    if hijacked:
        tk.Label(frm, text=f"※ {DEFAULT_PORT}は別アプリ使用中のため {port} で起動",
                 fg="#f59e0b", font=("", 8), anchor="w"
                 ).grid(row=2, column=0, columnspan=2, sticky="w")

    # 接続先セレクタ。ローカルは「同期時点のデータ」なので、選択中の接続先が常に窓に出続ける
    # ようにしておく（ブラウザ側は common.js のバッジが担当）。
    target_var = tk.StringVar(value=initial_target)
    tgt_frm = tk.Frame(frm)
    tgt_frm.grid(row=3, column=0, columnspan=2, pady=(8, 0), sticky="w")
    tk.Label(tgt_frm, text="接続先", fg="#64748b", font=("", 8)).pack(side="left")
    target_radios = []
    for value, label in (("prod", "本番"), ("local", "ローカル")):
        rb = tk.Radiobutton(tgt_frm, text=label, value=value, variable=target_var,
                            font=("", 9), command=lambda: _switch_target(),
                            state="disabled" if already_up else "normal")
        rb.pack(side="left", padx=(6, 0))
        target_radios.append(rb)
    if already_up:
        tk.Label(tgt_frm, text="(起動済みのため変更不可)", fg="#64748b",
                 font=("", 7)).pack(side="left", padx=(4, 0))

    open_btn = tk.Button(frm, text="ブラウザで開く",
                         command=lambda: webbrowser.open(url),
                         state="disabled", width=14)
    open_btn.grid(row=4, column=0, pady=(10, 0), sticky="w")

    stop_btn = tk.Button(frm, text="停止して閉じる",  # noqa: F841
                         command=lambda: _shutdown(state, root),
                         width=14)
    stop_btn.grid(row=4, column=1, pady=(10, 0), padx=(8, 0), sticky="w")

    # 補足の1文（退避の理由・起動失敗の理由）。普段は出さず、出すときだけ窓を下へ伸ばす。
    detail_lbl = tk.Label(frm, fg="#64748b", font=("", 8), anchor="w", justify="left",
                          wraplength=264)

    def _show(text, color, detail=""):
        status_var.set(text)
        status_lbl.config(fg=color)
        detail_lbl.config(text=detail)
        if detail:
            detail_lbl.grid(row=5, column=0, columnspan=2, pady=(8, 0), sticky="w")
            root.geometry("")
        else:
            detail_lbl.grid_remove()

    def _set_radios(mode):
        if already_up:
            return          # 掌握していないプロセスなので常に無効のまま
        for rb in target_radios:
            rb.config(state=mode)

    # ── サーバー起動待ち（別スレッド）──────────────────────────────────
    def _watch_server_exit(gen: int):
        """サーバー停止（ブラウザ切断の自動停止等）を検知したらランチャーも閉じる。

        gen は世代番号。接続先の切替でプロセスを落としたときは state["gen"] が進むので、
        旧監視スレッドは「停止を検知」と誤表示せずに黙って抜ける。
        """
        p = state["proc"]
        if p is not None:
            p.wait()
        else:
            while _is_running(url):
                time.sleep(5)
        if _CLOSING["flag"] or gen != state["gen"]:
            return
        def _on_exit():
            status_var.set("⏻ サーバー停止を検知 — まもなく閉じます")
            status_lbl.config(fg="#64748b")
            open_btn.config(state="disabled")
            root.after(2500, root.destroy)
        try:
            root.after(0, _on_exit)
        except Exception:
            pass  # ウィンドウ破棄済みなら何もしない

    def _set_ready(label):
        detail = ("Windows が部品を止めているため、WSL2 で動かしています。"
                  if state["runner"] == RUNNER_WSL else "")
        _show(label, "#f59e0b" if target_var.get() == "local" else "#10b981", detail)
        root.title("財務分析ツール — 稼働中")
        open_btn.config(state="normal")
        _set_radios("normal")
        threading.Thread(target=_watch_server_exit, args=(state["gen"],), daemon=True).start()

    def _wait_ready(open_browser: bool = True):
        if already_up:
            root.after(0, lambda: _set_ready("● 稼働中（起動済み）"))
            root.after(200, lambda: webbrowser.open(url))
            return
        gen = state["gen"]
        outcome = _wait_server(state["proc"], url)
        if _CLOSING["flag"] or gen != state["gen"]:
            return              # 待っている間に入れ替わった。後のことは新しい側のスレッドがやる
        if outcome == "ready":
            root.after(0, lambda: _set_ready(_label_for(target_var.get(), state["runner"])))
            if open_browser:
                root.after(200, lambda: webbrowser.open(url))
            return
        blocked, reason = _read_crash() if outcome == "exited" else (False, "")
        if _should_fall_back(state["runner"], outcome, blocked):
            root.after(0, lambda: _show(
                "WSL2 で起動中...", "orange",
                "Windows が部品を止めたため、WSL2 で起動し直しています（30 秒ほど）。"))
            try:
                if _replace_server(target_var.get(), RUNNER_WSL, gen):
                    _wait_ready(open_browser)
                return
            except OSError as e:
                reason = f"WSL2 を起動できません: {e}"
        detail = f"{reason[:160]}\n詳細: logs/server.log" if reason else "詳細: logs/server.log"
        root.after(0, lambda: [_show("⚠ 起動失敗", "#ef4444", detail), _set_radios("normal")])

    def _replace_server(target: str, runner: str, gen=None) -> bool:
        """サーバーを入れ替える。`gen` を渡したときは、その世代のままのときだけ入れ替える。"""
        with state["lock"]:
            if _CLOSING["flag"] or (gen is not None and gen != state["gen"]):
                return False
            state["gen"] += 1            # 旧監視スレッドに「これは再起動」と伝える
            _close_proc(state["proc"])
            state["runner"] = runner
            state["proc"] = _start_server(port, target, runner)
            return True

    def _switch_target():
        """接続先ラジオの変更でサーバーを入れ替える（ブラウザは開き直さない）。

        切替中はラジオを無効化する。連打すると `_work` が多重に走り、後続スレッドが
        直前に起動したばかりのプロセスを掴んで落とす競合になる。
        """
        target = target_var.get()
        _show(f"接続先を切替中… ({'ローカル' if target == 'local' else '本番'})", "orange")
        open_btn.config(state="disabled")
        _set_radios("disabled")

        def _work():
            # 一度 WSL2 へ退避したら、この窓の間は WSL2 のまま（毎回 Windows で落ちるのを待たない）
            if _replace_server(target, state["runner"]):
                _wait_ready(open_browser=False)

        threading.Thread(target=_work, daemon=True).start()

    threading.Thread(target=_wait_ready, daemon=True).start()

    root.protocol("WM_DELETE_WINDOW", lambda: _shutdown(state, root))
    root.mainloop()


def _shutdown(state, root):
    _CLOSING["flag"] = True
    with state["lock"]:
        _close_proc(state["proc"])
    root.destroy()


if __name__ == "__main__":
    main()
