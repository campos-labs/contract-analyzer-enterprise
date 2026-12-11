from datetime import UTC, datetime, timedelta
from pathlib import Path
from sys import float_info
from typing import Annotated, Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MAX_PASSWORD_LENGTH = 256

_PostgresCounter = Annotated[int, Field(gt=0, le=2**31 - 1)]
_Timeout = Annotated[float, Field(gt=0, allow_inf_nan=False)]
_TimerSeconds = Annotated[int, Field(gt=0, le=int(float_info.max))]

# PostgreSQL timestamps are stored in microseconds since 2000-01-01 UTC.
_POSTGRES_EPOCH = datetime(2000, 1, 1, tzinfo=UTC)
_POSTGRES_MIN_TIMESTAMP = -211_813_488_000_000_000
_POSTGRES_END_TIMESTAMP = 9_223_371_331_200_000_000  # Exclusive.
_MICROSECOND = timedelta(microseconds=1)


def _validate_postgres_duration(
    seconds: int, *, subtract: bool = False
) -> int:
    if seconds > (2**63 - 1) // 1_000_000:
        raise ValueError('duração excede a faixa de intervalos do PostgreSQL')
    # Both SQL paths convert seconds through double precision.
    interval = round(seconds * 1_000_000.0)
    now = (datetime.now(UTC) - _POSTGRES_EPOCH) // _MICROSECOND
    result = now - interval if subtract else now + interval
    if not _POSTGRES_MIN_TIMESTAMP <= result < _POSTGRES_END_TIMESTAMP:
        raise ValueError('duração excede a faixa de timestamps do PostgreSQL')
    return seconds


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix='APP_', hide_input_in_errors=True
    )

    log_level: Literal['DEBUG', 'INFO', 'WARNING', 'ERROR'] = 'INFO'
    database_url: str | None = Field(default=None, repr=False)
    storage_root: Path = Path('.cae-data')
    session_cookie_secure: bool = True
    gemini_api_key: SecretStr | None = Field(default=None, repr=False)
    gemini_model: Literal[
        'gemini-4-hydrogen', 'gemini-4-neon', 'gemini-4-carbon'
    ] = 'gemini-4-hydrogen'
    review_input_byte_limit: int = Field(default=18_000, ge=3_000, le=18_000)
    review_max_calls: int = Field(default=18, ge=1, le=18)
    review_publisher_username: str | None = None

    session_duration_seconds: int = Field(default=8 * 3600, gt=0)
    login_rate_limit_window_seconds: int = Field(default=5 * 60, gt=0)
    login_attempts_per_user: _PostgresCounter = 8
    login_attempts_per_address: _PostgresCounter = 25
    password_min_length: int = Field(default=15, ge=15, le=MAX_PASSWORD_LENGTH)
    password_check_concurrency: int = Field(default=2, gt=0)
    upload_concurrency: int = Field(default=2, gt=0)

    db_pool_min_size: int = Field(default=1, gt=0)
    db_pool_max_size: int = Field(default=5, gt=0)
    db_pool_acquire_timeout_seconds: _Timeout = 5.0
    db_pool_startup_timeout_seconds: _Timeout = 30.0
    queue_pool_min_size: int = Field(default=1, gt=0)
    queue_pool_max_size: int = Field(default=4, gt=0)
    queue_pool_acquire_timeout_seconds: _Timeout = 30.0

    worker_concurrency: int = Field(default=1, gt=0)
    worker_fetch_poll_interval_seconds: _Timeout = 1.0
    worker_heartbeat_interval_seconds: _TimerSeconds = 2
    worker_stalled_after_seconds: int = Field(default=15, gt=0)
    worker_reaper_interval_seconds: _TimerSeconds = 3
    inspection_max_attempts: _PostgresCounter = 3
    inspection_retry_delay_seconds: int = Field(default=5, ge=0)

    @field_validator(
        'session_duration_seconds', 'login_rate_limit_window_seconds'
    )
    @classmethod
    def _check_expiration(cls, seconds: int) -> int:
        return _validate_postgres_duration(seconds)

    @field_validator('worker_stalled_after_seconds')
    @classmethod
    def _check_stalled_threshold(cls, seconds: int) -> int:
        return _validate_postgres_duration(seconds, subtract=True)

    @field_validator('inspection_retry_delay_seconds')
    @classmethod
    def _check_retry_date(cls, seconds: int) -> int:
        remaining = datetime.max.replace(tzinfo=UTC) - datetime.now(UTC)
        if seconds > remaining // timedelta(seconds=1):
            raise ValueError('atraso excede a faixa de datas do Python')
        return seconds

    @model_validator(mode='after')
    def _check_related_settings(self) -> Self:
        for prefix in ('db_pool', 'queue_pool'):
            minimum = f'{prefix}_min_size'
            maximum = f'{prefix}_max_size'
            if getattr(self, minimum) > getattr(self, maximum):
                raise ValueError(
                    f'{minimum} deve ser menor ou igual a {maximum}'
                )
        if (
            self.worker_heartbeat_interval_seconds
            >= self.worker_stalled_after_seconds
        ):
            raise ValueError(
                'worker_heartbeat_interval_seconds deve ser menor que '
                'worker_stalled_after_seconds'
            )
        return self
