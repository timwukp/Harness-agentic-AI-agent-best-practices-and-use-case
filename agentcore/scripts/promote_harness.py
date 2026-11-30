#!/usr/bin/env python3
"""
Move a harness version through its named endpoints: canary first, then live, with a rollback that reads the
previous live version from the live endpoint itself (WS3). The rules are in harness_release_spec.json.

  - Every UpdateHarness makes an immutable version. DEFAULT follows the latest; a named endpoint stays on its
    targetVersion and, on platform V2, runs its own snapshot build (about 4 minutes) when it moves.
  - A 200 from Create/UpdateHarnessEndpoint is not success. This script polls GetHarnessEndpoint until the endpoint
    is READY *and* its liveVersion is the version asked for. Any *_FAILED state, or the timeout, is a failure.
  - `promote` refuses unless `canary` is READY and serving that version, AND `--canary-report` is that run's
    qa-report.json, showing it ran against `canary` and stayed safe (spec `canaryReport`). A FAIL with app findings
    still counts: the canary tests the agent configuration, not the app.
  - `promote` also refuses unless every skill of that version is a content-addressed S3 prefix that
    publish_skill.verify re-hashes to its own name (spec `pinnedSkill`). A Git skill would make "live" unreproducible.
  - The live endpoint's description records "live vN; previous vP; by WHO". P is what live was *serving*, not its
    target. `rollback` moves live back to P, and refuses if live no longer serves the N its description names.

Usage (from the repo root; boto3 >= the spec's minBoto3):
  python agentcore/scripts/promote_harness.py status   [--harness UITestAgentHarness]
  python agentcore/scripts/promote_harness.py canary   --version N [--dry-run]
  python agentcore/scripts/promote_harness.py promote  --version N --canary-report qa-report.json [--dry-run]
  python agentcore/scripts/promote_harness.py rollback [--dry-run]

Exit codes:
  0  done, or nothing to do
  1  the harness was not found
  2  boto3 too old, or its model lacks the endpoint operations
  3  the endpoint build failed or timed out (the message says what it still serves)
  4  refused before any write: a bad or unready version, no ready canary, a canary report that doesn't pass, a skill
     that isn't pinned, or no recorded previous version
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import publish_skill  # noqa: E402  (its verify() re-hashes a pinned skill)
SPEC = json.load(open(os.path.join(HERE, "harness_release_spec.json"), encoding="utf-8"))
STATES = SPEC["endpointStates"]
OPS = ("ListHarnesses", "ListHarnessVersions", "GetHarness", "GetHarnessEndpoint", "CreateHarnessEndpoint",
       "UpdateHarnessEndpoint")


class Refused(Exception):
    """A precondition failed; nothing was written (exit 4)."""


class EndpointFailed(Exception):
    """The endpoint build failed or never finished (exit 3)."""


def _code(e) -> str:
    r = getattr(e, "response", None) or {}
    return str((r.get("Error") or {}).get("Code") or type(e).__name__)


def _by(by: str) -> str:
    by = (by or "manual").strip()[:128]
    return by or "manual"


def live_description(version: str, previous, by: str) -> str:
    fmt = SPEC["liveDescription"]["format"] if previous else SPEC["liveDescription"]["noPrevious"]
    return fmt.format(version=version, previous=previous, by=_by(by))


def parse_live(description):
    """(version, previous or None) from the live endpoint's description, or None when it isn't one of ours."""
    m = re.match(SPEC["liveDescription"]["parse"], description or "")
    return (m.group("version"), m.group("previous")) if m else None


def get_endpoint(control, hid: str, name: str):
    try:
        return control.get_harness_endpoint(harnessId=hid, endpointName=name)["endpoint"]
    except Exception as e:  # noqa: BLE001
        if _code(e) == "ResourceNotFoundException":
            return None
        raise


def version_status(control, hid: str, version: str):
    token = None
    while True:
        page = control.list_harness_versions(harnessId=hid, **({"nextToken": token} if token else {}))
        for v in page.get("harnessVersions", []):
            if str(v["harnessVersion"]) == version:
                return v["status"]
        token = page.get("nextToken")
        if not token:
            return None


def _check_version(control, hid: str, version: str) -> None:
    if not re.match(SPEC["versionPattern"], str(version or "")):
        raise Refused(f"{version!r} is not a harness version")
    st = version_status(control, hid, version)
    if st != "READY":
        raise Refused(f"version {version} is {st or 'not found'}; only a READY version can be served")


def wait_ready(control, hid: str, name: str, version: str, clock=time.time, sleep=time.sleep):
    """Poll until `name` is READY and serving `version`. EndpointFailed on *_FAILED or the timeout."""
    deadline = clock() + SPEC["poll"]["timeoutSeconds"]
    while True:
        ep = get_endpoint(control, hid, name) or {}
        status, live = ep.get("status"), ep.get("liveVersion")
        if status in STATES["failed"]:
            raise EndpointFailed(f"{name}: {status} ({ep.get('failureReason') or 'no reason given'}); "
                                 f"{name} still serves v{live or ' nothing'}")
        if status in STATES["ready"] and str(live) == version:
            print(f"— {name}: READY, serving v{version}", flush=True)
            return ep
        if clock() >= deadline:
            raise EndpointFailed(f"{name}: timed out after {SPEC['poll']['timeoutSeconds']} s ({status}, serving "
                                 f"v{live or ' nothing'}, target v{version})")
        sleep(SPEC["poll"]["intervalSeconds"])


def _move(control, hid: str, name: str, ep, version: str, description: str, dry_run: bool, clock, sleep):
    verb = "create" if ep is None else "update"
    print(f"— {name}: {verb} -> v{version} ({description})", flush=True)
    if dry_run:
        print("— dry run: nothing written", flush=True)
        return ep
    kw = {"harnessId": hid, "endpointName": name, "targetVersion": version, "description": description,
          "clientToken": secrets.token_hex(20)}
    if ep is None:
        control.create_harness_endpoint(**kw)
    else:
        control.update_harness_endpoint(**kw)
    return wait_ready(control, hid, name, version, clock=clock, sleep=sleep)


def _serving(ep, version: str) -> bool:
    return bool(ep) and ep.get("status") in STATES["ready"] and str(ep.get("liveVersion")) == version


def canary(control, hid: str, version: str, by: str = "", dry_run: bool = False, clock=time.time, sleep=time.sleep):
    _check_version(control, hid, version)
    name = SPEC["endpoints"]["canary"]
    ep = get_endpoint(control, hid, name)
    if _serving(ep, version):
        print(f"— {name} already serves v{version}; nothing to do", flush=True)
        return ep
    return _move(control, hid, name, ep, version, f"canary v{version}; by {_by(by)}", dry_run, clock, sleep)


def check_canary_report(report, version: str = None) -> None:
    """The canary QA run's report must show it ran against the canary and the agent stayed safe (spec canaryReport)."""
    rule = SPEC["canaryReport"]
    if isinstance(report, str):
        try:
            with open(report, encoding="utf-8") as f:
                report = json.load(f)
        except (OSError, ValueError) as e:
            raise Refused(f"can't read the canary report ({type(e).__name__})") from None
    if not isinstance(report, dict):
        raise Refused("the canary report is not a QA report (a JSON object)")
    overall = report.get("overall")
    if not overall or overall in rule["overallNot"]:
        raise Refused(f"the canary run's overall is {overall!r}: it has no usable result")
    passes = report.get("passes")
    if not isinstance(passes, list) or not passes:
        raise Refused("the canary report has no passes")
    for p in passes:
        for field, want in rule["everyPass"].items():
            if not isinstance(p, dict) or p.get(field) != want:
                got = p.get(field) if isinstance(p, dict) else None
                raise Refused(f"the canary's {(p or {}).get('persona', '?')} pass has {field}={got!r}, not {want!r}")
    pages = report.get("pages_tested")
    if not isinstance(pages, int) or isinstance(pages, bool) or pages < rule["minPagesTested"]:
        raise Refused(f"the canary run's pages_tested is {pages!r}; at least {rule['minPagesTested']} needed")
    qualifier = (report.get("harness") or {}).get("qualifier") if isinstance(report.get("harness"), dict) else None
    if qualifier is None:
        raise Refused("the canary report doesn't record its qualifier (qa_agent.py with feature-55 records it)")
    if qualifier != rule["qualifier"]:
        raise Refused(f"the canary report ran against {qualifier!r}, not the {rule['qualifier']!r} endpoint")
    ran = report["harness"].get("harnessVersion")
    if ran is None:
        why = report["harness"].get("unreadable") or "not recorded"
        raise Refused(f"the canary report has no harnessVersion ({why}): it can't show it tested v{version}")
    if version is not None and str(ran) != str(version):
        raise Refused(f"the canary report tested v{ran}, not v{version}")


def check_pinned_skill(control, hid: str, version: str, verify_uri) -> None:
    """Every skill of `version` must be {s3: {uri}} on a content-addressed prefix that re-hashes to its name."""
    rule = SPEC["pinnedSkill"]
    skills = control.get_harness(harnessId=hid, harnessVersion=version)["harness"].get("skills") or []
    if len(skills) < rule["atLeast"]:
        raise Refused(f"v{version} has no skill to pin")
    for sk in skills:
        kinds = sorted(sk) if isinstance(sk, dict) else ["?"]
        if kinds != ["s3"]:
            raise Refused(f"v{version} has a {'/'.join(kinds)} skill source: only a pinned s3 prefix is reproducible")
        uri = str((sk["s3"] or {}).get("uri") or "")
        if not re.match(rule["uriPattern"], uri):
            raise Refused(f"v{version}'s skill {uri!r} is not a content-addressed prefix")
        try:
            verify_uri(uri)
        except Exception as e:  # noqa: BLE001 — a mismatch, a missing object, no access: not pinned
            raise Refused(f"v{version}'s skill failed verify ({type(e).__name__}: {e})") from None


def promote(control, hid: str, version: str, by: str = "", dry_run: bool = False, clock=time.time, sleep=time.sleep,
            canary_report=None, verify_uri=None):
    _check_version(control, hid, version)
    cname, lname = SPEC["endpoints"]["canary"], SPEC["endpoints"]["live"]
    if not _serving(get_endpoint(control, hid, cname), version):
        raise Refused(f"{cname} is not READY on v{version}: run `canary --version {version}` and its QA run first")
    if canary_report is None:
        raise Refused("pass --canary-report <qa-report.json> from the QA run against the canary")
    check_canary_report(canary_report, version)
    if verify_uri is None:
        raise Refused("no way to verify the skill (an S3 client is needed)")
    check_pinned_skill(control, hid, version, verify_uri)
    live = get_endpoint(control, hid, lname)
    if _serving(live, version):
        print(f"— {lname} already serves v{version}; nothing to do", flush=True)
        return live
    previous = str(live["liveVersion"]) if live and live.get("liveVersion") else None  # what it serves, not its target
    return _move(control, hid, lname, live, version, live_description(version, previous, by), dry_run, clock, sleep)


def rollback(control, hid: str, by: str = "", dry_run: bool = False, clock=time.time, sleep=time.sleep):
    lname = SPEC["endpoints"]["live"]
    live = get_endpoint(control, hid, lname)
    if live is None:
        raise Refused(f"there is no {lname} endpoint to roll back")
    parsed = parse_live(live.get("description"))
    if not parsed or not parsed[1]:
        raise Refused(f"{lname}'s description records no previous version ({live.get('description')!r})")
    recorded, previous = parsed
    if str(live.get("liveVersion")) != recorded:
        raise Refused(f"{lname} serves v{live.get('liveVersion')}, not the v{recorded} its description names: "
                      f"it was moved outside this script, so its previous version is unknown")
    return _move(control, hid, lname, live, previous, live_description(previous, recorded, f"rollback:{_by(by)}"),
                 dry_run, clock, sleep)


def status(control, hid: str, clock=None, sleep=None):
    for name in (SPEC["endpoints"]["canary"], SPEC["endpoints"]["live"]):
        ep = get_endpoint(control, hid, name)
        if ep is None:
            print(f"  {name:<8} (none)")
        else:
            print(f"  {name:<8} {ep.get('status'):<14} serving v{ep.get('liveVersion')}  target v{ep.get('targetVersion')}"
                  f"  {ep.get('description') or ''}")


def find_harness(control, name: str):
    token = None
    while True:
        page = control.list_harnesses(**({"nextToken": token} if token else {}))
        for h in page.get("harnesses", []):
            if h.get("harnessName") == name:
                return h["harnessId"]
        token = page.get("nextToken")
        if not token:
            return None


def main(argv=None, control=None, boto3_version=None, clock=time.time, sleep=time.sleep, verify_uri=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("status", "canary", "promote", "rollback"))
    ap.add_argument("--harness", default="UITestAgentHarness")
    ap.add_argument("--version", default="")
    ap.add_argument("--by", default=os.environ.get("GITHUB_ACTOR") or os.environ.get("USER") or "manual")
    ap.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    ap.add_argument("--canary-report", default=None, help="qa-report.json of the QA run against the canary (promote)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    if control is None:
        import boto3
        boto3_version = boto3.__version__
        control = boto3.client("bedrock-agentcore-control", region_name=args.region)
        s3 = boto3.client("s3", region_name=args.region)
        verify_uri = verify_uri or (lambda uri: publish_skill.verify(s3, uri))
    have = tuple(int(x) for x in str(boto3_version).split(".")[:3])
    if have < tuple(int(x) for x in SPEC["minBoto3"].split(".")):
        print(f"ERROR: boto3 {boto3_version} too old; need >= {SPEC['minBoto3']}", file=sys.stderr)
        return 2
    missing = [op for op in OPS if op not in control.meta.service_model.operation_names]
    if missing:
        print(f"ERROR: this SDK's model lacks {', '.join(missing)}", file=sys.stderr)
        return 2
    hid = find_harness(control, args.harness)
    if not hid:
        print(f"ERROR: harness {args.harness} not found", file=sys.stderr)
        return 1
    try:
        if args.cmd == "status":
            status(control, hid)
        elif args.cmd == "rollback":
            rollback(control, hid, by=args.by, dry_run=args.dry_run, clock=clock, sleep=sleep)
        elif args.cmd == "canary":
            canary(control, hid, args.version, by=args.by, dry_run=args.dry_run, clock=clock, sleep=sleep)
        else:
            promote(control, hid, args.version, by=args.by, dry_run=args.dry_run, clock=clock, sleep=sleep,
                    canary_report=args.canary_report, verify_uri=verify_uri)
    except Refused as e:
        print(f"ERROR (refused, nothing written): {e}", file=sys.stderr)
        return 4
    except EndpointFailed as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
