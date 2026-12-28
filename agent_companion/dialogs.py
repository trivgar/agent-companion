"""Terminal dialogs that ordinary session hooks may not report.

Some terminal clients draw numbered choices directly in a pane without an
input box.  This module reads a choice list from the bottom of that pane and
allows the chat window to answer it only when the exact same dialog is still
there and the session remains in the foreground.  A dialog cut off at the top
of a short pane is never answered affirmatively without its missing context.
"""
from __future__ import annotations

import hashlib
import re
import subprocess
import threading
import time
import unicodedata

_OPTION = re.compile(r"^\s*(?:│\s*)?(❯\s*)?(\d{1,2})\.\s+(.*\S)\s*$")
# Only a solid rule ends a dialog: a dotted rule can split a permission
# prompt's command from its reason, and both remain part of the question.
_RULE = re.compile(r"^\s*[─━▔═]{40,}\s*$")
_EMPTY_BOX = re.compile(r"^\s*❯\s*$")
_FOOTER = re.compile(r"Esc to cancel|Enter to (?:select|confirm)", re.I)
# An MCP server's confirmation draws its two answers as buttons on one line,
# unnumbered, under its message. A form has its fields between the two.
# tmux ends a row with a newline and nothing else. splitlines() would also
# break at characters a message may hold (U+0085, U+2028, a form feed), and
# so let a message draw what reads as a new row at the pane's edge.
_ODD = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029]")
_BUTTONS = re.compile(r"^\s*(❯\s*)?(Accept)\s+(❯\s*)?(Decline)\s*$")
_MCP_HEAD = re.compile(r"^ {2}MCP server “.+” requests your input\s*$")
# The client indents every line of the server's message, so only its own
# border starts at the pane's edge. A rule inside the message is message.
_BORDER = re.compile(r"^[─━▔═]{40,}\s*$")
_FIELD = re.compile(r"^(?: {4}| {2}❯ )\S.*:\s")
# "… (+69 more lines)", or a word wider than the pane clipped with "…".
_FOLDED = re.compile(r"^\s*… \(\+\d+ more lines?\)\s*$|…\s*$")
_BOX = re.compile(r"^\s*│\s?")
_CHECK = re.compile(r"^\[[ ✔✓x]\]\s*")
_TERMINAL_ONLY = re.compile(r"^(?:Type something|Chat about this)\b", re.I)
_NO = re.compile(r"^(?:No|Decline)\b", re.I)
# A dialog's own box is drawn from the pane's left edge; a side panel's bar
# stands well to the right of it.
_PANEL_MIN_COLUMN = 20
_TALL_ROWS = 200
_WINDOW_FORMAT = ("#{session_attached}|#{window_panes}|#{alternate_on}|#{window_width}|"
                  "#{window_height}|#{@dialog-height}|#{@dialog-tried}")
# A person who opens the session while its window is tall gets their own
# terminal's size at once, whether or not anything reads the pane again.
_ATTACH_HOOK = "client-attached[77]"
# The roster and an open chat read the same pane. One must not restore the
# window while the other still waits for its redraw.
_READING: dict[str, threading.Lock] = {}
_READING_GUARD = threading.Lock()


def _reading(pane: str) -> threading.Lock:
    with _READING_GUARD:
        return _READING.setdefault(pane, threading.Lock())


def _cells(line: str) -> dict[int, int]:
    """Screen column of each ``│`` in a line, mapped to its place in the text.

    A wide character (an emoji, a CJK letter) takes two columns and one place,
    so a column is counted, never read off the text's index.
    """
    found, column = {}, 0
    for index, char in enumerate(line):
        if char == "│":
            found[column] = index
        if unicodedata.combining(char) or unicodedata.category(char) in ("Mn", "Me", "Cf"):
            continue
        column += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return found


def _without_side_panel(screen: str) -> str:
    """The screen left of a side panel, when the client has one open.

    A client may draw a second column (a list of changed files, say) to the
    right of the conversation, in the same pane, behind one ``│`` that runs
    the pane's whole height.  Read whole, each line of a dialog then carries
    the panel's words: its rule is no longer a rule, its question runs up
    into the conversation and its choices are named with the panel's text.
    """
    rows = (screen or "").split("\n")
    while rows and not rows[-1].strip():
        rows.pop()
    if len(rows) < 6:
        return screen or ""
    bars = [_cells(row) for row in rows]
    low = bars[-min(12, len(bars)):]
    for column in sorted(c for c in bars[-1] if c >= _PANEL_MIN_COLUMN):
        if all(column in row for row in low) and sum(column in row for row in bars) >= 0.9 * len(bars):
            return "\n".join(row[:found[column]] if column in found else row
                             for row, found in zip(rows, bars))
    return screen or ""


def _parse_buttons(lines: list[str], tail: int) -> dict | None:
    """An MCP server's Accept and Decline, or ``None``.

    Any arrow moves between the two buttons, so they answer as a two-line
    list does. A form needs its fields filled in first: it is shown, and
    answered in its terminal. A message the client folded ("… (+69 more
    lines)") is cut at any height, so Accept is never pressed for it.
    """
    match = _BUTTONS.match(lines[tail - 1]) if 0 < tail < len(lines) else None
    if not match or "to navigate" not in lines[tail]:
        return None
    question: list[str] = []
    top = tail - 2
    while top >= 0 and not _BORDER.match(lines[top]) and len(question) < 30:
        question.append(lines[top])
        top -= 1
    question.reverse()
    folded = any(_FOLDED.search(line) or _ODD.search(line) for line in question)
    headed = bool(question) and bool(_MCP_HEAD.match(question[0]))
    form = any(_FIELD.match(line) for line in question)
    whole = "\n".join(line.replace("❯", " ") for line in lines[top + 1:tail])
    return {"question": "\n".join(line.replace("❯", " ").strip() for line in question),
            "options": [{"n": n, "label": match.group(2 * n), "selected": bool(match.group(2 * n - 1)),
                         "terminal_only": form} for n in (1, 2)],
            "multi": False, "cut": folded or not headed or top < 0 or len(question) >= 30, "folded": folded,
            "key": hashlib.sha1(whole.encode()).hexdigest()[:16], "confirm": True}


def parse(screen: str | None) -> dict | None:
    """Return a bottom-of-pane dialog, or ``None`` when one is not drawn."""
    screen = _without_side_panel(screen or "")
    lines = [ln.rstrip() for ln in screen.split("\n") if ln.strip()]
    if not lines:
        return None
    if any(_EMPTY_BOX.match(x) for x in lines[-8:]):
        return None                       # an input box is drawn: no dialog is up
    tail = len(lines)
    while tail and _FOOTER.search(lines[tail - 1]) and not _OPTION.match(lines[tail - 1]):
        tail -= 1
    footer = " ".join(lines[tail:])
    buttons = _parse_buttons(lines, tail)
    if buttons:
        return buttons
    last = next((i for i in range(tail - 1, max(-1, tail - 7), -1) if _OPTION.match(lines[i])), None)
    if last is None:
        return None
    # A draft box below a numbered list means the list is conversation text,
    # not a dialog. A terminal dialog never draws an input box below itself.
    if any(_RULE.match(line) or re.match(r"^\s*❯", line) for line in lines[last + 1:tail]):
        return None
    # Walk up through the run: n, n-1, ... 1, past descriptions and the rule
    # that splits off terminal-only choices.
    opts, want, i, first = [], None, last, None
    while i >= 0:
        m = _OPTION.match(lines[i])
        if m and (want is None or int(m.group(2)) == want):
            n = int(m.group(2))
            opts.append((n, m.group(3), bool(m.group(1))))
            if n == 1:
                first = i
                break
            want = n - 1
        i -= 1
    if first is None or len(opts) < 2:
        return None
    opts.reverse()
    top = first - 1
    question: list[str] = []
    while top >= 0 and not _RULE.match(lines[top]) and len(question) < 30:
        question.append(_BOX.sub("", lines[top]).strip())
        top -= 1
    # Cut unless its top is a full rule: off the top of the pane, or too long.
    cut = top < 0 or len(question) >= 30
    question.reverse()
    options, multi = [], False
    for n, label, selected in opts:
        if _CHECK.match(label):
            multi = True
            label = _CHECK.sub("", label)
        options.append({"n": n, "label": label, "selected": selected,
                        "terminal_only": bool(_TERMINAL_ONLY.match(label))})
    text = "\n".join(q for q in question if q)
    # The key is the whole dialog as drawn (descriptions too), less the
    # selection marker, which moves while it remains the same dialog.
    whole = "\n".join(re.sub(r"❯", " ", x) for x in lines[top + 1:tail])
    key = hashlib.sha1(whole.encode()).hexdigest()[:16]
    # "Enter to select" lists take the digit as the answer; any other list
    # is moved to and confirmed.
    confirm = "enter to select" not in footer.lower()
    return {"question": text, "options": options, "multi": multi, "cut": cut, "key": key, "confirm": confirm}


def _tmux(run, *args: str) -> str | None:
    """Return stdout, including empty output on success, or None on failure."""
    try:
        return run(["tmux", *args], check=True, capture_output=True, text=True, timeout=5).stdout or ""
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _capture(pane: str, run) -> str | None:
    return _tmux(run, "capture-pane", "-p", "-t", pane)


def settle(pane: str, run=subprocess.run) -> None:
    """Restore a window enlarged for a dialog and hand sizing back to tmux."""
    if not pane:
        return
    saved = (_tmux(run, "display-message", "-p", "-t", pane, "#{@dialog-height}") or "").strip()
    if not re.fullmatch(r"[1-9][0-9]*", saved):
        return
    # Keep the original height for another attempt if restoration fails.
    if _tmux(run, "resize-window", "-t", pane, "-y", saved) is None:
        return
    if _tmux(run, "set-option", "-wu", "-t", pane, "window-size") is not None:
        _tmux(run, "set-hook", "-u", "-t", pane, _ATTACH_HOOK)
        _tmux(run, "set-option", "-wu", "-t", pane, "@dialog-height")


def _read_dialog(pane: str, run, sleep) -> dict | None:
    """Keep a whole dialog at the height where it was read until it goes away or a client attaches."""
    screen = _capture(pane, run)
    if screen is None:
        return None
    dialog = parse(screen)
    window = _tmux(run, "display-message", "-p", "-t", pane, _WINDOW_FORMAT)
    if not window:
        return dialog
    try:
        fields = window.rstrip("\n").split("|")
        attached, panes, alternate, width, height = map(int, fields[:5])
        saved, tried = fields[5:]
    except ValueError:
        return dialog
    if saved and (not dialog or attached > 0):
        settle(pane, run)
        sleep(0.25)
        return parse(_capture(pane, run))
    if not dialog or not dialog["cut"] or dialog.get("folded") or dialog["key"] == tried:
        return dialog
    if (attached, panes, alternate) != (0, 1, 1) or width <= 0 or not 0 < height < _TALL_ROWS:
        return dialog

    # The alternate screen has no scrollback. Save the first height even if
    # two readers arrive together (-o refuses to overwrite an existing value).
    if not saved:
        if _tmux(run, "set-option", "-wo", "-t", pane, "@dialog-height", str(height)) is None:
            return dialog
    elif not re.fullmatch(r"[1-9][0-9]*", saved):
        return dialog
    if (_tmux(run, "set-hook", "-t", pane, _ATTACH_HOOK, "set-option -wu window-size") is None
            or _tmux(run, "resize-window", "-t", pane, "-x", str(width), "-y", str(_TALL_ROWS)) is None):
        settle(pane, run)
        return dialog
    for _ in range(8):
        sleep(0.25)
        screen = _capture(pane, run)
        if screen is None:
            break
        whole = parse(screen)
        if whole and not whole["cut"]:
            return whole  # Keep this drawing and its key for answer().
    settle(pane, run)
    _tmux(run, "set-option", "-w", "-t", pane, "@dialog-tried", dialog["key"])
    return dialog


def answerable(dialog: dict, n: int) -> bool:
    option = next((option for option in dialog["options"] if option["n"] == n), None)
    if not option or option["terminal_only"] or dialog["multi"]:
        return False
    return not dialog["cut"] or bool(_NO.match(option["label"]))  # cut: never answer Yes blind


def read(target: dict, run=subprocess.run, sleep=time.sleep) -> dict | None:
    """The dialog now drawn in a target pane, with answerable choices marked."""
    if not target.get("pane"):
        return None
    with _reading(target["pane"]):
        dialog = _read_dialog(target["pane"], run, sleep)
    if dialog:
        for option in dialog["options"]:
            option["ok"] = answerable(dialog, option["n"])
    return dialog


def _gone(pane: str, key: str, run, sleep, waits: int = 8, every: float = 0.4) -> bool:
    """Whether dialog ``key`` has left the screen within roughly three seconds."""
    for _ in range(waits):
        sleep(every)
        dialog = parse(_capture(pane, run))
        if not dialog or dialog["key"] != key:
            return True
    return False


def answer(target: dict, key: str, n: int, run=subprocess.run, sleep=time.sleep,
           in_front=None) -> tuple[bool, str]:
    """Answer choice ``n`` only when the same dialog is still safe to answer."""
    if in_front is None:
        from agent_companion.server.chat import in_front
    pane = target.get("pane")
    if not pane:
        return False, "no window to answer in"
    dialog = parse(_capture(pane, run))
    if not dialog or dialog["key"] != key:
        return False, "that choice is no longer on its screen"
    if not answerable(dialog, n):
        return False, "answer that one in its terminal"
    front, why = in_front(target["pid"], pane, run=run)
    if not front:
        return False, why
    if not dialog["confirm"]:
        # The digit is the answer: one key, and never an Enter after it.
        try:
            run(["tmux", "send-keys", "-t", pane, str(n)], check=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return False, "the key did not go"
        if not _gone(pane, key, run, sleep):
            return False, "pressed, but its screen did not change"
        settle(pane, run)
        return True, ""
    # A confirm dialog: move with the arrows (they never submit), check it is
    # still this dialog with that choice selected, then Enter.  The dialog that
    # gets Enter is the one just checked.
    current = next((option["n"] for option in dialog["options"] if option["selected"]), None)
    if current is None:
        return False, "cannot tell which choice is selected"
    if current != n:
        try:
            keys = ["Down"] * (n - current) if n > current else ["Up"] * (current - n)
            run(["tmux", "send-keys", "-t", pane, *keys], check=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return False, "the keys did not go"
        sleep(0.4)
        dialog = parse(_capture(pane, run))
        if not dialog or dialog["key"] != key or not any(
                option["selected"] and option["n"] == n for option in dialog["options"]):
            return False, "its screen did not move to that choice; nothing confirmed"
        front, why = in_front(target["pid"], pane, run=run)
        if not front or not answerable(dialog, n):
            return False, why or "answer that one in its terminal"
    try:
        run(["tmux", "send-keys", "-t", pane, "Enter"], check=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False, "Enter did not go"
    if not _gone(pane, key, run, sleep):
        return False, "confirmed, but the dialog is still up"
    settle(pane, run)
    return True, ""
