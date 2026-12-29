"""
==============================================================================
Router: 認證路由群組 (Authentication Routes)
==============================================================================
ZH: 用途：處理使用者註冊、登入、資訊查詢、Token 額度管理的 HTTP 端點
EN: Purpose: Handle HTTP endpoints for registration, login, user info, token quota

ZH: 端點清單：
    POST /api/v1/auth/register        → 使用者註冊
    POST /api/v1/auth/login           → 使用者登入 (回傳 JWT)
    GET  /api/v1/auth/me              → 取得當前使用者資訊
    GET  /api/v1/auth/usage           → 查詢 Token 用量
    POST /api/v1/auth/usage/increment → 增加 Token 使用量

ZH: 模組化設計：
    - 此 Router 可獨立加入/移除，不影響 Jobs Router
    - 掛載方式：app.include_router(auth_router, prefix="/api/v1/auth")
    - 移除方式：註解掉 main.py 中的 include_router 即可
EN: Modular design:
    - This Router can be added/removed independently, won't affect Jobs Router
    - Mount: app.include_router(auth_router, prefix="/api/v1/auth")
    - Remove: comment out include_router in main.py
==============================================================================
"""

from fastapi import (APIRouter, Body, Depends, HTTPException, status, Request,
                     Response, BackgroundTasks)
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.orm import Session
from datetime import datetime, timedelta, timezone

import hmac as _hmac

from .. import crud, schemas, models
from ..auth import (authenticate_user, cookie_name_for, create_access_token, expired_detail,
                    get_current_user, is_expired, require_admin, require_role)
from ..config import mock_login_allowed
from ..database import get_db
from ..services import email_service, login_guard
from ..rate_limit import limiter

import logging

logger = logging.getLogger(__name__)

# ==============================================================================
# ZH: 建立 Router 實例 | EN: Create Router instance
# ZH: tags 用於 Swagger UI 分類 | EN: tags for Swagger UI categorization
# ==============================================================================
router = APIRouter(tags=["認證 Authentication"])


# ==============================================================================
# ZH: POST /register - 使用者註冊
# EN: POST /register - User registration
# ZH: 流程：驗證資料 → 檢查重複 → 雜湊密碼 → 建立使用者 + Token 額度
# EN: Flow: Validate data → check duplicate → hash password → create user + quota
# ==============================================================================
@router.post("/register", response_model=schemas.UserResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit("5/minute")  # C-1: ZH: 防止暴力大量建號 | EN: Prevent mass account creation
async def register(request: Request, user: schemas.UserCreate, db: Session = Depends(get_db)):
    """
    ZH: 註冊新使用者
    EN: Register a new user

    ZH: 限制：username 和 email 必須唯一；角色限定 student
    EN: Constraints: username and email must be unique; role forced to student

    @node job-scheduler/app/routers/auth.py::register
    """
    # ZH: 檢查使用者名稱是否已存在 | EN: Check if username exists
    if crud.get_user_by_username(db, username=user.username):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="ZH: 使用者名稱已被註冊 | EN: Username already registered"
        )

    # ZH: 檢查郵件是否已存在 | EN: Check if email exists
    if crud.get_user_by_email(db, email=user.email):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="ZH: 電子郵件已被註冊 | EN: Email already registered"
        )

    # ZH: v4.34 —— 帳號總數上限。這一支是**自助**註冊，所以受限
    #     （管理端建號走 /admin/users，那條路不受限，是擁有者的裁定）。
    # ZH: 回 403 不是 400：這不是「你填錯了」，是「現在不開放」——
    #     換個帳號名重試不會成功，訊息要講得出這件事。
    cap = crud.account_cap_state(db)
    if cap["full"]:
        logger.warning("註冊被回絕（帳號已達上限 %d/%d）：%s",
                       cap["used"], cap["cap"], user.username)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="ZH: 帳號數量已達上限，暫時不開放註冊，請聯絡管理者 | "
                   "EN: The account limit has been reached; registration is closed for now"
        )

    db_user = crud.create_user(db=db, user=user)
    logger.info(f"ZH: 新使用者註冊成功: {user.username} | EN: New user registered: {user.username}")
    return db_user


# ==============================================================================
# ZH: POST /login - 使用者登入
# EN: POST /login - User login
# ZH: 流程：接收帳密 → 驗證 → 簽發 JWT Token
# EN: Flow: Receive credentials → verify → issue JWT token
# ==============================================================================
@router.post("/login", response_model=schemas.Token)
@limiter.limit("10/minute")
async def login(
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db)
):
    """
    ZH: 使用者登入，回傳 JWT access token
    EN: User login, returns JWT access token

    ZH: 使用 OAuth2 表單格式 (username + password)
    EN: Uses OAuth2 form format (username + password)

    @node job-scheduler/app/routers/auth.py::login
    """
    # ZH: 暫停中連密碼都不比對 —— 比對了再擋，回應的差別會洩漏「這次猜對了」。
    wait = login_guard.paused_seconds(form_data.username)
    if wait:
        mins = -(-wait // 60)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"ZH: 這個帳號連續輸錯太多次，密碼登入暫停中，請 {mins} 分鐘後再試 | "
                   f"EN: Too many failed attempts. Password sign-in is paused; try again in {mins} min",
            headers={"Retry-After": str(wait)},
        )
    user = authenticate_user(db, form_data.username, form_data.password)
    
    # ZH: 嘗試 SSO 快速驗證 (依據 Mock 配置匹配密碼，若未設密碼預設與學號同) | EN: Try seamless SSO auth
    #
    # ZH: 🔴 **這一段只在 mock 模式下成立**（閘門 2026-09-11 補上）。
    #     在此之前它沒有任何條件：正式站（provider=oidc、mock_mode=False）
    #     照樣讀 yaml 的測試帳號，而那些帳號**帳號等於密碼**。
    #     實測結果是任何人從外網打這支就能拿到有效 token 並自動開帳號。
    #     判準集中在 config.mock_login_allowed()，不要在這裡自己寫布林。
    #
    # ZH: 擋下來時**什麼都不做**，讓它落到下面那個 401 —— 與密碼打錯
    #     回同一句話。回不一樣的訊息等於告訴外面「這個帳號存在」。
    if not user and mock_login_allowed():
        from ..config import SSO_POLICY
        mock_users = SSO_POLICY.get("mock", {}).get("users", [])
        for sso_user in mock_users:
            sso_id = sso_user.get("student_id")
            sso_pwd = sso_user.get("password", sso_id)
            # H-3: ZH: 使用 hmac.compare_digest 防計時攻擊 | EN: Use constant-time compare to prevent timing attacks
            if sso_id == form_data.username and _hmac.compare_digest(sso_pwd, form_data.password):
                # 符合列表，擷取或建立此使用者
                user = crud.get_user_by_username(db, username=form_data.username)
                if not user and str(crud.get_setting(db, "sso_autocreate")) == "0":
                    # ZH: v4.20 —— 這條分支也會建帳號，所以也要看同一個閘門。
                    #     🔴 不看的話「關掉自動建號」只擋得住 SSO 那三條路，
                    #     而這裡是側門：把 mock_mode 打開（除錯時很常做）就繞過去了。
                    #     擋下來時什麼都不做，落到下面那個 401（與密碼打錯同一句話）。
                    logger.warning("mock 登入被回絕（自動建號已關閉）：%s", form_data.username)
                    break
                if not user and crud.account_cap_state(db)["full"]:
                    # ZH: v4.34 —— 側門也要看名額。理由與上面的自動建號閘門相同：
                    #     mock_mode 打開（除錯時很常做）就繞過去的話，上限等於沒設。
                    logger.warning("mock 登入被回絕（帳號已達上限）：%s", form_data.username)
                    break
                if not user:
                    user = crud.create_sso_user(
                        db,
                        username=sso_id,
                        email=sso_user.get("email"),
                        role=sso_user.get("role", "student")
                    )
                logger.info(f"ZH: SSO 使用者登入成功: {user.username} | EN: SSO User logged in: {user.username}")
                break

    if not user:
        # ZH: v4.42 到期的帳號**密碼是對的**，卻跟打錯密碼收到同一句話
        #     （authenticate_user 兩種情況都回 None）—— 使用者以為自己記錯密碼，
        #     一直重試，最後被限流擋下。擁有者 2026-10-30：講清楚。
        # ZH: 🔴 密碼對了才講。只憑帳號名就回「已到期」等於告訴外面哪些帳號存在。
        _u = crud.get_user_by_username(db, form_data.username)
        if (_u is not None and _u.is_active
                and crud.verify_password(form_data.password, _u.hashed_password)
                and is_expired(_u)):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                                detail=expired_detail(_u))
        login_guard.record_failure(form_data.username, _u)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="ZH: 帳號或密碼錯誤 | EN: Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    login_guard.record_success(form_data.username)

    # ZH: 記錄上線狀態與次數 | EN: Record online status and login count
    # v2.1 在線狀態修正：online_status 已 deprecated（由 admin 端依 last_activity 動態計算）
    # ZH: 🔴 先把「上一次的 IP」抄下來 —— 下面那行馬上就會蓋掉它，
    #     而登入通知要靠「這次跟上次是不是同一個位址」決定要不要跳過節流。
    #     抄在更新之後的話兩者永遠相等，換 IP 的登入會被靜靜地吃掉。
    prev_login_ip = user.last_login_ip
    now_ip = request.client.host if request.client else "Unknown"
    try:
        now = datetime.now(timezone.utc)
        user.last_login_time = now
        user.last_login_ip = now_ip
        user.last_activity = now  # v2.1: 登入瞬間即活躍
        user.login_count += 1
        db.commit()
    except Exception as e:
        logger.error(f"Failed to update login status: {e}")

    # ZH: 寫入實體登入紀錄檔 (排除測試帳號) | EN: Write to physical login log (exclude test accounts)
    if not getattr(user, 'is_test_account', 0):
        try:
            from ..config import settings
            import os
            
            log_dir = os.path.dirname(settings.DATABASE_PATH)
            if not os.path.exists(log_dir):
                os.makedirs(log_dir, exist_ok=True)
                
            log_path = os.path.join(log_dir, "login.log")
            timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            ip_addr = request.client.host if request.client else "Unknown"
            
            with open(log_path, "a", encoding="utf-8") as f:
                # H-2: ZH: 不記錄 Email，避免個資洩漏 | EN: Omit email to avoid PII exposure
                f.write(f"[{timestamp}] User '{user.username}' (Role: {user.role}) logged in from IP: {ip_addr}\n")
        except Exception as e:
            logger.error(f"Failed to write login log: {e}")

    # ZH: 發送登入通知 | EN: Send login alert
    # ZH: v3.9 可設定：總開關 login_alert_email、最短間隔 login_alert_hours。
    #     換 IP 的登入一律照寄（見 crud.should_send_login_alert）。
    if crud.mail_address_for(user):
        send_it, why = crud.should_send_login_alert(db, user.id, prev_login_ip, now_ip)
        if send_it:
            background_tasks.add_task(
                email_service.send_login_alert,
                crud.mail_address_for(user),
                user.username,
                now_ip,
                user.id,
            )
        else:
            logger.info("登入通知未寄給 %s（原因：%s）", user.username, why)

    access_token = create_access_token(
        data={"sub": user.username, "role": user.role}
    )
    # v2.1: 設 HttpOnly cookie，讓瀏覽器導航 /code/ 時 nginx auth_request 能讀到
    # SPA 仍從 JSON response 拿 token 存 sessionStorage 給 fetch 用，兩條路平行
    # v2.8 共用機台安全：不設 max_age → session cookie，關閉瀏覽器即失效（避免換手延續）。
    #      JWT 本身仍有 exp(ACCESS_TOKEN_EXPIRE_MINUTES) 把關過期。
    # ZH: v3.8 —— 兩端的 cookie 名稱分開（見 auth.cookie_name_for）。
    #     共用一個名稱時,cookie 不分 port,後登入的那一邊會覆蓋先登入的。
    response.set_cookie(
        key=cookie_name_for(request),
        value=access_token,
        httponly=True,
        samesite="lax",
        path="/",
    )
    logger.info(f"ZH: 使用者登入成功: {user.username} | EN: User logged in: {user.username}")
    return {"access_token": access_token, "token_type": "bearer"}


# ══════════════════════════════════════════════════════════════════════════
# ZH: 管理端換票（擁有者裁定 2026-09-11）
# ══════════════════════════════════════════════════════════════════════════
# ZH: 要解的問題：管理端在 :8888，與使用者端（:443）是**不同 origin**，
#     localStorage 不共用 —— 所以管理者從使用者端點「管理介面」跳過去，
#     到了對面還要再登入一次。而學校用 SSO，SSO 帳號的密碼是建號時隨機產生
#     後就丟掉的（crud.create_sso_user），**那組密碼在世界上已經不存在** ——
#     也就是說 SSO 管理者根本沒有東西可以輸入。
#
# ZH: 🔴 為什麼是「換票」而不是把 token 放進網址：
#     token 有效 120 分鐘，放進網址會留在瀏覽器歷史、截圖、分享的連結裡。
#     票只活 30 秒、而且用一次就失效，漏出去的價值低得多。
#
# ZH: 🔴 為什麼不共用 cookie：cookie 不分 port，兩端共用一個名稱時
#     後登入的那邊會覆蓋先登入的（2026-08-27 稽核實測，見 auth.cookie_name_for）。
#     那個坑已經修過了，不要用「共用」的方式繞回去。
#
# ZH: 🔴 **換票不發新權限**。redeem 回的是這個人**原本就有的**身分所簽的 token，
#     不是升級過的東西。就算票漏出去，拿到的也只是他自己既有的權限；
#     而管理端每一支 API 仍然掛著 require_admin。
#     這條性質是這個設計安全的根據 —— 改動這一段時不要弄丟它。
#
# ZH: 票存在**行程記憶體**：它只活 30 秒，為它加一張表不划算，
#     而排程重啟後未兌換的票一起消失也是對的（那些人重按一次就好）。
# ══════════════════════════════════════════════════════════════════════════
_HANDOFF_TTL_SECONDS = 30
_handoff_tickets: dict = {}          # ZH: ticket -> (user_id, 到期時間)


def _handoff_sweep() -> None:
    """
    ZH: 清掉過期的票。每次發票時順手做 —— 票只活 30 秒、量又小，
        不值得為它開一支排程。

    @node job-scheduler/app/routers/auth.py::_handoff_sweep
    """
    now = datetime.now(timezone.utc)
    for k in [k for k, (_, exp) in _handoff_tickets.items() if exp <= now]:
        _handoff_tickets.pop(k, None)


@router.post("/admin-handoff", summary="換一張跳轉管理端用的一次性票")
@limiter.limit("20/minute")
def admin_handoff(
    request: Request,
    current_user: models.User = Depends(get_current_user),
):
    """
    ZH: 使用者端按「管理介面」時呼叫。驗身分＋管理權限，回一張 30 秒的票。

    ZH: 🔴 這裡的 `is_admin` 檢查是**真正的閘門**。前端那個
        `if (me.is_admin)` 只決定要不要畫連結，任何人都能自己發這個請求。

    @node job-scheduler/app/routers/auth.py::admin_handoff
    """
    if not current_user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="ZH: 這個帳號沒有管理權限 | EN: Not an administrator")

    import secrets as _secrets
    _handoff_sweep()
    ticket = _secrets.token_urlsafe(32)
    _handoff_tickets[ticket] = (
        current_user.id,
        datetime.now(timezone.utc) + timedelta(seconds=_HANDOFF_TTL_SECONDS),
    )
    logger.info("ZH: 管理端換票已發出: %s", current_user.username)
    return {"ticket": ticket, "expires_in": _HANDOFF_TTL_SECONDS}


@router.post("/admin-handoff/redeem", summary="用票換管理端的 token")
@limiter.limit("20/minute")
def admin_handoff_redeem(
    request: Request,
    response: Response,
    payload: dict = Body(...),
    db: Session = Depends(get_db),
):
    """
    ZH: 管理端載入時呼叫。票換 token，並設管理端自己的 cookie。

    ZH: 🔴 票**先拿走再驗**（pop 不是 get）—— 一次性要在這一行成立，
        不然驗證失敗的路徑會把票留下來給人重試。

    ZH: 🔴 兌換時**重新查一次資料庫**確認現在仍是管理員。發票到兌換之間
        雖然只有 30 秒，但權限可能剛好在那時被取消 —— 而且這樣就不必
        相信票裡帶的任何東西，票只是一個索引。

    @node job-scheduler/app/routers/auth.py::admin_handoff_redeem
    """
    ticket = (payload or {}).get("ticket") or ""
    entry = _handoff_tickets.pop(ticket, None)
    if entry is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="ZH: 這張票無效或已經用過了 | EN: Invalid or already-used ticket")

    user_id, expires = entry
    if expires <= datetime.now(timezone.utc):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="ZH: 這張票已經過期了，請再按一次 | EN: Ticket expired, try again")

    user = db.query(models.User).filter(models.User.id == user_id).first()
    if not user or not user.is_active or not user.is_admin or is_expired(user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="ZH: 這個帳號現在沒有管理權限 | EN: Not an administrator")

    access_token = create_access_token(data={"sub": user.username})
    # ZH: 設的是**管理端**那個 cookie 名稱（請求帶著 X-AIBase-Surface: admin
    #     進來，cookie_name_for 會挑對）—— 使用者端那顆不受影響。
    response.set_cookie(
        key=cookie_name_for(request),
        value=access_token,
        httponly=True,
        samesite="lax",
        path="/",
    )
    logger.info("ZH: 管理端換票已兌換: %s", user.username)
    return {"access_token": access_token, "token_type": "bearer"}


@router.post("/forgot-password")
@limiter.limit("3/hour")  # C-2: ZH: 防郵件炸彈 | EN: Prevent email-bombing via reset requests
async def forgot_password(
    request: Request,
    payload: schemas.AuthForgotPassword,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db)
):
    """ZH: 忘記密碼（僅 local 帳號）- 產生臨時密碼並寄信
       EN: Forgot password (local accounts only) - generate temp password and email it

    @node job-scheduler/app/routers/auth.py::forgot_password
    """
    user = crud.get_user_by_username(db, payload.username)
    if not user or user.email != payload.email:
        # ZH: 安全考量，無論是否找到，都回傳模糊訊息或直接回報錯誤
        # EN: Security consideration, return vague message or standard error
        raise HTTPException(status_code=400, detail="ZH: 帳號或 Email 不正確 | EN: Invalid username or email")

    # ==========================================================================
    # v3.3 安全修補（2026-08-04）：
    # 1. SSO 帳號一律拒絕 — 密碼歸學校管；且 SSO 上線後 username(學號)/email(學號@me.mcu…)
    #    皆可由學號推導，若放行等於任何人可亂改他人密碼欄。導向學校中央重設入口。
    # 2. 未設 SMTP 時不再「重置密碼 + 在 API 回應回傳明文臨時密碼」（原 C-11 行為
    #    ＝知道 username+email 即可接管 local 帳號）。改回 503 請洽管理員，密碼不動。
    # EN: v3.3 hardening — reject SSO accounts (password owned by school; identifiers
    #     derivable from student id) and never return a plaintext temp password.
    # ==========================================================================
    if (user.auth_source or "local") != "local":
        from ..config import SSO_POLICY
        reset_url = (SSO_POLICY.get("oidc", {}) or {}).get("password_reset_url") or ""
        detail = "此帳號使用學校單一登入（SSO），密碼由學校系統管理，請至學校入口重設"
        if reset_url:
            detail += f"：{reset_url}"
        raise HTTPException(status_code=400, detail=detail)

    # ZH: v3.8 看的是**生效值**（管理端覆寫優先）。只看 .env 的話，
    #     管理者在設定頁把 SMTP 開起來之後，這條路徑仍然回 503 說沒設定。
    if not crud.effective_smtp(db)["server"]:
        # ZH: 密碼「未被重置」— 不能因無法送達而鎖死使用者或洩漏明文
        # EN: Password is NOT reset — cannot deliver it safely without SMTP
        raise HTTPException(
            status_code=503,
            detail="郵件服務未設定，無法自助重設；請聯絡管理員重置密碼",
        )

    import secrets
    import string
    import passlib.hash

    # 產生 8 碼英數混合密碼
    alphabet = string.ascii_letters + string.digits
    temp_password = ''.join(secrets.choice(alphabet) for i in range(8))

    # 更新密碼並寄信
    user.hashed_password = passlib.hash.bcrypt.hash(temp_password)
    db.commit()
    background_tasks.add_task(
        email_service.send_temp_password,
        crud.mail_address_for(user),
        user.username,
        temp_password,
        False
    )

    logger.info(f"ZH: 忘記密碼重設成功: {user.username} | EN: Password reset successful: {user.username}")
    return {
        "message": "Password reset email sent",
        "email_sent": True,
    }


# ==============================================================================
# ZH: POST /logout - 登出並更新狀態
# EN: POST /logout - Logout and update status
# ==============================================================================
@router.post("/logout")
def logout(
    request: Request,          # ZH: v3.8 要靠它判斷該清哪一端的 cookie
    response: Response,
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """ZH: 登出 - 清空 last_activity 讓使用者立即離線 | EN: Logout - clear last_activity for instant offline

    @node job-scheduler/app/routers/auth.py::logout
    """
    # v2.1: online_status 已 deprecated；改清 last_activity 讓 admin 立即看到離線
    try:
        current_user.last_activity = None
        db.commit()
    except Exception as e:
        logger.error(f"Failed to update logout status: {e}")
    # v2.1: 同步清掉 HttpOnly cookie；否則 localStorage 清了 cookie 還在會讓
    # 已登出的瀏覽器仍能 navigate /code/ (nginx auth_request 仍會通過)
    # ZH: v3.8 —— 清掉的必須是**這一端自己**的那個 cookie（見 auth.cookie_name_for）。
    #     寫死名稱的話,在管理端登出會清掉使用者端的 cookie 而留下自己的 ——
    #     那正好是反過來的錯,而且畫面上看不出來。
    response.delete_cookie(cookie_name_for(request), path="/")
    return {"message": "Logged out successfully"}

# ==============================================================================
# ZH: GET /me - 取得當前使用者資訊
# EN: GET /me - Get current user info
# ==============================================================================
@router.get("/me", response_model=schemas.UserResponse)
def read_users_me(current_user: models.User = Depends(get_current_user),
                  db: Session = Depends(get_db)):
    """
    ZH: 取得已登入使用者的個人資訊

    ZH: `campuses` 來自 user_campuses 關聯表,**不是 users 的欄位** ——
        直接回 ORM 物件的話 pydantic 找不到那個屬性,會靜靜地永遠回空陣列
        （schema 加了欄位卻永遠是空值,是這個專案踩過三次的形狀）。
        所以這裡明確組一次。

    @node job-scheduler/app/routers/auth.py::read_users_me
    """
    out = schemas.UserResponse.model_validate(current_user)
    out.campuses = crud.campuses_of(db, current_user.id)
    # ZH: 同理,一次性解鎖也在關聯表裡,ORM 模式帶不出來。
    unlock = crud.active_unlock(db, current_user.id)
    out.profile_unlock = ([f for f in (unlock.fields or "").split(",") if f]
                          if unlock else None)
    # ZH: v4.39 GPU 權限（依身分）。同上：ORM 模式帶不出計算欄位,要明確填。
    out.gpu_access = crud.gpu_access(db, current_user)
    return out

# ==============================================================================
# ZH: PATCH /me/preferences - 介面偏好（字級 / 語言），跟帳號走
# EN: PATCH /me/preferences - per-account UI preferences
# ==============================================================================
@router.patch("/me/preferences", response_model=schemas.UserResponse)
def update_my_preferences(
    payload: schemas.UserPreferencesUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """ZH: 更新自己的介面偏好。

    ZH: **跟帳號走**（擁有者裁定）——換一台機器登入，字級與語言要跟著在。
        前端另存一份 localStorage 只是**快取**（避免載入時先畫 100% 中文再跳一下），
        真相在這裡。範圍由 schemas 驗，超出直接 422。

    @node job-scheduler/app/routers/auth.py::update_my_preferences
    """
    if payload.ui_font_scale is not None:
        current_user.ui_font_scale = payload.ui_font_scale
    if payload.ui_lang is not None:
        current_user.ui_lang = payload.ui_lang
    if payload.ui_theme is not None:
        current_user.ui_theme = payload.ui_theme
    if payload.ui_dismissed is not None:
        # ZH: v4.22 整份覆蓋（見 schema 的說明）。
        current_user.ui_dismissed = payload.ui_dismissed
    db.commit()
    db.refresh(current_user)
    return current_user


# ==============================================================================
# ZH: PUT /me - 更新當前使用者資訊
# EN: PUT /me - Update current user info
# ==============================================================================
@router.put("/me", response_model=schemas.UserResponse)
def update_users_me(
    update_data: schemas.UserUpdate,
    background_tasks: BackgroundTasks,
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    ZH: 更新已登入使用者的個人資訊 (修改信箱、密碼)
    EN: Update logged-in user's profile info (email, password)

    @node job-scheduler/app/routers/auth.py::update_users_me
    """
    password_changed = update_data.password is not None and update_data.password != ""
    updated_user = crud.update_user(db, current_user, update_data)
    
    if password_changed and crud.mail_address_for(updated_user):
        background_tasks.add_task(
            email_service.send_password_change_alert,
            crud.mail_address_for(updated_user),
            updated_user.username
        )
        
    return updated_user
# ==============================================================================
# ZH: GET /usage - 查詢 Token 用量
# EN: GET /usage - Query token usage
# ZH: 流程：取得使用者 ID → 查詢 token_usage 表 → 計算百分比 → 回傳
# EN: Flow: Get user ID → query token_usage → calculate percentage → return
# ==============================================================================
@router.get("/usage", response_model=schemas.TokenUsageResponse)
def get_token_usage(
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    ZH: 查詢當前使用者的 Token 用量與配額
    EN: Query current user's token usage and quota

    @node job-scheduler/app/routers/auth.py::get_token_usage
    """
    usage = crud.get_token_usage(db, user_id=current_user.id)
    if not usage:
        usage = crud.create_token_usage(db, user_id=current_user.id)

    return {
        "user_id": usage.user_id,
        "tokens_used": usage.tokens_used,
        "tokens_limit": usage.tokens_limit,
        "usage_percentage": (usage.tokens_used / usage.tokens_limit) if usage.tokens_limit > 0 else 0,
        "reset_date": usage.reset_date
    }


# ==============================================================================
# ZH: POST /usage/increment - 增加 Token 使用量
# EN: POST /usage/increment - Increment token usage
# ZH: 用途：供 Job Scheduler 或 Portkey Token Tracking 呼叫（限 admin 角色）
# EN: Purpose: Called by Job Scheduler or Portkey (admin role required)
# ==============================================================================
@router.post("/usage/increment")
def increment_token_usage(
    request: schemas.TokenIncrementRequest,
    # C-3: ZH: 限制為 admin 角色，防止一般使用者自行操控 Token 計數
    # EN: Restrict to admin role — prevents students from self-manipulating counters
    current_user: models.User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """
    ZH: 扣減指定使用者 Token 配額（原子 UPDATE），超額回傳 429
    EN: Atomically deduct token quota; returns 429 if limit exceeded

    ZH: C2 修復：扣減目標為 request.user_id（先前誤扣 current_user/admin 自己）
    EN: C2 fix: deducts from request.user_id (previously deducted from current_user/admin)

    @node job-scheduler/app/routers/auth.py::increment_token_usage
    """
    # ZH: 驗證目標使用者存在 | EN: Verify target user exists
    target_user = crud.get_user_by_id(db, user_id=request.user_id)
    if not target_user:
        raise HTTPException(status_code=404, detail="ZH: 找不到對象帳號 | EN: Target user not found")

    # C-3: ZH: 改用原子扣減，防止超額後仍計入 | EN: Atomic deduct — never over-credits then checks
    success = crud.try_deduct_tokens(db, user_id=request.user_id, tokens=request.tokens)
    if not success:
        usage = crud.get_token_usage(db, user_id=request.user_id)
        remaining = (usage.tokens_limit - usage.tokens_used) if usage else 0
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"ZH: Token 配額不足。剩餘: {remaining}, 需要: {request.tokens} | "
                   f"EN: Insufficient quota. Remaining: {remaining}, Required: {request.tokens}"
        )
    usage = crud.get_token_usage(db, user_id=request.user_id)
    return {
        "status": "success",
        "user_id": request.user_id,
        "tokens_used": usage.tokens_used if usage else 0,
    }
