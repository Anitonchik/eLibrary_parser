"""Поиск и выбор авторов в eLIBRARY.RU."""
from __future__ import annotations

import logging
import re
import time
from urllib.parse import urlencode
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)
BASE_URL = "https://www.elibrary.ru"


def _is_timeout(exc: Exception) -> bool:
    """Таймаут браузера нужно пробрасывать, а не глотать в цикле ожидания."""
    text = str(exc).lower()
    if any(marker in text for marker in (
        "timed out receiving message from renderer",
        "page load timeout",
        "script timeout",
        "timeout: timed out",
    )):
        return True
    try:
        from selenium.common.exceptions import TimeoutException
        return isinstance(exc, TimeoutException)
    except ImportError:
        return False


class AuthorSearcher:
    def __init__(self, browser):
        self.browser = browser

    @staticmethod
    def _int_value(node) -> int:
        if node is None:
            return 0
        value = re.sub(r"\D", "", node.get_text(" ", strip=True))
        return int(value) if value else 0

    def search(self, query: str, country: str | None = None,
               town: str | None = None, rsci_id: str | None = None,
               search_type: str = "fio") -> list[dict]:
        query = (query or "").strip()
        if search_type == "id":
            if not query.isdigit():
                raise ValueError("ID автора должен содержать только цифры")
            return self.search_by_id(int(query))
        if not query:
            raise ValueError("Введите фамилию или ФИО автора")

        driver = self.browser.driver
        # Идём через browser.get: он переживает таймаут рендерера и при
        # необходимости пересоздаёт сессию, вместо падения с 502.
        self.browser.get(f"{BASE_URL}/authors.asp")
        self._wait_page(driver)
        fields = self._find_form_field(driver, "surname", seconds=10)
        if not fields:
            raise RuntimeError(
                "На eLIBRARY не найдена форма поиска авторов (поле surname). "
                "Страница, вероятно, не догрузилась — повторите запрос"
            )
        name_parts = query.split()
        fields[0].clear()
        fields[0].send_keys(name_parts[0])
        if len(name_parts) > 1:
            self._set_text(driver, "name", name_parts[1])
        if len(name_parts) > 2:
            self._set_text(driver, "patronymic", name_parts[2])
            self._set_text(driver, "middlename", name_parts[2])

        if rsci_id:
            self._set_select(driver, "codetype", "RSCI")
            self._set_text(driver, "codevalue", str(rsci_id))
        if country:
            self._set_select(driver, "countryid", str(country))
        if town:
            self._set_text(driver, "town", town)

        buttons = self._find_buttons(driver)
        if not buttons:
            raise RuntimeError(
                "Не найдена кнопка поиска авторов на eLIBRARY. "
                "Страница, вероятно, не догрузилась — повторите запрос"
            )
        buttons[0].click()
        # Ждём появления строк результата, а не просто фиксированные 4 секунды:
        # на медленном канале таблица приходит позже.
        self._wait_page(driver, seconds=4)
        self._wait_for_results(driver, seconds=8)
        html = self.browser.page_html()
        if self._looks_like_login_page(driver, html):
            raise RuntimeError("Сессия eLIBRARY завершилась. Повторите авторизацию")
        results = self.parse_authors_list(html)
        if not results and self._looks_like_access_error(html):
            raise RuntimeError("eLIBRARY ограничил доступ к поиску авторов")
        return results

    def search_by_id(self, author_id: int) -> list[dict]:
        html = self._open_author_profile(author_id)
        soup = BeautifulSoup(html, "html.parser")
        name = self._extract_profile_name(soup)
        if not name:
            # Профиль может быть недоступен либо ID не существует.
            raise LookupError(f"Профиль автора eLIBRARY ID={author_id} не найден или недоступен")
        organization = self._extract_label_value(soup, ("Организация:", "Место работы:", "Аффилиация:"))
        publications = self._extract_metric(soup, ("Публикаций", "Публикации"))
        citations = self._extract_metric(soup, ("Цитирований", "Цитирования"))
        h_index = self._extract_metric(soup, ("Индекс Хирша", "Индекс Хирша (РИНЦ)", "h-index"))
        return [{"author_id": author_id, "full_name": name, "organization": organization,
                 "publications": publications, "citations": citations, "h_index": h_index}]

    def parse_authors_list(self, html: str) -> list[dict]:
        soup = BeautifulSoup(html or "", "html.parser")
        authors: list[dict] = []
        rows = soup.find_all("tr", id=re.compile(r"^a\d+$", re.I))
        for row in rows:
            row_id = row.get("id", "")
            author_id_match = re.search(r"\d+", row_id)
            if not author_id_match:
                continue
            name_td = row.find("td", class_=re.compile(r"midtext"), align="left") or row.find("td", align="left")
            if name_td is None:
                continue
            name_node = name_td.find(["b", "a"])
            full_name = name_node.get_text(" ", strip=True) if name_node else name_td.get_text(" ", strip=True)
            full_name = re.sub(r"\s+", " ", full_name).strip()
            if not full_name:
                continue
            organization = ""
            br = name_td.find("br")
            if br:
                pieces = []
                for sibling in br.next_siblings:
                    if getattr(sibling, "name", None) == "br":
                        break
                    pieces.append(sibling.get_text(" ", strip=True) if hasattr(sibling, "get_text") else str(sibling).strip())
                organization = re.sub(r"\s+", " ", " ".join(p for p in pieces if p)).strip()
            cells = row.find_all("td", class_=re.compile(r"midtext"))
            # На eLIBRARY первые ячейки могут включать номер/ФИО, далее публикации, цитирования, h-index.
            metric_cells = [cell for cell in cells if cell is not name_td]
            metrics = [self._int_value(cell) for cell in metric_cells]
            authors.append({
                "author_id": int(author_id_match.group()),
                "full_name": full_name,
                "organization": organization,
                "publications": metrics[0] if len(metrics) > 0 else 0,
                "citations": metrics[1] if len(metrics) > 1 else 0,
                "h_index": metrics[2] if len(metrics) > 2 else 0,
            })
        return authors

    def select_author(self, author_id: int) -> str:
        return self._open_author_profile(author_id, items=True)

    def _open_author_profile(self, author_id: int, items: bool = False) -> str:
        if author_id <= 0:
            raise ValueError("Некорректный ID автора")
        path = "author_items.asp" if items else "author_profile.asp"
        url = f"{BASE_URL}/{path}?{urlencode({'authorid': author_id})}"
        # browser.get обрабатывает таймаут рендерера и вовремя останавливает
        # загрузку, поэтому «Timed out receiving message from renderer» больше
        # не превращается в 502 без возможности продолжить работу.
        html = self.browser.get(url)
        self._wait_page(self.browser.driver)
        if self._looks_like_login_page(self.browser.driver, html):
            raise RuntimeError("Сессия eLIBRARY завершилась. Повторите авторизацию")
        if self._looks_like_access_error(html):
            raise RuntimeError("Доступ к профилю автора ограничен eLIBRARY")
        if "Страница не найдена" in html:
            raise LookupError(f"Профиль автора {author_id} не найден")
        return html

    # ────────────────────────────────────────────────────────────────
    #  Ожидание элементов (форма и таблица результатов)
    # ────────────────────────────────────────────────────────────────

    @staticmethod
    def _find_form_field(driver, name: str, seconds: float = 10.0):
        """Ищет поле формы по id или name, дожидаясь его появления."""
        deadline = time.monotonic() + seconds
        while True:
            try:
                fields = driver.find_elements("id", name)
                if not fields:
                    # Вариант формы на альтернативной версии страницы.
                    fields = driver.find_elements("name", name)
                if fields:
                    return fields
            except Exception as exc:
                if _is_timeout(exc):
                    raise
                logger.debug("Ошибка поиска поля %s: %s", name, exc)
            if time.monotonic() >= deadline:
                return []
            time.sleep(0.25)

    @staticmethod
    def _find_buttons(driver):
        """Кнопки поиска авторов."""
        xpath = (
            "//div[contains(@class,'butred') and contains(.,'Поиск')]"
            " | //input[@type='submit']"
            " | //button[@type='submit']"
        )
        deadline = time.monotonic() + 5.0
        while True:
            try:
                buttons = driver.find_elements("xpath", xpath)
                if buttons:
                    return buttons
            except Exception as exc:
                if _is_timeout(exc):
                    raise
            if time.monotonic() >= deadline:
                return []
            time.sleep(0.25)

    @staticmethod
    def _wait_for_results(driver, seconds: float = 8.0) -> None:
        """Ждёт появления строк результата либо явного «не найдено»."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                if driver.find_elements("css selector", "tr[id^='a']"):
                    return
                if driver.find_elements("css selector", "tr[id^='A']"):
                    return
                text = (driver.page_source or "").lower()
                if "не найдено" in text or "ничего не найдено" in text:
                    return
            except Exception as exc:
                if _is_timeout(exc):
                    raise
                return
            time.sleep(0.25)

    @staticmethod
    def _looks_like_login_page(driver, html: str) -> bool:
        url = (getattr(driver, "current_url", "") or "").lower()
        text = (html or "").lower()
        return any(marker in url for marker in ("defaultx.asp", "login.asp", "login.aspx")) or (
            'id="login"' in text and 'id="password"' in text
        )

    @staticmethod
    def _looks_like_access_error(html: str) -> bool:
        text = (html or "").lower()
        return any(marker in text for marker in ("доступ ограничен", "too many requests", "captcha", "проверка безопасности"))

    @staticmethod
    def _wait_page(driver, seconds: float = 2.0) -> None:
        # document.readyState не всегда ждёт AJAX, поэтому оставляем короткую паузу.
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                if driver.execute_script("return document.readyState") in ("interactive", "complete"):
                    break
            except Exception:
                break
            time.sleep(0.1)
        time.sleep(0.25)

    @staticmethod
    def _set_text(driver, element_id: str, value: str) -> None:
        elements = driver.find_elements("id", element_id)
        if elements:
            elements[0].clear()
            elements[0].send_keys(value)

    @staticmethod
    def _set_select(driver, element_id: str, value: str) -> None:
        elements = driver.find_elements("id", element_id)
        if not elements:
            return
        try:
            from selenium.webdriver.support.ui import Select
            Select(elements[0]).select_by_value(value)
        except ImportError as exc:
            raise RuntimeError("Для выбора фильтров поиска требуется Selenium") from exc
        except Exception as exc:
            raise ValueError(f"Недопустимое значение фильтра {element_id}: {value}") from exc

    @staticmethod
    def _extract_profile_name(soup: BeautifulSoup) -> str:
        for selector in (".bigtext", "h1", "h2"):
            node = soup.select_one(selector)
            if node:
                text = re.sub(r"\s+", " ", node.get_text(" ", strip=True))
                if text and "elibrary" not in text.lower():
                    return text
        for node in soup.find_all(["b", "strong"]):
            text = re.sub(r"\s+", " ", node.get_text(" ", strip=True))
            if len(text.split()) >= 2 and len(text) < 150:
                return text
        return ""

    @staticmethod
    def _extract_label_value(soup: BeautifulSoup, labels: tuple[str, ...]) -> str:
        text = soup.get_text(" ", strip=True)
        for label in labels:
            match = re.search(re.escape(label) + r"\s*([^|]{1,250})", text, re.I)
            if match:
                return match.group(1).strip()
        return ""

    @staticmethod
    def _extract_metric(soup: BeautifulSoup, labels: tuple[str, ...]) -> int:
        text = soup.get_text(" ", strip=True)
        for label in labels:
            match = re.search(re.escape(label) + r"\D{0,30}(\d[\d\s]*)", text, re.I)
            if match:
                digits = re.sub(r"\D", "", match.group(1))
                return int(digits) if digits else 0
        return 0
