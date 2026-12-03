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
| `upload_test_report_attachment` | `report_id`, `expected_revision`, `source_path` OR `content_base64` plus `file_name` | Saved revision, attachment URL, ID, `image_html` |
| `delete_test_report_attachment` | `report_id`, `attachment_id`, `expected_revision` | Saved revision and removal confirmation |

IDs and revisions are positive integers; attachment IDs are UUIDs.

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

1. Upload the image as an attachment.
2. Use the returned **new revision** and append its `image_html`, or construct
   HTML using the returned attachment URL.

`get_test_evidence` returns saved HTML and linked attachment metadata.
Use attachment IDs to download inline images backed by those attachments.
Fetching arbitrary external image URLs or extracting images that are not
linked attachments is outside this integration's scope.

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
- Transfers are limited to **8 MiB per file**. Only attachments linked to the
  specified report can be downloaded or removed.
- Delete removes the report's **AttachedFile relation**, not the underlying
  organization-wide blob or any HTML referencing it. Remove stale image
  markup separately if needed.

## Concurrency, failures and audit

Read first and supply the returned `revision` as `expected_revision` on edits,
uploads and removals. Each work-item patch tests that revision. Re-read after
a conflict; never blindly repeat a write. Each successful edit returns the
new revision for the next operation.

Writes are re-read for verification. ADO HTML casing/whitespace normalization
is tolerated; saved content is returned. Unexpected content changes are
reported as accepted-but-unverified updates, not silently retried.

Creation and upload are not idempotent. If the connection fails, an operation
may already have succeeded. If uploading succeeds but linking fails, the error
includes the attachment ID and URL: inspect the report rather than uploading
again. Cancellation does not necessarily stop an in-progress ADO request.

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
