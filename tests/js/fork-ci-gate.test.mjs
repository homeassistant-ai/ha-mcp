import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  gateLabel,
  gateMarker,
  main,
  requiredChecks,
  statusContext,
} from "../../.github/fork-ci-gate/gate.mjs";

const repo = "test/repo";
const headA = "abcdef1234567890";
const headB = "bbbbbb1234567890";
const gateBot = { login: "github-actions[bot]", type: "Bot" };

const pull = (extra = {}) => ({
  number: 7,
  state: "open",
  user: { login: "newcomer", type: "User" },
  author_association: "FIRST_TIME_CONTRIBUTOR",
  labels: [],
  base: { repo: { full_name: repo } },
  head: { sha: headA, ref: "fix/thing", repo: { full_name: "newcomer/repo" } },
  ...extra,
});
const withHead = (sha, extra = {}) => pull({ head: { ...pull().head, sha }, ...extra });

const run = (id, conclusion, status = "completed") => ({ id, status, conclusion });
const allChecks = (...runs) =>
  Object.fromEntries(requiredChecks.map((name) => [name, runs]));

// A GitHub that answers from the state it is given and records every write.
// `current` is what a fresh read of a pull request returns, which can differ
// from the event payload or the sweep's list.
class FakeGitHub {
  constructor({
    checks = {},
    checksBySha = {},
    upstream = [],
    comments = [],
    pulls = [],
    current = {},
    statuses = [],
    broken = [],
    labelGone = false,
    statusDown = false,
  } = {}) {
    Object.assign(this, {
      checks, checksBySha, upstream, comments, pulls, current, statuses, broken, labelGone, statusDown,
      writes: [],
      reads: [],
    });
  }
  request(path, { method = "GET", data } = {}) {
    if (method !== "GET") {
      if (path.includes("/statuses/") && this.statusDown)
        throw Object.assign(Error("GitHub POST failed (HTTP 502)"), { status: 502 });
      this.writes.push({ method, path, data });
      if (method === "DELETE" && this.labelGone)
        throw Object.assign(Error("GitHub DELETE failed (HTTP 404)"), { status: 404 });
      return {};
    }
    this.reads.push(path);
    const sha = path.split("/commits/")[1]?.split("/")[0];
    if (path.includes("/check-runs?")) {
      const name = new URLSearchParams(path.split("?")[1]).get("check_name");
      if (path.startsWith(`repos/${repo}/`))
        return { check_runs: name === "Fast Checks" ? this.upstream : [] };
      const fork = path.split("/")[1];
      if (this.broken.includes(fork)) throw Error("GitHub GET failed (HTTP 502)");
      return { check_runs: (this.checksBySha[sha] ?? this.checks)[name] ?? [] };
    }
    if (path.endsWith("/status")) return { statuses: this.statuses };
    if (path.includes("/comments?")) return this.comments;
    if (path.includes("/pulls?")) return this.pulls;
    const pr = /\/pulls\/(\d+)$/.exec(path);
    if (pr) return structuredClone(this.current[pr[1]] ?? this.listed[pr[1]]);
    throw Error(`unexpected read ${path}`);
  }
}

// The writes in short form: "label+", "label-", "comment+", "comment~",
// "status:<state>@<sha>".
const summary = (writes) =>
  writes.map(({ method, path, data }) => {
    if (path.endsWith("/labels")) return "label+";
    if (path.includes("/labels/")) return "label-";
    if (path.includes("/statuses/")) return `status:${data.state}@${path.split("/").at(-1).slice(0, 1)}`;
    return method === "POST" ? "comment+" : "comment~";
  });
const commentOf = (writes) => writes.find((w) => w.path.includes("/comments")).data.body;
const statusOf = (writes) => writes.find((w) => w.path.includes("/statuses/")).data;

async function runGate(api, event) {
  const listed = event.pull_request ? [event.pull_request] : api.pulls;
  api.listed = Object.fromEntries(listed.map((pr) => [pr.number, pr]));
  const dir = mkdtempSync(join(tmpdir(), "fork-ci-gate-"));
  const eventPath = join(dir, "event.json");
  writeFileSync(eventPath, JSON.stringify(event));
  await main({ api, env: { GITHUB_REPOSITORY: repo, GITHUB_EVENT_PATH: eventPath } });
  return api.writes;
}

test("a first pull request without fork CI is labeled, told how to run it, and marked failing", async () => {
  const writes = await runGate(new FakeGitHub(), { pull_request: pull() });
  assert.deepEqual(summary(writes), ["status:failure@a", "label+", "comment+"]);
  assert.deepEqual(writes[1].data, { labels: [gateLabel] });
  const body = commentOf(writes);
  assert.ok(body.startsWith(gateMarker));
  assert.match(body, /uv run lefthook install/);
  assert.match(body, /gh workflow run pr\.yml --repo newcomer\/repo --ref fix\/thing/);
  for (const name of requiredChecks) assert.ok(body.includes(`- ${name}: missing`), name);
  assert.equal(statusOf(writes).context, statusContext);
});

test("a first pull request whose fork CI passed gets a green status and no label or comment", async () => {
  const writes = await runGate(new FakeGitHub({ checks: allChecks(run(1, "success")) }), {
    pull_request: pull(),
  });
  assert.deepEqual(summary(writes), ["status:success@a"]);
});

test("a fork re-run that passed after a failure clears the label and says so", async () => {
  const api = new FakeGitHub({
    checks: allChecks(run(1, "failure"), run(2, "success")),
    comments: [{ id: 30, user: gateBot, body: `${gateMarker}\nold` }],
  });
  const writes = await runGate(api, { pull_request: pull({ labels: [{ name: gateLabel }] }) });
  assert.deepEqual(summary(writes), ["status:success@a", "label-", "comment~"]);
  assert.equal(writes[2].path, "repos/test/repo/issues/comments/30");
  assert.match(commentOf(writes), /CI passed on your fork for `abcdef1`/);
});

test("one failed fork check keeps the pull request labeled and names that check", async () => {
  const checks = allChecks(run(1, "success"));
  checks["Unit Tests"] = [run(2, "failure")];
  const writes = await runGate(new FakeGitHub({ checks }), { pull_request: pull() });
  assert.match(commentOf(writes), /- Unit Tests: failed/);
  assert.match(commentOf(writes), /- Fast Checks: passed/);
  assert.equal(statusOf(writes).state, "failure");
});

test("a fork run still in progress is reported as running, not as passed", async () => {
  const checks = allChecks(run(1, "success"));
  checks["Fast Checks"] = [run(2, null, "in_progress")];
  const writes = await runGate(new FakeGitHub({ checks }), { pull_request: pull() });
  assert.deepEqual(summary(writes), ["status:pending@a", "label+", "comment+"]);
  assert.match(commentOf(writes), /- Fast Checks: running/);
});

test("an unchanged result does not rewrite the comment or the status on every sweep", async () => {
  const first = await runGate(new FakeGitHub(), { pull_request: pull() });
  const again = new FakeGitHub({
    comments: [{ id: 31, user: gateBot, body: commentOf(first) }],
    statuses: [{ ...statusOf(first) }],
  });
  const writes = await runGate(again, { pull_request: pull({ labels: [{ name: gateLabel }] }) });
  assert.deepEqual(summary(writes), ["label+"]);
});

test("a push after a passing commit gets its own status, judged on the new head", async () => {
  const api = new FakeGitHub({
    checksBySha: { [headA]: allChecks(run(1, "success")), [headB]: {} },
    current: { 7: withHead(headB) },
  });
  // The event still describes head A.
  const writes = await runGate(api, { pull_request: pull() });
  assert.deepEqual(summary(writes), ["status:failure@b", "label+", "comment+"]);
});

test("a stale event that still shows the label does not stop the gate labeling an untested head", async () => {
  const api = new FakeGitHub({ current: { 7: pull() } });
  const writes = await runGate(api, { pull_request: pull({ labels: [{ name: gateLabel }] }) });
  assert.ok(summary(writes).includes("label+"));
});

test("a label another run already removed does not fail the gate", async () => {
  const api = new FakeGitHub({ checks: allChecks(run(1, "success")), labelGone: true });
  const writes = await runGate(api, { pull_request: pull({ labels: [{ name: gateLabel }] }) });
  assert.deepEqual(summary(writes), ["status:success@a", "label-"]);
});

test("a status write that fails keeps the label, so the next sweep tries again", async () => {
  const api = new FakeGitHub({
    upstream: [{ id: 6, status: "completed", started_at: "2026-12-11T00:00:00Z" }],
    statusDown: true,
  });
  await assert.rejects(
    runGate(api, { pull_request: pull({ labels: [{ name: gateLabel }] }) }),
    /could not be checked/,
  );
  assert.ok(!summary(api.writes).includes("label-"));
});

test("a contributor's comment carrying the marker is not taken for the gate's own", async () => {
  const api = new FakeGitHub({
    comments: [{ id: 32, user: { login: "newcomer", type: "User" }, body: `${gateMarker}\nfake` }],
  });
  const writes = await runGate(api, { pull_request: pull() });
  assert.deepEqual(summary(writes), ["status:failure@a", "label+", "comment+"]);
});

test("a commit whose runs a maintainer approved here drops the label, one still waiting does not", async () => {
  const waiting = new FakeGitHub({ upstream: [{ id: 5, status: "queued", started_at: null }] });
  const held = await runGate(waiting, { pull_request: pull() });
  assert.ok(summary(held).includes("label+"));

  const approved = new FakeGitHub({
    upstream: [{ id: 6, status: "in_progress", started_at: "2026-12-11T00:00:00Z" }],
    comments: [{ id: 33, user: gateBot, body: `${gateMarker}\nold` }],
  });
  const writes = await runGate(approved, { pull_request: pull({ labels: [{ name: gateLabel }] }) });
  assert.deepEqual(summary(writes), ["status:success@a", "label-", "comment~"]);
  assert.match(commentOf(writes), /no longer applies/);
});

test("a labeled pull request whose author has since had a pull request merged loses the label", async () => {
  const pr = pull({ author_association: "CONTRIBUTOR", labels: [{ name: gateLabel }] });
  const writes = await runGate(new FakeGitHub(), { pull_request: pr });
  assert.deepEqual(summary(writes), ["status:success@a", "label-"]);
});

test("one fork the sweep cannot read does not stop it for the others, and fails the run", async () => {
  const other = pull({ number: 9, head: { ...pull().head, repo: { full_name: "second/repo" } } });
  const api = new FakeGitHub({ pulls: [pull(), other], broken: ["newcomer"] });
  await assert.rejects(runGate(api, { schedule: "23,53 * * * *" }), /1 pull request\(s\) could not be checked/);
  assert.ok(api.writes.some((w) => w.path === "repos/test/repo/issues/9/labels"));
});

test("maintainers, returning contributors, branches of this repository and bots are not gated", async () => {
  const cases = [
    pull({ author_association: "MEMBER" }),
    pull({ author_association: "CONTRIBUTOR" }),
    pull({ head: { ...pull().head, repo: { full_name: repo } } }),
    pull({ user: { login: "renovate[bot]", type: "Bot" } }),
    pull({ head: { ...pull().head, repo: null } }),
  ];
  for (const pr of cases) {
    const api = new FakeGitHub();
    assert.deepEqual(await runGate(api, { pull_request: pr }), []);
    assert.deepEqual(api.reads, []);
  }
});

test("the scheduled sweep checks every open first pull request", async () => {
  const api = new FakeGitHub({
    pulls: [pull(), pull({ number: 8, author_association: "MEMBER" })],
  });
  const writes = await runGate(api, { schedule: "23,53 * * * *" });
  assert.ok(writes.length > 0);
  assert.ok(writes.every((w) => w.path.includes("/issues/7/") || w.path.includes("/statuses/")));
});
