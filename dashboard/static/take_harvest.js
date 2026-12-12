// Optional processing is a fresh source grant. A/B switches keep the playhead.
export function harvestPanel(el, request) {
  const menu = el("process"), player = el("player"), status = el("assessment");
  let take, models = [], operation;
  const selected = () => models[Number(menu.value)];
  function clear() {
    take = null;
    el("harvest").hidden = true;
    el("compare").replaceChildren();
    status.textContent = el("target").value = "";
    el("allowProcess").checked = false;
  }
  function update() {
    const model = selected();
    el("allowProcess").checked = false;
    el("targetLabel").hidden = model.operation !== "harvest";
    el("countLabel").hidden = model.operation !== "stems" || Boolean(model.labels?.length);
    el("processNote").textContent = model.model === "mock"
      ? "Fixture only · tests measurement and playback without model separation."
      : model.license + (model.commercial_ok ? "" : " · research use only");
  }
  async function offer(result) {
    take = result;
    try {
      const catalog = await request("/process/models");
      if (take !== result) return;
      models = catalog.models.filter(m => m.available);
      if (!models.length) return;
      menu.replaceChildren(...models.map((m, i) => new Option(m.operation + " · " + m.model, i)));
      el("harvest").hidden = false;
      update();
    } catch (error) {
      status.textContent = String(error);
    }
  }
  function compare(group) {
    const q = group.quality, lag = q.alignment;
    const summary = [
      group.id,
      lag.ambiguous ? "Alignment undetermined" : "Estimated offset " + lag.lag_frames + " frames",
      q.reconstruction ? "Sum residual RMS " + q.reconstruction.rms.toPrecision(3)
        : "Change RMS " + q.enhancement_difference.rms.toPrecision(3),
      ...q.flags,
    ];
    status.style.whiteSpace = "pre-line";
    status.textContent = summary.join("\n");
    const choices = [
      ["Original", "/performance/" + take.id + "/audio"],
      ...group.outputs.map(item => [item.role, "/process/results/" + group.id + "/audio/" + encodeURIComponent(item.role)]),
    ];
    el("compare").replaceChildren(...choices.map(([label, url]) => {
      const button = document.createElement("button");
      button.textContent = label;
      button.onclick = () => {
        const at = player.currentTime, resume = !player.paused;
        player.src = url;
        player.currentTime = at;
        for (const other of el("compare").children) other.setAttribute("aria-pressed", String(other === button));
        if (resume) player.play().catch(error => status.textContent = String(error));
      };
      return button;
    }));
  }
  menu.onchange = update;
  el("stems").onchange = el("target").oninput = () => el("allowProcess").checked = false;
  el("applyProcess").onclick = async () => {
    const model = selected();
    if (!el("allowProcess").checked || (model.operation === "harvest" && !el("target").value.trim())) {
      status.textContent = "Check the source grant and isolation prompt.";
      return;
    }
    operation = crypto.randomUUID();
    const payload = {
      request_id: operation, model: model.model, grant: "derive-and-retain",
      source: take.output_audio_path, sha256: take.sha256, seconds: take.duration,
      ...(model.operation === "harvest" ? { prompt: el("target").value } : {}),
      ...(model.operation === "stems" ? { count: model.labels?.length || Number(el("stems").value) } : {}),
    };
    el("allowProcess").checked = false;
    el("applyProcess").disabled = el("start").disabled = menu.disabled = true;
    el("cancelProcess").disabled = false;
    el("compare").replaceChildren();
    status.textContent = "Processing · " + operation;
    try {
      const result = await request("/process/" + model.operation, payload);
      if (result.status === "done") compare(result);
      else status.textContent = result.status;
    } catch (e) {
      status.textContent = String(e) + " · " + operation;
    } finally {
      operation = null;
      el("applyProcess").disabled = el("start").disabled = menu.disabled = false;
      el("cancelProcess").disabled = true;
    }
  };
  el("cancelProcess").onclick = () => {
    if (operation) request("/process/results/" + operation + "/cancel", {}).catch(error => {
      status.textContent = String(error);
    });
  };
  return { offer, clear };
}
