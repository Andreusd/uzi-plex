#!/usr/bin/env python3
"""UziPlex — Plex Stream Monitor & Next-Episode Queue Advancer Daemon.

Monitors Plex Media Server playback in real time (via WebSocket and session polling).
When an episode reaches >=90% completion on ANY device (TV, phone, etc.),
it automatically queues the next 2 episodes in qBittorrent so they are ready to watch.
"""

import asyncio
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import subprocess
import websockets

CONFIG_PATH = os.path.expanduser("~/.config/uziplex/config.json")
LEGACY_CONFIG_PATHS = [
    os.path.expanduser("~/.config/plex-stream-monitor/config.json"),
    os.path.expanduser("~/.config/plex-auto-downloader/config.json"),
]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("uziplex")


def load_config():
    for path in [CONFIG_PATH, *LEGACY_CONFIG_PATHS]:
        if os.path.exists(path):
            try:
                with open(path, "r") as f:
                    return json.load(f)
            except Exception as e:
                logger.error("Failed to read config file %s: %s", path, e)
    return {
        "plex_url": "http://127.0.0.1:32400",
        "plex_token": "",
        "qbittorrent_url": "http://localhost:8080",
        "ahead_count": 2,
        "watched_threshold": 0.90,
    }


class PlexQBittorrentBridge:
    def __init__(self, config):
        self.config = config
        self.plex_url = config.get("plex_url", "http://127.0.0.1:32400").rstrip("/")
        self.plex_token = config.get("plex_token", "")
        self.qb_url = config.get("qbittorrent_url", "http://localhost:8080").rstrip("/")
        self.ahead_count = config.get("ahead_count", 2)
        self.threshold = config.get("watched_threshold", 0.90)

        # Track handled episodes to prevent duplicate triggers: (show, season, ep) -> timestamp
        self.handled_episodes = {}
        self.current_playback = None
        self.last_queued = None

    def clean_old_handled(self):
        now = time.time()
        # Keep entries for 2 hours
        self.handled_episodes = {
            k: v for k, v in self.handled_episodes.items() if now - v < 7200
        }
        # Clear playback if not updated in last 30s
        if self.current_playback and (now - self.current_playback.get("updated_at", 0) > 30):
            self.current_playback = None

    def send_notification(self, title, message):
        """Send notifications via desktop notify-send and optionally Telegram."""
        # 1. Desktop Notification
        if self.config.get("notify_desktop", True):
            icon_path = "qbittorrent"
            for candidate in [
                os.path.expanduser("~/.config/uziplex/plex-icon.png"),
                os.path.expanduser("~/.config/plex-stream-monitor/plex-icon.png"),
                os.path.expanduser("~/.config/plex-auto-downloader/plex-icon.png"),
            ]:
                if os.path.exists(candidate):
                    icon_path = candidate
                    break
            try:
                subprocess.run(
                    ["notify-send", "-a", "UziPlex", "-i", icon_path, title, message],
                    check=False,
                    capture_output=True,
                    timeout=5,
                )
            except Exception as e:
                logger.debug("Desktop notification error: %s", e)

        # 2. Telegram Notification (Optional)
        tg_token = self.config.get("telegram_token")
        tg_chat_id = self.config.get("telegram_chat_id")
        if tg_token and tg_chat_id:
            try:
                tg_url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
                payload = json.dumps({"chat_id": tg_chat_id, "text": f"*{title}*\n{message}", "parse_mode": "Markdown"}).encode("utf-8")
                req = urllib.request.Request(tg_url, data=payload, headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=10) as resp:
                    pass
            except Exception as e:
                logger.debug("Telegram notification error: %s", e)

    def api_get(self, url, headers=None):
        req = urllib.request.Request(url, headers=headers or {})
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def api_post(self, url, data=None, headers=None):
        encoded = urllib.parse.urlencode(data or {}).encode("utf-8")
        req = urllib.request.Request(url, data=encoded, headers=headers or {})
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.read()

    def get_active_sessions(self):
        """Fetch active sessions from Plex."""
        url = f"{self.plex_url}/status/sessions"
        headers = {"X-Plex-Token": self.plex_token, "Accept": "application/json"}
        try:
            data = self.api_get(url, headers=headers)
            container = data.get("MediaContainer", {})
            return container.get("Metadata", [])
        except Exception as e:
            logger.debug("Failed to query sessions: %s", e)
            return []

    def get_metadata(self, rating_key):
        """Fetch item metadata by ratingKey."""
        url = f"{self.plex_url}/library/metadata/{rating_key}"
        headers = {"X-Plex-Token": self.plex_token, "Accept": "application/json"}
        try:
            data = self.api_get(url, headers=headers)
            items = data.get("MediaContainer", {}).get("Metadata", [])
            return items[0] if items else None
        except Exception as e:
            logger.debug("Failed to query metadata for %s: %s", rating_key, e)
            return None

    def trigger_next_episodes(self, show_title, season_num, watched_ep):
        """Find torrent and mark the next upcoming episodes in qBittorrent."""
        logger.info(
            "Watched threshold reached: '%s' S%02dE%02d. Checking qBittorrent for next episodes...",
            show_title,
            season_num,
            watched_ep,
        )

        try:
            # 1. Fetch qBittorrent torrents
            torrents = self.api_get(f"{self.qb_url}/api/v2/torrents/info")
            clean_show = re.sub(r"[^a-zA-Z0-9]+", " ", show_title).strip().lower()
            season_patterns = [
                re.compile(rf"\bs0?{season_num}\b", re.IGNORECASE),
                re.compile(rf"\bseason\s*0?{season_num}\b", re.IGNORECASE),
            ]

            matched_torrents = []
            for t in torrents:
                clean_name = re.sub(r"[^a-zA-Z0-9]+", " ", t.get("name", "")).strip().lower()
                if clean_show in clean_name:
                    matched_torrents.append(t)

            if not matched_torrents:
                logger.warning("No torrent found in qBittorrent matching show '%s'", show_title)
                return

            # Prioritize torrent that explicitly matches this season
            target_torrent = None
            for t in matched_torrents:
                t_name = t.get("name", "")
                if any(p.search(t_name) for p in season_patterns):
                    target_torrent = t
                    break

            if not target_torrent:
                target_torrent = matched_torrents[0]

            thash = target_torrent["hash"]
            logger.info("Matched torrent: '%s' (%s)", target_torrent.get("name"), thash)

            # 2. Fetch files in torrent
            files = self.api_get(f"{self.qb_url}/api/v2/torrents/files?hash={thash}")

            # 3. Look for target episodes (e.g. watched_ep + 1, watched_ep + 2, ...)
            targets_to_queue = []
            already_active_or_done = []
            needed_eps = [watched_ep + i for i in range(1, self.ahead_count + 1)]

            for target_ep in needed_eps:
                pattern = re.compile(
                    rf"s0?{season_num}[._\s-]*[ex]0?{target_ep}\b|\b0?{season_num}x0?{target_ep}\b",
                    re.IGNORECASE,
                )
                found_file = None
                for f in files:
                    fname = f.get("name", "").split("/")[-1]
                    if pattern.search(fname):
                        found_file = f
                        break

                if found_file:
                    pri = found_file.get("priority", 0)
                    prog = found_file.get("progress", 0.0)
                    fname = found_file.get("name", "").split("/")[-1]
                    if pri == 0:
                        targets_to_queue.append(found_file)
                        logger.info(
                            "Next episode S%02dE%02d found (priority: 0): %s",
                            season_num,
                            target_ep,
                            fname,
                        )
                    else:
                        already_active_or_done.append(found_file)
                        logger.info(
                            "Next episode S%02dE%02d already marked/downloaded (priority: %d, progress: %.1f%%): %s",
                            season_num,
                            target_ep,
                            pri,
                            prog * 100,
                            fname,
                        )

            # If no files need queueing:
            if not targets_to_queue:
                if already_active_or_done:
                    logger.info(
                        "All upcoming episodes for S%02d (eps %s) are already marked/downloaded.",
                        season_num,
                        needed_eps,
                    )
                    return
                else:
                    # Target episodes weren't found. Check if torrent uses standard episode naming.
                    has_standard_names = any(
                        re.search(r"s\d+[._\s-]*[ex]\d+|\b\d+x\d+\b", f.get("name", ""), re.IGNORECASE)
                        for f in files
                    )
                    if has_standard_names:
                        logger.info(
                            "Upcoming episodes %s not found in torrent '%s' (season ended or files not present).",
                            needed_eps,
                            target_torrent.get("name"),
                        )
                        return
                    else:
                        # True fallback only for torrents without any recognizable SxxExx naming
                        unmarked = [f for f in files if f.get("priority", 0) == 0 and f.get("progress", 0) < 0.99]
                        targets_to_queue = unmarked[:self.ahead_count]

            if not targets_to_queue:
                logger.info("All upcoming episodes are already downloading or downloaded!")
                return

            # 4. Mark files in qBittorrent
            ids_str = "|".join(str(f["index"]) for f in targets_to_queue)
            self.api_post(
                f"{self.qb_url}/api/v2/torrents/filePrio",
                data={"hash": thash, "id": ids_str, "priority": "1"},
            )

            # Unpause torrent so download starts if it was paused/completed
            for endpoint in ["start", "resume"]:
                try:
                    self.api_post(
                        f"{self.qb_url}/api/v2/torrents/{endpoint}",
                        data={"hashes": thash},
                    )
                    break
                except Exception as e:
                    logger.debug("Failed to call torrents/%s: %s", endpoint, e)

            for f in targets_to_queue:
                logger.info(
                    "--> Queued for download: [%d] %s",
                    f.get("index"),
                    f.get("name", "").split("/")[-1],
                )

            # 5. Send Notification
            ep_names = [f.get("name", "").split("/")[-1] for f in targets_to_queue]
            self.last_queued = f"{show_title} S{season_num:02d} ({len(targets_to_queue)} eps)"
            ep_bullets = "\n".join(f"• {name}" for name in ep_names)
            notif_msg = f"📥 Baixando os próximos episódios:\n{ep_bullets}"
            self.send_notification(f"UziPlex: {show_title}", notif_msg)

        except Exception as e:
            logger.error("Error setting priority in qBittorrent: %s", e)

    def handle_session(self, session):
        """Process a playback session dictionary."""
        if not session:
            return

        mtype = session.get("type")
        if mtype != "episode":
            return

        show = session.get("grandparentTitle")
        try:
            season = int(session.get("parentIndex", 1))
            ep = int(session.get("index", 1))
        except (ValueError, TypeError):
            return

        if not show:
            return

        duration = session.get("duration", 0)
        view_offset = session.get("viewOffset", 0)
        if duration <= 0:
            return

        progress = view_offset / duration
        key = (show.lower(), season, ep)

        # Track active playback for tray indicator
        if progress < 0.99:
            self.current_playback = {
                "show": show,
                "season": season,
                "ep": ep,
                "progress_pct": progress * 100,
                "updated_at": time.time(),
            }

        if progress >= self.threshold:
            if key not in self.handled_episodes:
                self.handled_episodes[key] = time.time()
                self.trigger_next_episodes(show, season, ep)


async def poll_sessions_loop(bridge: PlexQBittorrentBridge):
    """Fallback loop that polls /status/sessions every 8 seconds."""
    logger.info("Started Plex sessions polling loop (8s interval).")
    while True:
        try:
            bridge.clean_old_handled()
            sessions = bridge.get_active_sessions()
            for s in sessions:
                bridge.handle_session(s)
        except Exception as e:
            logger.debug("Polling error: %s", e)
        await asyncio.sleep(8)


async def websocket_loop(bridge: PlexQBittorrentBridge):
    """Real-time WebSocket event listener."""
    ws_url = (
        f"{bridge.plex_url.replace('http://', 'ws://').replace('https://', 'wss://')}"
        f"/:/websockets/notifications?X-Plex-Token={bridge.plex_token}"
    )

    while True:
        try:
            logger.info("Connecting to Plex WebSocket: %s", bridge.plex_url)
            async with websockets.connect(ws_url, ping_interval=20, ping_timeout=20) as ws:
                logger.info("Connected to Plex WebSocket successfully.")
                while True:
                    msg = await ws.recv()
                    try:
                        data = json.loads(msg)
                        container = data.get("NotificationContainer", {})
                        ntype = container.get("type")

                        # Timeline or playing notifications
                        if ntype == "playing":
                            for item in container.get("PlaySessionStateNotification", []):
                                rk = item.get("ratingKey")
                                if rk:
                                    meta = bridge.get_metadata(rk)
                                    if meta:
                                        meta["viewOffset"] = item.get("viewOffset", meta.get("viewOffset", 0))
                                        bridge.handle_session(meta)

                        elif ntype == "timeline":
                            for item in container.get("TimelineEntry", []):
                                rk = item.get("itemID")
                                if rk:
                                    meta = bridge.get_metadata(rk)
                                    if meta:
                                        meta["viewOffset"] = item.get("time", meta.get("viewOffset", 0))
                                        bridge.handle_session(meta)

                    except Exception as e:
                        logger.debug("Error parsing notification: %s", e)

        except (websockets.exceptions.ConnectionClosedError, OSError, asyncio.TimeoutError) as e:
            logger.warning("WebSocket disconnected: %s. Reconnecting in 10s...", e)
            await asyncio.sleep(10)
        except Exception as e:
            logger.error("Unexpected WebSocket error: %s. Retrying in 15s...", e)
            await asyncio.sleep(15)


async def main():
    config = load_config()
    bridge = PlexQBittorrentBridge(config)
    logger.info("Starting UziPlex service (ahead_count=%d)...", bridge.ahead_count)

    # Initialize native Linux desktop system tray icon if enabled
    if config.get("enable_tray", True):
        try:
            from tray import start_tray_in_background
            start_tray_in_background(bridge=bridge)
        except Exception as e:
            logger.warning("Could not initialize system tray indicator: %s", e)

    await asyncio.gather(
        poll_sessions_loop(bridge),
        websocket_loop(bridge),
    )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Stopped by user.")
