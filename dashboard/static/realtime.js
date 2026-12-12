// One clock per Web Audio context. Never derive a start time from a paint callback.
export function nextFrame(context, lead = 0) {
  return Math.ceil((context.currentTime + lead) * context.sampleRate) / context.sampleRate;
}

export function voiceRegistry() {
  const voices = new Map();
  let epoch = 0;
  return {
    get epoch() { return epoch; },
    get size() { return voices.size; },
    own(owner, stop) {
      const entry = { stop };
      voices.set(owner, entry);
      return () => { if (voices.get(owner) === entry) voices.delete(owner); };
    },
    panic() {
      ++epoch; // Invalidate resume(), asset fetches and pending decode promises first.
      const pending = [...voices.values()];
      voices.clear();
      for (const entry of pending) {
        try { entry.stop(); } catch (error) { console.warn("Voice cleanup failed", error); }
      }
    },
  };
}

// AudioBufferSourceNodes are single-use. Keep a stable input to the FX chain across
// seeks, loop changes and restarts. All positions are in source seconds.
export function bufferPlayer(context, buffer, range, ended, timingChanged = () => {}) {
  const output = context.createGain();
  const glide = 0.012;
  let current = null;
  let offset = 0;
  let anchor = 0, startTime = 0;
  let rate = 1;
  let initialRate = rate;
  let finished = false;
  let region;
  function position() {
    if (!current) return offset;
    const dt = Math.max(0, context.currentTime - anchor);
    // Integrate the same exponential ramp scheduled on playbackRate.
    const distance = rate * dt + (initialRate - rate) * glide * -Math.expm1(-dt / glide);
    const { start, end, loop } = region;
    return loop ? start + (offset - start + distance) % (end - start) : Math.min(end, offset + distance);
  }
  function pause() {
    if (!current) return;
    offset = position();
    const source = current;
    current = null;
    timingChanged();
    source.onended = null;
    try { source.stop(); } catch {}
    source.disconnect();
  }
  function play(when = nextFrame(context)) {
    pause();
    region = range();
    const start = Math.max(0, region.start);
    const end = Math.min(buffer.duration, region.end);
    if (!(end > start)) throw new Error("Empty playback range.");
    region = { start, end, loop: region.loop };
    if (offset < start || offset >= end) offset = start;
    anchor = startTime = Math.max(when, context.currentTime);
    initialRate = rate;
    finished = false;
    const source = context.createBufferSource();
    source.buffer = buffer;
    source.playbackRate.value = rate;
    source.loop = region.loop;
    source.loopStart = start;
    source.loopEnd = end;
    source.connect(output);
    source.onended = () => {
      source.disconnect();
      if (source !== current) return;
      current = null;
      finished = true;
      offset = end;
      ended();
    };
    try {
      if (source.loop) source.start(anchor, offset);
      else source.start(anchor, offset, end - offset);
      current = source;
    } catch (error) {
      source.disconnect();
      throw error;
    }
  }
  return {
    output, buffer, pause, play, duration: buffer.duration, volume: 1,
    get paused() { return !current; },
    get startTime() { return startTime; },
    get pending() { return !!current && startTime > context.currentTime; },
    get ended() { return finished; },
    get scheduledEnd() {
      // A rate glide makes the source boundary variable. Use onended then.
      return current && !region.loop && rate === initialRate ? anchor + (region.end - offset) / rate : null;
    },
    get currentTime() { return position(); },
    set currentTime(value) {
      const playing = !!current;
      pause();
      offset = Math.min(buffer.duration, Math.max(0, value));
      if (playing) play();
    },
    set loop(_) { this.updateRange(); },
    updateRange() {
      if (!current) return;
      const next = range();
      if (region.start !== next.start || region.end !== Math.min(next.end, buffer.duration)
        || region.loop !== next.loop) play();
    },
    get playbackRate() { return rate; },
    set playbackRate(value) {
      if (rate === value || !Number.isFinite(value) || value <= 0) return;
      if (current) {
        timingChanged();
        offset = position();
        const now = context.currentTime;
        initialRate = rate + (initialRate - rate) * Math.exp(-Math.max(0, now - anchor) / glide);
        anchor = Math.max(anchor, now);
        current.playbackRate.setTargetAtTime(value, anchor, glide);
      }
      rate = value;
    },
  };
}

// Compile only structural bindings. Keep the route, modulator and base parameter
// live so gestures and observation updates never need to scan the patch.
export function compileRoutes(nodes, targetsFor, sourceTypes) {
  const byId = new Map(nodes.map(node => [node.id, node]));
  const targets = new Map();
  const bindings = new Map();
  for (const modulator of nodes) {
    if (modulator.type !== "modulator" || !sourceTypes.has(modulator.modulatorType)) continue;
    for (const route of modulator.routes || []) {
      const node = byId.get(route.targetNodeId);
      if (!node || route.enabled === false) continue;
      if (!targets.has(node)) {
        targets.set(node, new Map(targetsFor(node).filter(t => t.modulationRate === "realtime").map(t => [t.path, t])));
      }
      const target = targets.get(node).get(route.targetPath);
      if (!target) continue;
      if (!bindings.has(node)) bindings.set(node, new Map());
      const paths = bindings.get(node);
      if (!paths.has(target.path)) paths.set(target.path, []);
      paths.get(target.path).push({ target, modulator, route });
    }
  }
  return bindings;
}
