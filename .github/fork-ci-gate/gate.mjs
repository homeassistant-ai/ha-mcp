// The fork CI gate. GitHub holds a first-time contributor's workflow runs
// until a maintainer approves them. This gate reads the CI results the
// contributor's fork reports for the pull request's head commit, so a
// maintainer can tell whether approving is worth it. It sets a "Fork CI"
// status on the head commit, and labels and comments until the fork's checks
// pass. It never runs pull-request code.
// Runs from fork-ci-gate.yml, on pull request events and on a schedule.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { GitHub } from "../issue-intake/intake.mjs";

export const gateMarker = "<!-- ha-mcp-fork-ci-gate -->";
export const gateLabel = "needs fork CI";
const commentAuthor = "github-actions[bot]";
// Jobs of pr.yml that a fork can run in a few minutes, by their check names.
// Each must also report on a manual run from a branch cut before this gate.
export const requiredChecks = [
  "Fast Checks",
  "Unit Tests",
  "Site (astro check + eslint a11y)",
];
// The authors whose runs wait for approval under the repository's
// "first_time_contributors" policy. Anyone with a merged commit is CONTRIBUTOR.
const gatedRoles = new Set(["FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER", "NONE"]);

export const isGated = (pr) =>
  pr.state === "open" &&
  pr.user?.type !== "Bot" &&
  gatedRoles.has(pr.author_association) &&
  // A deleted fork has no head repository and no CI to read.
  Boolean(pr.head.repo) &&
  pr.head.repo.full_name !== pr.base.repo.full_name;

// The state of each required check among the fork's runs on one commit.
// A re-run adds a check run with the same name; the newest one counts.
export function verdict(runsByName) {
  const checks = requiredChecks.map((name) => {
    const latest = (runsByName[name] ?? []).reduce(
      (newest, run) => (!newest || run.id > newest.id ? run : newest),
      null,
    );
    let state = "missing";
    if (latest?.status && latest.status !== "completed") state = "running";
    else if (latest) state = latest.conclusion === "success" ? "passed" : "failed";
    return { name, state };
  });
  const any = (state) => checks.some((check) => check.state === state);
  let state = "passed";
  if (any("failed")) state = "failed";
  else if (any("missing")) state = "missing";
  else if (any("running")) state = "running";
  return { state, checks };
}

export function commentBody(repo, pr, result) {
  const sha = pr.head.sha.slice(0, 7);
  if (result.state === "not needed")
    return `${gateMarker}\nCI now runs for this pull request here, so the fork check no longer applies.\n`;
  if (result.state === "passed")
    return `${gateMarker}\nCI passed on your fork for \`${sha}\`. A maintainer can now approve the workflow runs here.\n`;
  const fork = pr.head.repo.full_name;
  const lines = result.checks.map((c) => `- ${c.name}: ${c.state}`).join("\n");
  return `${gateMarker}
### Run CI on your fork first

GitHub waits for a maintainer to approve CI runs on a first pull request. Please get CI green on your fork before that, so a run that fails does not take a maintainer's time.

Checks on your fork for \`${sha}\`:

${lines}

1. Update your branch from upstream \`master\` (**Sync fork** on GitHub, then merge or rebase), so your fork runs the current checks.
2. Install the commit hooks once: \`uv run lefthook install\`. After that, every commit runs lint, the type checks and the unit tests on your machine.
3. Turn on Actions in your fork: open the **Actions** tab of \`${fork}\` and enable workflows.
4. Run the PR workflow on your branch: \`gh workflow run pr.yml --repo ${fork} --ref ${pr.head.ref}\`, or **Actions > PR Validation Pipeline > Run workflow**.

This comment updates, and the \`${gateLabel}\` label comes off, when these checks pass on the latest commit. Every push needs a new run. See [CONTRIBUTING.md](https://github.com/${repo}/blob/master/CONTRIBUTING.md#before-you-open-a-pull-request).
`;
}

async function checkRuns(api, repository, sha, name) {
  const query = new URLSearchParams({ check_name: name, filter: "all", per_page: "100" });
  const page = await api.request(`repos/${repository}/commits/${sha}/check-runs?${query}`);
  return page.check_runs;
}

async function forkRuns(api, pr) {
  const runsByName = {};
  for (const name of requiredChecks)
    runsByName[name] = await checkRuns(api, pr.head.repo.full_name, pr.head.sha, name);
  return runsByName;
}

// A maintainer has already approved this commit's runs here. A run waiting
// for approval has not started.
const ranHere = async (api, repo, pr) =>
  (await checkRuns(api, repo, pr.head.sha, requiredChecks[0])).some((run) => run.started_at);

const isLabeled = (pr) => pr.labels.some((l) => l.name === gateLabel);

// The commit status maintainers read before approving. It belongs to one
// head commit, so a push never inherits an older commit's result.
export const statusContext = "Fork CI";
const statusFor = {
  passed: ["success", "Fork checks passed for this commit"],
  "not needed": ["success", "Runs here need no fork check"],
  running: ["pending", "Fork checks are running for this commit"],
  missing: ["failure", "Fork checks have not run for this commit"],
  failed: ["failure", "Fork checks failed for this commit"],
};

async function setStatus(api, repo, pr, result) {
  const [state, description] = statusFor[result.state];
  const current = await api.request(`repos/${repo}/commits/${pr.head.sha}/status`);
  const own = current.statuses?.find((s) => s.context === statusContext);
  if (own?.state === state && own.description === description) return;
  await api.request(`repos/${repo}/statuses/${pr.head.sha}`, {
    method: "POST",
    data: {
      state,
      description,
      context: statusContext,
      target_url: `https://github.com/${repo}/blob/master/CONTRIBUTING.md#before-you-open-a-pull-request`,
    },
  });
}

// Label, comment and status to match the fork's result. A pull request that
// passes the first time, or never needed the check, gets no comment at all.
export async function apply(api, repo, pr, result) {
  const issue = `repos/${repo}/issues/${pr.number}`;
  const done = result.state === "passed" || result.state === "not needed";
  // The status goes first: when it fails, the label stays and the next sweep
  // tries again. Once the label is gone, no sweep looks at the pull request.
  await setStatus(api, repo, pr, result);
  if (!done) {
    // Adding a label it already has changes nothing, so no snapshot decides it.
    await api.request(`${issue}/labels`, { method: "POST", data: { labels: [gateLabel] } });
  } else if (isLabeled(pr)) {
    try {
      await api.request(`${issue}/labels/${encodeURIComponent(gateLabel)}`, { method: "DELETE" });
    } catch (error) {
      // Another run removed it first.
      if (error.status !== 404) throw error;
    }
  }
  const comments = await api.request(`${issue}/comments?per_page=100`, { paginate: true });
  const own = comments.find(
    (c) => c.user?.login === commentAuthor && c.body?.startsWith(gateMarker),
  );
  const body = commentBody(repo, pr, result);
  if (own && own.body !== body)
    await api.request(`repos/${repo}/issues/comments/${own.id}`, {
      method: "PATCH",
      data: { body },
    });
  else if (!own && !done)
    await api.request(`${issue}/comments`, { method: "POST", data: { body } });
}

// A pull request that stops needing the check (its author had another pull
// request merged, or a maintainer approved its runs) loses the label too.
// The decision reads the pull request again: an event's payload or the
// sweep's list can be minutes old, with another head commit or label set.
export async function check(api, repo, listed) {
  if (!isGated(listed) && !isLabeled(listed)) return null;
  const pr = await api.request(`repos/${repo}/pulls/${listed.number}`);
  const gated = isGated(pr) && !(await ranHere(api, repo, pr));
  if (!gated && !isLabeled(pr)) return null;
  const result = gated ? verdict(await forkRuns(api, pr)) : { state: "not needed" };
  await apply(api, repo, pr, result);
  return { ...result, sha: pr.head.sha };
}

export async function main(options = {}) {
  const api = options.api ?? new GitHub();
  const env = options.env ?? process.env;
  const repo = env.GITHUB_REPOSITORY;
  const event = JSON.parse(readFileSync(env.GITHUB_EVENT_PATH, "utf8"));
  const pulls = event.pull_request
    ? [event.pull_request]
    : await api.request(`repos/${repo}/pulls?state=open&per_page=100`, { paginate: true });
  let failed = 0;
  for (const pr of pulls) {
    try {
      const result = await check(api, repo, pr);
      if (result) console.log(`#${pr.number} ${result.sha.slice(0, 7)}: ${result.state}`);
    } catch (error) {
      // One unreadable fork must not stop the sweep for the others.
      failed += 1;
      console.error(`::error::#${pr.number}: ${String(error.message).replace(/[\r\n]/g, " ")}`);
    }
  }
  if (failed) throw Error(`${failed} pull request(s) could not be checked`);
}

if (
  process.argv[1] &&
  import.meta.url === pathToFileURL(resolve(process.argv[1])).href
) {
  main().catch((error) => {
    console.error(`::error::${String(error.message).replace(/[\r\n]/g, " ")}`);
    process.exitCode = 1;
  });
}
