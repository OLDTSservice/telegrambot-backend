"""
知識庫 AI 服務
- 文件段落儲存於 SQLite（KnowledgeChunk / TeamsKnowledgeChunk）
- 以關鍵字評分找出相關段落，再呼叫 Claude 產生答案
- 完全不使用 ChromaDB/ONNX，記憶體佔用極低
"""
import os
import re
import asyncio
import logging
from typing import Optional

logger = logging.getLogger(__name__)

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")

_anthropic_client = None


def get_anthropic_client():
    global _anthropic_client
    if _anthropic_client is None:
        import anthropic
        _anthropic_client = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY", ""))
    return _anthropic_client


# ── 知識庫問答使用的模型（可用環境變數切換，預設維持原本的 Haiku 4.5）──────────────
# KB_MODEL：知識庫問答（含語言保底翻譯）用的模型；KB_EFFORT：新一代模型（Haiku 5.5）的思考努力程度，
# 預設 low——單純的知識庫問答不需要深度思考，努力程度越高越花輸出 token、也越慢。
# 每次呼叫時才讀環境變數（不在載入模組時固定），方便測試腳本在同一個行程內切換模型比較。
KB_MODEL_DEFAULT = "claude-haiku-4-5-20251001"


def _kb_model() -> str:
    return (os.getenv("KB_MODEL") or KB_MODEL_DEFAULT).strip()


def _kb_request_kwargs(max_tokens: int) -> dict:
    """依目前模型組出 messages.create 的模型相關參數。

    Haiku 4.5（舊世代）：維持原本行為——temperature=0、max_tokens 不變。
    Haiku 5.5 以後的新世代：
      - 不能送 temperature（非預設值會回 400），所以不送；
      - 預設會開自適應思考，思考 token 也算在 max_tokens 內，原本的 1024 可能在思考完之前就用完、
        回覆變成空的，所以放寬到至少 4096；
      - 用 output_config.effort 控制思考深度（目前安裝的 anthropic SDK 0.28 還沒有這個參數，
        所以走 extra_body 直接帶進請求本文）。"""
    model = _kb_model()
    if model.startswith("claude-haiku-4"):
        return {"model": model, "max_tokens": max_tokens, "temperature": 0}
    effort = (os.getenv("KB_EFFORT") or "low").strip()
    return {
        "model": model,
        "max_tokens": max(max_tokens, 4096),
        "extra_body": {"output_config": {"effort": effort}},
    }


def _first_text(message) -> Optional[str]:
    """取回覆裡第一個文字區塊。新世代模型的回覆可能先有 thinking 區塊（content[0] 不一定是文字），
    被安全機制拒答（stop_reason=refusal）或輸出被截斷時甚至完全沒有文字區塊，所以不能直接讀 content[0].text。"""
    for block in message.content or []:
        if getattr(block, "type", None) == "text" and getattr(block, "text", None) is not None:
            return block.text
    return None


# 新世代模型（實測 Haiku 5.5）偶爾會在正常答案後面多吐出一段 <ip_reminder>…</ip_reminder>（內容是
# 著作權提醒的文字），不處理的話會連同答案一起發到廠商群組。這類「提醒」標籤不是答案的一部分，
# 一律整段移除（含結尾標籤缺失、被截斷的情況）。LEAKED_TAG_COUNT 供比較腳本統計發生次數。
_LEAKED_TAG_RE = re.compile(r"<(\w*reminder)\b[^>]*>.*?(?:</\1\s*>|\Z)", re.DOTALL | re.IGNORECASE)
LEAKED_TAG_COUNT = 0


def _strip_leaked_tags(text: str) -> str:
    global LEAKED_TAG_COUNT
    cleaned = _LEAKED_TAG_RE.sub("", text)
    if cleaned != text:
        LEAKED_TAG_COUNT += 1
        logger.warning(f"回覆中夾帶了 reminder 標籤區塊，已移除：{text[len(cleaned.rstrip()):][:80]!r}")
    return cleaned.strip()


# ── 文件解析 ────────────────────────────────────────────────────────────────

def _extract_text(file_path: str, ext: str) -> str:
    if ext == ".pdf":
        import PyPDF2
        text = []
        with open(file_path, "rb") as f:
            reader = PyPDF2.PdfReader(f)
            for page in reader.pages:
                text.append(page.extract_text() or "")
        return "\n".join(text)

    elif ext in (".doc", ".docx"):
        from docx import Document
        doc = Document(file_path)
        return "\n".join(p.text for p in doc.paragraphs)

    elif ext in (".xls", ".xlsx"):
        import openpyxl
        wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
        lines = []
        for sheet in wb.worksheets:
            for row in sheet.iter_rows(values_only=True):
                lines.append("\t".join(str(c) if c is not None else "" for c in row))
        return "\n".join(lines)

    elif ext in (".txt", ".csv", ".md"):
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read()

    return ""


def _parse_excel_qa(file_path: str) -> list[dict]:
    """讀取 Excel 轉為 Q&A 清單，支援兩種欄位格式：
    - 2 欄（A=問題、B=答案）：原本相容格式。
    - 3 欄（A=問題、B=其他說法/關鍵字、C=答案）：「下載QA內容」匯出的格式，
      C 欄有值時視為此格式，避免把關鍵字欄誤讀成答案。
    """
    import openpyxl
    wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
    qas = []
    skip_headers = {"問題", "問題內容", "Q", "question", "題目", "問題 (Q)"}
    skip_answers = {"回覆", "回覆內容", "A", "answer", "答案", "回答 (A)"}
    for sheet in wb.worksheets:
        for row in sheet.iter_rows(values_only=True):
            if len(row) < 2:
                continue
            q = str(row[0]).strip() if row[0] is not None else ""
            c_val = str(row[2]).strip() if len(row) > 2 and row[2] is not None else ""
            if c_val:
                k = str(row[1]).strip() if row[1] is not None else ""
                a = c_val
            else:
                k = ""
                a = str(row[1]).strip() if row[1] is not None else ""
            if not q or not a:
                continue
            if q in skip_headers and a in skip_answers:
                continue
            qas.append({"question": q, "keywords": k, "answer": a})
    return qas


def _is_cjk(text: str) -> bool:
    cjk = sum(1 for c in text if '一' <= c <= '鿿')
    return len(text) > 0 and cjk / len(text) > 0.2


def _contains_cjk(text: str) -> bool:
    """是否包含任一中文字（不論比例），用於回覆語言判斷：
    有中文字 → 用中文回覆；完全沒有中文字 → 一律用英文回覆（不論問題實際是哪種語言）。"""
    return any('一' <= c <= '鿿' for c in text)


_URL_RE_FOR_LANG_CHECK = None


def _reply_language_mismatched(reply: str, question_has_cjk: bool) -> bool:
    """保底檢查：系統提示雖然要求 Claude 依問題語言回覆／翻譯，但這只是「指令」，實測偶爾會被
    忽略（尤其知識庫內容很長、混雜多語言版本時）。這裡用簡單的規則再次核對回覆語言是否符合目標，
    不符合就交由 _force_translate() 強制修正，不完全依賴 AI 自律。網址不列入語言判斷（網址本身
    沒有語言可言），若扣除網址後完全沒有剩餘內容（例如整則只有一個連結）也視為無從判斷、不觸發。"""
    global _URL_RE_FOR_LANG_CHECK
    if _URL_RE_FOR_LANG_CHECK is None:
        import re
        _URL_RE_FOR_LANG_CHECK = re.compile(r'https?://\S+')
    stripped = _URL_RE_FOR_LANG_CHECK.sub('', reply).strip()
    if not stripped:
        return False
    if question_has_cjk:
        return not _contains_cjk(stripped)
    return _contains_cjk(stripped)


def _force_translate(client, text: str, target_is_chinese: bool):
    """語言不符時的保底翻譯：用一次獨立、單純的翻譯任務強制修正，比原本「一次到位回答問題＋
    判斷語言＋翻譯＋篩選多語言版本」的複合提示詞更單純，AI 遵守的可靠度更高。
    回傳 (translated_text, input_tokens, output_tokens)，失敗時 translated_text 為 None。"""
    target_lang = "繁體中文" if target_is_chinese else "英文"
    try:
        message = client.messages.create(
            **_kb_request_kwargs(1024),
            system=(
                f"請將使用者提供的文字整段翻譯成{target_lang}，只輸出翻譯結果本身，"
                "不要加任何說明、開場白或引號。網址、連結、數字、產品/檔案名稱等專有名詞維持原文不變、不要翻譯。"
            ),
            messages=[{"role": "user", "content": text}],
        )
        translated = _strip_leaked_tags(_first_text(message) or "").strip()
        if not translated:
            logger.warning(f"強制翻譯保底機制沒有取得文字回覆（stop_reason={message.stop_reason}）")
            return None, message.usage.input_tokens, message.usage.output_tokens
        return translated, message.usage.input_tokens, message.usage.output_tokens
    except Exception as e:
        logger.error(f"強制翻譯保底機制失敗：{e}", exc_info=True)
        return None, 0, 0


def parse_qa_text(text: str) -> list[dict]:
    """
    解析 Q&A 格式文字，回傳 [{"question": ..., "keywords": ..., "answer": ...}, ...]
    格式：
    Q1: 問題標題
    問題的其他說法或關鍵字（可選，接在 Q 行之後、A 行之前）
    A1: 回答內容
    ------------------------------------------------------------
    Q2: ...
    """
    import re
    blocks = re.split(r'\n-{10,}\n', text)
    qas = []
    qa_re = re.compile(
        r'Q\d*[:：]\s*(.+?)\n(.*?)A\d*[:：]\s*(.+)',
        re.DOTALL | re.IGNORECASE
    )
    for block in blocks:
        block = block.strip()
        if not block:
            continue
        m = qa_re.match(block)
        if m:
            question = m.group(1).strip()
            keywords = m.group(2).strip()
            answer = m.group(3).strip()
            qas.append({"question": question, "keywords": keywords, "answer": answer})
    return qas


def _chunk_text(text: str, chunk_size: int = 400, overlap: int = 40):
    import re

    # 偵測 Q&A 格式（以 --- 分隔線分段），每組 Q&A 保留完整
    if re.search(r'\n-{10,}\n', text):
        blocks = re.split(r'\n-{10,}\n', text)
        chunks = [b.strip() for b in blocks if b.strip()]
        logger.info(f"偵測到 Q&A 格式，共 {len(chunks)} 個問答段落")
        return chunks

    if _is_cjk(text):
        char_size, char_overlap = 400, 50
        chunks, i = [], 0
        while i < len(text):
            chunks.append(text[i:i + char_size])
            i += char_size - char_overlap
    else:
        words = text.split()
        chunks, i = [], 0
        while i < len(words):
            chunks.append(" ".join(words[i:i + chunk_size]))
            i += chunk_size - overlap
    return [c for c in chunks if c.strip()]


# ── 文件處理（上傳時呼叫）──────────────────────────────────────────────────

async def process_document(file_path: str, ext: str, collection_name: str,
                           doc_id: int = None, bot_id: int = None,
                           db=None, platform: str = "telegram"):
    """
    解析文件並將段落存入 SQLite。
    collection_name 保留供相容，實際不使用 ChromaDB。
    """
    text = await asyncio.to_thread(_extract_text, file_path, ext)
    if not text.strip():
        raise ValueError("無法從文件中提取文字")

    chunks = _chunk_text(text)

    if db is not None and doc_id is not None and bot_id is not None:
        import models
        if platform == "teams":
            ChunkModel = models.TeamsKnowledgeChunk
        elif platform == "copilot":
            ChunkModel = models.CopilotKnowledgeChunk
        else:
            ChunkModel = models.KnowledgeChunk
        for i, chunk in enumerate(chunks):
            db.add(ChunkModel(doc_id=doc_id, bot_id=bot_id,
                              chunk_text=chunk, chunk_index=i))

        # Telegram 平台：同步寫入 KnowledgeQA
        if platform == "telegram":
            # Excel 直接以 A欄=Q、B欄=A 解析，其餘走 Q&A 文字格式
            if ext in (".xls", ".xlsx"):
                qas = _parse_excel_qa(file_path)
            else:
                qas = parse_qa_text(text)
            for i, qa in enumerate(qas):
                db.add(models.KnowledgeQA(
                    doc_id=doc_id, bot_id=bot_id,
                    question=qa["question"],
                    keywords=qa["keywords"],
                    answer=qa["answer"],
                    order_index=i,
                ))
            if qas:
                logger.info(f"文件 doc_id={doc_id} 解析到 {len(qas)} 組 Q&A")

        db.commit()
        logger.info(f"文件 doc_id={doc_id} 共 {len(chunks)} 個段落已存入 SQLite")


def delete_document_vectors(collection_name: str):
    """舊介面保留，ChromaDB 已移除，此處為空操作"""
    pass


# ── 關鍵字評分搜尋 ──────────────────────────────────────────────────────────

def _extract_tokens(text: str) -> set[str]:
    """
    從問題中提取搜尋 token：
    - 英文：空白分詞；若為長度 >4 的連寫詞（如 APIURL）再拆 3-4 字子串
    - 中文：連續漢字序列拆成 2~4 字片段（小數點、支援、位數…）
    """
    import re
    tokens: set[str] = set()

    # 英文空白分詞
    for w in text.lower().split():
        w = re.sub(r'[^\w]', '', w)
        if len(w) <= 1:
            continue
        tokens.add(w)
        # 長連寫詞（如 apiurl）也拆成 3-4 字子串，讓 api、url 各別匹配
        if len(w) > 4:
            for n in (3, 4):
                for i in range(len(w) - n + 1):
                    tokens.add(w[i:i + n])

    # 提取連續漢字序列，拆成 2~4 字片段
    cjk_seqs = re.findall(r'[一-鿿]+', text)
    for seq in cjk_seqs:
        for n in range(2, min(5, len(seq) + 1)):
            for i in range(len(seq) - n + 1):
                tokens.add(seq[i:i + n])

    return tokens


def _score_chunks(question: str, chunks) -> list[str]:
    """所有 chunk 直接送給 Claude，由 Claude 判斷語意相關性"""
    return [c.chunk_text for c in chunks]


# ── 知識庫查詢（Telegram）────────────────────────────────────────────────────

def query_knowledge(bot_id: int, question: str, db=None, kb_type: str = "general") -> Optional[tuple]:
    """
    db 參數保留供除錯端點直接呼叫；
    從 asyncio.to_thread 呼叫時請不要傳 db，函式會自行建立 session。
    kb_type：general＝一般知識庫（預設，AI 問答與 AI 救援都用這個）；asset＝基本資訊知識庫
    （AI基本資訊用）。兩種文件互不混用，一般查詢絕不會讀到基本資訊文件，反之亦然。
    """
    import models
    from database import SessionLocal

    own_db = db is None
    if own_db:
        db = SessionLocal()

    try:
        logger.info(f"Telegram Bot {bot_id} 開始知識庫查詢：「{question[:50]}」")

        doc_query = db.query(models.KnowledgeDoc).filter(
            models.KnowledgeDoc.bot_id == bot_id,
            models.KnowledgeDoc.is_enabled == True
        )
        if kb_type == "asset":
            doc_query = doc_query.filter(models.KnowledgeDoc.kb_type == "asset")
        else:
            # 舊資料的 kb_type 可能是 NULL，視為一般知識庫
            doc_query = doc_query.filter(
                (models.KnowledgeDoc.kb_type == "general") | (models.KnowledgeDoc.kb_type.is_(None))
            )
        docs = doc_query.all()

        if not docs:
            logger.info(f"Bot {bot_id} 無啟用的{'基本資訊' if kb_type == 'asset' else ''}知識庫文件")
            return None

        doc_ids = [d.id for d in docs]
        all_chunks = db.query(models.KnowledgeChunk).filter(
            models.KnowledgeChunk.doc_id.in_(doc_ids)
        ).all()

        if not all_chunks:
            logger.warning(f"Bot {bot_id} 知識庫文件無段落資料（可能需重新上傳）")
            return None

        top_chunks = _score_chunks(question, all_chunks)
        return _call_claude(question, top_chunks, bot_id, asset_mode=(kb_type == "asset"))
    finally:
        if own_db:
            db.close()


# ── 知識庫查詢（Teams）───────────────────────────────────────────────────────

def query_teams_knowledge(bot_id: int, question: str, db=None) -> Optional[tuple]:
    import models
    from database import SessionLocal

    own_db = db is None
    if own_db:
        db = SessionLocal()

    try:
        logger.info(f"Teams Bot {bot_id} 開始知識庫查詢：「{question[:50]}」")

        docs = db.query(models.TeamsKnowledgeDoc).filter(
            models.TeamsKnowledgeDoc.bot_id == bot_id,
            models.TeamsKnowledgeDoc.is_enabled == True
        ).all()

        if not docs:
            return None

        doc_ids = [d.id for d in docs]
        all_chunks = db.query(models.TeamsKnowledgeChunk).filter(
            models.TeamsKnowledgeChunk.doc_id.in_(doc_ids)
        ).all()

        if not all_chunks:
            return None

        top_chunks = _score_chunks(question, all_chunks)
        return _call_claude(question, top_chunks, bot_id)
    finally:
        if own_db:
            db.close()


# ── 呼叫 Claude ──────────────────────────────────────────────────────────────

def _call_claude(question: str, chunks: list[str], bot_id: int, asset_mode: bool = False) -> Optional[tuple]:
    context = "\n\n".join(chunks)
    logger.info(f"Bot {bot_id} 呼叫 Claude，context {len(context)} 字元")
    try:
        client = get_anthropic_client()
        NO_ANSWER_TOKEN = "NO_ANSWER_FOUND"
        if _contains_cjk(question):
            language_rule = (
                "3. 問題包含中文字，請用中文回答（繁體對繁體、簡體對簡體）。"
            )
            translate_note = (
                "3a. 若知識庫原文本身就是中文，直接使用即可，不需要翻譯、也不要翻成英文或其他語言。\n"
            )
        else:
            language_rule = (
                "3. 問題不包含任何中文字（無論問題實際使用英文、馬來文、印尼文、越南文或其他任何語言皆同），"
                "一律使用【英文】回答，不要使用問題原本的語言，也不要使用中文。"
            )
            translate_note = (
                "3a. 【務必確實翻譯，不可照抄原文語言】這點實測常被忽略，請特別注意：知識庫原文如果是"
                "中文，你【必須】把整段答案翻成英文再回覆，不能因為知識庫原文是中文就照抄中文回覆。"
                "範例：使用者問「please provide api document」（純英文），知識庫裡的答案原文是中文"
                "「請參考下方連結\n轉帳錢包API文件\nhttps://...\n單一錢包API文件\nhttps://...」，"
                "你必須翻成英文回覆，例如「Please refer to the links below\n\nTransfer Wallet API "
                "Document\nhttps://...\n\nSingle Wallet API Document\nhttps://...」，不可直接照抄"
                "中文原文回覆；網址本身維持原樣不翻譯。\n"
            )
        # 基本資訊知識庫模式：只回答遊戲素材與遊戲基本資料，其他任何問題一律回固定字串（上層會轉人工／靜默）
        asset_rule = (
            "0. 【基本資訊專用】你只負責回答「遊戲素材與遊戲基本資料」相關問題："
            "(a) 素材：遊戲 ICON、LOGO、入口圖、宣傳素材、大獎素材（影片／圖片）、海報、橫幅的取得方式、下載連結、資料夾位置；"
            "(b) 遊戲基本資料：遊戲清單、熱門遊戲排行、遊戲試玩（Demo）連結、官方網站、API／串接文件、"
            "支援的貨幣、地區／國家限制、支援的語言、API 或後台使用的時區。"
            "問題如果不屬於以上範圍（例如帳號、投注紀錄、輸贏、RTP、白名單申請、活動規則、其他技術問題、閒聊），"
            f"一律視為與本知識庫無關，只回覆固定字串：{NO_ANSWER_TOKEN}，不要嘗試回答。\n"
            if asset_mode else ""
        )
        system_prompt = (
            "你是一個問答機器人。請根據以下知識庫內容，直接回答問題的答案，"
            "不要加入任何額外補充、說明或開場白。"
            "重要規則：\n"
            f"{asset_rule}"
            "1. 只有在知識庫中有【直接對應的答案】時才回答，不可自行推斷、整合或延伸事實內容"
            "（不可新增知識庫沒有的資訊、不可補充原本沒有的細節）。\n"
            "1a. 【務必逐一檢查清單類內容】知識庫裡常有清單或表格（例如遊戲列表、支援項目清單），"
            "使用者可能會針對清單中「某一個特定項目」提問（例如「XXX 遊戲有沒有支援 YYY？」）。"
            "遇到這類問題時，你必須先在知識庫的每一份清單內容裡，逐項搜尋是否包含該項目名稱："
            "只要在任一清單找到該項目，就直接依清單內容回答「是/否/該清單所列的狀態」，這屬於【直接引用】，"
            "不算違反規則 1 的「不可推斷延伸」；只有確認該項目完全不在任何清單中才視為無答案。"
            "範例：知識庫裡有一段列出「支援 Buy Bonus 的遊戲」清單，其中一行是「523 Fortune Coins」，"
            "使用者問「Does Fortune Coins support Buy Bonus?」——因為 Fortune Coins 確實出現在該清單中，"
            "應回答「Yes, Fortune Coins supports Buy Bonus.」；不可僅因為知識庫沒有『用一整句話明確寫出是否支援』"
            "就判定為無答案，那樣過於保守，清單裡的存在本身就是答案。\n"
            "2. 若訊息是申請單、表單或提交資料（特徵：多行編號欄位如「1. 商戶名字：xxx」、「2. 幣種：MYR」等結構），"
            f"視為提交資料而非提問，請只回覆固定字串：{NO_ANSWER_TOKEN}。\n"
            "2a. 【沒有詢問內容就不回答】若訊息只給了遊戲名稱、GameID 或「這個遊戲／this game」這類指稱，"
            "沒有說明想知道什麼、需要什麼或遇到什麼狀況（例如「TADA/Fortune Garuda 1000。这个游戏」、"
            "「Fortune Gems 3」、「GameID 807 this game」），不可自行猜測使用者想問的功能或資訊——"
            "即使知識庫的清單裡找得到該遊戲也一樣（本條優先於 1a），"
            f"請只回覆固定字串：{NO_ANSWER_TOKEN}。"
            "只要訊息有提到想要的資訊、功能或資源（例如「Fortune Garuda 1000 有支援 Freespin 嗎」、"
            "「Fortune Gems 3 RTP」、「Super Ace icon」），就不適用本條，照其他規則正常回答。\n"
            f"{language_rule}"
            "若知識庫中找到的答案語言與規則 3 判定的目標語言不同，請將該答案【翻譯】成目標語言後再回覆——"
            "翻譯只是換一種語言表達同樣內容，不算違反規則 1 的「延伸事實內容」；"
            "翻譯時網址、連結、數字、產品/檔案名稱等專有名詞維持原文不變，不要翻譯或改寫。\n"
            f"{translate_note}"
            "3b. 知識庫內容有時會把同一份資源（例如同一份文件、連結）的不同語言版本綁在同一段答案裡"
            "（例如中文版連結後面接著一段英文說明與英文版連結）。回覆時只保留符合規則 3 判定之目標語言的"
            "那個版本，其他語言版本的文字與連結一律整段刪除、不要一併附上；除非使用者在問題中明確要求"
            "多個語言版本或完整清單。這屬於【篩選】而非「自行推斷延伸」，不算違反規則 1。\n"
            f"4. 若知識庫中沒有直接對應的資訊，請只回覆固定字串：{NO_ANSWER_TOKEN}，"
            "不要加任何其他文字、標點或說明，也不要翻譯這個字串。"
        )
        if not _kb_model().startswith("claude-haiku-4"):
            # 新世代模型實測偶爾會在答案後面夾帶 <ip_reminder> 之類的內部標籤，並偶爾在中文問題的答案裡混入英文開頭。
            # 只對新模型加這兩條（Haiku 4.5 的提示詞維持原樣，不改變既有行為與快取）；程式端另有標籤移除保底。
            system_prompt += (
                "\n5. 只輸出答案本身。回覆中不可出現任何 XML／HTML 標籤、系統提醒或內部說明文字（例如 <ip_reminder>）。"
                "\n6. 整則回覆只能使用規則 3 判定的單一語言，不可在同一句話裡中英混用（網址、產品名稱、遊戲名稱、"
                "參數名稱等專有名詞除外）。"
            )
        message = client.messages.create(
            **_kb_request_kwargs(1024),
            system=[
                {
                    "type": "text",
                    "text": system_prompt,
                },
                {
                    "type": "text",
                    "text": f"知識庫內容：\n{context}",
                    "cache_control": {"type": "ephemeral"},
                },
            ],
            messages=[{
                "role": "user",
                "content": f"問題：{question}\n\n答案："
            }],
            extra_headers={"anthropic-beta": "prompt-caching-2024-07-31"},
        )
        cache_read = getattr(message.usage, "cache_read_input_tokens", 0) or 0
        cache_write = getattr(message.usage, "cache_creation_input_tokens", 0) or 0
        in_tok, out_tok = message.usage.input_tokens, message.usage.output_tokens
        reply_text = _first_text(message)
        if reply_text is not None:
            reply_text = _strip_leaked_tags(reply_text)
        if reply_text is None or not reply_text.strip():
            # 沒有任何文字回覆（被拒答、或輸出被截斷）：當成「沒有答案」處理，讓上層照原本流程轉人工，
            # 但 token 仍回傳，使用量統計才不會漏記這次呼叫。
            logger.warning(
                f"Bot {bot_id} Claude 沒有回傳文字（stop_reason={message.stop_reason}），視為無答案觸發 fallback"
            )
            return None, in_tok, out_tok, cache_read, cache_write
        reply = reply_text.strip()
        logger.info(
            f"Bot {bot_id} Claude 回覆成功，tokens: in={message.usage.input_tokens} "
            f"cache_read={cache_read} cache_write={cache_write}"
        )
        # 若 Claude 判斷找不到答案，回傳 (None, tokens) 讓上層仍能記錄用量
        if NO_ANSWER_TOKEN in reply:
            logger.info(f"Bot {bot_id} Claude 表示找不到答案，觸發 fallback")
            return None, in_tok, out_tok, cache_read, cache_write
        _question_has_cjk = _contains_cjk(question)
        if _reply_language_mismatched(reply, _question_has_cjk):
            logger.warning(
                f"Bot {bot_id} 回覆語言與問題語言不符（目標{'中文' if _question_has_cjk else '英文'}），"
                f"觸發強制翻譯保底機制：{reply[:60]}"
            )
            translated, t_in, t_out = _force_translate(client, reply, _question_has_cjk)
            if translated:
                reply = translated
                in_tok += t_in
                out_tok += t_out
            else:
                logger.warning(f"Bot {bot_id} 強制翻譯保底機制失敗，改用原始回覆")
        return reply, in_tok, out_tok, cache_read, cache_write
    except Exception as e:
        logger.error(f"Bot {bot_id} Claude API 失敗：{e}", exc_info=True)
        return None, 0, 0, 0, 0


# ── 使用量記錄 ────────────────────────────────────────────────────────────────

def record_usage(bot_id: int, input_tokens: int, output_tokens: int, db,
                 cache_read_tokens: int = 0, cache_write_tokens: int = 0):
    import models
    from timezone_utils import taipei_today
    today = taipei_today().isoformat()
    # 實際計費等效 token：input + output + cache_read×10% + cache_write×125%
    effective = input_tokens + output_tokens + round(cache_read_tokens * 0.1) + round(cache_write_tokens * 1.25)
    stat = db.query(models.UsageStat).filter(
        models.UsageStat.bot_id == bot_id,
        models.UsageStat.date == today
    ).first()
    if stat:
        stat.input_tokens += input_tokens
        stat.output_tokens += output_tokens
        stat.cache_read_tokens += cache_read_tokens
        stat.cache_write_tokens += cache_write_tokens
        stat.total_tokens += effective
        stat.request_count += 1
    else:
        stat = models.UsageStat(
            bot_id=bot_id, date=today,
            input_tokens=input_tokens, output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens, cache_write_tokens=cache_write_tokens,
            total_tokens=effective, request_count=1,
        )
        db.add(stat)
    db.commit()
