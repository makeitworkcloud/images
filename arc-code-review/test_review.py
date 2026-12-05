import json
import unittest
from unittest.mock import Mock

from review import MAX_REPLY, MAX_REQUEST, Rejected, review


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
