r"""AI 批次同時送出（llm/parallel.py）：速度、存檔在呼叫端執行緒、錯誤與取消時保留已付費的結果，
以及在地化、刪贅字、語意校正同時送出與一批一批送的結果相同（全部用假的 AI，不花費用）。

執行方式：
    只跑本檔的測試：.\.venv\Scripts\python.exe -m pytest tests\test_parallel.py
    只跑其中一個：  .\.venv\Scripts\python.exe -m pytest tests\test_parallel.py -k 測試函式名稱
    執行全部測試：  .\.venv\Scripts\python.exe -m pytest
"""

import json
import re
import threading
import time
from pathlib import Path

import pytest

from meeting_scribe.config import load_config
from meeting_scribe.llm.base import LLMClient, LLMError
from meeting_scribe.llm.parallel import llm_workers, run_batches
from meeting_scribe.models import RawSegment, SttResult
from meeting_scribe.postprocess.filler import clean_texts
from meeting_scribe.postprocess.localize import apply_checkpoint, localize_result
from meeting_scribe.postprocess.semantic import suggest_fixes
from meeting_scribe.transcript_io import MeetingInfo


class Stop(Exception):
    """測試用：模擬使用者按下取消。"""


# ---- run_batches 本身 ----

def test_concurrency_setting_is_clamped() -> None:
    cfg = load_config()
    assert llm_workers(cfg) == 4  # 出廠值
    cfg["llm"]["concurrency"] = 0
    assert llm_workers(cfg) == 1
    cfg["llm"]["concurrency"] = 99
    assert llm_workers(cfg) == 8


def test_batches_run_at_the_same_time_and_save_in_caller_thread() -> None:
    caller = threading.get_ident()
    saved_in: set[int] = set()
    done: dict[int, int] = {}

    def work(x: int) -> int:
        time.sleep(0.3)
        return x * 10

    def on_done(i: int, r: int) -> None:
        saved_in.add(threading.get_ident())
        done[i] = r

    start = time.monotonic()
    run_batches(list(range(8)), work, on_done, workers=4)
    assert time.monotonic() - start < 1.5  # 一批一批送要 2.4 秒
    assert done == {i: i * 10 for i in range(8)}
    assert saved_in == {caller}  # 存檔一律在呼叫端的執行緒，不會兩批同時寫入


def test_one_worker_runs_in_order() -> None:
    order: list[int] = []
    run_batches([3, 1, 2], lambda x: x, lambda i, r: order.append(r), workers=1)
    assert order == [3, 1, 2]


def test_fatal_error_keeps_batches_already_sent() -> None:
    started: list[int] = []
    lock = threading.Lock()

    def work(x: int) -> int:
        with lock:
            started.append(x)
        if x == 0:
            time.sleep(0.1)
            raise LLMError("額度不足", fatal=True)
        time.sleep(0.4)
        return x

    done: dict[int, int] = {}
    with pytest.raises(LLMError, match="額度不足"):
        run_batches(list(range(10)), work, lambda i, r: done.__setitem__(i, r), workers=3)
    # 已經送出的批次（失敗的第 0 批除外）都等它回來並存檔；還沒開始的不再送出
    assert set(done) == set(started) - {0} and {1, 2} <= set(done)
    assert len(started) < 10


def test_cancel_keeps_batches_already_sent() -> None:
    asked = time.monotonic() + 0.2

    def tick() -> None:
        if time.monotonic() > asked:
            raise Stop

    done: dict[int, int] = {}
    started: list[int] = []
    lock = threading.Lock()

    def work(x: int) -> int:
        with lock:
            started.append(x)
        time.sleep(0.5)
        return x

    with pytest.raises(Stop):
        run_batches(list(range(12)), work, lambda i, r: done.__setitem__(i, r), workers=4, tick=tick)
    assert set(done) == set(started)  # 已經送出（已付費）的批次全部存起來
    assert {0, 1, 2, 3} <= set(done) and len(started) < 12  # 取消後不再送出新的批次


# ---- 實際的 AI 步驟 ----

class SlowLLM(LLMClient):
    """假的 AI：每次呼叫等一下（模擬網路），可以同時被多個執行緒呼叫。"""

    name = "fake"

    def __init__(self, reply, delay: float = 0.2, fail_on_call: int | None = None) -> None:  # type: ignore[no-untyped-def]
        super().__init__()
        self.models = {"localize": "m", "filler": "m", "correct": "m"}
        self.reply = reply
        self.delay = delay
        self.fail_on_call = fail_on_call
        self.calls = 0
        self._lock = threading.Lock()

    def complete_json(self, system: str, user: str, schema: dict, task: str, max_tokens: int = 16000) -> dict:
        with self._lock:
            self.calls += 1
            n = self.calls
        time.sleep(self.delay)
        if n == self.fail_on_call:
            raise LLMError("Anthropic 請求過多或額度不足，請稍後再試", fatal=True)
        return self.reply(user)


def _json_reply(fix):  # type: ignore[no-untyped-def]
    def reply(user: str) -> dict:
        items = json.loads(user.split("\n", 1)[1])["items"]
        return {"items": [{"id": i["id"], "text": fix(i["text"])} for i in items]}
    return reply


def _stt(n: int) -> SttResult:
    segs = [RawSegment(start=i, end=i + 1, speaker="講者1", text=f"第{i}個項目討論" * 10, lang="zh") for i in range(n)]
    return SttResult(engine="soniox", engine_version="v", audio_duration=n, elapsed_sec=1, locales=["zh-TW"],
                     segments=segs, needs_zh_tw_localization=True)


def _cfg(workers: int) -> dict:
    cfg = load_config()
    cfg["llm"]["localize_batch_chars"] = 70  # 每批 1 段
    cfg["llm"]["concurrency"] = workers
    return cfg  # type: ignore[return-value]


def test_localize_parallel_is_faster_and_same_result(tmp_path: Path) -> None:
    fix = _json_reply(lambda t: t.replace("項目", "專案"))
    start = time.monotonic()
    seq = localize_result(_stt(8), SlowLLM(fix), _cfg(1))  # type: ignore[arg-type]
    t_seq = time.monotonic() - start
    start = time.monotonic()
    par = localize_result(_stt(8), SlowLLM(fix), _cfg(4))  # type: ignore[arg-type]
    t_par = time.monotonic() - start
    assert [s.text for s in par.segments] == [s.text for s in seq.segments]
    assert all("專案" in s.text for s in par.segments) and not par.needs_zh_tw_localization
    assert t_par < t_seq * 0.6  # 8 批 × 0.2 秒：一批一批送約 1.6 秒，同時 4 批約 0.4 秒


def test_localize_parallel_fatal_error_saves_and_resumes(tmp_path: Path) -> None:
    fix = _json_reply(lambda t: t.replace("項目", "專案"))
    ckpt = tmp_path / "localize.json"
    with pytest.raises(LLMError):
        localize_result(_stt(8), SlowLLM(fix, fail_on_call=2), _cfg(4), checkpoint_file=ckpt)  # type: ignore[arg-type]
    _partial, done, total = apply_checkpoint(_stt(8), ckpt)
    assert total == 8 and 1 <= done < 8  # 已經送出而且成功的批次都存起來了
    llm = SlowLLM(fix)
    out = localize_result(_stt(8), llm, _cfg(4), checkpoint_file=ckpt)  # type: ignore[arg-type]
    assert llm.calls == 8 - done  # 只補做剩下的批次，不重複計費
    assert all("專案" in s.text for s in out.segments)


def test_filler_parallel_same_result(tmp_path: Path) -> None:
    texts = [(f"S{i}", f"嗯那個第{i}段我們要討論預算" * 8) for i in range(10)]
    fix = _json_reply(lambda t: t.replace("嗯", ""))
    seq, rep_seq = clean_texts(texts, lambda s, t: t, SlowLLM(fix), max_chars=150)  # type: ignore[arg-type]
    par, rep_par = clean_texts(texts, lambda s, t: t, SlowLLM(fix), max_chars=150,  # type: ignore[arg-type]
                               checkpoint_file=tmp_path / "f.json", workers=4)
    assert par == seq and rep_par.ai_batches == rep_seq.ai_batches > 1
    assert all("嗯" not in v for v in par.values())
    again, rep = clean_texts(texts, lambda s, t: t, SlowLLM(fix), max_chars=150,  # type: ignore[arg-type]
                             checkpoint_file=tmp_path / "f.json", workers=4)
    assert again == par and rep.reused_batches == rep_par.ai_batches  # 全部沿用，不再呼叫 AI


def test_filler_parallel_fatal_error_falls_back_to_rule(tmp_path: Path) -> None:
    texts = [(f"S{i}", f"嗯第{i}段討論預算" * 10) for i in range(10)]
    fix = _json_reply(lambda t: t.replace("嗯", ""))
    out, report = clean_texts(texts, lambda s, t: t + "（規則）", SlowLLM(fix, fail_on_call=1),  # type: ignore[arg-type]
                              max_chars=100, workers=4)
    assert report.ai_error and "額度" in report.ai_error
    assert any(v.endswith("（規則）") for v in out.values())  # 沒有完成的段落用規則層


def test_semantic_parallel_same_result_in_order() -> None:
    lines = [(i, f"00:{i:02d}:00", "講者1", f"第{i}段討論道路安全計畫的預算編列") for i in range(12)]

    def reply(user: str) -> dict:
        body = user.split("請校對以下片段：\n", 1)[1].splitlines()
        items = []
        for row in body:
            m = re.match(r"(S\d{4}) \[[^\]]*\] [^：]*：(.*)", row)
            if m:
                items.append({"id": m.group(1), "text": m.group(2).replace("計畫", "計劃"), "reason": "用字"})
        return {"items": items}

    info = MeetingInfo(title="測試會議")
    seq = suggest_fixes(lines, info, ["講者1"], [], "", SlowLLM(reply), max_chars=60)  # type: ignore[arg-type]
    par = suggest_fixes(lines, info, ["講者1"], [], "", SlowLLM(reply), max_chars=60,  # type: ignore[arg-type]
                        workers=4)
    assert seq.batches > 1 and par.batches == seq.batches
    assert [(f.index, f.corrected) for f in par.fixes] == [(f.index, f.corrected) for f in seq.fixes]
    assert [f.index for f in par.fixes] == sorted(f.index for f in par.fixes)  # 依原本順序
