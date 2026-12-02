"""Page selection for the parse service (stdlib-only).

Run:  python3 tests/test_pages.py   (from parse/)
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from parse_server import select_pages  # noqa: E402


def _raises(spec, count, limit=50):
    try:
        select_pages(spec, count, limit)
    except ValueError:
        return True
    return False


def test_all_pages_by_default():
    assert select_pages("", 3, 50) == [0, 1, 2]


def test_ranges_and_singles_are_one_based():
    assert select_pages("1-3, 7", 10, 50) == [0, 1, 2, 6]


def test_open_ended_range_and_dedup():
    assert select_pages("2, 4-, 2", 6, 50) == [1, 3, 4, 5]


def test_out_of_range_or_garbage_rejected():
    assert _raises("0", 5)
    assert _raises("6", 5)
    assert _raises("3-1", 5)
    assert _raises("a", 5)


def test_limit_caps_page_count():
    assert _raises("", 51, 50)
    assert select_pages("1-50", 51, 50) == list(range(50))


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
