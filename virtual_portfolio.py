"""仮想運用: 毎月写した予測だけで、今の買い方どおりに売買したと仮定した成績を TOPIX と比べる（#1424・ADR-0085）。

運用の成功指標（docs/VISION.md「運用の成功指標」）を測る層。実際の売買は測らない（アプリの参考以外の目的の
売買が混ざり、モデルの良し悪しを測れないため・2026-12-12 の利用者の決定）。

## 過去のシミュレーション（OOF 運用再現）との違い

`scripts/oof_portfolio_replay.py` は、モデルの設定を選んだ時期と同じ過去で採点している（有利に出る・参考）。ここは
`prediction_snapshots` に**写した後**の株価だけで測るので、答えを見てから選んだ設定が混ざらない。

## 売買の規則（今の買い方・ADR-0070 / ADR-0076 / ADR-0078）

- 買いは M-6 と M-2 の予測の上位 `TOP_K` 社ずつ。重なった社は 1 社として、和集合を等金額で持つ（合算）。モデル別の行は
  そのモデルの `TOP_K` 社だけを持つ
- `REBALANCE_MONTHS` か月ごとに、モデルごとの保有のうち売り専用の予測（S2）が低い `SELL_K` 社を売り、上位から補充する。
  S2 の写しがその日までに無い・全社同じ値の回は、M-6 の予測で並べる（本番の `sell_ranking.choose_sell_keys` と同じ倒し方）
- 売りの画面の「今も買い候補の社は売却にしない」（ADR-0088）は入れない。同じ考え方を当てはめた参考の行が良くなかった
- 同点は `(月, 社)` のハッシュの順（ADR-0077）
- 手順は `oof_portfolio_replay.replay_combined` と同じ。本番のコードは `scripts/` を import しないので書き直しているが、
  **同じ保有・同じコストになることを `tests/test_virtual_portfolio.py` が照合する**
- 始める月を 1 か月ずつずらした `N_PATHS` 本を並べる（始めた月の運の影響を減らす）。まとめの値は、動いている本の週ごとの
  リターンの平均をつないだもの

## 先を読まない

- 買えるのは、写した日以前の `TRADABLE_DAYS` 日以内に株価がある社だけ。今の上場状態は見ない（後から廃止になった社を
  先に外すと、生き残った社だけの成績になる・#315）
- 売買は、写した日**より後**の最初の週末の終値で行う。写しは夜に作られるので、その日の終値では買えない
- 使うのは終わった週だけ（週の途中の値は後から動く）。株価が途切れた社は、最後の終値で手仕舞ったとみなす

## 守ること

- **DB へは書かない**（読むたびに写しと株価から計算し直す）。結果を保存すると、株価の修復の後に食い違う
- **写しの履歴が要る**。Render の写しには最新の月しか無い（`render_sync.REPLICA_PLAN`）ので、そこでは計算しない
- `START_MONTH` より前の写しは使わない（2026-10〜12 の写しは株式分割で歪んでいる・#1336 / #1360）
- M-6 と M-2 のどちらが上かはここで決めない（`docs/prereg/live-oos.md` の判定が決める）
"""
from __future__ import annotations

import bisect
import hashlib
import math
from datetime import date, timedelta
from typing import Iterable, Optional

from portfolio_ledger import BENCHMARK_SERIES

START_MONTH = "2027-01"       # 最初の写しの月。過去へ動かさない（歪んだ写しが入る）
N_PATHS = 3                   # 始める月をずらした本数
REBALANCE_MONTHS = 3          # 入れ替えの間隔（docs/VISION.md「売買の見直しの間隔」）
REVIEW_CALENDAR_MONTHS = (2, 5, 8, 11)   # 実際の売買を見直す月（同上・仮想運用の計算には使わない）
REVIEW_BDAYS = 5              # 見直しの時期の長さ。その月の最終営業日から数える営業日数（ADR-0091）
TOP_K = 10
SELL_K = 2
COST_BPS = 10.0               # 片道（OOF 運用再現の既定と同じ）

M6 = "macro_enet"
M2 = "macro_gbdt"
S2 = "sell_quantile"          # `prediction_snapshots.S2_SOURCE`
LEGS = (M6, M2)               # 合算の買う順（M-6 が先）
LEG_LABELS = {M6: "M-6", M2: "M-2"}
COMBINED = "combined"
GROUPS = ((COMBINED, "合算（今の買い方）", LEGS), (M6, "M-6 だけ", (M6,)), (M2, "M-2 だけ", (M2,)))

TRADABLE_DAYS = 14            # 株価がこの日数より古い社は買わない（画面の 10 営業日にあたる）
N_CANDIDATES = 300            # 株価を読む社: 各月の各モデルの上位（上場廃止の社を飛ばしても TOP_K に足りる数）
STOP_DRAWDOWN = 0.30          # 新規の買いを止める下落（docs/VISION.md）
REVIEW_YEARS = 2              # 12 か月の判定で続けて下回ったら見直す回数（docs/VISION.md）
JUMP_RATIO = 3.0              # 1 週でこの倍率を超えて動いたら、分割・併合の直し漏れを疑う


# ── 純関数ブロック ────────────────────────────────────────────────────────────

def add_months(ym: str, n: int) -> str:
    y, m = map(int, ym.split("-"))
    i = y * 12 + (m - 1) + n
    return f"{i // 12}-{i % 12 + 1:02d}"


def review_window(today: date) -> dict:
    """実際の売買を見直す時期 `{open, start, end}`。today が期間の中なら今の期間、外なら次の期間（ADR-0091）。

    期間は、見直す月の最終営業日から `REVIEW_BDAYS` 営業日。休みは土日だけを数える——2・5・8・11 月の末から翌月の
    初めにかかる祝日は無い。期間は月をまたぐので、先月に始まった分から探す。
    """
    ym = add_months(f"{today:%Y-%m}", -1)
    while True:
        if int(ym[5:]) in REVIEW_CALENDAR_MONTHS:
            start = date.fromisoformat(f"{add_months(ym, 1)}-01") - timedelta(days=1)
            while start.weekday() >= 5:
                start -= timedelta(days=1)
            end, left = start, REVIEW_BDAYS - 1
            while left:
                end += timedelta(days=1)
                left -= end.weekday() < 5
            if today <= end:
                return {"open": start <= today, "start": start, "end": end}
        ym = add_months(ym, 1)


def path_months(path: int, last_month: str, start_month: str = START_MONTH) -> list[str]:
    """path 本目（0 始まり）が入れ替える月のうち、`last_month` まで。"""
    out, m = [], add_months(start_month, path)
    while m <= last_month:
        out.append(m)
        m = add_months(m, REBALANCE_MONTHS)
    return out


def tie_order(ym: str, ec: str) -> bytes:
    """同点を割る順（ADR-0077）。`oof_portfolio_replay.tie_order` と同じ値（テストが照合する）。"""
    return hashlib.sha256(f"{ym}|{ec}".encode()).digest()


def ranked(ym: str, scores: dict[str, float]) -> list[str]:
    """予測の高い順の社。"""
    return sorted(scores, key=lambda ec: (-scores[ec], tie_order(ym, ec)))


def rebalance(ym: str, held: Iterable[str], buy: dict[str, float], sell: dict[str, float],
              top_k: int = TOP_K, sell_k: int = SELL_K) -> list[str]:
    """1 つのモデルの入れ替え。予測か売りのキーが無くなった社は手放し、残りの下位 `sell_k` 社を売り、上位から補充する。

    その回に売った社は買い戻さない。`held` が空なら（最初の回）上位 `top_k` 社を買うだけになる。
    """
    domain = buy.keys() & sell.keys()
    keep = [ec for ec in held if ec in domain]
    sold = set(sorted(keep, key=lambda ec: (sell[ec], tie_order(ym, ec)))[:min(sell_k, len(keep))])
    kept = set(keep) - sold
    order = ranked(ym, {ec: buy[ec] for ec in domain if ec not in kept and ec not in sold})
    return sorted(kept | set(order[:max(0, top_k - len(kept))]))


def sell_keys(snap: dict, decided: str) -> tuple[dict[str, float], bool]:
    """売りの並びのキーと、M-6 の予測へ倒したか。S2 が `decided` までに写されていて、全社同じ値でないときだけ使う。"""
    s2 = snap["values"].get(S2) or {}
    if s2 and snap["dates"][S2] <= decided and min(s2.values()) != max(s2.values()):
        return s2, False
    return snap["values"][M6], True


class Prices:
    """社ごとの週足 `{社: [(週の月曜, 取引日, 終値)]}` から、ある週までの最後の終値を引く。"""

    def __init__(self, rows: dict[str, list[tuple[str, str, float]]]):
        self._weeks, self._days, self._close = {}, {}, {}
        for ec, series in rows.items():
            ok = [r for r in sorted(series) if r[2] and r[2] > 0]
            self._weeks[ec] = [r[0] for r in ok]
            self._days[ec] = [r[1] for r in ok]
            self._close[ec] = [float(r[2]) for r in ok]

    def __contains__(self, ec: str) -> bool:
        return bool(self._weeks.get(ec))

    def at(self, ec: str, week: str) -> Optional[float]:
        """その週か、それより前の最後の終値（途切れた社は最後の値のまま）。"""
        i = bisect.bisect_right(self._weeks.get(ec, []), week)
        return self._close[ec][i - 1] if i else None

    def tradable(self, ec: str, day: str) -> bool:
        """`day` 以前の `TRADABLE_DAYS` 日以内に株価があるか（`day` より後は見ない）。"""
        days = self._days.get(ec, [])
        i = bisect.bisect_right(days, day)
        return bool(i) and days[i - 1] >= (date.fromisoformat(day) - timedelta(days=TRADABLE_DAYS)).isoformat()

    def jumps(self, ec: str, first: str, last: str) -> bool:
        """first の週から last の週までに、1 週で `JUMP_RATIO` 倍を超える動きがあるか。"""
        lo = max(0, bisect.bisect_right(self._weeks.get(ec, []), first) - 1)
        hi = bisect.bisect_right(self._weeks.get(ec, []), last)
        c = self._close.get(ec, [])[lo:hi]
        return any(max(a, b) / min(a, b) > JUMP_RATIO for a, b in zip(c, c[1:]))


def complete_weeks(bench: dict[str, tuple[str, float]], today: str) -> list[str]:
    """TOPIX の値がある、終わった週（土曜以降に数える）。週の途中の値は後から動くので使わない。"""
    limit = (date.fromisoformat(today) - timedelta(days=5)).isoformat()
    return [w for w in sorted(bench) if w <= limit]


def decided_on(snap: Optional[dict]) -> Optional[str]:
    """その月の写しで売買を決めた日（M-6 と M-2 の写しがそろった日）。そろわなければ None。"""
    if not snap or any(not snap["values"].get(leg) for leg in LEGS):
        return None
    return max(snap["dates"][leg] for leg in LEGS)


def plan_path(months: list[str], snaps: dict[str, dict], prices: Prices, bench: dict[str, tuple[str, float]],
              weeks: list[str], legs: tuple[str, ...]) -> list[dict]:
    """入れ替えの並び `[{month, decided, week, day, holdings, by_leg, cost, sell_fallback}]`。

    `week` は売買した週（まだ終わっていなければ None）。写しが無い月は飛ばし、前の保有のまま持ち続ける。
    """
    held: dict[str, list[str]] = {leg: [] for leg in legs}
    union: set[str] = set()
    out = []
    for ym in months:
        decided = decided_on(snaps.get(ym))
        if decided is None:
            continue
        snap = snaps[ym]
        sell, fallback = sell_keys(snap, decided)
        for leg in legs:
            buy = {ec: v for ec, v in snap["values"][leg].items() if ec in prices and prices.tradable(ec, decided)}
            held[leg] = rebalance(ym, held[leg], buy, sell)
        now = set().union(*held.values())
        n_trades = len(union - now) + len(now - union)
        week = next((w for w in weeks if bench[w][0] > decided), None)
        out.append({"month": ym, "decided": decided, "week": week, "day": bench[week][0] if week else None,
                    "holdings": sorted(now), "by_leg": {leg: list(held[leg]) for leg in legs},
                    "cost": COST_BPS / 10_000.0 * n_trades / len(now) if now else 0.0, "sell_fallback": fallback})
        union = now
    return out


def value_path(plan: list[dict], prices: Prices, weeks: list[str]) -> dict[str, float]:
    """入れ替えの並びから、週ごとの資産の値（最初の売買の週を 1）。入れ替えのたびに等金額へそろえる。

    入れ替えのコストは次の週から引く（売買した週の値は引く前）。入れ替えの間は株数を変えずに持つ。
    """
    done = [p for p in plan if p["week"] and p["holdings"]]
    values: dict[str, float] = {}
    level = 1.0
    for i, p in enumerate(done):
        end = done[i + 1]["week"] if i + 1 < len(done) else None
        base = {ec: prices.at(ec, p["week"]) for ec in p["holdings"]}
        values[p["week"]] = level
        start = level * (1.0 - p["cost"])
        for w in weeks:
            if w <= p["week"] or (end is not None and w > end):
                continue
            level = start * sum(prices.at(ec, w) / c for ec, c in base.items()) / len(base)
            values[w] = level
    return values


def blend(paths: list[dict[str, float]], weeks: list[str]) -> dict[str, float]:
    """動いている本の、週ごとのリターンの平均をつないだ値（最初の売買の週を 1）。"""
    first = min((min(v) for v in paths if v), default=None)
    if first is None:
        return {}
    used = [w for w in weeks if w >= first]
    out, level = {used[0]: 1.0}, 1.0
    for prev, w in zip(used, used[1:]):
        rets = [v[w] / v[prev] - 1.0 for v in paths if prev in v and w in v]
        level *= 1.0 + (sum(rets) / len(rets) if rets else 0.0)
        out[w] = level
    return out


def max_drawdown(values: Iterable[float]) -> float:
    """高値からの最大の下落（0 以下の比率）。"""
    peak, worst = 0.0, 0.0
    for v in values:
        peak = max(peak, v)
        worst = min(worst, v / peak - 1.0)
    return worst


def stats(values: dict[str, float], bench: dict[str, tuple[str, float]]) -> dict:
    """資産の値と、同じ週の TOPIX の比較。リターンは比率、`excess` はその差（ポイント）。"""
    if not values:
        return {"start": None, "asof": None, "n_weeks": 0, "total_return": None, "bench_return": None,
                "excess": None, "max_drawdown": None, "bench_max_drawdown": None}
    weeks = sorted(values)
    b = [bench[w][1] for w in weeks]
    total, btotal = values[weeks[-1]] / values[weeks[0]] - 1.0, b[-1] / b[0] - 1.0
    return {"start": bench[weeks[0]][0], "asof": bench[weeks[-1]][0], "n_weeks": len(weeks) - 1,
            "total_return": total, "bench_return": btotal, "excess": total - btotal,
            "max_drawdown": max_drawdown(values[w] for w in weeks), "bench_max_drawdown": max_drawdown(b)}


def monthly(values: dict[str, float], bench: dict[str, tuple[str, float]]) -> list[dict]:
    """月ごとの増減（その月の最後の週末 ÷ 前の月の最後の週末）。最初の月は始めた週末から。"""
    weeks = sorted(values)
    last = {bench[w][0][:7]: w for w in weeks}        # 昇順なので、月の最後の週が残る
    out, prev = [], weeks[0] if weeks else None
    for ym, w in sorted(last.items()):
        if w != prev:
            r, br = values[w] / values[prev] - 1.0, bench[w][1] / bench[prev][1] - 1.0
            out.append({"month": ym, "ret": r, "bench_ret": br, "excess": r - br})
        prev = w
    return out


def yearly(values: dict[str, float], bench: dict[str, tuple[str, float]]) -> list[dict]:
    """始めてから 52 週ごとの成績。`complete` が偽の行は途中（判定に使わない）。"""
    weeks = sorted(values)
    out, i = [], 0
    while weeks:
        a = date.fromisoformat(weeks[0]) + timedelta(weeks=52 * i)
        lo, hi = a.isoformat(), (a + timedelta(weeks=52)).isoformat()
        first = max(w for w in weeks if w <= lo)
        last = max(w for w in weeks if w <= hi)
        if last <= first:
            break
        r, br = values[last] / values[first] - 1.0, bench[last][1] / bench[first][1] - 1.0
        out.append({"from": bench[first][0], "to": bench[last][0], "ret": r, "bench_ret": br, "excess": r - br,
                    "complete": weeks[-1] >= hi})
        if weeks[-1] <= hi:
            break
        i += 1
    return out


def judge(years: list[dict], drawdown: Optional[float]) -> dict:
    """成功指標の当てはめ（docs/VISION.md）。合算のまとめの値に使う。

    `beating`: 終わった最後の 12 か月で TOPIX を上回ったか（まだ 1 回も終わっていなければ None）。
    `review`: 終わった 12 か月で `REVIEW_YEARS` 回続けて下回った。`stop`: 下落が `STOP_DRAWDOWN` を超えた。
    """
    done = [y for y in years if y["complete"]]
    tail = done[-REVIEW_YEARS:]
    return {"n_complete_years": len(done), "beating": done[-1]["excess"] > 0 if done else None,
            "review": len(tail) == REVIEW_YEARS and all(y["excess"] < 0 for y in tail),
            "stop": drawdown is not None and drawdown < -STOP_DRAWDOWN}


def simulate(snaps: dict[str, dict], price_rows: dict[str, list[tuple[str, str, float]]],
             bench: dict[str, tuple[str, float]], today: str, start_month: str = START_MONTH) -> dict:
    """写し・週足・TOPIX から、合算とモデル別の成績を出す（純関数）。

    - `snaps`: {月: {"dates": {源: 写した日}, "values": {源: {社: 予測}}}}
    - `price_rows`: {社: [(週の月曜, 取引日, 終値)]}
    - `bench`: {週の月曜: (取引日, 終値)}
    """
    prices, weeks, month = Prices(price_rows), complete_weeks(bench, today), today[:7]
    problems: list[str] = []
    groups = []
    for key, label, legs in GROUPS:
        plans = [plan_path(path_months(p, month, start_month), snaps, prices, bench, weeks, legs)
                 for p in range(N_PATHS)]
        values = [value_path(plan, prices, weeks) for plan in plans]
        total = blend(values, weeks)
        row = {"key": key, "label": label, "summary": stats(total, bench), "years": yearly(total, bench),
               "paths": [dict(stats(v, bench), first_month=add_months(start_month, p),
                              n_rebalances=sum(1 for r in plan if r["week"]),
                              pending=bool(plan) and plan[-1]["week"] is None,
                              holdings=plan[-1]["holdings"] if plan else [],
                              by_leg=plan[-1]["by_leg"] if plan else {},
                              last_decided=plan[-1]["decided"] if plan else None)
                         for p, (plan, v) in enumerate(zip(plans, values))]}
        if key == COMBINED:
            row["months"] = monthly(total, bench)
            row["judge"] = judge(row["years"], row["summary"]["max_drawdown"])
            problems += _problems(plans, snaps, prices, weeks, month, start_month)
        groups.append(row)
    return {"start_month": start_month, "started": any(g["summary"]["start"] for g in groups),
            "asof": groups[0]["summary"]["asof"], "benchmark": BENCHMARK_SERIES, "groups": groups,
            "problems": problems}


def _problems(plans: list[list[dict]], snaps: dict, prices: Prices, weeks: list[str], month: str,
              start_month: str) -> list[str]:
    """成績を割り引いて読むべき事情（合算の並びから数える）。黙って飛ばしたものを残さない。"""
    out = []
    missed = [m for p in range(N_PATHS) for m in path_months(p, month, start_month)
              if m < month and decided_on(snaps.get(m)) is None]
    if missed:
        out.append("予測の写しがそろわず、入れ替えをしなかった月があります: " + "・".join(sorted(missed)))
    back = sorted(r["month"] for plan in plans for r in plan[1:] if r["sell_fallback"])   # 最初の回は売らない
    if back:
        out.append("売り専用の予測が使えず、M-6 の予測で売る社を選んだ月があります: " + "・".join(back))
    short = sorted(r["month"] for plan in plans for r in plan
                   if any(len(h) < TOP_K for h in r["by_leg"].values()))
    if short:
        out.append(f"買える社が {TOP_K} 社に足りなかった月があります: " + "・".join(short))
    jumped: set[str] = set()
    for plan in plans:
        done = [r for r in plan if r["week"]]
        for i, r in enumerate(done):
            end = done[i + 1]["week"] if i + 1 < len(done) else weeks[-1]
            jumped |= {ec for ec in r["holdings"] if prices.jumps(ec, r["week"], end)}
    if jumped:
        out.append(f"1 週で株価が {JUMP_RATIO:g} 倍を超えて動いた社があります（分割・併合の直し漏れの疑い。"
                   "成績が歪んでいるかもしれません）: " + "・".join(sorted(jumped)))
    return out


# ── DB ブロック（読むだけ）────────────────────────────────────────────────────

def load_snapshots(db, start_month: str = START_MONTH) -> dict[str, dict]:
    """`start_month` 以降の写しを月ごとにまとめる。有限でない予測は捨てる。"""
    from database import PredictionSnapshot as P
    out: dict[str, dict] = {}
    rows = (db.query(P.snapshot_date, P.source, P.edinet_code, P.mu)
            .filter(P.source.in_((*LEGS, S2)), P.snapshot_date >= f"{start_month}-01"))
    for day, source, ec, mu in rows:
        if mu is None or not math.isfinite(mu):
            continue
        snap = out.setdefault(day[:7], {"dates": {}, "values": {}})
        snap["dates"][source] = max(day, snap["dates"].get(source, day))
        snap["values"].setdefault(source, {})[ec] = float(mu)
    return out


def candidate_codes(snaps: dict[str, dict]) -> set[str]:
    """株価を読む社（各月の各モデルの上位 `N_CANDIDATES` 社）。保有はここから選ばれるので、必ず入っている。"""
    return {ec for ym, snap in snaps.items() for leg in LEGS
            for ec in ranked(ym, snap["values"].get(leg) or {})[:N_CANDIDATES]}


def load_prices(db, codes: set[str], since: str) -> dict[str, list[tuple[str, str, float]]]:
    from database import StockPriceWeekly as W
    out: dict[str, list[tuple[str, str, float]]] = {}
    todo = sorted(codes)
    for i in range(0, len(todo), 500):
        rows = (db.query(W.edinet_code, W.week_start, W.trade_date, W.close_last)
                .filter(W.edinet_code.in_(todo[i:i + 500]), W.week_start >= since))
        for ec, week, day, close in rows:
            out.setdefault(ec, []).append((week, day or week, close))
    return out


def load_bench(db, since: str) -> dict[str, tuple[str, float]]:
    """TOPIX（連動 ETF・配当なし）の週ごとの最後の取引日と終値。"""
    from database import MacroData as M, iso_week_start
    rows = (db.query(M.trade_date, M.close)
            .filter(M.series_code == BENCHMARK_SERIES, M.trade_date >= since, M.close > 0)
            .order_by(M.trade_date))
    return {iso_week_start(day): (day[:10], float(close)) for day, close in rows}   # 昇順なので週の最後が残る


def _names(db, codes: set[str]) -> dict[str, dict]:
    from database import Company
    if not codes:
        return {}
    rows = db.query(Company.edinet_code, Company.sec_code, Company.name).filter(Company.edinet_code.in_(codes))
    return {ec: {"sec_code": sec, "name": name} for ec, sec, name in rows}


def report(db, today: Optional[date] = None, start_month: str = START_MONTH) -> dict:
    """画面へ返す形。保有は社の一覧を合算の行にだけ付ける（モデル別は `legs` で分かる）。"""
    from prediction_snapshots import jst_today

    day = (today or jst_today()).isoformat()
    since = (date.fromisoformat(f"{start_month}-01") - timedelta(days=2 * TRADABLE_DAYS)).isoformat()
    snaps = load_snapshots(db, start_month)
    rows = load_prices(db, candidate_codes(snaps), since) if snaps else {}
    out = simulate(snaps, rows, load_bench(db, since), day, start_month)

    names = _names(db, {ec for g in out["groups"] for p in g["paths"] for ec in p["holdings"]})
    for g in out["groups"]:
        for p in g["paths"]:
            by_leg, codes = p.pop("by_leg"), p.pop("holdings")
            p["n_holdings"] = len(codes)
            if g["key"] == COMBINED:
                p["holdings"] = sorted(
                    ({"sec_code": (names.get(ec) or {}).get("sec_code"), "name": (names.get(ec) or {}).get("name"),
                      "edinet_code": ec, "legs": [LEG_LABELS[leg] for leg in LEGS if ec in by_leg.get(leg, ())]}
                     for ec in codes), key=lambda h: (h["sec_code"] or "", h["edinet_code"]))
    return dict(out, available=True, rule={
        "top_k": TOP_K, "sell_k": SELL_K, "rebalance_months": REBALANCE_MONTHS, "cost_bps": COST_BPS,
        "n_paths": N_PATHS, "stop_drawdown": STOP_DRAWDOWN, "review_years": REVIEW_YEARS})
