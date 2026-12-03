"""The Ask screen: chat with the local model, which searches every connected source for you, or with
your agent (Hermes), which uses its own tools. ctrl+t switches; each keeps its own conversation."""

from __future__ import annotations

import subprocess
import time

from rich.style import Style
from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import Screen
from textual.widgets import Footer, Markdown, OptionList, Static
from textual.widgets.option_list import Option

from . import pixel as px
from .ask import SOURCE_ICON, Turn, link_citations

ASK_CSS = f"""
AskScreen {{ background: $pd-void; }}
#ask-head {{ height: auto; background: $pd-deep; padding: 1 2 0 2; }}
#ask-rule {{ height: 1; }}
#ask-log {{ height: 1fr; background: $pd-void; padding: 0 2; scrollbar-color: $pd-purple; scrollbar-size-vertical: 1; }}
#ask-log .turn {{ height: auto; margin-top: 1; max-width: 120; }}
#ask-log .q {{ height: auto; color: $pd-ink; }}
#ask-log .trace {{ height: auto; padding: 0 0 0 2; }}
#ask-log Markdown {{ background: $pd-deep; padding: 1 2 0 2; margin: 0 0 0 2; }}
#ask-log MarkdownParagraph {{ margin: 0 0 1 0; }}
#ask-log MarkdownBulletList, #ask-log MarkdownOrderedList {{ margin: 0 0 1 0; }}
#ask-log MarkdownH1, #ask-log MarkdownH2, #ask-log MarkdownH3 {{ color: $pd-hotpink; background: transparent;
    text-style: bold; margin: 0; }}
#ask-log MarkdownListItem MarkdownParagraph {{ margin: 0; }}
#ask-log MarkdownBullet {{ color: $pd-hotpink; }}
#ask-log MarkdownBlock > .code_inline {{ color: $pd-inline; background: $pd-inline-bg; }}
#ask-log MarkdownBlock > .strong {{ color: $pd-ink; text-style: bold; }}
#ask-log MarkdownFence {{ background: $pd-fence; border-left: outer $pd-purple; margin: 1 0; }}
#ask-log .err {{ height: auto; padding: 0 0 0 2; }}
#ask-log .hello {{ height: auto; color: $pd-dim; margin-top: 1; }}
#ask-src {{ height: auto; max-height: 10; background: $pd-deep; border: none; border-top: solid $pd-shadow;
            border-title-color: $pd-cyan; border-title-style: bold; padding: 0 1; display: none; }}
#ask-src.-on {{ display: block; }}
#ask-src > .option-list--option-highlighted {{ background: $pd-select; }}
#ask-src:focus > .option-list--option-highlighted {{ background: $pd-focus; }}
#ask-q {{ background: $pd-panel; border: tall $pd-purple; margin: 0 1; }}
#ask-q:focus {{ border: tall $pd-hotpink; }}
"""

HELLO_MODEL = (
    "Ask anything about your work. The local model searches your dashboard, GitHub, mail, calendar, "
    "Slack and Linear, then answers with links to what it found.\n"
    "e.g.  what needs my attention today? · what did Sam say about the launch plan? · "
    "which PRs touch RBAC? · when am I meeting Dana? · what's on staging vs prod?\n"
    "Enter asks · ↓ sources · click [s3] to open a source · ctrl+n new chat · ctrl+y copy answer · "
    "esc stops an answer, then closes. Read-only: it never sends or changes anything.\n"
    "/model lists the models and switches (/model spark · /model local · /model auto · /model <name>) · "
    "/think turns the Spark's thinking on for hard questions (slower) · "
    "ctrl+t asks your agent (Hermes) instead."
)

HELLO_AGENT = (
    "Ask your agent (Hermes). It answers with its own tools and memory, plus PIXELDECK's through "
    "pixeldeck mcp (the dashboard, briefs and tasks), and keeps the thread until ctrl+n.\n"
    "e.g.  what should I focus on today? · summarise yesterday's brief · what's waiting on me in Slack?\n"
    "Each question tells it not to send, post or change anything unless you ask it to.\n"
    "Enter asks · ctrl+n new chat · ctrl+y copy answer · esc stops an answer, then closes · "
    "ctrl+t back to the local model."
)
HELLO = {"model": HELLO_MODEL, "agent": HELLO_AGENT}
PLACEHOLDER = {"model": "ask about your PRs, mail, Slack, tickets, meetings, deploys…   (/model to switch)",
               "agent": "ask your agent…"}


class AskScreen(Screen[None]):
    CSS = ASK_CSS
    BINDINGS = [
        Binding("escape", "close", "Stop / close"),
        Binding("ctrl+t", "mode", "Model ⇄ Agent"),
        Binding("ctrl+n", "new", "New chat"),
        Binding("ctrl+y", "copy", "Copy answer"),
        Binding("ctrl+b", "browser", "Source in browser"),
        Binding("down", "to_sources", show=False),
    ]

    def __init__(self, mode: str = "model") -> None:
        super().__init__()
        self.mode = mode if mode in ("model", "agent") else "model"
        self.session = None  # set on mount: the app keeps one session per mode
        self.busy = False
        self.started = 0.0
        self.stage = ""
        self.live: dict = {}  # widgets of the turn being answered
        self.buf = ""
        self.dirty = False
        self.shown_turn: Turn | None = None  # whose sources the list shows

    def compose(self) -> ComposeResult:
        from .app import Divider
        from .widgets import TextInput

        yield Static(id="ask-head")
        yield Divider(id="ask-rule")
        yield VerticalScroll(id="ask-log")
        yield OptionList(id="ask-src")
        yield TextInput(placeholder=PLACEHOLDER[self.mode], id="ask-q", select_on_focus=False)
        yield Footer()

    def on_mount(self) -> None:
        self._load_mode()
        self.set_interval(0.15, self._flush)
        self.set_interval(0.5, self._tick)
        self.set_interval(15, self._recheck)  # follows the Spark coming and going while the chat is open

    def _load_mode(self) -> None:
        """Show the current mode's conversation (each mode keeps its own)."""
        self.app.ask_mode = self.mode
        self.session = self.app.ask_session_for(self.mode)
        self._head()
        q = self.query_one("#ask-q")
        q.placeholder = PLACEHOLDER[self.mode]
        log = self.query_one("#ask-log", VerticalScroll)
        log.remove_children()
        if not self.session.turns:
            log.mount(Static(Text(HELLO[self.mode], Style(color=px.DIM)), classes="hello"))
        for t in self.session.turns:
            self._mount_turn(t)
        lst = self.query_one("#ask-src", OptionList)
        lst.clear_options()
        lst.remove_class("-on")
        self.shown_turn = None
        if self.session.turns:
            self._show_sources(self.session.turns[-1])
        self.call_after_refresh(log.scroll_end, animate=False)
        q.focus()
        if self.mode == "model" or not self.session.model:
            self.run_worker(self._prepare(), group="ask-prep", exclusive=True)

    def action_mode(self) -> None:
        if self.busy:
            self.notify("still answering · esc stops it first", timeout=3)
            return
        self.mode = "agent" if self.mode == "model" else "model"
        self._load_mode()
        self.refresh_bindings()

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        if action in ("browser", "to_sources") and self.mode == "agent":
            return False  # the agent's answers have no PIXELDECK sources list
        return True

    async def _prepare(self) -> None:
        """Pick the server again when it isn't the one in use: the Spark may have come or gone (or been set
        up) since this chat last looked, and the header should say who answers before you ask."""
        s = self.session
        try:
            if self.mode != "model" or not s.model or s.spark != await self.app.assist.route():
                await s.prepare()
        except Exception:
            pass  # the first question reports it
        if self.is_attached:
            self._head()

    def _recheck(self) -> None:
        if self.mode == "model" and not self.busy:
            self.run_worker(self._prepare(), group="ask-prep", exclusive=True)

    def _head(self) -> None:
        s = self.session
        t = Text()
        if self.mode == "agent":
            t.append(" ✦ ASK · AGENT ", Style(color=px.VOID, bgcolor=px.CYAN, bold=True))
            t.append("  Hermes, with its own tools and pixeldeck mcp", Style(color=px.DIM))
            t.append("   ctrl+t → local model", Style(color=px.DIM))
            t.append("\n")
            t.append(s.model or "Hermes", Style(color=px.INK, bold=True))
            if s.session_id:
                t.append(f"  session {s.session_id[-8:]}", Style(color=px.DIM))
            self.query_one("#ask-head", Static).update(t)
            return
        t.append(" ✦ ASK · MODEL ", Style(color=px.VOID, bgcolor=px.HOTPINK, bold=True))
        t.append("  Spark model · read-only" if s.spark else "  local model · read-only", Style(color=px.DIM))
        if s.spark:
            t.append(f"   thinking {'on' if s.think else 'off'} (/think)", Style(color=px.DIM))
        t.append("   ctrl+t → agent", Style(color=px.DIM))
        t.append("\n")
        bk = self.app.assist.backends()
        if bk["spark_set"]:  # the same dots as the strip: which server is online, which one answers
            from .assist import backend_dots

            t.append_text(backend_dots(bk))
            t.append("   ")
        t.append(s.model or "LM Studio", Style(color=px.INK, bold=True))
        t.append(f"  {s.ctx // 1024}K context", Style(color=px.DIM))
        t.append("   searches: ", Style(color=px.DIM))
        t.append(" · ".join(s.tools.sources()), Style(color=px.CYAN))
        self.query_one("#ask-head", Static).update(t)

    # transcript ---------------------------------------------------------------------

    def _mount_turn(self, turn: Turn, live: bool = False) -> dict:
        q = Static(Text.assemble(("▸ ", Style(color=px.HOTPINK, bold=True)), (turn.question, Style(color=px.INK, bold=True))),
                   classes="q")
        trace = Static(self._trace_text(turn), classes="trace")
        md = Markdown(self._answer_md(turn), open_links=False)
        md.display = bool(turn.answer) or live
        err = Static(self._err_text(turn), classes="err")
        err.display = bool(turn.error)
        box = Vertical(q, trace, md, err, classes="turn")
        self.query_one("#ask-log", VerticalScroll).mount(box)
        return {"box": box, "trace": trace, "md": md, "err": err, "turn": turn}

    def _answer_md(self, turn: Turn) -> str:
        return link_citations(turn.answer, self.session.tools.hits) if turn.answer else ""

    def _trace_text(self, turn: Turn, status: str = "") -> Text:
        out = Text()
        for line in turn.trace:
            color = px.RED if line.startswith("✖") else px.DIM
            out.append(line + "\n", Style(color=color))
        if status:
            out.append(status, Style(color=px.YELLOW))
        elif turn.answer and not turn.error and self.mode == "agent":
            n = len(turn.trace)
            what = f"{n} tool step{'s' * (n != 1)}" if n else "answered directly"
            out.append(f"✔ {turn.secs:.0f}s · {what}", Style(color=px.DIM))
        elif turn.answer and not turn.error:
            n = len(turn.cited) or len(turn.seen)
            what = f"{n} source{'s' * (n != 1)}" if n else "no sources"
            out.append(f"✔ {turn.secs:.0f}s · {what}", Style(color=px.DIM))
        if not status:
            out.rstrip()  # in place
        return out

    def _err_text(self, turn: Turn) -> Text:
        msg = turn.error or ""
        if self.mode == "model" and ("connect" in msg.lower() or "connection" in msg.lower()):
            msg = (f"LM Studio isn't answering at {self.app.assist.lm_url}. Start its server (Developer → Start Server), "
                   "then ask again.")
        elif msg == "stopped":
            return Text("■ stopped", Style(color=px.DIM))
        return Text(f"✖ {msg}", Style(color=px.RED))

    # asking --------------------------------------------------------------------------

    def on_input_submitted(self, e) -> None:
        if getattr(e.input, "id", None) != "ask-q":
            return
        q = e.value.strip()
        if not q:
            return
        if q.startswith("/") and self.mode == "model":
            if self.busy:
                self.notify("still answering · esc stops it", timeout=3)
                return
            e.input.value = ""
            self.run_worker(self._command(q), group="ask-cmd", exclusive=True, exit_on_error=False)
            return
        if self.busy:
            self.notify("still answering · esc stops it", timeout=3)
            return
        e.input.value = ""
        for hello in self.query(".hello"):
            hello.remove()
        self.busy = True
        self.started = time.monotonic()
        self.stage = "thinking"
        self.buf = ""
        turn = Turn(q)
        self.live = self._mount_turn(turn, live=True)
        self.live["md"].display = False
        self.query_one("#ask-log", VerticalScroll).scroll_end(animate=False)
        self.run_worker(self._ask(q, turn), group="ask", exclusive=True, exit_on_error=False)

    async def _ask(self, q: str, placeholder: Turn) -> None:
        live = self.live

        def emit(kind: str, data: str) -> None:
            if kind == "think":
                if self.stage not in ("searching",):
                    self.stage = "thinking"
            elif kind == "tool":
                self.stage = "searching"
            elif kind == "traced":
                placeholder.trace.append(data)
            elif kind == "text":
                self.buf += data
                if self.buf.strip():  # models send a blank preamble before tool calls
                    self.stage = "writing"
                self.dirty = True
            elif kind == "reset":
                self.buf = ""
                self.dirty = True
            self._tick()

        try:
            turn = await self.session.ask(q, emit)
        except BaseException:  # cancelled (esc): the session already recorded nothing usable
            turn = self.session.turns[-1] if self.session.turns and self.session.turns[-1].question == q else placeholder
            turn.error = turn.error or "stopped"
            turn.secs = time.monotonic() - self.started
            self._finish(live, turn)
            raise
        self._finish(live, turn)
        self._head()  # the agent's session id shows once it has one

    def _finish(self, live: dict, turn: Turn) -> None:
        self.busy = False
        self.stage = ""
        self.buf = ""
        self.dirty = False
        live["turn"] = turn
        md: Markdown = live["md"]
        md.display = bool(turn.answer)
        md.update(self._answer_md(turn))
        live["trace"].update(self._trace_text(turn))
        live["err"].update(self._err_text(turn))
        live["err"].display = bool(turn.error)
        self._show_sources(turn)
        self.live = {}
        log = self.query_one("#ask-log", VerticalScroll)
        self.call_after_refresh(log.scroll_end, animate=False)
        self.set_timer(0.4, lambda: log.scroll_end(animate=False))  # after the Markdown has laid out

    def _flush(self) -> None:
        if not self.dirty or not self.live:
            return
        self.dirty = False
        md: Markdown = self.live["md"]
        md.display = bool(self.buf.strip())
        md.update(link_citations(self.buf, self.session.tools.hits))
        log = self.query_one("#ask-log", VerticalScroll)
        if log.max_scroll_y - log.scroll_y < 6:
            log.scroll_end(animate=False)

    def _tick(self) -> None:
        if not self.busy or not self.live:
            return
        secs = time.monotonic() - self.started
        searching = "⚙ working" if self.mode == "agent" else "⌕ searching"
        label = {"thinking": "◷ thinking", "searching": searching, "writing": "✎ writing"}.get(self.stage, "◷")
        self.live["trace"].update(self._trace_text(self.live["turn"], f"{label}… {secs:.0f}s"))

    # sources -------------------------------------------------------------------------

    def _show_sources(self, turn: Turn) -> None:
        self.shown_turn = turn
        hits = self.session.sources_for(turn)
        lst = self.query_one("#ask-src", OptionList)
        width = max(self.size.width - 6, 40)
        opts = []
        for h in hits:
            it = h.item
            t = Text(no_wrap=True, overflow="ellipsis")
            t.append(f"{h.id:>4} ", Style(color=px.HOTPINK, bold=True))
            t.append(f"{SOURCE_ICON.get(h.id[0], '▸')} {h.source:<9} ", Style(color=px.CYAN))
            t.append(it.title, Style(color=px.INK))
            if it.meta:
                t.append(f"  · {it.meta}", Style(color=px.DIM))
            t.truncate(width, overflow="ellipsis")
            opts.append(Option(t, id=h.id))
        lst.set_options(opts)
        lst.set_class(bool(opts), "-on")
        cited = "cited" if turn.cited else "found"
        lst.border_title = f" SOURCES · {len(opts)} {cited} · ↓ then Enter opens · ctrl+b in browser "
        if opts:
            lst.highlighted = 0

    def _open_hit(self, hid: str) -> None:
        hits = self.session.sources_for(self.shown_turn) if self.shown_turn else []
        if hid not in [h.id for h in hits]:
            # a citation from an older answer: show that answer's sources first
            for t in self.session.turns:
                if hid in t.cited or hid in t.seen:
                    self._show_sources(t)
                    hits = self.session.sources_for(t)
                    break
        if hid not in [h.id for h in hits]:
            hit = self.session.tools.hits.get(hid)
            if not hit:
                return
            hits = [hit]
        idx = [h.id for h in hits].index(hid)
        item = hits[idx].item
        kind = (item.ref or {}).get("kind")
        if kind == "slack_convo":
            ref = item.ref
            self.app.open_slack(ref.get("id"), ref.get("ts"), ref.get("thread_ts"))
            return
        from .detail import DetailScreen

        self.app.open_items([h.item for h in hits], idx, "ASK")

    @on(OptionList.OptionSelected, "#ask-src")
    def _picked(self, e: OptionList.OptionSelected) -> None:
        self._open_hit(e.option.id)

    @on(Markdown.LinkClicked)
    def _link(self, e: Markdown.LinkClicked) -> None:
        href = e.href or ""
        if href.startswith("pixeldeck-hit:"):
            self._open_hit(href.split(":", 1)[1])
        elif href.startswith(("http://", "https://")):
            self.app.open_url(href)

    def action_to_sources(self) -> None:
        lst = self.query_one("#ask-src", OptionList)
        if self.focused is self.query_one("#ask-q") and lst.option_count:
            lst.focus()
            if lst.highlighted is None:
                lst.highlighted = 0

    def on_key(self, e: events.Key) -> None:
        lst = self.query_one("#ask-src", OptionList)
        if self.focused is not lst:
            return
        if e.key == "up" and (lst.highlighted or 0) == 0:
            self.query_one("#ask-q").focus()
            e.stop()
        elif e.is_printable and e.character:  # typing goes back to the question box
            q = self.query_one("#ask-q")
            q.focus()
            q.insert_text_at_cursor(e.character)
            e.stop()

    def action_browser(self) -> None:
        lst = self.query_one("#ask-src", OptionList)
        opt = lst.highlighted_option
        hit = self.session.tools.hits.get(opt.id) if opt else None
        if hit and hit.item.url:
            subprocess.Popen(["open", hit.item.url])

    # misc --------------------------------------------------------------------------------

    def action_copy(self) -> None:
        done = [t for t in self.session.turns if t.answer]
        if not done:
            return
        subprocess.run(["pbcopy"], input=done[-1].answer.encode())
        self.notify("answer copied", timeout=2)

    # slash commands -----------------------------------------------------------------

    def _note(self, text: Text) -> None:
        """A line from PIXELDECK itself in the chat (command output), not a question or an answer."""
        for hello in self.query(".hello"):
            hello.remove()
        log = self.query_one("#ask-log", VerticalScroll)
        log.mount(Static(text, classes="hello"))
        log.scroll_end(animate=False)

    async def _command(self, line: str) -> None:
        """/model lists what can answer; /model spark | local | auto picks the server (the same setting as
        Settings → Sparks); /model <name> picks a model by (part of) its name; /new starts over."""
        a = self.app.assist
        cmd, _, arg = line[1:].strip().partition(" ")
        cmd, arg = cmd.lower(), arg.strip()
        if cmd in ("new", "clear"):
            self.action_new()
            return
        if cmd == "think":
            s = self.session
            s.think = {"on": True, "off": False}.get(arg.lower(), not s.think)
            t = Text()
            t.append("✔ ", Style(color=px.GREEN, bold=True))
            if s.think:
                t.append("thinking on", Style(color=px.INK, bold=True))
                t.append("  · slower (10-60 s on the Spark), better at questions that need several searches · "
                         "/think off for fast answers", Style(color=px.DIM))
            else:
                t.append("thinking off", Style(color=px.INK, bold=True))
                t.append("  · fast (a few seconds): it searches once or twice, then answers · /think for hard ones",
                         Style(color=px.DIM))
            self._note(t)
            self._head()
            return
        if cmd not in ("model", "models", "m"):
            self._note(Text(f"/{cmd}? Commands: /model (list) · /model spark | local | auto | <name> · "
                            "/think (on / off) · /new",
                            Style(color=px.YELLOW)))
            return
        try:
            local = [m["key"] for m in await a.catalog()]
        except Exception:
            local = []  # LM Studio isn't running: only the Spark can be picked
        spark = [m["id"] for m in a.spark_models]
        if not arg:
            self._note(self._models_text(spark, local))
            return
        want = arg.lower()
        if want in ("spark", "local", "auto"):
            self._set_use(want)
        else:
            hits_s = [m for m in spark if want in m.lower()]
            hits_l = [m for m in local if want in m.lower()]
            exact = [m for m in spark + local if m.lower() == want]
            pick = exact[0] if exact else (hits_s + hits_l)[0] if len(hits_s + hits_l) == 1 else None
            if pick is None:
                found = hits_s + hits_l
                msg = (f"more than one model matches “{arg}”: {', '.join(found[:6])}" if found
                       else f"no model matches “{arg}” · /model lists them")
                self._note(Text(msg, Style(color=px.YELLOW)))
                return
            if pick in spark:
                self._set_use("spark")
            else:
                from .config import set_value

                a.model = pick
                try:
                    set_value("assist.model", pick)  # the same as choosing it with l on the dashboard
                    self.app._cfg_mtime = self.app._config_mtime()
                except Exception:
                    pass
                self._set_use("local")
        self.session.model = ""  # pick the server and model again for the next question
        await self._prepare()
        s = self.session
        t = Text()
        t.append("✔ ", Style(color=px.GREEN, bold=True))
        t.append(f"answering with {s.model or '?'}", Style(color=px.INK, bold=True))
        t.append(f"  on {'the Spark' if s.spark else 'LM Studio'}", Style(color=px.DIM))
        if not s.spark and a.use == "local" and spark:
            t.append("  · /model auto goes back to the Spark when it's reachable", Style(color=px.DIM))
        self._note(t)

    def _set_use(self, use: str) -> None:
        """Where replies and Ask run: the same setting as Settings → Sparks, saved without a re-sync."""
        from .config import set_value

        a = self.app.assist
        a.use = use
        self.app.cfg.setdefault("sparks", {})["use"] = use
        try:
            set_value("sparks.use", use)
            self.app._cfg_mtime = self.app._config_mtime()  # our own write: no "config changed" re-sync
        except Exception:
            pass  # still switched for this run
        self.app.refresh_llm()

    def _models_text(self, spark: list[str], local: list[str]) -> Text:
        a, s = self.app.assist, self.session
        t = Text()
        t.append(f"MODELS  ·  use = {a.use}\n", Style(color=px.CYAN, bold=True))
        up = a.spark_up is True
        t.append("● " if up else "○ ", Style(color=px.GREEN if up else px.RED))
        t.append("SPARK  ", Style(color=px.INK, bold=True))
        if not a.spark_url:
            t.append("not set up (Settings → Sparks)\n", Style(color=px.DIM))
        elif not spark:
            t.append(f"{a.spark_note or 'not checked yet'}\n", Style(color=px.DIM))
        else:
            for m in spark:
                on = s.spark and s.model == m
                t.append(f"{'▶ ' if on else ''}{m}  ", Style(color=px.HOTPINK if on else px.INK, bold=on))
            t.append("\n")
        t.append("● " if local else "○ ", Style(color=px.GREEN if local else px.RED))
        t.append("LOCAL  ", Style(color=px.INK, bold=True))
        if not local:
            t.append("LM Studio isn't answering\n", Style(color=px.DIM))
        else:
            t.append("\n")
            for m in local:
                on = not s.spark and s.model == m
                t.append(f"  {'▶ ' if on else '  '}{m}\n", Style(color=px.HOTPINK if on else px.INK, bold=on))
        t.append("/model spark · /model local · /model auto · /model <part of a name> · "
                 f"/think ({'on' if s.think else 'off'} now)", Style(color=px.DIM))
        return t

    def action_new(self) -> None:
        if self.busy:
            self.workers.cancel_group(self, "ask")
        self.app.new_ask_session(self.mode)
        self._load_mode()

    def action_close(self) -> None:
        if self.busy:
            self.workers.cancel_group(self, "ask")
            return
        self.app.pop_screen()
