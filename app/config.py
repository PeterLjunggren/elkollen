"""Inställningar från miljövariabler (.env)."""
import os
from zoneinfo import ZoneInfo


def _f(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


TIBBER_TOKEN = os.getenv("TIBBER_TOKEN", "").strip()
TIBBER_HOME_ID = os.getenv("TIBBER_HOME_ID", "").strip() or None
API_URL = os.getenv("TIBBER_API_URL", "https://api.tibber.com/v1-beta/gql")
USER_AGENT = os.getenv("USER_AGENT", "tibber-energi/1.0 (self-hosted)")

DB_PATH = os.getenv("DB_PATH", "/data/energi.db")
TZ = ZoneInfo(os.getenv("TZ_NAME", "Europe/Stockholm"))

# Demo-läge: fyller databasen med påhittad data så att du kan se appen utan token.
DEMO = os.getenv("DEMO", "0") == "1" or not TIBBER_TOKEN

# Avgifter som Tibber inte räknar in (kr/kWh inkl. moms). Lämna 0 om du bara vill se Tibbers egna belopp.
GRID_FEE_PER_KWH = _f("GRID_FEE_PER_KWH", 0.0)        # rörlig nätavgift (elöverföring)
EXPORT_EXTRA_PER_KWH = _f("EXPORT_EXTRA_PER_KWH", 0.0)  # t.ex. nätnytta från elnätsbolaget

# Hur många timmar mätardata som hämtas vid varje kvartsavläsning (fångar sena mätvärden).
METER_LOOKBACK_HOURS = int(_f("METER_LOOKBACK_HOURS", 48))
# Hur mycket historik som hämtas första gången (max 744 timmar = 31 dagar).
BACKFILL_HOURS = min(int(_f("BACKFILL_HOURS", 744)), 744)

# SolisCloud (valfritt). Nyckel och hemlighet från https://www.soliscloud.com/#/apiManage
SOLIS_KEY_ID = os.getenv("SOLIS_KEY_ID", "").strip()
SOLIS_KEY_SECRET = os.getenv("SOLIS_KEY_SECRET", "").strip()
SOLIS_API_URL = os.getenv("SOLIS_API_URL", "https://www.soliscloud.com:13333")
SOLIS_STATION_ID = os.getenv("SOLIS_STATION_ID", "").strip() or None
SOLIS_ENABLED = bool(SOLIS_KEY_ID and SOLIS_KEY_SECRET) or DEMO
