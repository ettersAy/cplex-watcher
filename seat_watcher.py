#!/usr/bin/env python3
"""Pure helpers for Cineplex seat-watch selection, state, and rendering.

Network and GitHub Actions orchestration deliberately live outside these helpers
so the data contract can be tested without calling Cineplex or Telegram.
"""

from __future__ import annotations

import html
import gzip
import zlib
import json
import os
import re
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin
from urllib.request import Request, urlopen


SEAT_SECTION_NAMES = ("standardSeats", "dboxSeats", "balconySeats")
SEAT_LABEL_PATTERN = re.compile(r"^([A-Z]+)(\d+)$")
USER_AGENT = "CineplexTicketWatcher/1.0 (personal ticket availability monitor)"
THEATRICAL_BASE_URL = "https://apis.cineplex.com/prod/cpx/theatrical/api/v1"
CINEPLEX_HOME_URL = "https://www.cineplex.com/"
# Public frontend configuration, verified in Cineplex's browser bundle on 2026-11-14.
# This is not a user credential. Rediscover only if Cineplex rejects it.
_discovered_subscription_key = "dcdac5601d864addbc2675a2e96cb1f8"
_subscription_key_discovery_attempted = False


def parse_rule(value: str) -> dict[str, list[list[int]]]:
    """Parse `E9-E17, F14-F23` into the committed rule shape."""
    result: dict[str, list[list[int]]] = {}
    seen: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for item in value.split(","):
        match = re.fullmatch(r"\s*([A-Za-z]+)\s*(\d+)\s*-\s*([A-Za-z]+)\s*(\d+)\s*", item)
        if not match:
            raise ValueError("Seat ranges must look like E9-E17.")
        start_row, start, end_row, end = match.groups()
        row = start_row.upper()
        if row != end_row.upper():
            raise ValueError("A seat range cannot cross rows.")
        start_number, end_number = int(start), int(end)
        if start_number <= 0 or end_number <= 0 or start_number > end_number:
            raise ValueError("Seat ranges must use positive ascending numbers.")
        for previous_start, previous_end in seen[row]:
            if start_number <= previous_end and end_number >= previous_start:
                raise ValueError(f"Overlapping seat range for row {row}.")
        seen[row].append((start_number, end_number))
        result.setdefault(row, []).append([start_number, end_number])
    if not result:
        raise ValueError("Provide at least one seat range.")
    return result


def is_selected_label(label: str, rule: dict[str, list[list[int]]]) -> bool:
    match = SEAT_LABEL_PATTERN.fullmatch(label or "")
    if not match:
        return False
    row, value = match.groups()
    return any(start <= int(value) <= end for start, end in rule.get(row, []))


def select_seats(layout: dict, rule: dict[str, list[list[int]]]) -> dict[str, dict[str, str]]:
    """Return selected API IDs keyed by ID, using visible `seat.label` only."""
    selected: dict[str, dict[str, str]] = {}
    for section_name in SEAT_SECTION_NAMES:
        for row in layout.get(section_name, {}).get("rows", []):
            for seat in row.get("seats", []):
                seat_id = seat.get("id")
                label = seat.get("label")
                if isinstance(seat_id, str) and isinstance(label, str) and is_selected_label(label, rule):
                    selected[seat_id] = {"label": label, "type": seat.get("type", "Unknown")}
    return selected


def watch_seat_key(watch_name: str, theatre_id: str, showtime_id: str, seat_id: str) -> str:
    return "|".join((watch_name, theatre_id, showtime_id, seat_id))


def apply_available_seats(
    available_list: dict,
    *,
    watch_name: str,
    theatre_id: str,
    showtime_id: str,
    selected_seats: dict[str, dict[str, str]],
    seat_availabilities: dict[str, str],
    checked_at: str | None = None,
) -> tuple[list[dict[str, str]], dict]:
    """Return new available seats and the next de-duplication list.

    This function is only called after a successful availability response.
    """
    checked_at = checked_at or datetime.now(timezone.utc).isoformat()
    next_list = dict(available_list)
    currently_available = {
        seat_id
        for seat_id in selected_seats
        if seat_availabilities.get(seat_id) == "Available"
    }
    new_seats: list[dict[str, str]] = []
    for seat_id in sorted(currently_available, key=lambda value: selected_seats[value]["label"]):
        key = watch_seat_key(watch_name, theatre_id, showtime_id, seat_id)
        if key not in next_list:
            entry = {
                "watchName": watch_name,
                "theatreId": theatre_id,
                "showtimeId": showtime_id,
                "seatId": seat_id,
                "seatLabel": selected_seats[seat_id]["label"],
                "availableSince": checked_at,
            }
            next_list[key] = entry
            new_seats.append(entry)
    prefix = f"{watch_name}|{theatre_id}|{showtime_id}|"
    for key in list(next_list):
        if key.startswith(prefix) and next_list[key]["seatId"] not in currently_available:
            del next_list[key]
    return new_seats, next_list


def preview_url(theatre_id: str, showtime_id: str) -> str:
    return f"https://www.cineplex.com/ticketing/preview?theatreId={theatre_id}&showtimeId={showtime_id}"


def grouped_alert_html(
    watch_name: str,
    theatre_id: str,
    showtime_id: str,
    seats: list[dict[str, str]],
    *,
    theatre_name: str = "",
    showtime: dict | None = None,
) -> str:
    """Build one safe Telegram HTML alert for all new seats in a showtime."""
    rows: dict[str, list[int]] = defaultdict(list)
    for seat in seats:
        match = SEAT_LABEL_PATTERN.fullmatch(seat["seatLabel"])
        if match:
            rows[match.group(1)].append(int(match.group(2)))
    details = "\n".join(
        f'<a href="{html.escape(preview_url(theatre_id, showtime_id), quote=True)}">{row}: ' + ", ".join(map(str, sorted(numbers))) + "</a>"
        for row, numbers in sorted(rows.items())
    )
    display_time = str((showtime or {}).get("displayTime") or "Time unavailable")
    date_label, separator, time_label = display_time.partition(", ")
    showtime_label = f"{date_label} · #{showtime_id} · {time_label}" if separator else f"#{showtime_id} · {display_time}"
    theatre_label = theatre_name or "Theatre"
    return (
        f"🪑 <b>New selected seats — {html.escape(watch_name)}</b>\n"
        f"{html.escape(theatre_label)} · #{html.escape(theatre_id)}\n\n"
        f"<b>{html.escape(showtime_label)}</b>\n"
        f"{details}\n\n"
        f"—\n"
        f"⏹ <code>/stopshowtime {html.escape(watch_name)} {html.escape(showtime_id)}</code>\n"
        f"🌐 <a href=\"https://ettersay.github.io/cplex-watcher/\">Web interface</a>"
    )


def _read_json(path: Path, default):
    return json.loads(path.read_text()) if path.exists() else default


def _write_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n")


def request_json(url: str, headers: dict[str, str] | None = None, *, response_type=dict):
    request = Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urlopen(request, timeout=30) as response:
        if response.status == 204 and response_type is list:
            return []
        body = response.read()
        if response.headers.get("Content-Encoding", "").lower() == "gzip":
            try:
                body = gzip.decompress(body)
            except (OSError, EOFError, zlib.error) as error:
                raise ValueError("Invalid compressed Cineplex JSON") from error
        value = json.loads(body.decode("utf-8"))
    if not isinstance(value, response_type):
        expected = "object" if response_type is dict else "array"
        raise ValueError(f"Cineplex response must be a JSON {expected}")
    return value


def layout_url(theatre_id: str, showtime_id: str) -> str:
    return f"https://apis.cineplex.com/prod/ticketing/api/v1/theatre/{theatre_id}/showtime/{showtime_id}/seat-layout"


def availability_url(theatre_id: str, showtime_id: str) -> str:
    return f"https://apis.cineplex.com/prod/ticketing/api/v1/theatre/{theatre_id}/showtime/{showtime_id}/seat-availability"


def showtime_detail_url(theatre_id: str, showtime_id: str) -> str:
    """Return Cineplex's one-time metadata endpoint for a known showtime."""
    return f"{THEATRICAL_BASE_URL}/theatres/{theatre_id}/showtimes/{showtime_id}"


def _request_text(url: str) -> str:
    request = Request(url, headers={"User-Agent": USER_AGENT})
    with urlopen(request, timeout=30) as response:
        return response.read().decode("utf-8")


def _public_chunk_urls(page: str) -> list[str]:
    urls = []
    for value in re.findall(r'''["']([^"']*_next/static/[^"']*?\.js)["']''', page):
        url = urljoin(CINEPLEX_HOME_URL, value)
        if url not in urls:
            urls.append(url)
    return urls


def _extract_public_subscription_key(source: str) -> str | None:
    """Read Cineplex's currently public browser header without persisting it."""
    anchor = "apis.cineplex.com/prod/cpx/theatrical/api"
    for match in re.finditer(re.escape(anchor), source):
        start = max(0, match.start() - 600)
        end = match.end() + 600
        key = re.search(r'''Ocp-Apim-Subscription-Key"?\s*:\s*"([0-9a-f]{32})"''', source[start:end], re.I)
        if key:
            return key.group(1)
    return None


def _discover_public_subscription_key() -> str | None:
    try:
        page = _request_text(CINEPLEX_HOME_URL)
        for url in _public_chunk_urls(page)[:30]:
            try:
                key = _extract_public_subscription_key(_request_text(url))
                if key:
                    return key
            except (HTTPError, URLError, UnicodeDecodeError) as error:
                print(f"WARNING: Cineplex public configuration bundle {url}: {error}", file=sys.stderr)
                continue
    except (HTTPError, URLError, UnicodeDecodeError) as error:
        print(f"WARNING: Could not discover Cineplex public API configuration: {error}", file=sys.stderr)
        return None
    return None


def request_theatrical_json(path: str, params=None, *, response_type=dict):
    """Use the same public API configuration for seat metadata and ticket sales."""
    global _discovered_subscription_key, _subscription_key_discovery_attempted
    url = f"{THEATRICAL_BASE_URL}/{path}"
    if params:
        url += "?" + urlencode(params)
    try:
        return request_json(url, {"Ocp-Apim-Subscription-Key": _discovered_subscription_key}, response_type=response_type)
    except HTTPError as error:
        if error.code not in (401, 403) or _subscription_key_discovery_attempted:
            raise
        _subscription_key_discovery_attempted = True
        key = _discover_public_subscription_key()
        if not key or key == _discovered_subscription_key:
            raise
        _discovered_subscription_key = key
    return request_json(
        url,
        {"Ocp-Apim-Subscription-Key": _discovered_subscription_key},
        response_type=response_type,
    )


def request_showtime_detail(theatre_id: str, showtime_id: str) -> dict:
    """Fetch display metadata once while registering a showtime, never while scanning."""
    return request_theatrical_json(f"theatres/{theatre_id}/showtimes/{showtime_id}")


def montreal_timestamp(value: datetime | None = None) -> str:
    from zoneinfo import ZoneInfo

    return (value or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/Toronto")).strftime("%y-%m-%d %H:%M:%S")


def append_log(path: Path, level: str, message: str) -> None:
    lines = path.read_text().splitlines() if path.exists() else []
    lines.append(f"[{montreal_timestamp()}] [{level}] {message}")
    path.write_text("\n".join(lines[-1000:]) + "\n")


def _showtime_prefix(watch_name: str, theatre_id: str, showtime_id: str) -> str:
    return f"{watch_name}|{theatre_id}|{showtime_id}|"


def _remove_showtime_entries(available_list: dict, watch_name: str, theatre_id: str, showtime_id: str) -> None:
    prefix = _showtime_prefix(watch_name, theatre_id, showtime_id)
    for key in [key for key in available_list if key.startswith(prefix)]:
        del available_list[key]


def _validate_availability(value: dict) -> dict[str, str]:
    seats = value.get("seatAvailabilities")
    if not isinstance(seats, dict) or any(not isinstance(key, str) or not isinstance(status, str) for key, status in seats.items()):
        raise ValueError("Cineplex availability response has an invalid seatAvailabilities object")
    return seats


def _fetch_with_retry(fetch_json, url: str, *, sleep=time.sleep, attempts: int = 3) -> dict:
    """Retry only transient network and HTTP service failures.

    Cineplex intermittently answers 403 (anti-bot/rate limiting, seen from
    GitHub runner IPs) and 429; both clear on their own, so back off longer
    for them instead of hammering the API.
    """
    for attempt in range(1, attempts + 1):
        try:
            return fetch_json(url)
        except HTTPError as error:
            transient = error.code in (403, 429) or error.code >= 500
            if not transient or attempt == attempts:
                raise
            sleep(2 if attempt == 1 else 5) if error.code in (403, 429) else sleep(0.25 * attempt)
            continue
        except URLError:
            if attempt == attempts:
                raise
        sleep(0.25 * attempt)
    raise RuntimeError("unreachable retry state")


CIRCUIT_BREAKER_403_LIMIT = 3


def _failure_summary_html(watch_name: str, theatre_id: str, theatre_name: str, failures: list[tuple[str, str]]) -> str:
    """Build one Telegram summary for all showtimes that failed in a scan."""
    count = len(failures)
    noun = "showtime" if count == 1 else "showtimes"
    errors = sorted({error for _, error in failures})
    return (
        f"❌ <b>Seat scan failed — {html.escape(watch_name)}</b>\n"
        f"{html.escape(theatre_name or 'Theatre')} · #{html.escape(theatre_id)}\n\n"
        f"{count} {noun} could not be checked this scan.\n"
        + "\n".join(html.escape(error) for error in errors)
        + f"\nThe watcher will retry automatically in about 5 min.\n\n"
        f"📖 <code>/seatinfo {html.escape(watch_name)}</code>"
    )


def scan_all(root: Path, *, fetch_json=request_json, notify=None, notify_watch=None, sleep=time.sleep, watch_id: str | None = None) -> dict:
    """Scan enabled watches, persist state, and return a safe result summary.

    `fetch_json` and `notify` are injected by tests. `notify(text)` must raise on
    delivery failure; an alert failure is logged but does not erase seat state.
    `notify_watch(watch_id, showtime, text)` lets production apply per-watch recipient preferences.
    """
    config_path = root / "seat-watches.json"
    state_path = root / "seat-watch-state.json"
    available_path = root / "available-seat-list.json"
    log_path = root / "seat-watch.log"
    config = _read_json(config_path, {"watches": {}})
    state = _read_json(state_path, {"watches": {}})
    available_list = _read_json(available_path, {})
    if not isinstance(config.get("watches"), dict):
        raise ValueError("seat-watches.json must contain a watches object")
    if watch_id and watch_id not in config["watches"]:
        raise ValueError("Seat watch was not found")
    append_log(log_path, "info", "seat watcher scan started")
    result = {"watches": 0, "showtimes": 0, "failures": 0, "newSeats": 0}
    consecutive_403s = 0
    circuit_open = False

    for current_watch_id, watch in config["watches"].items():
        if watch_id and current_watch_id != watch_id:
            continue
        if not watch.get("enabled"):
            continue
        result["watches"] += 1
        theatre_id = str(watch["theatreId"])
        watch_name = str(watch["name"])
        rule = watch["rule"]
        watch_state = state.setdefault("watches", {}).setdefault(current_watch_id, {"showtimes": {}})
        # Failures grouped by recipient routing so each audience gets one summary.
        failure_groups: dict[tuple, dict] = {}
        for showtime_id, showtime in watch.get("showtimes", {}).items():
            if not showtime.get("enabled"):
                continue
            result["showtimes"] += 1
            showtime_id = str(showtime_id)
            send_notification = (lambda text: notify_watch(current_watch_id, showtime, text)) if notify_watch else notify
            current = watch_state.setdefault("showtimes", {}).setdefault(showtime_id, {})

            def record_failure(error: Exception) -> None:
                result["failures"] += 1
                checked_at = datetime.now(timezone.utc).isoformat()
                current.update({"lastCheckedAt": checked_at, "lastCheckStatus": "failed", "lastError": str(error)})
                append_log(log_path, "error", f"watch={watch_name} showtime={showtime_id} cineplex availability call failed: {type(error).__name__}: {error}")
                routing = (showtime.get("notifyDefaults", True), tuple(sorted(showtime.get("subscribers", []))))
                group = failure_groups.setdefault(routing, {"showtime": showtime, "failures": []})
                group["failures"].append((showtime_id, str(error)))

            if circuit_open:
                record_failure(RuntimeError("Skipped: Cineplex is returning HTTP 403 Forbidden (rate limited)"))
                continue
            try:
                selected = current.get("selectedSeats", {})
                if not selected:
                    append_log(log_path, "info", f"watch={watch_name} showtime={showtime_id} cineplex layout call initiated")
                    selected = select_seats(_fetch_with_retry(fetch_json, layout_url(theatre_id, showtime_id), sleep=sleep), rule)
                    if not selected:
                        raise ValueError("Seat layout did not contain any seats matching this watch rule")
                    current["selectedSeats"] = selected
                append_log(log_path, "info", f"watch={watch_name} showtime={showtime_id} cineplex availability call initiated")
                availability_response = _fetch_with_retry(fetch_json, availability_url(theatre_id, showtime_id), sleep=sleep)
                seat_availabilities = _validate_availability(availability_response)
                checked_at = datetime.now(timezone.utc).isoformat()
                if availability_response.get("isPostShowtime") is True:
                    showtime["enabled"] = False
                    showtime["completed"] = True
                    current.update({"lastCheckedAt": checked_at, "lastCheckStatus": "completed"})
                    current.pop("lastError", None)
                    _remove_showtime_entries(available_list, watch_name, theatre_id, showtime_id)
                    append_log(log_path, "info", f"watch={watch_name} showtime={showtime_id} completed")
                    continue
                new_seats, available_list = apply_available_seats(
                    available_list,
                    watch_name=watch_name,
                    theatre_id=theatre_id,
                    showtime_id=showtime_id,
                    selected_seats=selected,
                    seat_availabilities=seat_availabilities,
                    checked_at=checked_at,
                )
                current["selectedSeats"] = {
                    seat_id: {**seat, "status": seat_availabilities.get(seat_id, "Missing")}
                    for seat_id, seat in selected.items()
                }
                current.update({"lastCheckedAt": checked_at, "lastCheckStatus": "success"})
                current.pop("lastError", None)
                consecutive_403s = 0
                found = sum(status == "Available" for seat_id, status in seat_availabilities.items() if seat_id in selected)
                append_log(log_path, "info", f"watch={watch_name} showtime={showtime_id} selected_available={found}")
                if new_seats:
                    result["newSeats"] += len(new_seats)
                    if send_notification:
                        try:
                            send_notification(grouped_alert_html(
                                watch_name, theatre_id, showtime_id, new_seats,
                                theatre_name=str(watch.get("theatreName") or ""), showtime=showtime,
                            ))
                            append_log(log_path, "info", f"watch={watch_name} showtime={showtime_id} telegram notification handled seats=" + ",".join(seat["seatLabel"] for seat in new_seats))
                        except Exception as error:  # Do not hide delivery error from the durable log.
                            append_log(log_path, "error", f"watch={watch_name} showtime={showtime_id} telegram delivery failed: {type(error).__name__}")
            except (HTTPError, URLError, ValueError, json.JSONDecodeError) as error:
                record_failure(error)
                if isinstance(error, HTTPError) and error.code == 403:
                    consecutive_403s += 1
                    if consecutive_403s >= CIRCUIT_BREAKER_403_LIMIT and not circuit_open:
                        circuit_open = True
                        append_log(log_path, "error", f"cineplex circuit breaker open after {consecutive_403s} consecutive HTTP 403 failures; skipping remaining showtimes this scan")
                else:
                    consecutive_403s = 0
        for group in failure_groups.values():
            send_summary = (lambda text, showtime=group["showtime"]: notify_watch(current_watch_id, showtime, text)) if notify_watch else notify
            if not send_summary:
                continue
            try:
                send_summary(_failure_summary_html(watch_name, theatre_id, str(watch.get("theatreName") or ""), group["failures"]))
                append_log(log_path, "info", f"watch={watch_name} telegram failure summary handled failures={len(group['failures'])}")
            except Exception as notify_error:
                append_log(log_path, "error", f"watch={watch_name} telegram failure delivery failed: {type(notify_error).__name__}")
        statuses = [item.get("lastCheckStatus") for item in watch_state["showtimes"].values()]
        watch_state["lastCheckedAt"] = datetime.now(timezone.utc).isoformat()
        watch_state["lastCheckStatus"] = "failed" if "failed" in statuses else "success"

    _write_json(config_path, config)
    _write_json(state_path, state)
    _write_json(available_path, available_list)
    append_log(log_path, "info", f"seat watcher scan completed watches={result['watches']} showtimes={result['showtimes']} failures={result['failures']} new_seats={result['newSeats']}")
    return result


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Run configured Cineplex seat watches")
    parser.add_argument("operation", choices=("scan",), nargs="?", default="scan")
    parser.add_argument("--root", type=Path, default=Path(__file__).parent)
    parser.add_argument("--notify", action="store_true", help="send configured Telegram notifications")
    parser.add_argument("--watch-id", help="scan one enabled seat watch")
    args = parser.parse_args()
    notify_watch = None
    if args.notify:
        token = os.getenv("TELEGRAM_BOT_TOKEN")
        recipients = os.getenv("TELEGRAM_RECIPIENTS") or os.getenv("TELEGRAM_CHAT_IDS") or os.getenv("TELEGRAM_CHAT_ID")
        if not token or not recipients:
            raise SystemExit("seat watcher notification requested but Telegram secrets are not configured")
        from watcher import send_telegram
        from notification_preferences import configured_recipients, load_preferences, recipient_key, seat_chat_ids, watches_enabled

        preferences = load_preferences(args.root)
        default, _, configured = configured_recipients()

        def notify_watch(watch_id, showtime, text):
            errors = []
            for chat_id in seat_chat_ids(showtime, default, configured):
                if not watches_enabled(preferences.get(recipient_key(chat_id), {}), f"seat:{watch_id}"):
                    continue
                try:
                    send_telegram(token, chat_id, text, parse_mode="HTML")
                except (OSError, ValueError) as error:
                    errors.append(error)
            if errors:
                raise errors[0]
    try:
        result = scan_all(args.root, notify_watch=notify_watch, watch_id=args.watch_id)
    except (OSError, ValueError, HTTPError, URLError, json.JSONDecodeError) as error:
        print(f"seat watcher failed: {error}", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
