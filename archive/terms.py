"""General retrieval normalization, with no question/source-specific rules.

Russian suffix rules follow https://snowballstem.org/algorithms/russian/stemmer.html.
Latin-to-Cyrillic expansion is a deterministic candidate heuristic, not translation.
"""

import re
import unicodedata
from functools import lru_cache

VOWELS = frozenset("аеиоуыэюя")
STOP = frozenset(
    [
        "а",
        "без",
        "бы",
        "был",
        "была",
        "были",
        "было",
        "в",
        "вам",
        "вас",
        "ваш",
        "во",
        "все",
        "всего",
        "всех",
        "вы",
        "где",
        "да",
        "для",
        "до",
        "его",
        "ее",
        "если",
        "есть",
        "же",
        "за",
        "зачем",
        "и",
        "из",
        "или",
        "им",
        "их",
        "к",
        "как",
        "какая",
        "какие",
        "какой",
        "когда",
        "кто",
        "ли",
        "мы",
        "на",
        "нам",
        "нас",
        "не",
        "него",
        "нее",
        "нет",
        "ни",
        "но",
        "ну",
        "о",
        "об",
        "он",
        "она",
        "они",
        "оно",
        "от",
        "по",
        "под",
        "после",
        "почему",
        "при",
        "про",
        "с",
        "со",
        "так",
        "там",
        "то",
        "того",
        "тоже",
        "только",
        "тут",
        "у",
        "уже",
        "чем",
        "что",
        "чтобы",
        "это",
        "этой",
        "этот",
        "эту",
        "я",
        "how",
        "what",
        "where",
        "why",
        "which",
        "when",
        "the",
        "and",
        "or",
        "for",
        "a",
        "an",
        "of",
        "to",
        "in",
        "is",
        "are",
    ]
)


def endings(words, conditional=False):
    return [(w, conditional) for w in words.split()]


PG = endings("в вши вшись", True) + endings("ив ивши ившись ыв ывши ывшись")
ADJECTIVE = endings(
    "ее ие ые ое ими ыми ей ий ый ой ем им ым ом его ого ему ому их ых ую юю ая яя ою ею"
)
PARTICIPLE = endings("ем нн вш ющ щ", True) + endings("ивш ывш ующ")
VERB = endings("ла на ете йте ли й л ем н ло но ет ют ны ть ешь нно", True) + endings(
    "ила ыла ена ейте уйте ите или ыли ей уй ил ыл им ым ен ило ыло ено ят ует уют ит ыт ены ить ыть ишь ую ю"
)
NOUN = endings(
    "а ев ов ие ье е иями ями ами еи ии и ией ей ой ий й иям ям ием ем ам ом о у ах иях ях ы ь ию ью ю ия ья я"
)


def cut(word, suffixes, region):
    for suffix, conditional in sorted(suffixes, key=lambda s: -len(s[0])):
        start = len(word) - len(suffix)
        if start >= region and word.endswith(suffix):
            if conditional and (start <= region or word[start - 1] not in "ая"):
                return word, False
            return word[:start], True
    return word, False


@lru_cache(maxsize=60000)
def russian_stem(word):
    word = word.casefold().replace("ё", "е")
    rv = next((i + 1 for i, c in enumerate(word) if c in VOWELS), len(word))

    def next_region(start):
        return next(
            (
                i + 1
                for i in range(start + 1, len(word))
                if word[i - 1] in VOWELS and word[i] not in VOWELS
            ),
            len(word),
        )

    r2 = next_region(next_region(0))
    result, removed = cut(word, PG, rv)
    if not removed:
        result, _ = cut(result, endings("ся сь"), rv)
        result, adjective = cut(result, ADJECTIVE, rv)
        if adjective:
            result, _ = cut(result, PARTICIPLE, rv)
        else:
            result, verb = cut(result, VERB, rv)
            if not verb:
                result, _ = cut(result, NOUN, rv)
    result, _ = cut(result, endings("и"), rv)
    result, _ = cut(result, endings("ость ост"), r2)
    if result.endswith("нн") and len(result) - 2 >= rv:
        result = result[:-1]
    else:
        result, removed = cut(result, endings("ейше ейш"), rv)
        if removed and result.endswith("нн") and len(result) - 2 >= rv:
            result = result[:-1]
        elif not removed:
            result, _ = cut(result, endings("ь"), rv)
    return result


LATIN = dict(
    zip(
        "abcdefghijklmnopqrstuvwxyz",
        [
            "а",
            "б",
            "к",
            "д",
            "е",
            "ф",
            "г",
            "х",
            "и",
            "дж",
            "к",
            "л",
            "м",
            "н",
            "о",
            "п",
            "к",
            "р",
            "с",
            "т",
            "у",
            "в",
            "в",
            "кс",
            "и",
            "з",
        ],
    )
)
DIGRAPHS = {
    "shch": "щ",
    "sch": "щ",
    "ch": "ч",
    "sh": "ш",
    "ph": "ф",
    "th": "т",
    "ck": "к",
    "ya": "я",
    "yu": "ю",
    "yo": "е",
    "ee": "и",
    "oo": "у",
}


@lru_cache(maxsize=60000)
def transliterate(word):
    result, i = [], 0
    while i < len(word):
        matched = False
        for group, value in DIGRAPHS.items():
            if word.startswith(group, i):
                result.append(value)
                i += len(group)
                matched = True
                break
        if matched:
            continue
        letter = word[i]
        if letter == "c" and i + 1 < len(word) and word[i + 1] in "eiy":
            result.append("с")
        else:
            result.append(LATIN.get(letter, letter))
        i += 1
    return "".join(result)


# Keep source offsets when case folding expands a letter (ß) or NFKC
# converts full-width digits. Source runs can include letters outside the
# two indexed alphabets so a cut never creates artificial subwords.
NUMBER = r"\d+(?:[.,，．]\d+)?"
SOURCE_TOKEN = re.compile(r"[^\W\d_]+|" + NUMBER)
TOKEN = re.compile(r"[a-zа-я]+|" + NUMBER, re.ASCII)


def crossing_token(text, start, boundary):
    """Find a token crossing boundary, including cuts on either side of a decimal point."""
    if boundary <= start or boundary >= len(text):
        return None
    if text[boundary - 1].isspace() or text[boundary].isspace():
        return None
    # Look two characters ahead to distinguish punctuation from a decimal separator.
    for token in SOURCE_TOKEN.finditer(text, start, boundary + 2):
        if token.start() < boundary < token.end():
            return token
    return None


def normalized_terms(text):
    text = unicodedata.normalize("NFKC", text).casefold().replace("ё", "е")
    result = []
    for word in TOKEN.findall(text):
        if word in STOP:
            continue
        if word[0].isdigit():
            result.append("number:" + word.replace(",", "."))
            continue
        if re.fullmatch(r"[a-z]+", word):
            # Keep technical names such as AgentsMD distinct from ordinary speech.
            result.append("literal:" + word)
        canonical = russian_stem(transliterate(word))
        if canonical:
            result.append("stem:" + canonical)
            if len(canonical) > 5:
                result.append("prefix:" + canonical[:5])
    return result


def passage_terms(text):
    """Count each term once, retaining original spellings for Latin queries."""
    return list(dict.fromkeys(normalized_terms(text)))
