"""暦（`batch_freshness.Trigger`）と、タスクを登録する ps1 の既定値の照合。

起動時刻の正本は各 `scripts/run_*.py` の定数で、画面・状態 md・DEPLOYMENT.md の暦の図はそこから作る。
ところがタスクスケジューラへ実際に登録するのは `scripts/install_<log_prefix>_task.ps1` の既定値で、
片方だけ動かしても失敗として現れない（画面の「次の予定」と暦の図だけが黙って嘘になる）。
既存の `-Hours` × 60 == `WINDOW_MIN` の照合（各 `test_run_*.py`）と同じ形で、時刻と曜日・日付を縛る。
"""
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from batch_freshness import JST, WATCHED, Trigger

ROOT = Path(__file__).resolve().parents[1]


def _installer(w):
    path = ROOT / "scripts" / f"install_{w.log_prefix}_task.ps1"
    assert path.exists(), f"{w.label}: {path.name} が無い（インストーラの名前は log_prefix から決める）"
    return path.read_text(encoding="utf-8-sig")


@pytest.mark.parametrize("w", WATCHED, ids=[w.log_prefix for w in WATCHED])
def test_trigger_matches_the_installer_defaults(w):
    text = _installer(w)
    trig = w.trigger
    assert trig is not None, f"{w.label} に暦（Trigger）が無い"
    m = re.search(r'\[string\]\$Time\s*=\s*"(\d{2}:\d{2})"', text)
    assert m, f"{w.label}: ps1 から既定の -Time を読めない（書式が変わった）"
    assert m.group(1) == trig.time
    if trig.kind == "daily":
        assert "New-ScheduledTaskTrigger -Daily" in text
    elif trig.kind == "weekly":
        m = re.search(r'\[string(\[\])?\]\$Days?OfWeek\s*=\s*(@\([^)]*\)|"[A-Za-z]+")', text)
        assert m, f"{w.label}: ps1 から既定の曜日を読めない"
        assert tuple(re.findall(r'"([A-Za-z]+)"', m.group(2))) == tuple(trig.days)
        assert "New-ScheduledTaskTrigger -Weekly" in text
    else:
        m = re.search(r"\[int\]\$Day\s*=\s*(\d+)", text)
        assert m, f"{w.label}: ps1 から既定の -Day を読めない"
        assert (int(m.group(1)),) == tuple(trig.days)


class TestTrigger:
    def test_text(self):
        assert Trigger("daily", "17:20").text() == "毎日 17:20"
        assert Trigger("weekly", "08:00", ("Monday", "Tuesday", "Wednesday", "Thursday",
                                           "Friday")).text() == "平日 08:00"
        assert Trigger("weekly", "21:00", ("Sunday",)).text() == "毎週日曜 21:00"
        assert Trigger("monthly", "01:00", (2,)).text() == "毎月2日 01:00"

    def test_times_are_jst(self):
        now = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)          # JST 12/20(日) 19:00
        nxt = Trigger("daily", "17:20").next_after(now)
        assert nxt.astimezone(JST).strftime("%m/%d %H:%M") == "12/21 17:20"

    def test_weekdays_skip_the_weekend(self):
        fri = datetime(2026, 12, 18, 0, 0, tzinfo=timezone.utc)           # JST 12/18(金) 09:00
        trig = Trigger("weekly", "08:00", ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday"))
        assert trig.next_after(fri).astimezone(JST).strftime("%m/%d") == "12/21"

    def test_monthly_crosses_the_year(self):
        now = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
        assert Trigger("monthly", "01:00", (3,)).next_after(now).astimezone(JST).strftime(
            "%Y-%m-%d %H:%M") == "2027-01-03 01:00"

    def test_fires_between_is_half_open(self):
        start = datetime(2026, 12, 20, 8, 20, tzinfo=timezone.utc)
        end = datetime(2026, 12, 22, 8, 20, tzinfo=timezone.utc)
        hits = Trigger("daily", "17:20").fires_between(start, end)
        assert [h.isoformat() for h in hits] == ["2026-12-20T08:20:00+00:00", "2026-12-21T08:20:00+00:00"]
