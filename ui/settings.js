(() => {
  const H = window.Harness;
  const $ = (id) => document.getElementById(id);
  let registry = { version: 1, default: "", harnesses: [] };
  let loaded = false;
  let dirty = false;
  let probes = {};

  const backend = (path, method = "GET", body) => H.backend(path, method, body);
  const say = (text, kind = "") => {
    $("status").textContent = text;
    $("status").className = `small ${kind === "bad" ? "bad" : kind === "ok" ? "ok" : "muted"}`;
  };

  // Build argv directly. Quotes group text; nothing is evaluated by a shell.
  function parseArgs(text) {
    const args = [];
    let quote = "";
    let word = null; // Distinguish no argument from an explicitly quoted "".
    for (let i = 0; i < text.length; i++) {
      const ch = text[i];
      if (!quote && /\s/.test(ch)) {
        if (word !== null) args.push(word);
        word = null;
        continue;
      }
      word ??= "";
      const next = text[i + 1];
      // Keep path separators literal unless they escape a delimiter or backslash.
      const escaped = next === '"' || next === "\\" || (!quote && /['\s]/.test(next));
      if (ch === "\\" && quote !== "'" && escaped) {
        word += text[++i];
      } else if (ch === quote) {
        quote = "";
      } else if (!quote && (ch === '"' || ch === "'")) {
        quote = ch;
      } else {
        word += ch;
      }
    }
    if (quote) throw new Error(`Close the ${quote === '"' ? "double" : "single"} quote in Arguments.`);
    if (word !== null) args.push(word);
    return args;
  }

  const argsText = (args) => (args || []).map((arg) =>
    arg && !/[\s'"\\]/.test(arg) ? arg : `"${arg.replace(/["\\]/g, "\\$&")}"`
  ).join("\n");
  const splitArgs = (value) => value.split("\n").map((line) => line.trim()).filter(Boolean);

  function delegationFields(entry) {
    return `<label class="config-check small"><input type="checkbox" data-field="delegate_fs" ${entry.delegate_fs ? "checked" : ""}><span><b>Delegate file access</b><small class="config-help">The harness can read and write files inside the session folder through the module.</small></span></label>
      <label class="config-check small"><input type="checkbox" data-field="delegate_terminal" ${entry.delegate_terminal ? "checked" : ""}><span><b>Delegate terminal</b><small class="config-help">The harness can run commands inside the session folder. Every command is logged.</small></span></label>`;
  }

  const parseEnv = (value) => {
    const env = {};
    for (const line of value.split("\n")) {
      const trimmed = line.trim();
      if (!trimmed) continue;
      const index = trimmed.indexOf("=");
      if (index <= 0) continue;
      env[trimmed.slice(0, index).trim()] = trimmed.slice(index + 1).trim();
    }
    return env;
  };
  const envText = (env) => Object.entries(env || {}).map(([key, value]) => `${key}=${value}`).join("\n");

  function renderDefault() {
    const choices = registry.harnesses.filter(entry => entry.enabled !== false && entry.command);
    const select = $("defaultAgent");
    if (!choices.some(entry => entry.id === registry.default)) registry.default = choices[0]?.id || "";
    select.replaceChildren(...choices.map(entry => new Option(entry.label, entry.id)));
    select.disabled = !choices.length;
    select.value = registry.default;
    const selected = choices.find(entry => entry.id === registry.default);
    $("defaultHint").textContent = !selected ? "Enable an agent with a command to choose a default."
      : selected.installed === false ? "This agent is unavailable on this machine. Install it or choose another agent."
      : "This does not change Build or existing conversations.";
    for (const card of $("harnessList").querySelectorAll(".harness-card")) {
      card.querySelector("[data-default]").hidden = registry.harnesses[card.dataset.index].id !== registry.default;
    }
  }

  $("defaultAgent").onchange = event => {
    registry.default = event.target.value;
    renderDefault();
    say("Default agent changed. Save settings to apply.");
  };

  function renderLanding() {
    const select = $("landing");
    if (!select) return;
    const options = H.landingOptions(registry);
    const current = options.some((option) => option.value === registry.landing)
      ? registry.landing
      : H.LANDING_ORQELLA;
    registry.landing = current;
    select.innerHTML = options
      .map((option) => `<option value="${H.escapeHtml(option.value)}">${H.escapeHtml(option.label)}</option>`)
      .join("");
    select.value = current;
    select.onchange = () => {
      registry.landing = select.value;
      renderLandingHint();
      say("Startup destination changed. Save settings to apply.", "");
    };
    renderLandingHint();
  }

  function renderLandingHint() {
    const hint = $("landingHint");
    if (!hint) return;
    const target = H.landingTarget(registry, registry.landing);
    if (!target) {
      hint.textContent = "The full Orqella conversation workspace loads.";
      return;
    }
    if (target.kind === "web") {
      hint.textContent = `Opens ${target.entry.label} in its own web app. The Orqella workspace is not loaded.`;
      return;
    }
    hint.textContent = `Opens ${target.entry.label} in an embedded terminal inside Agent Harness. It stays separate from the Terminal page, and the Orqella workspace is not loaded.`;
  }

  function render() {
    $("startupCard").hidden = $("registrySection").hidden = false;
    $("harnessList").innerHTML = registry.harnesses.map((entry, index) => {
      const probe = probes[entry.id] || (entry.installed === false ? entry : null);
      const probeChip = !probe
        ? `<span class="chip">unchecked</span>`
        : probe.installed
          ? `<span class="chip ok" title="${H.escapeHtml(probe.command || "")}">installed${probe.version ? " · " + H.escapeHtml(probe.version) : ""}</span>`
          : `<span class="chip bad" title="${H.escapeHtml(probe.error || "")}">not installed</span>`;
      return `<article class="card flat harness-card" data-index="${index}">
        <div class="row spread wrap">
          <div class="row wrap harness-title">
            <label class="config-check small"><input type="checkbox" data-field="enabled" ${entry.enabled !== false ? "checked" : ""}><span><b>${H.escapeHtml(entry.label)}</b></span></label>
            <span class="chip">${entry.kind === "acp" ? "ACP" : "One-shot command"}</span>
            <span class="chip mono">${H.escapeHtml(entry.id)}</span>
            <span class="chip ok" data-default hidden>default</span>
            ${entry.builtin ? `<span class="chip">built-in</span>` : ""}
            ${probeChip}
          </div>
          <div class="row wrap">
            <button class="button ghost small-button" type="button" data-probe="${H.escapeHtml(entry.id)}">Probe</button>
            ${entry.builtin ? "" : `<button class="button ghost small-button" type="button" data-remove="${index}">Remove</button>`}
          </div>
        </div>
        <div class="form-grid harness-fields">
          <label><span class="form-label">Label</span><input class="field" data-field="label" value="${H.escapeHtml(entry.label)}" autocomplete="off"></label>
          <label><span class="form-label">Command</span><input class="field mono" data-field="command" value="${H.escapeHtml(entry.command)}" autocomplete="off" placeholder="/path/to/agent"></label>
          ${entry.kind === "acp" ? `<label><span class="form-label">Transport</span><select class="field" data-field="transport">
            <option value="acp" ${(entry.transport || "acp") === "acp" ? "selected" : ""}>ACP over stdio</option>
            <option value="opencode" ${entry.transport === "opencode" ? "selected" : ""}>Shared service API</option>
          </select></label>
          <p class="config-help wide">The shared service API uses the harness's managed HTTP service, so sessions are live in the harness's own clients too.</p>` : ""}
          <label class="wide"><span class="form-label">Arguments — separate by spaces or lines, quote values containing spaces</span><textarea class="field" data-field="args" rows="2" spellcheck="false">${H.escapeHtml(argsText(entry.args))}</textarea></label>
          <label class="wide"><span class="form-label">Environment — KEY=VALUE, ${"${VAR}"} reads the daemon environment</span><textarea class="field" data-field="env" rows="2" spellcheck="false">${H.escapeHtml(envText(entry.env))}</textarea></label>
          <label class="wide"><span class="form-label">Login hint</span><input class="field" data-field="login_hint" value="${H.escapeHtml(entry.login_hint || "")}" autocomplete="off"></label>
          <div class="wide web-fields">
            <p class="form-label">Web workspace</p>
            <div class="form-grid">
              <label><span class="form-label">Mount</span><input class="field mono" data-field="web_mount" value="${H.escapeHtml(entry.web?.mount || "")}" autocomplete="off" placeholder="proxy mount id"></label>
              <label><span class="form-label">URL</span><input class="field mono" data-field="web_url" value="${H.escapeHtml(entry.web?.url || "")}" autocomplete="off" placeholder="http://127.0.0.1:PORT"></label>
              <label><span class="form-label">Session path</span><input class="field mono" data-field="web_path" value="${H.escapeHtml(entry.web?.path || "")}" autocomplete="off" placeholder="/session/{session}"></label>
              <label><span class="form-label">Handoff</span><select class="field" data-field="web_handoff"><option value="" ${!entry.web?.handoff ? "selected" : ""}>None</option><option value="opencode" ${entry.web?.handoff === "opencode" ? "selected" : ""}>Managed service</option></select></label>
            </div>
            <p class="config-help">A mount adds a <b>Web UI</b> startup destination for this harness. The handoff driver handles any start or authentication step.</p>
          </div>
          <div class="wide tui-fields">
            <p class="form-label">Terminal workspace</p>
            <div class="form-grid">
              <label><span class="form-label">Command</span><input class="field mono" data-field="tui_command" value="${H.escapeHtml(entry.tui?.command || "")}" autocomplete="off" placeholder="opencode"></label>
              <label class="wide"><span class="form-label">Arguments — one per line</span><textarea class="field" data-field="tui_args" rows="1" spellcheck="false">${H.escapeHtml((entry.tui?.args || []).join("\n"))}</textarea></label>
            </div>
            <p class="config-help">Adds a <b>TUI</b> startup destination that opens this command in the embedded terminal inside Agent Harness. Leave blank to hide the option.</p>
          </div>
          ${entry.kind === "acp" ? `<label><span class="form-label">Fallback command</span><input class="field mono" data-field="fallback_command" value="${H.escapeHtml(entry.fallback?.command || "")}" autocomplete="off" placeholder="npx"></label>
          <label class="wide"><span class="form-label">Fallback arguments — quote values containing spaces</span><textarea class="field" data-field="fallback_args" rows="2" spellcheck="false">${H.escapeHtml(argsText(entry.fallback?.args))}</textarea></label>` : ""}
        </div>
        ${entry.kind === "acp" ? `<div class="row wrap harness-flags">${delegationFields(entry)}</div>` : ""}
      </article>`;
    }).join("");
    wireRows();
    renderDefault();
    renderLanding();
    requestAnimationFrame(reportHeight);
  }

  function wireRows() {
    for (const card of $("harnessList").querySelectorAll(".harness-card")) {
      card.onchange = event => {
        const field = event.target.dataset.field;
        if (!["enabled", "command", "label", "web_mount", "tui_command"].includes(field)) return;
        const entry = registry.harnesses[card.dataset.index];
        const value = event.target.value.trim();
        if (field === "enabled") entry.enabled = event.target.checked;
        if (field === "label") entry.label = value || entry.id;
        if (field === "command") {
          entry.command = value;
          delete entry.installed;
        }
        if (field === "web_mount") entry.web = { ...entry.web, mount: value };
        if (field === "tui_command") entry.tui = { ...entry.tui, command: value };
        renderDefault();
        renderLanding();
        say("Save settings to apply changes.");
      };
    }
    $("harnessList").querySelectorAll("[data-probe]").forEach((button) => {
      button.onclick = async () => {
        button.disabled = true;
        try {
          const probe = await backend("/api/registry/probe", "POST", { id: button.dataset.probe });
          if (!button.isConnected || $("save").disabled) return;
          probes[button.dataset.probe] = probe;
          registry = collect();
          registry.harnesses.find(entry => entry.id === button.dataset.probe).installed = probe.installed;
          render();
          say(`Probed ${button.dataset.probe}.`, "ok");
        } catch (error) {
          if (button.isConnected) say(error.message || "Probe failed.", "bad");
        } finally {
          button.disabled = false;
        }
      };
    });
    $("harnessList").querySelectorAll("[data-remove]").forEach((button) => {
      button.onclick = () => {
        const index = Number(button.dataset.remove);
        const entry = registry.harnesses[index];
        if (!entry || entry.builtin) return;
        try {
          registry = collect(index);
          dirty = true;
        } catch (error) {
          say(error.message, "bad");
          return;
        }
        render();
        say(`${entry.label} removed. Save settings to apply or reload to undo.`);
      };
    });
  }

  function collect(removeIndex) {
    const harnesses = [];
    $("harnessList").querySelectorAll(".harness-card").forEach((card) => {
      const index = Number(card.dataset.index);
      const entry = registry.harnesses[index];
      if (!entry || index === removeIndex) return;
      if (!card.querySelector("[data-edited]")) {
        harnesses.push(entry);
        return;
      }
      const field = (name) => card.querySelector(`[data-field="${name}"]`);
      const value = (name) => field(name)?.value ?? "";
      const checked = (name) => !!field(name)?.checked;
      const argv = (name, original) => {
        const input = field(name);
        if (input.value === input.defaultValue) return original || [];
        try {
          return parseArgs(input.value);
        } catch (error) {
          input.setCustomValidity(error.message);
          input.reportValidity();
          input.oninput = () => input.setCustomValidity("");
          throw new Error(`${entry.label}: ${error.message}`);
        }
      };
      const next = {
        ...entry,
        label: value("label").trim() || entry.id,
        command: value("command").trim(),
        args: argv("args", entry.args),
        env: field("env").value === field("env").defaultValue ? entry.env : parseEnv(value("env")),
        login_hint: value("login_hint").trim(),
        delegate_fs: checked("delegate_fs"),
        delegate_terminal: checked("delegate_terminal"),
        enabled: checked("enabled"),
      };
      next.transport = entry.kind === "acp" ? (value("transport") || "acp") : "acp";
      const webMount = value("web_mount").trim();
      next.web = webMount
        ? {
            mount: webMount,
            url: value("web_url").trim(),
            path: value("web_path").trim(),
            handoff: value("web_handoff"),
          }
        : null;
      const tuiCommand = value("tui_command").trim();
      next.tui = tuiCommand
        ? { command: tuiCommand, args: splitArgs(value("tui_args")) }
        : null;
      if (entry.kind === "acp") {
        const command = value("fallback_command").trim();
        next.fallback = command ? { command, args: argv("fallback_args", entry.fallback?.args) } : null;
      }
      harnesses.push(next);
    });
    const result = {
      version: registry.version || 1,
      revision: registry.revision,
      default: registry.default,
      landing: registry.landing || H.LANDING_ORQELLA,
      harnesses,
    };
    if (result.landing !== H.LANDING_ORQELLA && !H.landingTarget(result, result.landing)) {
      result.landing = H.LANDING_ORQELLA;
    }
    return result;
  }

  function setBusy(busy) {
    $("reload").disabled = busy;
    $("save").disabled = $("addCustom").disabled = busy || !loaded || !$("saveWarning").hidden;
    $("startupCard").inert = $("registrySection").inert = busy;
  }

  function blockSave(message) {
    $("saveWarning").hidden = false;
    $("saveWarning").textContent = message;
    say("");
  }

  function acceptSettings(next, message) {
    if (!next?.revision || !Array.isArray(next.harnesses)) {
      blockSave("This agent service cannot verify settings changes. Update Agent Harness and reload.");
      return;
    }
    registry = next;
    probes = {};
    loaded = true;
    dirty = false;
    $("saveWarning").hidden = true;
    render();
    say(message, "ok");
  }

  async function save() {
    setBusy(true);
    try {
      const draft = collect();
      draft.save_id = Array.from(crypto.getRandomValues(new Uint8Array(16)),
        byte => byte.toString(16).padStart(2, "0")).join("");
      let saved;
      try {
        saved = await backend("/api/registry", "PUT", draft);
      } catch (error) {
        // The write may already be durable. Read once, never replay or
        // advance the editor's baseline to a different writer's revision.
        say("Checking whether the settings were saved…");
        try {
          saved = await backend("/api/registry");
        } catch {
          blockSave("Save not confirmed. Copy your edits, then reload to check the saved settings.");
          return;
        }
        if (saved?.revision === draft.revision) {
          say(`Save not confirmed. ${error.message || "Check your settings."}`, "bad");
          return;
        }
      }
      if (saved?.last_save !== draft.save_id || saved.revision === draft.revision) {
        blockSave("Agent settings changed or the service restarted. Copy your edits, then reload before saving again.");
        return;
      }
      acceptSettings(saved, "Settings saved.");
    } catch (error) {
      say(error.message || "Could not save the settings.", "bad");
    } finally {
      setBusy(false);
    }
  }

  async function reload() {
    setBusy(true);
    try {
      acceptSettings(await backend("/api/registry"), "Settings loaded.");
    } catch (error) {
      say(error.message || "Could not load the settings.", "bad");
    } finally {
      setBusy(false);
    }
  }

  $("save").onclick = save;
  // A sandboxed settings frame cannot rely on a browser confirm() prompt.
  $("reload").onclick = () => {
    if (!dirty) return reload();
    setBusy(true);
    $("discard").hidden = false;
    $("keepDraft").focus();
  };
  $("keepDraft").onclick = () => {
    $("discard").hidden = true;
    setBusy(false);
    $("reload").focus();
  };
  $("discardDraft").onclick = async () => {
    $("discard").hidden = true;
    await reload();
    $("reload").focus();
  };
  $("startupCard").oninput = () => { dirty = true; };
  $("harnessList").oninput = event => {
    dirty = true;
    event.target.dataset.edited = "";
  };

  function updateCustomKind() {
    const acp = $("customKind").value === "acp";
    $("customHelp").textContent = acp
      ? "Enter the executable for any ACP v1 agent or adapter. Put its startup flags in Arguments. Prompts are sent over stdio."
      : "Run once per prompt. Use {prompt} in an argument or the prompt is appended. JSON output can include sessionID, session_id, thread_id or conversation_id.";
    $("customArgs").placeholder = acp ? 'acp --profile "My team"' : "--print {prompt}";
    $("customDelegation").hidden = !acp;
    $("customError").hidden = true;
  }

  $("customDelegation").innerHTML = delegationFields({});
  $("customKind").onchange = updateCustomKind;
  updateCustomKind();
  $("customForm").onsubmit = (event) => {
    event.preventDefault();
    const kind = $("customKind").value;
    const id = $("customId").value.trim().toLowerCase();
    const label = $("customLabel").value.trim() || id;
    const command = $("customCommand").value.trim();
    const fail = (message) => {
      $("customError").textContent = message;
      $("customError").hidden = false;
    };
    if (!/^[a-z0-9][a-z0-9._-]{0,63}$/.test(id)) return fail("Start the ID with a letter or digit. Use only letters, digits, dots, dashes or underscores.");
    if (registry.harnesses.some((entry) => entry.id === id)) return fail("That ID already exists.");
    if (!command) return fail("A command is required.");
    let args;
    try {
      args = parseArgs($("customArgs").value);
      registry = collect();
    } catch (error) {
      return fail(error.message);
    }
    if (kind === "exec" && !args.length) args.push("{prompt}");
    const delegates = (name) => kind === "acp" && $("customDelegation").querySelector(`[data-field="${name}"]`).checked;
    registry.harnesses.push({
      id,
      label,
      kind,
      transport: "acp",
      command,
      args,
      env: {},
      login_hint: "",
      delegate_fs: delegates("delegate_fs"),
      delegate_terminal: delegates("delegate_terminal"),
      builtin: false,
      enabled: true,
      tui: null,
    });
    dirty = true;
    $("customForm").reset();
    updateCustomKind();
    render();
    say(`${label} added. Save settings to apply it.`, "ok");
  };

  let heightTimer = null;
  function reportHeight() {
    clearTimeout(heightTimer);
    heightTimer = setTimeout(() => {
      const height = Math.ceil(Math.max(document.documentElement.scrollHeight, document.body.scrollHeight));
      parent.postMessage({ type: "orqella:frame-height", height }, "*");
    }, 30);
  }

  if (window.ResizeObserver) {
    const observer = new ResizeObserver(reportHeight);
    observer.observe(document.body);
    observer.observe(document.documentElement);
    const list = document.getElementById("harnessList");
    if (list) observer.observe(list);
  }
  window.addEventListener("load", reportHeight);
  window.addEventListener("resize", reportHeight);
  requestAnimationFrame(reportHeight);

  window.orqella.ready(reload);
})();
