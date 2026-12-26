"""Yahoo Finance の chart API から日足・週足を取る（株価収集とマクロ収集が共有する）。

DB には触らない。HTTP の失敗はどれも空（`([], {})`）へ畳み、`yahoo_http_stats()` の中で種類別に数える（#556）。
"""
import calendar
from contextlib import contextmanager
from datetime import date
from typing import Optional

import httpx

from collector_utils import log


def _meta_matches(meta: dict,
                  exchanges: Optional[frozenset] = None,
                  currency: Optional[str] = None) -> bool:
    """Yahoo の `meta` が期待する取引所・通貨かどうか（#555）。

    期待値が None なら**検証しない**（常に True）＝`.T` 経路の従来挙動。
    逆に検証を要求したのに `meta` が空なら False——「取れたが素性が分からない」ものを
    採ると、`.F` が Frankfurt の同記号銘柄を返す誤爆（454社中2社・実測）が
    「1社だけ救えた」というもっともらしい形で通ってしまう。
    HTTP を張らずに単体テストできるよう純関数として切り出す（is_common_stock_code と同じ作法）。
    """
    if exchanges is None and currency is None:
        return True
    if not meta:
        return False
    if exchanges is not None and meta.get("exchangeName") not in exchanges:
        return False
    if currency is not None and meta.get("currency") != currency:
        return False
    return True


# ── Yahoo の HTTP 失敗を数える（#556）────────────────────────────────────────
# `fetch_yahoo_chart` は**全エラー経路を `([], {})` へ畳む**（呼び出し側の分岐を増やさない
# ための意図的な設計）。ところがそのせいで **429（レート制限）と「その銘柄のデータが無い」が
# 区別できない**。逐次のうちは実害が無かったが、並行度を上げると「絞られて空が返り、
# 例外は1つも出ず、鮮度だけが静かに死ぬ」経路が開く（#438 の壊れ方と同型）。
#
# そこで **status code 別に数えるだけ**の器を1つ置く。関数の署名も戻り値も変えない
# （`fetch_yahoo_chart` は macro・weekly backfill・probe からも呼ばれるため、引数を増やすと
# 呼び出し側を全部触ることになる）。run 単位の集計は `yahoo_http_stats()` で囲って取る。
_YAHOO_HTTP_ERRORS: Optional[dict] = None


@contextmanager
def yahoo_http_stats():
    """この with の中で `fetch_yahoo_chart` が踏んだ HTTP 失敗を数える。

    yield される dict は `{"429": n, "5xx": n, "4xx": n, "404": n, "other": n}`。
    **`4xx` は 404 を含む総数で、`404` はその内訳**（#556）。404 は「その銘柄が Yahoo に
    無い」＝上場廃止社が毎晩一定数返す値で、分けないと 401/403 のような**拒否**が埋もれる。
    **入れ子にしない**（内側が外側の集計を奪う）。集計は「数える」だけで、判断は呼び出し側が持つ。
    """
    global _YAHOO_HTTP_ERRORS
    prev = _YAHOO_HTTP_ERRORS
    stats: dict = {"429": 0, "5xx": 0, "4xx": 0, "404": 0, "other": 0}
    _YAHOO_HTTP_ERRORS = stats
    try:
        yield stats
    finally:
        _YAHOO_HTTP_ERRORS = prev


def _count_yahoo_http_error(exc: Exception) -> None:
    """例外を粗く分類して数える。**分類できない失敗も必ず1つ数える**（0 は「起きなかった」の意味に保つ）。"""
    if _YAHOO_HTTP_ERRORS is None:
        return
    code = None
    resp = getattr(exc, "response", None)
    if resp is not None:
        code = getattr(resp, "status_code", None)
    if code == 429:
        _YAHOO_HTTP_ERRORS["429"] += 1
    elif code is not None and 500 <= code < 600:
        _YAHOO_HTTP_ERRORS["5xx"] += 1
    elif code is not None and 400 <= code < 500:
        _YAHOO_HTTP_ERRORS["4xx"] += 1
        if code == 404:
            _YAHOO_HTTP_ERRORS["404"] += 1
    else:
        _YAHOO_HTTP_ERRORS["other"] += 1


def format_yahoo_http_stats(stats: dict) -> str:
    """ログ用の1行。**0 のときも出す**——「出ていない」ことが読めないと監視にならない。

    `4xx` は 404 を含む総数のまま出し、404 は `（うち404=N）` として内訳を添える（#556）。
    4xx の意味を「404 以外」へ変えると、内訳を持たない過去の晩と数字が比べられなくなる。
    書式は `scripts/check_nightly_collect.py::RE_HTTP` が読むので、変えたらそちらも合わせる。
    """
    return (f"HTTP失敗 429={stats.get('429', 0)} 5xx={stats.get('5xx', 0)} "
            f"4xx={stats.get('4xx', 0)}（うち404={stats.get('404', 0)}） "
            f"その他={stats.get('other', 0)}")


async def fetch_yahoo_chart(
    session: httpx.AsyncClient,
    yf_ticker: str,
    date_from: str,   # "YYYYMMDD"
    date_to:   str,   # "YYYYMMDD"
) -> tuple:
    """Yahoo Finance v8 API から日次 OHLCV と `meta` を取得する → (rows, meta)。

    `fetch_yahoo_history` の実装本体。**全エラー経路で ([], {}) を返す**（例外は投げない）。

    `meta` を `timestamp` より**先に**読むのが要点（#555）。名証（`.NG`）は
    HTTP200・timestamp 0行・`exchangeName=YHD` を返すため、timestamp の KeyError で
    即 return する実装だと「Yahoo が 200 を返すが中身が無い」が 404 と区別できず、
    調査レポートから消える（#438 の `^BCOM` と同型の、例外を出さない壊れ方）。
    """
    try:
        # date → Unix timestamp（JST 00:00 = UTC 前日15:00、余裕を持って+1日）
        y1, m1, d1_ = int(date_from[:4]), int(date_from[4:6]), int(date_from[6:8])
        y2, m2, d2_ = int(date_to[:4]),   int(date_to[4:6]),   int(date_to[6:8])
        period1 = int(calendar.timegm((y1, m1, d1_, 0, 0, 0)))
        period2 = int(calendar.timegm((y2, m2, d2_, 23, 59, 59)))
    except (ValueError, IndexError) as e:
        log.debug(f"Yahoo Finance 日付変換失敗 {yf_ticker}: {e}")
        return [], {}

    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{yf_ticker}"
           f"?interval=1d&period1={period1}&period2={period2}")
    try:
        r = await session.get(url, timeout=30,
                              headers={"User-Agent": "Mozilla/5.0",
                                       "Accept": "application/json"})
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        _count_yahoo_http_error(e)
        log.debug(f"Yahoo Finance 取得失敗 {yf_ticker}: {e}")
        return [], {}

    try:
        result = data["chart"]["result"][0]
    except (KeyError, IndexError, TypeError) as e:
        log.debug(f"Yahoo Finance レスポンス解析失敗 {yf_ticker}: {e}")
        return [], {}

    # meta は timestamp より先に読む（上の docstring 参照）
    meta = result.get("meta") or {} if isinstance(result, dict) else {}

    try:
        timestamps = result["timestamp"]
        quote = result["indicators"]["quote"][0]
    except (KeyError, IndexError, TypeError) as e:
        log.debug(f"Yahoo Finance レスポンス解析失敗 {yf_ticker}: {e}")
        return [], meta

    def _sf(lst, i):
        v = lst[i] if i < len(lst) else None
        return float(v) if v is not None else None

    rows = []
    for i, ts in enumerate(timestamps):
        close = _sf(quote.get("close", []), i)
        if close is None:
            continue
        rows.append({
            "trade_date": date.fromtimestamp(ts).strftime("%Y-%m-%d"),
            "open":   _sf(quote.get("open",   []), i),
            "high":   _sf(quote.get("high",   []), i),
            "low":    _sf(quote.get("low",    []), i),
            "close":  close,
            "volume": _sf(quote.get("volume", []), i),
        })
    return rows, meta


async def fetch_yahoo_history(
    session: httpx.AsyncClient,
    yf_ticker: str,
    date_from: str,   # "YYYYMMDD"
    date_to:   str,   # "YYYYMMDD"
    *,
    expect_exchanges: Optional[frozenset] = None,
    expect_currency:  Optional[str] = None,
) -> list:
    """Yahoo Finance v8 API から日次 OHLCV を取得する。
    GitHub Actions（Azure IP）からも動作する。

    `expect_exchanges` / `expect_currency` は**キーワード専用・既定 None＝検証しない**
    ＝東証（`.T`）経路の意味論は1ビットも変わらない（#555）。地方取引所として
    解決済みの社にだけ突合を課し、素性が合わなければ「取得できなかった」の一形態として
    **空リストへ畳む**（呼び出し側の分岐を増やさないため）。
    """
    rows, meta = await fetch_yahoo_chart(session, yf_ticker, date_from, date_to)
    if rows and not _meta_matches(meta, expect_exchanges, expect_currency):
        log.debug(f"Yahoo Finance 取引所/通貨が不一致のため棄却 {yf_ticker}: "
                  f"exchangeName={meta.get('exchangeName')} currency={meta.get('currency')}")
        return []
    return rows
