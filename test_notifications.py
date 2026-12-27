from datetime import datetime
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import notifications as n


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(n, "DB", tmp_path / "notice.sqlite")
    app = FastAPI()
    app.include_router(n.router)
    with TestClient(app) as c:
        yield c


def test_opt_in_and_masking(setup, monkeypatch):
    c = setup
    url = "/notifications"
    assert not c.get(url).json()["mail"]
    n.event("digest", "B", "old", "old")
    data = {
        "host": "smtp.example.org",
        "port": 465,
        "sender": "a@example.org",
        "recipient": "b@example.org",
        "password": "dummy_secret",
        "mail": True,
        "feishu": True,
        "hook": "https://open.feishu.cn/open-apis/bot/v2/hook/placeholder0001",
    }
    r = c.post(url, json=data)
    assert r.status_code == 200
    assert "dummy_secret" not in r.text and "placeholder0001" not in r.text
    assert c.post(url, json=r.json()).status_code == 200
    sender = MagicMock()
    monkeypatch.setattr(n, "deliver", sender)
    for _ in range(2):
        n.event("captcha", "抖音", "a", "verify")
        n.event("failure", "YouTube", "b", "failed")
        n.event("digest", "B", "c", "done")
        n.flush()
    assert sender.call_count == 4
    with n.connection() as db:
        assert db.execute("select count(*) from events").fetchone()[0] == 6
        db.execute("update events set due=0")
    n.flush()
    n.flush()
    assert sender.call_count == 6
    assert (
        c.post(url, json=dict(r.json(), host="another.example.org")).status_code == 400
    )
    assert c.post(url, json=dict(data, hook="https://example.org")).status_code == 400
    assert c.post(url, json=dict(data, mail=False, feishu=False)).status_code == 200
    n.event("failure", "B", "d", "not sent")
    n.flush()
    assert sender.call_count == 6


def test_transports_and_retry(setup, monkeypatch):
    p = MagicMock()
    p.return_value.json.return_value = {"code": 0}
    smtp = MagicMock()
    monkeypatch.setattr(n.httpx, "post", p)
    monkeypatch.setattr(n.smtplib, "SMTP", smtp)
    cfg = n.Settings(
        host="smtp.example.org",
        port=587,
        sender="a@example.org",
        recipient="b@example.org",
        password="example",
        sign="test",
        hook="https://open.feishu.cn/open-apis/bot/v2/hook/placeholder0001",
    )
    n.deliver(cfg, "feishu", "BiliCron 测试")
    assert p.call_args.kwargs["json"]["sign"]
    n.deliver(cfg, "mail", "BiliCron 测试")
    client = smtp.return_value
    client.starttls.assert_called_once()
    client.send_message.assert_called_once()
    cfg.feishu = True
    setup.post("/notifications", json=cfg.model_dump())
    p.return_value.json.return_value = {"code": 123}
    n.event("failure", "抖音", "1", "abc")
    n.flush()
    with n.connection() as db:
        assert db.execute("select tries,sent from events").fetchone() == (1, 0)
    now = datetime(2026, 12, 31, 22, tzinfo=n.TZ)
    assert datetime.fromtimestamp(n.next_due("21:00", now.timestamp()), n.TZ).day == 1
