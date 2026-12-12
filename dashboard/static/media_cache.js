// One LRU for decoded PCM, wavetable samples and offscreen pixel surfaces.
// Owners of playing buffers keep their own references across eviction.
export function mediaBudget(maxBytes, maxEntries = 256) {
  const recent = new Map();
  let bytes = 0;
  function drop(entry) {
    if (!entry || !recent.delete(entry)) return;
    bytes -= entry.bytes;
    entry.forget();
  }
  function scope(maxItems) {
    const entries = new Map();
    function touch(key, entry) {
      entries.delete(key);
      entries.set(key, entry);
      recent.delete(entry);
      recent.set(entry, true);
    }
    return {
      has: key => entries.has(key),
      get(key) {
        const entry = entries.get(key);
        if (entry) touch(key, entry);
        return entry?.value;
      },
      set(key, value, size = value.byteLength ?? value.length * value.numberOfChannels * 4) {
        drop(entries.get(key));
        if (!Number.isSafeInteger(size) || size < 0 || size > maxBytes) return;
        const entry = { value, bytes: size, forget: () => entries.delete(key) };
        bytes += size;
        touch(key, entry);
        while (entries.size > maxItems) drop(entries.values().next().value);
        while (bytes > maxBytes || recent.size > maxEntries) drop(recent.keys().next().value);
      },
      delete: key => drop(entries.get(key)),
      clear: () => entries.forEach(drop),
    };
  }
  return { scope, get bytes() { return bytes; }, get size() { return recent.size; } };
}

// Admit only a few concurrent decodes. Queue paths, never whole source files.
export function mediaQueue(load, { cache, concurrency = 3 } = {}) {
  const pending = new Map();
  const queue = [];
  let running = 0;
  function pump() {
    while (running < concurrency && queue.length) {
      const { key, resolve } = queue.shift();
      running++;
      Promise.resolve().then(() => load(key)).then(value => {
        if (value) cache?.set(key, value);
        return value;
      }).catch(() => null).then(value => {
        pending.delete(key);
        running--;
        resolve(value);
        pump();
      });
    }
  }
  return function request(key) {
    if (!key) return Promise.resolve(null);
    if (cache?.has(key)) return Promise.resolve(cache.get(key));
    if (!pending.has(key)) {
      pending.set(key, new Promise(resolve => queue.push({ key, resolve })));
      pump();
    }
    return pending.get(key);
  };
}
