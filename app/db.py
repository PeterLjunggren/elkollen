"""SQLite-historik. Alla tider lagras som UTC i ISO-format (YYYY-MM-DDTHH:MM:SS+00:00)."""
import os
import sqlite3
import threading
from datetime import datetime, timezone

from . import config

_lock = threading.Lock()
_conn: sqlite3.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS quarters (          -- kvartsdata från Tibber Pulse (realtid)
    ts            TEXT PRIMARY KEY,            -- kvartens start, UTC
    import_kwh    REAL NOT NULL DEFAULT 0,     -- köpt el
    export_kwh    REAL NOT NULL DEFAULT 0,     -- såld el (produktion till nätet)
    avg_power_kw  REAL,                        -- medeleffekt köp
    max_power_kw  REAL,                        -- toppeffekt köp
    avg_prod_kw   REAL,                        -- medeleffekt produktion
    price         REAL,                        -- totalpris kr/kWh (spot + skatt + moms)
    spot          REAL,                        -- spotpris kr/kWh
    cost          REAL NOT NULL DEFAULT 0,     -- kr
    revenue       REAL NOT NULL DEFAULT 0,     -- kr
    samples       INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS meter_hourly (      -- officiella mätvärden från nätbolaget via Tibber
    ts          TEXT PRIMARY KEY,
    import_kwh  REAL,
    cost        REAL,
    unit_price  REAL,
    export_kwh  REAL,
    revenue     REAL,
    export_price REAL
);
CREATE TABLE IF NOT EXISTS prices (            -- kvarts- eller timpriser
    ts      TEXT PRIMARY KEY,
    total   REAL,
    energy  REAL,
    tax     REAL,
    level   TEXT,
    currency TEXT
);
CREATE TABLE IF NOT EXISTS solar_quarters (    -- solcellsdata från SolisCloud, summerat per kvart
    ts           TEXT PRIMARY KEY,
    pv_kwh       REAL NOT NULL DEFAULT 0,       -- producerat
    load_kwh     REAL,                          -- husets förbrukning (om växelriktaren mäter den)
    pv_max_kw    REAL,
    battery_soc  REAL,                          -- batterinivå i slutet av kvarten (%)
    samples      INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
"""


def conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        os.makedirs(os.path.dirname(config.DB_PATH) or ".", exist_ok=True)
        _conn = sqlite3.connect(config.DB_PATH, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.executescript(SCHEMA)
    return _conn


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)


def execmany(sql: str, rows: list[tuple]) -> None:
    if not rows:
        return
    with _lock:
        c = conn()
        c.executemany(sql, rows)
        c.commit()


def query(sql: str, args: tuple = ()) -> list[sqlite3.Row]:
    with _lock:
        return conn().execute(sql, args).fetchall()


def upsert_quarters(rows: list[dict]) -> None:
    execmany(
        """INSERT INTO quarters(ts,import_kwh,export_kwh,avg_power_kw,max_power_kw,avg_prod_kw,price,spot,cost,revenue,samples)
           VALUES(:ts,:import_kwh,:export_kwh,:avg_power_kw,:max_power_kw,:avg_prod_kw,:price,:spot,:cost,:revenue,:samples)
           ON CONFLICT(ts) DO UPDATE SET
             import_kwh=quarters.import_kwh+excluded.import_kwh,
             export_kwh=quarters.export_kwh+excluded.export_kwh,
             cost=quarters.cost+excluded.cost,
             revenue=quarters.revenue+excluded.revenue,
             max_power_kw=MAX(COALESCE(quarters.max_power_kw,0),COALESCE(excluded.max_power_kw,0)),
             avg_power_kw=(quarters.import_kwh+excluded.import_kwh)*4,
             avg_prod_kw=(quarters.export_kwh+excluded.export_kwh)*4,
             price=COALESCE(excluded.price,quarters.price),
             spot=COALESCE(excluded.spot,quarters.spot),
             samples=quarters.samples+excluded.samples""",
        [r for r in rows],
    )


def upsert_meter(rows: list[dict]) -> None:
    execmany(
        """INSERT INTO meter_hourly(ts,import_kwh,cost,unit_price,export_kwh,revenue,export_price)
           VALUES(:ts,:import_kwh,:cost,:unit_price,:export_kwh,:revenue,:export_price)
           ON CONFLICT(ts) DO UPDATE SET
             import_kwh=COALESCE(excluded.import_kwh,meter_hourly.import_kwh),
             cost=COALESCE(excluded.cost,meter_hourly.cost),
             unit_price=COALESCE(excluded.unit_price,meter_hourly.unit_price),
             export_kwh=COALESCE(excluded.export_kwh,meter_hourly.export_kwh),
             revenue=COALESCE(excluded.revenue,meter_hourly.revenue),
             export_price=COALESCE(excluded.export_price,meter_hourly.export_price)""",
        rows,
    )


def upsert_prices(rows: list[dict]) -> None:
    execmany(
        """INSERT INTO prices(ts,total,energy,tax,level,currency) VALUES(:ts,:total,:energy,:tax,:level,:currency)
           ON CONFLICT(ts) DO UPDATE SET total=excluded.total,energy=excluded.energy,tax=excluded.tax,
             level=excluded.level,currency=excluded.currency""",
        rows,
    )


def price_at(dt: datetime) -> sqlite3.Row | None:
    """Senaste pris som startat vid eller före dt (fungerar för både kvarts- och timpriser)."""
    rows = query("SELECT * FROM prices WHERE ts<=? ORDER BY ts DESC LIMIT 1", (iso(dt),))
    if rows and (dt - parse(rows[0]["ts"])).total_seconds() < 3600:
        return rows[0]
    return None


def kv_get(k: str) -> str | None:
    r = query("SELECT v FROM kv WHERE k=?", (k,))
    return r[0]["v"] if r else None


def kv_set(k: str, v: str) -> None:
    execmany("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", [(k, v)])


def upsert_solar(rows: list[dict]) -> None:
    execmany(
        """INSERT INTO solar_quarters(ts,pv_kwh,load_kwh,pv_max_kw,battery_soc,samples)
           VALUES(:ts,:pv_kwh,:load_kwh,:pv_max_kw,:battery_soc,:samples)
           ON CONFLICT(ts) DO UPDATE SET
             pv_kwh=solar_quarters.pv_kwh+excluded.pv_kwh,
             load_kwh=CASE WHEN excluded.load_kwh IS NULL THEN solar_quarters.load_kwh
                           ELSE COALESCE(solar_quarters.load_kwh,0)+excluded.load_kwh END,
             pv_max_kw=MAX(COALESCE(solar_quarters.pv_max_kw,0),COALESCE(excluded.pv_max_kw,0)),
             battery_soc=COALESCE(excluded.battery_soc,solar_quarters.battery_soc),
             samples=solar_quarters.samples+excluded.samples""",
        rows,
    )
