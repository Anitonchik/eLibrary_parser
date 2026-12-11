"""Нормализация ФИО авторов eLIBRARY.RU.

Главная задача модуля — привести любые имена авторов к единому виду,
записанному **русскими буквами**. eLIBRARY показывает одного и того же
человека по-разному: в русской версии статьи это «МОШКИН М.П.», в англоязычной
версии той же самой статьи — «Moshkin M.P.». Без приведения к кириллице
в базе появляются два автора на одного человека.

Порядок действий:

1. если в строке уже есть кириллица — оставляем как есть (только чистим пробелы);
2. иначе выполняется обратная транслитерация латиницы в кириллицу
   (общий алгоритм + словарь исключений для нерегулярных фамилий);
3. результат разбивается на фамилию / имя / отчество, инициалы сохраняются
   в виде «И.».

Модуль зависит только от стандартной библиотеки, поэтому его можно
использовать и в парсере, и в API, и в миграциях.
"""
from __future__ import annotations

import re

__all__ = [
    "has_cyrillic",
    "has_latin",
    "transliterate_word",
    "to_cyrillic_name",
    "split_full_name",
    "normalize_person_name",
    "normalize_person_fio",
    "names_are_same_person",
    "name_key",
]


_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_SPACES_RE = re.compile(r"\s+")
_INITIALS_RE = re.compile(r"^(?:[А-ЯЁA-Z]\.?\s*){1,3}$")


def has_cyrillic(text: str) -> bool:
    return bool(_CYRILLIC_RE.search(text or ""))


def has_latin(text: str) -> bool:
    return bool(_LATIN_RE.search(text or ""))


# ─────────────────────────────────────────────────────────────────────
#  Обратная транслитерация: латиница → кириллица
# ─────────────────────────────────────────────────────────────────────

# Словарь исключений: нерегулярные фамилии, которые общий алгоритм
# транслитерирует неверно. Ключи — в нижнем регистре.
SURNAME_OVERRIDES: dict[str, str] = {
    "moshkin": "Мошкин",
    "moshkina": "Мошкина",
    "stanova": "Станова",
    "gerlinskaya": "Герлинская",
    "gerlinsky": "Герлинский",
    "zavjalov": "Завьялов",
    "zavyalov": "Завьялов",
    "petrovskii": "Петровский",
    "petrovsky": "Петровский",
    "petrovskiy": "Петровский",
    "petrovski": "Петровский",
    "romashchenko": "Ромащенко",
    "babochkina": "Бабочкина",
    "kontsevaya": "Концевая",
    "feofanova": "Феофанова",
    "anisimova": "Анисимова",
    "maslennikova": "Масленникова",
    "illarionova": "Илларионова",
    "sharapova": "Шарапова",
    "shevelev": "Шевелев",
    "sheveleva": "Шевелева",
    "akulov": "Акулов",
    "litvinova": "Литвинова",
    "kozhevnikova": "Кожевникова",
    "achasova": "Ачасова",
    "zolotykh": "Золотых",
    "kiseleva": "Киселева",
    "morozova": "Морозова",
    "illarionov": "Илларионов",
    "tseilikman": "Цейликман",
    "tsygankov": "Цыганков",
    "kuznetsov": "Кузнецов",
    "kuznetsova": "Кузнецова",
    "yakovlev": "Яковлев",
    "yakovleva": "Яковлева",
    "khrushchev": "Хрущев",
    "shcherbakov": "Щербаков",
    "shcherbakova": "Щербакова",
    "gorshenin": "Горшенин",
    "dmitriev": "Дмитриев",
    "dmitrieva": "Дмитриева",
    "evdokimov": "Евдокимов",
    "zhukova": "Жукова",
    "zhukov": "Жуков",
    "kholodov": "Холодов",
    "kholodova": "Холодова",
    "tsvetkov": "Цветков",
    "tsvetkova": "Цветкова",
    "ilyin": "Ильин",
    "ilyina": "Ильина",
    "semyonov": "Семёнов",
    "semenov": "Семенов",
    "semenova": "Семенова",
    "fedorov": "Федоров",
    "fedorova": "Федорова",
    "artyomov": "Артёмов",
    "artemov": "Артемов",
}

# Пары «латинское сочетание → кириллица». Сортируется по длине убыванию,
# поэтому сначала проверяются длинные сочетания.
_MULTI_RULES: list[tuple[str, str]] = [
    ("shch", "щ"), ("sch", "щ"),
    ("zh", "ж"), ("kh", "х"), ("ts", "ц"), ("tz", "ц"),
    ("ch", "ч"), ("sh", "ш"),
    ("yu", "ю"), ("ju", "ю"), ("ya", "я"), ("ja", "я"),
    ("yo", "ё"), ("jo", "ё"), ("ye", "е"), ("je", "е"),
    ("iy", "ий"), ("ii", "ий"), ("yy", "ый"), ("ij", "ий"),
    ("ay", "ай"), ("ey", "ей"), ("oy", "ой"), ("uy", "уй"),
    ("ia", "ия"), ("ck", "к"),
    ("sky", "ский"), ("skaya", "ская"), ("skoy", "ской"),
    ("skiy", "ский"), ("cky", "цкий"), ("ckaya", "цкая"),
]

#: Пары «дифтонг + гласная», которые транслитерируются как «й» + гласная.
#: Например, «Belyaev» → «Беляев», «Gerlinskaya» → «Герлинская».
_GLIDE_PAIRS = {"ay", "ey", "oy", "uy", "iy", "yy"}

#: Правила применяются от длинных к коротким, иначе «ckaya» съест «ck».
_MULTI_RULES_SORTED: list[tuple[str, str]] = sorted(_MULTI_RULES, key=lambda pair: -len(pair[0]))

_SINGLE_RULES: dict[str, str] = {
    "a": "а", "b": "б", "c": "к", "d": "д", "e": "е", "f": "ф",
    "g": "г", "h": "х", "i": "и", "k": "к", "l": "л", "m": "м",
    "n": "н", "o": "о", "p": "п", "q": "к", "r": "р", "s": "с",
    "t": "т", "u": "у", "v": "в", "w": "в", "x": "кс", "z": "з",
}

# Транслитерация одиночных инициалов (M. P. → М. П.).
_INITIAL_RULES: dict[str, str] = {
    "a": "А", "b": "Б", "c": "К", "d": "Д", "e": "Е", "f": "Ф",
    "g": "Г", "h": "Х", "i": "И", "j": "Й", "k": "К", "l": "Л",
    "m": "М", "n": "Н", "o": "О", "p": "П", "q": "К", "r": "Р",
    "s": "С", "t": "Т", "u": "У", "v": "В", "w": "В", "x": "К",
    "y": "Ю", "z": "З",
}

_VOWELS = "aeiouy"


def _transliterate_plain(word: str) -> str:
    """Транслитерация одного слова без словаря исключений."""
    lower = word.lower()
    out: list[str] = []
    i = 0
    length = len(lower)
    while i < length:
        matched = False
        for source, target in _MULTI_RULES_SORTED:
            if not lower.startswith(source, i):
                continue
            # «ay»/«ey»/… перед гласной — это «а» + «я», а не «ай»:
            # Gerlinskaya → Герлинская, а не Герлинскайа.
            if source in _GLIDE_PAIRS and (
                # «ay»/«ey» перед гласной — это «а» + «я»: Gerlinskaya.
                (i + len(source) < length and lower[i + len(source)] in _VOWELS)
                # «sky»/«skaya» — это окончание «-ский/-ская», а не «-скайа».
                or lower.startswith("sky", i)
            ):
                continue
            out.append(target)
            i += len(source)
            matched = True
            break
        if matched:
            continue

        char = lower[i]
        if char == "y":
            if i + 1 < length and lower[i + 1] in _VOWELS:
                # «y» перед гласной — разделительный знак: Belyaev → Беляев
                out.append("й")
            elif i == length - 1:
                out.append("ый")
            elif i == 0:
                out.append("и")
            else:
                out.append("й")
        elif char == "j":
            if i == 0 or (i > 0 and lower[i - 1] in "aeiou"):
                out.append("й")
            else:
                out.append("дж")
        else:
            out.append(_SINGLE_RULES.get(char, char))
        i += 1
    return "".join(out)


def transliterate_word(word: str) -> str:
    """Латинская фамилия → кириллическая (с сохранением дефисов)."""
    if not word:
        return ""
    lower = word.lower().strip(".,")
    if lower in SURNAME_OVERRIDES:
        return SURNAME_OVERRIDES[lower]

    parts = re.split(r"([-'])", word)
    result = []
    for part in parts:
        if part in {"-", "'"}:
            result.append(part)
            continue
        if not part:
            continue
        transliterated = _transliterate_plain(part)
        # Общие окончания, которые общий алгоритм даёт в неверном виде.
        transliterated = re.sub(r"(?<=[бвгджзклмнпрстфхцчшщ])ий$", "ий", transliterated)
        if transliterated.startswith("ы"):
            transliterated = "и" + transliterated[1:]
        result.append(transliterated)
    value = "".join(result)
    return value[:1].upper() + value[1:] if value else ""


def _transliterate_initials(token: str) -> str:
    """«M.P.» / «M P» / «MP» → «М.П.»."""
    letters = re.findall(r"[A-Za-zА-Яа-яЁё]", token)
    converted = []
    for letter in letters:
        if has_cyrillic(letter):
            converted.append(letter.upper() + ".")
            continue
        converted.append(_INITIAL_RULES.get(letter.lower(), letter.upper()) + ".")
    return "".join(converted)


#: Инициалы: «А», «А.», «А.К», «А.К.», «A.K.».
_INITIAL_TOKEN_RE = re.compile(r"^[А-ЯЁA-Z](?:\.[А-ЯЁA-Z])*\.?$")


def _smart_case(word: str) -> str:
    """«МОШКИН» → «Мошкин», «Мошкин» остаётся, «иванов» → «Иванов».

    На карточке статьи ФИО напечатано капсом («СТАНОВА А.К.»), а в профиле
    автора — в обычном регистре. Хранить капс не нужно: фамилия в БД должна
    читаться, а не кричать. Инициалы при этом остаются заглавными.
    """
    if not word:
        return word
    if _INITIAL_TOKEN_RE.match(word) and (len(word) == 1 or "." in word):
        return word.upper()
    # Уже нормальный вид: первая заглавная, остальные строчные (кроме «-»).
    if word[0].isupper() and word[1:].islower():
        return word
    parts = word.split("-")
    return "-".join(
        part[:1].upper() + part[1:].lower() if part else part for part in parts
    )


def to_cyrillic_name(full_name: str) -> str:
    """Приводит ФИО к кириллице и человеческому регистру.

    Уже русские имена не перетранслитерируются, но капс приводится к виду
    «Фамилия» — иначе в БД попадает «МОШКИН М.П.», а в профиле
    «Мошкин М.П.», и они выглядят как разные авторы.
    """
    text = _SPACES_RE.sub(" ", (full_name or "").replace("\xa0", " ")).strip()
    if not text:
        return ""
    if not has_latin(text):
        tokens = [_smart_case(token) for token in text.split(" ")]
        return _SPACES_RE.sub(" ", " ".join(tokens)).strip(" ,")

    tokens = text.split(" ")
    converted: list[str] = []
    for token in tokens:
        clean = token.strip(".,")
        if not clean:
            continue
        if has_cyrillic(clean):
            # Смешанный случай: кириллица уже есть, капс убираем.
            converted.append(_smart_case(clean))
            continue
        if _INITIALS_RE.fullmatch(token.strip()) or _INITIALS_RE.fullmatch(clean + "."):
            converted.append(_transliterate_initials(clean))
        elif len(clean) == 1:
            converted.append(_INITIAL_RULES.get(clean.lower(), clean.upper()) + ".")
        else:
            converted.append(_smart_case(transliterate_word(clean)))
    return _SPACES_RE.sub(" ", " ".join(converted)).strip(" ,")


# ─────────────────────────────────────────────────────────────────────
#  Разбор ФИО на фамилию / имя / отчество
# ─────────────────────────────────────────────────────────────────────

def split_full_name(full_name: str) -> tuple[str, str | None, str | None]:
    """Разбивает ФИО на фамилию, имя и отчество.

    Поддерживает формы «Иванов Иван Иванович», «ИВАНОВ И.И.», «Ivanov I.I.»,
    «Иванов И.». Инициалы сохраняются в виде «И.».
    """
    text = _SPACES_RE.sub(" ", to_cyrillic_name(full_name).replace("\xa0", " ")).strip(" ,")
    if not text:
        return "Unknown", None, None

    # «ИВАНОВ И.И.» без пробела между инициалами → «ИВАНОВ И. И.».
    text = re.sub(r"([А-ЯЁ])\.(?=[А-ЯЁ]\.?)", r"\1. ", text)
    parts = [p for p in (part.strip(".,") for part in text.split(" ")) if p]
    if not parts:
        return "Unknown", None, None

    # «Петров-Водкин» — двойная фамилия, каждая часть с заглавной.
    surname = "-".join(
        part.capitalize() for part in parts[0].strip(".,").split("-")
    )[:100]
    given: list[str] = []
    for token in parts[1:]:
        token = token.strip(".,")
        if not token:
            continue
        letters = re.findall(r"[А-ЯЁ]", token.upper())
        if letters and re.fullmatch(r"(?:[А-ЯЁ]\.?){1,2}", token.upper()):
            given.extend(letter + "." for letter in letters)
        else:
            given.append(token.capitalize()[:100])
    first = given[0] if given else None
    middle = given[1] if len(given) > 1 else None
    return surname, first, middle


def normalize_person_name(full_name: str) -> tuple[str, str | None, str | None]:
    """Совместимый псевдоним :func:`split_full_name`."""
    return split_full_name(full_name)


def normalize_person_fio(full_name: str) -> str:
    """Возвращает ФИО в виде «Фамилия Имя Отчество» (или «Фамилия И.О.»)."""
    surname, first, middle = split_full_name(full_name)
    parts = [surname]
    if first:
        parts.append(first)
    if middle:
        parts.append(middle)
    return " ".join(parts)


# ─────────────────────────────────────────────────────────────────────
#  Сравнение имён
# ─────────────────────────────────────────────────────────────────────

def _initial(value: str | None) -> str:
    return (value or "").replace(".", "").strip()[:1].upper()


def name_key(full_name: str) -> tuple[str, str, str]:
    """Ключ сопоставления: фамилия + первые буквы имени и отчества."""
    surname, first, middle = split_full_name(full_name)
    return surname.lower(), _initial(first), _initial(middle)


def names_are_same_person(left: str, right: str) -> bool:
    """Сравнивает ФИО с учётом инициалов, регистра и алфавита."""
    left_key = name_key(left)
    right_key = name_key(right)
    if not left_key[0] or not right_key[0]:
        return False
    if left_key[0] != right_key[0]:
        return False
    return left_key[1] == right_key[1] and left_key[2] == right_key[2]
