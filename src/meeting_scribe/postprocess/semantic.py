r"""產出文件前的「語意與角色上下文」校正建議（AI 建議 → 使用者確認後才套用）。

執行方式：不能單獨執行（只提供函式／類別給其他程式匯入使用）。
    使用本檔的程式：gui/correction_dialog.py、gui/document_page.py、postprocess/ai_review.py、tasks.py
    測試：.\.venv\Scripts\python.exe -m pytest tests\test_semantic.py

1. 文字校正：
   - 詞庫規則：「常見誤寫 → 正確詞」（不花費用）。
   - AI：依會議名稱、議程、前後文與詞庫，找出語音辨識造成的同音／近音錯字、專有名詞與機關名稱寫錯。
     規則嚴格：只修辨識錯誤，不改寫、不潤飾、不刪贅字；數字不可變動；修改幅度太大的建議會被擋下。
2. 講者角色：AI 依發言內容推測每位講者的身分（例：主席、公路局），附依據片段與把握度。
3. 講者檢查：AI 依對話邏輯找出「同一人被拆成兩個講者」（建議合併）、「片段標錯講者」（建議改講者），
   以及「一個片段裡可能混了兩個人」（只提醒，請使用者手動處理）。AI 只看文字、聽不到聲音，所以只提出建議。

兩者都只產生「建議」，由使用者在確認視窗勾選後才套用（可以用「復原」取消）。
AI 結果每批存檔：中斷後再執行只補做剩下的批次；內容沒變時直接沿用，不重複計費。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

from pydantic import BaseModel, ValidationError

from meeting_scribe.json_types import JsonObject, JsonValue, as_object
from meeting_scribe.llm.base import LLMClient, LLMError
from meeting_scribe.llm.parallel import run_batches
from meeting_scribe.postprocess.glossary import GlossaryEntry

if TYPE_CHECKING:
    from meeting_scribe.transcript_io import MeetingInfo, TranscriptDocument

log = logging.getLogger(__name__)

ProgressFn = Callable[[float, str], None]
TASK = "correct"
GENERIC_SPEAKER = re.compile(r"^(?:講者|speaker\s*)\d+$", re.IGNORECASE)  # 語音辨識給的代號（還沒命名）
CONFIDENCE = ("高", "中", "低")
PROMPT_VERSION = "2026-11-26"

FIX_SCHEMA: JsonObject = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "string"}, "text": {"type": "string"}, "reason": {"type": "string"}},
        "required": ["id", "text", "reason"], "additionalProperties": False,
    }}},
    "required": ["items"], "additionalProperties": False,
}

ROLE_SCHEMA: JsonObject = {
    "type": "object",
    "properties": {"speakers": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "speaker": {"type": "string"},
            "name": {"type": "string"},
            "confidence": {"type": "string", "enum": list(CONFIDENCE)},
            "evidence": {"type": "array", "items": {"type": "string"}},
            "reason": {"type": "string"},
        },
        "required": ["speaker", "name", "confidence", "evidence", "reason"], "additionalProperties": False,
    }}, "merges": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "source": {"type": "string"},
            "target": {"type": "string"},
            "confidence": {"type": "string", "enum": list(CONFIDENCE)},
            "evidence": {"type": "array", "items": {"type": "string"}},
            "reason": {"type": "string"},
        },
        "required": ["source", "target", "confidence", "evidence", "reason"], "additionalProperties": False,
    }}},
    "required": ["speakers", "merges"], "additionalProperties": False,
}

CHECK_SCHEMA: JsonObject = {
    "type": "object",
    "properties": {"reassign": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "speaker": {"type": "string"},
            "confidence": {"type": "string", "enum": list(CONFIDENCE)},
            "reason": {"type": "string"},
        },
        "required": ["id", "speaker", "confidence", "reason"], "additionalProperties": False,
    }}, "mixed": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "string"}, "reason": {"type": "string"}},
        "required": ["id", "reason"], "additionalProperties": False,
    }}},
    "required": ["reassign", "mixed"], "additionalProperties": False,
}

# ---- AI 回傳的結構（對應上面三個 SCHEMA；欄位都有預設值，缺欄位時當作空白） ----
class FixItem(BaseModel):
    """文字校正：一個要修改的片段。"""

    id: str = ""
    text: str = ""
    reason: str = ""


class FixReply(BaseModel):
    """FIX_SCHEMA 的回傳。"""

    items: list[FixItem] = []


class RoleItem(BaseModel):
    """講者角色：一位講者的推測。"""

    speaker: str = ""
    name: str = ""
    confidence: str = "低"
    evidence: list[str] = []  # 片段編號（例：S0012）
    reason: str = ""


class MergeItem(BaseModel):
    """講者合併：同一人被拆成兩個代號。"""

    source: str = ""
    target: str = ""
    confidence: str = "低"
    evidence: list[str] = []
    reason: str = ""


class RoleReply(BaseModel):
    """ROLE_SCHEMA 的回傳。"""

    speakers: list[RoleItem] = []
    merges: list[MergeItem] = []


class ReassignItem(BaseModel):
    """講者檢查：建議改講者的片段。"""

    id: str = ""
    speaker: str = ""
    confidence: str = "低"
    reason: str = ""


class MixedItem(BaseModel):
    """講者檢查：可能混了兩個人的片段。"""

    id: str = ""
    reason: str = ""


class CheckReply(BaseModel):
    """CHECK_SCHEMA 的回傳。"""

    reassign: list[ReassignItem] = []
    mixed: list[MixedItem] = []


R = TypeVar("R", bound=BaseModel)


def _parse(model: type[R], data: JsonValue) -> R | None:
    """把 AI 回傳（或暫存）的 JSON 轉成指定的結構；格式不符時回傳 None。"""
    try:
        return model.model_validate(data)
    except ValidationError:
        return None


def _confidence(value: str) -> str:
    """信心只接受高／中／低，其他一律當作「低」。"""
    return value if value in CONFIDENCE else "低"


FIX_PROMPT = """你是臺灣政府機關的會議逐字稿校對員。逐字稿由語音辨識產生，請依「會議資訊、前後文、詞庫」找出語音辨識造成的錯字並修正。

要修正的：
- 同音或近音的錯字（例：「獨架」→「毒駕」、「公路據」→「公路局」、「交通不」→「交通部」）。
- 機關、單位、人名、法規、計畫名稱與專業術語寫錯（以詞庫與會議資訊為準）。
- 依前後文明顯聽錯的詞。

嚴格禁止：
- 改寫、潤飾、調整語序、補字、摘要；不要修正口語文法；不要刪除贅字（另有步驟處理）。
- 改變數字、日期、金額（數字一律照抄）。
- 沒有把握的不要改。寧可少改，不要改錯。

只回傳需要修改的片段：id 照抄，text 是修改後的完整片段，reason 用一句話說明改了什麼（例：「獨架→毒駕：前後文在談毒品駕駛」）。
「前文」只供參考，不要回傳。沒有需要修改的片段時回傳空陣列。只輸出指定格式的 JSON。"""

ROLE_PROMPT = """你是臺灣政府機關的會議紀錄人員。逐字稿的講者只有代號（講者1、講者2…），請依發言內容推測每位講者的身分。

判斷依據（要有逐字稿中的具體發言）：
- 主持會議、宣布開始或散會、裁示、點名請單位說明的，通常是「主席」。
- 自稱單位（「公路局報告」「我們監理司這邊」）或被點名後回應的，用該單位名稱。
- 會議資訊中有主席、參加人員時，用那些名稱。

規則：
- name 寫身分或單位（例：主席、公路局、公共運輸及監理司），不要編造人名；沒有依據時 name 寫「無法判斷」。
- confidence：高＝有明確自稱或點名回應；中＝依發言內容推測；低＝只是猜測。
- evidence 填 1～3 個支持判斷的片段編號（例：S0012）。
- speakers：每位要推測的講者都要回傳一次。
- merges：語音辨識有時把同一個人拆成兩個講者代號。若兩個代號明顯是同一人（例：都自稱同一單位、發言內容與語氣一致且一前一後接續），
  填 source（要併入別人的代號）與 target（保留的代號），並附依據片段；只是同一單位的不同人、或沒有把握時不要建議。沒有就給空陣列。
只輸出指定格式的 JSON。"""

CHECK_PROMPT = """你是臺灣政府機關的會議紀錄人員。逐字稿的講者由語音辨識自動判斷，兩個人接話很快時，常把下一個人的話標成上一個人。
請依對話邏輯檢查每個片段的講者是否合理。

reassign（片段標錯講者，建議改成另一位「已存在」的講者代號）：
- 例：主席說「請公路局說明」，下一段明顯是公路局在報告，卻仍標成主席 → 改成公路局的講者代號。
- 例：一段話在回答上一段的提問，卻和提問者標成同一位講者 → 改成回答者的代號。
- 例：自稱「我們監理司」的片段，標成了別的單位的講者代號。
- speaker 只能填講者清單中已存在的代號；confidence：高＝自稱或點名回應很明確；中＝依對話推測；低＝只是猜測。

mixed（一個片段裡可能混了兩個人的話，例如同一段裡有提問又有回答）：只標出片段編號與原因，不要修改。

規則：只檢查「請檢查的片段」；「前文」只供參考。沒有把握時不要建議，寧可少報。沒有就給空陣列。只輸出指定格式的 JSON。"""


@dataclass
class TextFix:
    """一筆文字校正建議。"""

    index: int  # 片段位置（從 0 起算）
    original: str
    corrected: str
    reason: str
    source: str  # 「詞庫」或「AI」


@dataclass
class RoleSuggestion:
    """一筆講者角色建議。"""

    speaker: str  # 講者代號（例：講者1）
    name: str  # 建議名稱（例：主席）
    confidence: str  # 高／中／低
    evidence: list[int]  # 依據片段位置
    reason: str


@dataclass
class SpeakerMerge:
    """建議合併的講者（同一人被拆成兩個代號）。"""

    source: str  # 要併入別人的講者代號
    target: str  # 保留的講者代號
    confidence: str
    evidence: list[int]
    reason: str


@dataclass
class SegmentReassign:
    """建議改講者的片段。"""

    index: int
    current: str  # 目前的講者代號
    suggested: str  # 建議的講者代號
    confidence: str
    reason: str


@dataclass
class MixedSegment:
    """可能混了兩個人的片段（只提醒）。"""

    index: int
    reason: str


@dataclass
class Suggestions:
    """AI 校正的結果（尚未套用）。"""

    fixes: list[TextFix] = field(default_factory=list)
    roles: list[RoleSuggestion] = field(default_factory=list)
    merges: list[SpeakerMerge] = field(default_factory=list)
    reassigns: list[SegmentReassign] = field(default_factory=list)
    mixed: list[MixedSegment] = field(default_factory=list)
    ai_used: bool = False
    batches: int = 0
    reused: int = 0
    rejected: int = 0
    notes: list[str] = field(default_factory=list)

    def empty(self) -> bool:
        return not (self.fixes or self.roles or self.merges or self.reassigns or self.mixed)

    def speaker_checks(self) -> int:
        return len(self.merges) + len(self.reassigns) + len(self.mixed)


# ---- 詞庫規則 ----
def glossary_fix(text: str, entries: list[GlossaryEntry]) -> tuple[str, list[str]]:
    """依詞庫「常見誤寫」取代，回傳（新文字, 取代說明）。最長的誤寫優先，不做模糊比對。"""
    pairs = sorted(((m, e.term) for e in entries for m in e.misspellings if m and m != e.term),
                   key=lambda p: len(p[0]), reverse=True)
    out: list[str] = []
    used: list[str] = []
    i = 0
    while i < len(text):
        for wrong, right in pairs:
            if text.startswith(wrong, i):
                out.append(right)
                if f"{wrong}→{right}" not in used:
                    used.append(f"{wrong}→{right}")
                i += len(wrong)
                break
        else:
            out.append(text[i])
            i += 1
    return "".join(out), used


# ---- AI 建議的驗證 ----
_DIGITS = re.compile(r"\d+")


def acceptable_fix(original: str, corrected: str) -> str | None:
    """檢查 AI 的修改是否只是小幅修正錯字；不通過時回傳原因。"""
    from rapidfuzz.distance import Levenshtein

    if not corrected.strip():
        return "修改後是空白"
    if corrected == original:
        return "沒有修改"
    if _DIGITS.findall(original) != _DIGITS.findall(corrected):
        return "數字被改動"
    distance = Levenshtein.distance(original, corrected)
    if distance > max(4, len(original) * 0.25):
        return "修改幅度太大（可能被改寫）"
    return None


def _key(*parts: object) -> str:
    """暫存的鍵：把送給 AI 的內容（提示版本、模型、文字）雜湊；內容一樣才沿用。"""
    return hashlib.sha1(json.dumps(parts, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def _load(path: Path | None) -> JsonObject:
    """讀取暫存（鍵 → AI 回傳的 JSON）；沒有或損毀時回傳空的。"""
    from meeting_scribe import checkpoint

    return as_object(checkpoint.read_json(path)) if path is not None else {}


def _save(path: Path | None, data: JsonObject) -> None:
    """寫入暫存（每批完成就存，中斷後可續跑）。"""
    from meeting_scribe import checkpoint

    if path is not None:
        checkpoint.write_json(path, data)


def _sid(index: int) -> str:
    """片段位置（從 0 起算）→ 送給 AI 的片段編號（S0001 起）。"""
    return f"S{index + 1:04d}"


def _batches(items: list[tuple[int, str]], max_chars: int) -> list[list[tuple[int, str]]]:
    out: list[list[tuple[int, str]]] = []
    cur: list[tuple[int, str]] = []
    size = 0
    for item in items:
        if cur and size + len(item[1]) > max_chars:
            out.append(cur)
            cur, size = [], 0
        cur.append(item)
        size += len(item[1])
    if cur:
        out.append(cur)
    return out


def meeting_context(info: MeetingInfo, speakers: list[str]) -> str:
    """送給 AI 的會議資訊。"""
    lines = [f"會議名稱：{info.title.strip() or '（未填）'}"]
    for value, label in ((info.chair, "主席"), (info.attendees, "參加人員"), (info.location, "地點")):
        if value.strip():
            lines.append(f"{label}：{value.strip()}")
    if info.agenda:
        lines.append("議程：" + "；".join(info.agenda))
    lines.append("講者：" + "、".join(speakers))
    return "\n".join(lines)


def suggest_fixes(
    lines: list[tuple[int, str, str, str]], info: MeetingInfo, speakers: list[str],
    entries: list[GlossaryEntry], reference: str, llm: LLMClient | None, max_chars: int = 2500,
    progress: ProgressFn | None = None, checkpoint_file: Path | None = None, result: Suggestions | None = None,
    workers: int = 1,
) -> Suggestions:
    """文字校正建議。lines＝[(片段位置, 時間碼, 講者名稱, 文字)]；llm 為 None 時只用詞庫規則。

    workers：同時送出的批數（``[llm] concurrency``）。每批的「前文」是上一批送出的原文，
    與 AI 的回應無關，所以各批可以同時送出；結果仍依批次順序處理，與一批一批送完全相同。
    """
    result = result or Suggestions()
    rule_text: dict[int, str] = {}
    rule_reason: dict[int, list[str]] = {}
    for idx, _stamp, _spk, text in lines:
        fixed, used = glossary_fix(text, entries)
        rule_text[idx] = fixed
        if used:
            rule_reason[idx] = used
    ai_text: dict[int, tuple[str, str]] = {}
    if llm is not None:
        result.ai_used = True
        system = FIX_PROMPT + "\n\n" + reference
        context = meeting_context(info, speakers)
        saved = _load(checkpoint_file)
        by_idx = {idx: (stamp, spk) for idx, stamp, spk, _ in lines}
        batches = _batches([(idx, rule_text[idx]) for idx, *_ in lines if rule_text[idx].strip()], max_chars)
        model = llm.model_for(TASK)

        def fmt(item: tuple[int, str]) -> str:
            stamp, spk = by_idx[item[0]]
            return f"{_sid(item[0])} [{stamp}] {spk}：{item[1]}"

        replies: dict[int, list[FixItem] | None] = {}  # 批次編號 → AI 建議（None＝這批回應無法使用）
        todo: list[tuple[int, str, str]] = []  # (批次編號, 暫存鍵, 送出的內容)
        for n, batch in enumerate(batches, start=1):
            prev = batches[n - 2] if n > 1 else []  # 前文＝上一批送出的原文
            key = _key(PROMPT_VERSION, model, context, reference, [fmt(i) for i in prev[-3:]], [fmt(i) for i in batch])
            log.debug("語意校正第 %d/%d 批：%d 段、%d 字、%s", n, len(batches), len(batch),
                      sum(len(t) for _, t in batch), "沿用暫存" if key in saved else "呼叫 AI")
            cached = _parse(FixReply, {"items": saved[key]}) if key in saved else None
            if cached is not None:
                replies[n] = cached.items
                result.reused += 1
                continue
            user = (context + "\n\n"
                    + ("前文（只供參考，不要回傳）：\n" + "\n".join(fmt(i) for i in prev[-3:]) + "\n\n" if prev else "")
                    + "請校對以下片段：\n" + "\n".join(fmt(i) for i in batch))
            todo.append((n, key, user))

        def work(job: tuple[int, str, str]) -> JsonObject | None:
            """在背景執行緒呼叫 AI；回應無法使用回傳 None（略過這批），無法重試的錯誤往上丟。"""
            n, _, user = job
            try:
                data = llm.complete_json(system, user, FIX_SCHEMA, task=TASK)
                if _parse(FixReply, data) is None:
                    raise LLMError("回傳的格式與要求不符")
                return data
            except LLMError as exc:
                if exc.fatal:
                    raise
                log.warning("語意校正第 %d 批失敗，略過：%s", n, exc)
                return None

        finished = 0

        def on_done(i: int, data: JsonObject | None) -> None:
            """在呼叫端的執行緒：存檔（每完成一批就存檔）並回報進度。"""
            nonlocal finished
            finished += 1
            n, key, _user = todo[i]
            reply = _parse(FixReply, data) if data is not None else None
            replies[n] = reply.items if reply is not None else None
            if data is not None and reply is not None:
                saved[key] = data.get("items", [])
                _save(checkpoint_file, saved)
                result.batches += 1
            report()

        def report() -> None:
            if progress and todo:
                progress(100.0 * finished / len(todo), f"AI 語意校正中（已完成 {finished}/{len(todo)} 批）")

        report()
        run_batches(todo, work, on_done, workers, tick=report)

        for n, batch in enumerate(batches, start=1):  # 依批次順序整理結果（與一批一批送相同）
            items = replies.get(n)
            if items is None:
                result.notes.append(f"第 {n} 批 AI 回應無法使用，已略過")
                continue
            ids = {_sid(idx): idx for idx, _ in batch}
            sent = dict(batch)  # 片段位置 → 送出的文字
            for item in items:
                hit = ids.get(item.id)
                if hit is None:
                    continue
                corrected = item.text.strip()
                problem = acceptable_fix(sent[hit], corrected)
                if problem:
                    if problem != "沒有修改":
                        result.rejected += 1
                        log.info("語意校正建議未通過驗證（%s）", problem)
                    continue
                ai_text[hit] = (corrected, item.reason.strip())
    for idx, _stamp, _spk, text in lines:
        final = ai_text[idx][0] if idx in ai_text else rule_text[idx]
        if final == text:
            continue
        reasons = []
        if idx in rule_reason:
            reasons.append("詞庫：" + "、".join(rule_reason[idx]))
        if idx in ai_text and ai_text[idx][1]:
            reasons.append(ai_text[idx][1])
        source = "AI" if idx in ai_text else "詞庫"
        if idx in ai_text and idx in rule_reason:
            source = "詞庫＋AI"
        result.fixes.append(TextFix(idx, text, final, "；".join(reasons), source))
    return result


def suggest_roles(
    lines: list[tuple[int, str, str, str]], info: MeetingInfo, speakers: list[str], named: set[str],
    llm: LLMClient, max_chars: int = 40000, checkpoint_file: Path | None = None, result: Suggestions | None = None,
) -> Suggestions:
    """講者角色與合併建議。lines 的講者欄是講者代號；named＝使用者已命名的講者（不再建議名稱，但仍可建議合併）。"""
    result = result or Suggestions()
    # 已命名：使用者用「講者命名」改過的，以及代號本身已經是名稱的（例：AI 校正逐列套用的「主席」）
    named = set(named) | {s for s in speakers if not GENERIC_SPEAKER.match(s)}
    targets = [s for s in speakers if s not in named]
    if not targets and len(speakers) < 2:
        return result
    per_speaker: dict[str, int] = {}
    chosen: list[tuple[int, str, str, str]] = []
    total = 0
    for line in lines:  # 依時間順序取樣；每位講者至少保留前 10 段
        spk = line[2]
        long = total + len(line[3]) > max_chars
        if long and per_speaker.get(spk, 0) >= 10:
            continue
        chosen.append(line)
        per_speaker[spk] = per_speaker.get(spk, 0) + 1
        total += len(line[3])
    text = "\n".join(f"{_sid(i)} [{stamp}] {spk}：{t}" for i, stamp, spk, t in chosen)
    user = (meeting_context(info, speakers) + "\n\n請推測這些講者的身分：" + ("、".join(targets) or "（都已命名，不用推測）")
            + "\n並檢查有沒有同一人被拆成兩個講者代號（merges）。\n\n逐字稿：\n" + text)
    model = llm.model_for(TASK)
    saved = _load(checkpoint_file)
    key = _key(PROMPT_VERSION, model, "roles", user)
    reply = _parse(RoleReply, saved[key]) if key in saved else None
    if reply is not None:
        result.reused += 1
    else:
        data = llm.complete_json(ROLE_PROMPT, user, ROLE_SCHEMA, task=TASK)
        reply = _parse(RoleReply, data)
        if reply is None:
            raise LLMError("講者角色的回傳格式與要求不符")
        saved[key] = data
        _save(checkpoint_file, saved)
        result.batches += 1
    result.ai_used = True
    valid_ids = {_sid(i): i for i, *_ in lines}
    for role in reply.speakers:
        spk, name = role.speaker.strip(), role.name.strip()
        if spk not in targets or not name or name == spk or "無法判斷" in name:
            continue
        evidence = [valid_ids[e] for e in role.evidence if e in valid_ids][:3]
        confidence = _confidence(role.confidence) if evidence else "低"
        result.roles.append(RoleSuggestion(spk, name, confidence, evidence, role.reason.strip()))
    seen: set[str] = set()
    for merge in reply.merges:
        source, target = merge.source.strip(), merge.target.strip()
        if source not in speakers or target not in speakers or source == target or source in seen:
            continue
        seen.add(source)
        evidence = [valid_ids[e] for e in merge.evidence if e in valid_ids][:3]
        confidence = _confidence(merge.confidence) if evidence else "低"
        result.merges.append(SpeakerMerge(source, target, confidence, evidence, merge.reason.strip()))
    return result


def suggest_reassignments(
    lines: list[tuple[int, str, str, str]], info: MeetingInfo, speakers: list[str], names: dict[str, str],
    llm: LLMClient, max_chars: int = 12000, progress: ProgressFn | None = None,
    checkpoint_file: Path | None = None, result: Suggestions | None = None, workers: int = 1,
) -> Suggestions:
    """逐段檢查講者：標錯講者（建議改成已存在的講者）與可能混了兩個人的片段。lines 的講者欄是講者代號。

    workers：同時送出的段數（``[llm] concurrency``）；結果依段落順序處理，與一段一段送相同。
    """
    result = result or Suggestions()
    if len(speakers) < 2:
        return result
    current = {i: spk for i, _s, spk, _t in lines}
    roster = "、".join(f"{s}（{names[s]}）" if names.get(s) and names[s] != s else s for s in speakers)
    context = meeting_context(info, speakers) + "\n講者代號與目前的名稱：" + roster
    model = llm.model_for(TASK)
    saved = _load(checkpoint_file)
    windows = _batches([(i, f"{_sid(i)} [{stamp}] {spk}：{text}") for i, stamp, spk, text in lines], max_chars)
    replies: dict[int, CheckReply | None] = {}  # 段落編號 → AI 回應（None＝無法使用）
    todo: list[tuple[int, str, str]] = []  # (段落編號, 暫存鍵, 送出的內容)
    for n, window in enumerate(windows, start=1):
        prev = windows[n - 2] if n > 1 else []  # 前文＝上一段送出的原文
        head = [t for _, t in prev[-5:]]
        body = [t for _, t in window]
        key = _key(PROMPT_VERSION, model, "check", context, head, body)
        cached = _parse(CheckReply, saved[key]) if key in saved else None
        if cached is not None:
            replies[n] = cached
            result.reused += 1
            continue
        user = (context + "\n\n" + ("前文（只供參考）：\n" + "\n".join(head) + "\n\n" if head else "")
                + "請檢查的片段：\n" + "\n".join(body))
        todo.append((n, key, user))

    def work(job: tuple[int, str, str]) -> JsonObject | None:
        """在背景執行緒呼叫 AI；回應無法使用回傳 None，無法重試的錯誤往上丟。"""
        _, _, user = job
        try:
            data = llm.complete_json(CHECK_PROMPT, user, CHECK_SCHEMA, task=TASK)
            if _parse(CheckReply, data) is None:
                raise LLMError("講者檢查的回傳格式與要求不符")
            return data
        except LLMError as exc:
            if exc.fatal:
                raise
            return None

    finished = 0

    def on_done(i: int, data: JsonObject | None) -> None:
        """在呼叫端的執行緒：存檔（每完成一段就存檔）並回報進度。"""
        nonlocal finished
        finished += 1
        n, key, _user = todo[i]
        reply = _parse(CheckReply, data) if data is not None else None
        replies[n] = reply
        if data is not None and reply is not None:
            saved[key] = data
            _save(checkpoint_file, saved)
            result.batches += 1
        report()

    def report() -> None:
        if progress and todo:
            progress(100.0 * finished / len(todo), f"AI 講者檢查中（已完成 {finished}/{len(todo)} 段）")

    report()
    run_batches(todo, work, on_done, workers, tick=report)

    for n, window in enumerate(windows, start=1):  # 依段落順序整理結果
        reply = replies.get(n)
        if reply is None:
            result.notes.append(f"講者檢查第 {n} 段的 AI 回應無法使用，已略過")
            continue
        ids = {_sid(i): i for i, _ in window}
        for move in reply.reassign:
            idx = ids.get(move.id)
            target = move.speaker.strip()
            if idx is None or target not in speakers or target == current[idx]:
                continue
            result.reassigns.append(SegmentReassign(idx, current[idx], target, _confidence(move.confidence),
                                                    move.reason.strip()))
        for mixed in reply.mixed:
            idx = ids.get(mixed.id)
            if idx is not None:
                result.mixed.append(MixedSegment(idx, mixed.reason.strip()))
    return result


def apply_speaker_changes(doc: TranscriptDocument, merges: list[SpeakerMerge], reassigns: list[SegmentReassign]) -> tuple[int, int]:
    """套用勾選的講者檢查建議，回傳（合併的講者數, 改講者的片段數）。

    先改片段的講者，再合併講者；片段的講者已經和建議時不同（之後手動改過）時略過。
    """
    moved = 0
    for r in reassigns:
        if 0 <= r.index < len(doc.segments) and doc.segments[r.index].speaker == r.current:
            doc.segments[r.index] = doc.segments[r.index].model_copy(
                update={"speaker": r.suggested, "speaker_uncertain": False})
            moved += 1
    merged = 0
    for m in merges:
        speakers = doc.speakers()
        if m.source in speakers and m.target in speakers and doc.merge_speaker(m.source, m.target):
            merged += 1
    if moved or merged:
        doc.edited = True
    return merged, moved


def apply_suggestions(doc: TranscriptDocument, fixes: list[TextFix], roles: list[RoleSuggestion]) -> tuple[int, int]:
    """把使用者勾選的建議套用到文件，回傳（套用的文字校正數, 套用的講者命名數）。

    片段文字已經和建議時不同（例如之後又手動修改過）的建議會略過，避免蓋掉使用者的修改。
    """
    applied = 0
    for fix in fixes:
        if 0 <= fix.index < len(doc.segments) and doc.segments[fix.index].text == fix.original:
            doc.segments[fix.index] = doc.segments[fix.index].model_copy(update={"text": fix.corrected})
            applied += 1
    named = 0
    for role in roles:
        if role.speaker in doc.speakers() and role.name.strip():
            doc.rename_speaker(role.speaker, role.name)
            named += 1
    if applied or named:
        doc.edited = True
    return applied, named
