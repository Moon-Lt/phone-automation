"""Hold one Android InputConnection while the runtime rechecks the selected editor."""
import base64
from contextlib import contextmanager
from hashlib import sha256
from importlib.resources import as_file, files
import re
import shlex
import sys
import time

from .errors import PhoneError


PACKAGE = "dev.phoneautomation.boundime"
COMPONENT = PACKAGE + "/.BoundKeyboard"
EDITOR_CODES = {"go": 2, "search": 3, "send": 4, "next": 5, "done": 6, "previous": 7}


def _broadcast(device, user, operation, *extras):
    output = device.shell("am", "broadcast", "--user", user, "--receiver-foreground",
                          "-a", f"{PACKAGE}.{operation.upper()}", "-p", PACKAGE, *extras,
                          operation="bound_input_" + operation)
    receipt = re.search(r'^Broadcast completed: result=(-?\d+)(?:, data="([^"]*)")?', output, re.M)
    return (int(receipt[1]), receipt[2]) if receipt else (None, None)


class BoundInput:
    def __init__(self, device, user, ticket):
        self.device, self.user, self.ticket = device, user, ticket

    def editor_state(self) -> tuple[str, int, int] | None:
        """Read a full snapshot from the ticket's current editor. Offsets are UTF-16 units."""
        status, data = _broadcast(self.device, self.user, "read", "--es", "ticket", self.ticket)
        if status != -1 or not isinstance(data, str):
            return None
        fields = re.fullmatch(r"([0-9]{1,4}),([0-9]{1,4}),([A-Za-z0-9+/=]{0,32768})", data)
        if fields is None:
            return None
        try:
            text = base64.b64decode(fields[3], validate=True).decode("utf-8")
        except ValueError:
            return None
        start, end = int(fields[1]), int(fields[2])
        units = len(text.encode("utf-16-le")) // 2
        if max(start, end) > units or units > 8192:
            return None
        return text, start, end

    def commit(self, *, text=None, action=None):
        extra = ("--es", "text", base64.b64encode(text.encode()).decode("ascii")) if text is not None else (
            "--ei", "code", str(EDITOR_CODES[action]))
        status, value = _broadcast(self.device, self.user, "commit", "--es", "ticket", self.ticket, *extra)
        if status == -1 and value == "accepted":
            return
        if status == 0 and value in ("stale", "invalid"):
            raise PhoneError("PAGE_CHANGED", "The original input session is no longer active.",
                             retryable=True, dispatched=False)
        raise PhoneError("IME_INPUT_FAILED", "The original editor did not confirm the operation.")


def _prepare(device, user, editor):
    until = time.monotonic() + 4
    while True:
        status, value = _broadcast(device, user, "prepare", "--es", "pkg", editor.package,
                                   "--es", "id", editor.resource_id)
        if status == -1 and isinstance(value, str) and re.fullmatch(r"[0-9a-f-]{36}", value):
            return BoundInput(device, user, value)
        if status == 0 and value == "target-mismatch":
            raise PhoneError("EDITOR_IDENTITY_UNAVAILABLE", "Android could not bind the selected editor identity.",
                             dispatched=False)
        if time.monotonic() >= until:
            raise PhoneError("IME_UNAVAILABLE", "The field-bound input method did not start.", dispatched=False)
        time.sleep(.12)


def _installed_digest(device, user, ime_user, size):
    packages = device.shell("pm", "list", "packages", "--user", user, PACKAGE, operation="bound_ime_lookup")
    if "package:" + PACKAGE not in packages.splitlines():
        return None
    paths = device.shell("pm", "path", *ime_user, PACKAGE, operation="bound_ime_path").splitlines()
    if len(paths) != 1 or not paths[0].startswith("package:/"):
        raise PhoneError("IME_PACKAGE_CONFLICT", "Cannot identify the installed field-bound input method.")
    # Bound the read even for an unrelated installation. Older Android builds lack sha256sum.
    command = shlex.join(["head", "-c", str(size + 1), paths[0][8:]])
    data = device.run(["exec-out", command], "bound_ime_digest")
    return sha256(data).hexdigest()


@contextmanager
def bound_editor(device, editor):
    user = device.current_user()
    sdk = device.shell("getprop", "ro.build.version.sdk", operation="bound_ime_sdk")
    if not sdk.isascii() or not sdk.isdecimal():
        raise PhoneError("EDITOR_IDENTITY_UNAVAILABLE", "Cannot determine the Android input method command version.")
    ime_user = ["--user", user]
    if int(sdk) < 29:
        # Older ime enable/set/disable implicitly act on the foreground user.
        users = device.shell("pm", "list", "users", operation="bound_ime_users")
        if user != "0" or set(re.findall(r"UserInfo\{(\d+):", users)) != {"0"}:
            raise PhoneError("EDITOR_IDENTITY_UNAVAILABLE", "This Android version lacks per-user IME commands on a multi-user device.")
        ime_user = []
    def selected():
        return device.shell("settings", "--user", user, "get", "secure", "default_input_method", operation="read_ime")
    previous = selected()
    if not re.fullmatch(r"[\w.]+/[\w.$]+", previous):
        raise PhoneError("IME_UNAVAILABLE", "Cannot identify the original input method.", dispatched=False)
    enabled = COMPONENT in device.shell("ime", "list", *ime_user, "-s", operation="enabled_imes").splitlines()
    attempted_install = False
    changed = False
    try:
        with as_file(files("phone_automation.assets").joinpath("bound-input.apk")) as apk:
            if not apk.is_file():
                raise PhoneError("IME_UNAVAILABLE", "The packaged field-bound input method is missing.")
            data = apk.read_bytes()
            size, digest = len(data), sha256(data).hexdigest()
            existing = _installed_digest(device, user, ime_user, size)
            if existing is not None and existing != digest:
                raise PhoneError("IME_PACKAGE_CONFLICT", "The installed input helper differs from this Skill's APK.")
            if existing is None:
                # Never replace another installation under this package name.
                attempted_install = True
                if b"Success" not in device.run(["install", "--user", user, str(apk)], "install_bound_ime", timeout=60):
                    raise PhoneError("IME_UNAVAILABLE", "Android refused the field-bound input method.")
        if previous != COMPONENT:
            # Package installation can finish before InputMethodManager processes its
            # package-added event. Poll discovery; never retry an editing command.
            if not enabled:
                deadline = time.monotonic() + 4
                while COMPONENT not in device.shell("ime", "list", *ime_user, "-a", "-s",
                                                    operation="discover_bound_ime").splitlines():
                    if time.monotonic() >= deadline:
                        raise PhoneError("IME_UNAVAILABLE", "The installed field-bound input method was not registered.")
                    time.sleep(.12)
            changed = True
            if not enabled:
                device.shell("ime", "enable", *ime_user, COMPONENT, operation="enable_bound_ime")
            device.shell("ime", "set", *ime_user, COMPONENT, operation="select_bound_ime")
        yield _prepare(device, user, editor)
    finally:
        original_error = sys.exc_info()[1]
        try:
            if changed:
                device.shell("ime", "set", *ime_user, previous, operation="restore_ime")
                if selected() != previous:
                    raise PhoneError("IME_RESTORE_FAILED", "Android did not restore the previous input method.")
                if not enabled:
                    device.shell("ime", "disable", *ime_user, COMPONENT, operation="disable_bound_ime")
            # A lost adb install acknowledgement can still leave the APK installed.
            # Inspect again, and remove only the package bytes this call tried to add.
            if attempted_install:
                remaining = _installed_digest(device, user, ime_user, size)
                if remaining is not None and remaining != digest:
                    raise PhoneError("IME_PACKAGE_CONFLICT", "Another package now owns the temporary helper name.")
                if remaining == digest:
                    removed = device.shell("pm", "uninstall", "--user", user, PACKAGE, operation="remove_bound_ime")
                    if removed.strip() != "Success":
                        raise PhoneError("IME_RESTORE_FAILED", "Android did not remove the temporary input method.")
        except PhoneError as exc:
            raise PhoneError("IME_RESTORE_FAILED", "Check the original keyboard and temporary helper.",
                             previous_ime=previous, helper=PACKAGE, user_id=user, cause=exc.code,
                             original_error=original_error.as_dict() if isinstance(original_error, PhoneError) else None) from exc
