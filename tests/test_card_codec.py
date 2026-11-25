import pytest

from src.bot.card import CallbackError, decode, encode_card, encode_retry
from src.bot.card.codec import DRAFT_ACTIONS


def test_card_roundtrip():
    action = decode(encode_card("ab12cd34", 7, "del", 2))
    assert (action.name, action.arg, action.draft_id, action.version) == ("del", "2", "ab12cd34", 7)


def test_draftless_retry_prefix():
    assert decode(encode_retry("engine")).name == "retry"
    assert decode(encode_retry("orders")).arg == "orders"


@pytest.mark.parametrize(
    "data",
    [
        "",
        "x1:1",
        "c1:ab:1:nope",
        "c1:ab:x:ok",
        "c1:AB!:1:ok",
        "c1:ab:1:edit:1.5",
        "c1:ab:1:del:abc",
        "q1:a:b",
        "s1:1",
        "r1:other",
        "r1:crm",
        "c1:ab",
    ],
)
def test_malformed_callback_is_rejected(data):
    with pytest.raises(CallbackError):
        decode(data)


def test_too_long_is_rejected():
    with pytest.raises(CallbackError):
        encode_card("ab12cd34", 1, "edit", "9" * 80)
    with pytest.raises(CallbackError):
        decode("c1:" + "a" * 70)


def test_every_action_fits():
    for name in DRAFT_ACTIONS:
        assert len(encode_card("ab12cd34", 99999, name, "123456").encode()) <= 64
