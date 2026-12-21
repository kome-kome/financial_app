"""売り候補ランキング（保有銘柄の中から売る銘柄を選ぶ）。

**手法は 1 つだけ**（ADR-0071）: 保有銘柄を売り専用の予測 S2（52 週先リターンの下側 20% 点・M-6 の実行が
同じパネルで解いて保存する）の低い順に並べ、**下位 1/5 に「売却」**、残りに「保有継続」を付ける（ADR-0076 が
ADR-0071 の「並びは M-6 の μ̂」を覆した・#1201）。予測が無い保有は「データ不足」で末尾。

**今も買い候補の社には「売却」を付けない**（ADR-0088・#1419）: 下位 1/5 のうち、M-6 か M-2 の上位 `KEEP_TOP` 社
（朝の画面の買い候補と同じ一覧・`macro_snapshots.saved_mu_ranking`）に入っている社は「保有継続」にする。外した分を
次に低い社で埋めない（売る数が減る）。買いと売りで違う予測を使うので、これが無いと M-2 だけが選んだ社が、買った
当日に「売却」になりうる。

S2 が使えない回（表が空＝未保存・全社同値の回、または S2 の断面の日付が M-6 と違う）は、保有**全体**を
M-6（`macro_enet`）の μ̂（52週先の期待リターン）の低い順に並べ、理由を応答の `sell_key_fallback` に出す。
Render（閲覧用の断面）には S2 の行が無いので、そこでは常にこの経路になる（断面へ書き戻さない・ADR-0038）。

この形は実測した運用そのものに合わせてある:
  - 並びのキー: 上位層の売り側spread で S2 が M-6 の μ̂ より有意に良く（+0.0161・p=0.007・16 期）、全社の
    売り側spread も悪化しなかった（#1158 の事前登録・判定 adopt・ADR-0076）
  - 倒れる先の μ̂ の出所は売り側spread（全社・ADR-0022）で最も良い M-6。M-1 は p=0.10 で劣後、M-2 は有意に劣後
  - 「1 つ前の期に買いの並びの上位にいた社（＝保有に近い母集団）の中で、下位 1/5 を売る」と層の平均を
    下回る社を選べていた（上位層の売り側spread・#1043・ADR-0069）。下位の切り方は
    `macro_snapshots.in_layer_short_side` と同じ（昇順の先頭 m // 5 社）
  - −R_macro を足すと全社でも層の中でも有意に悪化した（#1073）

外したもの（どれも売りとして測られていない・または測って負けた）: 財務指標のプリセット（バランス型・
割高警戒型・業績悪化重視）と観点ウェイト、μ の出所の切替（M-1・M-3）、売りスコアの絶対閾値と
「一部売却」、価格トレンドによる札の補正、R3 足切り。価格トレンド（13週リターン・52週高値からの下落）と
損益、S2 で並べた回の M-6 の μ̂ は**参考として表示するだけ**で、並びにも札にも使わない。

入力欄は従来の 1 行形式のほか、SBI 証券の「保有証券一覧」CSV をそのまま受け付ける（読み取りは `sbi_holdings`）。
CSV のときは口座（特定・NISA 等）が分かるので、利用者の方針を「方針後」の列に出す: NISA の株は期間を見ず保有、
特定口座の優待株は保有、特定口座の優待なしだけを売却候補にする。**方針の列は表示の層で、並び・札・下位 1/5 の
母集団は変えない**（測った決まりは ADR-0071・ADR-0076 のまま。方針で母集団を絞る形は測っていない）。
優待の有無は `.portfolio/yutai.csv`（`.gitignore`・Render には無い）を読み、無ければ全銘柄「不明」にする。
"""
import re
from collections import namedtuple
from collections.abc import Collection
from pathlib import Path
from typing import Any

from portfolio_ledger import normalize_sec_code
from sbi_holdings import (ACCOUNT_NAMES, ACCOUNT_ORDER, KIND_STOCK, TAXABLE_ACCOUNTS,
                          YUTAI_UNKNOWN, YUTAI_YES, HoldingsCsvError, looks_like_sbi_holdings,
                          parse_holdings_csv_text, parse_yutai_csv)

from .base import AnalysisPlugin


# μ̂ の出所（唯一）。売り側spread で最良（ADR-0022・ADR-0071）。変えるときは ADR を添えて
# `scripts.sell_mu_source_bakeoff` の実測で決める。S2 で並べる回は参考表示、S2 が使えない回は並びのキー。
MU_SOURCE = "macro_enet"
# 下位 1/SELL_QUANTILES を売る。`in_layer_short_side(n_quantiles=5)` と同じ切り方（m // 5 社）。
SELL_QUANTILES = 5

# 並びのキーの出どころ。既定は `SELL_KEY_S2`＝M-6 が同じパネルで解いて `sell_quantile_scores` へ保存した S2 の
# 予測（#1158 の事前登録で採用・ADR-0076 で既定にした・#1201）。`MU_SOURCE` へ戻すと M-6 の μ̂ で並べる
# （ADR-0071 の形。戻すときも ADR を添える）。**画面のパラメータにはしない**（ADR-0071 決定 4 で出所の選択を外した）。
# S2 の表が空（未保存・全社同値の回）か、断面の日付が M-6 と食い違う（S2 だけ古い）ときは、保有**全体**を M-6 の
# μ̂ で並べ、倒した理由を応答に出す。保有ごとに混ぜない（下側の分位と平均は尺度が違い、混ぜると順位が壊れる）。
SELL_KEY_S2 = "sell_quantile"
SELL_KEY_SOURCE = SELL_KEY_S2

# 買い候補を出すモデルと、その上位何社に「売却」を付けないか（ADR-0088）。朝の画面の `CAND_MODELS` / `CAND_TOP_K`・
# `routers.analysis.PRODUCTION_MODELS`・計測した規則（`scripts/sell_rule_gate.RULES["U10"]`）と同じであることを
# `tests/test_sell_ranking.py` が照合する。社数を変えるときは測り直す（上位 20 社の案は ADR-0088）。
BUY_SOURCES = {"macro_enet": "M-6", "macro_gbdt": "M-2"}
KEEP_TOP = 10

# ── 転送列の契約（Issue #482）────────────────────────────────────────────────
# financial_metrics は派生値込みの計算 VIEW。ここで読むのは表示と損益のフォールバックに使う列だけ。
SELL_SELECT_COLS = ("edinet_code", "sec_code", "company_name", "industry", "year",
                    "stock_price", "is_active", "delisted_date")

# 週次株価の転送量制御（Issue #482）。_compute_trend が読むのは week_start と close_last の
# 2列だけで、必要な最長窓は 52週ドローダウン（closes[-52:]）＝364日。余裕1ヶ月を足して 400日
# とする（recommend._MOMENTUM_LOOKBACK_DAYS と同値）。下限は week_start（PK 第2列）へ掛けて
# (edinet_code, week_start) の範囲スキャンにする——trade_date は非インデックス列。
# holdings は textarea 入力で件数上限が無く IN 句へ直接載るためチャンクも要る。
_TREND_LOOKBACK_DAYS = 400
_TREND_CODE_BATCH = 500
_WeeklyBar = namedtuple("_WeeklyBar", "week_start close_last")

# トレンド判定の閾値（13週リターン）。表示だけに使う。
_TREND_UP   = 0.10    # +10% 以上 → 上昇
_TREND_DOWN = -0.10   # −10% 以下 → 下落
_MIN_WEEKS_FOR_TREND = 8   # 週次データがこれ未満なら trend=不明

# 優待一覧（利用者が手で書く・UTF-8・`scripts/holdings_report.py` と同じファイル）。リポジトリへは入れない。
YUTAI_PATH = Path(__file__).resolve().parents[1] / ".portfolio" / "yutai.csv"

# 「方針後」の種類（画面が色を変える）。並びと札（action）は変えない。
POLICY_SELL, POLICY_KEEP, POLICY_NONE = "sell", "keep", "none"
INPUT_LINES, INPUT_SBI = "lines", "sbi"


def parse_holdings(text: str) -> tuple[list[dict], list[str]]:
    """保有入力テキストを構造化する。

    1 行 = `証券コード[, @取得単価][, 購入日]`。区切りはカンマ/空白いずれも可。
      例: "7203, @1500, 2024-03-10" / "6758 @12000" / "9984" / "130A"
    証券コードは売買の記録と同じ `portfolio_ledger.normalize_sec_code` で読む（数字 4 桁か、2024 年以降の
    英字入りの 4 文字。大文字へそろえ、3 桁は 0 を補う・#1306）。記録の保有を渡したときに英字入りの
    コードが「解釈できなかった入力」へ回らないよう、規則を書き写さずに関数を共有する。
    取得単価は `@1500` でも `1500` でも可。`YYYY-MM-DD` 形式のトークンは購入日とみなす。

    Returns: (parsed, invalid)
      parsed  = [{"sec_code", "avg_cost"(float|None), "buy_date"(str|None)}, ...]
      invalid = 解釈できなかった行の原文リスト
    """
    parsed: list[dict] = []
    invalid: list[str] = []
    seen: set[str] = set()
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        tokens = re.split(r"[,\s]+", line)
        try:
            code = normalize_sec_code(tokens[0].strip().lstrip("#"))
        except ValueError:
            invalid.append(line)
            continue
        if code in seen:        # 重複行はスキップ（先勝ち）
            continue
        seen.add(code)
        avg_cost = None
        buy_date = None
        for tok in tokens[1:]:
            tok = tok.strip()
            if not tok:
                continue
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", tok):
                buy_date = tok
                continue
            num = tok.lstrip("@¥\\")
            try:
                avg_cost = float(num)
            except ValueError:
                pass   # 不明トークンは無視（コードは有効なので行自体は採用）
        parsed.append({"sec_code": code, "avg_cost": avg_cost, "buy_date": buy_date, "accounts": None})
    return parsed, invalid


def parse_sbi_holdings(text: str) -> tuple[list[dict], list[str]]:
    """SBI の「保有証券一覧」CSV（デコード済みの文字列）を、証券コードごとの保有にまとめる。

    同じコードが複数の口座にあれば 1 行にまとめ、`accounts=[{account, account_name, quantity}]`（口座の並びは
    `ACCOUNT_ORDER`）を持たせる。取得単価は 取得金額の合計 ÷ 株数の合計。投資信託は証券コードが無く並べられない
    ので、名前を 2 つ目の戻り値へ回す。形が違う・合計が合わないときは `HoldingsCsvError`（ValueError）。

    Returns: (parsed, skipped_funds)
    """
    ph = parse_holdings_csv_text(text)
    by_code: dict[str, dict] = {}
    skipped_funds: list[str] = []
    for h in ph.holdings:
        if h.kind != KIND_STOCK:
            if h.name not in skipped_funds:
                skipped_funds.append(h.name)
            continue
        e = by_code.setdefault(h.code, {"qty": {}, "cost": 0, "shares": 0.0})
        e["qty"][h.account] = e["qty"].get(h.account, 0.0) + h.quantity
        e["cost"] += h.cost
        e["shares"] += h.quantity
    parsed = []
    for code, e in by_code.items():
        accounts = [{"account": a, "account_name": ACCOUNT_NAMES[a], "quantity": e["qty"][a]}
                    for a in ACCOUNT_ORDER if a in e["qty"]]
        avg_cost = round(e["cost"] / e["shares"], 2) if e["shares"] > 0 else None
        parsed.append({"sec_code": code, "avg_cost": avg_cost, "buy_date": None, "accounts": accounts})
    return parsed, skipped_funds


def read_holdings_input(text: str) -> dict:
    """入力欄の文字列を形式で見分けて読む。SBI の CSV なら口座つき、そうでなければ従来の 1 行形式。

    Returns: {"holdings", "invalid", "skipped_funds", "input_format"}
    Raises: ValueError（SBI の CSV と見えたのに読めない・照合に合わない。黙って 1 行形式へ倒さない）
    """
    if looks_like_sbi_holdings(text):
        try:
            holdings, skipped = parse_sbi_holdings(text)
        except HoldingsCsvError as e:
            raise ValueError(f"保有証券一覧の CSV を読めませんでした: {e}") from None
        return {"holdings": holdings, "invalid": [], "skipped_funds": skipped, "input_format": INPUT_SBI}
    holdings, invalid = parse_holdings(text)
    return {"holdings": holdings, "invalid": invalid, "skipped_funds": [], "input_format": INPUT_LINES}


def load_yutai(path: Path | None = None) -> tuple[dict[str, str], str]:
    """優待一覧を {証券コード: あり/なし/不明} で返す。無い・読めないときは空と理由（全銘柄「不明」になる）。

    既定の置き場は呼ぶたびに `YUTAI_PATH` を見る（テストが差し替えられるよう、既定引数へ焼き付けない）。
    """
    path = YUTAI_PATH if path is None else path
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, "優待一覧（.portfolio/yutai.csv）が無いため、優待はすべて「不明」"
    except OSError as e:
        return {}, f"優待一覧を読めないため、優待はすべて「不明」（{type(e).__name__}）"
    try:
        return {c: y.status for c, y in parse_yutai_csv(text).items()}, "優待一覧（.portfolio/yutai.csv）"
    except HoldingsCsvError as e:
        return {}, f"優待一覧の形が違うため、優待はすべて「不明」（{e}）"


def _qty(q: float) -> str:
    return f"{q:,.0f}" if float(q).is_integer() else f"{q:,}"


def policy_action(action: str, accounts: list[dict] | None, yutai: str) -> tuple[str, str, float | None]:
    """モデルの札（action）に利用者の方針を重ねた「方針後」を返す。札そのものは変えない。

    方針: NISA の株は期間を見ず保有／特定・一般口座の優待株は保有／特定・一般口座の優待なしは売買自由。
      - 札が売却でない → その札のまま（種類 none）
      - 口座が分からない（1 行形式の入力） → 「売却（口座不明）」
      - 特定・一般口座に株があり優待が「あり」でない → 「売却候補（特定 N 株）」。優待が不明なら「・優待未確認」を添える
      - 特定・一般口座の株が優待あり → 「保有（優待）」
      - NISA の株だけ → 「保有（NISA）」
    Returns: (表示, 種類 sell/keep/none, 売れる株数 or None)
    """
    if action != "SELL":
        return ("保有継続" if action == "HOLD" else action), POLICY_NONE, None
    if accounts is None:
        return "売却（口座不明）", POLICY_SELL, None
    taxable = sum(a["quantity"] for a in accounts if a["account"] in TAXABLE_ACCOUNTS)
    if taxable > 0 and yutai != YUTAI_YES:
        note = "・優待未確認" if yutai == YUTAI_UNKNOWN else ""
        return f"売却候補（特定 {_qty(taxable)} 株{note}）", POLICY_SELL, taxable
    if taxable > 0:
        return "保有（優待）", POLICY_KEEP, 0.0
    # 課税口座に株が無い＝NISA（新NISA・旧NISA）だけ（CSV の口座は課税口座か NISA のどちらか）
    return "保有（NISA）", POLICY_KEEP, 0.0


def _compute_trend(weekly_rows: list) -> dict:
    """週次株価から価格トレンドを算出する（参考表示のみ・札には使わない）。

    weekly_rows: _WeeklyBar（同一 edinet_code・week_start と close_last の2フィールド）。
                 week_start 昇順でなくてよい。
    Returns: {"trend", "ret_13w"(%|None), "drawdown_52w"(%|None), "last_close"(float|None)}
    """
    series = sorted(
        ((r.week_start, r.close_last) for r in weekly_rows if r.close_last and r.close_last > 0),
        key=lambda x: x[0],
    )
    if len(series) < 2:
        return {"trend": "不明", "ret_13w": None, "drawdown_52w": None,
                "last_close": series[-1][1] if series else None}

    closes = [c for _, c in series]
    last_close = closes[-1]

    def _ago(n_weeks: int) -> float:
        idx = len(closes) - 1 - n_weeks
        return closes[idx] if idx >= 0 else closes[0]

    ret_13w = None
    if len(closes) >= _MIN_WEEKS_FOR_TREND:
        prev = _ago(13)
        if prev > 0:
            ret_13w = last_close / prev - 1.0

    high_52w = max(closes[-52:])
    drawdown_52w = (last_close / high_52w - 1.0) if high_52w > 0 else None

    if ret_13w is None:
        trend = "不明"
    elif ret_13w <= _TREND_DOWN:
        trend = "下落"
    elif ret_13w >= _TREND_UP:
        trend = "上昇"
    else:
        trend = "横ばい"

    return {
        "trend": trend,
        "ret_13w": round(ret_13w * 100, 1) if ret_13w is not None else None,
        "drawdown_52w": round(drawdown_52w * 100, 1) if drawdown_52w is not None else None,
        "last_close": last_close,
    }


def n_to_sell(n_ranked: int) -> int:
    """並びのキー（S2 の予測、倒れた回は μ̂）がそろった保有 n_ranked 社のうち売る社数（下位 1/5・切り捨て）。

    5 社未満なら 0（下位 1/5 が 1 社に満たない）。実測の切り方（`in_layer_short_side`）と同じで、
    少ない保有に合わせて 1 社へ切り上げる規則は測っていないので足さない。
    """
    return n_ranked // SELL_QUANTILES


def assign_actions(mus: dict[str, float | None],
                   buy_tops: Collection[str] = ()) -> tuple[list[str], dict[str, str], list[str]]:
    """{キー: μ̂} から（並び順, {キー: 札}, 売却から外したキー）を返す。

    μ̂ の昇順（同値はキーの昇順）に並べ、先頭 `n_to_sell` 社が SELL、残りが HOLD。μ̂ が None の
    キーは「データ不足」で末尾（入力順を保つ）。先頭 `n_to_sell` 社のうち `buy_tops`（今も買い候補の社）にいるものは
    HOLD にし、**次に低い社で埋めない**（計測した規則と同じ・`oof_portfolio_replay.sell_picks`・ADR-0088）。
    """
    ranked = sorted((k for k, v in mus.items() if v is not None), key=lambda k: (mus[k], k))
    missing = [k for k, v in mus.items() if v is None]
    bottom = ranked[:n_to_sell(len(ranked))]
    spared = [k for k in bottom if k in buy_tops]
    actions = {k: "HOLD" for k in ranked}
    actions.update({k: "SELL" for k in bottom if k not in buy_tops})
    actions.update({k: "データ不足" for k in missing})
    return ranked + missing, actions, spared


def buy_candidates(db: Any) -> tuple[dict[str, list[str]], list[str]]:
    """今の買い候補を {edinet_code: [上位 `KEEP_TOP` 社に入れているモデル]} で返す（読むだけ・ADR-0088）。

    2 つ目の戻り値は、保存済みの予測が無くて上位を出せなかったモデル。画面がその旨を出す（黙って片方だけで判定しない）。
    """
    from plugins.macro_snapshots import saved_mu_ranking
    tops: dict[str, list[str]] = {}
    missing: list[str] = []
    for name, label in BUY_SOURCES.items():
        got = saved_mu_ranking(db, name)
        if got is None:
            missing.append(label)
            continue
        for r in got["rows"][:KEEP_TOP]:
            tops.setdefault(r["edinet_code"], []).append(label)
    return tops, missing


def choose_sell_keys(source: str, mus: dict[str, float | None], ec_by_key: dict[str, str | None],
                     s2: dict, mu_snapshot_date: str | None) -> tuple[dict, str, str | None]:
    """並びに使う {キー: 値} と、実際に使った出どころ・M-6 へ倒した理由を返す（#1202）。

    `source` が MU_SOURCE なら μ̂ のまま（理由 None）。`SELL_KEY_S2` なら `s2`（`database.get_sell_quantile_scores`
    の戻り）の q20 で並べる。ただし S2 の表が空か、S2 の断面の日付が M-6 の代表値（`mu_snapshot_date`）と違えば、
    保有全体を μ̂ で並べて理由を返す。S2 だけ欠けた保有は「データ不足」（μ̂ と混ぜない）。
    """
    if source == MU_SOURCE:
        return mus, MU_SOURCE, None
    if source != SELL_KEY_S2:
        raise ValueError(f"未知の並びのキーの出どころ: {source}（{MU_SOURCE} / {SELL_KEY_S2} のみ）")
    # 理由は画面にそのまま出る（「…ため、M-6 の期待リターンの低い順に並べました」の理由の部分・ADR-0076）
    q20 = s2.get("q20") or {}
    if not q20:
        return mus, MU_SOURCE, "売り専用の予測（S2）が保存されていない（未実行・全社同値の回・読めない）"
    s2_date = s2.get("snapshot_date")
    if not mu_snapshot_date or s2_date != mu_snapshot_date:
        return mus, MU_SOURCE, (f"売り専用の予測（S2）の日付（{s2_date}）が M-6 の μ̂ の日付"
                                f"（{mu_snapshot_date}）と違う")
    return {k: (q20.get(ec) if ec else None) for k, ec in ec_by_key.items()}, SELL_KEY_S2, None


class SellRankingPlugin(AnalysisPlugin):
    name = "sell_ranking"
    label = "売り候補ランキング"
    description = (
        "保有銘柄を売り専用の予測（今後 52 週のリターンの下側 20% 点）の低い順に並べ、下位 1/5 に「売却」を付けます。"
        "今も買い候補（M-6 か M-2 の上位 10 社）の銘柄には付けません。"
        "売りの当たり具合を過去のデータで測って最も良かった手法だけを使います。"
    )
    # S2 は M-6 の実行が一緒に作り、S2 が使えない回の倒れる先も M-6 の μ̂（未実行なら runner が 400）
    depends_on = [MU_SOURCE]
    category = "保有を見直す"
    ui_order = 210

    def params_schema(self) -> dict:
        return {
            "holdings": {
                "type": "textarea",
                "dtype": "str",
                "label": "保有銘柄（1行ずつ: 証券コード[, @取得単価][, 購入日]、または SBI 証券の保有証券一覧 CSV）",
                "default": "",
                "description": "例: 7203, @1500, 2024-03-10 / 6758 @12000 / 9984。CSV はそのまま貼れば口座と方針後の列が出ます",
            },
        }

    def execute(self, params: dict, db: Any) -> dict:
        import datetime as _dt

        from database import (FOREIGN_CURRENCY_REPORTERS, FinancialMetric, StockPriceWeekly,
                              get_producer_asof, iso_week_start, latest_year_subq, tradable_filters)
        from plugins import get_plugin
        from plugins.utils import current_macro_snapshot

        inp = read_holdings_input(params["holdings"])
        holdings, invalid = inp["holdings"], inp["invalid"]
        input_meta = {"input_format": inp["input_format"], "skipped_funds": inp["skipped_funds"]}
        if not holdings:
            return {"count": 0, "n_sell": 0, "n_hold": 0, "n_no_data": 0, "n_policy_sell": 0,
                    "results": [], "not_found": [], "invalid": invalid,
                    "mu_source": MU_SOURCE, "mu_available": False, "mu_asof": None,
                    "sell_key_source": MU_SOURCE, "sell_key_fallback": None,
                    "n_kept_buy": 0, "buy_sources_missing": [],
                    "yutai_source": None, **input_meta}
        yutai_by_code, yutai_source = load_yutai()

        # ── μ̂（M-6 の producer）──────────────────────────────────────────────
        producer = get_plugin(MU_SOURCE)
        mu_scores: dict = {}
        if producer and producer.produced_output(db):
            mu_scores = producer.read_producer_scores(db, current_macro_snapshot(db))
        mu_available = bool(mu_scores)
        # 財務が外貨建ての社の予測は、ドルの数字を円として作った値なので使わない（#1507）。保有は一覧に残し、
        # 予測が無い社と同じ「データ不足」にする。S2 の予測も下で同じく除く
        mu_scores = {ec: s for ec, s in mu_scores.items() if ec not in FOREIGN_CURRENCY_REPORTERS}
        # μ̂ の as-of（代表値=中央値・最古・古い銘柄数）。μ̂ は銘柄ごとに「その銘柄の最終週次バー」
        # 時点なので 1 個の日付には潰れない（Issue #417）。
        mu_asof = get_producer_asof(db, MU_SOURCE) if mu_available else None

        # ── 保有銘柄の最新年度レコードを sec_code で引く ──
        subq = latest_year_subq(db, FinancialMetric)
        _cols = [getattr(FinancialMetric, c) for c in SELL_SELECT_COLS]
        codes = [h["sec_code"] for h in holdings]
        rows = {r.sec_code: r for r in (
            db.query(*_cols)
              .join(subq, (FinancialMetric.edinet_code == subq.c.edinet_code) &
                          (FinancialMetric.year == subq.c.max_year)
                          & (FinancialMetric.period_end == subq.c.max_period_end))
              .filter(FinancialMetric.sec_code.in_(codes))
              .all()
        )}

        # ── 価格トレンド（参考表示）: 保有 edinet_code をまとめて取得 ──
        # 3列＋400日下限＋500社チャンク（#482）。
        ecodes = [r.edinet_code for r in rows.values() if r.edinet_code]
        weekly_by_ec: dict[str, list] = {}
        if ecodes:
            week_from = iso_week_start(
                (_dt.date.today() - _dt.timedelta(days=_TREND_LOOKBACK_DAYS)).isoformat())
            for i in range(0, len(ecodes), _TREND_CODE_BATCH):
                chunk = ecodes[i:i + _TREND_CODE_BATCH]
                for ec, ws, cl in (db.query(StockPriceWeekly.edinet_code,
                                            StockPriceWeekly.week_start,
                                            StockPriceWeekly.close_last)
                                     .filter(StockPriceWeekly.edinet_code.in_(chunk),
                                             StockPriceWeekly.week_start >= week_from)
                                     .all()):
                    weekly_by_ec.setdefault(ec, []).append(_WeeklyBar(ws, cl))

        not_found: list[str] = []
        by_code: dict[str, dict] = {}
        for h in holdings:
            r = rows.get(h["sec_code"])
            if r is None:
                not_found.append(h["sec_code"])
                continue
            ps = mu_scores.get(r.edinet_code) if r.edinet_code else None
            mu = ps.get("mu") if ps else None
            mom = _compute_trend(weekly_by_ec.get(r.edinet_code, []))
            last_close = mom["last_close"] if mom["last_close"] is not None else r.stock_price
            pnl_pct = None
            if h["avg_cost"] and h["avg_cost"] > 0 and last_close:
                pnl_pct = round((last_close - h["avg_cost"]) / h["avg_cost"] * 100, 1)
            by_code[r.sec_code] = {
                "sec_code":     r.sec_code,
                "edinet_code":  r.edinet_code,
                "company_name": r.company_name,
                "industry":     r.industry,
                "year":         r.year,
                "mu":           round(float(mu), 4) if mu is not None else None,
                "trend":        mom["trend"],
                "ret_13w":      mom["ret_13w"],
                "drawdown_52w": mom["drawdown_52w"],
                "last_close":   round(last_close, 1) if last_close else None,
                "avg_cost":     h["avg_cost"],
                "buy_date":     h["buy_date"],
                "pnl_pct":      pnl_pct,
                # 保有銘柄はユーザー入力のため is_active では除外しないが、上場廃止済みなら
                # 明示的に知らせる（Issue #315・ゾンビ化した保有への気付き）。
                "is_active":     r.is_active is not False,
                "delisted_date": r.delisted_date.isoformat() if r.delisted_date else None,
                # 口座（SBI の CSV のときだけ・1 行形式は None）と優待の有無（方針後の列に使う）
                "accounts":      h["accounts"],
                "yutai":         yutai_by_code.get(r.sec_code, YUTAI_UNKNOWN),
            }

        # 並びのキー: 既定は S2（ADR-0076）。表と日付を確かめ、だめなら保有全体を μ̂ で並べる（#1202）
        s2 = {}
        if SELL_KEY_SOURCE == SELL_KEY_S2:
            from database import get_sell_quantile_scores
            s2 = get_sell_quantile_scores(db)
            s2 = {**s2, "q20": {ec: v for ec, v in (s2.get("q20") or {}).items()
                                if ec not in FOREIGN_CURRENCY_REPORTERS}}
        keys, key_source, key_fallback = choose_sell_keys(
            SELL_KEY_SOURCE, {c: s["mu"] for c, s in by_code.items()},
            {c: s["edinet_code"] for c, s in by_code.items()}, s2,
            (mu_asof or {}).get("snapshot_date"))
        if key_source == SELL_KEY_S2:
            for c, s in by_code.items():
                s["q20"] = round(float(keys[c]), 4) if keys[c] is not None else None
        # 今も買い候補の社は「売却」にしない（ADR-0088）
        buy_tops, buy_missing = buy_candidates(db)
        order, actions, spared = assign_actions(
            keys, {c for c, s in by_code.items() if s["edinet_code"] in buy_tops})
        scored = [by_code[c] for c in order]
        for rank, item in enumerate(scored, 1):
            item["rank"] = rank
            item["action"] = actions[item["sec_code"]]
            # 下位 1/5 に入ったが、買い候補なので売却にしなかった社だけ、上位に入れているモデルの名前が入る
            item["kept_by"] = buy_tops[item["edinet_code"]] if item["sec_code"] in spared else []
            # 方針後（表示の層）。札・並びは上で決めたまま変えない
            label, kind, sellable = policy_action(item["action"], item["accounts"], item["yutai"])
            item["policy_action"], item["policy_kind"], item["sellable_qty"] = label, kind, sellable

        # TOPIX 移行措置・新規採用の事実の注記（#1013）。判定と順位を決めた後に付けるだけ。
        # 保有だけでは比率の分母にならないので、分母は今投資できる全社（tradable・最新年度）。
        universe = [ec for (ec,) in (
            db.query(FinancialMetric.edinet_code)
              .join(subq, (FinancialMetric.edinet_code == subq.c.edinet_code) &
                          (FinancialMetric.year == subq.c.max_year)
                          & (FinancialMetric.period_end == subq.c.max_period_end))
              .filter(*tradable_filters(db))
              .all())]
        from index_event_notes import annotate
        notes, index_events = annotate(
            db, [s["edinet_code"] for s in scored], universe, what="保有")
        for s in scored:
            s["index_event"] = notes.get(s["edinet_code"])

        return {
            "count":         len(scored),
            "n_sell":        sum(1 for s in scored if s["action"] == "SELL"),
            "n_hold":        sum(1 for s in scored if s["action"] == "HOLD"),
            "n_no_data":     sum(1 for s in scored if s["action"] == "データ不足"),
            # 下位 1/5 のうち買い候補なので売却にしなかった数（n_hold に含む）と、上位を出せなかったモデル（ADR-0088）
            "n_kept_buy":    len(spared),
            "buy_sources_missing": buy_missing,
            # 方針後に売却候補として残った件数（札の n_sell とは別に数える）
            "n_policy_sell": sum(1 for s in scored if s["policy_kind"] == POLICY_SELL),
            "yutai_source":  yutai_source,
            **input_meta,
            "mu_source":     MU_SOURCE,
            "mu_available":  mu_available,
            "mu_asof":       mu_asof,
            # 実際に並べたキーの出どころ（既定は S2・ADR-0076）と、S2 から M-6 へ倒した理由（倒していなければ None）
            "sell_key_source":   key_source,
            "sell_key_fallback": key_fallback,
            "results":       scored,
            "not_found":     not_found,
            "invalid":       invalid,
            # 台帳の有無・保有のうちの件数・母集団での比率・表の上の 1 行・バナー（#1013）
            "index_events":  index_events,
        }


plugin = SellRankingPlugin()
