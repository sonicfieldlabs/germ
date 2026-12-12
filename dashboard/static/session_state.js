// The File lives only in this browser. Session JSON contains an opaque lookup
// key and provenance, never a temporary blob URL or the audio bytes.
export function serializedAsset({ file, objectUrl, localState, ...asset }) {
  if (!asset.localOnly && !asset.storageUri?.startsWith?.("blob:")) return asset;
  const metadata = { ...asset.metadata };
  if (metadata.output_audio_path?.startsWith?.("blob:")) delete metadata.output_audio_path;
  return { ...asset, localOnly: !asset.audioPath, metadata, storageUri: asset.audioPath || "" };
}

export function audioStore(scope, storage = globalThis.indexedDB) {
  let database;
  function open() {
    if (!database) database = new Promise((resolve, reject) => {
      const req = storage.open("germ-audio:" + scope, 1);
      req.onupgradeneeded = () => {
        req.result.createObjectStore("files");
        req.result.createObjectStore("index");
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    }).catch(error => { database = null; throw error; });
    return database;
  }
  async function transaction(mode, operation) {
    const db = await open();
    return new Promise((resolve, reject) => {
      const tx = db.transaction(["files", "index"], mode);
      tx.onabort = () => reject(tx.error || new Error("Audio storage aborted"));
      try {
        const req = operation(tx.objectStore("files"), tx.objectStore("index"));
        // A successful request alone doesn't mean the transaction committed.
        tx.oncomplete = () => resolve(req.result);
      } catch (error) {
        tx.abort();
        reject(error);
      }
    });
  }
  return {
    save: (id, file, origin, metadata) => transaction("readwrite", (files, index) => {
      files.add(file, id);
      return index.add({ id, name: file.name, origin, metadata, size: file.size, time: Date.now() }, id);
    }),
    read: id => transaction("readonly", files => files.get(id)),
    list: () => transaction("readonly", (_, index) => index.getAll()),
    remove: id => transaction("readwrite", (files, index) => {
      files.delete(id);
      return index.delete(id);
    }),
  };
}

export function validGraph(graph) {
  if (!Array.isArray(graph?.nodes) || !Array.isArray(graph.assets)) return false;
  for (const items of [graph.nodes, graph.assets]) {
    if (items.some(item => typeof item?.id !== "string" || !item.id) ||
        new Set(items.map(item => item.id)).size !== items.length) return false;
  }
  const records = items => items == null || (Array.isArray(items) &&
    items.every(row => row && typeof row === "object" && !Array.isArray(row)));
  return graph.nodes.every(node => typeof node.type === "string" && node.type &&
      (node.type !== "sound" || (typeof node.assetId === "string" && node.assetId))) &&
    records(graph.edges) && records(graph.candidates);
}

export function sessionKey({ createdAt, ...state }) {
  // createdAt is stamped on every serialization, including an unchanged render.
  return JSON.stringify(state);
}

// Serialize PUT and DELETE together. Drop superseded pending edits. A conflict
// pauses mirroring until the user explicitly reloads the shared session.
export function sessionWriter(api, clientId, initialRevision, initialKey, onChange) {
  let revision = initialRevision, saved = initialKey, next, running, inFlight, conflict = false;
  async function drain() {
    while (next !== undefined && !conflict) {
      const { payload, key, clear } = next;
      next = undefined;
      if (key === saved && !clear) continue;
      inFlight = key;
      try {
        const result = !clear
          ? await api("/sessions/current", {
              method: "PUT", body: JSON.stringify({ graph: JSON.parse(payload), client_id: clientId, expected_revision: revision }),
            })
          : await api("/sessions/current?expected_revision=" + encodeURIComponent(revision), { method: "DELETE" });
        if (!result.revision) throw new Error("Shared session revision unavailable");
        revision = result.revision;
        saved = key;
        inFlight = undefined;
        onChange(null, clear);
      } catch (error) {
        inFlight = undefined;
        conflict = error.status === 409;
        onChange(error);
      }
    }
  }
  function schedule() {
    if (!running) running = drain().finally(() => {
      running = null;
      if (next && !conflict) schedule();
    });
    return running;
  }
  function enqueue(graph, clear = false) {
    if (conflict) return;
    // Snapshot mutable node parameters now, before another write can finish.
    next = { payload: JSON.stringify(graph), key: sessionKey(graph), clear };
    return schedule();
  }
  return {
    enqueue,
    get revision() { return revision; },
    get blocked() { return conflict; },
    get busy() { return !!running; },
    matches: graph => inFlight === undefined && sessionKey(graph) === saved,
  };
}
