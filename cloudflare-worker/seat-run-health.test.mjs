import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const source = await readFile(new URL("./src.js", import.meta.url), "utf8");
const { seatRunIssue, checkSeatRunHealth } = await import("data:text/javascript;base64," +
  Buffer.from(source + "\nexport { seatRunIssue, checkSeatRunHealth };").toString("base64"));
const now = Date.parse("2026-12-12T07:10:00Z");
const before = (minutes) => new Date(now - minutes * 60_000).toISOString();
const run = (id, status, age, more = {}) => ({
  id, run_number: id, run_attempt: 1, status, created_at: before(age), updated_at: before(age), ...more,
});

test("normal runs get time to finish; slow, queued and failed runs are detected", () => {
  for (const [fixture, expected] of [
    [run(1, "queued", 4.99), null],
    [run(2, "queued", 5), "queued"],
    [run(3, "in_progress", 10, { run_started_at: before(2.99) }), null],
    [run(4, "in_progress", 10, { run_started_at: before(3) }), "running"],
    [run(5, "completed", 1, { conclusion: "failure" }), "failure"],
    [run(6, "completed", 1, { conclusion: "success" }), null],
  ]) assert.equal(seatRunIssue(fixture, now)?.[0] ?? null, expected);
});

test("keeps the existing alert deduplication and sends new issues once", async () => {
  const saved = new Map(), messages = [];
  const originalNow = Date.now, originalFetch = globalThis.fetch;
  try {
    Date.now = () => now;
    globalThis.fetch = async (url, options) => {
      if (url.includes("api.telegram.org")) {
        messages.push(JSON.parse(options.body));
        return Response.json({ ok: true });
      }
      if (url.includes("/contents/state.json?")) return Response.json({
        content: Buffer.from(JSON.stringify({ seatWatcherRunAlerts: ["1:1:queued"] })).toString("base64"),
      });
      return Response.json({ workflow_runs: url.includes("&status=queued")
        ? [run(1, "queued", 15), run(2, "queued", 7)]
        : [run(3, "completed", 1, { conclusion: "failure" })] });
    };
    const env = {
      GITHUB_REPOSITORY: "ettersAy/cplex-watcher", GITHUB_ACTIONS_TOKEN: "test",
      TELEGRAM_BOT_TOKEN: "test", ADMIN_CHAT_ID: "owner",
      SEAT_HEALTH_KV: { get: async k => saved.has(k) ? JSON.parse(saved.get(k)) : null,
        put: async (k, v) => { saved.set(k, v); } },
    };
    await checkSeatRunHealth(env);
    await checkSeatRunHealth(env);
    assert.equal(messages.length, 1);
    assert.equal(messages[0].chat_id, "owner");
    assert.doesNotMatch(messages[0].text, /runs\/1\b/);
    assert.match(messages[0].text, /runs\/2\b/);
    assert.match(messages[0].text, /runs\/3\b/);
    assert.equal(JSON.parse(saved.get("seat-health:v1:last-check")).alerts, 0);
  } finally {
    Date.now = originalNow;
    globalThis.fetch = originalFetch;
  }
});
