import _bootstrap  # noqa: F401

import numpy as np
import pytest

from manga_translator.manga_translator import (
    _detect_region_keep_language,
    _keep_language_matches,
)
from manga_translator.utils.generic import clean_text_for_langid
from manga_translator.utils.textblock import TextBlock


@pytest.mark.parametrize(
    ("text", "keep_lang", "expected"),
    [
        # English mixed with emojis, hearts, music notes, wave dashes, fullwidth tildes, CJK quotes
        ("Ahh~ So good~ ❤️", "ENG", True),
        ("Ahh～ So good～ ❤️", "ENG", True),
        ("Ahh〜 So good〜", "ENG", True),
        ("Ahhー So goodー", "ENG", True),
        ("Mmm〜 Yes〜 More〜", "ENG", True),
        ("Ohhh~~~ ❤️", "ENG", True),
        ("I love you ❤️", "ENG", True),
        ("Wait~ Wait~ Wait~ ❤️", "ENG", True),
        ("No way!! ♡", "ENG", True),
        ("Good morning ♪", "ENG", True),
        ("Yummy～♡", "ENG", True),
        ("Don't stop~!! 💦✨", "ENG", True),
        ("Hey! 「STOP」!!", "ENG", True),
        ("100% yours ❤️", "ENG", True),
        ("1️⃣ First time ❤️", "ENG", True),
        ("Ah... ❤️", "ENG", True),
        ("Café ❤️", "ENG", True),
        # Non-English scripts must still be filtered out when keep_lang=ENG
        ("こんにちは❤️", "ENG", False),
        ("最高❤️", "ENG", False),
        ("你好❤️", "ENG", False),
        ("사랑해❤️", "ENG", False),
        ("Привет ❤️", "ENG", False),
        ("Hello こんにちは", "ENG", False),
        # Pure symbols, punctuation, or digits without letters must not match ENG
        ("❤️", "ENG", False),
        ("~~~", "ENG", False),
        ("！！", "ENG", False),
        ("12345", "ENG", False),
        # Japanese / Chinese / Korean with emoji variation selector (U+FE0F)
        ("最高❤️", "JPN", True),
        ("最高❤️", "CHS", True),
        ("最高❤️", "CHT", True),
        ("こんにちは❤️", "JPN", True),
        ("ふっー", "JPN", True),
        ("ゲーム❤️", "JPN", True),
        ("你好❤️", "CHS", True),
        ("사랑해❤️", "KOR", True),
        ("OK! ❤️", "JPN", False),
        # Other Latin and non-Latin languages with emoji
        ("Hola ¡amigo! ¿Cómo estás? ❤️", "ESP", True),
        ("Guten Morgen, wie geht es dir? ❤️", "DEU", True),
        ("Tôi yêu bạn ❤️", "VIN", True),
        ("Привет ❤️", "RUS", True),
        ("สวัสดีครับ ❤️", "THA", True),
        ("مرحبا بك ❤️", "ARA", True),
        ("می‌خواهم ❤️", "PER", True),
    ],
)
def test_keep_lang_filter_handles_special_symbols_and_emoji(text, keep_lang, expected):
    detected = _detect_region_keep_language(text, keep_lang=keep_lang)
    assert _keep_language_matches(detected, keep_lang) is expected


def test_clean_text_for_langid_and_textblock_source_lang():
    assert clean_text_for_langid("Ahh～ So good～ ❤️") == "Ahh So good"
    assert clean_text_for_langid("ゲーム❤️") == "ゲーム"
    assert clean_text_for_langid("12345 ❤️") == ""

    for text, expected_iso in [
        ("I love you ❤️", "en"),
        ("Ahh～ So good～ ❤️", "en"),
        ("Ahh〜 So good〜", "en"),
        ("Привет ❤️", "ru"),
        ("こんにちは❤️", "ja"),
    ]:
        tb = TextBlock(
            lines=np.array([[[0, 0], [10, 0], [10, 10], [0, 10]]]),
            texts=[text],
        )
        assert tb.source_lang == expected_iso
