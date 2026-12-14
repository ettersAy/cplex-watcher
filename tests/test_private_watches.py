"""Supplementary checks for the personal picker and legacy shared-seat boundaries."""
import unittest
from unittest.mock import patch
from datetime import date

import private_watches
import seat_watch_command


class PrivateWatchTests(unittest.TestCase):
    def test_shared_show_only_loses_the_requesting_follower(self):
        show = {"enabled": True, "subscribers": ["member", "second"]}
        watch = {"name": "Dune", "theatreId": "101", "enabled": True, "showtimes": {"300": show}}
        payload = {"items": [{"theatreId": "101", "showtimeId": "300"}]}
        with patch("seat_watch_command.configured_recipients", return_value=(
                "first", "", {"owner": "first", "member": "other", "second": "another"})):
            def stop(key):
                return seat_watch_command.unfollow_batch({"w": watch}, payload, key, {})
            self.assertEqual(stop("member")["changed"], 1)
            self.assertEqual(stop("member")["changed"], 0)
            self.assertEqual(show, {"enabled": True, "subscribers": ["second"]})
            self.assertEqual(stop("owner")["changed"], 1)
            self.assertFalse(show["notifyDefaults"])
            self.assertTrue(show["enabled"])
            with self.assertRaises(ValueError):
                stop("unknown")
            self.assertEqual(stop("second")["changed"], 1)
            self.assertFalse(show["enabled"])

    def test_sold_out_reserved_future_show_only(self):
        theatre = {"theatreId": 123, "theatreName": "Forum", "location": {"city": "Montréal"}}
        info = {"favouriteTheatres": [], "nearbyTheatres": [theatre], "otherTheatres": []}
        show = {"showStartDateTime": "2099-01-01T15:00:00", "isInThePast": False, "isReservedSeating": True,
                "vistaSessionId": 111, "isShowtimeEnabledOnline": False, "isSoldOut": True}
        sessions = [show, dict(show, vistaSessionId=222, isReservedSeating=False), dict(show, isInThePast=True)]
        data = [{"theatreId": 123, "dates": [{"movies": [{"id": 1, "experiences": [
            {"experienceTypes": ["IMAX"], "sessions": sessions}]}]}]}]
        with patch("watcher.request_theatrical_json", side_effect=[info, data]):
            choices, failed = private_watches.listings({"filmId": 1}, date(2099, 1, 1))
        self.assertFalse(failed)
        self.assertEqual(list(choices), [("123", "111")])
        self.assertTrue(choices["123", "111"]["sold"])

    def test_scan_only_reports_matching_available_seats(self):
        task = {"theatreId": "101", "showtimeId": "300", "selected": {"id1": {"label": "E10"}}}
        with patch("seat_watcher.request_json", return_value={"seatAvailabilities": {
                "id1": "Available", "id2": "Available"}}):
            self.assertEqual(private_watches.observe(task), {"available": ["E10"]})
