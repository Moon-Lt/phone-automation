"""Executable JSON Schema shared by the agent interface and the Python action API."""
from math import isfinite

from jsonschema import Draft202012Validator

from .adb import KEYS
from .errors import PhoneError


def obj(properties, required=(), **extra):
    return {"type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False, **extra}


TEXT = {"type": "string", "minLength": 1}
SERIAL = {**TEXT, "pattern": r"^[^\u0000]+$"}
PACKAGE = {**TEXT, "pattern": r"^[a-zA-Z][\w]*(?:\.[a-zA-Z][\w]*)*$"}
ACTIVITY = {**TEXT, "pattern": r"^\.?[a-zA-Z_$][\w.$]*$"}
APP_QUERY = obj(
    {"name": {**TEXT, "pattern": r"\S"}, "package": PACKAGE},
    maxProperties=1,
    description="Find installed apps by exact app or launcher label, look up a package, or omit filters to list launchable apps.",
)
IDENTITY = {field: TEXT for field in ("resource_id", "text", "class_name", "description")}
SCOPE = obj({**IDENTITY, "contains_text": TEXT}, minProperties=1)
SELECTOR = obj({**IDENTITY, "hint": TEXT, "within": SCOPE}, minProperties=1,
               anyOf=[{"required": [key]} for key in (*IDENTITY, "hint")])
NATIVE = obj({**IDENTITY, "within": SCOPE}, anyOf=[{"required": [key]} for key in IDENTITY])
POINT = {"type": "array", "items": {"type": "integer", "minimum": 0}, "minItems": 2, "maxItems": 2}
TIMEOUT = {"type": "number", "minimum": 0.1, "maximum": 120}
ATTRIBUTE_VALUES = obj({
    "checked": {"type": "boolean"},
    "selected": {"type": "boolean"},
    "enabled": {"type": "boolean"},
    "focused": {"type": "boolean"},
}, minProperties=1)
ATTRIBUTES = obj({"selector": NATIVE, "values": ATTRIBUTE_VALUES}, ["selector", "values"],
                 description="Match every requested property on one visible native control in the focused package.")
COUNT = obj({"selector": NATIVE, "equals": {"type": "integer", "minimum": 0}},
            ["selector", "equals"],
            description="Count visible native matches in the focused package, optionally inside one identifiable container.")
EDITOR_EXPECT = obj(
    {
        "text": {"type": "string"},
        "selection_start": {"type": "integer", "minimum": 0},
        "selection_end": {"type": "integer", "minimum": 0},
    },
    minProperties=1,
    dependentRequired={"selection_start": ["selection_end"], "selection_end": ["selection_start"]},
    description="Check the complete editor value and/or the UTF-16 selection range returned by the bound input connection.",
)
EXPECT = obj({"element": SELECTOR, "gone": NATIVE, "package": PACKAGE, "activity": ACTIVITY,
              "changed": {"const": True}, "attributes": ATTRIBUTES, "count": COUNT}, minProperties=1)
INPUT_EXPECT = obj({**EXPECT["properties"], "editor": EDITOR_EXPECT}, minProperties=1)
SET_EXPECT = obj({**EXPECT["properties"], "editor": obj({"text": {"type": "string"}}, ["text"])},
                 minProperties=1)
OPERATION_ID = {**TEXT, "maxLength": 128}
SNAPSHOT = {**TEXT, "pattern": "^[a-f0-9]{24}$"}
REFERENCE = {"ref": {**TEXT, "pattern": "^e[1-9][0-9]*$", "maxLength": 12}, "snapshot": SNAPSHOT}
OBSERVE = obj({"format": {"enum": ["compact", "delta"]}, "since": SNAPSHOT,
               "require_window": {"type": "boolean", "default": False,
                                  "description": "Require an identifiable Android user and focused window instance."}},
              oneOf=[{"properties": {"format": {"const": "compact"}}, "not": {"required": ["since"]}},
                     {"properties": {"format": {"const": "delta"}}, "required": ["format", "since"]}])
FEEDBACK = {"expect": EXPECT, "timeout": TIMEOUT, "capture": {"type": "boolean"},
            "operation_id": OPERATION_ID, "response": {"enum": ["full", "compact", "delta"]}}


def targeted(properties, required=(), *, optional=False, **extra):
    """A reference is always paired with its observation, never mixed with a selector."""
    options = [{"required": ["selector"]}, {"required": ["ref"]}]
    if optional:
        options.append({"not": {"anyOf": options.copy()}})
    return obj({**properties, **REFERENCE}, required, oneOf=options,
               dependentRequired={"ref": ["snapshot"], "snapshot": ["ref"]}, **extra)


UI_HIERARCHY = obj({"redact_passwords": {"type": "boolean", "default": False}})
PAGE_STATE = obj({
    "window": {"enum": ["all", "active"], "default": "all",
               "description": "Read all accessible windows or only the active Android window."},
    "format": {"enum": ["full", "shared"], "default": "full",
               "description": "Shared format moves identical element fields into element_defaults. Merge those defaults with each element to expand it."},
})
DURATION = {"type": "integer", "minimum": 1, "maximum": 10000}
DIRECTION = {"enum": ["up", "down", "left", "right"]}
START_RECORDING = obj({"max_seconds": {"type": "integer", "minimum": 1, "maximum": 180, "default": 60}},
                      description="Record silent MP4 on this device in a persistent session.")
STOP_RECORDING = obj({"recording_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"}},
                     ["recording_id"], description="Finalize this session's recording and return its verified MP4.")
PREVIEW = obj({"preview": {"type": "boolean", "default": True},
               "strict_page": {"type": "boolean", "default": False, "description": "Bind this frame to the foreground application's active-window hierarchy. A later frame tap requires the same fingerprint."},
               "scale": {"type": "number", "minimum": 0.1, "maximum": 1},
               "quality": {"type": "integer", "minimum": 1, "maximum": 100}},
              allOf=[{"if": {"anyOf": [{"required": ["scale"]}, {"required": ["quality"]}]},
                      "then": {"properties": {"preview": {"const": True}}}}])
MUTATIONS = {
    "tap": obj({"selector": SELECTOR, "x": POINT["items"], "y": POINT["items"],
                "frame": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
                "frame_guard": obj({**IDENTITY, "within": SCOPE}, minProperties=1,
                                   description="At dispatch the frame point must lie in the unique matching native element and any specified ancestor. A within-only guard checks the container itself."),
                **REFERENCE, **FEEDBACK}, dependentRequired={"frame_guard": ["frame"], "frame": ["x", "y"],
                    "ref": ["snapshot"], "snapshot": ["ref"], "x": ["y"], "y": ["x"]},
               oneOf=[{"required": ["selector"]}, {"required": ["ref"]}, {"required": ["x", "y"]}]),
    "swipe": obj({"start": POINT, "end": POINT, "duration_ms": DURATION, **FEEDBACK}, ["start", "end"]),
    "scroll": targeted({"direction": DIRECTION, "selector": SELECTOR,
                        "duration_ms": DURATION, **FEEDBACK}, ["direction"], optional=True),
    "set_text": targeted({"text": {"type": "string"}, "selector": SELECTOR, **FEEDBACK,
                          "expect": SET_EXPECT,
                          "recover_editor_popup": {"type": "boolean", "default": False,
                              "description": "Allow one Back for a recognized temporary editor popup, then verify without repeating the write."}},
                    ["text"], optional=True,
                    description="Preferred for a whole draft or search query. Replace the field and verify its full value. An empty string clears it."),
    "set_checked": targeted({"selector": NATIVE, "checked": {"type": "boolean"}, **FEEDBACK,
                             "recheck": {"type": "boolean", "default": False,
                                 "description": "Read the control again even if the first observation already matches."}},
                       ["checked"],
                       description="Set and verify one native checkable control. If already satisfied, no click is dispatched."),
    "input_text": targeted({"text": TEXT, "selector": SELECTOR, **FEEDBACK, "expect": INPUT_EXPECT},
                      ["text"], optional=True,
                      allOf=[{"if": {"properties": {"expect": {"properties": {"editor": {"required": ["selection_start"]}},
                                 "required": ["editor"]}}, "required": ["expect"]},
                              "then": {"anyOf": [{"required": ["selector"]}, {"required": ["ref"]}]}}],
                      description="Insert at the cursor or replace the selection in an existing draft. For a whole field use set_text."),
    "press_key": obj({"key": {"enum": list(KEYS)}, **FEEDBACK}, ["key"]),
    "launch_app": obj({"package": PACKAGE, "activity": ACTIVITY, **FEEDBACK}, ["package"]),
    "close_app": obj({"package": PACKAGE, **FEEDBACK}, ["package"]),
    "scroll_to": obj({"selector": SELECTOR, "container": NATIVE, "direction": DIRECTION,
                      "max_swipes": {"type": "integer", "minimum": 0, "maximum": 100}, **FEEDBACK}, ["selector"]),
    "editor_action": targeted({"action": {"enum": ["search", "go", "next", "previous", "done", "send"]},
                               "selector": SELECTOR, **FEEDBACK}, ["action"], optional=True),
    "open_link": obj({"uri": {**TEXT, "pattern": r"^[a-zA-Z][a-zA-Z0-9+.\-]*:.+$",
                              "not": {"pattern": r"[\s\u0000-\u001f\u007f]"}},
                      "settings_action": {**TEXT, "pattern": r"^android\.settings\.[A-Z0-9_]+$"},
                      "package": PACKAGE, **FEEDBACK},
                     oneOf=[{"required": ["uri"]}, {"required": ["settings_action"]}]),
}
for _spec in MUTATIONS.values():
    # A delta always identifies the exact base observation being updated.
    if "ref" in _spec["properties"]:
        _spec.setdefault("allOf", []).append(
            {"if": {"required": ["response"], "properties": {"response": {"const": "delta"}}},
             "then": {"required": ["snapshot"]}})
    else:
        _spec["properties"]["response"] = {"enum": ["full", "compact"]}

PARAMS = {
    "observe": OBSERVE, "get_operation": obj({"operation_id": OPERATION_ID}, ["operation_id"]),
    "device_health": obj({}),
    "start_recording": START_RECORDING, "stop_recording": STOP_RECORDING,
    "list_devices": obj({}), "connect_device": obj({"address": TEXT}), "get_device_info": obj({}),
    "get_current_app": obj({}), "query_apps": APP_QUERY, "get_screen": PREVIEW, "read_ocr": obj({}),
    "get_ui_hierarchy": UI_HIERARCHY, "get_page_state": PAGE_STATE,
    "find_element": obj({"selector": SELECTOR}, ["selector"]),
    "wait_for_element": obj({"selector": SELECTOR, "timeout": TIMEOUT}, ["selector"]),
    "wait_until_gone": obj({"selector": NATIVE, "timeout": TIMEOUT}, ["selector"]),
    **MUTATIONS,
}


def schema():
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", "title": "Android Phone Automation",
            "oneOf": [obj({"action": {"const": name}, "params": params, "serial": SERIAL, "request_id": TEXT},
                          ["action"] if Draft202012Validator(params).is_valid({}) else ["action", "params"])
                      for name, params in PARAMS.items()]}


def compact_schema():
    """Factor shared contract objects into local Draft 2020-12 references."""
    definitions = {
        "text": TEXT, "serial": SERIAL, "ref": REFERENCE["ref"],
        "selector": SELECTOR, "native": NATIVE, "scope": SCOPE,
        "expect": EXPECT, "inputExpect": INPUT_EXPECT, "setExpect": SET_EXPECT,
        "attributes": ATTRIBUTES, "count": COUNT, "timeout": TIMEOUT, "point": POINT,
        "package": PACKAGE, "activity": ACTIVITY, "operationId": OPERATION_ID, "snapshot": SNAPSHOT,
    }
    references = {id(value): f"#/$defs/{name}" for name, value in definitions.items()}

    def visit(value):
        if isinstance(value, dict):
            if reference := references.get(id(value)):
                return {"$ref": reference}
            return {k: visit(v) for k, v in value.items()}
        if isinstance(value, list):
            return [visit(v) for v in value]
        return value

    # Keep each definition itself inline, factoring only its nested schemas.
    return {**visit(schema()), "$defs": {k: visit(v.copy()) for k, v in definitions.items()}}


def normalize_integers(value):
    """JSON Schema accepts 1.0 as an integer. Drivers need actual ints for pixels, durations and counts."""
    if isinstance(value, dict):
        return {k: v if k in ("timeout", "scale") else normalize_integers(v) for k, v in value.items()}
    if isinstance(value, list):
        return [normalize_integers(v) for v in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def check_json_values(value):
    """Reject invalid Unicode scalars and infinities, including JSON floats such as 1e999."""
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, float) and not isfinite(value):
        raise ValueError("Numbers must be finite.")
    elif isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("JSON object keys must be strings.")
            key.encode("utf-8")
            check_json_values(item)
    elif isinstance(value, list):
        for item in value:
            check_json_values(item)


def validate(value, spec):
    try:
        check_json_values(value)
    except (TypeError, ValueError, RecursionError) as exc:
        raise PhoneError("INVALID_ARGUMENT", f"Invalid JSON value: {exc}") from exc
    _validate_schema(value, spec)


def _validate_schema(value, spec):
    error = next(Draft202012Validator(spec).iter_errors(value), None)
    if error:
        path = ".".join(map(str, error.absolute_path)) or "request"
        raise PhoneError("INVALID_ARGUMENT", f"{path}: {error.message}")


def validate_request(request):
    if not isinstance(request, dict) or not isinstance(request.get("action"), str) or request["action"] not in PARAMS:
        raise PhoneError("INVALID_ARGUMENT", "Unknown or missing action. Use --schema to list operations.")
    action = request["action"]
    validate(request, obj({"action": {"const": action}, "serial": SERIAL, "request_id": TEXT,
                           "params": {"type": "object"}}, ["action"]))
    _validate_schema(request.get("params", {}), PARAMS[action])
