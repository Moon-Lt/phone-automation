"""One live, session-local observation. References are hints, never cached tap coordinates."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from secrets import token_hex

from .adb import WindowGuard
from .errors import PhoneError
from .models import Page
from .verification import NativeText, observed_editor


def _row(ref, item):
    row = {"ref": ref}
    for key in ("text", "description", "resource_id"):
        if item.get(key):
            row[key] = item[key]
    if item.get("class_name"):
        row["role"] = item["class_name"].rsplit(".", 1)[-1]
    for key in ("clickable", "editable", "scrollable", "focused", "selected", "password"):
        if item.get(key):
            row[key] = True
    if item.get("enabled") is False:
        row["enabled"] = False
    if item.get("checkable"):
        row["checked"] = item.get("checked")
    return row


def _rows(summary):
    # Do not offer foreign-window nodes, including keyboard suggestions, as app targets.
    return {f"e{i}": item for i, item in enumerate(summary["elements"], 1)
            if item["package"] == summary["package"] and item["bounds"]}


def _encoded_size(value):
    # Keep malformed text from a device adapter out of the critical receipt path.
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8", errors="replace"))


@dataclass
class Snapshot:
    token: str
    epoch: int
    summary: dict
    guard: WindowGuard | None
    raw: dict | None
    native_text: NativeText | None = None

    def require(self, token, epoch):
        if self.token != token or self.epoch != epoch:
            raise stale()

    def resolve(self, ref: str, page: Page):
        """Always use fresh native bounds and detect re-layout, user and window changes."""
        page.require_foreground()
        # Fingerprint v2 binds the full visible foreground tree, including parents.
        # A foreign status-bar clock or notification count may change independently.
        # Native getText can restore emoji that Android XML represents as "..".
        # Compare like with like, while the agent sees the corrected field value.
        observed = self.raw or self.summary
        if (any(observed[k] != v for k, v in asdict(page.display).items())
                or page.fingerprint != observed["fingerprint"]):
            raise stale()
        item = _rows(observed).get(ref)
        if item is None:
            raise PhoneError("INVALID_REFERENCE", "No such element in this observation.")
        matches = [e for e in page.elements if e.visible and e.bounds and e.public() == item]
        if not matches:
            raise stale()
        if len(matches) != 1:
            raise PhoneError("AMBIGUOUS_TARGET", "The reference does not identify a unique native node.")
        return matches[0]

    def confirm_correction(self, sense, page):
        """Recheck the exceptional case where two real values have the same XML."""
        proof = self.native_text
        if proof is None:
            return page
        if observed_editor(proof.editor, page, proof.scope) != proof.editor:
            raise stale()
        try:
            actual = proof.read(sense.device)
        except PhoneError as exc:
            if exc.code in {"PAGE_CHANGED", "AMBIGUOUS_TARGET", "SET_TEXT_UNSUPPORTED"}:
                raise stale() from exc
            raise
        if actual != proof.value:
            raise stale()
        fresh = sense.ui.read()
        if (fresh.display != page.display or fresh.fingerprint != page.fingerprint
                or observed_editor(proof.editor, fresh, proof.scope) != proof.editor):
            raise stale()
        self.require(self.token, sense.device.connection_epoch)
        return fresh

    def compact(self, base=None):
        summary = self.summary
        data = {k: summary[k] for k in ("package", "activity", "size", "loading", "omitted")}
        data["snapshot"] = self.token
        data["window_identity"] = bool(summary.get("window_id") and summary.get("user_id") is not None)
        if summary.get("user_id") is not None:
            data["user_id"] = summary["user_id"]
        if summary.get("focused_window") is not None:
            data["focused_window"] = summary["focused_window"]
        rows = [_row(ref, item) for ref, item in _rows(summary).items()]
        if base is None:
            return {**data, "elements": rows}
        old = {ref: _row(ref, item) for ref, item in _rows(base.summary).items()}
        changed = [row for row in rows if row != old.get(row["ref"])]
        present = {row["ref"] for row in rows}
        delta = {"base": base.token, "changed": changed, "removed": [ref for ref in old if ref not in present]}
        # The header is identical. A leading insertion can renumber all rows,
        # making a delta bigger than a complete replacement.
        full = {"elements": rows}
        return {**data, **(delta if _encoded_size(delta) < _encoded_size(full) else full)}


def stale():
    return PhoneError("STALE_SNAPSHOT", "Observe again in this session before using an element reference.",
                      retryable=True, dispatched=False)


class Snapshots:
    def __init__(self, device):
        self.device = device
        self.latest = None

    def clear(self):
        self.latest = None

    def get(self, token):
        if self.latest is None:
            raise stale()
        self.latest.require(token, self.device.connection_epoch)
        return self.latest

    def publish(self, summary, base=None, *, display=None, raw=None, native_text=None):
        guard = getattr(self.device, "window_guard", None)
        if not isinstance(guard, WindowGuard) or guard.display is not display:
            guard = None
        snapshot = Snapshot(token_hex(12), self.device.connection_epoch, summary, guard, raw, native_text)
        if base and base.epoch != snapshot.epoch:
            base = None
        result = snapshot.compact(base)
        self.latest = snapshot
        return result


def apply_delta(previous: dict, update: dict) -> dict:
    """Reconstruct an observed page, refusing to mix unrelated session snapshots."""
    if "elements" in update:
        return update
    if not previous.get("snapshot") or previous["snapshot"] != update.get("base"):
        raise stale()
    elements = {item["ref"]: item for item in previous["elements"]}
    for ref in update["removed"]:
        elements.pop(ref, None)
    for item in update["changed"]:
        elements[item["ref"]] = item
    summary = {k: v for k, v in update.items() if k not in {"base", "changed", "removed"}}
    summary["elements"] = sorted(elements.values(), key=lambda e: int(e["ref"][1:]))
    return summary
