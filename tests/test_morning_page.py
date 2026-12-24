"""朝の推奨（/morning）の 1 画面目の約束（#1214・#1539）。

主役は「見直しの時期か」と「元データは新しいか」の 2 行と、今日の売買候補。データに問題が無い朝に、鮮度カード 7 枚
（「夜間バッチ」は 8 行）が開いたままだと、毎朝スクロールが 1 回要る。読み込み中の枠が注意色だと、毎朝 5〜8 秒
「注意？」に見える。どちらも**破っても画面は壊れず、失敗として現れない**ので、ここで縛る。

API 側（判定そのもの）は `tests/test_morning.py`。ここは画面のファイルだけを読む。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from tests import page_js

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "templates" / "morning.html").read_text(encoding="utf-8")
JS = (ROOT / "static" / "js" / "morning.js").read_text(encoding="utf-8")
CSS = "\n".join(re.findall(r"<style[^>]*>(.*?)</style>", HTML, flags=re.S))


def _func(name: str) -> str:
    """morning.js の関数 1 つの中身。無ければ、その名前で落とす。"""
    m = re.search(rf"^(?:async )?function {name}\(.*?\n\}}", JS, flags=re.S | re.M)
    assert m, f"morning.js に {name} が無い"
    return m.group(0)


class TestLoadingVerdictIsNeutral:
    def test_initial_box_is_not_a_status_colour(self):
        box = re.search(r'<div class="([^"]*)" id="verdict"[^>]*>', HTML)
        assert box, "判定の枠（#verdict）を拾えない"
        classes = box.group(1).split()
        assert "verdict-loading" in classes, classes
        assert not {"verdict-warn", "verdict-alert", "verdict-fresh"} & set(classes), (
            f"読み込み中の枠に状態色を付けない（毎朝「注意？」に見える）: {classes}")

    def test_loading_style_uses_neutral_tokens(self):
        rule = re.search(r"\.verdict-loading\s*\{([^}]*)\}", CSS)
        assert rule, ".verdict-loading の CSS が無い"
        assert "--bg-elevated" in rule.group(1), rule.group(1)
        assert "--status-" not in rule.group(1), "中立色に状態色のトークンを使わない"
        head = re.search(r"\.verdict-loading\s+\.verdict-head\s*\{([^}]*)\}", CSS)
        assert head and "--status-" not in head.group(1)

    def test_a_failed_load_does_not_stay_neutral(self):
        """取得に失敗したら赤にする（判定を出せなかった＝発注の根拠が無い）。"""
        catch = JS[JS.index("} catch (e) {"):]
        assert "verdict verdict-alert" in catch


class TestTwoLineVerdict:
    """判定は「見直しの時期か」と「元データは新しいか」の 2 行（#1539・ADR-0091）。"""

    BODY = re.search(r"function renderVerdict\(.*?\n\}", JS, flags=re.S)

    def test_no_screen_says_it_is_fine_to_order_or_to_review_every_night(self):
        """データが新しいことは、買ってよいことではない。売買の見直しは 3 か月ごとで、毎晩の更新の後ではない。"""
        pages = [*(ROOT / "templates").glob("*.html"), *(ROOT / "static" / "js").glob("*.js")]
        assert len(pages) > 10
        found = [(p.name, old) for p in pages
                 for old in ("問題ありません）", "参考にして問題ありません", "予測が更新されてから")
                 if old in p.read_text(encoding="utf-8")]
        assert not found, found

    def test_the_review_line_comes_first(self):
        order = [HTML.index(s) for s in ('id="verdict-review"', 'id="verdict-head"', 'id="verdict-reasons"')]
        assert order == sorted(order), order
        assert self.BODY and "getElementById('verdict-review')" in self.BODY.group(0)
        assert "renderVerdict(d.freshness, d.review)" in JS

    def test_green_box_means_the_review_window_is_open(self):
        """毎日緑だと、文を変えても「買ってよい」に見える。時期の外は中立の面にし、データの行の文字だけ緑にする。"""
        assert re.search(r"'fresh'\s*&&\s*!review\.open\s*\?\s*'verdict-idle'", self.BODY.group(0)), self.BODY.group(0)
        box = re.search(r"\.verdict-idle\s*\{([^}]*)\}", CSS)
        assert box and "--bg-elevated" in box.group(1) and "--status-" not in box.group(1)

    def test_a_failed_load_does_not_leave_the_review_line(self):
        """取得に失敗した回に、前に読んだ「見直しの時期です」を残さない。"""
        catch = JS[JS.index("} catch (e) {"):]
        assert re.search(r"getElementById\('verdict-review'\)\.textContent = ''", catch)


class TestFreshnessFoldFollowsTheVerdict:
    def test_details_start_closed(self):
        tag = re.search(r'<details class="fresh-details" id="fresh-details"([^>]*)>', HTML)
        assert tag, "鮮度の詳細（#fresh-details）を拾えない"
        assert not re.search(r"\bopen\b", tag.group(1)), (
            "既定は閉じておく（読み込み中に空の枠を見せない。開くのは注意・警告のときだけ）")

    def test_fold_is_not_decided_by_width(self):
        assert "matchMedia" not in JS, (
            "鮮度の開閉を幅で決めない（デスクトップ幅でも、問題なしの朝は売買候補を 1 画面目に入れる）")

    def test_fold_is_decided_by_the_verdict(self):
        fn = re.search(r"function syncFreshFold\(verdict\)\s*\{(.*?)\n\}", JS, flags=re.S)
        assert fn, "syncFreshFold が無い"
        body = fn.group(1)
        assert re.search(r"\.open\s*=\s*verdict\s*!==\s*'fresh'", body), body
        # 判定が前回と同じなら触らない（プリセットを選び直すたびに、人が開いた詳細を閉じない）
        assert re.search(r"if\s*\(\s*verdict\s*===\s*lastVerdict\s*\)\s*return", body), body
        assert "syncFreshFold(d.freshness.overall_verdict)" in JS

    def test_the_one_line_summary_stays_visible_when_folded(self):
        """畳んでも状態が分かるのは、<summary> に 1 行の要約（✓ / ! / ×）を描いているから。"""
        summary = re.search(r'<details class="fresh-details".*?<summary>(.*?)</summary>', HTML, flags=re.S).group(1)
        assert '<h2 class="section-title">データ鮮度</h2>' in summary and 'id="fresh-chips"' in summary
        assert "getElementById('fresh-chips')" in JS and "freshChip(" in JS

    def test_every_judged_input_is_on_the_screen(self):
        """判定に効く項目が、要約の 1 行にもカードにも出る（出ないと、黄や赤の原因を画面で探せない）。"""
        from tests.test_morning import BLOCKS
        body = re.search(r"function renderFreshness\(f\)\s*\{(.*?)\n\}", JS, flags=re.S).group(1)
        assert not [k for k in BLOCKS if not re.search(rf"\bf\.{k}\b", body)]
        chips, cards = body.split("getElementById('fresh-grid')")
        assert chips.count("freshChip(") == len(BLOCKS)
        assert cards.count("freshCard(") + cards.count("batchCard(") == len(BLOCKS)


class TestMacroCard:
    """マクロ系列のカードの下の文（`macroSub`）。画面の関数をそのまま動かして確かめる。"""

    IIP = {"code": "JP_IIP", "last": "2026-04-30"}
    CASES = {
        "healthy": {"level": "fresh", "worst": [], "excluded_used": []},
        "excluded_but_read": {"level": "fresh", "worst": [], "excluded_used": [IIP]},
        "bad_wins": {"level": "alert", "worst": [{"code": "VIX", "last": None}], "excluded_used": [IIP]},
        "older_response": {"level": "fresh", "worst": []},
        "unknown": {"level": "unknown", "worst": [], "excluded_used": []},
        "empty": {},
        "escaped": {"level": "alert", "worst": [{"code": "<b>", "last": None}]},
    }

    def test_what_the_card_says(self):
        got = page_js.run("\n".join([
            page_js.source("common.js", "esc"), page_js.source("morning.js", "macroSub"),
            f"const cases = {json.dumps(self.CASES)};",
            "console.log(JSON.stringify(Object.fromEntries("
            "Object.entries(cases).map(([k, m]) => [k, macroSub(m)]))));"]))
        healthy = "既定モデルが使う系列はすべて健全"
        assert got["healthy"] == got["older_response"] == got["empty"] == healthy
        # 除外した系列をモデルが読んでいる間は、系列と最終日を出し、「すべて健全」と書かない
        assert "JP_IIP(2026-04-30)" in got["excluded_but_read"] and "すべて健全" not in got["excluded_but_read"]
        assert got["bad_wins"] == "VIX(欠測)"               # 不良があればそちらを出す
        assert got["unknown"] == "判定できませんでした"      # 判定できない日に「健全」と書かない
        assert got["escaped"] == "&lt;b&gt;(欠測)"

    def test_the_verdict_does_not_count_an_excluded_series_as_up_to_date(self):
        """一番上の判定の文も、除外した系列を「遅れていない」に含めない（カードは畳まれていて見えない）。"""
        cases = [{"excluded_used": []}, {"excluded_used": [self.IIP]}, {}]
        plain, excluded, older = page_js.run("\n".join([
            page_js.source("common.js", "esc"),
            page_js.source("morning.js", "VERDICT_TEXT", "fmtMonthDay", "renderVerdict"),
            "const els = {}; const document = { getElementById: id => els[id] || (els[id] = {}) };",
            f"const cases = {json.dumps(cases)};",
            "console.log(JSON.stringify(cases.map(macro => {"
            " renderVerdict({ overall_verdict: 'fresh', reasons: [], macro }, { open: false, start: '2027-02-26' });"
            " return els['verdict-reasons'].innerHTML; })));"]))
        assert "更新が遅れていません</li>" in plain and plain == older
        assert "更新が遅れていません（判定から除外したマクロ 1 系列を除く）</li>" in excluded


class TestTradeCandidates:
    """今日の売買候補（#1228）。実際の売買に使う一覧を、参考のランキングの上に並べる。

    配線が外れても画面は壊れず「読み込み中…」のまま残るだけ＝失敗として現れない。
    """

    BLOCK = JS[JS.index("// ── 今日の売買候補"):JS.index("// data-change 属性を持つコントロール")]

    def test_candidates_sit_above_the_preset_ranking(self):
        """判定・鮮度のすぐ下に置く（2026-11-14 に決定。ランキングの下では送らないと見えない）。"""
        order = [HTML.index(s) for s in (
            'id="fresh-details"', ">今日の売買候補<", 'id="rank-details"')]
        assert order == sorted(order), order

    def test_every_element_the_script_fills_exists(self):
        ids = set(re.findall(r"getElementById\('(cand-[\w-]+)'\)", self.BLOCK))
        for key in ("enet", "gbdt"):
            ids |= {f"cand-{key}-asof", f"cand-{key}-body"}
        missing = [i for i in sorted(ids) if f'id="{i}"' not in HTML]
        assert len(ids) >= 6 and not missing, missing

    def test_reads_the_saved_scores_of_both_models_and_the_ledger_holdings(self):
        assert "name: 'macro_enet'" in self.BLOCK and "name: 'macro_gbdt'" in self.BLOCK
        assert "/saved?limit=${CAND_TOP_K}" in self.BLOCK
        assert "'/api/portfolio/sell-candidates'" in self.BLOCK
        assert re.search(r"const CAND_TOP_K = 10;", self.BLOCK), "運用の単位は 1 モデルの上位 10 社（ADR-0070）"

    def test_one_failed_request_does_not_blank_the_others(self):
        assert "Promise.allSettled(" in self.BLOCK

    def test_candidates_load_once_and_not_on_preset_change(self):
        """別の並びなので、プリセット・件数を選び直しても読み直さない。"""
        assert JS.count("loadCandidates()") == 2          # 定義と、最後の 1 回の呼び出し
        assert JS.rstrip().endswith("loadCandidates();")

    def test_mu_is_shown_beside_the_ranking_not_mixed_into_it(self):
        """μ̂ を財務指標の点数へ混ぜない（混ぜるなら昇格ゲートが要る・ADR-0030）。"""
        call = re.search(r"apiFetch\(`/api/morning\?([^`]*)`\)", JS)
        assert call and "mu" not in call.group(1) and "weights" not in call.group(1), call.group(0)

    def test_stale_scores_are_flagged_where_the_list_is(self):
        assert "markMuAsof('enet', (d.freshness.mu || {}).level)" in JS
        assert "markMuAsof('gbdt', (d.freshness.mu_gbdt || {}).level)" in JS
        assert re.search(r"\.cand-asof\.stale-asof\s*\{[^}]*--status-warn-text", CSS)

    def test_each_list_says_how_often_it_is_updated(self):
        """M-2 の基準日は 1 か月近く前でも正常。間隔を添えないと、止まっているように見える。"""
        models = re.search(r"const CAND_MODELS = \[(.*?)\];", JS, flags=re.S).group(1)
        assert re.findall(r"cycle: '([^']+)'", models) == ["毎晩更新", "約 1 か月ごとに更新"]
        body = re.search(r"function renderBuyCandidates\(.*?\n\}", JS, flags=re.S).group(0)
        assert "cycle" in body

    def test_check_marks_never_hold_back_the_lists(self):
        """買う前の確認の印（#1540）は、表を描いた後に別に読む。待つと、印の失敗で一覧まで出なくなる。"""
        load = self.BLOCK[self.BLOCK.index("async function loadCandidates()"):]
        assert load.index("renderBuyCandidates(CAND_MODELS[1]") < load.index("markBuyChecks(")
        assert "await markBuyChecks" not in self.BLOCK
        assert "/api/buy-checks?codes=${codes.join(',')}" in self.BLOCK

    def test_marks_are_placed_only_in_the_buy_lists(self):
        body = re.search(r"function renderBuyCandidates\(.*?\n\}", JS, flags=re.S).group(0)
        assert 'data-check="${esc(r.edinet_code)}"' in body and JS.count("data-check=") == 1

    def test_missing_marks_are_not_shown_as_cleared(self):
        """印が無い会社は「当てはまらない」と読める。読めなかったことを、表のすぐ下に書く。"""
        mark = re.search(r"async function markBuyChecks\(.*?\n\}", JS, flags=re.S).group(0)
        failed = mark[mark.index("catch"):]
        assert "確認済みという意味ではありません" in failed and "stale-asof" in failed
        assert "|| NO_CHECK" in mark, "判定が返らなかった会社にも印を付ける"
        assert re.search(r'id="cand-check-note" role="status"', HTML)
        order = [HTML.index(f'id="{i}"') for i in ("cand-gbdt-body", "cand-check-note", "cand-sell-title")]
        assert order == sorted(order), order

    def test_only_the_marks_to_pass_on_use_the_warning_colour(self):
        assert re.search(r"\.cand-tag-stop\s*\{[^}]*--status-warn-bg[^}]*--status-warn-text", CSS)
        assert not re.search(r"\.cand-tag-check\s*\{[^}]*--status-", CSS)

    def test_sell_card_links_to_where_trades_are_recorded(self):
        assert 'class="cand-more" href="/analysis?tab=sell_ranking"' in HTML

    def test_the_link_names_the_judgement_before_the_records(self):
        """行き先の画面は入力と判定が先頭で、売買の記録は下にたたんである（#1543）。"""
        text = re.search(r'<a class="cand-more"[^>]*>([^<]+)</a>', HTML).group(1)
        assert text.index("判定") < text.index("記録"), text

    def test_empty_sell_list_says_it_can_be_judged_without_records(self):
        """売買の記録は任意。「記録すると出ます」とだけ書くと、記録しないと判定できないように読める（#1543）。"""
        empty = re.search(r"if \(!d\.n_holdings\) \{(.*?)\n  \}", JS, flags=re.S).group(1)
        assert "記録が無くても" in empty and "貼" in empty
        assert "ここにも判定が出ます" in empty, "貼れば、この表にも出る（#1553）"
        plugin = (ROOT / "plugins" / "sell_ranking.py").read_text(encoding="utf-8")
        label = re.search(r'^    label = "([^"]+)"', plugin, flags=re.M).group(1)
        assert f"「{label}」" in empty, "行き先は、分析画面の左に出る名前で書く"


class TestPastedHoldings:
    """売買の記録に保有が無いときは、分析画面に貼った保有の控えで判定する（#1553）。

    控えはブラウザの中だけにあるので、サーバーのテストでは配線の外れを拾えない。外れても画面は
    「保有がまだ入っていません」と出るだけ＝失敗として現れない。
    """

    def test_the_buy_lists_never_wait_for_the_judgement(self):
        """売りの判定は数秒かかる。待つと、遅い日・失敗した日に買い候補まで出なくなる。"""
        load = _func("loadCandidates")
        before = load[:load.index("renderBuyCandidates(")]
        assert re.findall(r"await (\w+)", before) == ["buying"], "買い候補を描く前に待つのは、買い候補の読み込みだけ"
        buying = re.search(r"const buying = (.*?);\n", before, flags=re.S).group(1)
        assert "CAND_MODELS" in buying and "sell" not in buying.lower()
        # サーバーは頼まれた順に処理する。買い候補を先に頼み、判定もすぐ始める（買い候補の後まで待たない）
        order = [before.index(s) for s in ("const buying", "loadSellCandidates()", "await buying")]
        assert order == sorted(order), order
        assert "await sell" not in load

    def test_the_copy_is_used_only_when_the_ledger_was_read_and_is_empty(self):
        sell = _func("loadSellCandidates")
        ledger, run = sell.index("'/api/portfolio/sell-candidates'"), sell.index("'/api/plugins/sell_ranking/run'")
        guard = sell[ledger:run]
        assert "!sell.value.n_holdings" in guard and "savedSellHoldings()" in guard
        assert "status === 'fulfilled'" in guard, (
            "記録を読めなかったときは、控えで代わりに判定しない（違う保有の判定を黙って出すことになる）")

    def test_holdings_travel_in_the_body_never_in_the_url(self):
        """URL はサーバーのアクセスログに残る。"""
        sell = _func("loadSellCandidates")
        assert "method: 'POST'" in sell and "body: JSON.stringify({ holdings: " in sell
        assert not re.search(r"[?&]holdings=", JS)

    def test_only_lines_read_as_codes_count_as_holdings(self):
        """読めない行も数えると、証券コードが 1 つも無い控えを「貼った保有 2 銘柄」と言ってしまう。"""
        assert "n_holdings: rk.count + rk.not_found.length }" in _func("loadSellCandidates")
        assert "証券コードを読み取れませんでした" in _func("renderSellCandidates")

    def test_every_message_says_whose_holdings_and_when(self):
        """貼った保有は、売買した後に貼り直していないと古い。どちらの保有か・いつ入れたかを必ず出す。"""
        source = _func("sellSource")
        for words in ("売買の記録の保有", "分析画面に貼った保有", "に入力", "入力した日は分かりません", "貼り直してください"):
            assert words in source, words
        assert "sellSource(" in _func("loadSellCandidates"), "判定している間も出す"
        body = _func("renderSellCandidates")
        heads = re.findall(r"(?:failed\(|parts = \[)([^\n]*)", body)
        assert len(heads) >= 4 and all("sellSource(pasted" in h for h in heads), heads
        assert "売買の記録の売り判定を取得できませんでした" in body, "記録の側が読めなかったことも、名指しする"

    def test_a_failure_does_not_read_as_not_holding(self):
        """判定できなかった日は「保有中」の印が 1 つも付かない。黙っていると「どれも持っていない」と読める。"""
        failed = re.search(r"const failed = .*?\n  \};", _func("renderSellCandidates"), flags=re.S).group(0)
        assert "「保有中」の印も付いていません" in failed

    def test_held_marks_are_filled_in_after_the_judgement(self):
        buy = _func("renderBuyCandidates")
        assert 'data-held="${esc(r.sec_code)}"' in buy and JS.count("data-held=") == 1
        assert "保有中" not in buy, "買い候補を描く時点では、まだ保有が分からない"
        assert "[data-held]" in _func("markHeld")
        load = _func("loadCandidates")
        assert load.index("renderBuyCandidates(CAND_MODELS[1]") < load.index(".then(markHeld)")

    def test_a_kept_stock_is_not_shown_as_a_plain_sell(self):
        """SBI の CSV なら口座が分かる。札だけだと、持ち続ける NISA の株にも朝の画面だけが「売却」と出る。"""
        body = _func("renderSellCandidates")
        assert "input_format === 'sbi'" in body and "n_policy_sell" in body
        made = re.search(r"const (\w+) = bySbi && r\.action === 'SELL' \? [^;]*r\.policy_action", body)
        assert made and f"${{{made.group(1)}}}</td>" in body, "作った文を、会社名の欄に入れる"


class TestBaselineReference:
    """単純な基準線の上位 10 社（参考・#1436 / ADR-0087）。

    買い候補と紛れると、新しい事前登録をせずに乗り換えることになる。紛れても画面は壊れないので、ここで縛る。
    """

    BOX = re.search(r'<details class="[^"]*\bcand-ref\b[^"]*" id="cand-baseline"([^>]*)>(.*?)</details>', HTML, flags=re.S)
    RENDER = re.search(r"function renderBaseline\(.*?\n\}", JS, flags=re.S)
    LOAD = re.search(r"async function loadCandidates\(\).*?\n\}", JS, flags=re.S)

    def test_starts_folded_below_the_candidates_and_above_the_ranking(self):
        assert self.BOX, "基準線の欄（#cand-baseline）を拾えない"
        assert not re.search(r"\bopen\b", self.BOX.group(1)), "買い候補と並べて見せないよう、たたんで始める"
        order = [HTML.index(s) for s in ('id="cand-sell-body"', 'id="cand-baseline"', 'id="rank-details"')]
        assert order == sorted(order), order

    def test_says_it_is_not_a_buy_list(self):
        summary = re.search(r"<summary>(.*?)</summary>", self.BOX.group(2), flags=re.S).group(1)
        assert "参考" in summary and "買い候補ではありません" in summary, "たたんだままでも参考だと分かること"
        assert "新しい事前登録" in self.BOX.group(2), "買い方を替えるには事前登録が要ると書く（ADR-0087）"

    def test_the_score_is_not_shown_as_a_return(self):
        assert self.RENDER, "renderBaseline が無い"
        body = self.RENDER.group(0)
        assert "fmtMu" not in body and "%" not in body and "r.score" in body

    def test_shows_when_the_order_was_copied(self):
        assert "d.snapshot_date" in self.RENDER.group(0), "毎晩は変わらないので、写した日を必ず出す"

    def test_an_unreadable_model_list_is_not_counted_as_no_overlap(self):
        assert "読めないため、重なりは分かりません" in JS

    def test_the_buy_lists_do_not_wait_for_it(self):
        """基準線が遅い・失敗しても、買い候補と売り候補は先に出す。"""
        load = self.LOAD.group(0)
        assert "'/api/morning/baseline'" in load
        main = load[load.index("const [enet, gbdt]"):load.index("renderBuyCandidates(")]
        assert "baseline" not in main.lower()
        assert load.index("renderBuyCandidates(CAND_MODELS[1]") < load.index("renderBaseline(")
        assert "baseline" not in _func("loadSellCandidates").lower()

    def test_it_is_not_a_buying_model(self):
        models = re.search(r"const CAND_MODELS = \[(.*?)\];", JS, flags=re.S).group(1)
        assert "baseline" not in models


class TestRankingIsReference:
    """おすすめ銘柄ランキングは参考（#1539・ADR-0091）。買い候補と紛れないよう、たたんで始める。"""

    BOX = re.search(r'\n  <details class="[^"]*" id="rank-details"([^>]*)>(.*?)\n  </details>', HTML, flags=re.S)

    def test_starts_folded_and_says_it_is_not_a_buy_list(self):
        assert self.BOX, "ランキングの欄（#rank-details）を拾えない"
        assert not re.search(r"\bopen\b", self.BOX.group(1))
        summary = re.search(r"<summary[^>]*>(.*?)</summary>", self.BOX.group(2), flags=re.S).group(1)
        assert "参考" in summary and "おすすめ銘柄ランキング" in summary and "買い候補ではありません" in summary

    def test_the_whole_list_is_inside(self):
        for part in ('id="mor-preset"', 'id="mor-topn"', 'class="rank-wrap"', 'id="rank-body"'):
            assert part in self.BOX.group(2), part

    def test_opens_only_to_restore_a_choice_in_the_url(self):
        """プリセットか件数を選んだ続き（再読込・ブックマーク）は、たたむと選んだ結果が見えない。"""
        assert re.search(r"getElementById\('rank-details'\)\.open = restored\.some\(Boolean\)", JS)
        assert JS.count("rank-details") == 1, "ほかの理由で開け閉めしない（人が開けたものを勝手に閉じない）"
