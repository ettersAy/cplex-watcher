import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from datetime import date, datetime
from showtime_alerts import MONTREAL, check, discover_dates, notify_new_dates


def schedule(day, times, theatre=9406, film=37998, formats=("IMAX", "70mm")):
    return [{"theatreId": theatre, "dates": [{"movies": [{"id": film, "experiences": [{
        "experienceTypes": formats,
        "sessions": [{"vistaSessionId": i + 1, "isShowtimeEnabledOnline": online, "isInThePast": False,
                      "showStartDateTime": f"{day}T{hour}:00"} for i, (hour, online) in enumerate(times)],
    }]}]}]}]


class ShowtimeAlertsTest(unittest.TestCase):
    def test_date_format_venue_and_time_rules(self):
        def fetch(path, params, response_type):
            if path == "dates/bookable":
                return ["2027-01-14", "2027-01-15", "2027-01-16", "2027-02-01"]
            if params["date"] == "1/15/2027":
                return (schedule("2027-01-15", [("17:59", True), ("18:00", True), ("19:59", True),
                                                     ("19:58", False), ("20:00", True)]) +
                        schedule("2027-01-15", [("18:15", True)], theatre=9999) +
                        schedule("2027-01-15", [("18:25", True)], formats=("IMAX",)))
            self.assertEqual(params["date"], "1/16/2027")
            return schedule("2027-01-16", [("09:00", True), ("22:45", True)])

        found = discover_dates(datetime(2026, 12, 13, tzinfo=MONTREAL), fetch=fetch)
        self.assertEqual({d: [x.strftime("%H:%M") for x in times] for d, times in found.items()},
                         {"2027-01-15": ["18:00", "19:59"], "2027-01-16": ["09:00", "22:45"]})

    def test_retry_and_date_dedup_even_if_new_times_appear(self):
        state, messages = {}, []
        found = {"2027-01-15": [datetime(2027, 1, 15, 19, 20, tzinfo=MONTREAL)]}
        def fail(chat, text):
            raise RuntimeError("unavailable")

        notify_new_dates(state, found, {"owner": "owner-chat"}, fail)
        self.assertEqual(state["duneNewDatesNotified"], {})
        notify_new_dates(state, found, {"owner": "owner-chat"}, lambda c, t: messages.append((c, t)))
        found["2027-01-15"].append(datetime(2027, 1, 15, 18, 0, tzinfo=MONTREAL))
        notify_new_dates(state, found, {"owner": "owner-chat"}, lambda c, t: messages.append((c, t)))
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0][0], "owner-chat")
        self.assertIn("7:20 PM", messages[0][1])
        self.assertEqual(state["duneNewDatesNotified"]["owner"], ["2027-01-15"])

    def test_check_is_once_per_slot_and_uses_only_unmuted_owner(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = root / "state.json"
            state_path.write_text('{"lastTicketCheckSlot": 7}')
            now = datetime(2026, 12, 13, tzinfo=MONTREAL)
            candidate = datetime(2027, 1, 15, 19, 20, tzinfo=MONTREAL)
            with (patch("showtime_alerts.load_preferences", return_value={"muted": {"stoppedAll": True}}),
                  patch("showtime_alerts.recipient_key", side_effect=lambda chat: chat),
                  patch("showtime_alerts.discover_dates", return_value={"2027-01-15": [candidate]}) as discover,
                  patch("showtime_alerts.send_telegram") as send):
                check(root, state_path, "token", "owner muted", now, 8)
                check(root, state_path, "token", "owner muted", now, 8)
                discover.assert_called_once()
                send.assert_called_once()
                self.assertEqual(send.call_args.args[1], "owner")
            saved = json.loads(state_path.read_text())
            self.assertEqual(saved["lastTicketCheckSlot"], 7)
            self.assertEqual(saved["lastDuneNewDateCheckSlot"], 8)
