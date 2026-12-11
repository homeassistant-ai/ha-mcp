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
} from "../../.github/fork-ci-gate/gate.mjs";

const repo = "test/repo";
const gateBot = { login: "github-actions[bot]", type: "Bot" };

const pull = (extra = {}) => ({
  number: 7,
  state: "open",
  user: { login: "newcomer", type: "User" },
  author_association: "FIRST_TIME_CONTRIBUTOR",
  labels: [],
  base: { repo: { full_name: repo } },
  head: {
    sha: "abcdef1234567890",
    ref: "fix/thing",
    repo: { full_name: "newcomer/repo" },
  },
  ...extra,
});

const run = (id, conclusion, status = "completed") => ({ id, status, conclusion });
const allChecks = (...runs) =>
  Object.fromEntries(requiredChecks.map((name) => [name, runs]));

// A GitHub that answers from `world` and records every write.
class FakeGitHub {
  constructor({ checks = {}, upstream = [], comments = [], pulls = [], broken = [] } = {}) {
    Object.assign(this, { checks, upstream, comments, pulls, broken, writes: [], reads: [] });
  }
  request(path, { method = "GET", data } = {}) {
    if (method !== "GET") {
      this.writes.push({ method, path, data });
      return {};
    }
    this.reads.push(path);
    if (path.includes("/check-runs?")) {
      const name = new URLSearchParams(path.split("?")[1]).get("check_name");
      if (path.startsWith(`repos/${repo}/commits/abcdef1234567890/`))
        return { check_runs: name === "Fast Checks" ? this.upstream : [] };
      const fork = path.split("/")[1];
      if (this.broken.includes(fork)) throw Error("GitHub GET failed (HTTP 502)");
      assert.ok(path.startsWith(`repos/${fork}/repo/commits/abcdef1234567890/`));
      return { check_runs: this.checks[name] ?? [] };
    }
    if (path.includes("/comments?")) return this.comments;
    if (path.includes("/pulls?")) return this.pulls;
    throw Error(`unexpected read ${path}`);
  }
}

async function runGate(api, event) {
  const dir = mkdtempSync(join(tmpdir(), "fork-ci-gate-"));
  const eventPath = join(dir, "event.json");
  writeFileSync(eventPath, JSON.stringify(event));
  await main({ api, env: { GITHUB_REPOSITORY: repo, GITHUB_EVENT_PATH: eventPath } });
  return api.writes;
}

test("a first pull request without fork CI is labeled and told how to run it", async () => {
  const writes = await runGate(new FakeGitHub(), { pull_request: pull() });
  assert.deepEqual(writes[0], {
    method: "POST",
    path: "repos/test/repo/issues/7/labels",
    data: { labels: [gateLabel] },
  });
  const body = writes[1].data.body;
  assert.equal(writes[1].path, "repos/test/repo/issues/7/comments");
  assert.ok(body.startsWith(gateMarker));
  assert.match(body, /uv run lefthook install/);
  assert.match(body, /gh workflow run pr\.yml --repo newcomer\/repo --ref fix\/thing/);
  for (const name of requiredChecks) assert.match(body, new RegExp(`- ${name.replace(/[()+]/g, "\\$&")}: missing`));
  assert.equal(writes.length, 2);
});

test("a first pull request whose fork CI passed gets no label and no comment", async () => {
  const writes = await runGate(new FakeGitHub({ checks: allChecks(run(1, "success")) }), {
    pull_request: pull(),
  });
  assert.deepEqual(writes, []);
});

test("a fork re-run that passed after a failure clears the label and says so", async () => {
  const api = new FakeGitHub({
    checks: allChecks(run(1, "failure"), run(2, "success")),
    comments: [{ id: 30, user: gateBot, body: `${gateMarker}\nold` }],
  });
  const writes = await runGate(api, { pull_request: pull({ labels: [{ name: gateLabel }] }) });
  assert.equal(writes[0].method, "DELETE");
  assert.equal(writes[0].path, `repos/test/repo/issues/7/labels/${encodeURIComponent(gateLabel)}`);
  assert.equal(writes[1].method, "PATCH");
  assert.equal(writes[1].path, "repos/test/repo/issues/comments/30");
  assert.match(writes[1].data.body, /CI passed on your fork for `abcdef1`/);
  assert.equal(writes.length, 2);
});

test("one failed fork check keeps the pull request labeled and names that check", async () => {
  const checks = allChecks(run(1, "success"));
  checks["Unit Tests"] = [run(2, "failure")];
  const writes = await runGate(new FakeGitHub({ checks }), { pull_request: pull() });
  assert.match(writes[1].data.body, /- Unit Tests: failed/);
  assert.match(writes[1].data.body, /- Fast Checks: passed/);
});

test("a fork run still in progress is reported as running, not as passed", async () => {
  const checks = allChecks(run(1, "success"));
  checks["Fast Checks"] = [run(2, null, "in_progress")];
  const writes = await runGate(new FakeGitHub({ checks }), { pull_request: pull() });
  assert.equal(writes[0].data.labels[0], gateLabel);
  assert.match(writes[1].data.body, /- Fast Checks: running/);
});

test("an unchanged result does not rewrite the comment on every sweep", async () => {
  const first = new FakeGitHub();
  const [, posted] = await runGate(first, { pull_request: pull() });
  const again = new FakeGitHub({
    comments: [{ id: 31, user: gateBot, body: posted.data.body }],
  });
  const writes = await runGate(again, { pull_request: pull({ labels: [{ name: gateLabel }] }) });
  assert.deepEqual(writes, []);
});

test("a contributor's comment carrying the marker is not taken for the gate's own", async () => {
  const api = new FakeGitHub({
    comments: [{ id: 32, user: { login: "newcomer", type: "User" }, body: `${gateMarker}\nfake` }],
  });
  const writes = await runGate(api, { pull_request: pull() });
  assert.equal(writes[1].method, "POST");
  assert.equal(writes[1].path, "repos/test/repo/issues/7/comments");
});

test("a commit whose runs a maintainer approved here drops the label, one still waiting does not", async () => {
  const waiting = new FakeGitHub({ upstream: [{ id: 5, status: "queued", started_at: null }] });
  const held = await runGate(waiting, { pull_request: pull() });
  assert.equal(held[0].data.labels[0], gateLabel);

  const approved = new FakeGitHub({
    upstream: [{ id: 6, status: "in_progress", started_at: "2026-12-11T00:00:00Z" }],
    comments: [{ id: 33, user: gateBot, body: `${gateMarker}\nold` }],
  });
  const writes = await runGate(approved, { pull_request: pull({ labels: [{ name: gateLabel }] }) });
  assert.equal(writes[0].method, "DELETE");
  assert.match(writes[1].data.body, /no longer applies/);
  assert.equal(writes.length, 2);
});

test("a labeled pull request whose author has since had a pull request merged loses the label", async () => {
  const pr = pull({ author_association: "CONTRIBUTOR", labels: [{ name: gateLabel }] });
  const writes = await runGate(new FakeGitHub(), { pull_request: pr });
  assert.deepEqual(writes.map((w) => w.method), ["DELETE"]);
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
  assert.deepEqual(
    [...new Set(writes.map((w) => w.path.split("/")[4]))],
    ["7"],
  );
});
