import json

from manga_translator.translators.common import parse_hq_response


def test_parse_hq_response_handles_single_item_json_shapes():
    assert parse_hq_response('{"id": 1, "translation": "下集待续"}') == (["下集待续"], [])
    assert parse_hq_response('{"translation": "下集待续"}') == (["下集待续"], [])
    assert parse_hq_response('{"translations": {"id": 1, "translation": "下集待续"}}') == (
        ["下集待续"],
        [],
    )
    assert parse_hq_response('{"translations": "下集待续"}') == (["下集待续"], [])
    assert parse_hq_response('{"t": {"id": 1, "text": "下集待续"}}') == (["下集待续"], [])

    payload = json.dumps(
        {
            "id": 1,
            "translation": "下集待续",
            "new_terms": [{"original": "A", "translation": "甲"}],
        },
        ensure_ascii=False,
    )
    assert parse_hq_response(payload) == (
        ["下集待续"],
        [{"original": "A", "translation": "甲"}],
    )


def test_parse_hq_response_handles_indexed_maps_in_numeric_order():
    assert parse_hq_response('{"translations": {"10": "第十句", "2": "第二句", "1": "第一句"}}') == (
        ["第一句", "第二句", "第十句"],
        [],
    )
    assert parse_hq_response('{"2": "第二句", "1": "第一句"}') == (["第一句", "第二句"], [])


def test_parse_hq_response_empty_translation_does_not_leak_id():
    assert parse_hq_response('{"translations": [{"id": 1, "translation": ""}]}') == ([""], [])
    assert parse_hq_response('{"translations": [{"id": 1, "translation": null}]}') == ([""], [])
    assert parse_hq_response('{"translations": [{}]}') == ([], [])


def test_parse_hq_response_does_not_fabricate_from_empty_or_error_objects():
    assert parse_hq_response('{"translations": []}') == ([], [])
    assert parse_hq_response('{"error": "rate limit"}') == ([], [])
    assert parse_hq_response('{"status": "ok"}') == ([], [])


def test_parse_hq_response_empty_translations_with_new_terms_does_not_leak_glossary():
    raw = json.dumps(
        {
            "translations": [],
            "new_terms": [{"original": "Foo", "translation": "福"}],
        },
        ensure_ascii=False,
    )
    translations, terms = parse_hq_response(raw)
    assert translations == []
    assert terms == [{"original": "Foo", "translation": "福"}]


def test_parse_hq_response_truncated_json_rescued_by_regex():
    raw = '{"translations": [{"id": 1, "translation": "被截断的译文"'
    translations, terms = parse_hq_response(raw)
    assert translations == ["被截断的译文"]
    assert terms == []
