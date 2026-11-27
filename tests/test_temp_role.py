# -*- coding: utf-8 -*-
"""
ZH: v4.46 —— 逐一建立臨時帳號可以選身分（擁有者 2026-11-27）。

ZH: 原本一律開成學生。現在收四種（與批次匯入同一套），沒送＝學生。
    🔴 最重要的是 `test_admin_role_is_refused`：這條路不能順手開出管理員 ——
    加這個選項之前後端不驗值，送 "admin" 進來就真的寫進去。

@node tests/test_temp_role.py
"""
import datetime

import pytest

from conftest import make_user, auth_headers


@pytest.fixture
def admin_headers(client, db):
    make_user(db, username="adm", email="adm@example.com", role="admin")
    return auth_headers(client, "adm", "password123")


def _create(client, headers, **over):
    day = (datetime.date.today() + datetime.timedelta(days=7)).isoformat()
    body = {"username": "guest1", "purpose": "教育部訪視", "expires_on": day}
    body.update(over)
    return client.post("/api/v1/admin/users/temporary", json=body, headers=headers)


@pytest.mark.parametrize("role", ["student", "teacher", "staff", "guest"])
def test_chosen_role_is_stored(client, db, admin_headers, role):
    from app import models
    r = _create(client, admin_headers, role=role)
    assert r.status_code == 200, r.text
    assert r.json()["role"] == role
    assert db.query(models.User).filter_by(username="guest1").first().role == role


@pytest.mark.parametrize("over", [{}, {"role": None}, {"role": ""}])
def test_missing_role_defaults_to_student(client, db, admin_headers, over):
    """ZH: 沒選（舊的前端、或直接打 API）就跟加選項之前一樣是學生。"""
    from app import models
    r = _create(client, admin_headers, **over)
    assert r.status_code == 200, r.text
    assert db.query(models.User).filter_by(username="guest1").first().role == "student"


@pytest.mark.parametrize("role", ["admin", "superuser", "學生"])
def test_admin_role_is_refused(client, db, admin_headers, role):
    from app import models
    r = _create(client, admin_headers, role=role)
    assert r.status_code == 422, r.text
    assert db.query(models.User).filter_by(username="guest1").first() is None
