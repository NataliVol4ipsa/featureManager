"""MCP audit viewer: padded text columns, filters and scroll-follow behavior."""

import json
import tkinter as tk
from datetime import datetime
from tkinter import ttk

import theme
from mcp_history import Action, TIME_RANGES, filter_events
from widgets import Tooltip


_COLUMNS = (
    ("Datetime", 23), ("Action", 22), ("Caller (unverified)", 25),
    ("JSON payload", 20), ("Outcome", 9), ("Time (s)", 11), ("Reason", 40),
    ("Error message", 40), ("Response (KB)", 13),
)


def clipped(value, width=80):
    text = " ".join(str(value).split())
    return text if len(text) <= width else text[:width - 3] + "..."


class McpWindow(tk.Toplevel):
    def __init__(self, parent, service):
        super().__init__(parent.winfo_toplevel())
        self.service = service
        self.title("MCP")
        self.geometry("1480x760")
        self.minsize(1000, 450)
        self.configure(background=theme.BG)
        self._revision = -1
        self._previous_events = []
        self._include_history = False
        self._filter_pending = None
        self._poll_id = None
        self._tip_cell = None
        self._cell_text = {}
        self._visible_ids = None
        self._visible_events = []
        self.protocol("WM_DELETE_WINDOW", self._close)
        theme.apply_window_icon(self)
        theme.enable_dark_titlebar(self, accent="purple")

        self._status = ttk.Label(self, padding=(12, 8))
        self._status.pack(fill="x")
        filters = ttk.Frame(self, padding=(12, 0, 12, 8))
        filters.pack(fill="x")
        self.action = tk.StringVar()
        self.caller = tk.StringVar()
        self.time_range = tk.StringVar(value="Current session")
        self.reason = tk.StringVar()
        self.comparison = tk.StringVar(value=">")
        self.seconds = tk.StringVar()
        self.start = tk.StringVar()
        self.end = tk.StringVar()
        fields = (
            ("Action (type to search)", self.action, 23),
            ("Caller", self.caller, 24),
            ("Time range", self.time_range, 17),
            ("Reason contains", self.reason, 23),
        )
        for column, (label, variable, width) in enumerate(fields):
            ttk.Label(filters, text=label).grid(row=0, column=column, sticky="w")
            if variable is self.action:
                widget = ttk.Combobox(
                    filters, textvariable=variable, width=width,
                    values=["", *(action.value for action in Action)],
                )
                self._action_box = widget
                widget.bind("<KeyRelease>", self._search_actions)
            elif variable is self.caller:
                widget = ttk.Combobox(
                    filters, textvariable=variable, width=width, state="readonly",
                )
                self._caller_box = widget
            elif variable is self.time_range:
                widget = ttk.Combobox(
                    filters, textvariable=variable, values=TIME_RANGES,
                    width=width, state="readonly",
                )
            else:
                widget = ttk.Entry(filters, textvariable=variable, width=width)
            widget.grid(row=1, column=column, sticky="w", padx=(0, 10))
        ttk.Label(filters, text="Duration (whole seconds)").grid(
            row=0, column=4, sticky="w",
        )
        duration = ttk.Frame(filters)
        duration.grid(row=1, column=4, sticky="w")
        ttk.Combobox(
            duration, textvariable=self.comparison, values=(">", "<", "="),
            state="readonly", width=3,
        ).pack(side="left")
        ttk.Entry(duration, textvariable=self.seconds, width=7).pack(
            side="left", padx=(4, 10),
        )
        clear = ttk.Button(filters, text="Clear filters", command=self._clear)
        clear.grid(row=1, column=5, sticky="w")
        Tooltip(clear, "Reset all filters to the current session. Never deletes audit history.")
        self._custom = ttk.Frame(self, padding=(12, 0, 12, 6))
        for label, variable in (("From", self.start), ("Through", self.end)):
            ttk.Label(self._custom, text=label).pack(side="left", padx=(0, 6))
            entry = ttk.Entry(self._custom, textvariable=variable, width=23)
            entry.pack(side="left", padx=(0, 12))
            Tooltip(entry, "Local time: YYYY-MM-DD HH:MM:SS. Leave blank for no boundary.")
        self._error = ttk.Label(self, foreground=theme.ERROR, padding=(12, 0))
        self._error.pack(fill="x")

        body = ttk.Frame(self, padding=(12, 6, 12, 12))
        body.pack(fill="both", expand=True)
        self._body = body
        self.text = tk.Text(
            body, wrap="none", font=("Consolas", 10), state="disabled",
            background=theme.BG_INPUT, foreground=theme.FG,
            highlightthickness=0, borderwidth=0, cursor="arrow",
            padx=8, pady=6,
        )
        vertical = ttk.Scrollbar(body, orient="vertical", command=self.text.yview)
        horizontal = ttk.Scrollbar(body, orient="horizontal", command=self.text.xview)
        self.text.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.text.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        body.rowconfigure(0, weight=1)
        body.columnconfigure(0, weight=1)
        self.text.tag_configure("header", foreground=theme.FG_MUTED)
        for tag, color in (("ok", theme.SUCCESS), ("fail", theme.ERROR),
                           ("pending", theme.WARNING)):
            self.text.tag_configure(tag, foreground=color)
        self._tooltip = Tooltip(self.text, "")
        self.text.bind("<Motion>", self._hover)
        self.text.bind("<Leave>", self._hide_tip)
        self.text.bind("<MouseWheel>", self._hide_tip, add="+")
        for variable in (self.action, self.caller, self.time_range, self.reason,
                         self.comparison, self.seconds, self.start, self.end):
            variable.trace_add("write", self._schedule_filter)
        self._render()
        self._poll()

    def _search_actions(self, _event=None):
        query = self.action.get().casefold()
        self._action_box.configure(values=[
            "", *(action.value for action in Action if query in action.value.casefold()),
        ])

    def _schedule_filter(self, *_args):
        if self._filter_pending is not None:
            self.after_cancel(self._filter_pending)
        self._filter_pending = self.after(180, self._apply_filters)

    def _apply_filters(self):
        if self._filter_pending is not None:
            self.after_cancel(self._filter_pending)
        self._filter_pending = None
        include_history = self.time_range.get() != "Current session"
        try:
            if include_history and not self._include_history:
                self._previous_events = [
                    event for event in self.service.history.events(include_history=True)
                    if event["session_id"] != self.service.history.session_id
                ]
            self._include_history = include_history
            self._render()
        except (OSError, ValueError, TypeError, KeyError) as error:
            self._error.configure(text=f"Could not read MCP history: {error}")
        if self.time_range.get() == "Custom":
            self._custom.pack(before=self._error, fill="x")
        else:
            self._custom.pack_forget()

    def _clear(self):
        self.action.set("")
        self.caller.set("")
        self.time_range.set("Current session")
        self.reason.set("")
        self.comparison.set(">")
        self.seconds.set("")
        self.start.set("")
        self.end.set("")
        self._search_actions()

    def _poll(self):
        self._status.configure(
            text=self.service.status,
            foreground=theme.ERROR if self.service.error else theme.FG_MUTED,
        )
        if self._revision != self.service.history.revision:
            self._render()
        self._poll_id = self.after(250, self._poll)

    def _render(self):
        revision = self.service.history.revision
        events = self.service.history.events()
        if self._include_history:
            events = sorted([*self._previous_events, *events],
                            key=lambda event: event["datetime"])
        self._caller_box.configure(values=["", *sorted({e["caller"] for e in events})])
        try:
            visible = filter_events(
                events, session_id=self.service.history.session_id,
                action=self.action.get(), caller=self.caller.get(),
                time_range=self.time_range.get(), reason=self.reason.get(),
                comparison=self.comparison.get(), seconds=self.seconds.get(),
                start=self.start.get(), end=self.end.get(),
            )
        except ValueError as error:
            self._error.configure(text=str(error))
            return
        self._error.configure(text="")
        visible_ids = [event["event_id"] for event in visible]
        append_only = (
            self._visible_ids is not None
            and visible_ids[:len(self._visible_ids)] == self._visible_ids
        )
        offset = len(self._visible_ids) if append_only else 0
        if visible == self._visible_events:
            self._revision = revision
            return
        follow = self.text.yview()[1] >= 0.999
        top = self.text.index("@0,0")
        self.text.configure(state="normal")
        if not append_only:
            self._hide_tip()
            self.text.delete("1.0", "end")
            for tag in self._cell_text:
                self.text.tag_delete(tag)
            self._cell_text.clear()
            self.text.insert("end", " | ".join(
                title.ljust(width) for title, width in _COLUMNS
            ) + "\n", "header")
        for index, event in enumerate(visible):
            replacing = append_only and index < offset
            if replacing and event == self._visible_events[index]:
                continue
            line = index + 2
            if replacing:
                self._hide_tip()
                self.text.delete(f"{line}.0", f"{line}.end")
                for column in range(len(_COLUMNS)):
                    self.text.tag_delete(f"cell_{index}_{column}")
            else:
                self.text.insert("end", "\n")
            duration = event["duration_seconds"]
            values = (
                datetime.fromisoformat(event["datetime"]).astimezone().strftime(
                    "%Y-%m-%d %H:%M:%S.%f"
                )[:-3],
                event["action"], event["caller"],
                "-" if event.get("payload") is None else json.dumps(event["payload"]),
                event["outcome"],
                "-" if duration is None else f"{duration:.3f}",
                event["reason"], event.get("error", ""),
                "-" if event["response_bytes"] is None else f"{event['response_bytes'] / 1024:.2f}",
            )
            for column, (value, (_, width)) in enumerate(zip(values, _COLUMNS)):
                tag = f"cell_{index}_{column}"
                full = str(value)
                if column == 4:
                    full += (
                        f"\nRequest: {event['request_id']}"
                        f"\nPBI ID: {event.get('pbi_id')}"
                        f"\nReport ID: {event.get('report_id')}"
                    )
                    if event.get("error"):
                        full += f"\n{event['error']}"
                self._cell_text[tag] = full
                self.text.insert(f"{line}.end", clipped(value, width).ljust(width),
                                 (tag, event["outcome"]))
                if column < len(values) - 1:
                    self.text.insert(f"{line}.end", " | ")
        self.text.configure(state="disabled")
        self.text.update_idletasks()
        if follow:
            self.text.yview_moveto(1)
        elif not append_only:
            self.text.yview(top)
        self._visible_ids = visible_ids
        self._visible_events = visible
        self._revision = revision

    def _hover(self, event):
        tags = self.text.tag_names(f"@{event.x},{event.y}")
        cell = next((tag for tag in tags if tag in self._cell_text), None)
        if cell == self._tip_cell:
            return
        self._hide_tip()
        self._tip_cell = cell
        if cell is not None and self._cell_text[cell]:
            self._tooltip.text = self._cell_text[cell]
            self._tooltip._show()
            self._tooltip._tip.geometry(f"+{event.x_root + 12}+{event.y_root + 16}")
            self._tooltip._tip.winfo_children()[0].configure(wraplength=700)

    def _hide_tip(self, _event=None):
        self._tooltip._hide()
        self._tooltip.text = ""
        self._tip_cell = None

    def _close(self):
        for callback in (self._poll_id, self._filter_pending):
            if callback is not None:
                self.after_cancel(callback)
        self._hide_tip()
        self.destroy()
