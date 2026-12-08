r"""在 Markdown 文件加入「目錄」與「↑ 回目錄」連結（錨點採 GitHub 的規則，在 GitHub 與 VS Code 預覽都能跳轉）。

執行方式（標題有新增或修改後重新執行；會取代 <!-- toc --> 與 <!-- /toc --> 之間的舊目錄，可重複執行）：
    預覽（不修改檔案）：.\.venv\Scripts\python.exe scripts\update_toc.py README.md
    寫入全部文件：    .\.venv\Scripts\python.exe scripts\update_toc.py README.md CHANGELOG.md SPEC.md (Get-ChildItem docs\*.md) --write
    目錄收錄第 2、3 層標題（## 與 ###）；第 2 層標題少於 3 個的檔案（例如 CLAUDE.md）不加。
"""

import re
import sys
import unicodedata
from pathlib import Path

START, END = "<!-- toc -->", "<!-- /toc -->"
BACK = "[↑ 回目錄](#目錄)"
MAX_LEVEL = 3


def slug(text: str) -> str:
    """GitHub（github-slugger）的錨點規則：小寫、去掉標點與符號、空白換成連字號。"""
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)  # 連結只留文字
    text = text.replace("**", "").replace("__", "")
    out = []
    for ch in text.lower():
        if ch in "-_" or unicodedata.category(ch)[0] in "LMN":
            out.append(ch)
        elif ch == " ":
            out.append("-")
    return "".join(out)


def _remove_old(lines: list[str]) -> list[str]:
    """移除上次產生的目錄區塊與回目錄連結（連同後面的空行）。"""
    if START in lines:
        s, e = lines.index(START), lines.index(END)
        del lines[s : e + 1]
        while 0 < s < len(lines) and lines[s] == "" and lines[s - 1] == "":
            del lines[s]
    cleaned: list[str] = []
    skip_blank = False
    for ln in lines:
        if ln == BACK:
            skip_blank = True
            continue
        if skip_blank and ln == "":
            skip_blank = False
            continue
        skip_blank = False
        cleaned.append(ln)
    return cleaned


def process(path: Path, write: bool) -> None:
    """產生 path 的目錄；write 為 True 才寫回檔案，否則只印出目錄。"""
    lines = _remove_old(path.read_text(encoding="utf-8").split("\n"))

    heads: list[tuple[int, int, str]] = []  # (行號, 層級, 標題)
    fence = False
    for i, ln in enumerate(lines):
        if ln.lstrip().startswith("```"):  # 程式碼區塊裡的 # 不是標題
            fence = not fence
            continue
        m = None if fence else re.match(r"^(#{1,6})\s+(.*?)\s*#*\s*$", ln)
        if m:
            heads.append((i, len(m.group(1)), m.group(2)))

    used: dict[str, int] = {"目錄": 1}  # 同名標題的錨點依序加 -1、-2
    toc = [START, "## 目錄", ""]
    for _, level, title in heads:
        base = slug(title)
        n = used.get(base, 0)
        used[base] = n + 1
        anchor = base if n == 0 else f"{base}-{n}"
        if 2 <= level <= MAX_LEVEL:
            toc.append("  " * (level - 2) + f"- [{title.replace('**', '').strip()}](#{anchor})")
    toc.append(END)

    h2 = [i for i, lv, _ in heads if lv == 2]
    if len(h2) < 3:
        print(f"略過（章節太少）：{path}")
        return
    for i in reversed(h2[1:]):  # 第 2 個以後的 ## 標題前面加回目錄連結
        lines[i:i] = [BACK, ""]
    lines[h2[0] : h2[0]] = [*toc, ""]  # 目錄放在第一個 ## 標題前面
    if write:
        path.write_text("\n".join(lines), encoding="utf-8")
    print(f"== {path}")
    print("\n".join(toc))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    for arg in [a for a in sys.argv[1:] if a != "--write"]:
        process(Path(arg), "--write" in sys.argv)
