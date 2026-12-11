"""Определение eLIBRARY ID профиля для авторов карточки публикации.

На странице `/item.asp?id=...` имена авторов выводятся как текст внутри
`<div style="display:inline-block"><span class="help pointer">…</span></div>`.
Идентификатор профиля появляется только во всплывающей подсказке, которую
eLIBRARY показывает при наведении курсора: в ней есть ссылки
«Профиль автора в SCIENCE INDEX» (`author_profile.asp?id=…`) и
«Список публикаций в РИНЦ» (`author_items.asp?authorid=…`).

Задача модуля — навести курсор на каждого автора и забрать ID из ссылки,
не покидая карточку публикации. Порядок стратегий:

1. статические ссылки в самом HTML (если разметка уже содержит `<a href>`);
2. наведение курсора на автора и чтение ссылок из всплывающей панели;
3. «жадное» сопоставление, если подсказка не содержит фамилии
   (например, для автора с латинским написанием).

Модуль не бросает исключений наружу: при неудаче автор останется без ID,
и сервис сохранит его по нормализованному кириллическому ФИО.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional

from app.services.name_normalizer import (
    has_cyrillic,
    name_key,
    split_full_name,
    surname_matches,
    to_cyrillic_name,
    transliterate_word,
)

logger = logging.getLogger(__name__)

#: Ссылки на профиль автора в разных вариантах eLIBRARY.
PROFILE_HREF_RE = re.compile(
    r"author_profile\.asp\?(?:[^\"'#]*?)(?:authorid|id)=(\d+)", re.I
)
ITEMS_HREF_RE = re.compile(
    r"author_items\.asp\?(?:[^\"'#]*?)(?:authorid|id)=(\d+)", re.I
)

#: JS собирает все ссылки на профили: адрес, текст, видимость и текст
#: ближайшего контейнера-подсказки.
_JS_COLLECT_LINKS = r"""
const out = [];
const nodes = document.querySelectorAll('a[href]');
for (let i = 0; i < nodes.length; i++) {
  const a = nodes[i];
  const href = a.getAttribute('href') || '';
  const onclick = a.getAttribute('onclick') || '';
  if (!/author_profile\.asp|author_items\.asp|authorid=|show_author/i.test(href + ' ' + onclick)) continue;
  let container = '';
  let p = a.parentElement;
  for (let j = 0; j < 8 && p; j++) {
    const marker = String(p.className || '') + ' ' + String(p.id || '');
    if (/tooltip|popup|hover|panel|window|fancy|hint/i.test(marker)) {
      container = (p.textContent || '').trim().slice(0, 600);
      break;
    }
    p = p.parentElement;
  }
  out.push({
    href: href,
    text: (a.textContent || '').trim(),
    visible: !!(a.offsetParent || (a.getClientRects && a.getClientRects().length)),
    container: container
  });
}
return out;
"""

#: JS помечает DOM-узлы авторов атрибутом `data-elib-author="<индекс>"`,
#: чтобы не зависеть от идентификаторов элементов между вызовами.
_JS_MARK_AUTHORS = r"""
const raw = arguments[0] || [];
const norm = function (s) {
  return String(s || '').replace(/\u00a0/g, ' ').replace(/\s+/g, ' ').trim().toUpperCase();
};
const wanted = raw.map(norm).filter(function (s) { return s.length > 1; });
const marked = document.querySelectorAll('[data-elib-author]');
for (let i = 0; i < marked.length; i++) { marked[i].removeAttribute('data-elib-author'); }
const nodes = document.querySelectorAll('div[style*="inline-block"], span.help, span[class*="help"]');
let count = 0;
for (let i = 0; i < nodes.length; i++) {
  const el = nodes[i];
  const text = norm(el.textContent);
  if (!text) continue;
  const idx = wanted.indexOf(text);
  if (idx < 0) continue;
  if (el.hasAttribute('data-elib-author')) continue;
  el.setAttribute('data-elib-author', String(idx));
  count++;
}
return count;
"""


@dataclass
class AuthorRef:
    """Результат сопоставления автора карточки с профилем eLIBRARY."""
    elibrary_id: int
    full_name: str = ""


def _parse_href_id(href: str) -> Optional[int]:
    if not href:
        return None
    for pattern in (PROFILE_HREF_RE, ITEMS_HREF_RE):
        match = pattern.search(href)
        if match:
            try:
                return int(match.group(1))
            except (TypeError, ValueError):
                continue
    return None


def _normalize_upper(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").replace("\xa0", " ")).strip().upper()


def name_matches_container(name: str, container_text: str) -> bool:
    """Проверяет, относится ли всплывающая подсказка к указанному автору.

    Сравнение идёт по фамилии и первой букве имени, так как в карточке
    публикации выводятся инициалы («МОШКИН М.П.»), а в подсказке — полное
    ФИО («Мошкин Михаил Павлович»).
    """
    if not name or not container_text:
        return False
    surname, first, _middle = split_full_name(name)
    if not surname or surname == "Unknown":
        return False

    haystack = _normalize_upper(container_text)
    needle = _normalize_upper(surname)
    if not needle:
        return False

    # Пробуем и кириллическое, и исходное (возможно латинское) написание.
    variants = {needle}
    if not has_cyrillic(name):
        original = _normalize_upper(name.split(" ")[0] if name.split(" ") else name)
        if original:
            variants.add(original)

    for variant in variants:
        if len(variant) < 3:
            continue
        position = haystack.find(variant)
        while position >= 0:
            tail = haystack[position + len(variant): position + len(variant) + 6].strip(" .")
            initial = (first or "").replace(".", "")[:1].upper()
            if not initial:
                return True
            if not tail:
                return True
            if tail[0] == initial:
                return True
            position = haystack.find(variant, position + 1)
    return False


#: Слова, которые встречаются в подсказке, но не являются частью ФИО.
_NOT_A_NAME = {
    "профиль", "автора", "список", "публикаций", "анализ", "активности",
    "science", "index", "ринц", "россии", "научная", "электронная",
    "библиотека", "университет", "институт", "центр", "российский",
    "федеральный", "исследовательский", "государственный", "кафедра",
}

#: Последовательность слов с заглавной буквы — потенциальное ФИО.
_NAME_RUN_RE = re.compile(r"[А-ЯЁA-Z][а-яёa-z]+(?:-[А-ЯЁA-Z][а-яёa-z]+)?")


def extract_full_name(container_text: str, fallback: str = "") -> str:
    """Достаёт полное ФИО из текста всплывающей подсказки.

    Подсказка eLIBRARY выглядит так::

        Станова Алия Константиновна
        Федеральный исследовательский центр институт цитологии и генетики СО РАН
        Профиль автора в SCIENCE INDEX
        Список публикаций в РИНЦ

    Нам нужна именно первая строка. Чтобы не спутать её с названием
    организации, последовательность слов проверяется по фамилии и первой
    букве имени из карточки статьи («СТАНОВА А.К.»). Если ничего не
    подошло, возвращается ``fallback``, приведённый к кириллице.
    """
    text = re.sub(r"\s+", " ", (container_text or "").replace("\xa0", " ")).strip()
    surname, first, _middle = split_full_name(fallback) if fallback else ("", None, None)
    surname_upper = (surname or "").upper()
    initial = (first or "").replace(".", "")[:1].upper()

    if text and surname_upper and surname_upper != "UNKNOWN":
        words = _NAME_RUN_RE.findall(text)
        for index, word in enumerate(words):
            if word.upper() != surname_upper and transliterate_word(word).upper() != surname_upper:
                continue
            # После фамилии должно идти имя (не инициал, не предлог).
            tail: list[str] = []
            for candidate in words[index + 1: index + 3]:
                if candidate.lower() in _NOT_A_NAME or len(candidate) < 2:
                    break
                if candidate.isupper() and len(candidate) <= 3:
                    break
                tail.append(candidate)
            if not tail:
                continue
            first_letter = to_cyrillic_name(tail[0])[:1].upper()
            if initial and first_letter != initial:
                continue
            name_words = [word] + tail
            if len(name_words) >= 2:
                parts = [to_cyrillic_name(part).capitalize() for part in name_words]
                return " ".join(parts)[:150]

    return to_cyrillic_name(fallback)


class AuthorLinkResolver:
    """Наводит курсор на авторов и собирает их eLIBRARY ID."""

    #: Классы/идентификаторы, в которых eLIBRARY держит подсказку.
    TOOLTIP_SELECTORS = (
        "div.tooltip",
        "div#wiki_tooltip",
        "div[id*='tooltip']",
        "div[class*='tooltip']",
        "div[class*='popup']",
        "div#fancybox-content",
    )

    def __init__(self, driver, hover_wait: float = 2.0,
                 pause_between: float = 0.35, logger_: logging.Logger | None = None):
        self.driver = driver
        self.hover_wait = max(0.2, float(hover_wait))
        self.pause_between = max(0.0, float(pause_between))
        self.logger = logger_ or logger

    # ────────────────────────────────────────────────────────────────
    #  Публичный API
    # ────────────────────────────────────────────────────────────────

    def resolve(self, names: Iterable[str],
                cache: Dict[str, int] | None = None,
                details: Dict[str, AuthorRef] | None = None) -> Dict[str, int]:
        """Возвращает словарь «имя автора → eLIBRARY ID профиля».

        ``cache`` — сквозной кэш по нормализованному ключу ФИО. Он живёт
        столько же, сколько сеанс парсинга автора, и избавляет от повторных
        наведений на одних и тех же соавторов в следующих публикациях.

        ``details`` (необязательный) наполняется :class:`AuthorRef`, чтобы
        сервис мог взять полное ФИО из всплывающей подсказки — тогда автор
        сохраняется как «Мошкин Михаил Павлович», а не «МОШКИН М.П.».
        """
        result: Dict[str, int] = {}
        if details is None:
            details = {}
        names = [name for name in dict.fromkeys(n.strip() for n in names or [] if n and n.strip())]
        if not names or self.driver is None:
            return result

        if cache is None:
            cache = {}

        for name in names:
            key = self._cache_key(name)
            if key and key in cache:
                result[name] = cache[key]
                details.setdefault(name, AuthorRef(elibrary_id=cache[key]))

        static_links = self._static_links()
        unresolved = [name for name in names if name not in result]

        # 1. Статические ссылки в HTML (бывает у сборников и материалов конференций).
        if static_links and unresolved:
            for name, link in self._match_static(static_links, unresolved):
                result[name] = link["author_id"]
                cache[self._cache_key(name)] = link["author_id"]
                details[name] = self._make_ref(name, link)
            unresolved = [name for name in names if name not in result]

        # 2. Наведение курсора на плашку автора.
        if unresolved:
            for name, link in self._hover_links(unresolved):
                if name in result:
                    continue
                result[name] = link["author_id"]
                cache[self._cache_key(name)] = link["author_id"]
                details[name] = self._make_ref(name, link)
            unresolved = [name for name in names if name not in result]

        # 2a. Ссылки, которые появились в DOM после наведений.
        unresolved = [name for name in names if name not in result]
        if unresolved:
            for name, link in self._match_static(self._collect_links(), unresolved):
                if name in result:
                    continue
                result[name] = link["author_id"]
                cache[self._cache_key(name)] = link["author_id"]
                details[name] = self._make_ref(name, link)
            unresolved = [name for name in names if name not in result]

        # 3. Жадное сопоставление, если подсказка не содержит фамилии.
        if unresolved:
            remaining_ids = [link for link in self._collect_links()
                             if link["author_id"] not in set(result.values())]
            for name, author_id in self._greedy(remaining_ids, unresolved):
                result[name] = author_id
                details.setdefault(name, AuthorRef(elibrary_id=author_id))

        if result:
            self.logger.info(
                "Определены eLIBRARY ID для %s из %s авторов", len(result), len(names)
            )
        return result

    def verify_by_profile(self, resolved: Dict[str, int],
                          names: List[str] | None = None) -> Dict[str, int]:
        """Проверяет найденные ID по профилю автора.

        Наведение курсора может промахнуться: подсказка принадлежит соседнему
        автору. Тогда к публикации привязывается чужой профиль. Здесь ID
        подтверждается по странице ``author_profile.asp`` — фамилия в профиле
        должна совпасть с фамилией автора из карточки.

        Подтверждённые ID возвращаются; неподтверждённые отбрасываются, и
        автор сохранится по ФИО, а не с чужим ID.
        """
        if not resolved or self.driver is None:
            return dict(resolved)

        verified: Dict[str, int] = {}
        confirmed_surnames: dict[int, str] = {}
        profile_cache: dict[int, str] = {}

        for name, author_id in resolved.items():
            profile_surname = confirmed_surnames.get(author_id, "")
            if not profile_surname:
                try:
                    profile_surname = self._profile_surname(author_id)
                except Exception:
                    self.logger.debug(
                        "Не удалось проверить профиль %s", author_id, exc_info=True
                    )
                    # Проверка недоступна — доверяем результату наведения.
                    verified[name] = author_id
                    continue
                confirmed_surnames[author_id] = profile_surname
                profile_cache[author_id] = profile_surname

            if not profile_surname:
                verified[name] = author_id
                continue

            surname, _first, _middle = split_full_name(name)
            if not surname:
                verified[name] = author_id
                continue
            if surname_matches(surname, profile_surname):
                verified[name] = author_id
            else:
                self.logger.info(
                    "Профиль %s относится к «%s», а не к «%s» — ID отброшен",
                    author_id, profile_surname, name,
                )
        return verified

    def _profile_surname(self, author_id: int) -> str:
        """Фамилия из профиля автора (первое слово заголовка профиля)."""
        from bs4 import BeautifulSoup

        url = f"https://www.elibrary.ru/author_profile.asp?authorid={int(author_id)}"
        if hasattr(self.driver, "get"):
            self.driver.get(url)
        source = ""
        try:
            source = self.driver.page_source or ""
        except Exception:
            source = ""
        if not source:
            return ""
        soup = BeautifulSoup(source, "html.parser")
        for selector in (".bigtext", "h1", "h2", "title"):
            node = soup.select_one(selector)
            if node is None:
                continue
            text = re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip()
            if not text or "elibrary" in text.lower():
                continue
            surname, _first, _middle = split_full_name(text)
            if surname and surname != "Unknown":
                return surname
        return ""

    @staticmethod
    def _make_ref(name: str, link: dict) -> AuthorRef:
        """Собирает ссылку на автора, вытягивая полное ФИО из подсказки."""
        full_name = extract_full_name(link.get("container", ""), fallback=name)
        return AuthorRef(elibrary_id=int(link["author_id"]), full_name=full_name)

    # ────────────────────────────────────────────────────────────────
    #  Внутренние шаги
    # ────────────────────────────────────────────────────────────────

    @staticmethod
    def _cache_key(name: str) -> str:
        surname, first, middle = name_key(name)
        return f"{surname}|{first}|{middle}"

    def _collect_links(self) -> List[dict]:
        try:
            links = self.driver.execute_script(_JS_COLLECT_LINKS)
        except Exception:
            self.logger.debug("Не удалось прочитать ссылки на профили", exc_info=True)
            return []
        if not isinstance(links, list):
            return []
        collected = []
        for item in links:
            if not isinstance(item, dict):
                continue
            raw = str(item.get("href") or "")
            author_id = _parse_href_id(raw)
            if author_id is None:
                # id может лежать в onclick="...show_author(12345)..."
                match = re.search(r"authorid=(\d+)|show_author\((\d+)\)", raw, re.I)
                if match:
                    author_id = int(match.group(1) or match.group(2))
            if author_id is None or author_id <= 0:
                continue
            collected.append({
                "author_id": author_id,
                "text": str(item.get("text") or ""),
                "container": str(item.get("container") or ""),
                "visible": bool(item.get("visible")),
            })
        return collected

    def _static_links(self) -> List[dict]:
        """Ссылки, которые уже присутствуют в HTML карточки."""
        links = self._collect_links()
        if not links:
            # Резерв: разбор HTML без исполнения JS (нужно для тестов).
            source = getattr(self.driver, "page_source", "") or ""
            for match in re.finditer(
                r"<a[^>]+href=\"([^\"]*author_(?:profile|items)\.asp[^\"]*)\"[^>]*>(.*?)</a>",
                source, re.I | re.S,
            ):
                author_id = _parse_href_id(match.group(1))
                if author_id:
                    links.append({
                        "author_id": author_id,
                        "text": re.sub(r"<[^>]+>", " ", match.group(2)),
                        "container": "",
                        "visible": False,
                    })
        return links

    def _match_static(self, links: List[dict], names: List[str]):
        used: set[int] = set()
        for name in names:
            for link in links:
                if link["author_id"] in used:
                    continue
                haystack = f"{link['text']} {link['container']}"
                if name_matches_container(name, haystack):
                    used.add(link["author_id"])
                    yield name, link
                    break

    def _hover_links(self, names: List[str]):
        """Наводит курсор на каждого автора и читает появившиеся ссылки.

        Подсказка eLIBRARY может либо добавлять новую ссылку в DOM, либо
        обновлять содержимое уже существующей плашки. Поэтому сначала
        проверяем совпадение по тексту подсказки, а «новую» ссылку берём
        только тогда, когда она появилась однозначно.
        """
        if not names:
            return
        try:
            marked = self.driver.execute_script(_JS_MARK_AUTHORS, list(names))
        except Exception:
            self.logger.debug("Не удалось пометить авторов в DOM", exc_info=True)
            return
        if not isinstance(marked, int) or marked <= 0:
            self.logger.info(
                "В карточке не найдены DOM-узлы авторов для наведения (ожидалось %s)",
                len(names),
            )
            return

        # ID, уже занятые (статическими ссылками или предыдущими наведениями).
        assigned: set[int] = set()
        for link in self._collect_links():
            assigned.add(link["author_id"])
        baseline = set(assigned)

        for index, name in enumerate(names):
            element = self._author_element(index)
            if element is None:
                self.logger.debug("Плашка автора %s не найдена в DOM", name)
                continue

            self._hover_element(element)
            links = self._collect_links()

            # 1. Точное совпадение: в подсказке есть фамилия и инициал имени.
            candidate = None
            for link in links:
                if link["author_id"] in assigned:
                    continue
                if name_matches_container(name, f"{link['text']} {link['container']}"):
                    candidate = link
                    break

            # 2. Ровно одна новая ссылка после наведения — она наша.
            if candidate is None:
                fresh = [link for link in links if link["author_id"] not in baseline]
                unique = {link["author_id"] for link in fresh}
                if len(unique) == 1:
                    candidate = fresh[0]

            if candidate is not None:
                assigned.add(candidate["author_id"])
                self.logger.debug("Автор %s → eLIBRARY ID %s", name, candidate["author_id"])
                yield name, candidate

            self._clear_hover()
            if self.pause_between:
                time.sleep(self.pause_between)

    def _greedy(self, links: List[dict], remaining: List[str]):
        """Сопоставляет оставшихся авторов с оставшимися ссылками по порядку."""
        unique: list[int] = []
        for link in links:
            if link["author_id"] not in unique:
                unique.append(link["author_id"])
        if not unique or len(unique) != len(remaining):
            return
        for name, author_id in zip(remaining, unique):
            self.logger.debug("Автор %s → eLIBRARY ID %s (порядковое сопоставление)",
                              name, author_id)
            yield name, author_id

    def _author_element(self, index: int):
        try:
            return self.driver.find_element("css selector", f'[data-elib-author="{index}"]')
        except Exception:
            return None

    def _hover_element(self, element) -> None:
        try:
            self.driver.execute_script(
                "arguments[0].scrollIntoView({block: 'center'});", element
            )
        except Exception:
            pass
        triggered = False
        try:
            from selenium.webdriver.common.action_chains import ActionChains
            ActionChains(self.driver).move_to_element(element).perform()
            triggered = True
        except Exception:
            self.logger.debug("ActionChains недоступны", exc_info=True)
        if not triggered:
            try:
                self.driver.execute_script(
                    "arguments[0].dispatchEvent(new MouseEvent('mouseover', {bubbles: true}));",
                    element,
                )
            except Exception:
                pass
        time.sleep(self.hover_wait)

    def _clear_hover(self) -> None:
        try:
            from selenium.webdriver.common.action_chains import ActionChains
            ActionChains(self.driver).move_by_offset(6, 6).perform()
        except Exception:
            pass


def static_author_ids(soup, names: List[str]) -> Dict[str, int]:
    """Извлекает ID авторов из HTML без браузера (для тестов и офлайн-разбора)."""
    links = []
    for anchor in soup.find_all("a", href=True):
        author_id = _parse_href_id(anchor["href"])
        if not author_id:
            continue
        container = ""
        parent = anchor.find_parent("div")
        if parent is not None:
            container = parent.get_text(" ", strip=True)[:600]
        links.append({
            "author_id": author_id,
            "text": anchor.get_text(" ", strip=True),
            "container": container,
            "visible": False,
        })
    result: Dict[str, int] = {}
    used: set[int] = set()
    for name in names:
        for link in links:
            if link["author_id"] in used:
                continue
            if name_matches_container(name, f"{link['text']} {link['container']}"):
                result[name] = link["author_id"]
                used.add(link["author_id"])
                break
    return result
