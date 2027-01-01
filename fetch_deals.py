#!/usr/bin/env python3
"""Fetch Buenos Aires -> Europe deals and write deals.json + history.json.

Data: SerpApi google_travel_explore (4 searches per run).
Copy: Gemini (greeting + short destination blurbs). Badges are computed here,
from history.json, so "record price" is never a model's guess.

Logs must never include request URLs or exception messages: they can carry the
API keys, and the Actions logs of a public repo are public.
"""

import json
import os
import statistics
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).resolve().parent
DEALS_PATH = ROOT / "deals.json"
HISTORY_PATH = ROOT / "history.json"

ART = ZoneInfo("America/Argentina/Buenos_Aires")
SERPAPI_URL = "https://serpapi.com/search"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{}:generateContent"
GEMINI_MODELS = ("gemini-helium", "gemini-3.8-flash")
EUROPE = "/m/02j9z"

# (departure airport, SerpApi travel_duration, our bucket)
SEARCHES = (("EZE", "2", "1w"), ("EZE", "3", "2w"), ("AEP", "2", "1w"), ("AEP", "3", "2w"))

MAX_STOPS = 1
HISTORY_DAYS = 30
CARRY_OVER_DAYS = 3

BADGE_RECORD = "🔥 ¡Precio récord!"
BADGE_GOOD = "✨ Muy buen precio"
BADGE_NORMAL = "Precio normal"

MONTHS_ES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
             "agosto", "septiembre", "octubre", "noviembre", "diciembre")


def log(message):
    print(message, flush=True)


# ---------------------------------------------------------------- SerpApi

def search_explore(api_key, origin, travel_duration):
    """Return the destination list, [] for "no results", or None on failure."""
    params = {
        "engine": "google_travel_explore",
        "departure_id": origin,
        "arrival_area_id": EUROPE,
        "gl": "ar",
        "hl": "es",
        "currency": "USD",
        "type": "1",
        "month": "0",
        "travel_duration": travel_duration,
        "stops": "2",  # "1 stop or fewer"; checked again in parse_destinations
        "api_key": api_key,
    }
    label = f"{origin}/{travel_duration}"
    for attempt in (1, 2):
        try:
            response = requests.get(SERPAPI_URL, params=params, timeout=90)
            data = response.json()
        except (requests.RequestException, ValueError) as exc:
            log(f"SerpApi {label}: attempt {attempt} failed ({type(exc).__name__})")
        else:
            error = str(data.get("error", ""))
            if "returned any results" in error:
                log(f"SerpApi {label}: no results")
                return []
            if response.status_code == 200 and not error:
                destinations = data.get("destinations") or []
                log(f"SerpApi {label}: {len(destinations)} destinations")
                return destinations
            safe = error.replace(api_key, "***")[:200]
            log(f"SerpApi {label}: HTTP {response.status_code} {safe}")
            if 400 <= response.status_code < 500:
                return None  # bad key or quota: retrying will not help
        time.sleep(5)
    return None


def build_link(origin, code, outbound, inbound):
    query = f"Flights to {code} from {origin} on {outbound} through {inbound}"
    return f"https://www.google.com/travel/flights?hl=es&gl=ar&curr=USD&q={quote(query)}"


def parse_destinations(destinations, origin, bucket, today):
    flights = []
    for item in destinations:
        price = item.get("flight_price")
        stops = item.get("number_of_stops")
        city = item.get("name")
        outbound = item.get("start_date")
        inbound = item.get("end_date")
        # Unknown stops can not pass the "1 stop or fewer" rule.
        if not isinstance(price, (int, float)) or price <= 0 or not isinstance(stops, int):
            continue
        if stops > MAX_STOPS or not (city and outbound and inbound):
            continue
        try:
            month = date.fromisoformat(outbound).month
            date.fromisoformat(inbound)
        except ValueError:
            continue
        code = (item.get("destination_airport") or {}).get("code") or ""
        link = item.get("link") or item.get("google_flights_link") or ""
        link_kind = "serpapi"
        if not link.startswith("https://www.google.com/"):
            link = build_link(origin, code or city, outbound, inbound)
            link_kind = "built"
        place = (item.get("destination_id") or code or city).strip("/").replace("/", "-")
        flights.append({
            "id": f"{origin}-{place}-{outbound}-{inbound}-{bucket}",
            "city": city,
            "country": item.get("country") or "",
            "origin": origin,
            "destination_airport": code,
            "outbound_date": outbound,
            "return_date": inbound,
            "month": month,
            "duration": bucket,
            "price_usd": round(price),
            "stops": stops,
            "airline": item.get("airline") or "",
            "flight_minutes": item.get("flight_duration"),
            "thumbnail": item.get("thumbnail") or "",
            "link": link,
            "link_kind": link_kind,
            "seen_on": today.isoformat(),
        })
    return flights


def sort_key(flight):
    return (flight["price_usd"], flight["stops"], flight.get("flight_minutes") or 10**6, flight["id"])


def dedupe_and_sort(flights):
    best = {}
    for flight in sorted(flights, key=sort_key):
        key = (flight["origin"], flight["city"], flight["country"],
               flight["outbound_date"], flight["return_date"])
        best.setdefault(key, flight)
    return sorted(best.values(), key=sort_key)


def carried_over(previous, origin, bucket, today):
    """Recent flights from the last good run, for a search that failed today."""
    oldest = (today - timedelta(days=CARRY_OVER_DAYS)).isoformat()
    return [
        f for f in previous.get("flights", [])
        if f.get("origin") == origin and f.get("duration") == bucket
        and f.get("seen_on", "") >= oldest
        and f.get("outbound_date", "") > today.isoformat()
    ]


# ---------------------------------------------------------------- history & badges

def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    tmp.replace(path)


def update_history(history, flights, today):
    """Record today's cheapest fare; keep the last HISTORY_DAYS days."""
    days = {d["date"]: d for d in history.get("days", [])}
    if flights:
        cheapest = min(flights, key=sort_key)
        key = today.isoformat()
        if key not in days or cheapest["price_usd"] < days[key]["min_usd"]:
            days[key] = {"date": key, "min_usd": cheapest["price_usd"],
                         "city": cheapest["city"], "origin": cheapest["origin"]}
    oldest = (today - timedelta(days=HISTORY_DAYS - 1)).isoformat()
    return {"days": [days[k] for k in sorted(days) if k >= oldest]}


def city_key(flight):
    # Like with like: the same city, airport and trip length.
    return "|".join((flight["city"], flight["country"], flight["origin"], flight["duration"]))


def track_city_prices(cities, fresh, today):
    """{date: {city key: lowest price}}, for today and the two days before."""
    oldest = (today - timedelta(days=2)).isoformat()
    kept = {d: prices for d, prices in cities.items() if d >= oldest}
    current = dict(kept.get(today.isoformat(), {}))
    latest = {}
    for flight in fresh:
        key = city_key(flight)
        latest[key] = min(flight["price_usd"], latest.get(key, flight["price_usd"]))
    current.update(latest)
    kept[today.isoformat()] = current
    return kept


def add_price_changes(flights, cities, today):
    """price_change = USD against yesterday, only on today's cheapest fare per key."""
    now = cities.get(today.isoformat(), {})
    before = cities.get((today - timedelta(days=1)).isoformat(), {})
    for flight in flights:
        key = city_key(flight)
        comparable = (flight.get("seen_on") == today.isoformat() and key in before
                      and flight["price_usd"] == now.get(key))
        flight["price_change"] = flight["price_usd"] - before[key] if comparable else None


def assign_badges(flights, history, today):
    previous = [d["min_usd"] for d in history.get("days", []) if d["date"] < today.isoformat()]
    prices = sorted(f["price_usd"] for f in flights)
    top_tenth = prices[max(0, len(prices) // 10 - 1)] if prices else 0
    for flight in flights:
        price = flight["price_usd"]
        # A "record" needs a week of history to mean anything.
        if len(previous) >= 7 and price <= min(previous):
            flight["badge"] = BADGE_RECORD
        elif len(previous) >= 3:
            good = price <= statistics.median(previous) * 1.10
            flight["badge"] = BADGE_GOOD if good else BADGE_NORMAL
        else:
            flight["badge"] = BADGE_GOOD if price <= top_tenth else BADGE_NORMAL


# ---------------------------------------------------------------- copy (Gemini)

def spotlight_candidates(flights):
    """Every flight that can be "deal of the day" under some filter choice.

    index.html shows the first match in this same sort order.
    """
    months = [None] + sorted({f["outbound_date"][:7] for f in flights})
    winners = {}
    for origin in (None, "EZE", "AEP"):
        for month in months:
            for bucket in (None, "1w", "2w"):
                for max_stops in (0, 1):
                    for f in flights:
                        if ((origin is None or f["origin"] == origin)
                                and (month is None or f["outbound_date"].startswith(month))
                                and (bucket is None or f["duration"] == bucket)
                                and f["stops"] <= max_stops):
                            winners[f["id"]] = f
                            break
    return sorted(winners.values(), key=sort_key)


def gemini_copy(api_key, candidates, today):
    """Return (model, greeting, {flight_id: pitch}) or None."""
    trips = [{
        "id": f["id"], "ciudad": f["city"], "pais": f["country"],
        "mes_del_viaje": MONTHS_ES[f["month"] - 1],
    } for f in candidates]
    prompt = (
        "Escribís para una app que mira vuelos de Buenos Aires a Europa. La lee una persona "
        "jubilada en Argentina. Usá español rioplatense (voseo), cálido, claro y natural.\n"
        f"Hoy es {today.day} de {MONTHS_ES[today.month - 1]} de {today.year}.\n"
        "1) greeting: un saludo de buenos días, corto (máximo 18 palabras).\n"
        "2) pitches: uno por cada viaje de la lista, con el mismo id. Dos o tres oraciones: "
        "el clima y el ambiente en ese mes, una comida típica y un rincón poco conocido que "
        "exista de verdad. Si no estás seguro de un lugar, nombrá un barrio conocido. "
        "No menciones precios, aerolíneas ni fechas exactas.\n"
        f"Viajes: {json.dumps(trips, ensure_ascii=False)}"
    )
    schema = {
        "type": "object",
        "properties": {
            "greeting": {"type": "string"},
            "pitches": {"type": "array", "items": {
                "type": "object",
                "properties": {"id": {"type": "string"}, "pitch": {"type": "string"}},
                "required": ["id", "pitch"],
            }},
        },
        "required": ["greeting", "pitches"],
    }
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "responseJsonSchema": schema},
    }
    wanted = {f["id"] for f in candidates}
    for model in GEMINI_MODELS:
        try:
            response = requests.post(GEMINI_URL.format(model), json=body,
                                     headers={"x-goog-api-key": api_key}, timeout=180)
            if response.status_code != 200:
                log(f"Gemini {model}: HTTP {response.status_code}")
                continue
            parts = response.json()["candidates"][0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
            result = json.loads(text)
            greeting = result["greeting"].strip()
            pitches = {p["id"]: p["pitch"].strip() for p in result["pitches"] if p["id"] in wanted}
            if greeting and pitches:
                log(f"Gemini {model}: greeting + {len(pitches)}/{len(wanted)} pitches")
                return model, greeting, pitches
            log(f"Gemini {model}: empty answer")
        except (requests.RequestException, ValueError, KeyError, IndexError, TypeError,
                AttributeError) as exc:
            log(f"Gemini {model}: failed ({type(exc).__name__})")
    return None


# ---------------------------------------------------------------- main

def main():
    serpapi_key = os.environ.get("SERPAPI_API_KEY", "").strip()
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not serpapi_key:
        log("::error::SERPAPI_API_KEY is not set")
        return 1

    now = datetime.now(ART)
    today = now.date()
    previous = load_json(DEALS_PATH, {})

    fresh, carried, failed = [], [], []
    for origin, travel_duration, bucket in SEARCHES:
        destinations = search_explore(serpapi_key, origin, travel_duration)
        found = [] if destinations is None else parse_destinations(destinations, origin, bucket, today)
        fresh += found
        if destinations is None:
            failed.append(f"{origin}-{bucket}")
        if not found:  # failed or empty: keep recent fares instead of losing the bucket
            carried += carried_over(previous, origin, bucket, today)

    if not fresh:
        log("::error::No usable flights today; keeping the previous deals.json")
        return 1
    if failed:
        log(f"::warning::Failed searches: {', '.join(failed)}")

    flights = dedupe_and_sort(fresh + carried)
    old_history = load_json(HISTORY_PATH, {})
    history = update_history(old_history, fresh, today)
    history["cities"] = track_city_prices(old_history.get("cities", {}), fresh, today)
    add_price_changes(flights, history["cities"], today)
    assign_badges(flights, history, today)

    copy = gemini_copy(gemini_key, spotlight_candidates(flights), today) if gemini_key else None
    if copy:
        model, greeting, pitches = copy
    else:
        log("::warning::No Gemini copy today; using the plain greeting")
        model, greeting, pitches = None, "¡Buen día! Estos son los precios de hoy para cruzar el charco.", {}

    best = flights[0]
    save_json(HISTORY_PATH, history)
    save_json(DEALS_PATH, {
        "updated_at": now.isoformat(timespec="seconds"),
        "model": model,
        "greeting": greeting,
        "spotlight": {"flight_id": best["id"], "pitch": pitches.get(best["id"], "")},
        "pitches": pitches,
        "failed_searches": failed,
        "flights": flights,
    })
    built = sum(1 for f in flights if f["link_kind"] == "built")
    log(f"Saved {len(flights)} flights ({built} with a built link). "
        f"Cheapest: {best['city']} USD {best['price_usd']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
