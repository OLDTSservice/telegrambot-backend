from pydantic import BaseModel, EmailStr, Field
from typing import Optional, List, Dict
from datetime import datetime


# ── Auth ──────────────────────────────────────────
class Token(BaseModel):
    access_token: str
    token_type: str


class TokenData(BaseModel):
    username: Optional[str] = None


# ── User ──────────────────────────────────────────
class UserBase(BaseModel):
    username: str
    email: EmailStr
    role: str = "viewer"


class UserCreate(UserBase):
    password: str
    permissions: Optional[Dict[str, str]] = None    # {page_key: "view"|"edit"}；超級管理員忽略


class UserUpdate(BaseModel):
    email: Optional[EmailStr] = None
    role: Optional[str] = None
    is_active: Optional[bool] = None
    password: Optional[str] = None
    permissions: Optional[Dict[str, str]] = None


class UserOut(UserBase):
    id: int
    is_active: bool
    created_at: datetime
    page_permissions: Dict[str, str] = {}   # 實際生效的頁面權限（已套用角色與預設）
    permissions_customized: bool = False    # False＝尚未設定過，沿用角色原本的全部權限

    class Config:
        from_attributes = True


# ── TelegramBot ────────────────────────────────────
class BotBase(BaseModel):
    name: str
    token: str


class BotCreate(BotBase):
    pass


class BotUpdate(BaseModel):
    name: Optional[str] = None
    token: Optional[str] = None
    is_enabled: Optional[bool] = None
    is_managed: Optional[bool] = None
    whitelist_enabled: Optional[bool] = None
    whitelist_new_enabled: Optional[bool] = None
    game_asset_enabled: Optional[bool] = None
    tada_asset_enabled: Optional[bool] = None
    tada_gamelist_query_enabled: Optional[bool] = None
    tada_certification_query_enabled: Optional[bool] = None
    netwin_query_enabled: Optional[bool] = None
    netwin_key_id: Optional[str] = None
    netwin_api_key: Optional[str] = None
    netwin_api_base_url: Optional[str] = None
    netwin_threshold: Optional[float] = None
    netwin_reply_zh: Optional[str] = None
    netwin_reply_en: Optional[str] = None
    netwin_reply_delay_seconds: Optional[int] = None
    netwin_rtp_threshold: Optional[float] = None
    keyword_repeat_window_minutes: Optional[int] = Field(None, ge=0, le=1440)


class BotOut(BotBase):
    id: int
    is_enabled: bool
    is_managed: bool = False
    whitelist_enabled: bool = False
    whitelist_new_enabled: bool = False
    game_asset_enabled: bool = False
    tada_asset_enabled: bool = False
    tada_gamelist_query_enabled: bool = False
    tada_certification_query_enabled: bool = False
    netwin_query_enabled: bool = False
    netwin_key_id: Optional[str] = None
    netwin_api_key: Optional[str] = None
    netwin_api_base_url: Optional[str] = None
    netwin_threshold: float = 5000
    netwin_reply_zh: Optional[str] = None
    netwin_reply_en: Optional[str] = None
    netwin_reply_delay_seconds: int = 30
    netwin_rtp_threshold: Optional[float] = None
    keyword_repeat_window_minutes: Optional[int] = 15
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


# ── Telegram Live ──────────────────────────────────
class TelegramPendingReplyOut(BaseModel):
    id: int
    reply_text: str
    status: str
    created_at: datetime
    sent_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class TelegramMessageOut(BaseModel):
    id: int
    chat_id: str
    chat_name: str
    chat_type: str
    sender_id: Optional[str] = None
    sender_name: Optional[str] = None
    text: str
    is_read: bool
    is_from_admin: bool
    created_at: datetime
    pending_reply: Optional[TelegramPendingReplyOut] = None

    class Config:
        from_attributes = True


class ChatGroupOut(BaseModel):
    chat_id: str
    chat_name: str
    chat_type: str
    last_message_at: datetime
    unread_count: int
    pending_count: int


class LiveSendRequest(BaseModel):
    bot_id: int
    chat_id: str
    text: str


class PendingReplyUpdate(BaseModel):
    reply_text: str


# ── WhitelistLog ───────────────────────────────────
class WhitelistLogOut(BaseModel):
    id: int
    chat_name: str
    vendor_name: str
    full_username: Optional[str] = None
    ip_list: str
    status: str
    created_at: datetime

    class Config:
        from_attributes = True


class NetwinQueryLogOut(BaseModel):
    id: int
    chat_name: str
    extracted_account: Optional[str] = None
    match_count: Optional[int] = None
    netwin_2d_thb: Optional[float] = None
    rtp: Optional[float] = None
    outcome: str
    created_at: datetime

    class Config:
        from_attributes = True


# ── KeywordRule ────────────────────────────────────
class RuleBase(BaseModel):
    bot_id: int
    keyword: str
    reply_message: str
    reply_message_en: Optional[str] = None


class RuleCreate(RuleBase):
    pass


class RuleUpdate(BaseModel):
    bot_id: Optional[int] = None
    keyword: Optional[str] = None
    reply_message: Optional[str] = None
    reply_message_en: Optional[str] = None
    is_enabled: Optional[bool] = None


class RuleOut(RuleBase):
    id: int
    is_enabled: bool
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


# ── KnowledgeDoc ───────────────────────────────────
class DocOut(BaseModel):
    id: int
    bot_id: int
    original_filename: str
    file_type: Optional[str]
    file_size: Optional[int]
    is_enabled: bool
    kb_type: Optional[str] = "general"
    created_at: datetime
    qa_count: Optional[int] = 0

    class Config:
        from_attributes = True


class DocUpdate(BaseModel):
    bot_id: Optional[int] = None
    is_enabled: Optional[bool] = None


# ── Stats ──────────────────────────────────────────
class DailyStatOut(BaseModel):
    date: str
    total_tokens: int
    input_tokens: int
    output_tokens: int
    request_count: int


class BotStatOut(BaseModel):
    bot_id: int
    bot_name: str
    total_tokens: int
    request_count: int


class StatsSummary(BaseModel):
    total_tokens_today: int
    total_tokens_month: int
    total_requests_today: int
    total_requests_month: int
    month_cost_usd: float
    last_month_cost_usd: float
    daily: List[DailyStatOut]
    by_bot: List[BotStatOut]


# ── TeamsBot ───────────────────────────────────────
class TeamsBotUpdate(BaseModel):
    name: Optional[str] = None
    is_enabled: Optional[bool] = None
    whitelist_enabled: Optional[bool] = None
    whitelist_new_enabled: Optional[bool] = None
    whitelist_mode: Optional[str] = None       # log_only / no_reply / full
    poll_interval_sec: Optional[int] = None
    netwin_query_enabled: Optional[bool] = None
    netwin_mode: Optional[str] = None          # log_only / no_reply / full
    netwin_source_bot_id: Optional[int] = None  # 共用哪個 Telegram 機器人的查輸贏設定


class TeamsBotOut(BaseModel):
    id: int
    name: str
    account_mri: Optional[str] = None
    account_name: Optional[str] = None
    account_email: Optional[str] = None
    is_enabled: bool
    whitelist_enabled: bool = False
    whitelist_new_enabled: bool = False
    whitelist_mode: str = "full"
    poll_interval_sec: int = 20
    netwin_query_enabled: bool = False
    netwin_mode: str = "full"
    netwin_source_bot_id: Optional[int] = None
    logged_in: bool = False       # 有 refresh token
    running: bool = False         # watcher thread 存活中
    last_poll_at: Optional[datetime] = None
    last_error: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class TeamsLoginStartIn(BaseModel):
    name: Optional[str] = None    # 新增機器人時的名稱；重新登入既有機器人時可省略


class TeamsGroupOut(BaseModel):
    chat_id: str
    chat_name: str
    last_message_at: Optional[str] = None
    last_message_preview: Optional[str] = None
    watch_enabled: bool = True
    whitelist_vendor_check: bool = False
    whitelist_allowed_vendors: Optional[str] = None
    single_vendor_mode: bool = False
    single_vendor_name: Optional[str] = None
    relaxed_bo_detect: bool = False
    ticket_creation_enabled: bool = True
    netwin_enabled: bool = False


class TeamsGroupUpdateIn(BaseModel):
    chat_name: Optional[str] = None
    watch_enabled: Optional[bool] = None
    whitelist_vendor_check: Optional[bool] = None
    whitelist_allowed_vendors: Optional[str] = None
    single_vendor_mode: Optional[bool] = None
    single_vendor_name: Optional[str] = None
    relaxed_bo_detect: Optional[bool] = None
    ticket_creation_enabled: Optional[bool] = None
    netwin_enabled: Optional[bool] = None


class TeamsWhitelistLogOut(BaseModel):
    id: int
    chat_id: str
    chat_name: str
    msg_id: Optional[str] = None
    sender: Optional[str] = None
    sender_mri: Optional[str] = None
    vendor_name: str
    full_username: Optional[str] = None
    ip_list: str
    status: str
    reply_sent: bool = False
    reply_msg_id: Optional[str] = None
    reply_client_msg_id: Optional[str] = None
    reply_recalled_at: Optional[datetime] = None
    created_at: datetime

    class Config:
        from_attributes = True


class TeamsNetwinLogOut(BaseModel):
    id: int
    chat_id: str
    chat_name: str
    msg_id: Optional[str] = None
    sender: Optional[str] = None
    sender_mri: Optional[str] = None
    extracted_account: Optional[str] = None
    match_count: Optional[int] = None
    netwin_2d_thb: Optional[float] = None
    rtp: Optional[float] = None
    outcome: str
    reply_sent: bool = False
    reply_msg_id: Optional[str] = None
    reply_client_msg_id: Optional[str] = None
    reply_recalled_at: Optional[datetime] = None
    created_at: datetime

    class Config:
        from_attributes = True


# ── TeamsKeywordRule ───────────────────────────────
class TeamsRuleBase(BaseModel):
    bot_id: int
    keyword: str
    reply_message: str


class TeamsRuleCreate(TeamsRuleBase):
    pass


class TeamsRuleUpdate(BaseModel):
    bot_id: Optional[int] = None
    keyword: Optional[str] = None
    reply_message: Optional[str] = None
    is_enabled: Optional[bool] = None


class TeamsRuleOut(TeamsRuleBase):
    id: int
    is_enabled: bool
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


# ── TeamsKnowledgeDoc ──────────────────────────────
class TeamsDocOut(BaseModel):
    id: int
    bot_id: int
    original_filename: str
    file_type: Optional[str]
    file_size: Optional[int]
    is_enabled: bool
    created_at: datetime

    class Config:
        from_attributes = True


class TeamsDocUpdate(BaseModel):
    bot_id: Optional[int] = None
    is_enabled: Optional[bool] = None


# ── TelegramIgnore ─────────────────────────────────
class TelegramIgnoreCreate(BaseModel):
    bot_id: int
    identifier: str
    note: Optional[str] = None
    exception_keyword: Optional[str] = None


class TelegramIgnoreUpdate(BaseModel):
    identifier: Optional[str] = None
    note: Optional[str] = None
    exception_keyword: Optional[str] = None
    is_enabled: Optional[bool] = None


class TelegramIgnoreOut(BaseModel):
    id: int
    bot_id: int
    identifier: str
    note: Optional[str]
    exception_keyword: Optional[str] = None
    is_enabled: bool
    created_at: datetime

    class Config:
        from_attributes = True


# ── TelegramBotAdmin（機器人管理員名單，可下達 收回/undo 等指令）─────────
class TelegramBotAdminCreate(BaseModel):
    bot_id: int
    identifier: str
    note: Optional[str] = None


class TelegramBotAdminUpdate(BaseModel):
    identifier: Optional[str] = None
    note: Optional[str] = None
    is_enabled: Optional[bool] = None


class TelegramBotAdminOut(BaseModel):
    id: int
    bot_id: int
    identifier: str
    note: Optional[str]
    is_enabled: bool
    created_at: datetime

    class Config:
        from_attributes = True


# ── TeamsIgnore ────────────────────────────────────
class TeamsIgnoreCreate(BaseModel):
    bot_id: int
    identifier: str
    note: Optional[str] = None


class TeamsIgnoreUpdate(BaseModel):
    identifier: Optional[str] = None
    note: Optional[str] = None
    is_enabled: Optional[bool] = None


class TeamsIgnoreOut(BaseModel):
    id: int
    bot_id: int
    identifier: str
    note: Optional[str]
    is_enabled: bool
    created_at: datetime

    class Config:
        from_attributes = True


# ── CopilotBot ─────────────────────────────────────
class CopilotBotCreate(BaseModel):
    name: str
    description: Optional[str] = None


class CopilotBotUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    is_enabled: Optional[bool] = None


class CopilotBotOut(BaseModel):
    id: int
    name: str
    description: Optional[str]
    is_enabled: bool
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


# ── CopilotKeywordRule ─────────────────────────────
class CopilotRuleCreate(BaseModel):
    bot_id: int
    keyword: str
    reply_message: str


class CopilotRuleUpdate(BaseModel):
    keyword: Optional[str] = None
    reply_message: Optional[str] = None
    is_enabled: Optional[bool] = None


class CopilotRuleOut(BaseModel):
    id: int
    bot_id: int
    keyword: str
    reply_message: str
    is_enabled: bool
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


# ── CopilotKnowledgeDoc ────────────────────────────
class CopilotDocOut(BaseModel):
    id: int
    bot_id: int
    original_filename: str
    file_type: Optional[str]
    file_size: Optional[int]
    is_enabled: bool
    created_at: datetime

    class Config:
        from_attributes = True


class CopilotDocUpdate(BaseModel):
    is_enabled: Optional[bool] = None


# ── CopilotQuery ───────────────────────────────────
class CopilotQueryRequest(BaseModel):
    bot_id: int
    question: str
    conversation_id: str = "unknown"
    conversation_name: str = "未知對話"
