"""Verify a dispatched action using one coherent, foreground observation at a time."""
from __future__ import annotations

import time
from dataclasses import dataclass, replace

from .adb import EditorScope
from .editor_popup import observe_after_write
from .errors import PhoneError
from .models import Element, Page, Selector, center
from .perception import VisionMissCache, inside
from .recovery import observation_budget


@dataclass(frozen=True)
class NativeText:
    """A value restored from getText when the XML representation was lossy."""
    editor: Element
    value: str
    scope: EditorScope | None

    def read(self, device):
        if self.scope:
            return device.editor_text(self.editor, scope=self.scope)
        return device.editor_text(self.editor)


def verify(sense, r, p, before, expected, editor, **options):
    """Do not let a slow transport or reconnect restart the verification timer."""
    try:
        with observation_budget(p.get("timeout", 4.0)):
            _verify(sense, r, p, before, expected, editor, **options)
    except PhoneError as exc:
        if exc.code != "OBSERVATION_TIMEOUT":
            raise
        r.status, r.success = "unverified", None
        code = "POSTCONDITION_TIMEOUT" if expected or options.get("required") else "NO_CONFIRMATION"
        r.error = PhoneError(code, "Verification ran out of observation time.", expect=expected,
                             budget_exhausted=True, cause=exc.code).as_dict()


def _verify(sense, r, p, before, expected, editor, *, user=None, required=None, closing_pids=None,
            editor_scope=None, editor_state=None):
    until = time.monotonic() + p.get("timeout", 4.0)
    last_problem = None
    misses = VisionMissCache()
    previous_match = None
    exact = r.action == "set_text"
    check_field = exact or (r.action == "input_text" and editor and not editor.password)
    if "editor" in expected and not check_field:
        raise PhoneError("EDITOR_IDENTITY_UNCONFIRMED", "No readable editor for this condition.")
    query = Selector(**expected["element"]) if "element" in expected else None
    missing = Selector(**expected["gone"]) if "gone" in expected else None
    if (not p.get("recover_editor_popup") and query and query.native_only and not query.within and not before.native_matches(query)
            and time.monotonic() < until):
        # For purely native targets the next full snapshot is useful once they appear.
        sense.ui.wait_native(query, max(0, until - time.monotonic()))

    def sample(current):
        # Every condition is evaluated on the same final observation. A native
        # wait or visual lookup can replace the page more than once per attempt.
        _verify_owner(r, before, current)
        matched = True
        r._native_text = None
        raw = None
        if check_field:
            matched, current, raw = _observe_text(
                sense, r, editor, before, current, p["text"], exact=exact,
                scope=editor_scope, editor_expectation=expected.get("editor"), editor_state=editor_state,
            )
        r.observe_after(current, raw=raw)
        return matched, current

    attempt = 0
    while True:
        if attempt and time.monotonic() >= until:
            break
        if not attempt and exact and p.get("recover_editor_popup") and r.executed is True:
            current = observe_after_write(sense, r, before, editor, until)
        else:
            current = sense.ui.read()
        text_ok, page = sample(current)
        evidence = None
        if expected:
            try:
                context_ok = text_ok and _context_matches(expected, page, before)
                hit = None
                if context_ok and missing:
                    remaining = until - time.monotonic()
                    if (page.native_matches(missing) and remaining > 0
                            and sense.ui.wait_native(missing, remaining, gone=True) is True):
                        text_ok, page = sample(sense.ui.read())
                    context_ok = text_ok and page.confirms_absence(missing) and _context_matches(expected, page, before)
                if not context_ok:
                    misses.take()
                if context_ok and query:
                    if (query.resource_id and not query.within and not page.native_matches(query)
                            and time.monotonic() < until):
                        remaining = max(0, until-time.monotonic())
                        waited = sense.ui.wait_native(query, min(0.22, remaining) if query.text or query.hint else remaining)
                        if waited is True:
                            text_ok, page = sample(sense.ui.read())
                    hit = sense.find(query, page, deadline=until, misses=misses)
                    if hit.screen is not None:
                        hit = sense.guard(hit, query, deadline=until)
                    if hit.page is not page:
                        text_ok, page = sample(hit.page)
                        if text_ok and hit.screen is not None and r.text_verification and (
                                r.text_verification["source"] == "uiautomator2.get_text" or r._native_text):
                            # A late native read must fall between two observations
                            # of the same visual target, not follow both images.
                            hit = sense.guard(hit, query, current_page=hit.page, deadline=until)
                    context_ok = text_ok and _context_matches(expected, page, before)
                    if expected.get("package") and hit.element.package and hit.element.package != expected["package"]:
                        context_ok = False
                    if missing and not page.confirms_absence(missing):
                        context_ok = False
                # Native waits and visual lookup can advance the page. All property
                # and count evidence must come from the final verification snapshot.
                native_ok = _native_expectations(page, expected, r.postcondition)
                if context_ok and native_ok and (required is None or required(page, hit.screen if hit else None)):
                    evidence = "postcondition_observed"
                    if hit:
                        r.postcondition.update(element=hit.element.public(), route=hit.route)
                        if hit.screen:
                            r._evidence_screen = hit.screen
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
            stopped = background and sense.device.is_stopped(package, user)
            evidence = "package_stopped" if stopped else None
            # Android may start the underlying activity in a new process as it tears
            # down a stacked WebView. Confirm that specific restart before stopping it.
            if background and not stopped and closing_pids and time.monotonic() < until:
                current_pids = sense.device.main_pids(package, user)
                if (current_pids and current_pids.isdisjoint(closing_pids)
                        and sense.device.current_user() == user and sense.device.display() == page.display):
                    closing_pids = None
                    r.dispatch("close_app", lambda pkg=package: sense.device.stop(pkg, user), package=package,
                               user_id=user, reason="new_background_process", pids=sorted(current_pids))
        scope_uncertain = (evidence and r.action == "editor_action" and editor_scope
                           and editor_left_scope(editor, before, page, editor_scope))
        if evidence and not scope_uncertain:
            r.ensure_connection()
            r.status, r.success, r.evidence = "verified", True, evidence
            return
        remaining = until - time.monotonic()
        if remaining <= 0:
            break
        sense.pause(attempt, until, repeated_miss=misses.repeated)
        attempt += 1
    if scope_uncertain:
        r.status, r.success, r.evidence = "unverified", None, evidence
        r.postcondition["editor_scope_confirmed"] = False
        r.error = PhoneError("EDITOR_IDENTITY_UNCONFIRMED",
                             "The requested result appeared, but the editor at its previous position "
                             "could not be confirmed in the original scope.").as_dict()
    elif exact and r.text_verification and not r.text_verification["matched"]:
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


def _observe_text(sense, r, editor, before, page, value, *, exact, scope=None, editor_expectation=None,
                  editor_state=None):
    raw = None
    r.text_verification = {"matched": False, "source": None}
    if (not editor or editor.password or before.display != page.display
            or not page.display.shows_package(editor.package)):
        return False, page, None
    current = observed_editor(editor, page, scope, baseline=before)
    if not current or current.password:
        return False, page, None
    source, text = "ui_hierarchy", current.text
    expected_text = editor_expectation.get("text") if editor_expectation else None
    if needs_native_value(value) or (editor_expectation and needs_native_value(expected_text or text)):
        try:
            text = NativeText(current, current.text, scope).read(sense.device)
        except PhoneError as exc:
            if exc.code in {"PAGE_CHANGED", "AMBIGUOUS_TARGET", "SET_TEXT_UNSUPPORTED"}:
                return False, page, None
            raise
        # A native read may race an update in the same window. Never splice a
        # later value into an older tree, even for non-editor conditions.
        fresh = sense.ui.read()
        _verify_owner(r, before, fresh)
        if (fresh.display != page.display or fresh.fingerprint != page.fingerprint
                or observed_editor(editor, fresh, scope, baseline=before) != current):
            return False, fresh, None
        page = fresh
        source = "uiautomator2.get_text"
        if text != current.text:
            raw = page
            r._native_text = NativeText(current, text, scope)
            page = replace(page, elements=[replace(e, text=text) if e == current else e for e in page.elements])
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
    return matched, page, raw


def _verify_owner(r, before, page):
    r.ensure_connection()
    if before.display.user_id is not None and page.display.user_id != before.display.user_id:
        raise PhoneError("USER_CHANGED", "Cannot verify this action for a different or unknown Android user.")


def _context_matches(expected, page, before):
    if not page.display.package or not page.display.shows_package(page.display.package):
        return False
    package = expected.get("package")
    if package and not page.display.shows_package(package):
        return False
    activity = expected.get("activity")
    if activity and page.display.activity != (page.display.package + activity if activity.startswith(".") else activity):
        return False
    return not expected.get("changed") or page.changed_from(before)


def visible_matches(page, selector):
    if not page.has_foreground_tree or not page.display.shows_package(page.display.package):
        return None
    package = page.display.focused_package
    visible = [(i, e) for i, e in enumerate(page.elements)
               if e.visible and e.bounds and e.package == package and page.owns(e)]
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


def _native_expectations(page, expected, postcondition):
    matched = True
    if attribute := expected.get("attributes"):
        nodes = visible_matches(page, Selector(**attribute["selector"]))
        if nodes is None or len(nodes) != 1:
            matched = False
            postcondition["attributes"] = {"matches": None if nodes is None else len(nodes)}
        else:
            requested = attribute["values"]
            actual = {key: getattr(nodes[0], key) for key in requested}
            postcondition["attributes"] = actual
            matched = actual == requested
    if count := expected.get("count"):
        nodes = visible_matches(page, Selector(**count["selector"]))
        actual_count = None if nodes is None else len(nodes)
        postcondition["count"] = {"selector": count["selector"], "observed": actual_count,
                                  "expected": count["equals"], "domain": "visible_focused_package"}
        matched = matched and actual_count == count["equals"]
    return matched


def same_editor(original: Element, candidate: Element) -> bool:
    if original.package and original.package != candidate.package:
        return False
    if original.description != candidate.description:
        return False
    if original.password != candidate.password:
        return False
    if original.resource_id:
        return original.resource_id == candidate.resource_id and original.class_name == candidate.class_name
    return bool(original.bounds and candidate.bounds and inside(center(original.bounds), candidate.bounds) and
                (not original.class_name or original.class_name == candidate.class_name))


def editor_left_scope(original, before, page, scope):
    if not original.resource_id or page.display != before.display:
        return False
    # Compare the occupied slot separately from the editor's semantic identity.
    # Another description at the same ID and bounds must not look like a departure.
    matches = [e for e in page.elements if e.visible and e.editable and e.bounds == original.bounds
               and e.package == original.package and e.resource_id == original.resource_id
               and e.class_name == original.class_name]
    return bool(matches) and observed_editor(original, page, scope) is None


def observed_editor(original: Element, page: Page, scope: EditorScope | None = None, *,
                    baseline: Page | None = None) -> Element | None:
    parents = scope.parent_indexes(page, original.package) if scope else None
    matches = [e for e in page.elements if e.visible and e.editable and page.owns(e) and same_editor(original, e)
               and (parents is None or parents.intersection(e.ancestors))]
    if baseline and not scope:
        peers = [e for e in baseline.elements if e.visible and e.editable and baseline.owns(e)
                 and same_editor(original, e)]
        if original is not None and original.ancestors and not all(
                index < len(baseline.elements) for index in original.ancestors):
            return None
        if peers:
            path = baseline.owner_path(original)
            matches = [e for e in matches if page.owner_path(e) == path]
            peers = [e for e in peers if baseline.owner_path(e) == path]
        if len(peers) > 1:
            # A disappearing field must not make a previously ambiguous ID
            # unique. A named scope can independently prove a moved field.
            if [(e.bounds, e.ancestors) for e in peers] != [(e.bounds, e.ancestors) for e in matches]:
                return None
            matches = [e for e in matches if e.bounds == original.bounds and e.ancestors == original.ancestors]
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
