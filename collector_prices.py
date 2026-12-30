"""株価収集（J-Quants / Yahoo Finance）と、市場データの反映・段差の検出と修復。"""
import bisect
import asyncio
import json
import math
import os
from collections import defaultdict, deque
from datetime import date, datetime, timedelta, timezone
from typing import Optional, Callable, Sequence

import httpx
from sqlalchemy import func as sqla_func, text as sqla_text
from sqlalchemy.exc import SQLAlchemyError

from database import (
    Company, FinancialRecord,
    StockPriceDaily, StockPriceWeekly, DAILY_WINDOW_DAYS,
    iso_week_start, record_prices_batch, trim_daily, latest_prices, prices_on_or_after,
    sync_active_status, db_timeouts,
    get_setting, upsert_setting, KEY_JQUANTS_PENDING_ADJ, KEY_UNADJUSTED_SPLITS, KEY_YAHOO_SCALE_REJECTIONS,
    upsert_jquants_adj_factor_events,
)

# 設定定数・log。スター import だと ruff が未定義名（F821）を検出できないので名前を明示する（#824）。
from collector_utils import (
    BULK_UPDATE_CHUNK, DELISTED_RETRY_INTERVAL_DAYS, DELISTED_STALE_DAYS,
    HEAVY_STATEMENT_TIMEOUT, JQUANTS_BACKFILL_DAYS, JQUANTS_ENDPOINT,
    JQUANTS_MASTER_ENDPOINT, JQUANTS_MAX_CONSECUTIVE_FORBIDDEN, JQUANTS_RATE_SLEEP,
    JQuantsAccessError, JQuantsOutOfCoverage, JQuantsRateLimited, JST, LOCAL_STEP_ACCEPTED, LOCAL_STEP_RATIO,
    LOCAL_STEP_RETURN_BARS, MARKET_CLOSE_JST, MAX_GAP_DAYS,
    NIGHTLY_PRICE_BREAK_PROBE_MONTHS, PRICE_BATCH_MAX_ATTEMPTS,
    PRE_LISTING_CHECK_FROM, PRICE_BATCH_RETRY_SLEEP, PRICE_BREAK_ACCEPTED,
    PRICE_BREAK_MAX_REPAIR, PRICE_BREAK_PROBE_MONTHS, PRICE_BREAK_THRESHOLD,
    PRICE_COMMIT_BATCH, PRICE_REFRESH_TAIL_DAYS, PROGRESS_REPORT_BATCH,
    SCALE_BREAK_RATIO, SESSION_SANITY_DAYS, YAHOO_BACKFILL_PROGRESS_BATCH,
    YAHOO_STOCK_CONCURRENCY, YAHOO_STOCK_RATE_SLEEP, classify_jquants_forbidden,
    fetch_jquants_pages, first_scale_break, is_common_stock_code, is_scale_break, log, merge_with_anchor,
    same_price_scale, scale_keep_mask, yahoo_guard_kwargs,
    yahoo_ticker,
)
from collector_yahoo import fetch_yahoo_history, format_yahoo_http_stats, yahoo_http_stats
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
    """date_str (YYYY-MM-DD) の全銘柄 OHLCV を返す。フィールドは O/H/L/C/Vo と調整後の Adj*。

    空リストは非営業日。取れなかったときの例外は `collector_utils.fetch_jquants_pages` の約束に従う。
    """
    return await fetch_jquants_pages(session, api_key, JQUANTS_ENDPOINT, {"date": date_str},
                                     label=date_str)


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

    空リストは該当なし（上場前・廃止後・J-Quants が扱わない市場）。取れなかったときの例外は
    `collector_utils.fetch_jquants_pages` の約束に従う（日付単位の経路と同じ1本を通る）。
    """
    return await fetch_jquants_pages(session, api_key, JQUANTS_ENDPOINT,
                                     {"code": code, "from": date_from, "to": date_to}, label=code)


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
    days_back: int = 90,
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
    # rate_limited: 90秒待った再試行でも 429 で**取れなかった**日数。夜間の catchup は同じ窓を毎晩
    #   取り直すので翌晩に埋まるが、「非営業日」とは分けて数える。
    # scale_mismatch: AdjC が未調整 C と食い違うため**書かずに捨てた**行数（#620）。
    #   0 以外は異常ではなく「Yahoo と JPX で調整の中身が違う社が居る」という平常の観測。
    # scale_unknown: `C` が無く突き合わせられなかった行数。実 API は必ず返すので、
    #   ここが伸びるのは API 仕様の変化＝**別の打ち手が要る**ため mismatch と分けて数える。
    # spinoff_unadjusted: 登録済みスピンオフの権利落ち日より前の日付として**書かずに捨てた**
    #   行数（#651）。`AdjC == C` のまま scale_mismatch を素通りする行なので、別に数える。
    fetch_stats = {"forbidden": 0, "no_subscription": 0, "aborted_days": 0,
                   "out_of_coverage": 0, "rate_limited": 0, "scale_mismatch": 0, "scale_unknown": 0,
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
            except JQuantsRateLimited:
                # 取れなかった日。空の日（非営業日）と同じ記録にしない。403 の連続ではないので数え直す。
                fetch_stats["rate_limited"] += 1
                consecutive_forbidden = 0
                completed += 1
                if on_progress:
                    on_progress(completed, total,
                                f"[{completed}/{total}] {date_str} 取得できず（429 レート制限）")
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
    if fetch_stats["rate_limited"]:
        log.warning(
            f"J-Quants 429: {fetch_stats['rate_limited']}/{total}日を取得できなかった"
            "（90秒待った再試行も 429）。その日の株価は公式値で上書きされていない"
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
    # 残るだけで（採らない側）、夜間ログへ出す `scale_mismatch_companies` まで道連れに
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
                "rate_limited": fetch_stats["rate_limited"],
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
            "rate_limited": fetch_stats["rate_limited"],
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
    既存 weekly 行のうち触るのは、つなぎ目の週（その社の最古の週）だけ。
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
            # 最古の日（＝その週の最終営業日）まで取る。前日で切ると、つなぎ目の週を月〜木だけで
            # 作り直し、金曜の終値を持つ行を木曜の値で上書きする（#1624）
            d_to = date.fromisoformat(oldest)
        else:
            continue  # 既に years_back 以上カバー済み
        to_fetch.append((sec_code, edinet_code, d_to.strftime("%Y%m%d"), yahoo_suffix))

    total = len(to_fetch)
    if total == 0:
        log.info(f"backfill_weekly_history_yahoo: 全社 {years_back}年以上カバー済み（対象なし）")
        return {"skipped": True, "reason": "already_covered", "companies": 0}

    # 取ってくる範囲の最後の日の、DB の週次終値（#765）。Yahoo が株式併合を split と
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
            # Yahoo が最古の日を返さなければ、つなぎ目の週は DB の行を残す（上と同じ理由）
            seam = min_week.get(edinet_code)
            if seam and all(r["trade_date"] != seam for r in records):
                records = [r for r in records if iso_week_start(r["trade_date"]) != iso_week_start(seam)]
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
    文言が得られなければ (None, None)。契約失効等の 403 と、取れなかった 429 はそのまま送出する
    （打ち切り判断は上位）。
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
        except JQuantsRateLimited:
            # 0銘柄の日として残すと「突合したが段差なし」に見える。日付ごと外す。
            log.warning(f"突合日 {d} は 429 で取れなかった → この日を突合から外す")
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

    **1 社も突合できなければ失敗にする**（#1623）。突合日が全部 429 で取れないと段差は 0 件になり、そのまま返すと
    「0 社」が一覧（`record_unadjusted_splits`）を空にして、直っていない社が候補へ戻る。
    """
    api_key = api_key or os.environ.get("JQUANTS_API_KEY", "")
    if not api_key:
        raise RuntimeError("環境変数 JQUANTS_API_KEY が未設定です")
    if JQUANTS_RATE_SLEEP > 0:
        await asyncio.sleep(JQUANTS_RATE_SLEEP)
    found = await detect_price_scale_breaks(db, api_key, months=months)
    if not found["compared"]:
        raise RuntimeError(f"公式の株価と 1 社も突合できなかった（突合日 {len(found['probe_dates'])}日）")
    return classify_unadjusted_breaks(found)


def record_unadjusted_splits(db, res: dict) -> None:
    """検知した社の一覧を丸ごと置き換えて残す（#1623・読み手は `database.unadjusted_splits`）。

    呼ぶのは検知に成功した晩だけ。失敗した晩は前の晩の一覧が残り、直っていない社は外れたままになる。
    """
    upsert_setting(db, KEY_UNADJUSTED_SPLITS,
                   json.dumps({c["edinet_code"]: c["canonical"] for c in res["companies"]}))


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
