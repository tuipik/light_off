import asyncio
from math import ceil
from datetime import datetime, timedelta, timezone
from time import monotonic, sleep
from zoneinfo import ZoneInfo

import requests
from redis.exceptions import RedisError

from config import (
    ALERT_TELEGRAM_CHAT_ID, CHECK_INTERVAL_MINUTES, DTEK_BOT_URL, REDIS_HOST,
    REDIS_PORT, SCHEDULE_URL, TELEGRAM_CHAT_ID, TELEGRAM_TOKEN, YOUR_QUEUE,
)
from logger import logger
from senders import generate_schedule_message, send_telegram_message
from storage import ScheduleStorage

KYIV = ZoneInfo("Europe/Kyiv")
HOURS = {str(hour) for hour in range(1, 25)}
OFF_MINUTES = {"no": (0, 30), "first": (0,), "second": (30,), "yes": ()}


def parse_shutdowns(data, queue_name):
    schedule = {}
    for timestamp, groups in data.items():
        day = datetime.fromtimestamp(int(timestamp), KYIV).date().isoformat()
        if queue_name not in groups:
            continue
        hours = groups[queue_name]
        if not isinstance(hours, dict) or hours.keys() != HOURS:
            raise ValueError(f"Неповний графік {queue_name} на {day}")
        slots = []
        for hour in range(24):
            status = hours[str(hour + 1)]
            if status not in OFF_MINUTES:
                raise ValueError(f"Невідомий статус на {day}: {status!r}")
            slots.extend(f"{hour}:{minute:02d}" for minute in OFF_MINUTES[status])
        schedule[day] = slots
    return dict(sorted(schedule.items()))


def read_schedule(snapshot, queue_name, now):
    if snapshot["regionId"] != "kyiv-region":
        raise ValueError("Джерело повернуло інший регіон")
    status = snapshot["lastUpdateStatus"]
    if status["ok"] is not True:
        raise ValueError("Остання перевірка дзеркала неуспішна")
    checked_at = datetime.fromisoformat(status["at"].replace("Z", "+00:00"))
    if not timedelta(0) <= now - checked_at <= timedelta(hours=3):
        raise ValueError("Час перевірки дзеркала поза допустимим діапазоном")

    today = now.astimezone(KYIV).date()
    wanted = {today, today + timedelta(days=1)}
    data = {}
    for timestamp, groups in snapshot["fact"]["data"].items():
        if datetime.fromtimestamp(int(timestamp), KYIV).date() in wanted:
            if queue_name not in groups:
                raise ValueError(f"Відсутня черга {queue_name}")
            data[timestamp] = groups
    schedule = parse_shutdowns(data, queue_name)
    if today.isoformat() not in schedule:
        raise ValueError("Графік на сьогодні відсутній")
    return schedule


def publish_changes(storage, schedule, update, next_check_minutes=None):
    if next_check_minutes is None:
        next_check_minutes = CHECK_INTERVAL_MINUTES
    current = storage.get_current_schedule(YOUR_QUEUE) or {}
    previous = current.get("schedule", {})
    if all(previous.get(day) == slots for day, slots in schedule.items()):
        logger.info("%s · графік без змін · наступна перевірка через %s хв", YOUR_QUEUE, next_check_minutes)
        return

    message = generate_schedule_message(schedule)
    if update:
        message += f"\nОстаннє оновлення: {update}"
    if asyncio.run(send_telegram_message(TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, message)):
        # Keep a previously delivered tomorrow if the mirror temporarily omits it.
        today = min(schedule)
        delivered = {day: slots for day, slots in previous.items() if day >= today}
        delivered.update(schedule)
        storage.record_delivery(YOUR_QUEUE, delivered, schedule)
        logger.info("%s · графік надіслано · наступна перевірка через %s хв", YOUR_QUEUE, next_check_minutes)


def check_reminders(storage, schedule, now):
    """Send a due reminder and return seconds until the next source check."""
    wait = CHECK_INTERVAL_MINUTES * 60
    slots = {
        datetime.strptime(f"{day} {clock}", "%Y-%m-%d %H:%M")
        for day, times in schedule.items() for clock in times
    }
    for start in sorted(slots):
        if start - timedelta(minutes=30) in slots:
            continue
        local_start = start.replace(tzinfo=KYIV)
        remaining = (local_start.astimezone(timezone.utc) - now).total_seconds()
        if remaining <= 0:
            continue
        if remaining > 20 * 60:
            wait = min(wait, remaining - 20 * 60)
            continue

        key = f"reminder:{TELEGRAM_CHAT_ID}:{YOUR_QUEUE}:{start.isoformat()}"
        if storage.redis.exists(key):
            continue
        message = f"⚡ За {ceil(remaining / 60)} хв заплановане вимкнення світла о {local_start:%H:%M}."
        if asyncio.run(send_telegram_message(TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, message)):
            storage.redis.set(key, "sent", ex=2 * 86400)
        else:
            wait = min(wait, 60)
    return wait


def send_source_alert(error, elapsed):
    if not ALERT_TELEGRAM_CHAT_ID.isdecimal() or int(ALERT_TELEGRAM_CHAT_ID) <= 0:
        logger.warning("Для особистих сповіщень задайте числовий ALERT_TELEGRAM_CHAT_ID у .env")
        return False

    message = (
        f"⚠️ Джерело графіка {YOUR_QUEUE} недоступне вже {int(elapsed // 60)} хв.\n"
        f"Остання помилка: {type(error).__name__}: {str(error)[:600]}\n"
        f"Джерело: {SCHEDULE_URL}"
    )
    if isinstance(error, requests.HTTPError) and error.response is not None and error.response.status_code in (404, 410):
        message += (
            "\nФайл за цією адресою не знайдено. Пошукайте актуальний data/kyiv-region.json, "
            "перевірте його та оновіть SCHEDULE_URL у .env. Інструкція є в README."
        )
    message += f"\nПеревірити графік вручну: {DTEK_BOT_URL}"
    return asyncio.run(send_telegram_message(TELEGRAM_TOKEN, ALERT_TELEGRAM_CHAT_ID, message))


def main():
    logger.info("Моніторинг %s запущено · інтервал перевірки %s хв", YOUR_QUEUE, CHECK_INTERVAL_MINUTES)
    storage = ScheduleStorage(f"redis://{REDIS_HOST}:{REDIS_PORT}/0")
    failing_since = None
    alerted = False
    while True:
        next_check = None
        try:
            response = requests.get(SCHEDULE_URL, timeout=15)
            response.raise_for_status()
            snapshot = response.json()
            schedule = read_schedule(snapshot, YOUR_QUEUE, datetime.now(timezone.utc))
        except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError, OverflowError, OSError) as exc:
            logger.warning("Графік тимчасово недоступний: %s", exc)
            if failing_since is None:
                failing_since = monotonic()
            elapsed = monotonic() - failing_since
            if not alerted and elapsed >= timedelta(hours=2).total_seconds():
                alerted = send_source_alert(exc, elapsed)
        else:
            failing_since = None
            alerted = False
            try:
                checked_at = monotonic()
                wait = check_reminders(storage, schedule, datetime.now(timezone.utc))
                next_check = checked_at + wait
                publish_changes(storage, schedule, snapshot["fact"].get("update"), ceil(wait / 60))
            except RedisError as exc:
                logger.error("Помилка Redis: %s", exc)
        sleep(CHECK_INTERVAL_MINUTES * 60 if next_check is None else max(0, next_check - monotonic()))


if __name__ == "__main__":
    main()
