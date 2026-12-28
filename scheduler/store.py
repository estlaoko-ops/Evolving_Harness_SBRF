"""SQLite wall-clock schedule. All instants are stored as Unix seconds."""
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo


REPEATS = ("once", "daily", "weekdays", "weekly")


def home():
    path = Path(os.environ["HARNESS_HOME"])
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def local_zone():
    return os.environ.get("HARNESS_TIMEZONE", "Europe/Moscow")


@contextmanager
def database():
    connection = sqlite3.connect(home() / "schedule.sqlite3", timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT, timezone TEXT,
                repeat TEXT, kind TEXT, due INTEGER, wall_time TEXT)""")
            connection.execute("""CREATE TABLE IF NOT EXISTS deliveries (
                job INTEGER, due INTEGER, delivered INTEGER,
                PRIMARY KEY(job, due))""")
            yield connection
    finally:
        connection.close()


def describe(row):
    result = dict(row)
    result.pop("wall_time")
    result["at"] = datetime.fromtimestamp(result.pop("due"), ZoneInfo(row["timezone"])).isoformat()
    return result


def active():
    zone = local_zone()
    with database() as db:
        return {"timezone": zone, "now": datetime.now(ZoneInfo(zone)).isoformat(),
                "morning": os.environ.get("HARNESS_MORNING") or None,
                "jobs": [describe(row) for row in db.execute("SELECT * FROM jobs ORDER BY due")]}


def add(text, at, timezone=None, repeat="once", kind="reminder", id=None):
    if repeat not in REPEATS or kind not in ("brief", "reminder") or not text.strip():
        raise ValueError("Проверьте текст, тип и повтор")
    timezone = timezone or local_zone()
    zone = ZoneInfo(timezone)
    target = datetime.strptime(at, "%Y-%m-%dT%H:%M").replace(tzinfo=zone)
    due = int(target.timestamp())
    if due <= time.time() or datetime.fromtimestamp(due, zone) != target:
        raise ValueError("Укажите существующее время в будущем")
    if target.replace(fold=1).timestamp() != due:
        raise ValueError("Это время неоднозначно при переводе часов. Укажите другое время")
    if repeat == "weekdays" and target.weekday() > 4:
        raise ValueError("Выберите будний день для первого запуска")
    data = (text, timezone, repeat, kind, due, target.strftime("%H:%M"))
    with database() as db:
        if id is None:
            id = db.execute("""INSERT INTO jobs(text,timezone,repeat,kind,due,wall_time)
                               VALUES(?,?,?,?,?,?)""", data).lastrowid
        else:
            updated = db.execute("""UPDATE jobs SET text=?, timezone=?, repeat=?, kind=?,
                                    due=?, wall_time=? WHERE id=?""", (*data, id))
            if not updated.rowcount:
                raise ValueError("Задание не найдено")
        return describe(db.execute("SELECT * FROM jobs WHERE id=?", (id,)).fetchone())


def cancel(id):
    with database() as db:
        return {"cancelled": bool(db.execute("DELETE FROM jobs WHERE id=?", (id,)).rowcount)}


def next_time(row, now):
    zone = ZoneInfo(row["timezone"])
    hour, minute = map(int, row["wall_time"].split(":"))
    target = datetime.fromtimestamp(row["due"], zone).replace(hour=hour, minute=minute)
    while target.timestamp() <= now or (row["repeat"] == "weekdays" and target.weekday() > 4):
        target += timedelta(days=7 if row["repeat"] == "weekly" else 1)
    return int(target.timestamp())


def deliver(row, notify, now):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone()
        if current != row:
            return False
        # A failed notification rolls back both the delivery record and the advance.
        notify()
        db.execute("INSERT INTO deliveries VALUES(?,?,?)", (row["id"], row["due"], now))
        if row["repeat"] == "once":
            db.execute("DELETE FROM jobs WHERE id=?", (row["id"],))
        else:
            db.execute("UPDATE jobs SET due=? WHERE id=?", (next_time(row, now), row["id"]))
        return True
