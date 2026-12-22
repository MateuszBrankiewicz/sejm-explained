---
name: deliver
description: Workflow for building a new feature in this project. Plan and stop for the user's approval, tests by a Claude subagent, code by Antigravity through T3 Code, then checks on real data, review and a PR. Use for every new feature ("nowa funkcja") or larger behaviour change, not for small fixes.
---

# New feature: plan → approval → tests → code → checks → review → PR

You run the whole process. Different models write the tests and the code, and you verify the result yourself, not from their reports. Talk to the user in Polish.

## 1. Plan
- Read `docs/roadmap.md`, `docs/decyzje.md` and the code the feature touches.
- Look at real data before writing the contract: missing values, duplicates, odd values, counts. Query the Sejm API only through `SejmClient.from_settings`, with single requests and a raw dir in the scratchpad. The limit of 60 requests a minute is shared with the `sejm-fetch` service.
- Create the branch `feat/<name>` from an up-to-date `origin/main`.
- Write the plan file in the scratchpad, in English: facts about the data, the contract (signatures, fields, rules, errors, exit codes), what is out of scope.
- Show the user a short plan in Polish: what will be built, what is lost or simplified, which decisions are open.

**STOP. End your turn and wait for the user's explicit "ok".** Until then, start no tests, subagents or delegated tasks. If the plan changes, show it again. The only exception: the user said in the same request not to wait.

## 2. Tests (Claude subagent)
- Use the `Agent` tool, type `builder`, always with `model: "opus"` (the default of `builder` is Sonnet, and the tests are the specification). The brief contains: the plan's path, files to use as a pattern, changes only in `tests/`, no network, no commits, no touching `data/raw` or the `sejm-fetch` service.
- Every rule of the contract has a test that fails when the rule is broken. The subagent proves the tests can pass with a throw-away implementation outside the repo.
- Read the tests and the changes to existing tests. No assertion may be weakened. Confirm the tests are red for the right reason.
- Save checksums of all files in `tests/` (sha256, in the scratchpad).

## 3. Code (Antigravity)
- `orchestrator_capabilities`, then `delegate_task` with `providerInstanceId: "antigravity"` and model `gemini-4-neon`, unless the user names another. If Antigravity is unavailable, say so and ask. Never switch to another provider silently.
- The brief contains: the plan's path, the tests, files to use as a pattern, a closed list of files to change, and what is forbidden: `tests/`, `.env`, `data/raw`, network, `make load`, new dependencies, silencing pyright, commits.
- Done when `make check` and `uv run pytest -m "not slow"` pass.
- Do not poll for status. The task's completion wakes the thread.

## 4. Checks
- Compare the test checksums and read the whole diff.
- Run `make check`, `make test-all` and the feature on real data. Load twice: the second load must change nothing.
- While a download runs in the background, its latest day may be incomplete. Check that skipped records come only from that day.
- Send larger errors back to Antigravity, at most twice, then ask the user. Fix small ones yourself, test first.

## 5. Review
- `reviewer` agent: give it the plan, the diff and the real data, and ask for concrete failure scenarios.
- Fix real errors, starting with a test. Present findings that would change the contract to the user as a decision.

## 6. Finish
- Update `docs/roadmap.md` and add an entry to `docs/decyzje.md`; for an error in the working system also `FAILURE_ANALYSIS.md`. These documents are in Polish.
- Commit and open a PR to `main` (approval of the plan covers both). The user merges.
- Report: what works, numbers from real data, what was skipped, what is left to decide.
