import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const source = await readFile(new URL("./src.js", import.meta.url), "utf8");
const { default: worker } = await import("data:text/javascript;base64," + Buffer.from(source).toString("base64"));
const interval = 5 * 60 * 1000;
const now = Date.parse("2026-12-08T16:35:25Z");
const requestId = "seat-check-" + Math.floor(now / interval);
const currentTitle = "Seat check " + requestId;

test("seat cron ignores orphaned queue entries without cancelling them", async () => {
  const originalNow = Date.now;
  const originalFetch = globalThis.fetch;
  const run = (status, minutesAgo, display_title = "Check Cineplex seat watches", conclusion = null) =>
    ({ status, display_title, conclusion, created_at: new Date(now - minutesAgo * 60_000).toISOString() });
  const cases = [
    ["orphaned generic dispatch", [run("queued", 21 * 60)], 1],
    ["orphaned queued fallback", [{ ...run("queued", 60), event: "schedule" }], 1],
    ["recent user command", [run("queued", 2)], 0],
    ["grace boundary", [run("queued", 15)], 0],
    ["past grace boundary", [run("queued", 16)], 1],
    ["old but running", [run("in_progress", 60)], 0],
    ["current slot pending", [run("queued", 0, currentTitle)], 0],
    ["current slot succeeded", [run("completed", 0, currentTitle, "success")], 0],
    ["current slot failed to start", [run("completed", 0, currentTitle, "startup_failure")], 1],
  ];
  try {
    Date.now = () => now;
    for (const [name, runs, expected] of cases) {
      const inputs = [];
      globalThis.fetch = async (url, options) => {
        if (url.includes("/contents/seat-watches.json?")) {
          const config = { watches: { dune: { enabled: true, showtimes: { one: { enabled: true } } } } };
          return Response.json({ content: Buffer.from(JSON.stringify(config)).toString("base64") });
        }
        if (url.includes("/telegram-reminders.yml/runs?")) {
          return Response.json({ workflow_runs: [{ display_title: "Telegram remind weekly-2026-12-05", status: "completed", conclusion: "success" }] });
        }
        if (url.includes("/check-seat-watches.yml/runs?")) return Response.json({ workflow_runs: runs });
        assert.match(url, /\/check-seat-watches\.yml\/dispatches$/);
        assert.equal(options.method, "POST");
        inputs.push(JSON.parse(options.body).inputs);
        return new Response(null, { status: 204 });
      };
      await worker.scheduled({ cron: "*/5 * * * *", scheduledTime: now }, {
        GITHUB_REPOSITORY: "ettersAy/cplex-watcher", GITHUB_ACTIONS_TOKEN: "fixture", SEAT_SCHEDULER_ENABLED: "true",
      });
      assert.deepEqual(inputs.map(({ operation, request_id }) => [operation, request_id]),
        expected ? [["scan", requestId]] : [], name);
    }
  } finally {
    Date.now = originalNow;
    globalThis.fetch = originalFetch;
  }
});
