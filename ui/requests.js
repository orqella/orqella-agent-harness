/* Live requests belong to the selected session, outside transcript replay. */
(() => {
  let nextId = 0;
  const list = (value) => Array.isArray(value) ? value : [];
  const pretty = (value) => typeof value === "string" ? value : JSON.stringify(value, null, 2);

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }

  function button(label, click, primary = false) {
    const node = el("button", primary ? "button" : "button ghost", label);
    node.type = "button";
    node.onclick = click;
    return node;
  }

  function details(parent, label, render) {
    const box = el("details", "request-details");
    box.append(el("summary", "", label));
    box.ontoggle = () => {
      if (!box.open) return;
      box.ontoggle = null;
      render(box);
    };
    parent.append(box);
    return box;
  }

  function permission({ event, body, actions }, respond) {
    const tool = event.tool_call || {};
    const raw = tool.raw_input;
    body.append(el("h3", "", tool.title || tool.kind || "Run a tool"));

    // Show the actual target even when the agent supplies a short display title.
    // Preserve argv boundaries; joining with spaces can change a command's meaning.
    const targets = new Set();
    for (const location of list(tool.locations)) {
      if (location?.path) targets.add(location.path + (location.line == null ? "" : `:${location.line}`));
    }
    if (typeof raw === "string" || Array.isArray(raw)) targets.add(pretty(raw));
    for (const source of [raw, raw?.input, raw?.metadata]) {
      if (!source || typeof source !== "object") continue;
      for (const key of ["command", "cmd", "argv", "args", "cwd", "workdir", "workingDirectory",
        "working_directory", "path", "filePath", "file_path", "file", "url", "resources", "patterns", "save"]) {
        if (source[key] == null || (Array.isArray(source[key]) && !source[key].length)) continue;
        const value = pretty(source[key]);
        if (!targets.has(value)) targets.add(`${key}: ${value}`);
      }
    }
    if (raw?.truncated) body.append(el("strong", "request-error", "Tool input was truncated by the host."));
    if (targets.size) body.append(el("pre", "request-target", [...targets].join("\n")));

    for (const item of list(tool.content)) {
      const content = item?.content ?? item;
      if (content?.type === "diff") {
        details(body, `Proposed changes${content.path ? ` · ${content.path}` : ""}`, (box) => {
          const diff = el("div", "request-diff");
          // Only the shared, HTML-escaping diff renderer produces markup.
          diff.innerHTML = window.Harness.diff(content.oldText, content.newText);
          box.append(diff);
        });
      } else if (content?.type === "text") {
        body.append(el("div", "request-text", content.text));
      } else {
        details(body, content?.type || "Tool content", (box) => box.append(el("pre", "", pretty(content))));
      }
    }
    if (tool.call_id || tool.kind || raw != null) {
      const box = details(body, "Tool details", (panel) => {
        if (tool.kind) panel.append(el("div", "", `Kind: ${tool.kind}`));
        if (tool.call_id) panel.append(el("div", "", `Call: ${tool.call_id}`));
        if (raw != null) panel.append(el("pre", "", pretty(raw)));
      });
      box.open = raw != null && !targets.size;
    }
    for (const option of list(event.options)) {
      if (option?.option_id == null) continue;
      const label = option.name || option.option_id;
      actions.append(button(label, () => respond({ option_id: option.option_id }), option.kind === "allow_once"));
    }
    if (!actions.childElementCount) actions.append(el("span", "request-error", "The agent supplied no choices."));
  }

  function choices(spec) {
    if (spec.type === "boolean") return [{ const: true, title: "Yes" }, { const: false, title: "No" }];
    const source = spec.type === "array" ? spec.items : spec;
    if (!source?.enum) return source?.oneOf ?? source?.anyOf;
    return list(source.enum).map((value, i) => ({ const: value, title: source.enumNames?.[i] ?? value }));
  }

  function constraintHint(spec) {
    const hints = [];
    if (spec.minimum != null) hints.push(`Min ${spec.minimum}`);
    if (spec.maximum != null) hints.push(`Max ${spec.maximum}`);
    if (spec.minLength != null) hints.push(`At least ${spec.minLength} characters`);
    if (spec.maxLength != null) hints.push(`Up to ${spec.maxLength} characters`);
    if (spec.minItems != null) hints.push(`Choose at least ${spec.minItems}`);
    if (spec.maxItems != null) hints.push(`Choose up to ${spec.maxItems}`);
    if (spec.format === "date-time") hints.push("ISO date and time, e.g. 2026-01-01T12:00:00Z");
    if (spec.format === "uri") hints.push("URI");
    if (spec.format === "email") hints.push("Email address");
    if (spec.pattern) hints.push(`Pattern: ${spec.pattern}`);
    return hints.join(" · ");
  }

  function validate(value, spec, required) {
    if (value === undefined) return required ? "Answer this question." : "";
    if (Array.isArray(value)) {
      const min = spec.minItems ?? (required ? 1 : 0);
      if (new Set(value).size !== value.length) return "Enter each answer only once.";
      if (value.length < min) return `Choose at least ${min}.`;
      if (spec.maxItems != null && value.length > spec.maxItems) return `Choose up to ${spec.maxItems}.`;
    } else if (typeof value === "number") {
      if (!Number.isFinite(value)) return "Enter a number.";
      if (spec.type === "integer" && !Number.isSafeInteger(value)) return "Enter a whole number within the supported range.";
      if (spec.minimum != null && value < spec.minimum) return `Enter ${spec.minimum} or more.`;
      if (spec.maximum != null && value > spec.maximum) return `Enter ${spec.maximum} or less.`;
    } else if (typeof value === "string") {
      const length = [...value].length;
      if (spec.minLength != null && length < spec.minLength) return `Enter at least ${spec.minLength} characters.`;
      if (spec.maxLength != null && length > spec.maxLength) return `Enter up to ${spec.maxLength} characters.`;
      if (spec.format === "date-time" && (!/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)$/i.test(value)
        || !Number.isFinite(Date.parse(value)))) return "Enter a date and time with a time zone.";
    }
    return "";
  }

  // The agent controls both the regex and potentially the default answer.
  // Keep pathological patterns off the UI thread and bound their runtime.
  async function checkPatterns(checks) {
    const source = `onmessage = ({ data }) => {
      for (const [title, pattern, value] of data) {
        try {
          if (!new RegExp(pattern, "u").test(value)) return postMessage(title + ": match the requested pattern.");
        } catch {
          return postMessage(title + ": the agent supplied an invalid pattern.");
        }
      }
      postMessage("");
    };`;
    const url = URL.createObjectURL(new Blob([source], { type: "text/javascript" }));
    let worker, timer;
    try {
      worker = new Worker(url);
      return await new Promise((resolve) => {
        worker.onmessage = ({ data }) => resolve(data);
        worker.onerror = () => resolve("Couldn’t check the requested pattern.");
        timer = setTimeout(() => resolve("The requested pattern took too long to check."), 1000);
        worker.postMessage(checks);
      });
    } finally {
      clearTimeout(timer);
      worker?.terminate();
      URL.revokeObjectURL(url);
    }
  }

  function field(parent, key, spec, required) {
    const id = `request-field-${++nextId}`;
    const group = el("fieldset", "request-field");
    const title = spec.title || key || "Answer";
    const legend = el("legend", "", title);
    legend.append(el("span", "small muted", required ? "Required" : "Optional"));
    group.append(legend);
    const hint = [spec.description, constraintHint(spec)].filter(Boolean).join("\n");
    const help = el("div", "small muted request-text", hint);
    help.id = `${id}-hint`;
    const error = el("div", "request-error");
    error.id = `${id}-error`;
    error.setAttribute("role", "alert");
    group.append(help);
    parent.append(group);

    const controls = [];
    function control(tag, type, className) {
      const node = el(tag, className);
      if (tag === "input") node.type = type;
      node.setAttribute("autocomplete", "off");
      node.setAttribute("aria-describedby", `${help.id} ${error.id}`);
      controls.push(node);
      return node;
    }

    const options = choices(spec);
    const multiple = spec.type === "array";
    const freeList = multiple && spec.items?.type === "string" && options == null;
    let read;
    if (!["string", "boolean", "integer", "number", "array"].includes(spec.type)
      || (!freeList && (multiple || options != null) && !list(options).length)
      || list(options).some((option) => option?.const == null)) {
      group.append(el("div", "request-error", "This field is not supported."));
      return null;
    }
    if (multiple || options) {
      const row = el("div", "request-choices");
      const items = freeList ? list(spec.items.examples).map((value, i) => ({
        const: value, title: spec.items.enumNames?.[i] ?? value,
      })) : [...options];
      if (!required && !multiple) items.push({ title: "No answer", const: undefined });
      for (const item of items) {
        const label = el("label", "config-check");
        const input = control("input", multiple ? "checkbox" : "radio");
        input.name = id;
        input.value = item.const ?? "";
        input.checked = multiple ? list(spec.default).includes(item.const) : (spec.default ?? undefined) === item.const;
        const text = el("span", "", item.title ?? item.const);
        if (item.description) text.append(el("small", "muted", item.description));
        label.append(input, text);
        row.append(label);
      }
      if (items.length) group.append(row);
      let other;
      if (freeList) {
        const label = el("label", "request-other", items.length ? "Other answers, one per line" : "One answer per line");
        other = control("textarea", "", "field");
        other.value = list(spec.default).filter((value) => !items.some((item) => item.const === value)).join("\n");
        label.append(other);
        group.append(label);
      }
      read = () => {
        const selected = items.filter((_, i) => controls[i].checked).map((item) => item.const);
        if (!multiple) return selected[0];
        if (other) selected.push(...other.value.split("\n").filter(Boolean));
        return selected.length || required ? selected : undefined;
      };
    } else {
      const numeric = spec.type !== "string";
      const type = numeric ? "number" : ({ email: "email", uri: "url", date: "date" }[spec.format] || "text");
      const examples = list(spec.examples);
      const multiline = type === "text" && !examples.length && (spec.default?.includes?.("\n") || spec.maxLength > 160);
      const input = control(multiline ? "textarea" : "input", type, "field");
      input.id = id;
      const label = el("label", "", title);
      label.htmlFor = id;
      legend.firstChild.replaceWith(label);
      input.required = required;
      input.placeholder = spec.placeholder || "";
      if (examples.length) {
        const suggestions = el("datalist");
        suggestions.id = `${id}-suggestions`;
        for (const [i, value] of examples.entries()) {
          const option = el("option", "", spec.enumNames?.[i] ?? value);
          option.value = value;
          suggestions.append(option);
        }
        input.setAttribute("list", suggestions.id);
        group.append(suggestions);
      }
      if (numeric) {
        input.step = spec.type === "integer" ? "1" : "any";
        if (spec.minimum != null) input.min = spec.minimum;
        if (spec.maximum != null) input.max = spec.maximum;
      }
      input.value = spec.default ?? "";
      group.append(input);
      read = () => input.value === "" ? undefined : numeric ? input.valueAsNumber : input.value;
    }
    group.append(error);
    group.oninput = () => {
      error.textContent = "";
      for (const control of controls) control.removeAttribute("aria-invalid");
    };
    return () => {
      const value = read();
      const first = controls[0];
      const message = first.validity.badInput || first.validity.typeMismatch
        ? first.validationMessage : validate(value, spec, required);
      error.textContent = message;
      if (message) for (const control of controls) control.setAttribute("aria-invalid", "true");
      return { key, value, invalid: message ? first : null };
    };
  }

  function question({ event, body, actions }, respond) {
    const schema = event.schema || {};
    body.append(el("h3", "", schema.title || event.message || "Answer a question"));
    if (schema.title && event.message && schema.title !== event.message) body.append(el("div", "request-text", event.message));
    if (schema.description) body.append(el("div", "request-text muted", schema.description));
    const fields = [];
    const required = new Set(list(schema.required));
    for (const [key, spec] of Object.entries(schema.properties || {})) {
      const read = field(body, key, spec || {}, required.has(key));
      if (read) {
        fields.push(read);
        required.delete(key);
      }
    }
    actions.append(button("Cancel", () => respond({ action: "cancel" })),
      button("Decline", () => respond({ action: "decline" })));
    if (required.size || !event.schema || (schema.type && schema.type !== "object")) {
      body.append(el("div", "request-error", "This form can’t be completed here. You can decline or cancel."));
      return;
    }
    actions.append(button("Submit", () => {
      const answers = fields.map((read) => read());
      const failed = answers.find((answer) => answer.invalid);
      if (failed) {
        failed.invalid.focus();
        return;
      }
      const content = Object.fromEntries(answers.filter(({ value }) => value !== undefined).map(({ key, value }) => [key, value]));
      respond({ action: "accept", content });
    }, true));
  }

  // A ready snapshot can reorder object keys and omit stream metadata.
  function sameContent(a, b) {
    if (a === b) return true;
    if (!a || !b || typeof a !== "object" || typeof b !== "object" || Array.isArray(a) !== Array.isArray(b)) return false;
    const keys = Object.keys(a);
    return keys.length === Object.keys(b).length
      && keys.every((key) => Object.hasOwn(b, key) && sameContent(a[key], b[key]));
  }

  window.HarnessRequests = class HarnessRequests {
    constructor(container, { onRespond, onChange = () => {}, agent = () => "Agent" }) {
      this.container = container;
      this.onRespond = onRespond;
      this.onChange = onChange;
      this.agent = agent;
      this.pending = new Map();
      container.classList.add("harness-requests");
      container.setAttribute("role", "region");
      container.setAttribute("aria-label", "Pending requests");
      container.hidden = true;
      const head = el("div", "request-head");
      this.label = el("div", "request-label");
      this.label.setAttribute("role", "status");
      this.pager = el("div", "request-pager");
      this.position = el("span");
      this.position.setAttribute("role", "status");
      const prev = button("‹", () => this.move(-1));
      const next = button("›", () => this.move(1));
      prev.setAttribute("aria-label", "Previous request");
      next.setAttribute("aria-label", "Next request");
      this.pager.append(prev, this.position, next);
      head.append(this.label, this.pager);
      container.replaceChildren(head);
    }

    reset() {
      for (const item of this.pending.values()) item.card.remove();
      this.pending.clear();
      this.show();
    }

    sync(events) {
      const keep = new Set();
      for (const event of list(events)) {
        const item = this.upsert(event);
        if (!item) continue;
        keep.add(item.key);
        if (item.sending) this.state(item, false, "Still pending. Review your response and retry.");
      }
      for (const [key, item] of this.pending) {
        if (keep.has(key)) continue;
        item.card.remove();
        this.pending.delete(key);
      }
      this.show();
    }

    add(event) {
      if (this.upsert(event)) this.show();
    }

    upsert(event) {
      if (event?.request_id == null || !["permission_request", "form_request"].includes(event.type)) return;
      const key = event.request_id;
      const prior = this.pending.get(key);
      const isForm = event.type === "form_request";
      const fields = isForm ? ["child_id", "message", "schema"] : ["child_id", "tool_call", "options"];
      if (prior?.isForm === isForm && fields.every((name) => sameContent(prior.event[name], event[name]))) {
        prior.event = event;
        return prior;
      }
      prior?.card.remove();
      const card = el("section", "request-card");
      card.hidden = true;
      const body = el("div", "request-body");
      body.setAttribute("role", "group");
      body.tabIndex = 0;
      const footer = el("div", "request-footer");
      const status = el("div", "request-status");
      status.setAttribute("role", "status");
      status.tabIndex = -1;
      const actions = el("div", "request-actions");
      const item = { key, event, card, body, status, actions, isForm };
      const respond = (decision) => this.respond(item, decision);
      if (isForm) question(item, respond);
      else permission(item, respond);
      footer.append(status, actions);
      card.append(body, footer);
      this.container.append(card);
      this.pending.set(key, item);
      return item;
    }

    resolve(event) {
      // The sidecar uses permission_resolved for both permissions and forms.
      const key = event.request_id;
      const item = this.pending.get(key);
      if (!item) return;
      const focused = item.card.contains(document.activeElement);
      item.card.remove();
      this.pending.delete(key);
      this.show();
      if (focused) this.focus();
    }

    move(step) {
      const keys = [...this.pending.keys()];
      this.active = keys[(keys.indexOf(this.active) + step + keys.length) % keys.length];
      this.show();
    }

    show() {
      const current = this.pending.get(this.active) || this.pending.values().next().value;
      if (this.active !== current?.key) this.container.scrollTop = 0;
      this.active = current?.key;
      this.container.hidden = !current;
      const count = this.pending.size;
      const lostPager = count < 2 && this.pager.contains(document.activeElement);
      this.pager.hidden = count < 2;
      for (const item of this.pending.values()) item.card.hidden = item !== current;
      this.label.replaceChildren();
      if (current) {
        const pos = [...this.pending.keys()].indexOf(this.active) + 1;
        this.position.textContent = `${pos} of ${count}`;
        const title = current.isForm ? "Question" : "Permission requested";
        const who = [this.agent() || "Agent", current.event.child_title].filter(Boolean).join(" / ");
        this.label.append(el("strong", "", title), el("span", "", who));
        current.body.setAttribute("aria-label", `${title} from ${who}, ${this.position.textContent}`);
      }
      if (lostPager) this.focus();
      this.onChange();
    }

    focus() {
      this.pending.get(this.active)?.body.focus();
    }

    state(item, sending, message) {
      item.sending = sending;
      item.status.textContent = message;
      item.status.classList.toggle("request-error", !sending);
      if (sending && item.actions.contains(document.activeElement)) item.status.focus();
      for (const node of item.card.querySelectorAll("button, input, textarea")) node.disabled = !!sending;
      item.status.parentElement.scrollTop = 0;
    }

    async respond(item, decision) {
      if (item.sending || this.active !== item.key || this.pending.get(item.key) !== item) return;
      const attempt = Symbol();
      const checks = [];
      for (const [key, value] of Object.entries(decision.content || {})) {
        const spec = item.event.schema.properties[key];
        if (spec.pattern && typeof value === "string") checks.push([spec.title || key, spec.pattern, value]);
      }
      this.state(item, attempt, checks.length ? "Checking answers…" : "Sending…");
      const current = () => this.pending.get(item.key) === item && item.sending === attempt;
      try {
        if (checks.length) {
          const error = await checkPatterns(checks);
          if (!current()) return;
          if (error) return this.state(item, false, error);
          item.status.textContent = "Sending…";
        }
        await this.onRespond(item.event, decision);
        if (current()) item.status.textContent = "Sent. Waiting for confirmation…";
      } catch (error) {
        if (!current()) return;
        const reason = error?.message || (typeof error === "string" ? error : "");
        this.state(item, false, `Couldn’t send. ${reason} Choose an action to retry.`);
      }
    }
  };
})();
