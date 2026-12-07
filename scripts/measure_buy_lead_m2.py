"""買いを「M-6 と M-2 の合算」から「M-2 単独」へ変えるかを決める計測 CLI（#1380・#1155 の `consider_m2` の続き）。

規則は `docs/prereg/buy-lead-m2.md`（本文は main へのマージで凍結）。判定は道具が `prereg_decision` に機械的に出す。
読み手は手で判定し直さない。

## 何を測るか

#1155 は M-6 単独と M-2 単独を比べ、時間順に選んだ M-2（楽観なし）が上位10社超過で有意に上だった。実際の買い方は
M-6 と M-2 の上位 10 社の和集合を等金額で持つ合算（ADR-0078 の C）なので、合算（C）と M-2 単独（B）を、
時間順に選んだ M-2 で、ADR-0078 と同じ運用再現（`oof_portfolio_replay.run_portfolio`・3 経路）にかけて比べる。

## 手続き

- **時間順に選んだ M-2 を作り直す**: 150 候補を回し直さず、12/7 の計測（`scripts/.cache/selection_optimism.json`）が
  各 test 期 t に選んだ設定（`choices[t].params`）を読み、その設定だけを回す。各経路の test 月 m には、`t <= m` の
  選択のうち最も新しいものの設定の予測を当てる（`assign_choices`・`splice_by_month`）。最初の選択より前の月は使わない
- **照合**: 経路 +0 か月では、作り直した M-2 の期別の上位10社超過を 12/7 の計測と同じ行・同じ関数
  （`measure_selection_optimism.compare`）で出し、記録（`series.time_ordered.top_k_excess`）と突き合わせる
  （`reproduction_check`）。合わなければ測定不能（終了コード 2）。作り直しが本物と食い違っても例外は出ないので、
  別の数字で確かめる
- **運用再現**: 経路ごとに M-4 を回し直し（`shifted_min_train`）、売りは本番と同じ S2。`run_portfolio` に
  時間順に選んだ M-2 を渡した行で判定し、M-2*（本番の設定・楽観込み）を渡した行は参考として同じ test 月で並べる
- **判定**（`decide`）: 3 経路すべてで B の最大下落が C 以下、かつ 3 経路の平均で B − C の TOPIX に対する年率の超過が
  0 以上なら `B`、それ以外は `C`

本番の μ̂（`macro_gbdt_scores`）・探索の結果・画面は変えない（M-2 の実行は `tuning_dry_run` の内側）。

日中キュー `measure:buy-lead-m2`（並走に敏感）で単独に回す。結果は `scripts/.cache/buy_lead_m2.json`。

終了コード: 0 = 完了 / 2 = 事前登録の不一致・入力（12/7 の記録）が事前登録と食い違う・照合が通らない /
3 = 入力がそろわない（経路を回せない・本番の設定の M-2 が出せない・判定に要る値が無い）。

実行:
    python -m scripts.measure_buy_lead_m2 --allow-full-pull --refresh-cache \\
        --prereg docs/prereg/buy-lead-m2.md --prereg-sha <凍結値>
    python -m scripts.measure_buy_lead_m2 --smoke --allow-full-pull --prereg ... --prereg-sha ...  # 動作確認（判定しない）
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import prereg  # noqa: E402

PREREG = "docs/prereg/buy-lead-m2.md"
_OUT = ROOT / "scripts" / ".cache" / "buy_lead_m2.json"
_SOURCE = ROOT / "scripts" / ".cache" / "selection_optimism.json"
EXIT_INPUT = 3

# 入力（12/7 の選択の記録）の前提（事前登録 §2）。凍結値は日中枠のジョブの argv から読む＝書き写さない
SOURCE_JOB = "measure:selection-optimism"
SOURCE_PREREG = "docs/prereg/selection-optimism.md"
SOURCE_HEAD = "dce817cd0457eead748d5a12f8ff97b7f8c3e02c"
SOURCE_DATE = "2026-12-07"

SHIFTS = (0, 1, 2)                       # 開始月のずらし（3 経路・事前登録 §2）
BASELINE = "C"                           # 合算（今の運用）
CANDIDATE_KEY = "B"                      # 時間順に選んだ M-2 の単独・上位 10 社
REPRO_TOL = 0.01                         # 照合の許容（期ごとの上位10社超過の差の絶対値・事前登録 §3）
_FLOAT_TOL = 1e-12                       # 「以下」「0 以上」を小数の丸め誤差で外さないための許容

# 表示名（`run_portfolio` の表示名は M-2* 前提なので、時間順に選んだ M-2 を渡した行は付け直す）
LABELS = {"C": "合算", "D4": "合算+業種上限4", "D3": "合算+業種上限3", "A": "M-6",
          "B": "M-2(時間順)", "A20": "M-6(20社)", "B20": "M-2(時間順・20社)"}
NOTE = ("時間順に選んだ M-2 は、12/7 の計測（#1155）が各 test 期 t に、t の 12 か月前までに答えが出そろった期だけで"
        "本番と同じ規則で選んだ設定を回し直したもの。ずらした経路では、その月より前で最も新しい選択の設定を使う"
        "（本番の月次の選び直しより最大 2 か月古い）。M-2* の行は選択の楽観を含む参考（#1380）")


class SourceMismatch(ValueError):
    """入力（12/7 の選択の記録）が事前登録の前提と食い違う（終了コード 2）。"""


class InputMissing(RuntimeError):
    """入力がそろわない（終了コード 3）。"""


# ── 入力（純関数）───────────────────────────────────────────────────────────────

def job_prereg_sha(argv: Sequence[str]) -> str:
    """日中枠のジョブの argv から `--prereg-sha` の値を読む。"""
    argv = list(argv)
    if "--prereg-sha" not in argv:
        raise ValueError(f"{SOURCE_JOB} の argv に --prereg-sha が無い")
    return argv[argv.index("--prereg-sha") + 1]


def check_source(src: dict, expected_sha: str) -> dict:
    """12/7 の記録が事前登録 §2 の前提を満たすか確かめ、使う部分を返す。食い違えば SourceMismatch。

    返り値: `{"choices": {t: 設定（base_params 込み）}, "chosen": {t: 候補の添字}, "series": {t: 上位10社超過},
    "head_sha", "computed_at", "prereg_sha256"}`。
    """
    problems = []
    if src.get("prereg_path") != SOURCE_PREREG:
        problems.append(f"prereg_path が {SOURCE_PREREG} でない（{src.get('prereg_path')}）")
    if src.get("prereg_sha256") != expected_sha:
        problems.append("prereg_sha256 が日中枠のジョブの凍結値と一致しない")
    if src.get("head_sha") != SOURCE_HEAD:
        problems.append(f"head_sha が {SOURCE_HEAD} でない（{src.get('head_sha')}）")
    if not str(src.get("computed_at") or "").startswith(SOURCE_DATE):
        problems.append(f"computed_at が {SOURCE_DATE} でない（{src.get('computed_at')}）")
    if src.get("smoke") is not False:
        problems.append("smoke が false でない")
    if (src.get("seeds") or {}).get("truncated") is not False:
        problems.append("seeds.truncated が false でない")
    base = (src.get("search") or {}).get("base_params")
    if not isinstance(base, dict):
        problems.append("search.base_params が無い")
    choices = src.get("choices") or {}
    if not choices:
        problems.append("choices が空")
    if any(not isinstance(c.get("params"), dict) for c in choices.values()):
        problems.append("params の無い choices がある")
    series = ((src.get("series") or {}).get("time_ordered") or {}).get("top_k_excess")
    if not series:
        problems.append("series.time_ordered.top_k_excess が無い")
    if problems:
        raise SourceMismatch(" / ".join(problems))
    return {"choices": {t: {**base, **c["params"]} for t, c in sorted(choices.items())},
            "chosen": {t: c.get("chosen") for t, c in sorted(choices.items())},
            "series": dict(series), "head_sha": src["head_sha"], "computed_at": src["computed_at"],
            "prereg_sha256": src["prereg_sha256"]}


def load_source(path: Path, expected_sha: str) -> dict:
    if not path.exists():
        raise SourceMismatch(f"{path} が無い")
    try:
        src = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise SourceMismatch(f"{path} が JSON として読めない: {e}") from None
    return check_source(src, expected_sha)


# ── 時間順に選んだ M-2 のつなぎ方（純関数）──────────────────────────────────────

def assign_choices(test_months: Sequence[str], choice_months: Sequence[str]) -> dict[str, str]:
    """各 test 月 m に、`t <= m` を満たす選択の時点 t のうち最も新しいものを当てる `{m: t}`。

    最初の選択より前の月は入れない（既定の設定で埋めない）。t の設定は t の 12 か月前までの答えだけで選ばれて
    いるので、m ≥ t の予測に後知恵は入らない。月は "YYYY-MM" なので文字列の大小が時間の前後と一致する。
    """
    ts = sorted(choice_months)
    out: dict[str, str] = {}
    for m in sorted(test_months):
        older = [t for t in ts if t <= m]
        if older:
            out[m] = older[-1]
    return out


def config_key(params: dict) -> str:
    """設定の同一性の鍵（同じ設定を経路の中で 2 回回さない）。"""
    return json.dumps(params, sort_keys=True, ensure_ascii=False)


def splice_by_month(assign: dict[str, str], preds_of_t: dict[str, dict]) -> dict:
    """`{(m, 社): 予測}`。m の予測は、m に当てた選択 t の設定の予測のうち、月が m の行だけ。"""
    out: dict = {}
    for t, preds in preds_of_t.items():
        months = {m for m, tt in assign.items() if tt == t}
        out.update({k: v for k, v in preds.items() if k[0] in months})
    return out


# ── 照合と判定（純関数）─────────────────────────────────────────────────────────

def reproduction_check(new: dict, old: dict, tol: float = REPRO_TOL) -> dict:
    """作り直した期別の上位10社超過 `new` を 12/7 の記録 `old` と突き合わせる（事前登録 §3）。

    期の集合が同じで、全期で差の絶対値が tol 以下なら通過。値が None の期は食い違いとして数える。
    """
    missing = sorted(set(old) ^ set(new))
    by_period = {}
    worst = 0.0
    ok = not missing
    for p in sorted(set(old) & set(new)):
        a, b = new[p], old[p]
        if a is None or b is None:
            by_period[p] = {"new": a, "old": b, "diff": None}
            ok = False
            continue
        d = abs(a - b)
        worst = max(worst, d)
        by_period[p] = {"new": round(a, 6), "old": b, "diff": round(d, 6)}
        if d > tol + _FLOAT_TOL:
            ok = False
    return {"passed": ok, "tol": tol, "max_abs_diff": round(worst, 6), "missing": missing, "by_period": by_period}


def decide(paths: dict) -> dict:
    """事前登録 §4 の判定。`paths` = {ずらし: run_portfolio の行 or None}。

    B を採るのは、(1) 全経路で B の最大下落が C 以下、(2) 経路の平均で B − C の TOPIX に対する年率の超過が 0 以上の
    とき。経路が 3 本そろわない・回せない経路がある・C か B に TOPIX の値が取れない区間がある・値が無いときは
    判定しない（`judged=False` と理由）。検定はしない（経路は独立な標本ではない）。
    """
    rule = {"baseline": BASELINE, "candidate": CANDIDATE_KEY, "shifts": list(SHIFTS),
            "max_drawdown": "B <= C on every path", "annual_excess_index": "mean(B - C) >= 0"}
    reasons = []
    if sorted(paths) != sorted(SHIFTS):
        reasons.append(f"経路が {sorted(paths)}（{list(SHIFTS)} で判定する）")
    for shift, rows in paths.items():
        if rows is None:
            reasons.append(f"経路 +{shift}: 構成を回せていない")
            continue
        for key in (BASELINE, CANDIDATE_KEY):
            s = (rows.get(key) or {}).get("summary") or {}
            if s.get("n_index_missing") or s.get("annual_excess_index") is None or s.get("max_drawdown") is None:
                reasons.append(f"経路 +{shift}・{key}: TOPIX に対する超過か最大下落が無い")
    if reasons:
        return {"judged": False, "decision": None, "reasons": reasons, "rule": rule}
    dd = {str(s): {"B": rows[CANDIDATE_KEY]["summary"]["max_drawdown"],
                   "C": rows[BASELINE]["summary"]["max_drawdown"]} for s, rows in sorted(paths.items())}
    diffs = {str(s): rows[CANDIDATE_KEY]["summary"]["annual_excess_index"]
             - rows[BASELINE]["summary"]["annual_excess_index"] for s, rows in sorted(paths.items())}
    dd_ok = all(v["B"] <= v["C"] + _FLOAT_TOL for v in dd.values())
    mean_diff = statistics.mean(diffs.values())
    ex_ok = mean_diff >= -_FLOAT_TOL
    return {"judged": True, "decision": CANDIDATE_KEY if dd_ok and ex_ok else BASELINE, "reasons": [],
            "rule": rule, "max_drawdown": dd, "dd_not_larger_on_every_path": dd_ok,
            "excess_index_diff": diffs, "excess_index_diff_mean": mean_diff, "excess_not_lower_on_mean": ex_ok}


def relabel(rows: dict | None) -> dict | None:
    """`run_portfolio` の行の表示名を、時間順に選んだ M-2 を渡した行の名前に付け直す。"""
    if rows is None:
        return None
    return {k: {**r, "label": LABELS.get(k, r.get("label"))} for k, r in rows.items()}


# ── 実行 ────────────────────────────────────────────────────────────────────────

def run(panel, db, src: dict, industry_of: dict) -> dict:
    """計測の本体。入力がそろわないときは InputMissing。"""
    import scripts.oof_portfolio_replay as op
    from plugins.macro_snapshots import shared_snapshot_cache
    from scripts.ensemble_base_bakeoff import _run_config
    from scripts.measure_selection_optimism import M6, PRODUCTION, TIME_ORDERED, TOP_K, compare
    from scripts.sell_mu_source_bakeoff import BASES, CANDIDATE, common_to_dicts

    runs: dict[int, dict] = {}
    s2: dict[int, tuple] = {}
    for shift in SHIFTS:
        label = "M-4(3基底・rank_ic_grid)" + (f"・開始 +{shift}か月" if shift else "")
        with op.shifted_min_train(shift):
            captured: dict = {}
            with op.capture_m6_args(captured):
                runs[shift] = _run_config(label, BASES, panel, db, weight_method="rank_ic_grid", keep_common=True)
            s2[shift] = op.s2_predictions(captured, runs[shift]["common"], runs[shift]["bases"])
    op.check_paths_disjoint({s: set(r["common"]) for s, r in runs.items()})
    all_yms = sorted({ym for r in runs.values() for ym in r["common"]})
    if not all_yms:
        raise InputMissing("M-4 の共通域に test 月が無い")
    index_bars = op.index_weekly_bars(op.load_index_daily(db, op.index_since(all_yms[0])))

    configs = src["choices"]
    paths: dict[int, dict] = {}
    reproduction = None
    with shared_snapshot_cache():
        for shift, run_ in runs.items():
            test_yms = sorted(run_["common"])
            assign = assign_choices(test_yms, list(configs))
            if not assign:
                raise InputMissing(f"経路 +{shift}: 選択の時点より後の test 月が無い")
            preds_by_key: dict[str, dict] = {}
            for key in sorted({config_key(configs[t]) for t in set(assign.values())}):
                preds, _oof, info = op.predictions_with_params(panel, db, test_yms, json.loads(key))
                if preds is None:
                    raise InputMissing(f"経路 +{shift}: 時間順に選んだ M-2 の設定が回せない（{info}）")
                preds_by_key[key] = preds
                print(f"[buy_lead] 経路 +{shift}: 設定 {len(preds_by_key)} 件目を回した", flush=True)
            time_ordered = splice_by_month(assign, {t: preds_by_key[config_key(configs[t])]
                                                    for t in set(assign.values())})
            prod, prod_info = op.production_predictions(panel, db, test_yms)
            if prod is None:
                raise InputMissing(f"経路 +{shift}: 本番の設定の M-2 が出せない（{prod_info}）")
            preds_m4, y = common_to_dicts(run_["common"], run_["bases"])
            sell_keys, fallback = op.s2_sell_keys(s2[shift][0], preds_m4[CANDIDATE])
            rows, why = op.run_portfolio(run_["common"], run_["bases"], panel[0], db, time_ordered,
                                         op.SELL_S2_SOURCE, op.DEFAULT_COST_BPS, industry_of, index_bars,
                                         sell_keys=sell_keys)
            prod_same = {k: v for k, v in prod.items() if k[0] in assign}
            ref_rows, ref_why = op.run_portfolio(run_["common"], run_["bases"], panel[0], db, prod_same,
                                                 op.SELL_S2_SOURCE, op.DEFAULT_COST_BPS, industry_of, index_bars,
                                                 sell_keys=sell_keys)
            paths[shift] = {"test_months": test_yms, "assign": assign, "rows": relabel(rows), "reason": why,
                            "reference_m2_star": ref_rows, "reference_reason": ref_why,
                            "production": prod_info, "sell_fallback_periods": fallback}
            if shift == 0:
                order = {ym: [ec for ec, _yh, _y in rs] for ym, rs in run_["common"].items()}
                periods = sorted(set(configs) & set(order))
                model_preds = {M6: preds_m4[M6], PRODUCTION: {k: v for k, v in prod.items() if k in y},
                               TIME_ORDERED: time_ordered}
                scores, n_rows = compare(model_preds, y, order, periods)
                new = (scores[TIME_ORDERED].get("top_k_excess_return_by_period") or {}).get(str(TOP_K)) or {}
                reproduction = {**reproduction_check(new, src["series"]), "n_rows_by_period": n_rows}
    decision = decide({s: p["rows"] for s, p in paths.items()})
    if not (reproduction or {}).get("passed"):
        # 照合が通らない＝作り直した M-2 が 12/7 の記録と別物。判定を出さない（事前登録 §4 の 1）
        decision = {"judged": False, "decision": None, "reasons": ["照合が通らない（測定不能）"],
                    "rule": decision["rule"]}
    return {"paths": paths, "reproduction": reproduction, "prereg_decision": decision}


def _pct(v) -> str:
    return f"{v * 100:+.2f}%" if isinstance(v, (int, float)) else "n/a"


def _print(rep: dict) -> None:
    print(f"\n=== 合算と M-2 単独（時間順に選んだ M-2）の運用再現（#1380）===\n注意: {NOTE}", flush=True)
    for shift, p in rep["paths"].items():
        months = p["test_months"]
        print(f"  経路 +{shift}か月（test 月 {min(p['assign'])}〜{months[-1]}）", flush=True)
        for name, rows in (("判定", p["rows"]), ("参考 M-2*", p["reference_m2_star"])):
            if rows is None:
                print(f"    {name}: 回せない（{p['reason'] if name == '判定' else p['reference_reason']}）", flush=True)
                continue
            for key in ("C", "B", "A", "B20"):
                s = rows[key]["summary"]
                dd = f"{s['max_drawdown'] * 100:.2f}%" if s.get("max_drawdown") is not None else "n/a"
                print(f"    {name:<9}{key + ' ' + rows[key]['label']:<18}対TOPIX {_pct(s.get('annual_excess_index')):>9}"
                      f"  最大下落 {dd:>7}", flush=True)
    r = rep["reproduction"] or {}
    print(f"照合（経路 +0 か月・12/7 の記録）: {'通過' if r.get('passed') else '通らない'}"
          f"（差の最大 {r.get('max_abs_diff')}・許容 {REPRO_TOL}・期の食い違い {r.get('missing')}）", flush=True)
    d = rep["prereg_decision"]
    if not d["judged"]:
        print(f"判定（事前登録 §4）: 判定しない — {' / '.join(d['reasons'])}", flush=True)
        return
    print(f"  全経路で B の最大下落が C 以下={d['dd_not_larger_on_every_path']}・B − C の対TOPIX の平均"
          f" {_pct(d['excess_index_diff_mean'])}", flush=True)
    print(f"判定（事前登録 §4）: {d['decision']}"
          + ("（M-2 単独を採る候補・切り替えるかは利用者が決める）" if d["decision"] == CANDIDATE_KEY else "（今のまま）"),
          flush=True)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m scripts.measure_buy_lead_m2",
                                 description="合算と M-2 単独を、時間順に選んだ M-2 の運用再現で比べる（#1380）")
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
        print(f"[buy_lead] NG: 事前登録は {PREREG}（受け取った値: {args.prereg}）", file=sys.stderr)
        return prereg.EXIT_MISMATCH
    from scripts.run_daytime import JOBS
    try:
        src = load_source(Path(args.source), job_prereg_sha(JOBS[SOURCE_JOB].argv))
    except SourceMismatch as e:
        print(f"[buy_lead] NG: 12/7 の記録が事前登録の前提と食い違う: {e}", file=sys.stderr)
        return prereg.EXIT_MISMATCH

    from database import SessionLocal
    from scripts._cache import set_refresh
    from scripts.ensemble_base_bakeoff import _load_panel

    set_refresh(args.refresh_cache)
    panel = _load_panel(args)
    # 業種は今の値（ADR-0078 の計測と同じ）。参考の D4・D3 の行にだけ効く
    industry_of = {ec: (getattr(c, "industry", None) or None) for ec, c in panel[2].items()}
    db = SessionLocal()
    try:
        try:
            rep = run(panel, db, src, industry_of)
        except InputMissing as e:
            print(f"[buy_lead] NG: {e}", file=sys.stderr)
            return EXIT_INPUT
    finally:
        db.close()
    if args.smoke:
        rep["prereg_decision"] = {"judged": False, "decision": None, "reasons": ["--smoke（動作確認）は判定しない"],
                                  "rule": rep["prereg_decision"]["rule"]}
    _print(rep)

    payload = {
        **stamp,
        "computed_at": datetime.now(timezone.utc).isoformat(),
        "smoke": args.smoke,
        "caveats": [NOTE],
        "source": {k: src[k] for k in ("head_sha", "computed_at", "prereg_sha256", "chosen")},
        "rule": {"shifts": list(SHIFTS), "baseline": BASELINE, "candidate": CANDIDATE_KEY, "repro_tol": REPRO_TOL},
        **rep,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"\nwrote {out}", flush=True)
    if args.smoke:
        return 0
    if not (rep["reproduction"] or {}).get("passed"):
        print("[buy_lead] NG: 照合が通らない＝測定不能（判定しない・事前登録 §4）", file=sys.stderr)
        return prereg.EXIT_MISMATCH
    if not rep["prereg_decision"]["judged"]:
        return EXIT_INPUT
    return 0


if __name__ == "__main__":
    sys.exit(main())
