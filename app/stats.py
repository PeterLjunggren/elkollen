"""Sammanställning per kvart/timme/dag. Mätardata (per timme) går före realtidsdata när båda finns:
kvartarna skalas då så att de summerar till mätarvärdet, så att graf och totaler alltid stämmer."""
from datetime import datetime, timedelta, timezone

from . import config, db
from .collector import Q, floor_q

H = timedelta(hours=1)
MIN_SAMPLES = 20  # Pulse ger normalt 90+ mätvärden per kvart; färre betyder att strömmen var nere en stor del


def _hour(dt: datetime) -> datetime:
    return dt.replace(minute=0, second=0, microsecond=0)


def quarter_records(start: datetime, end: datetime, partial: list[dict], solar_partial: list[dict] = ()) -> list[dict]:
    s, e = db.iso(start), db.iso(end)
    live = {r["ts"]: dict(r) for r in db.query("SELECT * FROM quarters WHERE ts>=? AND ts<?", (s, e))}
    for p in partial:  # påbörjad kvart som ännu inte sparats
        if s <= p["ts"] < e:
            if p["ts"] in live:
                for k in ("import_kwh", "export_kwh", "cost", "revenue"):
                    live[p["ts"]][k] += p[k]
            else:
                live[p["ts"]] = dict(p)
    meter = {r["ts"]: dict(r) for r in db.query("SELECT * FROM meter_hourly WHERE ts>=? AND ts<?", (s, e))}
    prices = {r["ts"]: dict(r) for r in db.query("SELECT ts,total,energy FROM prices WHERE ts>=? AND ts<?",
                                                  (db.iso(start - H), e))}

    solar = {r["ts"]: dict(r) for r in db.query("SELECT * FROM solar_quarters WHERE ts>=? AND ts<?", (s, e))}
    for p in solar_partial:
        if s <= p["ts"] < e:
            o = solar.setdefault(p["ts"], {"pv_kwh": 0.0, "load_kwh": None, "battery_soc": None, "pv_max_kw": None})
            o["pv_kwh"] += p["pv_kwh"]
            if p["load_kwh"] is not None:
                o["load_kwh"] = (o["load_kwh"] or 0) + p["load_kwh"]
            o["battery_soc"] = p["battery_soc"] if p["battery_soc"] is not None else o["battery_soc"]

    now = datetime.now(timezone.utc)
    out: list[dict] = []
    h = _hour(start)
    while h < end and h <= now:
        qs = [h + Q * i for i in range(4)]
        lv = [live.get(db.iso(q)) for q in qs]
        m = meter.get(db.iso(h))
        recs = []
        for q, l in zip(qs, lv):
            p = prices.get(db.iso(q)) or prices.get(db.iso(h))
            price = (l or {}).get("price") or (p or {}).get("total") or (m or {}).get("unit_price")
            recs.append({"ts": q, "imp": (l or {}).get("import_kwh") or 0.0, "exp": (l or {}).get("export_kwh") or 0.0,
                         "cost": (l or {}).get("cost") or 0.0, "rev": (l or {}).get("revenue") or 0.0,
                         "maxp": (l or {}).get("max_power_kw"), "price": price, "live": l is not None})
        if m:  # stäm av mot officiella mätvärden
            # Pulse-fördelningen gäller bara om hela timmen täcks; annars jämnt, så att timmen inte klumpas i en kvart
            covered = all(l is not None and (l.get("samples") or 0) >= MIN_SAMPLES for l in lv)
            for key, mkey in (("imp", "import_kwh"), ("exp", "export_kwh"), ("cost", "cost"), ("rev", "revenue")):
                if m.get(mkey) is None:
                    continue
                tot = sum(r[key] for r in recs)
                for r in recs:
                    r[key] = r[key] * m[mkey] / tot if covered and tot > 1e-9 else m[mkey] / 4
        for r in recs:  # egen solel: det som täckte husets behov utan att köpas från nätet
            so = solar.get(db.iso(r["ts"]))
            r["pv"] = so["pv_kwh"] if so else None
            r["soc"] = so["battery_soc"] if so else None
            if so is None:
                r["self"] = None
            elif so["load_kwh"] is not None:
                r["self"] = max(so["load_kwh"] - r["imp"], 0.0)
            else:
                r["self"] = max(so["pv_kwh"] - r["exp"], 0.0)
            r["save"] = r["self"] * ((r["price"] or 0) + config.GRID_FEE_PER_KWH) if r["self"] is not None else 0.0
        # utan Pulse- och mätardata är kvarten okänd, inte noll: lämna en lucka i stället för att visa 0 kW
        out.extend(r for r in recs if r["ts"] < end and (r["live"] or m))
        h += H
    return out


def period_range(period: str, offset: int) -> tuple[datetime, datetime, str]:
    today = datetime.now(config.TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "day":
        s = today - timedelta(days=offset)
        e = s + timedelta(days=1)
    elif period == "week":
        s = today - timedelta(days=today.weekday()) - timedelta(weeks=offset)
        e = s + timedelta(weeks=1)
    else:
        y, mo = today.year, today.month - offset
        while mo < 1:
            mo += 12
            y -= 1
        s = today.replace(year=y, month=mo, day=1)
        e = (s + timedelta(days=32)).replace(day=1)
    # Normalisera via fold för sommartid
    s = s.replace(tzinfo=config.TZ)
    e = e.replace(tzinfo=config.TZ)
    return s.astimezone(timezone.utc), e.astimezone(timezone.utc), period


def totals(recs: list[dict]) -> dict:
    imp = sum(r["imp"] for r in recs)
    exp = sum(r["exp"] for r in recs)
    cost = sum(r["cost"] for r in recs)
    rev = sum(r["rev"] for r in recs)
    pv = sum(r["pv"] or 0 for r in recs)
    selfk = sum(r["self"] or 0 for r in recs)
    save = sum(r["save"] for r in recs)
    has_solar = any(r["pv"] is not None for r in recs)
    return {"import_kwh": round(imp, 3), "export_kwh": round(exp, 3), "cost": round(cost, 2),
            "revenue": round(rev, 2), "net": round(rev - cost, 2),
            "solar": {"pv_kwh": round(pv, 2), "self_kwh": round(selfk, 2), "savings": round(save, 2),
                      "benefit": round(save + rev, 2)} if has_solar else None,
            "avg_price": round(cost / imp, 3) if imp > 0 else None}


def series(period: str, offset: int, partial: list[dict], solar_partial: list[dict] = ()) -> dict:
    start, end, _ = period_range(period, offset)
    recs = quarter_records(start, end, partial, solar_partial)

    if period == "day":
        step, key = Q, lambda dt: dt
    elif period == "week":
        step, key = H, _hour
    else:
        step = None
        key = lambda dt: dt.astimezone(config.TZ).replace(hour=0, minute=0, second=0, microsecond=0)

    # Alla hinkar i perioden, även tomma, så att x-axeln blir hel
    buckets: dict[datetime, list] = {}
    if step:
        t = start
        while t < end:
            buckets[t] = []
            t += step
    else:
        t = start.astimezone(config.TZ)
        while t.astimezone(timezone.utc) < end:
            buckets[t] = []
            t = t + timedelta(days=1)  # väggtid i lokal tidszon, klarar sommartid
    for r in recs:
        k = key(r["ts"])
        if not step:
            k = k.replace(tzinfo=config.TZ)
        buckets.setdefault(k, []).append(r)

    now = datetime.now(timezone.utc)
    pts = []
    for k, rs in buckets.items():
        hours = len(rs) / 4 or None
        imp = sum(r["imp"] for r in rs)
        pr = [r["price"] for r in rs if r["price"] is not None]
        maxp = [r["maxp"] for r in rs if r["maxp"] is not None]
        future = k.astimezone(timezone.utc) > now
        pts.append({
            "t": k.astimezone(config.TZ).isoformat(),
            "import_kwh": round(imp, 4) if rs else None,
            "export_kwh": round(sum(r["exp"] for r in rs), 4) if rs else None,
            "cost": round(sum(r["cost"] for r in rs), 3) if rs else None,
            "revenue": round(sum(r["rev"] for r in rs), 3) if rs else None,
            "price": round(sum(pr) / len(pr), 4) if pr else None,
            "avg_kw": round(imp / hours, 3) if rs and hours else None,
            "max_kw": round(max(maxp), 3) if maxp else None,
            "pv_kwh": round(sum(r["pv"] for r in rs if r["pv"] is not None), 4) if any(r["pv"] is not None for r in rs) else None,
            "savings": round(sum(r["save"] for r in rs), 3) if any(r["self"] is not None for r in rs) else None,
            "soc": next((r["soc"] for r in reversed(rs) if r["soc"] is not None), None),
            "future": future,
        })
    if period == "day":  # visa kommande kvartspriser för resten av dagen
        fut = {db.iso(db.parse(r["ts"])): r["total"] for r in db.query(
            "SELECT ts,total FROM prices WHERE ts>=? AND ts<?", (db.iso(now), db.iso(end)))}
        for p in pts:
            if p["price"] is None:
                p["price"] = fut.get(db.iso(datetime.fromisoformat(p["t"])))
    return {"period": period, "offset": offset, "start": start.astimezone(config.TZ).isoformat(),
            "end": end.astimezone(config.TZ).isoformat(), "points": pts, "totals": totals(recs)}


def summary(partial: list[dict], solar_partial: list[dict] = ()) -> dict:
    out = {}
    for p in ("day", "week", "month"):
        s, e, _ = period_range(p, 0)
        out[p] = totals(quarter_records(s, e, partial, solar_partial))
    return out
