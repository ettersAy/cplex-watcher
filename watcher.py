#!/usr/bin/env python3
"""Check Cineplex ticket availability and notify Telegram on a change."""

import html
import json
import os
import re
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

from seat_watcher import request_theatrical_json
from notification_preferences import load_preferences, notification_chat_ids, recipient_key, telegram_chat_ids

ROOT = Path(__file__).parent
MOVIES_FILE = ROOT / "movies.json"
SALES_STARTED_FILE = ROOT / "sales-started.json"
STATE_FILE = ROOT / "state.json"
USER_AGENT = "CineplexTicketWatcher/1.0 (personal ticket availability monitor)"
# Cineplex serves this static Next.js data endpoint even when a hosted runner
# receives an anti-bot HTML page without __NEXT_DATA__. Update only if Cineplex
# changes its Next.js build and the fallback reports HTTP 404.
NEXT_BUILD_ID = "dMZo1h-2zVfKeg1QAE-PC"
GEORGE_MICHAEL_FAITH_TOUR_SLUG = "george-michael-the-faith-tour"
MONTREAL_CITY = "Montréal"


def movie_slug(url):
    return urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]


def city_key(value):
    return unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode().strip().casefold()


def film_sessions(showtimes, film_id, theatre_id):
    for block in showtimes:
        if str(block["theatreId"]) != str(theatre_id):
            continue
        for date_block in block["dates"]:
            for film in date_block["movies"]:
                if str(film["id"]) != str(film_id):
                    continue
                for experience in film["experiences"]:
                    for session in experience["sessions"]:
                        yield experience, session


def find_bookable_session(showtimes, film_id, theatre_id):
    for _, session in film_sessions(showtimes, film_id, theatre_id):
        if (session["isShowtimeEnabledOnline"] is True
                and session["vistaSessionId"] and session["isSoldOut"] is False
                and session["isInThePast"] is False):
            return session
    return None


def find_city_showtime(film_id, city):
    """Return the first bookable session in the city, or None after a valid empty check."""
    params = {"language": "en", "filmId": film_id}
    theatres = request_theatrical_json("theatres", params)
    try:
        for group in ("favouriteTheatres", "nearbyTheatres", "otherTheatres"):
            for theatre in theatres[group]:
                if city_key(theatre["location"]["city"]) != city_key(city):
                    continue
                theatre_params = {**params, "locationId": theatre["theatreId"]}
                dates = request_theatrical_json("dates/bookable", theatre_params, response_type=list)
                for date in dates:
                    day = datetime.fromisoformat(date)
                    shows = request_theatrical_json("showtimes", {
                        **theatre_params, "date": f"{day.month}/{day.day}/{day.year}",
                    }, response_type=list)
                    session = find_bookable_session(shows, film_id, theatre["theatreId"])
                    if session:
                        return {
                            "theatreId": theatre["theatreId"],
                            "theatreName": theatre["theatreName"],
                            "showtimeId": session["vistaSessionId"],
                            "startsAt": session["showStartDateTime"],
                        }
    except (KeyError, TypeError) as error:
        raise ValueError(f"Cineplex city-showtime response has an unexpected format: {error}") from error
    return None


def request_json(url, data=None):
    payload = urlencode(data).encode() if data else None
    request = Request(url, data=payload, headers={"User-Agent": USER_AGENT})
    with urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def find_movie_details(value):
    """Return the first object containing Cineplex's movie status fields."""
    if isinstance(value, dict):
        if "hasShowtimes" in value and ("releaseDate" in value or "title" in value):
            return value
        for child in value.values():
            found = find_movie_details(child)
            if found:
                return found
    elif isinstance(value, list):
        for child in value:
            found = find_movie_details(child)
            if found:
                return found
    return None


def movie_info(url):
    request = Request(url, headers={"User-Agent": USER_AGENT})
    with urlopen(request, timeout=30) as response:
        page = response.read().decode("utf-8")

    match = re.search(
        r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
        page,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if match:
        details = find_movie_details(json.loads(html.unescape(match.group(1))))
    else:
        slug = movie_slug(url)
        data_url = f"https://www.cineplex.com/next-static-files/_next/data/{NEXT_BUILD_ID}/movie/{slug}.json"
        fallback_request = Request(data_url, headers={"User-Agent": USER_AGENT})
        with urlopen(fallback_request, timeout=30) as response:
            details = find_movie_details(json.loads(response.read().decode("utf-8")))
    if not details:
        raise ValueError("Cineplex page did not contain movie ticket status")

    return {"name": details.get("title") or details.get("movieTitle") or movie_slug(url),
            "releaseDate": details.get("releaseDate"), "filmId": details.get("id"),
            "hasShowtimes": bool(details["hasShowtimes"]), "url": url}


def get_movie(url):
    details = movie_info(url)
    national_sales = details["hasShowtimes"]
    showtime = None
    # Before national sales start there is no need to request theatres and dates.
    if national_sales:
        if not details["filmId"]:
            raise ValueError("Cineplex movie details did not contain a film ID for the Montréal check")
        showtime = find_city_showtime(details["filmId"], MONTREAL_CITY)
    return {
        "name": details["name"],
        "releaseDate": details.get("releaseDate"),
        "city": MONTREAL_CITY,
        "nationalHasShowtimes": national_sales,
        "hasShowtimes": showtime is not None,
        "showtime": showtime,
        "url": url,
    }


def rearm_montreal_watch(movies, sales_started, state):
    """Replace the old national result once; respect later completion or removal."""
    key = GEORGE_MICHAEL_FAITH_TOUR_SLUG
    if state["movies"].get(key, {}).get("city") == MONTREAL_CITY:
        return False
    existing = next((movie for movie in movies + sales_started if movie_slug(movie["url"]) == key), None)
    if existing is None:
        return False
    if not any(movie_slug(movie["url"]) == key for movie in movies):
        movies.append({key: existing[key] for key in ("url", "name", "subscribers", "unfollowers") if key in existing})
    sales_started[:] = [movie for movie in sales_started if movie_slug(movie["url"]) != key]
    state["movies"][key] = {"city": MONTREAL_CITY}
    print("Rearmed George Michael for Montréal ticket sales")
    return True


def sale_alert_chat_ids(url, default_chat_ids, secondary_chat_ids, subscribers=(), unfollowers=()):
    """Owners get every movie unless they unfollow; friends get their followed movies."""
    from ticket_membership import effective_ticket_recipients
    return effective_ticket_recipients(url, default_chat_ids, secondary_chat_ids, subscribers, unfollowers)


def send_telegram(token, chat_ids, text, parse_mode=None, reply_markup=None):
    for chat_id in telegram_chat_ids(chat_ids):
        data = {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}
        if parse_mode:
            data["parse_mode"] = parse_mode
        if reply_markup:
            data["reply_markup"] = json.dumps(reply_markup)
        result = request_json(f"https://api.telegram.org/bot{token}/sendMessage", data)
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise ValueError("Telegram did not confirm the message")


def main():
    movies = json.loads(MOVIES_FILE.read_text())
    preferences = load_preferences(ROOT)
    sales_started = json.loads(SALES_STARTED_FILE.read_text()) if SALES_STARTED_FILE.exists() else []
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {"movies": {}}
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_ids = os.getenv("TELEGRAM_RECIPIENTS") or os.getenv("TELEGRAM_CHAT_IDS") or os.getenv("TELEGRAM_CHAT_ID")
    george_michael_chat_ids = os.getenv("TELEGRAM_GEORGE_MICHAEL_ALERT_CHAT_IDS")
    changed = rearm_montreal_watch(movies, sales_started, state)
    active_movies = []

    for movie in movies:
        url = movie["url"]
        key = movie_slug(url)
        if movie.get("unfollowers") and (chat_ids or george_michael_chat_ids) and not sale_alert_chat_ids(
            url, chat_ids, george_michael_chat_ids, movie.get("subscribers", []), movie["unfollowers"]
        ):
            # Retain the exclusions so a future watch does not revive another person's subscription.
            active_movies.append(movie)
            continue
        previous = state["movies"].get(key, {})
        try:
            current = get_movie(url)
        except (HTTPError, URLError, TimeoutError, ValueError) as error:
            print(f"WARNING: Could not check {url}: {error}", file=sys.stderr)
            previous.update({
                "name": movie.get("name") or previous.get("name") or key,
                "url": url,
                "lastCheckedAt": datetime.now(timezone.utc).isoformat(),
                "lastCheckStatus": "failed",
                "lastError": str(error),
            })
            state["movies"][key] = previous
            changed = True
            active_movies.append(movie)
            continue

        status = "Started" if current["hasShowtimes"] else "Not Yet"
        location = f" in {current['city']}" if current.get("city") else ""
        print(f"{current['name']}{location}: {status}")

        if current.get("city") == MONTREAL_CITY and previous.get("city") != MONTREAL_CITY:
            # An old national alert must not suppress the eventual Montréal alert.
            previous.pop("alerted", None)
        previous.update(current)
        previous["lastCheckedAt"] = datetime.now(timezone.utc).isoformat()
        previous["lastCheckStatus"] = "success"
        previous.pop("lastError", None)
        state["movies"][key] = previous
        changed = True

        # National sales are a progress notice. Only Montréal availability completes a watch.
        waiting_for_montreal = current.get("nationalHasShowtimes") and not current["hasShowtimes"]
        alert_key = "nationalAlerted" if waiting_for_montreal else "alerted"
        if (current["hasShowtimes"] or waiting_for_montreal) and not previous.get(alert_key):
            try:
                alert_chat_ids = sale_alert_chat_ids(url, chat_ids, george_michael_chat_ids, movie.get("subscribers", []), movie.get("unfollowers", []))
                if not token or not alert_chat_ids:
                    raise ValueError("Telegram alert credentials are missing; keeping the watch for retry")
                alert_chat_ids = notification_chat_ids(alert_chat_ids, f"ticket:{key}", preferences)
                link = f"<a href=\"{html.escape(current['url'], quote=True)}\">{html.escape(current['name'])}</a>"
                message = (f"Ticket sales have started for {link}, but not in Montréal. "
                           "I'm now watching for Montréal tickets." if waiting_for_montreal else
                           f"Tickets are now on sale{html.escape(location)} for {link}.")
                showtime = current.get("showtime")
                if showtime:
                    when = datetime.fromisoformat(showtime["startsAt"]).strftime("%b %d at %I:%M %p")
                    message += f"\n{html.escape(showtime['theatreName'])} · {when}"
                if alert_chat_ids:
                    send_telegram(
                        token,
                        ",".join(alert_chat_ids),
                        message,
                        parse_mode="HTML",
                    )
            except (HTTPError, URLError, TimeoutError, ValueError) as error:
                previous["lastCheckStatus"] = "failed"
                previous["lastError"] = f"Telegram sale alert failed: {error}"
                print(f"WARNING: watcher.main could not notify for {url}: {error}", file=sys.stderr)
                active_movies.append(movie)
                continue
            previous[alert_key] = True
            print(f"  Telegram {alert_key} sent to {len(alert_chat_ids)} recipient(s)" if alert_chat_ids
                  else "  All recipients opted out; no alert sent")

        if current["hasShowtimes"]:
            completed = next((existing for existing in sales_started if existing["url"] == url), None)
            if completed is None:
                completed = {
                    **movie,
                    "url": url,
                    "name": current["name"],
                    "salesStartedAt": previous["lastCheckedAt"],
                }
                sales_started.append(completed)
                print("  Moved to sales-started list")
            if movie.get("subscribers"):
                completed["subscribers"] = list(dict.fromkeys(completed.get("subscribers", []) + movie["subscribers"]))
            if movie.get("unfollowers"):
                completed["unfollowers"] = list(movie["unfollowers"])
            else:
                completed.pop("unfollowers", None)
            continue

        active_movies.append(movie)

    if changed:
        MOVIES_FILE.write_text(json.dumps(active_movies, indent=2) + "\n")
        SALES_STARTED_FILE.write_text(json.dumps(sales_started, indent=2) + "\n")
        STATE_FILE.write_text(json.dumps(state, indent=2) + "\n")


if __name__ == "__main__":
    main()
