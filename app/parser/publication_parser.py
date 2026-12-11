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

from app.parser.author_resolver import AuthorLinkResolver, AuthorRef
from app.services.field_limits import normalize_edn
from app.services.name_normalizer import looks_like_person_name, to_cyrillic_name

# Selenium is deliberately not imported at module load time. The parser can be
# unit-tested against HTML fixtures and the API can start without Chrome.
class By:
    ID = "id"
    XPATH = "xpath"


logger = logging.getLogger(__name__)


def _is_browser_timeout(exc: Exception) -> bool:
    """Таймаут рендерера Chrome (не путать с недоступностью страницы)."""
    from app.parser.browser import BrowserTimeoutError
    if isinstance(exc, BrowserTimeoutError):
        return True
    text = str(exc).lower()
    return any(marker in text for marker in (
        "timed out receiving message from renderer",
        "page load timeout",
        "script timeout",
        "timeout: timed out",
    ))


# ─────────────────────────────────────────────────────────────────────
#  DTO: сырая публикация до нормализации
# ─────────────────────────────────────────────────────────────────────
@dataclass
class RawAuthor:
    """Автор публикации с eLIBRARY ID профиля (если его удалось определить)."""
    full_name: str = ""              # всегда кириллицей
    elibrary_id: int | None = None   # ID профиля eLIBRARY / SCIENCE INDEX

    @property
    def cache_key(self) -> str:
        from app.services.name_normalizer import name_key
        surname, first, middle = name_key(self.full_name)
        return f"{surname}|{first}|{middle}"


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
    author_records: List[RawAuthor] = field(default_factory=list)
    supervisors: List[str] = field(default_factory=list)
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
    # --- диссертация ---
    dissertation_degree: str = ""
    dissertation_speciality: str = ""
    dissertation_defense_date: str = ""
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
#  Регулярные выражения для «страничных» значений
# ─────────────────────────────────────────────────────────────────────
#: Страницы: «10-20», «С. 52-60», «e0180739», «1247-1248».
PAGES_VALUE_RE = re.compile(
    r"^(?:[Сс]\.?\s*)?[A-Za-zА-Яа-я]?\d{1,6}\s*[-–—]\s*[A-Za-zА-Яа-я]?\d{1,6}$|"
    r"^(?:[Сс]\.?\s*)?\d{1,6}$|"
    r"^[A-Za-z]?\d{3,7}$"
)
#: Том / номер: короткое значение. Диапазон страниц сюда попадать не должен,
#: поэтому дефисные формы запрещены (бывает только «Т. 5» или «№ 12»).
VOLUME_VALUE_RE = re.compile(r"^(?:[Тт]\.?\s*)?[\dA-Za-zА-Яа-я]{1,10}$")
ISSUE_VALUE_RE = re.compile(r"^(?:[№Nn]o?\.?\s*|[Вв]ып\.?\s*)?[\dA-Za-zА-Яа-я]{1,10}$")
TOTAL_PAGES_RE = re.compile(r"^\d{1,6}$")
ISBN_RE = re.compile(r"^(?:ISBN[\s:]*)?[\d\-Xx\s]{10,25}$", re.I)


def _looks_like_page_range(text: str) -> bool:
    """«52-60», «411-420», «С. 1247-1248» — это страницы, а не том."""
    return bool(re.search(r"\d\s*[-–—]\s*\d", text))


def is_pages_value(value: str) -> bool:
    """Проверяет, что значение действительно похоже на диапазон страниц."""
    text = clean_text(value)
    if not text or len(text) > 40:
        return False
    if re.search(r"[Тт]\.|[№]|\b19\d{2}\b|\b20\d{2}\b", text):
        return False
    # Значение не должно быть склейкой нескольких полей одной строки.
    if text.count(".") > 1 or text.count("№") > 0:
        return False
    return bool(PAGES_VALUE_RE.match(text))


def is_volume_value(value: str) -> bool:
    text = clean_text(value)
    if not text or len(text) > 20:
        return False
    if re.search(r"[Сс]\.|страниц|ISBN|\b19\d{2}\b|\b20\d{2}\b", text):
        return False
    if _looks_like_page_range(text):
        return False
    return bool(VOLUME_VALUE_RE.match(text))


def is_issue_value(value: str) -> bool:
    text = clean_text(value)
    if not text or len(text) > 20:
        return False
    if re.search(r"[Сс]\.|страниц|ISBN|\b19\d{2}\b|\b20\d{2}\b", text):
        return False
    if _looks_like_page_range(text):
        return False
    return bool(ISSUE_VALUE_RE.match(text))


def _name_cache_key(full_name: str) -> str:
    """Ключ кэша «ФИО → eLIBRARY ID». Формат совпадает с ParseService."""
    from app.services.name_normalizer import name_key
    surname, first, middle = name_key(full_name)
    return f"{surname}|{first}|{middle}"


def normalize_author_name(name: str) -> str:
    """Приводит имя автора к кириллическому виду «Фамилия И.О.»."""
    return to_cyrillic_name(name)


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
    #: Сколько ждать появления плашки после наведения на автора.
    HOVER_WAIT = 2.0
    #: Пауза между наведениями, чтобы не «долбить» сайт.
    HOVER_PAUSE = 0.35

    def __init__(self, browser, min_delay: float = 2.5,
                 max_delay: float = 4.0, max_retries: int = 3,
                 resolve_author_ids: bool = True,
                 author_id_cache: Dict[str, int] | None = None,
                 verify_author_ids: bool = True):
        self.browser = browser
        self.MIN_DELAY = max(0.0, min_delay)
        self.MAX_DELAY = max(self.MIN_DELAY, max_delay)
        self.MAX_RETRIES = max(1, max_retries)
        self.last_failure_reason: str | None = None
        self.resolve_author_ids = resolve_author_ids
        # Проверять найденный ID по профилю автора (защита от промаха hover).
        self.verify_author_ids = verify_author_ids
        # Сквозной кэш «ФИО → eLIBRARY ID» на все публикации одного сеанса.
        self.author_id_cache: Dict[str, int] = author_id_cache if author_id_cache is not None else {}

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

        # Научные руководители — не соавторы, храним отдельно.
        raw.supervisors = self._parse_supervisors(soup)

        # 4a. eLIBRARY ID каждого автора: наводим курсор на плашку автора.
        #     Фамилии далее везде хранятся кириллицей, а сопоставление
        #     соавторов между статьями идёт по ID профиля, а не по написанию.
        author_ids: Dict[str, int] = {}
        author_refs: Dict[str, "AuthorRef"] = {}
        if self.resolve_author_ids and raw.authors:
            author_ids = self._resolve_author_ids(
                raw.authors, cache=self.author_id_cache, details=author_refs
            )
        raw.author_records = self._build_author_records(raw.authors, author_ids, author_refs)
        # Список имён всегда кириллический и без дублей одного человека.
        raw.authors = [record.full_name for record in raw.author_records]

        # 5. Специфичные поля по типу
        self._parse_type_specific(soup, raw)

        # 6. Язык, УДК + гарантированные год и язык
        raw.language = self._parse_language(soup)
        raw.udc = self._find_font_after_label(soup, "УДК:")
        raw.year = self._ensure_year(soup, raw)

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
                if _is_browser_timeout(exc):
                    # Зависший рендерер Chrome: пауза и повтор в новой сессии,
                    # иначе весь сеанс парсинга «залипает» до перезапуска API.
                    self.last_failure_reason = "renderer_timeout"
                    logger.warning(
                        "Таймаут браузера на %s (попытка %s/%s): %s",
                        url, attempt + 1, self.MAX_RETRIES, exc,
                    )
                    time.sleep(2 * (attempt + 1))
                    continue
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
                # EDN — короткий код. Если из разметки пришёл текст ячейки,
                # нормализация отбросит мусор, и вставка в varchar не упадёт.
                raw.edn = normalize_edn(clean_text(value))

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

    #: Классы, которыми eLIBRARY помечает плашку автора с подсказкой.
    AUTHOR_HELP_CLASSES = ("help", "pointer", "help1")

    def _parse_authors(self, soup: BeautifulSoup) -> tuple:
        """Возвращает имена авторов (кириллицей) и аффилиации.

        Плашка автора выглядит так::

            <div style="display:inline-block; white-space:nowrap">
              <span class="help pointer">
                <b><font color="#00008f">МОШКИН&nbsp;М.П.</font></b>
              </span>
            </div>

        Важно не спутать её с соседними блоками: «Научный руководитель:» и
        прочие подписи тоже содержат ``div[style*="inline-block"]``. Если
        брать только по стилю, в авторов попадает служебный текст и потом
        превращается в «автора 107-115». Поэтому сначала берём только плашки
        с классом-подсказкой, а более широкий вариант — лишь как резерв.
        """
        authors: List[str] = []
        affiliations: List[str] = []

        def add(name: str) -> None:
            cleaned = normalize_author_name(name)
            if cleaned and looks_like_person_name(cleaned) and cleaned not in authors:
                authors.append(cleaned)

        # --- 1. Плашки авторов с классом подсказки (основной вариант) ---
        plate_divs = soup.find_all(
            "div", style=re.compile(r"display:\s*inline-block.*white-space:\s*nowrap")
        )
        for div in plate_divs:
            span = div.find("span", class_=lambda c: c and any(
                token in (c if isinstance(c, list) else [c]) for token in self.AUTHOR_HELP_CLASSES
            ))
            font = div.find("font", color="#00008f")
            if font is None:
                continue
            # Плашка должна быть либо с классом-подсказкой, либо без
            # посторонних подписей внутри самого div.
            own_text = clean_text(div.get_text())
            if span is None:
                own_text_without_name = own_text.replace(clean_text(font.get_text()), "").strip()
                if own_text_without_name:
                    # «Научный руководитель: ИВАНОВ И.И.» — это не плашка автора.
                    continue
            # Подпись «Научный руководитель:» может стоять в родительской
            # ячейке, а плашка внутри неё. Такой автор — не соавтор.
            if self._is_supervisor_plate(div, own_text):
                continue
            add(font.get_text())

        # --- 2. Авторы с известным профилем (ссылка уже в разметке) ---
        if not authors:
            for anchor in soup.find_all(
                "a", href=re.compile(r"author_(?:profile|items)\.asp\?(?:authorid|id)=\d+", re.I)
            ):
                add(anchor.get_text())

        # --- 3. Резерв: любой inline-block с шрифтом #00008f ---
        if not authors:
            for div in plate_divs:
                font = div.find("font", color="#00008f")
                if font is not None:
                    add(font.get_text())

        # --- аффилиации ---
        for span in soup.find_all("span", class_="help1"):
            font = span.find("font", color="#00008f")
            if font:
                org = clean_text(font.get_text())
                if org and org not in affiliations:
                    affiliations.append(org)

        return authors, affiliations

    #: Подписи, после которых имя — руководитель, а не автор.
    SUPERVISOR_LABELS = (
        "научный руководитель", "научный консультант", "консультант:",
        "руководитель:", "науч. рук",
    )

    def _is_supervisor_plate(self, plate: Tag, own_text: str) -> bool:
        """Проверяет, что плашка относится к руководителю, а не к автору."""
        cell = plate.find_parent("td") or plate.find_parent("tr") or plate.parent
        if cell is None:
            return False
        context = clean_text(cell.get_text(" "))
        # Убираем сам текст плашки, чтобы осталась только подпись.
        context = context.replace(own_text, " ").lower()
        return any(label in context for label in self.SUPERVISOR_LABELS)

    def _parse_supervisors(self, soup: BeautifulSoup) -> List[str]:
        """Научные руководители и консультанты (отдельно от авторов).

        eLIBRARY выводит их подписью «Научный руководитель:», и это не
        соавторство: если смешать их с авторами, у публикации появляется
        лишний «автор», а у человека — чужие статьи в аналитике.
        """
        supervisors: List[str] = []
        for node in soup.find_all(
            string=re.compile(r"Научный\s+руководитель|Научный\s+консультант|Консультант\s*:", re.I)
        ):
            container = node.find_parent("td") or node.find_parent("div") or node.parent
            if container is None:
                continue
            font = container.find("font", color="#00008f")
            if font is None:
                continue
            name = normalize_author_name(clean_text(font.get_text()))
            if name and looks_like_person_name(name) and name not in supervisors:
                supervisors.append(name)
        return supervisors

    def _resolve_author_ids(self, names: List[str],
                            cache: Dict[str, int] | None = None,
                            details: Dict[str, "AuthorRef"] | None = None) -> Dict[str, int]:
        """Определяет eLIBRARY ID каждого автора.

        Три источника, от дешёвого к дорогому:

        1. кэш сеанса «ФИО → ID» — заполняется при разборе предыдущих статей;
        2. наведение курсора на плашку автора (основной способ);
        3. поиск ссылки на профиль в уже загруженном DOM.

        Найденные ID проверяются по профилю автора: подсказка может
        относиться к соседнему соавтору, и тогда к публикации привязался бы
        чужой профиль. Неподтверждённые ID отбрасываются — автор сохранится
        по кириллическому ФИО.
        """
        if not names:
            return {}

        resolved: Dict[str, int] = {}

        # 1. Из кэша сеанса: не наводим курсор повторно на тех же людей.
        if cache:
            for name in names:
                key = _name_cache_key(name)
                if key in cache:
                    resolved[name] = cache[key]

        # 2-3. Наведение и статические ссылки.
        pending = [name for name in names if name not in resolved]
        if pending:
            try:
                resolver = AuthorLinkResolver(
                    self.browser,
                    hover_wait=self.HOVER_WAIT,
                    pause_between=self.HOVER_PAUSE,
                )
                found = resolver.resolve(pending, cache=cache, details=details)
            except Exception as exc:
                logger.warning("Не удалось определить ID авторов: %s", exc)
                found = {}

            if found and self.verify_author_ids:
                try:
                    found = resolver.verify_by_profile(found, pending)
                except Exception as exc:
                    logger.warning("Проверка ID по профилям не удалась: %s", exc)
            resolved.update(found)

        # Обновляем кэш сеанса подтверждёнными значениями.
        if cache is not None:
            for name, author_id in resolved.items():
                cache[_name_cache_key(name)] = author_id

        return resolved

    def _build_author_records(self, names: List[str], ids: Dict[str, int],
                              details: Dict[str, "AuthorRef"] | None = None) -> List[RawAuthor]:
        """Формирует список авторов: кириллическое ФИО + eLIBRARY ID профиля.

        Приоритет ФИО: полное имя из всплывающей подсказки («Мошкин Михаил
        Павлович») → имя из карточки («МОШКИН М.П.»). Идентификатор профиля
        один и тот же для русской и английской версии статьи, поэтому именно
        он служит ключом дедупликации авторов.
        """
        records: List[RawAuthor] = []
        seen_ids: set[int] = set()
        details = details or {}
        for name in names:
            cyrillic = normalize_author_name(name)
            author_id = ids.get(name)
            if author_id is not None and author_id <= 0:
                author_id = None
            if author_id is not None:
                if author_id in seen_ids:
                    continue
                seen_ids.add(author_id)
            full_name = cyrillic
            ref = details.get(name)
            if ref is not None and getattr(ref, "full_name", ""):
                candidate = normalize_author_name(ref.full_name)
                # Полное ФИО принимаем, только если оно содержательнее инициалов.
                if len(candidate) >= len(cyrillic):
                    full_name = candidate
            records.append(RawAuthor(full_name=full_name, elibrary_id=author_id))
        return records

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
            isbn = self._extract_after_label(target, "ISBN:")
            raw.isbn = clean_text(isbn)[:32]
            raw.year = extract_year(self._extract_after_label(target, "Год издания:")) or \
                       extract_year(all_text)
            raw.place = self._extract_after_label(target, "Место издания:")
            # «Число страниц» — это объём книги, а не диапазон страниц статьи.
            total_pages = self._extract_after_label(target, "Число страниц:")
            raw.total_pages = clean_text(total_pages) if TOTAL_PAGES_RE.match(clean_text(total_pages)) else ""
            raw.publisher = self._extract_after_label(target, "Издательство:")
            # Серия
            series_a = target.find("a", href=re.compile(r"title_about_new"))
            if series_a:
                raw.series = clean_text(series_a.get_text())

        elif raw.pub_type == "thesis":
            raw.year = extract_year(all_text)
            raw.dissertation_degree = self._extract_after_label(target, "Ученая степень:")
            raw.dissertation_speciality = self._extract_after_label(target, "Специальность:")
            raw.dissertation_defense_date = self._extract_after_label(target, "Дата защиты:")
            total_pages = self._extract_after_label(target, "Число страниц:")
            raw.total_pages = clean_text(total_pages) if TOTAL_PAGES_RE.match(clean_text(total_pages)) else ""

        elif raw.pub_type == "journal_article":
            raw.year = extract_year(all_text)
            # Значения проверяются по формату: в «Том» и «Номер» не должны
            # попадать страницы, год или фраза «С. 52-60» из соседнего поля.
            raw.volume = self._extract_restricted(target, "Том:", is_volume_value)
            raw.issue = self._extract_restricted(target, "Номер:", is_issue_value)
            pages = self._extract_after_label(target, "Страницы:")
            raw.pages = clean_text(pages) if pages and is_pages_value(pages) else ""
            if not raw.pages:
                raw.pages = self._pages_from_serial_block(soup)
            # Название журнала — ссылка на contents.asp (в старых версиях
            # разметки — title_about_new.asp).
            journal_a = target.find(
                "a", href=re.compile(r"title_about_new|contents\.asp\?id=\d+", re.I)
            )
            if journal_a and clean_text(journal_a.get_text()):
                raw.journal_name = clean_text(journal_a.get_text())
            if not raw.journal_name:
                raw.journal_name = self._extract_serial_title(soup)
            if not raw.journal_name:
                raw.journal_name = self._extract_journal_from_contents(soup)

        if not raw.year:
            raw.year = extract_year(all_text)

        # Защита от «переползания» значений между полями: итоговая валидация.
        if raw.volume and not is_volume_value(raw.volume):
            raw.volume = ""
        if raw.issue and not is_issue_value(raw.issue):
            raw.issue = ""
        if raw.pages and not is_pages_value(raw.pages):
            raw.pages = ""

    #: Значения поля «Язык:», которые встречаются на eLIBRARY.
    LANGUAGE_VALUES = (
        "русский", "английский", "немецкий", "французский", "испанский",
        "китайский", "японский", "итальянский", "польский", "украинский",
        "казахский", "белорусский", "турецкий", "корейский", "арабский",
        "russian", "english", "german", "french", "spanish", "chinese",
    )

    def _parse_language(self, soup: BeautifulSoup) -> str:
        """Язык публикации. Есть почти у всех типов — но не ломаемся без него."""
        candidates = [
            self._find_font_after_label(soup, "Язык:"),
            self._find_font_after_label(soup, "Язык публикации:"),
        ]
        for value in candidates:
            text = clean_text(value)
            if not text:
                continue
            # Иногда в ячейку попадает соседняя подпись.
            if self._is_label_text(text):
                continue
            lowered = text.lower()
            for known in self.LANGUAGE_VALUES:
                if lowered.startswith(known) or known.startswith(lowered):
                    return text[:100]
            if len(text) <= 30:
                return text[:100]
        return ""

    def _ensure_year(self, soup: BeautifulSoup, raw: RawPublication) -> int:
        """Год публикации: пробуем все разумные источники по очереди.

        Раньше год брался из общего текста таблицы и терялся, если блок
        специфичных полей не совпал по ширине. Здесь перебираем подписи,
        метатеги и свободный текст, а найденное значение проверяем на
        правдоподобность.
        """
        if raw.year and 1800 <= raw.year <= 2100:
            return raw.year

        for label in (
            "Год:", "Год публикации:", "Год издания:", "Год выпуска:",
            "Дата публикации:", "Дата издания:",
        ):
            value = self._extract_from_own_cell(soup, label) or \
                self._find_font_after_label(soup, label)
            year = extract_year(value)
            if 1800 <= year <= 2100:
                return year

        # Метатеги карточки.
        for meta in soup.find_all("meta"):
            name = (meta.get("name") or meta.get("property") or "").lower()
            if any(token in name for token in ("date", "year", "citation_publication")):
                year = extract_year(meta.get("content") or "")
                if 1800 <= year <= 2100:
                    return year

        # Свободный текст: «2024. Т. 60. № 2. С. 526-535.»
        text = clean_text(soup.get_text(" "))
        for match in re.finditer(r"\b(19[5-9]\d|20[0-4]\d)\b", text):
            return int(match.group(1))
        return raw.year or 0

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
        Ищет метку вида «Тип:&nbsp;» и возвращает текст ближайшего
        <font color="#00008f">.

        Важно: метка и значение должны находиться в одной ячейке <td>.
        Иначе «Страницы:» из второй строки таблицы подхватывает значение
        из соседней ячейки, и в поле «Том»/«Номер» попадают страницы.
        """
        pattern = re.compile(re.escape(label), re.I)
        for el in soup.find_all(string=pattern):
            td = el.find_parent("td")
            if td is not None:
                value = self._value_in_cell(td, label)
                if value:
                    return value
                # Метка в <td>, а значение — в следующем <td> этой же строки.
                row = td.find_parent("tr")
                if row is not None:
                    cells = row.find_all("td", recursive=False)
                    if td in cells:
                        position = cells.index(td)
                        for neighbour in cells[position + 1:position + 3]:
                            font = neighbour.find("font", color="#00008f")
                            if font is not None:
                                candidate = clean_text(font.get_text())
                                if candidate and not self._is_label_text(candidate):
                                    return candidate
                continue
            # Метка не внутри таблицы: значение — ближайший <font> после неё,
            # но только если это не продолжение той же подписи.
            try:
                next_font = el.find_next("font", color="#00008f")
            except Exception:
                next_font = None
            if next_font is not None:
                candidate = clean_text(next_font.get_text())
                if candidate and not self._is_label_text(candidate):
                    return candidate
        return ""

    @staticmethod
    def _is_label_text(candidate: str) -> bool:
        """Значение не должно быть другой подписью поля."""
        return bool(re.fullmatch(r"[А-ЯЁA-Z][А-ЯЁа-яёA-Za-z ()]{0,40}:", candidate or ""))

    def _value_in_cell(self, cell: Tag, label: str) -> str:
        """Значение <font>, стоящее в той же ячейке после подписи ``label``."""
        raw_html = str(cell)
        # Отрезаем всё до подписи включительно и ищем в остатке первый <font>.
        match = re.search(re.escape(label), raw_html, re.I)
        if not match:
            return ""
        tail = BeautifulSoup(raw_html[match.end():], "html.parser")
        font = tail.find("font", color="#00008f")
        if font is not None:
            candidate = clean_text(font.get_text())
            if candidate and not self._is_label_text(candidate):
                return candidate
        return ""

    def _extract_after_label(self, container: Tag, label: str) -> str:
        """То же, но в пределах переданного узла (таблицы или ячейки)."""
        # Ищем только внутри контейнера, чтобы значение не приехало из
        # соседней таблицы страницы.
        return self._find_font_after_label(container, label)

    def _extract_from_own_cell(self, container: Tag, label: str) -> str:
        """Значение подписи, взятой из той же ячейки, что и сам ``label``.

        Это главная защита от «переползания»: «Страницы:» из одного ``<td>``
        не может быть прочитано как значение «Том:» из другого.
        """
        pattern = re.compile(re.escape(label), re.I)
        for text_node in container.find_all(string=pattern):
            cell = text_node.find_parent("td")
            if cell is None:
                continue
            value = self._value_in_cell(cell, label)
            if value and not self._is_label_text(value):
                return value
        return ""

    def _extract_restricted(self, container: Tag, label: str, validator) -> str:
        """Извлекает значение по подписи и проверяет его формат.

        eLIBRARY иногда выводит рядом подписи несколько полей, поэтому
        «наивное» чтение первого <font> подряд может положить страницы в
        «Том». Здесь значение принимается только если проходит ``validator``.
        """
        raw = self._extract_from_own_cell(container, label) or \
            self._extract_after_label(container, label)
        if raw and validator(raw):
            return raw
        return ""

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

    def _extract_journal_from_contents(self, soup: BeautifulSoup) -> str:
        """Название журнала из ссылки на содержание выпуска (contents.asp)."""
        for anchor in soup.find_all("a", href=re.compile(r"contents\.asp\?id=\d+", re.I)):
            text = clean_text(anchor.get_text())
            if text and len(text) > 2:
                return text
        return ""

    def _pages_from_serial_block(self, soup: BeautifulSoup) -> str:
        """Страницы из блока «СЕРИАЛЬНОЕ ИЗДАНИЕ», если отдельного поля нет.

        Ищем хвост вида «С. 52-60.» в пределах блока журнала. Ограничение
        областью блока не даёт подхватить «Число страниц» книги или
        «С. 1247-1248» из совсем другой таблицы.
        """
        marker = soup.find(string=re.compile(r"СЕРИАЛЬНОЕ ИЗДАНИЕ", re.I))
        if not marker:
            return ""
        parent = marker.find_parent("table") or marker.find_parent("td")
        if parent is None:
            return ""
        text = clean_text(parent.get_text(" "))
        match = re.search(r"(?:^|\s)С\.\s*([\dA-Za-z]{1,6}\s*[-–—]\s*[\dA-Za-z]{1,6})", text)
        if not match:
            return ""
        value = clean_text(match.group(1))
        return value if is_pages_value(value) else ""

    def _build_extra(self, raw: RawPublication) -> Dict[str, Any]:
        """Специфичные атрибуты для таблицы ``publication_details``.

        В JSONB попадают **только** поля, которых нет среди колонок таблицы
        ``publication``. ``journal_name``, ``volume``, ``issue``, ``pages``,
        ``udc`` и ``year`` хранятся в основных колонках и здесь не дублируются:
        иначе в «детали» уезжали страницы и том, которые должны лежать в
        основной таблице.
        """
        extra: Dict[str, Any] = {}
        if raw.pub_type == "patent":
            for key in ("patent_number", "patent_office", "application_number",
                        "registration_date", "publication_date", "ipc"):
                value = getattr(raw, key, "")
                if value:
                    extra[key] = value
        elif raw.pub_type == "book":
            for key in ("isbn", "publisher", "place", "total_pages", "series"):
                value = getattr(raw, key, "")
                if value:
                    extra[key] = value
        elif raw.pub_type == "thesis":
            for key in ("dissertation_degree", "dissertation_speciality",
                        "dissertation_defense_date", "total_pages"):
                value = getattr(raw, key, "")
                if value:
                    extra[key] = value
        # Для journal_article всё специфичное уже лежит в колонках publication.
        if raw.annotation_en:
            extra["annotation_en"] = raw.annotation_en
        return extra