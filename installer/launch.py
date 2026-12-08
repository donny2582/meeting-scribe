r"""PyInstaller 進入點：與 ``python -m meeting_scribe`` 相同（沒有參數開圖形介面，有參數執行 CLI）。

執行方式（PyInstaller 打包用的進入點，開發時不需要執行本檔）：
    打包：.\scripts\build.ps1（會用本檔產生 MeetingScribe.exe）
    開發時改用：.\.venv\Scripts\python.exe -m meeting_scribe（效果相同）
"""

import sys

from meeting_scribe.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
