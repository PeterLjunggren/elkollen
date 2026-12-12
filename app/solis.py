"""Klient för SolisCloud Platform API (v2-spec). Alla anrop är POST med JSON och signeras med
Content-MD5 + HMAC-SHA1. Solis uppdaterar sina data var 5:e minut och tillåter högst 2 anrop/s."""
import base64
import hashlib
import hmac
import json
import logging
from email.utils import formatdate

import httpx

from . import config

log = logging.getLogger("solis")

POWER_UNITS = {"w": 0.001, "kw": 1.0, "mw": 1000.0}
ENERGY_UNITS = {"wh": 0.001, "kwh": 1.0, "mwh": 1000.0, "gwh": 1e6}


class SolisError(RuntimeError):
    pass


def _num(d: dict, key: str, units: dict) -> float | None:
    """Läser t.ex. power=3.2 + powerStr='kW' och räknar om till kW (eller kWh)."""
    v = d.get(key)
    if v is None or v == "":
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    unit = str(d.get(key + "Str") or "").strip().lower()
    return v * units.get(unit, 1.0)


def _first(d: dict, keys: list[str], units: dict) -> float | None:
    for k in keys:
        v = _num(d, k, units)
        if v is not None:
            return v
    return None


def parse_station(d: dict) -> dict:
    """Plockar ut de värden vi behöver. Fältnamnen varierar lite mellan växelriktare, därför flera kandidater."""
    return {
        "pv_kw": _first(d, ["power", "pac"], POWER_UNITS),
        "load_kw": _first(d, ["familyLoadPower", "totalLoadPower"], POWER_UNITS),
        "grid_kw": _first(d, ["psum"], POWER_UNITS),  # positivt = export enligt Solis
        "battery_kw": _first(d, ["batteryPower"], POWER_UNITS),
        "battery_soc": _first(d, ["batteryPercent", "batteryCapacitySoc"], {}),
        "pv_day_kwh": _first(d, ["dayEnergy", "eToday"], ENERGY_UNITS),
        "load_day_kwh": _first(d, ["homeLoadTodayEnergy", "homeLoadEnergy", "familyLoadTodayEnergy"], ENERGY_UNITS),
        "data_ts": d.get("dataTimestamp"),
    }


class SolisClient:
    def __init__(self, key_id: str, secret: str, base_url: str):
        self.key_id = key_id
        self.secret = secret.encode()
        self.base = base_url.rstrip("/")
        self.http = httpx.AsyncClient(timeout=30)
        self.station_id: str | None = None
        self._logged_fields = False

    def headers(self, path: str, body: str) -> dict:
        md5 = base64.b64encode(hashlib.md5(body.encode()).digest()).decode()
        ctype = "application/json"
        date = formatdate(usegmt=True)
        to_sign = f"POST\n{md5}\n{ctype}\n{date}\n{path}"
        sign = base64.b64encode(hmac.new(self.secret, to_sign.encode(), hashlib.sha1).digest()).decode()
        return {"Content-MD5": md5, "Content-Type": ctype, "Date": date,
                "Authorization": f"API {self.key_id}:{sign}"}

    async def call(self, path: str, payload: dict) -> dict:
        body = json.dumps(payload, separators=(",", ":"))
        r = await self.http.post(self.base + path, content=body, headers=self.headers(path, body))
        r.raise_for_status()
        res = r.json()
        if not res.get("success") or str(res.get("code")) != "0":
            raise SolisError(f"{path}: {res.get('code')} {res.get('msg')}")
        return res.get("data") or {}

    async def discover(self) -> None:
        if config.SOLIS_STATION_ID:
            self.station_id = config.SOLIS_STATION_ID
            return
        data = await self.call("/v1/api/userStationList", {"pageNo": 1, "pageSize": 20})
        records = ((data.get("page") or {}).get("records")) or []
        if not records:
            raise SolisError("Inga anläggningar hittades på Solis-kontot")
        self.station_id = str(records[0]["id"])
        log.info("Solis-anläggning %s (%s)", self.station_id, records[0].get("stationName"))

    async def station(self) -> dict:
        d = await self.call("/v1/api/stationDetail", {"id": self.station_id})
        if not self._logged_fields:  # hjälper vid felsökning av fältnamn
            log.info("Solis stationDetail-fält: %s", ", ".join(sorted(k for k in d if not k.endswith("Str"))))
            self._logged_fields = True
        return parse_station(d)
