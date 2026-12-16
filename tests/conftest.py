import socket

import pytest


@pytest.fixture(autouse=True)
def offline_tests(monkeypatch):
    def reject_connection(*_args, **_kwargs):
        pytest.fail("Tests must use a local fixture or an injected HTTP response.")

    monkeypatch.setattr(socket, "create_connection", reject_connection)
