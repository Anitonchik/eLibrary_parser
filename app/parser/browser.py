"""Управление Selenium WebDriver и сессией eLIBRARY.

Selenium импортируется лениво: API и Swagger могут стартовать даже на машине,
где браузер ещё не установлен. Для выполнения операций браузера Selenium обязателен.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
ELIBRARY_URL = "https://www.elibrary.ru"


class BrowserUnavailableError(RuntimeError):
    pass


class BrowserTimeoutError(RuntimeError):
    """Chrome не ответил вовремя (таймаут рендерера).

    Это не ошибка авторизации и не «доступ ограничен»: страница могла
    просто не догрузиться. Такие сбои имеет смысл повторять, а не показывать
    пользователю стектрейс WebDriver.
    """


class Browser:
    def __init__(self, login: str = "", password: str = "", headless: bool = True,
                 timeout: int = 30, chrome_binary: str | None = None,
                 cookies_file: str = "cookies_login.json"):
        self.login_str = login
        self.password = password
        self.headless = headless
        self.timeout = max(5, int(timeout))
        self.chrome_binary = chrome_binary
        self.cookies_file = Path(cookies_file)
        self.driver: Any | None = None
        self.logged_in = False
        self.lock = threading.RLock()
        # Сколько последних таймаутов подряд случилось. Зависший рендерер
        # Chrome не восстанавливается сам, поэтому после серии сбоев сессию
        # нужно пересоздать, иначе поиск авторов ломается до перезапуска API.
        self._timeout_streak = 0
        self.max_timeout_streak = 2
        # Пауза перед повтором после таймаута рендерера, секунды.
        self.retry_delay = 1.5

    def start(self) -> None:
        if self.driver is not None:
            return
        try:
            from selenium import webdriver
            from selenium.webdriver.chrome.options import Options
        except ImportError as exc:
            raise BrowserUnavailableError(
                "Selenium не установлен. Выполните: pip install -r requirements.txt"
            ) from exc

        options = Options()
        if self.chrome_binary:
            options.binary_location = self.chrome_binary
        if self.headless:
            options.add_argument("--headless=new")
        options.add_argument("--window-size=1440,1000")
        options.add_argument("--disable-notifications")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--no-sandbox")
        options.add_argument("--lang=ru-RU")
        options.set_capability("goog:loggingPrefs", {"performance": "ALL"})
        # Не ждём загрузки всех картинок/баннеров eLIBRARY: нам нужен только
        # HTML. Иначе page_load_timeout срабатывает на тяжёлых страницах и
        # поиск авторов падает с «Timed out receiving message from renderer».
        options.page_load_strategy = "eager"
        try:
            # Selenium Manager сам подбирает драйвер для установленного Chrome.
            self.driver = webdriver.Chrome(options=options)
            self.driver.set_page_load_timeout(self.timeout)
            try:
                self.driver.execute_cdp_cmd("Network.enable", {})
            except Exception:
                logger.debug("Chrome DevTools Network.enable недоступен", exc_info=True)
            self.driver.get(ELIBRARY_URL)
            self._load_cookies()
            if self.cookies_file.exists():
                self.driver.refresh()
            self._timeout_streak = 0
            logger.info("Браузер запущен")
        except Exception:
            self.close()
            raise

    # ────────────────────────────────────────────────────────────────
    #  Навигация с обработкой таймаутов рендерера
    # ────────────────────────────────────────────────────────────────

    @staticmethod
    def _is_renderer_timeout(exc: Exception) -> bool:
        """Отличает таймаут браузера от «настоящих» ошибок драйвера."""
        try:
            from selenium.common.exceptions import TimeoutException
            if isinstance(exc, TimeoutException):
                return True
        except ImportError:
            pass
        text = str(exc).lower()
        markers = (
            "timed out receiving message from renderer",
            "timeout: timed out",
            "page load timeout",
            "script timeout",
        )
        return any(marker in text for marker in markers)

    def _stop_loading(self) -> None:
        """Останавливает загрузку страницы, чтобы не усугублять таймаут."""
        if self.driver is None:
            return
        try:
            self.driver.execute_script("window.stop();")
        except Exception:
            logger.debug("window.stop() недоступен", exc_info=True)
        try:
            self.driver.execute_cdp_cmd("Page.stopLoading", {})
        except Exception:
            logger.debug("Page.stopLoading недоступен", exc_info=True)

    def _recover_session(self) -> None:
        """Пересоздаёт сессию Chrome после зависания рендерера.

        Зависший рендерер не оживает сам: последующие вызовы продолжают
        падать с тем же таймаутом. Поэтому перезапускаем драйвер и заново
        применяем cookies, чтобы не требовать повторного входа.
        """
        logger.warning("Пересоздаю сессию Chrome после таймаута рендерера")
        with self.lock:
            if self.driver is not None:
                try:
                    self.driver.quit()
                except Exception:
                    logger.debug("Ошибка закрытия зависшего драйвера", exc_info=True)
                finally:
                    self.driver = None
            self.logged_in = False
            self._timeout_streak = 0
            self.start()

    def get(self, url: str, retries: int = 2) -> str:
        """Открывает страницу и возвращает её HTML.

        В отличие от прямого ``driver.get``, таймаут рендерера здесь не
        выбрасывается наружу как 502: страница останавливается, а при
        необходимости перезагружается в новой сессии.
        """
        if self.driver is None:
            self.start()

        last_error: Exception | None = None
        for attempt in range(max(1, retries + 1)):
            driver = self.driver
            if driver is None:
                self.start()
                driver = self.driver
            try:
                driver.get(url)
                self._timeout_streak = 0
                try:
                    return driver.page_source or ""
                except Exception:
                    # Страница открылась, но DOM ещё не готов — это не таймаут.
                    logger.debug("page_source недоступен сразу после загрузки", exc_info=True)
                    return ""
            except Exception as exc:
                last_error = exc
                if not self._is_renderer_timeout(exc):
                    raise
                self._timeout_streak += 1
                logger.warning(
                    "Таймаут рендерера при открытии %s (попытка %s/%s, серия %s)",
                    url, attempt + 1, retries + 1, self._timeout_streak,
                )
                self._stop_loading()
                # Пробуем забрать то, что успело отрисоваться.
                try:
                    partial = self.driver.page_source if self.driver is not None else ""
                except Exception:
                    partial = ""
                if partial and len(partial) > 500:
                    logger.info("Использую частично загруженную страницу %s", url)
                    return partial

                if self._timeout_streak >= self.max_timeout_streak:
                    self._recover_session()
                    continue
                time.sleep(self.retry_delay * (attempt + 1))

        raise BrowserTimeoutError(
            f"Chrome не ответил при загрузке {url}. "
            "Проверьте стабильность сети/VPN и повторите запрос"
        ) from last_error

    # ────────────────────────────────────────────────────────────────
    #  Делегирование к WebDriver
    #  PublicationParser умеет работать и с сырым драйвером, и с этой
    #  обёрткой. Через обёртку он получает обработку таймаутов.
    # ────────────────────────────────────────────────────────────────

    @property
    def page_source(self) -> str:
        return self.page_html()

    @property
    def title(self) -> str:
        if self.driver is None:
            return ""
        try:
            return self.driver.title or ""
        except Exception as exc:
            if self._is_renderer_timeout(exc):
                raise BrowserTimeoutError(str(exc)) from exc
            return ""

    @property
    def current_url(self) -> str:
        if self.driver is None:
            return ""
        try:
            return self.driver.current_url or ""
        except Exception as exc:
            if self._is_renderer_timeout(exc):
                raise BrowserTimeoutError(str(exc)) from exc
            return ""

    def find_elements(self, by, value):
        if self.driver is None:
            return []
        try:
            return self.driver.find_elements(by, value)
        except Exception as exc:
            if self._is_renderer_timeout(exc):
                raise BrowserTimeoutError(str(exc)) from exc
            raise

    def find_element(self, by, value):
        if self.driver is None:
            raise BrowserUnavailableError("Браузер не запущен")
        return self.driver.find_element(by, value)

    def execute_script(self, script, *args):
        if self.driver is None:
            return None
        try:
            return self.driver.execute_script(script, *args)
        except Exception as exc:
            if self._is_renderer_timeout(exc):
                raise BrowserTimeoutError(str(exc)) from exc
            raise

    def get_log(self, log_type):
        if self.driver is None:
            return []
        return self.driver.get_log(log_type)

    def page_html(self) -> str:
        """Текущий HTML без повторной навигации."""
        if self.driver is None:
            return ""
        try:
            return self.driver.page_source or ""
        except Exception as exc:
            if self._is_renderer_timeout(exc):
                raise BrowserTimeoutError(str(exc)) from exc
            raise

    def _load_cookies(self) -> None:
        if self.driver is None or not self.cookies_file.is_file():
            return
        try:
            cookies = json.loads(self.cookies_file.read_text(encoding="utf-8"))
            if not isinstance(cookies, list):
                raise ValueError("Файл cookies должен содержать JSON-массив")
            for source_cookie in cookies:
                if not isinstance(source_cookie, dict) or not source_cookie.get("name") or "value" not in source_cookie:
                    continue
                cookie = dict(source_cookie)
                if cookie.get("sameSite") not in {"Strict", "Lax", "None"}:
                    cookie.pop("sameSite", None)
                # Selenium не принимает некоторые поля, возвращаемые браузером.
                for key in ("storeId", "hostOnly", "session"):
                    cookie.pop(key, None)
                try:
                    self.driver.add_cookie(cookie)
                except Exception as exc:
                    logger.debug("Cookie %s пропущен: %s", cookie.get("name"), exc)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            logger.warning("Cookies не загружены: %s", exc)

    def save_cookies(self) -> None:
        if self.driver is None:
            return
        try:
            self.cookies_file.parent.mkdir(parents=True, exist_ok=True)
            self.cookies_file.write_text(
                json.dumps(self.driver.get_cookies(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.warning("Не удалось сохранить cookies: %s", exc)

    def close(self) -> None:
        # Не закрываем общий WebDriver посреди фонового Selenium-задания.
        with self.lock:
            if self.driver is not None:
                try:
                    self.driver.quit()
                except Exception:
                    logger.debug("Ошибка закрытия WebDriver", exc_info=True)
                finally:
                    self.driver = None
            self.logged_in = False

    def check_login(self) -> bool:
        if self.driver is None:
            return False
        try:
            source = (self.driver.page_source or "").lower()
            current_url = (getattr(self.driver, "current_url", "") or "").lower()
            login_fields = self.driver.find_elements("id", "login")
            password_fields = self.driver.find_elements("id", "password")
            if login_fields or password_fields:
                return False
            if "незарегистрированный пользователь" in source and "авторизация" in source:
                return False
            # На страницах авторизованного пользователя обычно присутствует ссылка выхода.
            authenticated_markers = (
                "выход", "выйти", "logout", "logoff", "личный кабинет",
                "мой профиль", "персональные настройки", "мои публикации",
            )
            return any(marker in source for marker in authenticated_markers)
        except Exception:
            return False

    def login(self) -> bool:
        with self.lock:
            try:
                if self.driver is None:
                    self.start()
                self.get(f"{ELIBRARY_URL}/defaultx.asp")
                if self.check_login():
                    self.logged_in = True
                    return True
                if not self.login_str or not self.password:
                    self.logged_in = False
                    logger.warning("Учётные данные eLIBRARY не заданы")
                    return False

                login_fields = self.driver.find_elements("id", "login")
                password_fields = self.driver.find_elements("id", "password")
                if not login_fields or not password_fields:
                    self.logged_in = False
                    logger.error("На странице eLIBRARY не найдена форма авторизации")
                    return False
                login_fields[0].clear()
                login_fields[0].send_keys(self.login_str)
                password_fields[0].clear()
                password_fields[0].send_keys(self.password)

                try:
                    checkbox = self.driver.find_element("name", "knowme")
                    if not checkbox.is_selected():
                        checkbox.click()
                except Exception:
                    pass

                buttons = self.driver.find_elements(
                    "xpath", "//div[contains(@class,'butred') and contains(.,'Вход')] | //input[@type='submit'] | //button[@type='submit']"
                )
                if not buttons:
                    self.logged_in = False
                    logger.error("Не найдена кнопка отправки формы eLIBRARY")
                    return False
                buttons[0].click()

                deadline = time.monotonic() + self.timeout
                while time.monotonic() < deadline:
                    time.sleep(0.5)
                    if self.check_login():
                        self.logged_in = True
                        self.save_cookies()
                        logger.info("Авторизация eLIBRARY выполнена")
                        return True
                    source = (self.driver.page_source or "").lower()
                    if any(x in source for x in ("неверный пароль", "неправильный пароль", "ошибка авторизации")):
                        break
                self.logged_in = False
                logger.warning("eLIBRARY не подтвердил успешную авторизацию")
                return False
            except BrowserUnavailableError:
                raise
            except Exception as exc:
                self.logged_in = False
                logger.exception("Ошибка авторизации eLIBRARY: %s", exc)
                return False

    def ensure_auth(self) -> bool:
        with self.lock:
            if self.driver is None:
                return self.login()
            try:
                self.get(f"{ELIBRARY_URL}/defaultx.asp")
                self.logged_in = self.check_login()
            except Exception:
                self.logged_in = False
            return self.logged_in or self.login()
