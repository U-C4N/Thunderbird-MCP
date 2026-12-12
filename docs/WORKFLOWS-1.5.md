# Thunderbird MCP 1.5.0 workflows

## Upgrade

Install the 1.5 Python package, check `tbmcp --version` and run `tbmcp install-addon` to update the bridge.
Save open work before restarting Thunderbird. Restart the MCP client so it
discovers the new tools. If a previous daemon is still running, let active jobs
finish before replacing it with `tbmcp daemon --force`. Doctor makes no repairs.

The bridge remains compatible with protocol 1. Thunderbird 128.0 can read
saved drafts. Creating a signature-aware draft, opening a populated editor and
editing or sending a saved draft require the native editor startup fix in
128.4.3 ESR or 133.0b3 and later. The server checks for `draftSignaturesV1` to
prevent an obsolete bridge from silently saving an unsigned draft.

## Thunderbird Doctor

Run `tbmcp doctor` or call `tb_doctor()` in the default admin toolset. Both use
the same checks. Use `tbmcp doctor --json --no-start --wait 0` to inspect the
current installation without starting the daemon. CLI JSON includes local paths
and connection details. Review it before sharing.

- The CLI's top-level `ok` and exit code describe the installer connection test.
  A working connection may coexist with a broken signature or SMTP setting.
- Read `health` in CLI JSON, or the direct MCP result. `source` is `live`,
  `profile` or `unavailable`. Each check has a code, status, explanation,
  impact and suggested action. Some checks name the affected account or identity.
- The overall status prioritizes errors, warnings, unknowns and successful checks
  in that order. A missing signature is normal for a sender without one.
  A folder that Thunderbird may create on first save can remain unverified.
- The live probe summarizes errors among the latest 200 buffered entries,
  excluding timestamps more than an hour old. Counts are grouped by area.
  The report excludes console text, addresses, hostnames and signature contents.
  Use `tb_console` separately for local troubleshooting.
- SMTP checks inspect configuration only. There is no login, test delivery,
  remote mailbox query, index rebuild or automatic account change.

## Preview and save

The examples show MCP tool arguments. The preview can run with `--read-only`.

```python
mail_draft_preview(
    identity_id="id2",
    to=["recipient@example.invalid"],
    subject="Proposal",
    body="Please see the attached proposal.",
)
```

This returns `POSSIBLE_MISSING_ATTACHMENT` when no ordinary file is listed.
The heuristic recognizes common English and Turkish phrases. Provide absolute
attachment paths for a metadata check. The preview never loads attachment bytes.
Use `expected_identity_id` to flag a different sender. Check the proposed
`signatureStatus` before saving. An expected signature is a prediction until the
saved message has been read back.

```python
mail_draft_save(identity_id="id2", subject="Proposal", body="Here is the proposal.")
mail_draft_preview(draft_ref="<draftRef>", expected_identity_id="id2")
mail_draft_update(
    draft_ref="<draftRef>",
    expected_revision="<revision>",
    request_key="proposal-edit-1",
    body="<p>Here is the revised proposal.</p>",
)
```

A saved preview accepts one `message_id` or `draft_ref`. It returns the saved
revision, sender, recipients, subject, body, attachments and warnings. Check
`bodyIsHtml` before editing. The HTML example requires an HTML draft. The preview
reports whether a composer is open. Unsaved changes are excluded. Protected or
oversized drafts retain their existing restrictions.

## Signature policy

| Action | Mode | Effect |
| --- | --- | --- |
| Create a draft or open an editor | `auto` (default) | Use the chosen identity's native signature, reply/forward preferences and quote placement. |
| Create a draft or open an editor | `none` | Omit automatic signature insertion for this message. |
| Update the saved body | `preserve` (default) | Keep the existing signature. A missing signature stays absent and produces a warning. |
| Update a saved draft | `add` | Insert a missing account signature. This also works without any other edits. |
| Update the saved body | `replace` | Explicitly replace the entire body including the signature and quoted conversation. |

Pass authored text only for automatic composition. Plain input can be inserted
into an HTML editor to retain the identity's formatting. Draft creation may
briefly show a native window. Direct sends, Outbox submissions and templates
keep their previous behavior. To send a reviewed draft with its signature, use
`mail_draft_send` with the latest revision, a request key and explicit approval.

A missing signature file or unverifiable native signature blocks automatic
creation. Check the identity in Account Settings. For inline text or HTML, leave
the file checkbox clear. For file-based signatures, check the selected file.
`identity_set_signature` sets the appropriate source for future explicit changes.
To remove inline text, explicitly specify an empty string. Existing profile
preferences are never migrated automatically.

Native signature blocks outside quoted messages and conventional plain-text
signature separators are recognized. Custom unmarked signatures may be
indistinguishable from authored text. Review those in Thunderbird. Ambiguous
plain-text quoted edits, conflicting signature blocks, unsafe embedded-image
edits and encrypted or digitally signed drafts may require manual editing.
Metadata-only changes can retain embedded logos.

## Validation

Tested on Windows with Thunderbird 162.0 in Turkish, Python 3.13.18 and Node
26.13.0. All live checks used fresh test profiles, synthetic messages and
loopback servers. The existing [1.4 compatibility matrix](VALIDATION-1.4.md)
records earlier builds. Those builds were not rerun for 1.5.

| Suite | Passed | Coverage |
| --- | ---: | --- |
| Native drafts | 33/33 | Native New Message comparison, HTML links, logo, file signatures, Turkish text, omitted and restored signatures, repeated edits and guarded sends |
| MCP workflows | 41/41 | Doctor, preview, secondary sender, quoted and unquoted replies, forwarding, plain-text reply preferences, batch, export and IMAP |
| Search and follow-ups | 26/26 | Indexed results, cursors, disabled index and follow-up classification |

Reproduce from an editable installation with development dependencies. Run
`pytest -q`, `node --test "tests/js/*.test.mjs"`, `ruff check .`,
`ruff format --check .` and `python tools/check_consistency.py`.

```powershell
$tb = 'C:\Program Files\Mozilla Thunderbird\thunderbird.exe'
python tools/live_profile.py --binary $tb --suite drafts
python tools/live_profile.py --binary $tb --suite workflows
python tools/live_profile.py --binary $tb --suite followups
```
