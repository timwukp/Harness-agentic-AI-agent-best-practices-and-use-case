import pathlib, subprocess, sys, os, tempfile
HERE = pathlib.Path(__file__).resolve().parent
src = (HERE / "tighten_harness_config.py").read_text()
M = [
 ("plan_for: no optional filter", "            if f in desired or f not in OPTIONAL_FIELDS]", "            ]"),
 ("plan_for: never manage optional", "            if f in desired or f not in OPTIONAL_FIELDS]", "            if f in desired and f not in OPTIONAL_FIELDS]"),
 ("plan_for: or->in OPTIONAL", "            if f in desired or f not in OPTIONAL_FIELDS]", "            if f in desired or f in OPTIONAL_FIELDS]"),
 ("OPTIONAL_FIELDS empty", 'OPTIONAL_FIELDS = ("systemPrompt",)', "OPTIONAL_FIELDS = ()"),
 ("CONFIG_FIELDS without systemPrompt", '"timeoutSeconds", "systemPrompt")', '"timeoutSeconds")'),
 ("DESIRED UI prompt removed", '        "systemPrompt": [{"text": UI_SYSTEM_PROMPT}],\n', ""),
 ("prompt: last sentence dropped", '    "Follow the ui-testing skill\'s Shared-app safety rules on every run: don\'t save, submit, delete or change a setting unless the caller\'s prompt explicitly asks."\n', ""),
 ("prompt: old text altered", '"Save reports to /mnt/reports/. "', '"Save reports to /mnt/reports. "'),
 ("show: plain repr", '    if isinstance(value, list) and value and isinstance(value[0], dict) and "text" in value[0]:', "    if False:"),
 ("show: length off by one", 'return f"<{len(text)} chars', 'return f"<{len(text) + 1} chars'),
 ("print_rows: live not via show", "{show(live):<24}", "{live!r:<24}"),
 ("hooks: keep sends hooks", 'parser.add_argument("--hooks", choices=("keep", "on", "off"), default="keep",', 'parser.add_argument("--hooks", choices=("keep", "on", "off"), default="on",'),
 ("hooks: no SDK version gate", "        if parse_version(boto3.__version__) < MIN_BOTO3_HOOKS or \"hooks\" not in members:", "        if \"hooks\" not in members:"),
 ("hooks: no model feature check", "        if parse_version(boto3.__version__) < MIN_BOTO3_HOOKS or \"hooks\" not in members:", "        if parse_version(boto3.__version__) < MIN_BOTO3_HOOKS:"),
 ("hooks: min version lowered", "MIN_BOTO3_HOOKS = (1, 43, 120)", "MIN_BOTO3_HOOKS = (1, 43, 18)"),
 ("hooks: empty allowed by default", "            if want == [] and verdict != \"same\" and not args.allow_empty_hooks:", "            if False:"),
 ("hooks: UNHOOK not a regression", 'if v in ("LOWER", "NARROW", "UNHOOK")]', 'if v in ("LOWER", "NARROW")]'),
 ("hooks: on drops other live hooks", "        want = [by_name.get(hook_name(h), h) for h in live]", "        want = []"),
 ("hooks: on keeps the stale guard", "        want = [by_name.get(hook_name(h), h) for h in live]", "        want = list(live)"),
 ("hooks: on prepends", "        want += [g for n, g in by_name.items() if n not in {hook_name(h) for h in live}]", "        want = [g for n, g in by_name.items() if n not in {hook_name(h) for h in live}] + want"),
 ("hooks: off removes everything", "        want = [h for h in live if hook_name(h) not in by_name]", "        want = []"),
 ("hooks: removal is just a change", '    return want, ("UNHOOK" if removed else "change")', '    return want, "change"'),
 ("hooks: arn placeholder not filled", '            lam["arn"] = alias', '            pass'),
 ("hooks: all harnesses hooked", "        if guard is not None and name in hooked:", "        if guard is not None:"),
 ("hooks: show prints the arn", 'return "<" + ", ".join(f"{hook_name(h)}@{next(iter(h))}->{next(iter(next(iter(h.values()))[\'target\']))}"', 'return "<" + ", ".join(f"{hook_name(h)}@{next(iter(h))}->{next(iter(h.values()))[\'target\']}"'),
 ("validate: no length cap", "    if len(hooks) > MAX_HOOKS:", "    if False:"),
 ("validate: one-event check off", "        if not isinstance(h, dict) or len(h) != 1 or next(iter(h)) not in HOOK_EVENTS:", "        if not isinstance(h, dict):"),
 ("validate: name pattern off", '        if not isinstance(body["name"], str) or not HOOK_NAME.fullmatch(body["name"]):', '        if not isinstance(body["name"], str):'),
 ("validate: one-target check off", "        if not isinstance(t, dict) or len(t) != 1 or next(iter(t)) not in HOOK_TARGETS:", "        if not isinstance(t, dict):"),
 ("validate: placeholder arn ok", '        if not isinstance(arn, str) or not arn.startswith("arn:") or "<" in arn:', '        if not isinstance(arn, str):'),
 ("validate: timeout range off", "            if not isinstance(to, int) or isinstance(to, bool) or not 1 <= to <= 900:", "            if not isinstance(to, int):"),
 ("validate: failureMode off", '            if tgt.get("failureMode", "deny") not in ("allow", "deny"):', '            if False:'),
 ("validate: duplicates ok", "    if len(set(names)) != len(names):", "    if False:"),
 ("validate: sns extra ok", '        elif set(tgt) != {"arn"}:', '        elif False:'),
 ("validate: extra body field ok", '        if not isinstance(body, dict) or set(body) != {"name", "target"}:', '        if not isinstance(body, dict):'),
 ("UI timeout above the TUMS hold", '        "timeoutSeconds": 3600,', '        "timeoutSeconds": 7200,'),
 ("apply: send same rows too", '        if verdict != "same":\n            payload[field] = want', "        payload[field] = want"),
]
MUT = pathlib.Path(tempfile.mkdtemp()) / "tighten_harness_config.py"
survived = 0
for name, a, b in M:
    assert src.count(a) == 1, name
    MUT.write_text(src.replace(a, b))
    r = subprocess.run([sys.executable, "-I", str(HERE / "offline_checks_tighten.py"), str(MUT)], capture_output=True, text=True)
    killed = r.returncode != 0
    survived += not killed
    fails = [l for l in r.stdout.splitlines() if l.startswith("FAIL")]
    why = fails[0][:90] if fails else (r.stderr.strip().splitlines() or ["?"])[-1][:90]
    print(f"{'killed  ' if killed else 'SURVIVED'} {name:<36} {why}")
print(f"{len(M) - survived}/{len(M)} killed")
sys.exit(1 if survived else 0)
