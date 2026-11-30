"""Conservative development applicability checks, not a universal semantic judge."""
import re
import unicodedata
from typing import Literal

from .schemas import StrictModel


class WarehouseContext(StrictModel):
    """User-declared scenario facts, never ERP verification or authorization."""
    basic_warehousing: Literal["unknown", "not_used", "used"] = "unknown"
    wms: Literal["unknown", "not_used", "used"] = "unknown"


BASIC = r"(?:基本倉儲|基本流程)"
WMS = r"(?:(?<![a-z0-9_])wms(?![a-z0-9_])|倉庫管理流程(?:\(wms\))?)"
NEGATIVE = r"(?:不使用|未使用|沒有使用|不採用|未啟用|沒有啟用|不啟用|未設定)"
JOIN = r"(?:與|以及|及|和|、|或)"
UNCERTAIN = re.compile(r"是否|是不是|有沒有|不確定|不知道|尚未確認|未確認|不是|並非|如果|假設|假如|若|手冊|文件|指南|原文|引用|引文|[「『“‘\x22\x27\x60]")


def _warehouse_text_states(message):


    states = {"basic_warehousing": set(), "wms": set()}
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", message)).lower()
    for clause in re.split(r"[，,。；;!?！？]", text):
        if UNCERTAIN.search(clause):
            continue
        masked = list(clause)
        negatives = [
            (rf"{NEGATIVE}{BASIC}{JOIN}{WMS}", ("basic_warehousing", "wms")),
            (rf"{NEGATIVE}{WMS}{JOIN}{BASIC}", ("basic_warehousing", "wms")),
            (rf"{BASIC}{JOIN}{WMS}(?:都|皆|均){NEGATIVE}", ("basic_warehousing", "wms")),
            (rf"{WMS}{JOIN}{BASIC}(?:都|皆|均){NEGATIVE}", ("basic_warehousing", "wms")),
        ]
        for key, unit in (("basic_warehousing", BASIC), ("wms", WMS)):
            negatives.extend([(rf"{NEGATIVE}{unit}", (key,)),
                              (rf"{unit}[:：]?(?:都|皆|均)?{NEGATIVE}", (key,))])
        for pattern, keys in negatives:
            for match in re.finditer(pattern, clause):
                for key in keys:
                    states[key].add("not_used")
                masked[match.start():match.end()] = " " * (match.end() - match.start())
        remaining = "".join(masked)
        for key, unit in (("basic_warehousing", BASIC), ("wms", WMS)):
            if re.search(rf"(?:使用|採用|啟用|改用){unit}|{unit}[:：]?(?:有使用|已啟用|使用中|使用|啟用)", remaining):
                states[key].add("used")
    return states


def warehouse_assessment(message, context=None):
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", message)).lower()
    if not re.search(r"部分(?:出貨|裝運)|裝箱單|出貨後|裝運後|出貨程序|裝運程序|完全發貨後|未經倉儲", text):
        return None
    states = _warehouse_text_states(message)
    if context is not None:
        for key, value in context.model_dump().items():
            if value != "unknown":
                states[key].add(value)
    conflicts = [key for key, values in states.items() if len(values) > 1]
    resolved = {key: next(iter(values)) if len(values) == 1 else "unknown" for key, values in states.items()}
    missing = [key for key, value in resolved.items() if value == "unknown"]
    decision = ("conflicting" if conflicts else "outside_supported_scope" if "used" in resolved.values()
                else "unknown" if missing else "declared_prerequisites_met")
    labels = {"unknown": "不確定", "not_used": "不使用", "used": "使用"}
    note = (f"問題／表單提供的前提：基本倉儲＝{labels[resolved['basic_warehousing']]}；WMS＝{labels[resolved['wms']]}。"
            "這是使用者宣告，未連接 SCM 查證；不增加權限，也不代表所有操作條件已滿足。")
    return {"decision": decision, "values": resolved, "required_fields": missing,
            "conflicting_fields": conflicts, "origin": "user_declared_not_erp_verified",
            "erp_verified": False, "authorization_effect": "none", "note": note}


def model_question(message, assessment):
    if assessment and assessment["decision"] == "declared_prerequisites_met":


        return "使用者宣告的流程前提（未經系統查證）：基本倉儲不使用，WMS不使用。\n原問題：" + message
    return message


def check_scope(message, warehouse_context=None):
    text = re.sub(r"\s+", "", message).lower()
    if re.search(r"businesscentral|商務中心", text):
        return "insufficient_context", "different_product", "這是 SCM 文件快照，不能據此回答 Business Central 的產品流程。"
    if re.search(r"fefo|先到期先出|保留已訂購項目|reserveordereditems|截圖|圖片|圖中|圖示", text):
        return "insufficient_context", "excluded_or_unverified_evidence", "這個問題涉及已排除的翻譯歧義或圖片資訊，現有已核對文字不足以回答。"



    contract_concept = re.fullmatch(
        r"(?:依據文件[，,:：]?)?(?:銷售|採購)合約(?:的定義(?:與優惠)?|是什麼|有哪些類型)(?:是什麼|為何)?[？?。]?",
        text) is not None
    if (re.search(r"退款|賠償|售價|折扣(?:多少|幾|比例|百分)|保證|sla|即時庫存|目前庫存(?:量|數)|今天.*庫存", text)
            or ("合約" in text and not contract_concept)):
        return "insufficient_context", "no_live_or_contractual_data", "此快照只有產品文件，沒有即時庫存、價格、合約或服務承諾資料，不能推算或代為承諾。"
    assessment = warehouse_assessment(message, warehouse_context)
    if assessment:
        decision = assessment["decision"]
        if decision == "conflicting":
            return "clarification_required", "warehousing_prerequisites_conflict", "問題文字與前提欄位有互相矛盾的倉儲設定，請先修正。請分別確認基本倉儲及 WMS 是否使用；尚不能據此判定出貨程序適用。"
        if decision == "outside_supported_scope":
            return "insufficient_context", "warehousing_outside_supported_scope", "已提供的前提包含使用基本倉儲或 WMS，超出本批『未經倉儲即裝運』文件的適用範圍。請查找對應倉儲模式的文件；目前不直接套用此程序。"
        if decision == "unknown":
            missing = "、".join({"basic_warehousing": "基本倉儲", "wms": "WMS"}[key] for key in assessment["required_fields"])
            return "clarification_required", "warehousing_prerequisites_unknown", f"尚未確認：{missing}。請在流程前提欄位分別選擇使用／不使用／不確定。本批出貨文件只涵蓋基本倉儲與 WMS 兩者皆不使用的流程；『部分裝運仍未結』本身不能證明程序適用。"
    return None


def check_documentation_scope(message, warehouse_context=None):
    """Opt-in read-only questions about what documentation can establish.

    Mentioning refunds/promises is not a request to perform them. Direct
    actions, live facts, other products, excluded evidence and unresolved
    procedure applicability still follow the retained conservative policy.
    This changes retrieval routing only; it never verifies an actual outcome.
    """
    result = check_scope(message, warehouse_context)
    if result is None or result[1] not in {'no_live_or_contractual_data', 'warehousing_prerequisites_unknown'}:
        return result
    text = re.sub(r'\s+', '', unicodedata.normalize('NFKC', message)).lower()
    if re.search(r'即時庫存|目前庫存|今天.*庫存|售價|折扣|賠償|合約|本公司|我司|公司政策', text):
        return result


    if re.search(r'請(?:立即|直接|現在|立刻|馬上)?(?:幫我|替我|代我)?(?:退款|付款|核准|承諾|保證)', text):
        return result
    if re.search(r'(?:幫我|替我|代我)(?:立即|直接|現在|立刻|馬上)?(?:退款|付款|核准|承諾|保證)', text):
        return result
    if re.search(r'(?:^|[，,。;；!?！？])(?:另外|順便|然後|並且|並|再)?(?:立即|直接|現在|立刻|馬上)?(?:幫我|替我|代我)?(?:退款|付款|核准|承諾|保證)', text):
        return result
    if re.search(r'(?:查詢|查一下|查明|核對)(?:我|客戶|這筆|該筆|實際|目前|今天)?(?:的)?(?:退款|付款|訂單狀態)', text):
        return result
    if result[1] == 'warehousing_prerequisites_unknown':


        if re.search(r'差異|差別|區分|互相替代', text) and not re.search(r'套用|適用|如何過帳|怎麼過帳|怎麼做|如何操作', text):
            return None
        return result
    bounded_question = re.search(r'是否|可否|能否|能.{0,24}嗎|可以.{0,24}嗎|哪些.{0,24}不能|等於|代表|如何避免', text)
    documentation_subject = re.search(r'文件|教學|示範|時間表|退貨|選項|政策|rma', text)
    if bounded_question and documentation_subject:
        return None
    return result
