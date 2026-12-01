"""Transactional calendar and conversation engine."""
import re
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from secrets import randbelow
from time import time
from zoneinfo import ZoneInfo

DATE_PATTERN = re.compile(r"(?<!\d)(\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}(?:\.\d{4})?)(?!\d)")
SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
    sender TEXT PRIMARY KEY, day TEXT, code TEXT, expires INTEGER,
    paused INTEGER NOT NULL DEFAULT 0, latest INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS calendar (
    id INTEGER PRIMARY KEY, day TEXT NOT NULL, sender TEXT,
    status TEXT NOT NULL CHECK(status IN ('booked','blocked','cancelled')),
    created INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_booking_per_day ON calendar(day)
    WHERE status IN ('booked','blocked');
CREATE TABLE IF NOT EXISTS inbox (
    seq INTEGER PRIMARY KEY, mid TEXT NOT NULL UNIQUE, sender TEXT NOT NULL,
    body TEXT NOT NULL, received INTEGER NOT NULL, state TEXT NOT NULL,
    reply TEXT, delivery TEXT
);
"""


class Calendar:
    def __init__(self, path, config):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.config = config
        self.zone = ZoneInfo(config["timezone"])
        with self.transaction(write=False) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def transaction(self, write=True):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    def today(self, now):
        return datetime.fromtimestamp(now, self.zone).date()

    def dates(self, body, today):
        found = set()
        for value in DATE_PATTERN.findall(body):
            if "-" in value:
                found.add(date.fromisoformat(value))
                continue
            parts = [int(part) for part in value.split(".")]
            found.add(date(parts[2] if len(parts) == 3 else today.year, parts[1], parts[0]))
        if re.search(r"\bпослезавтра\b", body):
            found.add(today + timedelta(days=2))
        if re.search(r"\bзавтра\b", body):
            found.add(today + timedelta(days=1))
        if re.search(r"\bсегодня\b", body):
            found.add(today)
        return found

    def available(self, db, day, today):
        return (
            today <= day <= today + timedelta(days=self.config["horizon_days"])
            and day.isoweekday() in self.config["weekdays"]
            and db.execute(
                "SELECT 1 FROM calendar WHERE day=? AND status IN ('booked','blocked')",
                (day.isoformat(),),
            ).fetchone() is None
        )

    def alternatives(self, db, start, today):
        days = []
        end = today + timedelta(days=self.config["horizon_days"])
        cursor = min(max(start, today), end)
        while cursor <= end and len(days) < 3:
            if self.available(db, cursor, today):
                days.append(cursor.strftime("%d.%m.%Y"))
            cursor += timedelta(days=1)
        if days:
            return " Ближайшие свободные даты с этого дня — " + ", ".join(days) + "."
        return " До конца периода записи свободных дат с этого дня нет."

    def enqueue(self, events):
        with self.transaction() as db:
            db.executemany(
                "INSERT INTO inbox(mid,sender,body,received,state) VALUES(?,?,?,?,'queued') "
                "ON CONFLICT(mid) DO NOTHING", events
            )

    def process(self, seq, intent=None, now=None):
        now = int(time()) if now is None else now
        with self.transaction() as db:
            event = db.execute("SELECT * FROM inbox WHERE seq=?", (seq,)).fetchone()
            if event["state"] != "queued":
                return event["reply"]
            reply = None
            if now - event["received"] < 86400:
                first_contact = db.execute("SELECT 1 FROM chats WHERE sender=?", (event["sender"],)).fetchone() is None
                reply = self.respond(db, event, intent, now)
                if first_contact and reply and not reply.startswith("Я автоматический"):
                    reply = "Я автоматический помощник. " + reply
            delivery = "pending" if reply and event["sender"].startswith("ig:") else None
            db.execute("UPDATE inbox SET state='processed',reply=?,delivery=? WHERE seq=?",
                       (reply, delivery, seq))
            return reply

    def respond(self, db, event, intent, now):
        sender = event["sender"]
        body = " ".join(event["body"].casefold().replace("ё", "е").split())
        chat = db.execute("SELECT * FROM chats WHERE sender=?", (sender,)).fetchone()
        if chat and (chat["paused"] or event["received"] < chat["latest"]):
            return None
        db.execute(
            "INSERT INTO chats(sender,latest) VALUES(?,?) ON CONFLICT(sender) "
            "DO UPDATE SET latest=excluded.latest", (sender, event["received"])
        )
        today = self.today(now)
        confirmation = re.fullmatch(r"подтверждаю (\d{6})[.!]?", body)
        if confirmation:
            if not chat or chat["code"] != confirmation[1] or now >= chat["expires"]:
                return "Код не подходит или истёк. Напишите дату, чтобы получить новый код."
            day = date.fromisoformat(chat["day"])
            db.execute("UPDATE chats SET day=NULL,code=NULL,expires=NULL WHERE sender=?", (sender,))
            if not self.available(db, day, today):
                return f"Дата {day:%d.%m.%Y} уже недоступна." + self.alternatives(db, day, today)
            item = db.execute("INSERT INTO calendar(day,sender,status,created) VALUES(?,?,'booked',?)",
                              (day.isoformat(), sender, now))
            return f"Запись на {day:%d.%m.%Y} подтверждена. Номер записи — {item.lastrowid}."
        if re.search(r"\b(менеджер\w*|оператор\w*|человек\w*|отмен\w*|перен[ео]с\w*|перезапис\w*)\b", body) or intent == "human":
            db.execute("UPDATE chats SET paused=1,day=NULL,code=NULL,expires=NULL WHERE sender=?", (sender,))
            return "Передал диалог менеджеру. Записи пока остаются в силе."
        try:
            dates = self.dates(body, today)
        except ValueError:
            db.execute("UPDATE chats SET day=NULL,code=NULL,expires=NULL WHERE sender=?", (sender,))
            return "Проверьте дату и отправьте её в формате ДД.ММ.ГГГГ."
        if len(dates) > 1:
            db.execute("UPDATE chats SET day=NULL,code=NULL,expires=NULL WHERE sender=?", (sender,))
            return "Укажите одну дату, которую хотите проверить."
        if dates:
            day = dates.pop()
            existing = db.execute("SELECT id,sender,status FROM calendar WHERE day=? AND status IN ('booked','blocked')",
                                  (day.isoformat(),)).fetchone()
            db.execute("UPDATE chats SET day=NULL,code=NULL,expires=NULL WHERE sender=?", (sender,))
            if existing and existing["status"] == "booked" and existing["sender"] == sender:
                return f"Вы уже записаны на {day:%d.%m.%Y}. Номер записи — {existing['id']}."
            if not self.available(db, day, today):
                status = "занята" if existing else "недоступна для записи"
                return f"Дата {day:%d.%m.%Y} {status}." + self.alternatives(db, day, today)
            code = str(100000 + randbelow(900000))
            db.execute("UPDATE chats SET day=?,code=?,expires=? WHERE sender=?",
                       (day.isoformat(), code, now + 900, sender))
            return (f"Дата {day:%d.%m.%Y} свободна. Для записи отправьте одним сообщением "
                    f"«Подтверждаю {code}» в течение 15 минут. До подтверждения дата остаётся доступной.")
        if re.search(r"\b(ближайш\w*|когда|дат[ыа])\b", body) or intent == "availability":
            return "Могу проверить конкретную дату." + self.alternatives(db, today, today)
        if not body:
            return "Пришлите дату текстом или напишите «менеджер»."
        if not DATE_PATTERN.search(body) and ("подтверж" in body or body in {"да", "ок"}):
            return "Для записи отправьте «Подтверждаю» и шестизначный код из сообщения о свободной дате."
        return (f"Я автоматический помощник «{self.config['business']}». "
                "Напишите дату в формате ДД.ММ.ГГГГ или «менеджер», чтобы позвать человека.")
