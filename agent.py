"""Run the demo, manage the calendar, or start one integration process."""
import argparse
import csv
import json
import os
import sys
import uuid
from datetime import date
from pathlib import Path
from time import sleep, time

from booking import Calendar
from integrations import Instagram, classify, serve

DEFAULTS = {"business": "Демо-студия", "timezone": "Europe/Moscow",
            "weekdays": [1, 2, 3, 4, 5, 6, 7], "horizon_days": 90}

ONBOARDING = """Здравствуйте! Я автоматический менеджер записи. Для настройки подготовьте:
1. Название бизнеса, часовой пояс, рабочие дни, горизонт записи и список уже занятых дат.
2. Ответственного менеджера, который проверяет входящие и берёт отмены и переносы.
3. Для Direct — профессиональный аккаунт Instagram, приложение Meta с Instagram Login,
   публичный HTTPS-адрес вебхука и токен аккаунта с разрешениями на сообщения.
4. Для распознавания намерений через OpenAI — ключ API, доступную модель и решение
   о том, можно ли передавать текст сообщений провайдеру. Этот шаг необязателен.
Вводите секреты только в окружении сервера. Инструкция по запуску и подключению — в README.md."""


def load_config(path):
    if not path.exists():
        return DEFAULTS.copy()
    config = DEFAULTS | json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(config["business"], str) or not 1 <= len(config["business"].encode()) <= 150
            or not isinstance(config["weekdays"], list) or not config["weekdays"]
            or any(type(day) is not int or day not in range(1, 8) for day in config["weekdays"])
            or type(config["horizon_days"]) is not int or not 1 <= config["horizon_days"] <= 365):
        raise ValueError("Проверьте business, weekdays и horizon_days в config.json.")
    return config


def demo(calendar, name):
    sender = f"demo:{name}"
    print("Локальная переписка. Выйти — Ctrl+D. Пример сообщения — «Завтра свободно?»")
    while True:
        try:
            body = input(f"{name}> ").strip()
        except EOFError:
            print()
            return
        if not body:
            continue
        mid = f"demo:{uuid.uuid4()}"
        calendar.enqueue([(mid, sender, body[:4000], int(time()))])
        with calendar.transaction(write=False) as db:
            seq = db.execute("SELECT seq FROM inbox WHERE mid=?", (mid,)).fetchone()["seq"]
        reply = calendar.process(seq)
        print(reply or "Диалог у менеджера. Возобновить — команда resume.")


def worker(calendar, instagram):
    print("Обработка Direct запущена.", flush=True)
    while True:
        with calendar.transaction(write=False) as db:
            event = db.execute("SELECT * FROM inbox WHERE state='queued' AND sender LIKE 'ig:%' ORDER BY seq LIMIT 1").fetchone()
        if event:
            intent = classify(event["body"]) if time() - event["received"] < 86400 else None
            calendar.process(event["seq"], intent)
        with calendar.transaction() as db:
            outgoing = db.execute("SELECT * FROM inbox WHERE delivery='pending' ORDER BY seq LIMIT 1").fetchone()
            if outgoing:
                stale = time() - outgoing["received"] >= 86400
                paused = db.execute("SELECT paused FROM chats WHERE sender=?",
                                    (outgoing["sender"],)).fetchone()
                suppressed = paused and paused["paused"] and "Передал диалог менеджеру." not in outgoing["reply"]
                status = "expired" if stale else "suppressed" if suppressed else "sending"
                db.execute("UPDATE inbox SET delivery=? WHERE seq=?", (status, outgoing["seq"]))
        if outgoing and status == "sending":
            try:
                instagram.send(outgoing["sender"], outgoing["reply"])
                status = "sent"
            except (OSError, ValueError):
                status = "review"
                print(f"Проверьте доставку сообщения #{outgoing['seq']} в Direct.", file=sys.stderr)
            with calendar.transaction() as db:
                db.execute("UPDATE inbox SET delivery=? WHERE seq=?", (status, outgoing["seq"]))
        if not event and not outgoing:
            sleep(1)


def export(rows, columns, path):
    with open(path, "x", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file)
        writer.writerow(columns)
        for row in rows:
            writer.writerow([row[column] for column in columns])


def main():
    parser = argparse.ArgumentParser(description="Instagram Booking Agent")
    parser.add_argument("--db", help="Путь к SQLite")
    parser.add_argument("--config", type=Path, default=Path("config.json"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("setup")
    commands.add_parser("worker")
    demo_parser = commands.add_parser("demo")
    demo_parser.add_argument("--client", default="alice")
    webhook = commands.add_parser("webhook")
    webhook.add_argument("--port", type=int, default=8787)
    for command in ("block", "unblock"):
        commands.add_parser(command).add_argument("day", type=date.fromisoformat)
    commands.add_parser("cancel").add_argument("id", type=int)
    for command in ("pause", "resume"):
        commands.add_parser(command).add_argument("sender")
    for command in ("calendar", "inbox"):
        subparser = commands.add_parser(command)
        if command == "calendar":
            subparser.add_argument("--csv", type=Path)
        else:
            subparser.add_argument("--limit", default=30, type=int)
            subparser.add_argument("--handoff", action="store_true")
    args = parser.parse_args()
    command = args.command
    if command == "setup":
        print(ONBOARDING)
        if not args.config.exists():
            args.config.write_text(json.dumps(DEFAULTS, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(f"Создан {args.config}.")
        return
    live = os.getenv("INSTAGRAM_ENABLED") == "1"
    if live and command == "demo":
        parser.error("Для деморежима установите INSTAGRAM_ENABLED=0.")
    calendar = Calendar(
        args.db or ("data/live.sqlite" if live else "data/demo.sqlite"), load_config(args.config)
    )
    if command == "webhook":
        return serve(calendar, Instagram(), args.port)
    if command == "worker":
        return worker(calendar, Instagram())
    if command == "demo":
        return demo(calendar, args.client)
    with calendar.transaction() as db:
        if command == "calendar":
            rows = db.execute("SELECT id,day,status FROM calendar ORDER BY day,id").fetchall()
            if args.csv:
                return export(rows, ["id", "day", "status"], args.csv)
        elif command == "inbox":
            rows = db.execute(
                "SELECT i.seq,i.sender,i.state,i.delivery,c.paused,i.body,i.reply "
                "FROM inbox i LEFT JOIN chats c USING(sender) WHERE (?=0 OR c.paused=1) "
                "ORDER BY i.seq DESC LIMIT ?",
                (int(args.handoff), max(1, min(args.limit, 500))),
            ).fetchall()
        elif command in {"pause", "resume"}:
            db.execute(
                "INSERT INTO chats(sender,paused) VALUES(?,?) ON CONFLICT(sender) "
                "DO UPDATE SET paused=excluded.paused,day=NULL,code=NULL,expires=NULL",
                (args.sender, int(command == "pause")),
            )
            if command == "pause":
                db.execute("UPDATE inbox SET delivery='suppressed' WHERE sender=? AND delivery='pending'",
                           (args.sender,))
            else:
                db.execute(
                    "UPDATE inbox SET state='processed' WHERE sender=? AND state='queued'",
                    (args.sender,),
                )
            return print("Диалог обновлён.")
        else:
            if command == "block":
                result = db.execute("INSERT INTO calendar(day,status,created) VALUES(?,'blocked',?) "
                                    "ON CONFLICT DO NOTHING", (args.day.isoformat(), int(time())))
            elif command == "unblock":
                result = db.execute("UPDATE calendar SET status='cancelled' WHERE day=? AND status='blocked'",
                                    (args.day.isoformat(),))
            else:
                result = db.execute("UPDATE calendar SET status='cancelled' WHERE id=? AND status='booked'",
                                    (args.id,))
            return print("Календарь обновлён." if result.rowcount else "Подходящей записи для изменения нет.")
    if not rows:
        print("Записей пока нет.")
    elif command == "calendar":
        print(f"{'№':>6}  {'Дата':10}  Статус")
        for row in rows:
            print(f"{row['id']:>6}  {row['day']}  {row['status']}")
    else:
        for row in rows:
            print(json.dumps(dict(row), ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print()
    except (OSError, ValueError, KeyError) as error:
        sys.exit(f"Ошибка: {error}")
