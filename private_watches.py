"""Cineplex queries for the private Telegram picker. No chat or member data on the runner."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from http.client import HTTPException
from urllib.error import URLError
import hashlib
import hmac
import json
import os
import secrets
import sys
import time
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import register_watch
import seat_watcher
import watcher
from seat_watch_command import DEFAULT_RULE

ZONE = ZoneInfo("America/Toronto")
ENDPOINT = "https://cplex-watcher.cplexwatcher.workers.dev/private-scan"


def exchange(data):
    body = json.dumps(dict(data, job=os.environ["WATCH_JOB"], nonce=secrets.token_hex(12),
                           timestamp=int(time.time())), separators=(",", ":")).encode()
    mac = hmac.new(os.environ["TELEGRAM_PREFERENCES_KEY"].encode(), b"watcher-scan-v1\n" + body,
                   hashlib.sha256).hexdigest()
    request = Request(ENDPOINT, data=body, headers={"Content-Type": "application/json",
                      "User-Agent": "CineplexTicketWatcher/1.0", "X-Watch-Signature": mac})
    with urlopen(request, timeout=35) as response:
        result = json.load(response)
    if result.get("accepted") is not True:
        raise RuntimeError("Private scan service unavailable")
    return result


def identity(item):
    return item["theatreId"], item["showtimeId"]


def listings(movie, day):
    params = {"language": "en", "filmId": movie["filmId"]}
    if not params["filmId"]:
        raise ValueError("Missing Cineplex film ID")
    theatres = watcher.request_theatrical_json("theatres", params)
    local = {str(t["theatreId"]): t["theatreName"]
             for group in ("favouriteTheatres", "nearbyTheatres", "otherTheatres") for t in theatres[group]
             if watcher.city_key(t["location"]["city"]) == "montreal"}
    choices, failed = {}, []
    now = datetime.now(ZONE)
    for tid, name in local.items():
        try:
            shows = watcher.request_theatrical_json("showtimes", {
                **params, "locationId": tid, "date": f"{day.month}/{day.day}/{day.year}"}, response_type=list)
            for exp, show in watcher.film_sessions(shows, movie["filmId"], tid):
                stamp = show["showStartDateTime"]
                start = datetime.fromisoformat(stamp)
                start = start.astimezone(ZONE) if start.tzinfo else start.replace(tzinfo=ZONE)
                if (start.date() != day or start <= now or show["isInThePast"] or not show["isReservedSeating"]
                        or not show["vistaSessionId"] or not (show["isShowtimeEnabledOnline"] or show["isSoldOut"])):
                    continue
                item = {"theatreId": tid, "theatre": name, "showtimeId": str(show["vistaSessionId"]),
                        "filmId": str(movie["filmId"]), "startsAt": stamp,
                        "format": " ".join(exp["experienceTypes"]), "sold": show["isSoldOut"]}
                choices[identity(item)] = item
        except (URLError, TimeoutError, HTTPException, ValueError, KeyError, TypeError) as error:
            print("Theatre check failed:", type(error).__name__, file=sys.stderr)
            failed.append(name)
    return choices, failed


def lookup(task):
    day = task.get("date")
    found = register_watch.find_movie(task["title"], catalogue_only=bool(day))
    if found["status"] == "error":
        return {"text": found["error"]}
    movie = found["movie"]
    if not day:
        return {"movie": {k: movie[k] for k in ("name", "url", "hasShowtimes")}}
    if not movie["hasShowtimes"]:
        return {"text": f"Ticket sales haven’t started for {movie['name']}. For a Montréal sale alert send /watch {movie['name']}."}
    choices, failures = listings(movie, date.fromisoformat(day))
    return {"items": list(choices.values()), "name": movie["name"], "failed": failures}


def observe(item):
    try:
        if "url" in item:
            return {"sale": watcher.get_movie(item["url"])["hasShowtimes"]}
        pair = item["theatreId"], item["showtimeId"]
        selected = item.get("selected") or seat_watcher.select_seats(
            seat_watcher.request_json(seat_watcher.layout_url(*pair)), DEFAULT_RULE)
        if not selected:
            return {"error": "The seating plan has no seats in the monitored rows."}
        availability = seat_watcher.request_json(seat_watcher.availability_url(*pair))
        if availability.get("isPostShowtime"):
            return {"completed": True}
        states = seat_watcher._validate_availability(availability)
        return {"available": sorted(s["label"] for sid, s in selected.items() if states.get(sid) == "Available"),
                **({} if item.get("selected") else {"selected": selected})}
    except Exception as error:
        print("Private target failed:", type(error).__name__, file=sys.stderr)
        return {"error": "Cineplex lookup failed. Retrying on the next scan."}


def main():
    task = exchange({"operation": "claim"})["task"]
    if not task:
        print("Expired or already claimed")
        return
    failures = 0
    try:
        if task["kind"] == "lookup":
            result = lookup(task)
        else:
            with ThreadPoolExecutor(max_workers=3) as pool:
                results = list(pool.map(observe, task["items"]))
            failures = sum("error" in r for r in results)
            result = {"results": results}
    except Exception as error:
        print("Private lookup failed:", type(error).__name__, file=sys.stderr)
        result = {"error": "Cineplex lookup failed. Please try again."}
        failures = 1
    exchange({"operation": "finish", "lease": task["lease"], "result": result})
    print("Private scan accepted, failed lookups:", failures)
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
