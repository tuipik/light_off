"""
Тести для ДТЕК моніторингу
"""
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
import fakeredis

import main as main_module
from config import REDIS_PORT, REDIS_HOST
from main import parse_shutdowns, read_schedule, publish_changes
from senders import generate_schedule_message, calculate_total_outage_hours
from storage import ScheduleStorage


# ============= ФІКСТУРИ =============

@pytest.fixture
def redis_storage():
    """Фікстура для тестового Redis storage"""
    storage = ScheduleStorage(f'redis://{REDIS_HOST}:{REDIS_PORT}/1')  # Використовуємо DB 1 для тестів

    if not storage.ping():
        storage.redis = fakeredis.FakeRedis(decode_responses=True)

    # Очищаємо перед тестом
    storage.clear_schedule('TEST_QUEUE')
    storage.clear_history('TEST_QUEUE')

    yield storage

    # Очищаємо після тесту
    storage.clear_schedule('TEST_QUEUE')
    storage.clear_history('TEST_QUEUE')


@pytest.fixture
def sample_schedule_1():
    """Тестовий графік 1"""
    return {
        '2024-11-23': ['5:00', '5:30', '6:00', '6:30', '7:00'],
        '2024-11-24': ['8:00', '8:30']
    }


@pytest.fixture
def sample_schedule_2():
    """Тестовий графік 2 (з змінами)"""
    return {
        '2024-11-23': ['5:00', '6:00', '7:00'],  # Видалено 5:30, 6:30
        '2024-11-24': ['8:00', '8:30', '9:00'],  # Додано 9:00
        '2024-11-25': ['10:00']  # Нова дата
    }


@pytest.fixture
def sample_raw_data():
    """Тестові сирі дані з сайту ДТЕК"""
    return {
        "1732320000": {  # 2024-11-23 00:00:00 UTC
            "GPV3.2": {
                "1": "yes",
                "2": "yes",
                "3": "yes",
                "4": "yes",
                "5": "no",
                "6": "no",
                "7": "no",
                "8": "first",
                "9": "yes",
                "10": "yes",
                "11": "yes",
                "12": "yes",
                "13": "yes",
                "14": "yes",
                "15": "second",
                "16": "no",
                "17": "no",
                "18": "no",
                "19": "yes",
                "20": "yes",
                "21": "yes",
                "22": "yes",
                "23": "yes",
                "24": "yes"
            }
        }
    }


# ============= ТЕСТИ STORAGE =============

class TestStorage:
    """Тести для ScheduleStorage"""

    def test_redis_connection(self, redis_storage):
        """Тест підключення до Redis"""
        assert redis_storage.ping() == True

    def test_save_and_get_schedule(self, redis_storage, sample_schedule_1):
        """Тест збереження та отримання графіка"""
        redis_storage.save_schedule('TEST_QUEUE', sample_schedule_1)

        saved = redis_storage.get_current_schedule('TEST_QUEUE')
        assert saved is not None
        assert 'schedule' in saved
        assert 'saved_at' in saved
        assert saved['schedule'] == sample_schedule_1

    def test_get_nonexistent_schedule(self, redis_storage):
        """Тест отримання неіснуючого графіка"""
        result = redis_storage.get_current_schedule('NONEXISTENT_QUEUE')
        assert result is None

    def test_has_changes_first_save(self, redis_storage, sample_schedule_1):
        """Тест виявлення змін при першому збереженні"""
        has_changes = redis_storage.has_changes('TEST_QUEUE', sample_schedule_1)
        assert has_changes == True

    def test_has_changes_no_changes(self, redis_storage, sample_schedule_1):
        """Тест виявлення змін коли їх немає"""
        redis_storage.save_schedule('TEST_QUEUE', sample_schedule_1)
        has_changes = redis_storage.has_changes('TEST_QUEUE', sample_schedule_1)
        assert has_changes == False

    def test_has_changes_with_changes(self, redis_storage, sample_schedule_1, sample_schedule_2):
        """Тест виявлення змін коли вони є"""
        redis_storage.save_schedule('TEST_QUEUE', sample_schedule_1)
        has_changes = redis_storage.has_changes('TEST_QUEUE', sample_schedule_2)
        assert has_changes == True

    def test_get_changes_new(self, redis_storage, sample_schedule_1):
        """Тест деталей змін для нового графіка"""
        changes = redis_storage.get_changes('TEST_QUEUE', sample_schedule_1)
        assert changes['type'] == 'new'
        assert 'message' in changes

    def test_get_changes_updated(self, redis_storage, sample_schedule_1, sample_schedule_2):
        """Тест деталей змін для оновленого графіка"""
        redis_storage.save_schedule('TEST_QUEUE', sample_schedule_1)
        changes = redis_storage.get_changes('TEST_QUEUE', sample_schedule_2)

        assert changes['type'] == 'updated'
        assert 'changes' in changes

        # Перевіряємо зміни для 2024-11-23
        assert '2024-11-23' in changes['changes']
        assert '5:30' in changes['changes']['2024-11-23']['removed']
        assert '6:30' in changes['changes']['2024-11-23']['removed']

        # Перевіряємо зміни для 2024-11-24
        assert '2024-11-24' in changes['changes']
        assert '9:00' in changes['changes']['2024-11-24']['added']

        # Перевіряємо нову дату
        assert '2024-11-25' in changes['changes']
        assert '10:00' in changes['changes']['2024-11-25']['added']

    def test_save_history(self, redis_storage, sample_schedule_1, sample_schedule_2):
        """Тест збереження історії"""
        redis_storage.save_history('TEST_QUEUE', sample_schedule_1)
        redis_storage.save_history('TEST_QUEUE', sample_schedule_2)

        history = redis_storage.get_history('TEST_QUEUE', limit=10)

        assert len(history) == 2
        assert history[0]['schedule'] == sample_schedule_2  # Найновіший
        assert history[1]['schedule'] == sample_schedule_1  # Старіший
        assert 'timestamp' in history[0]

    def test_get_history_limit(self, redis_storage, sample_schedule_1):
        """Тест обмеження кількості записів в історії"""
        # Додаємо 5 записів
        for i in range(5):
            modified_schedule = {**sample_schedule_1}
            modified_schedule[f'2024-11-2{i}'] = ['10:00']
            redis_storage.save_history('TEST_QUEUE', modified_schedule)

        # Отримуємо тільки 3
        history = redis_storage.get_history('TEST_QUEUE', limit=3)
        assert len(history) == 3

    def test_clear_schedule(self, redis_storage, sample_schedule_1):
        """Тест видалення графіка"""
        redis_storage.save_schedule('TEST_QUEUE', sample_schedule_1)
        redis_storage.clear_schedule('TEST_QUEUE')

        result = redis_storage.get_current_schedule('TEST_QUEUE')
        assert result is None

    def test_clear_history(self, redis_storage, sample_schedule_1):
        """Тест видалення історії"""
        redis_storage.save_history('TEST_QUEUE', sample_schedule_1)
        redis_storage.clear_history('TEST_QUEUE')

        history = redis_storage.get_history('TEST_QUEUE')
        assert len(history) == 0


# ============= ТЕСТИ ПАРСЕРА =============

class TestParser:
    """Тести для парсингу даних"""

    def test_parse_shutdowns_basic(self, sample_raw_data):
        """Тест базового парсингу графіка"""
        result = parse_shutdowns(sample_raw_data, 'GPV3.2')

        assert isinstance(result, dict)
        assert len(result) > 0

        # Перевіряємо що є дата
        dates = list(result.keys())
        assert len(dates) > 0

        # Перевіряємо що є години
        first_date = dates[0]
        assert isinstance(result[first_date], list)
        assert len(result[first_date]) > 0

    def test_parse_shutdowns_no_status(self, sample_raw_data):
        """Тест парсингу статусу 'no' (повне відключення)"""
        result = parse_shutdowns(sample_raw_data, 'GPV3.2')

        first_date = list(result.keys())[0]
        times = result[first_date]

        assert '4:00' in times
        assert '5:00' in times
        assert '6:00' in times

    def test_parse_shutdowns_first_status(self, sample_raw_data):
        """Тест парсингу статусу 'first' (відключення до :30)"""
        result = parse_shutdowns(sample_raw_data, 'GPV3.2')

        first_date = list(result.keys())[0]
        times = result[first_date]

        assert '7:00' in times

    def test_parse_shutdowns_second_status(self, sample_raw_data):
        """Тест парсингу статусу 'second' (відключення з :30)"""
        result = parse_shutdowns(sample_raw_data, 'GPV3.2')

        first_date = list(result.keys())[0]
        times = result[first_date]
        assert '14:30' in times

    def test_parse_shutdowns_yes_status(self, sample_raw_data):
        """Тест парсингу статусу 'yes' (світло є)"""
        result = parse_shutdowns(sample_raw_data, 'GPV3.2')

        first_date = list(result.keys())[0]
        times = result[first_date]

        # Години 1-4 мають статус "yes" - відключень немає
        # Цих годин не має бути в результаті
        assert '0:00' not in times
        assert '0:30' not in times
        assert '1:00' not in times
        assert '1:30' not in times

    def test_parse_shutdowns_nonexistent_queue(self, sample_raw_data):
        """Тест парсингу неіснуючої черги"""
        result = parse_shutdowns(sample_raw_data, 'NONEXISTENT_QUEUE')
        assert result == {}

    def test_parse_shutdowns_empty_data(self):
        """Тест парсингу порожніх даних"""
        result = parse_shutdowns({}, 'GPV3.2')
        assert result == {}

    def test_parse_shutdowns_sorted_times(self, sample_raw_data):
        """Тест що час відсортовано"""
        result = parse_shutdowns(sample_raw_data, 'GPV3.2')

        first_date = list(result.keys())[0]
        times = result[first_date]

        # Перевіряємо що список відсортовано
        sorted_times = sorted(times, key=lambda t: tuple(map(int, t.split(':'))))
        assert times == sorted_times

    def test_parse_shutdowns_real_case_intervals(self):
        """Тест реального кейсу GPV3.2 з розривами між інтервалами"""
        raw_data = {
            "1772143200": {
                "GPV3.2": {
                    "1": "second", "2": "no", "3": "no", "4": "no",
                    "5": "yes", "6": "yes", "7": "yes", "8": "yes",
                    "9": "yes", "10": "yes", "11": "yes", "12": "no",
                    "13": "no", "14": "no", "15": "first", "16": "yes",
                    "17": "no", "18": "no", "19": "yes", "20": "yes",
                    "21": "yes", "22": "second", "23": "no", "24": "no"
                }
            }
        }

        schedule = parse_shutdowns(raw_data, 'GPV3.2')
        first_date = list(schedule.keys())[0]
        message = generate_schedule_message({first_date: schedule[first_date]})

        assert "з 00:30 по 04:00" in message
        assert "з 11:00 по 14:30" in message
        assert "з 16:00 по 18:00" in message
        assert "з 21:30 по 00:00" in message


# ============= ТЕСТИ ПОВІДОМЛЕНЬ =============

class TestMessages:
    """Тести для формування повідомлень"""

    def test_total_outage_hours_in_message(self):
        """Тест підрахунку загальних годин без світла в повідомленні"""
        schedule = {'2024-11-23': ['0:00', '0:30', '1:00']}  # 3 слоти = 1.5 год
        total_hours = calculate_total_outage_hours(schedule['2024-11-23'])
        assert total_hours == 1.5

        message = generate_schedule_message(schedule)
        assert "Без світла: 1 год 30 хв" in message


NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)


@pytest.fixture
def snapshot(sample_raw_data):
    return {
        "regionId": "kyiv-region",
        "lastUpdateStatus": {"ok": True, "at": NOW.isoformat()},
        "lastUpdated": NOW.isoformat(),
        "fact": {"data": {"1795989600": next(iter(sample_raw_data.values()))}},
    }


@pytest.mark.parametrize("failure", ["region", "failed", "stale", "partial", "unknown", "missing"])
def test_invalid_snapshot(snapshot, failure):
    hours = snapshot["fact"]["data"]["1795989600"]["GPV3.2"]
    if failure == "region":
        snapshot["regionId"] = "kyiv"
    elif failure == "failed":
        snapshot["lastUpdateStatus"]["ok"] = False
    elif failure == "stale":
        snapshot["lastUpdateStatus"]["at"] = (NOW - timedelta(days=1)).isoformat()
    elif failure == "partial":
        del hours["24"]
    elif failure == "unknown":
        hours["8"] = "unknown"
    else:
        snapshot["fact"]["data"].clear()
    with pytest.raises(ValueError):
        read_schedule(snapshot, "GPV3.2", NOW)


def test_restart_delivery(snapshot, monkeypatch, caplog):
    server = fakeredis.FakeServer()

    def connect():
        storage = ScheduleStorage("redis://localhost")
        storage.redis = fakeredis.FakeRedis(server=server, decode_responses=True)
        return storage

    schedule = read_schedule(snapshot, "GPV3.2", NOW)
    assert list(schedule) == ["2026-11-30"]
    send = AsyncMock(side_effect=[False, True, True])
    monkeypatch.setattr(main_module, "send_telegram_message", send)
    publish_changes(connect(), schedule, "09:51")
    publish_changes(connect(), schedule, "09:51")
    publish_changes(connect(), schedule, "10:00")
    assert send.await_count == 2
    publish_changes(connect(), {"2026-11-30": []}, "11:00")
    assert send.await_count == 3
    assert len(connect().get_history(main_module.YOUR_QUEUE)) == 2
    assert sum("графік без змін" in line for line in caplog.messages) == 1
    assert sum("графік надіслано" in line for line in caplog.messages) == 2


def test_restart_with_previous_version_state(redis_storage, monkeypatch):
    redis_storage.save_schedule("TEST_QUEUE", {"2026-11-29": [], "2026-11-30": ["5:00"]})
    monkeypatch.setattr(main_module, "YOUR_QUEUE", "TEST_QUEUE")
    send = AsyncMock()
    monkeypatch.setattr(main_module, "send_telegram_message", send)
    publish_changes(redis_storage, {"2026-11-30": ["5:00"]}, "12:00")
    send.assert_not_awaited()


def test_private_source_alerts(monkeypatch):
    from unittest.mock import Mock

    ok = Mock()
    ok.json.return_value = {"fact": {}}
    missing = Mock(status_code=404)
    missing.raise_for_status.side_effect = main_module.requests.HTTPError("404 Not Found", response=missing)
    timeout = main_module.requests.Timeout("connection timed out")
    polls = [missing, missing, missing, missing, missing, ok, timeout, timeout]
    clock = iter([0, 7199, 7200, 8000, 8050, 8100, 9000, 16200])
    now = [next(clock)]
    send = AsyncMock(side_effect=[False, True, True])
    monkeypatch.setattr(main_module, "monotonic", lambda: now[0])
    monkeypatch.setattr(main_module, "sleep", lambda _: now.__setitem__(0, next(clock)))
    monkeypatch.setattr(main_module.requests, "get", Mock(side_effect=polls))
    monkeypatch.setattr(main_module, "read_schedule", Mock(return_value={}))
    monkeypatch.setattr(main_module, "publish_changes", Mock())
    monkeypatch.setattr(main_module, "send_telegram_message", send)
    monkeypatch.setattr(main_module, "ALERT_TELEGRAM_CHAT_ID", "123")
    monkeypatch.setattr(main_module, "TELEGRAM_CHAT_ID", "-456")
    with pytest.raises(StopIteration):
        main_module.main()
    assert [call.args[1] for call in send.await_args_list] == ["123"] * 3
    first, retry, second = [call.args[2] for call in send.await_args_list]
    assert "404" in first and "SCHEDULE_URL" in retry
    assert main_module.SCHEDULE_URL in first and "120 хв" in first
    assert "connection timed out" in second


@pytest.mark.parametrize("chat_id", ["", "-456", "@channel"])
def test_source_alert_requires_private_recipient(monkeypatch, chat_id):
    monkeypatch.setattr(main_module, "ALERT_TELEGRAM_CHAT_ID", chat_id)
    send = AsyncMock()
    monkeypatch.setattr(main_module, "send_telegram_message", send)
    assert not main_module.send_source_alert(ValueError("bad data"), 7200)
    send.assert_not_awaited()


def test_outage_reminder_across_midnight(monkeypatch):
    redis_storage = ScheduleStorage("redis://localhost")
    redis_storage.redis = fakeredis.FakeRedis()
    monkeypatch.setattr(main_module, "TELEGRAM_CHAT_ID", "test-chat")
    monkeypatch.setattr(main_module, "YOUR_QUEUE", "TEST_QUEUE")
    monkeypatch.setattr(main_module, "CHECK_INTERVAL_MINUTES", 10)
    send = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(main_module, "send_telegram_message", send)
    schedule = {"2026-12-07": ["0:00", "0:30"]}
    start = datetime(2026, 12, 6, 22, tzinfo=timezone.utc)
    due = start - timedelta(minutes=20)
    def check(plan, when):
        return main_module.check_reminders(redis_storage, plan, when)
    assert check(schedule, due - timedelta(seconds=75)) == 75
    check({"2026-12-07": []}, due)  # cancelled before the deadline
    check({**schedule, "2026-12-06": ["23:30"]}, due)  # ongoing from yesterday
    send.assert_not_awaited()
    assert check(schedule, due) == 60  # delivery failure
    check(schedule, due + timedelta(minutes=1))
    assert send.await_args.args[2] == "⚡ За 19 хв заплановане вимкнення світла о 00:00."
    # A fresh storage client sees the delivery receipt after restart.
    restarted = ScheduleStorage("redis://localhost")
    restarted.redis = redis_storage.redis
    main_module.check_reminders(restarted, schedule, due + timedelta(minutes=2))
    check(schedule, start + timedelta(minutes=10))
    assert send.await_count == 2
