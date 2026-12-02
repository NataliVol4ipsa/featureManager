"""Offline MCP transport, durable auditing and Tk viewer acceptance checks."""

import asyncio
import json
import socket
import tempfile
import threading
import tkinter as tk
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

try:
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from mcp.types import Implementation
except ModuleNotFoundError as error:
    raise unittest.SkipTest("Install requirements-mcp.txt to run MCP tests.") from error

from mcp_history import Action, AuditHistory, audit_payload, filter_events
from mcp_service import McpService
from mcp_window import McpWindow, clipped
import theme


def event(**changes):
    return {
        "request_id": uuid.uuid4().hex, "action": Action.GET_PBI_DETAILS.value,
        "caller": "VS Code 1.0", "reason": "Investigate the feature",
        "pbi_id": 42, "outcome": "pending", "response_bytes": None,
        "duration_seconds": None, "error": "", **changes,
    }


class AuditTests(unittest.TestCase):
    def test_payload_preserves_metadata_but_redacts_bodies_and_credentials(self):
        payload = audit_payload({
            "report_id": 100, "expected_revision": 5, "reason": "Already shown separately",
            "html": "<p>PRIVATE_EVIDENCE</p>", "content_base64": "PRIVATE_BYTES",
            "authorization": "PRIVATE_TOKEN", "mode": "append",
            "operations": [{"op": "update", "step_id": 7, "action": "PRIVATE_STEP",
                            "expected_result": "PRIVATE_RESULT"}],
        })
        self.assertEqual(payload["report_id"], 100)
        self.assertEqual(payload["expected_revision"], 5)
        self.assertEqual(payload["operations"][0]["op"], "update")
        self.assertEqual(payload["operations"][0]["step_id"], 7)
        self.assertEqual(payload["mode"], "append")
        self.assertNotIn("reason", payload)
        self.assertNotIn("PRIVATE", json.dumps(payload))

    def test_permanent_sessions_and_integer_duration_filters(self):
        with tempfile.TemporaryDirectory() as directory:
            first = AuditHistory(directory)
            pending = first.append(event())
            completed = first.append(event(request_id=pending["request_id"],
                                           outcome="ok", duration_seconds=1.99,
                                           response_bytes=123))
            second = AuditHistory(directory)
            second.append(event(caller="Other client", reason="Another request"))
            self.assertEqual(len(second.events()), 1)
            all_events = second.events(include_history=True)
            self.assertEqual(len(first.events()), 1)
            self.assertEqual(completed["event_id"], pending["event_id"])
            self.assertEqual(completed["datetime"], pending["datetime"])
            self.assertEqual(len(all_events), 2)
            self.assertEqual(
                filter_events(all_events, session_id=second.session_id),
                second.events(),
            )
            filters = dict(session_id=second.session_id, time_range="All history",
                           comparison="=", seconds="1")
            self.assertEqual(filter_events(all_events, **filters), [completed])
            self.assertEqual(filter_events(all_events, **{**filters, "comparison": ">"}), [])
            self.assertEqual(filter_events(all_events, **{**filters, "comparison": "<",
                                                         "seconds": "2"}), [completed])
            self.assertIsNone(pending["duration_seconds"])
            self.assertEqual(json.loads(
                (Path(directory) / f"{first.session_id}.json").read_text()
            )["events"], first.events())

    def test_combined_filters_and_invalid_input(self):
        with tempfile.TemporaryDirectory() as directory:
            history = AuditHistory(directory)
            saved = history.append(event(outcome="ok", duration_seconds=2.1))
            now = datetime.now(timezone.utc)
            kwargs = dict(
                session_id=history.session_id, action=Action.GET_PBI_DETAILS.value,
                caller="VS Code 1.0", reason="FEATURE", time_range="Custom",
                start=(now - timedelta(minutes=1)).isoformat(),
                end=(now + timedelta(minutes=1)).isoformat(),
                comparison=">", seconds="1",
            )
            self.assertEqual(filter_events(history.events(), **kwargs), [saved])
            self.assertEqual(filter_events(history.events(), **{**kwargs, "caller": "Other"}), [])
            self.assertEqual(filter_events(history.events(), **{**kwargs, "reason": "absent"}), [])
            self.assertEqual(filter_events(history.events(), **{**kwargs, "action": "other"}), [])
            self.assertEqual(filter_events(history.events(), **{
                **kwargs, "end": (now - timedelta(seconds=1)).isoformat(),
                "start": (now - timedelta(days=1)).isoformat(),
            }), [])
            for change in ({"seconds": "1.5"}, {"seconds": "-1"},
                           {"start": "not a date"}, {"start": "9999-12-31"}):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    filter_events(history.events(), **{**kwargs, **change})

    def test_failed_write_does_not_publish_or_damage_previous_events(self):
        with tempfile.TemporaryDirectory() as directory:
            history = AuditHistory(directory)
            saved = history.append(event())
            with patch("mcp_history.os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    history.append(event(request_id=saved["request_id"], outcome="ok"))
            self.assertEqual(history.events(), [saved])
            self.assertEqual(list(Path(directory).glob("*.tmp")), [])
            reloaded = AuditHistory(directory).events(include_history=True)
            self.assertEqual(reloaded, [saved])

    def test_corrupt_history_is_reported_not_deleted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "old.json"
            path.write_text('{"events": "broken"}')
            with self.assertRaisesRegex(ValueError, "Invalid MCP history"):
                AuditHistory(directory).events(include_history=True)
            self.assertTrue(path.exists())

    def test_legacy_start_completion_pairs_load_as_one_record(self):
        with tempfile.TemporaryDirectory() as directory:
            history = AuditHistory(directory)
            started = history.append(event())
            finished = {
                **started, "event_id": "old-completion",
                "datetime": (datetime.fromisoformat(started["datetime"])
                             + timedelta(seconds=2)).isoformat(),
                "outcome": "ok", "duration_seconds": 2.0, "response_bytes": 100,
            }
            other = {**started, "event_id": "other", "request_id": "different"}
            path = Path(directory) / f"{history.session_id}.json"
            path.write_text(json.dumps({
                "version": 1, "events": [started, other, finished],
            }))
            records = AuditHistory(directory).events(include_history=True)
            self.assertEqual(len(records), 2)
            self.assertEqual(records[0]["event_id"], started["event_id"])
            self.assertEqual(records[0]["datetime"], started["datetime"])
            self.assertEqual(records[0]["updated_at"], finished["datetime"])
            self.assertEqual(records[0]["outcome"], "ok")
            self.assertEqual(records[1], other)

    def test_concurrent_events_are_not_lost(self):
        from concurrent.futures import ThreadPoolExecutor
        with tempfile.TemporaryDirectory() as directory:
            history = AuditHistory(directory)
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(lambda index: history.append(event(reason=str(index))), range(12)))
            self.assertEqual(len(history.events()), 12)
            self.assertEqual(
                AuditHistory(directory).events(include_history=True), history.events(),
            )

    def test_transient_windows_rename_lock_is_retried(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            history = AuditHistory(directory)
            replace = os.replace
            calls = 0

            def transient_lock(source, target):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise PermissionError("Temporary sharing lock")
                return replace(source, target)

            with patch("mcp_history.os.replace", side_effect=transient_lock):
                saved = history.append(event())
            self.assertEqual(history.events(), [saved])
            self.assertEqual(calls, 2)


class LifecycleTests(unittest.TestCase):
    def test_mcp_window_restart_state_is_consumed_once(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "mcp_window.flag")
            with patch.object(theme, "_MCP_FLAG_PATH", path, create=True):
                self.assertIsNone(theme.pop_mcp_window_open())
                theme.save_mcp_window_open(True, "1200x650+90+110")
                self.assertEqual(theme.pop_mcp_window_open(), "1200x650+90+110")
                self.assertIsNone(theme.pop_mcp_window_open())
                theme.save_mcp_window_open(True, "1200x650+90+110")
                theme.save_mcp_window_open(False)
                self.assertIsNone(theme.pop_mcp_window_open())

    def test_occupied_port_is_reported_without_taking_over_listener(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            service = McpService(port=listener.getsockname()[1])
            with self.assertLogs("mcp_service", level="ERROR"):
                service.start()
                service._thread.join(timeout=5)
            self.assertIn("could not listen", service.error)
            service.stop()

    def test_immediate_stop_releases_socket(self):
        service = McpService(port=0)
        service.start()
        service.stop()
        self.assertFalse(service._thread.is_alive())
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", service.port))


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.history = AuditHistory(self.temporary.name)
        self.service = McpService(self.history, port=0)
        self.service.start()
        for _ in range(200):
            if self.service.error:
                self.fail(self.service.error)
            if self.service._server is not None and self.service._server.started:
                break
            await asyncio.sleep(0.025)
        else:
            self.fail("MCP server did not become ready.")

    async def asyncTearDown(self):
        await asyncio.to_thread(self.service.stop)
        self.temporary.cleanup()

    async def test_real_client_discovery_pbi_success_and_failures(self):
        entered = threading.Event()
        release = threading.Event()

        def lookup(item_id):
            entered.set()
            release.wait(timeout=5)
            return True, {"id": item_id, "title": "Feature", "description": "<p>Details</p>",
                          "private_internal_field": "must not be returned"}

        async with httpx.AsyncClient(trust_env=False) as http:
            async with streamable_http_client(self.service.url, http_client=http) as (read, write, _):
                async with ClientSession(
                    read, write, client_info=Implementation(name="VS Code test", version="1.2"),
                ) as client:
                    await client.initialize()
                    tools = await client.list_tools()
                    self.assertEqual({tool.name for tool in tools.tools},
                                     {action.value for action in Action})
                    self.assertEqual(set(tools.tools[0].inputSchema["required"]),
                                     {"pbi_id", "reason"})
                    with patch("pbi.fetch_work_item", side_effect=lookup):
                        call = asyncio.create_task(client.call_tool(
                            "get_pbi_details", {"pbi_id": 42, "reason": "Explain feature"},
                        ))
                        try:
                            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                            self.assertEqual([e["outcome"] for e in self.history.events()], ["pending"])
                        finally:
                            release.set()
                        result = await call
                    self.assertFalse(result.isError)
                    self.assertEqual(result.structuredContent, {
                        "id": 42, "title": "Feature", "description": "<p>Details</p>",
                    })
                    completed = self.history.events()[-1]
                    self.assertEqual(completed["caller"], "VS Code test 1.2")
                    self.assertEqual(completed["payload"], {"pbi_id": 42})
                    self.assertEqual(completed["outcome"], "ok")
                    self.assertGreater(completed["duration_seconds"], 0)
                    self.assertEqual(completed["response_bytes"], len(
                        result.model_dump_json(by_alias=True, exclude_none=True).encode("utf-8")
                    ))
                    with patch("pbi.fetch_work_item") as fetch:
                        for arguments in (
                            {"pbi_id": -1, "reason": "Invalid ID"},
                            {"pbi_id": True, "reason": "Boolean ID"},
                            {"pbi_id": 42, "reason": " "},
                            {"pbi_id": 42},
                            {"pbi_id": 42, "reason": "Test", "url": "https://example.com"},
                        ):
                            invalid = await client.call_tool("get_pbi_details", arguments)
                            self.assertTrue(invalid.isError)
                        fetch.assert_not_called()
                    for failure in ({"return_value": (False, "Authorization: Basic SECRET")},
                                    {"side_effect": ValueError("SECRET CREDENTIAL")}):
                        with patch("pbi.fetch_work_item", **failure):
                            failed = await client.call_tool(
                                "get_pbi_details", {"pbi_id": 42, "reason": "Check failure"},
                            )
                        self.assertTrue(failed.isError)
                        self.assertNotIn("SECRET", failed.model_dump_json())
                    self.assertNotIn("SECRET", json.dumps(self.history.events()))
                    records = self.history.events()
                    self.assertEqual(len(records), 8)
                    self.assertEqual(len({record["request_id"] for record in records}), 8)
                    self.assertTrue(all(record["outcome"] in ("ok", "fail")
                                        for record in records))

    async def test_host_origin_checks_and_no_cors_access(self):
        async with httpx.AsyncClient(trust_env=False) as http:
            for headers, status in (
                ({"Host": "attacker.example"}, 421),
                ({"Origin": "https://attacker.example"}, 403),
                ({"Origin": "null"}, 403),
            ):
                response = await http.post(self.service.url, headers=headers, json={})
                self.assertEqual(response.status_code, status)
                self.assertNotIn("access-control-allow-origin", response.headers)
        self.assertEqual(self.history.events(), [])

    async def test_audit_failure_refuses_provider_call(self):
        with patch.object(self.history, "append", side_effect=OSError("disk full")), \
                patch("pbi.fetch_work_item") as fetch, self.assertLogs("mcp_service", level="ERROR"):
            result = await self.service._call(
                "get_pbi_details", {"pbi_id": 42, "reason": "Test"}, "Client",
            )
        self.assertTrue(result.isError)
        fetch.assert_not_called()


class ViewerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.callback_errors = []
        self.root.report_callback_exception = (
            lambda kind, value, traceback: self.callback_errors.append(value)
        )
        self.root.geometry("800x500")
        theme.apply_theme(self.root)
        self.service = McpService(AuditHistory(self.temporary.name))
        self.window = McpWindow(self.root, self.service)
        self.root.update()

    def tearDown(self):
        self.window._close()
        self.root.destroy()
        self.temporary.cleanup()
        self.assertEqual(self.callback_errors, [])

    def test_mcp_is_a_normal_nonmodal_window(self):
        self.assertEqual(str(self.window.transient()), "")
        self.assertFalse(self.window.attributes("-topmost"))
        self.assertIsNone(self.root.grab_current())
        dialog = tk.Toplevel(self.root)
        dialog.grab_set()
        self.window._close()
        self.assertEqual(self.root.grab_current(), dialog)
        dialog.grab_release()
        dialog.destroy()
        self.window = McpWindow(self.root, self.service)
        self.assertIsNone(self.root.grab_current())

    def test_rows_tooltip_filters_and_history_reopen(self):
        long_reason = "A" * 120
        pending = self.service.history.append(event(reason=long_reason))
        self.window._render()
        self.assertIn("pending", self.window.text.get("1.0", "end"))
        self.service.history.append(event(request_id=pending["request_id"],
                                          reason=long_reason, outcome="ok",
                                          response_bytes=123, duration_seconds=1.99))
        self.window._render()
        content = self.window.text.get("1.0", "end")
        self.assertNotIn("pending", content)
        self.assertIn("ok", content)
        self.assertEqual(content.count("get_pbi_details"), 1)
        self.assertIn("1.990", content)
        self.assertIn("0.12", content)
        self.assertNotIn(long_reason, content)
        self.assertEqual(len(clipped(long_reason)), 80)
        self.assertEqual(self.window._cell_text["cell_0_6"], long_reason)
        self.window.text.see("cell_0_6.first")
        self.root.update()
        x, y, _, _ = self.window.text.bbox("cell_0_6.first")
        self.window._hover(SimpleNamespace(
            x=x + 1, y=y + 1,
            x_root=self.window.text.winfo_rootx() + x + 1,
            y_root=self.window.text.winfo_rooty() + y + 1,
        ))
        self.assertEqual(
            self.window._tooltip._tip.winfo_children()[0].cget("text"), long_reason,
        )
        self.window.comparison.set("=")
        self.window.seconds.set("1")
        self.window._apply_filters()
        self.assertNotIn("pending", self.window.text.get("1.0", "end"))
        self.window._clear()
        self.window._apply_filters()
        self.assertEqual(len(self.service.history.events()), 1)
        self.window._close()
        self.window = McpWindow(self.root, self.service)
        self.assertNotIn("pending", self.window.text.get("1.0", "end"))
        self.assertIn("ok", self.window.text.get("1.0", "end"))
        previous = AuditHistory(self.temporary.name)
        previous.append(event(reason="Historical reason"))
        self.window.time_range.set("All history")
        self.window._apply_filters()
        self.assertIn("Historical reason", self.window.text.get("1.0", "end"))
        self.window._clear()
        self.window._apply_filters()
        self.assertNotIn("Historical reason", self.window.text.get("1.0", "end"))

    def test_scroll_position_retained_and_bottom_resumes_following(self):
        # Seed the session in one write to avoid exercising fsync 100 times.
        with self.service.history._lock:
            now = datetime.now(timezone.utc).isoformat()
            self.service.history._events = [
                {**event(reason=f"Request {index}"), "datetime": now,
                 "session_id": self.service.history.session_id, "event_id": str(index)}
                for index in range(100)
            ]
        self.window._render()
        self.root.update()
        self.assertAlmostEqual(self.window.text.yview()[1], 1, places=3)
        self.window.text.yview_moveto(0.2)
        self.root.update()
        before = self.window.text.index("@0,0")
        self.service.history.append(event(reason="Arrived while scrolled up"))
        self.window._render()
        self.root.update()
        self.assertEqual(self.window.text.index("@0,0"), before)
        self.assertLess(self.window.text.yview()[1], 0.99)
        request = self.service.history.events()[30]
        self.service.history.append({
            **request, "outcome": "ok", "response_bytes": 200, "duration_seconds": 2.5,
        })
        self.window._render()
        self.root.update()
        self.assertEqual(self.window.text.index("@0,0"), before)
        self.assertEqual(self.window._cell_text["cell_30_8"], "0.20")
        self.window.text.yview_moveto(1)
        self.root.update()
        self.service.history.append(event(reason="Arrived at bottom"))
        self.window._render()
        self.root.update()
        self.assertAlmostEqual(self.window.text.yview()[1], 1, places=3)

    def test_error_column_and_response_kb_update_in_place(self):
        long_error = "Failed to fetch report: " + "details " * 20
        pending = self.service.history.append(event(
            reason="Lookup report", payload={"pbi_id": 42, "expected_revision": 10},
        ))
        self.window._render()
        self.assertEqual(self.window.text.get("2.0", "2.end").split(" | ")[-1].strip(), "-")
        self.service.history.append({
            **pending, "outcome": "fail", "error": long_error,
            "response_bytes": 1536, "duration_seconds": 1.5,
        })
        self.service.history.append(event(reason="Empty response", outcome="ok", response_bytes=0))
        self.window._render()
        headers = [value.strip() for value in self.window.text.get("1.0", "1.end").split(" | ")]
        row = [value.strip() for value in self.window.text.get("2.0", "2.end").split(" | ")]
        self.assertEqual(headers, ["Datetime", "Action", "Caller (unverified)", "JSON payload", "Outcome",
                                   "Time (s)", "Reason", "Error message", "Response (KB)"])
        payload = json.dumps(pending["payload"])
        self.assertEqual(row[3], clipped(payload, 20))
        self.assertEqual(self.window._cell_text["cell_0_3"], payload)
        self.assertEqual(row[4:], ["fail", "1.500", "Lookup report", clipped(long_error, 40), "1.50"])
        self.assertEqual(self.window._cell_text["cell_0_7"], long_error)
        self.assertNotIn(long_error, self.window.text.get("1.0", "end"))
        self.assertEqual(self.window.text.get("3.0", "3.end").split(" | ")[-1].strip(), "0.00")
        self.assertEqual(self.service.history.events()[0]["response_bytes"], 1536)


if __name__ == "__main__":
    unittest.main()
