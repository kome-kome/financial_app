"""買う前の確認 3 点 — 配当の急増・減配や赤字の見込み・分割を、朝の買い候補と企業詳細に出す（#1540）。

買い候補は割安な社に集まるので、安い理由を 3 点だけ確かめ、当てはまればその回は見送る（`docs/VISION.md`
「買う前の確認」）。材料は DB にあるが、どの画面にも出ていなかった。

| 確認 | 印 | 段 |
|---|---|---|
| 特別配当・記念配当 | 増配（`DIV_RISE_RATIO` 倍以上・無配からの復配を含む） | 開示で確かめる（内訳は J-Quants の仕様に無い） |
| 減配・赤字の見込み | 減配予想（実績の `DIV_CUT_RATIO` 以下）・赤字予想（純利益） | **見送りに当たる** |
| 分割・併合 | 分割・併合（前の期末より後にあったもの） | 開示で確かめる |

## 守ること

- **順位・点数・売買の判定へ混ぜない**（混ぜるなら事前登録が要る）。`plugins/` はこの module を読まない（テストで固定）。
- **確かめられない項目を「当てはまらない」にしない。** 比べられない・予想が無い社にも必ず印を付け、理由を文に書く。
- **文はここで作り、画面（JS）は表示だけにする**＝朝の表と企業詳細で答えが食い違わない。

## 会社予想の選び方

最新の決算短信（`SUMMARY_PREFIXES`）の日より前の開示へさかのぼらない（予想を取り下げた社に古い予想を当てない）。
最新の通期より**後の年度**の予想だけを使う。Render の写し（`scripts/render_sync.py`）はこの範囲の行だけを送るので、
範囲を変えたら送る条件も変わる（どちらも `SUMMARY_PREFIXES` から作る）。

## 分割した社の配当

「今の株数にそろえる」だけでは足りない。期の途中の分割では、年間の配当に分割前の中間配当と分割後の期末配当が
混ざり、割っても正しい数字にならない（2 つの期の間に分割がある 183 社で試すと、70 社が誤って「増配」、50 社が
誤って「減配予想」になった・2026-12-23）。同じ株数の数字だと言えるときだけ比べ、言えなければ「分割」の印で知らせる。

本決算の短信の翌期の予想は、これから行う分割の後の株数で書かれることがある。公式の記録は約 12 週遅れるので、届くまでは
分割だと分からない。純利益 ÷ 1 株利益 で前提の株数を逆算し、期末の株数と `SHARES_TOL` を超えて違えば比べない
（2026-05-14 の本決算 487 社では、減配に見えた 44 社のうち 2 社・#1549）。四半期の短信の予想ではほぼ起きないので見ない。
"""
from __future__ import annotations

import math
from datetime import date
from typing import Iterable, NamedTuple, Optional

from sqlalchemy import func

import corporate_actions as CA
from database import (
    FinancialMetric, JQuantsAdjFactorEvent, StatementDisclosure, period_months_from_days, unadjusted_splits,
)

DIV_RISE_RATIO = 1.5                     # 前の期のこの倍率以上なら「増配」。目安であって検証した線ではない
DIV_CUT_RATIO = 0.95                     # 予想が実績のこの割合以下なら「減配予想」（5% 減）。同じく目安
SUMMARY_PREFIXES = ("1Q", "2Q", "3Q", "FY")   # 決算短信の doc_type の先頭 2 文字（業績予想・配当予想の修正と分ける）
# 期末からこの日数より後の分割は、中間配当の基準日（約 6 か月後）をまたぐ＝その期の配当の合計に分割前の分が混ざる
INTERIM_DAYS = 175
SPLIT_TOL = 0.05                         # 公式の分割比と補正係数を「同じ分割」とみなす差
# 翌期の予想の前提の株数と期末の株数の差。新株の発行や自己株買いの差は通し、分割だけを止める（1.2 倍以下の分割は、
# 公式の記録 381 件のうち 1 件・2026-12-23）
SHARES_TOL = 0.2

STOP, CHECK, OK = "stop", "check", "ok"
LEVEL_LABELS = {STOP: "見送りに当たる", CHECK: "開示で確かめる", OK: "当てはまらない"}
# 印。並びがそのまま画面の並び（見送りに当たるものを先に出す）
TAGS = {
    "cut":           {"label": "減配予想",     "level": STOP},
    "loss":          {"label": "赤字予想",     "level": STOP},
    "rise":          {"label": "増配",         "level": CHECK},
    "split":         {"label": "分割",         "level": CHECK},
    "consolidation": {"label": "併合",         "level": CHECK},
    "no_forecast":   {"label": "予想なし",     "level": CHECK},
    "no_dividend":   {"label": "配当予想不明", "level": CHECK},
    "no_profit":     {"label": "利益予想不明", "level": CHECK},
    "not_compared":  {"label": "配当未比較",   "level": CHECK},
}
ASK = "開示で確かめてください。"


class Annual(NamedTuple):
    """通期 1 期ぶん。`dps` は決算に書かれたまま（VIEW `financial_metrics` も分割の補正をしない）。"""
    period_end: date
    dps: Optional[float]
    factor: float = 1.0                  # 分割補正係数 F
    shares_lag: float = 1.0
    dps_lag: float = 1.0

    @property
    def k(self) -> float:
        """1 株配当をこの数で割ると、今の株数の基準になる。"""
        return self.factor * self.dps_lag


class Forecast(NamedTuple):
    value: float
    fy_end: str
    day: str
    shares: float = 1.0                  # 予想の前提の株数が、期末の株数の何倍か（分からなければ 1）


class Splits(NamedTuple):
    """前の期末より後の分割・併合。`key` は印（無ければ None）。"""
    key: Optional[str]
    events: list                         # [(権利落ち日, 過去の株価に掛ける係数)]（1:2 分割なら 0.5）
    mixed: bool                          # 2 つの期の配当が、違う株数の基準で書かれている

    @property
    def word(self) -> str:
        return TAGS[self.key or "split"]["label"]


# ── 数字の書き方 ─────────────────────────────────────────────────────

def _is_one(x: float) -> bool:
    return abs(x - 1.0) < 1e-6


def _num(x: float, digits: int = 2) -> str:
    return f"{x:,.{digits}f}".rstrip("0").rstrip(".") if digits else f"{x:,.0f}"


def _floor(x: float, digits: int) -> str:
    """切り捨てて書く。1.499 倍を「1.5 倍」と書くと、印が付かない理由が読めない。"""
    return _num(math.floor(x * 10 ** digits + 1e-6) / 10 ** digits, digits)


def _money(yen: float) -> str:
    return f"{_num(yen / 1e8, 1)} 億円" if yen >= 1e8 else f"{_num(yen / 1e4, 0)} 万円"


def _fy(day) -> str:
    y, m = str(day)[:7].split("-")
    return f"{y}年{int(m)}月期"


def _ratio(times: float) -> str:
    """株数が何倍になったかを「1 株 → 5 株の分割」の形で書く。"""
    return f"1 株 → {_num(times)} 株の分割" if times > 1 else f"{_num(1 / times)} 株 → 1 株の併合"


# ── 判定（DB に触らない） ────────────────────────────────────────────

def _months(start: date, end: date) -> Optional[int]:
    return period_months_from_days((end - start).days)


def _find_splits(now: Annual, prev: Optional[Annual], splits: Iterable) -> Splits:
    since = (prev or now).period_end.isoformat()
    events = sorted((str(d)[:10], f) for d, f in splits if str(d)[:10] > since)
    mixed = prev is not None and not math.isclose(prev.k, now.k, rel_tol=1e-6)
    changes = [1 / f for _, f in events] or [x for x in _corrections(now, prev) if not _is_one(x)]
    key = None if not changes else "split" if max(changes) > 1 else "consolidation"
    return Splits(key, events, mixed)


def _corrections(now: Annual, prev: Optional[Annual]) -> list:
    """前の期・最新の期の数字を、今の株数へそろえるのに使っている倍率（大きい範囲のものから）。"""
    return ([prev.k] if prev else []) + [now.factor * now.shares_lag, now.k]


def _check_dividend(annuals: list, sp: Splits) -> tuple:
    now, prev = annuals[-1], annuals[-2] if len(annuals) > 1 else None
    paid = now.dps or 0.0
    if paid <= 0:
        return [], f"最新の通期（{_fy(now.period_end)}）は無配です。"
    if prev is None:
        return ["not_compared"], f"前の通期の決算が無いため、配当が急に増えたかを比べていません。{ASK}"
    if sp.mixed:
        return [sp.key], (f"前の期との間に{sp.word}があり、{sp.word}の前と後の株数の配当が混ざるため、急に増えたかを"
                          f"比べていません。{ASK}")
    months = [_months(prev.period_end, now.period_end)]
    if len(annuals) > 2:
        months.append(_months(annuals[-3].period_end, prev.period_end))
    if any(m not in (None, 12) for m in months):
        return ["not_compared"], f"12 か月でない期があるため、配当が急に増えたかを比べていません。{ASK}"
    basis = "" if _is_one(now.k) else f"（どちらも{sp.word}後の株数にそろえた値）"
    ask = f"特別配当・記念配当が入っていないか、{ASK}"
    before = prev.dps or 0.0
    if before <= 0:
        return ["rise"], f"前の期は無配で、最新の通期は 1 株 {_num(paid / now.k)} 円です。{ask}"
    ratio = paid / before
    how = "と同じ" if math.isclose(ratio, 1.0) else f"の {_floor(ratio, 2)} 倍"
    text = f"1 株配当は {_num(paid / now.k)} 円で、前の期（{_num(before / now.k)} 円）{how}です{basis}。"
    if ratio >= DIV_RISE_RATIO - 1e-9:
        return ["rise"], text + ask
    return [], text


def _shares_behind(r) -> float:
    """翌期の予想の前提の株数が、期末の株数（自己株を除く）の何倍か。分からなければ 1 ＝そのまま比べる。"""
    held = (r.sh_out_fy or 0.0) - (r.tr_sh_fy or 0.0)
    profit, eps = r.nxf_np or 0.0, r.nxf_eps or 0.0
    # 利益がごく小さい社は、丸めの誤差で株数が当てにならない。符号が違うのは、優先株の配当を引いた 1 株利益
    if held <= 0 or abs(profit) < 1e7 or abs(eps) < 1.0 or profit * eps < 0:
        return 1.0
    return profit / eps / held


def latest_forecasts(disclosures: Iterable, period_end: str) -> tuple:
    """(純利益の予想, 配当の予想)。最新の短信の日以降の開示から、`period_end` より後の年度のものだけを取る。"""
    rows = sorted(disclosures, key=lambda r: (r.disc_date, r.disc_time or "", r.disc_no))
    reports = [r.disc_date for r in rows if (r.doc_type or "")[:2] in SUMMARY_PREFIXES]
    profit = dividend = None
    for r in rows:
        if reports and r.disc_date < reports[-1]:
            continue
        if r.cur_fy_en and r.cur_fy_en > period_end:
            if r.f_np is not None:
                profit = Forecast(r.f_np, r.cur_fy_en, r.disc_date)
            if r.f_div_ann is not None:
                dividend = Forecast(r.f_div_ann, r.cur_fy_en, r.disc_date)
        if r.nxt_fy_en and r.nxt_fy_en > period_end:
            if r.nxf_np is not None:
                profit = Forecast(r.nxf_np, r.nxt_fy_en, r.disc_date)
            if r.nxf_div_ann is not None:
                dividend = Forecast(r.nxf_div_ann, r.nxt_fy_en, r.disc_date, _shares_behind(r))
    return profit, dividend


def _same_basis(now: Annual, sp: Splits, made_on: str) -> bool:
    """予想の配当と、`k` で割った実績が、同じ株数の数字だと言えるか。"""
    if sp.mixed:
        return False
    if _is_one(now.k):                   # 補正が無い＝最新の決算より後に分割が無ければ、書かれたまま比べてよい
        return not any(d > now.period_end.isoformat() for d, _ in sp.events)
    if not sp.events:                    # 日付が分からない分割は、予想の前か後かを決められない
        return False
    last = sp.events[-1][0]
    return (last <= made_on
            and (date.fromisoformat(last) - now.period_end).days < INTERIM_DAYS
            and math.isclose(math.prod(1 / f for _, f in sp.events), now.k, rel_tol=SPLIT_TOL))


def _check_forecast(annuals: list, disclosures: Iterable, sp: Splits) -> tuple:
    now = annuals[-1]
    paid = now.dps or 0.0
    profit, dividend = latest_forecasts(disclosures, now.period_end.isoformat())
    if profit is None and dividend is None:
        return ["no_forecast"], (f"最新の通期（{_fy(now.period_end)}）より後の会社予想が、集めた開示にありません。会社が"
                                 f"出していないか、まだ届いていません。{ASK}")
    tags, parts, ask = [], [], []
    if dividend is not None:
        head = f"{_fy(dividend.fy_end)}の配当予想は {_num(dividend.value)} 円"
        seen = f"（{dividend.day} の開示）"
        year = _months(annuals[-2].period_end, now.period_end) if len(annuals) > 1 else None
        if paid <= 0:
            parts.append(f"{head}で、最新の通期は無配です{seen}。")
        elif not _same_basis(now, sp, dividend.day):
            tags.append(sp.key)
            ask.append("配当の予想")
            parts.append(f"{head}ですが{seen}、{sp.word}の前と後のどちらの株数の数字かを決められないため、実績と"
                         "比べていません。")
        elif year not in (None, 12) or _months(now.period_end, date.fromisoformat(dividend.fy_end)) != 12:
            tags.append("not_compared")
            ask.append("配当の予想")
            parts.append(f"{head}ですが{seen}、12 か月でない期があるため、実績と比べていません。")
        elif not any(abs(dividend.shares / base - 1) <= SHARES_TOL + 1e-9 for base in (1.0, now.k)):
            tags.append("not_compared")
            ask.append("配当の予想")
            times = _num(dividend.shares, 1 if dividend.shares >= 1 else 2)
            parts.append(f"{head}ですが{seen}、純利益と 1 株利益の予想から逆算した株数が期末の約 {times} 倍です。分割・併合"
                         "や新株の発行で株数が変わった後の数字とみられるため、実績と比べていません。")
        else:
            actual = paid / now.k
            basis = "" if _is_one(now.k) else f"・{sp.word}後の株数にそろえた値"
            how = "と同じ"
            if dividend.value < actual - 1e-9:
                how = f"より {_floor((1 - dividend.value / actual) * 100, 1)}% 少ない"
            elif dividend.value > actual + 1e-9:
                how = "より多い"
            if dividend.value <= DIV_CUT_RATIO * actual + 1e-9:
                tags.append("cut")
            parts.append(f"{head}で、実績（{_num(actual)} 円{basis}）{how}見込みです{seen}。")
    elif paid > 0:
        tags.append("no_dividend")
        ask.append("配当の予想")
        parts.append("配当の予想は、集めた開示にありません（会社が出していないか、まだ集めていません）。")
    if profit is None:
        tags.append("no_profit")
        ask.append("純利益の予想")
        parts.append("純利益の予想は、集めた開示にありません。")
    else:
        if profit.value < 0:
            tags.append("loss")
        # 0 円は欠けた値ではなく、会社が出した予想（41 社・2026-12-23）。黒字とも赤字とも書かない
        size = f"{_money(abs(profit.value))}の{'赤字' if profit.value < 0 else '黒字'}" if profit.value else "0 円"
        parts.append(f"{_fy(profit.fy_end)}の純利益の予想は {size}です（{profit.day} の開示）。")
    if ask:
        parts.append(f"{'と'.join(ask)}を、{ASK}")
    return tags, "".join(parts)


def _check_split(now: Annual, prev: Optional[Annual], sp: Splits, unadjusted: Optional[float] = None) -> tuple:
    if unadjusted is not None:
        key = "split" if unadjusted < 1 else "consolidation"
        word = TAGS[key]["label"]
        text = (f"{_ratio(1 / unadjusted)}があったとみていますが、過去の株価がまだ直っていません（毎晩の照合で、公式の"
                f"株価と比が合いません）。直るまでは予測・PER・PBR が正しくないので、買い候補と銘柄の絞り込みから外しています。"
                f"{word}の比率と日付を、{ASK}")
        tags, known = _check_split(now, prev, sp) if sp.key else ([], "")
        return [key, *tags], text + known
    if sp.key is None:
        which = "前の期末" if prev else "最新の期末"
        return [], f"{which}（{(prev or now).period_end}）より後に、分割・併合の記録はありません。"
    if sp.events:
        what = "、".join(f"{d} に {_ratio(1 / f)}" for d, f in sp.events) + "がありました。"
    else:
        times = next(x for x in _corrections(now, prev) if not _is_one(x))
        what = f"{_ratio(times)}があったとみています（日付は、公式の記録に無いため分かりません）。"
    ask = f"{sp.word}の比率と日付を、{ASK}"
    if not all(_is_one(x) for x in (now.factor, now.shares_lag, now.dps_lag)):
        state = f"PER・PBR・配当利回りは、{sp.word}後の株数にそろえてあります。"
    elif any(d > now.period_end.isoformat() for d, _ in sp.events):
        state = f"最新の決算より後の{sp.word}ですが、補正は入っていません。"
        ask = f"決算の数字が、{sp.word}の前と後のどちらの株数で出ているかを、{ASK}"
    else:
        state = f"最新の決算の数字は、{sp.word}後の株数で出ています。"
    return [sp.key], what + state + ask


def evaluate(annuals: list, disclosures: Iterable, splits: Iterable = (), *,
             unadjusted: Optional[float] = None) -> dict:
    """1 社ぶんの 3 行（`items`）と印（`tags`）。`annuals` は期末日の古い順（新しい方から 3 期あれば足りる）。

    `unadjusted` は、過去の株価が直っていないと検知した社だけに渡す「公式 ÷ DB」の比（#1623）。公式の記録
    （`splits`）は約 12 週遅れるので、それだけを見ると権利落ちの晩に「記録はありません」と出る。
    """
    now, prev = annuals[-1], annuals[-2] if len(annuals) > 1 else None
    sp = _find_splits(now, prev, splits)
    items, notes = [], {}
    for key, title, (tags, text) in (
            ("dividend", "特別配当・記念配当", _check_dividend(annuals, sp)),
            ("forecast", "減配・赤字の見込み", _check_forecast(annuals, disclosures, sp)),
            ("split", "分割・併合", _check_split(now, prev, sp, unadjusted))):
        levels = {TAGS[t]["level"] for t in tags}
        level = STOP if STOP in levels else CHECK if levels else OK
        items.append({"key": key, "title": title, "level": level, "label": LEVEL_LABELS[level], "text": text})
        notes.update({t: text for t in tags})     # 分割の行が最後なので、「分割」の印には分割の説明が残る
    return {"items": items, "tags": [{"key": k, **t, "note": notes[k]} for k, t in TAGS.items() if k in notes]}


# ── DB から読む ──────────────────────────────────────────────────────

def load(db, codes: Iterable[str]) -> dict:
    """`{edinet_code: evaluate(...)}`。通期の決算が無い社は入れない。"""
    codes = list(codes)
    if not codes:
        return {}
    M, D, J = FinancialMetric, StatementDisclosure, JQuantsAdjFactorEvent
    annuals: dict = {}
    for ec, *v in (db.query(M.edinet_code, M.period_end, M.dps, M.split_factor, M.split_shares_lag, M.split_dps_lag)
                     .filter(M.edinet_code.in_(codes), M.period_end.isnot(None)).order_by(M.period_end)):
        annuals.setdefault(ec, []).append(Annual(v[0], v[1], *(x or 1.0 for x in v[2:])))
    disclosures: dict = {}
    for r in (db.query(D.edinet_code, D.disc_no, D.disc_date, D.disc_time, D.doc_type, D.cur_fy_en, D.nxt_fy_en,
                       D.f_np, D.f_div_ann, D.nxf_np, D.nxf_eps, D.nxf_div_ann, D.sh_out_fy, D.tr_sh_fy)
                .filter(D.edinet_code.in_(codes))):
        disclosures.setdefault(r.edinet_code, []).append(r)
    official: dict = {}
    for ec, day, f in db.query(J.edinet_code, J.event_date, J.adj_factor).filter(J.edinet_code.in_(codes)):
        official.setdefault(ec, {})[str(day)[:10]] = f
    unadjusted = unadjusted_splits(db)
    out = {}
    for ec, rows in annuals.items():
        events = official.get(ec, {})
        for day, *_ in CA.withheld_official_events(ec, list(events.items())):     # 新株予約権の割当など、分割でないもの
            del events[day]
        events.update({day: f for day, f, *_ in CA.REGISTERED_SPLITS.get(ec, ())})   # 札証・福証は公式の表に無い
        out[ec] = evaluate(rows[-3:], disclosures.get(ec, []), events.items(), unadjusted=unadjusted.get(ec))
    return out


def note_text(day: Optional[str]) -> str:
    """いつまでの開示で見ているかと、その後をどこで確かめるか。TDnet は直近 31 日分しか見られない。"""
    seen = f"会社予想は {day} までの開示で見ています" if day else "会社予想の開示は、まだ 1 件もありません"
    return (f"{seen}（会社予想と分割の記録は約 12 週遅れで届き、会社予想は月に 1 回だけ集めるため）。その後の開示は、直近 "
            "31 日分を TDnet（適時開示情報閲覧サービス）、それより前を東証上場会社情報サービスで確かめてください。"
            f"「増配」は前の期の {_num(DIV_RISE_RATIO)} 倍以上、「減配予想」は実績より "
            f"{_num((1 - DIV_CUT_RATIO) * 100, 1)}% 以上少ないもので、どちらも目安です。")


def asof(db) -> dict:
    day = db.query(func.max(StatementDisclosure.disc_date)).scalar()
    return {"disclosed_until": day, "note": note_text(day)}
