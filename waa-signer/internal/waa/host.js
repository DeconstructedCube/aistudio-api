(() => {
  'use strict';
  const idleFrameMs = 1000 / 60;
  const hasLiveIdle = (st, queue) => queue.some(entry => st.entries.has(entry.handle));
  const cancelNextIdleIfEmpty = st => {
    if (!hasLiveIdle(st, st.nextQueue)) st.nextQueue.length = 0;
    if (st.nextTask && !hasLiveIdle(st, st.nextQueue) && !hasLiveIdle(st, st.curQueue)) {
      st.input.cancelTask(st.nextTask);
      st.nextTask = 0;
    }
    if (st.curTask && !hasLiveIdle(st, st.curQueue)) {
      st.input.cancelTask(st.curTask);
      st.curTask = 0;
      st.curQueue.length = 0;
    }
  };
  const runIdleEntry = (st, entry, timedOut, periodEnd) => {
    if (!st.entries.delete(entry.handle)) return;
    if (entry.timeoutTask) {
      st.input.cancelTask(entry.timeoutTask);
      entry.timeoutTask = 0;
    }
    cancelNextIdleIfEmpty(st);
    const previous = st.inIdle;
    st.inIdle = !timedOut;
    try {
      const deadline = timedOut ? 0 : (entry.timeout > 0 ? Math.min(periodEnd, entry.requested + entry.timeout) : periodEnd);
      entry.callback(st.domAPI.idleDeadline(timedOut, timedOut ? () => 0 : () => Math.max(0, Math.min(50, deadline - st.input.performanceNow()))));
    } finally {
      st.inIdle = previous;
    }
  };
  const scheduleNextIdle = st => {
    if (st.nextTask || (!hasLiveIdle(st, st.nextQueue) && !hasLiveIdle(st, st.curQueue))) return;
    st.nextTask = st.input.queueTask(idleFrameMs, () => {
      st.nextTask = 0;
      while (st.nextQueue.length > 0) st.curQueue.push(st.nextQueue.shift());
      if (hasLiveIdle(st, st.curQueue)) drainIdleQueue(st);
    });
  };
  const drainIdleQueue = st => {
    const periodEnd = st.input.preciseNow() + 50;
    st.draining = true;
    try {
      while (st.curQueue.length > 0) {
        const entry = st.curQueue.shift();
        if (!st.entries.has(entry.handle)) continue;
        const now = st.input.preciseNow();
        const timedOut = entry.timeout > 0 && now >= entry.requested + entry.timeout;
        if (!timedOut && now >= periodEnd) {
          st.curQueue.unshift(entry);
          scheduleNextIdle(st);
          break;
        }
        runIdleEntry(st, entry, timedOut, periodEnd);
      }
    } finally {
      st.draining = false;
      if (hasLiveIdle(st, st.nextQueue)) scheduleNextIdle(st);
    }
  };
  const scheduleCurrentIdle = st => {
    if (st.curTask || !hasLiveIdle(st, st.curQueue)) return;
    st.curTask = st.input.queueTask(1, () => {
      st.curTask = 0;
      drainIdleQueue(st);
    });
  };
  const ensureIdle = st => st.entries ? st : (st.entries = new Map(), st.curQueue = [], st.nextQueue = [], st);
  const reqIdle = (st, g, callback, options = {}) => {
    if (typeof callback !== 'function') throw new g.TypeError('Window.requestIdleCallback: Argument 1 is not callable.');
    ensureIdle(st);
    const rawTimeout = options && options.timeout !== undefined ? Number(options.timeout) : 0;
    const timeout = rawTimeout > 0 && Number.isFinite(rawTimeout) ? rawTimeout : 0;
    const handle = ++st.handle;
    const entry = { handle, callback, requested: st.input.preciseNow(), timeout, timeoutTask: 0 };
    st.entries.set(handle, entry);
    if (st.inIdle || st.draining) {
      st.nextQueue.push(entry);
    } else {
      st.curQueue.push(entry);
      scheduleCurrentIdle(st);
    }
    if (timeout > 0) {
      entry.timeoutTask = st.input.queueTask(timeout, () => {
        entry.timeoutTask = 0;
        if (!st.entries.has(handle)) return;
        runIdleEntry(st, entry, true, 0);
      });
    }
    return handle;
  };
  const cancelIdle = (st, handle) => {
    if (!st.entries) return;
    const entry = st.entries.get(handle);
    if (!entry) return;
    st.entries.delete(handle);
    if (entry.timeoutTask) {
      st.input.cancelTask(entry.timeoutTask);
      entry.timeoutTask = 0;
    }
    cancelNextIdleIfEmpty(st);
  };
  return (g, input) => {
    const makeRealmFn = input.makeRealmFn;
    const nativeSourceOf = input.nativeSource;
    const originalFunctionToString = g.Function.prototype.toString;
    g.Function.prototype.toString = makeRealmFn(g, 'toString', 0, 'toString', function toString() {
      const marked = nativeSourceOf(this);
      if (marked !== undefined) return marked;
      return originalFunctionToString.call(this);
    });
    const timers = input.timers;
    g.setTimeout = makeRealmFn(g, 'setTimeout', 2, 'setTimeout', timers.setTimeout);
    g.setInterval = makeRealmFn(g, 'setInterval', 2, 'setInterval', timers.setInterval);
    g.clearTimeout = makeRealmFn(g, 'clearTimeout', 1, 'clearTimeout', timers.clear);
    g.clearInterval = makeRealmFn(g, 'clearInterval', 1, 'clearInterval', timers.clear);
    const idleSt = { input, domAPI: null, handle: 0, inIdle: false, draining: false, curTask: 0, nextTask: 0, entries: null, curQueue: null, nextQueue: null };
    g.requestIdleCallback = makeRealmFn(g, 'requestIdleCallback', 1, 'requestIdleCallback', (cb, opts) => reqIdle(idleSt, g, cb, opts));
    g.cancelIdleCallback = makeRealmFn(g, 'cancelIdleCallback', 1, 'cancelIdleCallback', h => cancelIdle(idleSt, h));
    input.setTimeout = g.setTimeout;
    input.clearTimeout = g.clearTimeout;
    const domAPI = input.installDOM(g, input.shape, input.profile, input);
    idleSt.domAPI = domAPI;
    return domAPI;
  };
})()
