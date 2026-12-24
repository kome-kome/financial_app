"""M-1〜M-7（M-3 を除く）と単純な基準線を、同じ社・同じ期・同じ指標で 1 回だけ並べる計測（#1581・#1583）。

規則は `docs/prereg/model-scoreboard.md`（本文は main へのマージで凍結）。判定は道具が `prereg_decision` に機械的に出す。
読み手は手で判定し直さない。

## 何のためか

モデルを退役させたあとに、評価の物差し（上位 10 社超過・単純な基準線・EWC 検定）が増えた。古い物差しで外したモデルを
今の物差しで 1 回だけ並べ直し、「再挑戦してよい」モデルがあるかを見る（ADR-0092）。**状態（退役・比較用・現職）は
変えない**。線を越えても、復帰には ADR-0083 の 2 つの関門が要る。

## 手続き

- **パネル**: 本番のモデルと同じ読み込み（`load_panel` → `plugins.macro_snapshots.load_data`）。ほかの計測道具が使う
  `ensemble_base_bakeoff._load_panel` は日付に週の月曜を入れるので、月末の週が本番と 1 週ずれる月があり、本番と同じ日付で
  照合する M-7 が止まる
- **共通域**: M-4（3 基底）の共通 (ym, 社) 域と test 月。M-1・M-6 の予測と M-4 の統合予測もこの 1 回から取る
- **M-2・M-5・M-7**: 単体の手続きのまま回し、test 月だけを共通域へそろえる（`oof_rows_with_params`）。M-4 の中で回る M-2 は
  使わない——検証の取り方と単調制約が本番の M-2 と違い、同じ `execute` を通る M-5 と公平に比べられない
- **単純な基準線**: M-6 のレグが受け取った入力から作る（`simple_baseline_gate.baseline_scores` が定義の唯一の源）
- **採点**: 全モデルの予測がそろう行だけで `oof_backtest`（`measure_selection_optimism.compare`）。M-2 の本番の設定（M-2*）は
  参考で、別に採点する（特徴量の選び方で行が減っても、判定の母集団を動かさない）
- **予測が全社で同じ期**: 順位を付けられなかった期として 0 と数える（外すと失敗が消える・#1421）。M-6 は規模の中立化の
  前の予測で見る（中立化の丸めで同じ値に見えなくなる）
- **検査**（`check_inputs`）: 回せないモデル・欠けた期・共通域の行の 1% を超える減少・実現リターンの食い違いがあれば、
  判定せずに終了コード 3

DB へは書かない（どの実行も `tuning_dry_run` の内側）。日中キュー `measure:model-scoreboard`（WSL2・並走に敏感）で単独に
回す。結果は `scripts/.cache/model_scoreboard.json`。

終了コード: 0 = 完了 / 2 = 事前登録の不一致 / 3 = 入力がそろわない・共通の期が足りない（判定しない）。

実行:
    python -m scripts.model_scoreboard --prereg docs/prereg/model-scoreboard.md --prereg-sha <凍結値>
    python -m scripts.model_scoreboard --smoke --prereg ... --prereg-sha ...
        # 動作確認。**成績は画面にも JSON にも出さない**（測る前に成績を見ないため）
"""
from __future__ import annotations

import argparse
import io
import json
import math
import statistics
import sys
import time
from contextlib import contextmanager, nullcontext, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Sequence
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from model_stats import EWC_COMPONENTS_QUARTERLY, EWC_MIN_PERIODS, paired_ewc_significance  # noqa: E402
from scripts import prereg  # noqa: E402
from scripts.measure_selection_optimism import M6, PRODUCTION, TOP_K, compare, metrics_row  # noqa: E402
from scripts.simple_baseline_gate import BASELINE, baseline_scores, indicator_values  # noqa: E402

PREREG = "docs/prereg/model-scoreboard.md"
_OUT = ROOT / "scripts" / ".cache" / "model_scoreboard.json"
_SMOKE_OUT = ROOT / "scripts" / ".cache" / "model_scoreboard_smoke.json"
EXIT_INPUT = 3

M1, M2, M4, M5, M7 = "macro_risk_return", "macro_gbdt", "macro_ensemble", "macro_gbdt_rank", "macro_transformer"
M5_FIXED = "macro_gbdt_rank:months"
LABELS = {M1: "M-1", M2: "M-2（既定）", M4: "M-4", M5: "M-5（今の版）", M5_FIXED: "M-5（直した版）", M6: "M-6",
          M7: "M-7", BASELINE: "単純な基準線", PRODUCTION: "M-2*（本番の設定・参考）"}
# M-5 の直した版（#1582）。1 つだけ測り、設定は探さない
M5_FIXED_PARAMS = {"objective": "rank:ndcg", "early_stopping_split": "months"}
# 単体で回すモデル: 行の名前 → (プラグイン名, 既定から変える設定)
STANDALONE = {M2: (M2, {}), M5: (M5, {}), M5_FIXED: (M5, M5_FIXED_PARAMS), M7: (M7, {})}

JUDGED = (M1, M4, M5_FIXED, M7)              # 「再挑戦してよい」を判定する 4 本
BARS = (BASELINE, M6)                        # 越える相手（両方）
METRICS = ("rank_ic", "top_k_excess")        # 越える指標（両方・期平均）
MAX_ROW_LOSS = 0.01                          # 共通域の行の減少の上限（割合）
Y_TOL = 1e-6                                 # 実現リターンの一致の許容（M-7 は float32 を通る）
REFERENCE_ALPHA = 0.10                       # 参考の EWC（片側・ADR-0083 の関門 1 と同じ水準）
NOTE = ("線を越えても復帰ではない（ADR-0083 の関門が残る）。基準線の指標は、割安株が有利だったこの期間を知っている人が"
        "選んだ。M-2* の行は選択の楽観を含む参考。学習の種は 1 つなので、僅差の順位は決め手にしない（#1581）")


class InputMissing(RuntimeError):
    """判定に要る入力がそろわない（モデルの失敗・期の欠け・行の減少・答えの食い違い）。"""


# ── 検査（純関数）──────────────────────────────────────────────────────────────

def check_inputs(preds: dict[str, dict], realized: dict[str, dict], y: dict, order: dict) -> dict:
    """全モデルの予測が共通域を覆い、答えが同じことを確かめる。そろわなければ `InputMissing`（事前登録 §3）。

    preds = {モデル: {(ym, 社): 予測}}（`finite_only` を通したもの）、realized = {モデル: {(ym, 社): そのモデルが
    学習・採点に使った実現リターン}}。
    """
    keys = {(ym, ec) for ym, ecs in order.items() for ec in ecs}
    if not keys:
        raise InputMissing("共通域に行が無い")
    missing = {name: len(keys - set(p)) for name, p in preds.items()}
    kept = keys.intersection(*(set(p) for p in preds.values()))
    lost_periods = sorted(set(order) - {ym for ym, _ec in kept})
    if lost_periods:
        gone = {name: sorted(set(order) - {ym for ym, _ec in p}) for name, p in preds.items()}
        raise InputMissing(f"予測の無い期がある: {({k: v for k, v in gone.items() if v}) or lost_periods}")
    lost = len(keys) - len(kept)
    loss = lost / len(keys)
    if lost > MAX_ROW_LOSS * len(keys):          # 割合を引き算で作ると、ちょうど 1% が丸めで上限を超える
        raise InputMissing(f"共通域の行が {loss:.2%} 減った（上限 {MAX_ROW_LOSS:.0%}・モデルごとの欠け {missing}）")
    max_diff = {}
    for name, ys in realized.items():
        diffs = [abs(v - y[k]) for k, v in ys.items() if k in y]
        max_diff[name] = max(diffs) if diffs else None
        if not diffs or any(not d <= Y_TOL for d in diffs):       # NaN もここで止まる
            raise InputMissing(f"{name}: 実現リターンが共通域と食い違う（最大の差 {max_diff[name]}）")
    return {"n_periods": len(order), "n_rows_common": len(keys), "n_rows_scored": len(kept), "row_loss": loss,
            "missing_rows": missing, "max_realized_diff": max_diff}


def finite_only(preds: dict) -> dict:
    """有限の数でない予測を落とす＝予測が無いものとして `check_inputs` に数えさせる。

    NaN は順位付けの中で黙って端に寄り、もっともらしい rank-IC が返る。
    """
    return {k: v for k, v in preds.items() if math.isfinite(v)}


def flat_periods(preds: dict, order: dict) -> list[str]:
    """予測が共通域の全社で同じ値の期（`momentum_gate.flat_prediction_periods` と同じ定義）。"""
    from scripts.momentum_gate import flat_prediction_periods
    return flat_prediction_periods({ym: [(preds[(ym, ec)], 0.0) for ec in ecs if (ym, ec) in preds]
                                    for ym, ecs in order.items()})


# ── 採点と判定（純関数）─────────────────────────────────────────────────────────

def period_series(oof: dict, flat: Sequence[str], periods: Sequence[str]) -> dict[str, dict]:
    """判定に使う 2 指標の期別系列。予測が全社で同じ期は 0 と数える。値の無い期があれば `InputMissing`。"""
    raw = {"rank_ic": oof.get("rank_ic_by_period") or {},
           "top_k_excess": (oof.get("top_k_excess_return_by_period") or {}).get(str(TOP_K)) or {}}
    out: dict[str, dict] = {}
    for metric, by_period in raw.items():
        out[metric] = {ym: 0.0 if ym in set(flat) else by_period.get(ym) for ym in periods}
        gaps = [ym for ym, v in out[metric].items() if v is None]
        if gaps:
            raise InputMissing(f"{metric} の値が無い期がある: {gaps}")
    return out


def decide(series: dict[str, dict]) -> dict:
    """事前登録 §4 の判定。`series` = {モデル: {指標: {期: 値}}}（期は全モデルで同じ）。

    rank-IC と上位 10 社超過の**両方**の期平均で、単純な基準線と M-6 の**両方**を上回ったモデルが「再挑戦してよい」。
    同点は越えたことにしない。共通の期が `EWC_MIN_PERIODS` に満たなければ判定しない。EWC の片側 p は参考。
    """
    rule = {"judged": list(JUDGED), "bars": list(BARS), "metrics": list(METRICS), "top_k": TOP_K,
            "min_periods": EWC_MIN_PERIODS, "pass": "mean(model) > mean(bar) for every bar and metric"}
    n = len(series[BASELINE]["rank_ic"])
    if n < EWC_MIN_PERIODS:
        return {"judged": False, "may_rechallenge": None, "tests": {}, "rule": rule,
                "reasons": [f"共通の期が {n}（{EWC_MIN_PERIODS} に満たない）"]}
    means = {name: {m: statistics.fmean(s[m].values()) for m in METRICS} for name, s in series.items()}
    tests: dict[str, dict] = {}
    for name in JUDGED:
        diffs = {bar: {m: means[name][m] - means[bar][m] for m in METRICS} for bar in BARS}
        tests[name] = {"diff": diffs, "passed": all(d > 0 for by in diffs.values() for d in by.values())}
    return {"judged": True, "may_rechallenge": [n_ for n_ in JUDGED if tests[n_]["passed"]], "tests": tests,
            "means": means, "reasons": [], "rule": rule}


def reference_tests(series: dict[str, dict]) -> dict:
    """参考: 判定する 4 本と越える相手の期別の差の EWC（片側・ADR-0084）。判定には使わない。"""
    return {name: {bar: {m: paired_ewc_significance(series[name][m], series[bar][m], alpha=REFERENCE_ALPHA,
                                                    n_components=EWC_COMPONENTS_QUARTERLY)
                         for m in METRICS} for bar in BARS} for name in JUDGED}


def judge(preds: dict[str, dict], production: dict, y: dict, order: dict, flat: dict[str, list]) -> dict:
    """全モデルを同じ行で採点し、判定と参考の値をまとめる（予測はどれも `{(ym, 社): 値}`・検査を通った後に呼ぶ）。"""
    periods = sorted(order)
    scores, n_rows = compare(preds, y, order, periods)
    series = {name: period_series(o, flat.get(name, []), periods) for name, o in scores.items()}
    ref, n_ref = compare({PRODUCTION: production, M6: preds[M6], BASELINE: preds[BASELINE]}, y, order, periods)
    return {"scores": {n: metrics_row(o) for n, o in scores.items()},
            "scores_reference": {n: metrics_row(o) for n, o in ref.items()},
            "series": series, "n_rows": n_rows, "n_rows_reference": n_ref,
            "reference_ewc": reference_tests(series), "prereg_decision": decide(series)}


# ── 実行 ────────────────────────────────────────────────────────────────────────

def load_panel(db, smoke_companies: Optional[int] = None) -> tuple:
    """全モデルが共有するパネル `(株価, 財務, 会社, マクロ)` を、本番のモデルと同じ読み込みで作る。

    中間のキャッシュ（`scripts/.cache`）は通さない——世代の印が無く、古い断面を黙って返す。マクロは、パネルを作る
    どのモデルが読む系列も入るように、既定の和集合を読む（足りない系列は欠測として黙って進む）。
    """
    from plugins import get_plugin
    from plugins.macro_snapshots import load_data, preload_macro
    from plugins.utils import coerce_params

    prices, fin, companies = load_data(db, with_volume=False)
    if not prices:
        raise InputMissing("週次株価が無い")
    if smoke_companies is not None:
        prices = dict(list(prices.items())[:smoke_companies])
    names: dict[str, None] = {}
    for model in (M1, M2, M6):
        p = coerce_params(get_plugin(model).params_schema(), {})
        names.update(dict.fromkeys(p["macro_features"] if p["use_macro"] else []))
    macro = preload_macro(db, prices, list(names)) if names else {}
    db.commit()                    # 長い計算の間、読み取りのトランザクションを開いたままにしない
    print(f"[scoreboard] パネル: 株価 {len(prices)} 社・財務 {len(fin)} 社・マクロ {len(names)} 系列", flush=True)
    return prices, fin, companies, macro


@contextmanager
def capture_flat_m6(store: dict):
    """M-4 の M-6 のレグで、規模の中立化の**前**の予測を見て、見た期を `store["seen"]`、全社で同じ期を
    `store["flat"]` に集める（#1421）。中立化が呼ばれなければ `seen` が空のまま＝`m6_flat_periods` が止める。
    """
    from plugins import macro_ensemble
    from scripts.momentum_gate import flat_prediction_periods
    orig = macro_ensemble.neutralize_size_by_ym

    store.update(seen=set(), flat=set())

    def spy(resid, *args, **kwargs):
        store["seen"].update(resid)
        store["flat"].update(flat_prediction_periods(resid))
        return orig(resid, *args, **kwargs)

    with patch.object(macro_ensemble, "neutralize_size_by_ym", spy):
        yield store


def m6_flat_periods(store: dict, order: dict) -> list[str]:
    """`capture_flat_m6` の結果を共通域の期に絞る。見ていない期があれば `InputMissing`（空の一覧を「無かった」と読まない）。"""
    unseen = sorted(set(order) - store["seen"])
    if unseen:
        raise InputMissing(f"M-6 の中立化の前の予測を見ていない期がある: {unseen}")
    return sorted(store["flat"] & set(order))


def stacked_predictions(res: dict) -> dict:
    """M-4 の統合予測 `{(ym, 社): 予測}` を、M-4 の既定の重みの決め方で共通域から作り直す。

    `_run_config` は統合予測を返さないので同じ関数をもう一度呼ぶ。その回の M-4 自身の rank-IC と合わなければ止める。
    """
    from plugins import macro_ensemble
    from plugins.macro_snapshots import oof_backtest
    from plugins.utils import coerce_params
    p = coerce_params(macro_ensemble.plugin.params_schema(), {})
    stacked, _w = macro_ensemble._stack_walk_forward(res["common"], p["weight_method"], p["grid_step"],
                                                     p["min_meta_months"], n_base=len(res["bases"]))
    again, own = oof_backtest(stacked)["rank_ic"]["mean"], res["oof"]["rank_ic"]["mean"]
    if again != own:
        raise InputMissing(f"M-4 の統合予測を作り直せない（rank-IC {again} と {own}）")
    return {(ym, ec): float(yh) for ym, rows in res["common"].items()
            for (ec, *_rest), (yh, _y) in zip(rows, stacked[ym])}


def run(panel, db, *, quiet: bool = False) -> dict:
    """計測の本体。入力がそろわないときは `InputMissing`。`quiet` は途中の成績の表示を止める（`--smoke`）。"""
    import plugins.macro_gbdt_rank as rank_mod
    import scripts.oof_portfolio_replay as op
    from plugins.macro_snapshots import shared_snapshot_cache
    from plugins.utils import coerce_params
    from scripts.sell_mu_source_bakeoff import BASES, common_to_dicts

    timings: dict[str, float] = {}

    def lap(key: str, t0: float) -> None:
        timings[key] = round((time.time() - t0) / 60, 1)
        print(f"[scoreboard] {LABELS.get(key, key)}: {timings[key]} 分", flush=True)

    captured: dict = {}
    flat_m6: dict = {}
    t0 = time.time()
    weight_method = coerce_params(op.macro_ensemble.plugin.params_schema(), {})["weight_method"]
    with op.capture_m6_args(captured), capture_flat_m6(flat_m6), \
            (redirect_stdout(io.StringIO()) if quiet else nullcontext()):
        res = op._run_config("M-4（既定）", BASES, panel, db, weight_method=weight_method, keep_common=True)
    lap("M-1・M-4・M-6", t0)
    order = {ym: [ec for ec, _yh, _y in rows] for ym, rows in sorted(res["common"].items())}
    if not order:
        raise InputMissing("M-4 の共通域に test 月が無い")
    base_preds, y = common_to_dicts(res["common"], res["bases"])
    b, _m6p, _yms = captured["args"]
    values = indicator_values({ym: b["s"][ym] for ym in order}, b["ids"], b["feats"])
    preds = {M1: base_preds[M1], M4: stacked_predictions(res), M6: base_preds[M6],
             BASELINE: baseline_scores(values, order)}

    realized: dict[str, dict] = {}
    trees: dict[str, list] = {}
    months = sorted(order)
    with shared_snapshot_cache():
        for key, (model, params) in STANDALONE.items():
            t0 = time.time()
            with patch.object(rank_mod, "_make_xgb_rank_fit_predict",
                              wraps=rank_mod._make_xgb_rank_fit_predict) as spy:
                rows, _oof, info = op.oof_rows_with_params(panel, db, months, params, model)
            if rows is None:
                raise InputMissing(f"{LABELS[key]} が回せない（{info}）")
            if spy.call_args is not None:
                trees[key] = list(spy.call_args.args[1])       # fold ごとの木の本数（止まり方の参考）
            preds[key] = {k: yh for k, (yh, _y) in rows.items()}
            realized[key] = {k: yv for k, (_yh, yv) in rows.items()}
            lap(key, t0)
        t0 = time.time()
        production, prod_info = op.production_predictions(panel, db, months)
        if production is None:
            raise InputMissing(f"M-2 の本番の設定が回せない（{prod_info}）")
        lap(PRODUCTION, t0)

    preds = {name: finite_only(p) for name, p in preds.items()}
    checks = check_inputs(preds, realized, y, order)
    flat = {name: flat_periods(p, order) for name, p in preds.items()} | {M6: m6_flat_periods(flat_m6, order)}
    macro = {m: list(coerce_params(op.get_plugin(m).params_schema(), {})["macro_features"]) for m in (M2, M6)}
    return {"checks": {**checks, "test_months": months, "flat_periods": flat},
            "trees": trees, "production": prod_info, "macro_features": macro, "timings_min": timings,
            **judge(preds, finite_only(production), y, order, flat)}


def smoke_payload(rep: dict) -> dict:
    """`--smoke` の出力。**検査の値と所要だけ**を残す（成績・判定・期別の値は入れない）。"""
    return {"checks": rep["checks"], "timings_min": rep["timings_min"],
            "n_macro_features": {m: len(v) for m, v in rep["macro_features"].items()},
            "models": sorted([*rep["scores"], PRODUCTION])}


def _f(v, d: int = 4) -> str:
    return f"{v:+.{d}f}" if isinstance(v, (int, float)) else "n/a"


def _print(rep: dict) -> None:
    d = rep["prereg_decision"]
    c = rep["checks"]
    print(f"\n=== モデルの成績表（#1581）===\n注意: {NOTE}\n期 {c['n_periods']}・行 {c['n_rows_scored']}"
          f"（共通域の {1 - c['row_loss']:.2%}）", flush=True)
    for name, r in rep["scores"].items():
        print(f"  {LABELS[name]:<14} rank-IC {_f(r['rank_ic'])}  上位10社超過 {_f(r['top_k_excess_return'])}  "
              f"売り側 {_f(r['short_side_spread'])}  全社同じ期 {len(c['flat_periods'][name])}", flush=True)
    r = rep["scores_reference"][PRODUCTION]
    print(f"  {LABELS[PRODUCTION]} rank-IC {_f(r['rank_ic'])}  上位10社超過 {_f(r['top_k_excess_return'])}", flush=True)
    for name, t in d["tests"].items():
        parts = [f"{LABELS[bar]}との差 rank-IC {_f(v['rank_ic'])}・上位10社 {_f(v['top_k_excess'])}"
                 for bar, v in t["diff"].items()]
        print(f"  {LABELS[name]}: {' / '.join(parts)} -> {'再挑戦してよい' if t['passed'] else '据え置き'}", flush=True)
    print("判定（事前登録 §4）: " + ("判定しない — " + " / ".join(d["reasons"]) if not d["judged"] else
          "・".join(LABELS[n] for n in d["may_rechallenge"]) or "再挑戦してよいモデルは無い"), flush=True)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m scripts.model_scoreboard",
                                 description="M-1〜M-7 と単純な基準線を、同じ社・同じ期・同じ指標で並べる（#1581）")
    prereg.add_arguments(ap)
    ap.add_argument("--smoke", action="store_true", help="企業を絞った動作確認（成績は出さない・判定しない）")
    ap.add_argument("--smoke-companies", type=int, default=120)
    ap.add_argument("--out", default=None, help="結果の JSON（既定は --smoke で別のファイル）")
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    from collector_utils import force_utf8_stdout
    force_utf8_stdout()
    stamp = prereg.stamp_from_args(args)          # 不一致は重い計算の前に終了コード 2
    if Path(args.prereg).as_posix() != PREREG:
        print(f"[scoreboard] NG: 事前登録は {PREREG}（受け取った値: {args.prereg}）", file=sys.stderr)
        return prereg.EXIT_MISMATCH

    from database import SessionLocal

    db = SessionLocal()
    try:
        panel = load_panel(db, args.smoke_companies if args.smoke else None)
        rep = run(panel, db, quiet=args.smoke)
    except InputMissing as e:
        print(f"[scoreboard] NG: {e}（判定しない）", file=sys.stderr)
        return EXIT_INPUT
    finally:
        db.close()

    if args.smoke:
        print("[scoreboard] --smoke: 検査だけを出す（成績は出さない）", flush=True)
        body = smoke_payload(rep)
    else:
        _print(rep)
        body = rep
    payload = {**stamp, "computed_at": datetime.now(timezone.utc).isoformat(), "smoke": args.smoke,
               "caveats": [NOTE], "m5_fixed_params": M5_FIXED_PARAMS, **body}
    out = Path(args.out) if args.out else (_SMOKE_OUT if args.smoke else _OUT)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"\nwrote {out}", flush=True)
    if args.smoke:
        return 0
    return 0 if rep["prereg_decision"]["judged"] else EXIT_INPUT


if __name__ == "__main__":
    sys.exit(main())
