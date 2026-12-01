#!/usr/bin/env python3
"""medit - terminal editor for macOS (should also work on Linux Wayland (Python 3.11+)).

Usage: python3 medit.py [FILE]
Install: python3 -m pip install prompt_toolkit pygments
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib

from prompt_toolkit.application import Application
from prompt_toolkit.application.current import get_app
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition, has_focus
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.lexers import PygmentsLexer
from prompt_toolkit.mouse_events import MouseEventType
from prompt_toolkit.search import SearchDirection, start_search, stop_search
from prompt_toolkit.selection import SelectionState, SelectionType
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import SearchToolbar, TextArea
from pygments.lexers import BibTeXLexer, CppLexer, PythonLexer, TexLexer


DEFAULT_KEYS = {
    "save": "c-s",
    "save_as": "c-o",
    "exit": "c-x",
    "quit": "c-q",
    "copy": "c-c",
    "paste": "c-v",
    "cut": "c-k",
    "select_all": "c-a",
    "undo": "c-u",
    "redo": "c-y",
    "find": "c-f",
    "go_to_line": "c-l",
    "replace": "c-r",
    "replace_all": "c-r a",
    "find_next": "s-down",
    "find_previous": "s-up",
}
INDENT_WIDTH = 4  # Indentation uses spaces; existing indentation is preserved.
AUTO_BRACKETS = True  # Set to False to disable auto-pairs.
SMART_INDENT = True  # Set to False to use ordinary Enter behavior.
CONFIG_PATH = Path.home() / ".config" / "medit" / "config.toml"


class ClipboardError(Exception):
    pass


class SystemClipboard:
    """Access the local desktop clipboard, not a remote SSH clipboard."""

    def __init__(self) -> None:
        if sys.platform == "darwin":
            self.write_cmd = ["pbcopy"]
            self.read_cmd = ["pbpaste"]
            self.install_hint = "macOS normally includes pbcopy and pbpaste"
        elif sys.platform.startswith("linux"):
            self.write_cmd = ["wl-copy", "--type", "text/plain"]
            self.read_cmd = ["wl-paste", "--no-newline"]
            self.install_hint = "Install wl-clipboard (wl-copy / wl-paste)"
        else:
            raise ClipboardError("Only macOS and Linux Wayland are supported")

    def _run(self, command: list[str], data: bytes | None = None) -> bytes:
        if shutil.which(command[0]) is None:
            raise ClipboardError(f"Missing {command[0]}. {self.install_hint}")
        try:
            return subprocess.run(
                command, input=data, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, check=True, timeout=3,
            ).stdout
        except (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
            detail = ""
            if isinstance(exc, subprocess.CalledProcessError):
                detail = (exc.stderr or b"").decode("utf-8", "replace").strip()
            raise ClipboardError(detail or f"Clipboard command failed: {command[0]}") from exc

    def copy(self, text: str) -> None:
        self._run(self.write_cmd, text.encode("utf-8"))

    def paste(self) -> str:
        return self._run(self.read_cmd).decode("utf-8").replace("\r\n", "\n")


def read_config(path: Path = CONFIG_PATH) -> dict[str, str]:
    keys = DEFAULT_KEYS.copy()
    # Retain existing user keybindings when upgrading from TinyEdit.
    if path == CONFIG_PATH and not path.exists():
        old_path = Path.home() / ".config" / "tinyedit" / "config.toml"
        if old_path.exists():
            path = old_path
    if path.exists():
        with path.open("rb") as file:
            parsed = tomllib.load(file)
        overrides = parsed.get("keys", {})
        if not isinstance(overrides, dict):
            raise ValueError("Config section [keys] must be a table")
        for action, key in overrides.items():
            if action not in keys or not isinstance(key, str) or not key.strip():
                raise ValueError(f"Invalid keybinding for {action!r}")
            # Migrate shortcuts from older Medit releases.
            legacy = {
                "cut": ("c-x", "c-k"), "undo": ("c-z", "c-u"),
                "redo": ("c-r", "c-y"),
            }
            value = key.strip()
            # Old Medit used Ctrl+X for Save As; now it exits as in nano.
            if action == "save_as" and value == "c-x":
                value = "c-o"
            if action in legacy and value == legacy[action][0]:
                value = legacy[action][1]
            keys[action] = value
    if len(set(keys.values())) != len(keys):
        raise ValueError("Duplicate keybindings in configuration")
    return keys


def language_for_path(path: Path | None) -> str:
    """Return the editing mode for this document."""
    ext = path.suffix.lower() if path else ""
    if ext in {".py", ".pyw", ".pyi"}:
        return "python"
    if ext in {".cpp", ".cc", ".cxx", ".c++", ".hpp", ".h", ".hh",
               ".hxx", ".h++", ".ipp", ".tpp"}:
        return "cpp"
    if ext in {".tex", ".sty", ".cls", ".ltx"}:
        return "latex"
    if ext == ".bib":
        return "bibtex"
    return "text"


def lexer_for_path(path: Path | None):
    """Plain text stays uncolored; code and TeX get a Pygments lexer."""
    lexers = {
        "python": PythonLexer,
        "cpp": CppLexer,
        "latex": TexLexer,
        "bibtex": BibTeXLexer,
    }
    lexer_class = lexers.get(language_for_path(path))
    return PygmentsLexer(lexer_class) if lexer_class else None


def indentation_after_enter(language: str, before: str, after: str) -> tuple[str, bool]:
    """Calculate leading whitespace and whether a brace pair needs splitting.

    before/after are portions of the CURRENT line, separated at the cursor.
    These rules are intentionally small heuristics, not full language parsers.
    """
    leading = re.match(r"[ \t]*", before).group()
    code = before.strip()
    result = leading
    indent_more = False

    if language == "python":
        # Colon on a compound statement is a Python indentation cue.
        # Ignore inline comments, so `if ready:  # note` still works.
        head = before.split("#", 1)[0].strip()
        block = re.match(r"(?:async\s+)?(?:def|class|if|elif|else|for|while|try|except|finally|with|match|case)\b", head)
        indent_more = bool(block and head.endswith(":")) or before.rstrip().endswith(("(", "[", "{"))
    elif language == "cpp":
        indent_more = before.rstrip().endswith(("{", "(", "["))
        if code.startswith("}") and not indent_more:
            result = result[:-INDENT_WIDTH] if result.endswith(" " * INDENT_WIDTH) else result
    elif language == "latex":
        indent_more = bool(re.search(r"\\begin\{[^{}]+\}\s*$", before))
        if re.match(r"\\end\{[^{}]+\}", code):
            result = result[:-INDENT_WIDTH] if result.endswith(" " * INDENT_WIDTH) else result

    if indent_more:
        result += " " * INDENT_WIDTH

    # Between matching bracket pairs, create a blank line and move the
    # closing bracket to the previous indentation level.
    pairs = {"{": "}", "(": ")", "[": "]"}
    last = before.rstrip()[-1:]  # safe even for an empty line
    split_pair = (language in {"python", "cpp"} and last in pairs
                  and after.lstrip().startswith(pairs.get(last, "\0")))
    return result, split_pair


def file_signature(path: Path) -> tuple[int, int, int] | None:
    try:
        info = path.stat()
        return info.st_mtime_ns, info.st_size, info.st_ino
    except FileNotFoundError:
        return None


def load_file(path: Path) -> tuple[str, str, bool]:
    if not path.exists():
        return "", "\n", False
    data = path.read_bytes()
    if b"\x00" in data:
        raise ValueError("Binary file: NUL byte found")
    bom = data.startswith(b"\xef\xbb\xbf")
    text = data.decode("utf-8-sig" if bom else "utf-8")
    newline = "\r\n" if "\r\n" in text else "\n"
    return text.replace("\r\n", "\n"), newline, bom


def atomic_write(path: Path, text: str, newline: str, bom: bool) -> None:
    """Save using a temporary file, then replace target on the same volume."""
    previous = path.stat() if path.exists() else None
    data = text.replace("\n", newline).encode("utf-8")
    if bom:
        data = b"\xef\xbb\xbf" + data
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent,
    )
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        if previous is not None:
            os.chmod(temp_name, stat.S_IMODE(previous.st_mode))
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


class Medit:
    def __init__(self, path: Path | None, keys: dict[str, str]):
        self.path = path.expanduser().resolve() if path else None
        if self.path is None:
            initial, self.newline, self.bom, self.signature = "", "\n", False, None
        else:
            initial, self.newline, self.bom = load_file(self.path)
            self.signature = file_signature(self.path)
        self.saved_text = initial
        self.language = language_for_path(self.path)
        self.message = "Ready"
        self.quit_armed = False
        self.internal_clipboard = ""
        self.clipboard = SystemClipboard()

        # Nano exit flow: Ctrl+X -> Y/N/Cancel -> filename -> save -> exit.
        # save_phase is None, 'exit_confirm', 'name', or 'confirm' (overwrite).
        self.save_phase: str | None = None
        self.exit_after_save = False
        self.save_candidate: Path | None = None
        self.save_candidate_signature: tuple[int, int, int] | None = None

        # Replace: both fields stay visible, and Enter can replace repeatedly.
        self.replace_phase: str | None = None  # None, 'find', or 'with'
        self.replace_mode_all = False
        self.goto_visible = False

        self.search = SearchToolbar(ignore_case=True)
        self.previous_find_text = ""
        self.editor = TextArea(
            text=initial, multiline=True, wrap_lines=False,
            line_numbers=True, scrollbar=True, focus_on_click=True,
            search_field=self.search, lexer=lexer_for_path(self.path),
        )
        self.editor.buffer.on_text_changed += self._on_text_changed

        # The built-in mouse handler only focuses an unfocused TextArea on
        # mouse-UP, which can miss a drag starting on an unfocused pane.
        original_mouse_handler = self.editor.control.mouse_handler

        def editor_mouse_handler(mouse_event):
            if mouse_event.event_type == MouseEventType.MOUSE_DOWN:
                # Clicking back into the document should close an open panel.
                # Especially important for Find: its search link must be
                # removed, not merely have its keyboard focus stolen.
                if self.app.layout.has_focus(self.search.control):
                    self._finish_find(None)
                elif self.replace_phase is not None:
                    self._close_replace(None)
                elif self.save_phase is not None:
                    self._cancel_save_as(None)
                elif self.goto_visible:
                    self._close_go_to_line(None)
                get_app().layout.current_control = self.editor.control
            return original_mouse_handler(mouse_event)

        self.editor.control.mouse_handler = editor_mouse_handler

        self.filename_input = TextArea(
            height=1, multiline=False, prompt=" Save as: ",
        )
        self.exit_confirmation_control = FormattedTextControl(
            text=lambda: " Save modified buffer?   [Y] Yes   [N] No   ^C Cancel",
            focusable=True,
        )
        self.exit_confirmation_window = Window(
            content=self.exit_confirmation_control, height=1,
        )
        self.save_confirmation_control = FormattedTextControl(
            text=self._save_confirmation_text, focusable=True,
        )
        self.save_confirmation_window = Window(
            content=self.save_confirmation_control, height=1,
        )
        self.replace_find_input = TextArea(
            height=1, multiline=False, prompt=" Find: ",
        )
        self.replace_with_input = TextArea(
            height=1, multiline=False, prompt=" Replace with: ",
        )
        self.replace_find_input.buffer.on_text_changed += self._on_replace_query_changed
        self.goto_input = TextArea(height=1, multiline=False, prompt=" Go to line: ")

        self.bindings = KeyBindings()
        editor_focus = has_focus(self.editor.buffer)
        search_focus = has_focus(self.search.control)
        save_name_focus = has_focus(self.filename_input.buffer)
        exit_confirm_focus = has_focus(self.exit_confirmation_control)
        save_confirm_focus = has_focus(self.save_confirmation_control)
        replace_find_focus = has_focus(self.replace_find_input.buffer)
        replace_with_focus = has_focus(self.replace_with_input.buffer)
        replace_focus = replace_find_focus | replace_with_focus
        goto_focus = has_focus(self.goto_input.buffer)
        any_focus = (editor_focus | search_focus | save_name_focus |
                     exit_confirm_focus | save_confirm_focus | replace_focus | goto_focus)

        for action, key in keys.items():
            if action in ("find_next", "find_previous"):
                enabled = Condition(self._can_navigate_search)
            elif action == "quit":
                enabled = any_focus
            elif action == "find":
                enabled = editor_focus | search_focus
            else:
                enabled = editor_focus
            self.bindings.add(
                *key.split(), filter=enabled,
                eager=action not in ("replace", "replace_all"),
                save_before=lambda event, action=action: action in ("cut", "paste"),
            )(getattr(self, f"do_{action}"))

        # On macOS Delete (the key above Return) emits Backspace.
        # Explicitly remove a selected region before deleting a character.
        for key in ("backspace", "delete", "c-h"):
            self.bindings.add(
                key, filter=editor_focus, eager=True,
                save_before=lambda event: not event.is_repeat,
            )(self._delete_with_selection)

        # Cross newline boundaries with the horizontal arrow keys.
        self.bindings.add("left", filter=editor_focus, eager=True)(self.do_move_left)
        self.bindings.add("right", filter=editor_focus, eager=True)(self.do_move_right)

        # Indent / outdent. Tab inserts spaces, or changes selected lines.
        # Shift+Tab is recognized as "s-tab" by prompt_toolkit.
        self.bindings.add("tab", filter=editor_focus, eager=True)(self.do_indent)
        self.bindings.add("s-tab", filter=editor_focus, eager=True)(self.do_outdent)

        # Smart Enter and automatic bracket insertion only affect the editor.
        self.bindings.add("enter", filter=editor_focus, eager=True)(self.do_smart_enter)
        for opener in "([{\"'":
            self.bindings.add(opener, filter=editor_focus, eager=True)(self.do_auto_pair)
        for closer in ")]}":
            self.bindings.add(closer, filter=editor_focus, eager=True)(self.do_close_bracket)

        # Line-number popup, usable while editing (not inside another prompt).
        self.bindings.add("enter", filter=goto_focus, eager=True)(self._accept_go_to_line)
        self.bindings.add("escape", filter=goto_focus, eager=True)(self._close_go_to_line)
        self.bindings.add("c-g", filter=goto_focus, eager=True)(self._close_go_to_line)

        # Native Find: Enter accepts; Esc/Ctrl+G cancels; both return focus.
        self.bindings.add("enter", filter=search_focus, eager=True)(self._finish_find)
        self.bindings.add("escape", filter=search_focus, eager=True)(self._cancel_find)
        self.bindings.add("c-g", filter=search_focus, eager=True)(self._cancel_find)

        # Nano exit: modified text -> save? Y/N/^C (Esc cancels too).
        for key in ("y", "Y"):
            self.bindings.add(key, filter=exit_confirm_focus, eager=True)(self._exit_save_yes)
        for key in ("n", "N"):
            self.bindings.add(key, filter=exit_confirm_focus, eager=True)(self._exit_save_no)
        for key in ("c-c", "escape", "c-g"):
            self.bindings.add(key, filter=exit_confirm_focus, eager=True)(self._cancel_save_as)

        # Write Out: Enter accepts filename; existing other targets ask overwrite Y/N.
        self.bindings.add("enter", filter=save_name_focus, eager=True)(self._ask_save_confirmation)
        for key in ("c-c", "escape", "c-g"):
            self.bindings.add(key, filter=save_name_focus, eager=True)(self._cancel_save_as)
        for key in ("y", "Y"):
            self.bindings.add(key, filter=save_confirm_focus, eager=True)(self._confirm_save_yes)
        for key in ("n", "N"):
            self.bindings.add(key, filter=save_confirm_focus, eager=True)(self._confirm_save_no)
        for key in ("c-c", "escape", "c-g"):
            self.bindings.add(key, filter=save_confirm_focus, eager=True)(self._cancel_save_as)

        # Replacement panel: Tab/Enter moves Find -> Replace With.
        # Enter in Replace With performs next replacement (or all).
        for key in ("enter", "tab"):
            self.bindings.add(key, filter=replace_find_focus, eager=True)(self._go_to_replacement)
        self.bindings.add("tab", filter=replace_with_focus, eager=True)(self._focus_replace_find)
        self.bindings.add("s-tab", filter=replace_with_focus, eager=True)(self._focus_replace_find)
        self.bindings.add("enter", filter=replace_with_focus, eager=True)(self._commit_replace)
        self.bindings.add("escape", filter=replace_focus, eager=True)(self._close_replace)
        self.bindings.add("c-g", filter=replace_focus, eager=True)(self._close_replace)
        # A second Ctrl+R is an easy way to leave Replace mode.
        self.bindings.add("c-r", filter=replace_focus, eager=True)(self._close_replace)

        # Emergency fallbacks for terminals that intercept Ctrl+S or Ctrl+Q.
        self.bindings.add("f2", filter=editor_focus)(self.do_save)
        self.bindings.add("f10", filter=any_focus)(self.do_quit)
        self.bindings.add("f3", filter=Condition(self._can_navigate_search))(self.do_find_next)
        self.bindings.add("f4", filter=Condition(self._can_navigate_search))(self.do_find_previous)

        self.status = Window(
            content=FormattedTextControl(self._status_text),
            height=1, style="class:status",
        )
        self.help_line = Window(
            content=FormattedTextControl(lambda: [
                ("class:help", " ^X Exit  ^O Write Out  ^S Save  ^Q Quit  ^F Find  ^R Rep  ^L Line  Tab / S-Tab")
            ]), height=1,
        )

        def show_when(test):
            return Condition(test)

        self.app = Application(
            layout=Layout(
                HSplit([
                    self.editor, self.search,
                    ConditionalContainer(self.exit_confirmation_window, show_when(lambda: self.save_phase == "exit_confirm")),
                    ConditionalContainer(self.filename_input, show_when(lambda: self.save_phase == "name")),
                    ConditionalContainer(self.save_confirmation_window, show_when(lambda: self.save_phase == "confirm")),
                    ConditionalContainer(self.replace_find_input, show_when(lambda: self.replace_phase is not None)),
                    ConditionalContainer(self.replace_with_input, show_when(lambda: self.replace_phase is not None)),
                    ConditionalContainer(self.goto_input, show_when(lambda: self.goto_visible)),
                    self.status, self.help_line,
                ]),
                focused_element=self.editor,
            ),
            key_bindings=self.bindings,
            full_screen=True, mouse_support=True,
            style=Style.from_dict({
                "status": "reverse",
                "help": "fg:#a0a0a0",
                "search-toolbar": "bg:#303030 #ffffff",
                "search-toolbar.prompt": "bold",
                "pygments.keyword": "fg:#ffad66 bold",
                "pygments.keyword.type": "fg:#8be9fd bold",
                "pygments.keyword.namespace": "fg:#ffad66 bold",
                "pygments.name.builtin": "fg:#8be9fd",
                "pygments.name.function": "fg:#80c7ff",
                "pygments.name.class": "fg:#80c7ff bold",
                "pygments.name.decorator": "fg:#bd93f9",
                "pygments.string": "fg:#a7d987",
                "pygments.string.doc": "fg:#a7d987 italic",
                "pygments.comment": "fg:#8495a7 italic",
                "pygments.number": "fg:#bd93f9",
                "pygments.operator": "fg:#ffad66",
                "pygments.name.label": "fg:#80c7ff",
                "pygments.name.entity": "fg:#8be9fd",
                "pygments.generic.heading": "fg:#80c7ff bold",
                "pygments.comment.preproc": "fg:#bd93f9",
            }),
        )
        # Disambiguate Ctrl+R (one) from Ctrl+R then A (all).
        self.app.timeoutlen = 0.45

    def _on_text_changed(self, _buffer) -> None:
        self.quit_armed = False

    def _on_replace_query_changed(self, _buffer) -> None:
        if self.replace_phase is not None:
            self.editor.control.search_state.text = self.replace_find_input.text
            self.app.invalidate()

    def _message(self, text: str) -> None:
        self.message = text
        self.app.invalidate()

    def _status_text(self):
        doc = self.editor.document
        marked = "*" if self.editor.text != self.saved_text else " "
        name = str(self.path) if self.path is not None else "[Untitled]"
        return [("", f" {name}{marked} | {self.language.upper()} | "
                     f"Ln {doc.cursor_position_row + 1}, "
                     f"Col {doc.cursor_position_col + 1} | {self.message}")]

    def _save_confirmation_text(self):
        if self.save_candidate is None:
            return ""
        return [("", f" File exists: {self.save_candidate}. Overwrite?"
                      "  [Y] Yes / [N] No / ^C Cancel")]

    def _write_to(self, target: Path, expected_signature: tuple[int, int, int] | None) -> bool:
        try:
            if file_signature(target) != expected_signature:
                self._message("NOT SAVED: File changed on disk; review filename again")
                return False
            atomic_write(target, self.editor.text, self.newline, self.bom)
            self.path = target
            self.editor.lexer = lexer_for_path(target)
            self.language = language_for_path(target)
            self.signature = file_signature(target)
            self.saved_text = self.editor.text
            self.quit_armed = False
            self._message(f"Saved {target.name}")
            return True
        except (OSError, UnicodeError) as exc:
            self._message(f"Save failed: {exc}")
            return False

    def _finish_saving(self) -> None:
        """Successful Write Out exits only if Ctrl+X initiated it."""
        should_exit = self.exit_after_save
        self.save_phase = None
        self.save_candidate = None
        self.save_candidate_signature = None
        self.exit_after_save = False
        if should_exit:
            self.app.exit()
        else:
            self.app.layout.focus(self.editor)

    def do_save(self, event) -> None:
        """Ctrl+S: write directly if named, otherwise request a filename."""
        if self.path is None:
            self.do_save_as(event)
        else:
            self._write_to(self.path, self.signature)

    def _start_filename_prompt(self, *, exit_after_save: bool) -> None:
        self.exit_after_save = exit_after_save
        self.filename_input.text = str(self.path) if self.path else ""
        self.save_candidate = None
        self.save_candidate_signature = None
        self.save_phase = "name"
        self.app.layout.focus(self.filename_input)
        self.filename_input.buffer.cursor_position = len(self.filename_input.text)
        self._message("File Name to Write: Enter saves; ^C cancels")

    def do_save_as(self, event) -> None:
        """Ctrl+O: Nano Write Out; save without exiting."""
        self._start_filename_prompt(exit_after_save=False)

    def do_exit(self, event) -> None:
        """Ctrl+X: Nano-style exit, with Save modified buffer? if needed."""
        if self.editor.text == self.saved_text:
            self.app.exit()
            return
        self.exit_after_save = False
        self.save_phase = "exit_confirm"
        self.app.layout.focus(self.exit_confirmation_control)
        self._message("Save modified buffer?   Y Yes   N No   ^C Cancel")

    def _exit_save_yes(self, event) -> None:
        self._start_filename_prompt(exit_after_save=True)

    def _exit_save_no(self, event) -> None:
        self.app.exit()

    def _ask_save_confirmation(self, event) -> None:
        """Enter writes immediately, unless overwriting a different file."""
        name = self.filename_input.text.strip()
        if not name:
            self._message("Enter a filename first")
            return
        try:
            target = Path(name).expanduser().resolve()
            if target.is_dir():
                self._message("That's a directory; enter a filename")
                return
            # Existing current file is saved directly; external changes are
            # still rejected using the original signature.
            if target == self.path:
                if self._write_to(target, self.signature):
                    self._finish_saving()
                return

            signature = file_signature(target)
            if signature is not None:
                self.save_candidate = target
                self.save_candidate_signature = signature
                self.save_phase = "confirm"
                self.app.layout.focus(self.save_confirmation_control)
                self._message("Overwrite existing file? Y Yes / N No / ^C Cancel")
                return

            if self._write_to(target, None):
                self._finish_saving()
        except (OSError, ValueError) as exc:
            self._message(f"Invalid filename: {exc}")

    def _confirm_save_yes(self, event) -> None:
        target = self.save_candidate
        if target is None:
            return
        # Recheck just before overwriting to avoid stale confirmation.
        if self._write_to(target, self.save_candidate_signature):
            self._finish_saving()
        else:
            self.save_phase = "name"
            self.app.layout.focus(self.filename_input)

    def _confirm_save_no(self, event) -> None:
        self.save_phase = "name"
        self.save_candidate = None
        self.save_candidate_signature = None
        self.app.layout.focus(self.filename_input)
        self._message("Not overwritten. Edit filename; ^C cancels")

    def _cancel_save_as(self, event) -> None:
        """Cancel exit or filename prompt without losing the editor buffer."""
        self.save_phase = None
        self.save_candidate = None
        self.save_candidate_signature = None
        self.exit_after_save = False
        self.app.layout.focus(self.editor)
        self._message("Cancelled; back in editor")

    def do_quit(self, event) -> None:
        """Legacy Ctrl+Q remains available as a separate shortcut."""
        if self.editor.text != self.saved_text and not self.quit_armed:
            self.quit_armed = True
            self._message("Unsaved changes! Ctrl+Q again to discard and quit")
        else:
            event.app.exit()

    def do_move_left(self, event) -> None:
        """At column 1, Left crosses the newline to the preceding line."""
        buffer = self.editor.buffer
        if buffer.selection_state is not None:
            start, _end = buffer.document.selection_range()
            buffer.exit_selection()
            buffer.cursor_position = start
        elif buffer.cursor_position > 0:
            buffer.cursor_position -= 1

    def do_move_right(self, event) -> None:
        """At a line end, Right crosses into the following line."""
        buffer = self.editor.buffer
        if buffer.selection_state is not None:
            _start, end = buffer.document.selection_range()
            buffer.exit_selection()
            buffer.cursor_position = end
        elif buffer.cursor_position < len(buffer.text):
            buffer.cursor_position += 1

    def _delete_with_selection(self, event) -> None:
        buffer = self.editor.buffer
        if buffer.selection_state is not None:
            buffer.cut_selection()
        elif event.key_sequence[-1].key == "delete":
            buffer.delete(count=1)
        else:
            # Backspace between empty auto-paired brackets deletes both.
            position = buffer.cursor_position
            if (AUTO_BRACKETS and 0 < position < len(buffer.text)
                and buffer.text[position - 1] in "([{\"'"
                and buffer.text[position] == self._matching_bracket(buffer.text[position - 1])):
                buffer.delete(count=1)
                buffer.delete_before_cursor(count=1)
            else:
                buffer.delete_before_cursor(count=1)

    def _transform_indentation(self, *, outdent: bool) -> None:
        """Indent/unindent touched lines as one undoable edit.

        When text is selected, operate on complete lines while retaining the
        selection. Otherwise Shift+Tab affects the current line.
        """
        buffer = self.editor.buffer
        doc = buffer.document
        original = buffer.text
        old_cursor = buffer.cursor_position
        selection = buffer.selection_state

        if selection is None and not outdent:
            # Spaces to the next tab stop at the cursor (4-space tabs).
            count = INDENT_WIDTH - (doc.cursor_position_col % INDENT_WIDTH)
            buffer.insert_text(" " * count)
            self._message(f"Inserted {count} spaces")
            return

        if selection is not None:
            anchor = selection.original_cursor_position
            start, end = sorted((anchor, old_cursor))
            first_row, _ = doc.translate_index_to_position(start)
            last_row, last_col = doc.translate_index_to_position(end)
            # A selection ending *at* the next line's start does not include
            # that line for indentation purposes.
            if last_col == 0 and end > start and last_row > first_row:
                last_row -= 1
        else:
            anchor = None
            first_row = last_row = doc.cursor_position_row

        # Each edit is (original line start position, chars removed, insertion).
        edits: list[tuple[int, int, str]] = []
        line_start = 0
        for row, line in enumerate(doc.lines):
            if first_row <= row <= last_row:
                if outdent:
                    # Remove at most one level, without deleting real code.
                    spaces = len(line) - len(line.lstrip(" "))
                    n = min(INDENT_WIDTH, spaces)
                    if n:
                        edits.append((line_start, n, ""))
                else:
                    edits.append((line_start, 0, " " * INDENT_WIDTH))
            line_start += len(line) + 1

        if not edits:
            self._message("No leading spaces to remove")
            return

        def translated_position(pos: int) -> int:
            shift = 0
            for begin, removed, added in edits:
                if pos < begin:
                    break
                if pos <= begin + removed:
                    return begin + shift + len(added)
                shift += len(added) - removed
            return pos + shift

        # Apply from last line upward, preserving original offsets.
        updated = original
        for begin, removed, added in reversed(edits):
            updated = updated[:begin] + added + updated[begin + removed:]

        new_cursor = translated_position(old_cursor)
        new_anchor = translated_position(anchor) if anchor is not None else None
        previous_selection_type = selection.type if selection is not None else None
        buffer.save_to_undo_stack()
        buffer.exit_selection()
        buffer.document = Document(updated, cursor_position=new_cursor)
        if new_anchor is not None and previous_selection_type is not None:
            buffer.selection_state = SelectionState(
                original_cursor_position=new_anchor, type=previous_selection_type,
            )
        self._message(
            f"{'Outdented' if outdent else 'Indented'} {len(edits)} line(s)"
        )

    def do_indent(self, event) -> None:
        self._transform_indentation(outdent=False)

    def do_outdent(self, event) -> None:
        self._transform_indentation(outdent=True)

    def do_copy(self, event) -> None:
        buffer = self.editor.buffer
        if buffer.selection_state is None:
            self._message("Select text with the mouse or Ctrl+A first")
            return
        # Unlike buffer.copy_selection(), this DOES NOT clear the selection.
        start, end = buffer.document.selection_range()
        selected = buffer.text[start:end]
        self.internal_clipboard = selected
        try:
            self.clipboard.copy(selected)
            self._message(f"Copied {len(selected)} characters to system clipboard")
        except ClipboardError as exc:
            self._message(f"Copied internally: {exc}")

    def do_cut(self, event) -> None:
        buffer = self.editor.buffer
        if buffer.selection_state is None:
            self._message("Select text first")
            return
        selected = buffer.cut_selection().text
        self.internal_clipboard = selected
        try:
            self.clipboard.copy(selected)
            self._message(f"Cut {len(selected)} characters to system clipboard")
        except ClipboardError as exc:
            self._message(f"Cut; internal clipboard only: {exc}")

    def do_paste(self, event) -> None:
        try:
            text = self.clipboard.paste()
            source = "system"
        except (ClipboardError, UnicodeError) as exc:
            text = self.internal_clipboard
            source = "internal"
            if not text:
                self._message(f"Paste failed: {exc}")
                return
        buffer = self.editor.buffer
        if buffer.selection_state is not None:
            buffer.cut_selection()
        buffer.insert_text(text)
        self._message(f"Pasted {len(text)} characters from {source} clipboard")

    def do_select_all(self, event) -> None:
        buffer = self.editor.buffer
        buffer.cursor_position = 0
        buffer.start_selection(selection_type=SelectionType.CHARACTERS)
        buffer.cursor_position = len(buffer.text)
        self._message("Selected all")

    def do_undo(self, event) -> None:
        self.editor.buffer.undo()
        self._message("Undo")

    def do_redo(self, event) -> None:
        self.editor.buffer.redo()
        self._message("Redo")

    # ------- Language-aware editing / go to line -------
    @staticmethod
    def _matching_bracket(char: str) -> str:
        return {"(": ")", "[": "]", "{": "}", "\"": "\"", "'": "'"}[char]

    def do_smart_enter(self, event) -> None:
        """Keep indentation, indent language blocks, split bracket pairs."""
        buffer = self.editor.buffer
        if buffer.selection_state is not None:
            buffer.cut_selection()
        if not SMART_INDENT:
            buffer.insert_text("\n")
            return
        doc = buffer.document
        before = doc.current_line_before_cursor
        after = doc.current_line_after_cursor
        indent, split_pair = indentation_after_enter(self.language, before, after)
        if split_pair:
            # `if (x) {|}` -> `if (x) {\n    |\n}`
            original_indent = re.match(r"[ \t]*", before).group()
            buffer.insert_text("\n" + indent + "\n" + original_indent)
            buffer.cursor_position -= len("\n" + original_indent)
        else:
            buffer.insert_text("\n" + indent)

    def do_auto_pair(self, event) -> None:
        """Insert an opening character, usually adding its closing mate."""
        char = event.key_sequence[-1].key
        buffer = self.editor.buffer
        closer = self._matching_bracket(char)

        if (not AUTO_BRACKETS or self.language == "text"
            or (self.language in {"latex", "bibtex"} and char in "\"'")):
            if buffer.selection_state is not None:
                buffer.cut_selection()
            buffer.insert_text(char)
            return

        # An opening character around selected text wraps that selection.
        if buffer.selection_state is not None:
            start, end = buffer.document.selection_range()
            original = buffer.text
            buffer.save_to_undo_stack()
            buffer.exit_selection()
            updated = original[:start] + char + original[start:end] + closer + original[end:]
            buffer.document = Document(updated, cursor_position=end + 2)
            return

        before = buffer.document.current_line_before_cursor
        after = buffer.document.current_line_after_cursor
        # Apostrophes inside words and escaped quote characters stay literal.
        is_quote = char in "\"'"
        if (is_quote and (before.endswith("\\") or
                          (before and (before[-1].isalnum() or before[-1] == "_")))):
            buffer.insert_text(char)
            return
        if is_quote and after and not (after[0].isspace() or after[0] in ")]},;:"):
            buffer.insert_text(char)
            return
        buffer.insert_text(char + closer)
        buffer.cursor_position -= 1

    def do_close_bracket(self, event) -> None:
        """Skip over auto-inserted close char; otherwise insert normally."""
        char = event.key_sequence[-1].key
        buffer = self.editor.buffer
        if buffer.selection_state is not None:
            buffer.cut_selection()
        if (AUTO_BRACKETS and self.language != "text"
            and buffer.text[buffer.cursor_position:buffer.cursor_position + 1] == char):
            buffer.cursor_position += 1
        else:
            buffer.insert_text(char)

    def do_go_to_line(self, event) -> None:
        self.goto_visible = True
        self.goto_input.text = ""
        self.app.layout.focus(self.goto_input)
        self._message("Enter line (or line:column); Esc/Ctrl+G cancels")

    def _close_go_to_line(self, event) -> None:
        self.goto_visible = False
        self.app.layout.focus(self.editor)
        self._message("Go to line closed")

    def _accept_go_to_line(self, event) -> None:
        value = self.goto_input.text.strip()
        match = re.fullmatch(r"(\d+)(?::(\d+))?", value)
        if match is None:
            self._message("Use a positive line number or line:column (e.g. 12:5)")
            return
        line = int(match.group(1))
        column = int(match.group(2)) if match.group(2) is not None else 1
        lines = self.editor.document.lines
        if line < 1 or line > len(lines) or column < 1:
            self._message(f"Line must be 1-{len(lines)} and column >= 1")
            return
        column = min(column, len(lines[line - 1]) + 1)
        # Document's translate_row_col_to_index expects zero-based arguments.
        new_position = self.editor.document.translate_row_col_to_index(line - 1, column - 1)
        self.editor.buffer.exit_selection()
        self.editor.buffer.cursor_position = new_position
        self.goto_visible = False
        self.app.layout.focus(self.editor)
        self._message(f"Go to line {line}, column {column}")

    # ------- Find -------
    def do_find(self, event) -> None:
        if self.app.layout.has_focus(self.search.control):
            self._finish_find(event)
            return
        self.previous_find_text = self.editor.control.search_state.text
        start_search(direction=SearchDirection.FORWARD)
        self._message("Find: Enter accepts; Esc/Ctrl+G exits; Shift+Up/Down navigates")

    def _finish_find(self, event) -> None:
        query = self.search.search_buffer.text
        if query:
            self.editor.control.search_state.text = query
        # stop_search returns focus without changing an explicitly navigated match.
        stop_search()
        self._message("Find closed; Shift+Up/Down jumps between matches")

    def _cancel_find(self, event) -> None:
        self.editor.control.search_state.text = self.previous_find_text
        stop_search()
        self._message("Find cancelled; back in editor")

    def _can_navigate_search(self) -> bool:
        if self.save_phase is not None:
            return False
        focused = self.app.layout.has_focus
        if self.replace_phase is not None:
            return (focused(self.replace_find_input) or focused(self.replace_with_input))
        if focused(self.search.control):
            return True
        return focused(self.editor) and bool(self.editor.control.search_state.text)

    def _navigate_search(self, forward: bool) -> None:
        focused = self.app.layout.has_focus
        if self.replace_phase is not None:
            query = self.replace_find_input.text
        elif focused(self.search.control):
            query = self.search.search_buffer.text
        else:
            query = self.editor.control.search_state.text
        if not query:
            self._message("Enter a search term first")
            return
        self.editor.control.search_state.text = query
        matches = list(re.finditer(re.escape(query), self.editor.text, re.IGNORECASE))
        if not matches:
            self._message(f"No matches for {query!r}")
            return
        positions = [match.start() for match in matches]
        cursor = self.editor.buffer.cursor_position
        if forward:
            selected = next((i for i, pos in enumerate(positions) if pos > cursor), 0)
        else:
            selected = next(
                (i for i in range(len(positions) - 1, -1, -1) if positions[i] < cursor),
                len(positions) - 1,
            )
        self.editor.buffer.exit_selection()
        self.editor.buffer.cursor_position = positions[selected]
        self._message(f"Match {selected + 1}/{len(matches)} for {query!r}")

    def do_find_next(self, event) -> None:
        self._navigate_search(forward=True)

    def do_find_previous(self, event) -> None:
        self._navigate_search(forward=False)

    # ------- Replace: both inputs remain visible -------
    def do_replace(self, event) -> None:
        self._open_replace(all_occurrences=False)

    def do_replace_all(self, event) -> None:
        self._open_replace(all_occurrences=True)

    def _open_replace(self, all_occurrences: bool) -> None:
        self.replace_mode_all = all_occurrences
        self.replace_phase = "find"
        query = self.editor.control.search_state.text or ""
        self.replace_find_input.text = query
        self.replace_find_input.buffer.cursor_position = len(query)
        self.replace_with_input.text = ""
        self.app.layout.focus(self.replace_find_input)
        mode = "ALL" if all_occurrences else "NEXT"
        self._message(f"Replace {mode}: Find -> Enter/Tab -> With -> Enter; Esc/Ctrl+G/Ctrl+R closes")

    def _go_to_replacement(self, event) -> None:
        if not self.replace_find_input.text:
            self._message("Enter text to find first")
            return
        self.replace_phase = "with"
        self.app.layout.focus(self.replace_with_input)
        self._message("Enter replaces; Tab edits Find; Shift+arrows navigate; Esc/Ctrl+G/Ctrl+R closes")

    def _focus_replace_find(self, event) -> None:
        self.replace_phase = "find"
        self.app.layout.focus(self.replace_find_input)
        self._message("Edit Find; Enter/Tab returns to replacement")

    def _close_replace(self, event) -> None:
        self.replace_phase = None
        self.app.layout.focus(self.editor)
        self._message("Replace closed (completed replacements are kept; Ctrl+U undoes)")

    def _commit_replace(self, event) -> None:
        query = self.replace_find_input.text
        replacement = self.replace_with_input.text
        if not query:
            self._message("Enter text to find first")
            return
        buffer = self.editor.buffer
        original = buffer.text
        regex = re.compile(re.escape(query), re.IGNORECASE)
        if self.replace_mode_all:
            updated, count = regex.subn(lambda match: replacement, original)
            new_cursor = min(buffer.cursor_position, len(updated))
        else:
            match = regex.search(original, pos=buffer.cursor_position)
            if match is None:
                match = regex.search(original)
            count = 1 if match else 0
            if match:
                updated = original[:match.start()] + replacement + original[match.end():]
                new_cursor = match.start() + len(replacement)
            else:
                updated = original
                new_cursor = buffer.cursor_position
        if count:
            buffer.save_to_undo_stack()
            buffer.exit_selection()
            buffer.document = Document(updated, cursor_position=new_cursor)
            self.editor.control.search_state.text = query
        if self.replace_mode_all:
            self._close_replace(event)
            self._message(f"Replaced {count} occurrence(s); Ctrl+U undoes all")
        else:
            self._message(
                f"Replaced one; Enter = next, Tab = edit Find, Esc = done" if count
                else f"No matches for {query!r}; Esc closes"
            )

    def run(self) -> None:
        self.app.run()


def main() -> int:
    parser = argparse.ArgumentParser(description="Medit terminal text editor")
    parser.add_argument("file", nargs="?", type=Path, help="File to edit")
    args = parser.parse_args()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("Run Medit in an interactive terminal, not a pipe", file=sys.stderr)
        return 2
    try:
        Medit(args.file, read_config()).run()
        return 0
    except (ValueError, OSError, UnicodeError, ClipboardError) as exc:
        print(f"medit: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
