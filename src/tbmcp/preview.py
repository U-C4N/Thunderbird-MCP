"""Read-only composition checks. Never render remote HTML or open an editor."""

from __future__ import annotations

import re
from email.utils import parseaddr
from html.parser import HTMLParser
from typing import Any

from .errors import TbmcpError
from .tools._common import MAX_TEXT, call

_MENTIONS_ATTACHMENT = re.compile(
    r"\b(?:attach(?:ed|ment|ments|ing)?|enclosed|ekte(?:ki|dir)?|ekli(?:dir)?|ekledim|"
    r"ekinde(?:ki)?|ilişikte|ilişiktedir|dosyayı ekliyorum)\b",  # noqa: RUF001
    re.I,
)
_VOID = frozenset(
    [
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    ]
)


class _Body(HTMLParser):
    """Extract authored text and count outer signatures without interpreting markup."""

    def __init__(self):
        super().__init__()
        self.hidden: list[str] = []
        self.parts: list[str] = []
        self.signatures = 0

    def handle_starttag(self, tag, attrs):
        classes = (dict(attrs).get("class") or "").split()
        if not self.hidden:
            if tag in {"head", "style", "script", "blockquote"} or any(
                c in classes for c in ("moz-cite-prefix", "moz-forward-container")
            ):
                self.hidden.append(tag)
            elif "moz-signature" in classes:
                self.signatures += 1
                if tag not in _VOID:
                    self.hidden.append(tag)
            elif tag in {"div", "p", "br", "li", "tr"}:
                self.parts.append("\n")
        elif tag not in _VOID:
            self.hidden.append(tag)

    def handle_endtag(self, tag):
        if self.hidden and self.hidden[-1] == tag:
            self.hidden.pop()

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def authored_text(body: str, html: bool) -> tuple[str, int]:
    if html:
        parser = _Body()
        parser.feed(body)
        parser.close()
        return "".join(parser.parts).strip(), parser.signatures
    text = "\n".join(line for line in body.splitlines() if not line.lstrip().startswith(">"))
    parts = re.split(r"^-- $", text, flags=re.M)
    return parts[0].strip(), len(parts) - 1


async def draft_preview(
    data: dict[str, Any], *, saved: bool, expected_identity: str | None
) -> dict[str, Any]:
    identity = data.get("identityId")
    warnings: list[str] = []
    info = {}
    if identity or not saved:
        try:
            info = await call("x.identities.signatureInfo", {"identityId": identity}, timeout=10)
        except TbmcpError:
            # The saved snapshot is useful even with a removed identity or older bridge.
            pass
    identity = identity or info.get("identityId")
    sender = data.get("author") or info.get("email")
    if not identity or not info:
        warnings.append("IDENTITY_UNVERIFIED")
    if (expected_identity and identity != expected_identity) or (
        saved
        and sender
        and info.get("email")
        and parseaddr(sender)[1].casefold() != info["email"].casefold()
    ):
        warnings.append("IDENTITY_MISMATCH")
    if not any(data.get(key) for key in ("to", "cc", "bcc")):
        warnings.append("MISSING_RECIPIENT")
    if not (data.get("subject") or "").strip():
        warnings.append("MISSING_SUBJECT")

    html = bool(data.get("bodyIsHtml" if saved else "isHtml"))
    known = not saved or "body" in data
    body = data.get("body", data.get("bodyPreview", ""))
    text, count = authored_text(body, html)
    if known and not text:
        warnings.append("EMPTY_BODY")
    if not known:
        warnings.append("BODY_UNAVAILABLE")

    files = [dict(item) for item in data.get("attachments") or []]
    if not saved:
        for item in files:
            try:
                meta = await call("x.files.stat", {"path": item["path"]}, timeout=10)
            except TbmcpError:
                warnings.append("ATTACHMENT_UNVERIFIED")
                continue
            item.update({k: meta.get(k) for k in ("name", "bytes", "exists", "isFile")})
            if not meta.get("exists") or not meta.get("isFile"):
                warnings.append("ATTACHMENT_NOT_FOUND")
    if (
        known
        and not any(
            not f.get("inline") and f.get("exists") is not False and f.get("isFile") is not False
            for f in files
        )
        and _MENTIONS_ATTACHMENT.search(text)
    ):
        warnings.append("POSSIBLE_MISSING_ATTACHMENT")

    expected = info.get("expected")
    if not known:
        signature = "unknown"
    elif count > 1:
        signature = "duplicate"
        warnings.append("DUPLICATE_SIGNATURE")
    elif count:
        signature = "present" if saved else "supplied"
    elif not saved and data.get("signatureMode") == "none":
        signature = "omitted"
    elif not saved and info.get("problem"):
        signature = "unavailable"
        warnings.append(info["problem"])
        warnings.append("SIGNATURE_MISSING")
    elif saved and not html and info.get("suppressSeparator"):
        signature = "unknown"
    elif saved:
        signature = "missing"
        if expected:
            warnings.append("SIGNATURE_MISSING")
    else:
        signature = "unknown" if expected is None else "expected" if expected else "not_configured"

    return {
        "source": "saved" if saved else "proposed",
        **{
            key: data[key]
            for key in (
                "draftRef",
                "messageId",
                "revision",
                "openInComposer",
                "reason",
            )
            if key in data
        },
        "identityId": identity,
        "from": sender,
        **{key: data.get(key) or [] for key in ("to", "cc", "bcc")},
        "subject": data.get("subject", ""),
        "bodyIsHtml": html if known else None,
        "composeIsHtml": (html if known else None) if saved else (html or info.get("composeHtml")),
        "body": body[:MAX_TEXT] if known else None,
        "bodyTruncated": bool(data.get("bodyTruncated")) or len(body) > MAX_TEXT,
        "signatureStatus": signature,
        "signatureSource": info.get("source", "unknown"),
        "attachments": files,
        "warnings": list(dict.fromkeys(warnings)),
    }
