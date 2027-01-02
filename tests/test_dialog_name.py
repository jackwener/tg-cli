from telethon.tl.types import User

from tg_cli.client import _dialog_name


def test_deleted_user_has_distinct_safe_label():
    user = User(id=42, deleted=True, phone="private")
    assert _dialog_name(user) == "Deleted Account (42)"
    assert _dialog_name(User(id=43, deleted=True)) != _dialog_name(user)


def test_nameless_user_never_exposes_entity_repr():
    assert _dialog_name(User(id=42, phone="private")) == "42"
    assert _dialog_name(User(id=42, username="alias")) == "alias"
    assert _dialog_name(User(id=42, first_name="Alice")) == "Alice"
