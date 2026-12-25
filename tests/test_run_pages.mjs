import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";

const source = readFileSync(new URL("../src/myorch/ui/static/runpages.js", import.meta.url), "utf8");
const RunPages = runInNewContext(`${source}\nRunPages`, { AbortController });
const DetailReads = runInNewContext(`${source}\nDetailReads`);
const page = (id, next_cursor = null) => ({ runs: id ? [{ run_id: id }] : [], next_cursor });

test("a late page or error cannot overwrite a new filter", async () => {
  const pages = new RunPages();
  await pages.read("all", 0, () => page("a", "after-a"));
  let finish, fail;
  const slow = pages.read("all", 1, () => new Promise(resolve => { finish = resolve; }));
  const stale = pages.read("mine", 0, () => new Promise((_, reject) => { fail = reject; }));
  const latest = await pages.read("search", 0, cursor => {
    assert.equal(cursor, "");
    return page("result");
  });

  finish(page("old", "stale"));
  fail(new Error("stale"));
  assert.equal(await slow, undefined);
  assert.equal(await stale, undefined);
  assert.equal(latest.data.runs[0].run_id, "result");
  assert.equal(pages.starts.length, 1);
  assert.equal(pages.next, null);
});

test("detail reads bound concurrency and skip obsolete selections and stale errors", async () => {
  const shown = [], pending = [], wanted = new Set(["a", "b", "c", "d", "latest"]);
  const reads = new DetailReads(run => new Promise((resolve, reject) => {
    pending.push({ run, resolve, reject });
  }), (run, data, error) => shown.push([run, data, error]), run => wanted.has(run));
  const jobs = [...wanted].map(id => reads.read(id, id === "latest"));
  assert.equal(pending.length, 3);
  assert.equal(reads.read("b", true), jobs[1]);
  reads.read("b", true, true);
  reads.read("b", true, true);
  wanted.delete("a");
  wanted.delete("d");
  pending[0].resolve("old");
  pending[1].reject(new Error("stale"));
  pending[2].resolve("kept");
  await jobs[0];
  assert.deepEqual(pending.map(r => r.run), ["a", "b", "c", "latest", "b"]);
  pending[3].resolve("selected");
  pending[4].resolve("updated");
  await Promise.all(jobs);
  assert.deepEqual(shown, [["c", "kept", undefined], ["latest", "selected", undefined], ["b", "updated", undefined]]);
});

test("refresh retains the page anchor; an empty tail backs up until a valid page", async () => {
  const pages = new RunPages();
  await pages.read("all", 0, () => page("a", "after-a"));
  await pages.read("all", 1, () => page("b", "after-b"));
  await pages.read("all", 1, () => page("c"));
  const refresh = await pages.read("all", 0, cursor => {
    assert.equal(cursor, "after-b");
    return page("c");
  });
  assert.equal(refresh.reset, false);
  const visited = [];
  const back = await pages.read("all", 0, cursor => {
    visited.push(cursor);
    return cursor ? page(null) : page("new");
  });
  assert.deepEqual(visited, ["after-b", "after-a", ""]);
  assert.equal(back.reset, true);
  assert.equal(pages.starts.length, 1);
});
