#!/usr/bin/env python3
"""Repeatable no-network checks for seat_watcher.py."""

import io
import sys
import json
import tempfile
import subprocess
from pathlib import Path
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from seat_watcher import _fetch_with_retry, apply_available_seats, availability_url, grouped_alert_html, layout_url, parse_rule, scan_all, select_seats
from seat_watch_command import command_result_html, register_preview_watch, run, showtime_display_metadata, validate_showtimes, validate_watch


def layout_fixture():
    rows = []
    for row in "EFGHI":
        seats = [{"id": f"1_{row}_{number}", "label": f"{row}{number}", "type": "Standard"} for number in range(1, 31)]
        rows.append({"label": row, "seats": seats})
    rows.append({"label": "D", "seats": [{"id": "1_D_15", "label": "D15", "type": "Standard"}]})
    return {"standardSeats": {"rows": rows}, "dboxSeats": {"rows": []}, "balconySeats": {"rows": []}}


def main():
    rule = parse_rule("E9-E17, F14-F23, G14-G23, H14-H23, I14-I23")
    selected = select_seats(layout_fixture(), rule)
    assert len(selected) == 49, len(selected)
    assert "1_F_20" in selected
    assert "1_H_15" in selected
    assert "1_E_10" in selected
    assert "1_F_24" not in selected
    assert "1_E_18" not in selected
    assert "1_D_15" not in selected

    command_watch = validate_watch({
        "name": "Dune", "theatreId": "9406", "theatreName": "Test", "rule": rule,
        "showtimes": [{"id": "405765"}],
    })
    assert command_watch["showtimes"]["405765"] == {"enabled": True}
    try:
        validate_watch({
            "name": "Dune", "theatreId": "9406", "theatreName": "Test", "rule": {"E": [9, 17]},
            "showtimes": [{"id": "405765"}],
        })
        raise AssertionError("Malformed seat-rule shape was accepted")
    except ValueError as error:
        assert "two positive integers" in str(error)

    metadata = showtime_display_metadata({
        "theatreId": 9406, "movie": "Dune", "movieId": 61104, "theatre": "Test",
        "showDate": "2027-01-14T00:00:00",
        "showtime": {"vistaSessionId": 405853, "showStartDateTime": "2027-01-14T12:15:00"},
    }, "9406", "405853")
    assert metadata == {
        "showDate": "2027-01-14T00:00:00",
        "startsAt": "2027-01-14T12:15:00",
        "displayTime": "Jan 14, 12:15 PM",
    }
    calls = []
    validation_watch = validate_watch({
        "name": "Dune", "theatreId": "9406", "theatreName": "Test", "rule": rule,
        "showtimes": [{"id": "405853"}],
    })
    validate_showtimes(
        validation_watch,
        fetch_detail=lambda theatre_id, showtime_id: calls.append((theatre_id, showtime_id)) or {
            "theatreId": 9406,
            "movie": "Dune", "movieId": 61104, "theatre": "Test",
            "showDate": "2027-01-14T00:00:00",
            "showtime": {"vistaSessionId": 405853, "showStartDateTime": "2027-01-14T12:15:00"},
        },
        fetch_json=lambda url: (
            layout_fixture() if url == layout_url("9406", "405853")
            else {"seatAvailabilities": {seat_id: "Occupied" for seat_id in selected}}
        ),
    )
    assert calls == [("9406", "405853")]
    assert validation_watch["id"] == "61104"
    assert validation_watch["showtimes"]["405853"]["displayTime"] == "Jan 14, 12:15 PM"

    preview_detail = {
        "theatreId": 9406, "theatre": "Scotia Bank", "movie": "Dune: Part 3", "movieId": 61104,
        "showDate": "2027-01-14T00:00:00",
        "showtime": {"vistaSessionId": 405853, "showStartDateTime": "2027-01-14T12:15:00"},
    }
    preview_watches = {}
    preview_watch, preview_operation = register_preview_watch(
        preview_watches, "9406", "405853", fetch_detail=lambda *_: preview_detail,
        fetch_json=lambda url: layout_fixture() if "seat-layout" in url else {"seatAvailabilities": {}},
    )
    assert preview_operation == "create" and preview_watch["name"] == "Dune: Part 3"
    assert preview_watch["id"] == "61104"
    assert preview_watch["showtimes"]["405853"]["displayTime"] == "Jan 14, 12:15 PM"
    preview_detail["showtime"] = {"vistaSessionId": 405854, "showStartDateTime": "2027-01-14T18:00:00"}
    preview_watch, preview_operation = register_preview_watch(
        preview_watches, "9406", "405854", fetch_detail=lambda *_: preview_detail,
        fetch_json=lambda url: layout_fixture() if "seat-layout" in url else {"seatAvailabilities": {}},
    )
    assert preview_operation == "add_showtime" and sorted(preview_watch["showtimes"]) == ["405853", "405854"]

    availability = {seat_id: "Occupied" for seat_id in selected}
    new_seats, available_list = apply_available_seats(
        {}, watch_name="Dune", theatre_id="9406", showtime_id="405743", selected_seats=selected,
        seat_availabilities=availability, checked_at="2026-09-13T18:35:02Z",
    )
    assert not new_seats and not available_list

    availability["1_F_20"] = "Available"
    availability["1_E_10"] = "Available"
    new_seats, available_list = apply_available_seats(
        available_list, watch_name="Dune", theatre_id="9406", showtime_id="405743", selected_seats=selected,
        seat_availabilities=availability, checked_at="2026-09-13T18:40:02Z",
    )
    assert [seat["seatLabel"] for seat in new_seats] == ["E10", "F20"]
    alert = grouped_alert_html("Dune", "9406", "405743", new_seats, theatre_name="Scotia Bank", showtime={"displayTime": "Dec 14, 6:00 PM"})
    assert "🪑 <b>New selected seats — Dune</b>" in alert
    assert "Scotia Bank · #9406" in alert
    assert "<b>Dec 14 · #405743 · 6:00 PM</b>" in alert
    assert "E: 10" in alert and "F: 20" in alert

    duplicate_seats, unchanged_list = apply_available_seats(
        available_list, watch_name="Dune", theatre_id="9406", showtime_id="405743", selected_seats=selected,
        seat_availabilities=availability, checked_at="2026-09-13T18:45:02Z",
    )
    assert not duplicate_seats and unchanged_list == available_list

    availability["1_F_20"] = "Occupied"
    _, removed_list = apply_available_seats(
        available_list, watch_name="Dune", theatre_id="9406", showtime_id="405743", selected_seats=selected,
        seat_availabilities=availability, checked_at="2026-09-13T18:50:02Z",
    )
    availability["1_F_20"] = "Available"
    reappeared_seats, _ = apply_available_seats(
        removed_list, watch_name="Dune", theatre_id="9406", showtime_id="405743", selected_seats=selected,
        seat_availabilities=availability, checked_at="2026-09-13T18:55:02Z",
    )
    assert [seat["seatLabel"] for seat in reappeared_seats] == ["F20"]

    with tempfile.TemporaryDirectory() as temporary_directory:
        root = Path(temporary_directory)
        config = {
            "watches": {
                "dune": {
                    "id": "dune", "name": "Dune", "enabled": True, "theatreId": "9406", "theatreName": "Test",
                    "rule": rule,
                    "showtimes": {"405743": {"enabled": True, "startsAt": "2026-12-14T18:00:00-05:00", "displayTime": "Dec 14, 6:00 PM"}},
                }
            }
        }
        (root / "seat-watches.json").write_text(json.dumps(config))
        responses = {
            layout_url("9406", "405743"): layout_fixture(),
            availability_url("9406", "405743"): {"seatAvailabilities": availability, "isSoldOut": False, "isPostShowtime": False},
        }
        alerts = []
        result = scan_all(root, fetch_json=responses.__getitem__, notify=alerts.append, sleep=lambda _: None)
        assert result["newSeats"] == 2 and len(alerts) == 1
        duplicate_result = scan_all(root, fetch_json=responses.__getitem__, notify=alerts.append, sleep=lambda _: None)
        assert duplicate_result["newSeats"] == 0 and len(alerts) == 1
        failed_responses = dict(responses)
        failed_responses[availability_url("9406", "405743")] = {"bad": "shape"}
        failed_result = scan_all(root, fetch_json=failed_responses.__getitem__, notify=alerts.append, sleep=lambda _: None)
        assert failed_result["failures"] == 1
        assert json.loads((root / "available-seat-list.json").read_text())
        assert "[error]" in (root / "seat-watch.log").read_text()
        contextual_alerts = []
        (root / "available-seat-list.json").write_text("{}")
        notify_watch = lambda watch_id, _showtime, text: contextual_alerts.append((watch_id, text))
        scan_all(root, fetch_json=responses.__getitem__, notify_watch=notify_watch, sleep=lambda _: None)
        scan_all(root, fetch_json=failed_responses.__getitem__, notify_watch=notify_watch, sleep=lambda _: None)
        assert [watch_id for watch_id, _ in contextual_alerts] == ["dune", "dune"]
        assert "New selected seats" in contextual_alerts[0][1]
        assert "Seat scan failed" in contextual_alerts[1][1]

    with tempfile.TemporaryDirectory() as temporary_directory:
        root = Path(temporary_directory)
        watch = {
            "id": "dune", "name": "Dune", "enabled": True, "theatreId": "9406", "theatreName": "Test",
            "rule": rule,
            "showtimes": {"405853": {"enabled": True}, "405854": {"enabled": True}},
        }
        (root / "seat-watches.json").write_text(json.dumps({"watches": {"dune": watch}}))
        (root / "available-seat-list.json").write_text(json.dumps({
            "Dune|9406|405853|one": {"seatId": "one"},
            "Dune|9406|405854|two": {"seatId": "two"},
        }))
        result = run(root, "stop_showtime", json.dumps({"id": "405854"}), "dune")
        saved = json.loads((root / "seat-watches.json").read_text())["watches"]["dune"]
        saved_available = json.loads((root / "available-seat-list.json").read_text())
        assert result["message"] == "Stopped showtime #405854 for Dune."
        assert saved["showtimes"]["405853"]["enabled"] is True
        assert saved["showtimes"]["405854"]["enabled"] is False
        assert sorted(saved_available) == ["Dune|9406|405853|one"]
        assert "<b>Showtime stopped</b>" in command_result_html(result)

    with tempfile.TemporaryDirectory() as temporary_directory:
        root = Path(temporary_directory)
        watch = {
            "id": "dune", "name": "Dune", "enabled": True, "theatreId": "9406", "theatreName": "Test",
            "rule": rule,
            "showtimes": {"405853": {"enabled": True}, "405854": {"enabled": True}},
        }
        (root / "seat-watches.json").write_text(json.dumps({"watches": {"dune": watch}}))
        (root / "available-seat-list.json").write_text(json.dumps({
            "Dune|9406|405853|one": {"seatId": "one"},
            "Dune|9406|405854|two": {"seatId": "two"},
        }))
        result = run(root, "stop", "{}", "dune")
        saved = json.loads((root / "seat-watches.json").read_text())["watches"]["dune"]
        saved_available = json.loads((root / "available-seat-list.json").read_text())
        assert result["message"] == "Stopped seat watch Dune."
        assert saved["enabled"] is False
        assert saved_available == {}

    with tempfile.TemporaryDirectory() as temporary_directory:
        root = Path(temporary_directory)
        watch = {
            "id": "dune", "name": "Dune", "enabled": True, "theatreId": "9406", "theatreName": "Test",
            "rule": rule, "showtimes": {"405853": {"enabled": True}},
        }
        (root / "seat-watches.json").write_text(json.dumps({"watches": {"dune": watch}}))
        result = run(root, "refresh", "{}", "dune")
        assert result["message"] == "Refreshed seat watch Dune."

    with tempfile.TemporaryDirectory() as temporary_directory:
        root = Path(temporary_directory)
        watch = {
            "id": "dune", "name": "Dune", "enabled": True, "theatreId": "9406", "theatreName": "Test",
            "rule": rule, "showtimes": {"405853": {"enabled": True}},
        }
        (root / "seat-watches.json").write_text(json.dumps({"watches": {"dune": watch}}))
        (root / "seat-watch-state.json").write_text(json.dumps({"watches": {"dune": {"showtimes": {}}}}))
        (root / "available-seat-list.json").write_text(json.dumps({"Dune|9406|405853|one": {"seatId": "one"}}))
        result = run(root, "delete", "{}", "dune")
        assert result["message"] == "Deleted seat watch Dune."
        assert result["watch"]["id"] == "dune"
        assert json.loads((root / "seat-watches.json").read_text())["watches"] == {}
        assert json.loads((root / "seat-watch-state.json").read_text())["watches"] == {}
        assert json.loads((root / "available-seat-list.json").read_text()) == {}
        assert "Seat watch deleted" in command_result_html(result)

    with tempfile.TemporaryDirectory() as temporary_directory:
        root = Path(temporary_directory)
        old = {"id": "dune", "name": "Dune", "enabled": True, "theatreId": "9406", "theatreName": "Scotia Bank", "movie": "Dune: Part 3", "movieId": 61104, "rule": rule, "showtimes": {"405740": {"enabled": True}}}
        duplicate = {"id": "dune-part-3", "name": "Dune: Part 3", "enabled": True, "theatreId": "9406", "theatreName": "Scotia Bank", "movie": "Dune: Part 3", "movieId": 61104, "rule": rule, "showtimes": {"405810": {"enabled": True}}}
        (root / "seat-watches.json").write_text(json.dumps({"watches": {"dune": old, "dune-part-3": duplicate}}))
        (root / "seat-watch-state.json").write_text(json.dumps({"watches": {"dune": {"showtimes": {"405740": {"lastCheckStatus": "ok"}}}, "dune-part-3": {"showtimes": {"405810": {"lastCheckStatus": "ok"}}}}}))
        (root / "available-seat-list.json").write_text(json.dumps({"Dune|9406|405740|one": {"seatId": "one"}, "Dune: Part 3|9406|405810|two": {"seatId": "two"}}))
        completed = subprocess.run([sys.executable, str(ROOT / "scripts" / "migrate-seat-watch-ids.py"), "--root", str(root)], check=True, capture_output=True, text=True)
        assert json.loads(completed.stdout) == {"watches": 1, "merged": 1, "ids": ["61104"]}
        migrated = json.loads((root / "seat-watches.json").read_text())["watches"]
        assert sorted(migrated) == ["61104"] and sorted(migrated["61104"]["showtimes"]) == ["405740", "405810"]
        assert sorted(json.loads((root / "seat-watch-state.json").read_text())["watches"]["61104"]["showtimes"]) == ["405740", "405810"]
        assert all(key.startswith("Dune: Part 3|9406|") for key in json.loads((root / "available-seat-list.json").read_text()))
    # HTTP 403 from Cineplex is transient: retried with longer backoff.
    attempts = []
    sleeps = []

    def flaky_403(url):
        attempts.append(url)
        if len(attempts) < 3:
            raise HTTPError(url, 403, "Forbidden", {}, io.BytesIO())
        return {"ok": True}

    assert _fetch_with_retry(flaky_403, "https://example.test", sleep=sleeps.append) == {"ok": True}
    assert len(attempts) == 3 and sleeps == [2, 5], (attempts, sleeps)

    # A scan where Cineplex 403s everything: circuit breaker stops calling
    # after 3 consecutive failed showtimes, and exactly one aggregated
    # failure notification is sent instead of one per showtime.
    with tempfile.TemporaryDirectory() as temporary_directory:
        root = Path(temporary_directory)
        showtime_ids = [str(405800 + index) for index in range(6)]
        config = {"watches": {"dune": {
            "id": "dune", "name": "Dune", "enabled": True, "theatreId": "9406", "theatreName": "Test",
            "rule": rule,
            "showtimes": {showtime_id: {"enabled": True, "displayTime": "Dec 14, 6:00 PM"} for showtime_id in showtime_ids},
        }}}
        (root / "seat-watches.json").write_text(json.dumps(config))
        fetch_calls = []

        def always_403(url):
            fetch_calls.append(url)
            raise HTTPError(url, 403, "Forbidden", {}, io.BytesIO())

        alerts = []
        result = scan_all(root, fetch_json=always_403, notify=alerts.append, sleep=lambda _: None)
        assert result["showtimes"] == 6 and result["failures"] == 6, result
        # 3 showtimes attempted (3 retries each); the rest skipped, no calls.
        assert len(fetch_calls) == 9, fetch_calls
        assert len(alerts) == 1, alerts
        assert "Seat scan failed" in alerts[0] and "6 showtimes" in alerts[0], alerts[0]
        assert "retry automatically in about 5 min" in alerts[0]
        saved_state = json.loads((root / "seat-watch-state.json").read_text())["watches"]["dune"]
        assert saved_state["lastCheckStatus"] == "failed"
        assert all(item["lastCheckStatus"] == "failed" and item["lastError"] for item in saved_state["showtimes"].values())
        assert "circuit breaker" in (root / "seat-watch.log").read_text()

    print("seat watcher core checks passed")


if __name__ == "__main__":
    main()
