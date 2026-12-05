import json
import unittest
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
from threading import Event, Thread
from unittest.mock import Mock, patch

from endpoint import review_app
from review import MAX_REPLY, MAX_REQUEST, Rejected, review
from upstream import OutcomeUnknown, generate


class ReviewTest(unittest.TestCase):
    def setUp(self):
        self.key = b"fixture"
        self.request = {
            "repository": "example/pilot", "pull_request": 1,
            "base_sha": "a" * 40, "head_sha": "b" * 40,
            "diff": "-before\n+after", "requirements": "Rename the example.",
            "base_conventions": "Keep the existing public interface.",
        }
        self.policy = "Synthetic reviewer and rubric. Return JSON only."
        self.model = {"providerID": "fixture", "id": "fixture"}
        self.fake = Mock(return_value=self.reply('{"verdict":"PASS","summary":"OK","findings":[]}'))

    @staticmethod
    def reply(text):
        return json.dumps({"data": {"text": text}}).encode()

    def call(self, *, key=None, body=None):
        return review(
            json.dumps(self.request).encode() if body is None else body,
            self.key if key is None else key,
            expected_key=self.key, repository="example/pilot", policy=self.policy,
            model=self.model, generate=self.fake,
        )

    def test_pass_is_bound_to_caller_evidence(self):
        result = self.call()
        self.assertEqual(result["verdict"], "PASS")
        for field in ("repository", "pull_request", "base_sha", "head_sha"):
            self.assertEqual(result[field], self.request[field])
        payload = self.fake.call_args.args[0]
        self.assertEqual(payload["model"], self.model)
        self.assertTrue(payload["prompt"].startswith(self.policy))
        self.assertEqual(json.loads(payload["prompt"].splitlines()[-1]), self.request)

    def test_other_verdicts_and_blocker_consistency(self):
        finding = {
            "blocking": True, "location": "example.py", "consequence": "Missing behavior",
            "recommendation": "Retain behavior",
        }
        for verdict, findings in (("HOLD", []), ("CHANGES_REQUIRED", [finding])):
            with self.subTest(verdict=verdict):
                self.fake.return_value = self.reply(json.dumps({
                    "verdict": verdict, "summary": "Not ready", "findings": findings,
                }))
                self.assertEqual(self.call()["verdict"], verdict)
        self.fake.return_value = self.reply(json.dumps({
            "verdict": "PASS", "summary": "Inconsistent", "findings": [finding],
        }))
        with self.assertRaises(Rejected):
            self.call()

    def test_rejected_client_input_never_calls_backend(self):
        for args in ({"key": b"wrong"}, {"body": b" " * (MAX_REQUEST + 1)}, {"body": b"{}"}):
            with self.subTest(args=list(args)), self.assertRaises(Rejected):
                self.call(**args)
        self.request["diff"] = ""
        with self.assertRaises(Rejected):
            self.call()
        self.fake.assert_not_called()

    def test_invalid_generation_does_not_produce_a_verdict(self):
        for reply in (
            self.fake.return_value[:-1] + b', "invalid": NaN}',
            b"not-json", b" " * (MAX_REPLY + 1), self.reply("not-json"),
            self.reply('{"verdict":"HOLD","verdict":"PASS","summary":"OK","findings":[]}'),
            self.reply('{"verdict":"PASS","summary":"OK","findings":[],"head_sha":"fake"}'),
            self.reply('{"verdict":"CHANGES_REQUIRED","summary":"Missing blocker","findings":[]}'),
        ):
            with self.subTest(reply_size=len(reply)), self.assertRaises(Rejected):
                self.fake.return_value = reply
                self.call()

    def test_backend_failure_does_not_produce_a_verdict(self):
        self.fake.side_effect = TimeoutError("fixture timeout")
        with self.assertRaisesRegex(Rejected, "generation unavailable"):
            self.call()


class UpstreamTest(unittest.TestCase):
    def setUp(self):
        self.reply = b'{"data":{"text":"fixture"}}'
        self.status = 200
        self.requests = []
        self.release = Event()
        fixture = self

        class FakeOpenCode(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                fixture.requests.append((self.path, self.headers["Authorization"], json.loads(body)))
                self.send_response(fixture.status)
                self.send_header("Content-Length", str(len(fixture.reply)))
                self.send_header("Location", "/do-not-follow")
                self.end_headers()
                if fixture.reply == b"stall":
                    fixture.release.wait(3)
                else:
                    self.wfile.write(fixture.reply)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), FakeOpenCode)
        self.addCleanup(self.server.server_close)
        thread = Thread(target=self.server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.release.set)
        self.payload = {"prompt": "fixture", "model": {"providerID": "test", "id": "test"}}

    def call(self, timeout=2):
        def connect(host, port, **options):
            self.assertEqual((host, port), ("127.0.0.1", 4096))
            return HTTPConnection(host, self.server.server_port, **options)

        with patch("upstream.HTTPConnection", side_effect=connect):
            return generate(self.payload, username="fixture", password="example", timeout=timeout)

    def test_fixed_route_and_request(self):
        self.assertEqual(self.call(), self.reply)
        self.assertEqual(self.requests, [(
            "/api/experimental/generate", "Basic Zml4dHVyZTpleGFtcGxl", self.payload,
        )])

    def test_redirect_is_not_followed(self):
        self.status = 307
        with self.assertRaises(OutcomeUnknown):
            self.call()
        self.assertEqual(len(self.requests), 1)

    def test_oversize_reply_is_rejected(self):
        self.reply = b" " * (MAX_REPLY + 1)
        with self.assertRaises(OutcomeUnknown):
            self.call()
        self.assertEqual(len(self.requests), 1)

    def test_stalled_reply_is_unknown_and_not_retried(self):
        self.reply = b"stall"
        with self.assertRaises(OutcomeUnknown):
            self.call(timeout=1)
        self.assertEqual(len(self.requests), 1)


class EndpointTest(unittest.TestCase):
    def setUp(self):
        self.request = {
            "repository": "example/pilot", "pull_request": 1,
            "base_sha": "a" * 40, "head_sha": "b" * 40,
            "diff": "-before\n+after", "requirements": "Rename the example.",
            "base_conventions": "Keep the existing public interface.",
        }
        self.reply = ReviewTest.reply('{"verdict":"PASS","summary":"OK","findings":[]}')
        self.generate = Mock(return_value=self.reply)
        self.app = review_app(
            key=b"fixture", repository="example/pilot", policy="Synthetic review instructions.",
            model={"providerID": "fixture", "id": "fixture"}, generate=self.generate,
        )

    def call(self, **changes):
        body = json.dumps(self.request).encode()
        env = {
            "PATH_INFO": "/review", "REQUEST_METHOD": "POST", "CONTENT_TYPE": "application/json",
            "CONTENT_LENGTH": str(len(body)), "HTTP_AUTHORIZATION": "Bearer fixture",
            "wsgi.input": BytesIO(body), **changes,
        }
        start = Mock()
        answer = json.loads(b"".join(self.app(env, start)))
        status, headers = start.call_args.args
        self.assertEqual(dict(headers)["Cache-Control"], "no-store")
        return status[:3], answer

    def test_non_review_routes_and_invalid_credentials_do_not_generate(self):
        for status, changes in (
            ("404", {"PATH_INFO": "/api/session"}), ("404", {"QUERY_STRING": "model=other"}),
            ("405", {"REQUEST_METHOD": "GET"}), ("401", {"HTTP_AUTHORIZATION": "Bearer wrong"}),
            ("415", {"CONTENT_TYPE": "text/plain"}),
            ("413", {"CONTENT_LENGTH": str(MAX_REQUEST + 1)}),
            ("400", {"wsgi.input": BytesIO(b"")}),
        ):
            with self.subTest(status=status):
                actual, answer = self.call(**changes)
                self.assertEqual(actual, status)
                self.assertNotIn("verdict", answer)
        self.generate.assert_not_called()

    def test_first_call_blocks_overlap_then_releases_slot(self):
        def generate(payload):
            blocked, answer = self.call()
            self.assertEqual(blocked, "503")
            self.assertNotIn("verdict", answer)
            return self.reply

        self.generate.side_effect = generate
        for _ in range(2):
            status, answer = self.call()
            self.assertEqual(status, "200")
            self.assertEqual(answer["head_sha"], self.request["head_sha"])
        self.assertEqual(self.generate.call_count, 2)

    def test_rejected_verdict_does_not_latch_slot(self):
        self.generate.return_value = b"not-json"
        status, answer = self.call()
        self.assertEqual(status, "422")
        self.assertNotIn("verdict", answer)
        self.generate.return_value = self.reply
        self.assertEqual(self.call()[0], "200")

    def test_unknown_outcome_stops_admission_for_this_process(self):
        self.generate.side_effect = OutcomeUnknown("internal detail")
        self.assertEqual(self.call(), ("503", {"error": "upstream outcome unknown"}))
        self.assertEqual(self.call(), ("503", {"error": "review unavailable"}))
        self.generate.assert_called_once()
