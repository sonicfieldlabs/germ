// Pin the owner for this page. A workspace switch requires a fresh page, never
// replay an edit or grant playback against a newly discovered workspace.
const owners = new Map();

export function workspaceOwner(base = location.origin) {
  const url = new URL(base, location.href);
  const root = url.href.replace(/\/$/, "");
  if (!owners.has(root)) {
    const pending = fetch(root + "/owner/identity", {
      cache: "no-store", redirect: "error", signal: AbortSignal.timeout(5000),
    }).then(async response => {
      if (!response.ok) throw new Error("Cannot identify GERM workspace");
      const owner = await response.json();
      if (owner.owner !== "germ" || !["legacy", "workspace"].includes(owner.mode) ||
          (owner.mode === "workspace" && !(owner.workspace_id && owner.generation && owner.binding))) {
        throw new Error("Invalid GERM workspace identity");
      }
      return owner;
    }).catch(error => {
      owners.delete(root);
      throw error;
    });
    owners.set(root, pending);
  }
  return owners.get(root);
}

export async function workspaceFetch(base, path, options = {}) {
  if (["GET", "HEAD", "OPTIONS"].includes((options.method || "GET").toUpperCase())) {
    return fetch(base + path, options);
  }
  const owner = await workspaceOwner(base);
  const headers = new Headers(options.headers);
  if (owner.mode === "workspace") {
    headers.set("X-Khipu-Workspace", owner.workspace_id);
    headers.set("X-Khipu-Generation", owner.generation);
    headers.set("X-Khipu-Binding", owner.binding);
  }
  return fetch(base + path, { ...options, headers, redirect: "error" });
}
