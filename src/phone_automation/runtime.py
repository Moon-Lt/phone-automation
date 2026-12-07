from __future__ import annotations

from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from tempfile import gettempdir
import time
from uuid import uuid4

from filelock import FileLock, Timeout

from .adb import EditorScope
from .contract import MUTATIONS, validate
from .errors import PhoneError, log, trace_id
from .frames import frame_point
from .models import Display, Element, Page, Selector, center
from .perception import Match, Perception, ScrollContainer, inside, unique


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

    def dispatch(self, name, command, *, primary=True, **arguments):
        previously_executed = self.executed is True
        step = {"operation": name, "acknowledged": None, **arguments}
        self.steps.append(step)
        if primary and not previously_executed:
            self.executed = None
        try:
            outcome = command()
        except PhoneError as exc:
            if exc.details.get("dispatched") is False or exc.code in {"APP_NOT_FOUND", "IME_UNAVAILABLE", "PAGE_CHANGED"}:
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
        key = sha256(self.device.serial.encode()).hexdigest()[:32]
        self.lock = FileLock(str(Path(gettempdir()) / f"phone-automation-{key}.lock"), timeout=10)

    def execute(self, action: str, params: dict, *, origin: Display | None = None) -> dict:
        r = ActionResult(action)
        started = time.monotonic()
        token = trace_id.set(r.trace_id)
        try:
            if action not in MUTATIONS:
                raise PhoneError("INVALID_ARGUMENT", f"Unknown mutation {action}.")
            validate(params, MUTATIONS[action])
            with self.lock:
                try:
                    self._run(r, params, origin)
                except PhoneError as exc:
                    r.error = exc.as_dict()
                    if r.executed is not False:
                        r.success, r.status = None, "unverified"
                    if r.before and exc.code not in {"DEVICE_DISCONNECTED", "DEVICE_UNAUTHORIZED"}:
                        try:
                            r.after = self.sense.ui.read().summary()
                            self._capture(r, "after")
                        except PhoneError as observation_error:
                            r.error["details"]["observation_error"] = observation_error.as_dict()
        except Timeout:
            r.error = PhoneError("DEVICE_BUSY", "Another action is using this device.", retryable=True).as_dict()
        except PhoneError as exc:
            r.error = exc.as_dict()
        finally:
            log.info("trace=%s serial=%s action=%s status=%s error=%s steps=%d elapsed_ms=%.0f",
                     r.trace_id, self.device.serial, action, r.status, r.error["code"] if r.error else "-",
                     len(r.steps), (time.monotonic() - started) * 1000)
            trace_id.reset(token)
        return vars(r)

    def _capture(self, r, name, screen=None):
        if name not in r.screenshots:
            r.screenshots[name] = (screen or self.device.screen()).save(self.sense.artifacts)

    def _run(self, r, p, origin):
        before = self.sense.ui.read()
        r.before = before.summary()
        if origin and (before.display.package, before.display.activity) != (origin.package, origin.activity):
            raise PhoneError("PAGE_CHANGED", "The element handle belongs to a different activity.", retryable=True)
        if r.action == "scroll_to":
            self._scroll_to(r, p, before)
            return
        if r.action == "set_checked":
            self._set_checked(r, p, before)
            return
        target = None
        if "selector" in p:
            target = self.sense.find(Selector(**p["selector"]), before)
            before = target.page
            r.before = before.summary()
            r.target = {**target.element.public(), "route": target.route}
            if target.element.enabled is False:
                raise PhoneError("ELEMENT_DISABLED", "The target control is disabled.")
        if p.get("capture") or (target and target.screen):
            self._capture(r, "before", target.screen if target else None)
        # Native setText resolves a live, unique selector before writing. Coordinate actions
        # still need a fresh bounds/visual guard immediately before dispatch.
        if target and not (r.action == "set_text" and target.screen is None and target.element.editable):
            target = self.sense.guard(target, Selector(**p["selector"]))
            before = target.page
            r.before = before.summary()
            r.target = {**target.element.public(), "route": target.route}
        expected = dict(p.get("expect", {}))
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
            r.dispatch("tap", lambda: self.device.tap(*point), point=list(point))
        elif r.action in ("swipe", "scroll"):
            if r.action == "scroll":
                region = target.element.bounds if target else (0, 0, *before.display.size)
                start, end = scroll_points(region, p["direction"])
            else:
                start, end = p["start"], p["end"]
            self._point(start, before)
            self._point(end, before)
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
            if editor and not editor.password and needs_native_value(p["text"]):
                editor = replace(editor, text=self.device.editor_text(editor))
            r.dispatch("input_text", lambda: self.device.input_text(p["text"], expected_package=before.display.package),
                       method="adb_input", character_count=len(p["text"]))
        elif r.action == "editor_action":
            editor = self._focus(r, before, target, {})
            r.dispatch("editor_action", lambda: self.device.editor_action(p["action"], editor, before.display),
                       editor_action=p["action"])
        elif r.action == "press_key":
            if p["key"] == "HOME" and not expected:
                expected["package"] = self.device.component().split("/")[0]
            r.dispatch("press_key", lambda: self.device.key(p["key"]), key=p["key"])
        elif r.action == "launch_app":
            expected.setdefault("package", p["package"])
            if "activity" in p and expected["package"] == p["package"]:
                expected.setdefault("activity", p["activity"])
            r.dispatch("launch_app", lambda: self.device.launch(p["package"], p.get("activity")),
                       package=p["package"], activity=p.get("activity"))
        elif r.action == "close_app":
            user = self.device.current_user()
            if before.display.package == p["package"]:
                closing_pids = self.device.main_pids(p["package"], user)
            r.dispatch("close_app", lambda: self.device.stop(p["package"], user), package=p["package"], user_id=user)
        elif r.action == "open_link":
            command, component = self.device.link_intent(p.get("uri"), p.get("settings_action"), p.get("package"))
            pkg, activity = component.split("/", 1)
            expected.setdefault("package", pkg)
            if expected["package"] == pkg and "element" not in expected:
                expected.setdefault("activity", activity)
            r.dispatch("open_link", lambda: self.device.shell(*command, operation="open_link"), component=component)
        if expected:
            r.postcondition = {"requested": expected}
        self._verify(r, p, before, expected, editor, user=user, closing_pids=closing_pids,
                     editor_scope=editor_scope, editor_state=editor_state)
        if p.get("capture") or (target and target.screen) or r.status in {"unverified", "failed"}:
            self._capture(r, "after")

    @staticmethod
    def _point(point, page):
        if not inside(point, (0, 0, *page.display.size)):
            raise PhoneError("OUT_OF_BOUNDS", "Coordinate lies outside the current display.", size=page.display.size)

    def _set_checked(self, r, p, before):
        query = Selector(**p["selector"])
        desired = p["checked"]
        if not before.display.shows_package(before.display.package):
            raise PhoneError("PAGE_CHANGED", "The target app does not own the focused window.", retryable=True)
        matches = self._visible_matches(before, query)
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
        if target.checked != desired:
            if target.enabled is not True or target.clickable is not True:
                raise PhoneError("NOT_ACTIONABLE", "The toggle must be enabled and clickable to change state.")
            r.dispatch("click", lambda: self.device.click_if_checked(target, query, before),
                       method="uiautomator2.click", from_checked=target.checked, to_checked=desired)

        def checked_now(page, _screen):
            current = self._visible_matches(page, query) if page.display == before.display else None
            observed = None
            if current is not None and len(current) == 1:
                node = current[0]
                if (node.source == target.source and node.package == target.package and node.checkable is True
                        and node.class_name == target.class_name and node.resource_id == target.resource_id):
                    observed = node.checked
            r.postcondition["checked"]["observed"] = observed
            return observed is desired

        self._verify(r, p, before, expected, None, required=checked_now)
        if r.success:
            r.evidence = "checked_state_observed" if r.executed else "checked_state_already_satisfied"
        if p.get("capture") or not r.success:
            self._capture(r, "after")

    def _scroll_to(self, r, p, before):
        query = Selector(**p["selector"])
        scope = Selector(**p["container"]) if "container" in p else None
        direction = p.get("direction", "down")
        limit = p.get("max_swipes", 6)
        until = time.monotonic() + p.get("timeout", 10)
        page, at_end, original = before, False, None
        if p.get("capture"):
            self._capture(r, "before")
        for index in range(limit + 1):
            r.after = page.summary()
            if page.display != before.display:
                raise PhoneError("PAGE_CHANGED", "The foreground window changed while scrolling.", retryable=True)
            containers = page.native_matches(scope) if scope else [
                e for e in page.elements if e.visible and e.bounds and e.scrollable and e.package == page.display.package]
            container = unique(containers)
            if container is None or container.enabled is False:
                raise PhoneError("ELEMENT_NOT_FOUND", "No enabled scroll container was found.")
            identity = (container.package, container.class_name, container.resource_id, container.bounds)
            if original is not None and original != identity:
                raise PhoneError("PAGE_CHANGED", "The scroll container changed.", retryable=True)
            original = identity
            scroll_scope = ScrollContainer(container, scope)
            pos = next(i for i, node in enumerate(page.elements) if node is container)
            children = [e for e in page.scoped(query) if e is not container and e.visible and e.bounds
                        and (pos in e.ancestors or (not e.ancestors and inside(center(e.bounds), container.bounds)))]
            hit = unique([e for e in children if query.matches(e) and inside(center(e.bounds), container.bounds)])
            route = ["uiautomator2"]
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
                        visual = self.sense.guard(visual, query)
                    hit, route = visual.element, visual.route
                    r.after = visual.page.summary()
            if hit:
                r.target = {**hit.public(), "route": route}
                r.postcondition = {"requested": p.get("expect", {}), "scroll_target": r.target, "swipes": index}
                if p.get("expect"):
                    def still_visible(current, screen):
                        if current.display != before.display:
                            return False
                        if hit.source != "uiautomator2":
                            self.sense.guard(visual, query, current_page=current, current_screen=screen)
                            return True
                        pos_now = scroll_scope.index(current)
                        found = unique([e for e in current.native_matches(query) if
                            (pos_now in e.ancestors or not e.ancestors) and inside(center(e.bounds), container.bounds)])
                        if found:
                            r.target = {**found.public(), "route": route}
                            r.postcondition["scroll_target"] = r.target
                        return found is not None
                    self._verify(r, {**p, "timeout": max(0, until-time.monotonic())}, before, p["expect"],
                                 None, required=still_visible)
                else:
                    r.status, r.success, r.evidence = "verified", True, "target_visible_in_container"
                break
            if at_end or index == limit or time.monotonic() >= until:
                code = "SCROLL_END" if at_end else "SCROLL_LIMIT"
                r.error = PhoneError(code, "Target was not observed within the scroll boundary.", swipes=index).as_dict()
                r.status, r.success = "failed", False
                break
            if self.device.display() != page.display:
                raise PhoneError("PAGE_CHANGED", "Window changed before scrolling.", retryable=True)
            at_end = self._scroll_step(r, container, direction, page, scope)
            page = self.sense.ui.read()
        if p.get("capture") or not r.success:
            self._capture(r, "after")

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
            from uiautomator2 import Selector as NativeSelector
            selector = NativeSelector(resourceId=container.resource_id, packageName=container.package,
                                      className=container.class_name, scrollable=True, enabled=True)
            count = self.device.rpc_once("count", [selector])
            if type(count) is not int or count < 0:
                raise PhoneError("UI_RPC_ERROR", "Invalid native scroll container count.", dispatched=False)
            if count == 0:
                raise PhoneError("PAGE_CHANGED", "The scroll container disappeared.", retryable=True)
            if count == 1:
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
            e for e in fresh.elements if e.visible and e.scrollable and e.package == fresh.display.package]
        current = unique(available)
        if (fresh.display != page.display or current is None or current.enabled is False or
                (current.package, current.resource_id, current.class_name, current.bounds) !=
                (container.package, container.resource_id, container.class_name, container.bounds)):
            raise PhoneError("PAGE_CHANGED", "The container moved before the coordinate swipe.", retryable=True)
        start, end = scroll_points(container.bounds, direction)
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
        current = observed_editor(editor, fresh)
        if (fresh.display != page.display or current is None or current.enabled is False or editor.password
                or current.text != editor.text or (target is None and not current.focused)):
            raise PhoneError("PAGE_CHANGED", "The original editor could not be confirmed for fallback.", retryable=True)
        if not current.focused:
            current = self._focus(r, fresh, Match(current, fresh, ["uiautomator2"]), {})
        r.dispatch("set_text", lambda: self.device.input_text(value, expected_package=page.display.package, replace_editor=current),
                   method="adb_ime.set_text", character_count=len(value))
        return editor

    def _bound_action(self, r, before, target, query, params, scope):
        original = self._focus(r, before, target, {})
        # Pin the real input connection first. Once its ticket is issued, re-check the
        # full selector against the *focused* native node. Switching editors invalidates
        # the ticket on Android even if both editors have the same package and view ID.
        with self.device.bound_editor(original) as binding:
            page = self.sense.ui.read()
            current = unique(page.native_matches(query))
            if (page.display != before.display or not page.display.shows_package(original.package) or not current
                    or not current.editable or not current.focused or current.enabled is False
                    or not same_editor(original, current) or current.description != original.description
                    or (scope and not scope.parent_indexes(page, original.package).intersection(current.ancestors))):
                raise PhoneError("PAGE_CHANGED", "The focused editor no longer matches the original selector.",
                                 retryable=True, dispatched=False)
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
            return current, snapshot

    def _focus(self, r, before: Page, target: Match | None, expected: dict) -> Element | None:
        if target and target.element.source == "uiautomator2" and target.element.editable is False:
            raise PhoneError("NOT_EDITABLE", "The selected native control is not editable.")
        page = before
        if target and not target.element.focused:
            point = center(target.element.bounds)
            r.dispatch("focus", lambda: self.device.tap(*point), primary=False, point=list(point))
            page = self.sense.ui.read()
        until = time.monotonic() + 1.5
        while True:
            editors = [e for e in page.elements if e.visible and e.focused and e.editable and e.enabled is not False]
            if target:
                editors = [e for e in editors if same_editor(target.element, e)]
            if len(editors) == 1:
                return editors[0]
            if target and target.screen and expected and not any(e.focused and e.editable for e in page.elements):
                return None  # a visually located custom editor needs an explicit observable postcondition
            if time.monotonic() >= until:
                raise PhoneError("NO_FOCUSED_EDITOR", "Could not confirm focus on the intended input field.")
            time.sleep(self.sense.poll)
            page = self.sense.ui.read()

    def _verify(self, r, p, before, expected, editor, *, user=None, required=None, closing_pids=None,
                editor_scope=None, editor_state=None):
        until = time.monotonic() + p.get("timeout", 4.0)
        last_problem = None
        previous_match = None
        exact = r.action == "set_text"
        check_field = exact or (r.action == "input_text" and editor and not editor.password)
        query = Selector(**expected["element"]) if "element" in expected else None
        missing = Selector(**expected["gone"]) if "gone" in expected else None
        if (query and query.resource_id and not (query.within or query.text or query.hint)
                and not before.native_matches(query)):
            # For purely native targets the next full snapshot is useful once they appear.
            self.sense.ui.wait_native(query, max(0, until - time.monotonic()))
        while True:
            page = self.sense.ui.read()
            text_ok = True
            if check_field:
                text_ok, page = self._observe_text(r, editor, before, page, p["text"], exact=exact,
                                                   scope=editor_scope, editor_expectation=expected.get("editor"),
                                                   editor_state=editor_state)
            r.after = page.summary()
            evidence = None
            if expected:
                try:
                    context_ok = text_ok and self._context_matches(expected, page, before)
                    hit = None
                    if context_ok and missing:
                        if (page.native_matches(missing)
                                and self.sense.ui.wait_native(missing, max(0, until-time.monotonic()), gone=True) is True):
                            page = self.sense.ui.read()
                            if check_field:
                                text_ok, page = self._observe_text(r, editor, before, page, p["text"], exact=exact,
                                                                   scope=editor_scope, editor_expectation=expected.get("editor"),
                                                                   editor_state=editor_state)
                            r.after = page.summary()
                        context_ok = text_ok and page.confirms_absence(missing) and self._context_matches(expected, page, before)
                    if context_ok and query:
                        if not page.native_matches(query) and query.resource_id and not query.within:
                            remaining = max(0, until-time.monotonic())
                            waited = self.sense.ui.wait_native(query, min(0.22, remaining) if query.text or query.hint else remaining)
                            if waited is True:
                                page = self.sense.ui.read()
                        hit = self.sense.find(query, page, deadline=until)
                        if check_field:
                            text_ok, page = self._observe_text(r, editor, before, hit.page, p["text"], exact=exact,
                                                               scope=editor_scope, editor_expectation=expected.get("editor"),
                                                               editor_state=editor_state)
                        else:
                            page = hit.page
                        r.after = page.summary()
                        context_ok = text_ok and self._context_matches(expected, page, before)
                        if expected.get("package") and hit.element.package and hit.element.package != expected["package"]:
                            context_ok = False
                        if missing and not page.confirms_absence(missing):
                            context_ok = False
                    # Native waits and visual lookup can advance the page. All property
                    # and count evidence must come from the final verification snapshot.
                    native_ok = self._native_expectations(page, expected, r.postcondition)
                    if context_ok and native_ok and (required is None or required(page, hit.screen if hit else None)):
                        evidence = "postcondition_observed"
                        if hit:
                            r.postcondition.update(element=hit.element.public(), route=hit.route)
                            if hit.screen:
                                self._capture(r, "after", hit.screen)
                except PhoneError as exc:
                    if exc.code not in {"VISION_REQUIRED", "ELEMENT_NOT_FOUND", "PAGE_LOADING", "PAGE_UNSTABLE", "PAGE_CHANGED"}:
                        raise
                    if last_problem is None or exc.code != "PAGE_UNSTABLE":
                        last_problem = exc
            elif required is not None:
                if required(page, None):
                    evidence = "postcondition_observed"
            elif check_field:
                if text_ok:
                    evidence = "exact_text_in_target_editor" if exact else "text_observed_in_target_editor"
            elif r.action != "close_app" and page.changed_from(before):
                # Two observations avoid reporting an animation frame as a settled navigation.
                if previous_match == page.fingerprint:
                    r.status, r.success, r.evidence = "observed_change", None, "page_fingerprint_changed"
                    return
                previous_match = page.fingerprint
            else:
                previous_match = None
            if r.action == "close_app" and (not expected or evidence):
                package = p["package"]
                background = bool(page.display.package and page.display.package != package)
                stopped = background and self.device.is_stopped(package, user)
                evidence = "package_stopped" if stopped else None
                # Android may start the underlying activity in a new process as it tears
                # down a stacked WebView. Confirm that specific restart before stopping it.
                if background and not stopped and closing_pids and time.monotonic() < until:
                    current_pids = self.device.main_pids(package, user)
                    if (current_pids and current_pids.isdisjoint(closing_pids)
                            and self.device.current_user() == user and self.device.display() == page.display):
                        closing_pids = None
                        r.dispatch("close_app", lambda: self.device.stop(package, user), package=package,
                                   user_id=user, reason="new_background_process", pids=sorted(current_pids))
            scope_uncertain = (evidence and r.action == "editor_action" and editor_scope
                               and editor_left_scope(editor, before, page, editor_scope))
            if evidence and not scope_uncertain:
                r.status, r.success, r.evidence = "verified", True, evidence
                return
            remaining = until - time.monotonic()
            if remaining <= 0:
                if scope_uncertain:
                    r.status, r.success, r.evidence = "unverified", None, evidence
                    r.postcondition["editor_scope_confirmed"] = False
                    r.error = PhoneError("EDITOR_IDENTITY_UNCONFIRMED",
                                         "The requested result appeared, but the editor at its previous position "
                                         "could not be confirmed in the original scope.").as_dict()
                    return
                break
            time.sleep(min(self.sense.poll, remaining))
        if exact and r.text_verification and not r.text_verification["matched"]:
            r.status, r.success = "unverified", None
            r.error = PhoneError("TEXT_NOT_VERIFIED", "The complete value was not confirmed in the target editor.").as_dict()
        elif expected or required is not None or r.action == "close_app":
            details = {"expect": expected}
            if last_problem:
                details["last_observation"] = last_problem.as_dict()
            r.error = PhoneError("POSTCONDITION_TIMEOUT", "The requested end state was not observed.", **details).as_dict()
            r.status, r.success = "failed", False
        else:
            r.status, r.success = "unverified", None
            r.error = PhoneError("NO_CONFIRMATION", "The action was sent. No conclusive effect was observed.").as_dict()

    def _observe_text(self, r, editor, before, page, value, *, exact, scope=None, editor_expectation=None,
                      editor_state=None):
        r.text_verification = {"matched": False, "source": None}
        if (not editor or editor.password or before.display.activity != page.display.activity
                or not page.display.shows_package(editor.package)):
            return False, page
        current = observed_editor(editor, page, scope)
        if not current or current.password:
            return False, page
        source, text = "ui_hierarchy", current.text
        expected_text = editor_expectation.get("text") if editor_expectation else None
        if needs_native_value(value) or (editor_expectation and needs_native_value(expected_text or text)):
            try:
                text = self.device.editor_text(current, scope=scope) if scope else self.device.editor_text(current)
            except PhoneError as exc:
                if exc.code in {"PAGE_CHANGED", "AMBIGUOUS_TARGET", "SET_TEXT_UNSUPPORTED"}:
                    return False, page
                raise
            source = "uiautomator2.get_text"
            if text != current.text:
                # The final page and any extra element expectation should see the actual value.
                page = replace(page, elements=[replace(e, text=text) if e is current else e for e in page.elements])
        # The app can rewrite the field after the temporary IME takes its snapshot.
        # Its cursor offsets are meaningful only for the value they were measured on.
        selection = None
        if editor_state is not None and editor_state[0] == text:
            selection = editor_state[1:]
            source = "bound_input_connection"
        matched = (text == expected_text if expected_text is not None
                   else text == value if exact else inserted(editor.text, text, value))
        expected_start = editor_expectation.get("selection_start") if editor_expectation else None
        expected_end = editor_expectation.get("selection_end") if editor_expectation else None
        if expected_start is not None and expected_end is not None:
            if selection is None:
                matched = False
            else:
                matched = matched and selection == (expected_start, expected_end)
        r.text_verification = {"matched": matched, "source": source, "observed_length": len(text)}
        if expected_text is not None:
            r.text_verification["expected_length"] = len(expected_text)
        if selection is not None:
            r.text_verification["observed_selection"] = list(selection)
        if expected_start is not None and expected_end is not None:
            r.text_verification["expected_selection"] = [expected_start, expected_end]
        return matched, page

    @staticmethod
    def _context_matches(expected, page, before):
        package = expected.get("package")
        if package and not page.display.shows_package(package):
            return False
        activity = expected.get("activity")
        if activity and page.display.activity != (page.display.package + activity if activity.startswith(".") else activity):
            return False
        if expected.get("changed") and not page.changed_from(before):
            return False
        return True

    @staticmethod
    def _visible_matches(page, selector):
        if not page.has_foreground_tree:
            return None
        package = page.display.focused_package
        visible = [(i, e) for i, e in enumerate(page.elements)
                   if e.visible and e.bounds and e.package == package]
        if selector.within:
            scopes = page.scope_indexes(selector.within)
            label = selector.within.get("contains_text")
            if label:
                scopes &= {i for index, node in visible if node.text == label and not node.password
                           for i in (*node.ancestors, index)}
            containers = [i for i, _ in visible if i in scopes]
            if len(containers) != 1:
                return None
            visible = [(i, e) for i, e in visible if containers[0] in e.ancestors]
        return [e for _, e in visible if selector.matches(e)]

    @staticmethod
    def _native_expectations(page, expected, postcondition):
        matched = True
        if attribute := expected.get("attributes"):
            nodes = Runtime._visible_matches(page, Selector(**attribute["selector"]))
            if nodes is None or len(nodes) != 1:
                matched = False
                postcondition["attributes"] = {"matches": None if nodes is None else len(nodes)}
            else:
                requested = attribute["values"]
                actual = {key: getattr(nodes[0], key) for key in requested}
                postcondition["attributes"] = actual
                matched = actual == requested
        if count := expected.get("count"):
            nodes = Runtime._visible_matches(page, Selector(**count["selector"]))
            actual_count = None if nodes is None else len(nodes)
            postcondition["count"] = {"selector": count["selector"], "observed": actual_count,
                                      "expected": count["equals"], "domain": "visible_focused_package"}
            matched = matched and actual_count == count["equals"]
        return matched


def same_editor(original: Element, candidate: Element) -> bool:
    if original.package and original.package != candidate.package:
        return False
    if original.resource_id:
        return original.resource_id == candidate.resource_id and original.class_name == candidate.class_name
    return bool(original.bounds and candidate.bounds and inside(center(original.bounds), candidate.bounds) and
                (not original.class_name or original.class_name == candidate.class_name))


def editor_left_scope(original, before, page, scope):
    if not original.resource_id or page.display != before.display:
        return False
    matches = [e for e in page.elements if e.visible and e.editable and e.bounds == original.bounds
               and same_editor(original, e)]
    return len(matches) == 1 and observed_editor(original, page, scope) is None


def observed_editor(original: Element, page: Page, scope: EditorScope | None = None) -> Element | None:
    parents = scope.parent_indexes(page, original.package) if scope else None
    matches = [e for e in page.elements if e.visible and e.editable and same_editor(original, e)
               and (parents is None or parents.intersection(e.ancestors))]
    if original.description and (scope or len(matches) > 1):
        matches = [e for e in matches if e.description == original.description]
    if len(matches) > 1 and not scope:
        matches = [e for e in matches if e.bounds == original.bounds]
    return matches[0] if len(matches) == 1 else None


def needs_native_value(value: str) -> bool:
    # UIAutomator2's XML dumper can replace a surrogate pair with two literal dots.
    return ".." in value or any(ord(ch) > 0xffff or (ord(ch) < 32 and ch not in "\t\n\r") for ch in value)


def inserted(before: str, after: str, text: str) -> bool:
    if before == after:
        return False
    start = after.find(text)
    while start >= 0:
        left, right = after[:start], after[start + len(text):]
        if before.startswith(left) and before.endswith(right) and len(left) + len(right) <= len(before):
            return True
        start = after.find(text, start + 1)
    return False


def scroll_points(bounds, direction):
    x1, y1, x2, y2 = bounds
    x, y = center(bounds)
    dx, dy = (x2 - x1) // 4, (y2 - y1) // 4
    if direction in {"up", "down"}:
        start, end = (x, y + dy), (x, y - dy)
    else:
        start, end = (x + dx, y), (x - dx, y)
    return (end, start) if direction in {"up", "left"} else (start, end)
