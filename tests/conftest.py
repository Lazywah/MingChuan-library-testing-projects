"""
ZH: pytest 測試夾具 (Fixtures)
EN: pytest test fixtures
ZH: 提供獨立的記憶體資料庫，每個測試函式使用全新的 DB，互不干擾
EN: Provides isolated in-memory DB per test function for full isolation
"""
import sys
import os

# ZH: 將 job-scheduler 加入 Python 路徑，使 `from app.xxx import` 可正常運作
# EN: Add job-scheduler to Python path so `from app.xxx import` works
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "job-scheduler"))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from fastapi.testclient import TestClient

# ZH: 設定測試環境變數，覆蓋部份設定
# EN: Set test env vars to override settings
# ZH: C3 修復：secrets 須通過 config.py 的長度與黑名單驗證 (JWT ≥32, Worker ≥16)
# EN: C3 fix: secrets must satisfy config.py length & blacklist (JWT ≥32, Worker ≥16)
# ZH: 🔴 密鑰類的三條**必須直接指派**（理由與下面 DATABASE_PATH 那段同源）：
#     在容器裡 `docker exec … pytest` 時，這三個環境變數都是**正式值**
#     （2026-09-20 實測：WORKER_API_TOKEN / JWT_SECRET_KEY / SECRETS_MASTER_KEY
#     在 scheduler 容器內都有值），setdefault 會原封不動留著它們。
#
# ZH: 後果有兩種，都不好：
#       · 功能上：測試寫死 "test-worker-token-16c" 當 header，而伺服器拿到的是
#         正式 token → 所有 worker 端點的測試**全部 401**，而錯誤訊息只說沒授權。
#       · 安全上：測試期間鑄出來的 JWT 是用**正式金鑰**簽的 —— 那種 token
#         對正式站是有效的。測試不該有能力製造這種東西。
os.environ["JWT_SECRET_KEY"] = "test-secret-key-with-32-chars-padding-aaa"
os.environ["WORKER_API_TOKEN"] = "test-worker-token-16c"
# ZH: v2.0 — SECRETS_MASTER_KEY 須通過 config.py 驗證 (≥32 chars, 非黑名單)
# EN: v2.0 — SECRETS_MASTER_KEY must pass config.py validator (≥32 chars, not blacklisted)
os.environ["SECRETS_MASTER_KEY"] = "test-secrets-master-key-with-32-chars-aaa"
# ZH: 🔴 這兩條**必須直接指派，不能 setdefault** —— 理由與下面 SMTP 那段同源，
#     但後果嚴重得多：在**容器裡**跑測試時（docker exec … pytest），環境變數
#     `DATABASE_PATH=/data/ai_platform.db` 早就存在，setdefault 會原封不動留著它，
#     於是 app 匯入與 lifespan 啟動（建表、種子、排程）全都落在**正式資料庫**上。
#     PORTKEY_ENABLED 同理：容器裡是 true，測試會以為自己關掉了其實沒有
#     （`test_env_isolation.py::test_portkey_disabled` 正是在抓這件事，
#      2026-09-15 第一次在容器裡跑時它就紅了 —— 那支守衛是對的）。
os.environ["DATABASE_PATH"] = "/tmp/test_ai_platform.db"
os.environ["PORTKEY_ENABLED"] = "false"   # ZH: 測試時不呼叫真實 LLM
os.environ["RATELIMIT_ENABLED"] = "False"  # ZH: 測試時停用速率限制，避免跨測試累積

# ZH: 測試絕不碰真實外部服務。config.py 會讀 repo 根目錄的 .env，那裡面是**正式環境**
#     的 SMTP 與 Ollama 設定 —— 不覆蓋的話跑測試會真的寄信、真的連 Ollama。
#     用直接指派而非 setdefault：環境變數的優先序高於 .env，setdefault 對「.env 有值
#     但 os.environ 沒有」的情況無效。
# EN: Tests must never touch real external services; .env holds PRODUCTION SMTP/Ollama.
#     Direct assignment (not setdefault) — env vars outrank .env in pydantic-settings.
os.environ["SMTP_SERVER"] = ""                        # ZH: 空值 → send_email 走 mock，不實際寄出
os.environ["SMTP_USERNAME"] = ""                      # ZH: 測試不該把正式帳密載進記憶體
os.environ["SMTP_PASSWORD"] = ""
os.environ["OLLAMA_BASE_URL"] = "http://127.0.0.1:1"  # ZH: 立即連線被拒，不做 DNS 查詢

# ZH: ── MYAI 廠商 API ──
#     實測踩過：跑測試時 lifespan/scheduler 真的打了
#     GET https://www.myai168.com/.../export_user_list 並回 200，把廠商的 7 筆
#     使用者資料同步進測試 DB。**憑證為空**是最有效的閘門——myai_sync 在
#     _login() 一開頭就檢查，沒有帳密直接放棄，不會發出任何請求。
#     BASE_URL 指向關閉埠是第二道，防止有人日後改了憑證檢查的位置。
os.environ["MYAI_ADMIN_EMAIL"] = ""
os.environ["MYAI_ADMIN_PASSWORD"] = ""
os.environ["MYAI_BASE_URL"] = "http://127.0.0.1:1"
os.environ["MYAI_SYNC_INTERVAL_HOURS"] = "0"          # ZH: 0 = 關閉自動同步
os.environ["MYAI_BALANCE_POLL_MINUTES"] = "0"         # ZH: 0 = 關閉餘額輪詢

# ZH: ── 圖書館 Alma 身分 API ──
#     🔴 實測踩到（2026-09-15）：測試會**真的打**正式的 Alma API，用的是 .env 裡的
#     正式 Key。`test_role_from_email` 的 SSO 首登因此拿到真實身分，role_source
#     變成 alma 而不是測試預期的 sso_email —— 而且結果取決於當下 Alma 通不通，
#     同一支測試在不同時刻紅綠不一樣。（順帶：拿掉之後那一檔從 7.06 秒降到 1.55 秒。）
#     閘門與 MYAI 同一招：`alma_service.lookup_identity` 開頭就檢查 ALMA_API_KEY，
#     空值直接放棄，不會發出任何請求。BASE_URL 指向關閉埠是第二道。
os.environ["ALMA_API_KEY"] = ""
os.environ["ALMA_BASE_URL"] = "http://127.0.0.1:1"

# ZH: ── IMAP 退信回收 ──
#     bounce_reader 的主機預設由 SMTP 主機推導（smtp.x → imap.x），SMTP_SERVER
#     已清空所以推導不出來；但 .env 若明確設了 IMAP_SERVER 就會繞過推導直接連。
#     連帶清掉帳密：測試沒有任何理由持有正式信箱的登入資訊。
os.environ["IMAP_SERVER"] = ""
os.environ["IMAP_USERNAME"] = ""
os.environ["IMAP_PASSWORD"] = ""

# ZH: ── 內部 Token 計量 ──
#     這一條與上面幾條的性質不同：上面是「不要碰外部服務」，這一條是
#     **不要讓測試繼承正式環境的功能開關**。
#     .env 設 INTERNAL_TOKEN_ACCOUNTING=false（正式環境用廠商計量），而
#     tests/test_chat.py 有兩個測試就是在測內部計量的行為（配額擋下、串流後扣量）。
#     開關關著時 chat.py 的整段配額檢查被跳過，測試永遠紅 —— 而且錯誤訊息是
#     「AI 服務尚未啟動」，會把人誤導成「要先起 docker-compose.ai-models.yml」。
#     實際上那兩個測試連 httpx 都 mock 掉了，不需要任何服務。
#     測試要測的開關必須由測試自己決定，不能由部署環境決定。
os.environ["INTERNAL_TOKEN_ACCOUNTING"] = "true"
# ZH: 為什麼是 127.0.0.1:1 而不是留著預設：預設值 ai-platform-ollama:11434 是 docker
#     內部主機名，在容器外每個 embedding 請求都要等一次 DNS 解析失敗。啟動時的知識庫
#     匯入有 40 個 chunk，等於每個測試多花約 60 秒（client fixture 是 function scope，
#     每個測試都重跑一次 lifespan）。指向 localhost 的關閉埠則是立即 ECONNREFUSED。

from app.database import Base, get_db
from app.main import app

# ZH: lifespan 啟動時會匯入知識庫（v2.6 support assistant），那要打 Ollama。
#     測試環境沒有 Ollama，8 個檔案切成 40 個 chunk 每個都等一次連線失敗，
#     **每建立一次 TestClient 就要 91 秒**——而 client fixture 是 function scope，
#     等於每個測試都付一次。實測：跳過之後單一測試從 92s 降到 1s 出頭。
#     這裡換成 no-op 而不是改 app 程式碼：匯入與被測邏輯無關，
#     且 test_rag_service.py 只測純函式（chunk/cosine/rank/build_*），不碰這支。
#     真要測匯入的話，該測試自己 monkeypatch 回來。
# EN: Startup KB ingest needs Ollama (absent in tests) and costs ~91s per TestClient.
#     Replaced with a no-op here; no app code changed. test_rag_service.py only
#     exercises pure helpers and never calls this.
from app.services import rag_service as _rag_service


async def _skip_kb_ingest(db, force: bool = False):
    return {"status": "skipped-in-tests", "chunks": 0, "files": 0, "failed": 0}


_rag_service.ingest_knowledge_base = _skip_kb_ingest

# ZH: 使用每次測試都獨立的記憶體 SQLite
# EN: Use isolated in-memory SQLite per test
TEST_DB_URL = "sqlite:///:memory:"


@pytest.fixture(scope="function")
def db_engine():
    engine = create_engine(
        TEST_DB_URL,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,  # share one connection so in-memory tables persist
    )

    # ZH: ⚠ 測試引擎必須與正式環境一樣開啟外鍵約束。
    #     database.py 的 PRAGMA 是掛在**它自己那個 engine** 上的 event listener，
    #     這裡的測試 engine 拿不到 —— SQLite 預設 foreign_keys=0，於是
    #     「users FK 沒處理好」這一整類缺陷**在測試裡完全看不見**，上線才會 500。
    #
    #     v3.4 實測（先關再開，兩邊都跑過）：
    #       關閉時 —— ondelete="SET NULL" **完全不生效卻也不報錯**，
    #                 NO ACTION 的違反也不會拋 IntegrityError。
    #                 於是「宣告對了」與「根本沒宣告」在測試裡是同一個結果。
    #       開啟後 —— 兩者才分得開，刪帳號的行為與正式環境一致。
    #
    #     這與「測試繼承正式設定」是反過來的同一個病：測試環境與正式不一致。
    from sqlalchemy import event as _event

    @_event.listens_for(engine, "connect")
    def _fk_on(dbapi_conn, _rec):            # noqa: ANN001
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(bind=engine)
    yield engine
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


@pytest.fixture(scope="function")
def db(db_engine):
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=db_engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture(scope="function")
def client(db_engine):
    """
    ZH: TestClient，注入測試 DB，不啟動真實 lifespan（避免 /data 路徑問題）
    EN: TestClient with injected test DB, skips real lifespan to avoid /data path issues
    """
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=db_engine)

    def override_get_db():
        session = SessionLocal()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db
    # ZH: raise_server_exceptions=True 讓測試能看到後端例外
    # EN: raise_server_exceptions=True surfaces backend exceptions in tests
    with TestClient(app, raise_server_exceptions=True) as c:
        yield c
    app.dependency_overrides.clear()


# ── Helper factories ───────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def fresh_login_guard():
    """ZH: 登入失敗的計數在記憶體裡 —— 不清掉的話，前一支測試的失敗會算到下一支頭上。"""
    from app.services import login_guard
    login_guard._fails.clear()
    login_guard._recent.clear()
    login_guard._burst_alerted_at = None


@pytest.fixture(autouse=True)
def gpu_open_for_tests(db):
    """ZH: v4.39 起 GPU 功能依身分開放，而**預設學生不能用**（擁有者 2026-10-06）。

    ZH: 既有的一百多支測試都以學生身分送訓練／開實驗室／上傳資料集 —— 它們測的是
        送單與排程的邏輯，不是權限政策。不開的話那些測試會全部變成 403，
        而失敗訊息只說「你的身分沒有開放」，看不出真正要測的東西有沒有壞。
        所以測試環境一律開放給所有身分。

    ZH: 🔴 權限政策本身**不靠這個 fixture 測** —— tests/test_gpu_role_access.py
        會先把這些覆寫清掉、回到預設值，再測它要測的組合。

    @node tests/conftest.py::gpu_open_for_tests
    """
    from app import crud
    for role, _zh, _en in crud.ROLES:
        crud.set_system_config(db, "gpu_enabled_%s" % role, "1")


def repo_file(*parts):
    """ZH: 找 repo 裡的檔案。本機是 <repo>/job-scheduler/app/…；在 scheduler 容器裡跑時
        tests 被 cp 到 /app/tests，而 /app **就是** job-scheduler —— 沒有那一層。
        四支讀原始碼的測試（admin_flag / legacy_user_fields / myai_confirm_transport /
        report_subject_category）在容器裡因此一直紅，被當成「陳舊測試」放了一個月。

    @node tests/conftest.py::repo_file
    """
    import pathlib as _pl
    root = _pl.Path(__file__).resolve().parents[1]
    p = root.joinpath(*parts)
    if p.exists():
        return p
    if parts and parts[0] == "job-scheduler":
        alt = root.joinpath(*parts[1:])
        if alt.exists():
            return alt
    return p


@pytest.fixture
def vendor_balances(monkeypatch):
    """ZH: 假的廠商餘額。用法：vendor_balances(送出前, 送出後) —— 第一次查回前者，之後都回後者。"""
    from app.services import myai_sync

    def use(before, after):
        seen = []

        async def fake():
            seen.append(1)
            return dict(before if len(seen) == 1 else after)

        monkeypatch.setattr(myai_sync, "_vendor_balances", fake)
        monkeypatch.setattr(myai_sync, "SETTLE_PAUSE_SECONDS", 0)
        return seen
    return use


def make_user(db, username="testuser", email="test@example.com",
              password="password123", role="student"):
    """
    ZH: 建立測試使用者。
        role != student 時不能直接丟給 schemas.UserCreate —— UserCreate 有
        role_must_be_student 驗證器（公開註冊只允許 student，teacher/admin 由管理端
        佈建）。所以一律以 student 建立再改 role，等於走「管理端佈建」那條路徑，
        密碼雜湊等邏輯仍由 crud.create_user 負責。
        不這樣做的話，所有 make_user(role="admin"/"teacher") 都會 ValidationError ——
        test_admin.py 15 個、test_api.py 1 個測試就是這樣一起紅的。
    EN: UserCreate rejects non-student roles (public-registration guard), so create as
        student then promote — mirroring admin-side provisioning.
    """
    from app import crud, schemas
    user_in = schemas.UserCreate(username=username, email=email,
                                  password=password, role="student")
    user = crud.create_user(db, user_in)
    if role != "student":
        user.role = role
        # ZH: v3.8 管理權限看 is_admin 不看 role。`role="admin"` 在 v3.8 之前
        #     就是「這個人是管理員」的意思,所以這裡比照正式環境的一次性遷移
        #     （database.py 的 UPDATE users SET is_admin=1 WHERE role='admin'）。
        #     不這樣做的話,66 個既有測試會全部 403,而失敗訊息完全不提 is_admin。
        if role == "admin":
            user.is_admin = 1
        db.commit()
        db.refresh(user)
    return user


def auth_headers(client, username="testuser", password="password123"):
    """ZH: 登入並回傳 Authorization header | EN: Login and return auth headers"""
    resp = client.post("/api/v1/auth/login",
                       data={"username": username, "password": password})
    assert resp.status_code == 200, f"Login failed: {resp.text}"
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}
