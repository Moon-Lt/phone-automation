"""The host ADB boundary. Device mutations, including IME input, all live here."""
from __future__ import annotations

import base64
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cached_property
from http.client import HTTPException
from importlib.resources import as_file, files

from .errors import PhoneError, log, trace_id
from .models import Display, Element, Page, Screen, Selector
from .recovery import (
    TRANSIENT,
    observation_timeout,
    observe,
    open_connection,
    remaining_time,
    transport_budget,
    transport_deadline,
)

IME = "com.github.uiautomator/.AdbKeyboard"
KEYS = {"BACK": 4, "HOME": 3, "RECENTS": 187, "ENTER": 66, "TAB": 61,
        "DELETE": 67, "ESCAPE": 111, "WAKEUP": 224}

_LOCAL_SERVER = ("127.0.0.1", 5037)


def _server_from_env() -> tuple[str, int]:
    """Accept the intersection of adb CLI and adbutils server addresses."""
    server = os.environ.get("ADB_SERVER_SOCKET")
    host = os.environ.get("ANDROID_ADB_SERVER_HOST")
    port = os.environ.get("ANDROID_ADB_SERVER_PORT")
    error = PhoneError("INVALID_ARGUMENT", "Use one unambiguous TCP ADB server host and port.")

    def normalize(name):
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", name):
            raise error
        return "127.0.0.1" if name.lower() == "localhost" else name.lower()

    if server is not None:
        address = re.fullmatch(r"tcp:(?:([^:]+):)?([0-9]{1,5})", server)
        if not address:
            raise error
        name = normalize(address[1] or _LOCAL_SERVER[0])
        if (host is not None and normalize(host) != name) or (port is not None and port != address[2]):
            raise error
        host, port = name, address[2]
    if port is not None and (not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535):
        raise error
    return normalize(host if host is not None else _LOCAL_SERVER[0]), int(port or _LOCAL_SERVER[1])


def _server_of(adb):
    server = getattr(adb, "_server", None)
    return server if isinstance(server, tuple) else _server_from_env()


def adb_cli_env(adb) -> dict[str, str]:
    """Pin CLI children to the same endpoint even after an environment change."""
    host, port = _server_of(adb)
    env = os.environ.copy()
    env.pop("ANDROID_ADB_SERVER_HOST", None)
    env.pop("ANDROID_ADB_SERVER_PORT", None)
    env["ADB_SERVER_SOCKET"] = f"tcp:{host}:{port}"
    return env


def device_key(serial: str, server=None) -> str:
    """Preserve existing local journal keys. A physical serial cannot contain NUL."""
    if not serial or "\0" in serial:
        raise PhoneError("INVALID_ARGUMENT", "Invalid Android serial.")
    host, port = server or _server_from_env()
    return serial if (host, port) == _LOCAL_SERVER else f"tcp:{host}:{port}\0{serial}"


def device_identity(device) -> str:
    key = getattr(device, "identity_key", None)
    return key if isinstance(key, str) else device.serial


@dataclass(frozen=True)
class WindowGuard:
    """Bind an observed main window to a single conditional shell tap.

    Use only on a familiar single-display dump. The full hierarchy, ownership,
    bounds and hit test are still refreshed by the host immediately beforehand.
    """
    display: Display
    signature: str

    @classmethod
    def parse(cls, display, dump):
        if (display.user_id is None or not display.package or not display.focused_window or not display.activity
                or not display.focused_window.startswith(display.package + "/")
                or os.environ.get("ADB_SERVER_SOCKET") or os.environ.get("PHONE_AUTOMATION_SHELL_TRANSPORT") == "cli"):
            return None
        keys = ("mDisplayId=", " cur=", "mCurrentFocus=", "mFocusedApp=")
        lines = [line for line in dump.splitlines() if any(k in line for k in keys)]
        if len(lines) != 4 or any(sum(line.count(k) for line in lines) != 1 for k in keys):
            return None
        signature = "\n".join(lines)
        if len(signature) > 1024 or not re.search(r"\bmDisplayId=0(?=\s|$)", signature):
            return None
        # Size and activity may be inferred from other sources by display().
        # The conditional shell can only prove fields actually present in this dump.
        width, height = display.size
        if not re.search(rf" cur={width}x{height}(?=\s|$)", signature):
            return None
        component = rf"\w+ u{display.user_id} ({re.escape(display.package)}/[\w.$]+)"
        app = re.search(r"\bmFocusedApp=ActivityRecord\{" + component + r"(?=[ }])[^{}\n]*\}", signature)
        window = re.search(r"\bmCurrentFocus=Window\{" + component + r"\}", signature)
        if not app or not window or window[1] != display.focused_window:
            return None
        for record in (app, window):
            activity = record[1].split("/", 1)[1]
            if (display.package + activity if activity.startswith(".") else activity) != display.activity:
                return None
        return cls(display, signature)


@dataclass(frozen=True)
class NativeScope:
    query: Selector
    title: dict | None

    @classmethod
    def from_page(cls, page: Page, control: Element, query: Selector, *, error="EDITOR_SCOPE_UNSUPPORTED"):
        if control.source != "uiautomator2":
            raise PhoneError(error, "A scoped write requires a native control.")
        label = query.within.get("contains_text")
        containers = {i for i in page.scope_indexes(query.within).intersection(control.ancestors)
                      if page.elements[i].package == control.package}
        if not label or any(page.elements[i].text == label for i in containers):
            return cls(query, None)
        # UiSelector.fromParent searches beneath the label's immediate parent.
        # Both endpoints must belong to the requested container on the observed page.
        for node in page.elements:
            if (node.visible and node is not control and node.package == control.package
                    and not node.password and node.text == label and node.ancestors
                    and containers.intersection(node.ancestors) and node.ancestors[-1] in control.ancestors):
                title = {k: getattr(node, k) for k in ("resource_id", "class_name", "description", "package")
                         if getattr(node, k)}
                # A rebound editor containing the label must never serve as its own title.
                if any(getattr(control, k) != v for k, v in title.items()):
                    return cls(query, {"text": label, **title})
        raise PhoneError(error, "The device cannot address this control through the container title.")

    def parent_indexes(self, page, package):
        containers = {i for i in page.scope_indexes(self.query.within) if page.elements[i].package == package}
        if self.title is not None:
            return {e.ancestors[-1] for e in page.elements if e.visible and e.ancestors
                    and containers.intersection(e.ancestors)
                    and all(getattr(e, k) == v for k, v in self.title.items())}
        label = self.query.within.get("contains_text")
        return {i for i in containers if not label or page.elements[i].text == label}

    def native_selector(self, fields):
        from uiautomator2 import Selector as NativeSelector

        names = {"resource_id": "resourceId", "class_name": "className", "text": "text",
                 "description": "description", "package": "packageName"}
        container = {names[k]: v for k, v in self.query.within.items() if k in names}
        label = self.query.within.get("contains_text")
        if label and self.title is None:
            container["text"] = label
        root = NativeSelector(packageName=fields["packageName"], **container)
        if self.title is not None:
            return root.child(**{names[k]: v for k, v in self.title.items()}).sibling(**fields)
        return root.child(**fields)


EditorScope = NativeScope


def adb_failure(message: str) -> PhoneError:
    lower = message.lower()
    if "unauthorized" in lower or "failed to authenticate" in lower:
        return PhoneError("DEVICE_UNAUTHORIZED", "Authorize this host on the phone.")
    if ("offline" in lower or "no devices/emulators" in lower or
            re.search(r"device(?: '[^']+')? not found", lower) or "device disconnected" in lower):
        return PhoneError("DEVICE_DISCONNECTED", "The selected device is offline or disconnected.", retryable=True)
    if "securityexception" in lower or "permission denied" in lower:
        return PhoneError("DEVICE_PERMISSION", message)
    if any(token in lower for token in ("connection reset", "broken pipe", "connection aborted",
                                        "connection closed", "connect to adb server failed")):
        return PhoneError("ADB_RECEIPT_LOST", "The ADB connection closed unexpectedly.", retryable=True)
    return PhoneError("ADB_ERROR", message or "ADB command failed.")


class Adb:
    def __init__(self, executable: str = "adb", timeout: float = 10):
        self._server = _server_from_env()
        self.executable = shutil.which(executable)
        if not self.executable:
            raise PhoneError("ADB_NOT_FOUND", "Install Android SDK Platform-Tools and add adb to PATH.")
        self.timeout = timeout

    def run(self, args: list[str], operation: str, *, timeout: float | None = None) -> bytes:
        started = time.monotonic()
        timeout = observation_timeout(timeout if timeout is not None else self.timeout, before_dispatch=True)
        try:
            p = subprocess.run([self.executable, *args], capture_output=True, check=False, env=adb_cli_env(self),
                               timeout=timeout,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired as exc:
            observation_timeout()
            raise PhoneError("ADB_TIMEOUT", f"{operation} timed out.", retryable=True) from exc
        except OSError as exc:
            raise PhoneError("ADB_UNAVAILABLE", str(exc)) from exc
        finally:
            log.debug("trace=%s adb=%s elapsed_ms=%.0f", trace_id.get(), operation,
                      (time.monotonic() - started) * 1000)
        if p.returncode:
            message = (p.stderr or p.stdout).decode("utf-8", "replace").strip()[:1000]
            raise adb_failure(message)
        return p.stdout

    def devices(self) -> list[dict]:
        lines = self.run(["devices", "-l"], "list_devices").decode("utf-8", "replace").splitlines()
        result = []
        for line in lines:
            parts = line.split()
            if len(parts) < 2 or parts[0] in {"List", "*"}:
                continue
            props = dict(item.split(":", 1) for item in parts[2:] if ":" in item)
            result.append({"serial": parts[0], "state": parts[1], **props})
        return result

    def _connect(self, address: str, *, timeout=None):
        try:
            message = self.run(["connect", address], "wireless_connect", timeout=timeout).decode().strip()
        except PhoneError as exc:
            if exc.code != "ADB_ERROR":
                raise
            raise PhoneError("WIRELESS_CONNECT_FAILED", str(exc), retryable=True) from exc
        if not re.search(r"^(?:already )?connected to ", message, re.IGNORECASE | re.MULTILINE):
            failure = adb_failure(message)
            if failure.code in {"DEVICE_UNAUTHORIZED", "DEVICE_PERMISSION"}:
                raise failure
            raise PhoneError("WIRELESS_CONNECT_FAILED", message, retryable=True)

    def select(self, serial: str | None = None, address: str | None = None) -> Device:
        if serial is not None and (not serial or "\0" in serial):
            raise PhoneError("INVALID_ARGUMENT", "Invalid Android serial.")
        if address:
            if not re.fullmatch(r"(?:[a-zA-Z0-9][\w.-]*|\[[\da-fA-F:]+\]):\d{1,5}", address) or not 0 < int(address.rsplit(":", 1)[1]) <= 65535:
                raise PhoneError("INVALID_ARGUMENT", "Use a wireless debugging host:port address.")
            if serial and serial != address:
                raise PhoneError("INVALID_ARGUMENT", "The serial and wireless address select different devices.")
            self._connect(address)
            serial = address
        devices = self.devices()
        if serial is None:
            if len(devices) > 1:
                raise PhoneError("MULTIPLE_DEVICES", "Select a serial explicitly.", devices=devices)
            serial = devices[0]["serial"] if devices else None
        selected = next((item for item in devices if item["serial"] == serial), None)
        if not selected:
            raise PhoneError("DEVICE_DISCONNECTED", "No matching Android device is attached.", retryable=True, devices=devices)
        if selected["state"] != "device":
            raise adb_failure(f"Device {serial} is {selected['state']}")
        return Device(self, serial, wireless=bool(address))


class Device:
    def __init__(self, adb: Adb, serial: str, *, wireless=False):
        self.adb, self.serial = adb, serial
        self._server = _server_of(adb)
        self.identity_key = device_key(serial, self._server)
        self._wireless = wireless
        self.window_guard = None
        self.connection_epoch = 0

    def reset_transport(self):
        """Invalidate cached adbutils features and any pages tied to this transport."""
        self.__dict__.pop("transport", None)
        self.window_guard = None
        self.connection_epoch += 1

    def _require_epoch(self, epoch):
        # A read may reconnect, even when the new window and selector look identical.
        if self.connection_epoch != epoch:
            raise PhoneError("PAGE_CHANGED", "The device connection changed while preparing the action.",
                             retryable=True, dispatched=False)

    def run(self, args: list[str], operation: str, **kwargs) -> bytes:
        try:
            return self.adb.run(["-s", self.serial, *args], operation, **kwargs)
        except PhoneError as exc:
            if exc.code in TRANSIENT or exc.code == "DEVICE_UNAUTHORIZED":
                self.reset_transport()
            raise

    @cached_property
    def transport(self):
        from adbutils import (
            AdbClient,
            AdbConnection,
            AdbDevice,
            AdbError,
            AdbTimeout,
            Sync,
        )

        maximum = self.adb.timeout
        endpoint = self._server

        class RemoteConnection(AdbConnection):
            def __init__(self, timeout):
                self.timeout = timeout
                super().__init__(*endpoint)

            def _safe_connect(self):
                # adbutils tries starting a local server on any connect error,
                # even for a remote endpoint. Never do that on a custom route.
                return socket.create_connection(endpoint, timeout=self.timeout)

        class SessionClient(AdbClient):
            # adbutils 2.12 asks for host:version on *every* shell and UI socket.
            # Cache the successful host protocol negotiation for this transport
            # only. Never cache device authorization, foreground or UI state.
            _protocol_version = None

            def make_connection(self, timeout=None):
                # open_transport defaults to 600 s, including for host:features
                # and the UI tunnel. Cap before the very first protocol read.
                limit = min(timeout, maximum) if timeout is not None else maximum
                if endpoint == _LOCAL_SERVER and not any(os.environ.get(key) for key in (
                        "ADB_SERVER_SOCKET", "ANDROID_ADB_SERVER_HOST", "ANDROID_ADB_SERVER_PORT")):
                    return open_connection(super().make_connection, limit)
                return open_connection(RemoteConnection, limit)

            def server_version(self):
                if self._protocol_version is None:
                    self._protocol_version = super().server_version()
                return self._protocol_version

        @contextmanager
        def pinned_transport():
            # u2's service launcher catches AdbError from Sync/shell and
            # reconnects through adbutils.adb, losing our endpoint and budget.
            # Only the outer observe() may rebuild this selected transport.
            try:
                yield
            except AdbTimeout as exc:
                raise TimeoutError(str(exc)) from exc
            except AdbError as exc:
                raise ConnectionError(str(exc)) from exc

        class SessionSync(Sync):
            @pinned_transport()
            def stat(self, *args, **kwargs):
                return super().stat(*args, **kwargs)

            @pinned_transport()
            def push(self, *args, **kwargs):
                return super().push(*args, **kwargs)

        class SessionDevice(AdbDevice):
            @property
            def sync(self):
                return SessionSync(self)

            @pinned_transport()
            def shell(self, *args, **kwargs):
                return super().shell(*args, **kwargs)

        return SessionDevice(SessionClient(*endpoint, socket_timeout=maximum), serial=self.serial)

    def shell(self, *args: str | int, operation: str = "shell", **kwargs) -> str:
        # adb shell joins argv on Android. Quote for the remote POSIX shell, including on Windows.
        command = shlex.join([str(arg) for arg in args])
        # Keep the CLI preference for explicit socket configurations.
        if os.environ.get("ADB_SERVER_SOCKET") or os.environ.get("PHONE_AUTOMATION_SHELL_TRANSPORT") == "cli":
            output = self.run(["shell", command], operation, **kwargs).decode("utf-8", "replace").strip()
        else:
            from adbutils import AdbError, AdbTimeout
            started = time.monotonic()
            timeout = observation_timeout(kwargs.get("timeout", self.adb.timeout), before_dispatch=True)
            try:
                with transport_budget(timeout) as response_timeout:
                    reply = self.transport.shell2(command, v2=True, timeout=response_timeout())
            except PhoneError as exc:
                if exc.code != "OBSERVATION_TIMEOUT":
                    self.reset_transport()
                raise
            except (AdbTimeout, TimeoutError) as exc:
                observation_timeout()
                self.reset_transport()
                raise PhoneError("ADB_TIMEOUT", f"{operation} timed out.", retryable=True) from exc
            except (EOFError, ConnectionError) as exc:
                observation_timeout()
                self.reset_transport()
                raise PhoneError("ADB_RECEIPT_LOST", f"ADB closed before confirming {operation}.", retryable=True) from exc
            except (AdbError, OSError) as exc:
                failure = adb_failure(str(exc))
                if failure.code not in {"DEVICE_DISCONNECTED", "DEVICE_UNAUTHORIZED", "DEVICE_PERMISSION"}:
                    observation_timeout()
                self.reset_transport()
                raise failure from exc
            finally:
                log.debug("trace=%s adb_socket=%s elapsed_ms=%.0f", trace_id.get(), operation,
                          (time.monotonic() - started) * 1000)
            if reply.returncode:
                raise adb_failure((reply.stderr or reply.output).strip()[:1000])
            output = (reply.stdout if reply.stdout or reply.stderr else reply.output).strip()
        if re.search(r"^(?:Error(?: type \d+)?:|Exception occurred while executing)|java\.lang\.SecurityException", output, re.MULTILINE):
            raise adb_failure(output[:1000])
        return output

    def check_online(self, *, timeout=2):
        state = self.run(["get-state"], "connection_check", timeout=min(2, self.adb.timeout, timeout)).strip()
        if state != b"device":
            failure = adb_failure(state.decode("utf-8", "replace"))
            if failure.code in {"DEVICE_UNAUTHORIZED", "DEVICE_PERMISSION"}:
                raise failure
            raise PhoneError("DEVICE_DISCONNECTED", "Device is offline.", retryable=True)

    def recover(self) -> bool:
        """Recheck only the selected transport. Never reset the shared ADB server."""
        deadline = transport_deadline(observation_timeout(self.adb.timeout))
        self.reset_transport()
        try:
            self.check_online(timeout=remaining_time(deadline))
        except PhoneError as exc:
            if exc.code != "DEVICE_DISCONNECTED":
                raise
            if self._wireless:
                # Only reconnect a host:port explicitly selected via address.
                self.adb._connect(self.serial, timeout=min(2, remaining_time(deadline)))
            else:
                try:
                    self.run(["wait-for-device"], "wait_for_selected_device", timeout=min(2, remaining_time(deadline)))
                except PhoneError as wait_error:
                    if wait_error.code != "ADB_TIMEOUT":
                        raise
                    # A cable may have been reattached with authorization revoked.
            self.check_online(timeout=remaining_time(deadline))
        return True

    def health(self) -> dict:
        """Probe power and keyguard with one read-only shell and no UI service."""
        return observe(self, "device_health", self._health)

    def _health(self):
        command = "am get-current-user && dumpsys power && dumpsys window policy && am get-current-user"
        status = self.shell("sh", "-c", command, operation="device_health")
        lines = status.splitlines()
        if len(lines) < 2 or not all(re.fullmatch("[0-9]+", x) for x in (lines[0], lines[-1])):
            raise PhoneError("USER_UNAVAILABLE", "Android did not identify its current user.")
        if lines[0] != lines[-1]:
            raise PhoneError("USER_CHANGED", "The foreground Android user changed during the health check.")
        power = re.search(r"\bmWakefulness=(Awake|Asleep|Dozing|Dreaming)\b", status)

        def flag(keys):
            values = re.findall(rf"(?<!\S)(?:{keys})=(true|false)\b", status)
            return "true" in values if values else None

        return {"serial": self.serial, "state": "device", "user_id": int(lines[0]),
                "awake": power[1] == "Awake" if power else None,
                "locked": flag("showing|mShowingLockscreen|mKeyguardShowing"),
                "secure": flag("secure|mKeyguardSecure"), "connection_epoch": self.connection_epoch}

    def display(self) -> Display:
        return observe(self, "display", self._display)

    def _display(self):
        full_dump = self.shell("dumpsys", "window", "displays", operation="read_display")
        dump = full_dump
        # Input is dispatched to Android's default display. Additional displays
        # may appear first, with identical activity names and dimensions.
        sections = list(re.finditer(r"\bmDisplayId=(\d+)\b", full_dump))
        if sections:
            primary = [i for i, match in enumerate(sections) if match[1] == "0"]
            if len(primary) != 1:
                raise PhoneError("DISPLAY_UNAVAILABLE", "Cannot identify the default Android display.")
            index = primary[0]
            end = sections[index + 1].start() if index + 1 < len(sections) else len(full_dump)
            dump = full_dump[sections[index].start():end]
        geometry = re.search(r"\bcur=(\d+)x(\d+)", dump)
        if geometry:
            size = tuple(map(int, geometry.groups()))
        else:
            # Some Android versions omit cur=. A screencap reports pixels in the current orientation.
            size = self.screen().size
        component = r"\bu(\d+)\s+([\w.]+)/([\w.$]+)"
        focus = re.search(r"mFocusedApp=[^\n]*?" + component, dump)
        if not focus and len(sections) <= 1:
            apps = self.shell("dumpsys", "activity", "activities", operation="read_activity")
            focus = re.search(r"(?:topResumedActivity|mResumedActivity|ResumedActivity)[^\n]*?" + component, apps)
        if not focus:
            focus = re.search(r"mCurrentFocus=[^\n]*?" + component, dump)
        user, pkg, activity = focus.groups() if focus else (None, "", "")
        window = re.search(r"mCurrentFocus=Window\{[^}\n]*?\bu(\d+)\s+([^}\n]+)", dump)
        title = window[2].strip() if window else ("" if "mCurrentFocus=null" in dump else None)
        if window and user is not None and window[1] != user:
            # A second profile can be running the same package and activity.
            # Treat a mismatched user exactly like a window with no confirmed focus.
            title = ""
        # Keep tokens even on the CLI transport and at display sizes where the
        # single-command tap optimization is unavailable. Never use a title as an ID.
        window_token = re.match(r"mCurrentFocus=Window\{(\w+)\s", window[0]) if window else None
        activity_token = re.search(r"ActivityRecord\{(\w+)\s", focus[0]) if focus else None
        display = Display(pkg, pkg + activity if activity.startswith(".") else activity, size, title,
                          user_id=int(user) if user is not None else None,
                          window_id=window_token[1] if window_token else None,
                          activity_id=activity_token[1] if activity_token else None)
        self.window_guard = WindowGuard.parse(display, full_dump)
        return display

    def info(self) -> dict:
        return observe(self, "device_info", self._info)

    def _info(self):
        props = self.shell("getprop", operation="device_properties")
        values = dict(re.findall(r"^\[([^]]+)\]: \[([^]]*)\]", props, re.MULTILINE))
        size = self.shell("wm", "size", operation="display_size")
        return {"serial": self.serial, "model": values.get("ro.product.model", ""),
                "manufacturer": values.get("ro.product.manufacturer", ""),
                "android_version": values.get("ro.build.version.release", ""),
                "sdk": values.get("ro.build.version.sdk", ""), "wm_size": size,
                "screen_size": self.display().size}

    def screen(self) -> Screen:
        return observe(self, "screenshot",
                       lambda: Screen.from_png(self.run(["exec-out", "screencap", "-p"], "screenshot")))

    def tap(self, x: int, y: int):
        self.shell("input", "tap", int(x), int(y), operation="tap")

    def guarded_tap(self, guard: WindowGuard, x: int, y: int):
        # Pass the expected dump as data, never interpolate it into shell code.
        # Compare window tokens as well as activity/user and current dimensions.
        script = (
            'dump=$(dumpsys window displays) || exit 1; '
            'actual=$(printf "%s\\n" "$dump" | grep -E "mDisplayId=| cur=|mCurrentFocus=|mFocusedApp=") || exit 1; '
            'if [ "$actual" = "$1" ]; then input tap "$2" "$3" && echo TAP_OK; else echo WINDOW_CHANGED; fi'
        )
        receipt = self.shell("sh", "-c", script, "phone-automation", guard.signature, int(x), int(y),
                             operation="guarded_tap")
        if receipt == "WINDOW_CHANGED":
            raise PhoneError("PAGE_CHANGED", "Window, activity or display changed before the tap.",
                             dispatched=False, retryable=True)
        if receipt != "TAP_OK":
            raise PhoneError("ADB_RECEIPT_LOST", "No definitive reply for the guarded tap.")

    def swipe(self, start: tuple, end: tuple, duration_ms: int):
        self.shell("input", "swipe", *map(int, start), *map(int, end), int(duration_ms), operation="swipe")

    def key(self, key: str):
        if key not in KEYS:
            raise PhoneError("INVALID_ARGUMENT", f"Unknown key {key}.")
        self.shell("input", "keyevent", KEYS[key], operation="press_key")

    def component(self, package: str | None = None) -> str:
        args = ["cmd", "package", "resolve-activity", "--brief", "-a", "android.intent.action.MAIN", "-c"]
        args.append("android.intent.category.LAUNCHER" if package else "android.intent.category.HOME")
        if package:
            args.extend(["-p", package])
        result = self.shell(*args, operation="resolve_activity").splitlines()
        if not result or not re.fullmatch(r"[\w.]+/[\w.$]+", result[-1]):
            raise PhoneError("APP_NOT_FOUND", f"No launchable activity for {package or 'HOME'}.")
        return result[-1]

    def launch(self, package: str, activity: str | None, *, expected_user: int | None = None):
        epoch = self.connection_epoch
        component = f"{package}/{activity}" if activity else self.component(package)
        user_args = []
        if expected_user is not None:
            user = self.current_user()
            if user != str(expected_user):
                raise PhoneError("USER_CHANGED", "The Android user changed before launch.", dispatched=False)
            user_args = ["--user", user]
        self._require_epoch(epoch)
        self.shell("am", "start", *user_args, "-n", component, operation="launch_app")

    def current_user(self) -> str:
        user = observe(self, "current_user", lambda: self.shell("am", "get-current-user", operation="current_user"))
        if not user.isascii() or not user.isdecimal():
            raise PhoneError("USER_UNAVAILABLE", "Android did not identify its current user.")
        return user

    def link_intent(self, uri: str | None, settings_action: str | None, package: str | None, *,
                    expected_user: int | None = None):
        epoch = self.connection_epoch
        user = self.current_user()
        if expected_user is not None and user != str(expected_user):
            raise PhoneError("USER_CHANGED", "The Android user changed before resolving the link.", dispatched=False)
        intent = ["-a", settings_action or "android.intent.action.VIEW"]
        if uri is not None:
            intent.extend(["-d", uri])
        if package:
            intent.extend(["-p", package])
        lines = self.shell("cmd", "package", "resolve-activity", "--brief", "--user", user,
                           *intent, operation="resolve_link").splitlines()
        resolved = lines[-1] if lines else ""
        if not re.fullmatch(r"[\w.]+/[\w.$]+", resolved) or resolved.endswith((".ResolverActivity", ".ChooserActivity")):
            raise PhoneError("LINK_UNRESOLVED", "No unique Android activity handles this link.")
        target_package = resolved.split("/")[0]
        if package and target_package != package:
            raise PhoneError("LINK_UNRESOLVED", "The resolved activity belongs to another package.")
        self._require_epoch(epoch)
        return ["am", "start", "--user", user, *intent, "-n", resolved], resolved

    def stop(self, package: str, user: str):
        epoch = self.connection_epoch
        if f"package:{package}" not in self.shell("pm", "list", "packages", "--user", user, package, operation="package_lookup").splitlines():
            raise PhoneError("APP_NOT_FOUND", f"Package {package} is not installed.")
        self._require_epoch(epoch)
        self.shell("am", "force-stop", "--user", user, package, operation="close_app")

    def is_stopped(self, package: str, user: str) -> bool:
        state = self.shell("dumpsys", "package", package, operation="package_state")
        return bool(re.search(rf"^\s*User {re.escape(user)}:.*\bstopped=true\b", state, re.MULTILINE))

    def main_pids(self, package: str, user: str) -> set[int]:
        """Main process of this package in the selected Android user's UID range."""
        try:
            output = self.shell("ps", "-A", "-o", "UID,PID,NAME", operation="package_process")
        except PhoneError as exc:
            if exc.code == "ADB_ERROR":  # older ps builds may not support these columns
                return set()
            raise
        pids = set()
        for line in output.splitlines():
            fields = line.split()
            if (len(fields) == 3 and fields[2] == package and fields[0].isdecimal() and fields[1].isdecimal()
                    and int(fields[0]) // 100_000 == int(user)):
                pids.add(int(fields[1]))
        return pids

    def rpc_once(self, method: str, params: list):
        """One call to the already running UIAutomator2 service over the selected ADB transport."""
        from uiautomator2 import DEFAULT_SERVER_PORT
        from uiautomator2.core import AdbHTTPConnection
        from uiautomator2.exceptions import HTTPError

        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        # The high-level RPC wrapper restarts the service and replays on a lost reply.
        # A text write may already have fired an app's text-change listener.
        deadline = transport_deadline(self.adb.timeout)
        requested = False
        read_only = method in {"getText", "count"}
        try:
            with (transport_budget(self.adb.timeout) as response_timeout,
                  AdbHTTPConnection(self.transport, DEFAULT_SERVER_PORT) as conn):
                conn.connect()
                conn.sock.settimeout(response_timeout())
                requested = True
                conn.request("POST", "/jsonrpc/0", body, {"Content-Type": "application/json", "Accept-Encoding": "identity"})
                response = conn.getresponse()
                if response.status != 200:
                    raise HTTPException(f"HTTP {response.status}")
                reply = json.loads(response.read())
                if read_only:
                    observation_timeout()
        except PhoneError as exc:
            if exc.code != "OBSERVATION_TIMEOUT":
                self.reset_transport()
            if not requested:
                exc.details["dispatched"] = False
            raise
        except (EOFError, OSError, HTTPException, HTTPError, ValueError) as exc:
            if read_only:
                observation_timeout(before_dispatch=not requested)
            self.reset_transport()
            try:
                self.check_online(timeout=remaining_time(deadline))
            except PhoneError as check_error:
                if not requested:
                    check_error.details["dispatched"] = False
                raise
            raise PhoneError("UI_RPC_ERROR", f"No reliable UIAutomator2 {method} reply ({type(exc).__name__}).",
                             **({} if requested else {"dispatched": False})) from exc
        if not isinstance(reply, dict) or reply.get("id") != 1:
            raise PhoneError("UI_RPC_ERROR", f"Invalid UIAutomator2 {method} reply.")
        error = reply.get("error")
        if isinstance(error, dict) and error.get("code") == -32601:
            raise PhoneError("UI_METHOD_UNSUPPORTED", f"UIAutomator2 does not support {method}.", dispatched=False)
        if (isinstance(error, dict) and method in {"setText", "getText"} and params
                and isinstance(params[0], dict) and params[0].get("childOrSibling")
                and re.match(r"^(?:androidx\.test|android\.support\.test)\.uiautomator\.UiObjectNotFoundException\b",
                             str(error.get("message", "")))):
            # On the chained UiObject path this exception precedes ACTION_SET_TEXT.
            raise PhoneError("PAGE_CHANGED", "The scoped editor disappeared on the device.", retryable=True, dispatched=False)
        if error or "result" not in reply:
            raise PhoneError("UI_RPC_ERROR", f"UIAutomator2 {method} did not confirm the request.")
        return reply["result"]

    def click_if_checked(self, control: Element, query: Selector, page: Page):
        """Dispatch a single click whose live selector includes the observed toggle state."""
        from uiautomator2 import Selector as NativeSelector

        epoch = self.connection_epoch
        # Checkability was read from the native hierarchy. Some Android servers turn
        # checked into a second By.checkable clause if both keys are in one selector.
        fields = {"packageName": control.package, "className": control.class_name, "enabled": True,
                  "clickable": True, "checked": control.checked}
        if control.resource_id:
            fields["resourceId"] = control.resource_id
        if query.text:
            fields["text"] = query.text
        if query.description:
            fields["description"] = query.description
        try:
            if query.within:
                scope = NativeScope.from_page(page, control, query, error="CHECKED_SCOPE_UNSUPPORTED")
                selector = scope.native_selector(fields)
            else:
                selector = NativeSelector(**fields)
            self._require_epoch(epoch)
            count = self.rpc_once("count", [selector])
            if type(count) is not int or count < 0:
                raise PhoneError("UI_RPC_ERROR", "Invalid conditional toggle count.")
            if count == 0:
                raise PhoneError("PAGE_CHANGED", "The toggle or its state changed before the click.", retryable=True)
            if count > 1:
                raise PhoneError("AMBIGUOUS_TARGET", "The conditional toggle selector is no longer unique.", total=count)
            if self.display() != page.display:
                raise PhoneError("PAGE_CHANGED", "Foreground window changed before the toggle click.", retryable=True)
        except PhoneError as exc:
            exc.details["dispatched"] = False
            raise
        self._require_epoch(epoch)
        if self.rpc_once("click", [selector]) is not True:
            raise PhoneError("UI_RPC_ERROR", "The native toggle click was not acknowledged.")

    def _text_rpc(self, method: str, params: list):
        try:
            return self.rpc_once(method, params)
        except PhoneError as exc:
            if exc.code == "UI_METHOD_UNSUPPORTED":
                raise PhoneError("SET_TEXT_UNSUPPORTED", str(exc), dispatched=False) from exc
            raise

    def _editor_selector(self, editor: Element, match_text: str | None = None, scope: EditorScope | None = None):
        from uiautomator2 import Selector as NativeSelector

        fields = {"packageName": editor.package, "className": editor.class_name, "enabled": True}
        if editor.resource_id:
            fields["resourceId"] = editor.resource_id
        if editor.description:
            fields["description"] = editor.description
        if editor.focused:
            fields["focused"] = True
        if match_text is not None:
            fields["text"] = match_text
        selector = scope.native_selector(fields) if scope is not None else NativeSelector(**fields)
        try:
            count = self._text_rpc("count", [selector])
        except PhoneError as exc:
            exc.details["dispatched"] = False
            raise
        if type(count) is not int or count < 0:
            raise PhoneError("UI_RPC_ERROR", "Invalid editor count.", dispatched=False)
        if count == 0:
            raise PhoneError("PAGE_CHANGED", "The native editor is no longer available.", retryable=True, dispatched=False)
        if count != 1:
            raise PhoneError("AMBIGUOUS_TARGET", "The live native selector matches multiple editors.", total=count, dispatched=False)
        return selector

    def set_text(self, editor: Element, value: str, display: Display, *, match_text: str | None = None,
                 scope: EditorScope | None = None):
        """Address the native editor again at dispatch time, then issue one setText RPC."""
        epoch = self.connection_epoch
        selector = self._editor_selector(editor, match_text, scope)
        try:
            active = self.display()
        except PhoneError as exc:
            exc.details["dispatched"] = False
            raise
        self._require_epoch(epoch)
        if active != display or not editor.package or not active.shows_package(editor.package):
            raise PhoneError("PAGE_CHANGED", "The editor window changed before text input.",
                             dispatched=False, retryable=True)
        accepted = self._text_rpc("setText", [selector, value])
        if accepted is False:
            raise PhoneError("SET_TEXT_UNSUPPORTED", "The editor declined native setText.", dispatched=False)
        if accepted is not True:
            raise PhoneError("UI_RPC_ERROR", "Missing native setText acknowledgement.")

    def editor_text(self, editor: Element, *, scope: EditorScope | None = None) -> str:
        """Read the native string without the hierarchy dumper's XML character substitutions."""
        value = self._text_rpc("getText", [self._editor_selector(editor, scope=scope)])
        if value is None and not editor.text:
            return ""
        if not isinstance(value, str):
            raise PhoneError("UI_RPC_ERROR", "The native editor did not expose a text value.")
        return value

    def _confirm_editor(self, epoch, confirm_editor):
        if confirm_editor is not None:
            try:
                confirm_editor()
            except PhoneError as exc:
                exc.details["dispatched"] = False
                raise
        self._require_epoch(epoch)

    def input_text(self, value: str, *, expected_package: str | None = None,
                   expected_display: Display | None = None, replace_editor: Element | None = None,
                   confirm_editor=None):
        epoch = self.connection_epoch

        def check_foreground():
            if expected_package or expected_display is not None:
                active = self.display()
                if ((expected_display is not None and active != expected_display)
                        or not active.shows_package(expected_package or active.package)):
                    raise PhoneError("PAGE_CHANGED", "The foreground app or user changed before text input.",
                                     retryable=True, dispatched=False)
            self._require_epoch(epoch)

        if replace_editor is None and re.fullmatch(r"[a-zA-Z0-9 .,_@+:/-]+", value):
            check_foreground()
            self._confirm_editor(epoch, confirm_editor)
            self.shell("input", "text", value.replace(" ", "%s"), operation="input_text")
            return
        with self._bound_keyboard(expected_display) as user:
            encoded = base64.b64encode(value.encode()).decode("ascii")
            check_foreground()
            action = "ADB_KEYBOARD_INPUT_TEXT"
            if replace_editor is not None:
                self._editor_selector(replace_editor, match_text=replace_editor.text)
                action = "ADB_KEYBOARD_SET_TEXT"
            self._confirm_editor(epoch, confirm_editor)
            self._keyboard_broadcast(action, "--es", "text", encoded, operation="commit_text", user=user)

    def bound_editor(self, editor: Element):
        from .bound_input import bound_editor
        return bound_editor(self, editor)

    def _bound_ime_state(self, user, ime_user, *, epoch=None, proof=None, lookup_path=False):
        """Read live keyboard state and, for a write guard, check the foreground user last."""
        from .bound_input import COMPONENT, PACKAGE, ime_apk_path, require_ime_user

        if epoch is not None and getattr(self.current_user, "__func__", None) is not Device.current_user:
            # Respect an adapter's own account source instead of bypassing it.
            require_ime_user(self, user, epoch)
            epoch = proof = None

        # An enabled service proves registration for this Android user. Once
        # its APK was hashed on this operation, recheck that exact file stamp
        # instead of enumerating packages. Disabled helpers still need pm.
        lookup_path = lookup_path and epoch is not None and ime_user == ["--user", user]
        if proof:
            package_check = ["stat", "-c", "%d:%i:%Y", proof[0]]
        elif lookup_path:
            package_check = ["pm", "path", *ime_user, PACKAGE]
        else:
            package_check = ["pm", "list", "packages", "--user", user, PACKAGE]
        queries = [
            shlex.join(["settings", "--user", user, "get", "secure", "default_input_method"]),
            "echo --enabled--",
            shlex.join(["ime", "list", *ime_user, "-s"]),
            "echo --packages--",
            shlex.join(package_check),
        ]
        if epoch is not None:
            queries.extend(("echo --account--", "am get-current-user"))
        command = " && ".join([*queries, "echo --end--"])
        lines = self.shell("sh", "-c", command, operation="bound_ime_state").splitlines()
        if (len(lines) < 4 or lines[1] != "--enabled--" or lines[-1] != "--end--"
                or lines.count("--packages--") != 1 or lines.count("--enabled--") != 1):
            raise PhoneError("IME_UNAVAILABLE", "Android did not return the complete keyboard state.")
        data = lines[:-1]
        if epoch is not None:
            if (len(data) < 5 or data[-2] != "--account--" or data.count("--account--") != 1
                    or not re.fullmatch("[0-9]+", data[-1])):
                raise PhoneError("USER_UNAVAILABLE", "Android did not confirm the keyboard user.")
            if data[-1] != user:
                raise PhoneError("USER_CHANGED", "The foreground Android user changed before input.")
            self._require_epoch(epoch)
            data = data[:-2]
        split = lines.index("--packages--")
        enabled = COMPONENT in data[2:split]
        packages = data[split + 1:]
        if proof:
            if packages != [proof[1]]:
                raise PhoneError("IME_PACKAGE_CONFLICT", "The verified keyboard APK changed during input.")
            return data[0], enabled, enabled
        if lookup_path:
            return data[0], enabled, ime_apk_path(packages)
        return data[0], enabled, "package:" + PACKAGE in packages

    def editor_action(self, action: str, editor: Element, expected: Display, *, confirm_editor=None):
        epoch = self.connection_epoch
        codes = {"go": 2, "search": 3, "send": 4, "next": 5, "done": 6, "previous": 7}
        with self._bound_keyboard(expected) as user:
            self._editor_selector(editor)
            active = self.display()
            self._require_epoch(epoch)
            if active != expected or not active.shows_package(editor.package):
                raise PhoneError("PAGE_CHANGED", "The focused editor window changed.", dispatched=False)
            self._confirm_editor(epoch, confirm_editor)
            self._keyboard_broadcast("ADB_KEYBOARD_EDITOR_CODE", "--ei", "code", str(codes[action]),
                                     operation="editor_action", user=user)

    def _keyboard_broadcast(self, action, *extras, operation, user=None):
        from .bound_input import require_ime_user

        args = []
        if user is not None:
            require_ime_user(self, user, self.connection_epoch)
            args = ["--user", user]
        result = self.shell("am", "broadcast", *args, "-a", action, "-p", IME.split("/")[0],
                            *extras, operation=operation)
        if not re.search(r"\bresult=-1\b", result):
            raise PhoneError("IME_INPUT_FAILED", "The input method did not acknowledge the action.")

    @contextmanager
    def _bound_keyboard(self, expected=None):
        from .bound_input import ime_user_args, ime_user_id, require_ime_user

        epoch = self.connection_epoch
        user = ime_user_id(expected)
        settings_user = ["--user", user] if user is not None else []
        ime_user = []
        if user is not None:
            require_ime_user(self, user, epoch)
            ime_user = ime_user_args(self, user)
        def current_ime():
            return self.shell("settings", *settings_user, "get", "secure", "default_input_method", operation="read_ime")

        def is_enabled():
            return IME in self.shell("ime", "list", *ime_user, "-s", operation="enabled_imes").splitlines()

        def require_previous():
            if user is not None:
                require_ime_user(self, user, epoch)
            if current_ime() != previous:
                raise PhoneError("PAGE_CHANGED", "The keyboard selection changed during setup.", dispatched=False)
            self._require_epoch(epoch)

        previous = current_ime()
        if not re.fullmatch(r"[\w.]+/[\w.$]+", previous):
            raise PhoneError("IME_UNAVAILABLE", "Cannot identify the current input method for restoration.")
        if IME not in self.shell("ime", "list", *ime_user, "-s", "-a", operation="list_imes").splitlines():
            with as_file(files("uiautomator2").joinpath("assets/app-uiautomator.apk")) as apk:
                require_previous()
                result = self.run(["install", "-r", *settings_user, str(apk)], "install_input_ime", timeout=60)
            if b"Success" not in result:
                raise PhoneError("IME_UNAVAILABLE", "Android refused the UIAutomator2 input method.")
        enabled = is_enabled()
        require_previous()
        yielded = acknowledged = False
        try:
            if previous != IME:
                if not enabled:
                    self.shell("ime", "enable", *ime_user, IME, operation="enable_ime")
                    require_previous()
                self.shell("ime", "set", *ime_user, IME, operation="select_ime")
            # Wait for the service to bind before sending the single commit broadcast.
            end = time.monotonic() + 4
            while True:
                state = self.shell("dumpsys", "input_method", operation="ime_ready")
                selected = re.search(r"\bmCur(?:MethodId|Id)=" + re.escape(IME) + r"\b", state)
                bound = re.search(r"\bmBoundToMethod=(true|false)", state)
                if selected and bound and bound[1] == "true":
                    break
                if time.monotonic() >= end:
                    raise PhoneError("IME_UNAVAILABLE", "Input method did not bind to the focused editor.")
                time.sleep(0.12)
            if current_ime() not in {IME, previous}:
                raise PhoneError("PAGE_CHANGED", "The user selected another keyboard during input setup.",
                                 dispatched=False)
            self._require_epoch(epoch)
            yielded = True
            yield user
            acknowledged = True  # The only callers exit directly after a confirmed broadcast.
        except PhoneError as exc:
            if not yielded:
                exc.details["dispatched"] = False
            raise
        finally:
            if previous != IME:
                original = sys.exc_info()[1]
                try:
                    if current_ime() not in {IME, previous}:
                        raise PhoneError("IME_RESTORE_FAILED", "The user selected a different keyboard during input.")
                    self.shell("ime", "set", *ime_user, previous, operation="restore_ime")
                    if user is not None and current_ime() != previous:
                        raise PhoneError("IME_RESTORE_FAILED", "Android did not restore the previous keyboard.")
                    if not enabled:
                        self.shell("ime", "disable", *ime_user, IME, operation="disable_temporary_ime")
                    if user is not None and (is_enabled() != enabled or current_ime() != previous):
                        raise PhoneError("IME_RESTORE_FAILED", "Android did not restore the keyboard state.")
                except PhoneError as exc:
                    receipt = {}
                    if acknowledged:
                        receipt["acknowledged"] = True
                    elif not yielded or isinstance(original, PhoneError) and original.details.get("dispatched") is False:
                        receipt["dispatched"] = False
                    raise PhoneError("IME_RESTORE_FAILED", "Check the device's selected keyboard.",
                                     previous_ime=previous, cause=exc.code,
                                     original_error=original.as_dict() if isinstance(original, PhoneError) else None,
                                     **receipt) from exc
