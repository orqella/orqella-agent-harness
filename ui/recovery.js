(() => {
  const text = value => typeof value === "string";
  const image = value => value === null || (value && text(value.data) && text(value.mimeType));
  const identity = session => ({
    id: session.id, harness: session.harness,
    upstream: session.harness_session_id || "", cwd: session.cwd || "",
  });
  const same = (saved, session) => {
    const current = identity(session);
    return ["id", "harness", "upstream", "cwd"].every(key => saved[key] === current[key]);
  };
  function decode(state) {
    if (state === null) return null;
    if (!state || !Array.isArray(state.conversations) || !text(state.selected)) throw Error("Invalid saved workspace.");
    if (state.embedded !== undefined && state.embedded !== null) {
      const saved = state.embedded;
      if (state.conversations.length || state.selected || !saved ||
          !["id", "harness", "created_at", "cwd"].every(key => text(saved[key])) ||
          !saved.harness || typeof saved.pending !== "boolean" ||
          (!saved.pending && (!saved.id || !saved.created_at))) throw Error("Invalid saved terminal.");
    }
    const ids = new Set();
    for (const row of state.conversations) {
      if (!row || !["id", "harness", "upstream", "cwd"].every(key => text(row[key])) ||
          !row.id || !text(row.text) || !image(row.image) || !Array.isArray(row.pending)) {
        throw Error("Invalid saved conversation draft.");
      }
      const key = JSON.stringify([row.id, row.harness, row.upstream, row.cwd]);
      if (ids.has(key)) throw Error("Duplicate saved conversation.");
      ids.add(key);
      const deliveries = new Set();
      for (const item of row.pending) {
        if (!item || !text(item.text) || !text(item.client_id) || !item.client_id ||
            deliveries.has(item.client_id) || typeof item.steer !== "boolean" ||
            !Array.isArray(item.images) || item.images.some(value => !value || !image(value))) {
          throw Error("Invalid saved pending message.");
        }
        deliveries.add(item.client_id);
      }
    }
    return state;
  }
  // One complete snapshot at a time. Edits during a transaction are coalesced
  // into the next snapshot; failure never removes the last acknowledged copy.
  function writer(port, snapshot, status) {
    let running, pending = false;
    return () => {
      pending = true;
      running ??= (async () => {
        try {
          while (pending) {
            pending = false;
            const state = snapshot();
            await port.save(state, { dirty: !!state.embedded?.pending || state.conversations.some(row =>
              row.text || row.image || row.pending.length) });
          }
          status("");
        } catch (error) {
          status(`Draft recovery: ${error.message} Keep this workspace open.`);
          throw error;
        }
      })().finally(() => { running = undefined; });
      return running;
    };
  }
  window.HarnessRecovery = { decode, identity, same, writer };
})();
