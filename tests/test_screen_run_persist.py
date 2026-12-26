"""画面からの heavy 実行は既定で保存しない（ADR-0072）。

画面の既定値は本番の設定と一致しない（業種別OLS は画面 `none`・夜間 `ridge`）ので、押しただけで
夜間などのバッチが書いた結果を別の設定の値で置き換えていた。保存は `?persist=1` のときだけ。

縛ること:
  1. `run` は既定で保存せず、`?persist=1` で保存する（ContextVar が `to_thread` の先まで届く）
  2. 保存を止める一か所（`tuning_dry_run()`）が heavy の全保存先に効く。**heavy の `writes` を
     足したら `SAVERS` に保存関数を足す**——書き忘れると、画面の既定の実行が黙って保存する
  3. `writes` を持つ heavy は、利用者向けの影響先（`writes_impact`）を持つ。買い候補・売り候補の並びなど、
     そのモデルが担う役割と、説明に書いた言葉が一致する（#1541）
  4. 画面が「結果を保存する」を差し込み、チェックしたときだけ `?persist=1` を付ける
  5. 押す前の確認は画面内の <dialog> で、既定のフォーカスは「やめる」（Enter 一打で走らない・#1185）
  6. 保存に失敗したら、理由と「保存済みの結果は前回のまま」を画面に出す（保存する側は `tests/test_save_scores.py`）
"""
import inspect
import json
import os
import re
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import api  # noqa: E402
import database  # noqa: E402
from tests import page_js  # noqa: E402
from tests.test_sector_ols import _regression_keys, _seed_regression_rows, _seed_sector  # noqa: E402

client = TestClient(api.app)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# heavy の保存先 → それを書く database.py の関数（`tuning_dry_run()` を見ていなければならない）
SAVERS = {
    "regression_results": ("upsert_regression_results_batch", "upsert_regression_result",
                           "delete_regression_results"),
    "macro_gbdt_scores": ("replace_macro_gbdt_scores",),
    "macro_dlm_scores": ("replace_macro_dlm_scores",),
    "macro_enet_scores": ("replace_macro_enet_scores",),
    "macro_transformer_scores": ("replace_macro_transformer_scores",),
    "macro_ensemble_scores": ("replace_macro_ensemble_scores",),
    "sell_quantile_scores": ("replace_sell_quantile_scores",),   # M-6 が相乗りで書く S2（#1202）
}


# 売り候補の並びに使う値の出どころ（`sell_ranking.SELL_KEY_SOURCE`）→ その値が入る表
SELL_KEY_TABLES = {"sell_quantile": "sell_quantile_scores", "macro_enet": "macro_enet_scores"}


def _heavy_writers():
    from plugins import list_plugins
    return [p for p in list_plugins() if p.heavy and p.writes]


def _models_that_must_say():
    """影響先の説明に書く言葉 → その役割を担うモデル。役割は画面や集計が実際に読む定数から引く（書き写さない）。"""
    from nightly_scores import NIGHTLY_MODELS
    from plugins.recommend import MU_SOURCE_OPTIONS
    from plugins.sell_ranking import BUY_SOURCES, SELL_KEY_SOURCE
    from virtual_portfolio import LEGS
    writers = _heavy_writers()
    return {
        "買い候補": set(BUY_SOURCES),
        "売り候補の並び": {p.name for p in writers if SELL_KEY_TABLES[SELL_KEY_SOURCE] in p.writes},
        "μ̂ の出所": {o["value"] for o in MU_SOURCE_OPTIONS} & {p.name for p in writers},
        # 月ごとの記録（`prediction_snapshots`）は、夜間のモデルを回した後に取る。毎晩書き直すモデルは試しの値が
        # 先に消えるが、そうでないモデルは試しの値のまま記録に残り、仮想運用の成績に入る
        "仮想運用": set(LEGS) - set(NIGHTLY_MODELS),
    }


@pytest.fixture
def local_db(db, monkeypatch):
    """ローカル扱い（heavy を止めない）・バッチ実行中の判定を外す。"""
    import routers.analysis as ra
    monkeypatch.setattr(api, "RENDER_LIGHT_MODE", False)
    monkeypatch.setattr(database, "DB_TARGET", "local")
    monkeypatch.setattr(ra, "_refuse_heavy_while_unsafe", lambda *a, **k: None)
    api.app.dependency_overrides[api.get_db] = lambda: db
    yield db
    api.app.dependency_overrides.clear()


class TestRunDoesNotSaveUnlessAsked:
    """業種別OLS を HTTP で実際に回し、保存表を直接見る（関数の差し替えでは届き方を確かめられない）。"""

    def test_default_run_returns_results_but_saves_nothing(self, local_db, make_fin):
        _seed_sector(local_db, make_fin, n=12)
        r = client.post("/api/plugins/sector_ols/run", json={})
        assert r.status_code == 200, r.text
        assert r.json()["n_total"] == 12            # 計算はして画面に返す
        assert _regression_keys(local_db) == set()  # 保存はしない

    def test_default_run_leaves_the_saved_rows_alone(self, local_db, make_fin):
        # 外れた行の削除（#905）も止まる。夜間が書いた行が残る
        _seed_sector(local_db, make_fin, n=12)
        _seed_regression_rows(local_db, [("E00001", 2023, "2023-03-31")], gap=999.0)
        assert client.post("/api/plugins/sector_ols/run", json={}).status_code == 200
        from database import RegressionResult
        assert [r.gap_ratio for r in local_db.query(RegressionResult).all()] == [999.0]

    def test_persist_saves(self, local_db, make_fin):
        _seed_sector(local_db, make_fin, n=12)
        r = client.post("/api/plugins/sector_ols/run?persist=1", json={})
        assert r.status_code == 200, r.text
        assert len(_regression_keys(local_db)) == 12

    def test_the_dry_run_does_not_leak_past_the_request(self, local_db, make_fin):
        _seed_sector(local_db, make_fin, n=12)
        client.post("/api/plugins/sector_ols/run", json={})
        assert database.is_tuning_dry_run() is False


class TestOneSwitchStopsEverySaver:
    def test_every_heavy_save_target_is_registered(self):
        missing = sorted({t for p in _heavy_writers() for t in p.writes} - set(SAVERS))
        assert not missing, (f"heavy の保存先 {missing} の保存関数が SAVERS に無い。"
                             "tuning_dry_run() を見る関数を書いて登録すること（ADR-0072）")

    @pytest.mark.parametrize("fn", sorted({f for fns in SAVERS.values() for f in fns}))
    def test_saver_honors_the_dry_run(self, fn):
        src = inspect.getsource(getattr(database, fn))
        if "_replace_scores(" in src:       # `replace_*_scores` の本体は 1 本（どの表かを渡すだけの薄い関数）
            src = inspect.getsource(database._replace_scores)
        assert "_tuning_dry_run.get()" in src, f"{fn} が tuning_dry_run() を見ていない"

    def test_regression_results_writes_are_no_ops_inside(self, db):
        row = {"edinet_code": "E00001", "year": 2023, "period_end": "2023-03-31",
               "predicted_market_cap": 1.0, "gap_ratio": 5.0, "model": "ridge", "sector": "x"}
        with database.tuning_dry_run():
            assert database.upsert_regression_results_batch(db, [row]) == 0
            database.upsert_regression_result(db, **row)
        db.commit()
        assert _regression_keys(db) == set()
        _seed_regression_rows(db, [("E00001", 2023, "2023-03-31")])
        with database.tuning_dry_run():
            assert database.delete_regression_results(db, [("E00001", 2023, "2023-03-31")]) == 0
        db.commit()
        assert _regression_keys(db) == {("E00001", 2023, "2023-03-31")}


class TestEveryWriterSaysWhatChanges:
    def test_heavy_writers_have_an_impact(self):
        missing = [p.name for p in _heavy_writers() if not (p.writes_impact or "").strip()]
        assert not missing, f"writes_impact（利用者から何が変わるか）が無い heavy: {missing}"

    @pytest.mark.parametrize("phrase", ["買い候補", "売り候補の並び", "μ̂ の出所", "仮想運用"],
                             ids=["buy_list", "sell_order", "mu_source_option", "monthly_record"])
    def test_the_text_names_the_role_the_model_plays(self, phrase):
        """役割が変わったのに説明が古いまま、を失敗として出す（#1541）。

        M-2 が買い候補を出すようになり、S2 が売りの並びに採用された後も、空でないことしか見ていなかったので、
        説明は「選べない選択肢の値が変わる」「今の売りの並びでは使っていない」のまま残っていた。
        """
        expected = _models_that_must_say()[phrase]
        said = {p.name for p in _heavy_writers() if phrase in p.writes_impact}
        assert said == expected, (f"writes_impact に「{phrase}」と書いているのは {sorted(said)}、"
                                  f"書くべきなのは {sorted(expected)}")

    def test_meta_and_preflight_carry_the_impact(self, local_db):
        from plugins import get_plugin
        body = client.get("/api/plugins/macro_enet/preflight").json()
        assert "売り候補" in body["writes_impact"]
        # チェックの説明（to_meta）と実行前の確認（preflight）は同じ文を読む
        assert get_plugin("macro_enet").to_meta()["writes_impact"] == body["writes_impact"]
        assert client.get("/api/plugins/model_comparison/preflight").json()["writes_impact"] == ""


class TestProgressSaysNotSaving:
    def test_persisting_names_the_no_save_step_inside_the_dry_run(self):
        from plugins import progress
        steps = []
        with progress.progress_sink(lambda s, c, t: steps.append(s)):
            with database.tuning_dry_run():
                with progress.persisting():
                    pass
            with progress.persisting():
                pass
        assert steps == [progress.NO_PERSIST_STEP, progress.PERSIST_STEP]


class TestScreenWiring:
    """画面の配線（文字列で縛る。JS を実行する環境が無いので、既存の配線テストと同じ型）。"""

    @pytest.fixture(scope="class")
    def js(self):
        with open(os.path.join(ROOT, "static", "js", "analysis.js"), encoding="utf-8") as f:
            return f.read()

    def test_toggle_is_injected_after_the_tabs_exist(self, js):
        assert "function _injectPersistToggles()" in js
        assert "_injectPersistToggles();" in js
        assert 'id="persist-${esc(name)}"' in js

    def test_only_a_checked_toggle_saves(self, js):
        assert "_persistChecked(pluginName)" in js
        assert "${persist ? '?persist=1' : ''}" in js
        assert "_confirmHeavyRun(pluginName, persist)" in js

    def test_toggle_has_its_css(self):
        with open(os.path.join(ROOT, "templates", "analysis.html"), encoding="utf-8") as f:
            assert ".persist-toggle{" in f.read()


class TestUnsavedResultIsSaid:
    """保存に失敗しても計算した結果は返る。保存できたと取り違えないよう、画面が理由と一緒に知らせる。"""

    # 画面の要素の代わり（`_resultNote` が使うものだけ）
    DOM = """
    const els = {}, told = [];
    const el = () => ({ style: {}, className: '', textContent: '', before(n) { els[n.id] = n; },
      classList: { toggle(c, on) { this.hidden = on; } } });
    const document = { getElementById: id => els[id] || null, createElement: el };
    const showNotif = m => told.push(m);
    els['dynresult-content-t'] = el();
    """

    @pytest.fixture(scope="class")
    def said(self):
        runs = [
            {"persist_error": "OperationalError: 接続が切れた", "sell_quantile": {"persist_error": "S2 も保存していない"}},
            {"persist_error": None, "sell_quantile": {"persist_error": "RuntimeError: 書けない"}},
            {"persist_error": None, "sell_quantile": {"n_saved": 3}},
            {},                                              # 保存先を持たない分析・古い応答
        ]
        return page_js.run("\n".join([
            self.DOM, page_js.source("analysis.js", "_resultNote", "_showPersistError"),
            f"const runs = {json.dumps(runs)};",
            "console.log(JSON.stringify(runs.map(d => { told.length = 0; _showPersistError('t', d);"
            " const n = els['dynresult-persist-t'];"
            " return { text: n.textContent, hidden: n.classList.hidden, told: [...told] }; })));"]))

    def test_a_failed_save_is_said_with_the_reason(self, said):
        assert said[0]["hidden"] is False
        assert said[0]["text"].startswith("結果を保存できませんでした。")
        assert "保存済みの結果は前回のままです" in said[0]["text"] and "接続が切れた" in said[0]["text"]
        assert said[0]["told"] == ["結果を保存できませんでした"]

    def test_a_failed_save_of_only_the_sell_prediction_is_said(self, said):
        """M-6 の予測は保存でき、一緒に書く売り専用の予測だけ失敗したとき、「結果を保存できなかった」とは言わない。"""
        assert said[1]["hidden"] is False and "RuntimeError: 書けない" in said[1]["text"]
        assert said[1]["told"] == ["売り専用の予測（S2）を保存できませんでした"]

    @pytest.mark.parametrize("i", [2, 3], ids=["saved", "no_save_target"])
    def test_the_note_disappears_on_the_next_good_run(self, said, i):
        assert said[i] == {"text": "", "hidden": True, "told": []}

    def test_every_run_of_a_plugin_checks_it(self):
        with open(os.path.join(ROOT, "static", "js", "analysis.js"), encoding="utf-8") as f:
            js = f.read()
        body = js[js.index("async function runDynamicPlugin("):]
        assert "_showPersistError(tabId, d);" in body[:body.index("\n}\n")]


class TestInPageConfirm:
    """実行前の確認は画面内の <dialog>（#1185・#1199）。ブラウザ標準の confirm() は既定のボタンが「OK」で、
    Enter 一打で数分の計算（分析画面）や数時間の全件収集・実行中のジョブの上書き（収集画面）が始まる。
    部品（confirmDialog）は common.js の1か所で、<dialog> と CSS は使う画面のテンプレートが持つ（DESIGN.md）。
    Enter・Esc・フォーカスの閉じ込めは実画面で確かめたので、ここではその前提になる配線を文字列で縛る。"""

    PAGES = ("analysis", "collection")

    @staticmethod
    def _read(*parts):
        with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    @staticmethod
    def _calls(js):
        # 行コメントの中の「confirm()」は呼び出しではないので外して数える
        code = re.sub(r"//[^\n]*", "", js)
        return len(re.findall(r"(?<![\w.])confirm\(", code))

    @pytest.fixture(scope="class")
    def common(self):
        return self._read("static", "js", "common.js")

    @pytest.fixture(scope="class")
    def body(self, common):
        start = common.index("function confirmDialog(")
        end = common.find("\n}\n", start)
        assert end > 0, "confirmDialog の終わりが見つからない"
        return common[start:end + 2]

    def _dialog(self, page):
        html = self._read("templates", f"{page}.html")
        m = re.search(r'<dialog id="confirm-dialog".*?</dialog>', html, re.S)
        assert m, f"{page}.html に確認の <dialog> が無い"
        return html, m.group(0)

    def test_native_confirm_is_only_the_fallback(self, common, body):
        # 残してよいのは <dialog> が使えない環境の戻り先（confirmDialog の中）の1か所だけ
        assert self._calls(common) == 1, "common.js に confirm( が戻り先以外にもある"
        assert "confirm(" in body and "typeof dlg.showModal !== 'function'" in body

    @pytest.mark.parametrize("page", PAGES)
    def test_pages_do_not_call_native_confirm(self, page):
        js = self._read("static", "js", f"{page}.js")
        assert self._calls(js) == 0, f"{page}.js に confirm( がある（common.js の confirmDialog を使う）"
        assert "function _confirmDialog(" not in js and "function confirmDialog(" not in js   # 部品を写さない

    @pytest.mark.parametrize("page", PAGES)
    def test_cancel_has_the_default_focus(self, page):
        # Enter 一打で走らないための要。autofocus が「実行する」側へ移ったら壊れる
        _html, dialog = self._dialog(page)
        assert '<form method="dialog">' in dialog
        buttons = re.findall(r"<button[^>]*>[^<]*</button>", dialog)
        cancel = [b for b in buttons if 'value="cancel"' in b]
        ok = [b for b in buttons if 'value="ok"' in b]
        assert len(cancel) == 1 and len(ok) == 1
        assert "autofocus" in cancel[0] and "autofocus" not in ok[0]
        assert 'id="confirm-dialog-ok"' in ok[0]

    @pytest.mark.parametrize("page", PAGES)
    def test_page_has_the_css_and_loads_common_first(self, page):
        html, _dialog = self._dialog(page)
        assert ".confirm-dialog{margin:auto;" in html   # 全体の *{margin:0} が中央寄せを消す
        assert ".confirm-dialog::backdrop{" in html
        assert html.index("/static/js/common.js") < html.index(f"/static/js/{page}.js")

    def test_result_comes_from_the_button_value(self, body):
        # 結果は押した瞬間（submit の submitter・Esc の cancel）で確定する。close イベントは遅れて届き、
        # 次の確認を開いた後に前回の分が届くと「実行する」が「やめる」にすり替わった（実画面で再現・#1185）
        assert "e.submitter && e.submitter.value === 'ok'" in body
        assert "dlg.addEventListener('cancel', onCancel)" in body
        assert "if (!dlg.open) finish(dlg.returnValue === 'ok')" in body
        assert "dlg.returnValue = '';" in body          # Esc で閉じたときに前回の 'ok' を残さない
        assert "dlg.showModal()" in body                # show() だと背後が操作でき、Esc でも閉じない

    def test_text_is_not_parsed_as_html(self, body):
        assert "innerHTML" not in body and "insertAdjacentHTML" not in body

    def test_analysis_callers_use_the_dialog(self):
        js = self._read("static", "js", "analysis.js")
        heavy = js[js.index("async function _confirmHeavyRun("):js.index("async function runDynamicPlugin(")]
        assert "return confirmDialog({" in heavy
        assert "strong: true" in heavy                # 保存の行を強調する（ADR-0072）
        rec = js[js.index("async function runRecommend("):]
        assert "await confirmDialog({" in rec[:rec.index("btn-recommend")]

    @pytest.mark.parametrize("fn", ["startSmartCollection", "resetStuckJobs", "startFullCollection"])
    def test_collection_callers_use_the_dialog(self, fn):
        js = self._read("static", "js", "collection.js")
        start = js.index(f"async function {fn}(")
        end = js.find("\nasync function ", start + 1)
        part = js[start:end if end > 0 else len(js)]
        assert "await confirmDialog({" in part, f"{fn} が画面内の確認を使っていない"
        # 取り返しのつかない行（データが不完全になる・数時間かかる）を強調する
        assert "strong: true" in part
