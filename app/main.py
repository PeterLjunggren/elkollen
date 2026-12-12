"""Webbserver: API + webbapp. Startar insamlaren i bakgrunden."""
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import config, db, stats
from .collector import Collector

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
collector = Collector()
STATIC = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.conn()
    await collector.start()
    yield
    await collector.stop()


app = FastAPI(title="Tibber energi", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/now")
def now():
    t = datetime.now(timezone.utc)
    p = db.price_at(t)
    price = p["total"] if p else None
    spot = p["energy"] if p else None
    lv = collector.live.latest
    fresh = lv is not None and (t - lv["ts"]) < timedelta(minutes=5)
    out = {
        "mode": collector.status["mode"], "last_poll": collector.status["last_poll"],
        "last_error": collector.status["last_error"], "price": price, "spot": spot,
        "price_level": p["level"] if p else None, "currency": (p["currency"] if p else None) or "SEK",
        "power_kw": None, "prod_kw": None, "cost_per_h": None, "revenue_per_h": None, "measured_at": None,
    }
    sl = collector.solar.latest
    out["solis"] = collector.status["solis"]
    out["solis_error"] = collector.status["solis_error"]
    if sl is not None and (t - sl["ts"]) < timedelta(minutes=20):
        out["solar"] = {k: (round(sl[k], 3) if isinstance(sl.get(k), float) else sl.get(k))
                        for k in ("pv_kw", "load_kw", "battery_kw", "battery_soc", "pv_day_kwh")}
        out["solar"]["measured_at"] = sl["ts"].astimezone(config.TZ).isoformat()
    if fresh:
        out.update(power_kw=round(lv["power_kw"], 3), prod_kw=round(lv["prod_kw"], 3),
                   measured_at=lv["ts"].astimezone(config.TZ).isoformat())
        if price is not None:
            out["cost_per_h"] = round(lv["power_kw"] * (price + config.GRID_FEE_PER_KWH), 3)
            out["revenue_per_h"] = round(lv["prod_kw"] * ((spot or 0) + config.EXPORT_EXTRA_PER_KWH), 3)
    else:  # utan Pulse: senaste timme med mätardata
        r = db.query("SELECT * FROM meter_hourly WHERE import_kwh IS NOT NULL ORDER BY ts DESC LIMIT 1")
        if r:
            out["last_meter_hour"] = {"t": db.parse(r[0]["ts"]).astimezone(config.TZ).isoformat(),
                                      "import_kwh": r[0]["import_kwh"], "cost": r[0]["cost"],
                                      "export_kwh": r[0]["export_kwh"], "revenue": r[0]["revenue"]}
    return out


@app.get("/api/summary")
def summary():
    return stats.summary(collector.live.partial_rows(), collector.solar.partial_rows())


@app.get("/api/series")
def series(period: str = Query("day", pattern="^(day|week|month)$"), offset: int = Query(0, ge=0, le=120)):
    return stats.series(period, offset, collector.live.partial_rows(), collector.solar.partial_rows())


@app.get("/api/health")
def health():
    return {"ok": collector.status["last_error"] is None, **collector.status}
