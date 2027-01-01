import json

import pytest

from app.event_data import parse_event_data, read_event_data

DEEP = '{"a":' * 100_000 + "1" + "}" * 100_000


@pytest.mark.parametrize("raw", [None, "", "{}"])
def test_empty_is_an_empty_dict(raw):
    assert parse_event_data(raw) == {}
    assert read_event_data(raw) == {}


def test_a_dict_is_returned():
    raw = '{"ok": true, "n": [1]}'
    assert parse_event_data(raw) == read_event_data(raw) == {"ok": True, "n": [1]}


@pytest.mark.parametrize("raw", ["{broken", "[]", "1", "null", '"x"'])
def test_malformed_and_non_dict(raw):
    assert parse_event_data(raw) is None
    assert read_event_data(raw) == {}


def test_too_deeply_nested():
    with pytest.raises(RecursionError):
        json.loads(DEEP)
    assert parse_event_data(DEEP) is None
    assert read_event_data(DEEP) == {}
