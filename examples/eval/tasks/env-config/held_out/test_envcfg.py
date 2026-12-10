import pytest

from envcfg import load


def test_a_quoted_hash_is_not_a_comment():
    text = "URL=\"http://x/#frag\" # the page\nPASS='a #b'\n"
    assert load(text) == {"URL": "http://x/#frag", "PASS": "a #b"}


def test_a_quoted_value_keeps_its_spaces():
    assert load('NAME="  padded  "  # note') == {"NAME": "  padded  "}


def test_boolean_words():
    types = dict.fromkeys("ABCD", "bool")
    assert load("A=false\nB=Yes\nC=0\nD=ON", types) == {"A": False, "B": True, "C": False, "D": True}


def test_an_unknown_boolean_is_rejected():
    with pytest.raises(ValueError):
        load("A=maybe", {"A": "bool"})


def test_a_line_without_equals_names_its_line():
    with pytest.raises(ValueError, match="line 3"):
        load("A=1\n\nB")


def test_comments_blank_lines_and_overrides():
    text = "# header\n\nA = 1 # one\nA=2\nN=7\n"
    assert load(text, {"N": "int"}) == {"A": "2", "N": 7}
