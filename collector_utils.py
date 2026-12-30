"""collector パッケージ共通の設定定数・ロガー。

収集系モジュール（collector_prices / collector_macro / collector_financials / collector_master）が
共有する設定値とロガーを集約する。ドメイン固有の定数は各モジュール側に置く。
"""
import asyncio
import io
import os
import logging
import re
import sys
from datetime import date, time as dtime, timedelta, timezone
from typing import Optional

from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
# httpx は "HTTP Request: GET <url> ..." を INFO で出力し、クエリパラメータに載る
# APIキー（FRED_API_KEY/ESTAT_API_KEY 等）がそのままログへ残ってしまうため抑制する。
for _noisy_logger in ("httpx", "httpcore"):
    logging.getLogger(_noisy_logger).setLevel(logging.WARNING)
log = logging.getLogger("collector")

# --- 例外・ログからの機微値の除去（#577）--------------------------------------
# 値に機微が入りうる環境変数名の手掛かり。`scripts/batch_common._SECRET_HINTS` と**同じ語彙**だが
# 機構は別物で、あちらは変数名を出すときに**名前**で伏せ、こちらは任意の文字列から**値**を消す。
# 一致は `tests/test_collector.py::TestRedactSecrets` が CI で照合する（写しが黙って割れるのを防ぐ）。
SECRET_HINTS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASS", "CRED")


def redact_secrets(text: str) -> str:
    """環境変数の機微な**値**を伏せる（`database.mask_url` と同じ役どころ）。

    上の httpx ロガー抑制は「クエリ付き URL がログへ出ない」ことを狙ったものだが、
    **例外メッセージは素通りする**。httpx の `HTTPStatusError` は `for url '...'` として
    クエリごと URL を持つため、`log.warning(f"...{e}")` の1行で
    `Subscription-Key` が平文で `.logs/` へ落ちる。実際 2026-08-29〜30 の夜間ログ2本に
    EDINET のキーが 3,568 箇所残った（`.logs` は Issue へ貼られうる・リポジトリは public）。

    短い値は誤爆する（`PASS=1` で "1" が全部消える）ので 8 文字未満は対象外にする。
    """
    if not text:
        return text
    for name, value in os.environ.items():
        if len(value) < 8 or not any(h in name.upper() for h in SECRET_HINTS):
            continue
        text = text.replace(value, f"<{name}:redacted>")
    return text

# EDINET API のホスト。2026-08-29 に `disclosure.edinet-fsa.go.jp` が **301** を返すように
# なり、全収集経路が同日から無言で 0 件になった（#577）。
# **`follow_redirects=True` では直らない**——リダイレクト先の `disclosure2.edinet-fsa.go.jp` は
# API ではなく**人間用画面**へ 302 で送る（`wzek0130.aspx`）。追従すると HTML を JSON として
# パースして「その日は提出ゼロ」に化けるので、いまより悪い失敗の仕方になる。
# 移設先は `api.edinet-fsa.go.jp`（2026-08-30 実測: documents.json 200・documents/{id} 200）。
EDINET_BASE   = "https://api.edinet-fsa.go.jp/api/v2"

# JPX 上場会社一覧（TSE 33業種）。**URL は一覧ページから解決する**（#632）。
# 2026-09-03 に JPX が `data_j.xls` を `data_j.xlsx` へ切り替え、6晩連続で 404 になったが
# 夜間バッチは `exit=0` のまま完走していた（既存値が残るので画面も壊れない）。ディレクトリ
# （`tvdivq0000001vg2-att`）は変わっておらず、変わったのは拡張子だけだった。
# `JPX_EXCEL_URL` は**一覧ページを読めなかったときのフォールバック**として残す。
JPX_LISTING_URL = "https://www.jpx.co.jp/markets/statistics-equities/misc/01.html"
JPX_EXCEL_URL   = "https://www.jpx.co.jp/markets/statistics-equities/misc/tvdivq0000001vg2-att/data_j.xlsx"
# 一覧ページから拾うリンク。`.xls` / `.xlsx` の両方を受ける（次に戻されても追随する）。
JPX_EXCEL_LINK_RE = re.compile(r'href="([^"]*data_j\.xlsx?)"')
# 業種列は埋まっているのにコード列を解釈できなかった行の許容割合（#632）。
# **正常なファイルではこの数は 0**。2026-09-08 実測で、openpyxl が `int` を返すのに
# `float`/`str` しか受けていなかった読み手は業種を持つ 3,899行のうち 3,606行を落とし、
# それでも例外を出さずに「293件」を返していた。5% は「一桁違う」を分ける位置で、
# 端数行（脚注・小計）で誤爆しない程度の余裕を持たせた値。
JPX_CODE_DROP_LIMIT = 0.05
# data_j の見出し（#1004）。**列は位置ではなく名前で引く**——位置で読むと列の追加でも例外が出ず、
# 別の列を業種として読む（#632 と同型）。名前は 2026-10-20 版の実物から写した（全角・中黒・括弧そのまま）。
# 業種の更新に要る列と、上場銘柄一覧の月次断面に要る列は分けて検査する（断面の列が欠けても業種は止めない）。
JPX_COL_DATE, JPX_COL_CODE, JPX_COL_MARKET = "日付", "コード", "市場・商品区分"
JPX_COL_INDUSTRY33, JPX_COL_SIZE_CODE, JPX_COL_SIZE_CLASS = "33業種区分", "規模コード", "規模区分"
JPX_INDUSTRY_COLUMNS = (JPX_COL_CODE, JPX_COL_INDUSTRY33)
JPX_SNAPSHOT_COLUMNS = (JPX_COL_DATE, JPX_COL_CODE, JPX_COL_MARKET, JPX_COL_INDUSTRY33,
                        JPX_COL_SIZE_CODE, JPX_COL_SIZE_CLASS)
# 月次断面の源の名前（`jpx_listing_snapshots.source`）。
JPX_LISTING_SOURCE = "data_j"
# 規模区分の語彙（2026-10-20 版の実物で全件）。列ずれはここで捕まえる——規模区分の列に別の列の値が
# 入れば語彙外になる。'-' は TOPIX の規模別指数に入らない社（ETF・REIT・PRO Market 等を含む）。
JPX_SIZE_CLASSES = ("TOPIX Core30", "TOPIX Large70", "TOPIX Mid400",
                    "TOPIX Small 1", "TOPIX Small 2", "-")
# 書く前の健全性（外れたら書かずに失敗し、既存の行は変えない）。
#   行数: 2026-10-20 版は 4,447 行。3,000 は「配布物が途中で切れた・別のシートを読んだ」を分ける位置
#   語彙外の割合: 正常な版では 0。1% は脚注・注記の行で誤爆しない程度の余裕
#   '-' 以外の件数: 2026-10-20 版は 1,633。TOPIX 初回定期入替（2026-10-30）の後に移行措置 683 社が
#     '-' 表示になっても 1,669 − 683 ≈ 986 なので、下限 900 で誤失敗しない。上限 2,300 は全社が
#     規模区分を持つような列ずれを分ける
JPX_SNAPSHOT_MIN_ROWS = 3000
JPX_SNAPSHOT_MAX_UNKNOWN_SIZE = 0.01
JPX_SNAPSHOT_SIZED_RANGE = (900, 2300)
# 市場・商品区分 → `companies.market` の短い名前（#1015）。2026-10-20 版の実物の表記を写した（全角括弧）。
# 外国株式も同じ市場の名前にまとめる（画面の選択肢は プライム／スタンダード／グロース の3つ）。
# PRO Market も株式の市場なので名前を入れる（空にすると「載っていない」と区別できない）。
JPX_MARKET_ALIASES = {
    "プライム（内国株式）": "プライム", "プライム（外国株式）": "プライム",
    "スタンダード（内国株式）": "スタンダード", "スタンダード（外国株式）": "スタンダード",
    "グロース（内国株式）": "グロース", "グロース（外国株式）": "グロース",
    "PRO Market": "PRO Market",
}
# 株式の市場ではない既知の区分。`companies.market` は空にし、警告もしない（表に無い値とは分ける）。
JPX_NON_MARKET_SEGMENTS = ("ETF・ETN", "REIT・ベンチャーファンド・カントリーファンド・インフラファンド", "出資証券")

# EDINET コードリスト（金融庁の配布物・日次更新・API キー不要・約570KB の ZIP＝cp932 の CSV 1本）。
# **JPX に載らない社の業種の空欄だけを「提出者業種」で埋める**（#784・上場区分によらない・#797）。
# 札証・福証の単独上場は JPX の一覧（東証のみ）に構造的に載らず、業種が空のまま業種別回帰から静かに
# 外れていた。廃止社の空欄は過去の断面で「後に廃止した社」という未来情報の疑似業種になる（ADR-0065）。
# JPX を上書きしないのは、JPX で業種が付いている 3,753社のうち 174社（4.6%）で EDINET の分類が
# 食い違うから（2026-10-02 実測）。ホストは書類 API（`EDINET_BASE`）と別の配布用ホスト。
EDINET_CODELIST_URL = "https://disclosure2dl.edinet-fsa.go.jp/searchdocument/codelist/Edinetcode.zip"
# 提出者業種と JPX の業種名の表記差（2026-10-02 版で実測した全件）。これ以外は名前が一致する。
# 一致しない名前は書かずに数えて出す（33業種名の写しはコードに置かない・照合先は DB の業種名）。
EDINET_INDUSTRY_ALIASES = {"倉庫・運輸関連": "倉庫・運輸関連業"}
# コードリストの見出し（全角）。列は位置ではなく名前で引く（列の追加・並べ替えで黙ってずれない）。
EDINET_CODELIST_COLUMNS = ("ＥＤＩＮＥＴコード", "上場区分", "提出者業種")
# 上場区分の値。範囲の線引きには使わない（#797）。使うのは2つ: 配布形式の検査（上場の行が0件なら
# 失敗）と、33業種外の名前を WARNING（上場社＝表記差の疑い）と INFO（非上場＝提出者の種別）に分けること。
EDINET_CODELIST_LISTED  = "上場"
API_KEY       = os.environ.get("EDINET_API_KEY", "")
RATE_SLEEP             = 0.6   # EDINET API のリクエスト間隔（秒）
# 連続でこの回数だけ書類一覧の取得に失敗したら以降の日付を叩かない（#577）。
# `JQUANTS_MAX_CONSECUTIVE_FORBIDDEN` と**同じ理屈**で置いた値＝連続失敗は構造的（ホスト移設・
# キー失効・ネットワーク断）で、日付を変えても直らない。実測から逆算した数字ではない。
# **単発の失敗は従来どおり握って続行する**（EDINET は個別日でしばしば失敗し、差分収集は翌日
# 同じ日付を再スキャンするので取りこぼしにならない）。この寛容さは意図的なので壊さない。
# 効果: 2026-08-29 は 892日ぶんを 0.6秒間隔で叩き切って約9分を捨てたうえ exit=0 で通った。
EDINET_MAX_CONSECUTIVE_FAILURES = 10
BATCH_PAUSE            = 3.0   # 100件ごとの追加ポーズ（秒）
JQUANTS_ENDPOINT             = "https://api.jquants.com/v2/equities/bars/daily"
# 上場銘柄一覧。v1 の `/markets/listed/info` は **v2 に存在しない**（403
# `The requested endpoint does not exist`）。後継は `/equities/master`（#462・2026-08-08 実測で
# 4,446銘柄）。ただし master は発行済株式数を持たない（Code/CoName/Mkt/Mrgn/S17/S33/ScaleCat/Date のみ）
# ため、issued_shares は `/fins/summary` の ShOutFY 経由で取る（collector_disclosures）。
JQUANTS_MASTER_ENDPOINT      = "https://api.jquants.com/v2/equities/master"
JQUANTS_SUMMARY_ENDPOINT     = "https://api.jquants.com/v2/fins/summary"  # 会社予想・決算短信サマリー（Issue #322）
JQUANTS_RATE_SLEEP           = 20.0  # リクエスト開始間隔の最低値（秒）。
JQUANTS_BACKFILL_DAYS        = 730   # J-Quants 無料プランの最大取得可能期間（2年分）
JQUANTS_DISCLOSURE_DELAY_DAYS = 84   # /fins/summary 無料プランの配信遅延（実測・12週固定。Issue #322 調査コメント参照）。
                                     # 株価の配信も同じ日で切れるが、株価の収集は窓を API から学ぶので読まない（#462）

YAHOO_STOCK_RATE_SLEEP = 0.5   # Yahoo Finance 銘柄別取得のリクエスト間隔（秒）
                               # 銘柄ごとに1リクエスト。3800社×0.5s ≈ 32分

# Yahoo 銘柄別取得の同時接続数（#556）。**レートは未実測なので控えめに置く**——
# 実測できているのは「逐次で 0.894〜1.030 s/社、うちスリープ 0.5秒を引いた 0.39〜0.53秒が
# HTTP 往復」までで、Yahoo が何並列まで許すかは分かっていない。並行度を上げる前に、
# `fetch_yahoo_chart` の HTTP エラー内訳（429/5xx）が run ログに 0 で出ることを確かめること。
#
# **`1` を渡せば逐次と厳密に同じ挙動へ戻る**（緊急停止。`FINAPP_WEEKLY_CACHE=0` と同じ形）。
# 絞りすぎは例外を出さない——Yahoo は「200 OK・timestamp 行は返るが close が全 null」を返す
# （#438）ので、判断材料は `new_rows` と `price_freshness` の p50/p05、そして 429/5xx の件数。
def _yahoo_concurrency() -> int:
    raw = os.environ.get("FINAPP_YAHOO_CONCURRENCY", "")
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return 4
    return max(1, min(n, 32))


YAHOO_STOCK_CONCURRENCY = _yahoo_concurrency()
MAX_GAP_DAYS           = 30    # period_end から±30日以内の株価のみ採用（point_in_time マッチ）
# 期末がこの日より前の行は、週次の足が期末より後から始まっていても「未上場だった」と読まない（#1434）。週次の
# 始まりには収集の都合でまとまった日付（2019-08・2021-06・2024-05-27 の週）があり、その社の古い行には期末の
# 株価が別の経路で正しく入っている。最後のまとまりより後の期末だけを見る。
PRE_LISTING_CHECK_FROM = date(2024, 6, 1)

# --- Yahoo ティッカーのサフィックス（#555）------------------------------------
# 生成箇所を1つに寄せるための定数群。かつては collector_prices.py の4箇所が
# それぞれ `f"{sec_code}.T"` を直書きしており、**東証以外の単独上場は原理的に
# 取得できない**という欠測が「例外を出さずに落ちる」形で常設化していた
# （札証/福証の単独上場38社が全モデルの母集団から静かに脱落・#555）。
YAHOO_SUFFIX_TSE = ".T"

# サフィックス → Yahoo `meta.exchangeName` の期待値（2026-08-27 実測）。
# **採用ガードの正本**。`.F` は Frankfurt と名前空間が衝突し、`377A.F` / `6461.F` は
# HTTP200 で61バーを返すが `exchangeName=FRA`＝同記号の欧州銘柄（454社中2社が誤爆）。
# 「取れた」ように見えるので件数だけ見ていると**別会社の株価を書き込む**。
# `.T`（東証）は #555 で exchangeName を実測していないので**ここには載せない**
# （未実測の定数を置かない＝db_egress.EgressCost が measured_on を必須にするのと同じ作法）。
# 名証（`.NG`）は HTTP200・timestamp 0行・`exchangeName=YHD` で取得手段が無く、
# 英数字コード8社は Yahoo 未収録。いずれも #555 のスコープ外（docs/GOTCHAS.md に記録）。
YAHOO_LOCAL_EXCHANGES = {".S": "SAP", ".F": "FKA"}

YAHOO_EXPECT_CURRENCY = "JPY"   # 誤爆は通貨でも弾ける（FRA 銘柄は EUR 建て）


def yahoo_ticker(sec_code: str, suffix: Optional[str] = None) -> str:
    """Yahoo Finance のティッカー文字列。suffix が None/空なら東証（.T）。

    `suffix` は `companies.yahoo_suffix` の値をそのまま渡す想定で、**NULL は
    「未解決＝.T で試す」の1つの意味しか持たない**（3状態目を作らない）。
    DB は引かない純関数——gap-fill の内側ループは4,000社を逐次回るため、
    ここで1クエリでも投げると4,000回の往復になる。
    """
    return f"{sec_code}{suffix or YAHOO_SUFFIX_TSE}"


def yahoo_expect_exchanges(suffix: Optional[str]) -> Optional[frozenset]:
    """そのサフィックスで受け入れてよい `meta.exchangeName` の集合。

    `.T`（＝未解決を含む）は None＝**検証しない**。従来どおりの挙動を保つための
    既定であり、地方取引所として解決済みの社にだけ突合を課す。
    """
    ex = YAHOO_LOCAL_EXCHANGES.get(suffix or YAHOO_SUFFIX_TSE)
    return frozenset({ex}) if ex else None


def yahoo_guard_kwargs(suffix: Optional[str]) -> dict:
    """`fetch_yahoo_history` へ渡す誤爆ガードの kwargs。

    **`.T`（未解決を含む）では空 dict を返す**——キーワードを1つも渡さないので、
    東証経路の呼び出しはシグネチャの見た目まで従来と同一になる。これは審査上の
    都合ではなく、「検証は解決済みの社にだけ課す」という意図を呼び出し側の形で
    表しておくためのもの（新しい引数が既定で全社に効き始める事故を構造的に防ぐ）。
    """
    ex = yahoo_expect_exchanges(suffix)
    if ex is None:
        return {}
    return {"expect_exchanges": ex, "expect_currency": YAHOO_EXPECT_CURRENCY}

# --- 価格スケールの突合（#466 / #620）------------------------------------------
# 2つの終値が「同じ値か」を判定するときの許容相対誤差。DB も外部 API も終値を丸めて
# 持つので、比が厳密に 1.0 になることはない。低位株ほど丸め幅の相対値が大きくなるため
# 株価に応じて広げる（#466 の実測: 株価 21円の E01300 は観測幅 3.5e-3）。
# **この判定は `collector_prices` の J-Quants catchup（#620）と
# `scripts/repair_splits_from_jquants`（#466）が共有する**——別々に持つと、
# 片方が「同じ」と見た行をもう片方が「段差」と読む。
REL_TOL_FLOOR = 2.0e-3   # 許容相対誤差の下限。株価が高いほどこちらが効く
ROUND_UNIT    = 1.0      # 丸め幅（円）。低位株では ROUND_UNIT / 株価 がそのまま許容誤差になる


def rounding_tolerance(a: float, b: float) -> float:
    """2つの終値を比べるときの許容相対誤差。低位株ほど大きく取る。"""
    base = min(abs(a), abs(b))
    if base <= 0:
        return REL_TOL_FLOOR
    return max(REL_TOL_FLOOR, ROUND_UNIT / base)


def force_utf8_stdout() -> None:
    """cp932 の Windows コンソールへリダイレクトすると非 ASCII は UnicodeEncodeError で
    **出力済みの内容ごとクラッシュ**する。日本語を出す CLI はここを通して UTF-8 へ倒す。

    **import 時ではなく `main()` からだけ呼ぶ。** モジュールレベルで `sys.stdout` を
    差し替えると pytest のキャプチャが `I/O operation on closed file` で壊れる
    （テストが CLI モジュールを import して純関数を直接叩くため）。

    写しを作らない（#623）。同じ4行が割れても**失敗としては現れず**、リダイレクト先が
    cp932 のときにだけ出力ごと落ちる形で出る。
    """
    if hasattr(sys.stdout, "buffer"):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")


def same_price_scale(a: float, b: float) -> bool:
    """2つの終値が同じスケールか（丸め差だけか）を返す。片方でも非正なら判定しない＝False。"""
    if a is None or b is None:
        return False
    a, b = float(a), float(b)
    if a <= 0 or b <= 0:
        return False
    return abs(a - b) <= rounding_tolerance(a, b) * max(a, b)

# --- 取引では起こりえない段差（#765）------------------------------------------
# Yahoo は TOB 後のスクイーズアウトの株式併合（例: 4,400,000株→1株）を split として登録し、
# 比率で調整した終値を返す（3,700 → 16,278,046,720・出来高0）。毎晩の gap-fill がそれを
# 検査なしで書き、上場廃止で系列が止まるので異常値が「最新株価」として固定された。
#
# **閾値は取引所の約束から導く**（観測値から逆算しない・ADR-0042 と同じ考え方）。東証の
# 制限値幅は最も低い帯（基準値段100円未満）でも30円、拡大時も通常の4倍までなので、
# **連続するセッション間の100倍は1円前後の超低位株を除いて取引では起こらない**。
# 下げ側は1日で1/100に届かない。上下対称にしてあるのは、100:1 以上の分割を Yahoo が遡及
# 調整した場合（DB の旧スケールとの段差）も「書かずに知らせる」側へ倒すため。
SCALE_BREAK_RATIO = 100.0


def is_scale_break(prev, cur, ratio: float = SCALE_BREAK_RATIO) -> bool:
    """2つの終値の比が `ratio` 倍以上（または 1/`ratio` 以下）か。片方でも欠損・非正なら False。

    割り算ではなく掛け算で比べる（`nightly` の SQL 走査と同じ形＝0 除算の分岐を持たない）。
    """
    if prev is None or cur is None:
        return False
    prev, cur = float(prev), float(cur)
    if prev <= 0 or cur <= 0:
        return False
    return cur >= ratio * prev or cur * ratio <= prev


def first_scale_break(points, ratio: float = SCALE_BREAK_RATIO) -> Optional[tuple]:
    """`[(日付, 終値)]`（日付昇順）を隣どうし比べ、最初の段差 `(d0, c0, d1, c1)` を返す。

    同じ日付が2つ並んでもよい（DB の基準点と Yahoo のバーを並べて比べる）。欠損・非正の
    終値は飛ばす＝その前後が隣どうしとして比べられる。
    """
    prev = None
    for d, c in points:
        if c is None or c <= 0:
            continue
        if prev is not None and is_scale_break(prev[1], c, ratio):
            return (prev[0], prev[1], d, c)
        prev = (d, c)
    return None


def merge_with_anchor(anchor: Optional[tuple], bars) -> list:
    """DB の基準点 `(日付, 終値)` と Yahoo のバー `[(日付, 終値)]` を日付順に並べる。

    同じ日付なら基準点を先に置く＝「DB の値 → 同じ日の Yahoo の値」が隣どうしになる。
    """
    points = [(d, 1, c) for d, c in bars]
    if anchor is not None:
        points.append((anchor[0], 0, anchor[1]))
    points.sort(key=lambda p: (p[0], p[1]))
    return [(d, c) for d, _, c in points]


def scale_keep_mask(anchor_close, closes, ratio: float = SCALE_BREAK_RATIO) -> list:
    """Yahoo の1社ぶんの終値（日付昇順）のうち、書いてよいバーを True で返す（#765）。

    - 基準（DB の直前値）があるとき: 基準から `ratio` 倍以上離れていないバーだけ残す。
      残したバーどうしに段差があれば全部捨てる（どちらの単位が正しいか決められない）。
    - 基準が無いとき（株価を1件も持たない社）: 応答の中に段差があれば全部捨てる。

    **社ごと全部捨てない**のは、捨てた社は最終日付が進まず、毎晩同じ直近数日を取り直して
    同じ理由で捨て続けるから。Yahoo が数日だけ比率倍を返した社（E02305 は 5/18〜5/21 だけ
    比率倍で 5/22 から正常）でも、J-Quants が追いつく約80日後まで株価が止まる。基準から
    離れたバーだけ捨てれば、併合の社は全バーが落ち、一時的な乱れの社は正常なバーで回復する。
    """
    n = len(closes)
    if anchor_close is not None and anchor_close > 0:
        keep = [c is not None and c > 0 and not is_scale_break(anchor_close, c, ratio)
                for c in closes]
        kept = [(i, c) for i, (c, k) in enumerate(zip(closes, keep)) if k]
        if first_scale_break(kept, ratio) is not None:
            return [False] * n
        return keep
    if first_scale_break(list(enumerate(closes)), ratio) is not None:
        return [False] * n
    return [c is not None and c > 0 for c in closes]

# --- 日本時間の基準（#474 / #476）----------------------------------------------
# GitHub Actions のランナーは UTC。日本市場・EDINET の「日付」は JST なので、
# 収集の日付境界は必ずこの tz で判定する（`date.today()` を直接使わない）。
JST = timezone(timedelta(hours=9))

# 判定を「ランナーの UTC 日付」から「閉場済みの最新 JST 営業日」へ移すための定数。
# 旧判定 `(today_utc - last_d).days <= 0` は、**その日のセッションがまだ無い時間帯・
# 非営業日には全社が対象**になる。JST 日曜 03:47 起動の run 31272807314 は、全社が
# 既に持つ金曜バーを 4,437社ぶん取り直して 2時間11分を使った。
# **大引けは 15:30**（2024-11-05 のクロージング・オークション導入で 15:00 から延伸）。
# ここに Yahoo が終値を確定させるまでの余裕を足す。定時実行が JST 17:17 に移り
# （#476）、この境界は「当日ぶんを取りに行くか」を実際に左右するようになった。
MARKET_CLOSE_JST         = dtime(16, 0)
# EDINET の提出受付終了（平日 9:00〜17:15）。これを過ぎた JST 日付は書類一覧が確定
# しているとみなしてスキャン範囲へ含める（#476）。締切間際の提出が一覧へ載るまでの
# ラグで取りこぼしても、差分収集が翌日同じ日付を再スキャンするので欠落にはならない。
EDINET_CUTOFF_JST        = dtime(17, 15)
# 取得する社は起点をこの日数ぶん手前へ倒し、直近セッションを取り直す。
# `record_prices_batch` は ON CONFLICT DO UPDATE なので、場中実行が書いた暫定終値が
# あっても確定値で上書きされる。**Yahoo は1社1リクエストのため追加コストはゼロ**
# （窓が広がるだけ・`fill_recent_stock_price_gap_yahoo` の docstring と同じ理屈）。
PRICE_REFRESH_TAIL_DAYS  = 3
# 基準セッションがこれ以上古く出たら判定を信用せず全社取得へ倒す。判定側の異常が
# 「誰も取りに行かない」（＝#415 の静かな鮮度死）へ倒れるのを防ぐ安全弁。
SESSION_SANITY_DAYS      = 5
# 上場廃止済み（`is_active=False`）で株価を1件も持たない社の再試行間隔（日・Issue #475）。
# 毎晩の gap-fill は「価格が無い社」を保持窓の先頭から取りに行くが、2026-08-21 の実測では
# 該当 454社が**全て `is_active=False`**＝Yahoo も返さない。毎晩 454リクエスト ≒ 13分を
# 捨てていることになる。**恒久除外にはしない**——`/equities/master` のエンバーゴで新規上場が
# 誤って delisted 判定された前例があり（#463）、除外すると復活も新規も永久に拾えなくなる。
# 曜日は edinet_code から決定的に散らす（同じ日に 454社が集中しないように）。
DELISTED_RETRY_INTERVAL_DAYS = 7
# 上の間隔を「株価履歴を持つ廃止社」にも掛ける閾値（日・Issue #556）。価格ゼロ社だけを
# 絞ったので、履歴を持つ廃止社は毎晩対象に残り、Yahoo は 404 を返し続けていた
# （2026-09-11 実測 263社＝毎晩の 4xx 約320件の大半）。**閾値は最終株価からの暦日**で、
# 生きている社は毎晩取るので 1〜3日にしかならない。#463 の誤 delisted（新規上場）も
# 当たり日に一度履歴を得れば翌晩から lag 1日に戻るので巻き込まない。該当 263社は全社が
# 60日超前で止まっており 8〜60日のどこに置いても同じ集合になるが、売買停止で一時的に
# 止まった社を巻き込みにくいよう余裕を持たせる。
DELISTED_STALE_DAYS = 30
                               # 実測：データ日は約8s、非営業日は約3s で応答。
                               # 無料プランの上限が約5リクエスト/60秒のため20s を確保して安全マージンを持たせる。
                               # データ日はダウンロードに~8秒かかるため追加待機ほぼゼロ。
                               # 祝日（即時400）の後は残り~7秒を補完スリープ。

# --- バッチ処理間隔（コミット/スリープ/進捗）。N 件ごとに処理を区切る。値は現状維持。---
PRICE_COMMIT_BATCH            = 200  # 株価レコード更新のコミット間隔
# financial_records の株価・バリュエーション列を一括更新する単位（#464）。
# 1件1 UPDATE だと往復レイテンシに比例し、GHA↔Supabase では 42,289件で143分かかっていた。
# 大きくするほど往復は減るが、1文の失敗で巻き戻る範囲も広がるためこの程度に留める。
BULK_UPDATE_CHUNK             = 2000

# --- 重い DB 文のタイムアウトと再試行（#470）------------------------------------
# Supabase の postgres ロール既定 statement_timeout=2min は、GHA↔Supabase から走る
# 株価 upsert（daily+weekly 再集約+trim の3文）と financial_records の一括 UPDATE には
# 足りない。2026-08-08 の夜間差分収集は catchup の upsert とこの一括 UPDATE の両方で
# 2min を踏み、後者で非ゼロ終了して nightly-scores チェーンごと止めた。
# `db_timeouts`（database.py）で**その文の実行中だけ**引き上げる。
HEAVY_STATEMENT_TIMEOUT       = "10min"
# 保存の再試行。同日の run では Supabase pooler の枯渇
# （FATAL ECHECKOUTTIMEOUT: unable to check out connection from the pool）も2回起きており、
# どちらも1バッチぶんの株価が**警告だけ出して静かに落ちていた**。プール枯渇は一過性なので、
# 間を空けて数回粘れば埋まる。
PRICE_BATCH_MAX_ATTEMPTS      = 3
PRICE_BATCH_RETRY_SLEEP       = 20   # 秒（試行ごとに倍化）
MASTER_COMMIT_BATCH          = 200  # 企業マスタ保存のコミット間隔
REPARSE_COMMIT_BATCH         = 100  # XBRL 再解析・CF 補完のコミット間隔
# XBRL 再解析で一度にメモリへ載せる gzip BLOB の件数（#507）。
# ピークメモリを書類数から切り離すための単位で、コミット間隔もこの境界に揃える
# （commit → expunge_all をチャンクの区切りで行う）。
REPARSE_FETCH_BATCH          = 100
MARKET_COMMIT_BATCH          = 50   # 市場データ（株価）更新のコミット間隔
COLLECT_COMMIT_BATCH         = 50   # 全件収集（財務）のコミット間隔
COLLECT_SLEEP_BATCH          = 100  # 全件収集で BATCH_PAUSE を挟む間隔
PROGRESS_LOG_BATCH           = 100  # 進捗ログ出力の間隔
PROGRESS_REPORT_BATCH        = 500  # 進捗コールバック報告の間隔
YAHOO_BACKFILL_PROGRESS_BATCH = 200 # Yahoo backfill の進捗報告間隔

# --- 週次株価の段差（分割の遡及調整もれ）検出・修復（#465）---
# 乖離は「ほぼ0」と「1%以上」に二分し、0.1〜1% の帯は実測でほぼ空。したがって閾値は
# 1% 前後ならどこに置いても同じ集合を拾う（＝「検知したい値」から逆算した数字ではない）。
PRICE_BREAK_THRESHOLD    = 0.01
PRICE_BREAK_PROBE_MONTHS = 24    # 契約窓内で突合する月数（月あたり1営業日 × JQUANTS_RATE_SLEEP）
# 検出がこれを超えたら書かずに中止する安全弁。想定は全体の1〜2%（40〜70社）で、大きく
# 超えるのは「段差が広がった」ではなく突合側の前提（コード対応・窓・API仕様）が壊れた
# 疑いが濃い。その状態で全銘柄を上書きするほうが危ない。
PRICE_BREAK_MAX_REPAIR   = 300
# 夜間に「未調整の分割・併合」を探すときの突合日の数（#1253・`_pick_probe_dates` は契約窓の全体から
# 等間隔に選ぶ＝ 3 なら窓の両端と中央）。窓より後に起きた企業イベントは窓の中のどの日でも同じ比で
# ずれる（J-Quants は窓の中の AdjC を遡及調整済みで返す）ので、3 日で足りる。24 日（約 8 分）を毎晩は
# 回さない＝ 3 日で約 1 分（2026-11-16 の実走: 5 社がずれ、2 社が分割の比にそろった）。
NIGHTLY_PRICE_BREAK_PROBE_MONTHS = 3
# Yahoo のマクロ系列で「1〜2 日だけ跳んで戻る」値を書かない（#1283）。Yahoo は 1306.T（TOPIX の代理）の
# 2026-03-30・31 を前後の約 1/10 で返す（出来高も約 10 倍＝分割の取り違えの形）。毎晩 5 年ぶんを
# 取り直して上書きするので、DB の行を消すだけでは翌晩に戻る。判定は「続く日数が MAX_RUN 以下」かつ
# 「前後の日の両方に対して RATIO 倍以上か 1/RATIO 以下」かつ「前後の日どうしが NEIGHBOR_TOL 倍以内」。
# 本物の急変は戻らないので弾かない。緩める（例: 30%）と為替・金利の本物の急変まで弾くので厳しい側に置く。
MACRO_SPIKE_RATIO = 5.0
MACRO_SPIKE_MAX_RUN = 2
MACRO_SPIKE_NEIGHBOR_TOL = 1.25
# 公式との比が分割の比にそろっていても、確かめたうえで直さないと決めた社（#1253）。夜間の警告から
# 除き、除いた数はログに出す。{edinet_code: 理由}。理由の無い登録は置かない。
# DB が正しいと決めた公式イベント（`corporate_actions.WITHHELD_OFFICIAL_ADJUSTMENTS`）はここへ書き写さない
# （そちらは夜間の検知が直接読む）。
PRICE_BREAK_ACCEPTED: dict[str, str] = {
    "E32779": "ロードスターキャピタル: 公式イベントが無いのに公式 AdjC と 5/6 ずれる＝分割の未反映では"
              "ない別の原因（scripts/repair_splits_from_jquants.py の docstring・#466 の残り）",
}

# 札証・福証だけに上場する社（`companies.yahoo_suffix` のある社）の、戻らない段差の検知（#1441）。
# J-Quants は東証の銘柄しか返さないので、この社の分割・併合は上の公式との突合に出ない。
# 前の取引日との終値の比が 1.4 倍以上か 1/1.4 以下で、3 本以内に段差の半分以上を戻さないものを出す。
# **定番の分割比との照合はしない**——比の表に 1:6・1:7 が無くて見逃し、1.5〜5 倍の間は比どうしが近くて
# 条件として効かない。しきい値は 1.5 倍の分割に当日の値動きが乗っても届く値（2026-12-14 の実測: 37 社の
# 日次 4,514 行で、1.2 倍まで下げても該当は本物の分割 9027 の 1 件だけ）。
LOCAL_STEP_RATIO       = 1.4
LOCAL_STEP_RETURN_BARS = 3
# 会社の発表で確かめて「分割・併合ではない」と決めた段差。{(edinet_code, 段差の後の日付): 理由}。理由の無い
# 登録は置かない。会社だけを鍵にしない（同じ社の次の本物の分割まで黙る）。
LOCAL_STEP_ACCEPTED: dict[tuple[str, str], str] = {}

# Supabase Free プランの DB 容量制約(500MB)で xbrl_raw_documents (TOAST 880MB)
# を持てないため、デフォルトで保存をスキップ。再解析が必要な場合のみ
# SKIP_XBRL_RAW=false にすると保存される
SKIP_XBRL_RAW = os.environ.get("SKIP_XBRL_RAW", "true").lower() == "true"


# --- J-Quants のステータスコード解釈（2026-08-08 実測・#462）-------------------
# **403 はカバレッジ境界を意味しない**。契約が有効な状態で窓の外側を叩くと 400 が返り、
# ボディに `Your subscription covers the following dates: A ~ B` が載る（過去側・エンバーゴ
# 側の両端で同一）。403 は下記3種のいずれかで、**どれも日付を変えても直らない**。
# #412 / #425 が「403＝カバー範囲外」と読んだ観測は、実際には契約失効（#461）だった。
JQUANTS_NO_SUBSCRIPTION_MARK = "no active subscription"          # 契約が有効でない
JQUANTS_PLAN_RESTRICTED_MARK = "not available on your subscription"  # プラン対象外の API
JQUANTS_ENDPOINT_MISSING_MARK = "requested endpoint does not exist"  # v2 に存在しない URL
# 400 のボディに載るカバレッジ窓の文言（`Your subscription covers the following dates: ...`）
JQUANTS_COVERAGE_MARK = "subscription covers the following dates"

# 連続でこの日数だけ 403 が続いたら以降の日付を叩かない（#461）。403 は上記3種のいずれかで
# 日付非依存＝続けても全日 403 になり、窓の長さ × JQUANTS_RATE_SLEEP をまるごと捨てる
# （実測: 730日窓＝523営業日 × 20秒 = 174分を空振りに使い full-pipeline finalize が
# timeout した・run 31126473273）。
JQUANTS_MAX_CONSECUTIVE_FORBIDDEN = 10

_JQUANTS_COVERAGE_RE = re.compile(
    r"covers the following dates:\s*(\d{4}-\d{2}-\d{2})\s*~\s*(\d{4}-\d{2}-\d{2})"
)


def classify_jquants_forbidden(body: str) -> str:
    """403 のボディから理由を分類する（#462）。

    戻り値: "no_subscription" / "plan_restricted" / "endpoint_missing" / "unknown"。
    いずれも「同じリクエストを別の日付で投げても直らない」点が共通するため、呼び出し側は
    理由によらず打ち切ってよい。分類はログの文言と対処（契約を見るのか URL を直すのか）を
    分けるために持つ——**ステータスコードだけ見て理由を推測すると、プラン制約と URL 誤りが
    同じ記述に潰れる**（#425 の `listed/info` がまさにそれだった）。
    """
    low = (body or "").lower()
    if JQUANTS_NO_SUBSCRIPTION_MARK in low:
        return "no_subscription"
    if JQUANTS_PLAN_RESTRICTED_MARK in low:
        return "plan_restricted"
    if JQUANTS_ENDPOINT_MISSING_MARK in low:
        return "endpoint_missing"
    return "unknown"


def parse_jquants_coverage(body: str) -> tuple:
    """400 のボディからカバレッジ窓 (from, to) を ISO 文字列で返す（#462）。

    窓の文言が無ければ (None, None)＝非営業日など通常の空レスポンス。
    """
    m = _JQUANTS_COVERAGE_RE.search(body or "")
    return (m.group(1), m.group(2)) if m else (None, None)


def is_common_stock_code(code: str) -> bool:
    """J-Quants の5桁 `Code` が普通株か（#465）。

    5桁コードは「証券コード4桁＋種類1桁」で、末尾 `0` が普通株、それ以外は優先株・
    優先出資証券などの別クラス。収集側は `code[:4]` で `sec_code` に落とすため、
    同一企業に複数クラスがあると 1 つの `edinet_code` に複数行が対応する。
    **到着順の先着勝ちで潰してはいけない**——レスポンス順が変われば別クラスの終値が
    普通株の枠に入る（実測で先頭4桁が重複するのは 9434 / 5076 / 2593）。
    """
    s = str(code)
    return len(s) == 5 and s.endswith("0")


class EdinetAccessError(Exception):
    """EDINET が構造的に応答しない＝日付を変えても直らない状態（#577）。

    **「その日の提出がゼロ」と「取得に失敗した」を型で分ける**ために要る。旧実装は失敗を
    `except Exception` で握って `[]` を返しており、呼び出し側から両者を区別する手段が無かった。
    その結果 2026-08-29 のホスト移設（301）では 892/892 の失敗が「提出ゼロの日が892日続いた」に
    化け、`exit=0` ／ `OK pipeline` ／ watchdog `[鮮度] OK` のまま2晩気づかれなかった。

    「走らなかったこと」の検知（#515・ADR-0042）はこれを拾わない——**走ってはいる**からである。
    """

    def __init__(self, reason: str, consecutive: int = 0):
        super().__init__(f"{reason}（連続 {consecutive} 回）" if consecutive else reason)
        self.reason = reason
        self.consecutive = consecutive


class JQuantsAccessError(Exception):
    """J-Quants が 403 を返した＝そのリクエスト自体が許可されていない（#412 → #461 → #462）。

    `reason` は `classify_jquants_forbidden` の3分類＋"unknown"。**カバレッジ境界はここに
    来ない**（境界は 400・`JQuantsOutOfCoverage`）。旧名 `JQuantsCoverageError` は
    「境界の欠測」を含意していたが、その集合は実測上存在しなかった。

    `no_subscription`: 契約失効のときだけ True（#461）。失効を他の 403 と同じ警告へ潰すと
    平常運転と区別がつかない——実際 2026-08-07 まで、全日 403 のログは「エンバーゴ内の窓なら
    正常」と読める文言のまま毎晩流れていた。
    """

    def __init__(self, date_str: str, reason: str = "unknown", message: str = ""):
        super().__init__(f"{date_str} ({reason})")
        self.date_str = date_str
        self.reason = reason
        self.message = message

    @property
    def no_subscription(self) -> bool:
        return self.reason == "no_subscription"


class JQuantsOutOfCoverage(Exception):
    """400 かつボディにカバレッジ窓の文言があった＝契約窓の外側の日付（#462）。

    非営業日の 400 と**必ず区別する**。同一視すると、無料プランのエンバーゴ（直近約12週）に
    かかる約60営業日が「祝日」と同じログで消え、1日あたり JQUANTS_RATE_SLEEP を払い続けて
    いることに気づけない。`cover_from`/`cover_to` は以降の日付ループを窓でクリップするのに使う。
    """

    def __init__(self, date_str: str, cover_from: Optional[str] = None,
                 cover_to: Optional[str] = None):
        super().__init__(f"{date_str} (covers {cover_from} ~ {cover_to})")
        self.date_str = date_str
        self.cover_from = cover_from
        self.cover_to = cover_to


class JQuantsRateLimited(Exception):
    """429（レート制限）が、90秒待った再試行でも返った＝**取れなかった**（「0件だった」ではない）。

    以前は `[]` を返しており、呼び手は株価なら「非営業日」、開示なら「開示なし」と記録していた。
    会社予想は「最後に入った日」から再開するので、そう読んだ日は二度と取りに行かない。
    `label` は落ちた日付か銘柄コード。
    """

    def __init__(self, label: str):
        super().__init__(f"{label}: 90秒待って再試行しても 429（レート制限）")
        self.label = label


async def fetch_jquants_pages(session, api_key: str, endpoint: str, params: dict, *,
                              label: str) -> list:
    """J-Quants v2 の1リクエスト分を、全ページぶんの行のリストで返す（**この処理の唯一の源**）。

    認証は `x-api-key` ヘッダー、行は応答の "data"、続きは "pagination_key"。`label`（日付か銘柄コード）は
    ログと例外に出す名前。**空リストは「該当する行が無い」だけを意味する**。取れなかったときは必ず送出する:

      - 400 / 404: 非営業日・該当なしは空。ボディにカバレッジ窓の文言があれば契約窓の外側（過去側・
        エンバーゴ側の両端）→ `JQuantsOutOfCoverage`。**同一視しない**（#462）: 窓外を祝日扱いにすると、
        エンバーゴにかかる約60営業日が 1日20秒を払いながらログ上は祝日と区別できずに消える
      - 403: 契約失効／プラン対象外／URL 不在 → `JQuantsAccessError`。区別はボディの文言でしかできず、
        どれも日付非依存なので呼び手は打ち切ってよい（#412・#461・#462）
      - 429: 90秒待って1回だけ再試行し、それでも 429 なら `JQuantsRateLimited`。指数バックオフは
        429 のリトライがクォータを浪費するため使わない（60秒の窓が確実にリセットされる余裕だけ待つ）。
        途中のページまで取れていても返さない＝欠けた日を「揃った日」と読ませない
    """
    headers = {"x-api-key": api_key}
    rows: list = []
    query = dict(params)
    while True:
        r = await session.get(endpoint, headers=headers, params=query, timeout=30)
        if r.status_code == 429:
            log.warning(f"J-Quants 429: {label} → 90秒後に再試行")
            await asyncio.sleep(90)
            r = await session.get(endpoint, headers=headers, params=query, timeout=30)
            if r.status_code == 429:
                log.error(f"J-Quants 429: {label} → 再試行も429、取得できず")
                raise JQuantsRateLimited(label)
        if r.status_code == 403:
            body = r.text or ""
            raise JQuantsAccessError(
                label, reason=classify_jquants_forbidden(body), message=body[:200])
        if r.status_code in (400, 404):
            cover_from, cover_to = parse_jquants_coverage(r.text or "")
            if cover_from:
                raise JQuantsOutOfCoverage(label, cover_from, cover_to)
            break
        r.raise_for_status()
        data = r.json()
        rows.extend(data.get("data", []))
        if not data.get("pagination_key"):
            break
        query["pagination_key"] = data["pagination_key"]
        await asyncio.sleep(JQUANTS_RATE_SLEEP)  # ページ間もレート制限を考慮
    return rows


class JpxIndustryError(Exception):
    """JPX 業種マスタを取得・解釈できなかった＝業種が前進しない状態（#632）。

    `EdinetAccessError` と同じ役どころ＝**「変化が無かった」と「取れなかった」を型で分ける**。
    旧実装は `except Exception` で握って `(0, 0)` を返しており、両者を区別する手段が無かった。
    その結果 2026-09-03 の拡張子変更（`data_j.xls` → `.xlsx`）は 6晩連続の 404 になったのに、
    夜間バッチは `exit=0`・watchdog も `*_last_run` が入るので `[鮮度] OK` のまま通った。

    「走らなかったこと」の検知（#515・ADR-0042）はこれを拾わない——**走ってはいる**からで、
    現すのは `batch_freshness.PRODUCERS`（成果物が前進したか）の側になる。
    """


class JpxListingSnapshotError(Exception):
    """data_j から上場銘柄一覧の月次断面を作れない（見出しの欠落・健全性の外れ・#1004）。

    **業種の更新は止めない**——呼び出し側（`update_industry_from_jpx`）は WARNING にとどめ、
    断面が前進しないことを `batch_freshness.PRODUCERS` が現す（#632 と同じ扱い）。
    """


class EdinetCodelistError(Exception):
    """EDINET コードリストを取得・解釈できなかった＝業種の空欄補完が前進しない状態（#784）。

    `JpxIndustryError` と同じ役どころ＝**「埋める社が無かった」と「取れなかった」を型で分ける**。
    既に埋めた業種は残り続けるので、止まっても画面は壊れない——止まっている間に上場した地方単独
    上場の社だけが業種別回帰から静かに漏れる。現すのは `batch_freshness.PRODUCERS` の足跡。
    """
