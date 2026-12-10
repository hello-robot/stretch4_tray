"""
Background check for Stretch software updates.

Runs `stretch_update --check --json` when the tray starts and every CHECK_INTERVAL_HOURS
after that, and tells the tray when the result changes so it can badge its icon and
relabel the Update menu item.
"""
import json
import logging
import shutil
import subprocess
import threading
import time
from datetime import datetime
from typing import Callable

from PIL import Image, ImageDraw

UPDATE_COMMAND = "stretch_update"
"""The update tool. Its GUI is what the Update menu item opens."""

UPDATE_SCRIPT_KEY = "update"
"""Key of the menu item (in stretch_4_scripts.yaml) that opens the update GUI."""

CHECK_INTERVAL_HOURS = 6
RETRY_AFTER_FAILURE_MINUTES = 15
"""When a check can't tell (e.g. no network at boot), try again sooner than the interval."""
CHECK_TIMEOUT_SECONDS = 10 * 60

GUI_START_WAIT_SECONDS = 60
GUI_POLL_SECONDS = 10

BADGE_COLOR = (255, 138, 0, 255)  # Orange: stands out on the navy icon and on light or dark panels
BADGE_RING_COLOR = (255, 255, 255, 255)


def parse_check_output(returncode: int, stdout: str) -> list[str] | None:
    """
    Read the result of `stretch_update --check --json`.

    The tool exits 0 when up to date, 10 when updates are available and 1 when a check
    failed; its JSON lists every updater's items, each with a `pending` flag.

    Args:
        returncode: Exit status of the check.
        stdout: What the check printed.

    Returns:
        The names of the pending updates (empty when up to date), or None when the
        check could not tell, e.g. because it could not reach the network.
    """
    try:
        results = json.loads(stdout)
    except (json.JSONDecodeError, TypeError):
        results = None

    if not isinstance(results, list):
        return [] if returncode == 0 else None

    pending = []
    all_complete = True
    for updater in results:
        if not isinstance(updater, dict):
            all_complete = False
            continue
        if not updater.get("complete", False):
            all_complete = False
        for item in updater.get("items") or []:
            if isinstance(item, dict) and item.get("pending"):
                pending.append(str(item.get("name") or item.get("key") or "unknown"))

    if pending:
        return pending
    if all_complete and returncode != 1:
        return []
    return None


def add_update_badge(image: Image.Image) -> Image.Image:
    """
    Draw an update dot, ringed in white, in the top-right corner of a tray icon.

    Args:
        image: The icon to badge.

    Returns:
        A badged RGBA copy of the icon.
    """
    image = image.convert("RGBA")
    width, height = image.size
    # Draw at 4x and scale down for smooth edges
    scale = 4
    size = int(min(width, height) * 0.46)
    ring = max(1, size // 9)
    overlay = Image.new("RGBA", (size * scale, size * scale), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    draw.ellipse((0, 0, size * scale - 1, size * scale - 1), fill=BADGE_RING_COLOR)
    inset = ring * scale
    draw.ellipse((inset, inset, size * scale - 1 - inset, size * scale - 1 - inset), fill=BADGE_COLOR)
    overlay = overlay.resize((size, size), Image.LANCZOS)

    badged = image.copy()
    badged.alpha_composite(overlay, (width - size, 0))
    return badged


class UpdateChecker:
    """
    Periodically checks for Stretch updates in a background thread.
    """

    def __init__(self, on_change: Callable[[], None], logger: logging.Logger,
                 notify: Callable[[str], None] | None = None):
        """
        Args:
            on_change: Called (from the checker's thread) when the update status changes.
            logger: Where to log the checks.
            notify: Shows a desktop notification, used when new updates appear.
        """
        self.on_change = on_change
        self.logger = logger
        self.notify = notify

        self.is_available = shutil.which(UPDATE_COMMAND) is not None
        self.pending: list[str] | None = None
        """Pending update names from the last check that could tell, or None if none could yet."""
        self.last_checked: datetime | None = None

        self._notified: set[str] = set()
        self._check_pid: int | None = None
        self._wake = threading.Event()
        self._running = False
        self._thread: threading.Thread | None = None

    @property
    def update_count(self) -> int:
        return len(self.pending) if self.pending else 0

    @property
    def has_updates(self) -> bool:
        return self.update_count > 0

    def menu_label(self, name: str) -> str:
        """
        Label for the Update menu item.

        Args:
            name: The item's name from the scripts config.

        Returns:
            The name, followed by how many updates are available when there are any.
        """
        if self.has_updates:
            return f"{name} ({self.update_count} available)"
        return name

    def tooltip(self, title: str) -> str:
        """Tray tooltip: the title, plus the update count when there are updates."""
        if self.has_updates:
            plural = "s" if self.update_count != 1 else ""
            return f"{title}: {self.update_count} update{plural} available"
        return title

    def start(self):
        """Check now, then every CHECK_INTERVAL_HOURS, until stop() is called."""
        if not self.is_available:
            self.logger.info(f"{UPDATE_COMMAND} not found on PATH: not checking for updates")
            return
        if self._thread is not None:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._running = False
        self._wake.set()

    def check_soon(self):
        """Run a check now instead of waiting for the next scheduled one."""
        self._wake.set()

    def recheck_after_update_gui_closes(self):
        """
        Re-check once the update GUI that was just opened is closed, so the badge clears
        after the user installs the updates.
        """
        if not self._running:
            return
        threading.Thread(target=self._wait_for_update_gui, daemon=True).start()

    def _loop(self):
        while self._running:
            known = self._check()
            delay = CHECK_INTERVAL_HOURS * 3600 if known else RETRY_AFTER_FAILURE_MINUTES * 60
            self._wake.wait(timeout=delay)
            self._wake.clear()

    def _check(self) -> bool:
        """
        Run one check and report a change to the tray.

        Returns:
            True if the check could tell whether updates are available.
        """
        self.logger.info(f"Checking for updates with: {UPDATE_COMMAND} --check --json")
        try:
            process = subprocess.Popen(
                [UPDATE_COMMAND, "--check", "--json"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                text=True,
            )
            self._check_pid = process.pid
            try:
                stdout, stderr = process.communicate(timeout=CHECK_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                self.logger.warning(f"Update check timed out after {CHECK_TIMEOUT_SECONDS} seconds")
                return False
            finally:
                self._check_pid = None
        except OSError as e:
            self.logger.error(f"Could not run {UPDATE_COMMAND}: {e}")
            return False

        pending = parse_check_output(process.returncode, stdout)
        if pending is None:
            self.logger.warning(
                f"Update check could not tell whether updates are available (exit {process.returncode}): "
                f"{(stderr or '').strip()[-500:]}"
            )
            return False

        self.last_checked = datetime.now()
        self.logger.info(
            f"Update check found {len(pending)} pending update(s)"
            + (f": {', '.join(pending)}" if pending else "")
        )

        changed = pending != self.pending
        self.pending = pending
        if changed:
            try:
                self.on_change()
            except Exception as e:
                self.logger.error(f"Error showing the update status: {e}")
        self._notify_new_updates(pending)
        return True

    def _notify_new_updates(self, pending: list[str]):
        """Notify once per session about each update, so a 6-hourly check does not nag."""
        new = set(pending) - self._notified
        self._notified &= set(pending)  # Forget installed ones, so they notify again if they return
        if not new or self.notify is None:
            return
        self._notified |= new
        plural = "s are" if len(pending) != 1 else " is"
        self.notify(f"{len(pending)} Stretch update{plural} available. Open the tray menu and choose Update Stretch to install.")

    def _update_gui_pids(self) -> set[int]:
        """PIDs of running stretch_update processes, other than this checker's own check."""
        try:
            result = subprocess.run(["pgrep", "-x", UPDATE_COMMAND], capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return set()
        pids = {int(p) for p in result.stdout.split() if p.isdigit()}
        pids.discard(self._check_pid)
        return pids

    def _wait_for_update_gui(self):
        deadline = time.monotonic() + GUI_START_WAIT_SECONDS
        while self._running and not self._update_gui_pids():
            if time.monotonic() > deadline:
                self.logger.info("Update GUI did not appear: checking for updates now")
                self.check_soon()
                return
            time.sleep(1)

        self.logger.info("Update GUI is open: will check for updates when it closes")
        while self._running and self._update_gui_pids():
            time.sleep(GUI_POLL_SECONDS)

        self.logger.info("Update GUI closed: checking for updates")
        self.check_soon()
