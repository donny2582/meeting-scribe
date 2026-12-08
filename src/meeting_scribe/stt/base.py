r"""STT 引擎介面（SPEC 5.1）。

執行方式：不能單獨執行（只提供函式／類別給其他程式匯入使用）。
    使用本檔的程式：cli.py、diagnostics.py、llm/openai_llm.py、stt/__init__.py 等 9 個檔案
    測試：很多測試檔都會用到（6 個），請執行全部測試：.\.venv\Scripts\python.exe -m pytest
"""

from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from pathlib import Path
from typing import Generic, TypeVar

import httpx
from pydantic import BaseModel, Field

from meeting_scribe.config_types import AppConfig, SttConfig, SttEngineCommon
from meeting_scribe.json_types import JsonObject
from meeting_scribe.models import RawSegment, SttResult

log = logging.getLogger(__name__)

#: 進度回呼：(百分比 0–100, 狀態文字)
ProgressCallback = Callable[[float, str], None]

RETRY_STATUS = {408, 429, 500, 502, 503, 504}

#: 各引擎自己的設定型別（例如 Azure 引擎是 AzureConfig）；相當於 Rust trait 的關聯型別
C_co = TypeVar("C_co", bound=SttEngineCommon, covariant=True)

#: 辨識單一檔案：回傳（段內相對時間的片段, 原始回應 JSON）
TranscribeFile = Callable[[Path], tuple[list[RawSegment], JsonObject]]


class ChunkCheckpoint(BaseModel):
    """分段轉錄時每一段的暫存（``chunks/chunk_000.json``）。"""

    start: float
    end: float
    raw: JsonObject = Field(default_factory=dict)
    segments: list[RawSegment]


class SttError(Exception):
    """語音轉文字失敗（金鑰無效、額度不足、網路錯誤等）。"""


def _noop_progress(_pct: float, _msg: str) -> None:
    """不做任何事的進度回呼（呼叫端沒有給 progress 時使用）。"""
    return


class SttEngine(ABC, Generic[C_co]):
    """所有 STT 引擎共同實作的介面；C_co 是該引擎的設定型別（``[stt.<引擎>]`` 區段）。"""

    name: str = ""
    display_name: str = ""

    def __init__(self, cfg: AppConfig, ffmpeg: Path) -> None:
        self.cfg = cfg
        self.engine_cfg: C_co = self._section(cfg.get("stt", {}))
        self.ffmpeg = ffmpeg

    @abstractmethod
    def _section(self, stt: SttConfig) -> C_co:
        """從 ``[stt]`` 取出這個引擎自己的設定區段。"""

    @abstractmethod
    def version(self) -> str:
        """引擎名稱與版本（寫入逐字稿表頭與評估報告）。"""

    @abstractmethod
    def transcribe(
        self,
        audio_path: Path,
        locales: list[str],
        phrases: list[str],
        num_speakers: int | None = None,
        progress: ProgressCallback | None = None,
        work_dir: Path | None = None,
    ) -> SttResult:
        """把音訊轉成片段清單。

        Args:
            audio_path: 已前處理的音訊檔。
            locales: 候選語言地區設定，例：["zh-TW", "en-US"]。
            phrases: 提示詞彙清單（由詞庫產生）。
            num_speakers: 預估講者人數，None 表示自動。
            progress: 進度回呼函式。
            work_dir: 暫存切段檔案的資料夾。
        """

    def price_per_hour(self) -> float:
        """設定中的單價（美元／音訊小時）。"""
        common: SttEngineCommon = self.engine_cfg  # 透過共同欄位的型別讀取
        return float(common.get("price_per_hour", 0.0) or 0.0)

    def _http_timeout(self) -> float:
        """上傳／轉錄請求的逾時秒數（``[stt] http_timeout_sec``）。"""
        return float(self.cfg.get("stt", {}).get("http_timeout_sec", 3600))

    def _retries(self) -> int:
        """網路錯誤的重試次數（``[stt] retries``）。"""
        return int(self.cfg.get("stt", {}).get("retries", 3))

    @staticmethod
    def _progress(progress: ProgressCallback | None) -> ProgressCallback:
        """沒有給 progress 時換成不做事的回呼，之後就不必一直檢查 None。"""
        return progress or _noop_progress

    def _run_chunked(
        self,
        audio_path: Path,
        duration: float,
        chunk_sec: float,
        overlap_sec: float,
        work_dir: Path,
        suffix: str,
        transcribe_file: TranscribeFile,
        progress: ProgressCallback,
        bitrate: str | None = None,
        force_export: bool = False,
        checkpoint_dir: Path | None = None,
    ) -> tuple[list[RawSegment], list[JsonObject]]:
        """切段（必要時）→ 逐段辨識 → 跨段串接講者。

        Args:
            transcribe_file: 辨識單一檔案，回傳（段內相對時間的片段, 原始回應）。
            force_export: 只有一段時也重新匯出（例如轉成較小的 mp3）。
            checkpoint_dir: 每完成一段就存到 ``checkpoint_dir\\chunks``；中斷（例如餘額不足）後再執行時，
                已完成的段落直接沿用，從下一段繼續，不會重複計費。
        """
        from meeting_scribe import checkpoint
        from meeting_scribe.audio.preprocess import export_chunk
        from meeting_scribe.stt.chunk_merge import ChunkSpan, merge_chunk_results, plan_chunks

        spans = plan_chunks(duration, chunk_sec, overlap_sec)
        results: list[tuple[ChunkSpan, list[RawSegment]]] = []
        raws: list[JsonObject] = []
        for span in spans:
            saved_path = checkpoint_dir / "chunks" / f"chunk_{span.index:03d}.json" if checkpoint_dir else None
            saved = checkpoint.read_as(saved_path, ChunkCheckpoint) if saved_path else None
            if saved and abs(saved.start - span.start) < 0.01 and abs(saved.end - span.end) < 0.01:
                segs = saved.segments
                results.append((span, segs))
                raws.append({"chunk": span.index, "offset": span.start, "response": saved.raw})
                progress(100.0 * (span.index + 1) / len(spans),
                         f"沿用已完成的第 {span.index + 1}/{len(spans)} 段（不重複計費）")
                continue
            progress(100.0 * span.index / len(spans), f"語音轉文字中（第 {span.index + 1}/{len(spans)} 段）")
            if len(spans) == 1 and not force_export:
                path = audio_path
            else:
                path = export_chunk(
                    audio_path, work_dir / f"chunk_{span.index:03d}{suffix}", self.ffmpeg,
                    span.start, span.duration, bitrate,
                )
            try:
                segs, raw = transcribe_file(path)
            except SttError as exc:
                if len(spans) > 1 and span.index > 0 and checkpoint_dir:
                    raise SttError(f"{exc}（已完成並保存 {span.index}/{len(spans)} 段；補足餘額後再按「開始轉錄」，"
                                   f"會從第 {span.index + 1} 段繼續，已完成的部分不會重複計費）") from exc
                raise
            if saved_path:
                done = ChunkCheckpoint(start=span.start, end=span.end, raw=raw, segments=segs)
                checkpoint.write_json(saved_path, done)
            results.append((span, segs))
            raws.append({"chunk": span.index, "offset": span.start, "response": raw})
            log.info("%s 第 %d/%d 段完成，%d 個片段", self.name, span.index + 1, len(spans), len(segs))
        progress(100.0, "語音轉文字完成")
        if len(spans) == 1:
            return results[0][1], raws
        return merge_chunk_results(results), raws


def renumber_speakers(segments: list[RawSegment]) -> list[RawSegment]:
    """依第一次發言的順序把講者代號重新編號為「講者1、講者2…」，並依時間排序。"""
    ordered = sorted(segments, key=lambda s: (s.start, s.end))
    mapping: dict[str, str] = {}
    out: list[RawSegment] = []
    for seg in ordered:
        if seg.speaker not in mapping:
            mapping[seg.speaker] = f"講者{len(mapping) + 1}"
        out.append(seg.model_copy(update={"speaker": mapping[seg.speaker]}))
    return out


def request_with_retry(
    send: Callable[[], httpx.Response], retries: int = 3, base_delay: float = 2.0, what: str = "API"
) -> httpx.Response:
    """以指數退避重試（SPEC 10：網路錯誤重試 3 次）。send 每次都要重新開檔送出。"""
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        t0 = time.perf_counter()
        try:
            resp = send()
        except httpx.TransportError as exc:
            last_error = exc
            log.warning("%s 網路錯誤（第 %d 次）：%s", what, attempt + 1, type(exc).__name__)
        else:
            log.debug("%s：HTTP %d、%.1f 秒（第 %d 次）", what, resp.status_code, time.perf_counter() - t0, attempt + 1)
            if resp.status_code not in RETRY_STATUS:
                return resp
            last_error = SttError(f"HTTP {resp.status_code}")
            log.warning("%s 回應 HTTP %d（第 %d 次）", what, resp.status_code, attempt + 1)
            if attempt == retries:
                return resp
        if attempt < retries:
            time.sleep(base_delay * (2**attempt))
    raise SttError(f"{what} 連線失敗，已重試 {retries} 次：{last_error}")


def raise_for_status(resp: httpx.Response, what: str) -> None:
    """把常見的 HTTP 錯誤轉成明確的中文訊息。"""
    if resp.status_code < 400:
        return
    detail = resp.text[:500]
    if resp.status_code in (401, 403):
        raise SttError(f"{what} 金鑰無效或沒有權限（HTTP {resp.status_code}）：{detail}")
    if resp.status_code == 429:
        raise SttError(f"{what} 請求過多或額度不足（HTTP 429）：{detail}")
    if resp.status_code == 413:
        raise SttError(f"{what} 檔案太大（HTTP 413），請調低設定中的 max_file_mb 或 chunk_sec")
    raise SttError(f"{what} 回應錯誤（HTTP {resp.status_code}）：{detail}")
