"""M-6・M-2 が「割安の指標の順位を足すだけ」の並べ方を上回るかを測る CLI（#1417・ADR-0083 の単純な基準線）。

規則は `docs/prereg/simple-baseline.md`（本文は main へのマージで凍結）。判定は道具が `prereg_decision` に機械的に出す。
読み手は手で判定し直さない。

## 何を測るか

これまでの比較はモデルどうしで、**学習をまったくしない並べ方**と比べたことが無い。M-6 の入力にある割安の 3 指標
（配当利回り・PBR の低さ・益利回り）の順位を平均しただけの点（単純な基準線）を作り、買いに使っている 2 本
（M-6・時間順に選んだ M-2）がそれを上回るかを、同じ社・同じ期で比べる。

**単純な基準線の定義の唯一の源は本ファイルの `baseline_scores`**（再登場の関門・現職の降格も同じ定義を使う）。

## 手続き

- **入力**: M-4 を回して共通域と M-6 の予測を取り、M-6 のレグが受け取った入力（`capture_m6_args`）から 3 指標の値を
  読む＝モデルと同じ決算期の行・同じ空欄の埋め方・同じ社になる。株価や財務を別の経路で引き直さない
- **時間順に選んだ M-2**: 12/7 の計測（`scripts/.cache/selection_optimism.json`）が各期に選んだ設定だけを回し直す
  （`measure_buy_lead_m2` の `assign_choices`・`splice_by_month` と同じ）
- **照合**（`reproduction_check`）: M-6 と時間順に選んだ M-2 の rank-IC の**期平均**を、12/7 の計測と同じ行・同じ関数で
  出し、記録と突き合わせる。期ごとに突き合わせないのは、夜間の更新で 1 期の上位 10 社が入れ替わるだけで外れるため
  （ADR-0082 でそれが起きて判定できなかった）
- **判定**（`decide`）: モデルごとに、rank-IC の差が EWC 検定（ADR-0084）の片側 p < 0.10、かつ上位 10 社超過の期平均が
  基準線より上なら「上積みを確認」。どの結果でも本番の買い方は変えない
- **参考**: 指標 1 つずつの並べ方、モデルとの順位相関・上位 10 社の重なり、開始月をずらした 3 経路の運用再現

DB へは書かない（M-2 の実行は `tuning_dry_run` の内側）。日中キュー `measure:simple-baseline`（並走に敏感）で単独に
回す。結果は `scripts/.cache/simple_baseline.json`。

終了コード: 0 = 完了 / 2 = 事前登録の不一致・12/7 の記録が前提と食い違う・照合が通らない /
3 = 入力がそろわない（経路や設定を回せない・判定に要る期が足りない）。

実行:
    python -m scripts.simple_baseline_gate --allow-full-pull --refresh-cache \\
        --prereg docs/prereg/simple-baseline.md --prereg-sha <凍結値>
    python -m scripts.simple_baseline_gate --smoke --allow-full-pull --prereg ... --prereg-sha ...  # 動作確認（判定しない）
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from model_stats import EWC_COMPONENTS_QUARTERLY, EWC_MIN_PERIODS, paired_ewc_significance  # noqa: E402
from plugins.macro_snapshots import FIN_EARNINGS_YIELD, _avg_ranks, _spearman  # noqa: E402
from scripts import prereg  # noqa: E402
from scripts.measure_buy_lead_m2 import (  # noqa: E402
    SHIFTS, SOURCE_JOB, InputMissing, SourceMismatch, assign_choices, config_key, job_prereg_sha, load_source,
    splice_by_month,
)
from scripts.measure_selection_optimism import M6, PRODUCTION, TIME_ORDERED, TOP_K, compare, metrics_row  # noqa: E402

PREREG = "docs/prereg/simple-baseline.md"
_OUT = ROOT / "scripts" / ".cache" / "simple_baseline.json"
_SOURCE = ROOT / "scripts" / ".cache" / "selection_optimism.json"
EXIT_INPUT = 3

# 単純な基準線の 3 指標: 名前 → (M-6 の入力の列の名前, 向き)。向きは「+1＝大きいほど割安」。
# 列 `per` の中身は益利回り E/P（`FIN_EARNINGS_YIELD`・名前だけ per のまま）なので +1。
INDICATORS = {"配当利回り": ("div_yield", +1), "PBR": ("pbr", -1), "益利回り": ("per", +1)}
BASELINE = "simple_baseline"
LABELS = {M6: "M-6", TIME_ORDERED: "M-2(時間順)", PRODUCTION: "M-2*", BASELINE: "単純な基準線"}

MODELS = (M6, TIME_ORDERED)                  # 判定する 2 本（買いに使っているモデル）
ALPHA = 0.10                                 # 片側（ADR-0083 の関門 1 と同じ水準）
REPRO_TOL = 0.01                             # 照合の許容（rank-IC の期平均の差の絶対値）
REPLAY_K, REPLAY_SELL_K = 10, 2              # 運用再現（画面の運用・ADR-0070）
REPLAY_K20, REPLAY_SELL_K20 = 20, 4          # 合算（和集合で 10〜20 社）と保有数を近づけた行
NOTE = ("単純な基準線は重みも設定も選ばないが、指標の選び方そのものは割安株が有利だったこの期間を知っている人が決めた。"
        "上位 10 社超過・運用再現は売買の成立のしやすさを見ていない。M-2* の行は選択の楽観を含む参考（#1417）")


# ── 単純な基準線（純関数）────────────────────────────────────────────────────────

def indicator_values(samples_by_ym: dict, ids_by_ym: dict, feature_names: Sequence[str]) -> dict[str, dict]:
    """M-6 の入力（`build_snapshots` の行）から 3 指標の値を取り出す `{指標: {(ym, 社): 値}}`。

    益利回りは列 `per` に入っている（`FIN_EARNINGS_YIELD`）。その切替が外れていると `per` は本物の PER になり、
    **向きが逆なのに例外なく計算が通る**ので、ここで止める。
    """
    if not FIN_EARNINGS_YIELD:
        raise ValueError("FIN_EARNINGS_YIELD が外れている＝列 per が益利回りではない（向きが逆になるので止める）")
    names = list(feature_names)
    cols = {label: names.index(col) for label, (col, _sign) in INDICATORS.items()}   # 列が無ければ ValueError
    out: dict[str, dict] = {label: {} for label in INDICATORS}
    for ym, rows in samples_by_ym.items():
        ids = ids_by_ym[ym]
        if len(ids) != len(rows):
            raise ValueError(f"{ym}: 行 {len(rows)} と社 {len(ids)} の数が合わない")
        for ec, (feats, _y) in zip(ids, rows):
            for label, j in cols.items():
                out[label][(ym, ec)] = float(feats[j])
    return out


def cheapness(label: str, value: float) -> float:
    """指標の値を「大きいほど割安」の向きにそろえる。PBR が 0 以下（債務超過）の社は最も割高の側に置く。"""
    _col, sign = INDICATORS[label]
    if label == "PBR" and not value > 0:
        return float("-inf")
    return sign * value


def baseline_scores(values: dict[str, dict], order: dict[str, list]) -> dict:
    """単純な基準線の点 `{(ym, 社): 点}`（高いほど割安）。

    期ごとに、`order[ym]` の社の中で指標ごとの順位（同値は平均順位）を社数で割り、`values` にある指標で平均する。
    順位は値だけで決まり、社の並び順に依らない。
    """
    out: dict = {}
    for ym, ecs in order.items():
        if not ecs:
            continue
        ranks = [_avg_ranks([cheapness(label, vals[(ym, ec)]) for ec in ecs]) for label, vals in values.items()]
        for k, ec in enumerate(ecs):
            out[(ym, ec)] = statistics.mean(r[k] for r in ranks) / len(ecs)
    return out


# ── 照合と判定（純関数）─────────────────────────────────────────────────────────

def _ic(score: dict) -> dict:
    return score.get("rank_ic_by_period") or {}


def _top(score: dict) -> dict:
    return (score.get("top_k_excess_return_by_period") or {}).get(str(TOP_K)) or {}


def reproduction_check(scores: dict, recorded: dict, tol: float = REPRO_TOL) -> dict:
    """M-6 と時間順に選んだ M-2 の rank-IC の期平均を 12/7 の記録と突き合わせる（事前登録 §3）。

    scores = {モデル: oof_backtest の戻り}、recorded = {モデル: {期: rank-IC}}。期の集合が違えば通さない。
    """
    by_model, ok = {}, True
    for name in MODELS:
        new, old = _ic(scores.get(name) or {}), recorded.get(name) or {}
        same = bool(old) and set(new) == set(old) and None not in (*new.values(), *old.values())
        diff = abs(statistics.mean(new.values()) - statistics.mean(old.values())) if same else None
        passed = diff is not None and diff <= tol
        by_model[name] = {"new": statistics.mean(new.values()) if same else None,
                          "old": statistics.mean(old.values()) if same else None,
                          "diff": diff, "period_mismatch": sorted(set(new) ^ set(old)), "passed": passed}
        ok = ok and passed
    return {"passed": ok, "tol": tol, "by_model": by_model}


def decide(scores_by_model: dict) -> dict:
    """事前登録 §4 の判定。`scores_by_model` = {モデル: (モデルの oof_backtest, 同じ行の基準線の oof_backtest)}。

    モデルごとに、(1) rank-IC の差が EWC の片側 p < `ALPHA`、(2) 上位 10 社超過の差の期平均が正、の両方で
    「上積みを確認」。共通の期が `EWC_MIN_PERIODS` に満たないモデルがあれば判定しない（差なしとは言わない）。
    """
    rule = {"test": "ewc", "ewc_components": EWC_COMPONENTS_QUARTERLY, "min_periods": EWC_MIN_PERIODS,
            "alpha_one_sided": ALPHA, "rank_ic": "p(model > baseline) < alpha",
            f"top{TOP_K}_excess": "mean(model - baseline) > 0"}
    tests, reasons = {}, []
    for name in MODELS:
        model, base = scores_by_model[name]
        sig = paired_ewc_significance(_ic(model), _ic(base), alpha=ALPHA, n_components=EWC_COMPONENTS_QUARTERLY)
        mt, bt = _top(model), _top(base)
        common = sorted(p for p in set(mt) & set(bt) if mt[p] is not None and bt[p] is not None)
        if sig is None or not common:
            reasons.append(f"{LABELS[name]}: 共通の期が {EWC_MIN_PERIODS} に満たない")
            continue
        top_diff = statistics.mean(mt[p] - bt[p] for p in common)
        tests[name] = {"rank_ic": sig, "top_excess_diff": top_diff, "n_top_periods": len(common),
                       "confirmed": bool(sig["passes_greater"]) and top_diff > 0}
    if reasons:
        return {"judged": False, "decision": None, "reasons": reasons, "tests": tests, "rule": rule}
    n = sum(t["confirmed"] for t in tests.values())
    return {"judged": True, "decision": {2: "both_confirmed", 1: "one_confirmed", 0: "none_confirmed"}[n],
            "confirmed": [m for m in MODELS if tests[m]["confirmed"]], "reasons": [], "tests": tests, "rule": rule}


def similarity(preds: dict, base: dict, order: dict, periods: Sequence[str]) -> dict:
    """モデルの並びと基準線の並びの似かた（参考）: 期ごとの順位相関の平均と、上位 10 社の重なりの平均。"""
    rho, overlap = [], []
    for ym in periods:
        ecs = [ec for ec in order.get(ym, []) if (ym, ec) in preds]
        if len(ecs) < TOP_K:
            continue
        a, b = [preds[(ym, ec)] for ec in ecs], [base[(ym, ec)] for ec in ecs]
        r = _spearman(a, b)
        if r is not None:
            rho.append(r)
        top = [{ec for _v, ec in sorted(zip(v, ecs), key=lambda t: (-t[0], t[1]))[:TOP_K]} for v in (a, b)]
        overlap.append(len(top[0] & top[1]))
    return {"mean_rank_corr": statistics.mean(rho) if rho else None,
            "mean_top_overlap": statistics.mean(overlap) if overlap else None, "n_periods": len(overlap)}


def judge(m6: dict, production: dict, time_ordered: dict, y: dict, order: dict, values: dict,
          choice_months: Sequence[str], recorded_ic: dict) -> dict:
    """経路 +0 か月の採点・照合・判定をまとめて出す（予測はどれも `{(ym, 社): 値}`）。

    M-6 は共通域の全 test 月、時間順に選んだ M-2 は設定を選べた期（`choice_months`）で、それぞれ基準線と**同じ行**で
    採点する。後者の行は 12/7 の計測と同じ「M-6・M-2*・M-2(時間順)・答えがそろう行」＝照合にも同じ採点を使う。
    """
    months = sorted(order)
    base = baseline_scores(values, order)
    singles = {f"指標: {label}": baseline_scores({label: vals}, order) for label, vals in values.items()}
    full, n_full = compare({M6: m6, BASELINE: base, **singles}, y, order, months)
    sel_periods = sorted(set(choice_months) & set(order))
    sel, n_sel = compare({M6: m6, PRODUCTION: {k: v for k, v in production.items() if k in y},
                          TIME_ORDERED: time_ordered, BASELINE: base}, y, order, sel_periods)
    reproduction = reproduction_check(sel, recorded_ic)
    decision = decide({M6: (full[M6], full[BASELINE]), TIME_ORDERED: (sel[TIME_ORDERED], sel[BASELINE])})
    if not reproduction["passed"]:
        # 照合が通らない＝作り直した予測が 12/7 の記録と別物。判定を出さない（事前登録 §4 の 1）
        decision = {"judged": False, "decision": None, "reasons": ["照合が通らない（測定不能）"], "tests": {},
                    "rule": decision["rule"]}
    return {
        "scores_full": {n: metrics_row(o) for n, o in full.items()},
        "scores_selected": {n: metrics_row(o) for n, o in sel.items()},
        "series_full": {n: {"rank_ic": _ic(o), "top_k_excess": _top(o)} for n, o in full.items()},
        "series_selected": {n: {"rank_ic": _ic(o), "top_k_excess": _top(o)} for n, o in sel.items()},
        "n_rows_full": n_full, "n_rows_selected": n_sel,
        "similarity": {M6: similarity(m6, base, order, months),
                       TIME_ORDERED: similarity(time_ordered, base, order, sel_periods)},
        "reproduction": reproduction, "prereg_decision": decision,
    }


def replay_summary(paths: dict) -> dict:
    """{構成: {対 TOPIX の年率の超過・最大下落の経路ごとの値と平均}}（参考・検定しない）。"""
    keys = list(dict.fromkeys(k for p in paths.values() for k in p["rows"]))
    out = {}
    for key in keys:
        summ = {str(s): p["rows"][key]["summary"] for s, p in paths.items() if key in p["rows"]}
        ex = {s: v.get("annual_excess_index") for s, v in summ.items()}
        dd = {s: v.get("max_drawdown") for s, v in summ.items()}
        out[key] = {"label": next(p["rows"][key]["label"] for p in paths.values() if key in p["rows"]),
                    "annual_excess_index": ex, "max_drawdown": dd,
                    "mean_excess_index": statistics.mean(ex.values()) if None not in ex.values() else None,
                    "worst_drawdown": max(dd.values()) if None not in dd.values() else None}
    return out


# ── 実行 ────────────────────────────────────────────────────────────────────────

def _baseline_replays(periods: list, base: dict, sell_keys: dict, prices_by_co: dict, index_bars: list) -> dict:
    """基準線の運用再現 3 行。期は合算の行と同じ（構成どうしを同じ期で比べる）。"""
    import scripts.oof_portfolio_replay as op

    book = op.PriceBook(prices_by_co)
    index_book = op.PriceBook({op.INDEX_SERIES: index_bars})

    def index_ret(ym0: str, ym1: str):
        return index_book.period_return(op.INDEX_SERIES, ym0, ym1)

    def one(label: str, sell: dict, top_k: int, sell_k: int) -> dict:
        ivs = op.replay(periods, base, sell, book.period_return, top_k, sell_k, op.DEFAULT_COST_BPS,
                        index_ret=index_ret)
        return {"label": label, "summary": op.summarize(ivs, top_k), "intervals": ivs}

    return {"S": one("基準線", base, REPLAY_K, REPLAY_SELL_K),
            "S_S2": one("基準線・売りは S2", sell_keys, REPLAY_K, REPLAY_SELL_K),
            "S20": one("基準線(20社)", base, REPLAY_K20, REPLAY_SELL_K20)}


def run(panel, db, src: dict, recorded_ic: dict, industry_of: dict) -> dict:
    """計測の本体。入力がそろわないときは InputMissing。"""
    import scripts.oof_portfolio_replay as op
    from plugins.macro_snapshots import shared_snapshot_cache
    from scripts.ensemble_base_bakeoff import _run_config
    from scripts.measure_index_event import load_turnover
    from scripts.sell_mu_source_bakeoff import BASES, common_to_dicts

    runs: dict[int, dict] = {}
    for shift in SHIFTS:
        label = "M-4(3基底・rank_ic_grid)" + (f"・開始 +{shift}か月" if shift else "")
        with op.shifted_min_train(shift):
            captured: dict = {}
            with op.capture_m6_args(captured):
                res = _run_config(label, BASES, panel, db, weight_method="rank_ic_grid", keep_common=True)
            s2, _summary = op.s2_predictions(captured, res["common"], res["bases"])
        b, _m6p, _yms = captured["args"]
        order = {ym: [ec for ec, _yh, _y in rs] for ym, rs in sorted(res["common"].items())}
        raw = indicator_values({ym: b["s"][ym] for ym in order}, b["ids"], b["feats"])
        runs[shift] = {"common": res["common"], "bases": res["bases"], "s2": s2, "order": order,
                       "values": raw, "base": baseline_scores(raw, order)}
    op.check_paths_disjoint({s: set(r["common"]) for s, r in runs.items()})
    all_yms = sorted({ym for r in runs.values() for ym in r["common"]})
    if not all_yms:
        raise InputMissing("M-4 の共通域に test 月が無い")
    index_bars = op.index_weekly_bars(op.load_index_daily(db, op.index_since(all_yms[0])))
    codes = {ec for r in runs.values() for ecs in r["order"].values() for ec in ecs}
    bands = op.turnover_bands(load_turnover(db, codes, op._month_end_date(all_yms[0]) - timedelta(
        weeks=op.TURNOVER_WEEKS), op._month_end_date(all_yms[-1])), all_yms)
    ret = op.PriceBook(panel[0]).period_return

    configs = src["choices"]
    paths: dict[int, dict] = {}
    out: dict = {}
    with shared_snapshot_cache():
        for shift, r in runs.items():
            order, test_yms = r["order"], sorted(r["order"])
            assign = assign_choices(test_yms, list(configs))
            if not assign:
                raise InputMissing(f"経路 +{shift}: 選択の時点より後の test 月が無い")
            preds_by_key: dict[str, dict] = {}
            for key in sorted({config_key(configs[t]) for t in set(assign.values())}):
                preds, _oof, info = op.predictions_with_params(panel, db, test_yms, json.loads(key))
                if preds is None:
                    raise InputMissing(f"経路 +{shift}: 時間順に選んだ M-2 の設定が回せない（{info}）")
                preds_by_key[key] = preds
                print(f"[baseline] 経路 +{shift}: 設定 {len(preds_by_key)} 件目を回した", flush=True)
            time_ordered = splice_by_month(assign, {t: preds_by_key[config_key(configs[t])]
                                                    for t in set(assign.values())})
            preds_m4, y = common_to_dicts(r["common"], r["bases"])
            sell_keys, fallback = op.s2_sell_keys(r["s2"], preds_m4[M6])
            rows, why = op.run_portfolio(r["common"], r["bases"], panel[0], db, time_ordered, op.SELL_S2_SOURCE,
                                         op.DEFAULT_COST_BPS, industry_of, index_bars, sell_keys=sell_keys)
            if rows is None:
                raise InputMissing(f"経路 +{shift}: 合算の運用再現が回せない（{why}）")
            ivs = rows["C"]["intervals"]
            periods = [iv["from"] for iv in ivs] + [ivs[-1]["to"]]
            kept = {k: {**rows[k], "label": lb} for k, lb in
                    (("C", "合算"), ("A", "M-6"), ("B", "M-2(時間順)"), ("B20", "M-2(時間順・20社)"))}
            kept.update(_baseline_replays(periods, r["base"], sell_keys, panel[0], index_bars))
            for row in kept.values():
                row["bands"] = op.band_breakdown(row["intervals"], bands, ret)
            paths[shift] = {"test_months": test_yms, "replay_periods": periods, "assign": assign, "rows": kept,
                            "sell_fallback_periods": fallback}
            if shift:
                continue
            # 判定は経路 +0 か月だけ（本番の比較と同じ test 月の格子）
            prod, prod_info = op.production_predictions(panel, db, test_yms)
            if prod is None:
                raise InputMissing(f"本番の設定の M-2 が出せない（{prod_info}）")
            out = {"production": prod_info,
                   **judge(preds_m4[M6], prod, time_ordered, y, order, r["values"], list(configs), recorded_ic)}
    return {**out, "paths": paths, "replay_summary": replay_summary(paths)}


def _f(v, d: int = 4) -> str:
    return f"{v:+.{d}f}" if isinstance(v, (int, float)) else "n/a"


def _print(rep: dict) -> None:
    print(f"\n=== 単純な基準線とモデルの比較（#1417）===\n注意: {NOTE}", flush=True)
    for title, key in (("全期", "scores_full"), ("M-2 の設定を選べた期", "scores_selected")):
        print(f"  {title}", flush=True)
        for name, r in rep[key].items():
            print(f"    {LABELS.get(name, name):<14} rank-IC {_f(r['rank_ic'])}  上位10社超過 "
                  f"{_f(r['top_k_excess_return'])}  期 {r['n_periods']}", flush=True)
    for name, s in rep["similarity"].items():
        print(f"  {LABELS[name]} と基準線: 順位相関 {_f(s['mean_rank_corr'], 2)}・上位10社の重なり "
              f"{_f(s['mean_top_overlap'], 1)} 社", flush=True)
    print("  運用再現（参考・3 経路・対 TOPIX の年率の超過）", flush=True)
    for key, s in rep["replay_summary"].items():
        print(f"    {key:<5}{s['label']:<18} 平均 {_f(s['mean_excess_index'])}  最悪の下落 "
              f"{_f(s['worst_drawdown'])}  経路 {[_f(v, 3) for v in s['annual_excess_index'].values()]}", flush=True)
    for name, r in rep["reproduction"]["by_model"].items():
        print(f"照合 {LABELS[name]}: rank-IC の期平均 {_f(r['new'])}（12/7 {_f(r['old'])}）-> "
              f"{'通過' if r['passed'] else '通らない'}", flush=True)
    d = rep["prereg_decision"]
    for name, t in d["tests"].items():
        s = t["rank_ic"]
        print(f"  {LABELS[name]} - 基準線: rank-IC {_f(s['mean'])}（片側 p={s['p_greater']}・n={s['n_common']}）・"
              f"上位10社超過 {_f(t['top_excess_diff'])} -> {'上積みを確認' if t['confirmed'] else '未確認'}", flush=True)
    print(f"判定（事前登録 §4）: {d['decision'] if d['judged'] else '判定しない — ' + ' / '.join(d['reasons'])}", flush=True)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m scripts.simple_baseline_gate",
                                 description="M-6・M-2 が割安の指標の順位を足すだけの並べ方を上回るかを測る（#1417）")
    prereg.add_arguments(ap)
    ap.add_argument("--source", default=str(_SOURCE), help="12/7 の計測（#1155）の結果の JSON")
    ap.add_argument("--smoke", action="store_true", help="企業を絞った動作確認（判定しない）")
    ap.add_argument("--smoke-companies", type=int, default=120)
    ap.add_argument("--allow-full-pull", action="store_true",
                    help="週次株価キャッシュが無い場合に本番フル pull を許可する")
    ap.add_argument("--refresh-cache", action="store_true", help="キャッシュを無視して再取得")
    ap.add_argument("--out", default=str(_OUT), help="結果の JSON")
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    from collector_utils import force_utf8_stdout
    force_utf8_stdout()
    stamp = prereg.stamp_from_args(args)          # 不一致は重い計算の前に終了コード 2
    if Path(args.prereg).as_posix() != PREREG:
        print(f"[baseline] NG: 事前登録は {PREREG}（受け取った値: {args.prereg}）", file=sys.stderr)
        return prereg.EXIT_MISMATCH
    from scripts.run_daytime import JOBS
    try:
        src = load_source(Path(args.source), job_prereg_sha(JOBS[SOURCE_JOB].argv))
    except SourceMismatch as e:
        print(f"[baseline] NG: 12/7 の記録が事前登録の前提と食い違う: {e}", file=sys.stderr)
        return prereg.EXIT_MISMATCH
    series = json.loads(Path(args.source).read_text(encoding="utf-8"))["series"]
    recorded_ic = {name: (series.get(name) or {}).get("rank_ic") or {} for name in MODELS}

    from database import SessionLocal
    from scripts._cache import set_refresh
    from scripts.ensemble_base_bakeoff import _load_panel

    set_refresh(args.refresh_cache)
    panel = _load_panel(args)
    industry_of = {ec: (getattr(c, "industry", None) or None) for ec, c in panel[2].items()}
    db = SessionLocal()
    try:
        try:
            rep = run(panel, db, src, recorded_ic, industry_of)
        except InputMissing as e:
            print(f"[baseline] NG: {e}", file=sys.stderr)
            return EXIT_INPUT
    finally:
        db.close()
    if args.smoke:
        rep["prereg_decision"] = {"judged": False, "decision": None, "reasons": ["--smoke（動作確認）は判定しない"],
                                  "tests": {}, "rule": rep["prereg_decision"]["rule"]}
    _print(rep)

    payload = {**stamp, "computed_at": datetime.now(timezone.utc).isoformat(), "smoke": args.smoke,
               "caveats": [NOTE], "source": {k: src[k] for k in ("head_sha", "computed_at", "prereg_sha256", "chosen")},
               "indicators": {k: list(v) for k, v in INDICATORS.items()}, **rep}
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"\nwrote {out}", flush=True)
    if args.smoke:
        return 0
    if not rep["reproduction"]["passed"]:
        print("[baseline] NG: 照合が通らない＝測定不能（判定しない・事前登録 §4）", file=sys.stderr)
        return prereg.EXIT_MISMATCH
    return 0 if rep["prereg_decision"]["judged"] else EXIT_INPUT


if __name__ == "__main__":
    sys.exit(main())
