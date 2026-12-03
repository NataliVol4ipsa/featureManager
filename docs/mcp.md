# Feature Manager MCP tools

Feature Manager must be running. Connection setup is in the
[README](../README.md#mcp-access-from-vs-code). Restart the app and refresh or
restart the MCP connection after adding tools.

The MCP log is a normal, non-modal window, not always-on-top.

All tools require a nonempty `reason` for the permanent audit log. Caller names
are unverified. ADO authentication stays internal, using the existing
`ado_auth` mechanism. Work-item writes need an identity with Work Items
Read & write permissions. Select **ADO** as the Board source and configure
`ado_organization_url` and `ado_project` locally. GitHub Board operations remain
explicitly unsupported.

## Tool catalogue

| Tool | Inputs besides `reason` | Result |
|---|---|---|
| `get_pbi_details` | `pbi_id` | ID, title, description |
| `create_test_report` | `pbi_id` | New report ID, revision, URL |
| `find_test_reports` | `pbi_id` | `exists` and all linked reports, regardless of title |
| `get_test_steps` | `report_id` | Revision and ordered `steps` table |
| `edit_test_steps` | `report_id`, `expected_revision`, `operations` | Saved revision and steps |
| `get_test_evidence` | `report_id` | Revision, `html`, attachments |
| `edit_test_evidence` | `report_id`, `expected_revision`, `html`, optional `mode` | Saved revision and HTML |
| `list_test_report_attachments` | `report_id` | Revision and attachment metadata |
| `download_test_report_attachment` | `report_id`, `attachment_id`, optional `destination_path` | Local file path or base64 content |
| `upload_test_report_attachment` | `report_id`, `expected_revision`, `source_path` OR `content_base64` plus `file_name`, optional `inline_only` | Revision, attachment URL, ID, `image_html`, `inline_only` |
| `unlink_test_report_attachment` | `report_id`, `attachment_id`, `expected_revision` | Saved revision; removes only the Attachments-tab link |
| `delete_test_report_attachment` | `report_id`, `attachment_id`, `expected_revision` | Permanent file deletion confirmation, revision, affected work items |
| `upload_test_report_attachments` | `report_id`, `expected_revision`, `attachments` | One saved revision and ordered upload handles |
| `download_test_report_attachments` | `report_id`, `attachments` | Ordered download results |
| `unlink_test_report_attachments` | `report_id`, `attachment_ids`, `expected_revision` | One saved revision and unlinked IDs |
| `delete_test_report_attachments` | `report_id`, `attachment_ids`, `expected_revision` | Final revision and ordered permanent-deletion results |

IDs and revisions are positive integers; attachment IDs are UUIDs.

### Concise mutation responses

Mutations accept optional `response_mode: "concise"`; the default `"full"`
preserves existing responses. Concise mode omits saved `html`, the `steps`
table, title and explanatory notes. Step edits return `operations_applied`.
Report ID, saved revision, URLs and upload handles (including `image_html`)
remain available for the next operation. Reads and downloads do not accept
this option. Verification still runs in full; conflicts and partial failures
are never suppressed or shortened.

### Creation and discovery

A report is an ADO **Test Case** titled **Test Report**, linked to the PBI using
**Tests / Tested By**. Creation sets:

- `Custom.ApplicationTestTemplate`: `Obelix`
- `Custom.TestOutcomeTestSuccesful`: `Yes` (a picklist string, not a Boolean)

Area and iteration are inherited from the PBI when present. Other fields,
including approver acceptance, are not set. ADO process rules still apply:
missing required values or insufficient permissions produce an explicit error.
Setting success records the caller's requested value; it does not execute or
verify tests.

Multiple reports per PBI are allowed. **Creation always makes a new report**,
so call `find_test_reports` first if duplicates are not intended. Pass the PBI
number as `pbi_id`; discovery returns every Test Case linked through
**Tested By**, regardless of its title, including reports not created by this
app. Each entry contains `report_id`, `title`, `url` and `revision`. Duplicate
links appear once; unrelated links and non-Test-Case work items are excluded.
An empty result has `exists: false` and `reports: []`. Subsequent operations
use a report ID.

### Steps: batched, granular edits

`get_test_steps` returns `steps: [{step_id, action, expected_result}, ...]`.
Cells are HTML strings. The app handles the ADO XML representation and escaping.
Shared steps or unrecognized XML layouts produce an explicit unsupported-format
error instead of returning or overwriting a partial table.

Send only changed cells to save tokens:

```json
{
  "report_id": 123,
  "expected_revision": 5,
  "reason": "Document the verified scenario",
  "operations": [
    {"op": "update", "step_id": 2, "expected_result": "<p>The report opens.</p>"},
    {"op": "add", "action": "<p>Open the evidence tab.</p>", "expected_result": "<p>Evidence is visible.</p>"},
    {"op": "delete", "step_id": 4}
  ]
}
```

Operations run in order in one revision-guarded patch. Adds append by default;
`after_step_id: 0` prepends, or use an existing ID to insert after it. New IDs
are allocated internally. Updates preserve unspecified cells, existing IDs and
other XML content. Delete uses the existing step ID, not its table row number.

### HTML evidence and images

`edit_test_evidence` defaults to `mode: "append"` for token-efficient additions.
Use `mode: "replace"` explicitly to replace all evidence; an empty HTML string
with replace clears it. These tools do not convert Markdown fields to HTML.

To insert an image:

1. Upload the screenshot with `inline_only: true`. This stores the file in ADO
   **without** an Attachments-tab link, just like a pasted image.
2. Use the returned `revision` and append its `image_html` with
   `edit_test_evidence`, or construct HTML using the returned attachment URL.
   Inline-only upload does not embed the image automatically or change the
   report revision; appending the evidence does.

Omit `inline_only` (default `false`) for downloadable files such as JSON, or
when the image should also be listed in the Attachments tab.

`get_test_evidence` returns saved HTML and linked attachment metadata.
Use attachment IDs to download linked files or inline ADO images referenced
in the current evidence, even when they are not in the Attachments tab.
Only image references under the configured ADO organization are supported;
arbitrary external URLs are never fetched.

### Attachment transfers

Local paths refer to the computer running Feature Manager, not necessarily
the MCP client's computer.

- Prefer local paths to avoid sending base64 through the model.
- Upload: supply an absolute `source_path`; `file_name` optionally overrides
  the name. Alternatively supply `content_base64` and a plain `file_name`.
  Do not supply both sources.
  The filename is preserved in the attachment link and verified after saving.
- Download: supply an absolute `destination_path` with an existing parent
  directory. Existing files are **never overwritten**. Omit the path to get
  `content_base64` instead.
- Transfers are limited to **8 MiB per file**.
- `unlink_test_report_attachment` removes the report's **AttachedFile
  relation** only. The file remains stored and inline images keep working.
- **Breaking change:** the former relation-only `delete_test_report_attachment`
  is now named `unlink_test_report_attachment`. Update existing automation:
  `delete_test_report_attachment` now **irreversibly destroys the uploaded
  file**, breaking all references, including other work items and history.
  It accepts files linked to the report or referenced as inline ADO images
  in its current evidence; arbitrary/unreferenced IDs are rejected.
  It does not remove evidence HTML; remove stale markup separately.
  Permanent deletion uses ADO API `7.2-preview.4`, requires appropriate
  permanent-deletion permissions and the documented `vso.work_full` scope.
  See [ADO attachment deletion](https://learn.microsoft.com/en-us/rest/api/azure/devops/wit/attachments/delete?view=azure-devops-rest-7.2).

### Multi-attachment batches

The plural attachment tools accept **1-20 files per call**, all for one report.
The 8 MiB limit still applies per file. The MCP request-body limit remains
16 MiB total: prefer local paths for batches instead of large base64 payloads.

Upload example:

```json
{
  "report_id": 123,
  "expected_revision": 5,
  "reason": "Publish verified test artifacts",
  "response_mode": "concise",
  "attachments": [
    {"source_path": "D:\\evidence\\screen.png", "inline_only": true},
    {"source_path": "D:\\evidence\\results.json"}
  ]
}
```

- `upload_test_report_attachments`: each entry accepts the same source,
  filename and `inline_only` options as a single upload. All local content is
  validated before uploading. Files upload sequentially, then all non-inline
  files are linked in **one revision-guarded patch**. An all-inline batch
  verifies that the revision is unchanged and makes no patch. Upload does
  not embed evidence automatically; append the returned `image_html` values.
  Results are in `attachments`, in input order.
- `unlink_test_report_attachments`: pass `attachment_ids`. All selected links
  are removed in **one revision-guarded patch**, preserving other relations,
  files and evidence HTML. Duplicate IDs are rejected, including differently
  cased UUIDs.
- `download_test_report_attachments`: each entry contains `attachment_id` and
  optional `destination_path`. Downloads run in order, never overwrite files,
  and return `attachments`. No revision is required; this is not a report
  snapshot transaction.
- `delete_test_report_attachments`: pass `attachment_ids`. All IDs and the
  initial revision are checked before any deletion. Files are permanently
  deleted sequentially, using each verified result's revision for the next
  preflight check. This is **not atomic**: ADO cannot revision-guard attachment
  deletion, and other work items' references may also be destroyed.

Batches stop at the first failure without rollback or automatic retries.
Errors include a zero-based `failed_index` for a failed transfer/deletion.
Upload errors retain `uploaded` handles for every confirmed file, even if the
final link patch fails; an interrupted upload may also have succeeded without
returning a handle. Download and permanent-delete errors retain `completed`
results. The failing operation's accepted/uncertain status is preserved.
Inspect the report and these results before retrying; do not re-upload or
re-delete the entire batch blindly.

## Concurrency, failures and audit

Read first and supply the returned `revision` as `expected_revision` on edits,
uploads and removals. Each work-item patch tests that revision. Re-read after
a conflict; never blindly repeat a write. Each successful edit returns the
revision for the next operation. Inline-only uploads leave it unchanged.
Permanent deletion checks the revision **before** calling ADO, but the
attachment-delete API does not support an atomic work-item revision guard.
Do not treat this preflight check as protection against concurrent edits or
references in other work items.

Writes are re-read for verification. ADO HTML casing/whitespace normalization
is tolerated; saved content is returned. Unexpected content changes are
reported as accepted-but-unverified updates, not silently retried.

Creation and upload are not idempotent. If the connection fails, an operation
may already have succeeded. If uploading succeeds but linking fails, the error
includes the attachment ID and URL: inspect the report rather than uploading
again. Cancellation does not necessarily stop an in-progress ADO request.
If an inline-only upload succeeds but evidence has not yet been appended,
retain its returned ID/URL and embed that existing file rather than uploading
again. A permanent deletion accepted but not verified is reported explicitly;
inspect the attachment before retrying.

The audit log stores action, reason, PBI/report IDs, status, response size and
duration, but not step/evidence bodies, attachment contents or authentication
headers. Error results never include raw ADO response bodies or credentials.
**JSON payload**, after **Caller**, previews 20 characters of the tool arguments;
hover for the full sanitized JSON. Reason is shown separately. Payloads retain
IDs, revisions, modes, file paths and step-operation metadata; bodies and unknown
fields are redacted. Older records without saved payloads show `-`.
The log displays an **Error message** column after **Reason**, with full text
on hover; both columns preview 40 characters. **Response (KB)** is the rightmost column (1 KB = 1024 bytes, two
decimal places); JSON history retains the original byte count.

This version intentionally has **no token authentication or tool permissions**.
Other local processes can invoke writes or local-file transfers. Keep it
loopback-only; do not proxy it onto a network.

Offline checks:

```powershell
python -m unittest test_mcp test_test_reports test_data_sources
```
