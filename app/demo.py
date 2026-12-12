"""Demo-läge: påhittad men rimlig data så att webbappen kan provas utan Tibber-token."""
import asyncio
import math
import random
from datetime import datetime, timedelta, timezone

from . import config, db
from .collector import Q, floor_q

DAYS = 45
TAX = 0.535  # energiskatt + moms-påslag, ungefär (kr/kWh)


def spot(dt: datetime) -> float:
    lt = dt.astimezone(config.TZ)
    h = lt.hour + lt.minute / 60
    base = 0.55 + 0.25 * math.sin(lt.toordinal() / 3.1)
    peak = 0.45 * math.exp(-((h - 8) ** 2) / 3) + 0.6 * math.exp(-((h - 18) ** 2) / 4)
    return max(0.02, base + peak + random.uniform(-0.05, 0.05))


def load_kw(dt: datetime) -> float:
    h = dt.astimezone(config.TZ).hour + dt.minute / 60
    return 0.45 + 1.4 * math.exp(-((h - 7.5) ** 2) / 1.5) + 2.2 * math.exp(-((h - 18.5) ** 2) / 3) + random.uniform(0, 0.6)


def sun_kw(dt: datetime) -> float:
    h = dt.astimezone(config.TZ).hour + dt.minute / 60
    return max(0.0, 2.4 * math.exp(-((h - 12.5) ** 2) / 4.5) * random.uniform(0.5, 1.0) - 0.15)


def price_row(q: datetime) -> dict:
    s = spot(q)
    return {"ts": db.iso(q), "total": round(s * 1.25 + TAX, 4), "energy": round(s, 4),
            "tax": round(s * 0.25 + TAX, 4), "level": "NORMAL", "currency": "SEK"}


def seed() -> None:
    if db.query("SELECT 1 FROM quarters LIMIT 1"):
        return
    random.seed(42)
    now = datetime.now(timezone.utc)
    start = floor_q(now - timedelta(days=DAYS))
    end_prices = floor_q(now).astimezone(config.TZ).replace(hour=0, minute=0) + timedelta(days=2)
    prices, quarters, meter, solar = [], [], {}, []
    q = start
    while q < end_prices:
        pr = price_row(q)
        prices.append(pr)
        if q < floor_q(now):
            load, sun = load_kw(q), sun_kw(q)
            imp, exp = max(load - sun, 0) / 4, max(sun - load, 0) / 4
            quarters.append({"ts": pr["ts"], "import_kwh": imp, "export_kwh": exp, "avg_power_kw": imp * 4,
                             "max_power_kw": imp * 4 * 1.4, "avg_prod_kw": exp * 4, "price": pr["total"],
                             "spot": pr["energy"], "cost": imp * pr["total"], "revenue": exp * pr["energy"],
                             "samples": 90})
            solar.append({"ts": pr["ts"], "pv_kwh": sun / 4, "load_kwh": load / 4, "pv_max_kw": sun * 1.2,
                          "battery_soc": None, "samples": 3})
            if q < now - timedelta(days=1):  # mätardata kommer med ett dygns fördröjning
                h = db.iso(q.replace(minute=0))
                m = meter.setdefault(h, {"ts": h, "import_kwh": 0, "cost": 0, "unit_price": pr["total"],
                                         "export_kwh": 0, "revenue": 0, "export_price": pr["energy"]})
                m["import_kwh"] += imp * 1.01
                m["cost"] += imp * pr["total"] * 1.01
                m["export_kwh"] += exp
                m["revenue"] += exp * pr["energy"]
        q += Q
    db.upsert_prices(prices)
    db.upsert_quarters(quarters)
    db.upsert_meter(list(meter.values()))
    db.upsert_solar(solar)


async def run_live(live, solar) -> None:
    """Simulerar Pulse (var 5:e sekund) och SolisCloud."""
    acc = {"c": 0.0, "p": 0.0, "cost": 0.0, "rew": 0.0, "pv": 0.0, "load": 0.0}
    while True:
        now = datetime.now(timezone.utc)
        load, sun = load_kw(now), sun_kw(now)
        pr = db.price_at(now) or {"total": 1.5, "energy": 0.8}
        imp_kw, exp_kw = max(load - sun, 0), max(sun - load, 0)
        acc["c"] += imp_kw * 5 / 3600
        acc["p"] += exp_kw * 5 / 3600
        acc["cost"] += imp_kw * 5 / 3600 * pr["total"]
        acc["rew"] += exp_kw * 5 / 3600 * pr["energy"]
        live.on_measurement({"timestamp": now.isoformat(), "power": imp_kw * 1000, "powerProduction": exp_kw * 1000,
                             "accumulatedConsumption": acc["c"], "accumulatedProduction": acc["p"],
                             "accumulatedCost": acc["cost"], "accumulatedReward": acc["rew"], "currency": "SEK"})
        acc["pv"] += sun * 5 / 3600
        acc["load"] += load * 5 / 3600
        solar.on_sample({"pv_kw": sun, "load_kw": load, "grid_kw": exp_kw - imp_kw, "battery_kw": None,
                         "battery_soc": None, "pv_day_kwh": acc["pv"], "load_day_kwh": acc["load"], "data_ts": None}, now)
        await asyncio.sleep(5)
