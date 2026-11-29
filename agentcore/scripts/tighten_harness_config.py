#!/usr/bin/env python3
"""
Keep UITestAgentHarness and BugFixAgentHarness on a known-good tool allow-list,
limits and tags (issue #29, corrected by issue #75).

Managed fields:
  - allowedTools, maxTokens, maxIterations, timeoutSeconds -> update_harness (partial update)
  - systemPrompt (only where DESIRED sets it)              -> update_harness (partial update)
  - hooks, only with --hooks on|off (default keep: never sent) -> update_harness (the list REPLACES the live one)
  - tags                                                    -> tag_resource (UpdateHarness has no tags field)

DESIRED is the configuration the live harnesses were running when they last worked
(UITestAgentHarness v8, BugFixAgentHarness v7, read 2026-11-27), except the UI agent's
allowedTools: "*" is replaced by the six tools a QA run uses (issue #80). The earlier
DESIRED (UI allowedTools ["browser", "code_interpreter"], BugFix maxTokens 32768,
environment=production) would have narrowed the UI agent's tools and cut the Bug-Fix
agent's output budget to a quarter, so this script refuses any change that removes
a tool or lowers a limit unless you pass --allow-narrowing.

allowedTools entries of the form "@{<tool type>}" are resolved per harness to "@<name>"
of each configured tool of that type (a configured tool is selected by its tools[].name,
which differs per deployment).

Payload facts (AGENTS.md §3.2):
  - allowedTools / maxTokens / maxIterations / timeoutSeconds are plain list/integer (no optionalValue wrapper)
  - UpdateHarness has no tags field; TagResource is a separate call
  - clientToken min length is 33 chars; secrets.token_hex(20) gives 40

Requires boto3 >= 1.43.18 (older versions silently lack update_harness / tag_resource).

Usage:
  python tighten_harness_config.py --dry-run                  # print live vs desired; change nothing
  python tighten_harness_config.py                            # apply; environment tag defaults to "dev"
  python tighten_harness_config.py --environment staging      # apply with another environment tag
  python tighten_harness_config.py --allow-narrowing          # also apply changes that remove tools / lower limits
  python tighten_harness_config.py --hooks on --dry-run       # also show the qa_tool_guard hook (needs boto3 >= 1.43.120)
  python tighten_harness_config.py --hooks off --allow-narrowing [--allow-empty-hooks]   # remove the guard hook

Hooks (lifecycle hooks, harness-lifecycle-hooks.html): UpdateHarness's `hooks` REPLACES the whole list, `[]` removes
every hook, and omitting it keeps the live list. So this script:
  - sends `hooks` only with --hooks on|off, and only to the harnesses the guard spec names (deploy.harnesses);
  - builds the list from the LIVE one: `on` replaces or appends the spec's hook(s) by name, `off` removes them by name,
    and every other live hook is kept as it is;
  - never sends [] unless --allow-empty-hooks is passed (that is how the last hook is removed);
  - treats removing a hook as a regression (UNHOOK), applied only with --allow-narrowing.
The hook list is the guard spec's `hookConfig`, verbatim, with the arn placeholder filled from deploy.aliasArnTemplate.

Exit codes:
  0  no drift, or every update applied
  1  a harness was not found
  2  boto3 too old (< 1.43.18)
  3  update_harness or tag_resource failed
  4  dry run: drift found, none of it narrows tools or lowers a limit
  5  a change would remove tools or lower a limit (dry run: reported; apply: refused unless --allow-narrowing)
  6  DESIRED names a tool type ("@{<type>}") that a harness has not configured; nothing applied to it
  7  --hooks refused: the SDK can't send hooks, the guard spec is missing or invalid, or the result would be []
     without --allow-empty-hooks
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import pathlib
import re
import secrets
import sys
import time
from typing import Any

try:
    import boto3
    import botocore
except ImportError:
    print("ERROR: boto3 not installed. Run: pip install --upgrade boto3 botocore", file=sys.stderr)
    sys.exit(2)


MIN_BOTO3 = (1, 43, 18)
MIN_BOTO3_HOOKS = (1, 43, 120)  # UpdateHarness.hooks is absent in 1.43.68 and earlier; present in 1.43.120 (CI's pin)
HOOK_EVENTS = ("beforeInvocation", "afterInvocation", "beforeToolCall", "afterToolCall")
HOOK_TARGETS = ("lambda", "sns", "eventBridge")
HOOK_NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")
MAX_HOOKS = 20
# The qa_tool_guard spec (WS2): `hookConfig` is the hook list, `deploy` names the alias ARN and the harnesses.
GUARD_SPEC = pathlib.Path(__file__).resolve().parent.parent / "hooks" / "qa_tool_guard" / "qa_tool_guard_spec.json"
# update_harness took 223-238 s to reach READY on a copy of UITestAgentHarness (6 updates,
# 2026-11-27). At 120 s the apply reported a timeout (exit 3) while the update was still running.
MAX_POLL_SECONDS = 600
POLL_INTERVAL = 5

CONFIG_FIELDS = ("allowedTools", "maxTokens", "maxIterations", "timeoutSeconds", "systemPrompt")
OPTIONAL_FIELDS = ("systemPrompt",)  # managed only for a harness whose DESIRED entry sets it
LIMIT_FIELDS = ("maxTokens", "maxIterations", "timeoutSeconds")

# Desired config per harness. Tune here, not via CLI (except the environment tag).
#
# UITestAgentHarness allowedTools: a fixed list instead of "*" (issue #80).
#   - "*" means the platform's current recommended built-in set, and that set grows. The same
#     harness version (v8) was offered shell, file_operations, browser, code_interpreter, skills
#     on 2026-10-29/30, and on 2026-11-27 also web_fetch, subagent and todo_write, with
#     file_operations split into read, write and edit.
#   - Tools a QA run calls, from aws/spans (11 sessions, 2026-10-29..11-27): browser 572,
#     shell 60, code_interpreter 23, retrieve_context 6, skills 3, read 3. Kept:
#       shell             reads the login secret (the AWS-managed Code Interpreter has no AWS
#                         credentials; the harness runtime has the execution role)
#       read              returns a saved screenshot as an image the model can look at
#       retrieve_context  reads back a tool result over ~1,500 tokens that the harness moved out
#                         of context (it is not Memory)
#       skills            loads ui-testing/SKILL.md
#       browser, code_interpreter
#   - Dropped (0 calls in the 5 sessions that were offered them): web_fetch, subagent (a child
#     agent that gets shell and web_fetch), write, edit, todo_write.
#   - A plain name matches built-in tools only. A configured tool is selected as
#     "@<its tools[].name>", and that name differs per deployment ("browser" in
#     app/ui-test-agent/deploy_harness.py, "aws_browser_v1" on the live harness). So
#     "@{<tool type>}" below is resolved from the harness's own tools list.
#   - `shell` still reaches the network (network mode PUBLIC), so this list removes the
#     dedicated fetch and delegation tools and stops the set from growing. It does not close
#     exfiltration.
#
# BugFixAgentHarness allowedTools = ["code_interpreter"], unchanged from live. The
# orchestrator (ci-agent/bugfix_agent.py) puts the source in the prompt and reads the diff
# from the reply, so the fix path uses no tool. As AGENTS.md §3.11.3 says, the plain name
# filters the declared tool out: on 2026-11-27 the invoke span's `gen_ai.agent.tools` was
# ["skills"] (the code interpreter is declared as `code_interpreter_1`), and the fix still
# applied. Selecting it takes "@code_interpreter_1" (a `code_interpreter*` glob matches
# nothing, issue #80); that widens the agent's tools and needs its own test.
#
# Limits are sized for the model in `sized_for_model` (both models cap output at 128K tokens;
# AGENTS.md §3.15 has the capacity chain). If the live model differs, the script warns:
# re-size the limits before applying.
# The UI harness's system prompt: the live 269-character text plus one sentence that points the agent at the
# ui-testing skill's Shared-app safety rules (QA session proposal, 2026-11-28; the skill text is on main since #85).
# Managed here, not by a one-off UpdateHarness, so a later run of this script keeps it instead of reverting it.
UI_SYSTEM_PROMPT = (
    "You are an expert QA tester for web applications. "
    "Use the browser to navigate, click, type, and verify UI behavior. "
    "Take screenshots as evidence. "
    "Report PASS/FAIL for each test case with severity classification (CRITICAL/HIGH/MEDIUM/LOW). "
    "Save reports to /mnt/reports/. "
    "Follow the ui-testing skill's Shared-app safety rules on every run: don't save, submit, delete or change a setting unless the caller's prompt explicitly asks."
)

DESIRED = {
    "UITestAgentHarness": {
        "sized_for_model": "global.anthropic.claude-sonnet-5-5",
        "allowedTools": ["shell", "read", "retrieve_context", "skills",
                         "@{agentcore_browser}", "@{agentcore_code_interpreter}"],
        "maxTokens": 65536,
        "maxIterations": 100,
        "timeoutSeconds": 3600,
        "systemPrompt": [{"text": UI_SYSTEM_PROMPT}],
        "tags": {
            "team": "qa-platform",
            "cost-center": "engineering",
            "agent-type": "ui-test",
        },
    },
    "BugFixAgentHarness": {
        "sized_for_model": "global.anthropic.claude-opus-5-5",
        "allowedTools": ["code_interpreter"],
        "maxTokens": 131072,
        "maxIterations": 30,
        "timeoutSeconds": 1800,
        "tags": {
            "team": "qa-platform",
            "cost-center": "engineering",
            "agent-type": "bug-fix",
        },
    },
}


def parse_version(v: str) -> tuple[int, ...]:
    return tuple(int(p) for p in v.split(".")[:3])


def check_boto3_version() -> None:
    cur = parse_version(boto3.__version__)
    if cur < MIN_BOTO3:
        print(
            f"ERROR: boto3 {boto3.__version__} too old; need >= {'.'.join(map(str, MIN_BOTO3))}.\n"
            f"  Upgrade: pip install --upgrade boto3 botocore",
            file=sys.stderr,
        )
        sys.exit(2)


def redact(s: str) -> str:
    s = re.sub(r"\b\d{12}\b", "<ACCOUNT_ID>", s)
    s = re.sub(r"-[a-zA-Z0-9]{10}\b", "-<ID>", s)
    return s


TOOL_TYPE_REF = re.compile(r"^@\{([a-z_]+)\}$")


def resolve_allowed_tools(desired: list[str], tools: list[dict] | None) -> list[str]:
    """Expand each "@{<tool type>}" entry to "@<name>" for every configured tool of that type.

    A plain allowedTools name matches built-in tools only; a configured tool is selected as
    "@<tools[].name>" (harness-tools.html#allowedtools-patterns), and the name is chosen per
    deployment. Raises ValueError when a referenced type is not configured, so a narrowed list
    can never drop the browser silently."""
    out: list[str] = []
    for entry in desired:
        m = TOOL_TYPE_REF.match(entry)
        if not m:
            out.append(entry)
            continue
        names = [t["name"] for t in tools or [] if t.get("type") == m.group(1) and t.get("name")]
        if not names:
            raise ValueError(f"{entry}: the harness has no configured {m.group(1)} tool")
        out += [f"@{n}" for n in names]
    return out


def find_harness(client: Any, name: str) -> dict | None:
    """Return harness summary by name, or None if not found. Follows nextToken."""
    kwargs: dict[str, Any] = {}
    while True:
        page = client.list_harnesses(**kwargs)
        for h in page.get("harnesses", []):
            if h.get("harnessName") == name:
                return h
        token = page.get("nextToken")
        if not token:
            return None
        kwargs["nextToken"] = token


def classify(field: str, live: Any, desired: Any) -> str:
    """same | set | raise | widen | change | LOWER | NARROW. Upper-case verdicts are regressions."""
    if field == "allowedTools":
        cur, want = set(live or []), set(desired)
        if cur == want:
            return "same"
        if not cur:
            return "set"
        if "*" in want:
            return "widen"
        if cur - want:
            # Any entry removed (including "*" replaced by a list) can remove a tool the agent uses.
            return "NARROW"
        return "widen"
    if live is None:
        return "set"
    if desired == live:
        return "same"
    if field in LIMIT_FIELDS:
        return "LOWER" if desired < live else "raise"
    return "change"


def plan_for(detail: dict, desired: dict) -> list[tuple[str, Any, Any, str]]:
    return [(f, detail.get(f), desired[f], classify(f, detail.get(f), desired[f])) for f in CONFIG_FIELDS
            if f in desired or f not in OPTIONAL_FIELDS]


def show(value: Any) -> str:
    """A table cell: long prompt lists as length + hash, hook lists as names (no ARN: it carries the account)."""
    if isinstance(value, list) and value and all(isinstance(h, dict) and len(h) == 1 and next(iter(h)) in HOOK_EVENTS
                                                 for h in value):
        return "<" + ", ".join(f"{hook_name(h)}@{next(iter(h))}->{next(iter(next(iter(h.values()))['target']))}"
                               for h in value) + ">"
    if isinstance(value, list) and value and isinstance(value[0], dict) and "text" in value[0]:
        text = "".join(str(v.get("text", "")) for v in value)
        return f"<{len(text)} chars, sha256 {hashlib.sha256(text.encode()).hexdigest()[:10]}>"
    return "<absent>" if value is None else repr(value)


class HookError(ValueError):
    """A hook list this script will not send."""


def hook_name(h: dict) -> str:
    return next(iter(h.values()))["name"]


def validate_hooks(hooks: Any) -> list:
    """The botocore 1.43.120 shape: a list of at most 20 unions, each with exactly one event key, whose value is
    {name, target}; target holds exactly one of lambda {arn, timeoutSeconds 1-900, failureMode allow|deny} /
    sns {arn} / eventBridge {arn}. Names are unique. Raises HookError, naming the first problem."""
    if not isinstance(hooks, list):
        raise HookError("hooks must be a list")
    if len(hooks) > MAX_HOOKS:
        raise HookError(f"{len(hooks)} hooks; a harness takes at most {MAX_HOOKS}")
    names = []
    for i, h in enumerate(hooks):
        if not isinstance(h, dict) or len(h) != 1 or next(iter(h)) not in HOOK_EVENTS:
            raise HookError(f"hook {i}: exactly one of {', '.join(HOOK_EVENTS)}")
        body = next(iter(h.values()))
        if not isinstance(body, dict) or set(body) != {"name", "target"}:
            raise HookError(f"hook {i}: needs exactly name and target")
        if not isinstance(body["name"], str) or not HOOK_NAME.fullmatch(body["name"]):
            raise HookError(f"hook {i}: name must match [a-zA-Z0-9_-]{{1,64}}")
        t = body["target"]
        if not isinstance(t, dict) or len(t) != 1 or next(iter(t)) not in HOOK_TARGETS:
            raise HookError(f"hook {body['name']}: target is exactly one of {', '.join(HOOK_TARGETS)}")
        kind, tgt = next(iter(t.items()))
        arn = tgt.get("arn") if isinstance(tgt, dict) else None
        if not isinstance(arn, str) or not arn.startswith("arn:") or "<" in arn:
            raise HookError(f"hook {body['name']}: {kind} arn is missing or still a placeholder")
        if kind == "lambda":
            if set(tgt) - {"arn", "timeoutSeconds", "failureMode"}:
                raise HookError(f"hook {body['name']}: unknown lambda target field")
            to = tgt.get("timeoutSeconds", 60)
            if not isinstance(to, int) or isinstance(to, bool) or not 1 <= to <= 900:
                raise HookError(f"hook {body['name']}: timeoutSeconds must be 1-900")
            if tgt.get("failureMode", "deny") not in ("allow", "deny"):
                raise HookError(f"hook {body['name']}: failureMode must be allow or deny")
        elif set(tgt) != {"arn"}:
            raise HookError(f"hook {body['name']}: a {kind} target has only arn")
        names.append(body["name"])
    if len(set(names)) != len(names):
        raise HookError(f"hook names must be unique: {names}")
    return hooks


def guard_hooks(spec_path: pathlib.Path, region: str, account: str) -> tuple[list, list]:
    """(the spec's hookConfig with every lambda arn placeholder filled from deploy.aliasArnTemplate, the harnesses
    it applies to). The list is otherwise verbatim."""
    try:
        spec = json.loads(pathlib.Path(spec_path).read_text(encoding="utf-8"))
        hooks = copy.deepcopy(spec["hookConfig"])
        alias = spec["deploy"]["aliasArnTemplate"].format(region=region, account=account)
        harnesses = list(spec["deploy"]["harnesses"])
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise HookError(f"guard spec {spec_path}: {type(e).__name__}: {e}") from None
    for h in hooks if isinstance(hooks, list) else []:
        tgt = (next(iter(h.values()), {}) if isinstance(h, dict) else {}).get("target", {})
        lam = tgt.get("lambda") if isinstance(tgt, dict) else None
        if isinstance(lam, dict) and str(lam.get("arn", "")).startswith("<"):
            lam["arn"] = alias
    if not hooks:
        raise HookError(f"guard spec {spec_path}: hookConfig is empty")
    return validate_hooks(hooks), harnesses


def hooks_plan(live: Any, guard: list, mode: str) -> tuple[list, str]:
    """(the list to send, verdict). `on`: each guard hook replaces the live hook of the same name in place, or is
    appended; `off`: the guard's names are removed. Every other live hook is kept unchanged, in order."""
    live = list(live or [])
    by_name = {hook_name(g): g for g in guard}
    if mode == "on":
        want = [by_name.get(hook_name(h), h) for h in live]
        want += [g for n, g in by_name.items() if n not in {hook_name(h) for h in live}]
    elif mode == "off":
        want = [h for h in live if hook_name(h) not in by_name]
    else:
        raise ValueError(mode)
    if want == live:
        return want, "same"
    removed = {hook_name(h) for h in live} - {hook_name(h) for h in want}
    return want, ("UNHOOK" if removed else "change")


def tag_plan(current: dict, desired_tags: dict) -> list[tuple[str, Any, Any, str]]:
    rows = []
    for k, v in desired_tags.items():
        cur = current.get(k)
        rows.append((f"tag {k}", cur, v, "same" if cur == v else ("set" if cur is None else "change")))
    return rows


def print_rows(rows: list[tuple[str, Any, Any, str]]) -> None:
    print(f"  {'field':<20} {'live':<24} {'desired':<24} verdict")
    for field, live, want, verdict in rows:
        print(f"  {field:<20} {show(live):<24} {show(want):<24} {verdict}")


def apply_config(client: Any, harness_id: str, rows: list[tuple[str, Any, Any, str]]) -> None:
    payload: dict[str, Any] = {
        "harnessId": harness_id,
        "clientToken": secrets.token_hex(20),  # 40 chars; min validated length is 33
    }
    for field, _, want, verdict in rows:
        if verdict != "same":
            payload[field] = want
    try:
        client.update_harness(**payload)
        print(f"  ✓ update_harness HTTP 200 ({[k for k in payload if k not in ('harnessId', 'clientToken')]})")
    except botocore.exceptions.ClientError as e:
        print(f"ERROR: update_harness failed: {redact(str(e))}", file=sys.stderr)
        sys.exit(3)


def apply_tags(client: Any, arn: str, desired_tags: dict) -> None:
    try:
        client.tag_resource(resourceArn=arn, tags=desired_tags)  # merges; tags not listed here are kept
        print(f"  ✓ tag_resource HTTP 200")
    except botocore.exceptions.ClientError as e:
        print(f"ERROR: tag_resource failed: {redact(str(e))}", file=sys.stderr)
        sys.exit(3)


def poll_until_ready(client: Any, harness_id: str) -> None:
    deadline = time.time() + MAX_POLL_SECONDS
    while time.time() < deadline:
        status = client.get_harness(harnessId=harness_id)["harness"].get("status")
        if status == "READY":
            print(f"  ✓ status=READY")
            return
        if status in ("UPDATE_FAILED", "FAILED", "DELETE_FAILED"):
            print(f"ERROR: harness reached terminal failure: {status}", file=sys.stderr)
            sys.exit(3)
        print(f"  status={status} (waiting {POLL_INTERVAL}s)")
        time.sleep(POLL_INTERVAL)
    print(f"ERROR: timeout waiting for READY", file=sys.stderr)
    sys.exit(3)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--environment", default="dev",
                        help="Value of the `environment` tag on both harnesses (default: dev)")
    parser.add_argument("--dry-run", action="store_true", help="Print live vs desired without mutating")
    parser.add_argument("--allow-narrowing", action="store_true",
                        help="Apply changes that remove tools, lower a limit or remove a hook (refused by default)")
    parser.add_argument("--hooks", choices=("keep", "on", "off"), default="keep",
                        help="keep (default): never send hooks; on: add/replace the guard hook; off: remove it")
    parser.add_argument("--guard-spec", default=str(GUARD_SPEC), help="qa_tool_guard spec (hookConfig, deploy)")
    parser.add_argument("--allow-empty-hooks", action="store_true",
                        help="Allow --hooks off to send [] when the guard is the last hook (removes every hook)")
    args = parser.parse_args()
    if not args.environment.strip():
        parser.error("--environment must not be empty")

    check_boto3_version()
    print(f"boto3 {boto3.__version__} OK")
    print(f"Region:      {args.region}")
    print(f"Account:     <ACCOUNT_ID>")
    print(f"Environment: {args.environment}")
    print(f"Mode:        {'DRY RUN' if args.dry_run else 'APPLY'}\n")

    session = boto3.Session(region_name=args.region)
    account = session.client("sts").get_caller_identity()["Account"]  # validates creds
    control = session.client("bedrock-agentcore-control")

    guard, hooked = None, []
    if args.hooks != "keep":
        members = control.meta.service_model.operation_model("UpdateHarness").input_shape.members
        if parse_version(boto3.__version__) < MIN_BOTO3_HOOKS or "hooks" not in members:
            print(f"ERROR: --hooks needs boto3 >= {'.'.join(map(str, MIN_BOTO3_HOOKS))} with UpdateHarness.hooks "
                  f"(this is {boto3.__version__}; an older SDK cannot send the field)", file=sys.stderr)
            return 7
        try:
            guard, hooked = guard_hooks(pathlib.Path(args.guard_spec), args.region, account)
        except HookError as e:
            print(f"ERROR: --hooks {args.hooks}: {redact(str(e))}", file=sys.stderr)
            return 7
        print(f"Hooks:       {args.hooks} {[hook_name(g) for g in guard]} on {hooked}\n")
    hook_refused = []

    missing, unresolved, any_drift, regressions = [], [], False, []
    for name, desired in DESIRED.items():
        print(f"=== {name} ===")
        harness = find_harness(control, name)
        if not harness:
            print(f"  ✗ not found")
            missing.append(name)
            print()
            continue
        detail = control.get_harness(harnessId=harness["harnessId"])["harness"]
        model = (detail.get("model") or {}).get("bedrockModelConfig", {}).get("modelId")
        print(f"  arn:     {redact(harness['arn'])}")
        print(f"  version: {detail.get('harnessVersion')}   status: {detail.get('status')}")
        print(f"  model:   {model}")
        if model != desired["sized_for_model"]:
            print(f"  ⚠ limits below were sized for {desired['sized_for_model']}; re-size them before applying "
                  f"(AGENTS.md §3.15)")

        try:
            desired = {**desired, "allowedTools": resolve_allowed_tools(desired["allowedTools"], detail.get("tools"))}
        except ValueError as e:
            print(f"  ✗ {e}; nothing checked or applied for this harness")
            unresolved.append(name)
            print()
            continue
        rows = plan_for(detail, desired)
        if guard is not None and name in hooked:
            want, verdict = hooks_plan(detail.get("hooks"), guard, args.hooks)
            if want == [] and verdict != "same" and not args.allow_empty_hooks:
                print(f"  ✗ --hooks off would send [] (that removes every hook); pass --allow-empty-hooks to do that")
                hook_refused.append(name)
                print()
                continue
            rows.append(("hooks", detail.get("hooks"), want, verdict))
        tags = {**desired["tags"], "environment": args.environment}
        current_tags = control.list_tags_for_resource(resourceArn=harness["arn"]).get("tags", {}) or {}
        trows = tag_plan(current_tags, tags)
        print_rows(rows + trows)

        config_drift = any(v != "same" for *_, v in rows)
        tag_drift = any(v != "same" for *_, v in trows)
        bad = [(name, f, v) for f, _, _, v in rows if v in ("LOWER", "NARROW", "UNHOOK")]
        regressions += bad
        any_drift = any_drift or config_drift or tag_drift

        if args.dry_run:
            print()
            continue
        if bad and not args.allow_narrowing:
            print(f"  ✗ refused: {', '.join(f'{f} {v}' for _, f, v in bad)} (pass --allow-narrowing to apply)")
            print()
            continue
        if config_drift:
            apply_config(control, harness["harnessId"], rows)
            poll_until_ready(control, harness["harnessId"])
        if tag_drift:
            apply_tags(control, harness["arn"], tags)
        if not (config_drift or tag_drift):
            print(f"  ✓ no changes needed")
        print()

    print(f"regressions: {len(regressions)}" + (f" ({', '.join(f'{n}.{f} {v}' for n, f, v in regressions)})"
                                                 if regressions else ""))
    if missing:
        print(f"✗ not found: {', '.join(missing)} — nothing was checked for them", file=sys.stderr)
        return 1
    if unresolved:
        print(f"✗ tool type not configured on: {', '.join(unresolved)}", file=sys.stderr)
        return 6
    if hook_refused:
        print(f"✗ hooks refused on: {', '.join(hook_refused)} — nothing was applied to them", file=sys.stderr)
        return 7
    if regressions and (args.dry_run or not args.allow_narrowing):
        return 5
    if args.dry_run:
        if any_drift:
            print("⚠ Dry run: drift found (no tool removed, no limit lowered). Re-run without --dry-run to apply.")
            return 4
        print("✓ Dry run: both harnesses match the desired config.")
        return 0
    print("✓ Done" if any_drift else "✓ No changes needed (idempotent re-run safe)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
