"""企業イベント台帳 — 株数や株価の基準を変える企業イベントの知識を1か所に置く（#746・ADR-0062）。

「どの社のどの日に、1株あたりの基準が変わるイベント（分割・併合・スピンオフ・新株予約権の
無償割当など）があったか」は、次の読み手が共有する1つの知識である。

- 分割補正係数 F の表（`split_adjustment_factors`・`financial_metrics` VIEW が当てる・ADR-0055）
- TTM 行の合成（材料の間の分割を弾く・TTM 行自身の F・ADR-0051）
- J-Quants catchup の価格行の選別（スピンオフの権利落ち前を書かない・#651）
- 株価修復（`scripts/repair_splits_from_jquants.py`・スピンオフ換算と保留の窓・#568／#652）
- 測定（`scripts/measure_split_valuation_bias.py`・`scripts/measure_split_leak.py`）

以前はこの知識が約8つの module に散っていて、本番（`collector_prices`・`ttm_composite`）が
測定用スクリプトを import していた。読み手ごとに入力を組み立てるので、登録表を読む読み手と
読まない読み手が生まれていた（#739 保留の窓・#740 スピンオフ）。

## 使い方

F や分割窓を得る道は2つだけにする。

- 本番: `build_ledger(db)` ——入力（通期行・公式 `AdjFactor`・その受信区間・週次株価の系列）を
  **台帳が自分で読む**（catchup が残した `C ÷ AdjC` も・#1357）。パイプラインは一晩に1回だけ作り、F の表の書き込み
  （`rebuild_split_adjustment_factors(db, ledger=...)`）と TTM 合成
  （`ttm_composite.rebuild_ttm_financial_records(db, ledger=...)`）へ同じものを渡す。
- テスト: `compute_ledger(rows, official=..., coverage=..., series=..., pending=...)` ——DB に触らない。
  入力は**すべてキーワードで必須**にしてある（1つ渡し忘れても検出はもっともらしい結果を返す）。

**公式イベントは台帳が1回だけ読み、F の検出と TTM の窓の両方に同じ値を使う。** 公式イベントの
見え方を変えるときは `compute_ledger` の1か所を変えれば両方に効く——保留の窓（#652）に入る
公式イベントは、そこで外してから両方へ渡す（#739）。登録表のスピンオフ（#568）も同じ1か所で
F の寄与イベントに足し、TTM の窓にも同じイベントを渡す（#740）。

## 歪みの向きは列によって逆になる

分割 1:F が年 Y に起きたとき、年 y < Y の行は:

    per        = (生株価 / F) / eps          -> 真値へは × F   （過小＝割安に見える）
    pbr        = (生株価 / F) / bps          -> 真値へは × F   （過小＝割安に見える）
    market_cap = (生株価 / F) * 旧株数       -> 真値へは × F   （過小）
    div_yield  = dps / (生株価 / F)          -> 真値へは / F   （過大＝高利回りに見える）
    nc_ratio   = net_cash / market_cap       -> 真値へは / F   （過大）

累積倍率は「その行**より後**に起きた全イベントの積」。`e.year > y` であって `>=` ではない
（分割当年の行は既に新基準なので歪まない）。逆分割は F < 1 となり向きが反転するが同じ式で扱う。
向きの唯一の源は `COLUMN_DIRECTION`。

**例外は期末後分割の年の行**（#753・ADR-0055 決定4-11）。第2経路のイベントの年 Y の行は、1株指標
（`pl_eps` / `bs_bps`）が分割後の基準に書き直されているのに、期末の発行済株式数（と多くの社で1株配当）は
分割前のまま残る＝per / pbr は揃うが market_cap は 1/F、div_yield と nc_ratio は F 倍に出る。この遅れは
F に混ぜず（`>=` にすると per / pbr まで壊す）、別の係数 `shares_lag` / `dps_lag` としてその行にだけ持つ
（`basis_lags`）。どの列がどの遅れを使うかの唯一の源は `BASIS_LAG_COLUMN`。

## 分割比をどこから取るか

**全件は DB 内在の2列だけで復元する**: `issued_shares`（期末発行済株式総数）の年次比と、
`bs_bps` の逆比が同じ倍率で一致すること。両者は XBRL の別タグ＝独立した書き手なので、
両方が同じ比で逆向きに動くことが交差検証になる。`period_type='annual'` の全行で
`issued_shares` は非 NULL なので、J-Quants 契約窓（2年）の外も遡れる。

ただしこれは「株数と1株純資産が両方動いた」という**必要条件**しか見ていないので、
`scripts/measure_split_valuation_bias.py verify-sample` で公式 `AdjFactor` とサンプル突合して
一致率を出す（陰性対照つき）。

**期末後分割のために第2経路がある**（#656・#751）。期末日の後・決算書の提出前に効力が生じた分割は、
会計基準によりその期の EPS / BPS が分割後の株数で書き直されるが、期末の発行済株式数と 1 株配当は
分割前のまま残る——株数は 1 年遅れて動く。`bs_bps` の年次比を候補ゲートに、`pl_eps` の比を
交差検証にする。株数と1株指標が同じ年に動く前提を外した経路で、既定は `DEFAULT_BPS_PATH`。

**第2経路の交差検証には整合度照合もある**（#751）。`pl_eps` の比は利益の伸びと打ち消し合うと分割比に
届かない（実測 E02086: bps 比 1.631 に対し eps 比 1.200）。そこで分割では動かない純資産総額から
「決算書が前提にしている株数」を逆算し、発行済株式数との比の年次変化（`consistency_ratio`）でも
存在を認める。倍率の出どころにはせず、倍率と一致することを採る条件にする。既定は
`DEFAULT_CONSISTENCY_CROSSCHECK`。2 年続けて期末後に分割した社では、前の年の分割に株数が追いついた分を
除いてから比べる（#1447・ADR-0055 決定4-17）。

**第2経路の倍率は候補ゲートから取らず、翌年の `issued_shares` 比から取る**（#659）。
`bs_bps` は分割以外（内部留保・評価差額）でも増えるので年次比は `F / (1 + g)` になり、
「分割があった」は言えても「何倍か」を決められない（実測の一致率 0.367）。倍率だけを
独立な第3の信号＝1年遅れの株数比へ移し、その信号が無い年は**採らない**。

**第1経路には純資産総額のチェックがある**（#657・既定 `DEFAULT_EQUITY_TOL`）。株数と同じ向きに
`bs_total_equity` が許容を超えて動いたら増資と読んで採らない。ただし `bs_bps ≈ 純資産 / 株数`
が成り立つ社では bps の交差検証と同じものを見ているので、**落とせるのは両者が食い違う社だけ**
で、深い割引の増資（純資産がほとんど増えない）は分離できない。

**上場廃止をまたいで別の実体の行が隣り合うペアは、どちらの経路でも比べない**（#672）。
同じ EDINET コードのまま上場廃止→再上場した社（実測 E05714）は、欠損年をまたいで旧社と新社の行が
ペアになり、株数と `bs_bps` がたまたま逆向きに動くと交差検証を通る。判定は週次株価に1年以上の
空白（系列の開始が遅い、または途中で途切れる）がペアの期間の中にあるかで行う（`listing_gap_in_pair`）。

**例外は登録表のスピンオフだけ**（#740）。株式分配型スピンオフは発行済株式数を変えないので、2列からは
原理的に復元できない。登録表（`SPINOFF_ADJUSTMENTS`）の権利落ち日と係数から、期末が権利落ち日より前の
年へ 1/係数 を掛ける（`_registered_spinoff_events`）。

**最新の通期より後の分割は、検出器には原理的に見えない**（#1357・決定4-14）。検出器は通期の行どうしを比べるので、
分割の後の行がまだ無い社には比べる相手が無く、次の本決算まで F が入らない。そこだけは公式の調整の積
（期日つきの `AdjFactor` × catchup が残した `C ÷ AdjC`）を倍率にして、最新の通期の翌年のイベントとして足す
（`_post_period_events`・既定は `DEFAULT_POST_PERIOD`）。足すのは、DB の株価が公式と同じ単位で、最新の通期の
1 株指標が分割前の基準のままの社だけ。**公式が行を返さない社**（札証・福証だけに上場・`REGISTERED_SPLITS`）の
分割は、会社の発表で確かめて登録したものを公式と同じ形で渡す（#1254）。

## 構成

登録表 → 検出器（純関数）→ 台帳（純関数）→ I/O の順に並べる。**I/O より上は database /
collector_prices / httpx / scripts をトップレベルで import しない**（テストで固定）——DB 無しで
回せることと、本番が測定用スクリプトへ依存しないことの両方を守るため。
"""
from __future__ import annotations

import logging
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from itertools import combinations
from typing import Iterable, Mapping, NamedTuple, Optional, Sequence

log = logging.getLogger("collector")


# ── 登録表（公式 AdjFactor が持たない／当ててはいけない企業イベント）────────────

# --- 公式 AdjFactor が持たない企業イベント（#568）--------------------------------
# **J-Quants の `AdjC` は株式分配型スピンオフ（子会社株の現物配当）を遡及調整しない。**
# Yahoo（= DB）は権利落ち日より前の全期間へ
#     (権利付最終日の終値 − 分配株式の初値) / 権利付最終日の終値
# を掛ける。両者はどちらも「調整済み」だが中身が違い、権利落ち日を境に
# 公式 / DB が 1.0 から離れる（**公式 > DB の向き**＝分割の取り残しとは逆）。
#
# 週次リターンを入力に持つ M-1 / M-2 / M-6 には DB 側が正しい——受け取った子会社株の価値が
# 連続性として残る。**DB を公式へ寄せてはいけない**（権利落ち日に偽の暴落を作る）。
# 突合では逆に、公式値へこの係数を掛けて DB のスケールへ換算してから比べる。
#
# 登録は「社を除外する」ではなく「換算して比べる」。DB の値が変われば（Yahoo が調整を
# やめる・未調整値で取り直す等）再び段差として検出される（ADR-0053 の「名簿」にしない）。
# 係数は丸めた小数を書き写さず、根拠の2つの値から式で持つ。
#
# 収集経路（J-Quants）はこの表を**書き込みを止める向きにだけ**使う（#651・`before_spinoff_ex_date`）。
# 係数を掛けて書かないのは、登録の誤りを本番の株価へ入れないため——止める向きなら、誤登録で
# 起きるのは「公式値で上書きされない行が残る」ことだけで、値そのものは壊れない。
#
# **台帳はこの表を分割補正係数 F の寄与イベントにも使う**（#740・ADR-0055 決定4-9）。DB の株価は
# 権利落ち日より前へ係数を掛けてあるのに、当時の `pl_eps` / `bs_bps` は子会社込みのまま＝分割と同型の
# バリュエーション基準の不一致で、株数が動かないので検出器には原理的に見えない。**こちらは止める向き
# ではない**——誤登録（日付・係数の誤り）は、その社の過去行の per / pbr を VIEW でそのまま動かす。
# 歯止めは、係数を丸めた小数ではなく根拠の2値から式で持つことと、F に入れた一覧を毎晩ログへ出すこと
# （「分割補正係数: 登録表のスピンオフ N 件を F に入れた」）。
#
# {edinet_code: ((権利落ち日, 係数, 根拠), ...)}
SPINOFF_ADJUSTMENTS: dict = {
    # メルコHD（現バッファロー・6676）→ シマダヤ（250A）を 1:1 で分配。権利付最終日 2024-09-26
    # 終値 3820円・権利落ち 2024-09-27・効力／上場 2024-10-01・シマダヤ初値 1760円。
    # 係数の逆数 1.854369 は #466 で実測した公式 / DB 比と一致する。
    "E02086": (("2024-09-27", (3820.0 - 1760.0) / 3820.0,
                "シマダヤ(250A) 株式分配型スピンオフ・効力 2024-10-01・#568"),),
}


def spinoff_factor(edinet_code: str, trade_date: str) -> float:
    """公式 `AdjC` に掛けると DB（Yahoo）のスケールになる係数。登録が無ければ 1.0。

    `trade_date` は "YYYY-MM-DD"。権利落ち日**より前**の日にだけ掛かる（当日以降は 1.0）。
    同じ社に複数あれば積をとる。
    """
    f = 1.0
    for ex_date, factor, _ in SPINOFF_ADJUSTMENTS.get(edinet_code, ()):
        if str(trade_date)[:10] < ex_date:
            f *= factor
    return f


def before_spinoff_ex_date(edinet_code: str, trade_date: str) -> bool:
    """登録済みスピンオフの権利落ち日**より前**の日付か（#651）。登録が無ければ False。

    この日付の公式 `AdjC` はスピンオフを調整しておらず `AdjC == C` のままなので、#620 の
    「`AdjC != C` を書かない」選別を素通りする。一方 DB（Yahoo）は係数を掛けたスケールで
    持つ＝書けば同じ列に2つのスケールが入る。J-Quants の取得経路はこの行を書かない。
    """
    d = str(trade_date)[:10]
    return any(d < ex_date for ex_date, _, _ in SPINOFF_ADJUSTMENTS.get(edinet_code, ()))


# --- 公式 AdjFactor だけが当て、DB へ当ててはいけない調整（#652）-------------------
# スピンオフ（上の表）の**逆向き**: 公式は調整するが、DB（= Yahoo = 実際の約定値）は調整しない
# のが正しい企業イベント。実例は新株予約権の無償割当（買収防衛策）で、公式 `AdjC` は権利落ち日
# より前の全期間へ「全員が行使した場合」の理論係数を機械的に掛けるが、差別的行使条件と取得条項が
# 付いた予約権は市場がほとんど織り込まない（#652 の観測: E34165 は理論上の権利落ちで約 −33% の
# はずが、公式の段差が現れた前後の実際の終値は −3.5%。Yahoo も split として持たず DB と全期間一致）。
# 公式へ寄せると、実際の取引に無い跳ねが週次リターン（M-1 / M-2 / M-6 の入力）に入る。
#
# **登録は換算ではなく書き込みの停止**（`repair_splits_from_jquants.judge_company`）。スピンオフの
# ように公式値を DB のスケールへ換算するには正確な権利落ち日が要るが、この種のイベントは日程が
# 変わりやすく（延期・差止め）、日付を誤って換算すると残った段差を公式イベントが「説明」して
# **誤った係数が書き込まれる**。止める向きなら、誤登録で起きるのは「書かない」ことだけ。
#
# **台帳も同じ登録を読む**（#739）。`compute_ledger` は窓に入る公式イベントを F の検出と TTM の
# 分割窓の両方から外す——DB の株価が遡及調整されていなければ、1株指標との基準の不一致も起きて
# おらず、F を掛ける理由が無い。以前は修復スクリプトだけがこの表を読み、TTM は公式イベントを素通しで
# 窓にしていたので、イベントが catchup の取得範囲に届いた晩から同社の過去の TTM 行に F が付くはずだった。
#
# **鍵は社ではなく「社＋日付の窓」**（ADR-0053 の採らなかった案C「社の名簿」にしない）。窓の外で
# 起きた公式イベントは今までどおり判定される。窓は日程の不確かさを吸収するために広く取る——
# 広いほど書かない側に倒れ、窓の中の本物の分割も止まるが、レポートに理由付きで出るので黙らない。
# 理論係数は照合に使わない（窓の中の公式イベントはすべて止める）。人が見比べるための根拠。
#
# {edinet_code: ((窓の始まり, 窓の終わり, 理論係数, 根拠), ...)}。窓は両端を含む "YYYY-MM-DD"。
WITHHELD_OFFICIAL_ADJUSTMENTS: dict = {
    # SAAFHD（1447）第1回A新株予約権: 1株につき1個を無償割当・1個あたり目的株式 0.5株・
    # 行使価額 1円・行使期間 2026-11-01〜2027-01-31・対抗措置の行使条件と取得条項付き
    # （適時開示 2026-08-03）。基準日は 9/14 説と 9/24 説があり一次資料で未確認、株主による
    # 差止めの仮処分申立てもある（2026-09-14 に結果の開示）。理論係数は全員行使時の 1 / (1 + 0.5)。
    # 見直すのは #652 の (a) 防衛策の撤回 か (b) 行使による株式交付 のどちらかが来たとき。
    "E34165": (("2026-09-01", "2026-12-31", 1.0 / (1.0 + 0.5),
                "SAAFHD(1447) 新株予約権無償割当（買収防衛策）・DB（実約定値）が正・日程未確認・#652"),),
    # 地域新聞社（2164）: 買収への対応方針に基づく新株予約権の無償割当（適時開示 2026-07-14・
    # 基準日 2026-08-10・1株につき1個）。公式は 2026-08-07 に AdjFactor 0.668663 を当てるが、
    # 実際の終値は 8/6 の 167円 → 8/7 の 154円（−7.8%・理論どおりなら約 −33%）で、Yahoo も
    # split として持たず DB と全期間一致（#1254・2026-11-19 に確認）。行使価額・目的株式数は一次資料で
    # 未確認のため、理論係数は公式 AdjFactor をそのまま置く。2025-10-30・2026-06-24 の公式イベントは
    # DB と既に一致しているので窓に入れない。
    "E05716": (("2026-07-14", "2026-12-31", 0.668663,
                "地域新聞社(2164) 新株予約権無償割当（買収防衛策）・DB（実約定値）が正・条件未確認・#1254"),),
}


# --- 公式が行を返さない社の分割（#1254）-------------------------------------------
# J-Quants は東証の銘柄しか返さない。札証・福証だけに上場する社（`companies.yahoo_suffix` が `.S` / `.F`）には
# `AdjFactor` も `C ÷ AdjC` も来ないので、最新の通期より後の分割（決定 4-14）が F に入らず、夜間の段差の検知
# （公式との突合）にも出ない。Yahoo が分割を持っていなければ株価も直らない（実例 9027: 2026-09-28 の 5,490 円 →
# 9-29 の 1,345 円がそのまま残り、per / pbr が 4 分の 1 に見えて買い候補の上位へ上がった）。
#
# 登録した分割は、台帳の入力を読むときに公式イベントへ足す（`_with_registered_splits`）＝F・TTM の窓・検出器が
# 公式と同じ 1 か所の値を見る。**足すのは、DB の株価が分割後の単位へ直っているときだけ**（週次の前後の比で見る）。
# 直っていなければ入れずに毎晩警告する——株価が未調整のまま F だけが入ると、釣り合っていた過去の行が壊れる。
# 株価を直すのは `python -m scripts.repair_registered_splits`（Yahoo の取り直しでは直らない）。
#
# **登録は会社の発表で比と日付を確かめてから**。株価の段差だけでは本物の暴落と見分けられない。J-Quants が行を
# 返す社は登録しない（登録しても使わず警告する）。次の本決算が入れば検出器が同じ分割を見つけ、この登録は F に
# 効かなくなるが、TTM の窓と株価の修復の根拠なので消さない。
#
# {edinet_code: ((権利落ち日, AdjFactor の向きの係数＝過去の株価に掛ける数, 根拠), ...)}（日付順）
REGISTERED_SPLITS: dict = {
    # ロジネットジャパン（9027・札証単独）: 1 株を 4 株へ分割。基準日 2026-09-30・効力 2026-10-01（適時開示
    # 2026-09-15）。権利落ち 2026-09-29 は、基準日の 1 営業日前で、終値の段差（5,490 → 1,345 円）の日とも合う。
    # 1 株利益から逆算した株数も 2026-03 期の約 509 万株から 2026-09 中間期の約 1,964 万株へ動いている。
    "E04232": (("2026-09-29", 1.0 / 4.0,
                "ロジネットジャパン(9027) 1:4 株式分割・効力 2026-10-01・適時開示 2026-09-15・#1254"),),
    # フロンティア（4250・福証単独）: 1 株を 2 株へ分割。基準日 2025-11-30（日曜）・効力 2025-12-01（2025-10-15
    # 発表）。権利落ち 2025-11-27 は Yahoo の split イベント（2:1）の日とも合う。株数も 2025-11 期の通期 694,600 株 →
    # 2026-05 の半期 1,389,200 株。株価の段差は権利落ち日より早い（下の REGISTERED_SPLIT_PRICE_STEPS・#1451）。
    "E34221": (("2025-11-27", 1.0 / 2.0,
                "フロンティア(4250) 1:2 株式分割・基準日 2025-11-30・効力 2025-12-01・2025-10-15 発表・#1451"),),
}

# 登録した分割のうち、**DB の株価の単位が権利落ち日と違う日に変わっている**もの（#1451）。
# {(edinet_code, 権利落ち日): (単位が変わる日＝その日から分割後の単位, 根拠)}
#
# Yahoo は分割の権利落ち日より前の数日だけを調整して返すことがある（実例 4250: split イベントは 2025-11-27 なのに、
# 終値は 11-19 の 1,310 円 → 11-20 の 655 円で半分になり、adjclose も同じ値）。権利落ち日の前後だけを見ると
# 「もう直っている」と誤り、株価が分割前のままの過去の行に F だけが入る。ここに登録した日を、株価が直っているかの
# 判定（`registered_split_price_state`）と修復の境目（`scripts/repair_registered_splits.py`）に使う。
# **F・TTM の窓は権利落ち日のまま**（会社の分割の日は動かない）。登録は株価の履歴で段差の日を確かめてから。
REGISTERED_SPLIT_PRICE_STEPS: dict = {
    ("E34221", "2025-11-27"): ("2025-11-20", "Yahoo の終値が 2025-11-19 の 1,310 円 → 11-20 の 655 円（#1451）"),
}

# 登録した分割の修復で、「単位が混ざっている」判定（分割と同じ大きさの週の動き）から外す、**本物の値動きと
# 確かめた行**（#1451）。{(edinet_code, 権利落ち日): {週次の trade_date: 根拠}}。その行を除いて前後をつなぐので、
# 急騰して戻った 1 週（入りと戻りの 2 つの動き）を 1 件で外せる。1:2 の分割は境目が 1.41 倍と低く、小型株の 1 週の
# 急騰に掛かる。**単位が変わったなら水準が続く**——その週だけ跳ねて戻り、出来高もその週だけ多いことを確かめてから足す。
REGISTERED_SPLIT_ACCEPTED_MOVES: dict = {
    ("E34221", "2025-11-27"): {
        "2024-02-02": "1,182 → 1,700 → 1,239 円の 1 週だけの急騰・出来高 12,500 株（前後は 1,900・6,700）・#1451",
    },
}


def registered_accepted_moves(edinet_code: str, ex_date: str) -> frozenset:
    """`REGISTERED_SPLIT_ACCEPTED_MOVES` に登録した、その分割の判定から外す行の日付。"""
    return frozenset(REGISTERED_SPLIT_ACCEPTED_MOVES.get((edinet_code, ex_date), ()))


# 登録した分割の株価の単位を確かめるとき、境目より前を何週さかのぼって同じ大きさの段差を探すか（#1451）。
# 9027・4250 とも段差は境目の 1 週以内。長くすると、ふつうの値動きの大きい週を拾って正しい登録まで止める。
PRICE_STEP_LOOKBACK_WEEKS = 8


def registered_price_step(edinet_code: str, ex_date: str) -> str:
    """登録した分割で、DB の株価が分割後の単位になる日。`REGISTERED_SPLIT_PRICE_STEPS` に無ければ権利落ち日。"""
    step = REGISTERED_SPLIT_PRICE_STEPS.get((edinet_code, ex_date))
    return step[0] if step else ex_date


def has_same_size_step(closes: list, factor: float) -> bool:
    """並んだ終値の隣どうしに、分割と同じ大きさの段差（下向き・上向き）があるか。純関数（#1254・#1451）。"""
    return any(not _nearer_one(b / a, f) for a, b in zip(closes, closes[1:]) if a and b
               for f in (factor, 1.0 / factor))


def withheld_official_events(edinet_code: str, events: list) -> list:
    """公式イベント `[(日付, AdjFactor)]` のうち、登録済みの窓に入るものを返す（#652）。

    戻り値は `[(日付, AdjFactor, 理論係数, 根拠)]`（日付順）。登録が無い社・窓の外なら `[]`。
    読み手は2つある。修復スクリプトは1件でも返ればその社の補正を**書かない**
    （`repair_splits_from_jquants.judge_company`）。台帳は返ったイベントを F の検出と TTM の窓から
    外す（`compute_ledger`・#739）。
    """
    out = []
    for d, factor in events:
        day = str(d)[:10]
        for start, end, expected, reason in WITHHELD_OFFICIAL_ADJUSTMENTS.get(edinet_code, ()):
            if start <= day <= end:
                out.append((day, factor, expected, reason))
                break
    return sorted(out)


#: `AdjFactor` をイベントとみなす下限（浮動小数の 1.0 ゆらぎを拾わない）。
#: 収集（#661・catchup が残す）と修復（`repair_splits_from_jquants.extract_events`）が共有する。
ADJ_FACTOR_EVENT_EPS = 1.0e-6


def adj_factor_event(q: dict) -> Optional[float]:
    """J-Quants の日次バー1行が公式の企業イベントなら、その `AdjFactor` を返す。無ければ None。

    `AdjFactor` は**過去の株価に掛ける係数**（1:2 分割なら 0.5）で、分割補正係数 F とは向きが
    逆（CONTEXT.md）。スピンオフは載らない（#568）。数値に読めない値はイベントとみなさない。
    """
    f = q.get("AdjFactor")
    if f is None:
        return None
    try:
        f = float(f)
    except (TypeError, ValueError):
        return None
    return f if abs(f - 1.0) > ADJ_FACTOR_EVENT_EPS else None


# ── 検出器（純関数・ネットワークにも DB にも触らない）──────────────────────────

# 候補ゲート。対数対称に使う（逆側は 1/1.4 = 0.7143）。分割と併合で検出力を変えない。
DEFAULT_MIN_RATIO = 1.4
# bps 逆比との一致許容。偽陽性（増資・自社株買い）を止めているのは閾値ではなくこちら。
DEFAULT_BPS_TOL = 0.15
# 定番比へのスナップ許容（対数距離）。
DEFAULT_SNAP_TOL = 0.02
# 検出した倍率と公式 `AdjFactor` の積を同じ分割とみなす許容（突合の `match_event` と TTM の窓が共有する）
OFFICIAL_MATCH_TOL = 0.05
# 第2経路（`bs_bps` を候補ゲート・`pl_eps` を交差検証にする経路・#656）を既定で使うか。
# **`rebuild_split_adjustment_factors` が既定のまま呼ぶ＝ここが毎晩の係数表の中身を決める。**
#
# **True にしたのは実測で倒したからである**（2026-09-12・`verify-sample --bps-path
# --source bps --coverage partial --n 30 --controls 10`）。公式 `AdjFactor` との一致率は
# **0.962（25/26）**・陰性対照の見逃し **0 社**で、#654 の第1経路の 0.967 とほぼ同水準。
#
# **この経路が使えるようになったのは倍率の出どころを変えたからである**（#659）。
# `bs_bps` の年次比を倍率に使っていた頃の一致率は **0.367（11/30）**で、外れた 16 件
# すべてで検出 < 公式だった。`bs_bps` は分割以外（内部留保・有価証券の評価差額）でも
# 増えるので、年次比は真の分割比 F に対し `F / (1 + g)` になる。実測の g は **18%〜67%**
# と幅が広く、隣り合う定番比の間隔（例 2.0 と 2.5）を超える。上向きスナップでも
# **0.778（21/27）**で止まった。**bps 比は「分割があった」は言えるが「何倍か」を
# 決められない**——だから倍率だけを翌年の `issued_shares` 比へ移した（`detect_events`）。
#
# 第3信号を要求したぶん件数は減る（257 イベント/245社 -> 114/113）。**減ったのは
# 倍率の根拠が無い分**で、最新年のイベントは翌年の決算が入れば自動的に係数表へ入る。
DEFAULT_BPS_PATH = True
# 第1経路の純資産総額チェック（#657）の許容。`None` は無効。
# **`rebuild_split_adjustment_factors` が既定のまま呼ぶ＝ここが毎晩の係数表の中身を決める。**
#
# 株数と同じ向きに `bs_total_equity` が `1 + tol` 倍を超えて動いたら、増資（併合側なら減資）と
# 読んで採らない。**この信号で分離できるのは `bs_bps` と純資産総額が食い違う社だけ**である
# ——`bps逆比 / 株数比 = 1 / 純資産比` なので、`bs_bps ≈ 純資産 / 株数` が成り立つ社では
# bps の交差検証（`DEFAULT_BPS_TOL`）が既に純資産の伸びを見ている（2026-09-13 実測: 第1経路
# 492 件の整合度の中央値 1.000・5〜95% 0.951〜1.077）。深い割引の増資は純資産をほとんど
# 増やさないので、どちらの信号でも分離できない。
#
# **1.0（純資産が株数と同じ向きに2倍を超えて動いたら採らない）にしたのは、実測の前に宣言した
# 規則を当てはめた結果である**（2026-09-13・ADR-0055 決定4-4）。格子のうち (a) 契約窓内の全数
# 突合で公式と一致する本物を1件も落とさない (b) 公式に無いイベントを1件以上落とす (c) 窓外で
# 落とす第1経路のイベントに Yahoo の一致する split が無い、を全部満たす最小値を採った。
# 0.25〜0.60 は (c) で落ちた——E36173 は純資産 x1.9848 だが Yahoo に 1:2 分割があり本物。
# 全数突合の偽陽性 6/94 のうち、この値で落とせるのは E05716（純資産 x2.1611）の1件だけで、
# **E01121 は偽陽性と確定したが落とせない**（x1.3027 で落とすと E36173 も落ちる）。
# 余裕は両側とも薄い（E36173 まで 0.015・E05716 まで 0.16）ので、動かすなら測り直すこと。
DEFAULT_EQUITY_TOL: Optional[float] = 1.0
# 第2経路の交差検証に整合度照合（`consistency_ratio`）を足すか（#751・ADR-0055 決定4-10）。
# **`rebuild_split_adjustment_factors` が既定のまま呼ぶ＝ここが毎晩の係数表の中身を決める。**
#
# 期末後分割は第2経路の候補に上がるが、交差検証の `pl_eps` 比は利益の伸びと打ち消し合うと分割比に
# 届かず落ちる（実測 E02086: bps 比 1.631 に対し eps 比 1.200・分割前の基準の EPS は +67%）。同じ形の
# 取りこぼしは翌年の株数がちょうど 2.000 倍・3.000 倍に動く組だけで 153 件あった（2026-09-26）。
# 純資産総額は分割で動かないので、「純資産総額 ÷ bps」で逆算した株数と発行済株式数の比の年次変化
# （整合度）が期末後分割の年だけ分割比になる。**EPS 照合または整合度照合のどちらかが通れば存在を認める。**
#
# **整合度は倍率の出どころにしない。** 既存の第2経路 179 件で採用済みの倍率と 5% 以内で一致したのは
# 144 件（0.80）で、倍率の基準（0.90）に届かない。倍率は今までどおり翌年の株数 → 公式 → 倍率待ちの順で
# 決め、整合度照合で認めたものだけ、整合度と倍率が `DEFAULT_BPS_TOL` 以内で一致することを採る条件にする
# （2 つの書き手が倍率で食い違う組は、どちらが正しいか決められないので採らない＝決定4-3 と同じ取引）。
#
# **True にしたのは、測る前に書いた基準を3つとも満たしたからである**（2026-09-26・`scripts/
# measure_split_valuation_bias.py verify-sources`・決定4-10）。公式との倍率一致 31/31、公式で分割なしと
# 確かめられたもの 0 件、Yahoo の分割履歴との一致 102/113＝0.903（取得できず 10）。Yahoo の不一致 11 件は
# すべて本物の分割で、9 件は照合窓（期末+45日）の少し後に同じ比がある、2 件は窓の中の 2 回の分割のうち
# 期末後の 1 回だけを拾ったもの。照合で増えるイベントは 201・F が変わる行 813（うち新たに補正 758）・192 社で、
# 既存のイベントは 1 件も動かない。
DEFAULT_CONSISTENCY_CROSSCHECK = True
# 第2経路が採った組のうち、同じ年に期中の分割と期末後分割が重なったものを 2 件に分けるか（#756・ADR-0055
# 決定4-13）。**`rebuild_split_adjustment_factors` が既定のまま呼ぶ＝ここが毎晩の係数表の中身を決める。**
#
# 期中の分割は株数と 1 株指標の両方に、期末後分割は 1 株指標だけに入るので、その年のペアは 1 株指標が
# 2 回分・株数が 1 回分だけ動く。第1経路は bps の不一致で落とし、第2経路は翌年の株数（期末後の 1 回）だけを
# 倍率にして採るので、F が真値の半分になる（実測 E35140 2022・E35767 2022: 真値 4 に対し 2）。
# 整合度（`consistency_ratio`）は「発行済株式数では説明できない 1 株指標の基準の動き」なので、この形の年だけ
# 倍率（期末後の分）と一致し、1 回だけの期中分割では 1 前後、前年の期末後分割に株数が追いついた連続分割では
# どちらでもない値になる（2026-09-30・株数も動いた第2経路 28 件: ≈倍率 7・≈1 20・どちらでもない 1）。
# 分解の判定に新しいしきい値は無い（候補ゲート・`DEFAULT_BPS_TOL`・`DEFAULT_EQUITY_TOL` を使う）。
#
# **True にしたのは、測る前に書いた基準を3つとも満たしたからである**（2026-09-30・`scripts/
# measure_split_valuation_bias.py verify-sources --axis in-period`・決定4-13）。分けた 6 組すべてで
# 「期中 × 期末後」が窓（前期末−45日, 当期末+92日]の中の分割の積と一致（公式 2・Yahoo 4・不一致 0）、
# 既存のイベントは 1 件も動かない。F が変わる行 14（6 社・2→4 など）、分割した年の行の遅れ 株数 +5・配当 +2。
DEFAULT_IN_PERIOD_DECOMPOSE = True
# 最新の通期より後の分割を F に入れるか（#1357・ADR-0055 決定4-14）。**`rebuild_split_adjustment_factors` が
# 既定のまま呼ぶ＝ここが毎晩の係数表の中身を決める。** False にすると次の夜間で元へ戻る（係数表は全置換）。
# 検出器の既定と違い、ここで入るのは公式の倍率そのもの（推定しない）。入れる条件は `_post_period_events`。
DEFAULT_POST_PERIOD = True
# 調整の積がこれより 1 に近ければ「調整なし」と読む。`C ÷ AdjC` は終値の丸めで 0.01% ほど揺れる
# （実測 2.9999・3.0001）。分割・無償割当の実在する最小の比（1:1.1）より十分小さい。
POST_PERIOD_MIN_RATIO = 1.01
# DB の終値と公式 `AdjC` を「同じ単位」と読む許容（実測 101 社すべて 0.01% 以内）。
PENDING_PRICE_TOL = 0.01
# 残した値がこれより古ければ、catchup が続けて残せていない合図としてログに出す（日）。エンバーゴ 84 日に、
# catchup が受け取る窓の古い側（today-90）と年末年始の休場を足した余裕。
PENDING_ADJ_STALE_DAYS = 100
# 合成（分割＋増資）とみなす残差の範囲。これを外れたら丸めずに unsnapped で別枠へ出す。
COMPOSITE_LO, COMPOSITE_HI = 0.8, 1.25

# 上場廃止をまたぐペアの判定（#672・ADR-0055 決定4-7・`listing_gap_in_pair`）。
# **欠損年の長さだけでは切らない**——本物の分割にも欠損年はある（XBRL の取りこぼし・決算期変更。
# 実測 E03078 は 2018→2020 で gap_years 2）。長さは「少なくとも1期ぶんの通期行が無い」という
# 前提条件にだけ使い、別実体と読む根拠は**ペアの期間の中にこの社の市場価格が無い区間がある**
# ことに置く。上場廃止→再上場は週次株価に2つの形で現れる: 系列の開始が遅い（旧社の価格が
# 表に無い・E05714）と、系列の途中で途切れる（旧社の価格が残る・E03530 SBI新生銀行）。
# 365 日は「少なくとも1年、この社に市場価格が無かった」＝欠損した1期と釣り合う長さ。
# 実測（2026-09-14）で annual 全 30,379 行の隣接ペアのうち該当は E05714 2020→2026 と
# E03530 2023→2026 の2件（後者は交差検証で落ちるので今はイベントにならない）。
LISTING_GAP_MIN_YEARS = 2
LISTING_GAP_MIN_DAYS = 365

# 公式の日次バーの「連続して受け取った区間」を切る空白（暦日・#668・ADR-0055 決定4-8・`bars_spans`）。
# 東証の休場は年末年始・GW でも暦日 6〜7 日なので、これを超える空白は取得漏れか売買停止と読み、
# **その空白をまたぐイベント窓は「公式で確かめた」に数えない**（外す側へ倒さない＝補正を残す）。
MAX_BAR_GAP_DAYS = 10

# 実在する分割・併合比。0.05 は 1:20 併合。
#
# **比を足すのは「検出したイベントの本物の比が公式 `AdjFactor` か Yahoo で確かめられ、かつ
# 足した前後で F が変わる行が全部確かめられたとき」だけ**（#669・ADR-0055 決定4-6／4-7）。
# 表の比は既存イベントの丸め先も変える（間に比が入ると composite の寄り先が動く）ので、
# 1社の裏付けだけで足すと、分割でない株数の動きまで補正へ入ることがある。足したら
# `verify-sample --census` の一致率・偽陽性をやり直すこと。
#   1/3  : E03717 unbanked の 3:1 併合（2024-09-27・公式 1/3・Yahoo 1:3）
#   1/15 : E37831 INEST の 15:1 併合（2025-09-29・公式 1/15・Yahoo 1:15）
#   15   : E05698 UT グループの 1:15（2025-12-29・公式/Yahoo とも 15）。#669 では E05714
#          （2020年に上場廃止し 2026年に別の株数で再上場・分割なし）が composite で巻き込まれる
#          ので保留し、#672 で上場廃止をまたぐペアを比べないようにしてから足した。第2経路で
#          E23634 アミタ HD も 15 で入るが、Yahoo の 5:1（2021-12-29）と 3:1（2022-09-29）は
#          どちらも F が変わる 2018〜2020 年の行より後にあるので、その3行の F=15 は正しい。
# **6 は足していない**——E05426 の 5.768 は 1:5 分割（Yahoo 2024-03-28）＋増資で、
# 今の composite 5.0 が正しい。
CANONICAL_RATIOS: tuple[float, ...] = (
    1.1, 1.2, 1.25, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 10.0, 15.0,
    1 / 2, 1 / 3, 1 / 4, 1 / 5, 1 / 10, 1 / 15, 1 / 20,
)

# 歪みの向き。+1 は「真値へ × F」、-1 は「真値へ / F」。取り違えると全部逆になる。
COLUMN_DIRECTION: dict[str, int] = {
    "per": +1, "pbr": +1, "market_cap": +1, "div_yield": -1, "nc_ratio": -1,
}

# 期末後分割の年の行で、分母の基準が1株指標より遅れる列と、その遅れを持つ係数表の列（#753・
# ADR-0055 決定4-11・`basis_lags`）。向きは `COLUMN_DIRECTION` と同じ（遅れも F と同じ向きに当てる）。
# per / pbr の分母（`pl_eps` / `bs_bps`）はその期から分割後の基準なので遅れない＝None。
# nc_ratio は VIEW の中で補正後の market_cap から計算されるので、market_cap の遅れがそのまま効く。
BASIS_LAG_COLUMN: dict[str, Optional[str]] = {
    "per": None, "pbr": None,
    "market_cap": "shares_lag", "nc_ratio": "shares_lag", "div_yield": "dps_lag",
}


def view_basis(r, col: str, raw: Optional[float]) -> Optional[float]:
    """株価から計算し直した生の値へ VIEW と同じ分割補正（F と、期末後分割の年の基準の遅れ）を当てる（#1248・#1420）。

    向き（×F か ÷F か）は `COLUMN_DIRECTION`、どの遅れを当てるかは `BASIS_LAG_COLUMN` が唯一の源。`r` は
    `financial_metrics` の行で、係数は `split_factor` / `split_<遅れ>`（無ければ 1.0＝VIEW の COALESCE と同じ）。
    **VIEW から読んだ値には掛けない**（既に補正済みで二重になる）。
    """
    if raw is None:
        return None
    lag = BASIS_LAG_COLUMN[col]
    k = (r.split_factor or 1.0) * ((getattr(r, f"split_{lag}") or 1.0) if lag else 1.0)
    return raw * k if COLUMN_DIRECTION[col] > 0 else raw / k


class AnnualRow(NamedTuple):
    edinet_code: str
    year: int
    period_end: Optional[str]
    issued_shares: Optional[float]
    bs_bps: Optional[float]
    pl_eps: Optional[float]
    dps: Optional[float]
    stock_price: Optional[float]
    per: Optional[float]
    pbr: Optional[float]
    div_yield: Optional[float]
    market_cap: Optional[float]
    # 純資産総額（#657）。末尾に既定値付きで置くのは、12 列の位置指定で作る既存の呼び出しを
    # 壊さないため。
    bs_total_equity: Optional[float] = None


class ShareEvent(NamedTuple):
    edinet_code: str
    year: int
    prev_year: int
    gap_years: int
    period_end: Optional[str]
    prev_period_end: Optional[str]
    sh_ratio: float
    bps_ratio: float
    canonical: Optional[float]
    residual: float
    # split | reverse | composite | unsnapped | spinoff（登録表・#740） | post_period（最新の通期より後・#1357）
    kind: str
    # どちらの経路が拾ったか（#656）。"shares" は株数比を候補ゲートにした第1経路、
    # "bps" は `bs_bps` の年次比を候補ゲートにし `pl_eps` の比で交差検証した第2経路。
    # "registry" は検出器ではなく台帳が登録表から足したイベント（スピンオフ・#740）。
    # "in_period" は第2経路が採った組のうち、同じ年に株数も動いた期中の分割（#756）。倍率は当年の株数比を
    # 定番比へ寄せたもので、同じ (edinet_code, year) の "bps" のイベント（期末後の分）と対になる。
    # "post_period" は検出器ではなく台帳が公式の倍率から足した、最新の通期より後のイベント（#1357）。
    # 既定値を持つのは、既存の呼び出し（テストの `ev()` ヘルパー含む）を壊さないため。
    source: str = "shares"
    # 第2経路の倍率を決めた第3の信号＝**翌年**の `issued_shares` 比（#659）。
    # 第1経路では None（倍率は当年の `sh_ratio` そのもの）。
    lagged_sh_ratio: Optional[float] = None
    # 第1経路のペアの純資産総額比（#657）。チェックの有無によらず記録する（判定できなければ
    # None）。第2経路では None——倍率の出どころが別の年のペアなので、同じ量ではない。
    equity_ratio: Optional[float] = None
    # 第2経路で**翌年の行が無い**ときに倍率を決めた公式 `AdjFactor` の株数比（#661）。
    # イベント窓の中の公式イベントの積の逆数。`lagged_sh_ratio` とは排他（翌年があれば翌年を使う）。
    # 翌年の株数が整合度と食い違う組と、第1経路で公式の倍率を採った組（#1445）にも入る。
    official_ratio: Optional[float] = None
    # 登録表のイベント（`source="registry"`・#740）の権利落ち日 "YYYY-MM-DD"。検出したイベントは None。
    # 日付が1点で分かるので、TTM の分割窓は会計年度ではなくこの日の1点にする（`split_windows`）。
    ex_date: Optional[str] = None
    # 第2経路で存在を認めた交差検証（#751）。"eps" は `pl_eps` 比、"consistency" は EPS 照合に落ちた
    # ペアを整合度照合（`consistency_ratio`）で認めたもの。第1経路は、bps の交差検証の代わりに公式 `AdjFactor` で
    # 認めたとき（#1445）だけ "official"、ほかは None。登録表のイベントも None。
    cross_check: Optional[str] = None
    # 第2経路のペアの整合度（#751）。計算できれば交差検証の種類によらず残す＝あとから照合できる。
    # `prior_lag` があれば、その倍率を掛け戻した値（#1447）。
    consistency: Optional[float] = None
    # 第2経路で、前の年の期末後分割に当年の株数が追いついた年なら、その前の年の倍率（#1447）。`sh_ratio` は
    # 追いつきを含む観測値のままなので、当年の分割に株数が動いたかを見る側（`basis_lags`）はこれを除いて読む。
    prior_lag: Optional[float] = None


class PendingAdjustments(NamedTuple):
    """catchup が残した `C ÷ AdjC`（#1357・`load_pending_adjustments`）。比は株数比の向き（1:2 分割なら 2.0）。

    `ratios` は DB の株価が公式と同じ単位になっている社（公式と Yahoo の 2 つの書き手が一致）、`unverified` は
    そうでない社（株価の修復待ち・その日の株価が無い・公式だけが調整する企業イベント）。**後者は F に入れない**。
    """
    as_of: str                      # 残した営業日 "YYYY-MM-DD"
    ratios: Mapping[str, float]
    unverified: Mapping[str, float]


class MatchResult(NamedTuple):
    edinet_code: str
    year: int
    detected: float               # canonical（無ければ生比）
    raw_detected: float           # スナップ前の生比（経路の候補ゲートに使った量）
    official: Optional[float]
    n_official_events: int
    status: str
    # status: agree | agree_raw_only | disagree_magnitude | no_official_event
    #         | no_official_event_partial | no_official_bars | official_only | out_of_coverage
    #         | no_sec_code


def _log(x: float) -> float:
    return math.log(x)


def snap_to_canonical(ratio: float, *, tol: float = DEFAULT_SNAP_TOL
                      ) -> tuple[Optional[float], float, str]:
    """観測比を実在する分割比へ寄せる。戻り値 (canonical, residual, kind)。

    株価の遡及調整は**分割にしか掛からない**（時価発行増資では過去株価は調整されない）ので、
    観測した株数比をそのまま歪み倍率に使うと合成ケースで過大評価になる。定番比へ寄せ、
    残差 `ratio / canonical` を増資・自社株買い成分として分離する。

    実測の合成例 4.7891 は 5.0 へ寄る（対数残差 0.043）。4.0 は選ばれない（同 0.18）。
    どの定番比にも合成としても寄らない比（例 7.0 は最近傍 5.0 に対し残差 1.4）は
    **勝手に丸めず** `unsnapped` にして主集計から外す
    （丸めると「測っていない値」が数字に混ざる）。
    """
    if ratio <= 0:
        return None, ratio, "unsnapped"
    best = min(CANONICAL_RATIOS, key=lambda c: abs(_log(ratio / c)))
    residual = ratio / best
    if abs(_log(residual)) <= _log(1 + tol):
        return best, residual, ("split" if best > 1 else "reverse")
    if COMPOSITE_LO <= residual <= COMPOSITE_HI:
        return best, residual, "composite"
    return None, ratio, "unsnapped"


def _usable(row: AnnualRow) -> Optional[str]:
    """イベント判定に使える行か。使えないなら理由コードを返す。"""
    if row.issued_shares is None or row.issued_shares <= 0:
        return "missing_shares"
    if row.bs_bps is None:
        return "missing_bps"
    if row.bs_bps < 0:
        return "negative_bps"          # 債務超過。逆比の符号が反転して幽霊イベントになる
    if row.bs_bps == 0:
        return "missing_bps"
    return None


def equity_ratio(prev: AnnualRow, cur: AnnualRow) -> Optional[float]:
    """純資産総額の前年比。どちらかが欠損・0 以下なら判定できないので None。"""
    a, b = prev.bs_total_equity, cur.bs_total_equity
    if a is None or b is None or a <= 0 or b <= 0:
        return None
    return b / a


def equity_contradicts_split(sh_ratio: float, eq_ratio: float, tol: float) -> bool:
    """株数の動きを「分割ではなく増資（併合側なら減資）」と読む純資産の動きか（#657）。

    **片側でしか判定しない。** 分割は純資産を変えないが、増資は株数と純資産を同じ向きに動かす。
    株数が増えた年に純資産が減るのは赤字・減損であって、増資の証拠にはならない。
    """
    le = _log(eq_ratio)
    return le * _log(sh_ratio) > 0 and abs(le) > _log(1 + tol)


def consistency_ratio(prev: AnnualRow, cur: AnnualRow) -> Optional[float]:
    """整合度＝「純資産総額 ÷ bps」で逆算した株数と発行済株式数の比の、前年比（#751）。

    式は `(bps逆比 / 株数比) × 純資産比`（ADR-0055 決定4-4 の整合度と同じ量）。分割が株数と 1 株指標の
    両方に同じ年に反映されていれば 1 前後になり（第1経路 489 件で p5 0.958・p95 1.067）、**期末後分割で
    1 株指標だけが分割後の基準に書き直された年は分割比前後になる**（実測 E02086 2026: 1.986）。
    純資産総額は分割で動かないので、eps 比と違って利益の伸びに左右されない。
    純資産・株数・bps のどれかが欠損・0 以下なら判定できないので None。
    """
    eq = equity_ratio(prev, cur)
    if eq is None:
        return None
    vals = (prev.issued_shares, cur.issued_shares, prev.bs_bps, cur.bs_bps)
    if any(v is None or v <= 0 for v in vals):
        return None
    return (prev.bs_bps / cur.bs_bps) / (cur.issued_shares / prev.issued_shares) * eq


def _eps_cross_check(prev: AnnualRow, cur: AnnualRow, bps_ratio: float, tol: float
                     ) -> Optional[str]:
    """第2経路の EPS 照合。通れば None、落ちたら理由（`eps_sign` / `eps_mismatch`）。

    **符号が跨ぐ年・赤字の年は比の意味が壊れる**（`eps_sign`）。赤字継続（両年とも負）でも比は数学的には
    出るが、赤字幅の増減が分割比に化けるので落とす側を採る。`eps_mismatch` は減損・大幅赤字・タグ基準の
    変更（bps だけが動いて eps が追随しない）と、利益が大きく動いた年の期末後分割がここへ来る（#751）。
    """
    if (prev.pl_eps is None or cur.pl_eps is None
            or prev.pl_eps <= 0 or cur.pl_eps <= 0):
        return "eps_sign"
    if abs((prev.pl_eps / cur.pl_eps) / bps_ratio - 1.0) > tol:
        return "eps_mismatch"
    return None


def _consistency_cross_check(consistency: Optional[float], bps_ratio: float, gate: float
                             ) -> Optional[str]:
    """整合度照合（#751）。通れば None、落ちたら理由（`unknown_equity` / `flat` / `direction`）。

    ゲートは候補ゲートと同じ対数対称の `gate`。減損・大幅赤字は純資産も bps と一緒に減るので整合度は
    1 前後に留まり（`flat`）、ここでは救わない。
    """
    if consistency is None or consistency <= 0:
        return "unknown_equity"
    if abs(_log(consistency)) < gate:
        return "flat"
    if _log(consistency) * _log(bps_ratio) < 0:
        return "direction"
    return None


def _official_backs_share_move(prev: AnnualRow, cur: AnnualRow, official: Sequence[tuple[str, float]],
                               sh_ratio: float, tol: float) -> Optional[float]:
    """bps の交差検証に落ちた第1経路のペアを、公式 `AdjFactor` が分割と裏付けるか（#1445・決定4-16 の A）。

    裏付けるなら公式の株数比、そうでなければ None。純資産が利益や増資で増えた年は、本物の分割でも bps の比が
    株数の比に届かない。次の 2 つがそろったときだけ認める:

    - イベント窓の中の公式イベントの積が、株数の比と `OFFICIAL_MATCH_TOL` 以内で合う（増資の分が残っていない）
    - 整合度が 1 と `tol` 以内で合う＝株数と 1 株指標が同じ年に動いた。窓には前の年の期末直後の分割も入りうるが、
      その追いつきで株数だけが動いた年は整合度が 1/倍率になり、ここで落ちる
    """
    cons = consistency_ratio(prev, cur)
    if cons is None or not magnitudes_agree(cons, 1.0, tol):
        return None
    off, _ = official_ratio_in_window(official, pair_window(prev.period_end, cur.period_end))
    return off if off is not None and magnitudes_agree(sh_ratio, off, OFFICIAL_MATCH_TOL) else None


def magnitudes_agree(consistency: float, magnitude: float, tol: float = DEFAULT_BPS_TOL) -> bool:
    """整合度と倍率（翌年の株数・公式）が対数距離 `log(1 + tol)` 以内で一致するか（#751・決定4-10）。

    整合度照合で存在を認めたイベントだけに掛ける。2 つの書き手が倍率で食い違う組は、どちらが正しいか
    決められないので採らない（実測: 翌年にもう 1 回分割して翌年の株数が 2 回分を含む E03186 型など）。
    """
    return abs(_log(consistency / magnitude)) <= _log(1 + tol)


def _official_fits(prev: AnnualRow, cur: AnnualRow, consistency: float, official: float, tol: float) -> bool:
    """整合度で存在を認めた第2経路の組で、公式の倍率を採ってよいか（#751・#1447・決定4-10 / 4-17）。

    整合度か、発行済株式数を使わない**逆算の比**（純資産 ÷ 1株純資産 の前年比＝自己株式を除いた株数の動き）の
    どちらかが公式と合えば認める。自己株式の消却で発行済株式数だけが減ると整合度は膨らむが、逆算の比は動かない
    （実測 E02258 2026: 株数比 0.860・整合度 2.324・逆算の比 1.999・公式 2）。新株の発行では逆に整合度が合う。
    逆算の比の許容を公式との突合（`OFFICIAL_MATCH_TOL`）に絞るのは、増資の分が残った比を公式と読まないため。
    """
    if magnitudes_agree(consistency, official, tol):
        return True
    eq = equity_ratio(prev, cur)
    return eq is not None and magnitudes_agree(prev.bs_bps / cur.bs_bps * eq, official, OFFICIAL_MATCH_TOL)


def _in_period_split(prev: AnnualRow, cur: AnnualRow, *, sh_ratio: float, bps_ratio: float,
                     consistency: Optional[float], magnitude: float, gate: float, bps_tol: float,
                     snap_tol: float, equity_tol: Optional[float],
                     official: Sequence[tuple[str, float]],
                     coverage: Optional[Sequence[Sequence[str]]]
                     ) -> tuple[Optional[ShareEvent], Optional[str]]:
    """第2経路が採った組の、同じ年の株数の動きを期中の分割として分けるか（#756・ADR-0055 決定4-13）。

    戻り値は `(期中の分割のイベント, None)` か `(None, 分けなかった理由)`。呼び出すのは、第2経路が翌年の株数から
    倍率 `magnitude`（期末後の分）を決めて採り、当年の株数比も候補ゲートを越えた組だけ。前年の第2経路がこの
    株数の動きを倍率に使った組（`prior_lag`）は、ループの状態が要るので呼び出し側が先に外す。

    整合度は「発行済株式数では説明できない 1 株指標の基準の動き」なので、同じ年に期中の分割と期末後分割が
    重なった組では期末後の分（＝倍率）と一致する（実測 E35140 2022: 株数比 2.015・整合度 2.000・倍率 2）。
    1 回だけの期中分割では 1 側に留まり（`single_split`・株数の動きと 1 株指標の動きが同じ 1 回の分割）、前年の
    期末後分割に株数が追いついた年はどちらでもない（E00066 2024: 整合度 2.47・倍率 5・`magnitude_mismatch`）。
    **株数の動きが分割であって増資でないことの確かめは、第1経路と同じ2つ**（純資産比チェック・公式の不在）で、
    それより強くはない——bps の交差検証は期末後の分が混ざるので使えず、純資産の伸びを除いた式は整合度の一致と
    同じ量になる。倍率は株数比を定番比へ寄せたもの（第1経路と同じ）。
    """
    if consistency is None or consistency <= 0:
        return None, "unknown_equity"
    if abs(_log(consistency)) < gate:
        return None, "single_split"
    if not magnitudes_agree(consistency, magnitude, bps_tol):
        return None, "magnitude_mismatch"
    canonical, residual, kind = snap_to_canonical(sh_ratio, tol=snap_tol)
    if canonical is None:
        return None, "unsnapped"
    eq = equity_ratio(prev, cur)
    if equity_tol is not None and eq is not None and equity_contradicts_split(sh_ratio, eq, equity_tol):
        return None, "equity"
    ev = ShareEvent(
        edinet_code=cur.edinet_code, year=cur.year, prev_year=prev.year,
        gap_years=cur.year - prev.year, period_end=cur.period_end, prev_period_end=prev.period_end,
        sh_ratio=sh_ratio, bps_ratio=bps_ratio, canonical=canonical, residual=residual, kind=kind,
        source="in_period", equity_ratio=eq, consistency=consistency)
    if (coverage is not None and window_confirmed(ev, coverage)
            and official_ratio_in_window(official, event_window(ev))[0] is None):
        # 公式のバーを窓の全期間ぶん受け取ったのに企業イベントが無い（#668 と同じ規則）。
        return None, "official_absence"
    return ev, None


def in_period_factors(events: Sequence[ShareEvent]) -> dict[tuple[str, int, Optional[str]], float]:
    """期中の分割（`source="in_period"`・#756）の倍率を、行 `(edinet_code, year, period_end)` ごとの積にする。

    対の第2経路のイベント（期末後の分）と合わせて読む側（公式との突合・`basis_lags`・測定器）が引く。
    値は検出器が作ったイベントから毎回引き、ShareEvent に写さない（書き写した値は片方だけ更新されうる）。
    """
    out: dict[tuple[str, int, Optional[str]], float] = {}
    for e in events:
        if e.source == "in_period" and e.canonical is not None:
            k = (e.edinet_code, e.year, _iso(e.period_end))
            out[k] = out.get(k, 1.0) * e.canonical
    return out


def listing_gap_in_pair(prev: AnnualRow, cur: AnnualRow,
                        series: Optional[tuple[str, Sequence[tuple[str, str]]]],
                        coverage_start: Optional[str], *,
                        min_gap_years: int = LISTING_GAP_MIN_YEARS,
                        min_hole_days: int = LISTING_GAP_MIN_DAYS
                        ) -> Optional[tuple[Optional[str], str]]:
    """このペアは上場廃止をまたいで別の実体の行が隣り合ったものか（#672）。該当すれば価格の空白を返す。

    同じ EDINET コードのまま上場廃止→再上場すると、欠損年をまたいで旧社と新社の行がペアになる
    （実測 E05714: 2020-03-31 の旧ソニーフィナンシャルHD と 2026-03-31 の新社・株数比 15.56）。
    **ペアの期間の中に、この社の市場価格が1年以上無く、当期末までに価格が戻っている区間があれば、
    その間この銘柄は取引されていなかった**と読む。条件は次の2つ:

    - `gap_years >= min_gap_years`（少なくとも1期ぶんの通期行が無い）
    - 価格の空白 (a, b) のうち、b（価格が戻った週）が窓 `(max(前期末, coverage_start), 当期末]` の
      中にあり、窓の中に入っている長さ `b - max(a, 窓の始まり)` が `min_hole_days` 日以上のものがある

    空白は2種類: 系列の開始前 `(None, 最初の週)`（旧社の価格が表に無い・E05714）と、系列の途中の
    `series[1]` の各区間（旧社の価格が残っている・E03530）。`series` の形は
    `(最初の week_start, ((空白直前の週, 空白直後の週), ...))`（`load_price_series`）。

    戻り値は該当した空白 `(a, b)`（系列の開始前なら a は None）。該当しなければ None。

    価格が当期末より後に戻る空白は数えない——当期末の行が上場廃止中に提出されたものなら、旧社と
    同じ実体でありうるので何も言えない。`coverage_start` は週次株価表全体の開始日＝「価格が無い」を
    観測できる下限で、それより前はどの社にも価格が無いので空白に数えない。**系列を持たない社
    （`series` が None）は判定しない**——上場廃止済みで価格が消えた社と区別できないので、今日どおり
    比べる側へ倒す。
    """
    if series is None or coverage_start is None:
        return None
    if cur.year - prev.year < min_gap_years:
        return None
    p0, p1 = _iso(prev.period_end), _iso(cur.period_end)
    if not p0 or not p1:
        return None
    start, holes = series
    w0 = max(date.fromisoformat(p0), date.fromisoformat(coverage_start[:10]))
    w1 = date.fromisoformat(p1)
    for a, b in ((None, start), *holes):
        back = date.fromisoformat(b[:10])
        if not (w0 < back <= w1):
            continue
        since = w0 if a is None else max(date.fromisoformat(a[:10]), w0)
        if (back - since).days >= min_hole_days:
            return (a, b)
    return None


def _official_replacement(ev: ShareEvent, official_events: Optional[Mapping],
                          official_coverage: Optional[Mapping]) -> Optional[float]:
    """採った第1経路の倍率を置き換える公式の株数比。置き換えないなら None（#1445・決定4-16 の C）。

    自己株式の消却などで株数の比がずれると、定番比の隣の値へ寄る（実測 E01234: 1:4 分割で株数 3.376 倍 → 3）。
    """
    if official_coverage is None or not window_confirmed(ev, official_coverage.get(ev.edinet_code)):
        return None
    official = official_events.get(ev.edinet_code, ())
    off, n = official_ratio_in_window(official, event_window(ev))
    if off is None or n != official_ratio_in_window(official, event_window(ev, slack_days=0))[1]:
        return None
    if ev.canonical is not None and magnitudes_agree(ev.canonical, off, OFFICIAL_MATCH_TOL):
        return None
    return off


def detect_events(rows: Sequence[AnnualRow], *,
                  min_ratio: float = DEFAULT_MIN_RATIO,
                  bps_tol: float = DEFAULT_BPS_TOL,
                  snap_tol: float = DEFAULT_SNAP_TOL,
                  bps_path: bool = DEFAULT_BPS_PATH,
                  equity_tol: Optional[float] = DEFAULT_EQUITY_TOL,
                  official_events: Optional[Mapping[str, Sequence[tuple[str, float]]]] = None,
                  price_series: Optional[Mapping[str, tuple[str, Sequence[tuple[str, str]]]]] = None,
                  official_coverage: Optional[Mapping[str, Sequence[Sequence[str]]]] = None,
                  consistency_crosscheck: bool = DEFAULT_CONSISTENCY_CROSSCHECK,
                  in_period_decompose: bool = DEFAULT_IN_PERIOD_DECOMPOSE,
                  ) -> tuple[list[ShareEvent], dict]:
    """株数基準が変わった年を検出する。戻り値 (events, stats)。

    経路は2本あり、**どちらも「候補ゲート1つ ＋ 独立した第2の書き手による交差検証1つ」**と
    いう同じ形をしている。閾値が偽陽性を止めているのではなく、交差検証が止めている。

    - 第1経路（`source="shares"`）: `issued_shares` の年次比が閾値を超えること（候補ゲート）と、
      `bs_bps` の逆比が同じ倍率で一致すること（交差検証）。増資・自社株買いはここで落ちる。
    - 第2経路（`source="bps"`・#656）: `bs_bps` の年次比が閾値を超えること（候補ゲート）と、
      `pl_eps` の比が同じ倍率で一致すること（交差検証）。減損・大幅赤字はここで落ちる。

    **倍率の出どころは経路ごとに違う**（#659）。第1経路は候補ゲートに使った `sh_ratio` を
    そのまま倍率にできるが、第2経路はできない。`bs_bps` は分割以外（内部留保・有価証券の
    評価差額）でも増えるので、年次比は真の分割比 F に対し `F / (1 + g)` になる。実測の g は
    18%〜67% と幅が広く、隣り合う定番比の間隔（例 2.0 と 2.5）を超えるため、スナップ先が
    系統的に1段小さい側へ落ちる（公式との一致率 0.367・外れた16件すべてで検出 < 公式）。
    そこで第2経路の倍率は**翌年の `issued_shares` 比という独立な第3の信号**から取る。
    しまむら型は bps が動いた翌年に株数が動くので、そこに真の分割比が現れる。
    **第3の信号が取れない年（翌年の行がまだ無い等）は採らない**——倍率を間違えた補正は
    系統誤差を別の系統誤差へ置き換えるだけで、ADR-0055 決定4 が採った取引とは別物になる。
    係数表は毎晩全置換なので、翌年の決算が入れば自動で補正が入る。

    **第2経路が要るのは、株数と1株指標が同じ年に動くとは限らないから。** 分割を 1 株指標には
    反映しているのに `issued_shares` が据え置きの社は第1経路の候補にすら上がらない
    （実測 E03137 しまむらは `shares x1.0000` のまま `bps x1.8670 / eps x1.8971`）。
    逆にこの社は株数が動いた年の `bs_bps` が**上がって**いるため、第1経路の交差検証でも落ちる。
    同一年ペアの中で株数と bps を突き合わせる設計では原理的に拾えない。

    **同じ (edinet_code, year) を両経路が拾ったら第1経路を採る**（畳む）。株数は分割で必ず動く
    量で、bps のように内部留保や配当で毎年動く量より基準として素直だからである。

    欠損年があるときは `year-1` ではなく**直前の使える行**とペアを組み、`gap_years` を残す。
    2以上なら複数イベントの積を1件と見ている可能性があるので、突合サンプルへ優先的に入れる。

    **`equity_tol` を与えると、第1経路に純資産総額のチェックが加わる**（#657）。bps の交差検証を
    通ったあと、株数と同じ向きに `bs_total_equity` が `1 + equity_tol` 倍を超えて動いていたら
    採らない（`stats["equity"]["rejected"]` に残す）。純資産が欠損・0 以下で判定できない社は
    **今日までどおり採って** `n_unknown` に数える——「増資でない」とも「増資だ」とも読まない。
    第2経路には掛けない（倍率は翌年のペアから取る別の主張で、成長企業の本物の分割を巻き込む）。
    第1経路が落としたペアを第2経路が独立に拾うことは妨げない（畳むのは第1経路が**採った**とき
    だけ、という上の規則と揃える）。

    **`official_events` を与えると、翌年の行が無い第2経路のペアだけ公式 `AdjFactor` から倍率を
    取る**（#661・ADR-0055 決定4-5）。形は `{edinet_code: [(日付, AdjFactor), ...]}`。
    イベント窓（`event_window`）の中の公式イベントの積の逆数を第3の信号として、動いているか・
    向きが合うかを翌年の株数と同じ規則で判定し、**比は定番比へ丸めずそのまま倍率にする**
    （`AdjFactor` は株価の遡及調整に使われた係数そのもので、増資の分が混ざらない）。**窓の中に公式イベントが
    無ければ今日までどおり採らない**——行が無いことを「分割は無かった」とは読まない（取り込み前・
    夜の取りこぼし・エンバーゴ中と区別できない）ので、公式が落ちた晩も補正が誤るのではなく
    採らない側へ倒れる。翌年の行があるペアは公式を倍率に使わず、食い違いを
    `stats["bps_path"]["official_crosscheck"]` に数えるだけにする。
    None（既定）なら公式を一切見ない＝測定器の CLI はこちらを使う。公式から倍率を決めた
    イベントを公式と突合すると、定義上必ず一致して一致率が黙って膨らむためである。

    **`price_series` を与えると、上場廃止をまたいで別の実体の行が隣り合うペアを比べない**
    （#672・ADR-0055 決定4-7）。形は
    `{edinet_code: (最初の week_start, ((空白直前の週, 空白直後の週), ...))}`
    （`load_price_series`）。判定は `listing_gap_in_pair` で、週次株価表全体の開始日は
    各社の最初の週の最小値を使う。該当ペアは**どちらの経路にも渡さず**
    `stats["listing_gap"]["rejected"]` に残す。第2経路が翌年の株数を先読みするときも、
    (当年, 翌年) が該当ペアなら「同じ実体の翌年の行は無い」として扱う（翌年の行が無い年と同じ
    分岐＝公式か倍率待ちへ）。写像に居ない社は判定しない。None（既定）なら判定しない。

    **`official_coverage` を与えると、第1経路のイベントを公式の不在で外す**（#668・ADR-0055 決定4-8）。
    形は `{edinet_code: [(最初のバーの日, 最後のバーの日), ...]}`（併合済み・`merge_spans`）で、
    `official_events` と一緒に渡す（片方だけなら `ValueError`）。bps の交差検証と純資産比チェックを
    通って採る直前に、その社の区間がイベント窓を覆い（`window_confirmed`）、かつ窓の中に公式イベントが
    無ければ採らず `stats["official_absence"]["rejected"]` に残す。**区間が無い社・窓がはみ出す社・
    窓の中に公式イベントがある社は今日までどおり採る**——`jquants_adj_factor_events` に行が無いだけでは
    「分割は無かった」と読めない（決定4-5）ので、読めるのは社単位で取得した記録が窓を覆うときだけ。
    公式にある事象が分割でなくても、登録が無ければこの規則は補正を残す向きにしか効かない。
    **保留の窓（`WITHHELD_OFFICIAL_ADJUSTMENTS`・#652 の新株予約権無償割当）に登録した公式イベントは、
    台帳がここへ渡す前に外す**（#739）。その社では「窓の中に公式イベントが無い」と読まれ、区間が窓を
    覆えば第1経路を外す向きに効く——登録の意味（DB の株価は遡及調整されていない＝F を掛けない）と
    同じ向きである。夜間ログでは「公式に分割が無い」の行として出るので、同じ晩の「保留の窓で外した
    公式イベント」の行と合わせて読む。
    **第2経路には掛けない**——期末後・提出前の分割を1株指標だけが先取りする社を拾う経路で、効力日が
    イベント窓の外に出うる。第1経路が不在で落としたペアを第2経路が独立に拾うことは妨げない（純資産比
    チェックと同じ規則）。測定器の CLI には渡さない（渡すと偽陽性が突合から消え、偽陽性率を測れない）。

    **`consistency_crosscheck` が真なら、第2経路の EPS 照合に落ちたペアを整合度照合で救う**（#751・
    ADR-0055 決定4-10）。期末後分割は利益の伸びと打ち消し合うと eps 比が分割比に届かない（実測 E02086:
    bps 比 1.631・eps 比 1.200）。整合度（`consistency_ratio`）がゲートを越えて bps 比と同じ向きに
    動いていれば存在を認め、倍率の鎖（翌年の株数 → 公式 → 倍率待ち）へ進める。**整合度は倍率に使わず**、
    倍率が決まったら整合度と `bps_tol` 以内で一致するときだけ採る（食い違いは
    `consistency_magnitude_mismatch` に数え、一覧を `stats["bps_path"]["consistency"]` に残す）。
    救えなかったペアは従来どおり `eps_sign` / `eps_mismatch` に数え、救えなかった理由は同じ所に内訳で残す。
    EPS 照合を通ったペアの扱いは変えない。どちらの交差検証で認めたかは `ShareEvent.cross_check` に残る。
    **前の年の第2経路がこの年の株数の動きを倍率に使っていたら、その倍率を整合度に掛け戻してから見る**（#1447・
    決定4-17）。2 年続けて期末後に分割した社では、追いつきが今年のずれを打ち消して整合度が 1 に見える。掛け戻した
    から認められた組は `stats["bps_path"]["after_prior_lag"]` に残る。公式の倍率は、整合度のほかに逆算の比と合っても
    採る（`_official_fits`）。

    **`in_period_decompose` が真なら、同じ年に期中の分割と期末後分割が重なった第2経路の組を 2 件に分ける**
    （#756・ADR-0055 決定4-13）。期中の分割は株数と 1 株指標の両方に、期末後分割は 1 株指標だけに入るので、
    その年のペアは 1 株指標が 2 回分・株数が 1 回分だけ動き、第2経路は期末後の分（翌年の株数）しか倍率に
    しない。第2経路が**翌年の株数から倍率 M を決めて採る**組で、当年の株数比も候補ゲートを越えていたら、
    次の順に確かめ、全部通れば当年の株数比を定番比へ寄せた期中の分割（`source="in_period"`）を足す:
    前年の第2経路がこの年の株数の動きを倍率に使っていない（`prior_lag`・株数の動きを 2 回数えない）／
    整合度が計算できる（`unknown_equity`）／整合度が 1 側でない（`single_split`・1 回の期中分割）／
    整合度が M と `bps_tol` 以内で一致する（`magnitude_mismatch`）／株数比が定番比へ寄る（`unsnapped`）／
    第1経路と同じ純資産比チェック（`equity`）と公式の不在判定（`official_absence`）に当たらない。
    **倍率を公式から決めた組は分けない**（`official_magnitude`）——公式の比は窓の中の調整の積＝F の正本で、
    期中の分割が本物なら公式の積に既に入っている。ループの後の重複除去で第2経路のイベントが消えたら、
    対の期中のイベントも消す（倍率の根拠が消えるため）。分けなかった理由と分けた組の一覧は
    `stats["bps_path"]["in_period"]` に残る。

    **公式は、分割の裏付けと倍率にも使う**（#1445・決定4-16。`official_events` を渡したときだけ）。一覧は
    `stats["official_basis"]` に残る:

    - `confirmed`: bps の交差検証に落ちた第1経路のペアを公式が裏付けたもの（`_official_backs_share_move`）。倍率は
      公式の値（`cross_check="official"`）。前年の第2経路が倍率に使った株数の動き（`lag_consumed`）は使わない——
      第1経路が採ると、下の重複除去が前年のイベントを消す。公式が増資の分を残さないので純資産比チェックは要らない
    - `lagged`: 整合度で存在を認めた第2経路の組で、翌年の株数の倍率が整合度と食い違い、公式の倍率が整合度か逆算の
      比（#1447）と合うもの
    - `replaced`: 採った第1経路の倍率（株数比を定番比へ寄せた値）が公式と `OFFICIAL_MATCH_TOL` を超えて違い、公式の
      倍率へ置き換えたもの。**公式のバーが窓を覆い（`official_coverage`）、窓の公式イベントが全部会計年度の中に
      ある社だけ**——取り込みの抜けや隣の年の分割で、正しい倍率を壊さない
    """
    if official_coverage is not None and official_events is None:
        raise ValueError("official_coverage は official_events と一緒に渡す"
                         "（不在を読む相手が無いのに判定したことにしない）")
    gate = _log(min_ratio)
    coverage_start = min(v[0] for v in price_series.values()) if price_series else None
    listing_gap_rejected: list[dict] = []
    n_lagged_listing_gap = 0
    by_ec: dict[str, list[AnnualRow]] = defaultdict(list)
    for r in rows:
        by_ec[r.edinet_code].append(r)

    events: list[ShareEvent] = []
    skipped: Counter = Counter()
    candidate_ecs: set[str] = set()
    n_candidates = 0
    bps_candidate_ecs: set[str] = set()
    n_bps_candidates = 0
    bps_rejected: Counter = Counter()
    # bps 経路が「翌年の株数の動き」を倍率に使ったとき、その動きの年を覚えておく。
    # 第1経路が同じ動きを別イベントとして採っていたら、あとで畳む（#659）。
    lagged_year_of: dict[int, int] = {}          # events の添字 -> 倍率に使った翌年の year
    shares_pairs: set[tuple[str, int]] = set()   # 第1経路が採った (ec, year)
    equity_rejected: list[dict] = []
    n_equity_unknown = 0
    # 倍率の出どころが無くて採らなかった第2経路のペア（#661）。取り込み CLI の対象選びと
    # 夜間ログが読む。件数は `bps_rejected["no_lagged_row"]` と常に一致する。
    awaiting: list[dict] = []
    # 公式の不在で外した第1経路のイベント（#668）。
    absence_rejected: list[dict] = []
    # 公式を裏付け・倍率に使った組（#1445）。
    official_confirmed: list[dict] = []
    official_lagged: list[dict] = []
    official_replaced: list[dict] = []
    # 整合度照合（#751）。EPS 照合に落ちて整合度で存在を認めたペアの数・救えなかった理由・
    # 倍率が整合度と食い違って採らなかったペアの一覧。
    n_consistency_rescued = 0
    consistency_not_rescued: Counter = Counter()
    magnitude_mismatch: list[dict] = []
    # 期中の分割の分解（#756）。lag_consumed は第2経路が倍率に使った「翌年の株数の動き」の行
    # (ec, year, period_end)（決算期の変更で同じ year が 2 行ある社を取り違えない）。
    # in_period_partner は期中のイベントの添字 -> 対の第2経路のイベントの添字（重複除去で一緒に消すため）。
    # in_period_reason は分けなかった第2経路のイベントの添字 -> 理由。数えるのは重複除去の後に残った組だけ
    # （消えた組まで数えると、内訳の合計が「株数も動いた第2経路のイベント」の数と合わなくなる）。
    # 値はそのイベントの倍率＝株数の動きのうち前の年の分割の分（#1447）。
    lag_consumed: dict[tuple[str, int, Optional[str]], float] = {}
    # 追いつきを除いたから整合度で認められた第2経路のイベントの添字（#1447）。
    after_prior_lag: list[int] = []
    in_period_partner: dict[int, int] = {}
    in_period_reason: dict[int, str] = {}
    in_period_not: Counter = Counter()
    in_period_list: list[dict] = []

    for ec, rs in by_ec.items():
        # **使える行だけを先に並べる。** 翌年の株数を見るには次の行を先読みする必要があり、
        # 逐次ループのままでは書けない（`prev` は持てても `next` は持てない）。
        usable: list[AnnualRow] = []
        for cur in sorted(rs, key=lambda r: r.year):
            why = _usable(cur)
            if why:
                skipped[why] += 1
                continue
            usable.append(cur)

        series = price_series.get(ec) if price_series else None
        for i in range(1, len(usable)):
            prev, cur = usable[i - 1], usable[i]
            hole = listing_gap_in_pair(prev, cur, series, coverage_start)
            if hole is not None:
                # 旧社と新社の行を比べても分割の証拠にならない（#672）。**経路に渡す前に外す**
                # ——株数も bps も実体が替わったぶん動くので、どちらの交差検証も素通りしうる。
                listing_gap_rejected.append({
                    "edinet_code": ec, "year": cur.year, "prev_year": prev.year,
                    "prev_period_end": _iso(prev.period_end), "period_end": _iso(cur.period_end),
                    "no_price_after": hole[0], "price_back": hole[1],
                    "sh_ratio": cur.issued_shares / prev.issued_shares,
                    "bps_ratio": prev.bs_bps / cur.bs_bps,
                })
                continue
            nxt = usable[i + 1] if i + 1 < len(usable) else None
            next_crosses = (nxt is not None
                            and listing_gap_in_pair(cur, nxt, series, coverage_start) is not None)
            if next_crosses:
                nxt = None          # 別の実体の翌年行は、倍率を決める第3の信号にならない
            took = False
            sh_ratio = cur.issued_shares / prev.issued_shares
            bps_ratio = prev.bs_bps / cur.bs_bps
            if abs(_log(sh_ratio)) >= gate:
                n_candidates += 1
                candidate_ecs.add(ec)
                if abs(bps_ratio / sh_ratio - 1.0) <= bps_tol:
                    canonical, residual, kind = snap_to_canonical(sh_ratio, tol=snap_tol)
                    eq_ratio = equity_ratio(prev, cur)
                    if equity_tol is not None and eq_ratio is None:
                        n_equity_unknown += 1
                    if (equity_tol is not None and eq_ratio is not None
                            and equity_contradicts_split(sh_ratio, eq_ratio, equity_tol)):
                        # 純資産が株数と一緒に動いた＝増資（併合側なら減資）と読む（#657）。
                        # 種別はスナップしてから決めたものを残す（どの種別を落としたかが要る）。
                        equity_rejected.append({
                            "edinet_code": ec, "year": cur.year, "prev_year": prev.year,
                            "period_end": cur.period_end, "prev_period_end": prev.period_end,
                            "kind": kind, "canonical": canonical, "sh_ratio": sh_ratio,
                            "bps_ratio": bps_ratio, "equity_ratio": eq_ratio,
                        })
                    else:
                        ev = ShareEvent(
                            edinet_code=ec, year=cur.year, prev_year=prev.year,
                            gap_years=cur.year - prev.year,
                            period_end=cur.period_end, prev_period_end=prev.period_end,
                            sh_ratio=sh_ratio, bps_ratio=bps_ratio,
                            canonical=canonical, residual=residual, kind=kind,
                            source="shares", equity_ratio=eq_ratio)
                        win = event_window(ev)
                        if (official_coverage is not None
                                and window_confirmed(ev, official_coverage.get(ec))
                                and official_ratio_in_window(official_events.get(ec, ()),
                                                             win)[0] is None):
                            # 公式のバーを窓の全期間ぶん受け取ったのに企業イベントが無い＝分割ではない
                            # （#668）。深い割引の増資は形でも純資産比でも本物と分けられない（決定4-4）。
                            absence_rejected.append({
                                "edinet_code": ec, "year": cur.year, "prev_year": prev.year,
                                "kind": kind, "canonical": canonical, "sh_ratio": sh_ratio,
                                "window": win,
                            })
                        else:
                            off = _official_replacement(ev, official_events, official_coverage)
                            if off is not None:
                                official_replaced.append({
                                    "edinet_code": ec, "year": cur.year, "prev_year": prev.year,
                                    "sh_ratio": sh_ratio, "canonical": canonical, "official": off})
                                ev = ev._replace(canonical=off, residual=1.0, official_ratio=off,
                                                 kind="split" if off > 1 else "reverse")
                            events.append(ev)
                            shares_pairs.add((ec, cur.year))
                            took = True
                elif official_events is not None and (
                        ec, cur.year, _iso(cur.period_end)) not in lag_consumed:
                    off = _official_backs_share_move(prev, cur, official_events.get(ec, ()),
                                                     sh_ratio, bps_tol)
                    if off is not None:
                        events.append(ShareEvent(
                            edinet_code=ec, year=cur.year, prev_year=prev.year,
                            gap_years=cur.year - prev.year,
                            period_end=cur.period_end, prev_period_end=prev.period_end,
                            sh_ratio=sh_ratio, bps_ratio=bps_ratio, canonical=off, residual=1.0,
                            kind="split" if off > 1 else "reverse", source="shares",
                            equity_ratio=equity_ratio(prev, cur), official_ratio=off,
                            cross_check="official", consistency=consistency_ratio(prev, cur)))
                        official_confirmed.append({
                            "edinet_code": ec, "year": cur.year, "prev_year": prev.year,
                            "sh_ratio": sh_ratio, "bps_ratio": bps_ratio, "official": off})
                        shares_pairs.add((ec, cur.year))
                        took = True

            if bps_path and abs(_log(bps_ratio)) >= gate:
                n_bps_candidates += 1
                bps_candidate_ecs.add(ec)
                if took:
                    # 第1経路が同じペアを既に採った。両方が同じ実体を指しているので
                    # 2件に数えない（数えると `cumulative_factors` が比を二乗する）。
                    bps_rejected["dup_with_shares"] += 1
                    continue
                cons_raw = cons = consistency_ratio(prev, cur)
                prior_lag = lag_consumed.get((ec, cur.year, _iso(cur.period_end)))
                if cons is not None and prior_lag is not None:
                    # 当年の株数の動きは前の年の分割の追いつき。除かないと、2 年続けて期末後に分割した社で
                    # 今年のずれが打ち消されて 1 に見える（#1447・E34729 2025: 1.002 → 2.004）。
                    cons *= prior_lag
                via: Optional[str] = "eps"
                by_prior_lag = False
                eps_why = _eps_cross_check(prev, cur, bps_ratio, bps_tol)
                if eps_why is not None:
                    # 交差検証で落ちた本体。減損・大幅赤字・タグ基準の変更と、利益が大きく動いた年の
                    # 期末後分割がここへ来る。後者だけを整合度照合で救う（#751）——純資産総額は分割で
                    # 動かないので、減損・大幅赤字では bps と一緒に減り、整合度は 1 前後に留まる。
                    via = None
                    if consistency_crosscheck:
                        why = _consistency_cross_check(cons, bps_ratio, gate)
                        if why is None:
                            via = "consistency"
                            n_consistency_rescued += 1
                            by_prior_lag = _consistency_cross_check(cons_raw, bps_ratio, gate) is not None
                        else:
                            consistency_not_rescued[why] += 1
                    if via is None:
                        bps_rejected[eps_why] += 1
                        continue
                if nxt is None:
                    if next_crosses:
                        n_lagged_listing_gap += 1
                    # **翌年の株数が無い。** 最新年のイベントはここへ来る（翌年の決算がまだ
                    # 提出されていない）。公式 `AdjFactor` が窓の中にあればそれを第3の信号に
                    # する（#661）。無ければ採らずに次回へ送る＝係数表は毎晩全置換なので、
                    # 公式が入るか翌年の行が入れば自動で補正が入る（#659）。
                    cand = ShareEvent(
                        edinet_code=ec, year=cur.year, prev_year=prev.year,
                        gap_years=cur.year - prev.year,
                        period_end=cur.period_end, prev_period_end=prev.period_end,
                        sh_ratio=sh_ratio, bps_ratio=bps_ratio,
                        canonical=None, residual=bps_ratio, kind="unsnapped", source="bps",
                        cross_check=via, consistency=cons, prior_lag=prior_lag)
                    off, _ = (official_ratio_in_window(official_events.get(ec, ()),
                                                       event_window(cand))
                              if official_events is not None else (None, 0))
                    if off is None:
                        bps_rejected["no_lagged_row"] += 1
                        awaiting.append({
                            "edinet_code": ec, "year": cur.year,
                            "prev_period_end": _iso(prev.period_end),
                            "period_end": _iso(cur.period_end), "bps_ratio": bps_ratio,
                            "cross_check": via, "consistency": cons,
                        })
                    elif abs(_log(off)) < gate:
                        # 公式は窓の中で動いているが、1株指標の動きを説明するほどではない
                        # （1:1.1 の無償割当など）。`lagged_flat` と同じ理由で採らない。
                        bps_rejected["official_flat"] += 1
                    elif _log(off) * _log(bps_ratio) < 0:
                        bps_rejected["official_direction"] += 1
                    elif via == "consistency" and not _official_fits(prev, cur, cons, off, bps_tol):
                        # 整合度で存在を認めた組は、倍率が整合度か逆算の比と合うときだけ採る（決定4-10・4-17）。
                        bps_rejected["consistency_magnitude_mismatch"] += 1
                        magnitude_mismatch.append({
                            "edinet_code": ec, "year": cur.year, "prev_year": prev.year,
                            "magnitude_source": "official", "consistency": cons,
                            "magnitude": off})
                    else:
                        # **公式の比は定番比へ丸めない。** 丸めは「株数比に増資の分が混ざる」のを
                        # 切り離すための仕組みで、`AdjFactor` は株価の遡及調整に使われた係数
                        # そのもの＝F の正本である。丸めると定番比の表に無い 1:6 が 5 へ寄って
                        # F が 17% 小さく入り、1:7 は採られない（実測 2026-09-13: E38205 /
                        # E38979 / E02128）。
                        if by_prior_lag:
                            after_prior_lag.append(len(events))
                        events.append(cand._replace(
                            canonical=off, residual=1.0,
                            kind="split" if off > 1 else "reverse", official_ratio=off))
                        if in_period_decompose and abs(_log(sh_ratio)) >= gate:
                            # 公式の積は窓の中の調整を全部含む＝期中の分割が本物なら既に入っている（#756）。
                            in_period_reason[len(events) - 1] = "official_magnitude"
                else:
                    lag = nxt.issued_shares / cur.issued_shares
                    if abs(_log(lag)) < gate:
                        # 翌年も株数が動いていない。1株指標だけが動いた理由を分割だと
                        # 言い切れる材料が無いので採らない。
                        bps_rejected["lagged_flat"] += 1
                    elif _log(lag) * _log(bps_ratio) < 0:
                        # 向きが逆（bps は分割方向・株数は併合方向）。同じ事象ではない。
                        bps_rejected["lagged_direction"] += 1
                    else:
                        canonical, residual, kind = snap_to_canonical(lag, tol=snap_tol)
                        lag_off: Optional[float] = None
                        if (canonical is not None and via == "consistency"
                                and not magnitudes_agree(cons, canonical, bps_tol)):
                            # 翌年の株数には増資や翌年の分割が混ざる。公式が整合度か逆算の比と合うなら公式で
                            # 決める（#1445・#1447）。
                            lag_off, _ = official_ratio_in_window(
                                (official_events or {}).get(ec, ()),
                                pair_window(prev.period_end, cur.period_end, prior_lag=prior_lag))
                            if lag_off is not None and not _official_fits(prev, cur, cons, lag_off, bps_tol):
                                lag_off = None
                        if canonical is None:
                            bps_rejected["lagged_unsnapped"] += 1
                        elif lag_off is not None:
                            official_lagged.append({
                                "edinet_code": ec, "year": cur.year, "prev_year": prev.year,
                                "consistency": cons, "lagged_sh_ratio": lag, "official": lag_off})
                            # 株数の動きは翌年の行に入っている＝使い済みにするのは翌年の株数で決めた組と同じ。
                            lagged_year_of[len(events)] = nxt.year
                            lag_consumed[(ec, nxt.year, _iso(nxt.period_end))] = lag_off
                            if by_prior_lag:
                                after_prior_lag.append(len(events))
                            events.append(ShareEvent(
                                edinet_code=ec, year=cur.year, prev_year=prev.year,
                                gap_years=cur.year - prev.year,
                                period_end=cur.period_end, prev_period_end=prev.period_end,
                                sh_ratio=sh_ratio, bps_ratio=bps_ratio, canonical=lag_off, residual=1.0,
                                kind="split" if lag_off > 1 else "reverse", source="bps",
                                official_ratio=lag_off, cross_check=via, consistency=cons,
                                prior_lag=prior_lag))
                        elif via == "consistency" and not magnitudes_agree(cons, canonical,
                                                                           bps_tol):
                            # 整合度と翌年の株数が倍率で食い違う（翌年にもう1回分割した・翌年の株数に
                            # 増資が混ざった等）。どちらが正しいか決められないので採らない（#751）。
                            bps_rejected["consistency_magnitude_mismatch"] += 1
                            magnitude_mismatch.append({
                                "edinet_code": ec, "year": cur.year, "prev_year": prev.year,
                                "magnitude_source": "lagged_shares", "consistency": cons,
                                "magnitude": canonical, "lagged_sh_ratio": lag})
                        else:
                            # 同じ年に株数も動いていたら、期中の分割が重なっていないかを確かめる（#756）。
                            if in_period_decompose and abs(_log(sh_ratio)) >= gate:
                                if prior_lag is not None:
                                    # 前年の第2経路がこの株数の動きを倍率に使った（前年の期末後分割に
                                    # 株数が追いついた・E00066 2024）。2 回数えない。
                                    ip, why = None, "prior_lag"
                                else:
                                    ip, why = _in_period_split(
                                        prev, cur, sh_ratio=sh_ratio, bps_ratio=bps_ratio,
                                        consistency=cons, magnitude=canonical, gate=gate,
                                        bps_tol=bps_tol, snap_tol=snap_tol, equity_tol=equity_tol,
                                        official=(official_events.get(ec, ())
                                                  if official_events is not None else ()),
                                        coverage=(official_coverage.get(ec)
                                                  if official_coverage is not None else None))
                                if ip is None:
                                    in_period_reason[len(events)] = why     # 次に足す第2経路の添字
                                else:
                                    in_period_partner[len(events)] = len(events) + 1
                                    events.append(ip)
                                    in_period_list.append({
                                        "edinet_code": ec, "year": cur.year, "prev_year": prev.year,
                                        "in_period": ip.canonical, "post_period": canonical,
                                        "sh_ratio": sh_ratio, "consistency": cons,
                                        "equity_ratio": ip.equity_ratio, "cross_check": via})
                            # **倍率は `lag` から決め、`bps_ratio` / `sh_ratio` は観測値の
                            # まま残す**（あとから「当年は株数が動いていない」が読める）。
                            lagged_year_of[len(events)] = nxt.year
                            lag_consumed[(ec, nxt.year, _iso(nxt.period_end))] = canonical
                            if by_prior_lag:
                                after_prior_lag.append(len(events))
                            events.append(ShareEvent(
                                edinet_code=ec, year=cur.year, prev_year=prev.year,
                                gap_years=cur.year - prev.year,
                                period_end=cur.period_end, prev_period_end=prev.period_end,
                                sh_ratio=sh_ratio, bps_ratio=bps_ratio,
                                canonical=canonical, residual=residual, kind=kind,
                                source="bps", lagged_sh_ratio=lag,
                                cross_check=via, consistency=cons, prior_lag=prior_lag))

    # **同じ株数の動きを2回数えない。** bps 経路が翌年の動きを倍率に使い、かつ第1経路が
    # その翌年を独立したイベントとして採っていたら、`cumulative_factors` が比を二乗する
    # （`dup_with_shares` と同じ実害）。第1経路を残す側に倒すのは、株数が分割で必ず動く量で
    # 基準として素直だからである。判定はループを抜けてから——第1経路が採るかどうかは
    # 翌年のペアを処理するまで決まらない。
    prior_lag_list = [(i, events[i]) for i in after_prior_lag]
    if lagged_year_of:
        dropped = {i for i, ly in lagged_year_of.items()
                   if (events[i].edinet_code, ly) in shares_pairs}
        kept: list[ShareEvent] = []
        for i, e in enumerate(events):
            if i in dropped:
                bps_rejected["dup_lagged_with_shares"] += 1
                continue
            if in_period_partner.get(i) in dropped:
                # 対の第2経路が消えた＝期中の分割を分けた根拠（倍率 M と整合度の一致）も消える（#756）。
                in_period_not["dup_lagged_with_shares"] += 1
                in_period_list[:] = [d for d in in_period_list
                                     if (d["edinet_code"], d["year"]) != (e.edinet_code, e.year)]
                continue
            kept.append(e)
        events = kept
    else:
        dropped = set()
    # 分けなかった理由は、重複除去の後に残った第2経路のイベントだけを数える（#756）。
    in_period_not.update(r for i, r in in_period_reason.items() if i not in dropped)

    # 翌年の株数から倍率を決めたイベントを公式と突き合わせる（#661）。**イベントは変えず数えるだけ**
    # ——両方が取れる年で2つの書き手が合っているかを、毎晩追加の取得なしに測り続けるため。
    # 公式イベントが窓に無いものは数えない（取り込み前・エンバーゴ中と区別できない）。
    # 交差検証の種類ごとの内訳（#751）も持つ——整合度照合で認めたイベントの倍率が公式と合っているかを、
    # EPS 照合の分と混ぜずに読むため。
    # 期中の分割を分けた組（#756）は「期中 × 期末後」の積で比べる——公式の窓の積は両方を含むので、期末後の分
    # だけで比べると毎晩「食い違い」に数える。
    crosscheck = {"agree": 0, "disagree": 0, "disagreements": [], "by_cross_check": {}}
    if official_events is not None:
        inner = in_period_factors(events)
        for e in events:
            if e.source != "bps" or e.lagged_sh_ratio is None:
                continue
            f_in = inner.get((e.edinet_code, e.year, _iso(e.period_end)), 1.0)
            if f_in != 1.0:
                e = e._replace(canonical=e.canonical * f_in, lagged_sh_ratio=e.lagged_sh_ratio * f_in)
            m = match_event(e, official_events.get(e.edinet_code, ()))
            if m.official is None:
                continue
            by = crosscheck["by_cross_check"].setdefault(e.cross_check, {"agree": 0, "disagree": 0})
            if m.status == "agree":
                crosscheck["agree"] += 1
                by["agree"] += 1
            else:
                crosscheck["disagree"] += 1
                by["disagree"] += 1
                crosscheck["disagreements"].append({
                    "edinet_code": e.edinet_code, "year": e.year, "status": m.status,
                    "lagged": e.canonical, "official": m.official, "cross_check": e.cross_check,
                })

    bps_events = [e for e in events if e.source == "bps"]
    stats = {
        "n_candidate_pairs": n_candidates,
        "n_events": len(events),
        "n_event_companies": len({e.edinet_code for e in events}),
        "n_candidate_companies": len(candidate_ecs),
        "skipped": dict(skipped),
        "by_kind": dict(Counter(e.kind for e in events)),
        "n_gap_years_ge2": sum(1 for e in events if e.gap_years >= 2),
        "n_events_by_source": dict(Counter(e.source for e in events)),
        "bps_path": {
            "enabled": bool(bps_path),
            "n_candidate_pairs": n_bps_candidates,
            "n_candidate_companies": len(bps_candidate_ecs),
            "n_events": len(bps_events),
            "n_event_companies": len({e.edinet_code for e in bps_events}),
            "by_kind": dict(Counter(e.kind for e in bps_events)),
            "rejected": dict(bps_rejected),
            # 倍率の出どころ（#661）。official は翌年の行が無い年に公式 AdjFactor で埋めた件数。
            "magnitude_source": {
                "lagged_shares": sum(1 for e in bps_events if e.lagged_sh_ratio is not None),
                "official": sum(1 for e in bps_events if e.official_ratio is not None),
            },
            "awaiting_magnitude": awaiting,
            # 前の年の追いつきを除いたから整合度で認められた組（#1447・決定4-17）。
            "after_prior_lag": [
                {"edinet_code": e.edinet_code, "year": e.year, "factor": e.canonical, "prior_lag": e.prior_lag,
                 "sh_ratio": e.sh_ratio, "consistency": e.consistency}
                for i, e in prior_lag_list if i not in dropped],
            "official": {
                "enabled": official_events is not None,
                "crosscheck": crosscheck,
            },
            # 整合度照合（#751・決定4-10）。rescued は EPS 照合に落ちて整合度で存在を認めたペア、
            # not_rescued は救えなかった理由（そのペアは `rejected` の eps_sign / eps_mismatch にも入る）。
            # 採用・倍率待ちは同じ `events` / `awaiting_magnitude` の中の内訳で、別に数え直さない。
            "consistency": {
                "enabled": bool(consistency_crosscheck),
                "n_rescued": n_consistency_rescued,
                "not_rescued": dict(consistency_not_rescued),
                "n_events": sum(1 for e in bps_events if e.cross_check == "consistency"),
                "n_awaiting": sum(1 for a in awaiting if a.get("cross_check") == "consistency"),
                "magnitude_mismatch": magnitude_mismatch,
            },
            # 期中の分割の分解（#756・決定4-13）。数えるのは「第2経路が採った組のうち、同じ年に株数も
            # 候補ゲートを越えて動いたもの」だけで、decomposed は分けた組、not_decomposed は分けなかった理由。
            "in_period": {
                "enabled": bool(in_period_decompose),
                "n_events": sum(1 for e in events if e.source == "in_period"),
                "not_decomposed": dict(in_period_not),
                "decomposed": in_period_list,
            },
        },
        "equity": {
            "enabled": equity_tol is not None,
            "tol": equity_tol,
            "n_rejected": len(equity_rejected),
            "rejected_by_kind": dict(Counter(r["kind"] for r in equity_rejected)),
            "n_unknown": n_equity_unknown,
            "rejected": equity_rejected,
        },
        "official_absence": {
            "enabled": official_coverage is not None,
            "n_companies_with_record": len(official_coverage or {}),
            "n_rejected": len(absence_rejected),
            "rejected": absence_rejected,
        },
        # 公式を分割の裏付け・倍率に使った組（#1445・決定4-16）。
        "official_basis": {"confirmed": official_confirmed, "lagged": official_lagged,
                           "replaced": official_replaced},
        "listing_gap": {
            "enabled": price_series is not None,
            "coverage_start": coverage_start,
            "n_rejected": len(listing_gap_rejected),
            "rejected": listing_gap_rejected,
            # 第2経路が翌年の株数を先読みしようとして、そのペアが該当したので使わなかった件数。
            "n_lagged": n_lagged_listing_gap,
        },
    }
    return events, stats


def cumulative_factors(rows: Sequence[AnnualRow], events: Sequence[ShareEvent], *,
                       use_canonical: bool = True) -> dict[tuple[str, int], float]:
    """行ごとの累積歪み倍率 F。**その行より後**に起きたイベントの積だけを掛ける。

    `e.year > row.year` が正しい。`>=` にすると分割当年の行まで被害に数え、社あたり1行ずつ
    被害行数が膨らむ。当年の行は既に新株数基準の提出値なので歪んでいない。

    `use_canonical=True` では `unsnapped`（丸められない比）を**無視する**＝主集計から外す。
    上限見積りが要るときは False を渡して観測比の積を取る。
    """
    ev_by_ec: dict[str, list[ShareEvent]] = defaultdict(list)
    for e in events:
        ratio = e.canonical if use_canonical else e.sh_ratio
        if ratio is None:
            continue
        ev_by_ec[e.edinet_code].append(e._replace(canonical=ratio))

    out: dict[tuple[str, int], float] = {}
    for r in rows:
        f = 1.0
        for e in ev_by_ec.get(r.edinet_code, ()):
            if e.year > r.year:
                f *= e.canonical
        out[(r.edinet_code, r.year)] = f
    return out


def _nearer_one(ratio: float, alt: float) -> bool:
    """比 `ratio` が 1 と `alt` のどちらに近いか（対数距離）。1 側なら True。しきい値を持たない（#753）。"""
    lr = _log(ratio)
    return abs(lr) < abs(lr - _log(alt))


def basis_lags(rows: Sequence[AnnualRow], events: Sequence[ShareEvent]
               ) -> tuple[dict[tuple[str, int], float], dict[tuple[str, int], float], dict]:
    """期末後分割の年の行で、株数と1株配当の基準が1株指標より遅れる倍率（#753・ADR-0055 決定4-11）。

    戻り値は `(shares_lags, dps_lags, stats)`。辞書のキーは `(edinet_code, year)` で、**遅れのある行だけ**
    を持つ（無い行は 1.0 と読む）。

    期末後分割（第2経路・`source="bps"`）の年 Y の行は、1株指標がその期から分割後の基準に書き直されるのに、
    期末の発行済株式数は分割前のまま残る。F（`cumulative_factors`）はその行より**後**のイベントの積なので、
    この行は F=1 のまま market_cap が 1/F に出る。**遅れを F に混ぜない**のは、同じ行の per / pbr が正しい
    から（`e.year >= y` にすると per / pbr が F 倍に壊れる）。

    判定はどちらも「比が 1 と倍率のどちらに近いか」を対数で比べるだけで、しきい値を持たない:

    - 期末後分割か: 当年の発行済株式数 ÷ 前の行（`e.sh_ratio`）が 1 側なら株数は分割前のまま。F 側は期中に
      効力が生じて株数も動いた分割で、第1経路と同じく遅れは無い（実測 27 件・E05521 など）。前の行の株数も
      遅れている連続分割（E00066 2024: 前の行の遅れが追いついて株数比 2・倍率 5）も 1 側に入る。
    - 株数の遅れ: **保存された market_cap がこの行の発行済株式数で計算されている**（market_cap ÷ 株価 ÷
      株数が 1 側）ときだけ `shares_lag = F`。issued_shares が当時欠けていて純資産 ÷ BPS（分割後の基準）で
      計算した行は、もともと歪んでいない（実測 E01150 2024: market_cap ÷ 株価 = 3,582 万株・株数 911 万株）。
    - 1株配当の遅れ: 当年 ÷ 前の行が 1 側なら分割前の実額＝`dps_lag = F`、1/F 側は分割後の基準へ書き直し済み
      （実測 4 件・E04357 など）で遅れは無い。当年か前の行の配当が無ければ判定しない。div_yield は dps ÷ 株価の
      1経路でしか計算されないので、market_cap のような保存値の確かめは要らない（実測 321 行すべて整合）。
      **翌年の配当とは比べない**——分割直後の増配が多く（E00183: 144 円 → 翌年 110 円＝分割前換算 220 円）、
      分割をまたぐ比較は増配に紛れて誤る。前の行は分割前の基準なので、比べても分割をまたがない。

    **同じ year に通期行が2本ある社（決算期の変更）には入れない。** 係数表のキーは `(edinet_code, year)` で、
    遅れがどちらの行に当たるかを VIEW が区別できない（実測 E22560 2020: 3 月期は分割前の株数、12 月期は
    分割後の株数）。行は `(edinet_code, year, period_end)` で引く。

    第1経路（株数と1株指標が同じ年に動く）と登録表のスピンオフ（株数も配当の基準も動かさない）には遅れが無い。
    倍率が決まっていないイベント（`canonical` が None）は `cumulative_factors` と同じく数えない。

    **同じ年に期中の分割が重なった組（`source="in_period"`・#756・決定4-13）は、その倍率 `f_in` を除いてから
    判定する**——期中の分割は株数にも配当の基準にも既に入っているので、除かないと「株数が既に動いた」と読んで
    期末後の分の遅れが入らない（実測 E35140 2022: 株数比 2.015・期中 2・期末後 2）。株数は `sh_ratio / f_in`、
    配当は `(当年 ÷ 前の行) × f_in` を比べ、遅れの値は今までどおり期末後の分（第2経路の倍率）だけにする。
    期中の分割そのものには遅れが無い（第1経路と同じ）。

    **前の年も期末後に分割した組（`prior_lag`・#1447・決定4-17）も、その倍率を同じ形で除く**——株数の動きは前の年の
    分割の追いつきで、除かないと「株数が既に動いた」と読む（実測 E34729 2025: 株数比 2.012・前の年 2・当年 2）。
    配当は、前の行の配当が分割後の基準へ書き直し済みなら追いつきが無いので除かない（イベントは社ごとに年の順）。
    """
    dps_restated: set[tuple[str, int]] = set()
    by_row = {(r.edinet_code, r.year, _iso(r.period_end)): r for r in rows}
    n_rows_in_year = Counter((r.edinet_code, r.year) for r in rows)
    inner = in_period_factors(events)
    shares: dict[tuple[str, int], float] = {}
    dps: dict[tuple[str, int], float] = {}
    counts: Counter = Counter()
    listed: dict[str, list] = defaultdict(list)
    for e in events:
        if e.source != "bps" or e.canonical is None:
            continue
        key = (e.edinet_code, e.year)
        item = {"edinet_code": e.edinet_code, "year": e.year, "factor": e.canonical}
        # 同じ年の期中の分割（#756）の分は、株数にも配当にも既に入っている。除いてから期末後の分を見る。
        f_in = inner.get((e.edinet_code, e.year, _iso(e.period_end)), 1.0)
        # 前の年の期末後分割の追いつき（#1447）も同じ扱い＝当年の分割の分だけを見る。
        caught_up = e.prior_lag or 1.0
        if not e.sh_ratio or e.sh_ratio <= 0:
            # 検出器の行は株数が必ずある（`_usable`）ので、ここへ来るのは手で作ったイベントだけ。
            counts["shares_unknown"] += 1
            continue
        if not _nearer_one(e.sh_ratio / (f_in * caught_up), e.canonical):
            counts["shares_moved"] += 1
            continue
        if n_rows_in_year[key] > 1:
            counts["duplicate_year"] += 1
            listed["duplicate_year"].append(item)
            continue
        cur = by_row.get((e.edinet_code, e.year, _iso(e.period_end)))
        prev = by_row.get((e.edinet_code, e.prev_year, _iso(e.prev_period_end)))
        mc = cur.market_cap if cur is not None else None
        px = cur.stock_price if cur is not None else None
        sh = cur.issued_shares if cur is not None else None
        if not mc or not px or not sh or mc <= 0 or px <= 0 or sh <= 0:
            counts["mcap_missing"] += 1
        elif _nearer_one(mc * 1_000_000 / (px * sh), e.canonical):
            shares[key] = shares.get(key, 1.0) * e.canonical
            counts["shares_lag"] += 1
        else:
            counts["mcap_post_split"] += 1
            listed["mcap_post_split"].append(dict(item, market_cap=mc, stock_price=px, issued_shares=sh))
        a = prev.dps if prev is not None else None
        b = cur.dps if cur is not None else None
        if not a or not b or a <= 0 or b <= 0:
            counts["dps_missing"] += 1
            continue
        if (e.edinet_code, e.prev_year) in dps_restated:
            caught_up = 1.0     # 前の行の配当は前の年の分割後の基準。追いつきは配当には無い
        if _nearer_one(b / a * f_in * caught_up, 1.0 / e.canonical):
            dps[key] = dps.get(key, 1.0) * e.canonical
            counts["dps_lag"] += 1
        else:
            counts["dps_restated"] += 1
            dps_restated.add(key)
            listed["dps_restated"].append(dict(item, prev_dps=a, dps=b))
    stats = {
        "n_shares_lag": counts["shares_lag"],
        "n_shares_moved": counts["shares_moved"],
        "n_shares_unknown": counts["shares_unknown"],
        "n_duplicate_year": counts["duplicate_year"],
        "n_mcap_post_split": counts["mcap_post_split"],
        "n_mcap_missing": counts["mcap_missing"],
        "n_dps_lag": counts["dps_lag"],
        "n_dps_restated": counts["dps_restated"],
        "n_dps_missing": counts["dps_missing"],
        "duplicate_year": listed["duplicate_year"],
        "mcap_post_split": listed["mcap_post_split"],
        "dps_restated": listed["dps_restated"],
    }
    return shares, dps, stats


def _iso(d) -> Optional[str]:
    if d is None:
        return None
    return str(d)[:10]


def event_window(ev: ShareEvent, *, slack_days: int = 45) -> Optional[tuple[str, str]]:
    """突合に使う日付窓 (前期末 - slack, 当期末 + slack]。

    分割の効力発生日と、株数がどちらの期に計上されるかのズレを吸収するための余裕。前の年も期末後に分割した
    組（`prior_lag`）では、前の年の窓と重ならないように始まりを後ろへずらす（`pair_window`）。
    """
    return pair_window(ev.prev_period_end, ev.period_end, slack_days=slack_days, prior_lag=ev.prior_lag)


def pair_window(prev_period_end, period_end, *, slack_days: int = 45,
                prior_lag: Optional[float] = None) -> Optional[tuple[str, str]]:
    """`event_window` の中身。イベントを作る前のペアにも同じ窓を使う（#1445）。

    `prior_lag`（前の年の期末後分割の倍率）があれば、始まりを前期末 + slack（＝前の年の窓の終わり）にする。
    前の年の分割の権利落ちは前期末の前後にあり、余裕に入れると公式の積が 2 年分になる（#1447・E34729 2025:
    2024-08-29 と 2025-08-28 で 4 倍）。
    """
    p0, p1 = _iso(prev_period_end), _iso(period_end)
    if not p0 or not p1:
        return None
    return ((date.fromisoformat(p0) - timedelta(days=-slack_days if prior_lag else slack_days)).isoformat(),
            (date.fromisoformat(p1) + timedelta(days=slack_days)).isoformat())


def official_ratio_in_window(official: Sequence[tuple[str, float]],
                             window: Optional[tuple[str, str]]
                             ) -> tuple[Optional[float], int]:
    """窓 (w0, w1] の中の公式イベントを株数比へ直した値と件数。無ければ (None, 0)。

    公式の `AdjFactor` は**過去株価に掛ける係数**なので 1:2 分割は 0.5 で返る。株数比へ
    直すため逆数を取る。同一窓に複数イベントがあれば積になる（DB 側の年次比も積なので整合する）。
    突合（`match_event`）と本番の倍率決め（`detect_events`・#661）が共有する＝窓の意味を割らない。
    """
    if window is None:
        return None, 0
    w0, w1 = window
    inside = [f for d, f in official if w0 < d <= w1 and f and f > 0]
    if not inside:
        return None, 0
    prod = 1.0
    for f in inside:
        prod *= f
    return 1.0 / prod, len(inside)


def in_coverage(ev: ShareEvent, coverage: Optional[tuple[str, str]], *,
                slack_days: int = 45, mode: str = "full") -> bool:
    """公式がこのイベントを判定できるか。

    `mode="full"`（既定）は窓が契約期間へ**完全に**収まるときだけ True。公式にイベントが
    無ければ「分割は無かった」と読めるので、偽陽性率まで測れる代わりに範囲が狭い。

    `mode="partial"` は窓が契約期間と**重なって**いれば True（#659）。
    **倍率が合っているかだけを測るための緩め方**で、重なりの中で公式イベントが見つかった件
    だけを分母に数える（見つからなかった件は「分割が無かった」と「契約窓の外で起きた」を
    区別できないので分母から外す＝`match_event` が `no_official_event_partial` を返す）。

    なぜ緩める必要があるか: 第2経路の倍率は翌年の `issued_shares` から取るので、突合には
    「公式が判定できる」と「翌年の行が提出済み」の両方が要る。契約窓は直近2年なので
    full では当期末が窓の後ろ寄りのイベントしか残らず、その翌年の決算はまだ存在しない
    ——**2つの条件は full のままでは今日の時点で排他**である（実測 2026-09-12: 契約窓
    2024-06-20〜2026-06-20 に対し、窓内の bps 経路イベント 57件はいずれも最新年）。
    """
    win = event_window(ev, slack_days=slack_days)
    if win is None:
        return False
    if not coverage or not coverage[0] or not coverage[1]:
        return True
    if mode == "partial":
        return win[0] <= coverage[1] and coverage[0] <= win[1]
    return coverage[0] <= win[0] and win[1] <= coverage[1]


def bars_spans(rows: Sequence[Mapping], *, max_gap_days: int = MAX_BAR_GAP_DAYS
               ) -> list[tuple[str, str, int]]:
    """公式の日次バーを、実際に受け取った連続区間 `[(最初の日, 最後の日, 本数), ...]` へ畳む（#668）。

    **「公式にイベントが無い」と読めるのは、この区間の中だけ**である。要求した期間ではなく受け取った
    バーで決めるのは、J-Quants が扱わない社（実測 E03474・契約窓内 0 本）も `[]` で返り、
    「イベントが無い」と同じ形になるから（429 で取れなかったときは例外になり、ここへ来ない）。0 本なら `[]`。隣り合うバーの間隔が `max_gap_days`
    を超えたら区間を切る（取得漏れ・売買停止の中で起きたイベントを見落としうる）。
    """
    ds = sorted({str(r.get("Date"))[:10] for r in rows if r.get("Date")})
    out: list[tuple[str, str, int]] = []
    if not ds:
        return out
    start = prev = ds[0]
    n = 1
    for d in ds[1:]:
        if (date.fromisoformat(d) - date.fromisoformat(prev)).days > max_gap_days:
            out.append((start, prev, n))
            start, n = d, 0
        prev = d
        n += 1
    out.append((start, prev, n))
    return out


def merge_spans(spans: Iterable[Sequence[str]]) -> list[tuple[str, str]]:
    """重なる・接する区間 `(from, to)` を併合する（日付順）。**取得記録の併合の唯一の源**（#668）。

    取り込みを回すたびに区間を追記するので、同じ社に重なる区間が複数行ある。`to` の翌日から次の区間が
    始まる場合も1本にする。3要素以上の組は先頭2つだけを使う（`bars_spans` の出力をそのまま渡せる）。
    """
    out: list[list[str]] = []
    for s in sorted((str(x[0])[:10], str(x[1])[:10]) for x in spans):
        if out and date.fromisoformat(s[0]) <= date.fromisoformat(out[-1][1]) + timedelta(days=1):
            out[-1][1] = max(out[-1][1], s[1])
        else:
            out.append([s[0], s[1]])
    return [(a, b) for a, b in out]


def window_confirmed(ev: ShareEvent, spans: Optional[Sequence[Sequence[str]]], *,
                     slack_days: int = 45) -> bool:
    """イベント窓 `(w0, w1]` が、公式のバーを受け取った区間のどれか1本に完全に収まるか（#668）。

    包含の規則は `in_coverage(mode="full")` と同じ `from <= w0 and w1 <= to`。窓が週末に掛かると
    数日ぶん厳しくなるが、偽になる側は「確かめていない＝補正を残す」なので安全側である。
    `spans` は併合済み（`merge_spans`）を渡すこと——併合前の2本にまたがる窓は偽になる。
    """
    win = event_window(ev, slack_days=slack_days)
    if win is None or not spans:
        return False
    return any(str(s[0])[:10] <= win[0] and win[1] <= str(s[1])[:10] for s in spans)


def match_event(ev: ShareEvent, official: Sequence[tuple[str, float]], *,
                slack_days: int = 45, tol: float = OFFICIAL_MATCH_TOL,
                coverage: Optional[tuple[str, str]] = None,
                coverage_mode: str = "full",
                official_spans: Optional[Sequence[Sequence[str]]] = None) -> MatchResult:
    """検出したイベントを公式 `AdjFactor` と突き合わせる。

    公式の `AdjFactor` は**過去株価に掛ける係数**なので 1:2 分割は 0.5 で返る。株数比へ
    直すため逆数を取る。同一窓に複数イベントがあれば積になり、DB 側の年次比も積なので整合する。

    窓は (前期末 - slack, 当期末 + slack]。分割の効力発生日と株数の計上期のズレを吸収する。
    契約窓の外は `out_of_coverage` にして**一致率の分母から外す**（混ぜると理由なく下がる）。

    `coverage_mode="partial"` では窓と契約窓の重なりの中だけを探し、公式イベントが無ければ
    `no_official_event_partial` を返す（#659）。**この status は分母に入れない**——重なりの
    外で起きた分割は公式が返さないので、「分割が無かった」と区別できないためである。

    **`official_spans`（その社の公式バーを受け取った区間・`bars_spans` の出力）を渡すと、バーが窓を
    覆っていないときに `no_official_bars` を返す**（#668）。full 窓では窓が区間のどれにも収まらない
    とき、partial 窓ではバーが0本のとき。これも分母に入れない——J-Quants が扱わない社（実測 E03474・
    契約窓内 0 本）は「公式にイベントが無い」と同じ形で返り、#657 の全数突合はそれを偽陽性に数えていた。
    None なら従来どおり区間を見ない。
    """
    # 生比は**そのイベントの倍率を決めた量**を採る。bps 経路は #659 で倍率の出どころが
    # 翌年の株数比へ移ったので、そちらを見る（`bps_ratio` を見ると `agree_raw_only` が
    # 「もう倍率に使っていない量では合う」を数えることになり、意味が黙って壊れる）。
    # 第1経路は候補ゲート＝倍率なので `sh_ratio` のまま。
    if ev.source == "bps":
        # 翌年の株数 → 公式（#661・#1445） → bps の年次比、の順。
        raw = next(r for r in (ev.lagged_sh_ratio, ev.official_ratio, ev.bps_ratio)
                   if r is not None)
    else:
        raw = ev.sh_ratio
    detected = ev.canonical if ev.canonical is not None else raw
    win = event_window(ev, slack_days=slack_days)
    if win is None or not in_coverage(ev, coverage, slack_days=slack_days,
                                      mode=coverage_mode):
        return MatchResult(ev.edinet_code, ev.year, detected, raw,
                           None, 0, "out_of_coverage")
    w0, w1 = win
    if coverage_mode == "partial" and coverage and coverage[0] and coverage[1]:
        w0, w1 = max(w0, coverage[0]), min(w1, coverage[1])

    official_ratio, n_inside = official_ratio_in_window(official, (w0, w1))
    if official_ratio is None and official_spans is not None and (
            not official_spans if coverage_mode == "partial"
            else not window_confirmed(ev, merge_spans(official_spans), slack_days=slack_days)):
        return MatchResult(ev.edinet_code, ev.year, detected, raw, None, 0, "no_official_bars")
    if official_ratio is None:
        return MatchResult(
            ev.edinet_code, ev.year, detected, raw, None, 0,
            "no_official_event_partial" if coverage_mode == "partial"
            else "no_official_event")

    lim = _log(1 + tol)
    if abs(_log(official_ratio / detected)) <= lim:
        return MatchResult(ev.edinet_code, ev.year, detected, raw,
                           official_ratio, n_inside, "agree")
    if abs(_log(official_ratio / raw)) <= lim:
        # 生比では合うがスナップ後で外れる＝スナップが悪さをしている側。分けて数える。
        return MatchResult(ev.edinet_code, ev.year, detected, raw,
                           official_ratio, n_inside, "agree_raw_only")
    return MatchResult(ev.edinet_code, ev.year, detected, raw,
                       official_ratio, n_inside, "disagree_magnitude")


# ── 台帳（純関数）───────────────────────────────────────────────────────────────

class SplitWindow(NamedTuple):
    """分割イベントの窓。検出器の `ShareEvent` と公式 `AdjFactor` の両方をこの形へ寄せる。

    `start` は「この日より後」、`end` は「この日まで」を表す半開区間 (start, end]。
    公式イベントと登録表のスピンオフは日付が 1 点なので `start` は `end` の前日になる。
    """
    start: Optional[date]
    end: Optional[date]
    canonical: Optional[float]
    source: str             # detected | awaiting | official | spinoff（登録表・#740）
    # 公式の窓のうち、検出器も知っている分割（#1442）。"agree" は倍率が合う、"mismatch" は合わない。
    # 作る・作らないの判定には使い、`factor_after` では掛けない（検出器の窓が 1 回ぶんを持つ）。
    duplicate: Optional[str] = None


def _official_duplicates(events: Sequence, official: Sequence[tuple]) -> dict[int, str]:
    """公式イベントのうち、検出器のイベントと同じ分割を指すもの `{official の添字: "agree" | "mismatch"}`（#1442）。

    検出器は会計年度の窓、公式は権利落ち日の 1 点で同じ分割を言う。両方を掛けると F が 2 乗になる。
    **残すのは検出器の倍率**——通期の行の F（`cumulative_factors`）が使う値なので、2 種類の行の基準がそろう。

    検出したイベントごとに、倍率の合う公式イベントの組（1:2 と 1:1.5 のように続けて分割した年は 2 件）を次の順に
    探す。先の段で当てた公式は後の段に残さない＝1 つの公式イベントは 1 回しか使わない:

    1. 会計年度の中
    2. 突合（`event_window`）と同じ 45 日の余裕の中
    3. 第2経路（期末後分割）だけ、期末から翌年の期末まで。倍率を**翌年の株数**から取っている（#659）ので、その間の
       公式が同じ分割である。権利落ち日は期末の 45 日後を越えうる（実測 59〜182 日・6 社）

    合う組が無くても年度の中にある公式は同じ分割とみなして外す（"mismatch"）。年度の外にあって倍率も違うものは
    別の分割なので外さない。
    """
    # 期中の分（in_period・#756）を先に当てる。同じ年度の期末後の分（bps）が、期中の公式を先に取らないように。
    waiting = sorted((e for e in events
                      if e.canonical is not None and e.source in ("shares", "bps", "in_period")),
                     key=lambda e: (e.year, e.source == "bps"))
    out: dict[int, str] = {}

    def unmatched_in(window: Optional[tuple[str, str]]) -> list[int]:
        if window is None:
            return []
        return [i for i, (d, f) in enumerate(official)
                if i not in out and f and f > 0 and f != 1.0 and window[0] < str(d)[:10] <= window[1]]

    def within_year(e) -> Optional[tuple[str, str]]:
        return event_window(e, slack_days=0)

    def until_next_year_end(e) -> Optional[tuple[str, str]]:
        end = _as_date(e.period_end)
        if e.source != "bps" or end is None:
            return None
        return end.isoformat(), (end + timedelta(days=366)).isoformat()

    for window_of in (within_year, event_window, until_next_year_end):
        for e in list(waiting):
            idx = unmatched_in(window_of(e))
            # 多い組から試す＝窓の中の全部の積が合えばそれを採る（突合の `official_ratio_in_window` と同じ）。
            hit = next((c for n in range(len(idx), 0, -1) for c in combinations(idx, n)
                        if abs(_log(e.canonical * math.prod(official[i][1] for i in c)))
                        <= _log(1 + OFFICIAL_MATCH_TOL)), None)
            if hit:
                out.update(dict.fromkeys(hit, "agree"))
                waiting.remove(e)
    for e in waiting:
        out.update(dict.fromkeys(unmatched_in(within_year(e)), "mismatch"))
    return out


def split_windows(events: Sequence, awaiting: Sequence[dict],
                  official: Sequence[tuple]) -> list:
    """検出イベント・倍率待ち・公式 AdjFactor を 1 社ぶんの `SplitWindow` 列へ寄せる。

    3 つは形が違うだけで、言っているのは同じ「この窓の中で株数の基準が変わった」である。
    寄せておかないと、判定側が 3 通りの形を知ることになる（そのうち 1 つを足し忘れても
    もっともらしい結果が返る）。登録表のスピンオフ（#740）は検出イベントと一緒に `events` で渡り、
    権利落ち日の 1 点の窓になる。**同じ分割を検出器と公式の両方が知っていれば窓は 2 本のまま残し、
    公式の方に印を付ける**（`duplicate`・#1442）。
    """
    out: list = []
    for e in events:
        if e.source == "post_period":
            # 期日つきの公式は下の `official` の窓に、未公表の分は台帳が別の窓（`windows_by_company`）に
            # 既に入っている。ここでも窓にすると同じ分割を 2 回掛ける（#1357）。
            continue
        ex = _as_date(e.ex_date)
        if ex is not None:
            # 権利落ち日が 1 点で分かるので、公式イベントと同じ形の窓にする。会計年度全体の窓にすると、
            # その 1 年に提出日がある TTM 行まで作らない側へ倒れる。期末が無いイベント（全行が権利落ち前）
            # を下の会計年度の窓へ流すと、端の欠けた窓を `windows_overlap` が全期間と重なると読む。
            out.append(SplitWindow(ex - timedelta(days=1), ex, e.canonical, "spinoff"))
            continue
        out.append(SplitWindow(_as_date(e.prev_period_end), _as_date(e.period_end),
                               e.canonical, "detected"))
    for a in awaiting:
        out.append(SplitWindow(_as_date(a.get("prev_period_end")), _as_date(a.get("period_end")),
                               None, "awaiting"))
    duplicates = _official_duplicates(events, official)
    for i, (d, factor) in enumerate(official):
        day = _as_date(d)
        if day is None or not factor or factor == 1.0:
            continue
        # 公式は「過去株価に掛ける係数」なので 1:2 分割は 0.5。株数比へ直すため逆数を取る。
        out.append(SplitWindow(day - timedelta(days=1), day, 1.0 / factor, "official", duplicates.get(i)))
    return out

def _as_date(v) -> Optional[date]:
    if v is None or isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None

def factor_after(windows: Sequence[SplitWindow], filing_date: date) -> float:
    """TTM 行の分割補正係数 F ＝ 提出日より後にある窓の定番比の積。

    窓が提出日をまたぐイベントは呼び出し側（`ttm_composite.reject_reason`）が弾いているので、ここでは
    「丸ごと後」だけを掛ければ足りる。倍率の決まっていない窓（`canonical` が None）は
    掛けない＝通期側の `cumulative_factors(use_canonical=True)` と同じ扱いである。検出器も知っている公式の窓
    （`duplicate`・#1442）も掛けない——同じ分割が検出器の窓で 1 回入っている。
    """
    f = 1.0
    for w in windows:
        if w.canonical and not w.duplicate and w.start is not None and w.start >= filing_date:
            f *= w.canonical
    return f

@dataclass(frozen=True)
class Ledger:
    """一晩ぶんの企業イベントの知識。`build_ledger` / `compute_ledger` だけが作る。

    `official` は検出器へ渡したものと**同じ**公式イベント（保留の窓に入るものを外したあと・#739）で、
    TTM の分割窓もここから作る。読み手ごとに読み直さないのは、片方の読み手だけが登録表
    （保留の窓など）を通る状態を作らないため。
    """
    rows: list          # AnnualRow（検出器の入力＝通期行）
    events: list        # ShareEvent（検出したイベント＋登録表のスピンオフ・#740）
    stats: dict         # 検出器の内訳（夜間ログへ出す）
    factors: dict       # {(edinet_code, year): 累積 F}（F=1.0 の行も含む）
    official: dict      # {edinet_code: [(日付, AdjFactor), ...]}（検出器へ渡した公式イベント）
    # 期末後分割の年の行の基準の遅れ（#753・`basis_lags`）。{(edinet_code, year): 倍率} で、遅れのある行だけ。
    shares_lags: dict = field(default_factory=dict)
    dps_lags: dict = field(default_factory=dict)
    # catchup が残した `C ÷ AdjC`（#1357）。TTM の窓（未公表の分）に使う。
    pending: Optional[PendingAdjustments] = None

    def detected_events(self) -> list:
        """検出器が見つけたイベントだけ（登録表のスピンオフ `registry`・最新の通期より後 `post_period` を除く）。

        読み手は2つ。係数表の安全網（`rebuild_split_adjustment_factors`）は、検出が壊れた晩を登録表の
        数行に紛れさせないためにこれで数える。リークの測定（`scripts/measure_split_leak.py`）は、
        分割の層だけを作るためにこれを使う。
        """
        return [e for e in self.events if e.source not in ("registry", "post_period")]

    def factor_rows(self) -> list[dict]:
        """`split_adjustment_factors` へ書く行。F と2つの遅れが全部 1.0 の行は持たない（VIEW が COALESCE で 1.0 を埋める）。

        **F だけを見て飛ばさない**——期末後分割の年の行は F=1.0 で遅れだけが 1 でない（#753）ので、F=1.0 で
        飛ばすとこの行が捨てられる。`n_events` / `kinds` は今までどおり F の寄与だけを表す（遅れは同じ年の
        第2経路のイベント1件から来る）。

        寄与イベントの種別を行ごとに引く。**F の値は `factors` をそのまま使い、ここで積を取り直さない**
        （`tests/test_split_adjustment_factors.py` が「寄与集合の積 == factor」を照合して乖離を捕まえる）。
        """
        ev_by_ec: dict = defaultdict(list)
        for e in self.events:
            if e.canonical is not None:
                ev_by_ec[e.edinet_code].append(e)

        out = []
        for ec, year in sorted(set(self.factors) | set(self.shares_lags) | set(self.dps_lags)):
            f = self.factors.get((ec, year), 1.0)
            shares_lag = self.shares_lags.get((ec, year), 1.0)
            dps_lag = self.dps_lags.get((ec, year), 1.0)
            if f == 1.0 and shares_lag == 1.0 and dps_lag == 1.0:
                continue                      # 無補正の行は持たない（VIEW 側が COALESCE で 1.0 を埋める）
            contrib = [e for e in ev_by_ec.get(ec, ()) if e.year > year]
            out.append({
                "edinet_code": ec, "year": year, "factor": f,
                "shares_lag": shares_lag, "dps_lag": dps_lag,
                "n_events": len(contrib),
                "kinds": ",".join(sorted({e.kind for e in contrib})) or None,
            })
        return out

    def windows_by_company(self) -> dict:
        """TTM が使う分割窓 `{edinet_code: [SplitWindow, ...]}`。

        検出イベント・第2経路の倍率待ち・公式イベント・登録表のスピンオフ（#740）を社ごとに
        `split_windows` で寄せる。倍率待ちは分割そのものは起きている（倍率が決まっていないだけ）ので、
        材料の間にあれば TTM を作らない側へ効く。まだ期日の分からない調整（#1357）は「残した日より後のどこか」と
        しか言えないので、残した日より後の全期間の窓にする＝その中に提出日がある TTM は作らない側へ倒れる。
        """
        undated = {}
        if self.pending is not None and _as_date(self.pending.as_of) is not None:
            undated = {ec: SplitWindow(_as_date(self.pending.as_of), date.max, r, "official")
                       for ec, r in self.pending.ratios.items()
                       if ec not in WITHHELD_OFFICIAL_ADJUSTMENTS}
        events_by_ec: dict = defaultdict(list)
        awaiting_by_ec: dict = defaultdict(list)
        for e in self.events:
            events_by_ec[e.edinet_code].append(e)
        for a in ((self.stats.get("bps_path") or {}).get("awaiting_magnitude") or ()):
            awaiting_by_ec[a["edinet_code"]].append(a)
        return {
            ec: (split_windows(events_by_ec.get(ec, ()), awaiting_by_ec.get(ec, ()),
                               self.official.get(ec, ()))
                 + ([undated[ec]] if ec in undated else []))
            for ec in set(events_by_ec) | set(awaiting_by_ec) | set(self.official) | set(undated)
        }


def _without_withheld(official: Mapping[str, Sequence[tuple[str, float]]]) -> tuple[dict, list]:
    """公式イベントから、保留の窓（`WITHHELD_OFFICIAL_ADJUSTMENTS`・#652）に入るものを外す（#739）。

    戻り値は `(残した公式イベント, 外した一覧)`。外した結果イベントが0件になった社は辞書から消す
    （公式イベントを持たない社と同じ扱い）。一覧の形は修復スクリプトの `judge_company` が出す
    `withheld` に揃え、社コードを足したもの。
    """
    kept: dict = {}
    withheld: list = []
    for ec, evs in official.items():
        held = withheld_official_events(ec, list(evs))
        days = {d for d, _, _, _ in held}
        rest = [e for e in evs if str(e[0])[:10] not in days]
        if rest:
            kept[ec] = rest
        withheld += [{"edinet_code": ec, "date": d, "factor": f, "expected_factor": x, "reason": r}
                     for d, f, x, r in held]
    return kept, withheld


def _registered_spinoff_events(rows: Sequence[AnnualRow]) -> tuple[list, list]:
    """登録表のスピンオフ（`SPINOFF_ADJUSTMENTS`・#568）を F の寄与イベントへ直す（#740）。

    株式分配型スピンオフは発行済株式数を変えないので、検出器（株数比・bps 比）には原理的に見えない。
    一方 DB（Yahoo）は権利落ち日より前の株価に係数を掛けてあり、当時の `pl_eps` / `bs_bps` は子会社込みの
    まま＝分割と同型のバリュエーション基準の不一致が起きている。倍率は 1/係数。

    イベントの年 Y は**期末が権利落ち日以降である最初の通期行の year**。`cumulative_factors` は
    `e.year > row.year` の行にだけ掛けるので、期末が権利落ち日より前の行（Y より前の年）だけに入る。
    そのような行が無ければ Y = 最終 year + 1（既存の全行が権利落ち前）。**F が掛かる行が1行も無い登録
    （全行が権利落ち後・通期行の無い社）はイベントにしない**——TTM の材料も全部権利落ち後になり、窓が
    効く行が無い。株数も1株指標の基準も動かないので `sh_ratio` / `bps_ratio` / `residual` は 1.0。

    `SPINOFF_ADJUSTMENTS` は呼び出しのたびに読む（テストが差し替える）。戻り値は `(イベント, 夜間ログ用の一覧)`。
    """
    by_ec: dict = defaultdict(list)
    for r in rows:
        by_ec[r.edinet_code].append(r)
    events: list = []
    applied: list = []
    for ec, registered in SPINOFF_ADJUSTMENTS.items():
        rs = sorted(by_ec.get(ec, ()), key=lambda r: (r.year, _iso(r.period_end) or ""))
        if not rs:
            continue                    # 通期行の無い社（F を掛ける行が無い）
        for ex_date, factor, reason in registered:
            after = [r for r in rs if _iso(r.period_end) and _iso(r.period_end) >= ex_date]
            year = after[0].year if after else rs[-1].year + 1
            before = [r for r in rs if r.year < year]
            if not before:
                continue                # 全行が権利落ち後
            prev = before[-1]
            e = ShareEvent(
                edinet_code=ec, year=year, prev_year=prev.year, gap_years=year - prev.year,
                period_end=after[0].period_end if after else None,
                prev_period_end=prev.period_end,
                sh_ratio=1.0, bps_ratio=1.0, canonical=1.0 / factor, residual=1.0,
                kind="spinoff", source="registry", ex_date=ex_date)
            events.append(e)
            applied.append({"edinet_code": ec, "ex_date": ex_date, "factor": e.canonical,
                            "year": year, "n_rows": len({r.year for r in before}),
                            "reason": reason})
    return events, applied


def _post_period_events(rows: Sequence[AnnualRow], events: Sequence[ShareEvent],
                        official: Mapping[str, Sequence[tuple[str, float]]],
                        pending: Optional[PendingAdjustments]) -> tuple[list, dict]:
    """最新の通期より後の分割を、公式の倍率から F の寄与イベントへ直す（#1357・ADR-0055 決定4-14）。純関数。

    検出器は通期の行どうしを比べるので、分割の後の行がまだ無い社には見えない（次の本決算まで F が入らない）。
    株価は権利落ち日から分割後の単位、1 株指標と株数は分割前のままなので、per / pbr / 時価総額が分割の比だけ
    小さく出て、順位表の上位を占めた（2026-12-02 実測 101 社・M-6 の上位 10 社のうち 8 社）。

    **倍率** ＝ 期日つきの公式 `AdjFactor`（期末より後・残した日まで）の積の逆数 × 残した `C ÷ AdjC`（残した日より後）。
    残した日で必ず切る——残した日より後の期日つきを足すと同じ分割を 2 回掛ける。**例外は登録した分割**
    （`REGISTERED_SPLITS`・#1254）: 公式が行を返さない社なので残した比が無く、2 回になる相手がいない。

    **入れるのは、次を全部満たす社だけ**（迷う社には入れない。入れない理由は数えて毎晩のログへ出す）:

    - DB の株価が公式と同じ単位（`PendingAdjustments.ratios`）。公式だけが調整する企業イベント（#652 の型）と、
      株価の修復がまだの社はここで止まる。保留の窓に登録した社の未公表の分は使わない
    - 最新の通期が検出器の使える行（株数・1 株純資産がある）で、整合度（`consistency_ratio`）が倍率より 1 に近い＝
      1 株指標が分割前の基準のまま。1 株指標だけが先に書き直された期末後分割はここで止まる（その行の F は 1 が正しい）
    - その年に検出済みのイベントが無い。期末後分割（第2経路）が倍率と同じなら既に入っている。違えば 2 つ目の
      分割なのか同じ分割なのかを決められないので入れない
    - 期末が残した日より後の行（決算が出た直後の数日）では、株数も動いていないこと。期中の分割が未公表の分に
      まだ残っているので、動いていれば「既に行に入っている分割」と読む

    イベントの年は最新の通期の翌年。`cumulative_factors` は `e.year > row.year` の行に掛けるので、その社の全部の
    通期行に入る。次の通期が入れば検出器が同じ分割を見つけ、このイベントは作られなくなる（係数表は毎晩全置換）。
    """
    stats: dict = {"as_of": pending.as_of if pending else None, "n_pending": 0, "n_unverified": 0,
                   "n_events": 0, "skipped": {}, "events": [], "skipped_list": []}
    if pending is None:
        if not any(ec in REGISTERED_SPLITS for ec in official):
            return [], stats
        pending = PendingAdjustments(as_of="", ratios={}, unverified={})    # 登録した分割だけを見る
    stats["n_pending"] = len(pending.ratios)
    stats["n_unverified"] = len(pending.unverified)

    by_ec: dict = defaultdict(list)
    for r in rows:
        by_ec[r.edinet_code].append(r)
    for rs in by_ec.values():
        rs.sort(key=lambda r: (r.year, _iso(r.period_end) or ""))
    found: dict = defaultdict(list)
    for e in events:
        if e.canonical is not None and e.source in ("shares", "bps", "in_period"):
            found[(e.edinet_code, e.year)].append(e)

    skipped: Counter = Counter()
    out: list = []

    def skip(ec: str, why: str, total: Optional[float] = None) -> None:
        skipped[why] += 1
        stats["skipped_list"].append({"edinet_code": ec, "why": why, "ratio": total})

    candidates = set(pending.ratios) | set(pending.unverified) | set(official)
    for ec in sorted(candidates):
        rs = by_ec.get(ec)
        if not rs:
            continue                    # 通期行の無い社（F を掛ける行が無い）
        cur = rs[-1]
        pe = _iso(cur.period_end)
        if pe is None:
            if ec in pending.ratios:
                skip(ec, "no_period_end")
            continue
        undated = pending.ratios.get(ec)
        registered = {d for d, _, _ in REGISTERED_SPLITS.get(ec, ())} if undated is None else ()
        dated = [f for d, f in official.get(ec, ())
                 if pe < d and (d <= pending.as_of or d in registered) and f and f > 0]
        if ec in pending.unverified:
            skip(ec, "price_not_adjusted", pending.unverified[ec])
            continue
        if undated is not None and ec in WITHHELD_OFFICIAL_ADJUSTMENTS:
            skip(ec, "withheld", undated)
            undated = None
        if not dated and undated is None:
            continue
        total = undated if undated is not None else 1.0
        for f in dated:
            total /= f
        if abs(_log(total)) < _log(POST_PERIOD_MIN_RATIO):
            skip(ec, "net_one", total)
            continue
        usable = [r for r in rs if _usable(r) is None]
        if not usable or usable[-1] is not cur:
            skip(ec, "unusable_latest", total)
            continue
        # 未公表の分に、期末より前の分割が残りうる行（期日つきは必ず期末より後なので当たらない）
        late = undated is not None and pe > pending.as_of
        same_year = [e for e in found.get((ec, cur.year), ()) if late or e.source == "bps"]
        if same_year:
            base = 1.0
            for e in same_year:
                base *= e.canonical
            skip(ec, "already_on_row" if magnitudes_agree(total, base) else "ambiguous_with_detected", total)
            continue
        prev = usable[-2] if len(usable) > 1 else None
        cons = consistency_ratio(prev, cur) if prev is not None else None
        if cons is None:
            skip(ec, "no_consistency", total)
            continue
        if not _nearer_one(cons, total):
            skip(ec, "restated", total)
            continue
        if late and not _nearer_one(cur.issued_shares / prev.issued_shares, total):
            skip(ec, "moved_on_row", total)
            continue
        out.append(ShareEvent(
            edinet_code=ec, year=cur.year + 1, prev_year=cur.year, gap_years=1,
            period_end=None, prev_period_end=cur.period_end, sh_ratio=1.0, bps_ratio=1.0,
            canonical=total, residual=1.0, kind="post_period", source="post_period",
            official_ratio=total, consistency=cons))
        stats["events"].append({"edinet_code": ec, "year": cur.year + 1, "ratio": total,
                                "undated": undated, "n_dated": len(dated)})
    stats["n_events"] = len(out)
    stats["skipped"] = dict(skipped)
    return out, stats


def compute_ledger(rows: Sequence[AnnualRow], *,
                   official: Mapping[str, Sequence[tuple[str, float]]],
                   coverage: Mapping[str, Sequence[Sequence[str]]],
                   series: Mapping[str, tuple[str, Sequence[tuple[str, str]]]],
                   pending: Optional[PendingAdjustments],
                   bps_path: Optional[bool] = None,
                   consistency_crosscheck: Optional[bool] = None,
                   in_period_decompose: Optional[bool] = None,
                   post_period: Optional[bool] = None) -> Ledger:
    """検出器を回して台帳を作る。**DB に触らない**（テストはここを通す）。

    入力は `build_ledger` が DB から読むものと同じで、**どれもキーワードで必須**にしてある——
    どれかを渡し忘れても検出はもっともらしい結果を返し、測ったものが本番の係数表と別物になる。
    空で渡すのは、その入力が本当に無いときだけにする。

    - `official`: 公式イベント `{edinet_code: [(日付, AdjFactor), ...]}`。翌年の行が無い第2経路の
      倍率（#661）と、第1経路を公式の不在で外す判定（#668）に使い、TTM の分割窓にもなる。
      **保留の窓（#652）に入るものはここで外し**（#739）、外した一覧を `stats["withheld_official"]` に残す
    - `coverage`: 公式のバーを受け取った区間 `{edinet_code: [(最初のバー, 最後のバー), ...]}`。
      **併合前の生の区間でよい**（ここで `merge_spans` を通す＝併合の唯一の源）
    - `series`: 週次株価の系列（`load_price_series`）。上場廃止をまたぐペアを比べないため（#672）
    - `pending`: catchup が残した `C ÷ AdjC`（`load_pending_adjustments`・#1357）。最新の通期より後の分割の倍率に
      なり、TTM の窓にもなる。**None は「残した値が無い」**で、そのときは最新の通期より後の分割を 1 件も入れない
    - `bps_path`: None なら検出器の既定（`DEFAULT_BPS_PATH`）に従う。明示するのは前後を測り
      比べるときだけ（`scripts/measure_split_bias_oof.py`）——呼び出し側が既定を書き写すと乖離する
    - `consistency_crosscheck`: 第2経路の整合度照合（#751）。`bps_path` と同じく None なら検出器の既定
      （`DEFAULT_CONSISTENCY_CROSSCHECK`）に従い、明示するのは前後を測り比べるときだけ
      （`scripts/measure_split_valuation_bias.py verify-sources`）
    - `in_period_decompose`: 同じ年の期中の分割と期末後分割を 2 件に分ける（#756）。None なら検出器の既定
      （`DEFAULT_IN_PERIOD_DECOMPOSE`）に従い、明示するのは前後を測り比べるときだけ
      （`verify-sources --axis in-period`）

    - `post_period`: 最新の通期より後の分割を入れる（#1357）。None なら `DEFAULT_POST_PERIOD` に従い、明示するのは
      前後を測り比べるときだけ

    登録表のスピンオフ（`SPINOFF_ADJUSTMENTS`）は入力ではなく登録表から、検出の後に足す（#740）。
    F の積にも `Ledger.events`（→ 係数表の寄与種別・TTM の窓）にも入り、検出器の stats（`n_events`・
    `by_kind`）は検出だけの数のまま残る。足した一覧は `stats["registered_spinoff"]` に残す。
    """
    rows = list(rows)
    # **保留の窓（#652）に入る公式イベントは、検出器にも TTM の窓にも渡さない**（#739）。公式だけが
    # 当てる調整（新株予約権の無償割当など）で、DB の株価（実約定値）は遡及調整されていない＝F を
    # 掛ける理由が無い。外すのはここ1か所——この `official` を検出器と `Ledger` の両方へ渡すので、
    # 片方の読み手だけが登録を通る形にならない。
    official, withheld = _without_withheld(official)
    merged = {ec: merge_spans(sp) for ec, sp in coverage.items()}
    kw = {} if bps_path is None else {"bps_path": bps_path}
    if consistency_crosscheck is not None:
        kw["consistency_crosscheck"] = consistency_crosscheck
    if in_period_decompose is not None:
        kw["in_period_decompose"] = in_period_decompose
    events, stats = detect_events(rows, official_events=official, price_series=series,
                                  official_coverage=merged, **kw)
    # **登録表のスピンオフは検出の後に足す**（#740）。株数が動かないので検出器には見えないが、DB の
    # 株価は権利落ち日より前へ係数を掛けてある。足すのはここ1か所——F の積と `Ledger.events` の両方に
    # 入るので、係数表の寄与種別と TTM の窓が同じイベントから決まる。
    registered, applied = _registered_spinoff_events(rows)
    # **最新の通期より後の分割も検出の後に足す**（#1357）。検出器には比べる相手の行が無いので、公式の倍率から作る。
    post_on = DEFAULT_POST_PERIOD if post_period is None else post_period
    post, post_stats = _post_period_events(rows, events, official if post_on else {}, pending if post_on else None)
    events = events + registered + post
    # use_canonical=True（既定）＝定番比へ寄せられなかった `unsnapped` を積から外す。
    factors = cumulative_factors(rows, events)
    # 期末後分割の年の行の基準の遅れ（#753）。F と別に持つ——同じ行の per / pbr は正しい。
    shares_lags, dps_lags, lag_stats = basis_lags(rows, events)
    # 夜間ログの「公式イベントを持つ社」の数（保留の窓を外したあと＝検出器が見た社数）。
    # 検出器の stats には無いのでここで足す。
    stats["n_official_companies"] = len(official)
    # 保留の窓で外した公式イベント。外したものがどこにも届かないので、ここにしか残らない。
    stats["withheld_official"] = {
        "n_registered_companies": len(WITHHELD_OFFICIAL_ADJUSTMENTS),
        "n_withheld": len(withheld),
        "withheld": withheld,
    }
    # F に入れた登録表のスピンオフ。検出ではなく登録で決まる寄与なので、中身を毎晩のログへ出す。
    stats["registered_spinoff"] = {
        "n_registered_companies": len(SPINOFF_ADJUSTMENTS),
        "n_applied": len(applied),
        "applied": applied,
    }
    # 遅れの内訳。検出器の stats には無いのでここで足す（夜間ログが読む）。
    stats["basis_lag"] = lag_stats
    # 最新の通期より後の分割（#1357）。入れた社も入れなかった理由も毎晩のログへ出す。
    stats["post_period"] = post_stats
    return Ledger(rows=rows, events=events, stats=stats, factors=factors, official=official,
                  shares_lags=shares_lags, dps_lags=dps_lags, pending=pending)


# ── I/O ─────────────────────────────────────────────────────────────────────

def _load_annual_rows(db) -> list:
    """検出器の入力になる通期行（`AnnualRow`）を読む。

    **ORDER BY を省かない。** `detect_events` は `sorted(rs, key=lambda r: r.year)` で並べるが
    Python のソートは安定なので、**同じ year に annual 行が2本ある社**（会計期間変更。実測
    30,379 行に対し (ec, year) は 30,321＝58 組）ではペアの向きが入力順で決まる。
    無指定だと run ごとに検出結果が 1〜数件ぶれる。`period_end` まで入れて完全に決める
    （測定器の `_SQL_ANNUAL` は `edinet_code, year` までなので、この 58 組ぶんだけ
    結果が食い違いうる＝再現性を取る側を選ぶ）。
    """
    from database import FinancialRecord

    return [AnnualRow(*r) for r in db.query(
        FinancialRecord.edinet_code, FinancialRecord.year, FinancialRecord.period_end,
        FinancialRecord.issued_shares, FinancialRecord.bs_bps, FinancialRecord.pl_eps,
        FinancialRecord.dps, FinancialRecord.stock_price, FinancialRecord.per,
        FinancialRecord.pbr, FinancialRecord.div_yield, FinancialRecord.market_cap,
        # 純資産総額は第1経路の増資チェック（#657）が読む。`AnnualRow` の末尾の列なので末尾に置く。
        FinancialRecord.bs_total_equity,
    ).filter(FinancialRecord.period_type == "annual").order_by(
        FinancialRecord.edinet_code, FinancialRecord.year, FinancialRecord.period_end,
    ).all()]


def load_jquants_adj_factor_events(db) -> dict:
    """`{edinet_code: [(event_date, adj_factor), ...]}`（日付順）。検出器の `official_events` の形。

    書き手は J-Quants を叩く経路の側（夜間 catchup と `scripts/backfill_adj_factor_events.py`）で、
    台帳は**この表だけを読み J-Quants を叩かない**（外部サービスが落ちた晩に補正が静かに外れる
    経路を作らない・ADR-0055 決定4-5）。行が無いことを「分割は無かった」とは読まない。
    """
    from database import JQuantsAdjFactorEvent

    out: dict = {}
    for ec, d, f in db.query(
        JQuantsAdjFactorEvent.edinet_code, JQuantsAdjFactorEvent.event_date,
        JQuantsAdjFactorEvent.adj_factor,
    ).order_by(JQuantsAdjFactorEvent.edinet_code, JQuantsAdjFactorEvent.event_date).all():
        out.setdefault(ec, []).append((str(d)[:10], float(f)))
    return out


def load_jquants_adj_factor_coverage(db) -> dict:
    """`{edinet_code: [(first_bar_date, last_bar_date), ...]}`（日付順・**併合しない生の区間**）。

    重なる区間の併合は `merge_spans` が唯一の源で、`compute_ledger` が通す。
    """
    from database import JQuantsAdjFactorCoverage

    out: dict = {}
    for ec, d0, d1 in db.query(
        JQuantsAdjFactorCoverage.edinet_code, JQuantsAdjFactorCoverage.first_bar_date,
        JQuantsAdjFactorCoverage.last_bar_date,
    ).order_by(JQuantsAdjFactorCoverage.edinet_code, JQuantsAdjFactorCoverage.first_bar_date,
               JQuantsAdjFactorCoverage.last_bar_date).all():
        out.setdefault(ec, []).append((str(d0)[:10], str(d1)[:10]))
    return out


def load_pending_adjustments(db) -> Optional[PendingAdjustments]:
    """catchup が残した `C ÷ AdjC`（`app_settings`・#1357）を、DB の株価と照らして読む。**J-Quants を叩かない。**

    残した日の DB の終値が公式 `AdjC`（登録済みスピンオフは換算する・#568）と同じ単位かを社ごとに確かめ、違う社と
    その日の株価が無い社は `unverified` に分ける。残した日に取引の無い社は、値の日（`price_date`）の終値で確かめる
    （#1359・比は「残した日より後」の分にそろえてあるので、使う側は日付を区別しなくてよい）。まだ 1 度も残して
    いなければ None。**壊れていたら送出する**——空扱いにすると「読めない」が「分割は無かった」に化ける。
    """
    import json

    from database import KEY_JQUANTS_PENDING_ADJ, StockPriceDaily, get_setting

    raw = get_setting(db, KEY_JQUANTS_PENDING_ADJ)
    if raw is None:
        return None
    doc = json.loads(raw)
    as_of, stored = doc.get("as_of"), doc.get("ratios")
    if not as_of or not isinstance(stored, dict):
        raise ValueError(f"app_settings.{KEY_JQUANTS_PENDING_ADJ} の書式が不正（as_of / ratios が無い）")
    price_day = {ec: str(v.get("price_date") or as_of) for ec, v in stored.items()}
    closes = {(ec, str(d)[:10]): c for ec, d, c in
              db.query(StockPriceDaily.edinet_code, StockPriceDaily.trade_date, StockPriceDaily.close)
              .filter(StockPriceDaily.trade_date.in_(sorted(set(price_day.values()))),
                      StockPriceDaily.edinet_code.in_(sorted(stored))).all()} if stored else {}
    ratios: dict = {}
    unverified: dict = {}
    for ec, v in stored.items():
        ratio, adj = float(v["ratio"]), float(v["adj_close"]) * spinoff_factor(ec, price_day[ec])
        close = closes.get((ec, price_day[ec]))
        same = close is not None and adj > 0 and abs(float(close) / adj - 1.0) <= PENDING_PRICE_TOL
        (ratios if same else unverified)[ec] = ratio
    return PendingAdjustments(as_of=str(as_of), ratios=ratios, unverified=unverified)


def load_price_series(db, *, min_hole_days: int) -> dict:
    """`{edinet_code: (最初の week_start, ((空白直前の週, 空白直後の週), ...))}`。検出器の `price_series` の形（#672）。

    分割補正の検出器が「上場廃止をまたいで別の実体の行が隣り合うペア」を比べないために読む。
    上場廃止→再上場は週次株価に2つの形で現れる——系列の開始が遅い（旧社の価格が表に無い・実測
    E05714）か、系列の途中に空白がある（旧社の価格が残っている・実測 E03530）。
    空白は隣り合う週の間隔が `min_hole_days` 以上のものだけを返す（閾値は `LISTING_GAP_MIN_DAYS`）。
    週次株価を1行も持たない社は含まない＝検出器は判定できないとして今日どおり採る。

    **全行を Python へ持ってこない**（週次は約 140万行）。間隔は SQL の LAG で測り、該当する数行だけを返す。
    """
    from sqlalchemy import func, text

    from database import StockPriceWeekly

    starts = {ec: str(ws)[:10] for ec, ws in db.query(
        StockPriceWeekly.edinet_code, func.min(StockPriceWeekly.week_start),
    ).group_by(StockPriceWeekly.edinet_code).all()}
    dialect = db.bind.dialect.name if db.bind is not None else "postgresql"
    days = ("julianday(week_start) - julianday(prev_ws)" if dialect == "sqlite"
            else "week_start::date - prev_ws::date")
    holes: dict = {}
    for ec, a, b in db.execute(text(
        "SELECT edinet_code, prev_ws, week_start FROM ("
        " SELECT edinet_code, week_start,"
        "        LAG(week_start) OVER (PARTITION BY edinet_code ORDER BY week_start) AS prev_ws"
        "   FROM stock_price_weekly) t"
        " WHERE prev_ws IS NOT NULL AND " + days + " >= :d"
        " ORDER BY edinet_code, week_start"), {"d": min_hole_days}).fetchall():
        holes.setdefault(ec, []).append((str(a)[:10], str(b)[:10]))
    return {ec: (s, tuple(holes.get(ec, ()))) for ec, s in starts.items()}


def registered_split_price_state(db, edinet_code: str, ex_date: str, factor: float) -> tuple:
    """登録した分割の前の株価が、分割後の単位へ直っているか。戻り値は `(理由, 直前, 直後)`（週次の終値）。

    境目は `registered_price_step`（段差の日の登録が無ければ権利落ち日）。理由は、直っていれば None、前後どちらかの
    株価が無ければ `no_price`、前後の比が 1 より分割の比に近ければ `price_not_adjusted`、境目の前後は釣り合って
    いるのに、その前 `PRICE_STEP_LOOKBACK_WEEKS` 週の中に同じ大きさの段差があれば `step_off_ex_date`（段差が境目と
    ずれている＝段差の日を登録していない・#1451）。週は最終営業日（`trade_date`）で前後に分ける。台帳（入れて
    よいか）と修復（`scripts/repair_registered_splits.py`・直すべきか）が同じ判定を使う。
    """
    from datetime import date, timedelta

    from database import StockPriceWeekly as W

    boundary = registered_price_step(edinet_code, ex_date)
    q = db.query(W.close_last).filter(W.edinet_code == edinet_code, W.trade_date.isnot(None))
    before = q.filter(W.trade_date < boundary).order_by(W.trade_date.desc()).limit(1).scalar()
    after = q.filter(W.trade_date >= boundary).order_by(W.trade_date).limit(1).scalar()
    if not before or not after:
        return "no_price", before, after
    if not _nearer_one(after / before, factor):
        return "price_not_adjusted", before, after
    since = (date.fromisoformat(boundary) - timedelta(weeks=PRICE_STEP_LOOKBACK_WEEKS)).isoformat()
    accepted = registered_accepted_moves(edinet_code, ex_date)
    window = [c for c, d in db.query(W.close_last, W.trade_date).filter(
        W.edinet_code == edinet_code, W.trade_date >= since, W.trade_date < boundary).order_by(W.trade_date)
        if str(d)[:10] not in accepted]
    return ("step_off_ex_date" if has_same_size_step(window + [after], factor) else None), before, after


def _with_registered_splits(db, rows: Sequence[AnnualRow], official: Mapping[str, Sequence[tuple[str, float]]],
                            coverage: Mapping[str, Sequence], pending: Optional[PendingAdjustments]) -> dict:
    """公式イベントに、公式が行を返さない社の登録した分割（`REGISTERED_SPLITS`・#1254）を足して返す。

    足さないのは次の場合で、**どれも理由を警告で出す**（黙って外れると、その社だけ割安に見え続ける）:

    - `official_available`: J-Quants がその社の行を返している。公式の値と登録で同じ分割を 2 回掛けうる
    - `no_price` / `price_not_adjusted`（`registered_split_price_state`）: 株価の単位を確かめられない（分割の前に
      登録した間もここ）か、まだ分割前の単位（`scripts/repair_registered_splits.py` で直す）
    - `step_off_ex_date`（同上）: 株価の段差が権利落ち日より前にずれている。段差の日を
      `REGISTERED_SPLIT_PRICE_STEPS` へ登録してから修復する（#1451）

    通期行の無い社は、F を掛ける行が無いので何もしない。
    """
    out = {ec: list(evs) for ec, evs in official.items()}
    known = {r.edinet_code for r in rows}
    returned = set(official) | set(coverage) | (set(pending.ratios) | set(pending.unverified) if pending else set())
    for ec, splits in REGISTERED_SPLITS.items():
        if ec not in known:
            continue
        for ex_date, factor, reason in splits:
            why, before, after = registered_split_price_state(db, ec, ex_date, factor)
            if ec in returned:
                why = "official_available"
            if why:
                log.warning("分割補正係数: 登録表の分割 %s %s を入れなかった（%s）（前後の週次終値 %s → %s・%s）",
                            ec, ex_date, why, before, after, reason)
                continue
            out.setdefault(ec, []).append((ex_date, factor))
            log.info("分割補正係数: 登録表の分割 %s %s ×%.4g を公式と同じ扱いで入れた（前後の週次終値 %.6g → %.6g・%s）",
                     ec, ex_date, 1.0 / factor, before, after, reason)
    return out


def load_ledger_inputs(db) -> Optional[dict]:
    """台帳の入力（`compute_ledger` のキーワード `rows` / `official` / `coverage` / `series` / `pending`）を読む。
    annual 行が0件なら None。**書き込まない。**

    `build_ledger` と、同じ入力で設定だけ変えた台帳を並べて測る読み手（`scripts/measure_split_valuation_bias.py
    verify-sources`・#751）が共有する。**読み手ごとに入力を揃え直さない**——どれかを読み忘れても
    検出はもっともらしい結果を返し、測ったものが本番の係数表と別物になる。
    """
    rows = _load_annual_rows(db)
    if not rows:
        return None
    coverage = load_jquants_adj_factor_coverage(db)
    pending = load_pending_adjustments(db)
    return {
        "rows": rows,
        # 翌年の行が無い第2経路の倍率は、catchup が残した公式 AdjFactor から取る（#661・決定4-5）。
        # **ここでは J-Quants を叩かない**。表が空なら検出器は今日までどおり採らない側へ倒れる。
        # DB エラーは握らない（決定5）。公式が行を返さない社の登録した分割もここで足す（#1254）。
        "official": _with_registered_splits(db, rows, load_jquants_adj_factor_events(db), coverage, pending),
        # 公式のバーを社単位で受け取った区間（#668・決定4-8）。第1経路の偽陽性を「公式に分割が無い」と
        # **確かめられた**ときだけ外す。表が空なら何も外さない＝今日までどおり採る側へ倒れる。
        "coverage": coverage,
        # 上場廃止をまたいで別の実体の行が隣り合うペアを比べないための週次株価の系列（開始日と途中の
        # 空白・#672・決定4-7）。**読み忘れると判定は黙って無効になり**、定番比の 15 が E05714 型の
        # 偽陽性を入れる。
        "series": load_price_series(db, min_hole_days=LISTING_GAP_MIN_DAYS),
        # catchup が残した最新の営業日の `C ÷ AdjC`（#1357・決定4-14）。**読み忘れると、最新の通期より後に分割した
        # 社の補正が黙って全部外れる**（どの値も妥当な株価指標なのでエラーは出ない）。
        "pending": pending,
    }


def build_ledger(db, *, bps_path: Optional[bool] = None,
                 consistency_crosscheck: Optional[bool] = None,
                 in_period_decompose: Optional[bool] = None) -> Optional[Ledger]:
    """入力を読んで台帳を作る。**書き込まない。** annual 行が0件なら None。

    係数表の洗い替え（`rebuild_split_adjustment_factors`）・TTM 合成
    （`ttm_composite.rebuild_ttm_financial_records`）・補正がリークを除いたかの測定
    （`scripts/measure_split_leak.py`・#685・ADR-0055 決定7）が共有する。入力は `load_ledger_inputs` が
    読む（通期行・公式 AdjFactor・受信区間・株価系列）。
    """
    inputs = load_ledger_inputs(db)
    if inputs is None:
        return None
    return compute_ledger(inputs["rows"], official=inputs["official"],
                          coverage=inputs["coverage"], series=inputs["series"],
                          pending=inputs["pending"], bps_path=bps_path, consistency_crosscheck=consistency_crosscheck,
                          in_period_decompose=in_period_decompose)


def rebuild_split_adjustment_factors(db, *, bps_path: Optional[bool] = None,
                                     ledger: Optional[Ledger] = None) -> int:
    """`split_adjustment_factors` を作り直す。戻り値は書いた行数（F か遅れが 1.0 でない行数・#753）。

    バリュエーション基準の不一致（#655・ADR-0055）を `financial_metrics` VIEW が補正する
    ための係数表を全置換する。**毎晩作り直すのは F が行の固有値ではないから**——F は
    「その行の年より後に起きたイベントの累積積」なので、新しい分割が1件起きればその会社の
    過去全行の値が変わる。焼き付けた値は必ず陳腐化する。

    入力は `financial_records.issued_shares` と `bs_bps` と `pl_eps`（いずれも XBRL 由来）
    だけで、J-Quants の契約窓（2年）に依存しない＝2018年まで遡って復元できる。この復元は
    #654 が公式 `AdjFactor` と突合して**一致率 0.967（29/30・陰性対照の見逃し 0 社）**を
    確認した。上場廃止をまたいで別の実体の行が隣り合うペアを比べないために、週次株価の系列の開始日と
    途中の空白（`stock_price_weekly`）も読む（#672）。株数の動かない株式分配型スピンオフだけは
    登録表（`SPINOFF_ADJUSTMENTS`）から足す（#740・`kinds` は `spinoff`）。

    `ledger` はパイプラインが一晩に1回作った台帳（TTM 合成と同じもの）。渡さなければここで作る。
    `bps_path` は株数が追随しない社を拾う第2経路（#656）の ON/OFF で、**None なら検出器の既定
    （`DEFAULT_BPS_PATH`）に従う**。台帳は作った時点の `bps_path` で固まっているので、`ledger` と
    `bps_path` は同時に渡さない。**2026-09-12 時点の既定は True**で、根拠は公式 `AdjFactor` との
    一致率 0.962（25/26・陰性対照の見逃し 0 社）。倍率を `bs_bps` の年次比ではなく**翌年の
    `issued_shares` 比**から取るようにして 0.367 から上がった（#659）。第1経路の純資産総額
    チェック（#657）も同じく検出器側の `DEFAULT_EQUITY_TOL` に従う。

    **「入力が無い」と「入力はあるのに作れない」を分ける**。annual 行が0件ならスキップして
    0 を返す（初回ブートストラップ前・テストのスタブ DB）。行はあるのに係数が1件も作れない
    のは検出が壊れた側なので `RuntimeError` を上げる。**どちらの場合も既存の表には触らない**
    ——全置換の順序で「消してから失敗」にすると、補正が静かに全部外れた VIEW が残る
    （どの値も妥当な株価指標なのでエラーは出ない）。**「作れない」は検出だけで数える**（#740）——
    登録表のスピンオフの行は検出が壊れた晩にも必ず出るので、それを数えるとその数行だけで表が
    全置換され、他社の補正が静かに全部外れる。
    """
    if ledger is not None and bps_path is not None:
        raise ValueError("ledger と bps_path は同時に渡さない（台帳は作った時点の bps_path で固まっている）")
    if ledger is None:
        ledger = build_ledger(db, bps_path=bps_path)
    if ledger is None:
        # 入力そのものが無い＝初回ブートストラップ前、またはテストのスタブ DB。ここで失敗に
        # すると空の DB からの立ち上げが通らない。**「走らなかった」の検知はここではなく
        # 収集本体が担う**（annual 行が消えていれば前段がとうに失敗している）。
        log.warning("分割補正係数: annual 行が0件のためスキップした（係数表は温存）")
        return 0

    out = ledger.factor_rows()
    stats = ledger.stats
    detected = cumulative_factors(ledger.rows, ledger.detected_events())
    if not any(f != 1.0 for f in detected.values()):
        # 入力はあるのに検出から1件も作れなかった＝検出が壊れた側。**既存の表に触らず失敗する**。
        # 登録表のスピンオフの行（`out` には入る）は数えない（#740）。
        raise RuntimeError(
            "分割補正係数が1件も作れなかった（annual 行 %d / 候補ペア %s / 検出イベント %s・"
            "登録表のスピンオフ %d 件は数えない）。既存の係数表は温存する"
            % (len(ledger.rows), stats.get("n_candidate_pairs"), stats.get("n_events"),
               (stats.get("registered_spinoff") or {}).get("n_applied", 0)))

    from database import replace_split_adjustment_factors

    n = replace_split_adjustment_factors(db, out)
    db.commit()
    log.info("分割補正係数: %d 行 / %d 社 を全置換（イベント %d 件・種別 %s・経路 %s）",
             n, len({r["edinet_code"] for r in out}), stats.get("n_events"),
             stats.get("by_kind"), stats.get("n_events_by_source"))
    return _log_split_adjustment_stats(n, stats)


def _log_split_adjustment_stats(n: int, stats: dict) -> int:
    """係数表を書いたあとの内訳を夜間ログへ出す。戻り値は書いた行数をそのまま返す。"""
    bp = stats.get("bps_path") or {}
    if bp.get("enabled"):
        # 倍率待ちの残りと公式との食い違いは**毎晩出す**（#661）。倍率待ちが減らないまま
        # 公式イベント 0 社が続くなら、catchup が残せていない（あるいは表が消えた）合図。
        cc = (bp.get("official") or {}).get("crosscheck") or {}
        log.info("分割補正係数（第2経路）: 倍率の出どころ %s・倍率待ち %d 件・"
                 "公式イベントを持つ社 %d・翌年株数と公式の突合 一致 %d / 食い違い %d",
                 bp.get("magnitude_source"), len(bp.get("awaiting_magnitude") or ()),
                 stats.get("n_official_companies", 0), cc.get("agree", 0), cc.get("disagree", 0))
        for d in cc.get("disagreements") or ():
            log.info("分割補正係数（第2経路）: 公式と食い違い %s", d)
        # 整合度照合（#751）も**毎晩出す**。倍率が整合度と食い違って採らなかった組は検出ではなく
        # 保留なので、一覧が増えたら中身（翌年にもう1回分割・翌年の株数に増資が混ざる等）を確かめる。
        cs = bp.get("consistency") or {}
        if cs.get("enabled"):
            log.info("分割補正係数（第2経路・整合度照合）: EPS 照合に落ちて整合度で認めた %d 組・採用 %d 件・"
                     "倍率待ち %d 件・救えなかった内訳 %s・倍率の食い違いで採らなかった %d 件",
                     cs.get("n_rescued", 0), cs.get("n_events", 0), cs.get("n_awaiting", 0),
                     cs.get("not_rescued"), len(cs.get("magnitude_mismatch") or ()))
            for d in cs.get("magnitude_mismatch") or ():
                log.info("分割補正係数（第2経路・整合度照合）: 倍率の食い違い %s", d)
        # 期中の分割の分解（#756）も**毎晩出す**。分けた組は F を「期中 × 期末後」にするので中身を見える所に
        # 置く。株数も動いた第2経路の組が毎晩あるのに、分けた組と分けなかった理由が両方 0 なら判定が壊れている。
        ip = bp.get("in_period") or {}
        if ip.get("enabled"):
            log.info("分割補正係数（第2経路・期中分割の分解）: 分けた %d 組・分けなかった内訳 %s",
                     ip.get("n_events", 0), ip.get("not_decomposed"))
            for d in ip.get("decomposed") or ():
                log.info("分割補正係数（第2経路・期中分割の分解）: %s", d)
    # 期末後分割の年の行の基準の遅れ（#753）も**毎晩出す**。第2経路のイベントがあるのに株数の遅れが 0 件へ
    # 落ちたら判定が壊れている（2026-09-27 は第2経路 381 件のうち 341 件）。入れなかった行は根拠ごと出す。
    bl = stats.get("basis_lag") or {}
    log.info("分割補正係数（期末後分割の年の行の遅れ）: 株数 %d 行（株数が既に動いた %d・時価総額が既に"
             "分割後 %d・時価総額なし %d・同じ年に通期行が2本 %d・株数なし %d）／配当 %d 行（分割後の基準へ"
             "書き直し済み %d・配当なし %d）",
             bl.get("n_shares_lag", 0), bl.get("n_shares_moved", 0), bl.get("n_mcap_post_split", 0),
             bl.get("n_mcap_missing", 0), bl.get("n_duplicate_year", 0), bl.get("n_shares_unknown", 0),
             bl.get("n_dps_lag", 0), bl.get("n_dps_restated", 0), bl.get("n_dps_missing", 0))
    for label, k in (("時価総額が既に分割後", "mcap_post_split"),
                     ("同じ年に通期行が2本", "duplicate_year"),
                     ("配当は書き直し済み", "dps_restated")):
        for r in bl.get(k) or ():
            log.info("分割補正係数（期末後分割の年の行の遅れ）: %s %s", label, r)
    # 比べなかったペアは**毎晩出す**（#672）。週次の系列が収集の都合で遅く始まる社（2024-05-27 に
    # 225 社）や、取得の失敗で途中が抜けた社が欠損年をまたぐと本物の分割まで外しうるので、
    # 一覧が増えたら中身を確かめる。
    lg = stats.get("listing_gap") or {}
    log.info("分割補正係数: 上場廃止をまたぐペアとして比べなかった %d 件（翌年先読み %d 件）",
             lg.get("n_rejected", 0), lg.get("n_lagged", 0))
    for r in lg.get("rejected") or ():
        log.info("分割補正係数: 上場廃止をまたぐペア %s", r)
    # 公式の不在で外した第1経路も**毎晩出す**（#668）。外れる社は取り込み CLI を回したときにしか増えない
    # ので、取り込み後の最初の晩に一覧が変わっていなければ区間の書き込みか読み込みが壊れている。
    oa = stats.get("official_absence") or {}
    log.info("分割補正係数: 公式に分割が無いと確かめて外した第1経路 %d 件（取得記録のある社 %d）",
             oa.get("n_rejected", 0), oa.get("n_companies_with_record", 0))
    for r in oa.get("rejected") or ():
        log.info("分割補正係数: 公式に分割が無い第1経路 %s", r)
    # 公式を裏付け・倍率に使った組も**毎晩出す**（#1445）。2026-12-14 の実測は 9 社で、公式の記録が増えれば増える。
    # 0 件へ落ちたら、公式イベントの表か受信区間の読み込みが壊れている。
    ob = stats.get("official_basis") or {}
    log.info("分割補正係数: 公式が裏付けた第1経路 %d 件・翌年の株数の代わりに公式で決めた第2経路 %d 件・"
             "公式の倍率へ置き換えた第1経路 %d 件", *(len(ob.get(k) or ()) for k in ("confirmed", "lagged", "replaced")))
    for label, k in (("公式が裏付けた第1経路", "confirmed"), ("公式で決めた第2経路", "lagged"),
                     ("公式の倍率へ置き換えた第1経路", "replaced")):
        for r in ob.get(k) or ():
            log.info("分割補正係数: %s %s", label, r)
    # 前の年の追いつきを除いて認めた組も**毎晩出す**（#1447）。2026-12-14 の実測は 3 社で、公式の記録が無い年も
    # 含む。新しい社が出たら、2 年続けて分割したかを翌年の株数と株価で確かめる。
    apl = (stats.get("bps_path") or {}).get("after_prior_lag") or ()
    log.info("分割補正係数: 前の年の分割の追いつきを除いて認めた第2経路 %d 件", len(apl))
    for r in apl:
        log.info("分割補正係数: 追いつきを除いて認めた第2経路 %s", r)
    # 保留の窓（#652）で外した公式イベントも**毎晩出す**（#739）。外したものは F の検出にも TTM の
    # 分割窓にも届かない。登録した社のイベントが catchup の取得範囲に届くまでは 0 件が正常で、届いた
    # あとに 0 件へ戻ったら、登録の窓か台帳の読み込みが壊れている。同じ社の第1経路が上の「公式に分割が
    # 無い」で外れ、その窓にこの行の日付が入っていれば、外したのはこの登録である（`detect_events` の
    # #668 の段落）。
    wh = stats.get("withheld_official") or {}
    log.info("分割補正係数: 保留の窓で外した公式イベント %d 件（登録 %d 社）",
             wh.get("n_withheld", 0), wh.get("n_registered_companies", 0))
    for r in wh.get("withheld") or ():
        log.info("分割補正係数: 保留の窓で外した公式イベント %s", r)
    # 登録表のスピンオフ（#568）を F に入れた件数と中身も**毎晩出す**（#740）。この寄与は検出ではなく
    # 登録で決まる＝誤登録は VIEW の値をそのまま動かすので、権利落ち日・F・年・行数を見える所に置く。
    # 登録した社の通期行があるのに 0 件へ戻ったら、登録の日付か台帳の読み込みが壊れている。
    rs = stats.get("registered_spinoff") or {}
    log.info("分割補正係数: 登録表のスピンオフ %d 件を F に入れた（登録 %d 社）",
             rs.get("n_applied", 0), rs.get("n_registered_companies", 0))
    for r in rs.get("applied") or ():
        log.info("分割補正係数: 登録表のスピンオフ %s", r)
    # 最新の通期より後の分割（#1357）も**毎晩出す**。0 件へ落ちたら、残した値か台帳の読み込みが壊れている
    # （2026-12-02 の実測は 101 社）。入れなかった社は理由ごとに数え、保留と修復待ちを見分けられるようにする。
    pp = stats.get("post_period") or {}
    if pp.get("as_of") is None:
        log.warning("分割補正係数（最新の通期より後）: J-Quants の C÷AdjC が残っていない＝公式の分は 1 件も入れて"
                    "いない（#1357・登録した分割は %d 社）", pp.get("n_events", 0))
    else:
        age = (date.today() - date.fromisoformat(pp["as_of"])).days
        if age > PENDING_ADJ_STALE_DAYS:
            log.warning("分割補正係数（最新の通期より後）: 残した C÷AdjC が %d 日前（%s）で止まっている＝"
                        "新しい分割が入らない（#1357）", age, pp["as_of"])
        log.info("分割補正係数（最新の通期より後）: %d 社を F に入れた（残した日 %s・公式が調整を持つ社 %d・"
                 "DB の株価が公式と違う単位 %d・入れなかった内訳 %s）", pp.get("n_events", 0), pp["as_of"],
                 pp.get("n_pending", 0), pp.get("n_unverified", 0), pp.get("skipped"))
        log.info("分割補正係数（最新の通期より後）: 入れた社 %s",
                 ", ".join("%s×%.4g" % (e["edinet_code"], e["ratio"]) for e in pp.get("events") or ()) or "なし")
        for r in pp.get("skipped_list") or ():
            log.info("分割補正係数（最新の通期より後）: 入れなかった %s", r)
    return n
