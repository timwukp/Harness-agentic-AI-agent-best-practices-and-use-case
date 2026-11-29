#!/usr/bin/env python3
"""
Deploy UI Test Agent as AgentCore Harness (declarative mode).

This creates a Harness resource — no agent code needed.
The Harness manages orchestration, model, tools, and memory automatically.

Usage:
    python deploy_harness.py --role-arn <EXECUTION_ROLE_ARN> [--region <REGION>]

--region defaults to the region in agentcore/aws-targets.json, the file the `agentcore deploy` stacks are built from.

What it does:
  - If a harness named UITestAgentHarness already exists, it does not create a second one. It reports that
    harness's status and waits on it the same way (its configuration is not changed).
  - Otherwise it calls CreateHarness.
  - Then it polls ListHarnesses until the harness reaches a final status or the timeout passes.

The statuses, poll interval, timeout, refused inputs and exit codes all come from deploy_harness_spec.json, and
`--help` prints the exit codes. Exit 0 means READY and nothing else.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent
SPEC = json.loads((HERE / "deploy_harness_spec.json").read_text())
STATUS = SPEC["status"]
POLL = SPEC["poll"]
EXIT = {name: entry["code"] for name, entry in SPEC["exitCodes"].items()}
TARGETS = REPO_ROOT / SPEC["targets"]["file"]
REGION_RE = re.compile(SPEC["targets"]["regionPattern"])
ROLE_ARN_RE = re.compile(SPEC["roleArnPattern"])

HARNESS_NAME = "UITestAgentHarness"

SYSTEM_PROMPT = """You are an expert QA tester for web applications.

Your job:
1. Navigate to target URLs using the browser
2. Interact with UI elements as a human would (click, type, scroll, hover)
3. Take screenshots before and after significant actions
4. Compare actual vs expected behavior
5. Report PASS/FAIL with evidence for each test case

Rules:
- Always take screenshots as evidence
- Classify severity: CRITICAL, HIGH, MEDIUM, LOW
- If blocked by a previous failure, mark as BLOCKED and continue
- Never navigate outside the target domain
- Never submit real PII or payment data"""


class BadInput(Exception):
    """Refused input. main() exits with EXIT["badInput"] before any AWS call."""


def target_region(path=None) -> str:
    """The one region every target in agentcore/aws-targets.json names."""
    path = pathlib.Path(path) if path is not None else TARGETS
    try:
        targets = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise BadInput(f"cannot read {path}: {e}") from None
    if not isinstance(targets, list) or not targets:
        raise BadInput(f"{path} must be a non-empty list of deployment targets")
    regions = sorted({str(t.get("region")) if isinstance(t, dict) else "<not an object>" for t in targets})
    if len(regions) != 1:
        raise BadInput(f"{path} names {len(regions)} regions {regions}; the default region must be exactly one")
    if not REGION_RE.fullmatch(regions[0]):
        raise BadInput(f"{path}: region {regions[0]!r} does not match {REGION_RE.pattern}")
    return regions[0]


def error_code(e: Exception) -> str:
    response = getattr(e, "response", None)
    return response.get("Error", {}).get("Code", "") if isinstance(response, dict) else ""


def find_harness(client, name: str):
    """The ListHarnesses summary named `name`, reading every page; None if there is none."""
    kwargs = {}
    while True:
        resp = client.list_harnesses(**kwargs)
        for h in resp.get("harnesses", []):
            if h.get("harnessName") == name:
                return h
        token = resp.get("nextToken")
        if not token:
            return None
        kwargs = {"nextToken": token}


def failure_reason(client, harness_id: str) -> str:
    """Best effort: GetHarness's failureReason. The wait itself needs only ListHarnesses."""
    try:
        return client.get_harness(harnessId=harness_id)["harness"].get("failureReason") or "(no failureReason given)"
    except Exception as e:  # noqa: BLE001 - the status already decided the exit code
        return f"(failureReason unavailable: {error_code(e) or type(e).__name__})"


def wait_for_final(client, name: str, clock, sleep):
    """Poll until `name` is in a final status or the spec's timeout passes. Returns (exit code, summary or None)."""
    start = clock()
    deadline = start + POLL["timeoutSeconds"]
    last = object()
    while True:
        h = find_harness(client, name)
        status = h["status"] if h else None
        if status != last:
            unknown = status is not None and status not in STATUS["enum"]
            note = "  ⚠️ not in deploy_harness_spec.json; still waiting" if unknown else ""
            print(f"   Status: {status or 'not listed yet'}...{note}")
            last = status
        if status == STATUS["ready"]:
            print(f"✅ Harness READY: {h['harnessId']}")
            print(f"   ARN: {h['arn']}")
            return EXIT["ready"], h
        if status in STATUS["failed"]:
            print(f"❌ Harness {name} is {status}: {failure_reason(client, h['harnessId'])}")
            return EXIT["failed"], h
        now = clock()
        if now >= deadline:
            print(f"⚠️ Timeout waiting for READY: {name} is still {status or 'not listed'} after "
                  f"{now - start:.0f} s (limit {POLL['timeoutSeconds']} s).")
            print("   Re-run the same command to keep waiting; it will not create a second harness.")
            return EXIT["timeout"], h
        sleep(min(POLL["intervalSeconds"], deadline - now))


def deploy(client, role_arn: str, clock, sleep):
    """Create UITestAgentHarness unless it exists, then wait for a final status. Returns (exit code, summary)."""
    existing = find_harness(client, HARNESS_NAME)
    if existing is None:
        print("Creating Harness...")
        client.create_harness(
            harnessName=HARNESS_NAME,
            executionRoleArn=role_arn,
            systemPrompt=[{"text": SYSTEM_PROMPT}],
            tools=[
                {"type": "agentcore_browser", "name": "browser"},
                {"type": "agentcore_code_interpreter", "name": "code_interpreter"},
            ],
            maxIterations=100,
            timeoutSeconds=1800,
        )
    else:
        print(f"Harness {HARNESS_NAME} already exists ({existing['harnessId']}, {existing['status']}); "
              "not creating a second one and not changing its configuration.")
    return wait_for_final(client, HARNESS_NAME, clock, sleep)


def deploy_harness(region: str, role_arn: str, client=None, clock=time.monotonic, sleep=time.sleep):
    """Kept for callers of the old function: the READY harness summary, or None for any other outcome."""
    if client is None:
        import boto3
        client = boto3.client("bedrock-agentcore-control", region_name=region)
    code, h = deploy(client, role_arn, clock, sleep)
    return h if code == EXIT["ready"] else None


def build_parser() -> argparse.ArgumentParser:
    width = max(len(n) for n in SPEC["exitCodes"])
    codes = "\n".join(f"  {e['code']}  {n:<{width}}  {e['when']}" for n, e in SPEC["exitCodes"].items())
    ap = argparse.ArgumentParser(
        description="Deploy UI Test Agent as Harness",
        epilog=f"exit codes (deploy_harness_spec.json):\n{codes}",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--region", default=target_region(),
                    help="AWS region (default: the region in agentcore/aws-targets.json, %(default)s)")
    ap.add_argument("--role-arn", required=True, help="IAM execution role ARN")
    return ap


def main(argv=None, client=None, clock=time.monotonic, sleep=time.sleep) -> int:
    try:
        ap = build_parser()
    except BadInput as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return EXIT["badInput"]
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:  # argparse: --help exits 0, a usage error exits non-zero
        return 0 if e.code in (0, None) else EXIT["badInput"]
    if not REGION_RE.fullmatch(args.region):
        print(f"ERROR: --region {args.region!r} does not match {REGION_RE.pattern}", file=sys.stderr)
        return EXIT["badInput"]
    if not ROLE_ARN_RE.fullmatch(args.role_arn):
        print(f"ERROR: --role-arn {args.role_arn!r} is not an IAM role ARN ({ROLE_ARN_RE.pattern})", file=sys.stderr)
        return EXIT["badInput"]
    print(f"Region: {args.region}")
    try:
        if client is None:
            import boto3
            client = boto3.client("bedrock-agentcore-control", region_name=args.region)
        code, _ = deploy(client, args.role_arn, clock, sleep)
        return code
    except Exception as e:  # noqa: BLE001 - any AWS/SDK failure gets one exit code and a one-line reason
        print(f"ERROR: AWS call failed: {error_code(e) or type(e).__name__}: {e}", file=sys.stderr)
        return EXIT["awsError"]


if __name__ == "__main__":
    sys.exit(main())
