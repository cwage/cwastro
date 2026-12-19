"""Messages between the agent at the workstation and the person at the scope.

The agent writes ~/frames/note.txt over SSH and the pages show it as a banner;
an empty or missing file shows nothing. What is typed into a page's reply box
is appended to ~/frames/replies.log, which the agent watches.
"""
from __future__ import annotations

import os
import time

NOTE = os.path.expanduser("~/frames/note.txt")
REPLIES = os.path.expanduser("~/frames/replies.log")


def note() -> dict:
    """The current note and when it was written, for a page's /stats."""
    try:
        with open(NOTE) as f:
            text = f.read().strip()
        return {"note": text, "note_at": os.path.getmtime(NOTE)}
    except OSError:
        return {"note": "", "note_at": None}


def reply(text: str) -> None:
    """Append one reply, as a single line with the time."""
    text = " ".join(text.split())[:500]
    if text:
        os.makedirs(os.path.dirname(REPLIES), exist_ok=True)
        with open(REPLIES, "a") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {text}\n")
