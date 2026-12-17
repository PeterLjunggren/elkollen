"""Självtest för luckor i Pulse-strömmen. Kör: python -m tests.test_gaps (eller pytest)."""
import os
import tempfile
from datetime import datetime, timedelta, timezone

os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ.setdefault("TIBBER_TOKEN", "test")

from app import db, stats  # noqa: E402
from app.collector import LiveState  # noqa: E402

T0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)


def m(t, kwh):
    return {"timestamp": t.isoformat(), "accumulatedConsumption": kwh, "power": 1000}


def test_gap_is_not_lumped_into_one_quarter():
    s = LiveState()
    s.on_measurement(m(T0, 1.0))
    s.on_measurement(m(T0 + timedelta(seconds=10), 1.1))   # 0,1 kWh räknas
    s.on_measurement(m(T0 + timedelta(minutes=50), 6.0))   # lucka: 4,9 kWh ska inte hamna här
    s.on_measurement(m(T0 + timedelta(minutes=50, seconds=10), 6.2))
    assert abs(s.acc[T0]["imp"] - 0.1) < 1e-9
    assert abs(s.acc[T0 + timedelta(minutes=45)]["imp"] - 0.2) < 1e-9


def test_partly_covered_hour_is_spread_evenly():
    db.upsert_meter([{"ts": db.iso(T0), "import_kwh": 4.0, "cost": 8.0, "unit_price": 2.0,
                      "export_kwh": None, "revenue": None, "export_price": None}])
    db.upsert_quarters([{"ts": db.iso(T0 + timedelta(minutes=45)), "import_kwh": 0.2, "export_kwh": 0.0,
                         "avg_power_kw": 0.8, "max_power_kw": 1.0, "avg_prod_kw": 0.0, "price": 2.0, "spot": 1.0,
                         "cost": 0.4, "revenue": 0.0, "samples": 2}])
    recs = stats.quarter_records(T0, T0 + timedelta(hours=1), [])
    assert [round(r["imp"], 6) for r in recs] == [1.0, 1.0, 1.0, 1.0]


def test_hour_without_data_is_a_gap_not_zero():
    t = T0 + timedelta(hours=5)  # varken Pulse eller mätarvärde (t.ex. datorn sov och Tibber har inte levererat än)
    assert stats.quarter_records(t, t + timedelta(hours=1), []) == []


if __name__ == "__main__":
    test_gap_is_not_lumped_into_one_quarter()
    test_partly_covered_hour_is_spread_evenly()
    test_hour_without_data_is_a_gap_not_zero()
    print("ok")
