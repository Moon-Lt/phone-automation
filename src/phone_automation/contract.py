"""Executable JSON Schema shared by the agent interface and the Python action API."""
from math import isfinite

from jsonschema import Draft202012Validator

from .adb import KEYS
from .errors import PhoneError


def obj(properties, required=(), **extra):
    return {"type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False, **extra}


TEXT = {"type": "string", "minLength": 1}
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
EXPECT = obj({"element": SELECTOR, "gone": NATIVE, "package": PACKAGE, "activity": ACTIVITY,
              "changed": {"const": True}}, minProperties=1)
FEEDBACK = {"expect": EXPECT, "timeout": TIMEOUT, "capture": {"type": "boolean"}}
DURATION = {"type": "integer", "minimum": 1, "maximum": 10000}
DIRECTION = {"enum": ["up", "down", "left", "right"]}
PREVIEW = obj({"preview": {"type": "boolean", "default": True}, "scale": {"type": "number", "minimum": 0.1, "maximum": 1},
               "quality": {"type": "integer", "minimum": 1, "maximum": 100}},
              allOf=[{"if": {"anyOf": [{"required": ["scale"]}, {"required": ["quality"]}]},
                      "then": {"properties": {"preview": {"const": True}}}}])
MUTATIONS = {
    "tap": obj({"selector": SELECTOR, "x": POINT["items"], "y": POINT["items"],
                "frame": {"type": "string", "pattern": "^[a-f0-9]{64}$"}, **FEEDBACK},
               oneOf=[{"required": ["selector"], "not": {"anyOf": [{"required": ["x"]}, {"required": ["y"]}, {"required": ["frame"]}]}},
                      {"required": ["x", "y"], "not": {"required": ["selector"]}}]),
    "swipe": obj({"start": POINT, "end": POINT, "duration_ms": DURATION, **FEEDBACK}, ["start", "end"]),
    "scroll": obj({"direction": DIRECTION, "selector": SELECTOR,
                   "duration_ms": DURATION, **FEEDBACK}, ["direction"]),
    "set_text": obj({"text": {"type": "string"}, "selector": SELECTOR, **FEEDBACK}, ["text"],
                    description="Preferred for a whole draft or search query. Replace the field and verify its full value. An empty string clears it."),
    "input_text": obj({"text": TEXT, "selector": SELECTOR, **FEEDBACK}, ["text"],
                      description="Insert at the cursor or replace the selection in an existing draft. For a whole field use set_text."),
    "press_key": obj({"key": {"enum": list(KEYS)}, **FEEDBACK}, ["key"]),
    "launch_app": obj({"package": PACKAGE, "activity": ACTIVITY, **FEEDBACK}, ["package"]),
    "close_app": obj({"package": PACKAGE, **FEEDBACK}, ["package"]),
    "scroll_to": obj({"selector": SELECTOR, "container": NATIVE, "direction": DIRECTION,
                      "max_swipes": {"type": "integer", "minimum": 0, "maximum": 100}, **FEEDBACK}, ["selector"]),
    "editor_action": obj({"action": {"enum": ["search", "go", "next", "previous", "done", "send"]},
                          "selector": SELECTOR, **FEEDBACK}, ["action"]),
    "open_link": obj({"uri": {**TEXT, "pattern": r"^[a-zA-Z][a-zA-Z0-9+.\-]*:.+$",
                              "not": {"pattern": r"[\s\u0000-\u001f\u007f]"}},
                      "settings_action": {**TEXT, "pattern": r"^android\.settings\.[A-Z0-9_]+$"},
                      "package": PACKAGE, **FEEDBACK},
                     oneOf=[{"required": ["uri"]}, {"required": ["settings_action"]}]),
}
PARAMS = {
    "list_devices": obj({}), "connect_device": obj({"address": TEXT}), "get_device_info": obj({}),
    "get_current_app": obj({}), "query_apps": APP_QUERY, "get_screen": PREVIEW, "read_ocr": obj({}),
    "get_ui_hierarchy": obj({}), "get_page_state": obj({}),
    "find_element": obj({"selector": SELECTOR}, ["selector"]),
    "wait_for_element": obj({"selector": SELECTOR, "timeout": TIMEOUT}, ["selector"]),
    "wait_until_gone": obj({"selector": NATIVE, "timeout": TIMEOUT}, ["selector"]),
    **MUTATIONS,
}


def schema():
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", "title": "Android Phone Automation",
            "oneOf": [obj({"action": {"const": name}, "params": params, "serial": TEXT, "request_id": TEXT},
                          ["action", "params"] if params["required"] or "oneOf" in params else ["action"])
                      for name, params in PARAMS.items()]}


def validate(value, spec):
    timeout = value.get("timeout") if isinstance(value, dict) else value
    if isinstance(timeout, float) and not isfinite(timeout):
        raise PhoneError("INVALID_ARGUMENT", "Timeout must be finite.")
    error = next(Draft202012Validator(spec).iter_errors(value), None)
    if error:
        path = ".".join(map(str, error.absolute_path)) or "request"
        raise PhoneError("INVALID_ARGUMENT", f"{path}: {error.message}")


def validate_request(request):
    if not isinstance(request, dict) or not isinstance(request.get("action"), str) or request["action"] not in PARAMS:
        raise PhoneError("INVALID_ARGUMENT", "Unknown or missing action. Use --schema to list operations.")
    action = request["action"]
    validate(request, obj({"action": {"const": action}, "serial": TEXT, "request_id": TEXT,
                           "params": {"type": "object"}}, ["action"]))
    validate(request.get("params", {}), PARAMS[action])
