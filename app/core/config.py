import socket

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Налаштування застосунку. Значення беруться зі змінних оточення або .env."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "Globus"
    # Ідентифікатор вузла для заголовка X-Instance-ID. Якщо не задано, береться hostname контейнера.
    instance_id: str = Field(default_factory=socket.gethostname)
    database_url: str = "postgresql+asyncpg://globus:globus@localhost:5432/globus"
    db_pool_size: int = 10
    db_max_overflow: int = 5

    # ЛР6: Read-Replica. Записи завжди йдуть на Primary (database_url),
    # читання, що допускають Eventual Consistency, на репліку.
    database_replica_url: str | None = None
    read_replica_enabled: bool = True
    # Таймаут встановлення з'єднання з БД: недоступний вузол не повинен «підвішувати» запити.
    db_connect_timeout_s: float = 3.0
    # Після збою з'єднання з реплікою цей екземпляр N секунд читає лише з Primary (circuit breaker).
    replica_retry_after_s: float = 5.0
    # Read-Your-Own-Writes: скільки живе cookie з LSN останнього запису клієнта.
    ryw_cookie_max_age_s: int = 60
    courier_search_radius_m: float = 5000.0

    # ЛР3: штучна затримка відповіді (мс) для симуляції деградованого вузла.
    # Задається лише на одному екземплярі під час експерименту; за замовчуванням 0 (вимкнено).
    artificial_delay_ms: int = 0

    # ЛР4: розподілений кеш (Redis), спільний для всіх екземплярів.
    redis_url: str = "redis://localhost:6379/0"
    cache_enabled: bool = True
    # Таймаут операцій з Redis: кеш має бути швидким, інакше він лише заважає.
    cache_timeout_s: float = 0.3
    # Після помилки Redis цей екземпляр не звертається до кешу N секунд (circuit breaker).
    cache_retry_after_s: float = 5.0


settings = Settings()
