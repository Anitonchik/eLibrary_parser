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
            logger.info("Браузер запущен")
        except Exception:
            self.close()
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
                self.driver.get(f"{ELIBRARY_URL}/defaultx.asp")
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
                self.driver.get(f"{ELIBRARY_URL}/defaultx.asp")
                self.logged_in = self.check_login()
            except Exception:
                self.logged_in = False
            return self.logged_in or self.login()
