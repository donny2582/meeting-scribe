r"""贅字刪除（SPEC 6.4）——只刪不改。

執行方式：不能單獨執行（只提供函式／類別給其他程式匯入使用）。
    使用本檔的程式：benchmark.py、tasks.py
    測試：.\.venv\Scripts\python.exe -m pytest tests\test_filler.py

1. 規則層：依各語言的贅字清單刪除，並把重複的「對對對」縮成「對」。
   「那個」「就是說」這類也是正常用詞的贅字，只在後面接標點或停頓時才刪（避免把「那個方案」刪成「方案」）。
2. AI 層（clean_segments）：請 LLM 刪除口語贅詞與不必要的重複，嚴禁改寫、增加或調換文字。
3. 驗證：AI 的結果（忽略標點）必須是原文的子序列，否則改用規則層結果並記錄。
   每一批完成就存檔，中斷後再執行只補做剩下的批次。
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

from meeting_scribe.json_types import JsonObject, as_list, as_object, as_str

if TYPE_CHECKING:
    from meeting_scribe.llm.base import LLMClient

log = logging.getLogger(__name__)

_PUNCT_RUN = re.compile(r"([，。、！？,.!?；;：:])(?:\s*[，。、,；;])+")
_LEADING_PUNCT = re.compile(r"^[\s，。、,.；;：:！？!?]+")
_SPACES = re.compile(r"[ \t　]{2,}")


def _is_latin(word: str) -> bool:
    return all(ch.isascii() for ch in word)


def strip_punct(text: str) -> str:
    """移除標點符號與空白（供比對使用）。"""
    return "".join(
        ch for ch in text if not ch.isspace() and not unicodedata.category(ch).startswith(("P", "Z"))
    )


def remove_fillers_rule(text: str, fillers: Iterable[str], repeat_collapse: Iterable[str] = ()) -> str:
    """規則層贅字刪除。

    Args:
        text: 校正後的文字。
        fillers: 贅字清單（最長的優先比對）。
        repeat_collapse: 連續重複時縮成一個的詞，例如「對」。
    """
    result = text
    for word in repeat_collapse:
        if not word:
            continue
        sep = r"[\s，,、]*"
        flags = re.IGNORECASE if _is_latin(word) else 0
        pattern = re.compile(rf"(?:{re.escape(word)}{sep}){{1,}}{re.escape(word)}", flags)
        result = pattern.sub(word, result)
    for word in sorted({w for w in fillers if w}, key=len, reverse=True):
        if _is_latin(word):
            result = re.sub(rf"\b{re.escape(word)}\b[,]?\s*", "", result, flags=re.IGNORECASE)
        elif len(word) >= 2:  # 也是正常用詞（那個、就是說）：只刪後面接停頓或句尾的
            result = re.sub(rf"{re.escape(word)}(?=[\s，,、。！？!?；;…]|$)", "", result)
        else:
            result = result.replace(word, "")
    result = _PUNCT_RUN.sub(r"\1", result)
    result = _LEADING_PUNCT.sub("", result)
    result = _SPACES.sub(" ", result)
    return result.strip()


def is_subsequence(clean: str, source: str) -> bool:
    """檢查 clean（忽略標點與空白）是否為 source 的子序列。"""
    it = iter(strip_punct(source).lower())
    return all(ch in it for ch in strip_punct(clean).lower())


# ---- AI 層 ----
SCHEMA: JsonObject = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "string"}, "text": {"type": "string"}},
        "required": ["id", "text"], "additionalProperties": False,
    }}},
    "required": ["items"], "additionalProperties": False,
}

SYSTEM_PROMPT = """你是會議逐字稿的校對員，工作是「刪除贅字」，讓逐字稿好讀，但不能改變任何內容。

可以刪除：
- 口語贅詞：呃、嗯、啊、欸、喔（當語助詞時）、那個（當停頓時）、就是說、然後然後、對對對（保留一個「對」）等。
- 不必要的重複：說話時的重複與結巴，例如「我我我們」→「我們」、「這個這個方案」→「這個方案」、「再再大家」→「再大家」。
- 外語片段的贅詞：英文 uh、um、you know；日文 えーと、あの；韓文 음、어 等。

嚴格禁止：
- 改寫、換字、補字、調換順序；也不要修正錯字或辨識錯誤（之後由人工校對）。
- 刪除有意義的內容，例如「那個方案」的「那個」、肯定回答的「對」、數字、人名、單位名稱。
- 摘要或合併片段。

可以調整標點符號（例如刪掉多餘的逗號），讓句子更容易閱讀。
整段都是贅詞（例如只有「嗯。」）時，回傳空字串。每個 id 都要原樣回傳一次，順序不變。只輸出指定格式的 JSON。"""

ProgressFn = Callable[[float, str], None]


@dataclass
class CleanReport:
    """刪除贅字的統計（顯示在執行紀錄）。"""

    segments: int = 0
    rule_changed: int = 0
    ai_batches: int = 0
    reused_batches: int = 0
    ai_rejected: int = 0
    dropped: int = 0
    ai_used: bool = False
    ai_error: str = ""
    kept_indices: list[int] = field(default_factory=list)


def _batches(items: list[tuple[str, str]], max_chars: int) -> list[list[tuple[str, str]]]:
    out: list[list[tuple[str, str]]] = []
    cur: list[tuple[str, str]] = []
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


class FillerSaved(TypedDict):
    """暫存檔 _work/filler.json 的一項：原文與 AI 結果（None＝AI 沒有回傳這段，用規則層）。"""

    src: str
    out: str | None


def _read_saved(checkpoint_file: Path | None) -> dict[str, FillerSaved]:
    """讀取刪贅字的暫存；沒有、損毀或格式不符時回傳空的。"""
    from meeting_scribe import checkpoint

    if checkpoint_file is None:
        return {}
    return checkpoint.read_as(checkpoint_file, dict[str, FillerSaved]) or {}


def _accept(ai_text: str, source: str) -> bool:
    """AI 結果驗證：只能刪字（子序列），長段落不可一次刪掉大半（避免被當成贅字整段刪除）。"""
    if not is_subsequence(ai_text, source):
        return False
    src, out = strip_punct(source), strip_punct(ai_text)
    return not (len(src) >= 20 and len(out) < len(src) * 0.4)


def clean_texts(
    texts: list[tuple[str, str]],
    rule: Callable[[str, str], str],
    llm: LLMClient | None = None,
    max_chars: int = 3000,
    progress: ProgressFn | None = None,
    checkpoint_file: Path | None = None,
    workers: int = 1,
) -> tuple[dict[str, str], CleanReport]:
    """刪除贅字。texts＝[(編號, 文字)]；rule(編號, 文字) 為規則層。回傳（編號 → 清理後文字, 統計）。

    有 llm 時：規則層結果作為備案，AI 層結果通過驗證才採用；每批存檔，可續跑。
    AI 發生無法重試的錯誤（金鑰、額度）時停止呼叫 AI，其餘段落使用規則層結果。
    workers：同時送出的批數（``[llm] concurrency``）；1＝一批一批送。
    """
    from meeting_scribe import checkpoint
    from meeting_scribe.llm.base import LLMError
    from meeting_scribe.llm.parallel import run_batches

    report = CleanReport(segments=len(texts))
    rule_out = {sid: rule(sid, text) for sid, text in texts}
    report.rule_changed = sum(1 for sid, text in texts if rule_out[sid] != text)
    result = dict(rule_out)
    if llm is None:
        return _finish(result, report)

    report.ai_used = True
    saved = _read_saved(checkpoint_file)
    batches = _batches([(sid, text) for sid, text in texts if strip_punct(text)], max_chars)
    todo: list[tuple[int, list[tuple[str, str]]]] = []  # (批次編號, 片段)：需要呼叫 AI 的批次
    # 用原文對照暫存（不用編號）：刪除或合併列之後編號會位移，原文沒變的段落仍沿用，不重複計費
    by_src = {item["src"]: item["out"] for item in saved.values()}
    for n, batch in enumerate(batches, start=1):
        if all(text in by_src for _, text in batch):
            for sid, text in batch:
                out = by_src[text]  # None＝AI 沒有回傳這段 → 用規則層
                result[sid] = out if out is not None and _accept(out, text) else rule_out[sid]
            report.reused_batches += 1
        else:
            todo.append((n, batch))

    def work(job: tuple[int, list[tuple[str, str]]]) -> dict[str, str] | None:
        """在背景執行緒呼叫 AI；可重試的錯誤回傳 None（這一批用規則層），無法重試的錯誤往上丟。"""
        n, batch = job
        user = "請刪除以下片段的贅字：\n" + json.dumps(
            {"items": [{"id": sid, "text": text} for sid, text in batch]}, ensure_ascii=False)
        try:
            data = llm.complete_json(SYSTEM_PROMPT, user, SCHEMA, task="filler")
        except LLMError as exc:
            if exc.fatal:
                raise
            log.warning("刪除贅字第 %d 批失敗，使用規則層：%s", n, exc)
            return None
        got: dict[str, str] = {}  # 逐項寬鬆讀取：格式不對的項目當作沒回傳
        for item in as_list(data.get("items")):
            obj = as_object(item)
            if "id" in obj:
                got[as_str(obj["id"])] = as_str(obj.get("text")).strip()
        return got

    finished = 0

    def on_done(i: int, got: dict[str, str] | None) -> None:
        """在呼叫端的執行緒：驗證、套用、存檔（每完成一批就存檔，中斷也不會遺失）。"""
        nonlocal finished
        finished += 1
        if got is not None:
            for sid, text in todo[i][1]:
                out = got.get(sid)
                if out is not None and _accept(out, text):
                    result[sid] = out
                else:
                    report.ai_rejected += 1  # 沒回傳或改寫了內容 → 用規則層
                saved[sid] = {"src": text, "out": out}  # 沒回傳的也記下，這一批下次直接沿用，不重複計費
            report.ai_batches += 1
            if checkpoint_file:
                checkpoint.write_json(checkpoint_file, saved)
        _report()

    def _report() -> None:
        if progress and todo:
            progress(100.0 * finished / len(todo), f"AI 刪除贅字中（已完成 {finished}/{len(todo)} 批）")

    _report()
    try:
        run_batches(todo, work, on_done, workers, tick=_report)
    except LLMError as exc:
        if not exc.fatal:
            raise
        report.ai_error = str(exc)
        log.warning("刪除贅字的 AI 呼叫停止，其餘段落使用規則層：%s", exc)
    return _finish(result, report)


def _finish(result: dict[str, str], report: CleanReport) -> tuple[dict[str, str], CleanReport]:
    report.dropped = sum(1 for v in result.values() if not strip_punct(v))
    log.info("刪除贅字：%d 段、規則層改動 %d 段、AI %d 批（沿用 %d 批）、AI 結果未通過驗證 %d 段、整段刪除 %d 段",
             report.segments, report.rule_changed, report.ai_batches, report.reused_batches,
             report.ai_rejected, report.dropped)
    return result, report
