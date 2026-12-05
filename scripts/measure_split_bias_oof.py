"""第2経路（#656）を入れる前と後で OOF rank-IC を測り比べる（ADR-0055 決定7 の測定）。

## なぜ1プロセスで前後を回すのか

補正は `financial_metrics` VIEW が `split_adjustment_factors` を LEFT JOIN して当てている
（ADR-0055 決定1/2）。つまり「補正前の断面」はもう DB に残っていない——見るには係数表を
作り直すしかない。そこで**同じプロセスの中で係数表を往復させて2回測る**。

    1. bps_path=False で係数表を作り直す -> モデル比較（OOF）
    2. bps_path=True  で係数表を作り直す -> 同じ比較をもう一度
    3. 2つの rank-IC と差を出し、**係数表は True の状態で終える**

途中で死ぬと係数表が第1経路だけの状態で残るが、毎晩の収集（JST 17:20）が作り直すので
自己修復する。**係数表は全置換で冪等**なので、途中まで走っても壊れた中間状態は作らない。

## 測る手続きは持たない

`rebuild_split_adjustment_factors()` と `model_comparison.run_comparison()` を順に呼ぶだけ。
rank-IC も fold も有意性も各モデルの `oof_backtest` と `model_stats` が既に持っており、
ここで書き直すと**測ったものが本番と別物になる**（ADR-0041）。

## 差の符号は採否の条件にしない

ADR-0055 決定7 のとおり、この歪みは未来情報のリークでありうる（分割するのは株価が上がった
社なので、歪んだ PER は「この先上がる」という未来を過去の断面へ持ち込む）。**補正すると
rank-IC が下がるのが正しい**ので、下がったことを理由に第2経路を外してはいけない。

## 軸 `post-period`（#1361）: 最新の通期より後の分割（#1357）の前後

#1357（2026-12-03 の夜間から有効）は、最新の通期より後に分割した社の F を入れた。補正した社の**過去の
通期行も**変わったので、それより前の表で測った成績（ADR-0069・ADR-0070 の判断の材料）にリークが混ざって
いたおそれがある。この軸は、同じ入力で `post_period=False` の台帳から係数表を作り直して「前」を測る。

- **「後」は今の表のまま測る**（作り直さない）。作り直すと夜間の作り方と食い違いうるので、本番の表
  そのものを「後」にする
- **終わったら開始時の表へ戻し、1 行も違わないことを確かめる**（`finally`）。違えば exit 3。プロセスごと
  死んだときは、毎晩の収集（JST 17:20）が作り直して自己修復する（bps-path の軸と同じ）
- **対照が動いていなければ止める**（exit 2）: 開始時の表に `post_period` の行が無い／「前」の表に残った／
  どのモデルの期別の値も前後で全く同じ（入れ替えが学習パネルに届いていない）
- 本番の設定の M-2 の行（`include_production=True`・#1115）も並べ、前と後のそれぞれで「M-6 − M-2」の
  対比較の判定（正に有意／差なし／負に有意・両側 α 0.05・`model_stats.paired_ic_significance`）を
  rank-IC と上位10社超過で出す。**判定が前後で入れ替わるか**を読む（#1361 に測る前に固定した規則）。
  各モデルの成績が下がったこと自体は、上と同じく採否の理由にしない

実行:
    python -m scripts.measure_split_bias_oof
    python -m scripts.measure_split_bias_oof --models macro_gbdt --json out.json
    python -m scripts.measure_split_bias_oof --summarize scripts/.cache/measure_split_bias_oof.json
    python -m scripts.measure_split_bias_oof --axis post-period

接続先は `FINAPP_DB_TARGET`（既定 local＝ローカル正本・#503/ADR-0038）に従う。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from corporate_actions import rebuild_split_adjustment_factors  # noqa: E402
from database import SessionLocal  # noqa: E402
from model_comparison import run_comparison  # noqa: E402

DEFAULT_MODELS = "macro_gbdt,macro_enet"
DEFAULT_JSON = Path(__file__).resolve().parent / ".cache" / "measure_split_bias_oof.json"
POST_PERIOD_JSON = Path(__file__).resolve().parent / ".cache" / "measure_split_post_period_oof.json"

AXIS_BPS = "bps-path"
AXIS_POST = "post-period"

# 軸 post-period の判定（#1361）。行のキーは `_row_key`（本番の設定の行は名前の後ろに `*`）。
PRODUCTION_SUFFIX = "*"
PAIRS: tuple[tuple[str, str], ...] = (("macro_enet", "macro_gbdt"), ("macro_enet", "macro_gbdt*"))
METRICS: tuple[str, ...] = ("rank_ic", "top10_excess")
TOP_K = "10"
ALPHA = 0.05

EXIT_CONTROL = 2   # 対照が動いていない（比べるものが入れ替わっていない）
EXIT_RESTORE = 3   # 係数表を開始時の状態へ戻せなかった


class ControlFailed(RuntimeError):
    """比べる前提が成り立たない（入れ替えが届いていない）。"""


class RestoreFailed(RuntimeError):
    """係数表を開始時の状態へ戻せなかった。"""


def _num(v, digits: int = 4) -> str:
    """None 安全な数値整形（欠測は '-'）。cp932 で落ちる記号は使わない。"""
    if v is None:
        return "-"
    if isinstance(v, (int, float)):
        return f"{v:.{digits}f}"
    return str(v)


def _row_key(m: dict) -> str:
    """行のキー。本番の設定の行（`variant="production"`・#1115）は名前が既定の行と同じなので `*` を付けて分ける
    （付けないと辞書で既定の行を黙って上書きする）。"""
    name = m.get("name") or m.get("short") or "?"
    return name + PRODUCTION_SUFFIX if m.get("variant") == "production" else name


def _rank_ics(res: dict) -> dict[str, float | None]:
    """行のキー -> OOF rank-IC の平均。実行不可のモデルは None で残す（黙って消さない）。"""
    out: dict[str, float | None] = {}
    for m in res.get("models") or []:
        key = _row_key(m)
        if not m.get("available"):
            out[key] = None
            continue
        out[key] = ((m.get("oof_backtest") or {}).get("rank_ic") or {}).get("mean")
    return out


def _rank_ics_by_period(res: dict) -> dict[str, dict[str, float]]:
    """行のキー -> {期: rank-IC}。実行不可のモデルは空の dict で残す。"""
    return _series_by_period(res, "rank_ic")


def _series_by_period(res: dict, metric: str) -> dict[str, dict[str, float]]:
    """行のキー -> {期: 値}。`metric` は rank_ic か top10_excess（上位10社超過・`top_k_excess_return_by_period`）。

    実行不可のモデルは空の dict で残す。
    """
    out: dict[str, dict[str, float]] = {}
    for m in res.get("models") or []:
        oof = (m.get("oof_backtest") or {}) if m.get("available") else {}
        if metric == "rank_ic":
            by = oof.get("rank_ic_by_period") or {}
        elif metric == "top10_excess":
            by = (oof.get("top_k_excess_return_by_period") or {}).get(TOP_K) or {}
        else:
            raise ValueError(f"未知の metric: {metric}")
        out[_row_key(m)] = {str(k): float(v) for k, v in by.items() if v is not None}
    return out


def _means(series: dict[str, dict[str, float]]) -> dict[str, float | None]:
    return {k: (sum(v.values()) / len(v) if v else None) for k, v in series.items()}


def verdict(stats: dict | None) -> str:
    """対比較の判定を 3 つ（+ 検定できない）へ畳む。`stats` は `paired_ic_significance` の返り値。"""
    if stats is None:
        return "untestable"
    if not stats.get("significant"):
        return "0"
    return "+" if stats["mean"] > 0 else "-"


def pair_verdicts(res: dict) -> dict[str, dict]:
    """1 回の比較の中で、`PAIRS`（a − b）を `METRICS` ごとに対比較して判定する。"""
    from model_stats import paired_ic_significance

    out: dict[str, dict] = {}
    for metric in METRICS:
        series = _series_by_period(res, metric)
        for a, b in PAIRS:
            stats = paired_ic_significance(series.get(a, {}), series.get(b, {}), alpha=ALPHA)
            out[f"{metric}:{a}-{b}"] = {
                "verdict": verdict(stats),
                "mean": None if stats is None else stats["mean"],
                "p_value": None if stats is None else stats.get("p_value"),
                "n_common": None if stats is None else stats.get("n_common"),
            }
    return out


def flips(before: dict[str, dict], after: dict[str, dict]) -> list[str]:
    """判定が前後で入れ替わった組（検定できない側があれば入れ替わりに数えない）。"""
    out = []
    for key in sorted(set(before) & set(after)):
        vb, va = before[key]["verdict"], after[key]["verdict"]
        if "untestable" in (vb, va):
            continue
        if vb != va:
            out.append(key)
    return out


def identical_series(before: dict, after: dict) -> bool:
    """どの行・どの metric の期別の値も前後で全く同じ＝入れ替えが学習パネルに届いていない疑い。

    値の無い行しか無いときも True（比べるものが無い）。
    """
    for metric in METRICS:
        sb, sa = _series_by_period(before, metric), _series_by_period(after, metric)
        for key in set(sb) | set(sa):
            if (sb.get(key) or sa.get(key)) and sb.get(key) != sa.get(key):
                return False
    return True


def n_post_period(rows: list[dict]) -> int:
    """係数表の行のうち、最新の通期より後の分割（`kinds` に `post_period`）が効いている行の数。"""
    return sum(1 for r in rows if "post_period" in str(r.get("kinds") or "").split(","))


def sign_test_p(n_down: int, n_up: int) -> float | None:
    """両側の符号検定（正確な二項・同値は除いた数で数える）。`n_down + n_up == 0` は None。

    scipy に頼らないのは、ここが既存の依存だけで読み直せる再集計口だから。
    """
    n = n_down + n_up
    if n == 0:
        return None
    k = min(n_down, n_up)
    return min(1.0, 2 * sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n)


def paired_by_period(before: dict[str, float], after: dict[str, float]) -> dict:
    """前後で**同じ期**どうしの差（after − before）を並べる。

    平均の差だけでは、数期の大きな揺れで出た差と全期で一様に下がった差を区別できない
    （2026-09-17 の実走は −0.02 前後で、どちらかを期別に数えないと決められなかった）。
    """
    periods = sorted(set(before) & set(after))
    diffs = {p: after[p] - before[p] for p in periods}
    n_down = sum(1 for d in diffs.values() if d < 0)
    n_up = sum(1 for d in diffs.values() if d > 0)
    return {
        "n": len(periods),
        "n_down": n_down,
        "n_up": n_up,
        "mean_diff": (sum(diffs.values()) / len(periods)) if periods else None,
        "sign_p": sign_test_p(n_down, n_up),
        "diff_by_period": diffs,
    }


def report(payload: dict) -> dict[str, dict]:
    """保存済みの結果（`main` が書く JSON と同じ形）を表にして出す。戻り値は期別の対応差。"""
    before, after = payload.get("before") or {}, payload.get("after") or {}
    ic_before, ic_after = _rank_ics(before), _rank_ics(after)
    print("")
    print("=== OOF rank-IC: 第2経路の前後 ===")
    print("model                    before      after       diff")
    for name in sorted(set(ic_before) | set(ic_after)):
        a, b = ic_before.get(name), ic_after.get(name)
        diff = (b - a) if (a is not None and b is not None) else None
        print(f"{name:<22} {_num(a):>10} {_num(b):>10} {_num(diff):>10}")

    by_before, by_after = _rank_ics_by_period(before), _rank_ics_by_period(after)
    paired = {name: paired_by_period(by_before.get(name, {}), by_after.get(name, {}))
              for name in sorted(set(by_before) | set(by_after))}
    print("")
    print("=== 期別の対応差（after - before・同じ期どうし） ===")
    print("model                  periods   down     up  mean_diff   sign_p")
    for name, r in paired.items():
        print(f"{name:<22} {r['n']:>7} {r['n_down']:>6} {r['n_up']:>6} "
              f"{_num(r['mean_diff']):>10} {_num(r['sign_p']):>8}")
    print("")
    print("注: ADR-0055 決定7 のとおり**差の符号は採否の条件にしない**。歪みは未来情報の")
    print("    リークでありうるので、補正で rank-IC が下がるのが正しい読みである。")
    print("    系統的に下がったこと自体はリークの証拠ではない（直接証拠は measure_split_leak）。")
    return paired


def _phase(label: str, *, bps_path: bool, models: list[str]) -> dict:
    """係数表を作り直してからモデル比較を回す。戻り値は生レスポンス。"""
    db = SessionLocal()
    try:
        t0 = time.time()
        n = rebuild_split_adjustment_factors(db, bps_path=bps_path)
        print(f"[{label}] 係数表を全置換: {n} 行 (bps_path={bps_path} / {time.time() - t0:.1f}秒)",
              flush=True)
        t1 = time.time()
        res = asyncio.run(run_comparison(db, render_light_mode=False, only_models=models))
        print(f"[{label}] モデル比較 完了 ({time.time() - t1:.1f}秒)", flush=True)
        return res
    finally:
        db.close()


# ── 軸 post-period（#1361）──────────────────────────────────────────────────────

def _factor_rows(db) -> list[dict]:
    """係数表の全行（`computed_at` は除く・並びを固定）。開始時の控えと、戻した後の照合に使う。"""
    from database import SplitAdjustmentFactor as S

    q = db.query(S).order_by(S.edinet_code, S.year)
    return [{"edinet_code": r.edinet_code, "year": r.year, "factor": r.factor,
             "shares_lag": r.shares_lag, "dps_lag": r.dps_lag, "n_events": r.n_events,
             "kinds": r.kinds} for r in q]


def _compare(label: str, models: list[str]) -> dict:
    """今の係数表のままモデル比較を回す（本番の設定の M-2 の行も足す）。セッションは毎回作り直す
    （前の比較で読んだ ORM の実体を持ち越さない）。"""
    db = SessionLocal()
    try:
        t1 = time.time()
        res = asyncio.run(run_comparison(db, render_light_mode=False, only_models=models,
                                         include_production=True))
        print(f"[{label}] モデル比較 完了 ({time.time() - t1:.1f}秒)", flush=True)
        return res
    finally:
        db.close()


def _rebuild_without_post_period() -> int:
    """`post_period=False` の台帳で係数表を作り直す。入力は夜間と同じ `load_ledger_inputs`。戻り値は残った
    post_period の行の数（0 でなければ入れ替えが効いていない）。"""
    from corporate_actions import compute_ledger, load_ledger_inputs

    db = SessionLocal()
    try:
        t0 = time.time()
        inputs = load_ledger_inputs(db)
        if inputs is None:
            raise ControlFailed("台帳の入力（annual 行）が無い")
        ledger = compute_ledger(**inputs, post_period=False)
        n = rebuild_split_adjustment_factors(db, ledger=ledger)
        left = n_post_period(_factor_rows(db))
        print(f"[before] 係数表を全置換: {n} 行（post_period=False・残った post_period の行 {left} / "
              f"{time.time() - t0:.1f}秒)", flush=True)
        return left
    finally:
        db.close()


def _restore(start: list[dict]) -> None:
    """係数表を開始時の行へ戻し、1 行も違わないことを確かめる。違えば RestoreFailed。"""
    from database import replace_split_adjustment_factors

    db = SessionLocal()
    try:
        replace_split_adjustment_factors(db, start)
        db.commit()
        now = _factor_rows(db)
    finally:
        db.close()
    if now != start:
        raise RestoreFailed(f"係数表が開始時と違う（開始 {len(start)} 行 / 今 {len(now)} 行）。"
                            "次の夜間（JST 17:20）が作り直すまで補正が本番と違う")
    print(f"[restore] 係数表を開始時の {len(start)} 行へ戻した（1 行ずつ一致）", flush=True)


def run_post_period(models: list[str]) -> dict:
    """「後」＝今の表 → 「前」＝post_period=False の表 → 開始時の表へ戻す。戻り値は JSON に書く payload。"""
    db = SessionLocal()
    try:
        start = _factor_rows(db)
    finally:
        db.close()
    n_start = n_post_period(start)
    print(f"[start] 係数表 {len(start)} 行・post_period の行 {n_start}", flush=True)
    if n_start == 0:
        raise ControlFailed("開始時の係数表に post_period の行が無い（#1357 の補正が今の表に入っていない）")

    after = _compare("after", models)
    try:
        left = _rebuild_without_post_period()
        if left != 0:
            raise ControlFailed(f"post_period=False で作り直したのに post_period の行が {left} 行残った")
        before = _compare("before", models)
    finally:
        _restore(start)

    if identical_series(before, after):
        raise ControlFailed("どのモデルの期別の値も前後で同じ（入れ替えが学習パネルに届いていない疑い）")
    vb, va = pair_verdicts(before), pair_verdicts(after)
    return {
        "axis": AXIS_POST, "models": models, "n_factor_rows": len(start), "n_post_period_rows": n_start,
        "rank_ic_before": _rank_ics(before), "rank_ic_after": _rank_ics(after),
        "verdicts_before": vb, "verdicts_after": va, "flips": flips(vb, va),
        "before": before, "after": after,
    }


def report_post_period(payload: dict) -> dict[str, dict]:
    """軸 post-period の結果を表にして出す。戻り値は metric ごとの期別の対応差。"""
    before, after = payload.get("before") or {}, payload.get("after") or {}
    paired: dict[str, dict] = {}
    for metric in METRICS:
        sb, sa = _series_by_period(before, metric), _series_by_period(after, metric)
        mb, ma = _means(sb), _means(sa)
        print("")
        print(f"=== {metric}: 最新の通期より後の分割（#1357）の前後（前＝post_period=False・後＝今の表） ===")
        print("row                      before      after       diff  periods   down     up   sign_p")
        for key in sorted(set(sb) | set(sa)):
            a, b = mb.get(key), ma.get(key)
            diff = (b - a) if (a is not None and b is not None) else None
            r = paired_by_period(sb.get(key, {}), sa.get(key, {}))
            paired[f"{metric}:{key}"] = r
            print(f"{key:<22} {_num(a):>10} {_num(b):>10} {_num(diff):>10} {r['n']:>8} "
                  f"{r['n_down']:>6} {r['n_up']:>6} {_num(r['sign_p']):>8}")
    vb, va = payload.get("verdicts_before") or {}, payload.get("verdicts_after") or {}
    print("")
    print(f"=== M-6 − M-2 の対比較の判定（両側 α {ALPHA}・+ 正に有意 / 0 差なし / - 負に有意） ===")
    print("pair                                      before  after   mean(before)  mean(after)")
    for key in sorted(set(vb) | set(va)):
        b, a = vb.get(key) or {}, va.get(key) or {}
        print(f"{key:<40} {b.get('verdict', '-'):>7} {a.get('verdict', '-'):>6} "
              f"{_num(b.get('mean')):>13} {_num(a.get('mean')):>12}")
    fl = payload.get("flips") or []
    print("")
    print(f"判定が入れ替わった組: {fl if fl else 'なし'}"
          f" -> {'過去の結論が動く（#1361 の規則）' if fl else '過去の結論は変わらない（#1361 の規則）'}")
    print("注: 各モデルの成績の上下は採否の理由にしない（ADR-0055 決定7。補正で下がるのが正しい読みでありうる）。")
    return paired


def main(argv: list[str] | None = None) -> int:
    from collector_utils import force_utf8_stdout
    force_utf8_stdout()

    ap = argparse.ArgumentParser(
        prog="python -m scripts.measure_split_bias_oof",
        description="第2経路（#656）の前後で OOF rank-IC を測る（ADR-0055 決定7）")
    ap.add_argument("--models", default=DEFAULT_MODELS,
                    help=f"カンマ区切りのプラグイン名（既定 {DEFAULT_MODELS}）")
    ap.add_argument("--axis", choices=(AXIS_BPS, AXIS_POST), default=AXIS_BPS,
                    help="比べる前後: bps-path＝第2経路（#656）/ post-period＝最新の通期より後の分割（#1357・#1361）")
    ap.add_argument("--json", dest="json_out", nargs="?", const="",
                    help=f"結果の JSON（既定 bps-path は {DEFAULT_JSON.name}・post-period は {POST_PERIOD_JSON.name}）")
    ap.add_argument("--summarize", metavar="JSON",
                    help="測り直さず、保存済みの JSON を集計し直して出す（係数表にも触れない）")
    args = ap.parse_args(argv)

    if args.summarize:
        saved = json.loads(Path(args.summarize).read_text(encoding="utf-8"))
        (report_post_period if saved.get("axis") == AXIS_POST else report)(saved)
        return 0

    models = [s.strip() for s in args.models.split(",") if s.strip()]
    print(f"対象モデル: {models}")
    if args.axis == AXIS_POST:
        return _main_post_period(models, args.json_out or str(POST_PERIOD_JSON))
    if not args.json_out:
        args.json_out = str(DEFAULT_JSON)

    before = _phase("before", bps_path=False, models=models)
    # **after を必ず最後に回す。** 順序を入れ替えると係数表が第1経路だけの状態で終わり、
    # 次の夜間収集まで補正が外れたままになる。
    after = _phase("after", bps_path=True, models=models)

    payload = {
        "models": models,
        "rank_ic_before": _rank_ics(before), "rank_ic_after": _rank_ics(after),
        "before": before, "after": after,
    }
    paired = report(payload)

    if args.json_out:
        p = Path(args.json_out)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload["paired_by_period"] = paired
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str),
                     encoding="utf-8")
        print(f"JSON: {p}")
    return 0


def _main_post_period(models: list[str], json_out: str) -> int:
    try:
        payload = run_post_period(models)
    except ControlFailed as e:
        print(f"[post-period] NG: {e}", file=sys.stderr)
        return EXIT_CONTROL
    except RestoreFailed as e:
        print(f"[post-period] NG: {e}", file=sys.stderr)
        return EXIT_RESTORE
    payload["paired_by_period"] = report_post_period(payload)
    p = Path(json_out)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"JSON: {p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
