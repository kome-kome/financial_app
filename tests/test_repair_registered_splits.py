"""`scripts/repair_registered_splits.py`（公式が行を返さない社の分割・#1254）。

守るのは 4 つ。分割前の行だけを換算する／2 回目は何も変えない／単位が混ざっていれば触らない／
ドライランは何も残さない。日付は今日からの相対で置く（日次の保持窓の内側に入れるため）。
"""
import json
from datetime import date, timedelta

import pytest

import corporate_actions as C
import scripts.repair_registered_splits as R
from database import StockPriceDaily, StockPriceWeekly

EC, OTHER = "E00003", "E00009"
MON = date.today() - timedelta(days=28 + date.today().weekday())      # 4 週前の月曜
DAY = {k: (MON + timedelta(days=k)).isoformat() for k in range(-14, 12)}
EX = DAY[1]                                                           # 火曜に権利落ち＝月曜は分割前


@pytest.fixture(autouse=True)
def _local_and_side_effects(monkeypatch):
    monkeypatch.setattr(R.D, "DB_TARGET", "local")
    monkeypatch.setattr(R.D, "_is_local", True)
    monkeypatch.setattr(C, "REGISTERED_SPLITS", {EC: ((EX, 0.25, "テスト用の登録"),)})
    calls = {"market": [], "bump": []}
    monkeypatch.setattr(R, "update_market_data_from_history", lambda db, **kw: calls["market"].append(kw) or 3)
    monkeypatch.setattr(R.weekly_price_cache, "bump_generation_safely",
                        lambda db, reason: calls["bump"].append(reason) or "stamp")
    return calls


@pytest.fixture
def world(db, make_price, make_weekly):
    """火曜に 1:4 分割した社と、動かない社。週次は日次の保持窓より古い 1 週も持つ。"""
    for ec, before, after in ((EC, 4000.0, 1000.0), (OTHER, 4000.0, 4000.0)):
        db.add(make_weekly(edinet_code=ec, trade_date="2023-01-06", close_last=before - 800, volume_sum=100.0,
                           turnover_sum=320000.0, n_days=5))
        for k in (-7, -6):
            db.add(make_price(edinet_code=ec, trade_date=DAY[k], close=before, volume=10.0))
        db.add(make_weekly(edinet_code=ec, trade_date=DAY[-6], close_last=before, volume_sum=20.0,
                           turnover_sum=20 * before, n_days=2))
        db.add(make_price(edinet_code=ec, trade_date=DAY[0], close=before, volume=10.0))
        db.add(make_price(edinet_code=ec, trade_date=DAY[1], close=after, volume=None))
        db.add(make_price(edinet_code=ec, trade_date=DAY[2], close=after, volume=8.0))
        db.add(make_weekly(edinet_code=ec, trade_date=DAY[2], close_last=after, volume_sum=18.0,
                           turnover_sum=10 * before + 8 * after, n_days=3))
    db.commit()
    return db


def snapshot(db, ec):
    daily = [(r.trade_date, r.close, r.volume) for r in
             db.query(StockPriceDaily).filter_by(edinet_code=ec).order_by(StockPriceDaily.trade_date)]
    weekly = [(r.trade_date, r.close_last, r.volume_sum, r.turnover_sum, r.n_days) for r in
              db.query(StockPriceWeekly).filter_by(edinet_code=ec).order_by(StockPriceWeekly.week_start)]
    return daily, weekly


class TestApply:
    def test_only_rows_before_the_ex_date_are_converted(self, world, tmp_path, _local_and_side_effects):
        other = snapshot(world, OTHER)
        rep = R.run(world, apply=True, backup_dir=tmp_path)
        world.expire_all()
        daily, weekly = snapshot(world, EC)
        assert daily == [(DAY[-7], 1000.0, 40.0), (DAY[-6], 1000.0, 40.0), (DAY[0], 1000.0, 40.0),
                         (DAY[1], 1000.0, None), (DAY[2], 1000.0, 8.0)]
        assert weekly == [("2023-01-06", 800.0, 400.0, 320000.0, 5),     # 日次の無い古い週も直る・売買代金は不変
                          (DAY[-6], 1000.0, 80.0, 80000.0, 2),
                          (DAY[2], 1000.0, 48.0, 48000.0, 3)]            # またぐ週は出来高だけが直る（40 + 8）
        assert snapshot(world, OTHER) == other
        assert rep["applied"] and rep["items"][0]["status"] == R.PENDING
        assert _local_and_side_effects["market"] == [{"point_in_time": True, "only": [EC]}]
        assert len(_local_and_side_effects["bump"]) == 1

    def test_second_run_changes_nothing(self, world, tmp_path, _local_and_side_effects):
        R.run(world, apply=True, backup_dir=tmp_path)
        world.expire_all()
        once = snapshot(world, EC)
        rep = R.run(world, apply=True, backup_dir=tmp_path)
        world.expire_all()
        assert snapshot(world, EC) == once
        assert rep["items"][0]["status"] == R.DONE and not rep["applied"]
        assert len(list(tmp_path.iterdir())) == 1 and len(_local_and_side_effects["bump"]) == 1

    def test_rows_before_the_change_are_kept_in_a_file(self, world, tmp_path):
        daily, weekly = snapshot(world, EC)
        rep = R.run(world, apply=True, backup_dir=tmp_path)
        saved = json.loads(open(rep["backup"], encoding="utf-8").read())
        assert list(saved) == [EC]
        assert [(r["trade_date"], r["close"], r["volume"]) for r in saved[EC]["daily"]] == daily
        assert [(r["trade_date"], r["close_last"], r["volume_sum"], r["turnover_sum"], r["n_days"])
                for r in saved[EC]["weekly"]] == weekly

    def test_crossing_week_is_left_alone_without_its_daily_rows(self, world, tmp_path):
        """日次が保持窓の外へ出た後に回しても、またぐ週を欠けた日次で上書きしない。"""
        world.query(StockPriceDaily).filter(StockPriceDaily.edinet_code == EC,
                                            StockPriceDaily.trade_date <= DAY[0]).delete()
        world.commit()
        rep = R.run(world, apply=True, backup_dir=tmp_path)
        world.expire_all()
        assert snapshot(world, EC)[1][-1] == (DAY[2], 1000.0, 18.0, 48000.0, 3)
        assert "そのまま" in rep["items"][0]["executed"]["crossing_week"]


class TestNothingIsWritten:
    def test_dry_run_rolls_back(self, world, tmp_path, _local_and_side_effects, capsys):
        before = snapshot(world, EC)
        rep = R.run(world, backup_dir=tmp_path)
        world.expire_all()
        assert snapshot(world, EC) == before
        assert rep["items"][0]["executed"]["daily"] == 3 and rep["items"][0]["executed"]["weekly"] == 2
        assert list(tmp_path.iterdir()) == []
        assert _local_and_side_effects == {"market": [], "bump": []}
        R.print_report(rep)
        assert "ドライラン" in capsys.readouterr().out

    @pytest.mark.parametrize("model, key", [(StockPriceDaily, "close"), (StockPriceWeekly, "close_last")])
    def test_mixed_scale_is_refused(self, world, tmp_path, model, key):
        """権利落ち日より前の一部だけが分割後の単位＝一律に換算すると、直っている行を壊す。"""
        world.query(model).filter_by(edinet_code=EC).filter(model.trade_date.in_(["2023-01-06", DAY[-7]])).update(
            {key: 1000.0}, synchronize_session=False)
        world.commit()
        before = snapshot(world, EC)
        rep = R.run(world, apply=True, backup_dir=tmp_path)
        world.expire_all()
        assert rep["items"][0]["status"] == R.REFUSED and not rep["applied"]
        assert snapshot(world, EC) == before

    def test_missing_price_after_the_split_is_refused(self, world, tmp_path):
        world.query(StockPriceWeekly).filter(StockPriceWeekly.edinet_code == EC,
                                             StockPriceWeekly.trade_date >= EX).delete()
        world.commit()
        assert R.run(world, apply=True, backup_dir=tmp_path)["items"][0]["status"] == R.REFUSED

    def test_remote_target_is_rejected(self, world, monkeypatch):
        monkeypatch.setattr(R.D, "_is_local", False)
        with pytest.raises(SystemExit):
            R.run(world)


def test_two_splits_are_converted_oldest_first(world, tmp_path, monkeypatch):
    """同じ社の 2 回の分割は古い方から直す（新しい方の判定が、直した後の行を見る）。"""
    monkeypatch.setattr(C, "REGISTERED_SPLITS",
                        {EC: (("2022-06-01", 0.5, "古い方"), (EX, 0.25, "新しい方"))})
    world.add(StockPriceWeekly(edinet_code=EC, week_start="2022-05-23", trade_date="2022-05-27", close_last=6400.0,
                               volume_sum=10.0, turnover_sum=64000.0, n_days=1))
    world.commit()
    R.run(world, apply=True, backup_dir=tmp_path)
    world.expire_all()
    assert snapshot(world, EC)[1][0] == ("2022-05-27", 800.0, 80.0, 64000.0, 1)
