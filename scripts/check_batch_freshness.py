"""ローカル駆動バッチの足跡が止まっていないかを判定し、止まっていれば Issue を起票する（#515 手順3）。

    python -m scripts.check_batch_freshness                # 判定（停止していれば起票 + exit 2）
    python -m scripts.check_batch_freshness --warn-only    # 常に exit 0（調査・閾値調整用）
    python -m scripts.check_batch_freshness --dry-run      # 起票せず本文を表示（判定は変えない）
    python -m scripts.check_batch_freshness --now <ISO>    # 判定時刻を差し替える（欠落の再現）

## なぜ要るのか

2026-08-21、タスクスケジューラ起動の夜間バッチが `0xC000013A`（STATUS_CONTROL_C_EXIT）で
即死し、**ログも足跡も1バイトも残らなかった**。足跡（`app_settings`）は「走っていない」ことを
正しく示していたが、**読む側が存在しなかった**ので、別件の調査でたまたま気づくまで丸1日
誰も知らなかった。**バッチが起動前に死ぬと failure が出ない**＝`batch_common.notify` の
起票経路は発火しない。ADR-0031「登録があること != 動いていること」がそのまま出た形で、
ここがその「見る側」。1日飛ぶと翌日の Yahoo gap-fill が 4,000社超へ膨らむ（#475）＝
損害は当日の鮮度で終わらない。

ADR-0040 が「窓の終わりの打ち切りは failure として現れない」と書き残した穴もここで塞がる。
打ち切られると `record_footprint` に到達しない＝足跡が**まったく進まない**ので、鮮度として現れる。

## 閾値は約束から導出する（実測から逆算しない）

各バッチは「cadence ごとに1回、窓の中のどこかで足跡を書く」と約束している。健全な世界で
経過が取りうる上限はそのまま **`cadence + 窓`**。両項ともリポジトリに定数として在るので、
**窓を広げれば閾値も自動で広がる**（ADR-0040 の「窓と予算はセット」を1段外へ延ばした形）。
門（`scripts/batch_gate.py`・ADR-0090）を通るバッチは、窓の前に「待ってよい長さ」（`WAIT_MAX_MIN`）が
加わるので **`cadence + 窓 + 待ち`**。これも定数からの導出で、待ちを足さないと門で正常に待った回で鳴る。

副産物として「実行中に警告を出さない」が構造的に成立する——閾値に含まれる窓の項が、
そのまま「まだ走っていてよい時間」の許容だからで、プロセスの生存を覗く必要がない。
2026-08 の実測もこれと整合する: 名目 17:20 に対し実起動は 17:51（+31分）〜19:01（+1h41m）で
（`WakeToRun` 未設定 + `StartWhenAvailable` で PC がスリープなら復帰後に走る）、
**名目時刻を基準にすると誤検知する**が、経過ベースなら遅延は窓の項が吸収する。

## 2つの事実を見る: 「走ったか」と「値が前進したか」

足跡（`*_last_run`）が答えるのは前者だけ。2026-09-01 の月次は `tune:macro_dlm` が予算切れ
（exit=124）・`tune:macro_gbdt` が品質ゲートで persist スキップ（exit=1）となり、失敗自体は
#587 として起票・クローズされた。**だが穴はその後も埋まらず**、`plugin_tuned_params` は
macro_gbdt が 50日・macro_dlm が 59日 古いまま誰にも気づかれなかった（2026-09-07 実測・#504）。
バッチ側の起票は「その回が失敗した」ことしか言わないので、**閉じた後に残る固着**は
成果物そのものを見ないと現れない。判定は `batch_freshness.PRODUCERS` が持つ。

`macro_beta` は `status=quarantined` で保全されると run は残るが producer は読まない（#609）
ので、**live の行だけ**を数える＝隔離が続けば固着として鳴る。

## 見るのは `*_last_run` であって `*_last_success` ではない

`monthly_last_success` は**設計上ずっと古い**。`run_monthly.py:111` のとおり #512 が解けるまで
`macro_beta` は毎月 `exit=124` で落ちる想定で、成功で鳴らすと**恒久的に open な Issue**が
できる＝「初日から常時 failure」で通知そのものが信用されなくなる。加えて「走ったが失敗した」は
バッチ自身の起票が既にカバーしており、それが破れる唯一の経路（gh の不調）では**この watchdog も
起票できない**。だから成功側は報告と Issue 本文に必ず載せる（読む人が「走っていない」と
「走ったが通っていない」を1秒で切り分けられる）が、判定には使わない。

## なぜ GitHub Actions ではないのか

正本はローカル PostgreSQL（#503・ADR-0038）で、**GHA からこの DB は見えない**。
`check_egress_health.py` は GHA で走り `notify-failure.yml` が起票を担うが、その経路は使えない。

## watchdog 自身が走らなかったら

**自分も監視対象に含める。** 読んでから書くので、次に走ったとき自分の沈黙期間を検出できる
——リアルタイムには自分の死を検知できないが、事後に隠しはしない。PC が数日止まって復帰すると
`StartWhenAvailable` で夜間バッチと watchdog の両方が追いつくが**順序は保証されない**。
夜間バッチが先だと `nightly_last_run` が更新され、飛んだ日は足跡から永久に消える
（足跡は最後の1回しか持たない）。自己足跡だけがその期間を証言できる。
残余（PC の恒久停止・タスク削除・venv 消滅）は検知できない。最後の環は人で、それは既に
`/api/morning` の as-of ブロック（#416/#417）が担っている。

## 復旧したら閉じる（#635）

起票だけして閉じるのを人に任せると、**修正の直前に立った起票が修正済みのまま残る**（#634 は
起票の16分後に解消したが翌日まで open だった）。open のまま放置された Issue へ次の欠落が
コメント追記されると、「過去に直った話」と「今起きている話」が同じスレッドに混ざって埋もれる。

対象が `ok` の回に、同じタイトルの open な起票を**復旧の根拠（読んだ場所・値・判定時刻）を
コメントしたうえで閉じる**。**1回の ok で閉じる**——ok は約束（`cadence + 窓`）からの導出で、
stale の後に ok へ戻るのは「検出後にバッチが実際に走って足跡を書いた」ときだけ。連続回数の
カウンタは持たない（状態を持つとその状態が壊れたときに嘘をつく・ADR-0042 §3）。

**人の手が入った Issue は閉じない。** 起票も人（Claude 経由を含む）のコメントも同じ gh
アカウントから投稿されるので、投稿者では見分けられない。watchdog が書く本文すべてに
`WATCHDOG_MARKER` を埋め込み、**目印の無い本文＝人の手**とみなす。その場合は閉じずに
復旧コメントを1回だけ残す（最新コメントが既に復旧コメントなら何もしない＝毎日積み上がらない）。

**`--now` の回は閉じない。** 過去の時刻を渡すと、いま stale の対象が ok に見えて本物の
open Issue を閉じてしまう。起票は安全側の方向なので従来どおり `--now` でも行う。
閉じ損ねは起票の失敗と同じ扱い（exit 3）＝沈黙させない。

## 3つ目の事実: 「走ったが中身がおかしい」（#767）

夜間の pipeline は #765 のスケール段差などをログへ書いても **exit 0** で終わる＝
`batch_common.notify` にも足跡にも現れない。#765 の比率倍の株価は4か月、毎晩ログに出ながら
誰にも届かなかった。そこで**最新の夜間ログ1本**を `check_nightly_collect` の判定（唯一の源・
書き写さない）で読み、警告の**種類ごと**に起票する（新しい種類は新規起票として届き、種類ごとに
閉じる）。

- **終了行の無いログは判定しない**（起票も閉じもしない）。20:00 に夜間がまだ走っていると
  「収集が終わっていない」という偽の警告になる。途中で死んだ回は失敗の起票と足跡が拾う。
- **閉じるのは ok を言えた種類だけ**。行が無い＝不明を ok と読むと、ログ書式が変わった日に
  本物の Issue まで閉じる（`recoveries()` を補集合にしないのと同じ理由）。
- **警告文が前回と同じ晩は追記しない**。長く続く警告（実測: 「解決済みなのに空」は15晩連続）で
  コメント欄が埋まり、変化が読めなくなる。比べる相手は Issue 上で watchdog が最後に書いた署名
  （`NIGHTLY_SIGNATURE`）で、ローカルに状態は持たない。

## Windows に部品を止められた晩（#1605・ADR-0080）

Smart App Control が `psycopg2` を止めた晩は、**DB の読み書きだけ**を WSL2 に頼む（自分を `--read-db` で
1 回呼ぶ）。受け取るのは生の値だけで、判定・起票・ログは Windows の側が普段どおり行う。以前は
「DB を読めない」としか言えず、足跡も書けないので、翌晩「watchdog 自身が走っていない」まで誤って
起票した（2026-12-27 → #1617）。**遮断以外の失敗（DB の停止など）では WSL2 を起こさない**——
同じ DB を読みに行くので結果は変わらず、起票が遅れるだけになる。

読取のみ（自分の足跡の upsert を除く）。出力は ASCII 記号のみ（Windows cp932 対策）。

実行: `python -m scripts.check_batch_freshness`（`-m` 必須）
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Sequence

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

# **パスを明示する。** 裸の load_dotenv() は cwd から上へ探すが、S4U（セッション0）では
# cwd の保証が弱い。`.env` を取り落とすと DATABASE_URL_LOCAL が既定へ落ちて**別の DB を読む**
# ——別 DB の足跡は当然古いので、毎日確実に誤警報が出る。
load_dotenv(ROOT / ".env")

# `database` は **import 時**に resolve_database_url(os.environ) を評価する（database.py:132）。
# 後から立てても遅いので、import より前にここで固定する。
os.environ["FINAPP_DB_TARGET"] = "local"
os.environ.setdefault("FINAPP_EGRESS_LEDGER", "0")
os.environ.setdefault("FINAPP_JOB", "watchdog")

from scripts import batch_common as bc                       # noqa: E402
from scripts._textwidth import pad                           # noqa: E402
# 判定ロジック（`Watched` / `WATCHED` / `collect`）は `batch_freshness.py`（ルート）へ
# 切り出し、`/api/morning` と共有する（#561）。**このモジュールは import 時に
# `FINAPP_DB_TARGET` を書き換える**ので、API プロセスからは import させない——接続先の
# 食い違いは #508 と同型で静かに壊れる。ここは起票・CLI・ログだけを担う。
from batch_freshness import (                                # noqa: E402,F401
    INDEX_REVIEW_GRACE_DAYS, KEY_LAST_RUN, KEY_LAST_SUCCESS, PRODUCERS, SELF_WINDOW_MIN, WATCHED,
    Produced, Watched,
    _parse, collect, collect_index_reviews, collect_producers, db_label, producer_status_of, status_of,
)
# 夜間ログの判定（#767）。ファイルを読むだけで DB にもネットワークにも触らない。
from scripts.check_nightly_collect import (                   # noqa: E402
    LOG_DIR as NIGHTLY_LOG_DIR, WARNING_KINDS, latest_night, warning_items,
)

EXIT_UNHEALTHY = 2
# 「問題を見つけているのに誰にも伝えられていない」は最も静かな故障で、他のどこにも現れない。
# タスクスケジューラの LastTaskResult が唯一の常時観測点なので、そこで見分けられるようにする。
# 復旧の通知（自動クローズ・#635）が届かなかった回も同じ扱い——閉じ損ねた Issue は
# 次の欠落を埋もれさせる。
EXIT_NOTIFY_FAILED = 3


# `gh auth status` の待ち時間。ネットワークが詰まっても watchdog の窓（15分）を食わない値。
GH_TIMEOUT_SEC = 20.0
# 打ち切りに当たったときだけ、この間を置いて1回だけ打ち直す（#1136）。打ち切った3晩は
# いずれも python の起動自体が 29秒〜5分遅れていた＝PC 全体が一時的に重かった。
# 固まった1回目に付き合って打ち切りを延ばすより、新しい gh を起動し直す方が詰まりに強い。
# 間は 120秒（#1376・ユーザー判断 2026-12-05）。10秒の間では 11/05〜12/04 の 30 晩で打ち直しが通った晩が
# 0 で、止まった 11/17 も起動が約 3分遅れていた＝重い時間は数分続く。最悪でも 20+120+20=160秒で、
# 窓（15分）の半分に届かない（tests/test_check_batch_freshness.py が照合する）。
GH_RETRY_PAUSE_SEC = 120.0
GH_RETRY_NOTE = f"1回目は{GH_TIMEOUT_SEC:.0f}秒で返らず、再試行で通った"


DB_ERROR_TITLE = "[ops] watchdog がローカル DB を読めない"
GH_ERROR_TITLE = "[ops] watchdog が gh を使えない（通知経路が死んでいる）"
INDEX_REVIEWS_ERROR_TITLE = "[ops] watchdog が指数イベント台帳の登録表を読めない"

# watchdog が書いた本文の目印（#635）。起票も人のコメントも同じ gh アカウントから出るので、
# **投稿者では見分けられない**。HTML コメントなので画面には出ない。目印の無い本文は
# 人の手（議論中）とみなし、自動では閉じない。
WATCHDOG_MARKER = "<!-- finapp-watchdog -->"
# 復旧コメントの目印。最新コメントがこれなら「もう伝えた」＝毎日積み上げない。
RECOVERY_MARKER = "<!-- finapp-watchdog:recovered -->"
# 夜間ログの警告の Issue（#767）。タイトルは種類ごとで、数字・日付を入れない。
NIGHTLY_TITLE_PREFIX = "[ops] 夜間収集の警告: "
# その回の警告文。同じなら追記しない（比べる相手は Issue 上の最後の watchdog の署名）。
NIGHTLY_SIGNATURE = "<!-- finapp-watchdog:nightly-signature={} -->"
RE_NIGHTLY_SIGNATURE = re.compile(r"<!-- finapp-watchdog:nightly-signature=(.*?) -->")


class _Echo:
    """標準出力と `.logs/watchdog_YYYYMMDD.log` の両方へ。

    タスクスケジューラ経由では **stdout はどこにも出ない**ので、ログを自分で開かないと
    「何を見て何を判断したか」が1バイトも残らない。書けなくても落とさない
    （`Runner.write` と同じ作法——付帯処理の失敗で本業を止めない）。
    """

    def __init__(self, fh=None):
        self._fh = fh

    def __call__(self, line: str) -> None:
        print(line)
        if self._fh is None:
            return
        try:
            self._fh.write(line + "\n")
            self._fh.flush()
        except (OSError, ValueError):
            pass


def check_gh(run=subprocess.run, which=None, sleep=time.sleep,
             on_retry=None) -> Optional[str]:
    """通知経路の到達性。使えるなら None、駄目なら理由を返す。

    **健全なときこそ確かめる必要がある。** 異常を検出したときにしか `gh` を呼ばない設計だと、
    「通知経路が死んでいる」ことは**異常が起きた当日に初めて分かる**——つまり一番届いてほしい
    回に届かない。#515 が「登録の成功 != 実行の成功」だったのと同じ形で、ここは
    **実行の成功 != 通知が届く**。

    S4U はセッション0で走るので PATH も `hosts.yml` の解決も対話セッションと変わりうる。
    実際、2026-08-26 の初回疎通では健全だったために `gh` が1度も起動されず、
    通知経路は未検証のまま残った。

    **打ち切りのときだけ1回再試行する**（#1136）。認証が通らない・PATH に無い、は待っても
    直らないので打ち直さない。再試行で通ったら `on_retry()` を呼ぶ——その晩を数えられるように
    レポートへ残すため（戻り値の形は変えない＝None が「使える」のまま）。
    """
    which = which or shutil.which
    if which("gh") is None:
        return "PATH から gh が見つからない（S4U はセッション0で走るので環境が対話時と違う）"
    for attempt in (1, 2):
        try:
            proc = run(["gh", "auth", "status"], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=GH_TIMEOUT_SEC)
        except OSError as e:
            return f"gh を起動できない: {e}"
        except subprocess.TimeoutExpired:
            if attempt == 1:
                sleep(GH_RETRY_PAUSE_SEC)
                continue
            return (f"gh auth status が {GH_TIMEOUT_SEC:.0f}秒で返らない"
                    f"（{GH_RETRY_PAUSE_SEC:.0f}秒おいた再試行でも同じ）")
        break
    if attempt == 2 and proc.returncode == 0 and on_retry is not None:
        on_retry()
    if proc.returncode != 0:
        return f"gh の認証が通っていない: {((proc.stderr or '') + (proc.stdout or ''))[:200]}"
    return None


def nightly_title(kind: str) -> str:
    return NIGHTLY_TITLE_PREFIX + WARNING_KINDS[kind].label


def _completed_night(snap: dict) -> Optional[dict]:
    """判定してよい夜間ログ。無い・書きかけなら None（起票も閉じもしない）。"""
    night = snap.get("nightly_log")
    return night if night and night.get("completed") else None


def nightly_problems(snap: dict) -> list[dict]:
    """最新の夜間ログの警告を、種類ごとに1件へまとめて返す（#767）。"""
    night = _completed_night(snap)
    if night is None:
        return []
    by_kind: dict[str, list[str]] = {}
    for kind, msg in warning_items(night):
        by_kind.setdefault(kind, []).append(msg)
    return [{"title": nightly_title(kind), "row": None, "status": "warning",
             "nightly": {"kind": kind, "log": night["log"], "messages": msgs},
             "message": f"{WARNING_KINDS[kind].label}: " + " / ".join(msgs)}
            for kind, msgs in by_kind.items()]


def nightly_recoveries(snap: dict) -> list[dict]:
    """警告が出ていないと**言えた**種類だけ（元の値が不明の種類は閉じない・#767）。"""
    night = _completed_night(snap)
    if night is None:
        return []
    warned = {kind for kind, _ in warning_items(night)}
    return [{"title": nightly_title(kind), "row": None,
             "nightly": {"kind": kind, "log": night["log"], "messages": []}}
            for kind, spec in WARNING_KINDS.items()
            if kind not in warned and spec.known(night)]


def index_review_problems(snap: dict) -> list[dict]:
    """指数イベント台帳の見直しの起票（#1014）。DB を読まないので DB の生死と独立に言える。"""
    found = []
    if snap.get("index_reviews_error"):
        found.append({"title": INDEX_REVIEWS_ERROR_TITLE, "row": None, "status": "index_reviews_error",
                      "message": f"指数イベント台帳の登録表を読めない: {snap['index_reviews_error']}"})
    for row in snap.get("index_reviews") or []:
        if row["status"] == "ok":
            continue
        if row["status"] == "overdue":
            message = (f"TOPIX の見直し `{row['key']}` が指数イベント台帳に未登録のまま、期限 {row['due']}"
                       f"（公表見込み + {INDEX_REVIEW_GRACE_DAYS}日）を過ぎた")
        else:
            message = (f"指数イベント台帳の見直し `{row['key']}` が未確認（confirmed=False）のまま"
                       f"反映日 {row['due']} を迎えた")
        found.append({"title": row["title"], "row": None, "index_review": row,
                      "status": row["status"], "message": message})
    return found


def index_review_recoveries(snap: dict) -> list[dict]:
    if snap.get("index_reviews_error") or "index_reviews" not in snap:
        return []
    return [{"title": INDEX_REVIEWS_ERROR_TITLE, "row": None, "index_review": None}] + [
        {"title": row["title"], "row": None, "index_review": row}
        for row in snap["index_reviews"] if row["status"] == "ok"]


def problems(snap: dict) -> list[dict]:
    """起票に値する事象だけを返す（空なら健全）。対象ごとに1件＝Issue も対象ごとに1本。"""
    if snap["db_error"]:
        return [{"title": DB_ERROR_TITLE, "row": None, "status": "db_error",
                 "message": f"ローカル DB を読めない: {snap['db_error']}"}] \
            + nightly_problems(snap) + index_review_problems(snap)
    found = []
    if snap.get("gh_error"):
        # **これ自体は起票できない**（起票の手段が死んでいる）。notify が失敗して exit 3 になり、
        # タスクの LastTaskResult とログだけが観測点として残る——それが正しい姿で、
        # 「通知できないことを黙る」よりは痕跡が残る。
        found.append({"title": GH_ERROR_TITLE, "row": None, "status": "gh_error",
                      "message": f"通知経路が使えない: {snap['gh_error']}"})
    for row in snap["rows"]:
        w, status = row["watched"], row["status"]
        if status == "ok":
            continue
        if status == "unconfirmed":
            # 前の晩の watchdog が通知経路を使えなかった（#1376）。**起票しない**——朝の画面だけに出す
            # （ユーザー判断 2026-12-05: 30 晩に 1 晩ほどの一過性の停止で Issue を増やさない）。この行の
            # issue_title「watchdog 自身が走っていなかった」で起票すると、走っていたのに誤った題になる。
            continue
        if status == "missing":
            if not w.missing_is_problem:
                continue
            message = (f"{w.label}: 足跡 `{w.key_run}` が app_settings に無い"
                       f"（一度も走っていないか、行が消えた）")
        elif status == "unreadable":
            message = (f"{w.label}: 足跡 `{w.key_run}` を日時として読めない"
                       f"（値: {row['run_raw']!r}）")
        else:
            message = (f"{w.label}: 最後の実行が {row['run_age_h']:.1f}時間前"
                       f"（閾値 {w.stale_h:.1f}時間 = cadence {w.cadence_h:.0f}時間"
                       f" + 窓 {w.window_min / 60.0:.1f}時間）")
        found.append({"title": w.issue_title, "row": row,
                      "status": status, "message": message})
    # 成果物の固着（#504）。**「走ったか」とは別の事実**なので、バッチ側が ok でもここは鳴る
    # ——2026-09-01 の月次はまさにそれで、失敗の起票（#587）が閉じた後も穴が残り続けた。
    for row in snap.get("producers") or []:
        prod, status = row["produced"], row["status"]
        if status == "ok":
            continue
        if status == "missing":
            message = (f"{prod.label}: {prod.source} に行が無い"
                       f"（一度も永続化されていない）")
        elif status == "unreadable":
            message = f"{prod.label}: {prod.source} を読めない（{row['error']}）"
        else:
            message = (f"{prod.label}: 最後の更新が {row['age_h'] / 24.0:.1f}日前"
                       f"（閾値 {prod.stale_h / 24.0:.1f}日 = cadence"
                       f" {prod.cadence_h / 24.0:.0f}日 + 窓"
                       f" {prod.window_min / 60.0:.1f}時間）。"
                       f"{prod.batch_label}が走っていても成果物は前進していない")
        found.append({"title": prod.issue_title, "row": None, "producer": row,
                      "status": status, "message": message})
    return found + nightly_problems(snap) + index_review_problems(snap)


def recoveries(snap: dict) -> list[dict]:
    """今回 `ok` と判定できた対象（#635）。open な起票があれば閉じる候補になる。

    **`problems()` の補集合として作らない**——DB を読めなかった回は `rows` が空なので、
    補集合にすると全対象が「問題なし」に見えて全部閉じてしまう。ok を**積極的に言えた**
    対象だけを返す。`GH_ERROR_TITLE` は含めない（通知手段が死んでいるときの題なので、
    原理的に自動起票されない）。
    """
    if snap["db_error"]:
        # 夜間ログ（ファイル）と指数の見直し（台帳の登録表＝コード）は DB と独立に言える
        return nightly_recoveries(snap) + index_review_recoveries(snap)
    found = [{"title": DB_ERROR_TITLE, "row": None}]
    for row in snap["rows"]:
        w, status = row["watched"], row["status"]
        # 自分の初回 missing は正常（problems() と同じ扱い）。`unconfirmed`（#1376）は「走った」は言えるので、
        # 「走っていなかった」の起票を閉じてよい（通知経路が使えた回にだけ閉じに行く＝下の gh_dead の分岐）。
        if status in ("ok", "unconfirmed") or (status == "missing" and not w.missing_is_problem):
            found.append({"title": w.issue_title, "row": row})
    for row in snap.get("producers") or []:
        if row["status"] == "ok":
            found.append({"title": row["produced"].issue_title, "row": None, "producer": row})
    return found + nightly_recoveries(snap) + index_review_recoveries(snap)


def _pad(text: str, width: int) -> str:
    """表示幅で揃える。`f"{s:<14}"` は文字数で数えるので全角混じりだと列が崩れる。

    **Ambiguous を全角として数える**（`scripts/_textwidth.py` の既定は半角）。この出力は
    タスクスケジューラから cp932 のコンソールへリダイレクトされる経路が主で、そこでは
    `×` などが2幅で描かれるため。
    """
    return pad(text, width, ambiguous=2)


def _fmt_age(age_h: Optional[float]) -> str:
    if age_h is None:
        return "未設定"
    if age_h >= 48:
        return f"{age_h / 24:.1f}日前"
    return f"{age_h:.1f}時間前"


def format_report(snap: dict) -> list[str]:
    lines = [
        f"== バッチ鮮度（判定時刻 {snap['now'].isoformat(timespec='seconds')}） ==",
        f"接続先: {snap['db_label']}",
        # **健全な回にも必ず出す。** 通知経路の生死は、異常が起きた日に初めて分かるのでは遅い。
        # 再試行で通った晩は注記を付ける（#1136・1か月ためて数える）。
        "通知経路: " + (("gh 到達可" + (f"（{snap['gh_note']}）" if snap.get("gh_note") else ""))
                       if not snap.get("gh_error") else f"使えない（{snap['gh_error']}）"),
    ]
    if snap["db_error"]:
        lines.append(f"DB を読めない: {snap['db_error']}")
        return lines + _nightly_report(snap) + _index_review_report(snap)
    for row in snap["rows"]:
        w = row["watched"]
        success = "-" if w.key_success is None else _fmt_age(row["success_age_h"])
        note = ("  <- 最後の実行は通知経路が使えなかった（起票が止まっていた・#1376）"
                if row.get("status") == "unconfirmed" else "")
        lines.append(
            f"{_pad(w.label, 16)}: 実行 {_pad(_fmt_age(row['run_age_h']), 12)}"
            f"成功 {_pad(success, 12)}[閾値 {w.stale_h:.1f}時間]{note}")
    producers = snap.get("producers") or []
    if producers:
        lines.append("-- 成果物の鮮度（走った結果として値が前進したか） --")
        for row in producers:
            prod = row["produced"]
            lines.append(
                f"{_pad(prod.label, 30)}: 更新 {_pad(_fmt_age(row['age_h']), 12)}"
                f"[閾値 {prod.stale_h / 24.0:.1f}日]")
    return lines + _nightly_report(snap) + _index_review_report(snap)


def _index_review_report(snap: dict) -> list[str]:
    """指数イベント台帳の見直しの節（#1014）。次に来る未登録の見直しと、ok でない検査だけを出す。"""
    if "index_reviews" not in snap:
        return []
    if snap.get("index_reviews_error"):
        return ["-- 指数イベント台帳の見直し --", f"登録表を読めない: {snap['index_reviews_error']}"]
    rows = [r for r in snap["index_reviews"]
            if r["status"] != "ok" or (r["check"] == "registration" and r["due"] is not None)]
    return ["-- 指数イベント台帳の見直し --"] + (
        [f"{r['key']}: {r['status']}（期限 {r['due']}・{r['detail'][:60]}）" for r in rows]
        or ["未登録の見直しも未確認の反映も無い"])


def _nightly_report(snap: dict) -> list[str]:
    """夜間ログの警告の節（#767）。**判定を保留した回も理由を出す**（黙って飛ばさない）。"""
    if "nightly_log" not in snap:
        return []
    night = snap["nightly_log"]
    if night is None:
        return ["-- 夜間ログの警告 --", "夜間ログが1本も無い（判定しない）"]
    lines = [f"-- 夜間ログの警告（{night['log']}） --"]
    if not night.get("completed"):
        return lines + ["終了行が無い＝まだ走っているか途中で止まった（判定を保留する）"]
    items = warning_items(night)
    if not items:
        return lines + ["警告なし"]
    return lines + [f"! {msg}" for _, msg in items]


def issue_body(problem: dict, snap: dict) -> str:
    """起票・追記の本文。**同じ本文をコメントにも使う**（追記のたびに現況が載る）。

    連続 N 日目のカウンタは持たない——足跡の生値が動かないまま経過だけ伸びるコメントが
    並ぶこと自体が経過の証拠で、状態を持つとその状態が壊れたときに嘘をつく。
    """
    head = [
        f"判定時刻: {snap['now'].isoformat(timespec='seconds')}",
        f"接続先: {snap['db_label']}",
        "",
        f"**{problem['message']}**",
        "",
    ]
    row = problem["row"]
    if problem["status"] == "gh_error":
        # この本文が Issue になることは無い（起票の手段が死んでいる）。ログに残す用。
        body = head + [
            "**この検出自体は起票できない**——通知の手段そのものが使えないため。"
            "痕跡はタスクの `LastTaskResult`（exit 3）と `.logs/watchdog_YYYYMMDD.log` にだけ残る。",
            "",
            "S4U はセッション0で走るので、PATH も `gh` の `hosts.yml` の解決も対話セッションと"
            "変わりうる。対話セッションで `gh auth status` が通っても、"
            "**セッション0で通るとは限らない**。",
        ]
    elif problem.get("producer") is not None:
        prow = problem["producer"]
        prod = prow["produced"]
        body = head + [
            "| 項目 | 値 |",
            "|---|---|",
            f"| 読んだ場所 | `{prod.source}` |",
            f"| 最終更新 | {prow['last'].isoformat() if prow['last'] else '(無し)'} |",
            f"| 閾値 | {prod.stale_h / 24.0:.1f}日（cadence"
            f" {prod.cadence_h / 24.0:.0f}日 + 窓 {prod.window_min / 60.0:.1f}時間） |",
            f"| 更新する経路 | {prod.batch_label}（`{prod.task_name}`） |",
            f"| 検出 | {problem['status']} |",
            "",
            "### 確認すること",
            "",
            "1. **成果物を直接クエリする**（ログの「永続化済み」は書けた証明にならない）",
            f"2. {prod.batch_label}の直近ログでステップの exit を見る。"
            "`exit=124` は窓の打ち切り、`exit=1` は品質ゲート・収束ゲートでの隔離"
            "（`status=quarantined` の run は残るが producer は読まない・#609）",
            "3. **バッチ自体は走っていることがある**ので、「走っていない」と"
            "「走ったが値が書けていない」を混同しない（上の実行鮮度の表を参照）",
        ]
    elif problem.get("index_review") is not None:
        r = problem["index_review"]
        body = head + [
            "| 項目 | 値 |",
            "|---|---|",
            f"| 見直し | `{r['key']}` |",
            f"| 検査 | {'台帳への登録' if r['check'] == 'registration' else '確度（confirmed）'} |",
            f"| 期限・反映日 | {r['due']} |",
            f"| 台帳の記述 | {r['detail']} |",
            f"| 検出 | {problem['status']} |",
            "",
            "### 確認すること",
            "",
            "1. 年次の手順（Issue テンプレート `topix-annual-review`）に沿って、資料の DL → 登録表"
            "（`index_events.REVIEWS`）への登録 → `python -I scripts/import_index_list.py <キー>` → 件数照合 を進める",
            "2. 公表が見込みより遅れているなら、`index_events.EXPECTED_REVIEWS` の公表見込み日を根拠付きで直す"
            "（期限は公表見込み日から導く・月を定数で持たない）",
            "3. 未確認（confirmed=False）なら、一次資料で日程を確かめて `confirmed=True` にする",
        ]
    elif problem.get("nightly") is not None:
        n = problem["nightly"]
        body = head + [
            "| 項目 | 値 |",
            "|---|---|",
            f"| 読んだログ | `.logs/{n['log']}` |",
            f"| 種類 | {WARNING_KINDS[n['kind']].label} |",
            "| 夜間バッチの exit | 0（警告は失敗の起票に掛からない＝ここでしか届かない） |",
            "",
            "### 警告",
            "",
            *[f"- {msg}" for msg in n["messages"]],
            "",
            "### 確認すること",
            "",
            "1. `python -m scripts.check_nightly_collect --nights 5` で晩ごとの表を見る"
            "（いつから出ているか・増えているか）",
            "2. 警告文の指示に従う（修復コマンドの選び方は警告文と docs/GOTCHAS.md が正本）",
            "3. **警告の内容が前回と同じ晩は追記しない**（内容が変わった晩だけ追記される・#767）",
            "",
            NIGHTLY_SIGNATURE.format(nightly_signature(n["messages"])),
        ]
    elif problem["status"] == "index_reviews_error":
        body = head + [
            "指数イベント台帳（`index_events.py`）の登録表を読めなかった。登録表はコードなので、"
            "import の失敗か登録表の形の崩れを疑う。この間は見直しの登録の期限を見られない。",
        ]
    elif row is None:
        body = head + [
            "ローカル PostgreSQL へ接続できないため足跡を読めなかった。"
            "Postgres が落ちているなら夜間バッチも同時に死んでいる。",
        ]
    else:
        w = row["watched"]
        body = head + [
            "| 項目 | 値 |",
            "|---|---|",
            f"| `{w.key_run}` | {row['run_raw'] or '(未設定)'} |",
            f"| `{w.key_success}` | {row['success_raw'] or '(未設定)'} |"
            if w.key_success else "| 最終成功 | - |",
            f"| 閾値 | {w.stale_h:.1f}時間（cadence {w.cadence_h:.0f}時間"
            f" + 窓 {w.window_min / 60.0:.1f}時間） |",
            f"| 検出 | {problem['status']} |",
            "",
            "### 確認すること",
            "",
            f"1. `Get-ScheduledTaskInfo -TaskName {w.task_name}` の `LastTaskResult`"
            f"（`0xC000013A` なら #515 と同型・`267009` は実行中）",
            f"2. `.logs/{w.log_prefix}_YYYYMMDD.log` の有無と中身。"
            "**実行中はエクスプローラ上のサイズが 0 のまま**なので中身を直接読むこと",
            "3. `app_settings` を直接クエリして足跡を確認（ログの見た目では判定しない）",
        ]
    return "\n".join(body + [
        "",
        "---",
        "この Issue は `scripts/check_batch_freshness.py` による自動起票（#515 手順3）。",
        "同じ対象の再検出は新規起票せず本 Issue へコメント追記される。",
        "対象が ok へ戻ると watchdog が復旧の根拠を添えて自動でクローズする（#635）。",
        "**コメントを付けると自動クローズは止まる**"
        "（議論中とみなし、復旧コメントを1回だけ残す）。",
        WATCHDOG_MARKER,
    ])


def recovery_body(target: dict, snap: dict, human_touched: bool) -> str:
    """復旧コメントの本文。**何を読んで ok と言ったか**を残す（閉じた理由を後から検証できる）。"""
    head = [
        f"判定時刻: {snap['now'].isoformat(timespec='seconds')}",
        f"接続先: {snap['db_label']}",
        "",
    ]
    row = target["row"]
    if target.get("producer") is not None:
        prow = target["producer"]
        prod = prow["produced"]
        body = head + [
            f"**復旧: {prod.label}の最終更新が閾値の内側へ戻った**",
            "",
            "| 項目 | 値 |",
            "|---|---|",
            f"| 読んだ場所 | `{prod.source}` |",
            f"| 最終更新 | {prow['last'].isoformat() if prow['last'] else '(無し)'} |",
            f"| 経過 | {_fmt_age(prow['age_h'])} |",
            f"| 閾値 | {prod.stale_h / 24.0:.1f}日（cadence"
            f" {prod.cadence_h / 24.0:.0f}日 + 窓 {prod.window_min / 60.0:.1f}時間） |",
            "| 判定 | ok |",
        ]
    elif target.get("index_review") is not None:
        r = target["index_review"]
        body = head + [
            f"**復旧: 指数イベント台帳の見直し `{r['key']}` の検査が ok に戻った**",
            "",
            "| 項目 | 値 |",
            "|---|---|",
            f"| 検査 | {'台帳への登録' if r['check'] == 'registration' else '確度（confirmed）'} |",
            f"| 台帳の記述 | {r['detail']} |",
            "| 判定 | ok |",
        ]
    elif target["title"] == INDEX_REVIEWS_ERROR_TITLE:
        body = head + ["**復旧: 指数イベント台帳の登録表を読めた**"]
    elif target.get("nightly") is not None:
        n = target["nightly"]
        label = WARNING_KINDS[n["kind"]].label
        body = head + [
            f"**復旧: 最新の夜間ログで「{label}」の警告が出なくなった**",
            "",
            "| 項目 | 値 |",
            "|---|---|",
            f"| 読んだログ | `.logs/{n['log']}`（終了行あり） |",
            "| 判定 | ok（該当の行を読めて、警告に当たらなかった） |",
        ]
    elif row is None:
        body = head + ["**復旧: ローカル PostgreSQL へ接続でき、足跡を読めた**"]
    else:
        w = row["watched"]
        body = head + [
            f"**復旧: {w.label}の足跡が閾値の内側へ戻った**",
            "",
            "| 項目 | 値 |",
            "|---|---|",
            f"| `{w.key_run}` | {row['run_raw'] or '(未設定)'} |",
            f"| 経過 | {_fmt_age(row['run_age_h'])} |",
            f"| 閾値 | {w.stale_h:.1f}時間（cadence {w.cadence_h:.0f}時間"
            f" + 窓 {w.window_min / 60.0:.1f}時間） |",
            "| 判定 | ok |",
        ]
    if human_touched:
        tail = [
            "人のコメントがあるため、**自動ではクローズしない**（議論中とみなす・#635）。"
            "確認のうえ手で閉じてください。",
        ]
    else:
        tail = [
            "対象が ok へ戻ったため `scripts/check_batch_freshness.py` が自動でクローズした（#635）。",
            "再発すると新しい Issue が立つ。",
        ]
    return "\n".join(body + ["", "---"] + tail + [WATCHDOG_MARKER, RECOVERY_MARKER])


# gh の呼び出しと open Issue の突き合わせは `batch_common`（`run_gh` / `list_open_issues` /
# `find_open_issue`）が唯一の源で、バッチの失敗通知と共有する（#885）。
def _view_issue(run, number: int) -> tuple[Optional[dict], Optional[str]]:
    """Issue の本文とコメント。失敗なら (None, 理由)。"""
    proc = bc.run_gh(run, ["gh", "issue", "view", str(number), "--json", "body,comments"])
    if proc.returncode != 0:
        return None, f"gh issue view #{number} が失敗: {(proc.stderr or '')[:200]}"
    try:
        return json.loads(proc.stdout or "{}"), None
    except json.JSONDecodeError as e:
        return None, f"gh issue view #{number} の出力を JSON として読めない: {e}"


def own_comments(detail: dict) -> list[str]:
    """自分のアカウント（watchdog と本人は同じ）が書いたコメントの本文だけ。

    リポジトリは PUBLIC なので誰でもコメントでき、目印も書ける。第三者のコメントまで数えると、
    1件で自動クローズが止まり（人の手と判定）、偽の署名で追記も抑止できてしまう。
    `viewerDidAuthor` が無いコメントは自分のものとみなさない（gh の実出力は必ず持つ・
    2026-11-01 に `gh issue view --json body,comments` で確認）。
    """
    return [c.get("body") or "" for c in detail.get("comments") or []
            if c.get("viewerDidAuthor") is True]


def nightly_signature(messages: Sequence[str]) -> str:
    """警告文の署名。HTML コメントを閉じる `--` が混ざらないよう潰す。"""
    return " / ".join(messages).replace("--", "- -")


def last_nightly_signature(detail: dict) -> Optional[str]:
    """Issue 上で watchdog が**最後に書いた**テキストの署名（無ければ None）。

    人のコメントは飛ばす（目印が無い）。watchdog の最後の書き込みが復旧コメント等で署名を
    持たなければ None＝次の警告は必ず追記される。第三者のコメントは目印があっても読まない。
    """
    texts = [detail.get("body") or ""] + own_comments(detail)
    for text in reversed(texts):
        if WATCHDOG_MARKER not in text:
            continue
        m = RE_NIGHTLY_SIGNATURE.search(text)
        return m.group(1) if m else None
    return None


def close_recovered(targets: list[dict], snap: dict, say=print, run=subprocess.run,
                    dry_run: bool = False) -> list[str]:
    """ok へ戻った対象の open な起票を、復旧コメント付きで閉じる（#635）。

    `notify` と同じく**失敗しても例外にしない**。閉じ損ねは errors として返し、呼び出し側が
    起票の失敗と同じ exit 3 にする——閉じ損ねた Issue は次の欠落を埋もれさせる。

    人の手（目印の無い本文・コメント）が入っていれば閉じず、復旧コメントを1回だけ残す。
    """
    if dry_run:
        for target in targets:
            say(f"[dry-run] 復旧（open な Issue があれば復旧コメント付きでクローズ）: "
                f"{target['title']}")
        return []
    errors: list[str] = []
    by_title = {target["title"]: target for target in targets}
    try:
        issues, warn = bc.list_open_issues(run)
        if issues is None:
            return [f"{warn}（復旧した起票を閉じられない）"]
        for issue in issues:
            target = by_title.get(issue.get("title"))
            if target is None:
                continue
            number = issue.get("number")
            detail, warn = _view_issue(run, number)
            if detail is None:
                errors.append(warn)
                continue
            comments = own_comments(detail)
            human_touched = (WATCHDOG_MARKER not in (detail.get("body") or "")
                             or any(WATCHDOG_MARKER not in c for c in comments))
            if human_touched and comments and RECOVERY_MARKER in comments[-1]:
                continue        # もう伝えてある。毎日積み上げない
            body = recovery_body(target, snap, human_touched)
            if human_touched:
                proc = bc.run_gh(run, ["gh", "issue", "comment", str(number), "--body", body])
                action = f"復旧コメント（人のコメントがあるため閉じない）#{number}"
            else:
                proc = bc.run_gh(run, ["gh", "issue", "close", str(number),
                                       "--comment", body, "--reason", "completed"])
                action = f"復旧により自動クローズ #{number}"
            if proc.returncode != 0:
                errors.append(f"{action}に失敗: {(proc.stderr or '')[:200]}")
            else:
                say(f"[鮮度] {action}: {target['title']}")
    except OSError as e:
        errors.append(f"gh を起動できない: {e}")
    return errors


def notify(found: list[dict], snap: dict, say=print, run=subprocess.run,
           dry_run: bool = False) -> list[str]:
    """対象ごとに起票（既存があれば追記）。**失敗しても例外にしない**。

    `batch_common.notify` と同じ思想で、通知の失敗が判定そのものを握り潰さないようにする。
    """
    errors: list[str] = []
    for problem in found:
        title, body = problem["title"], issue_body(problem, snap)
        if dry_run:
            say(f"[dry-run] title: {title}")
            for line in body.splitlines():
                say(f"[dry-run] | {line}")
            continue
        try:
            existing, warn = bc.find_open_issue(run, title)
            if warn:
                errors.append(warn)
            if existing is not None and problem.get("nightly") is not None:
                # 夜間ログの警告は長く続く。内容が前回と同じなら追記しない（#767）。
                # 読めなければ追記へ倒す（重複より沈黙の方が悪い）。
                detail, warn = _view_issue(run, existing)
                if detail is None:
                    errors.append(warn)
                elif (last_nightly_signature(detail)
                      == nightly_signature(problem["nightly"]["messages"])):
                    say(f"[夜間ログ] 前回と同じ警告のため追記しない #{existing}: {title}")
                    continue
            if existing is not None:
                proc = bc.run_gh(run, ["gh", "issue", "comment", str(existing), "--body", body])
                action = f"既存 Issue #{existing} へ追記"
            else:
                argv = ["gh", "issue", "create", "--title", title, "--body", body]
                for label in bc.ISSUE_LABELS:
                    argv += ["--label", label]
                proc = bc.run_gh(run, argv)
                action = "新規起票"
        except OSError as e:
            errors.append(f"gh を起動できない: {e}")
            continue
        if proc.returncode != 0:
            errors.append(f"{action}に失敗: {(proc.stderr or '')[:200]}")
        else:
            say(f"[鮮度] {action}: {title}")
    return errors


def _upsert_setting(db, key: str, value: str) -> None:
    from database import upsert_setting
    upsert_setting(db, key, value)


def record_self(db) -> Optional[str]:
    """watchdog 自身の足跡。**読んだ後に書く**（逆順だと自己監視が永久に沈黙する）。"""
    try:
        _upsert_setting(db, KEY_LAST_RUN, bc.utc_now_iso())
    except Exception as e:      # noqa: BLE001 — 足跡の失敗で watchdog を落とさない
        return f"watchdog の足跡を残せなかった: {e}"
    return None


def record_success(open_session=None) -> Optional[str]:
    """通知経路まで使えた晩の成功の足跡（#1376）。**判定と起票が全部終わった後に書く**。

    `record_self` と同じく読んだ後に書くので、今夜の判定が見るのは前の晩までの足跡。前の晩が
    exit 3 なら今夜の watchdog の行は `unconfirmed` に見え（起票はしない）、今夜が通れば翌朝から ok に戻る。
    セッションは `main` の判定とは別に開く（判定のセッションは gh を確かめる前に閉じている）。
    部品を止められた晩は `bc.record_footprint` が WSL2 から書く（#1605。`watchdog_last_run` も同じ時刻に進む）。
    """
    db = None
    try:
        db = (open_session or _open_session)()
        _upsert_setting(db, KEY_LAST_SUCCESS, bc.utc_now_iso())
    except Exception as e:      # noqa: BLE001 — 足跡の失敗で watchdog を落とさない
        error = (bc.record_footprint({}, KEY_LAST_RUN, KEY_LAST_SUCCESS) if bc.blocked_by_windows(e)
                 else str(e))
        return f"watchdog の成功の足跡を残せなかった: {error}" if error else None
    finally:
        if db is not None:
            db.close()
    return None


def _open_session():
    from database import SessionLocal
    return SessionLocal()


def _dump_db(footprint: bool) -> int:
    """`--read-db`＝WSL2 の側の入口（#1605）。DB の**生の値だけ**を JSON 1 行で標準出力へ出す。

    判定した結果は渡さない（判定は `batch_freshness` の 1 か所に置いたままにする）。失敗は標準エラーに
    1 行で残し exit 1。
    """
    db = None
    try:
        db = _open_session()
        now = _utcnow()
        snap = collect(db, now)
        settings: dict = {}
        for row in snap["rows"]:
            settings[row["watched"].key_run] = row["run_raw"]
            if row["watched"].key_success:
                settings[row["watched"].key_success] = row["success_raw"]
        producers = {row["produced"].issue_title: {
            "last": row["last"].isoformat() if row["last"] else None, "error": row["error"],
        } for row in collect_producers(db, now)}
        footprint_error = record_self(db) if footprint else None
    except Exception as e:      # noqa: BLE001 — 理由を親へ返す（親が起票する）
        # 接続の失敗は複数行で、最後の行は説明ページの URL。1 行に畳まないと理由が落ちる。
        print(f"DB を読めない: {' '.join(str(e).split())[:300]}", file=sys.stderr)
        return 1
    finally:
        if db is not None:
            db.close()
    print(json.dumps({"db_label": snap["db_label"], "settings": settings, "producers": producers,
                      "footprint_error": footprint_error}))
    return 0


def _read_through_wsl(now: datetime, footprint: bool) -> tuple[Optional[dict], Optional[str], Optional[str]]:
    """DB の読み取り（と自分の足跡）を WSL2 の `--read-db` に頼み、判定はここでする（#1605）。

    `(snap, 読めなかった理由, 足跡を書けなかった理由)` を返す。例外は投げない。
    """
    args = ["-m", "scripts.check_batch_freshness", "--read-db"]
    out, error = bc.run_in_wsl(args if footprint else [*args, "--no-footprint"])
    if error is not None:
        return None, error, None
    try:
        # 標準出力にほかの行が混ざっても、自分の 1 行だけを拾う。
        raw = json.loads(next(ln for ln in reversed(out.splitlines()) if ln.startswith("{")))
        settings, producers = raw["settings"], raw["producers"]
        snap = collect(None, now, get=lambda _db, key: settings[key])
        label, footprint_error = raw["db_label"], raw["footprint_error"]
    except (StopIteration, ValueError, KeyError, TypeError) as e:
        return None, f"返ってきた JSON を読めない: {type(e).__name__} {e}", None

    def read(_db, produced):
        value = producers[produced.issue_title]
        if value["error"]:
            raise RuntimeError(value["error"])
        return _parse(value["last"])

    snap["producers"] = collect_producers(None, now, read=read)
    snap["db_label"] = label        # こちら側の `db_label()` は遮断で「不明」になる
    return snap, None, footprint_error


def _log_path() -> Path:
    """ログの置き場。**継ぎ目にしてあるのはテストが差し替えるため。**

    ここを `bc.log_path("watchdog")` の直呼びにしていた間、`main()` を通るテストが
    **本番の `.logs/watchdog_YYYYMMDD.log` へ書き込んでいた**（2026-08-26 に実測）。
    このログは「異常時に何を見て判断したか」の唯一の記録なので、`pytest` を回すたびに
    偽の行——固定した判定時刻、フェイクの接続先、意図的に落とした DB——が混ざると、
    運用中に読んでも何が本物か分からなくなる。テストは副作用を持ってはいけない。
    """
    return bc.log_path("watchdog")


def _nightly_log_dir() -> Path:
    """夜間ログの置き場。継ぎ目にしてあるのは、テストが本物の `.logs` を読まないため
    （読むと、その日の実ログ次第でテストの結論が変わる）。"""
    return NIGHTLY_LOG_DIR


def _read_nightly(say) -> Optional[dict]:
    """最新の夜間ログ。読めなくても watchdog を落とさない（足跡の判定は続ける）。"""
    try:
        return latest_night(_nightly_log_dir())
    except OSError as e:
        say(f"[warn] 夜間ログを読めない（判定しない）: {e}")
        return None


def _utcnow() -> datetime:
    """判定時刻の既定値。継ぎ目にしてあるのは、`--now` を使わずに `main()` を通すテストのため
    （`--now` の回は自動クローズしないので、`--now` 付きではクローズの配線を試せない）。"""
    return datetime.now(timezone.utc)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="ローカル駆動バッチの鮮度ゲート（#515）")
    ap.add_argument("--warn-only", action="store_true",
                    help="停止を検出しても exit 0（誤検知の調査・閾値チューニング用）")
    ap.add_argument("--dry-run", action="store_true",
                    help="起票せず本文を表示する（判定と exit code は変えない）")
    ap.add_argument("--no-footprint", action="store_true",
                    help="自分の足跡を書かない（検証時に自己監視の状態を汚さない）")
    ap.add_argument("--now", default=None,
                    help="判定時刻を ISO8601 で差し替える（欠落状態の再現・検証用）")
    ap.add_argument("--read-db", action="store_true",
                    help="DB の生の値だけを JSON で出して終わる（部品を止められた晩に WSL2 の側で呼ぶ入口・#1605）")
    args = ap.parse_args(argv)
    if args.read_db:
        return _dump_db(footprint=not (args.dry_run or args.no_footprint))

    now = _utcnow() if not args.now else _parse(args.now)
    if now is None:
        print(f"[鮮度] --now を日時として読めない: {args.now!r}")
        return 1

    try:
        fh = _log_path().open("a", encoding="utf-8")
    except OSError:
        fh = None
    say = _Echo(fh)
    try:
        db = None
        footprint_error = None
        try:
            db = _open_session()
            snap = collect(db, now)
            snap["producers"] = collect_producers(db, now)
            if not (args.dry_run or args.no_footprint):
                footprint_error = record_self(db)
        except Exception as e:      # noqa: BLE001 — 接続不能も「判定結果」として扱う
            snap, reason = None, str(e)[:300]
            if bc.blocked_by_windows(e):
                snap, wsl_error, footprint_error = _read_through_wsl(
                    now, footprint=not (args.dry_run or args.no_footprint))
                if snap is not None:
                    say(f"[warn] Windows に部品を止められて DB を読めないので、読み書きだけ {bc.WSL_RERUN_MARK}"
                        "（#1605・ADR-0080）")
                else:
                    reason += f" / WSL2 でも読めない: {wsl_error}"
            if snap is None:
                snap = {"now": now, "rows": [], "producers": [],
                        "db_error": reason,
                        "db_label": db_label(), "gh_error": None}
        finally:
            if db is not None:
                db.close()
        snap["nightly_log"] = _read_nightly(say)
        # 指数イベント台帳の見直し（#1014）。台帳の登録表（コード）だけを読む＝DB と独立。
        try:
            snap["index_reviews"] = collect_index_reviews(now)
        except Exception as e:      # noqa: BLE001 — 読めないことも起票する（黙って飛ばさない）
            snap["index_reviews"] = []
            snap["index_reviews_error"] = str(e)[:300]

        # 通知経路は**健全な回にも**確かめる（--dry-run は gh を叩かないので見送る）。
        # ここを異常検出時だけにすると、通知が死んでいることは一番届いてほしい回に判明する。
        snap["gh_error"] = None if args.dry_run else check_gh(
            on_retry=lambda: snap.__setitem__("gh_note", GH_RETRY_NOTE))

        if args.now:
            say(f"[鮮度] --now で判定時刻を差し替えている: {args.now}")
        for line in format_report(snap):
            say(line)
        if footprint_error:
            say(f"[warn] {footprint_error}")

        found = problems(snap)
        for problem in found:
            kind = "[夜間ログ] 警告" if problem.get("nightly") is not None else "[鮮度] 停止"
            say(f"{kind}: {problem['message']}")

        errors: list[str] = []
        gh_dead = bool(snap.get("gh_error")) and not args.dry_run
        if found:
            if gh_dead:
                # 通知の手段が死んでいると分かっている。その手段で起票を試すのは無駄なので
                # 叩かない——**痕跡は exit code とログにだけ残す**、が唯一できること。
                errors.append(f"通知経路が使えないため起票を試みない: {snap['gh_error']}")
            else:
                errors += notify(found, snap, say=say, run=subprocess.run,
                                 dry_run=args.dry_run)

        # 復旧した対象の起票を閉じる（#635）。gh が死んでいる回は上で exit 3 が確定している。
        recovered = recoveries(snap)
        if args.dry_run:
            close_recovered(recovered, snap, say=say, dry_run=True)
        elif args.now:
            # 過去の時刻を渡すと、いま stale の対象が ok に見えて本物の Issue を閉じてしまう。
            say("[鮮度] --now を指定した回は復旧した起票を自動クローズしない")
        elif not gh_dead:
            errors += close_recovered(recovered, snap, say=say, run=subprocess.run)
        for error in errors:
            say(f"[warn] {error}")
        # 通知経路まで使えた晩だけ成功の足跡を書く（#1376）。起票・追記・自動クローズのどれかが失敗した晩
        # （exit 3）と DB を読めなかった晩は書かない＝翌朝の画面の watchdog の行が「注意」になる。
        if not (args.dry_run or args.no_footprint or snap["db_error"] or errors):
            success_error = record_success()
            if success_error:
                say(f"[warn] {success_error}")

        if not found and not errors:
            say("[鮮度] OK")
            return 0
        if args.warn_only:
            say("[鮮度] --warn-only のため exit 0")
            return 0
        # 起票が届かなくても Windows 側に痕跡を残す（gh 認証切れの保険）。
        code = EXIT_NOTIFY_FAILED if errors else EXIT_UNHEALTHY
        say(f"[鮮度] exit {code}（タスクの LastTaskResult に残る）")
        return code
    finally:
        if fh is not None:
            fh.close()


if __name__ == "__main__":
    sys.exit(main())
