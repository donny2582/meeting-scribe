r"""摘要的 JSON Schema（給 LLM 結構化輸出用）。

執行方式：不能單獨執行（只提供函式／類別給其他程式匯入使用）。
    使用本檔的程式：summarize/summarizer.py
    測試：.\.venv\Scripts\python.exe -m pytest tests\test_summary.py

為了同時相容 Anthropic 與 OpenAI 的嚴格模式，巢狀結構直接展開成固定層數（最多 3 層），
不使用遞迴 $ref；每個物件都列出全部欄位為必填、不允許額外欄位。
"""

from __future__ import annotations

from meeting_scribe.json_types import JsonObject

ROLES = ["一般敘述", "提問", "回答", "單位意見", "主席裁示"]


def _obj(props: JsonObject) -> JsonObject:
    """物件型別：全部欄位必填、不允許額外欄位（嚴格模式的要求）。"""
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


_STR: JsonObject = {"type": "string"}
_IDS: JsonObject = {"type": "array", "items": {"type": "string"}, "description": "依據的逐字稿片段編號，例如 S0012"}


def _item(depth: int) -> JsonObject:
    """結論的一個項目（可有子項目，最多 3 層）。"""
    props: JsonObject = {
        "role": {"type": "string", "enum": [*ROLES]},
        "speaker": _STR,
        "text": _STR,
        "evidence": _IDS,
    }
    if depth < 3:
        props["children"] = {"type": "array", "items": _item(depth + 1)}
    return _obj(props)


def _node(depth: int) -> JsonObject:
    """心智圖的一個節點（最多 3 層）。"""
    props: JsonObject = {"text": _STR}
    if depth < 3:
        props["children"] = {"type": "array", "items": _node(depth + 1)}
    return _obj(props)


def summary_schema() -> JsonObject:
    """完整摘要的 JSON Schema。"""
    return _obj({
        "meeting_type": {"type": "string", "enum": ["topic", "qa", "agenda"]},
        "discussion_items": {"type": "array", "items": _obj({
            "title": _STR,
            "children": {"type": "array", "items": _STR},
            "evidence": _IDS,
        })},
        "conclusions": {"type": "array", "items": _obj({
            "title": _STR,
            "items": {"type": "array", "items": _item(1)},
        })},
        "action_items": {"type": "array", "items": _obj({
            "task": _STR, "owner": _STR, "due": _STR, "evidence": _IDS,
        })},
        "mindmap": _obj({"text": _STR, "children": {"type": "array", "items": _node(1)}}),
        "warnings": {"type": "array", "items": _STR},
    })
