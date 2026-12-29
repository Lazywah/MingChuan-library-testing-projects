# -*- coding: utf-8 -*-
"""
ZH: 密碼登入保護：連錯暫停、留下紀錄、異常寄信（2026-12-29）。

@node tests/test_login_guard.py
"""
import logging
from types import SimpleNamespace

import pytest

from app.rate_limit import limiter
from app.services import login_guard as G
from conftest import make_user

URL = "/api/v1/auth/login"


@pytest.fixture
def guard(monkeypatch):
    """ZH: 關掉限流（只測這一層）、攔下告警信、時間可以快轉。"""
    class Env:
        now = 1_800_000_000.0
        mails = []

    env = Env()
    env.mails = []
    monkeypatch.setattr(limiter, "enabled", False)
    monkeypatch.setattr(G, "_notify", lambda kind, title, detail: env.mails.append((kind, title)))
    monkeypatch.setattr(G, "time", SimpleNamespace(time=lambda: env.now))
    return env


def _login(client, name, pw):
    return client.post(URL, data={"username": name, "password": pw})


def _fail(client, name, n):
    return [_login(client, name, "wrong-pass").status_code for _ in range(n)]


def test_ten_failures_pause_even_the_right_password(client, db, guard):
    """ZH: 🔴 本體 —— 連錯 10 次後，**密碼對了也不能進**；15 分鐘後恢復。"""
    make_user(db, username="stu", email="stu@example.com")
    assert _fail(client, "stu", 10) == [401] * 10
    r = _login(client, "stu", "password123")
    assert r.status_code == 429 and "15 分鐘" in r.json()["detail"]
    guard.now += G.PAUSE_SECONDS + 1
    assert _login(client, "stu", "password123").status_code == 200


def test_slow_guessing_is_caught_too(client, db, guard):
    """ZH: 每 5 分鐘猜一次（限流完全不會觸發）→ 第 10 次照樣暫停。"""
    make_user(db, username="stu", email="stu@example.com")
    for _ in range(10):
        assert _login(client, "stu", "wrong-pass").status_code == 401
        guard.now += 300
    assert _login(client, "stu", "wrong-pass").status_code == 429


def test_success_resets_the_count(client, db, guard):
    make_user(db, username="stu", email="stu@example.com")
    _fail(client, "stu", 9)
    assert _login(client, "stu", "password123").status_code == 200
    assert _fail(client, "stu", 9) == [401] * 9
    assert _login(client, "stu", "password123").status_code == 200


def test_other_accounts_are_not_affected(client, db, guard):
    make_user(db, username="stu", email="stu@example.com")
    make_user(db, username="other", email="other@example.com")
    _fail(client, "stu", 10)
    assert _login(client, "other", "password123").status_code == 200


def test_changing_case_does_not_restart_the_count(client, db, guard):
    make_user(db, username="stu", email="stu@example.com")
    _fail(client, "stu", 5)
    _fail(client, " STU ", 5)
    assert _login(client, "stu", "password123").status_code == 429


def test_unknown_account_looks_the_same(client, db, guard):
    """ZH: 🔴 不存在的帳號也要暫停、講同一句話，否則等於告訴外面哪些帳號存在。"""
    make_user(db, username="stu", email="stu@example.com")
    assert _fail(client, "ghost", 10) == _fail(client, "stu", 10)
    a, b = _login(client, "ghost", "x"), _login(client, "stu", "x")
    assert (a.status_code, a.json()) == (b.status_code, b.json())
    assert [k for k, _ in guard.mails] == ["login_pause"], "不存在的帳號不寄信"


def test_admin_account_has_its_own_alert(client, db, guard):
    make_user(db, username="stu", email="stu@example.com")
    make_user(db, username="boss", email="boss@example.com", role="admin")
    _fail(client, "stu", 10)
    _fail(client, "boss", 10)
    assert [k for k, _ in guard.mails] == ["login_pause", "login_pause_admin"]


def test_many_accounts_a_few_tries_each_raises_one_alert(client, db, guard):
    """ZH: 每個帳號只試一兩次就換下一個 → 沒有人被暫停，但合計太多要寄信，且只寄一封。"""
    for i in range(G.BURST_COUNT + 5):
        _login(client, "u%d" % i, "wrong-pass")
    assert [k for k, _ in guard.mails] == ["login_burst"]


def test_log_has_the_account_but_never_the_password(client, db, guard, caplog):
    """ZH: 記得到是哪個帳號；密碼不進日誌，打在帳號欄的密碼也不會原樣進去。"""
    make_user(db, username="stu", email="stu@example.com")
    with caplog.at_level(logging.WARNING, logger=G.logger.name):
        _login(client, "stu", "S3cretGuess!")
        _login(client, "MyRealPassw0rd\nfake line", "x")
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "密碼登入失敗：stu" in text
    assert "S3cretGuess" not in text and "realpassw0rd" not in text.lower()
    assert "fake line" not in text


def test_alert_goes_through_the_admin_alert_mailer(monkeypatch):
    """ZH: _notify 真的交給 send_admin_alert（上面的測試都把它換掉了）。"""
    import threading
    got, done = [], threading.Event()
    monkeypatch.setattr(G.email_service, "send_admin_alert",
                        lambda kind, subject, body: (got.append((kind, subject, body)), done.set()))
    G._notify("login_pause", "帳號「<b>x」", "說明")
    assert done.wait(5)
    assert got[0][0] == "login_pause" and "&lt;b&gt;x" in got[0][2]
