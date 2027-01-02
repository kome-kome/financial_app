"""全ローカルバッチの「いま・これまで・この先」を1つの形にまとめる層。

読み手は3つで、**同じ関数から作る**（画面と md で語彙や判定が分かれないように）:

- `GET /api/batch/overview`（`routers/morning.py`）→ 画面 `/batches`
- `.logs/BATCH_STATUS.md` … 各バッチの開始時・終了時に `scripts/batch_common.run_batch` が書き直す
  （コミットしない。リポジトリは公開で、中身は毎晩変わる）
- `python -m batch_status --calendar` … DEPLOYMENT.md の暦の Mermaid 図（`tests/test_batch_status.py` が一致を照合）

材料はどれも既存の正本で、ここでは**組み合わせるだけ**:

| 材料 | 正本 |
|---|---|
| 一覧・暦・窓・足跡の閾値 | `batch_freshness.WATCHED`（`Trigger` は各 `run_*.py` の定数） |
| いま走っているか | `batch_activity.read_activity`（`.logs/<prefix>.running.json`） |
| これまでの実行 | `batch_history`（`.logs/<prefix>_YYYYMMDD.log` の骨格の行） |
| 足跡 | `batch_freshness.collect` / `summarize`（`app_settings`） |
| 日中キュー | `scripts/run_daytime` の読み取り関数（`--queue` と同じ見込み） |

## 守ること

- **バッチを落とさない**。`write_status_md` は何が起きても例外を外へ出さず、理由を文字列で返す。
- `scripts/check_batch_freshness.py` を import しない（import 時に接続先を書き換える・`batch_freshness` の冒頭）。
- 置き場所は `batch_activity.LOG_DIR` を**呼ぶたびに**読む（テストの差し替えを効かせ、本物の md を上書きしない）。
- 足跡や日中キューが読めなくても、読めた部分だけで組み立てる（読めなかったことは `errors` に残す）。
"""
from __future__ import annotations

import argparse
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import batch_activity  # noqa: E402
import batch_history  # noqa: E402
from batch_freshness import JST, WATCHED, Trigger, collect, summarize  # noqa: E402

STATUS_MD_NAME = "BATCH_STATUS.md"

# 画面が既定で読む過去の幅と、予定を描く先の幅（日）。7 日に切り替えられるので過去は 7 日ぶん返す。
VIEW_PAST_DAYS = 7
VIEW_FUTURE_DAYS = 2
# 状態 md のガント図に載せる過去の幅（日）。md は一目で読むものなので画面より短い。
MD_PAST_DAYS = 3
# 前回の実行を探す幅（日）。月次でも前回が入る長さ。
LAST_RUN_LOOKBACK_DAYS = 40

OUTCOME_JA = {"running": "実行中", "ok": "成功", "failed": "失敗", "quarantined": "不採用",
              "timeout": "打ち切り", "interrupted": "途中で消えた", "empty": "空振り", "gave_up": "見送り（門）"}
STATE_JA = {"running": "実行中", "waiting": "待機中", "stale": "残骸（異常終了）", "idle": "停止中"}
LEVEL_JA = {"fresh": "新しい", "warn": "注意", "alert": "古い", "unknown": "不明"}
# 収束ゲートが見る変数の、予備知識なしで読める呼び名（`macro_beta_inference.gate_values` の鍵）。無い名前はそのまま出す。
GATE_VAR_JA = {"alpha": "会社ごとの基準値 alpha", "beta": "会社ごとのマクロ指標への反応 beta",
               "mu_universe": "マクロ指標への反応の全社平均 mu_universe"}


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def _jst(dt: Optional[datetime], fmt: str = "%m/%d %H:%M") -> str:
    return dt.astimezone(JST).strftime(fmt) if dt else "—"


def _parse(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def log_dir() -> Path:
    return batch_activity.LOG_DIR


def is_local(directory: Optional[Path] = None) -> bool:
    """ログの置き場所があるか（＝バッチが走る PC か）。Render には `.logs/` が無い（git 管理外）。"""
    return (directory or log_dir()).is_dir()


def quarantine_reason(run: dict) -> Optional[str]:
    """収束ゲートで不採用になった理由の文（画面と状態 md が同じ文を使う）。不採用の段が無ければ None。

    `run` は `batch_history.Run.to_dict` の形。「失敗」としか出ないと、PC を使っていたせいで落ちたと読まれる（#1632）。
    """
    if run["outcome"] not in ("quarantined", "failed"):
        return None
    step = next((s for s in reversed(run["steps"]) if s.get("quarantine")), None)
    if step is None:
        return None
    over, threshold = step["quarantine"]["over"], step["quarantine"]["threshold"]
    values = ""
    if over and threshold is not None:
        name = max(over, key=over.get)
        others = f"、ほか {len(over) - 1} つ" if len(over) > 1 else ""
        values = f"（{GATE_VAR_JA.get(name, name)} が {over[name]:g}{others}・合格は {threshold:g} 以下）"
    return (f"{step['name']} の計算は最後まで終わりましたが、答えが安定したかの検査（r_hat）に通らず、"
            f"結果を採用しませんでした{values}。前に採用した結果を使い続けています。")


def _footprints(db, now: datetime, get=None) -> tuple[dict, Optional[str]]:
    """label → 足跡の行（`summarize` の形）。読めなければ空と理由。"""
    try:
        own = db is None and get is None
        if own:
            from database import SessionLocal
            db = SessionLocal()
        try:
            snap = collect(db, now, get=get)
        finally:
            if own:
                db.close()
        rows = summarize(snap)["rows"]
        return {r["label"]: r for r in rows}, None
    except Exception as e:      # noqa: BLE001 — 表示のために全体を止めない
        return {}, f"足跡（app_settings）を読めない: {e}"


def daytime_queue(db=None, today: Optional[date] = None) -> dict:
    """日中キューの中身と、次の実走で取り出す見込み（`run_daytime --queue` と同じ関数で当てる）。

    **書かない。** `apply_schedule(write=False, preview_reclaim=True)` は回収と暦を見込むだけ。
    """
    from scripts import run_daytime as rd

    own = db is None
    if own:
        db = rd._session()
    try:
        today = today or rd._today()
        queue = rd.read_queue(db)
        mark = rd.read_inflight(db)
        planned, notes = rd.apply_schedule(today, db=db, write=False, preview_reclaim=True)
        override = rd.read_holiday_override(today, db)
        picked, why = rd.select_jobs(planned, today, override)
        kind = rd.blocked_by(today, override)
    finally:
        if own:
            db.close()
    items = []
    for key in planned:
        job = rd.JOBS.get(key)
        items.append({
            "key": key,
            "name": job.name if job else None,
            "known": job is not None,
            "measured_min": job.measured_min if job else None,
            # 未知の仕事は敏感側に倒す（`--peek` と同じ）
            "sensitive": job.parallel_sensitive if job else True,
            "next_take": key in picked,
            "queued": key in queue,
        })
    inflight = None
    if mark:
        held = mark.get("jobs") or ([mark["job"]] if mark.get("job") else [])
        inflight = {"jobs": held, "state": mark.get("state"), "at": mark.get("at"),
                    "alive": rd.inflight_alive(mark)}
    return {"items": items, "inflight": inflight, "blocked_by": kind,
            "notes": [n for n in [*notes, why] if n],
            "budget_each_min": rd.budget_share(len(picked)) if picked else None}


def build_overview(db=None, now: Optional[datetime] = None, past_days: int = VIEW_PAST_DAYS,
                   future_days: int = VIEW_FUTURE_DAYS, directory: Optional[Path] = None,
                   get=None, queue_reader: Optional[Callable[[], dict]] = None) -> dict:
    """全バッチの概観。`db` は足跡と日中キューを読む DB セッション（None なら自分で開く）。

    `get` は足跡の読み取りの継ぎ目、`queue_reader` は日中キューの継ぎ目（テストが差し替える）。
    ログやマーカーが無い環境（Render）では `local: False` を返し、足跡だけで組み立てる。
    """
    now = now or datetime.now(timezone.utc)
    directory = directory or log_dir()
    local = is_local(directory)
    errors: list[str] = []

    prints, err = _footprints(db, now, get)
    if err:
        errors.append(err)

    activity = {"running": [], "stale": [], "waiting": []}
    if local:
        try:
            activity = batch_activity.read_activity(now=now, log_dir=directory)
        except Exception as e:  # noqa: BLE001
            errors.append(f"実行中マーカーを読めない: {e}")
    running = {r["log_prefix"]: r for r in activity.get("running", [])}
    stale = {r["log_prefix"]: r for r in activity.get("stale", [])}
    waiting = {r["log_prefix"]: r for r in activity.get("waiting", [])}

    since = now - timedelta(days=past_days)
    until = now + timedelta(days=future_days)
    batches = []
    for w in WATCHED:
        runs, last = [], None
        if local:
            try:
                all_runs = batch_history.runs_since(
                    w.log_prefix, now - timedelta(days=LAST_RUN_LOOKBACK_DAYS), directory)
            except Exception as e:  # noqa: BLE001
                all_runs = []
                errors.append(f"{w.label} のログを読めない: {e}")
            is_running = w.log_prefix in running
            # いま走っているのは、見送りを除いた最後の1本だけ（それより前で終わりの無いものは途中で
            # 消えた）。同じバッチの 2 本目が門で見送ると、走っている実行は並びの最後ではない（#1517）
            live = max((i for i, r in enumerate(all_runs) if not r.gave_up), default=None) \
                if is_running else None
            dicts = [r.to_dict(running=i == live) for i, r in enumerate(all_runs)]
            for d in dicts:
                d["reason"] = quarantine_reason(d)
            runs = [d for d, r in zip(dicts, all_runs) if (r.end or now) >= since]
            # 「前回」は最後に**終わった**実行（走っていればそれ）。始まった順だと、正常に終わった夜でも
            # 途中で見送った 2 本目が「前回」になる。途中で消えた実行は終わりが無いので始まりで比べる
            ended = [(r.end or (now if i == live else r.start), i) for i, r in enumerate(all_runs)]
            last = dicts[max(ended)[1]] if ended else None
        if w.log_prefix in running:
            state, mark = "running", running[w.log_prefix]
        elif w.log_prefix in waiting:
            state, mark = "waiting", {}
        elif w.log_prefix in stale:
            state, mark = "stale", stale[w.log_prefix]
        else:
            state, mark = "idle", {}
        trig: Optional[Trigger] = w.trigger
        fp = prints.get(w.label)
        batches.append({
            "label": w.label,
            "log_prefix": w.log_prefix,
            "task_name": w.task_name,
            "schedule": trig.text() if trig else None,
            "next_at": _iso(trig.next_after(now)) if trig else None,
            "planned": [_iso(t) for t in trig.fires_between(now, until)] if trig else [],
            "window_min": w.window_min,
            "state": state,
            "step": mark.get("step"),
            "started_at": mark.get("started_at"),
            "heartbeat_at": mark.get("heartbeat_at"),
            # 門の前で待っている（ADR-0090）。同じバッチを手で 2 本目に叩いたときは実行中と並ぶ。
            "wait": None if w.log_prefix not in waiting else {
                k: waiting[w.log_prefix].get(k) for k in ("since", "reason", "waiting_for",
                                                         "give_up_at", "eligible", "wait_sec")},
            "footprint": None if fp is None else {
                k: fp.get(k) for k in ("status", "level", "last_run", "last_success",
                                       "age_h", "stale_h")},
            "last": last,
            "runs": runs,
        })

    queue = None
    if local:
        try:
            queue = (queue_reader or (lambda: daytime_queue(db)))()
        except Exception as e:  # noqa: BLE001
            errors.append(f"日中キューを読めない: {e}")

    from scripts import run_nightly
    return {"now": _iso(now), "local": local, "past_days": past_days,
            "future_days": future_days, "nightly_trigger": run_nightly.TRIGGER_TIME,
            "batches": batches, "queue": queue, "errors": errors}


# ── 状態 md ────────────────────────────────────────────────────────────────

def _mermaid_label(text: str) -> str:
    """Mermaid のタスク名に使えない記号を外す。`:` は名前と属性の区切りなので、時刻は「17時20分」へ書き換える。"""
    text = re.sub(r"(\d{1,2}):(\d{2})", r"\1時\2分", text)
    return text.replace(":", "：").replace("#", "＃").replace(";", "；")


def _dur(minutes: float) -> str:
    """窓の長さの表記（960 → 16時間・15 → 15分）。"""
    m = int(round(minutes))
    return f"{m // 60}時間" if m % 60 == 0 else f"{m}分"


def _md_cell(text: str) -> str:
    """表のセルに入れる文字列（`|` と改行を外す）。"""
    return text.replace("|", "／").replace("\n", " ")


def _gantt_tag(outcome: str) -> str:
    return {"ok": "done", "running": "active", "empty": "done"}.get(outcome, "crit")


def render_markdown(ov: dict) -> str:
    """概観を md へ。表・直近の実行のガント図・日中キューの3つ。"""
    now = _parse(ov["now"]) or datetime.now(timezone.utc)
    lines = [
        "# ローカルバッチの状態",
        "",
        f"> 自動生成（`batch_status.py`・{_jst(now, '%Y-%m-%d %H:%M')} JST）。各バッチの開始時と終了時に"
        "書き直す。手で直さない。画面は `/batches`。",
        "",
    ]
    if ov.get("errors"):
        lines += ["> [!WARNING]", *[f"> {e}" for e in ov["errors"]], ""]

    lines += ["| バッチ | いま | 前回の実行（JST） | 結果 | 足跡 | 次の予定 |",
              "|---|---|---|---|---|---|"]
    for b in ov["batches"]:
        state = STATE_JA.get(b["state"], b["state"])
        if b["state"] == "running" and b.get("step"):
            state += f"（{b['step']}）"
        elif b["state"] == "waiting" and b.get("wait"):
            state += f"（{_md_cell(b['wait'].get('reason') or '')}）"
        last = b.get("last")
        fp = b.get("footprint") or {}
        if last:
            span = f"{_jst(_parse(last['start']))} → {_jst(_parse(last['end'])) if last['end'] else '…'}"
            result = OUTCOME_JA.get(last["outcome"], last["outcome"])
            if last.get("trial"):
                result += "（試し実行）"
            if last["outcome"] == "quarantined" and last.get("reason"):
                result += "：" + _md_cell(last["reason"])
        elif fp.get("last_run"):
            # run_batch を通らないもの（watchdog）はログの骨格が無い。足跡の時刻だけ出す
            span, result = f"{_jst(_parse(fp['last_run']))}（足跡）", "—"
        else:
            span, result = "—", "—"
        foot = LEVEL_JA.get(fp.get("level"), "—")
        nxt = _jst(_parse(b.get("next_at")))
        lines.append(f"| {b['label']} | {state} | {span} | {result} | {foot} | {nxt}（{b.get('schedule') or '—'}） |")

    since = now - timedelta(days=MD_PAST_DAYS)
    gantt = ["```mermaid", "gantt",
             f"  title 直近{MD_PAST_DAYS}日の実行（JST）",
             "  dateFormat YYYY-MM-DD HH:mm", "  axisFormat %m/%d %H:%M"]
    n = 0
    for b in ov["batches"]:
        rows = []
        waits = [(_parse(r.get("waited_from")), _parse(r["start"])) for r in b.get("runs", [])
                 if r.get("waited_from") and r.get("outcome") != "gave_up"]
        if b.get("wait") and b["wait"].get("since"):
            waits.append((_parse(b["wait"]["since"]), now))
        for w_from, w_to in waits:
            if w_from is None or w_to is None or w_to < since:
                continue
            n += 1
            w_to = max(w_to, w_from + timedelta(minutes=1))
            label = _mermaid_label(f"門の前で待機 {_jst(w_from, '%d日%H:%M')}")
            rows.append(f"  {label} :w{n}, {_jst(w_from, '%Y-%m-%d %H:%M')}, "
                        f"{_jst(w_to, '%Y-%m-%d %H:%M')}")
        for r in b.get("runs", []):
            start = _parse(r["start"])
            end = _parse(r["end"]) or now
            if end < since:
                continue
            end = max(end, start + timedelta(minutes=1))   # 1分未満の帯は Mermaid が描かない
            n += 1
            what = OUTCOME_JA.get(r["outcome"], r["outcome"]) + ("（試し実行）" if r.get("trial") else "")
            label = _mermaid_label(f"{what} {_jst(start, '%d日%H:%M')}")
            rows.append(f"  {label} :{_gantt_tag(r['outcome'])}, r{n}, "
                        f"{_jst(start, '%Y-%m-%d %H:%M')}, {_jst(end, '%Y-%m-%d %H:%M')}")
        if rows:
            gantt += [f"  section {_mermaid_label(b['label'])}", *rows]
    gantt.append("```")
    lines += ["", f"## 直近{MD_PAST_DAYS}日の実行", ""]
    lines += gantt if n else ["（この期間の実行は無い）"]

    lines += ["", "## 日中キュー", ""]
    q = ov.get("queue")
    if q is None:
        lines.append("（読めない、またはこの環境にはキューが無い）")
    elif not q["items"]:
        lines.append("（空）")
    else:
        lines += ["| 順 | 仕事 | 実測 | 並走に敏感 | 次の実走で取り出す |", "|---|---|---|---|---|"]
        for i, it in enumerate(q["items"], 1):
            mins = "—" if it["measured_min"] is None else f"{it['measured_min']:.0f}分"
            lines.append(f"| {i} | {it['key']} | {mins} | {'はい' if it['sensitive'] else 'いいえ'} | "
                         f"{'○' if it['next_take'] else ''} |")
    if q and q.get("notes"):
        lines += ["", *[f"- {note}" for note in q["notes"]]]
    lines.append("")
    return "\n".join(lines)


def status_md_path() -> Path:
    return log_dir() / STATUS_MD_NAME


def write_status_md(out: Optional[Path] = None, db=None, now: Optional[datetime] = None
                    ) -> Optional[str]:
    """状態 md を書き直す。**例外を外へ出さない**——書けなければ理由を返す（バッチ側は警告1行に留める）。"""
    try:
        text = render_markdown(build_overview(db=db, now=now))
        path = out or status_md_path()
        if not path.parent.is_dir():
            return f"置き場所が無い: {path.parent}"
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)            # 読み手が書きかけを読まないよう置き換えで書く
        return None
    except Exception as e:  # noqa: BLE001
        return f"状態 md を書けない: {e}"


# ── 暦の図（DEPLOYMENT.md） ────────────────────────────────────────────────

_REF_DAY = datetime(2000, 1, 1)        # 図の基準日。月初の図では日付＝月の日になる


def _bar(label: str, tag: str, start: datetime, minutes: float) -> str:
    end = start + timedelta(minutes=minutes)
    return (f"  {_mermaid_label(label)} :{tag}, {start:%Y-%m-%d %H:%M}, {end:%Y-%m-%d %H:%M}")


def _at(day: int, trig: Trigger) -> datetime:
    h, m = divmod(trig.minutes, 60)
    return _REF_DAY.replace(day=day, hour=h, minute=m)


def calendar_mermaid() -> str:
    """暦の図（Mermaid のガント図2枚）。帯の長さは**窓**（約束の上限）で、実測の所要ではない。

    1枚目は毎日・毎週のバッチを1日の上に、2枚目は月次系が起動する月初の数日を描く。値は `WATCHED` の
    `Trigger` と窓だけから作るので、時刻や窓を動かせば図も変わる（貼り直さないとテストが落ちる）。
    """
    daily = [w for w in WATCHED if w.trigger and w.trigger.kind != "monthly"]
    monthly = [w for w in WATCHED if w.trigger and w.trigger.kind == "monthly"]
    last_day = max((d for w in monthly for d in w.trigger.days), default=1)
    out = ["```mermaid", "gantt", "  title 毎日・毎週のバッチ（JST・帯は起動から窓の長さ。重なる帯は門で順に始まる）",
           "  dateFormat YYYY-MM-DD HH:mm", "  axisFormat %H:%M"]
    for w in sorted(daily, key=lambda w: w.trigger.minutes):
        out.append(f"  section {_mermaid_label(w.label)}")
        out.append(_bar(f"{w.trigger.text()}・窓{_dur(w.window_min)}", "active",
                        _at(1, w.trigger), w.window_min))
    out += ["```", "", "```mermaid", "gantt",
            f"  title 月初の{last_day}日間（JST・帯は起動から窓の長さ。重なる帯は門で順に始まる）",
            "  dateFormat YYYY-MM-DD HH:mm", "  axisFormat %d日 %H:%M"]
    for w in monthly:
        out.append(f"  section {_mermaid_label(w.label)}")
        for d in w.trigger.days:
            out.append(_bar(f"{w.trigger.text()}・窓{_dur(w.window_min)}", "crit",
                            _at(d, w.trigger), w.window_min))
    for w in sorted(daily, key=lambda w: w.trigger.minutes):
        # 週1回のもの（日曜のバックアップ）は月初に来るとは限らないので描かない。平日のもの（日中）は
        # 月初の各日が平日なら起動する（月次と重なる日は並走に敏感な仕事を取り出さない・`run_daytime.blocked_by`）。
        if w.trigger.kind == "weekly" and len(w.trigger.days) < 5:
            continue
        note = "" if w.trigger.kind == "daily" else "（平日なら）"
        out.append(f"  section {_mermaid_label(w.label)}")
        for d in range(1, last_day + 1):
            out.append(_bar(f"{d}日 {w.trigger.time}{note}", "active", _at(d, w.trigger), w.window_min))
    out.append("```")
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="ローカルバッチの状態 md と暦の図を作る（読み取り専用）")
    ap.add_argument("--write", action="store_true", help=f".logs/{STATUS_MD_NAME} を書き直す")
    ap.add_argument("--out", type=Path, help="--write の書き先（既定は .logs/BATCH_STATUS.md）")
    ap.add_argument("--calendar", action="store_true", help="DEPLOYMENT.md に貼る暦の Mermaid を出す")
    args = ap.parse_args(argv)
    if args.calendar:
        sys.stdout.reconfigure(encoding="utf-8")
        print(calendar_mermaid())
        return 0
    if args.write:
        note = write_status_md(out=args.out)
        if note:
            print(note, file=sys.stderr)
            return 1
        print(f"書いた: {args.out or status_md_path()}")
        return 0
    sys.stdout.reconfigure(encoding="utf-8")
    print(render_markdown(build_overview()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
