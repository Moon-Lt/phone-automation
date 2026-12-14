"""Hold one Android InputConnection while the runtime rechecks the selected editor."""
import base64
import os
import re
import shlex
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from importlib.resources import as_file, files
from pathlib import Path
from tempfile import NamedTemporaryFile, gettempdir

from filelock import FileLock, Timeout

from .errors import PhoneError
from .recovery import TRANSIENT

PACKAGE = "dev.phoneautomation.boundime"
COMPONENT = PACKAGE + "/.BoundKeyboard"
EDITOR_CODES = {"go": 2, "search": 3, "send": 4, "next": 5, "done": 6, "previous": 7}
_expected_user = ContextVar("expected_ime_user", default=None)


@contextmanager
def expected_ime_user(user_id):
    """Carry the observed account through adapters with a single-argument bound_editor."""
    token = _expected_user.set(None if user_id is None else str(user_id))
    try:
        yield
    finally:
        _expected_user.reset(token)


def ime_user_id(display=None):
    user = _expected_user.get()
    if display is not None and display.user_id is not None:
        if user is not None and user != str(display.user_id):
            raise PhoneError("USER_CHANGED", "The observed keyboard accounts disagree.", dispatched=False)
        user = str(display.user_id)
    return user


def require_ime_user(device, user, epoch):
    try:
        if device.current_user() != user:
            raise PhoneError("USER_CHANGED", "The foreground Android user changed before input.")
        if device.connection_epoch != epoch:
            raise PhoneError("PAGE_CHANGED", "The device reconnected before input.", retryable=True)
    except PhoneError as exc:
        exc.details["dispatched"] = False
        raise


def _broadcast(device, user, operation, *extras):
    output = device.shell("am", "broadcast", "--user", user, "--receiver-foreground",
                          "-a", f"{PACKAGE}.{operation.upper()}", "-p", PACKAGE, *extras,
                          operation="bound_input_" + operation)
    receipt = re.search(r'^Broadcast completed: result=(-?\d+)(?:, data="([^"]*)")?', output, re.MULTILINE)
    return (int(receipt[1]), receipt[2]) if receipt else (None, None)


class BoundInput:
    def __init__(self, device, user, ticket, *, guard=None):
        self.device, self.user, self.ticket = device, user, ticket
        self._guard = guard
        self._used = False
        self.acknowledged = False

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
        if self._used:
            raise PhoneError("PAGE_CHANGED", "The input ticket has already been used.", dispatched=False)
        extra = ("--es", "text", base64.b64encode(text.encode()).decode("ascii")) if text is not None else (
            "--ei", "code", str(EDITOR_CODES[action]))
        if self._guard is not None:
            self._guard()
        self._used = True  # A lost receipt must never lead to another broadcast.
        status, value = _broadcast(self.device, self.user, "commit", "--es", "ticket", self.ticket, *extra)
        if status == -1 and value == "accepted":
            self.acknowledged = True
            return
        if status == 0 and value in ("stale", "invalid"):
            raise PhoneError("PAGE_CHANGED", "The original input session is no longer active.",
                             retryable=True, dispatched=False)
        raise PhoneError("IME_INPUT_FAILED", "The original editor did not confirm the operation.")


def _prepare(device, user, editor, *, guard=None):
    until = time.monotonic() + 4
    while True:
        if guard is not None:
            guard()
        status, value = _broadcast(device, user, "prepare", "--es", "pkg", editor.package,
                                   "--es", "id", editor.resource_id)
        if status == -1 and isinstance(value, str) and re.fullmatch(r"[0-9a-f-]{36}", value):
            return BoundInput(device, user, value, guard=guard)
        if status == 0 and value == "target-mismatch":
            raise PhoneError("EDITOR_IDENTITY_UNAVAILABLE", "Android could not bind the selected editor identity.",
                             dispatched=False)
        if time.monotonic() >= until:
            raise PhoneError("IME_UNAVAILABLE", "The field-bound input method did not start.", dispatched=False)
        time.sleep(.12)


def ime_user_args(device, user):
    sdk = device.shell("getprop", "ro.build.version.sdk", operation="bound_ime_sdk")
    if not sdk.isascii() or not sdk.isdecimal():
        raise PhoneError("EDITOR_IDENTITY_UNAVAILABLE", "Cannot determine the Android input method command version.")
    if int(sdk) >= 29:
        return ["--user", user]
    # Older ime enable/set/disable implicitly act on the foreground user.
    users = device.shell("pm", "list", "users", operation="bound_ime_users")
    if user != "0" or set(re.findall(r"UserInfo\{(\d+):", users)) != {"0"}:
        raise PhoneError("EDITOR_IDENTITY_UNAVAILABLE", "This Android version lacks per-user IME commands on a multi-user device.")
    return []


def _selected(device, user):
    return device.shell("settings", "--user", user, "get", "secure", "default_input_method", operation="read_ime")


def _state(device, user, ime_user, *, epoch=None, proof=None, lookup_path=False):
    if hasattr(type(device), "_bound_ime_state"):
        previous, enabled, installed = device._bound_ime_state(
            user, ime_user, epoch=epoch, proof=proof, lookup_path=lookup_path)
    else:
        if epoch is not None:
            require_ime_user(device, user, epoch)
        previous = _selected(device, user)
        enabled = COMPONENT in device.shell("ime", "list", *ime_user, "-s", operation="enabled_imes").splitlines()
        packages = device.shell("pm", "list", "packages", "--user", user, PACKAGE, operation="bound_ime_lookup")
        installed = "package:" + PACKAGE in packages.splitlines()
    if not re.fullmatch(r"[\w.]+/[\w.$]+", previous):
        raise PhoneError("IME_UNAVAILABLE", "Cannot identify the original input method.", dispatched=False)
    return previous, enabled, installed


def ime_apk_path(paths):
    """Require one absolute APK path, never a split or ambiguous installation."""
    if len(paths) != 1 or not re.fullmatch(r"package:/[^\x00\r\n]+\.apk", paths[0]):
        raise PhoneError("IME_PACKAGE_CONFLICT", "Cannot identify the installed field-bound input method.")
    return paths[0][8:]


def _identity(device, ime_user, size, digest, *, path=None):
    if path is None:
        paths = device.shell("pm", "path", *ime_user, PACKAGE, operation="bound_ime_path").splitlines()
        path = ime_apk_path(paths)
    # Bound the read, even for an unrelated installation. A reinstall with identical
    # bytes must still invalidate our claim to the previous APK.
    command = shlex.join(["head", "-c", str(size + 1), path])
    stamp = b""
    stamped = ime_user and hasattr(type(device), "_bound_ime_state")
    if stamped:
        command = shlex.join(["stat", "-c", "%d:%i:%Y", path]) + " && " + command
    data = device.run(["exec-out", command], "bound_ime_digest")
    if stamped:
        stamp, _, data = data.partition(b"\n")
        if not re.fullmatch(rb"\d+:\d+:\d+", stamp):
            raise PhoneError("IME_PACKAGE_CONFLICT", "Cannot identify the installed APK file.")
    if sha256(data).hexdigest() != digest:
        raise PhoneError("IME_PACKAGE_CONFLICT", "The installed input helper differs from the bundled APK.")
    identity = sha256(path.encode() + b"\0" + stamp + b"\0" + digest.encode()).hexdigest()
    return identity, (path, stamp.decode("ascii")) if stamp else None


class ImeSession:
    """Only the inactive, verified APK can outlive an operation. No editor state is shared."""

    def __init__(self, device):
        self.device = device
        self.epoch = None
        self.user = self.owner = self._lock = self._marker = None

    def _start(self, user, ime_user):
        if self.user is not None:
            if self.user != user:
                raise PhoneError("USER_CHANGED", "The temporary keyboard belongs to another user.", dispatched=False)
            return
        serial = getattr(self.device, "identity_key", None)
        if not isinstance(serial, str):
            serial = getattr(self.device, "serial", None)
        if isinstance(serial, str):
            key = sha256(f"{serial}:{user}".encode()).hexdigest()[:32]
            path = Path(gettempdir()) / f"phone-automation-ime-{key}.lock"
            lock = FileLock(str(path), timeout=0, thread_local=False)
            try:
                lock.acquire()
            except Timeout as exc:
                raise PhoneError("DEVICE_BUSY", "Another session is using the temporary keyboard.",
                                 retryable=True, dispatched=False) from exc
            self._lock = lock
            if hasattr(type(self.device), "_bound_ime_state"):
                self._marker = path.with_suffix(".owner")
        self.user, self.ime_user = user, ime_user

    def _release(self):
        if self._lock:
            self._lock.release()
        self.user = self.owner = self._lock = self._marker = None

    def _record(self, value):
        """Publish install intent before PackageManager runs, then verified ownership."""
        if not self._marker:
            return
        temporary = None
        try:
            with NamedTemporaryFile(dir=self._marker.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(value.encode("ascii"))
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(self._marker)
            temporary = None
        except OSError as exc:
            raise PhoneError("IME_RESTORE_FAILED", "Cannot record temporary keyboard ownership.",
                             helper=PACKAGE, user_id=self.user, cause="HOST_IO_ERROR", dispatched=False) from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def prepare(self, user, ime_user, apk, guard, *, epoch=None):
        self._start(user, ime_user)
        device = self.device
        data = apk.read_bytes()
        self.size, self.digest = len(data), sha256(data).hexdigest()
        # A warm, owned installation must already exist. A fresh per-user
        # path is enough to establish this and to locate this operation's APK.
        lookup_path = bool(self.owner and ime_user and self.epoch == epoch and epoch is not None)
        previous, enabled, registration = _state(device, user, ime_user, epoch=epoch, lookup_path=lookup_path)
        if registration:
            marker = self._marker.read_bytes() if self._marker and self._marker.exists() else None
            if marker is not None and (marker.startswith(b"pending:") or (not ime_user and not self.owner)):
                # Digest equality cannot distinguish an interrupted install from
                # an identical APK another party installed in the meantime.
                raise PhoneError("IME_PACKAGE_CONFLICT", "An interrupted keyboard installation needs inspection.",
                                 helper=PACKAGE, user_id=user, installation="unconfirmed", dispatched=False)
            path = registration if isinstance(registration, str) else None
            identity, proof = _identity(device, ime_user, self.size, self.digest, path=path)
            # A stale marker can only be reclaimed after acquiring the process lock,
            # with the same APK bytes, Android user, installation path and file stamp.
            if not self.owner and marker is not None:
                if marker != identity.encode("ascii"):
                    raise PhoneError("IME_PACKAGE_CONFLICT", "The previous temporary installation cannot be confirmed.")
                self.owner = identity
            if self.owner and (identity != self.owner or enabled or previous == COMPONENT):
                raise PhoneError("IME_PACKAGE_CONFLICT", "The temporary keyboard changed or is now in use.")
        else:
            if enabled or previous == COMPONENT or self.owner:
                raise PhoneError("IME_PACKAGE_CONFLICT", "The keyboard registration and package state disagree.")
            if self._marker and ime_user:
                # An APK installed under another user shares its code across profiles.
                all_packages = device.shell("pm", "list", "packages", "-u", "--user", user, PACKAGE,
                                            operation="bound_ime_profiles")
                if "package:" + PACKAGE in all_packages.splitlines():
                    raise PhoneError("IME_PACKAGE_CONFLICT", "Another Android profile may own the keyboard APK.")
            guard()
            if _selected(device, user) != previous:
                raise PhoneError("PAGE_CHANGED", "The keyboard selection changed before installation.", dispatched=False)
            self._record("pending:" + self.digest)
            try:
                # Modern PackageManager defaults to replacing existing apps. -R
                # closes the race between the read-only probe and installation.
                flags = ["-R"] if ime_user else []
                result = device.run(["install", *flags, "--user", user, str(apk)], "install_bound_ime", timeout=60)
            except PhoneError as exc:
                # A durable pending marker blocks blind adoption after a lost
                # reply. Legacy adapters without persistent sessions can only
                # reconcile immediately, while they still hold their context.
                if not self._marker and exc.code in TRANSIENT and _state(device, user, ime_user)[2]:
                    self.owner, _ = _identity(device, ime_user, self.size, self.digest)
                elif self._marker and exc.code == "ADB_ERROR" and "INSTALL_FAILED_" in str(exc):
                    self._marker.unlink(missing_ok=True)
                raise
            if b"Success" not in result.splitlines():
                raise PhoneError("IME_UNAVAILABLE", "Android refused the field-bound input method.")
            self.owner, proof = _identity(device, ime_user, self.size, self.digest)
            self._record(self.owner)
        return previous, enabled, proof

    def close(self):
        user, device = self.user, self.device
        try:
            if self.owner:
                previous, enabled, installed = _state(device, user, self.ime_user)
                if installed:
                    identity, _ = _identity(device, self.ime_user, self.size, self.digest)
                    if (identity != self.owner or previous == COMPONENT or enabled
                            or _state(device, user, self.ime_user) != (previous, False, True)):
                        raise PhoneError("IME_PACKAGE_CONFLICT", "The temporary keyboard changed or is now in use.")
                    removed = device.shell("pm", "uninstall", "--user", user, PACKAGE, operation="remove_bound_ime")
                    if (removed.strip() != "Success"
                            or _state(device, user, self.ime_user) != (previous, False, False)):
                        raise PhoneError("IME_RESTORE_FAILED", "Android did not remove the temporary input method.")
                if self._marker:
                    self._marker.unlink(missing_ok=True)
        except (PhoneError, OSError) as exc:
            raise PhoneError("IME_RESTORE_FAILED", "Check the temporary input method.",
                             helper=PACKAGE, user_id=user, cause=getattr(exc, "code", "HOST_IO_ERROR")) from exc
        finally:
            self._release()


@contextmanager
def bound_editor(device, editor):
    session = getattr(device, "ime_session", None)
    persistent = isinstance(session, ImeSession)
    if not persistent:
        session = ImeSession(device)
    changed = False
    previous = user = binding = None
    try:
        epoch = device.connection_epoch
        expected = ime_user_id()
        user = expected if expected is not None else device.current_user()

        def guard():
            require_ime_user(device, user, epoch)

        # Only a successfully used, per-user installation can skip rediscovery.
        # The live keyboard state and installed file identity are still read below.
        warm = bool(session.owner and session.user == user and session.ime_user and session.epoch == epoch)
        if expected is not None and not warm:
            guard()
        ime_user = session.ime_user if warm else ime_user_args(device, user)
        with as_file(files("phone_automation.assets").joinpath("bound-input.apk")) as apk:
            if not apk.is_file():
                raise PhoneError("IME_UNAVAILABLE", "The packaged field-bound input method is missing.")
            previous, enabled, proof = session.prepare(user, ime_user, apk, guard, epoch=epoch if warm else None)

        def require_keyboard(selected, active):
            try:
                state = _state(device, user, ime_user, epoch=epoch, proof=proof if active else None)
                if state != (selected, active, True):
                    raise PhoneError("PAGE_CHANGED", "The keyboard selection, activation or package changed.")
            except PhoneError as exc:
                exc.details["dispatched"] = False
                raise

        if previous != COMPONENT:
            if not enabled and not warm:
                deadline = time.monotonic() + 4
                while COMPONENT not in device.shell("ime", "list", *ime_user, "-a", "-s",
                                                    operation="discover_bound_ime").splitlines():
                    if time.monotonic() >= deadline:
                        raise PhoneError("IME_UNAVAILABLE", "The installed field-bound input method was not registered.")
                    time.sleep(.12)
            require_keyboard(previous, enabled)
            changed = True
            if not enabled:
                device.shell("ime", "enable", *ime_user, COMPONENT, operation="enable_bound_ime")
                require_keyboard(previous, True)
            device.shell("ime", "set", *ime_user, COMPONENT, operation="select_bound_ime")
        binding = _prepare(device, user, editor, guard=lambda: require_keyboard(COMPONENT, True))
        yield binding
        session.epoch = epoch
    except PhoneError as exc:
        if binding is None:
            exc.details["dispatched"] = False
        raise
    except OSError as exc:
        if binding is not None:
            raise
        raise PhoneError("IME_RESTORE_FAILED", "Cannot inspect temporary keyboard ownership.",
                         helper=PACKAGE, user_id=user, cause="HOST_IO_ERROR", dispatched=False) from exc
    finally:
        original_error = sys.exc_info()[1]
        try:
            if changed:
                current = _selected(device, user)
                if current == COMPONENT:
                    device.shell("ime", "set", *ime_user, previous, operation="restore_ime")
                    current = _selected(device, user)
                if current != previous:
                    raise PhoneError("IME_RESTORE_FAILED", "The keyboard selection changed during input.")
                if not enabled:
                    device.shell("ime", "disable", *ime_user, COMPONENT, operation="disable_bound_ime")
                if _state(device, user, ime_user) != (previous, enabled, True):
                    raise PhoneError("IME_RESTORE_FAILED", "Android did not restore the original keyboard state.")
            if not persistent or original_error is not None or not session.owner:
                session.close()
        except PhoneError as exc:
            # Never remove a keyboard without confirming it is no longer selected
            # and enabled. Retain the marker for the next operation to reconcile.
            session._release()
            receipt = {}
            if binding is not None and binding.acknowledged:
                receipt["acknowledged"] = True
            elif (binding is None or not binding._used or
                  isinstance(original_error, PhoneError) and original_error.details.get("dispatched") is False):
                receipt["dispatched"] = False
            raise PhoneError("IME_RESTORE_FAILED", "Check the original keyboard and temporary helper.",
                             previous_ime=previous, helper=PACKAGE, user_id=user, cause=exc.details.get("cause", exc.code),
                             original_error=original_error.as_dict() if isinstance(original_error, PhoneError) else None,
                             **receipt) from exc
