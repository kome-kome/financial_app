"""本番予測の月次の写し（#1005・親 #1001）。

`*_scores`（μ̂）と `regression_results`（gap_ratio）は全置換・最新だけで、過去の予測が残らない。
「予測が通用しなくなった」を直接確かめる唯一の方法は、**固定した予測と 52 週後の実現値を突き合わせる
本当の OOS** なので、月に1回その時点の予測を `prediction_snapshots` へ写して積む。TOPIX の入替に
限らず、どのレジーム変化でも同じ材料になる。

## 守ること

- **写すだけ**。新しい推定はしない（ADR-0061 決定1）。読む入口は画面の側と共有する
  （μ̂ はおすすめ銘柄と同じ `read_producer_scores`、gap は各社の最新年度の `financial_metrics.gap_ratio`、
  売り専用の候補 S2 は売りランキングと同じ `get_sell_quantile_scores`・#1208）——別の読み方を書くと、
  写した値が画面の値とずれる。S2 は M-6 と断面の
  日付がそろう夜だけ写す（売りの並びが M-6 へ倒す断面は写さない）。**単純な基準線だけは保存表が無いので、写す夜に
  M-6 と同じ入力から点を作る**（`_read_baseline`・#1430。学習はしない）。M-1 は保存表を持たず読むたびに `macro_beta` から計算するので、
  同じ入口で写すしかない。
- **源ごとに、当月分が無いときだけ書く**。定常では「月初の最初の夜間」と同じで、その夜に失敗しても
  翌晩に取り直せる。同じ月の 2 回目は書かない（追記のみ・更新も削除もしない）。
- **空の源は書かずに失敗として返す**。`get_producer_scores` は例外を空の dict にするので、
  空を「予測が無い月」として黙って通すと全件失敗が隠れる。社の行があるのに予測の値（μ̂ / gap）が
  全部空のときも同じ——M-1 は当日のマクロ値（`plugins.utils.current_macro_snapshot`）を渡さないと
  r_macro しか返さない（#1005 の初回で 3,839 行が μ̂ 無しで書かれた）。
  **例外は S2 だけ**（`EMPTY_IS_NORMAL`）: 予測が全社同値の夜は表が空で全置換される（#1204）ので、空は失敗にせず
  見送って翌晩また試す。watchdog の監視（`WATCHED_SOURCES`）にも入れない。見送りは毎晩 WARNING で残す。
- **行はローカル正本だけに積む**。接続先がローカルでなければ書かない（本番の断面へ写さない）。

実行（今月分を手で写す。夜間バッチ `nightly_scores.py` も最後に同じ関数を呼ぶ）:
    python -m prediction_snapshots [--dry-run]
"""
from __future__ import annotations

import argparse
import logging
import math
import statistics
import sys
from datetime import date, datetime
from typing import Callable, Optional, Sequence

logger = logging.getLogger("prediction_snapshots")

# 写す源。永続化している全ての mu_source と sector_ols の gap と売り専用の候補 S2 と単純な基準線。macro_ensemble（M-4）は退役
# （#570・ADR-0044）で 2026-08 から更新されないので写さない。
MU_SOURCES: tuple = ("macro_enet", "macro_gbdt", "macro_dlm", "macro_risk_return")
# μ̂ を保存する producer（`database._PRODUCER_SCORE_MODELS`）のうち、写さないもの。
# - macro_ensemble: M-4 は退役（hidden・ADR-0044）
# - macro_transformer: M-7 は比較用（#1316 の判定は据え置き・ADR-0079）。#1342 で月次の作り直し（毎月1日・WSL2）は
#   付いたが、写す条件は「昇格して暦が付いたら」（#1316）のまま＝昇格していないので写さない。写すと決めたら MU_SOURCES へ移す
NOT_SNAPSHOT_PRODUCERS: tuple = ("macro_ensemble", "macro_transformer")
GAP_SOURCE = "sector_ols"
# 売り専用の候補 S2（#1158 で採用・#1202 で M-6 と同じ夜に `sell_quantile_scores` へ保存・#1208 で写す）。値は 52 週先
# リターンの下側 20% 点（q20）で平均ではないが、行の `mu` 列に入れる（列を足さない＝表の移行が要らない。源の名前で
# 区別する）。名前は売りの並びのキー `plugins.sell_ranking.SELL_KEY_S2` と同じ——ここは起動時に plugins を読まない
# ので写して、`tests/test_prediction_snapshots.py` が一致を照合する。
S2_SOURCE = "sell_quantile"
S2_BASE = "macro_enet"           # S2 を同じパネルで解く M-6。断面の日付がこれと違う S2 は写さない
# 単純な基準線（配当利回り・PBR の低さ・益利回りの順位の平均・#1430）。買いの 2 本を年 1 回比べる相手で
# （ADR-0086・docs/prereg/incumbent-check.md）、予測ではないが点を `mu` 列に入れる（S2 と同じく列を足さない）。
BASELINE_SOURCE = "simple_baseline"
BASELINE_BASE = "macro_enet"     # 点を付ける社と入力の行は M-6 にそろえる
SOURCES: tuple = MU_SOURCES + (GAP_SOURCE, S2_SOURCE, BASELINE_SOURCE)
# 前進を watchdog が見る源（`batch_freshness._prediction_snapshots_at`）。**S2 は入れない**——S2 の表は予測が全社同値の
# 夜に空で全置換される（#1204・売りの並びは M-6 へ倒す）ので、空の月は「写しが無い」が正しい状態。入れると、
# 仕様どおりの空の月に起票される（ユーザー判断・2026-11-14・#1208）。S2 の本当の失敗（M-6 と断面の日付が違う・
# 読めない）は夜間の非ゼロ終了（`prediction_snapshots:sell_quantile`）で現れる。
WATCHED_SOURCES: tuple = MU_SOURCES + (GAP_SOURCE, BASELINE_SOURCE)
# 空でも失敗にしない源（上と同じ理由）。当月分は無いままなので、翌晩また試す。
EMPTY_IS_NORMAL: tuple = (S2_SOURCE,)

# 単純な基準線の指標（M-6 の入力の列の名前・向き）。向きは「+1＝大きいほど割安」。列 `per` の中身は益利回り E/P
# （`macro_snapshots.FIN_EARNINGS_YIELD`・名前だけ per のまま）なので +1。
# 定義は計測の `scripts/simple_baseline_gate.py`（`INDICATORS`・`baseline_scores`）と同じ。本番のコードは scripts/ を
# import しないので書き直し、`tests/test_prediction_snapshots.py` が一致を照合する。
BASELINE_INDICATORS: tuple = (("div_yield", +1), ("pbr", -1), ("per", +1))
# M-6 の社のうち、3 指標を読めない社がこの割合を超えたら写さずに失敗とする（超えなければ除いて写す）。M-6 は財務が
# 1 つでも空欄の社を予測しないので、同じ夜に読めば 0 社のはず。少しの欠けで 1 か月分を失うほうが損なので 0 にはしない。
BASELINE_MAX_MISSING = 0.01

STATUS_WROTE = "wrote"
STATUS_EXISTS = "exists"        # 当月分が既にある（書かない・正常）
STATUS_SKIPPED = "skipped"      # 空でよい源が空（書かない・正常・翌晩また試す）
STATUS_EMPTY = "empty"          # 源が空（書かない・失敗）
STATUS_ERROR = "error"          # 読めない・行数が合わない（書かない・失敗）
STATUS_NOT_LOCAL = "not_local"  # 接続先がローカルでない（書かない・正常）
FAILED_STATUSES = (STATUS_EMPTY, STATUS_ERROR)


class SnapshotError(RuntimeError):
    """写したはずの行数が DB と合わない。"""


def jst_today(now: Optional[datetime] = None) -> date:
    """写した日（JST）。夜間バッチは JST 17:20 起動なので UTC の日付とは別の日になりうる。"""
    from collector_utils import JST

    return (now or datetime.now(JST)).astimezone(JST).date()


def _num(value) -> Optional[float]:
    if value is None:
        return None
    v = float(value)
    return v if math.isfinite(v) else None


def _read_mu(db, source: str) -> list:
    from database import get_producer_asof
    from plugins import get_plugin
    from plugins.utils import current_macro_snapshot

    plugin = get_plugin(source)
    if plugin is None:
        raise ValueError(f"プラグイン '{source}' が見つからない")
    # 当日のマクロ値を渡す（おすすめ銘柄と同じ）。渡さないと M-1 は r_macro しか返さず
    # μ̂ が全行で空になる（#1005 の初回で実際に起きた）。
    scores = plugin.read_producer_scores(db, current_macro_snapshot(db)) or {}
    asof = (get_producer_asof(db, source) or {}).get("snapshot_date")
    return [{"edinet_code": ec, "mu": _num(rec.get("mu")), "r1_prime": _num(rec.get("r1_prime")),
             "gap_ratio": None, "data_asof": asof}
            for ec, rec in sorted(scores.items())]


def _read_gap(db) -> list:
    """各社の最新年度の gap_ratio（`sell_ranking` / `recommend` と同じ `latest_year_subq`）。

    同じ年度に通期行が 2 本ある社（決算期変更）は期末の新しい方を採る（主キーを社で一意にする）。
    """
    from database import FinancialMetric, latest_year_subq

    subq = latest_year_subq(db, FinancialMetric)
    q = (db.query(FinancialMetric.edinet_code, FinancialMetric.gap_ratio, FinancialMetric.period_end)
         .join(subq, (FinancialMetric.edinet_code == subq.c.edinet_code)
               & (FinancialMetric.year == subq.c.max_year)
                 & (FinancialMetric.period_end == subq.c.max_period_end))
         .filter(FinancialMetric.gap_ratio.isnot(None)))
    best: dict = {}
    for ec, gap, period_end in q:
        if ec not in best or (period_end is not None and (best[ec][1] is None or period_end > best[ec][1])):
            best[ec] = (gap, period_end)
    return [{"edinet_code": ec, "mu": None, "r1_prime": None, "gap_ratio": _num(gap),
             "data_asof": period_end.isoformat() if period_end else None}
            for ec, (gap, period_end) in sorted(best.items())]


def _read_s2(db) -> list:
    """S2 の予測（売りの並びと同じ入口 `database.get_sell_quantile_scores`・#1208）。q20 を `mu` に入れて返す。

    表が空なら空を返す（予測が全社同値の夜は空で全置換される・#1204。`snapshot_month` は失敗にせず
    見送り、翌晩また試す＝`EMPTY_IS_NORMAL`）。断面の日付が M-6 の代表 as-of と
    違う（S2 だけ古い）か、M-6 の as-of が無いときは写さずに失敗とする——売りの並びはその断面では S2 を使わず
    M-6 へ倒す（`sell_ranking.choose_sell_keys` と同じ条件）ので、写すと本番が使わなかった並びが残る。
    """
    from database import get_producer_asof, get_sell_quantile_scores

    s2 = get_sell_quantile_scores(db)
    q20 = s2.get("q20") or {}
    if not q20:
        return []
    asof = s2.get("snapshot_date")
    base = (get_producer_asof(db, S2_BASE) or {}).get("snapshot_date")
    if not base or asof != base:
        raise ValueError(f"S2 の断面の日付（{asof}）が M-6 の as-of（{base}）と違う"
                         "（S2 だけ古い・売りの並びは M-6 へ倒す断面なので写さない）")
    return [{"edinet_code": ec, "mu": _num(v), "r1_prime": None, "gap_ratio": None, "data_asof": asof}
            for ec, v in sorted(q20.items())]


def baseline_points(values: dict) -> dict:
    """単純な基準線の点 `{社: 点}`（高いほど割安・0〜1）。`values` は `{社: (配当利回り, PBR, 益利回り)}`。

    指標ごとに渡された社の中での順位（同値は平均順位）を社数で割り、同じ重みで平均する。PBR が 0 以下（債務超過）の
    社は最も割高の側に置く。`simple_baseline_gate.baseline_scores` の 1 期ぶんと同じ値になる。
    """
    from plugins.macro_snapshots import _avg_ranks

    ecs = sorted(values)
    if not ecs:
        return {}
    ranks = []
    for j, (col, sign) in enumerate(BASELINE_INDICATORS):
        ranks.append(_avg_ranks([
            float("-inf") if col == "pbr" and not values[ec][j] > 0 else sign * values[ec][j] for ec in ecs]))
    return {ec: statistics.mean(r[k] for r in ranks) / len(ecs) for k, ec in enumerate(ecs)}


def _read_baseline(db) -> list:
    """単純な基準線の点を、M-6 が予測を出した社の中で付ける（#1430）。点を `mu` に入れて返す。

    社ごとの財務の行は、M-6 の現断面（`build_snapshots` の `is_current`）と同じ決め方＝最後の週次足の日付から見て
    使える最新の決算。空欄の埋め方も M-6 と同じ入口（`apply_fin_fill`）を通す。別の経路で引くと、同じ社でも違う
    決算や株価を見て「単純な並べ方」と「モデル」の差ではないものが混ざる。

    益利回りは列 `per` に入っている。切替（`FIN_EARNINGS_YIELD`）が外れると本物の PER になり、**向きが逆なのに例外なく
    計算が通る**ので止める。
    """
    from plugins.macro_snapshots import FIN_EARNINGS_YIELD, _find_applicable_fin, apply_fin_fill, load_data

    if not FIN_EARNINGS_YIELD:
        raise ValueError("FIN_EARNINGS_YIELD が外れている＝列 per が益利回りではない（向きが逆になるので写さない）")
    base = _read_mu(db, BASELINE_BASE)
    if not base:
        return []
    prices_by_co, fin_by_co, _companies = load_data(db, with_volume=False)
    fin_by_co, _n_filled = apply_fin_fill(db, fin_by_co)
    values: dict = {}
    for row in base:
        ec = row["edinet_code"]
        bars = prices_by_co.get(ec)
        rec = _find_applicable_fin(fin_by_co.get(ec, []), bars[-1].trade_date) if bars else None
        got = tuple(_num(getattr(rec, col, None)) for col, _sign in BASELINE_INDICATORS)
        if all(v is not None for v in got):
            values[ec] = got
    n_missing = len(base) - len(values)
    if n_missing > BASELINE_MAX_MISSING * len(base):
        raise ValueError(f"M-6 の {len(base)} 社のうち {n_missing} 社で 3 指標を読めない（M-6 の入力と食い違っている）")
    if n_missing:
        logger.warning("%s: M-6 の %d 社のうち %d 社は 3 指標を読めないので除いて写す",
                       BASELINE_SOURCE, len(base), n_missing)
    asof = base[0]["data_asof"]
    return [{"edinet_code": ec, "mu": p, "r1_prime": None, "gap_ratio": None, "data_asof": asof}
            for ec, p in sorted(baseline_points(values).items())]


def latest_baseline(db) -> Optional[tuple]:
    """最後に写した日の単純な基準線の点 `(写した日, {社: 点})`。写しが無ければ None（読むだけ・#1436）。

    日付は**この源の行だけ**で探す。写した日は源ごとに違う（その月に初めて書けた夜）ので、表全体の最後の日で引くと、
    基準線だけがまだ写されていない夜に空になる。
    """
    from sqlalchemy import func

    from database import PredictionSnapshot as P

    day = db.query(func.max(P.snapshot_date)).filter(P.source == BASELINE_SOURCE).scalar()
    if day is None:
        return None
    rows = db.query(P.edinet_code, P.mu).filter(
        P.source == BASELINE_SOURCE, P.snapshot_date == day, P.mu.isnot(None))
    return day, dict(rows.all())


def value_column(source: str) -> str:
    """その源の値の列（μ̂ の源・S2・単純な基準線は `mu`・sector_ols は `gap_ratio`）。"""
    return "gap_ratio" if source == GAP_SOURCE else "mu"


def read_source(db, source: str) -> list:
    """源 1 つの予測を `[{edinet_code, mu, r1_prime, gap_ratio, data_asof}, ...]` で返す（書かない）。"""
    if source == GAP_SOURCE:
        return _read_gap(db)
    if source == S2_SOURCE:
        return _read_s2(db)
    if source == BASELINE_SOURCE:
        return _read_baseline(db)
    return _read_mu(db, source)


def _has_month(db, source: str, month: str) -> bool:
    from database import PredictionSnapshot

    return db.query(PredictionSnapshot.edinet_code).filter(
        PredictionSnapshot.source == source,
        PredictionSnapshot.snapshot_date.like(f"{month}-%")).first() is not None


def _count(db, source: str, snapshot_date: str) -> int:
    from database import PredictionSnapshot

    return db.query(PredictionSnapshot).filter(
        PredictionSnapshot.source == source,
        PredictionSnapshot.snapshot_date == snapshot_date).count()


def snapshot_month(db, *, today: date, code_version: Optional[str], preprocess_version: Optional[str],
                   sources: Sequence[str] = SOURCES,
                   reader: Optional[Callable] = None,
                   is_local: Optional[bool] = None) -> dict:
    """当月分が無い源だけ写す。戻り値は `{源: (状態, 詳細)}`（状態は `STATUS_*`）。

    1 つの源の失敗で他を止めない。表は書き込み側でも `checkfirst` で作る——`init_db()` は API の
    起動時にしか走らないので、表を足した直後の夜間バッチが「表が無い」で落ちるのを防ぐ（既存の表には
    触らない・前例は `scripts/backfill_adj_factor_events.py`）。

    分割・併合の後で過去の株価が直っていない社（#1623・ADR-0094）は、どの源でも載せない。画面では買わない社を、
    仮想運用（写しのとおりに買う計算）だけが買うことになるため。一覧を読めなければ写さず、翌晩また試す。
    """
    from database import PredictionSnapshot, _is_local, insert_prediction_snapshots, unadjusted_splits

    if not (_is_local if is_local is None else is_local):
        return {s: (STATUS_NOT_LOCAL, "接続先がローカルではないので写さない") for s in sources}
    reader = read_source if reader is None else reader
    PredictionSnapshot.__table__.create(bind=db.get_bind(), checkfirst=True)
    snapshot_date = today.isoformat()
    month = snapshot_date[:7]
    out: dict = {}
    for source in sources:
        try:
            if _has_month(db, source, month):
                out[source] = (STATUS_EXISTS, f"{month} は写し済み")
                continue
            rows = reader(db, source)
            if not rows:
                if source in EMPTY_IS_NORMAL:
                    # 黙って飛ばさない: 空が続くと、その月の S2 は永久に欠ける。毎晩ログに残す
                    logger.warning("%s: 源が空なので今夜は写さない（%s 分は未取得のまま・翌晩また試す）", source, month)
                    out[source] = (STATUS_SKIPPED, f"源が空（{month} 分は未取得のまま・翌晩また試す）")
                else:
                    out[source] = (STATUS_EMPTY, "源に予測が無い（読み出しの失敗かもしれない）")
                continue
            # 社の行はあるのに予測の値が全部空＝読み方の誤り（M-1 にマクロ値を渡し忘れる等）。書かない
            col = value_column(source)
            if all(r[col] is None for r in rows):
                out[source] = (STATUS_ERROR, f"{len(rows)} 社の行があるのに {col} が全部空（読み方の誤り）")
                continue
            broken = unadjusted_splits(db).keys() & {r["edinet_code"] for r in rows}
            payload = [dict(row, snapshot_date=snapshot_date, source=source,
                            code_version=code_version, preprocess_version=preprocess_version)
                       for row in rows if row["edinet_code"] not in broken]
            insert_prediction_snapshots(db, payload)
            got = _count(db, source, snapshot_date)
            if got != len(payload):
                raise SnapshotError(f"{len(payload)} 行を書いたはずが DB には {got} 行")
            asof = sorted({r["data_asof"] for r in rows if r["data_asof"]})
            out[source] = (STATUS_WROTE, f"{got} 行（data_asof {asof[0] if asof else '不明'}"
                                         f"{'〜' + asof[-1] if len(asof) > 1 else ''}）"
                                         + (f"・株価が未調整の {len(broken)} 社を除く" if broken else ""))
        except Exception as e:   # noqa: BLE001 — 1 つの源の失敗で他を止めない
            db.rollback()
            out[source] = (STATUS_ERROR, f"{type(e).__name__}: {e}")
    return out


def failed_sources(result: dict) -> list:
    """失敗として数える源（空・読めない・行数が合わない）。"""
    return [s for s, (status, _) in result.items() if status in FAILED_STATUSES]


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="本番予測の月次の写し（当月分が無い源だけ写す・#1005）")
    ap.add_argument("--dry-run", action="store_true", help="書かずに源ごとの行数と data_asof だけ出す")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    from database import SessionLocal
    from nightly_scores import _code_version
    from plugins.utils import PREPROCESS_VERSION

    with SessionLocal() as db:
        if args.dry_run:
            for source in SOURCES:
                try:
                    rows = read_source(db, source)
                except Exception as e:   # noqa: BLE001 — 1 つの源が読めなくても残りの行数は出す
                    print(f"{source}: 読めない（{type(e).__name__}: {e}）")
                    continue
                asof = sorted({r["data_asof"] for r in rows if r["data_asof"]})
                print(f"{source}: {len(rows)} 行 data_asof {asof[:1]}〜{asof[-1:]}")
            return 0
        result = snapshot_month(db, today=jst_today(), code_version=_code_version(),
                                preprocess_version=PREPROCESS_VERSION)
    for source, (status, detail) in result.items():
        print(f"{source}: {status} {detail}")
    return 1 if failed_sources(result) else 0


if __name__ == "__main__":
    sys.exit(main())
