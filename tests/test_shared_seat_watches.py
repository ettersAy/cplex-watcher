import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from notification_preferences import configured_recipients, recipient_key, save_preferences, seat_chat_ids
from seat_watch_command import command_result_html, run
from seat_watcher import main


class SharedSeatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = patch.dict(os.environ, {
            "TELEGRAM_BOT_TOKEN": "test-token", "TELEGRAM_RECIPIENTS": "owner",
            "TELEGRAM_GEORGE_MICHAEL_ALERT_CHAT_IDS": "friend,other",
            "TELEGRAM_PREFERENCES_KEY": "test",
        })
        env.start()
        self.addCleanup(env.stop)
        self.owner = recipient_key("owner")
        self.friend = recipient_key("friend")
        self.other = recipient_key("other")
        self.showtime = {"enabled": True, "displayTime": "Dec 14, 6:00 PM", "startsAt": "2099-12-14T18:00:00"}
        self.watch = {"id": "61104", "name": "Dune: Part 3", "enabled": True, "theatreId": "9406",
                      "theatreName": "Banque Scotia", "rule": {"E": [[5, 19]]},
                      "showtimes": {"405740": self.showtime, "405743": {"enabled": True}}}
        save_preferences(self.root, {self.owner: {}, self.friend: {}, self.other: {}})
        self.save_watch()

    def save_watch(self):
        (self.root / "seat-watches.json").write_text(json.dumps({"watches": {"61104": self.watch}}))

    def follow(self, key):
        return run(self.root, "follow_preview", '{"theatreId":"9406","showtimeId":"405740"}', "", key)

    def test_join_same_date_preserves_other_showtimes_and_owner(self):
        first = self.follow(self.friend)
        again = self.follow(self.friend)
        owner = self.follow(self.owner)
        self.assertTrue(first["friendAdded"])
        self.assertNotIn("already", command_result_html(first))
        self.assertIn("Dec 14, 6:00 PM", command_result_html(first))
        self.assertFalse(again["added"])
        self.assertIn("already watching", command_result_html(again))
        self.assertFalse(owner["added"])
        expected = copy.deepcopy(self.watch)
        expected["showtimes"]["405740"]["subscribers"] = [self.friend]
        self.assertEqual(owner["watch"], expected)
        default, _, configured = configured_recipients()
        self.assertEqual(seat_chat_ids(owner["watch"]["showtimes"]["405740"], default, configured), ["owner", "friend"])
        self.assertEqual(seat_chat_ids(owner["watch"]["showtimes"]["405743"], default, configured), ["owner"])

    def test_owner_can_join_friend_only_without_enrolling_other_accounts(self):
        self.showtime.update(notifyDefaults=False, subscribers=[self.friend])
        self.save_watch()
        result = self.follow(self.owner)
        self.assertTrue(result["added"])
        self.assertFalse(result["friendAdded"])
        self.assertFalse(result["watch"]["showtimes"]["405740"]["notifyDefaults"])
        default, _, configured = configured_recipients()
        self.assertEqual(seat_chat_ids(result["watch"]["showtimes"]["405740"], default, configured), ["owner", "friend"])

    def test_mute_and_guest_and_past_rules(self):
        save_preferences(self.root, {self.friend: {"stoppedAll": True}})
        self.assertIn("Your seat alerts are paused", command_result_html(self.follow(self.friend)))
        with self.assertRaisesRegex(ValueError, "not authorized"):
            self.follow(recipient_key("stranger"))
        self.showtime["completed"] = True
        self.save_watch()
        with self.assertRaisesRegex(ValueError, "already passed"):
            self.follow(self.friend)
        self.showtime.pop("completed")
        self.showtime["enabled"] = False
        self.save_watch()
        with self.assertRaisesRegex(ValueError, "disabled by"):
            self.follow(self.friend)

    def test_a_failed_telegram_send_does_not_skip_the_other_subscriber(self):
        showtime = self.follow(self.friend)["watch"]["showtimes"]["405740"]
        def scan(*_, **kwargs):
            with self.assertRaises(OSError):
                kwargs["notify_watch"]("61104", showtime, "Seats are open")
            return {}
        with patch("sys.argv", ["seat_watcher.py", "scan", "--notify", "--root", str(self.root)]), \
             patch("seat_watcher.scan_all", side_effect=scan), \
             patch("watcher.send_telegram", side_effect=[OSError("failed"), None]) as send:
            main()
        self.assertEqual([call.args[1] for call in send.call_args_list], ["owner", "friend"])
