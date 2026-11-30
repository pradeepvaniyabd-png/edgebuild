"""WhatsApp through Twilio (sandbox or a Twilio number): no Meta account is created by you.

Security model
- Every inbound webhook must carry a valid ``X-Twilio-Signature`` (HMAC-SHA1 with your Twilio auth token over the public URL
  and form fields). Unsigned or forged requests are rejected.
- Only numbers in ``SAX_WHATSAPP_ALLOWED_NUMBERS`` may command the agent; everyone else is ignored without a reply.
- Approvals are given by replying "haan"/"yes" or "nahi"/"no" from the same allowed number. The agent never exports,
  publishes or spends over budget without that reply.
- Videos and images leave as short-lived, signed, single-purpose links limited to the project output folders.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from ..config import Settings
from ..core.events import TERMINAL_EVENT
from ..errors import SecurityError
from ..observability import get_logger
from ..types import ExecutionStatus

log = get_logger("whatsapp")

TWILIO_API = "https://api.twilio.com/2010-04-01"
MEDIA_SUFFIXES = {".mp4", ".mov", ".png", ".jpg", ".jpeg", ".webp", ".wav", ".mp3", ".srt", ".pdf"}
_YES = {"haan", "han", "ha", "yes", "y", "ok", "okay", "approve", "kar do", "theek hai", "हाँ", "हां"}
_NO = {"nahi", "nahin", "na", "no", "n", "deny", "cancel", "रुको", "नहीं"}
HELP = (
    "Super Agent X\n"
    "• Koi bhi kaam likhiye, jaise: chai wale ki kahani ka 20 second ka video banao\n"
    "• status: aakhri kaam ki sthiti\n"
    "• haan / nahi: approval dena ya mana karna\n"
    "• help: ye message"
)


def digits(value: str) -> str:
    return re.sub(r"\D", "", value.removeprefix("whatsapp:"))


def sender_tag(number: str) -> str:
    """Compact id stored in executions.source (a 20-character column)."""
    return f"wa:{digits(number)[-12:]}"


def twilio_signature(auth_token: str, url: str, params: dict[str, str]) -> str:
    payload = url + "".join(f"{key}{params[key]}" for key in sorted(params))
    digest = hmac.new(auth_token.encode(), payload.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def verify_twilio_signature(auth_token: str, url: str, params: dict[str, str], signature: str) -> bool:
    return bool(signature) and hmac.compare_digest(twilio_signature(auth_token, url, params), signature)


# --------------------------------------------------------------------------- signed media links
def _media_key(settings: Settings) -> bytes:
    token = settings.twilio_auth_token.get_secret_value() if settings.twilio_auth_token else ""
    return hashlib.sha256(b"sax-media-link:" + token.encode()).digest()


def make_media_token(settings: Settings, relative_path: str, *, now: float | None = None) -> str:
    expires = int((now if now is not None else time.time()) + settings.media_url_ttl_seconds)
    body = base64.urlsafe_b64encode(f"{expires}|{relative_path}".encode()).decode().rstrip("=")
    signature = hmac.new(_media_key(settings), body.encode(), hashlib.sha256).hexdigest()[:40]
    return f"{body}.{signature}"


def read_media_token(settings: Settings, token: str, *, now: float | None = None) -> str | None:
    """The relative path if the token is authentic and unexpired, else None."""
    body, _, signature = token.partition(".")
    expected = hmac.new(_media_key(settings), body.encode(), hashlib.sha256).hexdigest()[:40]
    if not signature or not hmac.compare_digest(signature, expected):
        return None
    try:
        expires, _, path = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode().partition("|")
        if int(expires) < (now if now is not None else time.time()) or not path:
            return None
    except (ValueError, UnicodeDecodeError):
        return None
    return path


class WhatsAppBridge:
    def __init__(self, platform: Any, *, client: httpx.AsyncClient | None = None):
        self.p = platform
        self.settings: Settings = platform.settings
        self._client = client
        self._watchers: dict[str, asyncio.Task[None]] = {}
        self._last: dict[str, str] = {}  # sender digits -> latest execution id

    # ------------------------------------------------------------------ configuration
    @property
    def configured(self) -> bool:
        s = self.settings
        return bool(s.whatsapp_enabled and s.twilio_account_sid and s.twilio_auth_token and s.twilio_whatsapp_from and s.public_base_url)

    def problems(self) -> list[str]:
        s = self.settings
        missing = []
        if not s.twilio_account_sid:
            missing.append("TWILIO_ACCOUNT_SID")
        if not s.twilio_auth_token:
            missing.append("TWILIO_AUTH_TOKEN")
        if not s.twilio_whatsapp_from:
            missing.append("TWILIO_WHATSAPP_FROM")
        if not s.public_base_url:
            missing.append("SAX_PUBLIC_BASE_URL")
        if not s.whatsapp_allowed:
            missing.append("SAX_WHATSAPP_ALLOWED_NUMBERS")
        return missing

    def webhook_url(self) -> str:
        return f"{(self.settings.public_base_url or '').rstrip('/')}/channels/whatsapp/twilio"

    def verify(self, params: dict[str, str], signature: str) -> bool:
        token = self.settings.twilio_auth_token
        return bool(token) and verify_twilio_signature(token.get_secret_value(), self.webhook_url(), params, signature)  # type: ignore[union-attr]

    def allowed(self, sender: str) -> bool:
        return digits(sender) in self.settings.whatsapp_allowed

    # ------------------------------------------------------------------ inbound
    async def handle(self, sender: str, text: str) -> str:
        """Reply text for one allowed sender's message (long work continues in the background)."""
        who = digits(sender)
        body = " ".join(text.split())
        if not body:
            return HELP
        lowered = body.lower().strip(" .!")
        if lowered in {"help", "madad", "start", "hi", "hello", "namaste"}:
            return HELP
        if lowered in _YES | _NO:
            return await self._answer_approval(who, approve=lowered in _YES)
        if lowered in {"status", "sthiti"}:
            return await self._status(who)
        execution_id = await self.p.orchestrator.submit(body, source=sender_tag(who))
        self._last[who] = execution_id
        self._watch(who, execution_id)
        return f"Shuru kar diya ✅\nID: {execution_id}\nPura hone par yahin bhejunga. Approval chahiye hui to pooch lunga."

    async def _own_pending(self, who: str) -> list[dict[str, Any]]:
        tag = sender_tag(who)
        pending = await self.p.repo.list_approvals(status="PENDING")
        mine = []
        for approval in pending:
            execution = await self.p.repo.get_execution(approval["execution_id"]) if approval.get("execution_id") else None
            if execution and execution["source"] == tag:
                mine.append(approval)
        return mine

    async def _answer_approval(self, who: str, *, approve: bool) -> str:
        mine = await self._own_pending(who)
        if not mine:
            return "Abhi koi approval pending nahi hai."
        approval = mine[-1]  # oldest first: the one that has waited longest
        decided = await self.p.approvals.decide(approval["id"], approve, decided_by=sender_tag(who))
        if decided is None:
            return "Ye approval ab maujood nahi hai."
        eid = decided.get("execution_id")
        row = await self.p.repo.get_execution(eid) if eid else None
        if approve and eid and row and row["status"] == "WAITING_APPROVAL" and eid not in self.p.orchestrator._background:
            await self.p.orchestrator.resume(eid, wait=False)
        left = len(mine) - 1
        tail = f" {left} aur approval baaki hai." if left else ""
        return ("Approve kar diya ✅" if approve else "Mana kar diya ❌") + f" ({decided['action']}).{tail}"

    async def _status(self, who: str) -> str:
        eid = self._last.get(who)
        if not eid:
            rows = [r for r in await self.p.repo.list_executions(limit=20) if r["source"] == sender_tag(who)]
            eid = rows[0]["id"] if rows else None
        row = await self.p.repo.get_execution(eid) if eid else None
        if not row:
            return "Abhi tak aapka koi kaam nahi mila."
        tasks = await self.p.repo.load_tasks(row["id"])
        done = sum(1 for t in tasks if t["status"] == "SUCCESS")
        return f"{row['status']} · {done}/{len(tasks)} steps\nID: {row['id']}\n{row['command'][:120]}"

    # ------------------------------------------------------------------ watching an execution
    def _watch(self, who: str, execution_id: str) -> None:
        task = asyncio.create_task(self._follow(who, execution_id), name=f"whatsapp:{execution_id}")
        self._watchers[execution_id] = task
        task.add_done_callback(self._forget(execution_id))

    def _forget(self, execution_id: str) -> Callable[[asyncio.Future[Any]], None]:
        def done(_task: asyncio.Future[Any]) -> None:
            self._watchers.pop(execution_id, None)

        return done

    async def _follow(self, who: str, execution_id: str, *, max_wait: float = 86400.0) -> None:
        events = self.p.events
        queue = events.subscribe(execution_id)
        asked: set[str] = set()
        try:
            async with asyncio.timeout(max_wait):
                while True:
                    event = await queue.get()
                    if event["type"] == "approval.requested":
                        payload = event["payload"]
                        asked.add(payload.get("id", ""))
                        await self.send(who, _approval_prompt(payload))
                    elif event["type"] == TERMINAL_EVENT:
                        status = ExecutionStatus(event["payload"]["status"])
                        if status is ExecutionStatus.WAITING_APPROVAL:
                            await self._remind_pending(who, execution_id, asked)
                            continue  # the run resumes after the reply
                        await self._deliver_final(who, execution_id)
                        return
        except TimeoutError:
            await self.send(who, f"{execution_id}: 24 ghante mein jawab nahi aaya, isliye follow-up band. Dobara dekhne ke liye 'status' likhiye.")
        except Exception:
            log.exception("whatsapp follow-up failed for %s", execution_id)
        finally:
            events.unsubscribe(execution_id, queue)

    async def _remind_pending(self, who: str, execution_id: str, asked: set[str]) -> None:
        for approval in await self.p.repo.list_approvals(status="PENDING", execution_id=execution_id):
            if approval["id"] not in asked:
                asked.add(approval["id"])
                await self.send(who, _approval_prompt(approval))

    async def _deliver_final(self, who: str, execution_id: str) -> None:
        row = await self.p.repo.get_execution(execution_id)
        result = (row or {}).get("result") or {}
        status = (row or {}).get("status", "?")
        text = (result.get("final_text") or "").strip()
        head = {"SUCCESS": "Ho gaya ✅", "PARTIAL": "Aadha hua ⚠️", "FAILED": "Fail hua ❌", "CANCELLED": "Rok diya"}.get(status, status)
        error = (row or {}).get("error")
        message = f"{head}\nID: {execution_id}\n" + (text[:900] if text else "") + (f"\nWajah: {str(error)[:300]}" if error else "")
        media = self._media_links(result.get("artifacts") or [])
        await self.send(who, message.strip(), media_urls=media[:1])
        for url in media[1:3]:
            await self.send(who, "", media_urls=[url])

    def _media_links(self, artifacts: list[str]) -> list[str]:
        links: list[str] = []
        base = (self.settings.public_base_url or "").rstrip("/")
        for artifact in artifacts:
            path = Path(artifact)
            if path.suffix.lower() not in MEDIA_SUFFIXES or not path.is_file():
                continue
            try:
                relative = str(self.p.sandbox.resolve(path).relative_to(self.settings.workspace))
            except (SecurityError, ValueError):
                log.warning("not linking %s: outside the workspace", path.name)
                continue
            links.append(f"{base}/channels/media/{make_media_token(self.settings, relative)}")
        # video first: it is what the person is waiting for
        return sorted(links, key=lambda u: 0 if ".mp4" in u else 1)

    # ------------------------------------------------------------------ outbound
    async def send(self, to: str, body: str, *, media_urls: list[str] | None = None) -> bool:
        s = self.settings
        if not (s.twilio_account_sid and s.twilio_auth_token and s.twilio_whatsapp_from):
            log.warning("whatsapp send skipped: not configured")
            return False
        data: dict[str, str | list[str]] = {"From": s.twilio_whatsapp_from, "To": f"whatsapp:+{digits(to)}"}
        if body:
            data["Body"] = body[:1500]
        if media_urls:
            data["MediaUrl"] = list(media_urls)
        client = self._client or httpx.AsyncClient(timeout=30)
        try:
            response = await client.post(
                f"{TWILIO_API}/Accounts/{s.twilio_account_sid}/Messages.json", data=data,
                auth=(s.twilio_account_sid, s.twilio_auth_token.get_secret_value()),
            )  # fmt: skip
            if response.status_code >= 300:
                log.warning("twilio rejected a message (%s): %s", response.status_code, response.text[:200])
                return False
            return True
        except httpx.HTTPError:
            log.warning("could not reach twilio", exc_info=True)
            return False
        finally:
            if self._client is None:
                await client.aclose()

    async def aclose(self) -> None:
        for task in list(self._watchers.values()):
            task.cancel()
        if self._client is not None:
            await self._client.aclose()


def _approval_prompt(approval: dict[str, Any]) -> str:
    return (
        f"⏸ Approval chahiye: {approval.get('action')}\n{str(approval.get('reason') or '')[:300]}\n"
        "Jawab dein: haan  ya  nahi"
    )
