"""Query Android's PackageManager using the bundled standalone DEX."""
from __future__ import annotations

import json
from base64 import b64encode
from importlib.resources import as_file, files
from threading import Lock
from uuid import uuid4

from .adb import Device
from .contract import APP_QUERY, validate
from .errors import PhoneError, log, trace_id

MAIN_CLASS = "dev.phoneautomation.tools.PackageQuery"


def query_apps(device: Device, *, name: str | None = None, package: str | None = None, session=None) -> dict:
    params = {key: value for key, value in (("name", name), ("package", package)) if value is not None}
    validate(params, APP_QUERY)
    mode, value = next(iter(params.items()), ("launchable", None))
    android_user = device.shell("am", "get-current-user", operation="current_user")
    if not (android_user.isascii() and android_user.isdecimal()):
        raise PhoneError("APP_QUERY_FAILED", "Could not determine the foreground Android user.")
    args = [android_user, mode]
    if value is not None:
        args.append(b64encode(value.strip().encode("utf-8")).decode("ascii"))

    deployment = session if session is not None else PackageQuerySession(device)
    try:
        output = deployment.run(args)
    finally:
        if session is None:
            deployment.close()
    try:
        apps = json.loads(output)
    except ValueError as exc:
        raise PhoneError("APP_QUERY_INVALID_RESPONSE", "The DEX did not return valid JSON.") from exc
    if not isinstance(apps, list) or any(
        not isinstance(app, dict)
        or not isinstance(app.get("name"), str)
        or not isinstance(app.get("package"), str)
        or not isinstance(app.get("launchable"), bool)
        or not isinstance(app.get("launcher_names"), list)
        for app in apps
    ):
        raise PhoneError("APP_QUERY_INVALID_RESPONSE", "The DEX returned an invalid app list.")
    return {"mode": mode, "user_id": int(android_user), "count": len(apps), "apps": apps}


class PackageQuerySession:
    def __init__(self, device):
        self.device = device
        self.remote = None
        self.ready = False
        self.lock = Lock()

    def run(self, args):
        with self.lock:
            try:
                if not self.ready:
                    with as_file(files("phone_automation.assets").joinpath("package-query.dex")) as dex:
                        if not dex.is_file():
                            raise FileNotFoundError(dex)
                        self.remote = self.remote or f"/data/local/tmp/phone-automation-packages-{uuid4().hex}.dex"
                        self.device.run(["push", str(dex), self.remote], "push_package_query")
                        self.device.shell("chmod", "0444", self.remote, operation="protect_package_query")
                        self.ready = True
                return self.device.shell("env", f"CLASSPATH={self.remote}", "app_process", "/system/bin",
                                         MAIN_CLASS, *args, operation="query_apps")
            except (ModuleNotFoundError, OSError) as exc:
                raise PhoneError("APP_QUERY_ASSET_MISSING", "Could not load the packaged DEX.") from exc
            except PhoneError as exc:
                self._remove()
                if exc.code == "ADB_ERROR":
                    raise PhoneError("APP_QUERY_FAILED", f"Package query failed: {exc}", cause=exc.code) from exc
                raise

    def close(self):
        with self.lock:
            self._remove(report=True)

    def _remove(self, *, report=False):
        self.ready = False
        if self.remote is None:
            return
        try:
            self.device.shell("rm", "-f", self.remote, operation="remove_package_query")
            self.remote = None
        except PhoneError as exc:
            log.warning("trace=%s serial=%s package_query_cleanup=%s remote=%s",
                        trace_id.get(), self.device.serial, exc.code, self.remote)
            if report:
                # Keep the path on this owner so another close can retry.
                raise PhoneError("APP_QUERY_CLEANUP_FAILED", "Could not remove the package query DEX.",
                                 serial=self.device.serial, remote=self.remote, cause=exc.code,
                                 retryable=True) from exc
