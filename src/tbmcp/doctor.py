"""Shared CLI/MCP diagnostics. Findings use fixed text, never raw logs or prefs."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections import Counter
from pathlib import Path

from .addon_build import addon_version
from .errors import TbmcpError
from .profile import ProfileSnapshot, ThunderbirdProfile

_INSTALL = "Run tbmcp install-addon and restart Thunderbird."
_ACCOUNT = "Check Account Settings and Manage Identities in Thunderbird."
_SIGNATURE = "Check the signature text or select an existing signature file in Account Settings."
_RETRY = "Open Thunderbird with the selected profile and run Doctor again."
_MODULES = {
    "admin",
    "accounts",
    "drafts",
    "identities",
    "gloda",
    "smtp",
    "files",
    "batch",
    "calendar",
    "filters",
    "junk",
    "prefs",
    "openpgp",
    "vfolders",
}


def _offline(profile: ThunderbirdProfile | None) -> dict:
    """Only infer facts explicitly present on disk. Defaults live in Thunderbird."""
    if not profile or not profile.prefs_js.is_file():
        return {}
    snapshot = ProfileSnapshot.load(profile)
    prefs = snapshot.prefs
    servers = {server["serverKey"]: server for server in snapshot.outgoing_servers()}
    accounts = []
    for account in snapshot.accounts():
        kind = account.get("server", {}).get("type")
        identities = []
        for key, identity in zip(account["identityKeys"], account["identities"], strict=True):
            smtp = identity.get("smtpServer") or prefs.get("mail.smtp.defaultserver")
            server = servers.get(smtp)
            signature = None
            if identity.get("attach_signature"):
                path = identity.get("sig_file")
                relative = identity.get("sig_file-rel")
                if isinstance(relative, str) and relative.startswith("[ProfD]"):
                    path = str(profile.path / relative.removeprefix("[ProfD]"))
                if path and not str(path).startswith(("//", "\\\\")) and Path(path).is_absolute():
                    signature = {
                        "source": "file",
                        "problem": None if Path(path).is_file() else "SIGNATURE_FILE_MISSING",
                    }
                elif not path and not identity.get("sig_file-rel"):
                    signature = {"source": "file", "problem": "SIGNATURE_SOURCE_MISMATCH"}
            else:
                signature = {"source": "text" if identity.get("htmlSigText") else "none"}
            smtp_ok = None
            if smtp:
                port = (server or {}).get("port", 0)
                smtp_ok = bool(
                    server and server.get("hostname") and type(port) is int and 0 <= port <= 65535
                )
            identities.append(
                {
                    "id": key,
                    "valid": "@" in str(identity.get("useremail", "")),
                    "signature": signature,
                    "smtp": smtp_ok,
                    "drafts": False if identity.get("draft_folder") == "" else None,
                }
            )
        accounts.append(
            {
                "id": account["accountKey"],
                "valid": bool(kind),
                "mail": kind in {"imap", "pop3", "ews", "exchange"},
                "identities": identities,
            }
        )
    index = prefs.get("mailnews.database.global.indexer.enabled")
    return {"accounts": accounts, "index": "disabled" if index is False else None}


class Findings:
    def __init__(self):
        self.rows = []

    def add(self, code, status, message, impact="", action="", target=None):
        row = {
            "code": code,
            "status": status,
            "message": message,
            "impact": impact,
            "action": action,
        }
        if target and re.fullmatch(r"(?:id|account)\d+", str(target)):
            row["target"] = target
        self.rows.append(row)

    def check(self, code, value, label, impact, action, target=None):
        if value is None:
            self.add(code, "unknown", label + " could not be verified", impact, _RETRY, target)
        elif value:
            self.add(code, "ok", label, target=target)
        else:
            self.add(code, "error", label + " failed", impact, action, target)

    def accounts(self, accounts):
        if accounts is None:
            self.add(
                "ACCOUNTS",
                "unknown",
                "Account settings unavailable",
                "Sender, SMTP, signature and Drafts checks are incomplete.",
                _RETRY,
            )
            return
        if not accounts:
            self.add(
                "ACCOUNTS",
                "warning",
                "No accounts configured",
                "There is no configured sender.",
                _ACCOUNT,
            )
        for account in accounts:
            target = account.get("id")
            self.check(
                "ACCOUNT",
                account.get("valid"),
                "Incoming server configuration",
                "This account may be unavailable.",
                _ACCOUNT,
                target,
            )
            identities = account.get("identities")
            if identities is None or (not identities and account.get("mail")):
                self.check(
                    "IDENTITY",
                    None if identities is None else False,
                    "Sending identity",
                    "No sender could be resolved.",
                    _ACCOUNT,
                    target,
                )
            for identity in identities or []:
                key = identity.get("id")
                self.check(
                    "IDENTITY",
                    identity.get("valid"),
                    "Sender address",
                    "The From address may be invalid.",
                    _ACCOUNT,
                    key,
                )
                self.check(
                    "SMTP",
                    identity.get("smtp"),
                    "SMTP server configuration",
                    "This sender may be unable to send.",
                    "Check the assigned outgoing server, hostname and port.",
                    key,
                )
                self.check(
                    "DRAFT_FOLDER",
                    identity.get("drafts"),
                    "Drafts folder",
                    "Saving drafts may fail.",
                    "Check Copies & Folders for this identity.",
                    key,
                )
                sig = identity.get("signature")
                if sig is None:
                    self.add(
                        "SIGNATURE",
                        "unknown",
                        "Signature source could not be verified",
                        "Automatic signature insertion could not be checked.",
                        _SIGNATURE,
                        key,
                    )
                elif sig.get("problem"):
                    reason = sig["problem"]
                    if reason not in {"SIGNATURE_SOURCE_MISMATCH", "SIGNATURE_FILE_MISSING"}:
                        reason = "SIGNATURE_FILE_UNAVAILABLE"
                    self.add(
                        reason,
                        "error",
                        "File mode without a signature file"
                        if reason == "SIGNATURE_SOURCE_MISMATCH"
                        else "Signature file missing or unreadable",
                        "Automatic drafts may be blocked.",
                        _SIGNATURE,
                        key,
                    )
                else:
                    self.add(
                        "SIGNATURE",
                        "ok",
                        "No automatic signature configured"
                        if sig.get("source") == "none"
                        else "Signature source configured",
                        target=key,
                    )

    def report(self, source, connected):
        counts = Counter(row["status"] for row in self.rows)
        levels = ("error", "warning", "unknown", "ok")
        return {
            "connected": connected,
            "source": source,
            "status": next(k for k in levels if counts[k]),
            "summary": {k: counts[k] for k in levels},
            "checks": self.rows,
        }


async def diagnose(
    bridge, profile: ThunderbirdProfile | None, state=None, *, startup=None, tool_call=None
) -> dict:
    out = Findings()
    if state is None:
        try:
            state = await bridge.status()
        except Exception:
            state = {"error": True}
        # The first MCP call can start the daemon just before the bridge polls
        # its pairing file. CLI callers supply a state and control their own wait.
        if not state.get("connected") and (state.get("daemon") or {}).get("uptimeSeconds", 60) < 5:
            with contextlib.suppress(TbmcpError, TimeoutError):
                state = await bridge.require_thunderbird(wait=5)
    connected = bool(state.get("connected"))
    tb = state.get("thunderbird") or {}
    if startup is None and profile:
        try:
            startup = json.loads(profile.addon_status_file.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            startup = None
    if not isinstance(startup, dict):
        startup = {}
    active_path = (state.get("profile") or {}).get("path")
    if profile and active_path and Path(active_path).resolve() != profile.path.resolve():
        out.add(
            "PROFILE_MISMATCH",
            "error",
            "The daemon uses a different Thunderbird profile",
            "Live checks describe the connected profile.",
            "Finish active jobs and start the daemon with the intended --profile.",
        )
        profile = None
        startup = {}
    out.check(
        "DAEMON",
        not state.get("error"),
        "Local daemon",
        "MCP cannot reach the bridge.",
        "Run tbmcp doctor and inspect the daemon log.",
    )
    handshake = state.get("handshake") or {}
    if not connected and handshake.get("recentFailures"):
        out.add(
            "HANDSHAKE",
            "error",
            "Repeated bridge handshake failures",
            "Thunderbird reached the daemon but did not attach.",
            _INSTALL,
        )
    else:
        out.check(
            "BRIDGE",
            connected,
            "Thunderbird connection",
            "Live Thunderbird tools are unavailable.",
            _RETRY,
        )
    if tool_call is not None and not tool_call.get("skipped"):
        out.check(
            "MCP",
            bool(tool_call.get("connected")),
            "MCP tb_status call",
            "Client dispatch failed.",
            "Verify the selected MCP client and toolsets.",
        )
    if not connected and (not startup or startup.get("error")):
        out.add(
            "ADDON_STARTUP",
            "unknown",
            "No usable add-on startup report",
            "The add-on may be disabled or missing.",
            _INSTALL,
        )
    live_version = tb.get("addonVersion") or startup.get("addonVersion")
    if live_version and live_version != addon_version():
        out.add(
            "ADDON_VERSION",
            "warning",
            "Bridge and package versions differ",
            "New features may be unavailable.",
            _INSTALL,
        )
    if connected:
        out.check(
            "PRIVILEGED",
            tb.get("experiment"),
            "Privileged add-on",
            "Account and draft features may be unavailable.",
            _INSTALL,
        )
        features = (tb.get("capabilities") or {}).get("features") or {}
        for feature in (
            "draftSignaturesV1",
            "draftRead",
            "operationsV1",
            "snapshotSearchV1",
            "batchUndoV1",
            "followupsV1",
            "attachmentExportV1",
        ):
            if not features.get(feature):
                out.add(
                    "MISSING_FEATURE",
                    "warning",
                    feature + " unavailable",
                    "The corresponding workflow is unavailable.",
                    _INSTALL,
                )
    journal = state.get("operationJournal")
    if journal is None:
        out.add(
            "JOURNAL",
            "unknown",
            "Operation history unavailable",
            "Unfinished writes cannot be checked.",
            _RETRY,
        )
    else:
        out.check(
            "JOURNAL",
            journal.get("available", True) and not journal.get("writeBlocked"),
            "Operation journal and write access",
            "New writes may be blocked.",
            "Inspect tb_operation_list and the daemon log before retrying.",
        )
        if any((journal.get("counts") or {}).get(k) for k in ("unknown", "interrupted", "partial")):
            out.add(
                "UNRESOLVED_WRITES",
                "warning",
                "Uncertain or incomplete operations",
                "Some changes may already have occurred.",
                "Check tb_operation_status before repeating an operation.",
            )

    facts = None
    if (
        connected
        and tb.get("experiment")
        and "x.admin.doctor" in (tb.get("capabilities") or {}).get("methods", [])
    ):
        try:
            facts = await asyncio.wait_for(bridge.call("x.admin.doctor", {}, timeout=10), 12)
        except Exception:
            out.add(
                "LIVE_PROBE",
                "unknown",
                "Live inspection failed",
                "The local profile may contain older settings.",
                _RETRY,
            )
    if not isinstance(facts, dict):
        source = "profile"
        try:
            facts = _offline(profile)
        except (OSError, ValueError, TypeError):
            facts = {}
        if not facts:
            source = "unavailable"
    else:
        source = "live"
        for module in sorted(_MODULES.difference(facts.get("modules") or [])):
            out.add(
                "MODULE_MISSING",
                "warning",
                module + " module missing",
                "Related tools will be unavailable.",
                _INSTALL,
            )
    out.accounts(facts.get("accounts"))
    out.check(
        "NATIVE_EDITOR",
        facts.get("editor"),
        "Native draft editor",
        "Safe automated composition is unavailable.",
        "Update Thunderbird.",
    )
    index = facts.get("index")
    if index == "disabled":
        out.add(
            "INDEX_DISABLED",
            "warning",
            "Global index disabled",
            "Indexed search cannot run.",
            "Enable Global Search and Indexer if needed.",
        )
    else:
        out.check(
            "INDEX",
            None if index is None else index == "enabled",
            "Global index service",
            "Indexed search may fail.",
            "Check Global Search and Indexer and tb_console.",
        )
    errors = facts.get("console")
    if errors is None:
        out.add(
            "CONSOLE",
            "unknown",
            "Error console unavailable",
            "Recent errors could not be checked.",
            _RETRY,
        )
    elif not errors:
        out.add("CONSOLE", "ok", "No recent errors in the sampled console entries")
    for group in errors or []:
        area = group.get("area")
        if area not in ("bridge", "smtp", "incoming", "index", "compose"):
            area = "other"
        repeated = group.get("repeated")
        out.add(
            "REPEATED_ERROR" if repeated else "CONSOLE_ERROR",
            "warning",
            f"{int(group['count'])} recent console error(s) in {area}",
            "Repeated failure detected." if repeated else "A recent failure may be transient.",
            "Review the Thunderbird Error Console locally.",
        )
    return out.report(source, connected)
