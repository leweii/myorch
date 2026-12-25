"use strict";

// A foreground selection jumps ahead of queued tree/panel work. Updates during a read
// invalidate that reply and coalesce into one follow-up instead of racing it.
class DetailReads {
  jobs = new Map();
  queue = [];
  active = 0;

  constructor(fetchDetail, apply, wanted) {
    this.fetchDetail = fetchDetail;
    this.apply = apply;
    this.wanted = wanted;
  }

  read(run, foreground, refresh = false) {
    const pending = this.jobs.get(run);
    if (pending) {
      if (pending.started && refresh) pending.dirty = true;
      if (!pending.started && foreground) {
        this.queue.splice(this.queue.indexOf(pending), 1);
        this.queue.unshift(pending);
      }
      return pending.done;
    }
    const job = { run };
    job.done = new Promise((resolve) => { job.resolve = resolve; });
    this.jobs.set(run, job);
    if (foreground) this.queue.unshift(job);
    else this.queue.push(job);
    this.drain();
    return job.done;
  }

  drain() {
    while (this.active < 3 && this.queue.length) this.start(this.queue.shift());
  }

  async start(job) {
    const { run } = job;
    this.active++;
    job.started = true;
    try {
      while (this.wanted(run)) {
        job.dirty = false;
        let data, error;
        try { data = await this.fetchDetail(run); }
        catch (e) { error = e; }
        if (job.dirty) continue;
        if (this.wanted(run)) this.apply(run, data, error);
        break;
      }
    } finally {
      this.jobs.delete(run);
      job.resolve();
      this.active--;
      this.drain();
    }
  }
}

// Keep only page starts, not stale rows. A refresh uses the same anchor, even after new runs arrive.
class RunPages {
  starts = [""];
  filters = "";
  next = null;
  request = null;

  async read(filters, move, fetchPage) {
    const changed = filters !== this.filters;
    if (!changed && !move && this.request) return;
    this.request?.abort();
    const request = this.request = new AbortController();
    if (changed) {
      this.filters = filters;
      this.starts = [""];
      this.next = null;
    }
    const starts = [...this.starts];
    if (!changed && move > 0 && this.next) starts.push(this.next);
    if (!changed && move < 0 && starts.length > 1) starts.pop();
    try {
      while (true) {
        const data = await fetchPage(starts.at(-1), request.signal);
        if (request.signal.aborted) return;
        if (data.runs.length || starts.length === 1) {
          const reset = changed || starts.length !== this.starts.length;
          this.starts = starts;
          this.next = data.next_cursor;
          return { data, reset };
        }
        starts.pop();  // the last matches were removed or stopped running
      }
    } catch (e) {
      if (!request.signal.aborted) throw e;
    } finally {
      if (this.request === request) this.request = null;
    }
  }
}
