"""Native Linux system tray indicator (StatusNotifierItem + DBusMenu) for Plex Auto-Downloader."""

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
CONFIG_PATH = os.path.expanduser("~/.config/plex-stream-monitor/config.json")
LEGACY_CONFIG_PATH = os.path.expanduser("~/.config/plex-auto-downloader/config.json")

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
            self.icon_name = "plex-tray"
            self.title = "Plex Stream Monitor: Active"
            self.status = "Active"

        @dbus.service.method("org.freedesktop.DBus.Properties", in_signature="ss", out_signature="v")
        def Get(self, interface: str, prop: str):
            if prop == "Category":
                return "ApplicationStatus"
            elif prop == "Id":
                return "plex-stream-monitor"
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
                "Id": "plex-stream-monitor",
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

        def __init__(self, bus: dbus.Bus, object_path: str, app: "PlexTrayApp"):
            super().__init__(bus, object_path)
            self.app = app
            self.revision = 1
            self.callbacks: dict[int, Callable[[], None]] = {}

        @dbus.service.method("com.canonical.dbusmenu", in_signature="iias", out_signature="u(ia{sv}av)")
        def GetLayout(self, parent_id: int, recursion_depth: int, property_names: list):
            items = []
            self.callbacks.clear()
            item_id = 1

            empty_children = dbus.Array([], signature="v")
            empty_props = dbus.Dictionary({}, signature="sv")

            # 1. Header (Title)
            items.append((
                dbus.Int32(item_id),
                dbus.Dictionary({
                    "label": dbus.String("🎬 Plex Auto-Downloader", variant_level=1),
                    "enabled": dbus.Boolean(False, variant_level=1),
                }, signature="sv"),
                empty_children
            ))
            item_id += 1

            # 2. Status details
            is_watching, status_text, session_info, last_queued = self.app.get_activity_status()
            status_bullet = "🟢" if is_watching or self.app.is_online else "🔴"

            items.append((
                dbus.Int32(item_id),
                dbus.Dictionary({
                    "label": dbus.String(f"    {status_bullet} {status_text}", variant_level=1),
                    "enabled": dbus.Boolean(False, variant_level=1),
                }, signature="sv"),
                empty_children
            ))
            item_id += 1

            # Active Playback Info
            if session_info:
                show = session_info.get("show", "Unknown")
                season = session_info.get("season", 1)
                ep = session_info.get("ep", 1)
                prog_pct = session_info.get("progress_pct", 0)
                items.append((
                    dbus.Int32(item_id),
                    dbus.Dictionary({
                        "label": dbus.String(f"    📺 Watching: {show} S{season:02d}E{ep:02d} ({prog_pct:.0f}%)", variant_level=1),
                        "enabled": dbus.Boolean(False, variant_level=1),
                    }, signature="sv"),
                    empty_children
                ))
                item_id += 1

            # Last Queued Episode
            if last_queued:
                items.append((
                    dbus.Int32(item_id),
                    dbus.Dictionary({
                        "label": dbus.String(f"    📥 Queued: {last_queued}", variant_level=1),
                        "enabled": dbus.Boolean(False, variant_level=1),
                    }, signature="sv"),
                    empty_children
                ))
                item_id += 1

            # Config Summary
            cfg_text = f"⚙️ Ahead: {self.app.ahead_count} eps | Threshold: {int(self.app.threshold * 100)}%"
            items.append((
                dbus.Int32(item_id),
                dbus.Dictionary({
                    "label": dbus.String(f"    {cfg_text}", variant_level=1),
                    "enabled": dbus.Boolean(False, variant_level=1),
                }, signature="sv"),
                empty_children
            ))
            item_id += 1

            # Separator
            items.append((
                dbus.Int32(item_id),
                dbus.Dictionary({"type": dbus.String("separator", variant_level=1)}, signature="sv"),
                empty_children
            ))
            item_id += 1

            # 3. Actions: Open Plex in Browser
            open_plex_id = item_id
            self.callbacks[open_plex_id] = self.app.open_plex
            items.append((
                dbus.Int32(item_id),
                dbus.Dictionary({
                    "label": dbus.String("🌐 Open Plex in Browser", variant_level=1),
                    "enabled": dbus.Boolean(True, variant_level=1),
                }, signature="sv"),
                empty_children
            ))
            item_id += 1

            # View Live Logs
            logs_id = item_id
            self.callbacks[logs_id] = open_terminal_logs
            items.append((
                dbus.Int32(item_id),
                dbus.Dictionary({
                    "label": dbus.String("📋 View Live Logs (Terminal)", variant_level=1),
                    "enabled": dbus.Boolean(True, variant_level=1),
                }, signature="sv"),
                empty_children
            ))
            item_id += 1

            # Edit config action
            cfg_id = item_id
            self.callbacks[cfg_id] = open_config_file
            items.append((
                dbus.Int32(item_id),
                dbus.Dictionary({
                    "label": dbus.String("⚙️ Edit Configuration", variant_level=1),
                    "enabled": dbus.Boolean(True, variant_level=1),
                }, signature="sv"),
                empty_children
            ))
            item_id += 1

            # Restart service action
            restart_id = item_id
            self.callbacks[restart_id] = self.app.restart_service
            items.append((
                dbus.Int32(item_id),
                dbus.Dictionary({
                    "label": dbus.String("🔄 Restart Service", variant_level=1),
                    "enabled": dbus.Boolean(True, variant_level=1),
                }, signature="sv"),
                empty_children
            ))
            item_id += 1

            # Stop service action
            stop_id = item_id
            self.callbacks[stop_id] = self.app.stop_service
            items.append((
                dbus.Int32(item_id),
                dbus.Dictionary({
                    "label": dbus.String("⏹️ Stop Service", variant_level=1),
                    "enabled": dbus.Boolean(True, variant_level=1),
                }, signature="sv"),
                empty_children
            ))
            item_id += 1

            root = (dbus.Int32(0), empty_props, dbus.Array(items, signature="(ia{sv}av)"))
            return (dbus.UInt32(self.revision), root)

        @dbus.service.method("com.canonical.dbusmenu", in_signature="aias", out_signature="a(ia{sv})")
        def GetGroupProperties(self, ids: list, property_names: list):
            return []

        @dbus.service.method("com.canonical.dbusmenu", in_signature="is", out_signature="v")
        def GetProperty(self, id: int, name: str):
            return ""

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


    class PlexTrayApp:
        """Controller for the Plex Auto-Downloader system tray indicator."""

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

            self.register_tray()
            self.refresh_state()

            # Poll every 2 seconds for state changes
            GLib.timeout_add_seconds(2, self.periodic_check)

        def register_tray(self):
            for watcher_name in ["org.kde.StatusNotifierWatcher", "org.ayatana.StatusNotifierWatcher"]:
                try:
                    watcher = self.bus.get_object(watcher_name, "/StatusNotifierWatcher")
                    watcher.RegisterStatusNotifierItem("/StatusNotifierItem", dbus_interface=watcher_name)
                    logger.info("Registered Plex Auto-Downloader tray with %s", watcher_name)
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
            is_watching, desc, session_info, _ = self.get_activity_status()
            if is_watching and session_info:
                icon = "plex-tray-active"
                show = session_info.get("show", "Show")
                season = session_info.get("season", 1)
                ep = session_info.get("ep", 1)
                title = f"Plex: {show} S{season:02d}E{ep:02d}"
            else:
                icon = "plex-tray"
                title = "Plex Auto-Downloader: Active"

            self.sni.update_icon(icon, title)
            self.menu.notify_update()

        def periodic_check(self):
            self.refresh_state()
            return True

        def open_plex(self):
            logger.info("Tray clicked: Opening Plex in browser")
            open_plex_browser(self.bridge)

        def restart_service(self):
            logger.info("Tray clicked: Restarting plex-stream-monitor.service")
            subprocess.Popen(["systemctl", "--user", "restart", "plex-stream-monitor.service"])

        def stop_service(self):
            logger.info("Tray clicked: Stopping plex-stream-monitor.service")
            subprocess.Popen(["systemctl", "--user", "stop", "plex-stream-monitor.service"])

        def run(self):
            loop = GLib.MainLoop()
            loop.run()


def get_plex_web_url(bridge=None) -> str:
    """Resolve local Plex Web client URL."""
    base_url = None
    if bridge and getattr(bridge, "plex_url", None):
        base_url = bridge.plex_url

    if not base_url:
        for path in [CONFIG_PATH, LEGACY_CONFIG_PATH]:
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
    cmd = ["journalctl", "--user", "-u", "plex-stream-monitor.service", "-f"]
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
    if os.path.exists(CONFIG_PATH):
        subprocess.Popen(["xdg-open", CONFIG_PATH])
    elif os.path.exists(LEGACY_CONFIG_PATH):
        subprocess.Popen(["xdg-open", LEGACY_CONFIG_PATH])


def start_tray_in_background(bridge=None) -> Optional["PlexTrayApp"]:
    """Initialize and start the Plex system tray icon in a dedicated background thread."""
    if not HAS_DBUS:
        logger.info("System tray disabled (D-Bus/GLib not available).")
        return None

    # Check if graphical session / D-Bus session bus is available
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS") and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        logger.info("No graphical session detected; skipping system tray.")
        return None

    try:
        app = PlexTrayApp(bridge=bridge)
        thread = threading.Thread(target=app.run, name="PlexTrayIndicator", daemon=True)
        thread.start()
        logger.info("Plex Auto-Downloader tray indicator started in background thread.")
        return app
    except Exception as e:
        logger.warning("Could not initialize Plex system tray indicator: %s", e)
        return None


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print("Starting standalone Plex Auto-Downloader tray indicator...")
    tray = PlexTrayApp()
    tray.run()
