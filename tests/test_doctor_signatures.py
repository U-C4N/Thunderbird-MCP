"""Thunderbird 1.5 public contracts through a real MCP client and a fake bridge."""

from __future__ import annotations

import json

import pytest
from mcp import Client

from tbmcp.config import Settings
from tbmcp.doctor import diagnose
from tbmcp.errors import NotConnectedError
from tbmcp.methods import is_read
from tbmcp.operations import receipt
from tbmcp.profile import ThunderbirdProfile
from tbmcp.server import build_server

pytestmark = pytest.mark.anyio
SENDER = {"email": "me@example.invalid", "identityId": "id2", "expected": True, "source": "html"}


def server(bridge, **options):
    return build_server(Settings(toolsets=("compose", "admin"), **options), bridge=bridge)


def live():
    return {
        "connected": True,
        "thunderbird": {
            "experiment": True,
            "addonVersion": "1.5.0",
            "capabilities": {
                "methods": ["x.admin.doctor"],
                "features": {"draftSignaturesV1": True},
            },
        },
    }


async def test_read_only_doctor_summarises_and_never_dumps_private_data(fake_bridge, tmp_path):
    secret = "SENSITIVE MESSAGE / signature / token"
    facts = {
        "accounts": [
            {
                "id": "account1",
                "valid": True,
                "mail": True,
                "identities": [
                    {
                        "id": "id2",
                        "valid": True,
                        "smtp": False,
                        "drafts": False,
                        "signature": {"problem": "SIGNATURE_FILE_MISSING", "signature": secret},
                    },
                    {
                        "id": "id3",
                        "valid": True,
                        "smtp": True,
                        "drafts": None,
                        "signature": {"source": "none"},
                    },
                ],
            }
        ],
        "editor": False,
        "index": "disabled",
        "console": [{"area": "smtp", "repeated": True, "count": 4, "message": secret}],
    }
    bridge = fake_bridge({"x.admin.doctor": facts})

    async def status():
        return {
            **live(),
            "operationJournal": {
                "available": True,
                "writeBlocked": True,
                "counts": {"unknown": 1},
                "error": {"message": secret},
            },
        }

    bridge.status = status
    async with Client(server(bridge, profile=str(tmp_path), read_only=True)) as client:
        result = await client.call_tool("tb_doctor", {})
    assert not result.is_error
    data = result.structured_content
    assert data["status"] == "error" and data["source"] == "live"
    assert secret not in json.dumps(data)
    assert bridge.methods() == ["x.admin.doctor"]
    errors = {x["code"] for x in data["checks"] if x["status"] == "error"}
    assert errors == {"SMTP", "DRAFT_FOLDER", "SIGNATURE_FILE_MISSING", "JOURNAL", "NATIVE_EDITOR"}
    assert {"INDEX_DISABLED", "UNRESOLVED_WRITES", "REPEATED_ERROR"} <= {
        x["code"] for x in data["checks"] if x["status"] == "warning"
    }
    assert any(
        x["target"] == "id3" and x["status"] == "ok"
        for x in data["checks"]
        if x["code"] == "SIGNATURE"
    )
    assert all(x["action"] and x["impact"] for x in data["checks"] if x["status"] != "ok")


async def test_doctor_offline_without_daemon_or_live_account_data(fake_bridge, tmp_path):
    profile = ThunderbirdProfile(tmp_path, "test", True, tmp_path)
    profile.prefs_js.write_text(
        """
user_pref("mail.accountmanager.accounts", "account1");
user_pref("mail.account.account1.server", "server1");
user_pref("mail.server.server1.type", "imap");
user_pref("mail.account.account1.identities", "id5");
user_pref("mail.identity.id5.useremail", "hidden@example.invalid");
user_pref("mail.identity.id5.smtpServer", "smtp5");
user_pref("mail.identity.id5.attach_signature", true);
user_pref("mail.identity.id5.htmlSigText", "SECRET TEXT");
""",
        encoding="utf8",
    )
    bridge = fake_bridge()

    async def unavailable():
        raise NotConnectedError("SECRET TEXT")

    bridge.status = unavailable
    data = await diagnose(bridge, profile)
    assert "SECRET" not in str(data) and "hidden@" not in str(data)
    assert data["source"] == "profile" and not bridge.calls
    assert {"SMTP", "SIGNATURE_SOURCE_MISMATCH", "DAEMON", "BRIDGE"} <= {
        c["code"] for c in data["checks"] if c["status"] == "error"
    }


async def test_doctor_probe_failure_does_not_erase_other_checks(fake_bridge):
    def failure(_):
        raise NotConnectedError("secret")

    data = await diagnose(fake_bridge({"x.admin.doctor": failure}), None, live())
    assert "secret" not in str(data)
    assert {c["code"] for c in data["checks"]} >= {"BRIDGE", "LIVE_PROBE", "CONSOLE"}
    assert data["source"] == "unavailable"
    offline = await diagnose(
        fake_bridge(), None, {"connected": False, "handshake": {"recentFailures": 3}}
    )
    assert "HANDSHAKE" in {c["code"] for c in offline["checks"]}


@pytest.mark.parametrize(
    "message", ["Teklif ektedir.", "Ekteki dosya", "Please see attached.", "Attachment enclosed"]
)
async def test_proposed_preview_checks_without_opening_editor(fake_bridge, message):
    bridge = fake_bridge({"x.identities.signatureInfo": SENDER})
    async with Client(server(bridge, read_only=True)) as client:
        result = await client.call_tool(
            "mail_draft_preview", {"body": message, "expected_identity_id": "id1"}
        )
    assert not result.is_error
    data = result.structured_content
    assert data["signatureStatus"] == "expected" and data["from"] == SENDER["email"]
    assert set(data["warnings"]) == {
        "MISSING_RECIPIENT",
        "MISSING_SUBJECT",
        "POSSIBLE_MISSING_ATTACHMENT",
        "IDENTITY_MISMATCH",
    }
    assert bridge.methods() == ["x.identities.signatureInfo"]


async def test_attachment_preview_only_stats_files_and_can_omit_signature(fake_bridge):
    bridge = fake_bridge({"x.identities.signatureInfo": SENDER, "x.files.stat": {"exists": False}})
    async with Client(server(bridge, read_only=True)) as client:
        result = await client.call_tool(
            "mail_draft_preview",
            {
                "attachments": ["missing.pdf"],
                "to": ["to@example.invalid"],
                "subject": "PDF",
                "signature_mode": "none",
            },
        )
    assert not result.is_error
    assert result.structured_content["signatureStatus"] == "omitted"
    assert set(result.structured_content["warnings"]) == {"ATTACHMENT_NOT_FOUND", "EMPTY_BODY"}
    assert bridge.methods() == ["x.identities.signatureInfo", "x.files.stat"]
    assert all(is_read(m) for m in bridge.methods())


@pytest.mark.parametrize(
    "body,html,expected,warnings",
    [
        ("Hello\r\n-- \r\nİmza", False, "present", []),
        ("Hello", False, "missing", ["SIGNATURE_MISSING"]),
        (
            '<div class="moz-signature">Attached file</div><blockquote><div class="moz-signature">their signature</div></blockquote>',
            True,
            "present",
            ["EMPTY_BODY"],
        ),
        (
            '<p>Hi</p><div class="moz-signature">a</div><pre class="moz-signature">b</pre>',
            True,
            "duplicate",
            ["DUPLICATE_SIGNATURE"],
        ),
        ("Hi\n-- \nA\n-- \nB", False, "duplicate", ["DUPLICATE_SIGNATURE"]),
    ],
)
async def test_saved_preview_of_actual_revision(fake_bridge, body, html, expected, warnings):
    bridge = fake_bridge(
        {
            "x.identities.signatureInfo": SENDER,
            "daemon.drafts.get": {
                "draftRef": "ref",
                "revision": "r1",
                "identityId": "id2",
                "body": body,
                "to": ["a@example.invalid"],
                "subject": "Test",
                "bodyIsHtml": html,
            },
        }
    )
    async with Client(server(bridge, read_only=True)) as client:
        result = await client.call_tool("mail_draft_preview", {"draft_ref": "ref"})
    data = result.structured_content
    assert data["revision"] == "r1" and data["signatureStatus"] == expected
    assert data["warnings"] == warnings
    assert bridge.methods() == ["daemon.drafts.get", "x.identities.signatureInfo"]


async def test_protected_preview_never_infers_a_missing_body_or_signature(fake_bridge):
    bridge = fake_bridge({"daemon.drafts.get": {"reason": "protected_draft", "messageId": 42}})
    async with Client(server(bridge)) as client:
        data = (await client.call_tool("mail_draft_preview", {"message_id": 42})).structured_content
    assert data["body"] is None and data["signatureStatus"] == "unknown"
    assert "BODY_UNAVAILABLE" in data["warnings"] and "EMPTY_BODY" not in data["warnings"]


@pytest.mark.parametrize(
    "inputs",
    [
        {"message_id": 2, "draft_ref": "r"},
        {"message_id": 2, "body": "change"},
        {"draft_ref": "ref", "is_html": False},
    ],
)
async def test_preview_rejects_mixed_inputs(fake_bridge, inputs):
    bridge = fake_bridge()
    async with Client(server(bridge)) as client:
        assert (await client.call_tool("mail_draft_preview", inputs)).is_error
    assert not bridge.calls


async def test_signature_defaults_and_explicit_policies(fake_bridge):
    bridge = fake_bridge(
        {
            "compose.save": {"signatureStatus": "included"},
            "daemon.operations.submit": {"status": "succeeded"},
        }
    )
    async with Client(server(bridge)) as client:
        result = await client.call_tool("mail_draft_save", {"body": "Hi"})
        assert result.structured_content["signatureStatus"] == "included"
        assert bridge.params_for("compose.save")["signatureMode"] == "auto"
        await client.call_tool("mail_compose_open", {"signature_mode": "none"})
        assert bridge.params_for("compose.open")["signatureMode"] == "none"
        common = {"draft_ref": "r", "request_key": "k", "expected_revision": "v"}
        for kw, mode in [
            ({"body": "hello"}, "preserve"),
            ({"signature_mode": "add"}, "add"),
            ({"body": "full", "signature_mode": "replace"}, "replace"),
        ]:
            result = await client.call_tool("mail_draft_update", {**common, **kw})
            assert not result.is_error
            assert bridge.calls[-1][1]["params"]["signatureMode"] == mode
        assert (
            await client.call_tool("mail_draft_update", {**common, "signature_mode": "replace"})
        ).is_error
        assert (
            await client.call_tool(
                "mail_draft_save", {"kind": "template", "signature_mode": "none"}
            )
        ).is_error
    assert receipt({"signatureStatus": "missing", "body": "secret", "warnings": ["secret"]}) == {
        "signatureStatus": "missing",
        "warnings": ["SIGNATURE_MISSING"],
    }


async def test_old_bridge_never_silently_saves_unsigned_draft(fake_bridge):
    bridge = fake_bridge()

    async def old():
        return {
            "connected": True,
            "thunderbird": {"capabilities": {"features": {"draftRead": True}}},
        }

    bridge.status = old
    async with Client(server(bridge)) as client:
        result = await client.call_tool("mail_draft_save", {"body": "hi"})
        assert result.is_error and "UNSUPPORTED_CAPABILITY" in str(result.content)
    assert not bridge.calls
