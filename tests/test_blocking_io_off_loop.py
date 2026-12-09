# -*- coding: utf-8 -*-
"""
ZH: 2026-12-10 —— 阻塞式 IMAP／SMTP 不可以卡住事件迴圈，而且一定要有逾時。

ZH: 事故：凌晨一輪退信掃描（同步 imaplib，直接跑在事件迴圈上，沒有逾時）卡了 4 分鐘，
    那段時間整個後端沒有回應 —— GPU 節點心跳連續 6 次逾時、scheduler 日誌整整三分鐘空白。
    信箱伺服器如果完全不回應，沒有逾時就是**無限期**停擺。

ZH: 🔴 `test_scan_does_not_block_event_loop` 是真正的守衛：掃描期間另一個協程要能繼續跑。
    把 `asyncio.to_thread` 拿掉，ticker 在掃描那 0.3 秒內會一次都跑不到。

@node tests/test_blocking_io_off_loop.py
"""
import asyncio
import threading
import time
import types

import pytest
from sqlalchemy.orm import sessionmaker

from app import crud, scheduler
from app.services import bounce_reader, email_service as es


# ── 逾時 ────────────────────────────────────────────────────────────────

def test_imap_connection_has_timeout(monkeypatch):
    seen = {}

    def fake_imap(*a, **k):
        seen.update(k)
        raise OSError("stop here")

    monkeypatch.setattr(bounce_reader, "imap_config",
                        lambda db=None: {"host": "imap.example-real.com", "port": 993,
                                         "user": "u", "password": "p", "mailbox": "INBOX"})
    monkeypatch.setattr(bounce_reader.imaplib, "IMAP4_SSL", fake_imap)
    with pytest.raises(bounce_reader.BounceReaderError):
        bounce_reader.scan_bounces(db=None)
    assert seen.get("timeout") == bounce_reader.IMAP_TIMEOUT_SECONDS == 30


@pytest.mark.parametrize("port,cls", [(465, "SMTP_SSL"), (587, "SMTP")])
def test_smtp_connection_has_timeout(monkeypatch, port, cls):
    seen = {}

    def fake_smtp(*a, **k):
        seen.update(k)
        raise OSError("stop here")

    cfg = dict(es._smtp())
    cfg.update(server="smtp.example-real.com", port=port, from_email="noreply@example-real.com")
    monkeypatch.setattr(es, "_smtp", lambda: cfg)
    monkeypatch.setattr(es.smtplib, cls, fake_smtp)
    recorded = []
    monkeypatch.setattr(es, "_record", lambda *a, **k: recorded.append(a))

    es.send_email("someone@gmail.com", "主旨", "<p>內文</p>", kind="login_alert")

    assert seen.get("timeout") == es.SMTP_TIMEOUT_SECONDS == 30
    assert recorded and recorded[0][2] == "failed"


# ── 退信迴圈不卡事件迴圈 ──────────────────────────────────────────────

def _run_one_round(monkeypatch, db_engine, scan, alert=None):
    """ZH: 跑 _bounce_scan_loop 一輪：開機延遲直接跳過，第一次休息時讓迴圈停下。"""
    real_sleep = asyncio.sleep

    async def fake_sleep(s):
        if s >= 120 and not getattr(fake_sleep, "started", False):
            fake_sleep.started = True          # ZH: 開機延遲 —— 跳過
        else:
            scheduler._scheduler_running = False   # ZH: 本輪結束後的休息 —— 收工
        await real_sleep(0)

    fake_asyncio = types.SimpleNamespace(sleep=fake_sleep, to_thread=asyncio.to_thread,
                                         CancelledError=asyncio.CancelledError)
    monkeypatch.setattr(scheduler, "asyncio", fake_asyncio)
    monkeypatch.setattr(scheduler, "_scheduler_running", True)
    monkeypatch.setattr(scheduler, "SessionLocal", sessionmaker(bind=db_engine))
    monkeypatch.setattr(crud, "get_setting",
                        lambda db, k, *a, **kw: "30" if k == "bounce_scan_minutes" else None)
    monkeypatch.setattr(bounce_reader, "scan_bounces", scan)
    if alert:
        monkeypatch.setattr(scheduler, "_alert", alert)

    ticks = []

    async def ticker():
        while scheduler._scheduler_running:
            ticks.append(time.monotonic())
            await real_sleep(0.02)

    async def main():
        t = asyncio.ensure_future(ticker())
        await scheduler._bounce_scan_loop()
        await t

    asyncio.run(main())
    return ticks


def test_scan_does_not_block_event_loop(monkeypatch, db_engine):
    where = {}

    def slow_scan(db, max_messages=200):
        where["thread"] = threading.current_thread()
        where["start"] = time.monotonic()
        time.sleep(0.3)                         # ZH: 模擬信箱伺服器很慢
        where["end"] = time.monotonic()
        return {"scanned": 0, "bounces": 0, "applied": 0}

    ticks = _run_one_round(monkeypatch, db_engine, slow_scan)

    assert where["thread"] is not threading.main_thread()
    during = [t for t in ticks if where["start"] < t < where["end"]]
    assert len(during) >= 3, f"掃描的 0.3 秒內事件迴圈只跑了 {len(during)} 次 —— 被卡住了"


def test_failure_alert_also_runs_off_loop(monkeypatch, db_engine):
    """ZH: 掃描失敗時寄告警（同步 SMTP）—— 信箱連不上時郵件伺服器多半也慢，同樣不能卡迴圈。"""
    alerted = []

    def failing_scan(db, max_messages=200):
        raise bounce_reader.BounceReaderError("IMAP 連線失敗")

    def fake_alert(kind, title, detail):
        alerted.append((kind, threading.current_thread()))

    _run_one_round(monkeypatch, db_engine, failing_scan, alert=fake_alert)

    assert alerted and alerted[0][0] == "bounce_scan"
    assert alerted[0][1] is not threading.main_thread()
