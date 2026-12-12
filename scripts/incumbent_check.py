"""買いに使っているモデル（現職）が単純な基準線を下回っていないかを、毎月の写しで年 1 回点検する読むだけの CLI（#1430）。

規則は `docs/prereg/incumbent-check.md`（本文は main へのマージで凍結）。判定は道具が機械的に付ける。読み手は手で
判定し直さない。

## 手続き

- **予測と答え**: `measure_live_oos` と同じ関数で、`prediction_snapshots` の写しを 52 週先の答えで採点する（起点は写した日・
  上場廃止した社は最後の終値で手仕舞った値で入れる）。答えの作り方を書き写さない
- **比べる行**: 写した日ごと・現職ごとに、その現職と単純な基準線（写しの源 `simple_baseline`）の両方に値があり、答えもある社。
  片方の写しが別の日になった月は、そろった写しとして数えない
- **量**: rank-IC の差と上位 10 社超過の差（現職 − 基準線）の、その年の写しの平均。検定はしない
- **判定**（`verdict`）: 写しが `MIN_SNAPSHOTS` 本に満たなければ「判定できない」、両方負なら「下回った年」、両方正なら
  「上回った年」、それ以外は「割れた年」。判定できた年で `STREAK_TO_ACT` 年続けて下回ったら、現職から外すかを決める
  Issue を起票する合図を出す。**自動では何も変えない**
- **読む時期**: その年の 12 月の写しの答えが出そろってから（`year_closed`）。まだの年は写しの本数だけを出し、差の数字は
  出さない（途中の数字を見て判断しないため）
- **過ぎた年**: 文書の「点検の記録」の表にある年は計算し直さず、表の判定で連続を数える（後で株価が訂正されても動かさない）

**DB へは書かない。文書も書き換えない**（表へ足す行を出力し、足すのは PR）。日中キュー `measure:incumbent-check`（並走に
敏感・数分）で単独に回す。結果は `scripts/.cache/incumbent_check.json`。

終了コード: 0 = 完了（判定する年が無くても 0）/ 2 = 事前登録の不一致 / 3 = 写しか週次株価が空。

実行:
    python -m scripts.incumbent_check --prereg docs/prereg/incumbent-check.md --prereg-sha <凍結値>
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterable, Optional, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import prediction_snapshots as PS  # noqa: E402
from plugins.macro_snapshots import oof_backtest  # noqa: E402
from scripts import prereg  # noqa: E402
from scripts.measure_live_oos import (  # noqa: E402
    M2, M6, MAIN_WEEKS, START_SNAPSHOT, TOP_K, InputMissing, _residuals, _short, answers_for, collect_predictions,
    global_last_date, index_prices, load_inputs, matured,
)

PREREG = "docs/prereg/incumbent-check.md"
ISSUE = 1422
_OUT = ROOT / "scripts" / ".cache" / "incumbent_check.json"
EXIT_INPUT = 3

# 事前登録 §2〜§4 の対象と線（本文と同じ値。変えるなら文書を凍結し直す）。
# 現職 → 数え始める年。`routers.analysis.PRODUCTION_MODELS` と同じ顔ぶれであることをテストが照合する。現職が入れ替わったら、
# 現職になった後の最初の 1 月の年を書く。
INCUMBENTS = {M6: 2027, M2: 2027}
BASELINE = PS.BASELINE_SOURCE
MIN_SNAPSHOTS = 10                    # 1 年の写しがこの本数に満たなければ判定しない
STREAK_TO_ACT = 2                     # この年数続けて下回ったら Issue を起票する

NOT_JUDGED, BELOW, ABOVE, SPLIT = "判定できない", "下回った年", "上回った年", "割れた年"
VERDICTS = (NOT_JUDGED, BELOW, ABOVE, SPLIT)

LEDGER_HEADING = "### 点検の記録"
LEDGER_COLUMNS = ("年", "モデル", "写しの本数", "rank-IC の差", "上位10社超過の差", "判定", "下回った年の連続", "記録日")
_YEAR_RE = re.compile(r"\d{4}")


# ── 差と判定（純関数）───────────────────────────────────────────────────────────

def pair_diffs(preds: dict, y: dict, a: str, b: str, sds: Sequence[str]) -> dict:
    """`{写した日: (rank-IC の差, 上位 10 社超過の差)}`（a − b）。両方に値があり答えもある社だけで比べる。

    どちらかの量が作れない写し（社が少なすぎる等）は入れない。
    """
    pa, pb = preds.get(a) or {}, preds.get(b) or {}
    ya, yb = y.get(a) or {}, y.get(b) or {}
    common = {}
    for sd in sds:
        ecs = {ec for ec in (pa.get(sd) or {}).keys() & (pb.get(sd) or {}).keys()
               if (sd, ec) in ya and (sd, ec) in yb}
        if ecs:
            common[sd] = ecs
    if not common:
        return {}
    days = sorted(common)

    def _series(pred: dict, ys: dict) -> tuple[dict, dict]:
        o = oof_backtest(_residuals(pred, ys, days, common))
        return (o.get("rank_ic_by_period") or {},
                (o.get("top_k_excess_return_by_period") or {}).get(str(TOP_K)) or {})

    (ic_a, top_a), (ic_b, top_b) = _series(pa, ya), _series(pb, yb)
    return {sd: (ic_a[sd] - ic_b[sd], top_a[sd] - top_b[sd]) for sd in days
            if all(s.get(sd) is not None for s in (ic_a, ic_b, top_a, top_b))}


def year_means(diffs: dict) -> dict:
    """写しごとの差 → 本数と 2 つの量の平均。"""
    n = len(diffs)
    return {"n_snapshots": n,
            "rank_ic_diff": statistics.mean(d[0] for d in diffs.values()) if n else None,
            "top_k_excess_diff": statistics.mean(d[1] for d in diffs.values()) if n else None}


def verdict(n_snapshots: int, rank_ic_diff: Optional[float], top_k_excess_diff: Optional[float]) -> str:
    """事前登録 §4 の 1 年の判定。"""
    if n_snapshots < MIN_SNAPSHOTS or rank_ic_diff is None or top_k_excess_diff is None:
        return NOT_JUDGED
    if rank_ic_diff < 0 and top_k_excess_diff < 0:
        return BELOW
    if rank_ic_diff > 0 and top_k_excess_diff > 0:
        return ABOVE
    return SPLIT


def year_closed(year: int, snapshot_dates: Iterable[str], horizon_end: str) -> bool:
    """その年の 12 月の写しの答えが出そろったか。12 月の写しが無い年は、12 月 31 日に写したとみなして待つ。"""
    december = [sd for sd in snapshot_dates if sd.startswith(f"{year}-12")]
    return matured(max(december, default=f"{year}-12-31"), MAIN_WEEKS, horizon_end)


def below_streak(verdicts_by_year: dict) -> int:
    """最後の年までに「下回った年」が続いた数。「判定できない」年は飛ばす（数えず、切らない）。"""
    n = 0
    for year in sorted(verdicts_by_year):
        v = verdicts_by_year[year]
        if v == NOT_JUDGED:
            continue
        n = n + 1 if v == BELOW else 0
    return n


# ── 点検の記録の表 ──────────────────────────────────────────────────────────────

def ledger_rows(text: str) -> dict:
    """文書の追記節の「点検の記録」の表 → `{モデルの略称: {年: 判定}}`。行が無ければ空。

    判定の欄が決めた 4 つのどれでもない行は ValueError（黙って飛ばすと連続の回数が変わる）。
    """
    out: dict = {}
    for line in prereg.appendix_section(text, LEDGER_HEADING).split("\n"):
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) != len(LEDGER_COLUMNS) or not _YEAR_RE.fullmatch(cells[0]):
            continue
        if cells[5] not in VERDICTS:
            raise ValueError(f"点検の記録の {cells[0]} 年 {cells[1]} の判定 {cells[5]!r} が読めない（{VERDICTS} のどれか）")
        out.setdefault(cells[1], {})[int(cells[0])] = cells[5]
    return out


def _f(v: Optional[float]) -> str:
    return "-" if v is None else f"{v:+.4f}"


def ledger_line(reading: dict, today: str) -> str:
    """表へ足す 1 行（`ledger_rows` が読み戻せる形）。"""
    cells = [str(reading["year"]), _short(reading["model"]), str(reading["n_snapshots"]),
             _f(reading["rank_ic_diff"]), _f(reading["top_k_excess_diff"]), reading["verdict"],
             str(reading["below_streak"]), today]
    return "| " + " | ".join(cells) + " |"


# ── まとめ ──────────────────────────────────────────────────────────────────────

def run(rows: Iterable[tuple], prices: dict, today: str, history: dict) -> dict:
    """純関数の本体（DB に触らない）。`history` は `ledger_rows` の戻り値。

    `rows` は写しの行、`prices` は `load_weekly_prices_chunked` の戻り値（`measure_live_oos.load_inputs`）。
    """
    preds, _missing = collect_predictions(rows)
    px = index_prices(prices)
    global_last = global_last_date(px)
    if not preds or global_last is None:
        raise InputMissing("写しか週次株価が空")
    horizon_end = min(today, global_last)
    dates = sorted({sd for by_sd in preds.values() for sd in by_sd})
    mature = [sd for sd in dates if matured(sd, MAIN_WEEKS, horizon_end)]
    used = {s: preds[s] for s in (*INCUMBENTS, BASELINE) if s in preds}
    y, _counts = answers_for(used, px, mature, MAIN_WEEKS, START_SNAPSHOT, True, global_last)

    last_year = date.fromisoformat(today).year
    readings, waiting, reference = [], [], {}
    for model, first_year in INCUMBENTS.items():
        # 現職になる前の年は数えない（前の現職だった頃の連続も引き継がない・事前登録 §4）
        recorded = {yr: v for yr, v in (history.get(_short(model)) or {}).items() if yr >= first_year}
        for year in range(first_year, last_year + 1):
            in_year = [sd for sd in mature if sd.startswith(f"{year}-")]
            if year in recorded:
                continue
            if not year_closed(year, dates, horizon_end):
                # 途中の年は本数だけ（差の数字は出さない・事前登録 §4）
                waiting.append({"year": year, "model": model, "n_matured": len(in_year)})
                continue
            m = year_means(pair_diffs(used, y, model, BASELINE, in_year))
            v = verdict(m["n_snapshots"], m["rank_ic_diff"], m["top_k_excess_diff"])
            first_above = v == ABOVE and ABOVE not in recorded.values()
            recorded[year] = v
            readings.append({"year": year, "model": model, **m, "verdict": v,
                             "below_streak": below_streak({k: v_ for k, v_ in recorded.items() if k <= year}),
                             "first_above": first_above})
            if year not in reference:
                reference[year] = year_means(pair_diffs(used, y, M6, M2, in_year))
    for r in readings:
        r["act"] = r["verdict"] == BELOW and r["below_streak"] >= STREAK_TO_ACT
        r["ledger_line"] = ledger_line(r, today)
    return {"today": today, "global_last": global_last, "horizon_end": horizon_end,
            "readings": sorted(readings, key=lambda r: (r["year"], r["model"])), "waiting": waiting,
            "reference_m6_minus_m2": reference}


def _print(rep: dict) -> None:
    print(f"計測した日 {rep['today']} / 全社の最新の足 {rep['global_last']}", flush=True)
    for w in rep["waiting"]:
        print(f"  {w['year']} 年 {_short(w['model'])}: まだ判定しない（答えの出た写し {w['n_matured']} 本・"
              "12 月の写しの答えが出そろってから読む）", flush=True)
    if not rep["readings"]:
        print("新しく判定する年は無い", flush=True)
        return
    for r in rep["readings"]:
        print(f"  {r['year']} 年 {_short(r['model'])} − 単純な基準線: rank-IC {_f(r['rank_ic_diff'])} / "
              f"上位{TOP_K}社超過 {_f(r['top_k_excess_diff'])}（写し {r['n_snapshots']} 本）→ {r['verdict']}"
              f"・下回った年の連続 {r['below_streak']}", flush=True)
        if r["act"]:
            print(f"  **{_short(r['model'])} は {STREAK_TO_ACT} 年続けて下回った。現職から外して比較用へ戻すかを決める Issue を"
                  "起票する**（事前登録 §4・ADR-0083 の決定 6）", flush=True)
        if r["first_above"] and r["model"] == M2:
            print("  M-2 に初めて「上回った年」が付いた。docs/MODEL_REENTRY.md の経過措置の注記を外す（事前登録 §4）", flush=True)
    for year, m in sorted(rep["reference_m6_minus_m2"].items()):
        print(f"  参考 {year} 年 M-6 − M-2: rank-IC {_f(m['rank_ic_diff'])} / 上位{TOP_K}社超過 "
              f"{_f(m['top_k_excess_diff'])}（判定に使わない）", flush=True)
    print("\n点検の記録へ足す行:", flush=True)
    for r in rep["readings"]:
        print(r["ledger_line"], flush=True)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m scripts.incumbent_check",
                                 description="現職のモデルを単純な基準線と年 1 回比べる点検（#1430・読むだけ）")
    prereg.add_arguments(ap)
    ap.add_argument("--today", default=None, help="計測した日（YYYY-MM-DD・テスト用）。既定は JST の今日")
    ap.add_argument("--out", default=str(_OUT), help="結果の JSON")
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    from collector_utils import force_utf8_stdout
    force_utf8_stdout()
    stamp = prereg.stamp_from_args(args)          # 不一致は DB を読む前に終了コード 2
    if Path(args.prereg).as_posix() != PREREG or not str(stamp.get("prereg_issue", "")).endswith(f"/issues/{ISSUE}"):
        print(f"[incumbent_check] NG: 事前登録は {PREREG}（Issue #{ISSUE}）。受け取った値: {args.prereg}",
              file=sys.stderr)
        return prereg.EXIT_MISMATCH
    today = args.today or PS.jst_today().isoformat()
    date.fromisoformat(today)                     # 形の確認（YYYY-MM-DD 以外は ValueError）
    history = ledger_rows(prereg.read_document(args.prereg))

    from database import SessionLocal

    with SessionLocal() as db:
        rows, prices = load_inputs(db)
    try:
        rep = run(rows, prices, today, history)
    except InputMissing as e:
        print(f"[incumbent_check] NG: {e}", file=sys.stderr)
        return EXIT_INPUT
    _print(rep)

    payload = {**stamp, "computed_at": datetime.now(timezone.utc).isoformat(),
               "rule": {"incumbents": INCUMBENTS, "baseline": BASELINE, "weeks": MAIN_WEEKS, "top_k": TOP_K,
                        "min_snapshots": MIN_SNAPSHOTS, "streak_to_act": STREAK_TO_ACT},
               **rep}
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"\nwrote {out}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
