"""Offline REST and MCP coverage for Test Report reads, writes and transfers."""

import asyncio
import base64
import copy
import io
import json
import tempfile
import unittest
import urllib.error
import urllib.parse
import uuid
from pathlib import Path
from unittest.mock import patch

import data_sources
from data_sources import settings
from data_sources.ado import test_reports as reports
from mcp_history import Action, AuditHistory, audit_payload
from mcp_service import McpService
from mcp_tools import execute_tool, tool_definitions


class FakeAdo:
    def __init__(self):
        self.items = {
            42: {"id": 42, "rev": 3, "fields": {
                "System.Title": "Feature", "System.WorkItemType": "Product Backlog Item",
                "System.AreaPath": "Project\\Team", "System.IterationPath": "Project\\Sprint",
            }, "relations": []},
            100: {"id": 100, "rev": 1, "fields": {
                "System.Title": "Test Report", "System.WorkItemType": "Test Case",
                "System.Description": "<p>Existing evidence</p>",
                reports.STEPS: (
                    '<steps id="0" last="7"><step id="7" type="ValidateStep">'
                    '<parameterizedString isformatted="true">&lt;p&gt;Old action&lt;/p&gt;</parameterizedString>'
                    '<parameterizedString isformatted="true">&lt;p&gt;Old result&lt;/p&gt;</parameterizedString>'
                    '<description>Preserve me</description></step></steps>'
                ),
            }, "relations": []},
        }
        self.blobs = {}
        self.calls = []
        self.fail_link = False
        self.normalize_html = False
        self.next_id = 101

    def __call__(self, request, timeout):
        parsed = urllib.parse.urlsplit(request.full_url)
        path = urllib.parse.unquote(parsed.path.split("/_apis/wit/", 1)[1])
        method = request.get_method()
        self.calls.append((method, path, request))
        if path.startswith("attachments"):
            if method == "POST":
                attachment_id = str(uuid.uuid4())
                self.blobs[attachment_id] = (
                    request.data, urllib.parse.parse_qs(parsed.query)["fileName"][0],
                )
                return self.response({"url": f"https://dev.azure.com/org/Project/_apis/wit/attachments/{attachment_id}?fileName=image.png"})
            attachment_id = path.rsplit("/", 1)[-1]
            if attachment_id not in self.blobs:
                raise urllib.error.HTTPError(request.full_url, 404, "missing", {}, io.BytesIO())
            if method == "DELETE":
                del self.blobs[attachment_id]
                affected = []
                for item in self.items.values():
                    relations = item["relations"]
                    remaining = [
                        relation for relation in relations
                        if relation.get("rel") != "AttachedFile"
                        or reports._attachment_id(relation["url"]) != attachment_id
                    ]
                    if len(remaining) != len(relations):
                        item["relations"] = remaining
                        item["rev"] += 1
                        affected.append({"id": item["id"]})
                return self.response({"attachment": {"id": attachment_id},
                                      "affectedWorkItems": affected})
            return io.BytesIO(self.blobs[attachment_id][0])
        if method == "POST":
            item_id = self.next_id
            self.next_id += 1
            item = {"id": item_id, "rev": 0, "fields": {"System.WorkItemType": "Test Case"},
                    "relations": []}
            self.items[item_id] = item
        else:
            item_id = int(path.rsplit("/", 1)[-1])
            if item_id not in self.items:
                raise urllib.error.HTTPError(request.full_url, 404, "missing", {}, io.BytesIO())
            item = self.items[item_id]
        if method in ("PATCH", "POST"):
            if self.fail_link and method == "PATCH":
                raise urllib.error.HTTPError(request.full_url, 412, "conflict", {}, io.BytesIO())
            for operation in json.loads(request.data):
                key = operation["path"]
                if operation["op"] == "test":
                    if operation["value"] != item["rev"]:
                        raise AssertionError("Wrong revision test")
                elif key.startswith("/fields/"):
                    value = operation["value"]
                    if self.normalize_html and isinstance(value, str):
                        value = value.replace("<p>", "<P>").replace("</p>", " </P>")
                    item["fields"][key[len("/fields/"):]] = value
                elif operation["op"] == "remove":
                    del item["relations"][int(key.rsplit("/", 1)[-1])]
                elif key == "/relations/-":
                    relation = copy.deepcopy(operation["value"])
                    if relation["rel"] == "AttachedFile":
                        attachment_id = reports._attachment_id(relation["url"])
                        content, _ = self.blobs[attachment_id]
                        linked_name = urllib.parse.parse_qs(
                            urllib.parse.urlsplit(relation["url"]).query,
                        ).get("fileName", [None])[0]
                        attributes = relation.setdefault("attributes", {})
                        attributes.setdefault("name", linked_name)
                        attributes["resourceSize"] = len(content)
                    item["relations"].append(relation)
                    if relation["rel"] == reports.TESTS:
                        parent_id = int(relation["url"].rsplit("/", 1)[-1])
                        self.items[parent_id]["relations"].append({
                            "rel": reports.TESTED_BY,
                            "url": f"https://dev.azure.com/org/Project/_apis/wit/workitems/{item_id}",
                        })
            item["rev"] += 1
        return self.response(item)

    @staticmethod
    def response(data):
        return io.BytesIO(json.dumps(data).encode("utf-8"))


class TestReportTests(unittest.TestCase):
    def setUp(self):
        self.ado = FakeAdo()
        self.patches = [
            patch("pbi.load_secrets", return_value={
                "ado_organization_url": "https://dev.azure.com/org", "ado_project": "Project",
            }),
            patch("data_sources.ado.board._ado_auth_header", return_value=("Basic PRIVATE", None)),
            patch("urllib.request.urlopen", side_effect=self.ado),
            patch.object(settings, "_selection", dict.fromkeys(settings.SOURCES, "ADO")),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def call(self, name, **kwargs):
        return execute_tool(name, {"reason": "Offline verification", **kwargs})

    def test_project_setting_accepts_plain_or_url_encoded_names(self):
        for project in ("Project Name", "Project%20Name"):
            with self.subTest(project=project), patch("pbi.load_secrets", return_value={
                "ado_organization_url": "https://dev.azure.com/org", "ado_project": project,
            }):
                client = reports._Client()
                self.assertEqual(client.base, "https://dev.azure.com/org/Project%20Name/_apis/wit")
                self.assertIn("/Project%20Name/_workitems/", client.summary(self.ado.items[100])["url"])
                self.call("find_test_reports", pbi_id=42)
                self.assertNotIn("%2520", self.ado.calls[-1][2].full_url)

    def test_create_defaults_pbi_link_duplicates_and_existence(self):
        self.assertFalse(self.call("find_test_reports", pbi_id=42)["exists"])
        first = self.call("create_test_report", pbi_id=42)
        second = self.call("create_test_report", pbi_id=42)
        self.assertNotEqual(first["report_id"], second["report_id"])
        stored = self.ado.items[first["report_id"]]
        self.assertEqual(stored["fields"][reports.APPLICATION], "Obelix")
        self.assertEqual(stored["fields"][reports.SUCCESS], "Yes")
        self.assertEqual(stored["fields"]["System.Title"], "Test Report")
        self.assertEqual(stored["fields"]["System.AreaPath"], "Project\\Team")
        self.assertEqual(stored["fields"]["System.IterationPath"], "Project\\Sprint")
        self.assertEqual(stored["relations"][0]["rel"], reports.TESTS)
        found = self.call("find_test_reports", pbi_id=42)
        self.assertTrue(found["exists"])
        self.assertEqual({row["report_id"] for row in found["reports"]},
                         {first["report_id"], second["report_id"]})
        create_request = next(req for method, path, req in self.ado.calls if method == "POST")
        self.assertEqual(create_request.get_header("Content-type"), "application/json-patch+json")
        with self.assertRaises(reports.ReportError):
            self.call("find_test_reports", pbi_id=999)

    def test_find_returns_all_linked_reports_regardless_of_title(self):
        first = self.call("create_test_report", pbi_id=42)
        second = self.call("create_test_report", pbi_id=42)
        self.ado.items[second["report_id"]]["fields"]["System.Title"] = "Regression results"
        self.ado.items[103] = {
            "id": 103, "rev": 1,
            "fields": {"System.WorkItemType": "Task", "System.Title": "Test Report"},
            "relations": [],
        }
        relations = self.ado.items[42]["relations"]
        relations.extend([
            copy.deepcopy(relations[0]),
            {"rel": reports.TESTED_BY,
             "url": "https://dev.azure.com/org/Project/_apis/wit/workitems/103"},
            {"rel": "System.LinkTypes.Related",
             "url": "https://dev.azure.com/org/Project/_apis/wit/workitems/100"},
        ])
        self.ado.calls.clear()
        found = self.call("find_test_reports", pbi_id=42)
        self.assertTrue(found["exists"])
        self.assertEqual(found["pbi_id"], 42)
        self.assertEqual(
            [(row["report_id"], row["title"]) for row in found["reports"]],
            [(first["report_id"], "Test Report"), (second["report_id"], "Regression results")],
        )
        self.assertTrue(all({"report_id", "title", "url", "revision"} <= row.keys()
                            for row in found["reports"]))
        self.assertTrue(all(method == "GET" for method, _, _ in self.ado.calls))

    def test_steps_batch_edit_preserves_ids_and_untouched_xml_and_escapes_html(self):
        before = self.call("get_test_steps", report_id=100)
        self.assertEqual(before["steps"][0]["step_id"], 7)
        edited = self.call("edit_test_steps", report_id=100, expected_revision=1, operations=[
            {"op": "update", "step_id": 7, "action": "<p>A & B</p>"},
            {"op": "add", "action": "<p>New</p>", "expected_result": "<p>Works</p>"},
        ])
        self.assertEqual([row["step_id"] for row in edited["steps"]], [7, 8])
        self.assertEqual(edited["steps"][0]["expected_result"], "<p>Old result</p>")
        root = reports._parse_steps(self.ado.items[100]["fields"][reports.STEPS])
        self.assertEqual(root[0].get("type"), "ValidateStep")
        self.assertEqual(root[0].findtext("description"), "Preserve me")
        self.assertIn("&lt;p&gt;A &amp; B&lt;/p&gt;", self.ado.items[100]["fields"][reports.STEPS])
        edited = self.call("edit_test_steps", report_id=100, expected_revision=2, operations=[
            {"op": "delete", "step_id": 7},
            {"op": "add", "after_step_id": 0, "action": "First", "expected_result": "OK"},
        ])
        self.assertEqual([row["step_id"] for row in edited["steps"]], [9, 8])
        patch_request = next(req for method, path, req in self.ado.calls if method == "PATCH")
        self.assertEqual(json.loads(patch_request.data)[0], {"op": "test", "path": "/rev", "value": 1})
        self.assertNotIn(reports.SUCCESS, json.dumps(json.loads(patch_request.data)))

    def test_stale_revision_and_invalid_steps_never_write(self):
        for operations, revision in (
            ([{"op": "delete", "step_id": 7}], 99),
            ([{"op": "update", "step_id": 99, "action": "missing"}], 1),
        ):
            with self.subTest(operations=operations), self.assertRaises(reports.ReportError):
                self.call("edit_test_steps", report_id=100,
                          expected_revision=revision, operations=operations)
        self.assertFalse(any(method == "PATCH" for method, _, _ in self.ado.calls))
        self.ado.items[100]["fields"][reports.STEPS] = '<steps><compref id="2" ref="3"/></steps>'
        with self.assertRaisesRegex(reports.ReportError, "Shared"):
            self.call("get_test_steps", report_id=100)

    def test_evidence_append_replace_and_html_normalization(self):
        self.ado.normalize_html = True
        edited = self.call("edit_test_evidence", report_id=100, expected_revision=1,
                          html="<p>More evidence</p>")
        self.assertIn("Existing evidence", edited["html"])
        self.assertIn("More evidence", edited["html"])
        read = self.call("get_test_evidence", report_id=100)
        self.assertEqual(read["revision"], 2)
        edited = self.call("edit_test_evidence", report_id=100, expected_revision=2,
                          html="<p>Replacement</p>", mode="replace")
        self.assertNotIn("Existing evidence", edited["html"])
        self.assertIn("Replacement", edited["html"])
        self.ado.items[100]["multilineFieldsFormat"] = {"System.Description": "markdown"}
        count = len(self.ado.calls)
        with self.assertRaisesRegex(reports.ReportError, "not HTML"):
            self.call("edit_test_evidence", report_id=100, expected_revision=3, html="test")
        self.assertFalse(any(method == "PATCH" for method, _, _ in self.ado.calls[count:]))

    def test_attachments_base64_file_transfer_and_relation_removal(self):
        uploaded = self.call("upload_test_report_attachment", report_id=100, expected_revision=1,
                             content_base64=base64.b64encode(b"image bytes").decode(),
                             file_name="image & example.png")
        attachment_id = uploaded["attachment_id"]
        listed = self.call("list_test_report_attachments", report_id=100)
        self.assertEqual(listed["attachments"][0]["attachment_id"], attachment_id)
        self.assertEqual(listed["attachments"][0]["name"], "image & example.png")
        relation = self.ado.items[100]["relations"][0]
        self.assertEqual(relation["attributes"]["name"], "image & example.png")
        self.assertEqual(
            urllib.parse.parse_qs(urllib.parse.urlsplit(relation["url"]).query)["fileName"],
            ["image & example.png"],
        )
        self.assertNotIn("_relation_index", listed["attachments"][0])
        downloaded = self.call("download_test_report_attachment", report_id=100,
                               attachment_id=attachment_id)
        self.assertEqual(base64.b64decode(downloaded["content_base64"]), b"image bytes")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "download.png"
            saved = self.call("download_test_report_attachment", report_id=100,
                              attachment_id=attachment_id, destination_path=str(path))
            self.assertNotIn("content_base64", saved)
            self.assertEqual(path.read_bytes(), b"image bytes")
            with self.assertRaises(reports.ReportError):
                self.call("download_test_report_attachment", report_id=100,
                          attachment_id=attachment_id, destination_path=str(path))
            self.assertEqual(path.read_bytes(), b"image bytes")
            local = self.call("upload_test_report_attachment", report_id=100, expected_revision=2,
                              source_path=str(path))
            self.assertEqual(local["size_bytes"], len(b"image bytes"))
        with self.assertRaisesRegex(reports.ReportError, "not linked"):
            self.call("download_test_report_attachment", report_id=100,
                      attachment_id=str(uuid.uuid4()))
        deleted = self.call("unlink_test_report_attachment", report_id=100,
                            expected_revision=3, attachment_id=attachment_id)
        self.assertTrue(deleted["removed_from_report"])
        self.assertEqual(len(self.call("list_test_report_attachments", report_id=100)["attachments"]), 1)
        self.assertIn(attachment_id, self.ado.blobs)

    def test_inline_upload_embeds_without_link_or_revision_change_and_can_be_downloaded(self):
        uploaded = self.call("upload_test_report_attachment", report_id=100, expected_revision=1,
                             content_base64="dGVzdA==", file_name="image & example.png",
                             inline_only=True)
        self.assertEqual(uploaded["revision"], 1)
        self.assertEqual(self.ado.items[100]["relations"], [])
        self.assertFalse(any(method == "PATCH" for method, _, _ in self.ado.calls))
        saved = self.call("edit_test_evidence", report_id=100, expected_revision=1,
                          html=uploaded["image_html"])
        self.assertIn(uploaded["image_html"], saved["html"])
        self.assertEqual(self.call("list_test_report_attachments", report_id=100)["attachments"], [])
        downloaded = self.call("download_test_report_attachment", report_id=100,
                               attachment_id=uploaded["attachment_id"])
        self.assertEqual(downloaded["content_base64"], "dGVzdA==")
        self.assertEqual(downloaded["name"], "image & example.png")
        deleted = self.call("delete_test_report_attachment", report_id=100,
                            attachment_id=uploaded["attachment_id"], expected_revision=saved["revision"])
        self.assertTrue(deleted["permanently_deleted"])
        self.assertNotIn(uploaded["attachment_id"], self.ado.blobs)
        self.assertIn(uploaded["image_html"], self.ado.items[100]["fields"]["System.Description"])

    def test_inline_upload_concurrent_edit_returns_blob_for_recovery(self):
        original = self.ado.__call__

        def concurrent_edit(request, timeout):
            response = original(request, timeout)
            if request.get_method() == "POST" and "/attachments?" in request.full_url:
                self.ado.items[100]["rev"] += 1
            return response

        with patch("urllib.request.urlopen", side_effect=concurrent_edit):
            with self.assertRaises(reports.ReportError) as caught:
                self.call("upload_test_report_attachment", report_id=100, expected_revision=1,
                          content_base64="dGVzdA==", file_name="image.png", inline_only=True)
        self.assertTrue(caught.exception.details["upload_accepted"])
        self.assertIn(caught.exception.details["attachment_id"], self.ado.blobs)
        self.assertEqual(self.ado.items[100]["relations"], [])

    def test_permanent_delete_destroys_blob_and_uses_delete_api_version(self):
        uploaded = self.call("upload_test_report_attachment", report_id=100, expected_revision=1,
                             content_base64="dGVzdA==", file_name="image.png")
        deleted = self.call("delete_test_report_attachment", report_id=100, expected_revision=2,
                            attachment_id=uploaded["attachment_id"])
        self.assertTrue(deleted["permanently_deleted"])
        self.assertNotIn(uploaded["attachment_id"], self.ado.blobs)
        self.assertEqual(self.ado.items[100]["relations"], [])
        request = next(request for method, _, request in self.ado.calls if method == "DELETE")
        self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query),
                         {"api-version": ["7.2-preview.4"]})

    def test_permanent_delete_rejects_stale_unrelated_and_external_images(self):
        attachment_id = str(uuid.uuid4())
        self.ado.blobs[attachment_id] = (b"test", "image.png")
        for revision, markup in (
            (9, ""),
            (1, ""),
            (1, f'<img src="https://external.example/_apis/wit/attachments/{attachment_id}">'),
            (1, f'<img src="https://dev.azure.com/other/_apis/wit/attachments/{attachment_id}">'),
        ):
            self.ado.items[100]["fields"]["System.Description"] = markup
            with self.subTest(revision=revision, markup=markup), self.assertRaises(reports.ReportError):
                self.call("delete_test_report_attachment", report_id=100,
                          expected_revision=revision, attachment_id=attachment_id)
        self.assertFalse(any(method == "DELETE" for method, _, _ in self.ado.calls))
        self.assertIn(attachment_id, self.ado.blobs)

    def test_permanent_delete_permission_failure_is_not_reported_as_success(self):
        uploaded = self.call("upload_test_report_attachment", report_id=100, expected_revision=1,
                             content_base64="dGVzdA==", file_name="image.png")
        original = self.ado.__call__

        def denied(request, timeout):
            if request.get_method() == "DELETE":
                raise urllib.error.HTTPError(request.full_url, 403, "denied", {}, io.BytesIO())
            return original(request, timeout)

        with patch("urllib.request.urlopen", side_effect=denied):
            with self.assertRaises(reports.ReportError) as caught:
                self.call("delete_test_report_attachment", report_id=100, expected_revision=2,
                          attachment_id=uploaded["attachment_id"])
        self.assertEqual(caught.exception.details["http_status"], 403)
        self.assertIn(uploaded["attachment_id"], self.ado.blobs)

    def test_permanent_delete_verification_failure_reports_accepted_operation(self):
        uploaded = self.call("upload_test_report_attachment", report_id=100, expected_revision=1,
                             content_base64="dGVzdA==", file_name="image.png")
        original = self.ado.__call__

        def retained_blob(request, timeout):
            if request.get_method() == "DELETE":
                return FakeAdo.response({"attachment": {"id": uploaded["attachment_id"]}})
            return original(request, timeout)

        with patch("urllib.request.urlopen", side_effect=retained_blob):
            with self.assertRaises(reports.ReportError) as caught:
                self.call("delete_test_report_attachment", report_id=100, expected_revision=2,
                          attachment_id=uploaded["attachment_id"])
        self.assertTrue(caught.exception.details["delete_accepted"])

    def test_partial_upload_failure_reports_existing_blob_without_retry(self):
        self.ado.fail_link = True
        with self.assertRaises(reports.ReportError) as caught:
            self.call("upload_test_report_attachment", report_id=100, expected_revision=1,
                      content_base64="dGVzdA==", file_name="image.png")
        self.assertTrue(caught.exception.details["upload_accepted"])
        self.assertIn(caught.exception.details["attachment_id"], self.ado.blobs)
        self.assertEqual(len(self.ado.blobs), 1)
        self.assertEqual(self.ado.items[100]["relations"], [])

    def test_upload_reports_partial_failure_if_filename_is_not_persisted(self):
        original = self.ado.__call__

        def drop_name(request, timeout):
            response = original(request, timeout)
            if request.get_method() == "GET" and "/workitems/100?" in request.full_url:
                body = json.load(response)
                response.close()
                for relation in body.get("relations", []):
                    if relation.get("rel") == "AttachedFile":
                        relation["attributes"]["name"] = None
                return FakeAdo.response(body)
            return response

        with patch("urllib.request.urlopen", side_effect=drop_name):
            with self.assertRaises(reports.ReportError) as caught:
                self.call("upload_test_report_attachment", report_id=100, expected_revision=1,
                          content_base64="dGVzdA==", file_name="image.png")
        self.assertTrue(caught.exception.details["upload_accepted"])
        self.assertEqual(len(self.ado.blobs), 1)
        self.assertEqual(len(self.ado.items[100]["relations"]), 1)

    def test_attachment_validation_before_upload_and_stale_guard(self):
        for kwargs in (
            {"source_path": "relative.png"},
            {"content_base64": "not-base64", "file_name": "image.png"},
            {"content_base64": "dGVzdA==", "file_name": "..\\image.png"},
            {"content_base64": "dGVzdA==", "file_name": "image.png", "expected_revision": 9},
            {"source_path": "C:\\missing", "content_base64": "dGVzdA==", "file_name": "image.png"},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises((reports.ReportError, ValueError)):
                self.call("upload_test_report_attachment",
                          **{"report_id": 100, "expected_revision": 1, **kwargs})
        self.assertEqual(self.ado.blobs, {})

    def test_batch_upload_mixed_files_uses_one_guarded_patch_and_returns_all_handles(self):
        uploaded = self.call("upload_test_report_attachments", report_id=100, expected_revision=1,
                             attachments=[
                                 {"content_base64": "dGVzdA==", "file_name": "one.json"},
                                 {"content_base64": "dGVzdA==", "file_name": "two.png", "inline_only": True},
                                 {"content_base64": "dGVzdA==", "file_name": "three.json"},
                             ])
        self.assertEqual(uploaded["revision"], 2)
        self.assertEqual(len(uploaded["attachments"]), 3)
        self.assertEqual(len(self.ado.blobs), 3)
        self.assertEqual(len(self.ado.items[100]["relations"]), 2)
        patches = [json.loads(req.data) for method, _, req in self.ado.calls if method == "PATCH"]
        self.assertEqual(len(patches), 1)
        self.assertEqual(patches[0][0], {"op": "test", "path": "/rev", "value": 1})
        self.assertEqual(len(patches[0]), 3)
        for attachment in uploaded["attachments"]:
            self.assertIn(attachment["attachment_id"], attachment["image_html"])

    def test_batch_inline_upload_revision_and_prevalidation(self):
        attachment = {"content_base64": "dGVzdA==", "file_name": "one.png", "inline_only": True}
        for files, revision in (([attachment, {**attachment, "content_base64": "invalid"}], 1),
                                ([attachment], 99)):
            with self.subTest(files=files, revision=revision), self.assertRaises(reports.ReportError):
                self.call("upload_test_report_attachments", report_id=100,
                          expected_revision=revision, attachments=files)
        self.assertEqual(self.ado.blobs, {})
        result = self.call("upload_test_report_attachments", report_id=100, expected_revision=1,
                           attachments=[attachment, attachment])
        self.assertEqual(result["revision"], 1)
        self.assertEqual(self.ado.items[100]["relations"], [])
        self.assertFalse(any(method == "PATCH" for method, _, _ in self.ado.calls))

    def test_batch_upload_conflict_keeps_all_uploaded_handles(self):
        self.ado.fail_link = True
        with self.assertRaises(reports.ReportError) as caught:
            self.call("upload_test_report_attachments", report_id=100, expected_revision=1,
                      attachments=[{"content_base64": "dGVzdA==", "file_name": name}
                                   for name in ("one.json", "two.json")])
        self.assertEqual({row["attachment_id"] for row in caught.exception.details["uploaded"]},
                         set(self.ado.blobs))
        self.assertEqual(len(self.ado.blobs), 2)
        self.assertEqual(self.ado.items[100]["relations"], [])

    def test_batch_upload_stops_at_failed_transfer_with_recovery_handles(self):
        original = self.ado.__call__

        def fail_second(request, timeout):
            if request.get_method() == "POST" and len(self.ado.blobs) == 1:
                raise urllib.error.URLError("disconnected")
            return original(request, timeout)

        with patch("urllib.request.urlopen", side_effect=fail_second):
            with self.assertRaises(reports.ReportError) as caught:
                self.call("upload_test_report_attachments", report_id=100, expected_revision=1,
                          attachments=[{"content_base64": "dGVzdA==", "file_name": name}
                                       for name in ("one.json", "two.json", "three.json")])
        self.assertEqual(caught.exception.details["failed_index"], 1)
        self.assertEqual(len(caught.exception.details["uploaded"]), 1)
        self.assertEqual(len(self.ado.blobs), 1)
        self.assertEqual(self.ado.items[100]["relations"], [])

    def test_batch_inline_upload_detects_concurrent_edit_without_losing_handles(self):
        original = self.ado.__call__

        def concurrent_edit(request, timeout):
            response = original(request, timeout)
            if request.get_method() == "POST" and len(self.ado.blobs) == 2:
                self.ado.items[100]["rev"] += 1
            return response

        with patch("urllib.request.urlopen", side_effect=concurrent_edit):
            with self.assertRaises(reports.ReportError) as caught:
                self.call("upload_test_report_attachments", report_id=100, expected_revision=1,
                          attachments=[{"content_base64": "dGVzdA==", "file_name": name,
                                        "inline_only": True} for name in ("one.png", "two.png")])
        self.assertEqual(len(caught.exception.details["uploaded"]), 2)
        self.assertTrue(caught.exception.details["upload_accepted"])
        self.assertEqual(self.ado.items[100]["relations"], [])
        self.assertFalse(any(method == "PATCH" for method, _, _ in self.ado.calls))

    def test_batch_unlink_removes_descending_indices_and_preserves_unselected_relations(self):
        uploaded = self.call("upload_test_report_attachments", report_id=100, expected_revision=1,
                             attachments=[{"content_base64": "dGVzdA==", "file_name": name}
                                          for name in ("one.json", "two.json", "three.json")])
        ids = [row["attachment_id"] for row in uploaded["attachments"]]
        for selected, revision in (([ids[0], str(uuid.uuid4())], 2),
                                   ([ids[0], ids[0].upper()], 2), ([ids[0]], 1)):
            with self.subTest(selected=selected), self.assertRaises(reports.ReportError):
                self.call("unlink_test_report_attachments", report_id=100,
                          expected_revision=revision, attachment_ids=selected)
        self.ado.calls.clear()
        result = self.call("unlink_test_report_attachments", report_id=100, expected_revision=2,
                           attachment_ids=[ids[0], ids[2]])
        self.assertEqual(result["revision"], 3)
        self.assertEqual(len(self.ado.blobs), 3)
        self.assertEqual(reports._attachment_id(self.ado.items[100]["relations"][0]["url"]), ids[1])
        patches = [json.loads(req.data) for method, _, req in self.ado.calls if method == "PATCH"]
        self.assertEqual(len(patches), 1)
        self.assertEqual([op["path"] for op in patches[0][1:]], ["/relations/2", "/relations/0"])

    def test_batch_download_and_permanent_delete_partial_failure(self):
        uploaded = self.call("upload_test_report_attachments", report_id=100, expected_revision=1,
                             attachments=[{"content_base64": "dGVzdA==", "file_name": name}
                                          for name in ("one.json", "two.json", "three.json")])
        ids = [row["attachment_id"] for row in uploaded["attachments"]]
        with tempfile.TemporaryDirectory() as directory:
            paths = [Path(directory) / name for name in ("one.json", "two.json")]
            result = self.call("download_test_report_attachments", report_id=100, attachments=[
                {"attachment_id": attachment_id, "destination_path": str(path)}
                for attachment_id, path in zip(ids, paths)
            ])
            self.assertEqual(len(result["attachments"]), 2)
            self.assertEqual([path.read_bytes() for path in paths], [b"test", b"test"])
        with self.assertRaises(reports.ReportError) as caught:
            self.call("download_test_report_attachments", report_id=100, attachments=[
                {"attachment_id": ids[0]}, {"attachment_id": str(uuid.uuid4())},
            ])
        self.assertEqual(caught.exception.details["failed_index"], 1)
        self.assertEqual(caught.exception.details["completed"][0]["content_base64"], "dGVzdA==")
        for revision, selected in ((1, ids), (2, [ids[0], str(uuid.uuid4())])):
            with self.assertRaises(reports.ReportError):
                self.call("delete_test_report_attachments", report_id=100,
                          expected_revision=revision, attachment_ids=selected)
        self.assertEqual(len(self.ado.blobs), 3)
        original = self.ado.__call__

        def fail_second(request, timeout):
            if request.get_method() == "DELETE" and ids[1] in request.full_url:
                raise urllib.error.HTTPError(request.full_url, 403, "denied", {}, io.BytesIO())
            return original(request, timeout)

        with patch("urllib.request.urlopen", side_effect=fail_second):
            with self.assertRaises(reports.ReportError) as caught:
                self.call("delete_test_report_attachments", report_id=100,
                          expected_revision=2, attachment_ids=ids)
        self.assertEqual(caught.exception.details["failed_index"], 1)
        self.assertEqual(caught.exception.details["completed"][0]["revision"], 3)
        self.assertEqual(set(self.ado.blobs), set(ids[1:]))
        result = self.call("delete_test_report_attachments", report_id=100,
                           expected_revision=3, attachment_ids=ids[1:])
        self.assertEqual(result["revision"], 5)
        self.assertEqual(self.ado.blobs, {})
        self.assertEqual(len(result["attachments"]), 2)

    def test_concise_mutations_keep_revision_and_verification_without_large_bodies(self):
        full = self.call("edit_test_evidence", report_id=100, expected_revision=1, html="x" * 10000)
        concise = self.call("edit_test_evidence", report_id=100, expected_revision=2,
                            html="<p>More</p>", response_mode="concise")
        self.assertEqual(concise["report_id"], 100)
        self.assertEqual(concise["revision"], 3)
        self.assertNotIn("html", concise)
        self.assertLess(len(json.dumps(concise)), len(json.dumps(full)) / 10)
        steps = self.call("edit_test_steps", report_id=100, expected_revision=3,
                          response_mode="concise", operations=[{"op": "delete", "step_id": 7}])
        self.assertNotIn("steps", steps)
        self.assertEqual(steps["operations_applied"], 1)
        original = self.ado.__call__

        def changed_content(request, timeout):
            response = original(request, timeout)
            if request.get_method() == "PATCH":
                self.ado.items[100]["fields"]["System.Description"] = "Unexpected"
            return response

        with patch("urllib.request.urlopen", side_effect=changed_content):
            with self.assertRaises(reports.ReportError) as caught:
                self.call("edit_test_evidence", report_id=100, expected_revision=4,
                          html="<p>Requested</p>", response_mode="concise")
        self.assertTrue(caught.exception.details["update_accepted"])

    def test_batch_schemas_provider_failures_and_audit_redaction(self):
        for name, kwargs in (
            ("upload_test_report_attachments", {"expected_revision": 1, "attachments": []}),
            ("upload_test_report_attachments", {"expected_revision": 1, "attachments": [{
                "source_path": "C:\\image.png", "content_base64": "PRIVATE", "file_name": "one.png",
            }]}),
            ("unlink_test_report_attachments", {"expected_revision": 1,
                                               "attachment_ids": [str(uuid.uuid4())] * 21}),
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.call(name, report_id=100, **kwargs)
        with patch.object(settings, "_selection", dict.fromkeys(settings.SOURCES, "GitHub")):
            for name, kwargs in (
                ("upload_test_report_attachments", {"expected_revision": 1, "attachments": [{
                    "content_base64": "dGVzdA==", "file_name": "one.png",
                }]}),
                ("download_test_report_attachments", {"attachments": [{"attachment_id": str(uuid.uuid4())}]}),
                ("unlink_test_report_attachments", {"expected_revision": 1, "attachment_ids": [str(uuid.uuid4())]}),
                ("delete_test_report_attachments", {"expected_revision": 1, "attachment_ids": [str(uuid.uuid4())]}),
            ):
                with self.subTest(name=name), self.assertRaises(data_sources.SourceUnavailableError):
                    self.call(name, report_id=100, **kwargs)
        payload = audit_payload({"attachments": [{"file_name": "one.png", "content_base64": "PRIVATE"}],
                                 "response_mode": "concise"})
        self.assertEqual(payload["attachments"][0]["file_name"], "one.png")
        self.assertEqual(payload["response_mode"], "concise")
        self.assertNotIn("PRIVATE", json.dumps(payload))
        self.assertEqual(self.ado.calls, [])

    def test_service_batch_concise_handles_and_auditing(self):
        with tempfile.TemporaryDirectory() as directory:
            service = McpService(AuditHistory(directory))
            result = asyncio.run(service._call("upload_test_report_attachments", {
                "report_id": 100, "expected_revision": 1, "reason": "Publish artifacts",
                "response_mode": "concise", "attachments": [{
                    "content_base64": "UFJJVkFURQ==", "file_name": "one.json",
                }, {"content_base64": "UFJJVkFURQ==", "file_name": "two.json"}],
            }, "test client"))
            self.assertFalse(result.isError, result)
            payload = result.structuredContent
            self.assertEqual(payload["revision"], 2)
            self.assertEqual(len(payload["attachments"]), 2)
            self.assertTrue(all("image_html" in row for row in payload["attachments"]))
            deleted = asyncio.run(service._call("delete_test_report_attachments", {
                "report_id": 100, "expected_revision": 2, "reason": "Remove artifacts",
                "response_mode": "concise",
                "attachment_ids": [row["attachment_id"] for row in payload["attachments"]],
            }, "test client"))
            self.assertFalse(deleted.isError, deleted)
            self.assertEqual(deleted.structuredContent["revision"], 4)
            self.assertTrue(all("note" not in row and "title" not in row
                                for row in deleted.structuredContent["attachments"]))
            log = service.history.events()
            self.assertEqual(len(log), 2)
            self.assertNotIn("UFJJVkFURQ==", json.dumps(log))
            self.assertEqual(log[0]["payload"]["attachments"][0]["file_name"], "one.json")
            self.assertTrue(all(row["outcome"] == "ok" for row in log))

    def test_attachment_limit_accepts_boundary_and_rejects_larger_upload_and_download(self):
        with patch.object(reports, "MAX_ATTACHMENT_BYTES", 4):
            uploaded = self.call("upload_test_report_attachment", report_id=100, expected_revision=1,
                                 content_base64="dGVzdA==", file_name="image.png")
            self.assertEqual(uploaded["size_bytes"], 4)
            attachment_id = uploaded["attachment_id"]
            downloaded = self.call("download_test_report_attachment", report_id=100,
                                   attachment_id=attachment_id)
            self.assertEqual(downloaded["size_bytes"], 4)
            with self.assertRaisesRegex(reports.ReportError, "limit"):
                self.call("upload_test_report_attachment", report_id=100, expected_revision=2,
                          content_base64=base64.b64encode(b"12345").decode(), file_name="too-big.png")
            self.ado.blobs[attachment_id] = (b"12345", "image.png")
            with self.assertRaisesRegex(reports.ReportError, "limit"):
                self.call("download_test_report_attachment", report_id=100,
                          attachment_id=attachment_id)

    def test_creation_verification_failure_returns_created_id_without_retrying(self):
        original = self.ado.__call__

        def unexpected_fields(request, timeout):
            response = original(request, timeout)
            if request.get_method() == "GET" and "/workitems/101?" in request.full_url:
                body = json.load(response)
                response.close()
                body["fields"][reports.SUCCESS] = "No"
                return FakeAdo.response(body)
            return response

        with patch("urllib.request.urlopen", side_effect=unexpected_fields):
            with self.assertRaises(reports.ReportError) as caught:
                self.call("create_test_report", pbi_id=42)
        self.assertTrue(caught.exception.details["created"])
        self.assertEqual(caught.exception.details["report_id"], 101)
        self.assertEqual(len([method for method, _, _ in self.ado.calls if method == "POST"]), 1)

    def test_provider_selection_blocks_ado_and_catalogue_hints_are_correct(self):
        with patch.object(settings, "_selection", dict.fromkeys(settings.SOURCES, "GitHub")):
            for action, args in (
                ("create_test_report", {"pbi_id": 42}),
                ("get_test_steps", {"report_id": 100}),
            ):
                with self.assertRaises(data_sources.SourceUnavailableError):
                    self.call(action, **args)
        self.assertEqual(self.ado.calls, [])
        catalogue = {tool.name: tool for tool in tool_definitions()}
        self.assertEqual(set(catalogue), {action.value for action in Action})
        self.assertTrue(catalogue["get_test_evidence"].annotations.readOnlyHint)
        self.assertFalse(catalogue["create_test_report"].annotations.readOnlyHint)
        self.assertFalse(catalogue["download_test_report_attachment"].annotations.readOnlyHint)
        self.assertTrue(catalogue["delete_test_report_attachment"].annotations.destructiveHint)

    def test_service_records_report_id_without_persisting_evidence_or_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            service = McpService(AuditHistory(directory))
            result = asyncio.run(service._call("edit_test_evidence", {
                "report_id": 100, "expected_revision": 1, "html": "<p>PRIVATE_EVIDENCE</p>",
                "reason": "Update evidence",
            }, "test client"))
            self.assertFalse(result.isError)
            log = service.history.events()
            self.assertEqual(len(log), 1)
            self.assertEqual(log[0]["report_id"], 100)
            self.assertEqual(log[0]["outcome"], "ok")
            self.assertNotIn("PRIVATE_EVIDENCE", json.dumps(log))
            self.assertNotIn("Basic PRIVATE", result.model_dump_json())

    def test_real_mcp_report_workflow_and_durable_audit(self):
        async def workflow(directory):
            import httpx
            from mcp import ClientSession
            from mcp.client.streamable_http import streamable_http_client
            service = McpService(AuditHistory(directory), port=0)
            service.start()
            try:
                for _ in range(200):
                    if service.error:
                        self.fail(service.error)
                    if service._server is not None and service._server.started:
                        break
                    await asyncio.sleep(0.025)
                else:
                    self.fail("MCP server did not start.")
                async with httpx.AsyncClient(trust_env=False) as http:
                    async with streamable_http_client(service.url, http_client=http) as (read, write, _):
                        async with ClientSession(read, write) as client:
                            await client.initialize()

                            async def call(name, **kwargs):
                                result = await client.call_tool(
                                    name, {"reason": "Offline integration test", **kwargs},
                                )
                                self.assertFalse(result.isError, result)
                                return result.structuredContent

                            created = await call("create_test_report", pbi_id=42)
                            report_id = created["report_id"]
                            found = await call("find_test_reports", pbi_id=42)
                            self.assertEqual(found["reports"][0]["report_id"], report_id)
                            steps = await call("get_test_steps", report_id=report_id)
                            self.assertEqual(steps["steps"], [])
                            await call("edit_test_steps", report_id=report_id,
                                       expected_revision=steps["revision"], operations=[
                                           {"op": "add", "action": "Open", "expected_result": "Ready"},
                                       ])
                            evidence = await call("get_test_evidence", report_id=report_id)
                            uploaded = await call(
                                "upload_test_report_attachment", report_id=report_id,
                                expected_revision=evidence["revision"],
                                file_name="evidence.png", content_base64="dGVzdA==",
                            )
                            await call(
                                "edit_test_evidence", report_id=report_id,
                                expected_revision=uploaded["revision"], html=uploaded["image_html"],
                            )
                            listed = await call("list_test_report_attachments", report_id=report_id)
                            downloaded = await call(
                                "download_test_report_attachment", report_id=report_id,
                                attachment_id=uploaded["attachment_id"],
                            )
                            self.assertEqual(downloaded["content_base64"], "dGVzdA==")
                            await call("unlink_test_report_attachment", report_id=report_id,
                                       attachment_id=uploaded["attachment_id"],
                                       expected_revision=listed["revision"])
                records = AuditHistory(directory).events(include_history=True)
                self.assertEqual(len(records), 10)
                self.assertTrue(all(record["outcome"] == "ok" for record in records))
                self.assertEqual(records[0]["report_id"], report_id)
                self.assertNotIn("dGVzdA==", json.dumps(records))
            finally:
                await asyncio.to_thread(service.stop)

        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(workflow(directory))


if __name__ == "__main__":
    unittest.main()
