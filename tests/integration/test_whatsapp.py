from __future__ import annotations

import asyncio
import json
from urllib.parse import parse_qs

import httpx
import pytest

from superagent.api.app import create_app
from superagent.channels import whatsapp as wa
from superagent.channels.whatsapp import (
    WhatsAppBridge,
    make_media_token,
    read_media_token,
    twilio_signature,
    verify_twilio_signature,
)
from superagent.core.orchestrator import Platform

TOKEN = "twilio-secret-token"
ME = "919876543210"
BASE = "https://agent.example.com"


@pytest.fixture
def configured(platform: Platform):
    s = platform.settings
    s.whatsapp_enabled = True
    s.twilio_account_sid = "AC123"
    from pydantic import SecretStr

    s.twilio_auth_token = SecretStr(TOKEN)
    s.twilio_whatsapp_from = "whatsapp:+14155238886"
    s.whatsapp_allowed_numbers = f"+{ME[:2]} {ME[2:]}, +10000000000"
    s.public_base_url = BASE
    return platform


class Twilio:
    """Records what the bridge sends to Twilio's REST API."""

    def __init__(self):
        self.sent: list[dict[str, list[str]]] = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self._handle))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/2010-04-01/Accounts/AC123/Messages.json"
        assert request.headers["authorization"].startswith("Basic ")
        self.sent.append(parse_qs(request.content.decode()))
        return httpx.Response(201, json={"sid": "SM1"})


def test_signature_roundtrip_and_tampering():
    params = {"From": f"whatsapp:+{ME}", "Body": "hello", "MessageSid": "SM9"}
    url = f"{BASE}/channels/whatsapp/twilio"
    signature = twilio_signature(TOKEN, url, params)
    assert verify_twilio_signature(TOKEN, url, params, signature)
    assert not verify_twilio_signature(TOKEN, url, {**params, "Body": "hello!"}, signature)
    assert not verify_twilio_signature(TOKEN, url + "x", params, signature)
    assert not verify_twilio_signature("other-token", url, params, signature)
    assert not verify_twilio_signature(TOKEN, url, params, "")


def test_signature_matches_twilios_published_algorithm():
    # Independent recomputation of the documented algorithm: base64(HMAC-SHA1(token, url + sorted key+value pairs)).
    import base64
    import hashlib
    import hmac

    url, params = "https://mycompany.com/myapp.php?foo=1&bar=2", {"CallSid": "CA1", "Caller": "+1415", "Digits": "1234", "From": "+1415", "To": "+1510"}
    expected = base64.b64encode(hmac.new(b"12345", (url + "".join(k + params[k] for k in sorted(params))).encode(), hashlib.sha1).digest()).decode()
    assert twilio_signature("12345", url, params) == expected


def test_media_tokens_expire_and_cannot_be_forged(configured: Platform):
    s = configured.settings
    token = make_media_token(s, "projects/p1/renders/video.mp4", now=1000.0)
    assert read_media_token(s, token, now=1000.0 + 10) == "projects/p1/renders/video.mp4"
    assert read_media_token(s, token, now=1000.0 + s.media_url_ttl_seconds + 1) is None
    body, _, sig = token.partition(".")
    assert read_media_token(s, f"{body}.{'0' * len(sig)}") is None
    other = make_media_token(s, "projects/p1/../../etc/passwd", now=1000.0)
    assert read_media_token(s, other.split(".")[0] + "." + sig, now=1001.0) is None


def test_sender_tag_fits_the_source_column():
    assert len(wa.sender_tag("whatsapp:+919876543210")) <= 20


async def test_unconfigured_bridge_names_every_missing_setting(platform: Platform):
    assert WhatsAppBridge(platform).problems() == ["TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_WHATSAPP_FROM", "SAX_PUBLIC_BASE_URL", "SAX_WHATSAPP_ALLOWED_NUMBERS"]


async def test_allowlist_matches_numbers_in_any_format(configured: Platform):
    bridge = WhatsAppBridge(configured)
    assert bridge.allowed(f"whatsapp:+{ME}") and bridge.allowed("whatsapp:+10000000000")
    assert not bridge.allowed("whatsapp:+911111111111")


async def test_help_and_empty_messages(configured: Platform):
    bridge = WhatsAppBridge(configured)
    assert "haan / nahi" in await bridge.handle(f"whatsapp:+{ME}", "help")
    assert "haan / nahi" in await bridge.handle(f"whatsapp:+{ME}", "   ")
    assert await bridge.handle(f"whatsapp:+{ME}", "haan") == "Abhi koi approval pending nahi hai."


async def test_command_runs_in_the_background_and_the_result_is_sent_back(configured: Platform):
    twilio = Twilio()
    bridge = WhatsAppBridge(configured, client=twilio.client)
    reply = await bridge.handle(f"whatsapp:+{ME}", "system status dikhao")
    assert "Shuru kar diya" in reply
    execution_id = reply.split("ID: ")[1].split("\n")[0]
    await configured.orchestrator.wait(execution_id)
    await asyncio.wait_for(bridge._watchers[execution_id], 20) if execution_id in bridge._watchers else None
    assert twilio.sent, "the finished result must be delivered"
    message = twilio.sent[-1]
    assert message["To"] == [f"whatsapp:+{ME}"] and message["From"] == ["whatsapp:+14155238886"]
    assert "Ho gaya" in message["Body"][0] and execution_id in message["Body"][0]
    row = await configured.repo.get_execution(execution_id)
    assert row["source"] == wa.sender_tag(ME)
    assert "Status" in await bridge._status(ME) or "SUCCESS" in await bridge._status(ME)


async def _parked_dispatch(configured: Platform, bridge: WhatsAppBridge) -> str:
    """A government dispatch that needs approval, started from WhatsApp's sender tag."""
    from superagent.core.dag import Task
    from superagent.data.documents import write_docx

    write_docx(configured.settings.workspace / "letter.docx", "पत्र", [{"text": "अनुरोध है।"}])
    task = Task(description="issue letter", agent="government", action="issue",
                input={"document_path": "letter.docx", "reference_no": "123/2026", "subject": "पेंशन"})  # fmt: skip
    execution_id = await configured.orchestrator.submit("issue the letter", source=wa.sender_tag(ME), tasks=[task])
    bridge._watch(ME, execution_id)
    for _ in range(150):
        if await bridge._own_pending(ME):
            return execution_id
        await asyncio.sleep(0.1)
    raise AssertionError("the dispatch never asked for approval")


async def test_approval_is_asked_over_whatsapp_and_a_yes_reply_completes_the_work(configured: Platform):
    twilio = Twilio()
    bridge = WhatsAppBridge(configured, client=twilio.client)
    execution_id = await _parked_dispatch(configured, bridge)
    await asyncio.sleep(0.5)
    assert any("Approval chahiye" in m["Body"][0] for m in twilio.sent)
    register = configured.settings.workspace / "registers" / "dispatch_register.xlsx"
    assert not register.exists(), "nothing happens before the person says yes"

    assert "Approve kar diya" in await bridge.handle(f"whatsapp:+{ME}", "haan")
    await asyncio.wait_for(bridge._watchers[execution_id], 30)
    assert register.exists()
    assert "Ho gaya" in twilio.sent[-1]["Body"][0]


async def test_a_no_reply_keeps_the_action_from_happening(configured: Platform):
    twilio = Twilio()
    bridge = WhatsAppBridge(configured, client=twilio.client)
    await _parked_dispatch(configured, bridge)
    assert "Mana kar diya" in await bridge.handle(f"whatsapp:+{ME}", "nahi")
    assert not await bridge._own_pending(ME)
    assert not (configured.settings.workspace / "registers" / "dispatch_register.xlsx").exists()


async def test_another_numbers_approvals_are_not_answerable(configured: Platform):
    bridge = WhatsAppBridge(configured, client=Twilio().client)
    assert await bridge._answer_approval("10000000000", approve=True) == "Abhi koi approval pending nahi hai."


# ------------------------------------------------------------------ HTTP layer
@pytest.fixture
async def http(configured: Platform, monkeypatch):
    twilio = Twilio()
    monkeypatch.setattr("superagent.api.app.WhatsAppBridge", lambda p: WhatsAppBridge(p, client=twilio.client))
    app = create_app(configured)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, twilio


def signed(params: dict[str, str]) -> dict[str, str]:
    return {"X-Twilio-Signature": twilio_signature(TOKEN, f"{BASE}/channels/whatsapp/twilio", params)}


async def test_webhook_rejects_missing_or_bad_signatures(http):
    client, twilio = http
    params = {"From": f"whatsapp:+{ME}", "Body": "help"}
    assert (await client.post("/channels/whatsapp/twilio", data=params)).status_code == 403
    assert (await client.post("/channels/whatsapp/twilio", data=params, headers={"X-Twilio-Signature": "AAAA"})).status_code == 403
    assert not twilio.sent


async def test_webhook_ignores_numbers_that_are_not_allowed(http):
    client, _ = http
    params = {"From": "whatsapp:+911111111111", "Body": "help"}
    response = await client.post("/channels/whatsapp/twilio", data=params, headers=signed(params))
    assert response.status_code == 200 and response.text == "<Response/>"


async def test_webhook_replies_to_an_allowed_sender(http):
    client, _ = http
    params = {"From": f"whatsapp:+{ME}", "Body": "help"}
    response = await client.post("/channels/whatsapp/twilio", data=params, headers=signed(params))
    assert response.status_code == 200 and "<Message>" in response.text and "Super Agent X" in response.text


async def test_webhook_escapes_xml_in_replies(http, monkeypatch):
    client, _ = http

    async def fake(self, sender, text):  # noqa: ANN001, ARG001
        return "a < b & c"

    monkeypatch.setattr(WhatsAppBridge, "handle", fake)
    params = {"From": f"whatsapp:+{ME}", "Body": "x"}
    response = await client.post("/channels/whatsapp/twilio", data=params, headers=signed(params))
    assert "a &lt; b &amp; c" in response.text


async def test_media_link_serves_only_signed_workspace_files(http, configured: Platform):
    client, _ = http
    out = configured.settings.workspace / "projects" / "p" / "renders"
    out.mkdir(parents=True)
    (out / "v.mp4").write_bytes(b"video-bytes")
    (configured.settings.workspace / "secret.env").write_text("KEY=1")
    good = make_media_token(configured.settings, "projects/p/renders/v.mp4")
    assert (await client.get(f"/channels/media/{good}")).content == b"video-bytes"
    assert (await client.get("/channels/media/not-a-token")).status_code == 404
    unsupported = make_media_token(configured.settings, "secret.env")
    assert (await client.get(f"/channels/media/{unsupported}")).status_code == 404
    escape = make_media_token(configured.settings, "../../etc/passwd")
    assert (await client.get(f"/channels/media/{escape}")).status_code in (403, 404)
    expired = make_media_token(configured.settings, "projects/p/renders/v.mp4", now=1.0)
    assert (await client.get(f"/channels/media/{expired}")).status_code == 404


async def test_webhook_is_404_when_whatsapp_is_disabled(platform: Platform):
    app = create_app(platform)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t") as client:
        assert (await client.post("/channels/whatsapp/twilio", data={"From": "x"})).status_code == 404


def test_artifacts_are_linked_only_when_inside_the_workspace(configured: Platform, tmp_path):
    bridge = WhatsAppBridge(configured)
    inside = configured.settings.workspace / "projects" / "p" / "v.mp4"
    inside.parent.mkdir(parents=True)
    inside.write_bytes(b"x")
    outside = tmp_path / "elsewhere.mp4"
    outside.write_bytes(b"x")
    links = bridge._media_links([str(outside), str(inside), str(inside.with_suffix(".exe"))])
    assert len(links) == 1 and links[0].startswith(f"{BASE}/channels/media/")
    _ = json
