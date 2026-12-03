"""Durable MCP request records and shared viewer filters."""

import json
import os
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path


class Action(StrEnum):
    GET_PBI_DETAILS = "get_pbi_details"
    CREATE_TEST_REPORT = "create_test_report"
    FIND_TEST_REPORTS = "find_test_reports"
    GET_TEST_STEPS = "get_test_steps"
    EDIT_TEST_STEPS = "edit_test_steps"
    GET_TEST_EVIDENCE = "get_test_evidence"
    EDIT_TEST_EVIDENCE = "edit_test_evidence"
    LIST_TEST_REPORT_ATTACHMENTS = "list_test_report_attachments"
    DOWNLOAD_TEST_REPORT_ATTACHMENT = "download_test_report_attachment"
    UPLOAD_TEST_REPORT_ATTACHMENT = "upload_test_report_attachment"
    UNLINK_TEST_REPORT_ATTACHMENT = "unlink_test_report_attachment"
    DELETE_TEST_REPORT_ATTACHMENT = "delete_test_report_attachment"
    UPLOAD_TEST_REPORT_ATTACHMENTS = "upload_test_report_attachments"
    DOWNLOAD_TEST_REPORT_ATTACHMENTS = "download_test_report_attachments"
    UNLINK_TEST_REPORT_ATTACHMENTS = "unlink_test_report_attachments"
    DELETE_TEST_REPORT_ATTACHMENTS = "delete_test_report_attachments"


HISTORY_DIR = Path(__file__).resolve().parent / "data" / "mcp_history"
TIME_RANGES = ("Current session", "Last hour", "Today", "Last 7 days",
               "All history", "Custom")


def audit_payload(arguments):
    """Keep useful request metadata without persisting bodies or credentials."""
    metadata = {
        "pbi_id", "report_id", "expected_revision", "attachment_id", "mode",
        "source_path", "destination_path", "file_name", "op", "step_id",
        "after_step_id", "inline_only", "response_mode",
    }
    result = {}
    for key, value in arguments.items():
        if key == "reason":
            continue
        if key in ("operations", "attachments") and isinstance(value, list):
            result[key] = [audit_payload(item) if isinstance(item, dict) else "[redacted]"
                           for item in value]
        elif key == "attachment_ids" and isinstance(value, list):
            result[key] = [item if isinstance(item, str) else "[redacted]" for item in value]
        elif key in metadata and isinstance(value, (str, int, float, bool, type(None))):
            result[key] = value
        else:
            result[key] = "[redacted]"
    return result


def _merge_record(previous, update):
    return {
        **previous, **update,
        "event_id": previous["event_id"],
        "session_id": previous["session_id"],
        "datetime": previous["datetime"],
        "updated_at": update.get("updated_at", update["datetime"]),
    }


class AuditHistory:
    def __init__(self, directory=HISTORY_DIR):
        self.directory = Path(directory)
        self.session_id = uuid.uuid4().hex
        self.started_at = datetime.now(timezone.utc).isoformat()
        self._events = []
        self._lock = threading.Lock()
        self.revision = 0

    def append(self, event):
        """Insert or update a request after an atomic, flushed session-file save."""
        with self._lock:
            record = {
                **event,
                "event_id": uuid.uuid4().hex,
                "session_id": self.session_id,
                "datetime": datetime.now(timezone.utc).isoformat(),
            }
            events = list(self._events)
            existing = next((
                index for index, previous in enumerate(events)
                if record.get("request_id")
                and previous.get("request_id") == record["request_id"]
            ), None)
            if existing is None:
                events.append(record)
            else:
                record = _merge_record(events[existing], record)
                events[existing] = record
            self.directory.mkdir(parents=True, exist_ok=True)
            path = self.directory / f"{self.session_id}.json"
            fd, temporary = tempfile.mkstemp(
                prefix=f"{self.session_id}.", suffix=".tmp", dir=self.directory,
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                    json.dump({
                        "version": 1, "session_id": self.session_id,
                        "started_at": self.started_at, "events": events,
                    }, handle, ensure_ascii=True, indent=2)
                    handle.flush()
                    os.fsync(handle.fileno())
                for attempt in range(5):
                    try:
                        os.replace(temporary, path)
                        break
                    except PermissionError:
                        # Windows scanners/readers can briefly hold a rename lock.
                        if attempt == 4:
                            raise
                        time.sleep(0.02 * (attempt + 1))
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
            self._events = events
            self.revision += 1
            return dict(record)

    def events(self, include_history=False):
        with self._lock:
            current = [dict(event) for event in self._events]
        if not include_history:
            return current
        previous = []
        for path in sorted(self.directory.glob("*.json")):
            if path.stem == self.session_id:
                continue
            with path.open(encoding="utf-8") as handle:
                data = json.load(handle)
            if (not isinstance(data, dict) or data.get("version") != 1
                    or not isinstance(data.get("events"), list)):
                raise ValueError(f"Invalid MCP history: {path.name}")
            for event in data["events"]:
                if (not isinstance(event, dict)
                        or not {"event_id", "session_id", "datetime", "action",
                                "caller", "reason", "outcome", "duration_seconds",
                                "response_bytes"} <= event.keys()):
                    raise ValueError(f"Invalid MCP event: {path.name}")
                datetime.fromisoformat(event["datetime"])
            previous.extend(data["events"])
        requests = {}
        for event in [*previous, *current]:
            key = (event["session_id"], event.get("request_id") or event["event_id"])
            if key in requests:
                requests[key] = _merge_record(requests[key], event)
            else:
                requests[key] = event
        return sorted(requests.values(), key=lambda event: event["datetime"])


def filter_events(events, *, session_id, action="", caller="", time_range="Current session",
                  reason="", comparison="", seconds="", start="", end="", now=None):
    now = now or datetime.now().astimezone()
    threshold = None
    if seconds.strip():
        if not seconds.strip().isdigit():
            raise ValueError("Duration must be a non-negative integer number of seconds.")
        threshold = int(seconds)
        if comparison not in (">", "<", "="):
            raise ValueError("Choose >, < or = for the duration filter.")
    lower = upper = None
    if time_range == "Last hour":
        lower = now - timedelta(hours=1)
    elif time_range == "Today":
        lower = now.replace(hour=0, minute=0, second=0, microsecond=0)
    elif time_range == "Last 7 days":
        lower = now - timedelta(days=7)
    elif time_range == "Custom":
        try:
            lower = datetime.fromisoformat(start).astimezone() if start.strip() else None
            upper = datetime.fromisoformat(end).astimezone() if end.strip() else None
        except (ValueError, OSError, OverflowError) as error:
            raise ValueError("Use YYYY-MM-DD HH:MM:SS for custom times (local time).") from error
        if lower is not None and upper is not None and lower > upper:
            raise ValueError("The start time must not be after the end time.")
    result = []
    for event in events:
        if time_range == "Current session" and event["session_id"] != session_id:
            continue
        if action and event["action"] != action:
            continue
        if caller and event["caller"] != caller:
            continue
        if reason.casefold() not in event["reason"].casefold():
            continue
        timestamp = datetime.fromisoformat(event["datetime"])
        if lower is not None and timestamp < lower:
            continue
        if upper is not None and timestamp > upper:
            continue
        if threshold is not None:
            duration = event["duration_seconds"]
            if duration is None:
                continue
            whole_seconds = int(duration)
            if not {">": whole_seconds > threshold, "<": whole_seconds < threshold,
                    "=": whole_seconds == threshold}[comparison]:
                continue
        result.append(event)
    return result
