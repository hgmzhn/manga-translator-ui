import asyncio

import _bootstrap  # noqa: F401

import numpy as np
import pytest

from manga_translator.manga_translator import (
    MangaTranslator,
    _detect_region_keep_language,
    _keep_language_matches,
)
from manga_translator.translators.common import (
    KEEP_LANGUAGE_SCRIPT_FAMILIES,
    KEEP_LANGUAGES,
)
from manga_translator.utils.generic import clean_text_for_langid
from manga_translator.utils.textblock import TextBlock


def test_keep_language_script_family_table_matches_keep_languages():
    assert set(KEEP_LANGUAGE_SCRIPT_FAMILIES.keys()) == set(KEEP_LANGUAGES.keys())
    for code, families in KEEP_LANGUAGE_SCRIPT_FAMILIES.items():
        assert families, f"{code} must map to at least one script family"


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
        # ALL-CAPS Spanish and other Latin/Cyrillic comic bubbles
        ("¡MALDITO PERVERTIDO!!", "ESP", True),
        ("MALDITO PERVERTIDO!!", "ESP", True),
        ("¿QUÉ ESTÁS HACIENDO?", "ESP", True),
        ("¿QUE ESTAS HACIENDO?", "ESP", True),
        ("ES SOLO PARA EL TRATAMIENTO...", "ESP", True),
        ("NO PUEDE SER...", "ESP", True),
        ("iimaldito PERVERTIDO!!", "ESP", True),
        ("miespaldat-T iCPOR QUE ME HIZO UNA LLAVEDE JUDO DE REPENTE?!", "ESP", True),
        ("ATTENDS !", "FRA", True),
        ("WARTE!", "DEU", True),
        ("ASPETTA!", "ITA", True),
        ("NÃO PODE SER!", "PTB", True),
        ("СТОЙ!", "RUS", True),
        ("ЧЁРТ!", "RUS", True),
        ("ПРИВІТ!", "UKR", True),
        ("мʼясо", "UKR", True),
        ("ЗДРАВО!", "SRP", True),
        ("ZDRAVO!", "SRP", True),
        ("ЗДРАВО!", "CNR", True),
        ("ZDRAVO!", "CNR", True),
        ("こんにちは", "SRP", False),
        # Cross-script SFX filtered out for Latin targets
        ("쾅!", "ESP", False),
        ("두근두근", "ESP", False),
        ("ドキッ", "ESP", False),
        ("最高", "ESP", False),
        ("СТОЙ!", "ESP", False),
        ("Hello こんにちは", "ESP", False),
        # Embedded Latin acronyms inside non-Latin comic bubbles
        ("HPが100回復", "JPN", True),
        ("HPが100回復", "ENG", False),
        ("VIP会员", "CHS", True),
        ("VIP会员", "ENG", False),
        ("BOSS战", "CHS", True),
        ("BOSS战", "ENG", False),
        ("GAME OVER 終了", "JPN", True),
        ("GAME OVER 終了", "ENG", False),
        ("ID 확인!", "KOR", True),
        ("ID 확인!", "ENG", False),
        ("OK, привет!", "RUS", True),
        ("OK, привет!", "ENG", False),
        ("OK, да", "RUS", True),
        ("OK, да", "ENG", False),
        # Long Latin/Cyrillic sentences resilient to a single stray OCR or Greek glyph
        ("WAIT A SECOND 一 WHAT ARE YOU DOING?!", "ENG", True),
        ("WAIT A SECOND 一 WHAT ARE YOU DOING?!", "CHS", False),
        ("¿CREES QUE NO PUEDO TENER SEXO? し", "ESP", True),
        ("¿CREES QUE NO PUEDO TENER SEXO? し", "JPN", False),
        ("PROJECT α", "ENG", True),
        ("Ω-LEVEL THREAT", "ENG", True),
        ("PROYECTO α ACTIVADO", "ESP", True),
        ("Привет, как дела? 一", "RUS", True),
        ("Привет, как дела? 一", "CHS", False),
        # Bopomofo, Korean compatibility jamo, halfwidth katakana, NFD marks
        ("ㄎㄎ", "CHT", True),
        ("ㄎㄎ", "CHS", True),
        ("ㄎㄎ", "JPN", False),
        ("喂ㄎㄎ", "CHT", True),
        ("喂ㄎㄎ", "JPN", False),
        ("ㅋㅋㅋ", "KOR", True),
        ("ｱｲｳｴｵ", "JPN", True),
        ("Cafe\u0301", "ESP", True),
        ("don\u02bct", "ENG", True),
        ("人々", "JPN", True),
        ("人々", "CHS", True),
        ("ーーー", "JPN", False),
        ("\u0301", "ESP", False),
        ("αβγ", "ENG", False),
    ],
)
def test_keep_lang_filter_handles_special_symbols_and_emoji(text, keep_lang, expected):
    detected = _detect_region_keep_language(text, keep_lang=keep_lang)
    assert _keep_language_matches(detected, keep_lang) is expected


def test_clean_text_for_langid_and_textblock_source_lang():
    assert clean_text_for_langid("Ahh～ So good～ ❤️") == "Ahh So good"
    assert clean_text_for_langid("ゲーム❤️") == "ゲーム"
    assert clean_text_for_langid("12345 ❤️") == ""
    assert clean_text_for_langid("¿QUÉ ESTÁS HACIENDO?") == "qué estás haciendo"
    assert clean_text_for_langid("NO PUEDO CREER QUE ESTO ESTÉ PASANDo") == "no puedo creer que esto esté pasando"
    assert (
        clean_text_for_langid("miespaldat-T iCPOR QUE ME HIZO UNA LLAVEDE JUDO DE REPENTE?!")
        == "miespaldat-t icpor que me hizo una llavede judo de repente"
    )
    assert clean_text_for_langid("iimaldito PERVERTIDO!!") == "iimaldito pervertido"
    assert clean_text_for_langid("McDonald is open") == "McDonald is open"
    assert clean_text_for_langid("iPhone is great") == "iPhone is great"

    for text, expected_iso in [
        ("I love you ❤️", "en"),
        ("Ahh～ So good～ ❤️", "en"),
        ("Ahh〜 So good〜", "en"),
        ("Привет ❤️", "ru"),
        ("こんにちは❤️", "ja"),
        ("ES SOLO PARA EL TRATAMIENTO...", "es"),
        ("¿QUÉ ESTÁS HACIENDO?", "es"),
        ("NO PUEDO CREER QUE ESTO ESTÉ PASANDo", "es"),
        ("miespaldat-T iCPOR QUE ME HIZO UNA LLAVEDE JUDO DE REPENTE?!", "es"),
        ("СТОЙ! ЧТО ТЫ ДЕЛАЕШЬ?!", "ru"),
    ]:
        tb = TextBlock(
            lines=np.array([[[0, 0], [10, 0], [10, 10], [0, 10]]]),
            texts=[text],
        )
        assert tb.source_lang == expected_iso


def test_check_target_language_ratio_handles_all_caps_and_mixed_case():
    translator = object.__new__(MangaTranslator)

    def make_regions(texts):
        regions = []
        for text in texts:
            tb = TextBlock(
                lines=np.array([[[0, 0], [10, 0], [10, 10], [0, 10]]]),
                texts=[text],
            )
            tb.translation = text
            regions.append(tb)
        return regions

    esp_regions = make_regions([
        "¡MALDITO PERVERTIDO!!",
        "ES SOLO PARA EL TRATAMIENTO...",
        "¿QUÉ ESTÁS HACIENDO?",
        "NO PUEDE SER...",
        "¡NO TE MUEVAS!",
        "¡ESPERA!",
        "LO SIENTO",
        "GRACIAS",
        "POR FAVOR, PARA",
        "YA BASTA",
        "¿EN SERIO NO TIENES NI IDEA?",
        "Mmm...",
    ])
    fra_regions = make_regions([
        "ATTENDS UNE SECONDE",
        "NE BOUGE PAS",
        "QU'EST-CE QUE TU FAIS",
        "JE NE PEUX PAS Y CROIRE",
        "LAISSE-MOI TRANQUILLE",
        "C'EST IMPOSSIBLE",
        "JE DOIS PARTIR MAINTENANT",
        "NE DIS PAS DE BÊTISES",
        "ÉCOUTE-MOI BIEN",
        "ARRÊTE TOUT DE SUITE",
        "POURQUOI TU ME REGARDES",
        "Mmm...",
    ])
    rus_regions = make_regions([
        "ПОДОЖДИ СЕКУНДУ",
        "НЕ ДВИГАЙСЯ",
        "ЧТО ТЫ ДЕЛАЕШЬ",
        "Я НЕ МОГУ В ЭТО ПОВЕРИТЬ",
        "ОСТАВЬ МЕНЯ В ПОКОЕ",
        "ЭТО НЕВОЗМОЖНО",
        "МНЕ НУЖНО ИДТИ СЕЙЧАС",
        "НЕ ГОВОРИ ГЛУПОСТЕЙ",
        "ПОСЛУШАЙ МЕНЯ ВНИМАТЕЛЬНО",
        "ОСТАНОВИСЬ НЕМЕДЛЕННО",
        "ПОЧЕМУ ТЫ ТАК СМОТРИШЬ",
        "Ммм...",
    ])
    eng_regions = make_regions([
        "WAIT A SECOND!",
        "WHAT ARE YOU DOING?",
        "NO WAY!",
        "STOP IT!",
        "I AM SORRY",
        "THANK YOU",
        "LET ME GO!",
        "DON'T MOVE!",
        "ARE YOU SERIOUS?",
        "IT'S FINE",
        "PLEASE STOP",
        "Mmm...",
    ])

    assert asyncio.run(translator._check_target_language_ratio(esp_regions, "ESP")) is True
    assert asyncio.run(translator._check_target_language_ratio(fra_regions, "FRA")) is True
    assert asyncio.run(translator._check_target_language_ratio(rus_regions, "RUS")) is True
    assert asyncio.run(translator._check_target_language_ratio(eng_regions, "ENG")) is True
