"""The host ADB boundary. Device mutations, including IME input, all live here."""
from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cached_property
from http.client import HTTPException
from importlib.resources import as_file, files
import json
import os
import re
import shlex
import shutil
import subprocess
import time

from .errors import PhoneError, log, trace_id
from .models import Display, Element, Page, Screen, Selector


IME = "com.github.uiautomator/.AdbKeyboard"
KEYS = {"BACK": 4, "HOME": 3, "RECENTS": 187, "ENTER": 66, "TAB": 61,
        "DELETE": 67, "ESCAPE": 111, "WAKEUP": 224}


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
    if "unauthorized" in lower:
        return PhoneError("DEVICE_UNAUTHORIZED", "Authorize this host on the phone.")
    if ("offline" in lower or "no devices/emulators" in lower or
            re.search(r"device(?: '[^']+')? not found", lower) or "device disconnected" in lower):
        return PhoneError("DEVICE_DISCONNECTED", "The selected device is offline or disconnected.", retryable=True)
    if "securityexception" in lower or "permission denied" in lower:
        return PhoneError("DEVICE_PERMISSION", message)
    return PhoneError("ADB_ERROR", message or "ADB command failed.")


class Adb:
    def __init__(self, executable: str = "adb", timeout: float = 10):
        self.executable = shutil.which(executable)
        if not self.executable:
            raise PhoneError("ADB_NOT_FOUND", "Install Android SDK Platform-Tools and add adb to PATH.")
        self.timeout = timeout

    def run(self, args: list[str], operation: str, *, timeout: float | None = None) -> bytes:
        started = time.monotonic()
        try:
            p = subprocess.run([self.executable, *args], capture_output=True, check=False,
                               timeout=timeout if timeout is not None else self.timeout,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired as exc:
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

    def select(self, serial: str | None = None, address: str | None = None) -> Device:
        if address:
            if not re.fullmatch(r"(?:[a-zA-Z0-9][\w.-]*|\[[\da-fA-F:]+\]):\d{1,5}", address) or not 0 < int(address.rsplit(":", 1)[1]) <= 65535:
                raise PhoneError("INVALID_ARGUMENT", "Use a wireless debugging host:port address.")
            if serial and serial != address:
                raise PhoneError("INVALID_ARGUMENT", "The serial and wireless address select different devices.")
            try:
                message = self.run(["connect", address], "wireless_connect").decode().strip()
            except PhoneError as exc:
                if exc.code != "ADB_ERROR":
                    raise
                raise PhoneError("WIRELESS_CONNECT_FAILED", str(exc), retryable=True) from exc
            if not re.search(r"(?:already )?connected to ", message, re.I):
                raise PhoneError("WIRELESS_CONNECT_FAILED", message, retryable=True)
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
        return Device(self, serial)


class Device:
    def __init__(self, adb: Adb, serial: str):
        self.adb, self.serial = adb, serial

    def run(self, args: list[str], operation: str, **kwargs) -> bytes:
        return self.adb.run(["-s", self.serial, *args], operation, **kwargs)

    @cached_property
    def transport(self):
        from adbutils import AdbClient
        return AdbClient(socket_timeout=self.adb.timeout).device(serial=self.serial)

    def shell(self, *args: str | int, operation: str = "shell", **kwargs) -> str:
        # adb shell joins argv on Android. Quote for the remote POSIX shell, including on Windows.
        command = shlex.join([str(arg) for arg in args])
        # A custom server socket can use transports that adbutils does not support.
        if os.environ.get("ADB_SERVER_SOCKET") or os.environ.get("PHONE_AUTOMATION_SHELL_TRANSPORT") == "cli":
            output = self.run(["shell", command], operation, **kwargs).decode("utf-8", "replace").strip()
        else:
            from adbutils import AdbError, AdbTimeout
            started = time.monotonic()
            try:
                reply = self.transport.shell2(command, v2=True, timeout=kwargs.get("timeout", self.adb.timeout))
            except (AdbTimeout, TimeoutError) as exc:
                raise PhoneError("ADB_TIMEOUT", f"{operation} timed out.", retryable=True) from exc
            except EOFError as exc:
                raise PhoneError("ADB_RECEIPT_LOST", f"ADB closed before confirming {operation}.", retryable=True) from exc
            except (AdbError, OSError) as exc:
                raise adb_failure(str(exc)) from exc
            finally:
                log.debug("trace=%s adb_socket=%s elapsed_ms=%.0f", trace_id.get(), operation,
                          (time.monotonic() - started) * 1000)
            if reply.returncode:
                raise adb_failure((reply.stderr or reply.output).strip()[:1000])
            output = (reply.stdout if reply.stdout or reply.stderr else reply.output).strip()
        if re.search(r"^(?:Error(?: type \d+)?:|Exception occurred while executing)|java\.lang\.SecurityException", output, re.M):
            raise adb_failure(output[:1000])
        return output

    def check_online(self):
        if self.run(["get-state"], "connection_check").strip() != b"device":
            raise PhoneError("DEVICE_DISCONNECTED", "Device is offline.", retryable=True)

    def display(self) -> Display:
        dump = self.shell("dumpsys", "window", "displays", operation="read_display")
        geometry = re.search(r"\bcur=(\d+)x(\d+)", dump)
        if geometry:
            size = tuple(map(int, geometry.groups()))
        else:
            # Some Android versions omit cur=. A screencap reports pixels in the current orientation.
            size = self.screen().size
        component = r"\bu\d+\s+([\w.]+)/([\w.$]+)"
        focus = re.search(r"mFocusedApp=[^\n]*?" + component, dump)
        if not focus:
            apps = self.shell("dumpsys", "activity", "activities", operation="read_activity")
            focus = re.search(r"(?:topResumedActivity|mResumedActivity|ResumedActivity)[^\n]*?" + component, apps)
        if not focus:
            focus = re.search(r"mCurrentFocus=[^\n]*?" + component, dump)
        pkg, activity = focus.groups() if focus else ("", "")
        window = re.search(r"mCurrentFocus=Window\{[^}\n]*?\bu\d+\s+([^}\n]+)", dump)
        title = window[1].strip() if window else ("" if "mCurrentFocus=null" in dump else None)
        return Display(pkg, pkg + activity if activity.startswith(".") else activity, size, title)

    def info(self) -> dict:
        props = self.shell("getprop", operation="device_properties")
        values = dict(re.findall(r"^\[([^]]+)\]: \[([^]]*)\]", props, re.M))
        size = self.shell("wm", "size", operation="display_size")
        return {"serial": self.serial, "model": values.get("ro.product.model", ""),
                "manufacturer": values.get("ro.product.manufacturer", ""),
                "android_version": values.get("ro.build.version.release", ""),
                "sdk": values.get("ro.build.version.sdk", ""), "wm_size": size,
                "screen_size": self.display().size}

    def screen(self) -> Screen:
        return Screen.from_png(self.run(["exec-out", "screencap", "-p"], "screenshot"))

    def tap(self, x: int, y: int):
        self.shell("input", "tap", int(x), int(y), operation="tap")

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

    def launch(self, package: str, activity: str | None):
        component = f"{package}/{activity}" if activity else self.component(package)
        self.shell("am", "start", "-n", component, operation="launch_app")

    def current_user(self) -> str:
        user = self.shell("am", "get-current-user", operation="current_user")
        if not user.isascii() or not user.isdecimal():
            raise PhoneError("USER_UNAVAILABLE", "Android did not identify its current user.")
        return user

    def link_intent(self, uri: str | None, settings_action: str | None, package: str | None):
        user = self.current_user()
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
        return ["am", "start", "--user", user, *intent, "-n", resolved], resolved

    def stop(self, package: str, user: str):
        if f"package:{package}" not in self.shell("pm", "list", "packages", "--user", user, package, operation="package_lookup").splitlines():
            raise PhoneError("APP_NOT_FOUND", f"Package {package} is not installed.")
        self.shell("am", "force-stop", "--user", user, package, operation="close_app")

    def is_stopped(self, package: str, user: str) -> bool:
        state = self.shell("dumpsys", "package", package, operation="package_state")
        return bool(re.search(rf"^\s*User {re.escape(user)}:.*\bstopped=true\b", state, re.M))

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
        try:
            with AdbHTTPConnection(self.transport, DEFAULT_SERVER_PORT) as conn:
                conn.connect()
                conn.sock.settimeout(self.adb.timeout)
                conn.request("POST", "/jsonrpc/0", body, {"Content-Type": "application/json", "Accept-Encoding": "identity"})
                response = conn.getresponse()
                if response.status != 200:
                    raise HTTPException(f"HTTP {response.status}")
                reply = json.loads(response.read())
        except (EOFError, OSError, HTTPException, HTTPError, ValueError) as exc:
            self.check_online()
            raise PhoneError("UI_RPC_ERROR", f"No reliable UIAutomator2 {method} reply ({type(exc).__name__}).") from exc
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
            if self.display() != page.display:
                raise PhoneError("PAGE_CHANGED", "Foreground window changed before the toggle click.", retryable=True)
            count = self.rpc_once("count", [selector])
            if type(count) is not int or count < 0:
                raise PhoneError("UI_RPC_ERROR", "Invalid conditional toggle count.")
            if count == 0:
                raise PhoneError("PAGE_CHANGED", "The toggle or its state changed before the click.", retryable=True)
            if count > 1:
                raise PhoneError("AMBIGUOUS_TARGET", "The conditional toggle selector is no longer unique.", total=count)
        except PhoneError as exc:
            exc.details["dispatched"] = False
            raise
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
        active = self.display()
        if active != display or not editor.package or not active.shows_package(editor.package):
            raise PhoneError("PAGE_CHANGED", "The editor window changed before text input.", retryable=True)
        selector = self._editor_selector(editor, match_text, scope)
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

    def input_text(self, value: str, *, expected_package: str | None = None,
                   replace_editor: Element | None = None):
        def check_foreground():
            if expected_package and not self.display().shows_package(expected_package):
                raise PhoneError("PAGE_CHANGED", "The foreground app changed before text input.", retryable=True)

        if replace_editor is None and re.fullmatch(r"[a-zA-Z0-9 .,_@+:/-]+", value):
            check_foreground()
            self.shell("input", "text", value.replace(" ", "%s"), operation="input_text")
            return
        with self._bound_keyboard():
            encoded = base64.b64encode(value.encode()).decode("ascii")
            check_foreground()
            action = "ADB_KEYBOARD_INPUT_TEXT"
            if replace_editor is not None:
                self._editor_selector(replace_editor)
                action = "ADB_KEYBOARD_SET_TEXT"
            self._keyboard_broadcast(action, "--es", "text", encoded, operation="commit_text")

    def bound_editor(self, editor: Element):
        from .bound_input import bound_editor
        return bound_editor(self, editor)

    def editor_action(self, action: str, editor: Element, expected: Display):
        codes = {"go": 2, "search": 3, "send": 4, "next": 5, "done": 6, "previous": 7}
        with self._bound_keyboard():
            active = self.display()
            if active != expected or not active.shows_package(editor.package):
                raise PhoneError("PAGE_CHANGED", "The focused editor window changed.", dispatched=False)
            self._editor_selector(editor)
            self._keyboard_broadcast("ADB_KEYBOARD_EDITOR_CODE", "--ei", "code", str(codes[action]),
                                     operation="editor_action")

    def _keyboard_broadcast(self, action, *extras, operation):
        result = self.shell("am", "broadcast", "-a", action, "-p", IME.split("/")[0],
                            *extras, operation=operation)
        if not re.search(r"\bresult=-1\b", result):
            raise PhoneError("IME_INPUT_FAILED", "The input method did not acknowledge the action.")

    @contextmanager
    def _bound_keyboard(self):
        previous = self.shell("settings", "get", "secure", "default_input_method", operation="read_ime")
        if not re.fullmatch(r"[\w.]+/[\w.$]+", previous):
            raise PhoneError("IME_UNAVAILABLE", "Cannot identify the current input method for restoration.")
        if IME not in self.shell("ime", "list", "-s", "-a", operation="list_imes").splitlines():
            with as_file(files("uiautomator2").joinpath("assets/app-uiautomator.apk")) as apk:
                result = self.run(["install", "-r", str(apk)], "install_input_ime", timeout=60)
            if b"Success" not in result:
                raise PhoneError("IME_UNAVAILABLE", "Android refused the UIAutomator2 input method.")
        enabled = IME in self.shell("ime", "list", "-s", operation="enabled_imes").splitlines()
        try:
            if previous != IME:
                self.shell("ime", "enable", IME, operation="enable_ime")
                self.shell("ime", "set", IME, operation="select_ime")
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
            yield
        finally:
            if previous != IME:
                try:
                    self.shell("ime", "set", previous, operation="restore_ime")
                    if not enabled:
                        self.shell("ime", "disable", IME, operation="disable_temporary_ime")
                except PhoneError as exc:
                    raise PhoneError("IME_RESTORE_FAILED", "Check the device's selected keyboard.", previous_ime=previous) from exc
