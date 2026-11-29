"""Tests for deploy_harness.py, deploy.sh and the region defaults of the install path.

Stdlib only, no AWS, no real sleeps:
  - deploy_harness.main() gets a fake client, a fake clock and a fake sleep, so the 900 s wait runs instantly;
  - the CLI runs execute deploy_harness.py as __main__ with a fake boto3 and a fake clock on PYTHONPATH;
  - deploy.sh runs in a temp tree with a fake `agentcore` on PATH that only records how it was called.

Run from this directory:  python3 -B -m unittest test_deploy_harness
"""
from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent.parent
SPEC = json.loads((HERE / "deploy_harness_spec.json").read_text())
EXIT = {name: entry["code"] for name, entry in SPEC["exitCodes"].items()}
STATUS = SPEC["status"]
POLL = SPEC["poll"]
TARGETS_FILE = ROOT / SPEC["targets"]["file"]
REGION_RE = re.compile(SPEC["targets"]["regionPattern"])
REPO_REGION = json.loads(TARGETS_FILE.read_text())[0]["region"]
ROLE = "arn:aws:iam::123456789012:role/UITestAgentHarnessRole"
NAME = "UITestAgentHarness"
HARNESS_ID = "UITestAgentHarness-a1b2c3d4e5"
# Two regions that are not the repo's: one for a targets file, one for a disagreeing environment.
OTHER_REGION, ENV_REGION = "eu-west-1", "us-west-2"


# deploy_harness is imported with boto3 replaced by a module that refuses every use: no test can reach AWS.
def _refuse_aws(*args, **kwargs):
    raise AssertionError("a test reached boto3; tests must inject a client")


_NO_AWS = types.ModuleType("boto3")
_NO_AWS.client = _NO_AWS.Session = _refuse_aws
sys.modules["boto3"] = _NO_AWS
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import deploy_harness as dh  # noqa: E402


# ── Doubles ──────────────────────────────────────────────────────────────────────────────────────
class Clock:
    """Fake monotonic clock; sleep() advances it and records the request."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        assert seconds > 0, f"sleep({seconds})"
        self.sleeps.append(seconds)
        self.now += seconds


class AwsError(Exception):
    def __init__(self, code):
        super().__init__(f"{code}: fake")
        self.response = {"Error": {"Code": code, "Message": "fake"}}


class FakeAws:
    """ListHarnesses / CreateHarness / GetHarness over one harness whose status follows `timeline`
    ((fake-clock second, status), ...). The harness is listed once it exists (exists=True, or after create_harness)
    and `listed_after` seconds have passed since then. `others` unrelated harnesses come first, `page_size` a page."""

    MAX_CALLS = 5000  # a wait that never sleeps would poll forever on a fake clock

    def __init__(self, clock, timeline=((0, "CREATING"),), exists=False, others=0, page_size=None,
                 listed_after=0, raise_on=None, failure_reason="execution role cannot be assumed"):
        self.clock = clock
        self.timeline = sorted(timeline)
        self.born = clock.now if exists else None
        self.others = [{"harnessId": f"Other{i}-a1b2c3d4e5", "harnessName": f"Other{i}", "status": "READY",
                        "arn": f"arn:aws:bedrock-agentcore:us-east-1:123456789012:harness/Other{i}-a1b2c3d4e5"}
                       for i in range(others)]
        self.page_size = page_size
        self.listed_after = listed_after
        self.raise_on = raise_on
        self.failure_reason = failure_reason
        self.calls = []
        self.creates = []

    def _call(self, op, kwargs):
        self.calls.append((op, kwargs))
        if len(self.calls) > self.MAX_CALLS:
            raise RuntimeError(f"more than {self.MAX_CALLS} calls: the wait loop is not sleeping")
        if self.raise_on == op:
            raise AwsError("AccessDeniedException")

    def _summary(self):
        status = [s for t, s in self.timeline if t <= self.clock.now][-1]
        return {"harnessId": HARNESS_ID, "harnessName": NAME, "status": status,
                "arn": f"arn:aws:bedrock-agentcore:us-east-1:123456789012:harness/{HARNESS_ID}"}

    def list_harnesses(self, **kwargs):
        self._call("list_harnesses", kwargs)
        items = list(self.others)
        if self.born is not None and self.clock.now >= self.born + self.listed_after:
            items.append(self._summary())
        if not self.page_size:
            return {"harnesses": items}
        start = int(kwargs.get("nextToken") or 0)
        resp = {"harnesses": items[start:start + self.page_size]}
        if start + self.page_size < len(items):
            resp["nextToken"] = str(start + self.page_size)
        return resp

    def create_harness(self, **kwargs):
        self._call("create_harness", kwargs)
        missing = {"harnessName", "executionRoleArn"} - set(kwargs)  # CreateHarnessRequest.required
        assert not missing, f"create_harness without {missing}"
        self.creates.append(kwargs)
        self.born = self.clock.now
        return {"harness": dict(self._summary(), status="CREATING")}

    def get_harness(self, **kwargs):
        self._call("get_harness", kwargs)
        return {"harness": dict(self._summary(), failureReason=self.failure_reason)}

    def polls(self):
        return sum(1 for op, _ in self.calls if op == "list_harnesses")


def run_main(aws, clock, argv=None):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = dh.main(["--role-arn", ROLE] if argv is None else argv, client=aws, clock=clock, sleep=clock.sleep)
    return code, out.getvalue(), err.getvalue()


@contextlib.contextmanager
def targets_file(content):
    """Point deploy_harness at a temp aws-targets.json (`content` is JSON-serialised unless it is a str)."""
    with tempfile.TemporaryDirectory() as d:
        p = pathlib.Path(d) / "aws-targets.json"
        p.write_text(content if isinstance(content, str) else json.dumps(content))
        saved = dh.TARGETS
        dh.TARGETS = p
        try:
            yield p
        finally:
            dh.TARGETS = saved


def target(region, name="default"):
    return {"name": name, "account": "123456789012", "region": region}


# ── The wait ─────────────────────────────────────────────────────────────────────────────────────
class TestWait(unittest.TestCase):
    def test_ready_exits_0_after_one_create(self):
        clock = Clock()
        aws = FakeAws(clock, [(0, "CREATING"), (30, "READY")])
        code, out, _ = run_main(aws, clock)
        self.assertEqual(code, EXIT["ready"])
        self.assertEqual(len(aws.creates), 1)
        self.assertEqual(aws.creates[0]["harnessName"], NAME)
        self.assertEqual(aws.creates[0]["executionRoleArn"], ROLE)
        self.assertIn(f"✅ Harness READY: {HARNESS_ID}", out)
        self.assertIn(f"harness/{HARNESS_ID}", out)

    def test_ready_at_the_timeout_exits_0(self):
        # The last sleep is cut short so that one poll lands exactly on the deadline.
        clock = Clock()
        aws = FakeAws(clock, [(0, "CREATING"), (POLL["timeoutSeconds"], "READY")])
        self.assertEqual(run_main(aws, clock)[0], EXIT["ready"])
        self.assertEqual(clock.now, POLL["timeoutSeconds"])

    def test_last_sleep_is_cut_to_the_deadline(self):
        # With a timeout that is not a multiple of the interval, the wait still ends exactly on the deadline.
        with mock.patch.dict(dh.POLL, {"timeoutSeconds": 95, "intervalSeconds": 10}):
            clock = Clock()
            self.assertEqual(run_main(FakeAws(clock, [(0, "CREATING")]), clock)[0], EXIT["timeout"])
        self.assertEqual(clock.now, 95)
        self.assertEqual(clock.sleeps[-1], 5)

    def test_ready_after_the_timeout_is_a_timeout(self):
        clock = Clock()
        aws = FakeAws(clock, [(0, "CREATING"), (POLL["timeoutSeconds"] + 1, "READY")])
        self.assertEqual(run_main(aws, clock)[0], EXIT["timeout"])

    def test_create_failed_exits_failed_with_reason(self):
        clock = Clock()
        aws = FakeAws(clock, [(0, "CREATING"), (40, "CREATE_FAILED")])
        code, out, _ = run_main(aws, clock)
        self.assertEqual(code, EXIT["failed"])
        self.assertNotEqual(code, 0)
        self.assertIn("CREATE_FAILED", out)
        self.assertIn("execution role cannot be assumed", out)
        self.assertEqual(len(aws.creates), 1)
        self.assertLess(clock.now, POLL["timeoutSeconds"], "a failed state must end the wait, not the timeout")

    def test_every_failed_status_exits_failed(self):
        for status in STATUS["failed"]:
            with self.subTest(status=status):
                clock = Clock()
                self.assertEqual(run_main(FakeAws(clock, [(0, status)]), clock)[0], EXIT["failed"])

    def test_failure_reason_unavailable_still_exits_failed(self):
        clock = Clock()
        aws = FakeAws(clock, [(0, "CREATE_FAILED")], raise_on="get_harness")
        code, out, _ = run_main(aws, clock)
        self.assertEqual(code, EXIT["failed"])
        self.assertIn("failureReason unavailable: AccessDeniedException", out)

    def test_creating_past_the_timeout_exits_timeout_on_a_fake_clock(self):
        clock = Clock()
        aws = FakeAws(clock, [(0, "CREATING")])
        wall = time.monotonic()
        code, out, _ = run_main(aws, clock)
        self.assertLess(time.monotonic() - wall, 5, "the wait must not sleep for real")
        self.assertEqual(code, EXIT["timeout"])
        self.assertNotEqual(code, 0)
        self.assertEqual(clock.now, POLL["timeoutSeconds"])
        self.assertLessEqual(max(clock.sleeps), POLL["intervalSeconds"])
        polls_while_waiting = -(-POLL["timeoutSeconds"] // POLL["intervalSeconds"]) + 1
        self.assertEqual(aws.polls(), 1 + polls_while_waiting)  # + the existence check before create
        self.assertIn("Re-run the same command", out)

    def test_not_listed_yet_keeps_waiting(self):
        clock = Clock()
        aws = FakeAws(clock, [(0, "CREATING"), (60, "READY")], listed_after=25)
        code, out, _ = run_main(aws, clock)
        self.assertEqual(code, EXIT["ready"])
        self.assertIn("not listed yet", out)

    def test_unknown_status_keeps_waiting_and_never_exits_0_by_itself(self):
        clock = Clock()
        code, out, _ = run_main(FakeAws(clock, [(0, "PROVISIONING"), (50, "READY")]), clock)
        self.assertEqual(code, EXIT["ready"])
        self.assertIn("not in deploy_harness_spec.json", out)
        clock = Clock()
        self.assertEqual(run_main(FakeAws(clock, [(0, "PROVISIONING")]), clock)[0], EXIT["timeout"])

    def test_aws_errors_exit_aws_error(self):
        for op in ("list_harnesses", "create_harness"):
            with self.subTest(op=op):
                clock = Clock()
                code, _, err = run_main(FakeAws(clock, raise_on=op), clock)
                self.assertEqual(code, EXIT["awsError"])
                self.assertIn("AccessDeniedException", err)

    def test_old_function_returns_summary_only_when_ready(self):
        with contextlib.redirect_stdout(io.StringIO()):
            clock = Clock()
            h = dh.deploy_harness("us-east-1", ROLE, client=FakeAws(clock, [(0, "READY")]), clock=clock,
                                  sleep=clock.sleep)
            self.assertEqual(h["status"], "READY")
            clock = Clock()
            self.assertIsNone(dh.deploy_harness("us-east-1", ROLE, client=FakeAws(clock, [(0, "CREATE_FAILED")]),
                                                clock=clock, sleep=clock.sleep))

    def test_real_runs_use_the_real_clock(self):
        self.assertEqual(dh.main.__defaults__[-2:], (time.monotonic, time.sleep))


# ── An existing harness ──────────────────────────────────────────────────────────────────────────
class TestExisting(unittest.TestCase):
    def test_existing_ready_is_reported_not_created(self):
        clock = Clock()
        aws = FakeAws(clock, [(0, "READY")], exists=True)
        code, out, _ = run_main(aws, clock)
        self.assertEqual(code, EXIT["ready"])
        self.assertEqual(aws.creates, [])
        self.assertIn("already exists", out)

    def test_existing_on_the_second_page_is_not_created(self):
        clock = Clock()
        aws = FakeAws(clock, [(0, "READY")], exists=True, others=3, page_size=2)
        self.assertEqual(run_main(aws, clock)[0], EXIT["ready"])
        self.assertEqual(aws.creates, [])
        self.assertIn(("list_harnesses", {"nextToken": "2"}), aws.calls)

    def test_existing_creating_is_waited_on(self):
        clock = Clock()
        aws = FakeAws(clock, [(0, "UPDATING"), (100, "READY")], exists=True)
        self.assertEqual(run_main(aws, clock)[0], EXIT["ready"])
        self.assertEqual(aws.creates, [])

    def test_existing_failed_is_not_recreated(self):
        clock = Clock()
        aws = FakeAws(clock, [(0, "CREATE_FAILED")], exists=True)
        self.assertEqual(run_main(aws, clock)[0], EXIT["failed"])
        self.assertEqual(aws.creates, [])

    def test_rerun_after_a_timeout_waits_without_a_second_create(self):
        clock = Clock()
        aws = FakeAws(clock, [(0, "CREATING"), (POLL["timeoutSeconds"] + 200, "READY")])
        self.assertEqual(run_main(aws, clock)[0], EXIT["timeout"])
        self.assertEqual(run_main(aws, clock)[0], EXIT["ready"])
        self.assertEqual(len(aws.creates), 1)


# ── Inputs ───────────────────────────────────────────────────────────────────────────────────────
class TestInputs(unittest.TestCase):
    def assertRefused(self, argv):
        clock = Clock()
        aws = FakeAws(clock)
        code, _, err = run_main(aws, clock, argv)
        self.assertEqual(code, EXIT["badInput"], err)
        self.assertEqual(aws.calls, [], "refused input must not reach AWS")
        return err

    def test_bad_role_arn_is_refused(self):
        self.assertIn("--role-arn", self.assertRefused(["--role-arn", "UITestAgentHarnessRole"]))

    def test_bad_region_is_refused(self):
        self.assertIn("--region", self.assertRefused(["--role-arn", ROLE, "--region", "mars"]))

    def test_missing_role_arn_is_refused(self):
        self.assertRefused([])

    def test_help_exits_0_and_prints_the_spec_exit_codes(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(dh.main(["--help"], client=FakeAws(Clock())), 0)
        for name, entry in SPEC["exitCodes"].items():
            self.assertRegex(out.getvalue(), rf"\b{entry['code']}\s+{name}\b")

    def test_default_region_is_the_aws_targets_region(self):
        self.assertEqual(dh.target_region(), REPO_REGION)
        self.assertEqual(dh.build_parser().get_default("region"), REPO_REGION)
        with targets_file([target(OTHER_REGION), target(OTHER_REGION, "second")]):
            self.assertEqual(dh.build_parser().get_default("region"), OTHER_REGION)
            clock = Clock()
            code, out, _ = run_main(FakeAws(clock, [(0, "READY")], exists=True), clock)
            self.assertEqual(code, EXIT["ready"])
            self.assertIn(f"Region: {OTHER_REGION}", out)

    def test_explicit_region_is_used(self):
        clock = Clock()
        _, out, _ = run_main(FakeAws(clock, [(0, "READY")], exists=True), clock,
                             ["--role-arn", ROLE, "--region", OTHER_REGION])
        self.assertIn(f"Region: {OTHER_REGION}", out)

    def test_unusable_aws_targets_is_refused(self):
        cases = {
            "not JSON": "{",
            "empty list": [],
            "not a list": {"region": REPO_REGION},
            "two regions": [target(REPO_REGION), target(OTHER_REGION, "second")],
            "no region": [{"name": "default", "account": "123456789012"}],
            "bad region": [target("US-EAST-1")],
        }
        for label, content in cases.items():
            with self.subTest(label), targets_file(content):
                self.assertIn("aws-targets.json", self.assertRefused(["--role-arn", ROLE, "--region", REPO_REGION]))
        with targets_file("[]") as p:
            p.unlink()
            self.assertRefused(["--role-arn", ROLE])


# ── The spec ─────────────────────────────────────────────────────────────────────────────────────
class TestSpec(unittest.TestCase):
    def test_statuses_partition_the_enum(self):
        groups = [[STATUS["ready"]], STATUS["failed"], STATUS["pending"]]
        flat = [s for g in groups for s in g]
        self.assertEqual(len(flat), len(set(flat)), "a status is in two groups")
        self.assertEqual(set(flat), set(STATUS["enum"]))
        self.assertEqual(len(STATUS["enum"]), len(set(STATUS["enum"])))

    def test_poll_timeout_is_at_least_900_seconds(self):
        self.assertGreaterEqual(POLL["timeoutSeconds"], 900)
        self.assertGreater(POLL["intervalSeconds"], 0)
        self.assertLess(POLL["intervalSeconds"], POLL["timeoutSeconds"])

    def test_exit_codes_are_distinct_and_only_ready_is_0(self):
        self.assertEqual(EXIT["ready"], 0)
        others = [c for n, c in EXIT.items() if n != "ready"]
        self.assertEqual(set(EXIT), {"ready", "badInput", "failed", "timeout", "awsError"})
        self.assertNotIn(0, others)
        self.assertEqual(len(others), len(set(others)))

    def test_code_holds_no_copy_of_the_spec_values(self):
        tree = ast.parse((HERE / "deploy_harness.py").read_text())
        consts = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)]
        self.assertEqual([c for c in consts if isinstance(c, str) and c in STATUS["enum"]], [])
        numbers = {POLL["timeoutSeconds"], POLL["intervalSeconds"]} | {c for c in EXIT.values() if c}
        self.assertEqual([c for c in consts if type(c) is int and c in numbers], [])


# ── deploy_harness.py run as a script ────────────────────────────────────────────────────────────
FAKE_BOTO3 = '''"""Fake boto3 for the CLI tests: one harness scripted by env vars; every call is appended to FAKE_AWS_LOG."""
import json, os

_ID = "UITestAgentHarness-a1b2c3d4e5"
_CALLS = [0]


def _log(op, **kw):
    _CALLS[0] += 1
    if _CALLS[0] > 5000:
        raise RuntimeError("more than 5000 calls: the wait loop is not sleeping")
    with open(os.environ["FAKE_AWS_LOG"], "a") as f:
        f.write(json.dumps(dict(kw, op=op)) + "\\n")


class _Client:
    def __init__(self, region):
        self.region = region
        self.exists = os.environ.get("FAKE_EXISTS") == "1"

    def _summary(self):
        return {"harnessId": _ID, "harnessName": "UITestAgentHarness", "status": os.environ["FAKE_STATUS"],
                "arn": "arn:aws:bedrock-agentcore:%s:123456789012:harness/%s" % (self.region, _ID)}

    def list_harnesses(self, **kw):
        _log("list_harnesses")
        return {"harnesses": [self._summary()] if self.exists else []}

    def create_harness(self, **kw):
        _log("create_harness", harnessName=kw.get("harnessName"))
        self.exists = True
        return {"harness": dict(self._summary(), status="CREATING")}

    def get_harness(self, **kw):
        _log("get_harness")
        return {"harness": dict(self._summary(), failureReason="fake failure")}


def client(service, region_name=None, **kw):
    _log("client", service=service, region=region_name)
    return _Client(region_name)
'''

FAKE_CLOCK = '''"""Imported before the script runs: time.sleep advances a fake time.monotonic, so no run waits for real."""
import time

_now = [1000.0]


def _monotonic():
    return _now[0]


def _sleep(seconds):
    _now[0] += seconds


time.monotonic = _monotonic
time.sleep = _sleep
'''

RUN_AS_MAIN = ("import sys, runpy, fake_clock; sys.argv = ['deploy_harness.py'] + sys.argv[1:]; "
               "runpy.run_path('deploy_harness.py', run_name='__main__')")


def harness_tree(d: pathlib.Path, region: str = None) -> pathlib.Path:
    """A minimal repo tree under d: the script under test, its spec, and an aws-targets.json."""
    app = d / "app" / "ui-test-agent"
    app.mkdir(parents=True)
    for f in ("deploy_harness.py", "deploy_harness_spec.json"):
        shutil.copyfile(HERE / f, app / f)
    (d / "agentcore").mkdir()
    if region is None:
        shutil.copyfile(TARGETS_FILE, d / "agentcore" / "aws-targets.json")
    else:
        (d / "agentcore" / "aws-targets.json").write_text(json.dumps([target(region)]))
    return app


class TestCli(unittest.TestCase):
    def run_cli(self, status, exists=False, region=None, argv=()):
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            app = harness_tree(d, region)
            fakes = d / "fakes"
            (fakes / "boto3").mkdir(parents=True)
            (fakes / "boto3" / "__init__.py").write_text(FAKE_BOTO3)
            (fakes / "fake_clock.py").write_text(FAKE_CLOCK)
            log = d / "aws.log"
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONPATH": str(fakes),
                   "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8", "FAKE_AWS_LOG": str(log),
                   "FAKE_STATUS": status, "FAKE_EXISTS": "1" if exists else "0"}
            p = subprocess.run([sys.executable, "-B", "-c", RUN_AS_MAIN, "--role-arn", ROLE, *argv], cwd=app, env=env,
                               capture_output=True, encoding="utf-8", timeout=120)
            calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
            return p, calls

    def test_cli_ready_exits_0(self):
        p, calls = self.run_cli("READY")
        self.assertEqual(p.returncode, EXIT["ready"], p.stdout + p.stderr)
        self.assertEqual([c["op"] for c in calls].count("create_harness"), 1)

    def test_cli_create_failed_exits_nonzero(self):
        p, _ = self.run_cli("CREATE_FAILED")
        self.assertNotEqual(p.returncode, 0, p.stdout)
        self.assertEqual(p.returncode, EXIT["failed"], p.stdout + p.stderr)

    def test_cli_stuck_creating_exits_nonzero(self):
        p, _ = self.run_cli("CREATING")
        self.assertNotEqual(p.returncode, 0, p.stdout)
        self.assertEqual(p.returncode, EXIT["timeout"], p.stdout + p.stderr)

    def test_cli_existing_harness_is_not_created(self):
        p, calls = self.run_cli("READY", exists=True)
        self.assertEqual(p.returncode, EXIT["ready"], p.stdout + p.stderr)
        self.assertNotIn("create_harness", [c["op"] for c in calls])

    def test_cli_default_region_comes_from_aws_targets(self):
        p, calls = self.run_cli("READY", region=OTHER_REGION)
        self.assertEqual(p.returncode, EXIT["ready"], p.stdout + p.stderr)
        self.assertEqual([c["region"] for c in calls if c["op"] == "client"], [OTHER_REGION])

    def test_cli_explicit_region_is_the_client_region(self):
        p, calls = self.run_cli("READY", argv=("--region", ENV_REGION))
        self.assertEqual(p.returncode, EXIT["ready"], p.stdout + p.stderr)
        self.assertEqual([c["region"] for c in calls if c["op"] == "client"], [ENV_REGION])


# ── Region defaults across the install path ──────────────────────────────────────────────────────
SCAN_GLOBS = ("agentcore/scripts/*.py", "app/ui-test-agent/*.py")
# Test and mutation files hold other regions on purpose (fixtures, mutants); they are not install code.
NOT_SCANNED = ("test_*.py", "mutate_*.py")


def scan_files(root: pathlib.Path):
    files = sorted(p for g in SCAN_GLOBS for p in root.glob(g) if not any(p.match(x) for x in NOT_SCANNED))
    if not files:
        raise AssertionError(f"the region scan read 0 files under {root} {SCAN_GLOBS}; a scan of nothing is no pass")
    return files


def _reads_target_region(tree, path):
    """True if this module is deploy_harness.py defining target_region(), or imports it from deploy_harness."""
    for n in ast.walk(tree):
        if path.name == "deploy_harness.py" and isinstance(n, ast.FunctionDef) and n.name == "target_region":
            return True
        if isinstance(n, ast.ImportFrom) and n.module == "deploy_harness" and any(
                a.name == "target_region" for a in n.names):
            return True
    return False


def region_default_problems(root: pathlib.Path, region: str):
    """Every add_argument("--region", ...) under SCAN_GLOBS whose default is not `region`.
    Returns (problems, files read, --region arguments seen); raises if it read no file or saw no --region."""
    files, seen, problems = scan_files(root), 0, []
    for f in files:
        tree = ast.parse(f.read_text(), filename=str(f))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "add_argument"
                    and any(isinstance(a, ast.Constant) and a.value == "--region" for a in node.args)):
                continue
            seen += 1
            where = f"{f.relative_to(root)}:{node.lineno}"
            kw = {k.arg: k.value for k in node.keywords}
            default = kw.get("default")
            if default is None:
                required = kw.get("required")
                if not (isinstance(required, ast.Constant) and required.value is True):
                    problems.append(f"{where}: --region has no default (boto3 would pick one)")
            elif isinstance(default, ast.Constant):
                if default.value != region:
                    problems.append(f"{where}: --region default {default.value!r} != aws-targets.json {region!r}")
            elif not (isinstance(default, ast.Call) and isinstance(default.func, ast.Name)
                      and default.func.id == "target_region" and not default.args and not default.keywords
                      and _reads_target_region(tree, f)):
                problems.append(f"{where}: --region default {ast.unparse(default)} is neither a literal nor "
                                "deploy_harness.target_region()")
    if not seen:
        raise AssertionError(f"the region scan read {len(files)} files and saw 0 --region arguments")
    return problems, len(files), seen


def region_literal_problems(root: pathlib.Path, region: str):
    """Every region-shaped string constant under SCAN_GLOBS that is not `region` (function defaults, constants...)."""
    problems = []
    for f in scan_files(root):
        for node in ast.walk(ast.parse(f.read_text(), filename=str(f))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and REGION_RE.fullmatch(node.value) \
                    and node.value != region:
                problems.append(f"{f.relative_to(root)}:{node.lineno}: {node.value!r} != aws-targets.json {region!r}")
    return problems


class TestRegionScan(unittest.TestCase):
    def test_every_region_default_is_the_aws_targets_region(self):
        problems, files, seen = region_default_problems(ROOT, REPO_REGION)
        self.assertEqual(problems, [], f"read {files} files, {seen} --region arguments")

    def test_every_region_literal_is_the_aws_targets_region(self):
        self.assertEqual(region_literal_problems(ROOT, REPO_REGION), [])

    def test_scan_refuses_zero_files(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(AssertionError, "read 0 files"):
                region_default_problems(pathlib.Path(d), REPO_REGION)
            with self.assertRaisesRegex(AssertionError, "read 0 files"):
                region_literal_problems(pathlib.Path(d), REPO_REGION)

    def test_scan_refuses_zero_region_arguments(self):
        with tempfile.TemporaryDirectory() as d:
            (pathlib.Path(d) / "agentcore" / "scripts").mkdir(parents=True)
            (pathlib.Path(d) / "agentcore" / "scripts" / "x.py").write_text("print('no flags')\n")
            with self.assertRaisesRegex(AssertionError, "0 --region arguments"):
                region_default_problems(pathlib.Path(d), REPO_REGION)

    def test_scan_reports_each_kind_of_disagreement(self):
        with tempfile.TemporaryDirectory() as d:
            scripts = pathlib.Path(d) / "agentcore" / "scripts"
            scripts.mkdir(parents=True)
            (scripts / "x.py").write_text(
                "import argparse, os\n"
                "ap = argparse.ArgumentParser()\n"
                f"ap.add_argument('--region', default={ENV_REGION!r})\n"
                "ap.add_argument('--region', default=os.environ.get('AWS_REGION'))\n"
                "ap.add_argument('--region')\n"
                "ap.add_argument('--region', default=target_region())\n"
                f"ap.add_argument('--region', default={REPO_REGION!r})\n"
                "ap.add_argument('--region', required=True)\n")
            problems, files, seen = region_default_problems(pathlib.Path(d), REPO_REGION)
            self.assertEqual((files, seen), (1, 6))
            self.assertEqual([p.split(":")[1] for p in problems], ["3", "4", "5", "6"])
            self.assertEqual(len(region_literal_problems(pathlib.Path(d), REPO_REGION)), 1)


# ── deploy.sh ────────────────────────────────────────────────────────────────────────────────────
FAKE_AGENTCORE = '#!/bin/sh\nprintf "%s AWS_REGION=%s\\n" "$*" "${AWS_REGION:-}" >> "$FAKE_AGENTCORE_LOG"\n'


class TestDeploySh(unittest.TestCase):
    def run_deploy(self, targets, **env_extra):
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            app = harness_tree(d)
            shutil.copyfile(HERE / "deploy.sh", app / "deploy.sh")
            (d / "agentcore" / "aws-targets.json").write_text(json.dumps(targets))
            (d / "agentcore" / "agentcore.json").write_text("{}")
            (d / "VERSION").write_text("0.0.0-test\n")
            fake_bin = d / "bin"
            fake_bin.mkdir()
            (fake_bin / "agentcore").write_text(FAKE_AGENTCORE)
            (fake_bin / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
            for f in fake_bin.iterdir():
                f.chmod(0o755)
            log = d / "agentcore.log"
            # A clean environment: the caller's own AWS_REGION / AWS_DEFAULT_REGION must not leak in.
            env = dict({"PATH": f"{fake_bin}:/usr/bin:/bin", "HOME": str(d), "FAKE_AGENTCORE_LOG": str(log)},
                       **env_extra)
            p = subprocess.run(["/bin/bash", str(app / "deploy.sh")], cwd=d, env=env, capture_output=True,
                               encoding="utf-8", timeout=60)
            return p, log.read_text().splitlines() if log.exists() else []

    def test_reads_aws_targets_and_names_no_region_itself(self):
        text = (HERE / "deploy.sh").read_text()
        self.assertIn("aws-targets.json", text)
        self.assertNotIn(ENV_REGION, text)
        in_text = re.compile(r"\b" + REGION_RE.pattern.lstrip("^").rstrip("$") + r"\b")
        self.assertEqual([m.group(0) for m in in_text.finditer(text)], [])

    def test_region_comes_from_aws_targets(self):
        p, calls = self.run_deploy([target(OTHER_REGION)])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(f"Region: {OTHER_REGION}", p.stdout)
        self.assertEqual(calls, [f"deploy AWS_REGION={OTHER_REGION}"])

    def test_agreeing_aws_region_proceeds(self):
        p, calls = self.run_deploy([target(OTHER_REGION)], AWS_REGION=OTHER_REGION, AWS_DEFAULT_REGION=OTHER_REGION)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(calls, [f"deploy AWS_REGION={OTHER_REGION}"])

    def test_disagreeing_region_env_is_refused_before_the_cli_runs(self):
        for var in ("AWS_REGION", "AWS_DEFAULT_REGION"):
            with self.subTest(var=var):
                p, calls = self.run_deploy([target(OTHER_REGION)], **{var: ENV_REGION})
                self.assertNotEqual(p.returncode, 0)
                self.assertEqual(calls, [], "agentcore must not run")
                self.assertIn(f"{var}={ENV_REGION}", p.stderr)
                self.assertIn(OTHER_REGION, p.stderr)
                self.assertNotIn("Region:", p.stdout, "no banner for a deploy that is refused")

    def test_unusable_aws_targets_is_refused_before_the_cli_runs(self):
        for label, targets in {"two regions": [target(OTHER_REGION), target(REPO_REGION, "second")],
                               "empty": [], "bad region": [target("nowhere")]}.items():
            with self.subTest(label):
                p, calls = self.run_deploy(targets)
                self.assertNotEqual(p.returncode, 0)
                self.assertEqual(calls, [])
                self.assertIn("aws-targets.json", p.stderr)


if __name__ == "__main__":
    unittest.main()
