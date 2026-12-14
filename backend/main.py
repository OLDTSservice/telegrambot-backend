import os
import asyncio
import logging
from dotenv import load_dotenv
load_dotenv()
from contextlib import asynccontextmanager
from fastapi import FastAPI, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from database import engine, SessionLocal
import models
from auth import hash_password, require_superadmin
from routers import auth, users, bots, rules, knowledge, stats, teams_bots, teams_rules, teams_knowledge, telegram_ignores, teams_ignores, group_stats, telegram_live, whitelist, conversation_log, no_answer_log, group_settings, ai_rescue, notify_settings, telegram_bot_admins, netwin

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def _migrate_columns():
    """為既有資料表補齊新增欄位（SQLite 不支援 ALTER TABLE … IF NOT EXISTS，用 try/except）"""
    migrations = [
        "ALTER TABLE telegram_bots ADD COLUMN is_managed BOOLEAN DEFAULT 0",
        "ALTER TABLE telegram_bots ADD COLUMN whitelist_enabled BOOLEAN DEFAULT 0",
        "ALTER TABLE telegram_bots ADD COLUMN whitelist_new_enabled BOOLEAN DEFAULT 0",
        "ALTER TABLE whitelist_logs ADD COLUMN site VARCHAR(8) DEFAULT 'old'",
        "ALTER TABLE teams_whitelist_logs ADD COLUMN site VARCHAR(8) DEFAULT 'old'",
        "ALTER TABLE teams_bots ADD COLUMN whitelist_new_enabled BOOLEAN DEFAULT 0",
        "ALTER TABLE telegram_messages ADD COLUMN telegram_message_id INTEGER",
        "ALTER TABLE usage_stats ADD COLUMN cache_read_tokens INTEGER DEFAULT 0",
        "ALTER TABLE usage_stats ADD COLUMN cache_write_tokens INTEGER DEFAULT 0",
        "ALTER TABLE conversation_logs ADD COLUMN input_tokens INTEGER DEFAULT 0",
        "ALTER TABLE conversation_logs ADD COLUMN output_tokens INTEGER DEFAULT 0",
        "ALTER TABLE conversation_logs ADD COLUMN cache_read_tokens INTEGER DEFAULT 0",
        "ALTER TABLE conversation_logs ADD COLUMN cache_write_tokens INTEGER DEFAULT 0",
        "ALTER TABLE no_answer_logs ADD COLUMN input_tokens INTEGER DEFAULT 0",
        "ALTER TABLE no_answer_logs ADD COLUMN output_tokens INTEGER DEFAULT 0",
        "ALTER TABLE no_answer_logs ADD COLUMN cache_read_tokens INTEGER DEFAULT 0",
        "ALTER TABLE no_answer_logs ADD COLUMN cache_write_tokens INTEGER DEFAULT 0",
        "ALTER TABLE keyword_rules ADD COLUMN reply_message_en TEXT",
        "ALTER TABLE telegram_group_settings ADD COLUMN whitelist_vendor_check BOOLEAN DEFAULT 0",
        "ALTER TABLE telegram_group_settings ADD COLUMN whitelist_allowed_vendors TEXT",
        "ALTER TABLE telegram_group_settings ADD COLUMN is_managed BOOLEAN DEFAULT 0",
        "ALTER TABLE telegram_pending_replies ADD COLUMN source VARCHAR(16) DEFAULT 'knowledge_base'",
        "ALTER TABLE whitelist_logs ADD COLUMN full_username VARCHAR(255)",
        "ALTER TABLE telegram_group_settings ADD COLUMN silent_no_answer BOOLEAN DEFAULT 0",
        "ALTER TABLE telegram_group_settings ADD COLUMN single_vendor_mode BOOLEAN DEFAULT 0",
        "ALTER TABLE telegram_group_settings ADD COLUMN single_vendor_name VARCHAR(128)",
        "ALTER TABLE telegram_group_settings ADD COLUMN relaxed_bo_detect BOOLEAN DEFAULT 0",
        "ALTER TABLE telegram_ignores ADD COLUMN exception_keyword VARCHAR(500)",
        "ALTER TABLE telegram_bots ADD COLUMN game_asset_enabled BOOLEAN DEFAULT 0",
        "ALTER TABLE telegram_group_settings ADD COLUMN ticket_creation_enabled BOOLEAN DEFAULT 1",
        "ALTER TABLE knowledge_qas ADD COLUMN chunk_id INTEGER",
        "ALTER TABLE telegram_bots ADD COLUMN tada_asset_enabled BOOLEAN DEFAULT 0",
        "ALTER TABLE telegram_bots ADD COLUMN tada_gamelist_query_enabled BOOLEAN DEFAULT 0",
        "ALTER TABLE knowledge_docs ADD COLUMN kb_type VARCHAR(16) DEFAULT 'general'",
        "ALTER TABLE telegram_group_settings ADD COLUMN ai_material_enabled BOOLEAN DEFAULT 0",
        "ALTER TABLE conversation_logs ADD COLUMN kb_type VARCHAR(16) DEFAULT 'general'",
        "ALTER TABLE no_answer_logs ADD COLUMN kb_type VARCHAR(16) DEFAULT 'general'",
        "ALTER TABLE telegram_pending_replies ADD COLUMN input_tokens INTEGER DEFAULT 0",
        "ALTER TABLE telegram_pending_replies ADD COLUMN output_tokens INTEGER DEFAULT 0",
        "ALTER TABLE telegram_pending_replies ADD COLUMN cache_read_tokens INTEGER DEFAULT 0",
        "ALTER TABLE telegram_pending_replies ADD COLUMN cache_write_tokens INTEGER DEFAULT 0",
        "ALTER TABLE telegram_bots ADD COLUMN tada_certification_query_enabled BOOLEAN DEFAULT 0",
        "ALTER TABLE tada_cert_pending ADD COLUMN is_chinese BOOLEAN DEFAULT 1",
        "ALTER TABLE telegram_bots ADD COLUMN netwin_query_enabled BOOLEAN DEFAULT 0",
        "ALTER TABLE telegram_bots ADD COLUMN netwin_key_id VARCHAR(24)",
        "ALTER TABLE telegram_bots ADD COLUMN netwin_api_key VARCHAR(64)",
        "ALTER TABLE telegram_bots ADD COLUMN netwin_api_base_url VARCHAR(255)",
        "ALTER TABLE telegram_bots ADD COLUMN netwin_threshold FLOAT DEFAULT 5000",
        "ALTER TABLE telegram_bots ADD COLUMN netwin_reply_zh TEXT",
        "ALTER TABLE telegram_bots ADD COLUMN netwin_reply_en TEXT",
        "ALTER TABLE telegram_bots ADD COLUMN netwin_reply_delay_seconds INTEGER DEFAULT 30",
        "ALTER TABLE telegram_bots ADD COLUMN netwin_rtp_threshold FLOAT",
        "ALTER TABLE telegram_bots ADD COLUMN keyword_repeat_window_minutes INTEGER DEFAULT 15",
        "ALTER TABLE netwin_query_logs ADD COLUMN rtp FLOAT",
        # Teams 機器人改為個人帳號輪詢模式
        "ALTER TABLE teams_bots ADD COLUMN refresh_token TEXT",
        "ALTER TABLE teams_bots ADD COLUMN account_mri VARCHAR(128)",
        "ALTER TABLE teams_bots ADD COLUMN account_name VARCHAR(255)",
        "ALTER TABLE teams_bots ADD COLUMN account_email VARCHAR(255)",
        "ALTER TABLE teams_bots ADD COLUMN poll_interval_sec INTEGER DEFAULT 20",
        "ALTER TABLE teams_bots ADD COLUMN whitelist_enabled BOOLEAN DEFAULT 0",
        "ALTER TABLE teams_bots ADD COLUMN whitelist_mode VARCHAR(16) DEFAULT 'full'",
        "ALTER TABLE teams_bots ADD COLUMN last_poll_at DATETIME",
        "ALTER TABLE teams_bots ADD COLUMN last_error TEXT",
        "ALTER TABLE teams_bots ADD COLUMN netwin_query_enabled BOOLEAN DEFAULT 0",
        "ALTER TABLE teams_bots ADD COLUMN netwin_mode VARCHAR(16) DEFAULT 'full'",
        "ALTER TABLE teams_bots ADD COLUMN netwin_source_bot_id INTEGER",
        "ALTER TABLE teams_group_settings ADD COLUMN netwin_enabled BOOLEAN DEFAULT 0",
        "ALTER TABLE teams_whitelist_logs ADD COLUMN sender_mri VARCHAR(128)",
        "ALTER TABLE users ADD COLUMN permissions TEXT",
        "ALTER TABLE teams_whitelist_logs ADD COLUMN reply_msg_id VARCHAR(32)",
        "ALTER TABLE teams_whitelist_logs ADD COLUMN reply_client_msg_id VARCHAR(32)",
        "ALTER TABLE teams_whitelist_logs ADD COLUMN reply_recalled_at DATETIME",
        "ALTER TABLE teams_netwin_logs ADD COLUMN reply_msg_id VARCHAR(32)",
        "ALTER TABLE teams_netwin_logs ADD COLUMN reply_client_msg_id VARCHAR(32)",
        "ALTER TABLE teams_netwin_logs ADD COLUMN reply_recalled_at DATETIME",
        "ALTER TABLE teams_netwin_logs ADD COLUMN sender_mri VARCHAR(128)",
    ]
    with engine.connect() as conn:
        for sql in migrations:
            try:
                from sqlalchemy import text as sa_text
                conn.execute(sa_text(sql))
                conn.commit()
                logger.info(f"Migration OK: {sql[:60]}")
            except Exception:
                pass  # 欄位已存在時 SQLite 會拋例外，直接略過


def _resync_qa_chunks():
    """一次性/每次啟動修復：把每筆知識庫 QA 目前的內容同步回對應的查詢用 chunk。
    修正 chunk_id 關聯上線前，編輯/刪除 QA 不會同步更新 chunk 的問題——啟動時
    全部重新比對一次，確保過去被編輯過但沒有觸發同步的舊資料也能修好。"""
    db = SessionLocal()
    try:
        qas = db.query(models.KnowledgeQA).all()
        fixed = 0
        for qa in qas:
            chunk_text = f"Q: {qa.question}\n{qa.keywords or ''}\nA: {qa.answer}".strip()
            chunk = None
            if qa.chunk_id:
                chunk = db.query(models.KnowledgeChunk).filter(models.KnowledgeChunk.id == qa.chunk_id).first()
            if not chunk:
                chunk = db.query(models.KnowledgeChunk).filter(
                    models.KnowledgeChunk.doc_id == qa.doc_id,
                    models.KnowledgeChunk.chunk_index == qa.order_index,
                ).first()
            if chunk:
                if chunk.chunk_text != chunk_text:
                    chunk.chunk_text = chunk_text
                    fixed += 1
                if qa.chunk_id != chunk.id:
                    qa.chunk_id = chunk.id
            else:
                new_chunk = models.KnowledgeChunk(
                    doc_id=qa.doc_id, bot_id=qa.bot_id,
                    chunk_text=chunk_text, chunk_index=qa.order_index,
                )
                db.add(new_chunk)
                db.flush()
                qa.chunk_id = new_chunk.id
                fixed += 1
        db.commit()
        if fixed:
            logger.info(f"[KnowledgeQA] 已修復 {fixed} 筆過去編輯未同步的知識庫 chunk")
    except Exception as e:
        logger.error(f"[KnowledgeQA] chunk 同步修復失敗：{e}")
        db.rollback()
    finally:
        db.close()


def init_db():
    try:
        models.Base.metadata.create_all(bind=engine)
        _migrate_columns()
        _resync_qa_chunks()
        db = SessionLocal()
        try:
            if not db.query(models.User).filter(models.User.username == "admin").first():
                admin = models.User(
                    username="admin",
                    email="admin@example.com",
                    hashed_password=hash_password("admin123"),
                    role="superadmin",
                )
                db.add(admin)
                db.commit()
                logger.info("預設管理員帳號已建立：admin / admin123")
        finally:
            db.close()
    except Exception as e:
        logger.error(f"資料庫初始化失敗：{e}")
        raise


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    # 嘗試啟動機器人，失敗不影響 API 服務
    try:
        from services.telegram_service import start_all_enabled_bots
        db = SessionLocal()
        try:
            start_all_enabled_bots(db)
        finally:
            db.close()
    except Exception as e:
        logger.warning(f"Telegram 機器人啟動失敗（API 服務仍可正常使用）：{e}")
    # 啟動 Teams 個人帳號 watcher（每個啟用且已登入的帳號一條輪詢 thread）
    try:
        from services.teams_service import start_all_enabled_watchers
        start_all_enabled_watchers()
    except Exception as e:
        logger.warning(f"Teams watcher 啟動失敗（API 服務仍可正常使用）：{e}")
    # 啟動 AI 救援背景排程
    try:
        from services.rescue_service import rescue_loop
        asyncio.ensure_future(rescue_loop())
        logger.info("AI 救援排程已啟動")
    except Exception as e:
        logger.warning(f"AI 救援排程啟動失敗：{e}")
    # 啟動 TADA 認證文件查詢的追問逾時背景排程
    try:
        from services.tada_certification_service import cert_followup_timeout_loop
        asyncio.ensure_future(cert_followup_timeout_loop())
        logger.info("TADA 認證文件追問逾時排程已啟動")
    except Exception as e:
        logger.warning(f"TADA 認證文件追問逾時排程啟動失敗：{e}")
    yield


app = FastAPI(title="Telegram 機器人後台管理系統", lifespan=lifespan)

ALLOWED_ORIGINS = os.getenv("ALLOWED_ORIGINS", "http://localhost:5173,http://localhost:3000").split(",")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],   # 部署階段開放所有來源，可透過 ALLOWED_ORIGINS 環境變數收緊
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(users.router)
app.include_router(bots.router)
app.include_router(rules.router)
app.include_router(knowledge.router)
app.include_router(stats.router)
app.include_router(teams_bots.router)
app.include_router(teams_rules.router)
app.include_router(teams_knowledge.router)
app.include_router(telegram_ignores.router)
app.include_router(teams_ignores.router)
app.include_router(group_stats.router)
app.include_router(telegram_live.router)
app.include_router(whitelist.router)
app.include_router(conversation_log.router)
app.include_router(no_answer_log.router)
app.include_router(group_settings.router)
app.include_router(ai_rescue.router)
app.include_router(notify_settings.router)
app.include_router(telegram_bot_admins.router)
app.include_router(netwin.router)

os.makedirs("uploads", exist_ok=True)
app.mount("/uploads", StaticFiles(directory="uploads"), name="uploads")


@app.get("/api/health")
def health():
    from database import SQLALCHEMY_DATABASE_URL
    return {"status": "ok", "db": SQLALCHEMY_DATABASE_URL}


@app.get("/api/debug/ai")
def debug_ai(_=Depends(require_superadmin)):
    """診斷 AI 知識庫功能是否正常（僅超級管理員）"""
    result = {}
    try:
        import chromadb
        result["chromadb"] = "ok"
    except Exception as e:
        result["chromadb"] = f"error: {e}"
    try:
        import anthropic
        key = os.getenv("ANTHROPIC_API_KEY", "")
        result["anthropic_key"] = "set" if key else "missing"
    except Exception as e:
        result["anthropic"] = f"error: {e}"
    try:
        from chromadb.utils import embedding_functions
        ef = embedding_functions.DefaultEmbeddingFunction()
        result["embedding_function"] = "ok"
    except Exception as e:
        result["embedding_function"] = f"error: {e}"
    result["chroma_path"] = os.getenv("CHROMA_PATH", "/data/chroma_db if /data exists else ./chroma_db")
    result["/data exists"] = os.path.isdir("/data")
    return result


@app.get("/api/debug/knowledge")
def debug_knowledge(_=Depends(require_superadmin)):
    """診斷知識庫狀態（SQLite 段落數量，僅超級管理員）"""
    db = SessionLocal()
    try:
        docs = db.query(models.KnowledgeDoc).all()
        result = []
        for doc in docs:
            chunk_count = db.query(models.KnowledgeChunk).filter(
                models.KnowledgeChunk.doc_id == doc.id
            ).count()
            result.append({
                "id": doc.id,
                "bot_id": doc.bot_id,
                "filename": doc.original_filename,
                "is_enabled": doc.is_enabled,
                "chunk_count": chunk_count,
                "status": "ok" if chunk_count > 0 else "no_chunks（請重新上傳）",
            })
        total_chunks = db.query(models.KnowledgeChunk).count()
        return {"docs": result, "total_chunks": total_chunks}
    finally:
        db.close()


@app.get("/api/debug/managed-status")
def debug_managed_status(_=Depends(require_superadmin)):
    """確認各 Telegram 機器人的 is_managed 設定值（僅超級管理員）"""
    db = SessionLocal()
    try:
        bots = db.query(models.TelegramBot).all()
        result = []
        for b in bots:
            msg_count = db.query(models.TelegramMessage).filter(
                models.TelegramMessage.bot_id == b.id
            ).count()
            result.append({
                "id": b.id,
                "name": b.name,
                "is_managed": b.is_managed,
                "is_enabled": b.is_enabled,
                "live_message_count": msg_count,
            })
        return {"bots": result}
    finally:
        db.close()


@app.post("/api/debug/test-knowledge")
async def test_knowledge(bot_id: int, question: str, _=Depends(require_superadmin)):
    """直接測試知識庫 AI 查詢（僅超級管理員；每次呼叫都會產生 AI 費用）"""
    from services.ai_service import query_knowledge
    db = SessionLocal()
    try:
        result = query_knowledge(bot_id, question, db)
        if result:
            reply, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens = result
            return {
                "answer": reply, "input_tokens": input_tokens, "output_tokens": output_tokens,
                "cache_read_tokens": cache_read_tokens, "cache_write_tokens": cache_write_tokens,
            }
        return {"answer": None, "reason": "沒有找到相關知識庫內容或知識庫為空"}
    except Exception as e:
        return {"error": str(e)}
    finally:
        db.close()
