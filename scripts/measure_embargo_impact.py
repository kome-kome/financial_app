"""#363/ADR-0014 の purge/embargo が OOF rank-IC に与える影響を honest 比較する検証スクリプト。

embargo_months=0（従来＝52週先ラベルの前方リーク込み）と =12（purge 済み・honest）で
M-1・M-2・M-4 の execute() を回し、`oof_backtest` の rank-IC / long-short spread / hit-rate を
before/after で並べる。#375 の follow-up。

**差し替えるのは embargo だけで、読み込みも設定も本番のまま**。以前は Supabase の転送量を避けるため `load_data` を
手元のキャッシュで差し替えていたが、本番の引数が増えた（#446）のに追随できず、全条件が TypeError のまま exit 0 で
終わっていた。正本はローカルの DB（ADR-0038）なので、差し替えはもう要らない。

守ること:
- **`shared_snapshot_cache` は embargo ごとに開き直す**。M-1 は CV の結果も使い回し、その鍵に embargo が入って
  いない。またいで使うと、embargo=12 の欄に embargo=0 の値が並びうる（エラーは出ず、差 0 に見える）
- **1 条件でも失敗したら exit 1**。残りの条件は最後まで回し、表に ERROR と理由を出す

M-1 の fold 数は週次株価・財務の履歴の長さで決まる（マクロ系列の欠けで落ちる行は無い・ADR-0016 の追試・#411）。

実行: `python -m scripts.measure_embargo_impact`（`-m` 必須）。本番書込なし。
見出しは ASCII のみ（Windows cp932 リダイレクト対策）。
"""
from __future__ import annotations

import argparse
import sys
from contextlib import contextmanager
from typing import Optional, Sequence

import database
from database import SessionLocal, tuning_dry_run, tuning_objective_only
from plugins import get_plugin
from plugins.utils import coerce_params
import plugins.macro_ensemble as m4mod
import plugins.macro_gbdt as m2mod
import plugins.macro_risk_return as m1mod
import plugins.macro_snapshots as ms

# 3モデルとも、登録されている既定の設定で測る（既定の中身はここに書き写さない）。
MODELS = {"M-1": "macro_risk_return", "M-2": "macro_gbdt", "M-4": "macro_ensemble"}
LABELS = {"M-1": "M-1 (default)", "M-2": "M-2 (default)", "M-4": "M-4 (stack, every base at its default)"}
EMBARGOS = (0, 12)
METRICS = ("ic_mean", "ic_std", "ic_n", "ls", "hit", "n_periods", "n_oof")


@contextmanager
def _embargo(months: int):
    """3モデルの CV が空ける月数を、このブロックの間だけ替える（CV は呼ばれるたびにモジュールの値を読む）。"""
    mods = (m1mod, m2mod, m4mod)
    saved = [m.LABEL_HORIZON_MONTHS for m in mods]
    for m in mods:
        m.LABEL_HORIZON_MONTHS = months
    try:
        yield
    finally:
        for m, v in zip(mods, saved):
            m.LABEL_HORIZON_MONTHS = v


def _run(db) -> dict:
    results: dict = {}
    for emb in EMBARGOS:
        with _embargo(emb), ms.shared_snapshot_cache(), tuning_objective_only(), tuning_dry_run():
            for short, name in MODELS.items():
                p = get_plugin(name)
                try:
                    res = p.execute(coerce_params(p.params_schema(), {}), db)
                    oof = res.get("oof_backtest") or {}
                    ric = oof.get("rank_ic", {})
                    results[(short, emb)] = {
                        "ic_mean": ric.get("mean"), "ic_std": ric.get("std"), "ic_n": ric.get("n"),
                        "ls": oof.get("long_short_spread"), "hit": oof.get("hit_rate"),
                        "n_periods": oof.get("n_periods"), "n_oof": oof.get("n_oof_samples"),
                    }
                    base_oof = res.get("base_oof_backtest") or {}
                except Exception as e:  # noqa: BLE001 — 1条件の失敗で残りを止めない（最後に exit 1）
                    db.rollback()
                    results[(short, emb)] = {"error": f"{type(e).__name__}: {e}"}
                    base_oof = {}
                print(f"[{short} embargo={emb:>2}] {results[(short, emb)]}", flush=True)
                # M-4 は共通 (ym,ec) 域に制限した基底の OOF も出す（apples-to-apples 判定・ADR-0015）
                for bname, bbt in base_oof.items():
                    bric = bbt.get("rank_ic", {})
                    print(f"    base-on-common {bname}: ic_mean={bric.get('mean')} "
                          f"ls={bbt.get('long_short_spread')} n_oof={bbt.get('n_oof_samples')}",
                          flush=True)
    return results


def _fmt(x) -> str:
    return "None" if x is None else (f"{x:+.4f}" if isinstance(x, float) else str(x))


def _report(results: dict) -> None:
    print("\n================ #375 HONEST COMPARISON (embargo 0 -> 12) ================")
    hdr = f"{'model':5} {'metric':10} {'embargo=0':>12} {'embargo=12':>12} {'delta':>12}"
    print(hdr)
    print("-" * len(hdr))
    for short in MODELS:
        print(f"# {LABELS[short]}")
        r0, r12 = results[(short, 0)], results[(short, 12)]
        if "error" in r0 or "error" in r12:
            print(f"{short:5} ERROR e0={r0.get('error')} e12={r12.get('error')}")
            continue
        for m in METRICS:
            v0, v12 = r0.get(m), r12.get(m)
            d = (v12 - v0) if isinstance(v0, (int, float)) and isinstance(v12, (int, float)) else None
            print(f"{short:5} {m:10} {_fmt(v0):>12} {_fmt(v12):>12} {_fmt(d):>12}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    argparse.ArgumentParser(
        description="#363/ADR-0014 embargo の OOF rank-IC 影響を honest 比較").parse_args(argv)
    print(f"is_local={database._is_local}", flush=True)
    db = SessionLocal()
    try:
        results = _run(db)
    finally:
        db.close()
    _report(results)
    failed = [f"{short} embargo={emb}" for (short, emb), r in results.items() if "error" in r]
    if failed:
        print(f"FAILED: {', '.join(failed)}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
