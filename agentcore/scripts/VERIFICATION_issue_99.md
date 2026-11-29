# Verification: `tighten_harness_config.py` manages the UI harness system prompt, and hooks behind a flag

Date: 2026-11-28; re-checked 2026-11-29. Base: Harness main `eb6f13d` (re-based from `c839d7c`: main's 6 commits since touch none of this change's files, and the script is the same blob on both). Not applied.

## The change
- `systemPrompt` is a managed field, but only for a harness whose DESIRED entry sets it (`OPTIONAL_FIELDS`). The
  UI harness sets it; the Bug-Fix harness doesn't, so its prompt is never read into the plan or sent.
- `UI_SYSTEM_PROMPT` is the live 269-character text plus one sentence (the QA session's proposal,
  `harness-skill-safety/proposal/system-prompt-new.json`): 428 characters in all.
- The dry-run table shows a prompt as `<N chars, sha256 xxxxxxxxxx>` instead of the full text.
- The verdict for a prompt difference is `change`. That isn't a regression, so applying it doesn't need
  `--allow-narrowing`.

## Evidence
| Check | Result |
|---|---|
| Offline checks (fake control plane), `offline_checks_tighten.py` | see the hooks table below for the total |
| The same checks against main's script | crash with `KeyError: 'systemPrompt'`, so the new checks need the change |
| Mutation, `mutate_tighten.py` | see the hooks table below for the total |
| botocore 1.43.67 model | `UpdateHarness.systemPrompt` and `GetHarness.harness.systemPrompt` share one shape, `HarnessSystemPrompt`: a list of `{text}` (min 1, sensitive) |
| Read-only `--dry-run` against live (exit 4 = drift, no regression) | UI harness v11 READY: every field `same` except `systemPrompt` <269, `2f7283b6b0`> → <428, `8db676b029`>, `change`. Bug-Fix v7: all `same`, with no prompt row. Regressions: 0 |
| Live prefix | sha256 of the new prompt's first 269 characters = `2f7283b6b0` = the live prompt, so the only edit is the appended sentence |

The 6 new prompt checks:
1. DESIRED equals the proposal exactly.
2. The old 269 characters are kept as the start.
3. A dry run with only the prompt drifting exits 4, makes no calls, and shows length + hash.
4. An apply sends ONE `update_harness` to the UI harness carrying only `systemPrompt`.
5. A re-run makes no calls.
6. A different Bug-Fix prompt is never touched.

## Hooks (WS2), behind `--hooks` (default `keep`: never sent)
Sources:
- `harness-lifecycle-hooks.html`: the list replaces the live one, `[]` removes every hook, omitting it keeps them, and
  there's a limit of 20 unique names;
- the botocore 1.43.120 model (`raw.githubusercontent.com/boto/botocore/1.43.120/...`):
  - `UpdateHarnessRequest.hooks` is `HarnessHooks`, a list of 0–20;
  - `HarnessHook` is a union of before/after Invocation/ToolCall, each `{name [a-zA-Z0-9_-]{1,64}, target}`;
  - the target is a union: lambda `{arn 20–2048, timeoutSeconds 1–900, failureMode allow|deny}` | sns `{arn}` |
    eventBridge `{arn}`;
  - `GetHarness` returns `hooks`.

Behaviour:
- **`--hooks keep` (default):** `hooks` is never in a request, so the live list stays.
- **`--hooks on`:** the guard spec's `hookConfig`, verbatim, with the arn placeholder filled from
  `deploy.aliasArnTemplate` (`…:function:qa-tool-guard:live`). Only for `deploy.harnesses`, the UI harness. A guard
  already live is replaced in place, and otherwise appended. Every other live hook is kept in order.
- **`--hooks off`:** the live list minus the guard's names. Removing a hook is the regression `UNHOOK`, so it needs
  `--allow-narrowing`.
- **`[]` is never sent by default.** `--hooks off` with the guard as the last hook refuses (exit 7) unless
  `--allow-empty-hooks` is passed. That flag is the only way to remove the last hook, and the QA session's `remove`
  needs it: it refuses while a hook targets the function.
- **Accepted deviation (commander, 2026-11-28):** sending `[]` needs all three flags (`--hooks off --allow-narrowing
  --allow-empty-hooks`). It's refused by default, and it exists only so the guard's `remove` can run.
- **Refused before any call (exit 7):**
  - boto3 below 1.43.120, or a client model without `UpdateHarness.hooks` (feature-checked, not just
    version-checked);
  - a missing guard spec, or an empty `hookConfig`;
  - an arn still holding a placeholder;
  - any malformed hook.
- **The dry run shows hooks as `<name@event->targetType>`**, never the ARN, which carries the account ID.

Evidence:
| Check | Result |
|---|---|
| Offline checks, `python3 -I offline_checks_tighten.py` (in this directory) | 46 of 46: 17 for allowedTools/limits (one bounds the UI harness's `timeoutSeconds` at 3600, the lease hold TUMS feature-53 assumes), 6 for the prompt plus a hash pin of the QA session's proposal (`8db676b0…`), 21 for hooks plus a hash pin of the guard spec on main (`c67f8586…`). Checks: (keep never sends; on, re-run, order and in-place replace; off, UNHOOK gate, `[]` refusal and its explicit flag; the five refusals with no call at all; 13 malformed lists; the 20-hook maximum; the real guard spec loading verbatim) |
| Mutation, `python3 -I mutate_tighten.py` | 37 of 37 killed: 12 prompt + 24 hooks + 1 timeout bound (UI `timeoutSeconds` 7200). Run with a Python that has boto3: without it every check exits on the import, and a mutant "killed" that way proves nothing |
| Read-only `--dry-run` against live, default `keep` | Byte-identical to the dry run before the hooks change (exit 4, prompt drift only) |
| Read-only `--dry-run --hooks on` here (boto3 1.43.67) | Exit 7 before any harness call: "needs boto3 >= 1.43.120 with UpdateHarness.hooks" |

Before `--hooks on` can be applied:
1. Done: the spec is on Harness main since #91 (`c839d7c`).
2. The guard and its `live` alias are deployed (`deploy_qa_tool_guard.py`, the QA session's).
3. The run uses boto3/botocore ≥ 1.43.120.
4. The commander ACKs, and the owner says yes.

## Not done (needs the commander's ACK and the owner's yes)
- **The apply** (`python tighten_harness_config.py`, no flags). It makes one UpdateHarness on the UI harness, which
  creates v12; earlier updates took 223–238 s, and the poll is 600 s.
- **The Harness PR:** this script, `offline_checks_tighten.py`, `mutate_tighten.py`, this doc, and AGENTS.md (§3.11.3's
  managed-fields note and §6's table row).
