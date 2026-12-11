"""Тесты устойчивости браузера к таймаутам рендерера Chrome.

Реальная ошибка, из-за которой переставал работать поиск авторов:

    Message: timeout: Timed out receiving message from renderer: 30.000

Она возникает, когда Chrome не успевает отрисовать страницу за
``page_load_timeout``. Симптомы, которые здесь закреплены тестами:

* пользователь видел 502 со стектрейсом WebDriver вместо понятного сообщения;
* после таймаута браузер оставался «залипшим»: следующие запросы падали так
  же, и поиск авторов не работал до перезапуска API.
"""
import threading

import pytest

from app.api.search import _clean_error
from app.parser.browser import Browser, BrowserTimeoutError

RENDERER_TIMEOUT = (
    "Message: timeout: Timed out receiving message from renderer: 30.000\n"
    "  (Session info: chrome=159.0.8154.59)\n"
    "Stacktrace:\n"
    "Symbols not available. Dumping unresolved backtrace:\n"
    "\t(No symbol) [0xfff1]\n"
)


class TimeoutDriver:
    """Драйвер, который отдаёт таймаут на первые N вызовов get()."""

    def __init__(self, fail_times: int, html: str = "<html><body>ok</body></html>"):
        self.fail_times = fail_times
        self.html = html
        self.calls = 0
        self.stopped = 0
        self.quit_called = False
        self.current_url = ""
        self.title = "eLIBRARY"
        self.page_source = html

    def get(self, url):
        self.calls += 1
        self.current_url = url
        if self.calls <= self.fail_times:
            raise RuntimeError(RENDERER_TIMEOUT)
        self.page_source = self.html

    def execute_script(self, script, *args):
        if "window.stop" in script:
            self.stopped += 1
        return None

    def execute_cdp_cmd(self, cmd, params):
        if cmd == "Page.stopLoading":
            self.stopped += 1
        return {}

    def quit(self):
        self.quit_called = True

    def get_cookies(self):
        return []

    def find_elements(self, by, value):
        return []

    def get_log(self, log_type):
        return []


class PartialDriver(TimeoutDriver):
    """Таймаут, но часть страницы успела отрисоваться."""

    def __init__(self):
        super().__init__(fail_times=10)
        self.partial = "<html><body>" + ("x" * 800) + "</body></html>"

    def get(self, url):
        self.calls += 1
        self.page_source = self.partial
        raise RuntimeError(RENDERER_TIMEOUT)


def _browser_with(driver) -> Browser:
    browser = Browser()
    browser.driver = driver
    browser.start = lambda: None  # сессию не перезапускаем по-настоящему
    browser.retry_delay = 0  # в тестах не ждём реальные паузы
    return browser


# ═════════════════════════════════════════════════════════════════════
#  Классификация ошибок
# ═════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("message", [
    "Message: timeout: Timed out receiving message from renderer: 30.000",
    "Message: timeout: Timed out receiving message from renderer: 30.000",
    "page load timeout: Timed out",
    "script timeout",
])
def test_renderer_timeout_is_recognized(message):
    assert Browser._is_renderer_timeout(RuntimeError(message))


@pytest.mark.parametrize("message", [
    "no such element: Unable to locate element",
    "invalid session id",
    "element not interactable",
])
def test_ordinary_errors_are_not_treated_as_timeout(message):
    assert not Browser._is_renderer_timeout(RuntimeError(message))


# ═════════════════════════════════════════════════════════════════════
#  Повтор и восстановление сессии
# ═════════════════════════════════════════════════════════════════════

def test_timeout_is_retried_and_page_returned():
    """Разовый таймаут не должен доходить до пользователя."""
    driver = TimeoutDriver(fail_times=1)
    browser = _browser_with(driver)
    html = browser.get("https://www.elibrary.ru/authors.asp")
    assert "ok" in html
    assert driver.calls == 2  # первый вызов упал, второй успешен


def test_load_is_stopped_after_timeout():
    """Зависшую загрузку надо остановить, иначе страница давит на браузер."""
    driver = TimeoutDriver(fail_times=1)
    browser = _browser_with(driver)
    browser.get("https://www.elibrary.ru/authors.asp")
    assert driver.stopped >= 1


def test_hung_renderer_triggers_session_recovery():
    """После серии таймаутов сессия Chrome пересоздаётся.

    Без этого поиск авторов оставался нерабочим до перезапуска API:
    зависший рендерер не восстанавливается сам.
    """
    driver = TimeoutDriver(fail_times=10)
    browser = _browser_with(driver)
    restarted = {"count": 0}

    def fake_start():
        restarted["count"] += 1
        browser.driver = TimeoutDriver(fail_times=0)

    browser.start = fake_start
    html = browser.get("https://www.elibrary.ru/authors.asp")

    assert driver.quit_called, "зависший драйвер должен быть закрыт"
    assert restarted["count"] == 1, "сессия должна быть пересоздана"
    assert "ok" in html


def test_partial_page_is_used_instead_of_failing():
    """Если HTML успел отрисоваться, таймаут не мешает разбору."""
    driver = PartialDriver()
    browser = _browser_with(driver)
    html = browser.get("https://www.elibrary.ru/authors.asp")
    assert len(html) > 500


def test_persistent_timeout_raises_understandable_error():
    """Если браузер так и не ответил — понятная ошибка, а не стектрейс."""
    driver = TimeoutDriver(fail_times=100)
    browser = _browser_with(driver)
    browser.start = lambda: None
    browser.max_timeout_streak = 100  # отключаем перезапуск
    with pytest.raises(BrowserTimeoutError) as info:
        browser.get("https://www.elibrary.ru/authors.asp", retries=1)
    assert "не ответил" in str(info.value)


def test_ordinary_error_is_not_retried():
    """Настоящая ошибка драйвера не должна маскироваться под таймаут."""

    class Broken(TimeoutDriver):
        def get(self, url):
            self.calls += 1
            raise RuntimeError("no such element")

    driver = Broken(fail_times=0)
    browser = _browser_with(driver)
    with pytest.raises(RuntimeError, match="no such element"):
        browser.get("https://www.elibrary.ru/authors.asp")
    assert driver.calls == 1


# ═════════════════════════════════════════════════════════════════════
#  Сообщения для пользователя
# ═════════════════════════════════════════════════════════════════════

def test_stacktrace_is_hidden_from_user():
    """Пользователь не должен получать 60 строк «(No symbol)»."""
    message = _clean_error(RuntimeError(RENDERER_TIMEOUT), "поиска автора")
    assert "(No symbol)" not in message
    assert "Stacktrace" not in message
    assert "поиска автора" in message
    assert "повторите запрос" in message.lower()


def test_short_error_is_passed_through():
    message = _clean_error(RuntimeError("Сессия eLIBRARY завершилась"), "поиска автора")
    assert message == "Ошибка поиска автора на eLIBRARY: Сессия eLIBRARY завершилась"


def test_browser_wrapper_exposes_driver_interface():
    """Обёртка Browser должна вести себя как драйвер для PublicationParser."""
    driver = TimeoutDriver(fail_times=0, html="<html><body>страница</body></html>")
    browser = _browser_with(driver)
    assert "страница" in browser.page_source
    assert browser.title == "eLIBRARY"
    assert browser.find_elements("id", "x") == []
    assert browser.get_log("performance") == []


def test_wrapper_without_driver_is_safe():
    """До запуска браузера обращения к обёртке не должны падать."""
    browser = Browser()
    assert browser.page_source == ""
    assert browser.title == ""
    assert browser.current_url == ""
    assert browser.find_elements("id", "x") == []


def test_lock_is_reentrant_for_nested_use():
    """Вложенный захват блокировки не должен вешать запрос."""
    browser = Browser()
    depth = 0
    with browser.lock:
        with browser.lock:
            depth = 2
    assert depth == 2
    # Блокировка действительно освобождена.
    assert browser.lock.acquire(timeout=0.1)
    browser.lock.release()
