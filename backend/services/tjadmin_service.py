"""
tjadmin 外部客服 API 串接（查輸贏回覆功能專用）。

依據平台人員提供的《tjadmin 外部客服 API 文件》：
- 1.2 節 HMAC-SHA256 簽章規則
- 3. API 1：玩家帳號查詢（GET /api/external/v1/player-account）
- 6. API 4：玩家近 7 日每日遊戲 RTP（GET /api/external/v1/player-rtp）

查詢參數固定用 `name`（廠商在訊息裡提供的通常是玩家名/帳號代碼，不會知道內部的純數字
aid，也不會給完整帳號），文件裡的 API 2（修改後台密碼）與 `account` 查詢方式都不在這個
功能的範圍內；API 4 改用 `aid` 查詢——這是 API 1 回應裡本來就有的欄位，直接沿用不需要
使用者另外提供。
"""
import hashlib
import hmac
import logging
import re
import time
from urllib.parse import quote

import requests

logger = logging.getLogger(__name__)

_PLAYER_ACCOUNT_PATH = "/api/external/v1/player-account"
_PLAYER_RTP_PATH = "/api/external/v1/player-rtp"


def _sign(method: str, path: str, raw_query: str, api_key: str):
    """依文件 1.2 節規則計算 (hash, timeslot)：
    timeslot = floor(unix秒/300)；message = method\\npath\\nrawQuery\\ntimeslot；
    hash = lowercase_hex(HMAC-SHA256(key=完整64字元金鑰, message))。"""
    timeslot = str(int(time.time() // 300))
    message = f"{method}\n{path}\n{raw_query}\n{timeslot}"
    hash_hex = hmac.new(api_key.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()
    return hash_hex, timeslot


def query_player_by_name(base_url: str, key_id: str, api_key: str, name: str, timeout: int = 30):
    """呼叫 API 1（玩家帳號查詢），查詢參數固定用 name（前綴模糊比對）。
    回傳 (rows, error)：成功時 error 為 None，rows 是回應的 rows 陣列（可能是空清單，代表查無此人）；
    請求失敗（例外、非 200、或伺服器回傳的 error 訊息）時 rows 為 None，error 是簡短錯誤說明。"""
    raw_query = f"name={quote(name, safe='')}"
    hash_hex, _ = _sign("GET", _PLAYER_ACCOUNT_PATH, raw_query, api_key)
    url = f"{base_url.rstrip('/')}{_PLAYER_ACCOUNT_PATH}?{raw_query}"
    try:
        resp = requests.get(
            url, headers={"X-Key-Id": key_id, "X-Hash": hash_hex}, timeout=timeout
        )
        if resp.status_code != 200:
            return None, f"HTTP {resp.status_code}"
        data = resp.json()
        return data.get("rows", []), None
    except Exception as e:
        logger.error(f"[tjadmin] 查詢玩家帳號失敗 name={name}: {e}")
        return None, str(e)


def query_player_rtp(base_url: str, key_id: str, api_key: str, aid, timeout: int = 50):
    """呼叫 API 4（玩家近 7 日每日遊戲 RTP），依 aid（來自 API 1 回應）查詢。
    回傳 (summary, error)：成功時 error 為 None，summary 是回應裡最外層的 summary 物件
    （含 rtp 等欄位，7 日內完全無下注時 summary.rtp 會是 None，呼叫端需自行判斷）；
    請求失敗（例外、非 200，含查無此玩家的 404）時 summary 為 None，error 是簡短錯誤說明。
    文件建議此 API 對下注量大的玩家回應較慢；實際發生過下注量大的玩家在 30 秒內
    read timeout（HTTPSConnectionPool ... Read timed out）導致轉人工，因此拉長到 50 秒，
    與 API 1（查詢近2日淨值，見 query_player_by_name）的 30 秒分開，不共用同一個值。"""
    raw_query = f"aid={aid}"
    hash_hex, _ = _sign("GET", _PLAYER_RTP_PATH, raw_query, api_key)
    url = f"{base_url.rstrip('/')}{_PLAYER_RTP_PATH}?{raw_query}"
    try:
        resp = requests.get(
            url, headers={"X-Key-Id": key_id, "X-Hash": hash_hex}, timeout=timeout
        )
        if resp.status_code != 200:
            return None, f"HTTP {resp.status_code}"
        data = resp.json()
        return data.get("summary"), None
    except Exception as e:
        logger.error(f"[tjadmin] 查詢玩家RTP失敗 aid={aid}: {e}")
        return None, str(e)


# ── 觸發判斷與帳號擷取（純文字規則，不用 AI，比較穩定可預期）────────────────────

# 這批關鍵字取自廠商實際回報的多種「查輸贏/查是否正常」問法（中英文混雜），
# 只要訊息命中任一個，就會嘗試往下擷取玩家帳號、呼叫 API 查詢；擷取不到帳號時
# 直接轉人工（不會因為誤觸發而查錯資料，頂多是白白略過這次自動判斷機會）。
_NETWIN_TRIGGER_WORDS = (
    "abnormal", "fraud", "fraudulent", "normal or not", "log normal", "win normal",
    "normal kah", "winning is valid", "winnings are valid", "winning valid",
    "betting is normal", "bet history normal", "activity is normal", "bet is normal",
    "正常嗎", "正常吗", "是否正常", "下注是否正常", "投注是否正常",
    "arbitrage betting", "异常投注", "異常投注", "投注异常", "投注異常",
    "投注是否异常", "投注是否異常",
    "异常偏高", "異常偏高", "盈利是否异常", "盈利是否異常", "套利行为", "套利行為",
    "是否异常", "是否異常", "是否有异", "是否有異", "betting activity",
    "投注检查", "投注檢查", "连续爆奖", "連續爆獎",
    "投注是否有问题", "投注是否有問題", "投注是否有对赌", "投注是否有對賭",
    "any irregularities", "any cross betting", "bets are normal",
    "bets are unusual", "bet is unusual", "是否有对赌", "是否有對賭",
    "存在异常", "存在異常", "异常刷水", "異常刷水", "投注行为", "投注行為",
    "suspicious betting", "opposite betting",
    "bet of this player is valid", "bet is valid", "bets are valid",
    "返奖是否正确", "返獎是否正確", "返奖是否正常", "返獎是否正常",
    "任何异常", "任何異常", "any illegal", "round is legit", "rounds are legit",
)


def detect_netwin_query_request(text: str) -> bool:
    """訊息是否可能是在問「這個玩家/這筆下注/這筆贏分正不正常」，決定要不要往下擷取帳號、查API。"""
    lower = text.lower()
    return any(kw.lower() in lower for kw in _NETWIN_TRIGGER_WORDS)


# 具體欄位標籤（依優先順序）：Player ID / 玩家ID / Member username / Game Account / User ID /
# 用戶ID / Player。「Player:」刻意放在最後——有些廠商會同時列「Player: 暱稱」與
# 「User ID: 帳號」兩行，前者是玩家顯示名稱、不是可查詢的帳號（查了會 zero_match），
# 後者才是實際帳號，所以具體的 XxxID 類標籤要排在籠統的「Player:」之前，才能優先擷取
# 到正確帳號。同理，「用戶ID：」也必須是 _LABELED_PATTERNS 裡的明確規則（優先於下方
# 規則 3 泛用的「會員：」標籤）——「查詢會員 : 暱稱」+「用戶ID : 帳號」同時出現時，
# 「會員」是顯示暱稱、「用戶ID」才是實際帳號，若靠規則 3 依行掃描（找到「會員：」就
# 直接回傳）會在還沒掃到「用戶ID：」那一行前就先錯誤地回傳暱稱。
# 「玩家ID：」這種中文字直接接英文 ID（無空格）的寫法，不能用泛用 _GENERIC_ID_RE 的
# \bid 比對到——Python 的 \w／\b 把中文字也視為單字字元，「家」和「I」之間沒有字界，
# 所以需要獨立列一條明確比對「玩家」+ID 的規則。
# 兩個英文字之間的分隔詞用 [\s_-]*（可以是空白、底線或連字號、也可以完全沒有），
# 涵蓋「Player ID」「Player_ID」「Player-ID」「PlayerID」這幾種常見寫法——底線同樣
# 是\w字元，跟中文字一樣會讓 _GENERIC_ID_RE 的 \bid 找不到字界，所以直接在這裡的
# 具體標籤放寬分隔詞，而不是去動泛用規則（避免放寬泛用規則後誤抓到「遊戲ID」這類
# 不是玩家帳號的欄位）。「member's username」這種所有格寫法額外加一段可省略的
# 「's」/「’s」（直引號/彎引號皆可）；捕獲群組 [A-Za-z0-9_]+ 本身在遇到「@」就會
# 停止比對，所以「K2817843157298307@api-2882.game」這種帳號後面帶 @網域 的完整
# account 格式，會自然只擷取到「@」前面的 name 部分，不需要額外處理。
_LABELED_PATTERNS = (
    re.compile(r'player[\s_-]*id\s*[:：]\s*[\"\x27“”‘’「」]?\s*([A-Za-z0-9_]+)', re.IGNORECASE),
    # 「会员ID：」「會員ID：」（會員編號當帳號用）。「会员」與「ID」之間沒有字界，泛用 \bid 規則比不到，
    # 也不符合下方「會員(號)：」標籤（中間夾了 ID），所以獨立列一條。
    re.compile(r'[会會][员員][\s_-]*id\s*[:：]\s*[\"\x27“”‘’「」]?\s*([A-Za-z0-9_]+)', re.IGNORECASE),
    re.compile(r'玩家[\s_-]*id\s*[:：]\s*[\"\x27“”‘’「」]?\s*([A-Za-z0-9_]+)', re.IGNORECASE),
    re.compile(r"member(?:'s|’s)?[\s_-]*username\s*[:：]\s*[\"\x27“”‘’「」]?\s*([A-Za-z0-9_]+)", re.IGNORECASE),
    re.compile(r'game[\s_-]*account\s*[:：]\s*[\"\x27“”‘’「」]?\s*([A-Za-z0-9_]+)', re.IGNORECASE),
    re.compile(r'user[\s_-]*id\s*[:：]\s*[\"\x27“”‘’「」]?\s*([A-Za-z0-9_]+)', re.IGNORECASE),
    re.compile(r'用[户戶][\s_-]*id\s*[:：]\s*[\"\x27“”‘’「」]?\s*([A-Za-z0-9_]+)', re.IGNORECASE),
    # 「UID:」（User ID 縮寫）。前面用負向 lookbehind 而非 \b：「玩家UID：」這種中文字直接相接
    # 的寫法 \b 判斷不出字界，但仍要排除 GUID: 之類英數字緊接在前的字。
    re.compile(r'(?<![A-Za-z0-9_])uid\s*[:：]\s*[\"\x27“”‘’「」]?\s*([A-Za-z0-9_]+)', re.IGNORECASE),
    # 「Username :」（單獨的 username 欄位，Member username 已在上面優先比對）。
    re.compile(r'(?<![A-Za-z0-9_])user[\s_-]*name\s*[:：]\s*[\"\x27“”‘’「」]?\s*([A-Za-z0-9_]+)', re.IGNORECASE),
    re.compile(r'\bplayer\s*[:：]\s*[\"\x27“”‘’「」]?\s*([A-Za-z0-9_]+)', re.IGNORECASE),
)
# 泛用「ID：」／中文「帳號：」「會員：」「用戶：」標籤（比對到單獨的帳號欄位，例如
# 「ID : QOGABAE011O2」或「玩家賬號 : 2n3401167716」，含簡繁「帳/賬/帐」與「號/戶/户」
# 各種寫法，「玩家」前綴可省略；「會員/会员」「用戶/用户」同樣視為帳號標籤——不用
# search 整段文字比對「查詢會員：」/「詢會員：」這種前面還有其他字的寫法，只要
# 「會員：」/「会员：」/「用戶：」/「用户：」本身有比對到即可，前綴文字不影響）。
# 「會員/用戶」後面可再接一個可省略的「號/号」（例如「會員號：」「会员号：」），
# 涵蓋「會員」當「會員帳號」用、又習慣在後面補一個「號」字的寫法——若沒有這個可省略
# 群組，「会员号：M53152724」會因為「会员」跟冒號中間卡了一個「号」字而比對不到。
# 但要排除掉 Kiosk ID／理帳號／理會員／理用戶這種代理帳號欄位——那不是玩家帳號，在下方
# extract_account() 依行掃描時透過 _KIOSK_LINE_MARKERS 排除，而不是在這裡直接比對整段
# 文字，避免「代理帳號：xxx」這種同樣含「帳號」字樣的代理欄位被誤當成玩家帳號。
# 「Bet ID／Round ID／Game ID／Ticket ID／Order ID／Transaction ID／Wager ID」是注單／局號／
# 遊戲等編號、不是玩家帳號（19 碼的 Bet ID 會被當成帳號去查 API 而 zero_match），一併排除。
_NON_ACCOUNT_ID_PREFIXES = ("kiosk", "agent", "bet", "round", "game", "ticket", "order", "transaction", "wager")
_GENERIC_ID_RE = re.compile(
    "".join(f"(?<!{w}{sep})" for w in _NON_ACCOUNT_ID_PREFIXES for sep in (" ", "_", "-"))
    + r'\bid\s*[:：]\s*[\"\x27“”‘’「」]?\s*([A-Za-z0-9_]+)', re.IGNORECASE)
_CHINESE_ACCOUNT_LABEL_RE = re.compile(
    r'(?:玩家)?(?:帳號|賬號|账号|帐号|帳戶|賬戶|账户|帐户|會員(?:號)?|会员(?:号)?|用戶(?:號)?|用户(?:号)?)'
    r'\s*[:：]\s*[\"\x27“”‘’「」]?\s*([A-Za-z0-9_]+)'
)
_GENERIC_ACCOUNT_PATTERNS = (_GENERIC_ID_RE, _CHINESE_ACCOUNT_LABEL_RE)
# 特定廠商固定格式：帳號包在全形【】內，且可能出現在句子中間（非獨立一行），
# 例如「麻烦查询【 3027agent578315539 】於【JILI - 棋牌】近7日的投注是否...」。
# 只比對【】內「純英數字（含底線）」的內容——「JILI - 棋牌」這種含中文/空格/連字號的
# 內容不會命中，天然排除掉同句其他用【】標示的欄位（如遊戲名稱）。
_BRACKETED_ACCOUNT_RE = re.compile(r'【\s*([A-Za-z0-9_]{6,20})\s*】')
# 客服工單編號（例如 ZF 範本訊息結尾「/ZF195/JILI/CS Lee【ZN83671T】」），格式跟帳號一樣是
# 6-20 碼英數字，會被上面的【】規則或下方整行／第一段保底規則誤當成玩家帳號（拿去查 API 只會
# zero_match，不會回錯答案，但會讓該格式的訊息永遠走不到自動回覆），所以候選字串一律先排除。
_TICKET_CODE_RE = re.compile(r'^Z[NW]\d+[A-Z]?$')
# 整行就是一個獨立代碼：6-20 碼英數字（含底線少見但保留彈性），且訊息本身沒有明確欄位標籤時的保底規則。
# 帳號本身不會含括號，比對前先把兩端可能的括號（含只殘留一邊的情況，例如複製訊息時漏帶
# 開頭的「(」只剩結尾「)」）與常見標點一併去掉，避免「0mi512052838)」這種殘留括號的帳號
# 被括號擋住比對不到。
_BARE_LINE_RE = re.compile(r'^[A-Za-z0-9]{6,20}$')
_BARE_LINE_STRIP_CHARS = ",.;:()[]{}（）「」【】"
# 純數字候選字串原則上排除（通常是注單編號/局號/Ticket，不是帳號），但廠商偶爾也會用
# 純數字當帳號（例如「075413691352」）。實際看到的純數字帳號長度都跟英數混合帳號一樣
# 落在 11-13 碼，而局號/注單號這類編號明顯長很多（例如「2419159666000100547」有19碼），
# 兩者長度區間目前沒有重疊，用長度上限做區分：≤14 碼的純數字視為可能帳號、放行；
# 超過則視為局號/注單號類編號、繼續排除。
_MAX_NUMERIC_ACCOUNT_LEN = 14

_KIOSK_LINE_MARKERS = (
    "kiosk", "理账号", "理帳號", "理賬號", "理帐号", "理帳戶", "理賬戶", "理账户", "理帐户",
    "理会员", "理會員", "理用户", "理用戶",
)


def extract_account(text: str):
    """從訊息裡擷取玩家帳號候選字串（給 API 的 name 參數用）。
    依序嘗試：1. 具體欄位標籤（Player ID / Member username / Player）
             2. 全形【】包住的純英數字帳號（特定廠商固定格式，帳號可能在句子中間；排除客服工單編號）
             3. 泛用 ID 標籤／中文「帳號：」「會員：」「用戶：」標籤（排除 Kiosk/理帳號/理會員/理用戶那一行）
             4. 整行只有一個 6-20 碼英數字代碼（先去除頭尾括號/標點）；純數字時僅接受 14 碼以內
                （超過視為注單編號/局號/Ticket，不是帳號）
             5. 上一步整行比對不到時，改取該行以空白分隔後的「第一段」是否符合同樣格式
                （帳號本身不會有空白，常見於帳號後面用空白加註代理/暱稱等備註）
    找不到時回傳 None，呼叫端應視為「偵測到查詢意圖但擷取不到帳號」，直接轉人工。"""
    for pat in _LABELED_PATTERNS:
        m = pat.search(text)
        if m:
            return m.group(1)
    for m in _BRACKETED_ACCOUNT_RE.finditer(text):
        if not m.group(1).isdigit() and not _TICKET_CODE_RE.match(m.group(1)):
            return m.group(1)
    for line in text.splitlines():
        low = line.lower()
        if any(marker in low or marker in line for marker in _KIOSK_LINE_MARKERS):
            continue
        for pat in _GENERIC_ACCOUNT_PATTERNS:
            m = pat.search(line)
            if m:
                return m.group(1)
    for line in text.splitlines():
        candidate = line.strip().strip(_BARE_LINE_STRIP_CHARS)
        if (_BARE_LINE_RE.match(candidate)
                and not (candidate.isdigit() and len(candidate) > _MAX_NUMERIC_ACCOUNT_LEN)
                and not _TICKET_CODE_RE.match(candidate)):
            return candidate
    # 帳號本身不會有空白：若整行不是純帳號代碼（上一步比對失敗），但用空白分隔後的
    # 「第一段」本身符合帳號格式，視為候選帳號——常見於廠商在帳號後面用空白加註代理/
    # 暱稱等備註，例如「2wf247934084 - mgmpt53」。刻意排在整行比對「之後」（優先權較低），
    # 只在整行比對不到時才用，避免影響原本就能整行比對到的既有案例。
    # 這條規則比整行比對更鬆（只需要「第一段」符合，不要求整行），額外要求候選字串要
    # 同時含英文字母與數字（純英文單字不算），避免訊息裡剛好有某一行是以一般英文單字
    # 開頭（例如訊息本身用「please help check...」開頭）時被誤判成帳號——目前看到的
    # 實際帳號範例都是英數混合，沒有純英文或純數字的情況。
    for line in text.splitlines():
        tokens = line.strip().split()
        if not tokens:
            continue
        candidate = tokens[0].strip(_BARE_LINE_STRIP_CHARS)
        if (_BARE_LINE_RE.match(candidate) and not candidate.isdigit()
                and not candidate.isalpha() and not _TICKET_CODE_RE.match(candidate)):
            return candidate
    return None
