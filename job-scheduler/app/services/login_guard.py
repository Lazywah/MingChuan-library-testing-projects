"""
ZH: 密碼登入的保護：連錯暫停、留下紀錄、異常時寄信（擁有者 2026-12-29）。

ZH: 為什麼不靠限流就好：限流（10 次/分鐘）只擋「猜太快」，慢慢猜一天還是有
    14,400 次，而且沒有人會發現。限流又是**大家共用**的 —— Docker 會把來源 IP
    洗成同一個位址，所以這裡一律以**帳號**計，不看 IP。

ZH: 只管密碼登入，SSO 不經過這裡。
ZH: 計數放在記憶體，後端重啟就歸零 —— 重啟很少，為此多一張表不值得。
"""
import html
import logging
import threading
import time
from collections import deque

from . import email_service

logger = logging.getLogger(__name__)

MAX_FAILS = 10                  # ZH: 同一帳號連錯幾次就暫停
PAUSE_SECONDS = 15 * 60
FORGET_SECONDS = 24 * 3600      # ZH: 這麼久沒再錯就從頭算
MAX_NAMES = 5000                # ZH: 亂打帳號名也會佔一格，設個上限
BURST_COUNT = 50                # ZH: 一小時內全部帳號合計失敗這麼多次就寄信
BURST_SECONDS = 3600

_fails = {}                     # ZH: 帳號 → [連錯次數, 最後一次失敗, 暫停到什麼時候]
_recent = deque()               # ZH: 最近一小時每次失敗的時間（全部帳號合計）
_burst_alerted_at = None


def _key(username: str) -> str:
    """ZH: 大小寫與前後空白不同都算同一個帳號，否則換個寫法就能重新計數。

    @node job-scheduler/app/services/login_guard.py::_key
    """
    return (username or "").strip().lower()[:100]


def paused_seconds(username: str) -> int:
    """ZH: 這個帳號的密碼登入還要暫停幾秒；沒有暫停回 0。

    @node job-scheduler/app/services/login_guard.py::paused_seconds
    """
    rec = _fails.get(_key(username))
    return max(0, int(rec[2] - time.time() + 0.999)) if rec else 0


def record_success(username: str) -> None:
    """ZH: 登入成功 → 連錯次數歸零。

    @node job-scheduler/app/services/login_guard.py::record_success
    """
    _fails.pop(_key(username), None)


def record_failure(username: str, user) -> None:
    """
    ZH: 記一次失敗；連錯滿 MAX_FAILS 次就暫停。`user` 是資料庫裡的那個人，沒有就 None。

    ZH: 🔴 不存在的帳號**一樣會暫停** —— 只有存在的才暫停的話，
        等於告訴外面哪些帳號存在。
    ZH: 不存在的帳號只記前三個字：常有人把密碼打進帳號欄，不能原樣寫進日誌。

    @node job-scheduler/app/services/login_guard.py::record_failure
    """
    global _burst_alerted_at
    now, key = time.time(), _key(username)
    rec = _fails.pop(key, None)
    if rec is None or now - rec[1] > FORGET_SECONDS:
        rec = [0, now, 0.0]
    rec[0], rec[1] = rec[0] + 1, now
    _fails[key] = rec                       # ZH: 重新放到最後 → 最前面的就是最久沒動的
    while len(_fails) > MAX_NAMES:
        _fails.pop(next(iter(_fails)))

    who = user.username if user else ascii(key[:3]) + "…（沒有這個帳號）"
    logger.warning("密碼登入失敗：%s（連續第 %d 次）", who, rec[0])

    if rec[0] >= MAX_FAILS:
        rec[0], rec[2] = 0, now + PAUSE_SECONDS
        logger.warning("密碼登入暫停 %d 分鐘：%s", PAUSE_SECONDS // 60, who)
        if user:
            # ZH: 管理員分開一類 —— 同一類告警幾小時內只寄一封，
            #     一般帳號先寄過的話，管理員帳號被猜的那封就會被略過。
            _notify("login_pause_admin" if user.is_admin else "login_pause",
                    ("管理員帳號" if user.is_admin else "帳號") + f"「{user.username}」連續輸錯密碼 {MAX_FAILS} 次",
                    f"密碼登入已暫停 {PAUSE_SECONDS // 60} 分鐘，時間到會自動恢復，SSO 登入不受影響。"
                    "如果不是本人忘記密碼，就是有人在猜這個帳號的密碼。")

    _recent.append(now)
    while _recent and now - _recent[0] > BURST_SECONDS:
        _recent.popleft()
    if len(_recent) >= BURST_COUNT and (
            _burst_alerted_at is None or now - _burst_alerted_at > BURST_SECONDS):
        _burst_alerted_at = now
        _notify("login_burst", f"一小時內密碼登入失敗 {len(_recent)} 次",
                "這是所有帳號合計，可能有人在試探。試了哪些帳號，看後端日誌的「密碼登入失敗」。")


def _notify(kind: str, title: str, detail: str) -> None:
    """ZH: 寄告警信。丟到背景執行緒 —— 寄信要好幾秒，不能卡住登入（也不能卡住事件迴圈）。

    ZH: 收件人、最短間隔都在 send_admin_alert 裡；它不會拋錯。

    @node job-scheduler/app/services/login_guard.py::_notify
    """
    body = f"<h3>{html.escape(title)}</h3><p>{html.escape(detail)}</p>"
    threading.Thread(target=email_service.send_admin_alert,
                     args=(kind, f"[AI Base 告警 | Alert] {title}", body), daemon=True).start()
