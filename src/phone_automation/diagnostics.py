"""Bound diagnostic payloads without dropping a vision handoff or dispatch evidence."""

_CANDIDATE_LIMIT = 5
_LABEL_LIMIT = 160


def _candidate(node):
    row = {}
    for field in ("source", "bounds", "native_bounds", "package", "resource_id", "class_name",
                  "text", "description", "enabled", "checked", "confidence"):
        value = node.get(field)
        if value is None or value == "" or (field == "text" and node.get("password")):
            continue
        if isinstance(value, str) and len(value) > _LABEL_LIMIT:
            row.setdefault("truncated_fields", []).append(field)
            value = value[:_LABEL_LIMIT] + "…"
        row[field] = value
    return row


def _details(details):
    projected = dict(details)
    page = details.get("page")
    if isinstance(page, dict):
        projected["page"] = {k: v for k, v in page.items() if k not in ("elements", "element_defaults")}
    if isinstance(details.get("ocr"), list):
        projected["ocr_sample_count"] = len(projected.pop("ocr"))
    candidates = details.get("candidates")
    if isinstance(candidates, list):
        projected["candidates"] = [_candidate(e) for e in candidates[:_CANDIDATE_LIMIT] if isinstance(e, dict)]
        if len(candidates) > _CANDIDATE_LIMIT:
            projected["candidates_total"] = details.get("total", len(candidates))
    for key, value in details.items():
        if key == "vision_request" and isinstance(value, dict):
            projected[key] = _details(value)
        elif isinstance(value, dict) and "code" in value and isinstance(value.get("details"), dict):
            projected[key] = compact_error(value)
    return projected


def compact_error(error: dict | None) -> dict | None:
    """Return a new error envelope, including nested verification and observation failures."""
    if error is None:
        return None
    return {**error, "details": _details(error.get("details", {}))}
