import logging
import math
import os
import re
import shutil
import subprocess
import socket
import time
from uuid import uuid4
from functools import lru_cache
from threading import Lock

from ppadb.client import Client as AdbClient
from ppadb.connection import Connection
from ppadb.device import Device
from ppadb.protocol import Protocol

from services.disney_profile import is_focused_profile
from services.disney_restart import read_player


logger = logging.getLogger(__name__)


class DeliveryError(RuntimeError):
    """Sanitized command evidence, independent of the legacy error contract."""

    def __init__(self, code, state="failed", connection="unknown"):
        super().__init__(code)
        self.code, self.state, self.connection = code, state, connection


class CommandBudget:
    def __init__(self, seconds, inactivity, clock=time.monotonic):
        if not math.isfinite(seconds) or not 0 < seconds <= 15:
            raise ValueError("Command budget must be positive and at most 15 seconds")
        self.clock = clock
        self.deadline = clock() + seconds
        self.inactivity = inactivity

    def remaining(self):
        remaining = self.deadline - self.clock()
        if remaining <= 0:
            raise TimeoutError("Command budget exhausted")
        return min(remaining, self.inactivity)


class BudgetConnection(Connection):
    """Bound every socket operation, including slow-trickle host and shell reads."""

    def __init__(self, budget):
        super().__init__(host="127.0.0.1", port=5037)
        self.budget = budget

    def connect(self):
        self.socket = socket.create_connection((self.host, self.port), self.budget.remaining())
        return self.socket

    def _recv(self, length):
        self.socket.settimeout(self.budget.remaining())
        return self.socket.recv(length)

    def _exact(self, length):
        if length > 65536:
            raise RuntimeError("ADB output limit exceeded")
        data = bytearray()
        while len(data) < length:
            chunk = self._recv(length - len(data))
            if not chunk:
                raise OSError("ADB connection closed")
            data.extend(chunk)
        return bytes(data)

    def _send(self, data):
        self.socket.settimeout(self.budget.remaining())
        self.socket.sendall(data)

    def send(self, message):
        # The library's implementation logs the complete command at DEBUG level.
        self._send(Protocol.encode_data(message))
        return self._check_status()

    def _check_status(self):
        if self._exact(4) != b"OKAY":
            # ADB FAIL uses a length-prefixed message; never log its raw content.
            length = int(self._exact(4), 16)
            message = self._exact(length).decode("utf-8", errors="replace")
            raise RuntimeError("unauthorized" if "unauthorized" in message.lower() else "ADB rejected command")
        return True

    def receive(self):
        return self._exact(int(self._exact(4), 16)).decode("utf-8", errors="replace")

    def read_all(self):
        data = bytearray()
        while True:
            chunk = self._recv(min(4096, 65537 - len(data)))
            if not chunk:
                self.budget.remaining()
                return bytes(data)
            data.extend(chunk)
            if len(data) > 65536:
                raise RuntimeError("ADB output limit exceeded")


class BudgetAdbClient(AdbClient):
    def __init__(self, budget):
        super().__init__(host="127.0.0.1", port=5037)
        self.budget = budget

    def create_connection(self, timeout=None):
        connection = BudgetConnection(self.budget)
        try:
            connection.connect()
            return connection
        except BaseException:
            connection.close()
            raise


class TimeoutAdbClient(AdbClient):
    """Apply a finite socket timeout to host commands as well as shell calls."""

    def __init__(self, timeout_seconds):
        super().__init__(host="127.0.0.1", port=5037)
        self.timeout_seconds = timeout_seconds

    def create_connection(self, timeout=None):
        return super().create_connection(
            timeout=self.timeout_seconds if timeout is None else timeout
        )


class FireTVService:
    """Own the persistent ADB client, device, and Disney+ launch behavior."""

    VIDEO_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")

    def __init__(
        self, host, port=5555, disney_package="com.disney.disneyplus",
        timeout_seconds=5, profile_name="", restart_enabled=False,
    ):
        self.host = host
        self.port = port
        self.disney_package = disney_package
        if (not isinstance(profile_name, str) or len(profile_name) > 64
                or any(ord(char) < 32 for char in profile_name)):
            raise ValueError("DISNEY_PROFILE_NAME must be at most 64 printable characters")
        self.profile_name = profile_name.strip()
        if not isinstance(restart_enabled, bool):
            raise ValueError("DISNEY_RESTART_ENABLED must be a boolean")
        self.restart_enabled = restart_enabled
        self.timeout_seconds = float(timeout_seconds)
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("ADB_TIMEOUT_SECONDS must be a finite positive number")
        self._adb_client = None
        self._device = None
        self._lock = Lock()

    @staticmethod
    @lru_cache(maxsize=1)
    def find_adb():
        adb_path = shutil.which("adb")
        if adb_path:
            return adb_path

        if os.name == "nt":
            for base in [
                os.environ.get("LOCALAPPDATA", ""),
                os.environ.get("ANDROID_HOME", ""),
                os.environ.get("ANDROID_SDK_ROOT", ""),
            ]:
                if base:
                    candidate = os.path.join(
                        base, "Android", "Sdk", "platform-tools", "adb.exe"
                    )
                    if os.path.isfile(candidate):
                        return candidate
        else:
            for candidate in [
                "/usr/bin/adb",
                "/usr/local/bin/adb",
                "/opt/android-sdk/platform-tools/adb",
            ]:
                if os.path.isfile(candidate):
                    return candidate
        return None

    def _get_adb_client(self):
        if self._adb_client:
            return self._adb_client

        adb_path = self.find_adb()
        if not adb_path:
            return None

        try:
            subprocess.run(
                [adb_path, "start-server"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=self.timeout_seconds,
            )
            self._adb_client = TimeoutAdbClient(self.timeout_seconds)
            return self._adb_client
        except Exception as exc:
            raise RuntimeError(f"Could not start ADB server: {exc}") from exc

    def get_device(self, force_reconnect=False):
        with self._lock:
            if self._device and not force_reconnect:
                return self._device, None

            self._device = None

            client = self._get_adb_client()
            if not client:
                return None, "ADB not found or server failed to start."

            try:
                try:
                    client.remote_connect(self.host, self.port)
                except RuntimeError:
                    pass

                self._device = client.device(f"{self.host}:{self.port}")
                if not self._device:
                    return None, f"Could not connect to {self.host}:{self.port}"
                return self._device, None
            except Exception as exc:
                logger.warning("ADB connection failed (%s)", type(exc).__name__)
                return None, str(exc)

    @staticmethod
    def _raise_failure(error):
        if "unauthorized" in str(error).lower():
            raise PermissionError(
                "Fire TV has not authorized this computer for ADB. "
                "On your Fire TV screen, look for an 'Allow USB debugging?' "
                "(or similar) prompt and select Allow. If you don't see it, "
                "run 'adb kill-server' in a terminal, then try again."
            )
        if isinstance(error, TimeoutError):
            raise RuntimeError("ADB operation timed out. Check the Fire TV connection.") from error
        raise RuntimeError(str(error))

    def _shell(self, device, command):
        # Own the connection so timeouts during transport/read also close the socket.
        with device.create_connection(
            set_transport=False, timeout=self.timeout_seconds
        ) as connection:
            device.transport(connection)
            connection.send(f"shell:{command}")
            return connection.read_all().decode("utf-8")

    def launch_movie(self, video_id):
        if not video_id or not self.VIDEO_ID_PATTERN.fullmatch(video_id):
            raise ValueError("Invalid video ID")

        device, error = self.get_device()
        if not device:
            self._raise_failure(error or "Could not connect to Fire TV")

        logger.info("Legacy launch action=play")
        url = f"https://www.disneyplus.com/play/{video_id}?startTime=0"
        command = (
            "input keyevent 224 && input keyevent 3 && "
            "am start -a android.intent.action.VIEW "
            f'-d "{url}" {self.disney_package}'
        )

        try:
            self._shell(device, command)
            self._select_profile_after_launch()
            return {"retried": False}
        except (RuntimeError, OSError) as exc:
            self._device = None
            if isinstance(exc, TimeoutError) or "unauthorized" in str(exc).lower():
                # A timed-out launch may already have run; do not launch it twice.
                self._raise_failure(exc)
            logger.warning("ADB command failed; reconnecting once (%s)", type(exc).__name__)
            device, reconnect_error = self.get_device(force_reconnect=True)
            if device:
                try:
                    self._shell(device, command)
                    self._select_profile_after_launch()
                    return {"retried": True}
                except Exception as retry_exc:
                    self._device = None
                    self._raise_failure(retry_exc)

            self._raise_failure(reconnect_error or exc)

    def _get_budget_device(self, budget, force_reconnect=False):
        client = BudgetAdbClient(budget)
        if self._adb_client is None:
            adb_path = self.find_adb()
            if not adb_path:
                raise OSError("ADB unavailable")
            subprocess.run([adb_path, "start-server"], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=True, timeout=budget.remaining())
            self._adb_client = TimeoutAdbClient(self.timeout_seconds)
        if self._device is None or force_reconnect:
            client.remote_connect(self.host, self.port)
            device = client.device(f"{self.host}:{self.port}")
            if device is None:
                raise OSError("Device unavailable")
            # Cache only the ordinary client. A per-command deadline must never
            # leak into the next legacy request through the cached device.
            self._device = Device(self._adb_client, f"{self.host}:{self.port}")
        # Do not reuse a legacy client without a deadline.
        return Device(client, f"{self.host}:{self.port}")

    def launch_movie_bounded(self, video_id, budget_seconds=15):
        if not isinstance(video_id, str) or not self.VIDEO_ID_PATTERN.fullmatch(video_id):
            raise ValueError("Invalid video ID")
        budget = CommandBudget(budget_seconds, self.timeout_seconds)
        url = f"https://www.disneyplus.com/play/{video_id}?startTime=0"
        command = ("input keyevent 224 && input keyevent 3 && "
                   "am start -a android.intent.action.VIEW "
                   f'-d "{url}" {self.disney_package}')
        sent = False
        observed = "unknown"
        for attempt in range(2):
            try:
                device = self._get_budget_device(budget, force_reconnect=bool(attempt))
                with device.create_connection(set_transport=False, timeout=budget.remaining()) as connection:
                    device.transport(connection)
                    observed = "connected"
                    # Mark before send: partial send failures are ambiguous too.
                    sent = True
                    connection.send(f"shell:{command}")
                    output = connection.read_all().decode("utf-8", errors="replace")
                    budget.remaining()
                if any(marker in output.casefold() for marker in ("error:", "exception", "unable to resolve intent")):
                    raise DeliveryError("command_rejected", connection=observed)
                self._select_profile_after_launch(budget)
                return {"connection": observed}
            except DeliveryError:
                raise
            except Exception as error:
                self._device = None
                if "unauthorized" in str(error).lower():
                    raise DeliveryError("device_unauthorized", connection="unauthorized") from None
                if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
                    raise DeliveryError("delivery_unknown", "unknown", observed) from None
                if sent:
                    raise DeliveryError("delivery_unknown", "unknown", observed) from None
                if attempt:
                    raise DeliveryError("device_unavailable", connection="disconnected") from None

    def _profile_shell(self, command, budget):
        device = self._get_budget_device(budget)
        with device.create_connection(set_transport=False, timeout=budget.remaining()) as connection:
            device.transport(connection)
            connection.send("shell:" + command)
            output = connection.read_all().decode("utf-8", errors="replace")
            budget.remaining()
            return output

    def _restart_screen(self, budget):
        # Reuse the bounded UI transport, but never reuse a previous capture file.
        path = "/sdcard/zmm-restart-" + uuid4().hex + ".xml"
        xml = self._profile_shell(
            f"uiautomator dump {path} >/dev/null && cat {path}; rm -f {path}", budget)
        return read_player(xml, self.disney_package)

    def _restart_input(self, command, budget):
        # UI reads may be silent for the whole window; key events retain the
        # configured inactivity timeout and the same absolute restart deadline.
        budget.remaining()
        command_budget = CommandBudget(15, self.timeout_seconds, budget.clock)
        command_budget.deadline = budget.deadline
        output = self._profile_shell(command, command_budget)
        if output.strip():
            raise RuntimeError("Restart input was not acknowledged cleanly")

    def restart_movie(self, expected_title):
        """Best-effort post-launch stage, called under PlaybackService admission.

        Each input stage runs once. An uncertain stage stops, including
        after Pause or Select; never send a speculative Play or relaunch.
        """
        if not self.restart_enabled:
            return "disabled"
        if (not isinstance(expected_title, str) or not expected_title.strip()
                or len(expected_title) > 256 or any(ord(c) < 32 for c in expected_title)):
            logger.info("Disney restart action=skipped reason=no_unique_catalog_title")
            return "skipped"
        expected_title = expected_title.strip()
        budget = CommandBudget(15, 15, time.monotonic)
        started = budget.clock()
        stage = "wait_player"

        def finish(action, reason):
            logger.info("Disney restart action=%s reason=%s stage=%s elapsed=%.3fs",
                        action, reason, stage, budget.clock() - started)
            return action

        try:
            # Only the known hidden, playing Disney+ player may receive Up/Up/Pause.
            # Its hidden overlay has no title. Verify the title after revealing it,
            # before selecting Restart. A visible title mismatch stops immediately.
            while True:
                budget.remaining()
                screen = self._restart_screen(budget)
                if screen and screen.title and screen.title != expected_title:
                    return finish("skipped", "title_mismatch")
                if screen and screen.controls_hidden and screen.state == "playing":
                    if budget.deadline - budget.clock() < 8:
                        return finish("skipped", "insufficient_time")
                    stage = "first_up"
                    self._restart_input("input keyevent 19", budget)
                    # Keep the delay local. A remote sleep/command chain could
                    # continue sending later keys after a transport timeout.
                    time.sleep(min(1, budget.remaining()))
                    budget.remaining()
                    stage = "second_up"
                    self._restart_input("input keyevent 19", budget)
                    stage = "pause"
                    self._restart_input("input keyevent 127", budget)
                    break
                if screen and screen.title == expected_title and screen.restart_focused:
                    if screen.state == "playing":
                        stage = "pause"
                        self._restart_input("input keyevent 127", budget)
                    break
                time.sleep(min(0.5, budget.remaining()))

            stage = "verify_restart"
            screen = self._restart_screen(budget)
            if (not screen or screen.title != expected_title or screen.state != "paused"
                    or not screen.restart_focused or screen.position_seconds is None):
                return finish("unconfirmed", "restart_not_recognized")

            stage = "select"
            self._restart_input("input keyevent 23", budget)
            stage = "verify_beginning"
            while True:
                budget.remaining()
                screen = self._restart_screen(budget)
                if not screen or screen.title != expected_title or screen.state != "paused":
                    return finish("unconfirmed", "beginning_not_recognized")
                if screen.position_seconds is not None and screen.position_seconds <= 2:
                    break
                time.sleep(min(0.5, budget.remaining()))
            stage = "play"
            self._restart_input("input keyevent 126", budget)
            return finish("play_sent", "paused_beginning_observed")
        except Exception as error:
            # Log only evidence/stage and exception class; never XML, IDs or titles.
            return finish("unconfirmed", type(error).__name__)

    def _select_profile_after_launch(self, launch_budget=None):
        if not self.profile_name:
            return
        # Keep this best-effort helper outside the launch's retry/error decision:
        # the movie command was already delivered, even if profile inspection fails.
        clock = launch_budget.clock if launch_budget else time.monotonic
        started = clock()
        stage, probes = "wait", 0
        try:
            # A cold UI capture can be silent while Disney+ initializes. Give
            # inspection the remaining absolute launch window, without applying
            # the ordinary ADB inactivity timeout or a shorter eight-second cap.
            budget = CommandBudget(15, 15, clock)
            if launch_budget:
                budget.deadline = min(budget.deadline, launch_budget.deadline)
            # Cold starts can show several loading screens before the picker.
            # Keep probing through the window, rather than spending only three
            # attempts early in startup. Never start a probe after the deadline.
            while clock() < budget.deadline:
                stage = "wait"
                time.sleep(min(0.5, budget.remaining()))
                if clock() >= budget.deadline:
                    break
                budget.remaining()
                # Unique file per probe prevents a delayed/failed dump being mistaken
                # for fresh UI. Cleanup runs on the TV after the dump/cat finishes.
                path = "/sdcard/zmm-profile-" + uuid4().hex + ".xml"
                command = f"uiautomator dump {path} >/dev/null && cat {path}; rm -f {path}"
                stage = "inspect"
                probes += 1
                xml = self._profile_shell(command, budget)
                if is_focused_profile(xml, self.profile_name, self.disney_package):
                    # One fixed Select event, only after a fresh focused-card match.
                    # A lost response is ambiguous; never repeat this press or launch.
                    stage = "select"
                    select_budget = CommandBudget(15, self.timeout_seconds, clock)
                    select_budget.deadline = budget.deadline
                    self._profile_shell("input keyevent 23", select_budget)
                    logger.info("Disney profile action=select_sent probes=%d elapsed=%.3fs",
                                probes, clock() - started)
                    return
            logger.info("Disney profile action=not_detected probes=%d elapsed=%.3fs",
                        probes, clock() - started)
        except Exception as error:
            logger.info("Disney profile action=unconfirmed reason=%s stage=%s probes=%d "
                        "elapsed=%.3fs deadline_exhausted=%s",
                        type(error).__name__, stage, probes, clock() - started,
                        "true" if clock() >= budget.deadline else "false")
