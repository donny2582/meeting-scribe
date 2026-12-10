r"""AI 批次同時送出：把彼此獨立的批次交給幾個背景執行緒同時呼叫 AI，縮短等待時間。

執行方式：不能單獨執行（只提供函式／類別給其他程式匯入使用）。
    使用本檔的程式：postprocess/localize.py、postprocess/filler.py、postprocess/semantic.py、tasks.py
    測試：.\.venv\Scripts\python.exe -m pytest tests\test_parallel.py

原本一批送出、等回應、再送下一批；13 批要依序等 13 次。同時送 4 批時，總時間約為原本的 1/4，
送出的內容與費用不變。同時送出的數量由設定 ``[llm] concurrency`` 控制（1＝一批一批送）。

設計重點：

- AI 呼叫（``work``）在背景執行緒進行；**存檔與統計（``on_done``）一律在呼叫端的執行緒**，
  所以暫存檔不會被兩批同時寫入。
- 發生無法重試的錯誤（金鑰、額度）或使用者取消時：還沒送出的批次不再送；**已經送出的批次
  等它回來並存檔**（已經付費，不能丟掉），然後才把錯誤往上丟。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    from meeting_scribe.config_types import AppConfig

T = TypeVar("T")
R = TypeVar("R")

DEFAULT_CONCURRENCY = 4
MAX_CONCURRENCY = 8


def llm_workers(cfg: AppConfig) -> int:
    """同時送出的批數（``[llm] concurrency``，限制在 1～8）。"""
    value = cfg.get("llm", {}).get("concurrency", DEFAULT_CONCURRENCY)
    return max(1, min(MAX_CONCURRENCY, int(value)))


def run_batches(
    jobs: Sequence[T],
    work: Callable[[T], R],
    on_done: Callable[[int, R], None],
    workers: int,
    tick: Callable[[], None] | None = None,
) -> None:
    """同時執行 work(jobs[i])，每完成一批就在本執行緒呼叫 on_done(i, 結果)。

    - workers≤1 或只有一批時，依序執行（與原本完全相同）。
    - tick：等候期間約每 0.5 秒呼叫一次，可在裡面檢查取消（丟出例外即停止）。
    - 完成的順序不一定照 jobs 的順序；需要照順序處理的話，由 on_done 依 i 存起來最後再處理。
    - work 丟出例外時：停止送出剩下的批次，等已送出的批次完成並交給 on_done 後，再丟出該例外。
    """
    if workers <= 1 or len(jobs) <= 1:
        for i, job in enumerate(jobs):
            if tick:
                tick()
            on_done(i, work(job))
        return

    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="AI 批次")
    index: dict[Future[R], int] = {pool.submit(work, job): i for i, job in enumerate(jobs)}
    pending: set[Future[R]] = set(index)
    try:
        while pending:
            done, pending = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
            error: BaseException | None = None
            for future in sorted(done, key=index.__getitem__):
                exc = future.exception()
                if exc is not None:
                    error = error or exc
                else:
                    on_done(index[future], future.result())
            if error is not None:
                raise error
            if tick:
                tick()
    except BaseException:
        _drain(pending, index, on_done)
        raise
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _drain(pending: set[Future[R]], index: dict[Future[R], int], on_done: Callable[[int, R], None]) -> None:
    """停止時：取消還沒開始的批次；已經在呼叫 AI 的批次等它完成並存檔（已經付費）。"""
    for future in pending:
        future.cancel()
    for future in sorted(pending, key=index.__getitem__):
        if future.cancelled():
            continue
        try:
            result = future.result()
        except Exception:  # noqa: BLE001, S112 - 停止途中其他批次的錯誤不再處理，以第一個錯誤為準
            continue
        try:
            on_done(index[future], result)
        except Exception:  # noqa: BLE001, S112 - 存檔失敗不蓋過原本的錯誤
            continue
