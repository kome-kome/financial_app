"""`collect_macro_data` の**流れ**を縛る（取得の順番・待ち時間・進捗の文言・保存する行・停止）。

取得元ごとのパースは `test_collect_macro.py` が見る。ここは取得関数を全部差し替え、呼ばれた順に記録した
並びを丸ごと比べる。待ち時間は外部 API のレート制限への約束（GDELT は 5 秒に 1 回など）なので、
順番や待ちが変わっても例外は出ず、相手に絞られて初めて分かる。
"""
import asyncio
import re
from datetime import date

import collector_macro

FETCHERS = ("fetch_yahoo_history", "fetch_fred_series", "fetch_boj_series", "fetch_oecd_series",
            "fetch_esri_gdp_csv", "fetch_imf_weo_historical", "fetch_imf_weo_current",
            "fetch_estat_series", "fetch_estat_index_series", "fetch_gdelt_timeline",
            "fetch_wikimedia_pageviews", "fetch_mof_jgb_csv")

# 群ごとの最小の系列（1 群だけ 2 系列にして「群の中の番号」と「通しの番号」の違いを見えるようにする）
SMALL = {
    "MACRO_SERIES": [dict(code="Y1", name="為替", category="fx", yf_ticker="JPY=X")],
    "FRED_SERIES": [dict(code="F1", name="金利", category="rate", fred_id="DGS10", lag_days=1),
                    dict(code="F2", name="物価", category="price", fred_id="CPI")],
    "BOJ_SERIES": [dict(code="B1", name="短観", category="survey", db="CO", boj_code="T1",
                        lag_days=14, freq="quarterly")],
    "OECD_SERIES": [dict(code="O1", name="先行指数", category="cycle", dataflow="DF", series_key="JPN.M")],
    "ESRI_SERIES": [dict(code="E1", name="消費", category="gdp", esri_column="民間", lag_days=60)],
    "IMF_SERIES": [dict(code="I1", name="見通し", category="gdp", indicator="NGDP_RPCH")],
    "ESTAT_SERIES": [dict(code="S1", name="CPI", category="price", stats_data_id="0003", cd_tab="1",
                          cd_cat01="0001", cd_area="00000", lag_days=30)],
    "ESTAT_INDEX_SERIES": [dict(code="X1", name="鉱工業", category="cycle", stats_data_id="0004",
                                cd_cat01="0002")],
    "GDELT_SERIES": [dict(code="G1", name="報道", category="news", query="japan", mode="timelinetone")],
    "WIKIMEDIA_SERIES": [dict(code="W1", name="関心", category="attention", articles=["日本銀行"])],
    "MOF_SERIES": [dict(code="M1", name="国債", category="rate", mof_column=10, lag_days=1)],
}


class _Today(date):
    @classmethod
    def today(cls):
        return cls(2026, 6, 15)


class _Db:
    """MOF の最古日の問い合わせだけに答える（`oldest`）。保存は `upsert_macro_batch` の側で記録する。"""

    def __init__(self, log, oldest):
        self.log, self.oldest = log, oldest

    def query(self, *_):
        return self

    filter = query

    def scalar(self):
        return self.oldest

    def delete(self, **_):
        self.log.append("delete")
        return 1

    def commit(self):
        self.log.append("commit")


class _Client:
    """通信しない `httpx.AsyncClient`（本物は作るだけで証明書を読み、停止位置を総当たりすると遅い）。"""

    def __init__(self, **_):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


def _row(day="2026-05-01", close=1.0):
    return dict(trade_date=day, open=None, high=None, low=None, close=close, volume=None)


def trace(monkeypatch, *, cm=collector_macro, series=SMALL, keys=("k", "k"), empty=(), oldest=None,
          stop_at=None, only=None, years_back=1):
    """1 回流して（戻り値, 起きたことの並び）を返す。`empty` は 0 件を返す取得関数の名前。"""
    log, checks = [], [0]

    def recorder(name):
        async def fetch(_session, *a, **kw):
            log.append(f"{name}{a!r}{kw or ''}")
            if name == "fetch_esri_gdp_csv":
                return {} if name in empty else {s["esri_column"]: [_row()] for s in cm.ESRI_SERIES}
            if name == "fetch_imf_weo_historical":
                return {} if name in empty else {s["code"]: [_row()] for s in cm.IMF_SERIES}
            return [] if name in empty else [_row()]
        return fetch

    async def sleep(sec):
        log.append(f"sleep({sec})")

    def upsert(_db, vals):
        log.append(f"upsert{[(v['series_code'], v['series_name'], v['category'], v['trade_date']) for v in vals]}")
        return len(vals)

    def cancel_check():
        checks[0] += 1
        log.append("stop?")
        return checks[0] == stop_at

    with monkeypatch.context() as m:
        for name in FETCHERS:
            m.setattr(cm, name, recorder(name))
        for name, value in (series or {}).items():
            m.setattr(cm, name, value)
        m.setattr(cm, "FRED_API_KEY", keys[0])
        m.setattr(cm, "ESTAT_API_KEY", keys[1])
        m.setattr(cm, "date", _Today)
        m.setattr(cm, "upsert_macro_batch", upsert)
        m.setattr(cm.asyncio, "sleep", sleep)
        m.setattr(cm.httpx, "AsyncClient", _Client)
        n = asyncio.run(cm.collect_macro_data(
            _Db(log, oldest), years_back=years_back, only=only, cancel_check=cancel_check,
            on_progress=lambda i, total, msg: log.append(f"{i}/{total} {msg}")))
    return n, log


# `collect_macro_data` を表に直す前（2026-12-27）の出力をそのまま写したもの。
# 系列を足しても変わらない。変わるのは順番・待ち・文言・日付の窓を変えたときだけ。
EXPECTED = """\
stop?
fetch_yahoo_history('JPY=X', '20250615', '20260615')
0/12 [マクロ 1/12] 為替 (Yahoo Finance) 取得中
upsert[('Y1', '為替', 'fx', '2026-05-01')]
commit
1/12 [マクロ 1/12] 為替: 1件処理
stop?
1/12 [FRED 1/2] 金利 取得中
fetch_fred_series('DGS10', '2016-06-15', '2026-06-15', 1)
sleep(0.6)
upsert[('F1', '金利', 'rate', '2026-05-01')]
commit
2/12 [FRED 1/2] 金利: 1件処理
stop?
2/12 [FRED 2/2] 物価 取得中
fetch_fred_series('CPI', '2016-06-15', '2026-06-15', 0)
sleep(0.6)
upsert[('F2', '物価', 'price', '2026-05-01')]
commit
3/12 [FRED 2/2] 物価: 1件処理
stop?
3/12 [BOJ 1/1] 短観 取得中
fetch_boj_series('CO', 'T1', '201606', '202606', 14, 'quarterly')
sleep(0.5)
upsert[('B1', '短観', 'survey', '2026-05-01')]
commit
4/12 [BOJ 1/1] 短観: 1件処理
stop?
4/12 [OECD 1/1] 先行指数 取得中
fetch_oecd_series('DF', 'JPN.M', '2016-06', 0)
sleep(1.0)
upsert[('O1', '先行指数', 'cycle', '2026-05-01')]
commit
5/12 [OECD 1/1] 先行指数: 1件処理
stop?
5/12 [ESRI 1/1] GDP需要項目CSV 取得中
fetch_esri_gdp_csv()
stop?
upsert[('E1', '消費', 'gdp', '2026-06-30')]
commit
6/12 [ESRI 1/1] 消費: 1件処理
stop?
6/12 [IMF 1/1] WEO historical 取得中
fetch_imf_weo_historical()
stop?
fetch_imf_weo_current('NGDP_RPCH',)
upsert[('I1', '見通し', 'gdp', '2026-05-01'), ('I1', '見通し', 'gdp', '2026-05-01')]
commit
7/12 [IMF 1/1] 見通し: 2件処理
stop?
7/12 [e-Stat 1/1] CPI 取得中
fetch_estat_series('0003', '1', '0001', '00000', '201606000000', '202606000000', 30)
upsert[('S1', 'CPI', 'price', '2026-05-01')]
commit
8/12 [e-Stat 1/1] CPI: 1件処理
stop?
8/12 [e-Stat-idx 1/1] 鉱工業 取得中
fetch_estat_index_series('0004', '0002', 0)
upsert[('X1', '鉱工業', 'cycle', '2026-05-01')]
commit
9/12 [e-Stat-idx 1/1] 鉱工業: 1件処理
stop?
9/12 [GDELT 1/1] 報道 取得中
fetch_gdelt_timeline('japan', 'timelinetone', '20170101000000', '20260615000000')
sleep(6.0)
upsert[('G1', '報道', 'news', '2026-05-01')]
commit
10/12 [GDELT 1/1] 報道: 1件処理
stop?
10/12 [Wikimedia 1/1] 関心 取得中
fetch_wikimedia_pageviews(['日本銀行'], '20160615', '20260615')
sleep(1.0)
upsert[('W1', '関心', 'attention', '2026-05-01')]
commit
11/12 [Wikimedia 1/1] 関心: 1件処理
stop?
11/12 [MOF 1/1] 国債 全期間版 取得中
fetch_mof_jgb_csv(10,){'full': True}
fetch_mof_jgb_csv(10,){'full': False}
upsert[('M1', '国債', 'rate', '2026-05-02'), ('M1', '国債', 'rate', '2026-05-02')]
commit
12/12 [MOF 1/1] 国債: 2件処理
""".splitlines()


def test_flow_is_unchanged(monkeypatch):
    assert trace(monkeypatch) == (14, EXPECTED)


def test_every_channel_reports_no_data_and_saves_nothing(monkeypatch):
    n, log = trace(monkeypatch, empty=FETCHERS)
    assert n == 0
    assert not [x for x in log if x.startswith(("upsert", "commit"))]
    # 1 件も取れなくても、取得の並びと待ち時間は同じ（途中で打ち切らない）
    calls = ("fetch_", "sleep(")
    assert [x for x in log if x.startswith(calls)] == [x for x in EXPECTED if x.startswith(calls)]
    assert [x for x in log if x.endswith("データ無し")] == [
        x.rsplit(":", 1)[0] + " データ無し" for x in EXPECTED if x.endswith("件処理")]


def test_stops_at_every_check(monkeypatch):
    """停止は系列の境目ごとに見る。止まるまでの並びは通しの実行と同じで、次の系列には手を付けない。"""
    at = [i for i, x in enumerate(EXPECTED) if x == "stop?"]
    for k, i in enumerate(at, 1):
        n, log = trace(monkeypatch, stop_at=k)
        assert log[:-1] == EXPECTED[:i + 1], k
        done = sum(x.endswith("件処理") for x in EXPECTED[:i])
        assert log[-1] == f"{done}/12 [マクロ収集] ユーザー停止"
        assert n == sum(int(re.search(r": (\d+)件処理$", x).group(1)) for x in EXPECTED[:i]
                        if x.endswith("件処理"))


def test_channels_without_a_key_are_skipped_and_not_counted(monkeypatch):
    n, log = trace(monkeypatch, keys=("", ""))
    assert "1/8 [FRED] FRED_API_KEY 未設定のためスキップ" in log
    assert "8/8 [e-Stat] ESTAT_API_KEY 未設定のためスキップ" in log
    assert not [x for x in log if x.startswith(("fetch_fred", "fetch_estat"))]
    assert log[-1] == "8/8 [MOF 1/1] 国債: 2件処理" and n == 10


def test_mof_takes_only_the_current_month_once_the_window_is_filled(monkeypatch):
    _, log = trace(monkeypatch, only=["M1"], oldest="2020-01-01")
    assert [x for x in log if x.startswith("fetch_")] == ["fetch_mof_jgb_csv(10,){'full': False}"]
    assert "0/1 [MOF 1/1] 国債 当月版 取得中" in log
