"""
遊戲素材查詢服務（JILI / TADA）
串接同事提供的 Game Search API：
- GET /gamelist、/tada-gamelist：取得完整遊戲清單（每日快取一次）
- GET /search、/tada-search：用遊戲名稱或 GameID 查詢 Icon / Material 連結
兩個廠商的 API 結構相同，只有網址與是否有中文名稱不同，共用底層邏輯。
"""
import logging
import re
import time

import requests

logger = logging.getLogger(__name__)

GAMELIST_API = "https://jili-game-icon-finder.vercel.app/api/gamelist"
SEARCH_API = "https://jili-game-icon-finder.vercel.app/api/search"
TADA_GAMELIST_API = "https://jili-game-icon-finder.vercel.app/api/tada-gamelist"
TADA_SEARCH_API = "https://jili-game-icon-finder.vercel.app/api/tada-search"

_GAME_ASSET_KEYWORDS = ["素材", "material", "asset", "icon", "圖示", "圖標", "入口圖"]

_game_list_cache = {"data": None, "fetched_at": 0.0}
_tada_game_list_cache = {"data": None, "fetched_at": 0.0}
_CACHE_TTL_SECONDS = 24 * 3600  # 對方每日 09:36 GMT+8 更新資料，快取 24 小時即可

# 獨立成一個詞的純數字（前後不緊連其他英文字母、數字，或中文字元），視為 Game ID 候選。
# 排除條件原本只排除英文字母/數字，沒有排除中文字元，導致中文日期用語裡夾雜的數字（例如
# 「2026年09月01日」的「09」「01」、「10月13日」的「13」）會被誤判成獨立的 GameID，答非所問。
_GAME_ID_TOKEN_RE = re.compile(r'(?<![A-Za-z0-9一-鿿㐀-䶿])\d{1,6}(?![A-Za-z0-9一-鿿㐀-䶿])')
# 明確寫「GameID」/「ID」後面緊接的數字，即使沒有空格（例如 "GameID49"）也視為候選——
# 這種情況數字緊貼在英文字母後面，不會被上面那條規則抓到，需要另外處理。
_GAME_ID_PREFIXED_RE = re.compile(r'game\s*id\s*[:#]?\s*(\d{1,6})(?!\d)', re.IGNORECASE)

# 找 GameID 候選之前，先把網址、常見日期格式整段從文字裡移除——這幾種情境裡的數字前後緊貼的
# 是空白/斜線/句點等符號，不會被上面的詞界排除規則擋掉，但實際上根本不是在講 GameID：
# - 網址路徑裡的數字片段（例如 Google Drive 連結 ".../u/2/folders/13fPBS..." 裡的 "2"）
# - 中文日期「2026年09月01日」（雖然已被中文字元排除規則擋掉大部分，這裡再擋一次做雙重保險）
# - 英文月份縮寫+日期「Jul. 21」「Sep. 01 2026」這種數字前面緊貼月份名稱、後面只接空白的格式
# - 常見數字日期格式「2026-09-01」「09/01/2026」
_URL_RE_FOR_GAME_ID = re.compile(r'https?://\S+', re.IGNORECASE)
_DATE_STRIP_PATTERNS = (
    re.compile(r'\d{2,4}年\d{1,2}月\d{1,2}日'),
    re.compile(r'\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?\s+\d{1,2}(?:,?\s+\d{2,4})?\b',
               re.IGNORECASE),
    re.compile(r'\b\d{1,4}[-/]\d{1,2}[-/]\d{1,4}\b'),
    # 行首的條列編號「1.」「2、」「3)」（後面不是數字，避免吃掉「1.5」開頭的小數）。實際發生過：
    # 廠商用 1.～8. 條列活動問題，編號被當成 GameID 1/2/4/5/6，回了一串不相干的遊戲素材。
    re.compile(r'(?m)^[ \t]*\d{1,2}[.、)）](?!\d)'),
    # 圖片尺寸「300*300」「300x300」「300×300」（兩側可有空白）與「300px」「300像素」：實際發生過
    # 「請問有海王彩金素材圖嗎？ 300*300的」，尺寸的 300 剛好等於 Fortune Gems 3 的 GameID。
    re.compile(r'\d+\s*[*×xX]\s*\d+'),
    re.compile(r'\d+\s*(?:px|像素)', re.IGNORECASE),
    # 小數／版本號（1.5、v2.0.1）與百分比（50%）：數字前後是符號，不會被詞界規則擋掉。
    re.compile(r'\d+(?:\.\d+)+'),
    re.compile(r'\d+\s*%'),
    # 時間「16:00」「16:00:20」：轉貼工單時常帶時間戳，冒號兩側的數字不會被詞界規則擋掉。實際發生過
    # 「2026-12-18 16:00:20 …不愿意配合提供相关素材确认」，時間裡的 16、20 剛好是 Jungle King、
    # Bombing Fishing 的 GameID，回了兩款不相干的遊戲素材。
    re.compile(r'(?<!\d)\d{1,2}:\d{2}(?::\d{2})?(?!\d)'),
)


def _strip_urls_and_dates(text: str) -> str:
    text = _URL_RE_FOR_GAME_ID.sub(' ', text)
    for pat in _DATE_STRIP_PATTERNS:
        text = pat.sub(' ', text)
    return text


# 「素材：https://…」「Material: https://…」「素材連結：https://…」這種「標籤＋冒號＋網址」是發訊者自己
# 貼出素材連結（例如轉貼活動公告，裡面附上素材與活動頁連結），不是在索取素材。實際發生過：廠商轉貼兩則
# 活動公告問「請問接下來會有這兩個活動嗎？」，公告裡每個活動都有「素材：網址」一行，「素材」兩個字讓整則
# 被當成素材需求，還把公告裡的「超级王牌 Mr.360」配到遊戲 Super Ace Mr.360 回了一串素材。
# 判斷關鍵字前先把這種「標籤：網址」整段拿掉；訊息裡若還有其他素材字眼（例如另外問「有素材嗎」）仍會觸發。
_PROVIDED_ASSET_LINK_RE = re.compile(
    r'(?:素材|图示|圖示|圖標|图标|入口圖|入口图|海報|海报|橫幅|横幅|icons?|logos?|assets?|materials?|banners?|posters?)'
    r'(?:連結|链接|網址|网址|links?|urls?)?\s*[:：]\s*https?://\S+',
    re.IGNORECASE,
)


def _strip_provided_asset_links(text: str) -> str:
    return _PROVIDED_ASSET_LINK_RE.sub(' ', text)


def detect_game_asset_request(text: str) -> bool:
    """訊息是否含遊戲素材查詢相關關鍵字（發訊者自己貼出的「素材：網址」不算）"""
    lower = _strip_provided_asset_links(text).lower()
    return any(kw.lower() in lower for kw in _GAME_ASSET_KEYWORDS)


# 「AI基本資訊」（基本資訊知識庫）的需求關鍵字閘門：訊息沒命中就完全不呼叫 AI、也不回覆，避免 AI 問答
# 關閉的群組裡每一則一般聊天都去打一次 AI，或被誤回「轉人工」。命中後才交給基本資訊知識庫 AI 判斷。
# 中文沒有單字邊界問題，直接子字串比對；英文用單字邊界，避免 logo 命中 logout/logon、
# icon 命中 iconic 之類的字。
#
# 範圍：除了純素材（ICON／LOGO／宣傳／大獎素材），也涵蓋廠商常問、答案固定的「遊戲基本資料」——
# 遊戲清單／排行、試玩、官網、API／串接文件、貨幣、地區限制、語言、時區。基本資訊知識庫 AI 的提示詞
# （ai_service._call_claude 的 asset_mode）範圍要跟這份清單一致，否則閘門放行了、AI 卻因為
# 「不是素材」一律回無解答。中文簡繁都列；每個中文詞也附對應英文（英文用單字邊界比對）。
# 已被其他詞涵蓋的就不重複列（例如「遊戲素材」「大獎素材」含「素材」、「熱門遊戲清單」含
# 「遊戲清單」、「遊戲官網」含「官網」、「遊戲入口圖」含「入口圖」）。
_ASSET_KB_CJK_KEYWORDS = (
    # 素材
    "素材", "圖示", "图示", "圖標", "图标", "入口圖", "入口图", "海報", "海报", "橫幅", "横幅",
    "遊戲image", "游戏image", "大獎影片", "大奖影片", "大獎圖片", "大奖图片",
    # 遊戲清單／排行
    "遊戲清單", "游戏清单", "遊戲列表", "游戏列表",
    "遊戲排名", "游戏排名", "遊戲排行", "游戏排行",
    # 試玩／官網
    "遊戲試玩", "游戏试玩", "試玩連結", "试玩链接",
    "官網", "官网", "官方網站", "官方网站",
    # API／串接文件
    "api文件", "api文檔", "api文档", "串接文件", "串接文檔", "串接文档",
    # 貨幣
    "貨幣支援", "货币支援", "货币支持", "貨幣清單", "货币清单", "貨幣列表", "货币列表",
    "支援貨幣", "支援货币", "支持货币",
    # 地區／國家限制
    "地區限制", "地区限制", "國家限制", "国家限制",
    "阻擋哪些國家", "阻挡哪些国家", "阻擋地區", "阻挡地区",
    "限制哪些地區", "限制哪些地区", "限制哪些國家", "限制哪些国家",
    "阻擋哪些地區", "阻挡哪些地区",
    # IP 限制（「前台地區限制」已被「地區限制」涵蓋，不重複列）
    "ip限制", "ip阻擋", "ip阻挡",
    # 語言
    "語言支援", "语言支援", "语言支持", "語言列表", "语言列表",
    "語系支援", "语系支援", "语系支持", "語系列表", "语系列表",
    "支援語言", "支援语言", "支持语言", "支援語系", "支援语系", "支持语系",
    # 時區
    "api時區", "api时区", "後台時區", "后台时区",
)
_ASSET_KB_EN_FRAGMENTS = (
    r'icons?', r'logos?', r'assets?', r'materials?', r'banners?', r'posters?', r'artworks?', r'thumbnails?',
    r'game[\s_-]*images?',
    r'game[\s_-]*lists?', r'gamelists?', r'(?:top|popular|hot)[\s_-]*games?',
    r'game[\s_-]*rank(?:ing)?s?',
    r'(?:jackpot|big[\s_-]*win)[\s_-]*(?:videos?|images?|pictures?|photos?)',
    r'game[\s_-]*(?:trials?|demos?)', r'demo[\s_-]*(?:links?|urls?|sites?|websites?)', r'trial[\s_-]*links?',
    r'official[\s_-]*(?:web)?sites?',
    r'api[\s_-]*(?:docs?|documents?|documentation)', r'integration[\s_-]*(?:docs?|documents?|documentation)',
    r'currency[\s_-]*(?:support|lists?)', r'supported[\s_-]*currenc(?:y|ies)',
    r'region(?:al)?[\s_-]*restrictions?', r'country[\s_-]*restrictions?',
    r'(?:restricted|blocked)[\s_-]*(?:countries|regions?)', r'geo[\s_-]*(?:blocking|restrictions?)',
    r'(?:countr(?:y|ies)|regions?)[\s_-]*(?:(?:are|is)[\s_-]*)?(?:blocked|restricted)', r'msg104',
    r'ip[\s_-]*(?:restrictions?|block(?:ing|ed)?)',
    r'languages?',
    r'api[\s_-]*time[\s_-]*zones?', r'(?:backend|back[\s_-]*office|bo)[\s_-]*time[\s_-]*zones?',
)
_ASSET_KB_EN_RE = re.compile(r'\b(?:' + '|'.join(_ASSET_KB_EN_FRAGMENTS) + r')\b', re.IGNORECASE)


def detect_asset_kb_request(text: str) -> bool:
    """訊息是否像在索取遊戲素材或遊戲基本資料（見上方清單說明），用來決定要不要呼叫基本資訊知識庫 AI。"""
    text = _strip_provided_asset_links(text)
    lower = text.lower()
    if any(kw in lower for kw in _ASSET_KB_CJK_KEYWORDS):
        return True
    return bool(_ASSET_KB_EN_RE.search(text))


def find_games_by_id(text: str, game_list: list) -> list[str]:
    """從訊息中擷取獨立的純數字 token，在本地遊戲清單中做『精確』GameID 比對（不經 AI 猜測，避免誤判成其他相似遊戲）。
    回傳比對到的 **Game ID 字串**清單（不是名稱！刻意保留數字，之後直接用 ID 查詢 search API 才是精確比對；
    若轉換成名稱再查詢，對方 API 的名稱模糊比對可能誤配到名稱相似的其他遊戲，例如 "Charge Buffalo" 被誤配到
    "3 Charge Buffalo"）。JILI/TADA 通用。"""
    if not game_list:
        return []
    valid_ids = {str(g.get("game_id")) for g in game_list if g.get("game_id") is not None}
    cleaned = _strip_urls_and_dates(text)
    ids = []
    for tok in _GAME_ID_TOKEN_RE.findall(cleaned) + _GAME_ID_PREFIXED_RE.findall(cleaned):
        if tok in valid_ids and tok not in ids:
            ids.append(tok)
    return ids


def find_games_by_exact_name(text: str, game_list: list) -> list[str]:
    """在訊息文字裡直接尋找『完全等於清單中某款遊戲全名』的子字串（不分大小寫、要求完整詞界），
    比呼叫 AI 做語意比對更可靠：只要訊息裡真的出現了完整的遊戲名稱文字，一定能抓到，不受 AI
    對開頭相同、後面多字的相似名稱（例如同時有 Devil Fire / Devil Fire Twins / Devil Fire
    Bonu$ Coin）判斷不穩定的影響——實測發現同一句「Devil Fire」在不同措辭下，AI 語意比對有時
    仍會誤選成其他相似變體，改用確定性的文字比對才能穩定解決。

    先照原名稱（含空格）比對；比對不到時，再把訊息文字與遊戲名稱都拿掉所有空白後比對一次
    （例如訊息打成 "DevilFire" 沒有空格），涵蓋常見的打字習慣差異。忽略空格比對沒辦法用完整
    詞界判斷，理論上訊息裡剛好有其他文字黏在一起、又剛好拼出遊戲名稱時可能誤判，但機率極低。

    若同一段文字同時比對到多個名稱、且其中某些名稱只是另一個較長名稱的子字串（例如訊息裡出現
    "Coin of Lightning 2"，比對時 "Coin of Lightning" 和 "Coin of Lightning 2" 都會命中），
    只保留最長、最完整的那個，避免把使用者提到的同一款遊戲拆成兩個結果。

    找不到任何完全相符的名稱時回傳空清單，由呼叫端改用 AI 語意比對處理改述、縮寫、翻譯等
    AI才能理解、無法用純文字比對找到的情況。

    比對前會先把網址整段移除：忽略空白比對這一段曾經在真實訊息裡誤判過——一則活動公告裡的網址
    網域「jlfafafa3.com」，去空白後剛好包含「fafafa」這個子字串，被誤判成遊戲「Fa Fa Fa」，
    答非所問。網址裡的文字不會是真正在講遊戲名稱，先移除可以同時避免這種巧合。"""
    if not game_list:
        return []
    text = _URL_RE_FOR_GAME_ID.sub(' ', text)
    lower = text.lower()
    lower_nospace = re.sub(r'\s+', '', lower)
    matched = []
    for g in game_list:
        name = (g.get("name") or "").strip()
        if not name:
            continue
        name_lower = name.lower()
        pattern = r'\b' + re.escape(name_lower) + r'\b'
        if re.search(pattern, lower):
            if name not in matched:
                matched.append(name)
            continue
        name_nospace = re.sub(r'\s+', '', name_lower)
        if name_nospace and name_nospace in lower_nospace and name not in matched:
            matched.append(name)
    return [
        name for name in matched
        if not any(name != other and name.lower() in other.lower() for other in matched)
    ]


def _fetch_cached_game_list(cache: dict, api_url: str, label: str) -> list:
    now = time.time()
    if cache["data"] is None or (now - cache["fetched_at"]) > _CACHE_TTL_SECONDS:
        try:
            resp = requests.get(api_url, timeout=20)
            resp.raise_for_status()
            cache["data"] = resp.json()
            cache["fetched_at"] = now
            logger.info(f"[{label}] gamelist 已更新，共 {len(cache['data'])} 筆")
        except Exception as e:
            logger.error(f"[{label}] 取得 gamelist 失敗：{e}")
            if cache["data"] is None:
                return []
    return cache["data"] or []


def get_cached_game_list() -> list:
    """取得 JILI 遊戲清單，24 小時內重複呼叫走記憶體快取。"""
    return _fetch_cached_game_list(_game_list_cache, GAMELIST_API, "GameAsset-JILI")


def get_cached_tada_game_list() -> list:
    """取得 TADA 遊戲清單，24 小時內重複呼叫走記憶體快取。"""
    return _fetch_cached_game_list(_tada_game_list_cache, TADA_GAMELIST_API, "GameAsset-TADA")


def _format_game_list(game_list: list) -> str:
    """組成給 AI 比對用的清單文字。有中文名稱（JILI）就附上，只有英文（TADA）就省略欄位，避免多餘的空斜線。"""
    lines = []
    for g in game_list:
        extras = [g.get("name_zh"), g.get("name_sc")]
        extras = [e for e in extras if e]
        if extras:
            lines.append(f"{g.get('game_id')}: {g.get('name')} / " + " / ".join(extras))
        else:
            lines.append(f"{g.get('game_id')}: {g.get('name')}")
    return "\n".join(lines)


def match_game_names(text: str, game_list: list) -> tuple[list[str], int, int, int, int]:
    """用 Claude 對照遊戲清單，從訊息中擷取『所有』被提到的遊戲名稱（一則訊息可能同時問多款遊戲）。
    JILI/TADA 通用，清單格式自動依是否有中文名稱調整。
    回傳 (遊戲名稱清單, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens)。"""
    from services.ai_service import get_anthropic_client

    if not game_list:
        return [], 0, 0, 0, 0

    compact_list = _format_game_list(game_list)
    system_prompt = (
        "你是一個遊戲名稱比對助手。以下是完整的遊戲清單（每行格式：GameID: 名稱，若有多語系名稱會以 / 分隔）。\n"
        "請找出使用者訊息中『以文字表示』提到的所有遊戲（訊息可能同時問到不只一款），"
        "只回覆清單中對應遊戲的英文名稱，必須完全比照清單裡的寫法，不可自行創造、翻譯、修改或猜測名稱；"
        "如果不確定訊息指的是清單中哪一款遊戲，寧可不列出，不要憑感覺猜測相近的遊戲名稱。"
        "若有多款遊戲，請用半形逗號分隔列出，例如：Fortune Gems 500,Royal Fishing。\n"
        "若使用者訊息中的遊戲名稱文字『完全等於』（不分大小寫）清單中某一款遊戲的完整名稱，"
        "必須優先回傳那個完全相符的名稱；即使清單裡還有其他開頭相同、但後面多了字的相似名稱"
        "（例如同時有 Golden Tiger、Golden Tiger II、Golden Tiger Deluxe），"
        "只要使用者訊息裡沒有額外提到那些區分字樣（如 II、Deluxe），就不要一併回傳或誤回傳那些相似"
        "名稱——例如使用者說「please provide Golden Tiger material」，應只回覆「Golden Tiger」，"
        "不可回覆「Golden Tiger II」或「Golden Tiger Deluxe」（以上僅為示範規則的假設範例，"
        "不是真實清單內容，請勿把範例裡的名稱當成清單中真的存在的遊戲）。\n"
        "訊息中若有『獨立出現的純數字』（例如單獨的 109、540），一律忽略、不要處理，"
        "那些已經由其他邏輯以 Game ID 精確比對處理，不需要你猜測對應到哪個名稱，"
        "即使那個數字剛好等於某款遊戲的 GameID，也不要因此聯想或回傳該遊戲的名稱。\n"
        "若訊息中沒有以文字提到清單裡任何一款遊戲，請只回覆固定字串：NONE，不要加任何其他文字。"
    )
    try:
        client = get_anthropic_client()
        message = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=200,
            temperature=0,
            system=[
                {"type": "text", "text": system_prompt},
                {
                    "type": "text",
                    "text": f"遊戲清單：\n{compact_list}",
                    "cache_control": {"type": "ephemeral"},
                },
            ],
            messages=[{"role": "user", "content": f"訊息：{text}\n\n遊戲名稱："}],
            extra_headers={"anthropic-beta": "prompt-caching-2024-07-31"},
        )
        name_str = message.content[0].text.strip()
        cache_read = getattr(message.usage, "cache_read_input_tokens", 0) or 0
        cache_write = getattr(message.usage, "cache_creation_input_tokens", 0) or 0
        in_tok, out_tok = message.usage.input_tokens, message.usage.output_tokens
        if not name_str or name_str.upper() == "NONE":
            return [], in_tok, out_tok, cache_read, cache_write
        names = [n.strip() for n in name_str.split(",") if n.strip()]
        return names, in_tok, out_tok, cache_read, cache_write
    except Exception as e:
        logger.error(f"[GameAsset] 比對遊戲名稱失敗：{e}", exc_info=True)
        return [], 0, 0, 0, 0


def _search(query: str, api_url: str, label: str) -> dict:
    try:
        resp = requests.get(api_url, params={"q": query}, timeout=15)
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        logger.error(f"[{label}] 搜尋遊戲失敗：{e}")
        return {"found": False, "query": query}


def search_game(query: str) -> dict:
    """呼叫 JILI search API，失敗時回傳 found=False"""
    return _search(query, SEARCH_API, "GameAsset-JILI")


def search_tada_game(query: str) -> dict:
    """呼叫 TADA search API，失敗時回傳 found=False"""
    return _search(query, TADA_SEARCH_API, "GameAsset-TADA")
