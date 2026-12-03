"""ADO Test Case reports, with revision-guarded edits and attachment transfers."""

import base64
import binascii
import html
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from html.parser import HTMLParser


TITLE = "Test Report"
APPLICATION = "Custom.ApplicationTestTemplate"
SUCCESS = "Custom.TestOutcomeTestSuccesful"
STEPS = "Microsoft.VSTS.TCM.Steps"
TESTED_BY = "Microsoft.VSTS.Common.TestedBy-Forward"
TESTS = "Microsoft.VSTS.Common.TestedBy-Reverse"
MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024
LOGGER = logging.getLogger(__name__)


class ReportError(RuntimeError):
    """A safe-to-return operation error, optionally carrying partial results."""

    def __init__(self, message, **details):
        super().__init__(message)
        self.details = details


class _HtmlSignature(HTMLParser):
    def __init__(self, value):
        super().__init__(convert_charrefs=True)
        self.tokens = []
        self.feed(value)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.tokens.append(("start", tag, tuple(sorted(attrs))))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag not in ("img", "br", "hr", "input", "meta", "link"):
            self.tokens.append(("end", tag))

    def handle_data(self, data):
        value = " ".join(data.split())
        if value:
            if self.tokens and self.tokens[-1][0] == "text":
                self.tokens[-1] = ("text", self.tokens[-1][1] + " " + value)
            else:
                self.tokens.append(("text", value))


def _html_matches(actual, expected):
    return _HtmlSignature(actual).tokens == _HtmlSignature(expected).tokens


class _ImageSources(HTMLParser):
    def __init__(self, value):
        super().__init__(convert_charrefs=True)
        self.urls = []
        self.feed(value)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            source = dict(attrs).get("src")
            if source:
                self.urls.append(source)


def _evidence(item):
    format_name = item.get("multilineFieldsFormat", {}).get("System.Description", "html")
    if format_name.lower() != "html":
        raise ReportError("The evidence field is not HTML; these tools do not convert field formats.")
    return item["fields"].get("System.Description", "") or ""


def _attachment_id(url):
    path = urllib.parse.urlsplit(url).path.rstrip("/")
    if "/_apis/wit/attachments/" not in path.lower():
        raise ReportError("ADO returned an invalid attachment URL.")
    try:
        return str(uuid.UUID(path.rsplit("/", 1)[-1]))
    except ValueError as error:
        raise ReportError("ADO returned an invalid attachment ID.") from error


def _parse_steps(xml):
    try:
        root = ET.fromstring(xml or '<steps id="0" last="1" />')
    except ET.ParseError as error:
        raise ReportError("The report contains invalid test-step XML; it was not changed.") from error
    if root.tag != "steps":
        raise ReportError("The report has an unsupported test-step XML format.")
    seen = set()
    for step in root:
        if (step.tag != "step" or not step.get("id", "").isdigit()
                or step.get("id") in seen
                or len(step.findall("parameterizedString")) != 2):
            raise ReportError("Shared or unsupported test steps cannot be edited with these tools.")
        seen.add(step.get("id"))
    return root


def _step_rows(root):
    return [
        {"step_id": int(step.get("id")),
         "action": step.findall("parameterizedString")[0].text or "",
         "expected_result": step.findall("parameterizedString")[1].text or ""}
        for step in root
    ]


def _edit_steps(xml, operations):
    root = _parse_steps(xml)
    if not root.get("last", "1").isdigit():
        raise ReportError("The report has an invalid last test-step ID.")
    last = max([int(root.get("last", "1")), 1,
                *(int(step.get("id")) for step in root)])
    for operation in operations:
        kind = operation["op"]
        allowed = {
            "add": {"op", "action", "expected_result", "after_step_id"},
            "update": {"op", "step_id", "action", "expected_result"},
            "delete": {"op", "step_id"},
        }
        if kind not in allowed or set(operation) - allowed[kind]:
            raise ReportError("Invalid test-step operation fields.")
        step_id = operation.get("step_id")
        existing = next((step for step in root if step.get("id") == str(step_id)), None)
        if kind == "add":
            if not {"action", "expected_result"} <= operation.keys():
                raise ReportError("Adding a step requires action and expected_result.")
            position = len(root)
            if "after_step_id" in operation:
                after = operation["after_step_id"]
                if after == 0:
                    position = 0
                else:
                    anchor = next((i for i, step in enumerate(root)
                                   if step.get("id") == str(after)), None)
                    if anchor is None:
                        raise ReportError(f"Step {after} does not exist.")
                    position = anchor + 1
            last += 1
            node = ET.Element("step", id=str(last), type="ActionStep")
            for key in ("action", "expected_result"):
                ET.SubElement(node, "parameterizedString", isformatted="true").text = operation[key]
            ET.SubElement(node, "description")
            root.insert(position, node)
        elif existing is None:
            raise ReportError(f"Step {step_id} does not exist.")
        elif kind == "delete":
            root.remove(existing)
        else:
            if not {"action", "expected_result"} & operation.keys():
                raise ReportError("Updating a step requires action or expected_result.")
            for index, key in enumerate(("action", "expected_result")):
                if key in operation:
                    existing.findall("parameterizedString")[index].text = operation[key]
    root.set("last", str(last))
    return ET.tostring(root, encoding="unicode"), _step_rows(root)


class _Client:
    def __init__(self):
        import pbi
        from .board import _ado_auth_header
        settings = pbi.load_secrets()
        self.organization = (settings.get("ado_organization_url") or "").strip().rstrip("/")
        self.project = urllib.parse.unquote((settings.get("ado_project") or "").strip())
        if not self.organization or not self.project:
            raise ReportError("Configure ado_organization_url and ado_project in Feature Manager.")
        self.auth, error = _ado_auth_header()
        if error:
            raise ReportError("ADO authentication is unavailable. Check Feature Manager's credentials.")
        self.base = f"{self.organization}/{urllib.parse.quote(self.project, safe='')}/_apis/wit"

    def request(self, method, path, body=None, raw=False, api_version="7.1"):
        url = f"{self.base}/{path}"
        url += ("&" if "?" in url else "?") + f"api-version={api_version}"
        data = body if isinstance(body, bytes) else (
            json.dumps(body).encode("utf-8") if body is not None else None
        )
        content_type = ("application/octet-stream" if isinstance(body, bytes)
                        else "application/json-patch+json" if method == "PATCH"
                        or (method == "POST" and path.startswith("workitems/"))
                        else "application/json")
        request = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": self.auth, "Content-Type": content_type,
            "Accept": "application/octet-stream" if raw else "application/json",
        })
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                if raw:
                    data = response.read(MAX_ATTACHMENT_BYTES + 1)
                    if len(data) > MAX_ATTACHMENT_BYTES:
                        raise ReportError("Attachment exceeds the 8 MiB transfer limit.")
                    return data
                return json.load(response)
        except urllib.error.HTTPError as error:
            error.close()
            message = (
                "The report changed concurrently; read it again before retrying."
                if error.code in (409, 412)
                else f"ADO rejected the request (HTTP {error.code}). Check the ID, revision, fields and write permissions."
            )
            LOGGER.warning("%s", message)
            raise ReportError(message, http_status=error.code) from error
        except (urllib.error.URLError, OSError) as error:
            raise ReportError(
                "ADO connection failed. A write may have succeeded; inspect the report before retrying."
            ) from error
        except (ValueError, UnicodeError) as error:
            raise ReportError(
                "ADO returned an invalid response. Inspect the report before retrying a write."
            ) from error

    def item(self, item_id, report=True):
        item = self.request("GET", f"workitems/{item_id}?$expand=relations")
        if report and item.get("fields", {}).get("System.WorkItemType") != "Test Case":
            raise ReportError("The specified report is not an ADO Test Case.")
        return item

    def summary(self, item):
        return {
            "report_id": item["id"], "revision": item["rev"],
            "title": item["fields"].get("System.Title", ""),
            "url": f"{self.organization}/{urllib.parse.quote(self.project, safe='')}/_workitems/edit/{item['id']}",
        }

    def patch(self, item, revision, operations):
        if item["rev"] != revision:
            raise ReportError("The report changed; read it again and use its current revision.")
        updated = self.request("PATCH", f"workitems/{item['id']}", [
            {"op": "test", "path": "/rev", "value": revision}, *operations,
        ])
        try:
            saved = self.item(item["id"])
        except ReportError as error:
            raise ReportError(
                "The update was accepted but could not be verified. Read the report before retrying.",
                report_id=item["id"], revision=updated.get("rev"), update_accepted=True,
            ) from error
        if saved["rev"] != updated["rev"]:
            raise ReportError(
                "Another edit followed this update; read the report before continuing.",
                report_id=item["id"], update_accepted=True, revision=saved["rev"],
            )
        return saved

    def attachments(self, item):
        result = []
        for index, relation in enumerate(item.get("relations") or []):
            if relation.get("rel") != "AttachedFile":
                continue
            attachment_id = _attachment_id(relation["url"])
            attributes = relation.get("attributes") or {}
            result.append({
                "attachment_id": attachment_id,
                "name": attributes.get("name", attachment_id),
                "size_bytes": attributes.get("resourceSize"),
                "url": f"{self.base}/attachments/{attachment_id}",
                "_relation_index": index,
            })
        return result

    def attachment(self, item, attachment_id, include_inline=False):
        normalized = str(uuid.UUID(attachment_id))
        attachment = next((entry for entry in self.attachments(item)
                           if entry["attachment_id"] == normalized), None)
        if attachment is None and include_inline:
            for url in _ImageSources(_evidence(item)).urls:
                if (url.startswith(self.organization + "/")
                        and "/_apis/wit/attachments/" in urllib.parse.urlsplit(url).path.lower()
                        and _attachment_id(url) == normalized):
                    query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
                    return {"attachment_id": normalized,
                            "name": query.get("fileName", [normalized])[0],
                            "url": f"{self.base}/attachments/{normalized}"}
        if attachment is None:
            raise ReportError("The attachment is not linked to this report"
                              + (" or referenced by an inline evidence image." if include_inline else "."))
        return attachment


def _public_attachments(client, item):
    return [{key: value for key, value in entry.items() if not key.startswith("_")}
            for entry in client.attachments(item)]


def find_test_reports(pbi_id):
    client = _Client()
    parent = client.item(pbi_id, report=False)
    reports = []
    seen = set()
    for relation in parent.get("relations") or []:
        if relation.get("rel") != TESTED_BY:
            continue
        item_id = urllib.parse.urlsplit(relation.get("url", "")).path.rstrip("/").rsplit("/", 1)[-1]
        if not item_id.isdigit():
            raise ReportError("The PBI contains an invalid Tested By link; existence could not be determined.")
        if item_id in seen:
            continue
        seen.add(item_id)
        item = client.item(int(item_id), report=False)
        fields = item.get("fields") or {}
        if fields.get("System.WorkItemType") == "Test Case":
            reports.append(client.summary(item))
    return {"pbi_id": pbi_id, "exists": bool(reports), "reports": reports}


def create_test_report(pbi_id):
    client = _Client()
    parent = client.item(pbi_id, report=False)
    fields = parent.get("fields") or {}
    patch = [{"op": "add", "path": f"/fields/{key}", "value": value}
             for key, value in (
                 ("System.Title", TITLE), (APPLICATION, "Obelix"), (SUCCESS, "Yes"),
             )]
    for key in ("System.AreaPath", "System.IterationPath"):
        if fields.get(key):
            patch.append({"op": "add", "path": f"/fields/{key}", "value": fields[key]})
    patch.append({
        "op": "add", "path": "/relations/-",
        "value": {"rel": TESTS, "url": f"{client.base}/workitems/{pbi_id}"},
    })
    created = client.request("POST", "workitems/$Test%20Case", patch)
    try:
        saved = client.item(created["id"])
        saved_fields = saved["fields"]
        if (saved_fields.get("System.Title") != TITLE
                or saved_fields.get(APPLICATION) != "Obelix"
                or saved_fields.get(SUCCESS) != "Yes"
                or not any(
                    relation.get("rel") == TESTS
                    and urllib.parse.urlsplit(relation.get("url", "")).path.rstrip("/").endswith(f"/workitems/{pbi_id}")
                    for relation in saved.get("relations") or []
                )):
            raise ReportError("Created report fields or PBI link did not match the request.")
    except ReportError as error:
        raise ReportError(
            "Report creation was accepted but verification failed. Do not create it again blindly.",
            report_id=created["id"], created=True,
        ) from error
    return {**client.summary(saved), "pbi_id": pbi_id,
            "application": "Obelix", "testing_successful_by_dev": True}


def get_test_steps(report_id):
    client = _Client()
    item = client.item(report_id)
    return {**client.summary(item), "steps": _step_rows(_parse_steps(
        item["fields"].get(STEPS, ""),
    ))}


def edit_test_steps(report_id, expected_revision, operations):
    client = _Client()
    item = client.item(report_id)
    xml, rows = _edit_steps(item["fields"].get(STEPS, ""), operations)
    saved = client.patch(item, expected_revision, [
        {"op": "add", "path": f"/fields/{STEPS}", "value": xml},
    ])
    actual = _step_rows(_parse_steps(saved["fields"].get(STEPS, "")))
    if (len(actual) != len(rows) or any(
        saved_row["step_id"] != requested["step_id"]
        or not all(_html_matches(saved_row[key], requested[key])
                   for key in ("action", "expected_result"))
        for saved_row, requested in zip(actual, rows)
    )):
        raise ReportError("Step update was accepted but ADO normalized or changed the content; read the steps before retrying.",
                          report_id=report_id, update_accepted=True, revision=saved["rev"])
    return {**client.summary(saved), "steps": actual}


def get_test_evidence(report_id):
    client = _Client()
    item = client.item(report_id)
    return {**client.summary(item), "html": _evidence(item),
            "attachments": _public_attachments(client, item)}


def edit_test_evidence(report_id, expected_revision, html, mode="append"):
    client = _Client()
    item = client.item(report_id)
    current = _evidence(item)
    value = current + html if mode == "append" else html
    saved = client.patch(item, expected_revision, [
        {"op": "add", "path": "/fields/System.Description", "value": value},
    ])
    actual = _evidence(saved)
    if not _html_matches(actual, value):
        raise ReportError(
            "Evidence update was accepted but ADO changed the HTML; read the evidence before retrying.",
            report_id=report_id, update_accepted=True, revision=saved["rev"],
        )
    return {**client.summary(saved), "html": actual}


def list_test_report_attachments(report_id):
    client = _Client()
    item = client.item(report_id)
    return {**client.summary(item), "attachments": _public_attachments(client, item)}


def download_test_report_attachment(report_id, attachment_id, destination_path=None):
    client = _Client()
    item = client.item(report_id)
    attachment = client.attachment(item, attachment_id, include_inline=True)
    data = client.request("GET", f"attachments/{attachment['attachment_id']}", raw=True)
    result = {"report_id": report_id, "attachment_id": attachment["attachment_id"],
              "name": attachment["name"], "size_bytes": len(data)}
    if destination_path is None:
        return {**result, "content_base64": base64.b64encode(data).decode("ascii")}
    path = Path(destination_path)
    if not path.is_absolute():
        raise ReportError("destination_path must be an absolute local path.")
    try:
        with path.open("xb") as handle:
            try:
                handle.write(data)
            except OSError:
                handle.close()
                path.unlink()
                raise
    except OSError as error:
        raise ReportError(
            "Could not save the attachment. Use an existing directory and a new filename; existing files are never overwritten."
        ) from error
    return {**result, "destination_path": str(path)}


def _upload_content(source_path=None, content_base64=None, file_name=None, inline_only=False):
    if (source_path is None) == (content_base64 is None):
        raise ReportError("Supply exactly one of source_path and content_base64.")
    if source_path is not None:
        path = Path(source_path)
        if not path.is_absolute():
            raise ReportError("source_path must be an absolute local file path.")
        try:
            with path.open("rb") as handle:
                data = handle.read(MAX_ATTACHMENT_BYTES + 1)
        except OSError as error:
            raise ReportError("Could not read the local attachment file.") from error
        file_name = file_name or path.name
    else:
        try:
            data = base64.b64decode(content_base64, validate=True)
        except (ValueError, binascii.Error) as error:
            raise ReportError("content_base64 must contain valid base64.") from error
    if not file_name or "/" in file_name or "\\" in file_name or file_name in (".", ".."):
        raise ReportError("A plain attachment file_name is required.")
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise ReportError("Attachment exceeds the 8 MiB transfer limit.")
    return data, file_name, inline_only


def _upload_attachment(client, data, file_name, inline_only):
    uploaded = client.request("POST", f"attachments?fileName={urllib.parse.quote(file_name, safe='')}", data)
    try:
        attachment_id = _attachment_id(uploaded.get("url", ""))
    except ReportError as error:
        raise ReportError(
            "Upload was accepted but returned no valid attachment URL. Inspect the report before retrying.",
            upload_accepted=True,
        ) from error
    url = (
        f"{client.base}/attachments/{attachment_id}"
        f"?fileName={urllib.parse.quote(file_name, safe='')}"
    )
    return {"attachment_id": attachment_id,
            "name": file_name, "url": url, "size_bytes": len(data), "inline_only": inline_only,
            "image_html": f'<img src="{html.escape(url, quote=True)}" alt="{html.escape(file_name, quote=True)}">'}


def upload_test_report_attachment(report_id, expected_revision, source_path=None,
                                  content_base64=None, file_name=None, inline_only=False):
    try:
        result = upload_test_report_attachments(report_id, expected_revision, [{
            "source_path": source_path, "content_base64": content_base64,
            "file_name": file_name, "inline_only": inline_only,
        }])
    except ReportError as error:
        uploaded = error.details.get("uploaded", [])
        if uploaded:
            raise ReportError(
                str(error), **error.details, attachment_id=uploaded[0]["attachment_id"],
                attachment_url=uploaded[0]["url"],
            ) from error
        raise
    return {key: value for key, value in result.items() if key != "attachments"} | result["attachments"][0]


def upload_test_report_attachments(report_id, expected_revision, attachments):
    contents = [_upload_content(**attachment) for attachment in attachments]
    client = _Client()
    item = client.item(report_id)
    if item["rev"] != expected_revision:
        raise ReportError("The report changed; read it again before uploading.")
    uploaded = []
    failed_index = 0
    try:
        for failed_index, (data, file_name, inline_only) in enumerate(contents):
            uploaded.append(_upload_attachment(client, data, file_name, inline_only))
    except ReportError as error:
        raise ReportError(
            "Attachment batch upload stopped. Inspect uploaded files and the failed upload before retrying.",
            **{**error.details, "report_id": report_id, "uploaded": uploaded,
               "failed_index": failed_index, "cause": str(error),
               **({"upload_accepted": True} if uploaded else {})},
        ) from error
    operations = [{
        "op": "add", "path": "/relations/-",
        "value": {"rel": "AttachedFile", "url": attachment["url"],
                  "attributes": {"name": attachment["name"],
                                 "comment": "Uploaded through Feature Manager MCP"}},
    } for attachment in uploaded if not attachment["inline_only"]]
    try:
        saved = client.patch(item, expected_revision, operations) if operations else client.item(report_id)
        if not operations:
            if saved["rev"] != expected_revision:
                raise ReportError("The report changed while the inline image was uploading.")
        for attachment in uploaded:
            if (not attachment["inline_only"]
                    and client.attachment(saved, attachment["attachment_id"])["name"] != attachment["name"]):
                raise ReportError("The attachment was linked but its filename was not saved.")
    except ReportError as error:
        raise ReportError(
            "Attachments uploaded, but report linking or revision verification failed. Do not upload again; inspect the report.",
            **{**error.details, "report_id": report_id, "uploaded": uploaded, "upload_accepted": True},
        ) from error
    return {**client.summary(saved), "attachments": uploaded}


def download_test_report_attachments(report_id, attachments):
    completed = []
    for index, attachment in enumerate(attachments):
        try:
            completed.append(download_test_report_attachment(report_id, **attachment))
        except ReportError as error:
            raise ReportError(
                "Attachment download batch stopped. Completed files were not rolled back.",
                **{**error.details, "report_id": report_id, "completed": completed,
                   "failed_index": index, "cause": str(error)},
            ) from error
    return {"report_id": report_id, "attachments": completed}


def unlink_test_report_attachment(report_id, attachment_id, expected_revision):
    result = unlink_test_report_attachments(report_id, [attachment_id], expected_revision)
    return {key: value for key, value in result.items() if key != "attachment_ids"} | {
        "attachment_id": result["attachment_ids"][0],
    }


def _batch_attachment_ids(attachment_ids):
    normalized = [str(uuid.UUID(value)) for value in attachment_ids]
    if len(set(normalized)) != len(normalized):
        raise ReportError("Duplicate attachment IDs are not allowed.")
    return normalized


def unlink_test_report_attachments(report_id, attachment_ids, expected_revision):
    attachment_ids = _batch_attachment_ids(attachment_ids)
    client = _Client()
    item = client.item(report_id)
    attachments = [entry for entry in client.attachments(item)
                   if entry["attachment_id"] in attachment_ids]
    if {entry["attachment_id"] for entry in attachments} != set(attachment_ids):
        raise ReportError("An attachment is not linked to this report.")
    saved = client.patch(item, expected_revision, [{
        "op": "remove", "path": f"/relations/{attachment['_relation_index']}",
    } for attachment in sorted(attachments, key=lambda entry: entry["_relation_index"], reverse=True)])
    if any(entry["attachment_id"] in attachment_ids
           for entry in client.attachments(saved)):
        raise ReportError("Attachment removal could not be verified.", report_id=report_id,
                          update_accepted=True, revision=saved["rev"])
    return {**client.summary(saved), "attachment_ids": attachment_ids,
            "removed_from_report": True,
            "note": "The attachment relation was removed; evidence HTML and the stored ADO blob were not deleted."}


def delete_test_report_attachments(report_id, attachment_ids, expected_revision):
    attachment_ids = _batch_attachment_ids(attachment_ids)
    client = _Client()
    item = client.item(report_id)
    if item["rev"] != expected_revision:
        raise ReportError("The report changed; read it again before permanently deleting attachments.")
    for attachment_id in attachment_ids:
        client.attachment(item, attachment_id, include_inline=True)
    completed = []
    revision = expected_revision
    for index, attachment_id in enumerate(attachment_ids):
        try:
            result = delete_test_report_attachment(report_id, attachment_id, revision)
        except ReportError as error:
            raise ReportError(
                "Permanent deletion batch stopped. Completed deletions cannot be undone; inspect before retrying.",
                **{**error.details, "report_id": report_id, "completed": completed,
                   "failed_index": index, "attachment_id": attachment_id, "cause": str(error)},
            ) from error
        completed.append(result)
        revision = result["revision"]
    return {**client.summary(item), "revision": revision, "attachments": completed}


def delete_test_report_attachment(report_id, attachment_id, expected_revision):
    client = _Client()
    item = client.item(report_id)
    if item["rev"] != expected_revision:
        raise ReportError("The report changed; read it again before permanently deleting the attachment.")
    attachment = client.attachment(item, attachment_id, include_inline=True)
    attachment_id = attachment["attachment_id"]
    destroyed = client.request("DELETE", f"attachments/{attachment_id}",
                               api_version="7.2-preview.4")
    try:
        if destroyed.get("attachment", {}).get("id") != attachment_id:
            raise ReportError("ADO did not confirm the expected attachment ID.")
        try:
            client.request("GET", f"attachments/{attachment_id}", raw=True)
        except ReportError as error:
            if error.details.get("http_status") != 404:
                raise
        else:
            raise ReportError("The attachment is still downloadable.")
        saved = client.item(report_id)
    except ReportError as error:
        raise ReportError(
            "Permanent deletion was accepted but could not be verified. Do not repeat blindly; inspect the report and attachment.",
            report_id=report_id, attachment_id=attachment_id, delete_accepted=True,
        ) from error
    return {**client.summary(saved), "attachment_id": attachment_id,
            "permanently_deleted": True,
            "affected_work_items": destroyed.get("affectedWorkItems", []),
            "note": "The uploaded file was permanently deleted. Existing HTML and historical references no longer display it."}
