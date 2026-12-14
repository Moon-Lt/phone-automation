"""Opt-in, single-attempt recovery for Android's spelling-suggestion window."""
from __future__ import annotations

import re
import time

from .errors import PhoneError


def _suggestions(original, current, editor):
    base, popup = original.display, current.display
    if (base.user_id is None or not base.window_id or not base.activity_id or not editor
            or editor.password or not editor.resource_id or editor.package != base.package
            or not base.shows_package(base.package) or not base.focused_window
            or not base.focused_window.startswith(base.package + "/")
            or not re.fullmatch(r"PopupWindow:[\w.-]+", popup.focused_window or "")
            or not popup.window_id or popup.window_id == base.window_id
            or (popup.user_id, popup.package, popup.activity, popup.activity_id, popup.size)
            != (base.user_id, base.package, base.activity, base.activity_id, base.size)):
        return False
    nodes = [(i, e) for i, e in enumerate(current.elements)
             if e.visible and e.bounds and e.package == base.package and current.owns(e)]
    # Never press Back on a general app dialog, a new draft, or a full-size window.
    if any(e.visible and e.package == base.package and (e.editable or e.resource_id == editor.resource_id)
           for e in current.elements):
        return False
    roots = [(i, e) for i, e in nodes if not e.ancestors]
    if len(roots) != 1 or roots[0][1].bounds[2] - roots[0][1].bounds[0] >= base.size[0] * .8:
        return False
    panels = [i for i, e in nodes if e.resource_id == "android:id/suggestionWindowContainer"
              and roots[0][0] in e.ancestors]
    known = {"android:id/addToDictionaryButton", "android:id/deleteButton", "android:id/suggestionContainer"}
    return len(panels) == 1 and any(e.resource_id in known and panels[0] in e.ancestors for _, e in nodes)


def _dismiss(device, popup, timeout):
    # Pin the exact focused window and activity again in the same shell call.
    # No keyboard text, application label or other data is interpolated as code.
    script = (
        'dump=$(dumpsys window displays) || exit 1; '
        'if [ "$(printf "%s\\n" "$dump" | grep -c "mDisplayId=")" = 1 ] '
        '&& printf "%s\\n" "$dump" | grep -Fq "mDisplayId=0 " '
        '&& printf "%s\\n" "$dump" | grep -Fq "$1" '
        '&& printf "%s\\n" "$dump" | grep -Fq "$2"; '
        'then input keyevent 4 && echo DISMISSED; else echo CHANGED; fi'
    )
    window = f"mCurrentFocus=Window{{{popup.window_id} u{popup.user_id} {popup.focused_window}}}"
    activity = f"mFocusedApp=ActivityRecord{{{popup.activity_id} u{popup.user_id} {popup.package}/"
    receipt = device.shell("sh", "-c", script, "phone-automation", window, activity,
                           operation="dismiss_editor_popup", timeout=min(timeout, 2.0))
    if receipt == "CHANGED":
        raise PhoneError("PAGE_CHANGED", "Suggestion popup lost focus before dismissal.", dispatched=False)
    if receipt != "DISMISSED":
        raise PhoneError("ADB_RECEIPT_LOST", "No reply for suggestion popup dismissal.")


def observe_after_write(sense, result, original, editor, deadline):
    """Watch briefly for a late popup. No retry of the primary write is permitted."""
    settle = min(deadline, time.monotonic() + .4)
    attempt = 0
    while True:
        page = sense.ui.read()
        result.ensure_connection()
        if page.display != original.display or time.monotonic() >= settle:
            break
        sense.pause(attempt, settle)
        attempt += 1
        if time.monotonic() >= deadline:
            return page
    if page.display == original.display:
        return page
    # During the transition Android exposes both the parent and popup roots.
    # Wait for an unambiguous tree without acting on this intermediate state.
    if re.fullmatch(r"PopupWindow:[\w.-]+", page.display.focused_window or ""):
        candidate = page.display
        ready_by = min(deadline, time.monotonic() + .8)
        while not _suggestions(original, page, editor) and time.monotonic() < ready_by:
            sense.pause(0, ready_by)
            if time.monotonic() >= ready_by:
                break
            page = sense.ui.read()
            result.ensure_connection()
            if page.display == original.display:
                return page
            if page.display != candidate:
                raise PhoneError("EDITOR_WINDOW_CHANGED", "Focus changed while identifying the suggestions.")
    if not _suggestions(original, page, editor):
        raise PhoneError("EDITOR_WINDOW_CHANGED", "Cannot attribute the new window to Android suggestions.")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise PhoneError("EDITOR_WINDOW_CHANGED", "No time left to verify the suggestion window.")
    result.dispatch("dismiss_editor_popup", lambda: _dismiss(sense.device, page.display, remaining),
                    primary=False, key="BACK")
    # Only the original window can supply the final field and business evidence.
    attempt = 0
    while time.monotonic() < deadline:
        fresh = sense.ui.read()
        result.ensure_connection()
        if fresh.display == original.display and any(
                e.visible and e.editable and e.resource_id == editor.resource_id
                and fresh.owns(e) for e in fresh.elements):
            result.editor_window_restored = True
            return fresh
        if fresh.display not in (page.display, original.display):
            break
        sense.pause(attempt, deadline)
        attempt += 1
    raise PhoneError("EDITOR_WINDOW_CHANGED", "The original editor window was not restored.")
