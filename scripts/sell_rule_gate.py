"""買い候補に残っている社へ「売却」の札が付く食い違いを、売り方を変えて無くせるかを測る CLI（#1419）。

規則は `docs/prereg/sell-scale.md`（本文は main へのマージで凍結）。判定は道具が `prereg_decision` に機械的に出す。
読み手は手で判定し直さない。

## 何を測るか

買いは M-6 と M-2 の上位 10 社ずつ、売りは S2（52 週先リターンの下側 20% 点の予測）だけで決めている。物差しが違うので、
同じ日に同じ社が「買い候補」と「売却」の両方に入りうる。売りの規則（保有全体の S2 の下位 1/5）に「今もどちらかの
モデルの上位 N 社に入っている社は売らない」を足した 2 案（N = 10・20）を、今の規則と比べる。

## 行の名前

| 記号 | 売る社を選ぶ範囲 | 売らない社 |
|---|---|---|
| U0 | 保有全体（画面の `sell_ranking` と同じ） | なし（今の規則・基準） |
| U10・U20 | 同上 | どちらかのモデルの上位 10・20 社（候補） |
| L0・L10・L20 | 運用ごとに 2 社（ADR-0078 の計測・仮想運用と同じ） | なし・元のモデルの上位 10・20 社（参考） |

## 手続き

- **M-2 は時間順に選んだもの**で判定する（`measure_buy_lead_m2` と同じ作り方）。本番の設定の M-2 は採点と同じ期間の答えで
  選んでいるので、「M-2 が高く並べる社を売らない」案に有利に働く。その行は参考（`reference_m2_star`）に並べる
- 運用再現は `oof_portfolio_replay.replay_combined`（開始月をずらした 3 経路・片道 10bp・S2 の売り）。売り方だけを変える
- **照合**は 2 つ: (1) L0 が `run_portfolio` の合算の行と保有・リターンまで一致する（同じ実行の中・`wiring_check`）、
  (2) M-6 と時間順に選んだ M-2 の rank-IC の期平均が 12/7 の記録と 0.01 以内（`simple_baseline_gate.reproduction_check`）
- **判定**（`decide`）: 今の規則より食い違いが減り、対 TOPIX の年率の超過と最悪の下落の悪化がどちらも 2 ポイント以内の案を採る

DB へは書かない（M-2 の実行は `tuning_dry_run` の内側）。画面・売却の札も変えない。日中キュー `measure:sell-rule`
（並走に敏感）で単独に回す。結果は `scripts/.cache/sell_rule_gate.json`。

終了コード: 0 = 完了 / 2 = 事前登録の不一致・12/7 の記録が前提と食い違う・照合が通らない /
3 = 入力がそろわない（経路や設定を回せない・判定に要る値が無い）。

実行:
    python -m scripts.sell_rule_gate --allow-full-pull --refresh-cache \\
        --prereg docs/prereg/sell-scale.md --prereg-sha <凍結値>
    python -m scripts.sell_rule_gate --smoke --allow-full-pull --prereg ... --prereg-sha ...  # 動作確認（判定しない）
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import scripts.oof_portfolio_replay as op  # noqa: E402
from model_stats import paired_ewc_significance  # noqa: E402
from scripts import prereg  # noqa: E402
from scripts.measure_buy_lead_m2 import (  # noqa: E402
    SHIFTS, SOURCE_JOB, InputMissing, SourceMismatch, assign_choices, config_key, job_prereg_sha, load_source,
    splice_by_month,
)
from scripts.measure_selection_optimism import M6, PRODUCTION, TIME_ORDERED, compare  # noqa: E402
from scripts.simple_baseline_gate import MODELS, REPRO_TOL, reproduction_check  # noqa: E402

PREREG = "docs/prereg/sell-scale.md"
_OUT = ROOT / "scripts" / ".cache" / "sell_rule_gate.json"
_SOURCE = ROOT / "scripts" / ".cache" / "selection_optimism.json"
EXIT_INPUT = 3

# 行の記号 → (売る社を選ぶ範囲, 売らない上位の社数, 表示名)
RULES = {
    "U0": (op.SELL_SCOPE_UNION, None, "今の規則"),
    "U10": (op.SELL_SCOPE_UNION, 10, "上位10社は売らない"),
    "U20": (op.SELL_SCOPE_UNION, 20, "上位20社は売らない"),
    "L0": (op.SELL_SCOPE_LEG, None, "運用ごとに2社"),
    "L10": (op.SELL_SCOPE_LEG, 10, "運用ごと・上位10社は売らない"),
    "L20": (op.SELL_SCOPE_LEG, 20, "運用ごと・上位20社は売らない"),
}
BASELINE = "U0"
CANDIDATES = ("U10", "U20")                  # 採る候補の優先順（今の規則からの変更が小さい順）
MAX_EXCESS_DROP = op.PORTFOLIO_MAX_EXCESS_DROP   # 対 TOPIX の年率の超過の低下の許容（3 経路の平均・ADR-0078 と同じ 2 ポイント）
MAX_DRAWDOWN_RISE = 0.02                     # 最悪の下落（3 経路の最大）の悪化の許容
_FLOAT_TOL = 1e-12
NOTE = ("運用再現は参考（ADR-0069）で、過去の経路は 1 本しかない。この計測が決めるのは売り方の案を採るかどうかだけで、画面は"
        "別の PR まで変わらない。時間順に選んだ M-2 で比べられる期は短く、成績の差は運と区別しにくい。M-2* の行は、M-2 の"
        "上位を売らない案に有利な参考（#1419）")


# ── 食い違いの数え上げ（純関数）──────────────────────────────────────────────────

def conflict_stats(intervals: list[dict], buys: dict[str, dict], sell: dict, keep_top: int | None) -> dict:
    """「買い候補」と「売却」の食い違いを数える（保有全体から売る行だけ・事前登録 §3）。

    - `same_day`: 買った社のうち、**買ったその日**の保有に同じ売り方の規則を当てると「売却」になる社
    - `sold_candidates`: 売った社のうち、その日もどちらかのモデルの上位 `PORTFOLIO_TOP_K` 社（＝買い候補）だった社
    - `sold_next`: 買った社のうち、次の入れ替えで売られた社（最後の区間の買いは分母に入れない）
    """
    domain: dict[str, dict[str, set]] = {}
    for leg, buy in buys.items():
        by_ym: dict[str, set] = {}
        for ym, ec in buy.keys() & sell.keys():
            by_ym.setdefault(ym, set()).add(ec)
        domain[leg] = by_ym

    def tops(ym: str, k: int | None) -> dict[str, set]:
        return {leg: op.top_names(ym, buys[leg], domain[leg].get(ym, set()), k) for leg in buys}

    n_bought = n_same_day = n_sold = n_sold_candidates = n_prev_bought = n_sold_next = 0
    for i, iv in enumerate(intervals):
        ym, bought, sold = iv["from"], set(iv["bought"]), set(iv["sold"])
        flagged = op.sell_picks(ym, {"all": list(iv["holdings"])}, sell, 0, op.SELL_SCOPE_UNION,
                                tops(ym, keep_top))["all"]
        n_bought += len(bought)
        n_same_day += len(bought & flagged)
        n_sold += len(sold)
        n_sold_candidates += len(sold & set().union(*tops(ym, op.PORTFOLIO_TOP_K).values()))
        if i:
            prev = set(intervals[i - 1]["bought"])
            n_prev_bought += len(prev)
            n_sold_next += len(prev & sold)
    return {"n_bought": n_bought, "n_same_day": n_same_day, "n_sold": n_sold, "n_sold_candidates": n_sold_candidates,
            "n_prev_bought": n_prev_bought, "n_sold_next": n_sold_next}


def share(stats: Sequence[dict], num: str, den: str) -> float | None:
    """経路をまとめた割合（分子・分母を足してから割る）。分母が 0 なら None。"""
    d = sum(s[den] for s in stats)
    return sum(s[num] for s in stats) / d if d else None


# ── 売り方ごとの運用再現 ─────────────────────────────────────────────────────────

def rule_rows(periods: list[str], buys: dict[str, dict], sell: dict, ret: Callable, index_ret: Callable) -> dict:
    """`RULES` の 6 行を、同じ期・同じ買いの並び・同じ売りのキーで回す。"""
    out = {}
    for key, (scope, keep_top, label) in RULES.items():
        ivs = op.replay_combined(periods, buys, sell, ret, op.PORTFOLIO_TOP_K, op.PORTFOLIO_SELL_K,
                                 op.DEFAULT_COST_BPS, index_ret=index_ret, sell_scope=scope, keep_top=keep_top)
        row = {"label": label, "summary": op.summarize(ivs, 2 * op.PORTFOLIO_TOP_K), "intervals": ivs,
               "mean_holdings": statistics.mean(len(iv["holdings"]) for iv in ivs) if ivs else None}
        if scope == op.SELL_SCOPE_UNION:
            row["conflicts"] = conflict_stats(ivs, buys, sell, keep_top)
        out[key] = row
    return out


def wiring_check(rows: dict, portfolio_rows: dict) -> bool:
    """L0（運用ごとに 2 社）が、既存の `run_portfolio` の合算の行と同じ保有・同じリターンか。

    買いの並び・期・売りのキーの渡し方を間違えても例外は出ないので、別の入口で作った同じ構成と突き合わせる。
    """
    a, b = rows["L0"]["intervals"], portfolio_rows["C"]["intervals"]
    return len(a) == len(b) and all(
        x["from"] == y["from"] and x["holdings"] == y["holdings"] and abs(x["net"] - y["net"]) <= _FLOAT_TOL
        for x, y in zip(a, b))


# ── 判定（純関数）───────────────────────────────────────────────────────────────

def decide(paths: dict) -> dict:
    """事前登録 §4 の判定。`paths` = {ずらし: {行の記号: 行}}。

    候補 X を採るのは、(1) 買った当日に「売却」になる社の割合（3 経路をまとめて）が今の規則より小さく、(2) 対 TOPIX の
    年率の超過の差の 3 経路平均が −`MAX_EXCESS_DROP` 以上、(3) 3 経路の最大下落の最も悪い値の差が `MAX_DRAWDOWN_RISE`
    以下のとき。複数なら `CANDIDATES` の順に 1 つ、どれも満たさなければ今の規則（U0）。経路が 3 本そろわない・値が無い
    ときは判定しない。検定はしない（経路は独立な標本ではなく、期も 15 に届かない）。
    """
    rule = {"baseline": BASELINE, "candidates": list(CANDIDATES), "shifts": list(SHIFTS),
            "same_day_share": "X < U0", "annual_excess_index": f"mean(X - U0) >= -{MAX_EXCESS_DROP}",
            "worst_drawdown": f"max(X) - max(U0) <= {MAX_DRAWDOWN_RISE}"}
    reasons = []
    if sorted(paths) != sorted(SHIFTS):
        reasons.append(f"経路が {sorted(paths)}（{list(SHIFTS)} で判定する）")
    for shift, rows in sorted(paths.items()):
        for key in (BASELINE, *CANDIDATES):
            s = (rows.get(key) or {}).get("summary") or {}
            if s.get("n_index_missing") or s.get("annual_excess_index") is None or s.get("max_drawdown") is None:
                reasons.append(f"経路 +{shift}・{key}: TOPIX に対する超過か最大下落が無い")
    if reasons:
        return {"judged": False, "decision": None, "reasons": reasons, "candidates": {}, "rule": rule}

    def same_day(key: str) -> float | None:
        return share([rows[key]["conflicts"] for rows in paths.values()], "n_same_day", "n_bought")

    def worst(key: str) -> float:
        return max(rows[key]["summary"]["max_drawdown"] for rows in paths.values())

    base_share = same_day(BASELINE)
    out = {}
    for key in CANDIDATES:
        diffs = {str(s): rows[key]["summary"]["annual_excess_index"] - rows[BASELINE]["summary"]["annual_excess_index"]
                 for s, rows in sorted(paths.items())}
        x_share, dd_rise, mean_diff = same_day(key), worst(key) - worst(BASELINE), statistics.mean(diffs.values())
        checks = {"conflict_reduced": base_share is not None and x_share is not None and x_share < base_share,
                  "excess_ok": mean_diff >= -MAX_EXCESS_DROP - _FLOAT_TOL,
                  "drawdown_ok": dd_rise <= MAX_DRAWDOWN_RISE + _FLOAT_TOL}
        out[key] = {"same_day_share": x_share, "excess_index_diff": diffs, "excess_index_diff_mean": mean_diff,
                    "worst_drawdown": worst(key), "worst_drawdown_rise": dd_rise, **checks,
                    "passes": all(checks.values())}
    decision = next((k for k in CANDIDATES if out[k]["passes"]), BASELINE)
    return {"judged": True, "decision": decision, "reasons": [], "candidates": out, "rule": rule,
            "baseline": {"same_day_share": base_share, "worst_drawdown": worst(BASELINE)}}


def summary_table(paths: dict) -> dict:
    """{行の記号: 経路をまとめた値}（表示と追記節への書き写しのため）。"""
    out = {}
    for key, (_scope, _k, label) in RULES.items():
        rows = {str(s): p[key] for s, p in sorted(paths.items())}
        ex = {s: r["summary"].get("annual_excess_index") for s, r in rows.items()}
        dd = {s: r["summary"].get("max_drawdown") for s, r in rows.items()}
        turn = [r["summary"].get("turnover") for r in rows.values()]
        out[key] = {"label": label, "annual_excess_index": ex, "max_drawdown": dd,
                    "mean_excess_index": statistics.mean(ex.values()) if None not in ex.values() else None,
                    "worst_drawdown": max(dd.values()) if None not in dd.values() else None,
                    "mean_turnover": statistics.mean(turn) if None not in turn else None,
                    "mean_holdings": statistics.mean(r["mean_holdings"] for r in rows.values())}
        conflicts = [r["conflicts"] for r in rows.values() if "conflicts" in r]
        if conflicts:
            out[key].update(same_day_share=share(conflicts, "n_same_day", "n_bought"),
                            sold_candidate_share=share(conflicts, "n_sold_candidates", "n_sold"),
                            sold_next_share=share(conflicts, "n_sold_next", "n_prev_bought"))
    return out


def interval_tests(paths: dict) -> dict:
    """区間ごとの純リターンの差（候補 − 今の規則）の EWC 検定（ADR-0084・参考）。区間が 15 に満たなければ None＝判定できない。"""
    def series(rows: dict, key: str) -> dict:
        return {iv["from"]: iv["net"] for iv in rows[key]["intervals"]}
    return {str(s): {key: paired_ewc_significance(series(rows, key), series(rows, BASELINE)) for key in CANDIDATES}
            for s, rows in sorted(paths.items())}


# ── 実行 ────────────────────────────────────────────────────────────────────────

def run(panel, db, src: dict, recorded_ic: dict) -> dict:
    """計測の本体。入力がそろわないときは InputMissing。"""
    from plugins.macro_snapshots import shared_snapshot_cache
    from scripts.ensemble_base_bakeoff import _run_config
    from scripts.sell_mu_source_bakeoff import BASES, buy_scores, common_to_dicts

    runs: dict[int, dict] = {}
    for shift in SHIFTS:
        label = "M-4(3基底・rank_ic_grid)" + (f"・開始 +{shift}か月" if shift else "")
        with op.shifted_min_train(shift):
            captured: dict = {}
            with op.capture_m6_args(captured):
                res = _run_config(label, BASES, panel, db, weight_method="rank_ic_grid", keep_common=True)
            s2, _fit = op.s2_predictions(captured, res["common"], res["bases"])
        runs[shift] = {"common": res["common"], "bases": res["bases"], "s2": s2}
    op.check_paths_disjoint({s: set(r["common"]) for s, r in runs.items()})
    all_yms = sorted({ym for r in runs.values() for ym in r["common"]})
    if not all_yms:
        raise InputMissing("M-4 の共通域に test 月が無い")
    index_bars = op.index_weekly_bars(op.load_index_daily(db, op.index_since(all_yms[0])))
    ret = op.PriceBook(panel[0]).period_return
    index_book = op.PriceBook({op.INDEX_SERIES: index_bars})

    def index_ret(ym0: str, ym1: str):
        return index_book.period_return(op.INDEX_SERIES, ym0, ym1)

    configs = src["choices"]
    main: dict[int, dict] = {}
    star: dict[int, dict] = {}
    info: dict[int, dict] = {}
    reproduction: dict = {}
    with shared_snapshot_cache():
        for shift, r in runs.items():
            test_yms = sorted(r["common"])
            assign = assign_choices(test_yms, list(configs))
            if not assign:
                raise InputMissing(f"経路 +{shift}: 選択の時点より後の test 月が無い")
            preds_by_key: dict[str, dict] = {}
            for key in sorted({config_key(configs[t]) for t in set(assign.values())}):
                preds, _oof, why = op.predictions_with_params(panel, db, test_yms, json.loads(key))
                if preds is None:
                    raise InputMissing(f"経路 +{shift}: 時間順に選んだ M-2 の設定が回せない（{why}）")
                preds_by_key[key] = preds
                print(f"[sell_rule] 経路 +{shift}: 設定 {len(preds_by_key)} 件目を回した", flush=True)
            time_ordered = splice_by_month(assign, {t: preds_by_key[config_key(configs[t])]
                                                    for t in set(assign.values())})
            prod, prod_info = op.production_predictions(panel, db, test_yms)
            if prod is None:
                raise InputMissing(f"経路 +{shift}: 本番の設定の M-2 が出せない（{prod_info}）")

            preds_m4, y = common_to_dicts(r["common"], r["bases"])
            sell_keys, fallback = op.s2_sell_keys(r["s2"], preds_m4[M6])
            buy_m6, _ = buy_scores(M6, preds_m4[M6], y, panel[0], db)

            def rows_with(m2_preds: dict) -> tuple[dict, list[str]]:
                buy_m2, _ = buy_scores(op.PRODUCTION_MODEL, {k: v for k, v in m2_preds.items() if k in y}, y,
                                       panel[0], db)
                buys = {op.COMBINED_LEGS[0]: buy_m6, op.COMBINED_LEGS[1]: buy_m2}
                periods = sorted(set.intersection(*({ym for ym, _ec in b.keys() & sell_keys.keys()}
                                                    for b in buys.values())))
                if len(periods) < 2:
                    raise InputMissing(f"経路 +{shift}: M-6 と M-2 の test 月が 2 つ以上そろわない（{len(periods)} 期）")
                return rule_rows(periods, buys, sell_keys, ret, index_ret), periods

            main[shift], periods = rows_with(time_ordered)
            star[shift], star_periods = rows_with(prod)
            reference, why = op.run_portfolio(r["common"], r["bases"], panel[0], db, time_ordered, op.SELL_S2_SOURCE,
                                              op.DEFAULT_COST_BPS, {}, index_bars, sell_keys=sell_keys)
            if reference is None:
                raise InputMissing(f"経路 +{shift}: 照合に使う合算の行が回せない（{why}）")
            info[shift] = {"test_months": test_yms, "replay_periods": periods, "star_periods": star_periods,
                           "assign": assign, "sell_fallback_periods": fallback, "production": prod_info,
                           "wiring_ok": wiring_check(main[shift], reference)}
            if shift == 0:
                order = {ym: [ec for ec, _yh, _y in rs] for ym, rs in r["common"].items()}
                scores, _n = compare({M6: preds_m4[M6], PRODUCTION: {k: v for k, v in prod.items() if k in y},
                                      TIME_ORDERED: time_ordered}, y, order, sorted(set(configs) & set(order)))
                reproduction = reproduction_check(scores, recorded_ic)
    return finish(main, star, info, reproduction)


def finish(main: dict, star: dict, info: dict, reproduction: dict) -> dict:
    """行・照合から結果をまとめる。照合が 1 つでも通らなければ判定を出さない（事前登録 §4 の 1）。"""
    broken = [f"経路 +{s}: 運用再現の配線が既存の合算の行と一致しない" for s, i in sorted(info.items()) if not i["wiring_ok"]]
    if not reproduction.get("passed"):
        broken.append("M-6 か時間順に選んだ M-2 の rank-IC の期平均が 12/7 の記録と合わない")
    decision = decide(main)
    if broken:
        decision = {"judged": False, "decision": None, "reasons": [f"照合が通らない（測定不能）: {b}" for b in broken],
                    "candidates": {}, "rule": decision["rule"]}
    return {"checks": {"passed": not broken, "reproduction": reproduction,
                       "wiring": {str(s): i["wiring_ok"] for s, i in sorted(info.items())}},
            "prereg_decision": decision, "summary": summary_table(main), "reference_m2_star": summary_table(star),
            "interval_tests": {"time_ordered": interval_tests(main), "m2_star": interval_tests(star)},
            "paths": {str(s): {**info[s], "rows": main[s], "rows_m2_star": star[s]} for s in sorted(main)}}


def _pct(v) -> str:
    return f"{v * 100:+.2f}%" if isinstance(v, (int, float)) else "n/a"


def _share(v) -> str:
    return f"{v * 100:.1f}%" if isinstance(v, (int, float)) else "-"


def _print(rep: dict) -> None:
    print(f"\n=== 売り方の比較（#1419）===\n注意: {NOTE}", flush=True)
    for title, key in (("時間順に選んだ M-2（判定）", "summary"), ("本番の設定の M-2*（参考）", "reference_m2_star")):
        print(f"  {title}\n    {'行':<5}{'対TOPIX(平均)':>14}{'最悪の下落':>12}{'入替率':>8}{'保有数':>7}{'当日に売却':>10}"
              f"{'候補を売った':>12}{'次の回で売った':>14}  売り方", flush=True)
        for k, s in rep[key].items():
            turn = f"{s['mean_turnover']:.3f}" if s["mean_turnover"] is not None else "n/a"
            print(f"    {k:<5}{_pct(s['mean_excess_index']):>14}{_share(s['worst_drawdown']):>12}{turn:>8}"
                  f"{s['mean_holdings']:>7.1f}{_share(s.get('same_day_share')):>10}"
                  f"{_share(s.get('sold_candidate_share')):>12}{_share(s.get('sold_next_share')):>14}  {s['label']}", flush=True)
    c = rep["checks"]
    for name, r in (c["reproduction"].get("by_model") or {}).items():
        print(f"照合 {name}: rank-IC の期平均の差 {r['diff']}（許容 {REPRO_TOL}）-> {'通過' if r['passed'] else '通らない'}",
              flush=True)
    print(f"照合 配線（経路ごと）: {c['wiring']}", flush=True)
    d = rep["prereg_decision"]
    for key, x in d["candidates"].items():
        print(f"  候補 {key}: 食い違いが減る={x['conflict_reduced']}・対TOPIX の差の平均 {_pct(x['excess_index_diff_mean'])}"
              f"・最悪の下落の差 {_pct(x['worst_drawdown_rise'])} -> {'満たす' if x['passes'] else '満たさない'}", flush=True)
    if d["judged"]:
        print(f"判定（事前登録 §4）: {d['decision']}（{RULES[d['decision']][2]}）", flush=True)
    else:
        print(f"判定（事前登録 §4）: 判定しない — {' / '.join(d['reasons'])}", flush=True)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m scripts.sell_rule_gate",
                                 description="今も買い候補の社を売らない 2 案を、今の売りの規則と運用再現で比べる（#1419）")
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
        print(f"[sell_rule] NG: 事前登録は {PREREG}（受け取った値: {args.prereg}）", file=sys.stderr)
        return prereg.EXIT_MISMATCH
    from scripts.run_daytime import JOBS
    try:
        src = load_source(Path(args.source), job_prereg_sha(JOBS[SOURCE_JOB].argv))
    except SourceMismatch as e:
        print(f"[sell_rule] NG: 12/7 の記録が事前登録の前提と食い違う: {e}", file=sys.stderr)
        return prereg.EXIT_MISMATCH
    series = json.loads(Path(args.source).read_text(encoding="utf-8"))["series"]
    recorded_ic = {name: (series.get(name) or {}).get("rank_ic") or {} for name in MODELS}

    from database import SessionLocal
    from scripts._cache import set_refresh
    from scripts.ensemble_base_bakeoff import _load_panel

    set_refresh(args.refresh_cache)
    panel = _load_panel(args)
    db = SessionLocal()
    try:
        try:
            rep = run(panel, db, src, recorded_ic)
        except InputMissing as e:
            print(f"[sell_rule] NG: {e}", file=sys.stderr)
            return EXIT_INPUT
    finally:
        db.close()
    if args.smoke:
        rep["prereg_decision"] = {"judged": False, "decision": None, "reasons": ["--smoke（動作確認）は判定しない"],
                                  "candidates": {}, "rule": rep["prereg_decision"]["rule"]}
    _print(rep)

    payload = {**stamp, "computed_at": datetime.now(timezone.utc).isoformat(), "smoke": args.smoke,
               "caveats": [NOTE], "source": {k: src[k] for k in ("head_sha", "computed_at", "prereg_sha256", "chosen")},
               **rep}
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"\nwrote {out}", flush=True)
    if args.smoke:
        return 0
    if not rep["checks"]["passed"]:
        print("[sell_rule] NG: 照合が通らない＝測定不能（判定しない・事前登録 §4）", file=sys.stderr)
        return prereg.EXIT_MISMATCH
    return 0 if rep["prereg_decision"]["judged"] else EXIT_INPUT


if __name__ == "__main__":
    sys.exit(main())
