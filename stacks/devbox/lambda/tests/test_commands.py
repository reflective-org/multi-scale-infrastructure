from devbox.commands import parse

from conftest import SIZES


def p(text):
    return parse(text, SIZES, "a100")


def test_help_and_empty():
    assert p("").name == "help"
    assert p("help").name == "help"


def test_up_default_and_sizes():
    assert p("up").size == "a100"
    assert p("up small").size == "small"
    assert p("UP H100").size == "h100"
    assert p("up huge").name == "error"


def test_up_block():
    c = p("up block cr-0123456789abcdef0")
    assert (c.name, c.reservation_id) == ("up", "cr-0123456789abcdef0")
    assert p("up block").name == "error"
    assert p("up block not-a-reservation").name == "error"


def test_down_and_mentions():
    assert p("down").name == "down"
    assert p("down <@UBOB|bob>").target_slack_id == "UBOB"
    assert p("down <@UBOB>").target_slack_id == "UBOB"
    assert p("down @bob").name == "error"  # unescaped mention: can't resolve the user


def test_status():
    assert p("status").name == "status"
    assert p("status all").name == "status_all"
    assert p("status everyone").name == "error"


def test_unknown_verb():
    c = p("launch")
    assert c.name == "error" and "/gpu up" in c.error


def test_round_trip():
    c = p("up block cr-0123456789abcdef0")
    assert type(c).from_dict(c.to_dict()) == c
