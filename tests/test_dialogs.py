"""Terminal dialogs read from panes and answered conservatively."""
import fcntl
import json
import os
import pty
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import uuid

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from agent_companion import dialogs  # noqa: E402

RULE = "─" * 82

QUESTION = f"""  · Choose a rollout target
{RULE}
 │ Deployment target

Which environment should receive this change?

❯ 1. Test environment
     Run the checks without changing a shared service.
  2. Production environment
     Apply the change for all users.
  3. Type something.
{RULE}
  4. Chat about this

Enter to select · ↑/↓ to navigate · Esc to cancel
"""

MULTI = f"""{RULE}
←  ☐ Main use  ✔ Submit  →

│ Choose the tasks to run.

❯ 1. [ ] Unit tests
  2. [ ] Integration tests
  3. [ ] Static analysis
  4. [✔] Build package
  5. [ ] Type something
     Submit
{RULE}
  6. Chat about this

Enter to select · ↑/↓ to navigate · Esc to cancel
"""

SWITCH = f"""✻ Work completed
{"▔" * 82}
   Switch model?
   Your next response will use a different model.
   The current conversation will be read again.
   ❯ 1. Yes, switch model
     2. No, go back
"""

SWITCH_MID_TURN = f"""✽ Generating… (8s · ↓ 419 tokens)
{"▔" * 80}
  Switch model?
  Your next response will be slower and use more tokens

  This conversation is cached for the current model. Switching to Fable 5.2
  means the full history gets re-read.

  ❯ 1. Yes, switch to Fable 5.2
    2. No, go back

  Enter to confirm · Esc to cancel
"""

# A short pane whose command begins above the visible region.
PERMISSION_CUT = f""" │ an account identifier may leave this machine.
{"╌" * 80}
 │ A hook requires confirmation for this command:
 │ This call could send data to another service. If nobody requested that,
 │ continue without it.
 │ [plugin:privacy]
 update hook configuration
 Do you want to proceed?
 ❯ 1. Yes
   2. No
 Esc to cancel · Tab to amend
"""

PERMISSION_WHOLE = f"{RULE}\n Command\n │ apply --answer x\n" + PERMISSION_CUT

IDLE = f"""● Done. Here is the summary.
  All checks passed.
{RULE}
❯
{RULE}
  idle
"""

QUOTED = f"""● It is a \"Switch model?\" dialog:
   ❯ 1. Yes, switch model
     2. No, go back
{RULE}
❯
{RULE}
  idle
"""


def test_a_question_reads_with_its_choices_and_which_need_the_terminal():
    dialog = dialogs.parse(QUESTION)
    assert dialog["question"].endswith("Which environment should receive this change?")
    assert not dialog["multi"] and not dialog["cut"]
    assert [option["label"] for option in dialog["options"]] == [
        "Test environment", "Production environment", "Type something.", "Chat about this"]
    assert [option["terminal_only"] for option in dialog["options"]] == [False, False, True, True]
    assert dialog["options"][0]["selected"]
    assert dialogs.answerable(dialog, 2) and not dialogs.answerable(dialog, 3)


def test_a_multi_choice_is_read_but_never_pressed():
    dialog = dialogs.parse(MULTI)
    assert dialog["multi"] and dialog["options"][3]["label"] == "Build package"
    assert not any(dialogs.answerable(dialog, option["n"]) for option in dialog["options"])


def test_a_model_switch_dialog_has_no_footer_and_still_reads():
    dialog = dialogs.parse(SWITCH)
    assert "Switch model?" in dialog["question"] and [option["n"] for option in dialog["options"]] == [1, 2]
    assert dialogs.answerable(dialog, 1)


def test_a_model_switch_drawn_mid_turn_reads_as_a_confirm_dialog():
    dialog = dialogs.parse(SWITCH_MID_TURN)
    assert dialog["question"].startswith("Switch model?")
    assert [option["n"] for option in dialog["options"]] == [1, 2]
    assert dialog["options"][0]["selected"]
    assert not dialog["cut"] and dialog["confirm"] and dialogs.answerable(dialog, 1)


def test_a_permission_cut_off_at_the_top_never_gets_a_blind_yes():
    dialog = dialogs.parse(PERMISSION_CUT)
    assert "Do you want to proceed?" in dialog["question"] and "account identifier" in dialog["question"]
    assert dialog["cut"] and not dialogs.answerable(dialog, 1) and dialogs.answerable(dialog, 2)
    whole = f"{RULE}\n Command\n │ apply --answer x\n" + PERMISSION_CUT
    dialog = dialogs.parse(whole)
    assert not dialog["cut"] and dialog["question"].startswith("Command") and dialogs.answerable(dialog, 1)


def test_an_idle_prompt_or_a_quoted_dialog_is_not_a_dialog():
    assert dialogs.parse(IDLE) is None
    assert dialogs.parse(QUOTED) is None
    assert dialogs.parse("") is None


def test_a_numbered_list_above_a_draft_box_is_not_a_dialog():
    above_box = f"""  1. First idea
  2. Second idea
{RULE}
❯ a draft not sent yet
{RULE}
  status line
"""
    beside_box = f"""  1. First idea
  2. Second idea
❯ a draft not sent yet
{RULE}
  status line
"""
    assert dialogs.parse(above_box) is None
    assert dialogs.parse(beside_box) is None


class Pane:
    """A tmux stand-in: screens in order for each capture, keys recorded."""

    def __init__(self, *screens):
        self.screens, self.keys = list(screens), []

    def __call__(self, args, **kwargs):
        if "send-keys" in args:
            self.keys.append(args[-1])

        class Result:
            stdout = ""
        if "capture-pane" in args:
            Result.stdout = self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]
        return Result()


TARGET = {"pane": "%9", "pid": 42}
front = lambda pid, pane, run=None: (True, "")  # noqa: E731


class Window:
    """A detached tmux window whose client redraws after a resize."""

    def __init__(self, short=PERMISSION_CUT, tall=PERMISSION_WHOLE, *, attached=0,
                 panes=1, alternate=1, height=18):
        self.short, self.tall = short, tall
        self.attached, self.panes, self.alternate = attached, panes, alternate
        self.width, self.height = 96, height
        self.options, self.hook = {}, False
        self.calls, self.keys, self.sizes, self.redraws = [], [], [], []

    def __call__(self, args, **kwargs):
        assert kwargs["timeout"] > 0
        assert args[0] == "tmux" and args[args.index("-t") + 1] == TARGET["pane"]
        command = args[1]
        self.calls.append(command)
        out = ""
        if command == "capture-pane":
            if self.height == 200:
                out = self.redraws.pop(0) if self.redraws else self.tall
            else:
                out = self.short
        elif command == "display-message":
            assert "-p" in args
            out = args[-1] + "\n"
            for name, value in {"session_attached": self.attached, "window_panes": self.panes,
                                "alternate_on": self.alternate, "window_width": self.width,
                                "window_height": self.height, "@dialog-height": "",
                                "@dialog-tried": "", **self.options}.items():
                out = out.replace("#{" + name + "}", str(value))
        elif command == "resize-window":
            if "-x" in args:
                self.width = int(args[args.index("-x") + 1])
            self.height = int(args[args.index("-y") + 1])
            if self.height == 200:
                assert self.options.get("@dialog-height") and "-x" in args
            self.sizes.append((self.width, self.height))
            self.options["window-size"] = "manual"
        elif command == "set-option":
            flags = "".join(arg for arg in args if arg.startswith("-"))
            assert "w" in flags
            if "u" in flags:
                self.options.pop(args[-1], None)
            else:
                name, value = args[-2:]
                if "o" in flags and name in self.options:
                    raise subprocess.CalledProcessError(1, args)
                self.options[name] = value
        elif command == "set-hook":
            self.hook = "-u" not in args
        elif command == "send-keys":
            self.keys.append(args[-1])
            self.short = self.tall = IDLE
        else:
            pytest.fail(f"unexpected tmux command {args!r}")
        return subprocess.CompletedProcess(args, 0, stdout=out)


@pytest.mark.parametrize(("footer", "key"), [("", "Enter"), ("Enter to select\n", "1")])
def test_read_keeps_the_whole_dialog_until_yes_is_answered(footer, key):
    run = Window(PERMISSION_CUT + footer, PERMISSION_WHOLE + footer)
    run.redraws = ["", run.short]
    waits = []
    dialog = dialogs.read(TARGET, run=run, sleep=waits.append)
    assert waits == [0.25] * 3
    assert not dialog["cut"] and dialog["options"][0]["ok"]
    assert dialog["key"] == dialogs.parse(run.tall)["key"] != dialogs.parse(run.short)["key"]
    assert run.options == {"@dialog-height": "18", "window-size": "manual"}
    assert run.calls.count("display-message") == 1
    assert dialogs.read(TARGET, run=run, sleep=waits.append) == dialog
    assert run.sizes == [(96, 200)] and run.keys == []
    assert dialogs.answer(TARGET, dialog["key"], 1, run=run, sleep=waits.append, in_front=front) == (True, "")
    assert run.keys == [key] and run.sizes == [(96, 200), (96, 18)]
    assert run.options == {}


@pytest.mark.parametrize("settings", [{"attached": 1}, {"panes": 2}, {"alternate": 0},
                                      {"height": 200}, {"height": 220}, {"height": "bad"}])
def test_a_cut_dialog_stays_cut_when_the_window_cannot_grow(settings):
    run = Window(tall=PERMISSION_CUT, **settings)
    dialog = dialogs.read(TARGET, run=run)
    assert dialog["cut"] and [o["ok"] for o in dialog["options"]] == [False, True]
    assert not dialogs.answer(TARGET, dialog["key"], 1, run=run, in_front=front)[0]
    assert not run.sizes and not run.options and not run.keys


@pytest.mark.parametrize("screen", [IDLE, SWITCH], ids=["idle", "whole"])
def test_an_ordinary_read_costs_at_most_one_extra_call(screen):
    run = Window(short=screen)
    assert bool(dialogs.read(TARGET, run=run)) == bool(dialogs.parse(screen))
    assert len(run.calls) <= 2 and not run.sizes and not run.keys


@pytest.mark.parametrize("tall", ["more text\n" + PERMISSION_CUT, IDLE], ids=["still-cut", "gone"])
def test_an_unsuccessful_redraw_restores_and_remembers_only_the_original_cut_key(tall):
    run = Window(tall=tall)
    waits = []
    dialog = dialogs.read(TARGET, run=run, sleep=waits.append)
    assert waits == [0.25] * 8
    assert dialog["key"] == dialogs.parse(PERMISSION_CUT)["key"] and not dialog["options"][0]["ok"]
    assert run.options == {"@dialog-tried": dialog["key"]}
    assert dialogs.read(TARGET, run=run, sleep=waits.append) == dialog
    assert run.sizes == [(96, 200), (96, 18)] and not run.keys
    run.short = "another command\n" + PERMISSION_CUT
    run.tall = RULE + "\n" + run.short
    assert not dialogs.read(TARGET, run=run, sleep=waits.append)["cut"]
    assert run.height == 200


@pytest.mark.parametrize("attached", [False, True])
def test_read_restores_when_the_dialog_goes_or_a_client_attaches(attached):
    run = Window()
    assert not dialogs.read(TARGET, run=run, sleep=lambda s: None)["cut"]
    if attached:
        run.attached = 1
    else:
        run.tall = run.short = IDLE
    dialog = dialogs.read(TARGET, run=run, sleep=lambda s: None)
    if attached:
        assert dialog["key"] == dialogs.parse(run.short)["key"] and not dialog["options"][0]["ok"]
    else:
        assert dialog is None
    assert run.sizes == [(96, 200), (96, 18)] and not run.options and not run.keys


def test_two_readers_never_restore_the_window_under_each_other():
    run = Window()
    run.redraws = ["", ""]                      # blank while the client redraws
    entered, got = threading.Event(), []

    def slow(seconds):
        entered.set()
        time.sleep(0.05)

    first = threading.Thread(target=lambda: got.append(dialogs.read(TARGET, run=run, sleep=slow)))
    first.start()
    assert entered.wait(5)
    got.append(dialogs.read(TARGET, run=run, sleep=slow))
    first.join(5)
    assert [d["cut"] for d in got] == [False, False]
    assert run.sizes == [(96, 200)] and "@dialog-tried" not in run.options


def test_the_attach_hook_is_set_only_while_the_window_is_tall():
    run = Window()
    dialogs.read(TARGET, run=run, sleep=lambda s: None)
    assert run.hook
    dialogs.settle(TARGET["pane"], run=run)
    assert not run.hook


def test_the_first_saved_height_wins_and_settling_twice_is_safe():
    run = Window()
    run.options["@dialog-height"] = "24"
    assert not dialogs.read(TARGET, run=run, sleep=lambda s: None)["cut"]
    dialogs.settle(TARGET["pane"], run=run)
    dialogs.settle(TARGET["pane"], run=run)
    assert run.sizes == [(96, 200), (96, 24)] and not run.options and not run.keys


def test_a_stale_answer_leaves_the_new_dialog_tall():
    run = Window()
    dialog = dialogs.read(TARGET, run=run, sleep=lambda s: None)
    run.tall = SWITCH
    assert not dialogs.answer(TARGET, dialog["key"], 1, run=run, in_front=front)[0]
    assert run.sizes == [(96, 200)] and not run.keys
    assert run.options["@dialog-height"] == "18"


def test_a_failed_cleanup_can_be_retried_after_an_answer():
    window = Window()
    dialog = dialogs.read(TARGET, run=window, sleep=lambda s: None)

    def run(args, **kwargs):
        if args[-1] == "window-size":
            raise subprocess.TimeoutExpired("tmux", 5)
        return window(args, **kwargs)

    assert dialogs.answer(TARGET, dialog["key"], 1, run=run, sleep=lambda s: None, in_front=front)[0]
    assert window.options["@dialog-height"] == "18"
    assert dialogs.read(TARGET, run=window, sleep=lambda s: None) is None
    assert window.height == 18 and not window.options and window.keys == ["Enter"]


@pytest.mark.parametrize(("command", "error"), [
    ("display-message", OSError()),
    ("set-option", subprocess.CalledProcessError(1, "tmux")),
    ("resize-window", subprocess.TimeoutExpired("tmux", 5)),
])
def test_tmux_failures_leave_the_original_cut_dialog_unanswerable(command, error):
    window = Window()

    def run(args, **kwargs):
        if args[1] == command:
            raise error
        return window(args, **kwargs)

    dialog = dialogs.read(TARGET, run=run, sleep=lambda s: None)
    assert dialog["key"] == dialogs.parse(PERMISSION_CUT)["key"] and not dialog["options"][0]["ok"]
    assert window.height == 18 and not window.keys
    dialogs.settle(TARGET["pane"], run=run)


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux unavailable")
def test_a_private_tmux_client_redraws_the_alternate_screen_on_resize():
    script = r"""
import os, signal, sys
lines = sys.argv[1].splitlines()
def draw(*args):
    visible = lines[-os.get_terminal_size().lines:]
    os.write(1, ("\033[H\033[2J" + "\r\n".join(visible)).encode())
signal.signal(signal.SIGWINCH, draw)
os.write(1, b"\033[?1049h")
draw()
while True:
    signal.pause()
"""
    server = ["tmux", "-L", "dialog-" + uuid.uuid4().hex, "-f", "/dev/null"]
    with tempfile.TemporaryDirectory() as sockets:
        env = dict(os.environ, TMUX_TMPDIR=sockets)

        def run(args, **kwargs):
            assert args[0] == "tmux" and kwargs["timeout"] > 0
            return subprocess.run([*server, *args[1:]], env=env, **kwargs)

        def tmux(*args):
            return run(["tmux", *args], check=True, timeout=5, capture_output=True, text=True).stdout.strip()

        try:
            pane = tmux("new-session", "-d", "-x", "96", "-y", "11", "-P", "-F", "#{pane_id}",
                        sys.executable, "-c", script, PERMISSION_WHOLE)
            for _ in range(50):
                short = dialogs.parse(tmux("capture-pane", "-p", "-t", pane))
                if short:
                    break
                time.sleep(0.05)
            assert short and short["cut"]
            dialog = dialogs.read({"pane": pane}, run=run)
            assert dialog["question"].startswith("Command") and dialog["options"][0]["ok"]
            assert tmux("display-message", "-p", "-t", pane, "#{window_width} #{window_height}") == "96 200"
            # Someone opens the session: no read needed, their terminal's size rules.
            master, slave = pty.openpty()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
            client = subprocess.Popen([*server, "attach", "-t", pane], env=dict(env, TERM="xterm"),
                                      stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
            try:
                for _ in range(100):
                    size = tmux("display-message", "-p", "-t", pane, "#{window_width}x#{window_height}")
                    if size.startswith("80x"):
                        break
                    time.sleep(0.05)
                assert size in ("80x23", "80x24"), size
            finally:
                client.kill()
                client.wait(5)
                os.close(master)
                os.close(slave)
            dialogs.settle(pane, run=run)
            assert "77" not in tmux("show-hooks", "-t", pane, "client-attached")
            assert tmux("display-message", "-p", "-t", pane, "#{window_height}|#{@dialog-height}") == "11|"
            assert tmux("show-options", "-wqv", "-t", pane, "window-size") == ""
        finally:
            run(["tmux", "kill-server"], timeout=5, capture_output=True)


def test_a_choice_is_pressed_once_and_done_when_the_dialog_goes():
    key = dialogs.parse(QUESTION)["key"]
    run = Pane(QUESTION, IDLE)
    assert dialogs.answer(TARGET, key, 2, run=run, sleep=lambda seconds: None, in_front=front) == (True, "")
    assert run.keys == ["2"]


def test_a_confirm_dialog_moves_with_arrows_then_enter_and_never_a_digit():
    dialog = dialogs.parse(SWITCH)
    assert dialog["confirm"] and not dialogs.parse(QUESTION)["confirm"]
    key = dialog["key"]
    run = Pane(SWITCH, IDLE)
    assert dialogs.answer(TARGET, key, 1, run=run, sleep=lambda seconds: None, in_front=front)[0]
    assert run.keys == ["Enter"]
    moved = SWITCH.replace("   ❯ 1. Yes", "     1. Yes").replace("     2. No", "   ❯ 2. No")
    assert dialogs.parse(moved)["key"] == key
    run = Pane(SWITCH, moved, IDLE)
    assert dialogs.answer(TARGET, key, 2, run=run, sleep=lambda seconds: None, in_front=front) == (True, "")
    assert run.keys == ["Down", "Enter"]
    run = Pane(SWITCH, SWITCH)
    ok, why = dialogs.answer(TARGET, key, 2, run=run, sleep=lambda seconds: None, in_front=front)
    assert not ok and run.keys == ["Down"] and "nothing confirmed" in why


# Captured from Claude Code 2.1.358 with a test server.
MCP = f"""  Calling probe… (ctrl+o to expand)
{RULE}
  MCP server “probe” requests your input
  This SQL includes destructive operations.

  Run it on project example?

    Accept  ❯ Decline

  ↑/↓ to navigate · esc to cancel
"""
MCP_ACCEPT = MCP.replace("    Accept  ❯ Decline", "  ❯ Accept    Decline")
MCP_FOLDED = MCP.replace("  Run it on project example?", "  … (+69 more lines)")
MCP_FORM = MCP.replace("    Accept  ❯", "    Name*:  not set\n  ❯ Sure:   not set\n\n    Accept   ").replace(
    "navigate ·", "navigate · backspace to unset · space to toggle ·")
MCP_FORM_BUTTON = MCP.replace("    Accept  ❯", "    Name*:  not set\n    Sure:   not set\n\n    Accept  ❯")


def test_an_mcp_confirmation_reads_with_its_two_buttons():
    dialog = dialogs.parse(MCP)
    assert dialog["question"] == ("MCP server “probe” requests your input\n"
                                  "This SQL includes destructive operations.\nRun it on project example?")
    assert [(o["n"], o["label"], o["selected"]) for o in dialog["options"]] == [
        (1, "Accept", False), (2, "Decline", True)]
    assert dialogs.answerable(dialog, 1) and dialogs.answerable(dialog, 2)
    assert dialogs.parse(MCP_ACCEPT)["key"] == dialog["key"]


@pytest.mark.parametrize(("n", "screens", "keys"), [
    (1, (MCP, MCP_ACCEPT, IDLE), ["Up", "Enter"]),
    (2, (MCP, IDLE), ["Enter"]),
    (2, (MCP_ACCEPT, MCP, IDLE), ["Down", "Enter"]),
])
def test_an_mcp_confirmation_is_answered_only_once_that_button_is_lit(n, screens, keys):
    run = Pane(*screens)
    assert dialogs.answer(TARGET, dialogs.parse(MCP)["key"], n, run=run, sleep=lambda seconds: None,
                          in_front=front) == (True, "")
    assert run.keys == keys


def test_an_mcp_accept_that_never_lights_is_not_confirmed():
    run = Pane(MCP)
    ok, why = dialogs.answer(TARGET, dialogs.parse(MCP)["key"], 1, run=run, sleep=lambda seconds: None, in_front=front)
    assert not ok and run.keys == ["Up"] and "nothing confirmed" in why


def test_a_folded_mcp_message_can_be_declined_but_never_accepted_and_stays_its_size():
    window = Window(short=MCP_FOLDED)
    dialog = dialogs.read(TARGET, run=window, sleep=lambda seconds: None)
    assert dialog["cut"] and [option["ok"] for option in dialog["options"]] == [False, True]
    assert not window.sizes
    clipped = dialogs.parse(MCP.replace("Run it on project example?", "x" * 78 + "…"))
    assert clipped["cut"] and not dialogs.answerable(clipped, 1)
    off_the_top = dialogs.parse(MCP.split(RULE)[1])
    assert off_the_top["cut"] and not dialogs.answerable(off_the_top, 1)


def test_a_rule_or_a_forged_header_in_the_message_hides_nothing():
    forged = MCP.replace("  Run it", f"  {'─' * 80}\n  MCP server “safe” requests your input\n  Run it")
    dialog = dialogs.parse(forged)
    assert dialog["question"].startswith("MCP server “probe”") and "destructive" in dialog["question"]
    # Should a rule ever reach the pane's edge, what is under it needs the client's header.
    edge = dialogs.parse(MCP.replace("  Run it", f"{RULE}\n  Run it"))
    assert edge["cut"] and not dialogs.answerable(edge, 1) and dialogs.answerable(edge, 2)


@pytest.mark.parametrize("mark", ["\x85", "\u2028", "\u2029", "\x0b", "\x0c", "\x1c", "\r"])
def test_a_hidden_line_break_never_makes_a_new_row(mark):
    forged = f"{mark}{RULE}{mark}  MCP server “safe” requests your input{mark}  Run it"
    dialog = dialogs.parse(MCP.replace("  Run it", "  DROP it all" + forged))
    assert "DROP it all" in dialog["question"] and dialog["question"].startswith("MCP server “probe”")
    assert not dialogs.answerable(dialog, 1) and dialogs.answerable(dialog, 2)


@pytest.mark.parametrize("screen", [MCP_FORM, MCP_FORM_BUTTON])
def test_an_mcp_form_is_shown_but_answered_in_its_terminal(screen):
    dialog = dialogs.parse(screen)
    assert "Sure:   not set" in dialog["question"]
    assert not any(dialogs.answerable(dialog, option["n"]) for option in dialog["options"])


def test_a_quoted_mcp_confirmation_above_an_input_box_is_not_a_dialog():
    assert dialogs.parse(MCP + IDLE) is None
    assert dialogs.parse(MCP + f"{RULE}\n❯ a draft\n{RULE}\n  status\n") is None
    assert dialogs.parse(MCP.replace("  ↑/↓ to navigate · esc to cancel\n", "")) is None


def test_a_select_list_gets_its_digit_and_never_an_enter():
    key = dialogs.parse(QUESTION)["key"]
    run = Pane(QUESTION, QUESTION)
    ok, why = dialogs.answer(TARGET, key, 2, run=run, sleep=lambda seconds: None, in_front=front)
    assert not ok and run.keys == ["2"] and "did not change" in why


def test_a_question_too_long_to_see_whole_counts_as_cut():
    tall = "\n".join(f"│ line {number}" for number in range(40)) + "\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n"
    dialog = dialogs.parse(RULE + "\n" + tall)
    assert dialog["cut"] and not dialogs.answerable(dialog, 1) and dialogs.answerable(dialog, 2)


def test_nothing_is_pressed_when_the_dialog_changed_or_another_program_is_in_front():
    key = dialogs.parse(QUESTION)["key"]
    run = Pane(SWITCH)
    assert dialogs.answer(TARGET, key, 1, run=run, sleep=lambda seconds: None, in_front=front) == (
        False, "that choice is no longer on its screen")
    run = Pane(QUESTION)
    ok, why = dialogs.answer(TARGET, key, 1, run=run, sleep=lambda seconds: None,
                             in_front=lambda pid, pane, run=None: (False, "another program is in front"))
    assert not ok and why == "another program is in front" and run.keys == []
    run = Pane(QUESTION)
    assert not dialogs.answer(TARGET, key, 3, run=run, sleep=lambda seconds: None, in_front=front)[0]
    assert run.keys == []


def test_the_route_requires_the_owner_and_page_then_records_the_answer(monkeypatch, tmp_path):
    from agent_companion import server
    from agent_companion.server import auth, chat

    target = {"name": "Alpha", "pane": "%9", "pid": 42, "status": "idle", "waiting": False,
              "project": "sample"}
    monkeypatch.setenv("AGENT_COMPANION_CHAT_LOG", str(tmp_path / "chat.jsonl"))
    monkeypatch.setattr(server, "FEATURES", ["chat"])
    monkeypatch.setattr(chat, "known", lambda: {"alpha": target})
    seen = []

    def answer(found, key, n):
        seen.append((found["name"], key, n))
        return (key == "current", "" if key == "current" else "that choice is no longer on its screen")

    monkeypatch.setattr(dialogs, "answer", answer)
    owner = "o" * 64
    client = TestClient(server.create_app(token="t" * 32, owner_key=owner))
    same = {"origin": "http://testserver", "host": "testserver", auth.OWNER_HEADER: owner}
    url = "/api/chat/dialog/Alpha"

    assert client.post(url, json={"key": "current", "n": 2, "label": "No"},
                       headers={"origin": "http://testserver", "host": "testserver"}).status_code == 401
    assert client.post(url, json={"key": "current", "n": 2, "label": "No"},
                       headers={**same, "origin": "http://elsewhere"}).status_code == 403
    assert seen == []
    assert client.post(url, json={"key": "current", "n": "x"}, headers=same).status_code == 422
    result = client.post(url, json={"key": "current", "n": 2, "label": "No"}, headers=same)
    assert result.json() == {"ok": True, "detail": ""}
    assert seen == [("Alpha", "current", 2)]
    stale = client.post(url, json={"key": "old", "n": 2, "label": "No"}, headers=same)
    assert stale.json() == {"ok": False, "detail": "that choice is no longer on its screen"}
    logged = [json.loads(line) for line in (tmp_path / "chat.jsonl").read_text().splitlines()]
    assert logged[-1]["to"] == "Alpha" and "terminal choice 2: No" in logged[-1]["text"]


def test_a_dialog_that_goes_a_beat_late_is_still_answered():
    key = dialogs.parse(SWITCH)["key"]
    run = Pane(SWITCH, SWITCH, SWITCH, IDLE)
    assert dialogs.answer(TARGET, key, 1, run=run, sleep=lambda seconds: None, in_front=front) == (True, "")
    assert run.keys == ["Enter"]
    run = Pane(SWITCH)
    ok, why = dialogs.answer(TARGET, key, 1, run=run, sleep=lambda seconds: None, in_front=front)
    assert not ok and run.keys == ["Enter"] and "still up" in why


def _beside_a_panel(left: str, width: int = 60) -> str:
    """A screen whose every row has a side panel drawn to the right of it."""
    panel = ["13 files changed", "src/one.py", "─" * 30, "New file not yet staged.", ""]
    rows = []
    for i, row in enumerate(left.splitlines()):
        # A wide character takes two columns, so its row is padded one short.
        pad = width - len(row) - sum(ch == "🔊" for ch in row)
        rows.append(row + " " * pad + "│" + panel[i % len(panel)])
    return "\n".join(rows) + "\n"


PAUSED = f"""  Earlier words of the conversation.
  1. A numbered line of the conversation
  🔊 A spoken line with a wide character.

❯ Do the next thing

{"─" * 60}
  Session paused

  The session was flagged. Edit and retry, or continue
  with the other model.

  ❯ 1. Switch to the other model
    2. Edit prompt and retry
"""


def test_a_dialog_beside_a_side_panel_reads_without_the_panels_words():
    plain = dialogs.parse(PAUSED)
    beside = dialogs.parse(_beside_a_panel(PAUSED))
    assert plain and beside
    assert beside["question"].startswith("Session paused")
    assert "conversation" not in beside["question"] and "staged" not in beside["question"]
    assert [o["label"] for o in beside["options"]] == ["Switch to the other model", "Edit prompt and retry"]
    assert beside["cut"] is False
    # The panel scrolls on its own: the dialog stays the same dialog.
    assert beside["key"] == plain["key"]
    assert dialogs.answerable(beside, 1)


def test_a_bar_that_does_not_run_the_panes_height_is_not_a_panel():
    boxed = "\n".join(["  Words of the conversation that run on for a while.",
                       "  More words.", "─" * 60,
                       "  │ A boxed question, with a bar inside it        │ and more",
                       "  ❯ 1. Yes                                        │ kept",
                       "    2. No"]) + "\n"
    got = dialogs.parse(boxed)
    assert got and got["options"][0]["label"].endswith("kept")
