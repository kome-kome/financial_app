"""全バッチの概観（`batch_status`）・状態 md・暦の図・`GET /api/batch/overview` のテスト。

守るのは8点:
  1. 概観は `WATCHED` の全バッチを同じ順で返し、ログ・マーカー・足跡・日中キューを1つにまとめる
  2. ログもマーカーも無い環境（Render の写し）でも落ちず、足跡だけで組み立てる（`local: False`）
  3. 状態 md が書けなくても**バッチは落ちない**（`run_batch` は警告1行で続ける）
  4. DEPLOYMENT.md の暦の図は `python -m batch_status --calendar` の出力と一致する（貼り直し忘れを拾う）
  5. API は読むだけで、同じ概観を返す
  6. 止まったバッチのカードに、見るログの名前と復旧手順への入口が出る（#1544）
  7. 入口の行き先（DEPLOYMENT.md の先頭）に、失敗したときの手順がある
  8. 計算は終わったが収束ゲートで不採用の回は、カードと md が「不採用」と理由を同じ文で出す（#1632）

ログ・マーカーの置き場所は conftest の `batch_activity_sandbox` が tmp へ向けている。
"""
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("APP_SECRET_KEY", "test-secret-key")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import api  # noqa: E402
import batch_activity  # noqa: E402
import batch_status  # noqa: E402
from batch_freshness import WATCHED  # noqa: E402
from scripts import batch_common as bc  # noqa: E402
from scripts import batch_gate  # noqa: E402
from routers.morning import RUNBOOK_URL  # noqa: E402
from tests import page_js  # noqa: E402
from tests.batch_log_samples import QUARANTINED_ONE, QUARANTINED_THREE  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
# conftest は各テストの前に `write_status_md` を止める。収集時（fixture より前）に本物を掴んでおく
REAL_WRITE_STATUS_MD = batch_status.write_status_md

NOW = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)          # JST 12/20(日) 19:00
QUEUE = {"items": [{"key": "gate:fin-period", "name": "gate_fin_period", "known": True,
                    "measured_min": 78.9, "sensitive": True, "next_take": True, "queued": True}],
         "inflight": None, "blocked_by": None, "notes": [], "budget_each_min": 445.0}

client = TestClient(api.app)


def _get(values):
    return lambda db, key: values.get(key)


def _write_log(directory, prefix, day, lines):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{prefix}_{day}.log").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _nightly_log(directory):
    _write_log(directory, "nightly", "20261219", [
        "[2026-12-19T08:20:04+00:00] 夜間バッチ開始（正本=ローカル・#503）",
        "[2026-12-19T08:20:04+00:00] START pipeline: 差分収集",
        "[2026-12-19T08:41:43+00:00] END   pipeline: exit=0 (21.6分) | ok",
        "[2026-12-19T08:41:47+00:00] START scores: スコア",
        "[2026-12-19T08:50:37+00:00] END   scores: exit=1 (8.8分) | boom",
        "[2026-12-19T08:50:38+00:00] 夜間バッチ終了",
    ])
    _write_log(directory, "nightly", "20261220", [
        "[2026-12-20T08:20:04+00:00] 夜間バッチ開始（正本=ローカル・#503）",
        "[2026-12-20T08:20:06+00:00] START pipeline: 差分収集",
    ])


def _marker(directory, prefix, beat, step="pipeline"):
    batch_activity.marker_path(prefix, directory).write_text(json.dumps({
        "pid": 1, "started_at": "2026-12-20T08:20:04+00:00", "heartbeat_at": beat.isoformat(),
        "heartbeat_sec": 60, "step": step}), encoding="utf-8")


def _gave_up_lines(name, start, minutes):
    """門の前で `minutes` 分待って見送った回の行を、本物の門に書かせる。"""
    t, lines = [start], []

    def sleep(sec):
        t[0] += timedelta(seconds=sec)

    holder = batch_gate._Lock(batch_gate.lock_path())
    assert holder.try_acquire()
    try:
        gate = batch_gate.acquire("nightly", name, window_min=None, wait_max_min=minutes,
                                  log=lines.append, now=lambda: t[0], sleep=sleep)
        assert gate.gave_up
    finally:
        holder.close()
    return lines


def _overview(directory, **kw):
    return batch_status.build_overview(now=NOW, directory=directory, get=_get({}),
                                       queue_reader=lambda: QUEUE, **kw)


class TestOverview:
    def test_every_watched_batch_in_order(self, tmp_path):
        ov = _overview(tmp_path)
        assert [b["label"] for b in ov["batches"]] == [w.label for w in WATCHED]
        assert ov["local"] is True and ov["errors"] == []
        assert ov["queue"] == QUEUE

    def test_running_batch_and_its_previous_run(self, tmp_path):
        _nightly_log(tmp_path)
        _marker(tmp_path, "nightly", NOW - timedelta(seconds=30))
        night = _overview(tmp_path)["batches"][0]
        assert night["state"] == "running" and night["step"] == "pipeline"
        assert [r["outcome"] for r in night["runs"]] == ["failed", "running"]
        assert night["last"]["outcome"] == "running"

    # 同じバッチの 2 本目が、1 本目の実行中に門で見送った晩（#1517）。1 本目は 17:20、2 本目は 17:30 から
    FIRST = ["[2026-12-20T08:20:04+00:00] 夜間バッチ開始（正本=ローカル・#503）",
             "[2026-12-20T08:20:06+00:00] START pipeline: 差分収集"]
    FIRST_END = ["[2026-12-20T09:50:00+00:00] END   pipeline: exit=0 (89.9分) | ok",
                 "[2026-12-20T09:50:01+00:00] 夜間バッチ終了"]

    def _second(self):
        return _gave_up_lines("夜間バッチ", datetime(2026, 12, 20, 8, 30, tzinfo=timezone.utc), 60)

    def test_a_gave_up_second_attempt_does_not_hide_the_running_one(self, tmp_path):
        _write_log(tmp_path, "nightly", "20261220", self.FIRST + self._second())
        _marker(tmp_path, "nightly", NOW - timedelta(seconds=30))
        night = _overview(tmp_path)["batches"][0]
        assert [r["outcome"] for r in night["runs"]] == ["running", "gave_up"]
        assert night["last"]["outcome"] == "running"

    def test_the_first_attempt_is_the_last_result_once_it_ends(self, tmp_path):
        """「前回」は最後に**終わった**実行。見送りの方が後に始まっていても、正常に終わった夜を警告にしない。"""
        _write_log(tmp_path, "nightly", "20261220", self.FIRST + self._second() + self.FIRST_END)
        night = _overview(tmp_path)["batches"][0]
        assert [r["outcome"] for r in night["runs"]] == ["ok", "gave_up"]
        assert night["last"]["outcome"] == "ok"
        assert [s["exit"] for s in night["last"]["steps"]] == [0]

    def test_a_gave_up_alone_is_the_last_result(self, tmp_path):
        """ほかのバッチに塞がれて見送っただけの回は、今までどおり「前回」に出す。"""
        _nightly_log(tmp_path)
        _write_log(tmp_path, "nightly", "20261220", self._second())
        assert _overview(tmp_path)["batches"][0]["last"]["outcome"] == "gave_up"

    def test_unfinished_run_without_a_marker_is_interrupted(self, tmp_path):
        _nightly_log(tmp_path)
        night = _overview(tmp_path)["batches"][0]
        assert night["state"] == "idle"
        assert night["last"]["outcome"] == "interrupted"

    def test_a_marker_without_heartbeat_is_stale(self, tmp_path):
        _marker(tmp_path, "nightly", NOW - timedelta(hours=2))
        assert _overview(tmp_path)["batches"][0]["state"] == "stale"

    def test_schedule_comes_from_the_trigger(self, tmp_path):
        night = _overview(tmp_path)["batches"][0]
        assert night["schedule"] == "毎日 17:20"
        assert night["next_at"] == "2026-12-21T08:20:00+00:00"        # JST 12/21 17:20
        assert night["planned"][0] == "2026-12-21T08:20:00+00:00"

    def test_footprints_are_attached(self, tmp_path):
        ov = batch_status.build_overview(
            now=NOW, directory=tmp_path, queue_reader=lambda: QUEUE,
            get=_get({"nightly_last_run": "2026-12-19T08:50:38+00:00",
                      "nightly_last_success": "2026-12-19T08:50:38+00:00"}))
        fp = ov["batches"][0]["footprint"]
        assert fp["last_run"] == "2026-12-19T08:50:38+00:00" and fp["level"] == "fresh"

    def test_without_logs_it_still_builds_from_footprints(self, tmp_path):
        """Render の写し: `.logs` が無い。キューも読まない（読めば写しの DB に問い合わせが走る）。"""
        def no_queue():
            raise AssertionError("ログの無い環境で日中キューを読んだ")

        ov = batch_status.build_overview(now=NOW, directory=tmp_path / "missing", get=_get({}),
                                         queue_reader=no_queue)
        assert ov["local"] is False and ov["queue"] is None and ov["errors"] == []
        assert all(b["runs"] == [] and b["state"] == "idle" for b in ov["batches"])

    def test_unreadable_parts_become_errors_not_exceptions(self, tmp_path):
        def broken_get(db, key):
            raise RuntimeError("db down")

        def broken_queue():
            raise RuntimeError("queue down")

        ov = batch_status.build_overview(now=NOW, directory=tmp_path, get=broken_get,
                                         queue_reader=broken_queue)
        assert len(ov["errors"]) == 2
        assert all(b["footprint"] is None for b in ov["batches"])


class TestStatusMarkdown:
    def test_markdown_has_table_gantt_and_queue(self, tmp_path):
        _nightly_log(tmp_path)
        _marker(tmp_path, "nightly", NOW - timedelta(seconds=30))
        md = batch_status.render_markdown(_overview(tmp_path))
        for w in WATCHED:
            assert f"| {w.label} |" in md
        assert "| 夜間バッチ | 実行中（pipeline） |" in md
        assert "```mermaid\ngantt" in md and "section 夜間バッチ" in md
        assert ":crit," in md                    # 失敗した 12/19 の実行
        assert "gate:fin-period" in md

    def test_mermaid_labels_have_no_separator_characters(self):
        label = batch_status._mermaid_label("成功 19日17:20 #1501; x")
        assert ":" not in label and "#" not in label and ";" not in label
        assert "17時20分" in label

    def test_write_never_raises(self, tmp_path, monkeypatch):
        def boom(**kw):
            raise RuntimeError("db down")

        monkeypatch.setattr(batch_status, "build_overview", boom)
        note = REAL_WRITE_STATUS_MD(out=tmp_path / "s.md")
        assert note and "db down" in note
        assert not (tmp_path / "s.md").exists()

    def test_write_replaces_the_file(self, tmp_path, monkeypatch):
        ov = _overview(tmp_path)
        monkeypatch.setattr(batch_status, "build_overview", lambda **kw: ov)
        out = tmp_path / "BATCH_STATUS.md"
        out.write_text("old", encoding="utf-8")
        assert REAL_WRITE_STATUS_MD(out=out) is None
        assert out.read_text(encoding="utf-8").startswith("# ローカルバッチの状態")
        assert not out.with_name(out.name + ".tmp").exists()

    def test_default_place_follows_the_sandbox(self):
        """置き場所は呼ぶたびに `batch_activity.LOG_DIR` から決める（テストが本物の md を書き換えない）。"""
        assert batch_status.status_md_path().parent == batch_activity.LOG_DIR


class TestTheBatchSurvivesTheStatusMarkdown:
    def test_a_failing_md_writer_only_warns(self, tmp_path, monkeypatch):
        class _Proc:
            returncode = 0
            pid = 0

            def wait(self, timeout=None):
                return 0

        def boom(*a, **kw):
            raise RuntimeError("md broke")

        monkeypatch.setattr(bc.subprocess, "Popen", lambda argv, **kw: _Proc())
        monkeypatch.setattr(batch_status, "write_status_md", boom)
        spec = bc.BatchSpec(name="テストバッチ", log_prefix="nightly", key_run="k_run",
                            key_success="k_ok", job_label="test", issue_title="t {failed}",
                            headline="h")
        log = tmp_path / "b.log"
        hooks = bc.Hooks(log_path=lambda: log, record_footprint=lambda results: None,
                         notify=lambda results, log: None)
        failed = bc.run_batch(spec, [bc.Step("s1", ("x",), why="t")], hooks, argv=["--no-issue"])
        assert failed == 0
        text = log.read_text(encoding="utf-8")
        assert text.count("[warn] 状態 md を書けない: md broke") == 2      # 開始時と終了時
        assert "テストバッチ終了" in text


class TestCalendar:
    def test_deployment_md_has_the_generated_calendar(self):
        text = (ROOT / "docs" / "DEPLOYMENT.md").read_text(encoding="utf-8")
        m = re.search(r"<!-- batch-calendar:start -->\n(.*?)\n<!-- batch-calendar:end -->", text, re.S)
        assert m, "DEPLOYMENT.md に暦の図のマーカーが無い"
        assert m.group(1) == batch_status.calendar_mermaid(), (
            "暦の図が古い。`python -m batch_status --calendar` の出力を DEPLOYMENT.md のマーカーの間へ貼り直す")

    def test_every_scheduled_batch_is_drawn(self):
        cal = batch_status.calendar_mermaid()
        for w in WATCHED:
            assert f"section {batch_status._mermaid_label(w.label)}" in cal, w.label


@pytest.fixture
def api_db(db):
    api.app.dependency_overrides[api.get_db] = lambda: db
    yield db
    api.app.dependency_overrides.clear()


class TestOverviewEndpoint:
    def test_without_logs_returns_footprints_only(self, api_db):
        body = client.get("/api/batch/overview").json()
        assert body["local"] is False and body["queue"] is None
        assert [b["label"] for b in body["batches"]] == [w.label for w in WATCHED]
        assert "writes_blocked" in body

    @pytest.mark.parametrize("blocked, url", [(False, RUNBOOK_URL), (True, None)])
    def test_the_recovery_link_is_dropped_where_nothing_can_be_fixed(self, api_db, monkeypatch, blocked, url):
        monkeypatch.setattr(api, "writes_blocked", lambda: blocked)
        assert client.get("/api/batch/overview").json()["runbook_url"] == url

    def test_local_returns_runs_and_queue(self, api_db, monkeypatch):
        directory = batch_activity.LOG_DIR
        _nightly_log(directory)
        monkeypatch.setattr(batch_status, "daytime_queue", lambda db=None, today=None: QUEUE)
        body = client.get("/api/batch/overview").json()
        assert body["local"] is True and body["queue"] == QUEUE
        night = body["batches"][0]
        assert night["runs"] and night["runs"][0]["steps"][0]["name"] == "pipeline"

    def test_page_is_served(self):
        r = client.get("/batches")
        assert r.status_code == 200 and "/static/js/batches.js" in r.text


FRESH = {"nightly_last_run": "2026-12-20T08:50:38+00:00", "nightly_last_success": "2026-12-20T08:50:38+00:00"}


def _night_card(directory, url=RUNBOOK_URL, footprints=FRESH) -> str:
    """サーバーが返す概観をそのまま画面の関数へ渡し、夜間バッチのカードを描かせる。"""
    return _card(batch_status.build_overview(now=NOW, directory=directory, get=_get(footprints),
                                             queue_reader=lambda: QUEUE), 0, url)


def _card(ov, index, url=RUNBOOK_URL) -> str:
    return page_js.run("\n".join([
        page_js.source("common.js", "esc"),
        page_js.source("batches.js", "JST_MS", "DAY_MS", "WD", "OUTCOME", "STOPPED", "STATE", "LEVEL", "ms", "tag",
                       "jstParts", "fmtJst", "jstDay", "fmtSpan", "fmtDur", "failedSteps", "stepLine", "nowCard"),
        f"const ov = {json.dumps(ov)};",
        f"console.log(JSON.stringify(nowCard(ov.batches[{index}], ms(ov.now), {json.dumps(url)})));",
    ]))


class TestTheCardSaysWhatToDoNext:
    """「止まったステップ: scores: exit 1」で終わると、次に何を見ればよいかが分からない（#1544）。"""
    LINK = f'href="{RUNBOOK_URL}" target="_blank" rel="noopener">復旧手順を見る</a>'

    def _log(self, directory, exit_code):
        _write_log(directory, "nightly", "20261220", [
            "[2026-12-20T08:20:04+00:00] 夜間バッチ開始（正本=ローカル・#503）",
            "[2026-12-20T08:20:04+00:00] START scores: スコア",
            f"[2026-12-20T08:50:37+00:00] END   scores: exit={exit_code} (30.5分) | end",
            "[2026-12-20T08:50:38+00:00] 夜間バッチ終了",
        ])

    @pytest.mark.parametrize("exit_code", [1, 124])
    def test_a_stopped_step_names_the_log_and_the_way_out(self, tmp_path, exit_code):
        self._log(tmp_path, exit_code)
        card = _night_card(tmp_path)
        assert f"止まったステップ: scores: exit {exit_code}" in card
        assert "見るログ: <code>.logs/nightly_20261220.log</code>" in card and self.LINK in card

    def test_a_run_that_vanished(self, tmp_path):
        _nightly_log(tmp_path)
        card = _night_card(tmp_path)
        assert ".logs/nightly_20261220.log" in card and self.LINK in card

    def test_a_leftover_marker(self, tmp_path):
        """実行中の印だけが残った（プロセスが途中で落ちた）とき。"""
        _nightly_log(tmp_path)
        _marker(tmp_path, "nightly", NOW - timedelta(hours=1))
        card = _night_card(tmp_path)
        assert "残骸" in card and ".logs/nightly_20261220.log" in card and self.LINK in card

    def test_an_old_footprint_has_no_log_to_read(self, tmp_path):
        """走っていないだけなら、最後の成功のログを読ませても理由は書いていない。"""
        self._log(tmp_path, 0)
        old = dict.fromkeys(FRESH, "2026-12-15T08:50:38+00:00")
        card = _night_card(tmp_path, footprints=old)
        assert "見るログ" not in card and self.LINK in card

    def test_a_healthy_batch_says_nothing(self, tmp_path):
        self._log(tmp_path, 0)
        card = _night_card(tmp_path)
        assert "成功" in card and "見るログ" not in card and "復旧手順" not in card

    @pytest.mark.parametrize("url", [None, "", "javascript:alert(1)"])
    def test_no_link_without_a_web_address(self, tmp_path, url):
        """閲覧専用の環境では URL が来ない。'#' や空のリンクを出さない。"""
        self._log(tmp_path, 1)
        card = _night_card(tmp_path, url=url)
        assert "止まったステップ" in card and "<a " not in card


class TestFinishedButNotAccepted:
    """「失敗」としか出ないと、PC を使っていたせいで落ちたと読まれる（2027-01-02・#1632）。検体は実物のログ。"""
    LABEL = "月次バッチ（マクロ・ベータ）"
    ONE = ("macro_beta の計算は最後まで終わりましたが、答えが安定したかの検査（r_hat）に通らず、結果を採用しませんでした"
           "（会社ごとの基準値 alpha が 1.0701・合格は 1.05 以下）。前に採用した結果を使い続けています。")

    def _overview(self, directory, sample, now):
        name, text = sample
        directory.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text(text, encoding="utf-8")
        ov = batch_status.build_overview(now=now, directory=directory, get=_get({}), queue_reader=lambda: QUEUE)
        index = next(i for i, b in enumerate(ov["batches"]) if b["label"] == self.LABEL)
        return ov, index

    def _real(self, directory):
        return self._overview(directory, QUARANTINED_ONE, datetime(2027, 1, 2, 0, 0, tzinfo=timezone.utc))

    def test_the_status_markdown(self, tmp_path):
        ov, _ = self._real(tmp_path)
        md = batch_status.render_markdown(ov)
        row = next(x for x in md.splitlines() if x.startswith(f"| {self.LABEL} |"))
        assert f"| 不採用：{self.ONE} |" in row and "失敗" not in row
        assert "  不採用 02日01時00分 :crit," in md          # ガントの帯は失敗と同じ扱い

    def test_the_card(self, tmp_path):
        card = _card(*self._real(tmp_path))
        assert '<span class="st st-bad">不採用</span>' in card and self.ONE in card
        assert "失敗" not in card and "止まったステップ" not in card and "exit 1" not in card
        assert "is-bad" in card and f".logs/{QUARANTINED_ONE[0]}" in card and "復旧手順を見る" in card

    def test_several_variables_name_the_worst_one(self, tmp_path):
        ov, index = self._overview(tmp_path, QUARANTINED_THREE, datetime(2026, 9, 7, 3, 0, tzinfo=timezone.utc))
        assert "（会社ごとの基準値 alpha が 1.1843、ほか 2 つ・合格は 1.05 以下）" in ov["batches"][index]["last"]["reason"]

    def test_unknown_values_are_left_out_of_the_sentence(self):
        run = {"outcome": "quarantined", "steps": [{"name": "x", "quarantine": {"threshold": None, "over": {}}}]}
        assert "採用しませんでした。前に採用した" in batch_status.quarantine_reason(run)

    def test_a_run_that_really_failed_has_no_such_reason(self, tmp_path):
        _nightly_log(tmp_path)
        ov = _overview(tmp_path)
        failed = [r for r in ov["batches"][0]["runs"] if r["outcome"] == "failed"]
        assert failed and all(r["reason"] is None for r in failed)
        assert "不採用" not in batch_status.render_markdown(ov)

    def test_every_outcome_has_the_same_word_and_a_colour_on_the_page(self):
        """画面に無い種類は「空振り」と出て、帯は黒くなる。例外は出ない。"""
        js = dict(re.findall(r"^  (\w+): \['([^']+)', 'st-\w+'\]", page_js.source("batches.js", "OUTCOME"), flags=re.M))
        assert js == batch_status.OUTCOME_JA
        css = (ROOT / "templates" / "batches.html").read_text(encoding="utf-8")
        assert [k for k in js if not re.search(rf"\.tl-{k}[,{{]", css)] == []


class TestRecoverySection:
    """「復旧手順を見る」はアンカー無しで DEPLOYMENT.md の先頭に着く。節を下げても、画面には何も起きない。"""
    TEXT = (ROOT / "docs" / "DEPLOYMENT.md").read_text(encoding="utf-8")

    def test_it_is_the_first_section(self):
        assert re.findall(r"^## (.+)$", self.TEXT, flags=re.M)[0] == "バッチが失敗した・止まったとき"

    def test_every_batch_has_a_command_that_exists(self):
        section = self.TEXT.split("\n## ")[1]
        for w in WATCHED:
            script = f"run_{w.log_prefix}.ps1"
            assert (ROOT / script).is_file() and f"./{script}" in section, f"{w.label}: 手で回すコマンドが無い"
