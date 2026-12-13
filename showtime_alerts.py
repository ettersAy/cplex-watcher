"""Notify the owner when Cineplex puts a new eligible Dune date on sale."""

import json
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from notification_preferences import load_preferences, recipient_key, telegram_chat_ids, watches_enabled
from seat_watcher import request_theatrical_json
from watcher import send_telegram

THEATRE_ID = 9406
WATCH_ID = 61104
PARENT_FILM_ID = 37998
# The previous production check established that dates through January 14 were already listed.
FIRST_NEW_DATE = date(2027, 1, 15)
LAST_DATE = date(2027, 1, 31)
MOVIE_URL = "https://www.cineplex.com/movie/imax70-dune-part-three-the-imax-experience-in"
MONTREAL = ZoneInfo("America/Toronto")


def eligible_times(blocks, day, now):
    starts = set()
    for theatre in blocks:
        if str(theatre["theatreId"]) != str(THEATRE_ID):
            continue
        for entry in theatre["dates"]:
            for movie in entry["movies"]:
                if str(movie["id"]) not in {str(PARENT_FILM_ID), str(WATCH_ID)}:
                    continue
                for experience in movie["experiences"]:
                    formats = {value.lower() for value in experience["experienceTypes"]}
                    if not {"imax", "70mm"} <= formats:
                        continue
                    for session in experience["sessions"]:
                        if not session["vistaSessionId"] or not session["isShowtimeEnabledOnline"] or session["isInThePast"]:
                            continue
                        start = datetime.fromisoformat(session["showStartDateTime"]).replace(tzinfo=MONTREAL)
                        if start <= now or start.date() != day:
                            continue
                        if day.weekday() >= 5 or time(18) <= start.time() < time(20):
                            starts.add(start)
    return sorted(starts)


def discover_dates(now, *, from_date=FIRST_NEW_DATE, through_date=LAST_DATE, fetch=request_theatrical_json):
    params = {"language": "en", "locationId": THEATRE_ID, "filmId": WATCH_ID}
    published = {date.fromisoformat(value[:10]) for value in fetch("dates/bookable", params, response_type=list)}
    pending = sorted(day for day in published if max(from_date, now.date()) <= day <= through_date)
    found = {}
    for day in pending:
        blocks = fetch("showtimes", {**params, "date": f"{day.month}/{day.day}/{day.year}"}, response_type=list)
        times = eligible_times(blocks, day, now)
        if times:
            found[day.isoformat()] = times
    return found


def format_message(found, dates):
    lines = ["🎟️ Dune: Part Three · New dates on sale", "IMAX 70mm · Cinéma Banque Scotia Montréal", ""]
    for day in dates:
        label = date.fromisoformat(day).strftime("%a, %b %d")
        times = ", ".join(start.strftime("%I:%M %p").lstrip("0") for start in found[day])
        lines.append(f"{label}: {times}")
    lines.extend(["", "This is a showtime alert, not a matching-seat alert.", MOVIE_URL])
    return "\n".join(lines)


def notify_new_dates(state, found, recipients, deliver):
    sent = state.setdefault("duneNewDatesNotified", {})
    for key, chat_id in recipients.items():
        prior = set(sent.get(key, []))
        new_dates = sorted(found.keys() - prior)
        if not new_dates:
            continue
        # Mark dates only after Telegram accepts the notice; a failed recipient can retry.
        try:
            deliver(chat_id, format_message(found, new_dates))
        except Exception as error:
            print(f"::warning::Dune new-date Telegram delivery failed: {type(error).__name__}")
            continue
        sent[key] = sorted(prior.union(new_dates))
        print(f"Telegram accepted Dune new showtime dates: {', '.join(new_dates)}")


def check(root, state_path, token, owner_chat_ids, now, slot):
    if not token or not owner_chat_ids or now.date() > LAST_DATE:
        return
    state = json.loads(state_path.read_text())
    if state.get("lastDuneNewDateCheckSlot", -1) >= slot:
        print(f"Dune new-date check already ran for slot {slot}")
        return
    preferences = load_preferences(root)
    recipients = {}
    for chat_id in telegram_chat_ids(owner_chat_ids):
        key = recipient_key(chat_id)
        if watches_enabled(preferences.get(key, {}), f"seat:{WATCH_ID}"):
            recipients[key] = chat_id
    if not recipients:
        return
    found = discover_dates(now)
    print(f"Dune new-date check: {len(found)} eligible date(s) from {FIRST_NEW_DATE} through {LAST_DATE}")
    if found:
        notify_new_dates(state, found, recipients, lambda chat_id, msg: send_telegram(token, chat_id, msg))
    state["lastDuneNewDateCheckSlot"] = slot
    state_path.write_text(json.dumps(state, indent=2) + "\n")
