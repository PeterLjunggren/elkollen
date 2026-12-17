"""Insamlaren: kvartsavläsning av pris och mätardata, plus kvartssummering av realtidsdata från Pulse."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

from . import config, db
from .tibber import TibberClient

log = logging.getLogger("collector")

Q = timedelta(minutes=15)
MAX_GAP = timedelta(minutes=2)  # Pulse skickar normalt med några sekunders mellanrum


def floor_q(dt: datetime) -> datetime:
    dt = dt.astimezone(timezone.utc)
    return dt.replace(minute=dt.minute - dt.minute % 15, second=0, microsecond=0)


def store_meter(cons: list[dict], prod: list[dict]) -> int:
    """Sparar Tibbers timnoder. Saknade fält blir None och skriver inte över befintliga värden (COALESCE i db)."""
    rows: dict[str, dict] = {}
    blank = {"import_kwh": None, "cost": None, "unit_price": None,
             "export_kwh": None, "revenue": None, "export_price": None}
    for n in cons:
        ts = db.iso(db.parse(n["from"]))
        rows.setdefault(ts, {"ts": ts, **blank}).update(
            import_kwh=n["consumption"], unit_price=n.get("unitPrice"),
            cost=(n.get("cost") or 0) + n["consumption"] * config.GRID_FEE_PER_KWH)
    for n in prod:
        ts = db.iso(db.parse(n["from"]))
        rows.setdefault(ts, {"ts": ts, **blank}).update(
            export_kwh=n["production"], export_price=n.get("unitPrice"),
            revenue=(n.get("profit") or 0) + n["production"] * config.EXPORT_EXTRA_PER_KWH)
    db.upsert_meter(list(rows.values()))
    return len(rows)


class LiveState:
    """Summerar realtidsmätningar till kvartar. Tibbers ackumulerade värden nollställs vid midnatt."""

    FIELDS = {"imp": "accumulatedConsumption", "exp": "accumulatedProduction",
              "cost": "accumulatedCost", "rev": "accumulatedReward"}

    def __init__(self):
        self.latest: dict | None = None
        self.last: dict[str, float | None] = {k: None for k in self.FIELDS}
        self.last_ts: datetime | None = None
        self.acc: dict[datetime, dict] = {}

    def on_measurement(self, m: dict) -> None:
        ts = db.parse(m["timestamp"])
        if self.last_ts is not None and ts - self.last_ts > MAX_GAP:
            # Efter en lucka (t.ex. datorn sov) vet vi inte när energin gick åt; timvärdet från Tibber täcker den
            self.last = {k: None for k in self.FIELDS}
        self.last_ts = ts
        q = floor_q(ts)
        a = self.acc.setdefault(q, {"imp": 0.0, "exp": 0.0, "cost": 0.0, "rev": 0.0,
                                    "has_cost": False, "has_rev": False, "maxp": 0.0, "n": 0})
        for key, field in self.FIELDS.items():
            v = m.get(field)
            if v is None:
                continue
            prev = self.last[key]
            self.last[key] = v
            if prev is None:
                continue
            d = v - prev
            if d < 0:  # nollställning vid midnatt
                d = v
            a[key] += d
            if key == "cost":
                a["has_cost"] = True
            if key == "rev":
                a["has_rev"] = True
        power_kw = (m.get("power") or 0) / 1000
        a["maxp"] = max(a["maxp"], power_kw)
        a["n"] += 1
        self.latest = {"ts": ts, "power_kw": power_kw,
                       "prod_kw": (m.get("powerProduction") or 0) / 1000,
                       "currency": m.get("currency") or "SEK"}

    @staticmethod
    def to_row(q: datetime, a: dict) -> dict:
        p = db.price_at(q)
        total = p["total"] if p else None
        spot = p["energy"] if p else None
        cost = a["cost"] if a["has_cost"] else a["imp"] * (total or 0)
        rev = a["rev"] if a["has_rev"] else a["exp"] * (spot or 0)
        cost += a["imp"] * config.GRID_FEE_PER_KWH
        rev += a["exp"] * config.EXPORT_EXTRA_PER_KWH
        return {"ts": db.iso(q), "import_kwh": a["imp"], "export_kwh": a["exp"],
                "avg_power_kw": a["imp"] * 4, "max_power_kw": a["maxp"], "avg_prod_kw": a["exp"] * 4,
                "price": total, "spot": spot, "cost": cost, "revenue": rev, "samples": a["n"]}

    def flush(self, now: datetime) -> int:
        cur = floor_q(now)
        done = [q for q in self.acc if q < cur]
        rows = [self.to_row(q, self.acc.pop(q)) for q in sorted(done)]
        db.upsert_quarters(rows)
        return len(rows)

    def partial_rows(self) -> list[dict]:
        return [self.to_row(q, a) for q, a in sorted(self.acc.items())]


class SolarState:
    """Summerar SolisClouds 5-minutersvärden till kvartar. Dagsräknare används när de finns,
    annars integreras effekten över tid."""

    def __init__(self):
        self.latest: dict | None = None
        self.prev: dict | None = None
        self.acc: dict[datetime, dict] = {}

    def on_sample(self, s: dict, t: datetime) -> None:
        p = self.prev
        if p and s.get("data_ts") and s.get("data_ts") == p.get("data_ts"):
            return  # Solis har inte uppdaterat sedan förra hämtningen
        self.latest = {**s, "ts": t}
        if p is None:
            self.prev = {**s, "t": t}
            return
        dt_h = min((t - p["t"]).total_seconds(), 900) / 3600
        new_day = t.astimezone(config.TZ).date() != p["t"].astimezone(config.TZ).date()

        def counter_or_integral(day_key: str, kw_key: str) -> float | None:
            v, pv = s.get(day_key), p.get(day_key)
            if v is not None and pv is not None:
                d = v - pv
                return v if (d < 0 or new_day) else d
            if s.get(kw_key) is not None and p.get(kw_key) is not None:
                return max((s[kw_key] + p[kw_key]) / 2, 0) * dt_h
            return None

        pv_kwh = counter_or_integral("pv_day_kwh", "pv_kw")
        load_kwh = counter_or_integral("load_day_kwh", "load_kw")
        q = floor_q(t - (t - p["t"]) / 2)  # tillskriv mitten av intervallet
        a = self.acc.setdefault(q, {"pv": 0.0, "load": None, "maxp": 0.0, "soc": None, "n": 0})
        a["pv"] += pv_kwh or 0.0
        if load_kwh is not None:
            a["load"] = (a["load"] or 0.0) + load_kwh
        a["maxp"] = max(a["maxp"], s.get("pv_kw") or 0.0)
        if s.get("battery_soc") is not None:
            a["soc"] = s["battery_soc"]
        a["n"] += 1
        self.prev = {**s, "t": t}

    @staticmethod
    def to_row(q: datetime, a: dict) -> dict:
        return {"ts": db.iso(q), "pv_kwh": a["pv"], "load_kwh": a["load"], "pv_max_kw": a["maxp"],
                "battery_soc": a["soc"], "samples": a["n"]}

    def flush(self, now: datetime) -> int:
        cur = floor_q(now)
        done = sorted(q for q in self.acc if q < cur)
        db.upsert_solar([self.to_row(q, self.acc.pop(q)) for q in done])
        return len(done)

    def partial_rows(self) -> list[dict]:
        return [self.to_row(q, a) for q, a in sorted(self.acc.items())]


class Collector:
    def __init__(self):
        self.live = LiveState()
        self.solar = SolarState()
        self.client: TibberClient | None = None
        self.status = {"mode": "demo" if config.DEMO else "starting", "last_poll": None, "last_error": None,
                       "solis": "demo" if config.DEMO else ("starting" if config.SOLIS_ENABLED else "off"),
                       "solis_error": None}
        self._tasks: list[asyncio.Task] = []

    async def start(self) -> None:
        if config.DEMO:
            from . import demo
            demo.seed()
            self._tasks.append(asyncio.create_task(demo.run_live(self.live, self.solar)))
            self._tasks.append(asyncio.create_task(self._quarter_loop(poll=False)))
            return
        self.client = TibberClient(config.TIBBER_TOKEN)
        self._tasks.append(asyncio.create_task(self._boot()))
        if config.SOLIS_ENABLED:
            self._tasks.append(asyncio.create_task(self._solis_loop()))

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        self.live.flush(datetime.now(timezone.utc) + Q)  # spara påbörjad kvart
        self.solar.flush(datetime.now(timezone.utc) + Q)

    async def _boot(self) -> None:
        delay = 10
        while True:
            try:
                await self.client.discover()
                break
            except Exception as e:  # noqa: BLE001
                self.status["last_error"] = str(e)
                log.error("Kunde inte nå Tibber: %s (nytt försök om %ss)", e, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 600)
        self.status["mode"] = "live" if self.client.has_pulse else "meter"
        hours = config.METER_LOOKBACK_HOURS
        if db.kv_get(f"backfilled:{self.client.home_id}") is None:
            hours = config.BACKFILL_HOURS
        await self.poll(hours)
        db.kv_set(f"backfilled:{self.client.home_id}", db.iso(datetime.now(timezone.utc)))
        self._tasks.append(asyncio.create_task(self._history()))
        if self.client.has_pulse:
            self._tasks.append(asyncio.create_task(self.client.live(self.live.on_measurement)))
        await self._quarter_loop(poll=True)

    async def poll(self, meter_hours: int) -> None:
        try:
            prices = await self.client.prices()
            db.upsert_prices([{"ts": db.iso(db.parse(p["startsAt"])), "total": p["total"], "energy": p["energy"],
                               "tax": p["tax"], "level": p.get("level"), "currency": p.get("currency")} for p in prices])
            cons, prod = await self.client.meter(meter_hours)
            n = store_meter(cons, prod)
            self.status.update(last_poll=db.iso(datetime.now(timezone.utc)), last_error=None)
            log.info("Avläsning klar: %d priser, %d mättimmar", len(prices), n)
        except Exception as e:  # noqa: BLE001
            self.status["last_error"] = str(e)
            log.error("Avläsning misslyckades: %s", e)

    async def _history(self) -> None:
        """Hämtar hela Tibber-historiken bakåt en gång per hem. Körs i bakgrunden och görs om tills den lyckas."""
        key = f"history:{self.client.home_id}"
        delay = 60
        while db.kv_get(key) is None:
            try:
                total = 0
                for kind in ("consumption", "production"):
                    async for nodes in self.client.history(kind):
                        total += store_meter(nodes, []) if kind == "consumption" else store_meter([], nodes)
                        log.info("Historik %s: %d timmar sparade, äldst %s", kind, total, nodes[0]["from"][:10])
                db.kv_set(key, db.iso(datetime.now(timezone.utc)))
                log.info("Historik klar: %d timmar", total)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.error("Historikhämtning misslyckades: %s (nytt försök om %ss)", e, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 3600)

    async def _quarter_loop(self, poll: bool) -> None:
        while True:
            now = datetime.now(timezone.utc)
            nxt = floor_q(now) + Q + timedelta(seconds=20)  # lite efter kvartsskiftet
            # Korta steg mot väggklockan: asyncio.sleep räknar inte tid när datorn sover, så en lång
            # sömn skulle skjuta upp avläsningen i timmar efter att Macen vaknat
            while (left := (nxt - datetime.now(timezone.utc)).total_seconds()) > 0:
                await asyncio.sleep(min(left, 30))
            self.solar.flush(datetime.now(timezone.utc))
            n = self.live.flush(datetime.now(timezone.utc))
            if n:
                log.info("Sparade %d kvart(ar) från realtidsdata", n)
            if poll:
                await self.poll(config.METER_LOOKBACK_HOURS)

    async def _solis_loop(self) -> None:
        from .solis import SolisClient
        client = SolisClient(config.SOLIS_KEY_ID, config.SOLIS_KEY_SECRET, config.SOLIS_API_URL)
        delay = 30
        while True:
            try:
                if client.station_id is None:
                    await client.discover()
                s = await client.station()
                self.solar.on_sample(s, datetime.now(timezone.utc))
                self.status.update(solis="ok", solis_error=None)
                delay = 30
                now = datetime.now(timezone.utc)
                # Solis uppdaterar var 5:e minut – hämta strax efter varje 5-minutersgräns
                nxt = now.replace(second=0, microsecond=0) + timedelta(minutes=5 - now.minute % 5, seconds=45)
                await asyncio.sleep((nxt - now).total_seconds())
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.status.update(solis="error", solis_error=str(e))
                log.error("SolisCloud: %s (nytt försök om %ss)", e, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 900)
