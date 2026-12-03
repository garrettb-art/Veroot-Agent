"""Front connection for an AI agent (https://dev.frontapp.com/docs/ai-agents).

* Front -> agent: signed webhook events (assign / inbound / mention / unassign).
* Agent -> Front: OAuth client_credentials token, then Front's MCP server tools
  (read_conversation, read_message, get_attachment, add_comment, tag_conversation,
  list_tags, assign_conversation, get_my_identity).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

import httpx

# --------------------------------------------------------------------------- webhook


def verify_signature(secret: str, raw_body: bytes, headers: dict[str, str]) -> bool:
    """base64(HMAC-SHA256(secret, f"{x-front-request-timestamp}:" + raw_body)) == x-front-signature"""
    h = {k.lower(): v for k, v in headers.items()}
    sig, ts = h.get("x-front-signature", ""), h.get("x-front-request-timestamp", "")
    if not sig or not ts or not secret:
        return False
    digest = hmac.new(secret.encode(), ts.encode() + b":" + raw_body, hashlib.sha256).digest()
    return hmac.compare_digest(base64.b64encode(digest).decode(), sig)


def timestamp_is_fresh(headers: dict[str, str], max_age_s: int = 300) -> bool:
    h = {k.lower(): v for k, v in headers.items()}
    try:
        ts_ms = int(h.get("x-front-request-timestamp", "0"))
    except ValueError:
        return False
    return abs(time.time() * 1000 - ts_ms) <= max_age_s * 1000


@dataclass
class Event:
    event_id: str
    type: str
    conversation_id: str
    teammate_id: str = ""
    message_id: str = ""
    comment_id: str = ""

    @classmethod
    def parse(cls, payload: dict) -> "Event":
        return cls(
            event_id=str(payload.get("event_id", "")),
            type=str(payload.get("type", "")),
            conversation_id=str(payload.get("conversation_id", "")),
            teammate_id=str(payload.get("teammate_id", "")),
            message_id=str(payload.get("message_id", "") or ""),
            comment_id=str(payload.get("comment_id", "") or ""),
        )


# --------------------------------------------------------------------------- oauth


class TokenProvider:
    def __init__(self, auth_url: str, client_id: str, client_secret: str, http: httpx.Client | None = None):
        self.auth_url, self.client_id, self.client_secret = auth_url, client_id, client_secret
        self.http = http or httpx.Client(timeout=30)
        self._token, self._expires = "", 0.0
        self._lock = threading.Lock()

    def get(self) -> str:
        with self._lock:
            if self._token and time.time() < self._expires - 60:
                return self._token
            r = self.http.post(self.auth_url, data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            })
            r.raise_for_status()
            d = r.json()
            self._token = d["access_token"]
            self._expires = time.time() + int(d.get("expires_in", 900))
            return self._token


# --------------------------------------------------------------------------- MCP


class _LoopThread:
    """Runs async MCP calls on a private event loop so the rest of the app can stay synchronous."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

    def run(self, coro, timeout: float = 120):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)


def _result_to_python(result: Any) -> Any:
    structured = getattr(result, "structuredContent", None)
    if structured:
        return structured
    texts = [getattr(c, "text", "") for c in (getattr(result, "content", None) or []) if getattr(c, "text", None)]
    text = "\n".join(texts)
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return text


class FrontMCPError(RuntimeError):
    pass


class FrontMCP:
    def __init__(self, mcp_url: str, tokens: TokenProvider):
        self.mcp_url = mcp_url
        self.tokens = tokens
        self._loop = _LoopThread()
        self._tag_ids: dict[str, str] = {}
        self._me: str = ""

    async def _call(self, name: str, args: dict) -> Any:
        from mcp import ClientSession
        from mcp.client import streamable_http as sh

        headers = {"Authorization": f"Bearer {self.tokens.get()}"}
        if hasattr(sh, "streamable_http_client"):  # mcp >= 2
            http = sh.create_mcp_http_client(headers=headers)
            ctx = sh.streamable_http_client(self.mcp_url, http_client=http)
        else:  # mcp 1.x
            ctx = sh.streamablehttp_client(self.mcp_url, headers=headers)
        async with ctx as streams:
            read, write = streams[0], streams[1]
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(name, args)
        if getattr(result, "isError", False):
            raise FrontMCPError(f"{name} failed: {_result_to_python(result)}")
        return _result_to_python(result)

    def call(self, name: str, args: dict | None = None) -> Any:
        return self._loop.run(self._call(name, args or {}))

    # --- convenience ------------------------------------------------------
    def my_id(self) -> str:
        if not self._me:
            found = find_ids(self.call("get_my_identity"), "tea_")
            self._me = found[0] if found else ""
        return self._me

    def read_conversation(self, conversation_id: str) -> Any:
        return self.call("read_conversation", {"conversationId": conversation_id, "limit": 200})

    def read_message(self, message_id: str) -> Any:
        return self.call("read_message", {"messageId": message_id})

    def attachment_url(self, attachment_id: str) -> tuple[str, dict]:
        data = self.call("get_attachment", {"attachmentId": attachment_id})
        urls = re.findall(r"https://[^\s\"'<>)]+", json.dumps(data) if not isinstance(data, str) else data)
        if not urls:
            raise FrontMCPError(f"No download URL for {attachment_id}")
        meta = data if isinstance(data, dict) else {}
        return urls[0], meta

    def download(self, url: str) -> bytes:
        r = httpx.get(url, follow_redirects=True, timeout=120)
        if r.status_code in (401, 403):
            r = httpx.get(url, follow_redirects=True, timeout=120,
                          headers={"Authorization": f"Bearer {self.tokens.get()}"})
        r.raise_for_status()
        return r.content

    def comment(self, conversation_id: str, body: str) -> None:
        self.call("add_comment", {"conversationId": conversation_id, "body": body})

    def tag_id(self, name: str) -> str | None:
        if name.lower() not in self._tag_ids:
            data = self.call("list_tags", {"name_query": name, "limit": 100})
            for d in walk_dicts(data):
                if str(d.get("id", "")).startswith("tag_") and d.get("name"):
                    self._tag_ids[str(d["name"]).lower()] = d["id"]
        return self._tag_ids.get(name.lower())

    def tag(self, conversation_id: str, add: list[str] = (), remove: list[str] = ()) -> None:
        add_ids = [t for t in (self.tag_id(n) for n in add) if t]
        rem_ids = [t for t in (self.tag_id(n) for n in remove) if t]
        if add_ids or rem_ids:
            self.call("tag_conversation", {"conversationId": conversation_id,
                                           "addTags": add_ids, "removeTags": rem_ids})

    def unassign(self, conversation_id: str) -> None:
        self.call("assign_conversation", {"conversationId": conversation_id, "assigneeId": None})


# --------------------------------------------------------------------------- parsing helpers
# Front notes that MCP/webhook payloads can change additively, so parsing is deliberately loose.


def walk_dicts(obj: Any):
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            yield cur
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(reversed(cur))


def as_text(obj: Any) -> str:
    return obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, indent=1)


def find_ids(obj: Any, prefix: str) -> list[str]:
    seen: list[str] = []
    for m in re.finditer(rf"\b{re.escape(prefix)}[A-Za-z0-9]+", as_text(obj)):
        if m.group(0) not in seen:
            seen.append(m.group(0))
    return seen


@dataclass
class AttachmentRef:
    id: str
    filename: str = ""
    content_type: str = ""


def attachments_in(message: Any) -> list[AttachmentRef]:
    refs: dict[str, AttachmentRef] = {}
    for d in walk_dicts(message):
        aid = str(d.get("id") or d.get("attachment_id") or d.get("attachmentId") or "")
        if aid.startswith("fil_"):
            refs[aid] = AttachmentRef(aid, str(d.get("filename") or d.get("name") or ""),
                                      str(d.get("content_type") or d.get("contentType") or ""))
    for aid in find_ids(message, "fil_"):
        refs.setdefault(aid, AttachmentRef(aid))
    return list(refs.values())


def comment_text(conversation: Any, comment_id: str) -> str:
    for d in walk_dicts(conversation):
        if d.get("id") == comment_id:
            return str(d.get("body") or d.get("text") or d.get("content") or as_text(d))
    text = as_text(conversation)
    i = text.find(comment_id)
    return text[i:i + 600] if i >= 0 else ""
