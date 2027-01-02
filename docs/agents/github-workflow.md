# GitHub workflow reference

Read this document before triaging issues, changing GitHub automation, managing
a pull request, or preparing a release. Repository-wide behavioral rules remain
in [`AGENTS.md`](../../AGENTS.md); this file owns the detailed commands,
labels, bot behavior, and workflow inventory.

## Automated review

Codex reviews pull requests through `pr-codex-review-request.yml` and
`pr-codex-review-delivery.yml`, posting as
`chatgpt-codex-connector[bot]`. The request explicitly applies
[`.gemini/styleguide.md`](../../.gemini/styleguide.md). Gemini Code Assist is
retired; `.gemini/config.yaml` disables the app, but the style guide remains
the repository's code-review criteria.

CodeRabbit reviews drafts. `.coderabbit.yaml` deliberately sets:

- `reviews.auto_review.drafts: true`
- `auto_pause_after_reviewed_commits: 0`
  (the schema default pauses after five reviewed commits)
- `reviews.pre_merge_checks.docstrings.mode: "off"`
  (the default 80% repository-wide coverage quota is disabled; ordinary
  guideline-based docstring review remains enabled)
- `reviews.path_filters`, exclusions only, for the frozen Local stdio files
  and the two manual stdio workflows (CodeRabbit neither reviews nor checks
  out an excluded file)

The second setting spends the per-developer hourly review allowance faster. A
rate-limited push reports that state in a comment and does not block merging;
`@coderabbitai rate limit` reports availability without requesting a review.
CodeRabbit auto-detects `AGENTS.md`; the style guide is added through
`knowledge_base.code_guidelines.filePatterns`.

Repository YAML outranks CodeRabbit UI settings and does not merge with them.
Omitted keys use schema defaults. On public repositories, a change to
`.coderabbit.yaml` does not govern its own pull request because CodeRabbit
uses the base branch configuration.
The tell on the pull request changing the file is
`Configuration used: defaults`; the new rules take effect only after merge.

Dependabot, Renovate, and `github-actions[bot]` webhook-proxy promotion pull
requests are excluded from automatic Codex and CodeRabbit review. Their exact
lists are kept in lockstep by `test_coderabbit_config.py`. A maintainer can
still request review on a promotion pull request with
`@coderabbitai review`, or request Codex with a comment that is exactly
`/review` or `@ghhamcp review`.
`.coderabbit.yaml`'s `ignore_usernames` and the
`pull_request_target` admission list enforce the exclusion. The
`issue_comment` admission list deliberately omits `github-actions[bot]`, so
a maintainer's exact manual-review command remains the only way to admit a
promotion pull request.

Division of responsibility:

- Codex: code quality, test coverage, generic security, and MCP conventions.
- CodeRabbit: line-level review against `AGENTS.md` and the style guide, plus
  the walkthrough and summary.
- `/contrib-pr-review`: repository-specific security, detailed test analysis,
  pull-request size, and issue linkage.
- `/my-pr-checker`: lifecycle management, review threads, CI, and fixes.

## Live testing in PR reviews

Apply the [root live-testing requirement](../../AGENTS.md#testing-and-verification)
when a PR changes behavior or executable instructions, regardless of its type.
Dependency-only updates retain their existing validation and auto-merge
workflows; this clarification adds no live-test gate for those updates.
Pure prose or policy changes with no changed behavior or executable procedure
need structural and consistency checks, not an unrelated HA smoke test.
Documenting live-testing policy does not itself create something to live-test.
Record why live testing is not applicable; do not claim it was performed.

Either the PR author or the reviewer may perform the required live testing.
If the author is unable or unwilling to do it, the reviewer may complete it.
Independent live testing by both is preferred, but not required. Reviewers
must assess the supplied evidence and its coverage; they need not repeat
adequate author testing solely to satisfy this requirement.

1. For HA behavior, use the user's chosen environment: the fork-based
   [live dev environment](../dev-ha-env.md) or another live Home Assistant.
   Honor an existing choice; if none is established, ask before deploying.
   A review request does not authorize arbitrary changes to a user's HA.
2. Exercise the PR revision's affected behavior, relevant failure cases, and
   deployment modes. Test HA behavior with an LLM agent through MCP, including
   setup and verification through the tools where they are the subject of the
   change. Whatever the tools do not show (a frontend page, a log, the
   instance itself) is read directly; the dev environment guide names the
   routes. Test other executable behavior in its actual runtime, such as a
   GitHub runner for workflow changes or a browser for website interactions.
   An actual run of a changed workflow can be live evidence; an unrelated
   passing CI suite cannot. Follow changed executable documentation in the
   relevant runtime. Use the pure-prose checks above when there is no changed
   behavior or procedure to exercise.
3. Incorporate the live observations into the review alongside source analysis
   and automated tests. Record who tested, the tested commit, environment and
   versions, scenarios, expected and observed behavior, and any gaps in the PR's
   Testing section and review summary. Keep credentials and private URLs out of
   reports.
4. Before recommending merge, verify that the evidence covers the current PR
   head. Re-run affected scenarios after changes; explain why earlier evidence
   still applies to anything not rerun. If live testing is unavailable, fails,
   or leaves required behavior unverified, report validation as incomplete and
   keep the PR unready for merge. Static review, green CI, or a checked box
   without supporting evidence does not satisfy the requirement. The exception
   is behavior that needs hardware neither the dev environment nor an emulator
   provides: a maintainer may accept tests on the real Core integration for
   it, and the Testing section records what was not live-tested and why.
   Something the dev environment lacks but can be given is not such hardware:
   its [radio emulators](../dev-ha-env.md#radios-without-hardware) cover
   Z-Wave, Zigbee, Matter and a Thread border router.
5. Clean up test resources and cancel a dev-environment run when finished.

Reviewers without live access can assess live evidence supplied by the author
or another reviewer. If adequate evidence is absent, report the review as
partial until the author or a reviewer completes the live portion.
This is a review requirement; existing CI checks and automatic approvals do not
by themselves enforce or prove it for changes that require live testing.

## Issue labels

Triage-state labels:

| Label | Meaning |
|---|---|
| `ready-to-implement` | Clear path with no unresolved decisions. |
| `needs-choices` | Multiple approaches need stakeholder input. |
| `needs-info` | Awaiting the reporter. Any label application starts reminders on days 3/5/6 and closure on day 7; a reporter reply after labeling removes it. See [issue intake](issue-intake.md). |
| `missing bug report output (Override)` | A maintainer or admin requires generated output. The reporter has 24 hours from the request notice to supply it. See [issue intake](issue-intake.md#report-gate). |
| `missing bug report output` | A bug report with neither an `ha_report_issue` report nor a reason. The report gate applies it and closes the issue after 24 hours; adding either clears it, and a maintainer removing it waives the requirement. See [issue intake](issue-intake.md#report-gate). |
| `needs fork CI` | A first-time contributor's pull request whose fork has not passed CI for the head commit. `fork-ci-gate.yml` applies and removes it. Approve the held workflow runs only when the head commit's `Fork CI` status is green: the label can lag a push by one gate run, the status belongs to the commit. |
| `priority: high/medium/low` | Relative priority. |
| `triaged` | Historical marker from the retired triage bot. |
| `triage-failed` | Historical failure marker from the retired triage bot. |
| `issue-analyzed` | Deep analysis is complete. |

Bug and scope labels:
Bug-class labels originate in issue-template form selection, manual triage,
or [issue intake](issue-intake.md) for an issue filed from an `ha_report_issue`
report (`bug`, `agent-behavior`, or `enhancement` for a feature request).
Scope labels are orthogonal: one issue may carry
both a bug-class label and a scope label.

| Label | Meaning |
|---|---|
| `runtime-bug` | Failure during normal operation. |
| `startup-bug` | Failure during startup, installation, or connection. |
| `agent-behavior` | Agent workflow, tool selection, or prompt behavior. |
| `addon` | Home Assistant app (add-on) deployment or Supervisor ingress. |
| `docker` | Docker or container deployment. |
| `javascript` | Website or Astro code under `site/`. |

Lifecycle and automation labels:
Lifecycle labels record state and do not double as close reasons.

| Label | Meaning |
|---|---|
| `wontfix` | Valid issue intentionally not addressed; usually records the closure rationale. |
| `blocked` | Progress depends on an upstream change, sibling pull request, or design decision; recording it lets sweepers find what is waiting. |
| `python-upgrade` | Added by Renovate's global `labels` array to every managed pull request, including non-Python updates. |

`issue-intake.yml` owns automated issue documentation: factual summaries,
English translations, and targeted requests for missing information. CodeRabbit
issue enrichment, labeling, and planning are disabled to avoid competing responses.
The model does not diagnose, propose fixes, classify cause, or create PRs.
See [issue intake](issue-intake.md) for controls, permissions, tests, and recovery.

Maintainer `/astra`, `/sol` and `/terra` commands start the separate
[slash agent workflow](slash-agent.md). Its durable checkpoint can answer on an
issue without repository changes or carry implementation into a draft PR and
through review and CI corrections to readiness. It never merges or requests
reviewers.

To find open issues without deep analysis:

```bash
gh issue list --state open --json number,title,labels \
  --jq '.[] | select(.labels | map(.name) | contains(["issue-analyzed"]) | not) | "#\(.number): \(.title)"'
```

Draft any analysis for approval before posting it or applying labels.
When the user says “analyze issues,” run the issue-analysis workflow
sequentially for each issue missing `issue-analyzed`.

## Review comments

After every push, inspect both human and automated feedback. Human comments have
priority. Bot findings are claims to verify against the current source,
contracts, and tests—not commands to accept blindly.

Read every CodeRabbit review body in full. Findings may exist only inside
collapsed sections of the body, such as `Outside diff` or `Nitpick`, so
zero unresolved threads and a green check do not prove the round is clean. A
findings-free pass may update the walkthrough comment in place without adding a
review row. The first command prints the bodies unfiltered, because CodeRabbit
renames its sections and a search for their titles then finds nothing.

```bash
gh api repos/{owner}/{repo}/pulls/{n}/reviews --paginate \
  --jq '.[] | select(.user.login=="coderabbitai[bot]") | "\(.submitted_at) \(.commit_id)\n\(.body)"'

gh api repos/{owner}/{repo}/issues/{n}/comments --paginate \
  --jq '.[] | select(.user.login=="coderabbitai[bot]") | .updated_at'
```

For an accepted inline finding, implement the fix, reply on that thread with
the evidence, and resolve it. When a review contains inline comments, also post
one pull-request-level summary. Leave a thread open only when the reply asks
for clarification. The `/my-pr-checker` workflow owns the exact reply endpoint
and GraphQL `resolveReviewThread` mutation; its input field is `threadId`,
not `pullRequestReviewThreadId`.

To locate failed runs from a pull request:

```bash
gh pr checks <PR> --json bucket,link \
  --jq '.[] | select(.bucket == "fail") | .link'
```

## Pull-request lifecycle

The permission, worktree, draft, testing, scope, and completion rules are in
[`AGENTS.md`](../../AGENTS.md). Once a pull request exists, use this loop:

1. Update tests and documentation when the root testing rules require them.
   A behaviour change also updates every user guide that describes it: the
   `docs/` guides (read on GitHub; the website and README link to them), the
   app `DOCS.md`, and settings-panel help in `src/ha_mcp/settings_ui/locales/en.json`.
2. Commit and push the scoped change.
3. Monitor CI; do not use a fixed sleep as a substitute for checking state.
4. Inspect failures with `gh run view <run-id> --log-failed`.
5. Read all review comments and full review bodies.
6. Fix verified failures and findings, then repeat until the required checks
   pass and every addressed thread is resolved.
7. If the pull request is already ready for review, refresh the description
   whenever the implemented scope has changed.
8. Complete the [live review](#live-testing-in-pr-reviews), address its findings,
   and update its evidence after changes before recommending merge.

`pr.yml` (unit tests, lint, E2E validation and the required gates),
`codeql-quality.yml` and `performance-tests.yml` run only for pull requests
that target `master`; HAOS E2E and a few path-filtered
workflows run for any base. A pull request of a GitHub stack counts as
targeting the stack's base: open stacked pull requests as a stack on `master`
(each one based on the branch below it, linked with `gh stack` or the Stacks
API), so these workflows and `master`'s rules run on every one of them, and
say in each body which pull request must merge first. Merging a stacked pull
request merges the ones below it with it, and needs a linear history between
the branches. A stack needs every branch in this repository, so a contributor
working from a fork opens each stacked pull request against `master` instead
and names in its body the pull request that must merge first.

Before recommending merge, verify the current head, applicable live-testing
evidence, the complete required-check state, and the review-thread state. Post
an implementation summary only when the pull request actually reaches that state.
A PR may be marked ready for review before the reviewer completes live testing;
missing required live-testing evidence blocks merging, not requesting review.

## CI/CD workflows

| Workflow | Trigger | Purpose |
|---|---|---|
| `pr.yml` | Pull request or manual | Fast checks and validation orchestration, including the beta Core unit lanes and the external Docker E2E lane during an active beta. |
| `hourly-tick.yml` | Itself, every hour; its own cron as a restart; push to `master` touching the workflow; or manual; this repository only | Start every scheduled workflow in the first tick after its scheduled hour ([how it works](#hourly-tick)). |
| `scheduled-failure-email.yml` | `workflow_run` after every scheduled workflow except `fork-ci-gate.yml` and `report-gate.yml`, and after the ones that follow a release | Email the maintainers when a run a bot started fails, by mentioning them on the commit. |
| `renovate.yml` | Hourly, human dashboard/PR checkbox edit, or manual | Refresh dependency discovery and process eligible updates. |
| `renovate-validation.yml` | Relevant pull request or manual | Validate configuration with the scanner’s pinned Renovate engine, without credentials. |
| `renovate-auto-merge.yml` | Renovate enables auto-merge or updates its PR | Approve the verified current head with the separate maintainer account; GitHub enforces merge requirements. |
| `mirror-python-base.yml` | Push touching a Dockerfile or the workflow, weekly, or manual | Copy the Dockerfiles' pinned `python` base digests unchanged to `ghcr.io/homeassistant-ai/ha-mcp-python-base`, which CI image builds and the HAOS bake pull first. |
| `e2e-tests.yml` | Push to `master` touching code, or manual | Full container-backend E2E validation on the [tested Core](custom-component.md#a-minimum-ahead-of-the-pinned-core), including the whole-run no-component and server-entry-only lanes that pull requests cover in a combined lane. |
| `embedded-component-compatibility.yml` | Nightly or manual | Boot the latest released and master components on stable and beta Core (master on a newer `hacs.json` minimum instead of stable) and check that installation preserves every image package version. Compare the recorded image pins with the Core image. |
| `native-command-coverage.yml` | Weekly or manual | Report, in the job summary, the commands of the current stable Core, frontend and Supervisor that no dedicated tool sends ([development reference](development.md#code-quality)). A gap does not fail it. |
| `haos-e2e-tests.yml` | Pull request or manual | External, embedded and app HAOS lanes against a baked qcow2; embedded and app cover both tool-entry states. A dispatch picks one `lane` and can keep the tools entry absent (`topology: without-tools`). |
| `stdio-unit-tests.yml` | Manual | Run the frozen Local stdio tests in `tests/src/manual_stdio/`, kept for reference. |
| `haos-e2e-stdio.yml` | Manual | Optional diagnostics for deprecated Local stdio over the installed `ha-mcp` command's stdio transport. |
| `haos-e2e-beta-tests.yml` | Push to `master`, nightly, or manual | The inaddon and embedded HAOS lanes against the current beta OS, Supervisor, and Core; skipped on push and nightly only when all three equal stable. |
| `e2e-beta-tests.yml` | PR validation (external Docker lane), push to `master`, nightly, or manual | The container-backend E2E jobs against the current beta Core image; skipped on push and nightly when the stable lanes already run it. |
| `publish-dev.yml` | Push to `master`, or manual; this repository only | Publish `ha-mcp-dev` and a Marketplace pre-release whose component ZIP is built from the same source. The `dev-version` artifact names that build for the mirror. |
| `sync-integration-mirror.yml` | `workflow_run` after SemVer Release or Publish Dev Channel; docs pushes; manual | Publish the stable Marketplace snapshot after semantic-release. It can reach the mirror before the standalone package reaches PyPI. Dev snapshots wait for the matching pre-release, whose ZIP the mirror's release copies. |
| `notify-dev-channel.yml` | Push to `master` touching `src/` | Development-testing notices. |
| `semver-release.yml` | 1st and 15th of each month, a push to `master` that moves the Core pin in `tests/test_constants.py` to a new monthly release, or manual; this repository only | Stable version tag and GitHub release, with the component ZIP attached before the release is published. |
| `release-publish.yml` | `workflow_run` after SemVer Release, or manual | Stable container images and MCP registry. |
| `addon-publish.yml` | Called by `semver-release.yml`, or manual | Home Assistant app publishing. |
| `deploy.yml` | `workflow_run` after SemVer Release; push to `master` touching the workflow; weekly; or manual with a `ref` | Build the docs site from the `stable` tag (or the dispatched `ref`) and deploy it to GitHub Pages. |
| `sync-tool-docs.yml` | Push to `master` touching tool sources or `scripts/extract_tools.py`; `workflow_run` after SemVer Release; or manual; this repository only | Regenerate `tools.json`, README, app `DOCS.md`, the tool count wherever the docs and the site state it, and the stable release's minimum Home Assistant version wherever the docs state it. |
| `sync-ratchet-baselines.yml` | Push to `master` touching counted sources, `pyproject.toml`, `uv.lock` or `tests/src/unit/native_contract_exceptions.yml`, or manual; this repository only | Lower the module-size, duplicate-code and native-contract baselines, which pull requests only check. |
| `locale-sync.yml` | Daily or manual | Post-merge translations pushed directly to `master`. |
| `dev-ha-env.yml` | Manual, forks only | Live throwaway HA (Docker or HAOS) running a branch's server standalone, embedded or as the app, behind encrypted-URL tunnels; see [`docs/dev-ha-env.md`](../dev-ha-env.md). |
| `test.yml` | Manual | Smoke-test the generic Codex action and secret refresh. |
| `issue-intake.yml` | Human issue activity or manual | Factual issue documentation with maintainer overrides, after the report gate. |
| `fork-ci-gate.yml` | First-time contributor's pull request, hourly, or manual | Set a `Fork CI` commit status on the head commit from its fork's `pr.yml` checks, and label `needs fork CI` and comment until they pass; it never runs pull-request code. |
| `report-gate.yml` | Hourly or manual | Close bug reports still missing the answer required by their report label after 24 hours. |
| `slash-agent.yml` | Maintainer slash command, trusted continuation event, or manual | Issue response and issue-to-PR implementation through readiness. |
| `slash-agent-review-event.yml` | PR review or inline comment | Secretless wakeup for the slash controller; it reads no PR code. |
| `codex-review-issues.yml` | Manual | Write a read-only open-issue report to Actions logs. |
| `codex-review-prs.yml` | Manual | Write a read-only open-PR report to Actions logs. |

Stable container releases publish `:latest`, `:stable`, and semantic-version
tags. Development builds publish only `:dev` and `:dev-<sha>`; `:latest`
is never a development tag. Home Assistant app images use separate per-arch
repositories and an explicit `version:` pin.
The per-architecture app repositories are `-addon-{arch}` for stable and
`-addon-dev-{arch}` for development.

The fast-check order in `pr.yml` is security-sensitive. HACS and Hassfest run
before anything that executes pull-request-controlled code. The AGENTS size
check may precede them because it only reads a text file. Do not insert another
step ahead of those validators without preserving that invariant. A failed
HACS validation is tried once more in the same job: it reads `hacs.json` with
one download from GitHub's raw file host and reports the file as invalid when
that download is refused.

### Hourly tick

GitHub delays and drops cron runs, so `hourly-tick.yml` starts every scheduled
workflow instead. Each run waits on the wait timer of the `hourly-tick`
environment, starts the next run, and then starts the workflows that are due. A
waiting run holds no runner.

- The schedule is the table in `hourly-tick.yml`, in two-digit UTC hours. To
  schedule a workflow, add a line there and give the workflow a
  `repository_dispatch` trigger whose type is its file name without `.yml`. Do
  not give it a cron.
- A workflow is due from its scheduled hour until it has run, so a late tick
  catches up. Push and manual runs do not count, except a manual stable
  release.
- A failed run is not started again, except a stable release that failed before
  its `Semantic Release` job. One that failed later may have pushed its tag:
  finish it with "Re-run failed jobs".
- A workflow disabled in the Actions tab is skipped without an error.
- The runs belong to a bot, so GitHub emails nobody when one fails. Instead,
  `scheduled-failure-email.yml` comments on the commit and mentions each
  maintainer, which emails them, for every failed run, also of an hourly
  workflow that keeps failing. `fork-ci-gate.yml` and `report-gate.yml` are
  left out: their failures need no maintainer. Add a new scheduled workflow's
  `name` to its list. The tick does the same when it fails three times in a
  row, then once a day. When the maintainers change, update the mentions in
  both files.
- The interval is the environment's wait timer, 60 minutes, in the repository
  settings. The next run is not started when the timer is missing or under 30
  minutes.
- The chain restarts itself from the workflow's own cron. To restart it sooner,
  for example after changing the timer, dispatch `hourly-tick.yml`; the first
  tick follows after the wait timer.
- The workflows are started with the release app's token. When a run started
  with the workflow token completes, no `workflow_run` workflow starts.

## Bundle publication

Nothing built is committed: git holds the component's source,
`bundle/wheels.json`, `bundle/core-js.json` and `bundle/linkedom.json`, and
ignores the dependency wheels, `bundle/core-js.js`, `bundle/linkedom.js` and
the two source-derived archives. Each stable
and development release builds a version-stamped `ha_mcp_tools.zip` (the
component with that bundle) and attaches it before the release is published,
because a published release is immutable. `hacs.json` names the ZIP
(`zip_release`, `filename`) and hides the default branch, so the Marketplace
installs a release's ZIP. The mirror's release job copies the ZIP from this
repository's release of the same build. No workflow publishes a pull request's
build. The [dev environment guide](../dev-ha-env.md) covers the switch ref
for embedded builds and snapshot branches for Marketplace testing.

## Dependency scans and release policy

Renovate scans the whole repository hourly, started by the
[hourly tick](#hourly-tick). Scanning refreshes the dependency dashboard even
when a package is not eligible for a PR.
Ordinary dependencies retain the Tuesday-after-15:00-UTC window and seven-day
release-age policy (including the existing timestamp-optional and vulnerability
exceptions). `updateNotScheduled: false` also prevents ordinary branch updates
outside that window.

Stable Home Assistant Core, Supervisor, and HAOS are exact-name exceptions:
no release-age delay, any-time scheduling, immediate PR creation, and no
ordinary PR rate/concurrency cap. Core pins include the container lanes and
HAOS builder; Supervisor's minimum comes from `stable.json`; HAOS tracks
stable OS releases. Changes to these builder inputs invalidate the stable
HAOS image cache. Supervisor still self-updates within its configured channel.

Human checked requests on the Renovate-authored dependency dashboard trigger a
scan promptly. Checking the native rebase/retry box on an open, same-repository
Renovate PR targeting master also starts a scan via `pull_request_target: edited`.
The PR guard requires a human body edit that changes the rebase box from not
checked to checked; bot edits, unrelated PRs, and edits leaving it checked do not
start the scanner. Checkout uses trusted default-branch code, never PR code.
Renovate itself consumes the checkbox and applies its native override semantics;
the workflow does not rebase branches or force dependency policy globally.
Manual workflow dispatch likewise starts an ordinary scan. Runs serialize
without cancelling an active writer. Checkbox events avoid waiting for the hourly
scan.
See [GitHub's event documentation](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows)
and [Renovate's native rebase documentation](https://docs.renovatebot.com/updating-rebasing/#manual-rebasing).

The action must discover `renovate.json` as repository configuration only.
Passing the same file as action-global `configurationFile` as well duplicates
custom managers and dependency-dashboard entries.

Renovate regenerates the websockets tree with `scripts/vendor_websockets.py`.
The **vendored fastmcp** update runs `scripts/vendor_fastmcp.py`, updates the
FastMCP and MCP SDK trees, raises the standalone package's dependency floors
and runs `uv lock`. Both updates then run `scripts/bundle_component.py` and
commit the resulting Marketplace files. The native wheel versions come from
HA-MCP's lock. Core and QuickJS lock updates also regenerate the bundle.

The FastMCP generator checks each dependency floor against the vendored
code's requirements on supported Python versions and platforms. It prints every floor it raises and every
entry it leaves alone. An entry without a single `>=` floor, or whose other
specifiers exclude the need (a ceiling, an exact pin), and a new requirement
still fail `test_vendored_fastmcp.py` for a person to resolve. Fast Checks runs
the Core constraint check against current Core and the `hacs.json` minimum, so
a raised floor that excludes a version Core pins exactly fails there; for a
package Core constrains loosely, the embedded no-stomp E2E guard is the
backstop. The scanner allows only those exact commands, with shell execution
disabled. These dependencies retain the ordinary
schedule and release-age policy. Source, license, manifest, drift, and API
checks still gate the update; a failed generator is an artifact error, not an
accepted pin-only update. The credential-free vendoring fixture exercises the
pinned Renovate executor for both generators.

The dev group pins `homeassistant` and `pytest-homeassistant` to the e2e
image's pinned Core version (`tests/test_constants.py`). Both carry the image's
`# renovate:` annotation, so the Core image update changes all three in one
pull request. Its post-upgrade tasks run
`scripts/sync_dev_integration_pins.py`, which rewrites the dev group's Core
integration pins and their Dependabot ignore entries from the new Core's
manifests, then `uv lock`, which takes the new Core's requirement pins, then
`scripts/check_ha_constraint_alignment.py --sync-lock`, which moves the
runtime packages Core pins only in `package_constraints.txt` (pydantic,
httpx). Fast Checks compare the lock with that file on every pull request
(they warn instead when the file is unreachable). Dependabot leaves Core's
exact runtime and integration pins to the Core update. Renovate also owns
the bundled dependencies so that each lock update ships its regenerated wheels.
The Z-Wave mock (`tests/zwave_mock`) is the one npm package set Renovate updates:
Core raises the schema its Z-Wave client asks the server for, and an older mock
then fails every Z-Wave test.
HA-MCP pins `pydantic-monty` for the API used by `ha_manage_custom_tool`. Renovate
and Dependabot skip this package. Changing the pin requires updating the tool
for the target API and regenerating the bundle.

The dev webhook proxy's Python base digest update runs
`python3 -I scripts/webhook_proxy_sync.py --direction bump --bump dev --base-image-refresh`,
which raises the dev app's version, as its version guard requires, and adds the
release-notes entry; it commits only the dev `config.yaml`, `manifest.json`
and `CHANGELOG.md`. The stable proxy's base moves only through promotion.

Renovate moves the dev group's Core pins only to stable releases. `pr.yml`'s
`Unit Tests (beta Core, ...)` job covers the beta: it reads the current beta
Core from `beta.json`, installs that `homeassistant` and `pytest-homeassistant`
with the integration requirements of its manifests over the locked
environment, and runs the unit suite on two runners, split the way the stable
unit job is, and the app suite on the first. It is not a required check, so a
beta Core change reports without blocking a merge, and it skips while `Unit
Tests` already run on that beta.

For code changes, `pr.yml`'s `Beta Docker` job also calls
`e2e-beta-tests.yml` with `pr_lane: true`, which runs only its external Docker
`E2E Tests` job, and only while `beta.json` names a beta (`b` or `.dev`) that
the other E2E jobs do not run. It is not required either and is not part of
the `E2E Validation Gate`. The other beta E2E lanes run after merge, nightly,
or on manual dispatch.

Renovate enables GitHub-native squash auto-merge for minor, patch, and digest
updates, and for its ungrouped vulnerability-alert fixes. Ordinary major
upgrades remain manual, except Core's and Supervisor's: they number releases by
year, so each January's update counts as major. This does not bypass creation
schedules or release-age gates. Once eligible PRs exist, GitHub merges only when
the repository's required checks and reviews are satisfied, including required
E2E checks.

The approval workflow mirrors Dependabot's separate-account, exact-head
approval boundary: Renovate's app token enables auto-merge, and the existing
`ghhamcp` maintainers-team account approves with the Actions secret
`GH_TOKEN_CODEX_COMMENT`. That token must grant pull-request write access;
`DEPENDABOT_APPROVAL_TOKEN` remains in Dependabot's separate secret store.
The workflow executes no checkout or PR code, re-reads the PR, verifies that
Renovate enabled squash auto-merge and the event head is still current, checks
the approval token's identity, and skips an existing approval on that head.
Renovate pushes trigger fresh approval after stale reviews are dismissed.
Human-enabled auto-merge and human pushes do not issue new automated approvals.
Toggling auto-merge does not revoke an existing approval of unchanged content.
No workflow grants a bypass or performs an admin merge.

## Releases

Conventional commit effects:

| Prefix | Version effect | Changelog |
|---|---|---|
| `fix:`, `perf:`, `refactor:` | Patch | By files changed |
| `feat:` | Minor | By files changed |
| `feat!:` or `BREAKING CHANGE:` | Major | By files changed |
| `chore:`, `ci:`, `test:`, `build:`, `style:` | None | Internal |
| `docs:` | None | By files changed |
| `*:(internal)` | Normal type effect | Internal |

Releases use
[python-semantic-release](https://python-semantic-release.readthedocs.io/).
Release notes show a commit to users only when it changes a file users
install or read; every other commit goes into the collapsed "Internal
Changes" block. `touches_user_files` in `templates/CHANGELOG.md.j2` owns the
path list. A commit that changes only tests, CI, scripts or agent
instructions is therefore internal whatever its type. Use the `(internal)`
scope when a change to shipped files should still stay out of user release
notes, for example:
`feat(internal): Log package version on startup`.
Every `master` commit updates the development channel; stable releases are
normally cut on the 1st and 15th of each month, by the first
[hourly tick](#hourly-tick) after 10:00 UTC, and when the Core pin in
`tests/test_constants.py` moves to a new monthly Home Assistant release.

For an urgent release, merge the fix through the normal branch and pull-request
flow, then manually dispatch `semver-release.yml` from `master`. Use
`force` only when a release is required but no releasable commit has landed
since the previous stable tag.

The Home Assistant app flavors and custom component have additional release
rules in [Home Assistant apps](home-assistant-apps.md) and
[custom component](custom-component.md).
