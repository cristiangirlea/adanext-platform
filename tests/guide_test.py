"""Run the example CLI across the local model gateway and a synthetic provider."""
from contextlib import closing
from http.client import HTTPMessage, HTTPResponse
from io import BytesIO
import json
import os
from pathlib import Path
from queue import Queue
import socket
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

import model_route_test as chat
from examples import guide, model_client
from modules.gateway.admin.model_quota import ValkeyQuota
from support import ROOT


class GuideTest(unittest.TestCase):
    local_provider = chat.ModelRouteTest.local_provider

    def setUp(self):
        self.provider = self.local_provider()
        book = chat.Registry(chat.load_toml(Path(ROOT, "config", "registry.example.toml")))
        self.gateway = self.enterContext(chat.serving(chat.route.LocalRoute(
            book, chat.SCOPES.get, {"fixture": self.provider.server_port})))
        self.events = Queue()
        self.gateway.sink = self.events.put

    def reply(self, selection, reason="stop"):
        self.provider.body = json.dumps({
            "model": "summary-test",
            "choices": [{"finish_reason": reason, "message": {"role": "assistant", "content": selection}}],
        }).encode()

    def cli(self, *, question=b"How long is a stream allowed to run?", token="demo-test",
            port=None, alias="summary", status=0):
        env = dict(os.environ)
        env.pop("MODEL_WORKLOAD_TOKEN", None)
        if token is not None:
            env["MODEL_WORKLOAD_TOKEN"] = token
        args = [sys.executable, "-EB", "-m", "examples.guide",
                str(self.gateway.server_port if port is None else port), alias]
        result = subprocess.run(args, cwd=ROOT, env=env, input=question, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, status)
        self.assertNotIn(b"demo-test", result.stderr + result.stdout)
        self.assertNotIn(b"private", result.stderr + result.stdout)
        if status == 1:
            self.assertEqual(result.stdout, b"")
            self.assertEqual(len(result.stderr.splitlines()), 1)
            return result.stderr.decode().strip()
        self.assertEqual(result.stderr, b"")
        return json.loads(result.stdout)

    def test_selected_passages_are_exact_and_still_in_the_cited_sections(self):
        source = Path(ROOT, "modules/gateway/README.md").read_text(encoding="utf-8")
        links = {
            "A": "modules/gateway/README.md#publish-model-signing-keys-from-a-realm",
            "B": "modules/gateway/README.md#stream-text-and-cancel-a-local-request",
            "C": "modules/gateway/README.md#check-shared-model-budgets-locally",
            "D": "modules/gateway/README.md#check-shared-model-budgets-locally",
        }
        self.assertEqual(guide.PASSAGES.keys(), links.keys())
        for letter, item in guide.PASSAGES.items():
            title = "\n### " + item.section + "\n"
            self.assertEqual(source.count(title), 1)
            section = source.split(title)[1].split("\n##")[0]
            self.assertIn(item.quote, " ".join(section.split()))
            self.reply(" " + letter + "\n")
            result = guide.ask(self.gateway.server_port, "summary", "demo-test", "Test the selected passage")
            self.assertEqual(result["quote"], item.quote)
            self.assertEqual(result["source"], links[letter])

    def test_cli_trace_matches_one_gateway_call(self):
        self.reply("B")
        result = self.cli()
        self.assertEqual(result, {"status": "selected", "quote": guide.PASSAGES["B"].quote,
                                  "source": "modules/gateway/README.md#stream-text-and-cancel-a-local-request",
                                  "trace_id": self.events.get(timeout=2)["trace_id"]})
        self.assertTrue(self.events.empty())
        (path, headers, body), = self.provider.calls
        self.assertEqual(path, "/v1/chat/completions")
        self.assertNotIn("Authorization", headers)
        self.assertEqual(body["model"], "summary-test")
        self.assertIs(body["stream"], False)
        self.assertEqual(body["messages"], [{"role": "system", "content": guide.SYSTEM},
                                            {"role": "user", "content": "How long is a stream allowed to run?"}])

        prompt = body["messages"][0]["content"].splitlines()
        for letter, item in guide.PASSAGES.items():
            self.assertEqual(prompt.count(f"{letter}: {item.quote}"), 1)

    def test_utf8_question_byte_boundary(self):
        self.reply("A")
        question = ("x" * 2046 + "λ").encode()
        self.assertEqual(len(question), 2048)
        self.assertEqual(self.cli(question=question)["status"], "selected")
        self.assertEqual(self.provider.calls[0][2]["messages"][1]["content"], question.decode())
        self.cli(question=question + b"\n", status=1)
        self.cli(question=question[:-1], status=1)
        self.assertEqual(len(self.provider.calls), 1)

    def test_unknown_generated_and_ambiguous_selections_abstain(self):
        for text in ("NONE", "Z", "B private explanation", "A\nC"):
            self.reply(text)
            result = self.cli(status=3)
            self.assertEqual(result, {"status": "abstained", "trace_id": self.events.get(timeout=2)["trace_id"]})

    def test_invalid_cli_inputs_do_not_call_the_gateway(self):
        for args in ({"question": b" "}, {"question": b"\xff"}, {"question": b"x" * 2049},
                     {"port": "private"}, {"port": 0}, {"alias": " private"}, {"token": None}):
            self.assertTrue(self.cli(status=1, **args))
        self.assertTrue(self.events.empty())
        self.assertFalse(self.provider.calls)

    def test_refusals_do_not_generate_or_retry(self):
        self.assertEqual(self.cli(token="private", status=1), "guide: unauthenticated")
        self.assertEqual(self.cli(alias="unapproved", status=1), "guide: route_denied")
        self.assertFalse(self.provider.calls)
        self.gateway.quota = ValkeyQuota(lambda *args: 1, lambda *args: 8, 12)
        self.assertEqual(self.cli(status=1), "guide: request_limit")
        self.assertFalse(self.provider.calls)
        self.gateway.quota = ValkeyQuota(lambda *args: 2, lambda *args: 8, 12)
        self.assertEqual(self.cli(status=1), "guide: token_limit")
        self.gateway.quota = None
        with patch.object(self.gateway, "authenticate", side_effect=OSError("private")):
            self.assertEqual(self.cli(status=1), "guide: identity_unavailable")
        with patch.dict(self.gateway.providers, clear=True):
            self.assertEqual(self.cli(status=1), "guide: provider_unavailable")
        self.assertFalse(self.provider.calls)
        self.provider.code = 429
        self.assertEqual(self.cli(status=1), "guide: provider_rate_limited")
        self.assertEqual(len(self.provider.calls), 1)

    def test_no_answer_on_truncation_or_provider_failure(self):
        self.reply("B", reason="length")
        self.assertEqual(self.cli(status=1), "guide: invalid response")
        self.provider.body = b"private"
        self.assertEqual(self.cli(status=1), "guide: provider_error")
        self.assertEqual(len(self.provider.calls), 2)

    def test_unavailable_listener(self):
        with closing(socket.socket()) as unused:
            unused.bind(("127.0.0.1", 0))
            self.assertEqual(self.cli(port=unused.getsockname()[1], status=1), "guide: model service unavailable")


class ClientTest(unittest.TestCase):
    def call(self):
        return model_client.complete(8000, "summary", "demo-test", "Select one.", "Question")

    def test_bad_arguments_do_not_connect(self):
        with patch.object(model_client, "HTTPConnection") as connect:
            for args in ((True, "summary", "demo-test", "text", "question"),
                         (80, "summary", "demo-test", "text", "x" * model_client.MAX_BODY),
                         (80, "summary", "demo-test", "text", "\ud800")):
                with self.assertRaises(model_client.ClientError):
                    model_client.complete(*args)
            connect.assert_not_called()

    def test_timeout_without_retry(self):
        with patch.object(model_client, "HTTPConnection") as connect:
            connect.return_value.getresponse.side_effect = TimeoutError("private")
            with self.assertRaisesRegex(model_client.ClientError, "^model service unavailable$"):
                self.call()
            connect.return_value.request.assert_called_once()
            connect.return_value.close.assert_called_once()

    def test_incomplete_and_malformed_http_responses(self):
        raw = self.completion()
        headers = [b"Content-Type: application/json", b"X-Trace-Id: " + b"a" * 32,
                   b"Content-Length: " + str(len(raw)).encode()]
        longer = [*headers[:2], b"Content-Length: " + str(len(raw) + 1).encode()]
        for fields, body in ([(headers, raw), (headers, raw[:-1]), (longer, raw),
                              ([b"Content-Type: text/plain", *headers[1:]], raw)]
                             + [(headers[:i] + headers[i + 1:], raw) for i in range(len(headers))]
                             + [(headers + [field], raw) for field in headers]):
            with self.subTest(fields=fields, size=len(body)), patch.object(model_client, "HTTPConnection") as connect:
                wire = b"HTTP/1.1 200 OK\r\n" + b"\r\n".join(fields) + b"\r\n\r\n" + body
                sock = Mock()
                sock.makefile.return_value = BytesIO(wire)
                response = HTTPResponse(sock)
                response.begin()
                connect.return_value.getresponse.return_value = response
                if fields == headers and body == raw:
                    self.assertEqual(self.call(), model_client.Completion("B", "a" * 32))
                elif fields == longer:
                    with self.assertRaisesRegex(model_client.ClientError, "^model service unavailable$"):
                        self.call()
                else:
                    with self.assertRaises(model_client.ClientError):
                        self.call()
                connect.return_value.request.assert_called_once()

    @staticmethod
    def completion():
        return json.dumps({"object": "chat.completion", "model": "summary", "choices": [
            {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "B"}}]}).encode()

    def test_refuse_unexpected_http_and_invalid_results(self):
        raw = self.completion()
        duplicate = b'{"model":"summary",' + raw[1:]
        self.assertEqual(json.loads(duplicate), json.loads(raw))
        with patch.object(model_client, "HTTPConnection") as connect:
            response = connect.return_value.getresponse.return_value.__enter__.return_value
            for status, trace, length, body in (
                    (200, "0" * 32, len(raw), raw), (200, "bad", len(raw), raw),
                    (200, "f" * 32, model_client.MAX_BODY + 1, raw),
                    (200, "f" * 32, len(raw), raw.replace(b"summary", b"private")),
                    (200, "f" * 32, len(duplicate), duplicate),
                    (200, "f" * 32, 2, b"{}"),
                    (200, "f" * 32, len(raw), raw.replace(b'"choices"', b'"invalid"')),
                    (200, "f" * 32, len(raw), raw.replace(b"assistant", b"something")),
                    (200, "f" * 32, len(raw), raw.replace(b'"index": 0', b'"index": 1')),
                    (302, "f" * 32, 2, b"{}"), (429, "f" * 32, 28, b'{"error":{"code":"private"}}')):
                response.status = status
                response.headers = HTTPMessage()
                response.headers["Content-Type"] = "application/json"
                response.headers["X-Trace-Id"] = trace
                response.headers["Content-Length"] = str(length)
                response.read.return_value = body
                connect.reset_mock()
                with self.assertRaises(model_client.ClientError) as failure:
                    self.call()
                self.assertNotIn("private", str(failure.exception))
                connect.return_value.request.assert_called_once()
                if length > model_client.MAX_BODY:
                    response.read.assert_not_called()
