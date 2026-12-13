"""Tools marked for approval (decision 0021): the policy the mcp-test module renders, the setting it
reads, and that its refusal is the one the gateway's acceptance check looks for."""
import importlib.util
import os
import unittest

import rendered
from gateway_limits_test import EXAMPLE, ROOT, kustomize
from platformctl import common, settings, values

MCP_TEST = os.path.join(ROOT, "modules", "mcp-test", "profiles", "local")
SPEC = importlib.util.spec_from_file_location(
    "acceptance", os.path.join(ROOT, "modules", "gateway", "tests", "acceptance.py"))
acceptance = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(acceptance)

# Checked against the pinned gateway with tokens from the pinned identity provider: a token signed in
# within max_age passes, a refreshed one past it, an older one and one without auth_time are refused.
CONDITION = ('mcp.params.name in ["get-env"] && !(has(jwt.auth_time) && '
             'timestamp(int(jwt.auth_time)) + duration("${PLATFORM_APPROVAL_MAX_AGE}s") >= request.startTime)')


def approval_policy(docs):
    found = [d for d in docs if d.get("kind") == "AgentgatewayPolicy" and d["metadata"]["name"] == "mcp-test-approval"]
    assert len(found) == 1, found
    return found[0]


class ApprovalPolicyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = kustomize(MCP_TEST)
        cls.docs = rendered.documents(cls.text)
        cls.example = common.load_toml(EXAMPLE)
        settings.check(cls.example, os.path.join(ROOT, "modules"))

    def test_the_policy_guards_calls_to_the_test_server_s_backend(self):
        policy = approval_policy(self.docs)
        self.assertEqual(policy["metadata"]["namespace"], "agentgateway-system")
        ref = policy["spec"]["targetRefs"]
        self.assertEqual(ref, [{"group": "agentgateway.dev", "kind": "AgentgatewayBackend", "name": "mcp-test"}])
        backends = [d for d in self.docs if d.get("kind") == "AgentgatewayBackend"]
        self.assertEqual([(b["metadata"]["name"], b["metadata"]["namespace"]) for b in backends],
                         [("mcp-test", "agentgateway-system")])

    def test_one_processor_refuses_a_marked_tool_without_a_recent_sign_in(self):
        processors = approval_policy(self.docs)["spec"]["backend"]["mcp"]["guardrails"]["processors"]
        self.assertEqual(len(processors), 1)
        p = processors[0]
        # Before the call goes on: a check on the response would run the tool first.
        self.assertEqual(p["methods"], {"tools/call": "Request"})
        self.assertEqual(p["expression"]["condition"], CONDITION)
        self.assertIn(acceptance.APPROVAL_REFUSAL, p["expression"]["reject"])
        self.assertIn("prompt=login", p["expression"]["reject"])
        self.assertNotIn("max_age=0", p["expression"]["reject"])
        self.assertNotIn("transform", p["expression"])

    def test_the_setting_reaches_the_condition_and_the_message_in_seconds(self):
        policy = approval_policy(rendered.documents(values.substitute(self.text, self.example)))
        expression = policy["spec"]["backend"]["mcp"]["guardrails"]["processors"][0]["expression"]
        max_age = self.example["approval"]["max_age"]
        self.assertIn(f'+ duration("{max_age}s") >= request.startTime', expression["condition"])
        self.assertIn(f"within {max_age} seconds", expression["reject"])
        self.assertNotIn("${", expression["condition"] + expression["reject"])


if __name__ == "__main__":
    unittest.main()
