(() => {
  let accessEnded = false;
  let interruption = 0;
  const hasGrant = (ctx, name) => !Array.isArray(ctx?.module?.granted_permissions) ||
    ctx.module.granted_permissions.includes(name);
  const H = {
    ...window.Harness,
    async backend(...args) {
      if (accessEnded || context?.paused) throw Error("Access paused or ended.");
      return window.Harness.backend(...args);
    },
  };
  const $ = (id) => document.getElementById(id);
  const node = () => context?.node?.id || "local";
  const params = new URLSearchParams(location.search);
  const wantedSession = params.get("session") || "";
  const wantedHarness = params.get("harness") || "";
  const wantedCwd = params.get("cwd") || "";

  let context = null;
  let registry = { harnesses: [], default: "" };
  let harnesses = [];
  let sessions = [];
  let discovered = [];
  let discoverToken = 0;
  let current = null;
  let socket = null;
  let reconnectTimer = null;
  let disconnected = false;
  let lastSeq = 0;
  let image = null;
  const drafts = new Map();
  const outbox = new Map();
  const draftOwners = new Map();
  const retainedDrafts = new Map();
  let recoveredWorkspace = null, recoveredEmbedded = null, recoveryUnavailable = false, checkpointWriter, submitting = false;
  function recoveryStatus(text) {
    let status = $("recoveryStatus");
    if (!status) {
      status = document.createElement("p");
      status.id = "recoveryStatus"; status.className = "small bad";
      status.setAttribute("role", "status");
      document.body.prepend(status);
    }
    status.textContent = text; status.hidden = !text;
  }
  function checkpoint() {
    const saving = checkpointWriter?.() || Promise.resolve();
    saving.catch(() => {});
    return saving;
  }
  function workspaceSnapshot() {
    if (!workspaceStarted && (embed.recovery || recoveredEmbedded)) {
      return { selected: "", conversations: [], embedded: embed.recovery || recoveredEmbedded };
    }
    const conversations = [...retainedDrafts.values()];
    for (const id of new Set([...drafts.keys(), ...outbox.keys(), ...(current ? [current.id] : [])])) {
      const owner = draftOwners.get(id);
      if (!owner) continue;
      const draft = drafts.get(id);
      conversations.push({ ...owner, text: draft?.text || "", image: draft?.image || null,
        pending: [...(outbox.get(id)?.values() || [])].map(item => ({
          text: item.text, images: item.images, steer: !!item.steer, client_id: item.client_id,
        })) });
    }
    return { selected: current?.id || recoveredWorkspace?.selected || "", conversations };
  }
  async function initRecovery() {
    if (context.view_state !== 1) return;
    try {
      const port = await window.orqella.viewState({
        schema: "agent-harness.workspace", version: 1,
        restore(state) {
          const saved = window.HarnessRecovery.decode(state);
          recoveredEmbedded = saved?.embedded || null;
          recoveredWorkspace = recoveredEmbedded ? null : saved;
          return true;
        },
      });
      checkpointWriter = window.HarnessRecovery.writer(port, workspaceSnapshot, recoveryStatus);
    } catch (error) {
      recoveryUnavailable = true;
      recoveryStatus(`Draft recovery unavailable: ${error.message}`);
    }
  }
  function restoreWorkspace() {
    if (!recoveredWorkspace) return;
    for (const row of recoveredWorkspace.conversations) {
      const session = sessions.find(session => window.HarnessRecovery.same(row, session));
      if (!session) {
        retainedDrafts.set(JSON.stringify([row.id, row.harness, row.upstream, row.cwd]), row);
        continue;
      }
      draftOwners.set(row.id, window.HarnessRecovery.identity(session));
      if (row.text || row.image) drafts.set(row.id, { text: row.text, image: row.image });
      if (row.pending.length) outbox.set(row.id, new Map(row.pending.map(item => [item.client_id, {
        ...item, error: "Delivery is uncertain. Check this conversation before resending.",
      }])));
    }
    if (retainedDrafts.size) {
      const panel = document.createElement("details");
      panel.className = "card"; panel.id = "retainedDrafts";
      const label = document.createElement("summary");
      label.textContent = "Recovered drafts from unavailable conversations";
      panel.append(label);
      for (const row of retainedDrafts.values()) {
        const heading = document.createElement("p");
        heading.textContent = `${row.harness} · ${row.cwd || "Folder unknown"} · ${row.id}`;
        const field = document.createElement("textarea");
        field.readOnly = true;
        field.setAttribute("aria-label", `Recovered draft ${row.id}`);
        // Preserve attachments and uncertain deliveries as selectable JSON when
        // the conversation is missing; never adopt or create it automatically.
        field.value = JSON.stringify(row, null, 2);
        panel.append(heading, field);
      }
      document.body.prepend(panel);
    }
  }
  const plans = new Map();
  const files = new Set();
  let timeline, requests;
  let selection = 0, navigation = 0, listRequest = 0;
  let generation = "", before = "";
  const positions = new Map();
  let following = true, scrollFrame = 0;
  let observedStart = null;
  let queueState = { revision: -1, items: [] };
  let density = "compact";
  let usage = null;
  let activityTimer = null;
  let historyLoading = false;
  const commandCache = new Map();
  let commandItems = [];
  let commandIndex = 0;
  const commandLoading = new Set();
  let filter = "";
  let statusValue = "idle";
  let historyOpen = false;
  const inactiveSince = new Map();

  const storage = {
    async get(key) {
      try { return await window.orqella.call("storage.get", { key }); } catch { return null; }
    },
    async set(key, value) {
      try { await window.orqella.call("storage.set", { key, value }); } catch {}
    },
  };

  const harness = (id) => harnesses.find((entry) => entry.id === id) || registry.harnesses.find((entry) => entry.id === id) || { id, label: id };
  const groupedHarnesses = () => registry.harnesses.filter((entry) => entry.enabled !== false);

  const displayStatus = (session) => {
    if (!session) return "idle";
    const status = session.status || "idle";
    if (status === "waiting" || status === "failed") return status;
    if (session.native_active) return "working";
    return status === "starting" ? "working" : status;
  };

  function preferredSession() {
    const candidates = sessions.filter(session => !filter || session.harness === filter);
    return candidates.find(session => displayStatus(session) === "waiting")
      || candidates.find(session => displayStatus(session) === "working")
      || candidates[0];
  }

  const modelName = (model) => model?.label || model?.id || "";
  const modelDetail = (model) => {
    if (!model) return "";
    const base = model.provider ? `${model.provider}/${model.id}` : model.id || model.label || "";
    return model.variant ? `${base}#${model.variant}` : base;
  };
  const modelTitle = (model) => {
    const name = modelName(model);
    const detail = modelDetail(model);
    return detail && detail !== name ? `${name} · ${detail}` : name;
  };
  const renderModel = (session = current) => {
    const chip = $("modelChip");
    const model = session?.model;
    if (!model || !modelName(model)) {
      chip.hidden = true;
      chip.textContent = "";
      chip.removeAttribute("title");
      return;
    }
    chip.hidden = false;
    chip.textContent = `Model · ${modelName(model)}`;
    chip.title = `Current model: ${modelTitle(model)}`;
  };

  function renderElapsed() {
    const active = observedStart !== null && statusValue === "working";
    $("elapsed").hidden = !active;
    if (active) {
      const seconds = Math.floor((performance.now() - observedStart) / 1000);
      $("elapsed").textContent = seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
    }
  }

  // Keep this outside the message stream: chunks must still append to the
  // same last message, and a replay must never recreate a progress indicator.
  function renderProgress() {
    const row = $("turnProgress");
    const working = statusValue === "working";
    const stalled = context?.paused ? "Access paused · draft kept in this view"
      : disconnected ? "Reconnecting · checking conversation…"
      : current?.phase === "reconnecting" ? "Reconnecting to agent…"
      : $("stop").disabled && (working || statusValue === "waiting") ? "Stopping…"
      : current?.phase === "retrying" ? "Retrying…" : "";
    const label = working ? stalled || "Working…" : "";
    if ($("turnLabel").textContent !== label) $("turnLabel").textContent = label;
    if (!working || stalled) $("turnDetail").textContent = "";
    $("activity").textContent = working ? "" : stalled || (statusValue === "waiting" ? "Needs your input" : "");
    $("send").disabled = !current || !!current.features?.read_only || disconnected || !!context?.paused;
    $("steer").disabled = $("send").disabled;
    if (row.hidden !== !working) {
      row.hidden = !working;
      scrollTranscript();
    }
  }

  const setStatus = (status) => {
    statusValue = status || "idle";
    renderElapsed();
    const chip = $("statusChip");
    chip.textContent = statusValue;
    chip.hidden = statusValue === "idle";
    const kind = statusValue === "working" || statusValue === "waiting"
      ? "warn"
      : statusValue === "failed" || statusValue === "detached" ? "bad" : "ok";
    chip.className = `chip ${kind}`;
    const busy = statusValue === "working" || statusValue === "waiting";
    const readOnly = current?.features?.read_only;
    const queued = busy || queueState.items.length;
    $("steer").hidden = !(statusValue === "working" && current?.features?.steer && current.phase !== "reconnecting");
    $("stop").hidden = !busy;
    $("send").textContent = queued ? "Queue" : "Send";
    $("sendAction").textContent = queued ? "Queue message" : "Send message";
    $("send").disabled = $("prompt").disabled = !current || !!readOnly;
    $("prompt").placeholder = readOnly ? "Read-only history · start a new session to continue"
      : queued ? "Queue a follow-up…" : "Describe the next step…";
    $("resume").hidden = !current || (!readOnly && statusValue !== "detached");
    $("resume").textContent = readOnly ? "New session" : "Resume session";
    $("attachButton").hidden = !current?.features?.image && !image;
    renderProgress();
  };

  const setTitle = (title) => {
    $("title").textContent = title || "Workspace";
    document.title = title ? `${title} · Agent Harness` : "Agent Harness";
  };

  function openRail() {
    showDetails(false);
    $("rail").classList.add("open");
    $("railBackdrop").hidden = false;
    $("sessionsButton").setAttribute("aria-expanded", "true");
    // Other conversations can finish or request input while the drawer is closed.
    void loadSessions({ keepCurrent: true }).catch(() => {});
  }

  function closeRail() {
    $("rail").classList.remove("open");
    $("railBackdrop").hidden = true;
    $("sessionsButton").setAttribute("aria-expanded", "false");
  }

  function toggleRail() {
    if ($("rail").classList.contains("open")) closeRail();
    else openRail();
  }

  const showEmpty = (message) => {
    ++selection;
    closeSocket();
    disconnected = false;
    timeline.reset();
    requests.reset();
    current = null;
    $("deck").hidden = true;
    $("empty").hidden = false;
    $("composer").hidden = true;
    $("messages").replaceChildren();
    $("railNote").textContent = message || "";
    setTitle("Workspace");
    setStatus("idle");
    renderModel(null);
  };

  const errorText = (error) => error?.message || String(error || "Something went wrong");

  const toast = (message, kind = "bad") => {
    const card = document.createElement("article");
    card.className = `card flat toast ${kind}`;
    card.textContent = message;
    card.setAttribute("role", "status");
    $("harness").appendChild(card);
    setTimeout(() => card.remove(), kind === "ok" ? 4000 : 12000);
  };

  // -- sessions ----------------------------------------------------------

  async function loadAll() {
    [registry] = await Promise.all([H.backend("/api/registry"), loadSessions()]);
    harnesses = registry.harnesses || [];
    renderFilter();
    void H.backend("/api/harnesses").then(state => {
      if (state.harnesses) harnesses = state.harnesses;
    }).catch(() => {});
  }

  async function loadSessions({ keepCurrent = false } = {}) {
    const token = ++listRequest;
    const result = await H.backend("/api/sessions?limit=100");
    if (token !== listRequest) return;
    sessions = result.sessions || [];
    if (keepCurrent && current) {
      const index = sessions.findIndex(session => session.id === current.id);
      if (index !== -1) sessions[index] = current;
    }
    renderRail();
  }

  async function pollActivity() {
    if (accessEnded || context?.paused) return;
    if (!registry.harnesses.some(entry => entry.transport === "opencode" && entry.enabled !== false)) return;
    const token = selection, seq = lastSeq;
    try {
      const data = await H.backend("/api/native/activity");
      const map = data.sessions || {};
      let changed = false;
      const apply = (session, id) => {
        if (!session || !id || !(session.features?.managed || harness(session.harness).transport === "opencode")) return;
        if (session === current && (token !== selection || seq !== lastSeq)) return;
        const hint = map[id];
        if (!hint) return;
        const active = Boolean(hint.active);
        let status = session.status;
        if (session.status !== "waiting" && session.status !== "failed") {
          if (active) {
            inactiveSince.delete(id);
            status = "working";
          } else if (session === current && session.status === "working") {
            // Activity includes a short cache, and a prompt sent locally can
            // arrive before the service records it as busy. Require a few
            // inactive polls before overriding a working session; a real turn
            // end also arrives over the session WebSocket.
            const since = inactiveSince.get(id) || Date.now();
            inactiveSince.set(id, since);
            if (Date.now() - since > 12000) {
              inactiveSince.delete(id);
              status = "idle";
            }
          } else {
            inactiveSince.delete(id);
            status = "idle";
          }
        }
        if (session.native_active !== active || session.status !== status) {
          session.native_active = active;
          session.status = status;
          changed = true;
        }
      };
      for (const session of sessions) apply(session, session.harness_session_id);
      for (const session of discovered) apply(session, session.session_id);
      if (current && !sessions.includes(current)) apply(current, current.harness_session_id);
      if (changed) {
        renderRail();
        if (current) {
          setStatus(displayStatus(current));
          $("sessionInfo").innerHTML = renderSessionInfo(current);
        }
      }
    } catch {}
  }

  function startActivityPoll() {
    if (activityTimer || accessEnded) return;
    setInterval(() => {
      if (observedStart !== null && !document.hidden) renderElapsed();
    }, 1000);
    pollActivity();
    activityTimer = setInterval(() => {
      if (document.visibilityState !== "hidden") pollActivity();
    }, 5000);
  }

  async function loadDiscovered() {
    const token = ++discoverToken;
    historyOpen = true;
    discovered = [];
    $("discover").disabled = true;
    $("discover").textContent = "Looking for history…";
    const targets = harnesses.filter((entry) => entry.kind === "acp" && entry.enabled !== false && entry.installed !== false);
    await Promise.allSettled(targets.map(async (entry) => {
      try {
        const result = await H.backend(`/api/sessions/discover?harness=${encodeURIComponent(entry.id)}`);
        if (token !== discoverToken) return;
        const known = new Set(discovered.map((session) => `${session.harness}:${session.session_id}`));
        for (const session of result.sessions || []) {
          const key = `${session.harness}:${session.session_id}`;
          if (known.has(key)) continue;
          known.add(key);
          discovered.push(session);
        }
        renderRail();
      } catch {}
    }));
    if (token === discoverToken) {
      $("discover").disabled = false;
      $("discover").textContent = "Find agent history";
      if (!discovered.length) $("railNote").textContent = "No agent history available.";
    }
  }

  function mergedSessions() {
    const indexed = new Set(sessions.map((session) => `${session.harness}:${session.harness_session_id}`));
    return [...sessions, ...discovered.filter((session) => !indexed.has(`${session.harness}:${session.session_id}`))]
      .sort((left, right) => String(right.updated_at || "").localeCompare(String(left.updated_at || "")));
  }

  function applyView() {
    $("density").value = density;
    $("turnDetail").hidden = density === "answer";
    timeline.setView({ density });
  }

  function collapseOptions() {
    $("composerTools").classList.remove("expanded");
    $("optionsToggle").setAttribute("aria-expanded", "false");
  }

  function closeOverlays() {
    showDetails(false);
    if (!$("deleteModal").hidden) {
      finishDelete(false);
      return;
    }
    closeModal("newModal");
    closeModal("dirModal");
    closeCommandMenu();
    closeRail();
    collapseOptions();
  }

  async function refreshAll() {
    try {
      await loadAll();
      if (current) {
        const updated = sessions.find((session) => session.id === current.id);
        if (updated) await selectSession(updated);
      }
    } catch (error) {
      toast(errorText(error));
    }
  }

  function renderFilter() {
    const select = $("harnessFilter");
    const enabled = groupedHarnesses();
    select.innerHTML = `<option value="">All harnesses</option>` + enabled.map((entry) => `<option value="${H.escapeHtml(entry.id)}">${H.escapeHtml(entry.label)}</option>`).join("");
    select.value = filter;
    select.onchange = () => {
      filter = select.value;
      renderRail();
    };
  }

  function sessionRow(session) {
    const info = harness(session.harness);
    const discoveredRow = Boolean(session.discovered);
    const active = current && (discoveredRow
      ? current.harness === session.harness && current.harness_session_id === session.session_id
      : current.id === session.id);
    const status = displayStatus(session);
    const chip = status === "idle" ? (drafts.has(session.id) && !active ? "draft" : "") : status;
    const chipClass = chip === "working" || chip === "waiting"
      ? "warn"
      : chip === "failed" || chip === "detached" ? "bad" : "";
    const attributes = discoveredRow
      ? `data-history="1" data-harness="${H.escapeHtml(session.harness)}" data-harness-session="${H.escapeHtml(session.session_id)}" data-cwd="${H.escapeHtml(session.cwd || "")}" data-title="${H.escapeHtml(session.title || "")}"`
      : `data-session="${H.escapeHtml(session.id)}"`;
    const title = H.escapeHtml(session.title || "Untitled");
    const remove = discoveredRow
      ? `data-delete-harness="${H.escapeHtml(session.harness)}" data-delete-session="${H.escapeHtml(session.session_id)}" data-delete-title="${title}"`
      : `data-delete-local="${H.escapeHtml(session.id)}" data-delete-title="${title}"`;
    return `<div class="session-row-wrap">
      <button type="button" class="session-row${active ? " active" : ""}" ${attributes} title="${title}">
        <span class="session-row-top"><b>${title}</b>${chip ? `<span class="chip ${chipClass}">${H.escapeHtml(chip)}</span>` : ""}</span>
        <span class="session-row-bottom"><span>${H.escapeHtml(info.label)}</span><span>${H.escapeHtml(H.fmtWhen(session.updated_at))}</span></span>
        <span class="session-row-cwd mono">${H.escapeHtml(session.cwd || "")}</span>
      </button>
      <button type="button" class="session-delete" ${remove} title="Delete conversation" aria-label="Delete conversation">×</button>
    </div>`;
  }

  function patchRailRows(container, items) {
    if (!items.length) {
      container.replaceChildren();
      return;
    }
    const old = new Map([...container.children].map(el => [el.dataset.key, el]));
    let index = 0;
    for (const session of items) {
      const key = session.discovered ? `${session.harness}:${session.session_id}` : session.id;
      const html = sessionRow(session);
      let el = old.get(key);
      if (el?.source !== html) {
        const template = document.createElement("template");
        template.innerHTML = html;
        const fresh = template.content.firstElementChild;
        fresh.dataset.key = key;
        fresh.source = html;
        if (el) el.replaceWith(fresh);
        el = fresh;
      }
      old.delete(key);
      if (container.children[index] !== el) container.insertBefore(el, container.children[index] || null);
      index++;
    }
    for (const el of old.values()) el.remove();
  }

  function renderRail() {
    const term = $("search").value.toLowerCase().trim();
    const list = mergedSessions().filter(s => (!filter || s.harness === filter) &&
      (!term || [s.title,s.cwd,s.harness,s.id,s.session_id].join(" ").toLowerCase().includes(term)));
    if (!list.length) {
      $("sessionList").innerHTML = `<div class="empty small">${term ? "No matching conversations." : "No sessions yet."}</div>`;
      $("railNote").textContent = "";
      return;
    }
    // A local transcript is history too. Search includes it without opening
    // the disclosure or changing the user's expansion preference.
    const visible = [], history = [];
    for (const session of list) {
      const inUse = session.id && (session.id === current?.id || drafts.has(session.id)
        || outbox.get(session.id)?.size);
      if (term || inUse || displayStatus(session) !== "idle") visible.push(session);
      else history.push(session);
    }
    const root = $("sessionList");
    if (!root.querySelector(".session-group")) root.innerHTML = `
      <div class="session-group"></div>
      <details class="session-history"><summary><span>History</span><span class="chip"></span></summary>
        <div class="session-history-list"></div>
      </details>`;
    const group = root.querySelector(".session-group");
    group.hidden = !visible.length;
    patchRailRows(group, visible);
    const details = root.querySelector(".session-history");
    details.hidden = !history.length;
    details.open = historyOpen;
    details.querySelector(".chip").textContent = history.length;
    const update = () => {
      const target = details.querySelector(".session-history-list");
      if (details.open && history.length) patchRailRows(target, history);
      else target.replaceChildren();
    };
    update();
    details.ontoggle = () => {
      if (!details.isConnected) return;
      historyOpen = details.open;
      update();
    };
    $("railNote").textContent = [
      ...(visible.length ? [`${visible.length} session${visible.length === 1 ? "" : "s"}`] : []),
      ...(history.length ? [`${history.length} in history`] : []),
    ].join(" · ");
  }

  let deleteRequest = null;

  function askDelete(title) {
    return new Promise((resolve) => {
      deleteRequest = resolve;
      $("deleteDetail").textContent = title || "Untitled conversation";
      $("deleteModal").hidden = false;
      $("confirmDelete").focus();
    });
  }

  function finishDelete(value) {
    $("deleteModal").hidden = true;
    if (deleteRequest) {
      deleteRequest(value);
      deleteRequest = null;
    }
  }

  async function deleteConversation(button) {
    const localId = button.dataset.deleteLocal || "";
    const harnessId = button.dataset.deleteHarness || "";
    const harnessSessionId = button.dataset.deleteSession || "";
    const title = button.dataset.deleteTitle || "Untitled conversation";
    const confirmed = await askDelete(title);
    if (!confirmed) return;
    try {
      const result = localId
        ? await H.backend(`/api/sessions/${encodeURIComponent(localId)}?native=1`, "DELETE")
        : await H.backend("/api/sessions/forget", "POST", {
            harness: harnessId,
            session_id: harnessSessionId,
          });
      const wasCurrent = Boolean(current) && (
        (localId && current.id === localId)
        || (harnessId && current.harness === harnessId && current.harness_session_id === harnessSessionId)
      );
      sessions = sessions.filter((session) => session.id !== localId
        && !(harnessId && session.harness === harnessId && session.harness_session_id === harnessSessionId));
      discovered = discovered.filter((session) => !(session.harness === harnessId && session.session_id === harnessSessionId));
      closeRail();
      await loadSessions();
      if (wasCurrent) {
        current = null;
        const next = preferredSession();
        if (next) await selectSession(next);
        else showEmpty("Start a conversation with a configured harness.");
      } else {
        renderRail();
      }
      drafts.delete(localId);
      outbox.delete(localId);
      positions.delete(localId);
      draftOwners.delete(localId);
      checkpoint();
      toast(
        result.native_deleted
          ? "Conversation deleted."
          : "Conversation hidden in Orqella; the harness could not delete it.",
        "ok",
      );
    } catch (error) {
      toast(`Could not delete conversation: ${errorText(error)}`);
      renderRail();
    }
  }

  async function adoptSession(harnessId, harnessSessionId, cwd, title) {
    if (!harnessId || !harnessSessionId) return;
    const ticket = ++navigation;
    try {
      $("railNote").textContent = "Opening session…";
      const adopted = await H.backend("/api/sessions/adopt", "POST", {
        harness: harnessId,
        session_id: harnessSessionId,
        cwd: cwd || "",
        title: title || "",
      });
      discovered = discovered.filter((session) => !(session.harness === harnessId && session.session_id === harnessSessionId));
      await loadSessions();
      if (ticket !== navigation) return;
      const row = sessions.find((session) => session.id === adopted.id) || adopted;
      await selectSession(row);
    } catch (error) {
      toast(`Could not open session: ${errorText(error)}`);
      renderRail();
    }
  }

  async function openSessionById(id) {
    const session = sessions.find((entry) => entry.id === id);
    if (!session) return;
    return selectSession(session);
  }

  function scrollTranscript() {
    if (!following || scrollFrame) return;
    scrollFrame = requestAnimationFrame(() => {
      scrollFrame = 0;
      if (following) $("transcript").scrollTop = $("transcript").scrollHeight;
    });
  }

  function follow(value) {
    following = value;
    $("latest").hidden = value;
    if (value) scrollTranscript();
  }

  function showDetails(open) {
    $("details").classList.toggle("open", open);
    $("detailsToggle").setAttribute("aria-expanded", String(open));
  }

  function saveDraft() {
    if (!current) return;
    draftOwners.set(current.id, window.HarnessRecovery.identity(current));
    const text = $("prompt").value;
    if (text || image) drafts.set(current.id, { text, image });
    else drafts.delete(current.id);
    return checkpoint();
  }

  function restoreDraft(draft) {
    $("prompt").value = draft?.text || "";
    clearImage();
    image = draft?.image || null;
    if (image) $("imageName").textContent = "Remove image";
    $("composerError").hidden = true;
  }

  function updateHistoryButton() {
    let button = $("older");
    if (!before && !current?.has_history) return button?.remove();
    if (!button) {
      button = document.createElement("button");
      button.id = "older";
      button.className = "button ghost small-button";
      button.onclick = loadOlderHistory;
    }
    button.textContent = historyLoading ? "Loading…" : "Earlier messages";
    button.disabled = historyLoading;
    $("messages").prepend(button);
  }

  async function selectSession(session, { refresh = true, resync = false } = {}) {
    ++navigation;
    const token = ++selection;
    const transcript = $("transcript");
    const messages = $("messages");
    const same = session.id === current?.id;
    if (current) {
      if (following) positions.delete(current.id);
      else positions.set(current.id, transcript.scrollTop);
    }
    const keepPosition = positions.has(session.id);
    saveDraft();
    closeRail();
    closeCommandMenu();
    closeSocket();
    disconnected = true;
    if (!same) {
      requests.reset();
      collapseOptions();
      showDetails(false);
      queueState = { revision: -1, items: [] };
      $("queued").hidden = true;
      $("queued").replaceChildren();
      restoreDraft(drafts.get(session.id));
    }
    current = session;
    draftOwners.set(session.id, window.HarnessRecovery.identity(session));
    checkpoint();
    observedStart = null;
    historyLoading = false;
    lastSeq = 0;
    generation = before = "";
    if (!same || !resync) {
      timeline.reset();
      messages.innerHTML = `<p class="small muted loading">Loading conversation…</p>`;
    }
    $("empty").hidden = true;
    $("composer").hidden = $("deck").hidden = false;
    $("turnDetail").textContent = "";
    $("stop").disabled = false;
    $("agentName").textContent = `${harness(session.harness).label} · ${context.node?.name || node()} · ${session.cwd || "Folder unknown"} · Orqella workspace`;
    $("agentName").title = $("agentName").textContent;
    $("iconHelp").hidden = session.harness !== "opencode" || context.client !== "mobile";
    $("sessionInfo").innerHTML = renderSessionInfo(session);
    setTitle(session.title || harness(session.harness).label);
    setStatus(displayStatus(session));
    renderConfigs(session.config_options || []);
    renderModel(session);
    usage = session.usage || null;
    renderUsage();
    renderContextChip();
    renderRail();
    try {
      const path = `/api/sessions/${encodeURIComponent(session.id)}`;
      const snapshot = await H.backend(path + "/transcript?limit=80");
      if (token !== selection) return;
      const top = same && resync ? transcript.scrollTop : positions.get(session.id);
      timeline.reset();
      messages.replaceChildren();
      plans.clear();
      files.clear();
      $("files").replaceChildren();
      $("filesSection").hidden = true;
      renderPlan([]);
      applyView();
      before = snapshot.before || "";
      generation = snapshot.generation || "";
      const events = snapshot.events || [];
      for (const event of events) handleEvent(event, false);
      lastSeq = snapshot.last_seq ?? events.at(-1)?.seq ?? 0;
      updateHistoryButton();
      for (const item of outbox.get(session.id)?.values() || []) displayPending(item);
      timeline.flush();
      if (keepPosition) transcript.scrollTop = top;
      follow(!keepPosition);
      connect();
      const stale = session.needs_sync || Number(session.native_updated) > Date.parse(session.updated_at) + 1000;
      if (refresh && stale && !session.native_active && !["working","waiting"].includes(session.status)) {
        $("activity").textContent = "Syncing history…";
        try {
          await H.backend(path + "/refresh", "POST", {});
          if (selection === token) await selectSession(current, { refresh:false, resync:true });
        } catch (error) {
          if (selection === token) toast(`Could not sync history: ${errorText(error)}`);
        }
      }
    } catch (error) {
      if (token !== selection) return;
      appendError(errorText(error));
      const retry = document.createElement("button");
      retry.className = "button";
      retry.textContent = "Retry loading";
      retry.onclick = () => selectSession(current);
      messages.append(retry);
    }
  }

  async function loadOlderHistory() {
    if (!current || historyLoading || !(before || current.has_history)) return;
    const token = selection;
    historyLoading = true;
    updateHistoryButton();
    const path = `/api/sessions/${encodeURIComponent(current.id)}`;
    try {
      const result = before
        ? await H.backend(path + `/transcript?limit=80&before=${encodeURIComponent(before)}`)
        : await H.backend(path + "/history", "POST", {});
      if (token !== selection) return;
      if (before && generation && generation !== result.generation)
        return selectSession(current, { refresh:false, resync:true });
      if (!before) current.has_history = !!result.has_more;
      before = result.before || "";
      const transcript = $("transcript");
      const anchor = [...$("messages").children].find(el => el.id !== "older" && el.getBoundingClientRect().bottom > transcript.getBoundingClientRect().top);
      const top = anchor?.getBoundingClientRect().top;
      timeline.prepend(result.events || []);
      updateHistoryButton();
      if (anchor?.isConnected) transcript.scrollTop += anchor.getBoundingClientRect().top - top;
    } catch (error) {
      if (token === selection) toast(`Could not load older messages: ${errorText(error)}`);
    } finally {
      if (token === selection) {
        historyLoading = false;
        updateHistoryButton();
      }
    }
  }

  function renderSessionInfo(session) {
    const rows = [
      ["Harness", harness(session.harness).label],
      ["Status", displayStatus(session)],
      ["Folder", session.cwd || "—"],
      ["Session", session.id],
      ["Harness id", session.harness_session_id || "—"],
    ];
    if (session.model) rows.push(["Model", modelTitle(session.model)]);
    const agent = session.agent_info || {};
    if (agent.name) rows.push(["Agent", `${agent.name}${agent.version ? " " + agent.version : ""}`]);
    return `<dl class="info-list">${rows.map(([key, value]) => `<dt>${H.escapeHtml(key)}</dt><dd class="mono small">${H.escapeHtml(value)}</dd>`).join("")}</dl>`;
  }

  // -- websocket ---------------------------------------------------------

  function connect() {
    if (!current || accessEnded || context?.paused) return;
    closeSocket();
    const url = new URL(H.wsUrl(context, current.id, lastSeq));
    if (generation) url.searchParams.set("generation", generation);
    const ws = new WebSocket(url);
    socket = ws;
    ws.onmessage = (message) => {
      if (socket !== ws) return;
      let event;
      try { event = JSON.parse(message.data); } catch { return; }
      if (event.type === "reset" || event.type === "resync")
        return void selectSession(current, { refresh:false, resync:true });
      if (event.type === "ready") {
        if (event.session?.id !== current.id) {
          disconnected = true;
          closeSocket();
          renderProgress();
          return toast("Conversation changed. Reopen the intended session.");
        }
        if (event.session) {
          disconnected = false;
          Object.assign(current, event.session);
          observedStart = Number.isFinite(current.elapsed) ? performance.now() - current.elapsed * 1000 : null;
          requests.sync(current.pending || []);
          renderQueue(current.queue || {revision:0,items:[]}, true);
          updateHistoryButton();
          setStatus(displayStatus(current));
          setTitle(current.title || current.id);
          $("sessionInfo").innerHTML = renderSessionInfo(current);
          renderModel(current);
          renderConfigs(current.config_options || []);
          usage = event.session.usage || usage;
          renderUsage();
          renderContextChip();
          renderRail();
        }
        return;
      }
      if (typeof event.seq === "number" && event.seq <= lastSeq) return;
      if (typeof event.seq === "number") lastSeq = event.seq;
      handleEvent(event, true);
    };
    ws.onclose = () => {
      if (socket !== ws) return;
      disconnected = true;
      renderProgress();
      reconnectTimer = setTimeout(() => {
        if (current) connect();
      }, 1500);
    };
    ws.onerror = () => {};
  }

  function closeSocket() {
    if (reconnectTimer) clearTimeout(reconnectTimer);
    reconnectTimer = null;
    if (socket) {
      const old = socket;
      socket = null;
      try { old.close(); } catch {}
    }
  }

  // -- events ------------------------------------------------------------

  function handleEvent(event, live) {
    if (event.client_id) confirmMessage(current.id, event.client_id);
    if (live && event.type === "permission_resolved") requests.resolve(event);
    if (live && event.type === "error" && !event.child_id) setStatus("failed");
    if (timeline.handle(event, live)) return;
    if (event.child_id && ["config","model","session_info","usage","commands","mode","status"].includes(event.type)) return;
    if (!live && !["plan","update"].includes(event.type)) return;
    if (live) scrollTranscript();
    switch (event.type) {
      case "queue": return renderQueue(event.queue);
      case "plan": {
        const id = JSON.stringify([event.child_id, event.plan_id]);
        if (event.removed) plans.delete(id);
        else plans.set(id, event);
        return renderPlan([...plans.values()].flatMap(plan => plan.entries || []));
      }
      case "form_request":
      case "permission_request":
        return requests.add(event);
      case "config":
        if (current) current.config_options = event.config_options || [];
        return renderConfigs(event.config_options || []);
      case "model":
        if (live && current && event.model) {
          current.model = event.model;
          renderModel(current);
          $("sessionInfo").innerHTML = renderSessionInfo(current);
        }
        return;
      case "mode":
        current.current_mode = event.mode_id;
        return renderConfigs(current.config_options || []);
      case "commands":
        if (current) commandCache.set(current.id, event.commands || []);
        if (!document.getElementById("commandMenu").hidden) refreshCommandMenu();
        return;
      case "session_info":
        if (event.title) {
          current.title = event.title;
          setTitle(event.title);
          renderRail();
        }
        return;
      case "status":
        if (!live) return;
        if (current) current.status = event.status;
        if (Number.isFinite(event.elapsed)) observedStart = performance.now() - event.elapsed * 1000;
        else if (!["working","waiting"].includes(event.status)) observedStart = null;
        current.phase = event.phase || "";
        if (event.features) current.features = event.features;
        if (current.features?.managed) current.native_active = event.status === "working";
        setStatus(displayStatus(current));
        $("sessionInfo").innerHTML = renderSessionInfo(current);
        renderRail();
        return;
      case "usage":
        const nextUsage = event.usage || (event.update && Number(event.update.size) ? event.update : null);
        if (nextUsage) {
          usage = nextUsage;
          if (current) current.usage = usage;
          renderUsage();
          renderContextChip();
        }
        return;
      case "update": return renderUnknown(event);
      default: return;
    }
  }

  function commandMatch() {
    const value = $("prompt").value;
    if (!value.startsWith("/") || value.includes("\n")) return null;
    const match = value.match(/^\/([A-Za-z0-9_.:-]*)(?:\s([\s\S]*))?$/);
    if (!match) return null;
    return {
      name: match[1].toLowerCase(),
      args: match[2] === undefined ? "" : match[2],
      hasArgs: match[2] !== undefined,
    };
  }

  function commandMenuOpen() {
    const menu = document.getElementById("commandMenu");
    return menu && !menu.hidden;
  }

  function closeCommandMenu() {
    const menu = document.getElementById("commandMenu");
    if (!menu) return;
    menu.hidden = true;
    menu.innerHTML = "";
    commandItems = [];
    commandIndex = 0;
  }

  function renderCommandMenu() {
    const menu = document.getElementById("commandMenu");
    if (!menu) return;
    if (!commandItems.length) {
      closeCommandMenu();
      return;
    }
    menu.innerHTML = commandItems.map((item, index) => {
      if (item.kind === "option") {
        return `<button type="button" class="command-item${index === commandIndex ? " active" : ""}" data-command="${H.escapeHtml(item.value)}">
          <span class="command-name">${H.escapeHtml(item.label || item.value)}</span>
          <span class="command-desc">${H.escapeHtml(item.description || `/${item.command} ${item.value}`)}</span>
        </button>`;
      }
      const hint = item.options?.length || item.input?.hint || String(item.description || "").includes("[")
        ? "takes arguments"
        : "";
      return `<button type="button" class="command-item${index === commandIndex ? " active" : ""}" data-command="${H.escapeHtml(item.name)}">
        <span class="command-name">/${H.escapeHtml(item.name)}</span>
        <span class="command-desc">${H.escapeHtml(item.description || "Run this command")}${hint ? ` · <span class="command-hint">${H.escapeHtml(hint)}</span>` : ""}</span>
      </button>`;
    }).join("");
    menu.hidden = false;
    menu.querySelectorAll("[data-command]").forEach((button, index) => {
      button.onmouseenter = () => {
        commandIndex = index;
        menu.querySelectorAll(".command-item").forEach((item, itemIndex) => {
          item.classList.toggle("active", itemIndex === index);
        });
      };
      button.onclick = () => chooseCommand(commandItems[index]);
    });
  }

  async function refreshCommandMenu() {
    const session = current;
    const match = commandMatch();
    if (!session || !match) {
      closeCommandMenu();
      return;
    }
    if (!commandCache.has(session.id)) {
      if (commandLoading.has(session.id)) return;
      commandLoading.add(session.id);
      try {
        const result = await H.backend(`/api/sessions/${encodeURIComponent(session.id)}/commands`);
        commandCache.set(session.id, result.commands || []);
      } catch {
        commandCache.set(session.id, []);
      } finally {
        commandLoading.delete(session.id);
      }
    }
    if (!current || current.id !== session.id) return;
    const latest = commandMatch();
    if (!latest) {
      closeCommandMenu();
      return;
    }
    const commands = commandCache.get(session.id) || [];
    const command = commands.find((item) => String(item.name || "").toLowerCase() === latest.name);
    if (latest.hasArgs && command?.options?.length) {
      const query = latest.args.toLowerCase();
      commandItems = command.options
        .filter((option) => {
          const value = String(option.value || "").toLowerCase();
          const label = String(option.label || "").toLowerCase();
          const description = String(option.description || "").toLowerCase();
          return !query || value.includes(query) || label.includes(query) || description.includes(query);
        })
        .slice(0, 12)
        .map((option) => ({ kind: "option", command: command.name, ...option }));
    } else if (!latest.hasArgs) {
      const query = latest.name;
      commandItems = commands
        .filter((item) => {
          const name = String(item.name || "").toLowerCase();
          const description = String(item.description || "").toLowerCase();
          return !query || name.includes(query) || description.includes(query);
        })
        .slice(0, 12)
        .map((item) => ({ kind: "command", ...item }));
    } else {
      closeCommandMenu();
      return;
    }
    commandIndex = Math.min(commandIndex, Math.max(0, commandItems.length - 1));
    renderCommandMenu();
  }

  function chooseCommand(item) {
    if (!item) return;
    if (item.kind === "option") {
      $("prompt").value = `/${item.command} ${item.value}`;
      closeCommandMenu();
      $("composer").requestSubmit();
      return;
    }
    $("prompt").value = `/${item.name} `;
    saveDraft();
    $("prompt").focus();
    if (item.options?.length) refreshCommandMenu();
    else closeCommandMenu();
  }

  function insertPromptText(text) {
    const prompt = $("prompt");
    const start = prompt.selectionStart ?? prompt.value.length;
    const end = prompt.selectionEnd ?? start;
    prompt.value = prompt.value.slice(0, start) + text + prompt.value.slice(end);
    const caret = start + text.length;
    prompt.focus();
    prompt.setSelectionRange(caret, caret);
    prompt.dispatchEvent(new Event("input", { bubbles: true }));
  }

  function runHotkey(action) {
    if (action === "send") {
      collapseOptions();
      if ($("prompt").value.trim() || image) $("composer").requestSubmit();
      else $("prompt").focus();
      return;
    }
    if (action === "newline") {
      collapseOptions();
      insertPromptText("\n");
      return;
    }
    if (action === "toggle-all") {
      timeline.toggleAll();
      return;
    }
    if (action === "command") {
      collapseOptions();
      if (!$("prompt").value.trim()) insertPromptText("/");
      else $("prompt").focus();
      return;
    }
    if (action === "close") closeOverlays();
  }

  function renderPlan(entries) {
    const markdown = [...plans.values()].filter(plan => plan.markdown);
    if (!entries.length && !markdown.length) {
      $("plan").innerHTML = `<p class="small muted">No plan yet.</p>`;
      return;
    }
    $("plan").innerHTML = `<ol class="plan-list">${entries.map((entry) => `<li class="plan-item ${H.escapeHtml(entry.status || "")}"><span class="plan-mark">${entry.status === "completed" ? "✓" : entry.status === "in_progress" ? "•" : "○"}</span><span>${H.escapeHtml(entry.content || entry.title || "")}</span></li>`).join("")}</ol>`;
    for (const plan of markdown) $("plan").insertAdjacentHTML("beforeend", H.markdown(plan.markdown));
  }

  function renderConfigs(options) {
    const target = $("configs");
    const section = $("composerConfigSection");
    const quick = $("quickConfigs");
    quick.replaceChildren();
    target.innerHTML = "";
    const choices = [...options];
    const modes = current?.modes;
    if (modes?.availableModes?.length && !choices.some(c => (c.category || c.id) === "mode")) {
      choices.push({legacy:true, name:"Mode", category:"mode", type:"select",
        currentValue:current.current_mode || modes.currentModeId,
        options:modes.availableModes.map(m => ({name:m.name, value:m.id}))});
    }
    for (const option of choices) {
      if (option.type === "boolean") {
        const label = document.createElement("label");
        label.className = "config-check small";
        label.innerHTML = `<input type="checkbox" ${option.currentValue ? "checked" : ""}><span>${H.escapeHtml(option.name || option.id)}</span>`;
        label.querySelector("input").onchange = (input) => setConfig(option, input.target.checked, true);
        target.appendChild(label);
        continue;
      }
      if (option.type !== "select" || !Array.isArray(option.options) || !option.options.length) continue;
      const values = option.options.flatMap((value) => (value.options ? value.options : [value]));
      const wrapper = document.createElement("label");
      wrapper.className = "config-select small";
      wrapper.innerHTML = `<span class="muted">${H.escapeHtml(option.name || option.id)}</span><select class="field">${values.map((value) => `<option value="${H.escapeHtml(value.value)}" ${value.value === option.currentValue ? "selected" : ""}>${H.escapeHtml(value.name || value.value)}</option>`).join("")}</select>`;
      wrapper.querySelector("select").onchange = (change) => setConfig(option, change.target.value, false);
      if (["model","mode"].includes(option.category || option.id)) quick.appendChild(wrapper);
      else target.appendChild(wrapper);
    }
    section.hidden = !target.childElementCount;
    quick.hidden = !quick.childElementCount;
    for (const input of [...quick.querySelectorAll("select"), ...target.querySelectorAll("input, select")])
      input.disabled = !!current.features?.read_only;
  }

  async function setConfig(option, value, boolean) {
    if (!current) return;
    const token = selection;
    try {
      const path = `/api/sessions/${encodeURIComponent(current.id)}`;
      const result = option.legacy ? await H.backend(path + "/mode", "POST", {mode_id:value})
        : await H.backend(path + "/config", "POST", {
        config_id: option.id,
        value,
        ...(boolean ? { type: "boolean" } : {}),
      });
      if (token !== selection) return;
      if (current) {
        current.config_options = result.config_options || current.config_options;
        if (option.legacy) current.current_mode = result.session.current_mode;
        if (result.session?.model) current.model = result.session.model;
        renderModel(current);
        $("sessionInfo").innerHTML = renderSessionInfo(current);
      }
      renderConfigs(current.config_options || []);
    } catch (error) {
      if (token !== selection) return;
      renderConfigs(current.config_options || []);
      toast(errorText(error));
    }
  }

  function formatTokens(value) {
    return Number(value || 0).toLocaleString();
  }

  function costLabel(cost) {
    if (!cost || typeof cost.amount !== "number") return "";
    const currency = String(cost.currency || "").toUpperCase();
    const symbol = currency === "USD" ? "$" : currency === "EUR" ? "€" : currency === "GBP" ? "£" : "";
    const amount = cost.amount;
    const value = amount > 0 && amount < 0.01 ? amount.toFixed(6) : amount.toFixed(4);
    return `${symbol}${value}${symbol ? "" : " " + currency}`.trim();
  }

  function usageState() {
    if (!usage || !Number(usage.size)) return null;
    const used = Math.max(0, Number(usage.used) || 0);
    const size = Math.max(1, Number(usage.size) || 1);
    const percent = Math.min(100, (used / size) * 100);
    return {
      used,
      size,
      percent,
      className: percent >= 90 ? "bad" : percent >= 75 ? "warn" : "",
      cost: costLabel(usage.cost),
    };
  }

  function renderUsage() {
    const state = usageState();
    if (!state) {
      $("usage").innerHTML = `<p class="small muted">Reported by the harness when available.</p>`;
      return;
    }
    const percentLabel = state.percent < 10 ? state.percent.toFixed(1) : Math.round(state.percent);
    $("usage").innerHTML = `<div class="usage-context ${state.className}">
      <div class="usage-line"><span>Context</span><b>${percentLabel}% used</b></div>
      <div class="usage-track"><span class="usage-fill" style="width:${Math.max(2, state.percent)}%"></span></div>
      <div class="small muted">${formatTokens(state.used)} tokens used${state.cost ? ` · ${state.cost}` : ""}</div>
    </div>`;
  }

  function renderContextChip() {
    const chip = $("contextChip");
    const state = usageState();
    if (!state) {
      chip.hidden = true;
      return;
    }
    const label = state.percent < 10 ? state.percent.toFixed(1) : Math.round(state.percent);
    chip.hidden = false;
    chip.className = `context-chip ${state.className}`;
    chip.title = `Context: ${formatTokens(state.used)} tokens used (${state.percent.toFixed(1)}%)${state.cost ? ` · ${state.cost}` : ""}`;
    $("contextFill").style.width = `${Math.max(2, state.percent)}%`;
    $("contextText").textContent = `${formatTokens(state.used)} · ${label}%`;
  }

  function renderUnknown(event) {
    const card = document.createElement("article");
    card.className = "card flat notice";
    card.innerHTML = `<p class="small muted">${H.escapeHtml(event.session_update || "update")}</p><pre class="mono small">${H.escapeHtml(JSON.stringify(event.update || {}).slice(0, 2000))}</pre>`;
    $("messages").appendChild(card);
  }

  function appendError(message) {
    const card = document.createElement("article");
    card.className = "card flat bad";
    card.textContent = message;
    $("messages").appendChild(card);
  }

  // -- Startup destination ----------------------------------------------

  async function openWebEntry(entry, sessionId = "") {
    const epoch = interruption;
    const check = () => {
      if (epoch !== interruption || context.paused || accessEnded || !hasGrant(context,"app.open"))
        throw Error("Opening stopped. Check access and request a fresh login.");
    };
    check();
    const web = entry?.web;
    if (!web?.mount) throw new Error("This harness has no web workspace.");
    let status = await H.backend(`/api/native/status?harness=${encodeURIComponent(entry.id)}`);
    check();
    if (!status.available) throw new Error(status.error || "No web workspace is configured.");
    if (!status.running) {
      status = await H.backend("/api/native/start", "POST", { harness: entry.id });
      check();
    }
    if (!status.running && status.error) throw new Error(status.error);
    let handoff;
    if (web.handoff) {
      const pair = await H.backend("/api/native/pair", "POST", { harness: entry.id });
      check();
      handoff = pair?.handoff;
      if (!handoff) throw new Error("Could not create a sign-in link. Try again.");
    }
    await window.orqella.call("app.open", {
      mount: web.mount,
      node: node(),
      handoff,
      path: sessionId && web.path ? web.path.replace("{session}", encodeURIComponent(sessionId)) : "/",
    });
  }

  async function openNative(sessionId, harnessId) {
    const id = harnessId || current?.harness || wantedHarness || harnesses.find((entry) => entry.web?.mount)?.id;
    const entry = harnesses.find((item) => item.id === id);
    return openWebEntry(entry, sessionId);
  }

  // -- Startup destination ----------------------------------------------

  let workspaceStarted = false;
  let xtermAssets = null;
  const embed = {
    term: null,
    fit: null,
    ws: null,
    session: null,
    entry: null,
    recovery: null,
    ctrlPending: false,
    generation: 0,
  };

  const explicitWorkspacePath = () => H.isExplicitWorkspacePath(location.search);

  function showStartupShell() {
    $("harness").hidden = true;
    $("startupShell").hidden = false;
  }

  function showWorkspaceShell() {
    $("startupShell").hidden = true;
    $("harness").hidden = false;
  }

  function setStartupStatus(text, kind = "") {
    const chip = $("startupChip");
    chip.textContent = text;
    chip.className = `chip ${kind}`;
  }

  function showStartupMessage({ title, text, eyebrow = "Startup destination", openLabel = "", onOpen = null }) {
    $("startupTerminal").hidden = true;
    $("startupMessage").hidden = false;
    $("startupMessageEyebrow").textContent = eyebrow;
    $("startupMessageTitle").textContent = title;
    $("startupMessageText").textContent = text || "";
    const open = $("startupOpen");
    open.hidden = !onOpen;
    open.textContent = openLabel || "Try again";
    open.onclick = onOpen ? () => { void onOpen(); } : null;
    $("startupRestart").hidden = true;
    $("startupKeybar").hidden = true;
  }

  async function startupCwd() {
    const remembered = await storage.get("last_cwd");
    return remembered?.path || "";
  }

  function loadStyle(href) {
    return new Promise((resolve, reject) => {
      if (document.querySelector(`link[data-startup-asset="${href}"]`)) return resolve();
      const link = document.createElement("link");
      link.rel = "stylesheet";
      link.href = href;
      link.dataset.startupAsset = href;
      link.onload = () => resolve();
      link.onerror = () => reject(new Error(`Could not load ${href}`));
      document.head.appendChild(link);
    });
  }

  function loadScript(src) {
    return new Promise((resolve, reject) => {
      if (document.querySelector(`script[data-startup-asset="${src}"]`)) return resolve();
      const script = document.createElement("script");
      script.src = src;
      script.dataset.startupAsset = src;
      script.onload = () => resolve();
      script.onerror = () => reject(new Error(`Could not load ${src}`));
      document.head.appendChild(script);
    });
  }

  async function ensureXterm() {
    if (window.Terminal && window.FitAddon) return;
    if (!xtermAssets) {
      xtermAssets = (async () => {
        await loadStyle("vendor/xterm/xterm.css");
        await loadScript("vendor/xterm/xterm.js");
        await loadScript("vendor/xterm/addon-fit.js");
        await loadScript("vendor/xterm/addon-web-links.js");
        await loadScript("vendor/xterm/addon-unicode11.js");
      })().catch((error) => {
        xtermAssets = null;
        throw error;
      });
    }
    await xtermAssets;
  }

  function xtermTheme() {
    const token = (name, fallback) => getComputedStyle(document.documentElement).getPropertyValue(name).trim() || fallback;
    return {
      background: token("--bg", "#1e1e2e"),
      foreground: token("--ink", "#cdd6f4"),
      cursor: token("--mint", "#89b4fa"),
      cursorAccent: token("--bg", "#1e1e2e"),
      selectionBackground: token("--accent-soft", "rgba(137, 180, 250, .2)"),
      black: token("--bg-inset", "#11111b"),
      red: token("--red", "#f38ba8"),
      green: token("--green", "#a6e3a1"),
      yellow: token("--amber", "#f9e2af"),
      blue: token("--blue", "#89b4fa"),
      magenta: token("--accent-2", "#cba6f7"),
      cyan: token("--mint-dim", "#74c7ec"),
      white: token("--ink", "#cdd6f4"),
      brightBlack: token("--muted-2", "#7f849c"),
      brightRed: token("--red", "#f38ba8"),
      brightGreen: token("--green", "#a6e3a1"),
      brightYellow: token("--amber-2", "#fab387"),
      brightBlue: token("--blue", "#89b4fa"),
      brightMagenta: token("--accent-2", "#cba6f7"),
      brightCyan: token("--mint", "#89b4fa"),
      brightWhite: token("--ink", "#cdd6f4"),
    };
  }

  function sendEmbed(payload) {
    if (embed.ready && !accessEnded && !context.paused && embed.ws?.readyState === WebSocket.OPEN) {
      embed.ws.send(JSON.stringify(payload));
    }
  }

  function closeEmbedSocket() {
    embed.ready = false;
    embed.ctrlPending = false;
    updateEmbedKeybar();
    if (!embed.ws) return;
    const socket = embed.ws;
    embed.ws = null;
    try { socket.close(); } catch {}
  }

  function updateEmbedKeybar() {
    $("embedCtrl").classList.toggle("pressed", embed.ctrlPending);
  }

  function connectEmbedded(session) {
    if (accessEnded || context.paused) return;
    closeEmbedSocket();
    const generation = embed.generation;
    const url = new URL(H.embeddedWsPath(context, session.id), location.origin);
    url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocket(url.toString());
    socket.binaryType = "arraybuffer";
    embed.ws = socket;
    socket.onopen = () => {
      if (generation !== embed.generation || embed.ws !== socket) return;
      setStartupStatus("checking session", "warn");
    };
    socket.onmessage = (event) => {
      if (generation !== embed.generation || embed.ws !== socket) return;
      if (typeof event.data !== "string") {
        embed.term.write(new Uint8Array(event.data));
        return;
      }
      let message;
      try { message = JSON.parse(event.data); } catch { return; }
      if (message.type === "ready" && message.session) {
        if (["id", "harness", "created_at", "cwd"].some(key => message.session[key] !== session[key])) {
          closeEmbedSocket();
          return setStartupStatus("session changed", "bad");
        }
        embed.session = message.session;
        embed.ready = embed.session.status === "running";
        if (embed.ready) {
          sendEmbed({ type: "resize", cols: embed.term.cols, rows: embed.term.rows });
          if (!isMobileView()) embed.term.focus();
        }
        setStartupStatus(embed.session.status === "running" ? "running" : "exited", embed.session.status === "running" ? "ok" : "warn");
        return;
      }
      if (message.type === "exit") {
        embed.ready = false;
        embed.session = null;
        setStartupStatus("exited", "warn");
        const entry = embed.entry;
        showStartupMessage({
          eyebrow: "Terminal startup destination",
          title: `${entry?.label || "Harness"} TUI ended`,
          text: "Restart it, or open the Orqella workspace.",
          openLabel: "Restart",
          onOpen: () => startEmbedded(entry, true),
        });
      }
    };
    socket.onclose = () => {
      if (embed.ws !== socket) return;
      closeEmbedSocket();
      if (generation !== embed.generation) return;
      if (embed.session?.status === "running") setStartupStatus("disconnected", "warn");
    };
    socket.onerror = () => {};
  }

  async function startEmbedded(entry, restart = false, recovered = null) {
    if (!entry || accessEnded || context.paused) return;
    const generation = ++embed.generation;
    closeEmbedSocket();
    embed.session = null;
    embed.entry = entry;
    $("startupTerminal").hidden = false;
    $("startupMessage").hidden = true;
    $("startupKeybar").hidden = false;
    $("startupRestart").hidden = false;
    $("startupRestart").textContent = "Restart";
    $("startupRestart").onclick = () => { void startEmbedded(entry, true); };
    try {
      setStartupStatus(recovered ? "checking saved session" : "starting", "warn");
      await ensureXterm();
      if (generation !== embed.generation) return;
      if (!embed.term) {
        const fontFamily = getComputedStyle(document.documentElement).getPropertyValue("--font-mono").trim()
          || 'ui-monospace, "SFMono-Regular", Menlo, Consolas, monospace';
        embed.term = new Terminal({
          ...xtermTheme(),
          allowProposedApi: true,
          cursorBlink: true,
          fontFamily,
          fontSize: 13,
          fontWeight: "400",
          fontWeightBold: "650",
          lineHeight: 1.16,
          scrollback: 10000,
          macOptionIsMeta: true,
          rightClickSelectsWord: true,
        });
        embed.fit = new FitAddon.FitAddon();
        embed.term.loadAddon(embed.fit);
        if (window.WebLinksAddon) embed.term.loadAddon(new WebLinksAddon.WebLinksAddon());
        if (window.Unicode11Addon) {
          embed.term.loadAddon(new Unicode11Addon.Unicode11Addon());
          embed.term.unicode.activeVersion = "11";
        }
        embed.term.open($("startupTerminal"));
        embed.term.onData((data) => {
          let value = data;
          if (embed.ctrlPending && value.length === 1) {
            value = String.fromCharCode(value.toUpperCase().charCodeAt(0) & 31);
            embed.ctrlPending = false;
            updateEmbedKeybar();
          }
          sendEmbed({ type: "input", data: value });
        });
        embed.term.onResize(({ cols, rows }) => sendEmbed({ type: "resize", cols, rows }));
      }
      embed.term.reset();
      embed.term.clear();
      embed.fit.fit();
      const cols = embed.term.cols;
      const rows = embed.term.rows;
      if (restart) {
        await H.backend("/api/embedded/close", "POST", { harness: entry.id });
        if (generation !== embed.generation) return;
      }
      let result;
      if (recovered) {
        const { sessions = [] } = await H.backend("/api/embedded");
        const session = sessions.find(session => session.status === "running" &&
          ["id", "harness", "created_at", "cwd"].every(key => session[key] === recovered[key]));
        if (recovered.pending || !session) {
          throw Error(recovered.pending
            ? "The previous start was not confirmed. Check the running TUI before explicitly restarting."
            : "The saved TUI has ended or changed. Start a new TUI explicitly to continue.");
        }
        result = { session };
      } else {
        const cwd = await startupCwd();
        if (generation !== embed.generation) return;
        embed.recovery = { id: "", harness: entry.id, created_at: "", cwd, pending: true };
        await checkpoint();
        if (generation !== embed.generation) return;
        result = await H.backend("/api/embedded/start", "POST", { harness: entry.id, cwd, cols, rows });
      }
      if (generation !== embed.generation) return;
      embed.session = result.session;
      embed.recovery = { id: result.session.id, harness: result.session.harness,
        created_at: result.session.created_at, cwd: result.session.cwd, pending: false };
      await checkpoint();
      if (generation !== embed.generation) return;
      connectEmbedded(embed.session);
    } catch (error) {
      if (generation !== embed.generation) return;
      setStartupStatus("failed", "bad");
      showStartupMessage({
        eyebrow: "Terminal startup destination",
        title: recovered ? `Saved ${entry.label} TUI unavailable` : `Could not start ${entry.label} TUI`,
        text: errorText(error),
        openLabel: "Restart TUI",
        onOpen: () => startEmbedded(entry, true),
      });
    }
  }

  async function initEmbeddedStartup(startup, recovered = null) {
    const entry = startup.harness;
    document.title = `${entry.label} TUI · Agent Harness`;
    $("startupTitle").textContent = `${entry.label} TUI`;
    wireStartupShell();
    if (recoveryUnavailable && !recovered) {
      return showStartupMessage({ title: "Saved TUI could not be checked",
        text: "Recovery storage is unavailable. Check the current TUI before starting explicitly.",
        openLabel: "Start TUI", onOpen: () => startEmbedded(entry, false) });
    }
    await startEmbedded(entry, false, recovered);
  }

  async function initWebStartup(startup) {
    const entry = startup.harness;
    document.title = `${entry.label} Web UI · Agent Harness`;
    $("startupTitle").textContent = `${entry.label} Web UI`;
    wireStartupShell();
    setStartupStatus("web", "ok");
    $("startupRestart").hidden = true;
    $("startupKeybar").hidden = true;
    $("startupTerminal").hidden = true;
    $("startupMessage").hidden = false;
    $("startupMessageEyebrow").textContent = "Web startup destination";
    $("startupMessageActions").hidden = false;
    const open = $("startupOpen");
    open.hidden = false;
    open.textContent = "Open again";
    const attempt = async () => {
      if (open.disabled || accessEnded || context.paused) return;
      open.disabled = true;
      try {
        setStartupStatus("opening", "warn");
        $("startupMessageTitle").textContent = `Opening ${entry.label} Web UI`;
        $("startupMessageText").textContent = "The Orqella workspace is not loaded for this destination.";
        await openWebEntry(entry);
        setStartupStatus("opened", "ok");
        $("startupMessageTitle").textContent = `${entry.label} Web UI opened`;
        $("startupMessageText").textContent = "It opened in its own app surface. Use Orqella workspace to load the conversation view.";
      } catch (error) {
        setStartupStatus("failed", "bad");
        $("startupMessageTitle").textContent = `Could not open ${entry.label} Web UI`;
        $("startupMessageText").textContent = `${errorText(error)} Check ${entry.label} on ${context.node?.name || node()}. Open again requests a fresh login. Keep your site data.`;
      } finally {
        open.disabled = false;
      }
    };
    open.onclick = () => { void attempt(); };
    await attempt();
  }

  function wireStartupShell() {
    if (wireStartupShell.wired) return;
    wireStartupShell.wired = true;
    $("startupWorkspace").onclick = () => { void openWorkspaceFromStartup(); };
    $("startupRestart").onclick = () => { void startEmbedded(embed.entry, true); };
    $("startupKeybar").querySelectorAll("[data-embed-key]").forEach((button) => {
      button.onclick = () => {
        const key = button.dataset.embedKey;
        if (key === "keyboard") {
          embed.term?.focus();
          return;
        }
        if (key === "ctrl") {
          embed.ctrlPending = !embed.ctrlPending;
          updateEmbedKeybar();
          return;
        }
        const sequence = { esc: "\x1b", tab: "\t", up: "\x1b[A", down: "\x1b[B", left: "\x1b[D", right: "\x1b[C" }[key] || "";
        if (sequence) sendEmbed({ type: "input", data: sequence });
      };
    });
    window.addEventListener("resize", () => {
      if (!embed.term || $("startupTerminal").hidden) return;
      embed.fit.fit();
      sendEmbed({ type: "resize", cols: embed.term.cols, rows: embed.term.rows });
    });
    window.addEventListener("beforeunload", closeEmbedSocket);
  }

  async function openWorkspaceFromStartup() {
    try {
      await window.orqella.call("module.open", { path: "/?stay=1" });
    } catch {
      location.search = "?stay=1";
    }
  }

  function isMobileView() {
    return matchMedia("(max-width: 760px), (pointer: coarse)").matches;
  }

  // -- new session -------------------------------------------------------

  const openModal = (id) => { $(id).hidden = false; };
  const closeModal = (id) => { $(id).hidden = true; };

  async function showNewSession(preselect = "") {
    $("newError").hidden = true;
    $("newTitleInput").value = "";
    const choices = groupedHarnesses();
    if (!choices.length) {
      toast("No ACP harness configured. Add one in module settings, or start OpenCode from the overview card.");
      return;
    }
    $("newHarness").innerHTML = choices.map((entry) => {
      const state = harnesses.find((item) => item.id === entry.id) || {};
      const suffix = state.installed === false ? " · not installed" : state.running ? " · running" : "";
      return `<option value="${H.escapeHtml(entry.id)}">${H.escapeHtml(entry.label + suffix)}</option>`;
    }).join("");
    let cwd = current?.cwd || wantedCwd || "";
    if (!cwd) {
      const remembered = await storage.get("last_cwd");
      cwd = remembered?.path || "";
    }
    if (!cwd) {
      try {
        const home = await H.backend("/api/fs/dirs");
        cwd = home.path || "";
      } catch {}
    }
    const requested = preselect || registry.default;
    if (choices.some((entry) => entry.id === requested)) $("newHarness").value = requested;
    $("newCwd").value = cwd;
    updateNewHarnessHint();
    openModal("newModal");
    $("newTitleInput").focus();
  }

  function updateNewHarnessHint() {
    const entry = harnesses.find((item) => item.id === $("newHarness").value) || {};
    $("newHarnessHint").textContent = entry.installed === false
      ? entry.error || "This harness is not installed on the selected machine."
      : entry.login_hint || "The harness uses its own login and configuration.";
  }

  async function createSession() {
    const harnessId = $("newHarness").value;
    const cwd = $("newCwd").value.trim();
    const title = $("newTitleInput").value.trim();
    if (!harnessId) return;
    if (!cwd) {
      $("newError").textContent = "Choose a workspace folder.";
      $("newError").hidden = false;
      return;
    }
    $("createSession").disabled = true;
    $("newError").hidden = true;
    try {
      const created = await H.backend("/api/sessions", "POST", { harness: harnessId, cwd, title });
      await storage.set("last_cwd", { path: cwd });
      closeModal("newModal");
      await loadSessions();
      const row = sessions.find((session) => session.id === created.id) || created;
      await selectSession(row);
    } catch (error) {
      $("newError").textContent = errorText(error);
      $("newError").hidden = false;
    } finally {
      $("createSession").disabled = false;
    }
  }

  // -- directory picker --------------------------------------------------

  let dirPath = "";
  let dirParent = null;

  async function chooseDirectory(start) {
    try {
      const result = await window.orqella.call("system.pick_directory", {
        node: node(),
        title: "Choose a workspace folder",
        start: start || "",
      });
      if (result?.path) return result.path;
      if (result?.cancelled) return "";
    } catch {}
    await openDirBrowser(start);
    return "";
  }

  async function openDirBrowser(start) {
    $("dirChoose").disabled = true;
    $("dirList").innerHTML = `<p class="small muted">Loading…</p>`;
    openModal("dirModal");
    await loadDir(start || $("newCwd").value.trim());
  }

  async function loadDir(path) {
    try {
      const result = await H.backend(`/api/fs/dirs${path ? `?path=${encodeURIComponent(path)}` : ""}`);
      dirPath = result.path;
      dirParent = result.parent;
      $("dirPath").textContent = result.path;
      $("dirList").innerHTML = result.entries.length
        ? result.entries.map((entry) => `<button type="button" class="dir-row" data-path="${H.escapeHtml(entry.path)}">${H.escapeHtml(entry.name)}</button>`).join("")
        : `<p class="small muted">No folders here.</p>`;
      $("dirList").querySelectorAll("[data-path]").forEach((button) => {
        button.onclick = () => loadDir(button.dataset.path);
      });
      $("dirUp").disabled = !result.parent;
      $("dirChoose").disabled = !result.path;
    } catch (error) {
      $("dirList").innerHTML = `<p class="small bad">${H.escapeHtml(errorText(error))}</p>`;
      $("dirChoose").disabled = true;
    }
  }

  // -- composer ----------------------------------------------------------

  function renderQueue(state, authoritative = false) {
    if (!state || (!authoritative && state.revision < queueState.revision)) return;
    const container = $("queued");
    const unchanged = JSON.stringify(state) === JSON.stringify(queueState);
    queueState = state;
    for (const item of state.items) confirmMessage(current.id, item.id);
    setStatus(statusValue);
    if (unchanged) return;
    container.hidden = !state.items.length;
    container.replaceChildren();
    if (state.items.length) {
      const note = document.createElement("p");
      note.textContent = `Queued on ${context.node?.name || node()} · Unsent messages are lost if the Agent Harness helper restarts.`;
      container.append(note);
    }
    const token = selection;
    const button = (parent, text, run) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "button ghost small-button";
      btn.textContent = text;
      btn.onclick = run;
      parent.append(btn);
    };
    const change = async (action, id, text) => {
      try {
        const updated = await H.backend(`/api/sessions/${encodeURIComponent(current.id)}/queue`, "POST",
          { action, id, text, revision: state.revision });
        if (token === selection) renderQueue(updated);
      } catch (error) {
        if (token === selection) toast(errorText(error));
      }
    };
    if (state.paused) {
      const header = document.createElement("div");
      header.textContent = state.paused;
      button(header, "Resume queue", () => change("resume"));
      container.append(header);
    }
    for (const item of state.items) {
      const row = document.createElement("div");
      const label = document.createElement("span");
      label.textContent = `Queued · ${item.image ? "Image · " : ""}${item.text}`;
      label.title = item.text;
      row.append(label);
      button(row, "Edit", () => {
        const input = document.createElement("textarea");
        input.className = "field";
        input.setAttribute("aria-label", "Queued message");
        input.value = item.text;
        row.replaceChildren(input);
        button(row, "Save", () => change("edit", item.id, input.value));
        button(row, "Cancel", () => {
          queueState = { revision: -1, items: [] };
          renderQueue(state);
        });
        input.focus();
      });
      button(row, "Remove", () => change("remove", item.id));
      container.append(row);
    }
  }

  function confirmMessage(id, key) {
    if (!outbox.get(id)?.delete(key)) return;
    if (current?.id === id) timeline.confirm(key);
    checkpoint();
  }

  function displayPending(item) {
    timeline.pending(item.client_id, item.text, item.images);
    if (item.error) showFailed(item);
  }

  function showFailed(item) {
    timeline.fail(item.client_id, item.error, () => {
      if ($("prompt").value || image) return toast("Finish your draft before restoring this message.");
      restoreDraft({text:item.text, image:item.images[0]});
      saveDraft();
      confirmMessage(current.id, item.client_id);
      $("prompt").focus();
    });
  }

  async function sendPrompt(event, steer = false) {
    event?.preventDefault();
    if (submitting || !current || $("prompt").disabled || disconnected || context?.paused) return;
    const text = $("prompt").value.trim();
    if (!text && !image) return;
    const originalText = $("prompt").value, originalImage = image;
    submitting = true;
    const id = current.id;
    const client_id = crypto.getRandomValues(new Uint32Array(4)).join("-");
    const item = { text, images:image ? [image] : [], steer, client_id };
    if (!outbox.has(id)) outbox.set(id, new Map());
    outbox.get(id).set(client_id, item);
    // Commit uncertain delivery before sending. A restarted page reconciles
    // against reads; it never sends the saved outbox.
    draftOwners.set(id, window.HarnessRecovery.identity(current));
    drafts.delete(id);
    try { await checkpoint(); }
    catch {
      // Storage failure is already visible. The explicit Send action remains
      // usable; the live outbox retains all text/attachments and its outcome.
    }
    if (current?.id !== id || disconnected || context?.paused || accessEnded) {
      outbox.get(id).delete(client_id);
      if (current?.id === id) saveDraft(); else checkpoint();
      submitting = false; return;
    }
    if ($("prompt").value === originalText && image === originalImage) restoreDraft();
    saveDraft();
    closeCommandMenu();
    collapseOptions();
    displayPending(item);
    follow(true);
    try {
      const result = await H.backend(`/api/sessions/${encodeURIComponent(id)}/prompt`, "POST", item);
      if (current?.id === id && result?.queue) renderQueue(result.queue);
      if (result?.queued || result?.duplicate || text.startsWith("/")) confirmMessage(id, client_id);
    } catch (error) {
      if (!outbox.get(id)?.has(client_id)) return;
      item.error = `Check this conversation on ${context.node?.name || node()} before resending. ${errorText(error)}`;
      if (current?.id === id) showFailed(item);
    } finally { submitting = false; }
  }

  async function stopPrompt() {
    if (!current) return;
    const token = selection;
    $("stop").disabled = true;
    renderProgress();
    try {
      await H.backend(`/api/sessions/${encodeURIComponent(current.id)}/cancel`, "POST", {});
    } catch (error) {
      if (token === selection) {
        toast(errorText(error));
      }
    } finally {
      if (token === selection) {
        $("stop").disabled = false;
        renderProgress();
      }
    }
  }

  async function resumeSession() {
    if (!current) return;
    if (current.features?.read_only) return showNewSession(current.harness);
    const token = selection;
    try {
      await H.backend(`/api/sessions/${encodeURIComponent(current.id)}/resume`, "POST", {});
      await loadSessions();
      if (token !== selection) return;
      const updated = sessions.find((session) => session.id === current.id);
      if (updated) await selectSession(updated);
    } catch (error) {
      toast(errorText(error));
    }
  }

  function clearImage() {
    image = null;
    $("imageName").textContent = "Attach";
    $("imageInput").value = "";
  }

  function readImage(file) {
    return new Promise((resolve, reject) => {
      if (!file) return resolve(null);
      if (file.size > 4 * 1024 * 1024) return reject(new Error("Image must be smaller than 4 MB"));
      const reader = new FileReader();
      reader.onload = () => {
        const result = String(reader.result || "");
        const match = result.match(/^data:([^;]+);base64,(.*)$/);
        if (!match) return reject(new Error("Could not read the image"));
        resolve({ data: match[2], mimeType: match[1] });
      };
      reader.onerror = () => reject(new Error("Could not read the image"));
      reader.readAsDataURL(file);
    });
  }

  // -- wiring ------------------------------------------------------------

  function wire() {
    timeline = new window.HarnessTimeline($("messages"), {
      onChange: scrollTranscript,
      onActivity: label => {
        if (statusValue === "working" && !disconnected && !current.phase && !$("stop").disabled
            && $("turnDetail").textContent !== label) $("turnDetail").textContent = label;
      },
      onFiles: paths => {
        for (const path of paths) {
          if (!path || files.has(path)) continue;
          files.add(path);
          const line = document.createElement("div");
          line.textContent = path;
          $("files").append(line);
          $("filesSection").hidden = false;
        }
      },
    });
    requests = new window.HarnessRequests($("approval"), {
      agent: () => current ? harness(current.harness).label : "",
      onChange: scrollTranscript,
      onRespond: (event, decision) => H.backend(`/api/sessions/${encodeURIComponent(current.id)}/permission`,
        "POST", {request_id:event.request_id, ...(event.type === "form_request" ? {decision} : decision)}),
    });
    $("density").onchange = () => {
      density = $("density").value;
      applyView();
      storage.set("view", { density });
    };
    $("search").oninput = renderRail;
    $("sessionList").onclick = event => {
      const button = event.target.closest("button");
      if (!button) return;
      if (button.matches(".session-delete")) return deleteConversation(button);
      const data = button.dataset;
      if (data.history) return adoptSession(data.harness, data.harnessSession, data.cwd, data.title);
      return openSessionById(data.session);
    };
    $("discover").onclick = loadDiscovered;
    $("latest").onclick = () => follow(true);
    $("steer").onclick = event => sendPrompt(event, true);
    $("detailsToggle").onclick = () => showDetails(!$("details").classList.contains("open"));
    $("closeDetails").onclick = () => showDetails(false);
    new ResizeObserver(scrollTranscript).observe($("deck"));
    $("sessionsButton").onclick = () => toggleRail();
    $("closeRail").onclick = () => closeRail();
    $("railBackdrop").onclick = () => closeRail();
    $("emptyNew").onclick = () => showNewSession();
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") pollActivity();
    });
    $("railNew").onclick = () => { closeRail(); showNewSession(); };
    $("railRefresh").onclick = () => refreshAll();
    $("optionsToggle").onclick = () => {
      const expanded = $("composerTools").classList.toggle("expanded");
      $("optionsToggle").setAttribute("aria-expanded", String(expanded));
    };
    $("hotkeyList").querySelectorAll("[data-hotkey]").forEach((button) => {
      button.onclick = () => runHotkey(button.dataset.hotkey);
    });
    $("attachButton").onclick = () => {
      if (image) { clearImage(); saveDraft(); } else $("imageInput").click();
    };
    $("closeDelete").onclick = () => finishDelete(false);
    $("cancelDelete").onclick = () => finishDelete(false);
    $("confirmDelete").onclick = () => finishDelete(true);
    $("deleteModal").addEventListener("click", (event) => {
      if (event.target === $("deleteModal")) finishDelete(false);
    });
    $("closeNew").onclick = () => closeModal("newModal");
    $("cancelNew").onclick = () => closeModal("newModal");
    $("createSession").onclick = () => createSession();
    $("newHarness").onchange = () => updateNewHarnessHint();
    $("browse").onclick = async () => {
      const chosen = await chooseDirectory($("newCwd").value.trim());
      if (chosen) $("newCwd").value = chosen;
    };
    $("closeDir").onclick = () => closeModal("dirModal");
    $("dirUp").onclick = () => { if (dirParent) loadDir(dirParent); };
    $("dirChoose").onclick = () => {
      if (!dirPath) return;
      $("newCwd").value = dirPath;
      closeModal("dirModal");
    };
    $("composer").onsubmit = sendPrompt;
    $("stop").onclick = stopPrompt;
    $("resume").onclick = resumeSession;
    $("imageInput").onchange = async (event) => {
      const token = selection;
      try {
        const file = await readImage(event.target.files?.[0]);
        if (token !== selection) return;
        image = file;
        $("imageName").textContent = image ? "Remove image" : "Attach";
        $("composerError").hidden = true;
      } catch (error) {
        if (token !== selection) return;
        $("composerError").textContent = errorText(error);
        $("composerError").hidden = false;
        clearImage();
      }
      saveDraft();
    };
    const mobileComposer = context.client === "mobile"
      || (context.client !== "desktop" && matchMedia("(pointer: coarse)").matches);
    $("composer").classList.toggle("mobile-composer", mobileComposer);
    $("prompt").addEventListener("keydown", (event) => {
      // Leave Return to the textarea, even when a slash command is highlighted.
      if (event.key === "Enter" && (mobileComposer || event.shiftKey || event.isComposing)) return;
      if (event.key === "Escape" && commandMenuOpen()) {
        event.preventDefault();
        closeCommandMenu();
        return;
      }
      if (commandMenuOpen()) {
        if (event.key === "ArrowDown" || event.key === "ArrowUp") {
          event.preventDefault();
          const delta = event.key === "ArrowDown" ? 1 : -1;
          commandIndex = (commandIndex + delta + commandItems.length) % commandItems.length;
          renderCommandMenu();
          return;
        }
        if (event.key === "Tab") {
          event.preventDefault();
          chooseCommand(commandItems[commandIndex]);
          return;
        }
        if (event.key === "Enter") {
          event.preventDefault();
          const item = commandItems[commandIndex];
          const value = $("prompt").value.trim().toLowerCase();
          const needsArgs = Boolean(item && (item.kind === "option" || item.options?.length || item.input?.hint || String(item.description || "").includes("[")));
          if (item && !needsArgs && value === `/${item.name}`.toLowerCase()) {
            $("prompt").value = `/${item.name}`;
            closeCommandMenu();
            $("composer").requestSubmit();
          } else {
            chooseCommand(item);
          }
          return;
        }
      }
      if (event.key !== "Enter") return;
      event.preventDefault();
      $("composer").requestSubmit();
    });
    $("prompt").addEventListener("input", () => {
      saveDraft();
      if (commandMatch()) refreshCommandMenu();
      else closeCommandMenu();
    });
    $("transcript").addEventListener("scroll", () => {
      const transcript = $("transcript");
      if (!current || historyLoading) return;
      const near = transcript.scrollHeight - transcript.scrollTop - transcript.clientHeight < 28;
      if (near !== following) follow(near);
      if (!near && transcript.scrollTop < 60) loadOlderHistory();
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        closeOverlays();
        return;
      }
      const target = event.target;
      if (target && typeof target.closest === "function" && target.closest("input, textarea, select, [contenteditable='true']")) {
        return;
      }
      const altE = event.altKey && !event.ctrlKey && !event.metaKey && event.key.toLowerCase() === "e";
      const commandE = (event.metaKey || event.ctrlKey) && event.shiftKey && event.key.toLowerCase() === "e";
      if (!altE && !commandE) return;
      event.preventDefault();
      timeline.toggleAll();
    });
    window.addEventListener("resize", () => {
      if (window.innerWidth > 760) closeRail();
    });
    $("dirModal").addEventListener("click", (event) => {
      if (event.target === $("dirModal")) closeModal("dirModal");
    });
    $("newModal").addEventListener("click", (event) => {
      if (event.target === $("newModal")) closeModal("newModal");
    });
    window.addEventListener("beforeunload", closeSocket);
  }

  async function loadStartup() {
    try {
      const startup = await H.backend("/api/startup");
      if (startup && typeof startup === "object") return startup;
    } catch {}
    return { kind: "orqella", landing: "orqella", harness: null };
  }

  async function initWorkspace() {
    if (workspaceStarted) return;
    workspaceStarted = true;
    showWorkspaceShell();
    wire();
    try {
      const [savedView] = await Promise.all([storage.get("view"), loadAll()]);
      if (["compact","expanded","answer"].includes(savedView?.density)) density = savedView.density;
      applyView();
      restoreWorkspace();
      startActivityPoll();
    } catch (error) {
      $("messages").innerHTML = `<article class="card flat bad">${H.escapeHtml(errorText(error))}</article>`;
      return;
    }
    if (recoveredWorkspace) {
      const restored = sessions.find(session => session.id === recoveredWorkspace.selected &&
        draftOwners.has(session.id));
      if (restored) return selectSession(restored, { refresh: false });
      showEmpty("Choose a conversation. Recovered drafts are retained on this device.");
      return;
    }
    if (wantedSession) {
      const matches = sessions.filter(session => (!wantedHarness || wantedHarness === session.harness)
        && session.harness_session_id === wantedSession);
      const local = sessions.find(s => s.id === wantedSession && (!wantedHarness || wantedHarness === s.harness))
        || (matches.length === 1 && matches[0]);
      if (local) return openSessionById(local.id);
      if (matches.length > 1) return showEmpty("Choose a harness to open this session ID.");
      if (wantedHarness && wantedCwd) {
        try {
          const adopted = await H.backend("/api/sessions/adopt", "POST", {
            harness: wantedHarness,
            session_id: wantedSession,
            cwd: wantedCwd,
          });
          await loadSessions();
          return selectSession(sessions.find(session => session.id === adopted.id) || adopted);
        } catch (error) {
          const entry = harnesses.find((item) => item.id === wantedHarness);
          if (entry?.web?.mount) {
            toast("Could not open this session in Agent Harness; opening its Web UI.");
            try {
              return await openNative(wantedSession, wantedHarness);
            } catch (nativeError) {
              showEmpty(`Could not open ${wantedHarness} session ${wantedSession}: ${errorText(nativeError)}`);
              return;
            }
          }
          showEmpty(`Could not open ${wantedHarness} session ${wantedSession}: ${errorText(error)}`);
          return;
        }
      }
      const fallback = wantedHarness
        || harnesses.find((entry) => entry.web?.mount && entry.web?.handoff)?.id;
      const fallbackEntry = harnesses.find((entry) => entry.id === fallback);
      if (fallbackEntry?.web?.mount) {
        try {
          return await openNative(wantedSession, fallbackEntry.id);
        } catch (error) {
          showEmpty(`Could not open session ${wantedSession}: ${errorText(error)}`);
          return;
        }
      }
      showEmpty(`Session ${wantedSession} is not indexed on this machine.`);
      return;
    }
    if (wantedHarness && groupedHarnesses().some((entry) => entry.id === wantedHarness)) {
      filter = wantedHarness;
      renderFilter();
    }
    const candidate = preferredSession();
    if (candidate) return selectSession(candidate);
    showEmpty("Start a conversation with a configured harness.");
  }

  window.orqella.ready(async (ctx) => {
    context = ctx;
    const endAccess = () => {
      accessEnded = true;
      interruption++;
      ++selection;
      ++embed.generation;
      closeSocket();
      closeEmbedSocket();
      clearInterval(activityTimer);
      const note = document.createElement("p");
      note.setAttribute("role", "status");
      note.textContent = `Agent Harness access ended on ${ctx.node?.name || "this computer"}. Review access in Settings → Apps and reopen the workspace.`;
      // Keep pending UI callbacks scoped to an inert, invisible subtree.
      const retired = document.createElement("div");
      retired.hidden = retired.inert = true;
      retired.append(...document.body.children);
      document.body.append(retired, note);
    };
    if (!hasGrant(ctx,"backend")) return endAccess();
    window.orqella.onContext?.(next => {
      if (accessEnded) return;
      if (!hasGrant(next,"backend") || next.module?.remote_node !== ctx.module?.remote_node ||
          next.module?.installation_id !== ctx.module?.installation_id) return endAccess();
      const wasPaused = context.paused;
      if (next.paused || !hasGrant(next,"app.open")) interruption++;
      context = next;
      if (next.paused) {
        ++embed.generation;
        closeEmbedSocket();
        if (!$("startupShell").hidden) setStartupStatus("paused", "warn");
      } else if (wasPaused && embed.session?.status === "running") {
        connectEmbedded(embed.session);
      } else if (wasPaused && !$("startupShell").hidden) {
        setStartupStatus("check the destination before reopening", "warn");
      }
      if (!current) return;
      if (next.paused) {
        closeSocket();
        disconnected = true;
      } else if (wasPaused) connect();
      renderProgress();
    });
    await initRecovery();
    if (accessEnded) return;
    if (recoveredEmbedded && !explicitWorkspacePath()) {
      showStartupShell();
      try {
        const value = await H.backend("/api/registry");
        const entry = value.harnesses?.find(entry => entry.id === recoveredEmbedded.harness &&
          entry.enabled !== false && entry.tui?.command);
        if (!entry) {
          wireStartupShell();
          return showStartupMessage({ title: "Saved TUI unavailable",
            text: "Its harness is disabled or missing. Choose the Orqella workspace or review startup settings." });
        }
        return initEmbeddedStartup({ harness: entry }, recoveredEmbedded);
      } catch {
        wireStartupShell();
        return showStartupMessage({ title: "Saved TUI unavailable",
          text: "Could not verify its harness. Reconnect and reopen this view." });
      }
    }
    if (recoveredWorkspace || explicitWorkspacePath()) return initWorkspace();
    const startup = await loadStartup();
    if (accessEnded) return;
    if (!startup || startup.kind === "orqella" || !startup.harness) return initWorkspace();
    showStartupShell();
    if (startup.kind === "tui") return initEmbeddedStartup(startup);
    if (startup.kind === "web") return initWebStartup(startup);
    return initWorkspace();
  });
})();
