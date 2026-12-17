"""
後台白名單自動處理服務
使用同步 httpx.Client 直接呼叫後台 API，在 asyncio.to_thread 執行緒中執行。
"""
import re
import logging
import os
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

SITE_BASE = os.getenv("WHITELIST_SITE_BASE", "https://wb-api4.jlfafafa3.com")
SITE_USER = os.getenv("WHITELIST_SITE_USER", "TESTwhitelist")
SITE_PASS = os.getenv("WHITELIST_SITE_PASS", "Igs22995048")

# 新後台（tj-report）：單頁應用＋JSON REST API（/api/auth/login 取 JWT、/api/api-catalog/options 取廠商清單、
# /api/ip-whitelist 新增／附加 IP），跟上面舊後台的表單流程完全不同，由 run_whitelist_sync_new 處理。
# 此帳號只有白名單功能權限，帳密預設值直接寫在程式內（也可用環境變數覆蓋）。
NEW_SITE_BASE = os.getenv("WHITELIST_NEW_SITE_BASE", "https://tj-report.jlfafafa2.com")
NEW_SITE_USER = os.getenv("WHITELIST_NEW_SITE_USER", "TESTwhitelist")
NEW_SITE_PASS = os.getenv("WHITELIST_NEW_SITE_PASS", "@Igs22995048")

# 內部後台系統網址（逗號分隔，可設定多個），訊息中出現即視為強烈的「後台白名單」信號。
# 未設定（空字串）時規則三完全不啟用，不影響既有規則一/規則二的判斷。
_ADMIN_DOMAINS = [
    d.strip().lower() for d in os.getenv("WHITELIST_ADMIN_DOMAINS", "").split(",") if d.strip()
]

_BO_KEYWORDS = [
    "whitelist bo ip", "bo ip", "backend ip", "whitelist bo",
    "加白后台ip", "加白后台", "後台ip",
    "加白後台", "whitelist backend",
    "backoffice ip whitelist", "backoffice ip", "backoffice whitelist",
    "后台過白", "后台过白", "後台白名單",
]
_API_EXCLUDE = ["api ip", "api whitelist", "加白api", "api white", "apiip",
                "api加白", "api 加白", "api白名单", "api白名單", "api 白名单", "api 白名單"]
# 上面只認「api」跟「ip／白名單」相連的寫法；廠商也常用「for API CALLBACK」「回调IP」這類說法指 API 白名單，
# 而帳號欄位寫「username BO」又會讓規則二誤認成後台白名單，所以這類用途說明也要排除。
# 邊界用 ASCII 字母判斷（不用 \b：\b 把中文字也當成單字字元，「for API的」會比不中）。
_API_CONTEXT_RE = re.compile(
    r'(?<![a-z])api(?![a-z])[\s_\-]*call[\s_\-]*back'
    r'|(?<![a-z])call[\s_\-]*back[\s_\-]*(?:api|ip)(?![a-z])'
    r'|(?<![a-z])for\s+(?:the\s+|our\s+)?api(?![a-z])'
    r'|api\s*回[调調]'
    r'|回[调調]\s*(?:ip(?![a-z])|白名)',
    re.IGNORECASE,
)
_IP_RE = re.compile(r'\b(?:\d{1,3}\.){3}\d{1,3}\b')

# 寬鬆規則：白名單 + 後台 + IP 三個概念各自出現（不需相鄰／連續字串），繁簡中文＋英文皆適用
# "加白" 是「加入白名單」的口語簡稱，涵蓋規則一固定詞組沒對到的順序（例如「後台加白」，
# 規則一只認「加白後台」這個順序）。
_WHITELIST_WORDS = ["白名單", "白名单", "whitelist", "加白"]
_BACKEND_WORDS = ["後台", "后台", "backend", "backoffice", "kiosk"]
# "bo" 為 backoffice 常見縮寫，僅 2 個字母不能用一般子字串比對（會誤判 about/box/labor 等字），
# 改用單字邊界比對，確保只匹配獨立出現的 "bo"（前後為空白/標點或字串起訖）
_BO_ABBR_RE = re.compile(r'\bbo\b', re.IGNORECASE)


def _has_backend_indicator(text: str, lower: str) -> bool:
    return any(w in lower for w in _BACKEND_WORDS) or bool(_BO_ABBR_RE.search(text))

# 疑問句型態排除：避免「單純在詢問流程/現況」的訊息被寬鬆規則誤判為提交申請
# 注意：「？」「?」純符號不放在這兩個清單裡——它們可能只是格式誤植（例如某欄位
# 打錯格式變成 "IPv4: ? 1.2.3.4"），只有出現在整句「結尾」才視為疑問句，
# 出現在句子中間不算（見 _looks_like_question 的結尾判斷）。
_QUESTION_MARKERS_CJK = [
    "怎麼", "怎么", "如何", "流程", "查一下", "查下", "查詢一下", "查询一下",
    "能否", "可以嗎", "可以吗", "是不是", "有沒有", "有没有", "請問", "请问",
    "麻煩問", "麻烦问", "幫忙查", "帮忙查",
]
_QUESTION_MARKERS_EN = [
    "how to", "how do i", "how can i", "could you check", "can you check",
    "please check", "would like to know",
]

# 規則四（放寬，僅群組開啟「Bo白名單添加放寬」時套用）：
# 訊息含「標籤：帳號」格式的行（例如 "Jili : JK481A_MYR"），不限定標籤詞，
# 用來涵蓋只說「whitelist IP」卻沒提「後台」兩個字的口語化請求。
_LABELED_ACCOUNT_RE = re.compile(r'[:：]\s*[A-Za-z0-9][A-Za-z0-9_\-]{3,}')


def _looks_like_question(text: str) -> bool:
    lower = text.lower()
    if any(m in text for m in _QUESTION_MARKERS_CJK):
        return True
    if any(m in lower for m in _QUESTION_MARKERS_EN):
        return True
    # 「?」「？」只有出現在整句結尾才視為疑問句，避免句中孤立問號（格式誤植）誤判
    stripped = text.strip()
    if stripped.endswith('?') or stripped.endswith('？'):
        return True
    return False


def detect_whitelist_request(text: str, relaxed: bool = False) -> bool:
    lower = text.lower()
    if any(kw in lower for kw in _API_EXCLUDE) or _API_CONTEXT_RE.search(text):
        return False

    has_ip = bool(_IP_RE.search(text))
    if not has_ip:
        return False

    # 規則一：既有的連續詞組比對（優先，較嚴謹）
    if any(kw in lower for kw in _BO_KEYWORDS):
        return True

    # 規則二：白名單 + 後台 三個概念各自出現即可（不需相鄰），但排除疑問句型態
    if (any(w in lower for w in _WHITELIST_WORDS)
            and _has_backend_indicator(text, lower)
            and not _looks_like_question(text)):
        return True

    # 規則三：訊息含內部後台系統網址（環境變數 WHITELIST_ADMIN_DOMAINS 設定時才啟用）。
    # 網址本身辨識度已足夠高，不需再額外要求「白名單」字樣同時出現；仍排除疑問句型態。
    if _ADMIN_DOMAINS and any(d in lower for d in _ADMIN_DOMAINS) and not _looks_like_question(text):
        return True

    # 規則四：白名單字樣 + 帳號標籤格式（無需「後台」字樣），僅該群組開啟放寬開關時生效
    if (relaxed
            and any(w in lower for w in _WHITELIST_WORDS)
            and _LABELED_ACCOUNT_RE.search(text)
            and not _looks_like_question(text)):
        return True

    return False


_ACCOUNT_LABEL_WORDS_EN = ("username", "user", "id")
_ACCOUNT_LABEL_CHARS_CJK = ("帳", "账")

# 訊息結尾常見的客套/簽名字樣：掃描邏輯改為「遇到 IP 行跳過繼續掃」後，
# 需要排除這些單獨成行的詞，避免被誤判成帳號 token。
_CLOSING_STOPWORDS = {
    "thanks", "thank you", "thankyou", "regards", "best regards", "br",
    "cheers", "sincerely", "best", "kind regards", "many thanks",
    "谢谢", "謝謝", "多謝", "多谢", "辛苦了", "拜托", "拜託", "感謝", "感谢",
}


def _label_looks_like_account_field(label: str) -> bool:
    """判斷標籤是否「像」帳號欄位（含手誤容錯），排除 Product/Site/Game 等明顯不相關欄位。"""
    label = label.strip()
    if not label:
        return False
    if any(c in label for c in _ACCOUNT_LABEL_CHARS_CJK):
        return True
    label_lower = label.lower()
    import difflib
    return any(
        difflib.SequenceMatcher(None, label_lower, known).ratio() >= 0.6
        for known in _ACCOUNT_LABEL_WORDS_EN
    )


def parse_whitelist_request(text: str) -> tuple[Optional[str], list[list[str]], list[str]]:
    """
    回傳 (vendor_code, list_of_username_parts, ip_list)
    list_of_username_parts 可能含多組（訊息內多個代理帳號）
    """
    # 冒號後只允許同一行內的空白（[ \t]*，不含換行），避免像「Username : 」後面
    # 沒有接值、實際帳號在下一行（甚至是編號清單）時，\s* 跨行吃掉換行符，
    # 誤把下一行開頭的字元（例如「1. JK142_MYR」的 "1"）當成 value 擷取出來，
    # 導致後續「掃描 label 之後的行」邏輯從被截斷的行中段開始，抓不到正確帳號。
    # 值的擷取群組要求「第一個字元必須是英數字」（不能是空白），避免像「Username : 」
    # 後面沒接真正的值、只剩下行尾空白時，仍誤判成「已擷取到值」（哪怕值只是空白字元），
    # 導致明明沒有同行值、應該落到下方逐行掃描分支的情況被錯誤攔截。
    _USERNAME_RE = re.compile(
        r'(?:Username|代理[帐账]号|User(?:name)?|后台帐号|帳號|后台账号|商[户戶]|ID)'
        r'[ \t]*[：:][ \t]*([A-Za-z0-9][A-Za-z0-9_\-，, \t]*'
        r'(?:[/／][ \t]*[A-Za-z0-9][A-Za-z0-9_\-，, \t]*)*)',
        re.IGNORECASE
    )
    _TOKEN_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_\-]{3,}$')
    # 斜線分隔的帳號寫法（例如「ZF849_sbogool / sbogool」）；整段只能由帳號字元與斜線組成，
    # 排除網址、「/ZF849/JILI/CS ...」這類簽名行
    _SLASH_LIST_RE = re.compile(
        r'[A-Za-z0-9][A-Za-z0-9_\-]*(?:\s*[/／]\s*[A-Za-z0-9][A-Za-z0-9_\-]*)+')
    # 行內（非整行）尋找帳號 token 用：處理「標籤 帳號」以空白分隔、無冒號的格式
    # （例如 "代理账号/Username Ogpro_WANTOKBET777P_MYR"），此時整行含中英文標籤文字
    # 不會符合 _TOKEN_RE 的整行比對，需改用 findall 抓出行內獨立的帳號 token。
    _TOKEN_FINDALL_RE = re.compile(r'\b[A-Za-z0-9][A-Za-z0-9_\-]{3,}\b')

    def _extract_account_tokens(value: str) -> list[str]:
        """從可能以逗號（全形/半形）分隔多個帳號的字串中，取出所有符合帳號格式的 token。
        斜線分隔時只取含底線/破折號的多段帳號，避免「/ sbogool」這種單一詞彙比對到錯誤廠商。"""
        tokens = []
        for part in re.split(r'[，,]\s*', value.strip()):
            part = part.strip()
            if not part or part.lower() in _CLOSING_STOPWORDS:
                continue
            if _TOKEN_RE.match(part):
                tokens.append(part)
            elif _SLASH_LIST_RE.fullmatch(part):
                tokens.extend(
                    sub for sub in re.split(r'\s*[/／]\s*', part)
                    if _TOKEN_RE.match(sub) and re.search(r'[_\-]', sub)
                )
        return tokens

    all_usernames: list[str] = []

    # 用 finditer 找出訊息裡「所有」符合標籤格式的帳號（同一則訊息可能有多組
    # 重複的「代理账号/Username：xxx」區塊，例如多個代理各自一段申請內容）
    matches = list(_USERNAME_RE.finditer(text))
    if matches:
        for _m in matches:
            # 斜線兩側都沒有多段帳號時，沿用「只取斜線前那一段」
            all_usernames.extend(
                _extract_account_tokens(_m.group(1))
                or _extract_account_tokens(re.split(r'[/／]', _m.group(1))[0])
            )
        # 找最後一個 label 之後的行，若像帳號格式（英數底線，含逗號分隔多帳號）也納入；
        # 遇到 IP 行跳過但繼續掃描後續行，因為帳號清單不一定都排在 IP 之前
        rest = text[matches[-1].end():]
        for line in rest.splitlines():
            line = line.strip()
            if not line:
                continue
            if _IP_RE.search(line):
                continue
            if line.lower() in _CLOSING_STOPWORDS:
                continue
            # 只有含底線/破折號的多段格式才信任，避免像 "JILI" 這種單一品牌/遊戲
            # 名稱單獨成行時被誤判成帳號
            if re.search(r'[_\-]', line):
                all_usernames.extend(_extract_account_tokens(line))
    else:
        # 無法辨識的標籤格式：逐行掃描
        # 1. 「像帳號的標籤 : 帳號（可逗號分隔多個）」格式（標籤打錯字，如 USWER、Usre 等仍容錯解析；
        #    但 Product/Site 這類明顯與帳號無關的標籤不納入，避免誤判）
        # 2. 單獨一行、看起來像帳號的行（純英數字加底線/破折號，不含空白，可逗號分隔多個）
        # 遇到 IP 行只跳過該行、不中止整體掃描，因為帳號清單可能排在 IP 之後
        _skip_phrases = set(_BO_KEYWORDS) | set(_API_EXCLUDE) | set(_WHITELIST_WORDS) | set(_BACKEND_WORDS)
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            if _IP_RE.search(line):
                continue
            if line.lower() in _skip_phrases or line.lower() in _CLOSING_STOPWORDS:
                continue
            if "：" in line or ":" in line:
                label, value = re.split(r'[：:]', line, maxsplit=1)
                # 標籤像帳號欄位（含手誤容錯）→ 直接信任；
                # 標籤不像帳號欄位時，只有當值本身是「多段」格式（含底線/破折號，
                # 例如 Con99_VCEM_MYR）才信任，因為真實帳號幾乎都是多段組成，
                # 可排除 Product/Site 這類標籤後面接單一詞彙（如 "Jili"）的情況。
                if _label_looks_like_account_field(label) or re.search(r'[_\-]', value):
                    all_usernames.extend(_extract_account_tokens(value))
                continue
            # 無標籤（或標籤與帳號間只用空白、無冒號分隔）：只信任含底線/破折號的多段格式
            # token（例如 TitanSW39_AZ_THB），避免像 "JILI" 這種單一品牌/遊戲名稱被誤判成帳號；
            # 用 findall 而非整行比對，才能處理「代理账号/Username Ogpro_WANTOKBET777P_MYR」
            # 這種標籤與帳號同一行、無冒號分隔的格式（整行含中英文標籤文字無法整行比對成功）。
            if re.search(r'[_\-]', line):
                for tok in _TOKEN_FINDALL_RE.findall(line):
                    if ('_' in tok or '-' in tok) and tok.lower() not in _CLOSING_STOPWORDS:
                        all_usernames.append(tok)

    all_parts = []
    for u in all_usernames:
        parts = [p for p in re.split(r'[_\-]', u) if p]
        if parts:
            all_parts.append(parts)

    vendor_code = all_parts[0][0].upper() if all_parts else None
    ips = _IP_RE.findall(text)
    return vendor_code, all_parts, ips


def _resolve_vendor(all_vendors: list, username_parts: list[str], allowed_vendor_prefixes: list = None,
                    forced_vendor_name: str = None) -> tuple[Optional[str], Optional[str], bool]:
    """從後台廠商清單（[(id, name), ...]）比對出這次要加白的廠商。舊後台與新後台共用同一套比對邏輯。

    回傳 (matched_id, matched_name, rejected)：
    - 比對成功且通過群組廠商驗證：(id, name, False)
    - 無法確定廠商：(None, None, False)
    - 廠商不在群組「允許廠商清單」內：(None, None, True)
    """
    matched_id = None
    matched_name = None

    # 分隔符號感知比對：前綴 P 允許廠商名稱 == P、P_* 或 P-*
    # 避免 "ON9" 誤放行 "On9gaming"（沒有分隔符號，屬於不同廠商）
    def _vendor_matches(vendor_upper: str, prefix_upper: str) -> bool:
        return (
            vendor_upper == prefix_upper
            or vendor_upper.startswith(prefix_upper + '_')
            or vendor_upper.startswith(prefix_upper + '-')
        )

    def _disambiguate_by_allowed(candidates):
        """多筆候選歧義時，嘗試用群組「白名單廠商驗證」允許清單篩選出唯一一筆。"""
        if not allowed_vendor_prefixes:
            return None
        filtered = [
            c for c in candidates
            if any(_vendor_matches(c[1].upper(), p.strip().upper()) for p in allowed_vendor_prefixes)
        ]
        return filtered[0] if len(filtered) == 1 else None

    if forced_vendor_name:
        # ── 單一總代理模式：跳過帳號比對，直接精確比對廠商名稱（忽略大小寫）──
        exact_matches = [
            (api_id, name) for api_id, name in all_vendors
            if name.strip().upper() == forced_vendor_name.strip().upper()
        ]
        logger.info(f"[Whitelist] 單一總代理模式：目標='{forced_vendor_name}'，找到 {len(exact_matches)} 筆")
        if len(exact_matches) == 1:
            matched_id, matched_name = exact_matches[0]
            logger.info(f"[Whitelist] 單一總代理模式匹配：id={matched_id}, name={matched_name}")
        else:
            logger.error(f"[Whitelist] 單一總代理模式無法確定廠商 '{forced_vendor_name}'（{len(exact_matches)} 筆），中止")
    else:
        # ── Step 4：逐段比對廠商名稱 ──────────────────────
        full_username = '_'.join(username_parts).upper()
        prev_candidates = []

        for i in range(1, len(username_parts) + 1):
            prefix = '_'.join(username_parts[:i]).upper()
            candidates = [
                (api_id, name)
                for api_id, name in all_vendors
                if name.upper() == prefix or name.upper().startswith(prefix + '_')
            ]
            logger.info(f"[Whitelist] 前綴 '{prefix}'：找到 {len(candidates)} 筆")

            if len(candidates) == 1:
                matched_id, matched_name = candidates[0]
                logger.info(f"[Whitelist] 唯一匹配：id={matched_id}, name={matched_name}")
                break
            elif len(candidates) == 0:
                # fallback：從上一輪候選中篩選完整帳號以該廠商名稱為前綴的
                fallback = [
                    (api_id, name)
                    for api_id, name in prev_candidates
                    if full_username == name.upper() or full_username.startswith(name.upper() + '_')
                ]
                logger.info(f"[Whitelist] 前綴 '{prefix}' 無匹配，fallback 候選：{[(n) for _, n in fallback]}")
                if len(fallback) == 1:
                    matched_id, matched_name = fallback[0]
                    logger.info(f"[Whitelist] Fallback 唯一匹配：id={matched_id}, name={matched_name}")
                else:
                    picked = _disambiguate_by_allowed(fallback)
                    if picked:
                        matched_id, matched_name = picked
                        logger.info(f"[Whitelist] Fallback 依群組允許清單消歧：{matched_name}")
                    else:
                        logger.error(f"[Whitelist] Fallback 無法確定廠商（{len(fallback)} 筆），中止")
                break
            else:
                # 候選 ≥2 筆：優先用群組「允許廠商清單」消歧（明確設定，優先權最高）；
                # 清單解不出唯一結果時，才退而用 Transfer / Seamless 段數猜測當最後 fallback
                # （同品牌前綴僅差這兩條線，依帳號段數判斷：3 段含幣別視為 Transfer，2 段視為 Seamless）
                picked = _disambiguate_by_allowed(candidates)
                if picked:
                    matched_id, matched_name = picked
                    logger.info(f"[Whitelist] 候選 {len(candidates)} 筆，依群組允許清單消歧：{matched_name}")
                    break
                suffixes = {name.upper()[len(prefix):].lstrip('_-') for _, name in candidates}
                if suffixes == {"TRANSFER", "SEAMLESS"}:
                    seg_count = len(username_parts)
                    target_suffix = "TRANSFER" if seg_count >= 3 else ("SEAMLESS" if seg_count == 2 else None)
                    if target_suffix:
                        pick = next((c for c in candidates if c[1].upper().endswith(target_suffix)), None)
                        if pick:
                            matched_id, matched_name = pick
                            logger.info(
                                f"[Whitelist] Transfer/Seamless 消歧：帳號共 {seg_count} 段 → 判定為 {matched_name}"
                            )
                            break
            prev_candidates = candidates

        # ── Step 4b：第二層 fallback — 廠商名稱為帳號第一段的前綴（取最長匹配）
        if not matched_id:
            first_segment = username_parts[0].upper()
            prefix_matches = [
                (api_id, name)
                for api_id, name in all_vendors
                if first_segment.startswith(name.upper()) and len(name) > 1
            ]
            if prefix_matches:
                # 取廠商名稱最長的那一筆（最精確）
                best = max(prefix_matches, key=lambda x: len(x[1]))
                # 確認沒有其他同長度的競爭者
                best_len = len(best[1])
                same_len = [x for x in prefix_matches if len(x[1]) == best_len]
                logger.info(f"[Whitelist] 第二層 fallback：第一段='{first_segment}'，候選={[(n) for _, n in prefix_matches]}，最長={best[1]}")
                if len(same_len) == 1:
                    matched_id, matched_name = best
                    logger.info(f"[Whitelist] 第二層 fallback 匹配：id={matched_id}, name={matched_name}")
                else:
                    picked = _disambiguate_by_allowed(same_len)
                    if picked:
                        matched_id, matched_name = picked
                        logger.info(f"[Whitelist] 第二層 fallback 依群組允許清單消歧：{matched_name}")
                    else:
                        logger.error(f"[Whitelist] 第二層 fallback 最長匹配有歧義（{[n for _, n in same_len]}），中止")
            else:
                logger.error(f"[Whitelist] 廠商無法確定，前10筆：{all_vendors[:10]}")

        # ── Step 4c：廠商名稱各段中是否有任一段等於帳號第一段 ──────────
        if not matched_id:
            first_seg = username_parts[0].upper()
            segment_matches = [
                (api_id, name)
                for api_id, name in all_vendors
                if first_seg in [s.upper() for s in re.split(r'[_\-]', name)]
            ]
            logger.info(f"[Whitelist] Step4c 段落比對：first_seg='{first_seg}'，候選={[n for _, n in segment_matches]}")
            if len(segment_matches) == 1:
                matched_id, matched_name = segment_matches[0]
                logger.info(f"[Whitelist] Step4c 唯一匹配：id={matched_id}, name={matched_name}")
            elif len(segment_matches) > 1:
                best = max(segment_matches, key=lambda x: len(x[1]))
                same_len = [x for x in segment_matches if len(x[1]) == len(best[1])]
                if len(same_len) == 1:
                    matched_id, matched_name = best
                    logger.info(f"[Whitelist] Step4c 最長匹配：id={matched_id}, name={matched_name}")
                else:
                    picked = _disambiguate_by_allowed(same_len)
                    if picked:
                        matched_id, matched_name = picked
                        logger.info(f"[Whitelist] Step4c 依群組允許清單消歧：{matched_name}")
                    else:
                        logger.error(f"[Whitelist] Step4c 歧義（{[n for _, n in same_len]}），中止")

        # ── Step 4c-2：廠商名稱後綴比對（帳號第一段是廠商名稱的結尾，
        # 兩者間無底線/破折號分隔時適用，例如帳號 "TR1_xxx" 對應廠商 "TitanTR1"）──
        if not matched_id:
            first_seg = username_parts[0].upper()
            suffix_matches = [
                (api_id, name)
                for api_id, name in all_vendors
                if name.upper().endswith(first_seg) and len(name) > len(first_seg)
            ]
            logger.info(f"[Whitelist] Step4c-2 後綴比對：first_seg='{first_seg}'，候選={[n for _, n in suffix_matches]}")
            if len(suffix_matches) == 1:
                matched_id, matched_name = suffix_matches[0]
                logger.info(f"[Whitelist] Step4c-2 唯一匹配：id={matched_id}, name={matched_name}")
            elif len(suffix_matches) > 1:
                picked = _disambiguate_by_allowed(suffix_matches)
                if picked:
                    matched_id, matched_name = picked
                    logger.info(f"[Whitelist] Step4c-2 依群組允許清單消歧：{matched_name}")
                else:
                    logger.error(f"[Whitelist] Step4c-2 後綴比對有歧義（{[n for _, n in suffix_matches]}），中止")

        # ── Step 4c-3：廠商名稱前綴比對（帳號第一段是廠商名稱的開頭，
        # 兩者間無底線/破折號分隔時適用，例如帳號 "HWTYBMSTR_xxx" 對應廠商 "HWTYBMSTRMYR"）。
        # 取「最短」且唯一者：避免帳號簡寫剛好也是另一個更長廠商名稱的前綴子集時誤判
        # （例如 first_seg="HWTYBMSTR" 同時是 "HWTYBMSTRMYR" 與 "HWTYBMSTR1to1MYR" 的前綴，
        # 正確答案是最短、最貼近的 "HWTYBMSTRMYR"）──
        if not matched_id:
            first_seg = username_parts[0].upper()
            prefix_affix_matches = [
                (api_id, name)
                for api_id, name in all_vendors
                if name.upper().startswith(first_seg) and len(name) > len(first_seg)
            ]
            logger.info(f"[Whitelist] Step4c-3 前綴比對：first_seg='{first_seg}'，候選={[n for _, n in prefix_affix_matches]}")
            if prefix_affix_matches:
                shortest = min(prefix_affix_matches, key=lambda x: len(x[1]))
                shortest_len = len(shortest[1])
                same_len = [x for x in prefix_affix_matches if len(x[1]) == shortest_len]
                if len(same_len) == 1:
                    matched_id, matched_name = shortest
                    logger.info(f"[Whitelist] Step4c-3 唯一匹配：id={matched_id}, name={matched_name}")
                else:
                    picked = _disambiguate_by_allowed(same_len)
                    if picked:
                        matched_id, matched_name = picked
                        logger.info(f"[Whitelist] Step4c-3 依群組允許清單消歧：{matched_name}")
                    else:
                        logger.error(f"[Whitelist] Step4c-3 最短匹配有歧義（{[n for _, n in same_len]}），中止")

    if not matched_id:
        return None, None, False

    # ── Step 4d：群組廠商白名單驗證 ──────────────────────────────
    if allowed_vendor_prefixes:
        upper_name = matched_name.upper()
        if not any(_vendor_matches(upper_name, p.strip().upper()) for p in allowed_vendor_prefixes):
            logger.warning(f"[Whitelist] 廠商 '{matched_name}' 不在群組允許清單 {allowed_vendor_prefixes}，拒絕")
            return None, None, True
        logger.info(f"[Whitelist] 廠商驗證通過：'{matched_name}' 符合允許清單")
    return matched_id, matched_name, False


def run_whitelist_sync(username_parts: list[str], ips: list[str], allowed_vendor_prefixes: list[str] = None,
                       forced_vendor_name: str = None) -> tuple[bool, Optional[str], bool]:
    """同步 HTTP 流程，直接在 asyncio.to_thread 的執行緒中執行

    forced_vendor_name：指定時代表「單一總代理」群組模式（訊息沒有帳號，只有 IP+關鍵字），
    跳過帳號比對邏輯，直接以此名稱精確比對（忽略大小寫）廠商清單。
    """
    logger.info(f"[Whitelist] 開始（HTTP 模式）：username_parts={username_parts}, IPs={ips}, forced_vendor_name={forced_vendor_name}")

    with httpx.Client(base_url=SITE_BASE, follow_redirects=True, timeout=60) as client:
        try:
            # ── Step 1：GET 登入頁取得 session cookie ─────────
            client.get("/login")
            logger.info(f"[Whitelist] 已取得 session，cookies={dict(client.cookies)}")

            # ── Step 2：POST /do-login（不需 reCAPTCHA）───────
            login_r = client.post("/do-login", data={
                "account": SITE_USER,
                "password": SITE_PASS,
                "rememberMe": "0",
            })
            login_json = login_r.json()
            logger.info(f"[Whitelist] 登入回應：{str(login_json)[:200]}")

            if login_json.get("response", {}).get("error", -1) != 0:
                logger.error(f"[Whitelist] 登入失敗：{login_json}")
                return False, None, False
            logger.info("[Whitelist] 登入成功")

            # ── Step 3：取廠商清單 ────────────────────────────
            init_r = client.post(
                "/admin/maintenance/controller/WhiteListController",
                data={"action": "init"},
                headers={
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": f"{SITE_BASE}/admin/maintenance/white-list-ip-setting",
                },
            )
            logger.info(f"[Whitelist] WhiteListController status={init_r.status_code}, size={len(init_r.content)}")

            # 6MB+ JSON，用 regex 萃取廠商 id/name（外層 key == 內層 id 值）
            vendor_start_re = re.compile(r'"(\d+)":\{"id":\1[,}]')
            name_re_inner = re.compile(r'"name":"([^"]*)"')
            all_vendors = []
            text = init_r.text
            for mv in vendor_start_re.finditer(text):
                segment = text[mv.start(): mv.start() + 300]
                nm = name_re_inner.search(segment)
                if nm:
                    all_vendors.append((mv.group(1), nm.group(1)))
            logger.info(f"[Whitelist] 解析到廠商數：{len(all_vendors)}，前3筆：{all_vendors[:3]}")

            if not all_vendors:
                logger.error(f"[Whitelist] 廠商清單解析失敗，前300字：{init_r.text[:300]}")
                return False, None, False

            matched_id, matched_name, vendor_rejected = _resolve_vendor(
                all_vendors, username_parts, allowed_vendor_prefixes, forced_vendor_name)
            if vendor_rejected:
                return False, None, True
            if not matched_id:
                return False, None, False

            # ── Step 5：新增白名單 ────────────────────────────
            import urllib.parse
            form_list = [("form[type][]", "10"), ("form[apiId][]", matched_id)]
            for ip in ips:
                form_list.append(("form[ip][]", ip))

            save_r = client.post(
                "/admin/maintenance/white-list-ip-settingForm",
                content=urllib.parse.urlencode(form_list).encode(),
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "X-Requested-With": "XMLHttpRequest",
                },
            )
            save_json = save_r.json()
            logger.info(f"[Whitelist] 儲存回應：{str(save_json)[:300]}")

            error_code = save_json.get("response", {}).get("error", save_json.get("error", 1))
            if error_code != 0:
                msg = save_json.get("response", {}).get("message", save_json.get("msg", "unknown"))
                logger.error(f"[Whitelist] 新增失敗：{msg}")
                return False, None, False

            logger.info(f"[Whitelist] 新增成功：廠商={matched_name}, IPs={ips}")
            return True, matched_name, False

        except Exception as e:
            logger.error(f"[Whitelist] 例外：{e}", exc_info=True)
            return False, None, False


def _new_site_error(resp) -> str:
    """新後台 API 的錯誤回應是 {"error": "..."}，取出訊息給 log 用（不含任何帳密）。"""
    try:
        data = resp.json()
        return str(data.get("error") or data)[:200]
    except Exception:
        return resp.text[:200].replace("\n", " ")


def new_site_login(client: httpx.Client) -> bool:
    """登入新後台並把 JWT 設到 client 的 Authorization header。只有 stage=full 才算登入成功；
    需要二次驗證（TOTP／Google）或強制改密碼（pwd_change）時無法自動處理，回傳 False。"""
    r = client.post("/auth/login", json={"username": NEW_SITE_USER, "password": NEW_SITE_PASS,
                                         "recaptcha_token": ""})
    if r.status_code != 200:
        logger.error(f"[Whitelist-new] 登入失敗：HTTP {r.status_code}，{_new_site_error(r)}")
        return False
    data = r.json()
    if data.get("stage") != "full" or not data.get("token"):
        logger.error(f"[Whitelist-new] 登入未完成：stage={data.get('stage')}, "
                     f"required_factors={data.get('required_factors')}（需二次驗證或改密碼，無法自動處理）")
        return False
    client.headers["Authorization"] = f"Bearer {data['token']}"
    return True


def run_whitelist_sync_new(username_parts: list[str], ips: list[str], allowed_vendor_prefixes: list[str] = None,
                           forced_vendor_name: str = None) -> tuple[bool, Optional[str], bool]:
    """新後台（tj-report）版本。介面與回傳值同 run_whitelist_sync：(是否成功, 廠商名稱, 是否被群組廠商驗證拒絕)。

    流程（對應新後台「系統管理 → IP 白名單 → 新增」，對象種類＝廠商）：
    1. POST /api/auth/login 登入取得 JWT
    2. GET /api/api-catalog/options 取廠商清單（api_users：id／name），用與舊後台相同的 _resolve_vendor 比對
    3. GET /api/ip-whitelist 看該廠商是否已有白名單設定：
       - 沒有 → POST /api/ip-whitelist 建立（target_type=api）
       - 已有 → 把尚未存在的 IP 附加進原清單後 PUT（與後台畫面「新增」到已有設定的廠商時的行為一致）
       - 要加的 IP 全都已存在 → 視為成功（IP 已在白名單內）
    """
    logger.info(f"[Whitelist-new] 開始：username_parts={username_parts}, IPs={ips}, forced_vendor_name={forced_vendor_name}")
    ips = list(dict.fromkeys(ips))  # 去重並保留順序
    try:
        with httpx.Client(base_url=NEW_SITE_BASE.rstrip("/") + "/api", timeout=60, follow_redirects=True) as client:
            if not new_site_login(client):
                return False, None, False
            logger.info("[Whitelist-new] 登入成功")

            r = client.get("/api-catalog/options")
            if r.status_code != 200:
                logger.error(f"[Whitelist-new] 取廠商清單失敗：HTTP {r.status_code}，{_new_site_error(r)}")
                return False, None, False
            api_users = r.json().get("api_users") or []
            all_vendors = [(str(u["id"]), u.get("name") or "") for u in api_users
                           if u.get("id") is not None and (u.get("name") or "").strip()]
            logger.info(f"[Whitelist-new] 廠商數：{len(all_vendors)}，前3筆：{all_vendors[:3]}")
            if not all_vendors:
                return False, None, False

            matched_id, matched_name, rejected = _resolve_vendor(
                all_vendors, username_parts, allowed_vendor_prefixes, forced_vendor_name)
            if rejected:
                return False, None, True
            if not matched_id:
                return False, None, False
            target_id = next(u["id"] for u in api_users if str(u["id"]) == matched_id)

            r = client.get("/ip-whitelist")
            if r.status_code != 200:
                logger.error(f"[Whitelist-new] 取白名單清單失敗：HTTP {r.status_code}，{_new_site_error(r)}")
                return False, None, False
            existing = next((e for e in (r.json().get("entries") or [])
                             if e.get("target_type") == "api" and e.get("target_id") == target_id), None)

            if existing:
                current = existing.get("ips") or []
                to_add = [ip for ip in ips if ip not in current]
                if existing.get("status") != 1:
                    # 後台這筆設定是停用狀態：加了 IP 也不會生效，不能回報成功，交給人員處理
                    logger.error(f"[Whitelist-new] 廠商 {matched_name} 的白名單設定為停用狀態，不自動新增")
                    return False, None, False
                if not to_add:
                    logger.info(f"[Whitelist-new] IP 已全部存在：廠商={matched_name}, IPs={ips}")
                    return True, matched_name, False
                r = client.put(f"/ip-whitelist/{existing['id']}", json={
                    "ips": current + to_add, "remark": existing.get("remark") or "", "status": existing.get("status")})
            else:
                r = client.post("/ip-whitelist", json={
                    "target_type": "api", "target_id": target_id, "ips": ips, "remark": "", "status": 1})
            if r.status_code not in (200, 201, 204):
                logger.error(f"[Whitelist-new] 新增失敗：HTTP {r.status_code}，{_new_site_error(r)}")
                return False, None, False
            logger.info(f"[Whitelist-new] 新增成功：廠商={matched_name}, IPs={ips}")
            return True, matched_name, False
    except Exception as e:
        logger.error(f"[Whitelist-new] 例外：{e}", exc_info=True)
        return False, None, False
