// Resolve both imported sessions and transport selections to the same clock keys.
export const TIME_SNAP_TICKS = Object.freeze({
  "1/4": 960,
  "1/8": 480,
  "1/16": 240,
  "1/32": 120,
  triplet: 320,
});
const divisions = Object.keys(TIME_SNAP_TICKS);
export function snapDivisionFor(value) {
  return divisions.find(division => division === value) ?? "1/16";
}

export function coordinate(value) {
  const n = typeof value === "string" ? Number(value) : value;
  return Number.isFinite(n) ? n : 0;
}

export function nodeStyle(node) {
  const width = coordinate(node.width);
  return `left:${coordinate(node.x)}px;top:${coordinate(node.y)}px;` +
    (width > 0 ? `width:${width}px;` : "");
}

export function drawEdges(svg, nodes, edges, visualSize) {
  const doc = svg.ownerDocument;
  const fragment = doc.createDocumentFragment();
  const byId = new Map(nodes.map(node => [node.id, node]));
  const sizes = new Map();
  function size(node) {
    if (!sizes.has(node)) sizes.set(node, visualSize(node));
    return sizes.get(node);
  }
  for (const edge of edges) {
    const from = byId.get(edge.fromNodeId);
    const to = byId.get(edge.toNodeId);
    if (!from || !to) continue;
    const x1 = coordinate(from.x) + coordinate(size(from).width);
    const y1 = coordinate(from.y) + coordinate(size(from).height) / 2;
    const x2 = coordinate(to.x);
    const y2 = coordinate(to.y) + coordinate(size(to).height) / 2;
    const mid = Math.max(60, Math.abs(x2 - x1) / 2);
    const path = doc.createElementNS("http://www.w3.org/2000/svg", "path");
    const type = typeof edge.type === "string" && /^[\w-]+$/.test(edge.type) ? edge.type : "default";
    path.setAttribute("class", "canvas-edge edge-" + type);
    path.setAttribute("d", `M ${x1} ${y1} C ${x1 + mid} ${y1}, ${x2 - mid} ${y2}, ${x2} ${y2}`);
    fragment.append(path);
  }
  svg.replaceChildren(fragment);
}

// Local backups may originate from a file picker or IndexedDB. Keep the
// original bytes and filename but never navigate to a user-supplied MIME type.
export function downloadLocalFile(file) {
  if (!(file instanceof Blob)) throw new TypeError("Local audio is unavailable.");
  const binary = new Blob([file], { type: "application/octet-stream" });
  const url = URL.createObjectURL(binary);
  try {
    // Only the browser's opaque identifier belongs in this path. Use the
    // dashboard origin for the rest, independent of the selected file.
    const prefix = `blob:${location.origin}/`;
    const id = url.slice(prefix.length);
    if (!url.startsWith(prefix) || !/^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i.test(id)) {
      throw new TypeError("Invalid local backup URL.");
    }
    const link = document.createElement("a");
    link.download = file.name || "recording.wav";
    link.href = prefix + encodeURIComponent(id);
    link.click();
  } finally {
    setTimeout(() => URL.revokeObjectURL(url), 30000);
  }
}
