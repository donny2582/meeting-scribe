"""JSON 資料的型別：送給 AI 的輸出格式（JSON Schema）、API 請求內容、暫存檔。

執行方式：不能單獨執行（只提供函式／類別給其他程式匯入使用）。
    使用本檔的程式：checkpoint.py、llm/anthropic_llm.py、llm/base.py、llm/openai_llm.py 等 14 個檔案

``JsonValue`` 是「任何合法的 JSON 值」，用遞迴定義：字串、數字、布林、null、陣列、物件
（直接使用 pydantic 的定義，mypy 與 pydantic 模型欄位都認得）。
比 ``Any`` 嚴格——不能把 Path、datetime 之類不是 JSON 的東西放進去。

轉 Rust 時：``JsonValue`` 對應 ``serde_json::Value``，``JsonObject`` 對應
``serde_json::Map<String, Value>``；結構固定的資料則改用 ``#[derive(Deserialize)] struct``。
"""

from __future__ import annotations

from typing import TypeAlias

from pydantic import JsonValue

#: JSON 物件（鍵一定是字串）
JsonObject: TypeAlias = dict[str, JsonValue]

__all__ = ["JsonObject", "JsonValue", "as_float", "as_list", "as_object", "as_str"]


def as_object(value: JsonValue) -> JsonObject:
    """是 JSON 物件就回傳它，否則回傳空物件（讀取外部資料時用，型別不對時當作沒有資料）。"""
    return value if isinstance(value, dict) else {}


def as_list(value: JsonValue) -> list[JsonValue]:
    """是 JSON 陣列就回傳它，否則回傳空陣列。"""
    return value if isinstance(value, list) else []


def as_str(value: JsonValue, default: str = "") -> str:
    """是字串就回傳它，否則回傳預設值。"""
    return value if isinstance(value, str) else default


def as_float(value: JsonValue, default: float = 0.0) -> float:
    """是數字（不含布林）就轉成 float，否則回傳預設值。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return float(value)
