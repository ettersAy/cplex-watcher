#!/usr/bin/env python3
"""GitHub Action command handler for seat-watch configuration changes."""

import argparse
import json
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from notification_preferences import configured_recipients, load_preferences, telegram_chat_ids, watches_enabled
from pathlib import Path

from seat_watcher import (
    _read_json,
    _remove_showtime_entries,
    _write_json,
    availability_url,
    layout_url,
    request_json,
    request_showtime_detail,
    preview_url,
    select_seats,
)

DEFAULT_RULE = {"E": [[9, 17]], "F": [[14, 23]], "G": [[14, 23]], "H": [[14, 23]], "I": [[14, 23]]}


def read_payload(value):
    try:
        result = json.loads(value)
    except json.JSONDecodeError as error:
        raise ValueError(f"Request payload must be JSON: {error.msg}") from error
    if not isinstance(result, dict):
        raise ValueError("Request payload must be a JSON object")
    return result


def valid_showtime_id(value):
    if not isinstance(value, str) or not value.isdigit():
        raise ValueError("Showtime ID must contain digits only")
    return value


def validate_rule(rule):
    if not isinstance(rule, dict) or not rule:
        raise ValueError("Seat rule is required")
    normalized = {}
    for row, ranges in rule.items():
        normalized_row = row.upper() if isinstance(row, str) else ""
        if not re.fullmatch(r"[A-Z]+", normalized_row) or not isinstance(ranges, list) or not ranges:
            raise ValueError("Seat rule must contain row ranges such as E: [[9, 17]]")
        if normalized_row in normalized:
            raise ValueError(f"Seat rule contains row {normalized_row} more than once")
        normalized_ranges = []
        for seat_range in ranges:
            if (
                not isinstance(seat_range, list)
                or len(seat_range) != 2
                or any(not isinstance(number, int) or isinstance(number, bool) for number in seat_range)
            ):
                raise ValueError("Each seat range must contain two positive integers")
            start, end = seat_range
            if start <= 0 or end <= 0 or start > end:
                raise ValueError("Seat ranges must use positive ascending numbers")
            if any(start <= previous_end and end >= previous_start for previous_start, previous_end in normalized_ranges):
                raise ValueError(f"Overlapping seat range for row {normalized_row}")
            normalized_ranges.append([start, end])
        normalized[normalized_row] = normalized_ranges
    return normalized


def validate_watch(payload):
    name = payload.get("name")
    theatre_id = payload.get("theatreId")
    theatre_name = payload.get("theatreName")
    showtimes = payload.get("showtimes")
    rule = payload.get("rule")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
        raise ValueError("Watch name is required and must be at most 80 characters")
    if not isinstance(theatre_id, str) or not theatre_id.isdigit():
        raise ValueError("Theatre ID must contain digits only")
    if not isinstance(theatre_name, str) or not theatre_name.strip():
        raise ValueError("Theatre name is required")
    rule = validate_rule(rule)
    if not isinstance(showtimes, list) or not showtimes:
        raise ValueError("Provide at least one showtime")
    normalized = {}
    for item in showtimes:
        if not isinstance(item, dict):
            raise ValueError("Each showtime must be an object")
        showtime_id = valid_showtime_id(item.get("id"))
        if showtime_id in normalized:
            raise ValueError(f"Showtime #{showtime_id} was provided more than once")
        # A showtime ID is sufficient for the seat-layout and availability APIs.
        # Date/time are optional display metadata and must never prevent a
        # Telegram command from adding a watch.
        metadata = {"enabled": True}
        if isinstance(item.get("startsAt"), str) and item["startsAt"].strip():
            metadata["startsAt"] = item["startsAt"].strip()
        if isinstance(item.get("displayTime"), str) and item["displayTime"].strip():
            metadata["displayTime"] = item["displayTime"].strip()
        normalized[showtime_id] = metadata
    return {
        "id": "", "name": name.strip(), "enabled": True, "theatreId": theatre_id,
        "theatreName": theatre_name.strip(), "rule": rule, "showtimes": normalized,
    }


def showtime_display_metadata(detail, theatre_id, showtime_id):
    """Keep only the date/time fields needed by the UI and Telegram output."""
    if str(detail.get("theatreId")) != str(theatre_id):
        raise ValueError(f"Showtime #{showtime_id} does not belong to theatre #{theatre_id}")
    showtime = detail.get("showtime")
    if not isinstance(showtime, dict) or str(showtime.get("vistaSessionId")) != str(showtime_id):
        raise ValueError(f"Cineplex detail response does not match showtime #{showtime_id}")
    starts_at = showtime.get("showStartDateTime")
    show_date = detail.get("showDate")
    if not isinstance(starts_at, str) or not isinstance(show_date, str):
        raise ValueError(f"Cineplex detail response for #{showtime_id} is missing its date/time")
    try:
        parsed = datetime.fromisoformat(starts_at)
    except ValueError as error:
        raise ValueError(f"Cineplex detail response for #{showtime_id} has an invalid start time") from error
    metadata = {
        "showDate": show_date,
        "startsAt": starts_at,
        "displayTime": parsed.strftime("%b %d, %-I:%M %p").replace(" 0", " "),
    }
    for field in ("seatMapUrl", "ticketingUrl", "ticketingRedesignUrl", "getTicketingUrlApi", "deeplinkUrl", "showtimeShareKey", "showStartDateTimeUtc", "isInThePast", "isReservedSeating", "isShowtimeEnabledOnline", "seatsRemaining", "isSoldOut", "auditorium"):
        if field in showtime:
            metadata[field] = showtime[field]
    return metadata


def watch_movie_metadata(detail):
    """Keep the stable movie/theatre fields needed by seat watches and the UI."""
    movie = detail.get("movie")
    movie_id = detail.get("movieId")
    theatre = detail.get("theatre")
    if not isinstance(movie, str) or not movie.strip() or not isinstance(movie_id, int) or not isinstance(theatre, str) or not theatre.strip():
        raise ValueError("Cineplex detail response is missing movie or theatre metadata")
    metadata = {"movie": movie.strip(), "movieId": movie_id, "theatre": theatre.strip()}
    if isinstance(detail.get("runtimeInMinutes"), int): metadata["runtimeInMinutes"] = detail["runtimeInMinutes"]
    if isinstance(detail.get("experienceTypes"), list) and all(isinstance(value, str) for value in detail["experienceTypes"]): metadata["experienceTypes"] = detail["experienceTypes"]
    return metadata


def command_result_html(result):
    """Render the action result as one compact, safe Telegram HTML message."""
    operation = result["operation"]
    if operation == "unfollow_batch":
        return f"Stopped following {result['changed']} of {result['total']} earlier screenings. Check /listseats."
    watch = result["watch"]
    watch_name = re.sub(r"[&<>\"']", lambda match: {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[match.group()], watch["name"])
    theatre_name = re.sub(r"[&<>\"']", lambda match: {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[match.group()], watch["theatreName"])
    theatre_id = re.sub(r"[&<>\"']", lambda match: {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[match.group()], str(watch["theatreId"]))
    titles = {
        "add_showtime": "Showtime added",
        "stop_showtime": "Showtime stopped",
        "create": "Seat watch started",
        "edit": "Seat watch updated",
        "stop": "Seat watch stopped",
        "delete": "Seat watch deleted",
        "refresh": "Seat watch refreshed",
        "follow_preview": "You’re watching this showtime" if result.get("added") else "You’re already watching this showtime",
    }
    lines = [f"✅ <b>{titles[operation]}</b>", f"<b>{watch_name}</b> · {theatre_name} · #{theatre_id}"]
    showtime_id = result.get("showtimeId")
    if showtime_id:
        showtime = watch["showtimes"][showtime_id]
        display_time = re.sub(r"[&<>\"']", lambda match: {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[match.group()], showtime.get("displayTime", "Time unavailable"))
        url = preview_url(str(watch["theatreId"]), showtime_id)
        lines.append(f'<a href="{url}">#{showtime_id} · {display_time}</a>')
    if operation in {"create", "edit", "add_showtime", "refresh"}:
        lines.append(f"📖 <code>/seatinfo {watch_name}</code>")
    if operation == "follow_preview":
        lines.append("🔕 Your seat alerts are paused." if result.get("muted") else "🔔 You’ll get an alert when matching seats open.")
        lines.append("Use <code>/listseats</code> to see your followed showtimes.")
    else:
        lines.append('🌐 <a href="https://ettersay.github.io/cplex-watcher/">Web interface</a>')
    return "\n\n".join(lines)


def validate_showtimes(watch, *, fetch_detail=request_showtime_detail, fetch_json=request_json, details=None):
    movie_id = None
    for showtime_id in watch["showtimes"]:
        detail = (details or {}).get(showtime_id) or fetch_detail(watch["theatreId"], showtime_id)
        metadata = watch_movie_metadata(detail)
        if movie_id is not None and metadata["movieId"] != movie_id:
            raise ValueError("All showtimes in a seat watch must belong to the same Cineplex movie")
        movie_id = metadata["movieId"]
        watch.update(metadata)
        watch["showtimes"][showtime_id].update(showtime_display_metadata(detail, watch["theatreId"], showtime_id))
        layout = fetch_json(layout_url(watch["theatreId"], showtime_id))
        if not select_seats(layout, watch["rule"]):
            raise ValueError(f"Showtime #{showtime_id} has no seats matching this watch rule")
        availability = fetch_json(availability_url(watch["theatreId"], showtime_id))
        if not isinstance(availability.get("seatAvailabilities"), dict):
            raise ValueError(f"Showtime #{showtime_id} returned invalid availability data")
    watch["id"] = str(movie_id)


def register_preview_watch(watches, theatre_id, showtime_id, *, fetch_detail=request_showtime_detail, fetch_json=request_json):
    """Register a preview URL showtime, reusing a matching movie/theatre watch."""
    detail = fetch_detail(theatre_id, showtime_id)
    profile = watch_movie_metadata(detail)
    movie_name, theatre_name = profile["movie"], profile["theatre"]
    matching = next((watch for watch in watches.values() if watch.get("enabled") and watch.get("movieId") == profile["movieId"] and str(watch.get("theatreId")) == theatre_id), None)
    if matching:
        candidate = {**matching, "showtimes": {showtime_id: {"enabled": True}}}
        validate_showtimes(candidate, fetch_detail=fetch_detail, fetch_json=fetch_json, details={showtime_id: detail})
        matching["showtimes"][showtime_id] = candidate["showtimes"][showtime_id]
        return matching, "add_showtime"
    watch = validate_watch({"name": movie_name, "theatreId": theatre_id, "theatreName": theatre_name, "rule": DEFAULT_RULE, "showtimes": [{"id": showtime_id}]})
    validate_showtimes(watch, fetch_detail=fetch_detail, fetch_json=fetch_json, details={showtime_id: detail})
    if watch["id"] in watches:
        raise ValueError(f"A seat watch for Cineplex movie #{watch['id']} already exists")
    watches[watch["id"]] = watch
    return watch, "create"


def ensure_upcoming(showtime):
    start = showtime.get("showStartDateTimeUtc") or showtime.get("startsAt")
    if showtime.get("completed") or showtime.get("isInThePast"):
        raise ValueError("This showtime has already passed.")
    if start:
        when = datetime.fromisoformat(start.replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=ZoneInfo("America/Toronto"))
        if when <= datetime.now(ZoneInfo("America/Toronto")):
            raise ValueError("This showtime has already passed.")


def follow_preview(watches, theatre_id, showtime_id, key, owner, *, fetch_detail=request_showtime_detail, fetch_json=request_json):
    # Join the exact theatre/session, including a manually stopped but upcoming date.
    watch = next((watch for watch in watches.values() if str(watch["theatreId"]) == theatre_id
                  and showtime_id in watch["showtimes"]), None)
    reenabled = False
    if watch:
        showtime = watch["showtimes"][showtime_id]
        ensure_upcoming(showtime)
        if not watch["enabled"] or not showtime["enabled"]:
            if not owner:
                raise ValueError("This showtime was disabled by the watcher owner.")
            watch["enabled"] = showtime["enabled"] = True
            reenabled = True
    else:
        detail = fetch_detail(theatre_id, showtime_id)
        movie = watch_movie_metadata(detail)
        metadata = showtime_display_metadata(detail, theatre_id, showtime_id)
        ensure_upcoming(metadata)
        movie_id = str(movie["movieId"])
        watch_id = movie_id
        if movie_id in watches and str(watches[movie_id]["theatreId"]) != theatre_id:
            watch_id = f"{movie_id}-{theatre_id}"
        watch = watches.get(watch_id)
        if watch and not watch["enabled"] and not owner:
            raise ValueError("Seat watching for this movie and theatre was disabled by the watcher owner.")
        candidate = {**(watch or validate_watch({"name": movie["movie"], "theatreId": theatre_id,
                         "theatreName": movie["theatre"], "rule": DEFAULT_RULE, "showtimes": [{"id": showtime_id}]})),
                     "showtimes": {showtime_id: {"enabled": True}}}
        validate_showtimes(candidate, fetch_detail=fetch_detail, fetch_json=fetch_json, details={showtime_id: detail})
        showtime = candidate["showtimes"][showtime_id]
        if not owner:
            showtime["notifyDefaults"] = False
        if watch:
            watch["enabled"] = True
            watch["showtimes"][showtime_id] = showtime
        else:
            watch = {**candidate, "id": watch_id}
            watches[watch_id] = watch
        if owner:
            return watch, True
    if owner and showtime.get("notifyDefaults", True):
        return watch, reenabled
    subscribers = showtime.setdefault("subscribers", [])
    if key in subscribers:
        return watch, reenabled
    subscribers.append(key)
    return watch, True


def unfollow_batch(watches, payload, recipient, available):
    """Remove only the caller's follows. Keep the shared watch and other subscribers."""
    owners, _, recipients = configured_recipients()
    if recipient not in recipients:
        raise ValueError("Unknown seat recipient")
    owner = recipients[recipient] in telegram_chat_ids(owners)
    targets = {(item["theatreId"], item["showtimeId"]) for item in payload["items"]}
    changed = 0
    for watch in watches.values():
        if not watch.get("enabled"):
            continue
        for sid, show in watch["showtimes"].items():
            if not show.get("enabled") or (str(watch["theatreId"]), sid) not in targets:
                continue
            subscribed = recipient in show.get("subscribers", [])
            default = owner and show.get("notifyDefaults", True)
            if default:
                show["notifyDefaults"] = False
            if subscribed:
                show["subscribers"].remove(recipient)
                if not show["subscribers"]:
                    del show["subscribers"]
            if subscribed or default:
                changed += 1
                if not show.get("notifyDefaults", True) and not show.get("subscribers"):
                    show["enabled"] = False
                    _remove_showtime_entries(available, watch["name"], str(watch["theatreId"]), sid)
    return {"operation": "unfollow_batch", "changed": changed, "total": len(targets)}


def run(root, operation, payload_value, watch_id, recipient=""):
    config_path = root / "seat-watches.json"
    state_path = root / "seat-watch-state.json"
    available_path = root / "available-seat-list.json"
    config = _read_json(config_path, {"watches": {}})
    state = _read_json(state_path, {"watches": {}})
    available = _read_json(available_path, {})
    watches = config.setdefault("watches", {})
    if operation == "unfollow_batch":
        result = unfollow_batch(watches, read_payload(payload_value), recipient, available)
        _write_json(config_path, config)
        _write_json(available_path, available)
        return result
    follow_result = {}
    if operation in {"watch_preview", "follow_preview"}:
        payload = read_payload(payload_value)
        theatre_id = payload.get("theatreId")
        showtime_id = payload.get("showtimeId")
        if not isinstance(theatre_id, str) or not theatre_id.isdigit():
            raise ValueError("Theatre ID must contain digits only")
        showtime_id = valid_showtime_id(showtime_id)
        if operation == "follow_preview":
            owners, _, recipients = configured_recipients()
            if recipient not in recipients:
                raise ValueError("This Telegram account is not authorized for seat watches.")
            owner = recipients[recipient] in telegram_chat_ids(owners)
            watch, added = follow_preview(watches, theatre_id, showtime_id, recipient, owner)
            muted = not watches_enabled(load_preferences(root).get(recipient, {}), f"seat:{watch['id']}")
            follow_result = {"added": added, "friendAdded": added and not owner, "muted": muted}
            completed_operation = operation
        else:
            watch, completed_operation = register_preview_watch(watches, theatre_id, showtime_id)
        message = f"Saved preview showtime #{showtime_id} for {watch['name']}."
    elif operation in {"create", "edit"}:
        watch = validate_watch(read_payload(payload_value))
        target_id = watch_id
        if operation == "edit" and target_id not in watches:
            raise ValueError("Seat watch was not found")
        if operation == "edit":
            old = watches[target_id]
            for old_showtime_id in old.get("showtimes", {}):
                _remove_showtime_entries(available, old["name"], old["theatreId"], old_showtime_id)
            state.setdefault("watches", {}).pop(target_id, None)
        validate_showtimes(watch)
        if operation == "create":
            target_id = watch["id"]
            if target_id in watches:
                raise ValueError(f"A watch for Cineplex movie #{target_id} already exists")
        elif target_id.split("-", 1)[0] != watch["id"]:
            raise ValueError("Edited showtimes must belong to the same Cineplex movie")
        elif old["theatreId"] == watch["theatreId"]:
            for session, showtime in watch["showtimes"].items():
                previous = old["showtimes"].get(session, {})
                showtime.update({key: previous[key] for key in ("subscribers", "notifyDefaults") if key in previous})
        watches[target_id] = {**watch, "id": target_id}
        message = f"Saved seat watch {watch['name']}."
    elif operation == "stop":
        watch = watches.get(watch_id)
        if not watch:
            raise ValueError("Seat watch was not found")
        watch["enabled"] = False
        for showtime_id in watch.get("showtimes", {}):
            _remove_showtime_entries(available, watch["name"], watch["theatreId"], showtime_id)
        message = f"Stopped seat watch {watch['name']}."
    elif operation == "delete":
        watch = watches.pop(watch_id, None)
        if not watch:
            raise ValueError("Seat watch was not found")
        state.setdefault("watches", {}).pop(watch_id, None)
        for showtime_id in watch.get("showtimes", {}):
            _remove_showtime_entries(available, watch["name"], watch["theatreId"], showtime_id)
        message = f"Deleted seat watch {watch['name']}."
    elif operation == "refresh":
        watch = watches.get(watch_id)
        if not watch or not watch.get("enabled"):
            raise ValueError("No enabled seat watch was found")
        message = f"Refreshed seat watch {watch['name']}."
    elif operation in {"add_showtime", "stop_showtime"}:
        watch = watches.get(watch_id)
        if not watch:
            raise ValueError("Seat watch was not found")
        payload = read_payload(payload_value)
        showtime_id = valid_showtime_id(payload.get("id"))
        if operation == "add_showtime":
            if showtime_id in watch["showtimes"]:
                raise ValueError(f"Showtime #{showtime_id} is already watched for {watch['name']}")
            metadata = {"enabled": True}
            if isinstance(payload.get("startsAt"), str) and payload["startsAt"].strip():
                metadata["startsAt"] = payload["startsAt"].strip()
            if isinstance(payload.get("displayTime"), str) and payload["displayTime"].strip():
                metadata["displayTime"] = payload["displayTime"].strip()
            candidate = {**watch, "showtimes": {showtime_id: metadata}}
            validate_showtimes(candidate)
            watch["showtimes"][showtime_id] = candidate["showtimes"][showtime_id]
            message = f"Added showtime #{showtime_id} to {watch['name']}."
        else:
            if showtime_id not in watch["showtimes"]:
                raise ValueError(f"Showtime #{showtime_id} is not watched for {watch['name']}")
            watch["showtimes"][showtime_id]["enabled"] = False
            _remove_showtime_entries(available, watch["name"], watch["theatreId"], showtime_id)
            message = f"Stopped showtime #{showtime_id} for {watch['name']}."
    else:
        raise ValueError("Unsupported seat-watch operation")
    _write_json(config_path, config)
    _write_json(state_path, state)
    _write_json(available_path, available)
    return {
        "message": message,
        "watchId": watch_id or watch["id"],
        "operation": completed_operation if operation in {"watch_preview", "follow_preview"} else operation,
        **follow_result,
        "watch": watch,
        "showtimeId": showtime_id if operation in {"add_showtime", "stop_showtime", "watch_preview", "follow_preview"} else None,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("create", "edit", "stop", "delete", "add_showtime", "stop_showtime", "refresh", "watch_preview", "follow_preview", "unfollow_batch"))
    parser.add_argument("--payload", default="{}")
    parser.add_argument("--watch-id", default="")
    parser.add_argument("--recipient", default="")
    parser.add_argument("--root", type=Path, default=Path(__file__).parent)
    args = parser.parse_args()
    try:
        print(json.dumps(run(args.root, args.operation, args.payload, args.watch_id, args.recipient)))
    except (OSError, ValueError) as error:
        print(json.dumps({"error": str(error)}))
        raise SystemExit(1)


if __name__ == "__main__":
    main()
