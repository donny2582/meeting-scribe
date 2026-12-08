r"""LLM 介面（SPEC 7.5）：文字整理處理用的服務都實作同一個介面。

執行方式：不能單獨執行（只提供函式／類別給其他程式匯入使用）。
    使用本檔的程式：diagnostics.py、gui/document_page.py、llm/__init__.py、llm/anthropic_llm.py 等 9 個檔案
    測試：很多測試檔都會用到（7 個），請執行全部測試：.\.venv\Scripts\python.exe -m pytest

每項工作（臺灣在地化、刪除贅字、外語翻譯、整理討論事項／結論／待辦）可以用不同模型，
模型名稱與推理強度由設定檔 ``[llm.<服務>.models]``、``[llm.<服務>.effort]`` 指定，不寫死在程式中。
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from meeting_scribe.json_types import JsonObject


class LLMError(Exception):
    """LLM 呼叫失敗（金鑰無效、額度不足、回應格式錯誤、被拒絕等）。

    fatal=True 表示重試也沒用（金鑰無效、額度不足、模型不存在、網路中斷），應立即停止。
    """

    def __init__(self, message: str, fatal: bool = False) -> None:
        super().__init__(message)
        self.fatal = fatal


class LLMClient(ABC):
    """LLM 用戶端介面。"""

    name: str = ""

    def __init__(self) -> None:
        self.models: dict[str, str] = {}
        self.efforts: dict[str, str] = {}

    def model_for(self, task: str) -> str:
        """某項工作使用的模型名稱。"""
        return self.models.get(task, "")

    @abstractmethod
    def complete_json(self, system: str, user: str, schema: JsonObject, task: str,
                      max_tokens: int = 16000) -> JsonObject:
        """以 task 指定的模型送出一次請求，回傳符合 schema 的 JSON 物件。"""
