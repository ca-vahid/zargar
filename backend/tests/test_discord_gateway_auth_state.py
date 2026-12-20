"""2026-12-18: Discord refused the login (close 4004) all day while the liveness
status kept saying "connected" - a leaked liveness writer per reconnect."""
from zargar.tools.discord_gateway import is_auth_failure


class _Close:
    def __init__(self, code):
        self.code = code


class _ConnClosed(Exception):
    def __init__(self, code, text):
        super().__init__(text)
        self.rcvd = _Close(code)


def test_4004_is_an_auth_failure():
    exc = _ConnClosed(4004, "received 4004 (private use) Authentication failed.; then sent 4004 (private use) Authentication failed.")
    assert is_auth_failure(exc)


def test_text_only_4004_is_an_auth_failure():
    assert is_auth_failure(RuntimeError("received 4004 (private use) Authentication failed."))


def test_ordinary_disconnects_are_not():
    assert not is_auth_failure(RuntimeError("server asked to reconnect (op 7)"))
    assert not is_auth_failure(_ConnClosed(1006, "received 1006 abnormal closure"))
    assert not is_auth_failure(_ConnClosed(4000, "received 4000 unknown error"))
