# -*- coding: utf-8 -*-
"""
ZH: 廠商 2026-12-27 起把交易日誌改成一頁最多 100 筆 —— 每一頁都要讀到。

@node tests/test_myai_tx_paging.py
"""
import pytest

from app import models
from app.services import myai_sync as M

SIZE = 3


def _row(i, stamp=None):
    return ('<tr><td>2026-12-20<br>%s</td><td>-1</td><td>%d</td><td>gpt-4o 對話</td>'
            '<td>a@x.com<br>甲・sn:9001</td><td>1.2.3.4</td></tr>'
            % (stamp or "10:%02d:%02d" % (i // 60, i % 60), i))


def _page(rows, page, total=None):
    """ZH: 照廠商真實的形狀：放不下才有分頁列；超過最後一頁就回最後一頁。"""
    total = len(rows) if total is None else total
    last = max(1, -(-len(rows) // SIZE))
    page = min(page, last)
    nav = ""
    if len(rows) > SIZE:
        nav = ('<nav class="gtpg"><span class="gtpg-info">第 1–3 筆，共 {:,} 筆</span>'
               '<a class="gtpg-p" href="transaction?date_start=a&amp;page=2">2</a></nav>').format(total)
    return ("<html><body>交易紀錄<table><tbody>%s</tbody></table>%s</body></html>"
            % ("".join(rows[(page - 1) * SIZE:page * SIZE]), nav))


@pytest.fixture
def vendor(monkeypatch):
    """ZH: 假廠商。vendor.serve(fn)：fn(第幾次請求, 頁碼) → HTML；vendor.asked 記頁碼。"""
    class V:
        asked = []

        def serve(self, fn):
            self.fn = fn

    v = V()
    v.asked = []

    class _Client:
        async def get(self, path, params):
            page = params.get("page", 1)
            v.asked.append(page)

            class R:
                status_code = 200
                text = v.fn(len(v.asked), page)
            return R()

    async def session(fn, valid):
        return await fn(_Client())

    monkeypatch.setattr(M, "_session_request", session)
    return v


@pytest.mark.asyncio
async def test_every_page_is_stored(db, vendor):
    """ZH: 🔴 本體 —— 7 筆分 3 頁，7 筆都要進資料庫；再跑一次不會重複。"""
    rows = [_row(i) for i in range(7, 0, -1)]
    vendor.serve(lambda n, p: _page(rows, p))
    out = await M.sync_transactions(db, days=90)
    assert vendor.asked == [1, 2, 3], "剛好讀到最後一頁就停"
    assert out["fetched"] == 7 and db.query(models.MyaiTransaction).count() == 7
    assert (await M.sync_transactions(db, days=90))["created"] == 0


@pytest.mark.asyncio
async def test_single_page_asks_once(db, vendor):
    vendor.serve(lambda n, p: _page([_row(1), _row(2)], p))
    assert (await M.sync_transactions(db, days=1))["fetched"] == 2
    assert vendor.asked == [1]


@pytest.mark.asyncio
async def test_identical_rows_across_a_page_break_are_both_kept(db, vendor):
    """ZH: 同一秒兩筆一模一樣的，剛好一筆在頁尾、一筆在下一頁開頭 → 兩筆都要留。"""
    rows = [_row(9), _row(8), _row(5, "09:00:00"), _row(5, "09:00:00"), _row(1)]
    vendor.serve(lambda n, p: _page(rows, p))
    await M.sync_transactions(db, days=90)
    assert db.query(models.MyaiTransaction).count() == 5


@pytest.mark.asyncio
async def test_new_row_while_reading_restarts(db, vendor):
    """ZH: 🔴 讀完第 1 頁才進來一筆 → 整批重讀，不能把被推到下一頁的那筆存成兩筆。"""
    old = [_row(i) for i in range(7, 0, -1)]
    new = [_row(8)] + old
    vendor.serve(lambda n, p: _page(old if n == 1 else new, p))
    out = await M.sync_transactions(db, days=90)
    assert vendor.asked == [1, 2, 1, 2, 3]
    assert out["fetched"] == 8 and db.query(models.MyaiTransaction).count() == 8


@pytest.mark.asyncio
async def test_never_complete_is_an_error_not_a_partial_save(db, vendor):
    """ZH: 頁面寫共 99 筆卻只給得出 7 筆 → 報錯，不存一半假裝同步完成。"""
    rows = [_row(i) for i in range(7, 0, -1)]
    vendor.serve(lambda n, p: _page(rows, p, total=99))
    with pytest.raises(M.MyaiSyncError, match="讀不完整"):
        await M.sync_transactions(db, days=90)
    assert db.query(models.MyaiTransaction).count() == 0


@pytest.mark.asyncio
async def test_unreadable_pager_is_an_error(db, vendor):
    """ZH: 有下一頁卻讀不出總筆數 → 報錯，不能當成只有一頁。"""
    rows = [_row(i) for i in range(7, 0, -1)]
    vendor.serve(lambda n, p: _page(rows, p).replace("gtpg-info", "renamed"))
    with pytest.raises(M.MyaiSyncError, match="讀不出總筆數"):
        await M.sync_transactions(db, days=90)
