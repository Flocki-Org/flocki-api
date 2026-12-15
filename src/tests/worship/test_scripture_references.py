import pytest

from src.app.worship.models.songs import normalize_scripture_text, scripture_span, spans_overlap


@pytest.mark.parametrize(("value", "expected"), [
    (" 1   John 2 : 3 – 7 ", ("1 john", "2", 3, 7)),
    ("Song of Solomon 2:4", ("song of solomon", "2", 4, 4)),
    ("John 10", ("john", "10", 1, float("inf"))),
    ("John 10:4-2", None),
    ("John 10:4-", None),
    ("John 10:04", None),
    ("John 10:4:5", None),
    ("John 0", None),
    ("John 10:" + "1" * 5000, None),
    ("word " * 5000 + "1:2", None),
])
def test_scripture_spans_preserve_reading_grammar_and_reject_oversized_inputs(value, expected):
    assert scripture_span(value) == expected


def test_scripture_normalization_and_overlap():
    assert normalize_scripture_text("School of Prayer, John 10 : 3 — 5") == "School of Prayer, John 10:3-5"
    assert spans_overlap(scripture_span("1 John 2:3–7"), scripture_span("1 John 2:7"))
    assert not spans_overlap(scripture_span("1 John 2:3–7"), scripture_span("1 John 2:8"))
