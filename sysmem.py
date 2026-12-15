"""プロセス常駐メモリと物理メモリの実測。**資源制約を失敗として現すための計測層**。

なぜ要るか
----------
2026-09-01、月次バッチの初実走で `tune:macro_risk_return` が 156分間 heartbeat を出し続けた
まま探索候補を1件も進めなかった。CPU は 39%（i5-8400・6コア）で余っており、空き物理メモリが
0.6GB／プロセスの WorkingSetSize が測るたびに減る（1974MB → 1013MB → 799MB）＝ページアウト
していた。**CPU が余ってメモリが枯れている**という形は、所要だけを記録していたログからは
読み取れなかった。

`scripts/bench_macro_beta.py` は #512 の時点で「この PC の空きメモリは 2GB 前後しかないので
常駐サイズ自体が律速になりうる」と書いていたが、**測っていたのは自プロセスのピークだけ**で
空き物理メモリを残していなかったため、「ローカルは GHA の 6.4倍遅い」という所要だけが Issue に
残り、原因は確定しなかった。所要は環境で変わる量であって、それ単独では何も証明しない。

設計
----
- **ここが唯一の源**。`scripts/bench_macro_beta.peak_rss_mb` と `scripts/batch_common` の
  heartbeat、`plugins/macro_snapshots` のキャッシュ上限導出はすべてここを呼ぶ（書き写さない）。
- **取れなければ None を返し、例外を投げない**。計測は本業ではないので、計測の失敗が
  バッチを止めてはいけない。呼ぶ側は None を「不明」として扱う。
- 依存を増やさない（psutil は未導入で、本番 `requirements.txt` の footprint を増やす）。
  Windows は ctypes 経由の Win32 API、Linux は `/proc` を読む。
- `pid` を省略すると自プロセス。**子プロセスを測れる**のが要件——バッチの heartbeat が
  測りたいのは自分ではなく重い子。Windows では `pid` から `OpenProcess` するより
  **`Popen` が既に持っているハンドルを渡す方が確実**（`handle=` 引数）: pid 経由は
  別セッション・別整合性レベルのプロセスに対して拒否されうるが、自分が起動した子の
  ハンドルは常に有効で、しかも **pid の再利用による取り違えが原理的に起きない**。
  対話セッションからセッション0（S4U で走るバッチ）のプロセスを pid で測ろうとすると
  実際に拒否される＝「本番でだけ測れない」形になり、今回の一連の失敗と同型になる。

CPU（ほかの処理との重なり）
---------------------------
バッチの結果が PC の利用と重なったかを知るため、全プロセスの累計 CPU 時間を表で読む
（`cpu_table`）。2 枚の差を `split_cpu` が「自分のツリー」「手伝い（DB・WSL の VM）」「ほか」へ分ける。

- **キーボード・マウスの操作は使わない**。バッチは S4U のセッション0で走り、`GetLastInputInfo` は
  自分のセッションの入力しか返さない。`WTSQuerySessionInformation` の `LastInputTime` は
  コンソールのセッションで 0 を返す（2026-12-15 実測・GOTCHAS）。それに結果を変えるのは
  触れたことではなく、計算資源の取り合い。
- **`OpenProcess` を経ない**（`NtQuerySystemInformation(SystemProcessInformation)`・タスクマネージャーと
  同じ）。別ユーザーのサービス（postgres）も、セッション0から対話セッションのプロセスも読める。
  pid で開く読み方は拒否されて「ほか」が黙って欠ける。
- 区間の途中で終わったプロセスの分は数えられない（表に残らない）。「ほか」は少なめに出る側へ外れる。
"""
from __future__ import annotations

import sys

__all__ = ["rss_mb", "peak_rss_mb", "available_mb", "total_mb", "snapshot", "process_alive",
           "cpu_table", "split_cpu", "cpu_count"]

_MB = 1024.0 * 1024.0

# Win32 のアクセス権。PROCESS_QUERY_LIMITED_INFORMATION(0x1000) は Vista 以降で
# GetProcessMemoryInfo に足りる。他ユーザー/より高い整合性レベルのプロセスでは
# PROCESS_QUERY_INFORMATION が拒否されうるので、緩い方から順に試す。
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_QUERY_INFORMATION = 0x0400
_PROCESS_VM_READ = 0x0010


def _win_memory_counters(pid: int | None, handle: int | None = None) -> tuple[float, float] | None:
    """(WorkingSetSize, PeakWorkingSetSize) を MB で返す。取れなければ None。

    `handle` があれば `OpenProcess` を経由しない（`Popen._handle` を渡す想定）。
    このハンドルは呼び出し側の所有物なので **ここでは閉じない**。
    """
    import ctypes
    from ctypes import wintypes

    class _PMC(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    # argtypes を明示する。**省略すると 64bit のハンドルが int へ切り詰められて無効化する**
    # （擬似ハンドル -1 を返す GetCurrentProcess で顕在化する）。
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PMC), wintypes.DWORD]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

    opened = None
    if handle is not None:
        target = wintypes.HANDLE(int(handle))
    elif pid is None:
        target = kernel32.GetCurrentProcess()
    else:
        for access in (_PROCESS_QUERY_LIMITED_INFORMATION,
                       _PROCESS_QUERY_INFORMATION | _PROCESS_VM_READ):
            opened = kernel32.OpenProcess(access, False, int(pid))
            if opened:
                break
        if not opened:
            return None
        target = opened

    try:
        counters = _PMC()
        counters.cb = ctypes.sizeof(_PMC)
        if not psapi.GetProcessMemoryInfo(target, ctypes.byref(counters), counters.cb):
            return None
        return (float(counters.WorkingSetSize) / _MB,
                float(counters.PeakWorkingSetSize) / _MB)
    finally:
        if opened:
            kernel32.CloseHandle(opened)


def _win_global_memory() -> tuple[float, float] | None:
    """(AvailPhys, TotalPhys) を MB で返す。取れなければ None。"""
    import ctypes
    from ctypes import wintypes

    class _MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(_MEMORYSTATUSEX)]
    kernel32.GlobalMemoryStatusEx.restype = wintypes.BOOL

    status = _MEMORYSTATUSEX()
    status.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
    if not kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return float(status.ullAvailPhys) / _MB, float(status.ullTotalPhys) / _MB


def _win_process_entries() -> list[tuple[int, int, str]] | None:
    """全プロセスの `(pid, 親 pid, 実行ファイル名)`。スナップショットが取れなければ None。

    `CreateToolhelp32Snapshot` は **`OpenProcess` を経ない**ので、対話セッションからでも
    セッション0（S4U で走るバッチ）のプロセスが見える（pid で開くと拒否される・モジュール docstring）。
    """
    import ctypes
    from ctypes import wintypes

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    _TH32CS_SNAPPROCESS = 0x00000002
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    snapshot_handle = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snapshot_handle or snapshot_handle == _INVALID_HANDLE_VALUE:
        return None

    entries: list[tuple[int, int, str]] = []
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snapshot_handle, ctypes.byref(entry))
        while ok:
            entries.append((int(entry.th32ProcessID), int(entry.th32ParentProcessID),
                            str(entry.szExeFile)))
            ok = kernel32.Process32NextW(snapshot_handle, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot_handle)
    return entries


def _win_process_tree(root_pid: int) -> list[int]:
    """`root_pid` とその子孫の pid。取れなければ `[root_pid]`。

    **これが無いと重い子を測り損ねる**——`venv\\Scripts\\python.exe` はランチャースタブで、
    実体はベース Python の**孫**として動く。`Popen` が持つ pid／ハンドルはスタブのもので、
    そこを測ると常駐 4MB・フォールト千件台という「静かに正しく見える」値が返る（実体は GB 級）。
    同じ性質は `taskkill /F /T` がツリーごと落とす必要がある理由（#532）と同じ根。
    """
    entries = _win_process_entries()
    if entries is None:
        return [root_pid]

    children: dict[int, list[int]] = {}
    for pid, ppid, _exe in entries:
        children.setdefault(ppid, []).append(pid)

    # 幅優先で子孫を集める。**訪問済みを持つ**——pid は再利用されるので、崩れたスナップショット
    # （親子が循環して見える）で無限ループしないようにする。
    collected: list[int] = []
    seen = {root_pid}
    queue = [root_pid]
    while queue:
        current = queue.pop(0)
        collected.append(current)
        for child in children.get(current, ()):
            if child not in seen:
                seen.add(child)
                queue.append(child)
    return collected


def _proc_status_kb(pid: int | None, key: str) -> float | None:
    """Linux `/proc/<pid>/status` から `key:` の値[kB] を引く。"""
    target = "self" if pid is None else str(int(pid))
    try:
        with open(f"/proc/{target}/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith(key + ":"):
                    return float(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def _proc_meminfo_kb(key: str) -> float | None:
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith(key + ":"):
                    return float(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def rss_mb(pid: int | None = None, handle: int | None = None) -> float | None:
    """現在の常駐メモリ[MB]。`pid` 省略で自プロセス。取れなければ None。

    `handle` は Windows 専用（`Popen._handle`）。他プラットフォームでは無視して `pid` を使う。
    """
    try:
        if sys.platform == "win32":
            counters = _win_memory_counters(pid, handle)
            return None if counters is None else counters[0]
        kb = _proc_status_kb(pid, "VmRSS")
        return None if kb is None else kb / 1024.0
    except Exception:
        return None


def peak_rss_mb(pid: int | None = None, handle: int | None = None) -> float | None:
    """ピーク常駐メモリ[MB]。`pid` 省略で自プロセス。取れなければ None。

    本番規模の posterior は `beta` / `beta_raw`（n_stock x n_factor）が draws x chains ぶん
    保存されて GB 級になる。所要とは別に常駐サイズ自体が律速になりうるので併せて残す（#512）。
    """
    try:
        if sys.platform == "win32":
            counters = _win_memory_counters(pid, handle)
            return None if counters is None else counters[1]
        kb = _proc_status_kb(pid, "VmHWM")
        return None if kb is None else kb / 1024.0
    except Exception:
        return None


def available_mb() -> float | None:
    """空き物理メモリ[MB]。取れなければ None。

    Linux は `MemAvailable`（`MemFree` ではない——ページキャッシュのうち回収可能なぶんを
    含まないと、実際には使える量を過小に見積もる）。
    """
    try:
        if sys.platform == "win32":
            got = _win_global_memory()
            return None if got is None else got[0]
        kb = _proc_meminfo_kb("MemAvailable")
        return None if kb is None else kb / 1024.0
    except Exception:
        return None


def total_mb() -> float | None:
    """物理メモリ総量[MB]。取れなければ None。"""
    try:
        if sys.platform == "win32":
            got = _win_global_memory()
            return None if got is None else got[1]
        kb = _proc_meminfo_kb("MemTotal")
        return None if kb is None else kb / 1024.0
    except Exception:
        return None


def _linux_process_tree(root_pid: int) -> list[int]:
    """Linux 版のプロセスツリー。`/proc/<pid>/stat` の4番目のフィールドが ppid。"""
    import os

    children: dict[int, list[int]] = {}
    try:
        pids = [int(name) for name in os.listdir("/proc") if name.isdigit()]
    except OSError:
        return [root_pid]
    for pid in pids:
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
                content = fh.read()
            # comm は空白や括弧を含みうるので、**最後の ')' より後ろ**を切ってから split する。
            tail = content[content.rindex(")") + 1:].split()
            children.setdefault(int(tail[1]), []).append(pid)
        except (OSError, ValueError, IndexError):
            continue

    collected: list[int] = []
    seen = {root_pid}
    queue = [root_pid]
    while queue:
        current = queue.pop(0)
        collected.append(current)
        for child in children.get(current, ()):
            if child not in seen:
                seen.add(child)
                queue.append(child)
    return collected


def process_tree(root_pid: int) -> list[int]:
    """`root_pid` とその子孫の pid（root を含む）。取れなければ `[root_pid]`。"""
    try:
        if sys.platform == "win32":
            return _win_process_tree(root_pid)
        return _linux_process_tree(root_pid)
    except Exception:
        return [root_pid]


def process_alive(pid: int, name_hint: str = "python") -> bool | None:
    """`pid` のプロセスが今いて、実行ファイル名に `name_hint` を含むか。分からなければ None。

    **名前も照らす**のは pid が再利用されるから（OS の再起動後に別の実行ファイルが同じ pid を
    取りうる）。名前まで同じ別プロセスとは見分けられないので、**見込みの表示にだけ使い**、
    仕事を戻す・捨てるといった書き込みの判断には使わない（`scripts/run_daytime.inflight_alive`）。
    Windows は `_win_process_entries`（`OpenProcess` を経ない＝セッション0も見える）、
    Linux は `/proc/<pid>/comm` を読む。`name_hint=""` は名前を照らさない。
    """
    import os

    hint = name_hint.lower()
    try:
        if sys.platform == "win32":
            entries = _win_process_entries()
            if entries is None:
                return None
            return any(p == pid and hint in exe.lower() for p, _ppid, exe in entries)
        if not os.path.isdir("/proc"):
            return None
        try:
            with open(f"/proc/{int(pid)}/comm", encoding="utf-8", errors="replace") as fh:
                return hint in fh.read().strip().lower()
        except FileNotFoundError:
            return False
    except Exception:
        return None


def tree_rss_mb(root_pid: int) -> tuple[float | None, int]:
    """プロセスツリー全体の常駐メモリ[MB]と、測れたプロセス数。

    **合計すべき理由**は `_win_process_tree` の docstring を参照（ランチャースタブ）。
    1件も測れなければ `(None, 0)`——0.0 と None を区別する（「食っていない」と
    「測れなかった」を同一化しない）。
    """
    total = 0.0
    counted = 0
    for pid in process_tree(root_pid):
        value = rss_mb(pid)
        if value is not None:
            total += value
            counted += 1
    return (total, counted) if counted else (None, 0)


def snapshot(pid: int | None = None, handle: int | None = None) -> dict:
    """1行ログ向けの実測一式。値が取れない項目は None のまま残す（欠測を隠さない）。"""
    return {
        "rss_mb": rss_mb(pid, handle),
        "peak_rss_mb": peak_rss_mb(pid, handle),
        "avail_mb": available_mb(),
        "total_mb": total_mb(),
    }


def format_line(root_pid: int | None = None) -> str:
    """heartbeat 等へ差し込む短い表現。**測れなかったことも `?` として出す**（黙って消さない）。

    `root_pid` を渡すとそのプロセスツリーの合計を出す（省略時は自プロセスのみ）。
    出すのは「そのステップがどれだけ食っているか」と「機械にどれだけ残っているか」の2つ
    ——後者が 0 に張り付くとページアウトが始まり、所要は進行を止めたまま伸びる。
    """
    if root_pid is None:
        used, procs = rss_mb(), 1
    else:
        used, procs = tree_rss_mb(root_pid)
    avail, total = available_mb(), total_mb()

    def _fmt(value: float | None) -> str:
        return "?" if value is None else f"{value:.0f}MB"

    proc_note = "" if procs <= 1 else f"({procs}proc)"
    return f"mem rss={_fmt(used)}{proc_note} avail={_fmt(avail)}/{_fmt(total)}"


# ── CPU（ほかの処理との重なり）────────────────────────────────────────────────
# 表の形: {(pid, 作成時刻): (親 pid, 実行ファイル名, CPU 秒の累計)}。キーに作成時刻を含めるのは
# pid が再利用されるから（同じ pid の別プロセスの累計を差し引くと、負や桁違いの値になる）。

# NtQuerySystemInformation の情報クラス（SystemProcessInformation）と、器が小さいときの戻り値。
_SYSTEM_PROCESS_INFORMATION = 5
_STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
# SYSTEM_PROCESS_INFORMATION（x64）の欄の位置[バイト]。winternl.h の公開部分による。
# Toolhelp の pid・親 pid・実行ファイル名と全件一致することを確かめた（2026-12-15・290 プロセス）。
# 32bit の Python では位置が違うので読まない（None）。
_SPI_CREATE, _SPI_USER, _SPI_KERNEL = 32, 40, 48
_SPI_NAME_LEN, _SPI_NAME_PTR = 56, 64
_SPI_PID, _SPI_PPID = 80, 88


def _win_cpu_table() -> dict[tuple[int, int], tuple[int, str, float]] | None:
    """全プロセスの CPU 時間の表（Windows）。**`OpenProcess` を経ない**——モジュール docstring。"""
    import ctypes

    if ctypes.sizeof(ctypes.c_void_p) != 8:
        return None
    ntdll = ctypes.WinDLL("ntdll")
    query = ntdll.NtQuerySystemInformation
    query.argtypes = [ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong)]
    query.restype = ctypes.c_ulong      # NTSTATUS を符号なしで受け、定数と比べる

    size = 1 << 20
    for _ in range(6):                  # 読む間にプロセスが増えると足りなくなる。数回だけ広げ直す
        buf = ctypes.create_string_buffer(size)
        need = ctypes.c_ulong(0)
        status = query(_SYSTEM_PROCESS_INFORMATION, buf, size, ctypes.byref(need))
        if status == _STATUS_INFO_LENGTH_MISMATCH:
            size = max(size * 2, need.value + (1 << 16))
            continue
        if status != 0:
            return None
        break
    else:
        return None

    raw, base = buf.raw, ctypes.addressof(buf)

    def _int(at: int, signed: bool = False) -> int:
        return int.from_bytes(raw[at:at + 8], "little", signed=signed)

    table: dict[tuple[int, int], tuple[int, str, float]] = {}
    off = 0
    while off + _SPI_PPID + 8 <= len(raw):
        nxt = int.from_bytes(raw[off:off + 4], "little")
        # 名前は同じ器の中を指す。ポインタを直接たどらず、器の中の位置として切り出す
        # （外を指していたら名前を空にする＝器の外のメモリを読まない）。
        name_len = int.from_bytes(raw[off + _SPI_NAME_LEN:off + _SPI_NAME_LEN + 2], "little")
        start = _int(off + _SPI_NAME_PTR) - base
        name = (raw[start:start + name_len].decode("utf-16-le", "replace")
                if name_len and 0 <= start <= len(raw) - name_len else "")
        cpu = (_int(off + _SPI_USER, True) + _int(off + _SPI_KERNEL, True)) / 1e7   # 100ns 単位
        table[(_int(off + _SPI_PID), _int(off + _SPI_CREATE, True))] = (_int(off + _SPI_PPID), name, cpu)
        if not nxt:
            break
        off += nxt
    return table or None


def _linux_cpu_table() -> dict[tuple[int, int], tuple[int, str, float]] | None:
    """全プロセスの CPU 時間の表（Linux）。`/proc/<pid>/stat` の utime・stime・starttime。"""
    import os

    tick = float(os.sysconf("SC_CLK_TCK"))
    table: dict[tuple[int, int], tuple[int, str, float]] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", encoding="utf-8", errors="replace") as fh:
                content = fh.read()
            # comm は空白や括弧を含みうるので、最後の ')' で切る（`_linux_process_tree` と同じ）。
            name = content[content.index("(") + 1:content.rindex(")")]
            tail = content[content.rindex(")") + 1:].split()
            # tail[i] は stat の (i+3) 番目: ppid=4・utime=14・stime=15・starttime=22
            ppid, utime, stime, started = int(tail[1]), int(tail[11]), int(tail[12]), int(tail[19])
        except (OSError, ValueError, IndexError):
            continue
        table[(int(entry), started)] = (ppid, name, (utime + stime) / tick)
    return table or None


def cpu_table() -> dict[tuple[int, int], tuple[int, str, float]] | None:
    """全プロセスの `{(pid, 作成時刻): (親 pid, 実行ファイル名, CPU 秒の累計)}`。取れなければ None。"""
    try:
        if sys.platform == "win32":
            return _win_cpu_table()
        if sys.platform.startswith("linux"):
            return _linux_cpu_table()
        return None
    except Exception:
        return None


def cpu_count() -> int:
    """論理コア数（取れなければ 1）。「ほか」が何コア分かを全体の割合へ直すのに使う。"""
    import os

    return os.cpu_count() or 1


def split_cpu(prev: dict, cur: dict, root_pid: int, helpers: dict[str, str] | None = None) -> dict:
    """2 枚の `cpu_table` の間に使われた CPU 秒を分ける（純関数）。

    - `own`: `root_pid` とその子孫（`cur` の親子関係で辿る。子の作成時刻が親より前なら、再利用された
      pid の親子なので辿らない）
    - `helpers`: `{実行ファイル名（小文字）: 表示名}` に当たるプロセス（DB のサーバーなど、
      ステップのために働く別プロセス）。表示名ごとに合計する
    - `others`: それ以外。pid 0（System Idle Process＝空き時間）は数えない。`others_by_name` に内訳

    `prev` に無いプロセスは区間の中で生まれたので、累計の全量を区間の分とする。`cur` に無い
    （区間の中で終わった）プロセスは数えられない。差が負（数え直し）は 0 とする。
    """
    labels = {name.lower(): label for name, label in (helpers or {}).items()}
    created = {pid: when for (pid, when) in cur}
    children: dict[int, list[int]] = {}
    for (pid, when), (ppid, _name, _cpu) in cur.items():
        if pid != ppid and when >= created.get(ppid, when):
            children.setdefault(ppid, []).append(pid)
    own: set[int] = set()
    queue = [root_pid]
    while queue:
        pid = queue.pop()
        if pid in own:
            continue
        own.add(pid)
        queue.extend(children.get(pid, ()))

    out: dict = {"own": 0.0, "others": 0.0, "helpers": {}, "others_by_name": {}}
    for key, (_ppid, name, cpu) in cur.items():
        if key[0] == 0:
            continue
        before = prev.get(key)
        delta = cpu - before[2] if before is not None else cpu
        if delta <= 0:
            continue
        if key[0] in own:
            out["own"] += delta
        elif name.lower() in labels:
            label = labels[name.lower()]
            out["helpers"][label] = out["helpers"].get(label, 0.0) + delta
        else:
            out["others"] += delta
            out["others_by_name"][name] = out["others_by_name"].get(name, 0.0) + delta
    return out


if __name__ == "__main__":
    target = int(sys.argv[1]) if len(sys.argv) > 1 else None
    for key, value in snapshot(target).items():
        print(f"{key:14s} {value if value is None else round(value, 1)}")
