"""朝の「読むだけ」ダッシュボード API ルーター（Issue #423 子3）。

`GET /api/morning` は**一切学習しない**。夜間バッチ（`daily-incremental` →
`nightly-scores`）が永続化した結果（`financial_metrics` VIEW ／ `regression_results`
／ producer の `*_scores`）を読んで買い推奨ランキングへ合成し、**鮮度ブロックを必ず
一緒に返す**。heavy=False の経路だけを使うので Render Free（30秒上限）でも動く。

鮮度を必須にしているのは、夜間バッチは必ずいつか失敗し、そのとき画面には昨日の
スコアが何食わぬ顔で並ぶため（#414 の 19日連続 failure が誰にも気づかれなかった実例）。
`overall_verdict` は「今日の売買候補（M-6・M-2 の上位と、保有の売り判定）の元データが新しいか」の
1 語（ADR-0091）。新しいことは「買ってよい」ではない——実際に売買するのは 3 か月ごとの見直しの時期
だけで、今がそこに入っているかは `review` で返す。**古くても一覧は隠さない**——見えなくすると別の手段で
古い値を見に行くだけなので、出した上で「この候補で発注しない」を明示する。
"""
import logging
from datetime import date, datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

import api
import plugins as plugin_registry
from database import (
    Company, RegressionResult, business_days_between, get_producer_asof, get_sell_quantile_scores,
    get_setting, PRICE_STALE_WARN_BDAYS, REPLICA_SYNCED_AT_KEY,
)
from tuning_cycle import CADENCE_DAYS, GRACE_DAYS
from virtual_portfolio import review_window

router = APIRouter()
log = logging.getLogger(__name__)

# 「赤いのは分かったが次に何を見ればいいのか」で止まらせないための導線（#423 子3）。
#
# **#503 で駆動が GitHub Actions からローカルのタスクスケジューラへ移った。** 以前ここは
# `actions/workflows/<name>.yml` を指していたが、それらの cron は全てコメントアウト済みで
# （`.github/workflows/` で生きている cron は `egress-health.yml` の1本だけ）、
# **押すともう動いていないページに着く**。復旧手順の正本は DEPLOYMENT.md なのでそちらへ送る
# （#561）。アンカーは付けない——見出しを直した瞬間に静かに壊れるため。
# 着いた先の先頭が「バッチが失敗した・止まったとき」の節（#1544・`tests/test_batch_status.py` が縛る）。
# `/api/stats` の `batch`（ホームと収集画面の「自動収集」・#1212）とバッチ画面もここを読む。**書き写さない**。
RUNBOOK_URL = "https://github.com/kome-kome/financial_app/blob/main/docs/DEPLOYMENT.md"

# 閲覧専用の環境（Render＝ローカル正本を毎晩写す Supabase・ADR-0081）で、復旧手順の代わりに出す文。
# そこでは収集も夜間バッチも走らない（#733）——データは毎晩 `scripts/render_sync.py` がローカルから
# 入れ替える。復旧手順と手で回すコマンドを出すと「ここで直せ」と読まれるので、応答から外してこの文を出す。
# **時刻は書き写さない**——最終同期の時刻は写しの側（`app_settings` の `REPLICA_SYNCED_AT_KEY`）から読む。
# 古いと出たら「写しが古い（同期が止まった）」か「ローカルが古い」かを、この時刻で切り分けられる。
READ_ONLY_NOTE = ("この環境は Render 用の写し（Supabase）です。収集と分析はローカル PC（正本）で行い、"
                  "毎晩ここへ写しています（最終同期: {synced}）。")
NO_SYNC_RECORD = "記録なし"

# 復旧の導線（手順書の URL と手で回すコマンド）。閲覧専用の環境では応答から外す。
_RECOVERY_KEYS = ("url", "command")


def replica_synced_at(db) -> Optional[str]:
    """写しを最後に入れ替え終えた時刻（JST の表示用文字列）。記録が無い・読めなければ None。

    書き手は `scripts/render_sync.py` だけで、全表の照合が合ったときにしか書かない。
    `/api/system/info`（接続先バッジ）もこれを使う＝読み方を1つにする。
    """
    raw = get_setting(db, REPLICA_SYNCED_AT_KEY)
    if not raw:
        return None
    try:
        when = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return api._utc_to_jst_str(when)


def read_only_note(db) -> Optional[str]:
    """閲覧専用の環境なら `READ_ONLY_NOTE`（最終同期の時刻入り）、そうでなければ None。

    判定は収集・分析の書き込みガードと同じ `api.writes_blocked()`（#733）。旗を増やすと、
    片方だけ立った環境で「押せないのに直し方を案内する」画面が戻る。
    `/api/stats`（ホーム・収集画面）と `/api/morning` が共有する。
    """
    if not api.writes_blocked():
        return None
    return READ_ONLY_NOTE.format(synced=replica_synced_at(db) or NO_SYNC_RECORD)


def drop_recovery(block: dict) -> dict:
    """ブロックから復旧の導線を外す（キーは残して None にする＝画面の分岐を増やさない）。"""
    return {**block, **{k: None for k in _RECOVERY_KEYS if k in block}}

# 各ブロックを前進させる駆動主体。表記は `nightly_scores.HEAVY_AUTOMATION` の
# `local:<スクリプト>` 語彙と揃える（画面と登録簿で別の名前を使わない）。
# μ̂ だけは producer ごとに主体が違うので、ここに書かず登録簿から引く（`_mu_driver`）。
_DRIVER_NIGHTLY = "local:scripts/run_nightly.py"

# 手で回すときのコマンド。画面から読める場所に置く（DEPLOYMENT.md を開かずとも打てる）。
_CMD_NIGHTLY = "./run_nightly.ps1"
_CMD_MACRO = "python collector.py --macro"

# gap_ratio（sector_ols・nightly-scores が毎晩更新）の許容鮮度。夜間バッチが毎日
# 走る前提なので、丸2日以上動いていなければ何かが壊れている。
GAP_WARN_DAYS  = 2
GAP_ALERT_DAYS = 7

# M-6 の予測の許容鮮度。スナップショットは週次グリッドなので日次より緩い。
MU_WARN_BDAYS  = 7
MU_ALERT_BDAYS = 14

# 買い候補の 2 本（`plugins.sell_ranking.BUY_SOURCES`・ADR-0070）。更新の間隔が違うので、古さの線も分ける。
NIGHTLY_SOURCE = "macro_enet"    # M-6。毎晩
CYCLE_SOURCE = "macro_gbdt"      # M-2。日中枠の周回が約 1 か月ごとに回し切る（`tuning_cycle`）

# 古いと売買候補の全体が使えなくなるもの。総合判定へ赤まで効く（ADR-0091）。
_GATES_RED = ("batch", "price", "mu")

_LEVEL_ORDER = {"fresh": 0, "warn": 1, "alert": 2, "empty": 2, "unknown": 2}


def _worst(*levels: str) -> str:
    """総合判定は fresh / warn / alert の3語へ正規化する。

    データ空（empty）や判定不能（unknown）は、候補を使ってよいと言えない点で赤と同じ
    ＝ alert に寄せる。理由は reasons に個別に出るので情報は失われない。
    """
    worst = max(_LEVEL_ORDER.get(lv, 2) for lv in levels)
    return {0: "fresh", 1: "warn", 2: "alert"}[worst]


def _cap_at_warn(level: str) -> str:
    """売買候補の一部にしか効かない入力の古さを、総合判定では黄（warn）までに抑える。

    M-2 が遅れても M-6 の候補は使え、売り専用の予測が使えない回は M-6 の順で判定でき、乖離率は参考の
    ランキングにしか使わない。赤にすると「発注しないでください」がたびたび出て、**本当に候補の全体が
    使えない朝に効かなくなる**（`morning` 本体の月次バッチを判定へ混ぜない理由と同じ）。
    """
    return "fresh" if level == "fresh" else "warn"


def _overall_verdict(blocks: dict) -> str:
    """総合判定。赤まで効くのは `_GATES_RED` だけで、ほかは黄までに抑える（`_cap_at_warn`）。"""
    levels = {k: b.get("level", "empty") for k, b in blocks.items()}
    return _worst(*(lv if k in _GATES_RED else _cap_at_warn(lv) for k, lv in levels.items()))


def _today() -> date:
    """日本時間の今日。Render の時計は UTC で、`date.today()` は日本の朝 9 時まで前の日を返す。"""
    return datetime.now(api._JST).date()


def _age_bdays(d: Optional[str]) -> Optional[int]:
    if not d:
        return None
    try:
        return business_days_between(date.fromisoformat(str(d)[:10]), _today())
    except ValueError:
        return None


def _gap_ratio_block(db: Session) -> dict:
    """regression_results（sector_ols の gap_ratio）の鮮度。"""
    row = (
        db.query(func.max(RegressionResult.computed_at),
                 func.count(RegressionResult.gap_ratio))
        .filter(RegressionResult.gap_ratio.isnot(None))
        .first()
    )
    computed_at, n_rows = (row or (None, 0))
    if not computed_at:
        return {"computed_at": None, "n_rows": 0, "age_days": None, "level": "empty",
                "driver": _DRIVER_NIGHTLY, "command": _CMD_NIGHTLY, "url": RUNBOOK_URL}
    ref = computed_at if computed_at.tzinfo else computed_at.replace(tzinfo=timezone.utc)
    age_days = (datetime.now(timezone.utc) - ref).days
    level = ("alert" if age_days > GAP_ALERT_DAYS
             else "warn" if age_days > GAP_WARN_DAYS else "fresh")
    return {
        "computed_at": api._utc_to_jst_str(computed_at),
        "n_rows": n_rows or 0,
        "age_days": age_days,
        "level": level,
        "driver": _DRIVER_NIGHTLY,
        "command": _CMD_NIGHTLY,
        "url": RUNBOOK_URL,
    }


def _mu_driver(mu_source: str) -> tuple[Optional[str], Optional[str]]:
    """μ̂ を前進させるバッチと、手で回すコマンドを登録簿から引く（#743）。

    **推測しない。** 以前は「既定の macro_enet なら夜間、それ以外は月次」と決め打ちしていた。
    引くのは `MU_PRODUCER_OVERRIDES`（μ̂ を作るバッチがプラグインを回すバッチと違う源）→
    `HEAVY_AUTOMATION` の順。M-1 の μ̂ は macro_beta 推論バッチ（`run_monthly_beta.py`）が作り、
    月次バッチの M-1 探索は μ̂ を保存しない（#1179。以前はこちらを案内していた）。
    コマンドはスクリプト名から導く（コマンドの対応表を書くと登録簿と二重管理になる）。
    `exempt:` や未登録の producer は自動で前進させる経路が無いので `(None, None)`。
    """
    from nightly_scores import HEAVY_AUTOMATION, LOCAL_PREFIX, MU_PRODUCER_OVERRIDES

    entry = MU_PRODUCER_OVERRIDES.get(mu_source) or HEAVY_AUTOMATION.get(mu_source, "")
    if not entry.startswith(LOCAL_PREFIX):
        return None, None
    stem = entry[len(LOCAL_PREFIX):].rsplit("/", 1)[-1].removesuffix(".py")
    return entry, f"./{stem}.ps1"


def _mu_block(db: Session, mu_source: str) -> dict:
    """producer スコア（μ̂）の as-of。未蓄積なら level=empty で返す（例外にしない）。

    スコアはあるが日付の記録が無い（`get_producer_asof` が日付 None の dict を返す）ときは
    age が取れず level=unknown になる。どちらも候補の根拠にできないが、理由文は分ける（#781）。
    """
    asof = get_producer_asof(db, mu_source)
    driver, command = _mu_driver(mu_source)
    base = {"source": mu_source, "driver": driver, "command": command,
            "url": RUNBOOK_URL}
    if not asof:
        return {**base, "snapshot_date": None, "snapshot_date_min": None,
                "n_stale": 0, "age_bdays": None, "level": "empty"}
    age = _age_bdays(asof["snapshot_date"])
    level = "unknown" if age is None else (
        "alert" if age > MU_ALERT_BDAYS else "warn" if age > MU_WARN_BDAYS else "fresh")
    return {**base, **asof, "age_bdays": age, "level": level}


def _cycle_mu_block(db: Session) -> dict:
    """M-2 の予測の as-of。約 1 か月ごとにしか進まないので、毎晩の線（`MU_*_BDAYS`）では測らない。

    線は周回の約束（間隔＋猶予）から取る（ADR-0042・watchdog の `batch_freshness.PRODUCERS` と同じ定数）。
    数えるのは、画面の表に出している基準日から——見えている日付と判定が食い違わないように。
    """
    b = {**_mu_block(db, CYCLE_SOURCE), "age_days": None, "stale_days": CADENCE_DAYS + GRACE_DAYS}
    if b["age_bdays"] is None:                 # 未蓄積か、日付が分からない（level は _mu_block のまま）
        return b
    age = (_today() - date.fromisoformat(b["snapshot_date"][:10])).days
    return {**b, "age_days": age, "level": "warn" if age > b["stale_days"] else "fresh"}


def _sell_key_block(db: Session, mu_snapshot_date: Optional[str]) -> dict:
    """売り候補の並びに使う予測（売り専用・S2）が使えるか。M-6 の実行が同じ夜に作る。

    条件は書き写さず、売り候補の判定と同じ関数に聞く（`choose_sell_keys`）。使えない回は売り候補が M-6 の
    期待リターンの低い順へ替わるだけなので warn 止まり。`fallback` はその理由（「…ため、」に続く形）。
    """
    from plugins.sell_ranking import SELL_KEY_SOURCE, choose_sell_keys

    s2 = get_sell_quantile_scores(db)
    _keys, _used, why = choose_sell_keys(SELL_KEY_SOURCE, {}, {}, s2, mu_snapshot_date)
    driver, command = _mu_driver(NIGHTLY_SOURCE)
    return {"snapshot_date": s2["snapshot_date"], "fallback": why, "level": "warn" if why else "fresh",
            "driver": driver, "command": command, "url": RUNBOOK_URL}


def _macro_block(db: Session) -> dict:
    """マクロ系列の鮮度（#420 の判定を画面へも出す）。

    macro_health は collector 側の系列定義と plugins の既定特徴量を読むため、
    import は関数内に閉じる（API 起動時のコストを増やさない）。

    **正本（書き込みを止めていない環境）では API キーの抜けも不良に数える**（#1331）。
    キーの無いグループは既定では点検から外れるので、正本でキーが抜けると古い系列ごと消えて
    ここが「正常」と出ていた。閲覧専用の環境（Render）は収集しないので、キーの有無で判定を
    変えない（`api.writes_blocked()` が見分ける）。
    """
    try:
        from macro_health import check_macro_freshness
        r = check_macro_freshness(db, require_keys=not api.writes_blocked())
    except Exception as e:                     # 判定不能でも朝の表示は止めない
        log.info("マクロ鮮度の判定に失敗（表示は継続）: %s", e)
        return {"level": "unknown", "n_critical_bad": None, "worst": [], "excluded_used": [],
                "driver": _DRIVER_NIGHTLY, "command": _CMD_MACRO, "url": RUNBOOK_URL}
    bad = [e for e in r["stale"] + r["missing"] if e["critical"]]
    unkeyed_bad = [e for e in r["unkeyed"] if e["critical"]] if r["require_keys"] else []
    bad += unkeyed_bad
    return {
        "level": "alert" if bad else "fresh",
        "n_critical_bad": len(bad),
        "n_stale_total": len(r["stale"]) + len(r["missing"]),
        "worst": [{"code": e["code"], "last": e["last"], "lag_days": e.get("lag_days")}
                  for e in bad[:5]],
        # 更新が止まっていて判定から除外したが、モデルは最後の値を読んでいる系列（「すべて健全」と書かない）
        "excluded_used": [{"code": e["code"], "last": e["last"]} for e in r["excluded"] if e["critical"]],
        # 収集していない理由がキーの抜けなら、その名前（直し方が「収集を回す」ではなく「キーを足す」）
        "missing_keys": sorted({e["key"] for e in unkeyed_bad}),
        "driver": _DRIVER_NIGHTLY,
        "command": _CMD_MACRO,
        "url": RUNBOOK_URL,
    }


def _batch_block(db: Session, get=None, now: Optional[datetime] = None) -> dict:
    """ローカル駆動バッチの足跡（#561）。「昨夜そもそも走ったのか」を画面へ出す。

    **判定は `batch_freshness.collect()` と共有する**（watchdog と同じ閾値・同じ語彙）。
    自前で経過を測ると、窓を広げたときに片方だけ黙って古くなる。

    ここが無かった間、鮮度ブロックは「スコアが古い」までは言えたが「バッチが走っていない」
    とは言えなかった。両者は原因が違う（前者は producer の失敗、後者は起動の失敗）のに
    画面では同じ顔をする。結果として**健全なのに「止まっているのでは」と疑われ**、
    正本をローカルへ移した後にアプリが使われなくなった（#561 の発端）。
    ADR-0031「登録があること != 動いていること」の裏返しで、ここは
    **動いていること != 動いていると分かること**にあたる。

    `get` は `app_settings` 読み取りの継ぎ目（テストが足跡を注入する）。
    """
    # `batch_freshness` は import 時副作用を持たないが、API 起動時のコストは増やさない
    # （`_macro_block` と同じ作法）。**`scripts/check_batch_freshness.py` の方を import
    # しないこと**——あちらは import 時に FINAPP_DB_TARGET を書き換える。
    from batch_freshness import collect, summarize

    now = now or datetime.now(timezone.utc)
    try:
        snap = collect(db, now, get=get)
    except Exception as e:                     # 判定不能でも朝の表示は止めない
        log.info("バッチ鮮度の判定に失敗（表示は継続）: %s", e)
        return {"level": "unknown", "rows": [], "driver": _DRIVER_NIGHTLY,
                "command": _CMD_NIGHTLY, "url": RUNBOOK_URL}

    # 整形は `/api/stats`（ダッシュボードの「自動収集」・#563）と共有する。
    # 表示の語彙をルータごとに書くと、片方だけ黙って古くなる。
    return {**summarize(snap, fmt_time=api._utc_to_jst_str),
            "driver": _DRIVER_NIGHTLY, "command": _CMD_NIGHTLY, "url": RUNBOOK_URL}


def _prediction_reason(label: str, b: dict, age: str, use: str) -> list[str]:
    """M-6・M-2 の予測が新しくないときの理由（新しければ空）。`use` は、どの一覧に使う予測か。"""
    if b["level"] == "fresh":
        return []
    if b["level"] == "empty":
        what = "がまだありません"
    elif b["level"] == "unknown":
        # 「まだ無い」と同じ文にしない（#781）。直す場所が違う——こちらは、作った側が日付を記録していない。
        what = "の日付が分かりません（予測はあるが、日付の記録が無いか読めない）"
    else:
        what = f"が {b.get('snapshot_date')} のままです（{age}）"
    return [f"{label} の予測{what}。{use}"]


def _reasons(blocks: dict) -> list[str]:
    """赤・黄の理由を人が読める順で並べる（画面はこれをそのまま出す）。

    **何が古いかと、どの一覧に効くかを必ず書く**——書かないと、黄の朝に候補を見てよいか決められない。
    """
    price, mu, m2, sell, macro, gap = (
        blocks[k] for k in ("price", "mu", "mu_gbdt", "sell_key", "macro", "gap_ratio"))
    batch = blocks["batch"]
    out = []
    # **バッチの停止は先頭に置く。** 予測や乖離率の古さはその結果でしかないので、
    # 原因を先に読ませないと下流の症状から順に辿ることになる（#561）。
    night = next((r for r in batch.get("rows", []) if r.get("gates_verdict")), None)
    if night and night["level"] != "fresh":
        if night["status"] == "stale":
            out.append(f"夜間バッチが {night['age_h']:.0f}時間 走っていない"
                       f"（閾値 {night['stale_h']:.0f}時間・最終実行 {night['last_run']}）")
        elif night["status"] == "missing":
            out.append("夜間バッチの足跡が app_settings に無い"
                       "（一度も走っていないか、行が消えた）")
        else:
            out.append("夜間バッチの足跡を日時として読めない")
    elif batch.get("level") == "unknown":
        out.append("バッチの足跡を判定できなかった（DB かモジュールの読み取りに失敗）")
    if price.get("level") in ("warn", "alert"):
        out.append(f"株価の中央値が {price.get('price_asof_p50')}"
                   f"（{price.get('stale_bdays')}営業日前・{price.get('n_stale_over_5d')}銘柄が"
                   f"{PRICE_STALE_WARN_BDAYS}営業日超の遅れ）")
    elif price.get("level") == "empty":
        out.append("株価データが空")
    out += _prediction_reason("M-6", mu, f"{mu.get('age_bdays')}営業日前",
                              "買い候補の M-6 の欄と、売り候補に使う予測です")
    out += _prediction_reason("M-2", m2, f"{m2.get('age_days')}日前。約 1 か月ごとの更新で、"
                                         f"{m2.get('stale_days')}日を過ぎると遅れ",
                              "買い候補の M-2 の欄に使う予測で、M-6 の欄には影響しません")
    if sell["level"] != "fresh":
        out.append(f"{sell.get('fallback')}ため、売り候補は M-6 の期待リターンの低い順で判定します")
    if macro["level"] == "alert":
        codes = "・".join(e["code"] for e in macro.get("worst") or []) or "不明"
        keys = macro.get("missing_keys") or []
        why = f"（{'・'.join(keys)} が未設定で収集していない）" if keys else ""
        out.append(f"M-6 と M-2 の予測の材料にするマクロ系列が、古いか欠けています: {codes}{why}")
    elif macro["level"] != "fresh":
        out.append("M-6 と M-2 の予測の材料にするマクロ系列の新しさを、判定できませんでした")
    if gap["level"] != "fresh":
        what = ("がまだありません（業種別の回帰が一度も走っていない）" if gap["level"] == "empty"
                else f"の更新が {gap.get('age_days')}日前です（夜間バッチの計算が止まっている可能性）")
        out.append(f"乖離率{what}。この画面ではおすすめ銘柄ランキングだけに使う値で、売買候補は変わりません")
    return out


@router.get("/api/batch/overview")
def batch_overview(db: Session = Depends(api.get_db)):
    """全ローカルバッチの「いま・これまで・この先」（画面 `/batches`）。読むだけ。

    組み立ては `batch_status.build_overview` に一本化する（状態 md と同じ関数＝語彙と判定が分かれない）。
    ログやマーカーが無い環境（Render）では `local: false` と足跡だけを返す。ファイルを読むので
    同期関数にしてスレッドへ逃がす（イベントループを塞がない）。
    """
    import batch_status
    ov = batch_status.build_overview(db=db)
    ov["writes_blocked"] = api.writes_blocked()
    # 止まったバッチの直し方への入口（#1544）。閲覧専用の環境から直せるものは無いので返さない
    ov["runbook_url"] = None if ov["writes_blocked"] else RUNBOOK_URL
    return ov


@router.get("/api/morning")
async def morning(
    preset: str = "バランス型",
    top_n: int = 20,
    db: Session = Depends(api.get_db),
):
    """見直しの時期か・鮮度ブロック・おすすめ銘柄ランキングを 1 回で返す（学習・再計算なし）。"""
    if not (5 <= top_n <= 100):
        raise HTTPException(400, "top_n は 5〜100 の範囲で指定してください")

    p = plugin_registry.get_plugin("recommend")
    try:
        rec = await plugin_registry.execute_plugin(
            p, {"preset": preset, "top_n": top_n}, db)
    except (plugin_registry.DependencyError, ValueError) as e:
        log.info("morning: recommend を依存/検証で拒否: %s", e)
        raise HTTPException(400, str(e))
    except Exception as e:
        log.error("Morning error: %s", e, exc_info=True)
        raise HTTPException(500, "朝の集計に失敗しました。")

    mu = _mu_block(db, NIGHTLY_SOURCE)
    blocks = {
        # **判定へ混ぜるバッチは夜間だけ**（`batch["level"]` がそれ）。月次と watchdog は表示に留める——
        # 売買候補（M-6・M-2・売り専用の予測）は月次の成果物に依存しない。ここで月次を混ぜると、次の月次まで
        # 毎日黄が出続けて狼少年になり、**本当に止まった回に効かなくなる**
        # （`common.js` が接続先バッジの向きで避けたのと同じ失敗）。
        "batch": _batch_block(db),
        "price": rec.get("price_freshness") or {"level": "empty"},
        "mu": mu,
        "mu_gbdt": _cycle_mu_block(db),
        "sell_key": _sell_key_block(db, mu["snapshot_date"]),
        "macro": _macro_block(db),
        "gap_ratio": _gap_ratio_block(db),
    }
    verdict = _overall_verdict(blocks)
    reasons = _reasons(blocks)
    runbook_url: Optional[str] = RUNBOOK_URL
    note = read_only_note(db)
    if note:
        # 閲覧専用の環境では直しようがない。判定は変えずに、復旧の導線だけを外して、
        # 理由の先頭で「写しであること」と最終同期の時刻を言う。
        blocks = {k: drop_recovery(b) for k, b in blocks.items()}
        reasons = [note, *reasons]
        runbook_url = None
    return {
        "generated_at": api._utc_to_jst_str(datetime.now(timezone.utc)),
        "preset": preset,
        # 実際の売買を見直す時期か（3 か月ごと・docs/VISION.md）。時期の外では、候補は参考として見る。
        "review": review_window(_today()),
        "freshness": {
            **blocks,
            # 赤でも一覧は返す（隠すと別経路で古い値を見に行くだけ）。
            "overall_verdict": verdict,
            "reasons": reasons,
            # #503 以降、次に見るべきはワークフローの実行履歴ではなくローカル運用の手順書。
            # 閲覧専用の環境では None（そこから直せるものは無い）。
            "runbook_url": runbook_url,
            "read_only_note": note,
        },
        "recommend": rec,
    }


@router.get("/api/morning/baseline")
async def morning_baseline(db: Session = Depends(api.get_db)):
    """単純な基準線（割安の 3 指標の順位の平均）の上位を、**参考**として返す（#1436・ADR-0087）。

    最後に写した月の点を読むだけで、学習も計算もしない（毎晩は変わらないので `snapshot_date` を必ず添える）。
    買い候補の 2 枚（`/api/plugins/{name}/saved`）と見比べるものなので、同じ「今買える社」に絞り、社数も同じにする。
    点は順位の平均（0〜1）で期待リターンではない。`mu` と呼ばず `score` で返す（画面が % で出さないように）。
    """
    from plugins.macro_snapshots import tradable_results
    from plugins.sell_ranking import KEEP_TOP
    from prediction_snapshots import latest_baseline

    got = latest_baseline(db)
    if got is None:
        return {"saved": False, "snapshot_date": None, "n_total": 0, "rows": []}
    snapshot_date, scores = got
    kept, _excluded = tradable_results(db, [{"edinet_code": ec, "score": v} for ec, v in scores.items()])
    top = sorted(kept, key=lambda r: (-r["score"], r["edinet_code"]))[:KEEP_TOP]
    names = {ec: (sec, name) for ec, sec, name in
             db.query(Company.edinet_code, Company.sec_code, Company.name)
               .filter(Company.edinet_code.in_([r["edinet_code"] for r in top]))}
    rows = []
    for i, r in enumerate(top, 1):
        sec, name = names.get(r["edinet_code"], (None, None))
        rows.append({"rank": i, "edinet_code": r["edinet_code"], "sec_code": sec, "company_name": name,
                     "score": round(float(r["score"]), 4)})
    return {"saved": True, "snapshot_date": snapshot_date, "n_total": len(kept), "rows": rows}
