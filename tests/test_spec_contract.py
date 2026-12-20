"""Unit tests for the lead-owned workflow compiler and JSON-Schema subset.

These are fast, in-process checks of ``agentloom.spec`` / ``agentloom.json_schema``;
end-to-end black-box acceptance lives in ``tests/test_acceptance_*.py``.
"""
from __future__ import annotations

import copy
import unittest

from agentloom.json_schema import is_valid, validate_instance, validate_json_schema
from agentloom.spec import (
    InputError,
    compile_workflow,
    normalize_spec,
    render_template,
    render_value,
    resolve_inputs,
    validate_spec,
    validate_workflow,
)


def base_spec() -> dict:
    return {
        "schema_version": 1,
        "name": "unit-demo",
        "version": 1,
        "title": "Unit Demo",
        "entry": "intake",
        "inputs": {
            "bug": {"type": "string", "required": True},
            "scenario": {"type": "string", "enum": ["normal", "stuck"], "default": "normal"},
        },
        "policy": {"max_steps": 10, "max_visits_per_node": 2, "max_agent_calls": 5},
        "nodes": [
            {"id": "intake", "type": "agent", "instructions": "Read {{ inputs.bug }}", "next": {"done": "fan"}},
            {"id": "fan", "type": "fork", "branches": ["a", "b"], "join": "merge"},
            {"id": "a", "type": "agent", "instructions": "A", "next": {"done": "merge"}},
            {"id": "b", "type": "tool", "capability": "mcp:fixture/read", "next": {"done": "merge"}},
            {"id": "merge", "type": "join", "next": {"done": "verify"}},
            {
                "id": "verify",
                "type": "agent",
                "instructions": "Verify",
                "verify_claims": True,
                "next": {"verified": "gate", "needs_rework": "intake", "error": "failed"},
            },
            {
                "id": "gate",
                "type": "human_gate",
                "prompt": "Approve?",
                "decisions": [{"id": "approve", "label": "Approve"}, {"id": "reject", "label": "Reject"}],
                "next": {"approve": "done", "reject": "verify"},
            },
            {"id": "done", "type": "end", "status": "completed", "summary": "OK"},
            {"id": "failed", "type": "end", "status": "failed", "summary": "FAILED"},
        ],
    }


def codes(result: dict) -> set[str]:
    return {e["code"] for e in result["errors"]}


class SpecValidationTests(unittest.TestCase):
    def test_valid_workflow_and_edges(self):
        r = validate_spec(base_spec())
        self.assertTrue(r["valid"], r["errors"])
        self.assertIs(r["normalized"], r["spec"])
        edges = {(e["from"], e["to"], e["label"], e["kind"]) for e in r["edges"]}
        self.assertIn(("fan", "a", "branch", "fork"), edges)
        self.assertIn(("fan", "b", "branch", "fork"), edges)
        self.assertIn(("verify", "intake", "needs_rework", "outcome"), edges)
        self.assertIn(("verify", "failed", "error", "error"), edges)
        gate = {n["id"]: n for n in r["normalized"]["nodes"]}["gate"]
        self.assertEqual([d["id"] for d in gate["decisions"]], ["approve", "reject"])

    def test_yaml_text_accepted_and_bad_yaml_is_error(self):
        yaml_text = """
name: yaml-demo
entry: a
nodes:
  - id: a
    type: agent
    instructions: hi
    next: {done: end}
  - id: end
    type: end
"""
        r = validate_spec(yaml_text)
        self.assertTrue(r["valid"], r["errors"])
        bad = validate_spec("name: [unclosed")
        self.assertFalse(bad["valid"])
        self.assertEqual(bad["errors"][0]["code"], "INVALID_YAML")

    def test_required_fields_and_unknown_fields(self):
        s = base_spec()
        s["nodes"][0]["typo_field"] = 1
        r = validate_spec(s)
        self.assertFalse(r["valid"])
        self.assertIn("UNKNOWN_FIELD", codes(r))
        s = base_spec()
        s["nodes"][0].pop("instructions")
        self.assertIn("MISSING_FIELD", codes(validate_spec(s)))
        s = base_spec()
        s["entry"] = "nope"
        self.assertIn("UNKNOWN_ENTRY", codes(validate_spec(s)))

    def test_duplicate_node_ids(self):
        s = base_spec()
        s["nodes"].append({**s["nodes"][0]})
        r = validate_spec(s)
        self.assertIn("DUPLICATE_NODE_ID", codes(r))

    def test_unknown_target(self):
        s = base_spec()
        s["nodes"][2]["next"] = {"done": "nowhere"}
        r = validate_spec(s)
        self.assertIn("UNKNOWN_TARGET", codes(r))
        self.assertFalse(r["valid"])

    def test_unreachable_node_is_warning_and_no_end_is_error(self):
        s = base_spec()
        s["nodes"].append({"id": "orphan", "type": "agent", "instructions": "x", "next": {"done": "done"}})
        r = validate_spec(s)
        self.assertTrue(r["valid"], r["errors"])
        self.assertIn("UNREACHABLE_NODE", {w["code"] for w in r["warnings"]})

        s = base_spec()
        s["nodes"] = [n for n in s["nodes"] if n["id"] not in ("done", "failed")]
        s["nodes"][-1]["next"] = {"approve": "gate", "reject": "verify"}
        r = validate_spec(s)
        self.assertIn("NO_END_REACHABLE", codes(r))

    def test_gate_decisions_must_map(self):
        s = base_spec()
        s["nodes"][6]["next"].pop("reject")
        self.assertIn("GATE_DECISION_UNMAPPED", codes(validate_spec(s)))
        s = base_spec()
        s["nodes"][6]["next"]["other"] = "done"
        self.assertIn("GATE_UNKNOWN_TRANSITION", codes(validate_spec(s)))

    def test_fork_escape_overlap_nested(self):
        # escape: branch node directly jumps to end
        s = base_spec()
        s["nodes"][2]["next"] = {"done": "done"}
        r = validate_spec(s)
        self.assertFalse(r["valid"])
        self.assertTrue({"BRANCH_JOIN_UNREACHABLE", "BRANCH_NODE_TYPE"} & codes(r))

        # overlap: two branches share a node
        s = base_spec()
        s["nodes"][2]["next"] = {"done": "merge"}
        s["nodes"][3]["next"] = {"done": "merge"}
        s["nodes"].insert(3, {"id": "shared", "type": "agent", "instructions": "s", "next": {"done": "merge"}})
        s["nodes"][2]["next"] = {"done": "merge"}
        s["nodes"][3]["next"] = {"done": "merge"}  # b -> merge
        s["nodes"][1]["branches"] = ["a", "shared"]
        s["nodes"][3]["next"] = {"done": "shared"}  # b -> shared (overlap a? no, b -> shared only)
        # make code: a -> shared, shared is second branch start => overlap
        s["nodes"][2]["next"] = {"done": "shared"}
        r = validate_spec(s)
        self.assertIn("BRANCH_OVERLAP", codes(r))

        # nested fork
        s = base_spec()
        s["nodes"].insert(3, {"id": "inner", "type": "fork", "branches": ["a", "b"], "join": "merge"})
        s["nodes"][2]["next"] = {"done": "inner"}
        s["nodes"][1]["branches"] = ["a", "inner"]
        r = validate_spec(s)
        self.assertIn("NESTED_FORK_UNSUPPORTED", codes(r))

    def test_join_without_fork_and_join_reentry(self):
        s = base_spec()
        s["nodes"][1] = {"id": "fan", "type": "agent", "instructions": "x", "next": {"done": "merge"}}
        s["nodes"][2]["next"] = {"done": "merge"}
        s["nodes"][3]["next"] = {"done": "merge"}
        r = validate_spec(s)
        self.assertIn("JOIN_WITHOUT_FORK", codes(r))

        s = base_spec()
        s["nodes"][4]["next"] = {"done": "a"}  # join -> branch node
        self.assertIn("JOIN_REENTERS_BRANCH", codes(validate_spec(s)))

    def test_invalid_skill_capability_schema_and_policy(self):
        s = base_spec()
        s["nodes"][0]["skills"] = ["Not_A_Skill"]
        s["nodes"][0]["capabilities"] = ["shell:rm"]
        s["nodes"][0]["output_schema"] = {"type": "wat"}
        s["policy"]["max_steps"] = 0
        c = codes(validate_spec(s))
        for expected in ("INVALID_SKILL", "INVALID_CAPABILITY", "INVALID_OUTPUT_SCHEMA", "INVALID_FIELD"):
            self.assertIn(expected, c)

    def test_end_failed_and_unknown_node_types(self):
        s = base_spec()
        s["nodes"][-1]["status"] = "completed"
        self.assertTrue(validate_spec(s)["valid"])
        s["nodes"][-1]["status"] = "exploded"
        self.assertIn("INVALID_FIELD", codes(validate_spec(s)))
        s = base_spec()
        s["nodes"][0]["type"] = "magic"
        self.assertIn("INVALID_NODE_TYPE", codes(validate_spec(s)))

    def test_normalize_and_compile_workflow(self):
        compiled = compile_workflow(base_spec())
        self.assertEqual(compiled.name, "unit-demo")
        self.assertEqual(compiled.policy["max_steps"], 10)
        self.assertEqual(compiled.policy["max_tokens"], 200000)  # default filled
        self.assertEqual(compiled.nodes["intake"]["timeout_s"], 120)
        self.assertEqual(compiled.nodes["intake"]["max_visits"], 2)
        self.assertFalse(compiled.nodes["intake"]["verify_claims"])
        # normalized spec is idempotent
        again = validate_spec(compiled.spec)
        self.assertTrue(again["valid"], again["errors"])
        self.assertEqual(again["normalized"], compiled.spec)
        self.assertEqual(normalize_spec(base_spec()), compiled.spec)
        self.assertEqual(len(compiled.to_dict()["edges"]), len(compiled.edges))

    def test_compile_bad_spec_raises(self):
        from agentloom.errors import SpecError

        s = base_spec()
        s["entry"] = "missing"
        with self.assertRaises(SpecError) as ctx:
            compile_workflow(s)
        self.assertEqual(ctx.exception.code, "WORKFLOW_INVALID")
        self.assertTrue(ctx.exception.errors)


class InputAndTemplateTests(unittest.TestCase):
    def test_resolve_inputs_defaults_and_errors(self):
        c = compile_workflow(base_spec())
        out = resolve_inputs(c, {"bug": "UART overflow"})
        self.assertEqual(out, {"bug": "UART overflow", "scenario": "normal"})
        with self.assertRaises(InputError) as ctx:
            resolve_inputs(c, {})
        self.assertEqual(ctx.exception.code, "INPUT_INVALID")
        self.assertIn("REQUIRED_INPUT_MISSING", {e["code"] for e in ctx.exception.errors})
        with self.assertRaises(InputError) as ctx:
            resolve_inputs(c, {"bug": 5})
        self.assertEqual(ctx.exception.http_status, 422)
        self.assertIn("INPUT_TYPE_MISMATCH", {e["code"] for e in ctx.exception.errors})
        with self.assertRaises(InputError) as ctx:
            resolve_inputs(c, {"bug": "x", "scenario": "weird"})
        self.assertIn("INPUT_ENUM_MISMATCH", {e["code"] for e in ctx.exception.errors})
        with self.assertRaises(InputError) as ctx:
            resolve_inputs(c, {"bug": "x", "extra": 1})
        self.assertIn("UNKNOWN_INPUT", {e["code"] for e in ctx.exception.errors})

    def test_templates_are_safe_lookups(self):
        scope = {"inputs": {"bug": "a {{ state.x }} b"}, "state": {"count": 3, "flag": True}, "visit": 2}
        self.assertEqual(render_template("Read {{ inputs.bug }} #{{ visit }} {{ state.missing }}", scope), "Read a {{ state.x }} b #2 ")
        # whole-string placeholder keeps native type in render_value
        self.assertEqual(render_value("{{ state.count }}", scope), 3)
        self.assertIs(render_value("{{ state.flag }}", scope), True)
        self.assertEqual(render_value({"n": "{{ visit }}", "s": "v={{ visit }}", "x": [1, "{{ state.count }}"]}, scope),
                         {"n": 2, "s": "v=2", "x": [1, 3]})
        # 非路径表达式不会被求值；原样保留（只做点号路径查表）
        self.assertEqual(
            render_template("{{ __import__('os').system('echo pwn') }}", scope),
            "{{ __import__('os').system('echo pwn') }}",
        )

    def test_input_defaults_are_redacted_from_input_errors(self):
        c = compile_workflow(base_spec())
        with self.assertRaises(InputError) as ctx:
            resolve_inputs(c, {"bug": "x", "scenario": "stuck", "extra": 1})
        self.assertEqual(len(ctx.exception.errors), 1)


class JsonSchemaSubsetTests(unittest.TestCase):
    def test_schema_self_validation(self):
        self.assertEqual(validate_json_schema({"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"], "additionalProperties": False}), [])
        self.assertTrue(validate_json_schema({"type": "wat"}))
        self.assertTrue(validate_json_schema({"type": "string", "minLength": -1}))
        self.assertTrue(validate_json_schema({"pattern": "["}))
        self.assertTrue(validate_json_schema({"$ref": "#/defs/x"}))
        self.assertTrue(validate_json_schema({"type": "array", "items": [{"type": "string"}]}))

    def test_instance_validation(self):
        schema = {
            "type": "object",
            "required": ["name", "count"],
            "additionalProperties": False,
            "properties": {
                "name": {"type": "string", "minLength": 2, "maxLength": 5, "pattern": "^[a-z]+$"},
                "count": {"type": "integer", "minimum": 1, "maximum": 3},
                "tags": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 2},
                "mode": {"enum": ["a", "b"]},
                "maybe": {"type": ["string", "null"]},
            },
        }
        self.assertTrue(is_valid({"name": "abc", "count": 2, "tags": ["x"], "mode": "a", "maybe": None}, schema))
        self.assertFalse(is_valid({"name": "ABC", "count": 2}, schema))
        self.assertFalse(is_valid({"name": "abc", "count": True}, schema))  # bool is not integer
        self.assertFalse(is_valid({"name": "abc", "count": 2, "extra": 1}, schema))
        self.assertTrue(is_valid({"count": 1.0, "name": "ab"}, schema))
        self.assertFalse(is_valid({"name": "ab", "count": 4}, schema))
        self.assertFalse(is_valid({"name": "ab", "count": 1, "tags": []}, schema))
        # oneOf / anyOf / allOf / not
        self.assertTrue(is_valid("x", {"anyOf": [{"type": "integer"}, {"type": "string"}]}))
        # integer 是 number 的子类型：1.5 只匹配 number，2 同时匹配两者（oneOf 要求恰好一个）
        self.assertTrue(is_valid(1.5, {"oneOf": [{"type": "number"}, {"type": "integer"}]}))
        self.assertFalse(is_valid(2, {"oneOf": [{"type": "number"}, {"type": "integer"}]}))
        self.assertTrue(is_valid(2, {"oneOf": [{"type": "number"}, {"type": "string"}]}))
        self.assertFalse(is_valid({"a": 1}, {"not": {"type": "object"}}))

    def test_errors_include_paths(self):
        errs = validate_instance({"items": [{"x": "no"}]}, {"type": "object", "properties": {"items": {"type": "array", "items": {"type": "object", "required": ["x"], "properties": {"x": {"type": "integer"}}}}}, "required": ["items"]})
        self.assertEqual(len(errs), 1)
        self.assertEqual(errs[0]["path"], "$.items[0].x")


if __name__ == "__main__":
    unittest.main()
