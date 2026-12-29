# -*- coding: utf-8 -*-
"""
ZH: 2026-12-29 —— 轉點／回收要以**廠商的實際餘額**為準，不是 HTTP 200。

ZH: 事故：廠商 12 月下旬改版，確認表單多了 `confirmToken` 與 `rows[]` 兩個隱藏欄位。
    我們只送認得的三欄，廠商不處理卻照樣回 200 —— 圖書館客服機器人的帳號
    開戶 30000 點加三次 200000 點全部記成「完成」，實際上一點都沒入帳。

@node tests/test_myai_credit_really_moved.py
"""
import json
from urllib.parse import parse_qsl

import httpx
import pytest

from app import models
from app.services import myai_sync as M
from conftest import make_user

POOL = "pool@example.com"

# ZH: 2026-12-29 廠商實際回傳的形狀（只留結構，token 是假的）。
PREVIEW = (
    '<form action="/mcu/gt_sdk/admin_168/user/" method="get" autocomplete="off">'
    '<input type="text" name="search" placeholder="搜尋使用者" value=""></form>'
    '<form action="{action}" method="post" autocomplete="off">'
    '<input type="hidden" name="confirmToken" value="tok123">'
    '<input type="text" readonly class="input_style" name="emails[]" value="a@x.com" title="a@x.com" />'
    '<input type="text" readonly class="input_style" name="transferPoints[]" value="100" title="100" />'
    '<input type="hidden" name="remarks[]" value="t" />'
    '<input type="hidden" name="rows[]" value="{{&quot;r&quot;:1}}" />'
    '<input type="submit" value="確認" class="joinBt" /></form>')
ROW = [{"email": "a@x.com", "points": 100, "remark": "t"}]


class _Resp:
    status_code = 200

    def __init__(self, text):
        self.text = text


@pytest.fixture
def vendor(monkeypatch):
    """ZH: 假廠商：第一段回預覽，第二段記下收到的 body。"""
    monkeypatch.setattr(M.settings, "MYAI_ADMIN_EMAIL", POOL)
    confirms = []

    class _Client:
        async def post(self, path, **kw):
            if "files" in kw:
                action = ("transfer_credit_batch_result" if "transfer" in path
                          else "get_credit_batch_info")
                return _Resp(PREVIEW.format(action=action))
            confirms.append((path, parse_qsl(kw["content"], keep_blank_values=True)))
            return _Resp("<html>表單已失效</html>")

    async def session(fn, valid):
        return await fn(_Client())

    monkeypatch.setattr(M, "_session_request", session)
    return confirms


# ── 確認表單整份送回 ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_hidden_fields_are_sent_back(vendor, vendor_balances):
    """ZH: 🔴 事故的根因 —— confirmToken 與 rows[] 一定要送回去；搜尋框與按鈕不送。"""
    vendor_balances({"a@x.com": 0, POOL: 1000}, {"a@x.com": 100, POOL: 900})
    await M.transfer_credit_batch(ROW, confirm_grant=True)
    path, pairs = vendor[0]
    assert path == M.TRANSFER_CONFIRM_PATH
    assert pairs == [("confirmToken", "tok123"), ("emails[]", "a@x.com"),
                     ("transferPoints[]", "100"), ("remarks[]", "t"), ("rows[]", '{"r":1}')]


@pytest.mark.asyncio
async def test_reclaim_sends_the_token_too(vendor, vendor_balances):
    vendor_balances({"a@x.com": 100, POOL: 900}, {"a@x.com": 0, POOL: 1000})
    out = await M.reclaim_credit_batch(ROW, confirm_reclaim=True)
    assert out["reclaimed"] is True
    assert ("confirmToken", "tok123") in vendor[0][1]


# ── 以餘額為準 ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_http_200_without_credit_is_a_failure(vendor, vendor_balances):
    """ZH: 🔴 廠商回 200 但兩邊餘額都沒變 → 明確報錯，不可以回 granted。"""
    same = {"a@x.com": 0, POOL: 1000}
    vendor_balances(same, same)
    with pytest.raises(M.MyaiSyncError, match="沒有入帳"):
        await M.transfer_credit_batch(ROW, confirm_grant=True)
    assert len(vendor) == 1, "不可以自動重送"


@pytest.mark.asyncio
async def test_reclaim_that_did_nothing_is_a_failure(vendor, vendor_balances):
    same = {"a@x.com": 100, POOL: 900}
    vendor_balances(same, same)
    with pytest.raises(M.MyaiSyncError, match="沒有執行回收"):
        await M.reclaim_credit_batch(ROW, confirm_reclaim=True)


@pytest.mark.asyncio
async def test_pool_moved_but_recipient_did_not_is_unknown(vendor, vendor_balances):
    """ZH: 管理帳號少了、對方卻沒多 → 不能說「確定沒轉出」，要人工對帳。"""
    vendor_balances({"a@x.com": 0, POOL: 1000}, {"a@x.com": 0, POOL: 900})
    out = await M.transfer_credit_batch(ROW, confirm_grant=True)
    assert out["granted"] is False


@pytest.mark.asyncio
async def test_unknown_recipient_stops_before_sending(vendor, vendor_balances):
    vendor_balances({POOL: 1000}, {POOL: 1000})
    with pytest.raises(M.MyaiSyncError, match="未轉出任何點數"):
        await M.transfer_credit_batch(ROW, confirm_grant=True)
    assert vendor == []


# ── 第二段最多送一次 ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_timeout_on_confirm_is_not_resent(monkeypatch, vendor_balances):
    """ZH: 🔴 走真的 _session_request：確認送出後逾時，底層的自動重試不可以再送一次。"""
    monkeypatch.setattr(M.settings, "MYAI_ADMIN_EMAIL", POOL)
    monkeypatch.setattr(M.settings, "MYAI_ADMIN_PASSWORD", "x")
    monkeypatch.setattr(M, "_MYAI_COOKIES", httpx.Cookies())
    monkeypatch.setattr(M, "_save_cookies", lambda c: None)
    monkeypatch.setattr(M, "_RETRY_PAUSE_SECONDS", 0)
    confirms = []

    def handler(request):
        if request.url.path == M.TRANSFER_CONFIRM_PATH:
            confirms.append(1)
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, text=PREVIEW.format(action="transfer_credit_batch_result"))

    real = httpx.AsyncClient
    monkeypatch.setattr(M.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    vendor_balances({"a@x.com": 0, POOL: 1000}, {"a@x.com": 100, POOL: 900})
    out = await M.transfer_credit_batch(ROW, confirm_grant=True)
    assert len(confirms) == 1
    assert out["granted"] is True, "回應逾時但餘額顯示已入帳 → 以餘額為準"


# ── 單人加點 ──────────────────────────────────────────────────────────

def _bound_user(db):
    u = make_user(db, username="bot", email="a@x.com")
    db.add(models.MyaiAccount(vendor_sn="9001", email="a@x.com", points=0))
    db.add(models.ExternalAiAccount(user_id=u.id, vendor_username="a@x.com",
                                    myai_vendor_sn="9001", status="active"))
    db.commit()
    return u


@pytest.mark.asyncio
async def test_grant_updates_the_local_balance(db, vendor, vendor_balances):
    """ZH: 加完畫面就要看到新餘額 —— 還顯示舊數字的話，管理者會再按一次。"""
    adm = make_user(db, username="adm", email="adm@example.com", role="admin")
    u = _bound_user(db)
    vendor_balances({"a@x.com": 0, POOL: 1000}, {"a@x.com": 100, POOL: 900})
    out = await M.grant_points(db, u, 100, adm.id, "t")
    assert out["status"] == "done" and out["after"] == 100
    assert db.query(models.MyaiAccount).filter_by(vendor_sn="9001").one().points == 100


@pytest.mark.asyncio
async def test_failed_grant_is_audited_as_failed(db, vendor, vendor_balances):
    """ZH: 🔴 稽核不能再出現假的 ok。"""
    adm = make_user(db, username="adm", email="adm@example.com", role="admin")
    u = _bound_user(db)
    same = {"a@x.com": 0, POOL: 1000}
    vendor_balances(same, same)
    with pytest.raises(M.MyaiSyncError):
        await M.grant_points(db, u, 100, adm.id, "t")
    a = db.query(models.AdminAction).filter_by(action="myai_grant_points").one()
    assert json.loads(a.payload)["outcome"].startswith("failed")
