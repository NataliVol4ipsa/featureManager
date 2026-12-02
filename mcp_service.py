"""Loopback-only MCP transport; ADO credentials never cross this boundary."""

import asyncio
import json
import logging
import socket
import threading
import time
import uuid
from contextlib import asynccontextmanager

import data_sources
from data_sources.ado.test_reports import ReportError
from mcp_history import Action, AuditHistory, audit_payload
from mcp_tools import InvalidToolInput, execute_tool, tool_definitions


HOST = "127.0.0.1"
PORT = 8765
LOGGER = logging.getLogger(__name__)


class McpService:
    def __init__(self, history=None, port=PORT):
        self.history = history if history is not None else AuditHistory()
        self.port = port
        self.error = ""
        self._server = None
        self._socket = None
        self._thread = None
        self._stopping = threading.Event()

    @property
    def url(self):
        return f"http://{HOST}:{self.port}/mcp"

    @property
    def status(self):
        if self.error:
            return self.error
        if self._server is not None and self._server.started:
            return f"Listening at {self.url} | No token | Caller names are unverified"
        return "MCP server is starting..."

    def _report_error(self, message):
        self.error = message
        LOGGER.error("%s", message)

    def start(self):
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._serve, daemon=True, name="feature-mcp")
        self._thread.start()

    def _application(self):
        from mcp.server.lowlevel import Server
        from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
        from mcp.server.transport_security import TransportSecuritySettings
        from starlette.applications import Starlette
        from starlette.routing import Route

        server = Server("Feature Manager", version="1.0")

        @server.list_tools()
        async def list_tools():
            return tool_definitions()

        @server.call_tool(validate_input=False)
        async def call_tool(name, arguments):
            parameters = server.request_context.session.client_params
            client = parameters.clientInfo if parameters else None
            caller = f"{client.name} {client.version}".strip() if client else "Unknown client"
            return await self._call(name, arguments, caller)

        manager = StreamableHTTPSessionManager(
            app=server, json_response=True,
            max_request_body_size=16 * 1024 * 1024,
            security_settings=TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=[f"{HOST}:{self.port}"],
                allowed_origins=[f"http://{HOST}:{self.port}"],
            ),
        )

        @asynccontextmanager
        async def lifespan(app):
            async with manager.run():
                yield

        class McpEndpoint:
            async def __call__(self, scope, receive, send):
                await manager.handle_request(scope, receive, send)

        return Starlette(
            routes=[Route("/mcp", endpoint=McpEndpoint(),
                          methods=["POST", "DELETE"])],
            lifespan=lifespan,
        )

    @staticmethod
    def _result(payload, failed=False):
        from mcp.types import CallToolResult, TextContent
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=True))],
            structuredContent=payload, isError=failed,
        )

    async def _call(self, name, arguments, caller):
        started = time.perf_counter()
        reason = arguments.get("reason", "")
        base = {
            "request_id": uuid.uuid4().hex,
            "action": name if name in Action else "unknown",
            "caller": caller,
            "reason": reason if isinstance(reason, str) else "",
            "pbi_id": arguments.get("pbi_id"),
            "report_id": arguments.get("report_id"),
            "payload": audit_payload(arguments),
        }
        try:
            self.history.append({
                **base, "outcome": "pending", "response_bytes": None,
                "duration_seconds": None, "error": "",
            })
        except (OSError, ValueError, TypeError) as error:
            self._report_error(f"MCP audit write failed ({type(error).__name__}); request refused.")
            return self._result({"error": self.error}, failed=True)

        error_text = ""
        cancelled = False
        try:
            payload = await asyncio.to_thread(execute_tool, name, arguments)
            if "report_id" in payload:
                base["report_id"] = payload["report_id"]
            result = self._result(payload)
        except ReportError as error:
            error_text = str(error)
            if "report_id" in error.details:
                base["report_id"] = error.details["report_id"]
            LOGGER.warning("%s", error_text)
            result = self._result({"error": error_text, **error.details}, failed=True)
        except data_sources.SourceUnavailableError as error:
            error_text = str(error)
            LOGGER.warning("%s", error_text)
            result = self._result({"error": error_text}, failed=True)
        except InvalidToolInput as error:
            error_text = str(error)
            result = self._result({"error": error_text}, failed=True)
        except asyncio.CancelledError:
            cancelled = True
            error_text = "Request cancelled; the operation may still finish. Inspect the report before retrying."
            result = self._result({"error": error_text}, failed=True)
        except Exception as error:
            # This protocol boundary must not serialize exception text or secrets.
            error_text = f"MCP operation failed unexpectedly ({type(error).__name__})."
            LOGGER.error("%s", error_text)
            result = self._result({"error": error_text}, failed=True)
        try:
            self.history.append({
                **base, "outcome": "fail" if result.isError else "ok",
                "response_bytes": len(result.model_dump_json(
                    by_alias=True, exclude_none=True,
                ).encode("utf-8")),
                "duration_seconds": time.perf_counter() - started,
                "error": error_text,
            })
        except (OSError, ValueError, TypeError) as error:
            self._report_error(f"MCP audit write failed ({type(error).__name__}); completion not saved.")
            result = self._result({"error": self.error}, failed=True)
        if cancelled:
            raise asyncio.CancelledError
        return result

    def _serve(self):
        try:
            import uvicorn
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._socket = sock
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind((HOST, self.port))
            self.port = sock.getsockname()[1]
            app = self._application()
            self._server = uvicorn.Server(uvicorn.Config(
                app, host=HOST, port=self.port, access_log=False,
                log_level="error", log_config=None, timeout_graceful_shutdown=3,
            ))
            if not self._stopping.is_set():
                self._server.run(sockets=[sock])
        except ModuleNotFoundError:
            self._report_error(
                "MCP unavailable: run python -m pip install -r requirements-mcp.txt"
            )
        except OSError as error:
            self._report_error(
                f"MCP could not listen on {HOST}:{self.port} ({type(error).__name__}). "
                "The port may already be in use."
            )
        except (Exception, SystemExit) as error:
            self._report_error(f"MCP server failed ({type(error).__name__}).")
        finally:
            if self._socket is not None:
                self._socket.close()

    def stop(self):
        self._stopping.set()
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=8)
            if self._thread.is_alive():
                raise RuntimeError("MCP server did not stop; close/restart was cancelled.")
