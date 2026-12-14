import asyncio
import ipaddress
import json
import re
import threading
import logging
import time
import requests
from typing import Dict
from telegram import ForceReply, Update
from telegram.ext import Application, MessageHandler, filters, ContextTypes

logger = logging.getLogger(__name__)

# ── 每人冷卻記錄（bot_id + user_id → 上次「無匹配」回應的時間戳）──────────
_no_match_ts: Dict[str, float] = {}
_COOLDOWN_SECS = 10       # 無匹配冷卻秒數
_MIN_TEXT_LEN  = 10       # 無匹配時最短回應字元數

# ── 關鍵字規則重複回覆抑制（只給「關鍵字規則」使用）──────────
# (bot_id, chat_id, 回覆內容) → [首次自動回覆時間, 時間內觸發次數]；存在記憶體，重啟／部署後歸零
_kw_reply_state: Dict[tuple, list] = {}
_KW_REPEAT_DEFAULT_MINUTES = 15
_KW_REPEAT_MAX_MINUTES = 1440


def _keyword_repeat_hit(key: tuple, window_minutes: int) -> int:
    """回傳這是時間窗內第幾次觸發同一段關鍵字回覆（2 以上）；
    0＝時間窗內沒回覆過（含功能關閉），照常回覆。"""
    state = _kw_reply_state.get(key)
    if window_minutes <= 0 or not state or time.time() - state[0] >= window_minutes * 60:
        return 0
    state[1] += 1
    return state[1]


def _remember_keyword_reply(key: tuple, window_minutes: int):
    if window_minutes <= 0:
        return
    now = time.time()
    for k, v in list(_kw_reply_state.items()):      # 順手清掉過期紀錄，避免無限成長
        if now - v[0] >= _KW_REPEAT_MAX_MINUTES * 60:
            _kw_reply_state.pop(k, None)
    _kw_reply_state[key] = [now, 1]

# 收回指令（回覆機器人自己的訊息 + 打出以下任一詞，且發送者在管理員名單內才會生效）
_UNDO_COMMANDS = {"收回", "撤回", "undo", "recall"}

_SUPPORT_TICKET_MARKERS = (
    "please provide the list below",
    "可以提供以下资料以便查询",
    "可以提供以下資料以便查詢",
)

# 客服工單常見的「遊戲」欄位標籤（如「游戏名称/Game：JILI」）
_TICKET_GAME_FIELD_RE = re.compile(r'(游戏名称|游戏|game)\s*[/／]?\s*\w*\s*[：:]', re.IGNORECASE)
# 客服工單常見的「帳號」欄位標籤（如「代理账号/Username：xxx」）
_TICKET_ACCOUNT_FIELD_RE = re.compile(
    r'(代理账号|代理帳號|账号|帳號|username|kiosk\s*id|player\s*id)\s*[/／]?\s*\w*\s*[：:]',
    re.IGNORECASE,
)
# 白名單請求一定會附上要加白的 IP，用來把白名單請求排除在「遊戲+帳號欄位＝工單」規則之外
_TICKET_IP_RE = re.compile(r'\b(?:\d{1,3}\.){3}\d{1,3}\b')

# 不含數字編號的「標籤：值」欄位行（規則四用），例如 "Brand Name: PP80"、"Callback URL : "
# 開頭用負向前瞻排除單獨一行的網址（如 "https://xxx.com/admin"）：網址本身帶協定冒號
# （"https:"）會被誤判成「標籤：值」格式（標籤=https），實際上只是單純貼出連結、不是
# 欄位標籤，需排除才不會把「網址+USER+PW+IP」這種訊息誤判成 4 行結構化表單。
# 若標籤本身包含網址（如 "Website URL: https://xxx"），標籤不是從 http 開頭，不受影響。
# 建立代理／新子代的申請單特有欄位：同時出現 2 個以上就視為申請單（不是白名單申請，交由人員處理）。
# 這類申請單常在後段附「後台加白IP」「API加白IP」，若只靠白名單關鍵字判斷會被誤當成白名單申請，
# 把整份申請單的 IP（含 API IP）全部加進後台白名單。
_AGENT_SETUP_MARKERS = (
    "层级归属", "層級歸屬", "开放币别", "開放幣別", "钱包类型", "錢包類型",
    "回调域名", "回調域名", "新子代", "子代站点", "子代站點", "配置子代",
)
# 同一種建立代理／API 串接申請單的英文版（例如 Brand Name / Domain Name / Currency / Wallet /
# Callback URL，後面常附 "Whitelist IP"）：只算「行首的欄位標籤」，同一則訊息出現 3 種以上
# 不同標籤就視為申請單。用標籤行而非單純子字串比對，是因為 currency／wallet 這種字在一般
# 對話裡也可能出現；要求 3 種以上則是因為真正的後台白名單請求通常只有帳號／類型／環境／IP。
_AGENT_SETUP_FIELD_LABEL_RE = re.compile(
    r'^\s*(brand\s*name|domain\s*name|callback\s*url|currency|wallet)\s*[：:]',
    re.IGNORECASE | re.MULTILINE,
)
_FORM_FIELD_LINE_RE = re.compile(r'^\s*(?!https?://)[^\s：:].{0,38}?[：:]\s*.*$', re.IGNORECASE)
# 出現這些字樣即視為白名單相關訊息，排除規則四，避免誤擋真正的白名單請求
_WHITELIST_SAFETY_WORDS = ("白名单", "白名單", "whitelist", "加白")

# 一定不會有知識庫答案的主題（例如詢問處理進度、要求重置密碼），
# 出現關鍵字即跳過知識庫查詢，直接 fallback 轉人工
_NO_KB_TOPIC_KEYWORDS = (
    "任何更新", "any update",
    # 詢問處理進度/處理結果：屬於個案即時狀態，知識庫是靜態文件不會有答案
    "处理结果", "處理結果", "处理进度", "處理進度", "進度", "进度",
    "重置密碼", "密碼重置", "重置密码", "密码重置",
    "reset password", "reset pw", "reset pass",
    "can't login", "cant login", "can not login", "cannot login", "can login",
    "still same", "still the same", "still cannot",
    "any abnormal betting", "suspicious bet", "any abnormalities",
    "help add",
    "無法登入", "无法登入", "還是一樣", "还是一样", "异常投注", "異常投注",
    # 引用附加圖片，AI 無法比對圖片內容
    "图中", "圖中", "截图", "截圖",
    # 活動/優惠/收費/條款：屬於即時異動內容，知識庫是靜態文件，不會反映當下狀態
    "活动", "活動", "event", "events", "t&c",
    # 維護：是否維護中/維護時間屬於即時狀態，知識庫是靜態文件，不會反映當下狀態
    "維護", "维护", "maintenance",
    # 遊戲是否下架屬於即時狀態，知識庫是靜態文件，不會反映當下狀態
    "下架",
    "please try", "do you mean", "do you means", "存在差异",
    # 引用附加圖片（圖一/圖1 等編號稱呼），AI 無法比對圖片內容
    "图一", "圖一", "图1", "圖1",
    # 賠付率/中獎頻率等玩家個案質疑，屬於即時運算結果，知識庫是靜態文件不會有答案
    "winning frequency", "win frequency", "payout rate", "payout valid", "lower down", "so high", "rate continues",
    "調整", "调整", "already used", "how can use",
    "要這個", "要这个", "是這個", "是这个", "還有這個", "还有这个", "check不到", "什麼情況", "什么情况",
    "cannot access", "can't access",
    # 需人工核實特定會員/玩家/用戶身分的個案，知識庫不會有答案
    "协助确认会员", "協助確認會員", "协助确认玩家", "協助確認玩家", "协助确认用户", "協助確認用戶",
    "玩家重新",
    # 其他機器人的自我介紹訊息，非廠商實際提問
    "this is one of our support robots", "dapat buka",
    "any abnormal bet", "member feedback",
    # 新遊戲上線時間/新帳號/白名單申請等，屬於個案即時狀態，知識庫不會有答案
    "上线新游戏", "上線新遊戲", "新遊戲上線", "normal bet", "has been enabled", "log normal",
    "新账号", "新帳號", "please whitelist", "please help whitelist",
    "这个呢", "這個呢", "bet id :", "如何查詢", "怎么算",
    "game log", "tak dapat login",
    # 個案帳號狀態/白名單協助/系統操作異常，屬於即時個案，知識庫不會有答案
    "顺便帮我", "順便幫我", "没有记录", "沒有記錄", "一直卡",
    "目前这款", "目前這款", "已停用",
    "whitelist bo", "帮忙加白", "幫忙加白", "进去查", "進去查",
    "assist to disable", "wrong wallet", "total bet是多少", "please add",
    "改代理", "有新消息", "有消息",
    "投注是否正常", "对下情况", "對下情況", "玩了多少", "assist to check",
    "记录有问题", "記錄有問題",
    "no record", "could you explain", "how many", "screenshot",
    "注单号", "注單號", "round id", "ipv6",
    "too many", "这个jackpot", "這個jackpot", "abnormal/arbitrage", "arbitrage betting",
    "查詢這局", "查询这局", "查一下为什么", "查一下為什麼", "是否正常",
    "檢查這個玩家", "检查这个玩家", "查看這個玩家", "查看这个玩家",
    "anything suspocious", "to enable", "跟这个一样", "跟這個一樣", "referring to", "this ya",
    "the legitimacy", "player's winnings", "absence of bugs", "winning amount",
    "返奖是否正确", "返獎是否正確", "对局详情", "對局詳情", "爆奖", "爆獎",
    "set bet limit", "bet limit", "apply to",
    "connection error", "for your assistance", "this whitelisted ip", "get big wins", "ratio",
    "创建总代理", "創建總代理", "建立一个", "建立一個", "之前对接", "之前對接",
    "下面创建", "下面創建", "帮忙创建", "幫忙創建", "帮忙建立", "幫忙建立",
    "关掉", "關掉", "关闭", "關閉", "打開", "打开", "啟用", "启用", "開啟", "开启",
    "invalid response", "show anything", "后台显示", "後台顯示", "any suspicious", "detail image",
    "player use", "different bet", "different agent",
    "进入后台", "進入後台", "member abnormal", "abnormal behavior", "behavior betting",
    "不见了", "不見了", "用掉了", "是免费", "是免費",
    "help me whitelist", "automatically add", "update", "provide today", "the details",
    "玩家betting", "有没有问题", "有沒有問題", "需要多久",
    "开通", "開通", "麻烦尽快", "麻煩儘快", "处理中", "處理中", "怎么判断", "怎麼判斷",
    "which currecny", "这笔赢", "這筆贏", "没有赔到", "沒有賠到", "没赔到", "沒賠到",
    "for this as", "this authorization", "did not match",
    "the issue below", "查看该玩家", "查看該玩家", "玩家说", "玩家說", "refer here",
    "not confirmed", "apply for", "異常下注", "异常下注",
    "这几局", "這幾局", "provide latest bo link", "password reset", "pw reset", "assist create",
    "是否有找到", "记录却显示", "記錄卻顯示", "need to change", "处理加白", "處理加白", "好吐",
    "有影响", "有影響", "如果他玩", "无法进入", "無法進入", "search不到",
    "要放什么", "要放什麼", "没record", "沒record", "符号", "符號", "remove",
    "reset the password", "this ip", "still unable", "協助重置", "协助重置",
    "此注单", "此注單", "符合条件", "符合條件", "收到了", "无须协助", "無須協助", "不好意思",
    "这些是不是", "這些是不是", "feed back stuck", "betting record", "wallet balance",
    "领取这些", "領取這些", "masih tak", "不会是用", "不會是用",
    "okay thank", "这个时间", "這個時間", "to search", "can setting to",
    "applicable for", "制作", "製作", "修正了",
    "單純詢問", "单纯询问", "乘多少", "为什么没有", "為什麼沒有", "assist to close",
    "怎样claim", "怎樣claim", "怎么claim", "怎麼claim", "game details", "暫時是", "暂时是",
    "oading normally", "unable to access", "right now",
    "need to whitelist", "bo whitelisted", "玩家账号", "玩家帳號",
    "help me login", "如果要", "check game detai",
    "any unsettled", "history report", "need vpn", "domain blocked", "adjust show", "this player",
    "suggest how", "you suggest", "shows this", "show this", "assist disable", "wrong details",
    "请稍等", "請稍等", "再次发生", "再次發生", "登錄不到", "登录不到", "登陆不了", "登陸不了",
    "reset bo password", "可以登录", "可以登錄", "new password", "change bo link", "update password",
    "加急", "申请加入", "申請加入", "什么通知", "什麼通知", "对外发布", "對外發布", "都不能",
    "旧数据", "舊數據",
    "for abnormal", "check this member", "发送相关", "發送相關", "更新通知",
    "disregard", "应该到期", "應該到期", "需要申请", "需要申請", "申请延长", "申請延長",
    "bet details", "what problems", "why the", "please advise", "please assist", "ipv4",
    "还是没有", "還是沒有", "whitelist this", "backoffice support", "bet history",
    "补充说明", "補充說明", "agent want to", "setup feature", "一樣沒有", "一样没有",
    "betting history", "check bet record", "这个好像", "這個好像", "查不到log",
    "重设密码", "重設密碼", "试试看", "試試看",
    "try again", "请再查看", "請再查看", "不可以使用", "is this?", "disable this",
    "不寻常", "不尋常", "是否符合", "noted on", "得到bonus", "投注检查", "投注檢查",
    "advise why", "merchant asking", "交易编号", "交易編號", "游戏编号", "遊戲編號",
    "有进展", "有進展",
    # 廠商/客服的進度追蹤、客套回覆與協助請求，屬於個案即時狀態，知識庫不會有答案
    "上述讯息", "上述訊息", "好的，谢谢", "好的，謝謝", "您好，请稍后", "您好，請稍後",
    "追踪号", "追蹤號", "协助新增", "協助新增", "协助修改", "協助修改", "协助添加", "協助添加",
    "这边确认下", "這邊確認下", "有劳贵司稍等", "有勞貴司稍等", "请稍候", "請稍候",
    "立即为您确认", "立即為您確認",
    # 回放詢問、客套回覆與加白協助，屬於個案即時狀態，知識庫不會有答案
    "中奖回放", "中獎回放", "有回放吗", "有回放嗎", "是的，谢谢", "是的，謝謝",
    "记录是正常", "記錄是正常", "进行加白", "進行加白", "noted with thanks",
    # 請求提供會員資料、等候/時間點詢問、修改協助與會員反饋，屬於個案即時狀態，知識庫不會有答案
    "提供该会员", "提供該會員", "请您稍等", "請您稍等", "上述情形",
    "什么时间点", "什麼時間點", "帮忙改成", "幫忙改成", "fair and legitimate",
    "会员反馈", "會員反饋",
    # 玩家行為判斷、請求協助查看/設置與回調地址，屬於個案即時狀態，知識庫不會有答案
    "正常游玩", "正常遊玩", "异常行为", "異常行為", "帮我们看下", "幫我們看下",
    "回调地址", "回調地址", "协助设置", "協助設置",
    # 機器人添加通知與兌換碼，屬於個案即時狀態，知識庫不會有答案
    "添加機器人", "添加机器人", "added a bot", "兑换码", "兌換碼",
    # 請收地址、額外申請、計算方式、派彩/獎勵確認、導出/訂單協助，屬於個案或即時狀態，知識庫不會有答案
    "请收地址", "請收地址", "额外申请", "額外申請", "如何计算", "如何計算",
    "派彩正确", "派彩正確", "这个奖励", "這個獎勵", "参考哪个", "參考哪個",
    "协助以下加白", "協助以下加白", "协助导出", "協助導出", "所有订单", "所有訂單",
    # 功能開放狀態詢問與後台加白，屬於即時狀態或人工作業，知識庫不會有答案
    "是否有开放", "是否有開放", "still available", "后台加白", "後台加白",
    # 協助創建／加白／申請、代理同步、最新消息、賠率與注單詳情、數值核對，屬於個案或即時狀態，知識庫不會有答案
    "协助创建", "協助創建", "加白后台", "加白後台", "协助加白", "協助加白",
    "最新消息", "代理暂未", "代理暫未", "什么类型", "什麼類型", "协助申请", "協助申請",
    "同步代理", "数值对不上", "數值對不上", "赔率", "賠率", "注单详情", "注單詳情",
    # 廠商要求稍候、告知無需協助／測試正常、查詢結算狀態，屬於應答或個案查詢，知識庫不會有答案
    "please hold on", "无需协助", "無需協助", "测试正常", "測試正常", "有结算", "有結算",
)


def _is_no_kb_topic(text: str) -> bool:
    """訊息內容屬於一定查不到知識庫答案的主題（進度詢問、密碼重置等），命中關鍵字即可（不需整句相符）"""
    lower = text.lower()
    return any(kw.lower() in lower for kw in _NO_KB_TOPIC_KEYWORDS)


# 玩家問題回報／投訴（例如「95A8656 玩家提出的问题」「玩家 95A8656 发过来的视频请检查」）
# 玩家帳號格式不固定（純英文、純數字、混合、可能含底線皆有可能），無法用格式判斷，
# 改用「提及玩家」+「需人工檢查/處理類字樣」兩組關鍵字同時出現來判斷，這類訊息本質是
# 要人工核實特定玩家的個案，知識庫不會有答案。
_PLAYER_REF_WORDS = ("玩家", "player", "顾客", "客户", "customer")
_PLAYER_CHECK_WORDS = (
    "提出", "反映", "反饋", "反馈", "請檢查", "请检查", "麻煩檢查", "麻烦检查",
    "幫忙看一下", "帮忙看一下", "視頻", "视频", "投訴", "投诉", "舉報", "举报",
    "正常嗎", "正常吗", "够力", "吐分", "賠付", "赔付", "機率", "几率",
    "reported", "complain", "complaint", "please check", "kindly check", "video", "report",
    "没有那个", "什么都没有",
)


def _is_player_report(text: str) -> bool:
    """訊息同時提及玩家與需人工檢查/處理的字樣（玩家個案問題/投訴），跳過知識庫直接轉人工。

    英文關鍵字（如 report、video）改用「獨立單字」詞界比對，不用子字串比對：
    後台帳號常見「TitanTR43_Report」這種以底線接尾綴的命名習慣（類似 _MYR 這種寫法），
    純子字串比對會誤把帳號名稱裡的 "Report" 當成「回報投訴」關鍵字，導致一般業務流程
    問題（例如問重送時間間隔）被誤判成玩家個案投訴而跳過知識庫。中文關鍵字沒有詞界
    概念，維持子字串比對。"""
    lower = text.lower()
    has_player_ref = any(
        re.search(r'\b' + re.escape(w.lower()) + r'\b', lower) if w.isascii() else w in text
        for w in _PLAYER_REF_WORDS
    )
    has_check_word = any(
        re.search(r'\b' + re.escape(w.lower()) + r'\b', lower) if w.isascii() else w in text
        for w in _PLAYER_CHECK_WORDS
    )
    return has_player_ref and has_check_word


# RTP／返獎率異常投訴（例如「近一个月该游戏返奖率有点高」）：RTP數值本身是靜態資料，
# 但「異常波動」是玩家/代理對即時狀況的質疑，屬於需人工查核的個案，知識庫不會有答案。
# 用「RTP相關詞」+「異常波動詞」同時出現才判定，不用單一關鍵字命中就攔截——避免誤擋
# 「RTP是多少」「返奖率怎麼查」這種只有RTP相關詞、沒有異常波動詞的正常知識性問題
# （這類問題需要能正常查知識庫，見先前 icon/material/rtp 改走知識庫的修正）。
_RTP_REF_WORDS = (
    "返奖率", "返獎率", "派彩率", "中奖率", "中獎率", "赢率", "贏率", "回报率", "回報率", "賠率", "赔率",
    "殺率", "杀率", "玩家贏", "玩家赢", "用戶贏", "用户赢", "代理輸", "代理输", "波動率", "波动率",
    "商戶輸", "商户输", "杀数", "殺數",
    "rtp", "payout rate", "payout", "winning rate", "win rate", "return rate",
)
_RTP_ANOMALY_WORDS = (
    "偏高", "偏低", "太高", "太低", "很高", "有點高", "有点高", "有點低", "有点低", "變高", "变高", "變低", "变低",
    "異常", "异常", "不對", "不对", "有問題", "有问题", "一直", "持續", "持续", "下降", "變差", "变差",
    "波動", "波动", "正常",
    "so high", "too high", "too low", "lower down", "rate continues", "keeps dropping", "dropping", "fluctuating",
    "normal",
)


def _is_rtp_anomaly_complaint(text: str) -> bool:
    """訊息同時提及 RTP/返獎率相關詞與異常波動詞（例如「返奖率有点高」「RTP一直很低」），
    是玩家/代理對即時波動的質疑投訴，跳過知識庫直接轉人工。只有 RTP 相關詞、沒有異常波動詞
    （例如單純問「RTP是多少」）不受影響，仍正常走知識庫查詢。"""
    lower = text.lower()
    has_rtp_ref = any(w.lower() in lower for w in _RTP_REF_WORDS)
    has_anomaly = any(w.lower() in lower for w in _RTP_ANOMALY_WORDS)
    return has_rtp_ref and has_anomaly


def _is_bare_ip_message(text: str) -> bool:
    """訊息整段內容就是單一個 IP 位址（IPv4 或 IPv6），沒有其他文字說明——
    常見於白名單流程中單獨貼出位址、沒有搭配問題描述的情況，本質不是一個提問，
    知識庫不會有答案，跳過知識庫直接 fallback。用標準庫 ipaddress 判斷，
    比自寫 regex 更能正確涵蓋各種 IPv6 縮寫格式，避免誤判或漏判。"""
    try:
        ipaddress.ip_address(text.strip())
        return True
    except ValueError:
        return False


_BARE_CODE_RE = re.compile(r'^[A-Za-z0-9]{8,}$')


def _is_bare_code_message(text: str) -> bool:
    """訊息整段內容就是單一個英數混合的代碼/單號（例如「27063759W1X8」「ACNM27063759W1X8」），
    沒有其他文字說明——常見於廠商單獨貼出訂單號/交易編號、沒有搭配問題描述的情況，
    本質不是一個提問，知識庫不會有答案，跳過知識庫直接 fallback。
    要求同時包含英文字母與數字（純英文單字或純數字不算，避免誤判成一般英文詞彙或
    純數字訊息），且長度至少 8 碼（短訊息已由既有的 10 字元門檻略過，這裡的門檻
    只是額外保險，避免誤判太短的英數縮寫）。"""
    stripped = text.strip()
    if not _BARE_CODE_RE.match(stripped):
        return False
    has_letter = any(c.isalpha() for c in stripped)
    has_digit = any(c.isdigit() for c in stripped)
    return has_letter and has_digit


# 涵蓋常見的日期/時間格式：日期部分分隔符可為 -／/／.，年月日順序不拘；
# 時間部分可有可無、可含秒數與毫秒；結尾可有 Z 或時區偏移（如 +08:00）。
_BARE_TIMESTAMP_RE = re.compile(
    r'^(\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}([ T]\d{1,2}:\d{2}(:\d{2})?(\.\d{1,6})?)?'
    r'|\d{1,2}:\d{2}(:\d{2})?(\.\d{1,6})?)'
    r'\s*(Z|UTC|GMT|[+-]\d{2}:?\d{2})?$'
)


def _is_bare_timestamp_message(text: str) -> bool:
    """訊息整段內容就是單一個時間戳記（例如「2026-08-12 12:14:52」「2026/08/12」「12:14:52」），
    沒有其他文字說明——常見於廠商單獨貼出時間點、沒有搭配問題描述的情況，本質不是一個提問，
    知識庫不會有答案，跳過知識庫直接 fallback。用正則涵蓋常見日期/時間格式的組合，只有訊息
    整段（去除頭尾空白後）完全符合格式才判定，避免誤擋「2026-08-12發生異常」這種還有其他
    文字說明的訊息。"""
    return bool(_BARE_TIMESTAMP_RE.match(text.strip()))


_BARE_MENTION_RE = re.compile(r'^@[A-Za-z0-9_]+$')


def _is_mention_only_message(text: str) -> bool:
    """訊息整段內容只由一個或多個 @帳號 組成（不限定特定帳號、tag 幾個都算），沒有其他文字
    ——本質不是提問，直接完全靜默（不回覆、不紀錄），例如「@OLDTS_service」或
    「@OLDTS_service @JiliSerivceprodbot @fh2980112」。若訊息除了 tag 還有其他實際內容
    （例如「@OLDTS_service 請問這個問題...」），則不受影響，仍正常走後續流程。"""
    tokens = text.strip().split()
    if not tokens:
        return False
    return all(_BARE_MENTION_RE.match(tok) for tok in tokens)


# 目前只設定了一套「正式環境」白名單站點（whitelist_service.SITE_BASE 只有一個網域/
# 一組登入憑證，沒有對應的測試環境站點），若廠商訊息裡明確提到測試/UAT環境，卻仍照常
# 執行白名單自動化，會把測試環境用的 IP 誤加進正式環境白名單。偵測到即完全跳過白名單
# 自動處理（連 detect_whitelist_request 都不呼叫），改走一般流程轉人工，而不是嘗試判斷
# 「這是哪個環境」再去猜對應站點——因為目前根本沒有第二套站點可以猜。
# "test"／"uat" 只有 3-4 個字母，需要單字邊界比對避免誤判到 latest/testing/contest 等字
# （比照 whitelist_service._BO_ABBR_RE 對 "bo" 縮寫的處理方式）；中文與 "staging" 較長、
# 不易在其他語境下誤判，直接子字串比對即可。
_STAGING_ENV_MARKERS = ("staging", "測試", "测试")
_STAGING_ENV_WORD_RE = re.compile(r'\b(?:test|uat)\b', re.IGNORECASE)


def _is_staging_environment_request(text: str) -> bool:
    """訊息是否提及測試／UAT 環境（用於跳過白名單自動處理，見上方常數說明）。"""
    lower = text.lower()
    return any(marker in lower for marker in _STAGING_ENV_MARKERS) or bool(_STAGING_ENV_WORD_RE.search(text))


def _is_application_form(text: str) -> bool:
    """
    偵測結構化申請表單/客服工單，符合任一即視為表單：
    1. 多行含「數字編號 + 冒號欄位」格式，例：1. 商戶名字：xxx / 2. Domain URL：xxx
       條件：至少 3 行符合「編號. 內容：值」或「編號.內容：值」格式（編號可為 1. 或 一. 二、 等中文數字）
    2. 固定的客服工單範本開頭（如「Please provide the list below」/「可以提供以下资料以便查询」），
       這類範本欄位（游戏/Game、代理账号/Kiosk ID、玩家账号/Player ID、问题）不一定有數字編號，
       但開頭語句是系統固定產生的文字，比對到即可高信心判定為表單。
    3. 同時含「遊戲」欄位標籤（游戏名称/Game：）與「帳號」欄位標籤（代理账号/Username：等）、
       且訊息中「沒有」IP 位址：這是另一種客服工單常見格式，欄位可能只有 2 行、沒有固定開頭語句，
       後面接的是自由文字的具體請求（例如重設密碼），應交由人員處理，不應讓 AI 自行回答（例如編造
       重設密碼流程）。
       白名單請求也常同時出現「游戏/Game：」「代理账号/Username：」欄位（例如「游戏名称/Game：JILI
       代理账号/Username：xxx 加白后台IP：1.2.3.4」），但一定會附上要加白的 IP，因此额外要求訊息中
       沒有 IP 位址才視為工單，避免把真正的白名單請求誤判成表單而跳過白名單處理。
    4. 多行「標籤：值」格式但沒有數字編號（例如 API 串接申請單常見的 Brand Name / Website URL /
       Callback URL / Prod API IP Address 等欄位）：至少 4 行才視為表單，且訊息中不能含白名單相關
       字樣，避免誤擋真正的白名單請求（白名單請求欄位通常也是「標籤：值」格式，但行數較少，
       且一定會出現白名單關鍵字，用關鍵字排除即可安全區分）。
    5. 建立代理／新子代申請單：同時出現 2 個以上申請單特有欄位（層級歸屬、開放幣別、錢包類型、
       回調域名、新子代…，見 _AGENT_SETUP_MARKERS）。這類申請單常附「後台加白IP」「API加白IP」，
       必須在白名單判斷之前排除，否則整份申請單的 IP 會被當成白名單申請加進後台。
    6. 同一種申請單的英文版：行首欄位標籤 Brand Name / Domain Name / Callback URL / Currency /
       Wallet 同時出現 3 種以上（見 _AGENT_SETUP_FIELD_LABEL_RE），即使含 "Whitelist IP" 欄位也視為申請單。
    """
    lower = text.lower()
    if any(marker in lower for marker in _SUPPORT_TICKET_MARKERS):
        return True
    if sum(1 for marker in _AGENT_SETUP_MARKERS if marker in text) >= 2:
        return True
    if len({re.sub(r'\s+', '', m.group(1)).lower() for m in _AGENT_SETUP_FIELD_LABEL_RE.finditer(text)}) >= 3:
        return True
    if (
        _TICKET_GAME_FIELD_RE.search(text)
        and _TICKET_ACCOUNT_FIELD_RE.search(text)
        and not _TICKET_IP_RE.search(text)
    ):
        return True
    lines = text.splitlines()
    # 符合「數字. 任意內容 ：或: 任意內容」的行；編號可以是阿拉伯數字或中文數字（一. 二、三．）
    field_line = re.compile(r'^\s*(?:\d+|[一二三四五六七八九十]+)[\.\、．]\s*.+[：:].+')
    matched = sum(1 for line in lines if field_line.match(line))
    if matched >= 3:
        return True
    if not any(w in lower for w in _WHITELIST_SAFETY_WORDS):
        matched_lenient = sum(1 for line in lines if _FORM_FIELD_LINE_RE.match(line))
        if matched_lenient >= 4:
            return True
    return False


# 純問候／感謝／道別語（不含實際問題內容）；正規化後需與整句「完全相符」才算命中，
# 避免「Hi Team, would like to ask...」這類「開頭是問候語但後面有實際問題」的訊息被誤擋
_GREETING_PHRASES = {
    # 英文問候/感謝/道別
    "hi", "hello", "hey", "yo", "hiya",
    "hi team", "hello team", "hey team", "hi all", "hello all", "hi guys", "hello guys",
    "ok", "okay", "ok thanks", "okay thanks", "got it", "noted", "understood", "roger", "received",
    "thanks", "thank you", "thank", "thanks team", "thank you team", "thank team", "thx", "ty",
    "cheers", "appreciate it", "no problem", "np", "you're welcome", "youre welcome", "welcome",
    "bye", "goodbye", "see you", "good morning", "good afternoon", "good evening", "good night",
    "great thanks", "perfect thanks", "many thanks", "thanks a lot", "thank you so much", "thank you very much",
    "noted thanks", "noted with thanks", "understood thanks", "noted thank you",
    # 英文取消/忽略前訊息（不含實際問題內容）
    "ignore", "please ignore", "kindly ignore", "ignore this", "ignore that",
    "ignore above", "ignore the above", "please disregard", "disregard", "disregard that",
    "never mind", "nevermind", "nvm", "cancel that", "cancel this",
    "hold on", "hold up", "wait", "one moment", "one sec", "give me a sec", "give me a moment",
    "let me check", "checking", "please hold", "please wait",
    "ignore thanks", "please ignore thanks", "kindly ignore thanks", "kindy ignore thanks",
    "ignore this thanks", "please disregard thanks", "never mind thanks",
    "sorry please ignore", "sorry team please ignore", "sorry ignore this", "oops please ignore",
    "sorry for the mistake", "double confirm",
    "pls ignore", "pls ignore thanks", "sorry for the mistake pls ignore thanks",
    "sorry for the mistake please ignore", "sorry for the mistake please ignore thanks",
    "may ignore", "may ignore this", "may ignore team", "may ignore thanks", "may ignore team thanks",
    # 中文問候/感謝/道別
    "好的", "收到", "明白了", "明白", "了解", "知道了", "辛苦了",
    "請忽略", "請忽略上面", "請忽略以上", "忽略上面", "忽略以上", "不用理會", "當我沒說", "取消",
    "謝謝", "谢谢", "多謝", "多谢", "感謝", "感谢", "謝謝晒", "谢谢晒", "唔該", "唔该",
    "你好", "您好", "嗨", "哈囉", "哈罗", "早安", "午安", "晚安", "再見", "再见", "拜拜",
}
# 常見道別/感謝短語常會加上 "team" 尾綴稱呼群組（如 "ok thanks team"），
# 與其窮舉所有排列組合，改為自動衍生 "{短語} team" 版本一併納入完全比對清單。
_GREETING_TEAM_SUFFIXABLE = {
    "ok", "okay", "ok thanks", "okay thanks", "thanks", "thank you",
    "got it", "noted", "understood", "roger", "received", "cheers",
    "great thanks", "perfect thanks", "many thanks", "thanks a lot",
    "bye", "goodbye", "good morning", "good afternoon", "good evening", "good night",
    "ignore", "please ignore", "kindly ignore", "disregard", "please disregard", "never mind",
    "hold on", "hold up", "wait", "one moment", "one sec",
}
_GREETING_PHRASES |= {f"{p} team" for p in _GREETING_TEAM_SUFFIXABLE}
_GREETING_NORMALIZE_RE = None


def _is_greeting_or_thanks(text: str) -> bool:
    """純問候/感謝/道別語（去除標點與大小寫後，整句需與清單完全相符才算命中）"""
    global _GREETING_NORMALIZE_RE
    import re
    if _GREETING_NORMALIZE_RE is None:
        _GREETING_NORMALIZE_RE = re.compile(r'[!！.。,，~～、?？\s]+')
    normalized = _GREETING_NORMALIZE_RE.sub(' ', text.strip().lower()).strip()
    return normalized in _GREETING_PHRASES


def _contains_ignore_keyword(text: str) -> bool:
    """訊息中只要出現「ignore」這個字（不限完整一句、不分大小寫、不需整句相符），就視為要忽略、
    不需處理，直接略過（不回覆、不記錄）。跟純問候/感謝語一樣是完全靜默的處理方式——這類訊息
    幾乎都是「請忽略我剛才那則」的意思，即使還夾雜其他文字，通常也不是真正需要回答的問題。"""
    return "ignore" in text.lower()


def _is_pure_numeric_message(text: str) -> bool:
    """訊息裡沒有任何英文字母、也沒有中文字元，但至少含一個數字（例如單純貼上的 IP 位址、
    電話號碼、單號等，像「18.143.207.15 18.139.76.215」），本質上不是一個問題，
    跟純問候/感謝語一樣完全靜默略過（不回覆、不記錄）。"""
    if re.search(r'[A-Za-z]', text) or re.search(r'[一-鿿㐀-䶿]', text):
        return False
    return bool(re.search(r'\d', text))


_URL_RE = re.compile(r'https?://\S+', re.IGNORECASE)
_BARE_URL_LEFTOVER_RE = re.compile(r'^[\s,，、;；/|]*$')


def _is_bare_url_message(text: str) -> bool:
    """訊息整段內容只有一個或多個網址（可能中間用逗號/斜線/換行等分隔），沒有其他任何
    英文/中文說明文字（例如單純貼上的 API 連結），本質上不是一個問題，跟純問候/感謝語
    一樣完全靜默略過（不回覆、不記錄）。網址本身一定含英文字母，不能套用純數字訊息那組
    判斷，所以另外用「把網址都拿掉後，剩下的內容是不是空的」來判斷。"""
    if not _URL_RE.search(text):
        return False
    remainder = _URL_RE.sub('', text)
    return bool(_BARE_URL_LEFTOVER_RE.match(remainder))


def _ensure_link_intro(reply: str, is_zh: bool) -> str:
    """回覆內容如果整段只有網址、沒有任何說明文字（例如知識庫問答或關鍵字規則裡剛好只設定
    了一個連結），補上一句「請參考以下連結：」開頭，避免回覆看起來像是純粹丟一個連結給廠商，
    比較不生硬。已經有其他文字說明的回覆不受影響（判斷方式沿用 _is_bare_url_message 那組，
    把網址拿掉後如果還有其他文字，就不是「純網址」，不會被這裡改動）。"""
    if reply and _is_bare_url_message(reply):
        intro = "請參考以下連結：" if is_zh else "Please refer to the link below:"
        return f"{intro}\n{reply.strip()}"
    return reply


async def _try_game_asset_reply(bot_id: int, text: str, db, get_list_fn, search_fn, label: str):
    """遊戲素材查詢共用邏輯（JILI/TADA 皆呼叫此函式，僅資料來源不同）。
    偵測到關鍵字才會查詢；一則訊息可能同時問多款遊戲，逐一查詢後整合成一則回覆；
    查不到的靜默略過。回傳組好的回覆文字，若完全比對不到任何遊戲則回傳 None（呼叫端應改走知識庫查詢）。"""
    from services.game_asset_service import (
        detect_game_asset_request, find_games_by_id, find_games_by_exact_name, match_game_names,
    )
    if not detect_game_asset_request(text):
        return None

    game_list = await asyncio.to_thread(get_list_fn)
    # 獨立出現的純數字先用本地清單精確比對 Game ID（不經 AI，避免猜成相似的其他遊戲）。
    id_queries = find_games_by_id(text, game_list)
    # 訊息文字裡若直接完整出現某款遊戲的全名，用確定性的文字比對找出來，優先於 AI 語意比對——
    # 開頭相同、後面多字的相似名稱（Devil Fire / Devil Fire Twins / Devil Fire Bonu$ Coin）
    # 光靠 AI 判斷，不同措辭下仍會不穩定誤選成其他變體，純文字比對才能穩定解決。找不到完全相符
    # 的名稱才呼叫 AI，處理改述、縮寫等純文字比對抓不到的情況。
    matched_names = find_games_by_exact_name(text, game_list)
    if not matched_names:
        matched_names, ga_in_tok, ga_out_tok, ga_cache_read, ga_cache_write = (
            await asyncio.to_thread(match_game_names, text, game_list)
        )
        if ga_in_tok or ga_cache_read:
            from services.ai_service import record_usage
            record_usage(bot_id, ga_in_tok, ga_out_tok, db,
                        cache_read_tokens=ga_cache_read, cache_write_tokens=ga_cache_write)
    # 若某個文字比對到的遊戲名稱，剛好就是「已經用 Game ID 精確比對到」的同一款遊戲，
    # 不要再額外用名稱查一次，避免同一則訊息（例如「請提供 GameID 193 的素材」）答出兩款遊戲。
    id_query_names = {
        str(g.get("game_id")): (g.get("name") or "").strip().lower()
        for g in game_list
    }
    resolved_names = {id_query_names.get(q, "") for q in id_queries}
    matched_names = [n for n in matched_names if n.strip().lower() not in resolved_names]
    # 若某個獨立數字剛好是「文字比對到的遊戲名稱」結尾的數字（例如遊戲本身就叫
    # "Coin of Lightning 2"），代表這個數字其實是名稱的一部分，而非另一款遊戲的獨立 ID，
    # 避免同一句話被誤判成同時查詢兩款不同的遊戲。
    id_queries = [
        q for q in id_queries
        if not any(name.split()[-1] == q for name in matched_names)
    ]
    # 文字比對到的遊戲名稱，優先在本地清單換成 Game ID 再查（精確比對），不要直接把名稱字串
    # 丟給外部 search API 做模糊比對——外部 API 是同事提供的第三方服務，它自己的名稱模糊比對
    # 不可靠，即使 AI 已經完全正確地從清單裡複製出正確名稱，search API 仍可能配到名稱相似的
    # 其他遊戲（實測發生過 "Devil Fire" 被配到 "Devil Fire Bonu$ Coin"、"Charge Buffalo" 被
    # 配到 "3 Charge Buffalo"）。本地清單找不到完全相符名稱時（理論上少見，AI已被要求需完全
    # 比照清單寫法），才退回用名稱字串查 search API 當保底。
    name_to_id = {
        (g.get("name") or "").strip().lower(): str(g.get("game_id"))
        for g in game_list
    }
    leftover_names = []
    for n in matched_names:
        gid = name_to_id.get(n.strip().lower())
        if gid:
            if gid not in id_queries:
                id_queries.append(gid)
        else:
            leftover_names.append(n)
    all_queries = id_queries + leftover_names

    found_blocks = []
    seen_game_ids = set()
    no_asset_found = False  # 遊戲存在，但 Icon 和 Material 皆查無連結
    for query in all_queries:
        game_result = await asyncio.to_thread(search_fn, query)
        if game_result.get("found") and game_result.get("game_id") not in seen_game_ids:
            seen_game_ids.add(game_result.get("game_id"))
            # icon_url/material_url 為陣列（同一款遊戲可能有多個 Drive 資料夾），無資料夾時是 null
            icon_urls = game_result.get("icon_url") or []
            material_urls = game_result.get("material_url") or []
            if not icon_urls and not material_urls:
                # 兩者皆無：不確定是真的沒有素材還是資料來源缺漏，不由 AI/程式直接斷定「無」，
                # 交由人員確認（多款遊戲同時詢問時，這款先略過不列出，其他有素材的照常列出）。
                no_asset_found = True
                continue
            icon_text = "\n".join(icon_urls) if icon_urls else "（無）"
            material_text = "\n".join(material_urls) if material_urls else "（無）"
            found_blocks.append(
                f"🎮 {game_result['name']} (ID: {game_result['game_id']})\n"
                f"🖼 Icon：\n{icon_text}\n"
                f"📦 Material：\n{material_text}"
            )
    if found_blocks:
        logger.info(f"Bot {bot_id} {label}遊戲素材查詢成功：{len(found_blocks)}/{len(all_queries)} 款")
        return "\n\n".join(found_blocks)
    if no_asset_found:
        logger.info(f"Bot {bot_id} {label}遊戲素材查詢：遊戲存在但無素材連結，回覆固定訊息轉人工")
        return (
            "您好，人員將會協助確認，請稍後"
            if re.search(r'[一-鿿㐀-䶿]', text)
            else "Hello, our team will assist you shortly. Please wait."
        )
    logger.info(f"Bot {bot_id} {label}遊戲素材查詢未比對到任何遊戲，改走知識庫查詢")
    return None


_FALLBACK_TRANSFER_MSG_ZH = "您好，人員將會協助確認，請稍後"
_FALLBACK_TRANSFER_MSG_EN = "Hello, our team will assist you shortly. Please wait."


def _is_self_fallback_message(text: str) -> bool:
    """訊息整段內容剛好就是機器人自己會回覆的轉人工制式訊息（_FALLBACK_TRANSFER_MSG_ZH /
    _FALLBACK_TRANSFER_MSG_EN），代表這是「機器人對機器人」測試情境下收到了對方機器人的
    自動回覆，不是廠商的提問——直接完全靜默（不回覆、不記錄），避免兩個機器人的制式回覆
    互相觸發、無限迴圈。"""
    stripped = text.strip()
    return stripped == _FALLBACK_TRANSFER_MSG_ZH or stripped.lower() == _FALLBACK_TRANSFER_MSG_EN.lower()


def _demo_link_no_game_reply(text: str, is_zh: bool) -> str:
    """廠商只問 Demo Link/遊戲試玩、沒有指定是哪一款遊戲時的回覆：不猜、不轉人工，
    直接給 Game Demo 欄位所在的清單連結——訊息裡有明確講到市場就給該市場自己的
    Game List，沒講就給共用總表。「insufficient」和「filter」兩種 AI 意圖判斷結果
    都可能對應到這個情境（AI 有時會把「有市場+缺遊戲」誤判成複合篩選），共用同一份邏輯。"""
    from services.tada_certification_service import detect_market_in_text, market_gamelist_link
    from services.tada_gamelist_service import GAMELIST_SHEET_URL
    mentioned_markets = detect_market_in_text(text)
    market_link = market_gamelist_link(mentioned_markets[0]) if len(mentioned_markets) == 1 else ""
    link = market_link or GAMELIST_SHEET_URL
    return (
        f"請參考以下清單連結：\n{link}"
        if is_zh else
        f"Please check the full list here:\n{link}"
    )


async def _try_tada_gamelist_reply(bot_id: int, text: str, db):
    """TADA Gamelist 進階查詢（熱門排行/單一遊戲欄位查詢/複合條件篩選）共用邏輯。
    回傳 (handled, reply)：
    - (False, None)：訊息與 Gamelist 查詢無關，呼叫端應改走知識庫查詢
    - (True, None)：確定是 Gamelist 查詢但條件不充分（規格要求不猜、不追問），
      呼叫端應跳過知識庫直接 fallback 轉人工
    - (True, "回覆文字")：查詢成功，直接回覆
    """
    from services.tada_gamelist_service import (
        detect_gamelist_query_request, parse_gamelist_intent, resolve_region_and_subgroup,
        get_top_games, find_game, resolve_field_names, filter_games, find_inline_game_name,
        display_field_name,
    )
    if not detect_gamelist_query_request(text):
        return False, None

    intent, in_tok, out_tok = await asyncio.to_thread(parse_gamelist_intent, text)
    if in_tok:
        from services.ai_service import record_usage
        record_usage(bot_id, in_tok, out_tok, db)

    kind = intent.get("intent")
    is_zh = bool(re.search(r'[一-鿿㐀-䶿]', text))

    if kind == "none":
        return False, None

    if kind == "insufficient":
        if len(text.strip()) < _MIN_TEXT_LEN:
            # 訊息太短（例如「RTP 是多少？」），跟其他功能一樣視為雜訊直接忽略，
            # 不主動觸發轉人工回覆／記 log，交由既有的短訊息略過規則統一處理。
            logger.info(f"Bot {bot_id} TADA Gamelist 查詢：問題不完整且訊息過短，視為無關略過")
            return False, None
        insufficient_fields = {str(f).strip().lower() for f in (intent.get("fields") or [])}
        # AI 意圖判斷這一步刻意不查資料，手上沒有真正的遊戲清單，像「Give me Eden Demo」這種
        # 泛用詞當遊戲名稱時常判斷不出來、只認出欄位。這裡用真正的 Game List 名稱清單對原始
        # 文字做一次確定性的完整詞界比對，找到唯一一款相符的遊戲就直接回答，不用再追問一次。
        resolved_fields = resolve_field_names(list(insufficient_fields)) if insufficient_fields else []
        if resolved_fields:
            matched_game = await asyncio.to_thread(find_inline_game_name, text)
            if matched_game:
                parts = [f"{display_field_name(f)}：{matched_game.get(f) or '（無資料）'}" for f in resolved_fields]
                return True, "\n".join(parts)
        # Demo Link/遊戲試玩沒指定遊戲時例外：不用猜、也不用轉人工，直接給 Game Demo 欄位
        # 所在的清單連結參考——有講明是哪個市場就給該市場自己的 Game List，沒講就給共用總表。
        if insufficient_fields and insufficient_fields <= {"game demo", "demo"}:
            logger.info(f"Bot {bot_id} TADA Gamelist 查詢：僅問 Demo Link 且無指定遊戲，改給清單連結參考")
            return True, _demo_link_no_game_reply(text, is_zh)

        # icon/material/rtp 沒指定遊戲時例外：這幾個欄位廠商在知識庫另外設有「沒有指定遊戲時」
        # 的通用問答（不像 min bet、volatility 等欄位，沒有指定遊戲就完全沒有意義的答案），
        # 所以不要在這裡直接攔截轉人工，讓它改走知識庫查詢，才能查到那份通用問答的內容。
        _KB_FALLBACK_FIELDS = {"icon", "material", "rtp"}
        if insufficient_fields and insufficient_fields <= _KB_FALLBACK_FIELDS:
            logger.info(f"Bot {bot_id} TADA Gamelist 查詢：僅提及{insufficient_fields}且無指定遊戲，改走知識庫查詢")
            return False, None
        logger.info(f"Bot {bot_id} TADA Gamelist 查詢：問題不完整，跳過知識庫直接轉人工")
        return True, None

    if kind == "top_games":
        from services.tada_gamelist_service import GAMERANK_SHEET_URL
        region_text = intent.get("region_text") or ""
        count = intent.get("count") or 10
        if not region_text.strip():
            # 情境A（未指定地區）：規格要求給整份總表連結，不主動列出排行
            return True, (
                f"您好~這邊幫您整理了熱門遊戲的排行總表，每月會更新，歡迎參考：\n{GAMERANK_SHEET_URL}"
                if is_zh else
                f"Hi, here's our top games ranking sheet (updated monthly), please have a look:\n{GAMERANK_SHEET_URL}"
            )
        region, subgroup = resolve_region_and_subgroup(region_text)
        if not region:
            logger.info(f"Bot {bot_id} TADA Gamelist 熱門排行：無法辨識地區「{region_text}」，轉人工")
            return True, None
        games = await asyncio.to_thread(get_top_games, region, count, subgroup)
        if not games:
            logger.info(f"Bot {bot_id} TADA Gamelist 熱門排行：查無資料（region={region}, subgroup={subgroup}），轉人工")
            return True, None
        lines = [f"{g['rank']}. {g['name']} (ID: {g['game_id']})" for g in games]
        if subgroup:
            # 有比對到具體幣別的獨立排行，直接就是該幣別的資料，不需要「合併地區」的揭露文字
            if is_zh:
                header = f"目前 {region_text} 的熱門遊戲排行大概是這幾款："
                footer = f"\n\n如果需要看其他地區或幣別的排行，這邊有總表可以參考：{GAMERANK_SHEET_URL}"
            else:
                header = f"Here are the current top performing games specifically for {region_text}:"
                footer = f"\n\nIf you need other regions or currencies, here's the full ranking sheet: {GAMERANK_SHEET_URL}"
        else:
            # 只辨識到國家/大區域、沒有指定到具體幣別分組，規格要求誠實說明這是「合併整個地區」的數據
            if is_zh:
                header = f"目前 {region_text} 地區賣得比較好的遊戲大概是這幾款："
                footer = f"\n\n這是合併整個地區的數據，如果需要看其他地區或完整名單，這邊有總表可以參考：{GAMERANK_SHEET_URL}"
            else:
                header = f"Here are the current top performing games in the {region_text} region:"
                footer = f"\n\nThis is combined data for the whole region, here's the full ranking sheet if you need other regions or the complete list: {GAMERANK_SHEET_URL}"
        return True, header + "\n" + "\n".join(lines) + footer

    if kind == "single_field":
        game_text = (intent.get("game") or "").strip()
        field_kws = intent.get("fields") or []
        if not game_text or not field_kws:
            return True, None
        game = await asyncio.to_thread(find_game, game_text)
        if not game:
            logger.info(f"Bot {bot_id} TADA Gamelist 欄位查詢：找不到遊戲「{game_text}」，轉人工")
            return True, None
        fields = resolve_field_names(field_kws)
        if not fields:
            return True, None
        from services.tada_gamelist_service import display_field_name
        parts = [f"{display_field_name(f)}：{game.get(f) or '（無資料）'}" for f in fields]
        return True, "\n".join(parts)

    if kind == "filter":
        from services.tada_gamelist_service import GAMELIST_SHEET_URL
        conditions = intent.get("conditions") or {}
        if not conditions:
            return True, None
        # AI 有時會把「有講市場、但沒有指定遊戲，只問 Demo Link」誤判成 filter 意圖，把
        # region_text/fields 這種不是真正欄位鍵值配對的內容塞進 conditions（而不是正常的
        # {"欄位關鍵字": "條件值"} 格式），例如 {"region_text": "Spain", "fields": ["game demo"]}。
        # 這種格式底下比對不到任何有效欄位、最後會被下面的 resolved_conditions 判斷成
        # 「條件不足」直接轉人工——但這其實跟「insufficient」判斷出 Demo Link 缺遊戲是同一種
        # 情境，比照相同處理：不猜、不轉人工，直接給市場（或共用）清單連結。
        raw_fields = conditions.get("fields")
        if isinstance(raw_fields, list):
            normalized_fields = {str(f).strip().lower() for f in raw_fields}
            if normalized_fields and normalized_fields <= {"game demo", "demo"}:
                logger.info(f"Bot {bot_id} TADA Gamelist 查詢：filter 意圖誤判但實為 Demo Link 缺遊戲，改給清單連結參考")
                return True, _demo_link_no_game_reply(text, is_zh)
        resolved_conditions = {}
        for kw, val in conditions.items():
            cols = resolve_field_names([kw])
            if cols:
                resolved_conditions[cols[0]] = val
        if not resolved_conditions:
            return True, None
        matches = await asyncio.to_thread(filter_games, resolved_conditions)
        if not matches:
            # 不講「查無符合條件」——條件比對這一步本來就可能有漏（例如篩選邏輯沒完全覆蓋
            # 到清單裡的寫法），直接講「查無資料」感覺像機器人在講幹話，清單裡其實可能就有，
            # 只需要引導廠商自己去清單確認即可，不用強調「找不到」。
            return True, (
                f"請參考以下清單連結：\n{GAMELIST_SHEET_URL}"
                if is_zh else
                f"Please check the full list here:\n{GAMELIST_SHEET_URL}"
            )
        # 比照規格文件範例：只示意列出幾筆，完整清單附總表連結，不把符合的全部條列出來
        shown = matches[:5]
        names = "、".join(f"{g.get('Name')}" for g in shown) if is_zh else ", ".join(f"{g.get('Name')}" for g in shown)
        if is_zh:
            reply = f"符合的遊戲有：{names}，完整清單請參考以下連結：\n{GAMELIST_SHEET_URL}"
        else:
            reply = f"Matching games include: {names}. Please check the full list here:\n{GAMELIST_SHEET_URL}"
        return True, reply

    return False, None


async def _handle_tada_cert_query(bot_id, chat_id, chat_name, chat_type, sender_id, is_zh,
                                   doc_keyword, cert_markets, doc_type, text, update, db):
    """處理一次已經偵測到認證關鍵字的查詢（不論是原始訊息命中，還是「籠統」追問後廠商回覆
    再次命中）。市場/文件類型都確定後的判斷順序完全比照文件《1.問題類型整理》5a~5d：
    5d 查無資料 → 5c 廠商別不追問轉人工 → 太籠統追問市場+文件類型 → 市場不確定則追問市場 →
    Belarus/Ukraine 共用庫直接給整份 Game List → 廠商明確要整個市場給市場層級連結 →
    問句已帶 GameID 直接查表回答 → 都沒有才追問遊戲。"""
    from services.tada_certification_service import (
        detect_market_in_text, save_pending, build_final_reply, build_market_question,
        game_question, vague_question, no_data_message, vendor_escalate_message,
        is_whole_market_request, whole_market_reply, extract_inline_game_id,
        is_shared_repo_market, shared_repo_reply, find_inline_game_name,
        _NO_PER_GAME_DATA, no_per_game_data_message,
    )
    if doc_type == "no_data":
        await update.message.reply_text(no_data_message(is_zh))
        _record_group_stat(bot_id, chat_id, chat_name, chat_type, db)
        _save_no_answer_log(bot_id, chat_id, chat_name, text, db)
        return
    if doc_type == "vendor_escalate":
        await update.message.reply_text(vendor_escalate_message(is_zh))
        _record_group_stat(bot_id, chat_id, chat_name, chat_type, db)
        _save_no_answer_log(bot_id, chat_id, chat_name, text, db)
        return
    if doc_type == "vague":
        _sent = await update.message.reply_text(vague_question(is_zh), reply_markup=ForceReply(selective=True))
        save_pending(db, bot_id, chat_id, sender_id, _sent.message_id, "vague",
                     doc_keyword, doc_type, is_zh, original_text=text)
        return
    if len(cert_markets) == 1:
        market = cert_markets[0]
    else:
        mentioned = [m for m in detect_market_in_text(text) if m in cert_markets]
        market = mentioned[0] if len(mentioned) == 1 else None
    if not market:
        _sent = await update.message.reply_text(
            build_market_question(doc_keyword, cert_markets, is_zh), reply_markup=ForceReply(selective=True)
        )
        save_pending(db, bot_id, chat_id, sender_id, _sent.message_id, "market",
                     doc_keyword, doc_type, is_zh, candidate_markets=cert_markets, original_text=text)
        return
    if doc_type == "game":
        if is_shared_repo_market(market):
            await update.message.reply_text(shared_repo_reply(market, is_zh))
            _record_group_stat(bot_id, chat_id, chat_name, chat_type, db)
            return
        if is_whole_market_request(text):
            await update.message.reply_text(whole_market_reply(market, is_zh, doc_keyword))
            _record_group_stat(bot_id, chat_id, chat_name, chat_type, db)
            return
        no_per_game_link = _NO_PER_GAME_DATA.get((market, doc_keyword))
        if no_per_game_link:
            # 已知這個市場/文件類型完全沒有整併進逐遊戲資料（附錄B：Italy Game Project／
            # Spain Help Files／Peru Resolucion Directorial），問哪一款遊戲都不會有差別，
            # 不追問、直接給該文件專屬的整個市場資料夾連結。
            await update.message.reply_text(no_per_game_data_message(is_zh, no_per_game_link))
            _record_group_stat(bot_id, chat_id, chat_name, chat_type, db)
            return
        inline_game_id = extract_inline_game_id(text)
        if inline_game_id:
            reply = await asyncio.to_thread(build_final_reply, market, doc_keyword, doc_type, is_zh, inline_game_id)
            await update.message.reply_text(reply)
            _record_group_stat(bot_id, chat_id, chat_name, chat_type, db)
            return
        inline_game_name = await asyncio.to_thread(find_inline_game_name, market, text)
        if inline_game_name:
            reply = await asyncio.to_thread(build_final_reply, market, doc_keyword, doc_type, is_zh, inline_game_name)
            await update.message.reply_text(reply)
            _record_group_stat(bot_id, chat_id, chat_name, chat_type, db)
            return
        _sent = await update.message.reply_text(game_question(is_zh), reply_markup=ForceReply(selective=True))
        save_pending(db, bot_id, chat_id, sender_id, _sent.message_id, "game",
                     doc_keyword, doc_type, is_zh, resolved_market=market, original_text=text)
        return
    # doc_type == "platform"：市場唯一且不分遊戲，直接查表回覆
    reply = await asyncio.to_thread(build_final_reply, market, doc_keyword, doc_type, is_zh)
    await update.message.reply_text(reply)
    _record_group_stat(bot_id, chat_id, chat_name, chat_type, db)


class BotManager:
    def __init__(self):
        self._bots: Dict[int, threading.Thread] = {}
        self._loops: Dict[int, asyncio.AbstractEventLoop] = {}
        self._apps: Dict[int, Application] = {}

    def start_bot(self, bot_id: int, token: str, db):
        if bot_id in self._bots and self._bots[bot_id].is_alive():
            return

        def run():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loops[bot_id] = loop
            loop.run_until_complete(self._run_bot(bot_id, token))

        t = threading.Thread(target=run, daemon=True)
        self._bots[bot_id] = t
        t.start()
        logger.info(f"Bot {bot_id} 已啟動")

    def stop_bot(self, bot_id: int):
        if bot_id in self._apps:
            app = self._apps[bot_id]
            loop = self._loops.get(bot_id)
            if loop and loop.is_running():
                asyncio.run_coroutine_threadsafe(app.stop(), loop)
                asyncio.run_coroutine_threadsafe(app.shutdown(), loop)
            del self._apps[bot_id]
        logger.info(f"Bot {bot_id} 已停止")

    def send_message(self, bot_id: int, chat_id: str, text: str, reply_to_message_id: int = None, reply_markup=None):
        """從後台主動向指定聊天室發送訊息（同步呼叫），可帶 reply_to_message_id 引用原訊息、
        reply_markup 附加鍵盤（例如 ForceReply）。回傳送出的 Message 物件，方便呼叫端取得 message_id。"""
        if bot_id not in self._apps or bot_id not in self._loops:
            raise ValueError(f"Bot {bot_id} 未在運行中")
        loop = self._loops[bot_id]
        app = self._apps[bot_id]
        kwargs = {"chat_id": int(chat_id), "text": text}
        if reply_to_message_id:
            kwargs["reply_to_message_id"] = reply_to_message_id
        if reply_markup is not None:
            kwargs["reply_markup"] = reply_markup
        future = asyncio.run_coroutine_threadsafe(
            app.bot.send_message(**kwargs),
            loop
        )
        return future.result(timeout=10)

    async def _run_bot(self, bot_id: int, token: str):
        from database import SessionLocal
        try:
            app = Application.builder().token(token).build()
        except Exception as e:
            logger.error(f"Bot {bot_id} 建立失敗（Token 可能無效）：{e}")
            return

        self._apps[bot_id] = app

        async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
            if not update.message:
                return
            # 純文字訊息用 text；圖片/檔案等帶圖說的訊息用 caption（圖片本身不處理）
            raw_text = update.message.text or update.message.caption
            if not raw_text:
                return
            text = raw_text.strip()
            db = SessionLocal()
            try:
                await self._process_message(bot_id, update, text, db)
            except Exception as e:
                logger.error(f"Bot {bot_id} 處理訊息時發生例外：{e}", exc_info=True)
                try:
                    await update.message.reply_text(f"⚠️ 處理訊息時發生錯誤，請稍後再試。")
                except Exception:
                    pass
            finally:
                db.close()

        app.add_handler(MessageHandler((filters.TEXT | filters.CAPTION) & ~filters.COMMAND, handle_message))

        try:
            await app.initialize()
            await app.start()
            await app.updater.start_polling(drop_pending_updates=True)
            logger.info(f"Bot {bot_id} polling 已啟動，等待訊息中...")
        except Exception as e:
            logger.error(f"Bot {bot_id} polling 啟動失敗：{e}")
            if bot_id in self._apps:
                del self._apps[bot_id]
            return

        # 保持運行直到被停止
        try:
            while bot_id in self._apps:
                await asyncio.sleep(1)
        finally:
            try:
                await app.updater.stop()
                await app.stop()
                await app.shutdown()
            except Exception:
                pass

    async def _process_message(self, bot_id: int, update: Update, text: str, db):
        import models
        from services.ai_service import query_knowledge, record_usage

        bot_record = db.query(models.TelegramBot).filter(
            models.TelegramBot.id == bot_id,
            models.TelegramBot.is_enabled == True
        ).first()

        if not bot_record:
            return

        sender_id = str(update.message.from_user.id) if update.message.from_user else None
        sender_username = (update.message.from_user.username or "").lower() if update.message.from_user else ""

        # 0.2 收回指令：回覆機器人自己發送的訊息 + 特定關鍵字，且發送者在「機器人管理員名單」內，
        # 才會真的刪除該則訊息（deleteMessage）。非管理員或未回覆機器人訊息時完全不處理，
        # 不影響後續一般流程。刻意排在「0. 忽略名單檢查」之前：管理員帳號有時也會同時出現在
        # 忽略名單裡（例如內部客服帳號），收回屬於管理員的主動操作指令，優先權應該高於忽略名單，
        # 否則管理員帳號一旦被加入忽略名單，收回指令會被忽略名單檢查直接攔截、完全無法執行。
        if text.strip().lower() in _UNDO_COMMANDS and update.message.reply_to_message:
            replied = update.message.reply_to_message
            bot_user = update.get_bot()
            replied_is_self = bool(replied.from_user) and replied.from_user.id == bot_user.id
            if replied_is_self:
                is_admin = False
                if sender_id or sender_username:
                    admins = db.query(models.TelegramBotAdmin).filter(
                        models.TelegramBotAdmin.bot_id == bot_id,
                        models.TelegramBotAdmin.is_enabled == True
                    ).all()
                    for ad in admins:
                        val = ad.identifier.lstrip("@").lower()
                        if sender_id == val or sender_username == val:
                            is_admin = True
                            break
                if is_admin:
                    # 完全靜默：成功或失敗都不回覆任何訊息，避免在群組留下多餘通知
                    try:
                        await replied.delete()
                        logger.info(f"Bot {bot_id} 管理員（{sender_id or sender_username}）收回訊息 msg_id={replied.message_id}")
                    except Exception as e:
                        logger.error(f"Bot {bot_id} 收回訊息失敗：{e}", exc_info=True)
                else:
                    logger.info(f"Bot {bot_id} 非管理員（{sender_id or sender_username}）嘗試收回訊息，已忽略")
                return

        # 0. 忽略名單檢查
        if sender_id or sender_username:
            ignores = db.query(models.TelegramIgnore).filter(
                models.TelegramIgnore.bot_id == bot_id,
                models.TelegramIgnore.is_enabled == True
            ).all()
            for ig in ignores:
                val = ig.identifier.lstrip("@").lower()
                if sender_id == val or sender_username == val:
                    # 例外關鍵字（逗號分隔）：訊息含其中任一關鍵字時，此則訊息不忽略、照常處理
                    if ig.exception_keyword:
                        keywords = [k.strip() for k in ig.exception_keyword.split(',') if k.strip()]
                        if any(k.lower() in text.lower() for k in keywords):
                            logger.info(f"Bot {bot_id} 來自 {ig.identifier} 的訊息命中例外關鍵字，照常處理")
                            break
                    logger.info(f"Bot {bot_id} 忽略來自 {ig.identifier} 的訊息")
                    return

        # 取得聊天室資訊（供統計使用）
        chat = update.message.chat
        chat_id = str(chat.id)
        chat_name = chat.title or chat.full_name or chat.username or f"Chat {chat.id}"
        chat_type = chat.type or "unknown"
        sender_name = update.message.from_user.full_name if update.message.from_user else None

        # 每次收到訊息都更新群組名稱（確保改名後能同步）
        _refresh_chat_name(bot_id, chat_id, chat_name, db)

        # 0.3 TADA 認證文件查詢的追問回覆比對（需開啟開關；訊息必須是「回覆」機器人先前
        # 發出的追問訊息，用 reply_to_message_id 精準比對，不受中間插入其他訊息影響）
        if bot_record.tada_certification_query_enabled and sender_id and update.message.reply_to_message:
            from services.tada_certification_service import (
                get_pending, clear_pending, resolve_market_reply, extract_game_identifier,
                save_pending, build_final_reply, game_question, market_mismatch_message,
                detect_doc_query, no_data_message as _cert_no_data_message,
            )
            _cert_pending = get_pending(db, bot_id, chat_id, sender_id)
            if _cert_pending and update.message.reply_to_message.message_id == _cert_pending.prompt_message_id:
                _cert_zh = _cert_pending.is_chinese
                if _cert_pending.missing == "vague":
                    # 太籠統的追問只給廠商一次機會：這次回覆能對到具體的市場/文件類型就照正常流程走，
                    # 對不到就直接轉人工，不會無限循環一直重問（比照文件「否則就只能進入人工處理」）
                    clear_pending(db, _cert_pending)
                    _retry_hit = detect_doc_query(text)
                    # 回覆還是只對到籠統字眼（doc_type 仍是 "vague"）視同對不到，不能再問一次形成循環
                    if _retry_hit and _retry_hit[2] != "vague":
                        _retry_keyword, _retry_markets, _retry_type = _retry_hit
                        await _handle_tada_cert_query(bot_id, chat_id, chat_name, chat_type, sender_id, _cert_zh,
                                                       _retry_keyword, _retry_markets, _retry_type, text, update, db)
                    else:
                        await update.message.reply_text(_cert_no_data_message(_cert_zh))
                        _record_group_stat(bot_id, chat_id, chat_name, chat_type, db)
                        _save_no_answer_log(bot_id, chat_id, chat_name, text, db)
                elif _cert_pending.missing == "market":
                    _cert_candidates = json.loads(_cert_pending.candidate_markets or "[]")
                    _cert_market = resolve_market_reply(text, _cert_candidates)
                    if not _cert_market:
                        _cert_sent = await update.message.reply_text(
                            market_mismatch_message(_cert_candidates, _cert_zh),
                            reply_markup=ForceReply(selective=True),
                        )
                        _cert_pending.prompt_message_id = _cert_sent.message_id
                        db.commit()
                        return
                    if _cert_pending.doc_type == "game":
                        _cert_sent = await update.message.reply_text(
                            game_question(_cert_zh), reply_markup=ForceReply(selective=True)
                        )
                        save_pending(db, bot_id, chat_id, sender_id, _cert_sent.message_id, "game",
                                     _cert_pending.doc_keyword, _cert_pending.doc_type, _cert_zh,
                                     resolved_market=_cert_market, original_text=_cert_pending.original_text)
                    else:
                        _cert_reply = await asyncio.to_thread(
                            build_final_reply, _cert_market, _cert_pending.doc_keyword, _cert_pending.doc_type, _cert_zh
                        )
                        await update.message.reply_text(_cert_reply)
                        clear_pending(db, _cert_pending)
                        _record_group_stat(bot_id, chat_id, chat_name, chat_type, db)
                else:
                    _cert_game_id = extract_game_identifier(text)
                    _cert_reply = await asyncio.to_thread(
                        build_final_reply, _cert_pending.resolved_market, _cert_pending.doc_keyword,
                        _cert_pending.doc_type, _cert_zh, _cert_game_id
                    )
                    await update.message.reply_text(_cert_reply)
                    clear_pending(db, _cert_pending)
                    _record_group_stat(bot_id, chat_id, chat_name, chat_type, db)
                return

        # 0.5. 後台白名單自動處理（優先於關鍵字/KB，管控模式下仍執行）
        # 新群組（第一次收到訊息）先建立預設設定：AI基本資訊、找不到答案時靜默，見 _ensure_new_group_defaults。
        _ensure_new_group_defaults(bot_id, chat_id, chat_name, chat_type, db)
        # 預先讀取群組設定（廠商驗證 + 群組層級管控模式皆從此讀取）
        _group_setting = db.query(models.TelegramGroupSetting).filter(
            models.TelegramGroupSetting.bot_id == bot_id,
            models.TelegramGroupSetting.chat_id == chat_id,
        ).first()

        # 管控模式：Bot 層級（全域主開關）OR 群組層級（個別群組）
        is_managed = bool(bot_record.is_managed) or bool(_group_setting.is_managed if _group_setting else False)

        # 自動建立工單開關（群組層級，預設開啟）；關閉時完全不建單，Notify 通知也連帶不會觸發
        _ticket_creation_enabled = bool(_group_setting.ticket_creation_enabled if _group_setting else True)

        allowed_vendors: list = []
        if (_group_setting and _group_setting.whitelist_vendor_check
                and _group_setting.whitelist_allowed_vendors):
            allowed_vendors = [
                v.strip() for v in _group_setting.whitelist_allowed_vendors.split(',')
                if v.strip()
            ]

        # 舊後台／新後台（tj-report）白名單開關互斥（API 層已擋同時開啟）；萬一資料上兩個都開，保守以舊後台為準。
        _wl_use_new = bool(bot_record.whitelist_new_enabled) and not bot_record.whitelist_enabled
        _wl_site = "new" if _wl_use_new else "old"
        if ((bot_record.whitelist_enabled or bot_record.whitelist_new_enabled)
                and not _is_application_form(text) and not _is_staging_environment_request(text)):
            from services.whitelist_service import (
                detect_whitelist_request, parse_whitelist_request, run_whitelist_sync, run_whitelist_sync_new,
            )
            if _wl_use_new:
                run_whitelist_sync = run_whitelist_sync_new
            _relaxed_bo = bool(_group_setting.relaxed_bo_detect if _group_setting else False)
            if detect_whitelist_request(text, relaxed=_relaxed_bo):
                vendor_code, all_parts, ips = parse_whitelist_request(text)
                if all_parts and ips:
                    logger.info(f"Bot {bot_id} 偵測到白名單請求：帳號數={len(all_parts)}, IPs={ips}")
                    any_success = False
                    any_vendor_rejected = False
                    import re as _re_wl
                    _wl_is_chinese = bool(_re_wl.search(r'[一-鿿㐀-䶿]', text))
                    for username_parts in all_parts:
                        logger.info(f"Bot {bot_id} 處理帳號：{username_parts}")
                        try:
                            success, matched_vendor, vendor_rejected = await asyncio.to_thread(run_whitelist_sync, username_parts, ips, allowed_vendors)
                        except Exception as e:
                            logger.error(f"Bot {bot_id} 白名單自動化例外：{e}", exc_info=True)
                            success, matched_vendor, vendor_rejected = False, None, False
                        log_vendor = matched_vendor or (username_parts[0] if username_parts else "unknown")
                        _save_whitelist_log(bot_id, chat_id, chat_name,
                                            log_vendor, "\n".join(ips),
                                            "success" if success else "failed", db,
                                            full_username="_".join(username_parts), site=_wl_site)
                        if success:
                            any_success = True
                        if vendor_rejected:
                            any_vendor_rejected = True
                    logger.info(f"Bot {bot_id} 白名單處理完畢，any_success={any_success}, any_vendor_rejected={any_vendor_rejected}")
                    if any_success:
                        try:
                            await update.message.reply_text("Done")
                            logger.info(f"Bot {bot_id} 已回覆 Done")
                        except Exception as e:
                            logger.error(f"Bot {bot_id} 回覆 Done 失敗：{e}", exc_info=True)
                        if _ticket_creation_enabled:
                            threading.Thread(
                                target=_create_freshdesk_ticket_bg,
                                args=(text, "Done", chat_name, bot_id, chat_id, chat_type, "whitelist"), daemon=True
                            ).start()
                    elif any_vendor_rejected:
                        _wl_reject_reply = (
                            "您好，人員將會協助確認，請稍後"
                            if _wl_is_chinese
                            else "Hello, our team will assist you shortly. Please wait."
                        )
                        try:
                            await update.message.reply_text(_wl_reject_reply)
                            logger.info(f"Bot {bot_id} 廠商驗證拒絕，已回覆固定訊息（{'中文' if _wl_is_chinese else '英文'}）")
                        except Exception as e:
                            logger.error(f"Bot {bot_id} 回覆廠商拒絕訊息失敗：{e}", exc_info=True)
                    # 其他失敗（廠商無法解析、登入失敗等）靜默，不回覆
                    return
                elif ips and _group_setting and _group_setting.single_vendor_mode and _group_setting.single_vendor_name:
                    # 單一總代理模式：訊息只有 IP + 關鍵字、沒有帳號，直接用此群組設定的總代理名稱加白
                    logger.info(f"Bot {bot_id} 偵測到白名單請求（無帳號），使用單一總代理模式：{_group_setting.single_vendor_name}")
                    import re as _re_wl2
                    _wl_is_chinese2 = bool(_re_wl2.search(r'[一-鿿㐀-䶿]', text))
                    try:
                        success, matched_vendor, vendor_rejected = await asyncio.to_thread(
                            run_whitelist_sync, [], ips, allowed_vendors,
                            forced_vendor_name=_group_setting.single_vendor_name,
                        )
                    except Exception as e:
                        logger.error(f"Bot {bot_id} 白名單自動化例外（單一總代理模式）：{e}", exc_info=True)
                        success, matched_vendor, vendor_rejected = False, None, False
                    _save_whitelist_log(bot_id, chat_id, chat_name,
                                        matched_vendor or _group_setting.single_vendor_name, "\n".join(ips),
                                        "success" if success else "failed", db,
                                        full_username=f"(單一總代理：{_group_setting.single_vendor_name})",
                                        site=_wl_site)
                    if success:
                        try:
                            await update.message.reply_text("Done")
                            logger.info(f"Bot {bot_id} 已回覆 Done（單一總代理模式）")
                        except Exception as e:
                            logger.error(f"Bot {bot_id} 回覆 Done 失敗（單一總代理模式）：{e}", exc_info=True)
                        if _ticket_creation_enabled:
                            threading.Thread(
                                target=_create_freshdesk_ticket_bg,
                                args=(text, "Done", chat_name, bot_id, chat_id, chat_type, "whitelist"), daemon=True
                            ).start()
                    elif vendor_rejected:
                        _wl_reject_reply2 = (
                            "您好，人員將會協助確認，請稍後"
                            if _wl_is_chinese2
                            else "Hello, our team will assist you shortly. Please wait."
                        )
                        try:
                            await update.message.reply_text(_wl_reject_reply2)
                            logger.info(f"Bot {bot_id} 廠商驗證拒絕（單一總代理模式），已回覆固定訊息")
                        except Exception as e:
                            logger.error(f"Bot {bot_id} 回覆廠商拒絕訊息失敗（單一總代理模式）：{e}", exc_info=True)
                    # 其他失敗（廠商名稱找不到、登入失敗等）靜默，不回覆
                    return
                else:
                    logger.warning(f"Bot {bot_id} 白名單請求解析失敗（無法取得廠商或IP）")

        # 0.6 JILI 遊戲素材查詢（僅該機器人開啟此功能時執行，優先於關鍵字/知識庫）
        if bot_record.game_asset_enabled:
            from services.game_asset_service import get_cached_game_list, search_game
            reply_text = await _try_game_asset_reply(bot_id, text, db, get_cached_game_list, search_game, "JILI")
            if reply_text:
                await update.message.reply_text(reply_text)
                _record_group_stat(bot_id, chat_id, chat_name, chat_type, db)
                if _ticket_creation_enabled:
                    threading.Thread(
                        target=_create_freshdesk_ticket_bg,
                        args=(text, reply_text, chat_name, bot_id, chat_id, chat_type, "jili_asset"), daemon=True
                    ).start()
                return
            # 完全比對不到遊戲或全部查無資料：不中止，改走知識庫查詢，找不到答案再走統一 fallback

        # 0.7 TADA 遊戲素材查詢（僅該機器人開啟此功能時執行，與 JILI 為獨立開關，一個機器人通常只會開其中一種）
        if bot_record.tada_asset_enabled:
            from services.game_asset_service import get_cached_tada_game_list, search_tada_game
            reply_text = await _try_game_asset_reply(bot_id, text, db, get_cached_tada_game_list, search_tada_game, "TADA")
            if reply_text:
                await update.message.reply_text(reply_text)
                _record_group_stat(bot_id, chat_id, chat_name, chat_type, db)
                if _ticket_creation_enabled:
                    threading.Thread(
                        target=_create_freshdesk_ticket_bg,
                        args=(text, reply_text, chat_name, bot_id, chat_id, chat_type, "tada_asset"), daemon=True
                    ).start()
                return
            # 完全比對不到遊戲或全部查無資料：不中止，改走知識庫查詢，找不到答案再走統一 fallback

        # 0.8 TADA 認證文件查詢（獨立開關，偵測到文件類型關鍵字才觸發；缺市場/缺遊戲時用
        # ForceReply 追問，見 services/tada_certification_service.py）。
        # 排在 Gamelist 進階查詢「之前」：認證查詢純規則判斷、不花 Token、判斷穩定；
        # Gamelist 的快篩關鍵字裡有 "gameid"，認證問句常常會帶 GameID（例如「for GameID 659」），
        # 若排在 Gamelist 後面，這類認證問句會先被 Gamelist 的快篩攔下去呼叫 AI 判斷意圖，
        # 不但白花 Token，AI 還可能誤判成 Gamelist 查詢（實測會誤猜成 game type/tag 等不相關
        # 欄位）直接回覆或轉人工，導致認證查詢完全沒有機會執行到。兩個關鍵字集合彼此不重疊，
        # 對調順序不影響一般 Gamelist 查詢。
        if bot_record.tada_certification_query_enabled and sender_id:
            from services.tada_certification_service import detect_doc_query, is_chinese_text
            _cert_hit = detect_doc_query(text)
            if _cert_hit:
                _doc_keyword, _cert_markets, _doc_type = _cert_hit
                _is_zh_cert = is_chinese_text(text)
                await _handle_tada_cert_query(bot_id, chat_id, chat_name, chat_type, sender_id, _is_zh_cert,
                                               _doc_keyword, _cert_markets, _doc_type, text, update, db)
                return
            # 與認證查詢無關：不中止，改走 Gamelist 查詢

        # 0.85 TADA Gamelist 進階查詢（熱門排行/欄位查詢/複合篩選，獨立開關，預設關閉，僅該機器人開啟時執行）
        if bot_record.tada_gamelist_query_enabled:
            gl_handled, gl_reply = await _try_tada_gamelist_reply(bot_id, text, db)
            if gl_handled:
                if gl_reply:
                    await update.message.reply_text(gl_reply)
                    _record_group_stat(bot_id, chat_id, chat_name, chat_type, db)
                    if _ticket_creation_enabled:
                        threading.Thread(
                            target=_create_freshdesk_ticket_bg,
                            args=(text, gl_reply, chat_name, bot_id, chat_id, chat_type, "tada_gamelist"), daemon=True
                        ).start()
                else:
                    # 判定為 Gamelist 查詢但條件不充分/查無資料：不猜、不追問，直接轉人工
                    # 注意：這個函式內其他地方有區域性 `import re`，會讓 re 變成整個函式的區域變數，
                    # 因此這裡改用別名 import，避免用到還沒賦值的區域變數（UnboundLocalError）。
                    import re as _re_gl
                    _wl_is_chinese_gl = bool(_re_gl.search(r'[一-鿿㐀-䶿]', text))
                    fallback_gl = _FALLBACK_TRANSFER_MSG_ZH if _wl_is_chinese_gl else _FALLBACK_TRANSFER_MSG_EN
                    await update.message.reply_text(fallback_gl)
                    _record_group_stat(bot_id, chat_id, chat_name, chat_type, db)
                    _save_no_answer_log(bot_id, chat_id, chat_name, text, db)
                return
            # 與 Gamelist 查詢無關：不中止，改走知識庫查詢

        # 0.9 查輸贏回覆（獨立開關）：偵測到廠商在問「這個玩家/這筆下注或贏分是否正常」時，
        # 先呼叫 tjadmin 外部客服 API 1 查該玩家近2日淨值，淨值在門檻以下後，再用該筆回應
        # 附帶的 aid 呼叫 API 4 查近7日總 RTP，兩個 API 都成功、且淨值與 RTP 都低於各自門檻
        # 才自動回覆，其餘情況（擷取不到帳號／查無此人／比對到多筆／任一項超過門檻／任一個
        # API 查詢失敗）一律跳過知識庫、直接轉人工。這一步必須排在關鍵字規則與知識庫跳過
        # 清單「之前」——這批訊息裡有不少本身就含有「abnormal」「valid」這類已經在跳過清單
        # 裡的字，順序顛倒的話會被舊機制直接攔截轉人工，新功能永遠輪不到執行、查不到 API
        # 就直接轉人工了。
        if bot_record.netwin_query_enabled:
            from services.tjadmin_service import (
                detect_netwin_query_request, extract_account, query_player_by_name, query_player_rtp,
            )
            if detect_netwin_query_request(text):
                import re as _re_nw
                _nw_is_zh = bool(_re_nw.search(r'[一-鿿㐀-䶿]', text))
                _nw_fallback = _FALLBACK_TRANSFER_MSG_ZH if _nw_is_zh else _FALLBACK_TRANSFER_MSG_EN
                _nw_account = extract_account(text)
                _nw_reply = _nw_fallback
                _nw_is_auto = False

                if not _nw_account:
                    logger.info(f"Bot {bot_id} 查輸贏回覆：偵測到查詢意圖但擷取不到帳號，轉人工")
                    _save_netwin_log(bot_id, chat_id, chat_name, chat_type, None, None, None, "no_account", db)
                elif not (bot_record.netwin_key_id and bot_record.netwin_api_key and bot_record.netwin_api_base_url
                          and bot_record.netwin_rtp_threshold is not None):
                    # RTP 門檻沒設定時視同功能尚未設定齊全，比照缺 API 憑證處理，兩個 API 都不呼叫，
                    # 不會在沒人核准過門檻的情況下自己套用一個猜測值。
                    logger.warning(f"Bot {bot_id} 查輸贏回覆已開啟但尚未設定 API 憑證或 RTP 門檻，轉人工")
                    _save_netwin_log(bot_id, chat_id, chat_name, chat_type, _nw_account, None, None, "api_error", db)
                else:
                    _nw_rows, _nw_err = await asyncio.to_thread(
                        query_player_by_name, bot_record.netwin_api_base_url,
                        bot_record.netwin_key_id, bot_record.netwin_api_key, _nw_account,
                    )
                    if _nw_err is not None:
                        logger.error(f"Bot {bot_id} 查輸贏回覆 API 呼叫失敗（帳號={_nw_account}）：{_nw_err}")
                        _save_netwin_log(bot_id, chat_id, chat_name, chat_type, _nw_account, None, None, "api_error", db)
                    elif len(_nw_rows) == 0:
                        _save_netwin_log(bot_id, chat_id, chat_name, chat_type, _nw_account, 0, None, "zero_match", db)
                    elif len(_nw_rows) > 1:
                        _save_netwin_log(bot_id, chat_id, chat_name, chat_type, _nw_account, len(_nw_rows), None, "multi_match", db)
                    else:
                        _nw_netwin = _nw_rows[0].get("netwin_2d_thb")
                        _nw_threshold = bot_record.netwin_threshold if bot_record.netwin_threshold is not None else 5000
                        if _nw_netwin is None:
                            _save_netwin_log(bot_id, chat_id, chat_name, chat_type, _nw_account, 1, None, "null_netwin", db)
                        elif _nw_netwin == 0:
                            # 淨值剛好是 0 很可能代表這名玩家近2日根本沒有遊玩紀錄，不代表「輸贏正常」，
                            # 不能直接套用固定回覆內容，交由人工確認實際情況。
                            _save_netwin_log(bot_id, chat_id, chat_name, chat_type, _nw_account, 1, _nw_netwin, "zero_netwin", db)
                        elif _nw_netwin >= _nw_threshold:
                            _save_netwin_log(bot_id, chat_id, chat_name, chat_type, _nw_account, 1, _nw_netwin, "over_threshold", db)
                        else:
                            # 淨值符合門檻，接著用 API 1 回應裡的 aid 查 API 4 的近7日總 RTP，
                            # 兩個條件都符合才自動回覆；API 1 已經成功，這裡失敗一律轉人工，
                            # 不會因為淨值符合就跳過 RTP 這關直接自動回覆。
                            _nw_aid = _nw_rows[0].get("aid")
                            if _nw_aid is None:
                                logger.error(f"Bot {bot_id} 查輸贏回覆：API 1 回應缺少 aid 欄位（帳號={_nw_account}），轉人工")
                                _save_netwin_log(bot_id, chat_id, chat_name, chat_type, _nw_account, 1, _nw_netwin, "rtp_error", db)
                            else:
                                _nw_rtp_summary, _nw_rtp_err = await asyncio.to_thread(
                                    query_player_rtp, bot_record.netwin_api_base_url,
                                    bot_record.netwin_key_id, bot_record.netwin_api_key, _nw_aid,
                                )
                                if _nw_rtp_err is not None:
                                    logger.error(f"Bot {bot_id} 查輸贏回覆 RTP API 呼叫失敗（aid={_nw_aid}）：{_nw_rtp_err}")
                                    _save_netwin_log(bot_id, chat_id, chat_name, chat_type, _nw_account, 1, _nw_netwin, "rtp_error", db)
                                else:
                                    _nw_rtp = (_nw_rtp_summary or {}).get("rtp")
                                    if _nw_rtp is None:
                                        # 近7日完全無下注紀錄時 summary.rtp 為 null，跟淨值剛好是0同樣道理，
                                        # 不能直接套用固定回覆，交由人工確認。
                                        _save_netwin_log(bot_id, chat_id, chat_name, chat_type, _nw_account, 1, _nw_netwin, "rtp_null", db, rtp=None)
                                    elif _nw_rtp < bot_record.netwin_rtp_threshold:
                                        _nw_reply = (
                                            (bot_record.netwin_reply_zh if _nw_is_zh else bot_record.netwin_reply_en)
                                            or _nw_fallback
                                        )
                                        _nw_is_auto = True
                                        _save_netwin_log(bot_id, chat_id, chat_name, chat_type, _nw_account, 1, _nw_netwin, "auto_replied", db, rtp=_nw_rtp)
                                    else:
                                        _save_netwin_log(bot_id, chat_id, chat_name, chat_type, _nw_account, 1, _nw_netwin, "over_rtp_threshold", db, rtp=_nw_rtp)

                # 查輸贏回覆刻意不套用「找不到答案時靜默」——自動回覆本身已有
                # netwin_reply_delay_seconds 延遲，若查無結果時又靜默不回覆，兩者疊加會讓
                # 人員誤以為訊息仍在延遲回覆中，錯過真正需要人工確認的查輸贏請求。這類訊息
                # 一律回覆，讓人員能立即看到「已轉人工」的提示，不會被靜默設定吃掉。
                if _nw_is_auto:
                    # 查詢到結果並符合自動回覆條件時，刻意延遲數秒再回覆，避免速度過快讓廠商
                    # 懷疑機器人根本沒有真的去查（延遲秒數可於後台調整，預設 30 秒）。
                    # 注意：python-telegram-bot 預設同一個機器人「一次只處理一則訊息」
                    # （max_concurrent_updates=1，未額外設定為並行），若在這裡直接
                    # await asyncio.sleep() 卡住，會連帶擋住這個機器人在等待期間收到的
                    # 所有其他訊息（不限同一群組），變成整個機器人沒反應。因此改成丟到
                    # 獨立的背景 asyncio task 執行，這裡立刻 return 讓訊息佇列可以繼續往
                    # 下處理，多筆查輸贏各自倒數、互不影響。
                    _nw_delay = bot_record.netwin_reply_delay_seconds
                    if _nw_delay is None:
                        _nw_delay = 30
                    asyncio.create_task(_send_delayed_netwin_reply(
                        update, _nw_delay, _nw_reply, bot_id, chat_id, chat_name, chat_type,
                        _ticket_creation_enabled, text,
                    ))
                    return
                await update.message.reply_text(_nw_reply)
                _record_group_stat(bot_id, chat_id, chat_name, chat_type, db)
                _save_no_answer_log(bot_id, chat_id, chat_name, text, db)
                return
            # 未命中查輸贏觸發關鍵字：不中止，改走原本流程

        # 1. 先嘗試關鍵字規則比對
        rules = db.query(models.KeywordRule).filter(
            models.KeywordRule.bot_id == bot_id,
            models.KeywordRule.is_enabled == True
        ).all()

        tg_msg_id = update.message.message_id  # Telegram 原生訊息 ID

        import re as _re
        _is_chinese = bool(_re.search(r'[一-鿿㐀-䶿]', text))

        _kw_window = bot_record.keyword_repeat_window_minutes
        if _kw_window is None:
            _kw_window = _KW_REPEAT_DEFAULT_MINUTES

        for rule in rules:
            if rule.keyword.lower() in text.lower():
                # 時間窗內同群組已自動回過同一段內容（中英文版視為同一段）→ 不重發、不建工單：
                # 第 2 次回轉人工訊息，第 3 次起靜默，皆記入無解答紀錄
                _kw_key = (bot_id, chat_id, rule.reply_message)
                _kw_repeat = _keyword_repeat_hit(_kw_key, _kw_window)
                if _kw_repeat:
                    logger.info(f"Bot {bot_id} 關鍵字規則「{rule.keyword}」{_kw_window} 分鐘內第 {_kw_repeat} 次觸發，不重複回覆")
                    if is_managed:
                        # 管控模式：訊息留給人員查看，但不再建立相同的待發送回覆
                        _save_live_message(bot_id, chat_id, chat_name, chat_type,
                                           sender_id, sender_name, text, db,
                                           telegram_message_id=tg_msg_id)
                    elif _kw_repeat == 2 and not (_group_setting and _group_setting.silent_no_answer):
                        await update.message.reply_text(
                            "您好，人員將會協助確認，請稍後" if _is_chinese
                            else "Hello, our team will assist you shortly. Please wait."
                        )
                        _record_group_stat(bot_id, chat_id, chat_name, chat_type, db)
                    _save_no_answer_log(bot_id, chat_id, chat_name, text, db)
                    return
                reply_text = (
                    rule.reply_message
                    if _is_chinese or not rule.reply_message_en
                    else rule.reply_message_en
                )
                reply_text = _ensure_link_intro(reply_text, _is_chinese)
                if is_managed:
                    # 管控模式：記錄訊息 + 建立待發送回覆
                    msg = _save_live_message(bot_id, chat_id, chat_name, chat_type,
                                             sender_id, sender_name, text, db,
                                             telegram_message_id=tg_msg_id)
                    _save_pending_reply(bot_id, chat_id, msg.id, reply_text, db, source="keyword")
                else:
                    await update.message.reply_text(reply_text)
                    _record_group_stat(bot_id, chat_id, chat_name, chat_type, db)
                    if _ticket_creation_enabled:
                        threading.Thread(target=_create_freshdesk_ticket_bg, args=(text, reply_text, chat_name, bot_id, chat_id, chat_type, "keyword_rule"), daemon=True).start()
                _remember_keyword_reply(_kw_key, _kw_window)
                return

        # 功能一：訊息少於 10 字元且關鍵字無匹配 → 跳過
        # 例外：AI基本資訊群組裡命中基本資訊需求關鍵字的短句（例如「提供游戏清单」）照常處理
        if len(text.strip()) < _MIN_TEXT_LEN and not _is_asset_kb_message(_group_setting, text):
            logger.debug(f"Bot {bot_id} 訊息長度 {len(text.strip())} < {_MIN_TEXT_LEN}，略過")
            return

        # 功能一-a：純問候/感謝/道別語、訊息含「ignore」字樣、完全沒有英文/中文字元的純數字訊息
        # （例如單純貼上的 IP 位址）、整段只有一個/多個網址沒有其他文字說明、整段只是tag一個/多個
        # 帳號沒有其他文字，或整段訊息就是機器人自己的轉人工制式訊息（機器人對機器人測試情境）
        # → 跳過，不回覆不記錄
        if (_is_greeting_or_thanks(text) or _contains_ignore_keyword(text)
                or _is_pure_numeric_message(text) or _is_bare_url_message(text)
                or _is_mention_only_message(text) or _is_self_fallback_message(text)):
            logger.debug(f"Bot {bot_id} 偵測到純問候/感謝語、ignore關鍵字、純數字、純網址、純TAG帳號或機器人自身制式訊息，略過：「{text[:30]}」")
            return

        # 功能一-b：申請表單格式偵測 / 一定查不到答案的主題（進度詢問、重置密碼、玩家個案投訴、單獨貼IP等）→ 跳過知識庫，直接 fallback
        if (_is_application_form(text) or _is_no_kb_topic(text) or _is_player_report(text)
                or _is_bare_ip_message(text) or _is_bare_code_message(text) or _is_rtp_anomaly_complaint(text)
                or _is_bare_timestamp_message(text)):
            logger.info(f"Bot {bot_id} 偵測到申請表單格式或無解答主題，跳過知識庫直接 fallback")
            if bool(_group_setting.silent_no_answer if _group_setting else False):
                _save_no_answer_log(bot_id, chat_id, chat_name, text, db)
                return
            import re
            fallback_msg = (
                "您好，人員將會協助確認，請稍後"
                if re.search(r'[一-鿿㐀-䶿]', text)
                else "Hello, our team will assist you shortly. Please wait."
            )
            await update.message.reply_text(fallback_msg)
            _record_group_stat(bot_id, chat_id, chat_name, chat_type, db)
            _save_no_answer_log(bot_id, chat_id, chat_name, text, db)
            return

        # 功能二：同一使用者的無匹配冷卻（6 秒內不重複 fallback）
        cooldown_key = f"{bot_id}:{sender_id or chat_id}"
        now = time.monotonic()
        last_ts = _no_match_ts.get(cooldown_key, 0)

        # 2. 檢查此群組是否啟用 AI 問答
        group_setting = db.query(models.TelegramGroupSetting).filter(
            models.TelegramGroupSetting.bot_id == bot_id,
            models.TelegramGroupSetting.chat_id == chat_id,
        ).first()
        # AI基本資訊：AI 問答關閉、且該群組開了「AI基本資訊」時，改查「基本資訊知識庫」（只回答遊戲素材需求）。
        # 此時一律不記救援候選（AI 救援尚未使用，基本資訊群組先不納入）。基本資訊關鍵字閘門沒命中就
        # 完全略過（不呼叫 AI、不回覆，行為與沒開 AI基本資訊時相同）；命中後繼續走下面的步驟 3，
        # 沿用同一套管控待審、靜默、冷卻、fallback、統計與無解答紀錄邏輯。
        # 前面的長度過濾、跳過知識庫關鍵字、遊戲素材查詢（JILI/TADA）都已經先執行過。
        _asset_mode = False
        if group_setting and not group_setting.ai_enabled and group_setting.ai_material_enabled:
            from services.game_asset_service import detect_asset_kb_request
            if not detect_asset_kb_request(text):
                logger.debug(f"Bot {bot_id} 群組 {chat_id} AI基本資訊：未命中基本資訊需求關鍵字，略過")
                return
            logger.info(f"Bot {bot_id} 群組 {chat_id} AI基本資訊：命中基本資訊需求關鍵字，查詢基本資訊知識庫")
            _asset_mode = True
        elif group_setting and not group_setting.ai_enabled:
            logger.info(f"Bot {bot_id} 群組 {chat_id} AI 問答已關閉，跳過知識庫查詢")
            # 救援功能：記錄候選訊息 / 標記已被直接回覆
            rescue_setting = db.query(models.AIRescueSetting).filter(
                models.AIRescueSetting.bot_id == bot_id,
                models.AIRescueSetting.enabled == True,
            ).first()
            if rescue_setting:
                reply_to_id = (
                    update.message.reply_to_message.message_id
                    if update.message.reply_to_message else None
                )
                if reply_to_id:
                    # 若此訊息是直接 reply 某則候選 → 標記已被人工回應
                    candidate = db.query(models.AIRescueCandidate).filter(
                        models.AIRescueCandidate.bot_id == bot_id,
                        models.AIRescueCandidate.chat_id == chat_id,
                        models.AIRescueCandidate.telegram_message_id == reply_to_id,
                        models.AIRescueCandidate.is_handled == False,
                    ).first()
                    if candidate:
                        from datetime import datetime
                        candidate.is_handled = True
                        candidate.handled_at = datetime.utcnow()
                        try:
                            db.commit()
                            logger.info(f"[Rescue] 候選訊息 {reply_to_id} 已被人工回覆，標記 handled")
                        except Exception:
                            db.rollback()
                else:
                    # 非 reply 訊息 → 存為新的救援候選
                    _save_rescue_candidate(
                        bot_id, chat_id, chat_name, chat_type,
                        sender_id, sender_name, text,
                        update.message.message_id, db
                    )
            return

        # 3. 嘗試知識庫 AI 回覆
        try:
            result = await asyncio.to_thread(
                query_knowledge, bot_id, text, kb_type="asset" if _asset_mode else "general")
        except Exception as e:
            logger.error(f"Bot {bot_id} query_knowledge 發生例外：{e}", exc_info=True)
            result = None

        # result = (reply, in_tok, out_tok, cache_read, cache_write)
        reply, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens = \
            result if result else (None, 0, 0, 0, 0)
        reply = _ensure_link_intro(reply, _is_chinese)

        if input_tokens or cache_read_tokens:
            record_usage(bot_id, input_tokens, output_tokens, db,
                         cache_read_tokens=cache_read_tokens, cache_write_tokens=cache_write_tokens)

        if is_managed:
            # 管控模式：無論 KB 是否找到答案，都記錄訊息讓管理員處理
            msg = _save_live_message(bot_id, chat_id, chat_name, chat_type,
                                     sender_id, sender_name, text, db,
                                     telegram_message_id=tg_msg_id)
            if reply:
                # token 跟著待發回覆存起來，管理員按「發送」時才寫對話日誌，要一併帶上，
                # 否則日誌／使用量統計的明細會是 0（總量在上面的 record_usage 已經計入）
                _save_pending_reply(bot_id, chat_id, msg.id, reply, db,
                                    source="asset_kb" if _asset_mode else "knowledge_base",
                                    input_tokens=input_tokens, output_tokens=output_tokens,
                                    cache_read_tokens=cache_read_tokens, cache_write_tokens=cache_write_tokens)
                logger.info(f"Bot {bot_id} 管控模式：已儲存訊息 + 待發回覆")
            else:
                if input_tokens or output_tokens or cache_read_tokens or cache_write_tokens:
                    # AI 有被呼叫卻找不到答案：同樣消耗 token，補一筆無解答紀錄讓使用量統計看得到
                    _save_no_answer_log(bot_id, chat_id, chat_name, text, db,
                                        input_tokens=input_tokens, output_tokens=output_tokens,
                                        cache_read_tokens=cache_read_tokens, cache_write_tokens=cache_write_tokens,
                                        kb_type="asset" if _asset_mode else "general")
                logger.info(f"Bot {bot_id} 管控模式：已儲存訊息（無 KB 答案，等待管理員手動回覆）")
        else:
            if reply:
                await update.message.reply_text(reply)
                _record_group_stat(bot_id, chat_id, chat_name, chat_type, db)
                # 基本資訊知識庫的回覆也寫入（kb_type=asset），使用量統計才看得到 token；
                # AI對話日誌頁只列 general，不會混進基本資訊回覆
                _save_conversation_log(bot_id, chat_id, chat_name, text, reply, db,
                                       input_tokens=input_tokens, output_tokens=output_tokens,
                                       cache_read_tokens=cache_read_tokens, cache_write_tokens=cache_write_tokens,
                                       kb_type="asset" if _asset_mode else "general")
                if _ticket_creation_enabled:
                    threading.Thread(target=_create_freshdesk_ticket_bg, args=(text, reply, chat_name, bot_id, chat_id, chat_type, "asset_kb" if _asset_mode else "kb"), daemon=True).start()
            else:
                # 沒有關鍵字規則也沒有知識庫結果 → fallback
                if bool(_group_setting.silent_no_answer if _group_setting else False):
                    # 靜默模式：不回覆、不受冷卻限制，仍記錄無解答 log
                    _save_no_answer_log(bot_id, chat_id, chat_name, text, db,
                                        input_tokens=input_tokens, output_tokens=output_tokens,
                                        cache_read_tokens=cache_read_tokens, cache_write_tokens=cache_write_tokens,
                                        kb_type="asset" if _asset_mode else "general")
                    return
                # 一般模式（含冷卻）
                if now - last_ts < _COOLDOWN_SECS:
                    logger.debug(f"Bot {bot_id} 使用者 {cooldown_key} 冷卻中，略過 fallback")
                    if input_tokens or output_tokens or cache_read_tokens or cache_write_tokens:
                        # 冷卻只是不重複回覆；這次 AI 已經被呼叫、token 已消耗，仍要記錄讓使用量統計對得上
                        _save_no_answer_log(bot_id, chat_id, chat_name, text, db,
                                            input_tokens=input_tokens, output_tokens=output_tokens,
                                            cache_read_tokens=cache_read_tokens, cache_write_tokens=cache_write_tokens,
                                            kb_type="asset" if _asset_mode else "general")
                    return
                _no_match_ts[cooldown_key] = now
                import re
                fallback_msg = (
                    "您好，人員將會協助確認，請稍後"
                    if re.search(r'[一-鿿㐀-䶿]', text)
                    else "Hello, our team will assist you shortly. Please wait."
                )
                await update.message.reply_text(fallback_msg)
                _record_group_stat(bot_id, chat_id, chat_name, chat_type, db)
                _save_no_answer_log(bot_id, chat_id, chat_name, text, db,
                                    input_tokens=input_tokens, output_tokens=output_tokens,
                                    cache_read_tokens=cache_read_tokens, cache_write_tokens=cache_write_tokens,
                                    kb_type="asset" if _asset_mode else "general")


def _save_live_message(bot_id, chat_id, chat_name, chat_type, sender_id, sender_name, text, db, telegram_message_id=None):
    import models
    msg = models.TelegramMessage(
        bot_id=bot_id, chat_id=chat_id, chat_name=chat_name, chat_type=chat_type,
        sender_id=sender_id, sender_name=sender_name, text=text, is_read=False,
        telegram_message_id=telegram_message_id,
    )
    db.add(msg)
    db.commit()
    db.refresh(msg)
    return msg


def _save_pending_reply(bot_id, chat_id, message_id, reply_text, db, source="knowledge_base",
                        input_tokens=0, output_tokens=0, cache_read_tokens=0, cache_write_tokens=0):
    import models
    pending = models.TelegramPendingReply(
        bot_id=bot_id, chat_id=chat_id, message_id=message_id,
        reply_text=reply_text, status="pending", source=source,
        input_tokens=input_tokens, output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens, cache_write_tokens=cache_write_tokens,
    )
    db.add(pending)
    db.commit()


def _refresh_chat_name(bot_id: int, chat_id: str, chat_name: str, db):
    """每次收到訊息時，把最新群組名稱同步到最近一筆 stat 記錄，不影響計數。"""
    import models
    latest = db.query(models.TelegramGroupStat).filter(
        models.TelegramGroupStat.bot_id == bot_id,
        models.TelegramGroupStat.chat_id == chat_id,
    ).order_by(models.TelegramGroupStat.date.desc()).first()
    if latest and latest.chat_name != chat_name:
        latest.chat_name = chat_name
        try:
            db.commit()
        except Exception:
            db.rollback()


def _is_asset_kb_message(group_setting, text: str) -> bool:
    """該群組目前走基本資訊知識庫（AI 問答關、AI基本資訊開），且訊息命中基本資訊需求關鍵字。"""
    if not group_setting or group_setting.ai_enabled or not group_setting.ai_material_enabled:
        return False
    from services.game_asset_service import detect_asset_kb_request
    return detect_asset_kb_request(text)


def _ensure_new_group_defaults(bot_id: int, chat_id: str, chat_name: str, chat_type: str, db):
    """新群組的預設設定：AI 問答關閉、AI基本資訊開啟、找不到答案時靜默。

    「新群組」＝該機器人在這個群組既沒有群組設定、也從來沒有任何統計紀錄（沒回覆過）。已經有紀錄的
    既有群組（含從沒被手動調整過設定、沿用舊預設 AI 問答開啟／固定回覆的群組）完全不受影響。
    只處理 group／supergroup，私訊不套用。同時補一筆 0 回覆的今日統計，讓新群組一進來就會出現在
    「群組管理」清單（清單是以統計紀錄列出群組；否則群組要等到機器人第一次回覆才會出現，而 AI基本資訊
    只在命中素材需求時才回覆，新群組可能很久都看不到）。0 回覆不影響任何回覆數統計的合計。
    任何失敗都只記 log，不可影響訊息處理。"""
    if chat_type not in ("group", "supergroup"):
        return
    import models
    from timezone_utils import taipei_today
    try:
        has_setting = db.query(models.TelegramGroupSetting.id).filter(
            models.TelegramGroupSetting.bot_id == bot_id,
            models.TelegramGroupSetting.chat_id == chat_id,
        ).first()
        has_stat = db.query(models.TelegramGroupStat.id).filter(
            models.TelegramGroupStat.bot_id == bot_id,
            models.TelegramGroupStat.chat_id == chat_id,
        ).first()
        if has_setting or has_stat:
            return
        db.add(models.TelegramGroupSetting(
            bot_id=bot_id, chat_id=chat_id,
            ai_enabled=False, ai_material_enabled=True, silent_no_answer=True,
        ))
        db.add(models.TelegramGroupStat(
            bot_id=bot_id, chat_id=chat_id, chat_name=chat_name,
            chat_type=chat_type, date=taipei_today().isoformat(), reply_count=0,
        ))
        db.commit()
        logger.info(f"Bot {bot_id} 新群組 {chat_id}（{chat_name}）已套用預設設定：AI基本資訊、找不到答案時靜默")
    except Exception as e:
        logger.error(f"Bot {bot_id} 建立新群組預設設定失敗：{e}")
        db.rollback()


def _record_group_stat(bot_id: int, chat_id: str, chat_name: str, chat_type: str, db):
    from timezone_utils import taipei_today
    import models
    today = taipei_today().isoformat()
    stat = db.query(models.TelegramGroupStat).filter(
        models.TelegramGroupStat.bot_id == bot_id,
        models.TelegramGroupStat.chat_id == chat_id,
        models.TelegramGroupStat.date == today,
    ).first()
    if stat:
        stat.reply_count += 1
        stat.chat_name = chat_name  # 更新最新名稱
    else:
        stat = models.TelegramGroupStat(
            bot_id=bot_id, chat_id=chat_id, chat_name=chat_name,
            chat_type=chat_type, date=today, reply_count=1,
        )
        db.add(stat)
    try:
        db.commit()
    except Exception as e:
        logger.error(f"記錄群組統計失敗：{e}")
        db.rollback()


bot_manager = BotManager()


def start_all_enabled_bots(db):
    import models
    bots = db.query(models.TelegramBot).filter(models.TelegramBot.is_enabled == True).all()
    for bot in bots:
        try:
            bot_manager.start_bot(bot.id, bot.token, db)
        except Exception as e:
            logger.error(f"啟動機器人 {bot.id} 失敗：{e}")


def _save_conversation_log(bot_id, chat_id, chat_name, question, answer, db,
                            input_tokens=0, output_tokens=0, cache_read_tokens=0, cache_write_tokens=0,
                            kb_type="general"):
    import models
    from datetime import datetime, timedelta
    log = models.ConversationLog(
        bot_id=bot_id, chat_id=chat_id, chat_name=chat_name,
        question=question, answer=answer,
        input_tokens=input_tokens, output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens, cache_write_tokens=cache_write_tokens,
        kb_type=kb_type,
    )
    db.add(log)
    try:
        db.commit()
        cutoff = datetime.utcnow() - timedelta(days=7)
        db.query(models.ConversationLog).filter(
            models.ConversationLog.created_at < cutoff
        ).delete()
        db.commit()
    except Exception as e:
        logger.error(f"儲存對話 log 失敗：{e}")
        db.rollback()


def _save_no_answer_log(bot_id, chat_id, chat_name, question, db,
                         input_tokens=0, output_tokens=0, cache_read_tokens=0, cache_write_tokens=0,
                         kb_type="general"):
    import models
    from datetime import datetime, timedelta
    log = models.NoAnswerLog(
        bot_id=bot_id, chat_id=chat_id, chat_name=chat_name, question=question,
        input_tokens=input_tokens, output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens, cache_write_tokens=cache_write_tokens,
        kb_type=kb_type,
    )
    db.add(log)
    try:
        db.commit()
        cutoff = datetime.utcnow() - timedelta(days=7)
        db.query(models.NoAnswerLog).filter(
            models.NoAnswerLog.created_at < cutoff
        ).delete()
        db.commit()
    except Exception as e:
        logger.error(f"儲存無解答 log 失敗：{e}")
        db.rollback()


def _save_whitelist_log(bot_id, chat_id, chat_name, vendor_name, ip_list, status, db, full_username=None,
                        site="old"):
    import models
    log = models.WhitelistLog(
        bot_id=bot_id, chat_id=chat_id, chat_name=chat_name,
        vendor_name=vendor_name, full_username=full_username, ip_list=ip_list, status=status, site=site,
    )
    db.add(log)
    try:
        db.commit()
    except Exception as e:
        logger.error(f"儲存白名單 log 失敗：{e}")
        db.rollback()


def _save_netwin_log(bot_id, chat_id, chat_name, chat_type, extracted_account, match_count,
                      netwin_2d_thb, outcome, db, rtp=None):
    import models
    log = models.NetwinQueryLog(
        bot_id=bot_id, chat_id=chat_id, chat_name=chat_name, chat_type=chat_type,
        extracted_account=extracted_account, match_count=match_count,
        netwin_2d_thb=netwin_2d_thb, rtp=rtp, outcome=outcome,
    )
    db.add(log)
    try:
        db.commit()
    except Exception as e:
        logger.error(f"儲存查輸贏回覆 log 失敗：{e}")
        db.rollback()


async def _send_delayed_netwin_reply(update, delay_seconds, reply_text, bot_id, chat_id,
                                      chat_name, chat_type, ticket_creation_enabled, question_text):
    """查輸贏自動回覆的延遲發送：獨立的背景 task，不佔用該機器人的訊息處理佇列
    （PTB 預設同一機器人一次只處理一則訊息），讓多筆查輸贏可以各自倒數、互不影響。
    因為是延後執行，原本呼叫端的 db session 早已隨當次訊息處理結束而關閉，這裡另外
    開一個新的 session 使用。"""
    if delay_seconds and delay_seconds > 0:
        await asyncio.sleep(delay_seconds)
    try:
        await update.message.reply_text(reply_text)
    except Exception as e:
        logger.error(f"Bot {bot_id} 查輸贏延遲回覆發送失敗：{e}", exc_info=True)
        return

    from database import SessionLocal
    db2 = SessionLocal()
    try:
        _record_group_stat(bot_id, chat_id, chat_name, chat_type, db2)
    finally:
        db2.close()

    if ticket_creation_enabled:
        threading.Thread(
            target=_create_freshdesk_ticket_bg,
            args=(question_text, reply_text, chat_name, bot_id, chat_id, chat_type, "netwin"), daemon=True
        ).start()


def _save_rescue_candidate(bot_id, chat_id, chat_name, chat_type,
                            sender_id, sender_name, text, telegram_message_id, db):
    import models
    existing = db.query(models.AIRescueCandidate).filter(
        models.AIRescueCandidate.bot_id == bot_id,
        models.AIRescueCandidate.chat_id == chat_id,
        models.AIRescueCandidate.telegram_message_id == telegram_message_id,
    ).first()
    if existing:
        return
    candidate = models.AIRescueCandidate(
        bot_id=bot_id, chat_id=chat_id, chat_name=chat_name, chat_type=chat_type,
        telegram_message_id=telegram_message_id, text=text,
        sender_id=sender_id, sender_name=sender_name,
    )
    db.add(candidate)
    try:
        db.commit()
        logger.debug(f"[Rescue] 已記錄候選訊息 msg_id={telegram_message_id} chat={chat_id}")
    except Exception as e:
        logger.error(f"[Rescue] 儲存候選失敗: {e}")
        db.rollback()


def _send_notify_message(ticket_id, group_name: str, question: str, error_msg: str = None, answer: str = None):
    """發送 Freshdesk 工單建立通知到指定 Telegram 群組"""
    try:
        from database import SessionLocal
        import models as _models
        db = SessionLocal()
        try:
            setting = db.query(_models.NotifySetting).filter(
                _models.NotifySetting.enabled == True
            ).first()
            if not setting:
                return
            success = ticket_id is not None
            lines = [
                f"群組名稱：{group_name}",
                f"問題訊息：{question}",
                f"回覆內容：{answer or ''}",
                f"建立狀態：{'✅ 成功' if success else '❌ 失敗'}",
            ]
            if success:
                lines.append(f"工單編號：#{ticket_id}")
            else:
                lines.append(f"失敗原因：{error_msg or '未知錯誤'}")
            # 每個欄位標題之間空一行，避免問題訊息/回覆內容字數較多時跟下一個標題黏在一起難以辨識
            text = "\n\n".join(lines)
            bot_manager.send_message(setting.bot_id, setting.chat_id, text)
        finally:
            db.close()
    except Exception as e:
        logger.error(f"[Notify] 發送通知失敗: {e}")


def _create_freshdesk_ticket_bg(question: str, answer: str, group_name: str,
                                 bot_id=None, chat_id=None, chat_type=None, source=None):
    """背景建立 Freshdesk 工單，不阻擋 bot 回覆流程。
    有帶 bot_id/chat_id/source 時，順便寫一筆永久保留的 TicketCreationLog（用於「回覆工單統計」
    頁面），不受 ConversationLog 7天清除影響；source 用來分類統計，避免跟白名單/查輸贏的
    既有統計重複計算。"""
    if bot_id is not None and source is not None:
        import models
        from database import SessionLocal
        db_log = SessionLocal()
        try:
            db_log.add(models.TicketCreationLog(
                bot_id=bot_id, chat_id=chat_id, chat_name=group_name,
                chat_type=chat_type, source=source,
            ))
            db_log.commit()
        except Exception as e:
            logger.error(f"儲存 TicketCreationLog 失敗（source={source}）：{e}")
            db_log.rollback()
        finally:
            db_log.close()

    ticket_id = None
    error_msg = None
    try:
        resp = requests.post(
            "https://freshdesk-ticket-creation.onrender.com/api/create-ticket-from-bot",
            json={"question": question, "answer": answer, "group_name": group_name},
            timeout=90,
        )
        if resp.ok:
            ticket_id = resp.json().get('id')
            logger.info(f"[Freshdesk] 工單建立成功 ID={ticket_id} group={group_name}")
        else:
            error_msg = f"HTTP {resp.status_code}: {resp.text[:200]}"
            logger.warning(f"[Freshdesk] 建單失敗 {resp.status_code}: {resp.text[:500]}")
    except Exception as e:
        error_msg = str(e)
        logger.error(f"[Freshdesk] 建單例外: {e}")
    _send_notify_message(ticket_id, group_name, question, error_msg, answer=answer)
