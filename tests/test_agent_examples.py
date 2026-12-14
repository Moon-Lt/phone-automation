"""The skill is an executable client of the protocol, even in a source distribution."""
import json
import re
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from phone_automation.contract import PARAMS, schema, validate_request
from phone_automation.errors import PhoneError


@pytest.mark.parametrize("filename", ["README.md", "README.en.md", "SKILL.md"])
def test_documented_requests_have_valid_parameters(filename):
    doc = (Path(__file__).resolve().parents[1] / filename).read_text(encoding="utf8")
    requests = re.findall(r'^\{"action":.*\}$', doc, re.MULTILINE)
    requests += re.findall(r'`(\{"action":[^`\n]+\})`', doc)
    assert requests
    contract = Draft202012Validator(schema())
    for line in requests:
        request = json.loads(line)
        contract.validate(request)
        validate_request(request)


def test_command_line_schema_matches_runtime_for_omitted_parameters():
    validator = Draft202012Validator(schema())
    for action in PARAMS:
        request = {"action": action}
        if validator.is_valid(request):
            validate_request(request)
        else:
            with pytest.raises(PhoneError, match="request"):
                validate_request(request)
