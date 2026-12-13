"""Jarvis reasoning loop on the Claude API (manual tool loop with human approval gates).

A manual loop (rather than the SDK tool runner) is used because elevated actions
must wait for a human "yes" from the HUD or by voice before they run.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..security.permissions import ActionContext
from .persona import SYSTEM_PROMPT

log = logging.getLogger(__name__)

MAX_STEPS = 12
MAX_MESSAGES = 60
IDLE_RESET_S = 3 * 3600
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class BrainUnavailable(Exception):
    pass


@dataclass
class Conversation:
    messages: list[dict[str, Any]] = field(default_factory=list)
    updated: float = field(default_factory=time.time)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    recap: str = ""


def _text_of(content) -> str:
    out = []
    for b in content or []:
        t = getattr(b, "type", None) if not isinstance(b, dict) else b.get("type")
        if t == "text":
            out.append(b.text if not isinstance(b, dict) else b.get("text", ""))
    return "".join(out)


class Brain:
    def __init__(self, config, bus, toolbox):
        self.config = config
        self.bus = bus
        self.toolbox = toolbox
        self._client = None
        self._client_key = None
        self.conversations: dict[str, Conversation] = {}
        self.usage = {"input": 0, "output": 0, "cache_read": 0, "requests": 0}

    # ----- client ------------------------------------------------------
    def client(self):
        key = self.config.get("anthropic_api_key") or None
        if self._client is None or key != self._client_key:
            import anthropic  # imported lazily: ~30 MB we only pay for once Claude is used

            try:
                self._client = anthropic.AsyncAnthropic(api_key=key, max_retries=2, timeout=300) if key \
                    else anthropic.AsyncAnthropic(max_retries=2, timeout=300)
            except Exception as e:  # noqa: BLE001 - missing credentials
                raise BrainUnavailable(
                    "No Anthropic credentials. Add your API key in the setup wizard (or run `ant auth login`)."
                ) from e
            self._client_key = key
        return self._client

    def reset(self, channel: str) -> None:
        self.conversations.pop(channel, None)

    def _conversation(self, channel: str) -> Conversation:
        conv = self.conversations.get(channel)
        now = time.time()
        if conv and (len(conv.messages) > MAX_MESSAGES or now - conv.updated > IDLE_RESET_S):
            recap = self._recap(conv)
            conv = Conversation(recap=recap)
            self.conversations[channel] = conv
        if conv is None:
            conv = Conversation()
            self.conversations[channel] = conv
        return conv

    @staticmethod
    def _recap(conv: Conversation) -> str:
        lines = []
        for m in conv.messages[-12:]:
            if m["role"] == "user" and isinstance(m["content"], str):
                lines.append("User: " + m["content"].split("\n", 1)[-1][:300])
            elif m["role"] == "assistant":
                t = _text_of(m["content"])
                if t:
                    lines.append("You: " + t[:300])
        return "\n".join(lines[-8:])

    def _context_line(self, ctx: ActionContext, extra: str | None) -> str:
        now = datetime.now().strftime("%A %d %B %Y, %H:%M")
        title = self.config.get("user_title", "sir")
        line = f"[context: {now} · channel: {ctx.channel} · title: {title} · permission ceiling: {ctx.max_tier.label}]"
        if extra:
            line += f"\n[background: {extra}]"
        return line

    # ----- main entry --------------------------------------------------
    async def ask(self, channel: str, text: str, ctx: ActionContext, on_text: Callable[[str], None] | None = None,
                  effort: str | None = None, extra_context: str | None = None) -> str:
        conv = self._conversation(channel)
        async with conv.lock:
            content = self._context_line(ctx, extra_context) + "\n" + text
            if conv.recap and not conv.messages:
                content = f"[recap of our earlier conversation]\n{conv.recap}\n\n" + content
            self._add_user(conv, content)
            try:
                return await self._loop(conv, ctx, on_text, effort or self.config.get("effort", "medium"))
            except asyncio.CancelledError:
                self._repair(conv)
                raise
            except Exception:
                self._repair(conv)
                raise
            finally:
                conv.updated = time.time()

    @staticmethod
    def _add_user(conv: Conversation, text: str) -> None:
        if conv.messages and conv.messages[-1]["role"] == "user":
            last = conv.messages[-1]
            if isinstance(last["content"], str):
                last["content"] = [{"type": "text", "text": last["content"]}]
            last["content"].append({"type": "text", "text": text})
        else:
            conv.messages.append({"role": "user", "content": text})

    @staticmethod
    def _repair(conv: Conversation) -> None:
        """After an interruption, drop a trailing assistant turn whose tool calls never got results."""
        msgs = conv.messages
        if msgs and msgs[-1]["role"] == "assistant":
            blocks = msgs[-1]["content"]
            if any((getattr(b, "type", None) or (b.get("type") if isinstance(b, dict) else None)) == "tool_use"
                   for b in blocks):
                msgs.pop()

    async def _stream_once(self, client, kwargs: dict, on_text):
        use_fallbacks = self.config.get("use_refusal_fallbacks", True)
        if use_fallbacks:
            manager = client.beta.messages.stream(**kwargs, betas=[FALLBACK_BETA], fallbacks="default")
        else:
            manager = client.messages.stream(**kwargs)
        async with manager as stream:
            async for event in stream:
                if event.type == "text" and on_text:
                    on_text(event.text)
            return await stream.get_final_message()

    async def _loop(self, conv: Conversation, ctx: ActionContext, on_text, effort: str) -> str:
        import anthropic

        client = self.client()
        tools = self.toolbox.definitions()
        spoken: list[str] = []
        json_retries = 0
        step = 0
        while step < MAX_STEPS:
            kwargs = dict(
                model=self.config.get("model", "claude-opus-5-5"),
                max_tokens=16000,
                system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
                tools=tools,
                messages=conv.messages,
                thinking={"type": "adaptive"},
                output_config={"effort": effort},
            )
            try:
                msg = await self._stream_once(client, kwargs, on_text)
                json_retries = 0
            except ValueError:
                # Tool-input JSON the SDK could not parse at all (eager input streaming): re-issue the turn.
                json_retries += 1
                if json_retries > 2:
                    raise
                continue
            except TypeError as e:
                if "authentication" in str(e).lower():
                    raise BrainUnavailable(
                        "I don't have Anthropic credentials yet. Add your API key in Settings, or run ant auth login."
                    ) from e
                raise
            except anthropic.AuthenticationError as e:
                raise BrainUnavailable("The Anthropic API key was rejected. Update it in Settings.") from e
            except anthropic.PermissionDeniedError as e:
                raise BrainUnavailable("This API key lacks permission for the selected model.") from e
            except anthropic.NotFoundError as e:
                raise BrainUnavailable(f"Model '{kwargs['model']}' was not found.") from e
            except anthropic.RateLimitError as e:
                raise BrainUnavailable("Claude is rate limiting us at the moment. Try again shortly.") from e
            except anthropic.APIStatusError as e:
                raise BrainUnavailable(f"Claude API error ({e.status_code}).") from e
            except anthropic.APIConnectionError as e:
                raise BrainUnavailable("I can't reach the Claude API — check the internet connection.") from e
            step += 1
            self._account(msg)
            conv.messages.append({"role": "assistant", "content": msg.content})
            text = _text_of(msg.content)
            if text:
                spoken.append(text)
            if msg.stop_reason == "refusal":
                note = "I'm afraid I can't help with that one."
                if on_text:
                    on_text(note)
                spoken.append(note)
                conv.messages.pop()  # don't replay a refused turn
                break
            tool_uses = [b for b in msg.content if getattr(b, "type", "") == "tool_use"]
            if not tool_uses:
                break
            if msg.stop_reason == "max_tokens":
                conv.messages.pop()
                spoken.append("That request ran past my output limit; could you narrow it down?")
                break
            results = await asyncio.gather(*(self.toolbox.run(b.name, b.input, ctx) for b in tool_uses))
            conv.messages.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": b.id, "content": r.text, **({"is_error": True} if r.error else {})}
                for b, r in zip(tool_uses, results, strict=True)
            ]})
        else:
            spoken.append("I've stopped after several steps; shall I continue?")
        return "\n".join(s for s in spoken if s).strip()

    def _account(self, msg) -> None:
        u = getattr(msg, "usage", None)
        if not u:
            return
        self.usage["requests"] += 1
        self.usage["input"] += getattr(u, "input_tokens", 0) or 0
        self.usage["output"] += getattr(u, "output_tokens", 0) or 0
        self.usage["cache_read"] += getattr(u, "cache_read_input_tokens", 0) or 0
