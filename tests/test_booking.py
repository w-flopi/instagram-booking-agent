import os
import re
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from time import time
from itertools import count
from pathlib import Path
from unittest.mock import patch

from agent import DEFAULTS
from booking import Calendar
from integrations import Instagram, classify


class BookingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.calendar = Calendar(Path(folder.name) / "calendar.sqlite", DEFAULTS)
        self.now = 1800000000
        self.ids = count(1)

    def send(self, sender, text, delay=0, mid=None):
        mid = mid or f"test:{next(self.ids)}"
        self.calendar.enqueue([(mid, sender, text, self.now + delay)])
        with self.calendar.transaction(write=False) as db:
            seq = db.execute("SELECT seq FROM inbox WHERE mid=?", (mid,)).fetchone()[0]
        return self.calendar.process(seq, now=self.now + delay)

    def request_code(self, sender):
        return re.search(r"Подтверждаю (\d{6})", self.send(sender, "Завтра свободно?"))[1]

    def test_race_and_duplicate(self):
        senders = ["demo:a", "demo:b"]
        codes = [self.request_code(sender) for sender in senders]

        def confirm(pair):
            sender, code = pair
            return self.send(sender, f"Подтверждаю {code}", mid=sender)

        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(confirm, zip(senders, codes)))
        self.assertEqual(sum("запись на" in reply.lower() for reply in replies), 1)
        self.assertEqual(sum("уже недоступна" in reply for reply in replies), 1)
        self.assertEqual(confirm((senders[0], codes[0])), replies[0])

    def test_expired_code_and_paused_chat(self):
        sender = "demo:alice"
        code = self.request_code(sender)
        self.assertIn("истёк", self.send(sender, f"Подтверждаю {code}", 900))
        self.assertIn("Передал", self.send(sender, "Хочу перенести запись", 901))
        self.assertIsNone(self.send(sender, "Завтра", 902))

    def test_ambiguity_invalid_dates_and_block(self):
        sender = "demo:alice"
        self.assertIn("одну дату", self.send(sender, "Сегодня или завтра?"))
        self.assertIn("Проверьте дату", self.send(sender, "30.02.2027"))
        day = self.calendar.today(self.now)
        with self.calendar.transaction() as db:
            db.execute("INSERT INTO calendar(day,status,created) VALUES(?,'blocked',?)",
                       (day.isoformat(), self.now))
        self.assertIn("занята", self.send(sender, "Сегодня"))

    def test_ai_cannot_confirm_without_code(self):
        sender = "demo:alice"
        self.request_code(sender)
        self.assertIn("шестизначный код", self.send(sender, "да"))
        with self.calendar.transaction(write=False) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM calendar").fetchone()[0], 0)

    def test_model_is_off_by_default(self):
        with patch.dict(os.environ, {"AI_ENABLED": "0"}), patch("integrations.post") as post:
            self.assertIsNone(classify("Свободно?"))
            post.assert_not_called()


class InstagramTests(unittest.TestCase):
    def test_normalization_ignores_echoes_deleted_and_wrong_recipient(self):
        with patch.dict(os.environ, {"INSTAGRAM_ENABLED": "1", "IG_ACCOUNT_ID": "42",
                                    "META_APP_SECRET": "abc", "META_VERIFY_TOKEN": "def",
                                    "IG_ACCESS_TOKEN": "xyz", "META_API_VERSION": "v27.0"}):
            instagram = Instagram()
        event = {"sender": {"id": "43"}, "recipient": {"id": "42"},
                 "timestamp": int(time() * 1000), "message": {"mid": "m", "text": "Завтра?"}}
        payload = {"object": "instagram", "entry": [{"id": "42", "messaging": [
            event,
            event | {"message": {"mid": "echo", "is_echo": True}},
            event | {"message": {"mid": "deleted", "is_deleted": True}},
            event | {"recipient": {"id": "44"}},
        ]}]}
        self.assertEqual(instagram.events(payload), [
            ("ig:m", "ig:43", "Завтра?", event["timestamp"] // 1000)
        ])
