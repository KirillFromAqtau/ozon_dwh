"""Загрузчики не падают от разового обрыва сети: повторяют запрос."""
import importlib

import pytest
import requests


@pytest.fixture(autouse=True)
def fake_ozon_keys(monkeypatch):
    """Загрузчики читают ключи Ozon при импорте — в тестах подставляем фиктивные."""
    monkeypatch.setenv("OZON_CLIENT_ID", "test")
    monkeypatch.setenv("OZON_API_KEY", "test")


class FakeResp:
    status_code = 200

    def json(self):
        return {"ok": True}


def flaky(fail_times):
    calls = {"n": 0}

    def _post(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] <= fail_times:
            raise requests.ConnectionError("Connection reset by peer")
        return FakeResp()
    return _post, calls


@pytest.mark.parametrize("module, call", [
    ("load_fbs_postings", lambda m: m.post_with_retry({})),
    ("load_accruals", lambda m: m.post("/x", {})),
])
def test_retries_on_connection_reset(module, call, monkeypatch):
    m = importlib.import_module(module)
    post, calls = flaky(fail_times=2)
    monkeypatch.setattr(m.requests, "post", post)
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    assert call(m) == {"ok": True}
    assert calls["n"] == 3                      # 2 обрыва + удачная попытка


def test_gives_up_after_all_retries(monkeypatch):
    m = importlib.import_module("load_fbs_postings")
    post, calls = flaky(fail_times=99)
    monkeypatch.setattr(m.requests, "post", post)
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    with pytest.raises(requests.ConnectionError):
        m.post_with_retry({})
    assert calls["n"] == 5
