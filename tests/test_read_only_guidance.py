"""閲覧専用の環境（Render＝凍結した Supabase の断面・ADR-0038）で、画面が直し方を案内しない。

サーバーは `/api/stats` と `/api/morning` で `read_only_note` を返し、復旧手順の URL と手で回す
コマンドを外す（`routers.morning.read_only_note` / `drop_recovery`・API 側は test_api.py と
test_morning.py が縛る）。ここが縛るのは、**画面がそれに従っていること**——破っても画面は壊れず、
Render で「差分収集を実行して」「復旧手順を見る」が出るだけで失敗として現れない。

- ホームのバナー: note があれば「差分収集を実行して」の代わりに note を出し、「収集ページへ」を隠す
- 「自動収集」の見出し: ホームと収集画面が readOnly を渡す
- 朝の推奨: runbook_url が無いときに '#' のリンクを出さない
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "templates"
STATIC_JS = ROOT / "static" / "js"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _function_body(js: str, name: str) -> str:
    start = js.index(f"function {name}(")
    nxt = re.search(r"\n(?:async\s+)?function\s+\w+\(", js[start + 1:])
    return js[start:start + 1 + nxt.start()] if nxt else js[start:]


class TestDashboardBanner:
    def test_banner_link_has_an_id_to_hide(self):
        assert re.search(r'<a\s+href="/collection"\s+id="update-banner-link"',
                         _read(TEMPLATES / "dashboard.html")), (
            "バナーの「収集ページへ」に id が無いと、閲覧専用の環境で隠せない")

    def test_banner_uses_the_note_and_hides_the_link(self):
        js = _read(STATIC_JS / "dashboard.js")
        assert "d.read_only_note" in js, "dashboard.js が read_only_note を読んでいない"
        assert re.search(r"getElementById\('update-banner-link'\)\.hidden\s*=\s*!!note", js), (
            "閲覧専用の環境で「収集ページへ」を隠していない")
        # 「差分収集を実行して」は note が無いとき（正本）だけの文
        for advice in ("財務データの差分収集を実行して最新化してください。",
                       "財務データの差分収集の実行を検討してください。"):
            assert re.search(r"note\s*\|\|\s*'" + re.escape(advice) + "'", js), (
                f"「{advice}」が note より優先されている（閲覧専用の環境でも出る）")


class TestScheduleHeadline:
    def test_both_pages_pass_read_only(self):
        for js in ("dashboard.js", "collection.js"):
            assert re.search(r"renderSchedule\(d\.batch,\s*\{[^}]*readOnly:\s*!!(?:d\.read_only_)?note",
                             _read(STATIC_JS / js)), f"{js} が renderSchedule に readOnly を渡していない"

    def test_dashboard_drops_the_manual_link_when_read_only(self):
        assert re.search(r"manualLink:\s*!note", _read(STATIC_JS / "dashboard.js")), (
            "閲覧専用の環境で「収集画面から実行」を出している")

    def test_render_schedule_rewrites_the_headline(self):
        body = _function_body(_read(STATIC_JS / "common.js"), "renderSchedule")
        assert "opts.readOnly" in body
        assert "閲覧用の写しのため更新されません" in body


class TestMorningVerdictLink:
    def test_link_hidden_without_runbook_url(self):
        body = _function_body(_read(STATIC_JS / "morning.js"), "renderVerdict")
        assert re.search(r"link\.hidden\s*=.*\|\|\s*!f\.runbook_url", body), (
            "runbook_url が無いとき（閲覧専用の環境）に '#' のリンクを出している")
