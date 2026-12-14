"""株価収集（J-Quants / Yahoo Finance）とマクロ指標収集。"""
import bisect
import calendar
import csv
import io
import asyncio
import json
import math
import os
from collections import defaultdict, deque
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Optional, Callable, Sequence
from urllib.parse import quote as urlquote  # fetch_yahoo_history のローカル変数 quote と衝突回避

import httpx
import openpyxl
import pandas as pd
from sqlalchemy import func as sqla_func, text as sqla_text
from sqlalchemy.exc import SQLAlchemyError

from database import (
    Company, FinancialRecord, MacroData,
    StockPriceDaily, StockPriceWeekly, DAILY_WINDOW_DAYS,
    record_prices_batch, trim_daily, latest_prices, prices_on_or_after,
    upsert_macro_batch, sync_active_status, db_timeouts,
    get_setting, upsert_setting, KEY_JQUANTS_PENDING_ADJ, KEY_SCALE_BAND_VERDICTS,
    KEY_YAHOO_SCALE_REJECTIONS,
    upsert_jquants_adj_factor_events,
)

# 設定定数・log。スター import だと ruff が未定義名（F821）を検出できないので名前を明示する（#824）。
from collector_utils import (
    BULK_UPDATE_CHUNK, DELISTED_RETRY_INTERVAL_DAYS, DELISTED_STALE_DAYS,
    HEAVY_STATEMENT_TIMEOUT, JQUANTS_BACKFILL_DAYS, JQUANTS_ENDPOINT,
    JQUANTS_MASTER_ENDPOINT, JQUANTS_MAX_CONSECUTIVE_FORBIDDEN, JQUANTS_RATE_SLEEP,
    JQuantsAccessError, JQuantsOutOfCoverage, JST, LOCAL_STEP_ACCEPTED, LOCAL_STEP_RATIO,
    LOCAL_STEP_RETURN_BARS, MACRO_SPIKE_MAX_RUN,
    MACRO_SPIKE_NEIGHBOR_TOL, MACRO_SPIKE_RATIO, MARKET_CLOSE_JST, MAX_GAP_DAYS,
    NIGHTLY_PRICE_BREAK_PROBE_MONTHS, OFFICIAL_SCALE_WRITABLE_UNTIL, PRICE_BATCH_MAX_ATTEMPTS,
    PRE_LISTING_CHECK_FROM, PRICE_BATCH_RETRY_SLEEP, PRICE_BREAK_ACCEPTED,
    PRICE_BREAK_MAX_REPAIR, PRICE_BREAK_PROBE_MONTHS, PRICE_BREAK_THRESHOLD,
    PRICE_COMMIT_BATCH, PRICE_REFRESH_TAIL_DAYS, PROGRESS_REPORT_BATCH,
    ROUNDTRIP_MAX_GAP_DAYS, ROUNDTRIP_MIN_GAP_DAYS, ROUNDTRIP_NET_TOL, ROUNDTRIP_THRESHOLD,
    SCALE_BREAK_RATIO, SESSION_SANITY_DAYS, YAHOO_BACKFILL_PROGRESS_BATCH,
    YAHOO_STOCK_CONCURRENCY, YAHOO_STOCK_RATE_SLEEP, classify_jquants_forbidden,
    first_scale_break, is_common_stock_code, is_scale_break, log, merge_with_anchor,
    parse_jquants_coverage, same_price_scale, scale_keep_mask, yahoo_guard_kwargs,
    yahoo_ticker,
)
# 企業イベントの知識（公式 AdjFactor の判定・登録済みスピンオフ）は台帳が唯一の源（#746・ADR-0062）。
from corporate_actions import (REGISTERED_SPLITS, WITHHELD_OFFICIAL_ADJUSTMENTS, adj_factor_event, before_spinoff_ex_date,
                               load_jquants_adj_factor_events, snap_to_canonical, spinoff_factor)


# `C ÷ AdjC` を残す日に要る、普通株の社数の下限（#1357）。東証の普通株は約 3,700 社で、応答はページに分かれる。
# 途中で切れた日を残すと、載らなかった社の分割が「無かった」ことになる（エラーは出ない）。
PENDING_ADJ_MIN_COMPANIES = 3000
# 最新の日に値の無い社（取引の無い日は公式の終値が無い）を埋めるときに見る営業日の数（最新の日を含む・#1359）。
# 夜間の catchup が 1 回に受け取る日数の範囲で決めた＝API 呼び出しは増えない。
PENDING_ADJ_DAYS = 5


def pending_adj_snapshot(days, official: dict) -> Optional[dict]:
    """受け取った営業日の `(日付, {edinet_code: (C, AdjC)})`（昇順）を、残す形へ直す（#1357・純関数）。

    残す日は最後の日。その日の社数が足りなければ None。

    `C ÷ AdjC` は「その日より後の調整の積」（株数比の向き: 1:2 分割なら 2.0）。エンバーゴ（直近 12 週）の中の
    分割も入っているのは、`AdjC` だけは過去の行へ遅れなく遡って反映されるため（2026-12-02 の実測: 9/9 の行で
    名前の分かっている 10 社すべてが知られている比と一致・#1336）。食い違わない社は持たない。

    最後の日に値の無い社は、その前の日の値で埋める（#1359）。埋めないと、取引の無い日に当たった晩だけ補正が
    外れて翌晩に戻る（失敗としては現れない）。**比は必ず「残す日より後」の分にそろえる**——値の日と残す日の間の
    調整は、台帳が期日つきの公式（`official`）から掛けるので、ここで割り戻さないと同じ分割を 2 回掛ける。
    `official` は台帳と同じ表（`load_jquants_adj_factor_events`）を渡す。`AdjC` と DB の株価を照らすのは値の日
    なので、その日を `price_date` に残す。
    """
    if not days or len(days[-1][1]) < PENDING_ADJ_MIN_COMPANIES:
        return None
    as_of, latest = days[-1]
    ratios = {ec: {"ratio": c / a, "adj_close": a} for ec, (c, a) in latest.items() if not same_price_scale(c, a)}
    seen = set(latest)
    for day, closes in reversed(days[:-1]):
        for ec, (c, a) in closes.items():
            if ec in seen:
                continue
            seen.add(ec)
            for d, f in official.get(ec, ()):
                if day < d <= as_of and f > 0:
                    c *= f
            if not same_price_scale(c, a):
                ratios[ec] = {"ratio": c / a, "adj_close": a, "price_date": day}
    return {"version": 2, "as_of": as_of, "n_companies": len(latest), "ratios": dict(sorted(ratios.items()))}


def record_pending_adj(db, snapshot: dict) -> bool:
    """`pending_adj_snapshot` を `app_settings` へ丸ごと置き換えて残す。書いたら True。

    **古い日で新しい日を上書きしない**——手動の収集（過去の日付の取り直し）も同じ関数を通る。
    """
    raw = get_setting(db, KEY_JQUANTS_PENDING_ADJ)
    if raw is not None and str(json.loads(raw).get("as_of", "")) > snapshot["as_of"]:
        return False
    upsert_setting(db, KEY_JQUANTS_PENDING_ADJ, json.dumps(snapshot, ensure_ascii=False))
    return True


async def _save_price_batch_with_retry(db, batch: list) -> int:
    """1バッチを保存する。失敗しても数回粘る（#470）。

    保存の失敗は**そのバッチの株価が丸ごと落ちる**が、以前は warning 1行で先へ進んでいた。
    2026-08-08 の夜間 run では pooler 枯渇（ECHECKOUTTIMEOUT）2回と statement_timeout 1回が
    この経路で起き、鮮度の穴が静かに残った。どちらも一過性なので待って再試行する。
    全試行を使い切ったときだけ、従来どおり warning を残して次バッチへ進む
    （1バッチの取りこぼしで収集全体を落とさない方針は維持）。
    """
    for attempt in range(1, PRICE_BATCH_MAX_ATTEMPTS + 1):
        try:
            with db_timeouts(db, statement=HEAVY_STATEMENT_TIMEOUT):
                return record_prices_batch(db, batch, trim=False)
        except Exception as e:
            db.rollback()   # aborted transaction をリセット。次の試行・trim_daily を救済
            if attempt == PRICE_BATCH_MAX_ATTEMPTS:
                log.warning("株価バッチ保存失敗（%d回試行して断念・%d件）: %s",
                            attempt, len(batch), e)
                return 0
            wait = PRICE_BATCH_RETRY_SLEEP * attempt
            log.warning("株価バッチ保存失敗（%d/%d・%d秒後に再試行）: %s",
                        attempt, PRICE_BATCH_MAX_ATTEMPTS, wait, e)
            await asyncio.sleep(wait)
    return 0


async def _price_collection_driver(db, batch_gen) -> tuple[bool, int]:
    """
    Provider-agnostic driver: iterates batch_gen, saves each batch via
    record_prices_batch, calls trim_daily when done.

    batch_gen yields list[dict] of price records, or None as a cancellation
    sentinel (triggers early return with cancelled=True).
    Returns (cancelled, total_inserted).
    """
    total = 0
    async for batch in batch_gen:
        if batch is None:   # cancellation sentinel from generator
            db.commit()
            return True, total
        if batch:
            total += await _save_price_batch_with_retry(db, batch)
    with db_timeouts(db, statement=HEAVY_STATEMENT_TIMEOUT):
        trim_daily(db)      # 全社横断 DELETE。件数次第で 2min を超えうる
    return False, total


async def _jquants_fetch_date(session: httpx.AsyncClient, api_key: str, date_str: str) -> list:
    """date_str (YYYY-MM-DD) の全銘柄 OHLCV を返す（ページネーション対応）。
    V2 API: x-api-key ヘッダーで認証。レスポンスキーは "data"、フィールドは O/H/L/C/Vo。
    400 = 非営業日 → 空リストで正常終了。ただしボディにカバレッジ窓の文言があれば
          契約窓の外側（過去側・エンバーゴ側の両端）→ JQuantsOutOfCoverage を送出（#462）。
    403 = 契約失効／プラン対象外／URL 不在 → JQuantsAccessError を送出（#412・#461・#462）。
    429 = レート制限 → 90秒待って1回だけ再試行。それでも429 なら skip。
    """
    headers = {"x-api-key": api_key}
    rows = []
    pagination_key = None
    while True:
        params: dict = {"date": date_str}
        if pagination_key:
            params["pagination_key"] = pagination_key
        r = await session.get(JQUANTS_ENDPOINT, headers=headers, params=params, timeout=30)
        if r.status_code == 429:
            # 指数バックオフは429リトライがクォータを浪費するため使わない。
            # 90秒待って1回だけ再試行（60s ウィンドウが確実にリセットされる余裕）。
            log.warning(f"J-Quants 429: {date_str} → 90秒後に再試行")
            await asyncio.sleep(90)
            r = await session.get(JQUANTS_ENDPOINT, headers=headers, params=params, timeout=30)
            if r.status_code == 429:
                log.error(f"J-Quants 429: {date_str} → 再試行も429、スキップ")
                return []
        if r.status_code == 403:
            # 403 の3分類（契約失効／プラン対象外／URL 不在）はボディの文言でしか区別できない。
            # どれも日付非依存なので呼び出し側は打ち切ってよい（#461・#462）。
            body = r.text or ""
            raise JQuantsAccessError(
                date_str, reason=classify_jquants_forbidden(body), message=body[:200])
        if r.status_code in (400, 404):
            # 400 は「非営業日」と「契約窓の外側」の両方で返る。**同一視しない**（#462）:
            # 窓外を祝日扱いにすると、エンバーゴにかかる約60営業日が 1日20秒を払いながら
            # ログ上は祝日と区別できずに消える。窓が読めたら呼び出し側で以降をクリップする。
            cover_from, cover_to = parse_jquants_coverage(r.text or "")
            if cover_from:
                raise JQuantsOutOfCoverage(date_str, cover_from, cover_to)
            break  # 非営業日
        r.raise_for_status()
        data = r.json()
        rows.extend(data.get("data", []))
        pagination_key = data.get("pagination_key")
        if not pagination_key:
            break
        await asyncio.sleep(JQUANTS_RATE_SLEEP)  # ページ間もレート制限を考慮
    return rows


async def _jquants_fetch_code(session: httpx.AsyncClient, api_key: str, code: str,
                              date_from: str, date_to: str) -> list:
    """1銘柄ぶんの日次バーを期間指定で返す（#466）。`code` は5桁（普通株は末尾0）。

    **v2 は `code=` で銘柄単位の履歴を返す。** `_jquants_fetch_date` の日付単位経路しか
    無かったため、#466 本文は「日付単位の窓全走査（523営業日 × JQUANTS_RATE_SLEEP=20秒
    ≒ 174分）が公式値を取る唯一の経路」と書いていたが、**これは v1 時点の記述**である。
    銘柄単位なら12社を12リクエスト（約4分）で取れる。

    返る行には **`AdjFactor`（JPX 公式の調整係数）** が入る。`AdjFactor != 1.0` の日が
    企業イベント日で、値が比率そのもの。**株価比から分割比を推測してはいけない**——
    #466 の調査で、公式イベントが無いのに株価が 5/6 ずれている銘柄（E32779）が実在すると
    分かっている。**逆に `AdjFactor` が持たない企業イベントもある**: 株式分配型スピンオフは
    公式が調整せず Yahoo が調整する（E02086・#568・`corporate_actions.SPINOFF_ADJUSTMENTS`）。

    エラー処理は `_jquants_fetch_date` と同じ規約に揃える（429 は90秒待って1回だけ再試行・
    403 は `classify_jquants_forbidden` で分類して送出・400 は窓外なら
    `JQuantsOutOfCoverage`）。**揃えないと、片方だけ知っている失敗の形が出たときに
    握りつぶす。**
    """
    headers = {"x-api-key": api_key}
    rows: list = []
    pagination_key = None
    while True:
        params: dict = {"code": code, "from": date_from, "to": date_to}
        if pagination_key:
            params["pagination_key"] = pagination_key
        r = await session.get(JQUANTS_ENDPOINT, headers=headers, params=params, timeout=30)
        if r.status_code == 429:
            log.warning(f"J-Quants 429: {code} → 90秒後に再試行")
            await asyncio.sleep(90)
            r = await session.get(JQUANTS_ENDPOINT, headers=headers, params=params, timeout=30)
            if r.status_code == 429:
                log.error(f"J-Quants 429: {code} → 再試行も429、スキップ")
                return []
        if r.status_code == 403:
            body = r.text or ""
            raise JQuantsAccessError(
                code, reason=classify_jquants_forbidden(body), message=body[:200])
        if r.status_code in (400, 404):
            cover_from, cover_to = parse_jquants_coverage(r.text or "")
            if cover_from:
                raise JQuantsOutOfCoverage(code, cover_from, cover_to)
            break   # 該当なし（上場前・廃止後など）
        r.raise_for_status()
        data = r.json()
        rows.extend(data.get("data", []))
        pagination_key = data.get("pagination_key")
        if not pagination_key:
            break
        await asyncio.sleep(JQUANTS_RATE_SLEEP)
    return rows


async def _fetch_jquants_equity_master(session: httpx.AsyncClient, api_key: str) -> tuple:
    """J-Quants /equities/master から上場銘柄集合と、そのマスタの as-of 日を返す。

    戻り値: `(active_codes: set[str], as_of: Optional[str])`。

    v1 の `/markets/listed/info` は **v2 に存在しない**（403 `The requested endpoint does not
    exist`）。#425 はこの 403 を「無料プランに権限が無い」と読んだが、2026-08-08 に契約有効な
    状態で叩き直したところ本文は URL 不在を言っており、誤読だった（#462）。後継が本関数の
    `/equities/master` で、実測 4,446銘柄を返す。

    **発行済株式数は master に無い**（Code/CoName/Mkt/Mrgn/ProdCat/S17/S33/ScaleCat/Date のみ）。
    issued_shares は `/fins/summary` の ShOutFY 経由（collector_disclosures）で取る。

    **マスタもエンバーゴされる**（#463）。レコードの `Date` は実測で「今日−84日」＝契約窓の
    上端であり、それより後に新規上場した銘柄は載らない。呼び出し側はこの as-of を
    `sync_active_status` へ渡し、**as-of より後に取引のある銘柄を delisted 判定から外す**こと。
    渡さないと IPO 直後の銘柄が「マスタに無い＝廃止」と誤判定される。

    取得失敗時は `(set(), None)`。呼び出し側は空なら同期をスキップする（全件 delisted 化の防止）。
    """
    headers = {"x-api-key": api_key}
    empty = (set(), None)
    try:
        r = await session.get(JQUANTS_MASTER_ENDPOINT, headers=headers, timeout=30)
        if r.status_code == 429:
            await asyncio.sleep(90)
            r = await session.get(JQUANTS_MASTER_ENDPOINT, headers=headers, timeout=30)
        if r.status_code == 403:
            reason = classify_jquants_forbidden(r.text or "")
            log.error(
                f"J-Quants /equities/master が 403（reason={reason}）: {(r.text or '')[:200]}"
            )
            return empty
        if not r.is_success:
            log.warning(f"J-Quants /equities/master 取得失敗 status={r.status_code}")
            return empty
        active_codes: set = set()
        as_of: Optional[str] = None
        for item in r.json().get("data", []):
            code = str(item.get("Code", ""))
            if code:
                active_codes.add(code[:4])   # J-Quants は5桁コード。先頭4桁が証券コード
            d = item.get("Date")
            if d and (as_of is None or d > as_of):
                as_of = d
        if as_of:
            log.info(f"J-Quants /equities/master: {len(active_codes)}銘柄（as-of {as_of}）")
        return active_codes, as_of
    except Exception as e:
        log.warning(f"J-Quants /equities/master 例外: {e}")
        return empty


def _update_issued_shares(db, sec_to_edinet: dict, issued_shares_map: dict) -> int:
    """companies.issued_shares を J-Quants 値で更新し、
    financial_records.issued_shares が NULL の最新レコードにも補完する。
    戻り値: 更新した companies 行数。

    入力元は `/fins/summary` の ShOutFY（collector_disclosures 側で収集・#462）。主経路は
    XBRL パースで、本関数は NULL のときだけ埋める副経路である点は変わらない。
    """
    updated = 0
    for sec_code, shares in issued_shares_map.items():
        edinet_code = sec_to_edinet.get(sec_code)
        if not edinet_code or shares <= 0:
            continue
        rows = db.query(Company).filter(Company.edinet_code == edinet_code).all()
        for co in rows:
            co.issued_shares = shares
            updated += 1

    if updated:
        db.flush()
        # 最新の financial_record で issued_shares が NULL のものを J-Quants 値で補完
        from sqlalchemy import text as _text
        # エイリアスは `AS` を明示する（SQLite は `UPDATE t alias` を受け付けない）。
        # listed/info 経路の頃はテストで常に空 map だったためこの SQL は SQLite を通っておらず、
        # 入力元を /fins/summary へ移した #462 で初めて露見した。
        db.execute(_text("""
            UPDATE financial_records AS fr
            SET issued_shares = c.issued_shares
            FROM companies AS c
            WHERE fr.edinet_code = c.edinet_code
              AND c.issued_shares IS NOT NULL
              AND fr.issued_shares IS NULL
              AND fr.year = (
                  SELECT MAX(fr2.year)
                  FROM financial_records fr2
                  WHERE fr2.edinet_code = fr.edinet_code
              )
        """))
        db.commit()
        log.info(f"J-Quants 発行済株式数: {updated}社を companies に更新")
    return updated


async def collect_stock_price_history_jquants(
    db,
    days_back: int = 14,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    on_progress: Optional[Callable] = None,
    cancel_check: Optional[Callable] = None,
) -> dict:
    """J-Quants API から日次 OHLCV を日付単位で取得し ON CONFLICT UPDATE で保存する。
    J-Quants は JPX 公式データのため、Yahoo 由来レコードより優先して上書きする。
    1回のリクエストで全銘柄のデータが取得できる。
    date_from/date_to を指定した場合はその範囲を使用し、省略時は days_back から計算する。
    プロバイダー固有ロジック（J-Quants 日付単位フェッチ）を _jquants_batch_gen に分離し、
    _price_collection_driver の共通フレームで DB 保存・trim を一元管理する。
    株式分割・併合を遡及反映した調整後値（Adj* フィールド）を使用する（Issue #314）。
    Yahoo（バックフィル経路）も調整済み系列のため、ソース間の整合性が取れる。
    """
    api_key = os.environ.get("JQUANTS_API_KEY", "")
    if not api_key:
        raise ValueError("環境変数 JQUANTS_API_KEY が未設定です")

    today  = date.today()
    _from  = date_from if date_from is not None else (today - timedelta(days=days_back))
    _to    = date_to   if date_to   is not None else today
    # **エンバーゴ日数を静的に決め打ちして窓を切らない**（#462）。無料プランは直近約12週を
    # 配信しないが、この値をコード側に固定すると、プランやエンバーゴが変わったときに
    # **取れるはずのデータを黙って捨てる**（INFO ログは平常時と区別がつかない）＝#438/#461 と
    # 同型の静かな劣化。代わりに窓は毎回 API から学習する（下の JQuantsOutOfCoverage）。
    # 追加コストは境界を1日踏む 1リクエスト（20秒）だけで、残りの窓外日は叩かずに飛ばせる。
    span   = (_to - _from).days + 1
    # 土日は J-Quants も空を返すのでスキップして API コール数を削減
    dates = [
        (_from + timedelta(days=i)).strftime("%Y-%m-%d")
        for i in range(span)
        if (_from + timedelta(days=i)).weekday() < 5
        and (_from + timedelta(days=i)) <= _to
    ]

    # sec_code (4桁) → edinet_code のルックアップ（全社一括で1回のみ）
    sec_to_edinet: dict = {
        row.sec_code: row.edinet_code
        for row in db.query(Company.sec_code, Company.edinet_code)
        .filter(Company.sec_code.isnot(None))
        .all()
    }

    total = len(dates)
    # forbidden: 403 で読み飛ばした日数（Issue #412）
    # no_subscription: 403 のボディが契約失効を明示した日数（#461）
    # aborted_days: 連続 403 の早期打ち切りで**叩かずに飛ばした**日数（#461）
    # out_of_coverage: 契約窓の外側（400＋covers 文言）としてスキップした日数（#462）。
    #   403 とは別集合＝**平常運転**（無料プランのエンバーゴ・遡及上限）であり異常ではない。
    # scale_mismatch: AdjC が未調整 C と食い違うため**書かずに捨てた**行数（#620）。
    #   0 以外は異常ではなく「Yahoo と JPX で調整の中身が違う社が居る」という平常の観測。
    # scale_unknown: `C` が無く突き合わせられなかった行数。実 API は必ず返すので、
    #   ここが伸びるのは API 仕様の変化＝**別の打ち手が要る**ため mismatch と分けて数える。
    # spinoff_unadjusted: 登録済みスピンオフの権利落ち日より前の日付として**書かずに捨てた**
    #   行数（#651）。`AdjC == C` のまま scale_mismatch を素通りする行なので、別に数える。
    fetch_stats = {"forbidden": 0, "no_subscription": 0, "aborted_days": 0,
                   "out_of_coverage": 0, "scale_mismatch": 0, "scale_unknown": 0,
                   "spinoff_unadjusted": 0}
    # 捨てた社（行ではなく社で数えたいのでここに溜める）。件数はログと戻り値に必ず出す——
    # 弾いた社は「公式値による是正の機会を失う」側に倒れるので、黙って捨てると
    # 「なぜこの社だけ古い誤りが残るのか」を後から追えない。
    scale_mismatch_ecs: set = set()
    spinoff_unadjusted_ecs: set = set()
    # 公式 `AdjFactor` のイベント（#661）。{(edinet_code, 日付): (AdjFactor, 5桁コード)}。
    # 応答には全銘柄ぶん載っているのに捨てていた値で、分割補正の第2経路が最新年の倍率に使う。
    adj_events: dict = {}
    # 受け取った営業日の `(日付, {edinet_code: (C, AdjC)})`（#1357）。持つのは直近の数日ぶんだけ（手動の全期間の
    # 収集で 2 年ぶんを溜めない）。`dates` は昇順なので最後が最新。社数の足りた日だけを入れる。
    pending_days: deque = deque(maxlen=PENDING_ADJ_DAYS)

    async def _jquants_batch_gen(session):
        completed = 0
        last_req_time: float = 0.0
        consecutive_forbidden = 0
        # 400 のボディから学習した契約窓（#462）。1日でも窓外を踏めば以降は HTTP を投げずに
        # 判定できるため、エンバーゴ日数を静的に持たなくても空振りは1リクエストで済む。
        cover_from: Optional[str] = None
        cover_to: Optional[str] = None
        for date_str in dates:
            # 連続 403 が続いたら残りを叩かない（#461）。失効・権限喪失は全日 403 になり、
            # 1日ごとに JQUANTS_RATE_SLEEP=20秒 を待つため窓の長さぶん丸ごと捨てることになる。
            if consecutive_forbidden >= JQUANTS_MAX_CONSECUTIVE_FORBIDDEN:
                fetch_stats["aborted_days"] = total - completed
                reason = ("契約失効（No active subscription）"
                          if fetch_stats["no_subscription"] else "403が連続（要 URL/権限確認）")
                log.warning(
                    f"J-Quants: {consecutive_forbidden}日連続で403のため残り "
                    f"{fetch_stats['aborted_days']}日の取得を打ち切る（{reason}）"
                )
                if on_progress:
                    on_progress(completed, total,
                                f"[打ち切り] 403が{consecutive_forbidden}日連続（{reason}）"
                                f"・残り{fetch_stats['aborted_days']}日をスキップ")
                return
            if cancel_check and cancel_check():
                if on_progress:
                    on_progress(completed, total, f"[停止] ユーザーによる停止（{completed}/{total}日処理済み）")
                db.commit()
                yield None   # cancellation sentinel → driver returns early
                return

            # 学習済みの契約窓の外なら叩かない（#462）。**sleep も払わない**のがこの分岐の目的で、
            # 叩いてから 400 を受けると 1日あたり JQUANTS_RATE_SLEEP を捨てることになる。
            if cover_from and not (cover_from <= date_str <= cover_to):
                fetch_stats["out_of_coverage"] += 1
                completed += 1
                if on_progress:
                    on_progress(completed, total,
                                f"[{completed}/{total}] {date_str} スキップ（契約窓外）")
                yield []
                continue

            # リクエスト開始間隔を最低 JQUANTS_RATE_SLEEP 秒に保つ（高速な祝日レスポンス後も適用）
            if completed > 0:
                elapsed = asyncio.get_event_loop().time() - last_req_time
                wait = JQUANTS_RATE_SLEEP - elapsed
                if wait > 0:
                    await asyncio.sleep(wait)

            last_req_time = asyncio.get_event_loop().time()
            try:
                quote_rows = await _jquants_fetch_date(session, api_key, date_str)
            except JQuantsOutOfCoverage as e:
                # 契約窓の外側（400＋covers 文言）＝平常運転（#462）。窓を学習して以降は
                # 叩かずに飛ばす。例外を伝播させると 730日窓の下限日で必ず落ちる。
                if cover_from is None:
                    cover_from, cover_to = e.cover_from, e.cover_to
                    log.info(
                        f"J-Quants の契約カバレッジ窓を検出: {cover_from} 〜 {cover_to}"
                        f"（{date_str} が窓外）。以降の窓外の日付はリクエストせずスキップする"
                    )
                fetch_stats["out_of_coverage"] += 1
                completed += 1
                if on_progress:
                    on_progress(completed, total,
                                f"[{completed}/{total}] {date_str} スキップ（契約窓外）")
                yield []
                continue
            except JQuantsAccessError as e:
                # 403＝契約失効／プラン対象外／URL 不在のいずれか（#462）。**カバレッジ境界は
                # ここに来ない**（境界は 400）。例外を伝播させると収集全体が落ちるため欠測扱いで
                # 継続し、連続したら上の分岐で打ち切る（Issue #412・#461）。
                fetch_stats["forbidden"] += 1
                consecutive_forbidden += 1
                completed += 1
                if e.no_subscription:
                    # 契約失効は他の 403 と別物＝**平常運転と読み違えない文言で出す**（#461）
                    fetch_stats["no_subscription"] += 1
                    log.error(
                        f"J-Quants 403: {date_str} — 契約が有効でない"
                        f"（No active subscription）。カバレッジではなく購読状態の問題"
                    )
                else:
                    log.warning(
                        f"J-Quants 403: {date_str} をスキップ（reason={e.reason}）: {e.message}"
                    )
                if on_progress:
                    on_progress(completed, total,
                                f"[{completed}/{total}] {date_str} スキップ（403 {e.reason}）")
                yield []
                continue
            consecutive_forbidden = 0
            completed += 1

            if not quote_rows:
                if on_progress:
                    on_progress(completed, total, f"[{completed}/{total}] {date_str} スキップ（非営業日）")
                yield []
                continue

            records = []
            day_closes: dict = {}
            for q in quote_rows:
                code        = str(q.get("Code", ""))
                sec_code    = code[:4]   # J-Quants は "13010"（5桁）→ 先頭4桁が証券コード
                edinet_code = sec_to_edinet.get(sec_code)
                if not edinet_code:
                    continue
                # 公式のイベントは**価格行の選別より前に**溜める（#661）。分割の前後は
                # 下の `AdjC != C` で価格行を捨てる日と重なりやすく、選別の後ろで拾うと
                # ちょうど欲しい行を落とす。普通株（末尾0）だけ——優先株の係数を普通株の
                # 社へ付けない（#465 と同じ理由）。
                _f = adj_factor_event(q)
                if _f is not None and is_common_stock_code(code) and q.get("Date"):
                    adj_events[(edinet_code, str(q["Date"])[:10])] = (_f, code)
                # 下の選別（`AdjC != C` を捨てる）より前に、比を溜める（#1357）。普通株だけなのは上と同じ理由。
                if is_common_stock_code(code) and q.get("C") and q.get("AdjC"):
                    day_closes[edinet_code] = (float(q["C"]), float(q["AdjC"]))
                # V2: AdjC 等は株式分割・併合を遡及反映した調整後値（Issue #314）。
                # 未調整の C/O/H/L/Vo を使うと分割日を境に系列が段差になりリターン計算が破綻する。
                close_val = q.get("AdjC")
                if close_val is None:
                    continue   # close は nullable=False のためスキップ
                # 調整後 AdjC が未調整 C と食い違う行は**書かない**（#620）。食い違いは
                # 「この行より後に JPX の調整イベントがある」ことを示すが、同じ `close` 列を
                # 毎晩埋める Yahoo が同じ調整を持つ保証は無い（Yahoo は 1:1.2 のような
                # 無償割当を splits として持たない・#466）。書くと1つの列に2つのスケールが
                # 日付で交互に入り、**帯の両端に企業イベントではない段差**ができる。
                # どちらの値も妥当な株価なので upsert は成功し、行数も鮮度も正常に見える
                # ＝この壊れ方はエラーとして現れない。
                # 判定は返ってきた行の中だけで完結させる（DB の既存値は前夜までの上書きで
                # 既に汚れている可能性があり、基準にすると自己参照になる）。
                if q.get("C") is None:
                    # 比較する相手が無い＝判定できない。**「食い違い」とは別に数える**——
                    # 同じ箱に入れると、API が `C` を返さなくなった日に「調整差のある社が
                    # 全社へ広がった」と読めてしまい、打ち手を取り違える。
                    fetch_stats["scale_unknown"] += 1
                    continue
                if not same_price_scale(q.get("C"), close_val):
                    fetch_stats["scale_mismatch"] += 1
                    scale_mismatch_ecs.add(edinet_code)
                    continue
                # 登録済みスピンオフの権利落ち日より前の日付も**書かない**（#651）。公式は
                # スピンオフを調整しない（`AdjC == C`）ので上の選別を素通りするが、Yahoo は
                # 権利落ち日より前へ係数を掛けている＝書けば同じ列に2つのスケールが入る。
                # **係数を掛けて書かない**のは、登録の誤りを本番の株価へ入れないため。
                # 手動収集（`/api/collect/jquants/start`・`_pipeline_gh.py`）も同じ生成器を通る。
                if before_spinoff_ex_date(edinet_code, q.get("Date", "")):
                    fetch_stats["spinoff_unadjusted"] += 1
                    spinoff_unadjusted_ecs.add(edinet_code)
                    continue
                try:
                    records.append({
                        "edinet_code": edinet_code,
                        "sec_code":    sec_code,
                        "jq_code":     code,   # 5桁のまま保持（種類株の判別に使う・#465）
                        "trade_date":  q["Date"],
                        "open":        float(q["AdjO"])  if q.get("AdjO")  is not None else None,
                        "high":        float(q["AdjH"])  if q.get("AdjH")  is not None else None,
                        "low":         float(q["AdjL"])  if q.get("AdjL")  is not None else None,
                        "close":       float(close_val),
                        "volume":      float(q["AdjVo"]) if q.get("AdjVo") is not None else None,
                    })
                except (KeyError, ValueError, TypeError):
                    continue

            if len(day_closes) >= PENDING_ADJ_MIN_COMPANIES:
                pending_days.append((date_str, day_closes))

            # 同一 edinet_code に複数の J-Quants コードが対応する場合（優先株等）に
            # ON CONFLICT DO UPDATE の CardinalityViolation を防ぐため重複排除。
            # **先着勝ちにはしない**（#465）: 5桁コードは末尾0が普通株で、それ以外は別クラス。
            # 到着順に依存すると優先株の終値が普通株の枠に入る（実測で 9434/5076/2593 が該当）。
            best: dict = {}
            for rec in records:
                ec, cur = rec["edinet_code"], best.get(rec["edinet_code"])
                if cur is None or (is_common_stock_code(rec["jq_code"])
                                   and not is_common_stock_code(cur["jq_code"])):
                    best[ec] = rec
            deduped = list(best.values())   # dict は挿入順を保つ＝出力順も決定的

            if on_progress:
                on_progress(completed, total, f"[{completed}/{total}] {date_str} {len(deduped)}件")
            yield deduped

    async with httpx.AsyncClient(timeout=60) as session:
        cancelled, upserted_total = await _price_collection_driver(db, _jquants_batch_gen(session))
        # 価格収集と同じセッションで現在の上場銘柄集合も取得（API キー共用）
        active_codes, master_as_of = await _fetch_jquants_equity_master(session, api_key)

    # 403 の切り分け（#412 → #425 で再設計 → #461 で失効を分離 → #462 で境界と分離）:
    # **403 はカバレッジ境界を意味しない**。契約窓の外側は 400（`JQuantsOutOfCoverage`）で、
    # ここに来る 403 は契約失効／プラン対象外／URL 不在のいずれか＝日付を変えても直らない。
    # #412 / #425 が「403＝カバー範囲外」と読んだ観測は、実際には契約失効だった（#461）。
    #
    # J-Quants（収集元A）の失敗で例外を投げない方針は #425 のまま維持する。同じキーに依存
    # しない Yahoo ギャップ補完（収集元B・株価鮮度の実質唯一の担い手）まで巻き添えで
    # ブロックするのは誤りだからで、継続可否は呼び出し側が結果を見て決める。
    attempted = fetch_stats["forbidden"] + fetch_stats["aborted_days"]
    all_forbidden = bool(total) and attempted == total
    if fetch_stats["out_of_coverage"]:
        # 平常運転（無料プランのエンバーゴ・遡及上限）なので INFO。403 とは別集計にする（#462）
        log.info(
            f"J-Quants: {fetch_stats['out_of_coverage']}/{total}日を契約窓の外側としてスキップ"
        )
    if fetch_stats["scale_mismatch"]:
        # 平常の観測（異常ではない）。ただし社数が増えたら「Yahoo が別の社の調整を
        # 落とし始めた」合図なので、代表コードまで出して追えるようにする（#620）。
        _sample = ", ".join(sorted(scale_mismatch_ecs)[:5])
        log.info(
            f"J-Quants: AdjC が未調整 C と食い違う {fetch_stats['scale_mismatch']}行"
            f"（{len(scale_mismatch_ecs)}社）を書かずにスキップ（例: {_sample}）。"
            "Yahoo と調整の中身が違う社＝同じ列へ別スケールを書かないための選別（#620）"
        )
    if fetch_stats["spinoff_unadjusted"]:
        # 平常の観測（登録済みの社の権利落ち前が取得範囲に入っただけ）。#651
        _sample = ", ".join(sorted(spinoff_unadjusted_ecs)[:5])
        log.info(
            f"J-Quants: 登録済みスピンオフの権利落ち前 {fetch_stats['spinoff_unadjusted']}行"
            f"（{len(spinoff_unadjusted_ecs)}社）を書かずにスキップ（例: {_sample}）。"
            "公式 AdjC はスピンオフを調整しない＝Yahoo のスケールと食い違うための選別（#651）"
        )
    if fetch_stats["scale_unknown"]:
        # 実 API は `C` を必ず返す。ここが伸びるのは応答仕様が変わった合図で、
        # 放っておくと catchup が**静かに何も書かなくなる**（#620）。
        log.warning(
            f"J-Quants: 未調整 C を持たない {fetch_stats['scale_unknown']}行を"
            "スケール判定できず不採用。応答仕様を確認すること（#620）"
        )
    if fetch_stats["forbidden"]:
        log.warning(
            f"J-Quants 403: {fetch_stats['forbidden']}/{total}日をスキップ"
            + (f"（うち契約失効 {fetch_stats['no_subscription']}日）"
               if fetch_stats["no_subscription"] else "")
            + (f"・連続403で残り {fetch_stats['aborted_days']}日を打ち切り"
               if fetch_stats["aborted_days"] else "")
        )
        if fetch_stats["no_subscription"]:
            log.error(
                "J-Quants の契約が有効ではありません（No active subscription）。"
                "**日付を変えても取得できません**。株価鮮度は Yahoo ギャップ補完が維持しますが、"
                "上場状態同期 / 会社予想開示（＝issued_shares 補完）は止まります（Issue #461）"
            )
        elif all_forbidden and not cancelled:
            log.error(
                f"J-Quants が試行した全 {attempted} 日で 403 を返しました。403 は契約失効・"
                "プラン対象外・URL 不在のいずれかで、カバレッジ境界ではありません"
                "（境界は 400）。キーとエンドポイント URL を確認してください（Issue #462）"
            )

    # 現在の上場銘柄集合と companies.is_active を同期（廃止銘柄検知・Issue #315）。
    # 取得失敗時（active_codes 空）は同期をスキップし、既存の is_active を誤って
    # 全件 delisted 化しないようにする。
    # master_as_of を必ず渡す（#463）。マスタもエンバーゴされるため、as-of より後に上場した
    # 銘柄は載らず、渡さないと IPO 直後の銘柄が「載っていない＝廃止」と誤判定される。
    if active_codes:
        sync_result = sync_active_status(db, active_codes, master_as_of=master_as_of)
        if sync_result["delisted"] or sync_result["reactivated"]:
            log.info(
                f"上場状態同期: 新規delisted={sync_result['delisted']}件, "
                f"復帰={sync_result['reactivated']}件"
            )

    # 公式 AdjFactor のイベントを残す（#661・ADR-0055 決定4-5）。停止された回も取れた分は残す。
    # **ここで落ちても価格収集の結果は返す**——書けなかった晩は分割補正が「倍率待ち」のまま
    # 残るだけで（採らない側）、往復段差の検知へ渡す `scale_mismatch_companies` まで道連れに
    # しない。失敗は件数ではなく None で返し、「0件だった」と区別する。
    adj_factor_events: Optional[int] = 0
    if adj_events:
        try:
            adj_factor_events = upsert_jquants_adj_factor_events(db, [
                {"edinet_code": ec, "event_date": d, "adj_factor": f, "jq_code": c}
                for (ec, d), (f, c) in sorted(adj_events.items())])
            db.commit()
            log.info(f"J-Quants: 公式 AdjFactor のイベント {adj_factor_events}件"
                     f"（{len({ec for ec, _ in adj_events})}社）を残した（#661）")
        except SQLAlchemyError as e:
            db.rollback()
            adj_factor_events = None
            log.error(f"J-Quants: 公式 AdjFactor のイベント {len(adj_events)}件を保存できなかった"
                      f"（分割補正の最新年は倍率待ちのまま残る・#661）: {e}")

    # 受け取った最新の営業日の `C ÷ AdjC` を残す（#1357）。扱いは上の AdjFactor と同じ——書けなかった晩は前に
    # 残した値のまま台帳が動く（新しい分割が 1 晩遅れて入るだけ）。失敗は None で返し「残す日が無かった」と分ける。
    pending_adj: Optional[str] = ""
    if pending_days:
        try:
            # 間の分割を割り戻すので、今夜の公式イベントを書いた後に読む（#1359）。
            snapshot = pending_adj_snapshot(list(pending_days), load_jquants_adj_factor_events(db))
            pending_adj = snapshot["as_of"] if snapshot and record_pending_adj(db, snapshot) else ""
            if pending_adj:
                filled = [f"{ec}@{v['price_date']}" for ec, v in snapshot["ratios"].items() if "price_date" in v]
                log.info(f"J-Quants: {snapshot['as_of']} の C÷AdjC を残した（{snapshot['n_companies']}社のうち"
                         f"食い違い {len(snapshot['ratios'])}社＝その日より後に調整がある・#1357"
                         f"・取引が無く前の日の値で埋めた社 {', '.join(filled) or 'なし'}・#1359）")
        except (SQLAlchemyError, ValueError) as e:
            db.rollback()
            pending_adj = None
            log.error(f"J-Quants: {pending_days[-1][0]} の C÷AdjC を保存できなかった"
                      f"（分割直後の補正は前に残した値のまま・#1357）: {e}")

    if cancelled:
        return {"cancelled": True, "upserted": upserted_total,
                "forbidden": fetch_stats["forbidden"], "all_forbidden": all_forbidden,
                "no_subscription": fetch_stats["no_subscription"],
                "aborted_days": fetch_stats["aborted_days"],
                "out_of_coverage": fetch_stats["out_of_coverage"],
                "scale_mismatch": fetch_stats["scale_mismatch"],
                "scale_unknown": fetch_stats["scale_unknown"],
                "scale_mismatch_companies": sorted(scale_mismatch_ecs),
                "spinoff_unadjusted": fetch_stats["spinoff_unadjusted"],
                "spinoff_unadjusted_companies": sorted(spinoff_unadjusted_ecs),
                "adj_factor_events": adj_factor_events, "pending_adj": pending_adj}
    if on_progress:
        on_progress(total, total, f"[完了] {total}日処理・{upserted_total}件追加/更新")
    return {"cancelled": False, "upserted": upserted_total, "days": total,
            "forbidden": fetch_stats["forbidden"], "all_forbidden": all_forbidden,
            "no_subscription": fetch_stats["no_subscription"],
            "aborted_days": fetch_stats["aborted_days"],
            "out_of_coverage": fetch_stats["out_of_coverage"],
            "scale_mismatch": fetch_stats["scale_mismatch"],
            "scale_unknown": fetch_stats["scale_unknown"],
            "scale_mismatch_companies": sorted(scale_mismatch_ecs),
            "spinoff_unadjusted": fetch_stats["spinoff_unadjusted"],
            "spinoff_unadjusted_companies": sorted(spinoff_unadjusted_ecs),
            "adj_factor_events": adj_factor_events, "pending_adj": pending_adj}


def _update_market_data_latest(db) -> int:
    """point_in_time=False: 各社の最新レコードを最新株価（daily優先）で更新し、保存値が材料と
    合わなくなった通期の行を計算し直す。戻り値は前者の社数。"""

    subq = (
        db.query(
            StockPriceDaily.edinet_code,
            sqla_func.max(StockPriceDaily.trade_date).label("max_date"),
        )
        .group_by(StockPriceDaily.edinet_code)
        .subquery()
    )
    latest_price_rows = (
        db.query(StockPriceDaily.edinet_code, StockPriceDaily.close)
        .join(
            subq,
            (StockPriceDaily.edinet_code == subq.c.edinet_code)
            & (StockPriceDaily.trade_date == subq.c.max_date),
        )
        .all()
    )

    valid_ecs = [ec for ec, price in latest_price_rows if price and price > 0]
    latest_fin_by_ec = _fetch_latest_fin_by_ec(db, valid_ecs)

    # point_in_time 経路と同じく一括更新にする（#464）。夜間差分は約4,400社＝往復4,400回で、
    # GHA から回すと往復レイテンシだけで十数分を消費していた（#423 のチェーン所要に直撃）。
    pending: dict = {}
    for edinet_code, price in latest_price_rows:
        if price is None or price <= 0:
            continue
        latest = latest_fin_by_ec.get(edinet_code)
        if not latest:
            continue
        pending[latest.id] = _compute_market_values(
            price, latest.pl_eps, latest.bs_bps, latest.issued_shares,
            latest.bs_total_equity, latest.dps)

    _bulk_apply_market_values(db, pending)
    log.info(f"update_market_data_from_history: {len(pending)}社を更新")
    _refresh_stale_market_values(db)
    return len(pending)


def _period_end_closes(db, rows: list) -> dict:
    """通期の行の {id: 期末に最も近い週次終値}。前後 `MAX_GAP_DAYS` 日に足の無い行は入らない。

    **期末ごとに、その前後だけを読む。** 週次を期間でまとめて読むと約 150 万行になり、夜間の収集が既に
    使っている約 164 万行と合わせてプロセス予算の 300 万行（`db_egress`）を超える。期末ごとなら約 18 万行。
    """
    by_end: dict = defaultdict(list)
    for r in rows:
        if r.period_end:
            by_end[r.period_end].append(r)
    out: dict = {}
    for end, recs in by_end.items():
        closes: dict = defaultdict(dict)
        for ec, td, close in (
            db.query(StockPriceWeekly.edinet_code, StockPriceWeekly.trade_date,
                     StockPriceWeekly.close_last)
            .filter(
                StockPriceWeekly.edinet_code.in_(
                    db.query(FinancialRecord.edinet_code).filter(
                        FinancialRecord.period_end == end,
                        FinancialRecord.period_type == "annual")),
                StockPriceWeekly.trade_date >= (end - timedelta(days=MAX_GAP_DAYS)).isoformat(),
                StockPriceWeekly.trade_date <= (end + timedelta(days=MAX_GAP_DAYS)).isoformat(),
                StockPriceWeekly.close_last > 0,
            )
        ):
            closes[ec][td] = close
        for r in recs:
            by_date = closes.get(r.edinet_code)
            price = by_date and _nearest_price(sorted(by_date), by_date, end.isoformat(), MAX_GAP_DAYS)
            if price:
                out[r.id] = price
    return out


def _unlisted_at_period_end(db, rows: list) -> list:
    """期末にまだ上場していなかった行＝その社の最初の週次の足が、期末の `MAX_GAP_DAYS` 日後より遅い行（#1434）。

    期末の株価が存在しないので、保存された株価は必ず期末より後のもの。**「保存値が最近の終値と一致するか」では
    選ばない**——古い正しい株価が今の終値と偶然同じになる行があり（2026-12-14 の実測で 2,946 行中 111 行）、
    毎晩回すと正しい行が少しずつ消える。週次が 1 本も無い社と、期末が `PRE_LISTING_CHECK_FROM` より前の行は
    判定しない。
    """
    cand = [r for r in rows if r.stock_price and r.period_end and r.period_end >= PRE_LISTING_CHECK_FROM]
    if not cand:
        return []
    first_bar = dict(
        db.query(StockPriceWeekly.edinet_code, sqla_func.min(StockPriceWeekly.trade_date))
        .filter(StockPriceWeekly.edinet_code.in_({r.edinet_code for r in cand}), StockPriceWeekly.close_last > 0)
        .group_by(StockPriceWeekly.edinet_code)
        .all()
    )
    return [r for r in cand if first_bar.get(r.edinet_code, "")
            > (r.period_end + timedelta(days=MAX_GAP_DAYS)).isoformat()]


def _refresh_stale_market_values(db) -> int:
    """通期の行のうち、保存値が今の材料と合わない行だけを計算し直す（#1429）。戻り値は直した行数。

    直すずれは 2 つで、どちらもエラーを出さない:

    - 夜間は各社の**最新の**行だけを今の株価で上書きする。次の年の行が入ると、前の年の行は直前の夜の
      株価のまま固まる＝決算期末より 1 年ほど後の株価が、過去の行の指標に残る。
    - 書類を読み直すと 1 株純資産などの材料だけが新しくなり、`pbr` などが前の値のまま残る。

    株価は、最新でない行なら期末に最も近い週次終値、それが無い行と**最新の行**は保存済みの値のまま使う
    （最新の行は今の株価が正しい）。**期末にまだ上場していなかった行は、株価ごと 5 列とも空にする**
    （期末の株価が存在しない・`_unlisted_at_period_end`）。材料が無くなった指標は空にする——この 5 列の書き手は
    `_compute_market_values` だけなので、材料が戻れば次の夜に入り直す。分割の補正は VIEW が掛けるので、
    ここでは掛けない（ADR-0055）。半期（H1）の行は補正が効かないので触らない。

    「計算し直した値と違う行」だけを書くので、続けて回せば 0 行になる。ふだん出るのは、次の年の決算が
    入った社の前の年の行だけ。0 でない夜が毎晩続くなら、ずれを作る経路がほかにある。
    """
    cols = ("stock_price", "per", "pbr", "market_cap", "div_yield")
    rows = (
        db.query(
            FinancialRecord.id, FinancialRecord.edinet_code, FinancialRecord.period_end,
            FinancialRecord.pl_eps, FinancialRecord.bs_bps, FinancialRecord.issued_shares,
            FinancialRecord.bs_total_equity, FinancialRecord.dps,
            *(getattr(FinancialRecord, c) for c in cols),
        )
        .filter(FinancialRecord.period_type == "annual")
        .all()
    )
    # 「最新の行」は、今の株価を書く側と同じ規則で決める（食い違うと、片方が書いた行をもう片方が戻す）
    latest_ids = {r.id for r in _fetch_latest_fin_by_ec(db, list({r.edinet_code for r in rows})).values()}
    past = [r for r in rows if r.id not in latest_ids]
    closes = _period_end_closes(db, past)
    unlisted = _unlisted_at_period_end(db, [r for r in past if r.id not in closes])

    pending: dict = {r.id: dict.fromkeys(cols) for r in unlisted}
    n_price = 0
    for r in rows:
        if r.id in pending:
            continue
        price = closes.get(r.id) or r.stock_price
        if not price or price <= 0:
            continue
        vals = {**dict.fromkeys(cols), **_compute_market_values(
            price, r.pl_eps, r.bs_bps, r.issued_shares, r.bs_total_equity, r.dps)}
        if any(vals[c] != getattr(r, c) for c in cols):
            pending[r.id] = vals
            n_price += vals["stock_price"] != r.stock_price

    _bulk_apply_market_values(db, pending)
    log.info(f"過去の通期の行の計算し直し: {len(pending)}行（うち期末の株価へ戻した行 {n_price}行・"
             f"期末に未上場で空にした行 {len(unlisted)}行）")
    if unlisted:
        log.info("期末に未上場で株価を空にした行: "
                 + ", ".join(f"{r.edinet_code}({r.period_end})" for r in unlisted))
    return len(pending)


def _bulk_apply_market_values(db, mappings_by_id: dict) -> None:
    """{id: {列: 値}} を financial_records へ一括反映する（#464）。

    ORM 属性代入 + commit は**ダーティ1件につき UPDATE 1文**＝件数ぶんの往復になり、
    実行場所のレイテンシに比例する（GHA↔Supabase で 42,289件が143.1分）。

    **`bulk_update_mappings` では解決しない**。psycopg2 の `executemany_mode` 既定
    （`values_only`）が `execute_values` で束ねるのは INSERT だけで、UPDATE は
    `cursor.executemany()` ＝1行1往復のまま。ここでは `UPDATE ... FROM (VALUES ...)` を
    1文組み立て、**チャンクあたり1往復**にする。

    列の集合は行ごとに違う（per/pbr/market_cap/div_yield は計算できないと落ちる）ので、
    **全行を同じ列集合に揃えてから**渡す。欠けている列は「更新しない」ではなく
    **DB の現在値で埋め直す**（既存値を NULL で潰さないため）。
    """
    if not mappings_by_id:
        return
    cols = ("stock_price", "per", "pbr", "market_cap", "div_yield")
    # 計算できなかった列は現在値で埋める（列集合を揃えるため・値は実質不変）
    current = {
        r[0]: r[1:] for r in db.query(
            FinancialRecord.id, FinancialRecord.stock_price, FinancialRecord.per,
            FinancialRecord.pbr, FinancialRecord.market_cap, FinancialRecord.div_yield
        ).filter(FinancialRecord.id.in_(list(mappings_by_id.keys()))).all()
    }
    payload = []
    for rec_id, vals in mappings_by_id.items():
        cur = current.get(rec_id)
        if cur is None:
            continue
        payload.append((rec_id, *[vals[c] if c in vals else cur[i]
                                  for i, c in enumerate(cols)]))

    # 値表は `SELECT ... UNION ALL SELECT ...` で組む。Postgres なら
    # `FROM (VALUES ...) AS v(id, ...)` の方が速いが、**SQLite は VALUES への列別名を
    # 受け付けない**。方言で SQL を分岐させると、テスト（SQLite）が本番（Postgres）の文を
    # 一度も実行しないまま通ってしまう——`_update_issued_shares` の `UPDATE ... FROM` が
    # まさにそれで、エイリアス構文の誤りが長期間検出されなかった（#462）。同じ1文を両方言で
    # 実行できる形に揃える方を優先する。
    # **型を CAST で明示する**。psycopg2 はパラメータをクライアント側で literal 展開するため、
    # あるチャンクの1列が全行 NULL だと Postgres がその列を text と推論し
    # `column "pbr" is of type double precision but expression is of type text` で落ちる。
    # 値が1つでも混ざれば通るので**データ内容次第で落ちる**（チャンク境界で再現性も変わる）
    # 不安定な失敗になる。SQLite も CAST の型名を受け付ける（affinity 解釈）ので共通で書ける。
    keys = ("i", "sp", "pe", "pb", "mc", "dy")
    types = ("integer",) + ("double precision",) * len(cols)
    set_clause = ", ".join(f"{c} = v.{c}" for c in cols)
    for i in range(0, len(payload), BULK_UPDATE_CHUNK):
        chunk = payload[i:i + BULK_UPDATE_CHUNK]
        selects, params = [], {}
        for j, row in enumerate(chunk):
            # 先頭行だけ列名を付ける（UNION ALL は先頭 SELECT の列名を採用する）
            cells = [f"CAST(:{k}{j} AS {t})" for k, t in zip(keys, types)]
            if j == 0:
                cells = [f"{c} AS {name}" for c, name in zip(cells, ("id",) + cols)]
            selects.append("SELECT " + ", ".join(cells))
            params.update({f"{k}{j}": v for k, v in zip(keys, row)})
        db.execute(sqla_text(
            f"UPDATE financial_records AS fr SET {set_clause} "
            f"FROM ({' UNION ALL '.join(selects)}) AS v WHERE fr.id = v.id"
        ), params)
        db.commit()


def _update_market_data_point_in_time(db, only: Optional[list] = None) -> int:
    """point_in_time=True: 全財務レコードを period_end 近傍の週次株価で更新し、
    最新レコードは現在株価で上書きする。`only` を渡すとその社のレコードだけに絞る。"""

    # 必要な列だけを読む（#464）。以前は `db.query(FinancialRecord).all()` で 50,478行を
    # 全列 ORM ロード（27.3MB）していたが、実際に使うのは読み9列・書き5列だけ。
    # 併せて更新も一括化したため、ORM オブジェクトは一切作らない。
    rec_q = db.query(
        FinancialRecord.id, FinancialRecord.edinet_code, FinancialRecord.year,
        FinancialRecord.period_type, FinancialRecord.period_end,
        FinancialRecord.pl_eps, FinancialRecord.bs_bps, FinancialRecord.issued_shares,
        FinancialRecord.bs_total_equity, FinancialRecord.dps,
    )
    if only is not None:
        rec_q = rec_q.filter(FinancialRecord.edinet_code.in_(list(only)))
    rec_rows = rec_q.all()

    # 最新レコード（year最大）を社別にインデックス（最後の上書きステップで使用）。
    # 対象は **annual のみ**（#421）。H1 を混ぜると同一 year で先着順に決まってしまい、
    # 現在株価の上書きが H1 行へ吸われて annual の per/pbr が凍結する
    # （`financial_metrics` VIEW は period_type='annual' しか見ない）。
    # なお近傍探索そのものは H1 行にも適用する（下の dated_records は絞らない）。
    #
    # 順位付けは **(year, period_end) の辞書順** で行う（#464）。year だけで比較すると、
    # 同一 year の annual が複数ある社（本番実測: 58組・うち12社は最大 year で同点）で
    # 勝者が `db.query(...).all()` の行順に依存する。行順は ORDER BY が無い限り保証されず、
    # **実行のたびに「最新株価で上書きされる行」が入れ替わる**（同一データで2回走らせて
    # checksum が動くことで発覚）。`_fetch_latest_fin_by_ec` は
    # `ROW_NUMBER() OVER (ORDER BY year DESC, period_end DESC)` で既にこの規則を使っており、
    # 2経路で規則が食い違っていた。UniqueConstraint(edinet_code, year, period_end,
    # period_type) があるので (year, period_end) まで見れば一意に決まる。
    def _rank(r):
        return (r.year or 0, r.period_end or date.min)

    latest_by_ec: dict = {}
    for r in rec_rows:
        if r.period_type != "annual":
            continue
        cur = latest_by_ec.get(r.edinet_code)
        if cur is None or _rank(r) > _rank(cur):
            latest_by_ec[r.edinet_code] = r

    # period_end を持つレコードのみが近傍探索の対象
    dated_records = [r for r in rec_rows if r.period_end]
    if not dated_records:
        log.info("update_market_data_from_history(point_in_time): period_end ありレコードが空のためスキップ")
        # 最新レコードへの現在株価上書きだけ実施（期間探索なし）
        only_latest: dict = {}
        for ec, info in latest_prices(db, list(latest_by_ec.keys())).items():
            latest_price = info.get("price")
            if not latest_price or latest_price <= 0:
                continue
            r = latest_by_ec[ec]
            only_latest[r.id] = _compute_market_values(
                latest_price, r.pl_eps, r.bs_bps, r.issued_shares, r.bs_total_equity, r.dps)
        _bulk_apply_market_values(db, only_latest)
        return 0

    # 対象会社・日付範囲を算出して weekly を必要範囲だけロード
    # ec_subq は Query をそのまま渡す（SQLAlchemy が SELECT サブクエリへ変換）
    period_ends = [r.period_end for r in dated_records]
    date_lo = (min(period_ends) - timedelta(days=MAX_GAP_DAYS)).isoformat()
    date_hi = (max(period_ends) + timedelta(days=MAX_GAP_DAYS)).isoformat()
    ec_q = (
        db.query(FinancialRecord.edinet_code)
        .filter(FinancialRecord.period_end.isnot(None))
        .distinct()
    )
    if only is not None:
        ec_q = ec_q.filter(FinancialRecord.edinet_code.in_(list(only)))
    weekly_rows = (
        db.query(
            StockPriceWeekly.edinet_code,
            StockPriceWeekly.trade_date,
            StockPriceWeekly.close_last,
        )
        .filter(
            StockPriceWeekly.edinet_code.in_(ec_q),
            StockPriceWeekly.trade_date >= date_lo,
            StockPriceWeekly.trade_date <= date_hi,
            StockPriceWeekly.close_last > 0,
        )
        .all()
    )

    if not weekly_rows:
        log.info("update_market_data_from_history(point_in_time): stock_price_weekly が空のためスキップ")
        return 0

    # {edinet_code: sorted list of (trade_date_str, close)}
    history: dict = defaultdict(list)
    for ec, td, cl in weekly_rows:
        history[ec].append((td, cl))
    for ec in history:
        history[ec].sort()  # trade_date の昇順

    # id → 書き込む列の dict。**最後に1回だけ**一括反映する（#464）。
    # 途中コミットをやめたのは、per/pbr の途中状態を他プロセスへ見せないため＋往復削減のため。
    pending: dict = {}
    updated = 0
    # 銘柄ごとに1回だけ日付配列を作る（旧実装はレコード毎に dates/price_dict を作り直していた）
    hist_idx: dict = {ec: ([p[0] for p in ps], dict(ps)) for ec, ps in history.items()}

    for r in dated_records:
        idx = hist_idx.get(r.edinet_code)
        if not idx:
            continue
        dates, price_dict = idx
        best_price = _nearest_price(dates, price_dict, r.period_end.isoformat(), MAX_GAP_DAYS)
        if best_price is None:
            continue
        pending[r.id] = _compute_market_values(
            best_price, r.pl_eps, r.bs_bps, r.issued_shares, r.bs_total_equity, r.dps)
        updated += 1

    # 最新レコードは現在株価で上書き（スクリーニング用）。daily（直近窓）を優先し
    # 無ければ weekly にフォールバックする latest_prices で最新終値を引く。
    # **period_end 近傍の結果より後に適用する**（後勝ち）＝旧実装の順序を保つ。
    for ec, info in latest_prices(db, list(latest_by_ec.keys())).items():
        latest_price = info.get("price")
        if not latest_price or latest_price <= 0:
            continue
        r = latest_by_ec[ec]
        pending[r.id] = _compute_market_values(
            latest_price, r.pl_eps, r.bs_bps, r.issued_shares, r.bs_total_equity, r.dps)

    _bulk_apply_market_values(db, pending)
    log.info(f"update_market_data_from_history(point_in_time): {updated}レコードを更新")
    return updated


def update_market_data_from_history(db, point_in_time: bool = False,
                                    only: Optional[list] = None) -> int:
    """stock_price_history の終値を financial_records.stock_price に反映する。
    外部 API へは接続せず、夜間バッチが J-Quants/Yahoo で蓄積した株価テーブルを使って
    バリュエーション指標を計算する（旧 stooq 経路は #428 で廃止）。

    point_in_time=False（デフォルト・日次差分向け）:
        各社の最新レコードを最新株価で更新し、続けて、保存値が材料と合わなくなった通期の行だけを
        計算し直す（`_refresh_stale_market_values`・#1429）。
    point_in_time=True（全件収集 finalize 向け）:
        全財務レコードを period_end 最近傍の株価で更新する。
        J-Quants カバレッジ外（データなし）のレコードはスキップし既存値を保持する。
        最新レコードは常に最新株価で上書きする。

    `only`（edinet_code のリスト）は point_in_time=True でだけ受け付け、その社の
    レコードだけを書き直す（#765）。株価表を社を限って修復したあと、無関係な社の行まで
    その時点の週次で書き換えないため。

    戻り値: 更新した財務レコード数（計算し直した過去の行は含めない。件数はログに出る）

    読み（数万行のスキャン）も書き（`UPDATE ... FROM (VALUES ...)` のチャンク）も
    Supabase 既定の statement_timeout=2min を超えうるので、この関数の実行中だけ
    引き上げる（#470: 2026-08-08 の夜間差分収集はここで 2分16秒後に落ちた）。
    """
    if only is not None and not point_in_time:
        raise ValueError("only は point_in_time=True のときだけ指定できる")
    with db_timeouts(db, statement=HEAVY_STATEMENT_TIMEOUT):
        if not point_in_time:
            return _update_market_data_latest(db)
        return _update_market_data_point_in_time(db, only=only)


async def backfill_historical_stock_prices_yahoo(
    db,
    on_progress: Optional[Callable[[int, int, str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> int:
    """J-Quants カバー範囲外（JQUANTS_BACKFILL_DAYS 日より前）の financial_records で
    stock_price が NULL のレコードに対し、Yahoo Finance から period_end 近傍の
    株価を取得して financial_records.stock_price を直接更新する。

    stock_price_history には書き込まない（Supabase 500MB ストレージ節約のため）。
    J-Quants 由来の既存 stock_price は上書きしない（NULL のみ補完）。
    GitHub Actions（Azure IP）から動作する。
    """
    cutoff = date.today() - timedelta(days=JQUANTS_BACKFILL_DAYS)

    # 対象: stock_price が NULL かつ period_end が J-Quants カバー外
    target_records = (
        db.query(FinancialRecord)
        .filter(
            FinancialRecord.stock_price.is_(None),
            FinancialRecord.period_end.isnot(None),
            FinancialRecord.period_end < cutoff,
        )
        .all()
    )
    if not target_records:
        log.info("backfill_historical_stock_prices_yahoo: 対象レコードなし")
        return 0

    # edinet_code → (sec_code, yahoo_suffix) マッピング。
    # サフィックスは既存クエリに列を1本足すだけで運ぶ（#555）＝追加の往復を作らない。
    sec_map = {
        c.edinet_code: (c.sec_code, c.yahoo_suffix)
        for c in db.query(Company.edinet_code, Company.sec_code, Company.yahoo_suffix)
        .filter(Company.sec_code.isnot(None))
        .all()
    }

    # 企業ごとにグループ化（1企業=1 Yahoo リクエストで複数 period_end をカバー）
    by_company: dict = defaultdict(list)
    suffix_of: dict = {}
    for rec in target_records:
        sec_code, suffix = sec_map.get(rec.edinet_code, (None, None))
        if sec_code and sec_code.strip():
            by_company[sec_code].append(rec)
            suffix_of[sec_code] = suffix

    total   = len(by_company)
    updated = 0

    async with httpx.AsyncClient(timeout=60) as session:
        for i, (sec_code, recs) in enumerate(sorted(by_company.items()), 1):
            if cancel_check and cancel_check():
                db.commit()
                if on_progress:
                    on_progress(i - 1, total, f"[Yahoo backfill] 停止（{updated}件更新済み）")
                return updated

            # この企業の全 period_end をカバーする日付範囲（±MAX_GAP_DAYS の余裕を持たせる）
            period_ends = sorted(r.period_end for r in recs)
            d_from = (period_ends[0]  - timedelta(days=MAX_GAP_DAYS)).strftime("%Y%m%d")
            d_to   = (period_ends[-1] + timedelta(days=MAX_GAP_DAYS)).strftime("%Y%m%d")

            # Yahoo Finance ティッカー（既定は東証 .T・解決済みなら .S/.F・#555）
            suffix = suffix_of.get(sec_code)
            ticker = yahoo_ticker(sec_code, suffix)
            rows = await fetch_yahoo_history(session, ticker, d_from, d_to,
                                             **yahoo_guard_kwargs(suffix))

            if rows:
                # {trade_date_str: close} の辞書
                price_dict = {r["trade_date"]: r["close"] for r in rows if r["close"]}
                price_dates = sorted(price_dict.keys())

                for rec in recs:
                    target_str = rec.period_end.isoformat() if rec.period_end else ""
                    best_price = _nearest_price(price_dates, price_dict, target_str, MAX_GAP_DAYS)
                    if best_price and best_price > 0:
                        _apply_price_to_record(rec, best_price)
                        updated += 1

                if updated % PRICE_COMMIT_BATCH == 0:
                    db.commit()

            if on_progress and (i % YAHOO_BACKFILL_PROGRESS_BATCH == 0 or i == total):
                on_progress(i, total, f"[Yahoo backfill {i}/{total}] {sec_code}  累計{updated}件更新")

            # レート制限対策（fetch_yahoo_history 内の処理時間は含まれるため短めのスリープ）
            if YAHOO_STOCK_RATE_SLEEP > 0:
                await asyncio.sleep(YAHOO_STOCK_RATE_SLEEP)

    db.commit()
    log.info(f"backfill_historical_stock_prices_yahoo: {updated}件の financial_records を更新")
    return updated


def last_closed_session(now_jst: datetime) -> date:
    """閉場済みの最新 JST 営業日を返す（#474）。

    大引けは **15:30**（2024-11-05 のクロージング・オークション導入で 15:00 から延伸）。
    `MARKET_CLOSE_JST` はそこへ Yahoo が終値を確定させる余裕を足した時刻。

    祝日カレンダーは持たない（土日だけを除く）。祝日は「営業日」として返るため、
    祝日明けの夜は全社が取得対象へ落ちる——無駄だが**安全側**（取りに行きすぎるだけで
    鮮度は落ちない）。祝日を推定して skip 側へ倒すと、推定を外したときに欠測が例外を
    出さずに残る。祝日を営業日として数える方針は `database.business_days_between`
    と揃えてある。

    時刻は引数で受け取る（関数内で `datetime.now()` を呼ばない）＝テストで注入できる。
    """
    d = now_jst.date()
    if now_jst.time() < MARKET_CLOSE_JST:
        d -= timedelta(days=1)          # 当日はまだ引けていない
    while d.weekday() >= 5:             # 土(5) / 日(6)
        d -= timedelta(days=1)
    return d


def should_retry_priceless_delisted(edinet_code: str, today: date) -> bool:
    """上場廃止済みで価格ゼロの社を、今日ぶんの gap-fill 対象にするか（Issue #475）。

    **株価履歴を持つ廃止社（最終株価が `DELISTED_STALE_DAYS` より前）にも使う**（#556）。
    名前は #475 当時のまま（テストが monkeypatch でこの名前を参照している）。

    `DELISTED_RETRY_INTERVAL_DAYS` 日に1回だけ True を返す。曜日は edinet_code から
    決定的に決まるので、454社が同じ日に固まらず日ごとに約 1/7 ずつ散る。

    **恒久除外にしない理由**: `is_active` は `/equities/master` 由来で、無料プランの
    エンバーゴにより「as-of より後に上場した銘柄」が誤って delisted に見えることがある
    （#463）。除外すると新規上場も再開も永久に拾えなくなり、しかも**失敗が出ない**。
    """
    import zlib

    n = DELISTED_RETRY_INTERVAL_DAYS
    return zlib.crc32(edinet_code.encode()) % n == today.toordinal() % n


async def fill_recent_stock_price_gap_yahoo(
    db,
    gap_days: int = 7,
    on_progress: Optional[Callable[[int, int, str], None]] = None,
    now_jst: Optional[datetime] = None,
) -> dict:
    """各社の株価が最新セッションに追いついていない場合に、Yahoo Finance から不足期間を
    **銘柄ごとに**補完して株価テーブルへ追記する。
    差分収集（incremental）後のフォールバックとして使用。

    **`gap_days=0`（毎晩の鮮度確保）のときの基準は「閉場済みの最新 JST 営業日」**
    （`last_closed_session`・Issue #474）。旧実装は `(date.today() - last_d).days <= 0`
    ＝ランナーの **UTC 日付**との比較だったため、その日のセッションがまだ無い時間帯・
    非営業日には全社が対象になった。JST 日曜 03:47 起動の run 31272807314 は、全社が
    既に持つ金曜バーを 4,437社ぶん取り直すだけで 2時間11分を使っている。
    `gap_days > 0` の呼び出しは従来どおり「今日から何日古いか」で判定する。

    起点は銘柄別の最終 trade_date（Issue #415）。全社横断の最大日を1つ選んで全社へ
    適用すると、収集が数日止まった後に一部銘柄だけ先行して復旧した場合、遅れている
    大多数の銘柄の欠測期間が永久に埋まらない（2026-07 に実際に発生。2銘柄が 07-31 /
    3,677銘柄が 07-13 の状態で d_from=08-01 となり 14営業日分が穴のまま残った）。
    週次バーの欠落は例外を出さず、build_snapshots の 52週先ラベル（インデックス参照）
    や px_* のローリング窓を静かにずらすため検知が難しい。
    per-company 起点にしても Yahoo は元々1社1リクエストのため**リクエスト数は増えない**
    （遅延銘柄の日付レンジが広がるだけ）。同じ per-company 判定は
    backfill_weekly_history_yahoo が既に採っている。

    プロバイダー固有ロジック（Yahoo 逐次フェッチ）を _yahoo_batch_gen に分離し、
    _price_collection_driver の共通フレームで DB 保存・trim を一元管理する。
    """
    today   = date.today()
    now_jst = now_jst or datetime.now(JST)
    session = last_closed_session(now_jst)

    # 基準セッションで対象を絞るのは gap_days=0（毎晩の鮮度確保）のときだけ。
    use_session = gap_days == 0
    # 安全弁: 基準が異常に古く出たら絞らず全社取得へ倒す。現行の last_closed_session は
    # 最大でも3日（日曜→金曜）しか遡らないので**この分岐は通常発火しない**。
    # 祝日カレンダー導入などで遡り幅を広げたときに、「誰も取りに行かない」（#415 の静かな
    # 鮮度死）へ倒れないようにするための不変条件として置く。
    if use_session and session < now_jst.date() - timedelta(days=SESSION_SANITY_DAYS):
        log.warning("fill_recent_stock_price_gap_yahoo: 基準セッション %s が JST %s に対して"
                    "古すぎるため全社取得へフォールバック", session, now_jst.date())
        use_session = False

    # 銘柄別の最終 trade_date。daily は保持窓（DAILY_WINDOW_DAYS）で trim されるため、
    # 長期停止した社は weekly 側にしか残らない。両者の新しい方を起点にする。
    latest_daily = dict(
        db.query(StockPriceDaily.edinet_code, sqla_func.max(StockPriceDaily.trade_date))
        .group_by(StockPriceDaily.edinet_code).all()
    )
    latest_weekly = dict(
        db.query(StockPriceWeekly.edinet_code, sqla_func.max(StockPriceWeekly.trade_date))
        .group_by(StockPriceWeekly.edinet_code).all()
    )
    if not latest_daily and not latest_weekly:
        log.info("fill_recent_stock_price_gap_yahoo: 株価データが空のためスキップ")
        return {"skipped": True, "reason": "empty", "session": session.isoformat()}

    # 起点の下限。これより過去への遡及は backfill_weekly_history_yahoo の管轄
    # （daily 保持窓を超える取得を毎日走らせない＝暴走ガード）。
    floor_d = today - timedelta(days=DAILY_WINDOW_DAYS)

    companies = [
        (row.sec_code, row.edinet_code, row.is_active, row.yahoo_suffix,
         row.yahoo_probe_bucket)
        for row in db.query(Company.sec_code, Company.edinet_code, Company.is_active,
                            Company.yahoo_suffix, Company.yahoo_probe_bucket)
        .filter(Company.sec_code.isnot(None))
        .all()
    ]

    n_delisted_skipped = 0
    # 地方取引所に実在すると分かっている社（#560）。バックオフの回数と**混ぜない**——
    # 混ぜると「なぜスキップ数が変わったか」がログから読めなくなる。
    n_local_exchange_skipped = 0
    # 株価履歴を持つ廃止社の見送り（#556）。価格ゼロ社の見送り（#475）とは**混ぜない**——
    # 前者は「止まった社」、後者は「一度も取れていない社」で、増減の意味が違う。
    n_delisted_stale_skipped = 0
    # 「価格を1件も持たない社」の母数（#555）。従来はスキップ数しかログに出ておらず、
    # **454 → 416 のような改善を run ログから追えなかった**（アドホック SQL が要った）。
    n_priceless = 0
    n_priceless_resolved = 0
    to_fetch = []
    for sec_code, edinet_code, is_active, yahoo_suffix, probe_bucket in companies:
        _d, _w = latest_daily.get(edinet_code), latest_weekly.get(edinet_code)
        last = max(x for x in (_d, _w) if x) if (_d or _w) else None
        if last is None:
            n_priceless += 1
            if yahoo_suffix:
                n_priceless_resolved += 1
            # 価格を1件も持たない社。2026-08-27 の全数実測では該当 454社が全て
            # is_active=False だが、**全件が上場廃止済みという意味ではない**——うち38社は
            # 札証/福証の単独上場で現に取引がある。取れないのは上のティッカーが .T 固定で
            # あって銘柄が死んでいるからではない（#555）。毎晩ではなく間隔を空ける。
            #
            # **解決済み（yahoo_suffix 非 NULL）はバックオフを通り抜けて毎晩取りに行く**。
            # 初回の夜に価格が入れば以降この分岐へ来なくなり通常の流れへ合流するので、
            # 恒久的なコスト増にはならない。未解決は従来どおり7日に1回（#475 の挙動を保存）。
            # **`.T` が永久に当たらないと分かっている社は、7日に1回すら叩かない**（#560）。
            # `empty` は「Yahoo が期待した取引所（SAP/FKA）と実名を返すのにバーが0本」＝
            # 札証/福証に実在する社で、東証には居ない。バックオフで間隔を空けても当たらない
            # 相手に投げ続ける意味は無い。正しい取引所（`.S`/`.F`）での再プローブは月次が担う
            # （`resolve_price_suffix --apply`・未解決の全バケット・#841）。
            #
            # `placeholder`（Yahoo の空箱）と `not_found` は**従来どおり7日に1回**＝
            # #475 の挙動を保存する（取得手段が無いだけで、将来 Yahoo が載せる可能性は残る）。
            if yahoo_suffix is None and probe_bucket == "empty":
                n_local_exchange_skipped += 1
                continue
            if (use_session and is_active is False and yahoo_suffix is None
                    and not should_retry_priceless_delisted(edinet_code, today)):
                n_delisted_skipped += 1
                continue
            last_iso, start = None, floor_d       # 株価未収集の社は保持窓の先頭から
        else:
            last_d = date.fromisoformat(last[:10])
            if use_session:
                if last_d >= session:
                    continue                      # 最新セッションぶんを既に持っている
                # 株価履歴を持つ廃止社も価格ゼロ社と同じ間隔で試す（#556）。#475 は価格ゼロ
                # 社だけを絞ったので、止まった廃止社は毎晩 404 を返し続けていた（実測 263社）。
                # 解決済みサフィックスは通り抜ける（地方取引所で現に取引がある社・#555）。
                # **最終株価が古いことを条件に入れる**——#463 の誤 delisted（新規上場）は
                # 一度履歴を得れば lag 1日に戻るので、ここへ来ずに毎晩取りに行ける。
                if (is_active is False and yahoo_suffix is None
                        and (session - last_d).days > DELISTED_STALE_DAYS
                        and not should_retry_priceless_delisted(edinet_code, today)):
                    n_delisted_stale_skipped += 1
                    continue
                # 直近セッションを取り直して、場中実行が書いた暫定終値を確定値で潰す。
                # ON CONFLICT DO UPDATE なのでリクエスト数は増えず窓が広がるだけ。
                start = max(last_d + timedelta(days=1 - PRICE_REFRESH_TAIL_DAYS), floor_d)
            else:
                if (today - last_d).days <= gap_days:
                    continue                      # この社はギャップなし
                start = max(last_d + timedelta(days=1), floor_d)
            last_iso = last_d.isoformat()
        to_fetch.append((sec_code, edinet_code, start.strftime("%Y%m%d"), last_iso,
                         yahoo_suffix))

    total = len(to_fetch)
    if total == 0:
        # 従来は total==0 が事実上起きなかったため trim は driver 末尾だけにあった。
        # #474 以降は週末・祝日明けにここで抜けるので、保持窓の trim をここでも回す
        # （skip した夜だけ daily が伸び続けるのを避ける）。
        with db_timeouts(db, statement=HEAVY_STATEMENT_TIMEOUT):
            trim_daily(db)
        log.info(f"fill_recent_stock_price_gap_yahoo: 全 {len(companies)} 社が最新セッション"
                 f" {session} に追いついている（取得なし）"
                 f"・価格ゼロ {n_priceless}社（うち解決済み {n_priceless_resolved}社）")
        return {"skipped": True, "reason": "no_gap", "companies": 0,
                "priceless": n_priceless, "priceless_resolved": n_priceless_resolved,
                "exchange_rejected": 0, "session": session.isoformat()}

    # 取得の**開始**順を決定的にする。並行フェッチ（#556）では完了順に yield するので
    # **DB へ入る順は銘柄順にならない**——upsert なので最終状態は同じだが、途中で落ちた回に
    # 「どこまで入ったか」を銘柄順で読むことはできない。並行度1なら従来どおり銘柄順になる。
    to_fetch.sort(key=lambda x: (x[0], x[1]))
    d_from_min = min(x[2] for x in to_fetch)
    d_to = max(today, session).strftime("%Y%m%d")
    # 取り込む上限。use_session=False（安全弁が発火・legacy 呼び出し）のときは today まで。
    # いずれの場合も**進行中セッションのバーと未来日行は落ちる**（下の _yahoo_batch_gen）。
    bar_cap = (session if use_session else max(now_jst.date(), today)).isoformat()
    log.info(f"fill_recent_stock_price_gap_yahoo: {total}/{len(companies)}社を補完"
             f"（基準セッション {session} / JST {now_jst:%Y-%m-%d %H:%M} ・"
             f"最古起点 {d_from_min} 〜 {d_to}"
             + f" ・価格ゼロ {n_priceless}社（うち解決済み {n_priceless_resolved}社）"
             + (f" ・廃止済み価格ゼロ {n_delisted_skipped}社は今夜は見送り"
                f"（{DELISTED_RETRY_INTERVAL_DAYS}日に1回試す・#475）" if n_delisted_skipped else "")
             + (f" ・廃止済みで株価が{DELISTED_STALE_DAYS}日超前に止まった {n_delisted_stale_skipped}社は"
                f"今夜は見送り（{DELISTED_RETRY_INTERVAL_DAYS}日に1回試す・#556）"
                if n_delisted_stale_skipped else "")
             + (f" ・地方取引所に実在 {n_local_exchange_skipped}社は .T を叩かない"
                f"（月次が正しい取引所で再プローブ・#560）" if n_local_exchange_skipped else "")
             + "）")

    n_new = 0        # 従来の最終日より後の日付＝正味の新規行。投入行数とは別に数える（#474）
    # 解決済みサフィックスで叩いたのに取引所/通貨が合わず空になった社（#555）。
    # 将来 Yahoo が記号を張り替えると、その社は**静かに priceless へ戻る**——それを
    # 黙らせないための番人。通常は 0 で、0 以外が続いたら --reprobe を回す。
    n_exchange_rejected = 0

    # DB の直前値（#765）。Yahoo のバーはこれと比べて100倍以上離れたものを書かない——
    # 株式併合を split として持った Yahoo は比率倍の値を返し、書くと上場廃止で系列が止まって
    # 「最新株価」として固定される。`latest_prices` は日次の最終行・無ければ週次＝上の `last` と
    # 同じ決め方なので、基準日は取り直す窓（`last_d - 2` 〜）の中に入り、同じ日の Yahoo の値と
    # 直接比べられる。**DB の値は「書かない判断」にだけ使い、何を書くかは決めない**（ADR-0053）。
    anchors = latest_prices(db, [x[1] for x in to_fetch if x[3] is not None])
    scale_rejected: list = []     # 1本でも捨てた社（ec 順に並べてから出す）
    n_scale_dropped = 0

    async def _yahoo_batch_gen(http):
        """並行フェッチ（#556）。**取得だけをタスク化し、判定と集計は消費側に残す。**

        `Semaphore` + `as_completed` の素直な形にする（新しい流儀を持ち込まない。
        #736 で撤去した旧 `_stooq_batch_gen` と同じ形）。`records` の組み立てと
        `n_new` / `n_exchange_rejected` の加算をタスク側へ動かさないのは、**カウンタの意味を並行度に依存させないため**。

        スリープは各タスクが取得後に払う＝実効レートは「並行度 ÷ 1リクエストの所要」。
        `YAHOO_STOCK_CONCURRENCY=1` なら従来の逐次と同じ順序・同じレートになる。
        """
        nonlocal n_new, n_exchange_rejected, n_scale_dropped
        sem = asyncio.Semaphore(YAHOO_STOCK_CONCURRENCY)

        async def _fetch(item):
            sec_code, edinet_code, d_from, last_iso, suffix = item
            async with sem:
                rows = await fetch_yahoo_history(http, yahoo_ticker(sec_code, suffix),
                                                 d_from, d_to, **yahoo_guard_kwargs(suffix))
                if YAHOO_STOCK_RATE_SLEEP > 0:
                    await asyncio.sleep(YAHOO_STOCK_RATE_SLEEP)
            return edinet_code, last_iso, suffix, rows

        tasks = [asyncio.ensure_future(_fetch(item)) for item in to_fetch]
        for i, coro in enumerate(asyncio.as_completed(tasks), 1):
            edinet_code, last_iso, suffix, rows = await coro
            if suffix and not rows:
                n_exchange_rejected += 1
            bars = [r for r in rows if r["close"]] if rows else []
            # 取引では起こりえない段差のバーを捨てる（#765）。**bar_cap で切る前に**見るのは、
            # 進行中セッションのバーも Yahoo が同じ単位で返した値＝判定の材料になるから。
            anchor = anchors.get(edinet_code)
            keep = scale_keep_mask(anchor["price"] if anchor else None,
                                   [r["close"] for r in bars])
            if not all(keep):
                dropped = [r for r, k in zip(bars, keep) if not k]
                n_scale_dropped += len(dropped)
                scale_rejected.append(_scale_rejection(edinet_code, anchor, bars, dropped))
                bars = [r for r, k in zip(bars, keep) if k]
            # bar_cap で進行中セッションのバーを捨てる（#474）。Yahoo の interval=1d は
            # 場中でもその日の**途中経過**を1本返す。J-Quants 無料は直近12週を配信しないので
            # 暫定値のまま確定せず、対象社を絞った状態では上書きの機会も来ない。
            records = [
                {"edinet_code": edinet_code, "trade_date": r["trade_date"],
                 "close": r["close"], "volume": r.get("volume")}
                for r in bars if r["trade_date"][:10] <= bar_cap
            ]
            if last_iso is None:
                n_new += len(records)
            else:
                n_new += sum(1 for r in records if r["trade_date"][:10] > last_iso)
            if on_progress and i % PROGRESS_REPORT_BATCH == 0:
                on_progress(i, total, f"[Yahoo gap-fill {i}/{total}]")
            yield records

    async with httpx.AsyncClient(timeout=60) as http:
        with yahoo_http_stats() as http_stats:
            _, upserted = await _price_collection_driver(db, _yahoo_batch_gen(http))

    # 捨てた社の報告（#765）。**新しく起きたときだけ WARNING**＝上場廃止した社は Yahoo が
    # 比率倍の値を返し続けるので、毎晩警告すると本物の新規が埋もれる。弾いた社が無い晩は
    # 設定表を読みも書きもしない。
    scale_rejected.sort(key=lambda r: r["edinet_code"])
    new_ecs = classify_scale_rejections(db, scale_rejected, today=today)
    scale_examples = sorted(scale_rejected,
                            key=lambda r: (r["edinet_code"] not in new_ecs, r["edinet_code"]))[:5]
    if scale_rejected:
        msg = (f"fill_recent_stock_price_gap_yahoo: DB の直前値と{SCALE_BREAK_RATIO:.0f}倍以上離れた"
               f" Yahoo の値を書かなかった {len(scale_rejected)}社・{n_scale_dropped}本"
               f"（新規 {len(new_ecs)}社）（例: "
               + " / ".join(scale_rejection_example(r) for r in scale_examples[:3])
               + "）＝株式併合を Yahoo が split として持つと比率倍の値が返る（#765）")
        (log.warning if new_ecs else log.info)(msg)

    # upserted は record_prices_batch の戻り値＝**投入行数**であって新規行数ではない
    # （ON CONFLICT DO UPDATE）。2026-08-08 の「3,677件 追加」は実は全社ぶんの取り直しだった。
    log.info(f"fill_recent_stock_price_gap_yahoo: {upserted}件を株価テーブルへ集約保存"
             f"（うち新規日付 {n_new}件・並行度 {YAHOO_STOCK_CONCURRENCY}・"
             f"{format_yahoo_http_stats(http_stats)}）"
             + (f" ・**解決済みなのに空だった {n_exchange_rejected}社**"
                f"（取引所/通貨の不一致か、Yahoo がその銘柄のバーを落とした。"
                f"scripts.resolve_price_suffix --reprobe で測り直す・#555）"
                if n_exchange_rejected else ""))
    return {"skipped": False, "upserted": upserted, "new_rows": n_new, "companies": total,
            "priceless": n_priceless, "priceless_resolved": n_priceless_resolved,
            "exchange_rejected": n_exchange_rejected,
            "scale_rejected": len(scale_rejected), "scale_rejected_new": len(new_ecs),
            "scale_dropped_bars": n_scale_dropped, "scale_rejected_examples": scale_examples,
            "concurrency": YAHOO_STOCK_CONCURRENCY, "http_errors": dict(http_stats),
            "from": d_from_min, "to": d_to, "session": session.isoformat()}


async def backfill_weekly_history_yahoo(
    db,
    years_back: int = 5,
    on_progress: Optional[Callable[[int, int, str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    only: Optional[list] = None,
) -> dict:
    """stock_price_weekly を過去方向へ years_back 年まで延伸する（Yahoo Finance / #198）。

    背景: use_momentum=ON（macro_risk_return §9.8）は 52週先リターン＋12ヶ月モメンタムを
    同時に要求するため、週次株価の被覆が短いと walk-forward CV が 0 フォルドになる。
    各社の週次の最古 trade_date が today-years_back より新しい（＝過去が不足）場合に、
    不足期間を Yahoo から取得し record_prices_batch 経由で daily→weekly 再集約して埋める。

    ストレージ安全性: 1社処理ごとに record_prices_batch(trim=True) を呼び、daily を保持窓
    （DAILY_WINDOW_DAYS）以外は都度 trim する。これにより 5年×全社の daily が同時展開して
    Supabase Free 500MB を超えるのを防ぐ。weekly は古い daily から再集約済みのため情報損失なし。
    既存 weekly 行は ON CONFLICT UPDATE で同値上書き（破壊なし）。
    J-Quants カバー外の過去も Yahoo で取得でき、GitHub Actions（Azure IP）から動作する。

    `only`（edinet_code のリスト）を渡すとその社だけに絞る（#555）。用途は
    `scripts/resolve_price_suffix.py` からの呼び出し——サフィックスを解決しても
    毎晩の gap-fill が付けられるのは `today - DAILY_WINDOW_DAYS`（183日）＝約26週ぶんだけで、
    `z_momentum`（52週）にも `build_snapshots` の52週先ラベルにも届かない。
    全社を回すと数十時間かかるので、解決できた社だけを対象にする
    （`collect_macro_data(only=...)` と同じ絞り込みの作法）。
    """
    today     = date.today()
    floor_d   = date(today.year - years_back, today.month, today.day)
    floor_str = floor_d.isoformat()
    d_from    = floor_d.strftime("%Y%m%d")

    # 企業ごとの週次最古 trade_date（weekly 未収集の社はキー無し）
    min_week = dict(
        db.query(StockPriceWeekly.edinet_code,
                 sqla_func.min(StockPriceWeekly.trade_date))
        .group_by(StockPriceWeekly.edinet_code)
        .all()
    )

    q = (
        db.query(Company.sec_code, Company.edinet_code, Company.yahoo_suffix)
        .filter(Company.sec_code.isnot(None), Company.sec_code != "")
    )
    # `only is not None` で判定する。**空リストは「全社」ではなく「対象なし」**——
    # `if only:` にすると、解決0社だった回に全社 5年ぶんを取りに行って数十時間かかる。
    if only is not None:
        q = q.filter(Company.edinet_code.in_(list(only)))
    companies = q.all()

    # 取得対象: weekly 未収集、または最古日が floor より新しい（過去が不足する）社のみ
    to_fetch = []
    for sec_code, edinet_code, yahoo_suffix in companies:
        oldest = min_week.get(edinet_code)
        if oldest is None:
            d_to = today
        elif oldest > floor_str:
            d_to = date.fromisoformat(oldest) - timedelta(days=1)
        else:
            continue  # 既に years_back 以上カバー済み
        to_fetch.append((sec_code, edinet_code, d_to.strftime("%Y%m%d"), yahoo_suffix))

    total = len(to_fetch)
    if total == 0:
        log.info(f"backfill_weekly_history_yahoo: 全社 {years_back}年以上カバー済み（対象なし）")
        return {"skipped": True, "reason": "already_covered", "companies": 0}

    # 取ってくる範囲のすぐ後ろにある DB の最古の週次終値（#765）。Yahoo が株式併合を split と
    # して持つと過去側が比率倍で返り、DB の既存の週との境目に取引では起こりえない段差ができる。
    # この経路は範囲をまとめて書くので、段差があれば**その社は丸ごと書かない**（一部だけ書くと
    # 単位が混ざる）。
    oldest_close = prices_on_or_after(db, [x[1] for x in to_fetch], "0000-01-01")
    scale_rejected: list = []

    upserted = 0
    async with httpx.AsyncClient(timeout=60) as session:
        for i, (sec_code, edinet_code, d_to, suffix) in enumerate(sorted(to_fetch), 1):
            if cancel_check and cancel_check():
                if on_progress:
                    on_progress(i - 1, total, f"[週次backfill] 停止（{upserted}件保存済み）")
                return {"cancelled": True, "upserted": upserted, "companies": i - 1}

            rows = await fetch_yahoo_history(session, yahoo_ticker(sec_code, suffix),
                                             d_from, d_to, **yahoo_guard_kwargs(suffix))
            records = [
                {"edinet_code": edinet_code, "trade_date": r["trade_date"],
                 "close": r["close"], "volume": r.get("volume")}
                for r in rows if r.get("close")
            ] if rows else []
            brk = find_scale_break_against(oldest_close.get(edinet_code), records)
            if brk is not None:
                scale_rejected.append({"edinet_code": edinet_code, **brk})
                records = []
            if records:
                try:
                    # 1社ごとに trim=True：daily を都度 trim して保持窓外の過去を残さない
                    upserted += record_prices_batch(db, records, trim=True)
                except Exception as e:
                    # rollback しないと aborted transaction が次社以降へ持ち越され、
                    # 1社の失敗が残り全社を道連れにする（#470 で同型の握り方を点検）
                    db.rollback()
                    log.warning("週次backfill バッチ保存失敗 %s: %s", sec_code, e)

            if on_progress and (i % YAHOO_BACKFILL_PROGRESS_BATCH == 0 or i == total):
                on_progress(i, total, f"[週次backfill {i}/{total}] {sec_code} 累計{upserted}件")

            if YAHOO_STOCK_RATE_SLEEP > 0:
                await asyncio.sleep(YAHOO_STOCK_RATE_SLEEP)

    log.info(f"backfill_weekly_history_yahoo: {upserted}件の daily を保存し weekly を再集約（{total}社）")
    if scale_rejected:
        log.warning(f"backfill_weekly_history_yahoo: {SCALE_BREAK_RATIO:.0f}倍以上の段差があるため"
                    f"書かなかった {len(scale_rejected)}社（例: "
                    + " / ".join(scale_rejection_example(r) for r in scale_rejected[:3])
                    + "）＝株式併合を Yahoo が split として持つと比率倍の値が返る（#765）")
    return {"skipped": False, "upserted": upserted, "companies": total, "floor": floor_str,
            "scale_rejected": len(scale_rejected)}


# ---------------------------------------------------------------------------
# 週次株価の段差（株式分割の遡及調整もれ）検出・修復 — Issue #465
#
# stock_price_weekly は append-only で、分割が起きても過去行は再調整されない。
# J-Quants の AdjC（JPX公式・調整後）と突合すると 98〜99% は完全一致し、残り1〜2% が
# 分割係数ぶんずれる（ソニーG E01777 は 2024-09-27 に 13,365 → 2,861 ＝ ×0.214 ＝ 1/5）。
# 段差はリターン計算を分割日で破綻させるため、週次を入力に持つ M-1 / M-2 / M-6 に効く。
#
# 730日ぶんを全銘柄まとめて公式値へ置換する案は採らない: 大半は既に一致していて得るものが無く、
# trim_daily が収集ループ末尾で1回しか呼ばれないため未 trim の daily が約130万行積み上がり、
# 413MB / 500MB（余裕87MB）の Supabase Free を超える。段差銘柄だけを個別に直す。
# ---------------------------------------------------------------------------

async def _learn_jquants_coverage(session: httpx.AsyncClient, api_key: str) -> tuple:
    """契約カバレッジ窓 (from, to) を1リクエストで学ぶ（#465）。

    今日の日付は必ずエンバーゴ内にあるので 400＋窓の文言が返る（#462）。窓を先に知って
    突合日を窓内へ絞ることで、窓外を叩いて JQUANTS_RATE_SLEEP をまるごと捨てるのを避ける。
    文言が得られなければ (None, None)。契約失効等の 403 はそのまま送出する（打ち切り判断は上位）。
    """
    try:
        await _jquants_fetch_date(session, api_key, date.today().isoformat())
    except JQuantsOutOfCoverage as e:
        return e.cover_from, e.cover_to
    except JQuantsAccessError as e:
        # 契約失効とプラン制約は「日付を変えても直らない」＝突合そのものが成立しない。
        # 平常運転の warning に紛れさせず、理由を明示して送出する（#461）。
        log.error(f"J-Quants にアクセスできない（reason={e.reason}）: {e.message}")
        raise
    return None, None


def _pick_probe_dates(db, months: int, cover_from: str, cover_to: str) -> list:
    """突合に使う trade_date を月あたり1つ選ぶ（#465）。

    カレンダーから金曜を決め打ちにはしない——weekly の trade_date は「週内最終営業日」で、
    祝日が入れば木曜にもなる。**weekly に実在する trade_date のうち、その月で最も行数の
    多い日**を選べば非営業日を叩かずに済み、突合できる銘柄数も最大になる。
    同数のときは日付で決める（結果が実行ごとに入れ替わらないように・#464 の教訓）。
    """
    rows = db.execute(sqla_text(
        "SELECT trade_date, COUNT(*) AS n FROM stock_price_weekly "
        "WHERE trade_date BETWEEN :f AND :t GROUP BY trade_date"
    ), {"f": cover_from, "t": cover_to}).fetchall()

    by_month: dict = {}
    for td, n in rows:
        td = str(td)[:10]
        cur = by_month.get(td[:7])
        if cur is None or (n, td) > cur:
            by_month[td[:7]] = (n, td)

    picked = [v[1] for _, v in sorted(by_month.items())]
    if months and 0 < months < len(picked):
        # 端から端まで等間隔に間引く（先頭と末尾は必ず残す）
        step = (len(picked) - 1) / (months - 1) if months > 1 else 0
        picked = sorted({picked[round(i * step)] for i in range(months)})
    return picked


async def _probe_official_closes(db, session: httpx.AsyncClient, api_key: str,
                                 probe_dates: list, *, on_progress=None) -> dict:
    """probe_dates ごとに {edinet_code: 公式終値(AdjC)} を返す（#465）。

    5桁コードのうち**普通株（末尾0）を優先**して edinet_code へ割り当てる。優先しないと
    種類株の終値が混ざり、段差でない銘柄を段差として拾う（9434/5076/2593 が該当）。
    """
    sec_to_ec = {
        r.sec_code: r.edinet_code
        for r in db.query(Company.sec_code, Company.edinet_code)
        .filter(Company.sec_code.isnot(None), Company.sec_code != "").all()
    }
    out: dict = {}
    total = len(probe_dates)
    for i, d in enumerate(probe_dates, 1):
        if i > 1:
            await asyncio.sleep(JQUANTS_RATE_SLEEP)
        try:
            rows = await _jquants_fetch_date(session, api_key, d)
        except JQuantsOutOfCoverage:
            log.warning(f"突合日 {d} は契約窓の外側 → スキップ")
            continue
        picked: dict = {}
        for q in rows:
            code = str(q.get("Code", ""))
            ec   = sec_to_ec.get(code[:4])
            c    = q.get("AdjC")
            if not ec or c is None:
                continue
            prev = picked.get(ec)
            if prev is None or (is_common_stock_code(code)
                                and not is_common_stock_code(prev[0])):
                picked[ec] = (code, float(c))
        out[d] = {ec: v[1] for ec, v in picked.items()}
        if on_progress:
            on_progress(i, total, f"[突合 {i}/{total}] {d} {len(out[d])}銘柄")
    return out


def compare_official_vs_weekly(db, official: dict, threshold: float) -> dict:
    """公式終値と weekly.close_last を突合し、閾値以上ずれた銘柄を返す（#465）。

    official: {trade_date: {edinet_code: 公式終値}}（`_probe_official_closes` の戻り値）
    戻り値の breaks は max_dev 降順・同値は edinet_code 昇順で決定的に並べる。
    `jq_close` / `ratio` はスピンオフ換算（`spinoff_factor`・#568）後の公式値で表す。
    """
    worst: dict = {}
    compared = 0
    for d in sorted(official):
        jq = official[d]
        if not jq:
            continue
        rows = db.execute(sqla_text(
            "SELECT edinet_code, close_last FROM stock_price_weekly WHERE trade_date = :d"
        ), {"d": d}).fetchall()
        for ec, close_last in rows:
            if close_last is None or ec not in jq:
                continue
            dbv = float(close_last)
            if dbv <= 0:
                continue
            compared += 1
            # 公式が持たないスピンオフ調整を掛けて DB のスケールへ換算してから比べる（#568）。
            # 登録は除外ではなく換算＝DB が調整を失えば、ここで再び段差として出る。
            jqv = jq[ec] * spinoff_factor(ec, d)
            dev = abs(jqv - dbv) / dbv
            if dev < threshold:
                continue
            rec = worst.get(ec)
            if rec is None:
                rec = worst[ec] = {"edinet_code": ec, "hits": 0, "max_dev": -1.0}
            rec["hits"] += 1
            if dev > rec["max_dev"]:
                rec.update(max_dev=dev, ratio=jqv / dbv, worst_date=d,
                           db_close=dbv, jq_close=jqv)

    if worst:
        meta = {
            r.edinet_code: (r.sec_code, r.name, r.yahoo_suffix)
            for r in db.query(Company.edinet_code, Company.sec_code, Company.name,
                              Company.yahoo_suffix)
            .filter(Company.edinet_code.in_(list(worst))).all()
        }
        for ec, rec in worst.items():
            rec["sec_code"], rec["name"], rec["yahoo_suffix"] = meta.get(ec, (None, "", None))

    breaks = sorted(worst.values(), key=lambda r: (-r["max_dev"], r["edinet_code"]))
    return {"compared": compared, "breaks": breaks}


def _steps_from_closes(rows: list, threshold: float = ROUNDTRIP_THRESHOLD) -> list:
    """1社ぶんの日次終値から「隣接営業日の大きな段差」を抜き出す（#620）。

    `rows`: `[(trade_date "YYYY-MM-DD", close)]` の昇順。
    戻り値: `[(前日, 当日, 比)]`。比は `当日 / 前日`。

    `detect_roundtrip_scale_bands` の SQL（`LAG` で同じものを DB 側で計算する）と
    **同じ定義**であること。ここはその等価物をテストへ置くために切り出してある。
    """
    steps = []
    for (d0, c0), (d1, c1) in zip(rows, rows[1:]):
        if c0 is None or c1 is None:
            continue
        c0, c1 = float(c0), float(c1)
        if c0 <= 0 or c1 <= 0:
            continue
        r = c1 / c0
        if abs(r - 1.0) >= threshold:
            steps.append((d0, d1, r))
    return steps


def _pair_roundtrip_steps(
    steps: list,
    *,
    min_gap_days: int = ROUNDTRIP_MIN_GAP_DAYS,
    max_gap_days: int = ROUNDTRIP_MAX_GAP_DAYS,
    net_tol: float = ROUNDTRIP_NET_TOL,
) -> list:
    """段差を「飛んで戻る帯」へ組む（#620）。`steps` は `_steps_from_closes` の出力。

    帯とみなす条件は3つ。**企業イベントでは1つも説明できない形**であることが要点で、
    分割も無償割当も併合も「戻らない」——戻るのは、その区間だけ別のスケールで書かれた
    ときだけである。

    1. 2つの段差の向きが逆（片方が下げ、もう片方が上げ）
    2. 間隔が `min_gap_days` 以上 `max_gap_days` 以内——下限があるのは、catchup が作る帯は
       必ず窓ぶん（実測 11営業日）の長さを持つのに対し、**1日下げて翌日戻す形は
       ただの値動き**だからで、実測ではここが雑音の大半を占めた
    3. 2つの比の積が 1.0 の近傍（`net_tol`）＝往復して元へ戻っている

    **これは候補を出す道具**で、実際の値動きで往復した社も拾う（#620 の E02293 は
    `C == AdjC` ＝調整差が無く、6/16 の 808→1108 は本物の値動きだった）。確定は
    公式値との突合が要る。1つの段差は1つの帯にしか使わず、相手が複数成立するときは
    **最も戻り切っている（積が 1.0 に最も近い）相手**を採る——先着で確定させると、
    帯の内側にもう1つ段差があったときに誤った組を掴む。
    """
    bands, used = [], set()
    for i, (a0, a1, r_out) in enumerate(steps):
        if i in used:
            continue
        best = None
        for j in range(i + 1, len(steps)):
            if j in used:
                continue
            b0, b1, r_back = steps[j]
            gap = (date.fromisoformat(b1) - date.fromisoformat(a1)).days
            if gap > max_gap_days:
                break            # steps は日付昇順＝これ以降はもっと遠い
            if gap < min_gap_days:
                continue         # 数日で往復するのは値動き
            if (r_out - 1.0) * (r_back - 1.0) >= 0:
                continue         # 同じ向き＝往復ではない
            net = abs(r_out * r_back - 1.0)
            if net > net_tol:
                continue         # 戻り切っていない
            if best is None or net < best[0]:
                best = (net, j, b0, gap, r_back)
        if best is None:
            continue
        _, j, b0, gap, r_back = best
        bands.append({"start": a1, "end": b0, "days": gap,
                      "ratio_out": r_out, "ratio_back": r_back})
        used.update({i, j})
    return bands


def detect_roundtrip_scale_bands(
    db,
    *,
    only_ecs: Optional[list] = None,
    threshold: float = ROUNDTRIP_THRESHOLD,
    min_gap_days: int = ROUNDTRIP_MIN_GAP_DAYS,
    max_gap_days: int = ROUNDTRIP_MAX_GAP_DAYS,
    net_tol: float = ROUNDTRIP_NET_TOL,
) -> dict:
    """`stock_price_daily` から往復段差の帯を探す（読み取りのみ・#620）。

    段差の抽出は **SQL の `LAG` で DB 側に寄せる**。全社の日次を素で引くと約68万行を
    毎晩転送することになり、拾いたいのはそのうち数十行しかない。

    `only_ecs` を渡すとその社だけを見る。**毎晩の再発検知はこれを使う**——形だけでは
    「1つの列に2つのスケール」と「実際の値動きの往復」を分けられず（実測: 全社走査で
    283社が候補になり、そのうち本物は2社だった）、`AdjC != C` を今夜観測した社
    （`collect_stock_price_history_jquants` の `scale_mismatch_companies`）と
    交差させて初めて意味のある集合になる。

    戻り値: `{"companies": [{"edinet_code", "bands": [...]}], "steps": 段差の総数}`。
    """
    where_ec = "AND edinet_code = ANY(:ecs)" if only_ecs else ""
    params: dict = {"threshold": threshold}
    if only_ecs:
        params["ecs"] = list(only_ecs)
    rows = db.execute(sqla_text(f"""
        WITH d AS (
            SELECT edinet_code, trade_date, close,
                   LAG(close)      OVER w AS prev_close,
                   LAG(trade_date) OVER w AS prev_date
            FROM stock_price_daily
            WHERE TRUE {where_ec}
            WINDOW w AS (PARTITION BY edinet_code ORDER BY trade_date)
        )
        SELECT edinet_code, prev_date, trade_date, close / prev_close AS ratio
        FROM d
        WHERE prev_close > 0 AND close > 0
          AND ABS(close / prev_close - 1) >= :threshold
        ORDER BY edinet_code, trade_date
    """), params).all()

    by_ec: dict = defaultdict(list)
    for r in rows:
        by_ec[r.edinet_code].append((r.prev_date, r.trade_date, float(r.ratio)))

    companies = []
    for ec, steps in by_ec.items():
        bands = _pair_roundtrip_steps(steps, min_gap_days=min_gap_days,
                                      max_gap_days=max_gap_days, net_tol=net_tol)
        if bands:
            companies.append({"edinet_code": ec, "bands": bands})
    companies.sort(key=lambda c: c["edinet_code"])
    return {"companies": companies, "steps": len(rows)}


# ── 判定済みの帯の記録（#644）───────────────────────────────────────────────────
#
# 毎晩の検知は「形 ∩ 今夜 `AdjC != C` を報告した社」で、交差が**社単位**である。ADR-0053 の
# 確定条件のうち「帯の中に `AdjC≠C` の日がある」「その日の Yahoo 値が `AdjC` と食い違う」を
# 見ていないので、分割のある社で実際の値動きが往復すると毎晩警告される（実測 9/8〜9/11 に
# E01332・E01717・E34165）。常に点灯している警告は、本物が出ても見分けがつかない。
#
# そこで `repair_scale_mixture` の公式突合で**非該当**と決まった帯を記録し、夜間はそれを除いて
# 数える。記録するのは**社ではなく帯**で、鍵に帯の端の比を含める——同じ社に新しい帯が出れば、
# あるいは帯の値が書き換われば（再取得・分割修復）鍵が変わって再び警告される。ADR-0053 が
# 退けた「社の名簿」（古くなったことが失敗として現れない）とはここが違う。

def scale_band_key(ec: str, band: dict) -> tuple:
    """往復段差の帯の同一性。`(edinet_code, start, end, 往き比, 戻り比)`（比は小数4桁）。"""
    return (ec, str(band["start"]), str(band["end"]),
            round(float(band["ratio_out"]), 4), round(float(band["ratio_back"]), 4))


def _read_scale_band_verdicts(db) -> list:
    """記録の中身（帯の dict の一覧）。未設定は空。**壊れていたら送出する**——空扱いに
    すると「記録が読めない」が「判定済みが無い」に化ける（警告が増えるだけで済むが、
    読めなくなったこと自体に誰も気づかない）。"""
    raw = get_setting(db, KEY_SCALE_BAND_VERDICTS)
    if raw is None:
        return []
    doc = json.loads(raw)
    bands = doc.get("bands") if isinstance(doc, dict) else None
    if not isinstance(bands, list):
        raise ValueError(f"app_settings.{KEY_SCALE_BAND_VERDICTS} の書式が不正（bands が無い）")
    return bands


def load_judged_scale_bands(db) -> set:
    """非該当と判定済みの帯の鍵（`scale_band_key`）の集合。"""
    return {scale_band_key(e["edinet_code"], e) for e in _read_scale_band_verdicts(db)}


def record_scale_band_verdicts(db, rejected: list, confirmed: list = (), *,
                               today: Optional[date] = None) -> dict:
    """公式突合の結果を記録へ反映してコミットする。

    `rejected`: `[(edinet_code, band, reason)]`——非該当と決まった帯。追加（同じ鍵は上書き）。
    `confirmed`: `[(edinet_code, band)]`——確定した帯。記録にあれば外す。
    **判定不能の帯は渡さない**（取れなかったことを「非該当」と記録すると警告が消える）。
    保持窓（`DAILY_WINDOW_DAYS`）より古い帯は検知に現れようがないので、ここで掃除する。
    """
    today = today or date.today()
    horizon = (today - timedelta(days=DAILY_WINDOW_DAYS)).isoformat()
    entries = {scale_band_key(e["edinet_code"], e): e for e in _read_scale_band_verdicts(db)}

    cleared = sum(1 for ec, band in confirmed
                  if entries.pop(scale_band_key(ec, band), None) is not None)
    judged_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for ec, band, reason in rejected:
        k = scale_band_key(ec, band)
        entries[k] = {"edinet_code": ec, "start": k[1], "end": k[2],
                      "ratio_out": k[3], "ratio_back": k[4],
                      "reason": reason, "judged_at": judged_at}
    stale = [k for k, e in entries.items() if e["end"] < horizon]
    for k in stale:
        del entries[k]

    doc = {"version": 1,
           "bands": sorted(entries.values(),
                           key=lambda e: (e["edinet_code"], e["start"], e["end"]))}
    upsert_setting(db, KEY_SCALE_BAND_VERDICTS, json.dumps(doc, ensure_ascii=False))
    return {"recorded": len(rejected), "cleared": cleared,
            "pruned": len(stale), "total": len(entries)}


def oldest_daily_trade_date(db) -> Optional[str]:
    """`stock_price_daily` に残っている最古の日（保持窓の端・`exclude_judged_bands` の `oldest`）。"""
    v = db.execute(sqla_text("SELECT MIN(trade_date) FROM stock_price_daily")).scalar()
    return str(v)[:10] if v is not None else None


def _is_clipped_judged_band(ec: str, band: dict, judged: set, oldest: Optional[str]) -> bool:
    """記録の帯が保持窓の端で切り詰められたものか（#1086）。

    段差は前日の終値と比べるので、前日が窓から消えるとその日の段差も組めず、帯の始まりが
    後ろへずれる（往き比も変わる）。終わりの日と戻り比が同じで、記録の始まりが表の最古の日
    以前＝もう組めない日なら、同じ帯とみなす。始まりが表に残っているのに値が変わった帯
    （再取得・分割修復）は従来どおり判定をやり直させる。
    """
    if oldest is None:
        return False
    k = scale_band_key(ec, band)
    return any(j[0] == ec and j[2] == k[2] and j[4] == k[4]
               and j[1] < k[1] and j[1] <= oldest
               for j in judged)


def exclude_judged_bands(found: dict, judged: set, *, oldest: Optional[str] = None) -> tuple:
    """`detect_roundtrip_scale_bands` の結果から判定済みの帯を落とす。`(結果, 除いた帯の数)`。

    落とすのは**帯**であって社ではない。帯が1本も残らない社だけが一覧から消える。
    `oldest`（`oldest_daily_trade_date`）を渡すと、保持窓の端で始まりが切り詰められた
    判定済みの帯も落とす（#1086）。渡さなければ鍵の完全一致だけで判定する。
    """
    companies, n_excluded = [], 0
    for c in found["companies"]:
        ec = c["edinet_code"]
        keep = [b for b in c["bands"]
                if scale_band_key(ec, b) not in judged
                and not _is_clipped_judged_band(ec, b, judged, oldest)]
        n_excluded += len(c["bands"]) - len(keep)
        if keep:
            companies.append({**c, "bands": keep})
    return {**found, "companies": companies}, n_excluded


# ── #620 以降は混ざりようがない帯（#773）──────────────────────────────────────────
#
# 分割の波が来ると `AdjC≠C` の社が急増し、社単位の交差が実際の往復まで拾う（実測 9/29 に
# 15→68社、4社・13帯が警告され、公式突合で13帯すべて非該当）。そのうち開始日が
# `OFFICIAL_SCALE_WRITABLE_UNTIL` より後の帯は、突合しなくても混在ではありえない——その日付を
# 公式スケールで書いた者がいない。状態を持たない日付の線引きなので、保持窓（183日）が
# 境界を過ぎる 2026-12-21 以降はすべての帯がここで落ち、検知は鳴らなくなる。

def exclude_unmixable_bands(found: dict,
                            until: date = OFFICIAL_SCALE_WRITABLE_UNTIL) -> tuple:
    """開始日が `until` より後の帯を落とす。`(結果, 除いた帯の数)`（`exclude_judged_bands` と同じ形）。

    境界を跨ぐ帯（開始が `until` 以前）は残す——中に公式スケールで書かれえた日を含む。
    """
    limit = until.isoformat()
    companies, n_excluded = [], 0
    for c in found["companies"]:
        keep = [b for b in c["bands"] if str(b["start"])[:10] <= limit]
        n_excluded += len(c["bands"]) - len(keep)
        if keep:
            companies.append({**c, "bands": keep})
    return {**found, "companies": companies}, n_excluded


def roundtrip_log_line(n_checked: int, found: dict, n_excluded: int, *,
                       n_unmixable: int) -> str:
    """夜間ログの往復段差の1行（`scripts/check_nightly_collect.py` が読む）。

    **除いた帯の数は 0 でも必ず出す。** 出ていない晩＝この記録が入る前の書式＝「不明」と
    読めるようにするため（0 のとき行を省くと、旧書式の晩まで「除外 0」に見える）。
    `n_unmixable` は `exclude_unmixable_bands`（#773）、`n_excluded` は判定済みの記録（#644）が
    除いた帯の数。
    """
    excluded = (f"{OFFICIAL_SCALE_WRITABLE_UNTIL.isoformat()} より後に始まる帯 {n_unmixable}帯を除外"
                f"・判定済みの非該当 {n_excluded}帯を除外")
    comps = found["companies"]
    if not comps:
        return f"往復段差: なし（調整差のある {n_checked}社を検査・{excluded}）"
    names = ", ".join(c["edinet_code"] for c in comps[:5])
    return (f"**往復段差 {len(comps)}社**（例: {names}）＝調整差のある社の日次に"
            f"「飛んで戻る」帯がある。1つの列に2つのスケールが混ざった疑い。"
            f"`python -m scripts.repair_scale_mixture` で確認する（#620）・{excluded}")


# ── 取引では起こりえない段差（#765）─────────────────────────────────────────────
#
# Yahoo は TOB 後のスクイーズアウトの株式併合を split として登録し、比率倍の終値を返す。
# 判定そのもの（`is_scale_break` / `scale_keep_mask`）は collector_utils の純関数で、ここには
# Yahoo の書き手が共有する組み立てと、夜間の記録・走査・ログの書式を置く。ログの書式は
# `scripts/check_nightly_collect.py` が読むので、**ここが唯一の源**（書き写さない・#622）。

def _fmt_close(v) -> str:
    """終値の表示（桁区切り・整数なら小数を出さない）。"""
    if v is None:
        return "-"
    v = float(v)
    return f"{v:,.0f}" if v.is_integer() else f"{v:,.2f}".rstrip("0").rstrip(".")


def scale_rejection_example(r: dict) -> str:
    """捨てた社の例の1件（`E35289 2026-09-25 1,406 → 2026-09-28 1,688,467,584`）。"""
    head = f"{r['edinet_code']} "
    if r.get("from_date"):
        head += f"{r['from_date']} {_fmt_close(r.get('from_close'))} → "
    return head + f"{r.get('to_date')} {_fmt_close(r.get('to_close'))}"


def find_scale_break_against(anchor: Optional[dict], records: list) -> Optional[dict]:
    """Yahoo の1社ぶんのレコードを DB の基準値と並べ、最初の段差を返す（無ければ None）。

    範囲をまとめて書く経路（週次の遡及・手動の修復）用で、段差があれば社ごと書かない。
    `anchor` は `latest_prices` / `prices_on_or_after` の1件（`{"price", "date"}`）か None。
    """
    a_pt = (str(anchor["date"])[:10], anchor["price"]) if anchor else None
    brk = first_scale_break(merge_with_anchor(
        a_pt, [(str(r["trade_date"])[:10], r["close"]) for r in records]))
    if brk is None:
        return None
    return {"anchor_date": a_pt[0] if a_pt else None,
            "from_date": brk[0], "from_close": brk[1], "to_date": brk[2], "to_close": brk[3]}


def _scale_rejection(ec: str, anchor: Optional[dict], bars: list, dropped: list) -> dict:
    """gap-fill で捨てた社の記録（例として出す段差を1つ選ぶ）。"""
    a_date = str(anchor["date"])[:10] if anchor else None
    a_close = anchor["price"] if anchor else None
    far = [r for r in dropped if is_scale_break(a_close, r["close"])]
    if far:
        frm, to = (a_date, a_close), (far[0]["trade_date"][:10], far[0]["close"])
    else:
        # 基準が無い（株価ゼロ社）か、基準の近くに残したバーどうしに段差があった
        step = first_scale_break([(r["trade_date"][:10], r["close"]) for r in bars])
        if step is not None:
            frm, to = (step[0], step[1]), (step[2], step[3])
        else:
            frm, to = (a_date, a_close), (dropped[0]["trade_date"][:10], dropped[0]["close"])
    return {"edinet_code": ec, "anchor_date": a_date,
            "from_date": frm[0], "from_close": frm[1], "to_date": to[0], "to_close": to[1],
            "dropped": len(dropped)}


def classify_scale_rejections(db, rejected: list, *, today: Optional[date] = None) -> set:
    """捨てた社のうち**新しく起きた**社の edinet_code を返し、記録を更新してコミットする。

    同一性は「社＋基準にした DB の日付」。弾いている間は基準日が動かないので同じ事象は
    一度しか新規にならず、修復や回復で基準日が変わったあとの再発は新規として数える
    （社だけで覚えると一度記録した社の再発を永久に黙らせる＝ADR-0053 が退けた「社の名簿」）。

    **株価の収集を止めない**: 記録が読めない・書けないときは rollback して全社を新規として
    扱う（警告が増える側へ倒す）。弾いた社が無いときは設定表に触らない。
    """
    if not rejected:
        return set()
    today = today or date.today()
    today_s = today.isoformat()
    try:
        raw = get_setting(db, KEY_YAHOO_SCALE_REJECTIONS)
        doc = json.loads(raw) if raw else {"version": 1, "companies": {}}
        known = doc.get("companies") if isinstance(doc, dict) else None
        if not isinstance(known, dict):
            raise ValueError("companies が無い")
    except Exception as e:
        db.rollback()
        log.warning(f"app_settings.{KEY_YAHOO_SCALE_REJECTIONS} を読めないため"
                    f"全社を新規として扱う: {type(e).__name__}: {e}")
        known = {}

    new = set()
    for r in rejected:
        ec, anchor = r["edinet_code"], r.get("anchor_date") or ""
        prev = known.get(ec)
        if isinstance(prev, dict) and prev.get("anchor_date", "") == anchor:
            prev["last_seen"] = today_s
            continue
        new.add(ec)
        known[ec] = {"anchor_date": anchor, "first_seen": today_s, "last_seen": today_s,
                     "example": scale_rejection_example(r)}
    # 保持窓より長く観測されない社は捨てる（その間に Yahoo が落としたか、回復した）
    horizon = (today - timedelta(days=DAILY_WINDOW_DAYS)).isoformat()
    known = {ec: e for ec, e in sorted(known.items())
             if isinstance(e, dict) and str(e.get("last_seen", "")) >= horizon}
    try:
        upsert_setting(db, KEY_YAHOO_SCALE_REJECTIONS,
                       json.dumps({"version": 1, "companies": known}, ensure_ascii=False))
    except Exception as e:
        db.rollback()
        log.warning(f"app_settings.{KEY_YAHOO_SCALE_REJECTIONS} を書けなかった"
                    f"（株価の収集は継続）: {type(e).__name__}: {e}")
    return new


def scale_rejection_log_line(res: dict) -> str:
    """夜間ログの1行（`scripts/check_nightly_collect.py::RE_SCALE_REJ` が読む）。

    **0 社の晩も出す**＝行の無い晩（この記録が入る前の書式）を「不明」と読めるようにする。
    """
    n, new = res.get("scale_rejected", 0), res.get("scale_rejected_new", 0)
    line = (f"Yahoo スケール段差で不採用: {n}社・{res.get('scale_dropped_bars', 0)}本"
            f"（うち新規 {new}社）")
    ex = res.get("scale_rejected_examples") or []
    if not ex:
        return line
    return (line + "（例: " + " / ".join(scale_rejection_example(r) for r in ex[:3])
            + f"）＝DB の直前値と{SCALE_BREAK_RATIO:.0f}倍以上離れた値は書かない。"
            "株式併合を Yahoo が split として持った疑い（#765）")


def scan_price_scale_steps(db, ratio: float = SCALE_BREAK_RATIO) -> dict:
    """株価表（日次＝全行・週次＝全履歴）の隣り合う行に `ratio` 倍以上の段差が無いか走査する。

    読み取りのみ。書き手によらず表そのものを見る＝ガードの取りこぼしや、将来足される
    書き手・手動の修復が作った段差の保険（#765）。比較は掛け算の形にして 0 除算を持たない
    （Postgres は AND の短絡評価を保証しない）。SQLite と Postgres で同じ文が動く。
    """
    hits: list = []
    counts: dict = {}
    for table, key, col, label in (("stock_price_daily", "trade_date", "close", "daily"),
                                   ("stock_price_weekly", "week_start", "close_last", "weekly")):
        with db_timeouts(db, statement=HEAVY_STATEMENT_TIMEOUT):
            rows = db.execute(sqla_text(f"""
                WITH s AS (
                    SELECT edinet_code, {key} AS cur_date, {col} AS cur_close,
                           LAG({key}) OVER w AS prev_date,
                           LAG({col}) OVER w AS prev_close
                    FROM {table}
                    WINDOW w AS (PARTITION BY edinet_code ORDER BY {key})
                )
                SELECT edinet_code, prev_date, cur_date, prev_close, cur_close
                FROM s
                WHERE prev_close > 0 AND cur_close > 0
                  AND (cur_close >= :r * prev_close OR cur_close * :r <= prev_close)
                ORDER BY edinet_code, cur_date
            """), {"r": ratio}).all()
        counts[label] = len(rows)
        hits += [{"table": label, "edinet_code": r[0], "from_date": str(r[1]),
                  "to_date": str(r[2]), "from_close": float(r[3]), "to_close": float(r[4])}
                 for r in rows]
    return {"companies": sorted({h["edinet_code"] for h in hits}),
            "daily_steps": counts["daily"], "weekly_steps": counts["weekly"], "hits": hits}


def scale_step_log_line(res: dict) -> str:
    """夜間ログの1行（`scripts/check_nightly_collect.py::RE_SCALE_STEPS` が読む）。

    数えるのは**段差**であって行ではない（比率倍の帯は両端の2か所が段差になる）。
    """
    comps = res["companies"]
    line = (f"株価スケール段差（≥{SCALE_BREAK_RATIO:.0f}倍）: {len(comps)}社"
            f"（日次 {res['daily_steps']}件・週次 {res['weekly_steps']}件）")
    if not comps:
        return line
    seen, ex = set(), []
    for h in res["hits"]:
        if h["edinet_code"] not in seen:
            seen.add(h["edinet_code"])
            ex.append(f"{h['table']} " + scale_rejection_example(h))
    return (line + "（例: " + " / ".join(ex[:3]) + "）＝取引では起こりえない段差が株価表に"
            "残っている。Yahoo で取り直す修復コマンドは使わない（汚染を広げる）。"
            "docs/GOTCHAS.md の #765 を参照")


async def detect_price_scale_breaks(
    db,
    api_key: Optional[str] = None,
    *,
    months: int = PRICE_BREAK_PROBE_MONTHS,
    threshold: float = PRICE_BREAK_THRESHOLD,
    probe_dates: Optional[list] = None,
    on_progress: Optional[Callable] = None,
) -> dict:
    """weekly.close_last と J-Quants 公式値を突合し、段差の残る銘柄を返す（#465・読み取りのみ）。

    probe_dates を渡すと窓の学習と日付選定を省く（修復後の検算で同じ日付を使い回すため）。
    """
    api_key = api_key or os.environ.get("JQUANTS_API_KEY", "")
    if not api_key:
        raise RuntimeError("環境変数 JQUANTS_API_KEY が未設定です")
    async with httpx.AsyncClient(timeout=60) as session:
        cover = (None, None)
        if probe_dates is None:
            cover = await _learn_jquants_coverage(session, api_key)
            if not cover[0]:
                raise RuntimeError(
                    "J-Quants のカバレッジ窓を取得できなかった（契約状態と API 応答を確認）")
            probe_dates = _pick_probe_dates(db, months, cover[0], cover[1])
            log.info(f"突合日 {len(probe_dates)}件を選定（契約窓 {cover[0]} ~ {cover[1]}）")
        official = await _probe_official_closes(
            db, session, api_key, probe_dates, on_progress=on_progress)

    result = compare_official_vs_weekly(db, official, threshold)
    result["probe_dates"] = list(probe_dates)
    result["coverage"] = cover
    return result


def classify_unadjusted_breaks(found: dict, *, accepted: Optional[dict] = None,
                               withheld: Optional[dict] = None) -> dict:
    """`detect_price_scale_breaks` の結果から「未調整の分割・併合」の社を選ぶ（#1253・純関数）。

    **形だけでは選ばない**: 公式 AdjC と DB の比（`ratio`）が分割・併合の比（`snap_to_canonical`）に
    そろう社だけを残す。実際の値動きでは公式と DB が食い違わないので、ずれていて比が定番にそろうのは
    「DB だけ遡及調整されていない」形。定番の比の表は 1 より大きい側と小さい側で対になっていないので、
    1 より小さい比は逆数にしてから寄せる（1/1.1 の無償割当も 1.1 へ寄る）。合成（増資を含む等）は採らない。

    除くもの（数は返す＝黙って消さない）:
    - `withheld`（既定 `corporate_actions.WITHHELD_OFFICIAL_ADJUSTMENTS`）の社＝公式だけが調整し DB が正しい（#652）
    - `accepted`（既定 `collector_utils.PRICE_BREAK_ACCEPTED`）の社＝確かめて直さないと決めた社
    """
    accepted = PRICE_BREAK_ACCEPTED if accepted is None else accepted
    withheld = WITHHELD_OFFICIAL_ADJUSTMENTS if withheld is None else withheld
    hits, n_withheld, n_accepted, n_unsnapped = [], 0, 0, 0
    for b in found.get("breaks", []):
        ec, ratio = b["edinet_code"], b.get("ratio")
        if ec in withheld:
            n_withheld += 1
            continue
        if ec in accepted:
            n_accepted += 1
            continue
        if not ratio or ratio <= 0:
            n_unsnapped += 1
            continue
        canonical, _residual, kind = snap_to_canonical(ratio if ratio >= 1 else 1.0 / ratio)
        if kind not in ("split", "reverse"):
            n_unsnapped += 1
            continue
        hits.append({**b, "canonical": canonical if ratio >= 1 else 1.0 / canonical})
    return {"companies": hits, "n_breaks": len(found.get("breaks", [])), "n_withheld": n_withheld,
            "n_accepted": n_accepted, "n_unsnapped": n_unsnapped,
            "probe_dates": list(found.get("probe_dates", []))}


async def scan_unadjusted_corporate_actions(db, api_key: Optional[str] = None, *,
                                            months: int = NIGHTLY_PRICE_BREAK_PROBE_MONTHS) -> dict:
    """夜間の「未調整の分割・併合」の検知（#1253・読み取りのみ・直さない）。

    週次の終値を、契約窓の全体から等間隔に選んだ `months` 日で公式 AdjC と突合し（`detect_price_scale_breaks`）、
    比が分割・併合の比にそろう社を返す。直すのは人がコマンドで行う（`collector.py --repair-price-breaks [--persist]`）——GOTCHAS
    「株価のスケール（1）」が自動化しないと決めている（Yahoo で取り直す修復は #765 の汚染を広げうる）。

    直前に catchup が J-Quants を叩いているので、最初の問い合わせの前に `JQUANTS_RATE_SLEEP` 待つ
    （キーが無ければ待たずに落とす＝夜間は握って「検知に失敗」と出す）。
    """
    api_key = api_key or os.environ.get("JQUANTS_API_KEY", "")
    if not api_key:
        raise RuntimeError("環境変数 JQUANTS_API_KEY が未設定です")
    if JQUANTS_RATE_SLEEP > 0:
        await asyncio.sleep(JQUANTS_RATE_SLEEP)
    return classify_unadjusted_breaks(await detect_price_scale_breaks(db, api_key, months=months))


def unadjusted_split_log_line(res: dict) -> str:
    """夜間ログの1行（`scripts/check_nightly_collect.py::RE_UNADJ_SPLITS` が読む・#1253）。"""
    comps = res["companies"]
    line = (f"未調整の分割・併合: {len(comps)}社（公式 AdjC と 1% 超ずれ {res['n_breaks']}社・"
            f"突合 {len(res['probe_dates'])}日・比が分割にそろわない {res['n_unsnapped']}社・"
            f"DB が正と登録 {res['n_withheld']}社・直さないと登録 {res['n_accepted']}社を除く）")
    if not comps:
        return line
    ex = [f"{c.get('sec_code') or c['edinet_code']} 公式/DB={c['ratio']:.4f}" for c in comps[:3]]
    return (line + "（例: " + " / ".join(ex) + "）＝分割・併合の後で過去の株価が調整されていない。"
            "`python collector.py --repair-price-breaks` で確かめてから `--persist` で直す"
            "（docs/GOTCHAS.md「株価のスケール（1）」・#1253）")



# ── 札証・福証だけに上場する社の段差（#1441）────────────────────────────────────
def lasting_price_steps(rows, ratio: float = LOCAL_STEP_RATIO, return_bars: int = LOCAL_STEP_RETURN_BARS) -> list:
    """日付順の `[(日付, 終値)]` から、戻らない段差を選ぶ（純関数）。

    前の行との比が `ratio` 倍以上か `1/ratio` 以下の所を段差とし、続く `return_bars` 本のどれかが段差の半分以上
    （対数）を戻したら、戻った行まで飛ばす（戻る側も段差に数えない）。**最新の行の段差はすぐ出す**——確かめを待つ
    あいだ、割安に見えて買い候補に載るため。戻れば翌晩以降に消える。
    """
    out, i = [], 1
    while i < len(rows):
        (d0, before), (d1, after) = rows[i - 1], rows[i]
        if max(after / before, before / after) >= ratio:
            step = abs(math.log(after / before))
            back = next((j for j in range(i + 1, min(i + 1 + return_bars, len(rows)))
                         if abs(math.log(rows[j][1] / before)) < step / 2), None)
            if back is None:
                out.append({"from_date": d0, "from_close": before, "to_date": d1, "to_close": after,
                            "ratio": after / before})
            else:
                i = back
        i += 1
    return out


def scan_local_exchange_steps(db, *, accepted: Optional[dict] = None, registered: Optional[dict] = None) -> dict:
    """札証・福証だけに上場する社の日次に、戻らない段差が無いかを見る（#1441・読み取りのみ・直さない）。

    `scan_unadjusted_corporate_actions`（公式 AdjC との突合）の隙間を埋める。公式が無いので形だけで選ぶ＝**本物の
    急落・急騰でも出る**。人が会社の発表で確かめ、分割なら `corporate_actions.REGISTERED_SPLITS` へ、違えば
    `collector_utils.LOCAL_STEP_ACCEPTED` へ登録する。

    **登録済みの分割も、株価が直るまで出し続ける**（`registered`）。登録しただけで
    `scripts/repair_registered_splits.py` を回し忘れた状態を、夜間ログの警告の種類はほかに拾わない。直れば段差
    そのものが消える。対象が 0 社なら失敗にする（`yahoo_suffix` か日次が読めていない＝「疑いなし」ではない）。
    """
    accepted = LOCAL_STEP_ACCEPTED if accepted is None else accepted
    registered = REGISTERED_SPLITS if registered is None else registered
    closes: dict = {}
    for ec, sec_code, d, close in (
            db.query(StockPriceDaily.edinet_code, Company.sec_code, StockPriceDaily.trade_date, StockPriceDaily.close)
            .join(Company, Company.edinet_code == StockPriceDaily.edinet_code)
            .filter(Company.yahoo_suffix.isnot(None), StockPriceDaily.close > 0)
            .order_by(StockPriceDaily.edinet_code, StockPriceDaily.trade_date)):
        closes.setdefault((ec, sec_code), []).append((str(d)[:10], float(close)))
    if not closes:
        raise RuntimeError("札証・福証だけに上場する社の日次株価が 0 社（companies.yahoo_suffix か日次を読めていない）")
    hits, n_accepted = [], 0
    for (ec, sec_code), rows in closes.items():
        for s in lasting_price_steps(rows):
            if (ec, s["to_date"]) in accepted:
                n_accepted += 1
                continue
            hits.append({**s, "edinet_code": ec, "sec_code": sec_code,
                         "registered": any(s["from_date"] < ex <= s["to_date"]
                                           for ex, _, _ in registered.get(ec, ()))})
    return {"hits": hits, "n_checked": len(closes), "n_accepted": n_accepted}


def local_exchange_step_log_line(res: dict) -> str:
    """夜間ログの1行（`scripts/check_nightly_collect.py::RE_LOCAL_STEPS` が読む・#1441）。"""
    hits = res["hits"]
    line = (f"札証・福証の分割・併合の疑い: {len({h['edinet_code'] for h in hits})}社"
            f"（日次のある {res['n_checked']}社・受け入れ済み {res['n_accepted']}件を除く）")
    if not hits:
        return line

    def example(h):
        down = h["ratio"] < 1
        # 当日の値動きが乗るので、ぴったりの比（split）だけでなく composite も「近い」として出す（参考・判定には使わない）
        near, _residual, _kind = snap_to_canonical(1.0 / h["ratio"] if down else h["ratio"])
        notes = [] if near is None else [f"1:{near:g} の分割に近い" if down else f"{near:g}:1 の併合に近い"]
        notes += ["登録済み・株価が未修復"] if h["registered"] else []
        return (f"{h['sec_code'] or h['edinet_code']} {h['to_date']} {h['from_close']:g}→{h['to_close']:g}円"
                + (f"（{'・'.join(notes)}）" if notes else ""))

    return (line + "（例: " + " / ".join(example(h) for h in hits[:3]) + "）＝J-Quants が扱わない社なので、公式の記録は"
            "待っても来ない。会社の発表で比と日付を確かめ、分割なら corporate_actions.REGISTERED_SPLITS へ登録して "
            "`python -m scripts.repair_registered_splits`、分割でなければ collector_utils.LOCAL_STEP_ACCEPTED へ"
            "（docs/GOTCHAS.md・#1441）")


# ── 公式の係数だけで直した社の印（#466・#1279）────────────────────────────────
# `scripts/repair_splits_from_jquants.py --apply` は、Yahoo が調整しない企業イベント（自己株式の
# 無償割当など）を公式 AdjFactor だけで週次へ当てる。下の Yahoo 経路は該当社の**全履歴**を
# 取り直すので、その補正を黙って消す（#1279: E00484）。印は両方の道具が読み書きするので
# 本番側（ここ）に置く——本番のコードから `scripts/` を import しない。
# 形: {"applied_at", "issue", "cover", "fixed": {社: 更新週数}, "applied_at_by_ec": {社: 時刻},
#      "lost_by_ec": {社: {"at", "by"}}}。`fixed` に載る社だけが「公式の補正が今も載っている」。
OFFICIAL_SPLIT_STAMP_KEY = "splits_repaired_from_jquants"


def read_official_split_stamp(db) -> dict:
    """印を読む。無ければ {}。壊れた JSON は例外（空とみなすと2度掛けの守りが外れる）。"""
    raw = get_setting(db, OFFICIAL_SPLIT_STAMP_KEY)
    if not raw:
        return {}
    stamp = json.loads(raw)
    if not isinstance(stamp, dict):
        raise ValueError(f"app_settings.{OFFICIAL_SPLIT_STAMP_KEY} が dict ではない: {raw[:200]}")
    return stamp


def merge_official_split_stamp(stamp: dict, fixed: dict, *, cover, applied_at: str) -> dict:
    """今回直した社を既存の印へ**足す**（他社の記録を消さない・#1279）。純関数。

    古い形（`applied_at_by_ec` が無い）の社には、印全体の `applied_at` を社ごとの時刻として引き継ぐ。
    """
    old_fixed = dict(stamp.get("fixed") or {})
    at = dict(stamp.get("applied_at_by_ec") or {})
    for ec in old_fixed:
        at.setdefault(ec, stamp.get("applied_at"))
    lost = {ec: v for ec, v in (stamp.get("lost_by_ec") or {}).items() if ec not in fixed}
    out = dict(stamp)
    out.update(applied_at=applied_at, issue=466, cover=list(cover),
               fixed={**old_fixed, **fixed},
               applied_at_by_ec={**at, **{ec: applied_at for ec in fixed}})
    if lost:
        out["lost_by_ec"] = lost
    else:
        out.pop("lost_by_ec", None)
    return out


def drop_from_official_split_stamp(stamp: dict, ecs, *, at: str, by: str) -> tuple:
    """`ecs` のうち印に載る社を外し、`lost_by_ec` に記録する。(新しい印, 外した社) を返す。純関数。"""
    fixed = dict(stamp.get("fixed") or {})
    dropped = sorted(ec for ec in set(ecs) if ec in fixed)
    if not dropped:
        return stamp, []
    at_by = dict(stamp.get("applied_at_by_ec") or {})
    lost = dict(stamp.get("lost_by_ec") or {})
    for ec in dropped:
        fixed.pop(ec)
        at_by.pop(ec, None)
        lost[ec] = {"at": at, "by": by}
    out = dict(stamp)
    out.update(fixed=fixed, applied_at_by_ec=at_by, lost_by_ec=lost)
    return out, dropped


async def repair_price_scale_breaks(
    db,
    api_key: Optional[str] = None,
    *,
    persist: bool = False,
    months: int = PRICE_BREAK_PROBE_MONTHS,
    threshold: float = PRICE_BREAK_THRESHOLD,
    max_repair: int = PRICE_BREAK_MAX_REPAIR,
    only: Optional[Sequence[str]] = None,
    on_progress: Optional[Callable] = None,
) -> dict:
    """段差銘柄を Yahoo の全履歴で取り直し、同じ突合日で検算する（#465）。

    **既定は dry-run**（検出だけして書かない）。`persist=True` で初めて weekly を上書きする。
    検出が max_repair を超えたら書かずに中止する。

    `only`（edinet_code の並び）を渡すと、取り直すのはその社だけになる（#1408）。検出は全社の
    ままで、検出されたが対象外の社は `skipped`、指定したのに検出されなかった社は `not_detected`
    に入れて返す。検出には夜間が除く登録済みの社（`WITHHELD_OFFICIAL_ADJUSTMENTS` の DB が正しい
    社・`PRICE_BREAK_ACCEPTED` の直さないと決めた社）も出るので、夜間の警告が名指しした社だけを
    直すときに使う。上限（max_repair）は絞る前の検出の総数で判定する——総数が異常に多いのは
    突合側の前提が壊れた印で、絞っても止める。

    修復は該当銘柄の weekly 最古日から今日までを Yahoo で取り直し、`record_prices_batch`
    （daily upsert → 触れた週を再集約 → trim）へ通す。1社ごとに trim=True で回すので
    daily が同時展開して容量を食うことはない。

    検算で乖離が残った銘柄は `remaining` に入れて**そのまま報告する**（黙って通さない）。
    分割以外の理由でずれている銘柄は Yahoo で取り直しても収束しない。

    公式の係数だけで直した社（印 `OFFICIAL_SPLIT_STAMP_KEY` の `fixed`）を取り直すと、その補正は
    消える（#1279）。取り直しは止めない（新しい分割は Yahoo で直す必要がある）が、`official_lost`
    に入れて報告し、印からその社を外す——外すので `repair_splits_from_jquants --only <社> --apply`
    を `--force` 無しで掛け直せ、他社の記録も消えない。

    週次を書き換えても `financial_records` の株価・PER/PBR/時価総額は追随しないので、検算の後に
    **書けた社から失敗・残存を除いた社だけ**を `update_market_data_from_history(point_in_time=True,
    only=…)` で反映する（#1411・`repair_consolidation_prices` と同じ作法）。残存の社は直っていない
    値なので広げない。反映した社は `reflected`、更新したレコード数は `market_updated`（反映を
    回さなかったときは None）に入る。反映の失敗は握らずに送出する（要約は先にログへ出ている）。
    """
    found = await detect_price_scale_breaks(
        db, api_key, months=months, threshold=threshold, on_progress=on_progress)
    breaks, probe_dates = found["breaks"], found["probe_dates"]
    detected_ecs = {b["edinet_code"] for b in breaks}
    if only is None:
        targets, skipped, not_detected = list(breaks), [], []
    else:
        wanted = set(only)
        targets = [b for b in breaks if b["edinet_code"] in wanted]
        skipped = [b for b in breaks if b["edinet_code"] not in wanted]
        not_detected = sorted(wanted - detected_ecs)
    out = {
        "persisted": False, "aborted": False, "detected": len(breaks),
        "compared": found["compared"], "breaks": breaks,
        "probe_dates": probe_dates, "coverage": found["coverage"],
        "targets": targets, "skipped": skipped, "not_detected": not_detected,
        "repaired": 0, "failed": [], "remaining": [], "introduced": [],
        "official_lost": [], "reflected": [], "market_updated": None,
    }

    if len(breaks) > max_repair:
        out["aborted"] = True
        log.error(f"段差 {len(breaks)}社 が上限 {max_repair} を超過 → 書き込まず中止。"
                  f"突合側の前提（コード対応・契約窓・API 仕様）を先に確認すること")
        return out
    if not breaks:
        log.info(f"段差なし（突合 {found['compared']}件 / {len(probe_dates)}日）")
        return out
    if not targets:
        log.info(f"指定した社に段差なし（検出 {len(breaks)}社はすべて対象外・書き込みなし）")
        return out
    if not persist:
        log.info(f"段差 {len(breaks)}社を検出・取り直す対象 {len(targets)}社（dry-run: 書き込みなし）")
        return out

    # --- 修復 ---
    target_ecs = [b["edinet_code"] for b in targets]
    min_week = dict(
        db.query(StockPriceWeekly.edinet_code, sqla_func.min(StockPriceWeekly.trade_date))
        .filter(StockPriceWeekly.edinet_code.in_(target_ecs))
        .group_by(StockPriceWeekly.edinet_code).all()
    )
    d_to = date.today().strftime("%Y%m%d")
    total = len(targets)
    # DB の最新値（#765）。この道具が直すのは2〜10倍の分割の遡及調整もれで、100倍以上の
    # 食い違いを書くことは仕事に含まれない。Yahoo が全履歴を比率倍で揃えて返すと応答の中には
    # 段差が無いので、DB の値を基準に入れて比べる。
    anchors = latest_prices(db, target_ecs)
    official_fixed = set((read_official_split_stamp(db).get("fixed") or {}))
    written: list = []      # 週次を書けた社（検算の後に財務へ反映する候補・#1411）
    async with httpx.AsyncClient(timeout=60) as session:
        for i, b in enumerate(targets, 1):
            ec, sec = b["edinet_code"], b.get("sec_code")
            if not sec:
                out["failed"].append({"edinet_code": ec, "reason": "sec_code なし"})
                continue
            oldest = min_week.get(ec)
            d_from = (date.fromisoformat(str(oldest)[:10]) if oldest
                      else date.today() - timedelta(days=365 * 10)).strftime("%Y%m%d")
            suffix = b.get("yahoo_suffix")
            rows = await fetch_yahoo_history(session, yahoo_ticker(sec, suffix),
                                             d_from, d_to, **yahoo_guard_kwargs(suffix))
            recs = [{"edinet_code": ec, "trade_date": r["trade_date"],
                     "close": r["close"], "volume": r.get("volume")}
                    for r in (rows or []) if r.get("close")]
            brk = find_scale_break_against(anchors.get(ec), recs)
            if not recs:
                out["failed"].append({"edinet_code": ec, "reason": "Yahoo が空を返した"})
            elif brk is not None:
                out["failed"].append({
                    "edinet_code": ec,
                    "reason": f"スケール段差（≥{SCALE_BREAK_RATIO:.0f}倍）: "
                              + scale_rejection_example({"edinet_code": ec, **brk})})
            else:
                try:
                    # 1社ごとに trim=True：daily を保持窓外に溜めない（容量安全）
                    record_prices_batch(db, recs, trim=True)
                    out["repaired"] += 1
                    written.append(ec)
                    if ec in official_fixed:
                        # 書けた直後に1社ずつ印から外す（途中で落ちても、印は「補正が載っている」
                        # と言い張る側＝掛け直しを拒む安全側にしか残らない）
                        _forget_official_split_fix(db, ec)
                        out["official_lost"].append(
                            {"edinet_code": ec, "sec_code": sec, "name": b.get("name", "")})
                except Exception as e:
                    db.rollback()
                    out["failed"].append({"edinet_code": ec, "reason": str(e)[:150]})
            if on_progress:
                on_progress(i, total, f"[修復 {i}/{total}] {sec} 累計{out['repaired']}社")
            if YAHOO_STOCK_RATE_SLEEP > 0:
                await asyncio.sleep(YAHOO_STOCK_RATE_SLEEP)

    out["persisted"] = True

    # 週次価格キャッシュの世代印を進める（#480・ADR-0036）。
    # ここは**該当社の全期間**を Yahoo で取り直すため、行数も max(week_start) も変わらないのに
    # 過去の値だけが変わる＝差分ロードの指紋では**原理的に検出できない**唯一の経路。
    # `record_prices_batch` 側の構造的トリガ（保持窓より古い週の書き換え）でも拾えるが、
    # 1社でも失敗して rollback すると印が進まない可能性があるので、ここでも明示的に進める。
    if out["repaired"]:
        import weekly_price_cache
        weekly_price_cache.bump_generation_safely(
            db, f"repair-price-breaks: {out['repaired']} companies")

    # --- 検算: 同じ突合日で取り直し、修復対象の乖離が消えたかを見る ---
    after = await detect_price_scale_breaks(
        db, api_key, threshold=threshold, probe_dates=probe_dates, on_progress=on_progress)
    # 新規は「最初の検出に無かった社」。`only` で外した社は修復前から段差があるので新規に数えない
    repaired_set = set(target_ecs)
    out["remaining"] = [b for b in after["breaks"] if b["edinet_code"] in repaired_set]
    out["introduced"] = [b for b in after["breaks"] if b["edinet_code"] not in detected_ecs]
    log.info(f"段差修復: 検出{len(breaks)}社・対象{len(targets)}社 → 修復{out['repaired']}社 / "
             f"失敗{len(out['failed'])}社 / 残存{len(out['remaining'])}社 / "
             f"新規{len(out['introduced'])}社")

    # --- financial_records へ反映（#1411）: 書けて、失敗にも残存にも入らなかった社だけ ---
    # 全社で回すと約4.2万件を書き直すので必ず `only` で絞る（#765 と同じ）。
    not_fixed = ({f["edinet_code"] for f in out["failed"]}
                 | {b["edinet_code"] for b in out["remaining"]})
    reflect = [ec for ec in written if ec not in not_fixed]
    if reflect:
        out["market_updated"] = update_market_data_from_history(
            db, point_in_time=True, only=reflect)
        out["reflected"] = reflect
        log.info(f"段差修復: financial_records へ反映 {len(reflect)}社 / "
                 f"{out['market_updated']}件")
    return out


def _forget_official_split_fix(db, ec: str) -> None:
    """Yahoo で取り直した社を公式補正の印から外す（#1279）。"""
    stamp, dropped = drop_from_official_split_stamp(
        read_official_split_stamp(db), [ec],
        at=datetime.now(timezone.utc).isoformat(timespec="seconds"), by="repair-price-breaks")
    if dropped:
        upsert_setting(db, OFFICIAL_SPLIT_STAMP_KEY, json.dumps(stamp, ensure_ascii=False))
        log.warning(f"{ec}: 公式の係数だけで直した補正を Yahoo の取り直しで上書きした（#1279）。"
                    f"`python -m scripts.repair_splits_from_jquants --only {ec}` で確かめてから"
                    " `--apply` で掛け直す")


def _nearest_price(sorted_dates: list, price_dict: dict, target_str: str,
                   max_gap: int) -> Optional[float]:
    """昇順の日付文字列リスト `sorted_dates` から `target_str` に最も近い日付の
    価格（`price_dict[日付]`）を返す。最近傍の日付差が `max_gap` 日を超える場合は
    None。bisect で挿入位置を求め、その前後2候補のみを比較する。

    point-in-time マッチと Yahoo backfill の最近傍探索で共用する内部ヘルパー。
    """
    try:
        target = date.fromisoformat(target_str[:10])
    except (ValueError, TypeError):
        return None

    pos = bisect.bisect_left(sorted_dates, target_str)
    best_price = None
    best_gap = max_gap + 1

    for idx in (pos - 1, pos):
        if 0 <= idx < len(sorted_dates):
            td_str = sorted_dates[idx]
            try:
                td = date.fromisoformat(td_str[:10])
            except ValueError:
                continue
            gap = abs((td - target).days)
            if gap < best_gap:
                best_gap = gap
                best_price = price_dict[td_str]

    return best_price


def _compute_market_values(price: float, pl_eps, bs_bps, issued_shares,
                           bs_total_equity, dps) -> dict:
    """株価とバリュエーション指標を計算して書き込む列だけの dict を返す（#464）。

    ORM オブジェクトに触らない純関数にしてあるのは、**一括更新（bulk_update_mappings）と
    ORM 属性代入の両方から同じ計算を使うため**。ロジックを2箇所に置くと、片方だけ直したときに
    finalize と夜間差分で per/pbr が食い違う。

    指標が計算できない列はキーごと落とす（None を入れて既存値を潰さない）。
    """
    vals: dict = {"stock_price": price}
    if pl_eps and pl_eps > 0:
        vals["per"] = round(price / pl_eps, 2)
    if bs_bps and bs_bps > 0:
        vals["pbr"] = round(price / bs_bps, 2)
    _sh = (float(issued_shares) if (issued_shares and issued_shares > 0)
           else ((bs_total_equity / bs_bps)
                 if (bs_bps and bs_bps > 0 and bs_total_equity and bs_total_equity > 0)
                 else None))
    if _sh:
        vals["market_cap"] = round(price * _sh / 1_000_000, 2)
    if dps and dps > 0 and price > 0:
        vals["div_yield"] = round(dps / price * 100, 2)
    return vals


def _apply_price_to_record(rec, price: float) -> None:
    """財務レコードに株価・バリュエーション指標を書き込む（内部ヘルパー）。

    ORM 経路用。大量件数では `_compute_market_values` ＋ 一括更新を使うこと（#464）——
    ORM 属性代入は commit 時に1件1 UPDATE を発行し、往復レイテンシに比例して遅くなる
    （GHA↔Supabase で 42,289件が143分・ローカル往復 17.4ms なら約12分と、実行場所で10倍変わる）。
    """
    for col, val in _compute_market_values(
            price, rec.pl_eps, rec.bs_bps, rec.issued_shares,
            rec.bs_total_equity, rec.dps).items():
        setattr(rec, col, val)


def _fetch_latest_fin_by_ec(db, edinet_codes: list) -> dict:
    """各社の最新 **通期（annual）** FinancialRecord を1クエリで取得して
    {edinet_code: record} を返す。

    ROW_NUMBER() OVER (PARTITION BY edinet_code ORDER BY year DESC, period_end DESC)
    で最新行を確定するため、同一 year・複数 period_end が存在しても安全。
    N+1 クエリの代替として update_market_data_from_history から使用。

    `period_type == 'annual'` で絞るのは、株価・per/pbr/market_cap の書き込み先を
    `financial_metrics` VIEW（`WHERE fr.period_type = 'annual'`）と揃えるため（#421）。
    絞らないと同一 year に H1 が併存する社で period_end の新しい H1 行が「最新」に
    選ばれ、更新が H1 へ吸われて **annual 行の per/pbr が凍結する**（VIEW は H1 を
    見ないので画面上は「古い株価のまま」に見える）。H1 の period_end が annual を
    追い越すケースは #424 子1（H1 の定期収集）で増えるため、先に塞いでおく。
    """
    if not edinet_codes:
        return {}
    rn = sqla_func.row_number().over(
        partition_by=FinancialRecord.edinet_code,
        order_by=[FinancialRecord.year.desc(), FinancialRecord.period_end.desc()],
    ).label("rn")
    subq = (
        db.query(FinancialRecord.id, rn)
        .filter(FinancialRecord.edinet_code.in_(edinet_codes))
        .filter(FinancialRecord.period_type == "annual")
        .subquery()
    )
    # 必要な列だけを読む（#464）。全列 ORM ロードは転送量が無駄なうえ、返した ORM
    # オブジェクトを呼び出し側が書き換えると commit 時に1件1 UPDATE になる。
    return {
        r.edinet_code: r
        for r in db.query(
            FinancialRecord.id, FinancialRecord.edinet_code,
            FinancialRecord.pl_eps, FinancialRecord.bs_bps,
            FinancialRecord.issued_shares, FinancialRecord.bs_total_equity,
            FinancialRecord.dps,
        )
        .join(subq, (FinancialRecord.id == subq.c.id) & (subq.c.rn == 1))
        .all()
    }


# ── マクロデータ（為替・金利・指数・コモディティ）─────────────────────────

# ── 観測基準日（anchor）の群既定 ────────────────────────────────────────────
# `lag_days` は**この日に加算**されて trade_date になる。基準日が群ごとに違うため、
# **`lag_days` の数値を群をまたいで直接比較してはならない**（CONTEXT.md「公表ラグ補正」）。
# 四半期系列なら期首基準と期末基準で 90 日ぶんの下駄が付き、JP_REAL_GDP（FRED・135）と
# ESRI GDP（60）はどちらも実質「期末+45〜60日」を指す——この差が明文化されていなかった
# ことが #447 の旧診断（四半期系列に 80〜96 日の先読みがあるという誤り）を招いた。
#
#   period_start: 参照期間の**期首**日を基準にする（FRED / 日銀 / e-Stat / OECD）
#   period_end:   参照期間の**期末**＝翌期初日を基準にする（ESRI・_parse_esri_gdp_csv）
#   collection:   参照期間を持たず**収集日**そのものを使う（市場系・ニュース系・IMF 継続収集）
#
# 新しい収集チャネルを足すときはここへ 1 行加える（`tests/test_collect_macro.py::
# test_every_series_group_declares_anchor` が未宣言を落とす）。
SERIES_ANCHOR: dict[str, str] = {
    "MACRO_SERIES":       "collection",    # Yahoo の市場系（その日の終値）
    "FRED_SERIES":        "period_start",
    "BOJ_SERIES":         "period_start",
    "OECD_SERIES":        "period_start",
    "ESTAT_SERIES":       "period_start",
    "ESTAT_INDEX_SERIES": "period_start",
    "ESRI_SERIES":        "period_end",    # 参照四半期の翌四半期初日（下記 _parse_esri_gdp_csv）
    "IMF_SERIES":         "period_start",  # バックフィルは vintage 期首。継続収集は収集日
    "GDELT_SERIES":       "collection",
    "WIKIMEDIA_SERIES":   "collection",
    "MOF_SERIES":         "period_start",  # CSV の「基準日」＝観測日。lag_days で公表時点へ寄せる
}

# 市場系ティッカー定義（取得元は Yahoo Finance のみ）。category は 'fx' / 'rate' / 'equity' /
# 'commodity' / 'volatility'。stooq のフォールバックは #736 で撤去した（クラウド IP では 403、
# ローカルでも HTTP 200 のボット検証ページが返り、どの実行環境からも CSV が取れない）。
# VIX/DXY/US5Y/US30Y は #218 フェーズ1 で追加。これらが
# macro_data に実際に蓄積されたことを Actions で実証してから M-1 の特徴量（_MACRO_MAP）へ公開する。
MACRO_SERIES: list[dict] = [
    {"code": "USDJPY",    "name": "USD/JPY",      "category": "fx",         "yf_ticker": "USDJPY=X"},
    {"code": "EURJPY",    "name": "EUR/JPY",      "category": "fx",         "yf_ticker": "EURJPY=X"},
    {"code": "DXY",       "name": "ドル指数",     "category": "fx",         "yf_ticker": "DX-Y.NYB"},
    {"code": "US5Y",      "name": "米5年金利",    "category": "rate",       "yf_ticker": "^FVX"},
    {"code": "US10Y",     "name": "米10年金利",   "category": "rate",       "yf_ticker": "^TNX"},
    {"code": "US30Y",     "name": "米30年金利",   "category": "rate",       "yf_ticker": "^TYX"},
    # 日10年金利（JP10Y）は Yahoo `^JGB` 廃止（404）・stooq `10jpy.b` も0件で、**定義だけが残って
    # 1行も蓄積されない**系列だった（毎回2リクエスト空振りしてから「データ無し」で continue）。
    # #442 で削除。既定モデルは月次 FRED の `JP10Y_FRED`（下記）を使うため影響は無い。日次ソースは
    # 財務省「国債金利情報」CSV で取れることを #456 で確認済みだが、CSV パース経路のため
    # Yahoo 前提の本リストには乗らない。収集の実装は #458。
    {"code": "NIKKEI225", "name": "日経225",      "category": "equity",     "yf_ticker": "^N225"},
    # TOPIX 指数 ^TPX は Yahoo で配信停止（200 OK だが 0 件）。TOPIX 連動 ETF 1306.T
    # （NEXT FUNDS TOPIX・最長履歴・高流動）を代理に使う＝yoy/logret/zscore は指数と同等に追従。
    {"code": "TOPIX",     "name": "TOPIX",        "category": "equity",     "yf_ticker": "1306.T"},
    {"code": "SP500",     "name": "S&P500",       "category": "equity",     "yf_ticker": "^GSPC"},
    {"code": "VIX",       "name": "VIX恐怖指数",  "category": "volatility", "yf_ticker": "^VIX"},
    {"code": "WTI",       "name": "WTI原油",      "category": "commodity",  "yf_ticker": "CL=F"},
    {"code": "GOLD",      "name": "金",           "category": "commodity",  "yf_ticker": "GC=F"},
    # ── コモディティ・チャネル拡張（#358・ADR-0013）───────────────────────────
    # 日本株の業種別コモディティ感応度をカバー（銅=非鉄/電線/機械・天然ガス=電力ガス/化学・
    # 貴金属=商社/触媒/電子材料・穀物=食品/飼料）。Phase 0 疎通検証で全8系列が Yahoo v8 から
    # 6年 1506-1510 行取得可。VIX/DXY 同様、macro_data への
    # 蓄積を Actions で実証してから M-1/M-2/M-3 の特徴量（_MACRO_MAP・_DLM_MACRO_MAP）へ
    # 公開する（2PR 構成・#218 の公開フロー準拠）。
    #
    # BCOM は指数 `^BCOM` が 2026-07-17 を最後に配信停止（#438）。以降も timestamp 行だけは
    # 返るが close が全 null になるため `fetch_yahoo_history` は 0 件扱いで continue し、
    # 例外もエラーも出さないまま `macro_bcom_yoy`（M-1/M-2/M-6 既定）と `dlm_bcom`（M-3 既定）
    # が固定値を返し続けていた。TOPIX `^TPX`→`1306.T`（#250）と同じく**連動商品を代理**にする:
    # `DJP`（iPath Bloomberg Commodity ETN）は 2016-07-25 以降 BCOM の全 2,509 営業日を
    # カバーし、追従性は週次 logret corr 0.9906 / yoy corr 0.9957（2026-08-06 実測。次点は
    # DBC 0.9027・BCI 0.836）。`^BCOMTR`/`^DJUBS` は Yahoo で死亡、`^SPGSCI` は生存だが
    # エネルギー偏重で WTI と重複＝ADR-0013 が却下済み。
    # **series_code は BCOM のまま**（特徴量名・既定セットは不変）。DJP はトータルリターン型
    # ＝旧 ER 指数と水準体系が違うため、切替時は全期間（--years 11）で再収集して旧行を
    # 上書きすること。期間を絞ると新旧 level が混在し yoy が1年間壊れる。
    {"code": "BCOM",      "name": "ブルームバーグ商品指数", "category": "commodity", "yf_ticker": "DJP"},
    {"code": "COPPER",    "name": "銅先物",        "category": "commodity",  "yf_ticker": "HG=F"},
    {"code": "NATGAS",    "name": "天然ガス先物",  "category": "commodity",  "yf_ticker": "NG=F"},
    {"code": "SILVER",    "name": "銀先物",        "category": "commodity",  "yf_ticker": "SI=F"},
    {"code": "WHEAT",     "name": "小麦先物",      "category": "commodity",  "yf_ticker": "ZW=F"},
    {"code": "CORN",      "name": "トウモロコシ先物", "category": "commodity", "yf_ticker": "ZC=F"},
    {"code": "SOYBEAN",   "name": "大豆先物",      "category": "commodity",  "yf_ticker": "ZS=F"},
    {"code": "PLATINUM",  "name": "プラチナ先物",  "category": "commodity",  "yf_ticker": "PL=F"},
]

# ── FRED マクロ系列（クレジット・インフレ・JP金利・期間構造）──────────────────────────
# FRED_API_KEY が設定されている場合のみ収集。未設定時は collect_macro_data 内でスキップ。
# アカウント登録: https://fred.stlouisfed.org/docs/api/api_key.html （無料・要ユーザー登録）
# GitHub Actions シークレット名: FRED_API_KEY
# レート制限: 120 req/min → FRED_RATE_SLEEP=0.6s でバッファ込み
FRED_API_KEY  = os.getenv("FRED_API_KEY", "")
FRED_BASE_URL = "https://api.stlouisfed.org/fred/series/observations"
FRED_RATE_SLEEP = 0.6  # 120 req/min = 2/s → 0.6s でバッファ付き

FRED_SERIES: list[dict] = [
    {"code": "HY_OAS",       "name": "米HYスプレッド（OAS）",     "category": "credit",    "fred_id": "BAMLH0A0HYM2"},
    {"code": "IG_OAS",       "name": "米IGスプレッド（OAS）",     "category": "credit",    "fred_id": "BAMLC0A0CM"},
    # 非ICE代替の信用スプレッド（#381）。FRED は 2026-04 以降 ICE BofA 系列（HY_OAS/IG_OAS）を
    # ローリング3年窓に制限し 2023-06 以前を配信しないため、strict M-1 の学習窓が24ヶ月に律速される。
    # BAA10Y（Moody's Baa 社債利回り − 米10年金利）は Moody's 由来で truncate されず日次1986〜取得可能。
    # M-1/M-4 の既定信用ファクターをこちらへ移し、HY_OAS/IG_OAS は選択肢（直近3年窓）として残す。
    {"code": "BAA_SPREAD",   "name": "米Baa社債スプレッド（Baa−10Y）", "category": "credit", "fred_id": "BAA10Y"},
    {"code": "BREAKEVEN10Y", "name": "米10年BEI（インフレ期待）", "category": "inflation", "fred_id": "T10YIE"},
    # IRLTLT01JPM156N は OECD MEI 由来の**月次**系列（末尾 M156N）。freq を省くと
    # _GROUP_DEFAULT_FREQ["FRED_SERIES"]="daily"（許容14日）で判定され、平常運転の
    # 月次ラグ（実測 35〜64日）が毎晩 CRITICAL になる＝#444 の狼少年。
    # lag_days=64（#447 で 70 から是正・anchor=period_start）: **実配信ラグの実測上限**。
    # 2026-08-04 時点で6月分（obs=2026-06-01）は配信済み・7月分は未配信＝6月分は obs+64 には
    # 確実に存在した。この系列は #444 の再収集で全行の `created_at` が潰れており実測点が無い
    # （ADR-0028 規則6 の罠にかかった実例）ため、先読みゼロを保証できるのは上限側のこの値だけ。
    # 参考の推定値は 55（月中平均の確定31 + OECD MEI→FRED 取り込み20〈JP_UNEMP で実測〉+ 4）
    # だが、推定で下げると検証手段の無い先読みが残るため採らない。
    # **70 は上限 64 すら超えており trade_date が常に未来日だった**（max=2026-08-10＝6日先）。
    # 未来日の間は経過日数が負になり stale 判定が構造的に成立しない（ADR-0028 Consequences）。
    # stale_days=62: 理論最大 31日（観測周期31 + 実配信ラグ64 − lag_days 64）+ 観測周期31。
    {"code": "JP10Y_FRED",   "name": "日10年金利（FRED）",        "category": "rate",      "fred_id": "IRLTLT01JPM156N", "freq": "monthly", "lag_days": 64, "stale_days": 62},
    {"code": "T10Y2Y",       "name": "米10y−2yスプレッド",       "category": "rate",      "fred_id": "T10Y2Y"},
    # ── 政策不確実性（#404）─────────────────────────────────────────────────
    # Baker-Bloom-Davis の Economic Policy Uncertainty Index（新聞記事ベース）。日次版のため
    # lag_days / freq は不要（#379/#382 の低頻度変換窓・#381 の strict 律速をどちらも回避）。
    # 1985-01-01 開始・現役更新（2026-07-30 に fredgraph.csv で最終観測日を実測確認）。
    # 日本版 JPNEPUINDXM は FRED 側で 2016-04 凍結のため採らない（#253 の JP_IP と同型）。
    {"code": "US_EPU",        "name": "米 経済政策不確実性指数（日次）", "category": "uncertainty", "fred_id": "USEPUINDXD"},
    {"code": "US_EQUITY_EPU", "name": "米 株式市場関連 経済不確実性指数", "category": "uncertainty", "fred_id": "WLEMUINDXD"},
    # ── 日本 実体経済指標（#250・日本マクロのリバランス）─────────────────────────
    # FRED は観測値を「期の参照開始日」の日付で返す。実体経済指標は公表ラグが大きい
    # （GDP=期末から約1.5〜2か月、月次指標=約1か月）ため、lag_days 分だけ trade_date を
    # 後ろへシフトして「この日には知れた値」へ正規化する＝先読みバイアス（look-ahead）防止。
    # lag_days 未指定の既存5系列は 0=シフト無し（完全後方互換）。
    # 採用前に各 fred_id の最終更新日を確認すること（OECD 旧系列は凍結あり：CPALTT01JPM657N 等）。
    {"code": "JP_REAL_GDP",  "name": "日本 実質GDP",        "category": "real_economy", "fred_id": "JPNRGDPEXP",      "freq": "quarterly", "lag_days": 135},
    # lag_days=82（#447 で 60 から是正・anchor=period_start）: 労働力調査は調査月の翌月末に
    # 公表される（期首基準の最遅 62日）が、**FRED（OECD MEI 経由）への取り込みはさらに遅れる**。
    # 2026年5月分は総務省が 06-30 に公表し、FRED へ現れたのは 07-20（macro_data.created_at 実測
    # ＝期首から 80日）。62 + 20 = 82。総務省の公表日で線を引くと取り込み分がそのまま先読みに
    # なる——**先読みは収集元（FRED）の実配信ラグで判定する**（ADR-0028 規則4・CONTEXT.md
    # 「実配信ラグ」）。
    # stale_days=62: 理論最大 31日（観測周期31 + 実配信ラグ82 − lag_days 82）+ 観測周期31。
    {"code": "JP_UNEMP",     "name": "日本 失業率",         "category": "labor",        "fred_id": "LRUNTTTTJPM156S", "freq": "monthly",   "lag_days": 82, "stale_days": 62},
    # JP_IP (JPNPROINDMISMEI) は 2024-04-30 で凍結確認済み (#253)。e-Stat コネクタ実装まで除外。
    {"code": "JP_TRADE_BAL", "name": "日本 貿易収支",       "category": "trade",        "fred_id": "XTNTVA01JPQ664S", "freq": "quarterly", "lag_days": 135},
]
# FRED 低頻度系列の履歴確保（四半期 zscore は ≥20 点必要・[macro_snapshots]_macro_from_cache）。
# 市場系（years_back）より長く遡って観測点を担保する。
FRED_MIN_YEARS_BACK = 10

# ── 日銀 時系列統計 API（stat-search.boj.or.jp/api/v1）─────────────────────
# 認証不要・JSON。ADR-0006 §Decision-2。
# 注: ADR は api.boj.or.jp と記したが実エンドポイントは stat-search.boj.or.jp/api/v1
#   （2026-02 新 API 発表後も stat-search が正式エンドポイント）→ GOTCHAS.md に記載済み。
BOJ_BASE_URL  = "https://www.stat-search.boj.or.jp/api/v1"
BOJ_RATE_SLEEP = 0.5  # 同一 DB への連続リクエストに備えたバッファ

# freq="monthly" → SURVEY_DATES は YYYYMM（e.g. 202501）
# freq="quarterly" → SURVEY_DATES は YYYYQQ（01=Q1/4月, 02=Q2/7月, 03=Q3/10月, 04=Q4/翌1月）
#
# 公表日＝実配信日（日銀の時系列統計 API は公表と同時に反映される。2026年6月分の実測で
# M2 が 07-09・CGPI が 07-10 に `macro_data.created_at` へ現れ、下記カレンダーと一致した）:
#   マネーストック速報    翌月第7営業日（3月・9月分は金融機関からの入手が遅れ第9営業日）
#   マネタリーベース      翌月第2営業日
#   企業物価指数（CGPI）  翌月第8営業日（速報値）
#   短観                  調査月の初旬（4/7/10/12月）＝ lag_days=14 は保守側で余裕あり
# lag_days は anchor=period_start（SERIES_ANCHOR）＝参照月の**期首**へ加算される。月次3系列は
# 「月の最大日数 31 + 正月休みを挟む1月の第N営業日」を実配信ラグの理論最大として置き直した（#447）。
# stale_days は月次3系列とも 62日（ADR-0028 規則5）。lag_days を実配信ラグの理論最大以上に
# 取っているため健全時の理論最大遅延は観測周期 31 日を超えず、その 2 倍＝「公表を1回
# スキップしたら鳴る」線になる。
BOJ_SERIES: list[dict] = [
    {
        "code": "JP_M2",
        "name": "日本 M2（マネーストック）",
        "category": "money",
        "db": "MD02",
        "boj_code": "MAM1NAM2M2MO",
        "freq": "monthly",
        # 理論最大 45日＝31（月の最大日数）+ 14（正月休みを挟む1月の第7営業日）。マージン込み 47。
        # 実測 2026年6月分は 07-09 公表＝期首から 38日。旧値 21 は **17日の先読み**だった（#447）。
        "lag_days": 47,
        "stale_days": 62,
    },
    {
        "code": "JP_TANKAN_MFG_LARGE",
        "name": "短観 製造業大企業 業況DI",
        "category": "survey",
        "db": "CO",
        "boj_code": "TK99F1000601GCQ01000",
        "freq": "quarterly",
        "lag_days": 14,
    },
    {
        "code": "JP_TANKAN_NONMFG_LARGE",
        "name": "短観 非製造業大企業 業況DI",
        "category": "survey",
        "db": "CO",
        "boj_code": "TK99F2000601GCQ01000",
        "freq": "quarterly",
        "lag_days": 14,
    },
    {
        "code": "JP_TANKAN_MFG_SMALL",
        "name": "短観 製造業中小企業 業況DI",
        "category": "survey",
        "db": "CO",
        "boj_code": "TK99F1000601GCQ03000",
        "freq": "quarterly",
        "lag_days": 14,
    },
    {
        "code": "JP_TANKAN_NONMFG_SMALL",
        "name": "短観 非製造業中小企業 業況DI",
        "category": "survey",
        "db": "CO",
        "boj_code": "TK99F2000601GCQ03000",
        "freq": "quarterly",
        "lag_days": 14,
    },
    {
        "code": "JP_CGPI",
        "name": "日本 企業物価指数（国内・総平均）",
        "category": "price",
        "db": "PR01",
        "boj_code": "PRCG20_2200000000",
        "freq": "monthly",
        # 理論最大 46日＝31 + 15（正月休みを挟む1月の第8営業日）。マージン込み 47。
        # 実測 2026年6月分は 07-10 公表＝期首から 39日。旧値 30 は **9日の先読み**だった（#447）。
        "lag_days": 47,
        "stale_days": 62,
    },
    {
        "code": "JP_MONETARY_BASE",
        "name": "日本 マネタリーベース平均残高",
        "category": "money",
        "db": "MD01",
        "boj_code": "MABS1AN11",
        "freq": "monthly",
        # 理論最大 37日＝31 + 6（正月休みを挟む1月の第2営業日）。マージン込み 38。
        # 2026年6月分の公表は 07-02（翌月第2営業日）＝期首から 31日。旧値 14 は **17日の先読み**
        # だった（#447。macro_data.created_at は一括収集日 07-08 に潰れており公表日で判定した）。
        "lag_days": 38,
        "stale_days": 62,
    },
]

# ── OECD SDMX API（sdmx.oecd.org・認証不要）────────────────────────────────
# 匿名クエリのみサポート・APIキー不要（OECD公式ドキュメントで確認済み・2026-07-09実API検証）。
# レート制限: 明確な閾値は非公開（"responsive experience維持のため導入"とのみ公式記載）。
# 月次nightly収集想定のため保守的に OECD_RATE_SLEEP=1.0s を挟む。
# 公表ラグ: CLI は毎月公表・対象月から2か月遅れ（例: 7月公表分は5月確定値。ただし直近1-2か月分は
# 暫定値として先行掲載されることがある）。先読みバイアス防止のため lag_days=60（e-Stat 鉱工業指数
# JP_IIP と同水準）。ADR-0009・Issue #283。
OECD_BASE_URL   = "https://sdmx.oecd.org/public/rest/data"
OECD_RATE_SLEEP = 1.0

OECD_SERIES: list[dict] = [
    {
        "code": "JP_CLI",
        "name": "日本 OECD景気先行指数（CLI・振幅調整済）",
        "category": "leading",
        # dataflow: エージェンシー,データセットID,バージョン。series_key: 9次元
        # REF_AREA.FREQ.MEASURE.UNIT_MEASURE.ACTIVITY.ADJUSTMENT.TRANSFORMATION.TIME_HORIZ.METHODOLOGY
        # を明示指定（空欄=ワイルドカードだとサーバー側デフォルト解決に依存するため不使用）。
        "dataflow":   "OECD.SDD.STES,DSD_STES@DF_CLI,4.1",
        "series_key": "JPN.M.LI.IX._Z.AA.IX._Z.H",
        "lag_days": 60,
        # stale_days=35: 健全時の理論最大 5日（観測周期30 + 実配信ラグ35 − lag_days 60）に
        # 観測周期30日を足した値＝「公表を1回スキップしたら鳴る」（ADR-0028）。lag_days が
        # 実配信ラグより大きいため freq 既定 105日との乖離が 21倍あり、既定のままでは OECD が
        # 配信を止めても100日気づけない（2026-08-04 実測 lag は 4日）。
        "stale_days": 35,
    },
]

# ── e-Stat API（CPI）──────────────────────────────────────────────────────────
# ESTAT_API_KEY が設定されている場合のみ収集（FRED_API_KEY と同挙動）。
# アカウント登録: https://www.e-stat.go.jp/api/ （無料・要ユーザー登録）
# GitHub Actions シークレット名: ESTAT_API_KEY
# statsDataId=0003427113: 2020年基準消費者物価指数（月次〜1970年・年次集計が同一テーブルに混在）
#   cdCat01=0001: 総合, 0161: 生鮮食品を除く総合（非季調）
#   cdArea=00000: 全国, 13A01: 東京都区部（表示名は "13100 東京都区部" だが実際の @code は 13A01。
#     旧来の "13100" を cdArea に指定すると STATUS=1「該当データなし」で0件になる・#262 で実API確認）
#   cdTab=1: 表章項目「指数」＋lvTime=4: 時間軸レベル「月次」（#262）。
#     両方指定しないと表章項目・時間軸レベルが絞られず年次系列のみ返却される。
ESTAT_API_KEY  = os.getenv("ESTAT_API_KEY", "")
ESTAT_BASE_URL = "https://api.e-stat.go.jp/rest/3.0/app/json/getStatsData"

#
# 公表日＝実配信日（e-Stat は公表と同時に反映される。2026年6月分の全国 CPI は 2026-07-24 に
# `macro_data.created_at` へ現れ、総務省の公表カレンダーと一致した）。anchor=period_start:
#   全国       翌月の「19日を含む週の金曜」8:30（週は日曜始まり＝最遅 25日）
#   東京都区部 当月の「26日を含む週の金曜」8:30（速報性が高く当月中に出る）
# lag_days は参照月の**期首**へ加算されるため、理論最大は「月の最大日数 31 + 公表日」で置く。
ESTAT_SERIES: list[dict] = [
    {
        "code": "JP_CPI_TOTAL",
        "name": "日本 CPI 全国総合",
        "category": "price",
        "stats_data_id": "0003427113",
        "cd_tab": "1",
        "cd_cat01": "0001",
        "cd_area": "00000",
        # 理論最大 56日＝31 + 25（19日を含む週の金曜の最遅）。実測 2026年6月分は 07-24 公表
        # ＝期首から 53日。旧値 30 は **23日の先読み**で、M-1/M-2/M-3/M-6 の学習・バックテスト
        # 全般を成績が良く見える方向へ歪めていた（#447）。
        "lag_days": 56,
        # stale_days=62: 理論最大 31日（観測周期31 + 実配信ラグ56 − lag_days 56）+ 観測周期31
        # ＝「公表を1回スキップしたら鳴る」（ADR-0028 規則5）。
        "stale_days": 62,
    },
    {
        "code": "JP_CPI_CORE",
        "name": "日本 CPI 全国コア（生鮮除く）",
        "category": "price",
        "stats_data_id": "0003427113",
        "cd_tab": "1",
        "cd_cat01": "0161",
        "cd_area": "00000",
        "lag_days": 56,   # 全国総合と同一リリース（同上）
        "stale_days": 62,
    },
    {
        "code": "JP_CPI_TOKYO",
        "name": "日本 CPI 東京都区部総合",
        "category": "price",
        "stats_data_id": "0003427113",
        "cd_tab": "1",
        "cd_cat01": "0001",
        "cd_area": "13A01",
        # 都区部は**当月分を当月中**に出す。26日が日曜だと金曜が月末（30日月なら翌月1日）に
        # ずれ、期首からの最遅が 30日＝旧値 30 はマージンがちょうど 0 だった。祝日ずれの 1 日を
        # 足して 31 とする（先読みは無かったので再収集は全国 CPI のついで・#447）。
        "lag_days": 31,
        "stale_days": 62,
    },
]

# ── e-Stat API（鉱工業指数・在庫指数）───────────────────────────────────────
# ESTAT_API_KEY を共用（CPI と同じキー・同じスキップ挙動）。CPI（ESTAT_SERIES）とは
# @time のフォーマットが異なる: CPI は "YYYY0000MM" の自己記述コードで直接パース可能だが、
# 鉱工業指数は "0500100" のような連番コードで年月を直接表現しない。そのため cd_tab/cd_area
# は存在せず（表章項目・地域軸を持たないテーブル）、fetch_estat_index_series が
# metaGetFlg="Y" でメタ情報（time 軸 code→"YYYYMM"）を同一レスポンスに同梱取得して変換する。
# 統計表は「経済産業省 鉱工業指数」2020年基準・業種別・季節調整済指数【月次】（2018年1月～）。
# 鉱工業指数は基準改定（2010→2015→2020年基準）のたびに statsDataId が別テーブルへ切り替わり
# 旧テーブルは更新停止する（FRED 版 JPNPROINDMISMEI が2024-04-30凍結した根本原因と同型・#253）。
# 次回基準改定時（目安10年ごと）は本節の statsDataId を再調査すること。
# cd_cat01="0001000" は業種分類（cat01）の「鉱工業総合」（"0002000"=製造工業も選択可）。
#
# **2026-08-04 時点で e-Stat 側が停止している（#451）**: 統計表 0004052177 / 0004052179 は
# `UPDATED_DATE=2026-06-03` を最後に更新されず、収録は2026年3月分（trade_date=2026-04-30）まで。
# 経産省サイトでは6月分が 2026-07-31 に公表済みなのに API へ来ない。実 API で全162表を確認した
# ところ世代は3つ（2026-06-03 / 2024-07-05 / 2021-09-08）しかなく**月次更新の痕跡が世代を通じて
# 存在しない**（世代間隔 約23か月）。収集側は無実で、API が返す 99 行を全て取れている。
# 昇格ゲート（`--features macro_jp_iip_yoy,macro_jp_iip_inventory_yoy`）でも4検定すべて非有意
# だったため既定特徴量からは棄却済み（`_GATE_REJECTED_FEATURES`）。**収集は継続する**——
# e-Stat がいずれ更新すればデータは貯まり、再判定できる。鮮度判定は `EXCLUDED_SERIES` で退避。
ESTAT_INDEX_SERIES: list[dict] = [
    {
        "code": "JP_IIP",
        "name": "日本 鉱工業生産指数（季調済・鉱工業総合）",
        "category": "real_economy",
        "stats_data_id": "0004052177",
        "cd_cat01": "0001000",
        "lag_days": 60,
        # stale_days=60: 理論最大 30日（観測周期30 + 実配信ラグ60 − lag_days 60）+ 観測周期30
        # ＝公表1回スキップで鳴る（ADR-0028）。現在は EXCLUDED_SERIES で判定から外しているが、
        # 除外を解いたときに freq 既定 105日では今回の 96日停止を検知できないため定義に残す。
        "stale_days": 60,
    },
    {
        "code": "JP_IIP_INVENTORY",
        "name": "日本 鉱工業在庫指数（季調済・鉱工業総合）",
        "category": "real_economy",
        "stats_data_id": "0004052179",
        "cd_cat01": "0001000",
        "lag_days": 60,
        "stale_days": 60,
    },
]

# ── 内閣府ESRI 直接CSV配布（GDP需要項目・認証不要）──────────────────────────
# e-Stat API は「四半期別ＧＤＰ速報」がvintage別アーカイブテーブル（四半期ごとに個別
# statsDataId）しか持たず継続更新系列が存在しないため不採用（#286 実地検証済み）。
# 代わりに内閣府ESRIが配布する実額系列CSVを直接取得する。1994年1-3月期〜最新四半期までの
# 連続時系列が単一ファイルに収録されているため、1回のfetchで全期間バックフィルできる。
# URL例: https://www.esri.cao.go.jp/jp/sna/data/data_list/sokuhou/files/2026/qe261_2/tables/gaku-jk2612.csv
#   ディレクトリ名 qe{yy}{q}_{report}・ファイル名 gaku-jk{yy}{q}{report}.csv
#   {yy}=西暦下2桁, {q}=四半期番号(1-4), {report}=速報回(1=1次速報,2=2次速報)
# 四半期ごとに新ディレクトリが発行され旧ディレクトリは(年次改定等で)消滅することがある
# （2026-07-10実API検証: 2024年分の旧1次速報ディレクトリは404）ため固定URLではなく
# プロービング方式で最新の有効URLを探す。HEAD/GETいずれも同一ステータスを返すことを
# 実地確認済みだが、ファイルが小さい（約40KB）ためGET一発でプローブ兼取得を行う。
ESRI_BASE_URL     = "https://www.esri.cao.go.jp/jp/sna/data/data_list/sokuhou/files"
ESRI_QUARTERS_BACK = 4      # 直近何四半期分を候補にするか（公表遅延・年次改定の保守的マージン）
ESRI_REPORTS       = (2, 1)  # 各四半期で試す速報回。2次速報（確定に近い）を優先、無ければ1次

# 単位: 十億円（2020年基準連鎖価格）・実質季節調整系列。
# lag_days: 1次速報は四半期末から約45〜50日で公表される（例: 1-3月期の1次速報は5月中旬）。
# trade_date は「参照四半期の翌四半期初日」を基準日とする（quarter_start + 3か月）ため、
# 四半期末からの経過日数とほぼ同じ意味になる。既存 JP_REAL_GDP（FRED版・lag_days=135）は
# FRED取り込み自体の遅延を含む値であり単純に流用できないため、実際の1次速報公表タイミング
# （45〜50日）に安全マージンを載せた60日を採用（e-Stat鉱工業指数 JP_IIP と同水準）。
ESRI_SERIES: list[dict] = [
    {
        "code": "JP_GDP_PRIVATE_CONSUMPTION",
        "name": "日本 GDP 民間最終消費支出",
        "category": "real_economy",
        "esri_column": "PrivateConsumption",
        "lag_days": 60,
    },
    {
        "code": "JP_GDP_RESIDENTIAL_INV",
        "name": "日本 GDP 民間住宅投資",
        "category": "real_economy",
        "esri_column": "PrivateResidentialInvestment",
        "lag_days": 60,
    },
    {
        "code": "JP_GDP_CAPEX",
        "name": "日本 GDP 民間企業設備投資",
        "category": "real_economy",
        "esri_column": "Private Non-Resi.Investment",
        "lag_days": 60,
    },
    {
        "code": "JP_GDP_PUBLIC_INV",
        "name": "日本 GDP 公的固定資本形成（公共投資）",
        "category": "real_economy",
        "esri_column": "PublicInvestment",
        "lag_days": 60,
    },
]

# ── 財務省「国債金利情報」CSV（認証不要・#458）──────────────────────────────
# **日次の日本10年金利**。M-3（ADR-0012）は週次高頻度ファクター専用だが、`dlm_jp10y` だけは
# 月次 `JP10Y_FRED` を週次差分へ落とす例外として grandfathered されていた（週次差分の 76.89%
# がゼロ＝#456 実測）。理由は「日次の日本10年金利ソースが無い」だったが、これは Yahoo/stooq が
# 全滅していたことを一般化した誤りで、**公的機関（財務省）が日次で直配信していた**。
#
# 実測（2026-08-07 再確認・#456 と一致）:
#   全期間版 jgbcm_all.csv  1,174,446B / cp932 / CRLF / データ13,270行・和暦パース失敗0
#                           10年物は 1986-07-05〜2026-07-31 の 9,909営業日（それ以前は "-"）
#                           **月次更新**（当月分は入らない）
#   当月版   jgbcm.csv      565B / 当月の営業日のみ（実測 R8.8.3〜8.5）＝**日次更新**
# したがって「初回は全期間版で埋め、以降は当月版で差分」の2本立てにする（下の need_full）。
#
# パースの注意点（すべて実測で確認済み）:
#   - 和暦（`R8.8.4` → 2026-08-04）。元号開始年は MOF_ERA_BASE
#   - cp932 / CRLF / ヘッダ2行（タイトル行＋列名行）/ 欠測は `-`
#   - 10年物は列 index 10（列名「10年」）。末尾に空行と注意書き行が付くため、
#     **先頭が元号記号の行だけをデータ行とみなす**
#
# ライセンス: PDL1.0（公共データ利用規約 第1.0版）＝出典表示のみで加工・再配布可。
# 制約が明示されているのは測量法に基づく地図類のみで数値データは対象外。
MOF_JGB_ALL_URL     = "https://www.mof.go.jp/jgbs/reference/interest_rate/data/jgbcm_all.csv"
MOF_JGB_CURRENT_URL = "https://www.mof.go.jp/jgbs/reference/interest_rate/jgbcm.csv"
MOF_ERA_BASE = {"M": 1867, "T": 1911, "S": 1925, "H": 1988, "R": 2018}

MOF_SERIES: list[dict] = [
    # lag_days=2: 基準日 T の値は **T+1 に公表**される（2026-08-07 JST 01:40 時点で最新が
    # 08-05＝08-06 分は未掲載＝当日公表ではない）。T+2 なら公表時刻に関わらず確実に既知。
    #
    # **日次系列では「安全側に大きく取る」ができない**（#447 と ADR-0028 の Consequences が
    # 低頻度系列で言っていることの裏返し）。lag_days が実配信ラグを超えると `trade_date` が
    # 未来日になり、鮮度ゲートは `ahead_days > 観測周期` を CRITICAL にする。日次の観測周期は
    # **1日**なので、2日以上の過大シフトは即 CRITICAL＝毎晩 exit 2 で自動起票が回り続ける
    # （実測: lag_days=4 で max(trade_date)=2026-08-09 ＝ today+2）。月次・四半期のように
    # 理論最大へ寄せる運用はここでは採れず、**上限は実配信ラグそのもの**になる。
    # 収集が数週間たまったら `macro_data.created_at` で実配信ラグを実測して引き直すこと
    # （ADR-0028 規則4/6。初回バックフィル行は created_at が潰れるので、バックフィル日より
    # 後に初出した観測だけを使う）。
    # freq="daily" 既定（許容14日）で足りる＝個別 `stale_days` は置かない（ADR-0028 の個別
    # 指定は lag_days が1周期を超える系列の話で、ここは超えない）。
    {"code": "JP10Y_MOF", "name": "日10年金利（財務省・日次）", "category": "rate",
     "mof_column": 10, "freq": "daily", "lag_days": 2},
]

# ── IMF WEO（World Economic Outlook）見通し（認証不要・#284）──────────────────
# 匿名クエリのみ・APIキー不要（2026-07-11実API検証済み）。既存チャネルは全て実績値
# （trailing）のため、予測・見通し（forward-looking）チャネルはこれが初。
#
# vintage（先読みバイアス）の扱い（重要・2系統構成）:
#   1) バックフィル: IMF公式「Historical WEO Forecasts Database」（WEOhistorical.xlsx・
#      https://www.imf.org/external/pubs/ft/weo/data/WEOhistorical.xlsx）。各vintage
#      （Spring/Fall・1990年〜）時点で「翌年」に対して発表されていた予測値を保持する
#      point-in-time パネル。2026-07-11取得版は Spring1990〜Fall2022 まで収録
#      （fetch_imf_weo_historical が実データで確認）。
#   2) 継続収集: 現行 SDMX API（api.imf.org/external/sdmx/3.0）の最新 dataflow（"+"）から
#      「今日時点で分かっている翌年予測値」を trade_date=収集日 で追加する（他の市場系列
#      と同じ「収集日に真に既知だった値」方式＝先読みバイアスなし）。
#   実証済みの注意点: 現行 dataflow は公式 vintage 境界とは無関係に**随時改定**される
#      （同一 COUNTRY_UPDATE_DATE 属性でも v6.0.0/v9.0.0 で値が異なることを確認）ため、
#      過去日付に遡って適用すると先読みバイアス化する＝③のような固定vintage日付割当は
#      使わない。
#   既知の空白: 2023年4月〜2025年4月の4vintage分はバックフィル source（WEOhistorical.xlsx）
#      にも公式vintage archive（IMF.RES配下の `WEO_2025_OCT_VINTAGE` 等・2025年10月開始の
#      新制度）にも収録されておらず復元不可。継続収集が始まった時点から新しいvintageが
#      発表されるたびに自然に埋まっていく。
IMF_HIST_URL = "https://www.imf.org/external/pubs/ft/weo/data/WEOhistorical.xlsx"
IMF_BASE_URL = "https://api.imf.org/external/sdmx/3.0/data/dataflow/IMF.RES/WEO/+"

IMF_SERIES: list[dict] = [
    {
        "code": "JP_WEO_GDP_FCAST",
        "name": "日本 IMF WEO 実質GDP成長率見通し（翌年）",
        "category": "forecast",
        "indicator":    "NGDP_RPCH",  # SDMX API 側の指標コード
        "excel_column": "ngdp_rpch",  # WEOhistorical.xlsx 側の列サフィックス
        "lag_days": 45,
    },
    {
        "code": "JP_WEO_CPI_FCAST",
        "name": "日本 IMF WEO インフレ率見通し（翌年）",
        "category": "forecast",
        "indicator":    "PCPIPCH",
        "excel_column": "pcpi_pch",
        "lag_days": 45,
    },
]

# ── GDELT DOC 2.0 API（api.gdeltproject.org・認証不要・#406）──────────────────
# 世界のニュース記事を横断集計するプロジェクト。`mode=timeline*` は日次の集計系列を
# JSON で返すため、**銘柄別ではなくマクロ集約系列**として macro_data へ入れる
# （銘柄別日次は 4,000社×250営業日 ≈ 370MB/年で Supabase 無料枠に入らない・#406）。
#
# 実API検証（2026-07-31）:
#   - 配信開始は 2017-01-01。それ以前を startdatetime に指定すると
#     "Invalid query start date"（GDELT_START が下限）。
#   - 2017-01-01〜今日を1リクエストで投げても間引かれず日次のまま返る（3,473点を確認）＝
#     系列あたり1リクエストで全履歴が揃う。ページングもチャンク分割も要らない。
#   - レート制限は「1リクエスト/5秒」（超過時は HTTP 200 で本文にプレーンテキストの
#     警告を返す＝JSON パース不能）。**実体は間隔だけでなく短時間の累積クエリ数にも効く**：
#     開発中に数十回叩いた直後は 60 秒バックオフしても全滅し、3 分放置すると即復帰した
#     （2026-07-31 実測）。よって n 回目の待ちを GDELT_RATE_SLEEP × n 秒とする線形バックオフ
#     （最大 6+12+18+24=60 秒/系列）で再試行し、それでも駄目なら graceful skip する。
#     通常運用（3系列 × 日1回）はこの上限に触れない。
GDELT_BASE_URL   = "https://api.gdeltproject.org/api/v2/doc/doc"
GDELT_RATE_SLEEP = 6.0
GDELT_RETRIES    = 4
GDELT_START      = "20170101000000"   # DOC 2.0 の配信開始（これ以前は Invalid query start date）

GDELT_SERIES: list[dict] = [
    # tone は正負を跨ぐ（悲観=負・楽観=正）ため yoy は不可＝zscore 規約（macro_snapshots 側）。
    {"code": "JP_NEWS_TONE",      "name": "日本ニュース 平均トーン（GDELT）",
     "category": "sentiment", "mode": "timelinetone", "query": "sourcecountry:japan"},
    {"code": "JP_NEWS_ECON_TONE", "name": "日本 株式市場ニュース 平均トーン（GDELT）",
     "category": "sentiment", "mode": "timelinetone",
     "query": "sourcecountry:japan theme:ECON_STOCKMARKET"},
    # timelinevol は「全記事に占める該当記事の割合(%)」＝報道量（関心度）。
    {"code": "JP_NEWS_ECON_VOL",  "name": "日本 株式市場ニュース 報道量（GDELT・全記事比%）",
     "category": "attention", "mode": "timelinevol",
     "query": "sourcecountry:japan theme:ECON_STOCKMARKET"},
]

# ── Wikimedia Pageviews API（wikimedia.org/api/rest_v1・認証不要・#406）────────
# ja.wikipedia の記事別日次閲覧数。**User-Agent に連絡先（URL かメール）を含めないと
# 403**（robot policy）＝ httpx 既定 UA では取得できない（2026-07-31 実API検証）。
# 配信開始は 2015-07-01（WIKIMEDIA_START）。1リクエストで全期間（4,047点）が返る。
#
# 単一記事はニュース以外の流入（リンク元の変化・編集）でも跳ねるため、テーマごとに
# **複数記事の合算バスケット**を1系列とする。欠測日（API が項目ごと落とす）は 0 ではなく
# 「その記事の寄与なし」として合算から除外する（記事追加/削除で水準が段差になるのを避ける）。
WIKIMEDIA_BASE_URL   = "https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article"
WIKIMEDIA_UA         = "financial_app/1.0 (+https://github.com/kome-kome/financial_app)"
WIKIMEDIA_RATE_SLEEP = 1.0
WIKIMEDIA_START      = "20150701"   # Pageviews API の配信開始日
WIKIMEDIA_PROJECT    = "ja.wikipedia"

WIKIMEDIA_SERIES: list[dict] = [
    {"code": "JP_WIKI_MARKET_ATTN", "name": "日本 株式市場 関心度（ja.wikipedia 閲覧数）",
     "category": "attention", "articles": ["日経平均株価", "東京証券取引所"]},
    {"code": "JP_WIKI_MACRO_ATTN",  "name": "日本 景気・金融政策 関心度（ja.wikipedia 閲覧数）",
     "category": "attention",
     "articles": ["景気後退", "インフレーション", "日本銀行", "金融政策"]},
]


def all_macro_series() -> list[dict]:
    """収集対象の全系列定義を群の宣言順に返す（`SERIES_ANCHOR` が群の一覧の唯一の源・#744）。

    群を足したら `SERIES_ANCHOR` へ1行足すだけで API（routers/market.py）にも出る。
    """
    return [s for group in SERIES_ANCHOR for s in globals()[group]]


def _esri_candidate_urls(today: date) -> list[str]:
    """直近 ESRI_QUARTERS_BACK 四半期 × ESRI_REPORTS（2次優先）のURL候補を、
    新しい四半期・新しい速報回の順（最新四半期の2次速報が最優先）に生成する。"""
    q = (today.month - 1) // 3 + 1
    urls = []
    for i in range(ESRI_QUARTERS_BACK):
        total_q = today.year * 4 + (q - 1) - i
        year, qq = divmod(total_q, 4)
        qq += 1
        yy = f"{year % 100:02d}"
        for report in ESRI_REPORTS:
            urls.append(
                f"{ESRI_BASE_URL}/{year}/qe{yy}{qq}_{report}/tables/gaku-jk{yy}{qq}{report}.csv"
            )
    return urls


def _parse_esri_gdp_csv(text: str) -> dict[str, list[dict]]:
    """ESRI CSV本文（cp932デコード済みテキスト）を列名ごとの観測値へパースする。
    lag_days は未適用（trade_date は「参照四半期の翌四半期初日」の生値）。呼び出し側
    （fetch_esri_gdp_csv/collect_macro_data）が各系列の lag_days を適用する。
    CSVはカンマ区切り数値がダブルクォートで囲まれる箇所があるため csv モジュールでパースする
    （内部のカンマを区切りと誤認しない）。1列目は期ラベル（例 "1994/ 1- 3." "4- 6."）で、
    年は "/" 付きの行にのみ現れ、以降は前回の年を引き継ぐ。"""
    rows = list(csv.reader(io.StringIO(text)))

    header_idx = None
    for i, row in enumerate(rows):
        if any(cell.strip() == "PrivateConsumption" for cell in row):
            header_idx = i
            break
    if header_idx is None:
        log.warning("ESRI CSV ヘッダー行（PrivateConsumption）が見つからない")
        return {}

    header = [c.strip() for c in rows[header_idx]]
    col_index: dict[str, int] = {}
    for series in ESRI_SERIES:
        col_name = series["esri_column"]
        if col_name in col_index:
            continue
        try:
            col_index[col_name] = header.index(col_name)
        except ValueError:
            log.warning("ESRI CSV に列 %s が見つからない", col_name)
    if not col_index:
        return {}

    result: dict[str, list[dict]] = {name: [] for name in col_index}
    last_year: Optional[int] = None
    for row in rows[header_idx + 1:]:
        if not row or not row[0].strip():
            continue
        label = row[0].strip()
        if "/" in label:
            year_str, rest = label.split("/", 1)
            year_str = year_str.strip()
            if not year_str.isdigit():
                continue
            last_year = int(year_str)
        else:
            rest = label
        if last_year is None:
            continue
        month_str = rest.split("-", 1)[0].strip()
        if not month_str.isdigit():
            continue  # 脚注行（"＊年率で表示している。" 等）はここで除外される
        month = int(month_str)
        if month not in (1, 4, 7, 10):
            continue
        # 参照四半期の翌四半期初日を基準日とする（lag_days は呼び出し側で加算）。
        next_month = month + 3
        next_year  = last_year
        if next_month > 12:
            next_month -= 12
            next_year  += 1
        base_date = date(next_year, next_month, 1)

        for col_name, idx in col_index.items():
            if idx >= len(row):
                continue
            raw = row[idx].replace(",", "").strip()
            if not raw:
                continue
            try:
                value = float(raw)
            except ValueError:
                continue
            result[col_name].append({
                "trade_date": base_date.isoformat(),
                "open": None, "high": None, "low": None,
                "close": value, "volume": None,
            })
    return result


async def fetch_esri_gdp_csv(session: httpx.AsyncClient) -> dict[str, list[dict]]:
    """内閣府ESRI直接CSV配布からGDP需要項目CSVを1回のfetchで取得しパースする。
    直近 ESRI_QUARTERS_BACK 四半期×ESRI_REPORTS の候補URLを新しい順に試行し、
    最初にHTTP 200が返ったものを採用する（1ファイルに1994Q1〜最新まで全期間を含むため
    1回のfetchで足りる）。全候補が失敗した場合はログ警告のみで空dictを返す
    （他系列の収集を止めない・fetch_boj_series等と同じフェイルセーフ方針）。"""
    for url in _esri_candidate_urls(date.today()):
        try:
            r = await session.get(url, timeout=30)
        except Exception as e:
            log.debug("ESRI 取得失敗 %s: %s", url, type(e).__name__)
            continue
        if r.status_code != 200:
            continue
        try:
            text = r.content.decode("cp932")
        except UnicodeDecodeError as e:
            log.warning("ESRI CSV デコード失敗 %s: %s", url, e)
            return {}
        return _parse_esri_gdp_csv(text)

    log.warning(
        "ESRI GDP CSV 取得失敗: 候補URL全滅（直近%d四半期×速報%s）",
        ESRI_QUARTERS_BACK, ESRI_REPORTS,
    )
    return {}


def parse_mof_jgb_csv(text: str, column: int) -> list[dict]:
    """財務省「国債金利情報」CSV をパースして [{trade_date, close, ...}] を返す（#458）。

    text: cp932 からデコード済みの本文。column: 年限の列 index（10年物は 10）。
    ヘッダ2行・末尾の空行/注意書き行・欠測 `-` を落とし、和暦をISO日付へ変換する。
    **先頭が元号記号の行だけをデータ行とみなす**（注意書き行「最新の csv データが…」を
    行数や位置で切ると、行が増減したときに黙って壊れる）。
    """
    rows: list[dict] = []
    for cells in csv.reader(io.StringIO(text)):
        if not cells:
            continue
        head = cells[0].strip()
        if not head or head[0] not in MOF_ERA_BASE:
            continue          # タイトル行・列名行・空行・注意書き行
        try:
            era, rest = head[0], head[1:]
            y, m, d = rest.split(".")
            trade_date = date(MOF_ERA_BASE[era] + int(y), int(m), int(d))
        except (ValueError, KeyError):
            log.warning("MOF JGB: 和暦のパースに失敗しスキップ: %r", head)
            continue
        raw = cells[column].strip() if len(cells) > column else ""
        if not raw or raw == "-":
            continue          # 欠測（1986年以前の年限など）
        try:
            close = float(raw)
        except ValueError:
            log.warning("MOF JGB: 数値のパースに失敗しスキップ: %s %r", trade_date, raw)
            continue
        rows.append({"trade_date": trade_date.isoformat(), "close": close,
                     "open": None, "high": None, "low": None, "volume": None})
    return rows


async def fetch_mof_jgb_csv(session: httpx.AsyncClient, column: int,
                            full: bool) -> list[dict]:
    """財務省の国債金利 CSV を取得しパースする（#458）。

    full=True で全期間版（月次更新・1986年〜）、False で当月版（日次更新・当月のみ）。
    取得・パースの失敗はログ警告のみで空リストを返す（他系列の収集を止めない＝
    fetch_esri_gdp_csv / fetch_boj_series と同じフェイルセーフ方針）。
    """
    url = MOF_JGB_ALL_URL if full else MOF_JGB_CURRENT_URL
    try:
        r = await session.get(url, timeout=60)
        r.raise_for_status()
    except Exception as e:
        log.warning("MOF JGB 取得失敗 %s: %s", url, type(e).__name__)
        return []
    try:
        text = r.content.decode("cp932")
    except UnicodeDecodeError:
        log.warning("MOF JGB: cp932 でデコードできない %s", url)
        return []
    rows = parse_mof_jgb_csv(text, column)
    if not rows:
        log.warning("MOF JGB: データ行が1件も取れない %s", url)
    return rows


def _esri_apply_lag(rows: list[dict], lag_days: int) -> list[dict]:
    """_parse_esri_gdp_csv が返す生の観測値行に lag_days 分のシフトを適用する。"""
    if not lag_days:
        return rows
    shifted = []
    for r in rows:
        d = date.fromisoformat(r["trade_date"]) + timedelta(days=lag_days)
        shifted.append({**r, "trade_date": d.isoformat()})
    return shifted


async def fetch_fred_series(
    session: httpx.AsyncClient,
    fred_id: str,
    date_from: str,  # "YYYY-MM-DD"
    date_to:   str,  # "YYYY-MM-DD"
    lag_days: int = 0,
) -> list:
    """FRED API から指定系列の観測値を取得する（日次・月次両対応）。
    欠損値（"."）と None はスキップ。月次系列は FRED が1か月1観測を返すので結果も月次になる。
    lag_days > 0 のとき、observation の日付（期の参照開始日）を lag_days 分だけ後ろへ
    シフトして trade_date とする＝公表ラグ補正（実体経済指標の先読みバイアス防止）。"""
    params = {
        "series_id":         fred_id,
        "api_key":           FRED_API_KEY,
        "file_type":         "json",
        "observation_start": date_from,
        "observation_end":   date_to,
    }
    try:
        r = await session.get(FRED_BASE_URL, params=params, timeout=30)
        r.raise_for_status()
        data = r.json()
    except httpx.HTTPStatusError as e:
        # URL にクエリで api_key を渡しているため e をそのまま出すと鍵が漏洩する
        log.warning("FRED 取得失敗 %s: HTTP %s", fred_id, e.response.status_code)
        return []
    except Exception as e:
        log.warning("FRED 取得失敗 %s: %s", fred_id, type(e).__name__)
        return []

    rows = []
    for obs in data.get("observations", []):
        v = obs.get("value", ".")
        if v == "." or v is None:
            continue
        try:
            obs_date = obs["date"]
            if lag_days:
                obs_date = (date.fromisoformat(obs_date) + timedelta(days=lag_days)).isoformat()
            rows.append({
                "trade_date": obs_date,
                "open":   None,
                "high":   None,
                "low":    None,
                "close":  float(v),
                "volume": None,
            })
        except (ValueError, KeyError):
            continue
    return rows


async def fetch_boj_series(
    session: httpx.AsyncClient,
    db: str,
    boj_code: str,
    date_from: str,  # "YYYYMM"
    date_to:   str,  # "YYYYMM"
    lag_days: int = 0,
    freq: str = "monthly",
) -> list:
    """日銀時系列統計 API（stat-search.boj.or.jp/api/v1/getDataCode）から観測値を取得する。
    monthly: SURVEY_DATES は YYYYMM。quarterly: SURVEY_DATES は YYYYQQ（01-04=Q1-Q4）。
    四半期 Q1=4月公表, Q2=7月公表, Q3=10月公表, Q4=翌年1月公表 として calendar date へ変換後
    lag_days 分だけ後ろへシフトして trade_date とする。
    quarterly 系列の startDate/endDate は YYYYQQ 形式に変換して送信（YYYYMM だと 400）。"""
    _Q_RELEASE_MONTH = {1: 4, 2: 7, 3: 10, 4: 1}

    if freq == "quarterly":
        def _yyyymm_to_boj_quarter(yyyymm: str) -> str:
            year, month = int(yyyymm[:4]), int(yyyymm[4:])
            if month <= 3:   return f"{year - 1}04"  # Jan-Mar → Q4 of prev year
            elif month <= 6: return f"{year}01"       # Apr-Jun → Q1
            elif month <= 9: return f"{year}02"       # Jul-Sep → Q2
            else:            return f"{year}03"        # Oct-Dec → Q3
        date_from = _yyyymm_to_boj_quarter(date_from)
        date_to   = _yyyymm_to_boj_quarter(date_to)

    params = {
        "format":    "json",
        "db":        db,
        "startDate": date_from,
        "endDate":   date_to,
        "code":      boj_code,
    }
    try:
        r = await session.get(f"{BOJ_BASE_URL}/getDataCode", params=params, timeout=30)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        log.warning("BOJ 取得失敗 %s/%s: %s", db, boj_code, type(e).__name__)
        return []

    if data.get("STATUS") != 200:
        log.warning("BOJ 取得失敗 %s/%s: STATUS=%s", db, boj_code, data.get("STATUS"))
        return []

    rows = []
    for series in data.get("RESULTSET", []):
        vdata = series.get("VALUES", {})
        survey_dates = vdata.get("SURVEY_DATES", [])
        values       = vdata.get("VALUES", [])
        for sd, v in zip(survey_dates, values):
            if v is None:
                continue
            sd_str = str(sd)
            if freq == "quarterly":
                year    = int(sd_str[:4])
                quarter = int(sd_str[4:])
                month   = _Q_RELEASE_MONTH[quarter]
                if quarter == 4:
                    year += 1
                obs_date = date(year, month, 1).isoformat()
            else:
                year     = int(sd_str[:4])
                month    = int(sd_str[4:])
                obs_date = date(year, month, 1).isoformat()
            if lag_days:
                obs_date = (date.fromisoformat(obs_date) + timedelta(days=lag_days)).isoformat()
            rows.append({
                "trade_date": obs_date,
                "open": None, "high": None, "low": None,
                "close": float(v), "volume": None,
            })
    return rows


async def fetch_oecd_series(
    session: httpx.AsyncClient,
    dataflow: str,
    series_key: str,
    date_from: str,  # "YYYY-MM"
    lag_days: int = 0,
) -> list:
    """OECD SDMX API（sdmx.oecd.org/public/rest/data）から月次系列を取得する。
    認証不要（匿名クエリのみサポート・APIキー不要）。CSV形式（csvfilewithlabels）で取得し
    TIME_PERIOD（"YYYY-MM"）/OBS_VALUE 列をパースする。存在しない series_key は
    404 "NoRecordsFound" を返す（2026-07-09実API検証済み）。"""
    url = f"{OECD_BASE_URL}/{dataflow}/{series_key}"
    params = {"startPeriod": date_from, "format": "csvfilewithlabels"}
    try:
        r = await session.get(url, params=params, timeout=30)
        r.raise_for_status()
        df = pd.read_csv(io.StringIO(r.text), usecols=["TIME_PERIOD", "OBS_VALUE"])
    except Exception as e:
        log.warning("OECD 取得失敗 %s: %s", series_key, type(e).__name__)
        return []

    rows = []
    for _, row in df.dropna(subset=["OBS_VALUE"]).iterrows():
        try:
            year, month = (int(x) for x in str(row["TIME_PERIOD"]).split("-"))
            obs_date = date(year, month, 1).isoformat()
            if lag_days:
                obs_date = (date.fromisoformat(obs_date) + timedelta(days=lag_days)).isoformat()
            rows.append({
                "trade_date": obs_date,
                "open": None, "high": None, "low": None,
                "close": float(row["OBS_VALUE"]), "volume": None,
            })
        except (ValueError, TypeError):
            continue
    return rows


async def fetch_estat_series(
    session: httpx.AsyncClient,
    stats_data_id: str,
    cd_tab: str,
    cd_cat01: str,
    cd_area: str,
    date_from: str,  # "YYYYMM000000"
    date_to:   str,  # "YYYYMM000000"
    lag_days: int = 0,
) -> list:
    """e-Stat API（api.e-stat.go.jp）から月次統計を取得する。ESTAT_API_KEY が必要。
    @time 実測フォーマットは月次 "YYYY" + "00" + "MM" + "MM"（月を2回繰り返す。例 2024年12月＝
    "2024001212"）・年度（会計年度集計）は "YYYY" + "10" + "0000"。年度行の先頭6文字が偶然
    "YYYY10" になり月=10と誤読される事故があった（#256）ため、月は末尾2文字から取り出す。
    cdTab（表章項目=1:指数）と lvTime（時間軸レベル=4:月次）の両方が必須（#262 で実 API 検証済み。
    片方だけでは年次行が混入するか解析失敗になる。過去の lvTime 単体試行が失敗したのは cdTab
    未指定のままだったため）。"""
    params = {
        "appId":        ESTAT_API_KEY,
        "statsDataId":  stats_data_id,
        "cdTab":        cd_tab,
        "cdCat01":      cd_cat01,
        "cdArea":       cd_area,
        "cdTimeFrom":   date_from,
        "cdTimeTo":     date_to,
        "lvTime":       "4",
        "lang":         "J",
        "metaGetFlg":   "N",
    }
    try:
        r = await session.get(ESTAT_BASE_URL, params=params, timeout=30)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        log.warning("e-Stat 取得失敗 %s/%s: %s", stats_data_id, cd_cat01, type(e).__name__)
        return []

    try:
        values = (
            data["GET_STATS_DATA"]["STATISTICAL_DATA"]["DATA_INF"]["VALUE"]
        )
    except (KeyError, TypeError):
        log.warning("e-Stat レスポンス解析失敗 %s/%s", stats_data_id, cd_cat01)
        return []

    if isinstance(values, dict):
        values = [values]

    rows = []
    for val in values:
        raw_v = val.get("$")
        t     = val.get("@time", "")
        if raw_v is None or t == "":
            continue
        # @cat01/@area が VALUE 要素に存在する場合のみフィルタ（属性なし = API 側で既に絞込済み）。
        # 属性なしのとき None != cd_cat01 → 全行スキップになるため "in val" チェックが必須。
        if cd_cat01 and "@cat01" in val and val["@cat01"] != cd_cat01:
            continue
        if cd_area and "@area" in val and val["@area"] != cd_area:
            continue
        try:
            # "YYYY" + "00" + "MM" + "MM"（月次・月が2回繰り返される）。年は先頭4文字、
            # 月は末尾2文字（[6:8] と同値）から取り出す。[4:6] は月ではなく年次/月次の
            # 区分マーカー（月次="00"・年度="10"）なので月として読んではいけない。
            year   = int(t[:4])
            month  = int(t[8:10])
            obs_date = date(year, month, 1).isoformat()
            if lag_days:
                obs_date = (date.fromisoformat(obs_date) + timedelta(days=lag_days)).isoformat()
            rows.append({
                "trade_date": obs_date,
                "open": None, "high": None, "low": None,
                "close": float(raw_v), "volume": None,
            })
        except (ValueError, IndexError):
            continue
    # 同 trade_date が複数行ある場合（API が同一時点を複数カテゴリで返す等）は最後の値で dedup。
    seen: dict = {}
    for r in rows:
        seen[r["trade_date"]] = r
    return list(seen.values())


async def fetch_estat_index_series(
    session: httpx.AsyncClient,
    stats_data_id: str,
    cd_cat01: str,
    lag_days: int = 0,
) -> list:
    """e-Stat API から「time 軸が連番コード」形式の指数系列（鉱工業指数等）を取得する。
    CPI 系列（fetch_estat_series）は @time が "YYYY0000MM" の自己記述コードで直接パース
    できるが、鉱工業指数は @time が "0500100" のような連番コードで年月を直接表現しない。
    metaGetFlg="Y" を付けて time 軸のメタ情報（code→"YYYYMM"）を同一レスポンスへ同梱させ、
    そのマッピングで変換する（追加の getMetaInfo 呼び出し不要・1リクエストで完結）。
    ウエイト行等（"付加生産ウエイト" 等・6桁の YYYYMM にならない）はスキップする。"""
    params = {
        "appId":       ESTAT_API_KEY,
        "statsDataId": stats_data_id,
        "cdCat01":     cd_cat01,
        "metaGetFlg":  "Y",
        "lang":        "J",
    }
    try:
        r = await session.get(ESTAT_BASE_URL, params=params, timeout=30)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        log.warning("e-Stat(index) 取得失敗 %s/%s: %s", stats_data_id, cd_cat01, type(e).__name__)
        return []

    try:
        stat       = data["GET_STATS_DATA"]["STATISTICAL_DATA"]
        values     = stat["DATA_INF"]["VALUE"]
        class_objs = stat["CLASS_INF"]["CLASS_OBJ"]
    except (KeyError, TypeError):
        log.warning("e-Stat(index) レスポンス解析失敗 %s/%s", stats_data_id, cd_cat01)
        return []

    if isinstance(values, dict):
        values = [values]
    if isinstance(class_objs, dict):
        class_objs = [class_objs]

    time_map: dict = {}
    for obj in class_objs:
        if obj.get("@id") != "time":
            continue
        classes = obj.get("CLASS", [])
        if isinstance(classes, dict):
            classes = [classes]
        for c in classes:
            time_map[c.get("@code")] = c.get("@name")

    rows = []
    for val in values:
        raw_v  = val.get("$")
        code   = val.get("@time", "")
        yyyymm = time_map.get(code, "")
        if raw_v is None or len(yyyymm) != 6 or not yyyymm.isdigit():
            continue  # ウエイト行等（time_map の名前が YYYYMM でない）はスキップ
        try:
            year, month = int(yyyymm[:4]), int(yyyymm[4:])
            obs_date = date(year, month, 1).isoformat()
            if lag_days:
                obs_date = (date.fromisoformat(obs_date) + timedelta(days=lag_days)).isoformat()
            rows.append({
                "trade_date": obs_date,
                "open": None, "high": None, "low": None,
                "close": float(raw_v), "volume": None,
            })
        except (ValueError, IndexError):
            continue
    return rows


def _parse_imf_weo_sheet(wb, excel_column: str, lag_days: int = 0) -> list[dict]:
    """WEOhistorical.xlsx の1シート（例 "ngdp_rpch"）から日本（JPN）の「翌年予測値」を
    vintage（S{year}=Spring/F{year}=Fall）ごとに抽出する。シートは1行=対象年（`year`列）、
    列は vintage ごとの `S{year}{excel_column}`/`F{year}{excel_column}` ペア。vintage 年 Y の
    予測値は「対象年=Y+1の行」から読み取る（＝当年ではなく翌年見通しを採用し、既に判明
    済みの当年実績と区別する）。欠測は "." 文字列（IMF側の欠測記号）。"""
    ws = wb[excel_column]
    rows_iter = ws.iter_rows(values_only=True)
    header = next(rows_iter)
    col_index = {name: i for i, name in enumerate(header) if name}
    iso_idx  = col_index.get("ISOAlpha_3Code")
    year_idx = col_index.get("year")
    if iso_idx is None or year_idx is None:
        log.warning("IMF WEO historical シート %s: 想定列（ISOAlpha_3Code/year）が見つからない", excel_column)
        return []

    by_year: dict[int, tuple] = {}
    for row in rows_iter:
        if row[iso_idx] != "JPN":
            continue
        try:
            by_year[int(row[year_idx])] = row
        except (TypeError, ValueError):
            continue

    vintage_years = sorted({
        int(name[1:5])
        for name in col_index
        if name[:1] in ("S", "F") and name[1:5].isdigit() and name[5:] == excel_column
    })

    result = []
    for vy in vintage_years:
        target_row = by_year.get(vy + 1)
        if target_row is None:
            continue
        for prefix, month in (("S", 4), ("F", 10)):
            ci = col_index.get(f"{prefix}{vy}{excel_column}")
            if ci is None or ci >= len(target_row):
                continue
            raw = target_row[ci]
            try:
                value = float(raw)  # 欠測は "." 文字列（IMF側の欠測記号）→ ValueError で除外
            except (TypeError, ValueError):
                continue
            base_date = date(vy, month, 1)
            trade_date = (base_date + timedelta(days=lag_days)) if lag_days else base_date
            result.append({
                "trade_date": trade_date.isoformat(),
                "open": None, "high": None, "low": None,
                "close": value, "volume": None,
            })
    return result


async def fetch_imf_weo_historical(session: httpx.AsyncClient) -> dict[str, list[dict]]:
    """IMF公式「Historical WEO Forecasts Database」（WEOhistorical.xlsx）から
    IMF_SERIES 全系列の point-in-time バックフィルデータを1回のfetchで取得する
    （ESRI GDP CSV と同型：1ファイルに全vintage×全年が入っているため1回で足りる）。
    サーバーは User-Agent のみの素の GET を 403 で拒否するが、Range ヘッダーを付けた
    リクエストには 200/206 で応答する（bot対策の実装差・2026-07-11実API検証済み）。
    失敗時は空dictを返し、他系列の収集を止めない（fetch_esri_gdp_csv と同じ方針）。"""
    try:
        r = await session.get(IMF_HIST_URL, headers={"Range": "bytes=0-"}, timeout=120)
        if r.status_code not in (200, 206):
            log.warning("IMF WEO historical 取得失敗: HTTP %s", r.status_code)
            return {}
        wb = openpyxl.load_workbook(io.BytesIO(r.content), read_only=True)
    except Exception as e:
        log.warning("IMF WEO historical 取得/読込失敗: %s", type(e).__name__)
        return {}

    result: dict[str, list[dict]] = {}
    try:
        for series in IMF_SERIES:
            sheet_name = series["excel_column"]
            if sheet_name not in wb.sheetnames:
                log.warning("IMF WEO historical シート不在: %s", sheet_name)
                continue
            result[series["code"]] = _parse_imf_weo_sheet(wb, sheet_name, series.get("lag_days", 0))
    finally:
        wb.close()
    return result


async def fetch_imf_weo_current(session: httpx.AsyncClient, indicator: str) -> list:
    """現行（最新）IMF WEO dataflow（api.imf.org・認証不要）から「収集日時点で分かって
    いる翌年予測値」を1点取得する。trade_date は収集日そのもの（他の市場系列と同じ
    「その日に真に既知だった値」方式＝先読みバイアスなし）。現行dataflowは公式vintage
    境界と無関係に随時改定される（同一 COUNTRY_UPDATE_DATE 属性でも過去版と値が異なる
    ことを実API確認済み）ため、過去日付への割当（バックフィルと同じlag_days方式）はせず
    常に「今日」に紐づける。"""
    today = date.today()
    target_year = str(today.year + 1)
    url = f"{IMF_BASE_URL}/JPN.{indicator}.A"
    try:
        r = await session.get(
            url,
            params={"dimensionAtObservation": "TIME_PERIOD", "attributes": "dsd", "measures": "all"},
            headers={"Accept": "application/vnd.sdmx.data+json; version=2.0.0"},
            timeout=30,
        )
        r.raise_for_status()
        d = r.json()
        struct = d["data"]["structures"][0]
        tp = [v["value"] for dim in struct["dimensions"]["observation"] if dim["id"] == "TIME_PERIOD" for v in dim["values"]]
        series = list(d["data"]["dataSets"][0]["series"].values())[0]
        obs = {tp[int(k)]: v[0] for k, v in series["observations"].items()}
    except Exception as e:
        log.warning("IMF WEO current 取得失敗 %s: %s", indicator, type(e).__name__)
        return []

    raw = obs.get(target_year)
    if raw is None:
        return []
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return []
    return [{
        "trade_date": today.isoformat(),
        "open": None, "high": None, "low": None,
        "close": value, "volume": None,
    }]


async def fetch_gdelt_timeline(
    session: httpx.AsyncClient,
    query: str,
    mode: str,          # "timelinetone" | "timelinevol"
    date_from: str,     # "YYYYMMDDHHMMSS"
    date_to: str,       # "YYYYMMDDHHMMSS"
) -> list:
    """GDELT DOC 2.0 API から日次の集計系列（トーン／報道量）を取得する。認証不要。

    レート超過時は HTTP 200 のままプレーンテキストの警告本文を返すため、**ステータス
    コードではなく本文が JSON かどうか**で判定し、GDELT_RATE_SLEEP × 試行回数（線形
    バックオフ）だけ待って再試行する。取得できなければ空リスト（graceful skip・他コネクタ
    と同型）＝その系列はこの回だけ欠測し、次回収集で埋まる。"""
    params = {"query": query, "mode": mode, "format": "json",
              "startdatetime": date_from, "enddatetime": date_to}
    payload = None
    for attempt in range(GDELT_RETRIES):
        try:
            r = await session.get(GDELT_BASE_URL, params=params, timeout=180)
            r.raise_for_status()
            body = r.text.lstrip()
            if body.startswith("{"):
                payload = r.json()
                break
            log.debug("GDELT レート制限 %s (%d回目): %s", mode, attempt + 1, body[:80])
        except Exception as e:
            log.debug("GDELT 取得失敗 %s (%d回目): %s", mode, attempt + 1, type(e).__name__)
        await asyncio.sleep(GDELT_RATE_SLEEP * (attempt + 1))

    if payload is None:
        log.warning("GDELT 取得失敗 %s %s: リトライ上限", mode, query)
        return []

    timeline = payload.get("timeline") or []
    if not timeline:
        return []

    rows = []
    for point in timeline[0].get("data") or []:
        try:
            stamp = str(point["date"])[:8]          # "20240101T000000Z" → "20240101"
            obs_date = date(int(stamp[:4]), int(stamp[4:6]), int(stamp[6:8])).isoformat()
            rows.append({
                "trade_date": obs_date,
                "open": None, "high": None, "low": None,
                "close": float(point["value"]), "volume": None,
            })
        except (KeyError, TypeError, ValueError):
            continue
    return rows


async def fetch_wikimedia_pageviews(
    session: httpx.AsyncClient,
    articles: list[str],
    date_from: str,   # "YYYYMMDD"
    date_to: str,     # "YYYYMMDD"
) -> list:
    """Wikimedia Pageviews API から記事バスケットの日次閲覧数合計を取得する。認証不要。

    記事ごとに1リクエスト（全期間が1回で返る）し、日付キーで合算する。存在しない記事は
    404 を返すので、その記事だけ落として残りで合算を続ける（graceful skip）。欠測日は
    0 埋めせず合算から除外する（記事の増減で水準に段差を作らないため）。"""
    totals: dict[str, float] = {}
    for i, article in enumerate(articles):
        quoted = urlquote(article, safe="")
        url = (f"{WIKIMEDIA_BASE_URL}/{WIKIMEDIA_PROJECT}/all-access/all-agents/"
               f"{quoted}/daily/{date_from}/{date_to}")
        try:
            r = await session.get(url, headers={"User-Agent": WIKIMEDIA_UA}, timeout=60)
            r.raise_for_status()
            items = r.json().get("items") or []
        except Exception as e:
            log.warning("Wikimedia 取得失敗 %s: %s", article, type(e).__name__)
            items = []
        for item in items:
            try:
                stamp = str(item["timestamp"])[:8]   # "2024010100" → "20240101"
                key = date(int(stamp[:4]), int(stamp[4:6]), int(stamp[6:8])).isoformat()
                totals[key] = totals.get(key, 0.0) + float(item["views"])
            except (KeyError, TypeError, ValueError):
                continue
        if i < len(articles) - 1:
            await asyncio.sleep(WIKIMEDIA_RATE_SLEEP)

    return [{
        "trade_date": d,
        "open": None, "high": None, "low": None,
        "close": v, "volume": None,
    } for d, v in sorted(totals.items())]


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


def drop_isolated_spikes(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """「1〜2 日だけ跳んで戻る」行を分ける（#1283・純関数）→ (残す行, 弾いた行)。

    `MACRO_SPIKE_MAX_RUN` 日以下の連続した行が、直前の行と直後の行の**両方**に対して
    `MACRO_SPIKE_RATIO` 倍以上か 1/倍 以下で、かつ直前と直後が互いに `MACRO_SPIKE_NEIGHBOR_TOL`
    倍以内のときだけ弾く。系列の両端（前後のどちらかが無い）は判定しない＝戻ったかが分からない
    最新日の本物の急変を弾かない。終値が無い・0 以下の行は判定に使わず残す。並びは trade_date 順で返す。
    """
    ordered = sorted(rows, key=lambda r: r["trade_date"])
    closes = [r.get("close") for r in ordered]
    usable = [c is not None and c > 0 for c in closes]

    def far(a: float, b: float) -> bool:
        ratio = a / b
        return ratio >= MACRO_SPIKE_RATIO or ratio <= 1.0 / MACRO_SPIKE_RATIO

    drop: set[int] = set()
    n = len(ordered)
    for i in range(1, n - 1):
        if i in drop or not usable[i] or not usable[i - 1] or i - 1 in drop:
            continue
        for run in range(1, MACRO_SPIKE_MAX_RUN + 1):
            j = i + run          # 直後の行
            if j >= n:
                break
            if not all(usable[k] for k in range(i, j + 1)):
                break
            before, after = closes[i - 1], closes[j]
            if not (1.0 / MACRO_SPIKE_NEIGHBOR_TOL <= before / after <= MACRO_SPIKE_NEIGHBOR_TOL):
                continue
            if all(far(closes[k], before) and far(closes[k], after) for k in range(i, j)):
                drop.update(range(i, j))
                break
    kept = [r for k, r in enumerate(ordered) if k not in drop]
    dropped = [r for k, r in enumerate(ordered) if k in drop]
    return kept, dropped


async def collect_macro_data(
    db,
    years_back: int = 5,
    on_progress: Optional[Callable[[int, int, str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    only: Optional[list[str]] = None,
):
    """MACRO_SERIES（Yahoo）+ FRED_SERIES + BOJ_SERIES + OECD_SERIES + ESRI_SERIES +
    IMF_SERIES + ESTAT_SERIES + GDELT_SERIES + WIKIMEDIA_SERIES + MOF_SERIES を macro_data
    に upsert。
    MACRO_SERIES は Yahoo Finance のみ（stooq フォールバックは #736 で撤去）。FRED:
    FRED_API_KEY 設定時のみ。BOJ・OECD・ESRI・IMF・GDELT・Wikimedia・MOF: 常時収集（認証不要）。
    e-Stat: ESTAT_API_KEY 設定時のみ。既存レコードは close 等を上書き（最新値で更新）。

    only: series_code のリスト。指定時はグループ横断で対象系列だけを収集する（#444）。
    1 系列の定義是正（freq/lag_days の修正など）に伴う再収集で全外部 API を叩き直す
    副作用——特に GDELT の累積クエリ制限の消費——を避けるための絞り込み。"""
    # グループ単位で先に絞る。ESRI/IMF は 1 リクエストで全系列ぶんを取るため、
    # ループ内スキップだけでは重い fetch が残る＝リストを空にして丸ごと回避する。
    only_codes = set(only) if only else None

    def _sel(series_list: list[dict]) -> list[dict]:
        """only 指定時は対象 code だけへ絞る（未指定ならそのまま全件）。"""
        if only_codes is None:
            return series_list
        return [s for s in series_list if s["code"] in only_codes]

    macro_list     = _sel(MACRO_SERIES)
    fred_list      = _sel(FRED_SERIES)
    boj_list       = _sel(BOJ_SERIES)
    oecd_list      = _sel(OECD_SERIES)
    esri_list      = _sel(ESRI_SERIES)
    imf_list       = _sel(IMF_SERIES)
    estat_list     = _sel(ESTAT_SERIES)
    estat_idx_list = _sel(ESTAT_INDEX_SERIES)
    gdelt_list     = _sel(GDELT_SERIES)
    wiki_list      = _sel(WIKIMEDIA_SERIES)
    mof_list       = _sel(MOF_SERIES)
    if only_codes:
        known = {s["code"] for s in (
            MACRO_SERIES + FRED_SERIES + BOJ_SERIES + OECD_SERIES + ESRI_SERIES
            + IMF_SERIES + ESTAT_SERIES + ESTAT_INDEX_SERIES + GDELT_SERIES + WIKIMEDIA_SERIES
            + MOF_SERIES
        )}
        unknown = sorted(only_codes - known)
        if unknown:
            # 打ち間違いを「0 件収集・成功」で黙って返さない（fail fast）。
            raise ValueError(f"未知の series_code: {', '.join(unknown)}")

    today      = date.today()
    start      = today - timedelta(days=int(years_back * 365.25))
    d1         = start.strftime("%Y%m%d")
    d2         = today.strftime("%Y%m%d")
    # FRED は市場系より長く遡る（四半期系列の zscore に ≥20 点を確保）。
    fred_start = today - timedelta(days=int(max(years_back, FRED_MIN_YEARS_BACK) * 365.25))
    d1_iso     = fred_start.strftime("%Y-%m-%d")
    d2_iso     = today.strftime("%Y-%m-%d")
    # BOJ: 短観は四半期なので FRED と同じく長めに遡る（zscore ≥20 点確保）。
    boj_start  = today - timedelta(days=int(max(years_back, FRED_MIN_YEARS_BACK) * 365.25))
    d1_boj     = boj_start.strftime("%Y%m")   # "YYYYMM"
    d2_boj     = today.strftime("%Y%m")
    # e-Stat: @time フォーマット YYYYMM000000。
    d1_estat   = boj_start.strftime("%Y%m") + "000000"
    d2_estat   = today.strftime("%Y%m") + "000000"
    # OECD: startPeriod は "YYYY-MM"。FRED/BOJ 同様に長めに遡る（zscore ≥20 点確保）。
    oecd_start = today - timedelta(days=int(max(years_back, FRED_MIN_YEARS_BACK) * 365.25))
    d1_oecd    = oecd_start.strftime("%Y-%m")
    # GDELT / Wikimedia（#406）: FRED と同じ窓で遡りつつ、各ソースの配信開始日で下限を切る
    # （それ以前を要求すると GDELT は "Invalid query start date" を返す）。
    d1_gdelt   = max(fred_start.strftime("%Y%m%d") + "000000", GDELT_START)
    d2_gdelt   = today.strftime("%Y%m%d") + "000000"
    d1_wiki    = max(fred_start.strftime("%Y%m%d"), WIKIMEDIA_START)
    d2_wiki    = today.strftime("%Y%m%d")
    total      = (
        len(macro_list)
        + (len(fred_list)  if FRED_API_KEY  else 0)
        + len(boj_list)
        + len(oecd_list)
        + len(esri_list)
        + len(imf_list)
        + (len(estat_list) + len(estat_idx_list) if ESTAT_API_KEY else 0)
        + len(gdelt_list)
        + len(wiki_list)
        + len(mof_list)
    )
    saved      = 0

    async with httpx.AsyncClient(timeout=60) as session:
        for i, series in enumerate(macro_list, 1):
            if cancel_check and cancel_check():
                if on_progress:
                    on_progress(i-1, total, "[マクロ収集] ユーザー停止")
                return saved

            # Yahoo Finance のみ。stooq フォールバックは #736 で撤去した（どの実行環境からも
            # 取れず、ボット検証の HTML を 0 行として返して「データ無し」に化けていた）。
            rows = await fetch_yahoo_history(session, series["yf_ticker"], d1, d2)
            if on_progress:
                on_progress(i-1, total, f"[マクロ {i}/{total}] {series['name']} (Yahoo Finance) 取得中")
            if not rows:
                if on_progress:
                    on_progress(i, total, f"[マクロ {i}/{total}] {series['name']} データ無し")
                continue

            # 1〜2 日だけ跳んで戻る行は書かず、既に DB にあるその日の行も消す（#1283）。
            # 弾くだけだと過去の晩に書いた行が残り続ける。消した日はログに出す（黙って消さない）。
            rows, spikes = drop_isolated_spikes(rows)
            if spikes:
                spike_dates = [r["trade_date"] for r in spikes]
                n_del = (db.query(MacroData)
                         .filter(MacroData.series_code == series["code"],
                                 MacroData.trade_date.in_(spike_dates))
                         .delete(synchronize_session=False))
                log.warning(f"[マクロ] {series['code']}（{series['yf_ticker']}）: 前後の日から"
                    f" {MACRO_SPIKE_RATIO:g} 倍以上離れて戻る {len(spikes)} 日を書かない"
                    f"（{', '.join(spike_dates)}・DB から {n_del} 行を消した・#1283）")

            # 系列単位のバルク upsert（(series_code, trade_date) 競合で最新値上書き）。
            # 旧実装は行ごとに INSERT/UPDATE を発行していたが N+1 解消のため 1 文に圧縮。
            vals = [{
                "series_code": series["code"],
                "series_name": series["name"],
                "category":    series["category"],
                "trade_date":  r["trade_date"],
                "open": r["open"], "high": r["high"], "low": r["low"],
                "close": r["close"], "volume": r["volume"],
            } for r in rows]
            n = upsert_macro_batch(db, vals)
            db.commit()
            saved += n
            if on_progress:
                on_progress(i, total, f"[マクロ {i}/{total}] {series['name']}: {n}件処理")

        # ── FRED 収集（FRED_API_KEY が設定されている場合のみ）──────────────────
        if not FRED_API_KEY:
            if on_progress:
                on_progress(len(macro_list), total, "[FRED] FRED_API_KEY 未設定のためスキップ")
        else:
            base_i = len(macro_list)
            for j, series in enumerate(fred_list, 1):
                idx = base_i + j
                if cancel_check and cancel_check():
                    if on_progress:
                        on_progress(idx - 1, total, "[マクロ収集] ユーザー停止")
                    return saved

                if on_progress:
                    on_progress(idx - 1, total, f"[FRED {j}/{len(fred_list)}] {series['name']} 取得中")
                rows = await fetch_fred_series(
                    session, series["fred_id"], d1_iso, d2_iso, series.get("lag_days", 0)
                )
                await asyncio.sleep(FRED_RATE_SLEEP)

                if not rows:
                    if on_progress:
                        on_progress(idx, total, f"[FRED {j}/{len(fred_list)}] {series['name']} データ無し")
                    continue

                vals = [{
                    "series_code": series["code"],
                    "series_name": series["name"],
                    "category":    series["category"],
                    "trade_date":  r["trade_date"],
                    "open": r["open"], "high": r["high"], "low": r["low"],
                    "close": r["close"], "volume": r["volume"],
                } for r in rows]
                n = upsert_macro_batch(db, vals)
                db.commit()
                saved += n
                if on_progress:
                    on_progress(idx, total, f"[FRED {j}/{len(fred_list)}] {series['name']}: {n}件処理")

        # ── 日銀 収集（認証不要・常時）──────────────────────────────────────────
        boj_base_i = len(macro_list) + (len(fred_list) if FRED_API_KEY else 0)
        for k, series in enumerate(boj_list, 1):
            idx = boj_base_i + k
            if cancel_check and cancel_check():
                if on_progress:
                    on_progress(idx - 1, total, "[マクロ収集] ユーザー停止")
                return saved

            if on_progress:
                on_progress(idx - 1, total, f"[BOJ {k}/{len(boj_list)}] {series['name']} 取得中")
            rows = await fetch_boj_series(
                session,
                series["db"],
                series["boj_code"],
                d1_boj,
                d2_boj,
                series.get("lag_days", 0),
                series.get("freq", "monthly"),
            )
            await asyncio.sleep(BOJ_RATE_SLEEP)

            if not rows:
                if on_progress:
                    on_progress(idx, total, f"[BOJ {k}/{len(boj_list)}] {series['name']} データ無し")
                continue

            vals = [{
                "series_code": series["code"],
                "series_name": series["name"],
                "category":    series["category"],
                "trade_date":  r["trade_date"],
                "open": r["open"], "high": r["high"], "low": r["low"],
                "close": r["close"], "volume": r["volume"],
            } for r in rows]
            n = upsert_macro_batch(db, vals)
            db.commit()
            saved += n
            if on_progress:
                on_progress(idx, total, f"[BOJ {k}/{len(boj_list)}] {series['name']}: {n}件処理")

        # ── OECD 収集（認証不要・常時）────────────────────────────────────────
        oecd_base_i = boj_base_i + len(boj_list)
        for q, series in enumerate(oecd_list, 1):
            idx = oecd_base_i + q
            if cancel_check and cancel_check():
                if on_progress:
                    on_progress(idx - 1, total, "[マクロ収集] ユーザー停止")
                return saved

            if on_progress:
                on_progress(idx - 1, total, f"[OECD {q}/{len(oecd_list)}] {series['name']} 取得中")
            rows = await fetch_oecd_series(
                session,
                series["dataflow"],
                series["series_key"],
                d1_oecd,
                series.get("lag_days", 0),
            )
            await asyncio.sleep(OECD_RATE_SLEEP)

            if not rows:
                if on_progress:
                    on_progress(idx, total, f"[OECD {q}/{len(oecd_list)}] {series['name']} データ無し")
                continue

            vals = [{
                "series_code": series["code"],
                "series_name": series["name"],
                "category":    series["category"],
                "trade_date":  r["trade_date"],
                "open": r["open"], "high": r["high"], "low": r["low"],
                "close": r["close"], "volume": r["volume"],
            } for r in rows]
            n = upsert_macro_batch(db, vals)
            db.commit()
            saved += n
            if on_progress:
                on_progress(idx, total, f"[OECD {q}/{len(oecd_list)}] {series['name']}: {n}件処理")

        # ── 内閣府ESRI GDP需要項目 収集（認証不要・常時、1回のfetchで4系列取得）──────
        esri_base_i = oecd_base_i + len(oecd_list)
        if cancel_check and cancel_check():
            if on_progress:
                on_progress(esri_base_i, total, "[マクロ収集] ユーザー停止")
            return saved

        if esri_list and on_progress:
            on_progress(esri_base_i, total, f"[ESRI 1/{len(esri_list)}] GDP需要項目CSV 取得中")
        # 1 リクエストで 4 系列ぶんを取る＝ only で全系列が外れたら fetch ごと省く。
        esri_cache = await fetch_esri_gdp_csv(session) if esri_list else {}
        for r_i, series in enumerate(esri_list, 1):
            idx = esri_base_i + r_i
            if cancel_check and cancel_check():
                if on_progress:
                    on_progress(idx - 1, total, "[マクロ収集] ユーザー停止")
                return saved

            base_rows = esri_cache.get(series["esri_column"], [])
            rows = _esri_apply_lag(base_rows, series.get("lag_days", 0))

            if not rows:
                if on_progress:
                    on_progress(idx, total, f"[ESRI {r_i}/{len(esri_list)}] {series['name']} データ無し")
                continue

            vals = [{
                "series_code": series["code"],
                "series_name": series["name"],
                "category":    series["category"],
                "trade_date":  r["trade_date"],
                "open": r["open"], "high": r["high"], "low": r["low"],
                "close": r["close"], "volume": r["volume"],
            } for r in rows]
            n = upsert_macro_batch(db, vals)
            db.commit()
            saved += n
            if on_progress:
                on_progress(idx, total, f"[ESRI {r_i}/{len(esri_list)}] {series['name']}: {n}件処理")

        # ── IMF WEO 見通し 収集（認証不要・常時、バックフィルは1回のfetchで全系列取得）──
        imf_base_i = esri_base_i + len(esri_list)
        if cancel_check and cancel_check():
            if on_progress:
                on_progress(imf_base_i, total, "[マクロ収集] ユーザー停止")
            return saved

        if imf_list and on_progress:
            on_progress(imf_base_i, total, f"[IMF 1/{len(imf_list)}] WEO historical 取得中")
        # ESRI と同型：バックフィルは 1 回の fetch で全系列ぶん取るので only で空なら省く。
        imf_hist_cache = await fetch_imf_weo_historical(session) if imf_list else {}
        for h_i, series in enumerate(imf_list, 1):
            idx = imf_base_i + h_i
            if cancel_check and cancel_check():
                if on_progress:
                    on_progress(idx - 1, total, "[マクロ収集] ユーザー停止")
                return saved

            hist_rows = imf_hist_cache.get(series["code"], [])
            current_rows = await fetch_imf_weo_current(session, series["indicator"])
            rows = hist_rows + current_rows

            if not rows:
                if on_progress:
                    on_progress(idx, total, f"[IMF {h_i}/{len(imf_list)}] {series['name']} データ無し")
                continue

            vals = [{
                "series_code": series["code"],
                "series_name": series["name"],
                "category":    series["category"],
                "trade_date":  r["trade_date"],
                "open": r["open"], "high": r["high"], "low": r["low"],
                "close": r["close"], "volume": r["volume"],
            } for r in rows]
            n = upsert_macro_batch(db, vals)
            db.commit()
            saved += n
            if on_progress:
                on_progress(idx, total, f"[IMF {h_i}/{len(imf_list)}] {series['name']}: {n}件処理")

        # ── e-Stat 収集（ESTAT_API_KEY が設定されている場合のみ）────────────────
        if not ESTAT_API_KEY:
            if on_progress:
                on_progress(total, total, "[e-Stat] ESTAT_API_KEY 未設定のためスキップ")
        else:
            estat_base_i = imf_base_i + len(imf_list)
            for m, series in enumerate(estat_list, 1):
                idx = estat_base_i + m
                if cancel_check and cancel_check():
                    if on_progress:
                        on_progress(idx - 1, total, "[マクロ収集] ユーザー停止")
                    return saved

                if on_progress:
                    on_progress(idx - 1, total, f"[e-Stat {m}/{len(estat_list)}] {series['name']} 取得中")
                rows = await fetch_estat_series(
                    session,
                    series["stats_data_id"],
                    series["cd_tab"],
                    series["cd_cat01"],
                    series["cd_area"],
                    d1_estat,
                    d2_estat,
                    series.get("lag_days", 0),
                )

                if not rows:
                    if on_progress:
                        on_progress(idx, total, f"[e-Stat {m}/{len(estat_list)}] {series['name']} データ無し")
                    continue

                vals = [{
                    "series_code": series["code"],
                    "series_name": series["name"],
                    "category":    series["category"],
                    "trade_date":  r["trade_date"],
                    "open": r["open"], "high": r["high"], "low": r["low"],
                    "close": r["close"], "volume": r["volume"],
                } for r in rows]
                n = upsert_macro_batch(db, vals)
                db.commit()
                saved += n
                if on_progress:
                    on_progress(idx, total, f"[e-Stat {m}/{len(estat_list)}] {series['name']}: {n}件処理")

            # ── e-Stat 鉱工業指数（time 軸が連番コード・日付範囲パラメータ無し）────
            estat_idx_base_i = estat_base_i + len(estat_list)
            for p, series in enumerate(estat_idx_list, 1):
                idx = estat_idx_base_i + p
                if cancel_check and cancel_check():
                    if on_progress:
                        on_progress(idx - 1, total, "[マクロ収集] ユーザー停止")
                    return saved

                if on_progress:
                    on_progress(idx - 1, total, f"[e-Stat-idx {p}/{len(estat_idx_list)}] {series['name']} 取得中")
                rows = await fetch_estat_index_series(
                    session,
                    series["stats_data_id"],
                    series["cd_cat01"],
                    series.get("lag_days", 0),
                )

                if not rows:
                    if on_progress:
                        on_progress(idx, total, f"[e-Stat-idx {p}/{len(estat_idx_list)}] {series['name']} データ無し")
                    continue

                vals = [{
                    "series_code": series["code"],
                    "series_name": series["name"],
                    "category":    series["category"],
                    "trade_date":  r["trade_date"],
                    "open": r["open"], "high": r["high"], "low": r["low"],
                    "close": r["close"], "volume": r["volume"],
                } for r in rows]
                n = upsert_macro_batch(db, vals)
                db.commit()
                saved += n
                if on_progress:
                    on_progress(idx, total, f"[e-Stat-idx {p}/{len(estat_idx_list)}] {series['name']}: {n}件処理")

        # ── GDELT 収集（認証不要・常時・#406）───────────────────────────────────
        # 1系列＝1リクエストで全履歴が返る。レート制限（1req/5s）は fetch 側でリトライ、
        # 系列間にも GDELT_RATE_SLEEP を挟む。
        gdelt_base_i = (
            imf_base_i + len(imf_list)
            + (len(estat_list) + len(estat_idx_list) if ESTAT_API_KEY else 0)
        )
        for g, series in enumerate(gdelt_list, 1):
            idx = gdelt_base_i + g
            if cancel_check and cancel_check():
                if on_progress:
                    on_progress(idx - 1, total, "[マクロ収集] ユーザー停止")
                return saved

            if on_progress:
                on_progress(idx - 1, total, f"[GDELT {g}/{len(gdelt_list)}] {series['name']} 取得中")
            rows = await fetch_gdelt_timeline(
                session, series["query"], series["mode"], d1_gdelt, d2_gdelt
            )
            await asyncio.sleep(GDELT_RATE_SLEEP)

            if not rows:
                if on_progress:
                    on_progress(idx, total, f"[GDELT {g}/{len(gdelt_list)}] {series['name']} データ無し")
                continue

            vals = [{
                "series_code": series["code"],
                "series_name": series["name"],
                "category":    series["category"],
                "trade_date":  r["trade_date"],
                "open": r["open"], "high": r["high"], "low": r["low"],
                "close": r["close"], "volume": r["volume"],
            } for r in rows]
            n = upsert_macro_batch(db, vals)
            db.commit()
            saved += n
            if on_progress:
                on_progress(idx, total, f"[GDELT {g}/{len(gdelt_list)}] {series['name']}: {n}件処理")

        # ── Wikimedia Pageviews 収集（認証不要・常時・#406）──────────────────────
        wiki_base_i = gdelt_base_i + len(gdelt_list)
        for w, series in enumerate(wiki_list, 1):
            idx = wiki_base_i + w
            if cancel_check and cancel_check():
                if on_progress:
                    on_progress(idx - 1, total, "[マクロ収集] ユーザー停止")
                return saved

            if on_progress:
                on_progress(idx - 1, total,
                            f"[Wikimedia {w}/{len(wiki_list)}] {series['name']} 取得中")
            rows = await fetch_wikimedia_pageviews(
                session, series["articles"], d1_wiki, d2_wiki
            )
            await asyncio.sleep(WIKIMEDIA_RATE_SLEEP)

            if not rows:
                if on_progress:
                    on_progress(idx, total,
                                f"[Wikimedia {w}/{len(wiki_list)}] {series['name']} データ無し")
                continue

            vals = [{
                "series_code": series["code"],
                "series_name": series["name"],
                "category":    series["category"],
                "trade_date":  r["trade_date"],
                "open": r["open"], "high": r["high"], "low": r["low"],
                "close": r["close"], "volume": r["volume"],
            } for r in rows]
            n = upsert_macro_batch(db, vals)
            db.commit()
            saved += n
            if on_progress:
                on_progress(idx, total,
                            f"[Wikimedia {w}/{len(wiki_list)}] {series['name']}: {n}件処理")

        # ── 財務省 国債金利 収集（認証不要・常時・#458）────────────────────────
        # 全期間版は月次更新で当月分を含まないため、**初回だけ全期間版で埋め、以降は
        # 当月版で差分**を取る。判定は「DB の最古 trade_date が要求窓の起点より新しいか」
        # ＝years_back を伸ばしたときも自然に埋め直しが走る（件数0固定の判定にしない）。
        mof_base_i = wiki_base_i + len(wiki_list)
        for f_i, series in enumerate(mof_list, 1):
            idx = mof_base_i + f_i
            if cancel_check and cancel_check():
                if on_progress:
                    on_progress(idx - 1, total, "[マクロ収集] ユーザー停止")
                return saved

            existing_min = (
                db.query(sqla_func.min(MacroData.trade_date))
                .filter(MacroData.series_code == series["code"]).scalar()
            )
            need_full = existing_min is None or existing_min > start.isoformat()
            if on_progress:
                on_progress(idx - 1, total,
                            f"[MOF {f_i}/{len(mof_list)}] {series['name']} "
                            f"{'全期間版' if need_full else '当月版'} 取得中")
            # 全期間版は**月次更新で当月分を含まない**ため、初回は当月版も併せて取る
            # （そうしないと初回収集直後だけ最大1か月ぶん古いまま＝鮮度ゲートが鳴る）。
            rows = await fetch_mof_jgb_csv(session, series["mof_column"], full=need_full)
            if need_full:
                rows = rows + await fetch_mof_jgb_csv(
                    session, series["mof_column"], full=False)
            # 基準日は観測日そのもの。公表は翌営業日なので lag_days 分だけ後ろへ寄せて
            # 「この日には知れた値」へ正規化する（ESRI と同じ扱い・ADR-0028）。
            rows = _esri_apply_lag(rows, series.get("lag_days", 0))

            if not rows:
                if on_progress:
                    on_progress(idx, total,
                                f"[MOF {f_i}/{len(mof_list)}] {series['name']} データ無し")
                continue

            vals = [{
                "series_code": series["code"],
                "series_name": series["name"],
                "category":    series["category"],
                "trade_date":  r["trade_date"],
                "open": r["open"], "high": r["high"], "low": r["low"],
                "close": r["close"], "volume": r["volume"],
            } for r in rows]
            n = upsert_macro_batch(db, vals)
            db.commit()
            saved += n
            if on_progress:
                on_progress(idx, total,
                            f"[MOF {f_i}/{len(mof_list)}] {series['name']}: {n}件処理")

    return saved
