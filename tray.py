"""Native Linux system tray indicator (StatusNotifierItem + DBusMenu) for UziPlex."""

import os
import sys
import json
import logging
import threading
import subprocess
import webbrowser
from pathlib import Path
from typing import Optional, Callable

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent
ICONS_DIR = str(PROJECT_ROOT / "icons")
CONFIG_PATH = os.path.expanduser("~/.config/uziplex/config.json")
LEGACY_CONFIG_PATHS = [
    os.path.expanduser("~/.config/plex-stream-monitor/config.json"),
    os.path.expanduser("~/.config/plex-auto-downloader/config.json"),
]

# Ensure D-Bus and GLib are available
HAS_DBUS = False
try:
    import dbus
    import dbus.service
    import dbus.mainloop.glib
    from gi.repository import GLib
    HAS_DBUS = True
except ImportError as e:
    logger.warning("D-Bus or GLib not available: %s. System tray will be disabled.", e)


if HAS_DBUS:
    class StatusNotifierItem(dbus.service.Object):
        """Implements org.kde.StatusNotifierItem D-Bus interface."""

        def __init__(self, bus: dbus.Bus, object_path: str, menu_path: str):
            super().__init__(bus, object_path)
            self.menu_path = menu_path
            self.icon_name = "uziplex"
            self.title = "UziPlex: Active"
            self.status = "Active"

        @dbus.service.method("org.freedesktop.DBus.Properties", in_signature="ss", out_signature="v")
        def Get(self, interface: str, prop: str):
            if prop == "Category":
                return "ApplicationStatus"
            elif prop == "Id":
                return "uziplex"
            elif prop == "Title":
                return self.title
            elif prop == "Status":
                return self.status
            elif prop == "IconName":
                return self.icon_name
            elif prop == "IconThemePath":
                return ICONS_DIR
            elif prop == "Menu":
                return dbus.ObjectPath(self.menu_path)
            elif prop == "ItemIsMenu":
                return False
            return ""

        @dbus.service.method("org.freedesktop.DBus.Properties", in_signature="s", out_signature="a{sv}")
        def GetAll(self, interface: str):
            return {
                "Category": "ApplicationStatus",
                "Id": "uziplex",
                "Title": self.title,
                "Status": self.status,
                "IconName": self.icon_name,
                "IconThemePath": ICONS_DIR,
                "Menu": dbus.ObjectPath(self.menu_path),
                "ItemIsMenu": False,
            }

        @dbus.service.signal("org.kde.StatusNotifierItem")
        def NewIcon(self):
            pass

        @dbus.service.signal("org.kde.StatusNotifierItem")
        def NewStatus(self, status: str):
            pass

        @dbus.service.signal("org.kde.StatusNotifierItem")
        def NewTitle(self):
            pass

        @dbus.service.method("org.kde.StatusNotifierItem", in_signature="ii", out_signature="")
        def Activate(self, x: int = 0, y: int = 0):
            # Left click: open live journalctl logs in terminal
            open_terminal_logs()

        @dbus.service.method("org.kde.StatusNotifierItem", in_signature="ii", out_signature="")
        def SecondaryActivate(self, x: int = 0, y: int = 0):
            pass

        @dbus.service.method("org.kde.StatusNotifierItem", in_signature="is", out_signature="")
        def Scroll(self, delta: int, orientation: str):
            pass

        def update_icon(self, icon_name: str, title: str):
            changed = False
            if self.icon_name != icon_name:
                self.icon_name = icon_name
                self.NewIcon()
                changed = True
            if self.title != title:
                self.title = title
                self.NewTitle()
                changed = True
            return changed


    class DBusMenu(dbus.service.Object):
        """Implements com.canonical.dbusmenu D-Bus interface for top-panel dropdown."""

        # Stable item IDs so optional items (Watching / Queued) never shift IDs
        # or cause desktop shells to reuse a separator ID for an action button.
        ID_HEADER = 1
        ID_STATUS = 2
        ID_WATCHING = 3
        ID_QUEUED = 4
        ID_CONFIG = 5
        ID_SEPARATOR = 6
        ID_OPEN_PLEX = 7
        ID_VIEW_LOGS = 8
        ID_EDIT_CONFIG = 9
        ID_RESTART = 10
        ID_STOP = 11

        def __init__(self, bus: dbus.Bus, object_path: str, app: "UziPlexTrayApp"):
            super().__init__(bus, object_path)
            self.app = app
            self.revision = 1
            self.callbacks: dict[int, Callable[[], None]] = {
                self.ID_OPEN_PLEX: self.app.open_plex,
                self.ID_VIEW_LOGS: open_terminal_logs,
                self.ID_EDIT_CONFIG: open_config_file,
                self.ID_RESTART: self.app.restart_service,
                self.ID_STOP: self.app.stop_service,
            }

        def _make_item_props(self, label: str, enabled: bool) -> dbus.Dictionary:
            return dbus.Dictionary({
                "type": dbus.String("standard", variant_level=1),
                "label": dbus.String(label, variant_level=1),
                "enabled": dbus.Boolean(enabled, variant_level=1),
                "visible": dbus.Boolean(True, variant_level=1),
            }, signature="sv")

        def _make_separator_props(self) -> dbus.Dictionary:
            return dbus.Dictionary({
                "type": dbus.String("separator", variant_level=1),
                "label": dbus.String("", variant_level=1),
                "visible": dbus.Boolean(True, variant_level=1),
            }, signature="sv")

        def _build_menu_items(self) -> list[tuple[int, dbus.Dictionary]]:
            items: list[tuple[int, dbus.Dictionary]] = []

            # 1. Header (Title)
            items.append((
                self.ID_HEADER,
                self._make_item_props("🎬 UziPlex - Plex Monitoring", enabled=False),
            ))

            # 2. Status details
            is_watching, status_text, session_info, last_queued = self.app.get_activity_status()
            status_bullet = "🟢" if is_watching or self.app.is_online else "🔴"

            items.append((
                self.ID_STATUS,
                self._make_item_props(f"    {status_bullet} {status_text}", enabled=False),
            ))

            # Active Playback Info (optional, dedicated ID)
            if session_info:
                show = session_info.get("show", "Unknown")
                season = session_info.get("season", 1)
                ep = session_info.get("ep", 1)
                prog_pct = session_info.get("progress_pct", 0)
                items.append((
                    self.ID_WATCHING,
                    self._make_item_props(
                        f"    📺 Watching: {show} S{season:02d}E{ep:02d} ({prog_pct:.0f}%)",
                        enabled=False,
                    ),
                ))

            # Last Queued Episode (optional, dedicated ID)
            if last_queued:
                items.append((
                    self.ID_QUEUED,
                    self._make_item_props(f"    📥 Queued: {last_queued}", enabled=False),
                ))

            # Config Summary
            cfg_text = f"⚙️ Ahead: {self.app.ahead_count} eps | Threshold: {int(self.app.threshold * 100)}%"
            items.append((
                self.ID_CONFIG,
                self._make_item_props(f"    {cfg_text}", enabled=False),
            ))

            # Separator
            items.append((
                self.ID_SEPARATOR,
                self._make_separator_props(),
            ))

            # 3. Actions
            items.append((
                self.ID_OPEN_PLEX,
                self._make_item_props("🌐 Open Plex in Browser", enabled=True),
            ))
            items.append((
                self.ID_VIEW_LOGS,
                self._make_item_props("📋 View Live Logs (Terminal)", enabled=True),
            ))
            items.append((
                self.ID_EDIT_CONFIG,
                self._make_item_props("⚙️ Edit Configuration", enabled=True),
            ))
            items.append((
                self.ID_RESTART,
                self._make_item_props("🔄 Restart Service", enabled=True),
            ))
            items.append((
                self.ID_STOP,
                self._make_item_props("⏹️ Stop Service", enabled=True),
            ))

            return items

        @dbus.service.method("com.canonical.dbusmenu", in_signature="iias", out_signature="u(ia{sv}av)")
        def GetLayout(self, parent_id: int, recursion_depth: int, property_names: list):
            empty_children = dbus.Array([], signature="v")
            menu_items = self._build_menu_items()

            if int(parent_id) != 0:
                items_by_id = dict(menu_items)
                props = items_by_id.get(int(parent_id), dbus.Dictionary({}, signature="sv"))
                return (dbus.UInt32(self.revision), (dbus.Int32(parent_id), props, empty_children))

            children = [
                (dbus.Int32(item_id), props, empty_children)
                for item_id, props in menu_items
            ]
            root_props = dbus.Dictionary({
                "children-display": dbus.String("submenu", variant_level=1),
            }, signature="sv")
            root = (dbus.Int32(0), root_props, dbus.Array(children, signature="(ia{sv}av)"))
            return (dbus.UInt32(self.revision), root)

        @dbus.service.method("com.canonical.dbusmenu", in_signature="aias", out_signature="a(ia{sv})")
        def GetGroupProperties(self, ids: list, property_names: list):
            items_by_id = dict(self._build_menu_items())
            wanted_props = set(str(p) for p in property_names) if property_names else None
            result = []
            for raw_id in ids:
                item_id = int(raw_id)
                props = items_by_id.get(item_id)
                if props is None:
                    continue
                if wanted_props is not None:
                    filtered = dbus.Dictionary(
                        {k: v for k, v in props.items() if str(k) in wanted_props},
                        signature="sv",
                    )
                else:
                    filtered = props
                result.append((dbus.Int32(item_id), filtered))
            return dbus.Array(result, signature="(ia{sv})")

        @dbus.service.method("com.canonical.dbusmenu", in_signature="is", out_signature="v")
        def GetProperty(self, id: int, name: str):
            items_by_id = dict(self._build_menu_items())
            props = items_by_id.get(int(id))
            if props and str(name) in props:
                return props[str(name)]
            return dbus.String("")

        @dbus.service.method("com.canonical.dbusmenu", in_signature="i", out_signature="b")
        def AboutToShow(self, id: int):
            return dbus.Boolean(False)

        @dbus.service.method("com.canonical.dbusmenu", in_signature="isvu", out_signature="")
        def Event(self, id: int, event_id: str, data: str, timestamp: int):
            if event_id == "clicked":
                cb = self.callbacks.get(int(id))
                if cb:
                    cb()

        @dbus.service.signal("com.canonical.dbusmenu", signature="ui")
        def LayoutUpdated(self, revision: int, parent: int):
            pass

        def notify_update(self):
            self.revision += 1
            self.LayoutUpdated(self.revision, 0)


    class UziPlexTrayApp:
        """Controller for the UziPlex system tray indicator."""

        def __init__(self, bridge=None):
            self.bridge = bridge
            dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
            self.bus = dbus.SessionBus()

            self.menu = DBusMenu(self.bus, "/MenuBar", self)
            self.sni = StatusNotifierItem(self.bus, "/StatusNotifierItem", "/MenuBar")

            pid = os.getpid()
            self.bus_name = dbus.service.BusName(
                f"org.kde.StatusNotifierItem-{pid}-1",
                self.bus,
            )

            self.is_online = True
            self.ahead_count = getattr(bridge, "ahead_count", 2) if bridge else 2
            self.threshold = getattr(bridge, "threshold", 0.90) if bridge else 0.90
            self._last_menu_state = None

            self.register_tray()
            self.refresh_state()

            # Poll every 2 seconds for state changes
            GLib.timeout_add_seconds(2, self.periodic_check)

        def register_tray(self):
            for watcher_name in ["org.kde.StatusNotifierWatcher", "org.ayatana.StatusNotifierWatcher"]:
                try:
                    watcher = self.bus.get_object(watcher_name, "/StatusNotifierWatcher")
                    watcher.RegisterStatusNotifierItem("/StatusNotifierItem", dbus_interface=watcher_name)
                    logger.info("Registered UziPlex tray with %s", watcher_name)
                    return
                except Exception:
                    pass
            logger.debug("StatusNotifierWatcher not present; using standard AppIndicator bus scanning.")

        def get_activity_status(self) -> tuple[bool, str, Optional[dict], Optional[str]]:
            """Return (is_watching, description, active_session_info, last_queued)."""
            if not self.bridge:
                return False, "Active (Standby)", None, None

            active_info = getattr(self.bridge, "current_playback", None)
            last_queued = getattr(self.bridge, "last_queued", None)

            if active_info:
                show = active_info.get("show", "Unknown")
                season = active_info.get("season", 1)
                ep = active_info.get("ep", 1)
                prog_pct = active_info.get("progress_pct", 0)
                return True, f"Monitoring ({prog_pct:.0f}%)", active_info, last_queued

            return False, "Monitoring (Idle)", None, last_queued

        def refresh_state(self):
            is_watching, desc, session_info, last_queued = self.get_activity_status()
            if is_watching and session_info:
                icon = "uziplex-active"
                show = session_info.get("show", "Show")
                season = session_info.get("season", 1)
                ep = session_info.get("ep", 1)
                title = f"UziPlex: {show} S{season:02d}E{ep:02d}"
            else:
                icon = "uziplex"
                title = "UziPlex: Active"

            self.sni.update_icon(icon, title)

            session_key = (
                (
                    session_info.get("show", "Unknown"),
                    session_info.get("season", 1),
                    session_info.get("ep", 1),
                    f"{session_info.get('progress_pct', 0):.0f}",
                )
                if session_info
                else None
            )
            menu_state = (
                is_watching,
                desc,
                session_key,
                last_queued,
                self.is_online,
                self.ahead_count,
                self.threshold,
            )
            if menu_state != self._last_menu_state:
                self._last_menu_state = menu_state
                self.menu.notify_update()

        def periodic_check(self):
            self.refresh_state()
            return True

        def open_plex(self):
            logger.info("Tray clicked: Opening Plex in browser")
            open_plex_browser(self.bridge)

        def restart_service(self):
            logger.info("Tray clicked: Restarting uziplex.service")
            subprocess.Popen(["systemctl", "--user", "restart", "uziplex.service"])

        def stop_service(self):
            logger.info("Tray clicked: Stopping uziplex.service")
            subprocess.Popen(["systemctl", "--user", "stop", "uziplex.service"])

        def run(self):
            loop = GLib.MainLoop()
            loop.run()


def get_plex_web_url(bridge=None) -> str:
    """Resolve local Plex Web client URL."""
    base_url = None
    if bridge and getattr(bridge, "plex_url", None):
        base_url = bridge.plex_url

    if not base_url:
        for path in [CONFIG_PATH, *LEGACY_CONFIG_PATHS]:
            if os.path.exists(path):
                try:
                    with open(path, "r") as f:
                        cfg = json.load(f)
                        if "plex_url" in cfg and cfg["plex_url"]:
                            base_url = cfg["plex_url"]
                            break
                except Exception:
                    pass

    if not base_url:
        base_url = "http://127.0.0.1:32400"

    base_url = base_url.rstrip("/")
    if not base_url.endswith("/web"):
        return f"{base_url}/web"
    return base_url


def open_plex_browser(bridge=None):
    """Open Plex Web (local server) in default browser."""
    url = get_plex_web_url(bridge)
    logger.info("Opening Plex Web in browser: %s", url)
    for cmd in [["xdg-open", url], ["gio", "open", url]]:
        try:
            subprocess.Popen(cmd)
            return
        except Exception:
            pass
    try:
        webbrowser.open(url)
    except Exception as e:
        logger.error("Failed to open browser: %s", e)


def open_terminal_logs():
    """Launch terminal emulator following journalctl logs."""
    cmd = ["journalctl", "--user", "-u", "uziplex.service", "-f"]
    for term in ["ptyxis", "gnome-terminal", "xterm"]:
        if subprocess.run(["which", term], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
            if term == "ptyxis":
                subprocess.Popen([term, "--"] + cmd)
            elif term == "gnome-terminal":
                subprocess.Popen([term, "--"] + cmd)
            else:
                subprocess.Popen([term, "-e", " ".join(cmd)])
            return
    subprocess.Popen(cmd)


def open_config_file():
    """Open config.json in default editor."""
    for path in [CONFIG_PATH, *LEGACY_CONFIG_PATHS]:
        if os.path.exists(path):
            subprocess.Popen(["xdg-open", path])
            return


def start_tray_in_background(bridge=None) -> Optional["UziPlexTrayApp"]:
    """Initialize and start the UziPlex system tray icon in a dedicated background thread."""
    if not HAS_DBUS:
        logger.info("System tray disabled (D-Bus/GLib not available).")
        return None

    # Check if graphical session / D-Bus session bus is available
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS") and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        logger.info("No graphical session detected; skipping system tray.")
        return None

    try:
        app = UziPlexTrayApp(bridge=bridge)
        thread = threading.Thread(target=app.run, name="UziPlexTrayIndicator", daemon=True)
        thread.start()
        logger.info("UziPlex tray indicator started in background thread.")
        return app
    except Exception as e:
        logger.warning("Could not initialize UziPlex system tray indicator: %s", e)
        return None


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print("Starting standalone UziPlex tray indicator...")
    tray = UziPlexTrayApp()
    tray.run()
