import json

import pytest
from conftest import ENV, public_resolver
from fake_provider import reply, text

from agent_research.loop import prepare_job
from agent_research.models import JobRefusedError, JobRequest, Status

OLD_DIALECT = "http://json-schema.org/draft-04/schema#"
SCHEMA = {
    "type": "object",
    "properties": {
        "count": {"type": "integer"},
        "fixed": {"const": "yes"},
        "choice": {"enum": ["a", "b"]},
        "either": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "both": {"allOf": [{"type": "string"}, {"enum": ["xy"]}]},
        "code": {"type": "string", "const": "a"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "named": {"$ref": "#/definitions/flag"},
        "totals": {"type": "object", "additionalProperties": {"type": "number"}},
    },
    "additionalProperties": False,
    "definitions": {"flag": {"const": 1}},
}
GOOD = {
    "count": 1,
    "fixed": "yes",
    "choice": "b",
    "either": None,
    "both": "xy",
    "code": "a",
    "tags": ["t", "u"],
    "named": 1,
    "totals": {"any": 1.5},
}


def run_schema(run, value, schema=SCHEMA):
    return run(reply(text(json.dumps(value))), output_schema=schema)[0]


def test_answer_that_holds_every_keyword_passes(run):
    result = run_schema(run, GOOD)
    assert (result.status, result.output) == (Status.SUCCEEDED, GOOD)


@pytest.mark.parametrize(
    ("change", "keyword"),
    [
        ({"count": True}, "type"),
        ({"count": 1.5}, "type"),
        ({"fixed": "no"}, "const"),
        ({"choice": "c"}, "enum"),
        ({"either": 1}, "anyOf"),
        ({"both": "yx"}, "enum"),
        ({"code": "b"}, "const"),
        ({"tags": ["t", 2]}, "type"),
        ({"named": True}, "const"),
        ({"totals": {"any": "1"}}, "type"),
        ({"extra": 1}, "additionalProperties"),
    ],
)
def test_one_wrong_value_fails_the_job(run, change, keyword):
    result = run_schema(run, GOOD | change)
    assert (result.status, result.error.code) == (Status.FAILED, "schema_violation")
    assert result.error.message.endswith(f"(keyword {keyword}).")


@pytest.mark.parametrize("answer", ["1e999", "-1e999", "Infinity", "-Infinity", "NaN", "[1e999]"])
def test_number_that_is_not_finite_fails_the_job(run, answer):
    result, _, _ = run(reply(text(answer)), output_schema={})
    assert (result.status, result.error.code) == (Status.FAILED, "invalid_output")


def refusal(job_data, config, schema) -> str:
    with pytest.raises(JobRefusedError) as caught:
        prepare_job(JobRequest.model_validate(job_data | {"output_schema": schema}), config, env=ENV, resolve=public_resolver)
    assert caught.value.code == "bad_schema"
    return str(caught.value)


def doubling(levels: int, keyword: str) -> dict:
    """Each definition uses the next one two times, so a validator would visit 2 ** levels schemas."""
    defs = {f"d{n}": {keyword: [{"$ref": f"#/$defs/d{n + 1}"}] * 2} for n in range(levels)}
    return {"$ref": "#/$defs/d0", "$defs": defs | {f"d{levels}": {"type": "string"}}}


@pytest.mark.parametrize("keyword", ["allOf", "anyOf"])
def test_schema_with_exponential_expansion_is_refused(job_data, config, keyword):
    assert "too large" in refusal(job_data, config, doubling(15, keyword))


def nested(levels: int) -> dict:
    schema = {"type": "string"}
    for _ in range(levels):
        schema = {"type": "array", "items": schema}
    return schema


def test_schema_depth_is_capped(job_data, config):
    assert "nested too deeply" in refusal(job_data, config, nested(32))
    prepare_job(JobRequest.model_validate(job_data | {"output_schema": nested(31)}), config, env=ENV, resolve=public_resolver)


@pytest.mark.parametrize("name", ["a/b", "a~1b", "a%41", "a\tb", "a\nb", ""])
def test_reference_that_the_validator_reads_differently_is_refused(job_data, config, name):
    refusal(job_data, config, {"$ref": f"#/$defs/{name}", "$defs": {name: {"type": "string"}}})


def test_unused_definition_follows_the_same_rules(job_data, config):
    refusal(job_data, config, {"type": "string", "$defs": {"a": {"minimum": 1}}})


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string", "pattern": "^a$"},
        {"type": "object", "properties": {"a": {"type": "string", "pattern": "(a+)+$"}}},
        {"type": "string", "$defs": {"a": {"pattern": "a"}}},
        {"type": "object", "patternProperties": {"a": {"type": "string"}}},
    ],
)
def test_regex_keyword_is_refused(job_data, config, schema):
    assert "unsupported keyword" in refusal(job_data, config, schema)


def test_property_with_the_name_pattern_passes(run):
    schema = {"type": "object", "properties": {"pattern": {"type": "string"}}}
    assert run_schema(run, {"pattern": "x"}, schema).status is Status.SUCCEEDED


def test_refusal_holds_no_text_of_the_schema(job_data, config):
    for schema in ({"private words": 1}, {"type": "private words"}, {"$ref": "#/$defs/private words"}):
        assert "private" not in refusal(job_data, config, schema)


def test_root_dialect_keyword_does_not_change_the_rules(run):
    result = run_schema(run, True, {"$schema": OLD_DIALECT, "const": 1})
    assert (result.status, result.error.code) == (Status.FAILED, "schema_violation")


@pytest.mark.parametrize("keyword", ["properties", "definitions"])
def test_dialect_keyword_below_the_root_is_refused(job_data, config, keyword):
    refusal(job_data, config, {keyword: {"a": {"$schema": OLD_DIALECT, "const": 1}}})
