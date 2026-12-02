"""Theme for Feature Manager - a dark anthracite/dark-blue look and a light one.

Call :func:`apply_theme(root)` exactly once, right after creating the Tk root
and BEFORE any widgets are built. It configures two things:

  * the **ttk styles** used by every ``ttk.*`` widget, and
  * the **Tk option database** defaults used by the classic ``tk.*`` widgets
    (``tk.Label``, ``tk.Frame``, ``tk.Button``, ``tk.Entry``, ``tk.Text`` ...),
    which do NOT inherit ttk styles and must be coloured separately.

Which palette is used is a persisted user preference (see
:func:`load_dark_preference` / :func:`save_dark_preference`). The active palette
is exposed as module-level colour names (``theme.BG``, ``theme.FG`` ...) so the
rest of the app can reference them; :func:`apply_theme` swaps them in.
"""

import tkinter as tk
from tkinter import ttk

import ctypes
import json
import os
import sys
import tempfile


# -- Palettes ------------------------------------------------------------- #
# Anthracite (dark charcoal) with dark-blue accents.
DARK = {
    "BG":           "#22272e",  # anthracite - window / frame background
    "BG_PANEL":     "#1b1f25",  # darker - menus, panels, notebook strip
    "BG_RAISED":    "#2c323c",  # raised - buttons, hovered / selected rows
    "BG_INPUT":     "#191d23",  # entry / text / list background
    "ACCENT":       "#3d5a80",  # dark blue - active tab, pressed button
    "ACCENT_HOVER": "#4a6fa5",  # dark blue (lighter) - hover
    "SELECT":       "#2f4562",  # selection highlight (dark blue)
    "FG":           "#dfe3e8",  # primary text
    "FG_MUTED":     "#9aa1ab",  # secondary / hint text
    "BORDER":       "#3a414c",  # separators, entry borders
    "LINK":         "#5a9bd8",  # hyperlinks
    "ERROR":        "#e06c6c",  # errors (lightened for a dark background)
    "SUCCESS":      "#5cba5c",  # done / mapped (green)
    "WARNING":      "#e0a23c",  # in-progress / warnings (amber)
    "READY":        "#8fc4f2",  # ready (partial approval done) - light blue
    "COMPLETED":    "#b180f0",  # completed / merged PR - purple
    "TOOLTIP_BG":   "#2c323c",  # tooltip background
    "TOOLTIP_FG":   "#dfe3e8",  # tooltip text
}

# Standard light look (used when the dark preference is off).
LIGHT = {
    "BG":           "#f3f4f6",
    "BG_PANEL":     "#e6e8ec",
    "BG_RAISED":    "#d7dadf",
    "BG_INPUT":     "#ffffff",
    "ACCENT":       "#cfe0f5",  # light blue - hovered menu rows / selection
    "ACCENT_HOVER": "#b9d3f0",
    "SELECT":       "#cfe0f5",
    "FG":           "#1e2226",
    "FG_MUTED":     "#5c636e",
    "BORDER":       "#c2c6cc",
    "LINK":         "#0a6cff",
    "ERROR":        "#c0392b",
    "SUCCESS":      "#1a9e1a",
    "WARNING":      "#d98c00",
    "READY":        "#3d7fbf",  # ready - kept visible on the light background
    "COMPLETED":    "#6b46c1",  # completed / merged PR - purple
    "TOOLTIP_BG":   "#ffffe0",
    "TOOLTIP_FG":   "#1e2226",
}

# Active palette colours, exposed as module attributes. Default to DARK so any
# import-time reference resolves; apply_theme() swaps in the chosen palette.
globals().update(DARK)


# All local-only settings / caches / transient session files live under data/.
_DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
os.makedirs(_DATA_DIR, exist_ok=True)

_PREFS_PATH = os.path.join(_DATA_DIR, "ui_prefs.json")

# Pipeline monitor polling interval (seconds).
PIPELINE_POLL_MIN_SECONDS = 10
PIPELINE_POLL_MAX_SECONDS = 10000
PIPELINE_POLL_DEFAULT_SECONDS = 30


def _load_prefs():
    """Return persisted UI preferences, or {} when the file is unavailable."""
    try:
        with open(_PREFS_PATH, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_prefs(data):
    """Persist UI preferences; write failures are ignored."""
    try:
        with open(_PREFS_PATH, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=4)
    except OSError:
        pass


# Transient snapshot of open pipeline monitors, written just before a
# theme-change relaunch and consumed (then deleted) on the next startup.
_MONITOR_SESSION_PATH = os.path.join(_DATA_DIR, "monitor_session.json")


def save_monitor_session(sessions):
    """Persist open pipeline-monitor snapshots so a relaunch can restore them."""
    try:
        with open(_MONITOR_SESSION_PATH, "w", encoding="utf-8") as handle:
            json.dump(list(sessions), handle)
    except (OSError, TypeError):
        pass


def pop_monitor_session():
    """Return the saved monitor snapshots (list) and delete the file; [] if none."""
    try:
        with open(_MONITOR_SESSION_PATH, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        data = []
    try:
        os.remove(_MONITOR_SESSION_PATH)
    except OSError:
        pass
    return data if isinstance(data, list) else []


# Transient snapshot of open "View deployment status" windows, written just
# before a relaunch and consumed (then deleted) on the next startup, mirroring
# the pipeline-monitor session above.
_DEPLOYMENT_STATUS_SESSION_PATH = os.path.join(
    _DATA_DIR, "deployment_status_session.json"
)


def save_deployment_status_session(sessions):
    """Persist open deployment-status window snapshots for a relaunch."""
    try:
        with open(_DEPLOYMENT_STATUS_SESSION_PATH, "w", encoding="utf-8") as handle:
            json.dump(list(sessions), handle)
    except (OSError, TypeError):
        pass


def pop_deployment_status_session():
    """Return the saved deployment-status snapshots and delete the file; [] if none."""
    try:
        with open(_DEPLOYMENT_STATUS_SESSION_PATH, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        data = []
    try:
        os.remove(_DEPLOYMENT_STATUS_SESSION_PATH)
    except OSError:
        pass
    return data if isinstance(data, list) else []


_PR_STATUS_SESSION_PATH = os.path.join(_DATA_DIR, "pr_status_session.json")


def save_pr_status_session(sessions):
    """Persist open PR-status window snapshots for a relaunch."""
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=os.path.dirname(_PR_STATUS_SESSION_PATH),
            delete=False,
        ) as handle:
            temporary_path = handle.name
            json.dump(list(sessions), handle)
        os.replace(temporary_path, _PR_STATUS_SESSION_PATH)
        return True
    except (OSError, TypeError):
        return False
    finally:
        if temporary_path:
            try:
                os.remove(temporary_path)
            except OSError:
                pass


def load_pr_status_session():
    """Read PR snapshots without consuming windows that have not reopened yet."""
    try:
        with open(_PR_STATUS_SESSION_PATH, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        data = []
    return data if isinstance(data, list) else []


def pop_pr_status_session():
    """Return the saved PR-status snapshots and delete the file; [] if none."""
    data = load_pr_status_session()
    try:
        os.remove(_PR_STATUS_SESSION_PATH)
    except OSError:
        pass
    return data if isinstance(data, list) else []


# Transient flag marking that the pipeline history window was open at relaunch,
# so it can be reopened on the next startup (deleted once consumed).
_HISTORY_FLAG_PATH = os.path.join(_DATA_DIR, "history_window.flag")


def save_history_window_open(is_open, geometry=""):
    """Record whether the pipeline history window is open (and its geometry)."""
    try:
        if is_open:
            with open(_HISTORY_FLAG_PATH, "w", encoding="utf-8") as handle:
                handle.write(geometry or "")
        elif os.path.exists(_HISTORY_FLAG_PATH):
            os.remove(_HISTORY_FLAG_PATH)
    except OSError:
        pass


def pop_history_window_open():
    """Return the history window geometry ("" if none) if it was open, else None.

    Deletes the flag file once consumed.
    """
    if not os.path.exists(_HISTORY_FLAG_PATH):
        return None
    geometry = ""
    try:
        with open(_HISTORY_FLAG_PATH, "r", encoding="utf-8") as handle:
            geometry = handle.read().strip()
    except OSError:
        geometry = ""
    try:
        os.remove(_HISTORY_FLAG_PATH)
    except OSError:
        pass
    return geometry


_MCP_FLAG_PATH = os.path.join(_DATA_DIR, "mcp_window.flag")


def save_mcp_window_open(is_open, geometry=""):
    """Save MCP reopen state; report write failures to the restart caller."""
    if is_open:
        with open(_MCP_FLAG_PATH, "w", encoding="utf-8") as handle:
            handle.write(geometry)
    else:
        try:
            os.remove(_MCP_FLAG_PATH)
        except FileNotFoundError:
            pass


def pop_mcp_window_open():
    """Consume the MCP geometry saved for an app or theme restart."""
    try:
        with open(_MCP_FLAG_PATH, "r", encoding="utf-8") as handle:
            geometry = handle.read().strip()
    except FileNotFoundError:
        return None
    os.remove(_MCP_FLAG_PATH)
    return geometry


# Transient snapshot of the main window geometry ("WxH+X+Y"), written just
# before a relaunch and consumed (then deleted) on the next startup so the
# restarted app reappears at the same position/size instead of a random spot.
_RESTART_GEOMETRY_PATH = os.path.join(_DATA_DIR, "restart_geometry.json")


def save_restart_geometry(geometry):
    """Persist the main window geometry so a relaunch restores its position."""
    try:
        with open(_RESTART_GEOMETRY_PATH, "w", encoding="utf-8") as handle:
            json.dump({"geometry": geometry}, handle)
    except (OSError, TypeError):
        pass


def pop_restart_geometry():
    """Return the saved main-window geometry and delete the file; None if absent."""
    try:
        with open(_RESTART_GEOMETRY_PATH, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        data = None
    try:
        os.remove(_RESTART_GEOMETRY_PATH)
    except OSError:
        pass
    if isinstance(data, dict):
        geometry = data.get("geometry")
        return geometry if isinstance(geometry, str) else None
    return None


def load_dark_preference():
    """Return the persisted "use dark theme" preference (defaults to True)."""
    return bool(_load_prefs().get("dark_theme", True))


def save_dark_preference(dark):
    """Persist the "use dark theme" preference to the local prefs file."""
    data = _load_prefs()
    data["dark_theme"] = bool(dark)
    _save_prefs(data)


def load_deployment_status_geometry():
    """Return the persisted deployment-status window geometry, or "" if none."""
    geometry = _load_prefs().get("deployment_status_geometry")
    return geometry if isinstance(geometry, str) else ""


def save_deployment_status_geometry(geometry):
    """Persist the deployment-status window geometry across app restarts."""
    data = _load_prefs()
    data["deployment_status_geometry"] = geometry or ""
    _save_prefs(data)


def load_pr_status_geometry():
    """Return the persisted PR-status window geometry, or "" if none."""
    geometry = _load_prefs().get("pr_status_geometry")
    return geometry if isinstance(geometry, str) else ""


def save_pr_status_geometry(geometry):
    """Persist the PR-status window geometry across app restarts."""
    data = _load_prefs()
    data["pr_status_geometry"] = geometry or ""
    _save_prefs(data)


def load_pipeline_poll_seconds():
    """Return pipeline monitor polling interval in seconds.

    Invalid or missing values fall back to the default.
    """
    value = _load_prefs().get("pipeline_poll_seconds", PIPELINE_POLL_DEFAULT_SECONDS)
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return PIPELINE_POLL_DEFAULT_SECONDS
    if seconds < PIPELINE_POLL_MIN_SECONDS or seconds > PIPELINE_POLL_MAX_SECONDS:
        return PIPELINE_POLL_DEFAULT_SECONDS
    return seconds


def save_pipeline_poll_seconds(seconds):
    """Persist pipeline monitor polling interval (clamped to valid bounds)."""
    try:
        value = int(seconds)
    except (TypeError, ValueError):
        value = PIPELINE_POLL_DEFAULT_SECONDS
    value = max(PIPELINE_POLL_MIN_SECONDS, min(PIPELINE_POLL_MAX_SECONDS, value))
    data = _load_prefs()
    data["pipeline_poll_seconds"] = value
    _save_prefs(data)


def load_pipeline_estimates_enabled():
    """Return the "estimate pipeline time left" preference (defaults to False)."""
    return bool(_load_prefs().get("pipeline_estimates_enabled", False))


def save_pipeline_estimates_enabled(enabled):
    """Persist the "estimate pipeline time left" preference."""
    data = _load_prefs()
    data["pipeline_estimates_enabled"] = bool(enabled)
    _save_prefs(data)


def load_pipeline_monitor_compact():
    """Return the default pipeline-monitor view mode (True = compact)."""
    return bool(_load_prefs().get("pipeline_monitor_compact", False))


def save_pipeline_monitor_compact(compact):
    """Persist the default pipeline-monitor view mode (compact vs full)."""
    data = _load_prefs()
    data["pipeline_monitor_compact"] = bool(compact)
    _save_prefs(data)


def load_pipeline_monitor_hide_completed():
    """Return the default "Hide completed" state for new pipeline monitors."""
    return bool(_load_prefs().get("pipeline_monitor_hide_completed", False))


def save_pipeline_monitor_hide_completed(hide_completed):
    """Persist the default "Hide completed" state across app restarts."""
    data = _load_prefs()
    data["pipeline_monitor_hide_completed"] = bool(hide_completed)
    _save_prefs(data)


def load_pipeline_monitor_autoapprove_acceptance():
    """Return the default Auto-approve ACC state for new pipeline monitors."""
    return bool(_load_prefs().get("pipeline_monitor_autoapprove_acceptance", False))


def save_pipeline_monitor_autoapprove_acceptance(enabled):
    """Persist the default Auto-approve ACC state across app restarts."""
    data = _load_prefs()
    data["pipeline_monitor_autoapprove_acceptance"] = bool(enabled)
    _save_prefs(data)


def load_pipeline_monitor_autoapprove_production():
    """Return the default Auto-approve PRD state for new pipeline monitors."""
    return bool(_load_prefs().get("pipeline_monitor_autoapprove_production", False))


def save_pipeline_monitor_autoapprove_production(enabled):
    """Persist the default Auto-approve PRD state across app restarts."""
    data = _load_prefs()
    data["pipeline_monitor_autoapprove_production"] = bool(enabled)
    _save_prefs(data)


def load_copy_links_formatted():
    """Return True when copied messages embed links in text (Teams-friendly)."""
    return bool(_load_prefs().get("copy_links_formatted", False))


def save_copy_links_formatted(formatted):
    """Persist the Teams-friendly (embedded) link format preference."""
    data = _load_prefs()
    data["copy_links_formatted"] = bool(formatted)
    _save_prefs(data)


LIST_NUMBERING_DEFAULT_THRESHOLD = 5


def load_list_numbering():
    """Return (enabled, threshold) for numbering lists in copied messages."""
    data = _load_prefs()
    enabled = bool(data.get("list_numbering_enabled", False))
    try:
        threshold = int(data.get("list_numbering_threshold",
                                 LIST_NUMBERING_DEFAULT_THRESHOLD))
    except (TypeError, ValueError):
        threshold = LIST_NUMBERING_DEFAULT_THRESHOLD
    return enabled, max(0, threshold)


def save_list_numbering(enabled, threshold):
    """Persist the list-numbering toggle and its item threshold (>= 0)."""
    data = _load_prefs()
    data["list_numbering_enabled"] = bool(enabled)
    data["list_numbering_threshold"] = max(0, int(threshold))
    _save_prefs(data)


def apply_theme(root, dark=None):
    """Apply the chosen palette to *root* and every widget created under it.

    *dark* selects the palette; when None the persisted preference is used.
    Returns the resolved boolean so callers know which theme is active.
    """
    if dark is None:
        dark = load_dark_preference()
    globals().update(DARK if dark else LIGHT)

    style = ttk.Style(root)
    root.configure(background=BG)

    if not dark:
        # Native light look: fall back to the platform theme; the standard
        # widget colours are already light, so no heavy overrides are needed.
        for name in ("vista", "winnative", "clam"):
            if name in style.theme_names():
                style.theme_use(name)
                break
        _set_titlebar(root, dark=False)
        return dark

    # "clam" is the most customisable built-in ttk theme on every platform.
    style.theme_use("clam")

    # -- ttk widgets ------------------------------------------------------ #
    style.configure(
        ".",
        background=BG, foreground=FG,
        fieldbackground=BG_INPUT, bordercolor=BORDER,
        lightcolor=BG, darkcolor=BG, troughcolor=BG_PANEL,
        focuscolor=ACCENT, insertcolor=FG, arrowcolor=FG,
    )
    style.configure("TFrame", background=BG)
    style.configure("TLabel", background=BG, foreground=FG)
    style.configure("TLabelframe", background=BG, bordercolor=BORDER)
    style.configure("TLabelframe.Label", background=BG, foreground=FG_MUTED)

    style.configure("TButton", background=BG_RAISED, foreground=FG,
                    bordercolor=BORDER, focuscolor=BG_RAISED, padding=4)
    style.map(
        "TButton",
        background=[("pressed", ACCENT), ("active", ACCENT_HOVER),
                    ("disabled", BG_PANEL)],
        foreground=[("disabled", FG_MUTED)],
        bordercolor=[("focus", ACCENT_HOVER)],
    )

    style.configure("TCheckbutton", background=BG, foreground=FG)
    style.map(
        "TCheckbutton",
        background=[("active", BG)],
        indicatorcolor=[("selected", ACCENT_HOVER), ("!selected", BG_INPUT)],
        foreground=[("disabled", FG_MUTED)],
    )
    style.configure("TRadiobutton", background=BG, foreground=FG)
    style.map(
        "TRadiobutton",
        background=[("active", BG)],
        indicatorcolor=[("selected", ACCENT_HOVER), ("!selected", BG_INPUT)],
    )

    style.configure("TEntry", fieldbackground=BG_INPUT, foreground=FG,
                    bordercolor=BORDER, insertcolor=FG)
    style.map("TEntry", fieldbackground=[("readonly", BG)],
              bordercolor=[("focus", ACCENT_HOVER)])

    style.configure("TCombobox", fieldbackground=BG_INPUT, foreground=FG,
                    background=BG_RAISED, bordercolor=BORDER, arrowcolor=FG)
    style.map("TCombobox",
              fieldbackground=[("readonly", BG_INPUT)],
              foreground=[("disabled", FG_MUTED)])

    style.configure("TNotebook", background=BG, bordercolor=BG,
                    borderwidth=0, lightcolor=BG, darkcolor=BG)
    style.configure("TNotebook.Tab", background=BG_PANEL, foreground=FG_MUTED,
                    padding=(12, 6), bordercolor=BORDER,
                    lightcolor=BG_PANEL, darkcolor=BG_PANEL)
    style.map(
        "TNotebook.Tab",
        background=[("selected", ACCENT), ("active", BG_RAISED)],
        foreground=[("selected", FG)],
        lightcolor=[("selected", ACCENT)],
        bordercolor=[("selected", ACCENT)],
    )

    style.configure("TScrollbar", background=BG_RAISED, troughcolor=BG_PANEL,
                    bordercolor=BORDER, arrowcolor=FG_MUTED)
    style.map("TScrollbar", background=[("active", ACCENT_HOVER)])

    style.configure("TSeparator", background=BORDER)
    style.configure("TProgressbar", background=ACCENT_HOVER,
                    troughcolor=BG_PANEL, bordercolor=BORDER)

    style.configure("Treeview", background=BG_INPUT, fieldbackground=BG_INPUT,
                    foreground=FG, bordercolor=BORDER, borderwidth=1,
                    relief="flat", focuscolor=BG_INPUT)
    style.map(
        "Treeview",
        background=[("selected", SELECT)],
        foreground=[("selected", FG)],
        # Keep the border colour constant so the blue focus ring doesn't appear.
        bordercolor=[("focus", BORDER), ("!focus", BORDER)],
        lightcolor=[("focus", BG_INPUT)],
        darkcolor=[("focus", BG_INPUT)],
    )
    style.configure("Treeview.Heading", background=BG_PANEL, foreground=FG_MUTED)

    # -- classic tk widgets (via the option database) --------------------- #
    # These defaults apply to any tk.* widget that does not pass an explicit
    # colour of its own. Explicit widget options always win over these.
    opts = {
        "*Frame.background": BG,
        "*Toplevel.background": BG,
        "*Label.background": BG,
        "*Label.foreground": FG,
        "*Button.background": BG_RAISED,
        "*Button.foreground": FG,
        "*Button.activeBackground": ACCENT_HOVER,
        "*Button.activeForeground": FG,
        "*Button.highlightBackground": BG,
        "*Button.borderWidth": 1,
        "*Checkbutton.background": BG,
        "*Checkbutton.foreground": FG,
        "*Checkbutton.activeBackground": BG,
        "*Checkbutton.activeForeground": FG,
        "*Checkbutton.selectColor": BG_INPUT,
        "*Radiobutton.background": BG,
        "*Radiobutton.foreground": FG,
        "*Radiobutton.activeBackground": BG,
        "*Radiobutton.activeForeground": FG,
        "*Radiobutton.selectColor": BG_INPUT,
        "*Entry.background": BG_INPUT,
        "*Entry.foreground": FG,
        "*Entry.insertBackground": FG,
        "*Entry.readonlyBackground": BG,
        "*Text.background": BG_INPUT,
        "*Text.foreground": FG,
        "*Text.insertBackground": FG,
        "*Text.selectBackground": SELECT,
        "*Listbox.background": BG_INPUT,
        "*Listbox.foreground": FG,
        "*Listbox.selectBackground": SELECT,
        "*Listbox.selectForeground": FG,
        "*Canvas.background": BG,
        "*Canvas.highlightBackground": BG,
        "*Menu.background": BG_PANEL,
        "*Menu.foreground": FG,
        "*Menu.activeBackground": ACCENT,
        "*Menu.activeForeground": FG,
        "*Menu.selectColor": FG,
        "*Menu.relief": "flat",
        "*Menu.borderWidth": 0,
        "*Menu.activeBorderWidth": 0,
    }
    for pattern, value in opts.items():
        root.option_add(pattern, value)

    _set_titlebar(root, dark=True)
    return dark


def enable_dpi_awareness():
    """Mark the process per-monitor DPI aware (no-op off Windows).

    Must be called before the Tk root is created. Without this, Windows treats
    the process as DPI-unaware and virtualises/scales its windows, which throws
    off screen-coordinate math done by Tk itself - most visibly, a ttk
    Combobox's popdown list can appear far from the combobox (e.g. bottom-left
    of the primary monitor) on a multi-monitor setup with mixed DPI scaling.
    Tries the modern per-monitor-v2 API first, falling back to older ones.
    """
    if not sys.platform.startswith("win"):
        return
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(
            ctypes.c_void_p(-4)  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
        )
        return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def _set_titlebar(window, dark, caption_color=None):
    """Set *window*'s native Windows title bar to dark or light (no-op else).

    Uses the DWM ``USE_IMMERSIVE_DARK_MODE`` window attribute so the OS-drawn
    title bar matches the app (as File Explorer does). Attribute id 20 is the
    modern value; 19 is the pre-20H1 fallback. Silently ignored on failure.
    """
    if not sys.platform.startswith("win"):
        return
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        value = ctypes.c_int(1 if dark else 0)
        for attribute in (20, 19):
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attribute, ctypes.byref(value), ctypes.sizeof(value)
            ) == 0:
                break
        if caption_color is not None:
            color = ctypes.c_uint32(
                int(caption_color[1:3], 16)
                | (int(caption_color[3:5], 16) << 8)
                | (int(caption_color[5:7], 16) << 16)
            )
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, 35, ctypes.byref(color), ctypes.sizeof(color)
            )
        # Nudge the frame so the title bar repaints immediately.
        ctypes.windll.user32.SetWindowPos(
            hwnd, 0, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0020
        )
    except Exception:
        pass


def enable_dark_titlebar(window, dark=None, accent=None):
    """Apply the title-bar theme and an optional muted color accent."""
    if dark is None:
        dark = load_dark_preference()
    colors = {
        "red": "#503436" if dark else "#ead4d3",
        "green": "#2e4739" if dark else "#d4e5d8",
        "yellow": "#4b432c" if dark else "#ece3c8",
        "purple": "#443453" if dark else "#e5d7ef",
    }
    _set_titlebar(window, dark, caption_color=colors.get(accent))


def apply_window_icon(window):
    """Apply the app icon to a Tk window, including small title-bar variants."""
    base = _DATA_DIR
    ico_candidates = [
        os.path.join(base, "icon2.ico"),
        os.path.join(base, "icon.ico"),
    ]
    png_candidates = [
        os.path.join(base, "icon2.png"),
        os.path.join(base, "icon.png"),
    ]

    for ico in ico_candidates:
        if os.path.isfile(ico):
            try:
                window.iconbitmap(ico)
                break
            except tk.TclError:
                pass

    for png in png_candidates:
        if not os.path.isfile(png):
            continue
        try:
            full = tk.PhotoImage(file=png)
            # Generate predictable title-bar icon sizes from the existing asset.
            factor_16 = max(1, int(round(max(full.width(), 1) / 16)))
            factor_32 = max(1, int(round(max(full.width(), 1) / 32)))
            icon16 = full.subsample(factor_16, factor_16)
            icon32 = full.subsample(factor_32, factor_32)
            window.iconphoto(True, icon32, icon16)
            # Keep references alive to prevent Tk image garbage collection.
            window._fm_window_icons = (full, icon32, icon16)
            break
        except tk.TclError:
            continue
