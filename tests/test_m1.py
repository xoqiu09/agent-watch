import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from io import StringIO
from pathlib import Path
from select import select
from unittest.mock import patch

from agentwatch import logread
from agentwatch.__main__ import main

START = datetime.fromisoformat("2026-11-27T10:00:00+08:00")


def call(
    number, status="ok", model="model-a", *, user="alice", ts=None,
    latency=100, tokens_in=0, tokens_out=0,
):
    return {
        "ts": ts or (START + timedelta(seconds=number)).isoformat(),
        "request_id": f"r{number}",
        "user": user,
        "model": model,
        "latency_ms": latency,
        "status": status,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
    }


def events_from(stdout):
    return [json.loads(line) for line in stdout.splitlines()]


def event_ids(events):
    return [(event["type"], event["request_ids"]) for event in events]


class TestM1(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.log = self.directory / "calls.jsonl"
        self.config = self.directory / "config.json"
        self.state = self.directory / "state.json"
        self.config.write_text(json.dumps({
            "timeout_streak": 2,
            "daily_token_budget": {"alice": 10},
            "default_daily_token_budget": 100,
        }), encoding="utf-8")

    def write_rows(self, *rows, append=False):
        with self.log.open("a" if append else "w", encoding="utf-8") as target:
            for row in rows:
                print(row if isinstance(row, str) else json.dumps(row), file=target)

    def cli(self, command, *args, exit_code=0, umask=-1):
        result = subprocess.run(
            [sys.executable, "-m", "agentwatch", command, "--log", str(self.log), *map(str, args)],
            capture_output=True, text=True, umask=umask,
        )
        self.assertEqual(result.returncode, exit_code, result.stderr)
        return result

    def alerts(self, *, exit_code=0):
        return self.cli("alerts", "--config", self.config, "--state", self.state,
                        exit_code=exit_code)

    def set_slow_call_ms(self, value):
        config = json.loads(self.config.read_text(encoding="utf-8"))
        config["slow_call_ms"] = value
        self.config.write_text(json.dumps(config), encoding="utf-8")

    def test_01_success_resets_streak_and_recovers(self):
        actual = []
        for row in (call(1, "timeout"), call(2), call(3, "timeout"), call(4, "timeout"), call(5)):
            self.write_rows(row, append=True)
            actual.append(event_ids(events_from(self.alerts().stdout)))
        self.assertEqual(actual, [
            [], [], [], [("timeout_streak", ["r3", "r4"])], [("recovered", ["r5"])],
        ])

    def test_02_interleaved_models_keep_separate_streaks(self):
        self.write_rows(
            call(4, "timeout"), call(1, "timeout"), call(2, "timeout", "model-b"),
            call(3, "error"), call(5, "timeout", "model-b"), call(6, "timeout"), call(7),
        )
        events = events_from(self.alerts().stdout)
        self.assertEqual(
            [(event["type"], event["model"], event["request_ids"]) for event in events],
            [
                ("timeout_streak", "model-a", ["r1", "r4"]),
                ("timeout_streak", "model-b", ["r2", "r5"]),
                ("recovered", "model-a", ["r7"]),
            ],
        )

    def test_03_budget_boundary_repeat_and_local_midnight(self):
        self.write_rows(
            call(1, ts="2026-11-27T23:59:57+08:00", tokens_in=6, tokens_out=4),
            call(2, "error", ts="2026-11-27T23:59:58+08:00", tokens_out=1),
            call(3, ts="2026-11-27T23:59:59+08:00", tokens_in=1),
            call(4, ts="2026-11-28T00:00:00+08:00", tokens_in=10),
            call(5, ts="2026-11-28T00:00:01+08:00", tokens_out=1),
            call(6, user="bob", ts="2026-11-28T00:00:02+08:00", tokens_out=100),
            call(7, user="bob", ts="2026-11-28T00:00:03+08:00", tokens_in=1),
        )
        events = events_from(self.alerts().stdout)
        self.assertEqual(event_ids(events), [
            ("budget_exceeded", ["r2"]), ("budget_exceeded", ["r5"]),
            ("budget_exceeded", ["r7"]),
        ])
        self.assertEqual(
            [(event["user"], event["date"], event["tokens"], event["budget"]) for event in events],
            [("alice", "2026-11-27", 11, 10), ("alice", "2026-11-28", 11, 10),
             ("bob", "2026-11-28", 101, 100)],
        )

    def test_alerts_rejects_string_budget_flag_without_advancing_state(self):
        self.write_rows(call(1, user="bob", tokens_in=100))
        self.assertEqual(self.alerts().stdout, "")
        original = self.state.read_bytes()
        saved = json.loads(original)
        usage = saved["daily_usage"][sha256(b"bob").hexdigest()]["2026-11-27"]
        self.assertIs(usage["alerted"], False)
        usage["alerted"] = "false"
        invalid = json.dumps(saved).encode()
        self.state.write_bytes(invalid)
        appended = call(2, user="bob", tokens_in=1)
        self.write_rows(appended, append=True)

        result = self.alerts(exit_code=1)
        self.assertEqual(result.stdout, "")
        self.assertIn("daily_usage alerted must be a boolean", result.stderr)
        self.assertEqual(self.state.read_bytes(), invalid)

        self.state.write_bytes(original)
        self.assertEqual(events_from(self.alerts().stdout), [{
            "type": "budget_exceeded", "ts": appended["ts"], "user": "bob",
            "date": "2026-11-27", "tokens": 101, "budget": 100, "request_ids": ["r2"],
        }])
        self.assertEqual(self.alerts().stdout, "")

    def test_04_bad_rows_report_physical_lines_and_keep_valid_rows(self):
        missing = call(2)
        del missing["tokens_in"]
        self.write_rows(call(1), "not json", missing, call(3, "unknown"), call(4))
        result = self.cli("summary")
        messages = result.stderr.splitlines()
        self.assertEqual([message.split(":", 1)[0] for message in messages],
                         ["line 2", "line 3", "line 4"])
        self.assertIn("Expecting value", messages[0])
        self.assertIn("missing field: tokens_in", messages[1])
        self.assertIn("unknown status", messages[2])
        summary = json.loads(result.stdout)
        self.assertEqual(summary["bad_lines"], 3)
        self.assertEqual(summary["by_user"]["alice"]["calls"], 2)

    def test_05_alerts_replay_only_appended_rows(self):
        self.write_rows(call(1, "timeout", tokens_in=11), "not json")
        first = self.alerts()
        self.assertEqual(event_ids(events_from(first.stdout)), [("budget_exceeded", ["r1"])])
        self.assertIn("line 2:", first.stderr)
        second = self.alerts()
        self.assertEqual((second.stdout, second.stderr), ("", ""))

        self.write_rows(call(2, "timeout", tokens_out=1),
                        call(3, "timeout"), call(4), append=True)
        self.assertEqual(event_ids(events_from(self.alerts().stdout)), [
            ("timeout_streak", ["r1", "r2"]), ("recovered", ["r4"]),
        ])
        self.assertEqual(json.loads(self.state.read_text())["processed_lines"], 5)
        self.assertEqual(self.alerts().stdout, "")

    def test_slow_call_requires_success_and_strictly_exceeds_threshold(self):
        self.set_slow_call_ms(100)
        just_over = "100.00000000000000001"
        slow = call(3, model="model-b", latency=101)
        self.write_rows(
            call(1, latency=99),
            call(2, latency=100),
            json.dumps(slow).replace('"latency_ms": 101', f'"latency_ms": {just_over}'),
            call(4, "timeout", latency=102),
            call(5, "error", latency=103),
            call(6, latency=104),
        )

        events = [json.loads(line, parse_float=Decimal)
                  for line in self.alerts().stdout.splitlines()]
        self.assertEqual(events, [
            {"type": "slow_call", "ts": slow["ts"], "model": "model-b",
             "request_id": "r3", "latency_ms": Decimal(just_over)},
            {"type": "slow_call", "ts": call(6)["ts"], "model": "model-a",
             "request_id": "r6", "latency_ms": 104},
        ])

    def test_slow_call_is_opt_in_and_uses_saved_progress(self):
        self.write_rows(call(1, latency=101))
        self.assertEqual(self.alerts().stdout, "")

        self.set_slow_call_ms(100)
        self.assertEqual(self.alerts().stdout, "")
        self.write_rows(call(2, latency=102), append=True)
        events = events_from(self.alerts().stdout)
        self.assertEqual([event["request_id"] for event in events], ["r2"])
        self.assertEqual(self.alerts().stdout, "")

    def test_export_readme_explains_that_slow_calls_are_local_only(self):
        self.set_slow_call_ms(100)
        self.write_rows(call(1, latency=101))
        self.assertEqual([event["type"] for event in events_from(self.alerts().stdout)],
                         ["slow_call"])
        output = self.directory / "demo.json"
        self.cli("export", "--config", self.config, "--out", output)
        self.assertEqual(json.loads(output.read_text(encoding="utf-8"))["alerts"], [])

        readme = Path(__file__).resolve().parents[1] / "README.md"
        export_description = next(line for line in readme.read_text(encoding="utf-8").splitlines()
                                  if line.startswith("- `export` "))
        self.assertTrue("连续超时、恢复和用量超额" in export_description,
                        "README export description must name the exported alert types")
        self.assertTrue("单次慢调用请查看本机 `alerts` 输出" in export_description,
                        "README export description must direct slow calls to local alerts")

    def test_slow_call_rejects_invalid_thresholds(self):
        self.write_rows(call(1, latency=101))
        self.set_slow_call_ms(100)
        config = self.config.read_text(encoding="utf-8")
        for value in ("0", "-1", "1.0", "1.5", "true", "null", '"100"', "1e-10000000000000000000"):
            with self.subTest(value=value):
                self.config.write_text(
                    config.replace('"slow_call_ms": 100', f'"slow_call_ms": {value}'),
                    encoding="utf-8",
                )
                result = self.alerts(exit_code=1)
                self.assertEqual(result.stdout, "")
                self.assertIn("slow_call_ms must be a positive integer", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertFalse(self.state.exists())

    def test_concurrent_alerts_do_not_rewind_state_or_repeat_events(self):
        self._assert_concurrent_alerts(self.state)

    def _assert_concurrent_alerts(self, second_state):
        import fcntl

        self.write_rows(call(1, "timeout", tokens_in=11))
        args = ["alerts", "--log", str(self.log), "--config", str(self.config), "--state"]
        pause_before_save = """
import sys
from contextlib import contextmanager
from agentwatch import __main__ as cli

atomic_output = cli.atomic_output

@contextmanager
def paused_output(path):
    print("ready to save", file=sys.stderr, flush=True)
    sys.stdin.read()
    with atomic_output(path) as target:
        yield target

cli.atomic_output = paused_output
raise SystemExit(cli.main())
"""
        flock = fcntl.flock
        first_output = None
        second_stdout = StringIO()
        with subprocess.Popen(
            [sys.executable, "-c", pause_before_save, *args, str(self.state)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as first:
            try:
                self.assertTrue(select([first.stderr], [], [], 10)[0], "first run did not reach save")
                self.assertEqual(first.stderr.readline(), "ready to save\n")
                self.write_rows(call(2, "timeout"), append=True)

                def finish_first_if_blocked(file, operation):
                    nonlocal first_output
                    try:
                        flock(file, operation | fcntl.LOCK_NB)
                    except BlockingIOError:
                        first_output = first.communicate(timeout=10)
                        flock(file, operation)

                # Let the first run save when the second would have to wait for it.
                with (
                    patch.object(fcntl, "flock", finish_first_if_blocked),
                    patch("sys.argv", ["agentwatch", *args, str(second_state)]),
                    redirect_stdout(second_stdout),
                ):
                    self.assertEqual(main(), 0)
                self.assertIsNotNone(first_output, "second run did not contend for the state lock")
                self.assertEqual(first.returncode, 0, first_output[1])
            finally:
                first.kill()

        processed_lines = json.loads(self.state.read_text())["processed_lines"]
        initial_events = event_ids(events_from(first_output[0] + second_stdout.getvalue()))
        replay_events = event_ids(events_from(self.alerts().stdout))
        self.assertEqual((processed_lines, initial_events, replay_events),
                         (2, [("budget_exceeded", ["r1"]), ("timeout_streak", ["r1", "r2"])], []))

    def test_alerts_does_not_create_a_missing_log_at_the_lock_path(self):
        self.log = self.state.with_name("state.json.lock")

        result = self.alerts(exit_code=1)

        self.assertIn("alerts lock file must differ from --log", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.log.exists())
        self.assertFalse(self.state.exists())

    def test_alerts_rejects_a_lock_file_linked_to_the_config(self):
        self.write_rows(call(1))
        lock_path = self.state.with_name("state.json.lock")
        lock_path.hardlink_to(self.config)
        original_config = self.config.read_bytes()

        result = self.alerts(exit_code=1)

        self.assertIn("alerts lock file must differ from --config", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.config.read_bytes(), original_config)
        self.assertTrue(lock_path.samefile(self.config))
        self.assertFalse(self.state.exists())

    def test_alerts_cannot_use_an_input_as_state(self):
        self.write_rows({**call(1), "processed_lines": 0})
        original_log = self.log.read_bytes()
        config = json.loads(self.config.read_text())
        self.config.write_text(json.dumps({**config, "processed_lines": 0}))
        original_config = self.config.read_bytes()

        for source, option in ((self.log, "--log"), (self.config, "--config")):
            with self.subTest(option=option):
                result = self.cli("alerts", "--config", self.config, "--state", source,
                                  exit_code=1)
                self.assertIn(f"--state must differ from {option}", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(self.log.read_bytes(), original_log)
                self.assertEqual(self.config.read_bytes(), original_config)
                self.assertEqual(self.cli("trace", "r1").stdout.encode(), original_log)

    def test_alerts_share_progress_and_lock_through_a_state_symlink(self):
        alias = self.directory / "state-link.json"
        alias.symlink_to(self.state.name)

        self._assert_concurrent_alerts(alias)

        self.assertTrue(alias.is_symlink())
        self.assertEqual(json.loads(alias.read_text())["processed_lines"], 2)
        self.assertFalse(alias.with_name(alias.name + ".lock").exists())

    def test_alerts_reject_invalid_state_path_components(self):
        self.write_rows(call(1, tokens_in=11))
        blocker = self.directory / "not-a-directory"
        blocker.touch()
        invalid_path = blocker / ".." / self.state.name
        alias = self.directory / "state-link.json"
        alias.symlink_to(Path("missing-directory") / ".." / self.state.name)
        previous_state = b'{"processed_lines": 0}\n'

        for path, missing_error, existing_error in (
            (invalid_path, "Not a directory", "Not a directory"),
            (alias, "No such file or directory", "No such file or directory"),
            (f"{self.state}/", "No such file or directory", "Not a directory"),
            (f"{self.state}/.", "No such file or directory", "Not a directory"),
        ):
            for before, message in ((None, missing_error), (previous_state, existing_error)):
                with self.subTest(path=path, state_exists=before is not None):
                    if before is None:
                        self.state.unlink(missing_ok=True)
                    else:
                        self.state.write_bytes(before)
                    result = self.cli("alerts", "--config", self.config, "--state", path,
                                      exit_code=1)
                    self.assertIn(message, result.stderr)
                    self.assertEqual(result.stdout, "")
                    after = self.state.read_bytes() if self.state.exists() else None
                    self.assertEqual(after, before)

    def test_alerts_explains_when_unix_file_locking_is_unavailable(self):
        self.write_rows(call(1))
        argv = ["agentwatch", "alerts", "--log", str(self.log), "--config", str(self.config),
                "--state", str(self.state)]
        stderr = StringIO()
        with (
            patch.dict(sys.modules, {"fcntl": None}),
            patch.object(sys, "argv", argv),
            redirect_stderr(stderr),
        ):
            self.assertEqual(main(), 1)
        self.assertEqual(stderr.getvalue(), "error: alerts requires Unix file locking (fcntl)\n")
        self.assertFalse(self.state.with_name("state.json.lock").exists())
        self.assertFalse(self.state.exists())

    def test_alerts_reuse_a_read_only_lock(self):
        if os.geteuid() == 0:
            self.skipTest("root can open a read-only file for writing")
        self.write_rows(call(1, tokens_in=11))
        args = ("--config", self.config, "--state", self.state)

        first = self.cli("alerts", *args, umask=0o222)

        self.assertEqual(event_ids(events_from(first.stdout)), [("budget_exceeded", ["r1"])])
        lock_path = self.state.with_name("state.json.lock")
        self.assertEqual(stat.S_IMODE(lock_path.stat().st_mode), 0o444)
        second = self.cli("alerts", *args, umask=0o222)
        self.assertEqual((second.stdout, second.stderr), ("", ""))

    def test_alerts_reuse_a_lock_for_a_long_state_name(self):
        name_max = os.pathconf(self.directory, "PC_NAME_MAX")
        if name_max == -1:
            self.skipTest("filesystem does not report a filename limit")
        self.state = self.directory / ("s" * (name_max - 4))
        self.write_rows(call(1, tokens_in=11))
        inputs = set(self.directory.iterdir())

        first = self.alerts()

        self.assertEqual(event_ids(events_from(first.stdout)), [("budget_exceeded", ["r1"])])
        self.assertEqual(json.loads(self.state.read_text())["processed_lines"], 1)
        new_files = set(self.directory.iterdir()) - inputs
        self.assertEqual(len(new_files - {self.state}), 1)
        second = self.alerts()
        self.assertEqual((second.stdout, second.stderr), ("", ""))
        self.assertEqual(set(self.directory.iterdir()) - inputs, new_files)

    def test_06_summary_percentiles_use_nearest_rank_and_only_successes(self):
        successful = [call(i, latency=i * 10, tokens_in=3, tokens_out=5)
                      for i in range(20, 0, -1)]
        self.write_rows(
            *successful,
            call(21, "timeout", latency=9000, tokens_in=2),
            call(22, "error", "model-b", latency=1, tokens_out=3),
        )
        summary = json.loads(self.cli("summary").stdout)
        self.assertEqual(summary["by_user"]["alice"], {
            "calls": 22, "success_rate": 20 / 22, "timeouts": 1, "errors": 1,
            "p50_ms": 100, "p95_ms": 190, "tokens_in": 62, "tokens_out": 103,
        })
        self.assertEqual(summary["by_model"]["model-a"]["p95_ms"], 190)
        self.assertIsNone(summary["by_model"]["model-b"]["p50_ms"])
        self.assertIsNone(summary["by_model"]["model-b"]["p95_ms"])

    def test_07_trace_retrieves_the_original_alert_rows(self):
        originals = [" " + json.dumps(call(i, "timeout")) + "  " for i in (1, 2)]
        self.write_rows(*originals)
        event, = events_from(self.alerts().stdout)
        self.assertEqual(event["request_ids"], ["r1", "r2"])
        self.assertEqual(
            [self.cli("trace", request_id).stdout for request_id in event["request_ids"]],
            [row + "\n" for row in originals],
        )
        missing = self.cli("trace", "absent", exit_code=1)
        self.assertIn("not found: absent", missing.stderr)

    def test_readme_trace_retrieves_option_like_request_id(self):
        original = " " + json.dumps(dict(call(1, tokens_in=11), request_id="--help")) + "  "
        self.write_rows(original)
        event, = events_from(self.alerts().stdout)
        request_id, = event["request_ids"]

        readme = Path(__file__).resolve().parents[1] / "README.md"
        example = next(
            line for line in readme.read_text(encoding="utf-8").splitlines()
            if line.startswith("python3 -m agentwatch trace ")
        )
        args = shlex.split(example)
        args[0] = sys.executable
        args[args.index("--log") + 1] = str(self.log)
        args[-1] = request_id
        result = subprocess.run(args, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, original + "\n")

    def test_08_export_is_private_and_byte_repeatable(self):
        record = call(1, "timeout", user="private-alice", tokens_in=101)
        record.update(hostname="private-host.example", path="/private/log/calls.jsonl")
        self.write_rows(record, call(2, "timeout", user="private-bob"),
                        call(3, user="private-alice"), "bad")
        first = self.directory / "first.json"
        second = self.directory / "second.json"
        self.cli("export", "--config", self.config, "--out", first)
        other_log = self.directory / "renamed.jsonl"
        self.log.rename(other_log)
        self.log = other_log
        self.cli("export", "--config", self.config, "--out", second)

        payload = first.read_bytes()
        self.assertEqual(payload, second.read_bytes())
        for private in (b"private-alice", b"private-bob", b"private-host.example",
                        b"/private/log/calls.jsonl", str(self.directory).encode()):
            self.assertNotIn(private, payload)
        report = json.loads(payload)
        summary = json.loads(self.cli("summary").stdout)
        self.assertEqual(summary["by_user"], {
            "private-alice": {
                "calls": 2, "success_rate": 0.5, "timeouts": 1, "errors": 0,
                "p50_ms": 100, "p95_ms": 100, "tokens_in": 101, "tokens_out": 0,
            },
            "private-bob": {
                "calls": 1, "success_rate": 0, "timeouts": 1, "errors": 0,
                "p50_ms": None, "p95_ms": None, "tokens_in": 0, "tokens_out": 0,
            },
        })
        summary["by_user"] = {
            "user-1": summary["by_user"]["private-alice"],
            "user-2": summary["by_user"]["private-bob"],
        }
        self.assertEqual(report["summary"], summary)
        self.assertEqual(event_ids(report["alerts"]), [
            ("budget_exceeded", ["r1"]), ("timeout_streak", ["r1", "r2"]),
            ("recovered", ["r3"]),
        ])
        self.assertEqual(report["alerts"][0]["user"], "user-1")
        calls = {"r1": call(1, "timeout", user="user-1", tokens_in=101),
                 "r2": call(2, "timeout", user="user-2"), "r3": call(3, user="user-1")}
        for event in report["alerts"]:
            self.assertEqual(event["records"], [calls[request_id] for request_id in event["request_ids"]])

    def test_09_export_aliases_private_model_and_request_labels(self):
        path_model = "/Users/demo-owner/models/private"
        host_model = "inference.private.example"
        path_request = "/var/log/demo-owner/requests"
        host_request = "worker.private.example"
        first = call(1, "timeout", path_model, tokens_in=11)
        second = call(2, "timeout", path_model)
        first["request_id"] = host_request
        second["request_id"] = path_request
        self.write_rows(first, second, call(3, model=host_model, user="demo-owner"), call(4))
        output = self.directory / "export.json"
        self.cli("export", "--config", self.config, "--out", output)

        payload = output.read_text()
        self.cli("export", "--config", self.config, "--out", output)
        self.assertEqual(output.read_text(), payload)
        for private in (path_model, host_model, path_request, host_request, "demo-owner"):
            self.assertNotIn(private, payload)
        report = json.loads(payload)
        budget, streak = report["alerts"]
        self.assertEqual([budget["type"], streak["type"]], ["budget_exceeded", "timeout_streak"])
        self.assertEqual(budget["request_ids"], streak["request_ids"][:1])
        self.assertEqual(budget["records"], streak["records"][:1])
        self.assertEqual(len(set(streak["request_ids"])), 2)
        self.assertEqual([record["request_id"] for record in streak["records"]], streak["request_ids"])
        self.assertEqual([record["model"] for record in streak["records"]], [streak["model"]] * 2)
        models = report["summary"]["by_model"]
        self.assertEqual(len(models), 3)
        self.assertEqual(models[streak["model"]]["timeouts"], 2)
        self.assertEqual(models["model-a"]["calls"], 1)

    def test_10_state_keeps_numbers_private_and_preserves_trace(self):
        first = call(1, "timeout", user="0912345678", tokens_in=60)
        first["request_id"] = "0987654321"
        self.write_rows(first)
        self.assertEqual(self.alerts().stdout, "")
        for private in (first["user"], first["request_id"]):
            self.assertNotIn(private, self.state.read_text())

        second = call(2, "timeout", user=first["user"], tokens_out=41)
        self.write_rows(second, append=True)
        streak, budget = events_from(self.alerts().stdout)
        self.assertEqual(event_ids([streak, budget]), [
            ("timeout_streak", [first["request_id"], "r2"]), ("budget_exceeded", ["r2"]),
        ])
        self.assertEqual(budget["tokens"], 101)
        self.assertEqual(self.cli("trace", streak["request_ids"][0]).stdout, json.dumps(first) + "\n")
        for private in (first["user"], first["request_id"]):
            self.assertNotIn(private, self.state.read_text())

    def test_11_alerts_retry_incomplete_last_line(self):
        self.write_rows(call(1, "timeout"))
        tail = json.dumps(call(2, "timeout", ts="2026-11-27T02:00:01Z"))
        with self.log.open("a", encoding="utf-8") as target:
            target.write(tail[:-1])
        pending = self.alerts()
        self.assertEqual(json.loads(self.state.read_text())["processed_lines"], 1)
        self.assertEqual((pending.stdout, pending.stderr), ("", ""))

        with self.log.open("a", encoding="utf-8") as target:
            target.write(tail[-1:] + "\nnot json\n")
        completed = self.alerts()
        self.assertEqual(event_ids(events_from(completed.stdout)), [("timeout_streak", ["r1", "r2"])])
        self.assertIn("line 3:", completed.stderr)
        self.assertEqual(json.loads(self.state.read_text())["processed_lines"], 3)
        self.assertEqual(self.alerts().stderr, "")

    def test_alerts_keep_line_count_when_newline_is_appended_during_read(self):
        self.log.write_text(json.dumps(call(1, "timeout")), encoding="utf-8")
        parse = logread._parse

        def append_after_first_row(raw, line_number):
            record = parse(raw, line_number)
            if line_number == 1:
                with self.log.open("a", encoding="utf-8") as target:
                    target.write("\n" + json.dumps(call(2, "timeout")) + "\n")
            return record

        args = ["agentwatch", "alerts", "--log", str(self.log),
                "--config", str(self.config), "--state", str(self.state)]
        stdout, stderr = StringIO(), StringIO()
        with (
            patch("sys.argv", args),
            patch.object(logread, "_parse", append_after_first_row),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            self.assertEqual(main(), 0)
        self.assertEqual(json.loads(self.state.read_text())["processed_lines"], 1,
                         stderr.getvalue())
        self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", ""))

        second = self.alerts()
        self.assertEqual(event_ids(events_from(second.stdout)), [("timeout_streak", ["r1", "r2"])])
        self.assertEqual(second.stderr, "")
        self.assertEqual(json.loads(self.state.read_text())["processed_lines"], 2)
        third = self.alerts()
        self.assertEqual((third.stdout, third.stderr), ("", ""))

    def test_alerts_accept_trailing_whitespace_added_to_an_unterminated_row(self):
        first_row = json.dumps(call(1, "timeout", user="用户"), ensure_ascii=False)
        self.log.write_text(first_row, encoding="utf-8")
        first = self.alerts()
        self.assertEqual((first.stdout, first.stderr), ("", ""))
        self.assertEqual(json.loads(self.state.read_text())["processed_lines"], 1)
        saved = self.state.read_bytes()

        second_row = json.dumps(call(2, "timeout"))
        edited = first_row.replace('"r1"', '"r3"')
        self.log.write_text(edited + " \t\n" + second_row + "\n", encoding="utf-8")
        rejected = self.alerts(exit_code=1)
        self.assertIn("log does not match saved alert progress", rejected.stderr)
        self.assertEqual(self.state.read_bytes(), saved)

        self.log.write_text(first_row, encoding="utf-8")
        with self.log.open("a", encoding="utf-8") as target:
            target.write(" \t\n" + second_row + "\n")
        second = self.alerts()
        self.assertEqual(event_ids(events_from(second.stdout)), [("timeout_streak", ["r1", "r2"])])
        self.assertEqual(second.stderr, "")
        self.assertEqual(json.loads(self.state.read_text())["processed_lines"], 2)
        third = self.alerts()
        self.assertEqual((third.stdout, third.stderr), ("", ""))

    def test_12_alerts_reject_older_appends_without_advancing(self):
        self.write_rows(call(2))
        self.assertEqual(self.alerts().stdout, "")
        previous_state = self.state.read_bytes()
        self.write_rows(call(1, "timeout"), call(3, "timeout"), append=True)
        full_run = self.cli("alerts", "--config", self.config, "--state", self.directory / "fresh.json")
        self.assertEqual(full_run.stdout, "")

        incremental = self.alerts(exit_code=1)
        self.assertEqual(incremental.stdout, "")
        self.assertIn("line 2:", incremental.stderr)
        self.assertIn("older than", incremental.stderr)
        self.assertEqual(self.state.read_bytes(), previous_state)

    def test_alerts_reject_shorter_log_without_rewinding_state(self):
        first = call(1, user="bob", tokens_in=40)
        second = call(2, user="bob", tokens_in=40)
        self.write_rows(first, second)
        self.assertEqual(self.alerts().stdout, "")
        previous_state = self.state.read_bytes()

        self.write_rows(first)
        shortened = self.alerts(exit_code=1)
        self.assertEqual(shortened.stdout, "")
        self.assertIn("log is shorter than saved alert progress", shortened.stderr)
        self.assertEqual(self.state.read_bytes(), previous_state)

        self.write_rows(second, append=True)
        restored = self.alerts()
        self.assertEqual((restored.stdout, restored.stderr), ("", ""))

    def test_alerts_reject_progress_from_another_log(self):
        original_log = self.log
        original_log.write_text(json.dumps(call(1, "timeout")), encoding="utf-8")
        self.assertEqual(self.alerts().stdout, "")
        saved = self.state.read_bytes()

        self.log = self.directory / "other.jsonl"
        self.write_rows(call(2), call(3, "timeout"))
        fresh = self.cli("alerts", "--config", self.config, "--state",
                         self.directory / "fresh.json")
        self.assertEqual(fresh.stdout, "")
        rejected = self.alerts(exit_code=1)
        self.assertEqual(rejected.stdout, "")
        self.assertIn("log does not match saved alert progress", rejected.stderr)
        self.assertEqual(self.state.read_bytes(), saved)

        self.log = original_log
        # The previously valid last row did not end in a newline.
        self.write_rows("", call(3, "timeout"), append=True)
        self.assertEqual(event_ids(events_from(self.alerts().stdout)), [
            ("timeout_streak", ["r1", "r3"]),
        ])

    def test_alerts_check_legacy_progress_before_saving_log_digest(self):
        original_log = self.log
        first = call(1, "timeout")
        self.write_rows(first)
        # State emitted by 4670b82 before log digests were stored.
        saved = json.dumps({
            "processed_lines": 1,
            "last_timestamp": first["ts"],
            "exact_timestamps": True,
            "log_validation_version": 1,
            "offset_minutes_validated": True,
            "timeouts": {sha256(b"model-a").hexdigest(): [1]},
            "daily_usage": {sha256(b"alice").hexdigest(): {
                "2026-11-27": {"tokens": 0, "alerted": False},
            }},
        }).encode()

        self.log = self.directory / "other.jsonl"
        for other in (call(2), call(2, "timeout", "model-b"), "not json"):
            with self.subTest(first_row=other):
                self.state.write_bytes(saved)
                self.write_rows(other, call(3, "timeout"))
                rejected = self.alerts(exit_code=1)
                self.assertEqual(rejected.stdout, "")
                self.assertIn("log does not match saved alert progress", rejected.stderr)
                self.assertEqual(self.state.read_bytes(), saved)

        self.log = original_log
        self.write_rows(call(3, "timeout"), append=True)
        self.state.write_bytes(saved)
        rejected = self.alerts(exit_code=1)
        self.assertEqual(rejected.stdout, "")
        self.assertIn("cannot verify timeout_streak", rejected.stderr)
        self.assertEqual(self.state.read_bytes(), saved)

        # A known threshold allows an otherwise matching state to gain its first log digest.
        self.state.write_text(json.dumps({**json.loads(saved), "timeout_streak": 2}))
        self.assertEqual(event_ids(events_from(self.alerts().stdout)), [
            ("timeout_streak", ["r1", "r3"]),
        ])
        self.assertIsNotNone(json.loads(self.state.read_text())["log_digest"])

    def test_alerts_reject_duplicate_timeout_streak_in_either_order(self):
        budgets = '"daily_token_budget": {}, "default_daily_token_budget": 100'
        for first, second in ((2, 3), (3, 2)):
            with self.subTest(first=first, second=second):
                self.state = self.directory / f"state-{second}.json"
                self.config.write_text(f'{{"timeout_streak": {second}, {budgets}}}',
                                       encoding="utf-8")
                self.write_rows(call(1))
                self.assertEqual(self.alerts().stdout, "")
                saved = self.state.read_bytes()
                self.write_rows(call(2, "timeout"), call(3, "timeout"), append=True)
                self.config.write_text(
                    f'{{"timeout_streak": {first}, "timeout_streak": {second}, {budgets}}}',
                    encoding="utf-8",
                )

                rejected = self.alerts(exit_code=1)
                self.assertEqual(rejected.stderr, "error: duplicate timeout_streak\n")
                self.assertEqual(rejected.stdout, "")
                self.assertEqual(self.state.read_bytes(), saved)

    def test_alerts_reject_duplicate_user_budgets_in_either_order(self):
        self.write_rows(call(1))
        self.assertEqual(self.alerts().stdout, "")
        saved = self.state.read_bytes()
        self.write_rows(call(2, user="demo", tokens_in=11), append=True)

        for first, second in ((10, 100), (100, 10)):
            duplicate = f'"daily_token_budget": {{"demo": {first}, "demo": {second}}}'
            for location, budgets in (
                ("same section", duplicate),
                ("separate sections", f'"daily_token_budget": {{"demo": {first}}}, '
                                      f'"daily_token_budget": {{"demo": {second}}}'),
                ("overwritten section", duplicate + ', "daily_token_budget": {"alice": 10}'),
            ):
                with self.subTest(location=location, first=first, second=second):
                    self.state.write_bytes(saved)
                    self.config.write_text(
                        f'{{"timeout_streak": 2, {budgets}, "default_daily_token_budget": 100}}',
                        encoding="utf-8",
                    )
                    rejected = self.alerts(exit_code=1)
                    self.assertEqual(rejected.stdout, "")
                    self.assertIn("duplicate daily_token_budget user 'demo'", rejected.stderr)
                    self.assertEqual(self.state.read_bytes(), saved)

    def test_alerts_reject_duplicate_budget_sections_with_distinct_users(self):
        self.write_rows(call(1))
        self.assertEqual(self.alerts().stdout, "")
        saved = self.state.read_bytes()
        self.write_rows(call(2, user="alice", tokens_in=11), append=True)

        alice = '"daily_token_budget": {"alice": 10}'
        bob = '"daily_token_budget": {"bob": 100}'
        for first, second in ((alice, bob), (bob, alice)):
            with self.subTest(first=first):
                self.state.write_bytes(saved)
                self.config.write_text(
                    f'{{"timeout_streak": 2, {first}, {second}, "default_daily_token_budget": 100}}',
                    encoding="utf-8",
                )
                rejected = self.alerts(exit_code=1)
                self.assertEqual(rejected.stderr, "error: duplicate daily_token_budget section\n")
                self.assertEqual(rejected.stdout, "")
                self.assertEqual(self.state.read_bytes(), saved)

    def test_alerts_reject_duplicate_default_budget_and_slow_call_threshold(self):
        config = json.loads(self.config.read_text(encoding="utf-8"))
        self.write_rows(call(1, user="bob"))
        self.assertEqual(self.alerts().stdout, "")
        saved = self.state.read_bytes()
        self.write_rows(call(2, user="bob", tokens_in=11, latency=150), append=True)

        for field, low, high in (
            ("default_daily_token_budget", 10, 100), ("slow_call_ms", 100, 200),
        ):
            for first, second in ((low, high), (high, low)):
                with self.subTest(field=field, first=first, second=second):
                    self.state.write_bytes(saved)
                    with_first = json.dumps({**config, field: first})
                    self.config.write_text(f'{with_first[:-1]}, "{field}": {second}}}',
                                           encoding="utf-8")

                    rejected = self.alerts(exit_code=1)
                    self.assertEqual(rejected.stderr, f"error: duplicate {field}\n")
                    self.assertEqual(rejected.stdout, "")
                    self.assertEqual(self.state.read_bytes(), saved)

    def test_13_duplicate_request_ids_report_conflicting_lines(self):
        self.write_rows(call(1), "bad")
        self.assertEqual(self.alerts().stdout, "")
        previous_state = self.state.read_bytes()
        duplicate = call(2, "timeout")
        duplicate["request_id"] = "r1"
        self.write_rows(duplicate, call(3, "timeout"), append=True)
        output = self.directory / "export.json"
        for command, args in (
            ("trace", ("r1",)),
            ("export", ("--config", self.config, "--out", output)),
            ("alerts", ("--config", self.config, "--state", self.state)),
        ):
            with self.subTest(command=command):
                result = self.cli(command, *args, exit_code=1)
                self.assertEqual(result.stdout, "")
                self.assertIn("duplicate request_id 'r1' on lines 1 and 3", result.stderr)
        self.assertFalse(output.exists())
        self.assertEqual(self.state.read_bytes(), previous_state)

    def test_14_export_cannot_overwrite_its_inputs(self):
        self.write_rows(call(1))
        for source in (self.log, self.config):
            before = source.read_bytes()
            symlink = self.directory / f"{source.name}.link"
            symlink.symlink_to(source)
            hardlink = self.directory / f"{source.name}.hard"
            hardlink.hardlink_to(source)
            for output in (source, symlink, hardlink):
                with self.subTest(source=source.name, output=output.name):
                    result = subprocess.run(
                        [sys.executable, "-m", "agentwatch", "export", "--log", str(self.log),
                         "--config", str(self.config), "--out", str(output)],
                        capture_output=True, text=True,
                    )
                    after = source.read_bytes()
                    if after != before:
                        source.write_bytes(before)
                    self.assertEqual(after, before)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn("--out must differ from", result.stderr)

    def test_15_configurable_streak_and_success_are_model_specific(self):
        config = json.loads(self.config.read_text())
        config["timeout_streak"] = 3
        self.config.write_text(json.dumps(config))
        self.write_rows(call(1, "timeout", "model-b"), call(2, "timeout"))
        self.assertEqual(self.alerts().stdout, "")
        self.write_rows(call(3), call(4, "timeout", "model-b"), append=True)
        self.assertEqual(self.alerts().stdout, "")
        self.write_rows(call(5, "timeout", "model-b"), append=True)
        events = events_from(self.alerts().stdout)
        self.assertEqual(event_ids(events), [("timeout_streak", ["r1", "r4", "r5"])])
        self.assertEqual(events[0]["model"], "model-b")

    def test_alerts_reject_a_changed_timeout_threshold_without_advancing(self):
        config = json.loads(self.config.read_text())
        self.config.write_text(json.dumps({**config, "timeout_streak": 3}))
        self.write_rows(call(1, "timeout"), call(2, "timeout"))
        self.assertEqual(self.alerts().stdout, "")
        previous_state = self.state.read_bytes()

        self.config.write_text(json.dumps({**config, "timeout_streak": 2}))
        self.write_rows(call(3), append=True)
        result = self.alerts(exit_code=1)

        self.assertEqual(result.stdout, "")
        self.assertIn("timeout_streak changed", result.stderr)
        self.assertEqual(self.state.read_bytes(), previous_state)

    def test_alerts_recover_an_alerted_legacy_streak_without_a_saved_threshold(self):
        first, second = call(1, "timeout"), call(2, "timeout")
        self.write_rows(first, second)
        model = sha256(b"model-a").hexdigest()
        # State emitted by 56b7d65 after the timeout alert.
        self.state.write_text(json.dumps({
            "processed_lines": 2,
            "log_digest": sha256(self.log.read_bytes()).hexdigest(),
            "last_timestamp": second["ts"],
            "exact_timestamps": True,
            "log_validation_version": 1,
            "offset_minutes_validated": True,
            "timeouts": {model: [1, 2]},
            "alerted_timeouts": {model: True},
            "daily_usage": {sha256(b"alice").hexdigest(): {
                "2026-11-27": {"tokens": 0, "alerted": False},
            }},
        }), encoding="utf-8")
        self.write_rows(call(3), append=True)

        resumed = self.alerts()
        self.assertEqual(resumed.stderr, "")
        self.assertEqual(event_ids(events_from(resumed.stdout)), [("recovered", ["r3"])])
        self.assertEqual(json.loads(self.state.read_text())["timeout_streak"], 2)
        replay = self.alerts()
        self.assertEqual((replay.stdout, replay.stderr), ("", ""))

    def test_alerts_reject_legacy_progress_with_an_unknown_timeout_threshold(self):
        config = json.loads(self.config.read_text())
        self.config.write_text(json.dumps({**config, "timeout_streak": 3}))
        self.write_rows(call(1, "timeout"), call(2, "timeout"))
        self.assertEqual(self.alerts().stdout, "")
        legacy_state = json.loads(self.state.read_text())
        legacy_state.pop("timeout_streak")
        previous_state = json.dumps(legacy_state).encode()
        self.state.write_bytes(previous_state)

        self.config.write_text(json.dumps({**config, "timeout_streak": 2}))
        self.write_rows(call(3), append=True)
        result = self.alerts(exit_code=1)

        self.assertEqual(result.stdout, "")
        self.assertIn("cannot verify timeout_streak", result.stderr)
        self.assertEqual(self.state.read_bytes(), previous_state)

    def test_16_budget_uses_each_timestamp_local_date(self):
        self.write_rows(
            call(1, ts="2026-11-27T23:59:58-05:00", tokens_in=10),
            call(2, ts="2026-11-27T23:59:59-05:00", tokens_out=1),
            call(3, ts="2026-11-28T00:00:00-05:00", tokens_in=10),
            call(4, ts="2026-11-28T00:00:01-05:00", tokens_out=1),
        )
        self.assertEqual(
            [(event["date"], event["tokens"], event["request_ids"])
             for event in events_from(self.alerts().stdout)],
            [("2026-11-27", 11, ["r2"]), ("2026-11-28", 11, ["r4"])],
        )

    def test_17_budget_crosses_threshold_only_after_append(self):
        self.write_rows(call(1, tokens_in=6))
        self.assertEqual(self.alerts().stdout, "")
        self.write_rows(call(2, tokens_out=5), append=True)
        events = events_from(self.alerts().stdout)
        self.assertEqual(event_ids(events), [("budget_exceeded", ["r2"])])
        event = events[0]
        self.assertEqual((event["tokens"], event["budget"]), (11, 10))
        self.assertEqual(self.alerts().stdout, "")

    def test_budget_combines_a_users_usage_across_models_after_append(self):
        self.write_rows(call(1, tokens_in=6))
        self.assertEqual(self.alerts().stdout, "")

        self.write_rows(call(2, model="model-b", tokens_out=5), append=True)
        events = events_from(self.alerts().stdout)
        self.assertEqual(event_ids(events), [("budget_exceeded", ["r2"])])
        self.assertEqual((events[0]["user"], events[0]["tokens"], events[0]["budget"]),
                         ("alice", 11, 10))

        self.write_rows(call(3, tokens_in=1), append=True)
        self.assertEqual(self.alerts().stdout, "")
        self.assertEqual(self.alerts().stdout, "")

    def test_18_nearest_rank_rounds_up_for_three_successes(self):
        self.write_rows(call(1, latency=30), call(2, latency=10), call(3, latency=20))
        metrics = json.loads(self.cli("summary").stdout)["by_user"]["alice"]
        self.assertEqual((metrics["p50_ms"], metrics["p95_ms"]), (20, 30))

    def test_19_legacy_state_keeps_progress_and_rewrites_identifiers(self):
        first = call(1, "timeout", user="0912345678", tokens_in=101)
        first["request_id"] = "0987654321"
        self.write_rows(first, call(2, "timeout", user=first["user"], tokens_out=1))
        self.state.write_text(json.dumps({
            "processed_lines": 1,
            "timeout_streak": 2,
            "timeouts": {"model-a": [first["request_id"]]},
            "daily_usage": {first["user"]: {"2026-11-27": {"tokens": 101, "alerted": True}}},
        }))
        self.assertEqual(event_ids(events_from(self.alerts().stdout)), [
            ("timeout_streak", [first["request_id"], "r2"]),
        ])
        self.assertEqual(json.loads(self.state.read_text())["processed_lines"], 2)
        for private in (first["user"], first["request_id"]):
            self.assertNotIn(private, self.state.read_text())

    def test_alerts_rebuild_state_after_log_validation_changes(self):
        user_key = sha256(b"alice").hexdigest()
        model_key = sha256(b"model-a").hexdigest()
        for status, field, validation in (
            ("timeout", "tokens_in", {}),
            ("timeout", "request_id", {}),
            ("error", "tokens_in", {}),
            ("timeout", "tokens_in", {"offset_minutes_validated": True}),
        ):
            with self.subTest(status=status, field=field, validation=validation):
                rejected = call(2, status, tokens_in=6)
                if field == "request_id":
                    bad_row = json.dumps({**rejected, "request_id": "\ud83d"})
                else:
                    bad_row = json.dumps(rejected).replace('"tokens_in": 6',
                                                           '"tokens_in": 12, "tokens_in": 6')
                self.write_rows(call(1, "error", tokens_in=2), bad_row,
                                call(3, "timeout", tokens_in=3))
                self.state.write_text(json.dumps({
                    "processed_lines": 2,
                    "timeout_streak": 2,
                    "last_timestamp": rejected["ts"],
                    "exact_timestamps": True,
                    "timeouts": {model_key: [2]} if status == "timeout" else {},
                    "daily_usage": {user_key: {"2026-11-27": {"tokens": 8, "alerted": False}}},
                    **validation,
                }), encoding="utf-8")

                result = self.alerts()
                self.assertEqual((result.stdout, result.stderr), ("", ""))
                upgraded = json.loads(self.state.read_text())
                self.assertEqual(upgraded["processed_lines"], 3)
                self.assertEqual(upgraded["log_validation_version"], 1)
                self.assertIs(upgraded["offset_minutes_validated"], True)

                self.write_rows(call(4, "timeout", tokens_in=6), append=True)
                events = events_from(self.alerts().stdout)
                self.assertEqual(event_ids(events), [
                    ("timeout_streak", ["r3", "r4"]), ("budget_exceeded", ["r4"]),
                ])
                self.assertEqual(events[1]["tokens"], 11)
                self.assertEqual(self.alerts().stdout, "")

    def test_alerts_upgrade_keeps_processed_bad_tail_without_newline(self):
        for bad_fields in (
            {"request_id": "\ud83d"},
            {"ts": "2026-11-27T10:00:01+08:60"},
            {"ts": "2026-11-27T10:00:01+08:60\0"},
        ):
            with self.subTest(bad_fields=bad_fields):
                rejected = {**call(1, "error"), **bad_fields}
                bad_row = json.dumps(rejected)
                self.log.write_text(bad_row, encoding="utf-8")
                self.state.write_text(json.dumps({
                    "processed_lines": 1,
                    "last_timestamp": rejected["ts"],
                    "exact_timestamps": True,
                    "timeouts": {},
                    "daily_usage": {sha256(b"alice").hexdigest(): {
                        "2026-11-27": {"tokens": 0, "alerted": False},
                    }},
                }), encoding="utf-8")

                for _ in range(2):
                    result = self.alerts()
                    self.assertEqual((result.stdout, result.stderr), ("", ""))
                    saved = json.loads(self.state.read_text())
                    self.assertEqual(saved["processed_lines"], 1)
                    self.assertIsNone(saved["last_timestamp"])

                self.log.write_text(bad_row[:-1], encoding="utf-8")
                result = self.alerts(exit_code=1)
                self.assertIn("log is shorter than saved alert progress", result.stderr)

    def test_20_alerts_keep_submicrosecond_order_and_progress(self):
        with self.subTest("sort within a microsecond"):
            self.write_rows(
                call(1, "timeout", ts="2026-11-27T02:00:00.000000900Z"),
                call(2, ts="2026-11-27T10:00:00.000000100+08:00"),
                call(3, "timeout", ts="2026-11-27T02:00:00.000001000Z"),
            )
            self.assertEqual(event_ids(events_from(self.alerts().stdout)), [
                ("timeout_streak", ["r1", "r3"]),
            ])

        with self.subTest("reject an older append within a microsecond"):
            self.state = self.directory / "incremental.json"
            self.write_rows(call(1, "timeout", ts="2026-11-27T02:00:00.000000900Z"))
            self.assertEqual(self.alerts().stdout, "")
            previous_state = self.state.read_bytes()
            self.write_rows(call(2, "timeout", ts="2026-11-27T10:00:00.000000100+08:00"),
                            append=True)
            rejected = self.alerts(exit_code=1)
            self.assertEqual(rejected.stdout, "")
            self.assertIn("line 2: timestamp is older", rejected.stderr)
            self.assertEqual(self.state.read_bytes(), previous_state)

    def test_21_alerts_do_not_emit_until_state_can_be_written(self):
        root = Path(__file__).resolve().parents[1]
        self.log = root / "data" / "sample.jsonl"
        self.config = root / "config.json"
        self.state = self.directory / "missing" / "state.json"

        failed = self.alerts(exit_code=1)
        self.assertIn("error:", failed.stderr)
        self.assertEqual(len(events_from(failed.stdout)), 0)

        self.state.parent.mkdir()
        retried = events_from(self.alerts().stdout)
        self.assertEqual(len(retried), 8)
        self.assertEqual(len({(kind, tuple(ids)) for kind, ids in event_ids(retried)}), 8)
        self.assertEqual(self.alerts().stdout, "")

    def test_alerts_do_not_emit_when_state_write_fails_after_locking(self):
        import fcntl

        self.write_rows(call(1, tokens_in=11))
        argv = ["agentwatch", "alerts", "--log", str(self.log), "--config", str(self.config),
                "--state", str(self.state)]
        stdout, stderr = StringIO(), StringIO()
        with (
            patch.object(sys, "argv", argv),
            patch.object(fcntl, "flock", wraps=fcntl.flock) as lock,
            patch("agentwatch.__main__.json.dump",
                  side_effect=OSError("simulated state write failure")) as write,
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            self.assertEqual(main(), 1)

        lock.assert_called_once()
        write.assert_called_once()
        self.assertEqual(stderr.getvalue(), "error: simulated state write failure\n")
        self.assertEqual(events_from(stdout.getvalue()), [])
        self.assertFalse(self.state.exists())
        self.assertEqual(event_ids(events_from(self.alerts().stdout)), [("budget_exceeded", ["r1"])])

    def test_22_export_aliases_cannot_reuse_private_identifiers(self):
        model = "model-1"
        requests = ["request-1", "request-2"]
        first = call(1, "timeout", model)
        second = call(2, "timeout", model)
        first["request_id"], second["request_id"] = requests
        self.write_rows(first, second)
        output = self.directory / "export.json"
        self.cli("export", "--config", self.config, "--out", output)

        report = json.loads(output.read_text())
        event, = report["alerts"]
        models = report["summary"]["by_model"]
        self.assertTrue({model, *requests}.isdisjoint({*models, *event["request_ids"]}),
                        (list(models), event["request_ids"]))
        self.assertEqual(list(models), [event["model"]])
        self.assertEqual(len(set(event["request_ids"])), 2)
        self.assertEqual([record["request_id"] for record in event["records"]],
                         event["request_ids"])
        self.assertEqual([record["model"] for record in event["records"]], [event["model"]] * 2)

    def test_export_keeps_four_digit_request_ids_and_aliases_five_digit_ids(self):
        self.write_rows(call(9999, "timeout"), call(10000, "timeout"))
        output = self.directory / "export.json"
        self.cli("export", "--config", self.config, "--out", output)

        exported = output.read_text(encoding="utf-8")
        event, = json.loads(exported)["alerts"]
        self.assertEqual(event["request_ids"], ["r9999", "request-1"])
        self.assertEqual([record["request_id"] for record in event["records"]],
                         event["request_ids"])
        self.assertNotIn("r10000", exported)

    def test_23_failed_export_preserves_the_previous_report(self):
        self.write_rows(call(1))
        output = self.directory / "export.json"
        self.cli("export", "--config", self.config, "--out", output)
        previous_report = output.read_bytes()
        previous_files = set(self.directory.iterdir())
        self.write_rows(call(2), append=True)

        stderr = StringIO()

        def fail_report_write(value, *, file):
            if file is stderr:
                print(value, file=file)
                return
            file.write(value[:10])
            raise OSError("simulated disk full")

        argv = ["agentwatch", "export", "--log", str(self.log), "--config", str(self.config),
                "--out", str(output)]
        with (
            patch.object(sys, "argv", argv),
            patch("agentwatch.__main__.print", fail_report_write, create=True),
            redirect_stderr(stderr),
        ):
            self.assertEqual(main(), 1)
        self.assertIn("simulated disk full", stderr.getvalue())
        self.assertEqual(output.read_bytes(), previous_report)
        self.assertEqual(set(self.directory.iterdir()), previous_files)

    def test_24_alerts_report_an_invalid_state_cursor(self):
        self.write_rows(call(1))
        for state, reason in (
            ({}, "missing processed_lines"),
            ({"processed_lines": -1}, "processed_lines must be a non-negative integer"),
            ({"processed_lines": True}, "processed_lines must be a non-negative integer"),
            ([], "must contain a JSON object"),
        ):
            with self.subTest(state=state):
                original = json.dumps(state).encode()
                self.state.write_bytes(original)
                result = self.alerts(exit_code=1)
                self.assertEqual(result.stdout, "")
                self.assertIn(reason, result.stderr)
                self.assertIn(str(self.state), result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(self.state.read_bytes(), original)

    def test_25_alerts_rebuild_truncated_legacy_progress(self):
        first = call(1, "timeout", ts="2026-11-27T02:00:00.000000900Z")
        second = call(2, ts="2026-11-27T02:00:00.000000100Z")
        # The old version processed these two calls in file order, clearing the streak.
        legacy_state = json.dumps({
            "processed_lines": 2,
            "last_timestamp": "2026-11-27T02:00:00+00:00",
            "timeouts": {},
            "daily_usage": {sha256(b"alice").hexdigest(): {
                "2026-11-27": {"tokens": 0, "alerted": False},
            }},
        }).encode()
        for fraction, exit_code in (("000000500", 1), ("000001000", 0)):
            with self.subTest(fraction=fraction):
                self.state.write_bytes(legacy_state)
                self.write_rows(first, second, call(3, "timeout", ts=f"2026-11-27T02:00:00.{fraction}Z"))
                result = self.alerts(exit_code=exit_code)
                if exit_code:
                    self.assertEqual(result.stdout, "")
                    self.assertIn("line 3: timestamp is older", result.stderr)
                    self.assertEqual(self.state.read_bytes(), legacy_state)
                else:
                    self.assertEqual(event_ids(events_from(result.stdout)), [
                        ("timeout_streak", ["r1", "r3"]),
                    ])
                    self.assertEqual(json.loads(self.state.read_text())["timeout_streak"], 2)
                    self.assertEqual(self.alerts().stdout, "")

    def test_alerts_rebuild_legacy_progress_with_invalid_offset_minutes(self):
        day = "2026-11-27"
        invalid = call(1, "timeout", ts=f"{day}T10:00:01+08:60", tokens_in=8)
        valid = call(2, "timeout", "model-b", user="bob", tokens_in=101)
        alice = sha256(b"alice").hexdigest()
        bob = sha256(b"bob").hexdigest()
        for history, validation in (
            ([invalid], {}),
            ([invalid, valid], {}),
            ([invalid], {"log_validation_version": 1}),
            ([invalid, valid], {"log_validation_version": 1}),
        ):
            with self.subTest(saved_through=len(history), validation=validation):
                self.write_rows(*history)
                # The previous parser accepted line 1 and saved its timeout and tokens.
                timeouts = {sha256(b"model-a").hexdigest(): [1]}
                usage = {alice: {day: {"tokens": 8, "alerted": False}}}
                if len(history) == 2:
                    timeouts[sha256(b"model-b").hexdigest()] = [2]
                    usage[bob] = {day: {"tokens": 101, "alerted": True}}
                self.state.write_text(json.dumps({
                    "processed_lines": len(history),
                    "timeout_streak": 2,
                    "last_timestamp": history[-1]["ts"],
                    "exact_timestamps": True,
                    "timeouts": timeouts,
                    "daily_usage": usage,
                    **validation,
                }))

                appended = call(3, "timeout", tokens_in=3)
                self.write_rows(appended, append=True)
                result = self.alerts()
                self.assertEqual((result.stdout, result.stderr), ("", ""))
                saved = json.loads(self.state.read_text())
                self.assertEqual(saved["processed_lines"], len(history) + 1)
                self.assertEqual(saved["last_timestamp"], appended["ts"])
                self.assertEqual(saved["daily_usage"][alice][day], {"tokens": 3, "alerted": False})
                if len(history) == 2:
                    self.assertEqual(saved["daily_usage"][bob], usage[bob])

                self.write_rows(call(4, "timeout", tokens_in=8), append=True)
                self.assertEqual(event_ids(events_from(self.alerts().stdout)), [
                    ("timeout_streak", ["r3", "r4"]),
                    ("budget_exceeded", ["r4"]),
                ])
                self.assertEqual(self.alerts().stdout, "")

    def test_alerts_upgrade_keeps_real_notices_without_inventing_recovery(self):
        day = "2026-11-27"
        invalid_ts = f"{day}T11:00:02+08:60"
        user_key = sha256(b"alice").hexdigest()
        model_key = sha256(b"model-a").hexdigest()
        for status, last_line, old_streak, expected in (
            ("ok", 3, [3], []),
            ("timeout", 2, [1, 2], [("recovered", ["r4"])]),
        ):
            with self.subTest(invalid_status=status):
                first = call(1, "timeout", tokens_in=8 if status == "ok" else 3)
                invalid = call(2, status, ts=invalid_ts, tokens_in=11 - first["tokens_in"])
                history = [first, invalid]
                if last_line == 3:
                    history.append(call(3, "timeout"))
                self.write_rows(*history)
                # Use the old parser's progress with the threshold known for this replay test.
                self.state.write_text(json.dumps({
                    "processed_lines": last_line,
                    "timeout_streak": 2,
                    "last_timestamp": history[-1]["ts"],
                    "exact_timestamps": True,
                    "log_validation_version": 1,
                    "timeouts": {model_key: old_streak},
                    "daily_usage": {user_key: {day: {"tokens": 11, "alerted": True}}},
                }))
                self.write_rows(call(4, tokens_in=11 - first["tokens_in"]), append=True)
                result = self.alerts()
                self.assertEqual(event_ids(events_from(result.stdout)), expected)
                saved = json.loads(self.state.read_text())
                self.assertEqual(saved["daily_usage"][user_key][day],
                                 {"tokens": 11, "alerted": True})
                self.assertEqual(self.alerts().stdout, "")

    def test_26_alerts_sort_by_utc_with_fractional_offsets(self):
        self.write_rows(
            call(1, "timeout", ts="2026-11-27T02:00:00.000000500Z"),
            call(2, ts="2026-11-27T03:00:00.000000900+01:00:00.000000800"),
            call(3, "timeout", ts="2026-11-27T03:00:00.000001800+01:00:00.000000800"),
        )
        result = self.alerts()
        self.assertEqual(result.stderr, "")
        self.assertEqual(event_ids(events_from(result.stdout)), [
            ("timeout_streak", ["r1", "r3"]),
        ])
        previous_state = self.state.read_bytes()
        self.write_rows(call(4, ts="2026-11-27T02:00:00.000000999Z"), append=True)
        result = self.alerts(exit_code=1)
        self.assertEqual(result.stdout, "")
        self.assertIn("line 4: timestamp is older", result.stderr)
        self.assertEqual(self.state.read_bytes(), previous_state)

    @unittest.skipUnless(os.name == "posix", "requires POSIX file modes and umask")
    def test_27_export_respects_file_permissions(self):
        self.write_rows(call(1))
        output = self.directory / "export.json"
        with self.subTest("new report uses the umask"):
            self.cli("export", "--config", self.config, "--out", output, umask=0o027)
            self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o640)
        with self.subTest("overwrite keeps the existing mode"):
            output.chmod(0o644)
            self.cli("export", "--config", self.config, "--out", output, umask=0o077)
            self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o644)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires POSIX named pipes")
    def test_28_export_streams_to_a_named_pipe(self):
        self.write_rows(call(1))
        output = self.directory / "export.pipe"
        os.mkfifo(output)
        reader = os.open(output, os.O_RDONLY | os.O_NONBLOCK)
        try:
            self.cli("export", "--config", self.config, "--out", output)
            self.assertTrue(stat.S_ISFIFO(output.stat().st_mode))
            report = json.loads(os.read(reader, 4096))
            self.assertEqual(report["alerts"], [])
            self.assertEqual(report["summary"]["by_user"]["user-1"]["calls"], 1)
        finally:
            os.close(reader)

    def test_29_export_rejects_resolved_input_paths(self):
        self.write_rows(call(1))
        original_log = self.log.read_bytes()
        original_config = self.config.read_bytes()
        for option, source in (("--log", self.log), ("--config", self.config)):
            linked = self.directory / f"linked-{source.name}"
            linked.hardlink_to(source)
            unresolved = self.directory / "missing" / ".." / source.name
            for output in (linked, unresolved):
                with self.subTest(output=output):
                    self.log.write_bytes(original_log)
                    self.config.write_bytes(original_config)
                    result = self.cli("export", "--config", self.config, "--out", output,
                                      exit_code=1)
                    self.assertIn(f"--out must differ from {option}", result.stderr)
                    self.assertEqual(self.log.read_bytes(), original_log)
                    self.assertEqual(self.config.read_bytes(), original_config)

    def test_export_rejects_a_missing_parent_before_parent_traversal(self):
        self.write_rows(call(1))
        report = self.directory / "demo.json"
        previous_report = b"previous report\n"
        unresolved = Path("missing") / ".." / report.name
        alias = self.directory / "demo-link.json"
        alias.symlink_to(unresolved)

        for output in (self.directory / unresolved, alias):
            with self.subTest(output=output):
                report.write_bytes(previous_report)
                result = self.cli("export", "--config", self.config, "--out", output,
                                  exit_code=1)
                self.assertIn("No such file or directory", result.stderr)
                self.assertEqual(report.read_bytes(), previous_report)

    def test_30_alerts_keep_fraction_before_a_spaced_time_zone(self):
        first = call(1, "timeout", ts="2026-11-27T02:00:00.900000000 +00:00")
        older = call(2, ts="2026-11-27T02:00:00.100000000 +00:00")
        next_timeout = call(3, "timeout", ts="2026-11-27T02:00:01.000000000 +00:00")
        try:
            datetime.fromisoformat(first["ts"])
        except ValueError:
            self.skipTest("datetime.fromisoformat does not accept a space before the time zone")

        with self.subTest("sort fractions before the time zone"):
            self.write_rows(first, older, next_timeout)
            result = self.alerts()
            self.assertEqual(result.stderr, "")
            self.assertEqual(event_ids(events_from(result.stdout)), [
                ("timeout_streak", ["r1", "r3"]),
            ])

        with self.subTest("reject an older append within the same microsecond"):
            self.state = self.directory / "incremental.json"
            first["ts"] = "2026-11-27T02:00:00.000000900 +00:00"
            older["ts"] = "2026-11-27T02:00:00.000000100 +00:00"
            self.write_rows(first)
            self.assertEqual(self.alerts().stdout, "")
            previous_state = self.state.read_bytes()
            self.write_rows(older, append=True)
            result = self.alerts(exit_code=1)
            self.assertEqual(result.stdout, "")
            self.assertIn("line 2: timestamp is older", result.stderr)
            self.assertEqual(self.state.read_bytes(), previous_state)
