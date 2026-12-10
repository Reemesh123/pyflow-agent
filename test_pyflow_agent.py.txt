import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import URLError

import pyflow_agent as pf


def fake_response(body: str, charset: str = "utf-8") -> MagicMock:
    response = MagicMock()
    response.read.return_value = body.encode(charset)
    response.headers.get_content_charset.return_value = charset
    response.__enter__.return_value = response
    return response


def build(steps, **top) -> pf.Workflow:
    return pf.parse_workflow({"steps": steps, **top})


def fetch(name="fetch", **extra):
    return {"name": name, "type": "http_get", "url": "https://example.com", **extra}


class Flaky:
    """Handler that fails a fixed number of times, then succeeds."""

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.calls = 0

    def __call__(self, step, value, dry_run):
        self.calls += 1
        if self.calls <= self.failures:
            raise OSError("boom")
        return "done"


class ValidationTests(unittest.TestCase):
    def test_valid_workflow_parses_with_defaults(self):
        first = fetch("a")
        wf = build([first, {"type": "transform_text", "operation": "upper"}])
        self.assertEqual(wf.name, "workflow")
        self.assertEqual([s.name for s in wf.steps], ["a", "step2"])
        self.assertEqual(wf.steps[0].retries, pf.DEFAULT_RETRIES)

    def test_step_overrides_workflow_retry_settings(self):
        wf = build([fetch(retries=5, retry_delay=0.1)], retries=1, retry_delay=2)
        self.assertEqual(wf.steps[0].retries, 5)
        self.assertEqual(wf.steps[0].retry_delay, 0.1)

    def test_rejects_non_object(self):
        with self.assertRaises(pf.WorkflowError):
            pf.parse_workflow([])

    def test_rejects_missing_or_empty_steps(self):
        for data in ({}, {"steps": []}, {"steps": "nope"}):
            with self.subTest(data=data), self.assertRaises(pf.WorkflowError):
                pf.parse_workflow(data)

    def test_rejects_unknown_step_type(self):
        with self.assertRaisesRegex(pf.WorkflowError, "type"):
            build([{"name": "x", "type": "teleport"}])

    def test_rejects_duplicate_names(self):
        with self.assertRaisesRegex(pf.WorkflowError, "duplicate"):
            build([fetch("a"), fetch("a")])

    def test_rejects_bad_urls(self):
        for url in ("ftp://example.com", "example.com", 42, None):
            with self.subTest(url=url), self.assertRaises(pf.WorkflowError):
                build([{"type": "http_get", "url": url}])

    def test_rejects_bad_timeout(self):
        with self.assertRaises(pf.WorkflowError):
            build([fetch(timeout=0)])

    def test_rejects_bad_transform_config(self):
        bad = [
            {"operation": "reverse"},
            {"operation": "replace"},
            {"operation": "replace", "find": ""},
            {"operation": "truncate"},
            {"operation": "truncate", "length": -1},
            {"operation": ["upper"]},
        ]
        for cfg in bad:
            with self.subTest(cfg=cfg), self.assertRaises(pf.WorkflowError):
                build([fetch(), {"type": "transform_text", **cfg}])

    def test_rejects_bad_save_config(self):
        for cfg in ({}, {"path": ""}, {"path": "x.json", "parse": "yes"}):
            with self.subTest(cfg=cfg), self.assertRaises(pf.WorkflowError):
                build([fetch(), {"type": "save_json", **cfg}])

    def test_rejects_unknown_or_forward_input(self):
        with self.assertRaisesRegex(pf.WorkflowError, "input"):
            build([fetch("a", input="b"), fetch("b")])

    def test_first_step_cannot_need_input(self):
        with self.assertRaisesRegex(pf.WorkflowError, "first step"):
            build([{"type": "save_json", "path": "x.json"}])

    def test_rejects_bad_retry_settings(self):
        for retries in (-1, 1.5, True, "2"):
            with self.subTest(retries=retries), self.assertRaises(pf.WorkflowError):
                build([fetch()], retries=retries)
        with self.assertRaises(pf.WorkflowError):
            build([fetch()], retry_delay=-1)

    def test_load_workflow_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp, "bad.json")
            bad.write_text("{not json", encoding="utf-8")
            with self.assertRaisesRegex(pf.WorkflowError, "not valid JSON"):
                pf.load_workflow(str(bad))
            with self.assertRaisesRegex(pf.WorkflowError, "cannot read"):
                pf.load_workflow(str(Path(tmp, "missing.json")))


class StepExecutionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def run_with_body(self, steps, body="hello world"):
        with patch("urllib.request.urlopen", return_value=fake_response(body)) as urlopen:
            results = pf.Runner(sleep=lambda s: None).run(build(steps))
        return results, urlopen

    def test_http_get_returns_body_and_uses_timeout(self):
        results, urlopen = self.run_with_body([fetch(timeout=3)], body="héllo")
        self.assertEqual(results["fetch"], "héllo")
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://example.com")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 3)

    def test_transform_operations(self):
        cases = [
            ({"operation": "upper"}, "Hello", "HELLO"),
            ({"operation": "lower"}, "Hello", "hello"),
            ({"operation": "title"}, "hello world", "Hello World"),
            ({"operation": "strip"}, "  hi  ", "hi"),
            ({"operation": "replace", "find": "a", "replace": "o"}, "banana", "bonono"),
            ({"operation": "replace", "find": "a"}, "banana", "bnn"),
            ({"operation": "truncate", "length": 3}, "abcdef", "abc"),
        ]
        for cfg, text, expected in cases:
            with self.subTest(cfg=cfg):
                steps = [fetch(), {"name": "t", "type": "transform_text", **cfg}]
                results, _ = self.run_with_body(steps, body=text)
                self.assertEqual(results["t"], expected)

    def test_transform_rejects_non_text_input(self):
        wf = build([fetch(), {"type": "transform_text", "operation": "upper"}])
        runner = pf.Runner(sleep=lambda s: None, handlers={"http_get": lambda *a: 123})
        with self.assertRaisesRegex(pf.StepFailed, "TypeError"):
            runner.run(wf)

    def test_save_json_writes_file_and_creates_directories(self):
        target = self.tmp / "nested" / "out.json"
        steps = [fetch(), {"type": "save_json", "path": str(target)}]
        results, _ = self.run_with_body(steps, body="plain text")
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), "plain text")
        self.assertEqual(results["step2"], str(target))

    def test_save_json_parse_option(self):
        target = self.tmp / "out.json"
        steps = [fetch(), {"type": "save_json", "path": str(target), "parse": True}]
        self.run_with_body(steps, body='{"a": 1}')
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"a": 1})

    def test_steps_default_to_previous_output(self):
        steps = [
            fetch(),
            {"name": "up", "type": "transform_text", "operation": "upper"},
            {"name": "cut", "type": "transform_text", "operation": "truncate", "length": 2},
        ]
        results, _ = self.run_with_body(steps, body="abc")
        self.assertEqual(results["cut"], "AB")

    def test_explicit_input_picks_earlier_step(self):
        steps = [
            fetch(),
            {"name": "up", "type": "transform_text", "operation": "upper"},
            {"name": "low", "type": "transform_text", "operation": "lower", "input": "fetch"},
        ]
        results, _ = self.run_with_body(steps, body="MiXed")
        self.assertEqual(results["up"], "MIXED")
        self.assertEqual(results["low"], "mixed")

    def test_step_durations_are_logged(self):
        with patch("urllib.request.urlopen", return_value=fake_response("x")):
            with self.assertLogs("pyflow", level="INFO") as logs:
                pf.Runner().run(build([fetch()]))
        output = "\n".join(logs.output)
        self.assertRegex(output, r"\[1/1\] fetch \(http_get\) ok in \d+\.\d{2}s")


class RetryTests(unittest.TestCase):
    def runner(self, handler, sleeps):
        return pf.Runner(sleep=sleeps.append, handlers={"http_get": handler})

    def test_succeeds_after_transient_failures_with_backoff(self):
        flaky, sleeps = Flaky(failures=2), []
        wf = build([fetch()], retries=3, retry_delay=0.5)
        results = self.runner(flaky, sleeps).run(wf)
        self.assertEqual(results["fetch"], "done")
        self.assertEqual(flaky.calls, 3)
        self.assertEqual(sleeps, [0.5, 1.0])

    def test_gives_up_after_exhausting_retries(self):
        flaky, sleeps = Flaky(failures=99), []
        wf = build([fetch()], retries=2, retry_delay=0.1)
        with self.assertRaisesRegex(pf.StepFailed, r"3 attempt\(s\).*OSError: boom"):
            self.runner(flaky, sleeps).run(wf)
        self.assertEqual(flaky.calls, 3)
        self.assertEqual(len(sleeps), 2)

    def test_zero_retries_means_single_attempt(self):
        flaky, sleeps = Flaky(failures=99), []
        with self.assertRaises(pf.StepFailed):
            self.runner(flaky, sleeps).run(build([fetch()], retries=0))
        self.assertEqual(flaky.calls, 1)
        self.assertEqual(sleeps, [])

    def test_failure_stops_later_steps(self):
        later = MagicMock(return_value="x")
        wf = build([fetch(retries=0), {"type": "transform_text", "operation": "upper"}])
        runner = pf.Runner(
            sleep=lambda s: None,
            handlers={"http_get": Flaky(99), "transform_text": later},
        )
        with self.assertRaises(pf.StepFailed):
            runner.run(wf)
        later.assert_not_called()

    def test_retry_and_failure_are_logged(self):
        wf = build([fetch()], retries=1, retry_delay=0)
        with self.assertLogs("pyflow", level="WARNING") as logs:
            with self.assertRaises(pf.StepFailed):
                self.runner(Flaky(99), []).run(wf)
        output = "\n".join(logs.output)
        self.assertIn("attempt 1/2 failed", output)
        self.assertIn("failed after", output)

    def test_real_http_error_is_retried(self):
        wf = build([fetch()], retries=1, retry_delay=0)
        with patch("urllib.request.urlopen", side_effect=URLError("down")) as urlopen:
            with self.assertRaisesRegex(pf.StepFailed, "URLError"):
                pf.Runner(sleep=lambda s: None).run(wf)
        self.assertEqual(urlopen.call_count, 2)


class DryRunTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.target = Path(tmp.name, "out.json")
        self.workflow = build([
            fetch(),
            {"name": "up", "type": "transform_text", "operation": "upper"},
            {"type": "save_json", "path": str(self.target)},
        ])

    def test_dry_run_has_no_side_effects(self):
        with patch("urllib.request.urlopen") as urlopen:
            results = pf.Runner(dry_run=True).run(self.workflow)
        urlopen.assert_not_called()
        self.assertFalse(self.target.exists())
        self.assertEqual(results["up"], "<DRY-RUN:FETCH>")

    def test_dry_run_logs_planned_actions(self):
        with self.assertLogs("pyflow", level="INFO") as logs:
            pf.Runner(dry_run=True).run(self.workflow)
        output = "\n".join(logs.output)
        self.assertIn("(dry run)", output)
        self.assertIn("dry-run: GET https://example.com", output)
        self.assertIn("dry-run: would write", output)


class CliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def write(self, data) -> str:
        path = self.tmp / "workflow.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return str(path)

    def cli(self, *args):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = pf.main(list(args))
        return code, stderr.getvalue()

    def test_dry_run_exits_zero_without_side_effects(self):
        out = self.tmp / "out.json"
        path = self.write({"steps": [fetch(), {"type": "save_json", "path": str(out)}]})
        with patch("urllib.request.urlopen") as urlopen:
            code, stderr = self.cli("--workflow", path, "--dry-run")
        self.assertEqual(code, 0)
        urlopen.assert_not_called()
        self.assertFalse(out.exists())
        self.assertIn("dry run", stderr)

    def test_real_run_writes_output(self):
        out = self.tmp / "out.json"
        path = self.write({"steps": [fetch(), {"type": "save_json", "path": str(out), "parse": True}]})
        with patch("urllib.request.urlopen", return_value=fake_response('{"ok": true}')):
            code, _ = self.cli("--workflow", path)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.read_text(encoding="utf-8")), {"ok": True})

    def test_invalid_workflow_exits_two(self):
        code, stderr = self.cli("--workflow", self.write({"steps": []}))
        self.assertEqual(code, 2)
        self.assertIn("invalid workflow", stderr)

    def test_missing_file_exits_two(self):
        code, _ = self.cli("--workflow", str(self.tmp / "nope.json"))
        self.assertEqual(code, 2)

    def test_failing_step_exits_one(self):
        path = self.write({"retries": 1, "retry_delay": 0, "steps": [fetch()]})
        with patch("urllib.request.urlopen", side_effect=URLError("down")):
            code, stderr = self.cli("--workflow", path)
        self.assertEqual(code, 1)
        self.assertIn("failed after", stderr)

    def test_workflow_flag_is_required(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            pf.main([])
        self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()