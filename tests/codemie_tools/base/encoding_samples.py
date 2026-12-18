# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Sample builders for the encoding tests of ``FileObject.to_string_content``.

Each builder returns ``(original_text, encoded_bytes)``. The text is deterministic.
The prose is varied on purpose, so a statistical detector has enough data.
"""

ONE_MIB = 1024 * 1024

_RUSSIAN_SENTENCES = [
    "Съешь же ещё этих мягких французских булок, да выпей чаю.",
    "Быстрая коричневая лиса перепрыгивает через ленивую собаку возле старого дома.",
    "Москва — столица России, крупнейший город страны и важный культурный центр.",
    "Инженеры проверяют надёжность системы перед выпуском новой версии продукта.",
    "Зимой над озером стоит густой туман, а лёд трещит от мороза до самого утра.",
    "Преподаватель объяснил студентам, как работает алгоритм поиска по тексту.",
    "В библиотеке тихо: читатели листают книги, а за окном шумит осенний дождь.",
    "Мы договорились встретиться в субботу у входа в парк, если погода позволит.",
    "Документ содержит подробное описание архитектуры и список известных ограничений.",
    "Чашка горячего чая с лимоном помогает согреться после долгой прогулки.",
]

_FRENCH_SENTENCES = [
    "Le vieil homme préfère écouter la radio près de la fenêtre, après le déjeuner.",
    "À Paris, les étudiants révisent leurs leçons dans les cafés du quartier latin.",
    "Où irons-nous cet été ? Peut-être dans les Alpes, ou sur la côte méditerranéenne.",
    "L'équipe a été très déçue : le projet, déjà en retard, dépasse le budget prévu.",
    "Elle a ouvert la porte, puis s'est écriée qu'il était déjà très tard pour sortir.",
    "Les ingénieurs vérifient la fiabilité du système avant la publication finale.",
    "Ce théâtre, construit au dix-huitième siècle, accueille encore des concerts célèbres.",
    "Nous mangeons des crêpes, du fromage et des fruits frais à la fin de la journée.",
    "Le garçon a répondu qu'il n'avait jamais entendu une histoire aussi étrange.",
    "Une brève lumière éclaire la rivière, et les canards regagnent tranquillement la rive.",
]

_ENGLISH_SENTENCES = [
    "The quick brown fox jumps over the lazy dog near the old farmhouse.",
    "Engineers check the reliability of the system before the final release.",
    "A short summary of the meeting is attached to this message for reference.",
    "The library is quiet today, and the readers turn the pages without a sound.",
    "Please review the document and send your comments before the end of the week.",
    "Winter fog covers the lake, and the ice cracks until the early morning.",
]


def _prose(sentences: list[str], min_chars: int) -> str:
    """Join sentences in a shifting order until the text has at least ``min_chars``."""
    parts: list[str] = []
    total = 0
    index = 0
    step = 0
    while total < min_chars:
        sentence = sentences[index % len(sentences)]
        parts.append(sentence)
        total += len(sentence) + 1
        step += 1
        # A growing stride changes the order, so the text does not repeat in short cycles.
        index += 1 + (step // len(sentences)) % 3
    return " ".join(parts)


def russian_text(min_chars: int = 6000) -> str:
    return _prose(_RUSSIAN_SENTENCES, min_chars)


def french_text(min_chars: int = 6000) -> str:
    return _prose(_FRENCH_SENTENCES, min_chars)


def english_text(min_chars: int = 6000) -> str:
    return _prose(_ENGLISH_SENTENCES, min_chars)


# --- Fixtures with a BOM or a plain single-byte or UTF-8 encoding --------------------------


def utf8_russian() -> tuple[str, bytes]:
    text = russian_text()
    return text, text.encode("utf-8")


def utf8_french() -> tuple[str, bytes]:
    text = french_text()
    return text, text.encode("utf-8")


def utf8_bom_russian() -> tuple[str, bytes]:
    text = russian_text()
    return text, b"\xef\xbb\xbf" + text.encode("utf-8")


def utf16_le_bom_russian() -> tuple[str, bytes]:
    text = russian_text()
    return text, b"\xff\xfe" + text.encode("utf-16-le")


def utf16_be_bom_russian() -> tuple[str, bytes]:
    text = russian_text()
    return text, b"\xfe\xff" + text.encode("utf-16-be")


def windows_1251_russian() -> tuple[str, bytes]:
    text = russian_text()
    return text, text.encode("windows-1251")


def latin_1_french() -> tuple[str, bytes]:
    text = french_text()
    return text, text.encode("latin-1")


# --- BOM-less UTF-16 ------------------------------------------------------------------------


def utf16_le_ascii() -> tuple[str, bytes]:
    text = english_text()
    return text, text.encode("utf-16-le")


def utf16_be_ascii() -> tuple[str, bytes]:
    text = english_text()
    return text, text.encode("utf-16-be")


def utf16_le_latin1_range() -> tuple[str, bytes]:
    text = french_text()
    return text, text.encode("utf-16-le")


def utf16_be_latin1_range() -> tuple[str, bytes]:
    text = french_text()
    return text, text.encode("utf-16-be")


def utf16_le_cyrillic() -> tuple[str, bytes]:
    text = russian_text()
    return text, text.encode("utf-16-le")


def utf16_be_cyrillic() -> tuple[str, bytes]:
    text = russian_text()
    return text, text.encode("utf-16-be")


# --- Fixtures over 1 MiB --------------------------------------------------------------------


def utf8_russian_with_one_nul_over_1mib() -> tuple[str, bytes]:
    """Valid UTF-8 prose, a bit over 1 MiB, with one NUL character in the middle."""
    block = russian_text(8000)
    repeats = ONE_MIB // len(block.encode("utf-8")) + 2
    half = block * (repeats // 2 + 1)
    text = half + "\x00" + half
    data = text.encode("utf-8")
    assert len(data) > ONE_MIB
    return text, data


def ascii_over_1mib_then_windows_1251() -> tuple[str, bytes]:
    """More than 1 MiB of ASCII, then Windows-1251 Russian prose."""
    ascii_block = english_text(4000) + "\n"
    ascii_part = ascii_block * (ONE_MIB // len(ascii_block) + 2)
    text = ascii_part + russian_text()
    data = text.encode("windows-1251")
    assert len(ascii_part) > ONE_MIB
    return text, data


def sparse_early_accents_then_ascii_then_dense_windows_1251() -> tuple[str, bytes]:
    """A few Cyrillic words early, more than 1 MiB of ASCII, then dense Windows-1251 prose.

    In Windows-1251 the early Cyrillic bytes sit in the same 0xC0-0xFF range as the Latin-1
    accented letters. A detector that sees only the sparse head and the ASCII may pick a
    Western single-byte encoding for the whole buffer.
    """
    ascii_block = english_text(4000) + "\n"
    ascii_part = ascii_block * (ONE_MIB // len(ascii_block) + 2)
    head = "Привет, мир! Это тест. " + ascii_part[:300]
    text = head + ascii_part[300:] + russian_text()
    data = text.encode("windows-1251")
    assert len(ascii_part) > ONE_MIB
    return text, data


def windows_1251_russian_large(target_bytes: int = 24 * ONE_MIB) -> tuple[str, bytes]:
    """Dense Windows-1251 Russian prose of about ``target_bytes`` (one byte per character)."""
    block = russian_text(8000) + " "
    text = block * (target_bytes // len(block) + 1)
    data = text.encode("windows-1251")
    assert len(data) >= target_bytes
    return text, data


def utf32_le_bom_russian() -> tuple[str, bytes]:
    text = russian_text()
    return text, b"\xff\xfe\x00\x00" + text.encode("utf-32-le")


def utf32_be_bom_russian() -> tuple[str, bytes]:
    text = russian_text()
    return text, b"\x00\x00\xfe\xff" + text.encode("utf-32-be")


def _lone_e9_then_ascii_then(text_after: str, codec: str) -> tuple[str, bytes]:
    """A lone 0xE9 byte, more than 1 MiB of ASCII, then prose in ``codec``. The sparse opening is the same for both codecs."""
    ascii_block = english_text(4000) + "\n"
    ascii_part = ascii_block * (ONE_MIB // len(ascii_block) + 2)
    head = "й" if codec == "windows-1251" else "é"
    text = head + ascii_part + text_after
    return text, text.encode(codec)


def lone_e9_then_ascii_then_windows_1251() -> tuple[str, bytes]:
    return _lone_e9_then_ascii_then(russian_text(), "windows-1251")


def lone_e9_then_ascii_then_latin_1() -> tuple[str, bytes]:
    return _lone_e9_then_ascii_then(french_text(), "latin-1")


def iso_2022_jp_japanese() -> tuple[str, bytes]:
    """Japanese CSV text in ISO-2022-JP: every byte is ASCII, the kanji sit behind ESC $ B escapes."""
    rows = ["city,population"] + [f"東京都{i},{i * 1000}\n大阪府{i},{i * 700}" for i in range(1, 60)]
    text = "\n".join(rows)
    return text, text.encode("iso2022_jp")
