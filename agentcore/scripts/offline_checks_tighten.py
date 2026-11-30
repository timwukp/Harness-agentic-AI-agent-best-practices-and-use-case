#!/usr/bin/env python3
"""Offline checks for tighten_harness_config.py (fake control plane, no AWS calls).

usage (from agentcore/scripts): python3 offline_checks_tighten.py [path-to-tighten_harness_config.py]
Prints one line per check and exits 1 if any fails.
"""
import contextlib
import copy
import importlib.util
import io
import sys

import pathlib

HERE = pathlib.Path(__file__).resolve().parent
PATH = sys.argv[1] if len(sys.argv) > 1 else str(HERE / "tighten_harness_config.py")
# The QA session's proposal for the UI prompt (harness-skill-safety/proposal/system-prompt-new.json), pinned by hash.
PROPOSAL_SHA256 = "8db676b029bc36c0e7420194b42bd4cc0f754e01407f7eef0dd6b78f2b1fbc00"


def load():
    spec = importlib.util.spec_from_file_location("thc", PATH)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


LIVE_TOOLS = [  # names as on the live UITestAgentHarness
    {"type": "agentcore_browser", "name": "aws_browser_v1", "config": {"agentCoreBrowser": {}}},
    {"type": "agentcore_code_interpreter", "name": "aws_codeinterpreter_v1", "config": {"agentCoreCodeInterpreter": {}}},
]
REPO_TOOLS = [  # names as app/ui-test-agent/deploy_harness.py creates them
    {"type": "agentcore_browser", "name": "browser"},
    {"type": "agentcore_code_interpreter", "name": "code_interpreter"},
]
BUILTINS = ["shell", "read", "retrieve_context", "skills"]


class FakeControl:
    def __init__(self, harnesses, tags=None, model_has_hooks=True):
        self.h = harnesses  # name -> detail
        self.tags = tags or {}
        self.calls = []
        members = {"harnessId": 1, "allowedTools": 1, **({"hooks": 1} if model_has_hooks else {})}
        op = type("Op", (), {"input_shape": type("Shape", (), {"members": members})()})()
        self.meta = type("Meta", (), {"service_model": type("SM", (), {"operation_model": lambda self, n: op})()})()

    def list_harnesses(self, **kw):
        return {"harnesses": [{"harnessName": n, "harnessId": f"{n}-id", "arn": f"arn:x:harness/{n}-id"}
                              for n in self.h]}

    def get_harness(self, harnessId):
        name = harnessId[:-3]
        return {"harness": {**copy.deepcopy(self.h[name]), "status": "READY", "harnessVersion": "8"}}

    def list_tags_for_resource(self, resourceArn):
        return {"tags": dict(self.tags.get(resourceArn.split("/")[-1][:-3], {}))}

    def update_harness(self, **kw):
        self.calls.append(("update_harness", kw))
        name = kw["harnessId"][:-3]
        for k in ("allowedTools", "maxTokens", "maxIterations", "timeoutSeconds", "systemPrompt", "hooks"):
            if k in kw:
                self.h[name][k] = kw[k]

    def tag_resource(self, resourceArn, tags):
        self.calls.append(("tag_resource", tags))
        self.tags.setdefault(resourceArn.split("/")[-1][:-3], {}).update(tags)


class FakeSession:
    def __init__(self, control):
        self.control = control

    def client(self, name):
        if name == "sts":
            return type("S", (), {"get_caller_identity": lambda self: {"Account": "000000000000"}})()
        return self.control


OLD_UI_PROMPT = [{"text": "You are an expert QA tester for web applications. Use the browser to navigate, click, type, and verify UI behavior. Take screenshots as evidence. Report PASS/FAIL for each test case with severity classification (CRITICAL/HIGH/MEDIUM/LOW). Save reports to /mnt/reports/."}]
BUGFIX_PROMPT = [{"text": "You are an expert frontend developer."}]


def live_detail(thc, name, tools, allowed, prompt=None):
    d = thc.DESIRED[name]
    return {"harnessName": name, "tools": tools, "allowedTools": allowed,
            "model": {"bedrockModelConfig": {"modelId": d["sized_for_model"]}},
            "maxTokens": d["maxTokens"], "maxIterations": d["maxIterations"], "timeoutSeconds": d["timeoutSeconds"],
            "systemPrompt": prompt if prompt is not None else (OLD_UI_PROMPT if name == "UITestAgentHarness" else BUGFIX_PROMPT)}


def run_main(thc, control, argv):
    thc.boto3.Session = lambda region_name=None: FakeSession(control)
    sys.argv = ["tighten_harness_config.py", *argv]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        try:
            rc = thc.main()
        except SystemExit as e:
            rc = e.code
    return rc, buf.getvalue()


def world(thc, ui_tools=LIVE_TOOLS, ui_allowed=("*",), ui_prompt=None):
    bf = thc.DESIRED["BugFixAgentHarness"]
    harnesses = {
        "UITestAgentHarness": live_detail(thc, "UITestAgentHarness", copy.deepcopy(ui_tools), list(ui_allowed), ui_prompt),
        "BugFixAgentHarness": live_detail(thc, "BugFixAgentHarness",
                                          [{"type": "agentcore_code_interpreter", "name": "code_interpreter_1"}],
                                          list(bf["allowedTools"])),
    }
    tags = {n: {**thc.DESIRED[n]["tags"], "environment": "dev"} for n in harnesses}
    return FakeControl(harnesses, tags)


def checks():
    thc = load()
    r = []
    ok = lambda name, cond: r.append((name, bool(cond)))
    want_live = BUILTINS + ["@aws_browser_v1", "@aws_codeinterpreter_v1"]
    want_repo = BUILTINS + ["@browser", "@code_interpreter"]
    ui = thc.DESIRED["UITestAgentHarness"]["allowedTools"]

    # TUMS feature-53 holds the UI harness lease for start + harnessTimeoutSeconds (3600, ci-agent/invoke_hold_spec.json)
    # after each invocation starts. A longer harness timeout would let an invocation outlive its lease: raise that spec
    # in TUMS first, then this bound.
    ok("UI DESIRED timeoutSeconds <= 3600 (TUMS invoke_hold_spec.json harnessTimeoutSeconds)",
       isinstance(thc.DESIRED["UITestAgentHarness"]["timeoutSeconds"], int)
       and 0 < thc.DESIRED["UITestAgentHarness"]["timeoutSeconds"] <= 3600)
    ok("UI DESIRED is not '*' and has no web_fetch/subagent/write/edit/todo_write",
       "*" not in ui and not {"web_fetch", "subagent", "write", "edit", "todo_write"} & set(ui))
    ok("resolve: live tool names -> @aws_browser_v1/@aws_codeinterpreter_v1 (the probed list)",
       thc.resolve_allowed_tools(ui, LIVE_TOOLS) == want_live)
    ok("resolve: deploy_harness.py tool names -> @browser/@code_interpreter",
       thc.resolve_allowed_tools(ui, REPO_TOOLS) == want_repo)
    ok("resolve: entries without @{...} pass through unchanged, in order",
       thc.resolve_allowed_tools(["*"], LIVE_TOOLS) == ["*"]
       and thc.resolve_allowed_tools(["code_interpreter"], []) == ["code_interpreter"])
    two = LIVE_TOOLS + [{"type": "agentcore_browser", "name": "browser_2"}]
    ok("resolve: two browser tools -> both selected",
       thc.resolve_allowed_tools(["@{agentcore_browser}"], two) == ["@aws_browser_v1", "@browser_2"])
    for label, tools in (("no code interpreter", LIVE_TOOLS[:1]), ("tools absent", None)):
        try:
            thc.resolve_allowed_tools(ui, tools)
            ok(f"resolve: {label} -> ValueError", False)
        except ValueError:
            ok(f"resolve: {label} -> ValueError", True)

    c = world(thc)
    rc, out = run_main(thc, c, ["--dry-run"])
    ok("main --dry-run, live ['*']: exit 5 (NARROW), no calls, resolved list printed",
       rc == 5 and not c.calls and "NARROW" in out and "@aws_browser_v1" in out)
    c = world(thc)
    rc, out = run_main(thc, c, [])
    ok("main apply without --allow-narrowing: exit 5, update_harness not called",
       rc == 5 and not [x for x in c.calls if x[0] == "update_harness"])
    c = world(thc, ui_prompt=thc.DESIRED["UITestAgentHarness"]["systemPrompt"])
    rc, out = run_main(thc, c, ["--allow-narrowing"])
    ups = [kw for n, kw in c.calls if n == "update_harness"]
    ok("main --allow-narrowing: exit 0, ONE update_harness, allowedTools == resolved live list, nothing else",
       rc == 0 and len(ups) == 1 and ups[0].get("allowedTools") == want_live
       and set(ups[0]) == {"harnessId", "clientToken", "allowedTools"})
    rc2, out2 = run_main(thc, c, ["--allow-narrowing"])
    ok("main re-run after apply: exit 0, no new calls (idempotent)", rc2 == 0 and len(c.calls) == len(ups))
    rc3, _ = run_main(thc, c, ["--dry-run"])
    ok("main --dry-run after apply: exit 0", rc3 == 0)
    c = world(thc, ui_tools=REPO_TOOLS, ui_prompt=thc.DESIRED["UITestAgentHarness"]["systemPrompt"])
    rc, _ = run_main(thc, c, ["--allow-narrowing"])
    ups = [kw for n, kw in c.calls if n == "update_harness"]
    ok("main on a deploy_harness.py-named harness: update carries @browser/@code_interpreter",
       rc == 0 and len(ups) == 1 and ups[0]["allowedTools"] == want_repo)

    # ── systemPrompt (QA session proposal): managed for the UI harness only ──
    import json as _json
    import hashlib as _hashlib
    proposal = [{"text": thc.UI_SYSTEM_PROMPT}]
    ok("the UI prompt is the QA session's proposal, by hash",
       _hashlib.sha256(thc.UI_SYSTEM_PROMPT.encode()).hexdigest() == PROPOSAL_SHA256)
    ok("DESIRED UI systemPrompt is exactly the proposal's text; Bug-Fix has none",
       thc.DESIRED["UITestAgentHarness"]["systemPrompt"] == proposal and "systemPrompt" not in thc.DESIRED["BugFixAgentHarness"])
    ok("the new prompt keeps the old 269 characters as its start",
       thc.UI_SYSTEM_PROMPT.startswith(OLD_UI_PROMPT[0]["text"]) and len(OLD_UI_PROMPT[0]["text"]) == 269)
    c = world(thc, ui_allowed=want_live)  # tools already narrowed; only the prompt drifts
    rc, out = run_main(thc, c, ["--dry-run"])
    ok("dry run with only the prompt drifting: exit 4 (drift, no regression), row shown as length+hash, no calls",
       rc == 4 and not c.calls and "systemPrompt" in out and "<428 chars" in out and "<269 chars" in out)
    c = world(thc, ui_allowed=want_live)
    rc, out = run_main(thc, c, [])
    ups = [kw for n, kw in c.calls if n == "update_harness"]
    ok("apply: ONE update_harness on the UI harness carrying only systemPrompt (= DESIRED), no --allow-narrowing needed",
       rc == 0 and len(ups) == 1 and set(ups[0]) == {"harnessId", "clientToken", "systemPrompt"}
       and ups[0]["harnessId"].startswith("UITest") and ups[0]["systemPrompt"] == proposal)
    n = len(c.calls)
    rc2, _ = run_main(thc, c, [])
    ok("re-run after the prompt apply: exit 0, no new calls", rc2 == 0 and len(c.calls) == n)
    c = world(thc, ui_allowed=want_live)
    c.h["BugFixAgentHarness"]["systemPrompt"] = [{"text": "something else entirely"}]
    run_main(thc, c, [])
    ok("the Bug-Fix harness's prompt is never managed (no update sends it one)",
       not [kw for nm, kw in c.calls if nm == "update_harness" and kw["harnessId"].startswith("BugFix")])
    c = world(thc, ui_tools=LIVE_TOOLS[:1])
    rc, out = run_main(thc, c, ["--allow-narrowing"])
    ok("main, UI harness without a code interpreter: exit 6, no update_harness on it",
       rc == 6 and not [kw for n, kw in c.calls if n == "update_harness" and kw["harnessId"].startswith("UITest")])
    c = world(thc)
    del c.h["BugFixAgentHarness"]
    rc, _ = run_main(thc, c, ["--dry-run"])
    ok("main, a harness missing: exit 1 (unchanged)", rc == 1)

    # poll_until_ready under an injected clock: an update that takes 238 s (the slowest measured on
    # the throwaway copy) must end READY, not exit 3.
    class Clock:
        t = 0.0
    clock = Clock()

    class SlowControl:
        def get_harness(self, harnessId):
            return {"harness": {"status": "READY" if clock.t >= 238 else "UPDATING"}}
    real_time, real_sleep = thc.time.time, thc.time.sleep
    thc.time.time = lambda: clock.t
    thc.time.sleep = lambda s: setattr(clock, "t", clock.t + s)
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                thc.poll_until_ready(SlowControl(), "x")
                slow_rc = 0
            except SystemExit as e:
                slow_rc = e.code
    finally:
        thc.time.time, thc.time.sleep = real_time, real_sleep
    ok("poll_until_ready: a 238 s update ends READY (no exit 3)", slow_rc == 0)
    hook_checks(thc, ok, want_live)
    return r


REAL_SPEC = str(HERE.parent / "hooks" / "qa_tool_guard" / "qa_tool_guard_spec.json")  # on main since #91
REAL_SPEC_SHA256 = "664839ab296df5e20beb56f403a6fab08a68d4ff94f28a3c30bedf2d6db8257b"
ALIAS = "arn:aws:lambda:us-east-1:000000000000:function:qa-tool-guard:live"
OTHER = {"afterInvocation": {"name": "record_invocation", "target": {"sns": {"arn": "arn:aws:sns:us-east-1:000000000000:t"}}}}


def hook_checks(thc, ok, want_live):
    import json, os, tempfile
    import hashlib
    ok("the guard spec in the repo is the pinned one", hashlib.sha256(open(REAL_SPEC, "rb").read()).hexdigest() == REAL_SPEC_SHA256)
    real = json.load(open(REAL_SPEC))
    guard = copy.deepcopy(real["hookConfig"]); guard[0]["beforeToolCall"]["target"]["lambda"]["arn"] = ALIAS
    tmp = tempfile.mkdtemp()
    def spec_file(**over):
        d = {**copy.deepcopy(real), **over}
        path = os.path.join(tmp, f"spec{len(os.listdir(tmp))}.json"); json.dump(d, open(path, "w")); return path
    good = spec_file()
    def hworld(live_hooks=None, has_hooks=True):
        c = world(thc, ui_allowed=want_live, ui_prompt=thc.DESIRED["UITestAgentHarness"]["systemPrompt"])
        c.meta = FakeControl({}, model_has_hooks=has_hooks).meta
        if live_hooks is not None:
            c.h["UITestAgentHarness"]["hooks"] = copy.deepcopy(live_hooks)
        return c
    real_ver = thc.boto3.__version__
    thc.boto3.__version__ = "1.43.120"
    try:
        ups = lambda c: [kw for n, kw in c.calls if n == "update_harness"]
        # default keep: hooks are never sent, whatever is live
        c = hworld([OTHER])
        rc, out = run_main(thc, c, [])
        ok("hooks keep (default): exit 0, no update, `hooks` never sent", rc == 0 and not ups(c) and "hooks" not in out.split("=== UITest")[1])
        c = hworld([OTHER]); c.h["UITestAgentHarness"]["maxIterations"] = 50  # some other drift
        run_main(thc, c, [])
        ok("hooks keep: an update for another field carries no `hooks` key", len(ups(c)) == 1 and "hooks" not in ups(c)[0])
        # on
        c = hworld()
        rc, out = run_main(thc, c, ["--hooks", "on", "--guard-spec", good, "--dry-run"])
        ok("hooks on --dry-run: exit 4, row by name and target type, no ARN or account printed, no calls",
           rc == 4 and not c.calls and "<qa_tool_guard@beforeToolCall->lambda>" in out and "000000000000" not in out and "qa-tool-guard:live" not in out)
        c = hworld()
        rc, out = run_main(thc, c, ["--hooks", "on", "--guard-spec", good])
        ok("hooks on: ONE update on the UI harness, hooks == the spec's hookConfig with the alias ARN filled, nothing else",
           rc == 0 and len(ups(c)) == 1 and ups(c)[0]["harnessId"].startswith("UITest")
           and set(ups(c)[0]) == {"harnessId", "clientToken", "hooks"} and ups(c)[0]["hooks"] == guard)
        n = len(c.calls); rc2, _ = run_main(thc, c, ["--hooks", "on", "--guard-spec", good])
        ok("hooks on, re-run: exit 0, no new calls", rc2 == 0 and len(c.calls) == n)
        ok("hooks on: the Bug-Fix harness (not in deploy.harnesses) never gets hooks",
           not any("hooks" in kw for kw in ups(c) if kw["harnessId"].startswith("BugFix")) and "hooks" not in c.h["BugFixAgentHarness"])
        stale = copy.deepcopy(guard); stale[0]["beforeToolCall"]["target"]["lambda"]["timeoutSeconds"] = 30
        c = hworld([OTHER, stale[0]])
        run_main(thc, c, ["--hooks", "on", "--guard-spec", good])
        ok("hooks on: other live hooks are kept in order; a stale guard is replaced in place",
           len(ups(c)) == 1 and ups(c)[0]["hooks"] == [OTHER, guard[0]])
        c = hworld([OTHER])
        run_main(thc, c, ["--hooks", "on", "--guard-spec", good])
        ok("hooks on: the guard is appended after the live hooks", ups(c) and ups(c)[0]["hooks"] == [OTHER, guard[0]])
        # off
        c = hworld([OTHER, guard[0]])
        rc, out = run_main(thc, c, ["--hooks", "off", "--guard-spec", good])
        ok("hooks off without --allow-narrowing: exit 5 (UNHOOK), no update", rc == 5 and not ups(c) and "UNHOOK" in out)
        c = hworld([OTHER, guard[0]])
        rc, _ = run_main(thc, c, ["--hooks", "off", "--guard-spec", good, "--allow-narrowing"])
        ok("hooks off --allow-narrowing: sends the live list minus the guard, other hooks unchanged",
           rc == 0 and len(ups(c)) == 1 and ups(c)[0]["hooks"] == [OTHER])
        c = hworld([guard[0]])
        rc, out = run_main(thc, c, ["--hooks", "off", "--guard-spec", good, "--allow-narrowing"])
        ok("hooks off when the guard is the last hook: exit 7, no update ([] is never sent by default)",
           rc == 7 and not ups(c) and "--allow-empty-hooks" in out)
        c = hworld([guard[0]])
        rc, _ = run_main(thc, c, ["--hooks", "off", "--guard-spec", good, "--allow-narrowing", "--allow-empty-hooks"])
        ok("hooks off --allow-empty-hooks --allow-narrowing: sends [] (the explicit way to remove the last hook)",
           rc == 0 and len(ups(c)) == 1 and ups(c)[0]["hooks"] == [])
        c = hworld([OTHER])
        rc, _ = run_main(thc, c, ["--hooks", "off", "--guard-spec", good])
        ok("hooks off with no guard live: same, exit 0, no update", rc == 0 and not ups(c))
        # refusals before any write
        for label, argv, setup in (
            ("SDK below 1.43.120", ["--hooks", "on", "--guard-spec", good], lambda: setattr(thc.boto3, "__version__", "1.43.67")),
            ("model without UpdateHarness.hooks", ["--hooks", "on", "--guard-spec", good], None),
            ("guard spec missing", ["--hooks", "on", "--guard-spec", os.path.join(tmp, "none.json")], None),
            ("empty hookConfig", ["--hooks", "on", "--guard-spec", spec_file(hookConfig=[])], None),
            ("arn placeholder left (no alias template)", ["--hooks", "on", "--guard-spec",
              spec_file(deploy={**real["deploy"], "aliasArnTemplate": "<still-a-placeholder>"})], None),
        ):
            c = hworld(has_hooks=(label != "model without UpdateHarness.hooks"))
            if setup: setup()
            rc, out = run_main(thc, c, argv)
            thc.boto3.__version__ = "1.43.120"
            ok(f"hooks refused ({label}): exit 7, no call at all", rc == 7 and not c.calls)
        # the shape validator, case by case
        bad = {
            "two events in one": [{**guard[0], **OTHER}],
            "unknown event": [{"beforeEverything": guard[0]["beforeToolCall"]}],
            "bad name": [{"beforeToolCall": {**guard[0]["beforeToolCall"], "name": "qa tool guard"}}],
            "name too long": [{"beforeToolCall": {**guard[0]["beforeToolCall"], "name": "x" * 65}}],
            "two targets": [{"beforeToolCall": {"name": "g", "target": {"lambda": {"arn": ALIAS}, "sns": {"arn": "arn:aws:sns:x"}}}}],
            "timeout 0": [{"beforeToolCall": {"name": "g", "target": {"lambda": {"arn": ALIAS, "timeoutSeconds": 0}}}}],
            "timeout 901": [{"beforeToolCall": {"name": "g", "target": {"lambda": {"arn": ALIAS, "timeoutSeconds": 901}}}}],
            "failureMode maybe": [{"beforeToolCall": {"name": "g", "target": {"lambda": {"arn": ALIAS, "failureMode": "maybe"}}}}],
            "sns with extra field": [{"afterInvocation": {"name": "s", "target": {"sns": {"arn": "arn:aws:sns:x", "timeoutSeconds": 5}}}}],
            "duplicate names": [guard[0], copy.deepcopy(guard[0])],
            "21 hooks": [{"afterInvocation": {"name": f"h{i}", "target": {"sns": {"arn": "arn:aws:sns:x"}}}} for i in range(21)],
            "placeholder arn": [{"beforeToolCall": {"name": "g", "target": {"lambda": {"arn": "<x>"}}}}],
            "extra field beside name/target": [{"beforeToolCall": {**guard[0]["beforeToolCall"], "x": 1}}],
        }
        caught = []
        for label, hooks in bad.items():
            try:
                thc.validate_hooks(hooks); caught.append((label, False))
            except thc.HookError:
                caught.append((label, True))
        ok(f"validate_hooks refuses all {len(bad)} malformed lists ({', '.join(l for l, c in caught if not c) or 'none missed'})",
           all(c for _, c in caught))
        ok("validate_hooks accepts the 20-hook maximum and the three target kinds",
           thc.validate_hooks([{"afterInvocation": {"name": f"h{i}", "target": {"sns": {"arn": "arn:aws:sns:x"}}}} for i in range(19)] + guard) is not None
           and thc.validate_hooks([OTHER, {"afterToolCall": {"name": "e", "target": {"eventBridge": {"arn": "arn:aws:events:x"}}}}]) is not None)
        hooks, harnesses = thc.guard_hooks(REAL_SPEC, "us-east-1", "000000000000")
        ok("the real guard spec loads verbatim: only the arn placeholder changes; it names the UI harness only",
           hooks == guard and harnesses == ["UITestAgentHarness"] and real["hookConfig"][0]["beforeToolCall"]["target"]["lambda"]["arn"].startswith("<"))
    finally:
        thc.boto3.__version__ = real_ver


if __name__ == "__main__":
    res = checks()
    for name, passed in res:
        print(("PASS " if passed else "FAIL ") + name)
    failed = sum(1 for _, p in res if not p)
    print(f"{len(res) - failed}/{len(res)} passed")
    sys.exit(1 if failed else 0)
