from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from tempfile import gettempdir
from uuid import uuid4

from filelock import FileLock, Timeout

from .adb import Device, EditorScope, device_identity
from .bound_input import expected_ime_user
from .contract import MUTATIONS, normalize_integers, validate
from .diagnostics import compact_error
from .errors import PhoneError, log, trace_id
from .frames import frame_point
from .journal import OperationJournal
from .models import Display, Element, Page, Selector, center
from .perception import Match, NeedsVision, Perception, ScrollContainer, inside, unique
from .recovery import observation_budget
from .snapshots import Snapshots
from .verification import (
    inserted,
    needs_native_value,
    observed_editor,
    same_editor,
    verify,
    visible_matches,
)

__all__ = ["ActionResult", "Runtime", "inserted", "needs_native_value", "observed_editor",
           "same_editor", "scroll_points"]


@dataclass
class ActionResult:
    action: str
    trace_id: str = field(default_factory=lambda: uuid4().hex)
    status: str = "failed"
    success: bool | None = False
    executed: bool | None = False
    error: dict | None = None
    before: dict | None = None
    after: dict | None = None
    target: dict | None = None
    evidence: str | None = None
    postcondition: dict | None = None
    text_verification: dict | None = None
    steps: list = field(default_factory=list)
    screenshots: dict = field(default_factory=dict)

    def bind(self, device):
        self._device, self._epoch = device, device.connection_epoch

    def ensure_connection(self):
        if hasattr(self, "_device") and self._device.connection_epoch != self._epoch:
            raise PhoneError("PAGE_CHANGED", "Connection reset during an action. Observe the device again.",
                             retryable=True)

    def public(self):
        return {k: v for k, v in vars(self).items() if not k.startswith("_")}

    def observe_after(self, page, *, raw=None):
        self._after_epoch = self._device.connection_epoch
        self.after = page.summary()
        self._after_display = page.display
        self._raw_snapshot = raw.summary() if raw is not None and raw is not page else None

    def dispatch(self, name, command, *, primary=True, **arguments):
        self.ensure_connection()
        previously_executed = self.executed is True
        step = {"operation": name, "acknowledged": None, **arguments}
        self.steps.append(step)
        if primary and not previously_executed:
            self.executed = None
        try:
            outcome = command()
        except PhoneError as exc:
            # A cleanup error can follow an acknowledged write. Losing that fact
            # here would also make the durable receipt ambiguous after restart.
            if exc.details.get("acknowledged") is True:
                step["acknowledged"] = True
                if primary:
                    self.executed = True
            elif exc.details.get("dispatched") is False or exc.code in {"APP_NOT_FOUND", "IME_UNAVAILABLE", "PAGE_CHANGED"}:
                step["acknowledged"] = False
                if primary and not previously_executed:
                    self.executed = False
            raise
        step["acknowledged"] = True
        if primary:
            self.executed = True
        return outcome


class Runtime:
    def __init__(self, perception: Perception):
        self.sense = perception
        self.device = perception.device
        identity = device_identity(self.device)
        key = sha256(identity.encode()).hexdigest()[:32]
        self.lock = FileLock(str(Path(gettempdir()) / f"phone-automation-{key}.lock"), timeout=10)
        self.snapshots = Snapshots(self.device)
        self.journal = OperationJournal(perception.artifacts, identity)

    def observe(self, since=None, *, require_window=False):
        try:
            with self.lock:
                base = self.snapshots.get(since) if since else None
                page = self.sense.ui.read()
                if require_window:
                    self.snapshots.clear()
                    page.require_foreground()
                    if not page.display.window_id or page.display.user_id is None:
                        raise PhoneError("WINDOW_IDENTITY_UNAVAILABLE",
                                         "Android did not identify the focused window and user.")
                return self.snapshots.publish(page.summary(), base, display=page.display)
        except Timeout as exc:
            raise PhoneError("DEVICE_BUSY", "Another action is using this device.", retryable=True) from exc

    def execute(self, action: str, params: dict, *, origin: Display | None = None, origin_epoch=None) -> dict:
        r = ActionResult(action)
        started = time.monotonic()
        token = trace_id.set(r.trace_id)
        try:
            if action not in MUTATIONS:
                raise PhoneError("INVALID_ARGUMENT", f"Unknown mutation {action}.")
            validate(params, MUTATIONS[action])
            params = normalize_integers(params)
            editor = params.get("expect", {}).get("editor", {})
            if action == "set_text" and editor.get("text", params["text"]) != params["text"]:
                raise PhoneError("INVALID_ARGUMENT", "set_text must verify the complete value being written.")
            # Do not let a second caller mistake another worker's ongoing write
            # for an operation that has never been sent.
            try:
                lease = self.lock.acquire(blocking=False)
            except Timeout:
                if op_id := params.get("operation_id"):
                    saved = self.journal.lookup_request(op_id, action, params)
                    if saved is not None:
                        r.status = saved["status"]
                        return saved
                try:
                    lease = self.lock.acquire()
                except Timeout:
                    if op_id:
                        saved = self.journal.lookup_request(op_id, action, params)
                        if saved is not None:
                            r.status = saved["status"]
                            return saved
                    raise
            with lease:
                return self._execute_locked(r, params, origin, origin_epoch)
        except Timeout:
            r.error = PhoneError("DEVICE_BUSY", "Another action is using this device.", retryable=True).as_dict()
        except PhoneError as exc:
            r.error = exc.as_dict()
        finally:
            log.info("trace=%s serial=%s action=%s status=%s error=%s steps=%d elapsed_ms=%.0f",
                     r.trace_id, self.device.serial, action, r.status, r.error["code"] if r.error else "-",
                     len(r.steps), (time.monotonic() - started) * 1000)
            trace_id.reset(token)
        return r.public()

    def _execute_locked(self, r, params, origin, origin_epoch):
        operation_id = params.get("operation_id")
        if operation_id:
            saved = self.journal.begin(operation_id, r.action, params, r.trace_id)
            if saved is not None:
                r.status = saved["status"]
                return saved
        base = None
        try:
            if "snapshot" in params:
                base = self.snapshots.get(params["snapshot"])
            self._run(r, params, origin, origin_epoch)
            if getattr(r, "_evidence_screen", None) is not None:
                self._capture(r, "after", r._evidence_screen)
        except Exception as exc:  # noqa: BLE001 - keep the receipt even on an unknown driver failure
            # Preserve the dispatch receipt even if a driver/plugin throws after writing.
            if not isinstance(exc, PhoneError):
                log.exception("trace=%s unexpected action failure", r.trace_id)
                exc = PhoneError("INTERNAL_ERROR", f"Unexpected {type(exc).__name__} during action.")
            r.error = exc.as_dict()
            if r.executed is not False:
                r.success, r.status = None, "unverified"
            if isinstance(exc, NeedsVision) and not r.steps:
                # The vision request already contains the exact frame and page.
                # A second capture adds latency and may depict a different screen.
                details = r.error["details"]
                r.after = details["page"]
                if path := details.get("vision_request", {}).get("screenshot"):
                    r.screenshots["after"] = path
            elif exc.code == "ELEMENT_NOT_FOUND" and not r.steps and not params.get("capture"):
                r.after = r.before
            elif r.before and "elements" in r.before and exc.code not in {
                    "DEVICE_DISCONNECTED", "DEVICE_UNAUTHORIZED", "STALE_SNAPSHOT", "PAGE_CHANGED", "USER_CHANGED",
                    "EDITOR_WINDOW_CHANGED", "OBSERVATION_TIMEOUT"}:
                try:
                    r.observe_after(self.sense.ui.read())
                    self._capture(r, "after")
                except Exception as observation_error:  # noqa: BLE001 - diagnostic reads cannot replace dispatch evidence
                    r.error["details"]["observation_error"] = (
                        observation_error.as_dict() if isinstance(observation_error, PhoneError)
                        else {"code": "INTERNAL_ERROR"})

        result = r.public()
        if operation_id:
            result.update(operation_id=operation_id, replayed=False, operation_state="finished")
            try:
                self.journal.finish(operation_id, result)
            except PhoneError as exc:
                result.update(operation_state="in_doubt", journal_error=exc.as_dict())

        lost_observation = (r.after is not None and "elements" in r.after and
                            getattr(r, "_after_epoch", getattr(r, "_epoch", None)) != self.device.connection_epoch)
        if r.steps or base is not None or lost_observation:
            self.snapshots.clear()
        if lost_observation:
            result["observation_invalidated"] = True
        response = params.get("response", "compact" if base else "full")
        if response != "full":
            result["error"] = compact_error(result["error"])
            if r.before and "fingerprint" in r.before:
                result["before"] = {"fingerprint": r.before["fingerprint"]}
            if lost_observation:
                result["after"] = None
            elif r.after and "elements" in r.after:
                result["after"] = self.snapshots.publish(r.after, base if response == "delta" else None,
                                                         display=getattr(r, "_after_display", None),
                                                         raw=getattr(r, "_raw_snapshot", None),
                                                         native_text=getattr(r, "_native_text", None))
        return result

    def _capture(self, r, name, screen=None):
        if name == "after" and (r.error or {}).get("details", {}).get("budget_exhausted"):
            return
        if name not in r.screenshots:
            try:
                if name == "after" and screen is None:
                    screen = getattr(r, "_evidence_screen", None)
                r.screenshots[name] = (screen or self.device.screen()).save(self.sense.artifacts)
            except Exception as exc:
                if name != "after":
                    raise
                r.capture_error = (exc.as_dict() if isinstance(exc, PhoneError)
                                   else PhoneError("ARTIFACT_ERROR", f"After capture failed: {type(exc).__name__}").as_dict())

    def _wake(self, r, p):
        # This recovery path must also work when the UI service is down.
        r.before = self.device.health()
        r.bind(self.device)
        if r.before["awake"] is not True:
            r.dispatch("press_key", lambda: self.device.key("WAKEUP"), key="WAKEUP")
        end = time.monotonic() + p.get("timeout", 4.0)
        attempt = 0
        while True:
            r.after = self.device.health() if r.steps else r.before
            if r.before.get("user_id") != r.after.get("user_id"):
                raise PhoneError("USER_CHANGED", "Android user changed during wakeup.")
            r.ensure_connection()
            if r.before.get("connection_epoch") != r.after.get("connection_epoch"):
                raise PhoneError("PAGE_CHANGED", "Connection reset during wakeup.")
            if r.after["awake"] is True:
                r.status, r.success, r.evidence = "verified", True, "display_awake"
                return
            if time.monotonic() >= end:
                raise PhoneError("NO_CONFIRMATION", "Could not confirm an awake display.")
            self.sense.pause(attempt, end)
            attempt += 1

    def _run(self, r, p, origin, origin_epoch):
        if r.action == "press_key" and p["key"] == "WAKEUP" and not (p.get("expect") or p.get("capture")):
            self._wake(r, p)
            return
        bound = self.snapshots.get(p["snapshot"]) if "ref" in p else None
        guard = bound.guard if bound and r.action == "tap" else None
        deferred = guard and not p.get("capture") and not bound.native_text
        before = self.sense.ui.read_for_guarded_tap(guard) if deferred else self.sense.ui.read()
        # A provisional XML dump has not independently confirmed the active window.
        # Retain the actual base observation until the shell validates its signature.
        r.before = bound.summary if deferred else before.summary()
        if origin and (before.display != origin or (origin_epoch is not None and self.device.connection_epoch != origin_epoch)):
            raise PhoneError("PAGE_CHANGED", "The element handle belongs to a different display.", retryable=True)
        r.bind(self.device)
        target = None
        if bound:
            bound.require(p["snapshot"], self.device.connection_epoch)
            node = bound.resolve(p["ref"], before)
            if bound.native_text and not p.get("capture"):
                before = bound.confirm_correction(self.sense, before)
                node = bound.resolve(p["ref"], before)
            before.guard_point(center(node.bounds), node)
            target = Match(node, before, ["snapshot", "uiautomator2"])
            fields = {k: getattr(node, k) for k in ("resource_id", "class_name", "description") if getattr(node, k)}
            if not node.password and node.text and not node.editable:
                fields["text"] = node.text
            if (r.action in {"set_checked", "set_text", "editor_action", "input_text"}
                    and (not fields or len(before.native_matches(Selector(**fields))) != 1)):
                raise PhoneError("AMBIGUOUS_TARGET", "Use a scoped selector for this editor or switch.")
            p = {**p, "selector": fields}
        if r.action == "scroll_to":
            with observation_budget(p.get("timeout", 10.0)):
                self._scroll_to(r, p, before)
            return
        if r.action == "set_checked":
            self._set_checked(r, p, before)
            return
        if "selector" in p:
            target = target or self.sense.find(Selector(**p["selector"]), before)
            before = target.page
            if origin and before.display != origin:
                raise PhoneError("PAGE_CHANGED", "The target window changed during lookup.", retryable=True)
            if not guard:
                r.before = before.summary()
            r.target = {**target.element.public(), "route": target.route}
            if target.element.enabled is False:
                raise PhoneError("ELEMENT_DISABLED", "The target control is disabled.")
        if p.get("capture") or (target and target.screen):
            self._capture(r, "before", target.screen if target else None)
        # Native setText resolves a live, unique selector before writing. Coordinate actions
        # still need a fresh bounds/visual guard immediately before dispatch.
        if p.get("capture") and (bound or not target or r.action == "set_text"):
            if guard and not bound.native_text:
                before = self.sense.ui.read_for_guarded_tap(guard)
            else:
                before = self._after_capture(r, before)
            if bound:
                before = bound.confirm_correction(self.sense, before)
                node = self.snapshots.get(p["snapshot"]).resolve(p["ref"], before)
                before.guard_point(center(node.bounds), node)
                target = Match(node, before, target.route)
        if target and not bound and not (r.action == "set_text" and target.screen is None and target.element.editable):
            target = self.sense.guard(target, Selector(**p["selector"]))
            before = target.page
            r.before = before.summary()
            r.target = {**target.element.public(), "route": target.route}
        r.ensure_connection()
        expected = dict(p.get("expect", {}))
        if r.action in {"set_text", "input_text", "editor_action", "swipe", "scroll"}:
            before.require_foreground()
        if "editor" in expected and target and target.element.password:
            raise PhoneError("INVALID_ARGUMENT", "A password field cannot provide editor evidence.")
        editor = None
        editor_state = None
        editor_scope = None
        user = None
        closing_pids = set()
        if r.action == "tap":
            point = center(target.element.bounds) if target else (p["x"], p["y"])
            if "frame" in p:
                point = frame_point(self.sense, p["frame"], point, before.display, guard=p.get("frame_guard"))
            self._point(point, before)
            if target is None and "frame" not in p:
                before.guard_point(point)
            if guard:
                r.dispatch("tap", lambda: self.device.guarded_tap(guard, *point), point=list(point),
                           method="window_guard")
                r.before = before.summary()
            else:
                r.dispatch("tap", lambda: self.device.tap(*point), point=list(point))
        elif r.action in ("swipe", "scroll"):
            if r.action == "scroll":
                region = target.element.bounds if target else (0, 0, *before.display.size)
                start, end = scroll_points(region, p["direction"])
            else:
                start, end = p["start"], p["end"]
            self._point(start, before)
            self._point(end, before)
            owner = target.element if target and target.element.source == "uiautomator2" else None
            before.guard_point(tuple(start), scope=owner)
            before.guard_point(tuple(end), scope=owner)
            duration = p.get("duration_ms", 400)
            r.dispatch("swipe", lambda: self.device.swipe(start, end, duration),
                       start=list(start), end=list(end), duration_ms=duration)
        elif r.action == "set_text":
            if p.get("selector", {}).get("within"):
                editor_scope = EditorScope.from_page(before, target.element, Selector(**p["selector"]))
            editor = self._replace_text(r, before, target, p, editor_scope)
        elif r.action in {"input_text", "editor_action"} and target:
            query = Selector(**p["selector"])
            if target.element.source != "uiautomator2":
                raise PhoneError("EDITOR_IDENTITY_UNAVAILABLE", "A targeted input session requires a native editor.")
            if query.within:
                editor_scope = EditorScope.from_page(before, target.element, query)
            editor, editor_state = self._bound_action(r, before, target, query, p, editor_scope)
        elif r.action == "input_text":
            editor = self._focus(r, before, target, expected)
            if "editor" in expected and (not editor or editor.password):
                raise PhoneError("INVALID_ARGUMENT", "No readable field for editor verification.")
            initial_editor = editor
            if editor and not editor.password and needs_native_value(p["text"]):
                editor = replace(editor, text=self.device.editor_text(editor))
            with expected_ime_user(before.display.user_id):
                r.dispatch("input_text", lambda: self.device.input_text(
                    p["text"], **input_guard(before.display),
                    confirm_editor=lambda: self._confirm_focus(r, before, initial_editor)),
                           method="adb_input", character_count=len(p["text"]))
        elif r.action == "editor_action":
            editor = self._focus(r, before, target, {})
            with expected_ime_user(before.display.user_id):
                options = {"confirm_editor": lambda: self._confirm_focus(r, before, editor)} if isinstance(self.device, Device) else {}
                r.dispatch("editor_action", lambda: self.device.editor_action(p["action"], editor, before.display, **options),
                           editor_action=p["action"])
        elif r.action == "press_key":
            if p["key"] == "HOME" and not expected:
                expected["package"] = self.device.component().split("/")[0]
                if self.device.display() != before.display:
                    raise PhoneError("PAGE_CHANGED", "The active window changed during HOME resolution.",
                                     dispatched=False, retryable=True)
            r.dispatch("press_key", lambda: self.device.key(p["key"]), key=p["key"])
        elif r.action == "launch_app":
            expected.setdefault("package", p["package"])
            if "activity" in p and expected["package"] == p["package"]:
                expected.setdefault("activity", p["activity"])
            r.dispatch("launch_app", lambda: self.device.launch(p["package"], p.get("activity"),
                                                                expected_user=before.display.user_id),
                       package=p["package"], activity=p.get("activity"))
        elif r.action == "close_app":
            user = self.device.current_user()
            if before.display.user_id is not None and str(before.display.user_id) != user:
                raise PhoneError("USER_CHANGED", "The Android user changed before closing the package.")
            if before.display.package == p["package"]:
                closing_pids = self.device.main_pids(p["package"], user)
            r.dispatch("close_app", lambda: self.device.stop(p["package"], user), package=p["package"], user_id=user)
        elif r.action == "open_link":
            command, component = self.device.link_intent(p.get("uri"), p.get("settings_action"), p.get("package"),
                                                         expected_user=before.display.user_id)
            pkg, activity = component.split("/", 1)
            expected.setdefault("package", pkg)
            if expected["package"] == pkg and "element" not in expected:
                expected.setdefault("activity", activity)
            r.dispatch("open_link", lambda: self.device.shell(*command, operation="open_link"), component=component)
        if expected:
            r.postcondition = {"requested": expected}
        verify(self.sense, r, p, before, expected, editor, user=user, closing_pids=closing_pids,
                     editor_scope=editor_scope, editor_state=editor_state)
        # An unsuccessful visual query already recorded the exact image on which
        # it failed. Do not take an unrelated diagnostic screenshot afterwards.
        last = (r.error or {}).get("details", {}).get("last_observation", {})
        handoff = last.get("details", {}).get("vision_request", {})
        if p.get("capture") or (target and target.screen) or (
                r.status in {"unverified", "failed"} and not handoff.get("screenshot")):
            self._capture(r, "after")

    @staticmethod
    def _point(point, page):
        if not inside(point, (0, 0, *page.display.size)):
            raise PhoneError("OUT_OF_BOUNDS", "Coordinate lies outside the current display.", size=page.display.size)

    def _after_capture(self, r, before):
        """A potentially slow screenshot never authorizes the next mutation."""
        fresh = self.sense.ui.read()
        r.ensure_connection()
        if (before.display.user_id is not None and fresh.display.user_id != before.display.user_id):
            raise PhoneError("USER_CHANGED", "Android user changed during capture.", dispatched=False)
        if fresh.display != before.display or fresh.fingerprint != before.fingerprint:
            raise PhoneError("PAGE_CHANGED", "Window or target changed during capture.",
                             retryable=True, dispatched=False)
        return fresh

    def _set_checked(self, r, p, before):
        query = Selector(**p["selector"])
        desired = p["checked"]
        if not before.display.shows_package(before.display.package):
            raise PhoneError("PAGE_CHANGED", "The target app does not own the focused window.", retryable=True)
        matches = visible_matches(before, query)
        if matches is None:
            raise PhoneError("TARGET_UNCONFIRMED", "No unique foreground scope for the toggle.")
        target = unique(matches)
        if target is None:
            raise PhoneError("ELEMENT_NOT_FOUND", "No visible native control matches the toggle selector.")
        r.target = {**target.public(), "route": ["uiautomator2"]}
        if (target.source != "uiautomator2" or target.checkable is not True
                or type(target.checked) is not bool or not target.class_name):
            raise PhoneError("CHECKED_STATE_UNAVAILABLE", "The control must expose a native checkable state.")
        expected = p.get("expect", {})
        r.postcondition = {"requested": expected, "checked": {"selector": query.fields(), "expected": desired,
                                                               "observed": target.checked}}
        if p.get("capture"):
            self._capture(r, "before")
            before = self._after_capture(r, before)
            if "ref" in p:
                snapshot = self.snapshots.get(p["snapshot"])
                before = snapshot.confirm_correction(self.sense, before)
                target = snapshot.resolve(p["ref"], before)
            elif target not in (visible_matches(before, query) or []):
                raise PhoneError("PAGE_CHANGED", "Switch changed during capture.", dispatched=False)
        if target.checked == desired and not (expected or p.get("capture") or p.get("recheck") or before.loading):
            # The current, locked, unique native observation already proves the
            # requested state. No cached page and no toggle action are involved.
            before.guard_point(center(target.bounds), target)
            r.ensure_connection()
            r.observe_after(before)
            r.status, r.success, r.evidence = "verified", True, "checked_state_already_satisfied"
            return
        if target.checked != desired:
            # This is a native scoped click with a checked-state condition. A sibling
            # sharing its bounds does not identify the target; the selector does.
            if any(e.visible and e.bounds and not before.owns(e)
                   and inside(center(target.bounds), e.bounds) for e in before.elements):
                raise PhoneError("PAGE_CHANGED", "A foreign window covers the selected switch.", retryable=True)
            if target.enabled is not True or target.clickable is not True:
                raise PhoneError("NOT_ACTIONABLE", "The toggle must be enabled and clickable to change state.")
            r.dispatch("click", lambda: self.device.click_if_checked(target, query, before),
                       method="uiautomator2.click", from_checked=target.checked, to_checked=desired)

        def checked_now(page, _screen):
            current = visible_matches(page, query) if page.display == before.display else None
            observed = None
            if current is not None and len(current) == 1:
                node = current[0]
                if (node.source == target.source and node.package == target.package and node.checkable is True
                        and node.class_name == target.class_name and node.resource_id == target.resource_id):
                    observed = node.checked
            r.postcondition["checked"]["observed"] = observed
            return observed is desired

        verify(self.sense, r, p, before, expected, None, required=checked_now)
        if r.success:
            r.evidence = "checked_state_observed" if r.executed else "checked_state_already_satisfied"
        if p.get("capture") or not r.success:
            self._capture(r, "after")

    def _scroll_to(self, r, p, before):
        before.require_foreground()
        query = Selector(**p["selector"])
        scope = Selector(**p["container"]) if "container" in p else None
        direction = p.get("direction", "down")
        limit = p.get("max_swipes", 6)
        until = time.monotonic() + p.get("timeout", 10)
        page, at_end, original = before, False, None
        if p.get("capture"):
            self._capture(r, "before")
            page = self._after_capture(r, before)
        for index in range(limit + 1):
            r.ensure_connection()
            r.observe_after(page)
            if page.display != before.display:
                raise PhoneError("PAGE_CHANGED", "The foreground window changed while scrolling.", retryable=True)
            containers = page.native_matches(scope) if scope else [
                e for e in page.elements if e.visible and e.bounds and e.scrollable
                and e.package == page.display.package and page.owns(e)]
            container = unique(containers)
            if container is None or container.enabled is False:
                raise PhoneError("ELEMENT_NOT_FOUND", "No enabled scroll container was found.")
            identity = (container.package, container.class_name, container.resource_id, container.bounds)
            if original is not None and original != identity:
                raise PhoneError("PAGE_CHANGED", "The scroll container changed.", retryable=True)
            original = identity
            scroll_scope = ScrollContainer(container, scope)
            pos = next(i for i, node in enumerate(page.elements) if node is container)
            children = [e for e in page.scoped(query) if page.in_container(e, pos)]
            hit = unique([e for e in children if query.matches(e)])
            if hit:
                page.guard_point(center(hit.bounds), hit)
            route = ["uiautomator2"]
            visual = None
            if hit is None and self._needs_visual_scroll(query, container, children):
                try:
                    visual = self.sense.find(query, page, deadline=until, container=scroll_scope)
                except PhoneError as exc:
                    if exc.code not in {"ELEMENT_NOT_FOUND", "VISION_REQUIRED"}:
                        raise
                    if not at_end and index < limit and time.monotonic() < until:
                        fresh = self.sense.ui.read()
                        if fresh.display != page.display or fresh.fingerprint != page.fingerprint:
                            raise PhoneError("PAGE_CHANGED", "The page changed after visual lookup.", retryable=True)
                        scroll_scope.index(fresh)
                        page = fresh
                else:
                    if visual.page.display != before.display:
                        raise PhoneError("PAGE_CHANGED", "Window changed while locating the scroll target.", retryable=True)
                    if visual.screen is not None and not p.get("expect"):
                        visual = self.sense.guard(visual, query, deadline=until)
                    hit, route = visual.element, visual.route
                    r.observe_after(visual.page)
            if hit:
                r.target = {**hit.public(), "route": route}
                r.postcondition = {"requested": p.get("expect", {}), "scroll_target": r.target, "swipes": index}
                if p.get("expect"):
                    still_visible = self._scroll_verifier(r, before, query, scroll_scope, visual, route, until)
                    verify(self.sense, r, {**p, "timeout": max(0, until-time.monotonic())}, before, p["expect"],
                           None, required=still_visible)
                else:
                    r.status, r.success, r.evidence = "verified", True, "target_visible_in_container"
                break
            if at_end or index == limit or time.monotonic() >= until:
                code = "SCROLL_END" if at_end else "SCROLL_LIMIT"
                r.error = PhoneError(code, "Target was not observed within the scroll boundary.", swipes=index).as_dict()
                r.status, r.success = "failed", False
                break
            at_end = self._scroll_step(r, container, direction, page, scope)
            page = self.sense.ui.read()
        if p.get("capture") or not r.success:
            self._capture(r, "after")

    def _scroll_verifier(self, r, before, query, scope, visual, route, until):
        def still_visible(current, screen):
            if current.display != before.display:
                return False
            if visual is not None and visual.screen is not None:
                self.sense.guard(visual, query, current_page=current, current_screen=screen, deadline=until)
                return True
            index = scope.index(current)
            found = unique([e for e in current.native_matches(query) if current.in_container(e, index)])
            if found:
                current.guard_point(center(found.bounds), found)
                r.target = {**found.public(), "route": route}
                r.postcondition["scroll_target"] = r.target
            return found is not None

        return still_visible

    @staticmethod
    def _needs_visual_scroll(query, container, children):
        if query.hint:
            return True
        if not query.text:
            return False
        if query.within or not any(e.text or e.description for e in children):
            return True
        # A canvas can share a viewport with native labels. Ordinary labelled rows stay native.
        canvases = {"android.view.View", "android.view.SurfaceView", "android.view.TextureView", "android.webkit.WebView"}
        return any(e.class_name in canvases or (e.class_name == "android.widget.ImageView" and not e.description)
                   or (e.class_name and not e.class_name.startswith(("android.", "androidx.")))
                   for e in [container, *children])

    def _scroll_step(self, r, container, direction, page, scope):
        if container.scrollable and container.resource_id:
            start, end = scroll_points(container.bounds, direction)
            page.guard_point(start, scope=container)
            page.guard_point(end, scope=container)
            from uiautomator2 import Selector as NativeSelector
            selector = NativeSelector(resourceId=container.resource_id, packageName=container.package,
                                      className=container.class_name, scrollable=True, enabled=True)
            count = self.device.rpc_once("count", [selector])
            if type(count) is not int or count < 0:
                raise PhoneError("UI_RPC_ERROR", "Invalid native scroll container count.", dispatched=False)
            if count == 0:
                raise PhoneError("PAGE_CHANGED", "The scroll container disappeared.", retryable=True)
            if count == 1:
                if self.device.display() != page.display:
                    raise PhoneError("PAGE_CHANGED", "Window changed before scrolling.", retryable=True)
                method = "scrollForward" if direction in {"down", "right"} else "scrollBackward"
                def scroll():
                    more = self.device.rpc_once(method, [selector, direction in {"up", "down"}, 32])
                    if type(more) is not bool:
                        raise PhoneError("UI_RPC_ERROR", "The scroll receipt was invalid.")
                    return more
                try:
                    return not r.dispatch(method, scroll, direction=direction)
                except PhoneError as exc:
                    if exc.code != "UI_METHOD_UNSUPPORTED":
                        raise
        fresh = self.sense.ui.read()
        available = fresh.native_matches(scope) if scope else [
            e for e in fresh.elements if e.visible and e.scrollable
            and e.package == fresh.display.package and fresh.owns(e)]
        current = unique(available)
        if (fresh.display != page.display or current is None or current.enabled is False or
                (current.package, current.resource_id, current.class_name, current.bounds) !=
                (container.package, container.resource_id, container.class_name, container.bounds)):
            raise PhoneError("PAGE_CHANGED", "The container moved before the coordinate swipe.", retryable=True)
        start, end = scroll_points(container.bounds, direction)
        fresh.guard_point(start, scope=current)
        fresh.guard_point(end, scope=current)
        r.dispatch("swipe", lambda: self.device.swipe(start, end, 350), start=list(start), end=list(end))
        return False

    def _replace_text(self, r, page, target, p, scope):
        value = p["text"]
        match_text = None
        if target and target.element.source == "uiautomator2":
            editor = target.element
            if not editor.editable:
                raise PhoneError("NOT_EDITABLE", "The selected native control is not editable.")
            query = p["selector"]
            match_text = query.get("text")
            if set(query) - {"within"} == {"hint"} and query["hint"] == editor.text:
                match_text = editor.text
        else:
            editor = self._focus(r, page, target, {})
        selector_options = {"match_text": match_text}
        if scope is not None:
            selector_options["scope"] = scope
        try:
            r.dispatch("set_text", lambda: self.device.set_text(editor, value, page.display, **selector_options),
                       method="uiautomator2.set_text", character_count=len(value))
            return editor
        except PhoneError as exc:
            if exc.code != "SET_TEXT_UNSUPPORTED" or exc.details.get("dispatched") is not False:
                raise
            if scope is not None:
                raise PhoneError("EDITOR_SCOPE_UNSUPPORTED", "The input method cannot address the requested container.",
                                 dispatched=False) from exc
        fresh = self.sense.ui.read()
        current = observed_editor(editor, fresh, baseline=page)
        query = Selector(**p["selector"]) if target else None
        if (fresh.display != page.display or current is None or current.enabled is False or editor.password
                or current.text != editor.text or current.description != editor.description
                or current.bounds != editor.bounds or not current.bounds
                or (query and fresh.native_matches(query) != [current])
                or (target is None and not current.focused)):
            raise PhoneError("PAGE_CHANGED", "The original editor could not be confirmed for fallback.", retryable=True)
        if not current.focused:
            fresh.guard_point(center(current.bounds), current)
            current = self._focus(r, fresh, Match(current, fresh, ["uiautomator2"]), {})
            focused = self.sense.ui.read()
            if (focused.display != page.display or not query or focused.native_matches(query) != [current]
                    or current.description != editor.description or current.text != editor.text):
                raise PhoneError("PAGE_CHANGED", "Editor changed while focusing for fallback.", retryable=True)
        def confirm_editor():
            # The IME switch can change focus without changing the activity.
            latest = self.sense.ui.read()
            r.ensure_connection()
            confirmed = observed_editor(current, latest, baseline=fresh)
            if (latest.display != page.display or not confirmed or not confirmed.focused
                    or confirmed.enabled is False or confirmed.text != current.text
                    or confirmed.bounds != current.bounds or confirmed.description != current.description
                    or (query and latest.native_matches(query) != [confirmed])):
                raise PhoneError("PAGE_CHANGED", "The replacement editor changed during keyboard setup.",
                                 retryable=True, dispatched=False)

        options = input_guard(page.display)
        if isinstance(self.device, Device) or query or page.display.user_id is not None:
            options["confirm_editor"] = confirm_editor
        with expected_ime_user(page.display.user_id):
            r.dispatch("set_text", lambda: self.device.input_text(value, **options, replace_editor=current),
                       method="adb_ime.set_text", character_count=len(value))
        return editor

    def _bound_action(self, r, before, target, query, params, scope):
        original = target.element
        focused = self._focus(r, before, target, {})
        if not self._same_draft(original, focused):
            raise PhoneError("PAGE_CHANGED", "The requested draft changed while acquiring focus.",
                             retryable=True, dispatched=False)
        # Pin the real input connection first. Once its ticket is issued, re-check the
        # full selector against the *focused* native node. Switching editors invalidates
        # the ticket on Android even if both editors have the same package and view ID.
        with expected_ime_user(before.display.user_id), self.device.bound_editor(focused) as binding:
            page = self.sense.ui.read()
            bound_user = getattr(binding, "user", None)
            if (before.display.user_id is not None and isinstance(bound_user, (str, int))
                    and str(bound_user) != str(before.display.user_id)):
                raise PhoneError("USER_CHANGED", "The bound input belongs to a different user.", dispatched=False)
            current = unique(page.native_matches(query))
            if (page.display != before.display or not page.display.shows_package(original.package) or not current
                    or not current.editable or not current.focused or current.enabled is False
                    or not self._same_draft(original, current)
                    or page.owner_path(current) != before.owner_path(original)
                    or (scope and not scope.parent_indexes(page, original.package).intersection(current.ancestors))):
                raise PhoneError("PAGE_CHANGED", "The focused editor no longer matches the original selector.",
                                 retryable=True, dispatched=False)
            if "ref" in params:
                proof = self.snapshots.get(params["snapshot"]).native_text
                if proof:
                    confirmed = observed_editor(proof.editor, page, proof.scope)
                    if not confirmed or not self._same_draft(proof.editor, confirmed):
                        raise PhoneError("STALE_SNAPSHOT", "The corrected field moved during focus.", dispatched=False)
                    if replace(proof, editor=confirmed).read(self.device) != proof.value:
                        raise PhoneError("STALE_SNAPSHOT", "The corrected field changed during focus.", dispatched=False)
            if r.action == "input_text":
                value = params["text"]
                if not current.password and needs_native_value(value):
                    current = replace(current, text=self.device.editor_text(current, scope=scope))
                r.dispatch("input_text", lambda: binding.commit(text=value), method="bound_ime.commit_text",
                           character_count=len(value))
            else:
                action = params["action"]
                r.dispatch("editor_action", lambda: binding.commit(action=action), method="bound_ime.editor_action",
                           editor_action=action)
            snapshot = None
            editor_expectation = params.get("expect", {}).get("editor", {})
            if r.action == "input_text" and editor_expectation:
                read_state = getattr(binding, "editor_state", None)
                if callable(read_state):
                    candidate = read_state()
                    if (isinstance(candidate, tuple) and len(candidate) == 3
                            and isinstance(candidate[0], str)
                            and all(type(value) is int and value >= 0 for value in candidate[1:])):
                        snapshot = candidate
            # Keep the original ancestor indices for comparing later snapshots
            # even if the IME added new top-level nodes ahead of this window.
            return replace(original, text=current.text), snapshot

    @staticmethod
    def _same_draft(original, current):
        return (same_editor(original, current) and original.text == current.text
                and original.bounds == current.bounds and current.enabled is not False)

    def _confirm_focus(self, r, before, original):
        page = self.sense.ui.read()
        r.ensure_connection()
        current = observed_editor(original, page, baseline=before)
        if (before.display != page.display or not current or not current.focused
                or not self._same_draft(original, current)):
            raise PhoneError("PAGE_CHANGED", "The focused editor changed before dispatch.",
                             retryable=True, dispatched=False)

    def _focus(self, r, before: Page, target: Match | None, expected: dict) -> Element | None:
        if target and target.element.source == "uiautomator2" and target.element.editable is False:
            raise PhoneError("NOT_EDITABLE", "The selected native control is not editable.")
        page = before
        if target and not target.element.focused:
            point = center(target.element.bounds)
            before.guard_point(point, target.element if target.element.source == "uiautomator2" else None)
            r.dispatch("focus", lambda: self.device.tap(*point), primary=False, point=list(point))
            page = self.sense.ui.read()
        until = time.monotonic() + 1.5
        attempt = 0
        while True:
            if page.display != before.display:
                raise PhoneError("PAGE_CHANGED", "The active window changed while acquiring focus.", retryable=True)
            editors = [e for e in page.elements if e.visible and e.focused and e.editable
                       and e.enabled is not False and page.owns(e)]
            if target:
                editors = [e for e in editors if same_editor(target.element, e)]
            if len(editors) == 1:
                if (target and target.element.source == "uiautomator2"
                        and before.owner_path(target.element) != page.owner_path(editors[0])):
                    raise PhoneError("PAGE_CHANGED", "The editor moved to another branch while acquiring focus.",
                                     retryable=True, dispatched=False)
                return editors[0]
            if target and target.screen and expected and not any(e.focused and e.editable for e in page.elements):
                return None  # a visually located custom editor needs an explicit observable postcondition
            if time.monotonic() >= until:
                raise PhoneError("NO_FOCUSED_EDITOR", "Could not confirm focus on the intended input field.")
            self.sense.pause(attempt, until)
            attempt += 1
            page = self.sense.ui.read()


def input_guard(display):
    guard = {"expected_package": display.package}
    if display.user_id is not None:
        guard["expected_display"] = display
    return guard


def scroll_points(bounds, direction):
    x1, y1, x2, y2 = bounds
    x, y = center(bounds)
    dx, dy = (x2 - x1) // 4, (y2 - y1) // 4
    if direction in {"up", "down"}:
        start, end = (x, y + dy), (x, y - dy)
    else:
        start, end = (x + dx, y), (x - dx, y)
    return (end, start) if direction in {"up", "left"} else (start, end)
