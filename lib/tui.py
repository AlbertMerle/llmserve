#!/usr/bin/env python3
"""llmserve TUI — a boxed live llama.cpp console with a slash-command prompt.

Thin front-end: every action shells out to bin/llmserve so behaviour stays
identical to the scripted CLI (locks, hard-kill, port sweep, OpenCode config).
"""
from __future__ import annotations

import asyncio
import atexit
import os
import re
import signal
import subprocess
import sys
from pathlib import Path

from rich.markup import escape
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, OptionList, RichLog, Static
from textual.widgets.option_list import Option

sys.path.insert(0, str(Path(__file__).resolve().parent))
import llamaflags as LF  # noqa: E402

ROOT = Path(os.environ.get("LLMSERVE_ROOT") or Path(__file__).resolve().parent.parent)
BIN = str(ROOT / "bin" / "llmserve")
STATE = ROOT / "state"
LOG_FILE = ROOT / "logs" / "llama-server.log"

# name -> (argument hint, description)
COMMANDS: dict[str, tuple[str, str]] = {
    "model": ("[name]", "switch model (restarts the server if running)"),
    "start": ("[name]", "start the last / given model"),
    "stop": ("", "stop llama-server and free RAM/VRAM"),
    "restart": ("", "restart the current model"),
    "setup": ("", "re-run the startup questions (model, context, device)"),
    "ctx": ("[64k|128k|200k|300k|1m]", "context size (restarts if running)"),
    "api": ('["key"]', 'show / set API key  ( /api "" clears )'),
    "com": ("[cpu|gpu]", "compute device (restarts if running)"),
    "comconfig": ("[setting]", "GPU settings: how many GPUs, split, layers (GPU mode)"),
    "llama": ("[path|auto]", "show or switch llama-server binary"),
    "set": ("<flag> [value]", "set any llama.cpp flag — type to search all flags"),
    "unset": ("<flag|all>", "remove a flag you set"),
    "flags": ("", "show the flags you have set"),
    "find": ("<text>", "search every llama.cpp flag by name or description"),
    "voice": ("[on|off]", "Whisper STT + Piper TTS"),
    "url": ("", "show endpoints and auth"),
    "status": ("", "server, health and monitor snapshot"),
    "doctor": ("", "check install / paths"),
    "clear": ("", "clear the console"),
    "help": ("", "list commands"),
    "quit": ("[keep]", "exit (stops the server unless 'keep')"),
}


# Strip ANSI/OSC sequences and control chars so server output can't mess with the terminal.
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b.")
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def clean(text: str) -> str:
    return _CTRL.sub("", _ANSI.sub("", text.replace("\r", "\n")))


def read_state(name: str, default: str = "") -> str:
    try:
        return (STATE / name).read_text().strip() or default
    except OSError:
        return default


async def run(*args: str, timeout: float | None = None) -> tuple[int, str]:
    """Run bin/llmserve with args, return (rc, combined output)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            BIN, *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env={**os.environ, "LLMSERVE_ROOT": str(ROOT), "NO_COLOR": "1"},
            start_new_session=True,
        )
    except OSError as e:
        return 127, f"cannot run {BIN}: {e}"
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        await proc.wait()
        return 124, "(timed out)"
    return proc.returncode or 0, clean(out.decode("utf-8", "replace"))


def pid_is_llama(pid: int) -> bool:
    try:
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
    except OSError:
        return False
    return "llama" in cmd


def hard_stop() -> None:
    """Synchronous stop used on exit paths (atexit / signals)."""
    try:
        subprocess.run([BIN, "off"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=60,
                       env={**os.environ, "LLMSERVE_ROOT": str(ROOT)})
    except (OSError, subprocess.SubprocessError):
        pass


# Context-size presets (k = 1024 tokens).
CTX_CHOICES = [
    ("65536", "64k", "65,536 tokens — light on memory"),
    ("131072", "128k", "131,072 tokens"),
    ("204800", "200k", "204,800 tokens"),
    ("307200", "300k", "307,200 tokens — needs lots of RAM/VRAM"),
    ("1048576", "1m", "1,048,576 tokens — very memory hungry"),
]


def parse_ctx(text: str) -> int | None:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([km]?)", text.strip().lower())
    if not m:
        return None
    n = float(m.group(1)) * {"": 1, "k": 1024, "m": 1024 * 1024}[m.group(2)]
    return int(n) if n >= 256 else None


class Choice(ModalScreen):
    """A centred single-choice question. Dismisses with the chosen value, or None on Esc."""

    DEFAULT_CSS = """
    Choice { align: center middle; background: $background 60%; }
    #box { width: 70; max-width: 95%; height: auto; max-height: 90%;
           border: round $accent; background: $surface; padding: 1 2; }
    #q-title { text-style: bold; color: $accent; }
    #q-sub { color: $text-muted; margin-bottom: 1; }
    #q-list { height: auto; max-height: 14; border: none; background: $surface; }
    #q-hint { color: $text-muted; margin-top: 1; }
    """
    BINDINGS = [Binding("escape", "cancel", "skip")]

    def __init__(self, step: str, question: str, options: list[tuple[str, str, str]], default: str | None = None):
        super().__init__()
        self.step, self.question, self.options, self.default = step, question, options, default

    def compose(self) -> ComposeResult:
        with Vertical(id="box"):
            yield Static(f"{self.step}  ·  {self.question}", id="q-title")
            yield Static("", id="q-sub")
            yield OptionList(id="q-list")
            yield Static("↑↓ choose · Enter confirm · Esc skip setup", id="q-hint")

    def on_mount(self) -> None:
        lst = self.query_one("#q-list", OptionList)
        width = max(len(l) for _, l, _ in self.options) + 2
        start = 0
        for i, (value, label, desc) in enumerate(self.options):
            line = Text()
            line.append(label.ljust(width), style="bold")
            line.append(desc, style="dim")
            lst.add_option(Option(line, id=value))
            if value == self.default:
                start = i
        lst.highlighted = start
        lst.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.dismiss(str(event.option.id))

    def action_cancel(self) -> None:
        self.dismiss(None)


class FlagEditModal(ModalScreen):
    """Edit, toggle, or unset a single llama.cpp flag."""

    DEFAULT_CSS = """
    FlagEditModal { align: center middle; background: $background 60%; }
    #fe-box { width: 74; max-width: 95%; height: auto; max-height: 90%;
              border: round $accent; background: $surface; padding: 1 2; }
    #fe-title { text-style: bold; color: $accent; }
    #fe-desc { color: $text-muted; margin: 1 0; }
    #fe-err { color: $error; height: auto; margin-bottom: 1; display: none; }
    #fe-input { margin-bottom: 1; }
    #fe-choices { height: auto; max-height: 10; margin-bottom: 1; background: $background; }
    #fe-btns { height: auto; align: left middle; margin-top: 1; }
    #fe-btns Button { margin-right: 1; }
    #fe-hint { color: $text-muted; margin-top: 1; }
    """
    BINDINGS = [Binding("escape", "cancel", "cancel")]

    def __init__(self, cat: list[LF.Flag], flag: LF.Flag, current: str | None, is_set: bool):
        super().__init__()
        self.cat = cat
        self.flag = flag
        self.current = current
        self.is_set = is_set
        self.protected_reason = next(
            (LF.PROTECTED[n] for n in flag.names if n in LF.PROTECTED),
            None,
        )

    def compose(self) -> ComposeResult:
        f = self.flag
        with Vertical(id="fe-box"):
            yield Static(f"{', '.join(f.names)} {f.metavar}".strip(), id="fe-title")
            desc_parts = [f.desc]
            if f.default:
                desc_parts.append(f"Default: {f.default}")
            if f.env:
                desc_parts.append(f"Env: {f.env}")
            if self.is_set:
                desc_parts.append(f"Current: {self.current if self.current is not None else '(enabled)'}")
            yield Static("\n".join(p for p in desc_parts if p), id="fe-desc")
            yield Static("", id="fe-err")
            if self.protected_reason:
                yield Static(f"Managed by llmserve: {self.protected_reason}")
                with Horizontal(id="fe-btns"):
                    yield Button("Close", variant="primary", id="cancel")
            elif not f.metavar:
                with Horizontal(id="fe-btns"):
                    yield Button("Enable (Set)", variant="success", id="enable")
                    yield Button("Disable (Unset)", variant="warning", id="unset")
                    yield Button("Cancel", id="cancel")
            elif f.choices and not f.takes_value:
                yield OptionList(id="fe-choices")
                with Horizontal(id="fe-btns"):
                    yield Button("Unset (Default)", variant="warning", id="unset")
                    yield Button("Cancel", id="cancel")
            else:
                if f.choices:
                    yield Static(f"Choices: {', '.join(f.choices)}")
                yield Input(
                    value="" if self.current is None else self.current,
                    placeholder=f.default or f.metavar or "value",
                    id="fe-input",
                )
                with Horizontal(id="fe-btns"):
                    yield Button("Save", variant="success", id="save")
                    if self.is_set:
                        yield Button("Unset (Default)", variant="warning", id="unset")
                    yield Button("Cancel", id="cancel")
            yield Static("Esc cancel", id="fe-hint")

    def on_mount(self) -> None:
        if self.protected_reason:
            self.query_one("#cancel", Button).focus()
        elif not self.flag.metavar:
            self.query_one("#enable" if not self.is_set else "#unset", Button).focus()
        elif self.flag.choices and not self.flag.takes_value:
            lst = self.query_one("#fe-choices", OptionList)
            idx = 0
            for i, c in enumerate(self.flag.choices):
                lst.add_option(Option(c, id=c))
                if c == self.current:
                    idx = i
            lst.highlighted = idx
            lst.focus()
        else:
            inp = self.query_one("#fe-input", Input)
            inp.focus()
            inp.cursor_position = len(inp.value)

    def _show_err(self, msg: str) -> None:
        err = self.query_one("#fe-err", Static)
        err.update(msg)
        err.styles.display = "block"

    def _save_value(self, val: str | None) -> None:
        try:
            LF.set_flag(self.cat, self.flag.canonical, val)
        except ValueError as e:
            self._show_err(str(e))
            return
        self.dismiss(True)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        val = event.value.strip()
        if not val and not self.flag.takes_value:
            self._save_value(None)
        else:
            self._save_value(val)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self._save_value(str(event.option.id))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        bid = event.button.id
        if bid == "cancel":
            self.dismiss(False)
        elif bid == "enable":
            self._save_value(None)
        elif bid == "unset":
            LF.unset_flag(self.cat, self.flag.canonical)
            self.dismiss(True)
        elif bid == "save":
            val = self.query_one("#fe-input", Input).value.strip()
            self._save_value(val or None)

    def action_cancel(self) -> None:
        self.dismiss(False)


class FlagsScreen(ModalScreen):
    """Pre-model flag review and editor. Dismisses True on Approve, False on Skip."""

    DEFAULT_CSS = """
    FlagsScreen { align: center middle; background: $background 70%; }
    #flags-box { width: 92%; max-width: 130; height: 90%;
                 border: round $accent; background: $surface; padding: 1 2; }
    #flags-title { text-style: bold; color: $accent; }
    #flags-sub { color: $text-muted; margin-bottom: 1; }
    #flags-filter { margin-bottom: 1; }
    #flags-list { height: 1fr; border: round $secondary; background: $background; }
    #flags-detail { height: auto; max-height: 4; padding: 0 1; margin-top: 1;
                    color: $text; background: $boost; }
    #flags-actions { height: auto; margin-top: 1; align: left middle; }
    #flags-actions Button { margin-right: 1; }
    #flags-hint { color: $text-muted; margin-top: 1; }
    """
    BINDINGS = [
        Binding("ctrl+a", "approve", "approve & continue", priority=True),
        Binding("f5", "approve", "approve & continue", priority=True),
        Binding("escape", "cancel_or_clear", "skip"),
    ]

    def __init__(self, cat: list[LF.Flag], devs: list[tuple[str, str]]):
        super().__init__()
        self.cat = cat
        self.devs = devs
        self._flag_map: dict[str, LF.Flag] = {}
        self._ver = ""

    def compose(self) -> ComposeResult:
        with Vertical(id="flags-box"):
            yield Static("1/5  ·  Review & Edit llama.cpp Flags (before model selection)", id="flags-title")
            yield Static("", id="flags-sub")
            yield Input(placeholder="Filter all flags by name, description, or section…", id="flags-filter")
            yield OptionList(id="flags-list")
            yield Static("", id="flags-detail")
            with Horizontal(id="flags-actions"):
                yield Button("Approve & Continue →", variant="success", id="approve")
                yield Button("Reset Custom Flags", variant="warning", id="reset-all")
                yield Button("Skip Setup", id="skip")
            yield Static("↑↓ browse · Enter edit flag · Ctrl+A / F5 approve & continue · Esc clear filter / skip", id="flags-hint")

    async def on_mount(self) -> None:
        self._ver = await asyncio.to_thread(LF.llama_version)
        self.refresh_list()
        self.query_one("#flags-list", OptionList).focus()

    def _current_user_map(self) -> dict[str, str | None]:
        out: dict[str, str | None] = {}
        for name, val in LF.user_flags():
            f = LF.find_flag(self.cat, name)
            key = f.canonical if f else name
            out[key] = val
        return out

    def refresh_list(self, keep_key: str | None = None) -> None:
        query = self.query_one("#flags-filter", Input).value.strip()
        user_map = self._current_user_map()
        cmd_str = " ".join(LF.llama_cmd())
        ver_str = self._ver.splitlines()[0] if self._ver else "unknown version"
        self.query_one("#flags-sub", Static).update(
            f"binary: {cmd_str} ({ver_str})  ·  {len(user_map)} custom flag(s) set  ·  {len(self.cat)} total flags"
        )

        hits = LF.search(self.cat, query, limit=len(self.cat) or 500) if query else list(self.cat)
        if not query:
            # Show user-set flags first so active overrides are immediately visible at the top.
            set_flags = [f for f in hits if f.canonical in user_map]
            other_flags = [f for f in hits if f.canonical not in user_map]
            ordered = set_flags + other_flags
        else:
            ordered = hits

        lst = self.query_one("#flags-list", OptionList)
        lst.clear_options()
        self._flag_map = {}

        if not ordered:
            lst.add_option(Option(Text("  (no flags match filter — Esc to clear)", style="dim"), id="__none__"))
            self.query_one("#flags-detail", Static).update("")
            return

        hl_idx = 0
        for i, f in enumerate(ordered):
            is_prot = any(n in LF.PROTECTED for n in f.names)
            is_set = f.canonical in user_map
            line = Text(no_wrap=True, overflow="ellipsis")
            if is_set:
                val = user_map[f.canonical]
                line.append("[SET]     ", style="bold green")
                val_txt = val if val is not None else "(on)"
                val_style = "bold cyan"
            elif is_prot:
                line.append("[managed] ", style="yellow")
                val_txt = "llmserve"
                val_style = "dim yellow"
            else:
                line.append("[def]     ", style="dim")
                val_txt = f"({f.default})" if f.default else ""
                val_style = "dim"
            line.append(f.label().ljust(34), style="bold" if is_set else "")
            line.append(val_txt.ljust(14), style=val_style)
            line.append(f.short, style="dim")
            lst.add_option(Option(line, id=f.canonical))
            self._flag_map[f.canonical] = f
            if keep_key and f.canonical == keep_key:
                hl_idx = i

        lst.highlighted = hl_idx
        self._update_detail(ordered[hl_idx])

    def _update_detail(self, f: LF.Flag | None) -> None:
        d = self.query_one("#flags-detail", Static)
        if f is None:
            d.update("")
            return
        prot = next((LF.PROTECTED[n] for n in f.names if n in LF.PROTECTED), None)
        bits = [f"{', '.join(f.names)} {f.metavar}".strip()]
        if prot:
            bits.append(f"Managed by llmserve: {prot}")
        else:
            bits.append(f.desc)
        if f.env:
            bits.append(f"env: {f.env}")
        d.update("\n".join(bits))

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "flags-filter":
            self.refresh_list()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list.id == "flags-list":
            self._update_detail(self._flag_map.get(str(event.option.id)))

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id != "flags-list":
            return
        event.stop()
        key = str(event.option.id)
        f = self._flag_map.get(key)
        if f is None:
            return
        user_map = self._current_user_map()
        is_set = f.canonical in user_map
        cur = user_map.get(f.canonical)

        def after_edit(changed: bool) -> None:
            if changed:
                self.refresh_list(keep_key=f.canonical)
            self.query_one("#flags-list", OptionList).focus()

        self.app.push_screen(FlagEditModal(self.cat, f, cur, is_set), after_edit)

    def on_key(self, event: events.Key) -> None:
        focused = self.focused
        flt = self.query_one("#flags-filter", Input)
        lst = self.query_one("#flags-list", OptionList)
        if focused is flt and event.key == "down":
            event.stop(); event.prevent_default()
            lst.focus()
        elif focused is lst and event.key == "up" and (lst.highlighted in (None, 0)):
            event.stop(); event.prevent_default()
            flt.focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        bid = event.button.id
        if bid == "approve":
            self.action_approve()
        elif bid == "skip":
            self.dismiss(False)
        elif bid == "reset-all":
            LF.clear_flags()
            self.refresh_list()
            self.query_one("#flags-list", OptionList).focus()

    def action_approve(self) -> None:
        self.dismiss(True)

    def action_cancel_or_clear(self) -> None:
        flt = self.query_one("#flags-filter", Input)
        if flt.value:
            flt.value = ""
            self.refresh_list()
            self.query_one("#flags-list", OptionList).focus()
        else:
            self.dismiss(False)


class StatusBar(Static):
    pass


class LlmServe(App):
    CSS = """
    Screen { background: $surface; }
    #console {
        border: round $primary;
        border-title-color: $text;
        border-title-style: bold;
        border-subtitle-color: $text-muted;
        padding: 0 1;
        height: 1fr;
        background: $background;
        scrollbar-size-vertical: 1;
    }
    #input-wrap { height: auto; }
    #prompt {
        border: round $accent;
        border-title-color: $accent;
        background: $background;
        height: 3;
        padding: 0 1;
    }
    #prompt:focus { border: round $success; }
    #suggest {
        display: none;
        height: auto;
        max-height: 10;
        border: round $secondary;
        background: $background;
        padding: 0 1;
    }
    #suggest > .option-list--option-highlighted { background: $primary 40%; }
    #detail {
        display: none;
        height: auto;
        max-height: 5;
        padding: 0 2;
        color: $text;
        background: $boost;
    }
    #status { height: 1; color: $text-muted; padding: 0 2; }
    """

    BINDINGS = [
        Binding("ctrl+c", "quit_app", "quit", priority=True),
        Binding("ctrl+l", "clear", "clear"),
        Binding("escape", "dismiss", "dismiss", show=False),
    ]
    ENABLE_COMMAND_PALETTE = False

    def __init__(self) -> None:
        super().__init__()
        self._log_pos = 0
        self._busy = False
        self._owned = False
        self._history: list[str] = []
        self._hist_i = 0
        self._models: list[str] = []
        self._keep = False
        self._cat: list[LF.Flag] = []
        self._devs: list[tuple[str, str]] = []
        self._details: dict[str, str] = {}

    def q(self, selector, widget_type=None):
        """Query the main screen even while a question dialog is on top."""
        return self.screen_stack[0].query_one(selector, widget_type) if widget_type else self.screen_stack[0].query_one(selector)

    # ---------- layout ----------

    def compose(self) -> ComposeResult:
        yield RichLog(id="console", wrap=True, markup=False, highlight=False, max_lines=5000, auto_scroll=True)
        with Vertical(id="input-wrap"):
            yield Static(id="detail")
            yield OptionList(id="suggest")
            yield Input(placeholder="Type / for commands — /model to switch model", id="prompt")
        yield StatusBar(id="status")

    async def on_mount(self) -> None:
        con = self.q("#console", RichLog)
        con.border_title = " llmserve "
        self.q("#prompt", Input).border_title = " ❯ "
        self.q("#prompt", Input).focus()
        self.sys("llmserve — type / for commands. /model to pick a model.")
        await self.refresh_models()
        if not self._models:
            self.sys(f"no .gguf models found — drop files in {ROOT / 'models'}")
        if self.server_running():
            self.sys("server already running — attaching to its log")
            try:
                self._log_pos = max(0, LOG_FILE.stat().st_size - 64 * 1024)
            except OSError:
                pass
        self.run_worker(self.startup(), exclusive=False)
        self.set_interval(0.15, self.tail_log)
        self.set_interval(1.0, self.update_chrome)
        self.update_chrome()

    async def startup(self) -> None:
        await self.load_llama_info()
        if not self.server_running() and self._models:
            await self.run_setup()

    async def ask(self, step: str, question: str, options: list[tuple[str, str, str]], default: str | None = None):
        return await self.push_screen_wait(Choice(step, question, options, default))

    async def run_setup(self) -> None:
        """Ask everything up front, then start llama.cpp once with all of it applied."""
        if self._busy:
            return
        await self.refresh_models()
        if not self._models:
            self.sys(f"no .gguf models found — drop files in {ROOT / 'models'}", "yellow")
            return
        self._busy = True
        try:
            approved = await self.push_screen_wait(FlagsScreen(self._cat, self._devs))
            if not approved:
                self.sys("setup skipped — /setup to run it again, or /model", "yellow")
                return
            cur_model = read_state("current-model")
            model = await self.ask("2/5", "Which model?", [(m, m, "") for m in self._models], cur_model)
            if model is None:
                self.sys("setup skipped — /setup to run it again, or /model", "yellow")
                return
            cur_ctx = next((v for f, v in LF.user_flags() if f == "--ctx-size"), None)
            ctx_opts = [(v, l, d) for v, l, d in CTX_CHOICES]
            if cur_ctx and all(v != cur_ctx for v, _, _ in ctx_opts):
                ctx_opts.insert(0, (cur_ctx, cur_ctx, "custom (from flags)"))
            ctx = await self.ask("3/5", "Context size?", ctx_opts, cur_ctx or "131072")
            if ctx is None:
                self.sys("setup skipped", "yellow")
                return
            mode = read_state("compute-mode", "gpu")
            if self._devs:
                mode = await self.ask("4/5", "Run on?", [
                    ("gpu", "GPU", f"weights in VRAM ({len(self._devs)} device{'s' if len(self._devs) != 1 else ''} found)"),
                    ("cpu", "CPU", "weights in system RAM"),
                ], mode)
                if mode is None:
                    self.sys("setup skipped", "yellow")
                    return
            gpus = None
            if mode == "gpu" and len(self._devs) > 1:
                gpus = await self.ask("4b/5", "How many GPUs?", [
                    (str(i), f"{i} GPU{'s' if i > 1 else ''}", ", ".join(d for d, _ in self._devs[:i]))
                    for i in range(1, len(self._devs) + 1)
                ], str(LF.gpu_settings().get("gpus", len(self._devs))))
                if gpus is None:
                    self.sys("setup skipped", "yellow")
                    return
            label = next((l for v, l, _ in ctx_opts if v == ctx), ctx)
            summary = f"{model} · {label} context · {mode.upper()}" + (f" · {gpus} GPU" if gpus else "")
            go = await self.ask("5/5", "Start now?", [("go", "Start", summary), ("no", "Cancel", "keep current settings")], "go")
            if go != "go":
                self.sys("setup cancelled — nothing changed", "yellow")
                return
            # Apply everything, then a single start.
            LF.set_flag(self._cat, "--ctx-size", ctx)
            await run("com", mode)
            if gpus is not None:
                LF.set_gpu("gpus", None if int(gpus) == len(self._devs) else int(gpus))
            if self.server_running():
                await self.stop_server()
            self.q("#console", RichLog).clear()
            self.sys(f"setup: {summary}", "green")
            await self.start_model(model)
        except Exception as e:
            self.sys(f"setup failed: {e}", "red")
        finally:
            self._busy = False
            self.update_chrome()

    async def load_llama_info(self) -> None:
        self._cat = await asyncio.to_thread(LF.catalog)
        self._devs = await asyncio.to_thread(LF.list_devices)
        if not self._cat:
            self.sys("could not read llama.cpp flags (is llama-server installed?) — /set is limited", "yellow")

    # ---------- console helpers ----------

    def sys(self, msg: str, style: str = "cyan") -> None:
        self.q("#console", RichLog).write(Text(f"▎{msg}", style=style))

    def out(self, text: str) -> None:
        con = self.q("#console", RichLog)
        for line in text.rstrip("\n").splitlines():
            con.write(Text(f"  {line}", style="dim"))

    def server_running(self) -> bool:
        try:
            pid = int((STATE / "llama-server.pid").read_text().strip())
            os.kill(pid, 0)
            return pid_is_llama(pid)
        except (OSError, ValueError):
            return False

    async def refresh_models(self) -> None:
        _, text = await run("model-names")
        self._models = [m for m in text.splitlines() if m.strip() and not m.startswith("llmserve")]

    def update_chrome(self) -> None:
        running = self.server_running()
        model = read_state("current-model", "—")
        com = read_state("compute-mode", "gpu")
        key = "key set" if read_state("api.key") else "no auth"
        dot = "●" if running else "○"
        con = self.q("#console", RichLog)
        con.border_title = f" llmserve  {dot} {'ON' if running else 'OFF'}  ·  {model} "
        con.border_subtitle = f" {com} · {key} "
        con.styles.border = ("round", "green" if running else "grey")
        self.q("#status", StatusBar).update(
            "/ commands · /set <flag> searches all llama.cpp flags · Tab complete · ↑↓ select · Ctrl+C quit"
        )

    # ---------- log streaming ----------

    def tail_log(self) -> None:
        try:
            size = LOG_FILE.stat().st_size
        except OSError:
            return
        if size < self._log_pos:  # truncated by a restart
            self._log_pos = 0
        if size == self._log_pos:
            return
        try:
            with LOG_FILE.open("rb") as f:
                f.seek(self._log_pos)
                chunk = f.read(256 * 1024)
        except OSError:
            return
        # Only consume whole lines; keep a trailing partial line for next tick
        # (unless it is huge, then flush it).
        cut = chunk.rfind(b"\n") + 1
        if cut == 0:
            if len(chunk) < 64 * 1024:
                return
            cut = len(chunk)
        self._log_pos += cut
        con = self.q("#console", RichLog)
        for line in clean(chunk[:cut].decode("utf-8", "replace")).splitlines():
            con.write(Text(line))

    # ---------- suggestions ----------

    def suggestions(self, value: str) -> list[tuple[str, str, str, str]]:
        """(completion text, label, short description, full detail) for the input."""
        if not value.startswith("/"):
            return []
        body = value[1:]
        if " " not in body:
            q = body.lower()
            return [
                (f"/{n} " if hint else f"/{n}", f"/{n} {hint}".rstrip(), desc, desc)
                for n, (hint, desc) in COMMANDS.items()
                if n.startswith(q) or q in n
            ]
        name, _, arg = body.partition(" ")
        name, arg = name.lower(), arg.lstrip()
        opts: list[tuple[str, str, str, str]] = []
        if name in ("model", "start"):
            opts = [(f"/{name} {m}", m, "model", f"{ROOT / 'models'}/{m}.gguf") for m in self._models if arg.lower() in m.lower()]
        elif name == "ctx":
            opts = [(f"/ctx {l}", l, d, d) for v, l, d in CTX_CHOICES if l.startswith(arg.lower())]
        elif name == "com":
            opts = [(f"/com {m}", m, d, d) for m, d in (("cpu", "run on CPU, weights in DRAM"), ("gpu", "run on GPU, weights in VRAM")) if m.startswith(arg)]
        elif name == "voice":
            opts = [(f"/voice {m}", m, d, d) for m, d in (("on", "start Whisper + Piper"), ("off", "stop them")) if m.startswith(arg)]
        elif name == "quit":
            opts = [("/quit keep", "keep", "leave server running", "exit the TUI but leave llama-server running")]
        elif name == "comconfig":
            opts = self.comconfig_suggestions(arg)
        elif name == "set":
            opts = self.set_suggestions(arg)
        elif name == "unset":
            q = arg.lower()
            for fl, v in LF.user_flags():
                if q in fl.lower():
                    f = LF.find_flag(self._cat, fl)
                    opts.append((f"/unset {fl}", f"{fl} {v or ''}".strip(), f.short if f else "", f.desc if f else fl))
            if "all".startswith(q):
                opts.append(("/unset all", "all", "remove every flag you set", "remove every flag you set"))
        elif name == "find" and arg:
            opts = [(f"/find {f.canonical}", f.label(), f.short, self.flag_detail(f)) for f in LF.search(self._cat, arg, 40)]
        return opts

    def flag_detail(self, f: LF.Flag) -> str:
        bits = [f"{', '.join(f.names)} {f.metavar}".strip(), f.desc]
        if f.env:
            bits.append(f"env: {f.env}")
        return "\n".join(bits)

    def set_suggestions(self, arg: str) -> list[tuple[str, str, str, str]]:
        if " " not in arg:  # still choosing the flag: search by name or description
            out = []
            for f in LF.search(self._cat, arg, 80):
                tail = " " if f.metavar else ""
                out.append((f"/set {f.canonical}{tail}", f.label(), f.short, self.flag_detail(f)))
            return out
        flag, _, val = arg.partition(" ")
        val = val.lstrip()
        f = LF.find_flag(self._cat, flag)
        if f is None:
            return [(f"/set {arg}", flag, "unknown flag", "unknown flag — start typing to search, e.g. /set ctx")]
        hint = f"{f.metavar}" + (f"   default: {f.default}" if f.default else "")
        out = [(f"/set {f.canonical} {c}", c, "choice", self.flag_detail(f)) for c in f.choices if c.startswith(val)]
        if not out or val not in f.choices:
            out.insert(0, (f"/set {flag} {val}".rstrip(), f"{f.canonical} {val or '…'}", hint, self.flag_detail(f)))
        return out

    def comconfig_suggestions(self, arg: str) -> list[tuple[str, str, str, str]]:
        n = len(self._devs)
        if " " not in arg:
            subs = [
                ("gpus", "<n|all>", f"how many GPUs to use ({n} detected)"),
                ("devices", "<names>", "pick exact devices, e.g. CUDA0,CUDA1"),
                ("split", "<a,b,..>", "share of the model per GPU, e.g. 3,1 (--tensor-split)"),
                ("mode", "<layer|row|none>", "how to split across GPUs (--split-mode)"),
                ("main", "<index>", "main GPU index (--main-gpu)"),
                ("layers", "<n|auto|all>", "layers offloaded to GPU (--n-gpu-layers)"),
                ("reset", "", "clear all GPU settings"),
            ]
            return [(f"/comconfig {k} " if h else f"/comconfig {k}", f"{k} {h}".strip(), d, d)
                    for k, h, d in subs if k.startswith(arg.lower())]
        sub, _, val = arg.partition(" ")
        val = val.strip()
        choices: list[tuple[str, str]] = []
        if sub == "gpus":
            choices = [(str(i), f"use the first {i} GPU{'s' if i > 1 else ''}") for i in range(1, n + 1)] + [("all", "use every GPU")]
        elif sub == "devices":
            choices = [(d, desc) for d, desc in self._devs]
        elif sub == "mode":
            f = LF.find_flag(self._cat, "--split-mode")
            choices = [(c, "") for c in (f.choices if f and f.choices else ["none", "layer", "row"])]
        elif sub == "main":
            choices = [(str(i), self._devs[i][0]) for i in range(n)]
        elif sub == "layers":
            choices = [("auto", "let llama.cpp decide"), ("all", "offload everything"), ("99", "offload up to 99 layers")]
        out = [(f"/comconfig {sub} {c}", c, d, d or c) for c, d in choices if c.startswith(val)]
        if not out:
            out = [(f"/comconfig {sub} {val}".rstrip(), f"{sub} {val or '…'}", "type a value, then Enter", "")]
        return out

    def show_suggestions(self, value: str) -> None:
        box = self.q("#suggest", OptionList)
        items = self.suggestions(value)
        box.clear_options()
        self._details = {}
        if not items:
            box.styles.display = "none"
            self.q("#detail", Static).styles.display = "none"
            return
        width = min(max(len(l) for _, l, _, _ in items) + 2, 46)
        room = max(10, self.size.width - width - 8)
        for text, label, desc, detail in items:
            line = Text(no_wrap=True, overflow="ellipsis")
            line.append(label.ljust(width), style="bold")
            line.append(desc[:room], style="dim")
            box.add_option(Option(line, id=text))
            self._details[text] = detail
        box.highlighted = 0
        box.styles.display = "block"
        self.show_detail(items[0][0])

    def show_detail(self, key: str | None) -> None:
        d = self.q("#detail", Static)
        text = self._details.get(key or "", "")
        d.update(Text(text))
        d.styles.display = "block" if text else "none"

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        self.show_detail(event.option.id)

    def on_input_changed(self, event: Input.Changed) -> None:
        self.show_suggestions(event.value)

    def suggest_open(self) -> bool:
        return str(self.q("#suggest", OptionList).styles.display) == "block"

    def accept_suggestion(self) -> bool:
        box = self.q("#suggest", OptionList)
        if not self.suggest_open() or box.highlighted is None:
            return False
        opt = box.get_option_at_index(box.highlighted)
        inp = self.q("#prompt", Input)
        inp.value = str(opt.id)
        inp.cursor_position = len(inp.value)
        return True

    def on_key(self, event: events.Key) -> None:
        if len(self.screen_stack) > 1:  # a question dialog is open: let it handle keys
            return
        inp = self.q("#prompt", Input)
        box = self.q("#suggest", OptionList)
        if event.key == "tab":
            event.stop(); event.prevent_default()
            self.accept_suggestion()
        elif event.key in ("up", "down"):
            event.stop(); event.prevent_default()
            if self.suggest_open():
                (box.action_cursor_up if event.key == "up" else box.action_cursor_down)()
            elif self._history:
                self._hist_i = max(0, min(len(self._history), self._hist_i + (-1 if event.key == "up" else 1)))
                inp.value = self._history[self._hist_i] if self._hist_i < len(self._history) else ""
                inp.cursor_position = len(inp.value)

    def action_dismiss(self) -> None:
        self.q("#suggest", OptionList).styles.display = "none"
        self.q("#detail", Static).styles.display = "none"

    def action_clear(self) -> None:
        self.q("#console", RichLog).clear()

    # ---------- command dispatch ----------

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        inp = self.q("#prompt", Input)
        value = event.value.strip()
        # Enter on a half-typed command picks the highlighted suggestion first.
        if value.startswith("/") and self.suggest_open() and not value.startswith("/find"):
            names = [t.strip() for t, _, _, _ in self.suggestions(value)]
            if value not in names and self.accept_suggestion():
                if inp.value.endswith(" "):  # needs an argument: keep editing
                    return
                value = inp.value.strip()
        inp.value = ""
        self.action_dismiss()
        if not value:
            return
        self._history.append(value)
        self._hist_i = len(self._history)
        if not value.startswith("/"):
            self.sys("commands start with /  (try /help)", "yellow")
            return
        name, _, arg = value[1:].partition(" ")
        self.sys(f"/{name} ****" if name.lower() == "api" and arg.strip() else value, "bold green")
        await self.dispatch(name.lower(), arg.strip())

    async def dispatch(self, name: str, arg: str) -> None:
        if name == "help":
            for n, (hint, desc) in COMMANDS.items():
                self.out(f"/{n} {hint}".ljust(18) + desc)
        elif name == "clear":
            self.action_clear()
        elif name == "quit":
            await self.quit_app(keep=(arg == "keep"))
        elif name == "setup":
            self.run_worker(self.run_setup(), exclusive=False)
        elif self._busy:
            self.sys("busy — wait for the current action to finish", "yellow")
        else:
            self._busy = True
            try:
                await self.handle(name, arg)
            except Exception as e:  # never let a command crash the UI
                self.sys(f"/{name} failed: {e}", "red")
            finally:
                self._busy = False
                self.update_chrome()

    async def start_model(self, name: str) -> None:
        self.sys(f"starting {name or 'last model'} …")
        self._owned = True  # set first: quitting mid-start must still clean up
        rc, text = await run("on", name, timeout=300)
        self.out(text)
        if rc != 0 and not self.server_running():
            self._owned = False
            self.sys("start failed — see log above", "red")

    async def stop_server(self) -> None:
        self.sys("stopping llama-server …")
        _, text = await run("off", timeout=60)
        self.out(text)
        self._owned = False

    async def restart_if_running(self, why: str) -> None:
        """Apply a setting change: restart with the new flags if running, else it's saved for next start."""
        if self.server_running():
            self.sys(f"{why} — restarting server with the new flags")
            await self.stop_server()
            await self.start_model(read_state("current-model"))
        else:
            self.sys(f"{why} — saved, applies when the server starts", "yellow")

    async def handle(self, name: str, arg: str) -> None:
        if name in ("model", "start"):
            await self.refresh_models()
            if not arg:
                if name == "start" and read_state("current-model"):
                    arg = read_state("current-model")
                elif self._models:
                    self.sys("pick a model:")
                    for m in self._models:
                        self.out(f"  {m}")
                    self.sys("type /model <name> (Tab completes)", "yellow")
                    return
                else:
                    self.sys(f"no models in {ROOT / 'models'}", "red")
                    return
            if arg.isdigit() and 0 < int(arg) <= len(self._models):
                arg = self._models[int(arg) - 1]
            if arg.startswith("-"):
                self.sys("invalid model name", "red")
                return
            if self.server_running():
                await self.stop_server()
            self.q("#console", RichLog).clear()
            await self.start_model(arg)
        elif name == "stop":
            await self.stop_server()
        elif name == "ctx":
            n = parse_ctx(arg)
            if n is None:
                cur = next((v for f, v in LF.user_flags() if f == "--ctx-size"), "default")
                self.sys(f"context: {cur} — usage: /ctx 64k | 128k | 200k | 300k | 1m | <tokens>", "yellow")
                return
            LF.set_flag(self._cat, "--ctx-size", str(n))
            self.sys(f"context size → {n:,} tokens", "green")
            await self.restart_if_running("context changed")
        elif name == "restart":
            if self.server_running():
                await self.stop_server()
            await self.start_model(read_state("current-model"))
        elif name == "api":
            if not arg:
                _, text = await run("api")
            else:
                if arg[0] not in "\"'":
                    arg = f'"{arg}"'
                _, text = await run("api", arg)
            self.out(text)
            if arg:
                await self.restart_if_running("API key changed")
        elif name == "com":
            if arg not in ("cpu", "gpu"):
                _, text = await run("com")
                self.out(text)
            else:
                _, text = await run("com", arg)
                self.out(text.replace("Restart Required", "").strip())
                await self.restart_if_running(f"compute → {arg}")
        elif name == "voice":
            _, text = await run("voice", arg if arg in ("on", "off") else "", timeout=300)
            self.out(text)
        elif name == "comconfig":
            await self.comconfig(arg)
        elif name == "llama":
            rc, text = await run("llama", arg)
            self.out(text.replace("Restart Required", "").strip())
            if rc == 0 and arg:
                if arg in ("auto", "default", "reset"):
                    os.environ.pop("LLAMA_SERVER_BIN", None)
                    _, info_txt = await run("llama")
                    for line in info_txt.splitlines():
                        if line.startswith("llama.cpp binary:"):
                            os.environ["LLAMA_SERVER_BIN"] = line.split(":", 1)[1].strip()
                            break
                else:
                    os.environ["LLAMA_SERVER_BIN"] = arg
                LF.clear_cache()
                await self.load_llama_info()
                await self.restart_if_running("llama.cpp binary changed")
        elif name == "set":
            await self.set_cmd(arg)
        elif name == "unset":
            await self.unset_cmd(arg)
        elif name == "flags":
            self.show_flags()
        elif name == "find":
            self.find_cmd(arg)
        elif name in ("url", "status", "doctor"):
            _, text = await run(name, timeout=30)
            self.out(text)
        else:
            self.sys(f"unknown command /{name} — try /help", "yellow")

    # ---------- llama.cpp flags / GPU ----------

    def show_flags(self) -> None:
        uf = LF.user_flags()
        if not uf:
            self.sys("no custom flags — /set <flag> [value]  (type to search, /find <text>)")
            return
        for fl, v in uf:
            f = LF.find_flag(self._cat, fl)
            self.out(f"{fl} {v or ''}".strip().ljust(28) + (f.short if f else ""))

    def find_cmd(self, arg: str) -> None:
        if not arg:
            self.sys("usage: /find <text>   e.g. /find context, /find gpu, /find cache", "yellow")
            return
        hits = LF.search(self._cat, arg, 40)
        if not hits:
            self.sys(f"no flags match '{arg}'", "yellow")
        for f in hits:
            self.out(f.label().ljust(34) + f.short)
        if hits:
            self.sys("set one with /set <flag> [value]")

    async def set_cmd(self, arg: str) -> None:
        flag, _, val = arg.partition(" ")
        if not flag:
            self.sys("usage: /set <flag> [value]  — start typing to search every flag", "yellow")
            return
        try:
            done = await asyncio.to_thread(LF.set_flag, self._cat, flag, val.strip() or None)
        except ValueError as e:
            self.sys(str(e), "red")
            return
        f = LF.find_flag(self._cat, flag)
        self.sys(f"set {done}" + (f" — {f.short}" if f else ""), "green")
        await self.restart_if_running("flags changed")

    async def unset_cmd(self, arg: str) -> None:
        if arg == "all":
            LF.clear_flags()
            self.sys("all custom flags removed", "green")
        elif not arg:
            self.sys("usage: /unset <flag|all>", "yellow")
            return
        elif LF.unset_flag(self._cat, arg):
            self.sys(f"removed {arg}", "green")
        else:
            self.sys(f"{arg} is not set", "yellow")
            return
        await self.restart_if_running("flags changed")

    async def comconfig(self, arg: str) -> None:
        self._devs = await asyncio.to_thread(LF.list_devices)
        sub, _, val = arg.partition(" ")
        val = val.strip()
        mode = read_state("compute-mode", "gpu")
        if sub:
            if mode != "gpu" and sub != "reset":
                self.sys("compute is CPU — switch with /com gpu to use GPU settings", "yellow")
                return
            try:
                self.apply_gpu(sub, val)
            except ValueError as e:
                self.sys(str(e), "red")
                return
        self.sys(f"compute: {mode.upper()}   GPUs detected: {len(self._devs)}")
        for i, (d, desc) in enumerate(self._devs):
            self.out(f"[{i}] {d}: {desc}")
        if not self._devs:
            self.out("none found (llama.cpp built without GPU support, or no GPU visible)")
        gs = LF.gpu_settings()
        self.out("settings: " + (", ".join(f"{k}={v}" for k, v in gs.items()) if gs else "defaults (all GPUs, auto split)"))
        args = LF.gpu_args([d for d, _ in self._devs])
        if args and mode == "gpu":
            self.out("adds: " + " ".join(args))
        if not sub:
            self.out("change: /comconfig gpus 2 · devices · split 3,1 · mode · main · layers · reset")
        elif sub:
            await self.restart_if_running("GPU settings changed")

    def apply_gpu(self, sub: str, val: str) -> None:
        n = len(self._devs)
        if sub == "reset":
            LF.reset_gpu()
        elif sub == "gpus":
            if val == "all":
                LF.set_gpu("gpus", None)
            elif val.isdigit() and int(val) >= 1:
                if n and int(val) > n:
                    raise ValueError(f"only {n} GPU{'s' if n != 1 else ''} detected")
                LF.set_gpu("gpus", int(val))
            else:
                raise ValueError("usage: /comconfig gpus <number|all>")
        elif sub == "devices":
            names = [x for x in val.replace(" ", "").split(",") if x]
            known = {d for d, _ in self._devs}
            bad = [x for x in names if known and x not in known]
            if not names or bad:
                raise ValueError(f"unknown device {', '.join(bad) or ''} — known: {', '.join(sorted(known)) or 'none'}")
            LF.set_gpu("devices", ",".join(names))
        elif sub == "split":
            if not re.fullmatch(r"\d+(\.\d+)?(,\d+(\.\d+)?)*", val):
                raise ValueError("usage: /comconfig split 3,1   (relative share per GPU)")
            LF.set_gpu("split", val)
        elif sub == "mode":
            f = LF.find_flag(self._cat, "--split-mode")
            ok = f.choices if f and f.choices else ["none", "layer", "row"]
            if val not in ok:
                raise ValueError(f"mode must be one of: {', '.join(ok)}")
            LF.set_gpu("mode", val)
        elif sub == "main":
            if not val.isdigit():
                raise ValueError("usage: /comconfig main <GPU index>")
            LF.set_gpu("main", int(val))
        elif sub == "layers":
            if not (val in ("auto", "all") or val.isdigit()):
                raise ValueError("usage: /comconfig layers <number|auto|all>")
            LF.set_gpu("layers", val)
        else:
            raise ValueError(f"unknown setting '{sub}' — try /comconfig and Tab")

    # ---------- exit ----------

    def action_quit_app(self) -> None:
        self.run_worker(self.quit_app(keep=False), exclusive=False)

    async def quit_app(self, keep: bool = False) -> None:
        self._keep = keep
        if not keep and self._owned and self.server_running():
            self.sys("stopping server …")
            await run("off", timeout=60)
            self._owned = False
        self.exit()


def main() -> None:
    app = LlmServe()

    def cleanup() -> None:
        # Crash / SIGHUP (ssh drop) / SIGTERM: don't leave a TUI-started server behind.
        if app._owned and not app._keep:
            hard_stop()

    atexit.register(cleanup)
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, lambda *_: sys.exit(0))
    app.run()


if __name__ == "__main__":
    main()
