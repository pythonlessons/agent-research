"""Validation of the output against the JSON Schema of the job.

`check_schema` allows the keywords that structured outputs support and refuses every other one.
`jsonschema` then validates the output.
"""

import json
import re
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError as MetaSchemaError

# With each `$ref` expanded.
MAX_SCHEMA_NODES = 2_000
MAX_SCHEMA_DEPTH = 32

# `format` is an annotation, so it asserts nothing here.
_ANNOTATIONS = frozenset({"title", "description", "default", "examples", "format"})
_KEYWORDS = _ANNOTATIONS | {
    "type",
    "properties",
    "required",
    "additionalProperties",
    "items",
    "enum",
    "const",
    "anyOf",
    "allOf",
    "$ref",
    "$defs",
    "definitions",
    "minItems",
}
# The validator decodes `~`, `%` and `/` in a reference and drops tabs and line breaks, so a name holds none of them.
_REF = re.compile(r"#/(\$defs|definitions)/([A-Za-z0-9_.-]+)")


class SchemaError(ValueError):
    """A schema that this service refuses. The message holds no text of the schema."""


def _resolve(ref: str, root: dict[str, Any]) -> object:
    if (match := _REF.fullmatch(ref)) and match[2] in (group := root.get(match[1], {})):
        return group[match[2]]
    raise SchemaError("output_schema holds a $ref that does not point to its $defs or definitions.")


def check_schema(schema: dict[str, Any]) -> None:
    """Raise `SchemaError` for an invalid, unsupported, recursive or too large schema."""
    try:
        # A NaN or an infinite number cannot be sent, and a stored request would hold `null` in its place.
        json.dumps(schema, allow_nan=False)
    except ValueError:
        raise SchemaError("output_schema holds a number that JSON cannot hold.") from None
    try:
        Draft202012Validator.check_schema(schema)
    except MetaSchemaError:
        raise SchemaError("output_schema is not a valid JSON Schema.") from None
    measured: dict[str, tuple[int, int]] = {}

    def walk(node: object, open_refs: tuple[str, ...]) -> tuple[int, int]:
        """Return how many schemas a validator can visit below ``node``, and how deep."""
        if not isinstance(node, dict):
            raise SchemaError("output_schema holds a schema that is not an object.")
        # A `$schema` below the root switches the validator to another dialect, which skips keywords such as `const`.
        if node.keys() - _KEYWORDS - ({"$schema"} if node is schema else set()):
            raise SchemaError("output_schema uses an unsupported keyword.")
        # A definition costs nothing until a `$ref` uses it, but it must pass the same rules.
        for keyword in ("$defs", "definitions"):
            for child in node.get(keyword, {}).values():
                walk(child, open_refs)
        children = [*node.get("properties", {}).values(), *node.get("anyOf", []), *node.get("allOf", [])]
        children += [node["items"]] if "items" in node else []
        if not isinstance(extra := node.get("additionalProperties", True), bool):
            children.append(extra)
        sizes = [walk(child, open_refs) for child in children]
        if (ref := node.get("$ref")) is not None:
            if ref in open_refs:
                raise SchemaError("output_schema is recursive.")
            if ref not in measured:
                measured[ref] = walk(_resolve(ref, schema), (*open_refs, ref))
            sizes.append(measured[ref])
        nodes = 1 + sum(count for count, _ in sizes)
        depth = 1 + max((level for _, level in sizes), default=0)
        if nodes > MAX_SCHEMA_NODES or depth > MAX_SCHEMA_DEPTH:
            raise SchemaError("output_schema is too large or nested too deeply.")
        return nodes, depth

    walk(schema, ())


def violation(value: object, schema: dict[str, Any]) -> str | None:
    """Return the keyword that ``value`` breaks, or None. The schema must have passed `check_schema`."""
    # The message of a validation error quotes the value, so only the keyword leaves this function.
    error = next(Draft202012Validator(schema).iter_errors(value), None)
    return None if error is None else str(error.validator)
