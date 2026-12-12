# Tool catalogue

The contract between the three layers. Every row is `python tool` → `bridge method`
→ what implements it. `x.*` methods need the privileged half of the add-on.

Naming: `<domain>_<verb>`. Domain first, because that is what makes tool search find
the right one and what maps to `--toolsets`. Read tools are `list`/`get`/`search`;
mutating tools are `set`/`create`/`update`/`delete`/`send`/`run`.

Toolset membership drives `--toolsets`. **Default set**: `mail`, `folders`,
`compose`, `search`, `admin`. Everything else is opt-in.

As built: **126 tools** over 10 toolsets, backed by **151 add-on bridge methods**
(72 background handlers and 79 privileged forwards). Daemon-local operation RPCs
are separate from those add-on counts. `--read-only` leaves 56 tools. Counts per
owning toolset — mail 21, folders 15, compose 10, search 7, contacts 13, calendar 12,
filters 8, accounts 18, settings 11, admin 11. Mail/compose-only configurations also
include the three operation observers/cancellation tools normally listed under
admin, without duplicates. `tbmcp tools --toolsets all` prints the live list.

## mail — default

| Tool | Bridge method | Notes |
| --- | --- | --- |
| `mail_search` | `messages.query` | `full_text` uses the global index; paginated |
| `mail_list` | `messages.list` | one folder, sorted |
| `mail_get` | `messages.read` | `detail=summary\|text\|full` |
| `mail_get_many` | `messages.readMany` | ≤50 ids, progress-reporting |
| `mail_get_source` | `messages.raw` | needs offline copy on IMAP |
| `mail_attachments` | `messages.listAttachments` | |
| `mail_save_attachment` | `messages.saveAttachment` → `x.files.write` | writes to disk; gated, interactive |
| `mail_mark` | `messages.mark` | read/flagged/junk/tags; no confirmation |
| `mail_move` | `messages.move` | gated; reports source folders |
| `mail_copy` | `messages.copy` | gated |
| `mail_archive` | `messages.archive` | gated |
| `mail_delete` | `messages.delete` | gated, `DESTRUCTIVE`, `permanent` flag |
| `mail_tags` | `tags.list` | |
| `mail_tag_upsert` | `tags.upsert` | |
| `mail_tag_delete` | `tags.delete` | gated, destructive |
| `mail_batch_preview` | `daemon.operations.plan` → `messages.batchPreview` | freezes ≤500 messages; mark/tags or same-account move; 15-minute plan |
| `mail_batch_apply` | `daemon.operations.apply` → `messages.batchStep` | gated; repeated plan returns the same job |
| `mail_batch_undo` | `daemon.operations.undo` → `messages.batchUndo` | gated; verified successes only, with conflict checks |
| `mail_followups` | `messages.followups` | bounded reply candidates, default 30-day window / seven-day wait; no sending |
| `mail_attachments_plan` | `daemon.operations.plan` → `messages.attachmentsPlan` | metadata preview; ≤100 messages / 200 attachments / 250 MiB total |
| `mail_attachments_save` | `daemon.operations.apply` → `messages.attachmentsPrepare` + `messages.attachmentsSave` | gated; 25 MiB/file, frozen names, atomic no-overwrite export |

Batch and export jobs are observed with `tb_operation_status`. History/undo metadata
remain local for seven days and exclude message bodies and recipient lists. A
cancel request stops remaining steps; it does not reverse successful ones. Export
does not provide destructive filesystem undo. Follow-up candidates include header
evidence and partial-coverage reasons; they do not establish that every relevant
conversation was found.

## folders — default

| Tool | Bridge method |
| --- | --- |
| `folder_list` | `folders.query` — tree or flat, with counts |
| `folder_get` | `folders.get` — one folder plus `MailFolderInfo` |
| `folder_capabilities` | `folders.capabilities` — can it hold messages, be renamed… |
| `folder_create` | `folders.create` (gated) |
| `folder_rename` | `folders.rename` (gated) |
| `folder_move` | `folders.move` (gated) |
| `folder_copy` | `folders.copy` (gated) |
| `folder_delete` | `folders.delete` (gated, destructive) |
| `folder_mark_read` | `folders.markAsRead` (gated) |
| `folder_set_favorite` | `folders.update` |
| `folder_empty_trash` | `folders.emptyTrash` (gated, destructive) |
| `folder_empty_junk` | `folders.emptyJunk` (gated, destructive) |
| `folder_get_unified` | `folders.getUnified` — Inbox/Drafts/Sent/… across accounts |
| `folder_sync_offline` | `x.admin.downloadForOffline` (gated) |
| `folder_compact` | `x.admin.compactFolders` (gated) |

## compose — default

| Tool | Bridge method | Notes |
| --- | --- | --- |
| `mail_send` | `compose.send` for an unkeyed draft; otherwise `daemon.operations.submit` | **draft by default**; `mode=draft\|send\|later`; gated, `OUTBOUND` |
| `mail_reply` | `compose.reply` for an unkeyed draft; otherwise `daemon.operations.submit` | `reply_all`, quoting honoured |
| `mail_forward` | `compose.forward` for an unkeyed draft; otherwise `daemon.operations.submit` | inline or attached |
| `mail_draft_preview` | `daemon.drafts.get`, `x.identities.signatureInfo`, `x.files.stat` | proposed fields or saved revision, no editor |
| `mail_draft_save` | `compose.save` | draft or template |
| `mail_compose_open` | `compose.open` | opens a window for the user to finish |
| `mail_send_status` | `compose.status` | outbox / send-later queue |
| `mail_draft_get` | `daemon.drafts.get` → `compose.draftGet` | saved draft, persistent reference and content revision |
| `mail_draft_update` | `daemon.operations.submit` → `compose.draftUpdate` | expected revision + request key; preserves identity, format and signature |
| `mail_draft_send` | `daemon.operations.submit` → `compose.draftSend` | gated; expected revision + request key; send or Outbox |

Drafts use the native composer and [signature modes](WORKFLOWS-1.5.md).
For immediate delivery `compose.send` uses `messages.sendMessage`, which sends without opening a compose
window, and falls back to `compose.beginNew` + `sendMessage(tabId)` when that is
unavailable. HTML bodies are supported; pass `is_html`.

Continuing a saved draft uses its native editor, not a reconstructed fresh message.
Pass the returned `draftRef` and `revision` as `draft_ref` and `expected_revision`; a changed revision,
another open editor or an unsupported/protected MIME structure prevents mutation.
On the 128 ESR branch native edits and sends require 128.4.3 or newer; see the
[version matrix](VALIDATION-1.4.md).
Send/later operations report their observed status. A timeout or `unknown` status
does not mean sent, and `queued` means Outbox placement rather than delivery.
Inspect the operation instead of repeating a send under a new request key.

`messages.sendMessage` needs the `messages.send` permission, which Thunderbird
declares `OptionalOnlyPermission` — unrequestable from the manifest, grantable only
through a user gesture the bridge does not have. The privileged half therefore grants
it to itself at startup; the add-on's startup report shows the outcome as
`features.headlessSend`. Rationale and measurements in
[`VERIFIED-FINDINGS.md`](VERIFIED-FINDINGS.md).

## search — default

| Tool | Bridge method | Notes |
| --- | --- | --- |
| `search_global` | `search.global` → `x.gloda.search` | ranked indexed-only search with stable snapshot pages |
| `search_conversation` | `search.conversation` → `x.gloda.conversation` | bounded indexed thread, oldest first, with snapshot pages |
| `search_index_status` | `x.gloda.stats` | whether the global index is on and how far along — the answer to "why did search find nothing" |
| `search_saved_list` | `x.vfolders.list` | saved searches (virtual folders) |
| `search_saved_create` | `x.vfolders.create` (gated) | |
| `search_saved_update` | `x.vfolders.update` (gated) | |
| `search_saved_delete` | `x.vfolders.delete` (gated, destructive) | |

Snapshot cursors expire after five minutes or an add-on reload; their shared store
holds at most 16 snapshots / 32 MiB and 1,000 rows per snapshot. Repeated cursor reads
are stable. Coverage and truncation are explicit; a suggested literal-subject
alternative is never run automatically. With a 1.3 add-on, requests without cursors
retain the old `x.gloda.*` path and explicitly report live, non-snapshot pagination.
New cursor and follow-up features require the corresponding advertised capability.

## contacts — opt-in

`contact_list`, `contact_search`, `contact_get`, `contact_create`, `contact_update`,
`contact_delete`, `addressbook_list`, `addressbook_create`, `addressbook_delete`,
`mailinglist_list`, `mailinglist_create`, `mailinglist_add_member`,
`mailinglist_remove_member` → `contacts.*` / `addressbooks.*` (official API, vCard in
and out).

## calendar — opt-in

| Tool | Bridge method |
| --- | --- |
| `calendar_list` | `x.calendar.listCalendars` |
| `calendar_create` / `calendar_update` / `calendar_delete` | `x.calendar.*Calendar` (gated) |
| `event_list` | `x.calendar.listItems` (`kind=event`) |
| `event_get` | `x.calendar.getItem` |
| `event_create` / `event_update` | `x.calendar.createEvent` / `updateEvent` (gated) |
| `event_delete` | `x.calendar.deleteItem` (gated, destructive) |
| `task_list` / `task_create` / `task_update` | `x.calendar.*Task` |

Recurring items: operations address the **series** unless `occurrence_date` is given.
Items are built with `CalEvent` / `CalTodo` (`cal.createEvent` no longer exists).

## filters — opt-in

`filter_list`, `filter_get`, `filter_create`, `filter_update`, `filter_delete`,
`filter_reorder`, `filter_set_enabled`, `filter_run` → `x.filters.*`
(`nsIMsgFilterList`). `filter_run` applies filters to a folder on demand.

## accounts — opt-in

| Tool | Bridge method |
| --- | --- |
| `account_list` | `accounts.list` + `x.accounts.list` (merged) |
| `account_get_server` | `x.accounts.serverSettings` |
| `account_set_server` | `x.accounts.setServerSetting` (gated, interactive) |
| `account_get_junk` / `account_set_junk` | `x.accounts.junkSettings` |
| `account_get_folders` / `account_set_folders` | `x.accounts.copiesAndFolders` |
| `account_get_sync` / `account_set_sync` | `x.accounts.syncSettings` |
| `identity_list` / `identity_get` | `x.identities.get` |
| `identity_set` | `x.identities.set` (gated) |
| `identity_set_signature` | `x.identities.setSignature` (gated) |
| `smtp_list` | `x.smtp.list` |
| `smtp_create` / `smtp_update` / `smtp_delete` / `smtp_set_default` | `x.smtp.*` (gated) |

Passwords are never read or written. Server *hostnames* read back `null` from
`incomingServer.hostName` on 153 — read `mail.server.<key>.hostname` instead.

## settings — opt-in

| Tool | Bridge method | Notes |
| --- | --- | --- |
| `pref_get` | `x.prefs.get` | value + type + whether user-set + locked |
| `pref_get_many` | `x.prefs.getMany` | |
| `pref_list` | `x.prefs.list` | by prefix, `only_user_set` |
| `pref_user_set` | `x.prefs.userSet` | everything changed from default; credentials redacted |
| `pref_set` | `x.prefs.set` | flat `type: "bool"\|"int"\|"string"` discriminator — **never** a root-level union; gated, interactive |
| `pref_reset` | `x.prefs.reset` | back to default; gated |
| `settings_describe` | — | curated map of common settings to pref names, so the model does not guess |
| `junk_get` / `junk_set` | `x.junk.*` | global bayes settings |
| `junk_train` | `x.junk.train` | mark ham/spam and retrain |
| `openpgp_list_keys` | `x.openpgp.listKeys` | read-only |

Two lists guard writes: `config.PREF_ALLOWLIST` (reviewed branches, the default) and
`config.PREF_DENYLIST` (credentials, `network.proxy.*`, `security.*`, the add-on trust
model — refused even with `--unsafe-prefs`). The privileged module re-checks the
denylist, because that is the only layer with real privilege.

## admin — default

| Tool | Bridge method | Notes |
| --- | --- | --- |
| `tb_doctor` | `daemon.status`, `x.admin.doctor`, offline profile | grouped checks and recommendations |
| `tb_status` | `daemon.status` | is Thunderbird attached, which halves loaded |
| `tb_wait` | `daemon.waitForThunderbird` | block until it connects |
| `tb_events` | `daemon.events` | non-consuming event pages; session cursor, gap and resync metadata |
| `tb_diagnostics` | `x.admin.diagnostics` | versions, profile, module availability |
| `tb_console` | `x.admin.consoleMessages` | recent error-console lines, for debugging |
| `tb_addons` | `x.admin.addons` | installed add-ons |
| `tb_restart` | `x.admin.restart` | gated, interactive |
| `tb_operation_status` | `daemon.operations.status` | item results; read-only receipt/hash reconciliation |
| `tb_operation_list` | `daemon.operations.list` | this profile's seven-day operation history |
| `tb_operation_cancel` | `daemon.operations.cancel` | stop unstarted work; dispatched send cannot be recalled |

Status, event and operation-history queries are daemon-local and remain available
when Thunderbird is closed. `tb_wait` deliberately waits for a connection. Operation
status may reconcile an uncertain receipt when Thunderbird is connected, but never
repeats the mutation. The operation tools are also registered for mail/compose-only
clients; read-only mode omits cancellation and all other mutation tools.

## Conventions every tool follows

- Return a dict. `_common.page()` for lists, `_common.changed()` for writes,
  `_common.dry_run()` when `dry_run_only=True`.
- Gated mutations: `confirm: bool = False`, `consent: Gate("…") = None`,
  `guard_write("…")` first, `require(consent, "…")` before the write. Ungated local
  edits/cancellation still use `guard_write` and disappear in read-only mode.
- `Gate(...)` params never appear in the input schema, so the model cannot forge
  approval; `confirm=true` is the cross-client escape hatch for hosts without
  elicitation (Codex).
- Raise `UsageError` for anything the caller could have got right.
- Toolset modules must not use `from __future__ import annotations`.
