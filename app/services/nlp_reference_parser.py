"""
AI-модуль: извлечение именованных сущностей из неформатированных
библиографических ссылок (ГОСТ Р 7.0.5-2008).

Подход: гибрид spaCy NER + regex-эвристики.
Обоснование: eLibrary хранит ссылки как plain text с вариативным
порядком элементов; чистые regex не покрывают все случаи,
чистый NER путает Фамилию автора с названием организации.
"""
import re
import logging
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)

# ─── Ленивая загрузка модели spaCy ───────────────────────────────────
_nlp = None

def get_nlp():
    global _nlp
    if _nlp is None:
        try:
            import spacy
            _nlp = spacy.load('ru_core_news_sm')
        except (ImportError, OSError):
            logger.warning('spaCy or ru_core_news_sm is unavailable; using regex-only mode')
            _nlp = False  # sentinel
        logger.info(f"spaCy model loaded: {bool(_nlp)}")
    return _nlp


# ─────────────────────────────────────────────────────────────────────
@dataclass
class ReferenceRecord:
    raw_text: str = ""
    authors: List[str] = field(default_factory=list)
    title: str = ""
    source: str = ""
    year: Optional[int] = None
    volume: Optional[str] = None
    issue: Optional[str] = None
    pages: Optional[str] = None
    doi: Optional[str] = None
    ref_type: str = ""       # "law" | "journal" | "book" | "standard" | "unknown"
    confidence: int = 0


# ─────────────────────────────────────────────────────────────────────
class BibliographicReferenceParser:

    # --- Regex-паттерны (ГОСТ-формат) ---
    DOI_RE = re.compile(r"(10\.\d{4,9}/[^\s,;\"<>]+)")
    YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
    PAGES_RE = re.compile(r"(?:С\.|с\.|pp?\.)\s*([\d\u2013\-–]+)")
    VOL_RE = re.compile(r"(?:Т\.|Vol\.?)\s*([\d.]+)")
    ISS_RE = re.compile(r"(?:№|No\.?|вып\.)\s*([\d.]+)")
    SLASH_SLASH = re.compile(r"\s*//\s*")
    DASH_DASH = re.compile(r"\s*—\s*")

    # Авторы: Фамилия + инициалы (несколько)
    # Требуем инициалы: одно слово с заглавной буквы часто является частью названия.
    AUTHOR_RE = re.compile(
        r"[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)*\s+"
        r"[А-ЯЁ]\.?(?:\s*[А-ЯЁ]\.?)?"
    )

    # Специфичные форматы
    LAW_RE = re.compile(
        r"(?:Федеральный закон|Приказ|Постановление|Указ|Федеральный стандарт)"
        r".*?(?:от\s+\d{2}\.\d{2}\.\d{4})",
        re.I
    )
    STANDARD_RE = re.compile(r"(?:ГОСТ|ISO|IEC|СП|СНиП)\s*[\d.]+", re.I)

    # ────────────────────────────────────────────────────────────────
    def parse(self, raw_text: str) -> ReferenceRecord:
        rec = ReferenceRecord(raw_text=raw_text)
        text = clean_text(raw_text)
        if not text:
            return rec

        # 1. DOI
        doi_m = self.DOI_RE.search(text)
        if doi_m:
            rec.doi = doi_m.group(1)
            text = text[:doi_m.start()] + " " + text[doi_m.end():]

        # 2. Год
        year_m = self.YEAR_RE.search(text)
        if year_m:
            rec.year = int(year_m.group(0))

        # 3. Страницы
        pg = self.PAGES_RE.search(text)
        if pg:
            rec.pages = pg.group(1)

        # 4. Том / Номер
        vm = self.VOL_RE.search(text)
        if vm:
            rec.volume = vm.group(1)
        im = self.ISS_RE.search(text)
        if im:
            rec.issue = im.group(1)

        # 5. Классификация типа ссылки
        rec.ref_type = self._classify(text)

        # 6. Разделение по "//"
        parts = self.SLASH_SLASH.split(text, maxsplit=1)
        before = parts[0].strip().strip(".,;—- ")
        after = parts[1].strip() if len(parts) > 1 else ""

        # 7. NER / regex → авторы + название
        rec.authors, rec.title = self._extract_authors_and_title(before, rec.ref_type)

        # 8. Источник
        if after:
            rec.source = self._clean_source(after)[:255]

        # 9. Confidence
        filled = sum([
            bool(rec.authors), bool(rec.title), bool(rec.source),
            rec.year is not None, bool(rec.pages), bool(rec.doi),
        ])
        rec.confidence = int(filled / 6 * 100)

        return rec

    def parse_batch(self, texts: List[str]) -> List[ReferenceRecord]:
        return [self.parse(t) for t in texts]

    # ────────────────────────────────────────────────────────────────
    #  Подмодули
    # ────────────────────────────────────────────────────────────────

    def _classify(self, text: str) -> str:
        if self.LAW_RE.search(text):
            return "law"
        if self.STANDARD_RE.search(text):
            return "standard"
        if "//" in text:
            return "journal"
        if re.search(r"(?:М\.|СПб\.|Новосибирск|Москва).*(?:Наука|Юрайт|Лань|КноРус|Изд)", text):
            return "book"
        return "unknown"

    def _extract_authors_and_title(
        self, text: str, ref_type: str
    ) -> Tuple[List[str], str]:
        """
        Для нормативных актов / стандартов — авторов нет.
        Для статей — NER + fallback regex.
        """
        if ref_type in ("law", "standard"):
            return [], text[:500]

        nlp = get_nlp()
        authors: List[str] = []
        title = ""

        if nlp and nlp is not False:
            # ── NER путь ──
            doc = nlp(text)
            person_spans: List[Tuple[int, int, str]] = []
            for ent in doc.ents:
                if ent.label_ in ("PER", "PERSON"):
                    person_spans.append((ent.start_char, ent.end_char, ent.text))

            if person_spans:
                last_end = max(s[1] for s in person_spans)
                authors = [s[2].strip() for s in person_spans]
                remainder = text[last_end:].strip(" ,;.—-")
                if remainder:
                    title = remainder[:500]
                return authors, title

        # ── Regex fallback ──
        matches = list(self.AUTHOR_RE.finditer(text[:200]))
        if matches:
            authors = [m.group().strip() for m in matches[:8]]
            last = matches[-1]
            title = text[last.end():].strip(" ,;.—-")[:500]
        else:
            title = text[:500]

        return authors, title

    def _clean_source(self, text: str) -> str:
        """Убирает год/том/страницы из хвоста после //."""
        text = re.sub(
            r"(?:\d{4}\.?\s*)"
            r"(?:Т\.\s*\S+\s*)?"
            r"(?:№\s*\S+\s*)?"
            r"(?:С\.\s*[\d\u2013\-–]+\s*)?",
            "", text
        )
        return text.strip(" .,;—-")


def clean_text(text: str) -> str:
    if not text:
        return ""
    text = text.replace("\xa0", " ").replace("\u2009", " ")
    text = re.sub(r"\s+", " ", text)
    return text.strip()