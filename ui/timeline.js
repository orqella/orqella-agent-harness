/* Ordered conversation parts. The workspace owns the scroll position and requests. */
(() => {
  const H = window.Harness;
  const node = (tag, cls, text) => {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text != null) el.textContent = text;
    return el;
  };
  const list = (value) => Array.isArray(value) ? value : [];
  const string = (...values) => values.find((v) => typeof v === "string" && v.trim()) || "";
  const brief = (s) => s.length > 140 ? `${s.slice(0, 139)}…` : s;
  const unwrap = (item) => item?.type === "content" ? item.content : item;
  const duration = (ms) => !Number.isFinite(ms) || ms < 0 ? ""
    : ms < 1000 ? `${ms}ms` : `${Math.round(ms / 100) / 10}s`;
  const pretty = (data) => typeof data === "string" ? data : JSON.stringify(data, null, 2);
  const finished = (s) => ["completed", "success", "succeeded", "done"].includes(s);
  const failure = (s) => ["failed", "error", "rejected", "denied", "cancelled", "canceled",
    "interrupted", "aborted", "timeout", "timed_out", "killed"].includes(s);

  // Leave existing controls, selections and scrollable output in place.
  function arrange(parent, elements) {
    let next = parent.firstChild;
    for (const el of elements) {
      if (el !== next) parent.insertBefore(el, next);
      next = el.nextSibling;
    }
    while (next) {
      const rest = next.nextSibling;
      next.remove();
      next = rest;
    }
  }

  function image(content) {
    const mime = content.mimeType || "image/png";
    if (!/^image\/(png|jpe?g|gif|webp|avif|bmp)$/i.test(mime) || !content.data) {
      return node("span", "tl-note", `Image unavailable (${mime})`);
    }
    const el = node("img", "tl-image");
    el.alt = string(content.alt, content.name, "Attached image");
    el.loading = "lazy";
    el.decoding = "async";
    el.src = `data:${mime};base64,${content.data}`;
    return el;
  }

  // Markdown is always rendered through common.js (the bundled sanitizer).
  // Keep matching blocks in place, e.g. a reader's selection in an earlier
  // paragraph or the horizontal scroll position of a finished code fence.
  function rich(body, text) {
    const template = node("template");
    template.innerHTML = H.markdown(text);
    const next = template.content;
    next.querySelectorAll("style, form").forEach((el) => el.remove());
    next.querySelectorAll("[style], [class], [id], [name]").forEach((el) => {
      for (const attr of ["style", "id", "name"]) el.removeAttribute(attr);
      if (el.tagName !== "CODE" || !/^language-[\w+-]+$/.test(el.className)) el.removeAttribute("class");
    });
    let old = body.firstChild;
    while (old && next.firstChild && old.isEqualNode(next.firstChild)) {
      old = old.nextSibling;
      next.firstChild.remove();
    }
    while (old) {
      const rest = old.nextSibling;
      old.remove();
      old = rest;
    }
    body.append(next);
  }

  // Outputs can be full replacements, including the empty string. Keep the
  // same <pre> and append only the new suffix for growing logs.
  function updateLog(el, value) {
    const text = H.stripAnsi(value);
    const old = el.firstChild;
    if (old && text.startsWith(old.data)) {
      if (text.length > old.length) old.appendData(text.slice(old.length));
    } else el.textContent = text;
  }

  function describe(data) {
    const input = data.raw_input || {};
    const diffs = list(data.content).filter((c) => unwrap(c)?.type === "diff" || c?.proposed != null);
    const paths = [...new Set([
      ...diffs.map((item) => item.path || unwrap(item)?.path),
      ...list(data.locations).map((loc) => loc?.path),
      string(input.filePath, input.file_path, input.path),
    ].filter((path) => typeof path === "string" && path))];
    const command = string(input.command, input.cmd);
    const query = string(input.query, input.pattern);
    const kind = diffs.length ? "edit" : data.kind || "other";
    const status = string(data.status, "unknown").toLowerCase();
    const exit = data.exit_code ?? data.exitCode ?? data.raw_output?.exitCode ?? data.raw_output?.exit_code;
    const hasExit = Number.isInteger(exit);
    const failed = failure(status) || Boolean(data.error) || (hasExit && exit !== 0);
    const done = finished(status) && !failed;
    const changed = ["edit", "delete", "move", "write"].includes(kind);
    const title = string(data.title, data.name, data.kind, "Tool");
    let label = title;
    let target = "";
    if (changed) {
      const [action, past] = kind === "delete" ? ["Delete", "Deleted"]
        : kind === "move" ? ["Move", "Moved"] : ["Edit", "Edited"];
      const proposed = !failed && (!done || diffs.some((item) => item.proposed));
      label = proposed ? `Proposed ${action.toLowerCase()}` : done ? past : action;
      if (paths.length) target = paths[0];
      else if (title !== kind) label = proposed ? `Proposed · ${title}` : title;
    } else if (kind === "read" && paths.length) {
      label = done || failed ? "Read" : "Reading";
      target = paths[0];
    } else if (kind === "search" && query) {
      label = done ? "Searched for" : "Search for";
      target = query;
    } else if (kind === "fetch" && input.url) {
      label = done ? "Fetched" : "Fetch";
      target = string(input.url);
    } else if (command && (kind === "execute" || kind === "other")) {
      label = done || failed ? "Ran" : "Run";
      target = command;
    } else {
      target = string(input.subagent_type, input.agent, input.description, query, paths[0], input.url);
      if (label.includes(target)) target = "";
    }
    let state = ["in_progress", "running"].includes(status) ? "Running…"
      : status === "streaming" ? "Streaming…" : status[0].toUpperCase() + status.slice(1).replaceAll("_", " ");
    if (done) state = "Done";
    if (failed && !failure(status)) state = "Failed";
    if (hasExit) state = `${failed && !exit ? `${state} · ` : ""}exit ${exit}`;
    const time = duration(data.duration_ms ?? data.elapsed_ms);
    const stats = [];
    if (changed) {
      if (Number.isInteger(data.additions)) stats.push(`+${data.additions}`);
      if (Number.isInteger(data.deletions)) stats.push(`−${data.deletions}`);
    }
    const end = [done && !hasExit && (time || stats.length) ? "" : state, ...stats, time].filter(Boolean).join(" · ");
    return { label, target, title, kind, query, paths, command, done, failed, end,
      groupable: done && (kind === "read" || kind === "search") };
  }

  function summary(row, label, target = "", end = "") {
    const text = node("span", "tl-label", brief(label));
    if (target) text.append(" ", node("code", "", brief(target)));
    text.title = [label, target].filter(Boolean).join(" ");
    row.summary.replaceChildren(text);
    if (end) row.summary.append(node("span", "tl-state", end));
  }

  function groupLabel(rows) {
    const reads = rows.filter((row) => row.info.kind === "read");
    const searches = rows.filter((row) => row.info.kind === "search");
    const labels = [];
    if (reads.length) {
      const files = new Set(reads.flatMap((row) => row.info.paths));
      labels.push(reads.every((row) => row.info.paths.length)
        ? `Read ${files.size} file${files.size === 1 ? "" : "s"}`
        : `${reads.length} read${reads.length === 1 ? "" : "s"}`);
    }
    const query = searches.length === 1 && searches[0].info.query;
    if (searches.length) labels.push(query ? "Searched for" : `${searches.length} search${searches.length === 1 ? "" : "es"}`);
    return [labels.join(" · "), query || ""];
  }

  // A lane is one ordered stream (root, child session, or page of older turns).
  const lane = (root, host) => {
    const calls = new Map();
    return { root, host, calls, leading: calls, children: new Map(), thoughts: new Map() };
  };

  class HarnessTimeline {
    constructor(transcriptElement, callbacks = {}) {
      this.root = transcriptElement;
      this.callbacks = callbacks;
      this.view = { density: "compact" };
      this.defaultOpen = false;
      this.rows = new Set();
      this.dirty = new Set();
      this.outbox = new Map();
      this.head = this.main = lane(this.root);
      this.notices = new Map();
      this.changed = () => this.callbacks.onChange?.();
      this.mediaChanged = (event) => {
        if (event.target.tagName === "IMG") this.changed();
      };
      this.root.addEventListener("load", this.mediaChanged, true);
      this.root.addEventListener("error", this.mediaChanged, true);
    }

    reset() {
      cancelAnimationFrame(this.frame);
      this.frame = null;
      for (const row of this.rows) {
        clearTimeout(row.timer);
        this.stopPolling(row);
        row.el.ontoggle = null;
      }
      this.rows.clear();
      this.dirty.clear();
      this.outbox.clear();
      this.notices.clear();
      this.activity = null;
      this.expand = null;
      this.head = this.main = lane(this.root);
      this.root.querySelectorAll(":scope > .tl-part").forEach((el) => el.remove());
      this.changed();
    }

    dispose() {
      this.root.removeEventListener("load", this.mediaChanged, true);
      this.root.removeEventListener("error", this.mediaChanged, true);
      this.reset();
    }

    handle(event, live = false) {
      return this.consume(this.main, event, live);
    }

    consume(stream, event, live) {
      if (event.type === "notice" || event.type === "error" || event.type === "permission_resolved") {
        this.boundary(stream);
        stream.flow = null;
        const update = event.update || {};
        const key = event.notice_id && JSON.stringify([event.child_id, event.notice_id]);
        const previous = key && this.notices.get(key);
        if (previous && stream.root !== this.root && !stream.host) return true;
        const target = event.child_id ? this.child(stream, event, live).stream : stream;
        const el = previous || node("div", "tl-part tl-note");
        if (key) this.notices.set(key, el);
        if (!previous) target.root.append(el);
        el.classList.toggle("tl-error", event.type === "error" || !!update.error || update.severity === "error");
        if (event.type === "permission_resolved") el.textContent = event.label || event.option_id || "Request closed";
        else if (event.type === "error") el.textContent = pretty(event.error) || "The harness reported an error";
        else el.textContent = [update.title, pretty(update.message || update.text)].filter(Boolean).join(" · ");
        this.changed();
        return true;
      }
      if (!["message", "tool_call", "turn_end", "subagent"].includes(event.type)) {
        if (["update", "permission_request", "plan", "form_request"].includes(event.type)) {
          this.boundary(stream);
          stream.flow = null;
        }
        return false;
      }
      if (event.child_id || event.type === "subagent") {
        const child = this.child(stream, event, live);
        if (event.type === "subagent") return true;
        stream = child.stream;
      }
      if (event.type === "message") this.message(stream, event, live);
      else if (event.type === "tool_call") this.tool(stream, event, live);
      else this.end(stream, event, live);
      return true;
    }

    prepend(events) {
      const fragment = document.createDocumentFragment();
      const page = lane(fragment);
      for (const event of events) this.consume(page, event, false);
      this.boundary(page);
      // A byte/record cursor can fall between a call and its completion.
      // Only join across the unfinished turn at the seam. Keep the newer
      // node (and any open inspector) at the original call's position.
      for (const [id, earlier] of page.calls) {
        const later = this.head.leading.get(id);
        if (!later) {
          this.head.leading.set(id, earlier);
          continue;
        }
        const old = later.flow;
        old.rows.splice(old.rows.indexOf(later), 1);
        if (!old.rows.length) old.el.remove();
        else {
          old.regroup = true;
          this.mark(old.rows[0]);
        }
        earlier.flow.rows[earlier.flow.rows.indexOf(earlier)] = later;
        earlier.el.replaceWith(later.el);
        earlier.el.ontoggle = null;
        later.flow = earlier.flow;
        later.group = null;
        later.data = Object.assign(earlier.data, later.data);
        later.updated = later.needsBody = true;
        this.dirty.delete(earlier);
        this.rows.delete(earlier);
        this.mark(later);
      }
      if (page.leading !== page.calls) this.head = page;
      this.root.prepend(fragment);
      this.flush();
    }

    pending(clientId, text, images) {
      this.confirm(clientId);
      const el = node("article", "tl-part tl-prompt");
      el.append(node("div", "tl-plain", text));
      for (const item of list(images)) el.append(image(item));
      const status = node("div", "tl-note", "Sending…");
      el.append(status);
      this.outbox.set(clientId, { el, status });
      this.root.append(el);
      this.changed();
    }

    confirm(clientId) {
      if (!this.outbox.has(clientId)) return;
      this.outbox.get(clientId).el.remove();
      this.outbox.delete(clientId);
      this.changed();
    }

    fail(clientId, reason, retryCallback) {
      const item = this.outbox.get(clientId);
      if (!item) return;
      item.status.classList.add("tl-error");
      item.status.textContent = `Delivery unconfirmed · ${reason}`;
      if (retryCallback) {
        const button = node("button", "button ghost small-button", "Restore draft");
        button.type = "button";
        button.onclick = () => retryCallback();
        item.status.append(button);
      }
      this.changed();
    }

    setView(view) {
      Object.assign(this.view, view);
      const expanded = this.view.density === "expanded";
      if (this.view.density !== "answer" && expanded !== this.defaultOpen) {
        this.defaultOpen = expanded;
        this.expand = null;
        for (const row of this.rows) {
          if (row.summary) row.el.open = expanded;
        }
      }
      this.refresh();
    }

    toggleAll() {
      this.expand = ![...this.rows].some((row) => row.summary && !row.el.hidden && row.el.open);
      for (const row of this.rows) if (row.summary) row.el.open = this.expand;
      this.refresh();
    }

    refresh() {
      for (const row of this.rows) if (row.type !== "group") this.dirty.add(row);
      this.flush();
    }

    mark(row) {
      this.dirty.add(row);
      if (this.frame == null) this.frame = requestAnimationFrame(() => this.flush());
    }

    boundary(stream) {
      const row = stream.tail;
      if (!row) return;
      stream.tail = null;
      if (row.live) {
        row.live = false;
        this.mark(row);
      }
    }

    disclosure(type) {
      const el = node("details", `tl-${type}`);
      const row = { type, el, summary: node("summary"), body: node("div", "tl-detail") };
      el.append(row.summary, row.body);
      el.open = this.expand ?? this.defaultOpen;
      el.ontoggle = () => {
        if (row.open === el.open) return;
        if (type === "group" || type === "child") this.refresh();
        else {
          this.dirty.add(row);
          this.flush();
        }
      };
      this.rows.add(row);
      return row;
    }

    activityRow(stream, type) {
      if (!stream.flow || stream.root.lastChild !== stream.flow.el) {
        stream.flow = { el: node("div", "tl-part tl-flow"), rows: [] };
        stream.root.append(stream.flow.el);
      }
      const row = this.disclosure(type);
      row.flow = stream.flow;
      row.host = stream.host;
      row.flow.rows.push(row);
      row.flow.el.append(row.el);
      this.mark(row);
      return row;
    }

    message(stream, event, live) {
      const role = event.role === "reasoning" ? "thought" : event.role || "agent";
      if (role === "user" && event.client_id) this.confirm(event.client_id);
      const id = event.message_id || event.client_id || "";
      const content = event.content;
      const text = typeof content === "string" ? content : content?.type === "text" ? String(content.text ?? "") : null;
      // Some agents finish a streamed reasoning part with timing alone.
      if (role === "thought" && id && text === "" && stream.thoughts.has(id)) {
        const thought = stream.thoughts.get(id);
        thought.ms = event.duration_ms ?? thought.ms;
        thought.live = false;
        this.mark(thought);
        return;
      }
      let row = stream.tail;
      if (!row || row.id !== id || row.role !== role || text == null || row.media ||
          stream.root.lastChild !== (row.flow || row).el) {
        this.boundary(stream);
        if (role === "thought") {
          row = this.activityRow(stream, "thought");
          if (id) stream.thoughts.set(id, row);
        }
        else {
          stream.flow = null;
          const user = role === "user";
          const el = node("article", `tl-part ${user ? "tl-prompt" : "tl-prose"}`);
          el.setAttribute("aria-label", user ? "You" : H.roleLabel(role));
          row = { el, type: "message", body: node("div"), host: stream.host };
          el.append(row.body);
          stream.root.append(el);
          this.rows.add(row);
          if (user) {
            stream.calls = live ? new Map([...stream.calls].filter(([, call]) => !finished(call.data.status))) : new Map();
            stream.thoughts.clear();
            stream.answer = null;
            const attachments = list(event.attachments).filter((item) => typeof item === "string");
            if (attachments.length) el.append(node("div", "tl-note", attachments.join(" · ")));
          } else {
            stream.answer?.el.classList.remove("tl-result");
            stream.answer = row;
            el.classList.add("tl-result");
          }
        }
        Object.assign(row, { id, role, text: "", delta: "", media: text == null });
        row.body.classList.add(role === "user" ? "tl-plain" : "message-body");
        stream.tail = row;
      }
      if (text != null) row.delta += text;
      else row.content = content;
      row.live = live && event.duration_ms == null;
      row.ms = event.duration_ms ?? row.ms;
      if (live && role !== "user") this.activity = stream.host || (role === "thought" ? "Thinking…" : "Writing…");
      this.mark(row);
    }

    tool(stream, event, live) {
      const id = event.call_id;
      let row = id && stream.calls.get(id);
      if (!row || !stream.tail?.id) this.boundary(stream);
      if (!row) {
        row = this.activityRow(stream, "tool");
        row.data = Object.create(null);
        if (id) stream.calls.set(id, row);
      }
      // Missing fields preserve previous values; [] explicitly clears a list.
      for (const [key, value] of Object.entries(event)) {
        if (value != null) row.data[key] = value;
      }
      row.updated = row.needsBody = true;
      if (live) this.activity = stream.host || row;
      this.mark(row);
    }

    child(stream, event, live) {
      const data = event.type === "subagent" ? event.update || event : {};
      const id = event.child_id || data.child_id || data.sessionId || data.id || data.name;
      let row = id && stream.children.get(id);
      if (!row) {
        this.boundary(stream);
        row = this.activityRow(stream, "child");
        row.stream = lane(row.body, row);
        row.meta = node("div", "tl-path");
        row.body.append(row.meta);
        if (id) stream.children.set(id, row);
      }
      row.name = string(event.child_title !== id && event.child_title, data.title, data.name, row.name, id, "Subagent");
      row.status = string(data.state, data.status, row.status);
      const stopped = data.stop_reason && data.stop_reason !== "end_turn";
      if (stopped) row.status = data.stop_reason;
      if (event.type === "subagent" || !row.meta.textContent) {
        row.meta.textContent = [id, row.status].filter(Boolean).join(" · ") || row.name;
      }
      row.failed ||= Boolean(data.error) || failure(row.status);
      if (event.type === "subagent" && (row.failed || finished(row.status) || row.status === "idle")) {
        this.boundary(row.stream);
      }
      const note = string(data.description, data.message);
      if (note && note !== row.note) {
        row.note = note;
        row.body.append(node("div", "tl-note", note));
      }
      if (data.error && row.error !== data.error) {
        row.error = data.error;
        row.body.append(node("div", "tl-note tl-error", pretty(data.error)));
      }
      if (live) this.activity = row;
      this.mark(row);
      return row;
    }

    end(stream, event, live) {
      this.boundary(stream);
      stream.calls = new Map();
      stream.thoughts.clear();
      stream.flow = null;
      stream.answer = null;
      const reason = string(event.stop_reason);
      const interrupted = reason && !finished(reason) && !["end_turn", "stop", "exit 0"].includes(reason);
      if (interrupted || event.error) {
        stream.root.append(node("div", "tl-part tl-note tl-error", pretty(event.error) || reason.replaceAll("_", " ")));
      }
      if (stream.host) {
        stream.host.status = interrupted ? reason : "completed";
        stream.host.meta.textContent = [event.child_id, stream.host.status].filter(Boolean).join(" · ");
        stream.host.failed ||= Boolean(interrupted || event.error);
        this.mark(stream.host);
      }
      if (live && !stream.host) this.activity = "";
      if (!stream.host && (live || interrupted || event.error)) this.mark(null);
    }

    // Group only contiguous completed inspections. An id-addressed update can
    // join or split a run, but never changes the original order of its calls.
    group(flow) {
      const { rows, el } = flow;
      const elements = [];
      const groups = new Set();
      for (let i = 0; i < rows.length;) {
        const first = rows[i];
        let j = i;
        while (rows[j]?.info?.groupable) j++;
        const run = rows.slice(i, Math.max(i + 1, j));
        let group;
        if (run.length > 1) {
          group = first.group && !groups.has(first.group) ? first.group : this.disclosure("group");
          groups.add(group);
          if (group.open == null && run.some((row) => row.el.open || row.group?.el.open)) group.el.open = true;
          group.open = group.el.open;
          summary(group, ...groupLabel(run));
          arrange(group.body, run.map((row) => row.el));
        }
        elements.push((group || first).el);
        for (const row of run) {
          if (row.group !== group) {
            row.group = group;
            this.dirty.add(row);
          }
        }
        i += run.length;
      }
      for (const old of flow.groups || []) {
        if (!groups.has(old)) {
          old.el.ontoggle = null;
          this.rows.delete(old);
        }
      }
      flow.groups = groups;
      arrange(el, elements);
    }

    flush() {
      cancelAnimationFrame(this.frame);
      this.frame = null;
      if (!this.dirty.size) return;
      const flows = new Set();
      const files = new Set();
      for (const row of this.dirty) {
        if (!row) continue;
        if (row.flow) flows.add(row.flow);
        if (row.updated) {
          row.updated = false;
          const previous = row.info;
          row.info = describe(row.data);
          if (previous?.groupable || row.info.groupable) row.flow.regroup = true;
          const { label, target, end, failed, done, paths } = row.info;
          summary(row, label, target, end);
          row.el.dataset.status = row.data.status || "unknown";
          row.el.classList.toggle("tl-error", failed);
          row.el.classList.toggle("tl-done", done);
          paths.forEach((path) => files.add(path));
          if (failed && row.host) {
            row.host.failed = true;
            this.dirty.add(row.host);
          }
        }
      }
      for (const flow of flows) {
        if (flow.regroup) this.group(flow);
        flow.regroup = false;
        for (const group of flow.groups || []) group.open = group.el.open;
      }
      const quiet = this.view.density === "answer";
      for (const row of this.dirty) {
        if (!row?.summary) continue;
        row.open = row.el.open;
        if (row.type === "thought") {
          const time = duration(row.ms);
          const label = row.live ? "Thinking…" : time ? `Thought for ${time}` : "Thought";
          if (label !== row.label) summary(row, row.label = label);
          row.el.hidden = quiet;
        } else {
          if (row.type === "child") {
            summary(row, "Subagent", row.name, row.failed && !failure(row.status) ? "Failed" : row.status);
            row.el.classList.toggle("tl-error", Boolean(row.failed));
          }
          row.el.hidden = quiet && !row.info?.failed && !row.failed;
          if (row.group) row.group.el.hidden = row.el.hidden;
        }
      }
      for (const flow of flows) flow.el.hidden = flow.rows.every((row) => row.el.hidden);
      for (const row of this.dirty) {
        if (!row || row.type === "child") continue;
        if (!this.visible(row)) {
          clearTimeout(row.timer);
          this.stopPolling(row);
        } else if (row.type === "tool") this.renderTool(row);
        else this.renderMessage(row);
      }
      this.dirty.clear();
      if (files.size) this.callbacks.onFiles?.([...files]);
      if (this.activity != null) {
        const active = this.activity;
        this.activity = null;
        this.callbacks.onActivity?.(typeof active === "string" ? active
          : brief(active.name || [active.info.label, active.info.target].filter(Boolean).join(" ")));
      }
      this.changed();
    }

    visible(row) {
      return !row.el.hidden && (!row.summary || row.el.open) && (!row.group || row.group.el.open)
        && (!row.host || this.visible(row.host));
    }

    renderMessage(row) {
      const { body } = row;
      if (row.media) {
        if (!body.firstChild) body.append(row.content?.type === "image" ? image(row.content)
          : node("pre", "tl-log", pretty(row.content)));
        return;
      }
      clearTimeout(row.timer);
      // Don't slice the entire accumulated string on every frame. Only the
      // changing tail needs to be flattened, and only for a visible message.
      if (row.delta) {
        if (!row.tail) {
          row.tail = node("span", "tl-plain");
          body.append(row.tail);
        }
        const previous = row.tail.lastChild;
        if (previous && previous.length < 4096) previous.appendData(row.delta);
        else row.tail.append(document.createTextNode(row.delta));
        row.text += row.delta;
        row.delta = "";
      }
      if (row.role === "user" || !row.tail) return;
      const text = row.text;
      const settle = () => {
        if (row.delta || row.text !== text || !this.visible(row)) return;
        try {
          rich(body, text);
        } catch {
          // Malformed or deeply nested Markdown still has a safe text view.
          body.replaceChildren(node("span", "tl-plain", text));
        }
        row.tail = null;
      };
      if (!row.live) settle();
      else row.timer = setTimeout(() => { settle(); this.changed(); }, Math.min(1200, 220 + text.length / 50));
    }

    renderTool(row) {
      const { data, body, info } = row;
      if (row.needsBody) {
        // Reuse each typed slot across snapshot updates. In particular a
        // status patch must not restart a terminal or discard an open input.
        const prior = row.slots || new Map();
        const slots = new Map();
        const use = (key, tag, cls, text) => {
          const slot = prior.get(key) || { el: node(tag, cls) };
          slots.set(key, slot);
          if (text != null && text !== slot.text) {
            if (tag === "pre") updateLog(slot.el, text);
            else slot.el.textContent = text;
            slot.text = text;
          }
          return slot;
        };
        const items = list(data.content).map(unwrap);
        const output = data.raw_output;
        if (info.title !== info.label && info.title !== info.command) use("title", "div", "tl-note", info.title);
        if (info.paths.length && !items.some((c) => c?.type === "diff")) {
          use("paths", "div", "tl-path", info.paths.join(" · "));
        }
        if (info.command) use("command", "pre", "tl-log", `$ ${info.command}`);
        const error = pretty(data.error);
        if (error) use("error", "div", "tl-error", error);
        items.forEach((item, index) => {
          const key = `${index}:${item?.type}`;
          if (item?.type === "diff") {
            const slot = use(key, "div", "tl-diff");
            if (slot.item !== item) {
              slot.item = item;
              slot.el.innerHTML = H.diff(item.oldText, item.newText);
              if (item.path) slot.el.prepend(node("div", "tl-path", item.path));
            }
          } else if (item?.type === "terminal" && item.terminalId) {
            const slot = use(`${key}:${item.terminalId}`, "pre", "tl-log", "Loading terminal…");
            slot.id = item.terminalId;
          } else if (item?.type === "image") {
            const slot = use(key, "div");
            if (slot.item !== item) {
              slot.item = item;
              slot.el.replaceChildren(image(item));
            }
          } else if (item?.type === "text" && data.content[index]?.proposed != null) {
            const slot = use(`${key}:patch`, "div", "tl-diff");
            if (slot.item !== item) {
              slot.item = item;
              const pre = node("pre", "diff-block");
              const patch = H.stripAnsi(item.text);
              const lines = patch.split("\n", 801);
              if (lines.length > 800) pre.textContent = patch;
              else {
                for (const line of lines) {
                  const cls = line.startsWith("+") ? "diff-add" : line.startsWith("-") ? "diff-remove" : "diff-line";
                  pre.append(node("span", cls, `${line}\n`));
                }
              }
              slot.el.replaceChildren(pre);
            }
          } else if (!error || item?.text !== error) {
            use(key, "pre", "tl-log", item?.type === "text" ? item.text : pretty(item));
          }
        });
        const duplicate = typeof output === "string" && (output === error ||
          output === items.filter((item) => item?.type === "text").map((item) => item.text).join("\n"));
        if (output != null && !duplicate && !(output.truncated && items.length)) {
          use("output", "pre", "tl-log", pretty(output));
        }
        if (data.raw_input != null && (!info.command || Object.keys(data.raw_input).length > 1)) {
          const input = use("input", "details", "tl-input").el;
          if (!input.firstChild) {
            input.append(node("summary", "", "Input"), node("pre", "tl-log"));
            input.ontoggle = this.changed;
          }
          updateLog(input.lastChild, pretty(data.raw_input));
        }
        if (!slots.size) use("empty", "div", "tl-note", "No output reported.");
        for (const [key, slot] of prior) {
          if (!slots.has(key) && slot.id) this.stopTerminal(slot);
        }
        row.slots = slots;
        row.terminals = [...slots.values()].filter((slot) => slot.id);
        arrange(body, [...slots.values()].map((slot) => slot.el));
        row.needsBody = false;
      }
      for (const terminal of row.terminals) {
        if (!terminal.done && !terminal.poll) this.poll(row, terminal);
      }
    }

    stopPolling(row) {
      for (const terminal of row.terminals || []) this.stopTerminal(terminal);
    }

    stopTerminal(terminal) {
      clearTimeout(terminal.timer);
      terminal.poll = null;
    }

    poll(row, terminal) {
      const current = () => terminal.poll === read && this.visible(row);
      const read = async () => {
        if (!current()) return;
        try {
          const result = await H.backend(`/api/terminals/${encodeURIComponent(terminal.id)}`);
          if (!current()) return;
          terminal.done = result.exitStatus != null;
          const code = result.exitStatus?.exitCode;
          const status = [result.exitStatus?.signal, Number.isInteger(code) ? `exit ${code}` : ""].filter(Boolean);
          updateLog(terminal.el, [
            result.truncated ? "[Earlier output truncated]" : "",
            result.output, status.join(" · "),
          ].filter(Boolean).join("\n"));
          if (!terminal.done) terminal.timer = setTimeout(read, 1200);
        } catch {
          if (!current()) return;
          terminal.el.textContent = "Terminal unavailable.";
        }
        this.changed();
      };
      terminal.poll = read;
      read();
    }
  }

  window.HarnessTimeline = HarnessTimeline;
})();
