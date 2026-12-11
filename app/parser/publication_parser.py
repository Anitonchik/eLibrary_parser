# app/parser/publication_parser.py
"""
Парсер карточек публикаций eLibrary.ru.
Selenium — для навигации, авторизации, AJAX-загрузки ссылок.
BeautifulSoup — для извлечения данных из DOM.
"""
import time
import random
import logging
import json
import re
from typing import List, Optional, Dict, Any
from dataclasses import dataclass, field
from bs4 import BeautifulSoup, Tag

# Selenium is deliberately not imported at module load time. The parser can be
# unit-tested against HTML fixtures and the API can start without Chrome.
class By:
    ID = "id"
    XPATH = "xpath"


logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────
#  DTO: сырая публикация до нормализации
# ─────────────────────────────────────────────────────────────────────
@dataclass
class RawPublication:
    elibrary_id: int = 0
    edn: str = ""
    doi: str = ""
    title: str = ""
    pub_type: str = ""            # journal_article | book | patent | thesis
    language: str = ""
    year: int = 0
    annotation_ru: str = ""
    annotation_en: str = ""       # патенты содержат обе
    authors: List[str] = field(default_factory=list)
    affiliations: List[str] = field(default_factory=list)
    # --- журнал ---
    journal_name: str = ""
    volume: str = ""
    issue: str = ""
    pages: str = ""
    # --- книга ---
    isbn: str = ""
    publisher: str = ""
    place: str = ""
    total_pages: str = ""
    series: str = ""
    # --- патент ---
    patent_number: str = ""
    patent_office: str = ""
    application_number: str = ""
    registration_date: str = ""
    publication_date: str = ""
    ipc: str = ""
    # --- общее ---
    udc: str = ""
    keywords: List[str] = field(default_factory=list)
    # специфичное → JSONB
    extra: Dict[str, Any] = field(default_factory=dict)
    # сырые строки библиографического списка → NLP
    raw_references: List[str] = field(default_factory=list)
    citations_rinc: int = 0
    citations_core: int = 0


# ─────────────────────────────────────────────────────────────────────
#  Утилиты нормализации текста
# ─────────────────────────────────────────────────────────────────────
def clean_text(text: str) -> str:
    """Убирает &nbsp; (\xa0), лишние пробелы, переносы строк."""
    if not text:
        return ""
    text = text.replace("\xa0", " ").replace("\u2009", " ")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def extract_year(text: str) -> int:
    m = re.search(r"\b(19|20)\d{2}\b", text)
    return int(m.group(0)) if m else 0


# ─────────────────────────────────────────────────────────────────────
#  Основной класс парсера
# ─────────────────────────────────────────────────────────────────────
class PublicationParser:

    BASE_URL = "https://www.elibrary.ru"
    MIN_DELAY = 2.5
    MAX_DELAY = 4.0
    MAX_RETRIES = 3

    def __init__(self, browser, min_delay: float = 2.5,
                 max_delay: float = 4.0, max_retries: int = 3):
        self.browser = browser
        self.MIN_DELAY = max(0.0, min_delay)
        self.MAX_DELAY = max(self.MIN_DELAY, max_delay)
        self.MAX_RETRIES = max(1, max_retries)
        self.last_failure_reason: str | None = None

    # ═══════════════════════════════════════════════════════════════
    #  ПУБЛИЧНЫЕ МЕТОДЫ
    # ═══════════════════════════════════════════════════════════════

    def get_publication_ids(self, author_id: int) -> List[int]:
        """Собирает ID публикаций со всех страниц списка публикаций автора.

        eLIBRARY использует author_items.asp и параметр pagenum. Номер последней
        страницы определяется по ссылкам пагинации; дополнительно страницы
        обходятся до первого пустого/повторяющегося результата.
        """
        if int(author_id) <= 0:
            raise ValueError("Некорректный ID автора eLIBRARY")
        ids: List[int] = []
        seen: set[int] = set()
        page_numbers = {1}
        page = 1
        while True:
            url = f"{self.BASE_URL}/author_items.asp?authorid={int(author_id)}&pagenum={page}"
            if not self._safe_get(url):
                if page > 1:
                    if self.last_failure_reason == "not_found":
                        break
                    raise RuntimeError(
                        f"Не удалось загрузить страницу {page} списка публикаций автора {author_id}: "
                        f"{self.last_failure_reason or 'неизвестная ошибка'}"
                    )
                if page == 1 and self.last_failure_reason not in {None, "not_found"}:
                    raise RuntimeError(
                        f"Не удалось загрузить список публикаций автора {author_id}: {self.last_failure_reason}"
                    )
                if page == 1:
                    # Резервный вариант: сначала открыть профиль, где есть ссылка на список.
                    profile_url = f"{self.BASE_URL}/author_profile.asp?authorid={int(author_id)}"
                    if not self._safe_get(profile_url):
                        raise RuntimeError(f"Не удалось загрузить профиль автора {author_id}")
                    profile_soup = BeautifulSoup(self.browser.page_source or "", "html.parser")
                    listing = profile_soup.find("a", href=re.compile(r"author_items\.asp"))
                    if listing and listing.get("href"):
                        href = listing.get("href")
                        target = href if href.startswith("http") else self.BASE_URL + "/" + href.lstrip("/")
                        if not self._safe_get(target):
                            raise RuntimeError(f"Не удалось загрузить список публикаций автора {author_id}")
                    else:
                        raise RuntimeError(f"Не удалось открыть список публикаций автора {author_id}")
                else:
                    break
            self._delay()
            html = self.browser.page_source or ""
            soup = BeautifulSoup(html, "html.parser")
            page_ids: list[int] = []
            if page == 1 and not soup.find("a", href=re.compile(r"item\.asp\?[^\"]*id=\d+", re.I)):
                listing = soup.find("a", href=re.compile(r"author_items\.asp", re.I))
                if listing and listing.get("href"):
                    href = listing.get("href")
                    target = href if href.startswith("http") else self.BASE_URL + "/" + href.lstrip("/")
                    self.browser.get(target)
                    time.sleep(1)
                    soup = BeautifulSoup(self.browser.page_source or "", "html.parser")
            for anchor in soup.find_all("a", href=re.compile(r"item\.asp\?[^\"]*id=\d+", re.I)):
                match = re.search(r"[?&]id=(\d+)", anchor.get("href", ""), re.I)
                if match:
                    pid = int(match.group(1))
                    if pid not in seen:
                        seen.add(pid)
                        ids.append(pid)
                        page_ids.append(pid)
            for anchor in soup.find_all("a", href=True):
                match = re.search(r"[?&](?:pagenum|page)=(\d+)", anchor["href"], re.I)
                if match:
                    page_numbers.add(int(match.group(1)))
            # Если сайт не показывает ссылку на следующую страницу, пробуем
            # следующую до двух последовательных пустых страниц.
            if page >= max(page_numbers) and not page_ids:
                break
            if page >= max(page_numbers) and page_ids:
                page_numbers.add(page + 1)
            page += 1
        logger.info("Author %s: found %s publication IDs across pages", author_id, len(ids))
        return ids

    def parse_publication(self, pub_id: int) -> Optional[RawPublication]:
        """
        Открывает /item.asp?id=pub_id и извлекает:
          ВСЁ до аннотации включительно + сырой библиографический список.
        """
        url = f"{self.BASE_URL}/item.asp?id={pub_id}"
        if not self._safe_get(url):
            return None
        self._delay()

        soup = BeautifulSoup(self.browser.page_source, "html.parser")
        raw = RawPublication(elibrary_id=pub_id)

        # 1. eLIBRARY ID + EDN
        self._parse_id_edn(soup, raw)

        # 2. Название
        raw.title = self._parse_title(soup)

        # 3. Тип публикации
        raw.pub_type = self._detect_type(soup)

        # 4. Авторы + аффилиации
        raw.authors, raw.affiliations = self._parse_authors(soup)

        # 5. Специфичные поля по типу
        self._parse_type_specific(soup, raw)

        # 6. Язык, УДК
        raw.language = self._find_font_after_label(soup, "Язык:")
        raw.udc = self._find_font_after_label(soup, "УДК:")

        # 7. Ключевые слова
        raw.keywords = self._parse_keywords(soup)

        # 8. АННОТАЦИЯ ← последнее, что берём из основной части
        raw.annotation_ru, raw.annotation_en = self._parse_annotation(soup)
        raw.citations_rinc, raw.citations_core = self._parse_citations(soup)

        # 9. Библиографический список (AJAX) ← для NLP-модуля
        raw.raw_references = self._load_and_parse_references(pub_id)

        # 10. Собираем extra → JSONB
        raw.extra = self._build_extra(raw)

        logger.debug(
            f"Pub {pub_id}: '{raw.title[:50]}' | type={raw.pub_type} | "
            f"authors={len(raw.authors)} | refs={len(raw.raw_references)}"
        )
        return raw

    # ═══════════════════════════════════════════════════════════════
    #  НАВИГАЦИЯ
    # ═══════════════════════════════════════════════════════════════

    def _document_status(self) -> Optional[int]:
        """Получает HTTP-статус главного документа из Chrome performance log."""
        try:
            entries = self.browser.get_log('performance')
            current_url = self.browser.current_url
            for entry in reversed(entries):
                payload = json.loads(entry.get('message', '{}')).get('message', {})
                if payload.get('method') != 'Network.responseReceived':
                    continue
                params = payload.get('params', {})
                response = params.get('response', {})
                if params.get('type') == 'Document' and response.get('url') == current_url:
                    return int(response.get('status', 0)) or None
        except Exception:
            logger.debug('Не удалось получить HTTP-статус документа', exc_info=True)
        return None

    def _safe_get(self, url: str) -> bool:
        self.last_failure_reason = None
        last_error = None
        for attempt in range(self.MAX_RETRIES):
            try:
                self.browser.get(url)
                status = self._document_status()
                title = (self.browser.title or "").lower()
                source = self.browser.page_source or ""
                lower = source.lower()
                current_url = (getattr(self.browser, "current_url", "") or "").lower()
                if status == 404 or "страница не найдена" in title or "страница не найдена" in lower:
                    self.last_failure_reason = "not_found"
                    logger.warning("Страница не найдена: %s", url)
                    return False
                if any(marker in current_url for marker in ("defaultx.asp", "login.asp", "login.aspx")):
                    self.last_failure_reason = "login_required"
                    logger.warning("eLIBRARY перенаправил на страницу входа: %s", url)
                    return False
                if status in (401, 403, 429) or any(x in lower for x in ("доступ ограничен", "too many requests", "captcha", "проверка безопасности")):
                    self.last_failure_reason = "access_denied"
                    delay = min(60, 10 * (attempt + 1))
                    logger.warning("Доступ ограничен (HTTP %s); пауза %s секунд", status, delay)
                    time.sleep(delay)
                    continue
                if status is not None and status >= 500:
                    self.last_failure_reason = "server_error"
                    delay = min(30, 5 * (attempt + 1))
                    logger.warning("Ошибка сервера HTTP %s; повтор через %s секунд", status, delay)
                    time.sleep(delay)
                    continue
                if not source.strip():
                    self.last_failure_reason = "empty_response"
                    raise RuntimeError("eLIBRARY вернул пустую HTML-страницу")
                return True
            except Exception as exc:
                last_error = exc
                self.last_failure_reason = "webdriver_error"
                logger.warning("Ошибка загрузки %s (попытка %s/%s): %s", url, attempt + 1, self.MAX_RETRIES, exc)
                if attempt + 1 < self.MAX_RETRIES:
                    time.sleep(3 * (attempt + 1))
        if last_error:
            logger.error("Не удалось загрузить %s: %s", url, last_error)
        return False

    def _delay(self):
        time.sleep(random.uniform(self.MIN_DELAY, self.MAX_DELAY))

    # ═══════════════════════════════════════════════════════════════
    #  ИЗВЛЕЧЕНИЕ ПОЛЕЙ (BeautifulSoup, по реальному HTML)
    # ═══════════════════════════════════════════════════════════════

    def _parse_id_edn(self, soup: BeautifulSoup, raw: RawPublication):
        """
        <td>eLIBRARY ID: <font><a>91262958</a></font></td>
        <td>EDN: <font><a>KYHTVP</a></font></td>
        """
        for td in soup.find_all("td"):
            text = clean_text(td.get_text())
            if "eLIBRARY ID" in text:
                a = td.find("a")
                value = a.get_text(strip=True) if a else re.sub(r".*eLIBRARY ID\s*:?\s*", "", text, flags=re.I)
                match = re.search(r"\d+", value)
                if match:
                    raw.elibrary_id = int(match.group())
            elif re.search(r"\bEDN\b", text, re.I):
                a = td.find("a")
                value = a.get_text(strip=True) if a else re.sub(r".*\bEDN\s*:?\s*", "", text, flags=re.I)
                raw.edn = clean_text(value)

        # DOI — встречается не всегда
        doi_text = self._find_font_after_label(soup, "DOI:")
        if doi_text:
            raw.doi = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", doi_text.strip(), flags=re.I).rstrip(".,; ")

    def _parse_title(self, soup: BeautifulSoup) -> str:
        """
        Вариант A (статьи/патенты): <span class="bigtext">...
        Вариант B (книги):         <p class="bigtext">...
        """
        el = soup.find("span", class_="bigtext")
        if el:
            return clean_text(el.get_text())

        el = soup.find("p", class_="bigtext")
        if el:
            return clean_text(el.get_text())

        # fallback: первый <b> внутри <span style="font-size: 9pt">
        for span in soup.find_all("span", style=re.compile(r"font-size:\s*9pt")):
            b = span.find("b")
            if b:
                return clean_text(b.get_text())
        for selector in ("h1", "h2", "meta[property='og:title']"):
            node = soup.select_one(selector)
            if node:
                value = node.get("content", "") if node.name == "meta" else node.get_text(" ", strip=True)
                value = clean_text(value)
                if value and "elibrary" not in value.lower():
                    return value
        return ""

    def _detect_type(self, soup: BeautifulSoup) -> str:
        """
        Маркеры в <font color="#00008f"> рядом с меткой 'Тип:'
        """
        type_text = self._find_font_after_label(soup, "Тип:").lower()

        if "авторское свидетельство" in type_text or "патент" in type_text:
            return "patent"
        if "учебное пособие" in type_text or "монография" in type_text:
            return "book"
        if "автореферат" in type_text or "диссертация" in type_text:
            return "thesis"
        if "статья" in type_text or "журнал" in type_text:
            return "journal_article"

        # fallback: ищем ISBN → книга, номер свидетельства → патент
        if soup.find(string=re.compile(r"ISBN", re.I)):
            return "book"
        if soup.find(string=re.compile(r"Номер\s*свидетельства", re.I)):
            return "patent"
        return "unknown"

    def _parse_authors(self, soup: BeautifulSoup) -> tuple:
        """
        Авторы: <div style="display: inline-block; white-space: nowrap">
                  <b><font color="#00008f">КАЧАЛОВ&nbsp;Б.А.</font></b>
                </div>
        Аффилиации: <span class="help1 pointer"><font color="#00008f">...</font></span>
        """
        authors: List[str] = []
        affiliations: List[str] = []

        # --- авторы ---
        for div in soup.find_all(
            "div", style=re.compile(r"display:\s*inline-block.*white-space:\s*nowrap")
        ):
            font = div.find("font", color="#00008f")
            if font:
                name = clean_text(font.get_text())
                if name and name not in authors:
                    authors.append(name)

        # Резервный вариант: ссылки на профили авторов, если изменился inline-block.
        if not authors:
            for anchor in soup.find_all("a", href=re.compile(r"author_profile\.asp\?authorid=\d+", re.I)):
                name = clean_text(anchor.get_text())
                if name and name not in authors:
                    authors.append(name)

        # --- аффилиации ---
        for span in soup.find_all("span", class_="help1"):
            font = span.find("font", color="#00008f")
            if font:
                org = clean_text(font.get_text())
                if org and org not in affiliations:
                    affiliations.append(org)

        return authors, affiliations

    def _parse_type_specific(self, soup: BeautifulSoup, raw: RawPublication):
        """
        Все специфичные поля лежат в <table width="580"> после блока авторов.
        Формат: "Метка:&nbsp;<font color="#00008f">ЗНАЧЕНИЕ</font>"
        """
        # Ищем таблицу с width=580 (блок специфичных полей)
        tables_580 = soup.find_all("table", attrs={"width": "580"})
        target = None
        for t in tables_580:
            if t.find(string=re.compile(r"Тип:")):
                target = t
                break

        if not target:
            # HTML eLIBRARY периодически меняет ширину/вложенность таблиц.
            # Поиск меток по всей карточке лучше, чем молча терять поля.
            target = soup

        all_text = target.get_text()

        if raw.pub_type == "patent":
            raw.patent_number = self._extract_after_label(target, "Номер свидетельства:")
            raw.patent_office = self._extract_after_label(target, "Патентное ведомство:")
            raw.year = extract_year(self._extract_after_label(target, "Год публикации:")) or \
                       extract_year(all_text)
            raw.application_number = self._extract_after_label(target, "Номер заявки:")
            raw.registration_date = self._extract_after_label(target, "Дата регистрации:")
            raw.publication_date = self._extract_after_label(target, "Дата публикации:")
            # МПК
            ipc_td = target.find(string=re.compile(r"МЕЖДУНАРОДНАЯ ПАТЕНТНАЯ"))
            if ipc_td:
                parent_tr = ipc_td.find_parent("table")
                if parent_tr:
                    raw.ipc = clean_text(parent_tr.get_text())

        elif raw.pub_type == "book":
            raw.isbn = self._extract_after_label(target, "ISBN:")
            raw.year = extract_year(self._extract_after_label(target, "Год издания:")) or \
                       extract_year(all_text)
            raw.place = self._extract_after_label(target, "Место издания:")
            raw.total_pages = self._extract_after_label(target, "Число страниц:")
            raw.publisher = self._extract_after_label(target, "Издательство:")
            # Серия
            series_a = target.find("a", href=re.compile(r"title_about_new"))
            if series_a:
                raw.series = clean_text(series_a.get_text())

        elif raw.pub_type == "journal_article":
            raw.year = extract_year(all_text)
            raw.volume = self._extract_after_label(target, "Том:")
            raw.issue = self._extract_after_label(target, "Номер:")
            raw.pages = self._extract_after_label(target, "Страницы:") or \
                        self._extract_after_label(target, "С.")
            # Название журнала — ссылка на title_about_new.asp
            journal_a = target.find("a", href=re.compile(r"title_about_new"))
            if journal_a:
                raw.journal_name = clean_text(journal_a.get_text())
            # fallback: блок СЕРИАЛЬНОЕ ИЗДАНИЕ
            if not raw.journal_name:
                raw.journal_name = self._extract_serial_title(soup)

        if not raw.year:
            raw.year = extract_year(all_text)

    def _parse_keywords(self, soup: BeautifulSoup) -> List[str]:
        """<a href="/keyword_items.asp?id=...">СТОИМОСТНАЯ ОЦЕНКА</a>"""
        kws: List[str] = []
        for a in soup.find_all("a", href=re.compile(r"keyword_items\.asp")):
            kw = clean_text(a.get_text()).lower()
            if kw and kw not in kws:
                kws.append(kw)
        return kws

    def _parse_annotation(self, soup: BeautifulSoup) -> tuple:
        """
        <div id="abstract1">
          <p>Русский текст...</p>
          <p>FIELD: ...</p>        ← патенты содержат англ. перевод
          <p>SUBSTANCE: ...</p>
          <p>EFFECT: ...</p>
        </div>
        """
        div = soup.find("div", id="abstract1")
        if not div:
            return "", ""

        ru_parts = []
        en_parts = []
        for p in div.find_all("p"):
            text = clean_text(p.get_text())
            if not text:
                continue
            if re.match(r"^(FIELD|SUBSTANCE|EFFECT|cl,?\s*tbl|tbl)\b", text, re.I):
                en_parts.append(text)
            else:
                ru_parts.append(text)

        return " ".join(ru_parts), " ".join(en_parts)

    # ═══════════════════════════════════════════════════════════════
    #  БИБЛИОГРАФИЧЕСКИЙ СПИСОК (AJAX + NLP-вход)
    # ═══════════════════════════════════════════════════════════════

    def _load_and_parse_references(self, pub_id: int) -> List[str]:
        """Открывает AJAX-блок списка литературы и ждёт его заполнения."""
        refs: List[str] = []
        try:
            buttons = self.browser.find_elements(
                By.XPATH, "//a[contains(text(),'Показать весь список литературы')]"
            )
            if not buttons:
                return refs
            buttons[0].click()
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                soup = BeautifulSoup(self.browser.page_source or "", "html.parser")
                tbody = soup.find("tbody", id="list_refs")
                if tbody and tbody.find_all("tr"):
                    for tr in tbody.find_all("tr"):
                        cells = tr.find_all("td")
                        if len(cells) >= 2:
                            text = clean_text(cells[1].get_text())
                            if text and len(text) > 5:
                                refs.append(text)
                    break
                time.sleep(0.3)
        except Exception as exc:
            logger.debug("Pub %s: список литературы недоступен: %s", pub_id, exc)
        return refs

    def _parse_citations(self, soup: BeautifulSoup) -> tuple[int, int]:
        """Извлекает отображаемые eLIBRARY показатели цитирования, если они есть."""
        text = clean_text(soup.get_text(" ", strip=True))
        def metric(labels: tuple[str, ...]) -> int:
            for label in labels:
                match = re.search(re.escape(label) + r"\s*[:：]?\s*(\d[\d\s]*)", text, re.I)
                if match:
                    digits = re.sub(r"\D", "", match.group(1))
                    return int(digits) if digits else 0
            return 0
        rinc_labels = ("Цитирований в РИНЦ", "Цитируется в РИНЦ")
        core_labels = ("Цитирований в ядре РИНЦ", "Цитирований в Web of Science", "Цитирований в Scopus")
        rinc = metric(rinc_labels)
        core = metric(core_labels)
        if not any(label.lower() in text.lower() for label in rinc_labels + core_labels):
            rinc = metric(("Цитирований",))
        return rinc, core

    # ═══════════════════════════════════════════════════════════════
    #  ВСПОМОГАТЕЛЬНЫЕ
    # ═══════════════════════════════════════════════════════════════

    def _find_font_after_label(self, soup: BeautifulSoup, label: str) -> str:
        """
        Ищет метку вида 'Тип:&nbsp;' и возвращает текст
        ближайшего <font color="#00008f"> после неё.
        """
        for el in soup.find_all(string=re.compile(re.escape(label))):
            # Идём вверх до <td>, ищем <font> внутри
            td = el.find_parent("td")
            if td:
                font = td.find("font", color="#00008f")
                if font:
                    return clean_text(font.get_text())
            # Альтернатива: следующий <font>
            nxt = el.find_next("font", color="#00008f")
            if nxt:
                return clean_text(nxt.get_text())
        return ""

    def _extract_after_label(self, container: Tag, label: str) -> str:
        """То же, но в пределах конкретного <table>."""
        return self._find_font_after_label(container, label)

    def _extract_serial_title(self, soup: BeautifulSoup) -> str:
        """Название журнала из блока 'СЕРИАЛЬНОЕ ИЗДАНИЕ:'."""
        marker = soup.find(string=re.compile(r"СЕРИАЛЬНОЕ ИЗДАНИЕ"))
        if marker:
            parent = marker.find_parent("table")
            if parent:
                a = parent.find("a", href=re.compile(r"title_about_new"))
                if a:
                    return clean_text(a.get_text())
        return ""

    def _build_extra(self, raw: RawPublication) -> Dict[str, Any]:
        extra: Dict[str, Any] = {}
        if raw.pub_type == "patent":
            for k in ("patent_number", "patent_office", "application_number",
                       "registration_date", "publication_date", "ipc"):
                v = getattr(raw, k, "")
                if v:
                    extra[k] = v
        elif raw.pub_type == "book":
            for k in ("isbn", "publisher", "place", "total_pages", "series"):
                v = getattr(raw, k, "")
                if v:
                    extra[k] = v
        elif raw.pub_type == "journal_article":
            for k in ("journal_name", "volume", "issue", "pages", "udc"):
                v = getattr(raw, k, "")
                if v:
                    extra[k] = v
        if raw.annotation_en:
            extra["annotation_en"] = raw.annotation_en
        return extra