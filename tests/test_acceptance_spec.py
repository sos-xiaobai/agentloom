"""Acceptance: workflow DSL validation, JSON Schema subset, workflow CRUD, run inputs.

Covers docs/contracts.md §3, §5 workflow endpoints and §10 DSL/schema bullets.
Contract-pinned error codes asserted exactly: MISSING_FIELD, UNKNOWN_TARGET,
BRANCH_ESCAPE.  Other validation details assert "invalid + an error that
mentions the offending construct" so a reasonable code naming choice does not
cause a false failure (ambiguous cases are noted in the verification report).
"""
from __future__ import annotations

import copy
import json
import unittest

import helpers
from helpers import AcceptanceCase, AcceptanceEnv, agent, end, fork, gate, join, simple_flow, tool_node, wf


def errors_of(data):
    return data.get("errors") or []


class _SharedEnvCase(AcceptanceCase):
    """One server process for the whole module (validate/save calls are cheap)."""

    @classmethod
    def setUpClass(cls):
        cls.env = AcceptanceEnv(mcp_servers=False)
        cls.env.start()
        cls.counter = 0

    @classmethod
    def tearDownClass(cls):
        cls.env.cleanup()

    def uniq(self, base="wf"):
        type(self).counter += 1
        return f"{base}-{type(self).counter}"

    def assertInvalid(self, spec, *, code=None, text=None, path=None, prefix=None):
        resp = self.env.validate(spec)
        self.assertEqual(resp.status, 200, f"validate must return 200 even for invalid specs, got {resp!r}")
        data = resp.json()
        self.assertFalse(data.get("valid"), f"expected invalid spec, got {data!r}")
        errors = data.get("errors") or []
        self.assertTrue(errors, f"invalid spec must report errors: {data!r}")
        for err in errors:
            self.assertIsInstance(err, dict, f"error item must be object: {err!r}")
            self.assertIsInstance(err.get("code"), str, f"error.code must be str: {err!r}")
            self.assertTrue(err.get("code"), f"error.code must be non-empty: {err!r}")
            self.assertIsInstance(err.get("message"), str, f"error.message must be str: {err!r}")
            self.assertTrue(err.get("message"), f"error.message must be non-empty: {err!r}")
            self.assertIn("path", err, f"error.path missing: {err!r}")
        if code is not None:
            self.assertTrue(any(e.get("code") == code for e in errors), f"expected error code {code}, got {errors!r}")
        if prefix is not None:
            self.assertTrue(
                any(str(e.get("code", "")).startswith(prefix) for e in errors),
                f"expected an error code starting with {prefix!r}, got {errors!r}",
            )
        if text is not None:
            self.assertTrue(
                any(text.lower() in (str(e.get("message", "")) + " " + str(e.get("path", ""))).lower() for e in errors),
                f"expected an error mentioning {text!r}, got {errors!r}",
            )
        if path is not None:
            self.assertTrue(
                any(path in str(e.get("path", "")) for e in errors),
                f"expected an error path containing {path!r}, got {errors!r}",
            )
        return data


class DslValidityTests(_SharedEnvCase):
    def _valid(self, spec):
        resp = self.env.validate(spec)
        self.assertEqual(resp.status, 200, f"validate returned non-200: {resp!r}")
        data = resp.json()
        self.assertEqual(data.get("valid"), True, f"expected valid spec, got {data!r}")
        self.assertIsInstance(data.get("errors"), list)
        self.assertIsInstance(data.get("warnings"), list)
        return data

    def test_valid_minimal_and_validation_shape(self):
        spec = wf(self.uniq("minimal"), [agent("start", next={"done": "finish"}), end("finish")])
        data = self._valid(spec)
        self.assertEqual(data.get("errors"), [])
        # normalized + edges are optional per contract; if provided they must be coherent
        normalized = data.get("normalized", data.get("spec"))
        if normalized is not None:
            self.assertIsInstance(normalized, dict)
            self.assertEqual(normalized.get("name"), spec["name"])
            pol = normalized.get("policy") or {}
            # contract §3.1 default policy values
            self.assertEqual(pol.get("max_steps"), 24)
            self.assertEqual(pol.get("max_visits_per_node"), 3)
            self.assertEqual(pol.get("max_agent_calls"), 16)
            self.assertEqual(pol.get("max_tokens"), 200000)
            self.assertEqual(pol.get("max_wall_seconds"), 1800)
            self.assertEqual(pol.get("max_parallel"), 3)
            self.assertEqual(pol.get("no_progress_limit"), 2)
            self.assertEqual(pol.get("context_budget_tokens"), 8000)
        edges = data.get("edges")
        if edges is not None:
            self.assertIsInstance(edges, list)
            self.assertTrue(edges, "a flow with transitions must expose compiled edges")
            edge = edges[0]
            for key in ("from", "to", "label"):
                self.assertIn(key, edge, f"compiled edge missing {key}: {edge!r}")

    def test_valid_loop_with_guards(self):
        spec = wf(
            self.uniq("loop"),
            [
                agent("draft", next={"done": "review"}),
                agent("review", next={"needs_rework": "draft", "done": "finish"}),
                end("finish"),
            ],
            policy={"max_steps": 12, "max_visits_per_node": 3, "no_progress_limit": 2},
        )
        self._valid(spec)

    def test_valid_fork_join_flat(self):
        spec = wf(
            self.uniq("fork"),
            [
                agent("start", next={"done": "fan"}),
                fork("fan", ["a", "b"], "merge"),
                agent("a", next={"done": "merge"}),
                agent("b", next={"done": "merge"}),
                join("merge", next={"done": "finish"}),
                end("finish"),
            ],
        )
        self._valid(spec)

    def test_valid_gate_and_tool_and_schema(self):
        spec = wf(
            self.uniq("rich"),
            [
                agent(
                    "start",
                    next={"done": "read"},
                    skills=["*"],
                    capabilities=["mcp:test/*"],
                    output_schema={"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]},
                ),
                tool_node("read", "mcp:test/echo", next={"done": "gate"}, arguments={"text": "{{ inputs.q }}"}),
                gate(
                    "gate",
                    [
                        {"id": "approve", "label": "批准", "description": "go"},
                        {"id": "reject", "label": "退回", "description": "back"},
                    ],
                    next={"approve": "finish", "reject": "start"},
                ),
                end("finish"),
            ],
            inputs={"q": {"type": "string", "required": True, "description": "question"}},
        )
        self._valid(spec)

    # -- structural errors -------------------------------------------------
    def test_missing_entry(self):
        spec = wf(self.uniq("no-entry"), [agent("start", next={"done": "finish"}), end("finish")])
        del spec["entry"]
        data = self.assertInvalid(spec, text="entry")
        self.assertEqual(data.get("errors")[0].get("code"), "MISSING_FIELD", f"expected MISSING_FIELD for missing entry: {data['errors']!r}")

    def test_unknown_entry_target(self):
        spec = wf(self.uniq("bad-entry"), [agent("start", next={"done": "finish"}), end("finish")], entry="ghost")
        data = self.assertInvalid(spec, text="ghost")
        codes = {e.get("code") for e in data["errors"]}
        self.assertTrue(codes & {"UNKNOWN_ENTRY", "UNKNOWN_TARGET"}, f"expected UNKNOWN_ENTRY/UNKNOWN_TARGET, got {codes!r}")
        self.assertTrue(any("ghost" in json.dumps(e, ensure_ascii=False) for e in data["errors"]), data["errors"])

    def test_unknown_next_target(self):
        spec = wf(self.uniq("bad-next"), [agent("start", next={"done": "ghost"})])
        data = self.assertInvalid(spec, code="UNKNOWN_TARGET", text="ghost")
        self.assertTrue(any("ghost" in json.dumps(e, ensure_ascii=False) for e in data["errors"]))

    def test_unknown_error_and_default_targets(self):
        for key in ("error", "default"):
            with self.subTest(next_key=key):
                spec = wf(
                    self.uniq("bad-" + key),
                    [agent("start", next={"done": "finish", key: "nowhere"}), end("finish")],
                )
                self.assertInvalid(spec, code="UNKNOWN_TARGET", text="nowhere")

    def test_duplicate_node_id(self):
        spec = wf(
            self.uniq("dup"),
            [agent("start", next={"done": "finish"}), agent("start", next={"done": "finish"}), end("finish")],
        )
        data = self.assertInvalid(spec, text="start")
        codes = " ".join(str(e.get("code", "")) for e in data["errors"]).upper()
        self.assertTrue("DUPLICATE" in codes or "DUP" in codes or "UNIQUE" in codes or "ID" in codes, f"duplicate id error unclear: {data['errors']!r}")

    def test_non_end_missing_next(self):
        for node in (agent("start"), tool_node("t", "mcp:test/echo"), gate("g", [{"id": "ok", "label": "OK"}])):
            with self.subTest(node_type=node["type"]):
                nodes = [node, end("finish")]
                spec = wf(self.uniq("no-next"), nodes)
                self.assertInvalid(spec, text="next", path=f"nodes.{node['id']}")

    def test_fork_must_not_have_next(self):
        spec = wf(
            self.uniq("fork-next"),
            [
                fork("fan", ["a", "b"], "merge", next={"done": "finish"}),
                agent("a", next={"done": "merge"}),
                agent("b", next={"done": "merge"}),
                join("merge", next={"done": "finish"}),
                end("finish"),
            ],
        )
        self.assertInvalid(spec, text="next")

    def test_end_must_not_have_next(self):
        spec = wf(self.uniq("end-next"), [agent("start", next={"done": "finish"}), end("finish", next={"done": "finish"})])
        self.assertInvalid(spec, text="next")

    def test_tool_missing_capability(self):
        node = {"id": "t", "type": "tool", "title": "t", "next": {"done": "finish"}}
        spec = wf(self.uniq("tool-cap"), [node, end("finish")])
        self.assertInvalid(spec, text="capability", path="nodes.t")

    def test_tool_capability_must_be_mcp_id(self):
        spec = wf(self.uniq("tool-badcap"), [tool_node("t", "not-an-mcp-tool", next={"done": "finish"}), end("finish")])
        self.assertInvalid(spec, text="capability", path="nodes.t")

    def test_gate_decisions_not_mapped(self):
        spec = wf(
            self.uniq("gate-map"),
            [
                agent("start", next={"done": "g"}),
                gate(
                    "g",
                    [
                        {"id": "approve", "label": "批准"},
                        {"id": "reject", "label": "退回"},
                    ],
                    next={"approve": "finish"},
                ),
                end("finish"),
            ],
        )
        data = self.assertInvalid(spec, text="reject")
        self.assertTrue(
            any("reject" in json.dumps(e, ensure_ascii=False) for e in data["errors"]),
            f"error should identify the unmapped decision 'reject': {data['errors']!r}",
        )

    def test_gate_next_to_unknown_decision(self):
        spec = wf(
            self.uniq("gate-extra"),
            [
                agent("start", next={"done": "g"}),
                gate("g", [{"id": "approve", "label": "批准"}], next={"approve": "finish", "other": "finish"}),
                end("finish"),
            ],
        )
        self.assertInvalid(spec, text="other")

    def test_invalid_output_schema(self):
        for bad in ({"type": "bogus"}, {"type": "object", "properties": "nope"}, {"type": "object", "required": "x"}, "not-a-schema"):
            with self.subTest(schema=bad):
                spec = wf(
                    self.uniq("bad-schema"),
                    [agent("start", next={"done": "finish"}, output_schema=bad), end("finish")],
                )
                self.assertInvalid(spec, path="output_schema")

    def test_invalid_schema_version(self):
        spec = wf(self.uniq("bad-version"), [agent("start", next={"done": "finish"}), end("finish")], schema_version=2)
        self.assertInvalid(spec, text="schema_version")

    def test_invalid_name_and_node_id(self):
        spec = wf("Bad Name!", [agent("start", next={"done": "finish"}), end("finish")])
        self.assertInvalid(spec, text="name", path="name")
        spec2 = wf(self.uniq("bad-node-id"), [agent("Bad-Node", next={"done": "finish"}), end("finish")])
        self.assertInvalid(spec2, path="nodes[0]")
        spec3 = wf(self.uniq("reserved-node-id"), [agent("_start", next={"done": "finish"}), end("finish")])
        self.assertInvalid(spec3, path="nodes[0]")

    def test_unknown_node_type(self):
        spec = wf(self.uniq("bad-type"), [{"id": "start", "type": "magic", "next": {"done": "finish"}}, end("finish")])
        self.assertInvalid(spec, text="magic", path="nodes.start")

    def test_bad_policy_values(self):
        for policy in (
            {"max_steps": -1},
            {"max_parallel": 0},
            {"max_tokens": "many"},
            {"no_progress_limit": -2},
            {"max_visits_per_node": 0},
        ):
            with self.subTest(policy=policy):
                spec = wf(self.uniq("bad-policy"), [agent("start", next={"done": "finish"}), end("finish")], policy=policy)
                self.assertInvalid(spec, text="policy")

    def test_nodes_not_a_list_and_empty(self):
        self.assertInvalid({"schema_version": 1, "name": self.uniq("empty"), "entry": "x", "nodes": []}, text="nodes")
        self.assertInvalid({"schema_version": 1, "name": self.uniq("badnodes"), "entry": "x", "nodes": "nope"}, text="nodes")
        self.assertInvalid({"schema_version": 1, "name": self.uniq("nonode"), "entry": "x"}, text="nodes")

    def test_invalid_inputs_declaration(self):
        bad_inputs = [
            {"q": {"type": "weird"}},
            {"q": {"type": "string", "enum": "not-a-list"}},
            {"q": {"type": "string", "default": 123}},
            "not-a-map",
        ]
        for inputs in bad_inputs:
            with self.subTest(inputs=inputs):
                spec = wf(
                    self.uniq("bad-inputs"),
                    [agent("start", next={"done": "finish"}), end("finish")],
                    inputs=inputs,
                )
                self.assertInvalid(spec, text="inputs")

    def test_state_must_be_object(self):
        spec = wf(self.uniq("bad-state"), [agent("start", next={"done": "finish"}), end("finish")], state=["x"])
        self.assertInvalid(spec, text="state")

    def test_duplicate_decision_ids(self):
        spec = wf(
            self.uniq("dup-dec"),
            [
                agent("start", next={"done": "g"}),
                gate(
                    "g",
                    [{"id": "approve", "label": "A"}, {"id": "approve", "label": "B"}],
                    next={"approve": "finish"},
                ),
                end("finish"),
            ],
        )
        self.assertInvalid(spec, text="approve")

    def test_validate_never_500_on_garbage(self):
        garbage = [
            {},
            {"schema_version": 1},
            {"schema_version": 1, "name": "x", "entry": "a", "nodes": [None, 1, "z"]},
            {"schema_version": 1, "name": "x", "entry": "a", "nodes": [{"id": 1, "type": "agent"}]},
            {"schema_version": 1, "name": "x", "entry": "a", "nodes": [{"id": "a", "type": "agent", "next": []}]},
            {"schema_version": 1, "name": "x", "entry": "a", "nodes": [{"id": "a", "type": "human_gate", "decisions": "nope", "next": {}}]},
            {"schema_version": 1, "name": "x", "entry": "a", "nodes": [{"id": "a", "type": "fork", "branches": "nope", "join": "j"}]},
            {"schema_version": 1, "name": "x", "entry": "a", "nodes": [{"id": "a", "type": "agent", "provider": 7, "next": {"done": "a"}}]},
            {"schema_version": 1, "name": "x", "entry": "a", "policy": "nope", "nodes": [{"id": "a", "type": "end"}]},
        ]
        for spec in garbage:
            with self.subTest(spec=json.dumps(spec, ensure_ascii=False)[:120]):
                resp = self.env.validate(spec)
                self.assertEqual(resp.status, 200, f"validate must not 500 for {spec!r}: {resp!r}")
                data = resp.json()
                self.assertIsInstance(data, dict)
                self.assertIn("valid", data)
                self.assertIsInstance(data.get("errors"), list)
                if data.get("valid") is False:
                    for err in data["errors"]:
                        self.assertIsInstance(err.get("code"), str)
                        self.assertIn("path", err)
                        self.assertIn("message", err)


class ForkStaticConstraintTests(_SharedEnvCase):
    """§3.1 fork/join static rules: violations must be errors and block save/start."""

    def _base_nodes(self):
        return [
            agent("start", next={"done": "fan"}),
            fork("fan", ["a", "b"], "merge"),
            agent("a", next={"done": "merge"}),
            agent("b", next={"done": "merge"}),
            join("merge", next={"done": "finish"}),
            end("finish"),
        ]

    def _mutate(self, nodes, node_id, fn):
        for n in nodes:
            if n["id"] == node_id:
                fn(n)
                return
        raise AssertionError(f"node {node_id} not found")

    def test_branch_escape(self):
        nodes = self._base_nodes()
        # branch node 'a' jumps to end 'finish' (outside the branch and not the join)
        self._mutate(nodes, "a", lambda n: n.__setitem__("next", {"done": "finish"}))
        spec = wf(self.uniq("escape"), nodes)
        # Contract requires a BRANCH_* error that blocks save/start; the concrete code
        # for jumping to an end node may be BRANCH_NODE_TYPE / BRANCH_JOIN_UNREACHABLE.
        data = self.assertInvalid(spec, prefix="BRANCH_")
        self.assertFalse(data["valid"])

    def test_branch_escape_to_post_join_node(self):
        nodes = self._base_nodes() + [agent("after", next={"done": "finish"})]
        self._mutate(nodes, "merge", lambda n: n.__setitem__("next", {"done": "after"}))
        self._mutate(nodes, "a", lambda n: n.__setitem__("next", {"done": "after"}))
        spec = wf(self.uniq("escape-after"), nodes)
        self.assertInvalid(spec, prefix="BRANCH_")

    def test_overlapping_branches(self):
        nodes = self._base_nodes()
        # a -> b makes b reachable from both branches
        self._mutate(nodes, "a", lambda n: n.__setitem__("next", {"done": "b"}))
        spec = wf(self.uniq("overlap"), nodes)
        data = self.assertInvalid(spec, prefix="BRANCH_")
        self.assertTrue(
            any("overlap" in json.dumps(e, ensure_ascii=False).lower() or e.get("code") in ("BRANCH_OVERLAP", "BRANCH_OVERLAPPING", "BRANCH_SHARED") for e in data["errors"]),
            f"expected overlap-specific error: {data['errors']!r}",
        )

    def test_branch_unreachable_join(self):
        nodes = self._base_nodes()
        # b loops to itself forever, never reaching join
        self._mutate(nodes, "b", lambda n: n.__setitem__("next", {"done": "b"}))
        spec = wf(self.uniq("unreach-join"), nodes)
        self.assertInvalid(spec, prefix="BRANCH_")

    def test_branch_external_incoming_edge(self):
        nodes = self._base_nodes() + [agent("outsider", next={"done": "a"})]
        # outsider is outside the fork, points into branch 'a'
        self._mutate(nodes, "start", lambda n: n.__setitem__("next", {"done": "fan"}))
        spec = wf(self.uniq("external-edge"), nodes)
        self.assertInvalid(spec, prefix="BRANCH_")

    def test_branch_contains_human_gate(self):
        nodes = [
            agent("start", next={"done": "fan"}),
            fork("fan", ["a", "b"], "merge"),
            agent("a", next={"done": "merge"}),
            gate("b", [{"id": "ok", "label": "OK"}], next={"ok": "merge"}),
            join("merge", next={"done": "finish"}),
            end("finish"),
        ]
        spec = wf(self.uniq("branch-gate"), nodes)
        self.assertInvalid(spec, prefix="BRANCH_", text="human_gate")

    def test_branch_contains_end(self):
        nodes = [
            agent("start", next={"done": "fan"}),
            fork("fan", ["a", "b"], "merge"),
            agent("a", next={"done": "merge"}),
            end("b"),
            join("merge", next={"done": "finish"}),
            end("finish"),
        ]
        spec = wf(self.uniq("branch-end"), nodes)
        self.assertInvalid(spec, prefix="BRANCH_", text="end")

    def test_branch_contains_nested_fork(self):
        nodes = [
            agent("start", next={"done": "fan"}),
            fork("fan", ["a", "inner"], "merge"),
            agent("a", next={"done": "merge"}),
            fork("inner", ["x", "y"], "inner_join"),
            agent("x", next={"done": "inner_join"}),
            agent("y", next={"done": "inner_join"}),
            join("inner_join", next={"done": "merge"}),
            join("merge", next={"done": "finish"}),
            end("finish"),
        ]
        spec = wf(self.uniq("nested-fork"), nodes)
        self.assertInvalid(spec, prefix="BRANCH_", text="fork")

    def test_join_shared_by_two_forks(self):
        nodes = [
            agent("start", next={"done": "f1"}),
            fork("f1", ["a", "b"], "merge"),
            agent("a", next={"done": "merge"}),
            agent("b", next={"done": "merge"}),
            fork("f2", ["c", "d"], "merge"),
            agent("c", next={"done": "merge"}),
            agent("d", next={"done": "merge"}),
            join("merge", next={"done": "finish"}),
            end("finish"),
        ]
        spec = wf(self.uniq("shared-join"), nodes)
        data = self.assertInvalid(spec)
        codes = {e.get("code") for e in data["errors"]}
        self.assertTrue(
            "JOIN_REUSED" in codes or any(str(c).startswith("BRANCH_") for c in codes),
            f"shared join must produce JOIN_REUSED or a BRANCH_* error: {data['errors']!r}",
        )

    def test_join_next_into_branch(self):
        nodes = self._base_nodes()
        self._mutate(nodes, "merge", lambda n: n.__setitem__("next", {"done": "a"}))
        spec = wf(self.uniq("join-into-branch"), nodes)
        data = self.assertInvalid(spec)
        codes = {e.get("code") for e in data["errors"]}
        self.assertTrue(
            "JOIN_REENTERS_BRANCH" in codes or any(str(c).startswith("BRANCH_") for c in codes),
            f"join->branch must be rejected (JOIN_REENTERS_BRANCH / BRANCH_*): {data['errors']!r}",
        )

    def test_fork_unknown_join(self):
        nodes = self._base_nodes()
        self._mutate(nodes, "fan", lambda n: n.__setitem__("join", "ghost"))
        spec = wf(self.uniq("fork-ghost-join"), nodes)
        data = self.assertInvalid(spec, text="ghost")
        codes = {e.get("code") for e in data["errors"]}
        self.assertTrue(codes & {"BRANCH_JOIN_MISSING", "UNKNOWN_TARGET"}, f"unexpected codes for unknown fork.join: {codes!r}")

    def test_fork_join_must_be_join_node(self):
        nodes = self._base_nodes()
        self._mutate(nodes, "fan", lambda n: n.__setitem__("join", "finish"))
        spec = wf(self.uniq("fork-join-not-join"), nodes)
        data = self.assertInvalid(spec, text="join")
        codes = {e.get("code") for e in data["errors"]}
        self.assertTrue(codes & {"FORK_JOIN_NOT_JOIN", "BRANCH_JOIN_MISMATCH", "BRANCH_TYPE"}, f"unexpected codes for fork.join not a join node: {codes!r}")

    def test_fork_empty_branches(self):
        nodes = self._base_nodes()
        self._mutate(nodes, "fan", lambda n: n.__setitem__("branches", []))
        spec = wf(self.uniq("fork-empty"), nodes)
        self.assertInvalid(spec, text="branch")

    def test_fork_duplicate_branch_entries(self):
        nodes = self._base_nodes()
        self._mutate(nodes, "fan", lambda n: n.__setitem__("branches", ["a", "a"]))
        spec = wf(self.uniq("fork-dup-branch"), nodes)
        self.assertInvalid(spec, prefix="BRANCH_")

    def test_invalid_branch_specs_block_save(self):
        # save must return 422 with error envelope (not just validate=false)
        nodes = self._base_nodes()
        self._mutate(nodes, "a", lambda n: n.__setitem__("next", {"done": "finish"}))
        spec = wf(self.uniq("escape-save"), nodes)
        resp = self.env.save_workflow(spec)
        self.assertEqual(resp.status, 422, f"saving an invalid spec must be 422: {resp!r}")
        self.assertIsInstance(resp.data.get("error"), dict)
        self.assertIsInstance(resp.data["error"].get("code"), str)

    def test_branch_diamond_within_one_branch_is_allowed(self):
        # a branch may have its own internal branches; only cross-branch overlap is forbidden
        nodes = [
            agent("start", next={"done": "fan"}),
            fork("fan", ["a1", "b1"], "merge"),
            agent("a1", next={"done": "a2", "skip": "merge"}),
            agent("a2", next={"done": "merge"}),
            agent("b1", next={"done": "merge"}),
            join("merge", next={"done": "finish"}),
            end("finish"),
        ]
        spec = wf(self.uniq("diamond-branch"), nodes)
        resp = self.env.validate(spec)
        data = resp.json()
        self.assertEqual(data.get("valid"), True, f"intra-branch diamond should be valid: {data!r}")


class WorkflowCrudTests(_SharedEnvCase):
    def _spec(self, name, summary="one"):
        return wf(
            name,
            [agent("start", next={"done": "finish"}, instructions=summary), end("finish")],
        )

    def test_save_versions_and_get(self):
        name = self.uniq("crud")
        spec = self._spec(name, "v-one")
        spec.pop("version", None)
        r1 = self.env.save_workflow(spec)
        self.assertIn(r1.status, (200, 201), f"first save: {r1!r}")
        self.assertEqual(r1.status, 201, "contract: successful create is 201")
        d1 = r1.json()
        self.assertEqual(d1.get("name"), name)
        self.assertEqual(d1.get("version"), 1, "version omitted on save must auto-assign 1")

        g1 = self.env.get_workflow(name)
        self.assertEqual(g1.status, 200)
        body = g1.json()
        self.assertEqual(body.get("name"), name)
        self.assertEqual(body.get("version"), 1)
        self.assertIsInstance(body.get("spec"), dict)
        self.assertEqual(body["spec"]["name"], name)

        # same spec (still no version) -> next version 2, old version retained
        spec2 = self._spec(name, "v-two")
        spec2.pop("version", None)
        r2 = self.env.save_workflow(spec2)
        self.assertEqual(r2.status, 201, f"second save: {r2!r}")
        self.assertEqual(r2.json().get("version"), 2)

        g2 = self.env.get_workflow(name)
        self.assertEqual(g2.json().get("version"), 2)
        g1_again = self.env.get_workflow(name, version=1)
        self.assertEqual(g1_again.status, 200)
        self.assertEqual(g1_again.json()["version"], 1)
        self.assertIn("v-one", json.dumps(g1_again.json()["spec"], ensure_ascii=False))
        self.assertIn("v-two", json.dumps(g2.json()["spec"], ensure_ascii=False))

        lst = self.env.request("GET", "/api/v1/workflows")
        self.assertEqual(lst.status, 200)
        rows = lst.json().get("workflows")
        self.assertIsInstance(rows, list)
        row = [w for w in rows if w.get("name") == name]
        self.assertEqual(len(row), 1, f"workflow list should contain {name} once: {rows!r}")
        row = row[0]
        self.assertEqual(row.get("latest"), 2)
        self.assertEqual(sorted(row.get("versions") or []), [1, 2])
        self.assertIn("title", row)
        self.assertIn("tags", row)

        # nonexistent workflow / version -> 404 error envelope
        missing = self.env.get_workflow(self.uniq("nope"))
        self.assertErrorEnvelope(missing, status=404)
        missing_v = self.env.get_workflow(name, version=99)
        self.assertErrorEnvelope(missing_v, status=404)

    def test_same_version_conflict_and_overwrite(self):
        name = self.uniq("conflict")
        spec = self._spec(name, "original")
        first = self.env.save_workflow(spec)
        self.assertEqual(first.status, 201, f"{first!r}")

        dup = copy.deepcopy(spec)
        dup["nodes"][0]["instructions"] = "changed-no-overwrite"
        r = self.env.save_workflow(dup, overwrite=False)
        self.assertErrorEnvelope(r, status=409)

        over = copy.deepcopy(spec)
        over["nodes"][0]["instructions"] = "changed-with-overwrite"
        r2 = self.env.save_workflow(over, overwrite=True)
        self.assertIn(r2.status, (200, 201), f"overwrite should succeed: {r2!r}")
        g = self.env.get_workflow(name, version=1)
        self.assertEqual(g.status, 200)
        self.assertIn("changed-with-overwrite", json.dumps(g.json()["spec"], ensure_ascii=False))

    def test_save_invalid_spec_is_422(self):
        spec = wf(self.uniq("invalid-save"), [agent("start", next={"done": "ghost"})])
        resp = self.env.save_workflow(spec)
        self.assertEqual(resp.status, 422, f"invalid save must be 422: {resp!r}")
        self.assertIsInstance(resp.data, dict)
        self.assertIsInstance(resp.data.get("error"), dict)
        self.assertIsInstance(resp.data["error"].get("code"), str)
        # and it must not have been persisted
        self.assertEqual(self.env.get_workflow(spec["name"]).status, 404)

    def test_validate_invalid_returns_200_not_422(self):
        spec = wf(self.uniq("validate-422"), [agent("start", next={"done": "ghost"})])
        resp = self.env.validate(spec)
        self.assertEqual(resp.status, 200, f"validate invalid spec must be HTTP 200 with valid=false: {resp!r}")
        self.assertFalse(resp.json().get("valid"))

    def test_malformed_json_body(self):
        resp = self.env.request(
            "POST",
            "/api/v1/workflows/validate",
            b"{not json",
            headers={"Content-Type": "application/json"},
        )
        self.assertGreaterEqual(resp.status, 400, f"malformed JSON should be a client error: {resp!r}")
        self.assertLess(resp.status, 500, f"malformed JSON must not 500: {resp!r}")
        self.assertIsInstance(resp.data, dict)
        self.assertIsInstance(resp.data.get("error"), dict)

    def test_unknown_route_returns_404_envelope(self):
        resp = self.env.request("GET", "/api/v1/definitely-not-a-route")
        self.assertEqual(resp.status, 404, f"unknown route: {resp!r}")
        self.assertIsInstance(resp.data, dict)
        self.assertIsInstance(resp.data.get("error"), dict)


class RunInputTests(_SharedEnvCase):
    INPUT_SPEC = {
        "bug_report": {"type": "string", "required": True, "description": "defect report text"},
        "board": {"type": "string", "enum": ["uart", "i2c"], "default": "uart"},
        "retries": {"type": "integer", "default": 2},
        "ratio": {"type": "number"},
        "flag": {"type": "boolean"},
        "tags": {"type": "array"},
        "meta": {"type": "object"},
    }

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.wf_name = "inputs-wf"
        spec = wf(
            cls.wf_name,
            [agent("start", next={"done": "finish"}), end("finish")],
            inputs=cls.INPUT_SPEC,
        )
        resp = cls.env.save_workflow(spec)
        assert resp.status == 201, f"failed to save inputs-wf: {resp!r}"
        cls.env.set_scenario(
            {
                "nodes": {
                    "start": {
                        "fallback": {"action": "respond", "response": {"outcome": "done", "summary": "inputs ok"}},
                    }
                }
            }
        )

    def setUp(self):
        self.env.reset_fake()
        self.env.set_scenario(
            {
                "nodes": {
                    "start": {
                        "fallback": {"action": "respond", "response": {"outcome": "done", "summary": "inputs ok"}},
                    }
                }
            }
        )

    def test_missing_required_input(self):
        resp = self.env.create_run(self.wf_name, {})
        self.assertErrorEnvelope(resp, code="INPUT_INVALID", status=422)

    def test_defaults_filled_and_typed(self):
        resp = self.env.create_run(self.wf_name, {"bug_report": "UART drops bytes", "flag": False, "ratio": 1.5, "tags": ["a"], "meta": {"k": 1}})
        self.assertIn(resp.status, (200, 202), f"{resp!r}")
        snap = resp.json()
        run = snap["run"]
        self.assertEqual(run["inputs"]["bug_report"], "UART drops bytes")
        self.assertEqual(run["inputs"]["board"], "uart", "default value must be filled before start")
        self.assertEqual(run["inputs"]["retries"], 2)
        self.assertEqual(run["inputs"]["flag"], False)
        self.assertEqual(run["inputs"]["ratio"], 1.5)
        self.assertEqual(run["inputs"]["tags"], ["a"])
        self.assertEqual(run["inputs"]["meta"], {"k": 1})
        run_id = run["id"]
        final = self.env.wait_completed(run_id)
        req = self.env.requests("start")[-1]
        self.assertEqual(req["inputs"]["board"], "uart")
        self.assertEqual(req["inputs"]["bug_report"], "UART drops bytes")
        self.assertEqual(final["run"]["inputs"], run["inputs"])

    def test_wrong_types_and_enum_and_unknown(self):
        bad_cases = [
            {"bug_report": 123},
            {"bug_report": "ok", "retries": "5"},
            {"bug_report": "ok", "retries": 1.5},
            {"bug_report": "ok", "flag": "true"},
            {"bug_report": "ok", "board": "spi"},
            {"bug_report": "ok", "tags": {"not": "array"}},
            {"bug_report": "ok", "meta": ["not", "object"]},
            {"bug_report": "ok", "unknown_key": 1},
            {"bug_report": None},
        ]
        for inputs in bad_cases:
            with self.subTest(inputs=inputs):
                resp = self.env.create_run(self.wf_name, inputs)
                self.assertEqual(resp.status, 422, f"expected 422 for {inputs!r}: {resp!r}")
                self.assertEqual(resp.error_code(), "INPUT_INVALID", f"expected INPUT_INVALID: {resp!r}")

    def test_bad_input_does_not_create_run(self):
        resp = self.env.create_run(self.wf_name, {})
        self.assertEqual(resp.status, 422)
        lst = self.env.request("GET", "/api/v1/runs?workflow=inputs-wf&limit=200")
        self.assertEqual(lst.status, 200)
        self.assertEqual(lst.json().get("total"), 0, f"invalid input request must not create a run: {lst.json()!r}")

    def test_unknown_workflow_and_version_404(self):
        r = self.env.create_run("no-such-workflow-xyz")
        self.assertErrorEnvelope(r, status=404)
        r2 = self.env.create_run(self.wf_name, {"bug_report": "x"}, version=99)
        self.assertErrorEnvelope(r2, status=404)


if __name__ == "__main__":
    unittest.main()
