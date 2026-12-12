"""Check seat-scan health from the independently running ticket job."""

import json
import re
from datetime import datetime
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from notification_preferences import telegram_chat_ids
from watcher import send_telegram

MAX_GAP_SECONDS = 15 * 60
HEALTH_KEY = "seatWatcherHealthAlert"
TORONTO = ZoneInfo("America/Toronto")
SCAN_END = re.compile(
    r"^\[([^\]]+)\] \[info\] seat watcher scan completed "
    r"watches=\d+ showtimes=(\d+) failures=(\d+) new_seats=\d+$"
)
RUNS_URL = "https://github.com/ettersAy/cplex-watcher/actions/workflows/check-seat-watches.yml"


def scan_time(value, now):
    local = datetime.strptime(value, "%y-%m-%d %H:%M:%S").replace(tzinfo=TORONTO)
    # Choose the latest possible instant not in the future during the fall clock change.
    times = (local.timestamp(), local.replace(fold=1).timestamp())
    return max((value for value in times if value <= now), default=min(times))


def assess(root, now, recovering=False):
    watches = json.loads((root / "seat-watches.json").read_text())["watches"]
    if not any(watch["enabled"] and any(show.get("enabled") for show in watch["showtimes"].values())
               for watch in watches.values()):
        return "idle", "No enabled showtimes."

    log = root / "seat-watch.log"
    lines = log.read_text().splitlines() if log.exists() else []
    ends = [(i, match) for i, line in enumerate(lines) if (match := SCAN_END.fullmatch(line))]
    if not ends:
        return "stale", "No completed seat scan is recorded."

    end, last = ends[-1]
    completed = scan_time(last[1], now)
    age = int(now - completed)
    if age < 0:
        return "unverified", "The last seat-scan timestamp is in the future."
    if age >= MAX_GAP_SECONDS:
        return "stale", f"No completed seat scan for {age // 60} minutes. Expected every 5 minutes."

    checked, failed = int(last[2]), int(last[3])
    start = ends[-2][0] + 1 if len(ends) >= 2 else 0
    deliveries = sum("[error]" in line and (
        "telegram delivery failed:" in line or "telegram failure delivery failed:" in line
    ) for line in lines[start:end])
    if failed or deliveries:
        return "failed", f"Latest seat scan: {failed} failed showtime checks and {deliveries} Telegram errors."
    if not checked:
        return "unverified", "The latest scan reported zero showtimes, but seat watches are enabled."
    if recovering:
        recent = [scan_time(match[1], now) for _, match in ends[-3:]]
        if (len(recent) < 3 or any(not 0 < second - first <= 7 * 60
                                  for first, second in zip(recent, recent[1:]))
                or any(int(match[2]) == 0 or int(match[3]) for _, match in ends[-3:])):
            return "stale", "A recent seat scan ran, but five-minute scanning has not recovered."
    return "healthy", f"The latest seat scan completed with {checked} showtimes and no errors."


def check(root, state_path, now, token, owners, send=send_telegram):
    state = json.loads(state_path.read_text())
    previous = state.get(HEALTH_KEY)
    try:
        status, detail = assess(root, now, recovering=previous == "stale")
    except (OSError, KeyError, TypeError, ValueError):
        status, detail = "unverified", "The seat scan status could not be read."

    print(f"Seat health: {status}. {detail}")
    if status == previous or (not previous and status in ("healthy", "idle")):
        return
    if status != "idle":
        if not token or not telegram_chat_ids(owners):
            raise ValueError("Seat health alert needs an owner and Telegram bot token")
        heading = "Cineplex seat scans resumed" if status == "healthy" else "Cineplex seat watcher warning"
        send(token, owners, f"{heading}\n\n{detail}\n{RUNS_URL}")
        print(f"Telegram accepted seat health notice: {status}")
    if status in ("healthy", "idle"):
        state.pop(HEALTH_KEY, None)
    else:
        state[HEALTH_KEY] = status
    state_path.write_text(json.dumps(state, indent=2) + "\n")


SEEN_RUN_ALERTS = "seatWatcherRunAlerts"
REPO_URL = "https://github.com/ettersAy/cplex-watcher"
RUN_API = "https://api.github.com/repos/ettersAy/cplex-watcher/actions/workflows/check-seat-watches.yml/runs"
FAILED_RUNS = {"failure", "startup_failure", "timed_out", "action_required", "stale"}


def github_runs():
    # Also list queued runs explicitly: an old orphan can fall off the recent-runs page.
    runs = {}
    for status in ("", "&status=queued"):
        request = Request(f"{RUN_API}?branch=main&per_page=30{status}", headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "CineplexSeatHealth",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        with urlopen(request, timeout=8) as response:
            for run in json.load(response)["workflow_runs"]:
                runs.setdefault(run["id"], run)
    return runs.values()


def run_issue(run, now):
    status = run["status"]
    if status == "completed":
        conclusion = run.get("conclusion")
        if conclusion in FAILED_RUNS:
            updated = datetime.fromisoformat(run["updated_at"]).timestamp()
            if now - 2 * 60 * 60 <= updated <= now:
                return conclusion, f"failed ({conclusion.replace('_', ' ')})"
        return None

    if status not in {"queued", "pending", "waiting", "in_progress"}:
        return None
    timestamp = run["created_at"]
    if status == "in_progress":
        timestamp = run.get("run_started_at") or timestamp
    age = int(now - datetime.fromisoformat(timestamp).timestamp())
    if age < MAX_GAP_SECONDS:
        return None
    if status == "in_progress":
        return "running", f"still running after {age // 60} minutes"
    return "queued", f"stuck in the queue for {age // 60} minutes"


def check_github_runs(state_path, now, token, owners, get_runs=github_runs, send=send_telegram):
    state = json.loads(state_path.read_text())
    seen = state.get(SEEN_RUN_ALERTS, [])
    alerts = {}
    for run in get_runs():
        issue = run_issue(run, now)
        if issue:
            kind, reason = issue
            run_id = int(run["id"])
            key = f"{run_id}:{int(run.get('run_attempt', 1))}:{kind}"
            if key not in seen:
                alerts[key] = f"Run #{int(run['run_number'])}: {reason}\n{REPO_URL}/actions/runs/{run_id}"
    batch = list(alerts)[:10]
    if not batch:
        print("Seat workflow health: no new stuck or failed runs.")
        return
    if not token or not telegram_chat_ids(owners):
        raise ValueError("Seat workflow alert needs an owner and Telegram bot token")
    send(token, owners, "Cineplex seat workflow warning\n\n"
         + "\n\n".join(alerts[key] for key in batch))
    print("Telegram accepted seat workflow alert: " + ", ".join(batch))
    state[SEEN_RUN_ALERTS] = (seen + batch)[-100:]
    state_path.write_text(json.dumps(state, indent=2) + "\n")
