# qa_tool_guard: a `before_tool_call` hook for the QA harnesses

A Lambda that the UI test harness calls before every tool call. It returns `allow` or `deny`. A deny skips the call and
the agent loop continues (harness lifecycle hooks:
<https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-lifecycle-hooks.html>). It enforces, at the tool
boundary, the shared-app safety rules that the prompt (`SAFETY_RULES`) and the ui-testing skill state as guidance:
- no write-type clicks;
- no non-GET requests from a script, shell or code;
- navigation and script requests only to the allowed origins;
- typing only into the sign-in form in the admin pass;
- no tool input that names Secrets Manager or the QA login secret, no typing into a password field, no script that
  names one, and the login handoff URL only inside the exact handoff script (B4, below);
- deny when the context is truncated or the payload is malformed.

The prompt rules stay. Without them the model keeps trying calls the guard denies and burns iterations. The real
control remains the app's server refusing a non-admin's writes. The guard is defense in depth.

## Files

| File | Role |
|---|---|
| `qa_tool_guard_spec.json` | **The one copy of the rules**: control words, patterns, tool and action lists, rule ids and texts, the hook entry, the deploy settings, assumptions, and the consumer rule |
| `qa_tool_guard.py` | The handler. It applies the spec and holds no rule of its own (a test checks this). It returns only `{decision, reason}` with reason `<rule id>: <rule text>`, and logs one line of spec-listed fields. It never logs or echoes tool input |
| `qa_tool_guard_cases.json` | 135 full hook payloads (44 allow, 91 deny) with the expected decision and rule id |
| `qa_tool_guard_stream_cases.json` | 16 InvokeHarness event streams (2 with a real multi-cycle loop shape) with the verdict a consumer must compute (`ok` / `violated` / `unobserved`) |
| `qa_tool_guard_consumer.py` | The reference consumer: it reads the guard's `hookEvent` decisions from a stream |
| `SHA256SUMS` | Pins for the spec and both fixtures. Vendored copies (token-monitoring, ops-console) compare against it |
| `deploy_qa_tool_guard.py` | `plan` / `apply` / `verify` / `rollback` / `remove` for the Lambda, its role, log group, alias `live`, the execution role's invoke grant, and an alarm. It never touches the harness |
| `test_*.py`, `mutate_*.py` | Stdlib tests and mutation checks, below |

## Run the checks (no AWS access needed)

```bash
cd agentcore/hooks/qa_tool_guard
python3 -m unittest test_qa_tool_guard test_qa_tool_guard_consumer test_deploy_qa_tool_guard
python3 mutate_qa_tool_guard.py         # every spec/handler mutant must turn the suite red
python3 mutate_deploy_qa_tool_guard.py  # every deploy-script mutant must turn its tests red
```

## Turn it on and off

**On:**
1. `deploy_qa_tool_guard.py apply --origins <app,api,cognito origins>`, then `verify`.
2. `agentcore/scripts/tighten_harness_config.py --hooks on`. It reads `hookConfig` here verbatim and fills the arn from
   `deploy.aliasArnTemplate`.

**Off:**
1. `tighten_harness_config.py --hooks off --allow-narrowing`, plus `--allow-empty-hooks` when the guard is the only hook.
2. `deploy_qa_tool_guard.py remove`, which is refused while any hook still targets the guard.

**Roll back the guard's code or origins:** `deploy_qa_tool_guard.py rollback`. It moves the alias and needs no
UpdateHarness.

Both scripts need botocore **1.43.120 or later**. Older models lack `UpdateHarness.hooks` and the `hookEvent` stream
event. A consumer on an older SDK sees no decisions, so it reports `unobserved` (red), never `ok`.

## Login handoff (B4)

The QA password no longer passes through the agent. The prompt carries one fixed `evaluate` script with a presigned S3
GET (300 s at most) in it. The script fetches `{email, password}`, fills the sign-in form, and returns only
`{filled, status[, form, field, submitted, cleared]}`, never a value. It submits the form and clears the password field before it returns. The interface is token-monitoring `ci-agent/qa_login_handoff_spec.json` version 3. The spec's
`loginHandoff` copies its template verbatim, and `test_qa_tool_guard` pins the template's sha256 (`156d9d38…`), so the
two repositories cannot drift apart silently.

| Rule | Denies |
|---|---|
| `A01` (allow) | Nothing: it allows the handoff in both passes (the admin pass otherwise has no `evaluate`). The call is the handoff only if `patterns.handoffFetch` finds a URL in the script, the URL matches `patterns.handoffUrl` (https, an S3 host, `handoff/<32 hex>.json`, `X-Amz-Expires` 1–300), and the script with that URL replaced by the placeholder hashes to `templateSha256`. Byte-exact: any edit, even a trailing newline, is not the handoff |
| `S03` | Any tool input (values or keys, any tool, read-only tools included) that names Secrets Manager, `GetSecretValue` or `login-creds` |
| `H01` | Any other tool input carrying a handoff key: a raw fetch, a navigate, curl from the shell (an `amazonaws.com` host, which `S02` allows), code, or the template with a longer expiry, a non-S3 host or an edit |
| `B11` | A browser `type` whose selector names a password field (`password`, `passwd`, `pwd`), in both passes |
| `B12` | An `evaluate` script that names a password field, which covers reading the filled value before submit |

**Deploy order:** a guard with these rules denies today's sign-in, which reads the secret from `shell` and types the
password. Deploy it only after the token-monitoring B4 change, which signs in through the handoff, is live.

## Known limits

- **Pattern matching on model-written input** can't prove a script harmless. It denies the known write paths (clicks
  on write-type controls, non-GET methods, `sendBeacon`, `requestSubmit`, `curl -d`, off-list hosts) and fails closed
  on anything unrecognised.
- **Admin strict mode keys on `sessionId` ending in `-admin`.** That the hook's `sessionId` equals the caller's
  `runtimeSessionId` is unverified until the live check (`agentcore/scripts/VERIFICATION_issue_89.md`, 4b).
- **B4 matching is textual.** A model that builds `secretsmanager` or a handoff key from pieces (concatenation,
  encoding) is not caught here. The control that does not depend on the model is IAM: B4 removes the harness execution
  role's read of `login-creds-*` (verify with `simulate-principal-policy`: implicitDeny), and the presigned URL dies
  after 300 s, with its object deleted after the pass.
- **The guard sees tool inputs, not outputs.** A read such as `get_html` of a filled form returns the value, and no
  `before_tool_call` rule can stop that without denying the read. The B4 live run 46280511072 leaked this way (admin
  pass, 6 hits); v3's clear-before-return closes it at the source.
- **`apply` is both a control word and a JS method.** Before the write-control check a script loses only the method-call
  form `.apply(`, `.call(`, `.bind(` (`patterns.jsMethodCall`); `#apply`, `[aria-label=Apply]` and a bare `apply(` are
  still write-type.
- **Password fields are found by selector or script text.** A `type` with no selector, or a selector that does not name
  the field (`#f2`), is not recognised as a password field. After B4 the agent never has the password to type.
- **Deprecated `file_operations` events** (harnesses created before 2026-11-12) are allowed for `view` only, until
  2026-12-12. A dated test fails from that day to force removing the allowance.
