import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const source = readFileSync(new URL("../cloudflare-worker/src.js", import.meta.url), "utf8");
const { default: worker } = await import(`data:text/javascript,${encodeURIComponent(source)}`);
const interval = 300_000;
let now = Date.parse("2026-12-04T13:00:00Z");
const env = { SEAT_SCHEDULER_ENABLED: "true", GITHUB_REPOSITORY: "owner/repo", GITHUB_ACTIONS_TOKEN: "test" };
const requestId = () => `seat-check-${Math.floor(now / interval)}`;
const run = (scheduledTime = now, vars = env) => worker.scheduled({ cron: "*/5 * * * *", scheduledTime }, vars);
let runs = [];
let watches = { dune: { enabled: true, showtimes: { opening: { enabled: true } } } };
let dispatchStatus = 204;
let reminderStatus = 200;
let seatListStatus = 200;
const sent = [];
const paths = [];
const restore = { fetch: globalThis.fetch, now: Date.now, log: console.log, error: console.error };
Date.now = () => now;
console.log = console.error = () => {};
globalThis.fetch = async (url, options) => {
  const path = new URL(url).pathname;
  paths.push(path);
  if (path.endsWith("telegram-reminders.yml/runs")) {
    return Response.json({ workflow_runs: [{
      display_title: "Telegram remind weekly-2026-11-28", status: "completed", conclusion: "success",
    }] }, { status: reminderStatus });
  }
  if (path.endsWith("/contents/seat-watches.json")) {
    return Response.json({ content: Buffer.from(JSON.stringify({ watches })).toString("base64") });
  }
  if (path.endsWith("check-seat-watches.yml/runs")) {
    return Response.json({ workflow_runs: runs }, { status: seatListStatus });
  }
  if (path.endsWith("check-seat-watches.yml/dispatches")) {
    assert.equal(options.method, "POST");
    sent.push(JSON.parse(options.body));
    return new Response(null, { status: dispatchStatus });
  }
  throw Error(`Unexpected request: ${path}`);
};

try {
  await run();
  assert.deepEqual(sent.pop(), {
    ref: "main",
    inputs: { operation: "scan", watch_id: "", payload: "{}", request_id: requestId(), chat_id: "" },
  });
  runs = [{ display_title: `Seat check ${requestId()}`, status: "completed", conclusion: "success" }];
  await run();
  assert.equal(sent.length, 0, "Retry of successful slot does not dispatch");
  now += interval;
  await run();
  assert.equal(sent.pop().inputs.request_id, requestId(), "Next five-minute slot dispatches");
  runs = [{ display_title: "Manual seat edit", status: "queued" }];
  await run();
  assert.equal(sent.length, 0, "Do not replace queued manual work");
  runs = [{ display_title: `Seat check ${requestId()}`, status: "completed", conclusion: "failure" }];
  await run();
  assert.equal(sent.pop().inputs.request_id, requestId(), "Failed current slot can retry");
  paths.length = 0;
  await run(now - interval);
  await run(now, { ...env, SEAT_SCHEDULER_ENABLED: "false" });
  assert.ok(!paths.some((path) => path.includes("seat")), "No seat requests on stale or disabled events");
  watches.dune.showtimes.opening.enabled = false;
  paths.length = 0;
  await run();
  assert.ok(!paths.some((path) => path.includes("/actions/workflows/check-seat-watches")), "Idle watches do not use a runner");
  watches.dune.showtimes.opening.enabled = true;
  dispatchStatus = 503;
  await assert.rejects(run(), /seat-watch dispatch failed/);
  sent.pop();
  dispatchStatus = 204;
  seatListStatus = 503;
  await assert.rejects(run(), /seat workflow runs: HTTP 503/);
  assert.equal(sent.length, 0);
  seatListStatus = 200;
  reminderStatus = 503;
  await assert.rejects(run(), /weekly reminder runs: HTTP 503/);
  assert.equal(sent.pop().inputs.request_id, requestId(), "A reminder failure does not stop the seat check");
} finally {
  globalThis.fetch = restore.fetch;
  Date.now = restore.now;
  console.log = restore.log;
  console.error = restore.error;
}
console.log("Seat timer: five-minute slots, failed retry, busy and idle skips, and independent reminder passed");
