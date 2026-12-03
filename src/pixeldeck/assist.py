"""Reply suggestions from a local model (LM Studio's OpenAI-compatible server), in your own tone.

Your tone comes from things you've actually written: recent Slack messages and sent emails.
They're boiled down to a few style notes plus a handful of real examples, kept privately in
~/.config/pixeldeck/assist-style.json, and only ever sent to the configured local server.

With `[sparks] model_url` set, a model server on your own GPU box (vLLM on a DGX Spark, say) takes
over whenever it answers; LM Studio on this Mac is the fallback. Whether it answers is checked
cheaply (a 1 s TCP connect, then /models) and cached, so leaving that network costs nothing.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
from urllib.parse import urlparse

import httpx

from .config import CONFIG_DIR, get_secret

STYLE_PATH = CONFIG_DIR / "assist-style.json"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}
SPARK_FAILS = (httpx.ConnectError, httpx.ConnectTimeout)  # unreachable: fall back to LM Studio for this call
USES = ("auto", "spark", "local")  # [sparks] use: Spark when it answers / always the Spark / always LM Studio


class SparkDown(RuntimeError):
    """use = "spark" and the Spark's model server isn't answering: say so instead of using LM Studio."""


def dot(online: bool | None, warming: bool = False) -> tuple[str, str]:
    """One status dot, coloured from the live palette: green online, amber warming up, red offline,
    dim when not checked yet or not set up."""
    from . import pixel as px

    if warming:
        return "●", px.YELLOW
    if online:
        return "●", px.GREEN
    return ("○", px.RED) if online is False else ("○", px.DIM)


def backend_dots(b: dict, gap: str = "  "):
    """`● SPARK  ○ LOCAL`: a dot per model server, the one in use bright and bold, the other dim.
    Reads Assist.backends() only, so drawing it never touches the network."""
    from rich.style import Style
    from rich.text import Text

    from . import pixel as px

    t = Text(no_wrap=True)
    for i, key in enumerate(("spark", "local")):
        if key == "spark" and not b.get("spark_set"):
            continue
        glyph, color = dot(b.get(key), warming=key == "spark" and b.get("warming"))
        if t.plain:
            t.append(gap)
        t.append(glyph + " ", Style(color=color, bold=True))
        on = b.get("active") == key
        t.append(key.upper(), Style(color=px.INK if on else px.DIM, bold=on, underline=on))
    return t


def is_local(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in LOCAL_HOSTS or host.endswith(".local") or host.endswith(".localhost")


# ── tone ─────────────────────────────────────────────────────────────────────


@dataclass
class Style:
    notes: str = ""
    slack: list[str] = field(default_factory=list)
    email: list[str] = field(default_factory=list)
    built_at: float = 0.0

    @classmethod
    def load(cls) -> Style:
        try:
            return cls(**json.loads(STYLE_PATH.read_text()))
        except (OSError, ValueError, TypeError):
            return cls()

    def save(self) -> None:
        STYLE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STYLE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2))
        os.chmod(tmp, 0o600)
        tmp.replace(STYLE_PATH)


def _strip_quoted(body: str) -> str:
    """Keep what you wrote, drop the thread you replied to and your signature."""
    cut = re.split(r"\n\s*(From: |-----Original|On .{5,80} wrote:|________________|Sent from my)", body)[0]
    lines = [l for l in cut.strip().splitlines() if not l.startswith(">")]
    text = "\n".join(lines).strip()
    return re.sub(r"\n{3,}", "\n\n", text)


async def gather_samples(app) -> tuple[list[str], list[str]]:
    """Your own recent Slack messages and sent-email openings (people only, no bots)."""
    slack: list[str] = []
    email: list[str] = []
    sc = getattr(app, "slack", None)
    if sc is not None:
        try:
            await sc.ensure_identity()
            await sc.ensure_users()
            d = await sc.call("search.messages", query=f"from:<@{sc.me}>", sort="timestamp", count=60)
            for m in d.get("messages", {}).get("matches", []):
                t = sc.render_text(m.get("text", "")).strip()
                if 3 <= len(t) <= 280 and not t.startswith(("http", "<")):
                    slack.append(t)
        except Exception:
            pass
    ol = getattr(app, "outlook", None)
    if ol is not None:
        try:
            d = await ol._get(
                "/me/mailFolders/sentitems/messages",
                {"$top": "25", "$select": "body,subject", "$orderby": "sentDateTime desc"},
                headers={"Prefer": 'outlook.body-content-type="text"'},
            )
            for m in d.get("value", []):
                t = _strip_quoted((m.get("body") or {}).get("content", ""))
                if 10 <= len(t) <= 1200:
                    email.append(t[:600])
        except Exception:
            pass
    return slack[:40], email[:12]


# ── client ───────────────────────────────────────────────────────────────────


class Assist:
    def __init__(self, cfg: dict, sparks: dict | None = None) -> None:
        self.cfg = cfg
        self.lm_url = (cfg.get("url") or "http://localhost:1234/v1").rstrip("/")
        self.model = cfg.get("model") or ""  # the LM Studio model (the Spark's is spark_model)
        self.style = Style.load()
        self.identity: dict[str, str] = {}  # name / domain filled in from your accounts
        self.last_ms: float | None = None
        self.last_error: str | None = None
        sparks = sparks or {}
        self.spark_url = str(sparks.get("model_url") or "").strip().rstrip("/")
        self.spark_cfg_model = str(sparks.get("model") or "").strip()
        self.spark_key_name = str(sparks.get("key_secret") or "spark-llm")
        self.spark_up: bool | None = None  # None = not checked yet
        self.spark_note = ""  # why it isn't in use: "not reachable", "key rejected"…
        self.spark_models: list[dict] = []  # [{"id", "ctx"}] from its /models
        self.spark_checked = 0.0
        use = str(sparks.get("use") or "auto").lower()
        self.use = use if use in USES else "auto"
        self.lm_up: bool | None = None  # LM Studio answering, from the last status() (the dots read it)
        self.spark_warm = False  # a Spark call has finished in this run (its first one after a start is slow)
        self.spark_inflight: float | None = None  # when the current Spark call started
        self._key: str | None = None
        self._key_read = False
        self._probe_lock: asyncio.Lock | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.get("enabled"))

    # which server ---------------------------------------------------------------

    @property
    def on_spark(self) -> bool:
        """Calls go to the Spark: it's set up, answering, and `use` isn't "local"."""
        return bool(self.spark_url) and self.use != "local" and self.spark_up is True

    @property
    def warming(self) -> bool:
        """A Spark call has been out a few seconds and none has finished yet: the server is warming up."""
        return (not self.spark_warm and self.spark_inflight is not None
                and time.monotonic() - self.spark_inflight > 2)

    def backends(self) -> dict:
        """What the status dots show. Cached state only: never touches the network."""
        return {"use": self.use, "active": "spark" if self.use == "spark" or self.on_spark else "local",
                "spark_set": bool(self.spark_url), "spark": self.spark_up, "local": self.lm_up,
                "warming": self.warming, "note": self.spark_note}

    @property
    def url(self) -> str:
        """Where calls go right now: the Spark while it answers, else LM Studio."""
        return self.spark_url if self.on_spark else self.lm_url

    @property
    def spark_model(self) -> str:
        return self.spark_cfg_model or (self.spark_models[0]["id"] if self.spark_models else "")

    @property
    def spark_ctx(self) -> int:
        m = next((m for m in self.spark_models if m["id"] == self.spark_model), None)
        return int((m or {}).get("ctx") or 0)

    def adopt(self, old: Assist | None) -> None:
        """Keep what the last instance learned about the Spark (a config reload builds a new one)."""
        if old is not None and old.spark_url == self.spark_url and old.spark_key_name == self.spark_key_name:
            self.spark_up, self.spark_note, self.spark_models = old.spark_up, old.spark_note, old.spark_models
            self.spark_checked, self.spark_warm = old.spark_checked, old.spark_warm
            self._key, self._key_read = old._key, old._key_read
        if old is not None and old.lm_url == self.lm_url:
            self.lm_up = old.lm_up

    async def _spark_key(self) -> str | None:
        if not self._key_read:  # the keychain lookup is a subprocess: once per instance
            self._key = await asyncio.to_thread(get_secret, self.spark_key_name)
            self._key_read = True
        return self._key

    async def headers(self, spark: bool | None = None) -> dict[str, str]:
        spark = self.on_spark if spark is None else spark
        key = await self._spark_key() if spark else None
        return {"Authorization": f"Bearer {key}"} if key else {}

    def mark_spark_down(self, note: str = "not reachable") -> None:
        self.spark_up, self.spark_note, self.spark_checked = False, note, time.monotonic()

    async def probe_spark(self) -> bool:
        """Is the Spark's model server answering? A 1 s TCP connect first, so being off its network
        costs a second at most; then /models with the key, which also names the served model."""
        if not self.spark_url:
            self.spark_up, self.spark_note = False, ""
            return False
        self._probe_lock = self._probe_lock or asyncio.Lock()
        async with self._probe_lock:
            from .sources.sparks import port_open

            u = urlparse(self.spark_url)
            port = u.port or (443 if u.scheme == "https" else 80)
            if not u.hostname or not await port_open(u.hostname, port):
                self.mark_spark_down("not reachable")
                return False
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(4, connect=2)) as c:
                    r = await c.get(f"{self.spark_url}/models", headers=await self.headers(spark=True))
            except httpx.HTTPError:
                self.mark_spark_down("not answering")  # port open, server not up (yet)
                return False
            if r.status_code in (401, 403):
                self.mark_spark_down("key rejected" if await self._spark_key()
                                     else f"needs its key: pixeldeck secret {self.spark_key_name}")
                return False
            if r.status_code >= 400:
                self.mark_spark_down(f"HTTP {r.status_code}")
                return False
            try:
                data = r.json().get("data", [])
                self.spark_models = [{"id": m["id"], "ctx": int(m.get("max_model_len") or 0)}
                                     for m in data if isinstance(m, dict) and m.get("id")]
            except (ValueError, AttributeError, TypeError):
                self.spark_models = []
            if not self.spark_model:
                self.mark_spark_down("serves no model")
                return False
            self.spark_up, self.spark_note, self.spark_checked = True, "", time.monotonic()
            return True

    async def route(self) -> bool:
        """True when this call should go to the Spark. Checks once if nobody has yet. With use = "spark"
        a Spark that isn't answering raises SparkDown (checked again if the last look is 15 s old)."""
        if self.use == "spark" and not self.spark_url:
            raise SparkDown("use is spark, but no Spark model server is set (Settings → Sparks)")
        if not self.spark_url or self.use == "local":
            return False
        stale = self.spark_up is False and time.monotonic() - self.spark_checked > 15
        if self.spark_up is None or (self.use == "spark" and stale):
            await self.probe_spark()
        if self.use == "spark" and not self.spark_up:
            raise SparkDown(f"the Spark's model server is {self.spark_note or 'down'} "
                            "(Settings → Sparks has use = spark, so LM Studio isn't used)")
        return self.on_spark

    def allowed(self) -> bool:
        # The Spark is your own machine on your own network, so it doesn't need allow_remote;
        # any other non-local server still does.
        return self.on_spark or self.lm_allowed()

    def lm_allowed(self) -> bool:
        return is_local(self.lm_url) or bool(self.cfg.get("allow_remote"))

    async def models(self) -> list[str]:
        if await self.route():
            return [m["id"] for m in self.spark_models]
        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.get(f"{self.lm_url}/models")
        ids = [m["id"] for m in r.json().get("data", [])]
        return [i for i in ids if "embed" not in i and "parakeet" not in i and "whisper" not in i]

    async def pick_model(self) -> str:
        """With no model configured, prefer an instruct/chat model over whatever is listed first."""
        if await self.route():
            return self.spark_model
        ids = await self.models()
        for hint in ("instruct", "chat", "qwen", "llama", "mistral", "gemma"):
            for i in ids:
                if hint in i.lower():
                    return i
        return ids[0] if ids else ""

    async def chat(self, system: str, user: str, max_tokens: int = 60, temperature: float = 0.4,
                   think: bool = False) -> str:
        """One answer. Only the model's `content` comes back, never its reasoning. On the Spark,
        thinking is off unless asked for, so a short reply isn't eaten by it; if the Spark can't be
        reached, the call goes to LM Studio instead."""
        if await self.route():
            try:
                return await self._chat(True, system, user, max_tokens, temperature, think)
            except SPARK_FAILS:
                self.mark_spark_down()
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in (401, 403):
                    raise
                self.mark_spark_down("key rejected")
            if self.use == "spark":
                raise SparkDown(f"the Spark's model server is {self.spark_note} (use = spark)")
        if not self.lm_allowed():
            raise RuntimeError("assist server isn't local; allow_remote is off")
        return await self._chat(False, system, user, max_tokens, temperature, think)

    async def _chat(self, spark: bool, system: str, user: str, max_tokens: int, temperature: float,
                    think: bool) -> str:
        model = self.spark_model if spark else (self.model or await self.pick_model())
        body = {"model": model, "temperature": temperature, "max_tokens": max_tokens, "stream": False,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        if spark:
            body["chat_template_kwargs"] = {"enable_thinking": think}
        t = time.perf_counter()
        if spark:
            self.spark_inflight = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(60, connect=3 if spark else 5)) as c:
                r = await c.post(f"{self.spark_url if spark else self.lm_url}/chat/completions", json=body,
                                 headers=await self.headers(spark))
        finally:
            if spark:
                self.spark_inflight = None
        r.raise_for_status()
        if spark:
            self.spark_warm = True
        self.last_ms = (time.perf_counter() - t) * 1000
        msg = r.json()["choices"][0]["message"]
        text = msg.get("content") or ""  # reasoning_content / reasoning is never used
        return re.sub(r"(?s)<think>.*?</think>", "", text).strip()  # reasoning models without a parser

    async def warm(self) -> None:
        """Load the model in LM Studio now so the first real suggestion isn't a 6–14s wait.
        (The Spark's server keeps its model loaded, so there it's only a ping.)"""
        try:
            await self.chat("Reply with OK.", "ping", max_tokens=2)
            self.last_error = None
        except Exception as exc:
            self.last_error = str(exc)[:200]

    # LM Studio model management (its REST API: /api/v1/models, /load, /unload) ----------

    @property
    def api_root(self) -> str:
        """http://localhost:1234/v1 → http://localhost:1234 (always LM Studio: the Spark can't load models)"""
        return re.sub(r"/v\d+$", "", self.lm_url)

    async def catalog(self) -> list[dict]:
        """Chat-capable models LM Studio has, with size and whether they're loaded."""
        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.get(f"{self.api_root}/api/v1/models")
        r.raise_for_status()
        out = []
        for m in r.json().get("models", []):
            if m.get("type") not in ("llm", "vlm"):
                continue
            if any(x in m["key"].lower() for x in ("embed", "parakeet", "whisper", "ltx")):
                continue  # speech / video / embedding models can't write replies
            out.append({
                "key": m["key"],
                "name": m.get("display_name") or m["key"],
                "params": m.get("params_string") or "",
                "quant": (m.get("quantization") or {}).get("name") if isinstance(m.get("quantization"), dict)
                else (m.get("quantization") or ""),
                "size_gb": (m.get("size_bytes") or 0) / 1e9,
                "instances": [i.get("id") for i in m.get("loaded_instances") or [] if i.get("id")],
                "ctx": min((int((i.get("config") or {}).get("context_length") or 0)
                            for i in m.get("loaded_instances") or []), default=0),
            })
        return out

    async def status(self) -> dict:
        """What the dashboard shows: which server, which model, is it loaded. Never raises."""
        try:
            cat, err = await self.catalog(), ""
            self.lm_up = True
        except Exception as exc:
            cat, err = None, type(exc).__name__
            self.lm_up = False
        try:
            spark = await self.route()
        except SparkDown as exc:
            return {"up": False, "spark": True, "model": self.spark_model, "error": str(exc),
                    "host": urlparse(self.spark_url).hostname or ""}
        if spark:
            return {"up": True, "spark": True, "model": self.spark_model,
                    "host": urlparse(self.spark_url).hostname or "", "current_loaded": True}
        note = {"spark_note": self.spark_note} if self.spark_url and self.use == "auto" else {}
        if cat is None:
            return {"up": False, "error": err, "model": self.model, **note}
        current = self.model or await self.pick_model()
        entry = next((m for m in cat if m["key"] == current), None)
        return {
            "up": True, "model": current, "entry": entry,
            "loaded": [m for m in cat if m["instances"]],
            "current_loaded": bool(entry and entry["instances"]), **note,
        }

    async def load(self, key: str) -> float:
        """Load a model; returns seconds taken. Big models can take a while."""
        t = time.perf_counter()
        async with httpx.AsyncClient(timeout=600) as c:
            body = {"model": key}
            if ctx := int(self.cfg.get("context") or 0):
                body["context_length"] = ctx
            r = await c.post(f"{self.api_root}/api/v1/models/load", json=body)
        if r.status_code >= 400:
            raise RuntimeError(r.json().get("error", {}).get("message", f"HTTP {r.status_code}"))
        return time.perf_counter() - t

    async def unload(self, key: str | None = None) -> int:
        """Unload one model's instances (or every loaded model). Returns how many were unloaded."""
        n = 0
        async with httpx.AsyncClient(timeout=60) as c:
            for m in await self.catalog():
                if key and m["key"] != key:
                    continue
                for inst in m["instances"]:
                    r = await c.post(f"{self.api_root}/api/v1/models/unload", json={"instance_id": inst})
                    n += r.status_code < 400
        return n

    # tone ---------------------------------------------------------------------

    async def learn(self, app) -> Style:
        slack, email = await gather_samples(app)
        if not slack and not email:
            raise RuntimeError("found nothing you wrote (Slack / Microsoft 365 not connected?)")
        sample = "\n".join(f"- {s}" for s in slack[:30])
        sample += "\n\nEMAILS:\n" + "\n---\n".join(email[:6])
        notes = await self.chat(
            "You analyse writing style. Write 6 bullet points, each under 20 words, describing how this "
            "person writes: tone, length, capitalisation, punctuation, greetings/sign-offs, typical phrases. "
            "Plain text, no markdown, no preamble.",
            f"SLACK MESSAGES:\n{sample}", max_tokens=420, temperature=0.2,
        )
        self.style = Style(notes=notes, slack=slack, email=email, built_at=time.time())
        self.style.save()
        return self.style

    def _voice(self, kind: str) -> str:
        s = self.style
        name = self.cfg.get("name") or self.identity.get("name") or "the user"
        notes = s.notes or "Casual, friendly, short. Plain words, no corporate filler."
        examples = (s.slack[:6] if kind == "slack" else s.email[:2]) or s.slack[:5]
        ex = "\n".join(f"• {e}" for e in examples)
        extra = self.cfg.get("tone") or "keep it casual"
        return (f"You write as {name}, replying in their own voice. {extra}.\n"
                f"How they write:\n{notes}\n\nStyle samples (copy the STYLE only):\n{ex}\n\n"
                "Rules: reply to the latest message in the conversation. Stay on its topic. Default to a helpful, "
                "cooperative answer unless the draft signals otherwise. Never copy names, facts, "
                "typos or phrases from the style samples. Don't invent commitments, times or details the draft "
                "doesn't imply. Use slang like 'lol' sparingly, at most once and only if it fits. Never sound like "
                "an assistant. No quotes around the text.")

    # suggestions ----------------------------------------------------------------

    async def suggest(self, kind: str, context: str, draft: str) -> str | None:
        """The text to append after `draft` (or a whole reply if draft is empty)."""
        if not self.enabled:
            return None
        if kind == "slack":
            task = ("Continue the Slack reply draft. Output ONLY the words that come after the draft, "
                    "on one line, short like their messages. If the draft is empty, write the whole reply.")
            max_tokens = 36
        else:
            task = ("Continue the email reply draft. Output ONLY the text that comes after the draft "
                    "(a sentence or two). If the draft is empty, write a short complete reply body without a "
                    "subject line or signature.")
            home = (self.cfg.get("domain") or self.identity.get("domain") or "").lower()
            if home and home not in context.lower().split("reply goes to:")[-1]:
                task += (f" The recipient is outside {home}: stay casual and friendly but no slang, no 'lol', "
                         "no emoji.")
            max_tokens = 110
        user = f"{context}\n\nTheir draft so far: «{draft}»\n\n{task}"
        try:
            out = await self.chat(self._voice(kind), user, max_tokens=max_tokens, temperature=0.35)
            self.last_error = None
        except Exception as exc:
            self.last_error = str(exc)[:200]
            return None
        return clean(out, draft, single_line=kind == "slack")


def clean(out: str, draft: str, single_line: bool) -> str | None:
    s = out.strip().strip("«»\"“”").strip()
    if single_line:
        s = s.splitlines()[0].strip() if s else ""
    # models sometimes repeat the draft before continuing it
    d = draft.strip()
    if d and s.lower().startswith(d.lower()):
        s = s[len(d):]
    elif d:
        tail = d.split()[-1] if d.split() else ""
        if tail and s.lower().startswith(tail.lower() + " ") and len(tail) > 2:
            s = s[len(tail):]
    if not s.strip():
        return None
    if draft and not draft[-1].isspace() and s[0].isalnum():
        s = " " + s.lstrip()
    elif draft and draft[-1].isspace():
        s = s.lstrip().lstrip(",;:")  # "yeah " + ", quick one" would read "yeah , quick one"
        s = s.lstrip()
        if not s:
            return None
    return s

