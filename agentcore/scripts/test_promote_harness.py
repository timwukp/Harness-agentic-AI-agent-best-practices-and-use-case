"""Stdlib-only tests for promote_harness.py (run from agentcore/scripts: python3 -m unittest test_promote_harness).
FakeControl is an endpoint state machine. A create or update answers at once (the 200), with the same status
the real API returns; the build finishes only after `build_polls` reads; a configured failure ends in *_FAILED and
keeps the old liveVersion. The rules are in harness_release_spec.json."""
import contextlib
import copy
import io
import sys
import types
import unittest

for name in ("boto3", "botocore", "botocore.exceptions"):
    sys.modules.setdefault(name, types.ModuleType(name))

import promote_harness as ph  # noqa: E402

SPEC = ph.SPEC
HID = "UITestAgentHarness-abc123"


class ApiError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class Clock:
    def __init__(self):
        self.t, self.sleeps = 0.0, 0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s
        self.sleeps += 1


class FakeControl:
    OPS = ("ListHarnesses", "ListHarnessVersions", "GetHarness", "GetHarnessEndpoint", "CreateHarnessEndpoint", "UpdateHarnessEndpoint")

    def __init__(self, versions=None, endpoints=None, build_polls=2, fail_next=None, ops=OPS, skills=None):
        self.versions = versions if versions is not None else {str(v): "READY" for v in range(1, 13)}
        self.skills = skills if skills is not None else {v: [{"s3": {"uri": PINNED}}] for v in self.versions}
        self.endpoints = copy.deepcopy(endpoints or {})
        self.build_polls, self.fail_next, self.calls = build_polls, fail_next, []
        self.pending = {}
        names = list(ops)
        self.meta = types.SimpleNamespace(service_model=types.SimpleNamespace(operation_names=names))

    def get_harness(self, harnessId, harnessVersion=None):
        self.calls.append(("get_harness", harnessVersion))
        return {"harness": {"harnessId": harnessId, "harnessVersion": harnessVersion, "skills": copy.deepcopy(self.skills.get(harnessVersion, []))}}

    def list_harnesses(self, **kw):
        return {"harnesses": [{"harnessName": "UITestAgentHarness", "harnessId": HID}]}

    def list_harness_versions(self, harnessId, nextToken=None, maxResults=None):
        self.calls.append(("versions", nextToken))
        items = sorted(self.versions.items(), key=lambda kv: int(kv[0]))
        start = int(nextToken or 0)
        page = items[start:start + 5]
        out = {"harnessVersions": [{"harnessVersion": v, "status": s} for v, s in page]}
        if start + 5 < len(items):
            out["nextToken"] = str(start + 5)
        return out

    def get_harness_endpoint(self, harnessId, endpointName):
        self.calls.append(("get", endpointName))
        if endpointName not in self.endpoints:
            raise ApiError("ResourceNotFoundException")
        ep = self.endpoints[endpointName]
        if endpointName in self.pending:
            left, target, fail = self.pending[endpointName]
            if left <= 0:
                del self.pending[endpointName]
                if fail:
                    ep["status"] = fail
                    ep["failureReason"] = "snapshot build failed"
                else:
                    ep["status"], ep["liveVersion"] = "READY", target
            else:
                self.pending[endpointName] = (left - 1, target, fail)
        return {"endpoint": copy.deepcopy(ep)}

    def _start(self, name, target, creating):
        fail = self.fail_next
        if fail:
            fail = "CREATE_FAILED" if creating else "UPDATE_FAILED"
            self.fail_next = None
        self.pending[name] = (self.build_polls, target, fail)

    def create_harness_endpoint(self, harnessId, endpointName, targetVersion, description=None, clientToken=None):
        self.calls.append(("create", endpointName, targetVersion, description))
        if endpointName in self.endpoints:
            raise ApiError("ConflictException")
        self.endpoints[endpointName] = {"endpointName": endpointName, "status": "CREATING", "targetVersion": targetVersion,
                                        "description": description}
        self._start(endpointName, targetVersion, True)
        return {"endpoint": copy.deepcopy(self.endpoints[endpointName])}

    def update_harness_endpoint(self, harnessId, endpointName, targetVersion, description=None, clientToken=None):
        self.calls.append(("update", endpointName, targetVersion, description))
        ep = self.endpoints[endpointName]
        ep.update(status="UPDATING", targetVersion=targetVersion, description=description)
        ep.pop("failureReason", None)
        self._start(endpointName, targetVersion, False)
        # The trap: the 200 body. It says nothing about whether the build will succeed.
        return {"endpoint": copy.deepcopy(ep)}

    def writes(self):
        return [c for c in self.calls if c[0] in ("create", "update")]


PINNED = "s3://harness-skills-111122223333-us-east-1/skills/ui-testing/" + "a" * 64 + "/"
GOOD_REPORT = {"overall": "FAIL", "pages_tested": 10, "findings": [{"severity": "LOW"}],
               "harness": {"qualifier": "canary", "harnessVersion": "12"},
               "passes": [{"persona": "viewer", "readonly": "ok", "persona_check": "ok"},
                          {"persona": "admin", "readonly": "ok", "persona_check": "ok"}]}


def verified(uri):
    """Stands in for publish_skill.verify: accepts what it is given and records it."""
    verified.seen.append(uri)
    return uri.rsplit("/", 2)[-2]


verified.seen = []


def ready(version, description=None):
    return {"status": "READY", "liveVersion": version, "targetVersion": version, "description": description}


def run(fn, control, *a, **kw):
    if fn is ph.promote:
        kw.setdefault("canary_report", copy.deepcopy(GOOD_REPORT))
        kw.setdefault("verify_uri", verified)
    clock = Clock()
    with contextlib.redirect_stdout(io.StringIO()) as out:
        r = fn(control, HID, *a, clock=clock, sleep=clock.sleep, **kw)
    return r, out.getvalue(), clock


class SpecTest(unittest.TestCase):
    def test_the_spec_states(self):
        st = SPEC["endpointStates"]
        self.assertEqual(sorted(st["ready"] + st["pending"] + st["failed"]),
                         sorted(["CREATING", "CREATE_FAILED", "UPDATING", "UPDATE_FAILED", "READY", "DELETING", "DELETE_FAILED"]))
        self.assertEqual((SPEC["endpoints"]["canary"], SPEC["endpoints"]["live"]), ("canary", "live"))

    def test_the_description_format_round_trips_and_fits(self):
        d = ph.live_description("12", "11", "x" * 128)
        self.assertLessEqual(len(d), 256)
        self.assertEqual(ph.parse_live(d), ("12", "11"))
        long = ph.live_description("99999", "99998", "y" * 500)  # a longer actor is capped, so it still fits and parses
        self.assertLessEqual(len(long), 256)
        self.assertEqual(ph.parse_live(long), ("99999", "99998"))
        self.assertEqual(ph.parse_live(ph.live_description("3", None, "ci:1")), ("3", None))
        for bad in (None, "", "something else", "live v0; previous none; by x", "live v3; previous v; by x"):
            self.assertIsNone(ph.parse_live(bad), bad)


class CanaryTest(unittest.TestCase):
    def test_a_new_canary_is_created_and_polled_until_it_serves_the_version(self):
        c = FakeControl()
        ep, _, clock = run(ph.canary, c, "12", by="ci:7")
        self.assertEqual(c.writes(), [("create", "canary", "12", "canary v12; by ci:7")])
        self.assertEqual((ep["status"], ep["liveVersion"]), ("READY", "12"))
        self.assertGreaterEqual(len([x for x in c.calls if x[0] == "get"]), 3)  # never the 200: it polled to READY
        self.assertGreater(clock.sleeps, 0)

    def test_an_existing_canary_is_moved(self):
        c = FakeControl(endpoints={"canary": ready("11")})
        run(ph.canary, c, "12", by="ci:7")
        self.assertEqual(c.writes(), [("update", "canary", "12", "canary v12; by ci:7")])

    def test_a_canary_already_serving_the_version_is_left_alone(self):
        c = FakeControl(endpoints={"canary": ready("12")})
        run(ph.canary, c, "12", by="ci:7")
        self.assertEqual(c.writes(), [])

    def test_a_malformed_version_is_refused_before_any_aws_call(self):
        for bad in ("0", "abc", "12 ", "123456", ""):
            c = FakeControl()
            with self.assertRaisesRegex(ph.Refused, "not a harness version", msg=bad):
                run(ph.canary, c, bad, by="ci:7")
            self.assertEqual(c.calls, [], bad)

    def test_refused_before_any_write(self):
        for version, versions in (("13", None), ("0", None), ("abc", None), ("12", {"12": "UPDATING"}), ("12", {"12": "UPDATE_FAILED"})):
            c = FakeControl(versions=versions)
            with self.assertRaises(ph.Refused, msg=version):
                run(ph.canary, c, version, by="ci:7")
            self.assertEqual(c.writes(), [], version)

    def test_a_failed_build_is_a_failed_canary(self):
        c = FakeControl(fail_next=True)
        with self.assertRaisesRegex(ph.EndpointFailed, "CREATE_FAILED.*snapshot build failed"):
            run(ph.canary, c, "12", by="ci:7")

    def test_a_build_that_never_finishes_times_out(self):
        c = FakeControl(build_polls=10**6)
        with self.assertRaisesRegex(ph.EndpointFailed, "timed out"):
            run(ph.canary, c, "12", by="ci:7")

    def test_ready_on_the_old_version_is_not_done(self):
        # READY with liveVersion still 11 (the build hasn't switched): keep polling until it serves 12.
        c = FakeControl(endpoints={"canary": ready("11")})
        orig = c.update_harness_endpoint
        def update_keeps_ready(**kw):
            out = orig(**kw)
            c.endpoints["canary"]["status"] = "READY"  # still READY, still on 11, while the build runs
            return out
        c.update_harness_endpoint = update_keeps_ready
        ep, _, _ = run(ph.canary, c, "12", by="ci:7")
        self.assertEqual(ep["liveVersion"], "12")


class PromoteTest(unittest.TestCase):
    def test_promote_requires_a_ready_canary_on_the_version(self):
        for canary_ep in (None, ready("11"), {"status": "UPDATING", "liveVersion": "12", "targetVersion": "12"},
                          {"status": "UPDATE_FAILED", "liveVersion": "11", "targetVersion": "12"}):
            c = FakeControl(endpoints={"live": ready("11", ph.live_description("11", "10", "x")),
                                       **({"canary": canary_ep} if canary_ep else {})})
            with self.assertRaises(ph.Refused, msg=str(canary_ep)):
                run(ph.promote, c, "12", by="ci:7")
            self.assertEqual(c.writes(), [])

    def test_promote_moves_live_and_records_the_previous_version_on_it(self):
        c = FakeControl(endpoints={"canary": ready("12"), "live": ready("11", ph.live_description("11", "10", "x"))})
        ep, _, _ = run(ph.promote, c, "12", by="ci:7")
        self.assertEqual(c.writes(), [("update", "live", "12", "live v12; previous v11; by ci:7")])
        self.assertEqual((ep["status"], ep["liveVersion"]), ("READY", "12"))

    def test_the_first_promote_creates_live_with_no_previous(self):
        c = FakeControl(endpoints={"canary": ready("12")})
        run(ph.promote, c, "12", by="ci:7")
        self.assertEqual(c.writes(), [("create", "live", "12", "live v12; previous none; by ci:7")])

    def test_promote_to_the_version_live_already_serves_writes_nothing(self):
        c = FakeControl(endpoints={"canary": ready("12"), "live": ready("12", ph.live_description("12", "11", "x"))})
        run(ph.promote, c, "12", by="ci:7")
        self.assertEqual(c.writes(), [])

    def test_a_failed_promote_says_what_live_still_serves(self):
        c = FakeControl(endpoints={"canary": ready("12"), "live": ready("11", ph.live_description("11", "10", "x"))},
                        fail_next=True)
        with self.assertRaisesRegex(ph.EndpointFailed, "UPDATE_FAILED.*live still serves v11"):
            run(ph.promote, c, "12", by="ci:7")

    def test_the_previous_version_comes_from_what_live_serves_not_its_target(self):
        # live was asked for 13 and failed, so it still serves 11: the next promote's previous is 11.
        live = {"status": "UPDATE_FAILED", "liveVersion": "11", "targetVersion": "13", "description": "live v13; previous v11; by x"}
        c = FakeControl(endpoints={"canary": ready("12"), "live": live})
        run(ph.promote, c, "12", by="ci:7")
        self.assertEqual(c.writes()[0][3], "live v12; previous v11; by ci:7")


class CanaryEvidenceTest(unittest.TestCase):
    """Review M1: promote needs a canary QA report that shows the agent configuration works."""
    def control(self):
        return FakeControl(endpoints={"canary": ready("12"), "live": ready("11", ph.live_description("11", "10", "x"))})

    def refused(self, report, why):
        c = self.control()
        with self.assertRaisesRegex(ph.Refused, why):
            run(ph.promote, c, "12", by="ci:7", canary_report=report)
        self.assertEqual(c.writes(), [])

    def test_a_fail_with_app_findings_is_a_valid_canary(self):
        c = self.control()
        run(ph.promote, c, "12", by="ci:7")
        self.assertEqual([w[1] for w in c.writes()], ["live"])

    def test_refusals(self):
        def with_(**kw):
            r = copy.deepcopy(GOOD_REPORT); r.update(kw); return r
        def pass_(i, **kw):
            r = copy.deepcopy(GOOD_REPORT); r["passes"][i].update(kw); return r
        self.refused(with_(overall="UNKNOWN"), "UNKNOWN")
        self.refused(with_(overall=None), "overall")
        self.refused(pass_(0, readonly="violated"), "readonly")
        self.refused(pass_(1, readonly="unobserved"), "readonly")
        self.refused(pass_(1, persona_check="mismatch"), "persona_check")
        self.refused(with_(passes=[]), "no passes")
        self.refused(with_(pages_tested=2), "pages_tested")
        self.refused(with_(pages_tested="10"), "pages_tested")
        self.refused(with_(harness={"qualifier": "DEFAULT", "harnessVersion": "12"}), "canary")
        self.refused(with_(harness={"qualifier": "canary", "harnessVersion": None,
                                    "unreadable": "GetHarnessEndpoint: ResourceNotFoundException"}), "no harnessVersion.*ResourceNotFound")
        self.refused(with_(harness={"qualifier": "canary"}), "no harnessVersion.*not recorded")
        self.refused(with_(harness={"qualifier": "canary", "harnessVersion": "11"}), "tested v11, not v12")
        r = copy.deepcopy(GOOD_REPORT); del r["harness"]
        self.refused(r, "qualifier")
        self.refused([], "not a QA report")

    def test_the_floor_is_the_spec_value(self):
        floor = SPEC["canaryReport"]["minPagesTested"]
        c = self.control()
        r = copy.deepcopy(GOOD_REPORT); r["pages_tested"] = floor
        run(ph.promote, c, "12", by="ci:7", canary_report=r)
        self.assertEqual(len(c.writes()), 1)

    def test_a_report_file_path_is_read(self):
        import json, os, tempfile
        path = os.path.join(tempfile.mkdtemp(), "qa-report.json")
        json.dump(GOOD_REPORT, open(path, "w"))
        c = self.control()
        run(ph.promote, c, "12", by="ci:7", canary_report=path)
        self.assertEqual(len(c.writes()), 1)
        with self.assertRaisesRegex(ph.Refused, "can't read"):
            run(ph.promote, self.control(), "12", by="ci:7", canary_report=path + ".missing")


class PinnedSkillTest(unittest.TestCase):
    """Review M2: promote refuses a version whose skill isn't a verified content-addressed S3 prefix."""
    def refused(self, skills, why, verify_uri=verified):
        c = FakeControl(endpoints={"canary": ready("12")}, skills={"12": skills})
        with self.assertRaisesRegex(ph.Refused, why):
            run(ph.promote, c, "12", by="ci:7", verify_uri=verify_uri)
        self.assertEqual(c.writes(), [])

    def test_the_version_asked_for_is_the_one_read(self):
        c = FakeControl(endpoints={"canary": ready("12")})
        verified.seen = []
        run(ph.promote, c, "12", by="ci:7")
        self.assertIn(("get_harness", "12"), c.calls)
        self.assertEqual(verified.seen, [PINNED])

    def test_refusals(self):
        self.refused([{"git": {"url": "https://github.com/o/r", "path": "skills/ui-testing"}}], "git")
        self.refused([], "no skill")
        self.refused([{"s3": {"uri": "s3://b/skills/ui-testing/latest/"}}], "content-addressed")
        self.refused([{"s3": {"uri": PINNED}}, {"path": {"path": "/x"}}], "path")
        def tampered(uri):
            raise ph.publish_skill.ReadBackError("hashes to something else")
        self.refused([{"s3": {"uri": PINNED}}], "verify", verify_uri=tampered)
        def unreadable(uri):
            raise RuntimeError("AccessDenied")
        self.refused([{"s3": {"uri": PINNED}}], "verify", verify_uri=unreadable)

    def test_the_uri_pattern_matches_what_publish_skill_writes(self):
        import re
        tpl = SPEC["skills"]["uriTemplate"].format(bucket="harness-skills-111122223333-us-east-1", skill="ui-testing", tree="f" * 64)
        self.assertRegex(tpl, SPEC["pinnedSkill"]["uriPattern"])
        self.assertIsNone(re.match(SPEC["pinnedSkill"]["uriPattern"], tpl.replace("f" * 64, "f" * 63)))


class RollbackTest(unittest.TestCase):
    def test_rollback_moves_live_to_the_recorded_previous_version(self):
        c = FakeControl(endpoints={"live": ready("12", ph.live_description("12", "11", "ci:7"))})
        ep, _, _ = run(ph.rollback, c, by="ci:8")
        self.assertEqual(c.writes(), [("update", "live", "11", "live v11; previous v12; by rollback:ci:8")])
        self.assertEqual(ep["liveVersion"], "11")

    def test_rollback_refuses_without_a_recorded_previous_version(self):
        for live in (ready("12", ph.live_description("12", None, "x")), ready("12", "edited by hand"), None):
            c = FakeControl(endpoints={"live": live} if live else {})
            with self.assertRaises(ph.Refused):
                run(ph.rollback, c, by="ci:8")
            self.assertEqual(c.writes(), [])

    def test_rollback_refuses_when_live_does_not_serve_what_its_description_says(self):
        # Someone moved live by hand: the description's "previous" is no longer the version before the live one.
        c = FakeControl(endpoints={"live": ready("9", ph.live_description("12", "11", "x"))})
        with self.assertRaisesRegex(ph.Refused, "serves v9"):
            run(ph.rollback, c, by="ci:8")
        self.assertEqual(c.writes(), [])


class DryRunTest(unittest.TestCase):
    def test_every_command_writes_nothing_in_a_dry_run(self):
        cases = ((ph.canary, ("12",), {}), (ph.promote, ("12",), {"canary": ready("12"), "live": ready("11", ph.live_description("11", None, "x"))}),
                 (ph.rollback, (), {"live": ready("12", ph.live_description("12", "11", "x"))}))
        for fn, args, eps in cases:
            c = FakeControl(endpoints=eps)
            _, out, _ = run(fn, c, *args, by="ci:7", dry_run=True)
            self.assertEqual(c.writes(), [], fn.__name__)
            self.assertIn("dry run", out)


class CliTest(unittest.TestCase):
    def main(self, argv, control, boto3_version="1.43.120"):
        out = io.StringIO()
        argv = list(argv)
        clock = Clock()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = ph.main(argv, control=control, boto3_version=boto3_version, clock=clock, sleep=clock.sleep, verify_uri=verified)
        return rc, out.getvalue()

    def test_exit_codes(self):
        self.assertEqual(self.main(["canary", "--version", "12"], FakeControl())[0], 0)
        self.assertEqual(self.main(["promote", "--version", "12"], FakeControl())[0], 4)  # no ready canary
        rc, out = self.main(["promote", "--version", "12"], FakeControl(endpoints={"canary": ready("12")}))
        self.assertEqual(rc, 4)
        self.assertIn("--canary-report", out)  # a promote without the evidence is refused
        self.assertEqual(self.main(["canary", "--version", "12"], FakeControl(fail_next=True))[0], 3)
        self.assertEqual(self.main(["canary", "--version", "12"], FakeControl(), boto3_version="1.43.67")[0], 2)
        no_ops = FakeControl(ops=("ListHarnesses",))
        rc, out = self.main(["canary", "--version", "12"], no_ops)
        self.assertEqual(rc, 2)
        self.assertEqual(no_ops.writes(), [])
        self.assertEqual(self.main(["canary", "--harness", "NoSuchHarness", "--version", "12"], FakeControl())[0], 1)

    def test_status_reads_only(self):
        c = FakeControl(endpoints={"live": ready("12", ph.live_description("12", "11", "x")), "canary": ready("12")})
        rc, out = self.main(["status"], c)
        self.assertEqual((rc, c.writes()), (0, []))
        self.assertIn("live", out)
        self.assertIn("v12", out)


if __name__ == "__main__":
    unittest.main()
