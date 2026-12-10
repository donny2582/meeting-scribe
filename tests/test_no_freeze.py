r"""「沒有回應」與卡住的重現測試：大型會議的逐字稿表格、測試連線、關閉視窗、ffmpeg 逾時與取消、背景工作。

執行方式：
    只跑本檔的測試：.\.venv\Scripts\python.exe -m pytest tests\test_no_freeze.py
    只跑其中一個：  .\.venv\Scripts\python.exe -m pytest tests\test_no_freeze.py -k 測試函式名稱
    執行全部測試：  .\.venv\Scripts\python.exe -m pytest
"""

import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox

from meeting_scribe import config as app_config
from meeting_scribe import tasks
from meeting_scribe.audio import preprocess
from meeting_scribe.gui.main_window import MainWindow
from meeting_scribe.gui.settings import check_key
from meeting_scribe.models import RawSegment, SttResult


@pytest.fixture
def win(monkeypatch: pytest.MonkeyPatch) -> Any:
    app = QApplication.instance() or QApplication([])
    asked: list[str] = []

    def dialog(*args: Any, **kwargs: Any) -> Any:
        asked.append(str(args[2]) if len(args) > 2 else "")
        return QMessageBox.StandardButton.Yes

    for kind in ("information", "warning", "critical", "question"):
        monkeypatch.setattr(QMessageBox, kind, dialog)
    store: dict[str, str] = {}
    w = MainWindow(secret_store={"get_secret": store.get, "set_secret": store.__setitem__,
                                 "delete_secret": lambda n: None})
    w.asked = asked  # type: ignore[attr-defined]
    yield w
    w.document._dirty = False
    w.close()
    del app


def _wait_until(done: Callable[[], bool], seconds: float = 10) -> None:
    """處理 Qt 事件直到 done() 為真（背景執行緒的結果要靠事件迴圈送回主執行緒）。"""
    app = QApplication.instance()
    assert app is not None
    deadline = time.monotonic() + seconds
    while not done() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.02)
    assert done(), "等候逾時"


def _big_meeting(tmp_path: Path, n: int) -> tasks.TranscribeOutput:
    text = "這個案子我們上次已經討論過了，請各單位就目前的執行進度、遇到的困難以及需要協調的事項依序報告。"
    segs = [RawSegment(start=i * 4.5, end=i * 4.5 + 4, speaker=f"講者{i % 8 + 1}", text=text) for i in range(n)]
    result = SttResult(engine="soniox", engine_version="x", audio_duration=n * 4.5, elapsed_sec=1,
                       locales=["zh-TW"], segments=segs)
    folder = tmp_path / "job"
    folder.mkdir()
    return tasks.TranscribeOutput(folder, folder / "stt_raw.json", folder / "逐字稿草稿.txt", result)


# ---- 1. 逐字稿表格（主因：自動欄寬讓大型會議重畫整張表要 70 秒以上） ----

def test_big_transcript_table_redraw_is_fast(win: Any, tmp_path: Path) -> None:
    win.resize(1400, 900)
    win.show()
    win.open_transcription(_big_meeting(tmp_path, 2000), None)
    page = win.document
    start = time.perf_counter()
    page._fill_table()
    assert time.perf_counter() - start < 5  # 修正前約 50 秒
    start = time.perf_counter()
    page.table.item(5, 1).setText("講者3")  # 改一格講者：只重畫這一列
    assert time.perf_counter() - start < 1  # 修正前約 60 秒
    assert page.doc.segments[5].speaker == "講者3"
    assert page.table.item(5, 1).text() == "講者3"
    assert "2000 段" in page.count_label.text()
    header = page.table.horizontalHeader()
    from PySide6.QtWidgets import QHeaderView

    assert header.sectionResizeMode(1) == QHeaderView.ResizeMode.ResizeToContents  # 填完會恢復自動欄寬


# ---- 2. 測試連線：金鑰含中文或全形空白時不能停在「測試中…」 ----

def test_key_with_wrong_characters_is_explained() -> None:
    assert app_config.key_problem("sk-abc123") is None
    for bad in ("sk-測試", "sk-abc　", "sk abc"):
        problem = app_config.key_problem(bad)
        assert problem and "不正確的字元" in problem
    ok, msg = check_key("openai_api_key", "sk-測試　", {})  # 修正前丟出 UnicodeEncodeError
    assert not ok and "不正確的字元" in msg


def test_test_key_button_comes_back(win: Any) -> None:
    keys = win.keys
    editor = next(e for e in keys.editors if e.name == "openai_api_key")
    editor.edit.setText("sk-全形金鑰")
    keys.test_key(editor)
    _wait_until(lambda: editor.test.isEnabled())
    assert editor.test.text() == "測試連線"
    assert any("不正確的字元" in m for m in win.asked)


def test_save_rejects_key_with_wrong_characters(win: Any) -> None:
    keys = win.keys
    editor = next(e for e in keys.editors if e.name == "openai_api_key")
    editor.edit.setText("sk-abc　")  # 前後的空白（含全形）儲存時會自動去掉，不算錯
    assert keys.save_key(editor) is True
    editor.edit.setText("sk-ab測試c")  # 金鑰中間夾了中文：擋下並說明
    assert keys.save_key(editor) is False
    assert any("不正確的字元" in m for m in win.asked)


# ---- 3. 關閉視窗：產出文件、AI 校正、下載更新執行中也要提醒 ----

def test_close_warns_when_document_job_running(win: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(win.document.panel), "running", property(lambda self: True))
    names = [name for name, _ in win._running_panels()]
    assert "產出文件" in names and "版本" in names
    win.asked.clear()
    win.close()
    assert any("還在執行" in m and "產出文件" in m for m in win.asked)


# ---- 4. ffmpeg：卡住時有時間上限、按取消會立刻停止 ----

_SLEEP = [sys.executable, "-c", "import time; time.sleep(30)"]


def test_ffmpeg_timeout_stops_process() -> None:
    start = time.monotonic()
    with pytest.raises(preprocess.AudioError, match="沒有完成"):
        preprocess._run(_SLEEP, timeout=1)
    assert time.monotonic() - start < 10


def test_ffmpeg_cancel_stops_process() -> None:
    start = time.monotonic()
    asked = time.monotonic() + 1
    with pytest.raises(preprocess.AudioCancelled):
        preprocess._run(_SLEEP, timeout=60, cancel=lambda: time.monotonic() > asked)
    assert time.monotonic() - start < 10


def test_ffmpeg_large_output_does_not_block() -> None:
    noisy = [sys.executable, "-c", "import sys; sys.stderr.write('x' * 5_000_000)"]  # 超過管線緩衝區
    proc = preprocess._run(noisy, timeout=30)
    assert proc.returncode == 0 and len(proc.stderr) == 5_000_000


# ---- 5. 背景工作：建立桌面捷徑不卡住畫面 ----

def test_shortcut_runs_in_background(win: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from meeting_scribe.gui import shortcut

    def slow() -> Path:
        time.sleep(0.3)
        return tmp_path / "捷徑.lnk"

    monkeypatch.setattr(shortcut, "create_desktop_shortcut", slow)
    win._make_shortcut()
    assert not win._shortcut_button.isEnabled()  # 立刻回到畫面，按鈕顯示「建立中…」
    _wait_until(lambda: win._shortcut_button.isEnabled())
    assert any("已在桌面建立捷徑" in m for m in win.asked)
