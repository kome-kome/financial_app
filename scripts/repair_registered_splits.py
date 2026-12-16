"""公式が行を返さない社の、登録した分割より前の株価を分割後の単位へ直す（#1254）。

## なぜ要るか

J-Quants は東証の銘柄しか返さない。札証・福証だけに上場する社が分割しても公式の `AdjFactor` は来ず、
Yahoo も分割を持っていなければ過去の株価を直さない（実例 9027: `events=split` が空で、2026-09-28 の 5,490 円の
翌日が 1,345 円のまま）。既存の修復はどれも「公式か Yahoo が正しい値を持っている」ことが前提なので届かない:

- `repair_splits_from_jquants`: 公式のバーと突き合わせて直す＝公式が無い
- `collector.py --repair-price-breaks`・`repair_scale_mixture`: Yahoo で取り直す＝同じ未調整の値が返る

ここは、会社の発表で確かめて登録した比（`corporate_actions.REGISTERED_SPLITS`）だけを根拠に、権利落ち日より
前の行を換算する。**登録に無い社は直さない**（株価の段差だけでは本物の暴落と見分けられない）。
DB の株価の段差が権利落ち日より前にずれている社（Yahoo が権利落ち日の直前の数日だけを調整して返した・実例 4250）は、
段差の日を `corporate_actions.REGISTERED_SPLIT_PRICE_STEPS` へ登録し、その日を境目にする（#1451）。登録が無いまま
ずれた段差が見つかれば拒否する。

## 直すもの

- 日次: 終値 × 係数・出来高 ÷ 係数（1:4 なら 0.25 と 4 倍）
- 週次: 週の最後の営業日が権利落ち日より前の週を、同じ向きに直す（売買代金は変わらない）。権利落ち日をまたぐ
  週は終値が既に分割後なので、出来高だけを日次から集計し直す（日次が保持窓の外なら、その週はそのまま）

直した後に、その社の `financial_records` の市場データを期末近傍の週次株価で書き直す。**F（分割補正係数）は
ここでは入れない**——株価が直ったことを台帳が見て、次の夜間の作り直しで入る。

## 2 回掛けない

前後の週次の比が 1 に近ければ「処理済み」で何もしない（台帳が F を入れてよいかを見る判定と同じ関数）。
権利落ち日より前の行の途中にも同じ大きさの段差があれば、一部だけ直っている・取り直しで混ざったなどで
一律の換算ができないので、拒否する。

## ドライランと適用は同じ手順を通る

1 つのトランザクションの中で直し、直した結果を判定し直してから、ドライランなら巻き戻す。`--apply` は確定の前に
**変更前の行を `.logs/registered_splits_<日時>.json` へ控える**（戻すときの正本）。確定の後に週次キャッシュの
世代印を進める（過去の週の値だけが変わるので、差分ロードの指紋では見えない・ADR-0036）。

バッチの走っていない時間に、夜間（17:20）より前に回す＝その晩に F が入る。

実行

    python -m scripts.repair_registered_splits            # ドライラン（直して判定→巻き戻す）
    python -m scripts.repair_registered_splits --apply    # 控える→確定
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sqlalchemy import text as sqla_text   # noqa: E402

import corporate_actions as C   # noqa: E402
import database as D   # noqa: E402
import weekly_price_cache   # noqa: E402
from database import guard_local_target   # noqa: E402  唯一の定義は database（#872）
from collector_prices import update_market_data_from_history   # noqa: E402
from collector_utils import force_utf8_stdout   # noqa: E402

PENDING, DONE, REFUSED = "pending", "done", "refused"
STATUS_LABEL = {PENDING: "未処理", DONE: "処理済み", REFUSED: "拒否"}
BACKUP_DIR = ROOT / ".logs"

_DAILY = "SELECT trade_date, close, volume FROM stock_price_daily WHERE edinet_code = :ec"
_WEEKLY = ("SELECT week_start, trade_date, close_last, volume_sum, turnover_sum, n_days "
           "FROM stock_price_weekly WHERE edinet_code = :ec")


def _rows(db, sql: str, **params) -> list:
    return [dict(r._mapping) for r in db.execute(sqla_text(sql), params)]


has_same_size_step = C.has_same_size_step   # 唯一の定義は台帳（株価の単位の判定と共有・#1451）


def judge(db, ec: str, ex_date: str, factor: float) -> tuple:
    """`(状態, 説明)`。直すのは PENDING だけ。"""
    why, before, after = C.registered_split_price_state(db, ec, ex_date, factor)
    boundary = C.registered_price_step(ec, ex_date)
    at = (f"権利落ち日の前後の週次終値 {before} → {after}" if boundary == ex_date
          else f"株価の段差の日 {boundary}（権利落ち日 {ex_date} とは別に登録）の前後の週次終値 {before} → {after}")
    if why == "no_price":
        return REFUSED, f"{at}（前後どちらかの株価が無い）"
    if why == "step_off_ex_date":
        return REFUSED, (f"{at}（その前の {C.PRICE_STEP_LOOKBACK_WEEKS} 週に同じ大きさの段差がある＝段差が権利落ち日と"
                         "ずれている。株価の履歴で段差の日を確かめ、corporate_actions.REGISTERED_SPLIT_PRICE_STEPS へ"
                         "登録してから回す・#1451）")
    if why is None:
        return DONE, at
    for table, rows, col in (
            ("日次", _rows(db, _DAILY + " AND trade_date < :ex ORDER BY trade_date", ec=ec, ex=boundary), "close"),
            ("週次", _rows(db, _WEEKLY + " AND trade_date < :ex ORDER BY week_start", ec=ec, ex=boundary), "close_last")):
        accepted = C.registered_accepted_moves(ec, ex_date)   # 本物の値動きと確かめた行は除く（#1451）
        if has_same_size_step([r[col] for r in rows if str(r["trade_date"])[:10] not in accepted], factor):
            return REFUSED, f"{at}（{table}の境目より前にも同じ大きさの段差がある＝単位が混ざっている）"
    return PENDING, at


def execute(db, ec: str, ex_date: str, factor: float) -> dict:
    """境目（`C.registered_price_step`・ふつうは権利落ち日）より前の行を換算する（**確定しない**）。"""
    ex_date = C.registered_price_step(ec, ex_date)
    params = {"ec": ec, "ex": ex_date, "f": factor}
    n_daily = db.execute(sqla_text(
        "UPDATE stock_price_daily SET close = close * :f, volume = volume / :f "
        "WHERE edinet_code = :ec AND trade_date < :ex"), params).rowcount
    n_weekly = db.execute(sqla_text(
        "UPDATE stock_price_weekly SET close_last = close_last * :f, volume_sum = volume_sum / :f "
        "WHERE edinet_code = :ec AND trade_date < :ex"), params).rowcount
    out = {"daily": n_daily, "weekly": n_weekly, "crossing_week": None}

    ws = D.iso_week_start(ex_date)
    crossing = _rows(db, _WEEKLY + " AND week_start = :ws AND trade_date >= :ex", ec=ec, ws=ws, ex=ex_date)
    if crossing and ws < ex_date:
        days = _rows(db, _DAILY + " AND trade_date >= :ws AND trade_date <= :last",
                     ec=ec, ws=ws, last=crossing[0]["trade_date"])
        if len(days) == crossing[0]["n_days"]:
            D._recompute_weeks_from_daily(db, [{"edinet_code": ec, "trade_date": ex_date}])
            out["crossing_week"] = f"{ws} を日次から集計し直した"
        else:
            out["crossing_week"] = f"{ws} は日次がそろわないのでそのまま（出来高だけが分割前の単位を含む）"
    return out


def run(db, *, apply: bool = False, backup_dir: Path = BACKUP_DIR) -> dict:
    guard_local_target()
    rep: dict = {"apply": apply, "applied": False, "items": [], "backup": None}
    backup: dict = {}
    try:
        for ec, splits in C.REGISTERED_SPLITS.items():
            before = {"daily": _rows(db, _DAILY + " ORDER BY trade_date", ec=ec),
                      "weekly": _rows(db, _WEEKLY + " ORDER BY week_start", ec=ec)}
            # 古い分割から順に直す（新しい方の判定が、直した後の行を見るように）
            for ex_date, factor, reason in sorted(splits):
                status, detail = judge(db, ec, ex_date, factor)
                item = {"edinet_code": ec, "ex_date": ex_date, "factor": factor, "reason": reason,
                        "status": status, "detail": detail}
                rep["items"].append(item)
                if status != PENDING:
                    continue
                item["executed"] = execute(db, ec, ex_date, factor)
                after, item["after"] = judge(db, ec, ex_date, factor)
                if after != DONE:
                    raise RuntimeError(f"{ec} {ex_date}: 直した後も単位がそろわない（{item['after']}）")
                backup[ec] = before
        if not apply or not backup:
            db.rollback()
            return rep
        backup_dir.mkdir(parents=True, exist_ok=True)
        path = backup_dir / f"registered_splits_{datetime.now():%Y%m%d_%H%M%S}.json"
        path.write_text(json.dumps(backup, ensure_ascii=False), encoding="utf-8")
        rep["backup"] = str(path)
        db.commit()
    except Exception:
        db.rollback()
        raise
    rep["applied"] = True
    ecs = sorted(backup)
    rep["generation"] = weekly_price_cache.bump_generation_safely(
        db, f"repair-registered-splits (#1254): {', '.join(ecs)}")
    rep["market_updated"] = update_market_data_from_history(db, point_in_time=True, only=ecs)
    return rep


def print_report(rep: dict) -> None:
    for it in rep["items"]:
        print(f"[{STATUS_LABEL[it['status']]}] {it['edinet_code']} 権利落ち {it['ex_date']}"
              f" 株価 ×{it['factor']:g}（{it['reason']}）\n    {it['detail']}")
        if it.get("executed"):
            e = it["executed"]
            print(f"    直した行: 日次 {e['daily']}・週次 {e['weekly']}／またぐ週: {e['crossing_week'] or 'なし'}\n"
                  f"    直した後: {it['after']}")
    if rep["applied"]:
        print(f"\n確定しました。変更前の行の控え: {rep['backup']}\n"
              f"週次キャッシュの世代印: {rep['generation'] or '進められなかった（手で bump_generation を 1 回呼ぶ）'}\n"
              f"financial_records: {rep['market_updated']} レコードを更新。F は次の夜間で入ります")
    elif any(it["status"] == PENDING for it in rep["items"]):
        print("\nドライラン: 上の修正は巻き戻しました（DB は元のまま）。--apply で確定します")
    else:
        print("\n直すものはありません（何も書いていない）")


def main() -> int:
    force_utf8_stdout()
    ap = argparse.ArgumentParser(description="公式が行を返さない社の、登録した分割より前の株価を直す（#1254）")
    ap.add_argument("--apply", action="store_true", help="確定する（既定はドライラン＝必ず巻き戻す）")
    args = ap.parse_args()
    db = D.SessionLocal()
    try:
        rep = run(db, apply=args.apply)
    finally:
        db.close()
    print_report(rep)
    return 2 if any(it["status"] == REFUSED for it in rep["items"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
