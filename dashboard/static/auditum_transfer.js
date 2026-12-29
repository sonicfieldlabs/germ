import { workspaceFetch, workspaceOwner } from "./workspace_client.js";

let sessionBearerToken = "";
let inspectorState = null;
let inspectorRefs = null;
let inspectSeq = 0;

const VALID_MODES = ["prompt", "sound", "both"];

function el(tag, className = "", text = null) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== null && text !== undefined) node.textContent = String(text);
  return node;
}

function isAuditumFile(file) {
  if (!file) return false;
  const name = String(file.name || "").toLowerCase();
  return name.endsWith(".auditum") || name.endsWith(".json");
}

function badgeTone(status, positiveSet, warnSet) {
  const key = String(status || "").toLowerCase();
  if (positiveSet.has(key)) return "is-ok";
  if (warnSet.has(key)) return "is-warn";
  return "is-bad";
}

async function buildOwnerHeaders(base, extra = {}) {
  const headers = new Headers(extra);
  const owner = await workspaceOwner(base);
  if (owner.mode === "workspace") {
    headers.set("X-Khipu-Workspace", owner.workspace_id);
    headers.set("X-Khipu-Generation", owner.generation);
    headers.set("X-Khipu-Binding", owner.binding);
  }
  if (sessionBearerToken.trim()) {
    headers.set("Authorization", `Bearer ${sessionBearerToken.trim()}`);
  }
  return headers;
}

async function readErrorDetail(response) {
  try {
    const data = await response.json();
    if (typeof data?.detail === "string" && data.detail.trim()) return data.detail.trim();
  } catch {
    // Fall back to status text below.
  }
  return `${response.status} ${response.statusText || "Request failed"}`.trim();
}

function makeFact(label, value, titleText = "") {
  const wrap = el("div", "auditum-fact");
  wrap.appendChild(el("dt", "", label));
  const dd = el("dd", "", value || "—");
  if (titleText) dd.title = titleText;
  wrap.appendChild(dd);
  return wrap;
}

function shortHash(value) {
  const str = String(value || "");
  if (str.length <= 24) return str;
  return `${str.slice(0, 17)}…${str.slice(-6)}`;
}

function renderSectionList(container, heading, items, formatter) {
  if (!Array.isArray(items) || !items.length) return;
  const section = el("section", "auditum-section");
  section.appendChild(el("h3", "auditum-section-title", heading));
  const list = el("ul", "auditum-list");
  for (const item of items) {
    const li = el("li", "auditum-list-item");
    formatter(li, item);
    list.appendChild(li);
  }
  section.appendChild(list);
  container.appendChild(section);
}

function renderInspector(refs) {
  const body = refs.body;
  body.replaceChildren();
  const state = inspectorState;
  if (!state) {
    body.appendChild(el("p", "auditum-empty", "Load a .auditum archive or collection JSON to inspect its context."));
    return;
  }

  if (state.authRequired) {
    const card = el("div", "auditum-auth-card");
    card.appendChild(el("strong", "", "Owner token required"));
    card.appendChild(
      el(
        "p",
        "auditum-muted",
        "Enter GERM_AUTH_TOKEN for this browser tab only (never persisted to storage) and retry.",
      ),
    );
    const row = el("div", "auditum-auth-row");
    const input = document.createElement("input");
    input.type = "password";
    input.autocomplete = "off";
    input.placeholder = "Bearer token";
    input.value = sessionBearerToken;
    input.setAttribute("aria-label", "GERM owner bearer token");
    const retryBtn = el("button", "auditum-primary-btn", "Retry");
    retryBtn.type = "button";
    retryBtn.addEventListener("click", async () => {
      sessionBearerToken = input.value;
      if (state.retryAction) await state.retryAction();
    });
    row.append(input, retryBtn);
    card.appendChild(row);
    body.appendChild(card);
  }

  if (state.error) {
    body.appendChild(el("div", "auditum-error-banner", state.error));
  }

  const data = state.data;
  if (!data) {
    if (!state.authRequired && !state.error) {
      body.appendChild(el("p", "auditum-empty", "Inspecting archive…"));
    }
    return;
  }

  const badges = el("div", "auditum-badges");
  const kindLabel = data.kind === "collection"
    ? `collection · ${data.collection_kind || "weave"}`
    : `archive · ${data.projection || "unknown"}`;
  badges.appendChild(el("span", "auditum-badge is-neutral", kindLabel));

  const polStatus = data.policy_conformance?.status || "none";
  const polBadge = el(
    "span",
    `auditum-badge ${badgeTone(polStatus, new Set(["conformant", "none"]), new Set(["partial"]))}`,
    `policy: ${polStatus}`,
  );
  badges.appendChild(polBadge);

  const audioAuthorized = Boolean(data.audio_authorized);
  const audioText = audioAuthorized
    ? "audio: authorized"
    : data.kind === "collection"
      ? "audio: prompt-only"
      : `audio: locked`;
  const audioBadge = el(
    "span",
    `auditum-badge ${audioAuthorized ? "is-ok" : data.kind === "collection" ? "is-neutral" : "is-warn"}`,
    audioText,
  );
  audioBadge.title = data.audio_auth_reason || "";
  badges.appendChild(audioBadge);
  body.appendChild(badges);

  const facts = el("dl", "auditum-facts");
  if (data.genesis_id) {
    facts.appendChild(makeFact("genesis_id", shortHash(data.genesis_id), data.genesis_id));
  }
  if (data.collection_id) {
    facts.appendChild(makeFact("collection_id", data.collection_id, data.collection_id));
  }
  if (data.missing_member_policy) {
    facts.appendChild(makeFact("missing_member_policy", data.missing_member_policy));
  }
  if (Array.isArray(data.profiles) && data.profiles.length) {
    facts.appendChild(makeFact("profiles", data.profiles.join(", ")));
  }
  if (Array.isArray(data.orientation_sha256s) && data.orientation_sha256s.length) {
    const firstOri = data.orientation_sha256s[0];
    facts.appendChild(
      makeFact(
        "orientation_sha256",
        data.orientation_sha256s.length > 1
          ? `${shortHash(firstOri)} (+${data.orientation_sha256s.length - 1})`
          : shortHash(firstOri),
        data.orientation_sha256s.join("\n"),
      ),
    );
  }
  facts.appendChild(makeFact("audio status", data.audio_auth_reason || (audioAuthorized ? "authorized" : "unavailable")));
  if (Array.isArray(data.media_statuses) && data.media_statuses.length) {
    facts.appendChild(makeFact("media entries", data.media_statuses.join(", ")));
  }
  body.appendChild(facts);

  renderSectionList(body, "Mode Frame", data.mode_frames, (li, frame) => {
    const parts = [frame.family, frame.mode_id, frame.role].filter(Boolean);
    li.appendChild(el("strong", "", parts.join(" · ")));
    if (Array.isArray(frame.submodes) && frame.submodes.length) {
      li.appendChild(el("span", "auditum-muted", ` (${frame.submodes.join(", ")})`));
    }
  });

  renderSectionList(body, "Tiers & Events", data.tiers, (li, tier) => {
    const title = tier.category ? `${tier.name} [${tier.category}]` : tier.name;
    li.appendChild(el("strong", "", title || "tier"));
    if (Array.isArray(tier.labels) && tier.labels.length) {
      li.appendChild(el("span", "auditum-muted", `: ${tier.labels.join(", ")}`));
    }
  });

  renderSectionList(body, "Disputes", data.disputes, (li, dispute) => {
    const head = [dispute.status || "open", dispute.subject].filter(Boolean).join(" · ");
    li.appendChild(el("strong", "", head));
    if (dispute.note) li.appendChild(el("span", "auditum-muted", ` — ${dispute.note}`));
    if (dispute.resolution_note) {
      li.appendChild(el("span", "auditum-muted", ` (resolution: ${dispute.resolution_note})`));
    }
  });

  renderSectionList(body, "Absences", data.absences, (li, absence) => {
    const text = [absence.status, shortHash(absence.genesis_id), absence.absence_reason]
      .filter(Boolean)
      .join(" · ");
    li.appendChild(el("span", "", text));
  });

  renderSectionList(body, "Coded Silence", data.coded_silence_cues, (li, cue) => {
    const label = [cue.kind, cue.decision_outcome || cue.role || cue.relation_type, cue.summary || cue.note]
      .filter(Boolean)
      .join(" · ");
    li.appendChild(el("span", "", label));
  });

  // Mode selector (prompt | sound | both)
  const modeSection = el("section", "auditum-section");
  modeSection.appendChild(el("h3", "auditum-section-title", "Import mode"));
  const modeRow = el("div", "auditum-mode-row");
  modeRow.setAttribute("role", "group");
  modeRow.setAttribute("aria-label", "Auditum import mode");
  for (const mode of VALID_MODES) {
    const btn = el("button", `auditum-mode-btn${state.selectedMode === mode ? " is-active" : ""}`, mode);
    btn.type = "button";
    const blocked = mode !== "prompt" && (!audioAuthorized || data.kind === "collection");
    btn.disabled = blocked;
    if (blocked) {
      btn.title = data.kind === "collection"
        ? "Collections carry no embedded audio"
        : (data.audio_auth_reason || "Audio import is not authorized");
    }
    btn.addEventListener("click", () => {
      state.selectedMode = mode;
      renderInspector(refs);
    });
    modeRow.appendChild(btn);
  }
  modeSection.appendChild(modeRow);
  body.appendChild(modeSection);

  // Derived prompt preview
  const contract = data.prompt_contract;
  const promptSection = el("section", "auditum-section");
  promptSection.appendChild(el("h3", "auditum-section-title", "Derived prompt contract (untrusted observation)"));
  const textarea = document.createElement("textarea");
  textarea.className = "auditum-prompt-preview";
  textarea.rows = 4;
  textarea.value = state.editedPrompt ?? String(contract?.prompt || "");
  textarea.placeholder = "No textual listening context extracted.";
  textarea.setAttribute("aria-label", "Derived Auditum prompt preview");
  textarea.addEventListener("input", () => {
    state.editedPrompt = textarea.value;
  });
  promptSection.appendChild(textarea);
  body.appendChild(promptSection);

  if (data.import_result?.job_id) {
    const importedBanner = el(
      "div",
      "auditum-ok-banner",
      `Imported audio job ${data.import_result.job_id} (${(data.import_result.audio_files || []).length} file(s)).`,
    );
    body.appendChild(importedBanner);
  }

  const actions = el("div", "auditum-actions");
  if (state.selectedMode === "prompt" || state.selectedMode === "both") {
    const applyPromptBtn = el("button", "auditum-primary-btn", "Send prompt to Chamber");
    applyPromptBtn.type = "button";
    applyPromptBtn.disabled = !contract;
    applyPromptBtn.addEventListener("click", () => {
      if (!contract || !refs.onApplyPrompt) return;
      const text = state.editedPrompt ?? String(contract.prompt || "");
      refs.onApplyPrompt({ ...contract, prompt: text });
      refs.closeModal();
    });
    actions.appendChild(applyPromptBtn);
  }
  if (state.selectedMode === "sound" || state.selectedMode === "both") {
    const importBtn = el(
      "button",
      state.selectedMode === "sound" ? "auditum-primary-btn" : "auditum-secondary-btn",
      state.busy ? "Importing…" : `Import (${state.selectedMode})`,
    );
    importBtn.type = "button";
    importBtn.disabled = state.busy || !state.file;
    importBtn.addEventListener("click", async () => {
      await uploadAuditum(state.file, state.selectedMode, refs);
    });
    actions.appendChild(importBtn);
  }
  const closeBtn = el("button", "auditum-secondary-btn", "Close");
  closeBtn.type = "button";
  closeBtn.addEventListener("click", () => refs.closeModal());
  actions.appendChild(closeBtn);
  body.appendChild(actions);
}

export function createAuditumInspectCoordinator(fetchFn = workspaceFetch) {
  let seq = 0;
  let controller = null;
  return {
    async run(base, form, headers, handlers = {}) {
      if (controller) controller.abort();
      const requestId = ++seq;
      const ownController = new AbortController();
      controller = ownController;
      const isCurrent = () => requestId === seq;
      try {
        const response = await fetchFn(base, "/akousma/auditum/import", {
          method: "POST",
          headers,
          body: form,
          signal: ownController.signal,
        });
        if (!isCurrent()) return { stale: true };
        if (response.status === 401) {
          handlers.onAuthRequired?.();
          return { stale: false, authRequired: true };
        }
        if (!response.ok) {
          const detail = await readErrorDetail(response);
          if (!isCurrent()) return { stale: true };
          handlers.onError?.(detail);
          return { stale: false, error: detail };
        }
        const data = await response.json();
        if (!isCurrent()) return { stale: true };
        await handlers.onSuccess?.(data, isCurrent);
        if (!isCurrent()) return { stale: true };
        return { stale: false, data };
      } catch (err) {
        if (!isCurrent() || err?.name === "AbortError") {
          return { stale: true, aborted: err?.name === "AbortError" };
        }
        const detail = String(err?.message || err || "Upload failed");
        handlers.onError?.(detail);
        return { stale: false, error: detail };
      } finally {
        if (controller === ownController) controller = null;
      }
    },
    abort() {
      seq += 1;
      if (controller) {
        controller.abort();
        controller = null;
      }
    },
  };
}

const defaultInspector = createAuditumInspectCoordinator();

async function uploadAuditum(file, mode, refs) {
  if (!file) return;
  const base = refs.baseUrl();
  const requestId = ++inspectSeq;
  const state = {
    file,
    requestId,
    selectedMode: mode,
    data: inspectorState?.file === file ? inspectorState.data : null,
    editedPrompt: inspectorState?.file === file ? inspectorState.editedPrompt : undefined,
    error: "",
    authRequired: false,
    busy: true,
    retryAction: () => uploadAuditum(file, mode, refs),
  };
  inspectorState = state;
  refs.openModal();
  renderInspector(refs);

  const form = new FormData();
  form.append("file", file, file.name || "record.auditum");
  form.append("mode", mode);
  form.append("verify_signatures", "false");
  const headers = sessionBearerToken.trim()
    ? { Authorization: `Bearer ${sessionBearerToken.trim()}` }
    : {};

  await defaultInspector.run(base, form, headers, {
    onAuthRequired: () => {
      if (requestId !== inspectSeq || inspectorState !== state) return;
      state.authRequired = true;
      state.error = "Owner bearer token required to import Auditum archives.";
      state.busy = false;
      renderInspector(refs);
    },
    onError: (detail) => {
      if (requestId !== inspectSeq || inspectorState !== state) return;
      state.error = detail;
      state.busy = false;
      renderInspector(refs);
      refs.onStatus?.("Auditum Import", "bad", detail);
    },
    onSuccess: async (data, isCurrent) => {
      if (!isCurrent() || requestId !== inspectSeq || inspectorState !== state) return;
      state.data = data;
      state.busy = false;
      state.error = "";
      if (data.prompt_contract && state.editedPrompt === undefined) {
        state.editedPrompt = String(data.prompt_contract.prompt || "");
      }
      if (mode !== "prompt" && data.import_result?.audio_files?.length) {
        await refs.onImportedAudio?.(data);
        if (!isCurrent() || requestId !== inspectSeq || inspectorState !== state) return;
        refs.onStatus?.("Auditum Imported", "ok", `Job ${data.import_result.job_id}`);
      } else {
        refs.onStatus?.("Auditum Loaded", "ok", data.genesis_id || data.collection_id || "Ready");
      }
      renderInspector(refs);
    },
  });
}

export async function exportAkousmaAuditum(
  akousmaId,
  { baseUrl, projection = "redacted", includeAudio = false, onStatus } = {},
) {
  const id = String(akousmaId || "").trim();
  if (!id) {
    onStatus?.("Export .auditum", "bad", "This sound has no retained Akousma ID yet.");
    return false;
  }
  const base = baseUrl();
  const query = new URLSearchParams({
    projection,
    include_audio: includeAudio ? "true" : "false",
  });
  const headers = await buildOwnerHeaders(base);
  const response = await fetch(`${base}/akousma/auditum/${encodeURIComponent(id)}?${query}`, {
    method: "GET",
    headers,
    redirect: "error",
  });
  if (response.status === 401 && inspectorRefs) {
    inspectorState = {
      file: null,
      selectedMode: "prompt",
      data: null,
      error: `Owner bearer token required to export ${id}.auditum.`,
      authRequired: true,
      busy: false,
      retryAction: async () => {
        const ok = await exportAkousmaAuditum(id, { baseUrl, projection, includeAudio, onStatus });
        if (ok) inspectorRefs.closeModal();
      },
    };
    inspectorRefs.openModal();
    renderInspector(inspectorRefs);
    return false;
  }
  if (!response.ok) {
    const detail = await readErrorDetail(response);
    onStatus?.("Export Refused", "bad", detail);
    return false;
  }
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = `${id}.auditum`;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  URL.revokeObjectURL(url);
  onStatus?.("Auditum Exported", "ok", `${id}.auditum (${projection})`);
  return true;
}

export function initAuditumTransfer({
  baseUrl,
  board,
  dropOverlay,
  fileInput,
  loadButton,
  modal,
  modalBody,
  openModal,
  closeModal,
  onApplyPrompt,
  onImportedAudio,
  onStatus,
} = {}) {
  if (!modal || !modalBody) return null;
  const refs = {
    baseUrl,
    body: modalBody,
    openModal: () => openModal(modal.id),
    closeModal: () => closeModal(modal.id),
    onApplyPrompt,
    onImportedAudio,
    onStatus,
  };
  inspectorRefs = refs;

  if (loadButton && fileInput) {
    loadButton.addEventListener("click", () => {
      fileInput.click();
    });
  }

  if (fileInput) {
    fileInput.addEventListener("change", async (event) => {
      const file = Array.from(event.target.files || []).find(isAuditumFile);
      event.target.value = "";
      if (!file) return;
      await uploadAuditum(file, "prompt", refs);
    });
  }

  if (board) {
    let dragDepth = 0;
    const hasFileDrag = (event) =>
      Array.from(event.dataTransfer?.types || []).includes("Files");

    board.addEventListener("dragenter", (event) => {
      if (!hasFileDrag(event)) return;
      dragDepth += 1;
      if (dropOverlay) dropOverlay.hidden = false;
    });
    board.addEventListener("dragover", (event) => {
      if (!hasFileDrag(event)) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = "copy";
      if (dropOverlay) dropOverlay.hidden = false;
    });
    board.addEventListener("dragleave", (event) => {
      if (!hasFileDrag(event)) return;
      dragDepth = Math.max(0, dragDepth - 1);
      if (dragDepth === 0 && dropOverlay) dropOverlay.hidden = true;
    });
    board.addEventListener("drop", async (event) => {
      if (!hasFileDrag(event)) return;
      dragDepth = 0;
      if (dropOverlay) dropOverlay.hidden = true;
      const files = Array.from(event.dataTransfer?.files || []);
      const auditumFile = files.find(isAuditumFile);
      if (!auditumFile) return;
      event.preventDefault();
      event.stopPropagation();
      await uploadAuditum(auditumFile, "prompt", refs);
    });
  }

  return {
    inspectFile: (file, mode = "prompt") => uploadAuditum(file, mode, refs),
    exportRecord: (akousmaId, opts = {}) =>
      exportAkousmaAuditum(akousmaId, { baseUrl, onStatus, ...opts }),
  };
}
