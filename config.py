from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file='.env', env_file_encoding='utf-8', extra='ignore')

    elibrary_username: str = ''
    elibrary_password: str = ''
    database_url: str = 'postgresql+psycopg://postgres:postgres@localhost:5432/elibrary'
    parsing_delay_min: float = 2.5
    parsing_delay_max: float = 4.0
    max_retry_attempts: int = 3
    # Определение eLIBRARY ID авторов по всплывающей подсказке.
    # Отключается (ELIBRARY_RESOLVE_AUTHOR_IDS=false), если сайт изменил
    # разметку плашки: тогда авторы сопоставляются по кириллическому ФИО.
    elibrary_resolve_author_ids: bool = True
    # Сколько секунд ждать появления подсказки после наведения курсора.
    author_hover_wait: float = 2.0
    browser_headless: bool = True
    # Сколько ждать отрисовки страницы. Если Chrome не укладывается —
    # таймаут обрабатывается и сессия пересоздаётся, а не ломает поиск.
    browser_timeout: int = 45
    chrome_binary: str | None = None
    cookies_file: str = 'cookies_login.json'
    app_host: str = '127.0.0.1'
    app_port: int = 8000
    app_debug: bool = False
    cors_origins: str = 'http://localhost:3000,http://localhost:5173'


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
