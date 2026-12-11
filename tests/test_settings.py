import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from procrastinate import RetryStrategy
from procrastinate.jobs import Job
from psycopg import OperationalError
from pydantic import ValidationError

from contract_analyzer_enterprise import database, worker
from contract_analyzer_enterprise.app import app
from contract_analyzer_enterprise.jobs import (
    INSPECTION_QUEUE,
    INSPECTION_TASK,
    queue_app,
)
from contract_analyzer_enterprise.settings import Settings


def test_log_level_defaults_to_info(monkeypatch):
    monkeypatch.delenv('APP_LOG_LEVEL', raising=False)

    settings = Settings()

    assert settings.log_level == 'INFO'


def test_log_level_accepts_debug(monkeypatch):
    monkeypatch.setenv('APP_LOG_LEVEL', 'DEBUG')
    monkeypatch.delenv('APP_DATABASE_URL', raising=False)

    with TestClient(app):
        assert app.state.settings.log_level == 'DEBUG'
        logger = logging.getLogger('contract_analyzer_enterprise')
        assert logger.level == logging.DEBUG


def test_invalid_log_level_prevents_startup(monkeypatch):
    monkeypatch.setenv('APP_LOG_LEVEL', 'INVALID')

    with pytest.raises(ValidationError):
        with TestClient(app):
            pass


# Keep this independent of Settings and Compose so default drift is detectable.
@pytest.mark.parametrize(
    ('field', 'default', 'override'),
    [
        ('session_duration_seconds', 28800, 180),
        ('login_rate_limit_window_seconds', 300, 60),
        ('login_attempts_per_user', 8, 42),
        ('login_attempts_per_address', 25, 3),
        ('password_min_length', 15, 23),
        ('password_check_concurrency', 2, 3),
        ('upload_concurrency', 2, 4),
        ('db_pool_min_size', 1, 2),
        ('db_pool_max_size', 5, 6),
        ('db_pool_acquire_timeout_seconds', 5.0, 0.25),
        ('db_pool_startup_timeout_seconds', 30.0, 0.5),
        ('queue_pool_min_size', 1, 2),
        ('queue_pool_max_size', 4, 6),
        ('queue_pool_acquire_timeout_seconds', 30.0, 0.25),
        ('worker_concurrency', 1, 2),
        ('worker_fetch_poll_interval_seconds', 1.0, 0.5),
        ('worker_heartbeat_interval_seconds', 2, 4),
        ('worker_stalled_after_seconds', 15, 7),
        ('worker_reaper_interval_seconds', 3, 10),
        ('inspection_max_attempts', 3, 1),
        ('inspection_retry_delay_seconds', 5, 0),
        ('gemini_model', 'gemini-4-hydrogen', 'gemini-4-neon'),
        ('review_input_byte_limit', 18_000, 6350),
        ('review_max_calls', 18, 3),
    ],
)
def test_operational_settings_read_environment(
    monkeypatch, field, default, override
):
    variable = f'APP_{field.upper()}'
    monkeypatch.delenv(variable, raising=False)
    assert getattr(Settings(), field) == default

    monkeypatch.setenv(variable, str(override))
    assert getattr(Settings(), field) == override


@pytest.mark.parametrize(
    ('field', 'value', 'message'),
    [
        ('session_duration_seconds', '', 'session_duration_seconds'),
        ('session_duration_seconds', '0', 'session_duration_seconds'),
        (
            'session_duration_seconds',
            '10000000000000',
            'intervalos do PostgreSQL',
        ),
        (
            'login_rate_limit_window_seconds',
            'no',
            'login_rate_limit_window_seconds',
        ),
        ('login_attempts_per_user', '2147483648', 'login_attempts_per_user'),
        ('login_attempts_per_address', '0', 'login_attempts_per_address'),
        ('password_min_length', '257', 'password_min_length'),
        ('password_min_length', '14', 'password_min_length'),
        ('password_check_concurrency', '-1', 'password_check_concurrency'),
        ('review_input_byte_limit', '18001', 'review_input_byte_limit'),
        ('review_max_calls', '0', 'review_max_calls'),
        ('db_pool_max_size', '0', 'db_pool_max_size'),
        ('db_pool_min_size', '6', 'db_pool_min_size.*db_pool_max_size'),
        (
            'queue_pool_min_size',
            '5',
            'queue_pool_min_size.*queue_pool_max_size',
        ),
        (
            'db_pool_acquire_timeout_seconds',
            'inf',
            'db_pool_acquire_timeout_seconds',
        ),
        (
            'db_pool_startup_timeout_seconds',
            'nan',
            'db_pool_startup_timeout_seconds',
        ),
        (
            'queue_pool_acquire_timeout_seconds',
            '-1',
            'queue_pool_acquire_timeout_seconds',
        ),
        (
            'worker_reaper_interval_seconds',
            '0',
            'worker_reaper_interval_seconds',
        ),
        (
            'worker_heartbeat_interval_seconds',
            '15',
            'worker_heartbeat_interval_seconds.*worker_stalled_after_seconds',
        ),
        (
            'worker_stalled_after_seconds',
            '1000000000000',
            'timestamps do PostgreSQL',
        ),
        ('inspection_max_attempts', '2147483648', 'inspection_max_attempts'),
        (
            'inspection_retry_delay_seconds',
            '-1',
            'inspection_retry_delay_seconds',
        ),
        (
            'inspection_retry_delay_seconds',
            '1000000000000',
            'faixa de datas do Python',
        ),
    ],
)
def test_invalid_operational_settings(monkeypatch, field, value, message):
    monkeypatch.setenv(f'APP_{field.upper()}', value)
    with pytest.raises(ValidationError, match=message):
        Settings()


@pytest.mark.parametrize('minimum', [15, 256])
def test_password_minimum_accepts_boundaries(monkeypatch, minimum):
    monkeypatch.setenv('APP_PASSWORD_MIN_LENGTH', str(minimum))
    assert Settings().password_min_length == minimum


@pytest.mark.parametrize('pool', ['db_pool', 'queue_pool'])
def test_validation_message_hides_connection_credentials(monkeypatch, pool):
    password = 'synthetic-password-do-not-log'
    dsn = f'postgresql://synthetic:{password}@localhost/test'
    monkeypatch.setenv('APP_DATABASE_URL', dsn)
    monkeypatch.setenv(f'APP_{pool.upper()}_MIN_SIZE', '6')
    monkeypatch.setenv(f'APP_{pool.upper()}_MAX_SIZE', '5')

    with pytest.raises(ValidationError) as error:
        Settings()

    message = str(error.value)
    assert f'{pool}_min_size' in message
    assert f'{pool}_max_size' in message
    assert 'input_value' not in message
    assert dsn not in message
    assert password not in message


def test_invalid_operational_settings_prevent_pool_open(monkeypatch):
    monkeypatch.setenv('APP_DATABASE_URL', 'postgresql://unused')
    monkeypatch.setenv('APP_UPLOAD_CONCURRENCY', '0')

    with pytest.raises(ValidationError, match='upload_concurrency'):
        with TestClient(app):
            pass


def test_api_uses_concurrency_from_environment(monkeypatch):
    monkeypatch.delenv('APP_DATABASE_URL', raising=False)
    monkeypatch.setenv('APP_PASSWORD_CHECK_CONCURRENCY', '1')
    upload_concurrency = 3
    monkeypatch.setenv('APP_UPLOAD_CONCURRENCY', str(upload_concurrency))

    with TestClient(app):
        assert app.state.password_checks._value == 1
        assert app.state.upload_slots._value == upload_concurrency


def test_pool_options_reach_psycopg(monkeypatch):
    monkeypatch.setenv('APP_DB_POOL_MIN_SIZE', '2')
    monkeypatch.setenv('APP_DB_POOL_MAX_SIZE', '7')
    monkeypatch.setenv('APP_DB_POOL_ACQUIRE_TIMEOUT_SECONDS', '0.25')
    monkeypatch.setenv('APP_DB_POOL_STARTUP_TIMEOUT_SECONDS', '1.5')
    monkeypatch.setenv('APP_QUEUE_POOL_MIN_SIZE', '2')
    monkeypatch.setenv('APP_QUEUE_POOL_MAX_SIZE', '6')
    monkeypatch.setenv('APP_QUEUE_POOL_ACQUIRE_TIMEOUT_SECONDS', '0.75')
    settings = Settings(database_url='postgresql://unused')
    business = AsyncMock()
    factory = Mock(return_value=business)
    monkeypatch.setattr(database, 'AsyncConnectionPool', factory)

    async def exercise():
        async with database.open_pool(settings.database_url, settings):
            options = factory.call_args.kwargs
            assert (
                options['min_size'],
                options['max_size'],
                options['timeout'],
            ) == (2, 7, 0.25)
            business.wait.assert_awaited_once_with(timeout=1.5)
        business.close.assert_awaited_once()

        queue = queue_app(settings.database_url, settings)
        pool = await queue.connector._create_pool(queue.connector._pool_args)
        assert (pool.min_size, pool.max_size, pool.timeout) == (2, 6, 0.75)

    asyncio.run(exercise())


def test_worker_uses_timing_and_concurrency_from_environment(monkeypatch):
    monkeypatch.setenv('APP_DATABASE_URL', 'postgresql://unused')
    monkeypatch.setenv('APP_WORKER_CONCURRENCY', '4')
    monkeypatch.setenv('APP_WORKER_FETCH_POLL_INTERVAL_SECONDS', '0.5')
    monkeypatch.setenv('APP_WORKER_HEARTBEAT_INTERVAL_SECONDS', '4')
    monkeypatch.setenv('APP_WORKER_STALLED_AFTER_SECONDS', '13')
    monkeypatch.setenv('APP_WORKER_REAPER_INTERVAL_SECONDS', '9')
    settings = Settings()
    queue = queue_app(settings.database_url, settings)

    @asynccontextmanager
    async def without_connection(*_args):
        yield

    run = AsyncMock()
    recover = AsyncMock()
    monkeypatch.setattr(worker, 'queue_app', Mock(return_value=queue))
    monkeypatch.setattr(worker, 'open_pool', without_connection)
    monkeypatch.setattr(queue, 'open_async', without_connection)
    monkeypatch.setattr(queue, 'run_worker_async', run)
    monkeypatch.setattr(worker, '_recover_forever', recover)

    asyncio.run(worker.run_worker(settings))
    run.assert_awaited_once_with(
        queues=[INSPECTION_QUEUE],
        concurrency=4,
        update_heartbeat_interval=4,
        stalled_worker_timeout=13,
        fetch_job_polling_interval=0.5,
        shutdown_graceful_timeout=25,
    )
    recover.assert_called_once_with(queue.job_manager, 9)


@pytest.mark.parametrize(('budget', 'delay'), [(1, 0), (2, 0), (3, 5)])
def test_regular_retry_uses_configured_budget_and_delay(
    monkeypatch, budget, delay
):
    monkeypatch.setenv('APP_INSPECTION_MAX_ATTEMPTS', str(budget))
    monkeypatch.setenv('APP_INSPECTION_RETRY_DELAY_SECONDS', str(delay))
    retry = worker._inspection_retry(Settings())
    if budget == 1:
        assert retry is False
        return

    assert isinstance(retry, RetryStrategy)
    failure = OperationalError()
    job = Job(
        queue=INSPECTION_QUEUE,
        task_name=INSPECTION_TASK,
        lock=None,
        queueing_lock=None,
    )
    before = datetime.now(UTC)
    decision = retry.get_retry_decision(exception=failure, job=job)
    after = datetime.now(UTC)
    assert decision is not None
    offset = timedelta(seconds=delay)
    assert before + offset <= decision.retry_at <= after + offset
    assert (
        retry.get_retry_decision(
            exception=failure, job=job.evolve(attempts=budget - 1)
        )
        is None
    )


def test_retry_delay_is_bounded_by_resulting_date(monkeypatch):
    class NearDatetimeLimit(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.max.replace(tzinfo=tz) - timedelta(seconds=2)

    monkeypatch.setattr(
        'contract_analyzer_enterprise.settings.datetime', NearDatetimeLimit
    )
    monkeypatch.setenv('APP_INSPECTION_RETRY_DELAY_SECONDS', '2')
    assert (
        Settings().inspection_retry_delay_seconds
        == timedelta(seconds=2).seconds
    )
    monkeypatch.setenv('APP_INSPECTION_RETRY_DELAY_SECONDS', '3')
    with pytest.raises(ValidationError, match='faixa de datas do Python'):
        Settings()


def test_sql_durations_are_not_limited_to_32_bit_counters(monkeypatch):
    seconds = 2**31
    monkeypatch.setenv('APP_SESSION_DURATION_SECONDS', str(seconds))
    monkeypatch.setenv('APP_LOGIN_RATE_LIMIT_WINDOW_SECONDS', str(seconds))
    monkeypatch.setenv('APP_WORKER_STALLED_AFTER_SECONDS', str(seconds))
    settings = Settings()
    assert settings.session_duration_seconds == seconds
    assert settings.login_rate_limit_window_seconds == seconds
    assert settings.worker_stalled_after_seconds == seconds
