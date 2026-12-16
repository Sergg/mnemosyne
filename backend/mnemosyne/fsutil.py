"""File-system helpers that behave the same on Linux, the Mac and Windows.

`replace_retry`: `os.replace` fails on Windows with PermissionError while another program (the
audio player, an antivirus scan, the indexer) has the target open; it usually lets go within a
second. POSIX replaces under open readers, so there it is one plain `os.replace`.

`safe_filename`: names made from meeting and project titles follow the strictest rules (Windows')
on EVERY OS, so a vault or Drive folder synced between machines gets the same names everywhere.
"""

from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path

WINDOWS = sys.platform == "win32"

# Characters Windows refuses in a file name, plus control characters.
_FORBIDDEN = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
# Device names Windows reserves whatever the extension ("CON.md" is the console).
_RESERVED = (
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
# Characters; leaves room for a date prefix, a suffix and the vault path under MAX_PATH.
MAX_NAME = 150
# Bytes of UTF-8: ext4 allows 255 a name, and the date prefix and suffixes need room.
MAX_BYTES = 200


class FileBusyError(PermissionError):
    """The file stayed open in another program for the whole retry period."""


def replace_retry(
    src: str | os.PathLike, dst: str | os.PathLike, attempts: int = 20, delay: float = 0.1
) -> None:
    """`os.replace(src, dst)`, retried on Windows while the target (or source) is held open.
    Raises FileBusyError with a readable message when it never frees up."""
    if not WINDOWS:
        os.replace(src, dst)
        return
    last: OSError | None = None
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError as e:
            last = e
            time.sleep(delay * min(1 + i, 5))
    raise FileBusyError(
        f"{Path(dst).name} is open in another program (a player, an antivirus scan); "
        "close it and try again"
    ) from last


def unlink_retry(
    path: str | os.PathLike, attempts: int = 20, delay: float = 0.1, missing_ok: bool = True
) -> None:
    """`Path.unlink`, retried on Windows while the file is held open."""
    p = Path(path)
    if not WINDOWS:
        p.unlink(missing_ok=missing_ok)
        return
    last: OSError | None = None
    for i in range(attempts):
        try:
            p.unlink(missing_ok=missing_ok)
            return
        except PermissionError as e:
            last = e
            time.sleep(delay * min(1 + i, 5))
    raise FileBusyError(f"{p.name} is open in another program; close it and try again") from last


def safe_filename(name: str, fallback: str = "untitled", max_len: int = MAX_NAME) -> str:
    """One file or folder name from free text, valid on every OS and the same on every OS.

    Drops the characters Windows forbids (as export/obsidian.py always did, so names that were
    valid stay the same), trims trailing dots and spaces, caps the length and keeps clear of
    reserved device names ("CON" becomes "CON_")."""
    name = _FORBIDDEN.sub("", name).strip(". ")  # spaces inside stay: valid names never change
    if len(name) > max_len or len(name.encode("utf-8")) > MAX_BYTES:
        name = name[:max_len]
        while len(name.encode("utf-8")) > MAX_BYTES:  # Linux counts bytes (Cyrillic: 2 each)
            name = name[:-1]
        name = name.rstrip(". ")
    if not name:
        return fallback
    if name.split(".", 1)[0].upper() in _RESERVED:
        name = name.split(".", 1)[0] + "_" + (("." + name.split(".", 1)[1]) if "." in name else "")
    return name


def same_name(a: str, b: str) -> bool:
    """Two file names that one case-insensitive file system (Windows, the Mac) would treat as
    one file."""
    return a.casefold() == b.casefold()


def unique_name(stem: str, taken: set[str], suffix: str = "") -> str:
    """`stem + suffix`, or `stem (2) + suffix`, ... : the first not in `taken`, compared without
    case (case-insensitive file systems would merge "Sync" and "sync")."""
    folded = {t.casefold() for t in taken}
    candidate = stem + suffix
    n = 2
    while candidate.casefold() in folded:
        candidate = f"{stem} ({n}){suffix}"
        n += 1
    return candidate
