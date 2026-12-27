"""A room starts only when Azure plainly says that it has no cloud identity."""
import httpx
import pytest

from sparrow.workshop import room


@pytest.fixture
def azure(monkeypatch):
    monkeypatch.setenv("IDENTITY_ENDPOINT", "http://100.64.100.2/msi/token")
    monkeypatch.setenv("IDENTITY_HEADER", "h")
    monkeypatch.setattr(room.os, "getuid", lambda: 0, raising=False)
    monkeypatch.setattr(room.time, "sleep", lambda s: None)

    def says(*answers):
        left = list(answers)

        def get(url, **k):
            assert k["headers"] == {"X-IDENTITY-HEADER": "h"}
            a = left.pop(0) if len(left) > 1 else left[0]
            if isinstance(a, Exception):
                raise a
            return httpx.Response(a, json={"access_token": "t"} if a == 200 else {})
        monkeypatch.setattr(room.httpx, "get", get)
    return says


@pytest.mark.parametrize("answers", [(401,), (403,), (httpx.ConnectError("not yet"), 401)])
def test_starts_when_azure_says_there_is_none(azure, answers):
    azure(*answers)
    room.refuse_if_unsafe()


# 400 is what a container with several identities answers.
@pytest.mark.parametrize("answer", [200, 400, 404, 500, httpx.ConnectError("silent")])
def test_refuses_anything_else(azure, answer):
    azure(answer)
    with pytest.raises(RuntimeError, match="cloud identity"):
        room.refuse_if_unsafe()


def test_no_address_no_question(monkeypatch):
    monkeypatch.delenv("IDENTITY_ENDPOINT", raising=False)
    monkeypatch.delenv("MSI_ENDPOINT", raising=False)
    monkeypatch.setattr(room.os, "getuid", lambda: 0, raising=False)
    monkeypatch.setattr(room.httpx, "get", lambda *a, **k: pytest.fail("asked"))
    room.refuse_if_unsafe()
