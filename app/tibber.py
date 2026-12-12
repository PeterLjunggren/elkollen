"""Klient för Tibbers GraphQL-API (HTTP) och realtidsström från Pulse (websocket, graphql-transport-ws)."""
import asyncio
import json
import logging

import httpx
from websockets.asyncio.client import connect

from . import config

log = logging.getLogger("tibber")

HOME_QUERY = """
{ viewer { websocketSubscriptionUrl
    homes { id appNickname address { address1 city }
      features { realTimeConsumptionEnabled }
      currentSubscription { status } } } }
"""

PRICE_QUERY = """
query($id: ID!) { viewer { home(id: $id) { currentSubscription {
  priceInfo(resolution: QUARTER_HOURLY) {
    current  { total energy tax startsAt level currency }
    today    { total energy tax startsAt level currency }
    tomorrow { total energy tax startsAt level currency } } } } } }
"""

METER_QUERY = """
query($id: ID!, $n: Int!) { viewer { home(id: $id) {
  consumption(resolution: HOURLY, last: $n) { nodes { from consumption cost unitPrice } }
  production(resolution: HOURLY, last: $n)  { nodes { from production profit unitPrice } } } } }
"""

HISTORY_QUERY = """
query($id: ID!, $before: String) { viewer { home(id: $id) {
  %s(resolution: HOURLY, last: 744, before: $before) {
    pageInfo { startCursor hasPreviousPage } nodes { from %s %s unitPrice } } } } }
"""

LIVE_SUBSCRIPTION = """
subscription($id: ID!) { liveMeasurement(homeId: $id) {
  timestamp power powerProduction
  accumulatedConsumption accumulatedProduction accumulatedCost accumulatedReward currency } }
"""


class TibberError(RuntimeError):
    pass


class TibberClient:
    def __init__(self, token: str):
        self.token = token
        self.http = httpx.AsyncClient(
            timeout=30,
            headers={"Authorization": f"Bearer {token}", "User-Agent": config.USER_AGENT},
        )
        self.home_id: str | None = None
        self.ws_url: str | None = None
        self.has_pulse = False

    async def gql(self, query: str, variables: dict | None = None) -> dict:
        r = await self.http.post(config.API_URL, json={"query": query, "variables": variables or {}})
        if r.status_code == 429:
            raise TibberError("Tibber rate limit (429) – försöker igen senare")
        r.raise_for_status()
        body = r.json()
        if body.get("errors"):
            raise TibberError(json.dumps(body["errors"])[:500])
        return body["data"]

    async def discover(self) -> None:
        data = await self.gql(HOME_QUERY)
        homes = data["viewer"]["homes"]
        if not homes:
            raise TibberError("Inga hem hittades på Tibber-kontot")
        home = next((h for h in homes if h["id"] == config.TIBBER_HOME_ID), None) if config.TIBBER_HOME_ID else None
        home = home or next((h for h in homes if h.get("currentSubscription")), homes[0])
        self.home_id = home["id"]
        self.ws_url = data["viewer"]["websocketSubscriptionUrl"]
        self.has_pulse = bool((home.get("features") or {}).get("realTimeConsumptionEnabled"))
        log.info("Hem %s (%s), Pulse: %s", home["id"], home.get("appNickname") or home["address"]["address1"], self.has_pulse)

    async def prices(self) -> list[dict]:
        data = await self.gql(PRICE_QUERY, {"id": self.home_id})
        sub = data["viewer"]["home"]["currentSubscription"]
        if not sub:
            return []
        pi = sub["priceInfo"]
        return [p for p in (pi["today"] or []) + (pi["tomorrow"] or []) if p]

    async def meter(self, hours: int) -> tuple[list[dict], list[dict]]:
        data = await self.gql(METER_QUERY, {"id": self.home_id, "n": hours})
        h = data["viewer"]["home"]
        cons = [n for n in (h["consumption"] or {}).get("nodes", []) if n and n.get("consumption") is not None]
        prod = [n for n in (h["production"] or {}).get("nodes", []) if n and n.get("production") is not None]
        return cons, prod

    async def history(self, kind: str):
        """Bläddrar bakåt i timhistoriken (kind = consumption|production), 744 timmar per sida, tills den tar slut."""
        value, money = ("consumption", "cost") if kind == "consumption" else ("production", "profit")
        before = None
        while True:
            data = await self.gql(HISTORY_QUERY % (kind, value, money), {"id": self.home_id, "before": before})
            conn = data["viewer"]["home"][kind] or {}
            nodes = [n for n in conn.get("nodes") or [] if n and n.get(value) is not None]
            if nodes:
                yield nodes
            page = conn.get("pageInfo") or {}
            # en hel sida utan värden = före avtalsstart, så sluta även om Tibber säger att det finns fler
            if not nodes or not page.get("hasPreviousPage") or not page.get("startCursor"):
                return
            before = page["startCursor"]
            await asyncio.sleep(1)  # snällt mot Tibbers rate limit

    async def live(self, on_measurement) -> None:
        """Håller realtidsströmmen öppen och återansluter med backoff. Kör tills den avbryts."""
        delay = 5
        while True:
            try:
                async with connect(
                    self.ws_url,
                    subprotocols=["graphql-transport-ws"],
                    user_agent_header=config.USER_AGENT,
                    open_timeout=20,
                    ping_interval=30,
                ) as ws:
                    await ws.send(json.dumps({"type": "connection_init", "payload": {"token": self.token}}))
                    ack = json.loads(await asyncio.wait_for(ws.recv(), 20))
                    if ack.get("type") != "connection_ack":
                        raise TibberError(f"Ingen connection_ack: {ack}")
                    await ws.send(json.dumps({
                        "id": "live", "type": "subscribe",
                        "payload": {"query": LIVE_SUBSCRIPTION, "variables": {"id": self.home_id}},
                    }))
                    log.info("Realtidsström från Pulse ansluten")
                    delay = 5
                    while True:
                        msg = json.loads(await asyncio.wait_for(ws.recv(), 120))
                        t = msg.get("type")
                        if t == "next":
                            m = (msg.get("payload") or {}).get("data", {}).get("liveMeasurement")
                            if m:
                                on_measurement(m)
                        elif t == "ping":
                            await ws.send(json.dumps({"type": "pong"}))
                        elif t in ("error", "complete"):
                            raise TibberError(f"Strömmen avslutades: {msg}")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 – vi vill alltid återansluta
                log.warning("Realtidsström bröts (%s), ny anslutning om %ss", e, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 300)
